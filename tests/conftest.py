"""Shared fixtures.

Everything here is offline and deterministic. The app's own ``settings`` global is
never used: each test builds the config it needs, which is the whole point of the
builders taking a ``cfg`` parameter.
"""
from __future__ import annotations

import pytest

from app.config import Settings, TrackedHeli
from app.poller import FeederState


@pytest.fixture
def helis() -> list[TrackedHeli]:
    return [
        TrackedHeli(id="N213LC", hex="a1c5a4", callsigns=frozenset({"N213LC"}), group="Lake"),
        TrackedHeli(id="N911AF", hex="ac9a68", callsigns=frozenset({"N911AF"}), group="Marion"),
    ]


@pytest.fixture
def state(helis: list[TrackedHeli]) -> FeederState:
    return FeederState(helis, ["adsbiq", "airplanes.live"])


@pytest.fixture
def cfg() -> Settings:
    """A Settings built in-process, with no reference to the real environment."""
    return Settings(
        feeder_url="https://feeder.internal.ts.net/data/aircraft.json?token=sekret",
        feeder_user="u",
        feeder_pass="p",
        poll_interval=1.0,
        helis=[],
        fallback_enabled=True,
        fallback_providers=["adsbiq", "airplanes.live"],
        fallback_url="https://api.airplanes.live/v2/hex",
        fallback_min_interval=10.0,
        adsbiq_ws_url="wss://api.adsbiq.com/ws",
        adsbiq_token="tok",
        station_lat=28.8608,
        station_lon=-81.9081,
        listen_host="0.0.0.0",
        listen_port=5000,
    )
