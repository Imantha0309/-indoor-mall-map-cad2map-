"""Importer registry.

Each importer module exposes convert(path, **kwargs) and returns the same internal
GeoJSON structure (FeatureCollection with features containing layer/type/geometry/etc.).
Importers are loaded lazily so optional heavy dependencies (ifcopenshell, pyogrio,
pymupdf) are only required when that file type is actually used.
"""
from __future__ import annotations

from importlib import import_module
from pathlib import Path

from .cad import ConversionError  # noqa: F401  (always available)

# Registry: file extension -> importer module name
IMPORTERS = {
    ".dxf": "cad",
    ".dwg": "cad",
    ".geojson": "gis",
    ".json": "gis",
    ".zip": "gis",
    ".gpkg": "gis",
    ".kml": "gis",
    ".svg": "svg",
    ".dgn": "dgn",
    ".pdf": "pdf",
    ".ifc": "ifc",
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
    module_name = IMPORTERS.get(ext)
    if module_name is None:
        supported = ", ".join(supported_extensions())
        label = ext or "(no extension)"
        raise ConversionError(f"Unsupported file type '{label}'. Supported: {supported}")
    try:
        module = import_module(f".{module_name}", __package__)
    except ImportError as exc:
        raise ConversionError(
            f"The {ext} importer needs an optional dependency that is not installed ({exc})."
        ) from exc
    return module.convert


def is_supported(ext_or_path: str | Path) -> bool:
    return _ext(ext_or_path) in IMPORTERS


def convert(path: Path, **kwargs):
    """Dispatch to the importer for *path* based on file extension."""
    importer = get_importer(path)
    return importer(path, **kwargs)
