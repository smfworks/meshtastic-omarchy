"""What is plugged in. Listing reads sysfs, /dev and /proc only: it never opens a port,
so it cannot reset a board. Chip detection and mounting are separate, explicit actions."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

TTY_RE = re.compile(r"^tty(USB|ACM)\d+$")
BLOCK_RE = re.compile(r"^sd[a-z]+$")


@dataclass(frozen=True)
class UsbId:
    bridge: str
    family: str  # "esp32", "nrf52", "rp2040" or "unknown"
    boards: str


# Board hints are what these USB ids usually are; the chip is only known after detection.
USB_IDS: dict[tuple[str, str | None], UsbId] = {
    ("10c4", "ea60"): UsbId(
        "Silicon Labs CP210x USB-UART",
        "esp32",
        "Heltec V3, T-Beam, Heltec Wireless Stick and other ESP32 boards",
    ),
    ("1a86", "55d4"): UsbId(
        "WCH CH9102 USB-UART", "esp32", "T-Beam 1.2, Station G2, LilyGo T3S3 and other ESP32 boards"
    ),
    ("1a86", "55d3"): UsbId("WCH CH343 USB-UART", "esp32", "ESP32 boards"),
    ("1a86", "7523"): UsbId("WCH CH340 USB-UART", "esp32", "older ESP32 boards"),
    ("0403", "6001"): UsbId("FTDI USB-UART", "esp32", "ESP32 boards with an FTDI bridge"),
    ("303a", "1001"): UsbId(
        "Espressif native USB (JTAG/serial)",
        "esp32",
        "ESP32-S3/C3/C6 boards such as Heltec V4, T-Deck, Heltec Wireless Tracker",
    ),
    ("303a", None): UsbId(
        "Espressif native USB (app USB stack)",
        "esp32",
        "ESP32-S3 boards; hold BOOT while plugging in if flashing cannot connect",
    ),
    ("239a", None): UsbId(
        "Adafruit nRF52 bootloader or app",
        "nrf52",
        "RAK4631, LilyGo T-Echo, Heltec T114 and other nRF52840 boards",
    ),
    ("2886", None): UsbId("Seeed Studio", "nrf52", "Seeed Wio Tracker L1, SenseCAP T1000-E, XIAO nRF52840"),
    ("1915", None): UsbId("Nordic Semiconductor", "nrf52", "nRF52 boards"),
    ("2e8a", None): UsbId(
        "Raspberry Pi RP2040/RP2350", "rp2040", "RP2040 boards such as RAK11310 or a Pico with a LoRa module"
    ),
}
UNKNOWN_USB = UsbId("unknown USB serial device", "unknown", "")


def usb_id(vid: str, pid: str) -> UsbId:
    return USB_IDS.get((vid, pid)) or USB_IDS.get((vid, None)) or UNKNOWN_USB


@dataclass
class SerialDevice:
    path: str  # stable path to use: /dev/serial/by-id/... when there is one
    dev: str  # /dev/ttyUSB0
    by_id: str
    vid: str
    pid: str
    manufacturer: str
    product: str
    serial: str
    usb_path: str  # sysfs bus position, e.g. "3-2"
    bridge: str
    family: str
    boards: str
    held_by: list[str] = field(default_factory=list)

    @property
    def held_by_others(self) -> list[str]:
        return [h for h in self.held_by if not h.startswith("this app")]


@dataclass
class Uf2Drive:
    mount: str
    model: str
    board_id: str
    softdevice: str
    info: str


@dataclass
class BlockDevice:
    dev: str
    label: str
    size_bytes: int
    vendor: str
    model: str
    mounted_at: str


@dataclass(frozen=True)
class Roots:
    """Filesystem roots, replaceable in tests."""

    sys: Path = Path("/sys")
    dev: Path = Path("/dev")
    proc: Path = Path("/proc")
    mnt: Path = Path("/")  # mount points from /proc/mounts are resolved under this


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _usb_dir(device_link: Path) -> Path | None:
    try:
        here = device_link.resolve()
    except OSError:
        return None
    for candidate in (here, *here.parents):
        if (candidate / "idVendor").exists():
            return candidate
    return None


def _by_id_links(roots: Roots) -> dict[str, str]:
    links: dict[str, str] = {}
    by_id = roots.dev / "serial" / "by-id"
    try:
        entries = sorted(by_id.iterdir())
    except OSError:
        return links
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        links[Path(target).name] = str(entry)
    return links


def holders(dev_paths: list[str], roots: Roots = Roots()) -> dict[str, list[str]]:
    """Which processes have each device open: {"/dev/ttyUSB0": ["mcxd (pid 812)"]}."""
    wanted = {p: p for p in dev_paths}
    found: dict[str, list[str]] = {p: [] for p in dev_paths}
    me = os.getpid()
    try:
        pids = [d for d in os.listdir(roots.proc) if d.isdigit()]
    except OSError:
        return found
    for pid in pids:
        fd_dir = roots.proc / pid / "fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd_dir / fd)
            except OSError:
                continue
            if target in wanted:
                name = _read(roots.proc / pid / "comm") or "unknown"
                label = f"this app ({name}, pid {pid})" if int(pid) == me else f"{name} (pid {pid})"
                if label not in found[target]:
                    found[target].append(label)
    return found


def list_serial(roots: Roots = Roots()) -> list[SerialDevice]:
    tty_dir = roots.sys / "class" / "tty"
    try:
        names = sorted(n for n in os.listdir(tty_dir) if TTY_RE.match(n))
    except OSError:
        return []
    by_id = _by_id_links(roots)
    devices: list[SerialDevice] = []
    for name in names:
        usb = _usb_dir(tty_dir / name / "device")
        vid = _read(usb / "idVendor").lower() if usb else ""
        pid = _read(usb / "idProduct").lower() if usb else ""
        ident = usb_id(vid, pid)
        dev = str(roots.dev / name)
        link = by_id.get(name, "")
        devices.append(
            SerialDevice(
                path=link or dev,
                dev=dev,
                by_id=link,
                vid=vid,
                pid=pid,
                manufacturer=_read(usb / "manufacturer") if usb else "",
                product=_read(usb / "product") if usb else "",
                serial=_read(usb / "serial") if usb else "",
                usb_path=usb.name if usb else "",
                bridge=ident.bridge,
                family=ident.family,
                boards=ident.boards,
            )
        )
    held = holders([d.dev for d in devices], roots)
    for d in devices:
        d.held_by = held.get(d.dev, [])
    return devices


def _unescape_mount(field_: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field_)


def _mounts(roots: Roots) -> dict[str, str]:
    """device -> mount point."""
    out: dict[str, str] = {}
    for line in _read(roots.proc / "mounts").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out.setdefault(_unescape_mount(parts[0]), _unescape_mount(parts[1]))
    return out


def parse_uf2_info(text: str) -> tuple[str, str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            values[key.strip().lower()] = value.strip()
    return values.get("model", ""), values.get("board-id", ""), values.get("softdevice", "")


def list_uf2_drives(roots: Roots = Roots()) -> list[Uf2Drive]:
    """Mounted UF2 bootloader drives (they carry INFO_UF2.TXT)."""
    drives: list[Uf2Drive] = []
    for mount in sorted(set(_mounts(roots).values())):
        info_file = roots.mnt / mount.lstrip("/") / "INFO_UF2.TXT"
        try:
            info = info_file.read_text(errors="replace")[:2000]
        except OSError:
            continue
        model, board_id, softdevice = parse_uf2_info(info)
        drives.append(Uf2Drive(str(info_file.parent), model, board_id, softdevice, info.strip()))
    return drives


def list_block_devices(roots: Roots = Roots()) -> list[BlockDevice]:
    """Small removable disks: where an unmounted UF2 bootloader drive shows up."""
    mounts = _mounts(roots)
    labels: dict[str, str] = {}
    try:
        for entry in (roots.dev / "disk" / "by-label").iterdir():
            labels[Path(os.readlink(entry)).name] = entry.name.replace("\\x20", " ")
    except OSError:
        pass
    out: list[BlockDevice] = []
    try:
        names = sorted(n for n in os.listdir(roots.sys / "block") if BLOCK_RE.match(n))
    except OSError:
        return out
    for name in names:
        base = roots.sys / "block" / name
        if _read(base / "removable") != "1":
            continue
        try:
            size = int(_read(base / "size") or 0) * 512
        except ValueError:
            continue
        if not 0 < size <= 256 * 1024 * 1024:
            continue
        dev = str(roots.dev / name)
        out.append(
            BlockDevice(
                dev=dev,
                label=labels.get(name, ""),
                size_bytes=size,
                vendor=_read(base / "device" / "vendor"),
                model=_read(base / "device" / "model"),
                mounted_at=mounts.get(f"/dev/{name}", ""),
            )
        )
    return out
