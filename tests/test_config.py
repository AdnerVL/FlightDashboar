"""Fleet parsing, URL redaction, validation, and provider canonicalization."""
from __future__ import annotations

import json

import pytest

from app.config import (
    DEFAULT_GROUP,
    Settings,
    _dedup,
    _heli_from_entry,
    _make_heli,
    canonical_fallbacks,
    redact_url,
)

# --- redaction ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://h.ts.net/data/aircraft.json?token=abc", "https://h.ts.net/data/aircraft.json?<redacted>"),
        ("https://user:pw@h.ts.net/data.json", "https://h.ts.net/data.json"),
        ("http://10.0.0.5:8080/d.json", "http://10.0.0.5:8080/d.json"),
        ("", ""),
        ("not-a-url", "<no host>"),
    ],
)
def test_redact_url(raw: str, expected: str) -> None:
    assert redact_url(raw) == expected


def test_redacted_url_is_ascii_only() -> None:
    """It reaches the logging module, and a cp1252 Windows console raises
    UnicodeEncodeError on a non-ASCII character rather than printing it."""
    redact_url("https://h.ts.net/a.json?t=1").encode("ascii")


# --- fleet entries -----------------------------------------------------------


def test_bare_hex_token() -> None:
    heli = _make_heli("a1c5a4", "G")
    assert (heli.id, heli.hex, heli.callsigns) == ("A1C5A4", "a1c5a4", frozenset())


def test_tail_token_resolves_to_a_hex_and_matches_on_callsign() -> None:
    heli = _make_heli("n213lc", "G")
    assert (heli.id, heli.hex) == ("N213LC", "a1c5a4")
    assert "N213LC" in heli.callsigns


def test_explicit_hex_wins_over_the_computed_one(caplog: pytest.LogCaptureFixture) -> None:
    """A disagreement is flagged rather than silently followed — that mismatch is
    how you end up watching somebody else's aircraft."""
    heli = _heli_from_entry({"tail": "N213LC", "hex": "abcdef"}, "G")
    assert heli is not None and heli.hex == "abcdef"
    assert "computed" in caplog.text


def test_malformed_hex_is_ignored_and_falls_back_to_the_tail() -> None:
    heli = _heli_from_entry({"tail": "N213LC", "hex": "nothex"}, "G")
    assert heli is not None and heli.hex == "a1c5a4"


def test_entry_shapes_that_yield_nothing() -> None:
    assert _heli_from_entry("", "G") is None
    assert _heli_from_entry({}, "G") is None
    assert _heli_from_entry(42, "G") is None


def test_dedup_keeps_the_first_group_that_claims_an_aircraft() -> None:
    helis = _dedup([_make_heli("N213LC", "First"), _make_heli("N213LC", "Second")])
    assert [h.group for h in helis] == ["First"]


# --- fleet.json vs HELI_HEXES ------------------------------------------------


def write_fleet(tmp_path, payload, monkeypatch):
    path = tmp_path / "fleet.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr("app.config.FLEET_FILE", path)
    return path


def test_fleet_file_groups_in_file_order(tmp_path, monkeypatch) -> None:
    write_fleet(tmp_path, {"B": ["N213LC"], "A": ["N911AF"]}, monkeypatch)
    from app.config import _load_helis

    assert [h.group for h in _load_helis()] == ["B", "A"]


def test_an_empty_fleet_file_means_an_empty_fleet(tmp_path, monkeypatch) -> None:
    """Not a fallback to HELI_HEXES.

    The file existing is the operator's answer. Quietly reinstating whatever
    HELI_HEXES still held would put a fleet back on the map that had just been
    removed — and the old `or` did exactly that, because [] is falsy.
    """
    write_fleet(tmp_path, {}, monkeypatch)
    monkeypatch.setenv("HELI_HEXES", "N911AF,N213LC")
    from app.config import _load_helis

    assert _load_helis() == []


def test_a_missing_fleet_file_does_fall_back(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.config.FLEET_FILE", tmp_path / "absent.json")
    monkeypatch.setenv("HELI_HEXES", "N911AF")
    from app.config import _load_helis

    helis = _load_helis()
    assert [h.id for h in helis] == ["N911AF"]
    assert helis[0].group == DEFAULT_GROUP


def test_a_malformed_fleet_file_falls_back_rather_than_grounding_startup(tmp_path, monkeypatch) -> None:
    path = tmp_path / "fleet.json"
    path.write_text("{ this is not json", encoding="utf-8")
    monkeypatch.setattr("app.config.FLEET_FILE", path)
    monkeypatch.setenv("HELI_HEXES", "N911AF")
    from app.config import _load_helis

    assert [h.id for h in _load_helis()] == ["N911AF"]


# --- providers ---------------------------------------------------------------


def test_canonical_fallbacks_dedupes_and_preserves_order() -> None:
    assert canonical_fallbacks(["airplanes_live", "adsb_iq", "airplaneslive"]) == [
        "airplanes.live",
        "adsbiq",
    ]


def test_unknown_provider_is_dropped_not_fatal() -> None:
    assert canonical_fallbacks(["nope", "adsbiq"]) == ["adsbiq"]


# --- validation --------------------------------------------------------------


def test_a_valid_config_has_no_problems(cfg: Settings) -> None:
    assert cfg.problems() == []


@pytest.mark.parametrize(
    ("field", "value", "needle"),
    [
        ("feeder_url", "", "FEEDER_URL"),
        ("feeder_url", "ftp://h/x.json", "http(s)"),
        ("poll_interval", 0.0, "POLL_INTERVAL"),
        ("listen_port", 0, "LISTEN_PORT"),
        ("station_lat", 91.0, "STATION_LAT"),
    ],
)
def test_fatal_misconfigurations_are_reported(cfg: Settings, field: str, value, needle: str) -> None:
    from dataclasses import replace

    problems = replace(cfg, **{field: value}).problems()
    assert any(needle in p for p in problems), problems


def test_an_empty_roster_warns_but_does_not_block_startup(cfg: Settings) -> None:
    assert cfg.problems() == []
    assert any("No aircraft configured" in w for w in cfg.warnings())


def test_callsign_only_aircraft_are_called_out(cfg: Settings) -> None:
    """Most feeds do not broadcast a registration, so a hexless entry will
    silently never match — worth saying at startup rather than never."""
    from dataclasses import replace

    from app.config import TrackedHeli

    hexless = TrackedHeli(id="G-ABCD", hex=None, callsigns=frozenset({"G-ABCD"}), group="X")
    warnings = replace(cfg, helis=[hexless]).warnings()
    assert any("G-ABCD" in w and "callsign only" in w for w in warnings)


def test_feeder_auth_is_none_when_unset(cfg: Settings) -> None:
    from dataclasses import replace

    assert replace(cfg, feeder_user="", feeder_pass="").feeder_auth is None
    assert cfg.feeder_auth == ("u", "p")


def test_groups_preserve_config_order_and_slot_position(cfg: Settings) -> None:
    """Position within a group is the trail slot the UI hands out, so this order
    is as load-bearing as the flat list's was."""
    from dataclasses import replace

    helis = [
        _make_heli("N213LC", "Lake"),
        _make_heli("N911AF", "Marion"),
        _make_heli("N214LC", "Lake"),
    ]
    groups = replace(cfg, helis=helis).groups
    assert [g["name"] for g in groups] == ["Lake", "Marion"]
    assert groups[0]["ids"] == ["N213LC", "N214LC"]
