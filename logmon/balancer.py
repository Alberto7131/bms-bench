"""Balanced charging: one master switch, two batteries.

The battery with less remaining capacity (RepCap, mAh) charges alone until the
gap closes; when the two are level, both charge together. Each battery's
charging is its volatile CommStat.CHGOff, driven through I2CGroup, so the
heartbeat and verification rules of a manual "Allow charging" switch apply.

Two thresholds give hysteresis: the lagging-only mode starts when the gap
exceeds `start_mah` and ends when it falls to `stop_mah`, so the FETs do not
chatter around the equal point. RepCap is a slow register, so the thresholds
should exceed the charge that flows between two reads. While balancing, RepCap is
read every sample (0.5 mAh per step at 10 mOhm), so the tolerance can be as low
as 0.5 mAh; stop_mah below that is meaningless.

With no usable reading (gauge down, ship requested, RepCap missing or stale)
the balancer holds the current state instead of guessing.

The thread wakes once per `charge_balance_interval_s`; it never busy-waits.
"""
from __future__ import annotations

import threading
import time

BOTH, LAGGING = "both", "lagging"


def decide(mode: str, caps, full, start_mah: float, stop_mah: float) -> tuple[str, list[bool]]:
    """Return (mode, allow) for two batteries from remaining capacities in mAh.

    `full[i]` marks a battery whose RepCap has reached the design capacity, so
    it is never picked as the one to catch up. SOC is not consulted."""
    gap = abs(caps[0] - caps[1])
    if mode == LAGGING:
        mode = LAGGING if gap > stop_mah else BOTH
    else:
        mode = LAGGING if gap > start_mah else BOTH
    if mode == BOTH:
        return BOTH, [True, True]
    low = 0 if caps[0] < caps[1] else 1
    target = 1 - low if full[low] else low
    return LAGGING, [i == target for i in range(2)]


def check_balancer_group(group) -> None:
    """Balanced charging is defined for exactly two batteries whose drivers can
    switch charging and read capacity quickly. Raise before anything starts."""
    from .drivers import CHARGE_HEARTBEAT, FAST_CAPACITY, supports
    n = len(group.sources)
    if n != 2:
        raise RuntimeError(f"Balanced charging works with exactly two batteries (this session has {n})")
    for k, src in enumerate(group.sources, 1):
        gauge = getattr(src, "gauge", None)
        if not (supports(gauge, CHARGE_HEARTBEAT) and supports(gauge, FAST_CAPACITY)):
            raise RuntimeError(f"Balanced charging: battery {k} ({getattr(src, 'chip', '?')}) cannot switch charging")


class ChargeBalancer:
    def __init__(self, cfg, group, log=print, clock=time.monotonic):
        self.cfg, self.group, self.log, self.clock = cfg, group, log, clock
        self.mode = BOTH
        self.allow: list[bool] | None = None
        self.gap_mah: float | None = None
        self.note = "Starting"
        self.last_error = ""
        self.warning = ""                 # e.g. ParEn off: stopping a heartbeat cannot block charging
        self._changed: dict[int, float] = {}
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._run, name="logmon-balance", daemon=True)

    def _fast_cap(self, on: bool):
        for src in self.group.sources:
            src.fast_cap = on

    def start(self):
        self._fast_cap(True)
        self.thread.start()
        return self

    def stop(self, timeout: float = 3.0):
        self._fast_cap(False)
        self.stop_evt.set()
        if self.thread.is_alive():
            self.thread.join(timeout)
            if self.thread.is_alive():
                raise RuntimeError("Charging worker is still stopping; retry the command")

    def status(self) -> dict:
        with self.lock:
            return {"active": not self.stop_evt.is_set(), "mode": self.mode,
                    "allow": list(self.allow) if self.allow else None,
                    "gap_mah": self.gap_mah, "note": self.note, "error": self.last_error,
                    "warning": self.warning}

    def _set(self, **fields):
        with self.lock:
            for k, v in fields.items():
                setattr(self, k, v)

    def _run(self):
        while not self.stop_evt.is_set():
            try:
                self.step()
            except Exception as exc:              # the balancer must never kill the app
                self._set(last_error=str(exc))
            if self.stop_evt.wait(max(0.5, self.cfg.charge_balance_interval_s)):
                break

    def step(self) -> None:
        """One evaluation: read the cached gauge state, switch CHGOff if needed."""
        if self.stop_evt.is_set():
            return
        cfg = self.cfg
        devs = [s.status() for s in self.group.sources]
        if any(d["ship_requested"] for d in devs):
            self._set(note="Holding: ship mode requested")
            return
        bad = [d["device"] for d in devs if d["state"] != "ok"]
        if bad:
            self._set(note=f"Holding: {', '.join(bad)} not responding")
            return
        if not devs:
            self._set(note="Holding: no connected batteries")
            return
        if len(devs) == 1:                        # nothing to balance
            self._set(mode=BOTH, gap_mah=None, note="One battery: charging allowed")
            self._apply(devs, [True])
            return
        design = cfg.charge_balance_design_mah
        stale = [d["device"] for d in devs
                 if d["rep_cap_mah"] is None or d["rep_cap_age_s"] is None
                 or not 0 <= d["rep_cap_age_s"] <= cfg.charge_balance_max_age_s]
        if stale:
            self._set(note=f"Holding: waiting for a fresh capacity reading from {', '.join(stale)}")
            return
        # Validate what the BMS reports: a RepCap of 0 or above the design
        # capacity (e.g. 4050 mAh) is not trusted, so hold rather than act on it.
        caps = [d["rep_cap_mah"] for d in devs]
        invalid = [f"{d['device']} ({c:g} mAh)" for d, c in zip(devs, caps) if not 0 < c <= design]
        if invalid:
            self._set(note=f"Holding: RepCap outside 0-{design:g} mAh design capacity: {', '.join(invalid)}")
            return
        full = [c >= design for c in caps]
        mode, allow = decide(self.mode, caps, full,
                             cfg.charge_balance_start_mah, cfg.charge_balance_stop_mah)
        gap = abs(caps[0] - caps[1])
        if mode == BOTH:
            note = f"Charging both (gap {gap:.0f} mAh)"
        else:
            note = f"Charging battery {allow.index(True) + 1} only (gap {gap:.0f} mAh)"
        self._set(mode=mode, gap_mah=gap, note=note)
        self._apply(devs, allow)

    def _apply(self, devs, allow) -> None:
        """Enable first, then disable, so the charger never sees both batteries off.
        A battery is switched at most once per dwell time."""
        now = self.clock()
        order = sorted(range(len(allow)), key=lambda i: not allow[i])
        actual = [d["charge_enabled"] for d in devs]
        self._set(allow=list(actual))
        for i in order:
            if self.stop_evt.is_set():
                return
            if devs[i]["charge_enabled"] is allow[i]:
                continue
            if now - self._changed.get(i, -1e9) < self.cfg.charge_balance_dwell_s:
                self._set(note="Waiting for switching delay", allow=list(actual))
                if allow[i]:
                    return                       # do not disable the other battery yet
                continue
            try:
                result = self.group.set_charge_allowed(i + 1, allow[i])
            except Exception as exc:
                self._set(last_error=f"battery {i + 1}: {exc}")
                self.log(f"Balanced charging: battery {i + 1} could not be switched: {exc}")
                return
            actual[i] = allow[i]
            if not allow[i] and isinstance(result, dict) and result.get("effective") is False:
                self._set(warning=result.get("warning") or
                          f"battery {i + 1}: heartbeat does not control charging (ParEn off)")
            else:
                self._set(warning="")
            self._changed[i] = self.clock()
            self._set(allow=list(actual))
            self._set(last_error="")
        self._set(allow=list(actual))
