"""Recognise firmware files by their contents, not their names."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path

# esp_image_header_t: magic 0xE9 at byte 0, chip_id (uint16 LE) at byte 12. Merged/factory
# images for the original ESP32 carry 0x1000 bytes of 0xFF before the bootloader header.
ESP_MAGIC = 0xE9
ESP_CHIP_IDS = {
    0x0000: "esp32",
    0x0002: "esp32s2",
    0x0005: "esp32c3",
    0x0009: "esp32s3",
    0x000C: "esp32c2",
    0x000D: "esp32c6",
    0x0010: "esp32h2",
    0x0012: "esp32p4",
    0x0017: "esp32c5",
}
ESP_CHIPS = frozenset(ESP_CHIP_IDS.values())

UF2_MAGIC_START0 = 0x0A324655
UF2_MAGIC_START1 = 0x9E5D5157
UF2_MAGIC_END = 0x0AB16F30
UF2_FLAG_FAMILY = 0x00002000
UF2_FAMILIES = {
    0xADA52840: "nrf52840",
    0x1B57745F: "nrf52",
    0xE48BFF56: "rp2040",
    0xE48BFF59: "rp2350",
    0xE48BFF5A: "rp2350",
    0xE48BFF5B: "rp2350",
}
UF2_FAMILIES_ESP = {0x1C5F21B0: "esp32", 0xC47E5767: "esp32s3", 0xD42BA06C: "esp32c3"}


class ImageError(ValueError):
    pass


@dataclass(frozen=True)
class EspImage:
    chip: str
    header_offset: int  # 0 for an app or S3/C3 merged image, 0x1000 for an ESP32 merged image


def esp_image(path: Path) -> EspImage:
    with path.open("rb") as fh:
        head = fh.read(0x1000 + 16)
    for offset in (0, 0x1000):
        if len(head) >= offset + 16 and head[offset] == ESP_MAGIC:
            if offset == 0x1000 and head[:offset].strip(b"\xff"):
                break
            chip_id = struct.unpack_from("<H", head, offset + 12)[0]
            chip = ESP_CHIP_IDS.get(chip_id)
            if chip is None:
                raise ImageError(f"{path.name}: unknown ESP chip id {chip_id:#x}")
            return EspImage(chip, offset)
    raise ImageError(f"{path.name}: not an ESP32 firmware image (no 0xE9 image header)")


PARTITION_TABLE_OFFSET = 0x8000
PARTITION_MAGIC = b"\xaa\x50"


def is_full_esp_image(path: Path) -> bool:
    """A merged/factory image (bootloader + partition table + app) to write at 0x0, as
    opposed to an app-only update image. Merged images carry the partition table at 0x8000."""
    with path.open("rb") as fh:
        fh.seek(PARTITION_TABLE_OFFSET)
        return fh.read(2) == PARTITION_MAGIC


@dataclass(frozen=True)
class Uf2Image:
    family: str
    blocks: int


def uf2_image(path: Path) -> Uf2Image:
    size = path.stat().st_size
    if size == 0 or size % 512:
        raise ImageError(f"{path.name}: a UF2 file is a whole number of 512-byte blocks")
    families: set[int] = set()
    blocks = 0
    with path.open("rb") as fh:
        while block := fh.read(512):
            m0, m1, flags, _addr, _plen, _num, _total, family = struct.unpack_from("<8I", block)
            (end,) = struct.unpack_from("<I", block, 508)
            if m0 != UF2_MAGIC_START0 or m1 != UF2_MAGIC_START1 or end != UF2_MAGIC_END:
                raise ImageError(f"{path.name}: bad UF2 block {blocks}")
            if flags & UF2_FLAG_FAMILY:
                families.add(family)
            blocks += 1
    names = {UF2_FAMILIES.get(f) or UF2_FAMILIES_ESP.get(f) or f"{f:#010x}" for f in families}
    if len(names) > 1:
        raise ImageError(f"{path.name}: UF2 mixes families {sorted(names)}")
    return Uf2Image(names.pop() if names else "unknown", blocks)


def file_digest(path: Path, algorithm: str = "sha256") -> str:
    h = hashlib.new(algorithm)
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()
