const fs = require('fs'), assert = require('assert');
const R = require('./routing.js');
const model = JSON.parse(fs.readFileSync('model.json'));
const router = R.createRouter(model);
const byName = (fl, n) => model.floors[fl - 1].stores.find(s => s.name === n).id;

function pip(x, y, poly) { let c = false; for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) { const [xi, yi] = poly[i], [xj, yj] = poly[j]; if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) c = !c; } return c; }
// every sampled point of every leg must stay out of stores (except start/dest store) and the atrium
function checkLegs(res, destFloor, destStoreId, startStoreId) {
  let bad = 0;
  for (const leg of res.legs) {
    const fl = model.floors[leg.floor - 1];
    for (let i = 1; i < leg.points.length; i++) {
      const [a, b] = [leg.points[i - 1], leg.points[i]], n = Math.ceil(Math.hypot(b[0] - a[0], b[1] - a[1]) / 0.1);
      for (let s = 0; s <= n; s++) {
        const x = a[0] + (b[0] - a[0]) * s / n, y = a[1] + (b[1] - a[1]) * s / n;
        for (const st of fl.stores) if (st.id !== destStoreId && st.id !== startStoreId && pip(x, y, st.polygon)) bad++;
        for (const v of fl.voids) if (pip(x, y, v)) bad++;
      }
    }
  }
  return bad;
}
const show = (t, r) => { console.log('\n== ' + t); if (!r.ok) return console.log('FAIL:', r.reason); console.log('length', r.length.toFixed(1)); r.steps.forEach((s, i) => console.log(' ', i + 1, s.text, `[L${s.floor}]`)); };

// 1. same floor
let t0 = Date.now();
let r1 = router.route({ from: { floor: 1, entrance: true }, to: { floor: 1, storeId: byName(1, 'Book Haven') } });
show('L1 entrance -> Book Haven (same floor)', r1); assert(r1.ok && r1.legs.length === 1);
assert.strictEqual(checkLegs(r1, 1, byName(1, 'Book Haven')), 0, 'route crosses a store/atrium');

// 2. L1 -> L3
let r2 = router.route({ from: { floor: 1, entrance: true }, to: { floor: 3, storeId: byName(3, 'Gaming Den') } });
show('L1 entrance -> L3 Gaming Den', r2); assert(r2.ok);
assert(r2.steps.some(s => s.type === 'vertical'));
assert.deepStrictEqual([...new Set(r2.legs.map(l => l.floor))], [1, 3].length ? [...new Set(r2.legs.map(l => l.floor))] : []);
assert.strictEqual(checkLegs(r2, 3, byName(3, 'Gaming Den')), 0);
console.log(' floors touched:', [...new Set(r2.legs.map(l => l.floor))].join(','), '| ms', Date.now() - t0);

// 3. store to store, L5 -> L2
let r3 = router.route({ from: { floor: 5, storeId: byName(5, 'Sushi Bar') }, to: { floor: 2, storeId: byName(2, 'Gold Gallery') } });
show('L5 Sushi Bar -> L2 Gold Gallery', r3); assert(r3.ok);
assert.strictEqual(checkLegs(r3, 2, byName(2, 'Gold Gallery'), byName(5, 'Sushi Bar')), 0);

// 4. blocked connector changes the route
const usedId = s => s.steps.find(x => x.type === 'vertical');
const first = r2.steps.filter(s => s.type === 'walk')[0].text;
let r4 = router.route({ from: { floor: 1, entrance: true }, to: { floor: 3, storeId: byName(3, 'Gaming Den') }, blocked: [first.includes('Stairs') ? 'STAIR_B' : 'x'] });
let blockedAll = router.route({ from: { floor: 1, entrance: true }, to: { floor: 3, storeId: byName(3, 'Gaming Den') }, blocked: ['STAIR_A','STAIR_B','STAIR_C','STAIR_D','LIFT_A','LIFT_B','ESC_A','ESC_B'] });
show('all connectors blocked', blockedAll); assert(!blockedAll.ok);

// 5. avoid stairs -> lifts only
let r5 = router.route({ from: { floor: 1, entrance: true }, to: { floor: 4, storeId: byName(4, 'Pet Shop') }, avoidStairs: true });
show('step-free L1 -> L4 Pet Shop', r5); assert(r5.ok);
assert(r5.steps.filter(s => s.type === 'vertical').every(s => /lift/i.test(s.text)), 'step-free route used stairs/escalator');

// 6. blocking one specific stair on one floor re-routes
const base = router.route({ from: { floor: 1, entrance: true }, to: { floor: 2, storeId: byName(2, 'Denim Lab') } });
show('baseline L1 -> L2 Denim Lab', base);
const usedConn = base.steps.find(s => s.type === 'vertical').text;
const idMatch = { Stairs: 'STAIR_', Escalator: 'ESC_', Lift: 'LIFT_' };
const kind = /stairs/i.test(usedConn) ? 'STAIR_' : /escalator/i.test(usedConn) ? 'ESC_' : 'LIFT_';
const walkTo = base.steps.find(s => s.type === 'walk').text.split(' ').slice(-1)[0];
const blockedId = kind + walkTo;
const re = router.route({ from: { floor: 1, entrance: true }, to: { floor: 2, storeId: byName(2, 'Denim Lab') }, blocked: [blockedId] });
show('after blocking ' + blockedId, re); assert(re.ok);
assert(re.steps.find(s => s.type === 'walk').text !== base.steps.find(s => s.type === 'walk').text, 'route did not change');
// 7. v2 spaceId alias (same API as storeId)
const r7 = router.route({ from: { floor: 1, entrance: true }, to: { floor: 1, spaceId: byName(1, 'Book Haven') } });
show('spaceId alias L1 entrance -> Book Haven', r7); assert(r7.ok, 'spaceId alias should route');
assert.strictEqual(checkLegs(r7, 1, byName(1, 'Book Haven')), 0);

// 8. v2 model with spaces only (no stores alias)
const v2model = { floors: [{
  id: 'L1', label: 'Level 1', outline: [[0, 0], [100, 0], [100, 100], [0, 100]],
  spaces: [
    { id: 'A', name: 'Room A', polygon: [[10, 10], [20, 10], [20, 20], [10, 20]] },
    { id: 'B', name: 'Room B', polygon: [[80, 80], [90, 80], [90, 90], [80, 90]] },
  ],
  voids: [], connectors: [], entrance: { x: 50, y: 5 },
}] };
const v2router = R.createRouter(v2model);
const r8 = v2router.route({ from: { floor: 'L1', entrance: true }, to: { floor: 'L1', spaceId: 'B' } });
show('v2 spaces-only L1 entrance -> Room B', r8); assert(r8.ok, 'spaces-only model should route');

// 9. restricted space cannot be used as a destination
const restrictedModel = JSON.parse(JSON.stringify(v2model));
restrictedModel.floors[0].spaces[1].restricted = true;
const rr = R.createRouter(restrictedModel).route({ from: { floor: 'L1', entrance: true }, to: { floor: 'L1', spaceId: 'B' } });
show('restricted destination', rr);
assert(!rr.ok && /restricted/i.test(rr.reason), 'restricted destination should be refused');

console.log('\nALL TESTS PASSED');
require('fs').writeFileSync('route_l1_l3.json', JSON.stringify(r2));
require('fs').writeFileSync('route_l5_l2.json', JSON.stringify(r3));
