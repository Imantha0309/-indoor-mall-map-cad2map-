"""Generate a small sample DXF in UTM zone 44N (EPSG:32644), near Colombo."""
import ezdxf

doc = ezdxf.new("R2018")
doc.layers.add("BUILDINGS", color=1)
doc.layers.add("ROADS", color=3)
doc.layers.add("TREES", color=5)
doc.layers.add("LABELS", color=7)
msp = doc.modelspace()

x0, y0 = 375000, 772000
msp.add_lwpolyline([(x0, y0), (x0+60, y0), (x0+60, y0+40), (x0, y0+40)], close=True, dxfattribs={"layer": "BUILDINGS"})
msp.add_lwpolyline([(x0+80, y0), (x0+120, y0), (x0+120, y0+30), (x0+80, y0+30)], close=True, dxfattribs={"layer": "BUILDINGS"})
msp.add_line((x0-50, y0-20), (x0+200, y0-20), dxfattribs={"layer": "ROADS"})
msp.add_lwpolyline([(x0-50, y0+80), (x0+50, y0+90, 0, 0, 0.5), (x0+200, y0+80)], dxfattribs={"layer": "ROADS"})
for i in range(5):
    msp.add_circle((x0 + 20 + i*25, y0 + 60), 4, dxfattribs={"layer": "TREES"})
msp.add_arc((x0+150, y0+40), 20, 0, 180, dxfattribs={"layer": "ROADS"})
msp.add_text("Block A", height=3, dxfattribs={"layer": "LABELS", "insert": (x0+10, y0+15)})

blk = doc.blocks.new("TREE")
blk.add_circle((0, 0), 3)
blk.add_line((-3, 0), (3, 0))
msp.add_blockref("TREE", (x0+140, y0+70), dxfattribs={"layer": "TREES", "xscale": 1.5, "yscale": 1.5, "rotation": 30})

doc.saveas("sample.dxf")
print("wrote sample.dxf")
