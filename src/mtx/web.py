"""Local HTTP + WebSocket API and static web UI (loopback only, token auth)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from mtx.ai.llm import LLMUnavailable
from mtx.flash.manager import Flasher
from mtx.flash.web import FlashRoutes
from mtx.maps.download import status as maps_status
from mtx.maps.tiles import TileSet
from mtx.paths import Paths
from mtx.radio.base import RadioError
from mtx.service import SendError, Service

log = logging.getLogger("mtx.web")

STATIC_DIR = Path(__file__).parent / "webui"
COOKIE = "mtx_token"
LOGIN_CODE_TTL_S = 60.0
UI_TABS = frozenset({"chats", "nodes", "map", "ai", "radio", "flash"})
_NODE_RE = re.compile(r"^![0-9a-f]{8}$")
_ASSET_RE = re.compile(r"^[A-Za-z0-9 _.\-/]+$")

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def load_or_create_token(path: Path) -> str:
    if path.exists():
        token = path.read_text().strip()
        if len(token) >= 32:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(token + "\n")
    return token


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, default=str))


def _error(message: str, status: int = 400) -> web.Response:
    return _json({"error": message}, status=status)


def _node(request: web.Request) -> str:
    ident = request.match_info["node"].lower()
    if not _NODE_RE.match(ident):
        raise web.HTTPBadRequest(text="bad node id: use !a1b2c3d4")
    return ident


class WebApp:
    def __init__(
        self, service: Service, paths: Paths, token: str, port: int, flasher: Flasher | None = None
    ) -> None:
        self.service = service
        self.paths = paths
        self.token = token
        self.port = port
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        self.tiles = TileSet(paths.maps_dir / "us")
        self.assets_dir = paths.maps_dir / "assets"
        self._login_codes: dict[str, float] = {}
        self.flasher = flasher

    # -- middleware ----------------------------------------------------------
    @web.middleware
    async def guard(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.host not in self.allowed_hosts:
            return web.Response(status=421, text="wrong host")
        origin = request.headers.get("Origin")
        if origin is not None and origin not in self.allowed_origins:
            return web.Response(status=403, text="cross-origin request refused")
        if request.path != "/login":
            supplied = request.cookies.get(COOKIE, "")
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                supplied = auth[7:]
            if not secrets.compare_digest(supplied.encode(), self.token.encode()):
                if request.path == "/":
                    return web.Response(
                        status=401,
                        content_type="text/html",
                        text="<h1>Meshtastic for Omarchy</h1><p>Open the app with <code>mtx open</code>.</p>",
                    )
                return _error("unauthorized", 401)
        try:
            response = await handler(request)
        except SendError as exc:
            status = 409 if str(exc).startswith("radio offline") else 400
            return _error(str(exc), status)
        except ValueError as exc:
            return _error(str(exc))
        except LLMUnavailable as exc:
            return _error(f"The local model is offline: {exc}", 503)
        except RadioError as exc:
            return _error(str(exc), 502)
        except TimeoutError:
            return _error("radio did not answer in time", 504)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def build(self) -> web.Application:
        app = web.Application(middlewares=[self.guard], client_max_size=64 * 1024)
        r = app.router
        r.add_get("/login", self.login)
        r.add_post("/api/login-code", self.login_code)
        r.add_get("/", self.index)
        r.add_get("/ws", self.ws)
        r.add_get("/api/status", self.status)
        r.add_get("/api/nodes", self.nodes)
        r.add_get("/api/channels", self.channels)
        r.add_get("/api/conversations", self.conversations)
        r.add_get("/api/messages", self.messages)
        r.add_post("/api/send", self.send)
        r.add_post("/api/estimate", self.estimate)
        r.add_post("/api/refresh", self.refresh)
        r.add_post("/api/radio/rescan", self.rescan_radio)
        r.add_post("/api/node/{node}/request/{kind}", self.node_request)
        r.add_get("/api/node/{node}/telemetry", self.node_telemetry)
        r.add_get("/api/node/{node}/positions", self.node_positions)
        r.add_get("/api/node/{node}/traceroutes", self.node_traceroutes)
        r.add_get("/api/maps", self.maps)
        r.add_get("/tiles/{z}/{x}/{y}.mvt", self.tile)
        r.add_get("/map-assets/{path:.+}", self.map_asset)
        r.add_post("/api/ai/summarize", self.ai_summarize)
        r.add_post("/api/ai/draft", self.ai_draft)
        r.add_post("/api/ai/compress", self.ai_compress)
        r.add_get("/api/ai/audit", self.ai_audit)
        r.add_post("/api/bot", self.bot_update)
        r.add_post("/api/bot/kill", self.bot_kill)
        r.add_post("/api/bot/revive", self.bot_revive)
        if self.flasher is not None:
            # Uploads stream through multipart with their own size cap; JSON bodies keep the 64 KB limit.
            FlashRoutes(self.flasher).register(r)
        r.add_static("/static", STATIC_DIR, show_index=False, follow_symlinks=False)
        return app

    # -- pages ---------------------------------------------------------------
    async def login_code(self, request: web.Request) -> web.StreamResponse:
        """A single-use code, valid for a minute, so the token never lands in
        browser history."""
        now = time.monotonic()
        self._login_codes = {c: t for c, t in self._login_codes.items() if t > now}
        code = secrets.token_urlsafe(24)
        self._login_codes[code] = now + LOGIN_CODE_TTL_S
        return _json({"code": code, "url": f"http://127.0.0.1:{self.port}/login?c={code}"})

    async def login(self, request: web.Request) -> web.StreamResponse:
        code = request.query.get("c", "")
        expires = self._login_codes.pop(code, 0.0) if code else 0.0
        if expires <= time.monotonic():
            return web.Response(
                status=401,
                content_type="text/html",
                text=(
                    "<h1>Meshtastic for Omarchy</h1>"
                    "<p>This sign-in link has expired. Run <code>mtx open</code> again.</p>"
                ),
            )
        tab = request.query.get("tab", "")
        resp = web.HTTPFound(f"/#tab={tab}" if tab in UI_TABS else "/")
        resp.set_cookie(COOKIE, self.token, httponly=True, samesite="Strict", path="/")
        raise resp

    async def index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def ws(self, request: web.Request) -> web.StreamResponse:
        sock = web.WebSocketResponse(heartbeat=30)
        await sock.prepare(request)
        queue = self.service.subscribe()
        await sock.send_json({"type": "status", "data": self.service.status()}, dumps=_dumps)

        async def pump() -> None:
            while True:
                event = await queue.get()
                await sock.send_json(event, dumps=_dumps)

        task = asyncio.create_task(pump())
        try:
            async for msg in sock:
                if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self.service.unsubscribe(queue)
        return sock

    # -- api -----------------------------------------------------------------
    async def status(self, request: web.Request) -> web.StreamResponse:
        data = self.service.status()
        data["maps"] = maps_status(self.paths.maps_dir / "us")
        return _json(data)

    async def nodes(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.nodes())

    async def channels(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.channels())

    async def conversations(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.conversations())

    async def messages(self, request: web.Request) -> web.StreamResponse:
        kind = request.query.get("kind", "")
        peer = request.query.get("peer", "")
        if kind not in ("dm", "channel") or not peer:
            return _error("kind and peer are required")
        before = request.query.get("before")
        return _json(self.service.store.messages(kind, peer, before_id=int(before) if before else None))

    async def _body(self, request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except json.JSONDecodeError as exc:
            raise SendError("request body must be JSON") from exc
        if not isinstance(data, dict):
            raise SendError("request body must be a JSON object")
        return data

    async def send(self, request: web.Request) -> web.StreamResponse:
        body = await self._body(request)
        kind, peer, text = str(body.get("kind", "")), str(body.get("peer", "")), str(body.get("text", ""))
        if kind == "channel" and not body.get("confirm_public"):
            try:
                info = self.service.store.channel(int(peer))
            except ValueError as exc:
                raise SendError("channel must be an index") from exc
            if info and info["is_public"]:
                return _error(
                    "this channel is public (anyone on the mesh can read it); "
                    "sending needs confirm_public=true",
                    409,
                )
        return _json(await self.service.send_text(kind, peer, text, source="user"))

    async def estimate(self, request: web.Request) -> web.StreamResponse:
        body = await self._body(request)
        kind, peer, text = str(body.get("kind", "")), str(body.get("peer", "")), str(body.get("text", ""))
        return _json(
            {
                "bytes": len(text.encode("utf-8")),
                "limit": self.service.max_text_bytes(kind),
                "airtime_s": round(self.service.estimate_airtime(kind, peer, text), 3) if text else 0,
            }
        )

    async def rescan_radio(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.request_rescan())

    async def refresh(self, request: web.Request) -> web.StreamResponse:
        await self.service.refresh()
        return _json({"ok": True})

    async def node_request(self, request: web.Request) -> web.StreamResponse:
        return _json(await self.service.node_request(request.match_info["kind"], _node(request)))

    async def node_telemetry(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.telemetry(_node(request)))

    async def node_positions(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.positions(_node(request)))

    async def node_traceroutes(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.traceroutes(_node(request)))

    async def maps(self, request: web.Request) -> web.StreamResponse:
        data = maps_status(self.paths.maps_dir / "us")
        data["assets"] = (self.assets_dir / "fonts").is_dir() and (self.assets_dir / "sprites").is_dir()
        data["tile_maxzoom"] = self.tiles.maxzoom
        return _json(data)

    async def tile(self, request: web.Request) -> web.StreamResponse:
        try:
            z, x, y = (int(request.match_info[k]) for k in ("z", "x", "y"))
        except ValueError:
            return _error("bad tile address")
        if not (0 <= z <= 22 and 0 <= x < 2**z and 0 <= y < 2**z):
            return _error("bad tile address")
        found = await asyncio.to_thread(self.tiles.get, z, x, y)
        if found is None:
            return web.Response(status=204)
        data, encoding = found
        headers = {"Content-Type": "application/vnd.mapbox-vector-tile", "Cache-Control": "max-age=86400"}
        if encoding:
            headers["Content-Encoding"] = encoding
        return web.Response(body=data, headers=headers)

    async def map_asset(self, request: web.Request) -> web.StreamResponse:
        rel = request.match_info["path"]
        if ".." in rel or not _ASSET_RE.match(rel):
            return _error("bad asset path")
        path = (self.assets_dir / rel).resolve()
        if not path.is_relative_to(self.assets_dir.resolve()) or not path.is_file():
            return web.Response(status=404)
        resp = web.FileResponse(path)
        resp.headers["Cache-Control"] = "max-age=86400"
        return resp

    async def ai_summarize(self, request: web.Request) -> web.StreamResponse:
        if not self.service.config.ai.assist_enabled:
            return _error("assist is turned off", 409)
        body = await self._body(request)
        msgs = self.service.store.messages(str(body.get("kind", "")), str(body.get("peer", "")), limit=60)
        summary = await self.service.assistant.summarize(msgs)
        self.service.audit("assist", "summarize")
        return _json({"text": summary})

    async def ai_draft(self, request: web.Request) -> web.StreamResponse:
        if not self.service.config.ai.assist_enabled:
            return _error("assist is turned off", 409)
        body = await self._body(request)
        kind, peer = str(body.get("kind", "")), str(body.get("peer", ""))
        msgs = self.service.store.messages(kind, peer, limit=20)
        text = await self.service.assistant.draft(
            msgs, str(body.get("intent", "")), self.service.max_text_bytes(kind)
        )
        self.service.audit("assist", "draft")
        return _json({"text": text})

    async def ai_compress(self, request: web.Request) -> web.StreamResponse:
        if not self.service.config.ai.assist_enabled:
            return _error("assist is turned off", 409)
        body = await self._body(request)
        limit = self.service.max_text_bytes(str(body.get("kind", "dm")))
        text = await self.service.assistant.compress(str(body.get("text", "")), limit)
        self.service.audit("assist", "compress")
        return _json({"text": text})

    async def ai_audit(self, request: web.Request) -> web.StreamResponse:
        return _json(self.service.store.audits())

    async def bot_update(self, request: web.Request) -> web.StreamResponse:
        body = await self._body(request)
        changes: dict[str, Any] = {}
        if "enabled" in body:
            changes["enabled"] = bool(body["enabled"])
        for field in ("allow_contacts", "allow_channels"):
            if field in body:
                values = body[field]
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    return _error(f"{field} must be a list of strings")
                changes[field] = tuple(v.strip() for v in values if v.strip())
        bot = self.service.update_bot(**changes)
        return _json(
            {
                "enabled": bot.enabled,
                "allow_contacts": bot.allow_contacts,
                "allow_channels": bot.allow_channels,
            }
        )

    async def bot_kill(self, request: web.Request) -> web.StreamResponse:
        self.service.bot.kill("kill switch pressed")
        self.service.publish("status", self.service.status())
        return _json({"ok": True})

    async def bot_revive(self, request: web.Request) -> web.StreamResponse:
        self.service.bot.revive()
        self.service.publish("status", self.service.status())
        return _json({"ok": True})


def _dumps(obj: Any) -> str:
    return json.dumps(obj, default=str)
