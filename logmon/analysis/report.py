"""Whole-run analysis bundle and its renderers (text, JSON, HTML)."""
from __future__ import annotations

import dataclasses
import json
from collections import Counter
from datetime import datetime
from html import escape

import numpy as np

from .. import __version__
from ..batteries import colour, label, prefix, view_ids
from ..fmt import dur, num, signed, when
from . import battery as bat
from .anomalies import find_all
from .energy import effective_gap
from .events import all_events
from .health import data_quality, mcu_stats
from .predict import choose_capacity, eta, soh_trend, thermal_eta, voltage_cutoff_eta
from .summary import range_summary
from .svgchart import line_chart



def analyze_battery(view, b: int, cfg, now: float, gap: float) -> dict:
    """Battery science and predictions for one battery over a StoreView."""
    p = f"b{b}_"
    t = view.x
    v, i, soc, temp = view.col(p + "v"), view.col(p + "i"), view.col(p + "soc"), view.col(p + "t")
    est = bat.capacity_estimates(t, i, soc, gap)
    comb = bat.combined_capacity(est)
    cap, cap_src = choose_capacity(est, cfg.reference_capacity_mah)
    fin_soc = soc[np.isfinite(soc)]
    soc_now = float(fin_soc[-1]) if fin_soc.size else None
    dc = bat.dcir(t, v, i, gap, cfg.dcir_min_step_ma, soc, temp)
    e = eta(t, i, soc_now, now, gap, cfg.deadband_ma, cap, cap_src)
    vct = voltage_cutoff_eta(t, v, now, cfg.cutoff_mv)
    th = thermal_eta(t, temp, now, cfg.temp_high_c)
    summ = range_summary(view, b, float(t[0]), float(t[-1]) + 1e-6, cfg, gap) if len(t) else None
    return {
        "battery": b, "summary": summ,
        "capacity": {"estimates": est, "combined": comb, "used_mah": cap, "source": cap_src,
                     "measured": bat.measured_capacity(t, i, soc, gap),
                     "soh": soh_trend(est, cfg.reference_capacity_mah)},
        "dcir": {"summary": dc.summary, "by_soc": dc.by_soc, "n": int(dc.r_mohm.size)},
        "ocv": bat.ocv_points(t, v, i, soc, temp, cfg.deadband_ma, cfg.rest_min_s, gap),
        "cycles": bat.cycle_summary(soc, summ["discharged_mah"] if summ else 0.0,
                                    cfg.reference_capacity_mah, gauge_cycles=view.col(p + "cycles")),
        "eta": e, "eta_text": e.text() if e else None,
        "voltage_eta": vct, "thermal_eta": th,
    }


def science(view, cfg, gap: float, max_points: int = 1500) -> dict:
    """Arrays for the battery-science charts, per battery: discharge curves and
    dQ/dV, DCIR points, coulomb-counted vs gauge SOC (downsampled)."""
    out = {}
    t = view.x
    step = max(1, len(t) // max_points)
    for b in view_ids(view):
        p = prefix(b)
        v, i, soc, temp = view.col(p + "v"), view.col(p + "i"), view.col(p + "soc"), view.col(p + "t")
        est = bat.capacity_estimates(t, i, soc, gap)
        cap, _src = choose_capacity(est, cfg.reference_capacity_mah)
        cc = bat.coulomb_soc(t, i, soc, cap, gap)
        out[b] = {"ica": bat.ica(t, v, i, gap, cfg.deadband_ma, cfg.ica_dv_mv),
                  "dcir": bat.dcir(t, v, i, gap, cfg.dcir_min_step_ma, soc, temp),
                  "coulomb": (t[::step], cc[::step], soc[::step]),
                  "ocv": bat.ocv_points(t, v, i, soc, temp, cfg.deadband_ma, cfg.rest_min_s, gap),
                  "cycles": bat.cycle_summary(soc, 0.0, cfg.reference_capacity_mah)}
    return out


def build_report(engine, cfg, mode: str = "auto", now: float | None = None) -> dict:
    view = engine.series.view(mode)
    hview = engine.health_store.view(mode)
    t = view.x
    gap = effective_gap(t, cfg.max_gap_s)
    now = float(t[-1]) if now is None and len(t) else (now or 0.0)
    snap = engine.snapshot()
    rep = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": __version__, "axis_mode": view.mode, "tz": cfg.tz,
        "run_dir": str(engine.sink.dir) if engine.sink else None,
        "span": {"first": float(t[0]) if len(t) else None, "last": float(t[-1]) if len(t) else None,
                 "duration_s": float(t[-1] - t[0]) if len(t) > 1 else 0.0, "samples": len(t),
                 "skipped": view.skipped},
        "gap_limit_s": gap,
        "quality": data_quality(snap["counts"], view, cfg),
        "batteries": {}, "balance": None, "events": [], "findings": [],
        "findings_by_kind": {}, "mcu": mcu_stats(hview, engine.health_store.activities),
        "incidents_by_type": dict(Counter(i["type"] for i in snap["incidents"])),
        "crashes": [], "engine_report": engine.report(),
    }
    if len(t):
        ids = view_ids(view)
        for b in ids:
            rep["batteries"][b] = analyze_battery(view, b, cfg, now, gap)
        if ids == (1, 2):
            rep["balance"] = bat.balance(view.col("b1_v"), view.col("b2_v"), view.col("b1_soc"),
                                         view.col("b2_soc"), view.col("b1_i"), view.col("b2_i"),
                                         cfg.deadband_ma)
        else:
            rep["balance"] = bat.balance_n([view.col(prefix(b) + "v") for b in ids],
                                           [view.col(prefix(b) + "soc") for b in ids],
                                           {b: view.col(prefix(b) + "i") for b in ids}, cfg.deadband_ma)
        rep["events"] = all_events(view, cfg, gap=gap)[:200]
        cap = rep["batteries"][ids[0]]["capacity"]["used_mah"]
        fnd = find_all(view, cfg, cap)
        rep["findings"] = fnd[:300]
        rep["findings_by_kind"] = dict(Counter(f.kind for f in fnd))
    with engine.lock:
        crashes = list(engine.crashes.values())
    for c in crashes:
        a = engine.analyze_crash(c)
        e = a["evidence"]
        rep["crashes"].append({"boot_id": c["boot_id"], "reason": e["fatal_reason"],
                               "reason_text": e["fatal_reason_text"], "thread": e["fatal_thread"],
                               "pc": e["pc_raw"], "lr": e["lr_raw"],
                               "open_ops": e["open_flow_operations"], "inference": a["inference"],
                               "symbols": a["symbols"]})
    return rep


# ---- renderers -------------------------------------------------------------------
def _default(o):
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    return str(o)


def render_json(rep: dict) -> str:
    """Strict JSON (NaN and infinity become null)."""
    return json.dumps(_scrub(rep), default=_default, indent=1, ensure_ascii=False, allow_nan=False)


def _scrub(o):
    """Replace NaN/inf with None so the JSON is strict."""
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        o = dataclasses.asdict(o)
    if isinstance(o, dict):
        return {str(k): _scrub(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_scrub(v) for v in o]
    if isinstance(o, np.ndarray):
        return _scrub(o.tolist())
    if isinstance(o, (float, np.floating)):
        return float(o) if np.isfinite(o) else None
    if isinstance(o, np.integer):
        return int(o)
    return o


def _bat_lines(b: int, a: dict) -> list[str]:
    s = a["summary"] or {}
    cap = a["capacity"]
    L = [f"Battery {b}"]
    if s:
        L.append(f"  charge     +{num(s['charged_mah'], 1)} / -{num(s['discharged_mah'], 1)} mAh "
                 f"(net {signed(s['net_mah'], 1)}), {num(s['wh_in'], 3)} Wh in / "
                 f"{num(s['wh_out'], 3)} Wh out, coverage {num(s['coverage_pct'], 1)} %")
        v, i, tt = s.get("v") or {}, s.get("i") or {}, s.get("t") or {}
        L.append(f"  voltage    {num(v.get('min'))}..{num(v.get('max'))} mV · current "
                 f"{num(i.get('min'))}..{num(i.get('max'))} mA · temp {num(tt.get('min'), 1)}.."
                 f"{num(tt.get('max'), 1)} °C")
    comb = cap["combined"]
    L.append("  capacity   " + (f"{num(comb[0])} ± {num(comb[1])} mAh from {len(cap['estimates'])} "
                                 f"segment(s)" if comb else "insufficient data (needs ≥ 5 SOC points of change)")
             + (f"; measured {num(cap['measured']['capacity_mah'])} mAh" if cap["measured"] else ""))
    d = a["dcir"]["summary"]
    L.append("  DCIR (2 s) " + (f"median {num(d['p50'], 1)} mΩ (p5–p95 {num(d['p05'], 1)}–"
                                f"{num(d['p95'], 1)}, n={d['n']})" if d else "insufficient data"))
    L.append(f"  OCV points {len(a['ocv'])} · cycles EFC {num(a['cycles']['efc_soc'], 2)} (SOC) / "
             f"{num(a['cycles']['efc_charge'], 2)} (charge)")
    L.append("  ETA        " + (a["eta_text"] or "insufficient data"))
    return L


def render_text(rep: dict) -> str:
    L = [f"=== logmon analysis {rep['version']} · {rep['generated_at']} ===",
         f"axis {rep['axis_mode']} · span {dur(rep['span']['duration_s'])} · samples "
         f"{rep['span']['samples']} · gap limit {num(rep['gap_limit_s'], 1)} s"]
    q = rep["quality"]
    L.append(f"quality    completeness {num(q['completeness_pct'], 2)} % · coverage "
             f"{num(q['coverage_pct'], 2)} % · missing {q['missing']} · incomplete {q['incomplete']} · "
             f"rejected {q['rejected']}")
    for b, a in rep["batteries"].items():
        L += _bat_lines(b, a)
    if rep["findings_by_kind"]:
        L.append("findings   " + ", ".join(f"{k}={v}" for k, v in sorted(rep["findings_by_kind"].items())))
    for c in rep["crashes"]:
        L.append(f"crash {c['boot_id']}: {c['reason_text']} in {c['thread']} (PC {c['pc']})")
    L.append("")
    L.append(rep["engine_report"])
    return "\n".join(L)


CSS = """
:root{--bg:#eef2f7;--panel:#fff;--line:#d3dce8;--text:#142033;--muted:#52627a;--grid:rgba(60,80,110,.14)}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 "Segoe UI",system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:8px 0}h2{font-size:16px;margin:18px 0 8px}
section{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:600}.muted{color:var(--muted)}.high{color:#b91c1c}.warn{color:#92400e}
svg .grid{stroke:var(--grid)}svg .frame{fill:none;stroke:var(--line)}svg .zero{stroke:#66768e;stroke-width:1.2}
svg .tick{fill:#52627a;font-size:11px}svg .ct{fill:#142033;font-size:12px;font-weight:600}svg .lg{font-size:12px;font-weight:600}
pre{white-space:pre-wrap;font:12px Consolas,monospace}
"""


def render_html(rep: dict, view, cfg, tz) -> str:
    mode = rep["axis_mode"]

    def xf(x, span):
        if mode == "time":
            fmt = "%d %b %H:%M" if span > 129600 else "%H:%M"
            return datetime.fromtimestamp(x, tz).strftime(fmt)
        return f"{int(x) // 3600}:{int(x) % 3600 // 60:02d}"
    off = (lambda t: tz.utcoffset(datetime.fromtimestamp(t, tz)).total_seconds()) if mode == "time" else None
    charts = []
    for key, title, zero in (("v", "Voltage mV", False), ("soc", "State of charge %", False),
                             ("i", "Current mA (positive = charging)", True), ("t", "Temperature °C", False)):
        series = [(label(b), colour(b), view.x, view.col(f"{prefix(b)}{key}")) for b in view_ids(view)]
        charts.append(line_chart(series, title, xf, max_gap_s=rep["gap_limit_s"], offset_at=off,
                                 zero_line=zero))
    rows = []
    for b, a in rep["batteries"].items():
        s = a["summary"] or {}
        rows.append(f"<tr><td style='color:{colour(b)}'>■ {label(b)}</td><td>{num(s.get('charged_mah'), 1)}</td>"
                    f"<td>{num(s.get('discharged_mah'), 1)}</td><td>{signed(s.get('net_mah'), 1)}</td>"
                    f"<td>{num(s.get('wh_in'), 3)}</td><td>{num(s.get('wh_out'), 3)}</td>"
                    f"<td>{num(s.get('coverage_pct'), 1)} %</td><td>{escape(a['eta_text'] or '—')}</td></tr>")
    fnd = "".join(f"<tr class='{f.severity}'><td>{escape(when(f.start, mode, tz))}</td><td>{f.severity}</td>"
                  f"<td>{escape(f.kind)}</td><td>{escape(f.message)}</td></tr>" for f in rep["findings"][:100])
    evs = "".join(f"<tr><td>{escape(when(e.start, mode, tz))}</td><td>{escape(e.icon + ' ' + e.label)}</td>"
                  f"<td>{'Battery ' + str(e.battery) if e.battery else 'Device'}</td>"
                  f"<td>{num(e.mah, 1) if e.mah is not None else ''}</td></tr>" for e in rep["events"][:100])
    q = rep["quality"]
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>logmon report</title>
<style>{CSS}</style></head><body><main>
<h1>logmon analysis report</h1>
<p class="muted">Generated {escape(rep['generated_at'])} · logmon {escape(rep['version'])} · axis {mode}
 · span {escape(dur(rep['span']['duration_s']))} · {rep['span']['samples']} samples · time zone {escape(rep['tz'])}</p>
<section><h2>Data quality</h2><p>Completeness {num(q['completeness_pct'], 2)} % · coverage {num(q['coverage_pct'], 2)} %
 · missing {q['missing']} · incomplete {q['incomplete']} · rejected {q['rejected']} · gap limit {num(rep['gap_limit_s'], 1)} s</p></section>
<section><h2>History</h2>{''.join(charts)}</section>
<section><h2>Charge, energy and prediction</h2><table><tr><th>Battery</th><th>Charged mAh</th><th>Discharged mAh</th>
<th>Net mAh</th><th>Wh in</th><th>Wh out</th><th>Coverage</th><th>Time to empty / full</th></tr>{''.join(rows)}</table>
<p class="muted">Gaps are never bridged. Charge and energy are integrated per interval and split at the zero crossing.</p></section>
<section><h2>Findings</h2><table><tr><th>Time</th><th>Severity</th><th>Kind</th><th>Detail</th></tr>{fnd or '<tr><td colspan=4>None</td></tr>'}</table></section>
<section><h2>Operating events</h2><table><tr><th>Start</th><th>Event</th><th>Battery</th><th>mAh</th></tr>{evs or '<tr><td colspan=4>None</td></tr>'}</table></section>
<section><h2>Engine report</h2><pre>{escape(rep['engine_report'])}</pre></section>
</main></body></html>"""
