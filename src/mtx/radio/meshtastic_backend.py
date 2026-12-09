"""Meshtastic radio backend built on the official ``meshtastic`` library.

The library runs its own reader and publishing threads and reports packets
through pypubsub. Everything that arrives here is copied into plain dicts and
handed to the asyncio loop with ``call_soon_threadsafe``; no library object
crosses into the daemon.

Only the four methods in :data:`mtx.radio.base.TRANSMITTING_METHODS` put a
packet on the air. Connecting, reading the node DB, channels and config, and
setting the clock are exchanges with the local node only.

The library's own ``sendTraceRoute``/``sendTelemetry``/``sendPosition``
helpers block, print, and can call ``sys.exit`` on a missing reply, so this
module builds those requests with ``sendData`` and its own response handlers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable, Sequence
from typing import Any

from meshtastic.protobuf import config_pb2, mesh_pb2, portnums_pb2, telemetry_pb2
from pubsub import pub  # type: ignore[import-untyped]

from mtx.config import ConfigError, Target
from mtx.radio import discovery
from mtx.radio.base import (
    BROADCAST_NUM,
    Channel,
    DeviceInfo,
    EventHandler,
    EventKind,
    LoraSettings,
    Node,
    RadioError,
    RadioEvent,
    SelfInfo,
    SendResult,
)
from mtx.radio.lora import channel_is_public, classify_psk, preset_params

log = logging.getLogger("mtx.radio")

InterfaceFactory = Callable[[Target], Any]
PortFinder = Callable[[], tuple[str | None, list[str]]]

TEXT_PAYLOAD_MAX = 233  # mesh_pb2.Constants.DATA_PAYLOAD_LEN


def _default_factory(target: Target, timeout_s: float) -> Any:
    if target.kind == "tcp":
        from meshtastic.tcp_interface import TCPInterface

        return TCPInterface(hostname=target.address, portNumber=target.port, timeout=int(timeout_s))
    if target.kind == "ble":
        from meshtastic.ble_interface import BLEInterface

        return BLEInterface(address=target.address, timeout=int(timeout_s))
    from meshtastic.serial_interface import SerialInterface

    return SerialInterface(devPath=target.address, timeout=int(timeout_s))


def _enum_name(enum: Any, value: int, fallback: str = "UNKNOWN") -> str:
    try:
        return str(enum.Name(value))
    except ValueError:
        return fallback


def _float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def node_from_dict(raw: dict[str, Any]) -> Node:
    user = raw.get("user") or {}
    pos = raw.get("position") or {}
    metrics = raw.get("deviceMetrics") or {}
    num = int(raw.get("num", 0))
    return Node(
        num=num,
        long_name=str(user.get("longName", "")),
        short_name=str(user.get("shortName", "")),
        hw_model=str(user.get("hwModel", "")),
        role=str(user.get("role", "CLIENT")),
        lat=float(pos.get("latitude", 0.0) or 0.0),
        lon=float(pos.get("longitude", 0.0) or 0.0),
        alt=float(pos.get("altitude", 0.0) or 0.0),
        position_time=int(pos.get("time", 0) or 0),
        last_heard=int(raw.get("lastHeard", 0) or 0),
        snr=_float(raw.get("snr")),
        hops_away=_int(raw.get("hopsAway")),
        battery_level=_int(metrics.get("batteryLevel")),
        voltage=_float(metrics.get("voltage")),
        channel_utilization=_float(metrics.get("channelUtilization")),
        air_util_tx=_float(metrics.get("airUtilTx")),
        via_mqtt=bool(raw.get("viaMqtt", False)),
        is_favorite=bool(raw.get("isFavorite", False)),
    )


def lora_from_config(lora: config_pb2.Config.LoRaConfig) -> LoraSettings:
    preset_name = _enum_name(config_pb2.Config.LoRaConfig.ModemPreset, lora.modem_preset, "LONG_FAST")
    preset = preset_params(preset_name)
    if lora.use_preset and preset is not None:
        bw, sf, cr = preset.bw_khz, preset.sf, preset.cr
    else:
        bw, sf, cr = float(lora.bandwidth), int(lora.spread_factor), int(lora.coding_rate)
    return LoraSettings(
        region=_enum_name(config_pb2.Config.LoRaConfig.RegionCode, lora.region, "UNSET"),
        modem_preset=preset_name,
        use_preset=bool(lora.use_preset),
        bw_khz=bw,
        sf=sf,
        cr=cr,
        hop_limit=int(lora.hop_limit),
        tx_power_dbm=int(lora.tx_power),
        tx_enabled=bool(lora.tx_enabled),
        frequency_slot=int(lora.channel_num),
        override_frequency_mhz=float(lora.override_frequency),
    )


def channel_from_pb(ch: Any, lora: LoraSettings) -> Channel | None:
    role = _enum_name(type(ch).Role, ch.role, "DISABLED")
    if role == "DISABLED":
        return None
    name = str(ch.settings.name)
    psk = bytes(ch.settings.psk)
    display = name
    if not display and role == "PRIMARY":
        preset = preset_params(lora.modem_preset)
        display = preset.display if preset and lora.use_preset else "Primary"
    return Channel(
        index=int(ch.index),
        name=display,
        role=role,
        encryption=classify_psk(psk),
        is_public=channel_is_public(int(ch.index), role, name, psk),
    )


def text_event_data(packet: dict[str, Any]) -> dict[str, Any] | None:
    decoded = packet.get("decoded") or {}
    if decoded.get("portnum") != "TEXT_MESSAGE_APP":
        return None
    payload = decoded.get("payload", b"")
    text = decoded.get("text")
    if text is None and isinstance(payload, bytes | bytearray):
        text = bytes(payload).decode("utf-8", errors="replace")
    hop_start, hop_limit = packet.get("hopStart"), packet.get("hopLimit")
    hops = int(hop_start) - int(hop_limit) if hop_start is not None and hop_limit is not None else None
    return {
        "from": int(packet.get("from", 0)),
        "to": int(packet.get("to", 0)),
        "channel": int(packet.get("channel", 0)),
        "id": int(packet.get("id", 0)),
        "text": str(text or ""),
        "rx_time": int(packet.get("rxTime", 0) or 0),
        "snr": _float(packet.get("rxSnr")),
        "rssi": _float(packet.get("rxRssi")),
        "hops": hops,
        "pki": bool(packet.get("pkiEncrypted", False)),
        "via_mqtt": bool(packet.get("viaMqtt", False)),
    }


def routing_event_data(packet: dict[str, Any]) -> dict[str, Any] | None:
    decoded = packet.get("decoded") or {}
    if decoded.get("portnum") != "ROUTING_APP" or decoded.get("requestId") is None:
        return None
    routing = decoded.get("routing") or {}
    return {
        "request_id": int(decoded["requestId"]),
        "from": int(packet.get("from", 0)),
        "error": str(routing.get("errorReason", "NONE")),
    }


def _route_dict(payload: bytes) -> dict[str, Any]:
    rd = mesh_pb2.RouteDiscovery()
    rd.ParseFromString(payload)

    def snrs(values: Any) -> list[float | None]:
        return [None if v == -128 else v / 4.0 for v in values]

    return {
        "towards": [int(n) for n in rd.route],
        "snr_towards": snrs(rd.snr_towards),
        "back": [int(n) for n in rd.route_back],
        "snr_back": snrs(rd.snr_back),
    }


class MeshtasticBackend:
    """One Meshtastic node over serial, TCP or BLE."""

    def __init__(
        self,
        target: Target | Sequence[Target],
        connect_timeout_s: float = 60.0,
        request_timeout_s: float = 60.0,
        ignore_ports: tuple[str, ...] = (),
        factory: InterfaceFactory | None = None,
        find_port: PortFinder | None = None,
    ) -> None:
        self.name = "meshtastic"
        self.targets: tuple[Target, ...] = (target,) if isinstance(target, Target) else tuple(target)
        if not self.targets:
            raise ValueError("MeshtasticBackend needs at least one target")
        self.target = self.targets[0]
        self.connect_timeout_s = connect_timeout_s
        self.request_timeout_s = request_timeout_s
        self.ignore_ports = ignore_ports
        self._factory = factory or (lambda t: _default_factory(t, connect_timeout_s))
        self._find_port = find_port or (lambda: discovery.find_port(ignore_ports))
        self._iface: Any = None
        self._handlers: list[EventHandler] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._send_lock = threading.Lock()
        self._link: str = ""
        self._subscribed = False

    # -- events ------------------------------------------------------------
    def subscribe(self, handler: EventHandler) -> None:
        self._handlers.append(handler)

    def _emit(self, kind: EventKind, data: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        event = RadioEvent(kind, data)

        def dispatch() -> None:
            for handler in self._handlers:
                task: asyncio.Future[None] = asyncio.ensure_future(handler(event), loop=loop)
                task.add_done_callback(_log_task_error)

        loop.call_soon_threadsafe(dispatch)

    def _ours(self, interface: Any) -> bool:
        return interface is not None and interface is self._iface

    def _on_receive(self, packet: dict[str, Any], interface: Any = None) -> None:
        if not self._ours(interface):
            return
        try:
            self._emit(
                EventKind.RX,
                {
                    "snr": _float(packet.get("rxSnr")),
                    "rssi": _float(packet.get("rxRssi")),
                    "from": packet.get("from"),
                },
            )
            text = text_event_data(packet)
            if text is not None:
                self._emit(EventKind.TEXT, text)
                return
            routing = routing_event_data(packet)
            if routing is not None:
                self._emit(EventKind.ROUTING, routing)
                return
            decoded = packet.get("decoded") or {}
            port = decoded.get("portnum")
            if port == "POSITION_APP" and isinstance(decoded.get("position"), dict):
                pos = decoded["position"]
                self._emit(
                    EventKind.POSITION,
                    {
                        "from": int(packet.get("from", 0)),
                        "lat": _float(pos.get("latitude")),
                        "lon": _float(pos.get("longitude")),
                        "alt": _float(pos.get("altitude")),
                        "time": _int(pos.get("time")),
                    },
                )
            elif port == "TELEMETRY_APP" and isinstance(decoded.get("telemetry"), dict):
                tel = {k: v for k, v in decoded["telemetry"].items() if k != "raw"}
                self._emit(EventKind.TELEMETRY, {"from": int(packet.get("from", 0)), "telemetry": tel})
        except Exception:  # pragma: no cover - never let a bad packet kill the library thread
            log.exception("could not handle a packet")

    def _on_node(self, node: dict[str, Any], interface: Any = None) -> None:
        if self._ours(interface):
            with contextlib.suppress(Exception):
                self._emit(EventKind.NODE_UPDATED, {"num": int(node.get("num", 0))})

    def _on_lost(self, interface: Any = None) -> None:
        if self._ours(interface):
            self._emit(EventKind.DISCONNECTED, {})

    def _pub_subscribe(self) -> None:
        if not self._subscribed:
            pub.subscribe(self._on_receive, "meshtastic.receive")
            pub.subscribe(self._on_node, "meshtastic.node.updated")
            pub.subscribe(self._on_lost, "meshtastic.connection.lost")
            self._subscribed = True

    def _pub_unsubscribe(self) -> None:
        if self._subscribed:
            for fn, topic in (
                (self._on_receive, "meshtastic.receive"),
                (self._on_node, "meshtastic.node.updated"),
                (self._on_lost, "meshtastic.connection.lost"),
            ):
                with contextlib.suppress(Exception):
                    pub.unsubscribe(fn, topic)
            self._subscribed = False

    # -- link --------------------------------------------------------------
    @property
    def connected(self) -> bool:
        iface = self._iface
        if iface is None:
            return False
        event = getattr(iface, "isConnected", None)
        return bool(event.is_set()) if event is not None else True

    async def connect(self) -> DeviceInfo:
        """Try each configured target in order; the first radio that answers wins."""
        async with self._lock:
            self._loop = asyncio.get_running_loop()
            failures: list[str] = []
            for configured in self.targets:
                try:
                    return await self._connect_one(configured)
                except RadioError as exc:
                    failures.append(str(exc).removeprefix("radio offline: "))
            if len(failures) == 1:
                raise RadioError(f"radio offline: {failures[0]}")
            raise RadioError("radio offline: " + "; ".join(failures))

    async def _connect_one(self, target: Target) -> DeviceInfo:
        if target.kind == "serial" and not target.address:
            path, notes = await asyncio.to_thread(self._find_port)
            if path is None:
                detail = "; ".join(notes) if notes else "no USB serial device found"
                raise RadioError(f"radio offline: no Meshtastic radio answered ({detail})")
            target = Target("serial", path)
        self._pub_subscribe()
        try:
            self._iface = await asyncio.to_thread(self._factory, target)
        except ConfigError:
            raise
        except Exception as exc:
            self._iface = None
            raise RadioError(f"radio offline: {target.describe()}: {exc}") from exc
        if self._iface is None or getattr(self._iface, "myInfo", None) is None:
            await self._close_iface()
            raise RadioError(f"radio offline: {target.describe()} did not send its node info")
        self._link = target.describe()
        return self._device_info()

    async def _close_iface(self) -> None:
        iface, self._iface = self._iface, None
        if iface is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.to_thread(iface.close), timeout=10)

    async def disconnect(self) -> None:
        async with self._lock:
            await self._close_iface()
            self._pub_unsubscribe()

    def _require(self) -> Any:
        if self._iface is None:
            raise RadioError("radio offline: not connected")
        return self._iface

    def _device_info(self) -> DeviceInfo:
        iface = self._require()
        meta = getattr(iface, "metadata", None)
        me = (iface.nodesByNum or {}).get(iface.myInfo.my_node_num, {}) if iface.nodesByNum else {}
        user = me.get("user") or {}
        return DeviceInfo(
            model=str(
                user.get("hwModel") or (_enum_name(mesh_pb2.HardwareModel, meta.hw_model) if meta else "")
            ),
            firmware=str(meta.firmware_version) if meta is not None else "",
            role=str(user.get("role", "CLIENT")),
            has_wifi=bool(meta.hasWifi) if meta is not None else False,
            has_bluetooth=bool(meta.hasBluetooth) if meta is not None else False,
            link=self._link,
        )

    # -- local reads (no RF) ----------------------------------------------
    def _lora(self) -> LoraSettings:
        iface = self._require()
        return lora_from_config(iface.localNode.localConfig.lora)

    async def self_info(self) -> SelfInfo:
        iface = self._require()
        num = int(iface.myInfo.my_node_num)
        me = node_from_dict((iface.nodesByNum or {}).get(num, {"num": num}))
        return SelfInfo(
            num=num,
            long_name=me.long_name,
            short_name=me.short_name,
            lat=me.lat,
            lon=me.lon,
            alt=me.alt,
            lora=self._lora(),
        )

    async def nodes(self) -> list[Node]:
        iface = self._require()
        mine = int(iface.myInfo.my_node_num)
        raw = list((iface.nodesByNum or {}).values())
        return [node_from_dict(n) for n in raw if int(n.get("num", 0)) not in (mine, BROADCAST_NUM)]

    async def channels(self) -> list[Channel]:
        iface = self._require()
        lora = self._lora()
        out = []
        for ch in iface.localNode.channels or []:
            parsed = channel_from_pb(ch, lora)
            if parsed is not None:
                out.append(parsed)
        return out

    async def sync_clock(self, epoch: int) -> None:
        iface = self._require()
        try:
            await asyncio.wait_for(asyncio.to_thread(iface.localNode.setTime, epoch), timeout=15)
        except Exception as exc:
            raise RadioError(f"could not set the radio clock: {exc}") from exc

    async def stats(self) -> dict[str, Any]:
        iface = self._require()
        num = int(iface.myInfo.my_node_num)
        me = (iface.nodesByNum or {}).get(num, {})
        metrics = dict(me.get("deviceMetrics") or {})
        return {
            "battery_level": _int(metrics.get("batteryLevel")),
            "voltage": _float(metrics.get("voltage")),
            "channel_utilization": _float(metrics.get("channelUtilization")),
            "air_util_tx": _float(metrics.get("airUtilTx")),
            "uptime_s": _int(metrics.get("uptimeSeconds")),
            "nodes": max(len(iface.nodesByNum or {}) - 1, 0),
        }

    # -- transmitting ------------------------------------------------------
    def _send_data(self, **kwargs: Any) -> Any:
        iface = self._require()
        with self._send_lock:
            return iface.sendData(**kwargs)

    async def send_text(self, text: str, destination: int, channel: int, want_ack: bool) -> SendResult:
        data = text.encode("utf-8")
        if len(data) > TEXT_PAYLOAD_MAX:
            return SendResult(False, error=f"text is longer than {TEXT_PAYLOAD_MAX} bytes")
        try:
            packet = await asyncio.to_thread(
                self._send_data,
                data=data,
                destinationId=destination,
                portNum=portnums_pb2.PortNum.TEXT_MESSAGE_APP,
                wantAck=want_ack,
                channelIndex=channel,
            )
        except RadioError:
            raise
        except Exception as exc:
            raise RadioError(f"send failed: {exc}") from exc
        return SendResult(True, packet_id=int(getattr(packet, "id", 0)))

    async def _request(
        self,
        what: str,
        payload: Any,
        port: int,
        destination: int,
        channel: int,
        hop_limit: int | None = None,
        expect: str = "",
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()

        def on_response(packet: dict[str, Any]) -> None:  # runs on the library's reader thread
            decoded = packet.get("decoded") or {}
            copy = {
                "from": int(packet.get("from", 0)),
                "portnum": decoded.get("portnum"),
                "payload": bytes(decoded.get("payload", b"") or b""),
                "routing": dict(decoded.get("routing") or {}),
                "telemetry": {k: v for k, v in (decoded.get("telemetry") or {}).items() if k != "raw"},
                "position": {k: v for k, v in (decoded.get("position") or {}).items() if k != "raw"},
                "snr": _float(packet.get("rxSnr")),
            }

            def resolve() -> None:
                if not future.done():
                    future.set_result(copy)

            loop.call_soon_threadsafe(resolve)

        kwargs: dict[str, Any] = {
            "data": payload,
            "destinationId": destination,
            "portNum": port,
            "wantResponse": True,
            "onResponse": on_response,
            "channelIndex": channel,
        }
        if hop_limit is not None:
            kwargs["hopLimit"] = hop_limit
        try:
            packet = await asyncio.to_thread(self._send_data, **kwargs)
        except RadioError:
            raise
        except Exception as exc:
            raise RadioError(f"{what} failed: {exc}") from exc
        try:
            reply = await asyncio.wait_for(future, timeout=self.request_timeout_s)
        except TimeoutError as exc:
            with contextlib.suppress(Exception):
                self._require().responseHandlers.pop(int(getattr(packet, "id", 0)), None)
            raise RadioError(f"{what}: no answer within {self.request_timeout_s:.0f}s") from exc
        if reply["portnum"] == "ROUTING_APP":
            error = str(reply["routing"].get("errorReason", "NONE"))
            raise RadioError(f"{what}: {error.replace('_', ' ').lower()}")
        if expect and reply["portnum"] != expect:
            raise RadioError(f"{what}: unexpected reply {reply['portnum']}")
        return reply

    async def request_telemetry(self, destination: int, channel: int) -> dict[str, Any]:
        req = telemetry_pb2.Telemetry()
        req.device_metrics.CopyFrom(telemetry_pb2.DeviceMetrics())
        reply = await self._request(
            "telemetry", req, portnums_pb2.PortNum.TELEMETRY_APP, destination, channel, expect="TELEMETRY_APP"
        )
        return {"from": reply["from"], "telemetry": reply["telemetry"]}

    async def request_position(self, destination: int, channel: int) -> dict[str, Any]:
        # An empty Position with want_response, as the official CLI's --request-position does.
        reply = await self._request(
            "position",
            mesh_pb2.Position(),
            portnums_pb2.PortNum.POSITION_APP,
            destination,
            channel,
            expect="POSITION_APP",
        )
        pos = reply["position"]
        return {
            "from": reply["from"],
            "lat": _float(pos.get("latitude")),
            "lon": _float(pos.get("longitude")),
            "alt": _float(pos.get("altitude")),
            "time": _int(pos.get("time")),
            "precision_bits": _int(pos.get("precisionBits")),
        }

    async def traceroute(self, destination: int, channel: int, hop_limit: int) -> dict[str, Any]:
        reply = await self._request(
            "traceroute",
            mesh_pb2.RouteDiscovery(),
            portnums_pb2.PortNum.TRACEROUTE_APP,
            destination,
            channel,
            hop_limit=hop_limit,
            expect="TRACEROUTE_APP",
        )
        result = _route_dict(reply["payload"])
        result["from"] = reply["from"]
        return result


def _log_task_error(task: asyncio.Future[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("radio event handler failed", exc_info=task.exception())
