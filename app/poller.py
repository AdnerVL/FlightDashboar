"""Background feeder poller.

Polls the ADS-B feeder's aircraft.json on an interval, filters the tracked
helicopter hexes, and keeps the latest known state in memory. Helicopters the
local receiver cannot hear are optionally filled in from the aggregators in
app/fallback.py, each asked in turn on its own rate limit.

The feed format is the readsb / dump1090-fa aircraft.json schema:
    { "now": <unix-seconds>, "aircraft": [ { "hex": ..., "lat": ..., ... } ] }
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings, TrackedHeli, settings
from .fallback import AdsbIqZoneStream, FallbackProvider, build_providers, canonical_providers

log = logging.getLogger("poller")

# Consider a position "stale" once it is older than this many seconds.
STALE_AFTER_S = 30.0
# Source label for the local receiver, which outranks every fallback.
LOCAL_SOURCE = "local"
# Drop a cached helicopter entirely if we have not seen a position in this long.
FORGET_AFTER_S = 900.0
# How long the process must have been up before "nothing on the roster has ever
# matched" is treated as evidence the roster is wrong rather than evidence the
# fleet is parked. Generous on purpose: a false accusation here sends someone
# auditing hex codes that were correct all along.
ROSTER_SUSPECT_AFTER_S = 30 * 60

# --- Feeder request timeouts ---
# How patient one request to the feeder is, deliberately *not* derived from
# POLL_INTERVAL: patience is a property of the network path, and how often we walk
# that path says nothing about how long it takes. Deriving one from the other cost
# us the feeder entirely on a slow path — a `ts.net` URL reached over public
# Tailscale Funnel rather than from inside the tailnet, where the first connect and
# TLS handshake run ~11 s against a 5 s budget. That failure then sustained itself:
# a timeout discards the half-open connection, so the next poll paid the same
# cold-start cost and failed identically, while the same feeder answers in ~2 s
# once its connection is pooled. Generous enough to get warm, short enough that a
# genuinely dead feeder is still reported promptly.
FEEDER_CONNECT_TIMEOUT_S = 20.0
FEEDER_READ_TIMEOUT_S = 20.0

# --- Breadcrumb trail retention ---
# Keep up to this much history in an active trail.
TRAIL_MAX_AGE_S = 24 * 3600
# A contact gap longer than this wipes the trail; a fresh one starts on return.
TRAIL_GAP_RESET_S = 30 * 60

# --- Breadcrumb trail sampling ---
# Breadcrumbs are sampled adaptively, because a fixed cadence is what made every
# turn draw as a square corner. At 120 kt a helicopter covers ~600 m in 10 s while
# a standard-rate turn sweeps 30°, so a 10 s sample rate threw away the entire arc
# and left one straight chord in its place — and it did that while *over*-sampling
# a straight leg, where the intermediate points carry no shape at all.
#
# So the point budget follows the shape of the flight instead of the clock: a turn
# is recorded at close to the feed's own resolution, and a straight leg costs about
# what it did before. The rules are read together in `_record_trail`.
#
# Floor. Nothing is recorded faster than this, so a 1 Hz feeder (or several feeds
# taking turns on one helicopter) cannot flood a trail with sub-second points.
TRAIL_MIN_INTERVAL_S = 2.0
# Heartbeat. Record eventually even when barely moving, so a hovering or taxiing
# helicopter's trail keeps a current tip instead of ending minutes behind it.
TRAIL_MAX_INTERVAL_S = 30.0
# Routine spacing along a straight leg — the only rule that fires in cruise.
TRAIL_STRAIGHT_MOVE_M = 500.0
# Heading change that earns an extra point mid-turn. 5° keeps a standard-rate turn
# (3°/s) sampled about every 2 s, which is the floor above: the arc is captured as
# finely as the feed can describe it.
TRAIL_TURN_DEG = 5.0
# ...but only once the aircraft has moved further than a hover's worth of GPS
# jitter, or a helicopter sitting on scene would record its own noise as a turn.
TRAIL_TURN_MOVE_M = 20.0
# Hard cap on points per trail, protecting the browser. Reached sooner than the 24h
# retention only by sustained maneuvering, which is the history worth keeping.
TRAIL_MAX_POINTS = 9000


# Mean Earth radius (IUGG), metres.
_EARTH_R_M = 6_371_008.8


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle metres between two positions (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_R_M * math.asin(min(1.0, math.sqrt(h)))


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle bearing from point 1 to point 2, in degrees."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360.0


def _heading_delta_deg(a: float, b: float) -> float:
    """Smallest absolute angle between two headings, 0-180 degrees."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _num(value: Any) -> float | None:
    """Coerce a feed value to float, tolerating None and the literal 'ground'."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("", "ground"):
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def normalize(ac: dict[str, Any], *, source: str, feed_now: float) -> dict[str, Any]:
    """Map a raw aircraft.json entry to the dashboard's stable shape."""
    alt_raw = ac.get("alt_baro", ac.get("alt_geom"))
    on_ground = isinstance(alt_raw, str) and alt_raw.strip().lower() == "ground"

    seen_pos = _num(ac.get("seen_pos"))
    lat = _num(ac.get("lat"))
    lon = _num(ac.get("lon"))

    # A position cannot have been observed in the future, so our own clock is the
    # ceiling. Without it a feed running ahead of us — or reporting its clock in
    # the wrong unit — hands out a position_time that never ages: `snapshot` calls
    # the aircraft permanently "live", `_missing_hexes` stops asking a fallback
    # about it, and `_record_trail` gets a point no later one can follow.
    position_time = (feed_now - seen_pos) if (seen_pos is not None) else feed_now

    return {
        "hex": str(ac.get("hex", "")).lower(),
        "callsign": (ac.get("flight") or "").strip() or None,
        "registration": (ac.get("r") or "").strip() or None,
        "type": (ac.get("t") or "").strip() or None,
        "category": ac.get("category"),
        "lat": lat,
        "lon": lon,
        "altitude": 0 if on_ground else _num(alt_raw),
        "on_ground": on_ground,
        "ground_speed": _num(ac.get("gs")),
        "track": _num(ac.get("track")),
        "vertical_rate": _num(ac.get("baro_rate") if ac.get("baro_rate") is not None else ac.get("geom_rate")),
        "squawk": ac.get("squawk"),
        "rssi": _num(ac.get("rssi")),
        "seen": _num(ac.get("seen")),
        "seen_pos": seen_pos,
        "source": source,
        # Absolute unix time this position was valid, so the client can age it.
        "position_time": min(position_time, time.time()),
    }


def _norm_callsign(value: Any) -> str | None:
    if not value:
        return None
    return str(value).strip().upper() or None


class FeederState:
    """Thread/async-safe-ish latest-state cache for the tracked helicopters.

    Access is confined to the asyncio event loop, so a plain dict is fine.
    State is keyed by each tracked helicopter's stable id (its tail number or
    hex), so out-of-range helis still appear and display order is preserved.
    """

    def __init__(self, helis: list[TrackedHeli], provider_order: list[str] | None = None) -> None:
        self.helis = helis
        # Lookups from feed identifiers back to a tracked heli id.
        self._by_hex = {h.hex: h.id for h in helis if h.hex}
        self._by_callsign = {cs: h.id for h in helis for cs in h.callsigns}
        # Source precedence: the receiver, then the fallbacks as configured. Passed
        # in rather than read from the global config so this class is constructible
        # in a test without arranging the environment first.
        order = provider_order if provider_order is not None else canonical_providers()
        self._source_rank = {name: i for i, name in enumerate([LOCAL_SOURCE, *order])}
        self.aircraft: dict[str, dict[str, Any]] = {}  # heli id -> latest normalized entry
        self.trails: dict[str, list[list[float]]] = {}  # heli id -> [[lat, lon, t], ...]
        # Bumped whenever a trail is discarded rather than extended. The client
        # syncs trails incrementally, so it needs to know the difference between
        # "here are more points" and "forget what you had, this is a new flight".
        self.trail_epoch: dict[str, int] = {}
        # Reported heading at each trail's newest point, which is what the turn rule
        # in `_record_trail` measures against. Kept beside the trail rather than as a
        # fourth column in it so the points stay the [lat, lon, t] triples the wire
        # format and the client both expect. None means the feed gave no track.
        self.trail_track: dict[str, float | None] = {}
        self.last_contact: dict[str, float] = {}        # heli id -> time of last fresh position
        self.last_poll_ok: bool = False
        self.last_poll_time: float | None = None
        self.last_poll_duration: float | None = None
        self.last_error: str | None = None
        self.feeder_now: float | None = None
        # --- Feed observability -------------------------------------------------
        # Every tracked helicopter reading "no signal" has two very different
        # causes — nothing is flying, or nothing is matching — and the dashboard
        # could not tell them apart. These counters can: a feed carrying hundreds
        # of aircraft while `matched_total` stays at zero means the roster's hexes
        # are wrong, not that the fleet is parked.
        self.feed_aircraft_count: int = 0       # aircraft in the last feeder response
        self.feed_matched_count: int = 0        # of those, ones on our roster
        self.matched_total: int = 0             # cumulative matches since startup
        self.last_match_time: float | None = None
        self.matched_ever: set[str] = set()     # heli ids matched at least once
        # "Nothing has ever matched" only means something once enough time has
        # passed that a match would be expected. Immediately after a restart it is
        # the normal state of a parked fleet, and a diagnostic that cries wolf on
        # every restart is one nobody reads by the time it is right.
        self.started_at: float = time.time()

    def match(self, ac: dict[str, Any]) -> str | None:
        """Return the tracked heli id this feed entry belongs to, or None."""
        hit = self._by_hex.get(ac.get("hex"))
        if hit:
            return hit
        return self._by_callsign.get(_norm_callsign(ac.get("callsign")))

    def tracked_raw(self, ac: dict[str, Any]) -> bool:
        """Could this *raw* feed entry be one of ours?

        A pre-filter for whole-network snapshots, where normalizing every
        aircraft on the continent to find twenty helicopters is most of the work
        done for nothing. Deliberately generous — ``ingest`` still decides what
        actually matches, so a false positive here costs one wasted normalize.
        """
        if str(ac.get("hex", "")).lower() in self._by_hex:
            return True
        return any(_norm_callsign(ac.get(key)) in self._by_callsign for key in ("flight", "r"))

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        items = []
        for heli in self.helis:
            ac = self.aircraft.get(heli.id)
            base = {
                "id": heli.id,
                "hex": ac.get("hex") if ac else heli.hex,
                "group": heli.group,
            }
            if ac is None:
                items.append({**base, "status": "no_signal"})
                continue
            age = None
            if ac.get("position_time") is not None:
                age = max(0.0, now - ac["position_time"])
            has_pos = ac.get("lat") is not None and ac.get("lon") is not None
            if not has_pos:
                status = "no_signal"
            elif age is not None and age > STALE_AFTER_S:
                status = "stale"
            else:
                status = "live"
            items.append({**ac, **base, "status": status, "age": age})
        return {
            "now": now,
            "poll_ok": self.last_poll_ok,
            "last_poll_time": self.last_poll_time,
            "last_poll_duration": self.last_poll_duration,
            "last_error": self.last_error,
            "feeder_now": self.feeder_now,
            "tracked_count": len(self.helis),
            "feed": self.feed_status(),
            "aircraft": items,
        }

    def _rank(self, source: Any) -> int:
        """Priority of a source — lower wins. Unknown sources sort last."""
        return self._source_rank.get(source, len(self._source_rank))

    def _accepts(self, heli_id: str, ac: dict[str, Any]) -> bool:
        """Whether this entry may replace what we already hold for the aircraft.

        Several sources describe the same helicopter at the same time — the
        receiver and the ADSBiq zone stream both once a second — so someone has to
        arbitrate, and it cannot be "last write wins" or a card's source and
        position would flap between feeds that disagree by fractions of a second.

        Sources are ranked: the receiver first, then the fallbacks in the order
        `FALLBACK_PROVIDERS` lists them. Staleness — not raw recency — is the
        tiebreak, in both directions:

        * A **lower-ranked** source may only write once what we hold has gone
          stale, so it fills gaps instead of competing.
        * A **higher-ranked** source takes over as soon as its own position is
          fresh, even if it is a second or two behind what is on screen. Two
          networks watching the same helicopter are always fractionally apart, and
          whoever happened to answer first would otherwise own the aircraft
          forever — which is exactly how the receiver's own coverage would end up
          losing to an aggregator that beat it to the first poll.

        The handover can therefore step a position slightly backwards, once.
        ``_record_trail`` won't record a point older than the last one, so a trail
        cannot double back.
        """
        cur = self.aircraft.get(heli_id)
        if cur is None:
            return True
        if cur.get("source") == ac.get("source"):
            return True  # same source: its latest word is the truth by definition
        cur_t, new_t = cur.get("position_time"), ac.get("position_time")
        cur_rank, new_rank = self._rank(cur.get("source")), self._rank(ac.get("source"))
        if new_rank < cur_rank:
            return new_t is None or (time.time() - new_t) <= STALE_AFTER_S
        if new_rank > cur_rank:
            return cur_t is None or (time.time() - cur_t) > STALE_AFTER_S
        # Same rank, different label: keep the newer position and nothing older.
        return cur_t is None or new_t is None or new_t >= cur_t

    def ingest(self, entries: list[dict[str, Any]]) -> None:
        for ac in entries:
            heli_id = self.match(ac)
            if heli_id is None:
                continue
            # Counted on a match, not on an accepted position: "we can see this
            # helicopter" and "this source won the arbitration" are different
            # facts, and it is the first one that tells you the roster is right.
            self.matched_total += 1
            self.matched_ever.add(heli_id)
            self.last_match_time = time.time()
            if ac.get("lat") is not None and self._accepts(heli_id, ac):
                self.aircraft[heli_id] = ac
                self._record_trail(heli_id, ac)
        # Forget positions we have not refreshed in a long time.
        now = time.time()
        for hid in list(self.aircraft):
            pt = self.aircraft[hid].get("position_time")
            if pt is not None and (now - pt) > FORGET_AFTER_S:
                del self.aircraft[hid]

    def _bump_epoch(self, heli_id: str) -> None:
        """Mark this trail's history as discontinuous with what a client holds."""
        self.trail_epoch[heli_id] = self.trail_epoch.get(heli_id, 0) + 1

    def _turned(
        self,
        heli_id: str,
        trail: list[list[float]],
        lat: float,
        lon: float,
        track: float | None,
    ) -> float:
        """Degrees the aircraft has turned since the trail's newest point.

        The reported track is preferred: it is the aircraft's own heading straight
        off ADS-B, so it registers a turn from the moment it begins and carries no
        positional noise. Only when a feed omits it do we read the turn off the
        trail's own geometry — the bearing we are travelling now against the bearing
        of the last recorded segment — and that fallback needs a segment long enough
        for its bearing to mean something, since over 20 m of hover jitter a bearing
        is nothing but noise and would report a turn on every poll.
        """
        last_track = self.trail_track.get(heli_id)
        if last_track is not None and track is not None:
            return _heading_delta_deg(track, last_track)
        if len(trail) < 2:
            return 0.0  # no previous segment to compare against yet
        prev, last = trail[-2], trail[-1]
        if _distance_m(prev[0], prev[1], last[0], last[1]) < TRAIL_TURN_MOVE_M:
            return 0.0
        return _heading_delta_deg(
            _bearing_deg(last[0], last[1], lat, lon),
            _bearing_deg(prev[0], prev[1], last[0], last[1]),
        )

    def _record_trail(self, heli_id: str, ac: dict[str, Any]) -> None:
        lat, lon = ac.get("lat"), ac.get("lon")
        if lat is None or lon is None:
            return
        now = time.time()
        pt = ac.get("position_time")
        # `is None`, not truthiness: a position_time of 0.0 is a real timestamp,
        # and every other staleness check in this file spells it this way.
        t = now if pt is None else pt
        prev = self.last_contact.get(heli_id)
        # A long gap since the last contact means a new flight: start a fresh trail.
        if prev is not None and (t - prev) > TRAIL_GAP_RESET_S:
            self.trails.pop(heli_id, None)
            self.trail_track.pop(heli_id, None)
            self._bump_epoch(heli_id)
        self.last_contact[heli_id] = t

        trail = self.trails.setdefault(heli_id, [])
        # A breadcrumb stamped in the future wedges a trail permanently, and does
        # it silently: every real point that follows is "older" than it, so
        # nothing is appended, and it sits above the 24h cutoff, so nothing ages
        # out either — leaving one stranded point that the client draws as a
        # straight line to the live marker. `normalize` clamps position_time to
        # our clock, so this is a backstop for a point already in the trail;
        # nothing legitimate is ever ahead of now.
        if trail and trail[-1][2] > now:
            stale = sum(1 for p in trail if p[2] > now)
            log.warning("Dropping %d future-stamped trail point(s) for %s", stale, heli_id)
            trail[:] = [p for p in trail if p[2] <= now]
            # The heading we were measuring turns against may have belonged to one of
            # the points just dropped. Forget it and let `_turned` fall back to the
            # trail's geometry until a new point re-establishes it.
            self.trail_track.pop(heli_id, None)
            # Points a client may already hold have just ceased to exist, and an
            # incremental sync can only add. Force it to re-fetch this trail.
            self._bump_epoch(heli_id)

        last = trail[-1] if trail else None
        if last is None:
            trail.append([lat, lon, t])
            self.trail_track[heli_id] = ac.get("track")
        else:
            # `dt >= TRAIL_MIN_INTERVAL_S` is also what rejects a point no newer than
            # the one already recorded: source handover can step a position slightly
            # backwards (see `_accepts`), and a trail must not double back.
            dt = t - last[2]
            moved = _distance_m(last[0], last[1], lat, lon)
            # Already a float or None: every path into `ingest` runs `normalize`.
            track = ac.get("track")
            # Spend points where the path bends, not where the clock ticks:
            #   * past TRAIL_TURN_DEG of turn, record now — this is the arc that a
            #     fixed cadence used to flatten into a corner;
            #   * otherwise a straight leg still gets a point every
            #     TRAIL_STRAIGHT_MOVE_M, which is roughly the old 10 s cadence;
            #   * and TRAIL_MAX_INTERVAL_S keeps a hover or a taxi progressing.
            # `moved > 0` drops a repeated identical position, which every rule below
            # would otherwise happily record once its own threshold came due.
            if dt >= TRAIL_MIN_INTERVAL_S and moved > 0:
                turned = self._turned(heli_id, trail, lat, lon, track)
                if (
                    (turned >= TRAIL_TURN_DEG and moved >= TRAIL_TURN_MOVE_M)
                    or moved >= TRAIL_STRAIGHT_MOVE_M
                    or dt >= TRAIL_MAX_INTERVAL_S
                ):
                    trail.append([lat, lon, t])
                    self.trail_track[heli_id] = track
        # Drop points older than 24h and cap the total length.
        cutoff = t - TRAIL_MAX_AGE_S
        while trail and trail[0][2] < cutoff:
            trail.pop(0)
        if len(trail) > TRAIL_MAX_POINTS:
            del trail[: len(trail) - TRAIL_MAX_POINTS]

    def prune_trails(self, now: float | None = None) -> None:
        """Clear the trail of any vehicle offline longer than the gap threshold.

        Runs every poll (even when the feed is down) so stale trails leave the
        map after 30 minutes without contact.
        """
        now = now if now is not None else time.time()
        for hid in list(self.trails):
            lc = self.last_contact.get(hid)
            if lc is None or (now - lc) > TRAIL_GAP_RESET_S:
                del self.trails[hid]
                self.trail_track.pop(hid, None)
                self._bump_epoch(hid)

    def trails_snapshot(self, cursors: dict[str, tuple[int, float]] | None = None) -> dict[str, Any]:
        """Breadcrumb points, sent incrementally against a client's cursors.

        This used to return every point of every trail, and the client refetched
        the lot every ten seconds. At the configured cap that is 271 KiB per
        aircraft — about 4 MiB per response for a full fleet, ~1.5 GiB/hour for a
        single open tab — and roughly 96 ms of ``json.dumps`` per request on the
        same event loop that is supposed to be polling the feeder once a second.
        Trails are append-only, so almost all of that was history the client
        already had.

        A cursor is ``id -> (epoch, newest point time)``, so each aircraft is
        tracked separately: one helicopter going quiet cannot pin a shared
        watermark and drag every other trail back to a full send. Points are
        returned as ``[lat, lon, t]`` — the timestamp travels now, because it is
        what lets the client append, dedupe and age out its own copy.

        A trail whose ``epoch`` has moved was discarded and restarted rather than
        extended, so it is sent whole and flagged in ``full``: an incremental
        reply can only add points, and the client's copy is of a finished flight.
        """
        cursors = cursors or {}
        out: dict[str, list[list[float]]] = {}
        full: list[str] = []
        for hid, pts in self.trails.items():
            if not pts:
                continue
            epoch = self.trail_epoch.get(hid, 0)
            cursor = cursors.get(hid)
            if cursor is None or cursor[0] != epoch:
                out[hid] = [[p[0], p[1], p[2]] for p in pts]
                full.append(hid)
                continue
            fresh = [[p[0], p[1], p[2]] for p in pts if p[2] > cursor[1]]
            if fresh:
                out[hid] = fresh
        return {
            "now": time.time(),
            # Authoritative list of aircraft that currently have a trail. An
            # incremental reply omits unchanged trails, so absence from `trails`
            # cannot mean "deleted" — this is what tells the client to drop one.
            "ids": [hid for hid, pts in self.trails.items() if pts],
            "epochs": {hid: self.trail_epoch.get(hid, 0) for hid, pts in self.trails.items() if pts},
            "trails": out,
            "full": full,
            "max_age": TRAIL_MAX_AGE_S,
            "max_points": TRAIL_MAX_POINTS,
        }

    def feed_status(self) -> dict[str, Any]:
        """What the feed is carrying versus what we recognize in it.

        The question this answers is the one the dashboard could not: when every
        card says "no signal", is the sky empty or is the roster wrong?

        ``uptime`` travels with it because the answer depends on it. A helicopter
        that is merely parked and one whose hex is a typo are indistinguishable
        until it flies, so "nothing has ever matched" is only evidence of a bad
        roster after long enough that a match would be expected — and
        ``roster_suspect`` is that judgement, made once, here, rather than
        re-derived by every consumer.
        """
        uptime = time.time() - self.started_at
        return {
            "feed_aircraft": self.feed_aircraft_count,
            "feed_matched": self.feed_matched_count,
            "matched_total": self.matched_total,
            "last_match_time": self.last_match_time,
            "never_matched": [h.id for h in self.helis if h.id not in self.matched_ever],
            "uptime": uptime,
            "roster_suspect": bool(
                self.helis
                and self.matched_total == 0
                and self.feed_aircraft_count > 0
                and uptime > ROSTER_SUSPECT_AFTER_S
            ),
        }


async def _poll_feeder(client: httpx.AsyncClient, state: FeederState, cfg: Settings = settings) -> None:
    resp = await client.get(cfg.feeder_url, auth=cfg.feeder_auth or httpx.USE_CLIENT_DEFAULT)
    resp.raise_for_status()
    data = resp.json()
    feed_now = _num(data.get("now")) or time.time()
    state.feeder_now = feed_now
    raw = data.get("aircraft") or []
    # `tracked_raw` first. aircraft.json is everything the receiver can hear —
    # hundreds of aircraft — and normalizing all of them to find sixteen
    # helicopters is, as that method's own docstring says, most of the work done
    # for nothing. The fallback and stream paths already pre-filtered; this one
    # was the outlier.
    mine = [ac for ac in raw if state.tracked_raw(ac)]
    state.feed_aircraft_count = len(raw)
    state.feed_matched_count = len(mine)
    state.ingest([normalize(ac, source=LOCAL_SOURCE, feed_now=feed_now) for ac in mine])


# Stand-in for the feeder URL in anything a browser can read.
FEEDER_PLACEHOLDER = "<feeder>"


def _client_safe_error(exc: Exception, cfg: Settings = settings) -> str:
    """An error string fit to hand to a browser.

    httpx writes the full request URL into its exception messages, e.g. ``Client
    error '401 Unauthorized' for url 'https://host/path?token=abc'``, and that
    string is published unauthenticated by /api/aircraft and /api/health on a
    server that binds 0.0.0.0 by default.

    The whole URL goes, host included — not just the query string. The point of
    the message here is *what* went wrong, which survives redaction intact; the
    host is exactly the internal-topology detail that should not travel to an
    unauthenticated caller, and an operator who needs it has the log, where the
    full exception is written unredacted.

    Only the first line is kept, because httpx appends a documentation link that
    is noise in a dashboard footer.
    """
    detail = str(exc).split("\n", 1)[0]
    if cfg.feeder_url:
        detail = detail.replace(cfg.feeder_url, FEEDER_PLACEHOLDER)
        # Fall back to the host alone: some exceptions carry a normalized URL
        # rather than the configured string, so an exact match is not enough.
        host = urlsplit(cfg.feeder_url).hostname
        if host:
            detail = detail.replace(host, FEEDER_PLACEHOLDER)
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _missing_hexes(state: FeederState, now: float | None = None) -> list[str]:
    """Hexes of tracked helis with no fresh position — the gap a fallback fills."""
    now = now if now is not None else time.time()
    missing = []
    for heli in state.helis:
        if not heli.hex:
            continue
        ac = state.aircraft.get(heli.id)
        pt = ac.get("position_time") if ac else None
        if pt is None or (now - pt) > STALE_AFTER_S:
            missing.append(heli.hex)
    return missing


async def _poll_fallback(
    client: httpx.AsyncClient, state: FeederState, providers: list[FallbackProvider]
) -> None:
    """Offer each polled fallback a turn, in order, for whatever is still missing.

    "Still missing" already accounts for the ADSBiq stream, which will have filled
    in anything inside its zone a fraction of a second ago — so in practice these
    providers only get asked about aircraft beyond the zone radius. Each is
    isolated: one network being down or rate-limited must not cost us the next
    one's coverage, and neither can touch the local feed's status.
    """
    now = time.time()
    missing = _missing_hexes(state, now)
    for provider in providers:
        if not missing:
            return
        if not provider.due(now):
            continue
        try:
            batch = await provider.fetch(client, missing)
        except Exception as exc:
            log.warning("Fallback %s failed: %s", provider.name, exc)
            continue
        feed_now = batch.now or time.time()
        entries = [
            normalize(ac, source=provider.name, feed_now=feed_now)
            for ac in batch.aircraft
            if state.tracked_raw(ac)
        ]
        state.ingest(entries)
        missing = _missing_hexes(state, now)


async def stream_fallback(state: FeederState, stream: AdsbIqZoneStream) -> None:
    """Feed the ADSBiq zone stream into the state for the life of the process.

    Runs beside the poll loop rather than inside it: a socket that pushes once a
    second has nothing to gain from being asked, and a reconnect must not stall
    the local feeder's own polling.
    """

    def handle(records: list[dict[str, Any]], feed_now: float) -> None:
        entries = [normalize(ac, source=stream.name, feed_now=feed_now) for ac in records]
        state.ingest(entries)

    log.info("ADSBiq zone stream: 250nm around %.4f, %.4f", stream.lat, stream.lon)
    await stream.run(state.tracked_raw, handle)


async def poll_loop(state: FeederState, cfg: Settings = settings) -> None:
    """Run forever: poll the feeder (and fallbacks) every POLL_INTERVAL seconds."""
    timeout = httpx.Timeout(FEEDER_READ_TIMEOUT_S, connect=FEEDER_CONNECT_TIMEOUT_S)
    providers = build_providers(cfg) if cfg.fallback_enabled else []
    slow_warned = False
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        log.info(
            "Polling %s every %.1fs for %d helis",
            cfg.feeder_url_safe, cfg.poll_interval, len(state.helis),
        )
        if providers:
            log.info(
                "Fallbacks: %s",
                ", ".join(f"{p.name} (every {p.min_interval:.0f}s)" for p in providers),
            )
        while True:
            started = time.time()
            # The receiver's turn and the fallbacks' are separate, because an
            # aggregator's job is to cover what the receiver cannot reach — and
            # that includes the case where it cannot reach anything at all.
            # Sharing one try meant an unreachable feeder skipped the fallbacks
            # entirely, taking every out-of-zone helicopter off the map with it.
            try:
                await _poll_feeder(client, state, cfg)
                state.last_poll_ok = True
                state.last_error = None
            except Exception as exc:
                state.last_poll_ok = False
                # Two different messages on purpose. The log gets the full
                # exception, URL and all, because that is what makes a feeder
                # problem diagnosable. `last_error` reaches the browser through
                # /api/aircraft, so it gets the redacted form — httpx spells the
                # whole request URL into its messages, and this server binds
                # 0.0.0.0 by default.
                log.warning("Feeder poll failed: %s: %s", type(exc).__name__, exc)
                state.last_error = _client_safe_error(exc, cfg)
            if providers:
                try:
                    await _poll_fallback(client, state, providers)
                except Exception as exc:
                    # Per-provider failures are already handled inside; this only
                    # catches the bookkeeping around them.
                    log.warning("Fallback poll failed: %s: %s", type(exc).__name__, exc)
            state.last_poll_time = time.time()
            state.prune_trails()

            elapsed = time.time() - started
            state.last_poll_duration = elapsed
            # A cycle that overruns POLL_INTERVAL means the configured interval is
            # a fiction: the loop is already running flat out at whatever the
            # feeder's round-trip happens to be, and the sleep below is zero. Worth
            # saying once, because the symptom otherwise is just "positions look
            # older than POLL_INTERVAL suggests" with nothing pointing at why.
            if elapsed > cfg.poll_interval and not slow_warned:
                slow_warned = True
                log.warning(
                    "A poll cycle took %.1fs but POLL_INTERVAL is %.1fs — the feeder's "
                    "round-trip is the real interval. Raise POLL_INTERVAL to about %.0fs "
                    "to stop polling flat out.",
                    elapsed, cfg.poll_interval, max(1.0, elapsed * 1.5),
                )
            await asyncio.sleep(max(0.0, cfg.poll_interval - elapsed))
