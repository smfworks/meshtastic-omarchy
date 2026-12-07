"""Official Meshtastic firmware: GitHub releases of meshtastic/firmware.

A release ships one zip per architecture (``firmware-esp32s3-<ver>.zip`` ...). GitHub
publishes a sha256 for every asset, which is checked on download; inside the zip each
board has ``firmware-<board>-<ver>.mt.json`` with an md5 for every file and the board's
partition table, which gives the flash offsets for the OTA loader and the filesystem.
Only the chosen boards' files are kept; the zip itself is deleted afterwards.
"""

from __future__ import annotations

import json
import re
import time
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .fetch import Fetcher, FetchError
from .library import FILE_NAME_RE, Build, Library, LibraryError

APP = "meshtastic"
REPO = "meshtastic/firmware"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=20"
SOURCE_LABEL = "Meshtastic official releases (github.com/meshtastic/firmware)"
FLASHABLE_PLATFORMS = frozenset({"esp32", "esp32s3", "esp32c3", "esp32c6", "nrf52840", "rp2040", "rp2350"})
UF2_PLATFORMS = frozenset({"nrf52840", "rp2040", "rp2350"})
RECOMMENDED = (
    "heltec-v3",
    "heltec-v4",
    "tbeam",
    "t-deck",
    "station-g2",
    "rak4631",
    "t-echo",
    "heltec-mesh-node-t114",
)
FACTORY_ERASE_BOARD = "nrf52-factory-erase"
MAX_MEMBER_BYTES = 32 * 1024 * 1024

ERASE_NOTE = (
    "A full erase wipes the node's settings, channels, PKI keys and node database. It comes back "
    "with new keys, default LoRa settings (region UNSET) and no channels, so set the region and "
    "channels again before using it. The node number comes from the chip's MAC address and stays "
    "the same."
)
UPDATE_NOTE = "An update keeps settings, channels and keys."
VARIANTS_HELP = "standard, or a display variant such as inkhud or mui where the board has one"

Progress = Callable[[str, int, int | None], None]


@dataclass
class Asset:
    name: str
    size: int
    url: str
    sha256: str | None  # GitHub's published digest; None for old releases without one


@dataclass
class Release:
    tag: str
    version: str
    name: str
    prerelease: bool
    published_at: str
    url: str
    assets: list[Asset]

    def asset(self, name: str) -> Asset | None:
        return next((a for a in self.assets if a.name == name), None)


def _release_from_api(raw: dict[str, Any]) -> Release | None:
    tag = str(raw.get("tag_name", ""))
    m = re.fullmatch(r"v(\d+\.\d+\.\d+\.[0-9a-f]+)", tag)
    if not m or raw.get("draft"):
        return None
    assets = []
    for a in raw.get("assets", []):
        digest = str(a.get("digest") or "")
        assets.append(
            Asset(
                name=str(a["name"]),
                size=int(a["size"]),
                url=str(a["browser_download_url"]),
                sha256=digest.removeprefix("sha256:") if digest.startswith("sha256:") else None,
            )
        )
    return Release(
        tag,
        m.group(1),
        str(raw.get("name") or tag),
        bool(raw.get("prerelease")),
        str(raw.get("published_at", "")),
        str(raw.get("html_url", "")),
        assets,
    )


def _release_from_cache(raw: dict[str, Any]) -> Release:
    return Release(**{**raw, "assets": [Asset(**a) for a in raw["assets"]]})


class Catalog:
    app = APP
    source_label = SOURCE_LABEL
    erase_note = ERASE_NOTE
    update_note = UPDATE_NOTE

    def __init__(self, library: Library, fetcher: Fetcher | None = None) -> None:
        self.library = library
        self.fetcher = fetcher or Fetcher()

    # -- release list -----------------------------------------------------
    @property
    def _cache(self) -> Path:
        return self.library.catalog_dir / "releases.json"

    async def refresh(self) -> list[Release]:
        raw = await self.fetcher.get_json(RELEASES_URL)
        if not isinstance(raw, list):
            raise FetchError("unexpected release list")
        releases = [r for r in (_release_from_api(x) for x in raw) if r is not None]
        self.library.catalog_dir.mkdir(parents=True, exist_ok=True)
        payload = {"fetched_at": time.time(), "releases": [asdict(r) for r in releases]}
        tmp = self._cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(self._cache)
        return releases

    def cached(self) -> tuple[float | None, list[Release]]:
        try:
            payload = json.loads(self._cache.read_text())
            return float(payload["fetched_at"]), [_release_from_cache(r) for r in payload["releases"]]
        except (OSError, ValueError, KeyError, TypeError):
            return None, []

    def release(self, tag: str) -> Release:
        for r in self.cached()[1]:
            if r.tag == tag:
                return r
        raise LibraryError(f"release {tag!r} is not in the cached list; refresh the online list first")

    def latest_stable(self) -> Release:
        stable = [r for r in self.cached()[1] if not r.prerelease]
        if not stable:
            raise LibraryError("no stable release in the cached list; refresh the online list first")
        return max(stable, key=lambda r: r.published_at)

    # -- boards in a release ----------------------------------------------
    async def boards(self, tag: str) -> list[dict[str, Any]]:
        rel = self.release(tag)
        cache = self.library.catalog_dir / f"{rel.version}.targets.json"
        if cache.is_file():
            return list(json.loads(cache.read_text()))
        asset = rel.asset(f"firmware-{rel.version}.json")
        if asset is None:
            raise LibraryError(f"{tag} has no board list (firmware-{rel.version}.json)")
        raw = await self.fetcher.get_json(asset.url)
        boards = []
        for t in raw.get("targets", []):
            board, platform = str(t.get("board", "")), str(t.get("platform", ""))
            if platform in FLASHABLE_PLATFORMS and FILE_NAME_RE.match(board):
                boards.append({"board": board, "platform": platform, "variants": ["standard"]})
        if rel.asset(f"firmware-nrf52840-{rel.version}.zip"):
            boards.append(
                {"board": FACTORY_ERASE_BOARD, "platform": "nrf52840", "variants": ["factory-erase"]}
            )
        boards.sort(key=lambda b: str(b["board"]).lower())
        cache.write_text(json.dumps(boards))
        return boards

    # -- download ---------------------------------------------------------
    async def download(
        self, tag: str, boards: list[str], variants: list[str] | None = None, progress: Progress | None = None
    ) -> list[Build]:
        del variants  # Meshtastic variants are separate board targets (e.g. t-echo-inkhud)
        rel = self.release(tag)
        known = {b["board"]: b["platform"] for b in await self.boards(tag)}
        unknown = [b for b in boards if b not in known]
        if unknown:
            raise LibraryError(f"not in {tag}: {', '.join(unknown)}")
        by_platform: dict[str, list[str]] = {}
        for b in boards:
            by_platform.setdefault(known[b], []).append(b)
        built: list[Build] = []
        for platform, wanted in sorted(by_platform.items()):
            asset = rel.asset(f"firmware-{platform}-{rel.version}.zip")
            if asset is None:
                raise LibraryError(f"{tag} has no {platform} firmware archive")
            with self.library.scratch("download") as work:
                zpath = work / asset.name
                if progress:
                    progress(f"downloading {asset.name}", 0, asset.size)
                await self.fetcher.download(
                    asset.url,
                    zpath,
                    expected_sha256=asset.sha256,
                    expected_size=asset.size,
                    progress=_stage(progress, f"downloading {asset.name}"),
                )
                verified = (
                    "archive sha256 matches the digest GitHub publishes for the release asset; "
                    "every file's md5 matches the release's .mt.json"
                    if asset.sha256
                    else "this release publishes no sha256 for the archive; "
                    "file md5s match the release's .mt.json"
                )
                source = {
                    "kind": "official",
                    "repo": REPO,
                    "release": rel.tag,
                    "release_url": rel.url,
                    "asset": asset.name,
                    "url": asset.url,
                    "asset_sha256": asset.sha256,
                    "verified": verified,
                    "downloaded_at": time.time(),
                }
                with zipfile.ZipFile(zpath) as zf:
                    for n, board in enumerate(wanted):
                        if progress:
                            progress(f"unpacking {board}", 0, None)
                        # Boards share files such as mt-esp32s3-ota.bin: one directory each.
                        bdir = work / f"board-{n}"
                        bdir.mkdir()
                        if board == FACTORY_ERASE_BOARD:
                            built += self._factory_erase(zf, bdir, rel, source)
                        else:
                            built.append(self._board(zf, bdir, rel, board, platform, source))
        return built

    def _extract(self, zf: zipfile.ZipFile, name: str, work: Path) -> Path:
        if "/" in name or "\\" in name or not FILE_NAME_RE.match(name):
            raise LibraryError(f"refusing archive member {name!r}")
        info = zf.getinfo(name)
        if info.file_size > MAX_MEMBER_BYTES:
            raise LibraryError(f"{name} is unexpectedly large")
        out = work / name
        with zf.open(info) as src, out.open("xb") as dst:
            while chunk := src.read(1 << 20):
                dst.write(chunk)
        return out

    def _board(
        self, zf: zipfile.ZipFile, work: Path, rel: Release, board: str, platform: str, source: dict[str, Any]
    ) -> Build:
        prog = f"firmware-{board}-{rel.version}"
        try:
            meta = json.loads(zf.read(f"{prog}.mt.json"))
        except KeyError as exc:
            raise LibraryError(f"{board}: the archive has no {prog}.mt.json") from exc
        md5 = {f["name"]: f.get("md5") for f in meta.get("files", [])}
        mcu = str(meta.get("mcu") or platform)
        name = str(meta.get("displayName") or board)
        variant = "inkhud" if meta.get("has_inkhud") else "mui" if meta.get("has_mui") else "standard"
        files: list[tuple[Path, str, int | None, str | None]] = []
        if platform in UF2_PLATFORMS:
            fname = f"{prog}.uf2"
            files.append((self._extract(zf, fname, work), "uf2", None, md5.get(fname)))
            method = "uf2"
        else:
            parts = {
                p.get("subtype"): int(str(p["offset"]), 16) for p in meta.get("part", []) if "offset" in p
            }
            app0 = next(
                (int(str(p["offset"]), 16) for p in meta.get("part", []) if p.get("name") in ("app0", "app")),
                0x10000,
            )
            files.append(
                (self._extract(zf, f"{prog}.factory.bin", work), "factory", 0, md5.get(f"{prog}.factory.bin"))
            )
            files.append((self._extract(zf, f"{prog}.bin", work), "update", app0, md5.get(f"{prog}.bin")))
            ota_name, fs_name = f"mt-{mcu}-ota.bin", f"littlefs-{board}-{rel.version}.bin"
            if "ota_1" in parts and ota_name in zf.namelist():
                files.append((self._extract(zf, ota_name, work), "ota", parts["ota_1"], md5.get(ota_name)))
            if "spiffs" in parts and fs_name in zf.namelist():
                files.append(
                    (self._extract(zf, fs_name, work), "littlefs", parts["spiffs"], md5.get(fs_name))
                )
            method = "esptool"
        return self.library.add(
            board=board,
            board_name=name,
            version=rel.version,
            variant=variant,
            platform=mcu,
            method=method,
            files=files,
            source={**source, "member": f"{prog}.*"},
            extra={"hw_model": meta.get("hwModelSlug"), "support_level": meta.get("supportLevel")},
        )

    def _factory_erase(
        self, zf: zipfile.ZipFile, work: Path, rel: Release, source: dict[str, Any]
    ) -> list[Build]:
        out = []
        for name in zf.namelist():
            m = re.fullmatch(r"Meshtastic_nRF52_factory_erase_v\d+_(S140_[\d.]+)\.uf2", name)
            if not m:
                continue
            out.append(
                self.library.add(
                    board=FACTORY_ERASE_BOARD,
                    board_name=f"nRF52 factory erase ({m.group(1).replace('_', ' ')} bootloaders)",
                    version=rel.version,
                    variant=f"factory-erase-{m.group(1).lower()}",
                    platform="nrf52840",
                    method="uf2",
                    files=[(self._extract(zf, name, work), "uf2", None, None)],
                    source={
                        **source,
                        "member": name,
                        "verified": "archive sha256 matches the digest GitHub publishes for the release "
                        "asset (the release has no per-file checksum for this erase UF2)",
                    },
                    notes=(
                        "Wipes the nRF52 flash, including settings and keys. Copy it first, wait for the "
                        "drive to come back, then copy the firmware UF2. Pick the one whose SoftDevice "
                        "matches INFO_UF2.TXT on the board's drive."
                    ),
                )
            )
        return out

    def recommended_boards(self) -> list[str]:
        return [*RECOMMENDED, FACTORY_ERASE_BOARD]

    def recommended_sets(self) -> list[tuple[str, list[str], list[str] | None]]:
        """(release tag, boards, variants) to download for "Download recommended set"."""
        return [(self.latest_stable().tag, self.recommended_boards(), None)]


def _stage(progress: Progress | None, stage: str) -> Callable[[int, int | None], None] | None:
    if progress is None:
        return None
    report = progress

    def on_bytes(done: int, total: int | None) -> None:
        report(stage, done, total)

    return on_bytes


def import_groups(paths: list[Path]) -> list[dict[str, Any]]:
    """Group imported files into builds.

    Official Meshtastic files are recognised by name. A ``.mt.json`` next to a factory image
    supplies the OTA and filesystem offsets and md5s, the same as a download. Anything else
    becomes a single-file build whose role comes from its contents.
    """
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    singles: list[dict[str, Any]] = []
    metas: dict[tuple[str, str], dict[str, Any]] = {}
    ota: dict[str, Path] = {}
    for path in paths:
        name = path.name
        m = re.fullmatch(r"firmware-(?P<board>.+?)-(?P<ver>\d+\.\d+\.\d+\.[0-9a-f]+)\.mt\.json", name)
        if m:
            try:
                metas[(m["board"], m["ver"])] = json.loads(path.read_text())
            except (OSError, ValueError):
                pass
            continue
        m2 = re.fullmatch(r"mt-(?P<mcu>esp32\w*)-ota\.bin", name)
        if m2:
            ota[m2["mcu"]] = path
            continue
        m3 = re.fullmatch(
            r"(?P<kind>firmware|littlefs)-(?P<board>.+?)-(?P<ver>\d+\.\d+\.\d+\.[0-9a-f]+)"
            r"(?P<ext>\.factory\.bin|\.bin|\.uf2)",
            name,
        )
        if not m3:
            singles.append(
                {"files": [(path, None, None, None)], "board": "", "version": "", "variant": "imported"}
            )
            continue
        g = groups.setdefault(
            (m3["board"], m3["ver"]), {"board": m3["board"], "version": m3["ver"], "files": []}
        )
        role = (
            "littlefs"
            if m3["kind"] == "littlefs"
            else {".factory.bin": "factory", ".bin": "update", ".uf2": "uf2"}[m3["ext"]]
        )
        g["files"].append((path, role, None, None))
    out = []
    for key, g in groups.items():
        meta = metas.get(key, {})
        md5 = {f["name"]: f.get("md5") for f in meta.get("files", [])}
        parts = {p.get("subtype"): int(str(p["offset"]), 16) for p in meta.get("part", []) if "offset" in p}
        files = []
        for path, role, _, _ in g["files"]:
            offset = {"factory": 0, "update": 0x10000, "littlefs": parts.get("spiffs")}.get(role)
            if role == "littlefs" and offset is None:
                continue  # without the partition table the filesystem offset is unknown
            files.append((path, role, offset, md5.get(path.name)))
        mcu = str(meta.get("mcu", ""))
        if mcu in ota and "ota_1" in parts and any(f[1] == "factory" for f in files):
            files.append((ota[mcu], "ota", parts["ota_1"], md5.get(ota[mcu].name)))
        variant = "inkhud" if meta.get("has_inkhud") else "mui" if meta.get("has_mui") else "standard"
        out.append(
            {
                **g,
                "files": files,
                "variant": variant,
                "board_name": meta.get("displayName", g["board"]),
                "manifest": bool(meta),
            }
        )
    return out + singles
