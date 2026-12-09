"""What BMS Bench needs from one battery gauge.

A driver reads one battery and says what else it can do. Reading is the only
thing every driver must support. Anything that writes to a chip (charge
control, heartbeat, ship mode) is a capability that only hand-written drivers
tested on real hardware may declare; read-only profile drivers (Phase 3) never
do. The I2C source checks the capability before every control command.

A sample row uses the MAX17332 row keys (``voltage_v``, ``current_a``,
``current_ua``, ``temperature_c``, ``soc_pct``, ``quality``, ...) so the
engine, the store and the analysis need no per-chip code. Keys a chip cannot
measure are left out or None.
"""
from __future__ import annotations

from collections import deque

READ = "read"                         # sample(): every driver
HOST_CONTROL = "host_control"         # enable_host_control() / disable_host_control(): writes the chip
CHARGE_HEARTBEAT = "charge_heartbeat"  # send_charge_heartbeat(): writes the chip
SHIP_MODE = "ship_mode"               # enter_ship_mode(): writes the chip
FAST_CAPACITY = "fast_capacity"       # read_rep_cap_mah(): one cheap read for the charge balancer
WRITES = frozenset({HOST_CONTROL, CHARGE_HEARTBEAT, SHIP_MODE})


class UnsupportedControl(RuntimeError):
    """The driver for this battery does not offer that control."""


class BatteryDriver:
    name = "base"                     # registry key, e.g. "max17332"
    chip = "unknown"                  # shown to the user
    source = "unknown"                # the "source" value of its rows
    capabilities: frozenset = frozenset({READ})

    def __init__(self):
        self.notices: deque[str] = deque(maxlen=20)   # safety notices for the owner to persist
        self.parallel_enabled = None

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def probe(self) -> dict:
        """Identify the chip: {"ok": True/False/None, "chip": ..., "detail": ...}."""
        return {"ok": None, "chip": self.chip, "detail": "no identification for this driver"}

    def sample(self, include_raw: bool = False, slow: bool = False) -> dict:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def _unsupported(self, what: str):
        raise UnsupportedControl(f"{self.chip}: {what} is not supported by this driver")

    def enable_host_control(self) -> dict:
        self._unsupported("host control")

    def disable_host_control(self) -> dict:
        self._unsupported("host control")

    def send_charge_heartbeat(self, trace: bool = False):
        self._unsupported("the charge heartbeat")

    def enter_ship_mode(self) -> dict:
        self._unsupported("ship mode")

    def read_rep_cap_mah(self):
        return None


def supports(gauge, capability: str) -> bool:
    """Capability check that also accepts duck-typed gauges written before
    drivers existed (tests, old plug-ins): those are treated as a MAX17332."""
    caps = getattr(gauge, "capabilities", None)
    return True if caps is None else capability in caps


def close(gauge) -> None:
    if hasattr(gauge, "close"):
        gauge.close()
    elif getattr(gauge, "bus", None) is not None:
        gauge.bus.close()
