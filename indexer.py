"""
Extracts named features from PMTiles vector tiles into a SQLite FTS5 database.
Supports per-file indexing, progress tracking, and incremental updates.

Modified in this fork, see "Changes in this fork" in README.md.
"""

import gzip
import math
import os
import sqlite3
import struct
import time


# ── PMTiles v3 reader ──────────────────────────────────────────────────────

def read_header(f):
    raw = f.read(127)
    if raw[:7] != b"PMTiles":
        raise ValueError("Not a PMTiles file")
    fields = struct.unpack_from("<BQQQQQQQ", raw, 7)
    return {
        "version": fields[0],
        "root_dir_offset": fields[1],
        "root_dir_length": fields[2],
        "metadata_offset": fields[3],
        "metadata_length": fields[4],
        "leaf_dirs_offset": fields[5],
        "leaf_dirs_length": fields[6],
        "tile_data_offset": fields[7],
    }


def read_bounds(f):
    """(west, south, east, north) in degrees from the header."""
    raw = f.read(127)
    if raw[:7] != b"PMTiles":
        raise ValueError("Not a PMTiles file")
    return tuple(v / 1e7 for v in struct.unpack_from("<iiii", raw, 102))


def decode_varint(data, pos):
    result = 0
    shift = 0
    while True:
        b = data[pos]
        result |= (b & 0x7F) << shift
        pos += 1
        if (b & 0x80) == 0:
            break
        shift += 7
    return result, pos


def deserialize_entries(data):
    entries = []
    pos = 0
    num_entries, pos = decode_varint(data, pos)

    last_id = 0
    for i in range(num_entries):
        v, pos = decode_varint(data, pos)
        last_id += v
        entries.append({"tile_id": last_id})

    for i in range(num_entries):
        v, pos = decode_varint(data, pos)
        entries[i]["run_length"] = v

    for i in range(num_entries):
        v, pos = decode_varint(data, pos)
        entries[i]["length"] = v

    last_offset = 0
    for i in range(num_entries):
        v, pos = decode_varint(data, pos)
        if v == 0 and i > 0:
            entries[i]["offset"] = last_offset + entries[i - 1]["length"]
        else:
            entries[i]["offset"] = v - 1
        last_offset = entries[i]["offset"]

    return entries


def tile_id_to_zxy(tile_id):
    """Convert PMTiles v3 Hilbert-curve tile ID to z/x/y."""
    if tile_id == 0:
        return 0, 0, 0
    acc = 0
    z = 0
    while True:
        num_tiles = (1 << z) * (1 << z)
        if acc + num_tiles > tile_id:
            break
        acc += num_tiles
        z += 1
    pos = tile_id - acc
    n = 1 << z
    x, y = 0, 0
    s = 1
    while s < n:
        rx = 1 if (pos & 2) != 0 else 0
        ry = 1 if ((pos & 1) != 0) ^ (rx != 0) else 0
        if ry == 0:
            if rx == 1:
                x = s - 1 - x
                y = s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        pos >>= 2
        s <<= 1
    return z, x, y


def zxy_to_tile_id(z, x, y):
    """Inverse of tile_id_to_zxy."""
    tile_id = ((1 << 2 * z) - 1) // 3
    n = 1 << z
    s = n >> 1
    while s:
        rx = 1 if x & s else 0
        ry = 1 if y & s else 0
        tile_id += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx:
                x, y = n - 1 - x, n - 1 - y
            x, y = y, x
        s >>= 1
    return tile_id


def tile_center_latlng(z, x, y):
    n = 1 << z
    lon = (x + 0.5) / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * (y + 0.5) / n)))
    lat = math.degrees(lat_rad)
    return lat, lon


def get_all_tile_entries(f, header):
    """Recursively read root + leaf directories to get all tile entries."""
    f.seek(header["root_dir_offset"])
    root_data = gzip.decompress(f.read(header["root_dir_length"]))
    root_entries = deserialize_entries(root_data)

    all_tile_entries = []
    leaf_queue = []

    for entry in root_entries:
        if entry["run_length"] == 0:
            leaf_queue.append(entry)
        else:
            all_tile_entries.append(entry)

    for leaf_entry in leaf_queue:
        offset = header["leaf_dirs_offset"] + leaf_entry["offset"]
        f.seek(offset)
        leaf_data = gzip.decompress(f.read(leaf_entry["length"]))
        leaf_entries = deserialize_entries(leaf_data)
        for entry in leaf_entries:
            if entry["run_length"] > 0:
                all_tile_entries.append(entry)

    return all_tile_entries


# ── MVT protobuf decoder ──────────────────────────────────────────────────

def decode_mvt(data):
    layers = []
    pos = 0
    while pos < len(data):
        tag_wire, pos = decode_varint(data, pos)
        field = tag_wire >> 3
        wire_type = tag_wire & 0x7
        if wire_type == 2:
            length, pos = decode_varint(data, pos)
            if field == 3:
                layers.append(decode_mvt_layer(data[pos:pos + length]))
            pos += length
        elif wire_type == 0:
            _, pos = decode_varint(data, pos)
        elif wire_type == 5:
            pos += 4
        elif wire_type == 1:
            pos += 8
        else:
            break
    return layers


def decode_mvt_layer(data):
    layer = {"name": "", "keys": [], "values": [], "features": [], "extent": 4096}
    pos = 0
    while pos < len(data):
        tag_wire, pos = decode_varint(data, pos)
        field = tag_wire >> 3
        wire_type = tag_wire & 0x7
        if wire_type == 2:
            length, pos = decode_varint(data, pos)
            chunk = data[pos:pos + length]
            if field == 15:
                pass
            elif field == 1:
                layer["name"] = chunk.decode("utf-8", errors="replace")
            elif field == 3:
                layer["keys"].append(chunk.decode("utf-8", errors="replace"))
            elif field == 4:
                layer["values"].append(decode_mvt_value(chunk))
            elif field == 2:
                layer["features"].append(decode_mvt_feature(chunk))
            pos += length
        elif wire_type == 0:
            v, pos = decode_varint(data, pos)
            if field == 5:
                layer["extent"] = v
        elif wire_type == 5:
            pos += 4
        elif wire_type == 1:
            pos += 8
        else:
            break
    return layer


def decode_mvt_value(data):
    pos = 0
    while pos < len(data):
        tag_wire, pos = decode_varint(data, pos)
        field = tag_wire >> 3
        wire_type = tag_wire & 0x7
        if field == 1 and wire_type == 2:
            length, pos = decode_varint(data, pos)
            return data[pos:pos + length].decode("utf-8", errors="replace")
        elif field == 2 and wire_type == 5:
            return struct.unpack_from("<f", data, pos)[0]
        elif field == 3 and wire_type == 1:
            return struct.unpack_from("<d", data, pos)[0]
        elif field == 4 and wire_type == 0:
            v, pos = decode_varint(data, pos)
            return v
        elif field == 5 and wire_type == 0:
            v, pos = decode_varint(data, pos)
            return v
        elif field == 6 and wire_type == 0:
            v, pos = decode_varint(data, pos)
            return (v >> 1) ^ -(v & 1)
        elif field == 7 and wire_type == 0:
            v, pos = decode_varint(data, pos)
            return bool(v)
        elif wire_type == 2:
            length, pos = decode_varint(data, pos)
            pos += length
        elif wire_type == 0:
            _, pos = decode_varint(data, pos)
        elif wire_type == 5:
            pos += 4
        elif wire_type == 1:
            pos += 8
        else:
            break
    return None


def decode_mvt_feature(data):
    feature = {"tags": [], "type": 0, "geometry": []}
    pos = 0
    while pos < len(data):
        tag_wire, pos = decode_varint(data, pos)
        field = tag_wire >> 3
        wire_type = tag_wire & 0x7
        if field == 2 and wire_type == 2:
            length, pos = decode_varint(data, pos)
            end = pos + length
            while pos < end:
                v, pos = decode_varint(data, pos)
                feature["tags"].append(v)
        elif field == 3 and wire_type == 0:
            feature["type"], pos = decode_varint(data, pos)
        elif field == 4 and wire_type == 2:
            length, pos = decode_varint(data, pos)
            end = pos + length
            while pos < end:
                v, pos = decode_varint(data, pos)
                feature["geometry"].append(v)
        elif field == 1 and wire_type == 0:
            _, pos = decode_varint(data, pos)
        elif wire_type == 2:
            length, pos = decode_varint(data, pos)
            pos += length
        elif wire_type == 0:
            _, pos = decode_varint(data, pos)
        elif wire_type == 5:
            pos += 4
        elif wire_type == 1:
            pos += 8
        else:
            break
    return feature


def decode_geometry_centroid(geom_commands, extent, z, x, y):
    cx, cy = 0, 0
    count = 0
    cur_x, cur_y = 0, 0
    i = 0
    while i < len(geom_commands):
        cmd = geom_commands[i]
        cmd_id = cmd & 0x7
        cmd_count = cmd >> 3
        i += 1
        if cmd_id == 1 or cmd_id == 2:
            for _ in range(cmd_count):
                if i + 1 >= len(geom_commands):
                    break
                dx = (geom_commands[i] >> 1) ^ -(geom_commands[i] & 1)
                dy = (geom_commands[i + 1] >> 1) ^ -(geom_commands[i + 1] & 1)
                cur_x += dx
                cur_y += dy
                i += 2
                if cmd_id == 1:
                    cx += cur_x
                    cy += cur_y
                    count += 1
        elif cmd_id == 7:
            pass

    if count == 0:
        return tile_center_latlng(z, x, y)

    avg_x = cx / count / extent
    avg_y = cy / count / extent
    n = 1 << z
    lon = (x + avg_x) / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * (y + avg_y) / n)))
    lat = math.degrees(lat_rad)
    return lat, lon


# ── Database schema ────────────────────────────────────────────────────────

SEARCHABLE_LAYERS = {"places", "roads", "pois", "water", "earth"}
MIN_ZOOM = 10
MAX_ZOOM = 14


def init_db(db_path):
    """Create tables if they don't exist."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS features (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            layer TEXT NOT NULL,
            kind TEXT,
            lat REAL NOT NULL,
            lng REAL NOT NULL,
            source_file TEXT NOT NULL,
            population INTEGER,
            min_zoom INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS indexed_files (
            filename TEXT PRIMARY KEY,
            file_size INTEGER,
            file_mtime REAL,
            indexed_at REAL,
            feature_count INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    return conn


def rebuild_fts(conn):
    """Drop and rebuild the FTS index from the features table."""
    conn.execute("DROP TABLE IF EXISTS features_fts")
    conn.execute("""
        CREATE VIRTUAL TABLE features_fts USING fts5(
            name,
            layer,
            kind,
            content='features',
            content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        )
    """)
    conn.execute("""
        INSERT INTO features_fts(rowid, name, layer, kind)
        SELECT id, name, layer, kind FROM features
    """)
    conn.commit()


def fts_is_complete(conn):
    """False if the full-text index is missing or lacks the newest features."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'features_fts'").fetchone():
        return conn.execute("SELECT 1 FROM features LIMIT 1").fetchone() is None
    newest = conn.execute("SELECT MAX(id) FROM features").fetchone()[0] or 0
    indexed = conn.execute("SELECT MAX(id) FROM features_fts_docsize").fetchone()[0] or 0
    return indexed >= newest


# ── Search indexes ─────────────────────────────────────────────────────────
# Derived from `features`, so they can be added to an existing database without
# reading the PMTiles files again.

def has_search_indexes(conn):
    """True if the place and ranking indexes exist and cover all features."""
    found = conn.execute("""
        SELECT COUNT(*) FROM sqlite_master
        WHERE name IN ('idx_features_geo', 'idx_places_geo', 'feature_rank')
    """).fetchone()[0]
    if found < 3:
        return False
    newest = conn.execute("SELECT MAX(id) FROM features").fetchone()[0] or 0
    ranked = conn.execute("SELECT MAX(id) FROM feature_rank").fetchone()[0] or 0
    return ranked >= newest


def drop_search_indexes(conn):
    """Drop them before bulk changes; rebuilding is faster than updating."""
    conn.execute("DROP INDEX IF EXISTS idx_features_geo")
    conn.execute("DROP INDEX IF EXISTS idx_places_geo")
    conn.execute("DROP TABLE IF EXISTS feature_rank")
    conn.commit()


def build_search_indexes(conn, progress_callback=None):
    """Create whatever is missing. Safe to interrupt and run again."""
    if has_search_indexes(conn):
        return
    conn.execute("PRAGMA cache_size=-65536")

    if progress_callback:
        progress_callback(96, "Building place index...")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_features_geo ON features(layer, lat, lng)")
    # Towns and villages only: field names, farms and hamlets are also tagged
    # "locality", but do not appear before zoom 13.
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_places_geo ON features(lat, lng, population, name)
        WHERE layer = 'places' AND kind = 'locality' AND min_zoom < 13
    """)
    conn.commit()

    if progress_callback:
        progress_callback(98, "Building ranking...")
    # sort_key = layer, then population descending, then min_zoom ascending
    # (features without min_zoom first, as SQLite sorts NULL).
    conn.execute("BEGIN")
    conn.execute("DROP TABLE IF EXISTS feature_rank")
    conn.execute("CREATE TABLE feature_rank (id INTEGER PRIMARY KEY, sort_key INTEGER NOT NULL)")
    conn.execute("""
        INSERT INTO feature_rank (id, sort_key)
        SELECT id,
            CASE layer WHEN 'places' THEN 0 WHEN 'roads' THEN 1
                WHEN 'pois' THEN 2 WHEN 'water' THEN 3 ELSE 4 END * 1000000000000
            + (9999999999 - MIN(MAX(COALESCE(population, 0), 0), 9999999999)) * 100
            + MIN(MAX(COALESCE(min_zoom + 1, 0), 0), 99)
        FROM features ORDER BY id
    """)
    conn.commit()


def get_indexed_files(conn):
    """Return dict of filename -> {file_size, file_mtime, indexed_at, feature_count}."""
    rows = conn.execute("SELECT filename, file_size, file_mtime, indexed_at, feature_count FROM indexed_files").fetchall()
    return {
        row[0]: {"file_size": row[1], "file_mtime": row[2], "indexed_at": row[3], "feature_count": row[4]}
        for row in rows
    }


def scan_pmtiles_dir(pmtiles_dir):
    """Return dict of filename -> {file_size, file_mtime} for all .pmtiles files."""
    result = {}
    if not os.path.isdir(pmtiles_dir):
        return result
    for fname in sorted(os.listdir(pmtiles_dir)):
        if fname.endswith(".pmtiles"):
            fpath = os.path.join(pmtiles_dir, fname)
            st = os.stat(fpath)
            result[fname] = {"file_size": st.st_size, "file_mtime": st.st_mtime}
    return result


def compute_diff(pmtiles_dir, conn):
    """Compare disk files with indexed files. Returns (to_add, to_remove, up_to_date)."""
    on_disk = scan_pmtiles_dir(pmtiles_dir)
    indexed = get_indexed_files(conn)

    to_add = []
    up_to_date = []
    for fname, info in on_disk.items():
        if fname in indexed:
            idx = indexed[fname]
            if idx["file_size"] == info["file_size"] and idx["file_mtime"] == info["file_mtime"]:
                up_to_date.append(fname)
            else:
                to_add.append(fname)  # changed, re-index
        else:
            to_add.append(fname)

    to_remove = [fname for fname in indexed if fname not in on_disk]

    return to_add, to_remove, up_to_date


def remove_file_from_index(conn, filename):
    """Remove all features for a given source file."""
    conn.execute("DELETE FROM features WHERE source_file = ?", (filename,))
    conn.execute("DELETE FROM indexed_files WHERE filename = ?", (filename,))
    conn.commit()


def derive_label(filename):
    """Derive a human-readable label from a PMTiles filename.
    e.g. 'new_york_2025-12.pmtiles' -> 'New York'"""
    name = filename.replace(".pmtiles", "")
    # Strip trailing date pattern like _2025-12
    parts = name.rsplit("_", 1)
    if len(parts) == 2 and len(parts[1]) >= 4 and parts[1][0].isdigit():
        name = parts[0]
    return name.replace("_", " ").title()


def index_single_file(pmtiles_path, conn, progress_callback=None, cancel_check=None):
    """Index a single PMTiles file into the database.

    progress_callback(pct, message): called with progress percentage and status message
    cancel_check(): returns True if the operation should be cancelled

    Returns the number of features indexed.
    """
    filename = os.path.basename(pmtiles_path)
    label = derive_label(filename)
    st = os.stat(pmtiles_path)

    # Remove old data for this file if re-indexing
    remove_file_from_index(conn, filename)

    if progress_callback:
        progress_callback(0, f"Reading {label}...")

    with open(pmtiles_path, "rb") as f:
        header = read_header(f)
        entries = get_all_tile_entries(f, header)
        tile_data_offset = header["tile_data_offset"]

        batch = []
        processed = 0
        total_eligible = 0
        feature_count = 0

        # Count eligible tiles first for accurate progress
        for entry in entries:
            z, _, _ = tile_id_to_zxy(entry["tile_id"])
            if MIN_ZOOM <= z <= MAX_ZOOM:
                total_eligible += 1

        if total_eligible == 0:
            total_eligible = 1  # avoid division by zero

        for entry in entries:
            if cancel_check and cancel_check():
                # Cancelled — roll back
                remove_file_from_index(conn, filename)
                return 0

            z, x, y = tile_id_to_zxy(entry["tile_id"])
            if z < MIN_ZOOM or z > MAX_ZOOM:
                continue

            f.seek(tile_data_offset + entry["offset"])
            raw = f.read(entry["length"])
            try:
                tile_data = gzip.decompress(raw)
            except gzip.BadGzipFile:
                tile_data = raw

            try:
                layers = decode_mvt(tile_data)
            except Exception:
                processed += 1
                continue

            for layer in layers:
                if layer["name"] not in SEARCHABLE_LAYERS:
                    continue

                keys = layer["keys"]
                values = layer["values"]

                for feature in layer["features"]:
                    tags = feature["tags"]
                    props = {}
                    for ti in range(0, len(tags) - 1, 2):
                        if tags[ti] < len(keys) and tags[ti + 1] < len(values):
                            props[keys[tags[ti]]] = values[tags[ti + 1]]

                    name = props.get("name")
                    if not name or not isinstance(name, str) or len(name.strip()) == 0:
                        continue

                    lat, lng = decode_geometry_centroid(
                        feature["geometry"], layer["extent"], z, x, y
                    )

                    kind = props.get("kind", "")
                    population = None
                    if "population" in props:
                        try:
                            population = int(props["population"])
                        except (ValueError, TypeError):
                            pass

                    min_zoom = None
                    if "min_zoom" in props:
                        try:
                            min_zoom = int(float(props["min_zoom"]))
                        except (ValueError, TypeError):
                            pass

                    batch.append((
                        name.strip(), layer["name"], kind, lat, lng,
                        filename, population, min_zoom
                    ))

            processed += 1
            if processed % 500 == 0:
                if batch:
                    conn.executemany(
                        "INSERT INTO features (name, layer, kind, lat, lng, source_file, population, min_zoom) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        batch
                    )
                    conn.commit()
                    feature_count += len(batch)
                    batch = []
                if progress_callback:
                    pct = int(processed / total_eligible * 90)  # reserve 10% for dedup
                    progress_callback(pct, f"Indexing {label}: {processed}/{total_eligible} tiles")

        if batch:
            conn.executemany(
                "INSERT INTO features (name, layer, kind, lat, lng, source_file, population, min_zoom) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                batch
            )
            conn.commit()
            feature_count += len(batch)

    # Deduplicate within this file
    if progress_callback:
        progress_callback(92, f"Deduplicating {label}...")

    conn.execute("""
        DELETE FROM features WHERE source_file = ? AND id NOT IN (
            SELECT MIN(id) FROM features WHERE source_file = ?
            GROUP BY name, layer, kind, ROUND(lat, 3), ROUND(lng, 3)
        )
    """, (filename, filename))
    conn.commit()

    final_count = conn.execute(
        "SELECT COUNT(*) FROM features WHERE source_file = ?", (filename,)
    ).fetchone()[0]

    # Record in indexed_files
    conn.execute("""
        INSERT OR REPLACE INTO indexed_files (filename, file_size, file_mtime, indexed_at, feature_count)
        VALUES (?, ?, ?, ?, ?)
    """, (filename, st.st_size, st.st_mtime, time.time(), final_count))
    conn.commit()

    if progress_callback:
        progress_callback(100, f"Done: {label} ({final_count:,} features)")

    return final_count
