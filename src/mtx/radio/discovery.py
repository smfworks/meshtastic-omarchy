"""Find a Meshtastic radio on USB serial without disturbing anything else.

Rules (each covered by a test):

* A port another process has open (for example mcxd, the MeshCore daemon) is
  skipped: we never write to it and never take it.
* Ports in ``radio.ignore_ports`` are skipped.
* Ports another app is flashing (the shared flash lock, see ``mtx.flash.portlock``) are skipped.
* A port is opened exactly the way the official ``meshtastic`` library opens
  it (HUPCL cleared, 115200 baud, exclusive). DTR and RTS are never written,
  so an ESP32 auto-reset circuit sees no edge from us beyond what the library
  itself does, and nothing can drop a board into its bootloader.
* Identification is the Meshtastic stream handshake: we send
  ``ToRadio.want_config_id`` and accept the port only if a framed
  ``FromRadio`` comes back. This is a local serial exchange; nothing is
  transmitted over LoRa. MeshCore and other firmware do not answer it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import random
import termios
import time
from collections.abc import Iterable
from pathlib import Path

import serial  # type: ignore[import-untyped]
from meshtastic.protobuf import mesh_pb2

from mtx.config import list_candidate_ports
from mtx.flash.portlock import is_flashing

log = logging.getLogger("mtx.discovery")

START1 = 0x94
START2 = 0xC3
WAKE = bytes([START2] * 32)
BAUD = 115200


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def ports_in_use(candidates: Iterable[str], proc: Path = Path("/proc")) -> set[str]:
    """Real device paths from ``candidates`` that another process holds open."""
    wanted = {_real(c) for c in candidates}
    if not wanted:
        return set()
    held: set[str] = set()
    me = str(os.getpid())
    try:
        pids = [p for p in proc.iterdir() if p.name.isdigit() and p.name != me]
    except OSError:
        return held
    for pid in pids:
        try:
            fds = list((pid / "fd").iterdir())
        except OSError:
            continue  # gone, or another user's process
        for fd in fds:
            with contextlib.suppress(OSError):
                target = os.readlink(fd)
                if target in wanted:
                    held.add(target)
    return held


def frame(to_radio: mesh_pb2.ToRadio) -> bytes:
    body: bytes = to_radio.SerializeToString()
    return bytes([START1, START2, (len(body) >> 8) & 0xFF, len(body) & 0xFF]) + body


def read_frames(data: bytes) -> list[bytes]:
    """Complete stream frames in ``data`` (debug text between them is skipped)."""
    out: list[bytes] = []
    i = 0
    while i + 4 <= len(data):
        if data[i] != START1 or data[i + 1] != START2:
            i += 1
            continue
        size = (data[i + 2] << 8) | data[i + 3]
        if size > 512:
            i += 1
            continue
        if i + 4 + size > len(data):
            break
        out.append(data[i + 4 : i + 4 + size])
        i += 4 + size
    return out


def _clear_hupcl(path: str) -> None:
    with open(path, "rb", buffering=0) as fh:
        attrs = termios.tcgetattr(fh)
        attrs[2] &= ~termios.HUPCL
        termios.tcsetattr(fh, termios.TCSAFLUSH, attrs)


def open_like_meshtastic(path: str, timeout: float = 0.2) -> serial.Serial:
    """Open ``path`` exactly as ``meshtastic.serial_interface`` does."""
    _clear_hupcl(path)
    time.sleep(0.1)
    return serial.Serial(path, BAUD, exclusive=True, timeout=timeout, write_timeout=1)


def probe(path: str, timeout_s: float = 4.0) -> bool:
    """True if a Meshtastic node answers the stream handshake on ``path``."""
    nonce = random.randint(1, 0xFFFFFFFF)  # noqa: S311 - a request id, not a secret
    try:
        port = open_like_meshtastic(path)
    except (OSError, serial.SerialException) as exc:
        log.debug("probe %s: cannot open: %s", path, exc)
        return False
    try:
        port.write(WAKE)
        time.sleep(0.1)
        port.write(frame(mesh_pb2.ToRadio(want_config_id=nonce)))
        deadline = time.monotonic() + timeout_s
        buf = b""
        while time.monotonic() < deadline:
            chunk = port.read(256)
            if not chunk:
                continue
            buf += chunk
            for body in read_frames(buf):
                msg = mesh_pb2.FromRadio()
                try:
                    msg.ParseFromString(body)
                except Exception:  # noqa: S112 - not a Meshtastic frame; keep reading
                    continue
                if msg.HasField("my_info") or msg.config_complete_id == nonce or msg.HasField("metadata"):
                    return True
            buf = buf[-1024:]
        return False
    except (OSError, serial.SerialException) as exc:
        log.debug("probe %s: %s", path, exc)
        return False
    finally:
        with contextlib.suppress(Exception):
            port.close()


def find_port(
    ignore: Iterable[str] = (), candidates: list[str] | None = None
) -> tuple[str | None, list[str]]:
    """First Meshtastic serial port, plus a note for each port passed over."""
    ports = list_candidate_ports() if candidates is None else candidates
    ignored = {_real(p) for p in ignore}
    busy = ports_in_use(ports)
    notes: list[str] = []
    for path in ports:
        real = _real(path)
        if real in ignored or path in ignore:
            notes.append(f"{path}: in radio.ignore_ports")
            continue
        if real in busy:
            notes.append(f"{path}: open in another program (left alone)")
            continue
        if is_flashing(real):
            notes.append(f"{path}: being flashed (left alone)")
            continue
        if probe(path):
            return path, notes
        notes.append(f"{path}: no Meshtastic answer")
    return None, notes
