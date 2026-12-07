"""Flash jobs: detect, back up, write, verify, log. One device job runs at a time.

esptool runs as ``python -m esptool`` from this app's own environment with an argument
list built from the plan (see :mod:`.plan`); nothing is passed through a shell and no
request can add arguments. UF2 installs are a file copy to the board's bootloader drive.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import devices as dv
from .catalog import Catalog
from .images import ImageError, esp_image, is_full_esp_image, uf2_image
from .library import FILE_NAME_RE, Build, Library, LibraryError
from .plan import (
    DEFAULT_BAUD,
    Plan,
    PlanError,
    esptool_backup_args,
    esptool_detect_args,
    esptool_write_args,
    make_plan,
)
from .portlock import flash_lock

log = logging.getLogger(__name__)

ESPTOOL = (sys.executable, "-m", "esptool")
DEFAULT_ROOTS = dv.Roots()
UDISKSCTL = "udisksctl"
MAX_UPLOAD_BYTES = 32 * 1024 * 1024
IMPORT_SUFFIXES = frozenset({".bin", ".uf2", ".json"})
MAX_LINES = 2000
VERIFIED = "Hash of data verified."
PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s?%")
CHIP_RE = re.compile(
    r"(?:Chip type:|Chip is|Detecting chip type\.\.\.)\s*(ESP32(?:-[A-Z0-9]+)?)", re.IGNORECASE
)
FLASH_RE = re.compile(r"Detected flash size:\s*(\S+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\u2500-\u259f]+")
MAC_RE = re.compile(r"MAC:\s*([0-9a-f]{2}(?::[0-9a-f]{2}){5,7})", re.IGNORECASE)


class FlashError(RuntimeError):
    pass


class RadioLease(Protocol):
    def radio_released(self, reason: str) -> AbstractAsyncContextManager[None]: ...


def chip_slug(name: str) -> str:
    return name.lower().replace("-", "")


@dataclass
class Job:
    id: str
    kind: str  # "flash", "download" or "detect"
    title: str
    state: str = "running"  # running | done | failed
    stage: str = ""
    progress: float | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    lines: list[str] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    log_name: str = ""

    def summary(self) -> dict[str, Any]:
        d = asdict(self)
        d["lines"] = self.lines[-200:]
        return d


class Flasher:
    def __init__(
        self,
        *,
        library: Library,
        catalog: Catalog,
        radio: RadioLease,
        publish: Callable[[str, Any], None],
        protected_ports: tuple[str, ...] = (),
        baud: int = DEFAULT_BAUD,
        roots: dv.Roots = DEFAULT_ROOTS,
        esptool: tuple[str, ...] = ESPTOOL,
        udisksctl: str = UDISKSCTL,
        uf2_timeout_s: float = 30.0,
        touch: Callable[[str], None] | None = None,
        cli: str,
        lock_dir: Path | None = None,
    ) -> None:
        self.library = library
        self.catalog = catalog
        self.radio = radio
        self.publish = publish
        self.protected = {os.path.realpath(p) for p in protected_ports} | set(protected_ports)
        self.baud = baud
        self.roots = roots
        self.esptool = esptool
        self.udisksctl = udisksctl
        self.uf2_timeout_s = uf2_timeout_s
        self.touch = touch or _touch_1200
        self.detected: dict[str, dict[str, Any]] = {}
        self.plans: dict[str, Plan] = {}
        self._jobs: dict[str, Job] = {}
        self._device_lock = asyncio.Lock()
        self._download_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._last_push = 0.0
        self._done: dict[str, asyncio.Event] = {}
        self.cli = cli
        self.lock_dir = lock_dir

    # -- devices ------------------------------------------------------------
    def _is_protected(self, d: dv.SerialDevice) -> bool:
        return bool({d.path, d.dev, d.by_id, os.path.realpath(d.dev)} & self.protected)

    def serial_devices(self) -> list[dv.SerialDevice]:
        return dv.list_serial(self.roots)

    def devices(self) -> dict[str, Any]:
        serial = []
        for d in self.serial_devices():
            row = asdict(d)
            row["protected"] = self._is_protected(d)
            row["detected"] = self.detected.get(d.path)
            serial.append(row)
        return {
            "serial": serial,
            "uf2": [asdict(u) for u in dv.list_uf2_drives(self.roots)],
            "block": [asdict(b) for b in dv.list_block_devices(self.roots)],
        }

    def _serial(self, path: str) -> dv.SerialDevice:
        for d in self.serial_devices():
            if path in (d.path, d.dev, d.by_id):
                if self._is_protected(d):
                    raise FlashError(
                        f"{d.path} is in flash.protected_ports; this app will not open it. "
                        "Remove it from that list in config.toml to flash this board."
                    )
                return d
        raise FlashError(f"{path} is not an attached serial device")

    def _is_serial(self, path: str) -> bool:
        return any(path in (d.path, d.dev, d.by_id) for d in self.serial_devices())

    def _drive(self, mount: str) -> dv.Uf2Drive:
        for u in dv.list_uf2_drives(self.roots):
            if u.mount == mount:
                return u
        raise FlashError(f"{mount} is not a mounted UF2 drive")

    async def detect(self, path: str) -> dict[str, Any]:
        """Ask the chip what it is. This resets an ESP32 board (esptool toggles DTR/RTS)."""
        d = self._serial(path)
        if d.held_by_others:
            raise FlashError(f"{d.path} is open in {', '.join(d.held_by_others)}; close it first")
        if d.family not in ("esp32", "unknown"):
            raise FlashError(
                f"chip detection uses esptool, which is for ESP32 boards; {d.path} looks like {d.family}"
            )
        if self._device_lock.locked():
            raise FlashError("another flash job is running")
        async with self._device_lock, self.radio.radio_released(f"detecting the chip on {d.path}"):
            with self._lock(d.dev):
                rc, lines = await self._run_esptool(esptool_detect_args(d.path), lambda _l: None)
        text = "\n".join(lines)
        chip = CHIP_RE.search(text)
        if rc != 0 or not chip:
            tail = "; ".join(lines[-3:])
            raise FlashError(f"no ESP32 answered on {d.path} ({tail or f'esptool exit {rc}'})")
        flash = FLASH_RE.search(text)
        mac = MAC_RE.search(text)
        result = {
            "chip": chip_slug(chip.group(1)),
            "chip_name": chip.group(1),
            "flash_size": flash.group(1) if flash else "",
            "mac": mac.group(1).lower() if mac else "",
            "at": time.time(),
        }
        self.detected[d.path] = result
        return result

    async def mount(self, dev: str) -> str:
        """Mount a UF2 bootloader drive with udisks (no root; polkit allows the desktop user)."""
        known = {b.dev: b for b in dv.list_block_devices(self.roots)}
        if dev not in known:
            raise FlashError(f"{dev} is not a small removable disk")
        if known[dev].mounted_at:
            return known[dev].mounted_at
        proc = await asyncio.create_subprocess_exec(
            self.udisksctl,
            "mount",
            "--no-user-interaction",
            "--block-device",
            dev,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
        text = out.decode(errors="replace").strip()
        if proc.returncode != 0:
            raise FlashError(f"could not mount {dev}: {text}")
        m = re.search(r" at (/\S+)", text)
        return m.group(1).rstrip(".") if m else text

    # -- library ------------------------------------------------------------
    def builds(self) -> list[dict[str, Any]]:
        return [b.to_dict() for b in self.library.builds()]

    def delete(self, ident: str) -> None:
        self.library.remove(ident)

    def import_files(self, files: list[tuple[str, bytes]], overrides: dict[str, str]) -> list[Build]:
        """Import user-picked files (uploaded bytes; never a path from the request)."""
        if not files:
            raise LibraryError("no files")
        if sum(len(b) for _, b in files) > MAX_UPLOAD_BYTES:
            raise LibraryError("upload too large")
        with self.library.scratch("import") as work:
            paths = []
            for name, data in files:
                base = name.strip()
                if "/" in base or "\\" in base or not FILE_NAME_RE.match(base):
                    raise LibraryError(f"bad file name {name!r}")
                p = work / base
                if p.exists():
                    raise LibraryError(f"{base} was picked twice")
                p.write_bytes(data)
                paths.append(p)
            return self._import_paths(
                paths, overrides, source={"kind": "imported", "picked": [p.name for p in paths]}
            )

    def rescan_import_dir(self) -> tuple[list[Build], list[str]]:
        """Index firmware copied into the library's import/ folder (for example from a USB stick).

        Returns the builds added and the files skipped, with why. The folder is left as it is."""
        self.library.ensure()
        found: list[Path] = []
        skipped: list[str] = []
        for p in sorted(self.library.import_dir.iterdir()):
            if p.suffix.lower() not in IMPORT_SUFFIXES or p.is_symlink() or not p.is_file():
                continue
            if not FILE_NAME_RE.match(p.name) or p.stat().st_size > MAX_UPLOAD_BYTES:
                skipped.append(f"{p.name}: name or size not accepted")
                continue
            found.append(p)
        if not found:
            return [], skipped
        with self.library.scratch("import") as work:
            staged = []
            for p in found:
                copy = work / p.name
                copy.write_bytes(p.read_bytes())
                staged.append(copy)
            added = self._import_paths(
                staged, {}, source={"kind": "imported", "folder": "import/"}, skipped=skipped
            )
        return added, skipped

    def _import_paths(
        self,
        paths: list[Path],
        overrides: dict[str, str],
        source: dict[str, Any],
        skipped: list[str] | None = None,
    ) -> list[Build]:
        """Group files into builds. With ``skipped`` a bad group is reported there instead of
        failing the whole import (used for the import folder, which may hold anything)."""
        from .catalog import import_groups

        out = []
        for group in import_groups(paths):
            try:
                build = self._import_group(group, overrides, source)
            except (LibraryError, ImageError) as exc:
                if skipped is None:
                    raise
                names = ", ".join(f[0].name for f in group["files"]) or "?"
                skipped.append(f"{names}: {exc}")
                continue
            if build is not None:
                out.append(build)
        return out

    def _import_group(
        self, group: dict[str, Any], overrides: dict[str, str], source: dict[str, Any]
    ) -> Build | None:
        files = []
        platform = ""
        method = ""
        for path, role, offset, md5 in group["files"]:
            role, offset, plat = _classify(path, role, offset)
            platform = platform or plat
            method = "uf2" if role == "uf2" else "esptool"
            files.append((path, role, offset, md5))
        if not files:
            return None
        board = overrides.get("board") or group.get("board") or files[0][0].stem
        version = overrides.get("version") or group.get("version") or "unknown"
        variant = overrides.get("variant") or group.get("variant") or "imported"
        for value in (board, version, variant):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+ -]{0,80}", value):
                raise LibraryError(f"bad name {value!r}")
        verified = (
            "md5 matches the release manifest picked with it"
            if group.get("manifest")
            else "not verified: imported by hand"
        )
        return self.library.add(
            board=board,
            board_name=group.get("board_name") or board,
            version=version,
            variant=variant,
            platform=platform,
            method=method,
            files=files,
            source={**source, "verified": verified, "imported_at": time.time()},
        )

    # -- online ---------------------------------------------------------------
    def online_cached(self) -> dict[str, Any]:
        fetched_at, releases = self.catalog.cached()
        return {
            "fetched_at": fetched_at,
            "source": self.catalog.source_label,
            "releases": [asdict(r) for r in releases],
        }

    async def online_refresh(self) -> dict[str, Any]:
        await self.catalog.refresh()
        return self.online_cached()

    def start_download(self, tag: str, boards: list[str], variants: list[str] | None) -> Job:
        if not boards:
            raise LibraryError("pick at least one board")
        self.catalog.release(tag)  # fail fast on an unknown tag
        return self._start_sets(f"{tag}: {', '.join(boards)}", [(tag, boards, variants)])

    def start_recommended(self) -> Job:
        """The catalog's recommended boards from its latest stable release(s)."""
        sets = self.catalog.recommended_sets()
        return self._start_sets("recommended set: " + ", ".join(tag for tag, _, _ in sets), sets)

    def _start_sets(self, title: str, sets: list[tuple[str, list[str], list[str] | None]]) -> Job:
        if self._download_lock.locked():
            raise FlashError("a download is already running")
        job = self._new_job("download", title)

        async def run() -> None:
            async with self._download_lock:

                def progress(stage: str, done: int, total: int | None) -> None:
                    if stage != job.stage and not stage.startswith("downloading"):
                        job.lines.append(stage)
                    job.stage = stage
                    job.progress = (done / total) if total else None
                    self._push(job)

                builds: list[Build] = []
                for tag, boards, variants in sets:
                    job.lines.append(f"{tag}: {', '.join(boards)}")
                    builds += await self.catalog.download(tag, boards, variants, progress)
                job.result = {"builds": [b.id for b in builds], "bytes": sum(b.size for b in builds)}
                job.lines.append(f"added {len(builds)} build(s), {job.result['bytes'] / 1e6:.1f} MB")

        self._spawn(job, run())
        return job

    # -- plan and flash -------------------------------------------------------
    def plan(
        self, *, build_id: str, device: str, mode: str, backup: bool, enter_bootloader: bool, baud: int | None
    ) -> Plan:
        build = self.library.get(build_id)
        serial = drive = None
        if build.method == "uf2" and not self._is_serial(device):
            drive = self._drive(device)
        else:
            serial = self._serial(device)
        detected = self.detected.get(serial.path, {}).get("chip") if serial else None
        plan = make_plan(
            build,
            mode=mode,
            serial=serial,
            drive=drive,
            backup=backup,
            enter_bootloader=enter_bootloader,
            baud=baud or self.baud,
            detected_chip=detected,
            erase_note=self.catalog.erase_note,
            update_note=self.catalog.update_note,
        )
        self.plans = {k: v for k, v in self.plans.items() if not v.expired}
        self.plans[plan.id] = plan
        return plan

    def start_flash(self, plan_id: str, confirm: str) -> Job:
        plan = self.plans.get(plan_id)
        if plan is None or plan.expired:
            raise PlanError("this plan has expired; review it again")
        if confirm.strip() != plan.confirm_phrase:
            raise PlanError(f"type {plan.confirm_phrase!r} exactly to confirm")
        if self._device_lock.locked():
            raise FlashError("another flash job is running")
        build = self.library.get(plan.build_id)
        problems = self.library.verify(build)
        if problems:
            raise LibraryError("the build failed its checksum check: " + "; ".join(problems))
        del self.plans[plan_id]  # a plan runs once
        job = self._new_job("flash", f"{plan.confirm_phrase} {plan.version} on {plan.device}")

        async def run() -> None:
            async with self._device_lock:
                serial = next(
                    (d for d in self.serial_devices() if plan.device in (d.path, d.by_id, d.dev)), None
                )
                with self._lock(serial.dev) if serial else contextlib.nullcontext():
                    await self._flash(job, plan, build)

        self._spawn(job, run())
        return job

    async def _flash(self, job: Job, plan: Plan, build: Build) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        job.log_name = f"{stamp}-{re.sub(r'[^A-Za-z0-9._-]', '_', plan.board)[:60]}.log"
        self.library.ensure()
        logf = self.library.log_path(job.log_name).open("x")

        def emit(line: str) -> None:
            job.lines.append(line)
            del job.lines[:-MAX_LINES]
            logf.write(line + "\n")
            logf.flush()

        try:
            emit(f"# {time.strftime('%Y-%m-%d %H:%M:%S %Z')} {self.catalog.app} flash job")
            emit("# plan " + json.dumps(plan.to_dict(), sort_keys=True))
            emit("# build " + json.dumps(build.to_dict()["source"], sort_keys=True))
            for f in build.files:
                emit(f"# file {f.name} role={f.role} sha256={f.sha256} size={f.size}")
            if plan.method == "esptool":
                await self._flash_esp(job, plan, build, emit)
            else:
                await self._flash_uf2(job, plan, build, emit)
            emit("# result OK")
        except BaseException as exc:
            emit(f"# result FAILED: {exc}")
            raise
        finally:
            backup = job.result.get("backup_build")
            if backup:
                emit(
                    f"# rollback: restore the backup with: {self.cli} flash plan --build {backup} "
                    f"--mode restore --device {plan.device}"
                )
            elif plan.erase:
                emit("# rollback: no backup was taken; to go back, flash an earlier build from the library")
            logf.close()

    async def _flash_esp(self, job: Job, plan: Plan, build: Build, emit: Callable[[str], None]) -> None:
        serial = self._serial(plan.device)
        if serial.held_by_others:
            raise FlashError(f"{plan.device} is now open in {', '.join(serial.held_by_others)}")
        paths = {w.role: str(self.library.file_path(build, w.role)) for w in plan.writes}
        async with self.radio.radio_released(f"flashing {plan.board} on {plan.device}"):
            emit(f"# radio released from {plan.device}")
            if plan.backup:
                job.stage = "backing up the flash"
                self._push(job)
                with self.library.scratch("backup") as work:
                    out = work / f"backup-{time.strftime('%Y%m%d-%H%M%S')}.bin"
                    rc, lines = await self._run_esptool(
                        esptool_backup_args(plan, str(out)), self._progress(job, emit, 1)
                    )
                    if rc != 0 or not out.is_file():
                        raise FlashError(f"backup failed (esptool exit {rc}); nothing was written")
                    mac = MAC_RE.search("\n".join(lines))
                    backup = self.library.add(
                        board=f"backup-{plan.platform}",
                        board_name=f"Backup of {plan.device_label}",
                        version=time.strftime("%Y-%m-%d %H:%M"),
                        variant="backup",
                        platform=plan.platform,
                        method="esptool",
                        files=[(out, "image", 0, None)],
                        source={
                            "kind": "backup",
                            "device": plan.device,
                            "mac": mac.group(1).lower() if mac else "",
                            "taken_before": f"{plan.board} {plan.version}",
                            "taken_at": time.time(),
                        },
                        notes="Full flash image read back with esptool before flashing. "
                        "It holds the node's keys.",
                    )
                    job.result["backup_build"] = backup.id
                    emit(f"# backup saved as build {backup.id} sha256={backup.files[0].sha256}")
            job.stage = "erasing and writing" if plan.erase else "writing"
            job.progress = 0.0
            self._push(job)
            rc, lines = await self._run_esptool(
                esptool_write_args(plan, paths), self._progress(job, emit, len(plan.writes))
            )
            verified = sum(1 for line in lines if VERIFIED in line)
            if rc != 0:
                raise FlashError(f"esptool failed (exit {rc}): {lines[-1] if lines else ''}")
            if verified < len(plan.writes):
                raise FlashError(f"only {verified} of {len(plan.writes)} images were verified on the chip")
            job.result["verified"] = (
                f"{verified} of {len(plan.writes)} images: esptool's on-chip hash matched"
            )
            emit(f"# verified {job.result['verified']}")
        emit("# radio connection resumed")

    async def _flash_uf2(self, job: Job, plan: Plan, build: Build, emit: Callable[[str], None]) -> None:
        src = self.library.file_path(build, "uf2")
        if plan.enter_bootloader:
            serial = self._serial(plan.device)
            before = {u.mount for u in dv.list_uf2_drives(self.roots)}
            async with self.radio.radio_released(f"restarting {plan.device} into its bootloader"):
                job.stage = "restarting into the UF2 bootloader"
                self._push(job)
                await asyncio.to_thread(self.touch, serial.dev)
                emit(f"# 1200-baud touch on {serial.dev}")
                mount = await self._wait_for_drive(before)
            emit(f"# UF2 drive appeared at {mount}")
        else:
            mount = self._drive(plan.device).mount
        dest = Path(mount) / src.name
        job.stage = f"copying to {mount}"
        total = src.stat().st_size
        done = 0
        with src.open("rb") as fin, dest.open("wb") as fout:
            while chunk := fin.read(64 * 1024):
                fout.write(chunk)
                done += len(chunk)
                job.progress = done / total
                self._push(job)
                await asyncio.sleep(0)
            fout.flush()
            with contextlib.suppress(OSError):  # the drive may already be gone once the last block lands
                os.fsync(fout.fileno())
        emit(f"# copied {done} bytes to {dest}")
        job.stage = "waiting for the board to restart"
        self._push(job)
        gone = await self._wait_gone(Path(mount))
        if gone:
            job.result["verified"] = "the bootloader accepted the image and restarted (drive ejected)"
        else:
            job.result["verified"] = "the drive did not eject; the bootloader may have rejected the image"
            job.result["warning"] = job.result["verified"]
        emit(f"# {job.result['verified']}")

    async def _wait_for_drive(self, before: set[str]) -> str:
        deadline = time.monotonic() + self.uf2_timeout_s
        while time.monotonic() < deadline:
            for u in dv.list_uf2_drives(self.roots):
                if u.mount not in before:
                    return u.mount
            await asyncio.sleep(0.5)
        raise FlashError(
            "no UF2 drive appeared. Double-tap reset, mount the drive (Flash page > Mount) "
            "and flash it as a drive."
        )

    async def _wait_gone(self, mount: Path) -> bool:
        deadline = time.monotonic() + self.uf2_timeout_s
        while time.monotonic() < deadline:
            if not (mount / "INFO_UF2.TXT").exists():
                return True
            await asyncio.sleep(0.5)
        return False

    # -- plumbing -------------------------------------------------------------
    def _lock(self, dev: str) -> contextlib.AbstractContextManager[None]:
        """Held for the whole job; the sibling app's discovery leaves a locked port alone."""
        return flash_lock(dev, f"{self.cli} flash", self.lock_dir)

    def _progress(self, job: Job, emit: Callable[[str], None], parts: int) -> Callable[[str], None]:
        state = {"done": 0}

        def on_line(line: str) -> None:
            if VERIFIED in line or line.startswith("Read "):
                state["done"] += 1
            m = PCT_RE.search(line)
            if m:
                pct = min(float(m.group(1)), 100.0) / 100
                job.progress = min((state["done"] + pct) / max(parts, 1), 1.0)
                self._push(job)
                if pct < 1.0:
                    return  # progress lines are not logged one by one
            emit(line)

        return on_line

    async def _run_esptool(self, args: list[str], on_line: Callable[[str], None]) -> tuple[int, list[str]]:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL")}
        env.update({"PYTHONUNBUFFERED": "1", "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "120"})
        proc = await asyncio.create_subprocess_exec(
            *self.esptool, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env
        )
        assert proc.stdout is not None
        lines: list[str] = []
        buf = b""
        while chunk := await proc.stdout.read(4096):
            buf += chunk
            *parts, buf = re.split(rb"[\r\n]", buf)
            for raw in parts:
                line = _clean(raw)
                if line:
                    lines.append(line)
                    on_line(line)
        if line := _clean(buf):
            lines.append(line)
            on_line(line)
        return await proc.wait(), lines

    def _new_job(self, kind: str, title: str) -> Job:
        job = Job(secrets.token_hex(6), kind, title)
        self._jobs[job.id] = job
        self._done[job.id] = asyncio.Event()
        if len(self._jobs) > 50:
            for old in sorted(self._jobs.values(), key=lambda j: j.started_at)[:-50]:
                if old.state != "running":
                    del self._jobs[old.id]
                    self._done.pop(old.id, None)
        self._push(job, force=True)
        return job

    def _spawn(self, job: Job, coro: Any) -> None:
        async def wrapper() -> None:
            try:
                await coro
                job.state = "done"
                job.progress = 1.0
            except Exception as exc:  # reported to the user, not raised into the loop
                job.state = "failed"
                job.error = str(exc) or type(exc).__name__
                log.warning("%s job failed: %s", job.kind, job.error)
            finally:
                job.finished_at = time.time()
                self._done[job.id].set()
                self._push(job, force=True)

        task = asyncio.create_task(wrapper())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _push(self, job: Job, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_push > 0.25:
            self._last_push = now
            self.publish("flash", job.summary())

    def jobs(self) -> list[dict[str, Any]]:
        return [j.summary() for j in sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)]

    def job(self, ident: str) -> dict[str, Any]:
        j = self._jobs.get(ident)
        if j is None:
            raise LibraryError("unknown job")
        d = asdict(j)
        return d

    async def wait(self, ident: str) -> dict[str, Any]:
        done = self._done.get(ident)
        if done is not None:
            await done.wait()
        return self.job(ident)

    def logs(self) -> list[dict[str, Any]]:
        try:
            entries = sorted(self.library.logs_dir.glob("*.log"), reverse=True)
        except OSError:
            return []
        return [{"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime} for p in entries[:100]]

    def log_text(self, name: str) -> str:
        return self.library.log_path(name).read_text(errors="replace")[-200_000:]

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _clean(raw: bytes) -> str:
    return re.sub(r"\s{2,}", " ", ANSI_RE.sub("", raw.decode(errors="replace"))).strip()


def _classify(path: Path, role: str | None, offset: int | None) -> tuple[str, int | None, str]:
    """Role, offset and platform of an imported file, from its contents."""
    if path.suffix.lower() in (".zip", ".hex"):
        raise LibraryError(
            f"{path.name}: DFU .zip and .hex packages are not supported; "
            "use the board's .uf2 (UF2 bootloader)"
        )
    if path.suffix == ".uf2":
        img = uf2_image(path)
        if role not in (None, "uf2"):
            raise LibraryError(f"{path.name} is a UF2 file")
        return "uf2", None, img.family if img.family != "unknown" else "nrf52840"
    try:
        esp = esp_image(path)
    except ImageError:
        if role in ("ota", "littlefs"):
            return role, offset, ""
        raise
    full = is_full_esp_image(path)
    if role is None:
        role = "factory" if full else "update"
    if role == "factory" and not full:
        raise LibraryError(f"{path.name} has no partition table at 0x8000, so it is not a full image")
    if role == "update" and full:
        raise LibraryError(f"{path.name} is a full image; import it as a full install")
    if offset is None:
        offset = 0 if role == "factory" else 0x10000
    return role, offset, esp.chip


def _touch_1200(port: str) -> None:
    """Open the port at 1200 baud and close it.

    Adafruit nRF52 and RP2040 bootloaders take that as a request to restart into UF2 mode."""
    import serial

    with serial.Serial(port, 1200):
        time.sleep(0.2)
