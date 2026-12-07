"""Importer registry.

Each importer module exposes convert(path, **kwargs) and returns the same internal
GeoJSON structure (FeatureCollection with features containing layer/type/geometry/etc.).
"""
from __future__ import annotations

from pathlib import Path

from .cad import ConversionError, convert as convert_cad
from .gis import convert as convert_gis
from .svg import convert as convert_svg
from .dgn import convert as convert_dgn
from .pdf import convert as convert_pdf
from .ifc import convert as convert_ifc

# Registry: file extension -> importer convert() callable
IMPORTERS = {
    ".dxf": convert_cad,
    ".dwg": convert_cad,
    ".geojson": convert_gis,
    ".json": convert_gis,
    ".zip": convert_gis,
    ".gpkg": convert_gis,
    ".kml": convert_gis,
    ".svg": convert_svg,
    ".dgn": convert_dgn,
    ".pdf": convert_pdf,
    ".ifc": convert_ifc,
}


def _ext(ext_or_path: str | Path) -> str:
    raw = str(ext_or_path or "").lower()
    if raw.startswith(".") and "/" not in raw and "\\" not in raw:
        # bare extension like ".dxf"
        return raw
    return Path(raw).suffix.lower()


def supported_extensions() -> list[str]:
    return sorted(IMPORTERS.keys())


def get_importer(ext_or_path: str | Path):
    ext = _ext(ext_or_path)
    importer = IMPORTERS.get(ext)
    if importer is None:
        supported = ", ".join(supported_extensions())
        label = ext or "(no extension)"
        raise ConversionError(f"Unsupported file type '{label}'. Supported: {supported}")
    return importer


def is_supported(ext_or_path: str | Path) -> bool:
    return _ext(ext_or_path) in IMPORTERS


def convert(path: Path, **kwargs):
    """Dispatch to the importer for *path* based on file extension."""
    importer = get_importer(path)
    return importer(path, **kwargs)
