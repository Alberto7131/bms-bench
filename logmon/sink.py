"""Compact project/session storage with optional forensic sidecar files.

Normal sessions contain only ``telemetry.sqlite3``.  Raw and tabular sidecars
are enabled only with the forensic logging setting.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
import zlib
from functools import wraps
from datetime import datetime
from pathlib import Path

from . import blocks, codec
from .batteries import DEFAULT_IDS, prefix, row_ids
from .config import Config, get_tz
from .parsing import BAT_NUM, BAT_STATE, REG_WORDS, safe_name

SCHEMA_VERSION = "5-blocks"               # I2C rows in column-wise blocks (blocks.py)
PACKED_SCHEMA_VERSION = "4-packed"        # one packed blob per I2C row; kept when resuming such a session
LEGACY_SCHEMA_VERSION = "3-compact"       # plain zlib JSON blobs; kept when resuming such a session
ROTATE_RETRY_S = 60.0


def _meta_ids(text) -> list[int]:
    """session_meta 'batteries' ("1,2,3") -> [1, 2, 3]; bad or missing -> []."""
    out = []
    for part in str(text or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) > 0:
            out.append(int(part))
    return out


def recording_operation(fn):
    """Latch a storage fault without recursively logging to the failed disk."""
    @wraps(fn)
    def run(self, *args, **kwargs):
        if getattr(self, "recording_error", None):
            return None
        try:
            return fn(self, *args, **kwargs)
        except (OSError, sqlite3.Error) as exc:
            self.recording_error = f"{type(exc).__name__}: {exc}"
            return None
    return run


def csv_line(vals):
    b = io.StringIO()
    csv.writer(b, lineterminator="\n").writerow(vals)
    return b.getvalue()


class RollFile:
    """Append-only text file that rolls over by size.

    Rotation renames the full file aside. On Windows the rename fails while
    another program (Excel, a viewer) holds the file open; then the file is
    reopened, writing continues, and rotation is retried later.
    """

    def __init__(self, path, header="", max_bytes=0):
        self.path, self.header, self.max = Path(path), header, max_bytes
        self.fh = None
        self.size = 0
        self.closed = False
        self.rotation_failures = 0
        self._retry_at = 0.0
        self._open()

    def _open(self):
        self.fh = open(self.path, "a", encoding="utf-8", newline="")
        self.size = self.path.stat().st_size
        if self.size == 0 and self.header:
            self.fh.write(self.header)
            self.size = len(self.header)

    def _rotate(self):
        self.fh.close()
        n = 0
        while True:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            dst = self.path.with_name(f"{self.path.stem}.{stamp}_{n}{self.path.suffix}")
            if not dst.exists():
                break
            n += 1
        try:
            self.path.rename(dst)
        except OSError:
            self.rotation_failures += 1
            self._retry_at = time.monotonic() + ROTATE_RETRY_S
        self._open()

    def write(self, text):
        if self.closed:
            return
        if (self.max and self.size + len(text) > self.max
                and time.monotonic() >= self._retry_at):
            self._rotate()
        self.fh.write(text)
        self.size += len(text)

    def flush(self):
        if self.closed:
            return
        try:
            self.fh.flush()
        except ValueError:
            pass

    def close(self):
        if self.closed:
            return
        self.flush()
        self.fh.close()
        self.closed = True


def sample_fields(ids=DEFAULT_IDS):
    """CSV columns of a sample row for batteries `ids`."""
    f = ["boot_id", "seq", "host_time", "host_monotonic_s", "mcu_log_time_s",
         "log_clock_s", "uptime_ms",
         "utc_valid", "utc_ms", "utc_iso", "local_time", "charger_present",
         "failed_reads"]
    for i in ids:
        p = prefix(i)
        f += [p + k for k in ("available", "valid")]
        f += [p + k for k in BAT_NUM[:5]] + [p + "soc_pct"]
        f += [p + "temp_c_x100", p + "temp_c"] + [p + k for k in BAT_NUM[6:]]
        f += [p + "utc_ms"] + [p + k for k in BAT_STATE]
        f += [p + "reg_valid"] + [p + "reg_" + k for k in REG_WORDS]
    seen, out = set(), []
    for k in f:
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


SAMPLE_FIELDS = sample_fields()          # batteries 1 and 2 (the forensic samples.csv header)
HEALTH_FIELDS = [
    "host_time", "host_monotonic_s", "mcu_log_time_s", "log_clock_s",
    "boot_id", "health_seq", "uptime_ms", "utc_valid", "utc_ms",
    "activity", "activity_age_ms", "main_progress_count", "main_age_ms",
    "samples", "last_sample_seq", "sample_age_ms", "stop_requested",
    "watchdog_armed", "watchdog_remaining_ms", "watchdog_context", "ram",
    "ram_scan_age_ms", "threads", "stack_max_pct", "stack_min_free_b",
    "runtime_valid", "top_thread", "top_state", "top_priority",
    "top_cpu_x100", "idle_cpu_x100", "suspect", "modem_powered",
    "modem_registered", "registration", "rssi", "mqtt_active", "flash_ready",
    "flash_failures", "flash_sector", "flash_offset"]
FLOW_FIELDS = ["host_time", "host_monotonic_s", "mcu_log_time_s", "log_clock_s",
               "boot_id", "seq", "uptime_ms", "thread",
               "thread_ptr", "event", "status", "arg", "activity", "pair_ms"]

DB_SCHEMA = """
    CREATE TABLE IF NOT EXISTS telemetry_v3 (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        received_at TEXT NOT NULL,
        received_ms INTEGER NOT NULL,
        log_clock_s REAL,
        boot_id TEXT,
        seq INTEGER,
        utc_ms INTEGER,
        payload_blob BLOB NOT NULL
    );
    CREATE INDEX IF NOT EXISTS telemetry_v3_kind_time ON telemetry_v3(kind, id);
    CREATE INDEX IF NOT EXISTS telemetry_v3_boot_seq ON telemetry_v3(boot_id, seq) WHERE boot_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS telemetry_v3_kind_utc ON telemetry_v3(kind, utc_ms) WHERE utc_ms IS NOT NULL;
    CREATE TABLE IF NOT EXISTS diagnostics (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        boot_id TEXT,
        payload_blob BLOB NOT NULL
    );
    CREATE TABLE IF NOT EXISTS telemetry (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        received_at TEXT NOT NULL,
        log_clock_s REAL,
        boot_id TEXT,
        seq INTEGER,
        payload_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS telemetry_kind_time ON telemetry(kind, received_at);
    CREATE INDEX IF NOT EXISTS telemetry_boot_seq ON telemetry(boot_id, seq);
    CREATE TABLE IF NOT EXISTS session_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS annotations (
        id INTEGER PRIMARY KEY,
        axis TEXT NOT NULL,
        x REAL NOT NULL,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
"""


class Sink:
    def __init__(self, cfg: Config, source: str = "live", session_dir=None,
                 resume: bool = False, project: str = "", session_id: str = "",
                 session_name: str = ""):
        self.tz = get_tz(cfg.tz)
        if session_dir is not None:
            d = Path(session_dir)
            d.mkdir(parents=True, exist_ok=True)
        else:
            stamp = datetime.now(self.tz).strftime("run_%Y%m%d_%H%M%S")
            base = Path(cfg.out_dir) / stamp
            d, n = base, 1
            while d.exists():                  # two runs in the same second
                d = base.with_name(f"{stamp}_{n}")
                n += 1
        self.dir = d
        self.dir.mkdir(parents=True, exist_ok=True)
        self.compact = True
        self.forensic = bool(getattr(cfg, "forensic_log", False))
        if self.forensic:
            (self.dir / "by_type").mkdir(exist_ok=True)
        mb = int(cfg.max_file_mb * 1e6)
        self.s_csv = RollFile(d / "samples.csv", csv_line(SAMPLE_FIELDS), mb) if self.forensic else None
        self.s_jsl = RollFile(d / "samples.jsonl", "", mb) if self.forensic else None
        self.h_csv = RollFile(d / "health.csv", csv_line(HEALTH_FIELDS), mb) if self.forensic else None
        self.h_jsl = RollFile(d / "health.jsonl", "", mb) if self.forensic else None
        self.f_csv = RollFile(d / "flow.csv", csv_line(FLOW_FIELDS), mb) if self.forensic else None
        self.f_jsl = RollFile(d / "flow.jsonl", "", mb) if self.forensic else None
        self.inc = RollFile(d / "incidents.jsonl", "", mb) if self.forensic else None
        self.err = RollFile(d / "parse_errors.jsonl", "", mb) if self.forensic else None
        self.typed: dict[str, RollFile] = {}
        self.sample_ids: set[int] = set(DEFAULT_IDS)   # battery ids seen in sample rows
        self.mb = mb
        self.closed = False
        self.last_flush = time.monotonic()
        # SQLite mirrors the normalized telemetry; raw.log stays the forensic
        # source for every byte that came from the target.
        self.db_lock = threading.RLock()
        self.db = sqlite3.connect(self.dir / "telemetry.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        sync = str(getattr(cfg, "db_synchronous", "NORMAL")).upper()
        self.db.execute(f"PRAGMA synchronous={sync if sync in ('OFF', 'NORMAL', 'FULL') else 'NORMAL'}")
        self.flush_interval = max(0.1, float(getattr(cfg, "flush_interval_s", 1.0)))
        self.db.execute("PRAGMA wal_autocheckpoint=1000")
        self.db.executescript(DB_SCHEMA)
        existing = dict(self.db.execute("SELECT key, value FROM session_meta"))
        self.sample_ids |= set(_meta_ids(existing.get("batteries")))
        version = existing.get("schema_version", SCHEMA_VERSION)
        self.packed = version != LEGACY_SCHEMA_VERSION
        self.i2c = None
        if version == SCHEMA_VERSION:
            self.db.executescript(blocks.DDL)
            self.i2c = blocks.BlockWriter(self.db)
        for k, v in (("started_at", datetime.now(self.tz).isoformat(timespec="seconds")),
                     ("raw_log", "raw.log"), ("schema_version", SCHEMA_VERSION),
                     ("tz", cfg.tz), ("source", source), ("project", project),
                     ("session_id", session_id), ("session_name", session_name),
                     ("state", "active")):
            if resume and k in existing and k not in ("state", "source"):
                continue
            self.db.execute("INSERT OR REPLACE INTO session_meta(key, value) VALUES(?, ?)", (k, v))
        self.db.commit()

    def _all(self):
        return [rf for rf in [self.s_csv, self.s_jsl, self.h_csv, self.h_jsl, self.f_csv,
                              self.f_jsl, self.inc, self.err, *self.typed.values()] if rf is not None]

    def rotation_failures(self) -> int:
        return sum(rf.rotation_failures for rf in self._all())

    @recording_operation
    def by_type(self, kind, raw):
        if not self.forensic:
            return
        rf = self.typed.get(kind)
        if rf is None:
            rf = self.typed[kind] = RollFile(self.dir / "by_type" / f"{kind}.log", "", self.mb)
        rf.write(raw + "\n")

    @recording_operation
    def record(self, kind, row, wall=None):
        """Store one compact normalized record (see codec.py for the blob formats).

        In a packed session received_at is left empty when the payload carries
        `ts`, the same instant with the same offset; received_ms is always set.
        """
        if not isinstance(row, dict):
            return
        if kind == "i2c" and self.i2c is not None:
            with self.db_lock:
                if not self.closed:
                    self.i2c.add(row, int((wall or datetime.now(self.tz)).timestamp() * 1000))
            return
        received = (wall or datetime.now(self.tz)).isoformat(timespec="milliseconds")
        if self.packed:
            blob = codec.encode(kind, row)
            if isinstance(row.get("ts"), str):
                received = ""
        else:
            blob = zlib.compress(json.dumps(row, ensure_ascii=False, separators=(",", ":"),
                                            default=str).encode("utf-8"), 3)
        utc = row.get("utc_ms")
        if not isinstance(utc, int):
            utc = None
        with self.db_lock:
            if self.closed:
                return
            self.db.execute(
                "INSERT INTO telemetry_v3(kind, received_at, received_ms, log_clock_s, boot_id, seq, utc_ms, payload_blob) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, received, int((wall or datetime.now(self.tz)).timestamp() * 1000),
                 row.get("log_clock_s"), row.get("boot_id"), row.get("seq", row.get("health_seq")),
                 utc, sqlite3.Binary(blob)))

    def max_i2c_seq(self) -> int:
        """Highest stored I2C seq, to continue numbering after a resume."""
        with self.db_lock:
            if self.i2c is not None:
                return blocks.max_seq(self.db)
            return int(self.db.execute("SELECT MAX(seq) FROM telemetry_v3 WHERE kind = 'i2c'").fetchone()[0] or 0)

    @recording_operation
    def incident(self, inc, wall=None):
        if self.inc:
            self.inc.write(json.dumps(inc, ensure_ascii=False, default=str) + "\n")
        self.record("incident", inc, wall)
        if self.inc:
            self.inc.flush()                   # flushed immediately

    @recording_operation
    def sample(self, row, wall=None):
        new = set(row_ids(row)) - self.sample_ids
        if new:                                  # exporters size the CSV from this list
            self.sample_ids |= new
            with self.db_lock:
                if not self.closed:
                    self.db.execute("INSERT OR REPLACE INTO session_meta(key, value) VALUES('batteries', ?)",
                                    (",".join(map(str, sorted(self.sample_ids))),))
        if self.s_csv:                           # fixed header (batteries 1-2); samples.jsonl has every key
            self.s_csv.write(csv_line([row.get(k) for k in SAMPLE_FIELDS]))
            self.s_jsl.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        self.record("sample", row, wall)

    @recording_operation
    def health(self, row, wall=None):
        if self.h_csv:
            self.h_csv.write(csv_line([row.get(k) for k in HEALTH_FIELDS]))
            self.h_jsl.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        self.record("health", row, wall)

    @recording_operation
    def flow(self, row, wall=None):
        if self.f_csv:
            self.f_csv.write(csv_line([row.get(k) for k in FLOW_FIELDS]))
            self.f_jsl.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        self.record("flow", row, wall)

    @recording_operation
    def write_crash(self, boot_id, analysis: dict) -> Path:
        with self.db_lock:
            if not self.closed:
                self.db.execute("DELETE FROM diagnostics WHERE kind='crash' AND boot_id=?", (str(boot_id),))
                self.db.execute("INSERT INTO diagnostics(kind, boot_id, payload_blob) VALUES(?, ?, ?)",
                                ("crash", str(boot_id), sqlite3.Binary(zlib.compress(
                                    json.dumps(analysis, ensure_ascii=False, separators=(",", ":"), default=str).encode(), 3))))
                self.db.commit()
        return self.dir / f"crash_{safe_name(boot_id)}.json"

    @recording_operation
    def write_summary(self, text: str) -> Path:
        with self.db_lock:
            if not self.closed:
                self.db.execute("INSERT OR REPLACE INTO session_meta(key, value) VALUES('summary', ?)", (text,))
                self.db.commit()
        return self.dir / "summary.txt"

    @recording_operation
    def error(self, row: dict, wall=None):
        if self.err:
            self.err.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        self.record("parse_error", row, wall)

    @recording_operation
    def set_state(self, state: str):
        with self.db_lock:
            if not self.closed:
                self.db.execute("INSERT OR REPLACE INTO session_meta(key, value) VALUES('state', ?)", (state,))
                self.db.commit()

    @recording_operation
    def flush(self, force=False):
        if force or time.monotonic() - self.last_flush >= self.flush_interval:
            for rf in self._all():
                rf.flush()
            with self.db_lock:
                if not self.closed:
                    if self.i2c is not None:
                        self.i2c.write()
                    self.db.commit()
            self.last_flush = time.monotonic()

    def close(self):
        with self.db_lock:
            if self.closed:
                return
            self.closed = True
            try:
                if self.i2c is not None:
                    self.i2c.write()
                self.db.commit()
                try:
                    self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
            except (OSError, sqlite3.Error) as exc:
                self.recording_error = f"Final flush failed: {exc}"
            finally:
                self.db.close()
        for rf in self._all():
            rf.close()
