Mall Navigator (reference viewer + routing engine)

mall_navigator.html   open it by double-click; fully self-contained (routing + sample data inside)
routing.js            multi-floor routing engine (tests: node test_routing.js)
viewer_template.html  viewer source with placeholders
build_viewer.py       python build_viewer.py  -> writes mall_navigator.html
dxf_to_model.py       python dxf_to_model.py OGF_all_floors.dxf model.json
model.json            geometry extracted from OGF_all_floors.dxf (placeholder data)

To use your own mall: make a multi-floor DXF (layers L1_STORES, L1_FACILITIES ...,
blocks STAIR_A / LIFT_B / ESC_A / WC / ENTRANCE_MAIN), run dxf_to_model.py, then build_viewer.py.
