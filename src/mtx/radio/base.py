"""Radio interface used by the daemon, web UI and AI layer.

Meshtastic concepts map onto these types: node numbers and ``!xxxxxxxx`` ids,
channels with an index, role and key (the key itself never leaves the
backend), LoRa region and modem preset, positions and telemetry. Every
method that puts energy on the air is listed in :data:`TRANSMITTING_METHODS`;
the service routes those through the airtime governor.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

BROADCAST_NUM = 0xFFFFFFFF


def node_id(num: int) -> str:
    """Meshtastic's printable node id, e.g. ``!a1b2c3d4``."""
    return f"!{num & 0xFFFFFFFF:08x}"


def node_num(node_id_: str) -> int:
    text = node_id_.strip().lower()
    if not text.startswith("!") or len(text) != 9:
        raise ValueError(f"node id {node_id_!r} must look like !a1b2c3d4")
    return int(text[1:], 16)


@dataclass(frozen=True)
class LoraSettings:
    region: str  # e.g. "US", "EU_868", "UNSET"
    modem_preset: str  # e.g. "LONG_FAST"; meaningful when use_preset is true
    use_preset: bool
    bw_khz: float
    sf: int
    cr: int  # coding-rate denominator: 5 means 4/5
    hop_limit: int
    tx_power_dbm: int  # 0 means the firmware's default for the region
    tx_enabled: bool
    frequency_slot: int  # 0 means derived from the primary channel name
    override_frequency_mhz: float


@dataclass(frozen=True)
class DeviceInfo:
    model: str  # hardware model, e.g. "HELTEC_V3"
    firmware: str
    role: str  # e.g. "CLIENT", "ROUTER"
    has_wifi: bool
    has_bluetooth: bool
    link: str  # "serial /dev/ttyUSB0", "tcp host:4403", "ble NAME"


@dataclass(frozen=True)
class SelfInfo:
    num: int
    long_name: str
    short_name: str
    lat: float
    lon: float
    alt: float
    lora: LoraSettings

    @property
    def id(self) -> str:
        return node_id(self.num)


@dataclass(frozen=True)
class Node:
    num: int
    long_name: str
    short_name: str
    hw_model: str
    role: str
    lat: float
    lon: float
    alt: float
    position_time: int
    last_heard: int
    snr: float | None
    hops_away: int | None
    battery_level: int | None
    voltage: float | None
    channel_utilization: float | None
    air_util_tx: float | None
    via_mqtt: bool = False
    is_favorite: bool = False

    @property
    def id(self) -> str:
        return node_id(self.num)


@dataclass(frozen=True)
class Channel:
    index: int
    name: str  # display name; an empty primary name shows the preset name
    role: str  # "PRIMARY" or "SECONDARY"
    encryption: str  # "none", "default key", "simple key" or "custom key"
    is_public: bool  # primary, unencrypted or well-known key: anyone can read it


@dataclass(frozen=True)
class SendResult:
    ok: bool
    packet_id: int = 0
    error: str = ""


class EventKind(StrEnum):
    DISCONNECTED = "disconnected"
    TEXT = "text"  # a text packet addressed to us or to a channel
    ROUTING = "routing"  # ACK/NAK for one of our packets (request_id)
    NODE_UPDATED = "node_updated"
    POSITION = "position"
    TELEMETRY = "telemetry"
    RX = "rx"  # any packet heard, for SNR/RSSI statistics


@dataclass(frozen=True)
class RadioEvent:
    kind: EventKind
    data: dict[str, Any] = field(default_factory=dict)


EventHandler = Callable[[RadioEvent], Awaitable[None]]

TRANSMITTING_METHODS = frozenset({"send_text", "request_telemetry", "request_position", "traceroute"})


class RadioBackend(Protocol):
    """What the daemon needs from a radio. Implementations serialise access
    to the link themselves, so callers may use them concurrently."""

    name: str

    def subscribe(self, handler: EventHandler) -> None: ...

    async def connect(self) -> DeviceInfo: ...

    async def disconnect(self) -> None: ...

    @property
    def connected(self) -> bool: ...

    async def self_info(self) -> SelfInfo: ...

    async def nodes(self) -> list[Node]: ...

    async def channels(self) -> list[Channel]: ...

    async def sync_clock(self, epoch: int) -> None: ...

    async def stats(self) -> dict[str, Any]: ...

    # -- transmitting ------------------------------------------------------
    async def send_text(self, text: str, destination: int, channel: int, want_ack: bool) -> SendResult: ...

    async def request_telemetry(self, destination: int, channel: int) -> dict[str, Any]: ...

    async def request_position(self, destination: int, channel: int) -> dict[str, Any]: ...

    async def traceroute(self, destination: int, channel: int, hop_limit: int) -> dict[str, Any]: ...


class RadioError(RuntimeError):
    """A radio command failed or timed out."""
