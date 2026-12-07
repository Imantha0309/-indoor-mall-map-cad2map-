
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import ezdxf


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


def _norm_floor_id(token: str) -> str:
    t = str(token or "").strip().upper()
    if not t:
        return ""
    if t in ("G", "GF", "GROUND"):
        return "G"
    m = re.match(r"^L?\s*(\d+)$", t)
    if m:
        return f"L{int(m.group(1))}"
    m = re.match(r"^LEVEL\s*(\d+)$", t)
    if m:
        return f"L{int(m.group(1))}"
    return t


def _floor_label(fid: str) -> str:
    if fid == "G":
        return "Ground Floor"
    m = re.match(r"^L(\d+)$", fid)
    if m:
        return f"Level {int(m.group(1))}"
    return fid


def _floor_sort(fid: str):
    if fid == "G":
        return (0, 0)
    m = re.match(r"^L(\d+)$", fid)
    if m:
        return (1, int(m.group(1)))
    return (2, fid)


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
    m = re.match(r"^(G|GF|L\d+|LEVEL\s*\d+)[ _-](.+)$", name, flags=re.IGNORECASE)
    if m:
        return _norm_floor_id(m.group(1)), m.group(2).upper()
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
        elif role_u in ("WALLS", "CORRIDOR", "WALL", "OUTLINE") and dxft in ("LWPOLYLINE", "POLYLINE"):
            pg = _poly_from_entity(e)
            if pg:
                walls.append(pg)
        elif role_u == "FACILITIES" and dxft == "INSERT":
            name = str(getattr(e.dxf, "name", "") or "")
            ins = e.dxf.insert
            s = 4.0 if name.upper().startswith("ENTRANCE") else (2.5 if name.upper().startswith("LIFT") else 3.0)
            x, y = float(ins.x) + s / 2.0, float(ins.y) + s / 2.0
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

    # outline = innermost wall rectangle (smallest bbox area)
    outline = None
    if walls:
        best = None
        best_area = None
        for w in walls:
            minx, miny, maxx, maxy = _bbox(w)
            area = max(0, maxx-minx) * max(0, maxy-miny)
            if area <= 0:
                continue
            if best_area is None or area < best_area:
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
        "stores": stores,
        "voids": voids,
        "connectors": conns,
        "entrance": entrance,
        "wc": wc,
    }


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

    return {"floors": floors}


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
        return {"floors": floors}

    # single DXF
    model = build_model_from_dxf(dxf_files[0], prefix_pattern=prefix_pattern)

    # if stagedFloors exist in manifest but model only has one floor, try to align floor id
    staged = manifest.get("stagedFloors") if isinstance(manifest.get("stagedFloors"), list) else []
    if staged and len(model.get("floors") or []) == 1:
        name = str(staged[0].get("floor") or manifest.get("floor") or "L1")
        fid = _norm_floor_id(name) or "L1"
        model["floors"][0]["id"] = fid
        model["floors"][0]["label"] = _floor_label(fid)
    return model
