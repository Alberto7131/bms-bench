"""Command line: logmon [ports|replay|live|runs|report|gui|test].

Without a command the desktop GUI starts. Settings come from
%APPDATA%\\logmon\\settings.json (or --settings), overridden by flags.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import __version__
from .drivers import DRIVERS
from .config import Config, check_tz, load_config

# flag dest -> Config field
OVERRIDES = {"i2c_driver": "i2c_driver", 
    "out": "out_dir", "tz": "tz", "timeout": "group_timeout_s",
    "hb_timeout": "heartbeat_timeout_s", "sample_deadline_ms": "sample_deadline_ms",
    "max_mb": "max_file_mb", "history": "history", "plot_points": "plot_points",
    "elf": "elf", "addr2line": "addr2line", "write_files": "write_files",
    "forensic_log": "forensic_log",
    "reset_silence": "reset_on_silence_s", "auto_reset": "auto_reset",
    "bus": "i2c_bus", "address": "i2c_address", "i2c_interval": "i2c_interval_s",
    "sense_resistor_mohm": "i2c_sense_resistor_mohm", "i2c_keepalive": "i2c_keepalive_s", "i2c_slow_every": "i2c_slow_every",
    "i2c_heartbeat": "i2c_heartbeat_s",
    "i2c_heartbeat_trace": "i2c_heartbeat_trace",
    "flush_interval": "flush_interval_s", "i2c_raw": "i2c_raw",
}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="logmon", description=f"logmon {__version__}: nRF54L15 "
                                 "battery rig monitor and analysis workbench")
    ap.add_argument("--version", action="version", version=f"logmon {__version__}")
    sub = ap.add_subparsers(dest="cmd")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--settings", help="settings JSON file (default: %%APPDATA%%\\logmon\\settings.json)")
    common.add_argument("--out", type=Path, help="output folder for run folders")
    common.add_argument("--tz", help="IANA time zone (default: the Pi system time zone)")
    common.add_argument("--timeout", type=float, help="incomplete sample group timeout, s")
    common.add_argument("--hb-timeout", type=float, help="MCU heartbeat timeout, s")
    common.add_argument("--sample-deadline-ms", type=int)
    common.add_argument("--max-mb", type=float, help="file rotation size, MB")
    common.add_argument("--history", type=int, help="table rows kept in memory")
    common.add_argument("--plot-points", type=int, help="sample store capacity")
    common.add_argument("--elf", help="matching zephyr.elf for crash symbols")
    common.add_argument("--addr2line", help="path to arm-zephyr-eabi-addr2line")
    common.add_argument("--no-files", dest="write_files", action="store_const", const=False,
                        help="write nothing to disk")
    common.add_argument("--forensic-log", dest="forensic_log", action="store_const", const=True,
                        help="also capture raw/CSV/JSONL forensic files")
    common.add_argument("--bus", type=int, help="Linux I2C bus number")
    common.add_argument("--address", type=lambda x: int(x, 0), help="MAX17332 7-bit I2C address")
    common.add_argument("--i2c-interval", type=float, help="I2C sample interval in seconds")
    common.add_argument("--i2c-heartbeat", type=float,
                        help="MAX17332 AllowChgB heartbeat interval in seconds (default 0.5)")
    common.add_argument("--i2c-heartbeat-trace", dest="i2c_heartbeat_trace",
                        action="store_const", const=True,
                        help="log every heartbeat write and register read-back")
    common.add_argument("--sense-resistor-mohm", type=float)
    common.add_argument("--target", action="append", metavar="BUS:ADDR",
                        help="BMS to read, e.g. 1:0x36 (repeat once per battery); "
                             "'auto' uses every BMS found by a scan")
    common.add_argument("--driver", dest="i2c_driver", choices=sorted(DRIVERS),
                        help="BMS driver for the targets (default max17332; 'sim' = simulated "
                             "batteries, no hardware: one per --target)")
    common.add_argument("--i2c-slow-every", type=int, help="read averages/capacity/protection every N I2C samples (0 = never)")
    common.add_argument("--i2c-keepalive", type=float, help="repeat an unchanged I2C reading every N s (0 = every sample)")
    common.add_argument("--flush-interval", type=float, help="database commit interval, s")
    common.add_argument("--i2c-raw", dest="i2c_raw", action="store_const", const=True,
                        help="retain raw I2C register words")
    sub.add_parser("ports", help="list serial ports")
    bs = sub.add_parser("ble-scan", help="list nearby BLE devices (use the ble:ADDRESS shown as --port)")
    bs.add_argument("--timeout", type=float, default=5.0, help="scan time, s")
    bs.add_argument("--all", action="store_true", help="include devices without a name")
    sub.add_parser("devices", parents=[common], help="list available I2C device nodes")
    sc = sub.add_parser("scan", help="read-only scan: list the I2C addresses that answer and mark the MAX17332 BMS")
    sc.add_argument("--bus", type=int, action="append", help="bus to scan (repeatable; default: all)")
    sc.add_argument("--candidates", default="0x36,0x76,0x32,0x72",
                    help="primary addresses to test for a MAX17332, comma separated "
                         "(default 0x36,0x76,0x32,0x72)")
    sc.add_argument("--bms-only", action="store_true", help="show only the BMS addresses")
    sc.add_argument("--json", action="store_true", help="machine-readable output")
    sc.add_argument("--require-bms", action="store_true", help="exit 3 when no MAX17332 is found")
    sub.add_parser("check", parents=[common], help="probe the configured MAX17332 read-only")
    r = sub.add_parser("replay", parents=[common], help="parse a saved log (raw.log or Zephyr text)")
    r.add_argument("logfile", type=Path)
    sess = argparse.ArgumentParser(add_help=False)
    sess.add_argument("--project", help="project to record into (default: CLI)")
    sess.add_argument("--session-name", help="name of the new session")
    sess.add_argument("--new", action="store_true", help="always start a new session (no prompt)")
    sess.add_argument("--resume", action="store_true", help="continue the latest unfinished session (no prompt)")
    sess.add_argument("-y", "--yes", action="store_true",
                      help="ask nothing: a new session in --project (default CLI); unfinished ones are left as is")
    lv = sub.add_parser("live", parents=[common, sess], help="record live from a UART")
    lv.add_argument("--port", required=True, help="serial device, or ble:ADDRESS for BLE (see ble-scan)")
    lv.add_argument("--baud", type=int, default=115200)
    lv.add_argument("--no-reconnect", action="store_true")
    lv.add_argument("--no-auto-reset", dest="auto_reset", action="store_const", const=False,
                    help="never send the DK reset on silence")
    lv.add_argument("--reset-silence", type=float, help="silence before an auto reset, s")
    mon = sub.add_parser("monitor", parents=[common, sess], help="monitor UART, Bridge, I2C, or both")
    mon.add_argument("--mode", choices=("uart", "bridge", "i2c", "both"), default="uart")
    mon.add_argument("--port", help="UART device (or ble:ADDRESS) for uart/both; USB serial device for bridge")
    mon.add_argument("--baud", type=int, default=115200)
    mon.add_argument("--no-reconnect", action="store_true")
    mon.add_argument("--detach", action="store_true",
                     help="keep recording in the background after this shell closes (stop with `logmon stop`)")
    br = sub.add_parser("ble-record", parents=[common, sess],
                        help="scan for BLE devices, pick one and record from it")
    br.add_argument("--mode", choices=("uart", "both"), default="uart", help="both = BLE plus I2C (see --target)")
    br.add_argument("--scan-time", type=float, default=5.0, help="scan time, s")
    br.add_argument("--all", action="store_true", help="list devices without a name too")
    pick = br.add_mutually_exclusive_group()
    pick.add_argument("--select", type=int, metavar="N", help="take device number N of the list, no prompt")
    pick.add_argument("--name", help="take the device advertising this name, no prompt")
    pick.add_argument("--ble-address", help="skip the scan and connect to this BLE address")
    br.add_argument("--no-reconnect", action="store_true")
    br.add_argument("--detach", action="store_true",
                    help="keep recording in the background after this shell closes (stop with `logmon stop`)")
    ss = sub.add_parser("status", help="show what the background recorders are doing right now")
    ss.add_argument("--port", help="only the recorder whose port/address contains this text")
    ss.add_argument("-f", "--follow", action="store_true", help="keep printing the log and latest readings (Ctrl+C leaves it running)")
    ss.add_argument("--lines", type=int, default=3, help="status lines to show from the log")
    st = sub.add_parser("stop", help="stop background recorders (the session is paused, not lost)")
    st.add_argument("--port", help="only the recorder whose port/address contains this text")
    st.add_argument("--all", action="store_true", help="stop every background recorder")
    ex = sub.add_parser("export", help="complete CSV of a run (every row, every column)")
    ex.add_argument("run_dir", type=Path, help="a run_* folder")
    ex.add_argument("--kind", choices=("samples", "health", "flow", "incidents", "i2c", "i2c_events", "i2c_controls", "bridge_frames", "bridge_damaged", "all"), default="samples")
    ex.add_argument("--out", type=Path, help="output file (one kind) or folder (all); default: the run folder")
    ex.add_argument("--split", action="store_true", help="split into 1,000,000-row parts for Excel")
    rn = sub.add_parser("runs", parents=[common], help="list saved runs")
    g = sub.add_parser("gui", parents=[common], help="desktop application (default)")
    g.add_argument("--replay", type=Path, help="open this log file at start")
    g.add_argument("--run", type=Path, help="open this run folder at start")
    rp = sub.add_parser("report", parents=[common], help="analyse a log file or a run folder")
    rp.add_argument("source", type=Path, help="raw.log / Zephyr text file, or a run_* folder")
    rp.add_argument("--html", type=Path, help="write a self-contained HTML report")
    rp.add_argument("--json", type=Path, help="write the analysis bundle as JSON")
    rp.add_argument("--axis", choices=("auto", "time", "uptime"), default="auto")
    sub.add_parser("test", help="run the test suite (source checkout only)")
    return ap


def config_from_args(a) -> Config:
    cfg = load_config(Path(a.settings) if getattr(a, "settings", None) else None)
    for dest, field_name in OVERRIDES.items():
        v = getattr(a, dest, None)
        if v is not None:
            setattr(cfg, field_name, v)
    err = check_tz(cfg.tz)
    if err:
        print(f"warning: {err}; local times fall back to a fixed offset", file=sys.stderr)
    return cfg


def cmd_ports(_a) -> int:
    from .live import list_serial_ports
    try:
        ports = list_serial_ports()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for dev, desc in ports:
        print(dev, "-", desc)
    if not ports:
        print("no serial ports found")
    return 0


def cmd_ble_scan(a) -> int:
    from . import ble
    try:
        devices = ble.scan(a.timeout, only_named=not a.all)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for d in devices:
        print(d.label())
    if not devices:
        print("no BLE devices found")
    return 0


def cmd_replay(a) -> int:
    from .replay import replay_file
    cfg = config_from_args(a)
    if not a.logfile.is_file():
        print(f"error: {a.logfile} not found", file=sys.stderr)
        return 2
    replay_file(cfg, a.logfile)
    return 0


def cmd_devices(a) -> int:
    import glob
    paths = sorted(glob.glob("/dev/i2c-[0-9]*"))
    print("\n".join(paths) if paths else "no I2C device nodes found")
    return 0


def apply_targets(a, cfg) -> int | None:
    """Fill cfg.i2c_targets from --target (or a scan). Returns an exit code on error."""
    from .i2c_source import format_targets, parse_targets
    given = getattr(a, "target", None)
    if not given:
        return None
    try:
        if [t.lower() for t in given] == ["auto"]:
            from .i2c_scan import scan_all
            found = [(h.bus, h.address) for h in scan_all()[0] if h.bms]
            if not found:
                print("error: --target auto found no MAX17332 on any bus (try `logmon scan`)", file=sys.stderr)
                return 2
            targets = found
        else:
            targets = parse_targets(",".join(given))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    cfg.i2c_targets = format_targets(targets)
    print(f"I2C targets: {cfg.i2c_targets}")
    return None


def cmd_scan(a) -> int:
    from .i2c_scan import list_buses, scan_all
    try:
        candidates = tuple(int(x, 0) for x in a.candidates.split(",") if x.strip())
    except ValueError:
        print("error: --candidates must be numbers such as 0x36,0x37", file=sys.stderr)
        return 2
    buses = a.bus if a.bus else list_buses()
    if not buses:
        print("error: no /dev/i2c-* buses found (enable I2C, e.g. raspi-config)", file=sys.stderr)
        return 2
    hits, errors = scan_all(buses, candidates)
    shown = [h for h in hits if h.bms] if a.bms_only else hits
    if a.json:
        print(json.dumps({"devices": [{"bus": h.bus, "address": f"0x{h.address:02x}", "bms": h.bms,
                                       "note": h.note} for h in shown],
                          "errors": {str(b): e for b, e in errors.items()}}, indent=2))
    else:
        for b in buses:
            here = [h for h in shown if h.bus == b]
            if b in errors:
                print(f"bus {b} (/dev/i2c-{b}): cannot open: {errors[b]}")
                continue
            print(f"bus {b} (/dev/i2c-{b}): " + (f"{len(here)} device(s)" if here else "no devices"))
            for h in here:
                print(f"  {'*' if h.bms else ' '} {h.label}")
        bms = [h for h in hits if h.bms]
        print("BMS (MAX17332): " + (", ".join(f"bus {h.bus} 0x{h.address:02X}" for h in bms) if bms else "none found")
              + "   (* = BMS)")
    if errors and len(errors) == len(buses):
        return 2
    return 3 if a.require_bms and not any(h.bms for h in hits) else 0


def cmd_check(a) -> int:
    cfg = config_from_args(a)
    bad = apply_targets(a, cfg)
    if bad is not None:
        return bad
    from . import drivers
    from .i2c_source import resolve_targets
    rows, failed = [], False
    try:
        targets = resolve_targets(cfg)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for number, (bus_no, address) in enumerate(targets, 1):
        try:
            gauge = drivers.make(cfg.i2c_driver, cfg, bus_no, address, number)
            try:
                row = {"probe": gauge.probe(), **gauge.sample(cfg.i2c_raw, slow=True)}
            finally:
                gauge.close()
            rows.append({"bus": bus_no, "address": f"0x{address:02x}", **row})
        except (OSError, ValueError) as exc:
            print(f"error: {cfg.i2c_driver} check failed on bus {bus_no} 0x{address:02x}: {exc}", file=sys.stderr)
            failed = True
    if rows:
        print(json.dumps(rows[0] if len(rows) == 1 else rows, indent=2, sort_keys=True))
    return 2 if failed else 0


def cmd_monitor(a) -> int:
    """Record UART, I2C or both into a project session (same model as the GUI)."""
    from .monitor import DEFAULT_PROJECT, choose_session, preflight, run_monitor
    cfg = config_from_args(a)
    bad = apply_targets(a, cfg) if a.mode != "uart" else None
    if bad is None:
        bad = preflight(cfg, a.mode, a.port)
    if bad is not None:
        return bad
    choice = None
    if cfg.write_files:
        if sys.stdin.isatty() and not (a.new or a.resume or a.yes):
            from .monitor import choose_interactive
            choice = choose_interactive(cfg, a.project, a.session_name or "")
            if choice is None:
                print("cancelled")
                return 1
        else:
            choice = choose_session(cfg, a.project or DEFAULT_PROJECT, a.new, a.resume, a.session_name or "")
    if getattr(a, "detach", False):
        from .monitor import run_detached
        return run_detached(cfg, a.mode, a.port, a.baud, not a.no_reconnect, choice)
    return run_monitor(cfg, a.mode, a.port, a.baud, not a.no_reconnect, choice)


def _print_ble_list(devices) -> None:
    print(f"\n{'#':>3}  {'name':<22} {'address':<19} {'signal':>8}  NUS")
    for i, d in enumerate(devices, 1):
        rssi = f"{d.rssi} dBm" if d.rssi is not None else "-"
        print(f"{i:>3}  {(d.name or '(no name)')[:22]:<22} {d.address:<19} {rssi:>8}  {'yes' if d.nus else ''}")


def _pick_ble(a) -> str | None:
    """Scan, list, and choose a device; returns the ble:ADDRESS port or None."""
    from . import ble
    interactive = sys.stdin.isatty()
    while True:
        print(f"scanning for BLE devices ({a.scan_time:g} s) ...", flush=True)
        devices = ble.scan(a.scan_time, only_named=not a.all)
        if not devices:
            print("no BLE devices found. Is the target powered and advertising?", file=sys.stderr)
            if not interactive:
                return None
        else:
            _print_ble_list(devices)
        if a.name:
            hit = [d for d in devices if d.name == a.name]
            if not hit:
                print(f"error: no device named {a.name!r} in the list", file=sys.stderr)
                return None
            return hit[0].port
        if a.select is not None:
            if not 1 <= a.select <= len(devices):
                print(f"error: --select {a.select} is outside the list (1-{len(devices)})", file=sys.stderr)
                return None
            return devices[a.select - 1].port
        if not interactive:
            print("error: no terminal to ask on; use --select N, --name NAME or --ble-address", file=sys.stderr)
            return None
        default = next((i for i, d in enumerate(devices, 1) if d.nus), None)
        prompt = f"select a device number{f' [{default}]' if default else ''}, r = rescan, q = quit > "
        try:
            ans = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if ans in ("q", "quit"):
            return None
        if ans in ("r", "rescan"):
            continue
        if not ans and default:
            return devices[default - 1].port
        if ans.isdigit() and 1 <= int(ans) <= len(devices):
            return devices[int(ans) - 1].port
        print("not a number in the list")


def cmd_ble_record(a) -> int:
    """Scan, choose a BLE device, then record from it like `monitor --port ble:ADDRESS`."""
    from . import ble
    try:
        ble.require_bleak()
        port = ble.PREFIX + a.ble_address if a.ble_address else _pick_ble(a)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not port:
        return 1
    a.port, a.baud = port, 115200
    print(f"selected {port}")
    return cmd_monitor(a)


def cmd_status(a) -> int:
    from .monitor import show_status
    return show_status(a.port, a.follow, a.lines)


def cmd_stop(a) -> int:
    from .monitor import stop_recorders
    return stop_recorders(a.port, a.all)


def cmd_live(a) -> int:
    a.mode = "uart"
    return cmd_monitor(a)


def cmd_export(a) -> int:
    from .exporting import EXCEL_ROWS, KINDS, export_kind
    if not (a.run_dir / "telemetry.sqlite3").is_file():
        print(f"error: {a.run_dir} is not a run folder (telemetry.sqlite3 missing)", file=sys.stderr)
        return 2
    kinds = list(KINDS) if a.kind == "all" else [a.kind]
    for kind in kinds:
        if a.out is None:
            out = a.run_dir / f"export_{kind}.csv"
        elif a.kind == "all" or a.out.is_dir():
            a.out.mkdir(parents=True, exist_ok=True)
            out = a.out / f"{a.run_dir.name}_{kind}.csv"
        else:
            out = a.out
        files = export_kind(a.run_dir, kind, out, EXCEL_ROWS if a.split else None)
        print(f"{kind}: " + (", ".join(str(f) for f in files) if files else "(no rows)"))
    return 0


def cmd_runs(a) -> int:
    from .fmt import dur
    from .runs import list_runs
    cfg = config_from_args(a)
    rows = list_runs(cfg.out_dir)
    if not rows:
        print(f"no runs in {cfg.out_dir}")
        return 0
    print(f"{'run':<26} {'started':<26} {'duration':>12} {'samples':>9} "
          f"{'incidents':>9} {'crashes':>7} {'MB':>8}")
    for r in rows:
        print(f"{r.name:<26} {r.started_at or '-':<26} {dur(r.duration_s):>12} {r.samples:>9} "
              f"{r.incidents:>9} {r.crashes:>7} {r.size_bytes / 1e6:>8.1f}")
    return 0


def cmd_report(a) -> int:
    from .analysis.report import build_report, render_html, render_json, render_text
    from .config import get_tz
    from .engine import Engine
    from .replay import ReplayJob
    from .runs import LoadJob
    cfg = config_from_args(a)
    cfg.write_files = False
    eng = Engine(cfg)
    if a.source.is_dir():
        job = LoadJob(eng, a.source)
    elif a.source.is_file():
        job = ReplayJob(cfg, eng, a.source)
    else:
        print(f"error: {a.source} not found", file=sys.stderr)
        return 2
    job.run()
    if job.error:
        print(f"error: {job.error}", file=sys.stderr)
        return 2
    rep = build_report(eng, cfg, a.axis)
    print(render_text(rep))
    if a.json:
        a.json.write_text(render_json(rep), encoding="utf-8")
        print(f"JSON written to {a.json}")
    if a.html:
        a.html.write_text(render_html(rep, eng.series.view(a.axis), cfg, get_tz(cfg.tz)),
                          encoding="utf-8")
        print(f"HTML written to {a.html}")
    return 0


TESTS_DIR = Path(__file__).resolve().parents[1] / "tests"   # repo/tests next to repo/logmon; absent in a pipx install


def cmd_test(_a) -> int:
    tests = TESTS_DIR
    if not tests.is_dir():
        print("tests are not bundled with this build", file=sys.stderr)
        return 2
    import pytest
    return int(pytest.main([str(tests), "-q"]))


def cmd_gui(a) -> int:
    try:
        from .gui.app import run_gui
    except ImportError as exc:
        print(f"error: the desktop GUI needs PySide6 and pyqtgraph ({exc})", file=sys.stderr)
        return 2
    cfg = config_from_args(a)
    return run_gui(cfg, str(a.replay or ""), str(a.run or ""))


def gui_main() -> int:
    """Entry point of logmon-gui.exe / the logmon-gui script."""
    return main(["gui"] + sys.argv[1:])


COMMANDS = {"ports": cmd_ports, "ble-scan": cmd_ble_scan, "ble-record": cmd_ble_record, "stop": cmd_stop, "status": cmd_status, "replay": cmd_replay, "live": cmd_live, "export": cmd_export,
            "runs": cmd_runs, "report": cmd_report, "gui": cmd_gui, "test": cmd_test,
            "devices": cmd_devices, "scan": cmd_scan, "check": cmd_check, "monitor": cmd_monitor}


def _safe_console() -> None:
    """A legacy Windows console (cp1252) cannot encode ≈, ● or Ω; replace
    such characters instead of crashing mid-report."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None) -> int:
    _safe_console()
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = build_parser()
    a = ap.parse_args(argv or ["gui"])
    return COMMANDS[a.cmd](a)
