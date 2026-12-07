"""DGN importer.

Strategy:
1) Try ODA File Converter to convert DGN -> DXF, then reuse DXF importer.
2) Fallback to pyogrio/GDAL.
3) If both fail, return a clear export message.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .cad import ConversionError, convert as convert_dxf
from .gis import _require_pyogrio

SUPPORTED = {".dgn"}


def _dgn_to_dxf_via_oda(dgn_path: Path, out_dir: Path) -> Path:
    out_path = out_dir / (dgn_path.stem + ".dxf")
    oda = shutil.which("ODAFileConverter") or os.environ.get("ODA_FILE_CONVERTER")
    if not oda:
        raise ConversionError("ODA File Converter not found")
    in_dir = out_dir / "oda_in"
    in_dir.mkdir(exist_ok=True)
    shutil.copy(dgn_path, in_dir / dgn_path.name)
    proc = subprocess.run(
        [oda, str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1"],
        capture_output=True, text=True, timeout=180,
    )
    if out_path.exists():
        return out_path
    # ODA sometimes names differently; look for any dxf
    dxfs = list(out_dir.glob("*.dxf"))
    if dxfs:
        return dxfs[0]
    raise ConversionError(proc.stderr.strip()[:300] or "ODA File Converter could not convert this DGN.")


def convert(path: Path, epsg: int | None = None, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0,
            coordinate_mode: str = "epsg", rotation_deg: float = 0.0) -> dict:
    # 1) ODA -> DXF -> existing DXF importer
    oda_error = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            dxf_path = _dgn_to_dxf_via_oda(Path(path), Path(tmp))
            return convert_dxf(
                dxf_path,
                epsg=epsg,
                unit_scale=unit_scale,
                offset_x=offset_x,
                offset_y=offset_y,
                coordinate_mode=coordinate_mode,
                rotation_deg=rotation_deg,
            )
    except Exception as e:
        oda_error = e

    # 2) Fallback to pyogrio/GDAL
    try:
        pyogrio = _require_pyogrio()
        # Use GIS path by reading via pyogrio as a vector source
        from .gis import _read_gpkg, _transform_geom, _tx_line  # not needed
        # Read generically via pyogrio
        from .common import build_collection, layer_from_props, make_transformer, normalize_layer, text_from_props, iter_points, apply_transform
        from .gis import _transform_geom
        mode, transformer, out_epsg = make_transformer(epsg, coordinate_mode)
        info = pyogrio.read_info(str(path))
        # try geopandas path
        try:
            df = pyogrio.read_dataframe(str(path))
            from .gis import _features_from_geodataframe
            features, skipped, source_is_wgs84 = _features_from_geodataframe(df, Path(path).stem, info)
        except Exception:
            raise ConversionError("DGN could not be read by GDAL/pyogrio in this environment.")
        # transform as GIS does
        import math
        rot_cx = rot_cy = 0.0
        if mode == "indoor" and rotation_deg:
            minx=miny=math.inf; maxx=maxy=-math.inf
            for f in features:
                for px,py in iter_points(f.get('geometry') or {}):
                    minx=min(minx,px); miny=min(miny,py); maxx=max(maxx,px); maxy=max(maxy,py)
            if minx!=math.inf:
                cx=(minx+maxx)/2.0; cy=(miny+maxy)/2.0
                rot_cx=cx*unit_scale+offset_x; rot_cy=cy*unit_scale+offset_y
        from .gis import _transform_geom as _tg
        out=[]
        for f in features:
            geom=f.get('geometry') or {}; props=dict(f.get('properties') or {})
            props.setdefault('layer', layer_from_props(props, Path(path).stem))
            props['layer']=normalize_layer(props.get('layer'), Path(path).stem)
            txt=text_from_props(props)
            if txt and not props.get('text'): props['text']=txt
            props.setdefault('type', geom.get('type','Geometry'))
            props.setdefault('color', '#3388ff')
            g=_tg(geom, mode=mode, transformer=transformer, unit_scale=unit_scale, offset_x=offset_x, offset_y=offset_y,
                  rotation_deg=rotation_deg, rot_cx=rot_cx, rot_cy=rot_cy, source_is_wgs84=source_is_wgs84)
            if g: out.append({'type':'Feature','properties':props,'geometry':g})
        return build_collection(out, epsg=out_epsg, coordinate_mode=mode, rotation_deg=rotation_deg, source_epsg=out_epsg, skipped=skipped)
    except ConversionError:
        pass
    except Exception:
        pass

    # 3) Clear message
    raise ConversionError(
        "Could not import this DGN file. Export DGN V8 files to DXF or DWG from MicroStation and upload the exported file."
    )
