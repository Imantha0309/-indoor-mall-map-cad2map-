"""SVG plan importer (indoor-friendly)."""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .cad import ConversionError
from .common import apply_transform, build_collection, normalize_layer

SUPPORTED = {".svg"}


def convert(path: Path, epsg: int | None = None, unit_scale: float = 1.0,
            offset_x: float = 0.0, offset_y: float = 0.0,
            coordinate_mode: str = "epsg", rotation_deg: float = 0.0) -> dict:
    # SVG is planar; indoor mode is natural. EPSG mode is allowed but user must supply epsg;
    # we still just treat coordinates as planar numbers and let build_collection validate.
    mode = (coordinate_mode or "epsg").lower()
    if mode not in ("epsg", "indoor"):
        raise ConversionError("coordinate_mode must be 'epsg' or 'indoor'")
    if mode == "epsg" and epsg is None:
        raise ConversionError("EPSG code is required for real-world (EPSG) mode. Use Indoor mode for SVG plans.")

    try:
        tree = ET.parse(str(path))
    except Exception as e:
        raise ConversionError(f"Could not read SVG: {e}") from e
    root = tree.getroot()

    features = []
    skipped = {}

    # compute rotation center in source coords
    rot_cx = rot_cy = 0.0
    if rotation_deg:
        # rough center from viewBox/width/height
        vb = root.get('viewBox')
        if vb:
            parts = [float(x) for x in re.split(r'[\s,]+', vb.strip()) if x]
            if len(parts) == 4:
                cx = parts[0] + parts[2] / 2.0
                cy = parts[1] + parts[3] / 2.0
                rot_cx = cx * unit_scale + offset_x
                rot_cy = cy * unit_scale + offset_y

    def tx(x, y):
        return apply_transform(float(x), float(y), unit_scale, offset_x, offset_y, rotation_deg, rot_cx, rot_cy)

    # walk elements with group context
    def walk(el, group_layer=None):
        tag = _local(el.tag)
        layer = group_layer
        # group name/id
        if tag in ('g', 'svg'):
            gname = el.get('id') or el.get('{http://www.inkscape.org/namespaces/inkscape}label') or el.get('data-name') or el.get('name')
            if gname:
                layer = gname
        el_layer = el.get('id') or layer or Path(path).stem or 'svg'
        this_layer = layer or el.get('id') or Path(path).stem or 'svg'

        try:
            if tag == 'rect':
                x = float(el.get('x', '0')); y = float(el.get('y', '0'))
                w = float(el.get('width', '0')); h = float(el.get('height', '0'))
                if w > 0 and h > 0:
                    pts = [tx(x,y), tx(x+w,y), tx(x+w,y+h), tx(x,y+h), tx(x,y)]
                    features.append(_poly(pts, this_layer, 'RECT', el))
            elif tag == 'line':
                x1,y1,x2,y2 = float(el.get('x1','0')), float(el.get('y1','0')), float(el.get('x2','0')), float(el.get('y2','0'))
                features.append(_line([tx(x1,y1), tx(x2,y2)], this_layer, 'LINE', el))
            elif tag == 'polyline':
                pts = _parse_points(el.get('points',''))
                if len(pts) >= 2:
                    features.append(_line([tx(x,y) for x,y in pts], this_layer, 'POLYLINE', el))
            elif tag == 'polygon':
                pts = _parse_points(el.get('points',''))
                if len(pts) >= 3:
                    coords = [tx(x,y) for x,y in pts]
                    if coords[0] != coords[-1]:
                        coords.append(coords[0])
                    features.append(_poly(coords, this_layer, 'POLYGON', el))
            elif tag == 'circle':
                cx = float(el.get('cx','0')); cy = float(el.get('cy','0')); r = float(el.get('r','0'))
                if r > 0:
                    pts = [tx(cx + r*math.cos(a), cy + r*math.sin(a)) for a in [i*math.pi/32 for i in range(65)]]
                    features.append(_poly(pts, this_layer, 'CIRCLE', el))
            elif tag == 'ellipse':
                cx = float(el.get('cx','0')); cy = float(el.get('cy','0'))
                rx = float(el.get('rx','0')); ry = float(el.get('ry','0'))
                if rx > 0 and ry > 0:
                    pts = [tx(cx + rx*math.cos(a), cy + ry*math.sin(a)) for a in [i*math.pi/32 for i in range(65)]]
                    features.append(_poly(pts, this_layer, 'ELLIPSE', el))
            elif tag == 'path':
                d = el.get('d') or ''
                for geom in _path_to_geoms(d, tx):
                    if geom['type'] == 'Polygon':
                        features.append({"type":"Feature","properties":{"layer":normalize_layer(this_layer, Path(path).stem), "type":"PATH", "color":"#3388ff", "closed":True},"geometry":geom})
                    else:
                        features.append({"type":"Feature","properties":{"layer":normalize_layer(this_layer, Path(path).stem), "type":"PATH", "color":"#3388ff"},"geometry":geom})
            elif tag == 'text':
                txt = ''.join(el.itertext()).strip()
                if txt:
                    x = float(el.get('x','0')); y = float(el.get('y','0'))
                    px, py = tx(x,y)
                    features.append({"type":"Feature","properties":{"layer":normalize_layer(this_layer, Path(path).stem),"type":"TEXT","color":"#666666","text":txt},"geometry":{"type":"Point","coordinates":[px,py]}})
            elif tag not in ('g','svg','defs','style','clipPath','mask','symbol','metadata','title','desc','namedview'):
                # ignore
                pass
        except Exception:
            skipped[tag] = skipped.get(tag, 0) + 1

        for child in list(el):
            walk(child, this_layer if tag in ('g','svg') else group_layer)

    walk(root, None)

    try:
        return build_collection(features, epsg=epsg, coordinate_mode=mode, rotation_deg=rotation_deg, source_epsg=epsg, skipped=skipped)
    except ValueError as e:
        raise ConversionError(str(e)) from e


def _local(tag: str) -> str:
    return tag.split('}', 1)[-1] if '}' in tag else tag


def _parse_points(s: str):
    nums = [float(x) for x in re.findall(r'[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?', s or '')]
    return [(nums[i], nums[i+1]) for i in range(0, len(nums)-1, 2)]


def _poly(coords, layer, typ, el):
    return {"type":"Feature","properties":{"layer":normalize_layer(layer, 'svg'),"type":typ,"color": _color(el, '#3388ff'),"closed":True},"geometry":{"type":"Polygon","coordinates":[coords]}}


def _line(coords, layer, typ, el):
    return {"type":"Feature","properties":{"layer":normalize_layer(layer, 'svg'),"type":typ,"color": _color(el, '#3388ff')},"geometry":{"type":"LineString","coordinates":coords}}


_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_FUNC_COLOR_RE = re.compile(r"^(?:rgb|rgba|hsl|hsla)\(\s*[\d.\s,%/-]+\s*\)$", re.IGNORECASE)
_NAMED_COLOR_RE = re.compile(r"^[a-zA-Z]{3,24}$")
_DISALLOWED_COLORS = {"none", "transparent", "inherit", "initial", "unset", "currentcolor"}


def _sanitize_color(value: str | None) -> str | None:
    if not value:
        return None
    val = str(value).strip()
    if not val or val.lower() in _DISALLOWED_COLORS:
        return None
    if _HEX_COLOR_RE.fullmatch(val) or _FUNC_COLOR_RE.fullmatch(val) or _NAMED_COLOR_RE.fullmatch(val):
        return val
    return None


def _color(el, default):
    for attr in ('stroke', 'fill'):
        c = _sanitize_color(el.get(attr))
        if c:
            return c
    # try style
    style = el.get('style', '')
    for prop in ('stroke', 'fill'):
        m = re.search(rf'\b{prop}\s*:\s*([^;]+)', style, re.IGNORECASE)
        if m:
            c = _sanitize_color(m.group(1))
            if c:
                return c
    return default


def _path_to_geoms(d: str, tx):
    # Minimal SVG path parser (M,L,H,V,Z,C,S,Q,T,A). Curves linearized.
    tokens = re.findall(r'[AaCcHhLlMmQqSsTtVvZz]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?', d or '')
    i = 0
    cmd = None
    cx = cy = 0.0
    sx = sy = 0.0
    prev_ctrl = None
    geoms = []
    current = []
    def flush(close=False):
        nonlocal current
        if len(current) >= 2:
            if close:
                if current[0] != current[-1]:
                    current = current + [current[0]]
                if len(current) >= 4:
                    geoms.append({"type":"Polygon","coordinates":[current]})
                else:
                    geoms.append({"type":"LineString","coordinates":current})
            else:
                geoms.append({"type":"LineString","coordinates":current})
        current = []
    def num():
        nonlocal i
        if i >= len(tokens):
            return None
        t = tokens[i]
        if re.match(r'^[A-Za-z]$', t):
            return None
        i += 1
        return float(t)
    while i < len(tokens):
        t = tokens[i]
        if re.match(r'^[A-Za-z]$', t):
            cmd = t; i += 1
        elif cmd is None:
            i += 1; continue
        if cmd in ('M','m'):
            x = num(); y = num()
            if x is None or y is None: break
            if cmd == 'm':
                cx, cy = cx + x, cy + y
            else:
                cx, cy = x, y
            flush(False)
            current.append(list(tx(cx, cy)))
            sx, sy = cx, cy
            cmd = 'l' if cmd == 'm' else 'L'
            prev_ctrl = None
        elif cmd in ('L','l'):
            x = num(); y = num()
            if x is None or y is None: break
            if cmd == 'l': cx, cy = cx + x, cy + y
            else: cx, cy = x, y
            current.append(list(tx(cx, cy))); prev_ctrl=None
        elif cmd in ('H','h'):
            x = num()
            if x is None: break
            cx = cx + x if cmd == 'h' else x
            current.append(list(tx(cx, cy))); prev_ctrl=None
        elif cmd in ('V','v'):
            y = num()
            if y is None: break
            cy = cy + y if cmd == 'v' else y
            current.append(list(tx(cx, cy))); prev_ctrl=None
        elif cmd in ('C','c'):
            vals = [num() for _ in range(6)]
            if any(v is None for v in vals): break
            x1,y1,x2,y2,x,y = vals
            if cmd == 'c':
                x1,y1,x2,y2,x,y = cx+x1,cy+y1,cx+x2,cy+y2,cx+x,cy+y
            pts = _cubic((cx,cy),(x1,y1),(x2,y2),(x,y))
            for p in pts[1:]: current.append(list(tx(*p)))
            prev_ctrl = (x2,y2); cx,cy = x,y
        elif cmd in ('S','s'):
            vals = [num() for _ in range(4)]
            if any(v is None for v in vals): break
            x2,y2,x,y = vals
            if cmd == 's':
                x2,y2,x,y = cx+x2,cy+y2,cx+x,cy+y
            if prev_ctrl is None:
                x1,y1 = cx,cy
            else:
                x1,y1 = 2*cx-prev_ctrl[0], 2*cy-prev_ctrl[1]
            pts = _cubic((cx,cy),(x1,y1),(x2,y2),(x,y))
            for p in pts[1:]: current.append(list(tx(*p)))
            prev_ctrl = (x2,y2); cx,cy = x,y
        elif cmd in ('Q','q'):
            vals = [num() for _ in range(4)]
            if any(v is None for v in vals): break
            x1,y1,x,y = vals
            if cmd == 'q':
                x1,y1,x,y = cx+x1,cy+y1,cx+x,cy+y
            pts = _quad((cx,cy),(x1,y1),(x,y))
            for p in pts[1:]: current.append(list(tx(*p)))
            prev_ctrl = (x1,y1); cx,cy = x,y
        elif cmd in ('T','t'):
            vals = [num() for _ in range(2)]
            if any(v is None for v in vals): break
            x,y = vals
            if cmd == 't': x,y = cx+x, cy+y
            if prev_ctrl is None: x1,y1 = cx,cy
            else: x1,y1 = 2*cx-prev_ctrl[0], 2*cy-prev_ctrl[1]
            pts = _quad((cx,cy),(x1,y1),(x,y))
            for p in pts[1:]: current.append(list(tx(*p)))
            prev_ctrl = (x1,y1); cx,cy = x,y
        elif cmd in ('A','a'):
            vals = [num() for _ in range(7)]
            if any(v is None for v in vals): break
            rx,ry,rot,laf,sf,x,y = vals
            if cmd == 'a': x,y = cx+x, cy+y
            pts = _arc_to_points((cx,cy), rx,ry,rot,laf,sf,(x,y))
            for p in pts[1:]: current.append(list(tx(*p)))
            cx,cy = x,y; prev_ctrl=None
        elif cmd in ('Z','z'):
            current.append(list(tx(sx,sy)))
            flush(True)
            cx,cy = sx,sy
            prev_ctrl=None
        else:
            # unsupported command
            i += 1
    flush(False)
    return geoms


def _cubic(p0,p1,p2,p3,n=20):
    pts=[]
    for i in range(n+1):
        t=i/n; mt=1-t
        x=mt*mt*mt*p0[0]+3*mt*mt*t*p1[0]+3*mt*t*t*p2[0]+t*t*t*p3[0]
        y=mt*mt*mt*p0[1]+3*mt*mt*t*p1[1]+3*mt*t*t*p2[1]+t*t*t*p3[1]
        pts.append((x,y))
    return pts


def _quad(p0,p1,p2,n=16):
    pts=[]
    for i in range(n+1):
        t=i/n; mt=1-t
        x=mt*mt*p0[0]+2*mt*t*p1[0]+t*t*p2[0]
        y=mt*mt*p0[1]+2*mt*t*p1[1]+t*t*p2[1]
        pts.append((x,y))
    return pts


def _arc_to_points(p0, rx, ry, rot_deg, laf, sf, p1, n=24):
    # Approximate arc by line segments; fallback to line.
    try:
        if rx == 0 or ry == 0:
            return [p0, p1]
        rx, ry = abs(rx), abs(ry)
        phi = math.radians(rot_deg)
        cos_phi, sin_phi = math.cos(phi), math.sin(phi)
        dx = (p0[0]-p1[0])/2.0
        dy = (p0[1]-p1[1])/2.0
        x1p = cos_phi*dx + sin_phi*dy
        y1p = -sin_phi*dx + cos_phi*dy
        lam = (x1p*x1p)/(rx*rx) + (y1p*y1p)/(ry*ry)
        if lam > 1:
            rx *= math.sqrt(lam); ry *= math.sqrt(lam)
        num = max(0.0, rx*rx*ry*ry - rx*rx*y1p*y1p - ry*ry*x1p*x1p)
        den = rx*rx*y1p*y1p + ry*ry*x1p*x1p
        cc = math.sqrt(num/den) if den else 0.0
        if int(laf) == int(sf): cc = -cc
        cxp = cc * (rx*y1p/ry)
        cyp = cc * (-ry*x1p/rx)
        cx = cos_phi*cxp - sin_phi*cyp + (p0[0]+p1[0])/2.0
        cy = sin_phi*cxp + cos_phi*cyp + (p0[1]+p1[1])/2.0
        def ang(ux,uy,vx,vy):
            a = math.atan2(ux*vy-uy*vx, ux*vx+uy*vy)
            return a
        ux = (x1p-cxp)/rx; uy = (y1p-cyp)/ry
        vx = (-x1p-cxp)/rx; vy = (-y1p-cyp)/ry
        theta1 = math.atan2(uy, ux)
        dtheta = ang(ux,uy,vx,vy)
        if not int(sf) and dtheta > 0: dtheta -= 2*math.pi
        if int(sf) and dtheta < 0: dtheta += 2*math.pi
        pts=[]
        for i in range(n+1):
            t = theta1 + dtheta*i/n
            x = cx + rx*math.cos(t)*cos_phi - ry*math.sin(t)*sin_phi
            y = cy + rx*math.cos(t)*sin_phi + ry*math.sin(t)*cos_phi
            pts.append((x,y))
        return pts
    except Exception:
        return [p0,p1]
