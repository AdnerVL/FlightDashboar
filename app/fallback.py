"""Aggregator fallbacks, tried in order when the local feeder is blind.

The receiver only sees what its antenna reaches. A helicopter working the far
side of the state — or the Indiana fleet, which it will never hear — has to come
from a network instead. Each provider here knows two things the poll loop does
not: how to ask its network for aircraft, and how often it is allowed to ask.

Providers are offered a turn from the same one-second loop that polls the
feeder, so each holds its own earliest-next-request clock and declines a turn
until it is due. They speak HTTP only: raw feed entries come back and the poller
normalizes them, which is what keeps this module free of state bookkeeping.
"""
from __future__ import annotations

import logging
from typing import Any, NamedTuple

import httpx

from .config import settings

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


def _batch(data: Any) -> Batch:
    if not isinstance(data, dict):
        return Batch([], None)
    entries = data.get(_AIRCRAFT_KEY)
    return Batch(entries if isinstance(entries, list) else [], _as_float(data.get("now")))


def _retry_after(resp: httpx.Response) -> float | None:
    """Seconds to wait per a 429's Retry-After header, when it gives one."""
    return _as_float(resp.headers.get("retry-after"))


class FallbackProvider:
    """A rate-limited aircraft source.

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

    async def fetch(self, client: httpx.AsyncClient, missing: list[str], *, now: float) -> Batch:
        raise NotImplementedError

    async def _get(self, client: httpx.AsyncClient, url: str, *, now: float, **kwargs: Any) -> httpx.Response:
        """GET with the provider's timeout, honoring a 429's Retry-After.

        The request counts against the limit whether or not it succeeded, so the
        clock advances before the response is even inspected — a provider that
        errors every time still gets asked only as often as it permits.
        """
        self.defer(self.min_interval, now=now)
        resp = await client.get(url, timeout=self.timeout, **kwargs)
        if resp.status_code == 429:
            wait = _retry_after(resp) or self.min_interval * 2
            self.defer(wait, now=now)
            log.warning("%s rate-limited us; backing off %.0fs", self.name, wait)
        resp.raise_for_status()
        return resp


class AdsbIq(FallbackProvider):
    """ADSBiq (https://adsbiq.com), the open network's contributor API.

    Takes the whole-network ``/all`` snapshot rather than a ``/hex`` lookup per
    aircraft. The contributor tier allows one request per 20 seconds and ``/hex``
    accepts exactly one hex, so per-aircraft polling would come back around to a
    given helicopter about once every eight minutes on a roster this size. One
    snapshot costs more bytes and covers every tracked aircraft on every turn.

    Filtering the snapshot down to the fleet is the poller's job.
    """

    name = "adsbiq"

    def __init__(self, base_url: str, *, token: str = "", min_interval: float = 20.0) -> None:
        # A snapshot of a whole network is a bigger download than the feeder's
        # aircraft.json, and the loop's 5s timeout would cut it off mid-body.
        super().__init__(min_interval=min_interval, timeout=max(15.0, min_interval))
        self.base_url = base_url.rstrip("/")
        self.token = token

    @property
    def _headers(self) -> dict[str, str]:
        # Feeders are authenticated by source IP as well; the token is what lets
        # the dashboard run somewhere other than the receiver.
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def fetch(self, client: httpx.AsyncClient, missing: list[str], *, now: float) -> Batch:
        resp = await self._get(client, f"{self.base_url}/all", now=now, headers=self._headers)
        return _batch(resp.json())


class AirplanesLive(FallbackProvider):
    """airplanes.live — one request for every missing hex at once.

    Unmetered enough to ask on a one-second cadence, and its hex endpoint takes a
    comma-separated list, so the whole gap closes in a single call.
    """

    name = "airplanes.live"

    def __init__(self, base_url: str, *, min_interval: float = 1.0) -> None:
        super().__init__(min_interval=min_interval, timeout=15.0)
        self.base_url = base_url.rstrip("/")

    async def fetch(self, client: httpx.AsyncClient, missing: list[str], *, now: float) -> Batch:
        resp = await self._get(client, f"{self.base_url}/{','.join(missing)}", now=now)
        return _batch(resp.json())


# Config tokens accepted for each provider. Spelling matters less than the
# order they are listed in, which is the order they get asked in.
_ALIASES = {
    "adsbiq": "adsbiq",
    "adsb_iq": "adsbiq",
    "airplanes.live": "airplanes.live",
    "airplanes_live": "airplanes.live",
    "airplaneslive": "airplanes.live",
}


def _build(canonical: str) -> FallbackProvider | None:
    if canonical == "adsbiq":
        return AdsbIq(
            settings.adsbiq_url,
            token=settings.adsbiq_token,
            min_interval=settings.adsbiq_min_interval,
        )
    if canonical == "airplanes.live":
        return AirplanesLive(settings.fallback_url)
    return None


def build_providers() -> list[FallbackProvider]:
    """The configured fallbacks, in the order FALLBACK_PROVIDERS lists them.

    An unrecognized name is dropped with a warning rather than failing startup:
    a typo in the provider list must not ground a dashboard whose local feeder
    is working perfectly well.
    """
    providers: list[FallbackProvider] = []
    seen: set[str] = set()
    for token in settings.fallback_providers:
        canonical = _ALIASES.get(token)
        if canonical is None:
            log.warning("Ignoring unknown fallback provider %r", token)
            continue
        if canonical in seen:
            continue
        provider = _build(canonical)
        if provider is None:  # pragma: no cover - _ALIASES and _build agree
            continue
        seen.add(canonical)
        providers.append(provider)
    return providers
