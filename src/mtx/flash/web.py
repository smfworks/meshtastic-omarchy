"""HTTP routes for the Flash page. Mounted by the app's WebApp behind its loopback, token,
Host and Origin checks; nothing here is reachable without them."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import BodyPartReader, web

from .fetch import FetchError
from .manager import MAX_UPLOAD_BYTES, Flasher, FlashError
from .plan import BAUDS, MODES
from .portlock import FlashBusy
from .support import SUPPORT

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
UPLOAD_FIELDS = frozenset({"board", "version", "variant"})


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, default=str))


def _errors(handler: Handler) -> Handler:
    async def wrapped(request: web.Request) -> web.StreamResponse:
        try:
            return await handler(request)
        except (FlashError, FlashBusy) as exc:
            return _json({"error": str(exc)}, 409)
        except FetchError as exc:
            return _json({"error": f"download failed: {exc}"}, 502)

    return wrapped


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise ValueError("request body must be JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("request body must be a JSON object")
    return data


def _str(body: dict[str, Any], key: str, required: bool = True) -> str:
    value = body.get(key, "")
    if not isinstance(value, str) or (required and not value):
        raise ValueError(f"{key} is required")
    return value


def _strs(body: dict[str, Any], key: str) -> list[str]:
    value = body.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value) or len(value) > 64:
        raise ValueError(f"{key} must be a list of strings")
    return value


class FlashRoutes:
    def __init__(self, flasher: Flasher) -> None:
        self.flasher = flasher

    def register(self, router: web.UrlDispatcher) -> None:
        f = _errors
        router.add_get("/api/flash", f(self.overview))
        router.add_get("/api/flash/devices", f(self.devices))
        router.add_post("/api/flash/detect", f(self.detect))
        router.add_post("/api/flash/mount", f(self.mount))
        router.add_get("/api/flash/builds", f(self.builds))
        router.add_post("/api/flash/import", f(self.upload))
        router.add_post("/api/flash/rescan", f(self.rescan))
        router.add_delete("/api/flash/builds/{build}", f(self.delete))
        router.add_get("/api/flash/online", f(self.online))
        router.add_post("/api/flash/online/refresh", f(self.online_refresh))
        router.add_get("/api/flash/online/boards", f(self.online_boards))
        router.add_post("/api/flash/download", f(self.download))
        router.add_post("/api/flash/recommended", f(self.recommended))
        router.add_post("/api/flash/plan", f(self.plan))
        router.add_post("/api/flash/run", f(self.run))
        router.add_get("/api/flash/jobs", f(self.jobs))
        router.add_get("/api/flash/jobs/{job}", f(self.job))
        router.add_get("/api/flash/logs", f(self.logs))
        router.add_get("/api/flash/logs/{name}", f(self.log))

    def _library(self) -> dict[str, Any]:
        lib = self.flasher.library
        return {
            "path": str(lib.root),
            "import_dir": str(lib.import_dir),
            "usage_bytes": lib.usage_bytes(),
            "max_upload_bytes": MAX_UPLOAD_BYTES,
        }

    async def overview(self, request: web.Request) -> web.StreamResponse:
        return _json(
            {
                "library": self._library(),
                "devices": self.flasher.devices(),
                "builds": self.flasher.builds(),
                "jobs": self.flasher.jobs(),
                "online": self.flasher.online_cached(),
                "support": SUPPORT,
                "modes": list(MODES),
                "bauds": list(BAUDS),
                "baud": self.flasher.baud,
                "erase_note": self.flasher.catalog.erase_note,
                "update_note": self.flasher.catalog.update_note,
            }
        )

    async def devices(self, request: web.Request) -> web.StreamResponse:
        return _json(self.flasher.devices())

    async def detect(self, request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _json(await self.flasher.detect(_str(body, "device")))

    async def mount(self, request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _json({"mount": await self.flasher.mount(_str(body, "dev"))})

    async def builds(self, request: web.Request) -> web.StreamResponse:
        return _json({"library": self._library(), "builds": self.flasher.builds()})

    async def upload(self, request: web.Request) -> web.StreamResponse:
        """multipart/form-data: one or more ``file`` parts plus optional board/version/variant."""
        if not request.content_type.startswith("multipart/"):
            raise ValueError("upload firmware files as multipart/form-data")
        reader = await request.multipart()
        files: list[tuple[str, bytes]] = []
        meta: dict[str, str] = {}
        total = 0
        while (part := await reader.next()) is not None:
            if not isinstance(part, BodyPartReader):
                raise ValueError("nested multipart is not supported")
            name = part.name or ""
            chunks = []
            while chunk := await part.read_chunk(1 << 16):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise ValueError(f"upload is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
                chunks.append(chunk)
            data = b"".join(chunks)
            if name == "file":
                files.append((part.filename or "", data))
            elif name in UPLOAD_FIELDS:
                value = data.decode("utf-8", errors="strict").strip()
                if value:
                    meta[name] = value
            else:
                raise ValueError(f"unexpected form field {name!r}")
        added = self.flasher.import_files(files, meta)
        return _json({"added": [b.to_dict() for b in added]})

    async def rescan(self, request: web.Request) -> web.StreamResponse:
        added, skipped = self.flasher.rescan_import_dir()
        return _json({"added": [b.to_dict() for b in added], "skipped": skipped})

    async def delete(self, request: web.Request) -> web.StreamResponse:
        self.flasher.delete(request.match_info["build"])
        return _json({"ok": True})

    async def online(self, request: web.Request) -> web.StreamResponse:
        return _json(self.flasher.online_cached())

    async def online_refresh(self, request: web.Request) -> web.StreamResponse:
        return _json(await self.flasher.online_refresh())

    async def online_boards(self, request: web.Request) -> web.StreamResponse:
        tag = request.query.get("tag", "")
        if not tag:
            raise ValueError("tag is required")
        return _json({"tag": tag, "boards": await self.flasher.catalog.boards(tag)})

    async def download(self, request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        variants = _strs(body, "variants") if "variants" in body else None
        job = self.flasher.start_download(_str(body, "tag"), _strs(body, "boards"), variants)
        return _json(job.summary())

    async def recommended(self, request: web.Request) -> web.StreamResponse:
        return _json(self.flasher.start_recommended().summary())

    async def plan(self, request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        baud = body.get("baud")
        if baud is not None and (isinstance(baud, bool) or not isinstance(baud, int)):
            raise ValueError("baud must be a number")
        plan = self.flasher.plan(
            build_id=_str(body, "build"),
            device=_str(body, "device"),
            mode=_str(body, "mode"),
            backup=bool(body.get("backup", False)),
            enter_bootloader=bool(body.get("enter_bootloader", False)),
            baud=baud,
        )
        return _json(plan.to_dict())

    async def run(self, request: web.Request) -> web.StreamResponse:
        body = await _body(request)
        return _json(self.flasher.start_flash(_str(body, "plan"), _str(body, "confirm")).summary())

    async def jobs(self, request: web.Request) -> web.StreamResponse:
        return _json(self.flasher.jobs())

    async def job(self, request: web.Request) -> web.StreamResponse:
        return _json(self.flasher.job(request.match_info["job"]))

    async def logs(self, request: web.Request) -> web.StreamResponse:
        return _json(self.flasher.logs())

    async def log(self, request: web.Request) -> web.StreamResponse:
        return web.Response(text=self.flasher.log_text(request.match_info["name"]), content_type="text/plain")
