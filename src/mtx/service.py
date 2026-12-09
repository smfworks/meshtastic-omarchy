"""The mtx daemon core: owns the radio link, the store and the AI layer."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict
from typing import Any

from mtx import config as cfg
from mtx.ai.assist import Assistant
from mtx.ai.bot import Bot, Inbound
from mtx.ai.llm import ChatModel
from mtx.airtime import AirtimeGovernor, text_packet_bytes, time_on_air
from mtx.config import list_candidate_ports
from mtx.db import Store
from mtx.paths import Paths
from mtx.radio import linkwatch
from mtx.radio.base import (
    BROADCAST_NUM,
    DeviceInfo,
    EventKind,
    RadioBackend,
    RadioError,
    RadioEvent,
    SelfInfo,
    node_id,
    node_num,
)
from mtx.radio.lora import PRESETS, tx_power_display

log = logging.getLogger("mtx.service")

TEXT_MAX_BYTES = 200  # the firmware allows 233; leave room for the [ai] tag and emoji
REQUEST_PACKET_BYTES = 24  # telemetry, position and traceroute requests are small
DEFAULT_TOA = PRESETS["LONG_FAST"]
ACK_STATES = frozenset({"delivered", "relayed"})


class SendError(ValueError):
    pass


def ack_status(error: str, ack_from: int, destination: int, my_num: int) -> str:
    """Meshtastic routing result -> message status.

    ``delivered``: the destination itself acknowledged a direct message.
    ``relayed``: we heard another node rebroadcast it (an implicit ACK), the
    best a broadcast can get. Anything else is ``failed: <reason>``.
    """
    if error != "NONE":
        return f"failed: {error.replace('_', ' ').lower()}"
    if destination != BROADCAST_NUM and ack_from == destination:
        return "delivered"
    if ack_from == my_num or destination == BROADCAST_NUM:
        return "relayed"
    return "delivered"


class Service:
    def __init__(
        self,
        config: cfg.Config,
        paths: Paths,
        backend: RadioBackend,
        model: ChatModel,
        store: Store | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.paths = paths
        self.backend = backend
        self.store = store or Store(paths.db_file)
        self.clock = clock
        self.governor = AirtimeGovernor(config.bot.airtime_fraction)
        self.assistant = Assistant(model)
        self.bot = Bot(config.bot, model, self, self.governor, paths.state_dir / "bot-killed")
        self.device: DeviceInfo | None = None
        self.me: SelfInfo | None = None
        self.last_error = ""
        self.connected_at: float | None = None
        self.last_stats: dict[str, Any] = {}
        self._early_acks: dict[int, tuple[float, dict[str, Any]]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stop = asyncio.Event()
        self._link_down = asyncio.Event()
        self.released_for = ""  # why the radio port is handed over (a flash job), "" when it is not
        self._resume = asyncio.Event()
        self._parked = asyncio.Event()
        self._rescan = asyncio.Event()  # set by POST /api/radio/rescan: retry the whole target list now
        self.stick_starter: Callable[[], str] | None = None  # starts meshtasticd when the MeshStick is in
        backend.subscribe(self._on_event)

    # -- pub/sub for the web UI -------------------------------------------
    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def publish(self, kind: str, data: Any) -> None:
        event = {"type": kind, "data": data, "at": self.clock()}
        for q in list(self._subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(event)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- lifecycle ---------------------------------------------------------
    async def run(self) -> None:
        """Keep the daemon alive: with no radio, idle and retry with backoff."""
        backoff = 2.0
        attempts = 0
        last_log = ""
        last_ports = self._signature()
        while not self._stop.is_set():
            if self.released_for:
                await self._park()
                last_ports = ()
                continue
            try:
                await self._connect()
                backoff = 2.0
                attempts = 0
                last_log = ""
                stats_task = asyncio.create_task(self._stats_loop())
                stop_wait = asyncio.create_task(self._stop.wait())
                down_wait = asyncio.create_task(self._link_down.wait())
                await asyncio.wait({stop_wait, down_wait}, return_when=asyncio.FIRST_COMPLETED)
                for task in (stats_task, stop_wait, down_wait):
                    task.cancel()
            except (RadioError, cfg.ConfigError, OSError) as exc:
                self.last_error = self._radio_error_message(exc)
                attempts += 1
                if self.last_error != last_log or attempts == 1 or attempts % 10 == 0:
                    log.warning("%s (retrying in %.0fs)", self.last_error, backoff)
                    last_log = self.last_error
                else:
                    log.debug("radio still offline: %s (retrying in %.0fs)", self.last_error, backoff)
                self.publish("status", self.status())
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("radio link failed")
                self.publish("status", self.status())
            with contextlib.suppress(Exception):
                await self.backend.disconnect()
            self.connected_at = None
            if self._stop.is_set():
                break
            if self.released_for:
                continue
            woken = await self._wait_for_retry(backoff, last_ports)
            if woken is not None:
                last_ports = woken
                backoff = 2.0
                attempts = 0
            else:
                last_ports = self._signature()
                backoff = min(backoff * 2, 60.0)

    def _radio_error_message(self, exc: BaseException) -> str:
        text = str(exc)
        if "Errno 13" in text or isinstance(exc, PermissionError):
            return (
                "permission denied opening the radio: add yourself to the serial group "
                "(uucp or dialout) and log in again, or run ./install.sh --with-udev"
            )
        if text.startswith("radio offline"):
            return text
        return f"radio offline: {text}"

    def _tcp_targets(self) -> list[tuple[str, int]]:
        try:
            targets = cfg.parse_targets(self.config.radio.port)
        except cfg.ConfigError:
            return []
        return [(t.address, t.port) for t in targets if t.kind == "tcp"]

    def _signature(self) -> tuple[object, ...]:
        """What the offline retry loop watches: serial devices plus which loopback TCP APIs listen."""
        listening = tuple(linkwatch.loopback_listening(h, p) for h, p in self._tcp_targets())
        return (tuple(list_candidate_ports()), listening)

    async def _wait_for_retry(self, backoff: float, last: tuple[object, ...]) -> tuple[object, ...] | None:
        """Wait up to backoff seconds, but return early if a serial device appears or changes, a
        loopback TCP API (meshtasticd) starts or stops listening, or a rescan is requested."""
        deadline = self.clock() + backoff
        while not self._stop.is_set():
            remaining = deadline - self.clock()
            if remaining <= 0:
                return None
            stop_wait = asyncio.create_task(self._stop.wait())
            rescan_wait = asyncio.create_task(self._rescan.wait())
            await asyncio.wait(
                {stop_wait, rescan_wait}, timeout=min(2.0, remaining), return_when=asyncio.FIRST_COMPLETED
            )
            for task in (stop_wait, rescan_wait):
                task.cancel()
            if self.released_for:
                return None
            if self._rescan.is_set():
                self._rescan.clear()
                log.info("rescan requested: retrying the radio list now")
                return self._signature()
            now = self._signature()
            if now != last:
                log.info("radio devices changed: %s -> %s", last, now)
                return now
        return None

    def request_rescan(self) -> dict[str, Any]:
        """Try the whole radio.port list now; start meshtasticd first if the MeshStick is plugged in
        but its API is not listening yet. No RF."""
        started = ""
        tcp = self._tcp_targets()
        if (
            self.stick_starter is not None
            and tcp
            and not any(linkwatch.loopback_listening(h, p) for h, p in tcp)
            and linkwatch.meshstick_present()
        ):
            started = self.stick_starter()
        if not self.backend.connected:
            self._rescan.set()
        return {"ok": True, "connected": self.backend.connected, "meshtasticd": started}

    async def _park(self) -> None:
        """Hold the radio closed while another tool (the flasher) uses the serial port."""
        self.connected_at = None
        self._parked.set()
        log.info("radio released: %s", self.released_for)
        self.publish("status", self.status())
        stop_wait = asyncio.create_task(self._stop.wait())
        resume_wait = asyncio.create_task(self._resume.wait())
        await asyncio.wait({stop_wait, resume_wait}, return_when=asyncio.FIRST_COMPLETED)
        for task in (stop_wait, resume_wait):
            task.cancel()
        self._parked.clear()
        log.info("radio resumed")

    @contextlib.asynccontextmanager
    async def radio_released(self, reason: str, timeout_s: float = 30.0) -> AsyncIterator[None]:
        """Close the radio link and keep it closed for the duration (used by flash jobs)."""
        if self.released_for:
            raise RuntimeError(f"the radio is already released ({self.released_for})")
        self.released_for = reason
        self._resume.clear()
        self._link_down.set()
        try:
            await asyncio.wait_for(self._parked.wait(), timeout_s)
        except TimeoutError:
            self.released_for = ""
            self._resume.set()
            raise RuntimeError("the radio connection did not let go of the serial port in time") from None
        try:
            yield
        finally:
            self.released_for = ""
            self._resume.set()
            self.publish("status", self.status())

    async def stop(self) -> None:
        self._stop.set()
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.backend.disconnect(), timeout=12)

    async def _connect(self) -> None:
        self._link_down.clear()
        self.device = await self.backend.connect()
        self.connected_at = self.clock()
        self.last_error = ""
        if self.config.radio.sync_clock:
            try:
                await self.backend.sync_clock(int(self.clock()))
            except RadioError as exc:
                log.warning("%s", exc)
        await self.refresh()
        log.info(
            "connected: %s firmware %s over %s", self.device.model, self.device.firmware, self.device.link
        )
        self.publish("status", self.status())

    async def refresh(self) -> None:
        if not self.backend.connected:
            raise SendError("radio offline: no Meshtastic radio is connected")
        self.me = await self.backend.self_info()
        self.bot.self_name = self.me.short_name
        self.bot.self_num = self.me.num
        self.store.sync_nodes(await self.backend.nodes(), self.clock())
        self.store.sync_channels(await self.backend.channels())
        if self.me.lat or self.me.lon:
            self.store.add_position(self.me.num, self.me.lat, self.me.lon, self.me.alt, self.clock())
        self.publish("nodes", self.store.nodes())
        self.publish("channels", self.store.channels())

    async def _stats_loop(self) -> None:
        while True:
            try:
                stats = await self.backend.stats()
                self.last_stats = stats
                util = stats.get("air_util_tx")
                if util is not None:
                    extra = self.governor.reconcile(float(util))
                    if extra > 0:
                        self.store.add_airtime(
                            extra, "firmware", "retries, acks and broadcasts sent by the firmware"
                        )
                self.store.add_stats(stats)
                self.publish("stats", self.status())
            except RadioError as exc:
                log.warning("stats poll failed: %s", exc)
            await asyncio.sleep(self.config.radio.stats_interval_s)

    # -- inbound -------------------------------------------------------------
    async def _on_event(self, event: RadioEvent) -> None:
        d = event.data
        if event.kind == EventKind.DISCONNECTED:
            self.last_error = "radio disconnected"
            self._link_down.set()
        elif event.kind == EventKind.TEXT:
            await self._on_text(d)
        elif event.kind == EventKind.ROUTING:
            self._on_routing(d)
        elif event.kind == EventKind.NODE_UPDATED:
            self._spawn(self._refresh_nodes())
        elif event.kind == EventKind.POSITION:
            if d.get("lat") is not None and d.get("lon") is not None and (d["lat"] or d["lon"]):
                self.store.add_position(
                    int(d["from"]), float(d["lat"]), float(d["lon"]), d.get("alt"), self.clock()
                )
                self._spawn(self._refresh_nodes())
        elif event.kind == EventKind.TELEMETRY:
            self.store.add_telemetry(node_id(int(d.get("from", 0))), "push", d.get("telemetry") or {})
        elif event.kind == EventKind.RX:
            self.store.add_rx(_num(d.get("snr")), _num(d.get("rssi")), 0)

    async def _refresh_nodes(self) -> None:
        await asyncio.sleep(0.2)  # several updates usually arrive together
        try:
            self.store.sync_nodes(await self.backend.nodes(), self.clock())
        except RadioError as exc:
            log.debug("node refresh failed: %s", exc)
            return
        self.publish("nodes", self.store.nodes())

    def _sender_name(self, num: int) -> str:
        if self.me is not None and num == self.me.num:
            return self.me.long_name or self.me.short_name or self.me.id
        row = self.store.node(node_id(num))
        if row and (row["short_name"] or row["long_name"]):
            return str(row["long_name"] or row["short_name"])
        return node_id(num)

    async def _on_text(self, d: dict[str, Any]) -> None:
        sender_num = int(d.get("from", 0))
        if self.me is not None and sender_num == self.me.num:
            return  # our own packet echoed back
        to = int(d.get("to", BROADCAST_NUM))
        is_dm = self.me is not None and to == self.me.num
        kind = "dm" if is_dm else "channel"
        peer = node_id(sender_num) if is_dm else str(int(d.get("channel", 0)))
        sender = self._sender_name(sender_num)
        text = str(d.get("text", ""))
        msg_id = self.store.add_message(
            kind=kind,
            direction="in",
            peer=peer,
            sender=sender,
            sender_id=node_id(sender_num),
            text=text,
            sender_ts=int(d.get("rx_time", 0) or 0),
            snr=_num(d.get("snr")),
            rssi=_num(d.get("rssi")),
            hops=d.get("hops"),
            channel=int(d.get("channel", 0)),
            status="received",
            pki=int(bool(d.get("pki"))),
            dedupe=f"{sender_num}:{int(d.get('id', 0))}" if d.get("id") else None,
        )
        if msg_id is None:
            return
        self.publish("message", self.store.message(msg_id))
        self._spawn(self.bot.handle(Inbound(kind, peer, text, sender, node_id(sender_num))))

    def _on_routing(self, d: dict[str, Any]) -> None:
        request_id = int(d.get("request_id", 0))
        msg = self.store.message_by_packet(request_id)
        if msg is None:
            cutoff = time.monotonic() - 120
            self._early_acks = {k: v for k, v in self._early_acks.items() if v[0] > cutoff}
            self._early_acks[request_id] = (time.monotonic(), d)
            return
        self._apply_routing(msg, d)

    def _apply_routing(self, msg: dict[str, Any], d: dict[str, Any]) -> None:
        if msg["status"] == "delivered":
            return  # nothing beats a delivery receipt
        destination = BROADCAST_NUM if msg["kind"] == "channel" else node_num(msg["peer"])
        status = ack_status(
            str(d.get("error", "NONE")), int(d.get("from", 0)), destination, self.me.num if self.me else 0
        )
        if status == "relayed" and msg["status"] == "relayed":
            return
        self.store.set_message_status(int(msg["id"]), status)
        self.publish("message", self.store.message(int(msg["id"])))

    # -- outbound ----------------------------------------------------------
    def _toa(self, size: int) -> float:
        if self.me is None:
            p = DEFAULT_TOA
            return time_on_air(size, p.sf, p.bw_khz, p.cr)
        lora = self.me.lora
        return time_on_air(size, lora.sf, lora.bw_khz, lora.cr)

    def channel_info(self, index: int) -> dict[str, Any] | None:
        return self.store.channel(index)

    def audit(self, action: str, outcome: str, peer: str = "", detail: str = "") -> None:
        self.store.audit(action, outcome, peer, detail)
        self.publish("audit", {"action": action, "outcome": outcome, "peer": peer})

    def max_text_bytes(self, kind: str) -> int:
        return TEXT_MAX_BYTES

    def estimate_airtime(self, kind: str, peer: str, text: str) -> float:
        size = len(text.encode("utf-8"))
        pki = kind == "dm"
        return self._toa(text_packet_bytes(size, pki=pki))

    def _spend(self, seconds: float, source: str, what: str) -> None:
        self.governor.record(seconds, source)
        self.store.add_airtime(seconds, source, what)

    def _require_radio(self) -> None:
        if not self.backend.connected:
            raise SendError("radio offline: no Meshtastic radio is connected")

    async def send_text(self, kind: str, peer: str, text: str, source: str = "user") -> dict[str, Any]:
        text = text.strip()
        if not text:
            raise SendError("message is empty")
        if "\n" in text:
            raise SendError("messages are a single line")
        limit = self.max_text_bytes(kind)
        if len(text.encode("utf-8")) > limit:
            raise SendError(f"message is longer than {limit} bytes")
        if source == "bot" and not text.startswith(self.config.bot.tag):
            raise SendError("bot messages must carry the ai tag")
        if kind not in ("dm", "channel"):
            raise SendError(f"unknown message kind {kind!r}")
        self._require_radio()
        if kind == "dm":
            try:
                dest = node_num(peer)
            except ValueError as exc:
                raise SendError(str(exc)) from exc
            if dest == BROADCAST_NUM:
                raise SendError("a direct message needs one node, not broadcast")
            if self.store.node(peer) is None:
                raise SendError("unknown node: not in the radio's node list")
            channel = 0
        elif kind == "channel":
            try:
                channel = int(peer)
            except ValueError as exc:
                raise SendError("channel must be an index") from exc
            info = self.store.channel(channel)
            if info is None:
                raise SendError("unknown channel")
            if source == "bot" and info["is_public"]:
                raise SendError("the bot never transmits on the primary or a public channel")
            dest = BROADCAST_NUM
        seconds = self.estimate_airtime(kind, peer, text)
        result = await self.backend.send_text(text, dest, channel, want_ack=True)
        if not result.ok:
            raise SendError(f"radio refused: {result.error}")
        self._spend(seconds, source, f"{kind} {peer}")
        msg_id = self.store.add_message(
            kind=kind,
            direction="out",
            peer=peer if kind == "dm" else str(channel),
            sender=self.me.long_name if self.me else "",
            sender_id=self.me.id if self.me else "",
            text=text,
            sender_ts=int(self.clock()),
            channel=channel,
            status="sent",
            packet_id=result.packet_id,
            ai=int(source == "bot"),
        )
        assert msg_id is not None
        early = self._early_acks.pop(result.packet_id, None)
        msg = self.store.message(msg_id) or {}
        if early is not None:
            self._apply_routing(msg, early[1])
            msg = self.store.message(msg_id) or {}
        self.publish("message", msg)
        self._spawn(self._expire(msg_id))
        return msg

    async def _expire(self, msg_id: int, after_s: float = 180.0) -> None:
        """No routing answer at all within the firmware's retry window: say so."""
        await asyncio.sleep(after_s)
        msg = self.store.message(msg_id)
        if msg and msg["status"] == "sent":
            self.store.set_message_status(msg_id, "no ack")
            self.publish("message", self.store.message(msg_id))

    async def node_request(self, kind: str, ident: str) -> dict[str, Any]:
        try:
            dest = node_num(ident)
        except ValueError as exc:
            raise SendError(str(exc)) from exc
        if kind not in ("telemetry", "position", "traceroute"):
            raise SendError(f"unknown request {kind!r}")
        self._require_radio()
        if self.store.node(ident) is None:
            raise SendError("unknown node: not in the radio's node list")
        self._spend(self._toa(REQUEST_PACKET_BYTES), "user", f"{kind} request")
        result: dict[str, Any]
        if kind == "telemetry":
            result = await self.backend.request_telemetry(dest, 0)
        elif kind == "position":
            result = await self.backend.request_position(dest, 0)
            if result.get("lat") and result.get("lon"):
                self.store.add_position(
                    dest, float(result["lat"]), float(result["lon"]), result.get("alt"), self.clock()
                )
                self._spawn(self._refresh_nodes())
        else:
            hop_limit = self.me.lora.hop_limit if self.me and self.me.lora.hop_limit else 3
            result = await self.backend.traceroute(dest, 0, hop_limit)
            result = self._name_route(result, dest)
            self.store.add_traceroute(ident, result)
        self.store.add_telemetry(ident, kind, result)
        return result

    def _name_route(self, result: dict[str, Any], dest: int) -> dict[str, Any]:
        me = self.me.num if self.me else 0
        towards = [me, *result.get("towards", []), dest]
        back = [dest, *result.get("back", []), me] if result.get("back") is not None else []
        return {
            "towards": [{"id": node_id(n), "name": self._sender_name(n)} for n in towards],
            "snr_towards": result.get("snr_towards", []),
            "back": [{"id": node_id(n), "name": self._sender_name(n)} for n in back],
            "snr_back": result.get("snr_back", []),
        }

    # -- config ----------------------------------------------------------------
    def update_bot(self, **changes: Any) -> cfg.BotConfig:
        new = cfg.with_bot(self.config, **changes)
        cfg.save(self.paths.config_file, new)
        self.config = new
        self.bot.update_config(new.bot)
        self.audit("config", "bot updated", detail=", ".join(sorted(changes)))
        return new.bot

    # -- status ----------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        since = self.clock() - 3600
        st = self.last_stats
        return {
            "connected": self.backend.connected,
            "connected_at": self.connected_at,
            "last_error": self.last_error,
            "released_for": self.released_for,
            "link": self.config.radio.port,
            "device": asdict(self.device) if self.device else None,
            "self": _public_self(self.me, self.config.radio.tx_power_cap_dbm),
            "battery_level": st.get("battery_level"),
            "voltage": st.get("voltage"),
            "channel_utilization": st.get("channel_utilization"),
            "air_util_tx": st.get("air_util_tx"),
            "uptime_s": st.get("uptime_s"),
            "airtime": self.governor.snapshot(),
            "rx_last_hour": self.store.rx_summary(since),
            "nodes": len(self.store.nodes()),
            "unread_hint": len(self.store.recent_inbound(since)),
            "bot": {
                "enabled": self.config.bot.enabled,
                "active": self.bot.active,
                "killed": self.bot.kill_file.exists(),
                "allow_contacts": list(self.config.bot.allow_contacts),
                "allow_channels": list(self.config.bot.allow_channels),
                "trigger": self.config.bot.trigger,
                "tag": self.config.bot.tag,
            },
        }


def _public_self(me: SelfInfo | None, tx_power_cap_dbm: int = 0) -> dict[str, Any] | None:
    if me is None:
        return None
    data = asdict(me)
    data["id"] = me.id
    if me.lora is not None:
        data["lora"]["tx_power"] = tx_power_display(me.lora.tx_power_dbm, tx_power_cap_dbm)
    return data


def _num(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
