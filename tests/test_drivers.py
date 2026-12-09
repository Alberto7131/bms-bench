"""Phase 1: the driver interface, the simulated driver, and that controls are
refused for drivers that do not declare them (before anything is written)."""
import time
from types import SimpleNamespace

import numpy as np
import pytest

from logmon import drivers
from logmon.balancer import check_balancer_group
from logmon.config import Config
from logmon.drivers import UnsupportedControl
from logmon.drivers.sim import SimDriver
from logmon.engine import Engine
from logmon.i2c_source import I2CGroup, I2CSource, parse_targets
from logmon.max17332 import DEVICE_NAME, Max17332
from logmon.runs import LoadJob
from logmon.sink import Sink


class WordBus:
    """Fake bus: fixed register words, counts writes."""
    def __init__(self, words=None):
        self.words = {0x021: DEVICE_NAME, 0x19C: 10}     # DevName, RSense (10 mOhm)
        self.words.update(words or {})
        self.writes = []

    def read_word_le(self, register):
        return self.words.get(register, 0)

    def write_word_le(self, register, value):
        self.writes.append((register, value))

    def close(self):
        pass


def test_registry():
    assert {"max17332", "sim"} <= set(drivers.DRIVERS)
    assert isinstance(drivers.make("sim", Config(), 1, 0x36, 4), SimDriver)
    with pytest.raises(ValueError, match="unknown BMS driver"):
        drivers.make("nope", Config(), 1, 0x36, 1)


def test_max17332_is_a_driver_with_every_control():
    gauge = Max17332(WordBus())
    assert isinstance(gauge, drivers.BatteryDriver)
    for cap in (drivers.READ, drivers.HOST_CONTROL, drivers.CHARGE_HEARTBEAT, drivers.SHIP_MODE,
                drivers.FAST_CAPACITY):
        assert gauge.supports(cap)
    assert gauge.probe()["ok"] is True
    assert Max17332(WordBus({0x021: 0x1234})).probe()["ok"] is False


def test_sim_driver_is_read_only_and_plausible():
    clock = [0.0]
    gauge = SimDriver(3, clock=lambda: clock[0])
    assert gauge.capabilities == frozenset({drivers.READ})
    assert not drivers.WRITES & gauge.capabilities
    socs = []
    for k in range(0, 3 * 3600, 60):
        clock[0] = float(k)
        row = gauge.sample(slow=True)
        assert 3.0 <= row["voltage_v"] <= 4.2
        assert 0 <= row["soc_pct"] <= 100
        assert row["quality"] == ["valid"]
        socs.append(row["soc_pct"])
    assert max(socs) - min(socs) > 50                       # a full cycle, not a constant
    for call in (gauge.enable_host_control, gauge.disable_host_control, gauge.send_charge_heartbeat,
                 gauge.enter_ship_mode):
        with pytest.raises(UnsupportedControl):
            call()
    a, b = SimDriver(1, clock=lambda: 100.0), SimDriver(2, clock=lambda: 100.0)
    assert a.sample()["voltage_v"] != b.sample()["voltage_v"]


def test_targets_have_no_fixed_limit():
    text = ",".join(f"1:0x{0x08 + k:02x}" for k in range(20))
    assert len(parse_targets(text)) == 20
    with pytest.raises(ValueError, match="twice"):
        parse_targets("1:0x36,1:0x36")


def _sink(tmp_path):
    cfg = Config()
    cfg.i2c_interval_s = 0.05
    cfg.i2c_heartbeat_s = 0.05
    return cfg, Sink(cfg, "test", session_dir=tmp_path / "s")


def test_controls_refused_for_read_only_driver(tmp_path):
    cfg, sink = _sink(tmp_path)
    src = I2CSource(cfg, sink, gauge=SimDriver(1), device="bat1")
    for call in (lambda: src.set_charge_allowed(True), lambda: src.set_charge_allowed(False),
                 src.enable_host_control, src.disable_host_control, src.enter_ship_mode):
        with pytest.raises(UnsupportedControl, match="not supported"):
            call()
    assert src.charge_enabled is False and src.ship_requested is False
    sink.close()


def test_ship_all_refused_before_any_battery_when_one_cannot(tmp_path):
    cfg, sink = _sink(tmp_path)
    group = I2CGroup.__new__(I2CGroup)
    bus = WordBus()
    real = I2CSource(cfg, sink, gauge=Max17332(bus), device="bat1")
    group.sources = [real, I2CSource(cfg, sink, gauge=SimDriver(2), device="bat2")]
    with pytest.raises(UnsupportedControl, match="bat2"):
        group.enter_ship_mode_all()
    assert bus.writes == []                                 # the MAX17332 was never commanded
    assert not real.ship_requested and not real.stop_evt.is_set()
    sink.close()


def test_balancer_needs_two_switchable_batteries():
    legacy = SimpleNamespace(sources=[SimpleNamespace(), SimpleNamespace()])   # duck-typed = MAX17332
    check_balancer_group(legacy)
    three = SimpleNamespace(sources=[SimpleNamespace()] * 3)
    with pytest.raises(RuntimeError, match="exactly two"):
        check_balancer_group(three)
    sims = SimpleNamespace(sources=[SimpleNamespace(gauge=SimDriver(1), chip="sim"),
                                    SimpleNamespace(gauge=SimDriver(2), chip="sim")])
    with pytest.raises(RuntimeError, match="cannot switch"):
        check_balancer_group(sims)


@pytest.mark.parametrize("count", [1, 3, 20])
def test_record_and_reopen_simulated_batteries(tmp_path, count):
    """Record N simulated batteries through the real I2C group and sink, then
    open the session the way the app does."""
    cfg, sink = _sink(tmp_path)
    cfg.i2c_driver = "sim"
    cfg.i2c_keepalive_s = 0.0                               # store every reading
    targets = [(1, 0x08 + k) for k in range(count)]
    live = Engine(cfg, None)
    group = I2CGroup(cfg, sink, targets, log=lambda _t: None,
                     on_sample=lambda row, wall, now: live.ingest_i2c(row, wall, now)).start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and any(s.status()["samples"] < 3 for s in group.sources):
        time.sleep(0.05)
    group.stop()
    sink.flush(True)
    sink.close()
    assert all(s.status()["samples"] >= 3 for s in group.sources)
    assert {d["state"] for d in group.status()["devices"]} == {"ok"}
    ids = tuple(range(1, count + 1))
    assert set(ids) <= set(live.series.view("time").batteries)

    eng = Engine(cfg, None)
    LoadJob(eng, tmp_path / "s").work()
    view = eng.series.view("time")
    assert set(ids) <= set(view.batteries)
    for n in ids:
        v = view.col(f"b{n}_v")
        assert np.isfinite(v).sum() >= 3 and 3000 <= np.nanmax(v) <= 4200
