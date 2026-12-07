"""Firmware images, the device list, the library and the plan: pure logic, fake trees only."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mtx.flash import devices as dv
from mtx.flash.images import ImageError, esp_image, is_full_esp_image, uf2_image
from mtx.flash.library import Library, LibraryError
from mtx.flash.plan import PlanError, esptool_backup_args, esptool_write_args, make_plan
from tests.fake_flash import FakeTree, esp_bytes, md5, uf2_bytes

HELTEC = "usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0"


def write(p: Path, data: bytes) -> Path:
    p.write_bytes(data)
    return p


# -- images --------------------------------------------------------------------
def test_esp_images_are_recognised_by_contents(tmp_path: Path) -> None:
    assert esp_image(write(tmp_path / "a.bin", esp_bytes(9))).chip == "esp32s3"
    classic = esp_image(write(tmp_path / "b.bin", esp_bytes(0, 0x9000, full=True, esp32_pad=True)))
    assert (classic.chip, classic.header_offset) == ("esp32", 0x1000)
    assert is_full_esp_image(write(tmp_path / "c.bin", esp_bytes(9, full=True)))
    assert not is_full_esp_image(tmp_path / "a.bin")
    with pytest.raises(ImageError, match="not an ESP32"):
        esp_image(write(tmp_path / "notes.bin", b"hello world" * 100))


def test_uf2_files_are_checked_block_by_block(tmp_path: Path) -> None:
    img = uf2_image(write(tmp_path / "fw.uf2", uf2_bytes()))
    assert (img.family, img.blocks) == ("nrf52840", 4)
    assert uf2_image(write(tmp_path / "rp.uf2", uf2_bytes(0xE48BFF56))).family == "rp2040"
    with pytest.raises(ImageError, match="512-byte"):
        uf2_image(write(tmp_path / "short.uf2", b"x" * 100))
    with pytest.raises(ImageError, match="mixes"):
        uf2_image(write(tmp_path / "mix.uf2", uf2_bytes() + uf2_bytes(0xE48BFF56)))


# -- devices ---------------------------------------------------------------------
def test_devices_identify_bridges_and_name_who_holds_a_port(tmp_path: Path) -> None:
    tree = FakeTree(tmp_path)
    heltec = tree.add_serial("ttyUSB0", "10c4", "ea60", HELTEC, "CP2102")
    tree.add_serial("ttyACM0", "239a", "8029", "usb-RAKwireless_WisCore_RAK4631-if00", "WisCore", bus="3-3")
    tree.hold("ttyUSB0", 4242, "mcxd")
    found = {d.path: d for d in dv.list_serial(tree.roots)}
    cp = found[heltec]
    assert (cp.vid, cp.pid, cp.family, cp.dev) == ("10c4", "ea60", "esp32", str(tree.roots.dev / "ttyUSB0"))
    assert "Heltec" in cp.boards and cp.held_by_others == ["mcxd (pid 4242)"]
    rak = next(d for d in found.values() if d.vid == "239a")
    assert rak.family == "nrf52" and not rak.held_by


def test_own_process_is_not_counted_as_another_holder(tmp_path: Path) -> None:
    tree = FakeTree(tmp_path)
    tree.add_serial("ttyUSB0", "10c4", "ea60")
    tree.hold("ttyUSB0", os.getpid(), "mtxd")
    (dev,) = dv.list_serial(tree.roots)
    assert dev.held_by and dev.held_by[0].startswith("this app") and dev.held_by_others == []


def test_uf2_drives_and_small_removable_disks_are_listed(tmp_path: Path) -> None:
    tree = FakeTree(tmp_path)
    tree.add_uf2_drive(
        "/dev/sdb",
        "/run/media/user/RAK4631",
        "UF2 Bootloader 0.6.1\nModel: WisBlock RAK4631\n"
        "Board-ID: WisBlock-RAK4631-Board\nSoftDevice: S140 6.1.1\n",
    )
    tree.add_block("sdb", 65536)
    tree.add_block("sdc", 65536 * 1024)  # 32 GB stick: too big to be a bootloader drive
    tree.add_block("sda", 65536, removable=False)
    (drive,) = dv.list_uf2_drives(tree.roots)
    assert (drive.model, drive.board_id, drive.softdevice) == (
        "WisBlock RAK4631",
        "WisBlock-RAK4631-Board",
        "S140 6.1.1",
    )
    blocks = dv.list_block_devices(tree.roots)
    assert [b.dev.rsplit("/", 1)[1] for b in blocks] == ["sdb"]
    assert blocks[0].mounted_at == "/run/media/user/RAK4631"


# -- library ---------------------------------------------------------------------
@pytest.fixture
def lib(tmp_path: Path) -> Library:
    library = Library(tmp_path / "firmware", "mtx")
    library.ensure()
    return library


def add_esp(lib: Library, board: str = "heltec-v3", md5sum: str | None = None) -> object:
    with lib.scratch("test") as work:
        factory = write(work / f"firmware-{board}.factory.bin", esp_bytes(9, full=True))
        update = write(work / f"firmware-{board}.bin", esp_bytes(9))
        return lib.add(
            board=board,
            board_name="Heltec V3",
            version="2.7.26.54e0d8d",
            variant="standard",
            platform="esp32s3",
            method="esptool",
            files=[(factory, "factory", 0, md5sum), (update, "update", 0x10000, None)],
            source={"kind": "imported", "verified": "test"},
        )


def test_library_stores_builds_with_sha256_sidecars_and_detects_tampering(lib: Library) -> None:
    build = add_esp(lib)
    d = lib.build_dir(build.id)  # type: ignore[attr-defined]
    assert (d / "build.json").is_file()
    assert (d / "firmware-heltec-v3.bin.sha256").read_text().split()[0] == build.files[1].sha256  # type: ignore[attr-defined]
    assert lib.verify(build) == []  # type: ignore[arg-type]
    with (d / "firmware-heltec-v3.bin").open("r+b") as fh:
        fh.seek(200)
        fh.write(b"\x00")
    assert lib.verify(build) == ["firmware-heltec-v3.bin does not match its recorded sha256"]  # type: ignore[arg-type]


def test_library_refuses_wrong_md5_wrong_chip_and_files_outside_scratch(lib: Library, tmp_path: Path) -> None:
    with pytest.raises(LibraryError, match="md5"):
        add_esp(lib, md5sum=md5(b"something else"))
    with lib.scratch("t") as work:
        wrong = write(work / "fw.bin", esp_bytes(0))
        with pytest.raises(LibraryError, match="built for esp32, not esp32s3"):
            lib.add(
                board="b",
                board_name="b",
                version="1",
                variant="v",
                platform="esp32s3",
                method="esptool",
                files=[(wrong, "update", 0x10000, None)],
                source={},
            )
    outside = write(tmp_path / "fw.bin", esp_bytes(9))
    with pytest.raises(LibraryError, match="leaves the firmware library"):
        lib.add(
            board="b",
            board_name="b",
            version="1",
            variant="v",
            platform="esp32s3",
            method="esptool",
            files=[(outside, "update", 0x10000, None)],
            source={},
        )
    assert lib.builds() == []


@pytest.mark.parametrize("ident", ["../../etc", "..", "0123456789abcdeg", "/etc/passwd", ""])
def test_build_ids_and_log_names_cannot_leave_the_library(lib: Library, ident: str) -> None:
    with pytest.raises(LibraryError):
        lib.build_dir(ident)
    with pytest.raises(LibraryError):
        lib.log_path(ident + ".log")


def test_symlinked_build_dir_cannot_point_outside(lib: Library, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", lib.builds_dir / "0123456789abcdef")
    with pytest.raises(LibraryError, match="leaves"):
        lib.build_dir("0123456789abcdef")


def test_scratch_deletes_only_the_exact_dir_it_made(lib: Library) -> None:
    """A glob cleanup (rm -rf /tmp/tmp.*) once removed other programs' temp dirs. Scratch
    space is mkdtemp with a unique prefix and is removed by its exact path only."""
    neighbour = lib.tmp_dir / "mtx-test-neighbour"
    neighbour.mkdir()
    (neighbour / "keep").write_text("not ours")
    other = lib.tmp_dir / "unrelated.tmp"
    other.write_text("not ours")
    with lib.scratch("test") as work:
        assert work.parent == lib.tmp_dir and work.name.startswith("mtx-test-")
        (work / "junk").write_text("ours")
    assert not work.exists()
    assert (neighbour / "keep").read_text() == "not ours" and other.exists()


def test_removing_a_build_needs_a_real_build(lib: Library) -> None:
    build = add_esp(lib)
    (lib.builds_dir / "0000000000000000").mkdir()
    with pytest.raises(LibraryError):
        lib.remove("0000000000000000")  # no build.json: not something the library made
    assert (lib.builds_dir / "0000000000000000").is_dir()
    lib.remove(build.id)  # type: ignore[attr-defined]
    assert lib.builds() == []


# -- plan ------------------------------------------------------------------------
def serial(family: str = "esp32", held: list[str] | None = None) -> dv.SerialDevice:
    return dv.SerialDevice(
        f"/dev/serial/by-id/{HELTEC}",
        "/dev/ttyUSB0",
        f"/dev/serial/by-id/{HELTEC}",
        "10c4",
        "ea60",
        "",
        "",
        "",
        "3-2",
        "CP210x",
        family,
        "",
        held or [],
    )


def plan_for(lib: Library, **kw: object):  # type: ignore[no-untyped-def]
    build = add_esp(lib)
    args = {
        "mode": "full",
        "serial": serial(),
        "drive": None,
        "backup": True,
        "enter_bootloader": False,
        "baud": 460800,
        "detected_chip": None,
        "erase_note": "ERASE NOTE",
        "update_note": "UPDATE NOTE",
    }
    args.update(kw)
    return make_plan(build, **args)  # type: ignore[arg-type]


def test_full_plan_erases_backs_up_and_names_the_board(lib: Library) -> None:
    plan = plan_for(lib)
    assert plan.erase and plan.backup and plan.confirm_phrase == "ERASE heltec-v3"
    assert [(w.role, w.offset) for w in plan.writes] == [("factory", 0)]
    assert "ERASE NOTE" in plan.warnings
    args = esptool_write_args(plan, {"factory": "/lib/f.bin"})
    assert (
        args[:2] == ["--chip", "esp32s3"]
        and "--erase-all" in args
        and args[-2:] == ["0x000000", "/lib/f.bin"]
    )
    assert esptool_backup_args(plan, "/lib/tmp/b.bin")[-4:] == ["read-flash", "0", "ALL", "/lib/tmp/b.bin"]


def test_update_plan_writes_only_the_app(lib: Library) -> None:
    plan = plan_for(lib, mode="update", backup=False)
    assert not plan.erase and plan.confirm_phrase == "FLASH heltec-v3"
    assert [(w.role, w.offset) for w in plan.writes] == [("update", 0x10000)]
    assert "UPDATE NOTE" in plan.notes


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"serial": serial(held=["mcxd (pid 1)"])}, "open in mcxd"),
        ({"serial": serial(family="nrf52")}, "looks like an nrf52 board"),
        ({"detected_chip": "esp32"}, "board mismatch"),
        ({"serial": None}, "serial port"),
        ({"mode": "restore"}, "backup image"),
        ({"baud": 9600}, "baud"),
        ({"mode": "wipe"}, "mode"),
    ],
)
def test_plans_refuse_unsafe_or_mismatched_flashes(lib: Library, kw: dict[str, object], message: str) -> None:
    with pytest.raises(PlanError, match=message):
        plan_for(lib, **kw)


def test_uf2_plan_needs_the_drive_or_an_explicit_bootloader_touch(lib: Library) -> None:
    with lib.scratch("t") as work:
        build = lib.add(
            board="rak4631",
            board_name="RAK",
            version="1",
            variant="standard",
            platform="nrf52840",
            method="uf2",
            files=[(write(work / "fw.uf2", uf2_bytes()), "uf2", None, None)],
            source={},
        )
    common = {
        "mode": "full",
        "backup": True,
        "baud": 460800,
        "detected_chip": None,
        "erase_note": "E",
        "update_note": "U",
    }
    with pytest.raises(PlanError, match="double-tap"):
        make_plan(build, serial=serial("nrf52"), drive=None, enter_bootloader=False, **common)  # type: ignore[arg-type]
    with pytest.raises(PlanError, match="ESP32"):
        make_plan(build, serial=serial("esp32"), drive=None, enter_bootloader=True, **common)  # type: ignore[arg-type]
    drive = dv.Uf2Drive(
        "/run/media/user/RAK4631", "WisBlock RAK4631", "WisBlock-RAK4631-Board", "S140 6.1.1", ""
    )
    plan = make_plan(build, serial=None, drive=drive, enter_bootloader=False, **common)  # type: ignore[arg-type]
    assert plan.method == "uf2" and not plan.backup and not plan.erase
    assert any("cannot read the flash back" in w for w in plan.warnings)
    assert plan.confirm_phrase == "FLASH rak4631"
