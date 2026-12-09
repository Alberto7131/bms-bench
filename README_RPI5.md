# LogMon v2 on Raspberry Pi 5

This package contains the updated LogMon v2 only. It keeps the existing tabs,
supports project/session recovery, and stores compact session data by default.
Raw, CSV, and JSONL forensic copies are optional.

## Recommended Pi setup

Use Raspberry Pi OS 64-bit with the desktop environment and a USB connection
to the J-Link CDC UART. The GUI needs an active X11 or Wayland desktop session.

Install the system prerequisites:

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip unzip \
  libegl1 libgl1 libxkbcommon-x11-0 libxcb-cursor0
```

Allow the current user to access USB serial devices:

```bash
sudo usermod -aG dialout "$USER"
```

Log out and back in once after changing the group.

## Install this package

From the extracted package directory:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements-rpi5.txt
chmod +x run_logmon_v2_rpi.sh
./run_logmon_v2_rpi.sh
```

The default project location is `$HOME/LogMonProjects`. Override it when
needed:

```bash
LOGMON_PROJECTS_DIR=/mnt/ssd/LogMonProjects ./run_logmon_v2_rpi.sh
```

## UART connection

The J-Link CDC UART normally appears as `/dev/ttyACM0` or `/dev/ttyACM1`.
Select the actual device in LogMon and use the baud rate configured by the
firmware, normally `115200`.

The firmware must emit complete newline-terminated records. A complete battery
sample consists of `UART_META_V1`, `UART_BAT_V1` and `UART_REG_V1` records for
both batteries using the same sequence number.

## BLE connection

LogMon can read the target over Bluetooth LE instead of the UART cable. The firmware sends the same raw
232-byte `LB 01 01` live-telemetry frames used by Bridge mode as notifications on the Nordic UART Service
(NUS). Direct BLE and the ESP32 pass-through share one frame reassembler, length/CRC validator and decoder.

- GUI: Source **UART / BLE**, press **Scan BLE**, pick the device (devices advertising NUS come first), Connect.
  The baud and DK-reset controls are hidden for BLE.
- CLI session menu: on a terminal, `ble-record`, `monitor` and `live` ask what to record into, like the GUI's
  project browser: pick a project (or `n` new, `q` quit), then a session (number = continue it, `n` = new session
  with an optional name, `e` = end an unfinished session). Ended sessions cannot be continued, and a session a
  background recorder is writing is refused. Skip the menu with `--new` (new session), `--resume` (continue the
  latest unfinished one), `-y/--yes` (ask nothing: new session in `--project`, default CLI) or `--project NAME`
  (skips only the project step). Without a terminal nothing is ever asked.
- CLI, scan and pick: `logmon ble-record` scans, prints a numbered list (NUS devices marked), asks for the
  number (Enter = the first NUS device, `r` rescans, `q` quits) and records into the CLI project like the GUI.
  Add `--detach` to keep recording in the background after you close the SSH shell:
  `logmon ble-record --detach`. The terminal returns once the link is confirmed; the log is in
  `~/.local/state/logmon/recorders/`. Stop it later with `logmon stop` (the session is paused and can be
  continued with `--resume`). To look in while it runs (from any new SSH session): `logmon status` prints
  the rows stored, how old the newest one is, the latest battery readings and the recorder's status lines;
  `logmon status -f` keeps following it live (Ctrl+C leaves the recorder running); or
  `tail -f ~/.local/state/logmon/recorders/*.log`. Without a terminal use `--select N`, `--name NAME` or `--ble-address ADDR`.
- CLI, known device: `logmon monitor --mode uart --port ble:AA:BB:CC:DD:EE:FF [--detach]`
  (or `logmon live --port ble:...`); `logmon ble-scan` only lists devices. A dropped link is reconnected automatically.
- Needs `bleak` (`pip install -r requirements-rpi5.txt`) and the Pi's Bluetooth service running.
- The firmware side is described in `docs/BLE_FIRMWARE_PROMPT.md` (a prompt to paste into your firmware session).

## BLE bridge connection

Choose **Bridge** when an ESP32 relays the peripheral's raw binary NUS TX stream over USB serial. Select the
ESP32 serial port and use 115200 baud. LogMon reads this source receive-only, reassembles fragmented 232-byte
`LB 01 01` frames, validates their declared length and CRC-32, and stores valid packets under **BLE binary
frames** in the Data tab. Direct BLE uses this exact decoder too. It decodes BAT1/BAT2 and MCU fields into the
normal sample and health rows, so the live battery cards, status output and reports work on either transport. The original packet is
still preserved losslessly as `frame_hex`. The pending frame buffer is cleared on disconnect and reconnect.

Damaged binary frames never feed battery samples, health rows, charts, alerts, or reports. LogMon counts every
CRC-bad or truncated frame but stores only every tenth damaged payload under **BLE binary damaged (sampled)**
in the Data tab. This retains diagnostic evidence without letting a noisy link grow the session unnecessarily.
Valid Bridge frames continue to be stored normally.

## Session behavior

- Disconnecting pauses the current session.
- Closing LogMon checkpoints and pauses the current session.
- Restarting LogMon detects unfinished sessions.
- From the recovery popup, `Start new session` closes the unfinished session and creates another session in the
  same project. `Start new project` closes it, asks for a project name, and creates the first session there.
- `End session` permanently completes a session.
- New sessions are automatically named `Session 001`, `Session 002`, etc.

## Troubleshooting

List serial devices:

```bash
python3 -m serial.tools.list_ports -v
```

If no `/dev/ttyACM*` device appears, check the USB cable, J-Link connection,
and `dialout` group membership. Close other serial-terminal applications
before connecting LogMon.

## MAX17332 I2C monitor

Enable I2C (`sudo raspi-config` > Interface Options > I2C), add the user to the
`i2c` group (`sudo usermod -aG i2c "$USER"`, then log in again), and find the
bus with `python3 -m logmon devices`. Bus numbers differ per Pi (this one has
`/dev/i2c-13` and `/dev/i2c-14`); pass yours with `--bus`.

```bash
python3 -m logmon devices
python3 -m logmon scan                              # addresses that answer; * marks a MAX17332 BMS
python3 -m logmon check --bus 1                    # one read-only probe, prints all registers
python3 -m logmon monitor --mode i2c --bus 1
python3 -m logmon monitor --mode i2c --target auto                 # use every BMS found by a scan
python3 -m logmon monitor --mode i2c --target 1:0x36 --target 3:0x36   # two batteries (repeat for more)
python3 -m logmon monitor --mode i2c --driver sim --target 1:0x08 --target 1:0x09 --target 1:0x0a   # 3 simulated
python3 -m logmon monitor --mode both --port /dev/ttyACM0 --bus 1
```

- `scan` is read-only (one-byte reads, no writes) and lists only addresses that answer. It identifies a
  MAX17332 by reading its DevName at each configurable primary address (`--candidates`, default
  `0x36,0x76,0x32,0x72`) and reports the matching I2CSid. Options: `--bus N`, `--bms-only`, `--json`,
  `--require-bms` (exit 3 if none).
  In the GUI, **Scan** fills a drop-down with only the BMS that answered; tick up to 2 (a third is
  disabled until you untick one; more batteries in the GUI come in Phase 2), then Connect. Each battery is
  logged as `bat1`, `bat2`, ... `batN` (in target order) with its bus and address.
- The monitor uses the MAX17332 register map (not MAX1726x). It accepts all four primary addresses
  (`0x36`, `0x76`, `0x32`, `0x72`) and automatically selects the corresponding secondary address
  (`0x0B`, `0x4B`, `0x0F`, `0x4F`) for high-register reads. Normal sampling is read-only. The GUI also exposes
  separate controls inside each battery card: **Enable host control** and **Allow charging**.
  Enable host control sets `CmOvrdEn` (bit 10) in shadow RAM, applies it with a firmware restart,
  and initially blocks charging on that battery. It verifies the result and never writes NVM.
  Allow charging then changes only that battery’s charge permission; ON remains subject to BMS protection.
  Either manual command stops automatic balancing. The discharge-off setting is preserved.
  Controls require fresh live I²C readings and are unavailable while a command or ship operation is pending.
  The dashboard's **Charge batteries (lower first)** switch drives both batteries' charging from one
  control. The battery with less remaining capacity (`RepCap`, mAh) charges alone while the gap exceeds
  `charge_balance_start_mah` (1.0); once it falls to `charge_balance_stop_mah` (0.5, the gauge's
  resolution at 10 mOhm) both charge together. Each battery is switched at most once per
  `charge_balance_dwell_s` (10 s). If a gauge is down or its
  `RepCap` is missing, older than `charge_balance_max_age_s` (10 s), or outside 0 to the design capacity
  `charge_balance_design_mah` (3500 mAh; so a reading like 4050 is rejected), the current state is held.
  SOC is not used to start or stop charging; a battery whose `RepCap` reaches the design capacity counts as full.
  Each battery card displays its charge permission; turning the shared switch off stops the balancer and switches charging
  off on both batteries. While it is on, `RepCap` is read every sample instead of every
  `i2c_slow_every` samples. **Check that your charger's current is safe for one
  battery alone**, since the lower battery receives all of it while the other is off.
  For manual cross-charge testing, press **Block cross-charge (test)** on the dashboard. This stops
  the balancer, requires host control already enabled on each battery, and sets `CommStat.CHGOff` on all connected batteries
  using the same verified RAM-only control path. The result banner reports success or errors;
  verify the measured currents yourself. Hover over a battery's **Parallel** badge to inspect
  `CmOvrdEn`, `CHGOff`, and the charge FET state. Use **Allow charging** to resume after the test.
  This button is manual; the cross-charge warning does not trigger it automatically.
  One dashboard-level confirmed **Ship batteries** button sets volatile `Config.SHIP`, records the command,
  then stops polling that battery so I2C does not wake it. The existing `nProtCfg` decides whether
  this means Ship, DeepShip, or DeepShip2; connect a charge source to provide a reliable wake path.
  If two selected gauges share a bus, the button becomes **Ship both batteries** and sends both
  commands back-to-back before silencing and closing the complete I2C group.
  The monitor unlocks `CommStat`, writes the datasheet-prescribed `Status = 0xFFDF`
  charge-source heartbeat every 0.5 s, then restores and relocks `CommStat`.
  It starts this independently of the slower `nPackCfg.ParEn` read so the 1.4 s
  MAX17332 timeout cannot expire during startup.
  Details: `docs/MAX17332_REGISTERS.md`. Some scalings are not yet verified
  against the datasheet; they are listed there.
- Timestamps use the Pi's system time zone, with the UTC offset in every record.
  Override with `--tz`.
- Sessions are stored like the GUI's: if an unfinished session exists the CLI
  asks to continue it; closing the prompt starts a new one. Use `--new` or
  `--resume` to skip the prompt, `--project` and `--session-name` to choose where.
- Useful options: `--i2c-interval`, `--i2c-slow-every`, `--i2c-keepalive`,
  `--sense-resistor-mohm` (fallback only), `--i2c-raw`, `--flush-interval`.
  Connected gauges are read every 1 s by default. A gauge that stops responding
  is retried with exponential backoff up to `i2c_max_backoff_s`.
- Exit codes: 0 ok, 2 bad configuration or hardware, 3 the gauge never answered.
- Export: `python3 -m logmon export RUN_DIR --kind i2c` (also `i2c_events`, `all`).
- How logs must be parsed: `docs/LOG_PARSING_REQUIREMENTS.md`.

## Starting the GUI

Run `./run_logmon_v2_rpi.sh` from a terminal on the Pi's desktop. Over SSH, use
`DISPLAY=:0 ./run_logmon_v2_rpi.sh` (X11) while a desktop session is logged in.
