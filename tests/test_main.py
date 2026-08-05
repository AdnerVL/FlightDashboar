"""API surface: cursor parsing and the health endpoint's status code."""
from __future__ import annotations

import pytest

from app.main import parse_cursors


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, {}),
        ("", {}),
        ("N213LC:2:1785777358.8", {"N213LC": (2, 1785777358.8)}),
        (
            "N213LC:0:100.5,N911AF:3:200",
            {"N213LC": (0, 100.5), "N911AF": (3, 200.0)},
        ),
    ],
)
def test_parse_cursors(raw, expected) -> None:
    assert parse_cursors(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "garbage",              # no separators
        "N213LC:2",             # missing the timestamp
        "N213LC:x:100",         # non-numeric epoch
        "N213LC:2:notatime",    # non-numeric timestamp
    ],
)
def test_malformed_cursors_are_skipped(raw: str) -> None:
    """The worst case is a full resend of that trail — exactly the old behavior —
    so there is nothing to gain by rejecting the whole request."""
    assert parse_cursors(raw) == {}


def test_one_bad_item_does_not_discard_the_good_ones() -> None:
    got = parse_cursors("N213LC:2:100.0,broken,N911AF:1:200.0")
    assert got == {"N213LC": (2, 100.0), "N911AF": (1, 200.0)}


def test_an_id_containing_a_colon_still_parses() -> None:
    """rsplit, not split: the epoch and timestamp are the last two fields."""
    assert parse_cursors("ODD:ID:1:50.0") == {"ODD:ID": (1, 50.0)}


def test_health_is_503_when_the_feeder_is_down() -> None:
    """A body-only `poll_ok: false` on a 200 is not something an external monitor
    can act on without parsing JSON."""
    from fastapi.testclient import TestClient

    import app.main as main

    # Drive the endpoints directly; the lifespan (and its background tasks) stay
    # out of it, so this touches no network.
    client = TestClient(main.app)

    main.state.last_poll_ok = False
    main.task_failure = None
    resp = client.get("/api/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "degraded"

    main.state.last_poll_ok = True
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_config_carries_the_tile_layer_and_opening_view() -> None:
    """The client builds its map from this, so a missing key here is a dashboard
    that opens over the wrong continent (or fetches tiles from the wrong host)."""
    from fastapi.testclient import TestClient

    import app.main as main

    body = TestClient(main.app).get("/api/config").json()
    assert set(body["tiles"]) == {"url", "attribution", "max_zoom"}
    assert "{z}" in body["tiles"]["url"] and "{x}" in body["tiles"]["url"]
    assert set(body["home"]) == {"lat", "lon", "zoom"}


def test_config_never_publishes_the_feeder_or_adsbiq_credentials() -> None:
    """It is unauthenticated. A tile provider key in `tiles.url` is the one secret
    that necessarily travels, since the browser is what makes that request."""
    from fastapi.testclient import TestClient

    import app.main as main

    body = TestClient(main.app).get("/api/config").json()
    flat = repr(body)
    for leaked in ("feeder_url", "feeder_pass", "feeder_user", "adsbiq_token", "FEEDER_"):
        assert leaked not in flat
    # Secret *values* are the point, but only ones long enough that a hit means a
    # leak: a two-character password would collide with a digit of poll_interval
    # and fail this test on the operator's machine for no reason.
    for secret in (main.settings.feeder_pass, main.settings.adsbiq_token, main.settings.feeder_user):
        if len(secret) >= 6:
            assert secret not in flat


def test_health_is_503_when_a_background_task_died() -> None:
    from fastapi.testclient import TestClient

    import app.main as main

    client = TestClient(main.app)
    main.state.last_poll_ok = True
    main.task_failure = "poll_loop stopped: RuntimeError: boom"
    try:
        resp = client.get("/api/health")
        assert resp.status_code == 503
        assert "boom" in resp.json()["task_failure"]
    finally:
        main.task_failure = None


def test_trails_cursor_incremental_roundtrip_over_http() -> None:
    """Smoke test for the HTTP surface the dashboard actually uses.

    Seeds the *global* main.state (the one the live app serves) via ingest,
    exercises /api/trails with and without a cursor, and asserts the incremental
    contract: full on first request or epoch change, append-only otherwise,
    plus the ids/epochs/max_* metadata the client relies on.
    """
    import time

    from fastapi.testclient import TestClient

    import app.main as main
    from app.config import TRAIL_MIN_INTERVAL_S
    from app.poller import normalize

    client = TestClient(main.app)

    hid = "N213LC"
    hexid = "a1c5a4"

    # Give this test a clean slate for the heli regardless of prior tests or
    # any background poll that may have run against the real fleet.json.
    for d in (main.state.trails, main.state.trail_epoch, main.state.trail_track, main.state.last_contact):
        d.pop(hid, None)

    # Seed 4 points spaced just over the min interval so adaptive sampling keeps them.
    base_now = time.time() - 200.0
    for i in range(4):
        ac = normalize(
            {
                "hex": hexid,
                "lat": 28.0 + i * 0.01,
                "lon": -81.0,
                "alt_baro": 1200,
                "gs": 90,
            },
            source="local",
            feed_now=base_now + i * (TRAIL_MIN_INTERVAL_S + 0.6),
        )
        main.state.ingest([ac])

    # 1) Cursorless → full trail for the heli.
    r1 = client.get("/api/trails")
    assert r1.status_code == 200
    b1 = r1.json()
    assert hid in b1["trails"]
    assert hid in b1["full"]
    assert len(b1["trails"][hid]) == 4
    assert hid in b1["ids"]
    assert hid in b1["epochs"]
    assert isinstance(b1.get("max_age"), (int, float))
    assert isinstance(b1.get("max_points"), (int, float))

    # Build a cursor from the last point we just received.
    last_ts = b1["trails"][hid][-1][2]
    cur = f"{hid}:{b1['epochs'][hid]}:{last_ts}"

    # 2) Up-to-date cursor → no trail data for it (but still listed in ids).
    r2 = client.get("/api/trails", params={"cur": cur})
    assert r2.status_code == 200
    b2 = r2.json()
    assert hid not in b2.get("trails", {})
    assert hid in b2.get("ids", [])
    assert hid not in b2.get("full", [])

    # 3) Add one fresh point and ask again with the *old* cursor → incremental append.
    ac_new = normalize(
        {"hex": hexid, "lat": 28.5, "lon": -81.2, "alt_baro": 1100, "gs": 85},
        source="local",
        feed_now=time.time(),
    )
    main.state.ingest([ac_new])

    r3 = client.get("/api/trails", params={"cur": cur})
    assert r3.status_code == 200
    b3 = r3.json()
    assert hid in b3["trails"]
    assert len(b3["trails"][hid]) == 1  # only the new point
    assert hid not in b3.get("full", [])  # append, not a replacement
    assert b3["trails"][hid][0][0] == pytest.approx(28.5)

    # 4) A bumped epoch forces a full resend even with a cursor.
    main.state._bump_epoch(hid)
    r4 = client.get("/api/trails", params={"cur": cur})
    assert r4.status_code == 200
    b4 = r4.json()
    assert hid in b4["full"]
    assert len(b4["trails"][hid]) >= 4  # the whole current trail comes back

    # Leave the state tidy for other tests that may look at this heli.
    for d in (main.state.trails, main.state.trail_epoch, main.state.trail_track, main.state.last_contact):
        d.pop(hid, None)
