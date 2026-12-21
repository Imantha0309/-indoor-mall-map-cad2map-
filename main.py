"""FastAPI server: upload a DXF/DWG, get GeoJSON back, view it on a map."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pyproj import CRS

from config import (
    COLUMN_BLOCK_KEYWORDS,
    DEFAULT_CATEGORY_COLORS,
    DOUBLE_DOOR_KEYWORDS,
    DOOR_BLOCK_KEYWORDS,
    ELECTRICAL_BLOCK_KEYWORDS,
    FACILITY_KEYWORDS,
    FLOOR_ROLE_NAMES,
    FURNITURE_BLOCK_KEYWORDS,
    FURNITURE_LAYER_KEYWORDS,
    MAX_AUTO_STORE_CANDIDATES,
    MAX_STORE_AREA_BBOX_RATIO,
    MAX_STORE_ASPECT_RATIO,
    MAX_UPLOAD_BYTES,
    MIN_STORE_AREA_BBOX_RATIO,
    MIN_STORE_POINTS,
    SLIDING_DOOR_KEYWORDS,
    STORE_LAYER_KEYWORDS,
    WALL_LAYER_KEYWORDS,
    WINDOW_BLOCK_KEYWORDS,
    floor_sort_key,
    norm_floor_id,
)
from importers import ConversionError, convert, is_supported, supported_extensions

BASE = Path(__file__).parent


def _default_projects_dir() -> Path:
    """Project store location.

    CAD2MAP_PROJECTS_DIR wins when set. Otherwise use ./projects, falling back
    to a temp directory on read-only filesystems (serverless hosts mount the
    application code read-only).
    """
    env = os.environ.get("CAD2MAP_PROJECTS_DIR")
    if env:
        p = Path(env)
        p.mkdir(parents=True, exist_ok=True)
        return p
    local = BASE / "projects"
    try:
        local.mkdir(parents=True, exist_ok=True)
        return local
    except OSError:
        tmp = Path(tempfile.gettempdir()) / "cad2map-projects"
        tmp.mkdir(parents=True, exist_ok=True)
        return tmp


PROJECTS_DIR = _default_projects_dir()

app = FastAPI(title="CAD to Map")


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


def _floor_file_path(pdir: Path, rel_file: str) -> Path | None:
    if not rel_file or not isinstance(rel_file, str):
        return None
    floors_dir = (pdir / "floors").resolve()
    target = (pdir / rel_file).resolve()
    if floors_dir not in target.parents:
        return None
    return target


def _write_staged_floors(pdir: Path, staged_floors: list[dict], existing: list[dict] | None = None) -> list[dict]:
    """Persist each staged floor's features in floors/<slug>.geojson; return lightweight metadata."""
    floors_dir = pdir / "floors"
    existing_by_floor = {
        str(e.get("floor") or "").lower(): e
        for e in (existing or [])
        if isinstance(e, dict)
    }
    meta_list: list[dict] = []
    used_slugs: set[str] = set()
    kept_files: set[Path] = set()

    for idx, entry in enumerate(staged_floors or []):
        if not isinstance(entry, dict):
            continue
        fl_name = str(entry.get("floor") or f"Floor {idx + 1}").strip() or f"Floor {idx + 1}"
        if isinstance(entry.get("features"), list):
            feats = entry["features"]
            base_slug = _slugify(fl_name)
            slug = base_slug
            n = 2
            while slug in used_slugs:
                slug = f"{base_slug}-{n}"
                n += 1
            used_slugs.add(slug)
            rel_file = f"floors/{slug}.geojson"
            target = pdir / rel_file
            floors_dir.mkdir(parents=True, exist_ok=True)
            _write_json(target, {"type": "FeatureCollection", "floor": fl_name, "features": feats})
            kept_files.add(target.resolve())
            meta_list.append({
                "floor": fl_name,
                "file": rel_file,
                "sourceFile": str(entry.get("sourceFile") or ""),
                "featureCount": len(feats),
                "storeCount": sum(1 for f in feats if (f.get("properties") or {}).get("_kind") == "store"),
                "facilityCount": sum(1 for f in feats if (f.get("properties") or {}).get("_kind") == "facility"),
            })
        else:
            # Metadata-only stub: keep existing file on disk if valid
            rel_file = entry.get("file") or (existing_by_floor.get(fl_name.lower()) or {}).get("file")
            target = _floor_file_path(pdir, rel_file) if rel_file else None
            if target and target.exists():
                kept_files.add(target.resolve())
                meta_list.append({
                    "floor": fl_name,
                    "file": rel_file,
                    "sourceFile": str(entry.get("sourceFile") or ""),
                    "featureCount": int(entry.get("featureCount") or 0),
                    "storeCount": int(entry.get("storeCount") or 0),
                    "facilityCount": int(entry.get("facilityCount") or 0),
                })

    # Clean up orphaned floor files
    if floors_dir.exists():
        for child in floors_dir.glob("*.geojson"):
            if child.resolve() not in kept_files:
                try:
                    child.unlink()
                except Exception:
                    pass
    return meta_list


def _load_staged_floors(pdir: Path, manifest_staged: list[dict] | None) -> list[dict]:
    """Load staged floors with features from separate floor files or legacy inline entries."""
    out: list[dict] = []
    for entry in (manifest_staged or []):
        if not isinstance(entry, dict):
            continue
        fl_name = str(entry.get("floor") or "L1")
        if isinstance(entry.get("features"), list):
            out.append({"floor": fl_name, "features": entry["features"]})
            continue
        rel_file = entry.get("file")
        target = _floor_file_path(pdir, rel_file) if rel_file else None
        if target and target.exists():
            data = _read_json(target, {})
            feats = data.get("features") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            out.append({"floor": fl_name, "features": feats or []})
    return out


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


_ROOM_CATEGORY_RULES = [
    ("Bathroom", ["BATH", "WC", "TOILET", "RESTROOM", "WASHROOM", "SHOWER"]),
    ("Bedroom", ["BED", "DORM"]),
    ("Kitchen", ["KITCHEN", "COOK", "KITCH"]),
    ("Dining", ["DINING", "COMEDOR"]),
    ("Living", ["LIVING", "LOUNGE", "LOBBY", "WAITING", "SALON", "SALA"]),
    ("Office", ["OFFICE", "ADMIN", "CONSULT", "EXAM", "STAFF", "OFICINA"]),
    ("Meeting", ["MEETING", "CONFERENCE", "JUNTA"]),
    ("Reception", ["RECEPTION", "RECEPCION"]),
    ("Corridor", ["CORRIDOR", "HALL", "PASSAGE", "PASILLO"]),
    ("Storage", ["STORAGE", "STORE ROOM", "DEPOSIT", "ALMACEN"]),
    ("Laundry", ["LAUNDRY", "LAVANDERIA"]),
    ("Garage", ["GARAGE", "PARKING", "GARAJE"]),
    ("Balcony", ["BALCONY", "TERRACE", "TERRAZA", "BALCON"]),
    ("Restricted", ["RESTRICTED", "PRIVATE", "AUTHORIZED"]),
    ("Food", ["FOOD", "CAFE", "RESTAURANT"]),
    ("Tech", ["TECH"]),
    ("Beauty", ["BEAUTY"]),
    ("Kids", ["KID"]),
    ("Services", ["SERVICE"]),
]


def _guess_category(layer_name: str) -> str:
    n = str(layer_name or "").upper()
    for cat, words in _ROOM_CATEGORY_RULES:
        if any(w in n for w in words):
            return cat
    return "Unassigned"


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
    return {"restroom":"Restroom","stairs":"Stairs","elevator":"Elevator","escalator":"Escalator","info":"Info","entrance":"Entrance","door":"Door"}.get(t, "Facility")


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


_FACILITY_BLOCK_TOKENS = {
    "WC": "restroom", "TOILET": "restroom", "RESTROOM": "restroom", "WASHROOM": "restroom", "BATHROOM": "restroom",
    "STAIR": "stairs", "STAIRS": "stairs", "STEP": "stairs",
    "LIFT": "elevator", "ELEVATOR": "elevator", "ELEV": "elevator",
    "ESC": "escalator", "ESCALATOR": "escalator",
    "ENTRANCE": "entrance", "ENTRY": "entrance", "INFO": "info",
    "DOOR": "door", "PUERTA": "door", "PORTE": "door", "PORTA": "door",
}


def _facility_type_from_props(props: dict) -> str | None:
    """Structured facility detection: block-name prefix or FACILITIES layer role.

    Only INSERT entities are classified by block name - exploded block parts
    inherit the block name but are linework, not facilities. Free text such as
    "Faucet - Bathroom front" must not become a restroom, so keyword substrings
    only apply to layer/text when there is no block name.
    """
    role = str(props.get('role') or '').upper()
    if role == 'FACILITIES':
        return _guess_facility_type(props)
    block = str(props.get('source_block') or props.get('block_name') or '').upper().strip()
    if block:
        if str(props.get('type') or '').upper() != 'INSERT':
            return None
        m = re.match(r'^([A-Z]+)\d*(?:[_\s\-]|$)', block)
        token = m.group(1) if m else ''
        return _FACILITY_BLOCK_TOKENS.get(token)
    haystack = f"{role} {props.get('layer') or ''} {props.get('text') or ''}".upper()
    for ftype, keywords in FACILITY_KEYWORDS.items():
        if any(k.upper() in haystack for k in keywords):
            return ftype
    return None


def _is_furniture(props: dict) -> bool:
    """Furniture / architectural symbols are never rooms or facilities."""
    layer = str(props.get('layer') or '').upper()
    block = str(props.get('source_block') or props.get('block_name') or '').upper()
    if any(k in layer for k in FURNITURE_LAYER_KEYWORDS):
        return True
    return bool(block) and any(k in block for k in FURNITURE_BLOCK_KEYWORDS)


_FURNITURE_TOKENS = {
    'BED': 'bed', 'CAMA': 'bed', 'SOFA': 'sofa', 'COUCH': 'sofa', 'SILLON': 'sofa',
    'TABLE': 'table', 'MESA': 'table', 'CHAIR': 'chair', 'SILLA': 'chair',
    'WARDROBE': 'wardrobe', 'ARMARIO': 'wardrobe', 'CLOSET': 'wardrobe',
    'CABINET': 'cabinet', 'GABINETE': 'cabinet', 'FRIDGE': 'refrigerator',
    'REFRIGERATOR': 'refrigerator', 'NEVERA': 'refrigerator', 'REFRIGERADOR': 'refrigerator',
    'STOVE': 'stove', 'COCINA': 'stove', 'OVEN': 'stove', 'HORNO': 'stove',
    'SINK': 'sink', 'LAVABO': 'sink', 'LAVADERO': 'sink', 'LAVAMANOS': 'sink',
    'DESK': 'desk', 'ESCRITORIO': 'desk', 'TELEVISION': 'tv', 'TV': 'tv',
    'TOILET': 'toilet', 'WC': 'toilet', 'INODORO': 'toilet',
    'SHOWER': 'shower', 'DUCHA': 'shower',
}
_FACILITY_TOKENS = {
    'STAIR': 'stairs', 'ESCALERA': 'stairs', 'LIFT': 'elevator', 'ELEVATOR': 'elevator',
    'ASCENSOR': 'elevator', 'ESCALATOR': 'escalator', 'MECANICA': 'escalator',
    'WC': 'restroom', 'TOILET': 'restroom', 'RESTROOM': 'restroom', 'BANO': 'restroom', 'BAÑO': 'restroom',
    'SHOWER': 'shower', 'DUCHA': 'shower', 'LAVABO': 'basin', 'SINK': 'basin',
    'LAVAMANOS': 'basin', 'FIRE': 'fire_extinguisher', 'EXTINGUISHER': 'fire_extinguisher',
    'EXTINTOR': 'fire_extinguisher', 'EMERGENCY': 'emergency_exit', 'EXIT': 'emergency_exit',
    'SALIDA': 'emergency_exit', 'RAMP': 'ramp', 'RAMPA': 'ramp', 'ENTRANCE': 'entrance',
    'INFO': 'info',
}
_ELECTRICAL_TOKENS = {
    'OUTLET': 'outlet', 'SOCKET': 'outlet', 'TOMACORRIENTE': 'outlet', 'ENCHUFE': 'outlet',
    'SWITCH': 'switch', 'INTERRUPTOR': 'switch', 'APAGADOR': 'switch',
    'PANEL': 'panel', 'TABLERO': 'panel', 'LUMINARIA': 'light', 'LIGHT': 'light',
}


def _token_subtype(text: str, mapping: dict) -> str:
    t = str(text or "").upper()
    best, best_len = "", 0
    for token, subtype in mapping.items():
        if token in t and len(token) > best_len:
            best, best_len = subtype, len(token)
    return best


def _element_from_props(props: dict) -> tuple[str, str]:
    """Classify a CAD entity from block name and layer evidence.

    Returns (entityClass, elementType). Furniture and windows are never
    facilities; doors are facilities with a door subtype.
    """
    block = str(props.get('source_block') or props.get('block_name') or '').upper()
    layer = str(props.get('layer') or '').upper()
    hay = f"{block} {layer}"
    if _is_furniture(props):
        return 'furniture', _token_subtype(hay, _FURNITURE_TOKENS) or 'furniture'
    if block and any(k in block for k in DOOR_BLOCK_KEYWORDS):
        if any(k in block for k in DOUBLE_DOOR_KEYWORDS):
            return 'door', 'door:double'
        if any(k in block for k in SLIDING_DOOR_KEYWORDS):
            return 'door', 'door:sliding'
        return 'door', 'door:single'
    if any(k in hay for k in WINDOW_BLOCK_KEYWORDS):
        return 'window', 'window'
    if any(k in hay for k in COLUMN_BLOCK_KEYWORDS):
        return 'column', 'column'
    if any(k in hay for k in ELECTRICAL_BLOCK_KEYWORDS):
        return 'electrical', _token_subtype(hay, _ELECTRICAL_TOKENS) or 'electrical'
    fac = _token_subtype(block, _FACILITY_TOKENS)
    if fac:
        return 'facility', fac
    return 'other', ''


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
    explicit_store_layers = bool(store_layer_names)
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

    def _is_excluded_wall_layer(layer_name: str) -> bool:
        return (layer_name in wall_layers) and (not explicit_store_layers or layer_name not in store_layers)

    drawing_bbox_area = _drawing_bbox_area(features)
    min_area = drawing_bbox_area * MIN_STORE_AREA_BBOX_RATIO if drawing_bbox_area > 0 else 0.0
    max_area = drawing_bbox_area * MAX_STORE_AREA_BBOX_RATIO if drawing_bbox_area > 0 else float('inf')

    # Count valid store candidates (for ambiguity guard when no layer name matched)
    valid_candidate_count = 0
    for f in features:
        p = f.get('properties') or {}
        g = f.get('geometry') or {}
        layer = str(p.get('layer', ''))
        if _is_excluded_wall_layer(layer):
            continue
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
        entity_type = str(p.get('type') or '').upper()
        kind = 'ignore'
        entity_class = 'other'
        element_class, element_type = _element_from_props(p)
        furniture = element_class == 'furniture'
        facility_type = None
        if element_class == 'door':
            facility_type = 'door'
            p['doorType'] = element_type.split(':')[1] if ':' in element_type else 'single'
        elif element_class == 'facility':
            facility_type = element_type
        elif not furniture:
            facility_type = _facility_type_from_props(p)
        if facility_type and (g.get('type') == 'Point' or is_closed or p.get('source_block') or g.get('type') == 'LineString'):
            kind = 'facility'
            entity_class = 'facility'
            p['elementType'] = p.get('elementType') or facility_type
        elif furniture:
            entity_class = 'furniture'
            p['furnitureType'] = element_type
        elif element_class in ('window', 'column', 'electrical'):
            entity_class = element_class
            p['elementType'] = element_type
        elif poly and is_closed:
            is_wall_layer = _is_excluded_wall_layer(layer)
            is_hatch = bool(p.get('hatch'))
            is_round = entity_type in ('CIRCLE', 'ELLIPSE')
            too_few_points = metrics['points'] < MIN_STORE_POINTS
            too_small = bool(min_area and area < min_area)
            too_large = bool(max_area != float('inf') and area > max_area)
            too_thin = metrics['aspect'] > MAX_STORE_ASPECT_RATIO
            candidate_ok = not (is_wall_layer or is_hatch or is_round or too_few_points or too_small or too_large or too_thin or area <= 0)
            if store_layers:
                if layer in store_layers and candidate_ok:
                    kind = 'store'
                    entity_class = 'room'
                elif layer in wall_layers:
                    entity_class = 'wall'
            elif layer in wall_layers:
                entity_class = 'wall'
            elif candidate_ok:
                # No layer-name evidence: never auto-classify a room; expose it for review.
                p['spaceCandidate'] = True
                p['needsReview'] = True
                p['confidence'] = 0.5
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
                entity_class = 'wall'
            else:
                # don't force kind on non-detected features
                p.pop('kind', None)
        if p.get('text') and g.get('type') == 'Point':
            entity_class = 'text'
        p['entityClass'] = entity_class
        p['_kind'] = kind
        out.append({**f, 'properties': p})

    meta = {
        "storeLayersMatched": sorted(store_layers),
        "wallLayersMatched": sorted(wall_layers),
        "matchedByName": matched_by_name,
        "ambiguous": ambiguous,
        "candidateCount": valid_candidate_count,
        "needsLayerSelection": ambiguous,
        "detectionMessage": ("Drawing may not be a floor plan. Select store layer(s) manually." if ambiguous else None),
    }
    return out, meta


def _shapely_to_geojson(geom) -> dict | None:
    """Convert a shapely Polygon/MultiPolygon to a GeoJSON geometry dict."""
    if geom is None:
        return None
    gt = getattr(geom, "geom_type", "")
    if gt == "Polygon":
        rings = [[[float(x), float(y)] for x, y in geom.exterior.coords]]
        rings += [[[float(x), float(y)] for x, y in ring.coords] for ring in geom.interiors]
        return {"type": "Polygon", "coordinates": rings}
    if gt == "MultiPolygon":
        polys = [_shapely_to_geojson(p) for p in geom.geoms]
        polys = [p for p in polys if p]
        return {"type": "MultiPolygon", "coordinates": [p["coordinates"] for p in polys]} if polys else None
    return None


def _add_room_candidates(features: list[dict], floor: str, wall_layers: list[str] | None = None) -> list[dict]:
    """Reconstruct room polygons from wall linework (idempotent).

    Rooms the administrator has edited (``userEdited``) are preserved; only
    untouched auto-detected rooms are regenerated.
    """
    from room_detect import detect_rooms, reconstruct_footprint

    kept = [
        f for f in features
        if not ((f.get("properties") or {}).get("autoDetected") == "wall-loop"
                and not (f.get("properties") or {}).get("userEdited"))
    ]
    rooms = detect_rooms(kept, wall_layers=wall_layers, floor=floor)
    # Geometric containment: a wall-loop room that duplicates an already
    # identified space is dropped in favour of the existing space.
    existing = []
    for f in kept:
        if (f.get("properties") or {}).get("_kind") != "store":
            continue
        poly = _to_polygon_geometry(f.get("geometry") or {})
        if poly:
            existing.append(poly.get("coordinates") or [])
    if existing:
        rooms = [r for r in rooms
                 if not any(_point_in_poly(_geom_centroid(r.get("geometry") or {}), coords) for coords in existing)]
    out = kept + rooms
    # Continuous floor footprint derived from the reconstructed rooms (marked estimated).
    out = [f for f in out if (f.get("properties") or {}).get("entityClass") != "footprint"]
    fp = reconstruct_footprint([r["geometry"]["coordinates"][0] for r in rooms if r.get("geometry")])
    geom = _shapely_to_geojson(fp)
    if geom:
        out.append({
            "type": "Feature", "geometry": geom,
            "properties": {
                "_kind": "footprint", "kind": "footprint",
                "_floor": floor, "floor": floor,
                "entityClass": "footprint", "estimated": True,
                "layer": "FOOTPRINT (reconstructed)",
            },
        })
    return out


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
        cpt = _geom_centroid(poly)
        if not isinstance(cpt, (list, tuple)) or len(cpt) < 2:
            cpt = None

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
    floor_entries.sort(key=lambda e: floor_sort_key(norm_floor_id(str(e.get('floor','')))))

    raw_features = []
    used_store_ids: set[str] = set()
    for entry in floor_entries:
        fl = str(entry.get('floor') or floor)
        store_seq = 1
        for src in (entry.get('features') or []):
            p = dict((src.get('properties') or {}))
            kind = p.get('_kind') or 'ignore'
            if kind == 'store':
                poly = _to_polygon_geometry(src.get('geometry') or {})
                if not poly: continue
                unit = str(p.get('unitCode') or '').strip() or f"{fl}-{store_seq:02d}"
                name = str(p.get('name') or '').strip() or f"Space {store_seq}"
                base_id = _slugify(unit)
                sid = base_id
                n = 2
                while sid in used_store_ids:
                    sid = f"{base_id}-{n}"
                    n += 1
                used_store_ids.add(sid)
                cat = p.get('category') or ''
                if not cat or cat == 'Unassigned':
                    cat = _guess_category(f"{p.get('layer', '')} {p.get('name', '')}")
                raw_features.append({
                    'type':'Feature',
                    'geometry': poly,
                    'properties': {
                        'kind':'store','id':sid,'name':name,'unitCode':unit,
                        'category':cat,'floor':fl,'iconType':p.get('iconType') or _guess_icon(cat),
                        'spaceType': p.get('spaceType') or 'space',
                        'description': p.get('description') or '',
                        'accessibility': p.get('accessibility') or {'stepFree': True, 'notes': ''},
                        'navigation': p.get('navigation') or {'isTarget': True, 'entrancePoints': []},
                        'needsReview': bool(p.get('needsReview')),
                        'autoDetected': p.get('autoDetected') or '',
                        'entityClass': p.get('entityClass') or 'room',
                        'confidence': p.get('confidence'),
                        'evidence': p.get('evidence') or [],
                        'restricted': bool(p.get('restricted')),
                        'color': p.get('color') or '','entrance': p.get('entrance') or {'edge':'bottom','t':0.5},
                        'hours': p.get('hours') or '','sourceLayer': p.get('layer') or ''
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
                        'blockName': p.get('block_name') or p.get('source_block') or '',
                        'doorType': p.get('doorType') or ''
                    }
                })
            elif kind == 'wall':
                g = src.get('geometry') or {}
                if g.get('type') in ('LineString', 'MultiLineString'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'wall','floor':fl,'sourceLayer': p.get('layer') or ''}
                    })
            elif p.get('entityClass') == 'furniture':
                g = src.get('geometry') or {}
                if g.get('type') in ('Polygon', 'LineString'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'furniture','floor':fl,'sourceLayer': p.get('layer') or '',
                                       'furnitureType': p.get('furnitureType') or ''}
                    })
            elif p.get('entityClass') == 'window':
                g = src.get('geometry') or {}
                if g.get('type') in ('LineString', 'Polygon', 'Point'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'window','floor':fl,'sourceLayer': p.get('layer') or '',
                                       'elementType': p.get('elementType') or 'window'}
                    })
            elif p.get('entityClass') == 'column':
                g = src.get('geometry') or {}
                if g.get('type') in ('Polygon', 'Point'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'column','floor':fl,'sourceLayer': p.get('layer') or ''}
                    })
            elif p.get('entityClass') == 'electrical':
                g = src.get('geometry') or {}
                if g.get('type') in ('Point', 'Polygon'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'electrical','floor':fl,'sourceLayer': p.get('layer') or '',
                                       'elementType': p.get('elementType') or 'electrical'}
                    })
            elif p.get('entityClass') == 'footprint':
                g = src.get('geometry') or {}
                if g.get('type') in ('Polygon', 'MultiPolygon'):
                    raw_features.append({
                        'type':'Feature','geometry': g,
                        'properties': {'kind':'footprint','floor':fl,'estimated':True,
                                       'sourceLayer': p.get('layer') or ''}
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

    # Keep CAD coordinates as-is: uniform rescaling into a fixed viewer box
    # distorts real dimensions and breaks navigation (see routing grid).
    normalized = raw_features
    return {
        'type':'FeatureCollection',
        'properties': {'title':'Indoor Map','defaultFloor':default_floor,'source':'cad2map'},
        'features': normalized
    }


def _map_document(directory: dict, manifest: dict | None = None) -> dict:
    """Build the canonical v2 map document from a v1-compatible directory."""
    from model_builder import build_model_from_directory, normalize_model_v2
    building = None
    if manifest:
        building = {k: manifest.get(k) for k in ("id", "name") if manifest.get(k)} or None
    return normalize_model_v2(build_model_from_directory(directory), building=building)


def _write_map_json(pdir: Path, directory: dict, manifest: dict | None = None) -> dict:
    """Persist map.json (schema v2) beside the v1-compatible directory.geojson."""
    model = _map_document(directory, manifest)
    _write_json(pdir / "map.json", model)
    return model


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

    def _run_convert() -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"upload{suffix}"
            path.write_bytes(data)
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

    try:
        return await run_in_threadpool(_run_convert)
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

    def _create_project_sync() -> dict:
        pid = _project_id()
        pdir = _project_dir(pid)
        (pdir / "source").mkdir(parents=True, exist_ok=True)

        safe_source = _safe_name(file.filename or f"upload{suffix}", f"upload{suffix}")
        source_path = pdir / "source" / safe_source
        source_path.write_bytes(data)

        try:
            convert_kwargs = dict(
                epsg=epsg,
                unit_scale=unit_scale,
                offset_x=offset_x,
                offset_y=offset_y,
                coordinate_mode=mode,
                rotation_deg=rotation_deg,
            )
            if suffix == ".dwg":
                convert_kwargs["save_dxf_to"] = source_path.with_suffix(".dxf")
            converted = convert(source_path, **convert_kwargs)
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
                feats = _add_room_candidates(feats, fname, meta.get("wallLayersMatched"))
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
            converted['features'] = _add_room_candidates(converted['features'], floor_name, detect_meta.get('wallLayersMatched'))
        _write_json(pdir / "converted.geojson", converted)

        directory = _build_directory_from_converted(converted, floor_name, staged=staged_floors)
        _write_json(pdir / "directory.geojson", directory)
        staged_meta = _write_staged_floors(pdir, staged_floors)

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
            "stagedFloors": staged_meta,
            "lastView": "directory" if any(f.get('properties',{}).get('kind')=='store' for f in directory.get('features',[])) else "review",
            "files": {
                "source": f"source/{safe_source}",
                "converted": "converted.geojson",
                "directory": "directory.geojson",
            }
        }
        _save_manifest(pid, manifest)
        _write_map_json(pdir, directory, manifest)

        stores_count = sum(1 for f in directory.get('features',[]) if f.get('properties',{}).get('kind')=='store')
        needs_layer_selection = bool(detect_meta.get('needsLayerSelection')) or (stores_count == 0)
        detection_message = detect_meta.get('detectionMessage')
        if not detection_message and stores_count == 0:
            detection_message = "No stores detected. Select store layer(s) manually."
        return {
            "project": manifest,
            "projectId": pid,
            "storesDetected": stores_count,
            "spacesDetected": stores_count,
            "directory": directory,
            "converted": converted,
            "floors": [{"name": sf["floor"], "featureCount": sf["featureCount"], "file": sf["file"]} for sf in staged_meta] if staged_meta else [],
            "needsLayerSelection": needs_layer_selection if stores_count == 0 else False,
            "detectionMessage": detection_message if stores_count == 0 else None,
        }

    return await run_in_threadpool(_create_project_sync)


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
    return FileResponse(p, media_type="application/geo+json")


@app.get("/api/projects/{project_id}/directory.geojson")
def get_project_directory(project_id: str):
    p = _project_dir(project_id) / "directory.geojson"
    if not p.exists(): raise HTTPException(404, "Directory file not found")
    return FileResponse(p, media_type="application/geo+json")


@app.get("/api/projects/{project_id}/map.json")
def get_project_map(project_id: str):
    """Canonical schema-v2 map document; migrates old projects on read without writing."""
    pdir = _project_dir(project_id)
    p = pdir / "map.json"
    if p.exists():
        return FileResponse(p, media_type="application/json")
    dir_path = pdir / "directory.geojson"
    if not dir_path.exists():
        raise HTTPException(404, "No map.json or directory.geojson found for project")
    return _map_document(_read_json(dir_path, {}), _load_manifest(project_id))



@app.get("/api/projects/{project_id}/floors/{floor_file}")
def get_project_floor(project_id: str, floor_file: str):
    pdir = _project_dir(project_id)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.geojson", floor_file or ""):
        raise HTTPException(400, "Invalid floor file name")
    target = _floor_file_path(pdir, f"floors/{floor_file}")
    if not target or not target.exists():
        raise HTTPException(404, "Floor file not found")
    return FileResponse(target, media_type="application/geo+json")


@app.get("/api/projects/{project_id}/model")
def get_project_model(project_id: str, prefix: str | None = None):
    pdir = _project_dir(project_id)
    if not pdir.exists():
        raise HTTPException(404, "Project not found")
    from model_builder import build_model_for_project, build_model_from_directory
    candidates = []
    try:
        dxf_model = build_model_for_project(pdir, prefix_pattern=prefix)
        if dxf_model and dxf_model.get("floors"):
            candidates.append(dxf_model)
    except (FileNotFoundError, ValueError):
        pass
    except Exception as exc:
        raise HTTPException(500, f"Model build failed: {exc}")

    dir_path = pdir / "directory.geojson"
    if dir_path.exists():
        try:
            dir_model = build_model_from_directory(_read_json(dir_path, {}))
            if dir_model.get("floors"):
                candidates.append(dir_model)
        except Exception:
            pass

    if not candidates:
        raise HTTPException(404, "No source DXF or directory.geojson found for project")

    def _space_count(m: dict) -> int:
        return sum(len(f.get("spaces") or f.get("stores") or []) for f in (m.get("floors") or []))

    # Prefer the richer model: the reviewed directory usually has more spaces than raw DXF roles.
    model = max(candidates, key=_space_count)  # max keeps the first candidate on ties (DXF wins)
    manifest = _load_manifest(project_id)
    if not model.get("building"):
        model["building"] = {k: manifest.get(k) for k in ("id", "name") if manifest.get(k)}
    if manifest.get("categoryColors"):
        model["categoryColors"] = {**DEFAULT_CATEGORY_COLORS, **manifest["categoryColors"]}
    else:
        model["categoryColors"] = dict(DEFAULT_CATEGORY_COLORS)
    model["assetPlacements"] = manifest.get("assetPlacements") or []
    floors = model.get("floors") or []
    model["diagnostics"] = {
        "floors": len(floors),
        "walls": sum(len(f.get("walls") or []) for f in floors),
        "rooms": sum(len(f.get("spaces") or f.get("stores") or []) for f in floors),
        "doors": sum(len(f.get("doors") or []) for f in floors),
        "windows": sum(len(f.get("windows") or []) for f in floors),
        "furniture": sum(len(f.get("furniture") or []) for f in floors),
        "footprintFloors": sum(1 for f in floors if f.get("footprint")),
    }
    return model


@app.delete("/api/projects/{project_id}")
def delete_project(project_id: str):
    pdir = _project_dir(project_id)
    if not pdir.exists():
        raise HTTPException(404, "Project not found")
    shutil.rmtree(pdir)
    return {"ok": True, "deleted": project_id}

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
    pdir = _project_dir(project_id)
    if "stagedFloors" in payload and isinstance(payload["stagedFloors"], list):
        manifest["stagedFloors"] = _write_staged_floors(pdir, payload["stagedFloors"], existing=manifest.get("stagedFloors"))
    if "lastView" in payload and payload["lastView"] in ("directory","review"):
        manifest["lastView"] = payload["lastView"]
    if "storeLayerNames" in payload and isinstance(payload["storeLayerNames"], list):
        manifest["storeLayerNames"] = [str(x) for x in payload["storeLayerNames"]]
    if "wallLayerNames" in payload and isinstance(payload["wallLayerNames"], list):
        manifest["wallLayerNames"] = [str(x) for x in payload["wallLayerNames"]]
    if "categoryColors" in payload and isinstance(payload["categoryColors"], dict):
        manifest["categoryColors"] = {
            str(k): str(v) for k, v in payload["categoryColors"].items()
            if isinstance(k, str) and isinstance(v, str) and len(v) <= 32
        }
    if "assetPlacements" in payload and isinstance(payload["assetPlacements"], list):
        manifest["assetPlacements"] = [p for p in payload["assetPlacements"] if isinstance(p, dict)][:2000]

    if "converted" in payload and isinstance(payload["converted"], dict):
        _write_json(pdir / "converted.geojson", payload["converted"])
    if "directory" in payload and isinstance(payload["directory"], dict):
        _write_json(pdir / "directory.geojson", payload["directory"])
    if "directoryExport" in payload:
        _write_json(pdir / "directory-export.json", payload["directoryExport"])

    _save_manifest(project_id, manifest)
    if "directory" in payload and isinstance(payload["directory"], dict):
        _write_map_json(pdir, payload["directory"], manifest)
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
    raw_staged = payload.get("stagedFloors") if isinstance(payload.get("stagedFloors"), list) else (manifest.get("stagedFloors") or [])
    staged_loaded = _load_staged_floors(pdir, raw_staged)
    store_layer_names = payload.get("storeLayerNames") if isinstance(payload.get("storeLayerNames"), list) else manifest.get("storeLayerNames")
    wall_layer_names = payload.get("wallLayerNames") if isinstance(payload.get("wallLayerNames"), list) else manifest.get("wallLayerNames")
    if wall_layer_names is not None:
        manifest["wallLayerNames"] = [str(x) for x in wall_layer_names]
    if store_layer_names or wall_layer_names:
        if store_layer_names:
            manifest["storeLayerNames"] = [str(x) for x in store_layer_names]
        sl_arg = [str(x) for x in store_layer_names] if store_layer_names else None
        wl_arg = [str(x) for x in wall_layer_names] if wall_layer_names else None
        converted['features'], _detect_meta = _auto_tag_features(
            converted.get('features') or [], floor,
            store_layer_names=sl_arg,
            wall_layer_names=wl_arg,
        )
        _write_json(pdir / "converted.geojson", converted)
        for sf in staged_loaded:
            sf_floor = str(sf.get("floor") or floor)
            sf["features"], _ = _auto_tag_features(
                sf.get("features") or [], sf_floor,
                store_layer_names=sl_arg,
                wall_layer_names=wl_arg,
            )
    # Reconstruct rooms from wall linework (idempotent), so older projects get rooms too.
    converted['features'] = _add_room_candidates(converted.get('features') or [], floor, wall_layer_names)
    for sf in staged_loaded:
        sf["features"] = _add_room_candidates(sf.get("features") or [], str(sf.get("floor") or floor), wall_layer_names)
    _write_json(pdir / "converted.geojson", converted)
    directory = _build_directory_from_converted(converted, floor, staged=staged_loaded)
    _write_json(pdir / "directory.geojson", directory)
    manifest["floor"] = floor
    manifest["stagedFloors"] = _write_staged_floors(pdir, staged_loaded, existing=manifest.get("stagedFloors"))
    manifest["lastView"] = "directory"
    _save_manifest(project_id, manifest)
    _write_map_json(pdir, directory, manifest)
    stores_count = sum(1 for f in directory.get('features',[]) if f.get('properties',{}).get('kind')=='store')
    return {"ok": True, "project": manifest, "directory": directory, "storesDetected": stores_count, "spacesDetected": stores_count}


@app.get("/api/projects/{project_id}/snapshots")
def list_snapshots(project_id: str):
    _load_manifest(project_id)
    snap_dir = _project_dir(project_id) / "snapshots"
    items = []
    if snap_dir.exists():
        for f in sorted(snap_dir.glob("*.json"), reverse=True):
            data = _read_json(f, {})
            if not isinstance(data, dict):
                continue
            items.append({
                "snapshotId": data.get("snapshotId", f.stem),
                "name": data.get("name", f.stem),
                "createdAt": data.get("createdAt"),
            })
    return {"snapshots": items}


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
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1200},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "content-type": "application/json",
                    "x-goog-api-key": gemini_key,
                },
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
        content_type = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(suffix, "image/png")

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
    def _call_anthropic():
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        out = await run_in_threadpool(_call_anthropic)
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


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    p = BASE / "static" / "favicon.svg"
    if p.exists():
        return FileResponse(p, media_type="image/svg+xml")
    return Response(status_code=204)


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html", media_type="text/html; charset=utf-8")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


# --- serverless path handling -------------------------------------------------
# Vercel rewrites every request to /api/index; expose the FastAPI app under the
# original path so routes and static files keep working.
class _VercelPathPrefix:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and (scope.get("path") or "").startswith("/api/index"):
            scope = dict(scope)
            path = scope["path"][len("/api/index"):] or "/"
            scope["path"] = path
            scope["raw_path"] = path.encode()
        await self.inner(scope, receive, send)


app = _VercelPathPrefix(app)

