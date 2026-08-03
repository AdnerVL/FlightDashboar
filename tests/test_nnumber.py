"""US N-number -> ICAO hex conversion.

This module is pure deterministic arithmetic over a closed input space, which is
unusually testable: rather than spot-checking a few conversions, the suite walks
every valid US N-number and asserts the properties the FAA scheme guarantees.
That is what makes a claim like "verified against the anchor N1 -> a00001" — which
the module's own docstring made with nothing to back it — actually checkable.
"""
from __future__ import annotations

import pytest

from app.nnumber import CHARSET, DIGITS, n_to_icao

# The US civil block. Every valid N-number maps into it and nothing else does.
BLOCK_START = 0xA00001
BLOCK_END = 0xADF7C7


def all_n_numbers():
    """Every N-number the FAA scheme can express: N + 1-5 chars.

    The shape is a digit, then up to three more digits, then an optional 1- or
    2-letter suffix (letters exclude I and O), with the final position allowing
    only a single letter or digit.
    """
    suffixes = [c for c in CHARSET] + [a + b for a in CHARSET for b in CHARSET]
    for d1 in "123456789":
        yield "N" + d1
        for s in suffixes:
            yield "N" + d1 + s
        for d2 in DIGITS:
            yield "N" + d1 + d2
            for s in suffixes:
                yield "N" + d1 + d2 + s
            for d3 in DIGITS:
                yield "N" + d1 + d2 + d3
                for s in suffixes:
                    yield "N" + d1 + d2 + d3 + s
                for d4 in DIGITS:
                    yield "N" + d1 + d2 + d3 + d4
                    for c in CHARSET:
                        yield "N" + d1 + d2 + d3 + d4 + c
                    for d5 in DIGITS:
                        yield "N" + d1 + d2 + d3 + d4 + d5


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ("N1", "a00001"),      # the scheme's anchor
        ("N1A", "a00002"),     # first 1-letter suffix
        ("N1AA", "a00003"),    # first 2-letter suffix
        ("N1ZZ", "a00259"),    # last suffix before the digit bucket: 1 + 600
        ("N10", "a0025a"),     # first of the N10 bucket, straight after N1ZZ
        ("n213lc", "a1c5a4"),  # lowercase input, and a real fleet aircraft
        ("N911AF", "ac9a68"),
    ],
)
def test_known_conversions(tail: str, expected: str) -> None:
    assert n_to_icao(tail) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "", "N", "12345", "G-ABCD",   # not a US N-number at all
        "N0", "N01234",               # cannot start with 0
        "N1I", "N1O",                 # I and O are excluded from the charset
        "N123456",                    # too long
        "N1AAA",                      # 3-letter suffix
        "N1A1",                       # digit after a letter suffix
    ],
)
def test_rejects_invalid(bad: str) -> None:
    assert n_to_icao(bad) is None


def test_whitespace_is_tolerated() -> None:
    assert n_to_icao("  N213LC  ") == n_to_icao("N213LC")


def test_mapping_is_injective_and_covers_the_block_exactly() -> None:
    """The strong property: a bijection onto a00001-adf7c7.

    Injectivity is the one that matters operationally — two aircraft colliding on
    one hex means the dashboard silently tracks the wrong helicopter. Exact
    coverage of the block is the corroborating half: if the arithmetic were off by
    a bucket anywhere, the image would spill past adf7c7 or fall short of it.
    """
    seen: set[str] = set()
    count = 0
    for tail in all_n_numbers():
        hexid = n_to_icao(tail)
        assert hexid is not None, f"valid N-number rejected: {tail}"
        assert hexid not in seen, f"collision on {hexid} at {tail}"
        seen.add(hexid)
        count += 1

    assert count == len(seen)
    assert count == BLOCK_END - BLOCK_START + 1 == 915399
    assert min(seen) == "a00001"
    assert max(seen) == "adf7c7"
    # Contiguous: no gaps, so every address in the block is somebody's.
    assert len({int(h, 16) for h in seen}) == count
    assert max(int(h, 16) for h in seen) - min(int(h, 16) for h in seen) + 1 == count


def test_output_is_always_lowercase_six_hex_digits() -> None:
    for tail in ("N1", "N99999", "N213LC", "N1ZZ"):
        hexid = n_to_icao(tail)
        assert hexid is not None
        assert len(hexid) == 6
        assert hexid == hexid.lower()
        assert int(hexid, 16) >= BLOCK_START
