"""Battery numbering shared by every layer.

A battery is a positive integer n. Its sample-row keys start with ``b{n}_``
(``b3_vcell_mv``), its I2C device name is ``bat{n}`` and its store columns are
``b{n}_v`` and so on. There is no fixed count: the ids present in the data are
the batteries. Batteries 1 and 2 always have store columns, so code written
for the original two-battery rig keeps working on any session.
"""
from __future__ import annotations

import re

DEFAULT_IDS = (1, 2)          # always present in a SampleStore (old sessions, two-battery UI)
SOFT_LIMIT = 64               # above this: warn (charts and storage grow), never refuse

_KEY = re.compile(r"^b([1-9][0-9]*)_")
_DEVICE = re.compile(r"^bat([1-9][0-9]*)$")


def prefix(n: int) -> str:
    return f"b{int(n)}_"


def device_name(n: int) -> str:
    return f"bat{int(n)}"


def device_number(device) -> int | None:
    """'bat12' -> 12; anything else -> None."""
    m = _DEVICE.match(str(device or ""))
    return int(m.group(1)) if m else None


def key_number(key: str) -> int | None:
    """'b12_vcell_mv' -> 12; keys without a battery prefix -> None."""
    m = _KEY.match(key)
    return int(m.group(1)) if m else None


def ids_in_keys(keys) -> tuple[int, ...]:
    """Sorted battery ids that appear as key prefixes."""
    return tuple(sorted({n for n in map(key_number, keys) if n is not None}))


def label(n: int) -> str:
    return f"Battery {int(n)}"


# Colours 1 and 2 are the original pair; the rest are distinguishable on light and dark backgrounds.
_PALETTE = ("#1f6fe0", "#d9480f", "#7c3aed", "#0f766e", "#b45309", "#be185d",
            "#4d7c0f", "#0369a1", "#a21caf", "#15803d", "#c2410c", "#4338ca")


def colour(n: int) -> str:
    return _PALETTE[(int(n) - 1) % len(_PALETTE)]


def row_ids(row: dict) -> tuple[int, ...]:
    """Battery ids of a sample row: every battery a source fills sets ``b{n}_available``."""
    out = []
    for key in row:
        if key.endswith("_available") and key[:1] == "b":
            n = key[1:-10]
            if n.isdigit() and n[0] != "0":
                out.append(int(n))
    return tuple(sorted(out))


def view_ids(view) -> tuple[int, ...]:
    """Battery ids of a StoreView (or anything with .batteries); the original pair when unknown."""
    return tuple(getattr(view, "batteries", ()) or DEFAULT_IDS)
