"""Cheap, no-RF checks used to retry a radio sooner than the backoff: is a loopback TCP API
listening (meshtasticd), and is the CH341 MeshStick plugged in? Neither opens the radio."""

from __future__ import annotations

from pathlib import Path

MESHSTICK_USB_ID = ("1a86", "5512")
USB_SYSFS = Path("/sys/bus/usb/devices")


def _listening_rows(table: Path) -> list[str]:
    try:
        return [line.split()[1] for line in table.read_text().splitlines()[1:] if line.split()[3] == "0A"]
    except (OSError, IndexError):
        return []


def loopback_listening(host: str, port: int, proc: Path = Path("/proc/net")) -> bool:
    """True if a socket listens on a loopback host:port. Reads /proc/net/tcp{,6}; opens no connection
    (meshtasticd serves one API client, so a probe connection could disturb the app's link)."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    want = f"{port:04X}"
    for name in ("tcp", "tcp6"):
        for local in _listening_rows(proc / name):
            addr, _, p = local.rpartition(":")
            if p.upper() == want and (
                set(addr) <= {"0"} or addr.upper().endswith(("0100007F", "00000000000000000000000001000000"))
            ):
                return True
    return False


def meshstick_present(root: Path = USB_SYSFS) -> bool:
    for d in root.iterdir() if root.is_dir() else ():
        try:
            vid = (d / "idVendor").read_text().strip().lower()
            pid = (d / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if (vid, pid) == MESHSTICK_USB_ID:
            return True
    return False
