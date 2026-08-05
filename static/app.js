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
  // heli id -> [[lat, lon, t], ...] breadcrumb history, synced incrementally.
  // Timestamps are carried because they are what makes the sync work: they let us
  // append only what is new, drop duplicates, and age out our own copy.
  let trailData = {};
  const trailEpoch = new Map(); // heli id -> server's trail epoch, to spot restarts
  let trailMaxAge = 24 * 3600;  // overridden by the server's own retention rule
  let trailMaxPoints = 9000;
  const selected = new Set();   // heli ids to keep framed; all selected by default
  let selectionInit = false;    // becomes true once we've seeded the default selection
  let focusId = null;           // if set, camera centers on just this heli (map-click clears it)
  let focusJustSet = false;     // zoom in once when focus begins
  let lastFitKey = "";          // set of framed live ids, to avoid needless refits
  let firstFit = true;          // a freshly built map's first fit jumps; later ones animate
  let lastAircraft = [];        // most recent snapshot, for instant re-render on toggle
  let lastData = null;          // the whole payload, so panel-only re-renders can reuse it

  const markers = {}; // heli id -> L.Marker
  const trails = {};   // heli id -> { casing: L.Polyline, line: L.Polyline }

  // ---- Map ----------------------------------------------------------------
  // Tiles are fetched by THIS browser, straight from the tile host — they never
  // pass through the dashboard's server. Note that this does not exempt a busy
  // dashboard from the host's usage policy, which is enforced on the referer of
  // those requests and not on which IP each one came from; see DEFAULT_TILE_URL
  // in app/config.py.
  //
  // All four values below are replaced from /api/config before the map is built,
  // so switching tile providers is a .env edit rather than a code change. The
  // literals here are only what we fall back to if that fetch fails.
  //
  // No `{s}`: tile hosts serve over HTTP/2 from a single name now, and rotating
  // subdomains only fragments this browser's connection reuse.
  let tileUrl = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
  let tileAttrib =
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';
  let tileMaxZoom = 19;
  // Where the map opens before any aircraft have been framed. This used to be the
  // middle of the United States at zoom 4, which cost every visitor a screenful of
  // continental tiles they never looked at, followed by a flight to the fleet —
  // two sets of tiles fetched to show one, from a host that is donating them. The
  // server sends the station's own coordinates, so the first tiles the browser
  // asks for are the ones it is going to keep.
  let homeView = { center: [28.8608, -81.9081], zoom: 8 };

  // The server warns about an out-of-range zoom rather than refusing to start, so
  // the client is what has to survive one.
  const clampZoom = (v, fallback, min = 0) =>
    Number.isFinite(v) ? Math.min(24, Math.max(min, Math.round(v))) : fallback;

  // How long we wait for /api/config before opening the map on the literals above.
  // This gates first paint, because the tile host is now the server's answer to
  // give — so unlike the rest of that fetch, it cannot be left untimed: a hung
  // server would mean no map at all, where it used to mean a map with no data.
  const CONFIG_TIMEOUT_MS = 5000;

  // `Lx` is the Leaflet bound to whichever document the map currently lives in.
  // It is the opener's `L` normally, and the pop-out window's own copy while the
  // map is floating — see popOutMap() for why that distinction matters.
  let Lx = window.L;
  let map = null;
  let lastView = { ...homeView }; // last view we could read; survives a closing map

  function buildMap(container, LL, view) {
    Lx = LL;
    firstFit = true; // a freshly built map frames without animating; see updateCamera
    map = LL.map(container, { zoomControl: true, worldCopyJump: true })
      .setView(view.center, view.zoom);
    map.on("moveend zoomend", () => {
      try { lastView = { center: map.getCenter(), zoom: map.getZoom() }; } catch { /* closing */ }
    });
    LL.tileLayer(tileUrl, { maxZoom: tileMaxZoom, attribution: tileAttrib }).addTo(map);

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

  // The map is built in init(), once /api/config has said which tile host to use
  // and where to open. Building it here — before that answer arrives — is what
  // made the old continental home view unavoidable.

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

  // ---- Trail geometry -----------------------------------------------------
  // Breadcrumbs are discrete samples, and a polyline straight through them draws a
  // flight as a chain of chords — the other half of why turns read as square
  // corners (the first half is how coarsely they were sampled; see TRAIL_TURN_DEG
  // in poller.py). So interpolate a spline through the samples and draw that.
  //
  // Centripetal Catmull-Rom, not uniform: uniform parameterisation overshoots and
  // loops when consecutive samples are unevenly spaced, and uneven spacing is
  // precisely what adaptive sampling produces — ~100 m apart through a turn, ~500 m
  // apart in cruise. Overshoot is worse than a corner, because a corner merely
  // understates the curve while an overshoot draws the helicopter somewhere it
  // demonstrably never was.
  const SPLINE_ALPHA = 0.5;      // 0.5 = centripetal (0 would be uniform)
  const SPLINE_MAX_STEPS = 10;   // subdivisions granted to the sharpest corner
  const SPLINE_MIN_TURN_DEG = 2; // below this the samples are straight; spend nothing
  // Past this many samples, draw the raw polyline. Only hours of continuous flight
  // reach it, such a trail is framed zoomed far enough out that the curve is
  // sub-pixel regardless, and this runs on every poll.
  const SPLINE_MAX_INPUT = 4000;

  const DEG = Math.PI / 180;

  // Turn angle at b for the path a -> b -> c, in degrees (0 = dead straight).
  function turnAt(a, b, c) {
    const ux = b.x - a.x, uy = b.y - a.y;
    const vx = c.x - b.x, vy = c.y - b.y;
    const mu = Math.hypot(ux, uy), mv = Math.hypot(vx, vy);
    if (mu === 0 || mv === 0) return 0;
    const cos = Math.min(1, Math.max(-1, (ux * vx + uy * vy) / (mu * mv)));
    return Math.acos(cos) / DEG;
  }

  // One Catmull-Rom span, p1 -> p2, evaluated at t in [0, 1]. p0 and p3 are the
  // neighbouring samples that set the tangents; the knot spacing they are scaled by
  // is what makes this non-uniform (and so overshoot-free) rather than plain
  // Catmull-Rom. t = 0 returns p1 and t = 1 returns p2 exactly, so the curve passes
  // through every sample the aircraft actually reported.
  function catmullRom(p0, p1, p2, p3, t) {
    // Coincident samples collapse a knot span to zero and divide by it. The nudge
    // keeps the arithmetic finite; the numerators are exactly 0 in that case, so it
    // degenerates to a flat tangent rather than a spike.
    const knot = (a, b) => Math.max(1e-9, Math.hypot(b.x - a.x, b.y - a.y) ** SPLINE_ALPHA);
    const t1 = knot(p0, p1), t2 = knot(p1, p2), t3 = knot(p2, p3);
    const tangent = (a, b, c, ta, tc) => ({
      x: ((b.x - a.x) / ta - (c.x - a.x) / (ta + tc) + (c.x - b.x) / tc) * t2,
      y: ((b.y - a.y) / ta - (c.y - a.y) / (ta + tc) + (c.y - b.y) / tc) * t2,
    });
    const m1 = tangent(p0, p1, p2, t1, t2);
    const m2 = tangent(p1, p2, p3, t2, t3);
    // Cubic Hermite basis.
    const tt = t * t, ttt = tt * t;
    const h1 = 2 * ttt - 3 * tt + 1, h2 = -2 * ttt + 3 * tt;
    const h3 = ttt - 2 * tt + t, h4 = ttt - tt;
    return {
      x: h1 * p1.x + h2 * p2.x + h3 * m1.x + h4 * m2.x,
      y: h1 * p1.y + h2 * p2.y + h3 * m1.y + h4 * m2.y,
    };
  }

  // [[lat, lon], ...] -> the same path with curves through the turns.
  function smoothTrail(pts) {
    if (pts.length < 3 || pts.length > SPLINE_MAX_INPUT) return pts;
    // Interpolate in a locally flattened frame, not in raw degrees: a degree of
    // longitude is only cos(lat) as wide as a degree of latitude, so splining
    // lat/lon directly would stretch every curve east-west by that factor and bend
    // the path away from where the aircraft flew.
    const k = Math.cos(pts[pts.length >> 1][0] * DEG) || 1;
    const P = pts.map((p) => ({ x: p[1] * k, y: p[0] }));
    const out = [pts[0]];
    for (let i = 0; i < P.length - 1; i++) {
      const p0 = P[i - 1] || P[i], p1 = P[i], p2 = P[i + 1], p3 = P[i + 2] || P[i + 1];
      // Subdivide in proportion to how hard the path bends here. A straight run is
      // already drawn correctly by its own chord, so it gets a single step and costs
      // nothing — the budget goes to the corners that were the complaint.
      const bend = Math.max(turnAt(p0, p1, p2), turnAt(p1, p2, p3));
      const steps = bend < SPLINE_MIN_TURN_DEG
        ? 1
        : Math.min(SPLINE_MAX_STEPS, 2 + Math.round(bend / 6));
      for (let s = 1; s <= steps; s++) {
        const q = catmullRom(p0, p1, p2, p3, s / steps);
        out.push([q.y, q.x / k]);
      }
    }
    return out;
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
      // The live marker extends the history to where the heli is right now. Skip it
      // when it repeats the newest breadcrumb: a zero-length final segment carries
      // no shape and only gives the spline a collapsed knot span to work around.
      const tip = pts[pts.length - 1];
      if (live && (!tip || live.pos[0] !== tip[0] || live.pos[1] !== tip[1])) pts.push(live.pos);
      if (pts.length < 2) continue; // nothing worth drawing yet
      active.add(key);
      const path = smoothTrail(pts);
      const { color, dashArray } = trailStyle(key);
      let t = trails[key];
      if (!t) {
        // lineJoin matters as much as the spline does: SVG's default miter join
        // renders a direction change as a spike off the outside of the corner, so
        // every vertex the smoothing does not remove would still read as angular.
        const shape = { lineCap: "round", lineJoin: "round" };
        t = trails[key] = {
          casing: Lx.polyline([], {
            pane: "trailCasing", color: TRAIL_CASING, weight: 6, ...shape,
          }).addTo(map),
          line: Lx.polyline([], { pane: "trailLine", weight: 3, ...shape }).addTo(map),
        };
      }
      // Hue is identity; opacity is liveness. History from a heli that has
      // stopped reporting recedes without changing which heli it belongs to.
      t.casing.setLatLngs(path).setStyle({ dashArray, opacity: live ? 0.9 : 0.4 });
      t.line.setLatLngs(path).setStyle({ color, dashArray, opacity: live ? 1 : 0.45 });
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
      // The first fit after a map is built jumps instead of animating. A zoom
      // animation renders the intermediate scales on the way, fetching a tile set
      // for each and discarding them a moment later — worth it as feedback for a
      // move the visitor asked for, wasted on the one that merely gets them from
      // the opening view to the fleet.
      map.fitBounds(b, { padding: [60, 60], maxZoom: 13, animate: !firstFit });
      firstFit = false;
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

  // Rows are built once per aircraft and updated in place thereafter. The panel
  // used to be rebuilt with `innerHTML = ""` on every tick, which reparsed every
  // row and its SVG once a second and — the part that actually broke things —
  // destroyed whatever the keyboard was focused on, making the panel impossible
  // to operate without a mouse. Nodes now survive, so focus does too.
  const rowCache = new Map();   // heli id -> { li, name, sub, alt, spd }
  const groupCache = new Map(); // group name -> { li, caret, count }

  // Rows are interactive, so they have to be reachable and operable by keyboard.
  // They were <li> elements with a click listener and nothing else: no tab stop,
  // no role, no key handling.
  function makeActivatable(el, onActivate) {
    el.tabIndex = 0;
    el.setAttribute("role", "button");
    el.addEventListener("click", onActivate);
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault(); // Space would otherwise scroll the panel
        onActivate();
      }
    });
  }

  function heliRow(ac) {
    let row = rowCache.get(ac.id);
    if (!row) {
      const li = document.createElement("li");
      li.dataset.id = ac.id;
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
          <div class="name"></div>
          <div class="sub"></div>
        </div>
        <div class="metric">
          <div><b class="alt"></b> ft</div>
          <div class="spd"></div>
        </div>`;
      makeActivatable(li, () => toggleSelect(ac.id));
      row = {
        li,
        name: li.querySelector(".name"),
        sub: li.querySelector(".sub"),
        alt: li.querySelector(".alt"),
        spd: li.querySelector(".spd"),
      };
      rowCache.set(ac.id, row);
    }
    const on = selected.has(ac.id);
    row.li.className = `heli ${ac.status}${on ? " selected" : ""}`;
    row.li.setAttribute("aria-pressed", String(on));
    // textContent, not innerHTML: it needs no escaping because it cannot be
    // parsed as markup, which is the safer default for feed-supplied strings.
    row.name.textContent = label(ac);
    row.sub.textContent = `${ac.type || "—"} · ${ageText(ac)}`;
    row.alt.textContent = ac.on_ground ? "GND" : fmt(ac.altitude, 0);
    row.spd.textContent = `${fmt(ac.ground_speed, 0)} kt`;
    return row.li;
  }

  // Group header: live/total count, a caret that hides the group's rows, and a
  // body click that frames or unframes the whole group at once.
  function groupRow(name, members) {
    const ids = members.map((m) => m.id);
    const live = members.filter((m) => m.status === "live").length;
    const on = ids.filter((id) => selected.has(id)).length;
    const isCollapsed = collapsed.has(name);

    let g = groupCache.get(name);
    if (!g) {
      const li = document.createElement("li");
      // The two controls do different things, so each says which it is — the
      // caret folds the agency away, the header body frames it on the map.
      li.innerHTML = `
        <button class="caret" type="button"></button>
        <div class="gname" title="Show or hide this agency on the map"></div>
        <div class="gcount"></div>`;
      const caret = li.querySelector(".caret");
      caret.addEventListener("click", (e) => {
        e.stopPropagation(); // the caret only folds; it must not change framing
        toggleCollapse(name);
      });
      caret.addEventListener("keydown", (e) => e.stopPropagation());
      li.querySelector(".gname").textContent = name;
      makeActivatable(li, () => toggleGroup(ids));
      g = { li, caret, count: li.querySelector(".gcount") };
      groupCache.set(name, g);
    }
    g.li.className = `group ${on === ids.length ? "all" : on ? "some" : "none"}${isCollapsed ? " folded" : ""}`;
    g.li.setAttribute("aria-pressed", String(on === ids.length));
    g.caret.textContent = isCollapsed ? "▸" : "▾";
    g.caret.setAttribute("aria-expanded", String(!isCollapsed));
    g.caret.title = isCollapsed ? `Show these ${ids.length} aircraft` : "Hide this agency's aircraft";
    g.count.textContent = `${live}/${ids.length} live`;
    return g.li;
  }

  let lastOrderKey = "";

  function renderPanel(data) {
    const list = document.getElementById("fleet");
    const counts = { live: 0, stale: 0, no_signal: 0 };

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

    // Build the ordered node list, updating each row in place as we go.
    const ordered = [];
    const orderKey = [];
    for (const name of names) {
      const members = byGroup.get(name)
        .sort((a, b) => (STATUS_ORDER[a.status] ?? 3) - (STATUS_ORDER[b.status] ?? 3));
      ordered.push(groupRow(name, members));
      orderKey.push(name);
      // Collapsing only folds the rows away — the group stays on the map.
      if (collapsed.has(name)) continue;
      for (const ac of members) {
        ordered.push(heliRow(ac));
        orderKey.push(ac.id);
      }
    }

    // Only touch the DOM's structure when the order really changed. Re-appending
    // nodes blurs whatever was focused, so doing it every second — when a status
    // change actually reorders things only occasionally — is what made the panel
    // unusable by keyboard. Restore focus when a reorder is unavoidable.
    const key = orderKey.join("|");
    if (key !== lastOrderKey) {
      const active = document.activeElement;
      const restore = active && list.contains(active) ? active : null;
      list.replaceChildren(...ordered);
      if (restore && list.contains(restore)) restore.focus();
      lastOrderKey = key;
    }
    // Rows that no longer appear at all can leave the cache with them.
    const present = new Set(orderKey);
    for (const id of rowCache.keys()) if (!present.has(id)) rowCache.delete(id);

    document.getElementById("stat-live").textContent = counts.live || 0;
    document.getElementById("stat-stale").textContent = counts.stale || 0;
    document.getElementById("stat-off").textContent = counts.no_signal || 0;

    const conn = document.getElementById("conn");
    conn.className = "conn " + (data.poll_ok ? "ok" : "bad");
    conn.querySelector(".conn-text").textContent = data.poll_ok ? "feeder live" : "feeder down";

    document.getElementById("last-update").textContent = new Date(data.now * 1000).toLocaleTimeString();
    document.getElementById("foot-meta").textContent = footMeta(data);
  }

  // What the footer says when nothing is on the map. "No signal" across the board
  // has two very different causes and the dashboard used to show the same thing
  // for both: an empty sky, or a roster whose hex codes match nothing in the feed.
  // The server now reports what the feed carried, so we can tell them apart.
  function footMeta(data) {
    if (data.last_error) return `⚠ ${data.last_error}`;
    const feed = data.feed;
    if (!feed) return "";
    const anyLive = data.aircraft.some((ac) => ac.status !== "no_signal");
    if (anyLive || !data.poll_ok) return "";
    // Whether "nothing has ever matched" is suspicious depends on how long we
    // have been up, so the server makes that call — a parked fleet and a typo in
    // the roster look identical until something flies.
    if (feed.roster_suspect) {
      return `⚠ feeder healthy (${feed.feed_aircraft} aircraft) but none of the ${data.tracked_count} tracked hexes have matched in ${Math.round(feed.uptime / 60)} min — check the roster`;
    }
    if (feed.feed_aircraft > 0) {
      return `feeder healthy — ${feed.feed_aircraft} aircraft in range, none of them ours (fleet not transmitting)`;
    }
    if (feed.feed_aircraft === 0) {
      return "⚠ feeder reachable but reporting no aircraft at all — check the receiver";
    }
    return "";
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
      if (!map) buildMap(document.getElementById("map"), window.L, lastView);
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
  // Self-scheduling rather than setInterval, for three reasons that all bite the
  // same way: setInterval does not wait for the previous request, so a server
  // answering slower than pollMs accumulates overlapping requests indefinitely;
  // a fetch with no timeout can hang forever and stall the chain behind it; and a
  // fixed interval keeps hammering a server that is down. Each delay is measured
  // from when the last response landed, and failures back off.
  const FETCH_TIMEOUT_MS = 15000;
  const BACKOFF_MAX_MS = 30000;
  let backoffMs = 0;

  async function tick() {
    try {
      const res = await fetch("/api/aircraft", {
        cache: "no-store",
        signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      backoffMs = 0;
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
      // Double the wait each failure, so a dashboard left open against a stopped
      // server settles to one request every 30s instead of one every second.
      backoffMs = Math.min(backoffMs ? backoffMs * 2 : pollMs, BACKOFF_MAX_MS);
      const conn = document.getElementById("conn");
      conn.className = "conn bad";
      conn.querySelector(".conn-text").textContent =
        err.name === "TimeoutError" ? "server slow" : "no server";
    }
  }

  // One chain per endpoint; each waits for its own response before scheduling
  // the next, and shares the backoff so a down server quiets both.
  function startLoop(fn, intervalMs) {
    const again = async () => {
      await fn();
      setTimeout(again, Math.max(intervalMs, backoffMs));
    };
    setTimeout(again, Math.max(intervalMs, backoffMs));
  }

  // Cursors tell the server what we already hold, so it sends only what is new.
  // One per aircraft rather than a single watermark: a heli that stops reporting
  // would otherwise pin a shared cursor and drag every trail back to a full send.
  const trailCursors = () =>
    Object.keys(trailData)
      .filter((id) => trailData[id].length && trailEpoch.has(id))
      .map((id) => {
        const newest = trailData[id][trailData[id].length - 1][2];
        return `${id}:${trailEpoch.get(id)}:${newest}`;
      })
      .join(",");

  // Keep our copy inside the server's own retention rules. The server prunes its
  // trails by age and length; since we append rather than refetch, nothing would
  // otherwise stop ours from growing for as long as the tab stays open.
  function pruneTrail(pts, now) {
    const cutoff = now - trailMaxAge;
    let i = 0;
    while (i < pts.length && pts[i][2] < cutoff) i++;
    if (i) pts.splice(0, i);
    if (pts.length > trailMaxPoints) pts.splice(0, pts.length - trailMaxPoints);
    return pts;
  }

  async function fetchTrails() {
    try {
      const cur = trailCursors();
      const res = await fetch("/api/trails" + (cur ? `?cur=${encodeURIComponent(cur)}` : ""),
                              { cache: "no-store", signal: AbortSignal.timeout(20000) });
      if (!res.ok) return;
      const data = await res.json();
      if (typeof data.max_age === "number") trailMaxAge = data.max_age;
      if (typeof data.max_points === "number") trailMaxPoints = data.max_points;

      const live = new Set(data.ids || []);
      // `ids` is authoritative. An incremental reply omits unchanged trails, so
      // absence from `trails` cannot mean "gone" — only absence from `ids` does.
      for (const id of Object.keys(trailData)) {
        if (!live.has(id)) { delete trailData[id]; trailEpoch.delete(id); }
      }
      const replace = new Set(data.full || []);
      for (const [id, pts] of Object.entries(data.trails || {})) {
        if (replace.has(id) || !trailData[id]) {
          trailData[id] = pts.slice();
        } else {
          // Append only genuinely newer points; a cursor slightly behind the
          // server costs a few duplicates rather than a corrupted trail.
          const last = trailData[id][trailData[id].length - 1];
          const lastT = last ? last[2] : -Infinity;
          for (const p of pts) if (p[2] > lastT) trailData[id].push(p);
        }
      }
      for (const [id, epoch] of Object.entries(data.epochs || {})) trailEpoch.set(id, epoch);
      const now = data.now || Date.now() / 1000;
      for (const id of Object.keys(trailData)) pruneTrail(trailData[id], now);
    } catch { /* keep last trails on a transient error */ }
  }

  async function init() {
    try {
      const cfg = await (await fetch("/api/config", {
        signal: AbortSignal.timeout(CONFIG_TIMEOUT_MS),
      })).json();
      if (cfg.poll_interval) pollMs = Math.max(500, cfg.poll_interval * 1000);
      // Config order is the stable one: it survives a heli dropping off the feed.
      if (Array.isArray(cfg.groups) && cfg.groups.length) registerGroups(cfg.groups);
      else if (Array.isArray(cfg.tracked)) registerGroups([{ name: DEFAULT_GROUP, ids: cfg.tracked }]);
      // Tile host and opening view, so a provider change is a .env edit.
      if (cfg.tiles?.url) tileUrl = cfg.tiles.url;
      if (cfg.tiles?.attribution) tileAttrib = cfg.tiles.attribution;
      tileMaxZoom = clampZoom(cfg.tiles?.max_zoom, tileMaxZoom, 1);
      if (Number.isFinite(cfg.home?.lat) && Number.isFinite(cfg.home?.lon)) {
        homeView = {
          center: [cfg.home.lat, cfg.home.lon],
          zoom: clampZoom(cfg.home.zoom, homeView.zoom),
        };
      }
    } catch { /* fall back to the literals at the top of this file */ }

    // Only now, with a tile host and an opening view settled, is it worth asking
    // the browser for any tiles at all.
    lastView = { ...homeView };
    buildMap(document.getElementById("map"), window.L, homeView);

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

    // Aircraft first, trails second. Trails used to be awaited before the first
    // tick, which meant nothing at all appeared until a cold client had been sent
    // every point of every trail — a megabyte or more, and the one payload here
    // that is measured in megabytes. Markers are what a visitor is waiting to see,
    // they cost 8 KiB, and the history draws itself in a moment either way.
    await tick();
    startLoop(tick, pollMs);
    await fetchTrails();
    // Draw the history as soon as it lands rather than on the next tick, which
    // could be a whole POLL_INTERVAL away.
    if (map && lastAircraft.length) renderMap(lastAircraft);
    startLoop(fetchTrails, TRAILS_MS);
  }

  init();
})();
