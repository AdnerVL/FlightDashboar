# Helicopter Fleet Dashboard

Internal, real-time dashboard that tracks a fleet of helicopters on an
OpenStreetMap view. It reads ADS-B positions from your feeder's
`aircraft.json` (readsb / dump1090-fa format), filters to the tracked
Mode-S hex codes, and serves a live map + status panel.

```
 feeder (aircraft.json)  ──poll 1s──▶  FastAPI backend  ──HTTP──▶  Leaflet dashboard
        + basic auth                 (filters the tracked fleet)    (OpenStreetMap)
                                          ▲
 ADSBiq zone channel  ──push 1s────────── ┤   (WebSocket, 250nm around the station)
 airplanes.live       ──poll, on demand── ┘   (whatever the zone can't reach)
```

The receiver is the primary source and the only one polled every second. An
aggregator is asked only about aircraft it has no fresh position for, which is
how a fleet spread across two states works from one antenna — see
[Fallbacks](#notes).

Aircraft are grouped by agency, so a multi-county fleet reads as a handful of
named groups rather than one long list — see [Fleet groups](#fleet-groups).

## Configuration

All settings live in `.env` (never committed — it holds the feeder password and
the ADSBiq token). Copy `.env.example` to `.env` and fill it in. The file is read
once at import, so **any `.env` edit needs a server restart** to take effect:

| Variable | Meaning |
| --- | --- |
| `FEEDER_URL` | URL of the feeder's `aircraft.json` |
| `FEEDER_USER` / `FEEDER_PASS` | HTTP basic auth for the feeder (optional) |
| `POLL_INTERVAL` | Seconds between feeder polls (default `1.0`) |
| `HELI_HEXES` | Comma-separated aircraft to track: US tail numbers (`N12345`, converted to their ICAO hex and also matched on callsign) and/or 6-char Mode-S hex codes. Order sets the trail colors — see Notes. Ignored when `fleet.json` exists |
| `FALLBACK_ENABLED` | `true` to fill in helis the local receiver can't hear from an aggregator |
| `FALLBACK_PROVIDERS` | Which fallbacks are on: `adsbiq` (the zone stream), `airplanes.live` (polled). Order applies to the polled ones (default `adsbiq,airplanes.live`) |
| `ADSBIQ_WS_URL` | ADSBiq WebSocket base (default `wss://api.adsbiq.com/ws`); `lat`/`lon` are appended to make it the **zone** channel |
| `ADSBIQ_TOKEN` | ADSBiq feeder API key. Optional — ADSBiq also authenticates a feeder by source IP, so it is only needed when the dashboard runs off the receiver's box |
| `STATION_LAT` / `STATION_LON` | The receiver's location, which centers the 250 nm ADSBiq zone (default: the Fruitland Park, FL station) |
| `FALLBACK_URL` | airplanes.live hex endpoint |
| `FALLBACK_MIN_INTERVAL` | Seconds between polled-provider requests (default `10`). Once ADSBiq streams the zone, this path only serves aircraft outside it, and 1/s earns a 429 |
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

Restarting is cheap but not free: trails live in memory only, so every
breadcrumb history starts over (see Notes).

### Layout

| File | Role |
| --- | --- |
| `app/config.py` | Reads `.env` and `fleet.json` once at import into one `settings` object |
| `app/poller.py` | The polling loop, the feed→dashboard shape mapping, and the in-memory state (positions, trails, staleness) |
| `app/fallback.py` | The ADSBiq zone WebSocket client (connect, reconnect, patch merging) and one class per polled aggregator, each holding its own rate limit. Speaks to the networks only — the poller does the matching and bookkeeping |
| `app/nnumber.py` | US tail number → ICAO hex conversion |
| `app/main.py` | FastAPI routes and static-asset cache handling |
| `static/` | The dashboard itself: `index.html`, `app.js`, `style.css` |

Adding an aggregator means a subclass of `FallbackProvider` with a `fetch()` and
an entry in `_ALIASES` / `_build`; nothing in the poller needs to change as long
as the network returns the adsb.lol v2 shape.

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
| `GET /api/health` | Poller status / last error, plus which fallbacks are configured |
| `GET /api/config` | Non-secret settings the UI needs: the tracked list, the groups in slot order, and the active fallback providers. Never the feeder credentials or the ADSBiq token |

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
    is consumed as a **WebSocket on the zone channel** —
    `wss://api.adsbiq.com/ws/?lat=…&lon=…` — which pushes every aircraft within
    **250 nm of `STATION_LAT`/`STATION_LON` once a second**. The two alternatives
    are both too slow to place a moving helicopter: the default global channel
    pushes every 10 s, and the contributor REST tier allows one request per 20 s.
    Frames are adsb.lol-v2-shaped, so the feed parser needs no changes.
  - **Zone deltas are patches, not aircraft.** After the opening `full` frame the
    server sends only changed fields — a frame may carry `gs` and `track` with no
    position at all, and never repeats a registration or type — so
    `app/fallback.py` merges patches into a record per tracked hex and hands on
    the merged record. `seen_pos` travels in the patches, so a position that
    stops being re-sent ages out correctly instead of looking fresh forever.
    A `remove` list drops an aircraft; a sequence gap is logged (later patches
    recover on their own, but it is the first thing to check if a trail has a
    hole); a reconnect discards merged state and waits for a fresh seed.
  - **Zone radius is a coverage limit.** 250 nm of Fruitland Park covers every
    Florida agency in the roster and nothing near Lake County, Indiana — those
    aircraft are reached by airplanes.live, which is why both are configured.
  - **airplanes.live** takes every missing hex in one comma-separated request,
    every `FALLBACK_MIN_INTERVAL` seconds. Sustained 1/s polling gets a 429 with
    a ~10 s `Retry-After` — which the provider honors on its own — and buys
    nothing, since the aircraft it is asked about are exactly the ones no faster
    source can see at all.
- **"feeder down" means our poll failed, not that the receiver is dead.** The
  badge is just `poll_ok`, so a healthy feeder that is merely *far away* reads
  the same as an unplugged one — the reason is in the footer (`⚠ ConnectTimeout`),
  not the badge. The usual cause is reaching a `ts.net` feeder over public
  Tailscale **Funnel** instead of from inside the tailnet: the first connect and
  TLS handshake cost ~11 s there versus ~2 s once the connection is pooled, and
  milliseconds on the tailnet proper. `FEEDER_CONNECT_TIMEOUT_S` /
  `FEEDER_READ_TIMEOUT_S` in `app/poller.py` are sized for that cold start and are
  intentionally independent of `POLL_INTERVAL` — patience belongs to the network
  path, not to how often the path is walked. Note that a path this slow cannot
  sustain `POLL_INTERVAL=1.0` anyway: the loop settles at whatever one round trip
  costs. Putting the dashboard on the tailnet is the real fix; the timeout only
  stops a slow path from looking like a broken one.
- **Feed clocks are not in the same unit.** airplanes.live reports `now` in
  **milliseconds**; the ADSBiq stream and readsb's `aircraft.json` report
  seconds, and nothing in the payload says which. `fallback._feed_clock`
  infers it from magnitude, because `position_time` is computed off that clock:
  read as seconds, a millisecond value puts the fix ~56,000 years in the future,
  where it never ages. That aircraft then reads permanently "live", no fallback
  is ever asked for it again, and — since every later point looks *older* than
  it while sitting above the 24 h cutoff — one such breadcrumb wedges a trail
  for good, leaving a single stranded point drawn straight to the live marker.
  `normalize` therefore also clamps `position_time` to our own clock, and
  `_record_trail` drops any point stamped ahead of it: a position cannot have
  been observed in the future, so nothing legitimate is lost, and no new
  aggregator can reintroduce the same silent failure.
- **Which source wins** (`FeederState._accepts`): sources are ranked — the
  receiver first, then the fallbacks in the order `FALLBACK_PROVIDERS` lists them
  — and **staleness, not raw recency, is the tiebreak**. A lower-ranked source
  may only write once what's on screen has gone stale, so it fills gaps instead
  of competing; a higher-ranked one takes over as soon as its own position is
  fresh, even if a second or two behind. That second rule matters more than it
  looks: two networks watching the same helicopter are always fractionally apart,
  so on recency alone whichever answered first would own the aircraft
  indefinitely — including an aggregator that beat the local receiver to the
  first poll. A handover can step a position backwards once; trails never record
  a point older than their last, so nothing doubles back.
