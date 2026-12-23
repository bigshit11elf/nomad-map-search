"""
Search queries: plain full-text search plus "street, place" search.

Place search looks up the place first, then lets SQLite filter by bounding box
and distance, so the result limit only ever applies to nearby features.

The queries use CROSS JOIN to fix the join order (full-text matches first).
Some SQLite versions, including 3.46 in the Docker image, otherwise walk
through all places and run the full-text query once for each of them.
"""

import math
import unicodedata

from boundaries import find_area
from indexer import has_search_indexes

LAYERS = ("places", "roads", "pois", "water", "earth")
COLUMNS = "f.name, f.layer, f.kind, f.lat, f.lng, f.source_file, f.population, f.min_zoom"

KM_PER_DEG = 111.32
MIN_RADIUS_KM = 2.5
MAX_RADIUS_KM = 25.0
BIG_CITY = 100_000          # "Frankfurt" should mean "Frankfurt am Main"
MAX_DENSITY = 25_000        # people per km²; more means only a city district was found
WIDE_RADIUS_KM = 20.0       # last resort if nothing is found near the place
MAX_AREA_REACH_KM = 40.0    # farthest point of a municipality that is searched
MAX_PLACE_WORDS = 4
MAX_PLACE_CANDIDATES = 5
MUNICIPALITY = "administrative"     # POI kind, e.g. Swisttal: no town of that name
MUNICIPALITY_RADIUS_KM = 6.0
MUNICIPALITY_POPULATION = 5000      # ranks them above villages and field names
MAX_PLACE_ROWS = 500        # biggest matching places read per lookup
MAX_CANDIDATES = 3000       # nearest road segments considered for merging
SEGMENT_GAP_KM = 0.75       # same-named segments closer than this are one street
DISTRICT_KINDS = {"neighbourhood", "macrohood"}     # parts of a municipality
AREA_KINDS = {"country", "region", "state", "county"}


# ── Text helpers ───────────────────────────────────────────────────────────

def fold(text):
    """Comparison key: case-insensitive, no diacritics, ß = ss."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


def _spellings(token):
    """All ß/ss spellings of a token, the original first."""
    parts = token.replace("ß", "ss").replace("ẞ", "ss").split("ss")
    if len(parts) == 1 or len(parts) > 4:
        return [token]
    variants = [parts[0]]
    for part in parts[1:]:
        variants = [v + sep + part for v in variants for sep in ("ss", "ß")]
    return [token] + [v for v in variants if v != token]


def _quote(text):
    return '"' + text.replace('"', '""') + '"'


def fts_query(text):
    """Every word must occur in the feature; each word may be a prefix."""
    terms = []
    for token in text.split():
        variants = [_quote(v) + "*" for v in _spellings(token)]
        terms.append(variants[0] if len(variants) == 1 else "(" + " OR ".join(variants) + ")")
    return " AND ".join(terms)


def _clean(text):
    """Drop tokens without any letter or digit, and surrounding commas."""
    return " ".join(t.strip(",;") for t in text.split() if any(c.isalnum() for c in t))


# ── Geography helpers ──────────────────────────────────────────────────────

def radius_km(population):
    """Rough extent of a place, derived from its population."""
    radius = 2.0 + 0.012 * math.sqrt(max(population or 0, 0))
    return min(max(radius, MIN_RADIUS_KM), MAX_RADIUS_KM)


def distance_km(lat1, lng1, lat2, lng2):
    dy = lat1 - lat2
    dx = (lng1 - lng2) * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dx, dy) * KM_PER_DEG


def _bbox(lat, lng, km):
    dlat = km / KM_PER_DEG
    dlng = dlat / max(math.cos(math.radians(lat)), 0.05)
    return lat - dlat, lat + dlat, lng - dlng, lng + dlng


# ── Plain search ───────────────────────────────────────────────────────────

def plain_search(conn, text, limit, layer=None):
    query = fts_query(text)
    if has_search_indexes(conn):
        # feature_rank holds the sort key, so only the final rows are read
        # from the (large) features table.
        layer_filter = "AND r.sort_key / 1000000000000 = ?" if layer else ""
        if layer and layer not in LAYERS:
            return []
        params = [query] + ([LAYERS.index(layer)] if layer else []) + [limit]
        rows = conn.execute(f"""
            WITH top AS MATERIALIZED (
                SELECT r.id, r.sort_key
                FROM features_fts fts CROSS JOIN feature_rank r ON r.id = fts.rowid
                WHERE fts.features_fts MATCH ? {layer_filter}
                ORDER BY r.sort_key, r.id LIMIT ?
            )
            SELECT {COLUMNS} FROM top CROSS JOIN features f ON f.id = top.id
            ORDER BY top.sort_key, top.id
        """, params).fetchall()
    else:
        layer_filter = "AND f.layer = ?" if layer else ""
        params = [query] + ([layer] if layer else []) + [limit]
        rows = conn.execute(f"""
            SELECT {COLUMNS}
            FROM features_fts fts CROSS JOIN features f ON f.id = fts.rowid
            WHERE fts.features_fts MATCH ? {layer_filter}
            ORDER BY
                CASE f.layer WHEN 'places' THEN 0 WHEN 'roads' THEN 1
                    WHEN 'pois' THEN 2 WHEN 'water' THEN 3 ELSE 4 END,
                COALESCE(f.population, 0) DESC,
                f.min_zoom ASC
            LIMIT ?
        """, params).fetchall()
    return [dict(row) for row in rows]


# ── Place lookup ───────────────────────────────────────────────────────────

def find_places(conn, text, allow_prefix):
    """Yield places called `text`: exact name first, then prefix, by population.

    The prefix lookup only runs if there is no place of exactly that name.
    """
    seen = []
    for prefix in ((False, True) if allow_prefix else (False,)):
        if seen:
            return
        for place in _lookup_places(conn, text, prefix):
            # The same place is stored once per zoom level at slightly different spots.
            if not any(p["name"] == place["name"] and
                       distance_km(p["lat"], p["lng"], place["lat"], place["lng"]) < 3 for p in seen):
                seen.append(place)
                yield place
                if len(seen) == MAX_PLACE_CANDIDATES:
                    return


def _biggest_features(conn, query):
    """Matches for an FTS query, biggest places first.

    Only the first MAX_PLACE_ROWS are read from the large features table;
    feature_rank already sorts by layer and population.
    """
    return conn.execute("""
        WITH top AS MATERIALIZED (
            SELECT r.id, r.sort_key
            FROM features_fts fts CROSS JOIN feature_rank r ON r.id = fts.rowid
            WHERE fts.features_fts MATCH ?
            ORDER BY r.sort_key, r.id LIMIT ?
        )
        SELECT f.name, f.kind, f.lat, f.lng, f.population, f.min_zoom
        FROM top CROSS JOIN features f ON f.id = top.id
        ORDER BY top.sort_key, top.id
    """, (query, MAX_PLACE_ROWS)).fetchall()


def _lookup_places(conn, text, prefix):
    wanted = fold(text)
    if not wanted:
        return []
    variants = " OR ".join("^" + _quote(v) + ("*" if prefix else "") for v in _spellings(text))
    rows = _biggest_features(conn, f"name : ({variants}) AND layer : places")
    if not prefix:
        towns = [r for r in rows if r["min_zoom"] is not None and r["min_zoom"] < 13]
        for row in _biggest_features(
                conn, f"name : ({variants}) AND layer : pois AND kind : {MUNICIPALITY}"):
            # A town with the same name is the better centre of its municipality.
            if row["kind"] == MUNICIPALITY and not any(
                    fold(t["name"]) == fold(row["name"]) and
                    distance_km(t["lat"], t["lng"], row["lat"], row["lng"]) < 8 for t in towns):
                rows.append(row)

    ranked = []
    for row in rows:
        if row["kind"] in AREA_KINDS:
            continue
        name = fold(row["name"])
        population = row["population"] or 0
        if row["kind"] == MUNICIPALITY:
            population = MUNICIPALITY_POPULATION
        if name == wanted:
            tier = 0
        elif name.startswith(wanted) and not name[len(wanted)].isalnum():
            tier = 0 if population >= BIG_CITY else 1
        elif prefix and name.startswith(wanted):
            tier = 2
        else:
            continue
        ranked.append((tier, -population, dict(row)))
    ranked.sort(key=lambda r: r[:2])
    return [place for _, _, place in ranked]


def nearest_place(conn, lat, lng, cache=None):
    """Name of the town a point most likely belongs to.

    Distance is measured relative to the size of the place: a suburb of a big
    city is often closer to the centre of a neighbouring village.
    """
    key = (round(lat, 3), round(lng, 3))
    if cache is not None and key in cache:
        return cache[key]
    best = None
    for km in (8, MAX_RADIUS_KM):
        rows = conn.execute("""
            SELECT name, lat, lng, population FROM features INDEXED BY idx_places_geo
            WHERE layer = 'places' AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?
              AND kind = 'locality' AND min_zoom < 13
        """, _bbox(lat, lng, km)).fetchall()
        for row in rows:
            score = distance_km(lat, lng, row["lat"], row["lng"]) / radius_km(row["population"])
            if best is None or score < best[0]:
                best = (score, row["name"])
        # Anything outside the small box scores at least 8 / MAX_RADIUS_KM.
        if best and best[0] <= 8 / MAX_RADIUS_KM:
            break
    name = best[1] if best else None
    if cache is not None:
        cache[key] = name
    return name


# ── Street + place search ──────────────────────────────────────────────────

def _place_area(place, pmtiles_dir):
    """Municipality area for a place, None if unknown or not meaningful."""
    if not pmtiles_dir or place["kind"] in DISTRICT_KINDS:
        return None
    try:
        area = find_area(pmtiles_dir, place["lat"], place["lng"])
    except (OSError, ValueError, IndexError, EOFError):
        return None     # unreadable map file: fall back to the radius
    if area and (place["population"] or 0) / area.km2 > MAX_DENSITY:
        return None
    return area


def _features_near(conn, text, place, limit, layer, filters):
    """Features matching `text` around `place`, best match first."""
    lat, lng = place["lat"], place["lng"]
    area = _place_area(place, filters.pmtiles_dir)
    place["boundary"] = area is not None
    if filters.radius_km:
        nearby = reach = filters.radius_km
    else:
        nearby = (MUNICIPALITY_RADIUS_KM if place["kind"] == MUNICIPALITY
                  else radius_km(place["population"]))
        reach = max(nearby, min(area.reach_km, MAX_AREA_REACH_KM)) if area else nearby
    layers = [layer] if layer else list(LAYERS)
    marks = ",".join("?" * len(layers))
    lng_scale = math.cos(math.radians(lat)) ** 2
    rows = conn.execute(f"""
        WITH near AS MATERIALIZED (
            SELECT id, (lat - ?) * (lat - ?) + (lng - ?) * (lng - ?) * ? AS d2
            FROM features INDEXED BY idx_features_geo
            WHERE layer IN ({marks})
              AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?
              AND id IN (SELECT rowid FROM features_fts WHERE features_fts MATCH ?)
              AND d2 <= ?
            ORDER BY d2 LIMIT ?
        )
        SELECT {COLUMNS} FROM near CROSS JOIN features f ON f.id = near.id ORDER BY near.d2
    """, [lat, lat, lng, lng, lng_scale, *layers, *_bbox(lat, lng, reach),
          fts_query(text), (reach / KM_PER_DEG) ** 2, MAX_CANDIDATES]).fetchall()

    results = []
    for row in rows:
        row = dict(row)
        row["distance_km"] = round(distance_km(lat, lng, row["lat"], row["lng"]), 2)
        if area:
            row["inside"] = area.contains(row["lat"], row["lng"])
        # Beyond the usual radius only what belongs to the municipality counts.
        if row.get("inside", False) or row["distance_km"] <= nearby:
            results.append(row)
    if area and filters.inside_only:
        inside = [r for r in results if r["inside"]]
        place["fallback"] = bool(results) and not inside    # nothing inside: show what is nearby
        results = inside or results
    results = merge_segments(results)

    # "Hauptstraße" before "Kalker Hauptstraße". A radius chosen by the user
    # means "nearest first", otherwise hits inside the municipality lead.
    wanted = fold(text)
    prefer_inside = not filters.radius_km

    def order(row):
        return (fold(row["name"]) != wanted, prefer_inside and not row.get("inside", True), row["distance_km"])

    results.sort(key=order)
    results = results[:limit * 3]
    cache = {}
    for row in results:
        row["place"] = nearest_place(conn, row["lat"], row["lng"], cache)
    if not area and prefer_inside:
        # No boundary: guess from the nearest town. A municipality consists of
        # villages; a hit in another town is not in it.
        names = _village_names(conn, place) if place["kind"] == MUNICIPALITY else {place["name"]}
        results.sort(key=lambda r: (fold(r["name"]) != wanted, r["place"] not in names, r["distance_km"]))
    return results[:limit]


def _village_names(conn, place):
    """Villages around a municipality, as opposed to towns of their own.

    2000 is the map data's default population for villages.
    """
    rows = conn.execute("""
        SELECT name, MAX(COALESCE(population, 0)) AS population
        FROM features INDEXED BY idx_places_geo
        WHERE layer = 'places' AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?
          AND kind = 'locality' AND min_zoom < 13
        GROUP BY name
    """, _bbox(place["lat"], place["lng"], 2 * MUNICIPALITY_RADIUS_KM)).fetchall()
    return {row["name"] for row in rows if row["population"] <= 2000}


def merge_segments(rows):
    """Collapse the segments of a street into its first (nearest) one.

    Same-named streets in different districts stay separate because their
    segments are not connected by gaps shorter than SEGMENT_GAP_KM.
    """
    by_name = {}
    for i, row in enumerate(rows):
        by_name.setdefault((row["layer"], fold(row["name"])), []).append(i)

    drop = set()
    for members in by_name.values():
        todo = list(members)
        while todo:
            stack = [todo.pop(0)]       # lowest index = nearest to the centre
            while stack:
                a = rows[stack.pop()]
                linked = [i for i in todo if distance_km(
                    a["lat"], a["lng"], rows[i]["lat"], rows[i]["lng"]) < SEGMENT_GAP_KM]
                drop.update(linked)
                stack.extend(linked)
                todo = [i for i in todo if i not in drop]
    return [row for i, row in enumerate(rows) if i not in drop]


def _splits(text):
    """Possible (what, place, allow_prefix) readings of a query, best first."""
    if "," in text:
        left, right = text.split(",", 1)
        left, right = _clean(left), _clean(right.replace(",", " "))
        if left and right:
            yield left, right, True
            yield right, left, False
        return
    words = _clean(text).split()
    for n in range(min(MAX_PLACE_WORDS, len(words) - 1), 0, -1):
        yield " ".join(words[:-n]), " ".join(words[-n:]), False
        yield " ".join(words[n:]), " ".join(words[:n]), False


class Filters:
    """User options for a place search. `radius_km` None = automatic."""

    def __init__(self, radius_km=None, inside_only=False, pmtiles_dir=None):
        self.radius_km = radius_km
        self.inside_only = inside_only
        self.pmtiles_dir = pmtiles_dir


def place_search(conn, text, limit, layer, filters):
    """Return (results, place) for the first reading that finds something."""
    for what, where, allow_prefix in _splits(text):
        for place in find_places(conn, where, allow_prefix):
            results = _features_near(conn, what, place, limit, layer, filters)
            if results:
                return results, place
    if "," in text and not filters.radius_km:
        wide = Filters(WIDE_RADIUS_KM, filters.inside_only, filters.pmtiles_dir)
        results, place = place_search(conn, text, limit, layer, wide)
        if place:
            place["fallback"] = True
        return results, place
    return [], None


# ── Entry point ────────────────────────────────────────────────────────────

def search(conn, text, limit, layer=None, filters=None):
    """Return (results, place). `place` is None for a plain search."""
    filters = filters if filters is not None else Filters()
    place_ready = has_search_indexes(conn) and (layer is None or layer in LAYERS)
    results, place = [], None

    if place_ready and "," in text:
        results, place = place_search(conn, text, limit, layer, filters)
    if not results:
        results = plain_search(conn, text, limit, layer)
        # Without a comma, a query that already names a street stays untouched.
        if (place_ready and "," not in text and len(results) < limit
                and not any(r["layer"] == "roads" for r in results)):
            nearby, place = place_search(conn, text, limit, layer, filters)
            if place and filters.radius_km:
                results = nearby    # plain hits would ignore the radius
            else:
                seen = {(r["name"], r["layer"], r["lat"], r["lng"]) for r in results}
                results += [r for r in nearby
                            if (r["name"], r["layer"], r["lat"], r["lng"]) not in seen]
                results = results[:limit]

    if place_ready:
        cache = {}
        for row in results:
            if row["layer"] == "roads" and "place" not in row:
                row["place"] = nearest_place(conn, row["lat"], row["lng"], cache)
    return results, place
