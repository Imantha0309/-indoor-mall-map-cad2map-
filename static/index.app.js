(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const mapEl = $('map');

  const state = {
    mode: 'indoor', // 'indoor' | 'epsg'
    map: null,
    base: null,
    street: null,
    satellite: null,
    data: null,
    fileName: 'drawing',
    layerGroups: {},     // layerName -> L.LayerGroup
    layerMeta: {},       // layerName -> {visible, tag}
    featureItems: [],    // {id, feature, layer, leafletLayer}
    selectedFeatureId: null,
    nextId: 1,
    floorName: 'L1',
    labels: [],
    scalePickPoints: [],
    drawingMode: null,   // 'storePolygon' | 'facilityPoint' | null
    drawPoints: [],
    tempDrawLayer: null,
    stagedFloors: loadStagedFloors(), // [{floor, features:[...], sourceFile}]
    previewOriginalKinds: new Map(),
    dirtyConverted: false,
    dirtyStaged: false,
    projectId: null,
    projectName: '',
    saveTimer: null,
    lastSavedAt: null,
    projectStoreLayers: [],
    projectWallLayers: [],
    imageOverlay: null,
  };

  function loadStagedFloors() {
    // Geometry is stored on the server, never in localStorage (~5 MB quota).
    try { localStorage.removeItem('cad2map_staged_floors'); } catch {}
    return [];
  }
  function saveStagedFloors() {
    // Keep lightweight metadata only; full staged floors live in memory and on the server.
    try {
      const meta = (state.stagedFloors || []).map(f => ({
        floor: f.floor,
        sourceFile: f.sourceFile || '',
        featureCount: Array.isArray(f.features) ? f.features.length : 0,
      }));
      localStorage.setItem('cad2map_staged_floors_meta', JSON.stringify(meta));
    } catch {}
  }

  // -------------------- PROJECT PERSISTENCE --------------------
  function setProjectStatus(msg) {
    const el = document.getElementById('projectStatus');
    if (el) el.textContent = msg;
  }
  function setProject(projectId, name) {
    state.projectId = projectId || null;
    state.projectName = name || '';
    const inp = document.getElementById('projectName');
    if (inp && name) inp.value = name;
    if (state.projectId) {
      try { localStorage.setItem('cad2map_last_project_id', state.projectId); } catch {}
    }
  }
  function getProjectName() {
    const inp = document.getElementById('projectName');
    return (inp && inp.value.trim()) || state.projectName || state.fileName || 'Untitled project';
  }
  function scheduleAutoSave(reason, options = {}) {
    if (!state.projectId) return;
    if (options.includeConverted) state.dirtyConverted = true;
    if (options.includeStaged) state.dirtyStaged = true;
    clearTimeout(state.saveTimer);
    setProjectStatus(`Unsaved changes (${reason})...`);
    state.saveTimer = setTimeout(() => saveProjectState(reason), 1000);
  }
  async function saveProjectState(reason, options = {}) {
    if (!state.projectId) return;
    const includeConverted = Boolean(options.includeConverted || state.dirtyConverted);
    const includeStaged = Boolean(options.includeStaged || state.dirtyStaged);
    try {
      const payload = {
        name: getProjectName(),
        floor: $('floorName').value.trim() || state.floorName || 'L1',
        placement: {
          unitScale: parseFloat($('scale').value) || 1,
          offsetX: parseFloat($('ox').value) || 0,
          offsetY: parseFloat($('oy').value) || 0,
          rotationDeg: parseFloat($('rotation').value) || 0,
          epsg: state.mode === 'epsg' ? ($('epsg').value ? parseInt($('epsg').value,10) : null) : null,
          coordinateMode: state.mode
        },
        lastView: 'review'
      };
      if (includeStaged) payload.stagedFloors = state.stagedFloors;
      if (includeConverted && state.data) payload.converted = state.data;
      const r = await fetch(`/api/projects/${encodeURIComponent(state.projectId)}`, {
        method: 'PUT', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload)
      });
      const j = await r.json().catch(()=> ({}));
      if (!r.ok) throw new Error(j.detail || 'Save failed');
      if (includeConverted) state.dirtyConverted = false;
      if (includeStaged) state.dirtyStaged = false;
      state.lastSavedAt = new Date();
      setProjectStatus(`Saved ${state.lastSavedAt.toLocaleTimeString()} (${reason || 'auto'})`);
      try {
        localStorage.setItem('cad2map_last_project_state', JSON.stringify({projectId: state.projectId, name: getProjectName(), savedAt: state.lastSavedAt.toISOString()}));
      } catch {}
    } catch (err) {
      console.warn(err);
      setProjectStatus('Save failed: ' + (err.message || err));
    }
  }
  async function saveProjectSnapshot() {
    if (!state.projectId) { setStatus('No project to save yet. Convert a file first.', true); return; }
    await saveProjectState('manual save');
    try {
      const r = await fetch(`/api/projects/${encodeURIComponent(state.projectId)}/snapshot`, {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ name: getProjectName() })
      });
      const j = await r.json().catch(()=> ({}));
      if (!r.ok) throw new Error(j.detail || 'Snapshot failed');
      setProjectStatus(`Snapshot saved: ${j.name}`);
      setStatus('Project snapshot saved.');
    } catch (err) { setStatus('Snapshot failed: ' + err.message, true); }
  }
  async function loadProjectsList() {
    const box = document.getElementById('projectsList');
    if (!box) return;
    box.style.display = box.style.display === 'none' ? 'block' : 'none';
    if (box.style.display === 'none') return;
    box.innerHTML = '<div class="muted">Loading...</div>';
    try {
      const r = await fetch('/api/projects');
      const j = await r.json();
      const items = j.projects || [];
      if (!items.length) { box.innerHTML = '<div class="muted">No saved projects yet.</div>'; return; }
      box.innerHTML = items.map(p => `
        <div class="floor-item" style="margin-bottom:6px">
          <div style="min-width:0">
            <strong style="display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(p.name || p.id)}</strong>
            <span class="muted">${esc(p.floor || '')} ${esc(p.sourceFile || '')} · ${esc((p.updatedAt||'').replace('T',' ').slice(0,16))}</span>
          </div>
          <button class="small" data-open-project="${esc(p.id)}">Open</button>
        </div>`).join('');
      box.querySelectorAll('[data-open-project]').forEach(btn => btn.addEventListener('click', () => openProject(btn.getAttribute('data-open-project'))));
    } catch (err) { box.innerHTML = '<div class="muted">Could not load projects.</div>'; }
  }
  async function openProject(projectId) {
    if (!projectId) return;
    setStatus('Loading project...');
    try {
      const [mr, cr] = await Promise.all([
        fetch(`/api/projects/${encodeURIComponent(projectId)}`),
        fetch(`/api/projects/${encodeURIComponent(projectId)}/converted.geojson`)
      ]);
      const mj = await mr.json().catch(()=> ({}));
      const cj = await cr.json().catch(()=> ({}));
      if (!mr.ok) throw new Error(mj.detail || 'Project not found');
      if (!cr.ok) throw new Error(cj.detail || 'Converted data not found');
      const manifest = mj.project || {};
      state.projectId = projectId;
      state.projectName = manifest.name || '';
      state.previewOriginalKinds = new Map();
      state.dirtyConverted = false;
      state.dirtyStaged = false;
      try { localStorage.setItem('cad2map_last_project_id', projectId); } catch {}
      $('projectName').value = manifest.name || '';
      state.floorName = manifest.floor || 'L1';
      $('floorName').value = state.floorName;
      const pl = manifest.placement || {};
      state.mode = pl.coordinateMode || manifest.coordinateMode || 'indoor';
      $('scale').value = pl.unitScale ?? 1;
      $('ox').value = pl.offsetX ?? 0;
      $('oy').value = pl.offsetY ?? 0;
      $('rotation').value = pl.rotationDeg ?? 0;
      if (pl.epsg) $('epsg').value = pl.epsg;
      const rawStaged = Array.isArray(manifest.stagedFloors) ? manifest.stagedFloors : [];
      state.stagedFloors = await Promise.all(rawStaged.map(async (sf) => {
        if (Array.isArray(sf.features)) return sf;
        if (sf.file && typeof sf.file === 'string' && sf.file.startsWith('floors/')) {
          try {
            const fname = sf.file.split('/').pop();
            const fr = await fetch(`/api/projects/${encodeURIComponent(projectId)}/floors/${encodeURIComponent(fname)}`);
            if (fr.ok) {
              const fj = await fr.json();
              return { ...sf, features: Array.isArray(fj.features) ? fj.features : [] };
            }
          } catch {}
        }
        return { ...sf, features: [] };
      }));
      state.projectStoreLayers = manifest.storeLayerNames || [];
      state.projectWallLayers = manifest.wallLayerNames || [];
      saveStagedFloors();
      renderFloorList();
      setMode(state.mode);
      state.data = cj;
      state.fileName = (manifest.sourceFile || 'drawing').replace(/\.[^.]+$/, '');
      (state.data.features || []).forEach(f => {
        f.properties = f.properties || {};
        f.properties._kind = f.properties._kind || 'ignore';
        f.properties._floor = f.properties._floor || state.floorName;
      });
      syncLayerMetaFromFeatures(state.data);
      render(state.data);
      const storesFound = (state.data.features || []).filter(f => (f.properties||{})._kind === 'store').length;
      if (storesFound === 0) showStoreLayerPicker();
      else { const picker = document.getElementById('storePicker'); if (picker) picker.style.display = 'none'; }
      setProjectStatus(`Loaded project: ${manifest.name || projectId}`);
      setStatus(storesFound > 0 ? `Project loaded (${storesFound} spaces found).` : `Project loaded (0 spaces found). Select space layer(s).`);
      const params = new URLSearchParams(location.search);
      if (params.get('review') !== '1' && manifest.lastView === 'directory') {
        // stay in review if explicitly asked; otherwise user came here intentionally
      }
    } catch (err) {
      setStatus('Could not load project: ' + err.message, true);
    }
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }
  function setStatus(msg, isErr) {
    const el = $('status'); el.textContent = msg || ''; el.className = 'status' + (isErr ? ' err' : '');
  }
  function uid(prefix='f') { return prefix + '_' + (state.nextId++); }

  // -------------------- MAP --------------------
  function destroyMap() {
    if (state.map) { state.map.remove(); state.map = null; }
    state.layerGroups = {}; state.labels = []; state.featureItems = []; state.selectedFeatureId = null;
  }

  function initMap() {
    destroyMap();
    if (state.mode === 'epsg') {
      state.map = L.map(mapEl, { zoomControl: true, renderer: L.canvas() }).setView([7.8731, 80.7718], 7);
      state.street = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 22, attribution: '&copy; OpenStreetMap contributors'
      });
      state.satellite = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
        maxZoom: 22, attribution: 'Tiles &copy; Esri'
      });
      state.street.addTo(state.map);
      L.control.layers({ 'Street': state.street, 'Satellite': state.satellite }, null, { position: 'topright' }).addTo(state.map);
    } else {
      state.map = L.map(mapEl, { zoomControl: true, crs: L.CRS.Simple, minZoom: -5, maxZoom: 10, renderer: L.canvas() });
      state.base = L.rectangle([[-100000,-100000],[100000,100000]], {color:'#000', weight:0, fillColor:'#f7f4ec', fillOpacity:1, interactive:false}).addTo(state.map);
      // faint grid
      state.gridLayer = L.layerGroup().addTo(state.map);
      state.map.setView([0, 0], 0);
    }
    state.map.on('zoomend', () => state.labels.forEach(styleLabel));
    state.map.on('click', onMapClick);
    state.map.on('popupopen', (ev) => {
      const el = ev.popup && ev.popup.getElement && ev.popup.getElement();
      if (!el) return;
      const btn = el.querySelector('[data-select-fid]');
      if (btn) btn.addEventListener('click', () => selectFeature(btn.getAttribute('data-select-fid')));
    });
    bindMapDblClick();
  }

  function toLatLng(x, y) {
    // indoor planar coords: use [y,x] for CRS.Simple; for EPSG coords are already [lat,lng] via geojson
    if (state.mode === 'indoor') return [y, x];
    return [y, x]; // geojson coords passed as [lon,lat] -> leaflet uses [lat,lon]
  }
  function latLngToXY(latlng) {
    if (state.mode === 'indoor') return { x: latlng.lng, y: latlng.lat };
    return { x: latlng.lng, y: latlng.lat };
  }

  function clearTempDraw() {
    state.drawPoints = [];
    if (state.tempDrawLayer) { state.map.removeLayer(state.tempDrawLayer); state.tempDrawLayer = null; }
  }

  function onMapClick(e) {
    if (state.drawingMode === 'storePolygon') {
      state.drawPoints.push([e.latlng.lng, e.latlng.lat]); // store as x,y
      drawTempPolygon();
      $('toolHint').textContent = `Drawing store polygon: ${state.drawPoints.length} points. Double-click to finish, Esc to cancel.`;
      return;
    }
    if (state.drawingMode === 'facilityPoint') {
      const x = e.latlng.lng, y = e.latlng.lat;
      addManualFacility(x, y);
      return;
    }
    if (state.scalePickPoints.length >= 0 && state.scalePickActive) {
      handleScalePick(e);
      return;
    }
    // click on empty map deselects
    // (feature click stops propagation)
  }

  function drawTempPolygon() {
    if (state.tempDrawLayer) { state.map.removeLayer(state.tempDrawLayer); state.tempDrawLayer = null; }
    if (state.drawPoints.length === 0) return;
    const latlngs = state.drawPoints.map(p => toLatLng(p[0], p[1]));
    state.tempDrawLayer = L.polyline(latlngs, { color:'#2F80ED', weight:2, dashArray:'6 4' }).addTo(state.map);
  }

  // -------------------- RENDERING --------------------
  function styleLabel(m) {
    const el = m.getElement(); if (!el) return;
    const span = el.firstChild; if (!span) return;
    if (state.mode === 'indoor') {
      // fixed-ish size in indoor mode
      const z = state.map.getZoom();
      const px = (m._hm || 2) * Math.pow(2, z) * 0.8;
      if (px < 6) { span.style.display = 'none'; return; }
      span.style.display = ''; span.textContent = m._txt; span.style.fontSize = Math.min(px, 60) + 'px';
      return;
    }
    const lat = m.getLatLng().lat;
    const mpp = 156543.03392 * Math.cos(lat * Math.PI / 180) / Math.pow(2, state.map.getZoom());
    const px = (m._hm || 2) / mpp;
    if (px < 6) { span.style.display = 'none'; return; }
    span.style.display = ''; span.textContent = m._txt; span.style.fontSize = Math.min(px, 60) + 'px';
  }

  function popupHtml(p, fid) {
    const rows = [['Layer', p.layer], ['Type', p.type], ['Kind', p._kind || 'ignore']];
    if (p.name) rows.push(['Name', p.name]);
    if (p.unitCode) rows.push(['Unit', p.unitCode]);
    if (p.text) rows.push(['Text', p.text]);
    if (p.source_block) rows.push(['Block', p.source_block]);
    if (p.closed) rows.push(['Closed', 'yes']);
    return '<table>' + rows.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join('') + '</table>' +
      `<div style="margin-top:6px"><button type="button" data-select-fid="${esc(fid)}" style="font-size:12px;padding:4px 8px">Edit/tag</button></div>`;
  }

  function geomToLatLngs(geometry) {
    if (geometry.type === 'Point') {
      const [x,y] = geometry.coordinates; return toLatLng(x,y);
    }
    if (geometry.type === 'LineString') {
      return geometry.coordinates.map(([x,y]) => toLatLng(x,y));
    }
    if (geometry.type === 'Polygon') {
      return geometry.coordinates.map(ring => ring.map(([x,y]) => toLatLng(x,y)));
    }
    return null;
  }

  function featureStyle(f) {
    const p = f.properties || {};
    const kind = p._kind || 'ignore';
    const base = p.color || '#3388ff';
    let color = base, weight = 1.5, fillOpacity = 0.15, dashArray = null;
    if (kind === 'store') { color = '#4B3FA8'; fillOpacity = 0.35; weight = 2; }
    if (kind === 'store' && p.needsReview) { color = '#D97706'; dashArray = '6 4'; }
    if (p.spaceCandidate) { color = '#D97706'; fillOpacity = 0.12; weight = 1.5; dashArray = '6 4'; }
    else if (kind === 'walkway') { color = '#d6a85a'; fillOpacity = 0.12; weight = 1.5; }
    else if (kind === 'facility') { color = '#1E6FD9'; fillOpacity = 0.35; weight = 2; }
    else if (kind === 'ignore') { color = base; fillOpacity = f.geometry.type === 'Polygon' ? 0.08 : 0; weight = 1.2; dashArray = f.geometry.type === 'LineString' ? null : null; }
    if (state.selectedFeatureId && p._fid === state.selectedFeatureId) { color = '#2F80ED'; weight = 3; fillOpacity = Math.max(fillOpacity, 0.25); }
    return { color, weight, fillColor: color, fillOpacity: f.geometry.type === 'Polygon' ? fillOpacity : 0, dashArray };
  }

  function pointStyle(f) {
    const p = f.properties || {};
    const kind = p._kind || 'ignore';
    let color = p.color || '#3388ff';
    if (kind === 'facility') color = '#1E6FD9';
    if (kind === 'store') color = '#4B3FA8';
    if (p._fid === state.selectedFeatureId) color = '#2F80ED';
    return { radius: 5, color, weight: 1.5, fillColor: color, fillOpacity: 0.9 };
  }

  function render(fc) {
    // clear
    Object.values(state.layerGroups).forEach(g => state.map.removeLayer(g));
    state.layerGroups = {}; state.labels = []; state.featureItems = [];
    if (state.gridLayer) { state.gridLayer.clearLayers(); }

    fc.cad.layers.forEach(l => {
      state.layerGroups[l.name] = L.layerGroup().addTo(state.map);
      if (!state.layerMeta[l.name]) state.layerMeta[l.name] = { visible: true, tag: 'ignore' };
      state.layerMeta[l.name].visible = true;
    });

    for (const f of fc.features) {
      const p = f.properties || {};
      if (!p._fid) p._fid = uid('cad');
      if (!p._kind) p._kind = 'ignore';
      if (!p._floor) p._floor = state.floorName;

      const layer = p.layer || '0';
      let item;
      if (f.geometry.type === 'Point') {
        const [x,y] = f.geometry.coordinates;
        if (p.text) {
          item = L.marker(toLatLng(x,y), { icon: L.divIcon({ className: 'cad-text', html: '<span></span>', iconSize: [0,0] }) });
          item._hm = p.height_m || p.height_out || p.height || 2;
          item._txt = p.text;
          item.on('add', () => styleLabel(item));
          state.labels.push(item);
        } else {
          item = L.circleMarker(toLatLng(x,y), pointStyle(f));
        }
      } else {
        item = L.geoJSON(f, { style: () => featureStyle(f) });
      }

      item.on('click', (ev) => { L.DomEvent.stopPropagation(ev); selectFeature(p._fid); });
      item.bindPopup(() => popupHtml(p, p._fid));

      const group = state.layerGroups[layer] || state.layerGroups[Object.keys(state.layerGroups)[0]];
      if (group) group.addLayer(item);
      state.featureItems.push({ id: p._fid, feature: f, layer, leafletLayer: item });
    }

    fitToDataBounds();
    buildLayerList(fc);
    $('results').hidden = false;
    refreshFeaturePanel();
  }

  function fitToDataBounds() {
    if (!state.data || !state.data.cad || !state.data.cad.bounds) return;
    const [minx, miny, maxx, maxy] = state.data.cad.bounds;
    if (!isFinite(minx) || !isFinite(miny) || !isFinite(maxx) || !isFinite(maxy)) return;
    if (state.mode === 'indoor') {
      const b = L.latLngBounds(toLatLng(minx,miny), toLatLng(maxx,maxy));
      state.map.fitBounds(b.pad(0.08));
    } else {
      const b = L.latLngBounds([miny, minx], [maxy, maxx]); // lat,lng
      state.map.fitBounds(b.pad(0.08));
    }
  }

  function refreshStyles() {
    for (const it of state.featureItems) {
      const f = it.feature;
      if (f.geometry.type === 'Point' && !f.properties.text) {
        if (it.leafletLayer.setStyle) it.leafletLayer.setStyle(pointStyle(f));
      } else if (it.leafletLayer.setStyle) {
        it.leafletLayer.setStyle(featureStyle(f));
      } else if (it.leafletLayer.eachLayer) {
        it.leafletLayer.eachLayer(l => l.setStyle && l.setStyle(featureStyle(f)));
      }
      // refresh popup content
      if (it.leafletLayer.bindPopup) {
        it.leafletLayer.bindPopup(() => popupHtml(f.properties, f.properties._fid));
      }
    }
  }


  // -------------------- LAYERS / TAGGING --------------------
  function pointInPoly(pt, ring) {
    let inside = false;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const xi = ring[i][0], yi = ring[i][1];
      const xj = ring[j][0], yj = ring[j][1];
      const intersect = ((yi > pt[1]) !== (yj > pt[1])) && (pt[0] < (xj - xi) * (pt[1] - yi) / ((yj - yi) || 1e-12) + xi);
      if (intersect) inside = !inside;
    }
    return inside;
  }

  function updateFacilityOverlapWarnings() {
    const box = document.getElementById('layerWarnings');
    if (!box || !state.data) return;
    const stores = (state.data.features || []).filter(f => {
      const p = f.properties || {};
      return (p._kind === 'store' || p.kind === 'store') && f.geometry && f.geometry.type === 'Polygon';
    });
    const facilities = (state.data.features || []).filter(f => {
      const p = f.properties || {};
      return (p._kind === 'facility' || p.kind === 'facility') && f.geometry && f.geometry.type === 'Point';
    });
    const warnings = [];
    facilities.forEach(f => {
      const p = f.properties || {};
      const pt = f.geometry.coordinates;
      const floor = p._floor || p.floor || '';
      for (const s of stores) {
        const sp = s.properties || {};
        const sFloor = sp._floor || sp.floor || '';
        if (floor && sFloor && floor !== sFloor) continue;
        const ring = (s.geometry.coordinates || [])[0] || [];
        if (ring.length && pointInPoly(pt, ring)) {
          const name = p.label || p.name || p.block_name || p.source_block || 'Facility';
          const storeName = sp.name || sp.unitCode || sp.layer || 'store polygon';
          warnings.push(`${name} overlaps store polygon (${storeName}${sFloor ? ', ' + sFloor : ''}).`);
          break;
        }
      }
    });
    if (warnings.length) {
      box.style.display = 'block';
      box.textContent = 'Warning: ' + warnings.slice(0, 6).join(' ');
      if (warnings.length > 6) box.textContent += ` (+${warnings.length - 6} more)`;
    } else {
      box.style.display = 'none';
      box.textContent = '';
    }
  }

  function syncLayerMetaFromFeatures(fc) {
    const counts = {};
    for (const f of (fc && fc.features) || []) {
      const p = f.properties || {};
      const layer = p.layer || '0';
      const kind = p._kind || 'ignore';
      if (kind === 'ignore' || kind === 'wall') continue;
      counts[layer] = counts[layer] || {};
      counts[layer][kind] = (counts[layer][kind] || 0) + 1;
    }
    state.layerMeta = {};
    const layers = (fc && fc.cad && fc.cad.layers) || [];
    for (const l of layers) {
      const c = counts[l.name];
      let tag = 'ignore';
      if (c) {
        const best = Object.entries(c).sort((a, b) => b[1] - a[1])[0];
        if (best && (best[0] === 'store' || best[0] === 'facility' || best[0] === 'walkway')) tag = best[0];
      }
      state.layerMeta[l.name] = { visible: true, tag };
    }
  }

  function buildLayerList(fc) {
    const box = $('layers');
    box.innerHTML = '';
    fc.cad.layers.forEach(l => {
      const meta = state.layerMeta[l.name] || (state.layerMeta[l.name] = { visible: true, tag: 'ignore' });
      const row = document.createElement('div');
      row.className = 'layer';
      row.innerHTML = `
        <input type="checkbox" ${meta.visible ? 'checked' : ''} data-layer-vis="${esc(l.name)}">
        <span class="swatch" style="background:${esc(l.color)}"></span>
        <span class="layer-name" title="${esc(l.name)}">${esc(l.name)}</span>
        <span class="count">${l.count}</span>
        <select data-layer-tag="${esc(l.name)}">
          <option value="ignore">Ignore</option>
          <option value="store">Store</option>
          <option value="walkway">Walkway</option>
          <option value="facility">Facility</option>
        </select>`;
      const vis = row.querySelector('[data-layer-vis]');
      vis.addEventListener('change', ev => toggleLayer(l.name, ev.target.checked));
      const sel = row.querySelector('[data-layer-tag]');
      sel.value = meta.tag || 'ignore';
      sel.addEventListener('change', ev => { meta.tag = ev.target.value; applyLayerTag(l.name, ev.target.value); });
      box.appendChild(row);
    });
    updateFacilityOverlapWarnings();
  }

  function toggleLayer(name, on) {
    const g = state.layerGroups[name]; if (!g) return;
    const meta = state.layerMeta[name] || (state.layerMeta[name] = {visible:true, tag:'ignore'});
    meta.visible = on;
    if (on) g.addTo(state.map); else state.map.removeLayer(g);
  }

  function setAllLayers(on) {
    document.querySelectorAll('#layers input[type=checkbox]').forEach(cb => { cb.checked = on; });
    Object.keys(state.layerGroups).forEach(n => toggleLayer(n, on));
  }

  function applyLayerTag(layerName, kind) {
    for (const it of state.featureItems) {
      if (it.layer !== layerName) continue;
      const p = it.feature.properties;
      p._kind = kind;
      if (kind === 'store' || kind === 'facility') p.kind = kind; else delete p.kind;
      p._floor = p._floor || state.floorName;
      if (kind === 'store') {
        p.category = p.category || guessCategoryFromLayer(layerName);
        p.iconType = p.iconType || guessIconFromCategory(p.category);
        p.name = p.name || '';
        p.unitCode = p.unitCode || '';
      }
      if (kind === 'facility') {
        p._facilityType = p._facilityType || guessFacilityType(p);
        p.facilityType = p._facilityType;
        p.label = p.label || facilityLabel(p._facilityType);
      }
    }
    refreshStyles();
    refreshFeaturePanel();
    updateFacilityOverlapWarnings();
    setStatus(`Tagged layer "${layerName}" as ${kind}.`);
    scheduleAutoSave('layer tag', { includeConverted: true });
  }

  function guessCategoryFromLayer(name) {
    const n = (name || '').toLowerCase();
    if (n.includes('food') || n.includes('rest') || n.includes('cafe')) return 'Food';
    if (n.includes('tech')) return 'Tech';
    if (n.includes('beauty')) return 'Beauty';
    if (n.includes('kid')) return 'Kids';
    if (n.includes('service')) return 'Services';
    return 'Other';
  }
  function guessIconFromCategory(cat) {
    const m = { Fashion:'fashion', Tech:'tech', Beauty:'beauty', Food:'food', Kids:'kids', Lifestyle:'lifestyle', Services:'services', Other:'lifestyle' };
    return m[cat] || 'lifestyle';
  }
  function guessFacilityType(p) {
    const s = `${p.source_block || ''} ${p.layer || ''} ${p.text || ''}`.toLowerCase();
    if (s.includes('wc') || s.includes('toilet') || s.includes('restroom') || s.includes('wash')) return 'restroom';
    if (s.includes('stair')) return 'stairs';
    if (s.includes('lift') || s.includes('elev')) return 'elevator';
    if (s.includes('esc')) return 'escalator';
    return 'restroom';
  }
  function facilityLabel(type) {
    return ({restroom:'Restroom', stairs:'Stairs', elevator:'Elevator', escalator:'Escalator', info:'Info', entrance:'Entrance', door:'Door'})[type] || 'Facility';
  }

  function autoDetectStores() {
    const wallKeywords = ['WALL', 'A-WALL', 'PARTITION', 'WALLS'];
    const explicitStoreLayers = new Set(
      Object.entries(state.layerMeta || {}).filter(([, m]) => m && m.tag === 'store').map(([n]) => n)
    );
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    const visit = (c) => {
      if (!Array.isArray(c)) return;
      if (typeof c[0] === 'number' && typeof c[1] === 'number') {
        minX = Math.min(minX, c[0]); minY = Math.min(minY, c[1]);
        maxX = Math.max(maxX, c[0]); maxY = Math.max(maxY, c[1]);
        return;
      }
      c.forEach(visit);
    };
    state.featureItems.forEach(it => visit(it.feature.geometry && it.feature.geometry.coordinates));
    const bboxArea = isFinite(minX) ? Math.max(0, (maxX - minX) * (maxY - minY)) : 0;
    const minArea = bboxArea * 0.001;
    const maxArea = bboxArea * 0.40;

    let count = 0;
    for (const it of state.featureItems) {
      const f = it.feature; const p = f.properties;
      if (p._kind !== 'ignore') continue;
      const layer = String(p.layer || '');
      const upper = layer.toUpperCase();
      if (!explicitStoreLayers.has(layer) && wallKeywords.some(k => upper.includes(k))) continue;
      if (p.hatch) continue;
      const et = String(p.type || '').toUpperCase();
      if (et === 'CIRCLE' || et === 'ELLIPSE') continue;
      const poly = toPolygonGeometry(f.geometry);
      const isClosed = !!p.closed || (f.geometry.type === 'Polygon');
      if (!poly || !isClosed) continue;
      const ring = poly.coordinates[0] || [];
      const uniqLen = (ring.length > 1 && ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1])
        ? ring.length - 1 : ring.length;
      if (uniqLen < 4) continue;
      let sx0 = Infinity, sy0 = Infinity, sx1 = -Infinity, sy1 = -Infinity, area2 = 0;
      for (let i = 0; i < ring.length; i++) {
        const [x, y] = ring[i];
        sx0 = Math.min(sx0, x); sy0 = Math.min(sy0, y); sx1 = Math.max(sx1, x); sy1 = Math.max(sy1, y);
        if (i < ring.length - 1) area2 += x * ring[i + 1][1] - ring[i + 1][0] * y;
      }
      const area = Math.abs(area2) / 2;
      const w = sx1 - sx0, h = sy1 - sy0;
      const aspect = (w > 0 && h > 0) ? (Math.max(w, h) / Math.min(w, h)) : 999;
      if (area <= 0 || (minArea && area < minArea) || (maxArea && area > maxArea) || aspect > 8) continue;

      p._kind = 'store';
      p.kind = 'store';
      p._floor = p._floor || state.floorName;
      p.category = p.category || guessCategoryFromLayer(p.layer);
      p.iconType = p.iconType || guessIconFromCategory(p.category);
      p.name = p.name || '';
      p.unitCode = p.unitCode || '';
      count++;
    }
    refreshStyles();
    refreshFeaturePanel();
    updateFacilityOverlapWarnings();
    setStatus(`Auto-detected ${count} space candidate(s). Review and fill names/unit codes.`);
    scheduleAutoSave('auto-detect', { includeConverted: true });
  }

  // -------------------- SELECTION / EDIT --------------------
  function selectFeature(fid) {
    state.selectedFeatureId = fid;
    const item = state.featureItems.find(i => i.id === fid);
    if (item && item.leafletLayer && item.leafletLayer.openPopup) {
      try { item.leafletLayer.openPopup(); } catch {}
    }
    refreshStyles();
    refreshFeaturePanel();
  }

  function refreshFeaturePanel() {
    const item = state.featureItems.find(i => i.id === state.selectedFeatureId);
    const empty = $('featureEmpty');
    const fields = $('featureFields');
    if (!item) { empty.style.display='block'; fields.style.display='none'; return; }
    const p = item.feature.properties;
    empty.style.display='none'; fields.style.display='grid';
    $('fKind').value = p._kind || 'ignore';
    $('fFloor').value = p._floor || state.floorName;
    $('fName').value = p.name || '';
    $('fUnit').value = p.unitCode || '';
    $('fCategory').value = p.category || 'Other';
    $('fIcon').value = p.iconType || guessIconFromCategory(p.category || 'Other');
    $('fColor').value = (p.color && /^#[0-9a-f]{6}$/i.test(p.color)) ? p.color : '#efe9dc';
    $('fFacilityType').value = p._facilityType || guessFacilityType(p);
    $('fLabel').value = p.label || facilityLabel($('fFacilityType').value);
    $('fDesc').value = p.description || '';
    const acc = p.accessibility || {};
    $('fAccessible').value = acc.stepFree === true ? 'step-free' : (acc.stepFree === false ? 'limited' : '');
    $('fAccessNotes').value = acc.notes || '';
    $('fRestricted').checked = !!p.restricted;
    $('fReviewed').checked = !p.needsReview;
    $('storeFields').style.display = (p._kind === 'store') ? 'block' : 'none';
    $('facilityFields').style.display = (p._kind === 'facility') ? 'block' : 'none';
    $('fMeta').textContent = `Layer: ${p.layer || ''} | Type: ${p.type || item.feature.geometry.type}${p.source_block ? ' | Block: '+p.source_block : ''}${p.confidence != null ? ' | Confidence: '+p.confidence : ''}${p.autoDetected ? ' | Auto: '+p.autoDetected : ''}`;
  }

  function updateSelectedFromPanel() {
    const item = state.featureItems.find(i => i.id === state.selectedFeatureId);
    if (!item) return;
    const p = item.feature.properties;
    p._kind = $('fKind').value;
    if (p._kind === 'store' || p._kind === 'facility') p.kind = p._kind; else delete p.kind;
    p._floor = $('fFloor').value.trim() || state.floorName;
    if (p._kind === 'store') {
      p.name = $('fName').value;
      p.unitCode = $('fUnit').value;
      p.category = $('fCategory').value;
      p.iconType = $('fIcon').value;
      p.color = $('fColor').value;
    }
    if (p._kind === 'facility') {
      p._facilityType = $('fFacilityType').value;
      p.label = $('fLabel').value || facilityLabel(p._facilityType);
      p.facilityType = p._facilityType;
    }
    p.description = $('fDesc').value;
    const accVal = $('fAccessible').value;
    p.accessibility = { stepFree: accVal === 'step-free' ? true : (accVal === 'limited' ? false : null), notes: $('fAccessNotes').value };
    p.restricted = $('fRestricted').checked;
    p.needsReview = !$('fReviewed').checked;
    p.userEdited = true;
    $('storeFields').style.display = (p._kind === 'store') ? 'block' : 'none';
    $('facilityFields').style.display = (p._kind === 'facility') ? 'block' : 'none';
    refreshStyles();
    updateFacilityOverlapWarnings();
    scheduleAutoSave('tag edit', { includeConverted: true });
  }

  ['fKind','fFloor','fName','fUnit','fCategory','fIcon','fColor','fFacilityType','fLabel','fDesc','fAccessible','fAccessNotes','fRestricted','fReviewed'].forEach(id => {
    $(id).addEventListener('input', updateSelectedFromPanel);
    $(id).addEventListener('change', updateSelectedFromPanel);
  });


  // -------------------- MANUAL TOOLS --------------------
  function setDrawingMode(mode) {
    state.drawingMode = mode;
    clearTempDraw();
    $('drawPolyBtn').classList.toggle('tool-active', mode === 'storePolygon');
    $('placeFacilityBtn').classList.toggle('tool-active', mode === 'facilityPoint');
    if (mode === 'storePolygon') $('toolHint').textContent = 'Click to add polygon points. Double-click to finish. Press Esc to cancel.';
    else if (mode === 'facilityPoint') $('toolHint').textContent = 'Click on the map to place a facility point.';
    else $('toolHint').textContent = 'Manual tools add shapes when CAD geometry is missing.';
  }

  function addManualFacility(x, y) {
    const floor = $('floorName').value.trim() || state.floorName;
    const feature = {
      type: 'Feature',
      properties: {
        _fid: uid('cad'), _kind: 'facility', _floor: floor,
        layer: '_MANUAL', type: 'POINT', color: '#1E6FD9',
        _facilityType: 'restroom', label: 'Restroom', facilityType: 'restroom'
      },
      geometry: { type: 'Point', coordinates: [x, y] }
    };
    if (!state.data) state.data = { type:'FeatureCollection', features:[], cad:{layers:[], bounds:[x,y,x,y], feature_count:0, skipped:{}, coordinate_mode: state.mode } };
    if (!state.layerGroups['_MANUAL']) {
      state.layerGroups['_MANUAL'] = L.layerGroup().addTo(state.map);
      state.layerMeta['_MANUAL'] = { visible:true, tag:'facility' };
      if (!state.data.cad.layers.find(l => l.name === '_MANUAL')) state.data.cad.layers.push({name:'_MANUAL', color:'#1E6FD9', count:0});
    }
    const manualLayer = state.data.cad.layers.find(l => l.name === '_MANUAL');
    if (manualLayer) manualLayer.count = (manualLayer.count || 0) + 1;
    state.data.features.push(feature);
    buildLayerList(state.data);
    const item = L.circleMarker(toLatLng(x,y), pointStyle(feature));
    item.on('click', (ev) => { L.DomEvent.stopPropagation(ev); selectFeature(feature.properties._fid); });
    item.bindPopup(() => popupHtml(feature.properties, feature.properties._fid));
    state.layerGroups['_MANUAL'].addLayer(item);
    state.featureItems.push({ id: feature.properties._fid, feature, layer: '_MANUAL', leafletLayer: item });
    selectFeature(feature.properties._fid);
    updateFacilityOverlapWarnings();
    setStatus('Facility point placed. Edit its type/label in the panel.');
    scheduleAutoSave('manual facility', { includeConverted: true });
  }

  function finishPolygon() {
    if (state.drawingMode !== 'storePolygon' || state.drawPoints.length < 3) {
      setStatus('Need at least 3 points for a polygon.', true); return;
    }
    const floor = $('floorName').value.trim() || state.floorName;
    const ring = state.drawPoints.map(p => [p[0], p[1]]);
    ring.push([ring[0][0], ring[0][1]]);
    const feature = {
      type: 'Feature',
      properties: {
        _fid: uid('cad'), _kind: 'store', _floor: floor,
        layer: '_MANUAL', type: 'LWPOLYLINE', color: '#4B3FA8', closed: true,
        name: '', unitCode: '', category: 'Fashion', iconType: 'fashion'
      },
      geometry: { type: 'Polygon', coordinates: [ring] }
    };
    if (!state.data) state.data = { type:'FeatureCollection', features:[], cad:{layers:[], bounds:[0,0,0,0], feature_count:0, skipped:{}, coordinate_mode: state.mode } };
    if (!state.layerGroups['_MANUAL']) {
      state.layerGroups['_MANUAL'] = L.layerGroup().addTo(state.map);
      state.layerMeta['_MANUAL'] = { visible:true, tag:'store' };
      if (!state.data.cad.layers.find(l => l.name === '_MANUAL')) state.data.cad.layers.push({name:'_MANUAL', color:'#4B3FA8', count:0});
    }
    const manualLayer = state.data.cad.layers.find(l => l.name === '_MANUAL');
    if (manualLayer) manualLayer.count = (manualLayer.count || 0) + 1;
    state.data.features.push(feature);
    buildLayerList(state.data);
    const item = L.geoJSON(feature, { style: () => featureStyle(feature) });
    item.on('click', (ev) => { L.DomEvent.stopPropagation(ev); selectFeature(feature.properties._fid); });
    item.bindPopup(() => popupHtml(feature.properties, feature.properties._fid));
    item.eachLayer && item.eachLayer(l => { l.on('click', (ev)=>{ L.DomEvent.stopPropagation(ev); selectFeature(feature.properties._fid); }); });
    state.layerGroups['_MANUAL'].addLayer(item);
    state.featureItems.push({ id: feature.properties._fid, feature, layer: '_MANUAL', leafletLayer: item });
    clearTempDraw();
    setDrawingMode(null);
    selectFeature(feature.properties._fid);
    updateFacilityOverlapWarnings();
    setStatus('Store polygon added. Fill in name/unit/category in the panel.');
    scheduleAutoSave('manual polygon', { includeConverted: true });
  }

  // -------------------- SCALE FROM 2 POINTS --------------------
  state.scalePickActive = false;
  function startScalePick() {
    state.scalePickActive = true;
    state.scalePickPoints = [];
    $('scale2ptHint').textContent = 'Click first point on the drawing.';
    setStatus('Scale tool: click point 1.');
  }
  function handleScalePick(e) {
    const x = e.latlng.lng, y = e.latlng.lat; // x,y in planar
    state.scalePickPoints.push({x,y});
    if (state.scalePickPoints.length === 1) {
      $('scale2ptHint').textContent = 'Click second point on the drawing.';
      setStatus('Scale tool: click point 2.');
    } else if (state.scalePickPoints.length === 2) {
      const a = state.scalePickPoints[0], b = state.scalePickPoints[1];
      const dist = Math.hypot(b.x - a.x, b.y - a.y);
      state.scalePickActive = false;
      state.scalePickPoints = [];
      if (dist < 0.000001) { setStatus('Points are too close.', true); return; }
      const real = prompt('Enter real-world distance between the two points (in output units, e.g. meters):', '10');
      if (real === null) { $('scale2ptHint').textContent = 'Scale tool cancelled.'; return; }
      const realNum = parseFloat(real);
      if (!isFinite(realNum) || realNum <= 0) { setStatus('Invalid distance.', true); return; }
      // current scale is applied in conversion; we need to adjust scale factor relative to current
      const currentScale = parseFloat($('scale').value) || 1;
      // dist is in output coords (already scaled). So base drawing distance = dist / currentScale
      const newScale = currentScale * (realNum / dist);
      $('scale').value = String(Number(newScale.toPrecision(8)));
      $('scale2ptHint').textContent = `Scale set to ${$('scale').value} (distance ${realNum}). Re-convert to apply.`;
      setStatus('Scale updated. Click "Convert and show" to apply.');
    }
  }


  // -------------------- STORE LAYER PICKER (no-stores fallback) --------------------
  function showStoreLayerPicker() {
    const box = document.getElementById('storePicker');
    const list = document.getElementById('storePickerList');
    if (!box || !list || !state.data) return;
    const layers = (state.data.cad && state.data.cad.layers) || [];
    const counts = {};
    (state.data.features || []).forEach(f => { const l=(f.properties&&f.properties.layer)||'0'; counts[l]=(counts[l]||0)+1; });
    const closedCounts = {};
    (state.data.features || []).forEach(f => {
      const p=f.properties||{}; const g=f.geometry||{}; const isClosed=!!p.closed || g.type==='Polygon';
      if (!isClosed) return;
      const l=p.layer||'0'; closedCounts[l]=(closedCounts[l]||0)+1;
    });
    const saved = (state.projectStoreLayers || []);
    list.innerHTML = layers.map(l => {
      const checked = saved.includes(l.name) ? 'checked' : '';
      const cc = closedCounts[l.name] || 0;
      return `<label style="display:flex;gap:8px;align-items:center;padding:4px 0;font-size:13px">
        <input type="checkbox" data-pick-store-layer="${esc(l.name)}" ${checked}>
        <span class="swatch" style="background:${esc(l.color)}"></span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(l.name)}</span>
        <span class="muted">${l.count} entities${cc ? `, ${cc} closed` : ''}</span>
      </label>`;
    }).join('') || '<div class="muted">No layers found.</div>';
    box.style.display = 'block';

    // preview: highlight selected layers on map by toggling visibility/style
    list.querySelectorAll('[data-pick-store-layer]').forEach(cb => {
      cb.addEventListener('change', () => {
        const selected = getPickedStoreLayers();
        highlightPickedLayers(selected);
      });
    });
    showWallLayerPicker(layers);
  }

  function showWallLayerPicker(layers) {
    const box = document.getElementById('wallPicker');
    const list = document.getElementById('wallPickerList');
    if (!box || !list || !state.data) return;
    layers = layers || ((state.data.cad && state.data.cad.layers) || []);
    const saved = (state.projectWallLayers || []);
    const counts = {};
    (state.data.features || []).forEach(f => { const l=(f.properties&&f.properties.layer)||'0'; counts[l]=(counts[l]||0)+1; });
    list.innerHTML = layers.map(l => {
      const checked = saved.includes(l.name) ? 'checked' : '';
      return `<label style="display:flex;gap:8px;align-items:center;padding:4px 0;font-size:13px">
        <input type="checkbox" data-pick-wall-layer="${esc(l.name)}" ${checked}>
        <span class="swatch" style="background:${esc(l.color)}"></span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(l.name)}</span>
        <span class="muted">${counts[l.name] || 0} entities</span>
      </label>`;
    }).join('') || '<div class="muted">No layers found.</div>';
    box.style.display = 'block';
  }
  function getPickedWallLayers() {
    return Array.from(document.querySelectorAll('[data-pick-wall-layer]:checked')).map(el => el.getAttribute('data-pick-wall-layer'));
  }
  function getPickedStoreLayers() {
    return Array.from(document.querySelectorAll('[data-pick-store-layer]:checked')).map(el => el.getAttribute('data-pick-store-layer'));
  }
  function highlightPickedLayers(names) {
    const set = new Set(names);
    for (const it of state.featureItems) {
      const p = it.feature.properties;
      const fid = p._fid;
      if (set.has(it.layer)) {
        if (!state.previewOriginalKinds.has(fid)) {
          state.previewOriginalKinds.set(fid, p._kind || 'ignore');
        }
        p._kind = 'store';
      } else if (state.previewOriginalKinds.has(fid)) {
        p._kind = state.previewOriginalKinds.get(fid);
        state.previewOriginalKinds.delete(fid);
      }
    }
    refreshStyles();
  }
  async function getAiLayerSuggestions() {
    const status = document.getElementById('aiSuggestStatus');
    if (!state.data) { if (status) status.textContent = 'Convert a drawing first.'; return; }
    const layers = (state.data.cad && state.data.cad.layers) || [];
    if (!layers.length) { if (status) status.textContent = 'No layers available.'; return; }
    if (status) status.textContent = 'Asking AI for suggestions...';
    try {
      const r = await fetch('/api/classify-layers', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({ layers: layers.map(l => ({name:l.name, count:l.count})) })
      });
      const j = await r.json().catch(()=> ({}));
      if (!r.ok) throw new Error(j.detail || 'Request failed');
      const suggestions = j.suggestions || [];
      // apply suggestions to the picker UI (user can still confirm/edit by unchecking)
      const byName = {};
      suggestions.forEach(s => { if (s && s.name) byName[String(s.name)] = s; });
      document.querySelectorAll('[data-pick-store-layer]').forEach(cb => {
        const name = cb.getAttribute('data-pick-store-layer');
        const s = byName[name];
        if (!s) return;
        if (s.kind === 'store') cb.checked = true;
        if (s.kind === 'facility' || s.kind === 'wall' || s.kind === 'other') cb.checked = false;
      });
      // also tag non-store facility suggestions
      for (const it of state.featureItems) {
        const s = byName[it.layer];
        if (!s) continue;
        if (s.kind === 'facility') { it.feature.properties._kind='facility'; it.feature.properties.kind='facility'; it.feature.properties._facilityType = guessFacilityType(it.feature.properties); it.feature.properties.facilityType = it.feature.properties._facilityType; it.feature.properties.label = facilityLabel(it.feature.properties._facilityType); }
        if (s.kind === 'store') { it.feature.properties._kind='store'; it.feature.properties.kind='store'; it.feature.properties.category = s.suggestedCategory || it.feature.properties.category || guessCategoryFromLayer(it.layer); it.feature.properties.iconType = s.suggestedIcon || guessIconFromCategory(it.feature.properties.category); }
      }
      refreshStyles();
      const storeLayers = suggestions.filter(s=>s.kind==='store').map(s=>s.name);
      if (status) status.textContent = `Suggestions ready. Space layers: ${storeLayers.join(', ') || '(none)'}. Review and click "Rebuild map from selected layers".`;
    } catch (err) {
      if (status) status.textContent = 'AI suggestions unavailable: ' + (err.message || err);
    }
  }

  async function rebuildFromPickedLayers() {
    const names = getPickedStoreLayers();
    if (!names.length) { setStatus('Select at least one layer.', true); return; }
    const wallNames = getPickedWallLayers();
    // tag selected layers as stores
    names.forEach(name => {
      const meta = state.layerMeta[name] || (state.layerMeta[name] = {visible:true, tag:'store'});
      meta.tag = 'store';
      applyLayerTag(name, 'store');
      const cb = document.querySelector(`[data-layer-tag="${CSS.escape(name)}"]`);
      if (cb) cb.value = 'store';
    });
    state.projectStoreLayers = names;
    state.projectWallLayers = wallNames;
    state.previewOriginalKinds = new Map();
    // remember choice in project
    if (state.projectId) {
      try {
        await fetch(`/api/projects/${encodeURIComponent(state.projectId)}`, {
          method:'PUT', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({ storeLayerNames: names, wallLayerNames: wallNames, converted: state.data, lastView: 'review', name: getProjectName() })
        });
      } catch (err) { console.warn('Could not save layer choice', err); }
    }
    await buildDirectoryAndOpen();
  }

  // -------------------- BRIDGE / BUILD DIRECTORY --------------------
  function normalizeDirectoryCoords(features) {
    // Fit all coordinates into a 1200x800 mall viewer space with padding
    let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
    function visit(coords) {
      if (!Array.isArray(coords)) return;
      if (typeof coords[0] === 'number' && typeof coords[1] === 'number') {
        const x=coords[0], y=coords[1];
        if (!isFinite(x)||!isFinite(y)) return;
        minX=Math.min(minX,x); minY=Math.min(minY,y); maxX=Math.max(maxX,x); maxY=Math.max(maxY,y);
        return;
      }
      coords.forEach(visit);
    }
    features.forEach(f => visit(f.geometry && f.geometry.coordinates));
    if (!isFinite(minX) || !isFinite(minY) || !isFinite(maxX) || !isFinite(maxY)) return features;
    const w = Math.max(1, maxX-minX);
    const h = Math.max(1, maxY-minY);
    const pad = 90;
    const targetW = 1200 - pad*2;
    const targetH = 800 - pad*2;
    const s = Math.min(targetW / w, targetH / h);
    const ox = pad + (targetW - w*s)/2;
    const oy = pad + (targetH - h*s)/2;
    // Flip Y if coords look like math coords (Y up) to SVG (Y down) by detecting: we keep as-is.
    // But CAD coords often have Y up; mall viewer expects Y down. We'll flip.
    function mapCoord(coords) {
      if (!Array.isArray(coords)) return coords;
      if (typeof coords[0] === 'number' && typeof coords[1] === 'number') {
        const x = ox + (coords[0]-minX)*s;
        const y = oy + (maxY-coords[1])*s; // flip Y for SVG
        return [Math.round(x*100)/100, Math.round(y*100)/100];
      }
      return coords.map(mapCoord);
    }
    return features.map(f => ({...f, geometry: { ...f.geometry, coordinates: mapCoord(f.geometry.coordinates) }}));
  }

  function buildDirectoryGeoJSON() {
    const floors = getAllFloorsForBuild();
    const features = [];
    let storeSeq = 1;

    for (const floorEntry of floors) {
      const floorName = floorEntry.floor;
      for (const src of floorEntry.features) {
        const p = src.properties || {};
        const kind = p._kind || 'ignore';
        if (kind === 'ignore' || kind === 'walkway') continue; // skip for now (walkway could be added later)

        if (kind === 'store') {
          const poly = toPolygonGeometry(src.geometry);
          if (!poly) continue;
          const id = (p.unitCode && String(p.unitCode).trim()) ? slugify(p.unitCode) : `${floorName.toLowerCase()}-store-${storeSeq}`;
          const unitCode = (p.unitCode && String(p.unitCode).trim()) || `${floorName}-${String(storeSeq).padStart(2,'0')}`;
          const name = (p.name && String(p.name).trim()) || `Store ${storeSeq}`;
          const category = p.category || 'Other';
          const iconType = p.iconType || guessIconFromCategory(category);
          features.push({
            type: 'Feature',
            geometry: poly,
            properties: {
              kind: 'store',
              id,
              name,
              unitCode,
              category,
              floor: floorName,
              iconType,
              color: p.color || '',
              entrance: p.entrance || guessEntrance(poly),
              hours: p.hours || '10:00 AM - 10:00 PM',
              sourceLayer: p.layer || ''
            }
          });
          storeSeq++;
        } else if (kind === 'facility') {
          const pt = toPointGeometry(src.geometry);
          if (!pt) continue;
          const ftype = p._facilityType || p.facilityType || guessFacilityType(p);
          features.push({
            type: 'Feature',
            geometry: pt,
            properties: {
              kind: 'facility',
              type: ftype,
              floor: floorName,
              label: p.label || facilityLabel(ftype),
              sourceLayer: p.layer || ''
            }
          });
        }
      }
    }

    // ensure a "You are here" point exists on default floor
    const defaultFloor = floors.length ? floors[0].floor : ($('floorName').value.trim() || 'L1');
    const hasYouAreHere = features.some(f => f.properties.kind === 'poi' && f.properties.type === 'you-are-here' && f.properties.floor === defaultFloor);
    if (!hasYouAreHere) {
      // place near center of default floor stores
      const storePts = [];
      for (const f of features) {
        if (f.properties.floor !== defaultFloor) continue;
        if (f.geometry.type === 'Polygon') storePts.push(...f.geometry.coordinates[0]);
        if (f.geometry.type === 'Point') storePts.push(f.geometry.coordinates);
      }
      let cx = 600, cy = 560;
      if (storePts.length) {
        cx = storePts.reduce((s,p)=>s+p[0],0)/storePts.length;
        cy = storePts.reduce((s,p)=>s+p[1],0)/storePts.length;
      }
      features.push({ type:'Feature', geometry:{type:'Point', coordinates:[cx,cy]}, properties:{kind:'poi', type:'you-are-here', floor:defaultFloor, label:'You are here'} });
    }

    return {
      type: 'FeatureCollection',
      properties: { title: 'Indoor Map', defaultFloor, source: 'cad2map' },
      features
    };
  }

  function getAllFloorsForBuild() {
    // staged floors + current floor (if it has data and not already staged as same floor name with same source?)
    const floors = [...state.stagedFloors.map(f => ({ floor: f.floor, features: f.features }))];
    const currentFloor = $('floorName').value.trim() || state.floorName || 'L1';
    const currentFeatures = (state.data && state.data.features) ? state.data.features : [];
    if (currentFeatures.length) {
      // replace staged floor with same name, or append
      const idx = floors.findIndex(f => f.floor.toLowerCase() === currentFloor.toLowerCase());
      const entry = { floor: currentFloor, features: currentFeatures };
      if (idx >= 0) floors[idx] = entry; else floors.push(entry);
    }
    // sort by floor name
    floors.sort((a,b) => a.floor.localeCompare(b.floor, undefined, {numeric:true}));
    return floors;
  }

  function toPolygonGeometry(geom) {
    if (!geom) return null;
    if (geom.type === 'Polygon') return geom;
    if (geom.type === 'LineString') {
      const coords = geom.coordinates.slice();
      if (coords.length < 3) return null;
      const first = coords[0], last = coords[coords.length-1];
      if (first[0] !== last[0] || first[1] !== last[1]) coords.push([first[0], first[1]]);
      if (coords.length < 4) return null;
      return { type:'Polygon', coordinates:[coords] };
    }
    return null;
  }
  function toPointGeometry(geom) {
    if (!geom) return null;
    if (geom.type === 'Point') return geom;
    // centroid of line/polygon
    let pts = [];
    if (geom.type === 'LineString') pts = geom.coordinates;
    if (geom.type === 'Polygon') pts = geom.coordinates[0] || [];
    if (!pts.length) return null;
    const cx = pts.reduce((s,p)=>s+p[0],0)/pts.length;
    const cy = pts.reduce((s,p)=>s+p[1],0)/pts.length;
    return { type:'Point', coordinates:[cx,cy] };
  }
  function guessEntrance(poly) {
    // default to bottom edge of bbox
    return { edge:'bottom', t:0.5 };
  }
  function slugify(s) {
    return String(s).toLowerCase().replace(/[^a-z0-9]+/g,'-').replace(/^-|-$/g,'') || ('id-' + Math.random().toString(36).slice(2,8));
  }

  function validateDirectory(dir) {
    const stores = dir.features.filter(f => f.properties.kind === 'store');
    const unnamed = stores.filter(s => !s.properties.name || !s.properties.name.trim() || /^Store \d+$/.test(s.properties.name));
    return { stores: stores.length, unnamed: unnamed.length, facilities: dir.features.filter(f=>f.properties.kind==='facility').length };
  }

  async function buildDirectoryAndOpen() {
    if (!state.data && state.stagedFloors.length === 0) { setStatus('Convert a drawing first.', true); return; }
    if (state.mode === 'epsg') {
      const ok = confirm('This plan is in real-world (EPSG) coordinates. The indoor map viewer works best with indoor planar coordinates. Continue anyway?');
      if (!ok) return;
    }

    // Save and build on server (single source of truth) when project exists
    if (state.projectId) {
      const currentStores = ((state.data && state.data.features) || []).filter(f => (f.properties || {})._kind === 'store').length;
      const stagedStores = (state.stagedFloors || []).reduce((acc, fl) => acc + (fl.features || []).filter(f => (f.properties || {})._kind === 'store').length, 0);
      if (currentStores + stagedStores === 0) {
        const proceed = confirm('No spaces tagged yet. Build the map with floor plan, walls and facilities only?');
        if (!proceed) { setStatus('Build cancelled. Tag layers/shapes as Space first (or use Auto-detect spaces).', true); return; }
      }
      try {
        setStatus('Building directory and saving project...');
        const payload = {
          floor: $('floorName').value.trim() || state.floorName || 'L1',
          stagedFloors: state.stagedFloors,
          converted: state.data || null,
          name: getProjectName(),
          storeLayerNames: getPickedStoreLayers().length ? getPickedStoreLayers() : (state.projectStoreLayers || []),
          wallLayerNames: getPickedWallLayers().length ? getPickedWallLayers() : (state.projectWallLayers || [])
        };
        const r = await fetch(`/api/projects/${encodeURIComponent(state.projectId)}/build`, {
          method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)
        });
        const j = await r.json().catch(()=> ({}));
        if (!r.ok) throw new Error(j.detail || 'Build/save failed');
        state.dirtyConverted = false;
        state.dirtyStaged = false;
        try { localStorage.setItem('cad2map_last_project_id', state.projectId); } catch {}
        setStatus(`Built directory (${j.storesDetected ?? (currentStores + stagedStores)} stores). Opening directory...`);
        window.location.href = `/static/mall.html?project=${encodeURIComponent(state.projectId)}`;
        return;
      } catch (err) {
        console.warn(err);
        setStatus('Server save failed, falling back to local handoff: ' + err.message, true);
      }
    }

    // Fallback when no server project exists
    const dir = buildDirectoryGeoJSON();
    const stats = validateDirectory(dir);
    if (stats.stores === 0 && !confirm('No spaces tagged yet. Build the map with floor plan, walls and facilities only?')) {
      setStatus('Build cancelled. Tag layers/shapes as Space first (or use Auto-detect spaces).', true);
      return;
    }
    let msg = `Built directory: ${stats.stores} stores, ${stats.facilities} facilities.`;
    if (stats.unnamed > 0) msg += ` ${stats.unnamed} store(s) still need names.`;
    try {
      localStorage.setItem('cad2map_directory_geojson', JSON.stringify(dir));
      localStorage.setItem('cad2map_directory_meta', JSON.stringify({ builtAt: new Date().toISOString(), stats }));
    } catch (err) {
      setStatus('Could not store directory locally (storage full): ' + (err.message || err), true);
      return;
    }
    setStatus(msg + ' Opening directory...');
    window.location.href = '/static/mall.html?source=built';
  }


  // -------------------- MULTI-FLOOR STAGING --------------------
  function addCurrentFloorToStaging() {
    if (!state.data || !state.data.features || state.data.features.length === 0) {
      setStatus('No converted floor to add.', true); return;
    }
    const floor = $('floorName').value.trim() || state.floorName || 'L1';
    state.floorName = floor;
    // tag all features with floor if missing
    state.data.features.forEach(f => { f.properties._floor = f.properties._floor || floor; });
    const entry = {
      floor,
      sourceFile: state.fileName,
      features: JSON.parse(JSON.stringify(state.data.features)),
      layerMeta: JSON.parse(JSON.stringify(state.layerMeta))
    };
    const idx = state.stagedFloors.findIndex(f => f.floor.toLowerCase() === floor.toLowerCase());
    if (idx >= 0) state.stagedFloors[idx] = entry; else state.stagedFloors.push(entry);
    state.stagedFloors.sort((a,b)=>a.floor.localeCompare(b.floor, undefined, {numeric:true}));
    saveStagedFloors();
    renderFloorList();
    setStatus(`Floor ${floor} staged (${entry.features.length} features). You can upload another floor.`);
    scheduleAutoSave('floor staged', { includeStaged: true });
  }

  function renderFloorList() {
    const box = $('floorList');
    box.innerHTML = '';
    if (!state.stagedFloors.length) {
      box.innerHTML = '<div class="muted">No floors staged yet.</div>';
      return;
    }
    state.stagedFloors.forEach((f, i) => {
      const taggedStores = f.features.filter(ft => (ft.properties._kind === 'store')).length;
      const taggedFacilities = f.features.filter(ft => (ft.properties._kind === 'facility')).length;
      const div = document.createElement('div');
      div.className = 'floor-item';
      div.innerHTML = `<div><strong>${esc(f.floor)}</strong> <span class="muted">(${f.features.length} features, ${taggedStores} spaces, ${taggedFacilities} facilities)</span></div>
        <div style="display:flex;gap:8px;align-items:center">
          <button class="small" data-rename-floor="${i}">Rename</button>
          <button class="danger-link" data-remove-floor="${i}">Remove</button>
        </div>`;
      div.querySelector('[data-rename-floor]').addEventListener('click', () => {
        const next = prompt('Floor name:', f.floor);
        if (!next || !next.trim()) return;
        const name = next.trim();
        f.floor = name;
        (f.features || []).forEach(ft => { if (ft.properties) ft.properties._floor = name; });
        saveStagedFloors(); renderFloorList(); setStatus(`Floor renamed to ${name}.`);
        scheduleAutoSave('floor renamed', { includeStaged: true });
      });
      div.querySelector('[data-remove-floor]').addEventListener('click', () => {
        state.stagedFloors.splice(i,1); saveStagedFloors(); renderFloorList(); setStatus('Floor removed.');
        scheduleAutoSave('floor removed', { includeStaged: true });
      });
      box.appendChild(div);
    });
  }

  function clearFloors() {
    state.stagedFloors = [];
    saveStagedFloors();
    renderFloorList();
    setStatus('Staged floors cleared.');
    scheduleAutoSave('floors cleared', { includeStaged: true });
  }

  // -------------------- EXPORTS --------------------
  function downloadBlob(blob, filename) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  function exportCadGeoJSON() {
    if (!state.data) return;
    // export original features without internal props
    const out = { type:'FeatureCollection', features: state.data.features.map(f => {
      const p = { ...f.properties };
      // keep internal tags? better keep them so user can re-import; also harmless
      return { type:'Feature', properties:p, geometry:f.geometry };
    }) };
    const blob = new Blob([JSON.stringify(out)], { type: 'application/geo+json' });
    downloadBlob(blob, state.fileName + '.geojson');
  }

  function exportDirectoryGeoJSON() {
    if (!state.data && state.stagedFloors.length === 0) { setStatus('Nothing to export.', true); return; }
    const dir = buildDirectoryGeoJSON();
    const stats = validateDirectory(dir);
    if (stats.stores === 0) { setStatus('No spaces tagged yet. Tag spaces first.', true); return; }
    const blob = new Blob([JSON.stringify(dir, null, 2)], { type: 'application/geo+json' });
    downloadBlob(blob, 'indoor-map.geojson');
    setStatus(`Exported map GeoJSON (${stats.stores} spaces, ${stats.facilities} facilities).`);
  }

  async function exportSiteFolder() {
    if (!state.data && state.stagedFloors.length === 0) { setStatus('Nothing to export.', true); return; }
    const dir = buildDirectoryGeoJSON();
    const stats = validateDirectory(dir);
    if (stats.stores === 0) { setStatus('No spaces tagged yet. Tag spaces first.', true); return; }

    setStatus('Building site folder...');
    try {
      // Fetch the viewer HTML, routing engine and 3D viewer so the exported folder is self-contained
      let viewerHtml = '';
      let routingJs = '';
      let viewer3dJs = '';
      let threeJs = '';
      try {
        const [vr, rr, r3, t3] = await Promise.all([
          fetch('/static/mall.html', { cache: 'no-store' }),
          fetch('/static/routing.js', { cache: 'no-store' }),
          fetch('/static/viewer3d.js', { cache: 'no-store' }),
          fetch('/static/vendor/three.module.js', { cache: 'no-store' }),
        ]);
        if (vr.ok) viewerHtml = await vr.text();
        if (rr.ok) routingJs = await rr.text();
        if (r3.ok) viewer3dJs = await r3.text();
        if (t3.ok) threeJs = await t3.text();
      } catch {}
      if (!viewerHtml) {
        throw new Error('Could not fetch /static/mall.html viewer template.');
      }

      // Embed the exported directory GeoJSON safely inside a data script block so it works on file:// too.
      const safeDirJson = JSON.stringify(dir).replace(/<\//g, '<\\/');
      let finalHtml = viewerHtml.replace('/static/routing.js', './routing.js');
      const embedTag = `<script id="exported-directory" type="application/geo+json">${safeDirJson}</script>\n`;
      if (finalHtml.includes('<script src="./routing.js"></script>')) {
        finalHtml = finalHtml.replace('<script src="./routing.js"></script>', embedTag + '<script src="./routing.js"></script>');
      } else {
        finalHtml = finalHtml.replace('</body>', embedTag + '</body>');
      }

      const zip = new JSZip();
      zip.file('index.html', finalHtml);
      if (routingJs) zip.file('routing.js', routingJs);
      if (viewer3dJs) zip.file('viewer3d.js', viewer3dJs);
      if (threeJs) zip.file('vendor/three.module.js', threeJs);
      zip.file('map-data.geojson', JSON.stringify(dir, null, 2));
      zip.file('README.txt',
`Indoor Map Export

How to use:
1. Unzip this folder.
2. Open index.html in a browser (works directly or via local server).
   - Optional local server: python -m http.server 8000  (then open http://localhost:8000/)

Files:
- index.html: interactive indoor map viewer (with embedded map data)
- routing.js: multi-floor routing engine
- map-data.geojson: your floor plan data
`);

      const blob = await zip.generateAsync({ type: 'blob' });
      downloadBlob(blob, 'indoor-map-site.zip');
      setStatus(`Site folder exported (${stats.stores} spaces, ${stats.facilities} facilities).`);
    } catch (err) {
      console.error(err);
      setStatus('Folder export failed: ' + (err && err.message ? err.message : err), true);
    }
  }


  // -------------------- UI WIRING --------------------
  function setMode(mode) {
    state.mode = mode;
    $('modeIndoor').classList.toggle('active', mode === 'indoor');
    $('modeEpsg').classList.toggle('active', mode === 'epsg');
    $('epsgBlock').style.display = mode === 'epsg' ? 'block' : 'none';
    $('modeHint').textContent = mode === 'epsg'
      ? 'Real-world mode: reprojects coordinates using EPSG and shows an OSM/Satellite basemap.'
      : 'Default for schematic floor plans. No basemap, no EPSG required.';
    // re-init map to switch CRS
    const oldData = state.data;
    initMap();
    if (oldData) render(oldData);
  }

  $('modeIndoor').addEventListener('click', () => setMode('indoor'));
  $('modeEpsg').addEventListener('click', () => setMode('epsg'));

  // CRS lookup
  let crsTimer;
  $('epsg').addEventListener('input', () => {
    clearTimeout(crsTimer);
    const v = $('epsg').value.trim(); const hint = $('crsHint');
    if (!v) { hint.textContent = ''; hint.className = 'hint'; return; }
    crsTimer = setTimeout(async () => {
      try {
        const r = await fetch('/api/crs/' + encodeURIComponent(v));
        if (!r.ok) throw new Error();
        const j = await r.json();
        hint.textContent = j.name + (j.unit ? ' (' + j.unit + ')' : '');
        hint.className = 'hint ok';
      } catch { hint.textContent = 'Unknown EPSG code'; hint.className = 'hint err'; }
    }, 300);
  });

  // Form submit
  $('form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const file = $('file').files[0];
    if (!file) return;
    state.floorName = $('floorName').value.trim() || 'L1';
    const body = new FormData();
    body.append('file', file);
    body.append('coordinate_mode', state.mode);
    body.append('unit_scale', $('scale').value || '1');
    body.append('offset_x', $('ox').value || '0');
    body.append('offset_y', $('oy').value || '0');
    body.append('rotation_deg', $('rotation').value || '0');
    body.append('floor', state.floorName);
    body.append('name', getProjectName() || file.name.replace(/\.[^.]+$/, ''));
    if (state.mode === 'epsg') body.append('epsg', $('epsg').value);

    $('go').disabled = true; setStatus('Converting and building map…');
    try {
      // Create project on server (saves source + converted + directory)
      const r = await fetch('/api/projects', { method: 'POST', body });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || ('Server error ' + r.status));

      state.projectId = j.projectId;
      state.projectName = (j.project && j.project.name) || file.name.replace(/\.[^.]+$/, '');
      state.previewOriginalKinds = new Map();
      state.dirtyConverted = false;
      state.dirtyStaged = false;
      try { localStorage.setItem('cad2map_last_project_id', state.projectId); } catch {}
      $('projectName').value = state.projectName;

      state.data = j.converted;
      state.fileName = file.name.replace(/\.[^.]+$/, '');
      (state.data.features || []).forEach(f => {
        f.properties = f.properties || {};
        f.properties._kind = f.properties._kind || 'ignore';
        f.properties._floor = f.properties._floor || state.floorName;
      });
      syncLayerMetaFromFeatures(state.data);
      render(state.data);
      try { showWallLayerPicker(); } catch (e) {}

      // Multi-floor import: stage all floors in memory so user can see/rename them.
      const importedFloors = Array.isArray(j.floors) ? j.floors : [];
      if (importedFloors.length > 1) {
        if (j.project && Array.isArray(j.project.stagedFloors) && j.project.stagedFloors.length) {
          state.stagedFloors = await Promise.all(j.project.stagedFloors.map(async (sf) => {
            if (Array.isArray(sf.features)) return { floor: sf.floor, features: sf.features };
            if (sf.file && typeof sf.file === 'string' && sf.file.startsWith('floors/')) {
              try {
                const fname = sf.file.split('/').pop();
                const fr = await fetch(`/api/projects/${encodeURIComponent(state.projectId)}/floors/${encodeURIComponent(fname)}`);
                if (fr.ok) {
                  const fj = await fr.json();
                  return { ...sf, features: Array.isArray(fj.features) ? fj.features : [] };
                }
              } catch {}
            }
            return { ...sf, features: [] };
          }));
        } else {
          state.stagedFloors = importedFloors.map(fl => ({ floor: fl.name, features: [] }));
        }
        saveStagedFloors();
        renderFloorList();
      }

      const stores = j.storesDetected || 0;
      const sk = Object.values((state.data.cad && state.data.cad.skipped) || {}).reduce((a,b)=>a+b,0);
      setProjectStatus(`Project saved (${state.projectName})`);

      if (stores > 0) {
        const floorMsg = importedFloors.length > 1 ? ` ${importedFloors.length} floors staged (${importedFloors.map(f=>f.name).join(', ')}).` : '';
        showStoreLayerPicker();
        setStatus(`${stores} space(s) detected.${floorMsg} Review the tagged layers below, then click "Build map" to open the indoor map.${sk ? ` (${sk} entities skipped)` : ''}`);
        return;
      }

      // fallback: no stores detected / ambiguous plan
      showStoreLayerPicker();
      const detectMsg = j.detectionMessage || 'Select space layer(s) below, then click "Build map".';
      const hint = j.needsLayerSelection ? ' Drawing may not be a floor plan.' : '';
      setStatus(`0 spaces found.${hint} ${detectMsg}${sk ? ` (${sk} entities skipped)` : ''}`, false);
    } catch (err) {
      setStatus(err.message, true);
    } finally { $('go').disabled = false; }
  });

  // Layer actions
  $('allOn').onclick = () => setAllLayers(true);
  $('allOff').onclick = () => setAllLayers(false);
  $('detectStores').onclick = autoDetectStores;

  // Buttons
  $('fitBtn').addEventListener('click', fitToDataBounds);
  $('resetPlacementBtn').addEventListener('click', () => {
    $('scale').value = '1'; $('ox').value = '0'; $('oy').value = '0'; $('rotation').value = '0';
    setStatus('Placement reset. Re-convert to apply.');
  });
  $('scale2ptBtn').addEventListener('click', startScalePick);

  $('drawPolyBtn').addEventListener('click', () => setDrawingMode(state.drawingMode === 'storePolygon' ? null : 'storePolygon'));
  $('placeFacilityBtn').addEventListener('click', () => setDrawingMode(state.drawingMode === 'facilityPoint' ? null : 'facilityPoint'));

  $('addFloorBtn').addEventListener('click', addCurrentFloorToStaging);
  $('clearFloorsBtn').addEventListener('click', clearFloors);
  $('buildBtn').addEventListener('click', buildDirectoryAndOpen);
  const rebuildFromLayersBtn = document.getElementById('rebuildFromLayersBtn');
  if (rebuildFromLayersBtn) rebuildFromLayersBtn.addEventListener('click', rebuildFromPickedLayers);
  const aiSuggestBtn = document.getElementById('aiSuggestBtn');
  if (aiSuggestBtn) aiSuggestBtn.addEventListener('click', getAiLayerSuggestions);
  $('exportDirGeoBtn').addEventListener('click', exportDirectoryGeoJSON);
  $('exportFolderBtn').addEventListener('click', exportSiteFolder);
  $('export').addEventListener('click', exportCadGeoJSON);

  // Double click to finish polygon (Leaflet dblclick)
  function bindMapDblClick() {
    if (!state.map) return;
    state.map.on('dblclick', (e) => {
      if (state.drawingMode === 'storePolygon') {
        L.DomEvent.stopPropagation(e);
        L.DomEvent.preventDefault(e);
        // remove duplicate point added by click
        if (state.drawPoints.length > 1) {
          const last = state.drawPoints[state.drawPoints.length-1];
          const prev = state.drawPoints[state.drawPoints.length-2];
          if (Math.abs(last[0]-prev[0]) < 0.0001 && Math.abs(last[1]-prev[1]) < 0.0001) state.drawPoints.pop();
        }
        finishPolygon();
      }
    });
  }

  // Escape cancels tools
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (state.drawingMode) { setDrawingMode(null); clearTempDraw(); setStatus('Tool cancelled.'); }
      if (state.scalePickActive) { state.scalePickActive = false; state.scalePickPoints = []; $('scale2ptHint').textContent = 'Scale tool cancelled.'; }
    }
  });

  // Keep floorName in sync
  $('floorName').addEventListener('input', () => { state.floorName = $('floorName').value.trim() || 'L1'; $('fFloor').value = state.floorName; });

  // Project UI
  const saveProjectBtn = document.getElementById('saveProjectBtn');
  if (saveProjectBtn) saveProjectBtn.addEventListener('click', saveProjectSnapshot);
  const projectsBtn = document.getElementById('projectsBtn');
  if (projectsBtn) projectsBtn.addEventListener('click', loadProjectsList);
  const projectNameInput = document.getElementById('projectName');
  if (projectNameInput) projectNameInput.addEventListener('input', () => { state.projectName = projectNameInput.value; scheduleAutoSave('project name'); });

  async function initFromUrlOrLast() {
    const params = new URLSearchParams(location.search);
    const pid = params.get('project');
    if (pid) {
      await openProject(pid);
      return;
    }
    let lastPid = null;
    try { lastPid = localStorage.getItem('cad2map_last_project_id'); } catch {}
    if (lastPid) {
      setProjectStatus('Ready. Upload a file, or click Projects to reopen a saved project.');
    }
  }

  // -------------------- INIT --------------------
  initMap();
  renderFloorList();
  setMode('indoor');
  // -------------------- TRACE PLAN MODE (image background) --------------------
  function ensureTraceData() {
    if (state.data) return;
    state.data = { type: 'FeatureCollection', features: [], cad: { layers: [], bounds: [0,0,1200,800], feature_count: 0, skipped: {}, source_epsg: null, coordinate_mode: 'indoor', rotation_deg: 0 } };
  }
  function clearTraceImage() {
    if (state.imageOverlay && state.map) { state.map.removeLayer(state.imageOverlay); }
    state.imageOverlay = null;
    const inp = $('traceImage'); if (inp) inp.value = '';
  }
  async function loadTraceImage(file) {
    if (!file) return;
    if (state.mode !== 'indoor') { setMode('indoor'); }
    if (!state.map) render({ type:'FeatureCollection', features: [], cad: { layers: [], bounds: [0,0,1200,800], feature_count: 0, skipped: {}, source_epsg: null, coordinate_mode: 'indoor', rotation_deg: 0 } });
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const w = img.naturalWidth || 1200;
      const h = img.naturalHeight || 800;
      // place image in indoor canvas coords (y increases downward in SVG-like indoor mode? no: indoor uses CRS.Simple with [y,x])
      // We'll place it as bounds [[0,0],[h,w]] in [lat,lng]=[y,x] space
      const bounds = [[0,0],[h,w]];
      if (state.imageOverlay) { try { state.map.removeLayer(state.imageOverlay); } catch {} }
      state.imageOverlay = L.imageOverlay(url, bounds, { opacity: 0.75 }).addTo(state.map);
      state.imageOverlay.bringToBack();
      ensureTraceData();
      // fit bounds
      try { state.map.fitBounds(bounds, { padding:[20,20] }); } catch {}
      setStatus('Image loaded. Use "Draw store polygon" to trace stores, then name them and build the directory.');
    };
    img.onerror = () => setStatus('Could not load image.', true);
    img.src = url;
  }
  const traceImageInput = document.getElementById('traceImage');
  if (traceImageInput) traceImageInput.addEventListener('change', (e) => { const f = e.target.files && e.target.files[0]; if (f) loadTraceImage(f); });
  const clearTraceBtn = document.getElementById('clearTraceImageBtn');
  if (clearTraceBtn) clearTraceBtn.addEventListener('click', () => { clearTraceImage(); setStatus('Trace image cleared.'); });
  const aiTraceBtn = document.getElementById('aiTraceBtn');
  if (aiTraceBtn) aiTraceBtn.addEventListener('click', async () => {
    const statusEl = document.getElementById('aiTraceStatus');
    const inp = document.getElementById('traceImage');
    const file = inp && inp.files && inp.files[0];
    if (!file) { if (statusEl) statusEl.textContent = 'Load an image first.'; return; }
    if (statusEl) statusEl.textContent = 'Requesting AI suggestions...';
    try {
      const fd = new FormData();
      fd.append('file', file);
      const r = await fetch('/api/trace-suggest', { method: 'POST', body: fd });
      const j = await r.json().catch(()=> ({}));
      if (!r.ok) throw new Error(j.detail || 'AI suggestion failed');
      const suggestions = Array.isArray(j.suggestions) ? j.suggestions : [];
      if (!suggestions.length) { if (statusEl) statusEl.textContent = 'No suggestions returned.'; return; }
      const ok = confirm(`AI suggested ${suggestions.length} shape(s). Apply them to the plan? You can edit/delete after applying.`);
      if (!ok) { if (statusEl) statusEl.textContent = 'Suggestions cancelled.'; return; }
      ensureTraceData();
      for (const s of suggestions) {
        if (!s || !s.geometry) continue;
        const feat = { type:'Feature', properties: { ...(s.properties||{}), _kind: s.properties?.kind || 'store', _floor: state.floorName || 'L1' }, geometry: s.geometry };
        state.data.features.push(feat);
      }
      render(state.data);
      if (statusEl) statusEl.textContent = `Applied ${suggestions.length} suggestion(s). Review and edit them before building.`;
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message;
    }
  });

  setStatus('Ready. Upload a DXF/DWG and convert.');
  initFromUrlOrLast();
})();




