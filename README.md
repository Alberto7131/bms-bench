# BMS Bench

[![tests](https://github.com/jizzzzz/bms-bench/actions/workflows/tests.yml/badge.svg)](https://github.com/jizzzzz/bms-bench/actions/workflows/tests.yml)

An open-source battery monitor for the Raspberry Pi (formerly LogMon). BMS Bench reads battery fuel gauges / BMS chips and shows
live cards, history charts, operating events, energy summaries and alerts. It records sessions to disk so that
long tests can be reviewed and replayed later.

**Status:** v2. Works today with the **Analog Devices MAX17332** over I²C, and with an nRF54L15 device
streaming telemetry over UART or Bluetooth LE (two batteries). The recorder and analysis handle **any number
of batteries** (Phase 1, from the command line; the dashboard still shows two until Phase 2), and
`--driver sim` runs simulated batteries with no hardware. Support for **any I²C BMS chip** is planned:
see [`docs/ROADMAP.md`](docs/ROADMAP.md) and [`docs/DRIVERS.md`](docs/DRIVERS.md).

![History: two cells through discharge, rest and CC-CV charge](docs/images/dark-history.png)

## What it does

- **Live dashboard:** one card per battery (voltage, current, state of charge, temperature, FET and protection
  status), plus charger and link status.
- **History:** zoomable charts over the whole session.
- **Analysis:** charging / discharging / idle events, energy and round-trip efficiency, capacity estimate,
  time-to-empty / time-to-full, alerts (temperature, low charge, stalled data).
- **Sources:** I²C directly from the Pi (`/dev/i2c-N`), UART log lines, Bluetooth LE (Nordic UART Service), or a
  BLE bridge; replay of recorded sessions.
- **Recording:** compact project/session storage with crash recovery; optional raw/CSV/JSONL copies.

The Python package and command are still called `logmon` (`python -m logmon gui`); they'll be renamed in a later phase.

## Quick start (Raspberry Pi OS 64-bit, desktop)

```sh
sudo apt install -y python3-venv libegl1 libgl1 libxkbcommon-x11-0 libxcb-cursor0
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-rpi5.txt
./run_logmon_v2_rpi.sh
```

### Try it without hardware

```sh
.venv/bin/python tools/make_demo_log.py demo.log      # simulated two-cell session
.venv/bin/python -m logmon gui --replay demo.log
```

### Install the CLI with pipx

On Linux, install the command in an isolated environment with pipx.

```sh
pipx install 'git+https://github.com/jizzzzz/bms-bench.git'
logmon --version
logmon --help
```

Use `logmon gui` to open the desktop monitor.

Full setup, I²C wiring and connection options: [`README_RPI5.md`](README_RPI5.md).
Register notes for the MAX17332: [`docs/MAX17332_REGISTERS.md`](docs/MAX17332_REGISTERS.md).

Run the tests:

```sh
.venv/bin/python -m pytest -q
```

## Screenshots

| Dashboard (dark) | Dashboard (light) |
| --- | --- |
| ![Dashboard, dark theme](docs/images/dark-dashboard.png) | ![Dashboard, light theme](docs/images/light-dashboard.png) |

| Analysis summary |
| --- |
| ![Analysis summary per battery](docs/images/dark-analysis.png) |

Screenshots use the simulated demo session from `tools/make_demo_log.py`.

## Contributing

Bug reports, BMS chip requests and pull requests are welcome: see [`CONTRIBUTING.md`](CONTRIBUTING.md) and the
[roadmap](docs/ROADMAP.md). Issues labelled **good first issue** are a good place to start.

## Safety: please read

BMS Bench can **write** to a MAX17332 (host control, charge heartbeat, ship mode). Wrong writes to a battery
protection chip can disable protection or stop a pack from charging or discharging. These controls are off
by default, every write is logged, and the code refuses writes it can't confirm. Still:

- use the control features only if you understand the chip and your pack;
- never leave a lithium pack charging unattended on a test setup;
- the software comes with **no warranty** (see the licence).

## Licence

[MIT](LICENSE). The `reference/arduino_max17332` folder is third-party code under the Mozilla Public License
2.0 (its own `LICENSE` file applies).
