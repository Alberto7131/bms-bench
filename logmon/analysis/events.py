"""Operating events (PinguIn M13): charging / discharging / idle runs, gaps,
charger-present runs and opposing currents between the two batteries."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

import numpy as np

from ..batteries import prefix, view_ids
from .energy import split_area_vec
from .stats import mask_runs

EVENT_LABELS = {
    "charging": ("⬆", "Charging"), "discharging": ("⬇", "Discharging"), "idle": ("⏸", "Idle"),
    "gap": ("📡", "No data"), "charger_present": ("🔌", "Charger connected"),
    "cross_charge_suspected": ("🔀", "Suspected cross-charging"),
    "mixed_operation": ("🔁", "Mixed operation (charger present)"),
    "opposite_currents_unverified": ("❔", "Opposing currents (charger unknown)"),
}
CROSS_NOTES = {
    "cross_charge_suspected": "Charger absent and currents oppose: current may flow from the "
                              "discharging to the charging battery. Board loads and losses mean "
                              "donor discharge is not recipient charge.",
    "mixed_operation": "Charger present with opposing currents: charger-input / power-path "
                       "evidence is needed before attributing any transfer.",
    "opposite_currents_unverified": "Charger state unknown: insufficient evidence to attribute "
                                    "the opposing currents.",
}


@dataclass
class Event:
    kind: str
    battery: int | None          # 1, 2 or None (device-level)
    start: float
    end: float | None            # None = ongoing
    samples: int = 0
    mean_ma: float | None = None
    peak_ma: float | None = None
    mah: float | None = None
    start_gap_s: float | None = None
    detail: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return EVENT_LABELS.get(self.kind, ("•", self.kind))[1]

    @property
    def icon(self) -> str:
        return EVENT_LABELS.get(self.kind, ("•", self.kind))[0]

    def duration(self, now: float) -> float:
        return (now if self.end is None else self.end) - self.start

    def to_dict(self) -> dict:
        return asdict(self)


def _state(i, deadband):
    return np.where(i > deadband, 1, np.where(i < -deadband, -1, 0))


def operating_events(t, i, battery: int, gap: float, deadband: float, persistence_s: float,
                     open_after: float | None = None) -> list[Event]:
    """Runs of one state; a run breaks on a state change or a gap. Kept when
    it lasts >= persistence_s. mAh from in-run intervals only."""
    t = np.asarray(t, dtype=np.float64)
    i = np.asarray(i, dtype=np.float64)
    m = np.isfinite(t) & np.isfinite(i)
    t, i = t[m], i[m]
    n = t.size
    if n == 0:
        return []
    st = _state(i, deadband)
    brk = np.ones(n, dtype=bool)
    brk[1:] = (st[1:] != st[:-1]) | (np.diff(t) > gap)
    starts = np.flatnonzero(brk)
    ends = np.append(starts[1:], n) - 1
    pos, neg = split_area_vec(i[:-1], i[1:], np.diff(t))
    inrun = ~brk[1:]
    cum_c = np.concatenate([[0.0], np.cumsum(np.where(inrun, pos, 0.0))])
    cum_d = np.concatenate([[0.0], np.cumsum(np.where(inrun, neg, 0.0))])
    sums = np.add.reduceat(i, starts)
    out = []
    names = {1: "charging", -1: "discharging", 0: "idle"}
    for r, (s, e) in enumerate(zip(starts, ends)):
        if t[e] - t[s] < persistence_s:
            continue
        kind = names[int(st[s])]
        seg = i[s:e + 1]
        peak = float(seg[int(np.argmax(np.abs(seg)))])
        mah = None
        if kind == "charging":
            mah = float((cum_c[e] - cum_c[s]) / 3600.0)
        elif kind == "discharging":
            mah = float((cum_d[e] - cum_d[s]) / 3600.0)
        end = None if (open_after is not None and t[e] >= open_after) else float(t[e])
        out.append(Event(kind, battery, float(t[s]), end, int(e - s + 1),
                         float(sums[r] / (e - s + 1)), peak, mah,
                         float(t[s] - t[s - 1]) if s > 0 else None))
    return out


def gap_events(t, battery: int | None, gap_event_s: float) -> list[Event]:
    t = np.asarray(t, dtype=np.float64)
    t = t[np.isfinite(t)]
    if t.size < 2:
        return []
    d = np.diff(t)
    return [Event("gap", battery, float(t[k]), float(t[k + 1]), 0,
                  detail={"duration_s": round(float(d[k]), 1)})
            for k in np.flatnonzero(d > gap_event_s)]


def charger_events(t, charger, gap: float, persistence_s: float,
                   open_after: float | None = None) -> list[Event]:
    t = np.asarray(t, dtype=np.float64)
    c = np.asarray(charger)
    out = []
    for k0, k1 in mask_runs(t, c == 1, gap, persistence_s):
        end = None if (open_after is not None and t[k1] >= open_after) else float(t[k1])
        out.append(Event("charger_present", None, float(t[k0]), end, k1 - k0 + 1,
                         start_gap_s=float(t[k0] - t[k0 - 1]) if k0 > 0 else None))
    return out


def cross_events(t, i1, i2, charger, gap: float, deadband: float, persistence_s: float,
                 open_after: float | None = None) -> list[Event]:
    """Opposing currents between battery 1 and 2, classified by charger state."""
    return cross_events_n(t, {1: i1, 2: i2}, charger, gap, deadband, persistence_s, open_after)


def cross_events_n(t, currents: dict, charger, gap: float, deadband: float, persistence_s: float,
                   open_after: float | None = None) -> list[Event]:
    """Opposing currents among any number of batteries ({id: current}): at least one
    charging while another discharges, classified by charger state. The donor is the
    battery discharging hardest, the recipient the one charging hardest; a change of
    either starts a new event. With two batteries this is the classic 1-vs-2 check."""
    t = np.asarray(t, dtype=np.float64)
    ids = np.asarray(list(currents), dtype=np.int64)
    if ids.size < 2:
        return []
    cur = np.vstack([np.asarray(currents[b], dtype=np.float64) for b in currents])
    c = np.asarray(charger)
    ok = np.isfinite(cur)
    st = np.where(ok, _state(np.where(ok, cur, 0), deadband), 0)
    opp = (st == 1).any(axis=0) & (st == -1).any(axis=0)
    idx = np.flatnonzero(opp)
    if idx.size == 0:
        return []
    kind = np.where(c[idx] == 0, 0, np.where(c[idx] == 1, 1, 2))
    sub = cur[:, idx]
    donor = ids[np.argmin(np.where(st[:, idx] == -1, sub, np.inf), axis=0)]
    recipient = ids[np.argmax(np.where(st[:, idx] == 1, sub, -np.inf), axis=0)]
    tt = t[idx]
    brk = np.ones(idx.size, dtype=bool)
    brk[1:] = ((np.diff(tt) > gap) | (kind[1:] != kind[:-1]) | (donor[1:] != donor[:-1])
               | (recipient[1:] != recipient[:-1]))
    starts = np.flatnonzero(brk)
    ends = np.append(starts[1:], idx.size) - 1
    names = ("cross_charge_suspected", "mixed_operation", "opposite_currents_unverified")
    out = []
    for s, e in zip(starts, ends):
        if tt[e] - tt[s] < persistence_s:
            continue
        k = names[int(kind[s])]
        d, r = int(donor[s]), int(recipient[s])
        end = None if (open_after is not None and tt[e] >= open_after) else float(tt[e])
        k0 = int(idx[s])
        out.append(Event(k, None, float(tt[s]), end, int(e - s + 1),
                         start_gap_s=float(t[k0] - t[k0 - 1]) if k0 > 0 else None,
                         detail={"donor": d, "recipient": r,
                                 "charger": ("absent", "present", "unknown")[int(kind[s])],
                                 "note": CROSS_NOTES[k]}))
    return out


def all_events(view, cfg, start: float | None = None, end: float | None = None,
               open_after: float | None = None, gap: float | None = None) -> list[Event]:
    """Every event kind for a StoreView window, newest first."""
    from .energy import effective_gap
    sl = view.span(-np.inf if start is None else start, np.inf if end is None else end)
    t = view.x[sl]
    G = effective_gap(view.x, cfg.max_gap_s) if gap is None else gap
    ev: list[Event] = []
    currents = {}
    for b in view_ids(view):
        i = currents[b] = view.col(prefix(b) + "i")[sl]
        ev += operating_events(t, i, b, G, cfg.deadband_ma, cfg.persistence_s, open_after)
        ev += gap_events(t[np.isfinite(i)], b, cfg.gap_event_s)
    charger = np.asarray(view.cols["charger"][sl])
    ev += charger_events(t, charger, G, cfg.persistence_s, open_after)
    ev += cross_events_n(t, currents, charger, G, cfg.deadband_ma, cfg.persistence_s, open_after)
    ev.sort(key=lambda e: e.start, reverse=True)
    return ev
