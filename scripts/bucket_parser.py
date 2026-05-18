"""Parse Polymarket temperature bucket labels into numeric ranges.

Buckets come in three shapes:
  - Single value:   "22°C"          -> (22, 22)
  - Range:          "76-77°F"       -> (76, 77)
  - Open lower:     "75°F or below" -> (-inf, 75)
  - Open upper:     "29°C or higher"-> (29, inf)

Tolerates ascii degree sign and stray whitespace.
"""
from __future__ import annotations

import math
import re

# Tolerant: degree symbol optional, 'or below'/'or lower'/'or under'/'or above'/'or higher'/'or more'
RANGE_RE = re.compile(
    r"^\s*(?P<lo>-?\d+)\s*-\s*(?P<hi>-?\d+)\s*°?\s*[FC]?\s*$",
    re.IGNORECASE,
)
SINGLE_RE = re.compile(r"^\s*(?P<v>-?\d+)\s*°?\s*[FC]?\s*$", re.IGNORECASE)
OR_BELOW_RE = re.compile(
    r"^\s*(?P<v>-?\d+)\s*°?\s*[FC]?\s*(or\s+(below|lower|under|less))\s*$",
    re.IGNORECASE,
)
OR_ABOVE_RE = re.compile(
    r"^\s*(?P<v>-?\d+)\s*°?\s*[FC]?\s*(or\s+(above|higher|more|over))\s*$",
    re.IGNORECASE,
)


def parse_bucket(label: str) -> tuple[float, float] | None:
    """Return (low, high) inclusive bounds for a bucket label, or None if unparseable.

    Open-ended buckets use -inf or inf as the open side.
    """
    if not label:
        return None
    s = label.strip()

    m = OR_BELOW_RE.match(s)
    if m:
        return (-math.inf, float(m.group("v")))

    m = OR_ABOVE_RE.match(s)
    if m:
        return (float(m.group("v")), math.inf)

    m = RANGE_RE.match(s)
    if m:
        return (float(m.group("lo")), float(m.group("hi")))

    m = SINGLE_RE.match(s)
    if m:
        v = float(m.group("v"))
        return (v, v)

    return None


def value_in_bucket(value: float, bucket: tuple[float, float]) -> bool:
    """Inclusive containment with integer rounding for daily-max/min temps.

    Polymarket markets resolve on observed integer temperature (rounded). For a
    single-value bucket '22°C', any reading that rounds to 22 lands in it.
    """
    rounded = round(value)
    lo, hi = bucket
    return lo <= rounded <= hi


if __name__ == "__main__":
    tests = [
        ("75°F or below", (-math.inf, 75)),
        ("76-77°F", (76, 77)),
        ("22°C", (22, 22)),
        ("29°C or higher", (29, math.inf)),
        ("21°C or below", (-math.inf, 21)),
        ("  82-83°F  ", (82, 83)),
    ]
    for label, expected in tests:
        got = parse_bucket(label)
        assert got == expected, f"{label!r} -> {got} (expected {expected})"
    print("bucket parser tests passed")
