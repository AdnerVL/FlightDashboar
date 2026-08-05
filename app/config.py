"""Configuration loaded from the .env file.

All operational settings live in .env (see .env.example). This module reads them
once at import time and exposes a single ``settings`` object.

The tracked fleet comes from one of two places: ``fleet.json`` when it exists
(aircraft bucketed into named groups — agencies, counties), or the flat
``HELI_HEXES`` list in .env otherwise.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from .nnumber import n_to_icao

log = logging.getLogger("config")

# Load .env from the project root (one level up from this file's package).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

FLEET_FILE = PROJECT_ROOT / "fleet.json"
# Group shown for aircraft that came from the flat HELI_HEXES list, so the UI
# always has exactly one grouping model to render.
DEFAULT_GROUP = "Fleet"

# --- Map tiles ---------------------------------------------------------------
# Tiles are fetched by each visitor's *browser*, straight from this URL — they
# never pass through this server. That is the right shape, but it is not a way
# around a tile host's usage limits: those are enforced on the Referer and origin
# of the requests rather than on which IP each one came from, so spreading the
# load across a thousand visitors is the pattern a usage policy names, not a way
# around one. A busy dashboard needs a provider that sells this traffic, or its
# own tile server.
#
# No `{s}` subdomain placeholder. Tile hosts serve over HTTP/2 from a single name
# now, where rotating across a./b./c. only fragments the browser's connection
# reuse and costs a handshake per subdomain.
DEFAULT_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
DEFAULT_TILE_ATTRIBUTION = (
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
)

# --- Staleness and retention policy (overridable via .env) -------------------
# These feed both the Settings object (so operators can tune) and are re-exported
# from poller for tests/docs that import the names directly.
STALE_AFTER_S = 30.0
FORGET_AFTER_S = 900.0
ROSTER_SUSPECT_AFTER_S = 30 * 60

# Breadcrumb trail retention and adaptive sampling.
# See poller.py for the rationale (shape-driven sampling to avoid square corners).
TRAIL_MAX_AGE_S = 24 * 3600
TRAIL_GAP_RESET_S = 30 * 60
TRAIL_MIN_INTERVAL_S = 2.0
TRAIL_MAX_INTERVAL_S = 30.0
TRAIL_STRAIGHT_MOVE_M = 500.0
TRAIL_TURN_DEG = 5.0
TRAIL_TURN_MOVE_M = 20.0
TRAIL_MAX_POINTS = 9000
# Hosts whose tiles are donated rather than sold. Warned about at startup, since
# the dashboard works perfectly well against them right up to the point where the
# traffic stops being a handful of operators.
#
# Matched on the domain and any subdomain of it, not on an exact string: the
# a./b./c. names still resolve, so an exact-match list would say nothing about a
# TILE_URL that had simply kept one of them.
UNMETERED_TILE_DOMAINS = ("tile.openstreetmap.org", "tile.osm.org", "tile.opentopomap.org")


def is_unmetered_tile_host(host: str) -> bool:
    """Whether ``host`` belongs to a project that donates its tiles."""
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith(f".{d}") for d in UNMETERED_TILE_DOMAINS)


def _clean(value: str | None) -> str:
    """Strip surrounding whitespace and any trailing inline '# comment'."""
    if value is None:
        return ""
    # dotenv already strips inline comments preceded by whitespace, but be defensive.
    return value.strip()


def _as_float(name: str, default: float) -> float:
    try:
        return float(_clean(os.getenv(name)) or default)
    except (TypeError, ValueError):
        return default


def _as_int(name: str, default: int) -> int:
    try:
        return int(float(_clean(os.getenv(name)) or default))
    except (TypeError, ValueError):
        return default


def _as_bool(name: str, default: bool = False) -> bool:
    raw = _clean(os.getenv(name)).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


_HEX_RE = re.compile(r"^[0-9a-f]{6}$")


def redact_url(url: str) -> str:
    """``url`` with userinfo and query string removed, safe to show anyone.

    Keeps scheme, host and path, because those are what make an error
    actionable — "which feeder failed" — and drops the parts that carry
    credentials. Anything unparseable degrades to the scheme only rather than
    risking passing the original through.
    """
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable url>"
    if not parts.hostname:
        return "<no host>"
    host = parts.hostname
    if parts.port:
        host = f"{host}:{parts.port}"
    # ASCII only: this string reaches the logging module, and on Windows a
    # cp1252 console raises UnicodeEncodeError on a '…' rather than printing it.
    trailer = "?<redacted>" if parts.query else ""
    return f"{parts.scheme}://{host}{parts.path}{trailer}"


# Config tokens accepted for each fallback source. Spelling matters less than the
# order, which is the order the polled providers get asked in — and also the
# precedence FeederState applies when two of them describe the same helicopter.
FALLBACK_ALIASES = {
    "adsbiq": "adsbiq",
    "adsb_iq": "adsbiq",
    "airplanes.live": "airplanes.live",
    "airplanes_live": "airplanes.live",
    "airplaneslive": "airplanes.live",
}


def canonical_fallbacks(tokens: list[str]) -> list[str]:
    """Canonical fallback names, deduped, in configured order.

    An unrecognized name is dropped with a warning rather than failing startup: a
    typo in the provider list must not ground a dashboard whose local feeder is
    working perfectly well.
    """
    names: list[str] = []
    for token in tokens:
        canonical = FALLBACK_ALIASES.get(token)
        if canonical is None:
            log.warning("Ignoring unknown fallback provider %r", token)
            continue
        if canonical not in names:
            names.append(canonical)
    return names


@dataclass(frozen=True)
class TrackedHeli:
    """One helicopter to track, resolved from a config token.

    A token may be a raw 6-char ICAO hex, or a US tail number (e.g. 'N12345').
    Tail numbers are converted to their ICAO hex and also matched on callsign.
    """

    id: str            # display identity (hex uppercased, or the tail number)
    hex: str | None    # ICAO hex to match on, lowercase (None if unknown)
    callsigns: frozenset[str]  # normalized callsign/registration strings to match
    group: str = DEFAULT_GROUP  # display bucket (agency / county), config order


def _make_heli(token: str, group: str) -> TrackedHeli:
    low = token.lower()
    if _HEX_RE.match(low):
        return TrackedHeli(id=low.upper(), hex=low, callsigns=frozenset(), group=group)
    # Treat as a tail number / callsign.
    return TrackedHeli(
        id=token.upper(),
        hex=n_to_icao(token),
        callsigns=frozenset({token.upper()}),
        group=group,
    )


def _heli_from_entry(entry: object, group: str) -> TrackedHeli | None:
    """One fleet.json aircraft entry.

    Either a bare token (tail number or hex, as HELI_HEXES takes), or an object
    carrying ``tail``, ``hex``, or both. Spelling out both is worth it: the hex
    is what the feed actually matches on, and pinning it means a heli whose
    tail-to-hex conversion is unusual still gets tracked. When both are given
    the explicit hex wins, and a disagreement with the computed one is flagged
    rather than silently followed — that mismatch is how you end up watching
    somebody else's aircraft.
    """
    if isinstance(entry, str):
        token = entry.strip()
        return _make_heli(token, group) if token else None
    if not isinstance(entry, dict):
        log.warning("Skipping fleet entry in group %r: expected a string or object", group)
        return None

    tail = str(entry.get("tail") or "").strip()
    hexid = str(entry.get("hex") or "").strip().lower()
    if hexid and not _HEX_RE.match(hexid):
        log.warning("Ignoring malformed hex %r for %r", hexid, tail or group)
        hexid = ""
    if not tail:
        return _make_heli(hexid, group) if hexid else None
    if not hexid:
        return _make_heli(tail, group)

    computed = n_to_icao(tail)
    if computed and computed != hexid:
        log.warning("%s: configured hex %s != %s computed from the tail number", tail, hexid, computed)
    return TrackedHeli(
        id=tail.upper(),
        hex=hexid,
        callsigns=frozenset({tail.upper()}),
        group=group,
    )


def _dedup(helis: list[TrackedHeli]) -> list[TrackedHeli]:
    """Drop repeats, keeping the first occurrence — so the first group listing
    an aircraft owns it, and a duplicate elsewhere can't move or re-slot it."""
    out: list[TrackedHeli] = []
    seen: set[str] = set()
    for heli in helis:
        key = heli.hex or heli.id
        if key in seen:
            continue
        seen.add(key)
        out.append(heli)
    return out


def _parse_tokens(name: str, default: list[str]) -> list[str]:
    """A comma-separated env list, lowercased, or ``default`` when unset."""
    raw = _clean(os.getenv(name))
    tokens = [t.strip().lower() for t in raw.split(",") if t.strip()]
    return tokens or list(default)


def _parse_helis(name: str) -> list[TrackedHeli]:
    raw = _clean(os.getenv(name))
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    return _dedup([_make_heli(t, DEFAULT_GROUP) for t in tokens])


def _load_fleet_file() -> list[TrackedHeli] | None:
    """Read fleet.json — ``{"Group name": [<aircraft>, ...], ...}`` in file order,
    where each aircraft is a token or ``{"tail": ..., "hex": ...}``.

    Returns None when the file is absent so the caller falls back to HELI_HEXES.
    A malformed file also falls back rather than aborting startup: a stray comma
    in the fleet list must not ground a dashboard whose helicopters are flying.
    The warning says which, so the fallback is never silent.
    """
    try:
        raw = json.loads(FLEET_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("Ignoring %s (%s) - falling back to HELI_HEXES", FLEET_FILE.name, exc)
        return None

    if not isinstance(raw, dict):
        log.warning("%s must be an object of group -> [tail numbers]", FLEET_FILE.name)
        return None

    helis: list[TrackedHeli] = []
    for group, tokens in raw.items():
        if not isinstance(tokens, list):
            log.warning("Skipping group %r in %s: value is not a list", group, FLEET_FILE.name)
            continue
        name = str(group).strip() or DEFAULT_GROUP
        helis.extend(h for h in (_heli_from_entry(e, name) for e in tokens) if h is not None)
    return _dedup(helis)


def _load_helis() -> list[TrackedHeli]:
    """fleet.json when it exists, else the flat HELI_HEXES list.

    The check is ``is None`` — "file absent" — and deliberately not truthiness.
    A file that parses but yields no aircraft is a real answer: it means someone
    emptied the roster, and quietly reinstating whatever HELI_HEXES still held
    would put a fleet back on the map that the operator had just removed.
    """
    from_file = _load_fleet_file()
    if from_file is not None:
        if not from_file:
            log.warning("%s contains no aircraft - tracking nothing", FLEET_FILE.name)
        return from_file
    return _parse_helis("HELI_HEXES")


@dataclass(frozen=True)
class Settings:
    feeder_url: str = field(default_factory=lambda: _clean(os.getenv("FEEDER_URL")))
    feeder_user: str = field(default_factory=lambda: _clean(os.getenv("FEEDER_USER")))
    feeder_pass: str = field(default_factory=lambda: _clean(os.getenv("FEEDER_PASS")))
    poll_interval: float = field(default_factory=lambda: _as_float("POLL_INTERVAL", 1.0))

    helis: list[TrackedHeli] = field(default_factory=_load_helis)

    fallback_enabled: bool = field(default_factory=lambda: _as_bool("FALLBACK_ENABLED", False))
    # Aggregators to ask for helicopters the local receiver cannot hear, in the
    # order they get asked. See app/fallback.py for the accepted names.
    fallback_providers: list[str] = field(
        default_factory=lambda: _parse_tokens("FALLBACK_PROVIDERS", ["adsbiq", "airplanes.live"])
    )
    fallback_url: str = field(
        default_factory=lambda: _clean(os.getenv("FALLBACK_URL"))
        or "https://api.airplanes.live/v2/hex"
    )
    # Seconds between polled-provider requests. Once the ADSBiq stream covers the
    # station's zone at 1s, the polled path only matters for aircraft outside it,
    # and asking every second earns a 429 rather than better coverage.
    fallback_min_interval: float = field(
        default_factory=lambda: _as_float("FALLBACK_MIN_INTERVAL", 10.0)
    )

    adsbiq_ws_url: str = field(
        default_factory=lambda: _clean(os.getenv("ADSBIQ_WS_URL")) or "wss://api.adsbiq.com/ws"
    )
    # Optional: feeders are authenticated by source IP too, so the token is only
    # needed when the dashboard runs somewhere other than the receiver.
    adsbiq_token: str = field(default_factory=lambda: _clean(os.getenv("ADSBIQ_TOKEN")))

    # The receiver's location, which is the center of the ADSBiq zone channel
    # (250 nm radius). Defaults to the Fruitland Park, FL station.
    station_lat: float = field(default_factory=lambda: _as_float("STATION_LAT", 28.8608))
    station_lon: float = field(default_factory=lambda: _as_float("STATION_LON", -81.9081))

    # --- Map tiles, fetched browser-side. See DEFAULT_TILE_URL above for why
    # that does not exempt a busy dashboard from a tile host's usage policy.
    tile_url: str = field(default_factory=lambda: _clean(os.getenv("TILE_URL")) or DEFAULT_TILE_URL)
    tile_attribution: str = field(
        default_factory=lambda: _clean(os.getenv("TILE_ATTRIBUTION")) or DEFAULT_TILE_ATTRIBUTION
    )
    # How far the tile layer admits it can go. The automatic camera never asks for
    # more than 13, so this only bounds how far a visitor can zoom by hand.
    tile_max_zoom: int = field(default_factory=lambda: _as_int("TILE_MAX_ZOOM", 19))
    # Zoom the map opens at, centered on the station — see `home_view`.
    home_zoom: int = field(default_factory=lambda: _as_int("HOME_ZOOM", 8))

    listen_host: str = field(default_factory=lambda: _clean(os.getenv("LISTEN_HOST")) or "0.0.0.0")
    listen_port: int = field(default_factory=lambda: _as_int("LISTEN_PORT", 8000))

    # --- Tunables (override via .env, e.g. TRAIL_MIN_INTERVAL_S=1.0) ----------
    # These are also defined as module constants below for tests/docs that import
    # the bare names from app.poller (or app.config). The Settings values win when
    # a FeederState is constructed with cfg=...
    stale_after_s: float = field(default_factory=lambda: _as_float("STALE_AFTER_S", 30.0))
    forget_after_s: float = field(default_factory=lambda: _as_float("FORGET_AFTER_S", 900.0))
    roster_suspect_after_s: float = field(
        default_factory=lambda: _as_float("ROSTER_SUSPECT_AFTER_S", 30 * 60)
    )

    trail_max_age_s: float = field(default_factory=lambda: _as_float("TRAIL_MAX_AGE_S", 24 * 3600))
    trail_gap_reset_s: float = field(default_factory=lambda: _as_float("TRAIL_GAP_RESET_S", 30 * 60))
    trail_min_interval_s: float = field(default_factory=lambda: _as_float("TRAIL_MIN_INTERVAL_S", 2.0))
    trail_max_interval_s: float = field(default_factory=lambda: _as_float("TRAIL_MAX_INTERVAL_S", 30.0))
    trail_straight_move_m: float = field(
        default_factory=lambda: _as_float("TRAIL_STRAIGHT_MOVE_M", 500.0)
    )
    trail_turn_deg: float = field(default_factory=lambda: _as_float("TRAIL_TURN_DEG", 5.0))
    trail_turn_move_m: float = field(default_factory=lambda: _as_float("TRAIL_TURN_MOVE_M", 20.0))
    trail_max_points: int = field(default_factory=lambda: _as_int("TRAIL_MAX_POINTS", 9000))

    @property
    def feeder_auth(self) -> tuple[str, str] | None:
        if self.feeder_user or self.feeder_pass:
            return (self.feeder_user, self.feeder_pass)
        return None

    @property
    def heli_ids(self) -> list[str]:
        return [h.id for h in self.helis]

    @property
    def groups(self) -> list[dict[str, object]]:
        """Tracked helis bucketed by group, groups in first-appearance order.

        Position within a group is the trail slot the UI hands out, so this
        order is as load-bearing as the flat list's was.
        """
        buckets: dict[str, list[str]] = {}
        for heli in self.helis:
            buckets.setdefault(heli.group, []).append(heli.id)
        return [{"name": name, "ids": ids} for name, ids in buckets.items()]

    @property
    def fallback_hexes(self) -> list[str]:
        """Hexes usable for an aggregator fallback lookup."""
        return [h.hex for h in self.helis if h.hex]

    @property
    def tile_host(self) -> str:
        """Host serving the map tiles, for the startup warning below."""
        try:
            return urlsplit(self.tile_url).hostname or ""
        except ValueError:
            return ""

    @property
    def home_view(self) -> dict[str, float]:
        """Where the map opens before any aircraft have been framed.

        The station, not a hardcoded continental view. The old default put every
        visitor over the middle of the United States at zoom 4, which meant
        downloading a screenful of tiles nobody looked at and then flying to the
        fleet — two sets of tiles fetched to show one. The receiver is by
        definition near the aircraft it can hear, so it is the right opening shot.
        """
        return {"lat": self.station_lat, "lon": self.station_lon, "zoom": float(self.home_zoom)}

    @property
    def feeder_url_safe(self) -> str:
        """The feeder URL with its secrets stripped, for anything user-facing.

        ``last_error`` reaches the browser through /api/aircraft and /api/health,
        and httpx spells the *full* request URL into its exception messages — so a
        single 401 from the feeder would otherwise publish the receiver's private
        hostname, and any token in the query string with it, to whoever can reach
        a dashboard that binds 0.0.0.0 by default.
        """
        return redact_url(self.feeder_url)

    def problems(self) -> list[str]:
        """Fatal misconfigurations, worth refusing to start over.

        An unset FEEDER_URL is the one that used to be invisible: httpx accepts
        the empty string, so the failure arrived as a puzzling exception once per
        second forever instead of once, at startup, saying which setting is blank.
        """
        found: list[str] = []
        if not self.feeder_url:
            found.append("FEEDER_URL is not set - there is no feeder to poll.")
        elif not self.feeder_url.lower().startswith(("http://", "https://")):
            found.append(f"FEEDER_URL must be an http(s) URL, got {self.feeder_url_safe!r}.")
        if self.poll_interval <= 0:
            found.append(f"POLL_INTERVAL must be > 0, got {self.poll_interval}.")
        if not 1 <= self.listen_port <= 65535:
            found.append(f"LISTEN_PORT must be 1-65535, got {self.listen_port}.")
        if not -90 <= self.station_lat <= 90 or not -180 <= self.station_lon <= 180:
            found.append(f"STATION_LAT/STATION_LON out of range: {self.station_lat}, {self.station_lon}.")
        return found

    def warnings(self) -> list[str]:
        """Things worth saying loudly at startup but not worth refusing to start.

        An empty roster in particular: the dashboard comes up looking healthy and
        simply renders nothing, which is indistinguishable from a fleet that is
        parked unless something says so.
        """
        found: list[str] = []
        if not self.helis:
            found.append("No aircraft configured - set up fleet.json or HELI_HEXES.")
        if no_hex := [h.id for h in self.helis if not h.hex]:
            found.append(
                f"No ICAO hex for {', '.join(no_hex)} - these match on callsign only, "
                "which most feeds do not broadcast. Pin a 'hex' in fleet.json."
            )
        if self.fallback_enabled and not canonical_fallbacks(self.fallback_providers):
            found.append("FALLBACK_ENABLED is on but FALLBACK_PROVIDERS names nothing usable.")
        # A URL template missing its placeholders is a blank map: Leaflet requests
        # the literal string, every tile 404s, and nothing anywhere names the
        # setting. Not fatal, because tiles are cosmetic next to the fleet's
        # positions and a dashboard with no basemap still does its job.
        if missing := [p for p in ("{z}", "{x}", "{y}") if p not in self.tile_url]:
            found.append(
                f"TILE_URL is missing {', '.join(missing)} - Leaflet fills those in per tile, so "
                "without them every tile request 404s and the map renders blank."
            )
        if is_unmetered_tile_host(self.tile_host):
            found.append(
                f"Map tiles come from {self.tile_host}, which donates them and whose usage policy "
                "does not cover a high-traffic dashboard. Fine for a handful of operators. Because "
                "each browser fetches tiles directly, that load never shows up here - it shows up "
                "as visitors seeing a blank map once the host starts refusing the referer. Set "
                "TILE_URL to a provider that sells this traffic, or to your own tile server."
            )
        # Zoom is cosmetic, so a bad value is not worth refusing to start over; the
        # client clamps it. Said out loud because the symptom otherwise is a map
        # that opens somewhere absurd with nothing pointing at the setting.
        if not 1 <= self.tile_max_zoom <= 24:
            found.append(f"TILE_MAX_ZOOM should be 1-24, got {self.tile_max_zoom} - the client will clamp it.")
        if not 0 <= self.home_zoom <= 24:
            found.append(f"HOME_ZOOM should be 0-24, got {self.home_zoom} - the client will clamp it.")
        return found


settings = Settings()
