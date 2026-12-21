/**
 * Reusable 3D asset library.
 *
 * Loads the asset manifest, lazily loads GLB models through the vendored
 * GLTFLoader, caches them by asset id and disposes GPU resources properly.
 * Assets are illustrative objects and never merge into CAD geometry.
 */
import { GLTFLoader } from './vendor/GLTFLoader.js';

export const DEFAULT_ASSET_BASE = '/static/assets/';

/** Fetch and validate the asset manifest. */
export async function loadAssetManifest(baseUrl = DEFAULT_ASSET_BASE) {
  const url = String(baseUrl || DEFAULT_ASSET_BASE);
  const res = await fetch(url.replace(/\/?$/, '/') + 'manifest.json', { cache: 'no-store' });
  if (!res.ok) throw new Error('Asset manifest not found (' + res.status + ')');
  const manifest = await res.json();
  if (!manifest || !Array.isArray(manifest.assets)) throw new Error('Asset manifest is invalid');
  return { ...manifest, baseUrl: url };
}

/**
 * Create an asset library around a manifest.
 * load(id) -> Promise<{id, meta, scene, animations}> (cached)
 * preload(ids) loads several assets, ignoring failures
 * get(id) returns an already loaded entry or null
 */
export function createAssetLibrary(manifest) {
  const baseUrl = (manifest && manifest.baseUrl) || DEFAULT_ASSET_BASE;
  const loader = new GLTFLoader();
  const byId = new Map(((manifest && manifest.assets) || []).map(a => [String(a.id), a]));
  const pending = new Map();
  const loaded = new Map();
  const listeners = new Set();

  const notify = id => { for (const fn of listeners) { try { fn(id); } catch (_) { /* listener errors are isolated */ } } };

  function load(id) {
    const key = String(id);
    if (pending.has(key)) return pending.get(key);
    const meta = byId.get(key);
    if (!meta) return Promise.reject(new Error('Unknown asset: ' + key));
    if (!meta.glb) return Promise.reject(new Error('Asset has no GLB file: ' + key));
    const promise = new Promise((resolve, reject) => {
      loader.load(baseUrl.replace(/\/?$/, '/') + meta.glb, gltf => {
        const entry = { id: key, meta, scene: gltf.scene, animations: gltf.animations || [] };
        loaded.set(key, entry);
        notify(key);
        resolve(entry);
      }, undefined, err => {
        pending.delete(key);
        reject(err instanceof Error ? err : new Error('Failed to load asset ' + key));
      });
    });
    pending.set(key, promise);
    return promise;
  }

  async function preload(ids) {
    const unique = [...new Set((ids || []).map(String))].filter(id => byId.has(id));
    return Promise.allSettled(unique.map(load));
  }

  function get(id) { return loaded.get(String(id)) || null; }

  function list(category) {
    return [...byId.values()].filter(a => !category || a.category === category);
  }

  function categories() {
    return [...new Set([...byId.values()].map(a => a.category))].sort();
  }

  function dispose() {
    for (const entry of loaded.values()) disposeObject3D(entry.scene);
    loaded.clear();
    pending.clear();
  }

  return {
    manifest, byId, load, preload, get, list, categories, dispose,
    subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
  };
}

/** Dispose all geometries, materials and textures under an Object3D. */
export function disposeObject3D(root) {
  if (!root || !root.traverse) return;
  root.traverse(o => {
    if (o.geometry) o.geometry.dispose();
    const mats = Array.isArray(o.material) ? o.material : (o.material ? [o.material] : []);
    for (const m of mats) {
      for (const key of Object.keys(m)) {
        const v = m[key];
        if (v && v.isTexture) v.dispose();
      }
      m.dispose();
    }
  });
}
