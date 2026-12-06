"""Dashboard layout: nodes on a grid, placed by one global optimisation, edges routed along the gaps.

Placement anneals node cells to minimise, over straight edges between cell centres:
crossings, edges through other boxes, a stage frame holding another stage's node, flow edges pointing
left, and total length. Each move rescores only the edges touching the moved nodes.

Routing runs A* on the lattice of cell centres and the channels between cells, so an edge never
enters another box; edges sharing a channel get their own track.

The result is stored per container in .arch/layout.json. An unchanged container keeps its layout;
a changed one starts from the old cells and pays for every cell a known node moves, so a small
edit never reshuffles the picture.

Coordinates are grid units: a node sits at cell (c, r); route points use doubled coordinates
(even = cell centre line, odd = channel between cells). The dashboard turns them into pixels from
the measured node sizes. Needs numpy; without it export-ui keeps the dashboard's own layout.
"""

import hashlib
import heapq
import json
import math
import random
from typing import Any, Dict, List, Optional, Tuple

from .common import ARCH_DIR
from .graph import _iter_all_nodes

LAYOUT_FILE = ARCH_DIR / "layout.json"
LAYOUT_VERSION = 1
ROW_PX = 110            # cell height used for scoring
COL_GAP_PX = 70         # added to the widest node for the cell width used in scoring
W_CROSS, W_THROUGH, W_INTRUDE, W_BACK, W_LEN = 1.0, 2.0, 3.0, 1.5, 0.15
W_ANCHOR = 0.6          # per cell a known node moves away from its last place
SEED = 7

try:
    import numpy as np
except ImportError:     # pragma: no cover - exercised only where numpy is missing
    np = None


def available() -> bool:
    return np is not None


def _text_w(s: str) -> float:
    return sum(13.0 if ord(c) > 0x2E80 else 7.2 for c in s)


def _items(container: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    raw = container.get("children") if "children" in container else container.get("nodes", [])
    nodes = [n for n in raw or [] if n.get("status") != "fog"]
    ids = {n["id"] for n in nodes}
    raw_edges = container.get("inner_edges") if "children" in container else container.get("edges", [])
    edges = [e for e in raw_edges or [] if e.get("from") in ids and e.get("to") in ids and e["from"] != e["to"]]
    return nodes, edges


def _fingerprint(nodes, edges) -> str:
    key = {
        "n": [[n["id"], n.get("label", ""), (n.get("stage") or "").strip()] for n in nodes],
        "e": [[e["from"], e["to"], e.get("kind", "primary"), bool(e.get("dep"))] for e in edges],
    }
    return hashlib.sha1(json.dumps(key, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- scoring
class _Score:
    """Objective over straight edges between cell centres, rescored locally after each move."""

    def __init__(self, nodes, edges, cw):
        ix = {n["id"]: i for i, n in enumerate(nodes)}
        self.n, self.m = len(nodes), len(edges)
        self.U = np.array([ix[e["from"]] for e in edges], dtype=np.int64)
        self.V = np.array([ix[e["to"]] for e in edges], dtype=np.int64)
        self.flow = np.array([e.get("kind", "primary") != "feedback" and not e.get("dep") for e in edges], bool)
        self.hw = np.array([(_text_w(n.get("label") or n["id"]) + 70) / 2 - 3 for n in nodes])
        self.hh = np.full(self.n, 25.0 - 3)
        self.cw, self.ch = float(cw), float(ROW_PX)
        self.inc = [np.nonzero((self.U == i) | (self.V == i))[0] for i in range(self.n)]
        U, V = self.U, self.V
        self.share = (U[:, None] == U[None]) | (U[:, None] == V[None]) | (V[:, None] == U[None]) | (V[:, None] == V[None])
        self.endm = np.zeros((self.m, self.n), bool)
        self.endm[np.arange(self.m), U] = True
        self.endm[np.arange(self.m), V] = True
        self.t = np.linspace(0.12, 0.88, 9)
        stages = []
        for n in nodes:
            s = (n.get("stage") or "").strip()
            if s and s not in stages:
                stages.append(s)
        st = [(n.get("stage") or "").strip() for n in nodes]
        self.stage_masks = [np.array([x == s for x in st]) for s in stages] if len(stages) > 1 else []
        self.anchor_x = self.anchor_y = None

    @staticmethod
    def _orient(px, py, qx, qy, rx, ry):
        return np.sign((qx - px) * (ry - py) - (qy - py) * (rx - px))

    def local(self, gx, gy, movers) -> float:
        """The part of the objective that depends on the given nodes."""
        X, Y = gx * self.cw, gy * self.ch
        A = np.unique(np.concatenate([self.inc[i] for i in movers])) if movers else np.array([], np.int64)
        c = 0.0
        if len(A):
            ax, ay, bx, by = X[self.U[A]], Y[self.U[A]], X[self.V[A]], Y[self.V[A]]
            Ax, Ay, Bx, By = X[self.U], Y[self.U], X[self.V], Y[self.V]
            o = self._orient
            M = ((o(ax[:, None], ay[:, None], bx[:, None], by[:, None], Ax, Ay) *
                  o(ax[:, None], ay[:, None], bx[:, None], by[:, None], Bx, By) < 0) &
                 (o(Ax, Ay, Bx, By, ax[:, None], ay[:, None]) *
                  o(Ax, Ay, Bx, By, bx[:, None], by[:, None]) < 0) & ~self.share[A])
            c += W_CROSS * (M.sum() - M[:, A].sum() / 2)
            sx = ax[:, None] + (bx - ax)[:, None] * self.t
            sy = ay[:, None] + (by - ay)[:, None] * self.t
            hit = ((np.abs(sx[:, :, None] - X) < self.hw) & (np.abs(sy[:, :, None] - Y) < self.hh)).any(1) & ~self.endm[A]
            c += W_THROUGH * hit.sum()
            c += W_LEN * np.hypot(bx - ax, by - ay).sum() / self.cw
            c += W_BACK * ((gx[self.V[A]] <= gx[self.U[A]]) & self.flow[A]).sum()
        others = np.ones(self.m, bool)
        others[A] = False
        if others.any():
            Ax, Ay, Bx, By = X[self.U[others]], Y[self.U[others]], X[self.V[others]], Y[self.V[others]]
            sx = Ax[:, None] + (Bx - Ax)[:, None] * self.t
            sy = Ay[:, None] + (By - Ay)[:, None] * self.t
            for i in movers:
                hit = ((np.abs(sx - X[i]) < self.hw[i]) & (np.abs(sy - Y[i]) < self.hh[i])).any(1) & ~self.endm[others, i]
                c += W_THROUGH * hit.sum()
        if self.anchor_x is not None:
            for i in movers:
                if not np.isnan(self.anchor_x[i]):
                    c += W_ANCHOR * (abs(gx[i] - self.anchor_x[i]) + abs(gy[i] - self.anchor_y[i]))
        return float(c)

    def stages(self, gx, gy) -> float:
        c = 0
        for m in self.stage_masks:
            x0, x1, y0, y1 = gx[m].min(), gx[m].max(), gy[m].min(), gy[m].max()
            c += ((gx >= x0) & (gx <= x1) & (gy >= y0) & (gy <= y1) & ~m).sum()
        return W_INTRUDE * float(c)

    def total(self, gx, gy) -> float:
        # Every edge's own terms once, plus stage frames; used only to compare restarts.
        return self.local(gx, gy, list(range(self.n))) + self.stages(gx, gy)


def _anneal(score: _Score, gx, gy, cols, rows, iters, t0, rnd) -> Tuple[float, Any, Any]:
    n = score.n
    occ = {(int(gx[i]), int(gy[i])): i for i in range(n)}
    st = score.stages(gx, gy)
    cur = 0.0           # objective relative to the start; only differences matter
    best = (cur, gx.copy(), gy.copy())
    for it in range(iters):
        T = t0 * (0.02 / t0) ** (it / iters)
        i = rnd.randrange(n)
        cell = (rnd.randrange(cols), rnd.randrange(rows))
        old = (int(gx[i]), int(gy[i]))
        if cell == old:
            continue
        j = occ.get(cell)
        movers = [i] if j is None else [i, j]
        before = score.local(gx, gy, movers)
        gx[i], gy[i] = cell
        if j is not None:
            gx[j], gy[j] = old
        st_new = score.stages(gx, gy) if score.stage_masks else 0.0
        delta = score.local(gx, gy, movers) - before + st_new - st
        if delta <= 0 or rnd.random() < math.exp(-delta / T):
            cur += delta
            st = st_new
            occ[cell] = i
            if j is not None:
                occ[old] = j
            else:
                del occ[old]
            if cur < best[0] - 1e-9:
                best = (cur, gx.copy(), gy.copy())
        else:
            gx[i], gy[i] = old
            if j is not None:
                gx[j], gy[j] = cell
    return best


def _compact(gx, gy) -> Tuple[List[int], List[int]]:
    cs, rs = sorted(set(int(v) for v in gx)), sorted(set(int(v) for v in gy))
    return [cs.index(int(v)) for v in gx], [rs.index(int(v)) for v in gy]


def place(nodes, edges, prev: Optional[Dict[str, List[int]]] = None) -> Dict[str, List[int]]:
    n = len(nodes)
    if n == 0:
        return {}
    ids = [x["id"] for x in nodes]
    if n == 1:
        return {ids[0]: [0, 0]}
    cw = max(_text_w(x.get("label") or x["id"]) + 70 for x in nodes) + COL_GAP_PX
    score = _Score(nodes, edges, cw)
    rnd = random.Random(SEED)
    known = [v for v in ids if prev and v in prev]
    if known:
        # Warm start: old cells shifted by one so a new node can go anywhere around them.
        cols = max(prev[v][0] for v in known) + 3
        rows = max(prev[v][1] for v in known) + 3
        cell = {v: (prev[v][0] + 1, prev[v][1] + 1) for v in known}
        taken = set(cell.values())
        for v in ids:
            if v in cell:
                continue
            nb = [e["to"] if e["from"] == v else e["from"] for e in edges if v in (e["from"], e["to"])]
            c0 = next((cell[x] for x in nb if x in cell), (cols // 2, rows // 2))
            free = min(((c, r) for c in range(cols) for r in range(rows) if (c, r) not in taken),
                       key=lambda p: (abs(p[0] - c0[0]) + abs(p[1] - c0[1]), p))
            cell[v] = free
            taken.add(free)
        gx = np.array([cell[v][0] for v in ids], float)
        gy = np.array([cell[v][1] for v in ids], float)
        score.anchor_x = np.array([cell[v][0] if v in known else np.nan for v in ids], float)
        score.anchor_y = np.array([cell[v][1] if v in known else np.nan for v in ids], float)
        _, gx, gy = _anneal(score, gx, gy, cols, rows, 150 * n + 1000, 0.6, rnd)
    else:
        cols = max(3, math.ceil(math.sqrt(n * 2.2)) + 1)
        rows = max(2, math.ceil(n / cols * 1.8) + 1)
        best = None
        for _ in range(3):
            cells = rnd.sample([(c, r) for c in range(cols) for r in range(rows)], n)
            gx = np.array([c for c, _ in cells], float)
            gy = np.array([r for _, r in cells], float)
            _, bx, by = _anneal(score, gx, gy, cols, rows, 500 * n + 3000, 4.0, rnd)
            t = score.total(bx, by)
            if best is None or t < best[0]:
                best = (t, bx, by)
        _, gx, gy = best
    cx, cy = _compact(gx, gy)
    return {v: [cx[i], cy[i]] for i, v in enumerate(ids)}


# --------------------------------------------------------------------------- routing
BEND, SHARE = 1.2, 1.6   # in cell-heights: a bend, and each earlier edge already on a channel segment


def route(nodes, edges, cells: Dict[str, List[int]]) -> List[Dict[str, Any]]:
    if not cells:
        return []
    cols = max(c for c, _ in cells.values()) + 1
    rows = max(r for _, r in cells.values()) + 1
    occupied = {(2 * c, 2 * r) for c, r in cells.values()}
    cw = max(_text_w(x.get("label") or x["id"]) + 70 for x in nodes) + COL_GAP_PX
    ux, uy = cw / 2 / ROW_PX, 0.5          # length of one lattice step, in cell heights
    xs, ys = range(-1, 2 * cols), range(-1, 2 * rows)

    def free(p):
        return p not in occupied and -1 <= p[0] <= 2 * cols - 1 and -1 <= p[1] <= 2 * rows - 1

    def port(v, side):
        c, r = cells[v]
        return {"r": (2 * c + 1, 2 * r), "l": (2 * c - 1, 2 * r), "t": (2 * c, 2 * r - 1), "b": (2 * c, 2 * r + 1)}[side]

    usage: Dict[Tuple[Tuple[int, int], Tuple[int, int]], int] = {}
    order = sorted(range(len(edges)), key=lambda k: (bool(edges[k].get("dep")),
                   abs(cells[edges[k]["from"]][0] - cells[edges[k]["to"]][0]) + abs(cells[edges[k]["from"]][1] - cells[edges[k]["to"]][1]), k))
    out: List[Optional[Dict[str, Any]]] = [None] * len(edges)
    for k in order:
        e = edges[k]
        u, v = e["from"], e["to"]
        targets = {port(v, s): s for s in "rltb" if free(port(v, s))}
        tx, ty = 2 * cells[v][0], 2 * cells[v][1]
        pq, seen = [], {}
        for s in "rltb":
            p = port(u, s)
            if free(p):
                d = (1, 0) if s == "r" else (-1, 0) if s == "l" else (0, -1) if s == "t" else (0, 1)
                heapq.heappush(pq, (abs(p[0] - tx) * ux + abs(p[1] - ty) * uy, 0.0, p, d, (s, p)))
        found = None
        while pq:
            _, g, p, d, path = heapq.heappop(pq)
            if (p, d) in seen and seen[(p, d)] <= g:
                continue
            seen[(p, d)] = g
            if p in targets:
                found = (path[0], path[1:], targets[p])
                break
            for nd in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                q = (p[0] + nd[0], p[1] + nd[1])
                if not free(q) or nd == (-d[0], -d[1]):
                    continue
                seg = (min(p, q), max(p, q))
                g2 = g + (ux if nd[0] else uy) + (BEND if nd != d else 0) + SHARE * usage.get(seg, 0)
                heapq.heappush(pq, (g2 + abs(q[0] - tx) * ux + abs(q[1] - ty) * uy, g2, q, nd, path + (q,)))
        if not found:
            continue
        src, pts, dst = found
        # Corners only, with the node centres as virtual ends so a straight run out of a port is kept.
        full = [(2 * cells[u][0], 2 * cells[u][1])] + list(pts) + [(tx, ty)]
        corners = [full[0]]
        for a, b, c in zip(full, full[1:], full[2:]):
            if not ((a[0] == b[0] == c[0]) or (a[1] == b[1] == c[1])):
                corners.append(b)
        corners.append(full[-1])
        offs = [[0, 0] for _ in corners]
        for i in range(1, len(corners) - 2):
            a, b = corners[i], corners[i + 1]
            step = (0, 1 if b[1] > a[1] else -1) if a[0] == b[0] else (1 if b[0] > a[0] else -1, 0)
            segs, p = [], a
            while p != b:
                q = (p[0] + step[0], p[1] + step[1])
                segs.append((min(p, q), max(p, q)))
                p = q
            t = max([usage.get(s, 0) for s in segs] + [0])
            track = ((t + 1) // 2) * (1 if t % 2 else -1)
            axis = 0 if a[0] == b[0] else 1
            offs[i][axis] = offs[i + 1][axis] = track
            for s in segs:
                usage[s] = usage.get(s, 0) + 1
        out[k] = {"from": u, "to": v, "src": src, "dst": dst,
                  "pts": [[p[0], p[1], o[0], o[1]] for p, o in zip(corners[1:-1], offs[1:-1])]}
    return [r for r in out if r]


# --------------------------------------------------------------------------- containers and storage
def _containers(graph) -> List[Tuple[str, Dict[str, Any]]]:
    out = [("", graph)]
    for n in _iter_all_nodes(graph["nodes"]):
        if n.get("status") == "super_node":
            out.append((n["id"], n))
    return out


def _read() -> Dict[str, Any]:
    try:
        data = json.loads(LAYOUT_FILE.read_text(encoding="utf-8"))
        if data.get("version") == LAYOUT_VERSION:
            return data
    except (OSError, ValueError):
        pass
    return {"version": LAYOUT_VERSION, "containers": {}}


def compute(graph) -> Dict[str, Any]:
    """Layouts for the root and every subsystem; reuses or warm-starts from .arch/layout.json and saves it."""
    stored = _read()
    old = stored.get("containers", {})
    result: Dict[str, Any] = {}
    for key, c in _containers(graph):
        nodes, edges = _items(c)
        fp = _fingerprint(nodes, edges)
        prev = old.get(key)
        if prev and prev.get("hash") == fp:
            result[key] = prev
            continue
        cells = place(nodes, edges, prev.get("cells") if prev else None)
        result[key] = {"hash": fp, "cells": cells, "routes": route(nodes, edges, cells)}
    LAYOUT_FILE.write_text(json.dumps({"version": LAYOUT_VERSION, "containers": result}, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    return result
