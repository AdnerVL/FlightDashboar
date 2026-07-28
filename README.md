# Helicopter Fleet Dashboard

Internal, real-time dashboard that tracks a fleet of helicopters on an
OpenStreetMap view. It reads ADS-B positions from your feeder's
`aircraft.json` (readsb / dump1090-fa format), filters to the tracked
Mode-S hex codes, and serves a live map + status panel.

```
 feeder (aircraft.json)  ──poll──▶  FastAPI backend  ──HTTP──▶  Leaflet dashboard
        + basic auth                 (filters HELI_HEXES)         (OpenStreetMap)
```

## Configuration

All settings live in `.env` (never committed — it holds the feeder password).
Copy `.env.example` to `.env` and fill it in:

| Variable | Meaning |
| --- | --- |
| `FEEDER_URL` | URL of the feeder's `aircraft.json` |
| `FEEDER_USER` / `FEEDER_PASS` | HTTP basic auth for the feeder (optional) |
| `POLL_INTERVAL` | Seconds between feeder polls (default `1.0`) |
| `HELI_HEXES` | Comma-separated aircraft to track: US tail numbers (`N12345`, converted to their ICAO hex and also matched on callsign) and/or 6-char Mode-S hex codes. Order sets the trail colors — see Notes |
| `FALLBACK_ENABLED` | `true` to query airplanes.live for out-of-range helis |
| `FALLBACK_URL` | airplanes.live hex endpoint |
| `LISTEN_HOST` / `LISTEN_PORT` | Where the dashboard server binds |

## Run

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows PowerShell:  .venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m app.main
```

Then open `http://<host>:<LISTEN_PORT>/` (default `http://localhost:8000/`).

## API

| Endpoint | Description |
| --- | --- |
| `GET /` | The dashboard UI |
| `GET /api/aircraft` | Current state of every tracked helicopter |
| `GET /api/trails` | Breadcrumb history per helicopter |
| `GET /api/health` | Poller status / last error |
| `GET /api/config` | Non-secret settings the UI needs, including the tracked list in slot order |

## Notes

- **Marker colors**: green = live position (< 30 s old), amber = stale,
  grey = no signal. Markers rotate to the reported track.
- **Trail colors** encode *which helicopter*, not its status — blue / orange /
  aqua, crossed with solid / dashed / dotted for up to nine aircraft. Slots are
  handed out in `HELI_HEXES` order and never reassigned, so one heli dropping
  off the feed doesn't repaint the rest; the fleet panel shows each trail's key.
  A trail dims when its heli stops reporting. Adding a tenth heli means adding a
  fourth dash pattern, not a fourth hue — the three hues are chosen to stay
  distinguishable under red-green color blindness, and a fourth breaks that.
- **Pop out map** (sidebar footer) moves the map into a floating always-on-top
  window via the Document Picture-in-Picture API, so it stays visible over other
  apps. The map is rebuilt in that window rather than moved into it — Leaflet
  binds its drag handlers to the document its own script was loaded in, so the
  pop-out loads its own copy of Leaflet or panning would silently stop working.
  Needs a Chromium browser (Edge/Chrome 116+) in a secure context: **localhost
  or HTTPS**. Reaching the dashboard over plain HTTP from another machine
  disables the button — the API isn't exposed there.
- **Trail history** is kept in memory by the poller: a point at most every 10 s,
  holding 24 h (capped at 9000 points per aircraft), and cleared for anything
  offline longer than 30 minutes. It is **not persisted — restarting the server
  starts every trail over.**
- **Internet**: map tiles come from `tile.openstreetmap.org` and Leaflet from
  a CDN, so the browser needs outbound internet. For a fully air-gapped LAN,
  vendor Leaflet locally and point the tile layer at a self-hosted tile server.
- **Fallback**: airplanes.live is only queried for helis the local feeder
  can't see, and only when `FALLBACK_ENABLED=true`. Please respect their usage
  policy (≈1 request/sec).
