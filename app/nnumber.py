"""US N-number (tail number) <-> ICAO 24-bit Mode-S address conversion.

US civil registrations map deterministically to the ICAO hex range
A00000-ADF7C7. Helicopters are tracked by hex (always broadcast), so we
convert the tail numbers operators actually know into the hex the feed uses.

Verified against the FAA scheme anchor N1 -> a00001.
"""
from __future__ import annotations

CHARSET = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # 24 letters, excludes I and O
DIGITS = "0123456789"

# Subtree sizes for each digit position (see FAA/ICAO US allocation scheme).
BUCKET1 = 101711  # after digit 1
BUCKET2 = 10111   # after digit 2
BUCKET3 = 951     # after digit 3
BUCKET4 = 35      # after digit 4
LETTERS = 600     # count of 1- or 2-letter suffixes at a level with >=2 slots


def _suffix_index(s: str) -> int:
    """Offset (1..600) of a 1- or 2-letter suffix within a bucket."""
    i0 = CHARSET.index(s[0])
    if len(s) == 1:
        return i0 * 25 + 1
    return i0 * 25 + CHARSET.index(s[1]) + 2


def _fmt(icao: int) -> str:
    return format(icao + 0xA00000, "x").rjust(6, "0")


def _valid_suffix(s: str) -> bool:
    return 1 <= len(s) <= 2 and all(ch in CHARSET for ch in s)


def n_to_icao(tail: str) -> str | None:
    """Convert a US tail number (e.g. 'N12345') to a lowercase ICAO hex.

    Returns None if the input is not a valid US N-number.
    """
    if not tail:
        return None
    t = tail.strip().upper()
    if len(t) < 2 or t[0] != "N":
        return None
    d = t[1:]
    if len(d) > 5 or d[0] not in "123456789":
        return None

    icao = (int(d[0]) - 1) * BUCKET1 + 1

    # Position 2
    if len(d) >= 2:
        c = d[1]
        if c in CHARSET:
            return _fmt(icao + _suffix_index(d[1:])) if _valid_suffix(d[1:]) else None
        if c not in DIGITS:
            return None
        icao += LETTERS + int(c) * BUCKET2 + 1
    else:
        return _fmt(icao)

    # Position 3
    if len(d) >= 3:
        c = d[2]
        if c in CHARSET:
            return _fmt(icao + _suffix_index(d[2:])) if _valid_suffix(d[2:]) else None
        if c not in DIGITS:
            return None
        icao += LETTERS + int(c) * BUCKET3 + 1
    else:
        return _fmt(icao)

    # Position 4
    if len(d) >= 4:
        c = d[3]
        if c in CHARSET:
            return _fmt(icao + _suffix_index(d[3:])) if _valid_suffix(d[3:]) else None
        if c not in DIGITS:
            return None
        icao += LETTERS + int(c) * BUCKET4 + 1
    else:
        return _fmt(icao)

    # Position 5 (last slot: single letter or single digit only)
    if len(d) >= 5:
        c = d[4]
        if c in CHARSET:
            return _fmt(icao + 1 + CHARSET.index(c))
        if c not in DIGITS:
            return None
        return _fmt(icao + 25 + int(c))

    return _fmt(icao)
