"""Offline glyphs and sprites for the Protomaps basemap style.

Pinned to a commit of protomaps/basemaps-assets (fonts under the SIL Open
Font License, sprites BSD-3-Clause) and checked by SHA-256.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import tarfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

ASSETS_COMMIT = "028c18f713baecad011301ff7a69acc39bcc2ae7"
ASSETS_URL = f"https://codeload.github.com/protomaps/basemaps-assets/tar.gz/{ASSETS_COMMIT}"
ASSETS_SHA256 = "57e40e8c512bd8042d0a3a251f19d0d1c8523ad963c666c3c6643bada4dc92d0"
FONTS = ("Noto Sans Regular", "Noto Sans Medium", "Noto Sans Italic")
SPRITE_FLAVOR = "dark"


def assets_ready(assets_dir: Path) -> bool:
    return (
        all((assets_dir / "fonts" / f / "0-255.pbf").is_file() for f in FONTS)
        and (assets_dir / "sprites" / "v4" / f"{SPRITE_FLAVOR}.json").is_file()
    )


def _download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("assets must come over https")
    with urllib.request.urlopen(url, timeout=120) as resp:  # noqa: S310 - https enforced above
        data: bytes = resp.read()
    return data


def install_assets(
    assets_dir: Path, fetch: Callable[[str], bytes] = _download, log: Callable[[str], None] = print
) -> None:
    if assets_ready(assets_dir):
        log("map fonts and sprites already installed")
        return
    log("downloading map fonts and sprites")
    blob = fetch(ASSETS_URL)
    digest = hashlib.sha256(blob).hexdigest()
    if digest != ASSETS_SHA256:
        raise RuntimeError(f"basemaps-assets checksum mismatch (got {digest[:12]}…)")
    staging = assets_dir.with_name(assets_dir.name + ".staging")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    root = f"basemaps-assets-{ASSETS_COMMIT}/"
    wanted = (*(f"{root}fonts/{f}/" for f in FONTS), f"{root}sprites/v4/", f"{root}fonts/OFL.txt")
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile() or not member.name.startswith(wanted):
                continue
            rel = Path(member.name[len(root) :])
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError("unsafe path in assets archive")
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            if src is None:
                continue
            with src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    shutil.rmtree(assets_dir, ignore_errors=True)
    staging.rename(assets_dir)
    log(f"map assets installed in {assets_dir}")
