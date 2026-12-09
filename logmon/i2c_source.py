"""MAX17332 sampling thread: one source, one health state, bounded logging.

The thread never blocks the UART source and never raises. Failures back off
exponentially up to `i2c_max_backoff_s`; after `i2c_down_after` consecutive
failures the source is "down" and is re-probed at the slow rate. State changes
are stored as `i2c_event` records so a PC import can see gaps and their cause.
Unchanged readings are suppressed (a `repeat` count on the next stored row
keeps the log lossless) except for a periodic keepalive.
"""
from __future__ import annotations

import os
from contextlib import ExitStack
import threading
import time
from collections import deque
from datetime import datetime

from . import drivers
from .batteries import SOFT_LIMIT, device_number
from .drivers import CHARGE_HEARTBEAT, FAST_CAPACITY, HOST_CONTROL, SHIP_MODE, UnsupportedControl
from .max17332 import I2CError

DATA_KIND = "i2c"
EVENT_KIND = "i2c_event"
_VALUE_KEYS = ("voltage_v", "current_a", "temperature_c", "soc_pct",
               "current_ua", "avg_current_ua", "current_rep_ua", "ichg_term_a",
               "rep_cap_mah", "full_cap_mah", "fault_flags", "hprot_cfg2", "comm_stat", "nprot_cfg")


GUI_MAX_DEVICES = 2                 # the dashboard shows two battery cards until Phase 2; the core has no limit
HEARTBEAT_RETRY_FAILURES = 1        # keep the heartbeat on schedule through one failed transaction


def parse_targets(text: str) -> list[tuple[int, int]]:
    """'1:0x36,3:0x36' -> [(1, 0x36), (3, 0x36)]. Any number, no duplicates."""
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            bus, addr = part.split(":")
            target = (int(bus, 0), int(addr, 0))
        except ValueError:
            raise ValueError(f"bad I2C target {part!r}; use BUS:ADDRESS, e.g. 1:0x36") from None
        if not 0 <= target[0] <= 255 or not 0x03 <= target[1] <= 0x77:
            raise ValueError(f"I2C target {part!r} is out of range")
        if target in out:
            raise ValueError(f"I2C target {part!r} is listed twice")
        out.append(target)
    return out


def format_targets(targets) -> str:
    return ",".join(f"{b}:0x{a:02X}" for b, a in targets)


def resolve_targets(cfg) -> list[tuple[int, int]]:
    """Configured targets, or the single legacy bus/address pair."""
    return parse_targets(getattr(cfg, "i2c_targets", "")) or [(cfg.i2c_bus, cfg.i2c_address)]


class SeqCounter:
    """Session-wide sequence for I2C rows, shared by every device."""

    def __init__(self, start: int = 0):
        self._n, self._lock = start, threading.Lock()

    def next(self) -> int:
        with self._lock:
            self._n += 1
            return self._n


def resume_seq(sink) -> int:
    """Continue numbering when a session is resumed."""
    try:
        return sink.max_i2c_seq()
    except Exception:
        return 0


def other_bus_users() -> list[dict]:
    """Other running LogMon processes that may talk to the gauges.

    A second process that sends the charge heartbeat keeps charging allowed
    whatever this one does, so "Allow charging: off" cannot take effect while
    it runs. Stopped (T) and zombie processes are ignored. Only /proc is read.
    """
    found = []
    me = os.getpid()
    try:
        pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return found
    for pid in pids:
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                args = fh.read().decode("utf-8", "replace").split("\0")
            with open(f"/proc/{pid}/stat", "rb") as fh:
                state = fh.read().decode("utf-8", "replace").rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            continue
        if state in ("T", "t", "Z", "X") or "logmon" not in args:
            continue
        rest = args[args.index("logmon") + 1:]
        if rest[:1] == ["monitor"]:
            mode = rest[rest.index("--mode") + 1] if "--mode" in rest[:-1] else "uart"
            if mode in ("i2c", "both"):
                found.append({"pid": pid, "kind": "monitor"})
        elif rest[:1] == ["gui"]:
            found.append({"pid": pid, "kind": "gui"})
    return found


class I2CSource:
    def __init__(self, cfg, sink, gauge=None, log=print, bus=None, address=None,
                 device="bat1", seq: SeqCounter | None = None, on_sample=None):
        self.cfg, self.sink, self.log = cfg, sink, log
        self.bus_no = cfg.i2c_bus if bus is None else bus
        self.address = cfg.i2c_address if address is None else address
        self.device = device
        self.on_sample = on_sample
        if gauge is None:                    # notices drained by _run
            gauge = drivers.make(getattr(cfg, "i2c_driver", "max17332") or "max17332", cfg,
                                 self.bus_no, self.address, device_number(device) or 1)
        self.gauge = gauge
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._run, name="logmon-i2c", daemon=True)
        self.lock = threading.Lock()
        self.io_lock = threading.Lock()
        self.state = "starting"            # starting | ok | retrying | down | ship_pending
        self.failures = 0
        self.ok_count = self.stored = self.suppressed = 0
        self.last_success_wall: str | None = None
        self.last_success_mono: float | None = None
        self.last_error = ""
        self.recent_errors: deque[str] = deque(maxlen=20)      # bounded
        self.last_row: dict | None = None
        self.charge_control: dict | None = None
        # RepCap is a slow register (about every i2c_slow_every samples), so keep
        # the newest value and its age for the charge balancer.
        self.rep_cap: tuple[float, float] | None = None     # (mAh, monotonic time)
        self.soc_pct: float | None = None
        self.fast_cap = False              # balancer on: read RepCap every sample
        # The charge heartbeat starts OFF on every start/connect/resume: it is
        # sent only after the user (or the balancer they switched on) allows
        # charging for this battery. With nPackCfg.ParEn=1 the gauge blocks
        # charging 1.4 s after the last heartbeat; with ParEn=0 the heartbeat
        # does not control charging at all.
        self.charge_enabled: bool = False
        self.seqc = seq or SeqCounter(resume_seq(sink))
        self._last_key = None
        self._last_store = -1e9
        self._repeat = 0
        self._cycle = 0
        self._last_log = -1e9
        self._last_charge_heartbeat = -1e9
        self._last_sample = -1e9
        self._heartbeat_suppressed_logged = False
        self._heartbeat_off_at: float | None = None       # when the GUI stopped our heartbeat
        self._pending_repeat: tuple | None = None         # newest suppressed (row, wall, mono)
        self.ship_requested = False
        self.ship_result: dict | None = None

    # ---- lifecycle ---------------------------------------------------------
    def start(self):
        self.thread.start()
        return self

    def stop(self, timeout: float = 3.0):
        self.stop_evt.set()
        if self.thread.is_alive():
            self.thread.join(timeout)
        if self.thread.is_alive():
            raise RuntimeError("I2C worker is still stopping; resources remain open")
        self._flush_repeat()
        try:
            with self.io_lock:
                drivers.close(self.gauge)
        except Exception:
            pass

    def status(self) -> dict:
        with self.lock:
            return {"device": self.device, "bus": self.bus_no, "address": self.address,
                    "state": self.state, "failures": self.failures, "samples": self.ok_count,
                    "stored": self.stored, "suppressed": self.suppressed,
                    "last_success": self.last_success_wall, "last_error": self.last_error,
                    "sample_age_s": (time.monotonic() - self.last_success_mono
                                     if self.last_success_mono is not None else None),
                    "sample_interval_s": self.cfg.i2c_interval_s,
                    "charge_control": dict(self.charge_control) if self.charge_control else None,
                    "charge_enabled": self.charge_enabled,
                    "rep_cap_mah": self.rep_cap[0] if self.rep_cap else None,
                    "rep_cap_age_s": time.monotonic() - self.rep_cap[1] if self.rep_cap else None,
                    "soc_pct": self.soc_pct,
                    "ship_requested": self.ship_requested,
                    "ship_result": dict(self.ship_result) if self.ship_result else None,
                    "heartbeat": self._heartbeat_status(),
                    "last": dict(self.last_row) if self.last_row else None}

    def _heartbeat_status(self) -> dict:
        """This process's heartbeat: on/off, seconds since the last one, and
        seconds since it was switched off (None while on). `sending` is True
        only while the gauge responds and a heartbeat went out recently, so a
        stale or failing gauge is never shown as receiving it."""
        now = time.monotonic()
        on = self.charge_enabled is True and self.cfg.i2c_heartbeat_s > 0
        sent = self._last_charge_heartbeat
        age = now - sent if sent > -1e8 else None
        sending = bool(on and self.state == "ok" and age is not None
                       and age <= max(1.4, 2 * self.cfg.i2c_heartbeat_s))
        return {"on": on, "sending": sending, "interval_s": self.cfg.i2c_heartbeat_s,
                "age_s": age,
                "off_s": now - self._heartbeat_off_at if self._heartbeat_off_at is not None else None}

    def _parallel_enabled(self) -> bool | None:
        par = getattr(self.gauge, "parallel_enabled", None)
        if par is None:
            with self.lock:
                par = (self.charge_control or {}).get("parallel_enabled")
        return par

    def enable_host_control(self) -> dict:
        return self._charge_command(False, host=True)

    def disable_host_control(self) -> dict:
        return self._charge_command(False, host=False)

    def set_charge_allowed(self, allowed: bool) -> dict:
        return self._charge_command(bool(allowed))

    def _charge_command(self, allowed: bool, host: bool | None = None) -> dict:
        """Host-control changes write the gauge. A charge command (host None)
        only starts or stops this process's heartbeat; CHGOff is never written."""
        with self.io_lock:
            if self.ship_requested or self.stop_evt.is_set():
                raise RuntimeError("I2C source is suspended")
            if host is None:
                return self._heartbeat_command(bool(allowed))
            self._require(HOST_CONTROL, "host control")
            # Keep the heartbeat stopped if a partially applied command fails.
            self.charge_enabled = False
            self._heartbeat_off_at = time.monotonic()
            with self.lock:
                self.charge_control = None
            # Host-control changes always leave this process's heartbeat off.
            result = (self.gauge.enable_host_control() if host is True
                      else self.gauge.disable_host_control())
            with self.lock:
                self.charge_control = dict(result)
            self._heartbeat_suppressed_logged = False
        self.sink.record("i2c_control", {"v": 1, "source": self.source_name,
                         "device": self.device, "bus": self.bus_no,
                         "address": f"0x{self.address:02X}",
                         "control": ("host_control" if host is True else "host_control_off"
                                     if host is False else "charge"),
                         "allowed": allowed, **result}, datetime.now(self.sink.tz))
        self.sink.flush(True)
        return result

    def _heartbeat_command(self, allowed: bool) -> dict:
        """Caller holds io_lock. ON sends one heartbeat now and keeps the loop
        sending them; OFF stops them, so a ParEn gauge blocks within 1.4 s.

        The heartbeat controls charging only when nPackCfg.ParEn=1. Otherwise
        the result says `effective: False` with a warning: OFF then does NOT
        block charging. No register is verified, so write_verified is False."""
        self._require(CHARGE_HEARTBEAT, "charge control")
        if allowed:
            self.gauge.send_charge_heartbeat(self.cfg.i2c_heartbeat_trace)
            self._last_charge_heartbeat = time.monotonic()
        with self.lock:
            self.charge_enabled = allowed
            self._heartbeat_off_at = None if allowed else time.monotonic()
        self._heartbeat_suppressed_logged = False
        par = self._parallel_enabled()
        result = {"heartbeat_on": allowed, "parallel_enabled": par,
                  "effective": par is True, "write_verified": False}
        if par is not True:
            state = "off" if par is False else "not read yet"
            result["warning"] = (f"{self.device}: ParEn (parallel mode) is {state}, so the heartbeat "
                                 + ("does not block charging; the BMS still controls it"
                                    if not allowed else "does not control charging"))
        self.sink.record("i2c_control", {"v": 1, "source": self.source_name,
                         "device": self.device, "bus": self.bus_no,
                         "address": f"0x{self.address:02X}", "control": "heartbeat",
                         "allowed": allowed, **result}, datetime.now(self.sink.tz))
        self.sink.flush(True)
        return result

    def enter_ship_mode(self) -> dict:
        """Send Config.SHIP once, then permanently suspend this source."""
        if self.ship_requested:
            raise RuntimeError("ship mode was already requested for this battery")
        self._require(SHIP_MODE, "ship mode")
        previous_charge = self.charge_enabled
        with self.io_lock:
            self.charge_enabled = False       # no heartbeat after the command
            self._heartbeat_off_at = time.monotonic()
            try:
                result = self.gauge.enter_ship_mode()
            except Exception:
                self.charge_enabled = previous_charge
                self._heartbeat_off_at = None if previous_charge is True else time.monotonic()
                raise
            # Set while holding io_lock so the sampler cannot race one last
            # read or heartbeat behind the ship command.
            self.ship_requested = True
            with self.lock:
                self.state = "ship_pending"
                self.ship_result = dict(result)
        wall = datetime.now(self.sink.tz)
        self.sink.record("i2c_control", {"v": 1, "source": self.source_name,
                                         **self._id(), "control": "ship_mode",
                                         "requested": True, **result,
                                         "ts": wall.isoformat(timespec="milliseconds")}, wall)
        self.sink.flush(True)
        self._say(f"{result['ship_mode']} requested; polling suspended", force=True)
        return result

    def suspend_after_ship_error(self, error: str) -> None:
        """Fail safe after a paired ship attempt: silence this source too."""
        with self.io_lock:
            self.charge_enabled = False
            self._heartbeat_off_at = time.monotonic()
            self.ship_requested = True
            with self.lock:
                self.state = "ship_pending"
                self.ship_result = {"error": str(error), "write_verified": False}
        wall = datetime.now(self.sink.tz)
        self.sink.record("i2c_control", {"v": 1, "source": self.source_name,
                                         **self._id(), "control": "ship_mode",
                                         "requested": True, "write_verified": False,
                                         "error": str(error),
                                         "ts": wall.isoformat(timespec="milliseconds")}, wall)
        self.sink.flush(True)

    # ---- internals ---------------------------------------------------------
    def _event(self, event: str, wall, **detail):
        self.sink.record(EVENT_KIND, {"v": 1, "source": self.source_name, "event": event,
                                      "state": self.state, "failures": self.failures, **self._id(),
                                      "ts": wall.isoformat(timespec="milliseconds"), **detail}, wall)
        self.sink.flush(True)                  # state changes are written immediately

    def _require(self, capability: str, what: str) -> None:
        """Refuse a control the driver does not declare, before anything changes."""
        if not drivers.supports(self.gauge, capability):
            raise UnsupportedControl(f"{self.device} ({self.chip}): {what} is not supported by its driver")

    @property
    def chip(self) -> str:
        return getattr(self.gauge, "chip", "MAX17332")

    @property
    def source_name(self) -> str:
        return getattr(self.gauge, "source", "max17332_i2c")

    def _id(self) -> dict:
        return {"device": self.device, "bus": self.bus_no, "address": f"0x{self.address:02X}"}

    def _say(self, text: str, force: bool = False):
        now = time.monotonic()
        if force or now - self._last_log >= 60.0:   # never spam the console
            self._last_log = now
            self.log(f"I2C {self.device} (bus {self.bus_no} 0x{self.address:02X}): {text.removeprefix('I2C: ').removeprefix('I2C error: ')}")

    def _on_success(self, row: dict):
        wall = datetime.now(self.sink.tz)
        mono = time.monotonic()
        recovered = self.state in ("retrying", "down")
        previous_charger = self.last_row.get("charger_present") if self.last_row else None
        with self.lock:
            self.state, self.failures = "ok", 0
            self.ok_count += 1
            self.last_success_wall = wall.isoformat(timespec="seconds")
            self.last_success_mono = mono
            self.last_row = row
            if row.get("rep_cap_mah") is not None:
                self.rep_cap = (row["rep_cap_mah"], mono)
            if row.get("soc_pct") is not None:
                self.soc_pct = row["soc_pct"]
        charger = row.get("charger_present")
        if charger is not None and previous_charger is not None and bool(charger) != bool(previous_charger):
            self._event("charger_connected" if charger else "charger_removed", wall,
                        charger_present=bool(charger))
            self._say("charger connected" if charger else "charger removed", force=True)
        row = dict(row, **self._id())
        if row.get("charge_control") is not None:
            with self.lock:
                self.charge_control = {**(self.charge_control or {}), **row["charge_control"]}
        if self.on_sample is not None:
            self.on_sample(row, wall, mono)
        if recovered:
            self._event("recovered", wall)
            self._say(f"I2C: {self.chip} is responding again", force=True)
        key = tuple(row.get(k) for k in _VALUE_KEYS) + (tuple(row["quality"]),)
        keepalive = self.cfg.i2c_keepalive_s
        if "rsense_mohm" not in row and key == self._last_key and keepalive > 0 and mono - self._last_store < keepalive:
            self._repeat += 1
            self.suppressed += 1
            self._pending_repeat = (row, wall, mono)
            return
        self._store(row, wall, mono, key, self._repeat)

    def _store(self, row: dict, wall, mono: float, key, repeat: int) -> None:
        row = dict(row, seq=self.seqc.next(), ts=wall.isoformat(timespec="milliseconds"))
        if repeat:
            row["repeat"] = repeat
        self.sink.record(DATA_KIND, row, wall)
        self.sink.flush()
        self._last_key, self._last_store, self._repeat = key, mono, 0
        self._pending_repeat = None
        self.stored += 1

    def _flush_repeat(self) -> None:
        """Store the newest suppressed reading (on failure or stop) so the log
        does not lose the unchanged samples before a gap or the end."""
        pending = self._pending_repeat
        if pending is None or not self._repeat:
            return
        row, wall, mono = pending
        try:
            self._store(row, wall, mono, self._last_key, self._repeat - 1)
        except Exception as exc:              # never let logging break stop/failure handling
            self._pending_repeat = None
            self._repeat = 0
            self._say(f"could not store the pending repeated reading: {exc}", force=True)

    def _drain_notices(self) -> None:
        notices = getattr(self.gauge, "notices", None)
        while notices:
            text = notices.popleft()
            self._event("gauge_notice", datetime.now(self.sink.tz), notice=text)
            self._say(text, force=True)

    def _on_failure(self, exc: Exception):
        self._flush_repeat()
        wall = datetime.now(self.sink.tz)
        msg = str(exc)
        with self.lock:
            self.failures += 1
            self.last_error = msg
            self.recent_errors.append(f"{wall.isoformat(timespec='seconds')} {msg}")
            before = self.state
            self.state = "down" if self.failures >= self.cfg.i2c_down_after else "retrying"
        if self.state == "down" and before != "down":
            self._event("down", wall, error=msg)
            self._say(f"I2C: MAX17332 unreachable ({msg}); retrying every "
                      f"{self.cfg.i2c_max_backoff_s:g}s at most", force=True)
        elif before == "starting" or self.failures == 1:
            self._event("error", wall, error=msg)
            self._say(f"I2C error: {msg}", force=True)
        else:
            self._say(f"I2C error: {msg}")

    def _delay(self, started: float) -> float:
        interval = self.cfg.i2c_interval_s
        if self.failures:
            sample_delay = min(max(interval, 0.5) * 2 ** min(self.failures, 8), self.cfg.i2c_max_backoff_s)
        else:
            sample_delay = max(0.05, interval - (time.monotonic() - self._last_sample))
        # The firmware heartbeat caller is independent of the slow ParEn read.
        # After a single (possibly transient) failure keep the heartbeat on
        # schedule, so one bus glitch does not let the 1.4 s MAX17332 timeout
        # expire. After repeated failures let the sample retry own
        # reconnection: an overdue heartbeat would otherwise wake the loop
        # every 50 ms and defeat the disconnected-device backoff above.
        if (self.failures <= HEARTBEAT_RETRY_FAILURES and self.cfg.i2c_heartbeat_s > 0
                and self.charge_enabled is True):
            heartbeat_due = max(0.05, self.cfg.i2c_heartbeat_s -
                                (time.monotonic() - self._last_charge_heartbeat))
            return min(sample_delay, heartbeat_due)
        return sample_delay

    def _run(self):
        while not self.stop_evt.is_set() and not self.ship_requested:
            started = time.monotonic()
            every = self.cfg.i2c_slow_every
            now = time.monotonic()
            sample_due = self._last_sample < 0 or now - self._last_sample >= max(0.05, self.cfg.i2c_interval_s)
            heartbeat_due = (self.charge_enabled is True and
                             self.cfg.i2c_heartbeat_s > 0 and
                             now - self._last_charge_heartbeat >= self.cfg.i2c_heartbeat_s)
            heartbeat_trace = None
            # The heartbeat has its own try block and goes first: a failing
            # sample read must never skip or delay it.
            if heartbeat_due:
                try:
                    with self.io_lock:
                        if self.ship_requested:
                            break
                        if self.charge_enabled is True:
                            heartbeat_trace = self.gauge.send_charge_heartbeat(self.cfg.i2c_heartbeat_trace)
                            self._last_charge_heartbeat = time.monotonic()
                except Exception as exc:              # a source must never kill the session
                    self._on_failure(exc)
            elif (self.charge_enabled is not True and not self._heartbeat_suppressed_logged
                  and drivers.supports(self.gauge, CHARGE_HEARTBEAT)):
                self._say("charge heartbeat suppressed (Allow charging is OFF)", force=True)
                self._heartbeat_suppressed_logged = True
            if sample_due:
                try:
                    with self.io_lock:
                        if self.ship_requested:
                            break
                        slow = every > 0 and self._cycle % every == 0
                        self._cycle += 1
                        self._on_success(self.gauge.sample(self.cfg.i2c_raw, slow=slow))
                        if self.fast_cap and not slow and drivers.supports(self.gauge, FAST_CAPACITY):
                            cap = self.gauge.read_rep_cap_mah()
                            if cap is not None:
                                with self.lock:
                                    self.rep_cap = (cap, time.monotonic())
                        self._last_sample = time.monotonic()
                except Exception as exc:              # a source must never kill the session
                    self._on_failure(exc)
            try:
                if heartbeat_trace is not None:
                    wall = datetime.now(self.sink.tz)
                    self._event("heartbeat", wall, heartbeat=heartbeat_trace)
                    steps = ", ".join(
                        (f"{s['register']}[{s['state']}].{s.get('readback', 0):04X}"
                         if "state" in s else
                         f"{s['register']}<-{s['written']:04X}->{s.get('readback', 0):04X}")
                        for s in heartbeat_trace["steps"])
                    self.log(f"I2C {self.device} heartbeat: {steps}")
                self._drain_notices()
            except Exception as exc:
                self._say(f"could not record heartbeat/notice: {exc}", force=True)
            self.stop_evt.wait(self._delay(started))


class I2CGroup:
    """Any number of gauges sampled independently; one failing never stops the others.

    Battery n (1-based, in target order) is device "bat{n}"."""

    def __init__(self, cfg, sink, targets, log=print, on_sample=None):
        if not targets:
            raise ValueError("choose at least one I2C device")
        if len(targets) > SOFT_LIMIT:
            log(f"I2C: {len(targets)} batteries; above {SOFT_LIMIT} charts and storage grow large")
        seq = SeqCounter(resume_seq(sink))
        self.sources = [I2CSource(cfg, sink, log=log, bus=b, address=a, device=f"bat{i + 1}", seq=seq)
                        for i, (b, a) in enumerate(targets)]
        if on_sample is not None:
            for source in self.sources:
                source.on_sample = on_sample

    def start(self):
        for src in self.sources:
            src.start()
        return self

    def stop(self, timeout: float = 3.0):
        for src in self.sources:
            src.stop(timeout)

    def _check(self, battery: int) -> None:
        if not isinstance(battery, int) or not 1 <= battery <= len(self.sources):
            raise ValueError(f"battery {battery} is not connected over I2C")

    def enable_host_control(self, battery: int) -> dict:
        self._check(battery)
        return self.sources[battery - 1].enable_host_control()

    def disable_host_control(self, battery: int) -> dict:
        self._check(battery)
        return self.sources[battery - 1].disable_host_control()

    def set_charge_allowed(self, battery: int, allowed: bool) -> dict:
        self._check(battery)
        return self.sources[battery - 1].set_charge_allowed(allowed)

    def enter_ship_mode(self, battery: int) -> dict:
        self._check(battery)
        return self.sources[battery - 1].enter_ship_mode()

    def enter_ship_mode_all(self) -> dict:
        """Command every gauge back-to-back, then leave every source silent.

        I2C is serial, so writes cannot be simultaneous. They complete well
        before the MAX17332 shutdown timer; after the final write no source is
        allowed to read or send a charge heartbeat.
        """
        results, errors, audit_errors = {}, {}, {}
        unable = [f"{s.device} ({s.chip})" for s in self.sources if not drivers.supports(s.gauge, SHIP_MODE)]
        if unable:                          # refuse before any battery is commanded
            raise UnsupportedControl("ship mode is not supported by " + ", ".join(unable))
        with ExitStack() as locks:
            for source in self.sources:
                locks.enter_context(source.io_lock)
            if any(s.ship_requested or s.stop_evt.is_set() for s in self.sources):
                raise RuntimeError("a connected source is already suspended")
            # All samplers are excluded before the first hardware command.
            for source in self.sources:
                source.ship_requested = True
                source.charge_enabled = False
                source.stop_evt.set()
                source._heartbeat_off_at = time.monotonic()
                with source.lock:
                    source.state = "ship_pending"
            try:
                for source in self.sources:
                    try:
                        results[source.device] = source.gauge.enter_ship_mode()
                    except Exception as exc:
                        errors[source.device] = str(exc)
                    with source.lock:
                        source.ship_result = results.get(source.device, {
                            "error": errors.get(source.device), "write_verified": False})
            finally:
                for source in self.sources:
                    try:
                        drivers.close(source.gauge)
                    except Exception as exc:
                        errors.setdefault(source.device, f"close failed: {exc}")
        # Disk errors must never interrupt commands or restore communication.
        for source in self.sources:
            try:
                wall = datetime.now(source.sink.tz)
                source.sink.record("i2c_control", {
                    **source._id(), "control": "ship_mode", "requested": True,
                    **source.ship_result, "ts": wall.isoformat(timespec="milliseconds")}, wall)
                source.sink.flush(True)
                if getattr(source.sink, "recording_error", None):
                    audit_errors[source.device] = source.sink.recording_error
            except Exception as exc:
                audit_errors[source.device] = str(exc)
        return {"devices": results, "errors": errors, "audit_errors": audit_errors,
                "bus_silenced": True}

    def status(self) -> dict:
        devs = [s.status() for s in self.sources]
        states = [d["state"] for d in devs]
        if all(x == "ok" for x in states):
            state = "ok"
        elif any(x == "ok" for x in states):
            state = "degraded"
        elif all(x == "ship_pending" for x in states):
            state = "ship_pending"
        else:
            state = "down" if all(x == "down" for x in states) else ("starting" if "starting" in states else "retrying")
        return {"state": state, "devices": devs,
                "samples": sum(d["samples"] for d in devs), "stored": sum(d["stored"] for d in devs),
                "suppressed": sum(d["suppressed"] for d in devs),
                "failures": max(d["failures"] for d in devs),
                "last_error": next((d["last_error"] for d in devs if d["last_error"]), ""),
                "last_success": max((d["last_success"] or "" for d in devs), default="") or None,
                "last": devs[0]["last"]}
