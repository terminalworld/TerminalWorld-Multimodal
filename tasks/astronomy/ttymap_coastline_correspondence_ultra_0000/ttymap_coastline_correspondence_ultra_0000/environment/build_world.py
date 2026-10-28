#!/usr/bin/env python3
"""Bake the fixed Hōrai Sea world into ttymap's on-disk tile cache.

ttymap reads Mapbox Vector Tiles from `{cache_dir}/{z}/{x}-{y}.pbf` through a
synchronous render-thread fast path, so a pre-seeded cache renders with no
network at all. This script writes that cache directly: a minimal MVT v2
encoder plus the eighteen islands of the two charts.

The shapes are the task. Survey islands are drawn as park land with a wood
shoreline; field islands as national-park land with no outline, so the two
charts do not even share a palette. Three field islands carry a patch of
sea drawn over part of their shoreline: the water layer paints after the
land layers, so the patch hides the coast beneath it exactly as the
scenario's occlusion sector says it does, and this script asserts that.
"""


from __future__ import annotations

import math
from pathlib import Path
import struct
import sys

import scenario


EXTENT = 4096
MAX_TILE_ZOOM = 14            # base_zoom() clamps here; higher zooms overzoom
EMPTY_FILL_MAX_ZOOM = 9       # region-wide blank coverage, so panning never
                              # reaches for the network inside the basin
REGION_LON_SPANS = ((148.0, 180.0),)
REGION_LAT = (4.0, 54.0)
COAST_VERTICES = 96

OCCLUSION_VERTICES = 64



# ── minimal MVT v2 encoder ─────────────────────────────────────────────


def _uvarint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(out)


def _key(field: int, wire: int) -> bytes:
    return _uvarint((field << 3) | wire)


def _delimited(field: int, payload: bytes) -> bytes:
    return _key(field, 2) + _uvarint(len(payload)) + payload


def _varint_field(field: int, value: int) -> bytes:
    return _key(field, 0) + _uvarint(value)


def _zigzag(value: int) -> int:
    return ((value << 1) ^ (value >> 31)) & 0xFFFFFFFF


def _command(command: int, count: int) -> int:
    return (count << 3) | command


def _geometry_point(points: list[tuple[int, int]]) -> list[int]:
    stream = [_command(1, len(points))]
    cx = cy = 0
    for x, y in points:
        stream += [_zigzag(x - cx), _zigzag(y - cy)]
        cx, cy = x, y
    return stream


def _geometry_line(points: list[tuple[int, int]]) -> list[int]:
    stream = [_command(1, 1), _zigzag(points[0][0]), _zigzag(points[0][1])]
    cx, cy = points[0]
    stream.append(_command(2, len(points) - 1))
    for x, y in points[1:]:
        stream += [_zigzag(x - cx), _zigzag(y - cy)]
        cx, cy = x, y
    return stream


def _geometry_polygon(ring: list[tuple[int, int]]) -> list[int]:
    if ring[0] == ring[-1]:
        ring = ring[:-1]
    stream = [_command(1, 1), _zigzag(ring[0][0]), _zigzag(ring[0][1])]
    cx, cy = ring[0]
    stream.append(_command(2, len(ring) - 1))
    for x, y in ring[1:]:
        stream += [_zigzag(x - cx), _zigzag(y - cy)]
        cx, cy = x, y
    stream.append(_command(7, 1))
    return stream


def _encode_value(value) -> bytes:
    if isinstance(value, bool):
        return _varint_field(7, 1 if value else 0)
    if isinstance(value, str):
        return _delimited(1, value.encode("utf-8"))
    if isinstance(value, int):
        return _varint_field(5, value)
    if isinstance(value, float):
        return _key(3, 1) + struct.pack("<d", value)
    raise TypeError(type(value))


def encode_layer(name: str, features: list[tuple[int, list, dict]]) -> bytes:
    keys: list[str] = []
    key_index: dict[str, int] = {}
    values: list = []
    value_index: dict[tuple[str, object], int] = {}
    body = b""
    builders = {1: _geometry_point, 2: _geometry_line, 3: _geometry_polygon}
    for geom_type, coords, props in features:
        tags: list[int] = []
        for prop_key, prop_value in props.items():
            if prop_key not in key_index:
                key_index[prop_key] = len(keys)
                keys.append(prop_key)
            slot = (type(prop_value).__name__, prop_value)
            if slot not in value_index:
                value_index[slot] = len(values)
                values.append(prop_value)
            tags += [key_index[prop_key], value_index[slot]]
        stream = builders[geom_type](coords)
        feature = _varint_field(1, 0)
        feature += _delimited(2, b"".join(_uvarint(t) for t in tags))
        feature += _varint_field(3, geom_type)
        feature += _delimited(4, b"".join(_uvarint(v) for v in stream))
        body += _delimited(2, feature)
    out = _delimited(1, name.encode("utf-8")) + body
    out += b"".join(_delimited(3, k.encode("utf-8")) for k in keys)
    out += b"".join(_delimited(4, _encode_value(v)) for v in values)
    out += _varint_field(5, EXTENT) + _varint_field(15, 2)
    return out


def encode_tile(layers: dict[str, list]) -> bytes:
    return b"".join(
        _delimited(3, encode_layer(name, feats))
        for name, feats in layers.items()
        if feats
    )


# ── Web Mercator tile math ─────────────────────────────────────────────


def world_xy(lon: float, lat: float, zoom: int) -> tuple[float, float]:
    """(lon, lat) to fractional tile coordinates at `zoom`."""
    scale = float(1 << zoom)
    x = (lon + 180.0) / 360.0 * scale
    radians = math.radians(max(-85.0511, min(85.0511, lat)))
    y = (
        (1.0 - math.log(math.tan(radians) + 1.0 / math.cos(radians)) / math.pi)
        / 2.0
        * scale
    )
    return x, y


def to_tile_local_exact(
    lon: float, lat: float, zoom: int, tile_x: int, tile_y: int
) -> tuple[float, float]:
    """Tile-local coordinates, unrounded: clipping needs the precision."""
    x, y = world_xy(lon, lat, zoom)
    return ((x - tile_x) * EXTENT, (y - tile_y) * EXTENT)


# ── island geometry ────────────────────────────────────────────────────


def km_to_degrees(km: float, lat: float) -> tuple[float, float]:
    """(dlon, dlat) spans for a `km` offset at `lat`."""
    dlat = km / 110.574
    dlon = km / (111.320 * math.cos(math.radians(lat)))
    return dlon, dlat


def signed_area(ring: list[tuple[float, float]]) -> float:
    """Shoelace area. Sign is the winding, in whatever space is passed."""
    points = ring[:-1] if ring and ring[0] == ring[-1] else ring
    total = 0.0
    for index in range(len(points)):
        x1, y1 = points[index]
        x2, y2 = points[(index + 1) % len(points)]
        total += x1 * y2 - x2 * y1
    return total / 2.0


def orient_exterior(ring: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Wind a lon/lat ring so it is an MVT exterior ring.

    MVT tile space is Y-down and the renderer classifies a ring by its
    signed area: clockwise (positive) is the exterior, counter-clockwise
    (negative) is a hole. Latitude increases northward while tile Y
    increases southward, so evaluating the shoelace in (lon, -lat) gives
    exactly the sign the renderer will compute. A ring that comes out
    negative is silently treated as a hole and never filled.
    """
    flipped = [(lon, -lat) for lon, lat in ring]
    return ring if signed_area(flipped) > 0 else list(reversed(ring))

def bounds(coords: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return min(lons), min(lats), max(lons), max(lats)
# ── tile clipping ──────────────────────────────────────────────────────

# Real MVT encoders clip each feature to its own tile plus a small buffer.
# Without that every tile an island touches carries the whole island, and at
# high zoom, where one island spans dozens of tiles, the renderer spends its
# whole 100 ms draw budget rasterising the same oversized polygon once per
# tile and silently drops everything after it.
CLIP_LOW = -256.0
CLIP_HIGH = EXTENT + 256.0


def _inside(point: tuple[float, float], edge: int) -> bool:
    x, y = point
    if edge == 0:
        return x >= CLIP_LOW
    if edge == 1:
        return x <= CLIP_HIGH
    if edge == 2:
        return y >= CLIP_LOW
    return y <= CLIP_HIGH


def _crossing(
    a: tuple[float, float], b: tuple[float, float], edge: int
) -> tuple[float, float]:
    (x1, y1), (x2, y2) = a, b
    if edge in (0, 1):
        bound = CLIP_LOW if edge == 0 else CLIP_HIGH
        t = (bound - x1) / (x2 - x1)
        return (bound, y1 + t * (y2 - y1))
    bound = CLIP_LOW if edge == 2 else CLIP_HIGH
    t = (bound - y1) / (y2 - y1)
    return (x1 + t * (x2 - x1), bound)


def clip_ring(ring: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Sutherland-Hodgman against the buffered tile square."""
    out = list(ring)
    if out and out[0] == out[-1]:
        out = out[:-1]
    for edge in range(4):
        if not out:
            return []
        source, out = out, []
        previous = source[-1]
        for current in source:
            if _inside(current, edge):
                if not _inside(previous, edge):
                    out.append(_crossing(previous, current, edge))
                out.append(current)
            elif _inside(previous, edge):
                out.append(_crossing(previous, current, edge))
            previous = current
    return out


def _clip_segment(
    a: tuple[float, float], b: tuple[float, float]
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Liang-Barsky. `None` when the segment misses the square entirely."""
    x1, y1 = a
    x2, y2 = b
    dx, dy = x2 - x1, y2 - y1
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x1 - CLIP_LOW),
        (dx, CLIP_HIGH - x1),
        (-dy, y1 - CLIP_LOW),
        (dy, CLIP_HIGH - y1),
    ):
        if p == 0:
            if q < 0:
                return None
            continue
        t = q / p
        if p < 0:
            if t > t1:
                return None
            t0 = max(t0, t)
        else:
            if t < t0:
                return None
            t1 = min(t1, t)
    if t0 > t1:
        return None
    return (
        (x1 + t0 * dx, y1 + t0 * dy),
        (x1 + t1 * dx, y1 + t1 * dy),
    )


def clip_line(points: list[tuple[float, float]]) -> list[list[tuple[float, float]]]:
    """Split a polyline into the runs that survive the buffered square."""
    parts: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    for index in range(len(points) - 1):
        piece = _clip_segment(points[index], points[index + 1])
        if piece is None:
            if len(current) >= 2:
                parts.append(current)
            current = []
            continue
        start, end = piece
        if not current:
            current = [start, end]
        elif current[-1] == start:
            current.append(end)
        else:
            if len(current) >= 2:
                parts.append(current)
            current = [start, end]
    if len(current) >= 2:
        parts.append(current)
    return parts


def clip_feature(
    geom_type: int, local: list[tuple[float, float]]
) -> list[list[tuple[int, int]]]:
    """Clip one feature's tile-local geometry; returns 0..N drawable parts."""
    if geom_type == 1:
        return [
            [(int(round(x)), int(round(y)))]
            for x, y in local
            if CLIP_LOW <= x <= CLIP_HIGH and CLIP_LOW <= y <= CLIP_HIGH
        ]
    if geom_type == 2:
        return [
            [(int(round(x)), int(round(y))) for x, y in part]
            for part in clip_line(local)
        ]
    ring = clip_ring(local)
    if len(ring) < 3 or abs(signed_area(ring)) < 1.0:
        return []
    return [[(int(round(x)), int(round(y))) for x, y in ring]]

# ── island geometry ────────────────────────────────────────────────────


def radius_at(island: dict, theta: float) -> float:
    """Shoreline radius (km) at drawn angle `theta` (anticlockwise from
    east), applying the island's mirror and rotation the same way
    scenario.radial_profile does, so the two agree angle for angle."""
    inner = theta - math.radians(island["rotation"])
    if island["mirror"]:
        inner = -inner
    value = 1.0
    for order, amplitude, phase in island["harmonics"]:
        value += amplitude * math.sin(order * inner + phase)
    return value * island["radius_km"]


def point_at(island: dict, theta: float, radius_km: float) -> tuple[float, float]:
    dlon, dlat = km_to_degrees(radius_km, island["lat"])
    return (island["lon"] + dlon * math.cos(theta), island["lat"] + dlat * math.sin(theta))


def coastline(island: dict) -> list[tuple[float, float]]:
    ring: list[tuple[float, float]] = []
    for step in range(COAST_VERTICES):
        theta = 2.0 * math.pi * step / COAST_VERTICES
        ring.append(point_at(island, theta, radius_at(island, theta)))
    ring = orient_exterior(ring)
    ring.append(ring[0])
    return ring


def sea_patch(island: dict) -> tuple[tuple[float, float], float] | None:
    """(centre lon/lat, radius km) of the disc of sea drawn over the
    shoreline, or None. The disc is the one scenario.sea_patch_km defines,
    so the hidden angles the scenario computes are the ones drawn."""
    patch = scenario.sea_patch_km(island)
    if patch is None:
        return None
    (east_km, north_km), radius = patch
    dlon, dlat = km_to_degrees(1.0, island["lat"])
    centre = (island["lon"] + east_km * dlon, island["lat"] + north_km * dlat)
    return centre, radius


def sea_patch_ring(island: dict) -> list[tuple[float, float]]:
    patch = sea_patch(island)
    if patch is None:
        return []
    (lon, lat), radius = patch
    ring = []
    for step in range(OCCLUSION_VERTICES):
        theta = 2.0 * math.pi * step / OCCLUSION_VERTICES
        dlon, dlat = km_to_degrees(radius, lat)
        ring.append((lon + dlon * math.cos(theta), lat + dlat * math.sin(theta)))
    ring = orient_exterior(ring)
    ring.append(ring[0])
    return ring


def island_features(island: dict) -> list[tuple[str, int, list, dict]]:
    ring = coastline(island)
    if island["chart"] == "survey":
        out = [
            ("landuse", 3, ring, {"class": "park"}),
            ("landuse", 2, ring, {"class": "wood"}),
        ]
    else:
        out = [("landuse_overlay", 3, ring, {"class": "national_park"})]
    patch = sea_patch_ring(island)
    if patch:
        out.append(("water", 3, patch, {}))
    return out


# ── tile baking ────────────────────────────────────────────────────────


def bake(cache_dir: Path, islands: list[dict]) -> tuple[int, int]:
    features: list[tuple[str, int, list, dict, tuple]] = []
    for island in islands:
        for layer, geom_type, coords, props in island_features(island):
            features.append((layer, geom_type, coords, props, bounds(coords)))

    written = 0
    for zoom in range(0, MAX_TILE_ZOOM + 1):
        tiles: dict[tuple[int, int], dict[str, list]] = {}
        for layer, geom_type, coords, props, box in features:
            min_lon, min_lat, max_lon, max_lat = box
            x0, y0 = world_xy(min_lon, max_lat, zoom)
            x1, y1 = world_xy(max_lon, min_lat, zoom)
            limit = (1 << zoom) - 1
            for tile_x in range(
                max(0, int(math.floor(x0)) - 1), min(limit, int(math.floor(x1)) + 1) + 1
            ):
                for tile_y in range(
                    max(0, int(math.floor(y0)) - 1),
                    min(limit, int(math.floor(y1)) + 1) + 1,
                ):
                    local = [
                        to_tile_local_exact(lon, lat, zoom, tile_x, tile_y)
                        for lon, lat in coords
                    ]
                    for part in clip_feature(geom_type, local):
                        tiles.setdefault((tile_x, tile_y), {}).setdefault(
                            layer, []
                        ).append((geom_type, part, props))
        for (tile_x, tile_y), layers in tiles.items():
            target = cache_dir / str(zoom) / f"{tile_x}-{tile_y}.pbf"
            target.parent.mkdir(parents=True, exist_ok=True)
            ordered = {
                name: layers[name]
                for name in ("landuse_overlay", "landuse", "water")
                if name in layers
            }
            target.write_bytes(encode_tile(ordered))
            written += 1

    blanks = 0
    for zoom in range(0, EMPTY_FILL_MAX_ZOOM + 1):
        limit = (1 << zoom) - 1
        _, top = world_xy(0.0, REGION_LAT[1], zoom)
        _, bottom = world_xy(0.0, REGION_LAT[0], zoom)
        for lon_min, lon_max in REGION_LON_SPANS:
            left, _ = world_xy(lon_min, 0.0, zoom)
            right, _ = world_xy(lon_max, 0.0, zoom)
            for tile_x in range(
                max(0, int(left)), min(limit, int(math.ceil(right))) + 1
            ):
                for tile_y in range(
                    max(0, int(top)), min(limit, int(math.ceil(bottom))) + 1
                ):
                    target = cache_dir / str(zoom) / f"{tile_x}-{tile_y}.pbf"
                    if target.exists():
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"")
                    blanks += 1
    return written, blanks


# ── self-validation ────────────────────────────────────────────────────


def validate(islands: list[dict]) -> None:
    for island in islands:
        for layer, geom_type, coords, _ in island_features(island):
            if geom_type != 3:
                continue
            local = [to_tile_local_exact(lon, lat, 12, 0, 0) for lon, lat in coords]
            if signed_area(local) <= 0:
                raise SystemExit(
                    f"{island['code']} {layer} polygon is wound as a hole; "
                    "MVT exteriors must be clockwise in Y-down tile space"
                )
        min_lon, min_lat, max_lon, max_lat = bounds(coastline(island))
        if min_lon < -180.0 or max_lon > 180.0:
            raise SystemExit(f"{island['code']} crosses the antimeridian")
        if not (REGION_LAT[0] < min_lat and max_lat < REGION_LAT[1]):
            raise SystemExit(f"{island['code']} reaches outside the seeded box")
        if not (REGION_LON_SPANS[0][0] < min_lon and max_lon < REGION_LON_SPANS[0][1]):
            raise SystemExit(f"{island['code']} reaches outside the seeded box")

    # The drawn sea patch must hide exactly the shoreline the scenario's
    # visibility mask says is hidden: same disc, same angles.
    for island in islands:
        patch = sea_patch(island)
        if patch is None:
            continue
        (plon, plat), pradius = patch
        mask = scenario.visible_mask(island)
        disagreements = 0
        for index, visible in enumerate(mask):
            theta = 2.0 * math.pi * index / len(mask)
            lon, lat = point_at(island, theta, radius_at(island, theta))
            covered = scenario.haversine_km((lon, lat), (plon, plat)) <= pradius
            disagreements += covered == visible
        if disagreements > len(mask) * 0.02:
            raise SystemExit(
                f"{island['code']}: the drawn sea patch and the scenario's "
                f"visibility mask disagree at {disagreements} angles"
            )


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: build_world.py CACHE_DIRECTORY")
    cache_dir = Path(sys.argv[1])
    cache_dir.mkdir(parents=True, exist_ok=True)
    islands = scenario.build_islands()
    validate(islands)
    written, blanks = bake(cache_dir, islands)
    print(f"content tiles: {written}")
    print(f"blank tiles:   {blanks}")
    print(f"total tiles:   {written + blanks}")


if __name__ == "__main__":
    main()
