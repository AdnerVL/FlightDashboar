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
        log.warning("Ignoring %s (%s) — falling back to HELI_HEXES", FLEET_FILE.name, exc)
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
    return _load_fleet_file() or _parse_helis("HELI_HEXES")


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

    listen_host: str = field(default_factory=lambda: _clean(os.getenv("LISTEN_HOST")) or "0.0.0.0")
    listen_port: int = field(default_factory=lambda: _as_int("LISTEN_PORT", 8000))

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


settings = Settings()
