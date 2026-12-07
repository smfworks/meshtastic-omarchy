"""A per-device lock held for a whole flash job.

MeshCore for Omarchy and Meshtastic for Omarchy share it: before auto-discovery probes a serial
port it checks the lock, so neither app opens a board that the other is flashing (for example in
the gap between esptool's backup run and its write run). The lock files live in the user's
runtime dir and are never deleted by the apps (the dir is cleared at logout)."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

LOCK_DIR_NAME = "smfworks-flash-locks"


class FlashBusy(RuntimeError):
    pass


def lock_dir() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and os.path.isabs(runtime) and os.path.isdir(runtime):
        return Path(runtime) / LOCK_DIR_NAME
    return Path(tempfile.gettempdir()) / f"{LOCK_DIR_NAME}-{os.getuid()}"


def _path(dev: str, base: Path | None) -> Path:
    return (base or lock_dir()) / f"{Path(os.path.realpath(dev)).name}.lock"


@contextlib.contextmanager
def flash_lock(dev: str, holder: str, base: Path | None = None) -> Iterator[None]:
    path = _path(dev, base)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FlashBusy(f"{dev} is being flashed by another app") from None
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"pid": os.getpid(), "holder": holder, "since": time.time()}).encode())
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def is_flashing(dev: str, base: Path | None = None) -> bool:
    """True while some process holds the flash lock for ``dev``. Never creates anything."""
    try:
        fd = os.open(_path(dev, base), os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)
