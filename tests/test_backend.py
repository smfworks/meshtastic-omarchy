"""MeshtasticBackend driven through the official meshtastic library against a
simulated node on a pseudo-terminal (tests/fake_firmware.py)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import serial  # type: ignore[import-untyped]
from meshtastic.protobuf import config_pb2

from mtx import config as cfg
from mtx.radio.base import BROADCAST_NUM, EventKind, RadioError, RadioEvent
from mtx.radio.lora import DEFAULT_KEY, classify_psk, expand_simple_key
from mtx.radio.meshtastic_backend import MeshtasticBackend, channel_from_pb, lora_from_config
from tests.fake_firmware import ALICE, BOB, ME, SILENT, UNREACHABLE, FakeFirmware


@pytest.fixture
def firmware() -> Iterator[FakeFirmware]:
    fw = FakeFirmware().start()
    yield fw
    fw.stop()


class Events:
    def __init__(self) -> None:
        self.items: list[RadioEvent] = []

    async def __call__(self, event: RadioEvent) -> None:
        self.items.append(event)

    def of(self, kind: EventKind) -> list[dict[str, Any]]:
        return [e.data for e in self.items if e.kind == kind]

    async def wait(self, kind: EventKind, n: int = 1, polls: int = 250) -> list[dict[str, Any]]:
        for _ in range(polls):
            if len(self.of(kind)) >= n:
                break
            await asyncio.sleep(0.02)
        return self.of(kind)


@pytest.fixture
async def linked(firmware: FakeFirmware) -> AsyncIterator[tuple[MeshtasticBackend, Events, FakeFirmware]]:
    backend = MeshtasticBackend(
        cfg.Target("serial", firmware.path), connect_timeout_s=15, request_timeout_s=3
    )
    events = Events()
    backend.subscribe(events)
    await backend.connect()
    yield backend, events, firmware
    await backend.disconnect()


async def test_connect_reads_node_db_config_and_channels_without_transmitting(linked: Any) -> None:
    backend, _, fw = linked
    assert backend.connected
    me = await backend.self_info()
    assert (me.num, me.long_name, me.short_name) == (ME, "Tester Node", "TST")
    assert me.lat == pytest.approx(40.1) and me.lora.region == "US"
    assert (me.lora.modem_preset, me.lora.sf, me.lora.bw_khz, me.lora.cr) == ("LONG_FAST", 11, 250.0, 5)
    nodes = {n.num: n for n in await backend.nodes()}
    assert set(nodes) == {ALICE, BOB, SILENT, UNREACHABLE}  # never ourselves
    assert nodes[ALICE].lat == pytest.approx(40.2) and nodes[ALICE].hw_model == "HELTEC_V3"
    chans = await backend.channels()
    assert [(c.index, c.name, c.role, c.encryption, c.is_public) for c in chans] == [
        (0, "LongFast", "PRIMARY", "default key", True),
        (1, "friends", "SECONDARY", "custom key", False),
    ]
    assert "psk" not in repr(chans).lower()
    assert fw.packets_to_others() == []
    stats = await backend.stats()
    assert stats["air_util_tx"] == pytest.approx(0.4) and stats["nodes"] == 4


async def test_dm_is_acked_by_destination(linked: Any) -> None:
    backend, events, fw = linked
    result = await backend.send_text("hello alice", ALICE, 0, want_ack=True)
    assert result.ok and result.packet_id
    acks = await events.wait(EventKind.ROUTING)
    assert acks[-1] == {"request_id": result.packet_id, "from": ALICE, "error": "NONE"}
    sent = fw.packets_to_others()[-1]
    assert sent.to == ALICE and sent.want_ack and sent.decoded.payload == b"hello alice"


async def test_channel_broadcast_and_nak(linked: Any) -> None:
    backend, events, fw = linked
    ok = await backend.send_text("anyone up?", BROADCAST_NUM, 1, want_ack=True)
    assert fw.packets_to_others()[-1].channel == 1
    bad = await backend.send_text("hello?", UNREACHABLE, 0, want_ack=True)
    acks = await events.wait(EventKind.ROUTING, 2)
    by_id = {a["request_id"]: a for a in acks}
    assert by_id[ok.packet_id]["from"] == ME  # implicit ack: heard a rebroadcast
    assert by_id[bad.packet_id]["error"] == "MAX_RETRANSMIT"


async def test_too_long_text_is_refused_locally(linked: Any) -> None:
    backend, _, fw = linked
    result = await backend.send_text("x" * 234, ALICE, 0, want_ack=True)
    assert not result.ok and "233" in result.error
    assert fw.packets_to_others() == []


async def test_inbound_dm_and_channel_text(linked: Any) -> None:
    _, events, fw = linked
    fw.text(ALICE, "dm for you", to=ME)
    fw.text(BOB, "hello friends", channel=1)
    texts = await events.wait(EventKind.TEXT, 2)
    assert texts[0]["from"] == ALICE and texts[0]["to"] == ME and texts[0]["text"] == "dm for you"
    assert texts[1]["channel"] == 1 and texts[1]["to"] == BROADCAST_NUM and texts[1]["hops"] == 1
    assert texts[1]["snr"] == pytest.approx(6.5) and texts[1]["rssi"] == -97


async def test_requests_parse_replies(linked: Any) -> None:
    backend, _, _ = linked
    tel = await backend.request_telemetry(ALICE, 0)
    assert tel["telemetry"]["deviceMetrics"]["batteryLevel"] == 64
    pos = await backend.request_position(ALICE, 0)
    assert pos["lat"] == pytest.approx(41.2345678) and pos["lon"] == pytest.approx(-74.1234567)
    route = await backend.traceroute(ALICE, 0, 3)
    assert route["towards"] == [BOB] and route["snr_towards"] == [6.0, 3.5]
    assert route["back"] == [BOB] and route["snr_back"] == [4.0, 7.25]


async def test_request_timeout_and_nak_are_errors_not_exits(linked: Any) -> None:
    backend, _, _ = linked
    with pytest.raises(RadioError, match="no answer"):
        await backend.request_telemetry(SILENT, 0)
    with pytest.raises(RadioError, match="max retransmit"):
        await backend.traceroute(UNREACHABLE, 0, 3)
    assert backend.connected  # the library did not take the daemon down


async def test_clock_sync_is_a_local_admin_message(linked: Any) -> None:
    backend, _, fw = linked
    await backend.sync_clock(1_800_000_000)
    for _ in range(50):
        if any(a.set_time_only for a in fw.admin_messages()):
            break
        await asyncio.sleep(0.02)
    assert any(a.set_time_only == 1_800_000_000 for a in fw.admin_messages())
    assert fw.packets_to_others() == []


async def test_connect_fails_cleanly_when_nothing_answers() -> None:
    fw = FakeFirmware(respond=False).start()
    try:
        backend = MeshtasticBackend(cfg.Target("serial", fw.path), connect_timeout_s=2)
        with pytest.raises(RadioError, match="radio offline"):
            await backend.connect()
        assert not backend.connected
        # The port was released: it can be opened exclusively again.
        serial.Serial(fw.path, 115200, exclusive=True).close()
    finally:
        fw.stop()


async def test_connect_does_not_toggle_dtr_or_rts(
    firmware: FakeFirmware, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ESP32's auto-reset circuit turns DTR/RTS edges into resets or bootloader
    entry. Neither the probe nor the connection may set them explicitly."""
    touched: list[str] = []
    real = serial.Serial

    class Recording(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            for name in ("dsrdtr", "rtscts"):
                if name in kwargs:
                    touched.append(name)
            super().__init__(*args, **kwargs)

        def setDTR(self, value: bool = True) -> None:
            touched.append("setDTR")
            super().setDTR(value)

        def setRTS(self, value: bool = True) -> None:
            touched.append("setRTS")
            super().setRTS(value)

        @property
        def dtr(self) -> bool:
            return bool(self._dtr_state)

        @dtr.setter
        def dtr(self, value: bool) -> None:
            if self.is_open:
                touched.append("dtr")
            real.dtr.fset(self, value)

        @property
        def rts(self) -> bool:
            return bool(self._rts_state)

        @rts.setter
        def rts(self, value: bool) -> None:
            if self.is_open:
                touched.append("rts")
            real.rts.fset(self, value)

    monkeypatch.setattr(serial, "Serial", Recording)
    from mtx.radio import discovery

    assert discovery.probe(firmware.path)
    backend = MeshtasticBackend(cfg.Target("serial", firmware.path), connect_timeout_s=15)
    await backend.connect()
    await backend.disconnect()
    assert touched == []


def test_lora_from_custom_settings() -> None:
    lora = config_pb2.Config.LoRaConfig(
        use_preset=False,
        bandwidth=125,
        spread_factor=10,
        coding_rate=6,
        region=config_pb2.Config.LoRaConfig.EU_868,
        hop_limit=5,
    )
    parsed = lora_from_config(lora)
    assert (parsed.region, parsed.use_preset, parsed.bw_khz, parsed.sf, parsed.cr) == (
        "EU_868",
        False,
        125.0,
        10,
        6,
    )


def test_psk_classes() -> None:
    assert classify_psk(b"") == "none" and classify_psk(b"\x00") == "none"
    assert classify_psk(b"\x01") == "default key" and classify_psk(DEFAULT_KEY) == "default key"
    assert classify_psk(b"\x05") == "simple key" and classify_psk(expand_simple_key(5)) == "simple key"
    assert classify_psk(bytes(range(32))) == "custom key"
    import base64

    assert base64.b64encode(DEFAULT_KEY).decode() == "1PG7OiApB1nwvP+rz05pAQ=="


def test_secondary_with_default_key_is_public() -> None:
    from meshtastic.protobuf import channel_pb2

    lora = lora_from_config(config_pb2.Config.LoRaConfig(use_preset=True))
    ch = channel_pb2.Channel(
        index=3,
        role=channel_pb2.Channel.SECONDARY,
        settings=channel_pb2.ChannelSettings(name="hike", psk=b"\x01"),
    )
    parsed = channel_from_pb(ch, lora)
    assert parsed is not None and parsed.is_public and parsed.encryption == "default key"
    off = channel_pb2.Channel(index=4, role=channel_pb2.Channel.DISABLED)
    assert channel_from_pb(off, lora) is None


async def test_service_end_to_end_through_the_library(firmware: FakeFirmware, tmp_path: Any) -> None:
    from mtx.paths import Paths
    from mtx.radio import discovery
    from mtx.service import Service
    from tests.fakes import FakeModel

    paths = Paths(tmp_path / "c", tmp_path / "d", tmp_path / "s")
    paths.ensure()
    backend = MeshtasticBackend(
        cfg.Target("serial", ""),  # "auto": found by the handshake probe
        connect_timeout_s=15,
        request_timeout_s=3,
        find_port=lambda: discovery.find_port(candidates=[firmware.path]),
    )
    service = Service(cfg.Config().validate(), paths, backend, FakeModel())
    try:
        await service._connect()
        assert service.device is not None and service.device.link == f"serial {firmware.path}"
        assert service.status()["connected"] is True
        assert {c["name"] for c in service.store.channels()} == {"LongFast", "friends"}
        firmware.text(ALICE, "are you on the trail?", to=ME)
        for _ in range(100):
            if service.store.messages("dm", "!a1a1a1a1"):
                break
            await asyncio.sleep(0.02)
        [inbound] = service.store.messages("dm", "!a1a1a1a1")
        assert inbound["sender"] == "Alice Base" and inbound["text"] == "are you on the trail?"
        msg = await service.send_text("dm", "!a1a1a1a1", "yes, at the ridge")
        for _ in range(100):
            if (service.store.message(msg["id"]) or {}).get("status") == "delivered":
                break
            await asyncio.sleep(0.02)
        assert (service.store.message(msg["id"]) or {})["status"] == "delivered"
        route = await service.node_request("traceroute", "!a1a1a1a1")
        assert [h["name"] for h in route["towards"]] == ["Tester Node", "Bob Trail", "Alice Base"]
    finally:
        await service.stop()
