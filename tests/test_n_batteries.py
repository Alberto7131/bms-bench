"""Phase 1: the core handles any number of batteries (1, 3, 20), and two-battery
behaviour is unchanged."""
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from logmon import batteries
from logmon.analysis import battery as bat
from logmon.analysis import report as rpt
from logmon.analysis.events import _state, cross_events, cross_events_n
from logmon.config import Config
from logmon.engine import Engine
from logmon.store import SampleStore

T0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)


def gauge_row(n: int, k: int, current_a: float) -> dict:
    """A MAX17332-style row for battery n at step k."""
    return {"v": 1, "source": "max17332_i2c", "device": batteries.device_name(n), "bus": 1,
            "address": "0x36", "seq": k, "voltage_v": 3.6 + 0.01 * n, "current_a": current_a,
            "current_ua": current_a * 1e6, "temperature_c": 25.0 + n, "soc_pct": 50.0 + n,
            "quality": ["valid"], "fault_flags": 0}


def feed(eng: Engine, count: int, steps: int = 40, current=lambda n, k: -0.5):
    for k in range(steps):
        wall = T0 + timedelta(seconds=k)
        for n in range(1, count + 1):
            eng.ingest_i2c(gauge_row(n, k, current(n, k)), wall=wall, now=float(k))


# ---- helpers -------------------------------------------------------------------------------
def test_battery_names_round_trip():
    for n in (1, 2, 3, 12, 20, 133):
        assert batteries.device_number(batteries.device_name(n)) == n
        assert batteries.key_number(batteries.prefix(n) + "vcell_mv") == n
    for bad in ("bat0", "bat", "bat01", "battery1", "x", None, "bat1x"):
        assert batteries.device_number(bad) is None
    assert batteries.ids_in_keys(["b3_v", "b10_i", "boot_id", "b1_t", "charger"]) == (1, 3, 10)
    assert batteries.row_ids({"b2_available": 1, "b11_available": 0, "b0_available": 1}) == (2, 11)
    assert batteries.colour(1) == "#1f6fe0" and batteries.colour(2) == "#d9480f"


# ---- store -------------------------------------------------------------------------------
def test_store_grows_columns_for_new_batteries():
    s = SampleStore(1024)
    s.append({"utc_ms": 1000, "b1_available": 1, "b1_valid": 1, "b1_vcell_mv": 3700})
    assert s.batteries == (1, 2)
    s.append({"utc_ms": 2000, "b3_available": 1, "b3_valid": 1, "b3_vcell_mv": 3650,
              "b20_available": 1, "b20_valid": 1, "b20_vcell_mv": 3600})
    v = s.view("time")
    assert v.batteries == (1, 2, 3, 20)
    assert np.isnan(v.col("b3_v")[0]) and v.col("b3_v")[1] == 3650
    assert v.col("b20_v")[1] == 3600
    assert list(v.cols["b3_valid"]) == [-1, 1]
    for k in range(3, 200):                       # growth keeps the added columns aligned
        s.append({"utc_ms": 1000 * k, "b3_available": 1, "b3_valid": 1, "b3_vcell_mv": k})
    v = s.view("time")
    assert len(v.col("b3_v")) == len(v.x) == 199 and v.col("b3_v")[-1] == 199


def test_two_battery_store_has_no_extra_columns():
    s = SampleStore(16)
    s.append({"utc_ms": 1, "b1_available": 1, "b2_available": 1})
    assert s.view("time").batteries == (1, 2)


# ---- engine ------------------------------------------------------------------------------
@pytest.mark.parametrize("count", [1, 3, 20])
def test_engine_publishes_every_i2c_battery(count):
    eng = Engine(Config(), None)
    feed(eng, count)
    v = eng.series.view("time")
    assert v.batteries == tuple(sorted(set(batteries.DEFAULT_IDS) | set(range(1, count + 1))))
    for n in range(1, count + 1):
        col = v.col(batteries.prefix(n) + "v")
        assert np.nanmax(col) == pytest.approx((3.6 + 0.01 * n) * 1000, abs=0.01)
        assert np.nanmax(v.col(batteries.prefix(n) + "i")) == pytest.approx(-500.0)
    for n in range(1, count + 1):
        assert (n, "v") in eng.rng
    text = eng.report()
    assert f"BAT{count} range" in text


def test_engine_marks_a_stale_battery_unavailable():
    eng = Engine(Config(), None)
    feed(eng, 3, steps=2)
    for k in range(2, 30):                       # battery 3 stops answering
        wall = T0 + timedelta(seconds=k)
        for n in (1, 2):
            eng.ingest_i2c(gauge_row(n, k, -0.5), wall=wall, now=float(k))
    last = eng.samples[-1]
    assert last["b3_available"] == 0 and last["b3_vcell_mv"] is None
    assert last["b1_available"] == 1


# ---- analysis ----------------------------------------------------------------------------
@pytest.mark.parametrize("count", [1, 3, 20])
def test_report_covers_every_battery(count):
    cfg = Config()
    eng = Engine(cfg, None)
    feed(eng, count, steps=120, current=lambda n, k: (-0.8 if k < 60 else 0.8) * (1 + n / 10))
    rep = rpt.build_report(eng, cfg)
    ids = tuple(sorted(set(batteries.DEFAULT_IDS) | set(range(1, count + 1))))
    assert tuple(rep["batteries"]) == ids
    for n in range(1, count + 1):
        assert rep["batteries"][n]["summary"]["discharged_mah"] > 0
    if ids == (1, 2):
        assert "share_b1" in rep["balance"]
    else:
        assert set(rep["balance"]["share"]) == set(ids)
        assert rep["balance"]["batteries"] == len(ids)
    html = rpt.render_html(rep, eng.series.view("time"), cfg, timezone.utc)
    assert f"Battery {count}" in html
    assert rpt.render_text(rep) and rpt.render_json(rep)


def test_spread_needs_two_values():
    a = np.array([1.0, np.nan, 5.0, np.nan])
    b = np.array([4.0, 2.0, np.nan, np.nan])
    c = np.array([2.0, 7.0, 1.0, np.nan])
    out = bat.spread([a, b, c])
    assert out[0] == 3.0 and out[1] == 5.0 and out[2] == 4.0 and np.isnan(out[3])
    only_one = bat.spread([np.array([1.0]), np.array([np.nan])])
    assert np.isnan(only_one[0])


def _legacy_cross(t, i1, i2, charger, gap, deadband, persistence_s):
    """The two-battery detector as it was before Phase 1, for comparison."""
    t = np.asarray(t, dtype=np.float64)
    ok = np.isfinite(i1) & np.isfinite(i2)
    s1, s2 = _state(np.where(ok, i1, 0), deadband), _state(np.where(ok, i2, 0), deadband)
    opp = ok & (((s1 == 1) & (s2 == -1)) | ((s1 == -1) & (s2 == 1)))
    idx = np.flatnonzero(opp)
    if idx.size == 0:
        return []
    c = np.asarray(charger)
    kind = np.where(c[idx] == 0, 0, np.where(c[idx] == 1, 1, 2))
    donor = np.where(s1[idx] == -1, 1, 2)
    tt = t[idx]
    brk = np.ones(idx.size, dtype=bool)
    brk[1:] = (np.diff(tt) > gap) | (kind[1:] != kind[:-1]) | (donor[1:] != donor[:-1])
    starts = np.flatnonzero(brk)
    ends = np.append(starts[1:], idx.size) - 1
    return [(float(tt[s]), float(tt[e]), int(e - s + 1), int(donor[s]), 3 - int(donor[s]), int(kind[s]))
            for s, e in zip(starts, ends) if tt[e] - tt[s] >= persistence_s]


@pytest.mark.parametrize("seed", range(8))
def test_cross_events_two_batteries_unchanged(seed):
    rng = np.random.default_rng(seed)
    n = 3000
    t = np.cumsum(rng.choice([1.0, 1.0, 1.0, 40.0], n))
    i1 = np.repeat(rng.normal(0, 80, n // 50), 50)
    i2 = np.repeat(rng.normal(0, 80, n // 50), 50)
    i1[rng.random(n) < 0.02] = np.nan
    charger = np.repeat(rng.choice([0, 1, -1], n // 100), 100)
    old = _legacy_cross(t, i1, i2, charger, 10.0, 20.0, 5.0)
    new = cross_events(t, i1, i2, charger, 10.0, 20.0, 5.0)
    names = ("cross_charge_suspected", "mixed_operation", "opposite_currents_unverified")
    got = [(e.start, e.end, e.samples, e.detail["donor"], e.detail["recipient"], names.index(e.kind))
           for e in new]
    assert got == old
    assert old                                     # the random data does contain events


def test_cross_events_three_batteries_names_donor_and_recipient():
    t = np.arange(60, dtype=np.float64)
    i1 = np.full(60, -300.0)                       # discharging hardest
    i2 = np.full(60, -100.0)
    i3 = np.full(60, 350.0)                        # charging
    ev = cross_events_n(t, {1: i1, 2: i2, 3: i3}, np.zeros(60), 10.0, 20.0, 5.0)
    assert len(ev) == 1
    assert ev[0].kind == "cross_charge_suspected"
    assert (ev[0].detail["donor"], ev[0].detail["recipient"]) == (1, 3)
    i3[:] = -50.0                                  # nobody charging: no event
    assert cross_events_n(t, {1: i1, 2: i2, 3: i3}, np.zeros(60), 10.0, 20.0, 5.0) == []


# ---- storage and export ------------------------------------------------------------------
def test_sink_records_battery_ids_and_export_sizes_csv(tmp_path):
    from logmon import exporting
    from logmon.sink import Sink
    cfg = Config()
    sink = Sink(cfg, "test", session_dir=tmp_path / "s")
    row = {"boot_id": "x", "seq": 1, "utc_ms": 1, "b1_available": 1, "b1_vcell_mv": 3700,
           "b3_available": 1, "b3_vcell_mv": 3650}
    sink.sample(row)
    sink.flush(True)
    sink.close()
    with sqlite3.connect(tmp_path / "s" / "telemetry.sqlite3") as con:
        meta = dict(con.execute("SELECT key, value FROM session_meta"))
    assert meta["batteries"] == "1,2,3"
    files = exporting.export_kind(tmp_path / "s", "samples", tmp_path / "out.csv")
    header = files[0].read_text(encoding="utf-8-sig").splitlines()[0].split(",")
    assert "b3_vcell_mv" in header and "b2_vcell_mv" in header and "b4_vcell_mv" not in header


def test_added_columns_survive_compaction():
    s = SampleStore(64)                            # full store keeps the newest 75 %
    s.append({"utc_ms": 1000, "b1_available": 1})
    for k in range(2, 300):
        s.append({"utc_ms": 1000 * k, "b5_available": 1, "b5_valid": 1, "b5_vcell_mv": float(k)})
    v = s.view("time")
    assert len(v.col("b5_v")) == len(v.x)
    assert np.array_equal(v.col("b5_v"), v.x)       # value k was stored at k seconds
