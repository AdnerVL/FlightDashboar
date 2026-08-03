"""Fallback aircraft sources for helicopters the local receiver cannot hear.

The receiver only sees what its antenna reaches. Aircraft outside that cone come
from a network instead, in two different shapes:

* **ADSBiq zone stream** — a WebSocket held open for the life of the process,
  pushing every aircraft within 250 nm of the station once a second.
* **Polled providers** (airplanes.live) — asked, on a turn from the feeder loop,
  only about aircraft that have no fresh position from anything above them.

Neither can overwrite a live local position; :class:`FeederState` decides that,
not this module. What lives here is how to talk to each network and how often it
permits being talked to.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable, NamedTuple
from urllib.parse import urlencode

import httpx
import websockets

from .config import Settings, canonical_fallbacks, settings

log = logging.getLogger("fallback")

# Both networks serve the adsb.lol v2 shape: {"now": ..., "ac": [ ... ]}.
_AIRCRAFT_KEY = "ac"


class Batch(NamedTuple):
    """One provider response: raw feed entries and the feed's own clock."""

    aircraft: list[dict[str, Any]]
    now: float | None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# Epoch seconds are ~1.8e9 and epoch milliseconds ~1.8e12. Nothing between them
# is a plausible seconds value — 1e11 seconds is the year 5138 — so magnitude is
# a safe way to tell the two apart.
_MS_CLOCK_THRESHOLD = 1e11


def _feed_clock(value: Any) -> float | None:
    """A feed's ``now`` as epoch **seconds**, whatever unit it arrived in.

    airplanes.live reports ``now`` in milliseconds; the ADSBiq zone stream and
    readsb's own aircraft.json report seconds. Nothing in the payload announces
    which, so the unit is inferred from magnitude — and it has to be inferred
    somewhere, because ``position_time`` is computed off this clock. A
    millisecond value read as seconds puts the fix tens of thousands of years in
    the future, where it never ages: the aircraft reads permanently "live", no
    fallback is ever asked for it again, and a single such point wedges the
    breadcrumb trail for good (see ``FeederState._record_trail``).
    """
    now = _as_float(value)
    if now is None:
        return None
    return now / 1000.0 if abs(now) > _MS_CLOCK_THRESHOLD else now


def _batch(data: Any) -> Batch:
    if not isinstance(data, dict):
        return Batch([], None)
    entries = data.get(_AIRCRAFT_KEY)
    return Batch(entries if isinstance(entries, list) else [], _feed_clock(data.get("now")))


def _retry_after(resp: httpx.Response) -> float | None:
    """Seconds to wait per a 429's Retry-After header, when it gives one."""
    return _as_float(resp.headers.get("retry-after"))


# --- Polled providers ---------------------------------------------------------


class FallbackProvider:
    """A rate-limited aircraft source, asked for a specific set of hexes.

    Subclasses implement :meth:`fetch`. The clock is enforced here rather than in
    the poll loop so that a provider's limit travels with the provider — getting
    it wrong means a 429 and no data at all, not merely a wasted request.
    """

    name = "fallback"

    def __init__(self, *, min_interval: float = 1.0, timeout: float = 15.0) -> None:
        self.min_interval = max(0.0, min_interval)
        self.timeout = timeout
        self._next_allowed = 0.0

    def due(self, now: float) -> bool:
        return now >= self._next_allowed

    def defer(self, seconds: float, *, now: float) -> None:
        """Refuse turns for the next ``seconds``. Never brings a wait forward."""
        self._next_allowed = max(self._next_allowed, now + max(0.0, seconds))

    async def fetch(self, client: httpx.AsyncClient, missing: list[str]) -> Batch:
        """Ask this network about ``missing``. Rate limiting is handled by _get."""
        raise NotImplementedError

    async def _get(self, client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        """GET with the provider's timeout, honoring a 429's Retry-After.

        The request counts against the limit whether or not it succeeded, so the
        clock advances before the response is even inspected — a provider that
        errors every time still gets asked only as often as it permits.

        Deliberately takes no ``now``: deferral is measured from real time, not from
        whenever the poll cycle started. A request may itself take most of the
        interval (this provider's timeout is 15 s against a 10 s limit), and dating
        the next slot from before it means the interval quietly shrinks by however
        long the last request took — which is exactly when a provider is slow
        because it is already unhappy with us.
        """
        self.defer(self.min_interval, now=time.time())
        resp = await client.get(url, timeout=self.timeout, **kwargs)
        if resp.status_code == 429:
            wait = _retry_after(resp) or self.min_interval * 2
            self.defer(wait, now=time.time())
            log.warning("%s rate-limited us; backing off %.0fs", self.name, wait)
        resp.raise_for_status()
        return resp


# Hexes per airplanes.live request. Its hex endpoint takes a comma-separated
# list, but the list rides in the URL *path*, so an unbounded fleet eventually
# builds a URL the server rejects — and that failure is all-or-nothing: one
# over-long request means zero fallback coverage rather than partial. Batching
# keeps each URL short and makes the failure per-batch instead.
_AIRPLANES_LIVE_BATCH = 30


class AirplanesLive(FallbackProvider):
    """airplanes.live — asked in batches for whatever is still missing.

    This is the only source that can reach aircraft outside the ADSBiq zone
    radius, which is what it is really here for.

    Sustained once-a-second polling gets a 429 with a ~10 s ``Retry-After``, and
    buys nothing: aircraft this provider is asked about are the ones no faster
    source can see at all.
    """

    name = "airplanes.live"

    def __init__(self, base_url: str, *, min_interval: float = 10.0, batch_size: int = _AIRPLANES_LIVE_BATCH) -> None:
        super().__init__(min_interval=min_interval, timeout=15.0)
        self.base_url = base_url.rstrip("/")
        self.batch_size = max(1, batch_size)

    async def fetch(self, client: httpx.AsyncClient, missing: list[str]) -> Batch:
        aircraft: list[dict[str, Any]] = []
        clock: float | None = None
        batches = [missing[i : i + self.batch_size] for i in range(0, len(missing), self.batch_size)]
        for i, batch in enumerate(batches):
            try:
                resp = await self._get(client, f"{self.base_url}/{','.join(batch)}")
            except Exception as exc:
                # One rejected batch must not discard the ones that answered.
                log.warning("%s batch %d/%d failed: %s", self.name, i + 1, len(batches), exc)
                continue
            part = _batch(resp.json())
            aircraft.extend(part.aircraft)
            clock = part.now if clock is None else clock
        return Batch(aircraft, clock)


# --- ADSBiq zone stream ------------------------------------------------------

# Reconnect delay after a dropped socket, doubling up to this ceiling.
_BACKOFF_START_S = 1.0
_BACKOFF_MAX_S = 30.0
# A zone seed frame is ~270 KB; the cap only exists to bound a malformed one.
_MAX_FRAME_BYTES = 16 * 1024 * 1024


class AdsbIqZoneStream:
    """ADSBiq's zone WebSocket channel — 1 s updates within 250 nm of the station.

    The zone channel rather than the global one, and a socket rather than REST,
    because this is the path that fills in a helicopter the receiver just lost:
    global pushes every 10 s and the contributor REST tier allows one request per
    20 s, either of which would show a moving aircraft in the wrong place.

    **Deltas are patches, not aircraft.** After the opening ``full`` frame the
    server sends only changed fields — a frame may carry ``gs`` and ``track`` for
    an aircraft and no position at all, and never repeats its registration or
    type. So a merged record per hex is kept here and the merged record is what
    gets handed on; normalizing raw patches would publish a helicopter with its
    identity and position blanked out every other second. ``seen_pos`` travels in
    the patches, so a position that stops being re-sent correctly ages out
    instead of looking permanently fresh.

    Only tracked aircraft are merged, which keeps this to a handful of records out
    of the ~400 the zone carries.
    """

    name = "adsbiq"

    def __init__(self, ws_url: str, lat: float, lon: float, *, token: str = "") -> None:
        self.ws_url = ws_url
        self.lat = lat
        self.lon = lon
        self.token = token
        self._merged: dict[str, dict[str, Any]] = {}
        self._last_seq: int | None = None
        self.connected = False
        self.frames = 0
        self.last_frame_time: float | None = None
        self.last_error: str | None = None

    def _url(self, *, redacted: bool = False) -> str:
        params = {"lat": f"{self.lat:g}", "lon": f"{self.lon:g}"}
        if self.token:
            # Outside the feeder's home IP the token is what authenticates us; it
            # has to ride in the query string, so keep it out of the logs.
            params["token"] = "<token>" if redacted else self.token
        return f"{self.ws_url.rstrip('/')}/?{urlencode(params, safe='<>')}"

    @property
    def public_url(self) -> str:
        return self._url(redacted=True)

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "zone": {"lat": self.lat, "lon": self.lon, "radius_nm": 250},
            "frames": self.frames,
            "last_frame_time": self.last_frame_time,
            "tracked_in_zone": len(self._merged),
            "last_error": self.last_error,
        }

    def _note_seq(self, msg: dict[str, Any]) -> None:
        """Log a gap in the sequence, which means we missed a frame's changes.

        Not fatal — later patches keep the merged records moving and unrefreshed
        positions age out on their own — but it is the first thing to look at if
        a trail develops a hole.
        """
        seq = msg.get("seq")
        if not isinstance(seq, int):
            return
        if self._last_seq is not None and seq > self._last_seq + 1:
            log.warning("ADSBiq zone stream skipped seq %d-%d", self._last_seq + 1, seq - 1)
        self._last_seq = seq

    def _apply(self, msg: dict[str, Any], is_tracked: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
        """Fold one frame into the merged records; return the ones it touched."""
        if msg.get("type") == "full":
            # A seed frame is the whole zone, so anything held from before it is
            # unreferenced — and after a reconnect it is also possibly wrong.
            self._merged.clear()
        for hexid in msg.get("remove") or []:
            self._merged.pop(str(hexid).lower(), None)

        touched: list[dict[str, Any]] = []
        for key in (_AIRCRAFT_KEY, "new", "update"):
            for patch in msg.get(key) or []:
                if not isinstance(patch, dict):
                    continue
                hexid = str(patch.get("hex", "")).lower()
                if not hexid:
                    continue
                record = self._merged.get(hexid)
                if record is None:
                    if not is_tracked(patch):
                        continue
                    record = self._merged[hexid] = {}
                record.update(patch)
                touched.append(record)
        return touched

    def _handle(
        self,
        raw: str | bytes,
        is_tracked: Callable[[dict[str, Any]], bool],
        on_aircraft: Callable[[list[dict[str, Any]], float], None],
    ) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            log.warning("ADSBiq zone stream sent a frame that is not JSON (%d bytes)", len(raw))
            return
        if not isinstance(msg, dict):
            return
        self.frames += 1
        self.last_frame_time = time.time()
        self._note_seq(msg)
        records = self._apply(msg, is_tracked)
        if records:
            on_aircraft(records, _feed_clock(msg.get("now")) or time.time())

    async def run(
        self,
        is_tracked: Callable[[dict[str, Any]], bool],
        on_aircraft: Callable[[list[dict[str, Any]], float], None],
    ) -> None:
        """Hold the socket open for the life of the process, reconnecting forever.

        A dropped stream is a normal event, not an error worth surfacing on the
        dashboard: the local feeder is unaffected, and positions already held go
        stale on their own timer while we reconnect.
        """
        backoff = _BACKOFF_START_S
        while True:
            try:
                async with websockets.connect(
                    self._url(),
                    max_size=_MAX_FRAME_BYTES,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self.connected = True
                    self.last_error = None
                    backoff = _BACKOFF_START_S
                    log.info("ADSBiq zone stream connected: %s", self.public_url)
                    async for raw in ws:
                        self._handle(raw, is_tracked, on_aircraft)
                log.info("ADSBiq zone stream closed by the server")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("ADSBiq zone stream dropped: %s", self.last_error)
            finally:
                self.connected = False
                # The seed frame after reconnecting is authoritative; carrying
                # merged records across a gap would keep publishing whatever the
                # aircraft was doing before the socket died.
                self._merged.clear()
                self._last_seq = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX_S)


# --- Wiring ------------------------------------------------------------------
#
# Every builder takes its ``cfg`` rather than reaching for the module-level
# ``settings``, which is only the default. Nothing here reads global state, so a
# test can hand in a Settings built for the case it cares about instead of having
# to set environment variables before the first import.


def canonical_providers(cfg: Settings = settings) -> list[str]:
    """Configured fallback names, deduped, in configured order.

    Also the precedence order the state applies when two fallbacks describe the
    same helicopter, which is why it is spelled once and shared.
    """
    return canonical_fallbacks(cfg.fallback_providers)


def build_providers(cfg: Settings = settings) -> list[FallbackProvider]:
    """The polled fallbacks, in the order FALLBACK_PROVIDERS lists them.

    ADSBiq is absent by design: it streams (see :func:`build_stream`) instead of
    waiting for a turn.
    """
    providers: list[FallbackProvider] = []
    for name in canonical_providers(cfg):
        if name == "airplanes.live":
            providers.append(
                AirplanesLive(cfg.fallback_url, min_interval=cfg.fallback_min_interval)
            )
    return providers


def build_stream(cfg: Settings = settings) -> AdsbIqZoneStream | None:
    """The ADSBiq zone stream, when it is configured and switched on."""
    if not cfg.fallback_enabled or "adsbiq" not in canonical_providers(cfg):
        return None
    return AdsbIqZoneStream(
        cfg.adsbiq_ws_url,
        cfg.station_lat,
        cfg.station_lon,
        token=cfg.adsbiq_token,
    )
