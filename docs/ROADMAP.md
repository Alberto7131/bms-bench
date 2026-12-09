# Roadmap: any BMS, any number of batteries

Written 8 Dec 2026. Plan, not yet built. Owner's goal: a common, open tool that monitors **many battery packs at
once**, with **any BMS chip that talks I²C**, and other connections (CAN, SMBus, RS-485, BLE) later.

## 1. How many batteries? (decision proposed)

**Recommendation: no fixed limit in the software.** The real limits are physical, so LogMon shows them instead of
inventing a number:

| Limit | Why | What LogMon does |
| --- | --- | --- |
| **I²C addresses** | Most gauges have a fixed address (MAX17332: 0x36 / 0x0B). Two identical chips can't share one bus | Supports several buses (`/dev/i2c-N`) and an **I²C multiplexer** (e.g. TCA9548A: 8 channels; up to 8 of them on one bus). The setup screen warns about clashes |
| **Bus time** | Each battery needs a few register reads per sample. 20 batteries at 1 s on 100 kHz I²C is fine; 100 at 0.2 s isn't | Measures the real sample time and **warns** when the chosen rate can't be met; suggests a slower rate or 400 kHz |
| **Screen space** | Cards don't fit beyond a few | The layout switches automatically (below) |

**Layout by battery count:**

| Batteries | View |
| --- | --- |
| 1–3 | Today's cards **with the battery image** |
| 4–12 | Compact **text cards** in a grid (no image): name, V, A, SoC, °C, status colour |
| 13+ | **Table** view: one row per battery, sortable, filter by alerts; click a row for its full card and charts |

Also: name each battery, group batteries into **packs** (series / parallel) with pack totals, and an
"alerts first" sort. A soft warning (not a block) above e.g. 64 batteries, because charts and storage grow.

## 2. Any BMS chip: driver interface and BMS profiles

Two kinds of chip support:

| Kind | What it is | Can it write to the chip? |
| --- | --- | --- |
| **Built-in driver** (Python) | Hand-written and tested on real hardware | Yes: only controls that are tested (like today's MAX17332 host control) |
| **BMS profile** (a file) | A description of the chip's registers: addresses, scaling, units, status bits | **No. Read-only, always.** |

**Built-in, offered as ready options:** MAX17332 (existing) and **Nordic nPM1300**. Note on the nPM1300: it's a
PMIC with charger and voltage/current/temperature measurement; its state of charge is calculated on the host by
Nordic's fuel-gauge algorithm. Check that algorithm's licence and Python availability; if it can't be used,
show V / I / T and charger state only.

**Profile file** (JSON, checked against a published JSON Schema `profiles/schema.json`):

- chip name, maker, datasheet title and revision;
- I²C addresses, byte order, word size, bus speed;
- **identification**: a register and expected value, so LogMon can confirm it's the right chip;
- measurements: register, signed or not, scale (LSB value and unit, including sense-resistor-dependent
  ones), plausible range;
- status and alert bits with names and severity;
- optional derived values (power, pack voltage).

## 3. The "+" button: adding a new BMS

1. The user finds the chip's datasheet.
2. The user gives the datasheet to an AI model together with **our prompt** (`docs/bms-profile-prompt.md`: the
   schema, the MAX17332 profile as a worked example, and strict rules: copy values only from the datasheet, cite
   the table/page for every register, write `null` when unsure).
3. In LogMon: **+ Add BMS → choose the file.** LogMon then:
   - validates it against the schema (clear errors, line by line);
   - **probes** the chip: reads the identification register and one sample, shows the values with plausibility
     checks (e.g. voltage 2.5–4.5 V per cell);
   - asks the user to compare one value against a multimeter;
   - saves it in `~/.config/logmon/profiles/` marked **unverified** until that check passes.
4. Profiles can be shared back to the repo (`profiles/` folder) by pull request; a profile tested on real hardware
   gets a **verified** mark.

**Safety rule:** an AI-made profile can be wrong. That's why profiles are read-only: a bad profile can show wrong
numbers, but it can never change a battery's protection settings.

## 4. Other connections (later)

| Connection | Typical use |
| --- | --- |
| SMBus / Smart Battery Data (SBS) | One generic profile covers many laptop and pack gauges (e.g. TI BQ40Z50) |
| CAN (Linux SocketCAN) | Larger packs, e-bike / vehicle BMS |
| RS-485 / Modbus | Solar and storage BMS |
| Bluetooth LE | Already used for our nRF54L15 device; generic BLE BMS later |
| UART | Already used (Zephyr log lines) |

## 5. Phases

| Phase | Work | Done when |
| --- | --- | --- |
| 0 | **Public release of today's LogMon as BMS Bench** (MAX17332, 2 batteries): README, licence, roadmap | Repo public on the owner's OK. **Done 8 Dec 2026** |
| 1 | **N batteries in the core:** remove the fixed b1/b2 layout from sources, storage and analysis; driver interface (probe, read, capabilities, optional controls); MAX17332 moved behind it; old sessions still open | All existing tests pass; new tests with 1, 3 and 20 simulated batteries. **Done 9 Dec 2026** (see below) |
| 2 | **GUI for N batteries:** the three layouts, names, pack grouping, alerts-first | Screenshots at 2, 8 and 30 batteries |
| 3 | **Profiles:** schema, generic read-only register driver, "+ Add BMS" with validation and probe; nPM1300 built-in | A profile for a second chip works on real hardware |
| 4 | **AI prompt kit:** `docs/bms-profile-prompt.md`, examples, contribution guide | A profile generated from a datasheet passes validation and the probe |
| 5 | **Scale:** several buses, TCA9548A multiplexer, bus-time scheduler and warnings | 16 batteries on one Pi measured |
| 6 | **Other connections:** SMBus/SBS first, then CAN, RS-485 | One pack per connection type tested |
| 7 | **v1.0:** install package (pip/pipx or .deb), CI on GitHub, screenshots, docs | Tagged release |

### Phase 1 result (9 Dec 2026)

- Battery n is `b{n}_` in sample rows and `bat{n}` as a device (`logmon/batteries.py`); no upper limit, a
  warning above 64. The storage format did not change: old sessions open as before.
- Driver interface in `logmon/drivers/` ([`docs/DRIVERS.md`](DRIVERS.md)): MAX17332 is the first driver,
  `sim` the second (simulated, read-only). Controls are refused before anything is written when a driver
  does not declare them; "ship all" is refused up front if any battery cannot do it.
- Analysis with more than two batteries: imbalance = highest minus lowest; balance reports each battery's
  share; the cross-current check finds any charging/discharging pair.
- **Proof:** the analysis output of six recorded sessions (UART, BLE bridge, I²C) and the demo log is
  byte-identical before and after; 157 tests pass, including 1/3/20 simulated batteries recorded through the
  real I²C group and reopened like the app does.
- **Still two batteries:** the dashboard and GUI target picker (Phase 2), the UART/BLE firmware formats
  (they carry two), and balanced charging (defined for a pair; refused otherwise).
- **Found for Phase 5:** each battery reading publishes a row with every battery, so rows per second =
  batteries x sample rate. The bus scheduler should group readings into one row per cycle.
- Not run on real gauges yet: the MAX17332 write paths are unchanged, but the next hardware session should
  re-check host control, the heartbeat and ship mode.

## 6. Open questions

- ~~Project name~~: decided 8 Dec 2026: **BMS Bench** (repo `jizzzzz/bms-bench`). Renaming the Python package `logmon` comes later.
- nPM1300 state of charge: can Nordic's fuel-gauge algorithm be used from Python, and under what licence?
- Should verified community profiles ever be allowed to write (e.g. a simple "ship mode")? Proposed: no, only
  built-in drivers.
