"""Fakes for the Flash feature: sysfs/dev/proc trees, firmware images, an HTTP transport.

Nothing here touches a real device: every path lives under a pytest tmp dir."""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import sys
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mtx.flash.devices import Roots

FAKE_ESPTOOL = Path(__file__).with_name("fake_esptool.py")


def esp_bytes(chip_id: int = 9, size: int = 0x4000, full: bool = False, esp32_pad: bool = False) -> bytes:
    """An ESP image: 0xE9 header with chip_id at +12; merged images get a partition table at 0x8000."""
    size = max(size, 0x9000 if full else 0x100)
    data = bytearray(b"\xff" * size)
    start = 0x1000 if esp32_pad else 0
    data[start] = 0xE9
    struct.pack_into("<H", data, start + 12, chip_id)
    if full:
        data[0x8000:0x8002] = b"\xaa\x50"
    return bytes(data)


def uf2_bytes(family: int = 0xADA52840, blocks: int = 4) -> bytes:
    out = bytearray()
    for i in range(blocks):
        block = bytearray(512)
        struct.pack_into(
            "<8I", block, 0, 0x0A324655, 0x9E5D5157, 0x2000, 0x26000 + i * 256, 256, i, blocks, family
        )
        struct.pack_into("<I", block, 508, 0x0AB16F30)
        out += block
    return bytes(out)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


@dataclass
class FakeTree:
    """A fake /sys, /dev, /proc and mount root."""

    base: Path
    roots: Roots = field(init=False)

    def __post_init__(self) -> None:
        self.roots = Roots(self.base / "sys", self.base / "dev", self.base / "proc", self.base / "mnt")
        for p in (
            self.roots.sys / "class" / "tty",
            self.roots.sys / "block",
            self.roots.dev / "serial" / "by-id",
            self.roots.proc,
            self.roots.mnt,
        ):
            p.mkdir(parents=True, exist_ok=True)
        (self.roots.proc / "mounts").write_text("")

    def add_serial(
        self, name: str, vid: str, pid: str, by_id: str = "", product: str = "", bus: str = "3-2"
    ) -> str:
        usb = self.roots.sys / "devices" / "usb3" / bus
        iface = usb / f"{bus}:1.0" / name
        iface.mkdir(parents=True, exist_ok=True)
        for key, value in (
            ("idVendor", vid),
            ("idProduct", pid),
            ("product", product),
            ("manufacturer", "Test"),
            ("serial", "0001"),
        ):
            (usb / key).write_text(value + "\n")
        (self.roots.sys / "class" / "tty" / name).mkdir(exist_ok=True)
        os.symlink(iface, self.roots.sys / "class" / "tty" / name / "device")
        dev = self.roots.dev / name
        dev.write_text("")
        if by_id:
            os.symlink(f"../../{name}", self.roots.dev / "serial" / "by-id" / by_id)
            return str(self.roots.dev / "serial" / "by-id" / by_id)
        return str(dev)

    def hold(self, name: str, pid: int, comm: str) -> None:
        fd = self.roots.proc / str(pid) / "fd"
        fd.mkdir(parents=True, exist_ok=True)
        (self.roots.proc / str(pid) / "comm").write_text(comm + "\n")
        os.symlink(str(self.roots.dev / name), fd / "3")

    def add_uf2_drive(self, dev: str, mount: str, info: str) -> Path:
        path = self.roots.mnt / mount.lstrip("/")
        path.mkdir(parents=True, exist_ok=True)
        (path / "INFO_UF2.TXT").write_text(info)
        with (self.roots.proc / "mounts").open("a") as fh:
            fh.write(f"{dev} {mount} vfat rw 0 0\n")
        return path

    def add_block(self, name: str, sectors: int, removable: bool = True, model: str = "Board") -> None:
        base = self.roots.sys / "block" / name
        (base / "device").mkdir(parents=True, exist_ok=True)
        (base / "removable").write_text("1\n" if removable else "0\n")
        (base / "size").write_text(f"{sectors}\n")
        (base / "device" / "vendor").write_text("Adafruit\n")
        (base / "device" / "model").write_text(model + "\n")


def esptool_cmd(scenario: str, record: Path) -> tuple[str, ...]:
    return (sys.executable, str(FAKE_ESPTOOL), "--scenario", scenario, "--record", str(record))


class FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status = status
        self.headers = headers
        self._body = body

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        for i in range(0, len(self._body), 1 << 16):
            yield self._body[i : i + (1 << 16)]


class FakeTransport:
    """Serves canned responses by URL and records every URL asked for."""

    def __init__(self, routes: dict[str, tuple[int, bytes, dict[str, str]]]) -> None:
        self.routes = routes
        self.requested: list[str] = []

    @asynccontextmanager
    async def open(self, url: str, accept: str) -> AsyncIterator[FakeResponse]:
        self.requested.append(url)
        status, body, headers = self.routes.get(url, (404, b"", {}))
        yield FakeResponse(status, body, headers)


VERSION = "2.7.26.54e0d8d"
TAG = f"v{VERSION}"
API = "https://api.github.com/repos/meshtastic/firmware/releases?per_page=20"
DL = f"https://github.com/meshtastic/firmware/releases/download/{TAG}"


def meshtastic_esp32s3_zip(board: str = "heltec-v3") -> tuple[bytes, dict[str, bytes]]:
    """A firmware-esp32s3 zip shaped like the official one: per-board files and .mt.json
    manifests, plus the OTA loader every board shares (as in the real archive)."""
    files, metas = _esp32s3_board(board)
    other, other_meta = _esp32s3_board("heltec-v4")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in {**files, **other}.items():
            zf.writestr(name, data)
        for name, meta in {**metas, **other_meta}.items():
            zf.writestr(name, json.dumps(meta))
    return buf.getvalue(), files


def _esp32s3_board(board: str) -> tuple[dict[str, bytes], dict[str, Any]]:
    prog = f"firmware-{board}-{VERSION}"
    files = {
        f"{prog}.factory.bin": esp_bytes(9, 0x9000, full=True),
        f"{prog}.bin": esp_bytes(9, 0x3000),
        f"littlefs-{board}-{VERSION}.bin": b"\x00" * 4096,
        "mt-esp32s3-ota.bin": esp_bytes(9, 0x2000),
    }
    meta = {
        "board": board,
        "mcu": "esp32s3",
        "displayName": "Heltec V3",
        "files": [{"name": n, "md5": md5(b)} for n, b in files.items()],
        "part": [
            {"name": "app0", "subtype": "ota_0", "offset": "0x10000"},
            {"name": "app1", "subtype": "ota_1", "offset": "0x650000"},
            {"name": "spiffs", "subtype": "spiffs", "offset": "0x670000"},
        ],
    }
    return files, {f"{prog}.mt.json": meta}


def meshtastic_nrf_zip(board: str = "rak4631") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        uf2 = uf2_bytes()
        zf.writestr(f"firmware-{board}-{VERSION}.uf2", uf2)
        meta = {
            "board": board,
            "mcu": "nrf52840",
            "displayName": "RAK WisBlock 4631",
            "files": [{"name": f"firmware-{board}-{VERSION}.uf2", "md5": md5(uf2)}],
        }
        zf.writestr(f"firmware-{board}-{VERSION}.mt.json", json.dumps(meta))
        zf.writestr("Meshtastic_nRF52_factory_erase_v3_S140_6.1.0.uf2", uf2_bytes(blocks=2))
        zf.writestr("Meshtastic_nRF52_factory_erase_v3_S140_7.3.0.uf2", uf2_bytes(blocks=2))
    return buf.getvalue()


def meshtastic_routes(tamper: bool = False) -> dict[str, tuple[int, bytes, dict[str, str]]]:
    s3, _ = meshtastic_esp32s3_zip()
    nrf = meshtastic_nrf_zip()
    targets = {
        "targets": [
            {"board": "heltec-v3", "platform": "esp32s3"},
            {"board": "heltec-v4", "platform": "esp32s3"},
            {"board": "rak4631", "platform": "nrf52840"},
        ]
    }
    tj = json.dumps(targets).encode()

    def asset(name: str, data: bytes) -> dict[str, Any]:
        return {
            "name": name,
            "size": len(data),
            "browser_download_url": f"{DL}/{name}",
            "digest": "sha256:" + sha256(data if not (tamper and name.endswith(".zip")) else b"other"),
        }

    release = {
        "tag_name": TAG,
        "name": f"Meshtastic Firmware {VERSION} Beta",
        "prerelease": False,
        "draft": False,
        "published_at": "2026-11-20T12:00:00Z",
        "html_url": f"https://github.com/meshtastic/firmware/releases/tag/{TAG}",
        "assets": [
            asset(f"firmware-esp32s3-{VERSION}.zip", s3),
            asset(f"firmware-nrf52840-{VERSION}.zip", nrf),
            asset(f"firmware-{VERSION}.json", tj),
        ],
    }
    cdn = "https://release-assets.githubusercontent.com/github-production-release-asset/1"
    routes: dict[str, tuple[int, bytes, dict[str, str]]] = {API: (200, json.dumps([release]).encode(), {})}
    for name, data in (
        (f"firmware-esp32s3-{VERSION}.zip", s3),
        (f"firmware-nrf52840-{VERSION}.zip", nrf),
        (f"firmware-{VERSION}.json", tj),
    ):
        routes[f"{DL}/{name}"] = (302, b"", {"Location": f"{cdn}/{name}?sig=x"})
        routes[f"{cdn}/{name}?sig=x"] = (200, data, {})
    return routes
