"""
Municipality areas from the boundary lines in the map tiles.

The tiles contain boundaries only as lines without names. Starting from a point
inside, the area up to the surrounding lines is filled on a small raster.
"""

import gzip
import math
import os
from bisect import bisect_right
from functools import lru_cache

from indexer import (decode_mvt_layer, decode_varint, deserialize_entries,
                     read_header, scan_pmtiles_dir, zxy_to_tile_id)

ZOOM = 10                   # lowest zoom level with municipality boundaries
CELLS = 512                 # raster cells per tile, about 50 m in Germany
MAX_ADMIN_LEVEL = 8         # OpenStreetMap level of municipalities
WINDOWS_KM = (12, 35)       # half width of the raster; the second for big cities
MIN_AREA_KM2 = 0.5
KM_PER_DEG = 111.32

EMPTY, WALL, UNKNOWN, INSIDE = range(4)


# ── Reading single tiles ───────────────────────────────────────────────────

@lru_cache(maxsize=8)
def _root(path, mtime):
    with open(path, "rb") as f:
        header = read_header(f)
        f.seek(header["root_dir_offset"])
        return header, deserialize_entries(gzip.decompress(f.read(header["root_dir_length"])))


@lru_cache(maxsize=32)
def _leaf(path, mtime, offset, length):
    with open(path, "rb") as f:
        f.seek(offset)
        return deserialize_entries(gzip.decompress(f.read(length)))


def _read_tile(path, mtime, z, x, y):
    """Decompressed tile or None if the file does not contain it."""
    header, entries = _root(path, mtime)
    tile_id = zxy_to_tile_id(z, x, y)
    for _ in range(4):
        i = bisect_right(entries, tile_id, key=lambda e: e["tile_id"]) - 1
        if i < 0:
            return None
        entry = entries[i]
        if entry["run_length"]:
            if tile_id >= entry["tile_id"] + entry["run_length"]:
                return None
            with open(path, "rb") as f:
                f.seek(header["tile_data_offset"] + entry["offset"])
                raw = f.read(entry["length"])
            return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
        entries = _leaf(path, mtime, header["leaf_dirs_offset"] + entry["offset"], entry["length"])
    return None


def _boundary_layer(tile):
    """Decode only the boundaries layer; the others are much larger."""
    pos = 0
    while pos < len(tile):
        tag, pos = decode_varint(tile, pos)
        length, pos = decode_varint(tile, pos)      # tiles consist of layers only
        if tag == 0x1A and b"boundaries" in tile[pos:pos + length]:
            layer = decode_mvt_layer(tile[pos:pos + length])
            if layer["name"] == "boundaries":
                return layer
        pos += length
    return None


@lru_cache(maxsize=64)
def _tile_lines(files, x, y):
    """Municipality boundaries as point lists in raster cells; None = no tile."""
    for path, mtime in files:
        tile = _read_tile(path, mtime, ZOOM, x, y)
        if tile is None:
            continue
        layer = _boundary_layer(tile)
        lines = []
        for feature in layer["features"] if layer else ():
            tags = feature["tags"]
            props = {layer["keys"][k]: layer["values"][v] for k, v in zip(tags[::2], tags[1::2])}
            level = props.get("kind_detail")
            if isinstance(level, (int, float)) and level <= MAX_ADMIN_LEVEL:
                lines += _decode_lines(feature["geometry"], CELLS / layer["extent"])
        return lines
    return None


def _decode_lines(geometry, scale):
    lines, x, y, i = [], 0, 0, 0
    while i < len(geometry):
        command, count = geometry[i] & 7, geometry[i] >> 3
        i += 1
        if command not in (1, 2):
            continue
        for _ in range(count):
            x += (geometry[i] >> 1) ^ -(geometry[i] & 1)
            y += (geometry[i + 1] >> 1) ^ -(geometry[i + 1] & 1)
            i += 2
            if command == 1:
                lines.append([])
            lines[-1].append((x * scale, y * scale))
    return lines


# ── Area ───────────────────────────────────────────────────────────────────

def _to_cells(lat, lng):
    n = (1 << ZOOM) * CELLS
    y = math.asinh(math.tan(math.radians(lat))) / math.pi
    return (lng + 180) / 360 * n, (1 - y) / 2 * n


class Area:
    def __init__(self, left, top, width, grid, km2, reach_km):
        self._left, self._top, self._width, self._grid = left, top, width, grid
        self.km2 = km2
        self.reach_km = reach_km    # from the start point to the farthest cell

    def contains(self, lat, lng):
        x, y = _to_cells(lat, lng)
        col, row = int(x) - self._left, int(y) - self._top
        height = len(self._grid) // self._width
        if not (0 < col < self._width - 1 and 0 < row < height - 1):
            return False
        i = row * self._width + col
        if self._grid[i] == WALL:   # a street on the boundary belongs to both sides
            return any(self._grid[i + d] == INSIDE for d in (1, -1, self._width, -self._width))
        return self._grid[i] == INSIDE


def find_area(pmtiles_dir, lat, lng):
    """Area of the municipality around a point, or None if it is not enclosed."""
    files = tuple((os.path.join(pmtiles_dir, name), info["file_mtime"])
                  for name, info in scan_pmtiles_dir(pmtiles_dir).items())
    return _find_area(files, round(lat, 4), round(lng, 4)) if files else None


@lru_cache(maxsize=32)
def _find_area(files, lat, lng):
    for half_km in WINDOWS_KM:
        area = _fill(files, lat, lng, half_km)
        if area:
            return area
    return None


def _fill(files, lat, lng, half_km):
    x0, y0 = _to_cells(lat, lng)
    cell_km = KM_PER_DEG * 360 * math.cos(math.radians(lat)) / ((1 << ZOOM) * CELLS)
    half = int(half_km / cell_km)
    left, top, width = int(x0) - half, int(y0) - half, 2 * half + 1

    # The outer frame stays UNKNOWN: reaching it means there is no closed line.
    grid = bytearray([UNKNOWN]) * (width * width)
    for ty in range(top // CELLS, (top + width - 1) // CELLS + 1):
        for tx in range(left // CELLS, (left + width - 1) // CELLS + 1):
            lines = _tile_lines(files, tx, ty)
            if lines is None:
                continue
            ox, oy = tx * CELLS - left, ty * CELLS - top
            c1, c2 = max(ox, 1), min(ox + CELLS, width - 1)
            for row in range(max(oy, 1), min(oy + CELLS, width - 1)):
                start = row * width
                grid[start + c1:start + c2] = bytes(max(c2 - c1, 0))
    for ty in range(top // CELLS, (top + width - 1) // CELLS + 1):
        for tx in range(left // CELLS, (left + width - 1) // CELLS + 1):
            for line in _tile_lines(files, tx, ty) or ():
                _draw(grid, width, line, tx * CELLS - left, ty * CELLS - top)

    start = half * width + half
    if grid[start] == WALL:
        start = next((start + d for d in (1, -1, width, -width) if grid[start + d] == EMPTY), start)
    if grid[start] != EMPTY:
        return None
    grid[start] = INSIDE
    todo, count, reach = [start], 0, 0
    while todo:
        i = todo.pop()
        count += 1
        for j in (i + 1, i - 1, i + width, i - width):
            state = grid[j]
            if state == EMPTY:
                grid[j] = INSIDE
                todo.append(j)
            elif state == UNKNOWN:
                return None
            elif state == WALL:
                row, col = divmod(j, width)
                reach = max(reach, (row - half) ** 2 + (col - half) ** 2)
    km2 = count * cell_km ** 2
    if km2 < MIN_AREA_KM2:
        return None
    return Area(left, top, width, grid, km2, math.sqrt(reach) * cell_km)


def _draw(grid, width, line, ox, oy):
    for (x1, y1), (x2, y2) in zip(line, line[1:]):
        steps = int(max(abs(x2 - x1), abs(y2 - y1)) * 2) + 1
        for s in range(steps + 1):
            col = math.floor(x1 + (x2 - x1) * s / steps) + ox
            row = math.floor(y1 + (y2 - y1) * s / steps) + oy
            if 0 < col < width - 1 and 0 < row < width - 1:
                i = row * width + col
                if grid[i] == EMPTY:
                    grid[i] = WALL
