// Headless tests for the 3D viewer geometry builders (no WebGL / DOM needed).
// Run: node tests/test_viewer3d.mjs [model.json]
import fs from 'node:fs';
import assert from 'node:assert';
import {
  planToWorld, buildingBounds, floorElevations,
  buildWallGeometryData, buildEstimatedWallGeometryData,
  buildRoomGeometryData, buildFurnitureGeometryData, buildDoorGeometryData, buildWindowGeometryData,
  buildVerticalGeometryData, buildRoofGeometryData,
  inferSpaceCategory, colorForSpace, CATEGORY_COLORS,
  activityPlacements, createPersonFigure, applyPersonPose,
} from '../static/viewer3d.js';

let passed = 0;
const test = (name, fn) => { fn(); passed++; console.log('ok -', name); };

// ---------------------------------------------------------------- synthetic
const square = [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]];
const syntheticFloor = {
  id: 'L1', label: 'Level 1',
  outline: [[-2, -2], [12, -2], [12, 12], [-2, 12]],
  walls: [square],
  spaces: [
    { id: 'a', name: 'Room A', polygon: [[0, 0], [5, 0], [5, 10], [0, 10]] },
    { id: 'b', name: 'Room B', polygon: [[5, 0], [10, 0], [10, 10], [5, 10]] },
  ],
  furniture: [[[1, 1], [2, 1], [2, 2]]],
  doors: [], connectors: [], facilities: [], entrances: [],
};

test('planToWorld maps plan Y to world -Z', () => {
  assert.deepStrictEqual(planToWorld(3, 4), [3, -4]);
});

test('wall geometry is extruded to the requested height', () => {
  const d = buildWallGeometryData(syntheticFloor, { wallHeight: 2, span: 10 });
  assert.ok(d.segmentCount > 0);
  assert.strictEqual(d.positions.length, d.segmentCount * 8 * 3);
  let maxY = -Infinity, minY = Infinity;
  for (let i = 1; i < d.positions.length; i += 3) {
    maxY = Math.max(maxY, d.positions[i]); minY = Math.min(minY, d.positions[i]);
  }
  assert.strictEqual(minY, 0);
  assert.strictEqual(maxY, 2);
  assert.ok(d.indices.length === d.segmentCount * 30); // 5 quads = 10 triangles
});

test('door openings split wall segments', () => {
  const wall = { ...syntheticFloor, walls: [[[0, 0], [10, 0]]], doors: [] };
  const noDoor = buildWallGeometryData(wall, { wallHeight: 1, span: 10 });
  const withDoor = buildWallGeometryData({ ...wall, doors: [[5, 0]] }, { wallHeight: 1, span: 10 });
  assert.strictEqual(noDoor.segmentCount, 1);
  assert.strictEqual(withDoor.segmentCount, 2);
});

test('room surfaces are triangulated per room', () => {
  const d = buildRoomGeometryData(syntheticFloor);
  assert.strictEqual(d.rooms.length, 2);
  assert.strictEqual(d.colors.length, d.positions.length);
  assert.ok(d.indices.length > 0);
});

test('furniture produces merged coloured models', () => {
  const fl = { ...syntheticFloor, furnitureTypes: ['bed', 'chair'] };
  const d = buildFurnitureGeometryData(fl, { span: 10, wallHeight: 2 });
  assert.ok(d.indices.length > 0);
  assert.strictEqual(d.colors.length, d.positions.length);
  assert.strictEqual(d.positions.length % 24, 0); // whole boxes of 8 vertices
});

test('stairs and lift shafts connect consecutive floors', () => {
  const m = { floors: [
    { id: 'L1', connectors: [{ id: 'STAIR_A', type: 'stairs', x: 5, y: 5 }, { id: 'LIFT_A', type: 'lift', x: 9, y: 5 }] },
    { id: 'L2', connectors: [{ id: 'STAIR_A', type: 'stairs', x: 5, y: 5 }, { id: 'LIFT_A', type: 'lift', x: 9, y: 5 }] },
  ] };
  const d = buildVerticalGeometryData(m, [0, 10], { span: 20 });
  assert.ok(d.indices.length > 0);
  let maxY = -Infinity;
  for (let i = 1; i < d.positions.length; i += 3) maxY = Math.max(maxY, d.positions[i]);
  assert.ok(maxY > 10); // lift shaft reaches the upper floor
});

test('roof slab is generated from the floor outline', () => {
  const d = buildRoofGeometryData(syntheticFloor);
  assert.ok(d.indices.length > 0);
  assert.strictEqual(d.positions.length % 3, 0);
});

test('activity placements include seated and standing people', () => {
  const fl = {
    id: 'L1',
    furniture: [[[0, 0], [2, 0], [2, 1], [0, 1]]],
    furnitureTypes: ['sofa'],
    spaces: [{ id: 'k', name: 'KITCHEN', polygon: [[5, 5], [8, 5], [8, 8], [5, 8]] }],
  };
  const pl = activityPlacements(fl, { span: 10 });
  assert.ok(pl.some(p => p.kind === 'sit'));
  assert.ok(pl.some(p => p.kind === 'stand'));
});

test('person figures articulate', () => {
  const person = createPersonFigure(2, { pose: 'stand' });
  assert.ok(person.group.children.length >= 6);
  applyPersonPose(person, 'sit');
  assert.ok(Math.abs(person.legL.hip.rotation.x + Math.PI / 2) < 1e-9);
  applyPersonPose(person, 'walk', 0.2);
  assert.notStrictEqual(person.legL.hip.rotation.x, person.legR.hip.rotation.x);
});

test('door assemblies expose animatable leaves', () => {
  const fl = { doors: [[5, 0]], doorTypes: ['single'], walls: [[[0, 0], [10, 0]]] };
  const d = buildDoorGeometryData(fl, { wallHeight: 2, span: 10, includeLeaves: false });
  assert.strictEqual(d.doors.length, 1);
  assert.strictEqual(d.doors[0].type, 'swing');
  assert.ok(Array.isArray(d.doors[0].hinge));
  const d2 = buildDoorGeometryData({ ...fl, doorTypes: ['double'] }, { wallHeight: 2, span: 10, includeLeaves: false });
  assert.strictEqual(d2.doors.length, 2);
  const d3 = buildDoorGeometryData({ ...fl, doorTypes: ['sliding'] }, { wallHeight: 2, span: 10, includeLeaves: false });
  assert.strictEqual(d3.doors[0].type, 'sliding');
});

test('window openings split walls into sill and lintel', () => {
  const wall = { ...syntheticFloor, walls: [[[0, 0], [10, 0]]], doors: [], windows: [[[5, -1], [5, 1]]] };
  const plain = buildWallGeometryData({ ...wall, windows: [] }, { wallHeight: 2, span: 10 });
  const withWin = buildWallGeometryData(wall, { wallHeight: 2, span: 10 });
  assert.strictEqual(plain.segmentCount, 1);
  assert.strictEqual(withWin.segmentCount, 4); // left solid, sill, lintel, right solid
  let hasSill = false, hasLintel = false;
  for (let i = 1; i < withWin.positions.length; i += 3) {
    const y = withWin.positions[i];
    if (Math.abs(y - 2 * 0.32) < 1e-6) hasSill = true;
    if (Math.abs(y - 2 * 0.82) < 1e-6) hasLintel = true;
  }
  assert.ok(hasSill && hasLintel);
});

test('window frames and glass are generated', () => {
  const d = buildWindowGeometryData({ windows: [[[5, -1], [5, 1]]], walls: [[[0, 0], [10, 0]]] }, { wallHeight: 2, span: 10 });
  assert.ok(d.frame.indices.length > 0);
  assert.ok(d.glass.indices.length > 0);
});

test('kitchen and restricted categories are recognised', () => {
  assert.strictEqual(inferSpaceCategory({ name: 'KITCHEN' }), 'kitchen');
  assert.strictEqual(inferSpaceCategory({ category: 'Restricted' }), 'restricted');
});

test('estimated walls come from room boundaries when no wall geometry exists', () => {
  const d = buildEstimatedWallGeometryData(syntheticFloor, { wallHeight: 2, span: 10 });
  assert.strictEqual(d.estimated, true);
  assert.ok(d.segmentCount >= 6); // two rectangles, 3 edges each (open rings)
});

test('floor elevations stack floors and explode on demand', () => {
  const model = { floors: [{ id: 'L1' }, { id: 'L2' }, { id: 'L3' }] };
  assert.deepStrictEqual(floorElevations(model, { floorGap: 10 }), [0, 10, 20]);
  assert.deepStrictEqual(floorElevations(model, { floorGap: 10, exploded: true }), [0, 18, 36]);
});

test('space categories are inferred from names and categories', () => {
  assert.strictEqual(inferSpaceCategory({ name: 'BED ROOM 10x11' }), 'bedroom');
  assert.strictEqual(inferSpaceCategory({ name: 'BATH 7x4' }), 'bathroom');
  assert.strictEqual(inferSpaceCategory({ category: 'Office' }), 'office');
  assert.strictEqual(inferSpaceCategory({ name: 'CORRIDOR A' }), 'corridor');
  assert.strictEqual(inferSpaceCategory({ name: 'LIFT A' }), 'facility');
  assert.strictEqual(inferSpaceCategory({ name: '' }), 'unassigned');
});

test('room colours follow category, override and legacy defaults', () => {
  assert.strictEqual(colorForSpace({ name: 'BED ROOM' }), CATEGORY_COLORS.bedroom);
  assert.strictEqual(colorForSpace({ name: 'BATH' }), CATEGORY_COLORS.bathroom);
  assert.strictEqual(colorForSpace({ name: 'BED ROOM', color: '#123456' }), '#123456');
  assert.strictEqual(colorForSpace({ name: 'BED ROOM', color: '#E6DEFA' }), CATEGORY_COLORS.bedroom);
  assert.strictEqual(colorForSpace({ name: 'BED ROOM' }, { bedroom: '#000001' }), '#000001');
});

test('room surfaces use category colours', () => {
  const fl = { id: 'L1', spaces: [
    { id: 'a', name: 'BED ROOM', polygon: [[0, 0], [4, 0], [4, 4], [0, 4]] },
    { id: 'b', name: 'BATH', polygon: [[4, 0], [8, 0], [8, 4], [4, 4]] },
  ] };
  const d = buildRoomGeometryData(fl);
  assert.deepStrictEqual(d.rooms.map(r => r.category), ['bedroom', 'bathroom']);
  assert.notDeepStrictEqual(d.colors.slice(0, 3), d.colors.slice(12, 15));
});

test('door frames are generated at door points', () => {
  const d = buildDoorGeometryData({ doors: [[5, 0]], walls: [[[0, 0], [10, 0]]] }, { wallHeight: 1, span: 10 });
  assert.ok(d.indices.length > 0);
  assert.strictEqual(d.positions.length % 24, 0); // every box contributes 8 vertices
});

// --------------------------------------------------------------- real model
const modelPath = process.argv[2] || (process.env.TEMP ? process.env.TEMP + '/hospital_model.json' : '');
if (modelPath && fs.existsSync(modelPath)) {
  const model = JSON.parse(fs.readFileSync(modelPath, 'utf8'));
  const floor = model.floors[0];
  const spaces = floor.spaces || floor.stores || [];
  console.log(`\nReal model: ${modelPath} (${model.floors.length} floor(s), ${spaces.length} spaces, ${(floor.walls || []).length} wall lines)`);

  test('real model bounds are finite', () => {
    const b = buildingBounds(model);
    assert.ok(b && Number.isFinite(b.w) && b.w > 0 && Number.isFinite(b.h) && b.h > 0);
  });

  test('real walls (or estimated ones) extrude from the drawing', () => {
    if ((floor.walls || []).length) {
      const d = buildWallGeometryData(floor, { wallHeight: 2, span: 50 });
      assert.ok(d.segmentCount > 100, `expected many wall segments, got ${d.segmentCount}`);
    } else {
      const d = buildEstimatedWallGeometryData(floor, { wallHeight: 2, span: 50 });
      assert.strictEqual(d.estimated, true);
      assert.ok(d.segmentCount > 0);
    }
  });

  test('real rooms match spaces', () => {
    const d = buildRoomGeometryData(floor);
    assert.strictEqual(d.rooms.length, spaces.filter(s => (s.polygon || []).length >= 3).length);
    assert.ok(d.indices.length > 0);
  });

  test('real furniture is separate geometry', () => {
    const d = buildFurnitureGeometryData(floor, { span: 50 });
    assert.ok(d.indices.length >= 0);
    if ((floor.furniture || []).length) assert.ok(d.indices.length > 0);
  });
} else {
  console.log('\n(no real model JSON found - skipping real-data checks)');
}

console.log(`\nALL ${passed} 3D GEOMETRY TESTS PASSED`);
