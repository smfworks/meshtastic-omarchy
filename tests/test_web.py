from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from aiohttp.test_utils import TestClient, TestServer

from mtx import config as cfg
from mtx.paths import Paths
from mtx.service import Service
from mtx.web import WebApp
from tests.fakes import ALICE, FakeModel, FakeRadio

TOKEN = "t" * 43


@pytest.fixture
async def client(service: Service, paths: Paths) -> AsyncIterator[TestClient]:
    server = TestServer(WebApp(service, paths, TOKEN, 0).build(), host="127.0.0.1")
    await server.start_server()
    app_port = server.port
    web = WebApp(service, paths, TOKEN, app_port)
    await server.close()
    server = TestServer(web.build(), host="127.0.0.1", port=app_port)
    c = TestClient(server)
    await c.start_server()
    yield c
    await c.close()


AUTH = {"Authorization": f"Bearer {TOKEN}"}


async def test_requires_token(client: TestClient) -> None:
    assert (await client.get("/api/status")).status == 401
    assert (await client.get("/api/status", headers={"Authorization": "Bearer wrong"})).status == 401
    assert (await client.get("/api/status", headers=AUTH)).status == 200


async def test_rejects_foreign_host_and_origin(client: TestClient) -> None:
    r = await client.get("/api/status", headers={**AUTH, "Host": "evil.example"})
    assert r.status == 421
    r = await client.post("/api/bot/kill", headers={**AUTH, "Origin": "http://evil.example"})
    assert r.status == 403


async def test_login_code_is_single_use(client: TestClient) -> None:
    code = (await (await client.post("/api/login-code", headers=AUTH)).json())["code"]
    first = await client.get(f"/login?c={code}", allow_redirects=False)
    assert first.status == 302 and "mtx_token" in first.cookies
    second = await client.get(f"/login?c={code}", allow_redirects=False)
    assert second.status == 401


async def test_public_channel_send_needs_confirmation(client: TestClient, radio: FakeRadio) -> None:
    for peer in ("0", "2"):  # the primary channel, and a secondary with the default key
        r = await client.post("/api/send", headers=AUTH, json={"kind": "channel", "peer": peer, "text": "hi"})
        assert r.status == 409 and "public" in (await r.json())["error"]
    assert radio.sent == []
    r = await client.post(
        "/api/send", headers=AUTH, json={"kind": "channel", "peer": "0", "text": "hi", "confirm_public": True}
    )
    assert r.status == 200 and radio.sent[0][0] == "text" and radio.sent[0][1][:3] == ("hi", 0xFFFFFFFF, 0)
    r = await client.post("/api/send", headers=AUTH, json={"kind": "channel", "peer": "1", "text": "hi"})
    assert r.status == 200  # a private channel needs no confirmation


async def test_bot_allowlist_refuses_public(client: TestClient) -> None:
    for name in ("Public", "LongFast"):
        r = await client.post("/api/bot", headers=AUTH, json={"allow_channels": [name]})
        assert r.status == 400


async def test_nodes_and_node_requests(client: TestClient, radio: FakeRadio) -> None:
    nodes = await (await client.get("/api/nodes", headers=AUTH)).json()
    assert {n["id"] for n in nodes} == {ALICE, "!b2b2b2b2"}
    r = await client.post(f"/api/node/{ALICE}/request/traceroute", headers=AUTH)
    assert r.status == 200 and (await r.json())["towards"][0]["id"] == "!11111111"
    hist = await (await client.get(f"/api/node/{ALICE}/traceroutes", headers=AUTH)).json()
    assert len(hist) == 1
    r = await client.post(f"/api/node/{ALICE}/request/position", headers=AUTH)
    assert r.status == 200
    track = await (await client.get(f"/api/node/{ALICE}/positions", headers=AUTH)).json()
    assert track[-1]["lat"] == 41.0


async def test_estimate_and_messages(client: TestClient) -> None:
    est = await (
        await client.post("/api/estimate", headers=AUTH, json={"kind": "dm", "peer": ALICE, "text": "hey"})
    ).json()
    assert est["bytes"] == 3 and est["limit"] == 200 and est["airtime_s"] > 0
    r = await client.get(f"/api/messages?kind=dm&peer={ALICE}", headers=AUTH)
    assert r.status == 200 and await r.json() == []


async def test_bad_node_id_and_request_kind(client: TestClient, radio: FakeRadio) -> None:
    assert (await client.post("/api/node/zz/request/telemetry", headers=AUTH)).status == 400
    assert (await client.post("/api/node/a1a1a1a1/request/telemetry", headers=AUTH)).status == 400
    assert (await client.post(f"/api/node/{ALICE}/request/reboot", headers=AUTH)).status == 400
    assert radio.sent == []


async def test_map_asset_path_traversal_refused(client: TestClient) -> None:
    r = await client.get("/map-assets/..%2F..%2Fstate%2Fapi-token", headers=AUTH)
    assert r.status in (400, 404)


async def test_index_served_with_csp(client: TestClient) -> None:
    r = await client.get("/", headers=AUTH)
    body = await r.text()
    assert r.status == 200 and "Content-Security-Policy" in body


async def test_login_can_deep_link_a_tab(client: TestClient) -> None:
    code = (await (await client.post("/api/login-code", headers=AUTH)).json())["code"]
    r = await client.get(f"/login?c={code}&tab=map", allow_redirects=False)
    assert r.headers["Location"] == "/#tab=map"
    code = (await (await client.post("/api/login-code", headers=AUTH)).json())["code"]
    r = await client.get(f"/login?c={code}&tab=javascript:alert(1)", allow_redirects=False)
    assert r.headers["Location"] == "/"


@pytest.fixture
async def offline_client(paths: Paths) -> AsyncIterator[TestClient]:
    radio = FakeRadio()  # never connected
    service = Service(cfg.Config().validate(), paths, radio, FakeModel())
    probe = TestServer(WebApp(service, paths, TOKEN, 0).build(), host="127.0.0.1")
    await probe.start_server()
    port = probe.port
    await probe.close()
    web = WebApp(service, paths, TOKEN, port)
    client = TestClient(TestServer(web.build(), host="127.0.0.1", port=port))
    await client.start_server()
    yield client
    await client.close()


async def test_ai_draft_works_when_radio_is_offline(offline_client: TestClient) -> None:
    # The old UI failed to fetch because the daemon was down. With the daemon up and
    # no radio, assist must still return a draft.
    status = await (await offline_client.get("/api/status", headers=AUTH)).json()
    assert status["connected"] is False
    r = await offline_client.post(
        "/api/ai/draft",
        headers=AUTH,
        json={"kind": "channel", "peer": "1", "intent": "tell them we will be late"},
    )
    assert r.status == 200
    body = await r.json()
    assert body.get("text")
    send = await offline_client.post(
        "/api/send", headers=AUTH, json={"kind": "channel", "peer": "1", "text": "hi"}
    )
    assert send.status == 409
    assert "radio offline" in (await send.json())["error"]


async def test_scratch_pad_drafts_with_no_radio_and_no_channels(offline_client: TestClient) -> None:
    """A fresh install with no radio has no channels, so the UI drafts in a scratch pad."""
    assert await (await offline_client.get("/api/channels", headers=AUTH)).json() == []
    r = await offline_client.post(
        "/api/ai/draft", headers=AUTH, json={"kind": "draft", "peer": "", "intent": "meetup moved to 9am"}
    )
    assert r.status == 200 and (await r.json())["text"]
    send = await offline_client.post(
        "/api/send", headers=AUTH, json={"kind": "draft", "peer": "", "text": "x"}
    )
    assert send.status in (400, 409)  # a scratch-pad draft can never be sent
