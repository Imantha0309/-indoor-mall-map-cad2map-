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
FACILITY_KEYWORDS = {
    "restroom": ["WC", "TOILET", "RESTROOM", "WASHROOM", "BATHROOM"],
    "stairs": ["STAIR", "STAIRS", "STEP"],
    "elevator": ["LIFT", "ELEVATOR", "ELEV"],
    "escalator": ["ESCALATOR", "ESC"],
}
MIN_STORE_AREA_RATIO = 0.002  # fallback: closed shapes above this ratio of max area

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


def _auto_tag_features(features: list[dict], floor: str, store_layer_names: list[str] | None = None) -> list[dict]:
    # mark features with kind/_kind/_floor and defaults
    store_keywords = [k.upper() for k in STORE_LAYER_KEYWORDS]

    # determine store layers: explicit choice wins, else keyword match
    store_layers = set()
    if store_layer_names:
        store_layers = {str(n) for n in store_layer_names}
    else:
        for f in features:
            p=f.get('properties') or {}
            layer = str(p.get('layer',''))
            upper = layer.upper()
            if any(k in upper for k in store_keywords):
                store_layers.add(layer)

    # compute area threshold for fallback (relative to max)
    areas = []
    for f in features:
        g=f.get('geometry') or {}
        poly = _to_polygon_geometry(g)
        if poly: areas.append(_poly_area(poly.get('coordinates')))
    max_area = max(areas) if areas else 0
    min_area = max_area * MIN_STORE_AREA_RATIO if max_area else 0

    out=[]
    for f in features:
        p=dict(f.get('properties') or {})
        p['_floor'] = p.get('_floor') or floor
        g=f.get('geometry') or {}
        poly = _to_polygon_geometry(g)
        is_closed = bool(p.get('closed')) or g.get('type') == 'Polygon'
        area = _poly_area(poly.get('coordinates')) if poly else 0
        layer = str(p.get('layer',''))
        text_block = f"{p.get('source_block','')} {layer} {p.get('text','')}".upper()
        kind = 'ignore'
        facility_type = None
        for ftype, keywords in FACILITY_KEYWORDS.items():
            if any(k.upper() in text_block for k in keywords):
                if g.get('type') == 'Point' or is_closed or p.get('source_block') or g.get('type') == 'LineString':
                    facility_type = ftype
                    kind = 'facility'
                    break
        if kind != 'facility' and poly and is_closed:
            if store_layers:
                if layer in store_layers:
                    kind = 'store'
            else:
                if area >= min_area and area > 0:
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
            # don't force kind on non-detected features
            p.pop('kind', None)
        p['_kind'] = kind
        out.append({**f, 'properties': p})
    return out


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
                ftype = p.get('_facilityType') or p.get('facilityType') or _guess_facility_type(p)
                raw_features.append({
                    'type':'Feature','geometry': pt,
                    'properties': {'kind':'facility','type':ftype,'floor':fl,'label':p.get('label') or _facility_label(ftype),'sourceLayer':p.get('layer') or ''}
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
    for fl in floors:
        pts=[]
        for f in raw_features:
            if f['properties'].get('floor') != fl: continue
            g=f['geometry']
            if g['type']=='Point': pts.append(g['coordinates'])
            elif g['type']=='Polygon': pts.extend(g['coordinates'][0])
        if pts:
            cx=sum(p[0] for p in pts)/len(pts); cy=sum(p[1] for p in pts)/len(pts)
            raw_features.append({'type':'Feature','geometry':{'type':'Point','coordinates':[cx,cy]},'properties':{'kind':'poi','type':'you-are-here','floor':fl,'label':'You are here'}})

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
            result['features'] = _auto_tag_features(result.get('features') or [], 'L1')
            stores_found = sum(1 for f in result.get('features',[]) if (f.get('properties') or {}).get('_kind') == 'store')
            facilities_found = sum(1 for f in result.get('features',[]) if (f.get('properties') or {}).get('_kind') == 'facility')
            result.setdefault('cad', {})['stores_found'] = stores_found
            result['cad']['facilities_found'] = facilities_found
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
    converted['features'] = _auto_tag_features(converted.get('features') or [], floor_name)
    _write_json(pdir / "converted.geojson", converted)

    directory = _build_directory_from_converted(converted, floor_name, staged=[])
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
        "stagedFloors": [],
        "lastView": "directory" if any(f.get('properties',{}).get('kind')=='store' for f in directory.get('features',[])) else "review",
        "files": {
            "source": f"source/{safe_source}",
            "converted": "converted.geojson",
            "directory": "directory.geojson",
        }
    }
    _save_manifest(pid, manifest)

    stores_count = sum(1 for f in directory.get('features',[]) if f.get('properties',{}).get('kind')=='store')
    return {
        "project": manifest,
        "projectId": pid,
        "storesDetected": stores_count,
        "directory": directory,
        "converted": converted,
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
    if store_layer_names:
        manifest["storeLayerNames"] = [str(x) for x in store_layer_names]
        converted['features'] = _auto_tag_features(converted.get('features') or [], floor, store_layer_names=[str(x) for x in store_layer_names])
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
        provider = "gemini" if gemini_key else ("anthropic" if anthropic_key else "")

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


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

