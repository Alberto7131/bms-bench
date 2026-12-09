"""Columnar, append-only telemetry stores for charts and analysis.

Readers get zero-copy numpy views of the first n rows. A writer only ever
writes past n, or swaps in freshly allocated arrays (growth, compaction), so
a view a reader already holds never changes underneath it.

Nulls: NaN in float columns, -1 in int8 flag columns.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

import numpy as np

from .batteries import DEFAULT_IDS, ids_in_keys, prefix, row_ids

F32, F64, I8 = np.float32, np.float64, np.int8


def _null(dtype):
    return -1 if np.issubdtype(np.dtype(dtype), np.integer) else np.nan


def _f(v):
    """A finite-or-NaN float for numbers; None for anything else (text, None)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _scaled(v, div):
    x = _f(v)
    return None if x is None else x / div


def _flag(v):
    x = _f(v)
    return None if x is None else (1 if x != 0 else 0)


@dataclass
class StoreView:
    """Rows plottable on one axis, sorted by x."""
    mode: str            # "time" (UTC epoch s) or "uptime" (device uptime s)
    x: np.ndarray        # float64, non-decreasing
    seg: np.ndarray      # boot index per row; a change breaks lines
    cols: dict           # column name -> array aligned with x
    boots: list          # boot ids; seg indexes this list
    skipped: int         # rows of the store not plottable in this mode
    version: int
    batteries: tuple = ()  # battery ids with columns (always includes DEFAULT_IDS for samples)

    def __len__(self) -> int:
        return len(self.x)

    def col(self, name: str) -> np.ndarray:
        return np.asarray(self.cols[name], dtype=np.float64)

    def span(self, start: float, end: float) -> slice:
        """Index slice of rows with start <= x <= end."""
        return slice(int(np.searchsorted(self.x, start, "left")),
                     int(np.searchsorted(self.x, end, "right")))


class ColumnStore:
    """Append dict rows into typed numpy columns.

    SPECS is a sequence of (column, dtype, extractor). The extractor maps a row
    dict to a number or None (None leaves the null value in place).
    """
    SPECS: tuple = ()
    TIME_KEY = "utc_s"
    UPTIME_KEY = "uptime_s"

    def __init__(self, cap: int):
        self.cap = max(int(cap), 16)
        self.lock = threading.Lock()
        self._n = 0
        size = min(1024, self.cap)
        self.specs = list(self.SPECS)         # per instance: SampleStore adds battery columns
        self._cols = {name: np.full(size, _null(dt), dtype=dt) for name, dt, _ in self.specs}
        self._boot = np.zeros(size, dtype=np.int32)
        self.boots: list = []
        self.version = 0
        self.dropped = 0               # oldest rows discarded by compaction
        self._cache_key = None
        self._cache: StoreView | None = None

    def __len__(self) -> int:
        return self._n

    def _prepare(self, row: dict) -> dict:
        """Hook for subclasses to derive extra keys before extraction."""
        return row

    def append(self, row: dict) -> None:
        row = self._prepare(row)
        with self.lock:
            if self._n == len(self._boot):
                self._make_room()
            k = self._n
            for name, _dt, get in self.specs:
                v = get(row)
                if v is not None:
                    self._cols[name][k] = v
            boot = row.get("boot_id")
            if not self.boots or self.boots[-1] != boot:
                self.boots.append(boot)
            self._boot[k] = len(self.boots) - 1
            self._n = k + 1
            self.version += 1

    def _make_room(self) -> None:
        size = len(self._boot)
        if size < self.cap:
            new, start, count = min(size * 2, self.cap), 0, self._n
        else:                           # full: keep the newest 75 %
            count = max(int(self.cap * 0.75), 1)
            new, start = self.cap, self._n - count
            self.dropped += start
        for name, dt, _ in self.specs:
            a = np.full(new, _null(dt), dtype=dt)
            a[:count] = self._cols[name][start:start + count]
            self._cols[name] = a
        b = np.zeros(new, dtype=np.int32)
        b[:count] = self._boot[start:start + count]
        self._boot = b
        self._n = count

    def snapshot(self):
        """(n, {column: view}, boot view, boots copy, version) under the lock."""
        with self.lock:
            n = self._n
            return (n, {k: a[:n] for k, a in self._cols.items()}, self._boot[:n],
                    list(self.boots), self.version)

    def last(self, name: str, default=None):
        """Newest value of a column as a Python number, or default when null."""
        with self.lock:
            if not self._n:
                return default
            a = self._cols[name]
            v = a[self._n - 1]
        if np.issubdtype(a.dtype, np.integer):
            return default if v == -1 else int(v)
        return default if np.isnan(v) else float(v)

    @staticmethod
    def auto_mode(utc: np.ndarray) -> str:
        """Time axis when at least half of the last 500 rows have trusted UTC."""
        tail = utc[-500:]
        if len(tail) == 0:
            return "time"
        return "time" if np.count_nonzero(np.isfinite(tail)) * 2 >= len(tail) else "uptime"

    def view(self, mode: str = "auto") -> StoreView:
        n, cols, boot, boots, version = self.snapshot()
        if mode == "auto":
            mode = self.auto_mode(cols[self.TIME_KEY])
        if self._cache_key == (version, mode, n):
            return self._cache
        if mode == "time":
            x = cols[self.TIME_KEY]
            keep = np.isfinite(x)
        elif mode == "uptime":
            x = cols[self.UPTIME_KEY]
            last = boot[-1] if n else 0
            keep = np.isfinite(x) & (boot == last)
        else:
            raise ValueError(f"unknown axis mode {mode!r}")
        if keep.all():
            c, seg = cols, boot
        else:
            x, seg = x[keep], boot[keep]
            c = {k: a[keep] for k, a in cols.items()}
        if len(x) > 1 and bool(np.any(x[1:] < x[:-1])):   # clock stepped back
            order = np.argsort(x, kind="stable")
            x, seg = x[order], seg[order]
            c = {k: a[order] for k, a in c.items()}
        v = StoreView(mode, np.asarray(x, dtype=np.float64), seg, c, boots,
                      n - len(x), version, ids_in_keys(cols))
        self._cache_key, self._cache = (version, mode, n), v
        return v


def _battery_specs(ids=DEFAULT_IDS):
    specs = []
    for b in ids:
        p = prefix(b)
        specs += [
            (p + "v", F32, lambda r, p=p: _f(r.get(p + "vcell_mv"))),
            (p + "soc", F32, lambda r, p=p: _f(r.get(p + "soc_pct"))),
            (p + "i", F32, lambda r, p=p: _f(r.get(p + "current_ma"))),
            (p + "iavg", F32, lambda r, p=p: _f(r.get(p + "avg_current_ma"))),
            (p + "t", F32, lambda r, p=p: _f(r.get(p + "temp_c"))),
            (p + "rep_cap", F32, lambda r, p=p: _f(r.get(p + "rep_cap_mah"))),
            (p + "full_cap", F32, lambda r, p=p: _f(r.get(p + "full_cap_mah"))),
            (p + "pckp", F32, lambda r, p=p: _f(r.get(p + "pckp_mv"))),
            (p + "cycles", F32, lambda r, p=p: (_scaled(r.get(p + "cycles_x100"), 100.0)
                                                if _f(r.get(p + "cycles_x100")) is not None
                                                else _f(r.get(p + "cycles")))),
            (p + "polls_fail", F32, lambda r, p=p: _f(r.get(p + "polls_fail"))),
            (p + "valid", I8, lambda r, p=p: (None if r.get(p + "available") is None
                                              else 1 if (r.get(p + "available") == 1
                                                         and r.get(p + "valid") == 1) else 0)),
            (p + "charging", I8, lambda r, p=p: _flag(r.get(p + "charging"))),
            (p + "error", I8, lambda r, p=p: _flag(r.get(p + "error"))),
            (p + "block", I8, lambda r, p=p: _flag(r.get(p + "block_charge"))),
            (p + "cross_fault", I8, lambda r, p=p: _flag(r.get(p + "cross_charge_fault"))),
            (p + "fet_off", I8, lambda r, p=p: _flag(r.get(p + "charge_fet_forced_off"))),
        ]
    return specs


class SampleStore(ColumnStore):
    """One row per committed sample (Engine._commit / ingest_i2c / load rows).

    Batteries 1 and 2 always have columns. Any other battery gets its columns
    the first time a row carries ``b{n}_available``; earlier rows read null."""
    SPECS = tuple([
        ("utc_s", F64, lambda r: _scaled(r.get("utc_ms"), 1000.0)),
        ("uptime_s", F64, lambda r: _scaled(r.get("uptime_ms"), 1000.0)),
        ("seq", F64, lambda r: _f(r.get("seq"))),
        ("charger", I8, lambda r: _flag(r.get("charger_present"))),
        ("failed_reads", F32, lambda r: _f(r.get("failed_reads"))),
    ] + _battery_specs())

    def __init__(self, cap: int):
        super().__init__(cap)
        self.batteries: tuple[int, ...] = tuple(DEFAULT_IDS)

    def _prepare(self, row: dict) -> dict:
        known = self.batteries
        new = [n for n in row_ids(row) if n not in known]
        if new:
            self.add_batteries(new)
        return row

    def add_batteries(self, ids) -> None:
        """Columns for more batteries; existing rows read null in them."""
        with self.lock:
            add = sorted(set(int(b) for b in ids) - set(self.batteries))
            if not add:
                return
            size = len(self._boot)
            for name, dt, get in _battery_specs(add):
                self._cols[name] = np.full(size, _null(dt), dtype=dt)
                self.specs.append((name, dt, get))
            self.batteries = tuple(sorted(self.batteries + tuple(add)))
            self.version += 1


class HealthStore(ColumnStore):
    """One row per accepted MCU_HEALTH_V1 (Engine health row)."""
    SPECS = (
        ("utc_s", F64, lambda r: _scaled(r.get("utc_ms"), 1000.0)),
        ("uptime_s", F64, lambda r: _scaled(r.get("uptime_ms"), 1000.0)),
        ("seq", F64, lambda r: _f(r.get("health_seq"))),
        ("main_age_ms", F32, lambda r: _f(r.get("main_age_ms"))),
        ("sample_age_ms", F32, lambda r: _f(r.get("sample_age_ms"))),
        ("activity_age_ms", F32, lambda r: _f(r.get("activity_age_ms"))),
        ("watchdog_remaining_ms", F32, lambda r: _f(r.get("watchdog_remaining_ms"))),
        ("idle_cpu", F32, lambda r: _scaled(r.get("idle_cpu_x100"), 100.0)),
        ("top_cpu", F32, lambda r: _scaled(r.get("top_cpu_x100"), 100.0)),
        ("stack_max_pct", F32, lambda r: _f(r.get("stack_max_pct"))),
        ("stack_min_free_b", F32, lambda r: _f(r.get("stack_min_free_b"))),
        ("rssi", F32, lambda r: _f(r.get("rssi"))),
        ("flash_failures", F32, lambda r: _f(r.get("flash_failures"))),
        ("modem_registered", I8, lambda r: _flag(r.get("modem_registered"))),
        ("mqtt_active", I8, lambda r: _flag(r.get("mqtt_active"))),
        ("activity", I8, lambda r: r.get("_activity_idx")),
    )

    def __init__(self, cap: int):
        super().__init__(cap)
        self.activities: list[str] = []       # index -> activity name

    def _prepare(self, row: dict) -> dict:
        act = row.get("activity")
        if act is None:
            return row
        name = str(act)
        with self.lock:
            if name not in self.activities:
                if len(self.activities) >= 127:
                    return row
                self.activities.append(name)
            idx = self.activities.index(name)
        return {**row, "_activity_idx": idx}
