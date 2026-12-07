"""HTTPS downloads from an allowlist of official hosts, with sha256 verification.

Only used by the online release browser. Every URL, including each redirect hop, must be
https on port 443 to one of ``ALLOWED_HOSTS``; anything else is refused before connecting.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit

import aiohttp

ALLOWED_HOSTS = frozenset(
    {
        "api.github.com",  # release lists
        "github.com",  # release asset URLs (redirect to the CDN below)
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
MAX_REDIRECTS = 5
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 800 * 1024 * 1024
USER_AGENT = "smfworks-omarchy-flasher"

Progress = Callable[[int, int | None], None]


class FetchError(RuntimeError):
    pass


def check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise FetchError(f"refusing {url!r}: only https downloads are allowed")
    if parts.username or parts.password:
        raise FetchError(f"refusing {url!r}: credentials in URLs are not allowed")
    if parts.port not in (None, 443):
        raise FetchError(f"refusing {url!r}: only port 443 is allowed")
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise FetchError(f"refusing {url!r}: {host or 'no host'} is not an official release host")
    return url


class Response(Protocol):
    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> Any: ...

    def iter_chunks(self) -> AsyncIterator[bytes]: ...


class Transport(Protocol):
    def open(self, url: str, accept: str) -> Any:
        """Async context manager yielding a :class:`Response`; must not follow redirects."""


@dataclass
class _AioResponse:
    raw: aiohttp.ClientResponse

    @property
    def status(self) -> int:
        return self.raw.status

    @property
    def headers(self) -> Any:
        return self.raw.headers

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self.raw.content.iter_chunked(1 << 16):
            yield chunk


class AiohttpTransport:
    def __init__(self, timeout_s: float = 60.0) -> None:
        self.timeout = aiohttp.ClientTimeout(total=None, sock_connect=timeout_s, sock_read=timeout_s)

    @asynccontextmanager
    async def open(self, url: str, accept: str) -> AsyncIterator[_AioResponse]:
        headers = {"User-Agent": USER_AGENT, "Accept": accept}
        async with (
            aiohttp.ClientSession(timeout=self.timeout, trust_env=False) as session,
            session.get(url, headers=headers, allow_redirects=False) as resp,
        ):
            yield _AioResponse(resp)


class Fetcher:
    def __init__(self, transport: Transport | None = None) -> None:
        self.transport = transport or AiohttpTransport()

    @asynccontextmanager
    async def _follow(self, url: str, accept: str) -> AsyncIterator[Response]:
        current = check_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            async with self.transport.open(current, accept) as opened:
                resp: Response = opened
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location", "")
                    if not location:
                        raise FetchError(f"redirect without a Location from {urlsplit(current).hostname}")
                    current = check_url(urljoin(current, location))
                    continue
                if resp.status != 200:
                    raise FetchError(f"{urlsplit(current).hostname} answered HTTP {resp.status}")
                yield resp
                return
        raise FetchError("too many redirects")

    async def get_json(self, url: str) -> Any:
        body = bytearray()
        async with self._follow(url, "application/vnd.github+json, application/json") as resp:
            async for chunk in resp.iter_chunks():
                body += chunk
                if len(body) > MAX_JSON_BYTES:
                    raise FetchError("response too large")
        try:
            return json.loads(body)
        except ValueError as exc:
            raise FetchError("the server did not return JSON") from exc

    async def download(
        self,
        url: str,
        dest: Path,
        *,
        expected_sha256: str | None,
        expected_size: int | None = None,
        progress: Progress | None = None,
        cancelled: Callable[[], Awaitable[bool]] | None = None,
    ) -> str:
        """Stream ``url`` to ``dest`` (which must not exist). Returns the sha256.

        A published checksum that does not match deletes ``dest`` and raises.
        """
        h = hashlib.sha256()
        done = 0
        out_file = dest.open("xb")  # never overwrite: fails if dest exists, and then nothing is removed
        try:
            with out_file as out:
                async with self._follow(url, "application/octet-stream") as resp:
                    length = resp.headers.get("Content-Length")
                    total = int(length) if length and length.isdigit() else expected_size
                    if total and total > MAX_DOWNLOAD_BYTES:
                        raise FetchError("file too large")
                    async for chunk in resp.iter_chunks():
                        done += len(chunk)
                        if done > MAX_DOWNLOAD_BYTES:
                            raise FetchError("file too large")
                        h.update(chunk)
                        out.write(chunk)
                        if progress:
                            progress(done, total)
                        if cancelled and await cancelled():
                            raise FetchError("download cancelled")
            digest = h.hexdigest()
            if expected_size is not None and done != expected_size:
                raise FetchError(f"{dest.name}: got {done} bytes, the release lists {expected_size}")
            if expected_sha256 and digest != expected_sha256.lower():
                raise FetchError(
                    f"{dest.name}: sha256 mismatch (got {digest}, release says {expected_sha256})"
                )
            return digest
        except BaseException:
            dest.unlink(missing_ok=True)  # noqa: ASYNC240 - removes only the file this call created
            raise
