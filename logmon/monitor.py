"""Shared session start/stop for `monitor` (CLI) — mirrors the GUI's session model.

Sessions live in projects (see projects.py), so a run started here can be
continued, viewed, exported and reported from the GUI and the other way round.
When an unfinished session exists the operator is asked whether to continue it.
Closing the prompt (Enter, Ctrl+C, Ctrl+D, no terminal) starts a fresh session.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import projects

DEFAULT_PROJECT = "CLI"


@dataclass
class SessionChoice:
    project_dir: Path
    session_dir: Path
    resume: bool


def _ask_default(project, session) -> str:
    print("\nUnfinished LogMon session found")
    print(f"  Project: {project.name}\n  Session: {session.name}\n"
          f"  Status:  {session.state}\n  Last update: {session.updated_at}")
    try:
        ans = input("[c] continue it   [n] start new   [e] end it and start new"
                    "   (closing this prompt starts new) > ")
    except (EOFError, KeyboardInterrupt):
        print()
        return "n"
    ans = ans.strip().lower()[:1]
    return ans if ans in ("c", "e") else "n"


def _when(ts: str) -> str:
    return (ts or "")[:16].replace("T", " ") or "-"


def choose_interactive(cfg, project_name: str | None = None, session_name: str = "",
                       ask=input, out=print) -> SessionChoice | None:
    """Menu like the GUI's project browser: pick or create a project, then
    continue an unfinished session, start a new one, or end one. Returns None
    when the operator quits (q, Ctrl+C, Ctrl+D)."""
    root = Path(cfg.out_dir)

    def prompt(text: str) -> str | None:
        try:
            return ask(text).strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            return None

    # ---- project ----
    if project_name:
        match = next((p for p in projects.list_projects(root) if p.name == project_name), None)
        project = match or projects.create_project(root, project_name)
    else:
        while True:
            found = projects.list_projects(root)
            out(f"\nProjects in {root}")
            for i, p in enumerate(found, 1):
                out(f"  {i:>2}  {p.name:<24} {len(projects.list_sessions(p.path)):>3} sessions   "
                    f"updated {_when(p.updated_at)}")
            out("   n  new project\n   q  quit")
            default = "1" if found else "n"
            ans = prompt(f"project [{default}] > ")
            if ans is None or ans.lower() in ("q", "quit"):
                return None
            ans = ans.lower() or default
            if ans == "n":
                name = prompt("new project name > ")
                if name is None:
                    return None
                if name:
                    project = projects.create_project(root, name)
                    break
                out("a project needs a name")
            elif ans.isdigit() and 1 <= int(ans) <= len(found):
                project = found[int(ans) - 1]
                break
            else:
                out("not a number in the list")
    # ---- session ----
    while True:
        busy = {r.get("session_dir"): r["pid"] for r in recorders()}
        sessions = projects.list_sessions(project.path)
        out(f"\nSessions in '{project.name}'")
        for i, s in enumerate(sessions, 1):
            note = (f"recording now (pid {busy[str(s.path)]})" if str(s.path) in busy else
                    "can be continued" if s.resumable else "ended: cannot be continued")
            out(f"  {i:>2}  {s.name:<18} {s.state:<11} started {_when(s.started_at)}   {note}")
        if not sessions:
            out("  (no sessions yet)")
        unfinished = any(s.resumable for s in sessions)
        out("   n  new session (default)" + ("\n   e  end an unfinished session" if unfinished else "") + "\n   q  quit")
        ans = prompt("session [n] > ")
        if ans is None or ans.lower() in ("q", "quit"):
            return None
        ans = ans.lower() or "n"
        if ans == "n":
            default = projects.default_session_name(project.path)
            name = session_name or prompt(f"session name [{default}] > ")
            if name is None:
                return None
            info = projects.create_session(project.path, name or default)
            return SessionChoice(project.path, info.path, False)
        if ans == "e" and unfinished:
            which = prompt("number of the session to end > ")
            if which and which.isdigit() and 1 <= int(which) <= len(sessions) and sessions[int(which) - 1].resumable:
                target = sessions[int(which) - 1]
                if str(target.path) in busy:
                    out(f"that session is being recorded by pid {busy[str(target.path)]}; use `logmon stop` first")
                else:
                    projects.update_session(target.path, "ended")
                    out(f"ended '{target.name}'")
            else:
                out("not an unfinished session")
        elif ans.isdigit() and 1 <= int(ans) <= len(sessions):
            target = sessions[int(ans) - 1]
            if str(target.path) in busy:
                out(f"'{target.name}' is being recorded by pid {busy[str(target.path)]}; use `logmon stop` first")
            elif not target.resumable:
                out(f"'{target.name}' has ended and cannot be continued; choose n for a new session")
            else:
                return SessionChoice(project.path, target.path, True)
        else:
            out("not a number in the list")


def choose_session(cfg, project_name: str = DEFAULT_PROJECT, new: bool = False,
                   resume: bool = False, session_name: str = "", interactive: bool | None = None,
                   ask=_ask_default, out=print) -> SessionChoice:
    """Pick the session to record into. Never blocks without a terminal."""
    interactive = sys.stdin.isatty() if interactive is None else interactive
    pending = [] if new else projects.unfinished_sessions(cfg.out_dir)
    if pending:
        project, session = pending[0]
        if resume:
            answer = "c"
        elif interactive:
            answer = ask(project, session)
        else:
            answer = "n"
            out(f"note: unfinished session '{session.name}' in project '{project.name}' "
                "was left as is; starting a new session (use --resume to continue it)")
        if answer == "c":
            return SessionChoice(project.path, session.path, True)
        if answer == "e":
            projects.update_session(session.path, "ended")
    elif resume:
        out("note: no unfinished session to continue; starting a new session")
    root = Path(cfg.out_dir)
    match = next((p for p in projects.list_projects(root) if p.name == project_name), None)
    project_dir = match.path if match else projects.create_project(root, project_name).path
    info = projects.create_session(project_dir, session_name)
    return SessionChoice(project_dir, info.path, False)


# ---- background recorders (`--detach`, `logmon stop`) ----------------------------------------
def state_dir() -> Path:
    """Where background recorders keep their pid file and log."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "logmon" / "recorders"


def _tag(port: str | None, mode: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]+", "-", port or mode).strip("-") or mode


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                       # a zombie is not running
        with open(f"/proc/{pid}/stat", "rb") as fh:
            return fh.read().rsplit(b")", 1)[1].split()[0] not in (b"Z", b"X")
    except (OSError, IndexError):
        return True


def recorders() -> list[dict]:
    """Running background recorders (stale pid files are removed)."""
    found = []
    d = state_dir()
    for meta in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            info = json.loads(meta.read_text())
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError):
            continue
        if _alive(pid):
            found.append({**info, "meta": str(meta)})
        else:
            meta.unlink(missing_ok=True)
    return found


def run_detached(cfg, mode, port, baud, reconnect, choice, wait_s: float = 40.0) -> int:
    """Record in the background: detach from the terminal so closing the shell
    does not stop it, and report whether the first connection came up."""
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    tag = _tag(port, mode)
    meta, log = d / f"{tag}.json", d / f"{tag}.log"
    running = [r for r in recorders() if r.get("tag") == tag]
    if running:
        print(f"error: already recording {port or mode} in the background (pid {running[0]['pid']}); "
              "stop it first with `logmon stop`", file=sys.stderr)
        return 2
    offset = log.stat().st_size if log.exists() else 0
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid:                                    # the terminal side: wait for the first status line
        os.waitpid(pid, 0)
        return _report_started(meta, log, offset, wait_s)
    code = 1
    try:                                       # daemon: new session, no terminal, output to the log
        os.setsid()
        if os.fork():
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.dup2(devnull, 0)
        os.dup2(out, 1)
        os.dup2(out, 2)
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        meta.write_text(json.dumps({
            "pid": os.getpid(), "tag": tag, "port": port, "mode": mode, "log": str(log),
            "session_dir": str(choice.session_dir) if choice else None,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}))
        code = run_monitor(cfg, mode, port, baud, reconnect, choice, status_every=5.0)
    except BaseException as exc:               # the daemon must never leave a stale pid file
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    finally:
        meta.unlink(missing_ok=True)
        os._exit(code if isinstance(code, int) else 1)


def _report_started(meta: Path, log: Path, offset: int, wait_s: float) -> int:
    deadline = time.monotonic() + wait_s
    seen = ""
    while time.monotonic() < deadline:
        time.sleep(0.5)
        try:
            with open(log, "rb") as fh:
                fh.seek(offset)
                seen = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if "error:" in seen or "state=" in seen:
            break
    info = {}
    try:
        info = json.loads(meta.read_text())
    except (OSError, ValueError):
        pass
    if not info:
        print("error: the background recorder did not start:\n" + seen.strip()[-800:], file=sys.stderr)
        return 2
    state = re.findall(r"state=(\S.*?)(?: \||$)", seen, flags=re.M)
    print(f"recording in the background (pid {info['pid']}, {info['port'] or info['mode']})")
    if info.get("session_dir"):
        print(f"  session: {info['session_dir']}")
    print(f"  log:     {info['log']}")
    if state and state[-1].startswith("CONNECTED"):
        print("  link:    connected")
    else:
        print(f"  link:    {state[-1] if state else 'not confirmed yet'}; it keeps retrying. See the log.")
    print("  stop:    logmon stop    (the session is paused and can be continued with --resume)")
    return 0


def _num(v, nd=2, unit=""):
    return "-" if not isinstance(v, (int, float)) or isinstance(v, bool) else f"{v:.{nd}f}{unit}"


def latest_summary(session_dir) -> list[str]:
    """What a session database holds right now: row counts, newest-row age and
    the latest battery readings. Reads the database read-only, so it is safe
    while the recorder is writing."""
    from . import blocks
    from .batteries import prefix, row_ids
    from .runs import decode_payload
    db = Path(session_dir) / "telemetry.sqlite3"
    if not db.is_file():
        return ["  no data file yet"]
    out = []
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            counts = dict(con.execute("SELECT kind, COUNT(*) FROM telemetry_v3 GROUP BY kind"))
            newest = con.execute("SELECT MAX(received_ms) FROM telemetry_v3").fetchone()[0]
            if blocks.has_blocks(con):
                n = blocks.count(con)
                if n:
                    counts["i2c"] = n
                last_t = con.execute("SELECT MAX(t1_ms) FROM i2c_blocks").fetchone()[0]
                newest = max([t for t in (newest, last_t) if t] or [None]) if (newest or last_t) else None
            if counts:
                out.append("  rows:   " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
            if newest:
                out.append(f"  newest: {max(0.0, time.time() - newest / 1000.0):.1f} s ago")
            row = con.execute("SELECT payload_blob FROM telemetry_v3 WHERE kind='sample' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                r = decode_payload(row[0], True)
                for b in row_ids(r) or (1, 2):
                    p = prefix(b)
                    if r.get(p + "vcell_mv") is not None:
                        out.append(f"  battery {b}: {_num((r.get(p + 'vcell_mv') or 0) / 1000.0, 3, ' V')}  "
                                   f"{_num(r.get(p + 'current_ma'), 0, ' mA')}  {_num(r.get(p + 'soc_pct'), 1, ' %')}  "
                                   f"{_num(r.get(p + 'temp_c'), 1, ' °C')}")
            row = con.execute("SELECT payload_blob FROM telemetry_v3 WHERE kind='health' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                h = decode_payload(row[0], True)
                out.append(f"  mcu:    {h.get('activity') or '-'}  up {_num((h.get('uptime_ms') or 0) / 1000.0, 0, ' s')}  "
                           f"rssi {h.get('rssi') if h.get('rssi') is not None else '-'}")
            if blocks.has_blocks(con):
                row = con.execute("SELECT data FROM i2c_blocks ORDER BY id DESC LIMIT 1").fetchone()
                latest = {}
                for r in reversed(blocks.decode(row[0]) if row else []):
                    latest.setdefault(r.get("device"), r)
            else:
                latest = {}
                for (blob,) in con.execute("SELECT payload_blob FROM telemetry_v3 WHERE kind='i2c' "
                                           "ORDER BY id DESC LIMIT 40"):
                    r = decode_payload(blob, True)
                    latest.setdefault(r.get("device"), r)
            for dev, r in sorted(latest.items(), key=lambda kv: str(kv[0])):
                out.append(f"  i2c {dev}: {_num(r.get('voltage_v'), 3, ' V')}  "
                           f"{_num((r.get('current_a') or 0) * 1000, 0, ' mA')}  {_num(r.get('soc_pct'), 1, ' %')}  "
                           f"{_num(r.get('temperature_c'), 1, ' °C')}")
        finally:
            con.close()
    except sqlite3.Error as exc:
        out.append(f"  database busy or unreadable ({exc})")
    return out


def recorder_report(info: dict, log_lines: int = 3) -> str:
    started = info.get("started") or "?"
    lines = [f"pid {info['pid']}  {info.get('port') or info.get('mode')}  started {started}"]
    if info.get("session_dir"):
        lines.append(f"  session: {info['session_dir']}")
        lines += latest_summary(info["session_dir"])
    try:
        with open(info["log"], "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - 4000))
            tail = [l for l in fh.read().decode("utf-8", "replace").splitlines() if l.strip()]
        status = [l for l in tail if "state=" in l][-log_lines:] or tail[-log_lines:]
        lines.append("  log (last status lines):")
        lines += [f"    {l[:200]}" for l in status]
    except OSError:
        lines.append("  log: not readable")
    return "\n".join(lines)


def show_status(selector: str | None = None, follow: bool = False, log_lines: int = 3,
                interval: float = 5.0, out=print) -> int:
    """Print the state of running background recorders; with `follow`, keep
    printing the recorder's log lines and the latest readings until Ctrl+C."""
    runs = recorders()
    if selector:
        runs = [r for r in runs if selector.lower() in (r.get("port") or r.get("mode") or "").lower()
                or selector.lower() in r.get("tag", "").lower()]
    if not runs:
        out("no background recorder is running (start one with `logmon ble-record --detach`)")
        return 1
    for r in runs:
        out(recorder_report(r, log_lines))
    if not follow:
        return 0
    if len(runs) > 1:
        out("several recorders are running; choose one to follow with --port")
        return 2
    info = runs[0]
    out(f"\nfollowing {info['log']} (Ctrl+C stops following, the recorder keeps running)")
    try:
        with open(info["log"], "rb") as fh:
            fh.seek(0, os.SEEK_END)
            next_summary = time.monotonic() + interval
            while _alive(int(info["pid"])):
                chunk = fh.read()
                if chunk:
                    for line in chunk.decode("utf-8", "replace").splitlines():
                        out(line[:240])
                if info.get("session_dir") and time.monotonic() >= next_summary:
                    next_summary = time.monotonic() + interval
                    out("--- " + time.strftime("%H:%M:%S"))
                    for line in latest_summary(info["session_dir"]):
                        out(line)
                time.sleep(0.5)
        out("the recorder has stopped")
    except KeyboardInterrupt:
        out("")
    return 0


def stop_recorders(selector: str | None = None, every: bool = False, wait_s: float = 20.0,
                   out=print) -> int:
    """SIGTERM background recorders (a clean stop: the session is paused). With
    several running, `selector` (part of the port or address) or `every` is needed."""
    runs = recorders()
    if selector:
        runs = [r for r in runs if selector.lower() in (r.get("port") or r.get("mode") or "").lower()
                or selector.lower() in r.get("tag", "").lower()]
    if not runs:
        out("no background recorder is running")
        return 1
    if len(runs) > 1 and not every:
        out("several recorders are running; choose one with --port or use --all:")
        for r in runs:
            out(f"  pid {r['pid']}  {r.get('port') or r.get('mode')}  started {r.get('started')}")
        return 2
    code = 0
    for r in runs:
        os.kill(int(r["pid"]), signal.SIGTERM)
        deadline = time.monotonic() + wait_s
        while _alive(int(r["pid"])) and time.monotonic() < deadline:
            time.sleep(0.2)
        if _alive(int(r["pid"])):
            out(f"pid {r['pid']} ({r.get('port') or r.get('mode')}) did not stop within {wait_s:g} s")
            code = 3
        else:
            Path(r["meta"]).unlink(missing_ok=True)
            out(f"stopped pid {r['pid']} ({r.get('port') or r.get('mode')}); session paused")
    return code


def _install_stop(stop_evt: threading.Event):
    """Ctrl+C and SIGTERM (systemd) both end the session cleanly."""
    old = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            old[sig] = signal.signal(sig, lambda *_: stop_evt.set())
        except (ValueError, OSError):        # not the main thread
            pass
    return old


def check_i2c_access(cfg) -> str | None:
    """First problem with the configured I2C bus(es), or None. Raises ValueError for bad targets."""
    from .i2c_source import resolve_targets
    for bus in sorted({b for b, _a in resolve_targets(cfg)}):
        path = f"/dev/i2c-{bus}"
        if not os.path.exists(path):
            return f"{path} not found (enable I2C, e.g. raspi-config, and check --bus/--target)"
        if not os.access(path, os.R_OK | os.W_OK):
            return f"no permission for {path} (add the user to the 'i2c' group)"
    return None


def _status_line(mode, eng, uart, i2c) -> str:
    parts = []
    if uart is not None:
        c = eng.snapshot()["counts"]
        if hasattr(uart, "decoder"):
            label = "bridge" if mode == "bridge" else "ble"
            parts.append(f"{label}: frames={c.get('bridge_frames', 0)} samples={c.get('committed', 0)} "
                         f"bad={c.get('bridge_bad_frames', 0)} bad_crc={c.get('bridge_bad_crc', 0)} "
                         f"truncated={c.get('bridge_truncated', 0)} "
                         f"bad_stored={c.get('bridge_bad_stored', 0)} "
                         f"discarded={c.get('bridge_discarded_bytes', 0)} dropped={uart.dropped} "
                         f"state={eng.conn_state}")
        else:
            parts.append(f"uart: committed={c.get('committed', 0)} incomplete={c.get('incomplete', 0)} "
                         f"dropped={uart.dropped} state={eng.conn_state}")
    if i2c is not None:
        for d in i2c.status()["devices"]:
            last = d["last"] or {}
            vals = " ".join(f"{label}={last[k]}" for label, k in
                            (("V", "voltage_v"), ("I", "current_a"), ("T", "temperature_c"), ("SOC", "soc_pct"))
                            if last.get(k) is not None)
            parts.append(f"i2c {d['device']} (bus {d['bus']} 0x{d['address']:02X}): {d['state']} {vals} "
                         f"stored={d['stored']} repeats={d['suppressed']}"
                         + (f" failures={d['failures']} ({d['last_error']})" if d["failures"] else ""))
    return " | ".join(parts)


def preflight(cfg, mode: str, port: str | None) -> int | None:
    """Validate configuration and hardware before any session is created.
    Returns an exit code on failure, None when ready."""
    use_uart, use_i2c = mode in ("uart", "bridge", "both"), mode in ("i2c", "both")
    if use_uart and not port:
        print(f"error: --port is required for {mode} mode", file=sys.stderr)
        return 2
    if use_i2c:
        if cfg.i2c_interval_s <= 0:
            print("error: --i2c-interval must be positive", file=sys.stderr)
            return 2
        if not cfg.write_files:
            print("error: I2C monitoring needs session files (drop --no-files)", file=sys.stderr)
            return 2
        try:
            from .drivers import HARDWARE
            problem = check_i2c_access(cfg) if cfg.i2c_driver in HARDWARE else None
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if problem and mode == "i2c":
            print(f"error: {problem}", file=sys.stderr)
            return 2
        if problem:
            print(f"warning: {problem}; continuing with UART only until it appears", file=sys.stderr)
    if use_uart:
        from .live import require_transport
        try:
            require_transport(port)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    return None


def run_monitor(cfg, mode: str, port: str | None, baud: int, reconnect: bool,
                choice: SessionChoice | None, status_every: float = 10.0,
                stop_evt: threading.Event | None = None) -> int:
    """Run until stopped. Exit codes: 0 ok, 2 bad configuration/hardware, 3 I2C never answered."""
    from .engine import Engine
    from .sink import Sink
    use_uart, use_i2c = mode in ("uart", "bridge", "both"), mode in ("i2c", "both")
    if use_uart:
        from .live import session_type_for
    sink = eng = uart = i2c = None
    try:
        if choice is not None:
            info = projects.session_info(choice.session_dir)
            sink = Sink(cfg, f"project {choice.project_dir.name}", session_dir=choice.session_dir,
                        resume=choice.resume, project=str(choice.project_dir),
                        session_id=info.session_id, session_name=info.name)
            projects.update_session(choice.session_dir, "active")
        if use_uart:
            eng = Engine(cfg, sink)
            if choice is not None and choice.resume:
                from .runs import LoadJob
                print(f"continuing '{info.name}': loading earlier data ...")
                job = LoadJob(eng, choice.session_dir).start()
                job.done_evt.wait()
                if job.error:
                    raise RuntimeError(f"could not load the session ({job.error}); use --new to start fresh")
            session_type = session_type_for(port, bridge=mode == "bridge")
            uart = session_type(cfg, eng, port, baud, reconnect)
        if use_i2c:
            from .i2c_source import I2CGroup, resolve_targets
            i2c = I2CGroup(cfg, sink, resolve_targets(cfg))
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if sink is not None:
            sink.close()
        return 2

    stop = stop_evt or threading.Event()
    _install_stop(stop)
    where = f"session {info.name} in {choice.session_dir}" if choice else "not recording (--no-files)"
    print(f"monitoring {mode}: {where}. Ctrl+C to stop (the session can be continued later).")
    if uart is not None:
        uart.start()
    if i2c is not None:
        i2c.start()
    try:
        while not stop.wait(status_every):
            print(_status_line(mode, eng, uart, i2c), flush=True)
    finally:
        if i2c is not None:
            i2c.stop()
        if uart is not None:
            uart.stop()                          # pauses the engine, closes the sink
        elif sink is not None:
            sink.set_state("paused")
            sink.close()
        if choice is not None:
            projects.update_session(choice.session_dir, "paused")
    if eng is not None:
        print(eng.report())
    if i2c is not None and mode == "i2c" and i2c.status()["samples"] == 0:
        print("error: the MAX17332 never answered during this session", file=sys.stderr)
        return 3
    return 0
