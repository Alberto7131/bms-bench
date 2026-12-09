"""Unit tests for logmon.fmt formatting helpers."""
from __future__ import annotations

import math

import pytest

from logmon.fmt import NULL, dur, num, pct, rng, signed, uptime


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        # Missing / invalid / negative
        (None, NULL),
        (math.nan, NULL),
        (math.inf, NULL),
        (-math.inf, NULL),
        (True, NULL),
        ("10", NULL),
        (-5, "0 s"),
        (-0.1, "0 s"),
        (0, "0 s"),
        # Sub-10 s and 9.9 / 10 boundary
        (5, "5 s"),
        (5.4, "5.4 s"),
        (9.9, "9.9 s"),
        (9.94, "9.9 s"),
        (9.96, "10 s"),
        (10, "10 s"),
        (45, "45 s"),
        # 59.4 / 59.7 / 60 boundary
        (59.4, "59 s"),
        (59.7, "1 min"),
        (60, "1 min"),
        (12 * 60, "12 min"),
        # 3569 / 3599 / 3600 boundary
        (3569, "59 min"),
        (3599, "1 h 00 min"),
        (3600, "1 h 00 min"),
        (3 * 3600 + 5 * 60, "3 h 05 min"),
        # 47 h 59 min / 48 h boundary
        (47 * 3600 + 59 * 60, "47 h 59 min"),
        (47 * 3600 + 59 * 60 + 40, "2 d 0 h"),
        (48 * 3600, "2 d 0 h"),
        (52 * 3600, "2 d 4 h"),
    ],
)
def test_dur_boundaries_and_edge_cases(seconds, expected):
    assert dur(seconds) == expected


def test_num():
    assert num(42) == "42"
    assert num(3.14159, 2) == "3.14"
    assert num(None) == NULL
    assert num(math.nan) == NULL
    assert num(math.inf, null="N/A") == "N/A"
    assert num(False) == NULL


def test_signed():
    assert signed(5) == "+5"
    assert signed(-5) == "-5"
    assert signed(0) == "0"
    assert signed(0.0, 1) == "0.0"
    assert signed(0.04, 1) == "0.0"
    assert signed(-0.0) == "-0"
    assert signed(-0.0, 1) == "-0.0"
    assert signed(1.25, 2) == "+1.25"
    assert signed(-1.25, 2) == "-1.25"
    assert signed(None) == NULL
    assert signed(math.nan, null="—") == "—"


def test_pct():
    assert pct(50) == "50 %"
    assert pct(12.345, 1) == "12.3 %"
    assert pct(None) == NULL
    assert pct(math.nan) == NULL


def test_rng():
    assert rng(10, 20) == "10–20"
    assert rng(3.14, 4.2, nd=1, sep="..") == "3.1..4.2"
    assert rng(None, 20) == NULL
    assert rng(10, math.nan) == NULL
    assert rng(math.inf, 20, null="N/A") == "N/A"


def test_uptime():
    assert uptime(0) == "0:00:00"
    assert uptime(65) == "0:01:05"
    assert uptime(3661) == "1:01:01"
    assert uptime(100 * 3600 + 2 * 60 + 3) == "100:02:03"
    assert uptime(None) == NULL
    assert uptime(math.nan) == NULL
