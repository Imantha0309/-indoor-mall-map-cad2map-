/**
 * Asset placement engine.
 *
 * Maps room categories to asset recipes and picks clearance-aware anchors
 * inside the actual room polygons. Suggestions are always reviewable and
 * never modify room boundaries.
 */

// Furniture slots per room category.
export const ROOM_RECIPES = {
  bedroom: ['bed', 'wardrobe', 'bedside_table'],
  kitchen: ['cabinets', 'sink', 'stove', 'refrigerator'],
  bathroom: ['toilet', 'basin', 'shower'],
  living: ['sofa', 'chair', 'coffee_table', 'tv'],
  office: ['desk', 'chair', 'computer'],
  dining: ['dining_table', 'chair'],
  ward: ['bed', 'cabinet'],
  clinical: ['desk', 'chair'],
  reception: ['desk', 'chair'],
  meeting: ['dining_table', 'chair'],
};

// Slot -> asset id in the asset manifest. Only slots whose asset is available
// are used, so the engine degrades gracefully with a small library.
export const SLOT_ASSETS = {
  sofa: 'glam_sofa',
  chair: 'sheen_chair',
};

export function ringBBox(ring) {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const p of ring || []) {
    if (!Array.isArray(p) || p.length < 2) continue;
    const x = +p[0], y = +p[1];
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    minX = Math.min(minX, x); minY = Math.min(minY, y);
    maxX = Math.max(maxX, x); maxY = Math.max(maxY, y);
  }
  if (!Number.isFinite(minX)) return { minX: 0, minY: 0, maxX: 0, maxY: 0, w: 0, h: 0 };
  return { minX, minY, maxX, maxY, w: maxX - minX, h: maxY - minY };
}

export function pointInRing(pt, ring) {
  if (!pt || !ring || ring.length < 3) return false;
  let inside = false;
  const x = +pt[0], y = +pt[1];
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = +ring[i][0], yi = +ring[i][1];
    const xj = +ring[j][0], yj = +ring[j][1];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / ((yj - yi) || 1e-12) + xi) inside = !inside;
  }
  return inside;
}

function segDist(px, py, ax, ay, bx, by) {
  const dx = bx - ax, dy = by - ay;
  const len2 = dx * dx + dy * dy;
  if (len2 < 1e-12) return Math.hypot(px - ax, py - ay);
  const t = Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / len2));
  return Math.hypot(px - (ax + dx * t), py - (ay + dy * t));
}

/** Shortest distance from a point to a ring (polygon boundary). */
export function distanceToRing(pt, ring) {
  let best = Infinity;
  const n = (ring || []).length;
  for (let i = 0; i < n; i++) {
    const a = ring[i], b = ring[(i + 1) % n];
    if (!a || !b) continue;
    best = Math.min(best, segDist(+pt[0], +pt[1], +a[0], +a[1], +b[0], +b[1]));
  }
  return best;
}

/** Grid sample of points inside a ring, keeping a margin from the boundary. */
export function sampleInterior(ring, margin = 0, steps = 9) {
  const bb = ringBBox(ring);
  if (bb.w <= 0 || bb.h <= 0) return [];
  const out = [];
  for (let i = 1; i <= steps; i++) {
    for (let j = 1; j <= steps; j++) {
      const x = bb.minX + bb.w * i / (steps + 1);
      const y = bb.minY + bb.h * j / (steps + 1);
      if (!pointInRing([x, y], ring)) continue;
      const d = distanceToRing([x, y], ring);
      if (d < margin) continue;
      out.push({ x, y, clearance: d });
    }
  }
  return out;
}

/**
 * Suggest asset placements for a floor from real room polygons.
 * Returns [{assetId, floor, spaceId, slot, x, y, rotation, scale, source}].
 */
export function suggestPlacements(floor, opts = {}) {
  const available = opts.available instanceof Set ? opts.available : new Set(opts.available || []);
  const clearance = opts.clearanceRatio != null ? +opts.clearanceRatio : 0.08;
  const out = [];
  const spaces = floor.spaces || floor.stores || [];
  spaces.forEach(space => {
    if (!space || space.restricted) return;
    const ring = (space.polygon || []).filter(p => Array.isArray(p) && p.length >= 2);
    if (ring.length < 3) return;
    const cat = String(space.category || '').toLowerCase();
    const slots = ROOM_RECIPES[cat] || [];
    if (!slots.length) return;
    const bb = ringBBox(ring);
    const span = Math.max(bb.w, bb.h);
    if (span <= 0) return;
    const candidates = sampleInterior(ring, span * clearance).sort((a, b) => b.clearance - a.clearance);
    if (!candidates.length) return;
    const assetIds = [...new Set(slots.map(s => SLOT_ASSETS[s]).filter(id => id && available.has(id)))];
    assetIds.forEach(assetId => {
      const c = candidates.find(cand =>
        !out.some(o => o.spaceId === space.id && Math.hypot(o.x - cand.x, o.y - cand.y) < span * 0.15));
      if (!c) return;
      out.push({
        assetId, floor: floor.id, spaceId: space.id,
        slot: slots.find(s => SLOT_ASSETS[s] === assetId) || assetId,
        x: c.x, y: c.y, rotation: 0, scale: 1, source: 'auto',
      });
    });
  });
  return out;
}
