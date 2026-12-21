"""CAD (DXF / DWG) -> GeoJSON converter.

Geometry is read with ezdxf, curves are flattened to polylines, INSERT blocks are
exploded, and coordinates are either reprojected from the drawing CRS to WGS84
(EPSG mode) or transformed into planar indoor coordinates (indoor mode).
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import ezdxf
from ezdxf import colors as ezcolors
from ezdxf import path as ezpath
from pyproj import CRS, Transformer

from config import FLOOR_ROLE_NAMES, norm_floor_id

FLATTEN_DISTANCE = 0.05  # max deviation (drawing units) when flattening curves
MAX_BLOCK_DEPTH = 8

_CAD_FLOOR_PREFIX_RE = re.compile(r'^((?:[A-Za-z]*\d+)|G|GF|LG|UG|B\d+)_', flags=re.IGNORECASE)


def _parse_floor_role(layer_name: str):
    name = str(layer_name or "")
    # CAD layers use underscore separator (e.g. L1_STORES, G_WALLS, B1_FACILITIES)
    m = _CAD_FLOOR_PREFIX_RE.match(name)
    if not m:
        return None, None
    floor = norm_floor_id(m.group(1)) or m.group(1).upper()
    rest = name[m.end():]
    role = rest.upper() if rest else None
    if role and role not in FLOOR_ROLE_NAMES:
        pass
    return floor, role

def _parse_facility_block_name(block_name: str):
    name = str(block_name or "").strip()
    if not name:
        return None, None
    # TYPE_ID pattern e.g. STAIR_A, LIFT_B, ESC_A, WC, ENTRANCE_MAIN
    parts = name.split('_', 1)
    ftype = parts[0].upper()
    fid = parts[1].upper() if len(parts) > 1 else ftype
    type_map = {
        'STAIR': 'stairs', 'STAIRS': 'stairs',
        'LIFT': 'elevator', 'ELEVATOR': 'elevator', 'ELEV': 'elevator',
        'ESC': 'escalator', 'ESCALATOR': 'escalator',
        'WC': 'restroom', 'TOILET': 'restroom', 'RESTROOM': 'restroom',
        'ENTRANCE': 'entrance', 'INFO': 'info',
        'DOOR': 'door', 'PUERTA': 'door', 'PUERT': 'door', 'PORTE': 'door', 'PORTA': 'door',
    }
    token = parts[0].upper()
    matched = next((k for k in sorted(type_map, key=len, reverse=True) if token.startswith(k)), None)
    if matched:
        return type_map[matched], fid
    return token.lower(), fid


class ConversionError(Exception):
    pass


# --------------------------------------------------------------------------- DWG
def dwg_to_dxf(dwg_path: Path, out_dir: Path) -> Path:
    """Convert DWG to DXF using LibreDWG (dwg2dxf) or the ODA File Converter."""
    out_path = out_dir / (dwg_path.stem + ".dxf")

    dwg2dxf = shutil.which("dwg2dxf")
    if dwg2dxf:
        proc = subprocess.run(
            [dwg2dxf, "-y", "-o", str(out_path), str(dwg_path)],
            capture_output=True, text=True, timeout=180,
        )
        if out_path.exists() and out_path.stat().st_size > 0:
            return out_path
        raise ConversionError(f"dwg2dxf failed: {proc.stderr.strip()[:300]}")

    oda = shutil.which("ODAFileConverter") or os.environ.get("ODA_FILE_CONVERTER")
    if oda:
        in_dir = out_dir / "oda_in"
        in_dir.mkdir(exist_ok=True)
        shutil.copy(dwg_path, in_dir / dwg_path.name)
        # args: in_dir out_dir version type recurse audit
        proc = subprocess.run(
            [oda, str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1"],
            capture_output=True, text=True, timeout=180,
        )
        if out_path.exists():
            return out_path
        raise ConversionError(f"ODAFileConverter failed: {proc.stderr.strip()[:300]}")

    raise ConversionError(
        "DWG support needs a converter on the server. Install LibreDWG (dwg2dxf) "
        "or the ODA File Converter, or upload a DXF instead."
    )


# ------------------------------------------------------------------------ colors
def _entity_rgb(entity, layer_rgb: dict[str, str]) -> str:
    if entity.dxf.hasattr("true_color"):
        r, g, b = ezcolors.int2rgb(entity.dxf.true_color)
        return f"#{r:02x}{g:02x}{b:02x}"
    aci = entity.dxf.get("color", 256)
    if aci in (0, 256):  # BYBLOCK / BYLAYER
        return layer_rgb.get(entity.dxf.get("layer", "0"), "#3388ff")
    return _aci_hex(aci)


def _aci_hex(aci: int) -> str:
    # ACI 7 is white/black; white is invisible on light basemaps
    if aci == 7:
        return "#222222"
    r, g, b = ezcolors.aci2rgb(abs(aci))
    return f"#{r:02x}{g:02x}{b:02x}"


def _layer_colors(doc) -> dict[str, str]:
    out = {}
    for layer in doc.layers:
        if layer.dxf.hasattr("true_color"):
            r, g, b = ezcolors.int2rgb(layer.dxf.true_color)
            out[layer.dxf.name] = f"#{r:02x}{g:02x}{b:02x}"
        else:
            out[layer.dxf.name] = _aci_hex(layer.dxf.get("color", 7))
    return out


# --------------------------------------------------------------------- geometry
def _flatten(entity) -> list[list[tuple[float, float]]]:
    """Return a list of 2D point lists for a curve-like entity."""
    p = ezpath.make_path(entity)
    return [[(v.x, v.y) for v in sub.flattening(FLATTEN_DISTANCE)] for sub in p.sub_paths()]


def _is_facility_insert(entity, parent_layer: str = "") -> bool:
    try:
        layer = str(entity.dxf.get("layer", "") or parent_layer or "")
    except Exception:
        layer = parent_layer or ""
    _floor, role = _parse_floor_role(layer)
    if role == "FACILITIES":
        return True
    # also detect by block name pattern for generic drawings
    try:
        bname = str(entity.dxf.get("name", "") or "")
    except Exception:
        bname = ""
    ftype, _fid = _parse_facility_block_name(bname)
    return ftype in {"stairs","elevator","escalator","restroom","entrance","info","door"} and bool(bname)

def _iter_entities(layout, depth: int = 0, source_block: str | None = None):
    """Yield (entity, source_block_name) from modelspace, exploding INSERT blocks.
    Facility INSERT blocks are yielded as-is (not exploded) so block name/ID can be parsed.
    """
    for e in layout:
        if e.dxftype() == "INSERT":
            if depth >= MAX_BLOCK_DEPTH:
                continue
            block_name = e.dxf.get("name", None)
            # Keep facility inserts as point features (do not explode)
            try:
                parent_layer = str(e.dxf.get("layer", "") or "")
            except Exception:
                parent_layer = ""
            if _is_facility_insert(e, parent_layer):
                yield e, (block_name or source_block)
                continue
            try:
                for ve in e.virtual_entities():
                    if ve.dxftype() == "INSERT":
                        if _is_facility_insert(ve, parent_layer):
                            yield ve, (ve.dxf.get("name", None) or block_name or source_block)
                        else:
                            yield from _iter_nested(ve, depth + 1, block_name or source_block, parent_layer)
                    else:
                        yield ve, (block_name or source_block)
            except Exception:
                continue
        else:
            yield e, source_block


def _iter_nested(insert, depth, source_block: str | None, parent_layer: str = ""):
    if depth >= MAX_BLOCK_DEPTH:
        return
    try:
        block_name = insert.dxf.get("name", source_block)
        layer = str(insert.dxf.get("layer", "") or parent_layer or "")
        for ve in insert.virtual_entities():
            if ve.dxftype() == "INSERT":
                if _is_facility_insert(ve, layer):
                    yield ve, (ve.dxf.get("name", None) or block_name or source_block)
                else:
                    yield from _iter_nested(ve, depth + 1, block_name or source_block, layer)
            else:
                yield ve, (block_name or source_block)
    except Exception:
        return


def _entity_to_geoms(e):
    """Return list of (geom_type, coords, extra_props) in drawing coordinates."""
    t = e.dxftype()
    out = []

    if t == "INSERT":
        # Facility block insert kept as point (not exploded)
        try:
            ins = e.dxf.insert
            name = str(e.dxf.get("name", "") or "")
            ftype, fid = _parse_facility_block_name(name)
            out.append(("Point", (ins.x, ins.y), {"block_name": name, "facility_type": ftype, "connector_id": fid, "is_facility_insert": True}))
        except Exception:
            pass
        return out

    if t == "POINT":
        out.append(("Point", (e.dxf.location.x, e.dxf.location.y), {}))

    elif t == "LINE":
        s, en = e.dxf.start, e.dxf.end
        out.append(("LineString", [(s.x, s.y), (en.x, en.y)], {}))

    elif t in ("LWPOLYLINE", "POLYLINE"):
        if t == "POLYLINE" and (e.is_poly_face_mesh or e.is_polygon_mesh):
            return out
        for pts in _flatten(e):
            if len(pts) < 2:
                continue
            closed = bool(getattr(e, "is_closed", False)) and len(pts) >= 4
            if closed:
                if pts[0] != pts[-1]:
                    pts = pts + [pts[0]]
                out.append(("LineString", pts, {"closed": True}))
            else:
                out.append(("LineString", pts, {}))

    elif t in ("CIRCLE", "ARC", "ELLIPSE", "SPLINE"):
        for pts in _flatten(e):
            if len(pts) >= 2:
                out.append(("LineString", pts, {"closed": t == "CIRCLE"}))

    elif t == "HATCH":
        for pts in _flatten_hatch(e):
            if len(pts) >= 4:
                out.append(("Polygon", [pts], {"hatch": True}))

    elif t in ("SOLID", "TRACE", "3DFACE"):
        verts = [e.dxf.get(f"vtx{i}") for i in range(4)]
        pts = [(v.x, v.y) for v in verts if v is not None]
        # SOLID stores vertices in bow-tie order
        if t in ("SOLID", "TRACE") and len(pts) == 4:
            pts = [pts[0], pts[1], pts[3], pts[2]]
        if len(pts) >= 3:
            dedup = [pts[0]]
            for q in pts[1:]:
                if q != dedup[-1]:
                    dedup.append(q)
            if dedup[0] != dedup[-1]:
                dedup.append(dedup[0])
            if len(dedup) >= 4:
                out.append(("Polygon", [dedup], {}))

    elif t == "TEXT":
        out.append(("Point", (e.dxf.insert.x, e.dxf.insert.y),
                    {"text": e.dxf.get("text", ""), "height": e.dxf.get("height", 0)}))

    elif t == "MTEXT":
        out.append(("Point", (e.dxf.insert.x, e.dxf.insert.y),
                    {"text": e.plain_text(), "height": e.dxf.get("char_height", 0)}))

    return out


def _flatten_hatch(h):
    rings = []
    try:
        for bpath in h.paths:
            p = ezpath.from_hatch_boundary_path(bpath)
            for sub in p.sub_paths():
                pts = [(v.x, v.y) for v in sub.flattening(FLATTEN_DISTANCE)]
                if len(pts) >= 3:
                    if pts[0] != pts[-1]:
                        pts.append(pts[0])
                    rings.append(pts)
    except Exception:
        return []
    return rings


def _apply_transform(x: float, y: float, unit_scale: float, offset_x: float, offset_y: float,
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


# ------------------------------------------------------------------- main entry
def convert(path: Path, epsg: int | None = None, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0,
            coordinate_mode: str = "epsg", rotation_deg: float = 0.0,
            save_dxf_to: Path | None = None) -> dict:
    """Convert a DXF/DWG file to a GeoJSON FeatureCollection.

    coordinate_mode:
      - "epsg": reproject drawing coords to WGS84 using epsg.
      - "indoor": keep planar coords (no reprojection), apply scale/offset/rotation.

    The result has an extra top-level ``cad`` key with layer metadata and bounds.
    """
    mode = (coordinate_mode or "epsg").lower()
    if mode not in ("epsg", "indoor"):
        raise ConversionError("coordinate_mode must be 'epsg' or 'indoor'")

    transformer = None
    if mode == "epsg":
        if epsg is None:
            raise ConversionError("EPSG code is required for real-world (EPSG) mode.")
        try:
            src_crs = CRS.from_epsg(int(epsg))
        except Exception as exc:
            raise ConversionError(f"Unknown EPSG code {epsg}") from exc
        transformer = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True)
    else:
        # indoor mode: epsg ignored
        epsg = None

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        dxf_path = path
        if path.suffix.lower() == ".dwg":
            dxf_path = dwg_to_dxf(path, tmp_dir)
            if save_dxf_to is not None:
                save_dxf_to = Path(save_dxf_to)
                save_dxf_to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dxf_path, save_dxf_to)
        elif path.suffix.lower() != ".dxf":
            raise ConversionError("Unsupported file type; upload .dxf or .dwg")

        try:
            doc = ezdxf.readfile(str(dxf_path))
        except (IOError, ezdxf.DXFStructureError) as exc:
            raise ConversionError(f"Could not read DXF: {exc}") from exc

    layer_rgb = _layer_colors(doc)

    # For indoor rotation, rotate around transformed-plan center. Compute rough center first.
    rot_cx = 0.0
    rot_cy = 0.0
    if mode == "indoor" and rotation_deg:
        try:
            ext = doc.header.get("$EXTMIN"), doc.header.get("$EXTMAX")
            extmin, extmax = ext
            if extmin and extmax:
                cx = (float(extmin[0]) + float(extmax[0])) / 2.0
                cy = (float(extmin[1]) + float(extmax[1])) / 2.0
                rot_cx = cx * unit_scale + offset_x
                rot_cy = cy * unit_scale + offset_y
        except Exception:
            rot_cx = rot_cy = 0.0

    features = []
    layers: dict[str, dict] = {}
    skipped: dict[str, int] = {}
    minx = miny = math.inf
    maxx = maxy = -math.inf

    def project(x, y):
        if mode == "indoor":
            return _apply_transform(x, y, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
        # epsg mode
        sx = x * unit_scale + offset_x
        sy = y * unit_scale + offset_y
        return transformer.transform(sx, sy)

    for e, source_block in _iter_entities(doc.modelspace()):
        try:
            geoms = _entity_to_geoms(e)
        except Exception:
            skipped[e.dxftype()] = skipped.get(e.dxftype(), 0) + 1
            continue
        if not geoms:
            skipped[e.dxftype()] = skipped.get(e.dxftype(), 0) + 1
            continue

        layer = e.dxf.get("layer", "0")
        color = _entity_rgb(e, layer_rgb)
        info = layers.setdefault(layer, {"name": layer, "color": layer_rgb.get(layer, color), "count": 0})

        for gtype, coords, extra in geoms:
            try:
                if gtype == "Point":
                    px, py = project(*coords)
                    if extra.get("height"):
                        # approximate label height in output units
                        if mode == "indoor":
                            _, py2 = project(coords[0], coords[1] + extra["height"])
                            extra = {**extra, "height_out": abs(py2 - py)}
                        else:
                            _, lat2 = project(coords[0], coords[1] + extra["height"])
                            extra = {**extra, "height_m": abs(lat2 - py) * 111320.0}
                    gcoords = [px, py]
                    pts = [(px, py)]
                elif gtype == "LineString":
                    gcoords = [list(project(x, y)) for x, y in coords]
                    pts = gcoords
                else:  # Polygon
                    gcoords = [[list(project(x, y)) for x, y in ring] for ring in coords]
                    pts = gcoords[0]
            except Exception:
                skipped[e.dxftype()] = skipped.get(e.dxftype(), 0) + 1
                continue

            if not all(math.isfinite(c) for p in pts for c in p):
                skipped[e.dxftype()] = skipped.get(e.dxftype(), 0) + 1
                continue

            for px, py in pts:
                minx, maxx = min(minx, px), max(maxx, px)
                miny, maxy = min(miny, py), max(maxy, py)

            props = {"layer": layer, "type": e.dxftype(), "color": color}
            floor_name, role_name = _parse_floor_role(layer)
            if floor_name:
                props["floor"] = floor_name
                props["_floor"] = floor_name
            if role_name:
                props["role"] = role_name
            if source_block:
                props["source_block"] = str(source_block)
            props.update(extra)
            # normalize facility insert metadata
            if props.get("is_facility_insert"):
                bname = props.get("block_name") or props.get("source_block") or ""
                ftype, fid = _parse_facility_block_name(str(bname))
                props.setdefault("facility_type", ftype)
                props.setdefault("connector_id", fid)
                props["name"] = props.get("name") or str(bname)
                props["text"] = props.get("text") or str(bname)
            features.append({
                "type": "Feature",
                "properties": props,
                "geometry": {"type": gtype, "coordinates": gcoords},
            })
            info["count"] += 1

    if not features:
        raise ConversionError("No supported geometry found in the drawing.")

    bounds = [minx, miny, maxx, maxy]
    if mode == "epsg":
        if not (-180 <= minx <= 180 and -90 <= miny <= 90 and -180 <= maxx <= 180 and -90 <= maxy <= 90):
            raise ConversionError(
                "Result falls outside valid lon/lat range. Check the EPSG code and unit scale."
            )

    return {
        "type": "FeatureCollection",
        "features": features,
        "cad": {
            "layers": sorted(layers.values(), key=lambda l: l["name"]),
            "bounds": bounds,
            "feature_count": len(features),
            "skipped": skipped,
            "source_epsg": epsg,
            "coordinate_mode": mode,
            "rotation_deg": rotation_deg,
        },
    }
