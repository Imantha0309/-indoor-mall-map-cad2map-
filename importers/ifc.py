"""IFC importer using ifcopenshell."""
from __future__ import annotations

import math
from pathlib import Path

from .cad import ConversionError
from .common import apply_transform, build_collection, normalize_layer

SUPPORTED = {".ifc"}


def _require_ifcopenshell():
    try:
        import ifcopenshell
        import ifcopenshell.geom
        return ifcopenshell
    except Exception as e:
        raise ConversionError(f"IFC import requires ifcopenshell: {e}") from e


def convert(path: Path, epsg: int | None = None, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0,
            coordinate_mode: str = "epsg", rotation_deg: float = 0.0) -> dict:
    ifcopenshell = _require_ifcopenshell()
    mode = (coordinate_mode or "epsg").lower()
    if mode not in ("epsg", "indoor"):
        raise ConversionError("coordinate_mode must be 'epsg' or 'indoor'")
    if mode == "epsg" and epsg is None:
        raise ConversionError("EPSG code is required for real-world (EPSG) mode. Use Indoor mode for IFC plans.")

    try:
        model = ifcopenshell.open(str(path))
    except Exception as e:
        raise ConversionError(f"Could not read IFC: {e}") from e

    settings = ifcopenshell.geom.settings()
    settings.set(settings.USE_WORLD_COORDS, True)

    storeys = list(model.by_type("IfcBuildingStorey"))
    if not storeys:
        # fallback: treat whole model as one floor
        storeys = [None]

    floors = []
    for idx, storey in enumerate(storeys):
        floor_name = _storey_name(storey, idx)
        features = []
        # Spaces
        spaces = _elements_in_storey(model, storey, "IfcSpace") if storey else list(model.by_type("IfcSpace"))
        for sp in spaces:
            geom = _footprint_polygon(ifcopenshell, settings, sp)
            name = (getattr(sp, "LongName", None) or getattr(sp, "Name", None) or "").strip()
            number = (getattr(sp, "Name", None) or getattr(sp, "Tag", None) or "").strip()
            label = name or number or "Space"
            if geom:
                props = {
                    "layer": floor_name,
                    "type": "IfcSpace",
                    "color": "#dbeafe",
                    "text": label,
                    "name": name or label,
                    "unitCode": number,
                    "kind": "store",          # candidate for confirmation
                    "_kind": "store",
                    "closed": True,
                }
                features.append({"type":"Feature","properties":props,"geometry":geom})
                # centroid label point
                c = _centroid(geom)
                if c:
                    features.append({"type":"Feature","properties":{"layer":floor_name,"type":"TEXT","color":"#666666","text":label,"name":name or label,"unitCode":number},"geometry":{"type":"Point","coordinates":c}})
        # Walls
        walls = _elements_in_storey(model, storey, "IfcWall") if storey else list(model.by_type("IfcWall"))
        for wall in walls:
            geom = _footprint_polygon(ifcopenshell, settings, wall)
            if geom:
                props = {"layer": floor_name, "type": "IfcWall", "color": "#999999", "closed": True}
                features.append({"type":"Feature","properties":props,"geometry":geom})

        if features:
            floors.append({"name": floor_name, "raw_features": features})

    if not floors:
        raise ConversionError("No IfcSpace or IfcWall geometry found in IFC.")

    # apply transform and build per-floor collections
    out_floors = []
    for fl in floors:
        feats = _transform_features(fl["raw_features"], unit_scale, offset_x, offset_y, rotation_deg)
        try:
            col = build_collection(feats, epsg=epsg, coordinate_mode=mode, rotation_deg=rotation_deg, source_epsg=epsg, skipped={})
        except ValueError:
            col = {"type":"FeatureCollection","features":feats,"cad":{"layers":[],"bounds":[0,0,0,0],"feature_count":len(feats),"skipped":{},"source_epsg":epsg,"coordinate_mode":mode,"rotation_deg":rotation_deg}}
        for f in col.get("features", []):
            f.setdefault("properties", {})["_floor"] = fl["name"]
        out_floors.append({"name": fl["name"], "features": col.get("features", []), "converted": col})

    if len(out_floors) == 1:
        result = out_floors[0]["converted"]
        result["cad"]["source_format"] = "ifc"
        return result

    first = out_floors[0]["converted"]
    return {
        **first,
        "floors": [{"name": fl["name"], "features": fl["features"], "converted": fl["converted"]} for fl in out_floors],
        "cad": {**(first.get("cad") or {}), "floor_count": len(out_floors), "source_format": "ifc"},
    }


def _storey_name(storey, idx):
    if storey is None:
        return f"Floor {idx+1}"
    name = (getattr(storey, "Name", None) or "").strip()
    if name:
        return name
    elevation = getattr(storey, "Elevation", None)
    if elevation is not None:
        return f"L{idx+1} ({elevation})"
    return f"Floor {idx+1}"


def _elements_in_storey(model, storey, ifc_type):
    out = []
    try:
        # IfcRelContainedInSpatialStructure
        for rel in getattr(storey, "ContainsElements", []) or []:
            for el in getattr(rel, "RelatedElements", []) or []:
                if el.is_a(ifc_type) or (ifc_type == "IfcWall" and el.is_a("IfcWallStandardCase")):
                    out.append(el)
    except Exception:
        pass
    if not out:
        # fallback: filter by storey via decomposition
        try:
            for el in model.by_type(ifc_type):
                # best effort
                pass
        except Exception:
            pass
    return out


def _footprint_polygon(ifcopenshell, settings, element):
    try:
        shape = ifcopenshell.geom.create_shape(settings, element)
        verts = shape.geometry.verts
        faces = shape.geometry.faces
        # verts is flat [x,y,z,...]
        points = [(verts[i], verts[i+1], verts[i+2]) for i in range(0, len(verts), 3)]
        if not points or not faces:
            return None
        # project to XY and build simple footprint from face edges
        # collect all triangles projected to XY and take outer hull-ish boundary
        xy_pts = [(p[0], p[1]) for p in points]
        # try to make a simple convex-ish outline from unique XY points
        # Use bounding footprint via alpha-less approach: union of triangles is complex without shapely.
        # Pragmatic: take the largest-area triangle-loop faces flattened and return as polygon(s) merged by bbox hull.
        # Better: use 2D convex hull of projected vertices (good enough for spaces/walls footprint candidates).
        hull = _convex_hull(xy_pts)
        if len(hull) < 3:
            return None
        if hull[0] != hull[-1]:
            hull = hull + [hull[0]]
        return {"type": "Polygon", "coordinates": [[[float(x), float(y)] for x, y in hull]]}
    except Exception:
        return None


def _convex_hull(points):
    pts = sorted(set((round(float(x), 6), round(float(y), 6)) for x, y in points))
    if len(pts) <= 1:
        return pts
    def cross(o,a,b): return (a[0]-o[0])*(b[1]-o[1]) - (a[1]-o[1])*(b[0]-o[0])
    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0: lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0: upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _centroid(geom):
    try:
        ring = geom["coordinates"][0]
        pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
        if not pts: return None
        return [sum(p[0] for p in pts)/len(pts), sum(p[1] for p in pts)/len(pts)]
    except Exception:
        return None


def _transform_features(features, unit_scale, offset_x, offset_y, rotation_deg):
    # compute rotation center
    minx=miny=math.inf; maxx=maxy=-math.inf
    def walk(coords):
        nonlocal minx,miny,maxx,maxy
        if not isinstance(coords, list): return
        if len(coords)>=2 and isinstance(coords[0], (int,float)):
            x,y=float(coords[0]),float(coords[1])
            minx=min(minx,x); miny=min(miny,y); maxx=max(maxx,x); maxy=max(maxy,y); return
        for c in coords: walk(c)
    for f in features: walk((f.get('geometry') or {}).get('coordinates'))
    rcx=rcy=0.0
    if rotation_deg and minx!=math.inf:
        cx=(minx+maxx)/2.0; cy=(miny+maxy)/2.0
        rcx=cx*unit_scale+offset_x; rcy=cy*unit_scale+offset_y
    def tx(x,y): return apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rcx, rcy)
    def map_coords(coords):
        if not isinstance(coords, list): return coords
        if len(coords)>=2 and isinstance(coords[0], (int,float)):
            x,y=tx(coords[0],coords[1]); return [x,y]
        return [map_coords(c) for c in coords]
    out=[]
    for f in features:
        g=f.get('geometry') or {}
        out.append({**f, 'properties': dict(f.get('properties') or {}), 'geometry': {**g, 'coordinates': map_coords(g.get('coordinates'))}})
    return out
