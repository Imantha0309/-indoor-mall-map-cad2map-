
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import ezdxf

from config import FLOOR_PREFIX_RE, floor_label as _floor_label, floor_sort_key as _floor_sort, norm_floor_id as _norm_floor_id

SCHEMA_VERSION = 2


def _point_in_poly(pt, poly):
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[(i - 1) % n]
        if ((yi > y) != (yj > y)):
            x_int = (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
            if x < x_int:
                inside = not inside
    return inside


def _poly_from_entity(e):
    try:
        pts = e.get_points()
    except Exception:
        return None
    out = []
    for p in pts:
        out.append([float(p[0]), float(p[1])])
    if len(out) < 3:
        return None
    # drop duplicate closing point
    if len(out) > 3 and abs(out[0][0]-out[-1][0]) < 1e-6 and abs(out[0][1]-out[-1][1]) < 1e-6:
        out = out[:-1]
    return out


def _bbox(poly):
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def _detect_prefix(layer: str, prefix_pattern: str | None = None) -> tuple[str | None, str | None]:
    name = str(layer or "")
    # configurable pattern: regex with named groups floor/role OR simple prefix like L1_
    if prefix_pattern:
        try:
            m = re.match(prefix_pattern, name, flags=re.IGNORECASE)
            if m:
                gd = m.groupdict()
                floor = _norm_floor_id(gd.get("floor") or (m.group(1) if m.groups() else ""))
                role = (gd.get("role") or (m.group(2) if len(m.groups()) > 1 else "")).upper()
                if floor and role:
                    return floor, role
        except re.error:
            pass
    m = FLOOR_PREFIX_RE.match(name)
    if m:
        return _norm_floor_id(m.group("floor")), m.group("role").upper()
    return None, None


def _role_from_layer(layer: str, floor_prefix: str | None) -> str:
    name = str(layer or "")
    if floor_prefix:
        # strip prefix like L1_
        name = re.sub(rf"^{re.escape(floor_prefix)}[ _-]", "", name, flags=re.IGNORECASE)
    return name.upper()


def _entity_text(ent) -> str:
    dxft = ent.dxftype()
    if dxft in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF"):
        try:
            txt = ent.dxf.text
        except Exception:
            txt = ""
        if dxft == "MTEXT":
            try:
                txt = ent.plain_text()
            except Exception:
                pass
        return str(txt or "").strip()
    return ""


def _entity_point(ent):
    dxft = ent.dxftype()
    if dxft == "INSERT":
        ins = ent.dxf.insert
        return [float(ins.x), float(ins.y)]
    if dxft in ("TEXT", "MTEXT"):
        try:
            ins = ent.dxf.insert
            return [float(ins.x), float(ins.y)]
        except Exception:
            return None
    return None


def _extract_floor(entities, floor_id: str, label: str | None = None, subtitle: str = ""):
    stores_polys = []
    texts_store = []
    texts_unit = []
    voids = []
    walls = []
    wall_lines = []
    conns = []
    wc = []
    entrance = None

    for item in entities:
        if isinstance(item, tuple):
            e, role = item
        else:
            e = item
            role = str(getattr(e.dxf, "layer", "") or "").upper()
        layer = str(getattr(e.dxf, "layer", "") or "")
        dxft = e.dxftype()

        role_u = str(role).upper().strip()
        if role_u == "STORES" and dxft in ("LWPOLYLINE", "POLYLINE"):
            pg = _poly_from_entity(e)
            if pg:
                stores_polys.append(pg)
        elif role_u == "TEXT_STORES":
            txt = _entity_text(e)
            pt = _entity_point(e)
            if txt and pt:
                texts_store.append((pt, txt))
        elif role_u == "TEXT_UNITS":
            txt = _entity_text(e)
            pt = _entity_point(e)
            if txt and pt:
                texts_unit.append((pt, txt))
        elif role_u == "ATRIUM" and dxft in ("LWPOLYLINE", "POLYLINE"):
            pg = _poly_from_entity(e)
            if pg:
                voids.append(pg)
        elif ("WALL" in role_u or role_u in ("CORRIDOR", "OUTLINE")) and dxft in ("LINE", "LWPOLYLINE", "POLYLINE"):
            pg = _poly_from_entity(e)
            if pg is None and dxft == "LINE":
                s, end = e.dxf.start, e.dxf.end
                pg = [[float(s.x), float(s.y)], [float(end.x), float(end.y)]]
            if pg:
                wall_lines.append(pg)
                if len(pg) >= 3:
                    walls.append(pg)
        elif role_u == "FACILITIES" and dxft == "INSERT":
            name = str(getattr(e.dxf, "name", "") or "")
            ins = e.dxf.insert
            x, y = float(ins.x), float(ins.y)
            uname = name.upper()
            if uname.startswith("ENTRANCE") or uname == "ENTRANCE_MAIN":
                entrance = {"x": x, "y": y}
            elif uname.startswith("WC"):
                wc.append({"x": x, "y": y})
            elif uname.startswith(("STAIR", "LIFT", "ESC")):
                t = "stairs" if uname.startswith("STAIR") else ("lift" if uname.startswith("LIFT") else "escalator")
                conns.append({"id": name, "type": t, "x": x, "y": y})

    stores = []
    for i, pg in enumerate(stores_polys):
        name = f"Store {i+1}"
        for pt, txt in texts_store:
            if _point_in_poly(pt, pg):
                name = txt
                break
        code = ""
        for pt, txt in texts_unit:
            if _point_in_poly(pt, pg):
                code = txt
                break
        stores.append({"id": f"{floor_id}-S{i}", "name": name, "code": code, "polygon": pg})

    # outline = outermost wall rectangle (largest bbox area)
    outline = None
    if walls:
        best = None
        best_area = None
        for w in walls:
            minx, miny, maxx, maxy = _bbox(w)
            area = max(0, maxx-minx) * max(0, maxy-miny)
            if area <= 0:
                continue
            if best_area is None or area > best_area:
                best_area = area
                best = [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy]]
        outline = best
    if outline is None:
        # fallback: bbox of all geometry
        pts = []
        for pg in stores_polys: pts.extend(pg)
        for pg in voids: pts.extend(pg)
        for pg in walls: pts.extend(pg)
        if pts:
            minx, miny, maxx, maxy = _bbox(pts)
            pad = 2
            outline = [[minx-pad, miny-pad], [maxx+pad, miny-pad], [maxx+pad, maxy+pad], [minx-pad, maxy+pad]]
    if outline is None:
        outline = [[0,0],[120,0],[120,80],[0,80]]

    return {
        "id": floor_id,
        "label": label or _floor_label(floor_id),
        "subtitle": subtitle or "",
        "outline": outline,
        "walls": wall_lines,
        "stores": stores,
        "voids": voids,
        "connectors": conns,
        "entrance": entrance,
        "wc": wc,
    }


def _node_wall_lines(lines: list[list[list[float]]]) -> list[list[list[float]]]:
    """Node a wall network: split at intersections, merge collinear/duplicate pieces.

    Uses shapely's union on LineStrings, which nodes crossings and removes
    overlaps while preserving the original geometry positions. Returns the
    input unchanged if noding fails.
    """
    if not lines or len(lines) < 2:
        return lines
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except Exception:
        return lines
    geoms = []
    for line in lines:
        try:
            pts = [[float(p[0]), float(p[1])] for p in line if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(pts) >= 2:
                geoms.append(LineString(pts))
        except Exception:
            continue
    if len(geoms) < 2:
        return lines
    try:
        merged = unary_union(geoms)
    except Exception:
        try:
            merged = unary_union([g.buffer(0) for g in geoms])
        except Exception:
            return lines
    out = []
    for g in getattr(merged, "geoms", [merged]):
        gtype = getattr(g, "geom_type", "")
        if gtype == "LineString":
            out.append([[float(x), float(y)] for x, y in g.coords])
        elif gtype == "MultiLineString":
            for ln in g.geoms:
                out.append([[float(x), float(y)] for x, y in ln.coords])
    return out or lines


def build_model_from_dxf(path: Path, prefix_pattern: str | None = None) -> dict:
    doc = ezdxf.readfile(str(path))
    msp = doc.modelspace()
    entities = list(msp)

    # detect if multi-floor by prefixes
    by_floor: dict[str, list[tuple]] = {}
    no_prefix: list[tuple] = []
    for e in entities:
        layer = str(getattr(e.dxf, "layer", "") or "")
        floor, role = _detect_prefix(layer, prefix_pattern)
        if floor and role:
            by_floor.setdefault(floor, []).append((e, role))
        else:
            # maybe no prefix but still has roles (single floor)
            up = layer.upper()
            if up in ("STORES","TEXT_STORES","TEXT_UNITS","FACILITIES","ATRIUM","WALLS","CORRIDOR","WALL"):
                no_prefix.append((e, up))
            else:
                # keep as raw for single-floor attempts
                no_prefix.append((e, up))

    floors = []
    if len(by_floor) > 0:
        for fid in sorted(by_floor.keys(), key=_floor_sort):
            floors.append(_extract_floor(by_floor[fid], fid))
    else:
        # single floor DXF (no prefixes)
        floors.append(_extract_floor(no_prefix, "L1", label="Level 1"))

    for fl in floors:
        fl["walls"] = _node_wall_lines(fl.get("walls") or [])
    return normalize_model_v2({"floors": floors})


def build_model_for_project(project_dir: Path, prefix_pattern: str | None = None) -> dict:
    project_dir = Path(project_dir)
    manifest = {}
    pjson = project_dir / "project.json"
    if pjson.exists():
        try:
            manifest = json.loads(pjson.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}

    source_dir = project_dir / "source"
    source_files = []
    if source_dir.exists():
        for p in sorted(source_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in (".dxf", ".dwg"):
                source_files.append(p)

    # prefer DXF; if only DWG exists we cannot parse directly here
    dxf_files = [p for p in source_files if p.suffix.lower() == ".dxf"]
    dwg_files = [p for p in source_files if p.suffix.lower() == ".dwg"]

    if not dxf_files and dwg_files:
        # can't read DWG without conversion; fall back to converted geojson not allowed here
        raise ValueError("Project source is DWG but no DXF source is available for model extraction. Keep/upload a DXF source or convert DWG to DXF.")

    if not dxf_files:
        raise FileNotFoundError("No source DXF found in project.")

    # if multiple DXFs: treat as one DXF per staged floor
    if len(dxf_files) > 1:
        floors = []
        staged = manifest.get("stagedFloors") if isinstance(manifest.get("stagedFloors"), list) else []
        for i, dxf in enumerate(dxf_files):
            model = build_model_from_dxf(dxf, prefix_pattern=prefix_pattern)
            # if file itself is multi-floor use it; else use single floor
            if len(model.get("floors") or []) == 1:
                fl = model["floors"][0]
                name = None
                if i < len(staged) and isinstance(staged[i], dict):
                    name = staged[i].get("floor")
                if name:
                    fid = _norm_floor_id(name) or fl.get("id") or f"L{i+1}"
                    fl["id"] = fid
                    fl["label"] = _floor_label(fid)
                floors.append(fl)
            else:
                floors.extend(model.get("floors") or [])
        # dedupe/sort
        floors = sorted(floors, key=lambda f: _floor_sort(str(f.get("id"))))
        return normalize_model_v2({"floors": floors}, building={"id": manifest.get("id"), "name": manifest.get("name")})

    # single DXF
    model = build_model_from_dxf(dxf_files[0], prefix_pattern=prefix_pattern)

    # if stagedFloors exist in manifest but model only has one floor, try to align floor id
    staged = manifest.get("stagedFloors") if isinstance(manifest.get("stagedFloors"), list) else []
    if staged and len(model.get("floors") or []) == 1:
        name = str(staged[0].get("floor") or manifest.get("floor") or "L1")
        fid = _norm_floor_id(name) or "L1"
        model["floors"][0]["id"] = fid
        model["floors"][0]["label"] = _floor_label(fid)
    model.setdefault("yAxis", "up")
    return normalize_model_v2(model, building={"id": manifest.get("id"), "name": manifest.get("name")})


def build_model_from_directory(geojson: dict) -> dict:
    """Build canonical NavigationModel JSON from directory.geojson for non-DXF formats."""
    features = geojson.get("features") if isinstance(geojson, dict) else []
    if not isinstance(features, list):
        features = []
    default_floor = ((geojson.get("properties") or {}).get("defaultFloor")) if isinstance(geojson, dict) else "L1"
    default_floor = default_floor or "L1"

    by_floor: dict[str, dict] = {}

    def ensure_floor(raw_fid: str) -> dict:
        fid = _norm_floor_id(raw_fid) or _norm_floor_id(default_floor) or "L1"
        if fid not in by_floor:
            by_floor[fid] = {
                "id": fid,
                "label": _floor_label(fid),
                "subtitle": "",
                "outline": None,
                "voids": [],
                "stores": [],
                "connectors": [],
                "wc": [],
                "entrance": None,
                "_walls": [],
                "_wall_lines": [],
                "_furniture": [],
                "_furnitureTypes": [],
                "_doors": [],
                "_doorTypes": [],
                "_footprint": None,
                "_windows": [],
                "_columns": [],
                "_electrical": [],
                "_all_pts": [],
            }
        return by_floor[fid]

    for feat in features:
        if not isinstance(feat, dict):
            continue
        p = feat.get("properties") or {}
        g = feat.get("geometry") or {}
        gtype = g.get("type")
        coords = g.get("coordinates")
        fl = ensure_floor(str(p.get("floor") or p.get("_floor") or default_floor))
        kind = str(p.get("kind") or "").lower()

        if kind == "store" and gtype == "Polygon" and coords:
            ring = [[float(pt[0]), float(pt[1])] for pt in (coords[0] or []) if isinstance(pt, (list, tuple)) and len(pt) >= 2]
            if len(ring) >= 3:
                space = {
                    "id": str(p.get("id") or p.get("unitCode") or f"{fl['id']}-S{len(fl['stores']) + 1}"),
                    "name": str(p.get("name") or p.get("unitCode") or "Store"),
                    "code": str(p.get("unitCode") or p.get("code") or ""),
                    "polygon": ring,
                }
                for key in ("category", "spaceType", "description", "accessibility", "navigation", "iconType", "color",
                            "confidence", "evidence", "needsReview", "autoDetected", "restricted"):
                    if p.get(key) is not None:
                        space[key] = p[key]
                fl["stores"].append(space)
        elif kind == "amenity" and str(p.get("type") or "").lower() == "atrium" and gtype == "Polygon" and coords:
            ring = [[float(pt[0]), float(pt[1])] for pt in (coords[0] or []) if isinstance(pt, (list, tuple)) and len(pt) >= 2]
            if len(ring) >= 3:
                fl["voids"].append(ring)
        elif kind == "facility":
            t = str(p.get("type") or p.get("facilityType") or "").lower()
            pt_xy = None
            if gtype == "Point" and isinstance(coords, (list, tuple)) and len(coords) >= 2:
                pt_xy = (float(coords[0]), float(coords[1]))
            elif gtype == "Polygon" and coords and coords[0]:
                ring = [q for q in coords[0] if isinstance(q, (list, tuple)) and len(q) >= 2]
                if ring:
                    pt_xy = (sum(float(q[0]) for q in ring) / len(ring), sum(float(q[1]) for q in ring) / len(ring))
            if pt_xy is None:
                continue
            fl["_all_pts"].append([pt_xy[0], pt_xy[1]])
            block = str(p.get("blockName") or p.get("name") or "").upper()
            m = re.match(r"^(STAIR|LIFT|ELEVATOR|ESC|ESCALATOR)_(.+)$", block)
            if t in ("wc", "toilet", "restroom") or block.startswith("WC"):
                fl["wc"].append({"x": pt_xy[0], "y": pt_xy[1]})
                continue
            if t == "entrance" or block.startswith("ENTRANCE"):
                if fl["entrance"] is None:
                    fl["entrance"] = {"x": pt_xy[0], "y": pt_xy[1]}
                continue
            if t == "door" or block.startswith(("DOOR", "PUERTA")):
                fl["_doors"].append([pt_xy[0], pt_xy[1]])
                fl["_doorTypes"].append(str(p.get("doorType") or "single"))
                continue
            conn_type = "lift" if t == "elevator" else t
            if conn_type in ("stairs", "lift", "escalator") or m:
                if conn_type not in ("stairs", "lift", "escalator"):
                    if m and m.group(1).startswith("ESC"):
                        conn_type = "escalator"
                    elif m and (m.group(1) == "LIFT" or m.group(1).startswith("ELEV")):
                        conn_type = "lift"
                    else:
                        conn_type = "stairs"
                cid = str(p.get("connectorId") or "")
                if not cid and m:
                    prefix = "ESC" if m.group(1).startswith("ESC") else ("LIFT" if (m.group(1) == "LIFT" or m.group(1).startswith("ELEV")) else "STAIR")
                    cid = f"{prefix}_{m.group(2)}"
                if not cid:
                    cid = f"{conn_type.upper()}_{len(fl['connectors']) + 1}"
                fl["connectors"].append({"id": cid, "type": conn_type, "x": pt_xy[0], "y": pt_xy[1]})
        elif kind in ("wall", "corridor", "structure") and gtype == "Polygon" and coords:
            ring = [[float(pt[0]), float(pt[1])] for pt in (coords[0] or []) if isinstance(pt, (list, tuple)) and len(pt) >= 2]
            if len(ring) >= 3:
                fl["_walls"].append(ring)
                fl["_wall_lines"].append(ring if ring[0] == ring[-1] else ring + [ring[0]])
        elif kind == "wall" and gtype == "LineString" and coords:
            line = []
            for q in coords:
                if isinstance(q, (list, tuple)) and len(q) >= 2:
                    line.append([float(q[0]), float(q[1])])
            if len(line) >= 2:
                fl["_wall_lines"].append(line)
            for q in line:
                fl["_all_pts"].append(q)
        elif kind == "shape" and gtype == "Polygon" and coords:
            for q in (coords[0] or []):
                if isinstance(q, (list, tuple)) and len(q) >= 2:
                    fl["_all_pts"].append([float(q[0]), float(q[1])])
        elif kind == "furniture" and gtype in ("Polygon", "LineString") and coords:
            pts = (coords[0] if gtype == "Polygon" else coords) or []
            line = [[float(pt[0]), float(pt[1])] for pt in pts if isinstance(pt, (list, tuple)) and len(pt) >= 2]
            if len(line) >= 2:
                if gtype == "Polygon" and line[0] != line[-1]:
                    line.append(line[0])
                fl["_furniture"].append(line)
                fl["_furnitureTypes"].append(str(p.get("furnitureType") or ""))
        elif kind == "footprint":
            g = feat.get("geometry") or {}
            if g.get("type") in ("Polygon", "MultiPolygon"):
                fl["_footprint"] = g
        elif kind == "window" and coords:
            if gtype == "Point":
                pt = [float(coords[0]), float(coords[1])]
                fl["_windows"].append([pt, pt])
            elif gtype == "LineString":
                line = [[float(q[0]), float(q[1])] for q in coords if isinstance(q, (list, tuple)) and len(q) >= 2]
                if len(line) >= 2:
                    fl["_windows"].append(line)
            elif gtype == "Polygon" and coords:
                ring = [[float(q[0]), float(q[1])] for q in (coords[0] or []) if isinstance(q, (list, tuple)) and len(q) >= 2]
                if len(ring) >= 3:
                    fl["_windows"].append(ring)
        elif kind == "column" and coords:
            if gtype == "Point":
                fl["_columns"].append([[float(coords[0]), float(coords[1])]])
            elif gtype == "Polygon" and coords:
                ring = [[float(q[0]), float(q[1])] for q in (coords[0] or []) if isinstance(q, (list, tuple)) and len(q) >= 2]
                if len(ring) >= 3:
                    fl["_columns"].append(ring)
        elif kind == "electrical" and coords:
            pt = None
            if gtype == "Point":
                pt = [float(coords[0]), float(coords[1])]
            elif gtype == "Polygon" and coords:
                ring = coords[0] or []
                if ring:
                    pt = [sum(float(q[0]) for q in ring) / len(ring), sum(float(q[1]) for q in ring) / len(ring)]
            if pt:
                fl["_electrical"].append({"x": pt[0], "y": pt[1], "type": str(p.get("elementType") or "electrical")})

    out_floors = []
    for fid in sorted(by_floor.keys(), key=_floor_sort):
        fl = by_floor[fid]
        walls = fl.pop("_walls")
        wall_lines = fl.pop("_wall_lines")
        furniture = fl.pop("_furniture")
        furniture_types = fl.pop("_furnitureTypes")
        doors = fl.pop("_doors")
        doorTypes = fl.pop("_doorTypes")
        footprint = fl.pop("_footprint")
        windows = fl.pop("_windows")
        columns = fl.pop("_columns")
        electrical = fl.pop("_electrical")
        all_pts = fl.pop("_all_pts")
        fl["walls"] = _node_wall_lines(wall_lines)
        fl["furniture"] = furniture
        fl["furnitureTypes"] = furniture_types
        fl["doors"] = doors
        fl["doorTypes"] = doorTypes
        fl["footprint"] = footprint
        fl["windows"] = windows
        fl["columns"] = columns
        fl["electrical"] = electrical
        outline = None
        if walls:
            best = None
            best_area = -1.0
            for w in walls:
                minx, miny, maxx, maxy = _bbox(w)
                area = max(0.0, maxx - minx) * max(0.0, maxy - miny)
                if area > best_area:
                    best_area = area
                    best = [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy]]
            outline = best
        if outline is None:
            pts = list(all_pts)
            for s in fl["stores"]:
                pts.extend(s["polygon"])
            for v in fl["voids"]:
                pts.extend(v)
            if pts:
                minx, miny, maxx, maxy = _bbox(pts)
                pad = max(2.0, max(maxx - minx, maxy - miny) * 0.03)
                outline = [[minx - pad, miny - pad], [maxx + pad, miny - pad], [maxx + pad, maxy + pad], [minx - pad, maxy + pad]]
        if outline is None:
            outline = [[0, 0], [120, 0], [120, 80], [0, 80]]
        fl["outline"] = outline
        out_floors.append(fl)

    return normalize_model_v2({"floors": out_floors, "yAxis": "down"})


# ------------------------------------------------------------------ schema v2
def _to_xy_list(ring) -> list[list[float]]:
    out = []
    for p in ring or []:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            try:
                out.append([float(p[0]), float(p[1])])
            except (TypeError, ValueError):
                continue
    return out


def _space_v2(raw: dict, floor_id) -> dict | None:
    """Normalise a v1 store or v2 space into the canonical v2 space shape."""
    poly = _to_xy_list(raw.get("polygon"))
    if len(poly) < 3:
        geom = raw.get("geometry") or {}
        if str(geom.get("type")) == "Polygon":
            rings = geom.get("coordinates") or []
            poly = _to_xy_list(rings[0] if rings else None)
    if len(poly) < 3:
        return None
    code = raw.get("code")
    if code in (None, ""):
        code = raw.get("unitCode") or ""
    return {
        **raw,
        "kind": raw.get("kind") or "space",
        "floor": raw.get("floor") or floor_id,
        "code": str(code),
        "category": raw.get("category") or "",
        "spaceType": raw.get("spaceType") or "space",
        "description": raw.get("description") or "",
        "accessibility": raw.get("accessibility") or {"stepFree": True, "notes": ""},
        "navigation": raw.get("navigation") or {"isTarget": True, "entrancePoints": []},
        "polygon": poly,
    }


def _facility_v2(raw: dict, index: int) -> dict:
    ftype = str(raw.get("type") or "facility").lower()
    return {
        **raw,
        "id": raw.get("id") or f"{ftype.upper()}_{index}",
        "type": ftype,
        "label": raw.get("label") or ftype.capitalize(),
        "accessible": raw.get("accessible"),
    }


def normalize_model_v2(model: dict, building: dict | None = None) -> dict:
    """Upgrade a v1 navigation model (stores/voids/entrance/wc) to schema v2.

    Canonical v2 fields per floor: spaces, facilities, entrances, exits,
    connectors, obstacles. The v1 aliases (stores, voids, entrance, wc) are
    regenerated from the canonical fields so both schemas stay consistent.
    Idempotent: normalize_model_v2(normalize_model_v2(m)) == normalize_model_v2(m).
    """
    src = dict(model or {})
    floors_out = []
    for floor in src.get("floors") or []:
        if not isinstance(floor, dict):
            continue
        fid = floor.get("id")

        raw_spaces = floor.get("spaces") if isinstance(floor.get("spaces"), list) and floor.get("spaces") else floor.get("stores")
        spaces = [s for s in (_space_v2(r, fid) for r in (raw_spaces or []) if isinstance(r, dict)) if s]

        raw_facs = floor.get("facilities")
        if isinstance(raw_facs, list) and raw_facs:
            facilities = [_facility_v2(dict(f), i) for i, f in enumerate(raw_facs) if isinstance(f, dict)]
        else:
            facilities = [_facility_v2({"type": "restroom", "x": w.get("x"), "y": w.get("y")}, i)
                          for i, w in enumerate(floor.get("wc") or []) if isinstance(w, dict) and "x" in w]

        raw_ents = floor.get("entrances")
        if isinstance(raw_ents, list) and raw_ents:
            entrances = [dict(e) for e in raw_ents if isinstance(e, dict)]
        else:
            e = floor.get("entrance")
            entrances = ([{"id": "ENTRANCE_MAIN", "x": e.get("x"), "y": e.get("y"), "isMain": True, "accessible": None}]
                         if isinstance(e, dict) and "x" in e else [])

        connectors = []
        for c in floor.get("connectors") or []:
            if not isinstance(c, dict):
                continue
            ctype = str(c.get("type") or "").lower()
            connectors.append({**c, "accessible": c.get("accessible", ctype in ("lift", "elevator", "ramp"))})

        raw_obs = floor.get("obstacles")
        if isinstance(raw_obs, list) and raw_obs:
            obstacles = [dict(o) for o in raw_obs if isinstance(o, dict)]
        else:
            obstacles = [{"kind": "void", "polygon": v} for v in (floor.get("voids") or []) if isinstance(v, list)]

        main_ent = next((e for e in entrances if e.get("isMain")), entrances[0] if entrances else None)
        floors_out.append({
            **floor,
            "id": fid,
            "spaces": spaces,
            "facilities": facilities,
            "entrances": entrances,
            "exits": floor.get("exits") or [],
            "connectors": connectors,
            "obstacles": obstacles,
            "walls": floor.get("walls") or [],
            "furniture": floor.get("furniture") or [],
            "furnitureTypes": floor.get("furnitureTypes") or [],
            "doors": floor.get("doors") or [],
            "doorTypes": floor.get("doorTypes") or [],
            "windows": floor.get("windows") or [],
            "columns": floor.get("columns") or [],
            "electrical": floor.get("electrical") or [],
            "footprint": floor.get("footprint"),
            # v1 aliases kept for mall.html / routing.js v1 consumers
            "stores": [{"id": s.get("id"), "name": s.get("name") or "", "code": s.get("code") or "", "polygon": s["polygon"]} for s in spaces],
            "voids": [o.get("polygon") for o in obstacles if o.get("kind") == "void" and isinstance(o.get("polygon"), list)],
            "entrance": ({"x": main_ent.get("x"), "y": main_ent.get("y")} if main_ent else None),
            "wc": [{"x": f.get("x"), "y": f.get("y")} for f in facilities
                   if str(f.get("type")) in ("restroom", "wc", "toilet") and f.get("x") is not None],
        })

    out = {**src, "schemaVersion": SCHEMA_VERSION, "floors": floors_out}
    building_in = src.get("building") if isinstance(src.get("building"), dict) else {}
    building_new = {k: v for k, v in (building or {}).items() if v}
    if building_in or building_new:
        out["building"] = {**building_in, **building_new}
    return out
