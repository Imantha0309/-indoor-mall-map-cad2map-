"""FastAPI server: upload a DXF/DWG, get GeoJSON back, view it on a map."""
from __future__ import annotations

import json
import re
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pyproj import CRS

from importers import ConversionError, convert, is_supported, supported_extensions

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
BASE = Path(__file__).parent
PROJECTS_DIR = BASE / "projects"
PROJECTS_DIR.mkdir(exist_ok=True)

app = FastAPI(title="CAD to Map")


# -------------------- detection config --------------------
# Configurable keyword lists (edit these, not the detection logic).
STORE_LAYER_KEYWORDS = ["STORE", "SHOP", "UNIT", "TENANT", "LEASE"]
WALL_LAYER_KEYWORDS = ["WALL", "A-WALL", "PARTITION", "WALLS"]
FACILITY_KEYWORDS = {
    "restroom": ["WC", "TOILET", "RESTROOM", "WASHROOM", "BATHROOM"],
    "stairs": ["STAIR", "STAIRS", "STEP"],
    "elevator": ["LIFT", "ELEVATOR", "ELEV"],
    "escalator": ["ESCALATOR", "ESC"],
    "entrance": ["ENTRANCE", "ENTRY"],
}
# Multi-floor single-DXF import (Part 1)
FLOOR_PREFIX_RE = r'^(?:([A-Za-z]*\d+)|G|GF|LG|UG)_'
FLOOR_ROLE_NAMES = {"STORES","CORRIDOR","WALLS","ATRIUM","FACILITIES","TEXT_STORES","TEXT_UNITS","LABEL"}
FLOOR_PREFIX_ALIASES = {"G": "G", "GF": "G", "LG": "LG", "UG": "UG"}
MIN_STORE_AREA_RATIO = 0.002  # fallback: closed shapes above this ratio of max area (legacy)
MIN_STORE_AREA_BBOX_RATIO = 0.001   # min store area as ratio of drawing bbox area (0.1%)
MAX_STORE_AREA_BBOX_RATIO = 0.40    # max store area as ratio of drawing bbox area
MIN_STORE_POINTS = 4                # minimum polygon points
MAX_STORE_ASPECT_RATIO = 8.0        # ignore very thin shapes
MAX_AUTO_STORE_CANDIDATES = 80      # if exceeded with no layer match, require manual layer selection

# -------------------- helpers --------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_name(name: str, default: str = "file") -> str:
    name = Path(name or default).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return name or default


def _project_id() -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    rand = secrets.token_hex(3)
    return f"{ts}-{rand}"


def _project_dir(project_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", project_id or ""):
        raise HTTPException(400, "Invalid project id")
    p = (PROJECTS_DIR / project_id).resolve()
    if PROJECTS_DIR.resolve() not in p.parents and p != PROJECTS_DIR.resolve():
        raise HTTPException(400, "Invalid project id")
    return p


def _read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _manifest_path(pid: str) -> Path:
    return _project_dir(pid) / "project.json"


def _load_manifest(pid: str) -> dict:
    p = _manifest_path(pid)
    if not p.exists():
        raise HTTPException(404, "Project not found")
    return _read_json(p, {})


def _save_manifest(pid: str, manifest: dict) -> None:
    manifest["updatedAt"] = _now_iso()
    _write_json(_manifest_path(pid), manifest)


def _list_projects() -> list[dict]:
    items = []
    if not PROJECTS_DIR.exists():
        return items
    for child in PROJECTS_DIR.iterdir():
        if not child.is_dir():
            continue
        m = _read_json(child / "project.json", None)
        if not isinstance(m, dict):
            continue
        items.append({
            "id": m.get("id", child.name),
            "name": m.get("name", child.name),
            "createdAt": m.get("createdAt"),
            "updatedAt": m.get("updatedAt"),
            "floor": m.get("floor"),
            "sourceFile": m.get("sourceFile"),
            "coordinateMode": m.get("coordinateMode"),
            "hasDirectory": (child / "directory.geojson").exists(),
        })
    items.sort(key=lambda x: x.get("updatedAt") or "", reverse=True)
    return items


def _slugify(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", str(s or "").lower()).strip("-")
    return s or "id"


def _guess_category(layer_name: str) -> str:
    n = (layer_name or "").lower()
    if any(k in n for k in ["food", "cafe", "rest", "dining"]): return "Food"
    if "tech" in n: return "Tech"
    if "beauty" in n: return "Beauty"
    if "kid" in n: return "Kids"
    if "service" in n: return "Services"
    return "Fashion"


def _guess_icon(category: str) -> str:
    return {
        "Fashion":"fashion","Tech":"tech","Beauty":"beauty","Food":"food",
        "Kids":"kids","Lifestyle":"lifestyle","Services":"services","Other":"lifestyle"
    }.get(category, "lifestyle")


def _guess_facility_type(props: dict) -> str:
    s = f"{props.get('source_block','')} {props.get('layer','')} {props.get('text','')}".lower()
    if any(k in s for k in ["wc", "toilet", "restroom", "wash"]): return "restroom"
    if "stair" in s: return "stairs"
    if any(k in s for k in ["lift", "elev"]): return "elevator"
    if "esc" in s: return "escalator"
    return "restroom"


def _facility_label(t: str) -> str:
    return {"restroom":"Restroom","stairs":"Stairs","elevator":"Elevator","escalator":"Escalator","info":"Info","entrance":"Entrance"}.get(t, "Facility")


def _poly_area(coords: list) -> float:
    ring = coords[0] if coords and isinstance(coords[0], list) and coords and isinstance(coords[0][0], list) and isinstance(coords[0][0][0], (int,float)) else coords
    # ring is list of [x,y]
    if not ring or len(ring) < 3: return 0.0
    area = 0.0
    for i in range(len(ring)-1):
        x1,y1 = ring[i]; x2,y2 = ring[i+1]
        area += x1*y2 - x2*y1
    return abs(area) / 2.0


def _geom_centroid(geom: dict):
    t = geom.get("type")
    c = geom.get("coordinates")
    if t == "Point": return c
    pts = []
    if t == "LineString": pts = c or []
    if t == "Polygon": pts = (c or [[]])[0]
    if not pts: return [0,0]
    return [sum(p[0] for p in pts)/len(pts), sum(p[1] for p in pts)/len(pts)]


def _to_polygon_geometry(geom: dict):
    if not geom: return None
    if geom.get("type") == "Polygon": return geom
    if geom.get("type") == "LineString":
        coords = list(geom.get("coordinates") or [])
        if len(coords) < 3: return None
        if coords[0] != coords[-1]: coords.append(coords[0])
        if len(coords) < 4: return None
        return {"type":"Polygon","coordinates":[coords]}
    return None


def _normalize_features_to_mall(features: list[dict]) -> list[dict]:
    # normalize to 1200x800 SVG space, flip Y (CAD Y-up -> SVG Y-down)
    minx=miny=float('inf'); maxx=maxy=float('-inf')
    def visit(coords):
        nonlocal minx,miny,maxx,maxy
        if not isinstance(coords, list): return
        if len(coords)>=2 and isinstance(coords[0], (int,float)) and isinstance(coords[1], (int,float)):
            x,y=float(coords[0]), float(coords[1])
            minx=min(minx,x); miny=min(miny,y); maxx=max(maxx,x); maxy=max(maxy,y)
            return
        for v in coords: visit(v)
    for f in features: visit((f.get('geometry') or {}).get('coordinates'))
    if minx==float('inf'): return features
    w=max(1.0, maxx-minx); h=max(1.0, maxy-miny)
    pad=90; tw=1200-pad*2; th=800-pad*2
    s=min(tw/w, th/h); ox=pad+(tw-w*s)/2; oy=pad+(th-h*s)/2
    def mapc(coords):
        if not isinstance(coords, list): return coords
        if len(coords)>=2 and isinstance(coords[0], (int,float)) and isinstance(coords[1], (int,float)):
            x=ox+(float(coords[0])-minx)*s
            y=oy+(maxy-float(coords[1]))*s
            return [round(x,2), round(y,2)]
        return [mapc(v) for v in coords]
    out=[]
    for f in features:
        g=f.get('geometry') or {}
        out.append({**f, 'geometry': {**g, 'coordinates': mapc(g.get('coordinates'))}})
    return out


def _shape_metrics(poly_coords: list) -> dict:
    ring = poly_coords[0] if poly_coords else []
    if not ring:
        return {"area": 0.0, "points": 0, "aspect": 999.0, "bbox_area": 0.0}
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    w = max(xs) - min(xs) if xs else 0.0
    h = max(ys) - min(ys) if ys else 0.0
    bbox_area = abs(w * h)
    aspect = (max(w, h) / max(min(w, h), 1e-9)) if (w > 0 and h > 0) else 999.0
    # count unique points (excluding duplicate closing point)
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    return {"area": _poly_area(poly_coords), "points": len(pts), "aspect": aspect, "bbox_area": bbox_area, "width": w, "height": h}


def _drawing_bbox_area(features: list[dict]) -> float:
    minx = miny = float('inf')
    maxx = maxy = float('-inf')
    found = False
    def visit(coords):
        nonlocal minx, miny, maxx, maxy, found
        if not isinstance(coords, list):
            return
        if len(coords) >= 2 and isinstance(coords[0], (int, float)) and isinstance(coords[1], (int, float)):
            x, y = float(coords[0]), float(coords[1])
            minx = min(minx, x); miny = min(miny, y); maxx = max(maxx, x); maxy = max(maxy, y)
            found = True
            return
        for v in coords:
            visit(v)
    for f in features:
        visit((f.get('geometry') or {}).get('coordinates'))
    if not found:
        return 0.0
    return max(0.0, (maxx - minx) * (maxy - miny))


def _auto_tag_features(features: list[dict], floor: str, store_layer_names: list[str] | None = None, wall_layer_names: list[str] | None = None) -> tuple[list[dict], dict]:
    # mark features with kind/_kind/_floor and defaults
    store_keywords = [k.upper() for k in STORE_LAYER_KEYWORDS]

    # determine store layers: explicit choice wins, else keyword match
    store_layers = set()
    matched_by_name = False
    if store_layer_names:
        store_layers = {str(n) for n in store_layer_names}
        matched_by_name = True
    else:
        for f in features:
            p=f.get('properties') or {}
            layer = str(p.get('layer',''))
            upper = layer.upper()
            if any(k in upper for k in store_keywords):
                store_layers.add(layer)
        matched_by_name = len(store_layers) > 0

    # determine wall/background layers
    wall_layers = set()
    if wall_layer_names:
        wall_layers = {str(n) for n in wall_layer_names}
    else:
        for f in features:
            p=f.get('properties') or {}
            layer = str(p.get('layer',''))
            upper = layer.upper()
            if any(k in upper for k in WALL_LAYER_KEYWORDS):
                wall_layers.add(layer)

    drawing_bbox_area = _drawing_bbox_area(features)
    min_area = drawing_bbox_area * MIN_STORE_AREA_BBOX_RATIO if drawing_bbox_area > 0 else 0.0
    max_area = drawing_bbox_area * MAX_STORE_AREA_BBOX_RATIO if drawing_bbox_area > 0 else float('inf')

    # Count valid store candidates (for ambiguity guard when no layer name matched)
    valid_candidate_count = 0
    for f in features:
        p = f.get('properties') or {}
        g = f.get('geometry') or {}
        poly = _to_polygon_geometry(g)
        is_closed = bool(p.get('closed')) or g.get('type') == 'Polygon'
        if not (poly and is_closed):
            continue
        # exclude obvious non-store geometry
        if p.get('hatch'):
            continue
        et = str(p.get('type') or '').upper()
        if et in ('CIRCLE', 'ELLIPSE'):
            continue
        metrics = _shape_metrics(poly.get('coordinates') or [])
        if metrics['points'] < MIN_STORE_POINTS:
            continue
        if metrics['area'] <= 0:
            continue
        if min_area and metrics['area'] < min_area:
            continue
        if max_area and metrics['area'] > max_area:
            continue
        if metrics['aspect'] > MAX_STORE_ASPECT_RATIO:
            continue
        valid_candidate_count += 1

    ambiguous = (not matched_by_name) and (valid_candidate_count > MAX_AUTO_STORE_CANDIDATES)

    out=[]
    for f in features:
        p=dict(f.get('properties') or {})
        p['_floor'] = p.get('_floor') or floor
        g=f.get('geometry') or {}
        poly = _to_polygon_geometry(g)
        is_closed = bool(p.get('closed')) or g.get('type') == 'Polygon'
        metrics = _shape_metrics(poly.get('coordinates') or []) if poly else {"area": 0.0, "points": 0, "aspect": 999.0}
        area = metrics['area']
        layer = str(p.get('layer',''))
        text_block = f"{p.get('source_block','')} {layer} {p.get('text','')}".upper()
        entity_type = str(p.get('type') or '').upper()
        kind = 'ignore'
        facility_type = None
        for ftype, keywords in FACILITY_KEYWORDS.items():
            if any(k.upper() in text_block for k in keywords):
                if g.get('type') == 'Point' or is_closed or p.get('source_block') or g.get('type') == 'LineString':
                    facility_type = ftype
                    kind = 'facility'
                    break
        if kind != 'facility' and poly and is_closed:
            is_hatch = bool(p.get('hatch'))
            is_round = entity_type in ('CIRCLE', 'ELLIPSE')
            too_few_points = metrics['points'] < MIN_STORE_POINTS
            too_small = bool(min_area and area < min_area)
            too_large = bool(max_area != float('inf') and area > max_area)
            too_thin = metrics['aspect'] > MAX_STORE_ASPECT_RATIO
            candidate_ok = not (is_hatch or is_round or too_few_points or too_small or too_large or too_thin or area <= 0)
            if store_layers:
                if layer in store_layers and candidate_ok:
                    kind = 'store'
            else:
                # No explicit store layer names: only auto-tag when not ambiguous
                if (not ambiguous) and candidate_ok:
                    kind = 'store'
        if kind == 'store':
            p['category'] = p.get('category') or _guess_category(layer)
            p['iconType'] = p.get('iconType') or _guess_icon(p['category'])
            p['name'] = p.get('name') or ''
            p['unitCode'] = p.get('unitCode') or ''
            p['kind'] = 'store'
        elif kind == 'facility':
            p['_facilityType'] = p.get('_facilityType') or facility_type or _guess_facility_type(p)
            p['facilityType'] = p['_facilityType']
            p['label'] = p.get('label') or _facility_label(p['_facilityType'])
            p['kind'] = 'facility'
        else:
            # wall/background linework
            if layer in wall_layers and not p.get('hatch') and g.get('type') in ('LineString', 'MultiLineString'):
                p['kind'] = 'wall'
                kind = 'wall'
            else:
                # don't force kind on non-detected features
                p.pop('kind', None)
        p['_kind'] = kind
        out.append({**f, 'properties': p})

    meta = {
        "storeLayersMatched": sorted(store_layers),
        "matchedByName": matched_by_name,
        "ambiguous": ambiguous,
        "candidateCount": valid_candidate_count,
        "needsLayerSelection": ambiguous,
        "detectionMessage": ("Drawing may not be a floor plan. Select store layer(s) manually." if ambiguous else None),
    }
    return out, meta


def _point_in_poly(pt, poly_coords):
    # poly_coords: [ring, ...]
    if not pt or not poly_coords:
        return False
    x, y = pt[0], pt[1]
    ring = poly_coords[0]
    inside = False
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        if ((y1 > y) != (y2 > y)):
            xinters = (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1
            if x < xinters:
                inside = not inside
    return inside


def _poly_bbox(poly_coords):
    ring = (poly_coords or [[]])[0] or []
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _point_in_bbox(pt, bbox):
    if not pt or not bbox:
        return False
    x, y = pt[0], pt[1]
    return bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]


def _dist2(a, b):
    return (a[0]-b[0])**2 + (a[1]-b[1])**2


def _apply_text_to_stores(features: list[dict]) -> list[dict]:
    """Match same-floor TEXT_STORES / TEXT_UNITS to containing store polygons."""
    stores = []
    texts = []
    for f in features:
        p = f.get('properties') or {}
        g = f.get('geometry') or {}
        kind = p.get('_kind') or p.get('kind')
        if kind == 'store':
            poly = _to_polygon_geometry(g)
            if poly:
                stores.append((f, poly))
        elif g.get('type') == 'Point' and (p.get('text') or p.get('name')):
            texts.append(f)

    used_name = set()
    used_unit = set()

    def _role(tp):
        role = str(tp.get('role') or '').upper()
        layer = str(tp.get('layer') or '').upper()
        if role in ('TEXT_STORES', 'TEXT_UNITS'):
            return role
        if layer.endswith('TEXT_STORES') or 'TEXT_STORES' in layer:
            return 'TEXT_STORES'
        if layer.endswith('TEXT_UNITS') or 'TEXT_UNITS' in layer:
            return 'TEXT_UNITS'
        return role

    for s, poly in stores:
        coords = poly.get('coordinates') or []
        if not coords:
            continue
        sp = s.setdefault('properties', {})
        s_floor = str(sp.get('_floor') or sp.get('floor') or '')
        bbox = _poly_bbox(coords)
        centroid = _geom_centroid(poly)
        cpt = centroid.get('coordinates') if isinstance(centroid, dict) else None

        def pick(role_name):
            best = None
            best_d = None
            # pass 1: inside polygon
            for i, t in enumerate(texts):
                key = (role_name, i)
                if key in (used_name if role_name == 'TEXT_STORES' else used_unit):
                    continue
                tp = t.get('properties') or {}
                tg = t.get('geometry') or {}
                pt = tg.get('coordinates')
                txt = str(tp.get('text') or tp.get('name') or '').strip()
                if not pt or not txt:
                    continue
                t_floor = str(tp.get('_floor') or tp.get('floor') or '')
                if s_floor and t_floor and s_floor != t_floor:
                    continue
                if _role(tp) != role_name:
                    continue
                if _point_in_poly(pt, coords):
                    d = _dist2(pt, cpt) if cpt else 0.0
                    if best is None or d < best_d:
                        best = (i, txt); best_d = d
            if best:
                return best
            # pass 2: nearest to centroid within bbox
            for i, t in enumerate(texts):
                key = (role_name, i)
                if key in (used_name if role_name == 'TEXT_STORES' else used_unit):
                    continue
                tp = t.get('properties') or {}
                tg = t.get('geometry') or {}
                pt = tg.get('coordinates')
                txt = str(tp.get('text') or tp.get('name') or '').strip()
                if not pt or not txt:
                    continue
                t_floor = str(tp.get('_floor') or tp.get('floor') or '')
                if s_floor and t_floor and s_floor != t_floor:
                    continue
                if _role(tp) != role_name:
                    continue
                if _point_in_bbox(pt, bbox):
                    d = _dist2(pt, cpt) if cpt else 0.0
                    if best is None or d < best_d:
                        best = (i, txt); best_d = d
            return best

        name_pick = pick('TEXT_STORES')
        if name_pick:
            sp['name'] = name_pick[1]
            used_name.add(('TEXT_STORES', name_pick[0]))

        unit_pick = pick('TEXT_UNITS')
        if unit_pick:
            sp['unitCode'] = unit_pick[1]
            used_unit.add(('TEXT_UNITS', unit_pick[0]))

        # fallback: if name is missing but a TEXT_UNITS-like code got nothing, leave name for builder fallback
        # do not guess names from unrelated text; keep "Store N" fallback in builder.
    return features


def _build_directory_from_converted(converted: dict, floor: str, staged: list[dict] | None = None) -> dict:
    # staged: [{floor, features}] already in converted/raw coords
    floor_entries = []
    if staged:
        for s in staged:
            floor_entries.append({"floor": s.get("floor") or floor, "features": s.get("features") or []})
    # include current floor (override same floor)
    current = {"floor": floor, "features": (converted.get('features') or [])}
    idx = next((i for i,e in enumerate(floor_entries) if str(e['floor']).lower()==str(floor).lower()), None)
    if idx is None: floor_entries.append(current)
    else: floor_entries[idx] = current
    floor_entries.sort(key=lambda e: str(e.get('floor','')))

    raw_features = []
    store_seq = 1
    for entry in floor_entries:
        fl = str(entry.get('floor') or floor)
        for src in (entry.get('features') or []):
            p = dict((src.get('properties') or {}))
            kind = p.get('_kind') or 'ignore'
            if kind == 'store':
                poly = _to_polygon_geometry(src.get('geometry') or {})
                if not poly: continue
                unit = str(p.get('unitCode') or '').strip() or f"{fl}-{store_seq:02d}"
                name = str(p.get('name') or '').strip() or f"Store {store_seq}"
                cat = p.get('category') or 'Other'
                raw_features.append({
                    'type':'Feature',
                    'geometry': poly,
                    'properties': {
                        'kind':'store','id':_slugify(unit),'name':name,'unitCode':unit,
                        'category':cat,'floor':fl,'iconType':p.get('iconType') or _guess_icon(cat),
                        'color':'#E6DEFA','entrance': p.get('entrance') or {'edge':'bottom','t':0.5},
                        'hours': p.get('hours') or '10:00 AM - 10:00 PM','sourceLayer': p.get('layer') or ''
                    }
                })
                store_seq += 1
            elif kind == 'facility':
                g = src.get('geometry') or {}
                pt = g if g.get('type') == 'Point' else {'type':'Point','coordinates': _geom_centroid(g)}
                ftype = p.get('_facilityType') or p.get('facilityType') or p.get('facility_type') or _guess_facility_type(p)
                connector_id = p.get('connector_id') or p.get('connectorId') or ''
                raw_features.append({
                    'type':'Feature','geometry': pt,
                    'properties': {
                        'kind':'facility','type':ftype,'floor':fl,
                        'label':p.get('label') or _facility_label(ftype),
                        'sourceLayer':p.get('layer') or '',
                        'connectorId': connector_id,
                        'blockName': p.get('block_name') or p.get('source_block') or ''
                    }
                })
            elif kind == 'wall':
                g = src.get('geometry') or {}
                if g.get('type') in ('LineString', 'MultiLineString'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'wall','floor':fl,'sourceLayer': p.get('layer') or ''}
                    })
            else:
                # keep closed shapes so they can be promoted to stores in mall.html
                poly = _to_polygon_geometry(src.get('geometry') or {})
                if poly:
                    raw_features.append({
                        'type':'Feature','geometry': poly,
                        'properties': {'kind':'shape','floor':fl,'sourceLayer': p.get('layer') or '', 'note':'Unassigned shape'}
                    })

    # add you-are-here per floor
    floors = sorted({str(e.get('floor') or floor) for e in floor_entries})
    default_floor = floor or (floors[0] if floors else 'L1')

    def _is_entrance_main(props):
        cid = str(props.get('connectorId') or '').upper()
        bname = str(props.get('blockName') or '').upper()
        ftype = str(props.get('type') or '').lower()
        label = str(props.get('label') or '').upper()
        return (ftype == 'entrance' and ('MAIN' in cid or 'MAIN' in bname or cid == 'ENTRANCE_MAIN' or bname == 'ENTRANCE_MAIN')) or bname == 'ENTRANCE_MAIN' or cid == 'MAIN' and ftype == 'entrance'

    # find entrance main point (prefer default/floor 1)
    entrance_pt = None
    entrance_cid = None
    ordered_floors = [default_floor] + [fl for fl in floors if fl != default_floor]
    for fl in ordered_floors:
        for f in raw_features:
            p = f.get('properties') or {}
            if p.get('kind') != 'facility' or str(p.get('floor')) != str(fl):
                continue
            if _is_entrance_main(p) and (f.get('geometry') or {}).get('type') == 'Point':
                entrance_pt = f['geometry']['coordinates']
                entrance_cid = str(p.get('connectorId') or '')
                break
        if entrance_pt:
            break

    for fl in floors:
        pts=[]
        floor_connectors = []
        for f in raw_features:
            p = f.get('properties') or {}
            if str(p.get('floor')) != str(fl):
                continue
            g=f.get('geometry') or {}
            if g.get('type')=='Point':
                pts.append(g['coordinates'])
                if p.get('kind') == 'facility':
                    floor_connectors.append(f)
            elif g.get('type')=='Polygon':
                pts.extend(g.get('coordinates', [[]])[0])
        you_pt = None
        # floor 1 / default floor: ENTRANCE_MAIN
        if str(fl) == str(default_floor) and entrance_pt:
            you_pt = entrance_pt
        else:
            # other floors: same connector id as entrance, else nearest connector
            if entrance_cid:
                for f in floor_connectors:
                    p = f.get('properties') or {}
                    if str(p.get('connectorId') or '') == entrance_cid and (f.get('geometry') or {}).get('type') == 'Point':
                        you_pt = f['geometry']['coordinates']
                        break
            if you_pt is None and floor_connectors:
                # nearest stairs/lift/escalator on other floors (fallback), then any facility
                if pts:
                    cx=sum(p[0] for p in pts)/len(pts); cy=sum(p[1] for p in pts)/len(pts)
                    preferred = []
                    others = []
                    for f in floor_connectors:
                        g=f.get('geometry') or {}
                        if g.get('type')!='Point': continue
                        p = f.get('properties') or {}
                        ftype = str(p.get('type') or '').lower()
                        if ftype in ('stairs','elevator','escalator'):
                            preferred.append(f)
                        else:
                            others.append(f)
                    pool = preferred or others
                    best=None; best_d=None
                    for f in pool:
                        g=f.get('geometry') or {}
                        d=_dist2(g['coordinates'], [cx,cy])
                        if best is None or d < best_d:
                            best=g['coordinates']; best_d=d
                    you_pt = best
            if you_pt is None and entrance_pt and str(fl) == str(default_floor):
                you_pt = entrance_pt
        if you_pt is None and pts:
            cx=sum(p[0] for p in pts)/len(pts); cy=sum(p[1] for p in pts)/len(pts)
            you_pt = [cx,cy]
        if you_pt:
            raw_features.append({'type':'Feature','geometry':{'type':'Point','coordinates':you_pt},'properties':{'kind':'poi','type':'you-are-here','floor':fl,'label':'You are here'}})

    normalized = _normalize_features_to_mall(raw_features) if raw_features else raw_features
    return {
        'type':'FeatureCollection',
        'properties': {'title':'Mall Directory','defaultFloor':default_floor,'source':'cad2map'},
        'features': normalized
    }


# -------------------- existing convert endpoint (backward compatible) --------------------
@app.post("/api/convert")
async def api_convert(
    file: UploadFile = File(...),
    epsg: int | None = Form(None),
    unit_scale: float = Form(1.0),
    offset_x: float = Form(0.0),
    offset_y: float = Form(0.0),
    coordinate_mode: str = Form("epsg"),
    rotation_deg: float = Form(0.0),
):
    suffix = Path(file.filename or "").suffix.lower()
    if not is_supported(suffix):
        supported = ", ".join(supported_extensions())
        raise HTTPException(400, f"Upload a supported CAD file ({supported})")
    if unit_scale <= 0:
        raise HTTPException(400, "unit_scale must be positive")

    mode = (coordinate_mode or "epsg").lower()
    if mode not in ("epsg", "indoor"):
        raise HTTPException(400, "coordinate_mode must be 'epsg' or 'indoor'")
    if mode == "epsg" and epsg is None:
        raise HTTPException(400, "EPSG code is required for real-world (EPSG) mode")

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large (50 MB max)")

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"upload{suffix}"
        path.write_bytes(data)
        try:
            result = convert(
                path,
                epsg=epsg,
                unit_scale=unit_scale,
                offset_x=offset_x,
                offset_y=offset_y,
                coordinate_mode=mode,
                rotation_deg=rotation_deg,
            )
            # detect stores/facilities for UI feedback
            result['features'], detect_meta = _auto_tag_features(result.get('features') or [], 'L1')
            stores_found = sum(1 for f in result.get('features',[]) if (f.get('properties') or {}).get('_kind') == 'store')
            facilities_found = sum(1 for f in result.get('features',[]) if (f.get('properties') or {}).get('_kind') == 'facility')
            result.setdefault('cad', {})['stores_found'] = stores_found
            result['cad']['facilities_found'] = facilities_found
            result['cad']['needsLayerSelection'] = bool(detect_meta.get('needsLayerSelection'))
            if detect_meta.get('detectionMessage'):
                result['cad']['detectionMessage'] = detect_meta.get('detectionMessage')
            return result
        except ConversionError as exc:
            raise HTTPException(422, str(exc))


@app.get("/api/crs/{epsg}")
def crs_info(epsg: int):
    """Look up a CRS name so the UI can confirm the user's EPSG choice."""
    try:
        crs = CRS.from_epsg(epsg)
    except Exception:
        raise HTTPException(404, f"Unknown EPSG code {epsg}")
    unit = crs.axis_info[0].unit_name if crs.axis_info else ""
    return {"epsg": epsg, "name": crs.name, "unit": unit, "projected": crs.is_projected}


# -------------------- project endpoints --------------------
@app.post("/api/projects")
async def create_project(
    file: UploadFile = File(...),
    floor: str = Form("L1"),
    coordinate_mode: str = Form("indoor"),
    unit_scale: float = Form(1.0),
    offset_x: float = Form(0.0),
    offset_y: float = Form(0.0),
    rotation_deg: float = Form(0.0),
    epsg: int | None = Form(None),
    name: str = Form(""),
):
    suffix = Path(file.filename or "").suffix.lower()
    if not is_supported(suffix):
        supported = ", ".join(supported_extensions())
        raise HTTPException(400, f"Upload a supported CAD file ({supported})")
    if unit_scale <= 0:
        raise HTTPException(400, "unit_scale must be positive")
    mode = (coordinate_mode or "indoor").lower()
    if mode not in ("epsg", "indoor"):
        raise HTTPException(400, "coordinate_mode must be 'epsg' or 'indoor'")
    if mode == "epsg" and epsg is None:
        raise HTTPException(400, "EPSG code is required for real-world (EPSG) mode")

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large (50 MB max)")

    pid = _project_id()
    pdir = _project_dir(pid)
    (pdir / "source").mkdir(parents=True, exist_ok=True)

    safe_source = _safe_name(file.filename or f"upload{suffix}", f"upload{suffix}")
    source_path = pdir / "source" / safe_source
    source_path.write_bytes(data)

    try:
        converted = convert(
            source_path,
            epsg=epsg,
            unit_scale=unit_scale,
            offset_x=offset_x,
            offset_y=offset_y,
            coordinate_mode=mode,
            rotation_deg=rotation_deg,
        )
    except ConversionError as exc:
        # clean up
        try:
            for child in sorted(pdir.rglob('*'), reverse=True):
                if child.is_file(): child.unlink()
            for child in sorted(pdir.rglob('*'), reverse=True):
                if child.is_dir(): child.rmdir()
            if pdir.exists(): pdir.rmdir()
        except Exception:
            pass
        raise HTTPException(422, str(exc))

    floor_name = (floor or "L1").strip() or "L1"
    detect_meta = {}
    # Multi-floor import (e.g. IFC storeys / PDF pages): stage all floors.
    imported_floors = converted.get("floors") if isinstance(converted.get("floors"), list) else None

    # Single DXF with floor-prefixed layers (Part 1): split by feature.properties.floor
    if not imported_floors:
        by_floor = {}
        for f in (converted.get("features") or []):
            fl = ((f.get("properties") or {}).get("floor") or (f.get("properties") or {}).get("_floor"))
            if fl:
                by_floor.setdefault(str(fl), []).append(f)
        if len(by_floor) > 1:
            imported_floors = []
            for fname in sorted(by_floor.keys(), key=lambda x: (len(x), x)):
                imported_floors.append({"name": fname, "features": by_floor[fname]})

    staged_floors = []
    if imported_floors and len(imported_floors) > 1:
        metas = []
        for i, fl in enumerate(imported_floors):
            fname = str(fl.get("name") or f"Floor {i+1}").strip() or f"Floor {i+1}"
            feats = (fl.get("converted") or {}).get("features") if isinstance(fl.get("converted"), dict) else fl.get("features")
            feats, meta = _auto_tag_features(list(feats or []), fname)
            feats = _apply_text_to_stores(feats)
            metas.append(meta)
            staged_floors.append({"floor": fname, "features": feats})
        # use first floor as current converted for backward compat
        floor_name = staged_floors[0]["floor"]
        converted = imported_floors[0].get("converted") if isinstance(imported_floors[0].get("converted"), dict) else converted
        converted = dict(converted)
        converted["features"] = staged_floors[0]["features"]
        detect_meta = metas[0] if metas else {}
        detect_meta["needsLayerSelection"] = any(m.get("needsLayerSelection") for m in metas)
        if detect_meta["needsLayerSelection"]:
            detect_meta["detectionMessage"] = "Drawing may not be a floor plan. Select store layer(s) manually."
    else:
        converted['features'], detect_meta = _auto_tag_features(converted.get('features') or [], floor_name)
        converted['features'] = _apply_text_to_stores(converted.get('features') or [])
    _write_json(pdir / "converted.geojson", converted)

    directory = _build_directory_from_converted(converted, floor_name, staged=staged_floors)
    _write_json(pdir / "directory.geojson", directory)

    manifest = {
        "id": pid,
        "name": (name or Path(safe_source).stem or f"Project {pid}").strip(),
        "createdAt": _now_iso(),
        "updatedAt": _now_iso(),
        "sourceFile": safe_source,
        "floor": floor_name,
        "coordinateMode": mode,
        "placement": {
            "unitScale": unit_scale,
            "offsetX": offset_x,
            "offsetY": offset_y,
            "rotationDeg": rotation_deg,
            "epsg": epsg,
        },
        "stagedFloors": staged_floors,
        "lastView": "directory" if any(f.get('properties',{}).get('kind')=='store' for f in directory.get('features',[])) else "review",
        "files": {
            "source": f"source/{safe_source}",
            "converted": "converted.geojson",
            "directory": "directory.geojson",
        }
    }
    _save_manifest(pid, manifest)

    stores_count = sum(1 for f in directory.get('features',[]) if f.get('properties',{}).get('kind')=='store')
    needs_layer_selection = bool(detect_meta.get('needsLayerSelection')) or (stores_count == 0)
    detection_message = detect_meta.get('detectionMessage')
    if not detection_message and stores_count == 0:
        detection_message = "No stores detected. Select store layer(s) manually."
    return {
        "project": manifest,
        "projectId": pid,
        "storesDetected": stores_count,
        "directory": directory,
        "converted": converted,
        "floors": [{"name": sf["floor"], "featureCount": len(sf.get("features") or [])} for sf in staged_floors] if staged_floors else [],
        "needsLayerSelection": needs_layer_selection if stores_count == 0 else False,
        "detectionMessage": detection_message if stores_count == 0 else None,
    }


@app.get("/api/projects")
def list_projects():
    return {"projects": _list_projects()}


@app.get("/api/projects/{project_id}")
def get_project(project_id: str):
    manifest = _load_manifest(project_id)
    return {"project": manifest}


@app.get("/api/projects/{project_id}/converted.geojson")
def get_project_converted(project_id: str):
    p = _project_dir(project_id) / "converted.geojson"
    if not p.exists(): raise HTTPException(404, "Converted file not found")
    return json.loads(p.read_text(encoding="utf-8"))


@app.get("/api/projects/{project_id}/directory.geojson")
def get_project_directory(project_id: str):
    p = _project_dir(project_id) / "directory.geojson"
    if not p.exists(): raise HTTPException(404, "Directory file not found")
    return json.loads(p.read_text(encoding="utf-8"))



@app.get("/api/projects/{project_id}/model")
def get_project_model(project_id: str, prefix: str | None = None):
    pdir = _project_dir(project_id)
    if not pdir.exists():
        raise HTTPException(404, "Project not found")
    try:
        from model_builder import build_model_for_project
        model = build_model_for_project(pdir, prefix_pattern=prefix)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"Model build failed: {exc}")
    return model

@app.post("/api/projects/save")
def save_project_alias(payload: dict = Body(...)):
    # Alias for convenience: {projectId, ...payload}
    project_id = payload.get('projectId') or payload.get('id')
    if not project_id:
        raise HTTPException(400, 'projectId is required')
    return update_project(project_id, payload)

@app.put("/api/projects/{project_id}")
def update_project(project_id: str, payload: dict = Body(...)):
    manifest = _load_manifest(project_id)
    # allowed updates
    if "name" in payload and isinstance(payload["name"], str) and payload["name"].strip():
        manifest["name"] = payload["name"].strip()[:120]
    if "floor" in payload and isinstance(payload["floor"], str):
        manifest["floor"] = payload["floor"].strip() or manifest.get("floor") or "L1"
    if "placement" in payload and isinstance(payload["placement"], dict):
        manifest["placement"] = {**(manifest.get("placement") or {}), **payload["placement"]}
    if "stagedFloors" in payload and isinstance(payload["stagedFloors"], list):
        manifest["stagedFloors"] = payload["stagedFloors"]
    if "lastView" in payload and payload["lastView"] in ("directory","review"):
        manifest["lastView"] = payload["lastView"]
    if "storeLayerNames" in payload and isinstance(payload["storeLayerNames"], list):
        manifest["storeLayerNames"] = [str(x) for x in payload["storeLayerNames"]]
    if "wallLayerNames" in payload and isinstance(payload["wallLayerNames"], list):
        manifest["wallLayerNames"] = [str(x) for x in payload["wallLayerNames"]]

    pdir = _project_dir(project_id)
    if "converted" in payload and isinstance(payload["converted"], dict):
        _write_json(pdir / "converted.geojson", payload["converted"])
    if "directory" in payload and isinstance(payload["directory"], dict):
        _write_json(pdir / "directory.geojson", payload["directory"])
    if "directoryExport" in payload:
        _write_json(pdir / "directory-export.json", payload["directoryExport"])

    _save_manifest(project_id, manifest)
    return {"ok": True, "project": manifest}


@app.post("/api/projects/{project_id}/build")
def build_project_directory(project_id: str, payload: dict = Body({})):
    manifest = _load_manifest(project_id)
    pdir = _project_dir(project_id)
    converted = payload.get("converted") if isinstance(payload.get("converted"), dict) else _read_json(pdir / "converted.geojson", None)
    if not converted:
        raise HTTPException(400, "No converted data found for project")
    # persist converted if provided
    if isinstance(payload.get("converted"), dict):
        _write_json(pdir / "converted.geojson", converted)
    floor = (payload.get("floor") or manifest.get("floor") or "L1")
    floor = str(floor).strip() or "L1"
    staged = payload.get("stagedFloors") if isinstance(payload.get("stagedFloors"), list) else (manifest.get("stagedFloors") or [])
    store_layer_names = payload.get("storeLayerNames") if isinstance(payload.get("storeLayerNames"), list) else manifest.get("storeLayerNames")
    wall_layer_names = payload.get("wallLayerNames") if isinstance(payload.get("wallLayerNames"), list) else manifest.get("wallLayerNames")
    if wall_layer_names is not None:
        manifest["wallLayerNames"] = [str(x) for x in wall_layer_names]
    if store_layer_names or wall_layer_names:
        if store_layer_names:
            manifest["storeLayerNames"] = [str(x) for x in store_layer_names]
        converted['features'], _detect_meta = _auto_tag_features(
            converted.get('features') or [], floor,
            store_layer_names=[str(x) for x in store_layer_names] if store_layer_names else None,
            wall_layer_names=[str(x) for x in wall_layer_names] if wall_layer_names else None,
        )
        _write_json(pdir / "converted.geojson", converted)
    directory = _build_directory_from_converted(converted, floor, staged=staged)
    _write_json(pdir / "directory.geojson", directory)
    manifest["floor"] = floor
    manifest["stagedFloors"] = staged
    manifest["lastView"] = "directory"
    _save_manifest(project_id, manifest)
    stores_count = sum(1 for f in directory.get('features',[]) if f.get('properties',{}).get('kind')=='store')
    return {"ok": True, "project": manifest, "directory": directory, "storesDetected": stores_count}


@app.post("/api/projects/{project_id}/snapshot")
def snapshot_project(project_id: str, payload: dict = Body({})):
    manifest = _load_manifest(project_id)
    name = str(payload.get("name") or manifest.get("name") or "Snapshot").strip()[:120]
    pdir = _project_dir(project_id)
    snap_dir = pdir / "snapshots"
    snap_dir.mkdir(exist_ok=True)
    snap_id = _project_id()
    snap = {
        "snapshotId": snap_id,
        "name": name,
        "createdAt": _now_iso(),
        "manifest": manifest,
        "converted": _read_json(pdir / "converted.geojson", None),
        "directory": _read_json(pdir / "directory.geojson", None),
    }
    _write_json(snap_dir / f"{snap_id}.json", snap)
    return {"ok": True, "snapshotId": snap_id, "name": name}


@app.post("/api/classify-layers")
def classify_layers(payload: dict = Body(...)):
    """Optional: classify CAD layer names using Gemini or Anthropic (env var key)."""
    import os
    import urllib.request
    import urllib.error

    provider = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    gemini_key = os.environ.get("GEMINI_API_KEY")
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    if not provider:
        provider = "anthropic" if anthropic_key else ("gemini" if gemini_key else "")

    if provider not in ("gemini", "anthropic"):
        raise HTTPException(400, "No AI key set. Set GEMINI_API_KEY (recommended/free tier) or ANTHROPIC_API_KEY. This step is optional.")

    layers = payload.get("layers") or []
    if not isinstance(layers, list) or not layers:
        raise HTTPException(400, "Provide layers: [{name, count}]")

    clean = []
    for l in layers[:200]:
        if isinstance(l, dict):
            clean.append({"name": str(l.get("name", ""))[:120], "count": int(l.get("count") or 0)})
        else:
            clean.append({"name": str(l)[:120], "count": 0})

    prompt = (
        "Classify these CAD layer names for an indoor mall floor plan. "
        "Return JSON only (no markdown) with this shape: "
        '{"layers":[{"name":"...","kind":"store|wall|facility|other",'
        '"suggestedCategory":"Fashion|Tech|Beauty|Food|Kids|Lifestyle|Services|Other",'
        '"suggestedIcon":"fashion|tech|beauty|food|kids|home|lifestyle|services"}]}\n'
        "Rules: kind=store for shop/unit/tenant/lease/retail spaces. "
        "kind=facility for restroom/toilet/stairs/lift/elevator/escalator. "
        "kind=wall for walls/columns/structure. kind=other for unknown.\n"
        "Layers:\n" + json.dumps(clean, ensure_ascii=False)
    )

    text = ""
    try:
        if provider == "gemini":
            if not gemini_key:
                raise HTTPException(400, "GEMINI_API_KEY is not set.")
            model = os.environ.get("GEMINI_MODEL", "gemini-1.5-flash")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
            body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1200},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"content-type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            for cand in out.get("candidates", []):
                content = cand.get("content") or {}
                for part in content.get("parts", []):
                    if "text" in part:
                        text += part.get("text", "")

        else:  # anthropic
            if not anthropic_key:
                raise HTTPException(400, "ANTHROPIC_API_KEY is not set.")
            body = {
                "model": os.environ.get("ANTHROPIC_MODEL", "claude-3-5-haiku-latest"),
                "max_tokens": 1200,
                "messages": [{"role": "user", "content": prompt}],
            }
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "content-type": "application/json",
                    "x-api-key": anthropic_key,
                    "anthropic-version": "2023-06-01",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            for part in out.get("content", []):
                if part.get("type") == "text":
                    text += part.get("text", "")

    except HTTPException:
        raise
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:500]
        raise HTTPException(502, f"AI API error: {detail}")
    except Exception as e:
        raise HTTPException(502, f"AI API request failed: {e}")

    text = text.strip()
    try:
        parsed = json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise HTTPException(502, "AI returned non-JSON output")
        parsed = json.loads(m.group(0))

    if not isinstance(parsed, dict) or not isinstance(parsed.get("layers"), list):
        raise HTTPException(502, "AI returned unexpected JSON shape")
    return {"suggestions": parsed["layers"], "provider": provider}


@app.post("/api/trace-suggest")
async def trace_suggest(file: UploadFile = File(...)):
    """Optional: suggest store outlines/names from a plan image using Anthropic."""
    import os
    import base64
    import urllib.request
    import urllib.error

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    if not anthropic_key:
        raise HTTPException(400, "No AI key set. Set ANTHROPIC_API_KEY to use AI suggestions. This feature is optional.")

    data = await file.read(10 * 1024 * 1024)
    if not data:
        raise HTTPException(400, "Empty image file.")
    content_type = file.content_type or "image/png"
    if content_type not in ("image/png", "image/jpeg", "image/webp"):
        # try to guess
        suffix = Path(file.filename or "").suffix.lower()
        content_type = {" .jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(suffix, "image/png")

    b64 = base64.b64encode(data).decode("ascii")
    prompt = (
        "Look at this floor plan image. Suggest store/room outline polygons and names. "
        "Return JSON only (no markdown) with shape: "
        "{\"suggestions\":[{\"properties\":{\"name\":\"Store name\",\"kind\":\"store\",\"unitCode\":\"A1\"},"
        "\"geometry\":{\"type\":\"Polygon\",\"coordinates\":[[[x,y],[x,y],[x,y],[x,y]]]}}]}"
        " Use image pixel coordinates (origin top-left, x to right, y down). "
        "Only include clear store/room candidates. If unsure, return {\"suggestions\":[]}."
    )
    body = {
        "model": os.environ.get("ANTHROPIC_MODEL", "claude-3-5-haiku-latest"),
        "max_tokens": 1600,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": content_type, "data": b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "content-type": "application/json",
            "x-api-key": anthropic_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:500]
        raise HTTPException(502, f"AI API error: {detail}")
    except Exception as e:
        raise HTTPException(502, f"AI API request failed: {e}")

    text = ""
    for part in out.get("content", []):
        if part.get("type") == "text":
            text += part.get("text", "")
    text = text.strip()
    try:
        parsed = json.loads(text)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            return {"suggestions": [], "raw": text[:500]}
        parsed = json.loads(m.group(0))
    suggestions = parsed.get("suggestions") if isinstance(parsed, dict) else []
    if not isinstance(suggestions, list):
        suggestions = []
    return {"suggestions": suggestions}


@app.middleware("http")
async def add_utf8_charset(request, call_next):
    response = await call_next(request)
    ct = response.headers.get("content-type", "")
    if ct.startswith("text/") and "charset=" not in ct.lower():
        response.headers["content-type"] = ct + "; charset=utf-8"
    return response


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html", media_type="text/html; charset=utf-8")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

