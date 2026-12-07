"""Flash jobs end to end with a simulated esptool, fake USB trees and a fake UF2 drive.
No real serial port, drive or board is opened."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from mtx import config as cfg
from mtx.flash.catalog import Catalog
from mtx.flash.fetch import Fetcher
from mtx.flash.library import Build, Library, LibraryError
from mtx.flash.manager import Flasher, FlashError
from mtx.flash.plan import PlanError
from mtx.flash.portlock import FlashBusy, flash_lock, is_flashing
from mtx.paths import Paths
from mtx.radio import discovery
from mtx.service import Service
from mtx.web import WebApp
from tests.fake_flash import FakeTransport, FakeTree, esp_bytes, esptool_cmd, meshtastic_routes, uf2_bytes
from tests.fakes import FakeModel, FakeRadio

BY_ID = "usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0002-if00-port0"
TOKEN = "t" * 43


class FakeLease:
    """Records when the radio was handed over, and how many esptool runs happened inside."""

    def __init__(self, record: Path) -> None:
        self.record = record
        self.events: list[tuple[str, int]] = []
        self.locked_at_release: list[bool] = []
        self.probe: Any = None

    def _runs(self) -> int:
        return len(self.record.read_text().splitlines()) if self.record.exists() else 0

    @contextlib.asynccontextmanager
    async def radio_released(self, reason: str) -> AsyncIterator[None]:
        self.events.append(("release", self._runs()))
        if self.probe:
            self.locked_at_release.append(self.probe())
        try:
            yield
        finally:
            self.events.append(("resume", self._runs()))


class Env:
    def __init__(self, tmp: Path, scenario: str = "ok", protected: tuple[str, ...] = ()) -> None:
        self.tree = FakeTree(tmp / "root")
        self.port = self.tree.add_serial("ttyUSB0", "10c4", "ea60", BY_ID, "CP2102")
        self.record = tmp / "esptool-argv.jsonl"
        self.lib = Library(tmp / "firmware", "mtx")
        self.lib.ensure()
        self.lease = FakeLease(self.record)
        self.events: list[tuple[str, Any]] = []
        self.touched: list[str] = []
        self.flasher = Flasher(
            library=self.lib,
            catalog=Catalog(self.lib, Fetcher(FakeTransport({}))),
            radio=self.lease,
            publish=lambda kind, data: self.events.append((kind, data)),
            protected_ports=protected,
            roots=self.tree.roots,
            esptool=esptool_cmd(scenario, self.record),
            uf2_timeout_s=3.0,
            touch=self.touched.append,
            cli="mtx",
            lock_dir=tmp / "locks",
        )
        self.locks = tmp / "locks"
        self.lease.probe = lambda: is_flashing(str(self.tree.roots.dev / "ttyUSB0"), self.locks)

    def argv(self) -> list[list[str]]:
        import json

        return (
            [json.loads(line) for line in self.record.read_text().splitlines()]
            if self.record.exists()
            else []
        )

    def esp_build(self, chip_id: int = 9, platform: str = "esp32s3") -> Build:
        with self.lib.scratch("t") as work:
            factory = work / "firmware-heltec-v3-2.7.26.54e0d8d.factory.bin"
            factory.write_bytes(esp_bytes(chip_id, full=True))
            update = work / "firmware-heltec-v3-2.7.26.54e0d8d.bin"
            update.write_bytes(esp_bytes(chip_id))
            return self.lib.add(
                board="heltec-v3",
                board_name="Heltec V3",
                version="2.7.26.54e0d8d",
                variant="standard",
                platform=platform,
                method="esptool",
                files=[(factory, "factory", 0, None), (update, "update", 0x10000, None)],
                source={"kind": "official", "verified": "test"},
            )

    def uf2_build(self) -> Build:
        with self.lib.scratch("t") as work:
            fw = work / "firmware-rak4631-2.7.26.54e0d8d.uf2"
            fw.write_bytes(uf2_bytes(blocks=40))
            return self.lib.add(
                board="rak4631",
                board_name="RAK4631",
                version="2.7.26.54e0d8d",
                variant="standard",
                platform="nrf52840",
                method="uf2",
                files=[(fw, "uf2", None, None)],
                source={"kind": "official"},
            )


async def finished(flasher: Flasher, job_id: str) -> dict[str, Any]:
    return await asyncio.wait_for(flasher.wait(job_id), 20)


async def test_full_flash_backs_up_releases_the_radio_writes_verifies_and_logs(tmp_path: Path) -> None:
    env = Env(tmp_path)
    build = env.esp_build()
    plan = env.flasher.plan(
        build_id=build.id, device=env.port, mode="full", backup=True, enter_bootloader=False, baud=None
    )
    with pytest.raises(PlanError, match="ERASE heltec-v3"):
        env.flasher.start_flash(plan.id, "erase heltec")
    assert env.argv() == [], "a wrong confirmation must not start anything"
    job = await finished(env.flasher, env.flasher.start_flash(plan.id, "ERASE heltec-v3").id)
    assert job["state"] == "done", job
    backup_cmd, write_cmd = env.argv()
    assert backup_cmd[backup_cmd.index("read-flash") :][:3] == ["read-flash", "0", "ALL"]
    assert write_cmd[:6] == ["--chip", "esp32s3", "--port", env.port, "--baud", "460800"]
    assert "--erase-all" in write_cmd and write_cmd[-2] == "0x000000"
    assert write_cmd[-1] == str(env.lib.file_path(build, "factory"))
    assert env.lease.events == [("release", 0), ("resume", 2)], (
        "both esptool runs happen with the radio released"
    )
    assert env.lease.locked_at_release == [True], "the shared flash lock covers the whole job"
    assert not is_flashing(str(env.tree.roots.dev / "ttyUSB0"), env.locks)
    assert job["result"]["verified"].startswith("1 of 1")
    backup = env.lib.get(job["result"]["backup_build"])
    assert backup.source["kind"] == "backup" and backup.source["mac"] == "24:58:7c:00:00:01"
    assert backup.files[0].role == "image" and env.lib.verify(backup) == []
    log = env.lib.log_path(job["log_name"]).read_text()
    assert "# result OK" in log and f"mtx flash plan --build {backup.id} --mode restore" in log
    assert f"sha256={build.files[0].sha256}" in log and "\x1b" not in log
    with pytest.raises(PlanError, match="expired"):
        env.flasher.start_flash(plan.id, "ERASE heltec-v3")
    assert any(kind == "flash" and data["state"] == "done" for kind, data in env.events)


async def test_restore_writes_the_backup_image_back(tmp_path: Path) -> None:
    env = Env(tmp_path)
    build = env.esp_build()
    plan = env.flasher.plan(
        build_id=build.id, device=env.port, mode="full", backup=True, enter_bootloader=False, baud=None
    )
    job = await finished(env.flasher, env.flasher.start_flash(plan.id, plan.confirm_phrase).id)
    restore = env.flasher.plan(
        build_id=job["result"]["backup_build"],
        device=env.port,
        mode="restore",
        backup=False,
        enter_bootloader=False,
        baud=115200,
    )
    assert restore.confirm_phrase == "RESTORE backup-esp32s3"
    done = await finished(env.flasher, env.flasher.start_flash(restore.id, restore.confirm_phrase).id)
    assert done["state"] == "done"
    cmd = env.argv()[-1]
    assert "--erase-all" not in cmd and cmd[-2] == "0x000000" and "115200" in cmd


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("unverified", "only 0 of 1 images were verified"),
        ("fatal", "esptool failed"),
        ("wrong-chip", "esptool failed"),
    ],
)
async def test_failed_or_unverified_writes_fail_the_job(tmp_path: Path, scenario: str, error: str) -> None:
    env = Env(tmp_path, scenario)
    build = env.esp_build()
    plan = env.flasher.plan(
        build_id=build.id, device=env.port, mode="update", backup=False, enter_bootloader=False, baud=None
    )
    job = await finished(env.flasher, env.flasher.start_flash(plan.id, plan.confirm_phrase).id)
    assert job["state"] == "failed" and error in job["error"]
    assert "# result FAILED" in env.lib.log_path(job["log_name"]).read_text()
    assert env.lease.events[-1][0] == "resume", "the radio is handed back even when flashing fails"


async def test_protected_port_is_never_opened(tmp_path: Path) -> None:
    env = Env(tmp_path, protected=(str(Path(tmp_path / "root/dev/serial/by-id") / BY_ID),))
    build = env.esp_build()
    with pytest.raises(FlashError, match="protected_ports"):
        env.flasher.plan(
            build_id=build.id, device=env.port, mode="full", backup=True, enter_bootloader=False, baud=None
        )
    with pytest.raises(FlashError, match="protected_ports"):
        await env.flasher.detect(env.port)
    assert env.argv() == [] and env.lease.events == []
    assert env.flasher.devices()["serial"][0]["protected"] is True


async def test_port_held_by_another_program_is_refused_and_named(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.tree.hold("ttyUSB0", 99999, "mcxd")
    build = env.esp_build()
    with pytest.raises(PlanError, match=r"mcxd \(pid 99999\)"):
        env.flasher.plan(
            build_id=build.id, device=env.port, mode="full", backup=False, enter_bootloader=False, baud=None
        )
    with pytest.raises(FlashError, match="mcxd"):
        await env.flasher.detect(env.port)
    assert env.argv() == []


async def test_detect_reads_the_chip_and_blocks_a_mismatched_build(tmp_path: Path) -> None:
    env = Env(tmp_path)
    info = await env.flasher.detect(env.port)
    assert info["chip"] == "esp32s3" and info["flash_size"] == "8MB"
    assert env.lease.events == [("release", 0), ("resume", 1)]
    wrong = env.esp_build(chip_id=0, platform="esp32")
    with pytest.raises(PlanError, match="board mismatch: the board's chip is esp32s3"):
        env.flasher.plan(
            build_id=wrong.id, device=env.port, mode="full", backup=False, enter_bootloader=False, baud=None
        )


async def test_a_tampered_build_is_refused_before_anything_runs(tmp_path: Path) -> None:
    env = Env(tmp_path)
    build = env.esp_build()
    plan = env.flasher.plan(
        build_id=build.id, device=env.port, mode="full", backup=False, enter_bootloader=False, baud=None
    )
    env.lib.file_path(build, "factory").write_bytes(esp_bytes(9, full=True) + b"x")
    with pytest.raises(LibraryError, match="checksum"):
        env.flasher.start_flash(plan.id, plan.confirm_phrase)
    assert env.argv() == []


async def _bootloader(drive: Path, name: str, accept: bool = True) -> None:
    """Acts as the board: once the UF2 lands, the drive goes away."""
    for _ in range(200):
        if (drive / name).exists() and accept:
            (drive / "INFO_UF2.TXT").unlink()
            return
        await asyncio.sleep(0.01)


async def test_uf2_install_copies_to_the_drive_and_waits_for_it_to_eject(tmp_path: Path) -> None:
    env = Env(tmp_path)
    build = env.uf2_build()
    drive = env.tree.add_uf2_drive(
        "/dev/sdb", "/run/media/user/RAK4631", "Model: WisBlock RAK4631\nBoard-ID: WisBlock-RAK4631-Board\n"
    )
    plan = env.flasher.plan(
        build_id=build.id, device=str(drive), mode="full", backup=False, enter_bootloader=False, baud=None
    )
    board = asyncio.create_task(_bootloader(drive, build.files[0].name))
    job = await finished(env.flasher, env.flasher.start_flash(plan.id, "FLASH rak4631").id)
    await board
    assert job["state"] == "done" and "accepted" in job["result"]["verified"]
    assert (drive / build.files[0].name).read_bytes() == env.lib.file_path(build, "uf2").read_bytes()
    assert env.argv() == [] and env.touched == []


async def test_uf2_drive_that_stays_mounted_is_reported(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.flasher.uf2_timeout_s = 0.5
    build = env.uf2_build()
    drive = env.tree.add_uf2_drive("/dev/sdb", "/run/media/user/RAK4631", "Model: WisBlock RAK4631\n")
    plan = env.flasher.plan(
        build_id=build.id, device=str(drive), mode="full", backup=False, enter_bootloader=False, baud=None
    )
    job = await finished(env.flasher, env.flasher.start_flash(plan.id, plan.confirm_phrase).id)
    assert job["state"] == "done" and "may have rejected" in job["result"]["warning"]


async def test_uf2_bootloader_touch_only_when_asked_and_then_finds_the_drive(tmp_path: Path) -> None:
    env = Env(tmp_path)
    rak = env.tree.add_serial("ttyACM0", "239a", "8029", "usb-RAKwireless_WisCore_RAK4631-if00", bus="3-3")
    build = env.uf2_build()

    def touch(dev: str) -> None:
        env.touched.append(dev)
        env.tree.add_uf2_drive("/dev/sdb", "/run/media/user/RAK4631", "Model: WisBlock RAK4631\n")

    env.flasher.touch = touch
    plan = env.flasher.plan(
        build_id=build.id, device=rak, mode="full", backup=False, enter_bootloader=True, baud=None
    )
    drive = env.tree.roots.mnt / "run/media/user/RAK4631"
    board = asyncio.create_task(_bootloader(drive, build.files[0].name))
    job = await finished(env.flasher, env.flasher.start_flash(plan.id, plan.confirm_phrase).id)
    await board
    assert job["state"] == "done", job
    assert env.touched == [str(env.tree.roots.dev / "ttyACM0")]
    assert env.lease.events[0][0] == "release"


def test_import_recognises_files_by_contents_and_refuses_bad_names(tmp_path: Path) -> None:
    env = Env(tmp_path)
    (app,) = env.flasher.import_files(
        [("my-build.bin", esp_bytes(9))], {"board": "heltec-v3", "version": "1.0"}
    )
    assert app.method == "esptool" and app.files[0].role == "update" and app.files[0].offset == 0x10000
    assert "not verified" in app.source["verified"]
    (full,) = env.flasher.import_files([("merged.bin", esp_bytes(9, full=True))], {})
    assert full.files[0].role == "factory" and full.platform == "esp32s3"
    (uf2,) = env.flasher.import_files([("rak.uf2", uf2_bytes())], {})
    assert uf2.method == "uf2" and uf2.platform == "nrf52840"
    for bad in ("../evil.bin", ".hidden.bin", "a b.bin"):
        with pytest.raises(LibraryError):
            env.flasher.import_files([(bad, esp_bytes(9))], {})
    with pytest.raises(ValueError, match="ESP32"):
        env.flasher.import_files([("notes.bin", b"plain text" * 50)], {})
    assert not any(env.lib.tmp_dir.iterdir())


def test_rescan_indexes_the_import_folder_and_leaves_it_alone(tmp_path: Path) -> None:
    env = Env(tmp_path)
    dropped = env.lib.import_dir / "firmware-heltec-v3-2.7.26.54e0d8d.bin"
    dropped.write_bytes(esp_bytes(9))
    (env.lib.import_dir / "README.txt").write_text("not firmware")
    (env.lib.import_dir / "notes.bin").write_text("not firmware either" * 20)
    added, skipped = env.flasher.rescan_import_dir()
    assert [b.board for b in added] == ["heltec-v3"] and dropped.exists()
    assert len(skipped) == 1 and skipped[0].startswith("notes.bin:")
    assert env.flasher.rescan_import_dir()[0][0].id == added[0].id, "rescanning is idempotent"
    assert (env.lib.import_dir / "notes.bin").exists(), "the import folder is never cleaned up by the app"


# -- the daemon's radio hand-over ---------------------------------------------
async def test_service_hands_the_port_over_and_reconnects(paths: Paths, model: FakeModel) -> None:
    radio = FakeRadio()
    service = Service(cfg.Config().validate(), paths, radio, model)
    task = asyncio.create_task(service.run())
    try:
        for _ in range(100):
            if radio.connected:
                break
            await asyncio.sleep(0.01)
        assert radio.connected
        async with service.radio_released("flashing a board"):
            assert not radio.connected
            assert service.status()["released_for"] == "flashing a board"
            await asyncio.sleep(0.1)
            assert not radio.connected, "the daemon must not reconnect while the port is handed over"
            with pytest.raises(RuntimeError, match="already released"):
                async with service.radio_released("again"):
                    pass
        for _ in range(300):
            if radio.connected:
                break
            await asyncio.sleep(0.01)
        assert radio.connected and service.status()["released_for"] == ""
    finally:
        await service.stop()
        await asyncio.wait_for(task, timeout=3)


# -- HTTP API -------------------------------------------------------------------
@pytest.fixture
async def api(tmp_path: Path, service: Service, paths: Paths) -> AsyncIterator[tuple[TestClient, Env]]:
    env = Env(tmp_path)
    server = TestServer(WebApp(service, paths, TOKEN, 0, env.flasher).build(), host="127.0.0.1")
    await server.start_server()
    port = server.port
    await server.close()
    client = TestClient(
        TestServer(WebApp(service, paths, TOKEN, port, env.flasher).build(), host="127.0.0.1", port=port)
    )
    await client.start_server()
    yield client, env
    await client.close()


AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def test_flash_api_needs_the_token(api: tuple[TestClient, Env]) -> None:
    client, _ = api
    assert (await client.get("/api/flash")).status == 401
    assert (await client.post("/api/flash/run", json={"plan": "x", "confirm": "y"})).status == 401
    resp = await client.get("/api/flash", headers=AUTH)
    data = await resp.json()
    assert resp.status == 200 and data["support"] and data["library"]["path"].endswith("firmware")


async def test_upload_plan_and_run_over_the_api(api: tuple[TestClient, Env]) -> None:
    client, env = api
    form = FormData()
    form.add_field("file", esp_bytes(9, full=True), filename="merged.bin")
    form.add_field("board", "heltec-v3")
    resp = await client.post("/api/flash/import", data=form, headers=AUTH)
    assert resp.status == 200, await resp.text()
    (build,) = (await resp.json())["added"]
    resp = await client.post(
        "/api/flash/plan",
        headers=AUTH,
        json={"build": build["id"], "device": env.port, "mode": "full", "backup": False},
    )
    plan = await resp.json()
    assert resp.status == 200 and plan["confirm_phrase"] == "ERASE heltec-v3"
    resp = await client.post("/api/flash/run", headers=AUTH, json={"plan": plan["id"], "confirm": "yes"})
    assert resp.status == 400 and "ERASE heltec-v3" in (await resp.json())["error"]
    resp = await client.post(
        "/api/flash/run", headers=AUTH, json={"plan": plan["id"], "confirm": "ERASE heltec-v3"}
    )
    job = await resp.json()
    done = await finished(env.flasher, job["id"])
    assert done["state"] == "done"
    log = await client.get(f"/api/flash/logs/{done['log_name']}", headers=AUTH)
    assert log.status == 200 and "# result OK" in await log.text()


async def test_api_refuses_traversal_and_oversized_json(api: tuple[TestClient, Env]) -> None:
    client, _ = api
    for path in ("/api/flash/logs/..%2F..%2Fetc%2Fpasswd", "/api/flash/logs/x.log"):
        assert (await client.get(path, headers=AUTH)).status in (400, 404)
    assert (await client.delete("/api/flash/builds/..", headers=AUTH)).status in (400, 404)
    big = {"build": "x" * 70_000, "device": "/dev/ttyUSB0", "mode": "full"}
    assert (await client.post("/api/flash/plan", headers=AUTH, json=big)).status == 413


async def test_device_and_upload_errors_are_clear(api: tuple[TestClient, Env]) -> None:
    client, _ = api
    resp = await client.post("/api/flash/detect", headers=AUTH, json={"device": "/dev/ttyUSB9"})
    assert resp.status == 409 and "not an attached serial device" in (await resp.json())["error"]
    resp = await client.post("/api/flash/import", headers=AUTH, json={"path": "/etc/passwd"})
    assert resp.status == 400 and "multipart" in (await resp.json())["error"]


def test_plan_expiry_is_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path)
    build = env.esp_build()
    plan = env.flasher.plan(
        build_id=build.id, device=env.port, mode="update", backup=False, enter_bootloader=False, baud=None
    )
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600)
    with pytest.raises(PlanError, match="expired"):
        env.flasher.start_flash(plan.id, plan.confirm_phrase)


def test_flash_lock_is_exclusive_and_the_sibling_app_discovery_skips_the_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mtxd and mcxd both auto-discover ports: one must not probe a board the other is flashing."""
    runtime = tmp_path / "run"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    dev = tmp_path / "ttyUSB7"
    dev.write_text("")
    probed: list[str] = []
    monkeypatch.setattr(discovery, "probe", lambda path: probed.append(path) or False)
    assert not is_flashing(str(dev))
    with flash_lock(str(dev), "mcx flash"):
        assert is_flashing(str(dev))
        with pytest.raises(FlashBusy), flash_lock(str(dev), "mtx flash"):
            pass
        port, notes = discovery.find_port(candidates=[str(dev)])
        assert port is None and notes == [f"{dev}: being flashed (left alone)"] and probed == []
    assert not is_flashing(str(dev))
    discovery.find_port(candidates=[str(dev)])
    assert probed == [str(dev)]


async def test_recommended_set_downloads_as_one_job(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.flasher.catalog = Catalog(env.lib, Fetcher(FakeTransport(meshtastic_routes())))
    await env.flasher.online_refresh()
    env.flasher.catalog.recommended_boards = lambda: ["heltec-v3", "rak4631"]  # type: ignore[method-assign]
    job = await finished(env.flasher, env.flasher.start_recommended().id)
    assert job["state"] == "done", job
    assert {env.lib.get(i).board for i in job["result"]["builds"]} == {"heltec-v3", "rak4631"}
    with pytest.raises(LibraryError):
        env.flasher.import_files([("RAK_4631_companion_radio_ble-v1.19.0-a292187.zip", b"PK\x03\x04")], {})
