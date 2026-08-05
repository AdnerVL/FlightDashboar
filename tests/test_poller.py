"""Source arbitration, staleness, trails, and the incremental trail sync."""
from __future__ import annotations

import math
import time

import httpx
import pytest

from app.config import Settings, TrackedHeli
from app.poller import (
    FORGET_AFTER_S,
    ROSTER_SUSPECT_AFTER_S,
    STALE_AFTER_S,
    TRAIL_GAP_RESET_S,
    TRAIL_MAX_INTERVAL_S,
    TRAIL_MIN_INTERVAL_S,
    TRAIL_STRAIGHT_MOVE_M,
    TRAIL_TURN_MOVE_M,
    FeederState,
    _client_safe_error,
    _distance_m,
    _missing_hexes,
    normalize,
)

HEX = "a1c5a4"   # N213LC
HEX2 = "ac9a68"  # N911AF


def entry(**over):
    base = {"hex": HEX, "lat": 28.0, "lon": -81.0, "alt_baro": 1200, "gs": 90, "seen_pos": 0.0}
    return {**base, **over}


def norm(source="local", feed_now=None, **over):
    return normalize(entry(**over), source=source, feed_now=feed_now if feed_now is not None else time.time())


# --- normalize ---------------------------------------------------------------


def test_ground_becomes_zero_altitude_not_none() -> None:
    ac = norm(alt_baro="ground")
    assert ac["on_ground"] is True
    assert ac["altitude"] == 0


def test_position_time_is_clamped_to_our_clock() -> None:
    """A feed running ahead of us must not hand out a position that never ages.

    Without the clamp the aircraft reads permanently "live", no fallback is ever
    asked for it again, and one such point wedges the breadcrumb trail for good.
    """
    ac = normalize(entry(seen_pos=0.0), source="local", feed_now=time.time() + 86_400)
    assert ac["position_time"] <= time.time() + 1


def test_seen_pos_backdates_the_position() -> None:
    now = time.time()
    ac = normalize(entry(seen_pos=12.0), source="local", feed_now=now)
    assert ac["position_time"] == pytest.approx(now - 12.0, abs=0.01)


# --- source arbitration ------------------------------------------------------


def test_local_beats_a_fallback_that_got_there_first(state: FeederState) -> None:
    """The receiver must be able to take an aircraft back from an aggregator.

    Whoever answered first would otherwise own it forever, which is how the
    receiver's own coverage ends up losing to a network that beat it to one poll.
    """
    state.ingest([norm(source="adsbiq")])
    assert state.aircraft["N213LC"]["source"] == "adsbiq"
    # Slightly *older* than what is on screen: two networks watching the same
    # aircraft are always fractionally apart, and rank still wins while fresh.
    state.ingest([norm(source="local", feed_now=time.time() - 2)])
    assert state.aircraft["N213LC"]["source"] == "local"


def test_fallback_cannot_displace_a_fresh_local_position(state: FeederState) -> None:
    state.ingest([norm(source="local")])
    state.ingest([norm(source="adsbiq", lat=29.9)])
    assert state.aircraft["N213LC"]["source"] == "local"
    assert state.aircraft["N213LC"]["lat"] == 28.0


def test_fallback_fills_in_once_local_has_gone_stale(state: FeederState) -> None:
    state.ingest([norm(source="local", feed_now=time.time() - (STALE_AFTER_S + 5))])
    state.ingest([norm(source="adsbiq", lat=29.9)])
    assert state.aircraft["N213LC"]["source"] == "adsbiq"


def test_same_source_always_wins_with_its_latest_word(state: FeederState) -> None:
    state.ingest([norm(source="local", lat=28.0)])
    state.ingest([norm(source="local", lat=28.5)])
    assert state.aircraft["N213LC"]["lat"] == 28.5


def test_provider_order_sets_precedence_between_fallbacks(state: FeederState) -> None:
    # state fixture ordered adsbiq before airplanes.live.
    state.ingest([norm(source="adsbiq")])
    state.ingest([norm(source="airplanes.live", lat=29.9)])
    assert state.aircraft["N213LC"]["source"] == "adsbiq"


# --- matching and status -----------------------------------------------------


def test_callsign_matches_when_the_hex_does_not(state: FeederState) -> None:
    ac = normalize({"hex": "ffffff", "flight": "N911AF", "lat": 28.0, "lon": -81.0},
                   source="local", feed_now=time.time())
    state.ingest([ac])
    assert "N911AF" in state.aircraft


def test_unrelated_aircraft_are_ignored(state: FeederState) -> None:
    state.ingest([normalize({"hex": "abcdef", "lat": 1.0, "lon": 2.0}, source="local", feed_now=time.time())])
    assert state.aircraft == {}


def test_snapshot_reports_no_signal_stale_and_live(state: FeederState) -> None:
    state.ingest([norm(source="local")])
    state.ingest([normalize(entry(hex=HEX2, seen_pos=STALE_AFTER_S + 10), source="local", feed_now=time.time())])
    by_id = {a["id"]: a for a in state.snapshot()["aircraft"]}
    assert by_id["N213LC"]["status"] == "live"
    assert by_id["N911AF"]["status"] == "stale"


def test_snapshot_keeps_every_tracked_aircraft_even_with_no_data(state: FeederState) -> None:
    snap = state.snapshot()
    assert [a["id"] for a in snap["aircraft"]] == ["N213LC", "N911AF"]
    assert all(a["status"] == "no_signal" for a in snap["aircraft"])


def test_positions_are_forgotten_after_the_cutoff(state: FeederState) -> None:
    state.ingest([norm(source="local", feed_now=time.time() - (FORGET_AFTER_S + 60))])
    state.ingest([])  # the sweep runs on ingest
    assert state.aircraft == {}


def test_missing_hexes_lists_only_what_has_no_fresh_position(state: FeederState) -> None:
    state.ingest([norm(source="local")])
    assert _missing_hexes(state) == [HEX2]


# --- feed observability ------------------------------------------------------


def test_feed_status_distinguishes_empty_sky_from_a_wrong_roster(state: FeederState) -> None:
    """The distinction the dashboard could not previously draw."""
    assert state.feed_status()["matched_total"] == 0
    assert set(state.feed_status()["never_matched"]) == {"N213LC", "N911AF"}
    state.ingest([norm(source="local")])
    status = state.feed_status()
    assert status["matched_total"] == 1
    assert status["never_matched"] == ["N911AF"]
    assert status["last_match_time"] is not None


def test_a_fresh_start_never_blames_the_roster(state: FeederState) -> None:
    """A parked fleet and a typo look identical until something flies.

    Right after a restart nothing has matched yet by definition, so accusing the
    roster then would fire on every restart — and a diagnostic that cries wolf is
    one nobody reads by the time it is right.
    """
    state.feed_aircraft_count = 63
    assert state.feed_status()["roster_suspect"] is False


def test_the_roster_is_blamed_only_after_long_enough(state: FeederState) -> None:
    state.feed_aircraft_count = 63
    state.started_at = time.time() - (ROSTER_SUSPECT_AFTER_S + 60)
    assert state.feed_status()["roster_suspect"] is True


def test_one_past_match_clears_suspicion_permanently(state: FeederState) -> None:
    """A hex that has ever matched is proven correct; later silence is just
    a parked helicopter."""
    state.feed_aircraft_count = 63
    state.started_at = time.time() - (ROSTER_SUSPECT_AFTER_S + 60)
    state.ingest([norm(source="local")])
    assert state.feed_status()["roster_suspect"] is False


def test_an_empty_feed_is_not_the_rosters_fault(state: FeederState) -> None:
    """Nothing to match against means nothing can be concluded about the hexes."""
    state.feed_aircraft_count = 0
    state.started_at = time.time() - (ROSTER_SUSPECT_AFTER_S + 60)
    assert state.feed_status()["roster_suspect"] is False


def test_an_empty_roster_is_not_suspect(cfg: Settings) -> None:
    """Legacy construction without cfg still works (falls back to module defaults).

    The bare FeederState(helis) form must keep working for any external code or
    older tests that have not been updated yet. We also exercise the preferred
    explicit-cfg form in the same test for full coverage of the new path.
    """
    # Legacy bare construction (no cfg) — must continue to work via _cfg_value fallback.
    empty_legacy = FeederState([], [])
    empty_legacy.feed_aircraft_count = 63
    empty_legacy.started_at = time.time() - (ROSTER_SUSPECT_AFTER_S + 60)
    assert empty_legacy.feed_status()["roster_suspect"] is False

    # Preferred explicit form.
    empty = FeederState([], [], cfg=cfg)
    empty.feed_aircraft_count = 63
    empty.started_at = time.time() - (ROSTER_SUSPECT_AFTER_S + 60)
    assert empty.feed_status()["roster_suspect"] is False


def test_a_match_without_a_position_still_counts(state: FeederState) -> None:
    """Seeing the aircraft and having a fix are different facts.

    A helicopter broadcasting identity but no position proves the roster is right,
    which is exactly what the counter is for.
    """
    state.ingest([normalize({"hex": HEX}, source="local", feed_now=time.time())])
    assert state.feed_status()["matched_total"] == 1
    assert state.aircraft == {}


# --- trails ------------------------------------------------------------------


def test_trail_samples_no_faster_than_the_minimum_interval(state: FeederState) -> None:
    now = time.time()
    for i in range(5):
        state.ingest([norm(source="local", lat=28.0 + i * 0.01, feed_now=now + i)])
    assert len(state.trails["N213LC"]) == 1


def test_trail_grows_when_points_are_spaced_out(state: FeederState) -> None:
    now = time.time() - 600
    for i in range(4):
        state.ingest([norm(source="local", lat=28.0 + i * 0.01,
                           feed_now=now + i * (TRAIL_MIN_INTERVAL_S + 1))])
    assert len(state.trails["N213LC"]) == 4


# --- adaptive trail sampling -------------------------------------------------
# The rules under test are the reason turns no longer draw as square corners: a
# fixed cadence sampled a straight leg it did not need and an arc it could not
# describe. See the TRAIL_* constants in app/poller.py.

M_PER_DEG = 111_320.0


def fly(state: FeederState, secs: int, *, turn: float = 0.0, speed_kt: float = 100.0,
        track: float = 0.0, with_track: bool = True) -> None:
    """Ingest a 1 Hz flight, turning `turn` degrees per second.

    Dead-reckoned rather than replayed from a fixture so each test states the
    maneuver it cares about: `turn=3` is a standard-rate turn, `turn=0` is cruise.
    """
    lat, lon = 28.0, -81.0
    t0 = time.time() - 3600
    v = speed_kt * 0.514444  # knots -> m/s
    for i in range(secs):
        track = (track + turn) % 360.0
        lat += v * math.cos(math.radians(track)) / M_PER_DEG
        lon += v * math.sin(math.radians(track)) / (M_PER_DEG * math.cos(math.radians(lat)))
        over: dict = {"lat": lat, "lon": lon}
        if with_track:
            over["track"] = track
        state.ingest([norm(source="local", feed_now=t0 + i + 1, **over)])


def spacing_m(trail: list[list[float]]) -> list[float]:
    return [_distance_m(a[0], a[1], b[0], b[1]) for a, b in zip(trail, trail[1:])]


def test_a_turn_is_sampled_far_more_finely_than_a_straight_leg(
    helis: list[TrackedHeli], cfg: Settings
) -> None:
    """The whole point: same duration, same speed, but the arc gets the points.

    A fixed cadence gave both legs the same treatment, which is what collapsed
    every turn into one straight chord between two distant samples.
    """
    cruise, turning = FeederState(helis, cfg=cfg), FeederState(helis, cfg=cfg)
    fly(cruise, 60, turn=0.0)
    fly(turning, 60, turn=3.0)  # standard rate
    assert len(turning.trails["N213LC"]) > 4 * len(cruise.trails["N213LC"])
    # And the arc is described in short hops, not 500 m chords.
    assert max(spacing_m(turning.trails["N213LC"])) < TRAIL_STRAIGHT_MOVE_M / 2


def test_a_standard_rate_turn_is_sampled_at_the_floor(helis: list[TrackedHeli], cfg: Settings) -> None:
    """3 deg/s crosses TRAIL_TURN_DEG every ~1.7 s, so the floor is what paces it.

    This is the intended ceiling on fidelity: through a turn the trail carries
    everything the feed can tell us, and TRAIL_MIN_INTERVAL_S is the only limit.
    """
    st = FeederState(helis, cfg=cfg)
    fly(st, 60, turn=3.0)
    gaps = [b[2] - a[2] for a, b in zip(st.trails["N213LC"], st.trails["N213LC"][1:])]
    assert all(g >= TRAIL_MIN_INTERVAL_S for g in gaps)
    assert max(gaps) <= TRAIL_MIN_INTERVAL_S + 1.0


def test_a_straight_leg_is_not_oversampled(helis: list[TrackedHeli], cfg: Settings) -> None:
    """Cruise must stay about as cheap as the old 10 s cadence was."""
    st = FeederState(helis, cfg=cfg)
    fly(st, 300, turn=0.0)  # 5 minutes at 100 kt is ~15.4 km
    gaps = spacing_m(st.trails["N213LC"])
    assert all(g >= TRAIL_STRAIGHT_MOVE_M * 0.9 for g in gaps)
    assert len(st.trails["N213LC"]) < 35


def test_hover_jitter_is_not_mistaken_for_a_turn(helis: list[TrackedHeli], cfg: Settings) -> None:
    """A helicopter holding over a scene swings its nose through every heading.

    Track alone would call that a turn on every poll and bury the trail in noise,
    so TRAIL_TURN_MOVE_M requires real displacement before a turn counts. Only the
    TRAIL_MAX_INTERVAL_S heartbeat should fire here.
    """
    st = FeederState(helis, cfg=cfg)
    t0 = time.time() - 3600
    for i in range(300):  # 5 minutes of 1 Hz jitter inside a small box
        st.ingest([norm(source="local", feed_now=t0 + i + 1,
                        lat=28.0 + (i % 3) * 0.00004, lon=-81.0 + (i % 2) * 0.00004,
                        track=(i * 37) % 360)])
    # The premise: the jitter really is below the displacement a turn requires. Without
    # this the test would quietly pass for the wrong reason if the box ever outgrew it.
    assert _distance_m(28.0, -81.0, 28.0 + 2 * 0.00004, -81.0 + 0.00004) < TRAIL_TURN_MOVE_M
    assert len(st.trails["N213LC"]) <= 300 / TRAIL_MAX_INTERVAL_S + 2


def test_the_heartbeat_keeps_a_slow_trail_current(helis: list[TrackedHeli], cfg: Settings) -> None:
    """Below every distance threshold, a trail must still reach the present.

    Otherwise a helicopter creeping along leaves its history ending minutes behind
    the marker, which reads as a broken trail rather than a slow one.
    """
    st = FeederState(helis, cfg=cfg)
    fly(st, 240, turn=0.0, speed_kt=5.0)  # ~2.6 m/s: never 500 m, never turning
    trail = st.trails["N213LC"]
    assert len(trail) > 1
    assert max(b[2] - a[2] for a, b in zip(trail, trail[1:])) <= TRAIL_MAX_INTERVAL_S + 1.0


def test_turns_are_still_detected_when_the_feed_omits_track(
    helis: list[TrackedHeli], cfg: Settings
) -> None:
    """Not every fallback carries a heading, so `_turned` falls back to geometry."""
    blind, cruise = FeederState(helis, cfg=cfg), FeederState(helis, cfg=cfg)
    fly(blind, 90, turn=3.0, with_track=False)
    fly(cruise, 90, turn=0.0, with_track=False)
    assert len(blind.trails["N213LC"]) > 2 * len(cruise.trails["N213LC"])


def test_a_reset_trail_forgets_the_heading_it_was_measuring_against(
    state: FeederState,
) -> None:
    """A stale heading would measure the new flight's first turn from the old one."""
    fly(state, 30, turn=3.0)
    assert state.trail_track.get("N213LC") is not None
    state.prune_trails(now=time.time() + TRAIL_GAP_RESET_S * 2)
    assert "N213LC" not in state.trails
    assert "N213LC" not in state.trail_track


def test_a_long_gap_starts_a_new_trail_and_bumps_the_epoch(state: FeederState) -> None:
    now = time.time() - TRAIL_GAP_RESET_S * 3
    state.ingest([norm(source="local", feed_now=now)])
    before = state.trail_epoch.get("N213LC", 0)
    state.ingest([norm(source="local", lat=29.0, feed_now=now + TRAIL_GAP_RESET_S + 60)])
    assert len(state.trails["N213LC"]) == 1
    assert state.trail_epoch["N213LC"] > before


def test_prune_trails_drops_and_bumps_after_going_quiet(state: FeederState) -> None:
    state.ingest([norm(source="local", feed_now=time.time() - (TRAIL_GAP_RESET_S + 60))])
    assert "N213LC" in state.trails
    state.prune_trails()
    assert "N213LC" not in state.trails
    assert state.trail_epoch["N213LC"] >= 1


# --- incremental trail sync --------------------------------------------------


def seeded(state: FeederState, points: int = 5) -> FeederState:
    now = time.time() - 1000
    for i in range(points):
        state.ingest([norm(source="local", lat=28.0 + i * 0.01,
                           feed_now=now + i * (TRAIL_MIN_INTERVAL_S + 1))])
    return state


def cursor_from(snap: dict) -> dict[str, tuple[int, float]]:
    return {hid: (snap["epochs"][hid], pts[-1][2]) for hid, pts in snap["trails"].items()}


def test_a_cursorless_request_gets_the_whole_trail(state: FeederState) -> None:
    snap = seeded(state).trails_snapshot()
    assert snap["full"] == ["N213LC"]
    assert len(snap["trails"]["N213LC"]) == 5
    # Timestamps travel now: they are what makes appending and ageing possible.
    assert all(len(p) == 3 for p in snap["trails"]["N213LC"])


def test_an_up_to_date_cursor_gets_nothing_back(state: FeederState) -> None:
    """The whole point: a steady state costs an empty response, not 271 KiB."""
    s = seeded(state)
    snap = s.trails_snapshot(cursor_from(s.trails_snapshot()))
    assert snap["trails"] == {}
    # Still listed as alive, so the client does not drop it.
    assert snap["ids"] == ["N213LC"]


def test_only_new_points_come_back(state: FeederState) -> None:
    s = seeded(state)
    cur = cursor_from(s.trails_snapshot())
    s.ingest([norm(source="local", lat=29.5, feed_now=time.time())])
    snap = s.trails_snapshot(cur)
    assert len(snap["trails"]["N213LC"]) == 1
    assert snap["full"] == []  # append, not replace


def test_an_epoch_change_forces_a_full_resend(state: FeederState) -> None:
    """A restarted trail cannot be expressed as an append."""
    s = seeded(state)
    cur = cursor_from(s.trails_snapshot())
    s._bump_epoch("N213LC")
    snap = s.trails_snapshot(cur)
    assert snap["full"] == ["N213LC"]
    assert len(snap["trails"]["N213LC"]) == 5


def test_ids_is_authoritative_so_a_dropped_trail_is_detectable(state: FeederState) -> None:
    s = seeded(state)
    cur = cursor_from(s.trails_snapshot())
    s.trails.clear()
    snap = s.trails_snapshot(cur)
    assert snap["ids"] == []


def test_one_quiet_aircraft_does_not_drag_another_back_to_a_full_send(state: FeederState) -> None:
    """Why cursors are per-aircraft rather than one shared watermark."""
    now = time.time() - 1000
    for i in range(3):
        for hexid in (HEX, HEX2):
            state.ingest([normalize(entry(hex=hexid, lat=28.0 + i * 0.01), source="local",
                                    feed_now=now + i * (TRAIL_MIN_INTERVAL_S + 1))])
    cur = cursor_from(state.trails_snapshot())
    # Only one of them keeps reporting.
    state.ingest([norm(source="local", lat=29.9, feed_now=time.time())])
    snap = state.trails_snapshot(cur)
    assert "N911AF" not in snap["trails"]      # quiet one: nothing resent
    assert len(snap["trails"]["N213LC"]) == 1  # busy one: just the new point


# --- error redaction ---------------------------------------------------------


def test_client_facing_error_hides_the_feeder_url_and_host(cfg: Settings) -> None:
    """httpx writes the full URL into its messages, and this string reaches a
    browser through /api/aircraft on a server that binds 0.0.0.0 by default."""
    req = httpx.Request("GET", cfg.feeder_url)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        httpx.Response(401, request=req).raise_for_status()
    safe = _client_safe_error(caught.value, cfg)
    assert "sekret" not in safe
    assert "feeder.internal.ts.net" not in safe
    assert cfg.feeder_url not in safe
    assert "401" in safe            # the actionable part survives
    assert "HTTPStatusError" in safe


def test_client_facing_error_keeps_only_the_first_line(cfg: Settings) -> None:
    class Multi(Exception):
        def __str__(self) -> str:
            return "went wrong\nFor more information check: https://example.com"

    assert "\n" not in _client_safe_error(Multi(), cfg)
