from __future__ import annotations

import gzip
import json
import math
from pathlib import Path

import pytest
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

from mtx.maps import download as dl
from mtx.maps.regions import REGIONS, chunk_for_tile, plan_chunks
from mtx.maps.tiles import Archive, TileSet


def test_plan_covers_every_us_region_at_every_zoom() -> None:
    chunks = plan_chunks(15)
    assert len(chunks) == 25
    for name, bbox in REGIONS.items():
        lon, lat = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        for z in range(16):
            n = 2**z
            x = int((lon + 180) / 360 * n)
            y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
            assert chunk_for_tile(chunks, z, x, y) is not None, (name, z)


def test_low_zoom_world_tile_has_a_chunk() -> None:
    assert chunk_for_tile(plan_chunks(15), 0, 0, 0) is not None


def test_tile_outside_us_has_no_chunk() -> None:
    # z10 tile over central Europe
    assert chunk_for_tile(plan_chunks(15), 10, 540, 350) is None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Extract transferred 880 kB (overfetch 0.05) for an archive size of 863 kB", 863_000),
        ("for an archive size of 1.9 GB", 1_900_000_000),
        ("for an archive size of 512 B", 512),
    ],
)
def test_parse_archive_size(line: str, expected: int) -> None:
    assert dl.parse_archive_size(line) == expected


def test_parse_archive_size_rejects_garbage() -> None:
    with pytest.raises(RuntimeError):
        dl.parse_archive_size("nothing useful")


def test_manifest_resume_and_maxzoom_mismatch(tmp_path: Path) -> None:
    m = dl.load_or_create_manifest(tmp_path, 15, "20260101.pmtiles", log=lambda _: None)
    m.chunks[0].status = "done"
    dl.write_manifest(tmp_path, m)
    again = dl.load_or_create_manifest(tmp_path, 15, None, log=lambda _: None)
    assert again.build == "20260101.pmtiles" and again.chunks[0].status == "done"
    with pytest.raises(RuntimeError, match="maxzoom"):
        dl.load_or_create_manifest(tmp_path, 12, None, log=lambda _: None)


def test_download_stops_before_crossing_disk_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl, "estimate_chunk", lambda *a: 10 * 1024**3)
    monkeypatch.setattr(dl, "free_bytes", lambda _: 55 * 1024**3)
    monkeypatch.setattr(dl, "run_extract", lambda *a: pytest.fail("must not extract"))
    with pytest.raises(dl.DiskFloorError):
        dl.download(tmp_path, build="20260101.pmtiles", log=lambda _: None, binary=Path("/bin/true"))


def test_latest_build_picks_newest() -> None:
    builds = [{"key": "20260101.pmtiles", "size": 1}, {"key": "20260301.pmtiles", "size": 1}]
    assert dl.latest_build(lambda _: json.dumps(builds).encode()) == "20260301.pmtiles"


def write_archive(path: Path, tiles: dict[tuple[int, int, int], bytes]) -> None:
    with path.open("wb") as f:
        w = Writer(f)
        for (z, x, y), data in sorted(tiles.items(), key=lambda kv: zxy_to_tileid(*kv[0])):
            w.write_tile(zxy_to_tileid(z, x, y), gzip.compress(data))
        w.finalize(
            {
                "tile_type": TileType.MVT,
                "tile_compression": Compression.GZIP,
                "min_lon_e7": -1800000000,
                "min_lat_e7": -850000000,
                "max_lon_e7": 1800000000,
                "max_lat_e7": 850000000,
                "center_zoom": 0,
                "center_lon_e7": 0,
                "center_lat_e7": 0,
            },
            {},
        )


def test_archive_and_tileset_route_tiles(tmp_path: Path) -> None:
    write_archive(tmp_path / "base-conus.pmtiles", {(0, 0, 0): b"world", (5, 9, 12): b"us"})
    a = Archive(tmp_path / "base-conus.pmtiles")
    assert gzip.decompress(a.get(5, 9, 12) or b"") == b"us"
    assert a.get(5, 0, 0) is None
    assert a.content_encoding == "gzip"
    a.close()

    manifest = {
        "build": "x",
        "maxzoom": 15,
        "chunks": [
            {
                "name": "base-conus",
                "bbox": list(REGIONS["conus"]),
                "minzoom": 0,
                "maxzoom": 10,
                "status": "done",
            },
            {
                "name": "conus-r0c0",
                "bbox": [-125, 41, -115, 49.4],
                "minzoom": 11,
                "maxzoom": 15,
                "status": "pending",
            },
        ],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    ts = TileSet(tmp_path)
    assert ts.available and ts.maxzoom == 10
    found = ts.get(0, 0, 0)
    assert found is not None and gzip.decompress(found[0]) == b"world"
    assert ts.get(12, 700, 1400) is None  # pending chunk is not served
    ts.close()
