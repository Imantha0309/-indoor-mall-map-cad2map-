"""CAD (DXF / DWG) -> GeoJSON converter.

Geometry is read with ezdxf, curves are flattened to polylines, INSERT blocks are
exploded, and coordinates are reprojected from the drawing CRS to WGS84.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import ezdxf
from ezdxf import colors as ezcolors
from ezdxf import path as ezpath
from pyproj import CRS, Transformer

FLATTEN_DISTANCE = 0.05  # max deviation (drawing units) when flattening curves
MAX_BLOCK_DEPTH = 8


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


def _iter_entities(layout, depth: int = 0):
    """Yield modelspace entities, exploding INSERT blocks (with transforms applied)."""
    for e in layout:
        if e.dxftype() == "INSERT":
            if depth >= MAX_BLOCK_DEPTH:
                continue
            try:
                for ve in e.virtual_entities():
                    if ve.dxftype() == "INSERT":
                        yield from _iter_nested(ve, depth + 1)
                    else:
                        yield ve
            except Exception:
                continue
        else:
            yield e


def _iter_nested(insert, depth):
    if depth >= MAX_BLOCK_DEPTH:
        return
    try:
        for ve in insert.virtual_entities():
            if ve.dxftype() == "INSERT":
                yield from _iter_nested(ve, depth + 1)
            else:
                yield ve
    except Exception:
        return


def _entity_to_geoms(e):
    """Return list of (geom_type, coords, extra_props) in drawing coordinates."""
    t = e.dxftype()
    out = []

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


# ------------------------------------------------------------------- main entry
def convert(path: Path, epsg: int, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0) -> dict:
    """Convert a DXF/DWG file to a GeoJSON FeatureCollection in WGS84.

    The result has an extra top-level ``cad`` key with layer metadata and bounds.
    """
    try:
        src_crs = CRS.from_epsg(epsg)
    except Exception as exc:
        raise ConversionError(f"Unknown EPSG code {epsg}") from exc
    transformer = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        dxf_path = path
        if path.suffix.lower() == ".dwg":
            dxf_path = dwg_to_dxf(path, tmp_dir)
        elif path.suffix.lower() != ".dxf":
            raise ConversionError("Unsupported file type; upload .dxf or .dwg")

        try:
            doc = ezdxf.readfile(str(dxf_path))
        except (IOError, ezdxf.DXFStructureError) as exc:
            raise ConversionError(f"Could not read DXF: {exc}") from exc

    layer_rgb = _layer_colors(doc)
    features = []
    layers: dict[str, dict] = {}
    skipped: dict[str, int] = {}
    minx = miny = math.inf
    maxx = maxy = -math.inf

    def project(x, y):
        return transformer.transform(x * unit_scale + offset_x, y * unit_scale + offset_y)

    for e in _iter_entities(doc.modelspace()):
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
                    lon, lat = project(*coords)
                    if extra.get("height"):
                        _, lat2 = project(coords[0], coords[1] + extra["height"])
                        extra = {**extra, "height_m": abs(lat2 - lat) * 111320.0}
                    gcoords = [lon, lat]
                    pts = [(lon, lat)]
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

            for lon, lat in pts:
                minx, maxx = min(minx, lon), max(maxx, lon)
                miny, maxy = min(miny, lat), max(maxy, lat)

            props = {"layer": layer, "type": e.dxftype(), "color": color}
            props.update(extra)
            features.append({
                "type": "Feature",
                "properties": props,
                "geometry": {"type": gtype, "coordinates": gcoords},
            })
            info["count"] += 1

    if not features:
        raise ConversionError("No supported geometry found in the drawing.")

    bounds = [minx, miny, maxx, maxy]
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
        },
    }
