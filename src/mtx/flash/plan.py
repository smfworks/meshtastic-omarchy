"""Turn (device, build, mode) into an exact, reviewable flash plan. Pure: nothing here
touches a device. The plan is what the confirmation screen shows and what the runner does."""

from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from .devices import SerialDevice, Uf2Drive
from .images import ESP_CHIPS
from .library import Build

MODES = ("full", "update", "restore")
DEFAULT_BAUD = 460800
BAUDS = (115200, 230400, 460800, 921600)
PLAN_TTL_S = 900


class PlanError(ValueError):
    pass


@dataclass
class Write:
    offset: int
    role: str
    file: str
    sha256: str
    size: int


@dataclass
class Plan:
    id: str
    created_at: float
    build_id: str
    board: str
    board_name: str
    version: str
    variant: str
    platform: str
    method: str  # "esptool" or "uf2"
    mode: str  # "full", "update" or "restore"
    device: str  # serial path, or UF2 mount point
    device_label: str
    erase: bool
    backup: bool
    enter_bootloader: bool  # UF2 only: 1200-baud touch on the serial port to reach the bootloader
    baud: int
    writes: list[Write]
    steps: list[str]
    warnings: list[str]
    confirm_phrase: str
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > PLAN_TTL_S


def _hex(n: int) -> str:
    return f"{n:#08x}"


def make_plan(
    build: Build,
    *,
    mode: str,
    serial: SerialDevice | None,
    drive: Uf2Drive | None,
    backup: bool,
    enter_bootloader: bool,
    baud: int,
    detected_chip: str | None,
    erase_note: str,
    update_note: str,
) -> Plan:
    if mode not in MODES:
        raise PlanError(f"mode must be one of {', '.join(MODES)}")
    if baud not in BAUDS:
        raise PlanError(f"baud must be one of {', '.join(map(str, BAUDS))}")
    warnings: list[str] = []
    notes: list[str] = []
    steps: list[str] = []
    writes: list[Write] = []
    if build.method == "esptool":
        if serial is None:
            raise PlanError("pick the board's serial port; ESP32 boards are flashed over USB serial")
        if serial.held_by_others:
            raise PlanError(
                f"{serial.path} is open in {', '.join(serial.held_by_others)}. Close that program "
                "(or flash from its own app) first; this app never takes a port another program holds."
            )
        if build.platform not in ESP_CHIPS:
            raise PlanError(f"{build.platform} is not an ESP32 chip")
        if serial.family in ("nrf52", "rp2040"):
            raise PlanError(
                f"{serial.path} looks like an {serial.family} board ({serial.bridge}); "
                f"this build is for {build.platform}"
            )
        if detected_chip and detected_chip != build.platform:
            raise PlanError(
                f"board mismatch: the board's chip is {detected_chip}, this build is for {build.platform}"
            )
        if not detected_chip:
            warnings.append(
                "The chip has not been detected. esptool checks it before writing "
                f"and stops if it is not {build.platform}."
            )
        if serial.family == "unknown":
            warnings.append(
                f"{serial.path} is not a USB-serial bridge this app recognises ({serial.vid}:{serial.pid})."
            )
        if mode == "full":
            factory = build.file("factory")
            if factory is None:
                raise PlanError("this build has no full (factory/merged) image; use update")
            order = ["factory", "ota", "littlefs"]
            writes = [
                Write(f.offset or 0, f.role, f.name, f.sha256, f.size) for r in order if (f := build.file(r))
            ]
            erase = True
            warnings.append(erase_note)
        elif mode == "update":
            upd = build.file("update")
            if upd is None:
                raise PlanError("this build has no update (app-only) image; use full")
            writes = [
                Write(
                    upd.offset if upd.offset is not None else 0x10000,
                    "update",
                    upd.name,
                    upd.sha256,
                    upd.size,
                )
            ]
            erase = False
            notes.append(update_note)
            warnings.append(
                "Update only replaces the app. If the board runs different firmware now, "
                "or a different partition layout, use a full erase and install instead."
            )
        else:
            img = build.file("image")
            if img is None:
                raise PlanError("restore needs a backup image")
            writes = [Write(0, "image", img.name, img.sha256, img.size)]
            erase = False
            warnings.append(
                "Restore writes the whole backup image back, including the identity and settings it held."
            )
        if backup:
            steps.append(
                "Back up the whole flash into the library with esptool read-flash (size read from the chip)."
            )
        steps.append(f"Release {serial.path} from this app's radio connection.")
        if erase:
            steps.append("Erase the entire flash (esptool write-flash --erase-all).")
        for w in writes:
            steps.append(
                f"Write {w.file} at {_hex(w.offset)} ({w.size:,} bytes), then check its hash on the chip."
            )
        steps.append("Reset the board, then reconnect the radio.")
        device, label = serial.path, f"{serial.bridge} at {serial.path}"
        enter_bootloader = False
    else:
        f = build.file("uf2")
        if f is None or mode == "restore":
            raise PlanError("UF2 builds can only be installed")
        if drive is None and serial is None:
            raise PlanError("pick the board's UF2 drive, or its serial port to enter the bootloader")
        if drive is None:
            assert serial is not None
            if serial.held_by_others:
                raise PlanError(
                    f"{serial.path} is open in {', '.join(serial.held_by_others)}; close it first"
                )
            if serial.family == "esp32":
                raise PlanError(
                    f"{serial.path} looks like an ESP32 board; this build is a UF2 for {build.platform}"
                )
            if not enter_bootloader:
                raise PlanError(
                    "double-tap the board's reset button so its UF2 drive appears and pick the drive, "
                    "or allow entering the bootloader over serial (1200-baud touch)"
                )
            steps.append(
                f"Release {serial.path}, then open it at 1200 baud to restart the board into its bootloader."
            )
            steps.append("Wait up to 30 s for the UF2 drive to appear (it may need mounting).")
            device, label = serial.path, f"{serial.bridge} at {serial.path}"
        else:
            device, label = drive.mount, f"UF2 drive {drive.model or 'unknown board'} at {drive.mount}"
            if (
                drive.board_id
                and build.board.replace("-", "").lower() not in drive.board_id.replace("-", "").lower()
            ):
                warnings.append(
                    f"The drive reports Board-ID {drive.board_id!r}; "
                    f"check that this build ({build.board}) is for that board."
                )
            enter_bootloader = False
        writes = [Write(0, "uf2", f.name, f.sha256, f.size)]
        steps.append(f"Copy {f.name} ({f.size:,} bytes) to the drive and flush it.")
        steps.append(
            "Wait for the drive to disappear: the bootloader checks the image "
            "and restarts into the new firmware."
        )
        erase = build.variant.startswith("factory-erase")
        if erase:
            warnings.append(erase_note)
            notes.append("After the erase finishes, double-tap reset again and install the firmware UF2.")
        else:
            notes.append(
                "UF2 installs keep the board's settings unless the firmware changes its storage layout. "
                "To start clean, flash the factory-erase UF2 first."
            )
        if backup:
            warnings.append("UF2 bootloaders cannot read the flash back, so no backup can be taken.")
            backup = False
    word = "ERASE" if erase else "RESTORE" if mode == "restore" else "FLASH"
    return Plan(
        id=secrets.token_hex(8),
        created_at=time.time(),
        build_id=build.id,
        board=build.board,
        board_name=build.board_name,
        version=build.version,
        variant=build.variant,
        platform=build.platform,
        method=build.method,
        mode=mode,
        device=device,
        device_label=label,
        erase=erase,
        backup=backup and build.method == "esptool",
        enter_bootloader=enter_bootloader,
        baud=baud,
        writes=writes,
        steps=steps,
        warnings=warnings,
        confirm_phrase=f"{word} {build.board}",
        notes=notes,
    )


def esptool_write_args(plan: Plan, paths: dict[str, str]) -> list[str]:
    """esptool arguments for the write step. Every value is from the plan or the library."""
    args = [
        "--chip",
        plan.platform,
        "--port",
        plan.device,
        "--baud",
        str(plan.baud),
        "--before",
        "default-reset",
        "--after",
        "hard-reset",
        "write-flash",
    ]
    if plan.erase:
        args.append("--erase-all")
    for w in plan.writes:
        args += [_hex(w.offset), paths[w.role]]
    return args


def esptool_backup_args(plan: Plan, out: str) -> list[str]:
    return [
        "--chip",
        plan.platform,
        "--port",
        plan.device,
        "--baud",
        str(plan.baud),
        "--before",
        "default-reset",
        "--after",
        "no-reset",
        "read-flash",
        "0",
        "ALL",
        out,
    ]


def esptool_detect_args(port: str) -> list[str]:
    return ["--port", port, "--before", "default-reset", "--after", "hard-reset", "flash-id"]
