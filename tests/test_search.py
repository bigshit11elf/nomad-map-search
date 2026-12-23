"""Run with: python -m unittest discover tests"""

import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import indexer
import search

ORIGINAL_SQL = """
    SELECT f.name, f.layer, f.kind, f.lat, f.lng, f.source_file, f.population, f.min_zoom
    FROM features_fts fts JOIN features f ON f.id = fts.rowid
    WHERE fts.features_fts MATCH ?
    ORDER BY CASE f.layer WHEN 'places' THEN 0 WHEN 'roads' THEN 1 WHEN 'pois' THEN 2
        WHEN 'water' THEN 3 ELSE 4 END, COALESCE(f.population, 0) DESC, f.min_zoom ASC, f.id
    LIMIT ?
"""

FEATURES = [
    ("Köln", "places", "locality", 50.9384, 6.9600, 1069200, 5),
    ("Köln", "places", "locality", 50.9380, 6.9610, 1069200, 5),
    ("Kolno", "places", "locality", 53.4109, 21.9313, 9805, 8),
    ("München", "places", "locality", 48.1371, 11.5754, 1505036, 4),
    ("Ober der Dammkante", "places", "locality", 50.8970, 6.9900, 1000, 13),
    ("Unterföhring", "places", "locality", 48.1920, 11.6430, 11000, 9),
    ("Frankfurt", "places", "locality", 49.6500, 10.5600, 100, 12),
    ("Frankfurt am Main", "places", "locality", 50.1106, 8.6820, 750000, 5),
    ("Bergisch Gladbach", "places", "locality", 50.9925, 7.1277, 111000, 7),
    ("Kalker Hauptstraße", "roads", "major_road", 50.9367, 6.9931, None, 9),
    ("Hauptstraße", "roads", "major_road", 50.8968, 6.9899, None, 10),
    ("Hauptstraße", "roads", "major_road", 50.8940, 6.9935, None, 10),
    ("Hauptstraße", "roads", "major_road", 50.8860, 7.0600, None, 10),
    ("Hauptstraße", "roads", "minor_road", 50.9901, 7.1278, None, None),
    ("Hauptstraße", "roads", "minor_road", 50.1200, 8.7000, None, 11),
    ("Hauptstrasse", "roads", "minor_road", 47.3700, 8.5400, None, 11),
    ("Bahnhofstraße", "roads", "minor_road", 48.1922, 11.6413, None, 12),
    ("Bahnhofstraße", "roads", "minor_road", 48.1447, 11.6814, None, 12),
    ("Hauptstraße, Köln", "pois", "platform", 50.9000, 6.9900, None, 14),
    ("Wurster Nordseeküste", "pois", "administrative", 53.703, 8.54, None, 12),
    ("Dorum", "places", "locality", 53.692, 8.603, 2000, 11),
    ("Bahnhofstraße", "roads", "minor_road", 53.691, 8.606, None, 13),
    ("Cuxhaven", "places", "locality", 53.738, 8.56, 27929, 8),
    ("Cuxhaven", "pois", "administrative", 53.732, 8.567, None, 12),
    ("Dorum", "pois", "administrative", 53.692, 8.602, None, 12),
    ("Landkreis Cuxhaven", "pois", "administrative", 53.69, 8.606, None, 12),
    ("Bahnhofstraße", "roads", "major_road", 53.7284, 8.5498, None, 10),
    ("Bergisch Gladbach", "pois", "administrative", 50.9800, 7.1500, None, 12),
    ("Nordholz", "places", "locality", 54.0000, 12.0000, 1000, 13),
    ("Bahnhofstraße", "roads", "minor_road", 54.0010, 12.0010, None, 13),
    ("Nordholz", "pois", "administrative", 53.76, 8.5, None, 12),
    ("Bahnhofstraße", "roads", "minor_road", 53.765, 8.49, None, 13),
    ("Neue Straße", "roads", "minor_road", 50.9300, 6.9500, None, 12),
]


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conn = indexer.init_db(os.path.join(self.dir.name, "test.db"))
        self.conn.row_factory = sqlite3.Row
        # Far-away streets that would fill any result limit on their own.
        rows = FEATURES + [
            ("Hauptstraße", "roads", "major_road", 53 + i / 1000, 13.0, None, 5) for i in range(500)]
        self.conn.executemany(
            "INSERT INTO features (name, layer, kind, lat, lng, population, min_zoom, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'test.pmtiles')", rows)
        indexer.rebuild_fts(self.conn)
        indexer.build_search_indexes(self.conn)

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def find(self, text, limit=20, layer=None):
        return search.search(self.conn, text, limit, layer)

    def test_all_spellings_find_the_street_in_town(self):
        for text in ("Hauptstraße, Köln", "Köln, Hauptstraße", "Hauptstrasse, koln"):
            results, place = self.find(text)
            self.assertEqual(place["name"], "Köln", text)
            self.assertEqual((results[0]["name"], results[0]["place"]), ("Hauptstraße", "Köln"), text)
            self.assertLess(max(r["distance_km"] for r in results), 25, text)
        for text in ("Hauptstraße Köln", "Köln Hauptstraße"):
            results, _ = self.find(text, layer="roads")
            self.assertEqual((results[0]["name"], results[0]["place"]), ("Hauptstraße", "Köln"), text)

    def test_poi_with_same_words_does_not_hide_the_street(self):
        results, _ = self.find("Hauptstraße Köln")
        self.assertEqual({r["layer"] for r in results}, {"pois", "roads"})

    def test_municipality_without_town(self):
        for text in ("Bahnhofstraße, Wurster Nordseeküste", "Bahnhofstraße Wurster Nordseeküste"):
            results, place = self.find(text)
            self.assertEqual(place["name"], "Wurster Nordseeküste", text)
            self.assertEqual((results[0]["name"], results[0]["place"]), ("Bahnhofstraße", "Dorum"))
        # municipality before a field name, town before its own municipality
        self.assertEqual(self.find("Bahnhofstraße, Nordholz")[1]["kind"], "administrative")
        self.assertEqual(self.find("Hauptstraße, Bergisch Gladbach")[1]["kind"], "locality")

    def filtered(self, text, area, **filters):
        with mock.patch.object(search, "find_area", return_value=area):
            return search.search(self.conn, text, 20, "roads", search.Filters(pmtiles_dir="x", **filters))

    def test_boundary_and_filters(self):
        # Wurster Nordseeküste without Cuxhaven; Nordholz is far outside the usual radius.
        area = mock.Mock(km2=80, reach_km=12)
        area.contains = lambda lat, lng: lat < 53.72 or lng < 8.51
        text = "Bahnhofstraße, Wurster Nordseeküste"
        results, place = self.filtered(text, area)
        self.assertTrue(place["boundary"])
        self.assertEqual([(r["lat"], r["inside"]) for r in results],
                         [(53.691, True), (53.765, True), (53.7284, False)])
        self.assertEqual([r["lat"] for r in self.filtered(text, area, inside_only=True)[0]], [53.691, 53.765])
        self.assertEqual([r["lat"] for r in self.filtered(text, area, radius_km=5)[0]], [53.7284, 53.691])
        self.assertEqual([r["lat"] for r in self.filtered(text, area, radius_km=5, inside_only=True)[0]], [53.691])

    def test_no_hits_inside_shows_surroundings(self):
        area = mock.Mock(km2=80, reach_km=5)
        area.contains = lambda lat, lng: False
        for radius, count in ((None, 2), (4, 1)):
            results, place = self.filtered("Bahnhofstraße, Wurster Nordseeküste", area, inside_only=True, radius_km=radius)
            self.assertEqual((len(results), place["fallback"]), (count, True))
        area.contains = lambda lat, lng: True
        self.assertFalse(self.filtered("Bahnhofstraße, Wurster Nordseeküste", area, inside_only=True)[1]["fallback"])

    def test_wider_radius_as_last_resort(self):
        # Kalker Hauptstraße etc. are about 12 km from Bergisch Gladbach
        results, place = self.find("Kalker Hauptstraße, Bergisch Gladbach")
        self.assertEqual((results[0]["name"], place["fallback"]), ("Kalker Hauptstraße", True))
        self.assertGreater(results[0]["distance_km"], search.radius_km(place["population"]))
        self.assertEqual(self.find("Kalker Hauptstraße, Wurster Nordseeküste")[0], [])

    def test_missing_or_implausible_boundary_uses_radius(self):
        results, place = self.filtered("Hauptstraße, Köln", None, inside_only=True)
        self.assertFalse(place["boundary"])
        self.assertTrue(results)
        self.assertFalse(self.filtered("Hauptstraße, Köln", mock.Mock(km2=5, reach_km=2))[1]["boundary"])

    def test_filters_apply_without_comma(self):
        results = search.search(self.conn, "Hauptstraße Köln", 20, None, search.Filters(radius_km=6))[0]
        self.assertTrue(results)
        self.assertTrue(all(r["distance_km"] <= 6 for r in results))

    def test_unfinished_place_name(self):
        for text in ("Hauptstraße, K", "Hauptstraße, Kö", "Hauptstraße, Köl"):
            self.assertEqual(self.find(text)[1]["name"], "Köln", text)

    def test_exact_small_place_before_big_prefix_match(self):
        self.conn.execute("INSERT INTO features (name, layer, kind, lat, lng, population, source_file) "
                          "VALUES ('Mün', 'places', 'locality', 48.19, 11.64, 100, 'x')")
        self.conn.executemany(
            "INSERT INTO features (name, layer, kind, lat, lng, population, source_file) "
            "VALUES (?, 'places', 'locality', 55, 20, 5000, 'x')", [(f"Mün{i}",) for i in range(600)])
        indexer.rebuild_fts(self.conn)
        indexer.build_search_indexes(self.conn)
        self.assertEqual(self.find("Bahnhofstraße, Mün")[1]["name"], "Mün")

    def test_requested_town_before_neighbour(self):
        results, _ = self.find("Bahnhofstraße München")
        self.assertEqual([r["place"] for r in results], ["München", "Unterföhring"])

    def test_segments_merged_but_other_streets_kept(self):
        results, _ = self.find("Hauptstraße, Köln", layer="roads")
        in_town = [r for r in results if r["name"] == "Hauptstraße" and r["place"] == "Köln"]
        self.assertEqual(len(in_town), 2)

    def test_multi_word_and_big_city_names(self):
        self.assertEqual(self.find("Hauptstraße Bergisch Gladbach")[1]["name"], "Bergisch Gladbach")
        self.assertEqual(self.find("Hauptstraße Frankfurt")[1]["name"], "Frankfurt am Main")

    def test_plain_search_matches_original(self):
        for text in ("Köln", "Haupt", "Bahnhof", "Neue", "roads", "K"):
            for limit in (5, 100):
                results, place = self.find(text, limit)
                expected = self.conn.execute(ORIGINAL_SQL, (f'"{text}"*', limit)).fetchall()
                self.assertIsNone(place)
                self.assertEqual([{k: v for k, v in r.items() if k != "place"} for r in results],
                                 [dict(r) for r in expected], text)

    def test_street_with_several_words_stays_plain(self):
        results, place = self.find("Neue Straße")
        self.assertIsNone(place)
        self.assertEqual([r["name"] for r in results], ["Neue Straße"])

    def test_queries_start_with_the_full_text_index(self):
        statements = []
        self.conn.set_trace_callback(statements.append)
        self.find("Hauptstraße, Köln")
        self.find("Köln")
        self.conn.set_trace_callback(None)
        joins = [s for s in statements if "features_fts fts" in s and not s.startswith("--")]
        self.assertGreaterEqual(len(joins), 2)
        for sql in joins:
            plan = [r[3] for r in self.conn.execute("EXPLAIN QUERY PLAN " + sql)]
            tables = [p for p in plan if p.startswith(("SCAN", "SEARCH"))]
            self.assertTrue(tables[0].startswith("SCAN fts VIRTUAL TABLE"), plan)

    def test_sharp_s_equals_ss(self):
        names = {r["name"] for r in self.find("Hauptstrasse", 1000)[0]}
        self.assertTrue({"Hauptstraße", "Hauptstrasse"} <= names)

    def test_odd_input(self):
        for text in (",", "Köln,", ", Köln", '"', 'a"b, Köln', "- -", "Hauptstraße, Nirgendwo", "* OR ("):
            self.find(text)

    def test_works_without_search_indexes(self):
        indexer.drop_search_indexes(self.conn)
        self.assertEqual(self.find("Köln")[0][0]["name"], "Köln")
        self.assertEqual(self.find("Hauptstraße, Köln")[1], None)

    def test_outdated_indexes_are_rebuilt(self):
        self.conn.execute("INSERT INTO features (name, layer, lat, lng, source_file) "
                          "VALUES ('Neu', 'pois', 50, 7, 'x')")
        self.assertFalse(indexer.has_search_indexes(self.conn))
        indexer.build_search_indexes(self.conn)
        self.assertTrue(indexer.has_search_indexes(self.conn))


if __name__ == "__main__":
    unittest.main()
