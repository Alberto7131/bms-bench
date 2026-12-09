"""Record engine: groups samples, tracks MCU health, flow and crashes, and
raises incidents. Pure Python, thread-safe (one RLock), no GUI.

ASSUMPTIONS (fields not shown in the firmware spec, unchanged from v1):
  * boot_id is kept as a string (the log prints it as hex without 0x).
  * UART_BAT_V1 / UART_REG_V1 carry no boot_id; they use the boot_id of the
    most recent META / HEALTH / FLOW / PROTOCOL record.
  * UART_META_V1 uptime key is emitted_uptime_ms (emitted_at_ms also accepted).
  * MCU_CRASH_V1 keys are matched exactly first, then loosely.
  * Empty CSV cell == null/invalid. JSONL uses null.
"""
from __future__ import annotations

import json
import re
import threading
from collections import Counter, deque
from datetime import datetime

from .batteries import DEFAULT_IDS, device_number, prefix, row_ids
from .config import Config, get_tz
from .fmt import is_num
from .parsing import (BAT_NUM, BAT_STATE, FATAL_REASONS, REG_WORDS, SLOTS, TOKENS,
                      hexw, invalid_required, is_int, iso_utc, parse_line)
from .resolver import Resolver
from .sink import HEALTH_FIELDS, FLOW_FIELDS, Sink
from .store import HealthStore, SampleStore

TAIL_SOURCES = ("incidents", "samples", "health", "transitions")
RATE_WINDOW_S = 12.0


class Engine:
    def __init__(self, cfg: Config, sink: Sink | None = None):
        self.cfg, self.sink = cfg, sink
        self.tz = get_tz(cfg.tz)
        self.resolver = Resolver(cfg.elf, cfg.addr2line)
        self.lock = threading.RLock()
        self.counts, self.problems, self.totals = Counter(), Counter(), Counter()
        self.boot, self.boots = None, []
        self.groups, self.closed = {}, set()
        self.closed_order = deque(maxlen=20000)
        self.max_seq = {}
        self.incidents = deque(maxlen=5000)
        self.samples = deque(maxlen=cfg.history)
        self.health = deque(maxlen=cfg.history)
        self.transitions = deque(maxlen=500)
        self.series = SampleStore(cfg.plot_points)
        self.health_store = HealthStore(cfg.plot_points * 2)
        self.threads, self.modules = {}, {}
        self.last_health = None
        self.last_health_now = None
        self.last_health_mcu_log_time_s = None
        # Preserved across boot-ID changes: an uptime decrease is direct
        # evidence that the target MCU restarted.
        self.last_uptime_ms = None
        self.last_uptime_boot = None
        self.last_target_reset_request_now = None
        self.last_mcu_log_time_s = None
        self.last_boot_now = None
        self.last_rx_now = None
        self.last_sample_now = None
        self.last_invalid_now = None
        self.hb_open = self.main_open = self.samp_open = False
        self.stall_mp = None
        self.open_flow, self.flow_seq = {}, {}
        self.crashes, self.snapshots = {}, []
        self.serial_up, self.conn_state = True, "IDLE"
        self.now = 0.0
        self.wall = None
        self.rng = {}
        self._i2c_latest: dict[str, dict] = {}
        self._i2c_latest_now: dict[str, float] = {}
        self._i2c_replay_clock: dict[str, float] = {}     # load_i2c: wall-clock seconds per device
        self.top_hist, self.idle0, self.rt_rows = Counter(), 0, 0
        self.sample_obs = Counter()
        # Reception throughput is deliberately based on the PC monotonic clock:
        # it describes what actually reached the monitor, irrespective of an MCU
        # reboot or an MCU uptime/log-clock discontinuity.
        self._rate_events = deque()
        self._rate_counts = Counter()
        self._rate_bytes = 0
        self._bridge_last_battery_key = None

    # ---- helpers
    def _incident(self, typ, now, severity="warn", mcu_log_time_s=None, **detail):
        lh = self.last_health or {}
        device_clock = (self.last_mcu_log_time_s if mcu_log_time_s is None
                        else mcu_log_time_s)
        inc = {"type": typ, "severity": severity, "boot_id": self.boot,
               "host_monotonic_s": round(now, 3),
               "mcu_log_time_s": device_clock,
               "log_clock_s": device_clock if device_clock is not None else round(now, 3),
               "wall_time": self.wall.isoformat(timespec="seconds") if self.wall else None,
               "last_health_uptime_ms": lh.get("uptime_ms"),
               "last_activity": lh.get("activity"),
               "last_watchdog_context": lh.get("watchdog_context"),
               "detail": detail}
        self.incidents.append(inc)
        self.problems[typ] += 1
        self.totals["incidents"] += 1
        if self.sink:
            self.sink.incident(inc, self.wall)
        return inc

    def incident(self, typ, now, severity="warn", **detail):
        """Thread-safe incident from outside the engine (live session, GUI)."""
        with self.lock:
            return self._incident(typ, now, severity, **detail)

    def _transition(self, now, kind, text):
        self.transitions.append((now, kind, text))
        self.totals["transitions"] += 1

    # ---- live receive-rate accounting (PC-time rolling window)
    def _trim_rates(self, now):
        cutoff = now - RATE_WINDOW_S
        while self._rate_events and self._rate_events[0][0] < cutoff:
            _, kind, size = self._rate_events.popleft()
            self._rate_counts[kind] -= 1
            if self._rate_counts[kind] <= 0:
                self._rate_counts.pop(kind, None)
            self._rate_bytes -= size

    def _rate_event(self, now, kind, size=0):
        """Register one received/parsed event without touching stored logs."""
        size = max(0, int(size))
        self._rate_events.append((now, kind, size))
        self._rate_counts[kind] += 1
        self._rate_bytes += size
        self._trim_rates(now)

    def _rx_rate_snapshot(self, now):
        self._trim_rates(now)
        if not self._rate_events:
            return {"window_s": 0.0, "bytes_s": 0.0, "lines_s": 0.0,
                    "samples_s": 0.0, "meta_s": 0.0, "health_s": 0.0,
                    "flow_s": 0.0, "errors_s": 0.0}
        # Do not exaggerate the first line of a newly connected stream.  After
        # one second the denominator follows the real PC receive-time window.
        span = min(RATE_WINDOW_S, max(1.0, now - self._rate_events[0][0]))
        rate = lambda kind: self._rate_counts.get(kind, 0) / span
        return {"window_s": span, "bytes_s": self._rate_bytes / span,
                "lines_s": rate("line"), "samples_s": rate("sample"),
                "meta_s": rate("UART_META_V1"),
                "health_s": rate("MCU_HEALTH_V1"),
                "flow_s": rate("MCU_FLOW_V1"), "errors_s": rate("error")}

    def _bad(self, rec, reason, now):
        self._rate_event(now, "error")
        if self.sink:
            self.sink.error(
                {"host_monotonic_s": round(now, 3),
                 "mcu_log_time_s": rec.mcu_log_time_s,
                 "log_clock_s": (rec.mcu_log_time_s if rec.mcu_log_time_s is not None
                                 else round(now, 3)), "kind": rec.kind,
                 "reason": reason, "raw": rec.raw}, self.wall)
        self._incident("MALFORMED_RECORD", now, mcu_log_time_s=rec.mcu_log_time_s,
                       kind=rec.kind, reason=reason,
                       raw=rec.raw[:300])

    def set_serial_state(self, up, now, reason=""):
        with self.lock:
            if up != self.serial_up:
                self._incident("SERIAL_CONNECTED" if up else "SERIAL_DISCONNECTED",
                               now, "info" if up else "high", reason=reason)
            self.serial_up = up
            self.conn_state = "CONNECTED" if up else f"DISCONNECTED {reason}".strip()
            if up and self.last_health_now is not None:
                self.last_health_now = now      # no false UNRESPONSIVE
                self.hb_open = False

    def mark_stopped(self, text="STOPPED"):
        with self.lock:
            self.conn_state = text

    # ---- main entry
    def feed_line(self, line: str, now: float, wall=None):
        """Process one log line. Never raises: a failure becomes a
        PROCESSING_ERROR incident and the stream continues."""
        with self.lock:
            try:
                self._feed(line, now, wall)
            except Exception as exc:              # one bad line must not stop capture
                self.counts["processing_errors"] += 1
                self._incident("PROCESSING_ERROR", now, "high",
                               error=f"{type(exc).__name__}: {exc}", raw=str(line)[:300])

    def feed_bridge_frame(self, packet: dict, now: float, wall=None):
        """Store and normalize one decoded BLE binary pass-through packet."""
        with self.lock:
            self.now, self.wall = now, wall
            self.last_rx_now = now
            self.counts["bridge_frames"] += 1
            frame = packet["_frame"]
            self._rate_event(now, "line", len(frame))
            row = {"v": 1, "source": "ble_bridge", "version": packet["version"],
                   "message_type": packet["message_type"], "length": len(frame),
                   "crc32": packet["crc32"], "frame_hex": frame.hex(),
                   "boot_id": packet["boot_id"], "seq": packet["packet_seq"],
                   "utc_ms": packet["utc_ms"], "host_monotonic_s": round(now, 3),
                   "log_clock_s": round(now, 3)}
            if wall is not None:
                row["ts"] = wall.isoformat(timespec="milliseconds")
            if self.sink:
                self.sink.record("bridge_frame", row, wall)
            self._set_boot(packet["boot_id"], now)
            self._bridge_health(packet, now, wall)
            key = (packet["boot_id"], packet["battery_seq"])
            if key != self._bridge_last_battery_key:
                self._bridge_last_battery_key = key
                self._bridge_sample(packet, now, wall)
            if self.sink:
                self.sink.flush()

    def feed_bridge_damaged(self, event: dict, now: float, wall=None):
        """Persist a sampled damaged Bridge payload without normalizing it."""
        with self.lock:
            frame = event["frame"]
            row = {"v": 1, "source": "ble_bridge", "status": event["status"],
                   "bad_index": event["bad_index"], "received_length": len(frame),
                   "expected_length": event.get("expected_length"),
                   "expected_crc32": event.get("expected_crc32"),
                   "actual_crc32": event.get("actual_crc32"),
                   "frame_hex": frame.hex(), "host_monotonic_s": round(now, 3),
                   "log_clock_s": round(now, 3)}
            if wall is not None:
                row["ts"] = wall.isoformat(timespec="milliseconds")
            self.counts["bridge_bad_stored"] += 1
            if self.sink:
                self.sink.record("bridge_damaged", row, wall)
                self.sink.flush()

    def _bridge_sample(self, packet: dict, now: float, wall=None):
        utc_ms = packet.get("utc_ms")
        row = {"boot_id": packet["boot_id"], "seq": packet["battery_seq"],
               "source": "ble_bridge",
               "host_time": wall.isoformat(timespec="milliseconds") if wall else None,
               "host_monotonic_s": round(now, 3),
               "mcu_log_time_s": packet["battery_sampled_at_ms"] / 1000.0,
               "log_clock_s": packet["battery_sampled_at_ms"] / 1000.0,
               "uptime_ms": packet["timestamp_ms"],
               "utc_valid": int(utc_ms is not None), "utc_ms": utc_ms,
               "utc_iso": iso_utc(utc_ms) if utc_ms is not None else None,
               "local_time": (datetime.fromtimestamp(utc_ms / 1000.0, self.tz)
                              .isoformat(timespec="milliseconds") if utc_ms is not None else None),
               "charger_present": None,
               "failed_reads": sum(b["polls_fail"] for b in (packet["bat1"], packet["bat2"]))}
        invalid = False
        numeric = ("sampled_at_ms", "vcell_mv", "current_ma", "avg_current_ma",
                   "soc_x100", "temp_c_x100", "cycles_x100", "pckp_mv",
                   "polls_ok", "polls_fail", "remaining_capacity_mah",
                   "configured_design_capacity_mah", "design_capacity_mah",
                   "full_capacity_nominal_mah", "full_capacity_reported_mah")
        state = ("charging", "parallel", "heartbeat", "allow_charge", "block_charge",
                 "cross_charge_fault", "charge_fet_forced_off", "raw_valid")
        for i in (1, 2):                 # the bridge frame carries exactly two batteries (ble.py)
            source, p = packet[f"bat{i}"], f"b{i}_"
            available, valid = source["available"], source["valid"]
            row[p + "available"], row[p + "valid"] = available, valid
            for name in numeric:
                row[p + name] = source[name] if available else None
            row[p + "soc_pct"] = source["soc_x100"] / 100.0 if available else None
            row[p + "temp_c"] = source["temp_c_x100"] / 100.0 if available else None
            row[p + "rep_cap_mah"] = source["remaining_capacity_mah"] if available else None
            row[p + "full_cap_mah"] = source["full_capacity_reported_mah"] if available else None
            row[p + "error"] = source["sample_error"]
            row[p + "sample_error"] = source["sample_error"]
            for name in state:
                row[p + name] = source[name]
            if available and not valid:
                invalid = True
        self._track_ranges(row)
        if invalid:
            self.last_invalid_now = now
        self.last_sample_now = now
        self.counts["committed"] += 1
        self.totals["samples"] += 1
        self._rate_event(now, "sample")
        self.samples.append(row)
        self.series.append(row)
        if self.sink:
            self.sink.sample(row, wall)

    def _bridge_health(self, packet: dict, now: float, wall=None):
        uptime_ms = packet["timestamp_ms"]
        f = {"boot_id": packet["boot_id"], "health_seq": packet["packet_seq"],
             "uptime_ms": uptime_ms, "utc_valid": int(packet["utc_ms"] is not None),
             "utc_ms": packet["utc_ms"], "activity": packet["activity_code"],
             "activity_age_ms": packet["activity_age_ms"], "main_progress_count": None,
             "main_age_ms": packet["main_age_ms"], "samples": packet["samples"],
             "last_sample_seq": packet["last_sample_seq"],
             "sample_age_ms": packet["sample_age_ms"],
             "stop_requested": packet["stop_requested"],
             "watchdog_armed": packet["watchdog_armed"],
             "watchdog_remaining_ms": packet["watchdog_remaining_ms"],
             "watchdog_context": packet["stop_reason_code"],
             "ram": {0: "UNKNOWN", 1: "OK", 2: "WARN", 3: "CRITICAL"}.get(packet["ram_code"], packet["ram_code"]),
             "ram_scan_age_ms": None, "threads": packet["threads"],
             "stack_max_pct": packet["stack_max_pct"],
             "stack_min_free_b": packet["stack_min_free_b"],
             "runtime_valid": packet["runtime_valid"], "top_thread": None,
             "top_state": None, "top_priority": packet["top_priority"],
             "top_cpu_x100": packet["top_cpu_x100"],
             "idle_cpu_x100": packet["idle_cpu_x100"],
             "suspect": packet["suspect_code"],
             "modem_powered": packet["modem_powered"],
             "modem_registered": packet["modem_registered"],
             "registration": packet["modem_registration"],
             "rssi": packet["modem_rssi"], "mqtt_active": packet["mqtt_active"],
             "flash_ready": None, "flash_failures": packet["flash_failures"],
             "flash_sector": packet["flash_sector"], "flash_offset": packet["flash_offset"]}
        row = {k: f.get(k) for k in HEALTH_FIELDS}
        row.update(host_time=wall.isoformat(timespec="milliseconds") if wall else None,
                   host_monotonic_s=round(now, 3), mcu_log_time_s=uptime_ms / 1000.0,
                   log_clock_s=uptime_ms / 1000.0)
        self.health.append(row)
        self.health_store.append(row)
        self.counts["MCU_HEALTH_V1"] += 1
        self.totals["health"] += 1
        self._rate_event(now, "health")
        if self.sink:
            self.sink.health(row, wall)
        self.last_health, self.last_health_now = f, now
        self.last_uptime_ms, self.last_uptime_boot = uptime_ms, packet["boot_id"]
        self.last_health_mcu_log_time_s = uptime_ms / 1000.0

    def _feed(self, line, now, wall):
        self.now = now
        if isinstance(wall, str):
            try:
                wall = datetime.fromisoformat(wall)
            except ValueError:
                wall = None
        self.wall = wall
        self.counts["lines"] += 1
        self._rate_event(now, "line", len(line.encode("utf-8", errors="replace")))
        self.last_rx_now = now
        self._expire(now)
        rec = parse_line(line)
        if rec is None:
            self.counts["other_lines"] += 1
            self._check_heartbeat(now)
            return
        rec.now = now
        if rec.mcu_log_time_s is not None:
            self.last_mcu_log_time_s = rec.mcu_log_time_s
        self.counts[rec.kind] += 1
        self._rate_event(now, rec.kind)
        if self.sink:
            self.sink.by_type(rec.kind, line)
        for e in rec.errors:
            self._bad(rec, e, now)
        miss = invalid_required(rec)
        if miss:
            self._bad(rec, f"missing/invalid required fields: {miss}", now)
            self.counts["rejected"] += 1
            self._check_heartbeat(now)
            return
        self._dispatch(rec, now)
        self._check_heartbeat(now)
        if self.sink:
            self.sink.flush()

    def tick(self, now: float):
        with self.lock:
            self.now = now
            self._expire(now)
            self._check_heartbeat(now)
            if self.sink:
                self.sink.flush()

    def finish(self, now: float | None = None):
        with self.lock:
            now = self.now if now is None else now
            self._check_heartbeat(now)
            for key in list(self.groups):
                self._finalize(key, now, "end of input")
            for key, rec in self.open_flow.items():
                if key[0] == self.boot:
                    self._incident("FLOW_OPEN_AT_END", now, "info",
                                   thread=key[1], op=key[2], arg=key[3],
                                   started_uptime_ms=rec.f.get("uptime_ms"))
            if self.sink and not self.sink.closed:
                for pb, c in self.crashes.items():
                    self.sink.write_crash(pb, self.analyze_crash(c))
                self.sink.write_summary(self.report())
                self.sink.flush(True)

    def pause(self, now: float | None = None):
        """Checkpoint a resumable session without declaring it complete."""
        with self.lock:
            self.now = self.now if now is None else now
            self._check_heartbeat(self.now)
            if self.sink and not self.sink.closed:
                self.sink.flush(True)

    # ---- dispatch
    def _dispatch(self, rec, now):
        k, f = rec.kind, rec.f
        if k in ("UART_PROTOCOL_V1", "UART_META_V1", "MCU_HEALTH_V1", "MCU_FLOW_V1"):
            self._set_boot(f.get("boot_id"), now)
        if k in ("UART_META_V1", "UART_BAT_V1", "UART_REG_V1"):
            self._group_add(rec, now)
        elif k == "MCU_HEALTH_V1":
            self._health(rec, now)
        elif k == "MCU_FLOW_V1":
            self._flow(rec, now)
        elif k == "THREAD_HEALTH_V1":
            self.threads[str(f.get("name"))] = f
        elif k in ("MODULE_HEALTH", "RAM_HEALTH", "MODEM_LOCAL_STATUS"):
            self.modules[f.get("_section") or k] = rec.text
        elif k == "MCU_PREVIOUS_SNAPSHOT_V1":
            self.snapshots.append({"seen_in_boot": self.boot, "f": f, "raw": rec.raw})
        elif k in ("MCU_CRASH_V1", "MCU_FLOW_PREV_V1", "MCU_SCHED_PREV_V1"):
            pb = f.get("boot_id")
            c = self.crashes.setdefault(pb, {"boot_id": pb, "crash": None,
                                             "flow": [], "sched": [],
                                             "seen_in_boot": self.boot})
            if k == "MCU_CRASH_V1":
                c["crash"], c["raw"] = f, rec.raw
            elif k == "MCU_FLOW_PREV_V1":
                c["flow"].append(f)
            else:
                c["sched"].append(f)
            if self.sink:                          # keep evidence even if the run dies
                self.sink.write_crash(pb, self.analyze_crash(c))

    def _set_boot(self, b, now):
        if b is None or b == self.boot:
            return
        if self.boot is not None:
            for key in [k for k in self.groups if k[0] == self.boot]:
                self._finalize(key, now, "boot changed")
            left = [(k[1], k[2], k[3]) for k in self.open_flow if k[0] == self.boot]
            for k in [k for k in self.open_flow if k[0] == self.boot]:
                del self.open_flow[k]
            self._incident("BOOT_CHANGE", now, "high", old=self.boot, new=b,
                           ops_open_at_old_boot_end=left)
            self._transition(now, "RESET", f"{self.boot} -> {b}")
        self.boot = b
        self.boots.append(b)
        self.last_boot_now = now
        self.last_health = self.last_health_now = None
        self.last_health_mcu_log_time_s = None
        self.hb_open = self.main_open = self.samp_open = False
        self.stall_mp = None

    # ---- sample grouping
    def _group_add(self, rec, now):
        f, k = rec.f, rec.kind
        if k == "UART_META_V1":
            slot = "META"
        else:
            i = str(f.get("id", ""))[-1:]
            if i not in ("1", "2"):
                self._bad(rec, f"unknown battery id {f.get('id')!r}", now)
                return
            slot = ("BAT" if k == "UART_BAT_V1" else "REG") + i
        key = (self.boot, f["seq"])
        if key in self.closed:
            self._incident("LATE_OR_DUPLICATE_RECORD", now, seq=f["seq"],
                           slot=slot, raw=rec.raw[:200])
            return
        g = self.groups.get(key)
        if g is None:
            seq, ms = f["seq"], self.max_seq.get(self.boot)
            if ms is not None:
                if seq > ms + 1:
                    self._incident("SEQ_GAP", now, "high", missing_from=ms + 1,
                                   missing_to=seq - 1, count=seq - ms - 1)
                    self.counts["missing_samples"] += seq - ms - 1
                elif seq <= ms:
                    self._incident("OUT_OF_ORDER", now, seq=seq, highest=ms)
            if ms is None or seq > ms:
                self.max_seq[self.boot] = seq
            g = self.groups[key] = {"first": now, "recs": {}, "wall": self.wall,
                                    "mcu_log_time_s": rec.mcu_log_time_s}
        if slot in g["recs"]:
            self._incident("DUPLICATE_RECORD", now, seq=f["seq"], slot=slot,
                           raw=rec.raw[:200])
            self.counts["duplicates"] += 1
            return
        g["recs"][slot] = f
        g["wall"] = self.wall
        if rec.mcu_log_time_s is not None:
            g["mcu_log_time_s"] = rec.mcu_log_time_s
        if all(s in g["recs"] for s in SLOTS):
            self._commit(key, g, now)

    def _expire(self, now):
        for key, g in list(self.groups.items()):
            if 0 <= now - g["first"] > self.cfg.group_timeout_s:
                self._finalize(key, now, "timeout")

    def _close_key(self, key):
        """Remember a finished (boot, seq); evict the oldest in O(1)."""
        if len(self.closed_order) == self.closed_order.maxlen:
            self.closed.discard(self.closed_order[0])
        self.closed_order.append(key)
        self.closed.add(key)

    def _finalize(self, key, now, why):
        g = self.groups.pop(key)
        missing = [s for s in SLOTS if s not in g["recs"]]
        self.counts["incomplete"] += 1
        self._incident("INCOMPLETE_GROUP", now, "high", seq=key[1], why=why,
                       missing=missing, present=[s for s in SLOTS if s in g["recs"]])
        self._close_key(key)

    def _track_ranges(self, row):
        for i in row_ids(row):
            p = prefix(i)
            for kk, src in (("v", "vcell_mv"), ("i", "current_ma"), ("t", "temp_c")):
                val = row.get(p + src)
                if not is_num(val):
                    continue
                lo, hi = self.rng.get((i, kk), (val, val))
                self.rng[(i, kk)] = (min(lo, val), max(hi, val))

    def _commit(self, key, g, now):
        boot, seq = key
        self.groups.pop(key, None)
        r = g["recs"]
        m = r["META"]
        utc_ok = m.get("utc_valid") == 1 and is_int(m.get("utc_ms"))
        wall = g["wall"]
        mcu_clock = g.get("mcu_log_time_s")
        row = {"boot_id": boot, "seq": seq,
               "host_time": wall.isoformat(timespec="milliseconds") if wall else None,
               "host_monotonic_s": round(now, 3),
               "mcu_log_time_s": mcu_clock,
               "log_clock_s": mcu_clock if mcu_clock is not None else round(now, 3),
               "uptime_ms": m.get("emitted_uptime_ms", m.get("emitted_at_ms")),
               "utc_valid": m.get("utc_valid"),
               "utc_ms": m["utc_ms"] if utc_ok else None,
               "utc_iso": iso_utc(m["utc_ms"]) if utc_ok else None,
               "local_time": (datetime.fromtimestamp(m["utc_ms"] / 1000.0, self.tz)
                              .isoformat(timespec="milliseconds") if utc_ok else None),
               "charger_present": m.get("charger_present"),
               "failed_reads": m.get("failed_reads")}
        invalid = False
        for i in (1, 2):                 # the UART firmware groups META + BAT1/REG1 + BAT2/REG2 (SLOTS)
            b, rg, p = r[f"BAT{i}"], r[f"REG{i}"], f"b{i}_"
            ok = b.get("available") == 1 and b.get("valid") == 1
            if b.get("available") == 1 and b.get("valid") != 1:
                invalid = True
            row[p + "available"], row[p + "valid"] = b.get("available"), b.get("valid")
            for kk in BAT_NUM:
                row[p + kk] = b.get(kk) if ok else None
            row[p + "soc_pct"] = (b["soc_x100"] / 100.0 if ok and is_int(b.get("soc_x100"))
                                  else None)
            row[p + "temp_c"] = (b["temp_c_x100"] / 100.0 if ok and is_int(b.get("temp_c_x100"))
                                 else None)
            row[p + "utc_ms"] = b.get("utc_ms") if b.get("utc_valid") == 1 else None
            for kk in BAT_STATE:
                row[p + kk] = b.get(kk)
            rok = rg.get("valid") == 1
            row[p + "reg_valid"] = rg.get("valid")
            for kk in REG_WORDS:
                row[p + "reg_" + kk] = hexw(rg.get(kk)) if rok else None
        # Prefer a fresh direct-I2C reading per battery; UART remains the
        # fallback when that battery's I2C reading is stale or unavailable.
        i2c_fresh_s = max(5.0, self.cfg.i2c_interval_s * 3.0)
        for device, fields in self._i2c_latest.items():
            if now - self._i2c_latest_now.get(device, -1e9) <= i2c_fresh_s:
                row.update(fields)
        fresh_charger = [device_row for device, device_row in self._i2c_latest.items()
                         if now - self._i2c_latest_now.get(device, -1e9) <= i2c_fresh_s
                         and device_row.get("charger_present") is not None]
        if fresh_charger:
            row["charger_present"] = int(any(r["charger_present"] for r in fresh_charger))
        self._track_ranges(row)
        cur = row["b1_current_ma"]
        if (row["b1_charging"] == 1 and row["charger_present"] == 0
                and is_num(cur) and cur < 0):
            self.sample_obs["charging_flag_vs_charger"] += 1
        if invalid:
            self.last_invalid_now = now
        self.last_sample_now = now
        self.counts["committed"] += 1
        self.totals["samples"] += 1
        self._rate_event(now, "sample")
        self.samples.append(row)
        self.series.append(row)
        if self.sink:
            self.sink.sample(row, wall)
        self._close_key(key)

    # ---- health
    def _health(self, rec, now):
        f, prev = rec.f, self.last_health
        if (self.last_uptime_ms is not None
                and f["uptime_ms"] < self.last_uptime_ms):
            request_age = (now - self.last_target_reset_request_now
                           if self.last_target_reset_request_now is not None else None)
            expected = request_age is not None and 0 <= request_age <= 30.0
            same_boot = f.get("boot_id") == self.last_uptime_boot
            self._incident("MCU_UPTIME_RESET_SUSPECTED", now,
                           "info" if expected else "high",
                           mcu_log_time_s=rec.mcu_log_time_s,
                           previous_uptime_ms=self.last_uptime_ms,
                           new_uptime_ms=f["uptime_ms"],
                           previous_boot_id=self.last_uptime_boot,
                           boot_id_changed=not same_boot,
                           reset_command_seen=expected,
                           reset_command_age_s=(round(request_age, 3)
                                                if request_age is not None else None))
            self._transition(now, "RESET", "MCU uptime counter reset")
        if prev is not None:
            d = f["health_seq"] - prev["health_seq"]
            if d > 1:
                self._incident("HEALTH_SEQ_GAP", now, "high",
                               missing=d - 1, after=prev["health_seq"])
            elif d <= 0:
                self._incident("HEALTH_SEQ_OUT_OF_ORDER", now,
                               seq=f["health_seq"], previous=prev["health_seq"])
        if self.hb_open:
            self.hb_open = False
            self._incident("MCU_UART_RECOVERED", now, "info",
                           gap_s=round(now - (self.last_health_now or now), 3))
        mp, ma = f["main_progress_count"], f["main_age_ms"]
        if self.main_open:
            if mp != self.stall_mp:               # progress resumed (no flapping)
                self.main_open, self.stall_mp = False, None
                self._incident("MAIN_PATH_RESUMED", now, "info")
        elif (prev is not None and mp == prev["main_progress_count"]
              and ma >= self.cfg.main_stall_ms and ma > prev["main_age_ms"]):
            self.main_open, self.stall_mp = True, mp
            self._incident("MAIN_PATH_STALLED", now, "high",
                           main_progress_count=mp, main_age_ms=ma,
                           watchdog_context=f.get("watchdog_context"),
                           watchdog_remaining_ms=f.get("watchdog_remaining_ms"))
        sa = f["sample_age_ms"]
        s_st = sa > self.cfg.sample_deadline_ms
        if s_st and not self.samp_open:
            self.samp_open = True
            self._incident("SAMPLER_STALLED", now, "high", sample_age_ms=sa,
                           last_sample_seq=f.get("last_sample_seq"))
        elif not s_st and self.samp_open:
            self.samp_open = False
            self._incident("SAMPLER_RESUMED", now, "info")
        if prev is not None:
            for key in ("activity", "suspect"):
                if f.get(key) != prev.get(key):
                    self._transition(now, key.upper(), f"{prev.get(key)} -> {f.get(key)}")
        row = {k: f.get(k) for k in HEALTH_FIELDS}
        row["host_time"] = self.wall.isoformat(timespec="milliseconds") if self.wall else None
        row["host_monotonic_s"] = round(now, 3)
        row["mcu_log_time_s"] = rec.mcu_log_time_s
        row["log_clock_s"] = (rec.mcu_log_time_s if rec.mcu_log_time_s is not None
                              else round(now, 3))
        if f.get("utc_valid") != 1:
            row["utc_ms"] = None
        if f.get("runtime_valid") != 1:
            for k in ("top_thread", "top_state", "top_priority", "top_cpu_x100", "idle_cpu_x100"):
                row[k] = None
        else:
            self.rt_rows += 1
            self.top_hist[f.get("top_thread")] += 1
            if f.get("idle_cpu_x100") == 0:
                self.idle0 += 1
        self.health.append(row)
        self.health_store.append(row)
        self.totals["health"] += 1
        if self.sink:
            self.sink.health(row, self.wall)
        self.last_health, self.last_health_now = f, now
        self.last_uptime_ms, self.last_uptime_boot = f["uptime_ms"], f.get("boot_id")
        self.last_health_mcu_log_time_s = rec.mcu_log_time_s

    def _check_heartbeat(self, now):
        if not self.serial_up or self.last_health_now is None or self.hb_open:
            return
        gap = now - self.last_health_now
        if gap > self.cfg.heartbeat_timeout_s:
            self.hb_open = True
            lh = self.last_health or {}
            self._incident(
                "MCU_UART_UNRESPONSIVE", now, "high", gap_s=round(gap, 3),
                window_host_monotonic_s=[round(self.last_health_now, 3), round(now, 3)],
                last_good_mcu_log_time_s=self.last_health_mcu_log_time_s,
                last_good_uptime_ms=lh.get("uptime_ms"),
                last_activity=lh.get("activity"),
                last_watchdog_context=lh.get("watchdog_context"),
                last_watchdog_remaining_ms=lh.get("watchdog_remaining_ms"),
                note="serial port still open; distinct from SERIAL_DISCONNECTED")

    # ---- flow
    def _flow(self, rec, now):
        f = rec.f
        ev, boot, th, arg = str(f["event"]), f["boot_id"], f.get("thread"), f.get("arg")
        ls = self.flow_seq.get(boot)
        if ls is not None and f["seq"] > ls + 1:
            self._incident("FLOW_SEQ_GAP", now, "high", missing=f["seq"] - ls - 1)
        self.flow_seq[boot] = f["seq"]
        pair = None
        ms = re.match(r"^(.*)_(START|BEGIN)$", ev)
        md = re.match(r"^(.*)_(DONE|END|COMPLETE)$", ev)
        if ms:
            key = (boot, th, ms.group(1), arg)
            if key in self.open_flow:
                self._incident("FLOW_START_REPEATED", now, op=ms.group(1), arg=arg)
            self.open_flow[key] = rec
        elif md:
            key = (boot, th, md.group(1), arg)
            st = self.open_flow.pop(key, None)
            if st is None:
                self._incident("FLOW_DONE_WITHOUT_START", now, op=md.group(1), arg=arg)
            elif is_int(f.get("uptime_ms")) and is_int(st.f.get("uptime_ms")):
                pair = f["uptime_ms"] - st.f["uptime_ms"]
        row = {k: f.get(k) for k in FLOW_FIELDS}
        row["thread_ptr"], row["pair_ms"] = hexw(f.get("thread_ptr")) or f.get("thread_ptr"), pair
        row["host_time"] = self.wall.isoformat(timespec="milliseconds") if self.wall else None
        row["host_monotonic_s"] = round(now, 3)
        row["mcu_log_time_s"] = rec.mcu_log_time_s
        row["log_clock_s"] = (rec.mcu_log_time_s if rec.mcu_log_time_s is not None
                              else round(now, 3))
        self.counts["flow"] += 1
        if self.sink:
            self.sink.flow(row, self.wall)

    # ---- crash analysis (evidence and inference kept separate)
    def analyze_crash(self, c):
        if isinstance(c, dict) and "analysis" in c:
            return c["analysis"]
        cr = c.get("crash") or {}

        def pick(*exact, sub=None):
            for k in exact:
                if k in cr:
                    return cr[k]
            if sub:
                for k, v in cr.items():
                    kl = k.lower()
                    if sub in kl and not kl.endswith("_ptr"):
                        return v
            return None
        flow = sorted(c["flow"], key=lambda x: x.get("seq", 0) if is_int(x.get("seq")) else 0)
        sched = sorted(c["sched"], key=lambda x: (x.get("seq", x.get("idx", 0))
                                                  if is_int(x.get("seq", x.get("idx", 0))) else 0))
        opened, last_done = {}, None
        for x in flow:
            ev = str(x.get("event", ""))
            ms, md = re.match(r"^(.*)_START$", ev), re.match(r"^(.*)_DONE$", ev)
            if ms:
                opened[(x.get("thread"), ms.group(1), x.get("arg"))] = x
            elif md:
                opened.pop((x.get("thread"), md.group(1), x.get("arg")), None)
                last_done = x
        last_sched = None
        if sched:
            s = sched[-1]
            last_sched = next((s[k] for k in ("thread", "name", "to_thread", "next_thread")
                               if k in s), s)
        reason = pick("reason", "fatal_reason", sub="reason")
        pc, lr = pick("pc", sub="pc"), pick("lr", sub="lr")
        snap = next((s for s in self.snapshots if s["f"].get("boot_id") == c["boot_id"]), None)
        out = {
            "evidence": {
                "previous_boot_id": c["boot_id"],
                "crash_record": cr,
                "fatal_reason": reason,
                "fatal_reason_text": FATAL_REASONS.get(reason, "unknown code"),
                "fatal_thread": pick("thread", "thread_name", "fatal_thread", sub="thread"),
                "pc_raw": hexw(pc) if is_int(pc) else pc,
                "lr_raw": hexw(lr) if is_int(lr) else lr,
                "xpsr_raw": pick("xpsr", sub="xpsr"),
                "last_scheduled_thread": last_sched,
                "last_completed_flow": last_done,
                "open_flow_operations": [
                    {"thread": k[0], "op": k[1], "arg": k[2], "uptime_ms": v.get("uptime_ms")}
                    for k, v in opened.items()],
                "flow_prev_count": len(flow), "sched_prev_count": len(sched),
                "flow_timeline": flow, "sched_timeline": sched,
                "snapshot": snap["f"] if snap else None},
            "symbols": {
                "elf_sha256": self.resolver.sha or None,
                "pc": self.resolver.resolve(pc),
                "lr": self.resolver.resolve(lr),
                "note": "ELF match is NOT verified from the log alone."},
            "inference": None}
        if reason in (0x80000001, 0x80000002):
            last_open = list(opened.values())[-1] if opened else None
            out["inference"] = (
                "INFERENCE (not proven): software watchdog reset, so zero "
                "PC/LR is expected. Blocked path is likely the last unmatched "
                f"START: {last_open.get('event') if last_open else 'none found'}; "
                "watchdog_context from the retained snapshot: "
                f"{(snap['f'].get('watchdog_context') if snap else 'n/a')}.")
        return out

    # ---- loading a saved run (runs.load_run) ----------------------------
    @staticmethod
    def _i2c_battery_fields(row: dict) -> dict:
        """Map one gauge row (device "batN") into the battery-N sample schema."""
        n = device_number(row.get("device"))
        if n is None:
            return {}
        p = prefix(n)
        quality = row.get("quality") or []

        def current_ma(amps_key: str, microamps_key: str):
            microamps = row.get(microamps_key)
            if isinstance(microamps, (int, float)):
                return microamps / 1000.0
            amps = row.get(amps_key)
            return amps * 1000.0 if isinstance(amps, (int, float)) else None

        current = current_ma("current_a", "current_ua")
        out = {p + "available": 1, p + "valid": 1,
               p + "vcell_mv": (row.get("voltage_v") * 1000
                                if isinstance(row.get("voltage_v"), (int, float)) else None),
               p + "current_ma": current,
               p + "soc_pct": row.get("soc_pct"),
               p + "temp_c": row.get("temperature_c"),
               p + "pckp_mv": (row.get("voltage_rep_v") * 1000
                               if isinstance(row.get("voltage_rep_v"), (int, float)) else None),
               p + "avg_current_ma": current_ma("avg_current_a", "avg_current_ua"),
               p + "current_rep_ma": current_ma("current_rep_a", "current_rep_ua"),
               p + "cycles": row.get("cycles_raw"),
               p + "charging": (1 if isinstance(current, (int, float)) and current > 0 else 0),
               p + "error": (1 if quality != ["valid"] else 0)}
        # RepCap/FullCapRep are slow-register values. Do not replace the last
        # valid slow value with None on an intervening fast sample.
        for key in ("rep_cap_mah", "full_cap_mah"):
            if row.get(key) is not None:
                out[p + key] = row[key]
        return out

    @staticmethod
    def _i2c_unavailable(device: str, fields: dict) -> dict:
        """A stale battery: same keys, no values, marked unavailable/invalid."""
        p = prefix(device_number(device))
        out = {k: None for k in fields}
        out[p + "available"], out[p + "valid"] = 0, 0
        return out

    def ingest_i2c(self, row: dict, wall=None, now: float = 0.0, publish: bool = True,
                   replay_clock: float | None = None):
        """Expose direct I2C readings (devices bat1..batN) as battery series.

        The other battery's last reading is merged only while it is fresh
        (same rule as the UART path); otherwise it is published unavailable,
        so a dead gauge never looks live. `replay_clock` (wall seconds) is used
        by load_i2c, where unchanged readings are stored only every keepalive."""
        with self.lock:
            device = str(row.get("device", ""))
            fields = self._i2c_battery_fields(row)
            if not fields:
                return
            previous = self._i2c_latest.get(device)
            if previous:
                p = prefix(device_number(device))
                for key in (p + "rep_cap_mah", p + "full_cap_mah"):
                    if key not in fields and key in previous:
                        fields[key] = previous[key]
            self._i2c_latest[device] = fields
            self._i2c_latest_now[device] = now
            fresh_s = max(5.0, self.cfg.i2c_interval_s * 3.0)
            if replay_clock is None:
                ages = {d: now - self._i2c_latest_now.get(d, -1e9) for d in self._i2c_latest}
            else:
                self._i2c_replay_clock[device] = replay_clock
                fresh_s += max(0.0, self.cfg.i2c_keepalive_s)
                ages = {d: replay_clock - self._i2c_replay_clock.get(d, -1e18) for d in self._i2c_latest}
            fresh = {d: age <= fresh_s for d, age in ages.items()}
            if not publish:
                return
            wall = wall or self.wall or datetime.now(self.tz)
            utc_ms = int(wall.timestamp() * 1000)
            sample = {"boot_id": "i2c", "seq": row.get("seq"),
                      "host_time": wall.isoformat(timespec="milliseconds"),
                      "host_monotonic_s": round(now, 3), "mcu_log_time_s": None,
                      "log_clock_s": round(now, 3), "uptime_ms": None,
                      "utc_valid": 1, "utc_ms": utc_ms,
                      "utc_iso": wall.isoformat(timespec="milliseconds"),
                      "local_time": wall.isoformat(timespec="milliseconds"),
                      "charger_present": None, "failed_reads": None,
                      "source": row.get("source") or "max17332_i2c"}
            charger_rows = [r for d, r in self._i2c_latest.items()
                            if fresh.get(d) and r.get("charger_present") is not None]
            if charger_rows:
                sample["charger_present"] = int(any(r["charger_present"] for r in charger_rows))
            for b in sorted(self._i2c_latest, key=device_number):
                latest = self._i2c_latest[b]
                if latest:
                    sample.update(latest if fresh.get(b) else self._i2c_unavailable(b, latest))
            self._track_ranges(sample)
            self.counts["committed"] += 1
            self.totals["samples"] += 1
            self._rate_event(now, "sample")
            self.samples.append(sample)
            self.series.append(sample)
            self.last_sample_now = now

    def load_sample(self, row: dict):
        with self.lock:
            boot = row.get("boot_id")
            if boot != self.boot:
                self.boot = boot
                self.boots.append(boot)
            self._track_ranges(row)
            self.counts["committed"] += 1
            self.totals["samples"] += 1
            self.samples.append(row)
            self.series.append(row)
            if row.get("source") == "ble_bridge":
                self._bridge_last_battery_key = (boot, row.get("seq"))

    def load_i2c(self, row: dict):
        """Load a stored direct-I2C row into the battery series."""
        wall = None
        try:
            wall = datetime.fromisoformat(str(row.get("ts", "")))
        except ValueError:
            pass
        self.ingest_i2c(row, wall=wall, now=0.0,
                        replay_clock=wall.timestamp() if wall is not None else None)

    def load_health(self, row: dict):
        with self.lock:
            self.counts["MCU_HEALTH_V1"] += 1
            self.totals["health"] += 1
            self.health.append(row)
            self.health_store.append(row)
            self.last_health = row

    def load_incident(self, inc: dict):
        with self.lock:
            typ = inc.get("type", "UNKNOWN")
            self.incidents.append(inc)
            self.problems[typ] += 1
            self.totals["incidents"] += 1
            d = inc.get("detail") or {}
            if typ == "INCOMPLETE_GROUP":
                self.counts["incomplete"] += 1
            elif typ == "SEQ_GAP" and is_int(d.get("count")):
                self.counts["missing_samples"] += d["count"]
            elif typ == "DUPLICATE_RECORD":
                self.counts["duplicates"] += 1
            elif typ == "BOOT_CHANGE":
                self._transition(inc.get("log_clock_s") or 0.0, "RESET",
                                 f"{d.get('old')} -> {d.get('new')}")

    def load_flow(self, row: dict):
        with self.lock:
            self.counts["flow"] += 1

    def load_crash(self, boot_id, analysis: dict):
        with self.lock:
            self.crashes[boot_id] = {"boot_id": boot_id, "analysis": analysis}

    # ---- snapshots for GUI + report
    def tail(self, name: str, seen: int):
        """(items appended to `name` since the caller saw `seen` of them, new total).
        Items older than the in-memory window are skipped."""
        src = {"incidents": self.incidents, "samples": self.samples,
               "health": self.health, "transitions": self.transitions}[name]
        with self.lock:
            total = self.totals[name]
            new = min(max(total - seen, 0), len(src))
            items = list(src)[len(src) - new:] if new else []
            return items, total

    def snapshot(self):
        with self.lock:
            return {"samples": list(self.samples), "health": list(self.health),
                    "incidents": list(self.incidents),
                    "threads": dict(self.threads), "modules": dict(self.modules),
                    "counts": dict(self.counts), "boot": self.boot,
                    "conn": self.conn_state, "transitions": list(self.transitions),
                    "last_sample": self.samples[-1] if self.samples else None,
                    "last_health": self.health[-1] if self.health else None,
                    "last_sample_now": self.last_sample_now,
                    "last_invalid_now": self.last_invalid_now,
                    "last_rx_now": self.last_rx_now, "now": self.now,
                    "rx_rate": self._rx_rate_snapshot(self.now)}

    def report(self):
        with self.lock:
            c, L = self.counts, []
            L.append("=== logmon report ===")
            if self.sink:
                L.append(f"output dir : {self.sink.dir}")
            L.append(f"lines {c['lines']}, unrelated {c['other_lines']}, "
                     f"rejected {c['rejected']}, boots {self.boots}")
            L.append("records    : " + ", ".join(f"{k}={c[k]}" for k in TOKENS if c[k]))
            L.append(f"samples    : committed {c['committed']}, incomplete "
                     f"{c['incomplete']}, duplicates {c['duplicates']}, "
                     f"missing(seq gaps) {c['missing_samples']}")
            if c["processing_errors"] or c["host_dropped"]:
                L.append(f"host       : processing errors {c['processing_errors']}, "
                         f"queue drops {c['host_dropped']}")
            for i in sorted({b for b, _k in self.rng} | set(DEFAULT_IDS)):
                parts = []
                for kk, lab in (("v", "mV"), ("i", "mA"), ("t", "C")):
                    if (i, kk) in self.rng:
                        lo, hi = self.rng[(i, kk)]
                        parts.append(f"{lab} {lo}..{hi}")
                L.append(f"BAT{i} range : " + (", ".join(parts) or "no valid data"))
            L.append(f"health     : {c['MCU_HEALTH_V1']} rows, top threads "
                     f"{dict(self.top_hist.most_common(3))}")
            L.append(f"flow       : {c['flow']} events, "
                     f"{len(self.open_flow)} START ops still open")
            L.append("incidents  : " + (", ".join(
                f"{k}={v}" for k, v in sorted(self.problems.items())) or "none"))
            notable = [i for i in self.incidents if i.get("severity") != "info"][:15]
            for inc in notable:
                L.append(f"  - [{inc['log_clock_s']}s] {inc['type']}: "
                         f"{json.dumps(inc['detail'], default=str)[:160]}")
            if self.threads:
                L.append("threads (latest 60 s scan):")
                for n, t in self.threads.items():
                    L.append(f"  {n:<14} stack {t.get('stack_used_b')}/"
                             f"{t.get('stack_size_b')} B ({t.get('stack_used_pct')}%), "
                             f"cpu {t.get('cpu_lifetime_pct')}%")
            for pb, cr in self.crashes.items():
                a = self.analyze_crash(cr)
                e = a["evidence"]
                L.append(f"crash of boot {pb}: reason {e['fatal_reason']} "
                         f"({e['fatal_reason_text']}), fatal thread "
                         f"{e['fatal_thread']}, PC {e['pc_raw']}, LR {e['lr_raw']}")
                L.append(f"  last scheduled {e['last_scheduled_thread']}, open "
                         f"ops {e['open_flow_operations']}")
                if a["inference"]:
                    L.append("  " + a["inference"])
            obs = []
            if self.rt_rows >= 10 and self.idle0 / self.rt_rows >= 0.9:
                obs.append(f"idle_cpu_x100 == 0 in {self.idle0}/{self.rt_rows} "
                           "runtime-valid health rows (idle thread starved, or "
                           "counter not populated; check for a busy loop).")
            if self.sample_obs["charging_flag_vs_charger"]:
                obs.append(f"charging=1 with charger_present=0 and negative "
                           f"current in {self.sample_obs['charging_flag_vs_charger']} "
                           "samples (raw flag stored as-is; meaning unconfirmed).")
            if obs:
                L.append("observations (inference, not proven causes):")
                L += ["  * " + o for o in obs]
            return "\n".join(L)
