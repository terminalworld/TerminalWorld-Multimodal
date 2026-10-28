"""Exact triangle meshes of a vcad construction tree of axis-aligned boxes and
axis-aligned cylinders, without the geometry kernel's booleans.

The vcad kernel drops faces, leaves tool walls hanging outside the part, or
fills holes when it evaluates trees like this one (the result depends on the
order of operations), so the reference and its sections are meshed here and
handed to the editor as ``ImportedMesh`` nodes.

The solid is evaluated exactly along lines: every box and cylinder meets a
line in at most one interval, and the tree's unions, differences and
intersections combine those intervals.  Every planar face of the solid lies
in a plane that holds a face of some box, an end of some cylinder or a
bound of the clipping region; in each such plane the face is the set where
the solid is present on one side and absent on the other, built from strips
CAP_STRIP_MM wide.  Every cylinder wall is split into facets and, along the
axis, at every plane where anything starts or stops; a piece is kept where
the solid is present on one side of it only.  Faces lying on a clipping
plane where the unclipped solid goes on are returned separately, as the
cut face of a section.
"""

from __future__ import annotations

import math

AXES = "xyz"
STRIP_MM = 0.25
FACETS = 96
EPS = 0.01
BIG = 1.0e4


def _rotate(p, angles):
    ax, ay, az = (math.radians(angles[a]) for a in AXES)
    c, s = math.cos(az), math.sin(az)
    p = (c * p[0] - s * p[1], s * p[0] + c * p[1], p[2])
    c, s = math.cos(ay), math.sin(ay)
    p = (c * p[0] + s * p[2], p[1], -s * p[0] + c * p[2])
    c, s = math.cos(ax), math.sin(ax)
    return (p[0], c * p[1] - s * p[2], s * p[1] + c * p[2])


def world_tree(nodes: dict, node: int, transform=None):
    """The construction tree with every leaf placed in world coordinates:
    ("box", bounds), ("cyl", axis, centre, radius, (lo, hi)) or
    ("op", kind, left, right)."""
    if transform is None:
        transform = lambda p: p  # noqa: E731
    op = nodes[str(node)]["op"]
    kind = op["type"]
    if kind == "Translate":
        o = op["offset"]
        return world_tree(nodes, op["child"],
                          lambda p, t=transform: t((p[0] + o["x"], p[1] + o["y"], p[2] + o["z"])))
    if kind == "Rotate":
        angles = op["angles"]
        return world_tree(nodes, op["child"], lambda p, t=transform: t(_rotate(p, angles)))
    if kind in ("Union", "Difference", "Intersection"):
        return ("op", kind, world_tree(nodes, op["left"], transform),
                world_tree(nodes, op["right"], transform))
    if kind == "Cube":
        s = op["size"]
        corners = [transform((x, y, z)) for x in (0, s["x"]) for y in (0, s["y"]) for z in (0, s["z"])]
        return ("box", tuple((round(min(c[i] for c in corners), 6), round(max(c[i] for c in corners), 6))
                             for i in range(3)))
    if kind == "Cylinder":
        r, h = op["radius"], op["height"]
        base, top = transform((0.0, 0.0, 0.0)), transform((0.0, 0.0, h))
        axis = max(range(3), key=lambda i: abs(top[i] - base[i]))
        if any(abs(top[i] - base[i]) > 1e-6 for i in range(3) if i != axis):
            raise ValueError("only axis-aligned cylinders are supported")
        centre = tuple(round(base[i], 6) for i in range(3))
        rng = (round(min(base[axis], top[axis]), 6), round(max(base[axis], top[axis]), 6))
        return ("cyl", axis, centre, float(r), rng)
    raise ValueError(f"unsupported node type {kind}")


def leaves(tree):
    if tree[0] == "op":
        return leaves(tree[2]) + leaves(tree[3])
    return [tree]


def _merge(ivs):
    out = []
    for lo, hi in sorted(ivs):
        if hi <= lo:
            continue
        if out and lo <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def _subtract(a, b):
    out = []
    for lo, hi in a:
        pieces = [(lo, hi)]
        for blo, bhi in b:
            nxt = []
            for plo, phi in pieces:
                if bhi <= plo or blo >= phi:
                    nxt.append((plo, phi))
                    continue
                if blo > plo:
                    nxt.append((plo, blo))
                if bhi < phi:
                    nxt.append((bhi, phi))
            pieces = nxt
        out += pieces
    return _merge(out)


def _intersect(a, b):
    out = []
    for lo, hi in a:
        for blo, bhi in b:
            if min(hi, bhi) > max(lo, blo):
                out.append((max(lo, blo), min(hi, bhi)))
    return _merge(out)


def line_intervals(tree, fixed: dict, ui: int) -> list:
    """Where the solid meets the line whose other two coordinates are
    `fixed` (axis index -> value), as intervals along axis `ui`."""
    tag = tree[0]
    if tag == "op":
        a = line_intervals(tree[2], fixed, ui)
        if tree[1] == "Difference" and not a:
            return []
        b = line_intervals(tree[3], fixed, ui)
        if tree[1] == "Union":
            return _merge(a + b)
        if tree[1] == "Difference":
            return _subtract(a, b)
        return _intersect(a, b)
    if tag == "box":
        b = tree[1]
        if all(b[i][0] < v < b[i][1] for i, v in fixed.items()):
            return [b[ui]]
        return []
    _, axis, centre, r, rng = tree
    if axis == ui:
        dist2 = sum((v - centre[i]) ** 2 for i, v in fixed.items())
        return [rng] if dist2 < r * r else []
    if not rng[0] < fixed[axis] < rng[1]:
        return []
    other = [i for i in fixed if i != axis][0]
    dv = fixed[other] - centre[other]
    if abs(dv) >= r:
        return []
    w = math.sqrt(r * r - dv * dv)
    return [(centre[ui] - w, centre[ui] + w)]


def point_in(tree, p) -> bool:
    tag = tree[0]
    if tag == "op":
        if tree[1] == "Union":
            return point_in(tree[2], p) or point_in(tree[3], p)
        if tree[1] == "Difference":
            return point_in(tree[2], p) and not point_in(tree[3], p)
        return point_in(tree[2], p) and point_in(tree[3], p)
    if tag == "box":
        return all(lo < p[i] < hi for i, (lo, hi) in enumerate(tree[1]))
    _, axis, centre, r, rng = tree
    if not rng[0] < p[axis] < rng[1]:
        return False
    return sum((p[i] - centre[i]) ** 2 for i in range(3) if i != axis) < r * r


def _in_region(region, p) -> bool:
    return all(lo < p[i] < hi for i, (lo, hi) in enumerate(region))


def _tri_normal(t):
    e1 = [t[1][i] - t[0][i] for i in range(3)]
    e2 = [t[2][i] - t[0][i] for i in range(3)]
    return (e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0])


def _clip_poly(poly, region):
    """Clip a planar polygon (list of points) to an axis-aligned box."""
    for i, (lo, hi) in enumerate(region):
        for bound, keep_below in ((hi, True), (lo, False)):
            if abs(bound) >= BIG:
                continue
            out = []
            n = len(poly)
            for k in range(n):
                p, q = poly[k], poly[(k + 1) % n]
                dp = (p[i] - bound) if keep_below else (bound - p[i])
                dq = (q[i] - bound) if keep_below else (bound - q[i])
                if dp <= 0:
                    out.append(p)
                if (dp < 0 < dq) or (dq < 0 < dp):
                    t = dp / (dp - dq)
                    out.append(tuple(p[j] + t * (q[j] - p[j]) for j in range(3)))
            poly = out
            if len(poly) < 3:
                return []
    return poly


def mesh(tree, region=None):
    """Triangles of the solid's surface clipped to `region` (an axis-aligned
    box, default unbounded).  Returns (surface, cut): the faces of the
    clipped solid, split into those lying on a region bound where the
    unclipped solid continues (the cut face) and all others.  Triangles are
    wound counter-clockwise seen from outside."""
    region = tuple(region) if region else ((-BIG, BIG),) * 3
    lv = leaves(tree)
    planes = {i: set() for i in range(3)}
    for leaf in lv:
        if leaf[0] == "box":
            for i in range(3):
                planes[i].update(leaf[1][i])
        else:
            planes[leaf[1]].update(leaf[4])
    for i in range(3):
        planes[i].update(b for b in region[i] if abs(b) < BIG)
    # the part's extent, so strips stay finite
    extent = []
    for i in range(3):
        lo = min(min(leaf[1][i][0] for leaf in lv if leaf[0] == "box"), region[i][0])
        hi = max(max(leaf[1][i][1] for leaf in lv if leaf[0] == "box"), region[i][1])
        extent.append((max(lo, region[i][0]), min(hi, region[i][1])))

    def solid_iv(fixed, ui):
        iv = line_intervals(tree, fixed, ui)
        iv = _intersect(iv, [region[ui]])
        if not all(region[i][0] < v < region[i][1] for i, v in fixed.items()):
            return []
        return iv

    surface, cut = [], []
    for ai in range(3):
        ui, vi = [i for i in range(3) if i != ai]
        vbreaks = set(planes[vi])
        for leaf in lv:
            if leaf[0] == "cyl" and leaf[1] != vi:
                c, r = leaf[2][vi], leaf[3]
                vbreaks.update((c - r, c + r))
        vbreaks = sorted(b for b in vbreaks if extent[vi][0] <= b <= extent[vi][1])
        for c in sorted(planes[ai]):
            if not extent[ai][0] <= c <= extent[ai][1]:
                continue
            # circles in this plane: cylinders along ai that reach it
            bands = [(leaf[2][vi] - leaf[3], leaf[2][vi] + leaf[3]) for leaf in lv
                     if leaf[0] == "cyl" and leaf[1] == ai
                     and leaf[4][0] - EPS <= c <= leaf[4][1] + EPS]
            for v0, v1 in zip(vbreaks, vbreaks[1:]):
                curved = any(max(v0, lo) < min(v1, hi) for lo, hi in bands)
                n = max(1, int(math.ceil((v1 - v0) / STRIP_MM - 1e-9))) if curved else 1
                for k in range(n):
                    a = v0 + (v1 - v0) * k / n
                    b = v0 + (v1 - v0) * (k + 1) / n
                    ends = []
                    for v in (a + 1e-7, b - 1e-7, (a + b) / 2):
                        below = solid_iv({ai: c - EPS, vi: v}, ui)
                        above = solid_iv({ai: c + EPS, vi: v}, ui)
                        full_above = line_intervals(tree, {ai: c + EPS, vi: v}, ui)
                        full_below = line_intervals(tree, {ai: c - EPS, vi: v}, ui)
                        up = _subtract(below, above)      # faces looking +ai
                        down = _subtract(above, below)    # faces looking -ai
                        ends.append({
                            ("up", "cut"): _intersect(up, full_above),
                            ("up", "surface"): _subtract(up, full_above),
                            ("down", "cut"): _intersect(down, full_below),
                            ("down", "surface"): _subtract(down, full_below),
                        })
                    for key in ends[0]:
                        ia, ib = ends[0][key], ends[1][key]
                        if len(ia) != len(ib):
                            ia = ib = ends[2][key]
                        for (u0, u1), (w0, w1) in zip(ia, ib):
                            def pt(u, v):
                                p = [0.0, 0.0, 0.0]
                                p[ai], p[ui], p[vi] = c, u, v
                                return tuple(p)
                            quad = [pt(u0, a), pt(u1, a), pt(w1, b), pt(w0, b)]
                            tris = [(quad[0], quad[1], quad[2]), (quad[0], quad[2], quad[3])]
                            want = 1.0 if key[0] == "up" else -1.0
                            out = cut if key[1] == "cut" else surface
                            for t in tris:
                                nrm = _tri_normal(t)
                                if abs(nrm[ai]) < 1e-12:
                                    continue
                                out.append(t if nrm[ai] * want > 0 else (t[0], t[2], t[1]))
    # cylinder walls
    for leaf in lv:
        if leaf[0] != "cyl":
            continue
        _, axis, centre, r, rng = leaf
        ui, vi = [i for i in range(3) if i != axis]
        breaks = sorted(b for b in planes[axis] if rng[0] <= b <= rng[1])
        breaks = sorted(set(breaks) | {rng[0], rng[1]})
        for k in range(FACETS):
            t0 = 2 * math.pi * k / FACETS
            t1 = 2 * math.pi * (k + 1) / FACETS
            tm = (t0 + t1) / 2
            for s0, s1 in zip(breaks, breaks[1:]):
                if s1 - s0 < 1e-9:
                    continue

                def pt(t, s):
                    p = [0.0, 0.0, 0.0]
                    p[axis] = s
                    p[ui] = centre[ui] + r * math.cos(t)
                    p[vi] = centre[vi] + r * math.sin(t)
                    return tuple(p)
                mid = [0.0, 0.0, 0.0]
                mid[axis] = (s0 + s1) / 2
                rm = r * math.cos(math.pi / FACETS)
                po = list(mid)
                pi_ = list(mid)
                po[ui] = centre[ui] + (rm + 0.05) * math.cos(tm)
                po[vi] = centre[vi] + (rm + 0.05) * math.sin(tm)
                pi_[ui] = centre[ui] + (rm - 0.05) * math.cos(tm)
                pi_[vi] = centre[vi] + (rm - 0.05) * math.sin(tm)
                o = point_in(tree, po) and _in_region(region, po)
                i_ = point_in(tree, pi_) and _in_region(region, pi_)
                if o == i_:
                    continue
                poly = [pt(t0, s0), pt(t1, s0), pt(t1, s1), pt(t0, s1)]
                poly = _clip_poly(poly, region)
                if len(poly) < 3:
                    continue
                outward = (math.cos(tm), math.sin(tm))
                want = -1.0 if o else 1.0   # material outside the wall: face points inward
                for j in range(1, len(poly) - 1):
                    t = (poly[0], poly[j], poly[j + 1])
                    nrm = _tri_normal(t)
                    d = nrm[ui] * outward[0] + nrm[vi] * outward[1]
                    if abs(d) < 1e-12:
                        continue
                    surface.append(t if d * want > 0 else (t[0], t[2], t[1]))
    return surface, cut


def mesh_node(tris) -> dict:
    """An ImportedMesh op with shared, rounded vertices."""
    index, positions, indices = {}, [], []
    for tri in tris:
        for p in tri:
            key = tuple(round(c, 4) for c in p)
            if key not in index:
                index[key] = len(index)
                positions.extend(key)
            indices.append(index[key])
    return {"type": "ImportedMesh", "positions": positions, "indices": indices}
