"""Simulated battery: realistic numbers with no hardware, for tests and demos.

Read-only. Each battery follows its own deterministic discharge / rest /
charge cycle (phase and capacity depend on the battery number), so 1, 3 or
200 of them can be run and checked. Rows use the MAX17332 row keys.
"""
from __future__ import annotations

import math
import time

from .base import READ, BatteryDriver

CYCLE_S = 3 * 3600.0                   # discharge 1.5 h, rest 0.25 h, charge 1.25 h


def ocv_mv(soc: float) -> float:
    """Rough Li-ion open-circuit voltage for SOC 0..1, mV (same curve as the demo log)."""
    return 3000 + 1200 * soc - 380 * math.exp(-14 * soc) + 110 * math.tanh(6 * (soc - 0.5)) - 40 * soc * soc


class SimDriver(BatteryDriver):
    name = "sim"
    chip = "simulated cell"
    source = "sim"
    capabilities = frozenset({READ})

    def __init__(self, number: int = 1, clock=time.monotonic, fault_every: int = 0):
        super().__init__()
        self.number = int(number)
        self.clock = clock
        self.t0 = clock()
        self.capacity_mah = 3500.0 - 37.0 * ((self.number * 7) % 11)
        self.offset_s = (self.number * 911.0) % CYCLE_S
        self.r_ohm = 0.060 + 0.002 * (self.number % 5)
        self.fault_every = fault_every     # every Nth sample raises OSError (0 = never)
        self._n = 0

    def probe(self) -> dict:
        return {"ok": True, "chip": self.chip, "detail": f"simulated battery {self.number}"}

    def state(self, t: float) -> tuple[float, float]:
        """(soc 0..1, current mA) at t seconds into the run."""
        x = (t + self.offset_s) % CYCLE_S
        if x < 5400:                                          # discharge
            current = -(700 + 150 * math.sin(x / 600 + self.number))
            soc = 0.95 - 0.75 * x / 5400
        elif x < 6300:                                        # rest
            current, soc = 0.0, 0.20
        else:                                                 # CC then tapering charge
            y = (x - 6300) / (CYCLE_S - 6300)
            soc = 0.20 + 0.75 * (1 - math.exp(-3.2 * y)) / (1 - math.exp(-3.2))
            current = 1000.0 if soc < 0.8 else max(60.0, 1000.0 * math.exp(-(soc - 0.8) * 9))
        return soc, current

    def sample(self, include_raw: bool = False, slow: bool = False) -> dict:
        self._n += 1
        if self.fault_every and self._n % self.fault_every == 0:
            raise OSError(121, "simulated: Remote I/O error")
        t = self.clock() - self.t0
        soc, current_ma = self.state(t)
        v_mv = min(ocv_mv(soc) + current_ma * self.r_ohm, 4200.0)
        temp = 24.0 + 0.2 * (self.number % 3) + abs(current_ma) / 1000.0 * 4.0
        row = {"v": 1, "source": self.source, "voltage_v": round(v_mv / 1000.0, 4),
               "current_a": round(current_ma / 1000.0, 4), "current_ua": round(current_ma * 1000.0, 3),
               "avg_current_ua": round(current_ma * 1000.0, 3), "temperature_c": round(temp, 2),
               "soc_pct": round(soc * 100.0, 2), "fault_flags": 0, "quality": ["valid"],
               "charge_fet_on": True, "discharge_fet_on": True}
        if slow:
            row["rep_cap_mah"] = round(soc * self.capacity_mah, 1)
            row["full_cap_mah"] = self.capacity_mah
            row["charger_present"] = current_ma > 50
        return row
