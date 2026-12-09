"""Battery science (spec section 5.1): capacity, DC internal resistance,
rest/OCV relaxation, incremental capacity (dQ/dV), cycles and balance.

Every result carries the evidence it rests on (n, spans, fit quality) so the
UI can show "insufficient data" instead of a number when a gate fails.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .energy import cumulative_net_mah, split_area_vec
from .stats import describe, mask_runs, moving_average, ols


def segment_slices(seg) -> list[slice]:
    """Contiguous runs of equal segment id (seg is non-decreasing)."""
    seg = np.asarray(seg)
    if seg.size == 0:
        return []
    cut = np.flatnonzero(np.diff(seg)) + 1
    bounds = np.concatenate([[0], cut, [seg.size]])
    return [slice(int(a), int(b)) for a, b in zip(bounds[:-1], bounds[1:])]


# ---- capacity ------------------------------------------------------------------
@dataclass
class CapacityEstimate:
    t_start: float
    t_end: float
    capacity_mah: float
    stderr_mah: float
    r2: float
    dsoc: float
    n: int
    method: str = "regression"


def capacity_estimates(t, i, soc, gap: float, min_dsoc: float = 5.0,
                       min_points: int = 10) -> list[CapacityEstimate]:
    """Per gap-free segment with |dSOC| >= min_dsoc: OLS of coulomb-counted
    net charge Q on gauge SOC; capacity = 100 * slope."""
    t = np.asarray(t, dtype=np.float64)
    soc = np.asarray(soc, dtype=np.float64)
    q, seg = cumulative_net_mah(t, i, gap)
    out = []
    for sl in segment_slices(seg):
        m = np.isfinite(soc[sl])
        if m.sum() < min_points:
            continue
        sv = soc[sl][m]
        if sv.max() - sv.min() < min_dsoc:
            continue
        fit = ols(sv, q[sl][m])
        if fit is None or not fit.slope > 0:
            continue
        cap = 100.0 * fit.slope
        if not 0 < cap < 1e6:
            continue
        ts = t[sl][m]
        out.append(CapacityEstimate(float(ts[0]), float(ts[-1]), cap, 100.0 * fit.slope_stderr,
                                    fit.r2, float(sv.max() - sv.min()), fit.n))
    return out


def combined_capacity(estimates: list[CapacityEstimate]):
    """Inverse-variance weighted mean (capacity, stderr), or None."""
    if not estimates:
        return None
    se = np.array([max(e.stderr_mah, 1e-6) for e in estimates])
    c = np.array([e.capacity_mah for e in estimates])
    w = 1.0 / se ** 2
    return float((w * c).sum() / w.sum()), float(1.0 / np.sqrt(w.sum()))


def measured_capacity(t, i, soc, gap: float, min_span: float = 90.0):
    """Direct capacity from one discharge spanning >= min_span SOC points:
    discharged mAh between the SOC maximum and the later SOC minimum,
    scaled to 100 points. None when no such discharge exists."""
    t = np.asarray(t, dtype=np.float64)
    i = np.asarray(i, dtype=np.float64)
    soc = np.asarray(soc, dtype=np.float64)
    q, seg = cumulative_net_mah(t, i, gap)
    best = None
    for sl in segment_slices(seg):
        idx = np.arange(sl.start, sl.stop)[np.isfinite(soc[sl])]
        if idx.size < 3:
            continue
        k_hi = idx[int(np.argmax(soc[idx]))]
        after = idx[idx > k_hi]
        if after.size == 0:
            continue
        k_lo = after[int(np.argmin(soc[after]))]
        dsoc = soc[k_hi] - soc[k_lo]
        if dsoc < min_span:
            continue
        lo, hi = int(k_hi), int(k_lo)
        _, neg = split_area_vec(i[lo:hi], i[lo + 1:hi + 1], np.diff(t[lo:hi + 1]))
        dis = float(neg.sum() / 3600.0)
        cap = dis * 100.0 / dsoc
        if best is None or dsoc > best["dsoc"]:
            best = {"capacity_mah": cap, "discharged_mah": dis, "dsoc": float(dsoc),
                    "t_start": float(t[lo]), "t_end": float(t[hi]), "method": "measured"}
    return best


# ---- DC internal resistance ---------------------------------------------------------
@dataclass
class DcirResult:
    t: np.ndarray
    r_mohm: np.ndarray
    soc: np.ndarray
    temp: np.ndarray
    summary: dict | None
    by_soc: list = field(default_factory=list)       # (soc bin centre, median mOhm, n)


def dcir(t, v, i, gap: float, min_step_ma: float = 100.0, soc=None, temp=None,
         max_mohm: float = 2000.0) -> DcirResult:
    """R = dV/dI over adjacent samples with a current step >= min_step_ma
    ("2-s DCIR": ohmic plus fast polarisation at the 2 s sample period)."""
    t = np.asarray(t, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    i = np.asarray(i, dtype=np.float64)
    n = t.size
    soc = np.full(n, np.nan) if soc is None else np.asarray(soc, dtype=np.float64)
    temp = np.full(n, np.nan) if temp is None else np.asarray(temp, dtype=np.float64)
    if n < 2:
        z = np.zeros(0)
        return DcirResult(z, z, z, z, None)
    dt, dv, di = np.diff(t), np.diff(v), np.diff(i)
    ok = (dt > 0) & (dt <= gap) & np.isfinite(dv) & np.isfinite(di) & (np.abs(di) >= min_step_ma)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = dv / di * 1000.0
    ok &= np.isfinite(r) & (r > 0) & (r < max_mohm)
    tm = (t[:-1] + t[1:])[ok] / 2
    rs = r[ok]
    sm = ((soc[:-1] + soc[1:]) / 2)[ok]
    tp = ((temp[:-1] + temp[1:]) / 2)[ok]
    by = []
    for lo in range(0, 100, 10):
        m = (sm >= lo) & (sm < lo + 10 if lo < 90 else sm <= 100)
        if m.sum() >= 3:
            by.append((lo + 5.0, float(np.median(rs[m])), int(m.sum())))
    return DcirResult(tm, rs, sm, tp, describe(rs), by)


# ---- rest, relaxation, OCV ---------------------------------------------------------
@dataclass
class RelaxFit:
    v_inf: float
    amp: float
    tau_s: float
    rmse_mv: float
    ok: bool
    ocv_mv: float
    method: str


TAU_GRID = np.logspace(np.log10(5.0), np.log10(3600.0), 40)


def relaxation_fit(t, v, max_rmse_mv: float = 2.0) -> RelaxFit | None:
    """Fit V(t) = V_inf - A exp(-(t - t0) / tau) by a tau grid plus linear
    least squares. OCV = V_inf when the fit is good, else the mean of the
    last 60 s."""
    t = np.asarray(t, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    m = np.isfinite(t) & np.isfinite(v)
    t, v = t[m], v[m]
    if t.size < 6:
        return None
    s = t - t[0]
    duration = s[-1]
    best = None
    for tau in TAU_GRID:
        X = np.column_stack([np.ones_like(s), np.exp(-s / tau)])
        coef, *_ = np.linalg.lstsq(X, v, rcond=None)
        sse = float(((X @ coef - v) ** 2).sum())
        if best is None or sse < best[0]:
            best = (sse, float(tau), float(coef[0]), float(-coef[1]))
    sse, tau, v_inf, amp = best
    rmse = (sse / t.size) ** 0.5
    ok = rmse <= max_rmse_mv and tau <= 3 * max(duration, 1.0)
    tail = v[t >= t[-1] - 60.0]
    ocv = v_inf if ok else float(tail.mean())
    return RelaxFit(v_inf, amp, tau, rmse, ok, ocv, "relaxation fit" if ok else "last-minute mean")


def rest_periods(t, i, deadband: float, min_rest_s: float, gap: float) -> list[tuple[int, int]]:
    t = np.asarray(t, dtype=np.float64)
    i = np.asarray(i, dtype=np.float64)
    return mask_runs(t, np.isfinite(i) & (np.abs(i) <= deadband), gap, min_rest_s)


def ocv_points(t, v, i, soc, temp, deadband: float, min_rest_s: float, gap: float) -> list[dict]:
    """One OCV estimate per rest period, with the SOC and temperature at its end."""
    t = np.asarray(t, dtype=np.float64)
    out = []
    for k0, k1 in rest_periods(t, i, deadband, min_rest_s, gap):
        sl = slice(k0, k1 + 1)
        fit = relaxation_fit(t[sl], np.asarray(v, dtype=np.float64)[sl])
        if fit is None:
            continue
        socs = np.asarray(soc, dtype=np.float64)[sl]
        temps = np.asarray(temp, dtype=np.float64)[sl]
        fs, ft = socs[np.isfinite(socs)], temps[np.isfinite(temps)]
        out.append({"t_start": float(t[k0]), "t_end": float(t[k1]),
                    "duration_s": float(t[k1] - t[k0]), "ocv_mv": fit.ocv_mv,
                    "soc": float(fs[-1]) if fs.size else None,
                    "temp_c": float(ft.mean()) if ft.size else None,
                    "tau_s": fit.tau_s, "rmse_mv": fit.rmse_mv, "method": fit.method})
    return out


# ---- incremental capacity (dQ/dV) ------------------------------------------------------
@dataclass
class IcaCurve:
    t_start: float
    t_end: float
    q_total_mah: float
    v_centers: np.ndarray       # mV
    dqdv: np.ndarray            # mAh per V
    vq_v: np.ndarray            # discharge curve: smoothed V (mV) ...
    vq_q: np.ndarray            # ... against discharged mAh


def ica(t, v, i, gap: float, deadband: float, dv_mv: float = 5.0,
        min_duration_s: float = 1800.0, smooth_n: int = 31, max_cv: float = 0.10) -> list[IcaCurve]:
    """dQ/dV per continuous, steady discharge: each interval's discharged
    charge is assigned to the voltage bin of its smoothed midpoint
    (mass-conserving), then a 3-bin moving average. Incremental capacity is
    only meaningful at near-constant current, so a discharge whose current
    varies by more than max_cv (std / |mean|) is skipped."""
    t = np.asarray(t, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    i = np.asarray(i, dtype=np.float64)
    out = []
    mask = np.isfinite(i) & np.isfinite(v) & (i < -deadband)
    for k0, k1 in mask_runs(t, mask, gap, min_duration_s):
        sl = slice(k0, k1 + 1)
        tt, vv, ii = t[sl], v[sl], i[sl]
        if np.std(ii) > max_cv * abs(np.mean(ii)):
            continue
        vs = moving_average(vv, smooth_n)
        _, neg = split_area_vec(ii[:-1], ii[1:], np.diff(tt))
        dq = neg / 3600.0
        vm = (vs[:-1] + vs[1:]) / 2
        b = np.floor(vm / dv_mv).astype(np.int64)
        b0 = int(b.min())
        mass = np.bincount(b - b0, weights=dq)
        centers = (np.arange(mass.size) + b0 + 0.5) * dv_mv
        dqdv = moving_average(mass / (dv_mv / 1000.0), 3)
        q = np.concatenate([[0.0], np.cumsum(dq)])
        step = max(1, q.size // 400)
        out.append(IcaCurve(float(tt[0]), float(tt[-1]), float(dq.sum()), centers, dqdv,
                            vs[::step], q[::step]))
    return out


# ---- cycles ---------------------------------------------------------------------------------
def soc_reversals(soc, hysteresis: float = 2.0) -> list[float]:
    """Turning points of SOC, ignoring wiggles smaller than the hysteresis."""
    x = np.asarray(soc, dtype=np.float64)
    x = x[np.isfinite(x)]
    if x.size == 0:
        return []
    pts = [float(x[0])]
    direction, ext = 0, float(x[0])
    for val in x[1:]:
        val = float(val)
        if direction == 0:
            if val >= pts[0] + hysteresis:
                direction, ext = 1, val
            elif val <= pts[0] - hysteresis:
                direction, ext = -1, val
        elif direction == 1:
            if val > ext:
                ext = val
            elif val <= ext - hysteresis:
                pts.append(ext)
                direction, ext = -1, val
        else:
            if val < ext:
                ext = val
            elif val >= ext + hysteresis:
                pts.append(ext)
                direction, ext = 1, val
    if direction != 0:
        pts.append(ext)
    return pts


def cycle_summary(soc, discharged_mah: float, reference_mah: float,
                  hysteresis: float = 2.0, gauge_cycles=None) -> dict:
    pts = soc_reversals(soc, hysteresis)
    depths = np.abs(np.diff(pts)) if len(pts) > 1 else np.zeros(0)
    hist, edges = np.histogram(depths, bins=np.arange(0, 110, 10))
    gc = np.asarray(gauge_cycles, dtype=np.float64) if gauge_cycles is not None else np.zeros(0)
    gc = gc[np.isfinite(gc)]
    return {"half_cycles": int(depths.size), "efc_soc": float(depths.sum() / 200.0),
            "efc_charge": float(discharged_mah / reference_mah) if reference_mah > 0 else None,
            "gauge_cycles_delta": float(gc[-1] - gc[0]) if gc.size > 1 else None,
            "dod_hist": hist.tolist(), "dod_edges": edges.tolist(),
            "reversals": pts}


# ---- balance between batteries -----------------------------------------------------------
def spread(series) -> np.ndarray:
    """Per sample: highest minus lowest value over the series (NaN where fewer than two are finite)."""
    a = np.vstack([np.asarray(s, dtype=np.float64) for s in series])
    ok = np.isfinite(a)
    hi = np.where(ok, a, -np.inf).max(axis=0)
    lo = np.where(ok, a, np.inf).min(axis=0)
    return np.where(ok.sum(axis=0) >= 2, hi - lo, np.nan)


def balance_n(vs, socs, currents, deadband: float) -> dict:
    """Balance across any number of batteries: spreads (highest - lowest) of voltage
    and SOC, combined current, and each battery's share of it ({id: describe})."""
    tot = np.nansum(np.vstack([np.asarray(i, dtype=np.float64) for i in currents.values()]), axis=0)
    every = np.all(np.isfinite(np.vstack([np.asarray(i, dtype=np.float64) for i in currents.values()])), axis=0)
    tot = np.where(every, tot, np.nan)
    share_ok = np.isfinite(tot) & (np.abs(tot) > 2 * deadband)
    shares = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for b, i in currents.items():
            shares[b] = describe(np.where(share_ok, np.asarray(i, dtype=np.float64) / tot, np.nan))
    return {"dv_mv": describe(spread(vs)), "dsoc_pct": describe(spread(socs)),
            "share": shares, "combined_ma": describe(tot), "batteries": len(currents)}


def balance(v1, v2, soc1, soc2, i1, i2, deadband: float) -> dict:
    v1, v2, soc1, soc2, i1, i2 = (np.asarray(a, dtype=np.float64) for a in (v1, v2, soc1, soc2, i1, i2))
    tot = i1 + i2
    share_ok = np.isfinite(tot) & (np.abs(tot) > 2 * deadband)
    with np.errstate(divide="ignore", invalid="ignore"):
        share = np.where(share_ok, i1 / tot, np.nan)
    return {"dv_mv": describe(v1 - v2), "dsoc_pct": describe(soc1 - soc2),
            "share_b1": describe(share), "combined_ma": describe(tot)}


def coulomb_soc(t, i, soc, capacity_mah: float, gap: float) -> np.ndarray:
    """SOC predicted by coulomb counting within each gap-free segment,
    anchored at the segment's first gauge SOC (NaN where no anchor)."""
    soc = np.asarray(soc, dtype=np.float64)
    q, seg = cumulative_net_mah(t, i, gap)
    out = np.full(soc.size, np.nan)
    for sl in segment_slices(seg):
        anchors = np.flatnonzero(np.isfinite(soc[sl]))
        if anchors.size == 0:
            continue
        a = sl.start + int(anchors[0])
        out[a:sl.stop] = soc[a] + 100.0 * (q[a:sl.stop] - q[a]) / capacity_mah
    return out
