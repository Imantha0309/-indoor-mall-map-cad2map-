"""Reconstruct room candidates from CAD wall linework.

Rooms are the enclosed faces formed when wall lines are noded and polygonized
(shapely). Candidates are filtered by relative area and aspect ratio, and
rejected when their centre lies inside furniture or hatch geometry. Text found
inside a face becomes the suggested room name. Every room carries a confidence
score and evidence so administrators can review uncertain results.
"""
from __future__ import annotations

MIN_AREA_RATIO = 5e-5      # of the drawing bounding-box area
MAX_AREA_RATIO = 0.5
MAX_ASPECT = 12.0
MIN_POINTS = 4


def _ring_points(ring) -> list[list[float]]:
    out = []
    for p in ring or []:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            try:
                out.append([float(p[0]), float(p[1])])
            except (TypeError, ValueError):
                continue
    return out


def _wall_geometries(features: list[dict], wall_layers: list[str] | None = None):
    """Collect wall linework; falls back to all non-furniture linework.

    Returns (geometries, used_fallback).
    """
    from shapely.geometry import LineString, Polygon

    wanted = {str(n) for n in (wall_layers or [])}
    geoms = []
    for f in features:
        p = f.get("properties") or {}
        layer = str(p.get("layer") or "")
        if wanted:
            if layer not in wanted:
                continue
        elif "WALL" not in layer.upper():
            continue
        g = f.get("geometry") or {}
        gt = g.get("type")
        c = g.get("coordinates")
        try:
            if gt == "LineString":
                if len(c or []) >= 2:
                    geoms.append(LineString(c))
            elif gt == "MultiLineString":
                for part in c or []:
                    if len(part) >= 2:
                        geoms.append(LineString(part))
            elif gt == "Polygon":
                if c:
                    geoms.append(Polygon(c[0]).exterior)
            elif gt == "MultiPolygon":
                for poly in c or []:
                    if poly:
                        geoms.append(Polygon(poly[0]).exterior)
        except Exception:
            continue
    if geoms:
        return geoms, False

    # Fallback: no identifiable wall layer - use all non-furniture, non-text linework.
    for f in features:
        p = f.get("properties") or {}
        if str(p.get("entityClass") or "").lower() in ("furniture", "text"):
            continue
        layer = str(p.get("layer") or "").upper()
        if any(k in layer for k in ("FURNITURE", "MOBILIARIO", "MUEBLE")):
            continue
        g = f.get("geometry") or {}
        if g.get("type") == "LineString" and len(g.get("coordinates") or []) >= 2:
            try:
                geoms.append(LineString(g["coordinates"]))
            except Exception:
                continue
    return geoms, True


def _collect_context(features: list[dict]):
    """Text labels, furniture and hatch polygons used as supporting evidence."""
    from shapely.geometry import Polygon

    texts, furniture, hatches = [], [], []
    for f in features:
        p = f.get("properties") or {}
        g = f.get("geometry") or {}
        gt = g.get("type")
        c = g.get("coordinates")
        cls = str(p.get("entityClass") or "").lower()
        layer = str(p.get("layer") or "").upper()
        if gt == "Point" and isinstance(c, (list, tuple)) and len(c) >= 2:
            txt = str(p.get("text") or p.get("name") or "").strip()
            if txt and (p.get("text") or cls == "text"):
                texts.append(([float(c[0]), float(c[1])], txt))
        elif gt == "Polygon" and c:
            pt = _ring_points(c[0])
            if len(pt) < 3:
                continue
            if cls == "furniture" or "FURNITURE" in layer or "MOBILIARIO" in layer or "MUEBLE" in layer:
                try:
                    furniture.append(Polygon(pt))
                except Exception:
                    pass
            elif p.get("hatch"):
                try:
                    hatches.append(Polygon(pt))
                except Exception:
                    pass
    return texts, furniture, hatches


def _safe_union(polys):
    """Union polygons, repairing invalid CAD geometry instead of failing."""
    from shapely.ops import unary_union

    cleaned = []
    for p in polys or []:
        try:
            cleaned.append(p if p.is_valid else p.buffer(0))
        except Exception:
            continue
    if not cleaned:
        return None
    try:
        return unary_union(cleaned)
    except Exception:
        return None


def _pip(x: float, y: float, ring: list[list[float]]) -> bool:
    inside = False
    n = len(ring)
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[i - 1]
        if (yi > y) != (yj > y):
            if x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
                inside = not inside
    return inside


def reconstruct_footprint(room_rings):
    """Merge reconstructed rooms into a continuous floor footprint.

    Only gaps between adjacent rooms are bridged (buffer open/close); distant
    areas are never connected and no new rooms are created. Returns a shapely
    geometry or None when there is nothing to merge.
    """
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    polys = []
    for ring in room_rings or []:
        try:
            p = Polygon(ring)
            if not p.is_valid:
                p = p.buffer(0)
            if not p.is_empty:
                polys.append(p)
        except Exception:
            continue
    if len(polys) < 2:
        return None
    u = unary_union(polys)
    minx, miny, maxx, maxy = u.bounds
    span = max(maxx - minx, maxy - miny, 1e-9)
    gap = span * 0.01
    bridged = u.buffer(gap, join_style=2).buffer(-gap, join_style=2)
    comps = [p for p in getattr(bridged, "geoms", [bridged])
             if p.area >= max(span * span * 0.001, u.area * 0.02)]
    if not comps:
        return None
    return unary_union(comps)


def detect_rooms(
    features: list[dict],
    wall_layers: list[str] | None = None,
    floor: str = "L1",
    min_area_ratio: float = MIN_AREA_RATIO,
    max_aspect: float = MAX_ASPECT,
) -> list[dict]:
    """Return candidate space features for rooms enclosed by wall linework."""
    from shapely.geometry import Point
    from shapely.ops import polygonize, unary_union

    geoms, fallback = _wall_geometries(features, wall_layers)
    if len(geoms) < 4:
        return []
    merged = unary_union(geoms)
    faces = [poly for poly in polygonize(merged) if not poly.is_empty]
    if not faces:
        return []
    minx, miny, maxx, maxy = merged.bounds
    bbox_area = max(1e-9, (maxx - minx) * (maxy - miny))
    max_area_ratio = 0.35 if fallback else MAX_AREA_RATIO

    texts, furniture, hatches = _collect_context(features)
    furniture_union = _safe_union(furniture)
    hatch_union = _safe_union(hatches)

    out = []
    for poly in faces:
        area = float(poly.area)
        if area < bbox_area * min_area_ratio or area > bbox_area * max_area_ratio:
            continue
        x0, y0, x1, y1 = poly.bounds
        w, h = x1 - x0, y1 - y0
        if min(w, h) <= 0 or max(w, h) / min(w, h) > max_aspect:
            continue
        centroid = poly.centroid
        if furniture_union is not None and furniture_union.contains(Point(centroid.x, centroid.y)):
            continue
        if hatch_union is not None and hatch_union.contains(Point(centroid.x, centroid.y)):
            continue

        # Supporting evidence first: text inside the face becomes the suggested name.
        raw_ring = [[float(x), float(y)] for x, y in poly.exterior.coords]
        label = ""
        best_d = None
        for (tx, ty), txt in texts:
            if not _pip(tx, ty, raw_ring):
                continue
            d = (tx - centroid.x) ** 2 + (ty - centroid.y) ** 2
            if best_d is None or d < best_d:
                best_d = d
                label = txt
        if fallback and not label and area < bbox_area * 1e-3:
            continue  # unlabeled small faces in fallback mode are usually furniture artifacts

        ring = [[float(x), float(y)] for x, y in raw_ring]
        if len(ring) < MIN_POINTS:
            continue

        confidence = 0.4 if fallback else 0.5
        evidence = ["linework-fallback"] if fallback else ["wall-loop"]
        ratio = area / bbox_area
        if label:
            confidence += 0.2
            evidence.append("text-label")
        if 0.001 <= ratio <= 0.1:
            confidence += 0.15
            evidence.append("plausible-area")
        if max(w, h) / max(min(w, h), 1e-9) <= 4:
            confidence += 0.05
            evidence.append("regular-shape")
        confidence = round(min(0.95, confidence), 2)

        out.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {
                "_kind": "store", "kind": "store",
                "_floor": floor, "floor": floor,
                "layer": "ROOM (wall loop)", "type": "ROOM_LOOP", "closed": True,
                "entityClass": "room",
                "autoDetected": "wall-loop", "needsReview": True,
                "confidence": confidence, "evidence": evidence,
                "category": "Unassigned", "name": label, "text": label, "unitCode": "",
            },
        })
    return out
