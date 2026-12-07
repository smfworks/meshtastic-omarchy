"""Test doubles. Only tests import this module; nothing in src/ does."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mtx.radio.base import (
    BROADCAST_NUM,
    Channel,
    DeviceInfo,
    EventHandler,
    EventKind,
    LoraSettings,
    Node,
    RadioEvent,
    SelfInfo,
    SendResult,
    node_id,
)

ME = 0x11111111
ALICE_NUM = 0xA1A1A1A1
BOB_NUM = 0xB2B2B2B2
ALICE = node_id(ALICE_NUM)
BOB = node_id(BOB_NUM)

LONG_FAST = LoraSettings("US", "LONG_FAST", True, 250.0, 11, 5, 3, 0, True, 0, 0.0)


def node(num: int, long_name: str, short: str, lat: float = 40.0, lon: float = -75.0) -> Node:
    return Node(
        num,
        long_name,
        short,
        "HELTEC_V3",
        "CLIENT",
        lat,
        lon,
        50.0,
        1_700_000_000,
        1_700_000_100,
        6.25,
        1,
        88,
        4.01,
        12.5,
        1.2,
    )


@dataclass
class FakeRadio:
    """Records every call; transmitting calls land in ``sent``."""

    name: str = "fake"
    node_list: list[Node] = field(
        default_factory=lambda: [node(ALICE_NUM, "Alice Base", "ALCE"), node(BOB_NUM, "Bob Trail", "BOB")]
    )
    channel_list: list[Channel] = field(
        default_factory=lambda: [
            Channel(0, "LongFast", "PRIMARY", "default key", True),
            Channel(1, "friends", "SECONDARY", "custom key", False),
            Channel(2, "Shared", "SECONDARY", "default key", True),  # well-known key under another name
        ]
    )
    sent: list[tuple[str, Any]] = field(default_factory=list)
    clock_set: list[int] = field(default_factory=list)
    is_connected: bool = False
    handlers: list[EventHandler] = field(default_factory=list)
    ack_from: int | None = None  # who acknowledges the next text; None = nobody
    ack_error: str = "NONE"
    next_packet_id: int = 1000
    air_util_tx: float | None = 0.1

    def subscribe(self, handler: EventHandler) -> None:
        self.handlers.append(handler)

    async def emit(self, kind: EventKind, **data: Any) -> None:
        for h in self.handlers:
            await h(RadioEvent(kind, data))

    async def connect(self) -> DeviceInfo:
        self.is_connected = True
        return DeviceInfo("HELTEC_V3", "2.7.15.567b8ea", "CLIENT", True, True, "serial /dev/ttyUSB9")

    async def disconnect(self) -> None:
        self.is_connected = False

    @property
    def connected(self) -> bool:
        return self.is_connected

    async def self_info(self) -> SelfInfo:
        return SelfInfo(ME, "Tester Node", "TST", 40.1, -75.1, 30.0, LONG_FAST)

    async def nodes(self) -> list[Node]:
        return list(self.node_list)

    async def channels(self) -> list[Channel]:
        return list(self.channel_list)

    async def sync_clock(self, epoch: int) -> None:
        self.clock_set.append(epoch)

    async def stats(self) -> dict[str, Any]:
        return {
            "battery_level": 91,
            "voltage": 4.05,
            "channel_utilization": 8.5,
            "air_util_tx": self.air_util_tx,
            "uptime_s": 1200,
            "nodes": len(self.node_list),
        }

    async def send_text(self, text: str, destination: int, channel: int, want_ack: bool) -> SendResult:
        self.sent.append(("text", (text, destination, channel, want_ack)))
        self.next_packet_id += 1
        pid = self.next_packet_id
        if self.ack_from is not None:
            await self.emit(
                EventKind.ROUTING, request_id=pid, **{"from": self.ack_from}, error=self.ack_error
            )
        return SendResult(ok=True, packet_id=pid)

    async def request_telemetry(self, destination: int, channel: int) -> dict[str, Any]:
        self.sent.append(("telemetry", destination))
        return {"from": destination, "telemetry": {"deviceMetrics": {"batteryLevel": 77}}}

    async def request_position(self, destination: int, channel: int) -> dict[str, Any]:
        self.sent.append(("position", destination))
        return {"from": destination, "lat": 41.0, "lon": -74.0, "alt": 12.0, "time": 1_700_000_200}

    async def traceroute(self, destination: int, channel: int, hop_limit: int) -> dict[str, Any]:
        self.sent.append(("traceroute", (destination, hop_limit)))
        return {
            "from": destination,
            "towards": [BOB_NUM],
            "snr_towards": [6.0, 3.5],
            "back": [BOB_NUM],
            "snr_back": [4.0, 7.25],
        }


def text_event(
    sender: int, text: str, to: int = BROADCAST_NUM, channel: int = 0, pid: int = 1
) -> dict[str, Any]:
    return {
        "from": sender,
        "to": to,
        "channel": channel,
        "id": pid,
        "text": text,
        "rx_time": 1_700_000_300,
        "snr": 5.5,
        "rssi": -101.0,
        "hops": 1,
        "pki": to != BROADCAST_NUM,
        "via_mqtt": False,
    }


@dataclass
class FakeModel:
    reply: str = "Sunny and 20 C."
    calls: list[tuple[str, str]] = field(default_factory=list)
    fail: Exception | None = None

    async def complete(self, system: str, user: str, max_tokens: int | None = None) -> str:
        self.calls.append((system, user))
        if self.fail:
            raise self.fail
        return self.reply
