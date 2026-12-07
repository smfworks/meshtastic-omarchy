"""The local firmware library: everything needed to flash with no internet.

Layout under the library root (default ``<data dir>/firmware``)::

    builds/<id>/build.json        sidecar: board, version, variant, source URL, sha256s, dates
    builds/<id>/<file>            the firmware files themselves
    builds/<id>/<file>.sha256     "<sha256>  <file>", checkable with ``sha256sum -c``
    import/                       drop firmware files here (for example from a USB stick)
    catalog/                      cached lists of official releases, for browsing offline
    logs/                         one log per flash job
    tmp/                          scratch space; each job makes its own mkdtemp directory
                                  and removes exactly that directory when it is done

Builds are only ever addressed by id. File names come from the sidecar, and every
resolved path is checked to stay inside the library, so no request can name a path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .images import ESP_CHIPS, esp_image, file_digest, uf2_image

BUILD_ID_RE = re.compile(r"^[0-9a-f]{16}$")
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,200}$")
LOG_NAME_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[A-Za-z0-9._-]{1,80}\.log$")
# What each file is for. Offsets are written into the sidecar for ESP32 images.
ROLES = frozenset({"factory", "update", "ota", "littlefs", "uf2", "image"})
METHODS = frozenset({"esptool", "uf2"})
SIDECAR = "build.json"


class LibraryError(ValueError):
    pass


@dataclass
class BuildFile:
    name: str
    role: str
    sha256: str
    size: int
    offset: int | None = None  # flash offset for ESP32 images
    md5: str | None = None


@dataclass
class Build:
    id: str
    app: str
    board: str  # firmware target, e.g. "heltec-v3" or "Heltec_v3"
    board_name: str
    version: str
    variant: str  # e.g. "companion_radio_ble", "repeater", "standard", "inkhud", "backup"
    platform: str  # chip or MCU: esp32, esp32s3, nrf52840, rp2040 ...
    method: str  # "esptool" or "uf2"
    files: list[BuildFile]
    source: dict[str, Any]  # kind: official|imported|backup, url, release, asset, verified ...
    added_at: float
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def file(self, role: str) -> BuildFile | None:
        return next((f for f in self.files if f.role == role), None)

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["size"] = self.size
        return d


def build_from_dict(raw: dict[str, Any]) -> Build:
    files = [BuildFile(**f) for f in raw["files"]]
    b = Build(
        id=raw["id"],
        app=raw["app"],
        board=raw["board"],
        board_name=raw.get("board_name", raw["board"]),
        version=raw["version"],
        variant=raw["variant"],
        platform=raw["platform"],
        method=raw["method"],
        files=files,
        source=dict(raw.get("source", {})),
        added_at=float(raw.get("added_at", 0)),
        notes=raw.get("notes", ""),
        extra=dict(raw.get("extra", {})),
    )
    validate_build(b)
    return b


def validate_build(b: Build) -> None:
    if not BUILD_ID_RE.match(b.id):
        raise LibraryError(f"bad build id {b.id!r}")
    if b.method not in METHODS:
        raise LibraryError(f"bad method {b.method!r}")
    if not b.files:
        raise LibraryError("a build needs at least one file")
    for f in b.files:
        if not FILE_NAME_RE.match(f.name) or f.name == SIDECAR:
            raise LibraryError(f"bad file name {f.name!r}")
        if f.role not in ROLES:
            raise LibraryError(f"bad file role {f.role!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", f.sha256):
            raise LibraryError(f"bad sha256 for {f.name}")
        if f.offset is not None and not 0 <= f.offset < 1 << 28:
            raise LibraryError(f"bad offset for {f.name}")
    if len({f.name for f in b.files}) != len(b.files):
        raise LibraryError("duplicate file names")


def build_id(board: str, variant: str, version: str, shas: list[str]) -> str:
    h = hashlib.sha256("\n".join([board, variant, version, *sorted(shas)]).encode())
    return h.hexdigest()[:16]


def check_contents(path: Path, role: str, platform: str) -> None:
    """Refuse files that are not what their role says (a renamed text file, the wrong chip)."""
    if role == "uf2":
        image = uf2_image(path)
        if image.family not in ("unknown", platform) and not platform.startswith(image.family):
            raise LibraryError(f"{path.name} is a UF2 for {image.family}, not {platform}")
        return
    if role in ("factory", "update", "image"):
        chip = esp_image(path).chip
        if platform in ESP_CHIPS and chip != platform:
            raise LibraryError(f"{path.name} is built for {chip}, not {platform}")
    elif role in ("ota", "littlefs") and path.stat().st_size == 0:
        raise LibraryError(f"{path.name} is empty")


class Library:
    def __init__(self, root: Path, app: str) -> None:
        self.root = root
        self.app = app
        self.builds_dir = root / "builds"
        self.import_dir = root / "import"
        self.catalog_dir = root / "catalog"
        self.logs_dir = root / "logs"
        self.tmp_dir = root / "tmp"

    def ensure(self) -> None:
        for d in (self.root, self.builds_dir, self.import_dir, self.catalog_dir, self.logs_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    # -- confinement ---------------------------------------------------------
    def _inside(self, path: Path) -> Path:
        real = path.resolve()
        if not real.is_relative_to(self.root.resolve()):
            raise LibraryError("path leaves the firmware library")
        return real

    def build_dir(self, ident: str) -> Path:
        if not BUILD_ID_RE.match(ident):
            raise LibraryError("unknown build")
        return self._inside(self.builds_dir / ident)

    def file_path(self, build: Build, role: str) -> Path:
        f = build.file(role)
        if f is None:
            raise LibraryError(f"build {build.id} has no {role} file")
        return self._inside(self.build_dir(build.id) / f.name)

    def log_path(self, name: str) -> Path:
        if not LOG_NAME_RE.match(name):
            raise LibraryError("unknown log")
        return self._inside(self.logs_dir / name)

    # -- scratch space -------------------------------------------------------
    @contextmanager
    def scratch(self, purpose: str) -> Iterator[Path]:
        """A private directory for one job, removed by its exact path afterwards."""
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=f"{self.app}-{purpose}-", dir=self.tmp_dir))
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)

    # -- reading -------------------------------------------------------------
    def builds(self) -> list[Build]:
        out: list[Build] = []
        try:
            entries = sorted(self.builds_dir.iterdir())
        except OSError:
            return out
        for entry in entries:
            if not BUILD_ID_RE.match(entry.name):
                continue
            try:
                b = build_from_dict(json.loads((entry / SIDECAR).read_text()))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if b.id == entry.name:
                out.append(b)
        return sorted(out, key=lambda b: (b.board.lower(), b.variant, b.version), reverse=False)

    def get(self, ident: str) -> Build:
        d = self.build_dir(ident)
        try:
            b = build_from_dict(json.loads((d / SIDECAR).read_text()))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LibraryError("unknown build") from exc
        if b.id != ident:
            raise LibraryError("unknown build")
        return b

    def verify(self, build: Build) -> list[str]:
        """Re-hash every file; return the problems (empty when the build is intact)."""
        problems = []
        for f in build.files:
            path = self._inside(self.build_dir(build.id) / f.name)
            if not path.is_file():
                problems.append(f"{f.name} is missing")
            elif path.stat().st_size != f.size or file_digest(path) != f.sha256:
                problems.append(f"{f.name} does not match its recorded sha256")
        return problems

    def usage_bytes(self) -> int:
        return sum(b.size for b in self.builds())

    # -- writing -------------------------------------------------------------
    def add(
        self,
        *,
        board: str,
        board_name: str,
        version: str,
        variant: str,
        platform: str,
        method: str,
        files: list[tuple[Path, str, int | None, str | None]],  # (staged path, role, offset, md5)
        source: dict[str, Any],
        notes: str = "",
        extra: dict[str, Any] | None = None,
    ) -> Build:
        """Move staged files into a new build. Staged files must live in this library's tmp dir."""
        entries: list[BuildFile] = []
        for path, role, offset, md5 in files:
            staged = self._inside(path)
            if not staged.is_relative_to(self.tmp_dir.resolve()):
                raise LibraryError("staged files must be in the library scratch space")
            check_contents(staged, role, platform)
            if md5 is not None and file_digest(staged, "md5") != md5:
                raise LibraryError(f"{staged.name}: md5 does not match the release manifest")
            entries.append(
                BuildFile(staged.name, role, file_digest(staged), staged.stat().st_size, offset, md5)
            )
        ident = build_id(board, variant, version, [e.sha256 for e in entries])
        build = Build(
            ident,
            self.app,
            board,
            board_name,
            version,
            variant,
            platform,
            method,
            entries,
            source,
            time.time(),
            notes,
            extra or {},
        )
        validate_build(build)
        final = self.build_dir(ident)
        if final.exists():
            return self.get(ident)
        staging = Path(tempfile.mkdtemp(prefix=f"{self.app}-build-", dir=self.tmp_dir))
        try:
            for (path, *_), entry in zip(files, entries, strict=True):
                shutil.copyfile(path, staging / entry.name)
                (staging / f"{entry.name}.sha256").write_text(f"{entry.sha256}  {entry.name}\n")
            (staging / SIDECAR).write_text(json.dumps(build.to_dict(), indent=2) + "\n")
            os.replace(staging, final)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        return build

    def remove(self, ident: str) -> None:
        d = self.build_dir(ident)
        if not (d / SIDECAR).is_file():
            raise LibraryError("unknown build")
        shutil.rmtree(d)
