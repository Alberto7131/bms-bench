"""Number, duration and time formatting shared by the CLI, GUI and reports."""
from __future__ import annotations

import math
from datetime import datetime

NULL = "—"


def is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def num(v, nd: int = 0, null: str = NULL) -> str:
    return f"{v:.{nd}f}" if is_num(v) else null


def signed(v, nd: int = 0, null: str = NULL) -> str:
    if not is_num(v):
        return null
    s = f"{v:.{nd}f}"
    return s if s.startswith("-") or float(s) == 0 else "+" + s


def pct(v, nd: int = 0, null: str = NULL) -> str:
    return f"{v:.{nd}f} %" if is_num(v) else null


def rng(lo, hi, nd: int = 0, sep: str = "–", null: str = NULL) -> str:
    if not (is_num(lo) and is_num(hi)):
        return null
    return f"{lo:.{nd}f}{sep}{hi:.{nd}f}"


def dur(seconds) -> str:
    """Human duration: 45 s, 12 min, 3 h 05 min, 2 d 4 h."""
    if not is_num(seconds):
        return NULL
    s = max(0.0, float(seconds))
    if round(s, 1) < 10:
        return f"{s:.0f} s" if s == int(s) else f"{s:.1f} s"
    total_sec = int(round(s))
    if total_sec < 60:
        return f"{total_sec} s"
    total_min = int(round(s / 60))
    if total_min < 60:
        return f"{total_min} min"
    h, m = divmod(total_min, 60)
    if h < 48:
        return f"{h} h {m:02d} min"
    d, hh = divmod(h, 24)
    return f"{d} d {hh} h"


def uptime(seconds) -> str:
    """Device uptime as h:mm:ss (hours unbounded)."""
    if not is_num(seconds):
        return NULL
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def when(x, mode: str, tz, seconds: bool = True) -> str:
    """Format an axis value: epoch seconds on the time axis, uptime otherwise."""
    if not is_num(x):
        return NULL
    if mode == "time":
        fmt = "%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M"
        return datetime.fromtimestamp(x, tz).strftime(fmt)
    return "up " + uptime(x)
