/* Helicopter Fleet Dashboard — live client.
 * Polls /api/aircraft and renders markers, trails, and the fleet panel. */
(() => {
  "use strict";

  const STATUS_COLOR = { live: "#3fb950", stale: "#d29922", no_signal: "#6e7681" };
  const TRAILS_MS = 10000; // how often to refresh breadcrumb history from the server

  // Trails are colored by AIRCRAFT, not by status: with the fleet live, status
  // painted every trail the same green and identity was carried nowhere. Status
  // still lives on the marker badge and the panel LED; a trail only dims when
  // its heli stops reporting.
  //
  // Any two trails can lie side by side on a map, so the palette has to clear
  // CVD separation on ALL pairs, not just adjacent ones — that caps it at three
  // hues. Six+ identities come from crossing those hues with a dash pattern
  // rather than inventing unvalidated colors.
  const TRAIL_HUE = ["#3987e5", "#d95926", "#199e70"]; // blue, orange, aqua
  const TRAIL_DASH = [null, "6 5", "1 6"];             // solid, dashed, dotted
  // The tile filter renders OSM as a mid-grey field (#3f3f3f–#8e6e74) where the
  // hues above sit at only ~1.2:1. Each trail therefore carries its own dark
  // casing underneath, against which the hue reads at ~5:1.
  const TRAIL_CASING = "#0d1117";

  // Slots are group-local: the nth aircraft *within its group*, not the nth
  // overall. Nine styles can't identify a 19-ship fleet, but they comfortably
  // identify one agency's helicopters — which is the view you get once you
  // collapse or deselect the other groups. Styles repeat across groups; the
  // group header is what tells those apart.
  const trailSlot = new Map(); // heli id -> stable slot index (never renumbered)

  const DEFAULT_GROUP = "Fleet"; // matches config.DEFAULT_GROUP server-side
  let groupOrder = [];           // group names in config order

  // Which agencies are folded shut. Persisted, because collapsing is how you
  // say "I don't care about this agency today" — a preference that reopening
  // the dashboard shouldn't undo. Wrapped because localStorage throws outright
  // in some privacy modes, and a folded list is not worth an exception.
  const COLLAPSED_KEY = "fleet.collapsed";
  const collapsed = new Set(((() => {
    try {
      const saved = JSON.parse(localStorage.getItem(COLLAPSED_KEY));
      return Array.isArray(saved) ? saved : [];
    } catch { return []; }
  })()));

  function saveCollapsed() {
    try {
      localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...collapsed]));
    } catch { /* preference is lost on reload; the panel still works */ }
  }

  let pollMs = 1000;
  let trailData = {}; // heli id -> [[lat, lon], ...] server-kept breadcrumb history
  const selected = new Set();   // heli ids to keep framed; all selected by default
  let selectionInit = false;    // becomes true once we've seeded the default selection
  let focusId = null;           // if set, camera centers on just this heli (map-click clears it)
  let focusJustSet = false;     // zoom in once when focus begins
  let lastFitKey = "";          // set of framed live ids, to avoid needless refits
  let lastAircraft = [];        // most recent snapshot, for instant re-render on toggle
  let lastData = null;          // the whole payload, so panel-only re-renders can reuse it

  const markers = {}; // heli id -> L.Marker
  const trails = {};   // heli id -> { casing: L.Polyline, line: L.Polyline }

  // ---- Map ----------------------------------------------------------------
  const TILE_URL = "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png";
  const TILE_ATTRIB =
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';
  const HOME_VIEW = { center: [39.5, -98.35], zoom: 4 };

  // `Lx` is the Leaflet bound to whichever document the map currently lives in.
  // It is the opener's `L` normally, and the pop-out window's own copy while the
  // map is floating — see popOutMap() for why that distinction matters.
  let Lx = window.L;
  let map = null;
  let lastView = { ...HOME_VIEW }; // last view we could read; survives a closing map

  function buildMap(container, LL, view) {
    Lx = LL;
    map = LL.map(container, { zoomControl: true, worldCopyJump: true })
      .setView(view.center, view.zoom);
    map.on("moveend zoomend", () => {
      try { lastView = { center: map.getCenter(), zoom: map.getZoom() }; } catch { /* closing */ }
    });
    LL.tileLayer(TILE_URL, { maxZoom: 19, attribution: TILE_ATTRIB }).addTo(map);

    // Trails get their own panes so every casing stays beneath every colored
    // line. Sharing one pane would let a later heli's casing paint over an
    // earlier heli's trail, since draw order there is just insertion order.
    // (Leaflet defaults: overlayPane 400, markerPane 600 — both stay on top.)
    map.createPane("trailCasing").style.zIndex = 380;
    map.createPane("trailLine").style.zIndex = 390;

    // Click empty map -> stop focusing one heli and frame all selected again.
    map.on("click", () => { if (focusId) clearFocus(); });
  }

  // Both paths below hand back the view so the next map opens where this one
  // left off, and drop the layer caches — every marker and trail belongs to the
  // old map, and renderMap() rebuilds them from the last snapshot.
  function releaseMap() {
    let view = lastView;
    try {
      if (map) view = { center: map.getCenter(), zoom: map.getZoom() };
    } catch { /* the map's document is already going away */ }
    map = null;
    for (const k of Object.keys(markers)) delete markers[k];
    for (const k of Object.keys(trails)) delete trails[k];
    lastFitKey = ""; // the new map has to reframe from scratch
    return view;
  }

  // For a map whose document is staying open: destroy it properly so its
  // container is clean and can host a new map later.
  function teardownMap() {
    const m = map;
    const view = releaseMap();
    if (m) m.remove();
    return view;
  }

  // For a map in a window that is closing. Leaflet's own cleanup throws when
  // run against a document being torn down (it reaches into nodes that are
  // already gone), and there is nothing to reclaim — the document takes the
  // whole DOM with it. So let go of the reference and skip remove().
  const abandonMap = releaseMap;

  buildMap(document.getElementById("map"), window.L, HOME_VIEW);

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

  // Slots are handed out once, in config order, and never reassigned — a heli
  // dropping off the feed must not repaint the ones that remain.
  const registerGroups = (groups) => {
    for (const g of groups) {
      if (!groupOrder.includes(g.name)) groupOrder.push(g.name);
      g.ids.forEach((id, i) => {
        if (!trailSlot.has(id)) trailSlot.set(id, i);
      });
    }
  };

  // Backstop shape for anything /api/config didn't list (or if that fetch
  // failed): bucket the live snapshot the same way, sorted so the slots land
  // identically on every reload.
  const groupsFromAircraft = (aircraft) => {
    const by = new Map();
    for (const ac of [...aircraft].sort((a, b) => String(a.id).localeCompare(String(b.id)))) {
      const name = ac.group || DEFAULT_GROUP;
      if (!by.has(name)) by.set(name, []);
      by.get(name).push(ac.id);
    }
    return [...by].map(([name, ids]) => ({ name, ids }));
  };

  function trailStyle(id) {
    const i = trailSlot.get(id) ?? 0;
    return {
      color: TRAIL_HUE[i % TRAIL_HUE.length],
      dashArray: TRAIL_DASH[Math.floor(i / TRAIL_HUE.length) % TRAIL_DASH.length],
    };
  }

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
    return Lx.divIcon({ className: "heli-icon", html, iconSize: [120, 84], iconAnchor: [60, 16] });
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
      const { color, dashArray } = trailStyle(key);
      let t = trails[key];
      if (!t) {
        t = trails[key] = {
          casing: Lx.polyline([], {
            pane: "trailCasing", color: TRAIL_CASING, weight: 6, lineCap: "round",
          }).addTo(map),
          line: Lx.polyline([], { pane: "trailLine", weight: 3, lineCap: "round" }).addTo(map),
        };
      }
      // Hue is identity; opacity is liveness. History from a heli that has
      // stopped reporting recedes without changing which heli it belongs to.
      t.casing.setLatLngs(pts).setStyle({ dashArray, opacity: live ? 0.9 : 0.4 });
      t.line.setLatLngs(pts).setStyle({ color, dashArray, opacity: live ? 1 : 0.45 });
    }
    for (const key of Object.keys(trails)) {
      if (!active.has(key)) {
        map.removeLayer(trails[key].casing);
        map.removeLayer(trails[key].line);
        delete trails[key];
      }
    }
  }

  // ---- Rendering ----------------------------------------------------------
  function removeMarker(key) {
    if (markers[key]) { map.removeLayer(markers[key]); delete markers[key]; }
  }

  function renderMap(aircraft) {
    const bounds = [];
    const framedIds = [];
    const liveById = {}; // selected + live: id -> { pos } (for framing + trail tip)
    for (const ac of aircraft) {
      const key = ac.id;
      // Only selected helis appear on the map and drive the framing.
      const hasPos = ac.lat != null && ac.lon != null;
      if (!selected.has(key) || !hasPos) {
        removeMarker(key);
        continue;
      }
      const pos = [ac.lat, ac.lon];
      bounds.push(pos);
      framedIds.push(key);
      liveById[key] = { pos };

      if (markers[key]) {
        markers[key].setLatLng(pos).setIcon(heliIcon(ac));
        markers[key].getPopup()?.setContent(popupHtml(ac));
      } else {
        const m = Lx.marker(pos, { icon: heliIcon(ac) }).addTo(map);
        m.bindPopup(popupHtml(ac));
        m.on("click", (e) => { Lx.DomEvent.stopPropagation(e); focusHeli(key); });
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
    const b = Lx.latLngBounds(bounds);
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

  // Status order within a group: live first, then stale, then no-signal.
  const STATUS_ORDER = { live: 0, stale: 1, no_signal: 2 };

  function heliRow(ac) {
    const li = document.createElement("li");
    li.dataset.id = ac.id;
    li.className = `heli ${ac.status}${selected.has(ac.id) ? " selected" : ""}`;
    // Trail key: the legend for the map. Color and dash come from our own
    // tables, never the feed, so they are safe to interpolate unescaped.
    const { color, dashArray } = trailStyle(ac.id);
    li.innerHTML = `
      <span class="led"></span>
      <svg class="trail-key" width="18" height="10" viewBox="0 0 18 10" aria-hidden="true">
        <line x1="1" y1="5" x2="17" y2="5" stroke="${color}" stroke-width="3"
              stroke-linecap="round"${dashArray ? ` stroke-dasharray="${dashArray}"` : ""} />
      </svg>
      <div>
        <div class="name">${esc(label(ac))}</div>
        <div class="sub">${esc(ac.type || "—")} · ${ageText(ac)}</div>
      </div>
      <div class="metric">
        <div><b>${ac.on_ground ? "GND" : fmt(ac.altitude, 0)}</b> ft</div>
        <div>${fmt(ac.ground_speed, 0)} kt</div>
      </div>`;
    li.addEventListener("click", () => toggleSelect(ac.id));
    return li;
  }

  // Group header: live/total count, a caret that hides the group's rows, and a
  // body click that frames or unframes the whole group at once.
  function groupRow(name, members) {
    const ids = members.map((m) => m.id);
    const live = members.filter((m) => m.status === "live").length;
    const on = ids.filter((id) => selected.has(id)).length;
    const isCollapsed = collapsed.has(name);
    const li = document.createElement("li");
    li.className = `group ${on === ids.length ? "all" : on ? "some" : "none"}${isCollapsed ? " folded" : ""}`;
    // The two controls do different things, so each says which it is — the
    // caret folds the agency away, the header body frames it on the map.
    li.innerHTML = `
      <button class="caret" type="button" aria-expanded="${!isCollapsed}"
              title="${isCollapsed ? `Show these ${ids.length} aircraft` : "Hide this agency's aircraft"}"
              >${isCollapsed ? "▸" : "▾"}</button>
      <div class="gname" title="Show or hide this agency on the map">${esc(name)}</div>
      <div class="gcount">${live}/${ids.length} live</div>`;
    li.querySelector(".caret").addEventListener("click", (e) => {
      e.stopPropagation(); // the caret only folds; it must not change framing
      toggleCollapse(name);
    });
    li.addEventListener("click", () => toggleGroup(ids));
    return li;
  }

  function renderPanel(data) {
    const list = document.getElementById("fleet");
    const counts = { live: 0, stale: 0, no_signal: 0 };
    list.innerHTML = "";

    const byGroup = new Map();
    for (const ac of data.aircraft) {
      counts[ac.status] = (counts[ac.status] || 0) + 1;
      const name = ac.group || DEFAULT_GROUP;
      if (!byGroup.has(name)) byGroup.set(name, []);
      byGroup.get(name).push(ac);
    }
    // Config order first; anything the server added since then goes after it.
    const names = [
      ...groupOrder.filter((n) => byGroup.has(n)),
      ...[...byGroup.keys()].filter((n) => !groupOrder.includes(n)),
    ];

    for (const name of names) {
      const members = byGroup.get(name)
        .sort((a, b) => (STATUS_ORDER[a.status] ?? 3) - (STATUS_ORDER[b.status] ?? 3));
      list.appendChild(groupRow(name, members));
      // Collapsing only folds the rows away — the group stays on the map.
      if (collapsed.has(name)) continue;
      for (const ac of members) list.appendChild(heliRow(ac));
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

  // Reflect a selection change immediately rather than waiting for the next
  // tick. The panel is re-rendered whole because a row toggle also moves its
  // group header between none/some/all.
  function applySelection() {
    lastFitKey = ""; // force a reframe now that the selection changed
    renderMap(lastAircraft);
    if (lastData) renderPanel(lastData);
  }

  // Click a heli (list row or marker) to add/remove it from the framed set.
  function toggleSelect(id) {
    if (selected.has(id)) selected.delete(id);
    else selected.add(id);
    applySelection();
  }

  // Click a group header to frame the whole group; click again to drop it.
  // Partly-selected counts as off, so one click always completes the group.
  function toggleGroup(ids) {
    const on = !ids.every((id) => selected.has(id));
    for (const id of ids) {
      if (on) selected.add(id);
      else selected.delete(id);
    }
    applySelection();
  }

  function toggleCollapse(name) {
    if (collapsed.has(name)) collapsed.delete(name);
    else collapsed.add(name);
    saveCollapsed();
    if (lastData) renderPanel(lastData); // panel-only: the map is unaffected
  }

  // ---- Floating map window --------------------------------------------------
  // Document Picture-in-Picture gives a real always-on-top window with no native
  // wrapper. It needs a secure context, so it is there on localhost and over
  // HTTPS but NOT when the dashboard is opened over plain HTTP from another
  // machine on the LAN — hence the capability check rather than an assumption.
  const LEAFLET_JS = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";
  let pipWindow = null;

  // Cross-origin sheets (the Leaflet CDN) won't expose cssRules, so re-link
  // those by href and inline the rest.
  function copyStyles(doc) {
    for (const sheet of document.styleSheets) {
      let cssText = null;
      try {
        cssText = [...sheet.cssRules].map((r) => r.cssText).join("\n");
      } catch { /* opaque cross-origin sheet — fall through to re-linking it */ }
      if (cssText !== null) {
        const style = doc.createElement("style");
        style.textContent = cssText;
        doc.head.appendChild(style);
      } else if (sheet.href) {
        const link = doc.createElement("link");
        link.rel = "stylesheet";
        link.href = sheet.href;
        doc.head.appendChild(link);
      }
    }
  }

  const loadLeafletInto = (win) =>
    new Promise((resolve, reject) => {
      const s = win.document.createElement("script");
      s.src = LEAFLET_JS;
      s.onload = () => (win.L ? resolve(win.L) : reject(new Error("Leaflet did not initialize")));
      s.onerror = () => reject(new Error("could not load Leaflet"));
      win.document.head.appendChild(s);
    });

  function setPopoutUi(floating) {
    document.getElementById("map").hidden = floating;
    document.getElementById("map-parked").hidden = !floating;
    document.getElementById("popout").disabled = floating;
  }

  const POPOUT_LABEL = "⧉ Pop out map";

  async function popOutMap() {
    if (pipWindow) { pipWindow.focus(); return; }
    const popout = document.getElementById("popout");
    try {
      const win = await documentPictureInPicture.requestWindow({ width: 820, height: 600 });
      pipWindow = win;
      copyStyles(win.document);
      win.document.body.classList.add("pip-body");

      // Leaflet must be loaded INSIDE this document. Its drag, box-zoom and
      // keyboard handlers bind to the `document` its own script closed over, so
      // a map built from the opener's copy would ignore every drag in here.
      const pipL = await loadLeafletInto(win);

      const container = win.document.createElement("main");
      container.id = "map";
      win.document.body.appendChild(container);

      buildMap(container, pipL, teardownMap());
      renderMap(lastAircraft); // repopulate markers + trails in the new map
      popout.textContent = POPOUT_LABEL;
      popout.title = "";
      setPopoutUi(true);

      // Fires on close, whether from the window's own chrome or popInMap().
      win.addEventListener("pagehide", popInMap, { once: true });
    } catch (err) {
      // Leave the map where it is and keep the reason on the button itself —
      // #foot-meta is rewritten by renderPanel on every poll, so a message
      // parked there would vanish within the second.
      pipWindow = null;
      if (!map) buildMap(document.getElementById("map"), window.L, HOME_VIEW);
      setPopoutUi(false);
      renderMap(lastAircraft);
      popout.textContent = "⧉ Pop out failed — retry";
      popout.title = err.message;
    }
  }

  function popInMap() {
    if (!pipWindow) return;
    const win = pipWindow;
    pipWindow = null;
    const view = abandonMap(); // the map lives in `win`, which is about to go
    setPopoutUi(false);
    buildMap(document.getElementById("map"), window.L, view);
    renderMap(lastAircraft);
    if (!win.closed) win.close(); // no-op when it closed itself
  }

  // ---- Poll loop ----------------------------------------------------------
  async function tick() {
    try {
      const res = await fetch("/api/aircraft", { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      lastData = data;
      lastAircraft = data.aircraft;
      registerGroups(groupsFromAircraft(data.aircraft));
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
      // Config order is the stable one: it survives a heli dropping off the feed.
      if (Array.isArray(cfg.groups) && cfg.groups.length) registerGroups(cfg.groups);
      else if (Array.isArray(cfg.tracked)) registerGroups([{ name: DEFAULT_GROUP, ids: cfg.tracked }]);
    } catch { /* use default */ }
    // Always show the control; a disabled button with a reason beats a missing
    // one when the API is absent only because of how the page was reached.
    const popout = document.getElementById("popout");
    popout.hidden = false;
    if ("documentPictureInPicture" in window) {
      popout.addEventListener("click", popOutMap);
      document.getElementById("popin").addEventListener("click", popInMap);
    } else {
      popout.disabled = true;
      popout.title =
        "Needs a Chromium browser on localhost or HTTPS — plain HTTP over the LAN isn't a secure context.";
    }

    await fetchTrails();
    await tick();
    setInterval(tick, pollMs);
    setInterval(fetchTrails, TRAILS_MS);
  }

  init();
})();
