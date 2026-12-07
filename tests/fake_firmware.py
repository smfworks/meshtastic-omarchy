"""A small Meshtastic node simulator on a pseudo-terminal, for tests only.

It speaks the real stream protocol (0x94 0xC3 framing, ToRadio/FromRadio
protobufs), so the official ``meshtastic`` library and ``mtx`` talk to it
exactly as they would to a USB radio. Nothing here touches real hardware.
"""

from __future__ import annotations

import contextlib
import os
import pty
import select
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from meshtastic.protobuf import (
    admin_pb2,
    channel_pb2,
    config_pb2,
    mesh_pb2,
    portnums_pb2,
    telemetry_pb2,
)

START1, START2 = 0x94, 0xC3
BROADCAST = 0xFFFFFFFF
ME = 0x11111111
ALICE = 0xA1A1A1A1
BOB = 0xB2B2B2B2
SILENT = 0xC3C3C3C3  # in the node DB, never answers: requests time out
UNREACHABLE = 0xD4D4D4D4  # the firmware gives up: NAK with MAX_RETRANSMIT
CUSTOM_KEY = bytes(range(1, 33))


def frame(msg: Any) -> bytes:
    body = msg.SerializeToString()
    return bytes([START1, START2, len(body) >> 8, len(body) & 0xFF]) + body


def _user(num: int, long_name: str, short: str) -> mesh_pb2.User:
    return mesh_pb2.User(id=f"!{num:08x}", long_name=long_name, short_name=short, hw_model=mesh_pb2.HELTEC_V3)


@dataclass
class FakeFirmware:
    """Answers the handshake and requests the way a Meshtastic node does."""

    respond: bool = True  # False: behave like a port with no Meshtastic node
    reply_bytes: bytes = b""  # what a non-Meshtastic device sends back instead
    received: list[mesh_pb2.ToRadio] = field(default_factory=list)
    master: int = -1
    slave: int = -1
    path: str = ""
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None
    _next_id: int = 5000

    def start(self) -> FakeFirmware:
        self.master, self.slave = pty.openpty()
        self.path = os.ttyname(self.slave)
        self._thread = threading.Thread(target=self._run, daemon=True, name="fake-firmware")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        for fd in (self.master, self.slave):
            with contextlib.suppress(OSError):
                os.close(fd)

    # -- what the "radio" sends ---------------------------------------------
    def send(self, msg: mesh_pb2.FromRadio) -> None:
        with contextlib.suppress(OSError):
            os.write(self.master, frame(msg))

    def packet(
        self,
        sender: int,
        to: int,
        port: int,
        payload: bytes,
        *,
        channel: int = 0,
        request_id: int = 0,
        snr: float = 6.5,
        rssi: int = -97,
    ) -> None:
        self._next_id += 1
        pkt = mesh_pb2.MeshPacket(
            to=to,
            channel=channel,
            id=self._next_id,
            rx_snr=snr,
            rx_rssi=rssi,
            hop_start=3,
            hop_limit=2,
            rx_time=int(time.time()),
        )
        setattr(pkt, "from", sender)
        pkt.decoded.portnum = port
        pkt.decoded.payload = payload
        if request_id:
            pkt.decoded.request_id = request_id
        self.send(mesh_pb2.FromRadio(id=self._next_id, packet=pkt))

    def text(self, sender: int, text: str, to: int = BROADCAST, channel: int = 0) -> None:
        self.packet(sender, to, portnums_pb2.TEXT_MESSAGE_APP, text.encode(), channel=channel)

    def routing(self, sender: int, request_id: int, error: int = mesh_pb2.Routing.NONE) -> None:
        r = mesh_pb2.Routing(error_reason=error)
        self.packet(sender, ME, portnums_pb2.ROUTING_APP, r.SerializeToString(), request_id=request_id)

    def _config(self, nonce: int) -> None:
        self.send(mesh_pb2.FromRadio(id=1, my_info=mesh_pb2.MyNodeInfo(my_node_num=ME)))
        self.send(
            mesh_pb2.FromRadio(
                id=2,
                metadata=mesh_pb2.DeviceMetadata(
                    firmware_version="2.7.15.567b8ea",
                    hw_model=mesh_pb2.HELTEC_V3,
                    hasWifi=True,
                    hasBluetooth=True,
                ),
            )
        )
        nodes = [
            (ME, "Tester Node", "TST", 40.1, -75.1),
            (ALICE, "Alice Base", "ALCE", 40.2, -75.3),
            (BOB, "Bob Trail", "BOB", 0.0, 0.0),
            (SILENT, "Quiet One", "QT", 0.0, 0.0),
            (UNREACHABLE, "Far Away", "FAR", 0.0, 0.0),
        ]
        for i, (num, long_name, short, lat, lon) in enumerate(nodes):
            info = mesh_pb2.NodeInfo(
                num=num,
                user=_user(num, long_name, short),
                snr=7.25,
                last_heard=int(time.time()),
                hops_away=0 if num == ME else 1,
            )
            if lat or lon:
                info.position.latitude_i = int(lat * 1e7)
                info.position.longitude_i = int(lon * 1e7)
                info.position.altitude = 30
            info.device_metrics.battery_level = 90 - i
            info.device_metrics.air_util_tx = 0.4
            info.device_metrics.channel_utilization = 7.5
            self.send(mesh_pb2.FromRadio(id=10 + i, node_info=info))
        lora = config_pb2.Config.LoRaConfig(
            use_preset=True,
            modem_preset=config_pb2.Config.LoRaConfig.LONG_FAST,
            region=config_pb2.Config.LoRaConfig.US,
            hop_limit=3,
            tx_enabled=True,
            tx_power=0,
        )
        self.send(mesh_pb2.FromRadio(id=30, config=config_pb2.Config(lora=lora)))
        self.send(
            mesh_pb2.FromRadio(
                id=31,
                config=config_pb2.Config(
                    device=config_pb2.Config.DeviceConfig(role=config_pb2.Config.DeviceConfig.CLIENT)
                ),
            )
        )
        chans = [
            channel_pb2.Channel(
                index=0, role=channel_pb2.Channel.PRIMARY, settings=channel_pb2.ChannelSettings(psk=b"\x01")
            ),
            channel_pb2.Channel(
                index=1,
                role=channel_pb2.Channel.SECONDARY,
                settings=channel_pb2.ChannelSettings(name="friends", psk=CUSTOM_KEY),
            ),
        ] + [channel_pb2.Channel(index=i, role=channel_pb2.Channel.DISABLED) for i in range(2, 8)]
        for i, ch in enumerate(chans):
            self.send(mesh_pb2.FromRadio(id=40 + i, channel=ch))
        self.send(mesh_pb2.FromRadio(id=60, config_complete_id=nonce))

    def _handle(self, msg: mesh_pb2.ToRadio) -> None:
        self.received.append(msg)
        if msg.want_config_id:
            self._config(msg.want_config_id)
            return
        if not msg.HasField("packet"):
            return
        p = msg.packet
        port = p.decoded.portnum
        if p.to == ME or port == portnums_pb2.ADMIN_APP:
            if p.want_ack:
                self.routing(ME, p.id)
            return
        if p.to == UNREACHABLE:
            self.routing(ME, p.id, mesh_pb2.Routing.MAX_RETRANSMIT)
            return
        if p.to == SILENT:
            return
        if port == portnums_pb2.TEXT_MESSAGE_APP and p.want_ack:
            self.routing(ME if p.to == BROADCAST else p.to, p.id)
        elif port == portnums_pb2.TELEMETRY_APP and p.decoded.want_response:
            tel = telemetry_pb2.Telemetry(time=int(time.time()))
            tel.device_metrics.battery_level = 64
            tel.device_metrics.voltage = 3.9
            self.packet(p.to, ME, port, tel.SerializeToString(), request_id=p.id)
        elif port == portnums_pb2.POSITION_APP and p.decoded.want_response:
            pos = mesh_pb2.Position(
                latitude_i=412345678,
                longitude_i=-741234567,
                altitude=55,
                time=int(time.time()),
                precision_bits=32,
            )
            self.packet(p.to, ME, port, pos.SerializeToString(), request_id=p.id)
        elif port == portnums_pb2.TRACEROUTE_APP and p.decoded.want_response:
            rd = mesh_pb2.RouteDiscovery(
                route=[BOB], snr_towards=[24, 14], route_back=[BOB], snr_back=[16, 29]
            )
            self.packet(p.to, ME, port, rd.SerializeToString(), request_id=p.id)

    def _run(self) -> None:
        buf = b""
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([self.master], [], [], 0.05)
                if not ready:
                    continue
                chunk = os.read(self.master, 4096)
            except OSError:
                return
            if not self.respond:
                if self.reply_bytes:
                    with contextlib.suppress(OSError):
                        os.write(self.master, self.reply_bytes)
                continue
            buf += chunk
            while True:
                start = buf.find(bytes([START1, START2]))
                if start < 0:
                    buf = buf[-1:]
                    break
                if len(buf) < start + 4:
                    buf = buf[start:]
                    break
                size = (buf[start + 2] << 8) | buf[start + 3]
                if len(buf) < start + 4 + size:
                    buf = buf[start:]
                    break
                body = buf[start + 4 : start + 4 + size]
                buf = buf[start + 4 + size :]
                msg = mesh_pb2.ToRadio()
                try:
                    msg.ParseFromString(body)
                except Exception:
                    continue
                self._handle(msg)

    def packets_to_others(self) -> list[mesh_pb2.MeshPacket]:
        """Packets that a real radio would put on the air (not addressed to itself)."""
        return [
            m.packet
            for m in self.received
            if m.HasField("packet")
            and m.packet.to != ME
            and m.packet.decoded.portnum != portnums_pb2.ADMIN_APP
        ]

    def admin_messages(self) -> list[admin_pb2.AdminMessage]:
        out = []
        for m in self.received:
            if m.HasField("packet") and m.packet.decoded.portnum == portnums_pb2.ADMIN_APP:
                a = admin_pb2.AdminMessage()
                a.ParseFromString(m.packet.decoded.payload)
                out.append(a)
        return out
