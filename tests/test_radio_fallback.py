"""radio.port can list several targets ("auto, tcp:127.0.0.1:4403"): the first radio that answers wins.

Real case: a Heltec on USB serial and a CH341 MeshStick behind meshtasticd (tcp) can't be plugged
in together, and the app must follow whichever one is there with no config edit."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from mtx import config as cfg
from mtx.radio.base import RadioError
from mtx.radio.meshtastic_backend import MeshtasticBackend, _default_factory
from tests.fake_firmware import FakeFirmware

BOTH = "auto, tcp:127.0.0.1:4403"


@pytest.fixture
def firmware() -> Iterator[FakeFirmware]:
    fw = FakeFirmware().start()
    yield fw
    fw.stop()


def _backend(
    fw: FakeFirmware | None, tcp_up: bool, serial_found: bool, calls: list[str]
) -> MeshtasticBackend:
    """Serial "auto" finds the fake firmware when serial_found; the tcp target reaches it when tcp_up."""

    def factory(target: cfg.Target) -> Any:
        calls.append(target.describe())
        if target.kind == "tcp" and not tcp_up:
            raise ConnectionRefusedError(111, "Connection refused")
        assert fw is not None
        return _default_factory(cfg.Target("serial", fw.path), 15)

    def find() -> tuple[str | None, list[str]]:
        calls.append("find serial")
        return (fw.path, []) if serial_found and fw else (None, ["no USB serial device found"])

    return MeshtasticBackend(
        cfg.parse_targets(BOTH), connect_timeout_s=15, request_timeout_s=3, factory=factory, find_port=find
    )


def test_port_list_parses_in_order_and_rejects_junk() -> None:
    assert [t.kind for t in cfg.parse_targets(BOTH)] == ["serial", "tcp"]
    assert cfg.parse_targets("auto") == [cfg.Target("serial", "")]
    for bad in (
        "auto,auto",
        "auto,,tcp:h",
        "auto, COM3",
        ",".join(["auto", "tcp:a", "tcp:b", "tcp:c", "tcp:d"]),
    ):
        with pytest.raises(cfg.ConfigError, match=r"radio\.port"):
            cfg.from_dict({"radio": {"port": bad}})
    assert cfg.from_dict({"radio": {"port": BOTH}}).radio.port == BOTH


async def test_serial_radio_wins_and_tcp_is_not_touched(firmware: FakeFirmware) -> None:
    calls: list[str] = []
    backend = _backend(firmware, tcp_up=True, serial_found=True, calls=calls)
    info = await backend.connect()
    assert info.link.startswith("serial ") and not any(c.startswith("tcp") for c in calls)
    await backend.disconnect()


async def test_falls_back_to_tcp_when_no_serial_radio(firmware: FakeFirmware) -> None:
    calls: list[str] = []
    backend = _backend(firmware, tcp_up=True, serial_found=False, calls=calls)
    info = await backend.connect()
    assert info.link == "tcp 127.0.0.1:4403"
    assert calls[0] == "find serial"
    await backend.disconnect()


async def test_both_down_reports_each_reason_and_can_retry(firmware: FakeFirmware) -> None:
    calls: list[str] = []
    backend = _backend(firmware, tcp_up=False, serial_found=False, calls=calls)
    with pytest.raises(RadioError) as err:
        await backend.connect()
    text = str(err.value)
    assert text.startswith("radio offline: ") and "no USB serial device found" in text
    assert "tcp 127.0.0.1:4403" in text and "Connection refused" in text
    assert text.count("radio offline") == 1
    with pytest.raises(RadioError):  # a failed pass leaves the backend usable for the next retry
        await backend.connect()
