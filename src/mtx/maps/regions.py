"""The offline US basemap is split into independently downloaded chunks.

Low zooms come from one archive per region; high zooms are split into a grid
so an interrupted download only loses the chunk in flight. Tiles are looked up
by the chunk whose bounding box contains the tile centre, so every chunk is
extracted with a bbox and overlapping edge tiles are harmless (they come from
the same pinned planet build).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

BBox = tuple[float, float, float, float]  # min_lon, min_lat, max_lon, max_lat

# Regions of the United States. Alaska stops at the antimeridian: the
# westernmost Aleutians (east of 180) are left out rather than wrapping.
REGIONS: dict[str, BBox] = {
    "conus": (-125.0, 24.4, -66.9, 49.4),
    "alaska": (-180.0, 51.0, -129.9, 71.5),
    "hawaii": (-160.6, 18.8, -154.6, 22.4),
    "puerto-rico-usvi": (-67.4, 17.6, -64.5, 18.6),
}

BASE_MAX_ZOOM = 10
DEFAULT_MAX_ZOOM = 15
CONUS_COLUMNS = 6
CONUS_ROWS = 3


@dataclass(frozen=True)
class Chunk:
    name: str
    bbox: BBox
    minzoom: int
    maxzoom: int

    def contains(self, lon: float, lat: float) -> bool:
        min_lon, min_lat, max_lon, max_lat = self.bbox
        return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat

    def bbox_arg(self) -> str:
        return ",".join(f"{v:.4f}" for v in self.bbox)


def plan_chunks(maxzoom: int = DEFAULT_MAX_ZOOM) -> list[Chunk]:
    if not BASE_MAX_ZOOM < maxzoom <= 15:
        raise ValueError(f"maxzoom must be between {BASE_MAX_ZOOM + 1} and 15")
    chunks = [Chunk(f"base-{name}", bbox, 0, BASE_MAX_ZOOM) for name, bbox in REGIONS.items()]
    min_lon, min_lat, max_lon, max_lat = REGIONS["conus"]
    dlon = (max_lon - min_lon) / CONUS_COLUMNS
    dlat = (max_lat - min_lat) / CONUS_ROWS
    for row in range(CONUS_ROWS):
        for col in range(CONUS_COLUMNS):
            bbox = (
                round(min_lon + col * dlon, 4),
                round(min_lat + row * dlat, 4),
                round(min_lon + (col + 1) * dlon, 4),
                round(min_lat + (row + 1) * dlat, 4),
            )
            chunks.append(Chunk(f"conus-r{row}c{col}", bbox, BASE_MAX_ZOOM + 1, maxzoom))
    for name in ("alaska", "hawaii", "puerto-rico-usvi"):
        chunks.append(Chunk(f"detail-{name}", REGIONS[name], BASE_MAX_ZOOM + 1, maxzoom))
    return chunks


def tile_bounds(z: int, x: int, y: int) -> BBox:
    n = 2**z

    def lat(yy: float) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yy / n))))

    return (x / n * 360.0 - 180.0, lat(y + 1), (x + 1) / n * 360.0 - 180.0, lat(y))


def _intersects(a: BBox, b: BBox) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def chunk_for_tile(chunks: list[Chunk], z: int, x: int, y: int) -> Chunk | None:
    """Pick the chunk that holds tile z/x/y.

    An extract keeps every tile that intersects its bbox, so any intersecting
    chunk has the tile. The one containing the tile centre wins ties so lookups
    are stable.
    """
    bounds = tile_bounds(z, x, y)
    centre = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
    fallback: Chunk | None = None
    for chunk in chunks:
        if not chunk.minzoom <= z <= chunk.maxzoom or not _intersects(chunk.bbox, bounds):
            continue
        if chunk.contains(*centre):
            return chunk
        if fallback is None:
            fallback = chunk
    return fallback
