"""Resumable, disk-guarded download of the offline US basemap.

Each chunk from :func:`mtx.maps.regions.plan_chunks` is extracted from one
pinned Protomaps planet build with the ``pmtiles`` CLI into ``<chunk>.part``
and renamed only when the extract finishes, so rerunning skips finished
chunks. Before each chunk the free space is checked against the chunk's
dry-run size plus the floor, and while it downloads a watcher kills the
extract if free space falls under the floor.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from mtx.maps.regions import DEFAULT_MAX_ZOOM, Chunk, plan_chunks

BUILDS_URL = "https://build-metadata.protomaps.dev/builds.json"
BUILD_BASE = "https://build.protomaps.com/"
PMTILES_VERSION = "1.31.2"
PMTILES_URL = (
    f"https://github.com/protomaps/go-pmtiles/releases/download/v{PMTILES_VERSION}/"
    f"go-pmtiles_{PMTILES_VERSION}_Linux_x86_64.tar.gz"
)
PMTILES_SHA256 = "3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f"
DEFAULT_FLOOR_BYTES = 50 * 1024**3
_SIZE_RE = re.compile(r"archive size of ([0-9.]+) ([kKMGT]?B)")
_UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}

Log = Callable[[str], None]


class DiskFloorError(RuntimeError):
    """Raised when continuing would take free space below the floor."""


@dataclass
class ChunkState:
    name: str
    bbox: list[float]
    minzoom: int
    maxzoom: int
    status: str = "pending"  # pending | done
    size_bytes: int = 0
    estimate_bytes: int = 0


@dataclass
class Manifest:
    build: str
    maxzoom: int
    chunks: list[ChunkState] = field(default_factory=list)

    @property
    def done(self) -> bool:
        return all(c.status == "done" for c in self.chunks)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    @classmethod
    def from_json(cls, text: str) -> Manifest:
        raw = json.loads(text)
        return cls(
            build=str(raw["build"]),
            maxzoom=int(raw["maxzoom"]),
            chunks=[ChunkState(**c) for c in raw["chunks"]],
        )


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def parse_archive_size(output: str) -> int:
    match = _SIZE_RE.search(output)
    if not match:
        raise RuntimeError("pmtiles dry run did not report an archive size")
    return int(float(match.group(1)) * _UNITS[match.group(2).upper()])


def latest_build(fetch: Callable[[str], bytes] | None = None) -> str:
    raw = (fetch or _fetch)(BUILDS_URL)
    builds = json.loads(raw)
    keys = sorted(b["key"] for b in builds if str(b.get("key", "")).endswith(".pmtiles"))
    if not keys:
        raise RuntimeError("no Protomaps builds listed")
    return str(keys[-1])


def _fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("only https downloads are allowed")
    req = urllib.request.Request(url, headers={"User-Agent": "meshtastic-omarchy"})  # noqa: S310
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
        return bytes(resp.read())


def ensure_pmtiles(bin_dir: Path, log: Log) -> Path:
    """Return a pmtiles binary: PATH first, else the pinned, checksummed release."""
    on_path = shutil.which("pmtiles")
    if on_path:
        return Path(on_path)
    target = bin_dir / "pmtiles"
    if target.exists():
        return target
    bin_dir.mkdir(parents=True, exist_ok=True)
    log(f"downloading pmtiles {PMTILES_VERSION}")
    blob = _fetch(PMTILES_URL)
    digest = hashlib.sha256(blob).hexdigest()
    if digest != PMTILES_SHA256:
        raise RuntimeError(f"pmtiles archive checksum mismatch: {digest}")
    tmp = bin_dir / "pmtiles.tgz"
    tmp.write_bytes(blob)
    with tarfile.open(tmp) as tar:
        member = tar.getmember("pmtiles")
        extracted = tar.extractfile(member)
        if extracted is None:
            raise RuntimeError("pmtiles binary missing from archive")
        part = target.with_suffix(".part")
        part.write_bytes(extracted.read())
    tmp.unlink()
    os.chmod(part, 0o755)  # noqa: S103 - it is an executable
    part.replace(target)
    return target


def load_or_create_manifest(out_dir: Path, maxzoom: int, build: str | None, log: Log) -> Manifest:
    path = out_dir / "manifest.json"
    if path.exists():
        manifest = Manifest.from_json(path.read_text())
        if manifest.maxzoom != maxzoom:
            raise RuntimeError(
                f"existing download uses maxzoom {manifest.maxzoom}; pass --maxzoom {manifest.maxzoom} "
                "or remove the maps directory to start over"
            )
        log(f"resuming build {manifest.build}")
        return manifest
    chosen = build or latest_build()
    manifest = Manifest(
        build=chosen,
        maxzoom=maxzoom,
        chunks=[ChunkState(c.name, list(c.bbox), c.minzoom, c.maxzoom) for c in plan_chunks(maxzoom)],
    )
    write_manifest(out_dir, manifest)
    log(f"new download from build {chosen}")
    return manifest


def write_manifest(out_dir: Path, manifest: Manifest) -> None:
    path = out_dir / "manifest.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(manifest.to_json())
    tmp.replace(path)


def _chunk(state: ChunkState) -> Chunk:
    b = state.bbox
    return Chunk(state.name, (b[0], b[1], b[2], b[3]), state.minzoom, state.maxzoom)


def _extract_args(binary: Path, source: str, chunk: Chunk, output: Path, dry_run: bool) -> list[str]:
    args = [
        str(binary),
        "extract",
        source,
        str(output),
        f"--bbox={chunk.bbox_arg()}",
        f"--minzoom={chunk.minzoom}",
        f"--maxzoom={chunk.maxzoom}",
        "--download-threads=4",
    ]
    if dry_run:
        args.append("--dry-run")
    return args


def estimate_chunk(binary: Path, source: str, chunk: Chunk, scratch: Path) -> int:
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        _extract_args(binary, source, chunk, scratch / "dry-run.pmtiles", dry_run=True),
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    )
    return parse_archive_size(proc.stdout + proc.stderr)


def run_extract(args: list[str], watch_path: Path, floor: int, poll: float = 2.0) -> None:
    """Run one extract, killing it if free space drops below ``floor``."""
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    tripped = threading.Event()

    def watch() -> None:
        while proc.poll() is None:
            if free_bytes(watch_path) < floor:
                tripped.set()
                proc.kill()
                return
            time.sleep(poll)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    output, _ = proc.communicate()
    watcher.join(timeout=poll * 2)
    if tripped.is_set():
        raise DiskFloorError("free space fell below the floor; extract stopped")
    if proc.returncode != 0:
        tail = "\n".join((output or "").splitlines()[-5:])
        raise RuntimeError(f"pmtiles extract failed ({proc.returncode}): {tail}")


def download(
    out_dir: Path,
    maxzoom: int = DEFAULT_MAX_ZOOM,
    floor: int = DEFAULT_FLOOR_BYTES,
    build: str | None = None,
    log: Log = print,
    binary: Path | None = None,
) -> Manifest:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_or_create_manifest(out_dir, maxzoom, build, log)
    pmtiles = binary or ensure_pmtiles(out_dir / "bin", log)
    source = BUILD_BASE + manifest.build
    for state in manifest.chunks:
        final = out_dir / f"{state.name}.pmtiles"
        if state.status == "done" and final.exists():
            continue
        chunk = _chunk(state)
        if not state.estimate_bytes:
            state.estimate_bytes = estimate_chunk(pmtiles, source, chunk, out_dir)
            write_manifest(out_dir, manifest)
        free = free_bytes(out_dir)
        needed = state.estimate_bytes + floor
        if free < needed:
            raise DiskFloorError(
                f"{state.name} needs ~{state.estimate_bytes / 1e9:.1f} GB but only "
                f"{(free - floor) / 1e9:.1f} GB is above the {floor / 1e9:.0f} GB floor"
            )
        part = out_dir / f"{state.name}.pmtiles.part"
        part.unlink(missing_ok=True)
        log(
            f"{state.name}: extracting z{state.minzoom}-{state.maxzoom} "
            f"(~{state.estimate_bytes / 1e9:.2f} GB)"
        )
        run_extract(_extract_args(pmtiles, source, chunk, part, dry_run=False), out_dir, floor)
        part.replace(final)
        state.status = "done"
        state.size_bytes = final.stat().st_size
        write_manifest(out_dir, manifest)
        log(f"{state.name}: done ({state.size_bytes / 1e9:.2f} GB)")
    total = sum(c.size_bytes for c in manifest.chunks)
    log(f"all {len(manifest.chunks)} chunks done, {total / 1e9:.2f} GB")
    return manifest


def status(out_dir: Path) -> dict[str, object]:
    path = out_dir / "manifest.json"
    if not path.exists():
        return {"state": "absent"}
    manifest = Manifest.from_json(path.read_text())
    done = [c for c in manifest.chunks if c.status == "done"]
    return {
        "state": "complete" if manifest.done else "partial",
        "build": manifest.build,
        "maxzoom": manifest.maxzoom,
        "chunks_done": len(done),
        "chunks_total": len(manifest.chunks),
        "bytes_done": sum(c.size_bytes for c in done),
        "bytes_estimated": sum(c.estimate_bytes for c in manifest.chunks),
    }
