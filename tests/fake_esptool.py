#!/usr/bin/env python3
"""Stands in for ``python -m esptool`` in tests. Prints what esptool 5 prints (with its
ANSI progress lines) and records its argv. Scenarios: ok, unverified, fatal, wrong-chip."""

from __future__ import annotations

import argparse
import json
import struct
import sys
import time


def main() -> int:
    outer = argparse.ArgumentParser()
    outer.add_argument("--scenario", default="ok")
    outer.add_argument("--record")
    known, rest = outer.parse_known_args()
    if known.record:
        with open(known.record, "a") as fh:
            fh.write(json.dumps(rest) + "\n")
    chip = rest[rest.index("--chip") + 1] if "--chip" in rest else "esp32s3"
    out = sys.stdout
    out.write("esptool v5.7.0\nConnecting....\n")
    if known.scenario == "wrong-chip":
        out.write(f"A fatal error occurred: This chip is ESP32, not {chip.upper()}. Wrong chip argument?\n")
        return 2
    out.write("Chip type:          ESP32-S3 (QFN56) (revision v0.2)\n")
    out.write("MAC:                24:58:7c:00:00:01\n")
    if "flash-id" in rest:
        out.write("Detected flash size: 8MB\nHard resetting via RTS pin...\n")
        return 0
    if "read-flash" in rest:
        path = rest[-1]
        image = bytearray(b"\xff" * 0x9000)
        image[0] = 0xE9
        struct.pack_into("<H", image, 12, 9)
        image[0x8000:0x8002] = b"\xaa\x50"
        with open(path, "wb") as fh:
            fh.write(image)
        for pct in (0, 50, 100):
            out.write(f"\r\x1b[2KReading from 0x00000000 \u2501\u2501\u2501 {pct:.1f}% {pct}/100 bytes...")
            out.flush()
        out.write(f"\nRead {len(image)} bytes from 0x00000000 in 0.1 seconds\n")
        return 0
    if "write-flash" in rest:
        idx = rest.index("write-flash") + 1
        pairs = [a for a in rest[idx:] if a != "--erase-all"]
        if "--erase-all" in rest:
            out.write("Erasing flash (this may take a while)...\n")
        if known.scenario == "fatal":
            out.write(
                "A fatal error occurred: Serial data stream stopped: Possible serial noise or corruption.\n"
            )
            return 2
        for off, path in zip(pairs[::2], pairs[1::2], strict=True):
            for pct in (0, 50, 100):
                out.write(f"\r\x1b[2KWriting at {off} \u2501\u2501 {pct:.1f}% {pct}/100 bytes...")
                out.flush()
                time.sleep(0.01)
            out.write(f"\nWrote 4096 bytes at {off} in 0.1 seconds.\n")
            if known.scenario != "unverified":
                out.write("Hash of data verified.\n")
        out.write("Hard resetting via RTS pin...\n")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
