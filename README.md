# CAD to Map

Upload a DXF or DWG drawing, pick its coordinate system (EPSG code), and view it
on an interactive Leaflet map.

## Run

    pip install -r requirements.txt
    uvicorn main:app --port 8000

Open http://localhost:8000, upload `sample.dxf` and enter EPSG `32644`.

## What it does

- Parses LINE, LWPOLYLINE, POLYLINE, CIRCLE, ARC, ELLIPSE, SPLINE, HATCH, SOLID,
  3DFACE, POINT, TEXT, MTEXT. Curves are flattened; INSERT blocks are exploded.
- Reprojects from the EPSG code you give to WGS84 (pyproj).
- Map UI: layer toggles with CAD colors, click popups, street/satellite basemaps,
  GeoJSON download.
- Advanced options: unit scale (e.g. 0.001 for mm drawings) and X/Y offset.

## DWG support

DWG is converted to DXF on the server. Install one of:

- LibreDWG (`dwg2dxf` on PATH), or
- ODA File Converter (`ODAFileConverter` on PATH or `ODA_FILE_CONVERTER` env var).

Without either, DWG uploads return a clear error asking for a DXF.

## Notes

- The drawing must use real-world coordinates in a known CRS. Drawings in local
  (0,0) coordinates need a transform/offset first.
- Sri Lanka: SLD99 is EPSG:5235; UTM 44N is EPSG:32644.
- Dimensions, leaders and images are not rendered yet.
