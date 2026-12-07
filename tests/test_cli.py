"""The mtx CLI against a real mtxd web API (fake radio, real HTTP on loopback)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

from mtx import cli
from mtx import config as cfg
from mtx.paths import Paths, default_paths
from mtx.service import Service
from mtx.web import WebApp
from tests.fakes import ALICE, ALICE_NUM, BOB, FakeModel, FakeRadio

TOKEN = "c" * 43


@pytest.fixture
def xdg_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    for var, sub in (("XDG_CONFIG_HOME", "cfg"), ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state")):
        monkeypatch.setenv(var, str(tmp_path / sub))
    paths = default_paths()
    paths.ensure()
    return paths


@pytest.fixture
async def daemon(xdg_paths: Paths, radio: FakeRadio, model: FakeModel) -> AsyncIterator[Service]:
    probe = TestServer(_blank_app(), host="127.0.0.1")
    await probe.start_server()
    port = probe.port
    await probe.close()
    config = dataclasses.replace(cfg.Config(), web=cfg.WebConfig(port=port)).validate()
    cfg.save(xdg_paths.config_file, config)
    xdg_paths.token_file.write_text(TOKEN)
    svc = Service(config, xdg_paths, radio, model)
    await svc._connect()
    server = TestServer(WebApp(svc, xdg_paths, TOKEN, port).build(), host="127.0.0.1", port=port)
    await server.start_server()
    yield svc
    await server.close()


def _blank_app():  # type: ignore[no-untyped-def]
    from aiohttp import web

    return web.Application()


async def mtx(*argv: str) -> int:
    return await asyncio.to_thread(cli.main, list(argv))


async def test_status_and_widget(daemon: Service, capsys: pytest.CaptureFixture[str]) -> None:
    assert await mtx("status") == 0
    out = capsys.readouterr().out
    assert "radio connected" in out and "US LONG_FAST preset" in out and "nodes     2" in out
    assert await mtx("widget") == 0
    out = capsys.readouterr().out
    assert '"connected": true' in out and '"nodes": 2' in out


async def test_nodes_and_channels(daemon: Service, capsys: pytest.CaptureFixture[str]) -> None:
    assert await mtx("nodes") == 0
    out = capsys.readouterr().out
    assert ALICE in out and "Alice Base" in out and "1 hop " in out
    assert await mtx("channels") == 0
    out = capsys.readouterr().out
    assert "LongFast" in out and "friends" in out and "private" in out


async def test_send_resolves_names_and_guards_public(
    daemon: Service, radio: FakeRadio, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await mtx("send", "dm", "alice base", "hello") == 0
    assert radio.sent[-1][1][1] == ALICE_NUM
    assert await mtx("send", "channel", "LongFast", "hi all") == 1
    assert "public" in capsys.readouterr().err
    assert len(radio.sent) == 1
    assert await mtx("send", "channel", "friends", "hi") == 0
    assert radio.sent[-1][1][2] == 1


async def test_node_requests_need_yes(
    daemon: Service, radio: FakeRadio, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await mtx("node", "traceroute", "ALCE") == 1
    assert radio.sent == [] and "--yes" in capsys.readouterr().out
    assert await mtx("node", "traceroute", "ALCE", "--yes") == 0
    out = capsys.readouterr().out
    assert "towards:" in out and "Bob Trail (6.0 dB)" in out and "Alice Base (3.5 dB)" in out


async def test_bot_allowlist_by_node(daemon: Service, capsys: pytest.CaptureFixture[str]) -> None:
    assert await mtx("bot", "allow-node", "Bob Trail") == 0
    assert daemon.config.bot.allow_contacts == (BOB,)
    assert await mtx("bot", "deny-node", BOB) == 0
    assert daemon.config.bot.allow_contacts == ()


async def test_unknown_peer_is_a_clean_error(daemon: Service, capsys: pytest.CaptureFixture[str]) -> None:
    assert await mtx("send", "dm", "nobody", "x") == 1
    assert "not in the node list" in capsys.readouterr().err


def test_daemon_down_is_named(xdg_paths: Paths, capsys: pytest.CaptureFixture[str]) -> None:
    cfg.save(xdg_paths.config_file, dataclasses.replace(cfg.Config(), web=cfg.WebConfig(port=1)).validate())
    xdg_paths.token_file.write_text(TOKEN)
    assert cli.main(["status"]) == 1
    assert "mtxd is not running" in capsys.readouterr().err


def test_ports_opens_nothing(
    xdg_paths: Paths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mtx.radio import discovery

    monkeypatch.setattr(cfg, "list_candidate_ports", lambda: ["/dev/ttyACM7", "/dev/ttyUSB3"])
    monkeypatch.setattr(discovery, "ports_in_use", lambda ports: {"/dev/ttyUSB3"})
    monkeypatch.setattr(discovery, "open_like_meshtastic", lambda *a, **k: pytest.fail("ports must not open"))
    cfg.save(
        xdg_paths.config_file,
        dataclasses.replace(cfg.Config(), radio=cfg.RadioConfig(ignore_ports=("/dev/ttyACM7",))).validate(),
    )
    assert cli.main(["ports"]) == 0
    out = capsys.readouterr().out
    assert "/dev/ttyACM7 -> /dev/ttyACM7: ignored" in out
    assert "/dev/ttyUSB3 -> /dev/ttyUSB3: open in another program" in out
