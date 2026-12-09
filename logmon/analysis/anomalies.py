"""Findings (spec section 5.3): robust, explainable anomaly detection.

Each Finding names its kind, severity, battery, time span, the value that
triggered it and the rule, so a user can check it on the chart.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

import numpy as np

from ..batteries import prefix, view_ids
from .battery import coulomb_soc, spread
from .energy import effective_gap
from .stats import mask_runs

SPIKE_MIN_DEV = {"v": 30.0, "i": 300.0, "t": 2.0}      # mV, mA, degC
EXPLAIN_STEP_MA = 100.0


@dataclass
class Finding:
    kind: str
    severity: str                 # "info" | "warn" | "high"
    battery: int | None
    start: float
    end: float
    value: float | None
    message: str
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def isolated(t, y, gap: float, threshold: float) -> np.ndarray:
    """Bool per sample: an isolated excursion. The sample differs from both
    neighbours by more than `threshold` in the same direction while the
    neighbours agree (within threshold / 2). A load pulse spanning several
    samples is therefore not an outlier."""
    t = np.asarray(t, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    out = np.zeros(y.size, dtype=bool)
    if y.size < 3:
        return out
    a, b, c = y[:-2], y[1:-1], y[2:]
    dt = np.diff(t)
    with np.errstate(invalid="ignore"):
        hit = ((dt[:-1] > 0) & (dt[:-1] <= gap) & (dt[1:] > 0) & (dt[1:] <= gap)
               & np.isfinite(a) & np.isfinite(b) & np.isfinite(c)
               & (np.abs(b - a) > threshold) & (np.abs(b - c) > threshold)
               & (np.abs(a - c) < threshold / 2) & (np.sign(b - a) == np.sign(b - c)))
    out[1:-1] = hit
    return out


def spikes(t, y, gap: float, battery: int, metric: str, name: str, unit: str,
           explain=None, severity: str = "warn") -> list[Finding]:
    """Isolated single-sample outliers. For voltage and temperature an
    isolated current step at the same sample explains the excursion."""
    t = np.asarray(t, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    hit = isolated(t, y, gap, SPIKE_MIN_DEV[metric])
    if explain is not None:
        hit &= ~isolated(t, explain, gap, EXPLAIN_STEP_MA)
    out = []
    for k in np.flatnonzero(hit)[:200]:
        ref = (y[k - 1] + y[k + 1]) / 2
        out.append(Finding("spike", severity, battery, float(t[k]), float(t[k]), float(y[k]),
                           f"{name} spike {y[k]:.1f} {unit} ({y[k] - ref:+.1f} {unit} from its neighbours)",
                           {"metric": metric, "neighbours": [float(y[k - 1]), float(y[k + 1])]}))
    return out


def jumps(t, y, gap: float, battery: int, metric: str, max_step: float, name: str, unit: str,
          other=None, other_max: float | None = None) -> list[Finding]:
    """Step between adjacent samples larger than max_step (optionally only
    when another signal stayed steady, e.g. voltage jump without a load step)."""
    t = np.asarray(t, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    if y.size < 2:
        return []
    dy = np.diff(y)
    ok = (np.diff(t) > 0) & (np.diff(t) <= gap) & np.isfinite(dy) & (np.abs(dy) > max_step)
    if other is not None:
        do = np.abs(np.diff(np.asarray(other, dtype=np.float64)))
        ok &= np.isfinite(do) & (do < other_max)
    return [Finding("jump", "warn", battery, float(t[k]), float(t[k + 1]), float(dy[k]),
                    f"{name} jumped {dy[k]:+.1f} {unit} between two samples",
                    {"metric": metric, "limit": max_step})
            for k in np.flatnonzero(ok)[:200]]


def stuck(t, y, i, gap: float, battery: int, metric: str, name: str, deadband: float,
          min_s: float = 1800.0) -> list[Finding]:
    """Value bit-identical for >= min_s while current flows (sensor frozen?)."""
    t = np.asarray(t, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    i = np.asarray(i, dtype=np.float64)
    if y.size < 2:
        return []
    same = np.zeros(y.size, dtype=bool)
    same[1:] = (y[1:] == y[:-1]) & np.isfinite(y[1:])
    same &= np.isfinite(i) & (np.abs(i) > 5 * deadband)
    return [Finding("stuck", "warn", battery, float(t[k0 - 1 if k0 else 0]), float(t[k1]),
                    float(y[k1]), f"{name} unchanged at {y[k1]:.2f} for {(t[k1] - t[k0]) / 60:.0f} min "
                    "while current flowed", {"metric": metric})
            for k0, k1 in mask_runs(t, same, gap, min_s)]


def flag_runs(t, flag, gap: float, battery: int | None, kind: str, severity: str, message: str,
              min_s: float = 0.0) -> list[Finding]:
    t = np.asarray(t, dtype=np.float64)
    f = np.asarray(flag)
    return [Finding(kind, severity, battery, float(t[k0]), float(t[k1]), None,
                    f"{message} for {t[k1] - t[k0]:.0f} s ({k1 - k0 + 1} samples)")
            for k0, k1 in mask_runs(t, f == 1, gap, min_s)]


def threshold_runs(t, y, gap: float, battery: int, mask, kind: str, severity: str, text: str,
                   min_s: float) -> list[Finding]:
    t = np.asarray(t, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    out = []
    for k0, k1 in mask_runs(t, mask, gap, min_s):
        seg = y[k0:k1 + 1]
        peak = float(seg[np.nanargmax(np.abs(seg))]) if np.isfinite(seg).any() else None
        out.append(Finding(kind, severity, battery, float(t[k0]), float(t[k1]), peak,
                           f"{text} (peak {peak:.1f}) for {t[k1] - t[k0]:.0f} s"))
    return out


def find_all(view, cfg, capacity_mah: float | None = None) -> list[Finding]:
    """All findings for a StoreView, most severe and newest first."""
    t = view.x
    if len(t) == 0:
        return []
    G = effective_gap(t, cfg.max_gap_s)
    cap = capacity_mah or cfg.reference_capacity_mah
    out: list[Finding] = []
    ids = view_ids(view)
    for b in ids:
        p = prefix(b)
        v, i, temp, soc = view.col(p + "v"), view.col(p + "i"), view.col(p + "t"), view.col(p + "soc")
        out += spikes(t, v, G, b, "v", f"B{b} voltage", "mV", explain=i)
        out += spikes(t, i, G, b, "i", f"B{b} current", "mA", severity="info")
        out += spikes(t, temp, G, b, "t", f"B{b} temperature", "°C", explain=i)
        out += jumps(t, soc, G, b, "soc", 2.0, f"B{b} SOC", "%")
        out += jumps(t, temp, G, b, "t", 3.0, f"B{b} temperature", "°C")
        out += jumps(t, v, G, b, "v", 150.0, f"B{b} voltage", "mV", other=i, other_max=100.0)
        out += stuck(t, v, i, G, b, "v", f"B{b} voltage", cfg.deadband_ma)
        out += stuck(t, temp, i, G, b, "t", f"B{b} temperature", cfg.deadband_ma)
        out += flag_runs(t, view.cols[p + "error"], G, b, "error_flag", "high", f"B{b} error flag set")
        out += flag_runs(t, view.cols[p + "cross_fault"], G, b, "cross_charge_fault", "high",
                         f"B{b} cross_charge_fault set")
        out += flag_runs(t, view.cols[p + "fet_off"], G, b, "charge_fet_forced_off", "warn",
                         f"B{b} charge FET forced off")
        charger_on = np.asarray(view.cols["charger"]) == 1
        blocked = (np.asarray(view.cols[p + "block"]) == 1) & charger_on
        out += flag_runs(t, blocked.astype(np.int8), G, b, "charge_blocked", "info",
                         f"B{b} block_charge while the charger is present", cfg.persistence_s)
        mism = ((np.asarray(view.cols[p + "charging"]) == 1) & (np.asarray(view.cols["charger"]) == 0)
                & np.isfinite(i) & (i < 0))
        out += flag_runs(t, mism.astype(np.int8), G, b, "charging_flag_mismatch", "info",
                         f"B{b} charging=1 with no charger and negative current "
                         "(raw flag; meaning unconfirmed)", cfg.persistence_s)
        pf = view.col(p + "polls_fail")
        if np.isfinite(pf).sum() > 1:
            d = np.diff(pf)
            for k in np.flatnonzero(np.isfinite(d) & (d > 0))[:50]:
                out.append(Finding("poll_failures", "warn", b, float(t[k]), float(t[k + 1]), float(d[k]),
                                   f"B{b} gauge poll failures rose by {d[k]:.0f}"))
        hot = np.isfinite(temp) & (temp >= cfg.temp_high_c)
        warm = np.isfinite(temp) & (temp >= cfg.temp_warn_c) & ~hot
        cold = np.isfinite(temp) & (temp <= cfg.temp_low_c)
        low = np.isfinite(soc) & (soc <= cfg.soc_low_pct)
        out += threshold_runs(t, temp, G, b, hot, "temp_high", "high",
                              f"B{b} temperature ≥ {cfg.temp_high_c:g} °C", 0.0)
        out += threshold_runs(t, temp, G, b, warm, "temp_warm", "warn",
                              f"B{b} temperature ≥ {cfg.temp_warn_c:g} °C", cfg.persistence_s)
        out += threshold_runs(t, temp, G, b, cold, "temp_low", "high",
                              f"B{b} temperature ≤ {cfg.temp_low_c:g} °C", 0.0)
        out += threshold_runs(t, soc, G, b, low, "soc_low", "warn",
                              f"B{b} SOC ≤ {cfg.soc_low_pct:g} %", cfg.persistence_s)
        cc = coulomb_soc(t, i, soc, cap, G)
        drift = np.abs(cc - soc)
        out += threshold_runs(t, cc - soc, G, b, np.isfinite(drift) & (drift > 5.0), "gauge_drift",
                              "info", f"B{b} coulomb-counted SOC differs from the gauge by > 5 points",
                              cfg.persistence_s)
    if ids == (1, 2):
        dv = view.col("b1_v") - view.col("b2_v")
        dsoc = view.col("b1_soc") - view.col("b2_soc")
    else:                                   # highest minus lowest battery at each sample
        dv = spread([view.col(prefix(b) + "v") for b in ids])
        dsoc = spread([view.col(prefix(b) + "soc") for b in ids])
    out += threshold_runs(t, dv, G, None, np.isfinite(dv) & (np.abs(dv) > cfg.balance_dv_mv),
                          "imbalance_v", "warn", f"|ΔV| between batteries > {cfg.balance_dv_mv:g} mV",
                          cfg.persistence_s)
    out += threshold_runs(t, dsoc, G, None, np.isfinite(dsoc) & (np.abs(dsoc) > cfg.balance_dsoc_pct),
                          "imbalance_soc", "warn",
                          f"|ΔSOC| between batteries > {cfg.balance_dsoc_pct:g} points", cfg.persistence_s)
    rank = {"high": 0, "warn": 1, "info": 2}
    out.sort(key=lambda f: (rank.get(f.severity, 3), -f.start))
    return out
