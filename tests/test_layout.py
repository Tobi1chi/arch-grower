"""Grid placement and orthogonal routing used by export-ui."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from arch_engine import layout  # noqa: E402


def node(i, stage=""):
    return {"id": i, "label": i, "stage": stage, "status": "solid"}


def edge(a, b, kind="primary"):
    return {"from": a, "to": b, "kind": kind}


@unittest.skipUnless(layout.available(), "numpy or numba not installed")
class LayoutTest(unittest.TestCase):
    def setUp(self):
        self.nodes = [node(x, "a" if x in "pq" else "b") for x in "pqrst"]
        self.edges = [edge("p", "q"), edge("q", "r"), edge("r", "s"), edge("s", "t"), edge("q", "t")]

    def test_cells_distinct_and_routes_cover_edges(self):
        cells = layout.place(self.nodes, self.edges)
        self.assertEqual(set(cells), set("pqrst"))
        self.assertEqual(len({tuple(c) for c in cells.values()}), 5)
        routes = layout.route(self.nodes, self.edges, cells)
        self.assertEqual({(r["from"], r["to"]) for r in routes}, {(e["from"], e["to"]) for e in self.edges})
        for r in routes:
            pts = [(p[0], p[1]) for p in r["pts"]]
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                self.assertTrue(x0 == x1 or y0 == y1, r)

    def test_deterministic(self):
        self.assertEqual(layout.place(self.nodes, self.edges), layout.place(self.nodes, self.edges))

    def test_warm_start_keeps_old_relations(self):
        cells = layout.place(self.nodes, self.edges)
        nodes = self.nodes + [node("u", "b")]
        edges = self.edges + [edge("t", "u")]
        warm = layout.place(nodes, edges, cells)
        self.assertIn("u", warm)
        ids = list("pqrst")
        flips = sum(
            (cells[a][k] < cells[b][k]) != (warm[a][k] < warm[b][k])
            for i, a in enumerate(ids) for b in ids[i + 1:] for k in (0, 1)
            if cells[a][k] != cells[b][k]
        )
        self.assertLessEqual(flips, 1)


if __name__ == "__main__":
    unittest.main()
