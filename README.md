# CAD to Map – Interactive Indoor Mapping

Upload architectural/GIS floor plans, review and tag spaces/facilities in a Leaflet editor, persist multi-floor projects on disk, and navigate them in an interactive SVG multi-floor indoor map viewer with step-free routing. Built for any building type – malls, hospitals, universities, offices, hotels, airports – with a shopping mall only as one possible use case.

## Run

```bash
pip install -r requirements.txt
uvicorn main:app --port 8000
```

Open `http://localhost:8000` (editor) or `http://localhost:8000/static/mall.html` (map viewer; demo data when no project is loaded).

## Supported Formats

- **CAD:** `.dxf`, `.dwg` (requires LibreDWG `dwg2dxf` or ODA File Converter on server; `.dxf` is retained in `source/` when converted)
- **BIM / Vector / Docs:** `.ifc` (`ifcopenshell`), `.pdf` (vector PDFs via `pymupdf`), `.svg`, `.dgn` (requires ODA File Converter or GDAL/pyogrio)
- **GIS:** `.geojson`, `.json`, `.kml`, `.gpkg` (read-only SQLite + ISO/EWKB parser), `.zip` shapefile (requires `geopandas` + `pyogrio`; otherwise export to GeoJSON/GPKG)

## Key Features & Workflow

1. **Upload & convert** via `POST /api/projects` (offloaded to threadpool).
2. **Review & tag** layers/shapes on the Leaflet canvas (`space`, `facility`, `wall`). Auto-detection excludes wall layers, hatches, round shapes, and outliers, and never auto-redirects away from review. Rooms enclosed by wall linework are reconstructed as reviewable spaces.
3. **Multi-floor staging:** Staged floor geometry is saved in separate files under `projects/<id>/floors/*.geojson`; `project.json` stores metadata only.
4. **Build & navigate:** `POST /api/projects/{id}/build` writes `directory.geojson`, and `GET /api/projects/{id}/model` serves the canonical navigation model for DXF *and* non-DXF projects. `GET /api/projects/{id}/map.json` serves the schema-v2 map document (`spaces`, `facilities`, `entrances`, `connectors`, `obstacles`), upgrading older projects on read.
5. **Export:** Download CAD GeoJSON, map GeoJSON, or a self-contained static site `.zip` (includes `index.html`, `routing.js`, `map-data.geojson`, `README.txt`).
6. **3D viewer:** the Map page switches between 2D and 3D without losing the selected project, floor, space or route. 3D is generated from the same navigation model: extruded walls with carved door openings and door leaves, category-coloured room surfaces with an editable per-project palette, facility symbols, optional furniture, stacked or exploded floors, orbit/pan/zoom on mouse and touch, double-click focus, hover tooltips and the routed path with start/destination markers. Three.js is vendored under `static/vendor/` and the viewer lives in `static/viewer3d.js`.

## Optional AI Helpers

Set environment variables to enable optional layer/outline suggestions:

- `GEMINI_API_KEY` (sent via `x-goog-api-key` header) — optional `GEMINI_MODEL`
- `ANTHROPIC_API_KEY` — optional `ANTHROPIC_MODEL`
- `LLM_PROVIDER` (`gemini` or `anthropic`)

## Tests

```bash
node test_routing.js
python -m unittest discover -s tests
```

## Notes on Legacy Files

`dxf_to_model.py`, `build_viewer.py`, `viewer_template.html`, `mall_navigator.html`, and `converter.py` are legacy standalone utilities kept for reference; the active application runs through `main.py`, `config.py`, `model_builder.py`, `importers/`, and `static/`. `mall_navigator.html` and the related sample files contain **demo mall data only** and are not part of the product workflow.

- Sri Lanka CRS examples: SLD99 is `EPSG:5235`; UTM 44N is `EPSG:32644`.
- `routing.js` and `static/routing.js` are kept identical so both Node tests and the web viewer use the same engine.
