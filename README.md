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
| `HELI_HEXES` | Comma-separated Mode-S hex codes to track (lowercase) |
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
| `GET /api/health` | Poller status / last error |
| `GET /api/config` | Non-secret settings the UI needs |

## Notes

- **Marker colors**: green = live position (< 30 s old), amber = stale,
  grey = no signal. Markers rotate to the reported track; trails show the
  last ~60 positions.
- **Internet**: map tiles come from `tile.openstreetmap.org` and Leaflet from
  a CDN, so the browser needs outbound internet. For a fully air-gapped LAN,
  vendor Leaflet locally and point the tile layer at a self-hosted tile server.
- **Fallback**: airplanes.live is only queried for helis the local feeder
  can't see, and only when `FALLBACK_ENABLED=true`. Please respect their usage
  policy (≈1 request/sec).
