"""Shared helpers for importers."""
from __future__ import annotations

import math
from pathlib import Path

from pyproj import CRS, Transformer


def normalize_layer(value: str | None, fallback: str = "0") -> str:
    name = str(value or "").strip()
    return name or fallback


def layer_from_props(props: dict, fallback: str = "0") -> str:
    # Map layer, name or type (case-insensitive, first one found) to layer.
    lower = {str(k).lower(): k for k in (props or {}).keys()}
    for key in ("layer", "name", "type"):
        if key in lower:
            val = props.get(lower[key])
            if val is not None and str(val).strip():
                return str(val).strip()
    return fallback


def text_from_props(props: dict) -> str | None:
    lower = {str(k).lower(): k for k in (props or {}).keys()}
    for key in ("text", "name", "label", "ref", "id"):
        if key in lower:
            val = props.get(lower[key])
            if val is not None and str(val).strip():
                return str(val).strip()
    return None


def make_transformer(epsg: int | None, coordinate_mode: str):
    mode = (coordinate_mode or "epsg").lower()
    if mode not in ("epsg", "indoor"):
        raise ValueError("coordinate_mode must be 'epsg' or 'indoor'")
    if mode == "epsg":
        if epsg is None:
            raise ValueError("EPSG code is required for real-world (EPSG) mode.")
        src = CRS.from_epsg(int(epsg))
        transformer = Transformer.from_crs(src, "EPSG:4326", always_xy=True)
        return mode, transformer, int(epsg)
    return mode, None, None


def apply_transform(x: float, y: float, unit_scale: float, offset_x: float, offset_y: float,
                    rotation_deg: float, rot_cx: float, rot_cy: float) -> tuple[float, float]:
    sx = x * unit_scale + offset_x
    sy = y * unit_scale + offset_y
    if rotation_deg:
        a = math.radians(rotation_deg)
        cos_a = math.cos(a)
        sin_a = math.sin(a)
        dx = sx - rot_cx
        dy = sy - rot_cy
        sx = rot_cx + dx * cos_a - dy * sin_a
        sy = rot_cy + dx * sin_a + dy * cos_a
    return sx, sy


def project_xy(x: float, y: float, *, mode: str, transformer, unit_scale: float,
               offset_x: float, offset_y: float, rotation_deg: float,
               rot_cx: float, rot_cy: float, source_is_wgs84: bool = False):
    if mode == "indoor":
        return apply_transform(x, y, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
    # EPSG mode
    sx = x * unit_scale + offset_x
    sy = y * unit_scale + offset_y
    if rotation_deg:
        sx, sy = apply_transform(x, y, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
    if source_is_wgs84:
        return sx, sy
    return transformer.transform(sx, sy)


def point_in_ring(point: list[float], ring: list[list[float]]) -> bool:
    # Ray casting. ring is [[x,y], ...]
    x, y = point[0], point[1]
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        intersects = ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi)
        if intersects:
            inside = not inside
        j = i
    return inside


def point_in_polygon(point: list[float], coords: list) -> bool:
    # coords: [ring, ...]
    if not coords:
        return False
    if not point_in_ring(point, coords[0]):
        return False
    # holes
    for hole in coords[1:]:
        if point_in_ring(point, hole):
            return False
    return True


def build_collection(features: list[dict], *, epsg, coordinate_mode: str, rotation_deg: float,
                     source_epsg=None, skipped: dict | None = None) -> dict:
    layers: dict[str, dict] = {}
    minx = miny = math.inf
    maxx = maxy = -math.inf
    for f in features:
        props = f.get("properties") or {}
        layer = normalize_layer(props.get("layer"), "0")
        props["layer"] = layer
        f["properties"] = props
        info = layers.setdefault(layer, {"name": layer, "color": props.get("color", "#3388ff"), "count": 0})
        if not info.get("color") and props.get("color"):
            info["color"] = props["color"]
        info["count"] += 1
        for px, py in iter_points(f.get("geometry") or {}):
            if not (math.isfinite(px) and math.isfinite(py)):
                continue
            minx, maxx = min(minx, px), max(maxx, px)
            miny, maxy = min(miny, py), max(maxy, py)

    if not features:
        raise ValueError("No supported geometry found in the file.")

    bounds = [minx, miny, maxx, maxy]
    mode = (coordinate_mode or "epsg").lower()
    if mode == "epsg":
        if not (-180 <= minx <= 180 and -90 <= miny <= 90 and -180 <= maxx <= 180 and -90 <= maxy <= 90):
            raise ValueError("Result falls outside valid lon/lat range. Check the EPSG code and unit scale.")

    return {
        "type": "FeatureCollection",
        "features": features,
        "cad": {
            "layers": sorted(layers.values(), key=lambda l: l["name"]),
            "bounds": bounds,
            "feature_count": len(features),
            "skipped": skipped or {},
            "source_epsg": source_epsg if source_epsg is not None else epsg,
            "coordinate_mode": mode,
            "rotation_deg": rotation_deg,
        },
    }


def iter_points(geom: dict):
    t = geom.get("type")
    c = geom.get("coordinates")
    if c is None:
        return
    if t == "Point":
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            yield float(c[0]), float(c[1])
        return
    if t == "LineString":
        for p in c or []:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                yield float(p[0]), float(p[1])
        return
    if t == "Polygon":
        for ring in c or []:
            for p in ring or []:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    yield float(p[0]), float(p[1])
        return
    if t == "MultiLineString":
        for line in c or []:
            for p in line or []:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    yield float(p[0]), float(p[1])
        return
    if t == "MultiPolygon":
        for poly in c or []:
            for ring in poly or []:
                for p in ring or []:
                    if isinstance(p, (list, tuple)) and len(p) >= 2:
                        yield float(p[0]), float(p[1])
        return
    if t == "GeometryCollection":
        for g in geom.get("geometries") or []:
            yield from iter_points(g)
        return
