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
