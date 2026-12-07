"""Serve XYZ vector tiles out of the downloaded PMTiles chunks."""

from __future__ import annotations

import json
import mmap
from collections import OrderedDict
from pathlib import Path
from typing import Any

from pmtiles.tile import (
    Compression,
    Entry,
    deserialize_directory,
    deserialize_header,
    find_tile,
    zxy_to_tileid,
)

from mtx.maps.regions import Chunk, chunk_for_tile

_ENCODING = {Compression.GZIP.value: "gzip", Compression.BROTLI.value: "br", Compression.ZSTD.value: "zstd"}


class Archive:
    """A memory-mapped PMTiles v3 archive with cached directories."""

    def __init__(self, path: Path, dir_cache: int = 256) -> None:
        self.path = path
        self._fh = path.open("rb")
        self._map = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
        self.header: dict[str, Any] = dict(deserialize_header(self._map[0:127]))
        self._dirs: OrderedDict[tuple[int, int], list[Entry]] = OrderedDict()
        self._dir_cache = dir_cache

    @property
    def content_encoding(self) -> str | None:
        value = self.header["tile_compression"]
        return _ENCODING.get(value.value if hasattr(value, "value") else int(value))

    def _directory(self, offset: int, length: int) -> list[Entry]:
        key = (offset, length)
        cached = self._dirs.get(key)
        if cached is not None:
            self._dirs.move_to_end(key)
            return cached
        entries = deserialize_directory(self._map[offset : offset + length])
        self._dirs[key] = entries
        if len(self._dirs) > self._dir_cache:
            self._dirs.popitem(last=False)
        return entries

    def get(self, z: int, x: int, y: int) -> bytes | None:
        tile_id = zxy_to_tileid(z, x, y)
        h = self.header
        offset, length = h["root_offset"], h["root_length"]
        for _ in range(4):
            entry = find_tile(self._directory(offset, length), tile_id)
            if entry is None:
                return None
            if entry.run_length == 0:
                offset, length = h["leaf_directory_offset"] + entry.offset, entry.length
                continue
            start = h["tile_data_offset"] + entry.offset
            return bytes(self._map[start : start + entry.length])
        return None

    def close(self) -> None:
        self._map.close()
        self._fh.close()


class TileSet:
    """All finished chunks under a maps directory, routed by tile."""

    def __init__(self, maps_dir: Path) -> None:
        self.maps_dir = maps_dir
        self._archives: dict[str, Archive] = {}
        self._chunks: list[Chunk] = []
        self._manifest_mtime = 0.0
        self.reload()

    def reload(self) -> None:
        manifest = self.maps_dir / "manifest.json"
        if not manifest.exists():
            self._chunks = []
            return
        mtime = manifest.stat().st_mtime
        if mtime == self._manifest_mtime:
            return
        self._manifest_mtime = mtime
        raw = json.loads(manifest.read_text())
        chunks = []
        for c in raw.get("chunks", []):
            path = self.maps_dir / f"{c['name']}.pmtiles"
            if c.get("status") != "done" or not path.exists():
                continue
            chunks.append(Chunk(c["name"], tuple(c["bbox"]), int(c["minzoom"]), int(c["maxzoom"])))  # type: ignore[arg-type]
            if c["name"] not in self._archives:
                self._archives[c["name"]] = Archive(path)
        self._chunks = chunks

    @property
    def available(self) -> bool:
        return bool(self._chunks)

    @property
    def maxzoom(self) -> int:
        return max((c.maxzoom for c in self._chunks), default=0)

    def get(self, z: int, x: int, y: int) -> tuple[bytes, str | None] | None:
        self.reload()
        primary = chunk_for_tile(self._chunks, z, x, y)
        if primary is None:
            return None
        ordered = [primary] + [c for c in self._chunks if c is not primary and c.minzoom <= z <= c.maxzoom]
        for chunk in ordered:
            archive = self._archives.get(chunk.name)
            if archive is None:
                continue
            data = archive.get(z, x, y)
            if data is not None:
                return data, archive.content_encoding
        return None

    def close(self) -> None:
        for archive in self._archives.values():
            archive.close()
        self._archives.clear()
