"""Controller: owns the single active data source and its engine.

Exactly one source is active at a time: a live serial session, a replay of a
log file, or a saved run being loaded. Starting a new source stops the old one
first (its threads are joined and its sink closed exactly once). After a stop
the engine stays available, so its data can still be viewed and analysed.
"""
from __future__ import annotations

import time
import threading
from functools import wraps
from pathlib import Path

from . import runs
from .balancer import ChargeBalancer, check_balancer_group
from .drivers import CHARGE_HEARTBEAT, supports
from .config import Config
from .engine import Engine
from .i2c_source import I2CGroup, resolve_targets
from .live import LiveSession, require_transport, session_type_for
from . import projects
from .replay import ReplayJob
from .runs import LoadJob
from .sink import Sink


def serialized_action(fn):
    @wraps(fn)
    def run(self, *args, **kwargs):
        with self.action_lock:
            return fn(self, *args, **kwargs)
    return run


class Controller:
    def __init__(self, cfg: Config, session_factory=LiveSession):
        self.cfg = cfg
        self.action_lock = threading.RLock()
        self.session_factory = session_factory
        self.engine: Engine | None = None
        self.session = None
        self.job = None                    # ReplayJob | LoadJob
        self.mode = "idle"                 # idle | live | stopped | replay | loaded
        self.run_dir: Path | None = None
        self.project_dir: Path | None = None
        self.session_dir: Path | None = None
        self.session_name: str = ""
        self.pending_live = None
        self.ship_silenced = False
        self.source = ""                   # port name or file/folder path
        self.sources = "uart"              # uart | bridge | i2c | both
        self.i2c: I2CGroup | None = None
        self.balancer: ChargeBalancer | None = None
        self._i2c_only = False
        self.annotations: list[dict] = []

    # ---- lifecycle -------------------------------------------------------------
    def _new_engine(self, write: bool, source: str = "live", session_dir=None,
                    resume: bool = False) -> Engine:
        self.stop()
        sink = Sink(self.cfg, source, session_dir=session_dir, resume=resume,
                    project=str(self.project_dir or ""),
                    session_id=(projects.session_info(session_dir).session_id if session_dir else ""),
                    session_name=(projects.session_info(session_dir).name if session_dir else "")) if write else None
        self.engine = Engine(self.cfg, sink)
        self.run_dir = sink.dir if sink else None
        self.annotations = []
        return self.engine

    @serialized_action
    def connect(self, port: str = "", baud: int = 115200, auto_reset: bool | None = None,
                sources: str = "uart"):
        """Start recording from UART/BLE, Bridge, MAX17332 I2C, or both."""
        if self.ship_silenced:
            raise RuntimeError("Ship requested: restart LogMon only when ready to wake the batteries")
        if sources not in ("uart", "bridge", "i2c", "both"):
            raise ValueError(f"unknown source mode {sources!r}")
        self.sources = sources
        if sources != "i2c" and self.session_factory is LiveSession:
            require_transport(port)
        if sources != "uart":
            from .monitor import check_i2c_access
            if not self.cfg.write_files:
                raise RuntimeError("I2C recording needs session files (enable file recording in Settings)")
            problem = check_i2c_access(self.cfg)
            if problem and sources == "i2c":
                raise RuntimeError(problem)
        if self.session_dir is not None:
            projects.update_session(self.session_dir, "active")
        if self.session_dir is not None and (self.session_dir / "telemetry.sqlite3").is_file():
            eng = self._new_engine(self.cfg.write_files, f"project {self.project_dir.name}",
                                   self.session_dir, resume=True)
            self.pending_live = (port, baud, auto_reset)
            self.job = LoadJob(eng, self.session_dir).start()
            self.mode = "resuming"
            self.source = port or "I2C"
            return eng
        eng = self._new_engine(self.cfg.write_files, f"project {self.project_dir.name if self.project_dir else 'live'}",
                               self.session_dir, resume=False)
        self._start_sources(port, baud, auto_reset)
        return eng

    def _start_sources(self, port, baud, auto_reset):
        eng = self.engine
        if self.sources in ("uart", "bridge", "both"):
            factory = (session_type_for(port, bridge=self.sources == "bridge")
                       if self.session_factory is LiveSession else self.session_factory)
            self.session = factory(self.cfg, eng, port, baud)
            if auto_reset is not None and self.sources != "bridge":
                self.session.auto_reset = auto_reset
            self.session.start()
        if self.sources in ("i2c", "both") and eng.sink is not None:
            callback = lambda row, wall, now: eng.ingest_i2c(
                row, wall, now, publish=self.sources == "i2c")
            self.i2c = I2CGroup(self.cfg, eng.sink, resolve_targets(self.cfg),
                                log=lambda _text: None, on_sample=callback).start()
        self._i2c_only = self.sources == "i2c"
        self.mode = "live"
        if self.sources == "bridge":
            self.source = f"Bridge: reading {port} at {baud} baud (BLE pass-through)."
        elif self.sources == "i2c":
            self.source = "I2C " + ", ".join(
                f"bus {b} 0x{a:02X}" for b, a in resolve_targets(self.cfg))
        else:
            self.source = port

    def start_pending_live(self):
        if self.pending_live is None or self.job is not None and not self.job.done:
            return False
        port, baud, auto_reset = self.pending_live
        self.pending_live = None
        self.job = None
        self._start_sources(port, baud, auto_reset)
        return True

    @serialized_action
    def enable_host_control(self, battery: int) -> dict:
        if self.i2c is None:
            raise RuntimeError("I2C is not connected")
        self._stop_balancer()
        return self.i2c.enable_host_control(battery)

    @serialized_action
    def disable_host_control(self, battery: int) -> dict:
        if self.i2c is None:
            raise RuntimeError("I2C is not connected")
        self._stop_balancer()
        return self.i2c.disable_host_control(battery)

    @serialized_action
    def set_charge_allowed(self, battery: int, allowed: bool) -> dict:
        if self.i2c is None:
            raise RuntimeError("I2C is not connected")
        self._stop_balancer()
        return self.i2c.set_charge_allowed(battery, allowed)

    @serialized_action
    def set_balanced_charging(self, on: bool) -> dict:
        """Master charge switch. On: the balancer owns both batteries' CHGOff
        (lower remaining capacity first, both when level). Off: stop the
        balancer and switch charging off on every battery."""
        if self.i2c is None:
            raise RuntimeError("I2C is not connected")
        if on:
            if self.balancer is None:
                check_balancer_group(self.i2c)
                self.balancer = ChargeBalancer(self.cfg, self.i2c).start()
            return self.balancer.status()
        self._stop_balancer()
        errors, warnings = [], []
        for n, src in enumerate(self.i2c.sources, 1):
            if not supports(getattr(src, "gauge", None), CHARGE_HEARTBEAT):   # read-only driver
                warnings.append(f"battery {n} ({getattr(src, 'chip', '?')}): charging is not controlled by its driver")
                continue
            try:
                result = self.i2c.set_charge_allowed(n, False)
            except Exception as exc:
                errors.append(f"battery {n}: {exc}")
                continue
            # Stopping the heartbeat blocks charging only with ParEn=1.
            if isinstance(result, dict) and result.get("effective") is False:
                warnings.append(result.get("warning") or f"battery {n}: heartbeat does not control charging")
        if errors:
            raise RuntimeError("; ".join(errors + warnings))
        return {"active": False, "effective": not warnings, "warnings": warnings}

    def _stop_balancer(self) -> None:
        if self.balancer is not None:
            self.balancer.stop()
            self.balancer = None

    def enter_ship_mode(self, battery: int) -> dict:
        if self.i2c is None:
            raise RuntimeError("I2C is not connected")
        return self.enter_ship_mode_all()

    @serialized_action
    def enter_ship_mode_all(self) -> dict:
        if self.i2c is None:
            raise RuntimeError("I2C is not connected")
        self._stop_balancer()
        self.ship_silenced = True
        self.set_auto_reset(False)
        return self.i2c.enter_ship_mode_all()

    @serialized_action
    def select_project(self, project_dir):
        self.stop()
        self.project_dir = Path(project_dir)
        self.session_dir = None
        self.session_name = ""
        self.run_dir = None

    @serialized_action
    def select_session(self, session_dir, view_only: bool = True):
        self.stop()
        info = projects.session_info(session_dir)
        self.project_dir = Path(session_dir).parent.parent
        self.session_dir = Path(session_dir)
        self.session_name = info.name
        if view_only:
            eng = self._new_engine(False)
            self.run_dir = self.session_dir
            self.job = LoadJob(eng, self.session_dir).start()
            self.mode, self.source = "loaded", str(self.session_dir)
            return eng
        self.run_dir = self.session_dir
        return self.engine

    def new_project(self, name: str):
        info = projects.create_project(self.cfg.out_dir, name)
        self.select_project(info.path)
        return info

    @serialized_action
    def new_session(self, name: str = ""):
        if self.project_dir is None:
            raise RuntimeError("create or select a project first")
        info = projects.create_session(self.project_dir, name)
        self.session_dir, self.session_name = info.path, info.name
        self.run_dir = self.session_dir
        self.mode = "idle"
        return info

    def end_session(self):
        self.stop(end=True)
        if self.session_dir is not None:
            projects.update_session(self.session_dir, "ended")

    @serialized_action
    def open_log(self, path, write: bool | None = None):
        self.project_dir = self.session_dir = None
        self.session_name = ""
        write = self.cfg.replay_write_files if write is None else write
        eng = self._new_engine(write, f"replay of {Path(path).name}")
        self.job = ReplayJob(self.cfg, eng, path).start()
        self.mode, self.source = "replay", str(path)
        return eng

    @serialized_action
    def open_run(self, run_dir):
        self.project_dir = self.session_dir = None
        self.session_name = ""
        eng = self._new_engine(False)
        self.run_dir = Path(run_dir)
        self.annotations = runs.read_annotations(self.run_dir)
        self.job = LoadJob(eng, self.run_dir).start()
        self.mode, self.source = "loaded", str(run_dir)
        return eng

    @serialized_action
    def stop(self, end: bool = False):
        """Stop the active source; keep the engine for viewing."""
        self._stop_balancer()                  # it writes through the gauges
        if self.i2c is not None:               # before the sink is closed below
            self.i2c.stop()
            self.i2c = None
        if self._i2c_only:
            self._i2c_only = False
            eng = self.engine
            if eng is not None and eng.sink is not None and not eng.sink.closed:
                eng.finish(time.monotonic()) if end else eng.pause(time.monotonic())
                eng.mark_stopped("ENDED" if end else "PAUSED")
                eng.sink.set_state("ended" if end else "paused")
                eng.sink.close()
            self.mode = "stopped" if end else "paused"
            if self.session_dir is not None:
                projects.update_session(self.session_dir, "ended" if end else "paused")
        if self.session is not None:
            self.session.stop(end=end)         # joins threads, pauses or ends the sink
            self.session = None
            self.mode = "stopped" if end else "paused"
            if self.session_dir is not None:
                projects.update_session(self.session_dir, "ended" if end else "paused")
        if self.job is not None:
            self.job.stop()                    # cancels, joins, closes the sink
            if self.engine is not None and self.engine.sink is not None and not self.engine.sink.closed:
                self.engine.sink.set_state("ended" if end else "paused")
                self.engine.sink.close()
            self.job = None

    def shutdown(self):
        self.stop(end=False)

    # ---- actions ------------------------------------------------------------------
    def reset_target(self) -> bool:
        """Manual DK reset. Returns False when refused (5 s guard)."""
        if self.mode != "live" or self.session is None:
            raise RuntimeError("connect to the DK before resetting the target")
        if self.sources == "bridge":
            raise RuntimeError("Bridge mode is receive-only")
        return self.session.request_target_reset("manual")

    def set_auto_reset(self, on: bool):
        self.cfg.auto_reset = bool(on)
        if self.session is not None:
            self.session.auto_reset = bool(on)

    def annotate(self, axis: str, x: float, text: str) -> dict:
        if self.run_dir is None:
            raise RuntimeError("annotations need a run folder (recording or a saved run)")
        ann = runs.add_annotation(self.run_dir, axis, x, text)
        self.annotations.append(ann)
        self.annotations.sort(key=lambda a: a["x"])
        return ann

    def remove_annotation(self, ann_id: int):
        if self.run_dir is not None:
            runs.delete_annotation(self.run_dir, ann_id)
        self.annotations = [a for a in self.annotations if a["id"] != ann_id]

    # ---- status for the UI ---------------------------------------------------------
    def progress(self) -> float | None:
        if self.job is None or self.job.done:
            return None
        return self.job.progress

    def status(self) -> dict:
        eng = self.engine
        balancer, i2c = self.balancer, self.i2c   # read once: another thread may clear them meanwhile
        return {
            "mode": self.mode,
            "source": self.source,
            "conn": eng.conn_state if eng else "IDLE",
            "run_dir": str(self.run_dir) if self.run_dir else None,
            "project_dir": str(self.project_dir) if self.project_dir else None,
            "session_dir": str(self.session_dir) if self.session_dir else None,
            "session_name": self.session_name,
            "progress": self.progress(),
            "job_error": self.job.error if self.job is not None else None,
            "auto_reset": self.session.auto_reset if self.session else self.cfg.auto_reset,
            "dropped": self.session.dropped if self.session else 0,
            "resets": self.session.resets_requested if self.session else 0,
            "sources": self.sources,
            "i2c": i2c.status() if i2c is not None else None,
            "balance": balancer.status() if balancer is not None else None,
        }
