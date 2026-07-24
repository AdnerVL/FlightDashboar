"""Configuration loaded from the .env file.

All operational settings live in .env (see .env.example). This module reads them
once at import time and exposes a single ``settings`` object.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from .nnumber import n_to_icao

# Load .env from the project root (one level up from this file's package).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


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


def _parse_helis(name: str) -> list[TrackedHeli]:
    raw = _clean(os.getenv(name))
    helis: list[TrackedHeli] = []
    seen: set[str] = set()
    for tok in (t.strip() for t in raw.split(",")):
        if not tok:
            continue
        low = tok.lower()
        if _HEX_RE.match(low):
            heli = TrackedHeli(id=low.upper(), hex=low, callsigns=frozenset())
        else:
            # Treat as a tail number / callsign.
            hexid = n_to_icao(tok)
            heli = TrackedHeli(
                id=tok.upper(),
                hex=hexid,
                callsigns=frozenset({tok.upper()}),
            )
        key = heli.hex or heli.id
        if key in seen:
            continue
        seen.add(key)
        helis.append(heli)
    return helis


@dataclass(frozen=True)
class Settings:
    feeder_url: str = field(default_factory=lambda: _clean(os.getenv("FEEDER_URL")))
    feeder_user: str = field(default_factory=lambda: _clean(os.getenv("FEEDER_USER")))
    feeder_pass: str = field(default_factory=lambda: _clean(os.getenv("FEEDER_PASS")))
    poll_interval: float = field(default_factory=lambda: _as_float("POLL_INTERVAL", 1.0))

    helis: list[TrackedHeli] = field(default_factory=lambda: _parse_helis("HELI_HEXES"))

    fallback_enabled: bool = field(default_factory=lambda: _as_bool("FALLBACK_ENABLED", False))
    fallback_url: str = field(
        default_factory=lambda: _clean(os.getenv("FALLBACK_URL"))
        or "https://api.airplanes.live/v2/hex"
    )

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
    def fallback_hexes(self) -> list[str]:
        """Hexes usable for the airplanes.live fallback lookup."""
        return [h.hex for h in self.helis if h.hex]


settings = Settings()
