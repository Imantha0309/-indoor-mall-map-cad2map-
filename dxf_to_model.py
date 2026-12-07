"""OGF_all_floors.dxf -> routing model JSON (floors with stores, voids, connectors, entrance, outline)."""
import ezdxf, json, sys
doc = ezdxf.readfile(sys.argv[1]); msp = doc.modelspace()
SIZE = {"LIFT": 2.5}
def poly(e): return [[p[0], p[1]] for p in e.get_points()]
def inside(pt, pg):
    x, y = pt; c = False
    for i in range(len(pg)):
        xi, yi = pg[i]; xj, yj = pg[i-1]
        if (yi > y) != (yj > y) and x < (xj-xi)*(y-yi)/(yj-yi)+xi: c = not c
    return c
floors = []
for f in range(1, 6):
    ents = [e for e in msp if e.dxf.layer.startswith(f"L{f}_")]
    role = lambda e: e.dxf.layer.split("_", 1)[1]
    walls = [poly(e) for e in ents if role(e) == "WALLS"]
    outline = min(walls, key=lambda p: (max(x for x, _ in p)-min(x for x, _ in p)))  # inner wall rectangle
    stores = []
    texts = [e for e in ents if role(e) == "TEXT_STORES"]
    for i, e in enumerate([e for e in ents if role(e) == "STORES"]):
        pg = poly(e); name = f"Store {i+1}"
        for t in texts:
            if inside((t.dxf.insert.x, t.dxf.insert.y), pg): name = t.dxf.text
        code = ""
        for t in [e2 for e2 in ents if role(e2) == "TEXT_UNITS"]:
            if inside((t.dxf.insert.x, t.dxf.insert.y), pg): code = t.dxf.text
        stores.append({"id": f"L{f}-S{i}", "name": name, "code": code, "polygon": pg})
    voids = [poly(e) for e in ents if role(e) == "ATRIUM"]
    conns, entrance, wc = [], None, []
    for e in ents:
        if e.dxftype() == "INSERT" and role(e) == "FACILITIES":
            n = e.dxf.name; s = 4 if n.startswith("ENTRANCE") else (2.5 if n.startswith("LIFT") else 3)
            x, y = e.dxf.insert.x + s/2, e.dxf.insert.y + s/2
            if n.startswith("ENTRANCE"): entrance = {"x": x, "y": y}
            elif n.startswith("WC"): wc.append({"x": x, "y": y})
            elif n.startswith(("STAIR", "LIFT", "ESC")):
                t = "stairs" if n.startswith("STAIR") else ("lift" if n.startswith("LIFT") else "escalator")
                conns.append({"id": n, "type": t, "x": x, "y": y})
    floors.append({"id": f, "label": f"Level {f}", "outline": outline, "stores": stores, "voids": voids,
                   "connectors": conns, "entrance": entrance, "wc": wc,
                   "subtitle": {1:"Fashion & Lifestyle",2:"Jewellery & Accessories",3:"Electronics",4:"Home & Kids",5:"Food & Entertainment"}[f]})
json.dump({"floors": floors}, open(sys.argv[2], "w"))
print([(fl["label"], len(fl["stores"]), len(fl["connectors"]), bool(fl["entrance"])) for fl in floors])
