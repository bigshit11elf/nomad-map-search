"""
Map Search — search service for PMTiles map data.
Indexes named features from PMTiles files into SQLite FTS5.
Supports per-file incremental indexing with background processing.

Modified in this fork, see "Changes in this fork" in README.md.
"""

import http.client
import json
import os
import shutil
import sqlite3
import struct
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlparse, quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request as FastAPIRequest
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
import uvicorn

from indexer import init_db, rebuild_fts, fts_is_complete, compute_diff, remove_file_from_index
from indexer import read_bounds, index_single_file, scan_pmtiles_dir, get_indexed_files
from indexer import has_search_indexes, build_search_indexes, drop_search_indexes
from search import Filters, search

INDEX_DIR = os.environ.get("INDEX_DIR", "/data/index")
PMTILES_DIR = os.environ.get("PMTILES_DIR", "/data/pmtiles")
DB_PATH = os.path.join(INDEX_DIR, "map_search.db")
NEW_DB_PATH = DB_PATH + ".new"
NOMAD_HOST = os.environ.get("NOMAD_HOST", "localhost:8080")

app = FastAPI(title="Map Search", version="1.0.0")


def require_same_origin(request: FastAPIRequest):
    """Keep other websites open in a visitor's browser from changing the index."""
    site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    if site:
        allowed = site in ("same-origin", "none")
    else:   # browsers omit Sec-Fetch-Site on plain http
        allowed = origin is None or urlparse(origin).netloc == request.headers.get("host")
    if not allowed:
        raise HTTPException(status_code=403, detail="Cross-site request refused")


# ── Database access ────────────────────────────────────────────────────────

_db_cond = threading.Condition()
_db_users = 0
_db_swapping = False


@contextmanager
def open_db():
    """Connection to the live index; waits while the index is being replaced."""
    global _db_users
    with _db_cond:
        _db_cond.wait_for(lambda: not _db_swapping)
        _db_users += 1
    conn = None
    try:
        conn = init_db(DB_PATH)
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        if conn:
            conn.close()
        with _db_cond:
            _db_users -= 1
            _db_cond.notify_all()


def _remove_db(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)


def _swap_in_new_db():
    """Replace the live index with the new one once no connection is open."""
    global _db_swapping
    with _db_cond:
        _db_swapping = True
        try:
            _db_cond.wait_for(lambda: _db_users == 0)
            # Fold leftover WAL data into the main files: a WAL that stays
            # behind would be applied to the wrong database.
            for path in (DB_PATH, NEW_DB_PATH):
                conn = sqlite3.connect(path)
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                conn.close()
                if busy or os.path.exists(path + "-wal"):
                    raise RuntimeError("Index is in use by another program")
            os.replace(NEW_DB_PATH, DB_PATH)
        finally:
            _db_swapping = False
            _db_cond.notify_all()


# ── Background indexer state ───────────────────────────────────────────────

indexer_state = {
    "status": "idle",          # idle | indexing | cancelling
    "current_file": None,
    "current_pct": 0,
    "current_message": "",
    "queue": [],               # files remaining
    "completed": [],           # files finished this run
    "errors": [],
    "started_at": None,
}
indexer_lock = threading.Lock()
indexer_cancel = threading.Event()


def _set_progress(pct, message):
    with indexer_lock:
        indexer_state["current_pct"] = pct
        indexer_state["current_message"] = message


def _run_upgrade():
    """Background thread: repair the index or add missing search indexes."""
    message = "Complete"
    try:
        with open_db() as conn:
            if not fts_is_complete(conn):
                _set_progress(95, "Repairing search index...")
                rebuild_fts(conn)
            build_search_indexes(conn, _set_progress)
    except Exception as e:
        message = f"Search index upgrade failed: {e}"
        with indexer_lock:
            indexer_state["errors"].append(message)
    finally:
        with indexer_lock:
            indexer_state["status"] = "idle"
            indexer_state["current_pct"] = 100
            indexer_state["current_message"] = message
        indexer_cancel.clear()


def start_upgrade_if_needed():
    """Clean up after a crash; complete indexes from older versions."""
    _remove_db(NEW_DB_PATH)
    with open_db() as conn:
        ready = fts_is_complete(conn) and has_search_indexes(conn)
    if ready:
        return
    with indexer_lock:
        indexer_state["status"] = "indexing"
        indexer_state["started_at"] = time.time()
        indexer_state["current_message"] = "Upgrading search index..."
    threading.Thread(target=_run_upgrade, daemon=True).start()


class IndexingCancelled(Exception):
    pass


def _check_cancelled():
    if indexer_cancel.is_set():
        raise IndexingCancelled()


def _prepare_new_db(full_rebuild):
    """Create the new index: empty for a rebuild, else a copy of the live one."""
    _remove_db(NEW_DB_PATH)
    needed = os.path.getsize(DB_PATH) * (1.5 if full_rebuild else 2)
    free = shutil.disk_usage(INDEX_DIR).free
    if free < needed:
        raise RuntimeError(f"Not enough disk space: {needed / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free")
    if not full_rebuild:
        _set_progress(0, "Copying current index...")
        with open_db() as live:
            copy = sqlite3.connect(NEW_DB_PATH)
            try:
                live.backup(copy, pages=20000, sleep=0, progress=lambda *_: _check_cancelled())
            finally:
                copy.close()
    return init_db(NEW_DB_PATH)


def _index_files(conn, files):
    """Index files into `conn`. Returns the names of those that failed."""
    failed = []
    for i, filename in enumerate(files):
        _check_cancelled()
        prefix = f"[{i+1}/{len(files)}] "
        with indexer_lock:
            indexer_state["current_file"] = filename
        _set_progress(0, prefix + f"Starting {filename}")
        try:
            count = index_single_file(
                os.path.join(PMTILES_DIR, filename), conn,
                lambda pct, msg: _set_progress(pct, prefix + msg), indexer_cancel.is_set)
            _check_cancelled()
            with indexer_lock:
                indexer_state["completed"].append({"file": filename, "features": count})
        except IndexingCancelled:
            raise
        except Exception as e:
            conn.rollback()
            remove_file_from_index(conn, filename)
            failed.append(filename)
            with indexer_lock:
                indexer_state["errors"].append(f"{filename}: {e}")
        with indexer_lock:
            if filename in indexer_state["queue"]:
                indexer_state["queue"].remove(filename)
    return failed


def _run_indexer(files_to_index, files_to_remove, full_rebuild):
    """Background thread: build a new index next to the live one, then swap.

    The live index stays searchable and is untouched if anything goes wrong.
    """
    message = "Complete"
    conn = None
    try:
        with open_db() as live:
            previous = get_indexed_files(live)
        conn = _prepare_new_db(full_rebuild)
        drop_search_indexes(conn)
        for filename in files_to_remove:
            remove_file_from_index(conn, filename)

        failed = _index_files(conn, files_to_index)
        lost = [f for f in failed if previous.get(f, {}).get("feature_count")]
        if lost:
            raise RuntimeError("could not read " + ", ".join(lost))

        _set_progress(95, "Building search index...")
        rebuild_fts(conn)
        _check_cancelled()
        build_search_indexes(conn, _set_progress)
        conn.close()
        conn = None
        _check_cancelled()
        _swap_in_new_db()
        if failed:
            message = "Done, but could not read " + ", ".join(failed)
    except IndexingCancelled:
        message = "Cancelled, previous index kept"
    except Exception as e:
        message = f"Failed, previous index kept: {e}"
        with indexer_lock:
            indexer_state["errors"].append(message)
    finally:
        try:
            if conn:
                conn.close()
            _remove_db(NEW_DB_PATH)
        except Exception as e:
            message += f" (cleanup failed: {e})"
        with indexer_lock:
            indexer_state["status"] = "idle"
            indexer_state["current_file"] = None
            indexer_state["queue"] = []
            indexer_state["current_pct"] = 100 if message == "Complete" else 0
            indexer_state["current_message"] = message
            indexer_cancel.clear()


def start_indexing(files, remove=(), full_rebuild=False):
    """Start background indexing. Returns False if already running."""
    with indexer_lock:
        if indexer_state["status"] != "idle":
            return False
        indexer_state["status"] = "indexing"
        indexer_state["queue"] = list(files)
        indexer_state["completed"] = []
        indexer_state["errors"] = []
        indexer_state["started_at"] = time.time()
        indexer_state["current_pct"] = 0
        indexer_state["current_message"] = "Starting..."
        indexer_cancel.clear()
    t = threading.Thread(target=_run_indexer, args=(files, remove, full_rebuild), daemon=True)
    t.start()
    return True


# ── HTML UI ────────────────────────────────────────────────────────────────

SEARCH_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Map Search</title>
<link rel="stylesheet" href="/static/maplibre-gl.css">
<script src="/static/maplibre-gl.js"></script>
<script src="/static/pmtiles.js"></script>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #1a1a2e; color: #e0e0e0; height: 100vh; display: flex; overflow: hidden; }

  #panel { width: 380px; min-width: 380px; height: 100vh; display: flex; flex-direction: column;
           background: #1a1a2e; border-right: 1px solid #2a2a4a; z-index: 2; }
  #panel-header { padding: 1rem; }
  #panel-header h1 { color: #64ffda; font-size: 1.25rem; margin-bottom: 0.75rem; }
  .search-box { display: flex; flex-wrap: wrap; gap: 0.5rem; }
  #filters { flex: 1 0 100%; font-size: 0.85rem; color: #aaa; }
  #filters summary { cursor: pointer; padding: 0.2rem 0; }
  #filters summary:hover { color: #64ffda; }
  #filters label { display: flex; align-items: center; justify-content: space-between; margin-top: 0.4rem; }
  #filters select { width: 55%; padding: 0.4rem; }
  #filters input { width: 1.1rem; height: 1.1rem; accent-color: #64ffda; }
  #filter-info { color: #64ffda; }
  .note { color: #f0c674; font-size: 0.8rem; padding-bottom: 0.5rem; }
  #btn-search { padding: 0.6rem 1rem; border: none; border-radius: 6px; background: #64ffda;
    color: #1a1a2e; font-size: 0.95rem; font-weight: 600; cursor: pointer; }
  #btn-search:hover { background: #8fffe5; }
  input[type="text"] { flex: 1; min-width: 0; padding: 0.6rem 0.75rem; border: 1px solid #333;
    border-radius: 6px; background: #16213e; color: #e0e0e0; font-size: 0.95rem; outline: none; }
  input[type="text"]:focus { border-color: #64ffda; }
  select { padding: 0.6rem; border: 1px solid #333; border-radius: 6px;
    background: #16213e; color: #e0e0e0; font-size: 0.85rem; outline: none; cursor: pointer; }
  #results-container { flex: 1; overflow-y: auto; padding: 0 1rem 1rem; }
  .result { background: #16213e; border: 1px solid #2a2a4a; border-radius: 8px;
    padding: 0.6rem 0.75rem; margin-bottom: 0.4rem; cursor: pointer; transition: all 0.2s; }
  .result:hover { border-color: #64ffda; background: #1c2a4a; }
  .result.active { border-color: #64ffda; background: #1c3a4a; }
  .result-name { font-weight: 600; color: #fff; font-size: 0.95rem; }
  .result-meta { font-size: 0.8rem; color: #888; margin-top: 0.2rem; }
  .result-coords { font-size: 0.75rem; color: #64ffda; font-family: monospace; }
  .tag { display: inline-block; padding: 0.1rem 0.4rem; border-radius: 4px;
    font-size: 0.7rem; margin-right: 0.3rem; font-weight: 500; }
  .tag-places { background: #1b4332; color: #95d5b2; }
  .tag-roads { background: #3a2d1a; color: #f0c674; }
  .tag-pois { background: #1a2744; color: #7ec8e3; }
  .tag-water { background: #1a2740; color: #5dade2; }
  .tag-earth { background: #2d2d1a; color: #c4b078; }
  .stats { text-align: center; color: #555; font-size: 0.8rem; padding: 0.5rem; }
  .empty { text-align: center; color: #666; padding: 2rem 1rem; }

  #map { flex: 1; height: 100vh; }

  .search-marker {
    width: 24px; height: 24px; border-radius: 50%;
    background: #64ffda; border: 3px solid #fff;
    box-shadow: 0 2px 8px rgba(0,0,0,0.4); cursor: pointer;
  }

  .maplibregl-popup-content { color: #222; }

  /* Index management */
  #index-bar { padding: 0.5rem 1rem; border-top: 1px solid #2a2a4a; font-size: 0.8rem; }
  #index-bar .idx-row { display: flex; align-items: center; gap: 0.5rem; margin-bottom: 0.4rem; }
  #index-bar button { padding: 0.3rem 0.6rem; border: 1px solid #333; border-radius: 4px;
    background: #16213e; color: #e0e0e0; font-size: 0.75rem; cursor: pointer; transition: all 0.15s; }
  #index-bar button:hover { border-color: #64ffda; color: #64ffda; }
  #index-bar button:disabled { opacity: 0.4; cursor: not-allowed; }
  #index-bar button.danger { border-color: #5a2a2a; }
  #index-bar button.danger:hover { border-color: #ff6b6b; color: #ff6b6b; }
  .progress-bar { flex: 1; height: 6px; background: #16213e; border-radius: 3px; overflow: hidden; }
  .progress-fill { height: 100%; background: #64ffda; transition: width 0.3s; border-radius: 3px; }
  .idx-status { color: #888; font-size: 0.75rem; }
  .idx-label { color: #aaa; }
  .idx-count { color: #64ffda; font-family: monospace; }
  .idx-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .idx-dot.green { background: #64ffda; }
  .idx-dot.yellow { background: #f0c674; animation: pulse 1s infinite; }
  .idx-dot.red { background: #ff6b6b; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }

  @media (max-width: 768px) {
    body { flex-direction: column; }
    #panel { width: 100%; min-width: 100%; height: 45vh; border-right: none; border-bottom: 1px solid #2a2a4a; }
    #map { height: 55vh; }
  }
</style>
</head>
<body>

<div id="panel">
  <div id="panel-header">
    <h1>Map Search</h1>
    <form class="search-box" id="search-form">
      <input type="text" id="q" placeholder="e.g. Hauptstraße, Köln" autofocus>
      <button type="submit" id="btn-search">Search</button>
      <details id="filters">
        <summary>Filters <span id="filter-info"></span></summary>
        <label>Type
          <select id="layer">
            <option value="">All</option>
            <option value="places">Places</option>
            <option value="roads">Roads</option>
            <option value="pois">POIs</option>
            <option value="water">Water</option>
            <option value="earth">Earth</option>
          </select>
        </label>
        <label>Radius around place
          <select id="radius">
            <option value="">Automatic</option>
            <option value="5">5 km</option>
            <option value="10">10 km</option>
            <option value="25">25 km</option>
            <option value="50">50 km</option>
          </select>
        </label>
        <label><span>Only within the municipality</span> <input type="checkbox" id="inside" checked></label>
      </details>
    </form>
  </div>
  <div id="results-container">
    <div class="empty" id="placeholder">Type to search places, streets, and points of interest</div>
  </div>

  <div id="index-bar">
    <div class="idx-row">
      <span class="idx-dot green" id="idx-dot"></span>
      <span class="idx-label" id="idx-summary">Loading...</span>
      <span style="flex:1"></span>
      <button id="btn-sync" title="Index new/changed map packages">Sync</button>
      <button id="btn-rebuild" class="danger" title="Rebuild the index from scratch">Rebuild</button>
      <button id="btn-cancel" style="display:none" title="Cancel current indexing">Cancel</button>
    </div>
    <div class="idx-row" id="progress-row" style="display:none;">
      <div class="progress-bar"><div class="progress-fill" id="progress-fill" style="width:0%"></div></div>
    </div>
    <div class="idx-status" id="idx-status"></div>
  </div>
</div>

<div id="map"></div>

<script>
const protocol = new pmtiles.Protocol();
maplibregl.addProtocol('pmtiles', protocol.tile);

let map, marker = null, activeResult = null;

async function initMap() {
  let style;
  try {
    const res = await fetch('/api/map/styles');
    style = await res.json();
  } catch(e) {
    style = { version: 8, sources: {}, layers: [
      { id: 'background', type: 'background', paint: { 'background-color': '#e2dfda' } }
    ]};
  }
  map = new maplibregl.Map({ container: 'map', style, center: [-79.4, 37.8], zoom: 7 });
  fetch('/api/map/bounds').then(r => r.json()).then(data => {
    if (data.bounds && !marker) map.fitBounds(data.bounds, { padding: 20, animate: false });
  }).catch(() => {});
  map.addControl(new maplibregl.NavigationControl(), 'top-right');
}

function flyTo(lat, lng, name, kind) {
  if (!map) return;
  let zoom = 14;
  if (kind === 'country') zoom = 5;
  else if (kind === 'state' || kind === 'region') zoom = 7;
  else if (kind === 'county') zoom = 10;
  else if (kind === 'locality') zoom = 13;
  else if (kind === 'neighbourhood' || kind === 'macrohood') zoom = 15;
  map.flyTo({ center: [lng, lat], zoom, speed: 1.5 });
  if (marker) marker.remove();
  const el = document.createElement('div');
  el.className = 'search-marker';
  marker = new maplibregl.Marker({ element: el })
    .setLngLat([lng, lat])
    .setPopup(new maplibregl.Popup({ offset: 16 }).setText(name))
    .addTo(map);
  marker.togglePopup();
}

// Search
const q = document.getElementById('q');
const layerSel = document.getElementById('layer');
const radiusSel = document.getElementById('radius');
const insideBox = document.getElementById('inside');
const resultsContainer = document.getElementById('results-container');

function esc(s) { const d = document.createElement('div'); d.textContent = s; return d.innerHTML.replace(/"/g, '&quot;'); }
let searchSeq = 0;

function search() {
  const val = q.value.trim();
  const seq = ++searchSeq;
  if (!val) {
    resultsContainer.innerHTML = '<div class="empty">Type to search places, streets, and points of interest</div>';
    if (marker) { marker.remove(); marker = null; }
    return;
  }
  resultsContainer.innerHTML = '<div class="empty">Searching...</div>';
  let url = '/api/search?q=' + encodeURIComponent(val) + '&limit=30';
  if (layerSel.value) url += '&layer=' + layerSel.value;
  if (radiusSel.value) url += '&radius=' + radiusSel.value;
  if (insideBox.checked) url += '&inside=true';
  fetch(url).then(r => r.json()).then(data => {
    if (seq !== searchSeq) return;  // a newer search is already running
    if (data.error) { resultsContainer.innerHTML = '<div class="empty">' + esc(data.error) + '</div>'; return; }
    if (data.count === 0) { resultsContainer.innerHTML = '<div class="empty">No results for "' + esc(val) + '"'
      + (val.includes(',') ? '<br>Try a neighbouring town or just the street name.' : '') + '</div>'; return; }
    let note = '';
    if (radiusSel.value && !data.place) note = 'The radius only applies to searches with a place, e.g. Hauptstraße, Köln.';
    else if (insideBox.checked && data.place && !data.place.boundary) note = 'No municipality boundary for ' + esc(data.place.name) + ', showing hits by distance.';
    else if (data.place && data.place.fallback) note = 'No hits within ' + esc(data.place.name) + ', showing the surroundings.';
    if (note) note = '<div class="note">' + note + '</div>';
    resultsContainer.innerHTML = note + data.results.map((r, i) => {
      const pop = r.population ? ' &middot; pop. ' + r.population.toLocaleString() : '';
      const title = r.name + (r.place ? ' – ' + r.place : '');
      const dist = r.distance_km != null ? ' &middot; ' + r.distance_km.toFixed(1) + ' km from ' + esc(data.place.name) + ' centre' : '';
      return '<div class="result" data-lat="'+r.lat+'" data-lng="'+r.lng+'" data-name="'+esc(title)+'" data-kind="'+(r.kind||'')+'">'
        + '<div class="result-name">' + esc(title) + '</div>'
        + '<div class="result-meta"><span class="tag tag-' + r.layer + '">' + r.layer + '</span>'
        + (r.kind ? esc(r.kind) : '') + pop + dist + '</div>'
        + '<div class="result-coords">' + r.lat.toFixed(5) + ', ' + r.lng.toFixed(5) + '</div>'
        + '</div>';
    }).join('');
    resultsContainer.querySelectorAll('.result').forEach(el => {
      el.addEventListener('click', () => {
        if (activeResult) activeResult.classList.remove('active');
        el.classList.add('active');
        activeResult = el;
        flyTo(parseFloat(el.dataset.lat), parseFloat(el.dataset.lng), el.dataset.name, el.dataset.kind);
      });
    });
  }).catch(() => {
    if (seq === searchSeq) resultsContainer.innerHTML = '<div class="empty">Search failed. Is the server reachable?</div>';
  });
}

document.getElementById('search-form').addEventListener('submit', (e) => { e.preventDefault(); search(); });
[layerSel, radiusSel, insideBox].forEach(el => el.addEventListener('change', () => {
  document.getElementById('filter-info').textContent = [
    layerSel.value && layerSel.selectedOptions[0].text,
    radiusSel.value && radiusSel.selectedOptions[0].text,
    !insideBox.checked && 'with surroundings'
  ].filter(Boolean).map(t => '· ' + t).join(' ');
  if (q.value.trim()) search();
}));

// ── Index management ──────────────────────────────────────────────────────
const btnSync = document.getElementById('btn-sync');
const btnRebuild = document.getElementById('btn-rebuild');
const btnCancel = document.getElementById('btn-cancel');
const idxDot = document.getElementById('idx-dot');
const idxSummary = document.getElementById('idx-summary');
const idxStatus = document.getElementById('idx-status');
const progressRow = document.getElementById('progress-row');
const progressFill = document.getElementById('progress-fill');

let statusPollTimer = null;

function updateIndexUI(data) {
  const s = data.indexer;
  const isRunning = s.status !== 'idle';

  btnSync.disabled = isRunning;
  btnRebuild.disabled = isRunning;
  btnCancel.style.display = isRunning ? 'inline-block' : 'none';

  if (isRunning) {
    idxDot.className = 'idx-dot yellow';
    progressRow.style.display = 'flex';
    progressFill.style.width = s.current_pct + '%';
    idxStatus.textContent = s.current_message;
  } else {
    progressRow.style.display = 'none';
    idxStatus.textContent = s.current_message && s.current_message !== 'Complete' ? s.current_message : '';
    idxDot.className = 'idx-dot green';
  }

  // Summary line
  const totalFeatures = data.total_features || 0;
  const filesIndexed = data.indexed_count || 0;
  const filesOnDisk = data.on_disk_count || 0;
  const newAvailable = data.new_available || 0;

  let summary = filesIndexed + '/' + filesOnDisk + ' packages indexed';
  summary += ' &middot; <span class="idx-count">' + totalFeatures.toLocaleString() + '</span> features';
  if (newAvailable > 0) {
    summary += ' &middot; <span style="color:#f0c674">' + newAvailable + ' new</span>';
  }
  idxSummary.innerHTML = summary;

  // Poll while indexing
  if (isRunning && !statusPollTimer) {
    statusPollTimer = setInterval(pollStatus, 1500);
  } else if (!isRunning && statusPollTimer) {
    clearInterval(statusPollTimer);
    statusPollTimer = null;
  }
}

function pollStatus() {
  fetch('/api/index/status').then(r => r.json()).then(updateIndexUI).catch(() => {});
}

btnSync.addEventListener('click', () => {
  if (!confirm('Index new and changed map packages?')) return;
  fetch('/api/index/sync', { method: 'POST' }).then(r => r.json()).then(data => {
    if (data.error) { idxStatus.textContent = data.error; return; }
    idxStatus.textContent = data.message;
    pollStatus();
    if (!statusPollTimer) statusPollTimer = setInterval(pollStatus, 1500);
  });
});

btnRebuild.addEventListener('click', () => {
  if (!confirm('Rebuild the search index from all map packages? This may take a while. The current index stays usable until then.')) return;
  fetch('/api/index/rebuild', { method: 'POST' }).then(r => r.json()).then(data => {
    if (data.error) { idxStatus.textContent = data.error; return; }
    idxStatus.textContent = data.message;
    pollStatus();
    if (!statusPollTimer) statusPollTimer = setInterval(pollStatus, 1500);
  });
});

btnCancel.addEventListener('click', () => {
  fetch('/api/index/cancel', { method: 'POST' }).then(r => r.json()).then(data => {
    idxStatus.textContent = data.message;
  });
});

// Initial load
initMap();
pollStatus();
</script>
</body>
</html>"""


# ── Routes ─────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def index():
    return SEARCH_HTML


# ── Proxy ──────────────────────────────────────────────────────────────────

def _proxy_nomad(path: str, request: FastAPIRequest) -> Response:
    parsed = urlparse(f"http://{NOMAD_HOST}")
    host = parsed.hostname
    port = parsed.port or 80
    headers = {}
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    if_none_match = request.headers.get("if-none-match")
    if if_none_match:
        headers["If-None-Match"] = if_none_match
    try:
        conn = http.client.HTTPConnection(host, port, timeout=30)
        encoded_path = quote(f"/{path}", safe="/:@!$&'()*+,;=-._~?#[]")
        conn.request("GET", encoded_path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        content_type = resp.getheader("Content-Type", "application/octet-stream")
        resp_headers = {}
        for h in ("Content-Range", "Accept-Ranges", "Content-Length", "ETag", "Cache-Control"):
            val = resp.getheader(h)
            if val:
                resp_headers[h] = val
        conn.close()
        return Response(content=body, status_code=resp.status, media_type=content_type, headers=resp_headers)
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": str(e)})


@app.get("/api/map/styles")
def map_styles(request: FastAPIRequest):
    try:
        parsed = urlparse(f"http://{NOMAD_HOST}")
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=10)
        conn.request("GET", "/api/maps/styles")
        resp = conn.getresponse()
        styles = json.loads(resp.read())
        conn.close()
        for source_name, source in styles.get("sources", {}).items():
            src_url = source.get("url", "")
            if src_url.startswith("pmtiles://"):
                path = src_url.split(f"{NOMAD_HOST}/", 1)[-1]
                source["url"] = f"pmtiles:///proxy/{path}"
        for key in ("sprite", "glyphs"):
            val = styles.get(key, "")
            if NOMAD_HOST in val:
                styles[key] = val.replace(f"http://{NOMAD_HOST}/", "/proxy/")
        return JSONResponse(content=styles)
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": str(e)})


@app.get("/api/map/bounds")
def map_bounds():
    """Area covered by the installed maps as [west, south, east, north]."""
    boxes = []
    for filename in scan_pmtiles_dir(PMTILES_DIR):
        try:
            with open(os.path.join(PMTILES_DIR, filename), "rb") as f:
                box = read_bounds(f)
        except (OSError, ValueError, struct.error):
            continue
        if 0 < box[2] - box[0] < 300 and box[1] < box[3]:     # skip world maps
            boxes.append(box)
    if not boxes:
        return {"bounds": None}
    west, south, east, north = zip(*boxes)
    return {"bounds": [min(west), min(south), max(east), max(north)]}


@app.get("/proxy/{path:path}")
def proxy(path: str, request: FastAPIRequest):
    return _proxy_nomad(path, request)


# ── Search ─────────────────────────────────────────────────────────────────

@app.get("/api/search")
def search_api(
    q: str = Query(..., min_length=1, description="Search query"),
    limit: int = Query(20, ge=1, le=100),
    layer: str = Query(None),
    radius: float = Query(None, ge=1, le=50, description="Radius around the place in km"),
    inside: bool = Query(False, description="Only hits within the municipality, unless there are none"),
):
    if not os.path.exists(DB_PATH):
        return {"query": q, "count": 0, "results": []}
    try:
        with open_db() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'features_fts'").fetchone():
                return {"query": q, "count": 0, "results": [], "note": "Index is being built"}
            results, place = search(conn, q, limit, layer, Filters(radius, inside, PMTILES_DIR))
        return {"query": q, "count": len(results), "place": place, "results": results}
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


# ── Index management ───────────────────────────────────────────────────────

@app.get("/api/index/status")
def index_status():
    on_disk = scan_pmtiles_dir(PMTILES_DIR)
    with open_db() as conn:
        indexed = get_indexed_files(conn)
        to_add, to_remove, _ = compute_diff(PMTILES_DIR, conn)
        total_features = conn.execute("SELECT COUNT(*) FROM features").fetchone()[0]

    indexed_details = []
    for fname, info in indexed.items():
        indexed_details.append({
            "filename": fname,
            "feature_count": info["feature_count"],
            "indexed_at": info["indexed_at"],
            "still_on_disk": fname in on_disk,
        })

    with indexer_lock:
        state_copy = {
            "status": indexer_state["status"],
            "current_file": indexer_state["current_file"],
            "current_pct": indexer_state["current_pct"],
            "current_message": indexer_state["current_message"],
            "queue": list(indexer_state["queue"]),
            "completed": list(indexer_state["completed"]),
            "errors": list(indexer_state["errors"]),
        }

    return {
        "indexer": state_copy,
        "total_features": total_features,
        "on_disk_count": len(on_disk),
        "indexed_count": len(indexed),
        "new_available": len(to_add),
        "stale_count": len(to_remove),
        "indexed_files": indexed_details,
    }


@app.post("/api/index/sync", dependencies=[Depends(require_same_origin)])
def index_sync():
    """Index new and changed files, drop deleted ones."""
    with open_db() as conn:
        to_add, to_remove, _ = compute_diff(PMTILES_DIR, conn)

    if not to_add and not to_remove:
        return {"message": "Everything is up to date", "new_files": 0}

    if not start_indexing(to_add, to_remove):
        return JSONResponse(status_code=409, content={"error": "Indexing is already in progress"})

    message = f"Indexing {len(to_add)} file(s)"
    if to_remove:
        message += f", removing {len(to_remove)}"
    return {"message": message, "files": to_add}


@app.post("/api/index/rebuild", dependencies=[Depends(require_same_origin)])
def index_rebuild():
    """Build a new index from all files on disk, then replace the old one."""
    on_disk = scan_pmtiles_dir(PMTILES_DIR)
    if not on_disk:
        return {"message": "No PMTiles files found", "files": []}

    files = sorted(on_disk.keys())
    ok = start_indexing(files, full_rebuild=True)
    if not ok:
        return JSONResponse(status_code=409, content={"error": "Indexing is already in progress"})

    return {"message": f"Rebuilding index from {len(files)} file(s)", "files": files}


@app.post("/api/index/cancel", dependencies=[Depends(require_same_origin)])
def index_cancel():
    """Cancel a running indexing operation."""
    with indexer_lock:
        if indexer_state["status"] != "indexing":
            return {"message": "Nothing to cancel"}
        indexer_state["status"] = "cancelling"
    indexer_cancel.set()
    return {"message": "Cancellation requested"}


@app.get("/health")
def health():
    with indexer_lock:
        status = indexer_state["status"]
    if status == "indexing":
        return {"status": "indexing"}
    if os.path.exists(DB_PATH):
        return {"status": "ok"}
    return {"status": "no_index"}


# ── Static files & Startup ─────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")

if __name__ == "__main__":
    os.makedirs(INDEX_DIR, exist_ok=True)
    start_upgrade_if_needed()
    uvicorn.run(app, host="0.0.0.0", port=8080)
