"""Index replacement, repair and request checks. PMTiles reading is faked."""

import os
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import HTTPException
from starlette.requests import Request

import server


def fake_index(path, conn, progress=None, cancelled=None):
    """Stores one feature per line of the file; 'broken' raises, 'slow' waits."""
    filename = os.path.basename(path)
    server.remove_file_from_index(conn, filename)
    with open(path) as f:
        names = f.read().split()
    for name in names:
        if name == "broken":
            raise ValueError("bad tile")
        while name == "slow" and not cancelled():
            time.sleep(0.01)
        conn.execute("INSERT INTO features (name, layer, lat, lng, source_file) "
                     "VALUES (?, 'places', 50, 7, ?)", (name, filename))
    st = os.stat(path)
    conn.execute("INSERT INTO indexed_files VALUES (?, ?, ?, 0, ?)",
                 (filename, st.st_size, st.st_mtime, len(names)))
    conn.commit()
    return len(names)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.maps = os.path.join(self.dir.name, "maps")
        os.mkdir(self.maps)
        db = os.path.join(self.dir.name, "map_search.db")
        self.patch = mock.patch.multiple(
            server, INDEX_DIR=self.dir.name, PMTILES_DIR=self.maps, DB_PATH=db,
            NEW_DB_PATH=db + ".new", index_single_file=fake_index)
        self.patch.start()
        self.write("a.pmtiles", "Alpha")
        server.index_rebuild()
        self.assertEqual(self.wait(), "Complete")

    def tearDown(self):
        self.patch.stop()
        self.dir.cleanup()

    def write(self, name, text):
        with open(os.path.join(self.maps, name), "w") as f:
            f.write(text)

    def wait(self):
        for _ in range(1000):
            with server.indexer_lock:
                if server.indexer_state["status"] == "idle":
                    break
            time.sleep(0.01)
        self.assertEqual([f for f in os.listdir(self.dir.name) if ".new" in f], [])
        return server.indexer_state["current_message"]

    def count(self, text):
        return server.search_api(q=text, limit=20, layer=None)["count"]

    def test_sync_adds_changes_and_removes(self):
        self.write("b.pmtiles", "Beta")
        server.index_sync()
        self.assertEqual(self.wait(), "Complete")
        self.assertEqual((self.count("Alpha"), self.count("Beta")), (1, 1))
        os.remove(os.path.join(self.maps, "a.pmtiles"))
        self.write("b.pmtiles", "Gamma Delta")
        server.index_sync()
        self.assertEqual(self.wait(), "Complete")
        self.assertEqual([self.count(n) for n in ("Alpha", "Beta", "Gamma")], [0, 0, 1])
        self.assertEqual(server.index_sync()["new_files"], 0)

    def test_cancel_keeps_index(self):
        self.write("a.pmtiles", "Other slow")
        for start in (server.index_rebuild, server.index_sync):
            start()
            time.sleep(0.1)
            self.assertEqual(self.count("Alpha"), 1)
            self.assertEqual(server.index_rebuild().status_code, 409)
            server.index_cancel()
            self.assertIn("Cancelled", self.wait())
            self.assertEqual(self.count("Alpha"), 1)

    def test_unreadable_known_file_keeps_index(self):
        self.write("a.pmtiles", "Other broken")
        server.index_rebuild()
        self.assertIn("previous index kept", self.wait())
        self.assertEqual(self.count("Alpha"), 1)

    def test_unreadable_new_file_does_not_block_others(self):
        self.write("b.pmtiles", "broken")
        self.write("c.pmtiles", "Gamma")
        server.index_sync()
        self.assertIn("could not read b.pmtiles", self.wait())
        self.assertEqual((self.count("Alpha"), self.count("Gamma")), (1, 1))

    def test_too_little_disk_space(self):
        usage = namedtuple("usage", "total used free")(1, 1, 0)
        with mock.patch.object(server.shutil, "disk_usage", return_value=usage):
            server.index_rebuild()
            self.assertIn("Not enough disk space", self.wait())
        self.assertEqual(self.count("Alpha"), 1)

    def test_repair_after_crash(self):
        for damage in ("DROP TABLE features_fts",
                       "INSERT INTO features (name, layer, lat, lng, source_file) "
                       "VALUES ('Omega', 'pois', 50, 7, 'a.pmtiles')"):
            conn = sqlite3.connect(server.DB_PATH)
            conn.execute(damage)
            conn.commit()
            conn.close()
            open(server.NEW_DB_PATH, "w").close()
            server.start_upgrade_if_needed()
            self.assertEqual(self.wait(), "Complete")
            self.assertEqual(self.count("Alpha"), 1)
        self.assertEqual(self.count("Omega"), 1)

    def test_searches_never_see_an_empty_index(self):
        stop, bad = threading.Event(), []

        def searcher():
            while not stop.is_set():
                result = server.search_api(q="Alpha", limit=20, layer=None)
                if not isinstance(result, dict) or result["count"] != 1:
                    bad.append(result)

        threads = [threading.Thread(target=searcher) for _ in range(4)]
        for t in threads:
            t.start()
        messages = []
        for _ in range(15):
            server.index_rebuild()
            messages.append(self.wait())
        stop.set()
        for t in threads:
            t.join()
        self.assertEqual(bad, [])
        self.assertEqual(set(messages), {"Complete"})

    def test_map_bounds(self):
        def header(*box):
            raw = b"PMTiles".ljust(102, b"\0") + struct.pack("<iiii", *(int(v * 1e7) for v in box))
            return raw.ljust(127, b"\0")

        self.assertIsNone(server.map_bounds()["bounds"])     # unreadable file only
        for name, box in (("w", (-180, -85, 180, 85)), ("x", (6, 47, 10, 52)), ("y", (9, 50, 15, 55))):
            with open(os.path.join(self.maps, name + ".pmtiles"), "wb") as f:
                f.write(header(*box))
        self.assertEqual(server.map_bounds()["bounds"], [6, 47, 15, 55])

    def test_cross_site_requests_are_refused(self):
        def check(**headers):
            raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
            server.require_same_origin(Request({"type": "http", "headers": raw}))

        host = "10.0.0.5:8400"
        check(host=host)
        check(host=host, origin="http://" + host)
        check(host="internal", origin="https://maps.example", sec_fetch_site="same-origin")
        for bad in (dict(origin="http://evil.example"), dict(origin="null"),
                    dict(origin="http://" + host, sec_fetch_site="cross-site")):
            with self.assertRaises(HTTPException):
                check(host=host, **bad)


if __name__ == "__main__":
    unittest.main()
