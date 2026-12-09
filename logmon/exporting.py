"""Complete data export: every recorded row of a run, every column, as CSV.

Rows are streamed from the run's telemetry.sqlite3 (never loaded at once), so
a 14-day run exports in seconds with constant memory. Files are UTF-8 with a
byte-order mark so Excel shows units and symbols correctly. Because Excel
stops at 1,048,576 rows, `split_rows` writes part files.
"""
from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from . import blocks
from .replay import BackgroundJob
from .runs import _table, decode_payload
from .batteries import DEFAULT_IDS
from .sink import FLOW_FIELDS, HEALTH_FIELDS, SAMPLE_FIELDS, _meta_ids, sample_fields

INCIDENT_FIELDS = ["wall_time", "host_monotonic_s", "mcu_log_time_s", "log_clock_s",
                   "boot_id", "type", "severity",
                   "last_health_uptime_ms", "last_activity", "last_watchdog_context", "detail"]
I2C_FIELDS = ["ts", "seq", "device", "bus", "address", "source", "voltage_v", "current_a", "temperature_c", "soc_pct",
              "charger_present", "fault_flags", "alerts", "quality", "repeat",
              "current_ua", "avg_current_ua", "current_rep_ua",
              "rsense_mohm", "avg_voltage_v", "avg_current_a", "avg_temperature_c",
              "voltage_rep_v", "current_rep_a", "rep_cap_mah", "full_cap_mah", "tte_s", "ttf_s",
              "cycles_raw", "age_pct", "chg_stat", "prot_status", "prot_alrt", "fprot_stat",
              "hprot_cfg2", "charge_fet_on", "discharge_fet_on", "comm_stat", "nprot_cfg", "npack_cfg", "nbatt_status"]
I2C_EVENT_FIELDS = ["ts", "device", "bus", "address", "event", "state", "failures",
                    "charger_present", "error"]
I2C_CONTROL_FIELDS = ["ts", "device", "bus", "address", "control", "allowed",
                     "write_verified", "charge_allowed", "charge_fet_on", "discharge_fet_on",
                     "override_enabled", "block_charge", "prot_status", "prot_alrt"]
BRIDGE_FIELDS = ["ts", "host_monotonic_s", "source", "version", "message_type",
                 "length", "crc32", "frame_hex"]
DAMAGED_BRIDGE_FIELDS = ["ts", "host_monotonic_s", "source", "status", "bad_index",
                         "received_length", "expected_length", "expected_crc32",
                         "actual_crc32", "frame_hex"]
KINDS = {"samples": ("sample", SAMPLE_FIELDS), "health": ("health", HEALTH_FIELDS),
         "flow": ("flow", FLOW_FIELDS), "incidents": ("incident", INCIDENT_FIELDS),
         "i2c": ("i2c", I2C_FIELDS), "i2c_events": ("i2c_event", I2C_EVENT_FIELDS),
         "i2c_controls": ("i2c_control", I2C_CONTROL_FIELDS),
         "bridge_frames": ("bridge_frame", BRIDGE_FIELDS),
         "bridge_damaged": ("bridge_damaged", DAMAGED_BRIDGE_FIELDS)}
EXCEL_ROWS = 1_000_000          # rows per part file when splitting for Excel


def db_path(run_dir) -> Path:
    return Path(run_dir) / "telemetry.sqlite3"


def _ro(db: Path):
    return closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5))


def count_rows(run_dir, kind: str) -> int:
    db = db_path(run_dir)
    if not db.is_file():
        return 0
    with _ro(db) as con:
        if KINDS[kind][0] == "i2c" and blocks.has_blocks(con):
            return blocks.count(con)
        table, _ = _table(con)
        return con.execute(f"SELECT COUNT(*) FROM {table} WHERE kind = ?", (KINDS[kind][0],)).fetchone()[0]


def _session_ids(con) -> list[int]:
    """Battery ids a session recorded in session_meta (older sessions: none)."""
    try:
        row = con.execute("SELECT value FROM session_meta WHERE key='batteries'").fetchone()
    except sqlite3.Error:
        return []
    return _meta_ids(row[0]) if row else []


def cell(v):
    """CSV cell text: empty for null, JSON for nested values."""
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return v


def _part_path(out: Path, part: int) -> Path:
    return out if part == 0 else out.with_name(f"{out.stem}_part{part + 1}{out.suffix}")


def _row_chunks(con, db_kind: str):
    """Lists of decoded rows of one kind, in stored order."""
    if db_kind == "i2c" and blocks.has_blocks(con):
        for (data,) in con.execute("SELECT data FROM i2c_blocks ORDER BY id"):
            yield blocks.decode(data)
        return
    table, payload_col = _table(con)
    compact = table == "telemetry_v3"
    cur = con.execute(f"SELECT {payload_col} FROM {table} WHERE kind = ? ORDER BY id", (db_kind,))
    while True:
        chunk = cur.fetchmany(5000)
        if not chunk:
            return
        yield [decode_payload(payload, compact) for (payload,) in chunk]


def export_kind(run_dir, kind: str, out_path, split_rows: int | None = None,
                cancel=None, progress=None) -> list[Path]:
    """Write every row of `kind` ("samples", "health", "flow", "incidents") to
    CSV. Returns the files written. cancel() -> bool stops early (the files
    written so far stay valid CSV); progress(fraction) reports progress."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}; choose one of {', '.join(KINDS)}")
    db = db_path(run_dir)
    if not db.is_file():
        raise FileNotFoundError(f"{db} not found: this source has no run database")
    db_kind, fields = KINDS[kind]
    if kind == "samples":
        with _ro(db) as con:
            fields = sample_fields(sorted(set(DEFAULT_IDS) | set(_session_ids(con))))
    out = Path(out_path)
    total = max(count_rows(run_dir, kind), 1)
    files: list[Path] = []
    fh = writer = None
    rows = part_rows = 0
    try:
        with _ro(db) as con:
            for chunk in _row_chunks(con, db_kind):
                for row in chunk:
                    if writer is None or (split_rows and part_rows >= split_rows):
                        if fh is not None:
                            fh.close()
                        path = _part_path(out, len(files))
                        fh = open(path, "w", newline="", encoding="utf-8-sig")
                        writer = csv.writer(fh)
                        writer.writerow(fields)
                        files.append(path)
                        part_rows = 0
                    writer.writerow([cell(row.get(f)) for f in fields])
                    rows += 1
                    part_rows += 1
                if progress is not None:
                    progress(rows / total)
                if cancel is not None and cancel():
                    break
    finally:
        if fh is not None:
            fh.close()
    if not files:                                  # no rows: still a valid file with a header
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(fields)
        files.append(out)
    return files


class ExportJob(BackgroundJob):
    """export_kind on a worker thread with progress and cancel."""

    def __init__(self, run_dir, kind: str, out_path, split_rows: int | None = None):
        super().__init__()
        self.run_dir, self.kind, self.out_path, self.split_rows = run_dir, kind, out_path, split_rows
        self.files: list[Path] = []

    def work(self):
        self.files = export_kind(self.run_dir, self.kind, self.out_path, self.split_rows,
                                 cancel=lambda: self.cancel_evt.is_set(),
                                 progress=lambda f: setattr(self, "progress", f))
        self.progress = 1.0


class RowReader:
    """Random access to the rows of one kind for a virtual table: row k is
    fetched by id in pages of `page` rows, with a small page cache. Rows
    appended later (live recording) appear after refresh()."""

    def __init__(self, run_dir, kind: str, page: int = 256, cache_pages: int = 64):
        import numpy as np
        self.np = np
        self.kind, (self.db_kind, self.fields) = kind, KINDS[kind]
        self.db = db_path(run_dir)
        self.page, self.cache_pages = page, cache_pages
        self.con = sqlite3.connect(f"file:{self.db.as_posix()}?mode=ro", uri=True, timeout=5,
                                   check_same_thread=False)
        self.ids = np.zeros(0, dtype=np.int64)
        self.cache: dict[int, list] = {}
        self.table, self.payload_col = None, None
        self.compact = False
        self.blocks = False                       # I2C rows stored as blocks (blocks.py)
        self.bids = np.zeros(0, dtype=np.int64)   # block ids
        self.cum = np.zeros(1, dtype=np.int64)    # rows before each block, then the total
        self.block_cache: dict[tuple, list] = {}
        self.refresh()

    def close(self) -> None:
        self.con.close()

    def refresh(self) -> int:
        """Load ids appended since the last call; returns the new row count."""
        self.blocks = self.db_kind == "i2c" and blocks.has_blocks(self.con)
        if self.blocks:
            found = self.con.execute("SELECT id, n FROM i2c_blocks ORDER BY id").fetchall()
            self.bids = self.np.asarray([r[0] for r in found], dtype=self.np.int64)
            self.cum = self.np.concatenate(([0], self.np.cumsum([r[1] for r in found]))).astype(self.np.int64)
            return int(self.cum[-1])
        last = int(self.ids[-1]) if self.ids.size else 0
        self.table, self.payload_col = _table(self.con)
        self.compact = self.table == "telemetry_v3"
        new = [r[0] for r in self.con.execute(
            f"SELECT id FROM {self.table} WHERE kind = ? AND id > ? ORDER BY id", (self.db_kind, last))]
        if new:
            self.ids = self.np.concatenate([self.ids, self.np.asarray(new, dtype=self.np.int64)])
            self.cache.pop(len(self.ids) // self.page, None)
            self.cache.pop((len(self.ids) - len(new)) // self.page, None)
        return int(self.ids.size)

    def __len__(self) -> int:
        return int(self.cum[-1]) if self.blocks else int(self.ids.size)

    def _block_rows(self, bi: int) -> list:
        key = (int(self.bids[bi]), int(self.cum[bi + 1] - self.cum[bi]))
        rows = self.block_cache.get(key)
        if rows is None:
            r = self.con.execute("SELECT data FROM i2c_blocks WHERE id = ?", (key[0],)).fetchone()
            rows = blocks.decode(r[0]) if r else []
            if len(self.block_cache) >= 16:
                self.block_cache.pop(next(iter(self.block_cache)))
            self.block_cache[key] = rows
        return rows

    def row(self, k: int) -> dict:
        if self.blocks:
            if not 0 <= k < int(self.cum[-1]):
                return {}
            bi = int(self.np.searchsorted(self.cum, k, side="right")) - 1
            rows = self._block_rows(bi)
            i = k - int(self.cum[bi])
            return rows[i] if i < len(rows) else {}
        p = k // self.page
        rows = self.cache.get(p)
        if rows is None:
            a = p * self.page
            b = min(a + self.page, len(self.ids)) - 1
            cur = self.con.execute(f"SELECT {self.payload_col} FROM {self.table} WHERE kind = ? AND id BETWEEN ? AND ? "
                                   f"ORDER BY id", (self.db_kind, int(self.ids[a]), int(self.ids[b])))
            rows = []
            for (payload,) in cur:
                rows.append(decode_payload(payload, self.compact))
            if len(self.cache) >= self.cache_pages:
                self.cache.pop(next(iter(self.cache)))
            self.cache[p] = rows
        i = k - p * self.page
        return rows[i] if i < len(rows) else {}

    def find_seq(self, seq: int) -> int | None:
        """Row index of the newest sample with this sequence number."""
        if self.blocks:
            r = self.con.execute("SELECT id FROM i2c_blocks WHERE seq0 <= ? AND seq1 >= ? ORDER BY id DESC LIMIT 1",
                                 (int(seq), int(seq))).fetchone()
            bi = int(self.np.searchsorted(self.bids, r[0])) if r else -1
            if bi < 0 or bi >= len(self.bids) or self.bids[bi] != r[0]:
                return None
            for j in range(len(self._block_rows(bi)) - 1, -1, -1):
                if self._block_rows(bi)[j].get("seq") == seq:
                    return int(self.cum[bi]) + j
            return None
        r = self.con.execute(f"SELECT id FROM {self.table} WHERE kind = ? AND seq = ? ORDER BY id DESC LIMIT 1",
                             (self.db_kind, int(seq))).fetchone()
        if r is None:
            return None
        k = int(self.np.searchsorted(self.ids, r[0]))
        return k if k < len(self.ids) and self.ids[k] == r[0] else None

    def find_utc(self, utc_ms: float) -> int | None:
        """Row index of the first sample at or after a UTC time (ms)."""
        if self.blocks:
            r = self.con.execute("SELECT id FROM i2c_blocks WHERE t1_ms >= ? ORDER BY id LIMIT 1",
                                 (float(utc_ms),)).fetchone()
            bi = int(self.np.searchsorted(self.bids, r[0])) if r else -1
            if bi < 0 or bi >= len(self.bids) or self.bids[bi] != r[0]:
                return None
            for j, row in enumerate(self._block_rows(bi)):
                if blocks.row_ms(row) >= utc_ms:
                    return int(self.cum[bi]) + j
            return int(self.cum[bi + 1]) if bi + 1 < len(self.bids) else None
        if self.compact:
            r = self.con.execute(f"SELECT id FROM {self.table} WHERE kind = ? AND utc_ms >= ? ORDER BY id LIMIT 1",
                                 (self.db_kind, float(utc_ms))).fetchone()
        else:
            r = self.con.execute(f"SELECT id FROM {self.table} WHERE kind = ? AND "
                                 "json_extract(payload_json, '$.utc_ms') >= ? ORDER BY id LIMIT 1",
                                 (self.db_kind, float(utc_ms))).fetchone()
        if r is None:
            return None
        return int(self.np.searchsorted(self.ids, r[0]))
