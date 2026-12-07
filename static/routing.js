/*
 * MallRouting - multi-floor indoor routing, no dependencies.
 *
 * Model (plain geometry, any coordinate units, y direction does not matter):
 * {
 *   floors: [{
 *     id, label,
 *     outline: [[x,y],...]        // outer boundary of walkable area (optional)
 *     stores:  [{id, name, polygon:[[x,y],...]}],
 *     voids:   [[[x,y],...]],     // atrium / non-walkable polygons (optional)
 *     connectors: [{id, type:'stairs'|'lift'|'escalator', x, y}],
 *     entrance: {x,y} | null
 *   }]
 * }
 * Connectors with the same id on different floors are the same vertical shaft.
 *
 * const router = MallRouting.createRouter(model);
 * router.route({
 *   from: {floor, entrance:true} | {floor, storeId} | {floor, x, y},
 *   to:   {floor, storeId},
 *   avoidStairs: false,                  // step-free: lifts only
 *   blocked: ['3|STAIR_A', 'LIFT_B']     // "floor|id" or "id" (all floors)
 * }) -> { ok, reason?, length, steps:[{text,floor,type}], legs:[{floor,points:[[x,y]..]}] }
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.MallRouting = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const GRID_CELLS = 260;                       // cells along the longest side
  const LEVEL_COST = { stairs: 3, escalator: 1.5, lift: 2 };
  const LEVEL_UNIT = 0.12;                      // fraction of floor span per level
  const NEAR_WALL_PENALTY = 0.6;                // keeps paths off walls
  const TYPE_NAME = { stairs: 'Stairs', escalator: 'Escalator', lift: 'Lift' };

  function pip(x, y, poly) {
    let c = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const xi = poly[i][0], yi = poly[i][1], xj = poly[j][0], yj = poly[j][1];
      if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) c = !c;
    }
    return c;
  }
  function centroid(poly) {
    let x = 0, y = 0;
    for (const p of poly) { x += p[0]; y += p[1]; }
    return [x / poly.length, y / poly.length];
  }

  class Heap {
    constructor() { this.k = []; this.v = []; }
    get size() { return this.k.length; }
    push(key, val) {
      const k = this.k, v = this.v; let i = k.length; k.push(key); v.push(val);
      while (i > 0) {
        const p = (i - 1) >> 1; if (k[p] <= k[i]) break;
        [k[p], k[i]] = [k[i], k[p]]; [v[p], v[i]] = [v[i], v[p]]; i = p;
      }
    }
    pop() {
      const k = this.k, v = this.v, topV = v[0], topK = k[0];
      const lastK = k.pop(), lastV = v.pop();
      if (k.length) {
        k[0] = lastK; v[0] = lastV; let i = 0; const n = k.length;
        for (;;) {
          let l = 2 * i + 1, r = l + 1, m = i;
          if (l < n && k[l] < k[m]) m = l;
          if (r < n && k[r] < k[m]) m = r;
          if (m === i) break;
          [k[m], k[i]] = [k[i], k[m]]; [v[m], v[i]] = [v[i], v[m]]; i = m;
        }
      }
      return [topK, topV];
    }
  }

  function buildGrid(floor) {
    const pts = [];
    (floor.outline || []).forEach(p => pts.push(p));
    floor.stores.forEach(s => s.polygon.forEach(p => pts.push(p)));
    floor.connectors.forEach(c => pts.push([c.x, c.y]));
    if (floor.entrance) pts.push([floor.entrance.x, floor.entrance.y]);
    let minx = Infinity, miny = Infinity, maxx = -Infinity, maxy = -Infinity;
    pts.forEach(([x, y]) => { minx = Math.min(minx, x); miny = Math.min(miny, y); maxx = Math.max(maxx, x); maxy = Math.max(maxy, y); });
    const span = Math.max(maxx - minx, maxy - miny) || 1;
    const pad = span * 0.03;
    minx -= pad; miny -= pad; maxx += pad; maxy += pad;
    const cell = span / GRID_CELLS;
    const nx = Math.ceil((maxx - minx) / cell) + 1, ny = Math.ceil((maxy - miny) / cell) + 1;
    const blocked = new Uint8Array(nx * ny);      // 0 free, 1 wall/void/outside, 2 store
    const owner = new Int16Array(nx * ny).fill(-1);
    for (let j = 0; j < ny; j++) {
      for (let i = 0; i < nx; i++) {
        const x = minx + (i + 0.5) * cell, y = miny + (j + 0.5) * cell, idx = j * nx + i;
        if (floor.outline && floor.outline.length && !pip(x, y, floor.outline)) { blocked[idx] = 1; continue; }
        let hit = false;
        for (const v of floor.voids || []) if (pip(x, y, v)) { hit = true; break; }
        if (hit) { blocked[idx] = 1; continue; }
        for (let k = 0; k < floor.stores.length; k++) {
          if (pip(x, y, floor.stores[k].polygon)) { blocked[idx] = 2; owner[idx] = k; break; }
        }
      }
    }
    const near = new Uint8Array(nx * ny);
    for (let j = 0; j < ny; j++) for (let i = 0; i < nx; i++) {
      if (blocked[j * nx + i]) continue;
      for (let dj = -1; dj <= 1 && !near[j * nx + i]; dj++) for (let di = -1; di <= 1; di++) {
        const a = i + di, b = j + dj;
        if (a < 0 || b < 0 || a >= nx || b >= ny || blocked[b * nx + a]) { near[j * nx + i] = 1; break; }
      }
    }
    return { minx, miny, cell, nx, ny, blocked, owner, near };
  }

  function createRouter(model) {
    const floors = model.floors;
    const floorById = new Map(floors.map((f, i) => [f.id, { f, i }]));
    const grids = new Map();
    const gridOf = f => { if (!grids.has(f.id)) grids.set(f.id, buildGrid(f)); return grids.get(f.id); };

    function toCell(g, x, y) {
      return [Math.min(g.nx - 1, Math.max(0, Math.floor((x - g.minx) / g.cell))),
              Math.min(g.ny - 1, Math.max(0, Math.floor((y - g.miny) / g.cell)))];
    }
    const cellXY = (g, idx) => [g.minx + ((idx % g.nx) + 0.5) * g.cell, g.miny + (Math.floor(idx / g.nx) + 0.5) * g.cell];

    function passable(g, idx, allowed) {
      const b = g.blocked[idx];
      return b === 0 || (b === 2 && allowed.has(g.owner[idx]));
    }
    function snap(g, x, y, allowed) {
      const [ci, cj] = toCell(g, x, y);
      if (passable(g, cj * g.nx + ci, allowed) && g.blocked[cj * g.nx + ci] === 0) return cj * g.nx + ci;
      for (let r = 1; r < 60; r++) {
        let best = -1, bd = Infinity;
        for (let dj = -r; dj <= r; dj++) for (let di = -r; di <= r; di++) {
          if (Math.max(Math.abs(di), Math.abs(dj)) !== r) continue;
          const a = ci + di, b = cj + dj;
          if (a < 0 || b < 0 || a >= g.nx || b >= g.ny) continue;
          const idx = b * g.nx + a;
          if (g.blocked[idx] === 0) { const d = di * di + dj * dj; if (d < bd) { bd = d; best = idx; } }
        }
        if (best >= 0) return best;
      }
      return -1;
    }

    // Dijkstra flood over the grid from one source; allowed = store indexes that may be entered
    function flood(g, src, allowed, targets) {
      const n = g.nx * g.ny, dist = new Float64Array(n).fill(Infinity), prev = new Int32Array(n).fill(-1);
      const left = new Set(targets); const h = new Heap();
      dist[src] = 0; h.push(0, src);
      const nb = [[1, 0, 1], [-1, 0, 1], [0, 1, 1], [0, -1, 1], [1, 1, Math.SQRT2], [1, -1, Math.SQRT2], [-1, 1, Math.SQRT2], [-1, -1, Math.SQRT2]];
      while (h.size) {
        const [d, u] = h.pop();
        if (d > dist[u]) continue;
        if (left.delete(u) && left.size === 0) break;
        const ux = u % g.nx, uy = (u - ux) / g.nx;
        for (const [dx, dy, w] of nb) {
          const vx = ux + dx, vy = uy + dy;
          if (vx < 0 || vy < 0 || vx >= g.nx || vy >= g.ny) continue;
          const v = vy * g.nx + vx;
          if (!passable(g, v, allowed)) continue;
          if (dx && dy && (!passable(g, uy * g.nx + vx, allowed) || !passable(g, vy * g.nx + ux, allowed))) continue; // no corner cutting
          const nd = d + w * (1 + (g.near[v] ? NEAR_WALL_PENALTY : 0));
          if (nd < dist[v]) { dist[v] = nd; prev[v] = u; h.push(nd, v); }
        }
      }
      return { dist, prev };
    }

    function los(g, a, b, allowed) {
      const [ax, ay] = cellXY(g, a), [bx, by] = cellXY(g, b);
      const len = Math.hypot(bx - ax, by - ay), steps = Math.max(1, Math.ceil(len / (g.cell * 0.5)));
      for (let s = 0; s <= steps; s++) {
        const x = ax + ((bx - ax) * s) / steps, y = ay + ((by - ay) * s) / steps;
        const [ci, cj] = toCell(g, x, y);
        for (let dj = 0; dj <= 0; dj++) {
          const idx = (cj + dj) * g.nx + ci;
          if (!passable(g, idx, allowed)) return false;
          if (g.near[idx] === 1 && g.blocked[idx] !== 0) return false;
        }
      }
      return true;
    }
    function cellPath(g, prev, dst) {
      const out = []; for (let c = dst; c !== -1; c = prev[c]) out.push(c); return out.reverse();
    }
    function smooth(g, cells, allowed) {
      if (cells.length <= 2) return cells;
      const out = [cells[0]]; let i = 0;
      while (i < cells.length - 1) {
        let j = cells.length - 1;
        while (j > i + 1 && !los(g, cells[i], cells[j], allowed)) j--;
        out.push(cells[j]); i = j;
      }
      return out;
    }

    function connKey(f, id) { return f + '|' + id; }
    function isBlocked(blockedSet, f, id) { return blockedSet.has(connKey(f, id)) || blockedSet.has(id); }

    function route(opts) {
      const blockedSet = new Set(opts.blocked || []);
      const to = opts.to, from = opts.from;
      const toF = floorById.get(to.floor), fromF = floorById.get(from.floor);
      if (!toF || !fromF) return { ok: false, reason: 'Unknown floor.' };
      const destIdx = toF.f.stores.findIndex(s => s.id === to.storeId);
      if (destIdx < 0) return { ok: false, reason: 'Destination store not found.' };

      // Start point
      let sx, sy, startStore = -1, startLabel = 'your location';
      if (from.storeId != null) {
        startStore = fromF.f.stores.findIndex(s => s.id === from.storeId);
        if (startStore < 0) return { ok: false, reason: 'Start store not found.' };
        [sx, sy] = centroid(fromF.f.stores[startStore].polygon); startLabel = fromF.f.stores[startStore].name;
      } else if (from.entrance) {
        if (!fromF.f.entrance) return { ok: false, reason: 'No entrance on the start floor.' };
        sx = fromF.f.entrance.x; sy = fromF.f.entrance.y; startLabel = 'the entrance';
      } else { sx = from.x; sy = from.y; }
      const [dx, dy] = centroid(toF.f.stores[destIdx].polygon);
      const destName = toF.f.stores[destIdx].name;

      // Meta nodes
      const nodes = new Map();       // key -> {key, floor(index), id, type, x, y}
      const add = n => nodes.set(n.key, n);
      add({ key: 'S', fi: fromF.i, x: sx, y: sy, special: 'S', allow: startStore >= 0 ? startStore : -1 });
      add({ key: 'D', fi: toF.i, x: dx, y: dy, special: 'D', allow: destIdx });
      const byId = new Map();
      floors.forEach((fl, fi) => fl.connectors.forEach(c => {
        if (isBlocked(blockedSet, fl.id, c.id)) return;
        if (opts.avoidStairs && c.type !== 'lift') return;
        const n = { key: connKey(fl.id, c.id), fi, id: c.id, type: c.type, x: c.x, y: c.y };
        add(n); if (!byId.has(c.id)) byId.set(c.id, []); byId.get(c.id).push(n);
      }));
      const byFloor = floors.map(() => []);
      nodes.forEach(n => byFloor[n.fi].push(n));

      const floods = new Map();      // node key -> {g, allowed, src, dist, prev, cells}
      const nodeCell = new Map();
      function ensureFlood(n) {
        if (floods.has(n.key)) return floods.get(n.key);
        const g = gridOf(floors[n.fi]);
        const allowed = new Set();
        // allowed stores on this floor: start/dest store if they live here
        if (fromF.i === n.fi && startStore >= 0) allowed.add(startStore);
        if (toF.i === n.fi) allowed.add(destIdx);
        const cellFor = m => {
          if (!nodeCell.has(m.key)) {
            let idx;
            if (m.special === 'S' && startStore >= 0) { const [ci, cj] = toCell(g, m.x, m.y); idx = cj * g.nx + ci; }
            else if (m.special === 'D') { const [ci, cj] = toCell(g, m.x, m.y); idx = cj * g.nx + ci; }
            else idx = snap(g, m.x, m.y, allowed);
            nodeCell.set(m.key, idx);
          }
          return nodeCell.get(m.key);
        };
        const src = cellFor(n);
        const targets = byFloor[n.fi].filter(m => m.key !== n.key).map(cellFor).filter(c => c >= 0);
        const res = src >= 0 ? flood(g, src, allowed, targets) : null;
        const out = { g, allowed, src, res, cellFor };
        floods.set(n.key, out); return out;
      }

      // Dijkstra over meta graph
      const dist = new Map([['S', 0]]), prev = new Map(), done = new Set();
      const h = new Heap(); h.push(0, 'S');
      while (h.size) {
        const [d, key] = h.pop();
        if (done.has(key)) continue; done.add(key);
        if (key === 'D') break;
        const n = nodes.get(key), fl = ensureFlood(n);
        const relax = (k, nd, via) => { if (nd < (dist.has(k) ? dist.get(k) : Infinity)) { dist.set(k, nd); prev.set(k, via); h.push(nd, k); } };
        if (fl.res) for (const m of byFloor[n.fi]) {
          if (m.key === key) continue;
          const c = fl.cellFor(m); if (c < 0) continue;
          const dd = fl.res.dist[c]; if (!isFinite(dd)) continue;
          relax(m.key, d + dd * fl.g.cell, { from: key, kind: 'walk' });
        }
        if (n.id && byId.has(n.id)) for (const m of byId.get(n.id)) {
          if (m.key === key) continue;
          const g = gridOf(floors[n.fi]);
          const span = g.cell * GRID_CELLS;
          const lv = Math.abs(m.fi - n.fi);
          relax(m.key, d + lv * span * LEVEL_UNIT * LEVEL_COST[n.type], { from: key, kind: 'vertical' });
        }
      }
      if (!done.has('D') && !dist.has('D')) {
        return { ok: false, reason: opts.avoidStairs ? 'No step-free route found.' : 'No route found (a connector may be blocked).' };
      }

      // Rebuild
      const seq = []; for (let k = 'D'; k; k = prev.has(k) ? prev.get(k).from : null) { seq.push({ key: k, via: prev.get(k) }); if (k === 'S') break; }
      seq.reverse();
      const legs = [], steps = []; let total = 0;
      steps.push({ text: from.storeId != null ? `Start at ${startLabel}` : (from.entrance ? 'Start at the entrance' : 'Start here'), floor: floors[fromF.i].id, type: 'start' });
      for (let q = 1; q < seq.length; q++) {
        const a = nodes.get(seq[q - 1].key), b = nodes.get(seq[q].key), via = seq[q].via;
        if (via.kind === 'walk') {
          const fl = ensureFlood(a), tgt = fl.cellFor(b);
          const cells = smooth(fl.g, cellPath(fl.g, fl.res.prev, tgt), fl.allowed);
          const pts = cells.map(c => cellXY(fl.g, c));
          pts[0] = [a.x, a.y]; if (b.special === 'D' || b.special === 'S') pts[pts.length - 1] = [b.x, b.y];
          let len = 0; for (let t = 1; t < pts.length; t++) len += Math.hypot(pts[t][0] - pts[t - 1][0], pts[t][1] - pts[t - 1][1]);
          total += len;
          legs.push({ floor: floors[a.fi].id, points: pts });
          const label = b.special === 'D' ? destName : `${TYPE_NAME[b.type]} ${b.id.replace(/^[A-Z]+_/, '')}`;
          if (len > 0.01) steps.push({ text: `Walk to ${label}`, floor: floors[a.fi].id, type: 'walk' });
        } else {
          const last = steps[steps.length - 1];
          const fromL = floors[a.fi].label, toL = floors[b.fi].label;
          if (last && last.type === 'vertical' && last.id === a.id) {
            last.toLabel = toL; last.text = `Take the ${TYPE_NAME[a.type].toLowerCase()} from ${last.fromLabel} to ${toL}`; last.toFloor = floors[b.fi].id;
          } else steps.push({ text: `Take the ${TYPE_NAME[a.type].toLowerCase()} from ${fromL} to ${toL}`, floor: floors[a.fi].id, toFloor: floors[b.fi].id, type: 'vertical', id: a.id, fromLabel: fromL, toLabel: toL });
        }
      }
      steps.push({ text: `Arrive at ${destName}`, floor: toF.f.id, type: 'arrive' });
      return { ok: true, length: total, steps, legs };
    }
    return { route, model };
  }
  return { createRouter };
});
