# BMS drivers

A driver reads one battery gauge for BMS Bench. Code: [`logmon/drivers/`](../logmon/drivers/).

| Driver | Chip | Writes to the chip | Status |
| --- | --- | --- | --- |
| `max17332` | Analog Devices MAX17332 | Host control, charge heartbeat, ship mode (only after DevName identifies the part) | Tested on hardware |
| `sim` | Simulated Li-ion cell | Never | For tests, demos and screenshots |

Choose one with `--driver NAME` (or `"i2c_driver"` in the settings file). Every `--target BUS:ADDR`
becomes one battery: `bat1`, `bat2`, ... in the order given.

## The interface (`logmon/drivers/base.py`)

```python
class BatteryDriver:
    name: str              # registry key ("max17332")
    chip: str              # shown to the user ("MAX17332")
    source: str            # the "source" value of its rows
    capabilities: frozenset  # READ plus any of HOST_CONTROL, CHARGE_HEARTBEAT, SHIP_MODE, FAST_CAPACITY

    def probe(self) -> dict          # {"ok": True/False/None, "chip": ..., "detail": ...}
    def sample(self, include_raw=False, slow=False) -> dict
    def close(self) -> None
    # optional, only when declared in capabilities:
    def enable_host_control(self) / disable_host_control(self) / send_charge_heartbeat(self, trace=False)
    def enter_ship_mode(self) / read_rep_cap_mah(self)
```

`sample()` returns the MAX17332 row keys so nothing else needs per-chip code: `voltage_v`, `current_a`,
`current_ua`, `avg_current_ua`, `temperature_c`, `soc_pct`, `quality` (`["valid"]` or flags),
`fault_flags`, and on slow reads `rep_cap_mah`, `full_cap_mah`, `charger_present`. Leave out what the chip
cannot measure. Raise `OSError` when the bus fails: the I²C source backs off and retries.

## Safety rules

- **Reading is the only thing every driver must do.** A capability that writes to a chip may be declared
  only by a hand-written driver tested on real hardware. Read-only profile drivers (Phase 3) never declare one.
- The I²C source checks the capability **before** a command changes anything and raises
  `UnsupportedControl` otherwise. "Ship all batteries" is refused up front if any battery cannot do it, so
  it never runs half way.
- Balanced charging needs exactly two batteries whose drivers can switch charging and read capacity fast.

## Adding a driver

1. Subclass `BatteryDriver` in `logmon/drivers/yourchip.py`.
2. Add a factory to `DRIVERS` in `logmon/drivers/__init__.py` (and to `HARDWARE` if it opens `/dev/i2c-N`).
3. Add tests with a fake bus, like `tests/test_drivers.py`.
