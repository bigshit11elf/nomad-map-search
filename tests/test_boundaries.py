import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import boundaries
from indexer import tile_id_to_zxy, zxy_to_tile_id

LAT, LNG = 51.0, 9.0


def square(half, gap=0):
    """Boundary lines around LAT/LNG as _tile_lines would return them."""
    x, y = boundaries._to_cells(LAT, LNG)
    corners = [(x - half, y - half + gap), (x - half, y + half), (x + half, y + half),
               (x + half, y - half), (x - half, y - half)]

    def tile_lines(files, tx, ty):
        ox, oy = tx * boundaries.CELLS, ty * boundaries.CELLS
        return [[(cx - ox, cy - oy) for cx, cy in corners]]
    return tile_lines


class BoundaryTest(unittest.TestCase):
    def setUp(self):
        boundaries._find_area.cache_clear()

    def area(self, tile_lines):
        with mock.patch.object(boundaries, "_tile_lines", tile_lines):
            return boundaries._find_area((), LAT, LNG)

    def test_tile_ids(self):
        for i in [*range(2000), *range(10 ** 7, 10 ** 7 + 2000)]:
            self.assertEqual(zxy_to_tile_id(*tile_id_to_zxy(i)), i)

    def test_closed_boundary(self):
        for half in (60, 400):      # small window, then the large one
            area = self.area(square(half))
            self.assertTrue(area.contains(LAT, LNG))
            self.assertFalse(area.contains(LAT + 1, LNG))
            self.assertFalse(area.contains(LAT, LNG + half * 1.1 * 360 / (1024 * boundaries.CELLS)))
            self.assertTrue(area.contains(LAT, LNG + half * 0.9 * 360 / (1024 * boundaries.CELLS)))
            boundaries._find_area.cache_clear()

    def test_no_usable_boundary(self):
        self.assertIsNone(self.area(square(60, gap=20)))    # open line
        self.assertIsNone(self.area(square(3)))             # tiny
        self.assertIsNone(self.area(lambda *_: None))       # map does not cover the place

    def test_unreadable_files(self):
        with tempfile.TemporaryDirectory() as path:
            self.assertIsNone(boundaries.find_area(path, LAT, LNG))
            with open(os.path.join(path, "bad.pmtiles"), "w") as f:
                f.write("no map")
            with self.assertRaises(ValueError):     # handled by search._place_area
                boundaries.find_area(path, LAT, LNG)


if __name__ == "__main__":
    unittest.main()
