"""Compatibility shim. CAD import logic lives in importers/cad.py."""
from importers.cad import (  # noqa: F401
    ConversionError,
    convert,
    dwg_to_dxf,
    _aci_hex,
    _apply_transform,
    _entity_rgb,
    _entity_to_geoms,
    _flatten,
    _flatten_hatch,
    _iter_entities,
    _iter_nested,
    _layer_colors,
)
