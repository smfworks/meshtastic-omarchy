"""Integration test against real Meshtastic firmware: meshtasticd in simulator mode.

meshtasticd -s runs the actual firmware with a simulated radio (no LoRa hardware,
nothing can reach RF) and serves the TCP API on port 4403. Skipped unless
MTX_SIM_HOST is set, for example:

    podman run -d --rm --name mtx-sim -p 127.0.0.1:4403:4403 \\
        docker.io/meshtastic/meshtasticd:latest meshtasticd -s
    MTX_SIM_HOST=127.0.0.1 uv run pytest -q tests/test_sim.py
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator

import pytest

from mtx import config as cfg
from mtx.radio.base import EventKind, RadioEvent
from mtx.radio.meshtastic_backend import MeshtasticBackend

HOST = os.environ.get("MTX_SIM_HOST", "")
pytestmark = pytest.mark.skipif(not HOST, reason="set MTX_SIM_HOST to a meshtasticd simulator")


@pytest.fixture
async def backend() -> AsyncIterator[MeshtasticBackend]:
    b = MeshtasticBackend(cfg.parse_target(f"tcp:{HOST}"), connect_timeout_s=60, request_timeout_s=30)
    await b.connect()
    yield b
    await b.disconnect()


async def test_reads_real_firmware_state(backend: MeshtasticBackend) -> None:
    assert backend.connected
    me = await backend.self_info()
    assert me.num and me.id.startswith("!") and me.long_name
    assert me.lora.modem_preset  # region/preset come from the firmware's LoRa config
    channels = await backend.channels()
    primary = [c for c in channels if c.index == 0]
    assert primary and primary[0].role == "PRIMARY" and primary[0].is_public
    nodes = await backend.nodes()
    assert all(n.num != me.num for n in nodes)  # own node is reported separately
    stats = await backend.stats()
    assert isinstance(stats, dict)


async def test_clock_sync_is_accepted(backend: MeshtasticBackend) -> None:
    await backend.sync_clock(int(time.time()))


async def test_reconnect_after_disconnect(backend: MeshtasticBackend) -> None:
    await backend.disconnect()
    assert not backend.connected
    await backend.connect()  # the TCP session was released cleanly
    assert (await backend.self_info()).num


async def test_send_gets_an_ack_outcome_from_firmware(backend: MeshtasticBackend) -> None:
    """The simulator has no radio and no MQTT uplink, so this reaches nothing.

    With no neighbour to rebroadcast, real firmware retries a want-ack broadcast
    (about every 7 s, 3 tries) and then reports MAX_RETRANSMIT from its own node.
    """
    routing: list[dict[str, object]] = []

    async def handler(event: RadioEvent) -> None:
        if event.kind is EventKind.ROUTING:
            routing.append(event.data)

    backend.subscribe(handler)
    result = await backend.send_text("mtx simulator check", 0xFFFFFFFF, 0, want_ack=True)
    assert result.ok and result.packet_id
    me = (await backend.self_info()).num
    for _ in range(600):
        mine = [r for r in routing if r.get("request_id") == result.packet_id]
        if mine:
            break
        await asyncio.sleep(0.1)
    assert mine, "firmware never reported an outcome for the packet"
    assert mine[0]["from"] == me and mine[0]["error"] in ("NONE", "MAX_RETRANSMIT")
