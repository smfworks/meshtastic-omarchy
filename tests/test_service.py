from __future__ import annotations

import asyncio

import pytest

from mtx import config as cfg
from mtx.paths import Paths
from mtx.radio.base import BROADCAST_NUM, EventKind, RadioError
from mtx.service import SendError, Service, ack_status
from tests.fakes import ALICE, ALICE_NUM, BOB, BOB_NUM, ME, FakeModel, FakeRadio, text_event


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0.01)


async def test_connect_syncs_clock_and_reads_radio(service: Service, radio: FakeRadio) -> None:
    assert len(radio.clock_set) == 1
    assert {n["long_name"] for n in service.store.nodes()} == {"Alice Base", "Bob Trail"}
    public = [c for c in service.store.channels() if c["is_public"]]
    assert {c["name"] for c in public} == {"LongFast", "Shared"}
    assert service.store.positions("!11111111")[0]["lat"] == pytest.approx(40.1)
    assert radio.sent == []  # connecting transmits nothing


async def test_inbound_dm_is_stored_once(service: Service, radio: FakeRadio) -> None:
    payload = text_event(ALICE_NUM, "hi", to=ME, pid=77)
    await radio.emit(EventKind.TEXT, **payload)
    await radio.emit(EventKind.TEXT, **payload)  # the same packet heard twice
    msgs = service.store.messages("dm", ALICE)
    assert len(msgs) == 1
    assert msgs[0]["sender"] == "Alice Base" and msgs[0]["snr"] == 5.5 and msgs[0]["pki"] == 1


async def test_broadcast_lands_in_its_channel(service: Service, radio: FakeRadio) -> None:
    await radio.emit(EventKind.TEXT, **text_event(BOB_NUM, "trail is clear", channel=1, pid=5))
    msgs = service.store.messages("channel", "1")
    assert [m["text"] for m in msgs] == ["trail is clear"] and msgs[0]["sender_id"] == BOB


async def test_own_echo_is_ignored(service: Service, radio: FakeRadio) -> None:
    await radio.emit(EventKind.TEXT, **text_event(ME, "mine", channel=1, pid=6))
    assert service.store.messages("channel", "1") == []


async def test_dm_send_is_delivered_when_destination_acks(service: Service, radio: FakeRadio) -> None:
    radio.ack_from = ALICE_NUM  # the ack beats our own bookkeeping (early-ack path)
    msg = await service.send_text("dm", ALICE, "hello alice")
    assert msg["status"] == "delivered"
    assert radio.sent[0] == ("text", ("hello alice", ALICE_NUM, 0, True))
    assert service.governor.used("user") > 0


async def test_late_ack_and_implicit_ack(service: Service, radio: FakeRadio) -> None:
    msg = await service.send_text("channel", "1", "anyone near the ridge?")
    assert msg["status"] == "sent" and radio.sent[0][1][1] == BROADCAST_NUM
    await radio.emit(EventKind.ROUTING, request_id=msg["packet_id"], error="NONE", **{"from": ME})
    assert (service.store.message(msg["id"]) or {})["status"] == "relayed"


async def test_nak_marks_failure_with_reason(service: Service, radio: FakeRadio) -> None:
    msg = await service.send_text("dm", BOB, "you there?")
    await radio.emit(EventKind.ROUTING, request_id=msg["packet_id"], error="MAX_RETRANSMIT", **{"from": ME})
    assert (service.store.message(msg["id"]) or {})["status"] == "failed: max retransmit"


def test_ack_status_rules() -> None:
    assert ack_status("NONE", ALICE_NUM, ALICE_NUM, ME) == "delivered"
    assert ack_status("NONE", ME, ALICE_NUM, ME) == "relayed"
    assert ack_status("NONE", BOB_NUM, BROADCAST_NUM, ME) == "relayed"
    assert ack_status("NO_RESPONSE", ALICE_NUM, ALICE_NUM, ME) == "failed: no response"


async def test_bot_can_never_send_on_public_channel(service: Service, radio: FakeRadio) -> None:
    for idx in ("0", "2"):
        with pytest.raises(SendError, match="primary or a public"):
            await service.send_text("channel", idx, "[ai] hi", source="bot")
    assert radio.sent == []


async def test_bot_messages_must_carry_tag(service: Service) -> None:
    with pytest.raises(SendError, match="tag"):
        await service.send_text("channel", "1", "untagged", source="bot")


async def test_length_and_shape_limits(service: Service) -> None:
    with pytest.raises(SendError, match="longer"):
        await service.send_text("dm", ALICE, "x" * 201)
    with pytest.raises(SendError, match="single line"):
        await service.send_text("dm", ALICE, "a\nb")
    with pytest.raises(SendError, match="unknown node"):
        await service.send_text("dm", "!0000abcd", "hi")
    with pytest.raises(SendError, match="node id"):
        await service.send_text("dm", "alice", "hi")
    with pytest.raises(SendError, match="broadcast"):
        await service.send_text("dm", "!ffffffff", "hi")


async def test_end_to_end_bot_reply_on_private_channel(service: Service, radio: FakeRadio) -> None:
    service.update_bot(enabled=True, allow_channels=("friends",))
    await radio.emit(EventKind.TEXT, **text_event(BOB_NUM, "@ai status?", channel=1, pid=9))
    await settle()
    sent = [s for s in radio.sent if s[0] == "text"]
    assert len(sent) == 1 and sent[0][1][0].startswith("[ai] ") and sent[0][1][2] == 1
    assert service.governor.used("bot") > 0


async def test_end_to_end_primary_channel_stays_silent(service: Service, radio: FakeRadio) -> None:
    service.update_bot(enabled=True, allow_channels=("friends",))
    await radio.emit(EventKind.TEXT, **text_event(BOB_NUM, "@ai hello?", channel=0, pid=10))
    await settle()
    assert radio.sent == []


async def test_status_reports_node_and_lora_without_secrets(service: Service) -> None:
    st = service.status()
    assert st["self"]["id"] == "!11111111"
    assert st["self"]["lora"]["modem_preset"] == "LONG_FAST"
    assert "psk" not in str(st).lower()


async def test_node_requests_go_through_airtime_ledger(service: Service, radio: FakeRadio) -> None:
    before = service.governor.used()
    tel = await service.node_request("telemetry", ALICE)
    assert tel["telemetry"]["deviceMetrics"]["batteryLevel"] == 77
    pos = await service.node_request("position", ALICE)
    assert service.store.positions(ALICE)[-1]["lat"] == pytest.approx(pos["lat"])
    route = await service.node_request("traceroute", ALICE)
    assert [hop["name"] for hop in route["towards"]] == ["Tester Node", "Bob Trail", "Alice Base"]
    assert service.store.traceroutes(ALICE)[0]["route"]["towards"][1]["id"] == BOB
    assert radio.sent[-1] == ("traceroute", (ALICE_NUM, 3))
    assert service.governor.used() > before
    with pytest.raises(SendError):
        await service.node_request("reboot", ALICE)


async def test_firmware_airtime_is_folded_in(service: Service, radio: FakeRadio) -> None:
    radio.air_util_tx = 0.5  # 18 s in the last hour
    service.config = cfg.Config(radio=cfg.RadioConfig(stats_interval_s=3600)).validate()
    task = asyncio.create_task(service._stats_loop())
    await settle()
    task.cancel()
    assert service.governor.used("firmware") == pytest.approx(18.0, abs=0.5)
    assert service.status()["air_util_tx"] == 0.5


async def test_position_event_moves_node(service: Service, radio: FakeRadio) -> None:
    await radio.emit(EventKind.POSITION, **{"from": BOB_NUM}, lat=40.5, lon=-75.5, alt=10.0, time=1)
    assert service.store.positions(BOB)[-1]["lon"] == pytest.approx(-75.5)


class _MissingRadio(FakeRadio):
    """Connect always fails, as when no Meshtastic radio is present."""

    def __init__(self) -> None:
        super().__init__()
        self.connect_calls = 0

    async def connect(self):  # type: ignore[override]
        self.connect_calls += 1
        raise RadioError("radio offline: no Meshtastic radio answered (no USB serial device found)")


async def test_service_stays_up_when_radio_is_missing(paths: Paths, model: FakeModel) -> None:
    radio = _MissingRadio()
    service = Service(cfg.Config().validate(), paths, radio, model)
    task = asyncio.create_task(service.run())
    try:
        for _ in range(30):
            await asyncio.sleep(0.02)
            if radio.connect_calls and service.last_error:
                break
        assert radio.connect_calls == 1  # backoff is 2s; must not busy-loop
        assert service.backend.connected is False
        assert "radio offline" in service.last_error
        assert service.status()["connected"] is False
        with pytest.raises(SendError, match="radio offline"):
            await service.send_text("channel", "1", "hi")
        draft = await service.assistant.draft([], "say we are packing up", 140)
        assert draft
    finally:
        await service.stop()
        await asyncio.wait_for(task, timeout=2)
        assert radio.connect_calls <= 2
