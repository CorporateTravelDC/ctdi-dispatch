"""Graph layout computed on the box (graph v3 stage 1, operator 2026-12-19).

The browser no longer runs a force simulation on load. The build places every node here, once, and writes x and y into
graph.json; the viewer only draws. The work is linear in nodes plus edges and fully deterministic: the same graph gives
the same positions on every run, so a note stays where a reader last saw it unless its links change.

How a node is placed:

1. Anchors are the entity hubs and the concepts. Each other node joins the anchor it links to most strongly (edge
   weight, then the anchor with fewer links, as the more specific one, then the anchor id). A node with no anchor link joins the anchor of its
   strongest anchored neighbour (one hop). Anything still unanchored joins a cluster for its layer (its folder).
2. Each anchor and its members form a group. Members sit on a sunflower spiral around the anchor, sorted by folder and
   degree, so notes from one folder sit together.
3. Groups are placed biggest first, in the order of a walk over the anchor-to-anchor links. Each group goes at the
   first free spot on a spiral that starts at the placed anchor it links to most, so linked anchors land side by side
   and no two groups overlap. Layer clusters go last, on the outside.
"""
from __future__ import annotations

import math
from collections import defaultdict

LAYOUT_VERSION = 1
SPACING = 26.0            # world units between neighbouring member nodes
GOLDEN = math.pi * (3.0 - math.sqrt(5.0))
ANCHOR_TYPES = ("hub", "concept")
CELL = 400.0              # collision grid for group placement
GAP = 30.0                # clear space between groups
SEARCH_STEP = 40.0        # spiral step when a spot is taken


def _spiral(count: int, r0: float, spacing: float):
    """Sunflower positions for `count` points starting at radius r0, one `spacing` apart."""
    for k in range(count):
        r = math.sqrt(r0 * r0 + (k + 0.5) * spacing * spacing / math.pi * 1.6)
        a = k * GOLDEN
        yield math.cos(a) * r, math.sin(a) * r


def _group_radius(members: int, r0: float) -> float:
    return math.sqrt(r0 * r0 + members * SPACING * SPACING / math.pi * 1.6) + SPACING


def compute_layout(nodes: list[dict], edges: list[dict], *, layers_off: tuple[str, ...] = ()) -> dict:
    """Write integer x and y into every node in place; return the layout summary for graph meta."""
    ids = [n["id"] for n in nodes]
    by_id = {n["id"]: n for n in nodes}
    deg: dict[str, int] = defaultdict(int)
    nbrs: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for e in edges:
        s, t = e.get("source"), e.get("target")
        if s not in by_id or t not in by_id or s == t:
            continue
        w = float(e.get("weight") or 1)
        deg[s] += 1
        deg[t] += 1
        nbrs[s][t] += w
        nbrs[t][s] += w

    def is_anchor(nid: str) -> bool:
        return by_id[nid].get("type") in ANCHOR_TYPES

    def best_anchor(cands: dict[str, float]):
        if not cands:
            return None
        return min(cands, key=lambda a: (-cands[a], deg[a], a))      # the most specific anchor wins a tie

    anchors = sorted(nid for nid in ids if is_anchor(nid))
    anchor_of: dict[str, str] = {}
    for nid in ids:
        if is_anchor(nid):
            continue
        a = best_anchor({m: w for m, w in nbrs[nid].items() if is_anchor(m)})
        if a:
            anchor_of[nid] = a
    one_hop = 0
    for nid in ids:
        if is_anchor(nid) or nid in anchor_of:
            continue
        cands: dict[str, float] = defaultdict(float)
        for m, w in nbrs[nid].items():
            if m in anchor_of:
                cands[anchor_of[m]] += w
        a = best_anchor(cands)
        if a:
            anchor_of[nid] = a
            one_hop += 1

    members: dict[str, list[str]] = defaultdict(list)
    loose: dict[str, list[str]] = defaultdict(list)
    for nid in ids:
        if is_anchor(nid):
            continue
        if nid in anchor_of:
            members[anchor_of[nid]].append(nid)
        else:
            loose[str(by_id[nid].get("subtype") or by_id[nid].get("type") or "other")].append(nid)

    def member_key(nid: str):
        n = by_id[nid]
        return (str(n.get("type") or ""), str(n.get("subtype") or ""), -deg[nid], nid)

    # group order: a walk over anchor-to-anchor links, starting each time from the biggest group not yet placed
    size = {a: len(members[a]) for a in anchors}
    remaining = sorted(anchors, key=lambda a: (-size[a], -deg[a], a))
    placed_set: set[str] = set()
    order: list[str] = []
    for start in remaining:
        if start in placed_set:
            continue
        stack = [start]
        while stack:
            a = stack.pop()
            if a in placed_set:
                continue
            placed_set.add(a)
            order.append(a)
            nxt = sorted((m for m in nbrs[a] if is_anchor(m) and m not in placed_set),
                         key=lambda m: (size[m], deg[m], m))       # biggest popped first
            stack.extend(nxt)

    groups: list[tuple[str | None, str, list[str]]] = [(a, a, sorted(members[a], key=member_key)) for a in order]
    for layer in sorted(loose, key=lambda k: (-len(loose[k]), k)):
        groups.append((None, f"layer:{layer}", sorted(loose[layer], key=member_key)))

    # place groups biggest-first (the walk order above), each at the first free spot on a spiral that starts at the
    # anchor it links to most strongly among those already placed, so linked anchors land side by side
    centre: dict[str, tuple[float, float]] = {}
    occupied: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)

    def cells(x: float, y: float, r: float):
        for gx in range(math.floor((x - r) / CELL), math.floor((x + r) / CELL) + 1):
            for gy in range(math.floor((y - r) / CELL), math.floor((y + r) / CELL) + 1):
                yield gx, gy

    def free(x: float, y: float, r: float) -> bool:
        for c in cells(x, y, r):
            for ox, oy, orr in occupied[c]:
                if (x - ox) ** 2 + (y - oy) ** 2 < (r + orr + GAP) ** 2:
                    return False
        return True

    group_count = 0
    for anchor, key, mem in groups:
        r0 = SPACING * 1.2 if anchor else 0.0
        gr = _group_radius(len(mem), r0)
        near = None
        if anchor:
            linked = {m: w for m, w in nbrs[anchor].items() if m in centre}
            if linked:
                near = centre[min(linked, key=lambda m: (-linked[m], m))]
        bx, by = near or (0.0, 0.0)
        cx, cy = bx, by
        step = 0
        while not free(cx, cy, gr):
            step += 1
            rr = SEARCH_STEP * math.sqrt(step)
            cx, cy = bx + math.cos(step * GOLDEN) * rr, by + math.sin(step * GOLDEN) * rr
        centre[key] = (cx, cy)
        for c in cells(cx, cy, gr):
            occupied[c].append((cx, cy, gr))
        if anchor:
            by_id[anchor]["x"], by_id[anchor]["y"] = round(cx), round(cy)
        for nid, (dx, dy) in zip(mem, _spiral(len(mem), r0, SPACING)):
            by_id[nid]["x"], by_id[nid]["y"] = round(cx + dx), round(cy + dy)
        group_count += 1

    xs = [n["x"] for n in nodes] or [0]
    ys = [n["y"] for n in nodes] or [0]
    return {
        "version": LAYOUT_VERSION,
        "computed_on": "box",
        "anchors": len(anchors),
        "groups": group_count,
        "anchored_direct": len(anchor_of) - one_hop,
        "anchored_one_hop": one_hop,
        "layer_clusters": len(loose),
        "unanchored": sum(len(v) for v in loose.values()),
        "bounds": [min(xs), min(ys), max(xs), max(ys)],
        "layers_off": sorted(layers_off),
    }
