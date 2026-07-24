/* Helicopter Fleet Dashboard — live client.
 * Polls /api/aircraft and renders markers, trails, and the fleet panel. */
(() => {
  "use strict";

  const STATUS_COLOR = { live: "#3fb950", stale: "#d29922", no_signal: "#6e7681" };
  const TRAILS_MS = 10000; // how often to refresh breadcrumb history from the server

  let pollMs = 1000;
  let trailData = {}; // heli id -> [[lat, lon], ...] server-kept breadcrumb history
  const selected = new Set();   // heli ids to keep framed; all selected by default
  let selectionInit = false;    // becomes true once we've seeded the default selection
  let focusId = null;           // if set, camera centers on just this heli (map-click clears it)
  let focusJustSet = false;     // zoom in once when focus begins
  let lastFitKey = "";          // set of framed live ids, to avoid needless refits
  let lastAircraft = [];        // most recent snapshot, for instant re-render on toggle

  const markers = {}; // heli id -> L.Marker
  const trails = {};   // heli id -> { line: L.Polyline }

  // ---- Map ----------------------------------------------------------------
  const map = L.map("map", { zoomControl: true, worldCopyJump: true }).setView([39.5, -98.35], 4);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);

  // Click empty map -> stop focusing one heli and frame all selected again.
  map.on("click", () => { if (focusId) clearFocus(); });

  // ---- Helpers ------------------------------------------------------------
  // Escape feed-supplied text before putting it in HTML. ADS-B callsigns and
  // similar fields are attacker-influenceable (anyone can broadcast), so treat
  // every feed string as untrusted to prevent XSS.
  const esc = (s) =>
    String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );

  const fmt = (v, digits = 0, unit = "") =>
    v === null || v === undefined || Number.isNaN(v) ? "—" : `${Number(v).toFixed(digits)}${unit}`;

  const label = (ac) =>
    ac.id || ac.registration || (ac.callsign && ac.callsign.trim()) || (ac.hex || "").toUpperCase();

  const ageText = (ac) => {
    if (ac.age === null || ac.age === undefined) return "no fix";
    const a = ac.age;
    if (a < 60) return `${a.toFixed(0)}s ago`;
    if (a < 3600) return `${(a / 60).toFixed(0)}m ago`;
    return `${(a / 3600).toFixed(1)}h ago`;
  };

  // The 🚁 emoji is a side view with its nose to the LEFT. Rotate so the nose
  // follows the track (its underside/skids then run parallel to the direction
  // of travel), and mirror when that would leave it belly-up so skids stay down.
  const NOSE_OFFSET = 90; // degrees added to track to point a nose-left emoji along it
  function emojiTransform(track) {
    if (!Number.isFinite(track)) return "";
    let theta = ((track + NOSE_OFFSET) % 360 + 360) % 360;
    const bellyUp = theta > 90 && theta < 270;
    return `rotate(${theta}deg)` + (bellyUp ? " scaleY(-1)" : "");
  }

  function heliIcon(ac) {
    const status = ac.status || "no_signal";
    const color = STATUS_COLOR[status] || STATUS_COLOR.no_signal;
    const cs = ac.callsign?.trim() || ac.id || (ac.hex || "").toUpperCase();
    const alt = ac.on_ground ? "GND" : (ac.altitude != null ? `${Math.round(ac.altitude)} ft` : "— ft");
    const spd = ac.ground_speed != null ? `${Math.round(ac.ground_speed)} kt` : "— kt";
    const html = `
      <div class="heli-badge ${status}" style="--c:${color}">
        <div class="heli-emoji" style="transform: ${emojiTransform(ac.track)}">🚁</div>
        <div class="heli-bubble">
          <div class="bb-cs">${esc(cs)}</div>
          <div class="bb-line">▲ ${alt}</div>
          <div class="bb-line">➤ ${spd}</div>
        </div>
      </div>`;
    return L.divIcon({ className: "heli-icon", html, iconSize: [120, 84], iconAnchor: [60, 16] });
  }

  function popupHtml(ac) {
    return `<div class="popup">
      <h4>${esc(label(ac))} <span style="color:${STATUS_COLOR[ac.status] || STATUS_COLOR.no_signal}">●</span></h4>
      <table>
        <tr><td>Callsign</td><td>${esc(ac.callsign || "—")}</td></tr>
        <tr><td>Altitude</td><td>${ac.on_ground ? "ground" : fmt(ac.altitude, 0, " ft")}</td></tr>
        <tr><td>Speed</td><td>${fmt(ac.ground_speed, 0, " kt")}</td></tr>
        <tr><td>Heading</td><td>${fmt(ac.track, 0, "°")}</td></tr>
        <tr><td>V/S</td><td>${fmt(ac.vertical_rate, 0, " fpm")}</td></tr>
        <tr><td>Squawk</td><td>${esc(ac.squawk || "—")}</td></tr>
        <tr><td>Position</td><td>${ageText(ac)}</td></tr>
      </table>
      <div class="src">source: ${esc(ac.source || "?")} · ${esc((ac.hex || "").toUpperCase())}</div>
    </div>`;
  }

  // Draw the server-kept breadcrumb history for each selected heli, extended to
  // its current position when live. Trails are cleared server-side after 30 min
  // offline, so they disappear here once the server stops returning them.
  function updateTrails(liveById) {
    const active = new Set();
    for (const key of Object.keys(trailData)) {
      if (!selected.has(key)) continue;
      const live = liveById[key];
      const pts = trailData[key].map((p) => [p[0], p[1]]);
      if (live) pts.push(live.pos);
      if (pts.length < 2) continue; // nothing worth drawing yet
      active.add(key);
      const color = live ? live.color : STATUS_COLOR.no_signal;
      let t = trails[key];
      if (!t) {
        t = trails[key] = { line: L.polyline([], { weight: 2, opacity: 0.5 }).addTo(map) };
      }
      t.line.setLatLngs(pts).setStyle({ color });
    }
    for (const key of Object.keys(trails)) {
      if (!active.has(key)) { map.removeLayer(trails[key].line); delete trails[key]; }
    }
  }

  // ---- Rendering ----------------------------------------------------------
  function removeMarker(key) {
    if (markers[key]) { map.removeLayer(markers[key]); delete markers[key]; }
  }

  function renderMap(aircraft) {
    const bounds = [];
    const framedIds = [];
    const liveById = {}; // selected + live: id -> { pos, color } (for framing + trail tip)
    for (const ac of aircraft) {
      const key = ac.id;
      // Only selected helis appear on the map and drive the framing.
      const hasPos = ac.lat != null && ac.lon != null;
      if (!selected.has(key) || !hasPos) {
        removeMarker(key);
        continue;
      }
      const color = STATUS_COLOR[ac.status] || STATUS_COLOR.no_signal;
      const pos = [ac.lat, ac.lon];
      bounds.push(pos);
      framedIds.push(key);
      liveById[key] = { pos, color };

      if (markers[key]) {
        markers[key].setLatLng(pos).setIcon(heliIcon(ac));
        markers[key].getPopup()?.setContent(popupHtml(ac));
      } else {
        const m = L.marker(pos, { icon: heliIcon(ac) }).addTo(map);
        m.bindPopup(popupHtml(ac));
        m.on("click", (e) => { L.DomEvent.stopPropagation(e); focusHeli(key); });
        markers[key] = m;
      }
    }

    updateTrails(liveById);
    updateCamera(bounds, framedIds);
  }

  const movedPx = (target) =>
    map.latLngToLayerPoint(map.getCenter()).distanceTo(map.latLngToLayerPoint(target));

  // Camera: if focused on one heli, follow just it; otherwise keep every
  // selected, live flight framed and centered, following them as they move.
  function updateCamera(bounds, framedIds) {
    if (focusId) {
      const m = markers[focusId];
      if (!m) return; // focused heli has no live position right now; hold
      const pos = m.getLatLng();
      if (focusJustSet) {
        map.setView(pos, Math.max(map.getZoom(), 13), { animate: true });
        focusJustSet = false;
      } else if (movedPx(pos) > 3) {
        map.panTo(pos, { animate: true, duration: 0.5 });
      }
      return;
    }
    if (!bounds.length) return;
    const key = framedIds.slice().sort().join(",");
    const b = L.latLngBounds(bounds);
    if (key !== lastFitKey || !map.getBounds().contains(b)) {
      // Selection changed, or the group grew past the view: (re)frame + zoom.
      map.fitBounds(b, { padding: [60, 60], maxZoom: 13, animate: true });
      lastFitKey = key;
      return;
    }
    // Follow: recenter on the group as it moves, keeping the current zoom.
    // Skip trivial moves so the map doesn't animate when nothing really changed.
    const target = b.getCenter();
    if (movedPx(target) > 3) map.panTo(target, { animate: true, duration: 0.5 });
  }

  // Center on and follow a single heli (map-marker click).
  function focusHeli(id) {
    focusId = id;
    focusJustSet = true;
    updateCamera([], []);
  }

  // Stop focusing; frame all selected helis again (empty-map click).
  function clearFocus() {
    focusId = null;
    lastFitKey = ""; // force a reframe of the whole selected set
    renderMap(lastAircraft);
  }

  function renderPanel(data) {
    const list = document.getElementById("fleet");
    const counts = { live: 0, stale: 0, no_signal: 0 };
    list.innerHTML = "";

    // Live first, then stale, then no-signal; each group keeps config order.
    const order = { live: 0, stale: 1, no_signal: 2 };
    const sorted = [...data.aircraft].sort((a, b) => (order[a.status] ?? 3) - (order[b.status] ?? 3));

    for (const ac of sorted) {
      counts[ac.status] = (counts[ac.status] || 0) + 1;
      const li = document.createElement("li");
      li.dataset.id = ac.id;
      li.className = `heli ${ac.status}${selected.has(ac.id) ? " selected" : ""}`;
      li.innerHTML = `
        <span class="led"></span>
        <div>
          <div class="name">${esc(label(ac))}</div>
          <div class="sub">${esc(ac.type || "—")} · ${ageText(ac)}</div>
        </div>
        <div class="metric">
          <div><b>${ac.on_ground ? "GND" : fmt(ac.altitude, 0)}</b> ft</div>
          <div>${fmt(ac.ground_speed, 0)} kt</div>
        </div>`;
      li.addEventListener("click", () => toggleSelect(ac.id));
      list.appendChild(li);
    }

    document.getElementById("stat-live").textContent = counts.live || 0;
    document.getElementById("stat-stale").textContent = counts.stale || 0;
    document.getElementById("stat-off").textContent = counts.no_signal || 0;

    const conn = document.getElementById("conn");
    conn.className = "conn " + (data.poll_ok ? "ok" : "bad");
    conn.querySelector(".conn-text").textContent = data.poll_ok ? "feeder live" : "feeder down";

    document.getElementById("last-update").textContent = new Date(data.now * 1000).toLocaleTimeString();
    document.getElementById("foot-meta").textContent = data.last_error ? `⚠ ${data.last_error}` : "";
  }

  // Click a heli (list row or marker) to add/remove it from the framed set.
  function toggleSelect(id) {
    if (selected.has(id)) selected.delete(id);
    else selected.add(id);
    lastFitKey = ""; // force a reframe now that the selection changed
    document.querySelectorAll(".heli").forEach((el) =>
      el.classList.toggle("selected", selected.has(el.dataset.id))
    );
    renderMap(lastAircraft); // reflect the change immediately, don't wait a tick
  }

  // ---- Poll loop ----------------------------------------------------------
  async function tick() {
    try {
      const res = await fetch("/api/aircraft", { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      lastAircraft = data.aircraft;
      // Seed the default selection (all helis) the first time we have data.
      if (!selectionInit && data.aircraft.length) {
        data.aircraft.forEach((ac) => selected.add(ac.id));
        selectionInit = true;
      }
      renderMap(data.aircraft);
      renderPanel(data);
    } catch (err) {
      const conn = document.getElementById("conn");
      conn.className = "conn bad";
      conn.querySelector(".conn-text").textContent = "no server";
    }
  }

  async function fetchTrails() {
    try {
      const res = await fetch("/api/trails", { cache: "no-store" });
      if (res.ok) trailData = await res.json();
    } catch { /* keep last trails on a transient error */ }
  }

  async function init() {
    try {
      const cfg = await (await fetch("/api/config")).json();
      if (cfg.poll_interval) pollMs = Math.max(500, cfg.poll_interval * 1000);
    } catch { /* use default */ }
    await fetchTrails();
    await tick();
    setInterval(tick, pollMs);
    setInterval(fetchTrails, TRAILS_MS);
  }

  init();
})();
