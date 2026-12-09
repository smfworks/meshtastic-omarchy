"""Offline retry wakes early when a loopback TCP API (meshtasticd) starts listening, and Rescan
retries the whole radio.port list and starts meshtasticd when the MeshStick is plugged in.

Real case (Dec 9 2026): the MeshStick was replugged at 16:15:57, meshtasticd came up at 16:17:29,
and mtxd only connected at 16:18:25 because its retry backoff had grown to 60 s and it only woke
early on serial-port changes (the stick is USB-SPI, not serial). The Flash page's "Rescan devices"
only re-listed serial boards."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from mtx import config as cfg
from mtx.paths import Paths
from mtx.radio import linkwatch
from mtx.radio.base import RadioError
from mtx.service import Service
from tests.fakes import FakeModel, FakeRadio

BOTH = "auto, tcp:127.0.0.1:4403"


class _OfflineRadio(FakeRadio):
    def __init__(self) -> None:
        super().__init__()
        self.connect_calls = 0

    async def connect(self):  # type: ignore[override]
        self.connect_calls += 1
        raise RadioError("radio offline: nothing answered")


def _service(paths: Paths, model: FakeModel, radio: FakeRadio) -> Service:
    return Service(cfg.from_dict({"radio": {"port": BOTH}}).validate(), paths, radio, model)


async def test_retry_wakes_when_tcp_api_starts_listening(
    paths: Paths, model: FakeModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    listening = {"on": False}
    monkeypatch.setattr(linkwatch, "loopback_listening", lambda h, p: listening["on"])
    monkeypatch.setattr("mtx.service.list_candidate_ports", lambda: [])
    radio = _OfflineRadio()
    service = _service(paths, model, radio)
    task = asyncio.create_task(service.run())
    try:
        await asyncio.sleep(7.0)  # let the backoff grow past 2 s (2, 4, 8 ...)
        before = radio.connect_calls
        listening["on"] = True
        start = time.monotonic()
        for _ in range(150):
            if radio.connect_calls > before:
                break
            await asyncio.sleep(0.02)
        assert radio.connect_calls > before
        assert time.monotonic() - start < 3.0  # well before the grown backoff would retry
    finally:
        await service.stop()
        await asyncio.wait_for(task, timeout=2)


async def test_rescan_retries_now(paths: Paths, model: FakeModel, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linkwatch, "loopback_listening", lambda h, p: False)
    monkeypatch.setattr(linkwatch, "meshstick_present", lambda: False)
    radio = _OfflineRadio()
    service = _service(paths, model, radio)
    task = asyncio.create_task(service.run())
    try:
        await asyncio.sleep(7.0)
        before = radio.connect_calls
        out = service.request_rescan()
        assert out["ok"] is True and out["meshtasticd"] == ""
        for _ in range(100):
            if radio.connect_calls > before:
                break
            await asyncio.sleep(0.02)
        assert radio.connect_calls > before
    finally:
        await service.stop()
        await asyncio.wait_for(task, timeout=2)


async def test_rescan_starts_meshtasticd_only_when_stick_is_in_and_api_is_down(
    paths: Paths, model: FakeModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    radio = _OfflineRadio()
    service = _service(paths, model, radio)
    service.stick_starter = lambda: calls.append("start") or "start requested"

    monkeypatch.setattr(linkwatch, "meshstick_present", lambda: True)
    monkeypatch.setattr(linkwatch, "loopback_listening", lambda h, p: False)
    assert service.request_rescan()["meshtasticd"] == "start requested"
    monkeypatch.setattr(linkwatch, "loopback_listening", lambda h, p: True)  # already up
    service.request_rescan()
    monkeypatch.setattr(linkwatch, "loopback_listening", lambda h, p: False)
    monkeypatch.setattr(linkwatch, "meshstick_present", lambda: False)  # no stick
    service.request_rescan()
    assert calls == ["start"]


def test_linkwatch_reads_listening_sockets_and_usb_ids(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
    (proc / "tcp").write_text(
        header
        + "   0: 0100007F:1133 00000000:0000 0A 0 0 0 0 0\n"  # 127.0.0.1:4403 listen
        + "   1: 0100007F:2257 00000000:0000 01 0 0 0 0 0\n"  # established, not listening
    )
    (proc / "tcp6").write_text(header + "   0: 00000000000000000000000001000000:115B 0:0 0A 0 0 0 0 0\n")
    assert linkwatch.loopback_listening("127.0.0.1", 4403, proc)
    assert linkwatch.loopback_listening("::1", 0x115B, proc)
    assert not linkwatch.loopback_listening("127.0.0.1", 0x2257, proc)
    assert not linkwatch.loopback_listening("meshnode.local", 4403, proc)

    usb = tmp_path / "usb"
    (usb / "3-2").mkdir(parents=True)
    assert not linkwatch.meshstick_present(usb)
    (usb / "3-2" / "idVendor").write_text("1a86\n")
    (usb / "3-2" / "idProduct").write_text("5512\n")
    assert linkwatch.meshstick_present(usb)
