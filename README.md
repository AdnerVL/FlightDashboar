# Helicopter Fleet Dashboard

Internal, real-time dashboard that tracks a fleet of helicopters on an
OpenStreetMap view. It reads ADS-B positions from your feeder's
`aircraft.json` (readsb / dump1090-fa format), filters to the tracked
Mode-S hex codes, and serves a live map + status panel.

```
 feeder (aircraft.json)  ──poll──▶  FastAPI backend  ──HTTP──▶  Leaflet dashboard
        + basic auth              (filters the tracked fleet)    (OpenStreetMap)
```

Aircraft are grouped by agency, so a multi-county fleet reads as a handful of
named groups rather than one long list — see [Fleet groups](#fleet-groups).

## Configuration

All settings live in `.env` (never committed — it holds the feeder password).
Copy `.env.example` to `.env` and fill it in:

| Variable | Meaning |
| --- | --- |
| `FEEDER_URL` | URL of the feeder's `aircraft.json` |
| `FEEDER_USER` / `FEEDER_PASS` | HTTP basic auth for the feeder (optional) |
| `POLL_INTERVAL` | Seconds between feeder polls (default `1.0`) |
| `HELI_HEXES` | Comma-separated aircraft to track: US tail numbers (`N12345`, converted to their ICAO hex and also matched on callsign) and/or 6-char Mode-S hex codes. Order sets the trail colors — see Notes. Ignored when `fleet.json` exists |
| `FALLBACK_ENABLED` | `true` to fill in helis the local receiver can't hear from an aggregator |
| `FALLBACK_PROVIDERS` | Which aggregators, in the order they get asked: `adsbiq`, `airplanes.live` (default `adsbiq,airplanes.live`) |
| `ADSBIQ_URL` | ADSBiq API base (default `https://api.adsbiq.com/v2`) |
| `ADSBIQ_TOKEN` | ADSBiq feeder API key. Optional — ADSBiq also authenticates a feeder by source IP, so it is only needed when the dashboard runs off the receiver's box |
| `ADSBIQ_MIN_INTERVAL` | Seconds between ADSBiq requests (default `20`, the contributor tier's limit) |
| `FALLBACK_URL` | airplanes.live hex endpoint |
| `LISTEN_HOST` / `LISTEN_PORT` | Where the dashboard server binds |

### Fleet groups

A fleet spanning several agencies goes in `fleet.json` instead of `HELI_HEXES`
— an object of **group display name → aircraft**, in the order you want them
listed. Copy `fleet.example.json` to `fleet.json` and fill it in (it is
gitignored, like `.env`, since it is the same roster data):

```json
{
  "Example County SO": [
    { "tail": "N12345", "hex": "a1b2c3" },
    { "tail": "N678CD" }
  ],
  "Example State Police": [
    { "hex": "a0f1e2" },
    "N911AB"
  ]
}
```

The group key is free text, so it can be any label — county, agency, mission.
An aircraft listed in two groups stays in the first one.

Each aircraft gives `tail`, `hex`, or both (a bare string still works and is
read the same way `HELI_HEXES` reads it):

| Given | Matched on |
| --- | --- |
| `tail` only | hex computed from the tail number, plus the callsign |
| `hex` only | that hex; the row is labelled with the hex |
| both | the **given** hex, plus the callsign — a hex that disagrees with the one computed from the tail is logged, not silently followed |

Spelling out both is worth the keystrokes: the hex is what the feed actually
matches on, so pinning it keeps an aircraft trackable even where the
tail-to-hex conversion doesn't hold, and the mismatch warning catches a typo
that would otherwise have you watching somebody else's helicopter.

`fleet.json` wins when it is present; delete it and the flat `HELI_HEXES` list
takes over with everything in one group named `Fleet`. A `fleet.json` that
won't parse logs a warning and falls back to `HELI_HEXES` rather than stopping
the server — a stray comma shouldn't ground a dashboard whose helicopters are
in the air. Both are read once at startup, so **editing either means a
restart.**

## Run

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows PowerShell:  .venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m app.main
```

Then open `http://<host>:<LISTEN_PORT>/` (default `http://localhost:8000/`).

## Using the dashboard

The sidebar lists every tracked aircraft under its agency. Two things are
adjustable and they are deliberately independent — hiding clutter in the list
is not the same as choosing what the map follows:

| Click | Effect |
| --- | --- |
| **▾ caret** on a group header | Folds that agency's rows away. The map is untouched; its helicopters stay visible. Remembered across reloads |
| **Group header** (name or count) | Frames or unframes that whole agency **on the map**. Its rows stay in the list |
| **An aircraft row** | Frames or unframes that one helicopter |
| **A map marker** | Follows just that helicopter, zoomed in. Click empty map to go back to framing everything selected |

Each group header carries its own live/total count, and its left edge bar shows
how much of the agency is on the map — solid when all of it is, faint when only
some. A folded agency stays on screen as a dimmed header with its counts, so
putting one away never hides the fact that it exists.

Collapsed groups are stored in the browser's `localStorage`, per browser rather
than per server: folding away the agencies you don't watch is a preference that
should outlive a reload, and it is not something to push onto everyone else
looking at the same dashboard.

## API

| Endpoint | Description |
| --- | --- |
| `GET /` | The dashboard UI, with its asset URLs mtime-stamped |
| `GET /api/aircraft` | Current state of every tracked helicopter, each tagged with its group |
| `GET /api/trails` | Breadcrumb history per helicopter |
| `GET /api/health` | Poller status / last error |
| `GET /api/config` | Non-secret settings the UI needs, including the tracked list and the groups in slot order |

## Notes

- **Marker colors**: green = live position (< 30 s old), amber = stale,
  grey = no signal. Markers rotate to the reported track.
- **Trail colors** encode *which helicopter*, not its status — blue / orange /
  aqua, crossed with solid / dashed / dotted for up to nine aircraft. Slots are
  handed out in config order and never reassigned, so one heli dropping off the
  feed doesn't repaint the rest; the fleet panel shows each trail's key. A trail
  dims when its heli stops reporting. Adding a tenth heli means adding a fourth
  dash pattern, not a fourth hue — the three hues are chosen to stay
  distinguishable under red-green color blindness, and a fourth breaks that.
- **Slots are group-local**: the nth aircraft *within its group*, so styles
  repeat across groups. Nine styles cannot identify a large multi-agency fleet,
  but they identify one agency's helicopters — which is the view you get once
  you deselect the other groups. The group header is what tells repeats apart.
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
- **Editing `app.js` or `style.css`** needs only a reload, not a restart — but
  the URLs are stamped with each file's mtime (`app.js?v=…`) and served
  `Cache-Control: no-cache`. Both are there because Starlette otherwise sends
  no cache directive at all, which lets a browser apply *heuristic* freshness
  and quietly keep running an old copy: no error, no stale marker, just a
  dashboard that ignores your change. The stamp makes an edited file a
  different URL, so the old one cannot be reused however it was cached. A tab
  left open from before an edit still runs the old code until it is reloaded —
  the server cannot reach into a page that never asks it for anything.
- **Fallbacks**: aggregators are only asked about helis the local feeder can't
  see, only when `FALLBACK_ENABLED=true`, and each one only for what the one
  before it didn't supply. A card shows which source its position came from
  (`local`, `adsbiq`, `airplanes.live`). Each provider holds its own request
  clock, so one being down or rate-limited costs nothing but its own coverage.
  - **ADSBiq** ([adsbiq.com](https://adsbiq.com)) is free while you feed it, and
    its endpoints are adsb.lol-v2-shaped, so the feed parser needs no changes.
    The contributor tier allows **one request per 20 seconds**, and `/hex/{hex}`
    takes a single hex — so the dashboard pulls the whole-network `/all`
    snapshot once per interval and filters the fleet out of it locally, rather
    than spending eight minutes walking a 19-ship roster one aircraft at a time.
    That snapshot is **≈3.9 MB** (≈6,700 aircraft), i.e. **~17 GB/day** at a
    20s interval: raise `ADSBIQ_MIN_INTERVAL` if that matters on your
    connection. A 429 backs the provider off on its own.
  - **airplanes.live** takes every missing hex in one comma-separated request.
    Please respect their usage policy (≈1 request/sec).
