"""Settings: one dataclass, typed load/save to %APPDATA%\\logmon\\settings.json."""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None


def default_out_dir() -> Path:
    """Run folders go to Documents\\logmon (never into the install folder)."""
    return Path.home() / "Documents" / "logmon"


@dataclass
class Config:
    config_version: int = 2
    # recording and supervision (v1 semantics)
    out_dir: Path = field(default_factory=default_out_dir)
    tz: str = ""                      # "" = use the Pi's own system time zone
    group_timeout_s: float = 5.0        # incomplete five-record group
    heartbeat_timeout_s: float = 3.5    # 3 missed 1 s MCU_HEALTH_V1
    sample_deadline_ms: int = 5000      # SAMPLER STALLED
    main_stall_ms: int = 3000           # MAIN PATH STALLED
    max_file_mb: float = 20.0           # size rotation
    history: int = 600                  # table rows kept in memory
    plot_points: int = 700_000          # sample store capacity (~16 days at 2 s)
    reset_on_silence_s: float = 180.0   # DK reset only after sustained silence
    auto_reset: bool = True
    write_files: bool = True            # compact project/session database
    replay_write_files: bool = True     # legacy replay output when explicitly requested
    forensic_log: bool = False         # optional raw.log/CSV/JSONL capture
    bridge_bad_sample: int = 10        # store payload for every Nth damaged BLE/Bridge binary frame
    elf: str = ""
    addr2line: str = ""
    # analysis (PinguIn defaults)
    max_gap_s: float = 5.0
    # Treat only a very small current as idle.  Positive values above this
    # threshold are charging; negative values below it are discharging.
    deadband_ma: float = 2.0
    persistence_s: float = 5.0
    gap_event_s: float = 30.0
    open_grace_s: float = 15.0
    reference_capacity_mah: float = 3500.0
    cutoff_mv: float = 3000.0
    rest_min_s: float = 600.0
    dcir_min_step_ma: float = 100.0
    ica_dv_mv: float = 5.0
    # alerts
    temp_warn_c: float = 45.0
    temp_high_c: float = 60.0
    temp_low_c: float = 0.0
    soc_low_pct: float = 20.0
    balance_dv_mv: float = 50.0
    balance_dsoc_pct: float = 10.0
    # appearance
    theme: str = "light"
    notify: bool = True
    # read-only MAX17332 monitor (Linux I2C). Register addresses and scaling
    # stay configurable until the exact BMS board/datasheet is confirmed.
    i2c_bus: int = 1
    i2c_address: int = 0x36
    i2c_targets: str = ""                # "BUS:ADDR,BUS:ADDR,..." one per battery; empty = i2c_bus/i2c_address
    i2c_driver: str = "max17332"         # BMS driver for every target (logmon.drivers.DRIVERS); "sim" = simulated
    i2c_interval_s: float = 1.0
    i2c_heartbeat_s: float = 0.5       # MAX17332 AllowChgB heartbeat; below its 1.4 s timeout
    i2c_heartbeat_trace: bool = False  # persist each heartbeat write/read-back transaction
    i2c_timeout_s: float = 0.25
    i2c_retries: int = 2
    i2c_sense_resistor_mohm: float = 10.0
    i2c_raw: bool = False
    i2c_slow_every: int = 30            # read the slower registers every N samples (0 = never)
    i2c_keepalive_s: float = 30.0       # repeat an unchanged reading at most this often (0 = log every sample)
    i2c_max_backoff_s: float = 30.0     # slowest retry while the gauge is unreachable
    i2c_down_after: int = 5             # consecutive failures before the source is "down"
    # balanced charging (dashboard master switch): the battery with less remaining
    # capacity charges alone until the gap closes, then both charge together.
    charge_balance_interval_s: float = 2.0     # how often the balancer re-evaluates
    charge_balance_start_mah: float = 1.0      # gap above this (RepCap resolution is 0.5 mAh): charge only the lower battery
    charge_balance_stop_mah: float = 0.5       # gap at/below this: charge both again
    charge_balance_dwell_s: float = 10.0       # minimum time between switching one battery
    charge_balance_max_age_s: float = 10.0     # RepCap older than this: hold, do not decide
    charge_balance_design_mah: float = 3500.0  # design capacity: RepCap must be 0 < x <= this, and
                                               # a battery that reaches it is full
    # log writer: how often the session database is committed, and its
    # durability (OFF < NORMAL < FULL; NORMAL survives a crash, not always a power cut)
    flush_interval_s: float = 1.0
    db_synchronous: str = "NORMAL"


def check_tz(name: str) -> str | None:
    """Return None when `name` is a known IANA zone, else an error message."""
    if not name:
        return None
    if ZoneInfo is None:
        return "zoneinfo is not available"
    try:
        ZoneInfo(name)
    except Exception:
        return f"unknown time zone {name!r} (install tzdata or fix the name)"
    return None


def get_tz(name: str):
    if not name:                           # follow the Pi's system clock/zone
        return datetime.now().astimezone().tzinfo or timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:
        if name == "Asia/Dubai":
            return timezone(timedelta(hours=4), "UTC+4")
        return timezone.utc


def settings_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    return Path(base) / "logmon" / "settings.json"


def _coerce(current, value):
    """Convert a JSON value to the type of the field's current value."""
    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        raise TypeError(f"expected true/false, got {value!r}")
    if isinstance(current, Path):
        return Path(str(value))
    if isinstance(current, int):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value != int(value)):
            raise TypeError(f"expected an integer, got {value!r}")
        return int(value)
    if isinstance(current, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise TypeError(f"expected a finite number, got {value!r}")
        return float(value)
    if isinstance(current, str):
        if not isinstance(value, str):
            raise TypeError(f"expected text, got {value!r}")
        return value
    raise TypeError(f"unsupported field type {type(current).__name__}")


def load_config(path: Path | None = None) -> Config:
    """Defaults overlaid with every valid key from the settings file.
    A missing or corrupt file, or a bad value, falls back to the default."""
    cfg = Config()
    try:
        data = json.loads((path or settings_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    # Version 1 saved every field, including the old 2 s I2C default. Move
    # that default to 1 s so existing Pi installations receive the new
    # connected sampling rate; non-default custom intervals remain untouched.
    saved_version = data.get("config_version", 1)
    if isinstance(saved_version, bool) or not isinstance(saved_version, (int, float)):
        saved_version = 1
    if saved_version < 2:
        if data.get("i2c_interval_s") == 2.0:
            data["i2c_interval_s"] = cfg.i2c_interval_s
        data["config_version"] = cfg.config_version
    for f in fields(Config):
        if f.name in data:
            try:
                setattr(cfg, f.name, _coerce(getattr(cfg, f.name), data[f.name]))
            except TypeError:
                pass
    return cfg


def save_config(cfg: Config, path: Path | None = None) -> Path:
    path = path or settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(cfg).items()}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path
