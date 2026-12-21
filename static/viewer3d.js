/**
 * CAD2MAP 3D viewer module.
 *
 * Builds a miniature architectural model from the canonical v2 navigation model
 * (floors with spaces, walls, furniture, facilities, doors, obstacles) and
 * overlays routes computed by the same routing engine as the 2D map.
 *
 * Pure geometry builders are exported for headless tests; createViewer3D()
 * wires them to Three.js, camera controls and DOM events.
 */
import * as THREE from './vendor/three.module.js';

// Professional pastel palette by space category. Administrators can override
// each entry per project (persisted as categoryColors in the project manifest).
export const CATEGORY_COLORS = {
  bedroom: '#cdb8e8',   // lavender
  living: '#b8d4ea',    // light blue
  bathroom: '#a8dcd9',  // aqua
  kitchen: '#f2e3a8',   // warm yellow
  dining: '#e8d4b8',
  office: '#e8d9b8',    // warm beige
  corridor: '#dcdcdc',  // light grey
  facility: '#b8dcb8',  // soft green
  clinical: '#c8dce8',
  ward: '#d8c8e8',
  retail: '#e8c8b8',
  storage: '#d8d2c8',
  laundry: '#c8e0e8',
  garage: '#cfcfcf',
  balcony: '#d8e8d0',
  meeting: '#c8d4e8',
  reception: '#e8dcc8',
  restricted: '#e0b4b4', // muted red
  unassigned: '#e8e4da',
};

const CATEGORY_RULES = [
  ['bathroom', ['BATH', 'WC', 'TOILET', 'RESTROOM', 'WASH', 'SHOWER', 'SINK']],
  ['bedroom', ['BED', 'BEDROOM', 'DORM']],
  ['kitchen', ['KITCHEN', 'COOK']],
  ['dining', ['DINING', 'COMEDOR']],
  ['corridor', ['CORRIDOR', 'PASSAGE', 'HALLWAY', 'WALKWAY']],
  ['living', ['LIVING', 'LOUNGE', 'LOBBY', 'WAITING', 'HALL', 'SALON', 'SALA']],
  ['office', ['OFFICE', 'ADMIN', 'CONSULT', 'EXAM', 'STAFF']],
  ['meeting', ['MEETING', 'CONFERENCE']],
  ['reception', ['RECEPTION', 'RECEPCION']],
  ['storage', ['STORAGE', 'STORE ROOM', 'DEPOSIT', 'ALMACEN']],
  ['laundry', ['LAUNDRY', 'LAVANDERIA']],
  ['garage', ['GARAGE', 'PARKING', 'GARAJE']],
  ['balcony', ['BALCONY', 'TERRACE', 'TERRAZA', 'BALCON']],
  ['restricted', ['RESTRICTED', 'PRIVATE', 'AUTHORIZED']],
  ['facility', ['STAIR', 'LIFT', 'ELEVATOR', 'ESCALATOR', 'ENTRANCE', 'INFO', 'SERVICE']],
  ['clinical', ['CLINIC', 'LAB', 'THEATRE', 'SURG', 'XRAY', 'RADIO', 'PHARM', 'EMERG']],
  ['ward', ['WARD', 'PATIENT']],
  ['retail', ['SHOP', 'STORE', 'RETAIL', 'TENANT', 'UNIT']],
];

export function inferSpaceCategory(space) {
  const text = `${(space && space.category) || ''} ${(space && space.name) || ''}`.toUpperCase();
  if (!text.trim()) return 'unassigned';
  for (const [cat, words] of CATEGORY_RULES) if (words.some(w => text.includes(w))) return cat;
  const direct = Object.keys(CATEGORY_COLORS).find(k => text.includes(k.toUpperCase()));
  return direct || 'unassigned';
}

export function colorForSpace(space, palette) {
  const explicit = space && space.color ? String(space.color) : '';
  // The legacy mall default is treated as "no override".
  if (/^#[0-9a-f]{6}$/i.test(explicit) && explicit.toLowerCase() !== '#e6defa') return explicit;
  const cat = inferSpaceCategory(space);
  return (palette && palette[cat]) || CATEGORY_COLORS[cat] || CATEGORY_COLORS.unassigned;
}

// ------------------------------------------------------------------ helpers
export function planToWorld(x, y) {
  // Plan Y (up in drawings) becomes world -Z so a top view reads like the plan.
  return [Number(x) || 0, -(Number(y) || 0)];
}

/** Append an extruded wall box between two plan points into raw geometry arrays. */
function boxInto(positions, indices, ax, ay, bx, by, w, h, elev = 0, baseY = 0) {
  const base = positions.length / 3;
  const dx = bx - ax, dy = by - ay, len = Math.hypot(dx, dy);
  if (len < 1e-9) return;
  const nx = -dy / len * w / 2, ny = dx / len * w / 2;
  const corners2d = [[ax + nx, ay + ny], [bx + nx, by + ny], [bx - nx, by - ny], [ax - nx, ay - ny]];
  for (const [x, y] of corners2d) {
    const [wx, wz] = planToWorld(x, y);
    positions.push(wx, baseY + elev, wz, wx, baseY + elev + h, wz);
  }
  for (const [a, b, c, d] of [[0, 2, 3, 1], [2, 4, 5, 3], [4, 6, 7, 5], [6, 0, 1, 7], [1, 3, 5, 7]]) {
    indices.push(base + a, base + b, base + c, base + a, base + c, base + d);
  }
}

/** Parameter interval of a segment that lies inside a circle, or null. */
function circleInterval(ax, ay, bx, by, cx, cy, r) {
  const dx = bx - ax, dy = by - ay, len2 = dx * dx + dy * dy;
  if (len2 <= 1e-12) return null;
  const fx = ax - cx, fy = ay - cy;
  const b = 2 * (fx * dx + fy * dy);
  const c = fx * fx + fy * fy - r * r;
  const disc = b * b - 4 * len2 * c;
  if (disc <= 0) return null;
  const sq = Math.sqrt(disc);
  const t0 = Math.max(0, (-b - sq) / (2 * len2));
  const t1 = Math.min(1, (-b + sq) / (2 * len2));
  return t1 > t0 ? [t0, t1] : null;
}

function midpointOf(polyline) {
  if (!Array.isArray(polyline) || !polyline.length) return null;
  const a = polyline[0], b = polyline[polyline.length - 1];
  if (!a || !b) return null;
  const x = (+a[0] + +b[0]) / 2, y = (+a[1] + +b[1]) / 2;
  return Number.isFinite(x) && Number.isFinite(y) ? [x, y] : null;
}

function bboxOfPoints(points) {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const p of points || []) {
    if (!Array.isArray(p) || p.length < 2) continue;
    const x = +p[0], y = +p[1];
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    minX = Math.min(minX, x); minY = Math.min(minY, y);
    maxX = Math.max(maxX, x); maxY = Math.max(maxY, y);
  }
  if (!Number.isFinite(minX)) return null;
  return { minX, minY, maxX, maxY, w: maxX - minX, h: maxY - minY };
}

export function buildingBounds(model) {
  const pts = [];
  for (const f of (model && model.floors) || []) {
    (f.outline || []).forEach(p => pts.push(p));
    (f.walls || []).forEach(w => (w || []).forEach(p => pts.push(p)));
    (f.furniture || []).forEach(w => (w || []).forEach(p => pts.push(p)));
    (f.spaces || f.stores || []).forEach(s => (s.polygon || []).forEach(p => pts.push(p)));
    (f.connectors || []).forEach(c => pts.push([c.x, c.y]));
    (f.facilities || []).forEach(c => pts.push([c.x, c.y]));
    (f.entrances || []).forEach(e => pts.push([e.x, e.y]));
    (f.doors || []).forEach(d => pts.push(d));
  }
  return bboxOfPoints(pts);
}

export function floorElevations(model, opts = {}) {
  const floors = (model && model.floors) || [];
  const gap = Number(opts.floorGap) || 10;
  const explodedExtra = opts.exploded ? gap * 0.8 : 0;
  return floors.map((f, i) => i * (gap + explodedExtra));
}

function spacesOfFloor(floor) {
  return (floor.spaces && floor.spaces.length) ? floor.spaces : (floor.stores || []);
}

function ringOfSpace(s) {
  const poly = s && (s.polygon || (s.geometry && s.geometry.type === 'Polygon' ? (s.geometry.coordinates || [])[0] : null));
  return Array.isArray(poly) ? poly : [];
}

// -------------------------------------------------- 2D segment subtraction
// Removes the parts of segment A-B that fall inside a circle (door opening).
function subtractCircle(ax, ay, bx, by, cx, cy, r) {
  const dx = bx - ax, dy = by - ay;
  const len2 = dx * dx + dy * dy;
  if (len2 <= 1e-12) return [];
  const fx = ax - cx, fy = ay - cy;
  const a = len2;
  const b = 2 * (fx * dx + fy * dy);
  const c = fx * fx + fy * fy - r * r;
  const disc = b * b - 4 * a * c;
  if (disc <= 0) return [[0, 1]];
  const sq = Math.sqrt(disc);
  const t0 = Math.max(0, (-b - sq) / (2 * a));
  const t1 = Math.min(1, (-b + sq) / (2 * a));
  if (t1 <= t0) return [[0, 1]];
  const out = [];
  if (t0 > 0) out.push([0, t0]);
  if (t1 < 1) out.push([t1, 1]);
  return out;
}

/** Derive architectural dimensions from explicit configuration or sensible inference. */
function dimensionsOf(opts, height, span) {
  return {
    wallThickness: +opts.wallThickness || Math.max(span * 0.0012, height * 0.05),
    doorWidth: +opts.doorWidth || Math.max(span * 0.012, height * 0.8),
    doorHeight: +opts.doorHeight || height * 0.8,
    windowWidth: +opts.windowWidth || Math.max(span * 0.012, height * 0.8),
    windowHeight: +opts.windowHeight || height * 0.5,
    sillHeight: opts.sillHeight != null && opts.sillHeight !== '' ? +opts.sillHeight : height * 0.32,
  };
}

// --------------------------------------------------------------- wall data
/**
 * Build merged wall box geometry for one floor.
 * Returns { positions, indices, estimated, segmentCount }.
 */
export function buildWallGeometryData(floor, opts = {}) {
  const height = +opts.wallHeight || 1;
  const span = +opts.span || 1;
  const dims = dimensionsOf(opts, height, span);
  const thickness = dims.wallThickness;
  const doorRadius = dims.doorWidth / 2;
  const doors = (floor.doors || []).filter(d => Array.isArray(d) && d.length >= 2);
  const windows = (floor.windows || []).map(midpointOf).filter(Boolean);
  const windowRadius = dims.windowWidth / 2;
  const sillH = Math.min(height * 0.9, dims.sillHeight);
  const winTop = Math.min(height, sillH + dims.windowHeight);
  const walls = (floor.walls || []).filter(w => Array.isArray(w) && w.length >= 2);
  const positions = [];
  const indices = [];
  let vertexBase = 0;
  let segmentCount = 0;

  const addBox = (ax, ay, bx, by, h, t, elev) => {
    const dx = bx - ax, dy = by - ay;
    const len = Math.hypot(dx, dy);
    if (len < 1e-9) return;
    const nx = -dy / len * t / 2, ny = dx / len * t / 2;
    const corners2d = [
      [ax + nx, ay + ny], [bx + nx, by + ny], [bx - nx, by - ny], [ax - nx, ay - ny],
    ];
    const corners = [];
    for (const [x, y] of corners2d) {
      const [wx, wz] = planToWorld(x, y);
      corners.push([wx, elev, wz], [wx, elev + h, wz]);
    }
    // corners: 0 bottom A+, 1 top A+, 2 bottom B+, 3 top B+, 4 bottom B-, 5 top B-, 6 bottom A-, 7 top A-
    for (const c of corners) positions.push(c[0], c[1], c[2]);
    const quads = [
      [0, 2, 3, 1], // long side +
      [2, 4, 5, 3], // end cap B
      [4, 6, 7, 5], // long side -
      [6, 0, 1, 7], // end cap A
      [1, 3, 5, 7], // top
    ];
    for (const [a, b, c, d] of quads) {
      indices.push(vertexBase + a, vertexBase + b, vertexBase + c,
                   vertexBase + a, vertexBase + c, vertexBase + d);
    }
    vertexBase += 8;
    segmentCount++;
  };

  for (const w of walls) {
    for (let i = 1; i < w.length; i++) {
      let ax = +w[i - 1][0], ay = +w[i - 1][1], bx = +w[i][0], by = +w[i][1];
      if (![ax, ay, bx, by].every(Number.isFinite)) continue;
      let pieces = [[0, 1]];
      for (const d of doors) {
        const next = [];
        for (const [t0, t1] of pieces) {
          const sx = ax + (bx - ax) * t0, sy = ay + (by - ay) * t0;
          const ex = ax + (bx - ax) * t1, ey = ay + (by - ay) * t1;
          for (const [u0, u1] of subtractCircle(sx, sy, ex, ey, +d[0], +d[1], doorRadius)) {
            next.push([t0 + (t1 - t0) * u0, t0 + (t1 - t0) * u1]);
          }
        }
        pieces = next;
        if (!pieces.length) break;
      }
      for (const [t0, t1] of pieces) {
        if (t1 - t0 < 0.01) continue;
        const seg = (u0, u1) => [ax + (bx - ax) * u0, ay + (by - ay) * u0, ax + (bx - ax) * u1, ay + (by - ay) * u1];
        // Split the piece into solid and window portions.
        const wins = [];
        for (const wp of windows) {
          const ci = circleInterval(ax, ay, bx, by, wp[0], wp[1], windowRadius);
          if (!ci) continue;
          const a0 = Math.max(ci[0], t0), a1 = Math.min(ci[1], t1);
          if (a1 > a0) wins.push([a0, a1]);
        }
        wins.sort((m, n) => m[0] - n[0]);
        let cursor = t0;
        for (const [w0, w1] of wins) {
          if (w0 > cursor) {
            const [sx, sy, ex, ey] = seg(cursor, w0);
            addBox(sx, sy, ex, ey, height, thickness, 0);
          }
          const a0 = Math.max(w0, cursor);
          const [sx, sy, ex, ey] = seg(a0, w1);
          addBox(sx, sy, ex, ey, sillH, thickness, 0);                // wall below the window
          addBox(sx, sy, ex, ey, height - winTop, thickness, winTop); // lintel above the window
          cursor = Math.max(cursor, w1);
        }
        if (cursor < t1) {
          const [sx, sy, ex, ey] = seg(cursor, t1);
          addBox(sx, sy, ex, ey, height, thickness, 0);
        }
      }
    }
  }
  return { positions, indices, estimated: false, segmentCount };
}

/** Room-boundary walls used only when a drawing has no wall geometry (marked estimated). */
export function buildEstimatedWallGeometryData(floor, opts = {}) {
  const height = (+opts.wallHeight || 1) * 0.85;
  const span = +opts.span || 1;
  const thickness = Math.max(span * 0.0008, height * 0.03);
  const positions = [], indices = [];
  let vertexBase = 0, segmentCount = 0;
  const addBox = (ax, ay, bx, by) => {
    const dx = bx - ax, dy = by - ay, len = Math.hypot(dx, dy);
    if (len < 1e-9) return;
    const nx = -dy / len * thickness / 2, ny = dx / len * thickness / 2;
    const corners2d = [[ax + nx, ay + ny], [bx + nx, by + ny], [bx - nx, by - ny], [ax - nx, ay - ny]];
    const corners = [];
    for (const [x, y] of corners2d) { const [wx, wz] = planToWorld(x, y); corners.push([wx, 0, wz], [wx, height, wz]); }
    for (const c of corners) positions.push(c[0], c[1], c[2]);
    for (const [a, b, c, d] of [[0, 2, 3, 1], [2, 4, 5, 3], [4, 6, 7, 5], [6, 0, 1, 7], [1, 3, 5, 7]]) {
      indices.push(vertexBase + a, vertexBase + b, vertexBase + c, vertexBase + a, vertexBase + c, vertexBase + d);
    }
    vertexBase += 8; segmentCount++;
  };
  for (const s of spacesOfFloor(floor)) {
    const ring = ringOfSpace(s);
    for (let i = 1; i < ring.length; i++) {
      const a = ring[i - 1], b = ring[i];
      if (!a || !b) continue;
      addBox(+a[0], +a[1], +b[0], +b[1]);
    }
  }
  return { positions, indices, estimated: true, segmentCount };
}

/** Door frames, thresholds and panels (single/double/sliding).

  Returns { positions, indices, doors } where doors describes each leaf for
  animation: {type, hinge, closedDir, openDir, length, height, thickness, doorIndex}.
  Set includeLeaves=false to get only frames and thresholds.
*/
export function buildDoorGeometryData(floor, opts = {}) {
  const height = +opts.wallHeight || 1;
  const span = +opts.span || 1;
  const dims = dimensionsOf(opts, height, span);
  const thickness = dims.wallThickness;
  const doorHeight = Math.min(height, dims.doorHeight);
  const doorWidth = dims.doorWidth;
  const open = opts.open !== false;
  const includeLeaves = opts.includeLeaves !== false;
  const doors = (floor.doors || []).filter(d => Array.isArray(d) && d.length >= 2);
  const doorTypes = floor.doorTypes || [];
  const walls = (floor.walls || []).filter(w => Array.isArray(w) && w.length >= 2);
  const positions = [], indices = [];
  const doorSpecs = [];

  doors.forEach((d, di) => {
    const dx = +d[0], dy = +d[1];
    if (!Number.isFinite(dx) || !Number.isFinite(dy)) return;
    // Orientation from the nearest wall segment.
    let dir = [1, 0], best = Infinity;
    for (const wall of walls) for (let i = 1; i < wall.length; i++) {
      const a = wall[i - 1], b = wall[i];
      const vx = +b[0] - +a[0], vy = +b[1] - +a[1], len2 = vx * vx + vy * vy;
      if (len2 < 1e-12) continue;
      const t = Math.max(0, Math.min(1, ((dx - a[0]) * vx + (dy - a[1]) * vy) / len2));
      const px = a[0] + vx * t, py = a[1] + vy * t;
      const dd = (px - dx) ** 2 + (py - dy) ** 2;
      if (dd < best) { best = dd; const len = Math.sqrt(len2); dir = [vx / len, vy / len]; }
    }
    const half = doorWidth / 2;
    const nrm = [-dir[1], dir[0]];
    const doorType = String(doorTypes[di] || 'single').toLowerCase();

    // Frame posts on both sides of the opening.
    for (const sgn of [-1, 1]) {
      const px = dx + dir[0] * half * sgn, py = dy + dir[1] * half * sgn;
      boxInto(positions, indices,
        px - nrm[0] * thickness * 0.6, py - nrm[1] * thickness * 0.6,
        px + nrm[0] * thickness * 0.6, py + nrm[1] * thickness * 0.6,
        thickness * 1.3, doorHeight, 0);
    }
    // Threshold.
    boxInto(positions, indices, dx - dir[0] * half, dy - dir[1] * half,
            dx + dir[0] * half, dy + dir[1] * half, thickness * 1.7, height * 0.015, 0);

    if (doorType === 'sliding') {
      const ox = nrm[0] * thickness * 2.2, oy = nrm[1] * thickness * 2.2;
      const hx = dx - dir[0] * half + ox, hy = dy - dir[1] * half + oy;
      const len = half * 1.15;
      if (includeLeaves) {
        boxInto(positions, indices, hx, hy, hx + dir[0] * len, hy + dir[1] * len, thickness * 0.45, doorHeight * 0.95, 0);
      }
      doorSpecs.push({
        type: 'sliding', hinge: [hx, hy], dir: [dir[0], dir[1]], length: len,
        height: doorHeight * 0.95, thickness: thickness * 0.45, slide: half * 0.9, doorIndex: di,
      });
      return;
    }

    const leaves = doorType === 'double' ? 2 : 1;
    for (let li = 0; li < leaves; li++) {
      const sgn = leaves === 2 ? (li === 0 ? -1 : 1) : 1;
      const hx = dx + dir[0] * half * sgn, hy = dy + dir[1] * half * sgn;
      const leafLen = leaves === 2 ? half : doorWidth * 0.95;
      const closed = [-dir[0] * sgn, -dir[1] * sgn];
      const ang = sgn * Math.PI * 0.32;
      const openDir = [closed[0] * Math.cos(ang) - closed[1] * Math.sin(ang), closed[0] * Math.sin(ang) + closed[1] * Math.cos(ang)];
      const ldir = open ? openDir : closed;
      const ex = hx + ldir[0] * leafLen, ey = hy + ldir[1] * leafLen;
      if (includeLeaves) {
        boxInto(positions, indices, hx, hy, ex, ey, thickness * 0.45, doorHeight * 0.95, 0);
        const n2 = [-ldir[1], ldir[0]];
        const mx = hx + ldir[0] * leafLen * 0.88, my = hy + ldir[1] * leafLen * 0.88;
        boxInto(positions, indices, mx - n2[0] * thickness * 0.25, my - n2[1] * thickness * 0.25,
                mx + n2[0] * thickness * 0.25, my + n2[1] * thickness * 0.25,
                thickness * 0.5, doorHeight * 0.05, doorHeight * 0.45);
      }
      doorSpecs.push({ type: 'swing', hinge: [hx, hy], closedDir: closed, openDir, length: leafLen,
                       height: doorHeight * 0.95, thickness: thickness * 0.45, doorIndex: di });
    }
  });
  return { positions, indices, doors: doorSpecs };
}

// --------------------------------------------------------------- room data
/** Triangulated room floor surfaces with per-room vertex colours and triangle ranges. */
export function buildRoomGeometryData(floor, opts = {}) {
  const palette = opts.palette || null;
  const spaces = spacesOfFloor(floor);
  const positions = [], colors = [], indices = [];
  const rooms = [];
  const color = new THREE.Color();
  let vertexBase = 0;
  spaces.forEach((s, si) => {
    const ring = ringOfSpace(s);
    if (ring.length < 3) return;
    const contour = ring.map(p => new THREE.Vector2(+p[0], +p[1]));
    let faces;
    try { faces = THREE.ShapeUtils.triangulateShape(contour, []); } catch { faces = []; }
    if (!faces.length) return;
    const triStart = indices.length;
    color.set(colorForSpace(s, palette));
    for (const p of ring) {
      const [wx, wz] = planToWorld(p[0], p[1]);
      positions.push(wx, 0, wz);
      colors.push(color.r, color.g, color.b);
    }
    for (const f of faces) indices.push(vertexBase + f[0], vertexBase + f[1], vertexBase + f[2]);
    rooms.push({ spaceIndex: si, start: triStart, count: indices.length - triStart, category: inferSpaceCategory(s) });
    vertexBase += ring.length;
  });
  return { positions, colors, indices, rooms };
}

// ------------------------------------------------------------- furniture
/** Window frames and translucent glass panes at window positions. */
export function buildWindowGeometryData(floor, opts = {}) {
  const height = +opts.wallHeight || 1;
  const span = +opts.span || 1;
  const dims = dimensionsOf(opts, height, span);
  const thickness = dims.wallThickness;
  const sillH = Math.min(height * 0.9, dims.sillHeight);
  const winTop = Math.min(height, sillH + dims.windowHeight);
  const windows = (floor.windows || []).filter(w => Array.isArray(w) && w.length);
  const walls = (floor.walls || []).filter(w => Array.isArray(w) && w.length >= 2);
  const frame = { positions: [], indices: [] };
  const glass = { positions: [], indices: [] };

  for (const win of windows) {
    const mid = midpointOf(win);
    if (!mid) continue;
    const [dx, dy] = mid;
    let dir = [1, 0], best = Infinity;
    for (const wall of walls) for (let i = 1; i < wall.length; i++) {
      const a = wall[i - 1], b = wall[i];
      const vx = +b[0] - +a[0], vy = +b[1] - +a[1], len2 = vx * vx + vy * vy;
      if (len2 < 1e-12) continue;
      const t = Math.max(0, Math.min(1, ((dx - a[0]) * vx + (dy - a[1]) * vy) / len2));
      const px = a[0] + vx * t, py = a[1] + vy * t;
      const dd = (px - dx) ** 2 + (py - dy) ** 2;
      if (dd < best) { best = dd; const len = Math.sqrt(len2); dir = [vx / len, vy / len]; }
    }
    const half = dims.windowWidth / 2;
    const ax = dx - dir[0] * half, ay = dy - dir[1] * half;
    const bx = dx + dir[0] * half, by = dy + dir[1] * half;
    const nrm = [-dir[1], dir[0]];
    const post = (px, py) => boxInto(frame.positions, frame.indices,
      px - nrm[0] * thickness, py - nrm[1] * thickness,
      px + nrm[0] * thickness, py + nrm[1] * thickness,
      thickness * 0.8, winTop, 0);
    post(ax, ay); post(bx, by);
    boxInto(frame.positions, frame.indices, ax, ay, bx, by, thickness * 0.8, thickness * 0.5, sillH);
    boxInto(frame.positions, frame.indices, ax, ay, bx, by, thickness * 0.8, thickness * 0.5, winTop - thickness * 0.5);
    // Sill ledge, slightly wider than the wall.
    boxInto(frame.positions, frame.indices, ax, ay, bx, by, thickness * 2.4, thickness * 0.35, sillH - thickness * 0.35);

    // Two offset panes read as a sliding window.
    for (const [s0, s1, off] of [[-half, 0, thickness * 0.15], [0, half, -thickness * 0.15]]) {
      const base = glass.positions.length / 3;
      for (const t of [s0, s1]) {
        const x = dx + dir[0] * t + nrm[0] * off, y = dy + dir[1] * t + nrm[1] * off;
        const [wx, wz] = planToWorld(x, y);
        glass.positions.push(wx, sillH, wz, wx, winTop, wz);
      }
      glass.indices.push(base, base + 1, base + 3, base, base + 3, base + 2);
    }
  }
  return { frame, glass };
}

// Procedural furniture models in unit footprint space:
// [x0, z0, x1, z1, y0, y1, colour] with y as a fraction of the piece height.
const FURNITURE_MODELS = {
  bed: [
    [0.02, 0.02, 0.98, 0.98, 0, 0.35, 0xb9a58c],
    [0.06, 0.06, 0.94, 0.94, 0.35, 0.62, 0xeee6d8],
    [0.08, 0.06, 0.38, 0.94, 0.62, 0.78, 0xffffff],
    [0.02, 0.02, 0.06, 0.98, 0, 0.9, 0x8a6f52],
  ],
  sofa: [
    [0.05, 0.1, 0.95, 0.9, 0, 0.4, 0x9aa6b5],
    [0.05, 0.78, 0.95, 0.98, 0.3, 0.8, 0x8794a5],
    [0.05, 0.1, 0.15, 0.9, 0.3, 0.55, 0x8794a5],
    [0.85, 0.1, 0.95, 0.9, 0.3, 0.55, 0x8794a5],
  ],
  table: [
    [0.1, 0.1, 0.9, 0.9, 0.7, 0.8, 0xb08d62],
    [0.12, 0.12, 0.18, 0.18, 0, 0.7, 0x8a6f52], [0.82, 0.12, 0.88, 0.18, 0, 0.7, 0x8a6f52],
    [0.12, 0.82, 0.18, 0.88, 0, 0.7, 0x8a6f52], [0.82, 0.82, 0.88, 0.88, 0, 0.7, 0x8a6f52],
  ],
  chair: [
    [0.2, 0.2, 0.8, 0.8, 0.45, 0.55, 0xa98a67],
    [0.2, 0.75, 0.8, 0.85, 0.55, 0.95, 0x9a7c5b],
    [0.25, 0.25, 0.35, 0.35, 0, 0.45, 0x8a6f52], [0.65, 0.25, 0.75, 0.35, 0, 0.45, 0x8a6f52],
    [0.25, 0.65, 0.35, 0.75, 0, 0.45, 0x8a6f52], [0.65, 0.65, 0.75, 0.75, 0, 0.45, 0x8a6f52],
  ],
  wardrobe: [[0.02, 0.1, 0.98, 0.9, 0, 1, 0x9a7c5b]],
  cabinet: [[0.05, 0.15, 0.95, 0.85, 0, 0.8, 0xb08d62]],
  refrigerator: [[0.1, 0.15, 0.9, 0.85, 0, 1, 0xd7dde2]],
  stove: [
    [0.02, 0.1, 0.98, 0.9, 0, 0.55, 0xadb5ba],
    [0.2, 0.3, 0.4, 0.5, 0.55, 0.6, 0x3d4247], [0.5, 0.3, 0.7, 0.5, 0.55, 0.6, 0x3d4247],
    [0.2, 0.6, 0.4, 0.8, 0.55, 0.6, 0x3d4247], [0.5, 0.6, 0.7, 0.8, 0.55, 0.6, 0x3d4247],
  ],
  sink: [
    [0.05, 0.15, 0.95, 0.85, 0, 0.5, 0xc7ced3],
    [0.2, 0.3, 0.8, 0.7, 0.5, 0.55, 0x9aa4ab],
  ],
  toilet: [
    [0.25, 0.2, 0.75, 0.8, 0, 0.35, 0xe8e8e8],
    [0.25, 0.7, 0.75, 0.95, 0.35, 0.75, 0xf2f2f2],
    [0.3, 0.25, 0.7, 0.75, 0.35, 0.42, 0xffffff],
  ],
  shower: [
    [0.05, 0.05, 0.95, 0.95, 0, 0.08, 0xd8e4e8],
    [0.05, 0.05, 0.95, 0.1, 0.08, 0.8, 0xbcd4dc],
    [0.05, 0.05, 0.1, 0.95, 0.08, 0.8, 0xbcd4dc],
  ],
  desk: [
    [0.05, 0.1, 0.95, 0.9, 0.65, 0.72, 0xb08d62],
    [0.08, 0.15, 0.14, 0.22, 0, 0.65, 0x8a6f52], [0.86, 0.15, 0.92, 0.22, 0, 0.65, 0x8a6f52],
    [0.08, 0.78, 0.14, 0.85, 0, 0.65, 0x8a6f52], [0.86, 0.78, 0.92, 0.85, 0, 0.65, 0x8a6f52],
  ],
  tv: [
    [0.1, 0.3, 0.9, 0.4, 0.3, 0.85, 0x2f3238],
    [0.35, 0.25, 0.65, 0.45, 0, 0.3, 0x555a61],
  ],
  default: [[0.05, 0.05, 0.95, 0.95, 0, 0.5, 0xbdb7ab]],
};
const FURNITURE_SCALE = {
  bed: 0.28, sofa: 0.3, table: 0.3, chair: 0.35, wardrobe: 0.9, cabinet: 0.75,
  refrigerator: 0.9, stove: 0.55, sink: 0.5, toilet: 0.45, shower: 0.15,
  desk: 0.35, tv: 0.4, default: 0.3,
};

/** Schematic 3D stairs and lift shafts between consecutive floors. */
export function buildVerticalGeometryData(model, elevations, opts = {}) {
  const span = +opts.span || 1;
  const positions = [], indices = [];
  const floors = (model && model.floors) || [];
  for (let fi = 0; fi + 1 < floors.length; fi++) {
    const fj = fi + 1;
    const lower = elevations[fi] || 0, upper = elevations[fj] || 0;
    const rise = upper - lower;
    if (rise <= 0) continue;
    for (const c of floors[fi].connectors || []) {
      const next = (floors[fj].connectors || []).find(n => String(n.id) === String(c.id));
      if (!next) continue;
      const x = (+c.x + +next.x) / 2, y = (+c.y + +next.y) / 2;
      if (String(c.type) === 'lift') {
        boxInto(positions, indices, x - span * 0.004, y - span * 0.004,
                x + span * 0.004, y + span * 0.004, span * 0.012, rise, 0, lower);
        continue;
      }
      const steps = 12, run = span * 0.035, stepRise = rise / steps;
      for (let s = 0; s < steps; s++) {
        const x0 = x - run / 2 + run * s / steps;
        const x1 = x - run / 2 + run * (s + 1) / steps;
        boxInto(positions, indices, x0, y - span * 0.004, x1, y + span * 0.004,
                span * 0.008, stepRise, 0, lower + stepRise * s);
      }
      // railing
      boxInto(positions, indices, x - run / 2, y - span * 0.0045, x + run / 2, y - span * 0.0045,
              span * 0.0012, rise * 0.5, 0, lower + rise * 0.25);
    }
  }
  return { positions, indices };
}

/** Flat roof slab over a floor outline. */
export function buildRoofGeometryData(floor) {
  const outline = (floor && floor.outline || []).filter(p => Array.isArray(p) && p.length >= 2);
  if (outline.length < 3) return { positions: [], indices: [] };
  const shape = new THREE.Shape(outline.map(p => new THREE.Vector2(+p[0], +p[1])));
  const g = new THREE.ShapeGeometry(shape);
  const pos = g.getAttribute('position');
  const idx = g.getIndex();
  const positions = [];
  for (let i = 0; i < pos.count; i++) {
    const [wx, wz] = planToWorld(pos.getX(i), pos.getY(i));
    positions.push(wx, 0, wz);
  }
  const indices = idx ? Array.from(idx.array) : [];
  g.dispose();
  return { positions, indices };
}

export function buildFurnitureGeometryData(floor, opts = {}) {
  const span = +opts.span || 1;
  const wallHeight = +opts.wallHeight || 1;
  const types = floor.furnitureTypes || [];
  const positions = [], colors = [], indices = [];

  const addPart = (cx, cz, cos, sin, sx, sz, x0, z0, x1, z1, y0, y1, hex) => {
    const col = new THREE.Color(hex);
    const base = positions.length / 3;
    const local = [[x0, z0], [x1, z0], [x1, z1], [x0, z1]];
    for (const [lx, lz] of local) {
      const px = (lx - 0.5) * sx, pz = (lz - 0.5) * sz;
      const wx = cx + px * cos - pz * sin, wz = cz + px * sin + pz * cos;
      const [gx, gz] = planToWorld(wx, wz);
      positions.push(gx, y0, gz, gx, y1, gz);
      colors.push(col.r, col.g, col.b, col.r, col.g, col.b);
    }
    for (const [a, b, c, d] of [[0, 2, 3, 1], [2, 4, 5, 3], [4, 6, 7, 5], [6, 0, 1, 7], [1, 3, 5, 7]]) {
      indices.push(base + a, base + b, base + c, base + a, base + c, base + d);
    }
  };

  (floor.furniture || []).forEach((line, li) => {
    if (!Array.isArray(line) || line.length < 2) return;
    const bb = bboxOfPoints(line);
    if (!bb) return;
    const cx = (bb.minX + bb.maxX) / 2, cz = (bb.minY + bb.maxY) / 2;
    let sx = Math.max(bb.w, span * 0.004), sz = Math.max(bb.h, span * 0.004);
    sx = Math.min(sx, span * 0.05); sz = Math.min(sz, span * 0.05);
    const a = line[0], b = line[line.length - 1];
    const rot = Math.atan2(+b[1] - +a[1], +b[0] - +a[0]) || 0;
    const cos = Math.cos(rot), sin = Math.sin(rot);
    const type = types[li] || 'default';
    const modelParts = FURNITURE_MODELS[type] || FURNITURE_MODELS.default;
    const h = wallHeight * (FURNITURE_SCALE[type] || FURNITURE_SCALE.default);
    for (const [x0, z0, x1, z1, y0, y1, hex] of modelParts) {
      addPart(cx, cz, cos, sin, sx, sz, x0, z0, x1, z1, y0 * h, y1 * h, hex);
    }
  });
  return { positions, colors, indices };
}

// ------------------------------------------------------------------- people
const PEOPLE_CLOTHING = [0x4f6d9e, 0xa85f5f, 0x5f8a6a, 0x8a6aa8, 0xb08d4f, 0x5f7f8a];
const PEOPLE_SKIN = [0xe8c9a8, 0xd9b08c, 0xb98a63, 0x8d5f3f];
const SEAT_TYPES = new Set(['sofa', 'chair', 'desk', 'table', 'bed']);

function hashString(s) {
  let h = 0;
  for (let i = 0; i < String(s).length; i++) h = (h * 31 + String(s).charCodeAt(i)) | 0;
  return Math.abs(h);
}

/**
 * Deterministic illustrative activity anchors: seated figures at furniture,
 * standing figures in kitchens/living rooms/offices. Never inside walls or
 * restricted spaces (spaces come from the semantic model).
 */
export function activityPlacements(floor, opts = {}) {
  const out = [];
  const types = floor.furnitureTypes || [];
  (floor.furniture || []).forEach((line, i) => {
    if (out.length >= 4 || !SEAT_TYPES.has(types[i])) return;
    const bb = bboxOfPoints(line);
    if (!bb) return;
    out.push({ kind: 'sit', x: (bb.minX + bb.maxX) / 2, y: (bb.minY + bb.maxY) / 2,
               rot: (hashString(String(i)) % 360) * Math.PI / 180, source: types[i] });
  });
  spacesOfFloor(floor).forEach((s, i) => {
    if (out.length >= 7 || s.restricted) return;
    const cat = inferSpaceCategory(s);
    if (!['kitchen', 'living', 'office', 'dining', 'ward', 'clinical'].includes(cat)) return;
    const ring = ringOfSpace(s);
    if (ring.length < 3) return;
    let cx = 0, cy = 0;
    for (const p of ring) { cx += +p[0]; cy += +p[1]; }
    out.push({ kind: 'stand', x: cx / ring.length, y: cy / ring.length,
               rot: (hashString(String(s.id || i)) % 360) * Math.PI / 180, source: cat });
  });
  return out;
}

/** Low-poly articulated person: head, hair, torso, arms, two-segment legs. */
export function createPersonFigure(height, opts = {}) {
  const H = +height || 1;
  const clothing = opts.clothing != null ? opts.clothing : PEOPLE_CLOTHING[0];
  const skin = opts.skin != null ? opts.skin : PEOPLE_SKIN[0];
  const group = new THREE.Group();
  const clothMat = new THREE.MeshStandardMaterial({ color: clothing, roughness: 0.85 });
  const skinMat = new THREE.MeshStandardMaterial({ color: skin, roughness: 0.9 });
  const trouserMat = new THREE.MeshStandardMaterial({ color: 0x37415a, roughness: 0.9 });
  const hairMat = new THREE.MeshStandardMaterial({ color: 0x3b3029, roughness: 0.95 });
  const hipY = H * 0.48, torsoH = H * 0.26;

  const torso = new THREE.Mesh(new THREE.BoxGeometry(H * 0.16, torsoH, H * 0.09), clothMat);
  torso.position.y = hipY + torsoH / 2;
  group.add(torso);
  const hips = new THREE.Mesh(new THREE.BoxGeometry(H * 0.14, H * 0.08, H * 0.085), trouserMat);
  hips.position.y = hipY;
  group.add(hips);
  const head = new THREE.Mesh(new THREE.SphereGeometry(H * 0.07, 10, 8), skinMat);
  head.position.y = hipY + torsoH + H * 0.075;
  group.add(head);
  const hair = new THREE.Mesh(new THREE.SphereGeometry(H * 0.072, 10, 6, 0, Math.PI * 2, 0, Math.PI * 0.55), hairMat);
  hair.position.copy(head.position); hair.position.y += H * 0.008;
  group.add(hair);

  const armGeo = new THREE.BoxGeometry(H * 0.04, H * 0.24, H * 0.04);
  const mkArm = side => {
    const pivot = new THREE.Group();
    pivot.position.set(side * H * 0.1, hipY + torsoH * 0.92, 0);
    const arm = new THREE.Mesh(armGeo, clothMat);
    arm.position.y = -H * 0.12;
    pivot.add(arm);
    group.add(pivot);
    return pivot;
  };
  const armL = mkArm(-1), armR = mkArm(1);

  const mkLeg = side => {
    const hip = new THREE.Group();
    hip.position.set(side * H * 0.05, hipY, 0);
    const thigh = new THREE.Mesh(new THREE.BoxGeometry(H * 0.055, H * 0.23, H * 0.055), trouserMat);
    thigh.position.y = -H * 0.115;
    hip.add(thigh);
    const knee = new THREE.Group();
    knee.position.y = -H * 0.23;
    const shin = new THREE.Mesh(new THREE.BoxGeometry(H * 0.05, H * 0.23, H * 0.05), trouserMat);
    shin.position.y = -H * 0.115;
    knee.add(shin);
    hip.add(knee);
    group.add(hip);
    return { hip, knee };
  };
  const legL = mkLeg(-1), legR = mkLeg(1);

  const parts = { group, armL, armR, legL, legR, height: H };
  applyPersonPose(parts, opts.pose || 'stand', 0);
  return parts;
}

/** Pose a figure: 'stand' | 'sit' | 'walk' (walk takes a time parameter). */
export function applyPersonPose(parts, pose, t = 0) {
  const { group, armL, armR, legL, legR, height: H } = parts;
  group.position.y = 0;
  group.rotation.x = 0;
  if (pose === 'sit') {
    group.position.y = -H * 0.18;
    legL.hip.rotation.x = legR.hip.rotation.x = -Math.PI / 2;
    legL.knee.rotation.x = legR.knee.rotation.x = Math.PI / 2;
    armL.rotation.x = armR.rotation.x = -0.5;
    return;
  }
  if (pose === 'walk') {
    const swing = Math.sin(t * 8);
    legL.hip.rotation.x = swing * 0.55;
    legR.hip.rotation.x = -swing * 0.55;
    legL.knee.rotation.x = Math.max(0, -swing) * 0.7;
    legR.knee.rotation.x = Math.max(0, swing) * 0.7;
    armL.rotation.x = -swing * 0.4;
    armR.rotation.x = swing * 0.4;
    return;
  }
  legL.hip.rotation.x = legR.hip.rotation.x = 0;
  legL.knee.rotation.x = legR.knee.rotation.x = 0;
  armL.rotation.x = armR.rotation.x = 0;
}

// ------------------------------------------------------------------- viewer
export function createViewer3D({ container, model, onSelectSpace, routeFor, assetLibrary, placements, onPlacementMoved } = {}) {
  if (!container || !model) throw new Error('createViewer3D needs a container and a model');

  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false, powerPreference: 'high-performance' });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  container.appendChild(renderer.domElement);
  Object.assign(renderer.domElement.style, { width: '100%', height: '100%', display: 'block', touchAction: 'none' });

  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0xf2f1ee);

  const camera = new THREE.PerspectiveCamera(38, 1, 0.01, 100000);

  const hemi = new THREE.HemisphereLight(0xffffff, 0x9aa0a8, 1.15);
  scene.add(hemi);
  const sun = new THREE.DirectionalLight(0xffffff, 1.5);
  sun.castShadow = true;
  sun.shadow.mapSize.set(2048, 2048);
  sun.shadow.bias = -0.0004;
  scene.add(sun);
  scene.add(sun.target);

  const ground = new THREE.Mesh(
    new THREE.PlaneGeometry(1, 1),
    new THREE.ShadowMaterial({ opacity: 0.14 })
  );
  ground.rotation.x = -Math.PI / 2;
  ground.receiveShadow = true;
  scene.add(ground);

  const building = new THREE.Group();
  scene.add(building);

  const bounds = buildingBounds(model);
  const span = Math.max(bounds ? bounds.w : 1, bounds ? bounds.h : 1, 1);
  const centerPlan = bounds ? [(bounds.minX + bounds.maxX) / 2, (bounds.minY + bounds.maxY) / 2] : [0, 0];
  const [centerX, centerZ] = planToWorld(centerPlan[0], centerPlan[1]);

  const settings = {
    wallHeight: span * 0.02,
    floorGap: span * 0.02 * 1.8,
    wallThickness: null,
    doorWidth: null,
    doorHeight: null,
    windowWidth: null,
    windowHeight: null,
    sillHeight: null,
    doorOpen: true,
    roof: false,
    roofTransparent: false,
    cutaway: false,
    floorSpacing: 1,
    hiddenFloors: new Set(),
    dayNight: 'day',
    palette: { ...((model && model.categoryColors) || {}) },
    exploded: false,
    floorMode: 'floor', // 'floor' | 'building' | 'exploded'
    selectedFloor: null,
    selected: null,
    layers: { walls: true, rooms: true, labels: true, facilities: true, furniture: false, people: true, route: true, restricted: true },
    route: null,
    placements: Array.isArray(placements) ? placements.slice() : [],
  };
  const currentGap = () => settings.floorGap * (settings.floorSpacing || 1);

  const floorGroups = [];
  const disposables = [];
  const labelTextures = [];
  let highlightGroup = null;
  let routeGroup = null;
  let verticalGroup = null;
  let roofGroup = null;
  const doorLeaves = [];
  const placementObjects = [];
  const walkers = [];
  let assets = assetLibrary || null;
  const sim = { running: true, speed: 1, time: 0 };
  const clock = new THREE.Clock();
  let wallsMaterial = null;
  let estimatedWallsMaterial = null;

  const track = (obj) => { disposables.push(obj); return obj; };
  const makeMesh = (geometry, material, { castShadow = false, receiveShadow = true } = {}) => {
    const mesh = new THREE.Mesh(geometry, material);
    mesh.castShadow = castShadow;
    mesh.receiveShadow = receiveShadow;
    return mesh;
  };

  function buildFloorGroup(floor, floorIndex) {
    const group = new THREE.Group();
    group.userData.floorIndex = floorIndex;
    group.userData.floorId = floor.id;
    const bopts = {
      wallHeight: settings.wallHeight, span,
      wallThickness: settings.wallThickness, doorWidth: settings.doorWidth, doorHeight: settings.doorHeight,
      windowWidth: settings.windowWidth, windowHeight: settings.windowHeight, sillHeight: settings.sillHeight,
    };

    // room floor surfaces
    const roomData = buildRoomGeometryData(floor, { palette: settings.palette });
    if (roomData.indices.length) {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(roomData.positions, 3));
      g.setAttribute('color', new THREE.Float32BufferAttribute(roomData.colors, 3));
      g.setIndex(roomData.indices);
      g.computeVertexNormals();
      const mat = track(new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.95, metalness: 0, side: THREE.DoubleSide }));
      const mesh = makeMesh(track(g), mat);
      mesh.userData.rooms = roomData.rooms;
      mesh.userData.kind = 'rooms';
      mesh.userData.floorIndex = floorIndex;
      group.add(mesh);
    }

    // walls (real or estimated)
    const wallData = buildWallGeometryData(floor, bopts);
    const useEstimated = wallData.segmentCount === 0;
    const data = useEstimated ? buildEstimatedWallGeometryData(floor, bopts) : wallData;
    if (data.indices.length) {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(data.positions, 3));
      g.setIndex(data.indices);
      g.computeVertexNormals();
      wallsMaterial = wallsMaterial || track(new THREE.MeshStandardMaterial({ color: 0xdedcd6, roughness: 0.9, metalness: 0, side: THREE.DoubleSide }));
      estimatedWallsMaterial = estimatedWallsMaterial || track(new THREE.MeshStandardMaterial({ color: 0xe8e6e0, roughness: 1, metalness: 0, transparent: true, opacity: 0.75, side: THREE.DoubleSide }));
      const mesh = makeMesh(track(g), useEstimated ? estimatedWallsMaterial : wallsMaterial, { castShadow: true });
      mesh.userData.kind = 'walls';
      mesh.userData.estimated = useEstimated;
      group.add(mesh);
    }

    // door frames stay merged; leaves become hinged pivots for animation and clicking
    const doorData = buildDoorGeometryData(floor, { ...bopts, open: settings.doorOpen, includeLeaves: false });
    if (doorData.indices.length) {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(doorData.positions, 3));
      g.setIndex(doorData.indices);
      g.computeVertexNormals();
      const mat = track(new THREE.MeshStandardMaterial({ color: 0xb08968, roughness: 0.85 }));
      const mesh = makeMesh(track(g), mat, { castShadow: true });
      mesh.userData.kind = 'doors';
      group.add(mesh);
    }
    const leafMat = track(new THREE.MeshStandardMaterial({ color: 0xc59a72, roughness: 0.8 }));
    for (const spec of doorData.doors || []) {
      const pivot = new THREE.Group();
      const [hx, hz] = planToWorld(spec.hinge[0], spec.hinge[1]);
      pivot.position.set(hx, 0, hz);
      pivot.userData.kind = 'doors';
      const geo = track(new THREE.BoxGeometry(spec.length, spec.height, spec.thickness));
      geo.translate(spec.length / 2, spec.height / 2, 0);
      const leafMesh = new THREE.Mesh(geo, leafMat);
      leafMesh.castShadow = true;
      leafMesh.userData.doorIndex = spec.doorIndex;
      pivot.add(leafMesh);
      let closedAngle, openAngle;
      if (spec.type === 'sliding') {
        closedAngle = openAngle = Math.atan2(spec.dir[1], spec.dir[0]);
      } else {
        closedAngle = Math.atan2(spec.closedDir[1], spec.closedDir[0]);
        openAngle = Math.atan2(spec.openDir[1], spec.openDir[0]);
      }
      const closedPos = pivot.position.clone();
      const openPos = spec.type === 'sliding'
        ? closedPos.clone().add(new THREE.Vector3(-spec.slide * spec.dir[0], 0, spec.slide * spec.dir[1]))
        : closedPos.clone();
      pivot.rotation.y = settings.doorOpen ? openAngle : closedAngle;
      if (spec.type === 'sliding' && settings.doorOpen) pivot.position.copy(openPos);
      doorLeaves.push({
        pivot, doorIndex: spec.doorIndex, type: spec.type,
        closedAngle, openAngle, closedPos, openPos,
        angle: pivot.rotation.y, x: settings.doorOpen ? 1 : 0, open: settings.doorOpen,
      });
      group.add(pivot);
    }

    // window frames and glass panes
    const winData = buildWindowGeometryData(floor, bopts);
    if (winData.frame.indices.length) {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(winData.frame.positions, 3));
      g.setIndex(winData.frame.indices);
      g.computeVertexNormals();
      const mat = track(new THREE.MeshStandardMaterial({ color: 0xf2f1ee, roughness: 0.6 }));
      const mesh = makeMesh(track(g), mat, { castShadow: true });
      mesh.userData.kind = 'windows';
      group.add(mesh);
    }
    if (winData.glass.indices.length) {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(winData.glass.positions, 3));
      g.setIndex(winData.glass.indices);
      g.computeVertexNormals();
      const mat = track(new THREE.MeshPhysicalMaterial({
        color: 0x8ed4e8, transparent: true, opacity: 0.35, roughness: 0.1,
        metalness: 0, side: THREE.DoubleSide, depthWrite: false,
      }));
      const mesh = makeMesh(track(g), mat, { receiveShadow: false });
      mesh.userData.kind = 'windows';
      group.add(mesh);
    }

    // furniture
    const furn = buildFurnitureGeometryData(floor, { span, wallHeight: settings.wallHeight });
    if (furn.indices.length) {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.Float32BufferAttribute(furn.positions, 3));
      if (furn.colors && furn.colors.length) g.setAttribute('color', new THREE.Float32BufferAttribute(furn.colors, 3));
      g.setIndex(furn.indices);
      g.computeVertexNormals();
      const mat = track(new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.85, side: THREE.DoubleSide }));
      const mesh = makeMesh(track(g), mat);
      mesh.userData.kind = 'furniture';
      group.add(mesh);
    }

    // base slab: reconstructed footprint when available, else the drawing outline
    const fp = floor.footprint;
    const polySets = [];
    if (fp && fp.type === 'Polygon') polySets.push(fp.coordinates);
    else if (fp && fp.type === 'MultiPolygon') fp.coordinates.forEach(poly => polySets.push(poly));
    if (!polySets.length) {
      const outline = (floor.outline || []).filter(p => Array.isArray(p) && p.length >= 2);
      if (outline.length >= 3) polySets.push([outline]);
    }
    if (polySets.length) {
      const mat = track(new THREE.MeshStandardMaterial({ color: 0xffffff, transparent: true, opacity: 0.12, roughness: 1, depthWrite: false, side: THREE.DoubleSide }));
      for (const polyCoords of polySets) {
        if (!polyCoords || !polyCoords[0] || polyCoords[0].length < 3) continue;
        const shape = new THREE.Shape(polyCoords[0].map(p => new THREE.Vector2(+p[0], +p[1])));
        for (let hi = 1; hi < polyCoords.length; hi++) {
          if ((polyCoords[hi] || []).length >= 3) {
            shape.holes.push(new THREE.Path(polyCoords[hi].map(p => new THREE.Vector2(+p[0], +p[1]))));
          }
        }
        let g;
        try { g = new THREE.ShapeGeometry(shape); } catch { continue; }
        g.rotateX(-Math.PI / 2);
        const mesh = makeMesh(track(g), mat, { receiveShadow: false });
        mesh.position.y = -settings.wallHeight * 0.02;
        mesh.userData.kind = 'slab';
        group.add(mesh);
      }
    }

    // facilities / connectors / entrances as cached architectural symbols
    const facGroup = new THREE.Group();
    facGroup.userData.kind = 'facilities';
    const markerSize = settings.wallHeight * 0.24;
    const geoCache = new Map();
    const matCache = new Map();
    const cachedGeo = (key, make) => { if (!geoCache.has(key)) geoCache.set(key, track(make())); return geoCache.get(key); };
    const cachedMat = (color) => { if (!matCache.has(color)) matCache.set(color, track(new THREE.MeshStandardMaterial({ color, roughness: 0.7 }))); return matCache.get(color); };
    const addMarker = (x, y, geoKey, makeGeo, color, yOff = 0) => {
      const m = new THREE.Mesh(cachedGeo(geoKey, makeGeo), cachedMat(color));
      const [wx, wz] = planToWorld(x, y);
      m.position.set(wx, markerSize * 0.5 + yOff, wz);
      m.castShadow = true;
      facGroup.add(m);
    };
    for (const c of floor.connectors || []) {
      const x = +c.x, y = +c.y;
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
      if (c.type === 'lift') {
        addMarker(x, y, 'lift', () => new THREE.BoxGeometry(markerSize, markerSize, markerSize), 0x6b7f9e);
        addMarker(x, y, 'liftArrow', () => new THREE.ConeGeometry(markerSize * 0.22, markerSize * 0.4, 4), 0xffffff, markerSize * 0.75);
      } else if (c.type === 'escalator') {
        addMarker(x, y, 'esc', () => new THREE.BoxGeometry(markerSize * 1.7, markerSize * 0.22, markerSize), 0x8a7f6b);
      } else {
        for (let st = 0; st < 3; st++) {
          addMarker(x + st * markerSize * 0.32, y, 'step' + st,
            () => new THREE.BoxGeometry(markerSize * 0.32, markerSize * (0.25 + st * 0.25), markerSize),
            0x7d8a7b, markerSize * st * 0.11);
        }
      }
    }
    for (const f of floor.facilities || []) {
      addMarker(f.x, f.y, 'wcBase', () => new THREE.CylinderGeometry(markerSize * 0.32, markerSize * 0.4, markerSize * 0.8, 12), 0x4f7fae);
      addMarker(f.x, f.y, 'wcTop', () => new THREE.SphereGeometry(markerSize * 0.32, 12, 8), 0x4f7fae, markerSize * 0.4);
    }
    for (const e of floor.entrances || []) {
      addMarker(e.x, e.y, 'entrance', () => new THREE.ConeGeometry(markerSize * 0.5, markerSize, 12), 0x5f9e6e);
    }
    group.add(facGroup);

    // illustrative occupants (never presented as CAD data)
    const peopleGroup = new THREE.Group();
    peopleGroup.userData.kind = 'people';
    const pHeight = settings.wallHeight * 0.5;
    activityPlacements(floor, { span }).forEach((pl, pi) => {
      const [wx, wz] = planToWorld(pl.x, pl.y);
      const fig = createPersonFigure(pHeight, {
        clothing: PEOPLE_CLOTHING[(pi + floorIndex) % PEOPLE_CLOTHING.length],
        skin: PEOPLE_SKIN[pi % PEOPLE_SKIN.length],
        pose: pl.kind === 'sit' ? 'sit' : 'stand',
      });
      fig.group.position.x = wx;
      fig.group.position.z = wz;
      fig.group.rotation.y = pl.rot;
      fig.group.traverse(o => { if (o.isMesh) o.castShadow = true; });
      peopleGroup.add(fig.group);
    });
    group.add(peopleGroup);

    if (assets) addPlacements(group, floor, floorIndex);

    // labels (limited, largest rooms first)
    const labels = new THREE.Group();
    labels.userData.kind = 'labels';
    const labelled = spacesOfFloor(floor)
      .map((s, i) => ({ s, i, ring: ringOfSpace(s), area: polygonArea(ringOfSpace(s)) }))
      .filter(o => o.ring.length >= 3 && (o.s.name || o.s.code))
      .sort((a, b) => b.area - a.area)
      .slice(0, 36);
    for (const o of labelled) {
      const tex = makeLabelTexture(o.s.name || o.s.code, o.s.code);
      if (!tex) continue;
      labelTextures.push(tex);
      const mat = track(new THREE.SpriteMaterial({ map: tex, transparent: true, depthTest: false, depthWrite: false }));
      const sp = new THREE.Sprite(mat);
      const c = ringCentroid(o.ring);
      const [wx, wz] = planToWorld(c[0], c[1]);
      sp.position.set(wx, settings.wallHeight * 0.55, wz);
      sp.scale.set(span * 0.12, span * 0.03, 1);
      sp.userData.kind = 'label';
      labels.add(sp);
    }
    group.add(labels);

    group.position.y = 0;
    building.add(group);
    floorGroups.push(group);
    return group;
  }

  function addPlacements(group, floor, floorIndex) {
    for (const pl of settings.placements) {
      if (!pl || String(pl.floor) !== String(floor.id)) continue;
      const holder = new THREE.Group();
      const [wx, wz] = planToWorld(+pl.x || 0, +pl.y || 0);
      holder.position.set(wx, 0, wz);
      holder.rotation.y = -(+pl.rotation || 0) * Math.PI / 180;
      holder.scale.setScalar(+pl.scale || 1);
      holder.userData.placement = pl;
      holder.userData.kind = 'assets';
      group.add(holder);
      placementObjects.push({ holder, placement: pl, floorIndex });
      assets.load(pl.assetId).then(entry => {
        if (!holder.parent) return;
        const clone = entry.scene.clone(true);
        const bb = new THREE.Box3().setFromObject(clone);
        const size = bb.getSize(new THREE.Vector3());
        const largest = Math.max(size.x, size.z, 1e-6);
        clone.scale.multiplyScalar((span * 0.06) / largest);
        const bb2 = new THREE.Box3().setFromObject(clone);
        clone.position.y -= bb2.min.y;
        clone.traverse(o => {
          o.userData.sharedAsset = true;  // resources belong to the asset cache
          if (o.isMesh) o.castShadow = true;
        });
        holder.add(clone);
      }).catch(() => {});
    }
  }

  function polygonArea(ring) {    let a = 0;
    for (let i = 0; i < ring.length; i++) {
      const p = ring[i], q = ring[(i + 1) % ring.length];
      a += (+p[0]) * (+q[1]) - (+q[0]) * (+p[1]);
    }
    return Math.abs(a) / 2;
  }
  function ringCentroid(ring) {
    let x = 0, y = 0;
    for (const p of ring) { x += +p[0]; y += +p[1]; }
    return ring.length ? [x / ring.length, y / ring.length] : [0, 0];
  }

  function makeLabelTexture(text, sub) {
    const label = String(text || '').trim();
    if (!label) return null;
    const canvas = document.createElement('canvas');
    canvas.width = 512; canvas.height = 128;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    ctx.clearRect(0, 0, 512, 128);
    ctx.fillStyle = 'rgba(255,255,255,0.92)';
    roundRect(ctx, 6, 26, 500, 76, 16);
    ctx.fill();
    ctx.strokeStyle = 'rgba(70,70,80,0.25)'; ctx.lineWidth = 2; ctx.stroke();
    ctx.fillStyle = '#2f2f36';
    ctx.font = '600 34px Inter, system-ui, sans-serif';
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    fitText(ctx, label, 480, 34);
    ctx.fillText(truncate(label, 26), 256, sub ? 54 : 64);
    if (sub) {
      ctx.fillStyle = '#8a8794'; ctx.font = '500 22px Inter, system-ui, sans-serif';
      ctx.fillText(truncate(sub, 34), 256, 88);
    }
    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    tex.anisotropy = 4;
    return tex;
  }
  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }
  function truncate(s, n) { s = String(s); return s.length > n ? s.slice(0, n - 1) + '…' : s; }
  function fitText(ctx, text, maxW, size) {
    let s = size;
    while (s > 14) { ctx.font = `600 ${s}px Inter, system-ui, sans-serif`; if (ctx.measureText(text).width <= maxW) break; s -= 2; }
  }

  // ------------------------------------------------------------- layout
  function applyLayout() {
    const elevations = floorElevations(model, { floorGap: currentGap(), exploded: settings.floorMode === 'exploded' });
    floorGroups.forEach((g, i) => {
      g.position.y = elevations[i] || 0;
      const hidden = settings.hiddenFloors.has(String(model.floors[i].id));
      const sel = settings.selectedFloor == null || String(settings.selectedFloor) === String(model.floors[i].id);
      const visible = settings.floorMode === 'floor' ? sel : true;
      g.visible = visible && !hidden;
    });
    if (settings.floorMode === 'floor') {
      const idx = model.floors.findIndex(f => String(f.id) === String(settings.selectedFloor));
      if (idx >= 0) cam.goalTarget.y = (elevations[idx] || 0) + settings.wallHeight;
    }
    rebuildVertical(elevations);
    rebuildRoof(elevations);
    applyLayers();
  }

  function rebuildVertical(elevations) {
    if (verticalGroup) { building.remove(verticalGroup); trackerDispose(verticalGroup); verticalGroup = null; }
    const data = buildVerticalGeometryData(model, elevations, { span });
    if (!data.indices.length) return;
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute(data.positions, 3));
    g.setIndex(data.indices);
    g.computeVertexNormals();
    verticalGroup = new THREE.Mesh(g, new THREE.MeshStandardMaterial({ color: 0xb9b4a6, roughness: 0.9 }));
    verticalGroup.castShadow = true;
    building.add(verticalGroup);
  }

  function rebuildRoof(elevations) {
    if (roofGroup) { building.remove(roofGroup); trackerDispose(roofGroup); roofGroup = null; }
    if (!settings.roof || !model.floors.length) return;
    const top = model.floors.length - 1;
    const data = buildRoofGeometryData(model.floors[top]);
    if (!data.indices.length) return;
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute(data.positions, 3));
    g.setIndex(data.indices);
    g.computeVertexNormals();
    const mat = new THREE.MeshStandardMaterial({
      color: 0xd9d5cc, roughness: 0.9, side: THREE.DoubleSide,
      transparent: settings.roofTransparent, opacity: settings.roofTransparent ? 0.35 : 1,
    });
    roofGroup = new THREE.Mesh(g, mat);
    roofGroup.position.y = (elevations[top] || 0) + settings.wallHeight;
    building.add(roofGroup);
  }

  function applyLayers() {
    const L = settings.layers;
    for (const g of floorGroups) {
      g.traverse(o => {
        const k = o.userData && o.userData.kind;
        if (!k) return;
        if (k === 'walls') o.visible = !!L.walls && !settings.cutaway;
        else if (k === 'doors') o.visible = !!L.walls && !settings.cutaway;
        else if (k === 'windows') o.visible = !!L.walls && !settings.cutaway;
        else if (k === 'rooms') o.visible = !!L.rooms;
        else if (k === 'labels') o.visible = !!L.labels;
        else if (k === 'facilities') o.visible = !!L.facilities;
        else if (k === 'furniture') o.visible = !!L.furniture;
        else if (k === 'people') o.visible = !!L.people;
      });
    }
    if (verticalGroup) verticalGroup.visible = !!L.facilities;
    if (routeGroup) routeGroup.visible = !!L.route;
  }

  // -------------------------------------------------------- selection
  function clearHighlight() {
    if (highlightGroup) {
      building.remove(highlightGroup);
      trackerDispose(highlightGroup);
      highlightGroup = null;
    }
  }
  function trackerDispose(obj) {
    obj.traverse(o => {
      if (o.userData && o.userData.sharedAsset) return; // owned by the asset cache
      if (o.geometry) o.geometry.dispose();
      if (o.material) o.material.dispose();
    });
  }
  function setSelected(sel) {
    settings.selected = sel || null;
    clearHighlight();
    if (!sel) return;    const fi = model.floors.findIndex(f => String(f.id) === String(sel.floor));
    if (fi < 0) return;
    const floor = model.floors[fi];
    const spaces = spacesOfFloor(floor);
    const si = spaces.findIndex(s => String(s.id) === String(sel.id));
    if (si < 0) return;
    const ring = ringOfSpace(spaces[si]);
    if (ring.length < 3) return;
    const g = new THREE.Group();
    const pts = ring.map(p => { const [wx, wz] = planToWorld(p[0], p[1]); return new THREE.Vector3(wx, 0.02, wz); });
    if (pts[0]) pts.push(pts[0].clone());
    const lineGeo = new THREE.BufferGeometry().setFromPoints(pts);
    const lineMat = new THREE.LineBasicMaterial({ color: 0x2f6fed, linewidth: 2 });
    g.add(new THREE.Line(lineGeo, lineMat));
    const shape = new THREE.Shape(ring.map(p => new THREE.Vector2(+p[0], +p[1])));
    const fillGeo = new THREE.ShapeGeometry(shape);
    fillGeo.rotateX(-Math.PI / 2);
    const fillMat = new THREE.MeshBasicMaterial({ color: 0x2f6fed, transparent: true, opacity: 0.18, depthWrite: false, side: THREE.DoubleSide });
    g.add(new THREE.Mesh(fillGeo, fillMat));
    g.position.y = floorGroups[fi] ? floorGroups[fi].position.y : 0;
    building.add(g);
    highlightGroup = g;
  }

  function focusSpace(floorId, spaceId) {
    const fi = model.floors.findIndex(f => String(f.id) === String(floorId));
    if (fi < 0) return;
    const s = spacesOfFloor(model.floors[fi]).find(x => String(x.id) === String(spaceId));
    if (!s) return;
    const c = ringCentroid(ringOfSpace(s));
    const [wx, wz] = planToWorld(c[0], c[1]);
    const elev = floorGroups[fi] ? floorGroups[fi].position.y : 0;
    cam.goalTarget.set(wx, elev + settings.wallHeight * 0.5, wz);
    cam.goalRadius = Math.max(minRadius, span * 0.3);
  }

  // ------------------------------------------------------------- route
  function setRoute(route) {
    settings.route = route || null;
    if (routeGroup) {
      building.remove(routeGroup);
      trackerDispose(routeGroup);
      routeGroup = null;
    }
    if (!route || !route.ok) return;
    const g = new THREE.Group();
    const elevations = floorElevations(model, { floorGap: currentGap(), exploded: settings.floorMode === 'exploded' });
    const floorIndex = id => model.floors.findIndex(f => String(f.id) === String(id));
    const ribbonMat = new THREE.MeshBasicMaterial({ color: 0x2563eb, side: THREE.DoubleSide, depthWrite: false });
    const width = span * 0.006;
    for (const leg of route.legs || []) {
      const fi = floorIndex(leg.floor);
      if (fi < 0) continue;
      const elev = (elevations[fi] || 0) + settings.wallHeight * 0.05;
      const pts = (leg.points || []).filter(p => Array.isArray(p) && p.length >= 2);
      if (pts.length < 2) continue;
      const positions = [], indices = [];
      let base = 0;
      for (let i = 1; i < pts.length; i++) {
        const a = pts[i - 1], b = pts[i];
        const dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy);
        if (len < 1e-9) continue;
        const nx = -dy / len * width / 2, ny = dx / len * width / 2;
        const quad = [[a[0] + nx, a[1] + ny], [b[0] + nx, b[1] + ny], [b[0] - nx, b[1] - ny], [a[0] - nx, a[1] - ny]];
        for (const [x, y] of quad) { const [wx, wz] = planToWorld(x, y); positions.push(wx, elev, wz); }
        indices.push(base, base + 1, base + 2, base, base + 2, base + 3);
        base += 4;
      }
      if (!indices.length) continue;
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
      geo.setIndex(indices);
      g.add(new THREE.Mesh(geo, ribbonMat));
    }
    // vertical transitions between floors
    const legs = (route.legs || []).filter(l => (l.points || []).length);
    for (let i = 1; i < legs.length; i++) {
      const fi = floorIndex(legs[i - 1].floor), fj = floorIndex(legs[i].floor);
      if (fi < 0 || fj < 0 || fi === fj) continue;
      const a = legs[i - 1].points[legs[i - 1].points.length - 1];
      const b = legs[i].points[0];
      const [ax, az] = planToWorld(a[0], a[1]);
      const [bx, bz] = planToWorld(b[0], b[1]);
      const geo = new THREE.BufferGeometry().setFromPoints([
        new THREE.Vector3(ax, elevations[fi] || 0, az),
        new THREE.Vector3(ax, elevations[fj] || 0, az),
      ]);
      const line = new THREE.Line(geo, new THREE.LineDashedMaterial({ color: 0x2563eb, dashSize: span * 0.004, gapSize: span * 0.003 }));
      line.computeLineDistances();
      g.add(line);
    }
    // start and destination markers
    const legsWithPoints = (route.legs || []).filter(l => (l.points || []).length >= 1);
    const firstLeg = legsWithPoints[0];
    const lastLeg = legsWithPoints[legsWithPoints.length - 1];
    if (firstLeg) {
      const fi = floorIndex(firstLeg.floor);
      const [wx, wz] = planToWorld(firstLeg.points[0][0], firstLeg.points[0][1]);
      const m = new THREE.Mesh(
        new THREE.SphereGeometry(span * 0.008, 16, 12),
        new THREE.MeshStandardMaterial({ color: 0x1f9d55, roughness: 0.5 })
      );
      m.position.set(wx, (elevations[fi] || 0) + settings.wallHeight * 0.08, wz);
      g.add(m);
    }
    if (lastLeg) {
      const fi = floorIndex(lastLeg.floor);
      const lastPoint = lastLeg.points[lastLeg.points.length - 1];
      const [wx, wz] = planToWorld(lastPoint[0], lastPoint[1]);
      const m = new THREE.Mesh(
        new THREE.ConeGeometry(span * 0.011, span * 0.024, 16),
        new THREE.MeshStandardMaterial({ color: 0xc0392b, roughness: 0.5 })
      );
      m.position.set(wx, (elevations[fi] || 0) + settings.wallHeight * 0.16, wz);
      g.add(m);
    }
    routeGroup = g;
    routeGroup.userData.kind = 'route';
    building.add(g);
    applyLayers();
  }

  // ------------------------------------------------------------- camera
  const cam = {
    target: new THREE.Vector3(centerX, settings.wallHeight, centerZ),
    goal: null, theta: -0.7, phi: 0.95, radius: span * 1.6,
    goalTheta: -0.7, goalPhi: 0.95, goalRadius: span * 1.6,
    goalTarget: null,
  };
  cam.goalTarget = cam.target.clone();
  const minRadius = span * 0.08, maxRadius = span * 8;

  function updateCamera() {
    cam.theta += (cam.goalTheta - cam.theta) * 0.18;
    cam.phi += (cam.goalPhi - cam.phi) * 0.18;
    cam.radius += (cam.goalRadius - cam.radius) * 0.18;
    cam.target.lerp(cam.goalTarget, 0.18);
    const sp = Math.sin(cam.phi), cp = Math.cos(cam.phi);
    camera.position.set(
      cam.target.x + cam.radius * sp * Math.cos(cam.theta),
      cam.target.y + cam.radius * cp,
      cam.target.z + cam.radius * sp * Math.sin(cam.theta),
    );
    camera.up.set(0, cam.phi < 0.12 ? 0 : 1, cam.phi < 0.12 ? -1 : 0);
    camera.lookAt(cam.target);
  }

  function resetView() { isoView(); }
  function isoView() {
    cam.goalTheta = -0.7; cam.goalPhi = 0.95; cam.goalRadius = span * 1.6;
    cam.goalTarget.set(centerX, settings.wallHeight, centerZ);
  }
  function topView() {
    cam.goalTheta = 0; cam.goalPhi = 0.03; cam.goalRadius = span * 1.5;
    cam.goalTarget.set(centerX, settings.wallHeight, centerZ);
  }

  // pointer controls (mouse + touch)
  const el = renderer.domElement;
  const pointers = new Map();
  let gesture = null;
  el.addEventListener('contextmenu', e => e.preventDefault());

  function panBy(dx, dy) {
    const scale = cam.radius * 0.0016;
    const forward = camera.getWorldDirection(new THREE.Vector3());
    const right = new THREE.Vector3().crossVectors(forward, camera.up).normalize();
    const upv = new THREE.Vector3().crossVectors(right, forward).normalize();
    cam.goalTarget.addScaledVector(right, -dx * scale).addScaledVector(upv, dy * scale);
  }

  el.addEventListener('pointerdown', e => {
    try { el.setPointerCapture(e.pointerId); } catch {}
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (e.button === 0 && !e.shiftKey && pointers.size === 1) {
      const hit = raycastPlacement(e);
      if (hit) {
        gesture = { mode: 'asset', holder: hit.holder, placement: hit.placement, moved: 0 };
        return;
      }
    }
    if (pointers.size === 1) {
      gesture = {
        mode: (e.button === 2 || e.shiftKey || e.button === 1) ? 'pan' : 'rotate',
        x: e.clientX, y: e.clientY, moved: 0,
      };
    } else if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      gesture = { mode: 'pinch', dist: Math.hypot(a.x - b.x, a.y - b.y), mx: (a.x + b.x) / 2, my: (a.y + b.y) / 2, moved: 99 };
    }
  });
  el.addEventListener('pointermove', e => {
    lastPointer.x = e.clientX; lastPointer.y = e.clientY;
    if (pointers.has(e.pointerId)) pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    hoverAt(e);
    if (!gesture) return;
    if (gesture.mode === 'asset') {
      const p = intersectFloorPlane(e, gesture.holder);
      if (p) {
        gesture.placement.x = p[0];
        gesture.placement.y = p[1];
        const [wx, wz] = planToWorld(p[0], p[1]);
        gesture.holder.position.x = wx;
        gesture.holder.position.z = wz;
        if (onPlacementMoved) onPlacementMoved(gesture.placement);
      }
      return;
    }
    if (gesture.mode === 'pinch' && pointers.size >= 2) {
      const [a, b] = [...pointers.values()];
      const dist = Math.hypot(a.x - b.x, a.y - b.y), mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
      if (gesture.dist > 0 && dist > 0) cam.goalRadius = Math.min(maxRadius, Math.max(minRadius, cam.goalRadius * (gesture.dist / dist)));
      panBy(mx - gesture.mx, my - gesture.my);
      gesture.dist = dist; gesture.mx = mx; gesture.my = my;
      return;
    }
    const dx = e.clientX - gesture.x, dy = e.clientY - gesture.y;
    gesture.x = e.clientX; gesture.y = e.clientY;
    gesture.moved += Math.abs(dx) + Math.abs(dy);
    if (gesture.mode === 'pan') panBy(dx, dy);
    else {
      cam.goalTheta -= dx * 0.006;
      cam.goalPhi = Math.min(1.5, Math.max(0.03, cam.goalPhi - dy * 0.006));
    }
  });
  const endPointer = e => {
    const wasTap = gesture && gesture.moved < 6 && pointers.size === 1 && gesture.mode === 'rotate';
    pointers.delete(e.pointerId);
    try { el.releasePointerCapture(e.pointerId); } catch {}
    if (pointers.size === 0) {
      gesture = null;
      if (wasTap) pick(e);
    } else if (pointers.size === 1) {
      const [p] = [...pointers.values()];
      gesture = { mode: 'rotate', x: p.x, y: p.y, moved: 99 };
    }
  };
  el.addEventListener('pointerup', endPointer);
  el.addEventListener('pointercancel', endPointer);
  el.addEventListener('pointerleave', () => { if (!gesture) updateHover(null); });
  el.addEventListener('wheel', e => {
    e.preventDefault();
    cam.goalRadius = Math.min(maxRadius, Math.max(minRadius, cam.goalRadius * Math.exp(e.deltaY * 0.0012)));
  }, { passive: false });
  el.addEventListener('dblclick', e => {
    const hit = raycastSpace(e);
    if (hit) {
      focusSpace(hit.floor.id, hit.space.id);
      if (onSelectSpace) onSelectSpace(hit.floor.id, hit.space.id);
    } else {
      isoView();
    }
  });

  const raycaster = new THREE.Raycaster();
  const ndc = new THREE.Vector2();
  const lastPointer = { x: 0, y: 0 };
  const floorPlane = new THREE.Plane(new THREE.Vector3(0, 1, 0), 0);

  function setNdc(e) {
    const rect = el.getBoundingClientRect();
    ndc.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
    ndc.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
    raycaster.setFromCamera(ndc, camera);
  }
  function raycastPlacement(e) {
    if (!placementObjects.length) return null;
    setNdc(e);
    const hits = raycaster.intersectObjects(placementObjects.map(o => o.holder), true);
    if (!hits.length) return null;
    let obj = hits[0].object;
    while (obj && !obj.userData.placement) obj = obj.parent;
    if (!obj) return null;
    return placementObjects.find(o => o.holder === obj) || null;
  }
  function intersectFloorPlane(e, holder) {
    setNdc(e);
    const entry = placementObjects.find(o => o.holder === holder);
    const elev = entry && floorGroups[entry.floorIndex] ? floorGroups[entry.floorIndex].position.y : 0;
    floorPlane.constant = -elev;
    const target = new THREE.Vector3();
    if (!raycaster.ray.intersectPlane(floorPlane, target)) return null;
    return [target.x, -target.z];
  }

  function raycastSpace(e) {
    const rect = el.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    ndc.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
    ndc.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
    raycaster.setFromCamera(ndc, camera);
    const meshes = [];
    for (const g of floorGroups) if (g.visible) g.traverse(o => { if (o.isMesh && o.userData.kind === 'rooms') meshes.push(o); });
    const hits = raycaster.intersectObjects(meshes, false);
    if (!hits.length) return null;
    const hit = hits[0];
    const mesh = hit.object;
    if (hit.faceIndex == null) return null;
    const tri = hit.faceIndex * 3;
    const range = (mesh.userData.rooms || []).find(r => tri >= r.start && tri < r.start + r.count);
    if (!range) return null;
    const floorIndex = mesh.userData.floorIndex;
    const floor = model.floors[floorIndex];
    const space = spacesOfFloor(floor)[range.spaceIndex];
    return (floor && space) ? { floorIndex, floor, space, spaceIndex: range.spaceIndex } : null;
  }

  function pick(e) {
    const rect = el.getBoundingClientRect();
    if (rect.width && rect.height) {
      ndc.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      ndc.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(ndc, camera);
      const meshes = [];
      for (const leaf of doorLeaves) leaf.pivot.traverse(o => { if (o.isMesh) meshes.push(o); });
      const hits = raycaster.intersectObjects(meshes, false);
      if (hits.length && hits[0].object.userData.doorIndex != null) {
        toggleDoor(hits[0].object.userData.doorIndex);
        return;
      }
    }
    if (!onSelectSpace) return;
    const hit = raycastSpace(e);
    if (hit) onSelectSpace(hit.floor.id, hit.space.id);
  }

  // hover highlight + room-name tooltip
  const tooltip = document.createElement('div');
  Object.assign(tooltip.style, {
    position: 'absolute', pointerEvents: 'none', background: 'rgba(30,30,40,.92)', color: '#fff',
    font: '12px Inter, system-ui, sans-serif', padding: '4px 8px', borderRadius: '6px',
    transform: 'translate(12px, 12px)', display: 'none', zIndex: 8, whiteSpace: 'nowrap',
  });
  container.appendChild(tooltip);
  let hoverGroup = null, hoverKey = null, lastHoverCheck = 0;

  function updateHover(hit) {
    const key = hit ? `${hit.floorIndex}:${hit.spaceIndex}` : null;
    if (key === hoverKey) {
      if (hit) placeTooltip();
      return;
    }
    if (hoverGroup) { building.remove(hoverGroup); trackerDispose(hoverGroup); hoverGroup = null; }
    hoverKey = key;
    if (!hit) { tooltip.style.display = 'none'; return; }
    const ring = ringOfSpace(hit.space);
    if (ring.length >= 3) {
      const pts = ring.map(p => { const [wx, wz] = planToWorld(p[0], p[1]); return new THREE.Vector3(wx, 0.03, wz); });
      if (pts[0]) pts.push(pts[0].clone());
      const geo = new THREE.BufferGeometry().setFromPoints(pts);
      const mat = new THREE.LineBasicMaterial({ color: 0x2f6fed });
      hoverGroup = new THREE.Group();
      hoverGroup.add(new THREE.Line(geo, mat));
      hoverGroup.position.y = floorGroups[hit.floorIndex] ? floorGroups[hit.floorIndex].position.y : 0;
      building.add(hoverGroup);
    }
    tooltip.textContent = hit.space.name || hit.space.code || 'Space';
    tooltip.style.display = '';
    placeTooltip();
  }
  function placeTooltip() {
    const rect = el.getBoundingClientRect();
    tooltip.style.left = (lastPointer.x - rect.left) + 'px';
    tooltip.style.top = (lastPointer.y - rect.top) + 'px';
  }
  function hoverAt(e) {
    const now = (typeof performance !== 'undefined' ? performance.now() : Date.now());
    if (now - lastHoverCheck < 60) return;
    lastHoverCheck = now;
    updateHover(raycastSpace(e));
  }

  // ----------------------------------------------------------- lifecycle
  function resize() {
    const w = container.clientWidth || 800, h = container.clientHeight || 600;
    renderer.setSize(w, h, false);
    camera.aspect = w / Math.max(1, h);
    camera.updateProjectionMatrix();
  }
  resize();
  const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(() => resize()) : null;
  if (ro) ro.observe(container);
  window.addEventListener('resize', resize);

  model.floors.forEach((f, i) => buildFloorGroup(f, i));
  settings.selectedFloor = model.floors[0] ? model.floors[0].id : null;
  applyLayout();
  isoView();

  // shadow camera fitted to the building
  const shadowSpan = span * 1.6;
  sun.position.set(centerX + shadowSpan * 0.6, settings.wallHeight + shadowSpan, centerZ + shadowSpan * 0.8);
  sun.target.position.set(centerX, 0, centerZ);
  Object.assign(sun.shadow.camera, { left: -shadowSpan, right: shadowSpan, top: shadowSpan, bottom: -shadowSpan, near: 0.1, far: shadowSpan * 6 });
  sun.shadow.camera.updateProjectionMatrix();
  ground.scale.set(shadowSpan * 4, shadowSpan * 4, 1);
  ground.position.set(centerX, -settings.wallHeight * 0.05, centerZ);

  // ---------- doors, walkers and simulation ----------
  function updateDoorLeaves(dt) {
    const k = 1 - Math.exp(-dt * 9);
    for (const leaf of doorLeaves) {
      const ta = leaf.open ? leaf.openAngle : leaf.closedAngle;
      leaf.angle += (ta - leaf.angle) * k;
      leaf.pivot.rotation.y = leaf.angle;
      if (leaf.type === 'sliding') {
        const tx = leaf.open ? 1 : 0;
        leaf.x += (tx - leaf.x) * k;
        leaf.pivot.position.lerpVectors(leaf.closedPos, leaf.openPos, leaf.x);
      }
    }
  }
  function toggleDoor(doorIndex) {
    const leaves = doorLeaves.filter(l => l.doorIndex === doorIndex);
    if (!leaves.length) return;
    const open = !leaves[0].open;
    leaves.forEach(l => { l.open = open; });
  }

  function rebuildWalkers() {
    for (const w of walkers) {
      building.remove(w.actor.group);
      trackerDispose(w.actor.group);
    }
    walkers.length = 0;
    if (!routeFor) return;
    const elevations = floorElevations(model, { floorGap: currentGap(), exploded: settings.floorMode === 'exploded' });
    model.floors.forEach((floor, fi) => {
      const spaces = spacesOfFloor(floor);
      if (spaces.length < 3) return;
      const pairs = [[0, Math.floor(spaces.length / 2)], [Math.floor(spaces.length / 3), Math.floor(spaces.length * 0.8)]];
      pairs.forEach(([a, b], wi) => {
        if (a === b || walkers.length >= 8) return;
        let route = null;
        try {
          route = routeFor({ floor: floor.id, spaceId: spaces[a].id }, { floor: floor.id, spaceId: spaces[b].id });
        } catch { route = null; }
        if (!route || !route.ok) return;
        const points = [];
        for (const leg of route.legs || []) {
          const li = model.floors.findIndex(f => String(f.id) === String(leg.floor));
          const elev = (elevations[li >= 0 ? li : fi] || 0) + settings.wallHeight * 0.02;
          for (const pt of leg.points || []) points.push([pt[0], elev, pt[1]]);
        }
        if (points.length < 2) return;
        const fig = createPersonFigure(settings.wallHeight * 0.5, {
          clothing: PEOPLE_CLOTHING[(fi + wi) % PEOPLE_CLOTHING.length],
          skin: PEOPLE_SKIN[(fi + wi) % PEOPLE_SKIN.length],
          pose: 'walk',
        });
        fig.group.traverse(o => { if (o.isMesh) o.castShadow = true; });
        building.add(fig.group);
        walkers.push({ actor: fig, points, seg: 0, t: 0, dir: 1, speed: settings.wallHeight * 0.35, phase: walkers.length * 1.7 });
      });
    });
  }

  function updateWalkers(dt) {
    if (!sim.running || !walkers.length) return;
    sim.time += dt * sim.speed;
    for (const w of walkers) {
      let move = w.speed * sim.speed * dt;
      let guard = 0;
      while (move > 0 && w.points.length > 1 && guard++ < 500) {
        const a = w.points[w.seg];
        let next = w.seg + w.dir;
        if (next < 0 || next >= w.points.length) { w.dir *= -1; next = w.seg + w.dir; }
        const b = w.points[next];
        if (!a || !b) break;
        const len = Math.hypot(b[0] - a[0], b[2] - a[2]) || 1e-9;
        const remain = len * (1 - w.t);
        if (move < remain) { w.t += move / len; move = 0; }
        else {
          move -= remain;
          w.seg = next;
          w.t = 0;
          if (w.seg === w.points.length - 1 || w.seg === 0) w.dir *= -1;
        }
      }
      const a = w.points[w.seg];
      let bi = w.seg + w.dir;
      if (bi < 0 || bi >= w.points.length) bi = w.seg - w.dir;
      const b = w.points[bi] || a;
      if (!a) continue;
      w.actor.group.position.x = a[0] + (b[0] - a[0]) * w.t;
      w.actor.group.position.z = a[2] + (b[2] - a[2]) * w.t;
      w.actor.group.position.y = a[1] + (b[1] - a[1]) * w.t;
      w.actor.group.rotation.y = Math.atan2(-(b[2] - a[2]), b[0] - a[0]);
      applyPersonPose(w.actor, 'walk', sim.time * 1.2 + w.phase);
    }
  }

  function setDayNight(mode) {
    settings.dayNight = mode === 'night' ? 'night' : 'day';
    const night = settings.dayNight === 'night';
    hemi.intensity = night ? 0.35 : 1.15;
    sun.intensity = night ? 0.3 : 1.5;
    sun.color.set(night ? 0x9aa8ff : 0xffffff);
    scene.background.set(night ? 0x1c2230 : 0xf2f1ee);
  }

  renderer.setAnimationLoop(() => {
    const dt = Math.min(0.05, clock.getDelta());
    updateCamera();
    updateDoorLeaves(dt);
    updateWalkers(dt);
    renderer.render(scene, camera);
  });
  rebuildWalkers();

  const api = {
    resize,
    resetView, isoView, topView,
    setFloor(floorId) {
      settings.selectedFloor = floorId;
      if (settings.floorMode === 'floor') applyLayout();
      setSelected(settings.selected);
    },
    setFloorMode(mode) {
      settings.floorMode = mode === 'building' || mode === 'exploded' ? mode : 'floor';
      applyLayout();
      setRoute(settings.route);
      setSelected(settings.selected);
      rebuildWalkers();
    },
    setWallHeight(h) {
      const next = Math.max(span * 0.004, Math.min(span * 0.2, +h || settings.wallHeight));
      if (Math.abs(next - settings.wallHeight) < 1e-9) return;
      settings.wallHeight = next;
      settings.floorGap = next * 1.8;
      rebuild();
    },
    setLayers(layers) { settings.layers = { ...settings.layers, ...(layers || {}) }; applyLayers(); },
    setAssetLibrary(lib) { assets = lib; },
    setPlacements(list) {
      settings.placements = Array.isArray(list) ? list.slice() : [];
      for (const o of placementObjects) { if (o.holder.parent) o.holder.parent.remove(o.holder); }
      placementObjects.length = 0;
      floorGroups.forEach((g, i) => { if (assets && model.floors[i]) addPlacements(g, model.floors[i], i); });
    },
    setDimensions(dims) {
      const allowed = ['wallThickness', 'doorWidth', 'doorHeight', 'windowWidth', 'windowHeight', 'sillHeight'];
      for (const k of allowed) {
        if (!dims || dims[k] === undefined) continue;
        settings[k] = (dims[k] === '' || dims[k] === null) ? null : +dims[k];
      }
      rebuild();
    },
    setDoorOpen(open) { settings.doorOpen = !!open; doorLeaves.forEach(l => { l.open = settings.doorOpen; }); },
    setRoof(on, transparent) {
      settings.roof = !!on;
      settings.roofTransparent = !!transparent;
      rebuildRoof(floorElevations(model, { floorGap: currentGap(), exploded: settings.floorMode === 'exploded' }));
    },
    setCutaway(on) { settings.cutaway = !!on; applyLayers(); },
    setFloorVisible(floorId, visible) {
      if (visible) settings.hiddenFloors.delete(String(floorId));
      else settings.hiddenFloors.add(String(floorId));
      applyLayout();
    },
    setFloorSpacing(mult) {
      settings.floorSpacing = Math.max(0.4, Math.min(6, +mult || 1));
      applyLayout();
      setRoute(settings.route);
      rebuildWalkers();
    },
    setSimulationRunning(on) { sim.running = !!on; },
    setSimulationSpeed(v) { sim.speed = Math.max(0.1, +v || 1); },
    resetSimulation() { sim.time = 0; rebuildWalkers(); },
    setDayNight,
    setPalette(palette) { settings.palette = { ...(palette || {}) }; rebuild(); },
    getPalette() { return { ...CATEGORY_COLORS, ...settings.palette }; },
    getCategoryColors() { return { ...settings.palette }; },
    setSelected,
    setRoute,
    focusSpace,
    get span() { return span; },
    dispose() {
      renderer.setAnimationLoop(null);
      if (ro) ro.disconnect();
      window.removeEventListener('resize', resize);
      for (const d of disposables) { try { d.dispose && d.dispose(); } catch {} }
      for (const t of labelTextures) { try { t.dispose(); } catch {} }
      floorGroups.forEach(g => g.traverse(o => { if (o.geometry) o.geometry.dispose(); }));
      renderer.dispose();
      if (renderer.domElement.parentNode) renderer.domElement.parentNode.removeChild(renderer.domElement);
    },
  };

  function rebuild() {
    // dispose old floor content, rebuild with the new wall height
    for (const g of floorGroups) { building.remove(g); trackerDispose(g); }
    floorGroups.length = 0;
    doorLeaves.length = 0;
    placementObjects.length = 0;
    for (const t of labelTextures) { try { t.dispose(); } catch {} }
    labelTextures.length = 0;
    wallsMaterial = null;
    estimatedWallsMaterial = null;
    clearHighlight();
    if (routeGroup) { building.remove(routeGroup); trackerDispose(routeGroup); routeGroup = null; }
    model.floors.forEach((f, i) => buildFloorGroup(f, i));
    applyLayout();
    setRoute(settings.route);
    setSelected(settings.selected);
    rebuildWalkers();
  }

  return api;
}
