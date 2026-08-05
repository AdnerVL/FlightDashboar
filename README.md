# Helicopter Fleet Dashboard

Internal, real-time dashboard that tracks a fleet of helicopters on an
OpenStreetMap view. It reads ADS-B positions from your feeder's
`aircraft.json` (readsb / dump1090-fa format), filters to the tracked
Mode-S hex codes, and serves a live map + status panel.

```text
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
| `POLL_INTERVAL` | Seconds between feeder polls (default `1.0`). A ceiling on the rate, not a guarantee — if one round trip costs more than this, that is the real interval. See Notes |
| `HELI_HEXES` | Comma-separated aircraft to track: US tail numbers (`N12345`, converted to their ICAO hex and also matched on callsign) and/or 6-char Mode-S hex codes. Order sets the trail colors — see Notes. Ignored when `fleet.json` exists |
| `FALLBACK_ENABLED` | `true` to fill in helis the local receiver can't hear from an aggregator |
| `FALLBACK_PROVIDERS` | Which fallbacks are on: `adsbiq` (the zone stream), `airplanes.live` (polled). Order applies to the polled ones (default `adsbiq,airplanes.live`) |
| `ADSBIQ_WS_URL` | ADSBiq WebSocket base (default `wss://api.adsbiq.com/ws`); `lat`/`lon` are appended to make it the **zone** channel |
| `ADSBIQ_TOKEN` | ADSBiq feeder API key. Optional — ADSBiq also authenticates a feeder by source IP, so it is only needed when the dashboard runs off the receiver's box |
| `STATION_LAT` / `STATION_LON` | The receiver's location, which centers the 250 nm ADSBiq zone (default: the Fruitland Park, FL station) |
| `FALLBACK_URL` | airplanes.live hex endpoint |
| `FALLBACK_MIN_INTERVAL` | Seconds between polled-provider requests (default `10`). Once ADSBiq streams the zone, this path only serves aircraft outside it, and 1/s earns a 429 |
| `TILE_URL` | Map tile URL template, fetched **by each visitor's browser** (default OpenStreetMap's own host). See [Map tiles](#map-tiles) — the default is not suitable for a busy dashboard |
| `TILE_ATTRIBUTION` | Attribution HTML for the tile layer. A licence condition for most providers, not decoration |
| `TILE_MAX_ZOOM` | How far the tile layer admits it can go (default `19`). The automatic camera never exceeds 13, so this only bounds manual zoom |
| `HOME_ZOOM` | Zoom the map opens at, centered on `STATION_LAT`/`STATION_LON` (default `8`) |
| `LISTEN_HOST` / `LISTEN_PORT` | Where the dashboard server binds |

### Map tiles

Tiles are fetched by **each visitor's browser, directly from `TILE_URL`** — they
never pass through this server, and there is no tile-proxy route. That is the
right shape, but it is not a way around a tile host's usage limits: those are
enforced on the **referer and origin** of the requests rather than on which IP
each one came from, so spreading the load across a thousand visitors is the
pattern a usage policy names rather than a way around one.

The default host, `tile.openstreetmap.org`, **donates** its tiles. It is fine for
a handful of operators and will get your referer refused if you point real
traffic at it — and because those requests never touch this server, that failure
arrives as *visitors reporting a blank map* while every dashboard metric here
stays green. The server logs a warning at startup while `TILE_URL` still points
there. For anything busier, set it to a provider that sells this traffic
(MapTiler, Mapbox, Stadia, Thunderforest) or to your own tile server.

A provider key lives in `TILE_URL`, so `/api/config` publishes it to every
visitor. That is unavoidable — the browser is what makes the request — and it is
the intended model for these keys, but only if you **restrict the key to your
domain** at the provider.

Two smaller things the tile config now gets right:

- **No `{s}` subdomain placeholder.** Tile hosts serve over HTTP/2 from a single
  name; rotating across `a.`/`b.`/`c.` only fragments the browser's connection
  reuse and costs a handshake per subdomain.
- **The map opens at the station, not over the continent.** The opening view used
  to be the middle of the United States at zoom 4, so every visitor downloaded a
  screenful of tiles they never looked at and then flew to the fleet — two sets of
  tiles fetched to show one. The first automatic fit also jumps rather than
  animating, since a zoom animation renders the intermediate scales on the way and
  fetches a tile set for each.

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

A `fleet.json` that *parses* but lists no aircraft means an **empty fleet**, not a
fallback to `HELI_HEXES`: the file existing is the operator's answer, and quietly
reinstating whatever `HELI_HEXES` still held would put a fleet back on the map that
had just been removed. The distinction is "file absent" versus "file empty".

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

**Startup refuses a fatal misconfiguration** rather than limping. An unset or
non-HTTP `FEEDER_URL`, a `POLL_INTERVAL` of zero, an out-of-range port or station
coordinate all stop the server with the setting named. Survivable problems are
logged and started anyway: an empty roster, an aircraft with no resolvable hex
(callsign-only matching rarely works, since most feeds don't broadcast a
registration), or `FALLBACK_ENABLED=true` naming no usable provider. The resolved
config is logged at startup with the feeder URL's credentials stripped.

### Tests

```bash
pip install -e ".[dev]"
python -m pytest          # 118 tests, ~3s
python -m ruff check .
```

The suite is entirely offline and deterministic — no network, no sleeping, no
reading the operator's real `.env`. That is what the `cfg` parameter on
`build_providers`, `build_stream`, `poll_loop` and `_poll_feeder` is for: each test
builds the `Settings` it needs instead of arranging environment variables before
the first import.

`app/nnumber.py` is checked by walking **every** valid US N-number (915,399 of
them) and asserting the mapping is injective and covers `a00001`–`adf7c7` exactly.
Injectivity is the property that matters operationally: two aircraft colliding on
one hex means the dashboard silently tracks the wrong helicopter.

**Linting is optional** — nothing in the app or the test suite needs `ruff`, and
it is in `[project.optional-dependencies] dev` rather than `requirements.txt` for
that reason. The selected rules (`E,F,W,I,UP,B,SIM,RUF`, with `E501` off because
the long prose comments here are deliberate) catch unused imports, import order and
a handful of bug patterns. They do **not** include `ARG`, so an unused *argument*
passes — which is a real gap in a codebase whose refactors tend to leave a
parameter behind after its last use moves. Add `"ARG"` to `select` in
`pyproject.toml` if you want that caught; otherwise the test suite is doing the
load-bearing work here and the linter is a convenience.

### Layout

| File | Role |
| --- | --- |
| `app/config.py` | Reads `.env` and `fleet.json` once at import into one `settings` object; also URL redaction, fallback-name canonicalization, and config validation |
| `app/poller.py` | The polling loop, the feed→dashboard shape mapping, and the in-memory state (positions, trails, staleness, feed diagnostics) |
| `app/fallback.py` | The ADSBiq zone WebSocket client (connect, reconnect, patch merging) and one class per polled aggregator, each holding its own rate limit. Speaks to the networks only — the poller does the matching and bookkeeping |
| `app/nnumber.py` | US tail number → ICAO hex conversion |
| `app/main.py` | FastAPI routes, static-asset cache handling, startup validation |
| `static/` | The dashboard itself: `index.html`, `app.js`, `style.css` |
| `tests/` | Offline unit tests; `pyproject.toml` holds the pytest and ruff config |
| `.gitattributes` | Forces LF line endings repo-wide, so a diff shows what changed rather than which machine wrote the file |

### Adding a polled aggregator

A subclass of `FallbackProvider` implementing `fetch()`, plus an entry in
`config.FALLBACK_ALIASES` and a branch in `fallback.build_providers()`. Nothing in
the poller changes as long as the network returns the adsb.lol v2 shape
(`{"now": …, "ac": [ … ]}` — `_batch` and `_feed_clock` handle both time units).

```python
class MyNetwork(FallbackProvider):
    name = "mynetwork"                    # must match the FALLBACK_ALIASES value

    def __init__(self, base_url: str, *, min_interval: float = 10.0) -> None:
        # The base class holds only the rate limit and timeout; the endpoint is
        # the subclass's business.
        super().__init__(min_interval=min_interval, timeout=15.0)
        self.base_url = base_url.rstrip("/")

    async def fetch(self, client: httpx.AsyncClient, missing: list[str]) -> Batch:
        resp = await self._get(client, f"{self.base_url}/{','.join(missing)}")
        return _batch(resp.json())
```

If the endpoint puts the hex list in the URL path, batch it the way `AirplanesLive`
does — an unbounded fleet eventually builds a URL the server rejects, and that
failure is all-or-nothing.

| Member | Contract |
| --- | --- |
| `name` | The source label that reaches the UI, and the key `FeederState` ranks by. Must equal the canonical name in `FALLBACK_ALIASES`, or precedence silently falls to last place |
| `fetch(client, missing)` | Ask for these hexes and return a `Batch`. Called only when `due()`, and only with aircraft nothing higher-ranked has a fresh position for |
| `self._get(client, url)` | **Use this, not `client.get`.** It applies the provider's timeout, charges the request against the rate limit whether or not it succeeded, and honors a 429's `Retry-After` |
| `due(now)` / `defer(s, now=)` | The rate-limit clock. The poll loop calls `due()`; `_get` calls `defer()` for you |

Neither `fetch()` nor `_get()` takes a `now`: the rate-limit clock is deliberately
measured from when a request *finishes*, since a request can itself take most of the
interval (a 15 s timeout against a 10 s limit), and dating the next slot from before
it would quietly shrink the interval by however long the last one took.

Whatever `fetch()` returns still cannot overwrite a fresher, higher-ranked position
— `FeederState._accepts` decides that, not the provider. See
[Which source wins](#notes).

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
| `GET /api/aircraft` | Current state of every tracked helicopter, each tagged with its group, plus a `feed` block (see [Feed diagnostics](#feed-diagnostics)) |
| `GET /api/trails` | Breadcrumb history per helicopter. **Incremental** — see below |
| `GET /api/health` | Poller status / last error / feed diagnostics, plus which fallbacks are configured. **`503` when degraded** |
| `GET /api/config` | Non-secret settings the UI needs: the tracked list, the groups in slot order, and the active fallback providers. Never the feeder credentials or the ADSBiq token |

`GET /api/health` returns **`200` only when the last feeder poll succeeded and
both background tasks are alive**; otherwise `503` with `status: "degraded"` and a
`task_failure` string. The status code carries the verdict on purpose: a body-only
`poll_ok: false` behind a `200` is not something an external monitor can act on
without parsing JSON. A background task that dies is reported here too — the app
would otherwise keep serving a frozen snapshot that reads as merely stale, with
the real cause visible nowhere.

`GET /api/trails` is incremental. Pass `?cur=` as comma-separated
`id:epoch:timestamp` items describing what you already hold, and only newer points
come back; omit it for a full send. Points are `[lat, lon, t]`.

```http
GET /api/trails?cur=N213LC:0:1785777358.8,N911AF:2:1785777301.2
```

| Response key | Meaning |
| --- | --- |
| `ids` | **Authoritative** list of aircraft that currently have a trail. An incremental reply omits unchanged trails, so absence from `trails` cannot mean "deleted" — only absence from `ids` does |
| `trails` | `id → [[lat, lon, t], …]`, only points newer than your cursor |
| `full` | Ids sent whole; **replace** rather than append |
| `epochs` | `id → epoch`. Send it back in the next cursor |
| `max_age` / `max_points` | The server's own retention rule, so a client can prune its copy the same way |

An aircraft's **epoch** changes when its trail was discarded and restarted rather
than extended (a 30-minute contact gap, or a future-stamped point being purged).
An append cannot express that — the client is holding a finished flight — so those
are sent whole and listed in `full`.

Cursors are **per aircraft rather than one shared watermark**: a helicopter that
stops reporting would otherwise pin a single watermark and drag every other trail
back to a full send.

Why it is incremental at all: the old endpoint returned every point of every trail
and the client refetched the lot every ten seconds. At the configured cap that is
271 KiB per aircraft — about **4 MiB per response** for a full fleet, ~1.5 GiB/hour
for one open tab — and roughly **96 ms of `json.dumps`** per request, on the same
event loop that is supposed to be polling the feeder once a second. Trails are
append-only, so nearly all of it was history the client already had.

## Feed diagnostics

**Every aircraft reading "no signal" has two completely different causes, and the
dashboard used to show the same thing for both:** the fleet isn't transmitting, or
the roster's hex codes match nothing in the feed. A healthy feeder and a wrong
roster look identical from the outside — `poll_ok: true`, nineteen grey cards.

`/api/aircraft` and `/api/health` therefore report a `feed` block:

| Field | Meaning |
| --- | --- |
| `feed_aircraft` | Aircraft in the last feeder response — the receiver's whole view, not just ours |
| `feed_matched` | How many of those were on the roster |
| `matched_total` | Cumulative matches since startup |
| `last_match_time` | When anything on the roster was last seen |
| `never_matched` | Tracked ids that have **never** matched since startup |
| `uptime` | Seconds since the poller started |
| `roster_suspect` | The server's judgement that the hexes are actually wrong (see below) |

Read it like this:

| Symptom | Meaning |
| --- | --- |
| `roster_suspect: true` | **The roster is wrong.** The receiver hears plenty, none of it is ours, and enough time has passed that it should have been. Check the hex codes in `never_matched` |
| `feed_aircraft` > 0, `matched_total` > 0, all cards grey now | The fleet is simply **not flying** — the roster is proven correct by past matches |
| `feed_aircraft` = 0 | The **receiver** hears nothing at all — antenna, or `FEEDER_URL` pointing at a dead feed |
| `poll_ok: false` | We can't reach the feeder. The reason is in `last_error` |

The footer says which of these it is rather than leaving the panel silent, and
`never_matched` names the specific aircraft to check.

**Why `roster_suspect` is time-gated.** A hex is only provable *wrong* by a match
that never happens — a parked helicopter and a typo are indistinguishable until it
flies. So "nothing has ever matched" is the *normal* state immediately after a
restart, and treating it as an accusation would fire on every restart of a fleet
that happens to be on the ground. The flag needs `ROSTER_SUSPECT_AFTER_S`
(30 minutes) of uptime first, and one past match clears it permanently. A false
accusation here sends someone auditing hex codes that were correct all along.

To check a roster against reality without waiting for a helicopter to fly, ask an
aggregator for the hexes directly — anything it returns is currently airborne, so an
empty answer means "none flying", not "wrong hex":

```bash
curl "https://api.airplanes.live/v2/hex/a1c5a4,ac9a68" | python -m json.tool
```

If a hex comes back with a **different** registration than the tail you expect, that
is the typo. See also the mismatch warning under [Fleet groups](#fleet-groups),
which catches a pinned `hex` that disagrees with the tail number at startup.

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
- **Trail history** is kept in memory by the poller, holding 24 h (capped at 9000
  points per aircraft) and cleared for anything offline longer than 30 minutes. It
  is **not persisted — restarting the server starts every trail over.** The client
  syncs it incrementally and prunes its own copy by the server's `max_age` /
  `max_points`, since it appends rather than refetches — see [API](#api).
- **Breadcrumbs are sampled by the shape of the flight, not by the clock**, which
  is what stops turns rendering as square corners. A fixed cadence cannot do both
  jobs at once: at 120 kt a helicopter covers ~600 m in 10 s while a standard-rate
  turn sweeps 30°, so a 10 s rule threw away the whole arc and drew one straight
  chord in its place — while *over*-sampling the straight legs, where the
  intermediate points carry no shape at all. Instead a turn past `TRAIL_TURN_DEG`
  (5°) records immediately, a straight leg gets a point every
  `TRAIL_STRAIGHT_MOVE_M` (500 m, about the old cadence), `TRAIL_MAX_INTERVAL_S`
  (30 s) keeps a hover progressing, and `TRAIL_MIN_INTERVAL_S` (2 s) floors it all
  so a 1 Hz feeder cannot flood a trail. Over a simulated flight with a 180° and a
  90° turn, the worst gap between the real flown path and the line drawn on the map
  falls from **206 m to 3 m** for 2.3× the points.
- **The client draws a spline through the breadcrumbs**, not straight segments —
  the other half of the same problem. It is a *centripetal* Catmull-Rom
  (`SPLINE_ALPHA`) precisely because the sampling above is uneven by design: plain
  Catmull-Rom overshoots and loops on unevenly spaced points, and an overshoot is
  worse than a corner, since it draws the helicopter somewhere it demonstrably
  never was. The curve interpolates every reported position, subdivides only where
  the path actually bends (a straight run costs nothing), and falls back to a raw
  polyline past `SPLINE_MAX_INPUT` points.
- **The client polls in a self-scheduling chain, not on `setInterval`.** Three
  failure modes share one cause: `setInterval` doesn't wait for the previous
  request, so a server answering slower than the interval accumulates overlapping
  requests indefinitely; a `fetch` with no timeout can hang forever behind them;
  and a fixed interval keeps hammering a server that is down. Each delay is now
  measured from when the last response landed, requests carry a 15 s
  `AbortSignal.timeout`, and failures back off by doubling to 30 s — so a
  dashboard left open against a stopped server settles to one request every 30 s
  instead of one a second.
- **Errors shown in the browser are redacted.** httpx writes the full request URL
  into its exception messages, and `last_error` is published unauthenticated by
  `/api/aircraft` and `/api/health` on a server that binds `0.0.0.0` by default —
  so a single 401 from the feeder would otherwise hand any caller on the LAN the
  receiver's private hostname and any token in its query string. The whole URL is
  replaced with `<feeder>`, host included: the message's useful part is *what*
  failed, and an operator who needs the address has the log, where the full
  exception is written unredacted.
- **The fleet panel is keyboard-operable.** Rows and group headers are real
  controls (`role="button"`, tab stops, Enter/Space, a `:focus-visible` ring).
  They previously had a click listener and nothing else, so they were unreachable
  without a mouse — and the panel was rebuilt with `innerHTML = ""` on every tick,
  which destroyed whatever was focused once a second. Rows are now built once per
  aircraft and updated in place, and the list is only reordered when the order
  actually changes, with focus restored across it.
- **Internet**: map tiles come from `TILE_URL` and Leaflet from a CDN, so the
  browser needs outbound internet — and it is the *browser* that needs it, not
  this server, which never fetches either. For a fully air-gapped LAN, vendor
  Leaflet locally and point `TILE_URL` at a self-hosted tile server. See
  [Map tiles](#map-tiles) for why that setting matters well before air-gapping does.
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
  - **airplanes.live** is asked for the missing hexes every
    `FALLBACK_MIN_INTERVAL` seconds, in **batches of 30**. The hex list rides in
    the URL path, so an unbounded fleet eventually builds a URL the server
    rejects — and that failure is all-or-nothing: one over-long request means
    *zero* fallback coverage rather than partial. Batching also isolates the
    failure, so one rejected batch doesn't discard the ones that answered.
    Sustained 1/s polling gets a 429 with a ~10 s `Retry-After` — which the
    provider honors on its own — and buys nothing, since the aircraft it is asked
    about are exactly the ones no faster source can see at all. Its rate-limit
    clock is dated from when a request *finishes*, not when the poll cycle began:
    a 15 s timeout against a 10 s limit would otherwise quietly shrink the
    interval by however long the last request took, which is exactly when a
    provider is slow because it is already unhappy with us.
- **"feeder down" means our poll failed, not that the receiver is dead.** The
  badge is just `poll_ok`, so a healthy feeder that is merely *far away* reads
  the same as an unplugged one — the reason is in the footer (`⚠ ConnectTimeout`),
  not the badge. The usual cause is reaching a `ts.net` feeder over public
  Tailscale **Funnel** instead of from inside the tailnet: the first connect and
  TLS handshake cost ~11 s there versus ~2 s once the connection is pooled, and
  milliseconds on the tailnet proper. `FEEDER_CONNECT_TIMEOUT_S` /
  `FEEDER_READ_TIMEOUT_S` in `app/poller.py` are sized for that cold start and are
  intentionally independent of `POLL_INTERVAL` — patience belongs to the network
  path, not to how often the path is walked. Putting the dashboard on the tailnet
  is the real fix; the timeout only stops a slow path from looking like a broken
  one.
- **A path this slow cannot sustain `POLL_INTERVAL=1.0`,** and the interval then
  becomes a fiction: the loop runs flat out at whatever one round trip costs and
  the sleep is zero. Measured over Funnel: ~12 s for the first request, then
  **~2.2 s warm** once the connection is pooled. So a configured `1.0` really
  polls about every 2.2 s. This is now said out loud — the first overrunning cycle
  logs a warning naming the measured duration and suggesting an interval, and
  `last_poll_duration` is reported by `/api/aircraft` and `/api/health`. The
  symptom otherwise was just "positions look older than `POLL_INTERVAL` suggests"
  with nothing pointing at why. Setting `POLL_INTERVAL` to roughly 1.5× the warm
  round trip stops the loop spinning without costing freshness it never had.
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
