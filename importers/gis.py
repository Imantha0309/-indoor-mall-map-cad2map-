"""GIS importers: GeoJSON/JSON, zipped Shapefile, GPKG, KML.

Uses stdlib for GeoJSON/JSON and KML; uses pyogrio for GPKG and zipped shapefiles.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import struct
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .cad import ConversionError
from .common import (
    apply_transform,
    build_collection,
    iter_points,
    layer_from_props,
    make_transformer,
    normalize_layer,
    point_in_polygon,
    text_from_props,
)

MAX_ZIP_UNCOMPRESSED_BYTES = 250 * 1024 * 1024


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'

SUPPORTED = {".geojson", ".json", ".zip", ".gpkg", ".kml"}


def _bootstrap_pyogrio_dll():
    # Windows: pyogrio wheels may ship GDAL DLLs in pyogrio.libs.
    try:
        import pyogrio  # noqa: F401
        return
    except Exception:
        pass
    try:
        import importlib.util
        spec = importlib.util.find_spec("pyogrio")
        if spec and spec.submodule_search_locations:
            pkg_dir = Path(list(spec.submodule_search_locations)[0])
            libs = pkg_dir.parent / "pyogrio.libs"
            if libs.exists():
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(str(libs))
                os.environ["PATH"] = str(libs) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass


def _require_pyogrio():
    _bootstrap_pyogrio_dll()
    try:
        import pyogrio  # noqa: F401
        return pyogrio
    except Exception as e:
        raise ConversionError(
            f"Reading this GIS format requires pyogrio/GDAL: {e}"
        ) from e


def convert(path: Path, epsg: int | None = None, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0,
            coordinate_mode: str = "epsg", rotation_deg: float = 0.0) -> dict:
    suffix = Path(path).suffix.lower()
    if suffix not in SUPPORTED:
        raise ConversionError(f"Unsupported GIS file type: {suffix}")

    try:
        mode, transformer, out_epsg = make_transformer(epsg, coordinate_mode)
    except Exception as exc:
        raise ConversionError(str(exc)) from exc

    fallback_layer = Path(path).stem or "layer"

    if suffix in (".geojson", ".json"):
        features, skipped, source_is_wgs84 = _read_geojson(path, fallback_layer)
    elif suffix == ".kml":
        features, skipped, source_is_wgs84 = _read_kml(path, fallback_layer)
    elif suffix == ".gpkg":
        features, skipped, source_is_wgs84 = _read_gpkg(path, fallback_layer)
    elif suffix == ".zip":
        features, skipped, source_is_wgs84 = _read_shapefile_zip(path, fallback_layer)
    else:
        raise ConversionError(f"Unsupported GIS file type: {suffix}")

    # transform coords
    out_features = []
    rot_cx = rot_cy = 0.0
    if mode == "indoor" and rotation_deg:
        minx = miny = math.inf
        maxx = maxy = -math.inf
        for f in features:
            for px, py in iter_points(f.get("geometry") or {}):
                minx, maxx = min(minx, px), max(maxx, px)
                miny, maxy = min(miny, py), max(maxy, py)
        if minx != math.inf:
            cx = (minx + maxx) / 2.0
            cy = (miny + maxy) / 2.0
            rot_cx = cx * unit_scale + offset_x
            rot_cy = cy * unit_scale + offset_y

    for f in features:
        geom = f.get("geometry") or {}
        props = dict(f.get("properties") or {})
        layer = layer_from_props(props, fallback_layer)
        props["layer"] = normalize_layer(layer, fallback_layer)
        txt = text_from_props(props)
        if txt and not props.get("text"):
            props["text"] = txt
        props.setdefault("type", geom.get("type", "Geometry"))
        props.setdefault("color", "#3388ff")

        new_geom = _transform_geom(
            geom,
            mode=mode,
            transformer=transformer,
            unit_scale=unit_scale,
            offset_x=offset_x,
            offset_y=offset_y,
            rotation_deg=rotation_deg,
            rot_cx=rot_cx,
            rot_cy=rot_cy,
            source_is_wgs84=source_is_wgs84,
        )
        if new_geom is None:
            t = geom.get("type", "Geometry")
            skipped[t] = skipped.get(t, 0) + 1
            continue
        out_features.append({"type": "Feature", "properties": props, "geometry": new_geom})

    try:
        return build_collection(
            out_features,
            epsg=out_epsg,
            coordinate_mode=mode,
            rotation_deg=rotation_deg,
            source_epsg=out_epsg,
            skipped=skipped,
        )
    except ValueError as e:
        raise ConversionError(str(e)) from e


def _transform_geom(geom, *, mode, transformer, unit_scale, offset_x, offset_y,
                    rotation_deg, rot_cx, rot_cy, source_is_wgs84):
    if not geom:
        return None
    t = geom.get("type")
    c = geom.get("coordinates")
    if t == "Point":
        if not isinstance(c, (list, tuple)) or len(c) < 2:
            return None
        x, y = _tx(c[0], c[1], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
        return {"type": "Point", "coordinates": [x, y]}
    if t == "LineString":
        pts = _tx_line(c or [], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
        return {"type": "LineString", "coordinates": pts} if len(pts) >= 2 else None
    if t == "Polygon":
        rings = []
        for ring in c or []:
            pts = _tx_line(ring or [], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
            if len(pts) >= 4:
                rings.append(pts)
        return {"type": "Polygon", "coordinates": rings} if rings else None
    if t == "MultiPoint":
        pts = _tx_line(c or [], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
        # split to points? keep as multiple features not possible here; convert to LineString-like? No.
        # Represent as GeometryCollection of points
        return {"type": "MultiPoint", "coordinates": pts} if pts else None
    if t == "MultiLineString":
        lines = []
        for line in c or []:
            pts = _tx_line(line or [], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
            if len(pts) >= 2:
                lines.append(pts)
        return {"type": "MultiLineString", "coordinates": lines} if lines else None
    if t == "MultiPolygon":
        polys = []
        for poly in c or []:
            rings = []
            for ring in poly or []:
                pts = _tx_line(ring or [], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
                if len(pts) >= 4:
                    rings.append(pts)
            if rings:
                polys.append(rings)
        return {"type": "MultiPolygon", "coordinates": polys} if polys else None
    if t == "GeometryCollection":
        geoms = []
        for g in geom.get("geometries") or []:
            tg = _transform_geom(g, mode=mode, transformer=transformer, unit_scale=unit_scale, offset_x=offset_x, offset_y=offset_y,
                                 rotation_deg=rotation_deg, rot_cx=rot_cx, rot_cy=rot_cy, source_is_wgs84=source_is_wgs84)
            if tg:
                geoms.append(tg)
        return {"type": "GeometryCollection", "geometries": geoms} if geoms else None
    return None


def _tx(x, y, mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84):
    # For GIS sources: in indoor mode, just apply transform to raw coords.
    # In EPSG mode: if source is already WGS84, apply scale/offset/rotation to lon/lat? (usually not desired)
    # but better: if source_is_wgs84 and mode==epsg, assume coords already lon/lat and only apply offset/scale if user asked.
    if source_is_wgs84 and mode == "epsg":
        # coords are already lon/lat. Apply scale/offset/rotation as planar tweak only if non-default.
        if unit_scale != 1.0 or offset_x != 0.0 or offset_y != 0.0 or rotation_deg:
            return apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
        return float(x), float(y)
    if source_is_wgs84 and mode == "indoor":
        # treat as planar numbers
        return apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
    # source is planar/unknown CRS
    if mode == "indoor":
        return apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
    # EPSG mode, source planar: project using transformer (user epsg is source CRS)
    sx, sy = apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)
    return transformer.transform(sx, sy)


def _tx_line(coords, mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84):
    out = []
    for p in coords or []:
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        x, y = _tx(p[0], p[1], mode, transformer, unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy, source_is_wgs84)
        if math.isfinite(x) and math.isfinite(y):
            out.append([x, y])
    return out


def _read_geojson(path: Path, fallback_layer: str):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as e:
        raise ConversionError(f"Could not read GeoJSON: {e}") from e
    return _geojson_obj_to_features(data, fallback_layer)


def _geojson_obj_to_features(data, fallback_layer: str):
    skipped = {}
    features = []
    source_is_wgs84 = True  # RFC7946 default
    # detect CRS hint (old GeoJSON)
    crs = (data or {}).get("crs")
    if isinstance(crs, dict):
        # legacy CRS; treat as not necessarily WGS84
        source_is_wgs84 = False
    t = (data or {}).get("type")
    if t == "FeatureCollection":
        raw = data.get("features") or []
    elif t == "Feature":
        raw = [data]
    elif t in ("Point", "LineString", "Polygon", "MultiPoint", "MultiLineString", "MultiPolygon", "GeometryCollection"):
        raw = [{"type": "Feature", "properties": {}, "geometry": data}]
    else:
        raise ConversionError("JSON is not a valid GeoJSON object.")

    for item in raw:
        if not isinstance(item, dict):
            continue
        geom = item.get("geometry")
        if not geom:
            skipped["null_geometry"] = skipped.get("null_geometry", 0) + 1
            continue
        props = dict(item.get("properties") or {})
        props.setdefault("layer", layer_from_props(props, fallback_layer))
        if not props.get("layer"):
            props["layer"] = fallback_layer
        features.append({"type": "Feature", "properties": props, "geometry": geom})
    return features, skipped, source_is_wgs84


def _read_kml(path: Path, fallback_layer: str):
    try:
        tree = ET.parse(str(path))
    except Exception as e:
        raise ConversionError(f"Could not read KML: {e}") from e
    root = tree.getroot()
    ns = {"kml": "http://www.opengis.net/kml/2.2"}
    # also handle no-namespace
    placemarks = root.findall('.//kml:Placemark', ns) + root.findall('.//Placemark')
    features = []
    skipped = {}
    for pm in placemarks:
        name = _kml_text(pm, 'name')
        # find geometry
        geom = None
        for tag, fn in (('Point', _kml_point), ('LineString', _kml_linestring), ('Polygon', _kml_polygon),
                        ('MultiGeometry', _kml_multigeometry)):
            el = pm.find(f'kml:{tag}', ns)
            if el is None:
                el = pm.find(tag)
            if el is not None:
                geom = fn(el, ns)
                break
        if geom is None:
            skipped['Placemark'] = skipped.get('Placemark', 0) + 1
            continue
        props = {"layer": name or fallback_layer, "name": name or "", "text": name or "", "type": geom.get("type", "KML")}
        features.append({"type": "Feature", "properties": props, "geometry": geom})
    return features, skipped, True  # KML is WGS84


def _kml_text(el, tag):
    # try namespaced and plain
    for ns_uri in ("http://www.opengis.net/kml/2.2", ""):
        child = el.find(f"{{{ns_uri}}}{tag}") if ns_uri else el.find(tag)
        if child is not None and child.text:
            return child.text.strip()
    return None


def _parse_kml_coords(text: str):
    pts = []
    for token in (text or "").strip().split():
        parts = token.split(',')
        if len(parts) >= 2:
            try:
                pts.append([float(parts[0]), float(parts[1])])
            except Exception:
                continue
    return pts


def _kml_point(el, ns):
    c = _kml_text(el, 'coordinates')
    pts = _parse_kml_coords(c or '')
    return {"type": "Point", "coordinates": pts[0]} if pts else None


def _kml_linestring(el, ns):
    c = _kml_text(el, 'coordinates')
    pts = _parse_kml_coords(c or '')
    return {"type": "LineString", "coordinates": pts} if len(pts) >= 2 else None


def _kml_polygon(el, ns):
    rings = []
    for ring_name in ('outerBoundaryIs', 'innerBoundaryIs'):
        for boundary in el.findall(f'.//kml:{ring_name}', ns) + el.findall(f'.//{ring_name}'):
            # coordinates may be under LinearRing
            c = _kml_text(boundary, 'coordinates')
            if not c:
                for lr in boundary.findall('.//kml:LinearRing', ns) + boundary.findall('.//LinearRing'):
                    c = _kml_text(lr, 'coordinates')
                    if c:
                        break
            pts = _parse_kml_coords(c or '')
            if len(pts) >= 3:
                if pts[0] != pts[-1]:
                    pts = pts + [pts[0]]
                rings.append(pts)
    return {"type": "Polygon", "coordinates": rings} if rings else None


def _kml_multigeometry(el, ns):
    geoms = []
    for tag, fn in (('Point', _kml_point), ('LineString', _kml_linestring), ('Polygon', _kml_polygon)):
        for child in el.findall(f'kml:{tag}', ns) + el.findall(tag):
            g = fn(child, ns)
            if g:
                geoms.append(g)
    return {"type": "GeometryCollection", "geometries": geoms} if geoms else None


def _read_gpkg(path: Path, fallback_layer: str):
    # Read via sqlite3 in read-only mode; parse minimal WKB. Avoids pyarrow/geopandas.
    try:
        conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    except Exception as e:
        raise ConversionError(f"Could not open GPKG: {e}") from e
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        valid_tables = {r[0] for r in cur.fetchall() if isinstance(r[0], str)}
        cur.execute("SELECT table_name, column_name FROM gpkg_geometry_columns")
        tables = cur.fetchall()
        if not tables:
            raise ConversionError("GPKG has no geometry tables.")
        features = []
        skipped = {}
        source_is_wgs84 = False
        for table_name, geom_col in tables:
            if not isinstance(table_name, str) or table_name not in valid_tables:
                skipped[str(table_name)] = skipped.get(str(table_name), 0) + 1
                continue
            qtable = _quote_ident(table_name)
            # get columns from validated table identifier
            cur.execute(f"PRAGMA table_info({qtable})")
            cols = [r[1] for r in cur.fetchall() if isinstance(r[1], str)]
            if geom_col not in cols:
                continue
            col_list = ", ".join(_quote_ident(c) for c in cols)
            cur.execute(f"SELECT {col_list} FROM {qtable}")
            for row in cur.fetchall():
                rowd = dict(zip(cols, row))
                geom_blob = rowd.pop(geom_col, None)
                geom = _parse_gpkg_geom(geom_blob)
                if geom is None:
                    skipped[table_name] = skipped.get(table_name, 0) + 1
                    continue
                props = {k: v for k, v in rowd.items() if v is not None}
                props.setdefault("layer", layer_from_props(props, table_name or fallback_layer))
                txt = text_from_props(props)
                if txt and not props.get("text"):
                    props["text"] = txt
                features.append({"type": "Feature", "properties": props, "geometry": geom})
        # crude CRS detection: assume planar unless 4326 name found
        try:
            cur.execute("SELECT srs_id, organization, organization_coordsys_id FROM gpkg_spatial_ref_sys")
            for srs_id, org, org_id in cur.fetchall():
                if str(org).upper() == 'EPSG' and int(org_id) == 4326:
                    source_is_wgs84 = True
                    break
        except Exception:
            pass
        return features, skipped, source_is_wgs84
    finally:
        conn.close()


def _parse_gpkg_geom(blob):
    # GeoPackage geometry blob: magic 'GP' + version + flags + srs_id + WKB
    if not blob:
        return None
    b = bytes(blob)
    if len(b) < 8:
        return None
    if b[:2] == b'GP':
        flags = b[3]
        envelope_indicator = (flags >> 1) & 0x07
        env_sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
        header_len = 8 + env_sizes.get(envelope_indicator, 0)
        wkb = b[header_len:]
    else:
        wkb = b
    try:
        return _wkb_to_geojson(wkb)
    except Exception:
        return None


def _parse_wkb_type(geom_type: int) -> tuple[int, bool, bool, bool]:
    """Decode EWKB/ISO WKB geometry type integer into (base, has_srid, has_z, has_m)."""
    has_srid = bool(geom_type & 0x20000000)
    ewkb_z = bool(geom_type & 0x80000000)
    ewkb_m = bool(geom_type & 0x40000000)
    raw_type = geom_type & 0x0FFFFFFF
    iso_band = raw_type // 1000
    base = raw_type % 1000
    has_z = ewkb_z or iso_band in (1, 3)
    has_m = ewkb_m or iso_band in (2, 3)
    return base, has_srid, has_z, has_m


def _wkb_to_geojson(wkb: bytes):
    if len(wkb) < 5:
        return None
    endian = wkb[0]
    fmt = '<' if endian == 1 else '>'
    geom_type = struct.unpack(fmt + 'I', wkb[1:5])[0]
    base, has_srid, has_z, has_m = _parse_wkb_type(geom_type)
    offset = 5
    if has_srid:
        offset += 4
    dims = 2 + (1 if has_z else 0) + (1 if has_m else 0)

    def read_point(off):
        end = off + 8 * dims
        if end > len(wkb):
            raise ValueError("Truncated WKB point")
        vals = struct.unpack(fmt + 'd' * dims, wkb[off:end])
        return end, [float(vals[0]), float(vals[1])]

    def read_line(off):
        if off + 4 > len(wkb):
            raise ValueError("Truncated WKB length")
        (n,) = struct.unpack(fmt + 'I', wkb[off:off+4]); off += 4
        if n > (len(wkb) - off) // (8 * dims):
            raise ValueError("Invalid WKB vertex count")
        pts = []
        for _ in range(n):
            off, p = read_point(off)
            pts.append(p)
        return off, pts

    if base == 1:
        _, pt = read_point(offset)
        return {"type": "Point", "coordinates": pt}
    if base == 2:
        _, pts = read_line(offset)
        return {"type": "LineString", "coordinates": pts}
    if base == 3:
        if offset + 4 > len(wkb):
            return None
        (n_rings,) = struct.unpack(fmt + 'I', wkb[offset:offset+4]); off = offset+4
        rings = []
        for _ in range(n_rings):
            off, ring = read_line(off)
            rings.append(ring)
        return {"type": "Polygon", "coordinates": rings}
    if base in (4,5,6,7):
        if offset + 4 > len(wkb):
            return None
        (n,) = struct.unpack(fmt + 'I', wkb[offset:offset+4]); off = offset+4
        parts = []
        for _ in range(n):
            child = _wkb_to_geojson(wkb[off:])
            next_off = _wkb_advance(wkb, off)
            if next_off <= off:
                break
            off = next_off
            if child:
                parts.append(child)
        mapping = {4: 'MultiPoint', 5: 'MultiLineString', 6: 'MultiPolygon', 7: 'GeometryCollection'}
        if base == 7:
            return {"type": "GeometryCollection", "geometries": parts}
        # flatten coords
        coords = []
        for p in parts:
            if p.get('type') in ('Point', 'LineString', 'Polygon'):
                coords.append(p['coordinates'])
        return {"type": mapping[base], "coordinates": coords}
    return None


def _wkb_advance(wkb: bytes, offset: int) -> int:
    # Walk a WKB geometry to find its end.
    if offset + 5 > len(wkb):
        return len(wkb)
    endian = wkb[offset]
    fmt = '<' if endian == 1 else '>'
    geom_type = struct.unpack(fmt + 'I', wkb[offset+1:offset+5])[0]
    base, has_srid, has_z, has_m = _parse_wkb_type(geom_type)
    off = offset + 5
    if has_srid:
        off += 4
    dims = 2 + (1 if has_z else 0) + (1 if has_m else 0)
    if base == 1:
        return off + 8 * dims
    if base == 2:
        if off + 4 > len(wkb):
            return len(wkb)
        (n,) = struct.unpack(fmt + 'I', wkb[off:off+4]); return off + 4 + n * 8 * dims
    if base == 3:
        if off + 4 > len(wkb):
            return len(wkb)
        (n_rings,) = struct.unpack(fmt + 'I', wkb[off:off+4]); off += 4
        for _ in range(n_rings):
            if off + 4 > len(wkb):
                return len(wkb)
            (n,) = struct.unpack(fmt + 'I', wkb[off:off+4]); off += 4 + n * 8 * dims
        return off
    if base in (4,5,6,7):
        if off + 4 > len(wkb):
            return len(wkb)
        (n,) = struct.unpack(fmt + 'I', wkb[off:off+4]); off += 4
        for _ in range(n):
            next_off = _wkb_advance(wkb, off)
            if next_off <= off:
                return len(wkb)
            off = next_off
        return off
    return len(wkb)


def _read_shapefile_zip(path: Path, fallback_layer: str):
    # find .shp inside zip and guard against zip bombs / path traversal
    with zipfile.ZipFile(str(path)) as z:
        infos = z.infolist()
        total_uncompressed = sum(i.file_size for i in infos)
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ConversionError("ZIP expands beyond 250 MB safety limit.")
        for info in infos:
            if info.filename.startswith(("/", "\\")) or ".." in Path(info.filename).parts:
                raise ConversionError("ZIP contains unsafe file paths.")
        names = [i.filename for i in infos if i.filename.lower().endswith('.shp')]
    if not names:
        raise ConversionError("ZIP does not contain a .shp file.")
    # prefer shortest path (top-level)
    names.sort(key=lambda n: (n.count('/'), len(n)))
    shp_name = names[0]
    vsi = f"/vsizip/{Path(path).as_posix()}/{shp_name}"
    pyogrio = _require_pyogrio()
    try:
        info = pyogrio.read_info(vsi)
        try:
            df = pyogrio.read_dataframe(vsi)
        except Exception as exc:
            raise ConversionError(
                "Zipped shapefile import is unavailable in this environment (requires geopandas + pyogrio). "
                "Export your shapefile to GeoJSON or GeoPackage (.gpkg) and upload that instead."
            ) from exc
        return _features_from_geodataframe(df, fallback_layer, info)
    except ConversionError:
        raise
    except Exception as e:
        raise ConversionError(f"Could not read zipped shapefile: {e}") from e


def _features_from_geodataframe(df, fallback_layer: str, info: dict):
    features = []
    skipped = {}
    source_is_wgs84 = False
    try:
        crs = df.crs
        if crs:
            epsg = crs.to_epsg()
            source_is_wgs84 = (epsg == 4326)
    except Exception:
        pass
    for _, row in df.iterrows():
        geom = row.geometry
        if geom is None or getattr(geom, 'is_empty', True):
            skipped['empty'] = skipped.get('empty', 0) + 1
            continue
        props = {k: v for k, v in row.drop(labels='geometry').to_dict().items() if v is not None}
        props.setdefault('layer', layer_from_props(props, fallback_layer))
        txt = text_from_props(props)
        if txt and not props.get('text'):
            props['text'] = txt
        try:
            import json as _json
            geom_json = _json.loads(geom.to_json()) if hasattr(geom, 'to_json') else geom.__geo_interface__
        except Exception:
            geom_json = geom.__geo_interface__
        features.append({"type": "Feature", "properties": props, "geometry": geom_json})
    return features, skipped, source_is_wgs84


def _features_from_arrow(table, fallback_layer: str, info: dict):
    # table is (meta, table) or pyarrow table depending on version
    # pyogrio.read_arrow returns (arrow_obj, meta) or just table
    features = []
    skipped = {}
    source_is_wgs84 = False
    raise ConversionError("Arrow shapefile path not fully supported in this environment.")
