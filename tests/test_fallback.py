"""Feed-clock inference, rate limiting, batching, and the ADSBiq delta merge."""
from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.fallback import (
    AdsbIqZoneStream,
    AirplanesLive,
    FallbackProvider,
    _batch,
    _feed_clock,
    build_providers,
    build_stream,
)

# --- feed clocks -------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1785777358.8, 1785777358.8),      # readsb / adsbiq: seconds
        (1785777358800, 1785777358.8),     # airplanes.live: milliseconds
        ("1785777358.8", 1785777358.8),    # numeric string
        (None, None),
        ("nonsense", None),
    ],
)
def test_feed_clock_infers_the_unit(raw, expected) -> None:
    """Nothing in the payload announces the unit, so it comes from magnitude.

    A millisecond value read as seconds puts the fix tens of thousands of years in
    the future, where it never ages: the aircraft reads permanently live, no
    fallback is asked for it again, and one such point wedges the trail for good.
    """
    got = _feed_clock(raw)
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected, abs=0.001)


def test_batch_tolerates_junk() -> None:
    assert _batch(None) == ([], None)
    assert _batch({"ac": "not a list"}) == ([], None)
    assert _batch({"ac": [{"hex": "abc"}], "now": 1785777358.8}).aircraft == [{"hex": "abc"}]


# --- rate limiting -----------------------------------------------------------


def test_defer_never_brings_a_wait_forward() -> None:
    p = FallbackProvider(min_interval=10.0)
    p.defer(30.0, now=1000.0)
    p.defer(1.0, now=1000.0)
    assert not p.due(1020.0)
    assert p.due(1030.0)


def test_a_provider_starts_out_due() -> None:
    assert FallbackProvider(min_interval=10.0).due(0.0)


@pytest.mark.anyio
async def test_a_request_counts_against_the_limit_even_when_it_fails() -> None:
    """A provider that errors every time still gets asked only as often as it
    permits — otherwise a failing provider is asked in a tight loop."""
    p = FallbackProvider(min_interval=10.0)

    transport = httpx.MockTransport(lambda req: httpx.Response(500))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await p._get(client, "https://x/hex/a", now=1000.0)
    assert not p.due(1000.0)


@pytest.mark.anyio
async def test_a_429_backs_off_by_retry_after() -> None:
    p = FallbackProvider(min_interval=10.0)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(429, headers={"retry-after": "45"})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await p._get(client, "https://x/hex/a", now=1000.0)
    import time

    assert not p.due(time.time() + 40)
    assert p.due(time.time() + 50)


# --- airplanes.live batching -------------------------------------------------


@pytest.mark.anyio
async def test_hexes_are_split_into_batches() -> None:
    """The hex list rides in the URL path, so an unbounded fleet eventually builds
    a URL the server rejects — and that failure is all-or-nothing."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"now": 1785777358800, "ac": [{"hex": "a1"}]})

    provider = AirplanesLive("https://api.airplanes.live/v2/hex", batch_size=3)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = await provider.fetch(client, [f"a0000{i}" for i in range(7)], now=1000.0)

    assert len(seen) == 3                       # 3 + 3 + 1
    assert len(batch.aircraft) == 3             # every batch's results are kept
    assert batch.now == pytest.approx(1785777358.8, abs=0.001)
    assert all(len(url.rsplit("/", 1)[-1].split(",")) <= 3 for url in seen)


@pytest.mark.anyio
async def test_one_failing_batch_does_not_discard_the_others() -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"now": 1785777358800, "ac": [{"hex": "a2"}]})

    provider = AirplanesLive("https://x/hex", batch_size=2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = await provider.fetch(client, ["a", "b", "c", "d"], now=1000.0)

    assert calls["n"] == 2
    assert len(batch.aircraft) == 1  # the surviving batch


# --- ADSBiq delta merge ------------------------------------------------------


def tracked_all(_ac: dict) -> bool:
    return True


def test_deltas_are_merged_so_identity_is_not_blanked_out() -> None:
    """After the opening `full` frame the server sends only changed fields.

    Normalizing raw patches would publish a helicopter with its registration and
    position blanked out every other second.
    """
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    s._apply({"type": "full", "ac": [{"hex": "a1c5a4", "r": "N213LC", "t": "B407", "lat": 28.0, "lon": -81.0}]},
             tracked_all)
    touched = s._apply({"update": [{"hex": "a1c5a4", "gs": 120}]}, tracked_all)

    assert len(touched) == 1
    assert touched[0]["r"] == "N213LC"   # carried across the patch
    assert touched[0]["lat"] == 28.0
    assert touched[0]["gs"] == 120


def test_a_full_frame_clears_what_came_before() -> None:
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    s._apply({"type": "full", "ac": [{"hex": "aaa111", "r": "OLD"}]}, tracked_all)
    s._apply({"type": "full", "ac": [{"hex": "bbb222", "r": "NEW"}]}, tracked_all)
    assert set(s._merged) == {"bbb222"}


def test_remove_drops_an_aircraft() -> None:
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    s._apply({"type": "full", "ac": [{"hex": "a1c5a4"}]}, tracked_all)
    s._apply({"remove": ["A1C5A4"]}, tracked_all)  # case-insensitive
    assert s._merged == {}


def test_only_tracked_aircraft_are_merged() -> None:
    """Keeps this to a handful of records out of the ~400 the zone carries."""
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    s._apply({"ac": [{"hex": "a1c5a4"}, {"hex": "ffffff"}]},
             lambda ac: ac.get("hex") == "a1c5a4")
    assert set(s._merged) == {"a1c5a4"}


def test_a_patch_for_an_untracked_aircraft_is_not_resurrected() -> None:
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    assert s._apply({"update": [{"hex": "ffffff", "gs": 90}]}, lambda ac: False) == []
    assert s._merged == {}


def test_malformed_patches_are_skipped() -> None:
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    assert s._apply({"ac": ["nope", {}, {"hex": ""}]}, tracked_all) == []


def test_the_token_is_kept_out_of_the_public_url() -> None:
    s = AdsbIqZoneStream("wss://api.adsbiq.com/ws", 28.86, -81.9, token="secret-token")
    assert "secret-token" in s._url()
    assert "secret-token" not in s.public_url
    assert "secret-token" not in str(s.status())


def test_a_sequence_gap_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """The first thing to look at if a trail develops a hole."""
    s = AdsbIqZoneStream("wss://x/ws", 28.0, -81.0)
    s._note_seq({"seq": 1})
    s._note_seq({"seq": 5})
    assert "skipped seq 2-4" in caplog.text


# --- wiring ------------------------------------------------------------------


def test_build_providers_excludes_the_streaming_source(cfg: Settings) -> None:
    """ADSBiq streams instead of waiting for a turn, so it is not a polled one."""
    names = [p.name for p in build_providers(cfg)]
    assert names == ["airplanes.live"]


def test_build_stream_is_absent_when_fallbacks_are_off(cfg: Settings) -> None:
    from dataclasses import replace

    assert build_stream(replace(cfg, fallback_enabled=False)) is None


def test_build_stream_is_absent_when_adsbiq_is_not_listed(cfg: Settings) -> None:
    from dataclasses import replace

    assert build_stream(replace(cfg, fallback_providers=["airplanes.live"])) is None


def test_build_stream_uses_the_configured_station(cfg: Settings) -> None:
    stream = build_stream(cfg)
    assert stream is not None
    assert (stream.lat, stream.lon) == (cfg.station_lat, cfg.station_lon)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
