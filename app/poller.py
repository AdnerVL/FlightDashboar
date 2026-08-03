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
import time
from typing import Any

import httpx

from .config import TrackedHeli, settings
from .fallback import AdsbIqZoneStream, FallbackProvider, build_providers, canonical_providers

log = logging.getLogger("poller")

# Consider a position "stale" once it is older than this many seconds.
STALE_AFTER_S = 30.0
# Source label for the local receiver, which outranks every fallback.
LOCAL_SOURCE = "local"
# Drop a cached helicopter entirely if we have not seen a position in this long.
FORGET_AFTER_S = 900.0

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
# Minimum spacing between recorded breadcrumbs (keeps 24h of trail bounded).
TRAIL_MIN_INTERVAL_S = 10.0
# Hard cap on points per trail (~24h at the min interval), protects the browser.
TRAIL_MAX_POINTS = 9000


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

    def __init__(self, helis: list[TrackedHeli]) -> None:
        self.helis = helis
        # Lookups from feed identifiers back to a tracked heli id.
        self._by_hex = {h.hex: h.id for h in helis if h.hex}
        self._by_callsign = {cs: h.id for h in helis for cs in h.callsigns}
        # Source precedence: the receiver, then the fallbacks as configured.
        self._source_rank = {
            name: i for i, name in enumerate([LOCAL_SOURCE, *canonical_providers()])
        }
        self.aircraft: dict[str, dict[str, Any]] = {}  # heli id -> latest normalized entry
        self.trails: dict[str, list[list[float]]] = {}  # heli id -> [[lat, lon, t], ...]
        self.last_contact: dict[str, float] = {}        # heli id -> time of last fresh position
        self.last_poll_ok: bool = False
        self.last_poll_time: float | None = None
        self.last_error: str | None = None
        self.feeder_now: float | None = None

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
            "last_error": self.last_error,
            "feeder_now": self.feeder_now,
            "tracked_count": len(self.helis),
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
            if heli_id and ac.get("lat") is not None and self._accepts(heli_id, ac):
                self.aircraft[heli_id] = ac
                self._record_trail(heli_id, ac)
        # Forget positions we have not refreshed in a long time.
        now = time.time()
        for hid in list(self.aircraft):
            pt = self.aircraft[hid].get("position_time")
            if pt is not None and (now - pt) > FORGET_AFTER_S:
                del self.aircraft[hid]

    def _record_trail(self, heli_id: str, ac: dict[str, Any]) -> None:
        lat, lon = ac.get("lat"), ac.get("lon")
        if lat is None or lon is None:
            return
        now = time.time()
        t = ac.get("position_time") or now
        prev = self.last_contact.get(heli_id)
        # A long gap since the last contact means a new flight: start a fresh trail.
        if prev is not None and (t - prev) > TRAIL_GAP_RESET_S:
            self.trails.pop(heli_id, None)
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

        last = trail[-1] if trail else None
        # Sample at most every TRAIL_MIN_INTERVAL_S, and skip unchanged positions.
        if last is None or (t - last[2] >= TRAIL_MIN_INTERVAL_S and (lat != last[0] or lon != last[1])):
            trail.append([lat, lon, t])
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

    def trails_snapshot(self) -> dict[str, list[list[float]]]:
        """Per-heli breadcrumb points as [lat, lon] pairs, for the map."""
        return {hid: [[p[0], p[1]] for p in pts] for hid, pts in self.trails.items() if pts}


async def _poll_feeder(client: httpx.AsyncClient, state: FeederState) -> None:
    resp = await client.get(settings.feeder_url, auth=settings.feeder_auth or httpx.USE_CLIENT_DEFAULT)
    resp.raise_for_status()
    data = resp.json()
    feed_now = _num(data.get("now")) or time.time()
    state.feeder_now = feed_now
    # Normalize everything, then let ingest() match on hex or callsign.
    entries = [normalize(ac, source=LOCAL_SOURCE, feed_now=feed_now) for ac in data.get("aircraft", [])]
    state.ingest(entries)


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
            batch = await provider.fetch(client, missing, now=now)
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
        missing = _missing_hexes(state)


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


async def poll_loop(state: FeederState) -> None:
    """Run forever: poll the feeder (and fallbacks) every POLL_INTERVAL seconds."""
    timeout = httpx.Timeout(FEEDER_READ_TIMEOUT_S, connect=FEEDER_CONNECT_TIMEOUT_S)
    providers = build_providers() if settings.fallback_enabled else []
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        log.info("Polling %s every %.1fs for %d helis", settings.feeder_url, settings.poll_interval, len(state.helis))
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
                await _poll_feeder(client, state)
                state.last_poll_ok = True
                state.last_error = None
            except Exception as exc:
                state.last_poll_ok = False
                state.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("Feeder poll failed: %s", state.last_error)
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
            await asyncio.sleep(max(0.0, settings.poll_interval - elapsed))
