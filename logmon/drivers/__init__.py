"""Battery gauge drivers. See base.py for the interface.

make() builds the driver for one battery; DRIVERS lists the names a config
or the command line may choose (`i2c_driver`, `--driver`).
"""
from __future__ import annotations

from .base import (CHARGE_HEARTBEAT, FAST_CAPACITY, HOST_CONTROL, READ, SHIP_MODE, WRITES,
                   BatteryDriver, UnsupportedControl, close, supports)


def _max17332(cfg, bus: int, address: int, number: int):
    from ..max17332 import LinuxI2CBus, Max17332
    return Max17332(LinuxI2CBus(bus, address, cfg.i2c_timeout_s),
                    sense_resistor_mohm=cfg.i2c_sense_resistor_mohm, retries=cfg.i2c_retries)


def _sim(cfg, bus: int, address: int, number: int):
    from .sim import SimDriver
    return SimDriver(number)


DRIVERS = {"max17332": _max17332, "sim": _sim}
HARDWARE = {"max17332"}               # drivers that open /dev/i2c-N


def make(name: str, cfg, bus: int, address: int, number: int):
    try:
        factory = DRIVERS[name]
    except KeyError:
        raise ValueError(f"unknown BMS driver {name!r}; choose one of {', '.join(sorted(DRIVERS))}") from None
    return factory(cfg, bus, address, number)


__all__ = ["BatteryDriver", "UnsupportedControl", "DRIVERS", "HARDWARE", "make", "supports", "close",
           "READ", "HOST_CONTROL", "CHARGE_HEARTBEAT", "SHIP_MODE", "FAST_CAPACITY", "WRITES"]
