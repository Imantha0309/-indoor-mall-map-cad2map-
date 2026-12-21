// Asset library + placement engine tests.
// Run: node tests/test_assets.mjs
import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert';
import { suggestPlacements, pointInRing, distanceToRing, sampleInterior } from '../static/viewer3d/placement.js';

let passed = 0;
const test = (name, fn) => { fn(); passed++; console.log('ok -', name); };

const root = path.resolve(import.meta.dirname, '..');
const assetsDir = path.join(root, 'static', 'assets');
const manifest = JSON.parse(fs.readFileSync(path.join(assetsDir, 'manifest.json'), 'utf8'));

test('manifest documents every asset', () => {
  assert.ok(Array.isArray(manifest.assets) && manifest.assets.length > 0);
  assert.ok(manifest.coordinateConvention);
  for (const a of manifest.assets) {
    for (const k of ['id', 'name', 'category', 'glb', 'defaultDimensions', 'pivot', 'defaultRotation',
                     'scale', 'materials', 'animations', 'license', 'attribution', 'attributionRequired']) {
      assert.ok(k in a, `${a.id} is missing field ${k}`);
    }
  }
});

test('every referenced GLB exists and is binary glTF', () => {
  for (const a of manifest.assets) {
    const file = path.join(assetsDir, a.glb);
    assert.ok(fs.existsSync(file), 'missing ' + a.glb);
    assert.strictEqual(fs.readFileSync(file).subarray(0, 4).toString('ascii'), 'glTF');
  }
});

const square = [[0, 0], [10, 0], [10, 10], [0, 10]];
test('point-in-ring and distance helpers', () => {
  assert.ok(pointInRing([5, 5], square));
  assert.ok(!pointInRing([15, 5], square));
  assert.strictEqual(distanceToRing([5, 5], square), 5);
  const samples = sampleInterior(square, 1, 9);
  assert.ok(samples.length > 0 && samples.every(s => pointInRing([s.x, s.y], square)));
});

test('suggestPlacements uses real room polygons and available assets', () => {
  const floor = { id: 'L1', spaces: [
    { id: 'living1', category: 'Living', polygon: [[0, 0], [20, 0], [20, 12], [0, 12]] },
    { id: 'bed1', category: 'Bedroom', polygon: [[30, 0], [45, 0], [45, 10], [30, 10]] },
    { id: 'restr', category: 'Restricted', restricted: true, polygon: [[50, 0], [55, 0], [55, 5], [50, 5]] },
  ] };
  const available = new Set(['glam_sofa', 'sheen_chair']);
  const a = suggestPlacements(floor, { available });
  const b = suggestPlacements(floor, { available });
  assert.deepStrictEqual(a, b);
  assert.ok(a.length > 0);
  for (const p of a) {
    assert.ok(available.has(p.assetId));
    assert.notStrictEqual(p.spaceId, 'restr');
    const room = floor.spaces.find(s => s.id === p.spaceId);
    assert.ok(pointInRing([p.x, p.y], room.polygon));
  }
  const living = new Set(a.filter(p => p.spaceId === 'living1').map(p => p.assetId));
  assert.ok(living.has('glam_sofa') && living.has('sheen_chair'));
});

console.log(`\nALL ${passed} ASSET TESTS PASSED`);
