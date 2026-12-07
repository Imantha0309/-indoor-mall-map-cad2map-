"""PDF importer using PyMuPDF."""
from __future__ import annotations

import math
from pathlib import Path

from .cad import ConversionError
from .common import apply_transform, build_collection, normalize_layer, point_in_polygon

SUPPORTED = {".pdf"}
MIN_VECTOR_SHAPES = 10  # below this, likely a scan


def _require_fitz():
    try:
        import fitz  # PyMuPDF
        return fitz
    except Exception:
        try:
            import pymupdf as fitz
            return fitz
        except Exception as e:
            raise ConversionError(
                f"PDF import requires PyMuPDF (pymupdf): {e}"
            ) from e


def convert(path: Path, epsg: int | None = None, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0,
            coordinate_mode: str = "epsg", rotation_deg: float = 0.0) -> dict:
    fitz = _require_fitz()
    mode = (coordinate_mode or "epsg").lower()
    if mode not in ("epsg", "indoor"):
        raise ConversionError("coordinate_mode must be 'epsg' or 'indoor'")
    if mode == "epsg" and epsg is None:
        raise ConversionError("EPSG code is required for real-world (EPSG) mode. Use Indoor mode for PDF plans.")

    try:
        doc = fitz.open(str(path))
    except Exception as e:
        raise ConversionError(f"Could not read PDF: {e}") from e

    try:
        if doc.page_count == 0:
            raise ConversionError("PDF has no pages.")

        all_floor_results = []
        for page_index in range(doc.page_count):
            page = doc.load_page(page_index)
            floor_name = f"Page {page_index + 1}"
            features, vector_count = _convert_page(page, floor_name, unit_scale, offset_x, offset_y, rotation_deg)
            if vector_count < MIN_VECTOR_SHAPES:
                # scanned/raster page
                raise ConversionError(
                    f"{floor_name} looks like a scanned PDF/image (only {vector_count} vector shapes found). "
                    "It needs tracing instead of vector import. Use Trace plan mode to draw over it."
                )
            all_floor_results.append({"name": floor_name, "features": features, "vector_count": vector_count})

        if not all_floor_results:
            raise ConversionError("No supported geometry found in the PDF.")

        # single page: return normal shape (backward compatible)
        if len(all_floor_results) == 1:
            features = all_floor_results[0]["features"]
            try:
                result = build_collection(features, epsg=epsg, coordinate_mode=mode, rotation_deg=rotation_deg, source_epsg=epsg, skipped={})
            except ValueError as e:
                raise ConversionError(str(e)) from e
            result["cad"]["source_format"] = "pdf"
            return result

        # multi-page: return floors for staging (minimal multi-floor plumbing)
        floors = []
        all_features = []
        for fr in all_floor_results:
            try:
                col = build_collection(fr["features"], epsg=epsg, coordinate_mode=mode, rotation_deg=rotation_deg, source_epsg=epsg, skipped={})
            except ValueError:
                col = {"type": "FeatureCollection", "features": fr["features"], "cad": {"layers": [], "bounds": [0,0,0,0], "feature_count": len(fr["features"]), "skipped": {}, "source_epsg": epsg, "coordinate_mode": mode, "rotation_deg": rotation_deg}}
            for f in col.get("features", []):
                props = f.setdefault("properties", {})
                props["_floor"] = fr["name"]
            floors.append({"name": fr["name"], "converted": col, "features": col.get("features", [])})
            all_features.extend(col.get("features", []))

        # top-level result is first floor for compatibility, plus floors list
        first = floors[0]["converted"]
        result = {
            **first,
            "floors": [{"name": fl["name"], "features": fl["features"], "converted": fl["converted"]} for fl in floors],
            "cad": {**(first.get("cad") or {}), "floor_count": len(floors), "source_format": "pdf"},
        }
        return result
    finally:
        doc.close()


def _convert_page(page, floor_name: str, unit_scale: float, offset_x: float, offset_y: float, rotation_deg: float):
    drawings = page.get_drawings()
    words = page.get_text("words")  # (x0,y0,x1,y1,word,block,line,wordno)
    features = []
    vector_count = 0

    # rotation center
    rect = page.rect
    rcx = (rect.x0 + rect.x1) / 2.0 * unit_scale + offset_x
    rcy = (rect.y0 + rect.y1) / 2.0 * unit_scale + offset_y

    def tx(x, y):
        # PDF y goes down; keep as-is (indoor planar). User can scale/offset/rotate.
        return apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rcx, rcy)

    for d in drawings:
        for item in d.get("items", []):
            op = item[0]
            if op == "l":  # line
                p1, p2 = item[1], item[2]
                coords = [list(tx(p1.x, p1.y)), list(tx(p2.x, p2.y))]
                features.append(_feat("LineString", coords, floor_name, "PDF_LINE"))
                vector_count += 1
            elif op == "re":  # rectangle
                r = item[1]
                coords = [list(tx(r.x0, r.y0)), list(tx(r.x1, r.y0)), list(tx(r.x1, r.y1)), list(tx(r.x0, r.y1)), list(tx(r.x0, r.y0))]
                features.append(_feat("Polygon", [coords], floor_name, "PDF_RECT", closed=True))
                vector_count += 1
            elif op == "c":  # cubic bezier
                p1, p2, p3, p4 = item[1], item[2], item[3], item[4]
                pts = _cubic((p1.x,p1.y),(p2.x,p2.y),(p3.x,p3.y),(p4.x,p4.y))
                coords = [list(tx(x,y)) for x,y in pts]
                features.append(_feat("LineString", coords, floor_name, "PDF_CURVE"))
                vector_count += 1
            elif op == "qu":  # quad
                quad = item[1]
                pts = [(quad.ul.x, quad.ul.y), (quad.ur.x, quad.ur.y), (quad.lr.x, quad.lr.y), (quad.ll.x, quad.ll.y), (quad.ul.x, quad.ul.y)]
                coords = [list(tx(x,y)) for x,y in pts]
                features.append(_feat("Polygon", [coords], floor_name, "PDF_QUAD", closed=True))
                vector_count += 1
        # closed path check via rect
        r = d.get("rect")
        if r and d.get("closePath") and not d.get("items"):
            coords = [list(tx(r.x0, r.y0)), list(tx(r.x1, r.y0)), list(tx(r.x1, r.y1)), list(tx(r.x0, r.y1)), list(tx(r.x0, r.y0))]
            features.append(_feat("Polygon", [coords], floor_name, "PDF_PATH", closed=True))
            vector_count += 1

    # text features and attachment
    text_points = []
    for w in words:
        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4]
        if not str(text).strip():
            continue
        cx = (x0 + x1) / 2.0
        cy = (y0 + y1) / 2.0
        px, py = tx(cx, cy)
        tp = {"type":"Feature","properties":{"layer": floor_name, "type":"TEXT", "color":"#666666", "text": str(text).strip(), "name": str(text).strip()}, "geometry":{"type":"Point","coordinates":[px,py]}}
        features.append(tp)
        text_points.append(tp)

    # attach text to containing shape (for store naming hints)
    for tp in text_points:
        pt = tp["geometry"]["coordinates"]
        for f in features:
            geom = f.get("geometry") or {}
            if geom.get("type") == "Polygon":
                if point_in_polygon(pt, geom.get("coordinates") or []):
                    props = f.setdefault("properties", {})
                    # append/assign text; keep first
                    existing = props.get("text")
                    if not existing:
                        props["text"] = tp["properties"]["text"]
                        props.setdefault("name", tp["properties"]["text"])
                    break

    return features, vector_count


def _feat(gtype, coords, layer, typ, closed=False):
    props = {"layer": normalize_layer(layer, 'PDF'), "type": typ, "color": "#3388ff"}
    if closed:
        props["closed"] = True
    return {"type": "Feature", "properties": props, "geometry": {"type": gtype, "coordinates": coords}}


def _cubic(p0,p1,p2,p3,n=16):
    pts=[]
    for i in range(n+1):
        t=i/n; mt=1-t
        x=mt*mt*mt*p0[0]+3*mt*mt*t*p1[0]+3*mt*t*t*p2[0]+t*t*t*p3[0]
        y=mt*mt*mt*p0[1]+3*mt*mt*t*p1[1]+3*mt*t*t*p2[1]+t*t*t*p3[1]
        pts.append((x,y))
    return pts
