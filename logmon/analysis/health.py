"""MCU health and data-quality analytics (spec section 5.4)."""
from __future__ import annotations

from collections import Counter

import numpy as np

from ..batteries import prefix, view_ids
from .energy import effective_gap
from .stats import describe


def _pct(mask_count: int, n: int):
    return 100.0 * mask_count / n if n else None


def mcu_stats(hview, activities: list[str] | None = None) -> dict:
    """Statistics of a HealthStore view."""
    n = len(hview)
    out = {"rows": n}
    if n == 0:
        return out
    for col in ("main_age_ms", "sample_age_ms", "watchdog_remaining_ms", "idle_cpu",
                "top_cpu", "stack_max_pct", "rssi", "flash_failures"):
        out[col] = describe(hview.col(col))
    idle = hview.col("idle_cpu")
    fin = np.isfinite(idle)
    out["idle_zero_pct"] = _pct(int((idle[fin] == 0).sum()), int(fin.sum()))
    reg = np.asarray(hview.cols["modem_registered"])
    out["registered_pct"] = _pct(int((reg == 1).sum()), int((reg >= 0).sum()))
    mq = np.asarray(hview.cols["mqtt_active"])
    out["mqtt_active_pct"] = _pct(int((mq == 1).sum()), int((mq >= 0).sum()))
    ff = hview.col("flash_failures")
    ff = ff[np.isfinite(ff)]
    out["flash_failures_delta"] = float(ff[-1] - ff[0]) if ff.size > 1 else None
    if activities:
        act = np.asarray(hview.cols["activity"])
        c = Counter(int(a) for a in act if a >= 0)
        out["activity_pct"] = {activities[k]: 100.0 * v / n for k, v in c.most_common()
                               if k < len(activities)}
    return out


def data_quality(counts: dict, view, cfg, dropped: int = 0) -> dict:
    """Completeness of sample capture and coverage of the plotted time."""
    committed = counts.get("committed", 0)
    missing = counts.get("missing_samples", 0)
    incomplete = counts.get("incomplete", 0)
    expected = committed + missing + incomplete
    out = {"committed": committed, "missing": missing, "incomplete": incomplete,
           "duplicates": counts.get("duplicates", 0), "rejected": counts.get("rejected", 0),
           "processing_errors": counts.get("processing_errors", 0),
           "host_dropped": counts.get("host_dropped", 0) + dropped,
           "completeness_pct": 100.0 * committed / expected if expected else None,
           "coverage_pct": None, "gap_limit_s": None, "span_s": None}
    t = view.x
    if len(t) >= 2:
        G = effective_gap(t, cfg.max_gap_s)
        d = np.diff(t)
        span = float(t[-1] - t[0])
        out["gap_limit_s"] = G
        out["span_s"] = span
        out["coverage_pct"] = 100.0 * float(d[(d > 0) & (d <= G)].sum()) / span if span > 0 else None
        out["spacing_s"] = describe(d[d > 0])
    for b in view_ids(view):
        pf = view.col(prefix(b) + "polls_fail")
        pf = pf[np.isfinite(pf)]
        out[f"b{b}_polls_fail_max"] = float(pf.max()) if pf.size else None
        valid = np.asarray(view.cols[f"b{b}_valid"])
        known = valid >= 0
        out[f"b{b}_valid_pct"] = _pct(int((valid == 1).sum()), int(known.sum()))
    return out
