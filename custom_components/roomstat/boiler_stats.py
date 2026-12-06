"""
Boiler statistics: what the burner did, with what load, at what cost.

Dependency order (HA-free): parameters.py -> boiler.py -> boiler_stats.py.
This module imports only those two and the standard library;
``hotwater_judge.RunSummary`` is read by its attributes, never imported.

The manager feeds it the burner observer's picture at every report and every
minute (:meth:`BoilerStats.on_sample`), each room's regulator mode at every
cycle (:meth:`BoilerStats.on_room`), and every finished hot water run
(:meth:`BoilerStats.on_run_summary`).  Section 5.2-5.5 of the hot water
design has the evidence and the entities these numbers feed.

Burns
-----
A burn runs from the observer's (back-dated) flame-on to the top of the
flow's last fall, as the recorded burns are timed.  It is cut into 10-s
segments; each is classed

- by load: ``room`` (a zone calling, or no call known at all: a boiler
  burning for the heating circuit), ``hot_water`` (hot water commanded and
  no zone calling) or ``joint`` (both);
- by condensing: the corrected return under 54 °C.

and carries its gas, the model below.  The flame-out is seen 19-50 s after
the peak and the ending ("call" or "cut_out") 120 s after that, so a burn is
integrated as it runs, cut back to its peak when the flame-out arrives, and
given its ending when that arrives.  The ending is the authority for a
cut-out (the fast flag of the flame-out is only an early guess), booked by
:func:`boiler.booked_ending`: a call ending read from an overtake that came
after one of Roomstat's own hot water commands (``note_command``) is read
from the peak instead.  An ending that never comes is not known
``ended_by_wait_s`` after the flame-out was seen.  A day is
the local date a burn ENDS on: a closed burn is booked wholly to that day (its
gas, its minutes, its longest burn, its cut-out when its ending says it was
one), so a daily counter never grows after its
day has reset, and a burn over midnight adds up to the whole on one day.  A
start belongs to the day of its flame.  The burn in progress is counted, as
provisional, on the day it is in now.

Gas model
---------
Power while lit = clamp(0.78 kW/K x (flow - return), 6.3, 25.6) kW,
integrated over each burn, no start surcharge.  Measured on the pipes of
5 Dec 2026 against the meter: the 10:15-12:08 window 3.82 kWh (meter 3.9),
the 12:08-12:57 top-up 1.78 (1.95), the reheat from empty 8.4 (8.1-8.3).
The meter calibrates one scale factor: each interval between two readings
at least 6 h long with at least 5 kWh in the model, where the pipes were
read for 90 % of it, gives measured / model; the factor is the median of the
last 10, between 0.7 and 1.4.  It scales the displayed figures only; the
Store keeps the model's own numbers.  The house has a gas hob (about
0.5-1.5 kWh a day), which the ratio absorbs.

Overlay effectiveness
---------------------
An event is a room heat-up (the regulator in heat or a full push, until it
is out of heat and coast and the burn under way then has ended) or a buffer
attempt.  Its burns, cut-outs, call time with no flame, condensing share and
landing time are set against a baseline: the room's own recent stand-alone
heat-ups, else the 5 Dec 2026 06:00 living room heat-up (11 burns, 10
cut-outs, 27 of 83 call minutes with no flame, 20 % condensing, 133 min to
come within 0.1 °C).  Room names (``on_room``'s ``room``) must be the names
``zones_calling`` uses.

The old-schedule saving
-----------------------
Design 5.5: against three 75-min windows a day, every scheduled run (anchor,
early or joined) saves the window's cycling tail (2.5 kWh) less the heat the
tail stored that the next run must now supply (1.1 kWh), a full cycle gives
it back with its own tail, and a stop on the already-full or efficient rule
saves the gas after it.  The three windows a day are earned run by run, so a
day without runs (off, vacation) claims nothing.

Store
-----
:meth:`BoilerStats.to_store` / :meth:`BoilerStats.from_store` are the
``roomstat.boiler_stats`` Store's data (``STORE_VERSION`` 1,
``STORE_MINOR_VERSION`` 2; :func:`migrate_store` is its migrate function).
Nothing in it is large per recorded attribute: it is Store data only.
"""
from __future__ import annotations

import math
import statistics
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum

from .boiler import (
    ENDED_BY_CUT_OUT,
    BurnerEvent,
    BurnerEventKind,
    ObserverView,
    booked_ending,
)
from .parameters import (
    BoilerObserverConfig,
    BoilerStatsConfig,
    GasModelConfig,
    HotWaterConfig,
)

STORE_KEY = "roomstat.boiler_stats"
STORE_VERSION = 1
STORE_MINOR_VERSION = 2

# The regulator's mode names (regulation.MODE_HEAT / MODE_COAST).
MODE_HEAT = "heat"
MODE_COAST = "coast"

ENDED_BY_UNKNOWN = "unknown"

KIND_HEATUP = "heatup"
KIND_BUFFER = "buffer"

# 5 Dec 2026, 06:00 living room heat-up with nothing else calling: the
# baseline until a room has three of its own.
REFERENCE_BASELINE = {"burns": 11, "cut_outs": 10, "longest_burn_s": 1740, "mean_burn_s": 312,
                      "no_flame_share": 27 / 83, "condensing_share": 0.20,
                      "minutes_to_target": 133}
# Its call time (06:00:31-07:23:50), for scaling a buffer attempt against it.
REFERENCE_CALL_S = 83 * 60.0

# What the run kinds earn against the old schedule (design 5.5): the three
# daily windows, and the full cycle that stands in for one of them.
WINDOW_KINDS = ("anchor", "early", "join")
FULL_CYCLE_KIND = "full_cycle"
# Stop reasons whose first burn the gas after the stop was saved from.
S1_REASON = "already_full"
S2_REASON = "efficient"
# A run that ended for these reasons put no heat in the cylinder the old
# schedule would have: no window credit.
NO_CREDIT_REASONS = ("no_flame", "command_failed", "watchdog", "sensors_stale",
                     "mode_off", "vacation")

# The seed readings of the owner's meter (project doc gas-meter-readings.md),
# local time = UTC in December.
def _utc(day: int, hour: int, minute: int) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp()


SEED_READINGS: tuple[tuple[float, float], ...] = (
    (_utc(4, 20, 5), 27532.80),
    (_utc(5, 10, 15), 27534.50),
    (_utc(5, 10, 47), 27534.568),
    (_utc(5, 11, 7), 27534.671),
    (_utc(5, 12, 8), 27534.846),
    (_utc(5, 12, 57), 27535.020),
    (_utc(5, 14, 3), 27535.762),
)

LEDGER_BIN_S = 120.0
# The hot water commands kept for booking endings (``note_command``): an
# ending comes 120 s after its flame-out, so an hour is plenty.
COMMAND_KEEP_S = 3600.0
COMMAND_KEEP_MAX = 50
_CLOCK_BACK_S = 5.0
_PRUNE_EVERY_S = 600.0
_EPS = 1e-6


class Load(StrEnum):
    ROOM = "room"
    HOT_WATER = "hot_water"
    JOINT = "joint"


LOADS = (Load.ROOM, Load.HOT_WATER, Load.JOINT)
BURN_KEYS = tuple(f"{load.value}_{cond}" for load in LOADS
                  for cond in ("condensing", "non_condensing"))


def _key(load: Load, condensing: bool) -> str:
    return f"{load.value}_{'condensing' if condensing else 'non_condensing'}"


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _num(value: object) -> float:
    if not _finite(value):
        raise ValueError(f"not a number: {value!r}")
    return float(value)


def _opt(value: object) -> float | None:
    return None if value is None else _num(value)


def _pct(share: float) -> int:
    return round(share * 100.0)


def _plural(n: float, word: str) -> str:
    return f"{n:g} {word}" if n == 1 else f"{n:g} {word}s"


# ----------------------------------------------------------------------
# Records
# ----------------------------------------------------------------------


@dataclass
class BurnRecord:
    """One burn: the flame's start to the top of its last fall.

    ``ended_by``: ``"call"``, ``"cut_out"`` or ``"unknown"``; None until the
    observer says (120 s after the peak).  ``load_s`` / ``condensing_s`` /
    ``gas_kwh`` are keyed by :class:`Load` (all three keys always); the gas
    is the model's own, never scaled.  ``call_to_flame_s``: from the call
    (a zone's or the hot water's) to the first flame of that call, None for
    a relight within the call or a burn joined.  ``pause_before_s``: from
    the previous burn's peak to this flame.  ``out_ts``: when the flame-out
    was seen (19-90 s after the peak); the ending comes 120 s after it.  None
    for a record saved before 2.28.3 and a burn closed without a flame-out.
    """

    start_ts: float
    end_ts: float
    ended_by: str | None
    load_s: dict[Load, float]
    condensing_s: dict[Load, float]
    gas_kwh: dict[Load, float]
    peak_flow_c: float | None = None
    call_to_flame_s: float | None = None
    pause_before_s: float | None = None
    out_ts: float | None = None

    @property
    def seen_out_ts(self) -> float:
        """When its flame-out was seen (the peak for a record without it)."""
        return self.out_ts if self.out_ts is not None else self.end_ts

    @property
    def duration_s(self) -> float:
        return max(0.0, self.end_ts - self.start_ts)

    @property
    def main_load(self) -> Load:
        """The load with the most seconds (a joint burn counts as joint
        when it has at least as many as any other)."""
        best = max(self.load_s.values()) if self.load_s else 0.0
        if best <= 0:
            return Load.ROOM
        for load in (Load.JOINT, Load.HOT_WATER, Load.ROOM):
            if self.load_s.get(load, 0.0) >= best:
                return load
        return Load.ROOM

    @property
    def condensing_share(self) -> float:
        total = sum(self.load_s.values())
        return sum(self.condensing_s.values()) / total if total > 0 else 0.0

    @property
    def total_gas_kwh(self) -> float:
        return sum(self.gas_kwh.values())

    def to_dict(self) -> dict:
        return {
            "start_ts": self.start_ts, "end_ts": self.end_ts, "ended_by": self.ended_by,
            "load_s": {k.value: round(v, 2) for k, v in self.load_s.items()},
            "condensing_s": {k.value: round(v, 2) for k, v in self.condensing_s.items()},
            "gas_kwh": {k.value: round(v, 5) for k, v in self.gas_kwh.items()},
            "peak_flow_c": self.peak_flow_c, "call_to_flame_s": self.call_to_flame_s,
            "pause_before_s": self.pause_before_s, "out_ts": self.out_ts,
        }

    @classmethod
    def from_dict(cls, data: dict) -> BurnRecord:
        def loads(raw: dict) -> dict[Load, float]:
            return {load: _num(raw.get(load.value, 0.0)) for load in LOADS}

        ended = data.get("ended_by")
        return cls(
            start_ts=_num(data["start_ts"]), end_ts=_num(data["end_ts"]),
            ended_by=None if ended is None else str(ended),
            load_s=loads(data["load_s"]), condensing_s=loads(data["condensing_s"]),
            gas_kwh=loads(data["gas_kwh"]), peak_flow_c=_opt(data.get("peak_flow_c")),
            call_to_flame_s=_opt(data.get("call_to_flame_s")),
            pause_before_s=_opt(data.get("pause_before_s")),
            out_ts=_opt(data.get("out_ts")))


@dataclass
class DailyStats:
    """A day's (or a week's) figures; gas is scaled by the meter's factor.

    ``burn_s`` is keyed ``"<load>_<condensing|non_condensing>"`` (all six
    present).  ``hw_saving_kwh`` is the estimate against the old schedule.
    """

    day: str
    starts: int = 0
    cut_outs: int = 0
    longest_burn_s: float = 0.0
    burn_s: dict[str, float] = field(default_factory=lambda: dict.fromkeys(BURN_KEYS, 0.0))
    gas_kwh: dict[Load, float] = field(default_factory=lambda: dict.fromkeys(LOADS, 0.0))
    degree_days: float = 0.0
    hw_saving_kwh: float = 0.0
    gas_condensing_kwh: float = 0.0
    gas_non_condensing_kwh: float = 0.0
    # The scaled gas of each ``"<load>_<condensing|non_condensing>"`` class.
    gas_split_kwh: dict[str, float] = field(default_factory=lambda: dict.fromkeys(BURN_KEYS, 0.0))
    scale: float = 1.0

    def gas_condensing_of(self, load: Load) -> float:
        return self.gas_split_kwh[_key(load, True)]

    def gas_non_condensing_of(self, load: Load) -> float:
        return self.gas_split_kwh[_key(load, False)]

    @property
    def burn_total_s(self) -> float:
        return sum(self.burn_s.values())

    @property
    def condensing_s(self) -> float:
        return sum(v for k, v in self.burn_s.items() if not k.endswith("non_condensing"))

    @property
    def condensing_share(self) -> float:
        total = self.burn_total_s
        return self.condensing_s / total if total > 0 else 0.0

    def condensing_share_of(self, load: Load) -> float:
        cond = self.burn_s[_key(load, True)]
        total = cond + self.burn_s[_key(load, False)]
        return cond / total if total > 0 else 0.0

    @property
    def gas_total_kwh(self) -> float:
        return sum(self.gas_kwh.values())

    @property
    def shared_share(self) -> float:
        """Joint minutes over (hot water + joint) minutes: the alignment goal."""
        joint = sum(v for k, v in self.burn_s.items() if k.startswith("joint_"))
        alone = sum(v for k, v in self.burn_s.items() if k.startswith("hot_water_"))
        return joint / (joint + alone) if joint + alone > 0 else 0.0


@dataclass
class OverlayEvent:
    """One room heat-up or buffer attempt, and how it compared.

    ``deficit_c``: the target less the room at the start (None when no room
    reading came).  ``minutes_to_target``: to within 0.1 °C of the target,
    capped at 240 (None when the room's readings never came).  ``baseline``
    is what it was set against (REFERENCE_BASELINE's keys plus ``source``,
    ``events`` and ``call_s``).  ``gas_kwh`` is the model's gas, scaled by the
    meter's factor when the event closed.  ``judged``: the verdict compares it
    with its baseline (False: "Too short to judge", :func:`comparable`; left
    out of the overlay's tally).
    """

    room: str
    kind: str
    start_ts: float
    end_ts: float
    overlaid: bool
    overlay_start_ts: float | None
    deficit_c: float | None
    burns: int
    cut_outs: int
    longest_burn_s: float
    mean_burn_s: float
    call_s: float
    no_flame_s: float
    condensing_share: float
    minutes_to_target: float | None
    gas_kwh: float
    baseline: dict
    verdict: str
    judged: bool = True

    @property
    def no_flame_share(self) -> float:
        return self.no_flame_s / self.call_s if self.call_s > 0 else 0.0

    def to_dict(self) -> dict:
        return {
            "room": self.room, "kind": self.kind, "start_ts": self.start_ts,
            "end_ts": self.end_ts, "overlaid": self.overlaid,
            "overlay_start_ts": self.overlay_start_ts, "deficit_c": self.deficit_c,
            "burns": self.burns, "cut_outs": self.cut_outs,
            "longest_burn_s": self.longest_burn_s, "mean_burn_s": self.mean_burn_s,
            "call_s": self.call_s, "no_flame_s": self.no_flame_s,
            "condensing_share": self.condensing_share,
            "minutes_to_target": self.minutes_to_target, "gas_kwh": self.gas_kwh,
            "baseline": dict(self.baseline), "verdict": self.verdict,
            "judged": self.judged,
        }

    @classmethod
    def from_dict(cls, data: dict) -> OverlayEvent:
        baseline = data.get("baseline")
        if not isinstance(baseline, dict):
            raise ValueError("baseline")
        return cls(
            room=str(data["room"]), kind=str(data["kind"]),
            start_ts=_num(data["start_ts"]), end_ts=_num(data["end_ts"]),
            overlaid=bool(data["overlaid"]), overlay_start_ts=_opt(data.get("overlay_start_ts")),
            deficit_c=_opt(data.get("deficit_c")), burns=int(data["burns"]),
            cut_outs=int(data["cut_outs"]), longest_burn_s=_num(data["longest_burn_s"]),
            mean_burn_s=_num(data["mean_burn_s"]), call_s=_num(data["call_s"]),
            no_flame_s=_num(data["no_flame_s"]),
            condensing_share=_num(data["condensing_share"]),
            minutes_to_target=_opt(data.get("minutes_to_target")),
            gas_kwh=_num(data["gas_kwh"]), baseline=dict(baseline),
            verdict=str(data["verdict"]), judged=_judged(data))


# The fewest cut-outs a buffer attempt's baseline must expect for its call
# before "fewer" can show (2.28.3).
MIN_EXPECTED_CUT_OUTS = 1.0
TOO_SHORT = "Too short to judge"


def comparable(kind: str, call_s: float, baseline: dict, cfg: BoilerStatsConfig) -> bool:
    """Whether an event's verdict can compare it with its baseline.

    A heat-up always can.  A buffer attempt is set against the baseline's
    cut-outs scaled to its call (the reference: 10 in 83 min), so it needs
    ``buffer_min_call_s`` of call and a baseline that expects at least one
    cut-out (``MIN_EXPECTED_CUT_OUTS``, against the scaled figure as shown,
    to 0.1) in it: with less, a call with no cut-out is what the room would
    have done alone, and "fewer" cannot show.  6 Dec 2026, 11:42: hot water
    joined the living room's call of 2.6 min, the room 0.01 °C under its
    target; 0 cut-outs against 0.3 read "Overlay helped" and was counted as
    a joined heat-up.  With the reference baseline a call needs 474 s
    (7.9 min; 0.95 expected, shown as 1.0) to be judged."""
    if kind != KIND_BUFFER:
        return True
    if not _finite(call_s) or call_s < cfg.buffer_min_call_s:
        return False
    expected = baseline.get("cut_outs") if isinstance(baseline, dict) else None
    return _finite(expected) and expected >= MIN_EXPECTED_CUT_OUTS


def too_short_text(cut_outs: float, call_s: float, expected: float) -> str:
    """The verdict of an event that cannot be compared."""
    return (f"{TOO_SHORT}: {_plural(cut_outs, 'cut-out')} in {call_s / 60:.0f} min of call, "
            f"{expected:g} expected")


def _judged(data: dict) -> bool:
    """A saved event's ``judged``: a save from before 2.28.3 has none, and
    its verdict says (a "Too short" one was never judged); ``migrate_store``
    re-judges such saves first."""
    judged = data.get("judged")
    if isinstance(judged, bool):
        return judged
    return not str(data.get("verdict", "")).startswith(TOO_SHORT)


# ----------------------------------------------------------------------
# The gas model and the meter
# ----------------------------------------------------------------------


class GasModel:
    """Gas from the pipes, calibrated by meter readings.

    The model's own kWh are kept in a ledger of 120-s bins (with the time the
    pipes were read), so a reading typed later, or back-dated, can be set
    against what the model said for its span.  An interval between two
    readings is worked out once, when its second reading arrives, and kept.
    """

    def __init__(self, cfg: GasModelConfig | None = None) -> None:
        self.cfg = cfg or GasModelConfig()
        self._readings: list[tuple[float, float]] = []
        self._intervals: list[dict] = []
        self._bins: dict[int, float] = {}
        self._covered: list[list[float]] = []

    # -- the model ------------------------------------------------------

    def power_kw(self, flow_c: float, return_c: float) -> float:
        if not (_finite(flow_c) and _finite(return_c)):
            return self.cfg.min_kw
        return min(self.cfg.max_kw, max(self.cfg.min_kw, self.cfg.kw_per_k * (flow_c - return_c)))

    def add_model(self, start_ts: float, end_ts: float, kwh: float) -> None:
        """Put ``kwh`` of the model's gas into the ledger over a span (negative
        to take back what a burn's cut-back removes)."""
        if not (_finite(start_ts) and _finite(end_ts) and _finite(kwh)) or kwh == 0.0:
            return
        if end_ts <= start_ts + _EPS:
            self._bins[int(start_ts // LEDGER_BIN_S)] = \
                self._bins.get(int(start_ts // LEDGER_BIN_S), 0.0) + kwh
            return
        span = end_ts - start_ts
        idx = int(start_ts // LEDGER_BIN_S)
        while idx * LEDGER_BIN_S < end_ts:
            lo = max(start_ts, idx * LEDGER_BIN_S)
            hi = min(end_ts, (idx + 1) * LEDGER_BIN_S)
            if hi > lo:
                self._bins[idx] = self._bins.get(idx, 0.0) + kwh * (hi - lo) / span
            idx += 1

    def add_coverage(self, start_ts: float, end_ts: float) -> None:
        """Note that the pipes were read over a span."""
        if not (_finite(start_ts) and _finite(end_ts)) or end_ts <= start_ts:
            return
        if self._covered and start_ts <= self._covered[-1][1] + _EPS \
                and start_ts >= self._covered[-1][0]:
            self._covered[-1][1] = max(self._covered[-1][1], end_ts)
        else:
            self._covered.append([start_ts, end_ts])
            self._covered.sort()

    def model_kwh(self, start_ts: float, end_ts: float) -> float:
        """The model's gas over a span (bins are shared out evenly)."""
        total = 0.0
        if end_ts <= start_ts:
            return 0.0
        idx = int(start_ts // LEDGER_BIN_S)
        while idx * LEDGER_BIN_S < end_ts:
            kwh = self._bins.get(idx)
            if kwh:
                lo = max(start_ts, idx * LEDGER_BIN_S)
                hi = min(end_ts, (idx + 1) * LEDGER_BIN_S)
                total += kwh * max(0.0, hi - lo) / LEDGER_BIN_S
            idx += 1
        return total

    def coverage(self, start_ts: float, end_ts: float) -> float:
        """The share of a span the pipes were read."""
        span = end_ts - start_ts
        if span <= 0:
            return 0.0
        seen = 0.0
        for lo, hi in self._covered:
            seen += max(0.0, min(hi, end_ts) - max(lo, start_ts))
        return min(1.0, seen / span)

    # -- the meter ------------------------------------------------------

    @property
    def readings(self) -> list[tuple[float, float]]:
        return list(self._readings)

    @property
    def last_reading(self) -> tuple[float, float] | None:
        return self._readings[-1] if self._readings else None

    def add_reading(self, ts: float, m3: float, *, force: bool = False) -> tuple[bool, str]:
        """Record a meter reading (m³).  Returns (accepted, message).

        Refused: not a number; below the reading before it (or above the one
        after it: readings may be back-dated); a jump of more than
        ``max_jump_m3`` from the one before it unless ``force``.  The same
        reading again is accepted and changes nothing.
        """
        if not (_finite(ts) and _finite(m3)) or m3 < 0:
            return False, "not a valid reading"
        ts, m3 = float(ts), float(m3)
        times = [r[0] for r in self._readings]
        pos = bisect_right(times, ts)
        for old_ts, old_m3 in self._readings:
            if abs(old_ts - ts) < 1.0:
                if abs(old_m3 - m3) < 5e-4:
                    return True, "already recorded"
                return False, f"a different reading ({old_m3:.3f} m³) is recorded at that time"
        prev = self._readings[pos - 1] if pos > 0 else None
        nxt = self._readings[pos] if pos < len(self._readings) else None
        if prev is not None and m3 < prev[1] - 5e-4:
            return False, (f"{m3:.3f} m³ is below the previous reading "
                           f"{prev[1]:.3f} m³")
        if nxt is not None and m3 > nxt[1] + 5e-4:
            return False, (f"{m3:.3f} m³ is above the later reading "
                           f"{nxt[1]:.3f} m³")
        if prev is not None and m3 - prev[1] > self.cfg.max_jump_m3 and not force:
            return False, (f"a jump of {m3 - prev[1]:.1f} m³ from the previous reading is "
                           f"more than {self.cfg.max_jump_m3:g} m³")
        self._readings.insert(pos, (ts, m3))
        if prev is not None and nxt is not None:
            self._intervals = [i for i in self._intervals
                               if not (i["from_ts"] == prev[0] and i["to_ts"] == nxt[0])]
        if prev is not None:
            self._intervals.append(self._interval(prev, (ts, m3)))
        if nxt is not None:
            self._intervals.append(self._interval((ts, m3), nxt))
        self._intervals.sort(key=lambda i: i["to_ts"])
        return True, "recorded"

    def _interval(self, a: tuple[float, float], b: tuple[float, float]) -> dict:
        span = b[0] - a[0]
        measured = (b[1] - a[1]) * self.cfg.kwh_per_m3
        model = self.model_kwh(a[0], b[0])
        coverage = self.coverage(a[0], b[0])
        counts = (span >= self.cfg.calib_min_interval_s and model >= self.cfg.calib_min_kwh
                  and coverage >= self.cfg.calib_min_coverage)
        return {
            "from_ts": a[0], "to_ts": b[0], "from_m3": a[1], "to_m3": b[1],
            "measured_kwh": measured, "model_kwh": model,
            "ratio": measured / model if model > 0 else None, "counts": bool(counts),
            "coverage": coverage, "kwh_per_day": measured / (span / 86400.0) if span > 0 else 0.0,
        }

    def intervals(self) -> list[dict]:
        return [dict(i) for i in self._intervals]

    def factor(self) -> float:
        ratios = [i["ratio"] for i in self._intervals if i["counts"] and i["ratio"] is not None]
        if not ratios:
            return 1.0
        value = statistics.median(ratios[-self.cfg.calib_window:])
        return min(self.cfg.calib_max, max(self.cfg.calib_min, value))

    # -- persistence ----------------------------------------------------

    def prune(self, now: float, keep_days: float) -> None:
        cutoff = now - keep_days * 86400.0
        first = int(cutoff // LEDGER_BIN_S)
        for idx in [i for i in self._bins if i < first]:
            del self._bins[idx]
        self._covered = [c for c in self._covered if c[1] >= cutoff]

    def to_dict(self) -> dict:
        return {
            "readings": [[ts, m3] for ts, m3 in self._readings],
            "intervals": [dict(i) for i in self._intervals],
            "bins": [[idx, round(kwh, 5)] for idx, kwh in sorted(self._bins.items())
                     if abs(kwh) > 1e-6],
            "covered": [[round(a, 1), round(b, 1)] for a, b in self._covered],
        }

    @classmethod
    def from_dict(cls, data: dict, cfg: GasModelConfig | None = None) -> GasModel:
        """Raises ValueError (KeyError, TypeError) for data that is not one."""
        model = cls(cfg)
        readings = sorted((_num(r[0]), _num(r[1])) for r in data["readings"])
        model._readings = [(ts, m3) for ts, m3 in readings]
        intervals = []
        for raw in data["intervals"]:
            intervals.append({
                "from_ts": _num(raw["from_ts"]), "to_ts": _num(raw["to_ts"]),
                "from_m3": _num(raw["from_m3"]), "to_m3": _num(raw["to_m3"]),
                "measured_kwh": _num(raw["measured_kwh"]), "model_kwh": _num(raw["model_kwh"]),
                "ratio": _opt(raw.get("ratio")), "counts": bool(raw["counts"]),
                "coverage": _num(raw["coverage"]), "kwh_per_day": _num(raw["kwh_per_day"])})
        model._intervals = sorted(intervals, key=lambda i: i["to_ts"])
        model._bins = {int(idx): _num(kwh) for idx, kwh in data["bins"]}
        model._covered = sorted([_num(a), _num(b)] for a, b in data["covered"])
        return model


def migrate_store(old_major: int, old_minor: int, data: dict) -> dict:
    """The Store's migrate function: older data to ``STORE_VERSION`` /
    ``STORE_MINOR_VERSION``.

    1.0 kept no saving estimate (the figure was worked out on read): 1.1
    keeps ``saving_kwh`` per day and per run, ``done`` per run.  1.2 (2.28.3)
    keeps ``judged`` per overlay event: each saved event is judged once more
    by :func:`comparable` (with the default ``BoilerStatsConfig``, which no
    option changes), and one that cannot be compared gets the "Too short to
    judge" verdict, so it leaves the tally; the rest keep their verdict word
    for word.  Burn records gain ``out_ts`` (None in older saves: their
    ending waits are counted from the peak, as before).  A newer minor
    version (a downgrade) is passed through: its extra keys are ignored.  A
    newer major version cannot be read (``ValueError``: the Store then starts
    the statistics afresh).
    """
    if old_major != STORE_VERSION:
        raise ValueError(f"unknown Store version {old_major}.{old_minor}")
    data = dict(data) if isinstance(data, dict) else {}
    if old_minor < 1:
        days = data.get("days")
        if isinstance(days, dict):
            data["days"] = {k: {**v, "saving_kwh": v.get("saving_kwh", 0.0)}
                            if isinstance(v, dict) else v for k, v in days.items()}
        runs = data.get("runs")
        if isinstance(runs, list):
            data["runs"] = [{**r, "saving_kwh": r.get("saving_kwh", 0.0),
                             "done": r.get("done", True)} if isinstance(r, dict) else r
                            for r in runs]
    if old_minor < 2:
        events = data.get("events")
        if isinstance(events, list):
            data["events"] = [_rejudge_saved(e) for e in events]
    return data


def _rejudge_saved(event: object) -> object:
    """A saved overlay event (1.0 or 1.1) judged by :func:`comparable`.
    Anything that is not a readable event is passed through untouched (the
    Store's loader drops what it cannot read)."""
    if not isinstance(event, dict) or "judged" in event:
        return event
    try:
        kind = str(event["kind"])
        call_s = _num(event["call_s"])
        baseline = event["baseline"]
        cut_outs = _num(event["cut_outs"])
        verdict = str(event["verdict"])
    except (KeyError, TypeError, ValueError):
        return event
    out = dict(event)
    if verdict.startswith(TOO_SHORT):
        out["judged"] = False
    elif comparable(kind, call_s, baseline, BoilerStatsConfig()):
        out["judged"] = True
    else:
        expected = baseline.get("cut_outs") if isinstance(baseline, dict) else None
        out["judged"] = False
        out["verdict"] = too_short_text(cut_outs, call_s,
                                        expected if _finite(expected) else 0.0)
    return out


# ----------------------------------------------------------------------
# The statistics
# ----------------------------------------------------------------------


@dataclass
class _OpenBurn:
    start_ts: float
    cursor: float
    segs: list[tuple[float, float, Load, bool, float]] = field(default_factory=list)
    pause_s: float | None = None
    call_to_flame_s: float | None = None

    def to_dict(self) -> dict:
        return {"start_ts": self.start_ts, "cursor": self.cursor,
                "segs": [[s, d, load.value, c, round(k, 6)] for s, d, load, c, k in self.segs],
                "pause_s": self.pause_s, "call_to_flame_s": self.call_to_flame_s}

    @classmethod
    def from_dict(cls, data: dict) -> _OpenBurn:
        return cls(start_ts=_num(data["start_ts"]), cursor=_num(data["cursor"]),
                   segs=[(_num(s), _num(d), Load(load), bool(c), _num(k))
                         for s, d, load, c, k in data["segs"]],
                   pause_s=_opt(data.get("pause_s")),
                   call_to_flame_s=_opt(data.get("call_to_flame_s")))


@dataclass
class _Live:
    """An event that has begun and not yet been judged."""

    room: str
    kind: str
    start_ts: float
    deficit_c: float | None
    target_c: float | None
    phase: str = "active"                # active -> closing -> settling
    mode_left_ts: float | None = None
    reached_ts: float | None = None
    saw_room: bool = False

    def to_dict(self) -> dict:
        return {"room": self.room, "kind": self.kind, "start_ts": self.start_ts,
                "deficit_c": self.deficit_c, "target_c": self.target_c, "phase": self.phase,
                "mode_left_ts": self.mode_left_ts, "reached_ts": self.reached_ts,
                "saw_room": self.saw_room}

    @classmethod
    def from_dict(cls, data: dict) -> _Live:
        phase = str(data["phase"])
        if phase not in ("active", "closing", "settling"):
            raise ValueError("phase")
        return cls(room=str(data["room"]), kind=str(data["kind"]),
                   start_ts=_num(data["start_ts"]), deficit_c=_opt(data.get("deficit_c")),
                   target_c=_opt(data.get("target_c")), phase=phase,
                   mode_left_ts=_opt(data.get("mode_left_ts")),
                   reached_ts=_opt(data.get("reached_ts")),
                   saw_room=bool(data.get("saw_room", False)))


def _new_day() -> dict:
    return {"starts": 0, "cut_outs": 0, "longest_burn_s": 0.0,
            "burn_s": dict.fromkeys(BURN_KEYS, 0.0), "gas": dict.fromkeys(BURN_KEYS, 0.0),
            "degree_days": 0.0, "saving_kwh": 0.0}


class BoilerStats:
    """The boiler's day: burns, gas, condensing, overlay events, the meter."""

    def __init__(self, obs_cfg: BoilerObserverConfig, gas_cfg: GasModelConfig,
                 hw_cfg: HotWaterConfig, tz: tzinfo, cfg: BoilerStatsConfig | None = None) -> None:
        self.obs_cfg = obs_cfg
        self.gas_cfg = gas_cfg
        self.hw_cfg = hw_cfg
        self.cfg = cfg or BoilerStatsConfig()
        self._tz = tz
        self.gas = GasModel(gas_cfg)
        self._open: _OpenBurn | None = None
        self._records: list[BurnRecord] = []
        self._days: dict[str, dict] = {}
        self._events: list[OverlayEvent] = []
        self._live: list[_Live] = []
        self._calls: list[tuple[float, tuple[str, ...], bool]] = []
        self._call_times: list[float] = []
        self._pipes: list[tuple[float, float | None, float | None]] = []
        self._runs: list[tuple[object, dict]] = []
        self._last_ts: float | None = None
        self._call_since: float | None = None
        self._flame_in_call = False
        self._last_room: dict[str, tuple[float, float | None, float | None]] = {}
        # Our own hot water commands that may have landed (``note_command``).
        self._commands: list[float] = []
        self._lines: list[str] = []
        self._pruned_ts = -math.inf

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------

    def _day_of(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self._tz).date().isoformat()

    def _day(self, ts: float) -> dict:
        key = self._day_of(ts)
        day = self._days.get(key)
        if day is None:
            day = self._days[key] = _new_day()
        return day

    def _hhmm(self, ts: float, ref: float) -> str:
        local = datetime.fromtimestamp(ts, self._tz)
        if self._day_of(ts) == self._day_of(ref):
            return local.strftime("%H:%M")
        return local.strftime("%d %b %H:%M")

    @property
    def factor(self) -> float:
        return self.gas.factor()

    def take_lines(self) -> list[str]:
        """Activity lines the statistics have produced since the last call
        (an event judged, a gas reading): drain after ``on_sample`` too."""
        lines, self._lines = self._lines, []
        return lines

    # ------------------------------------------------------------------
    # The call log and the pipes
    # ------------------------------------------------------------------

    def _note_calls(self, now: float, calling: frozenset[str], hot_water_on: bool) -> None:
        state = (tuple(sorted(calling)), bool(hot_water_on))
        if not self._calls or (self._calls[-1][1], self._calls[-1][2]) != state:
            self._calls.append((now, state[0], state[1]))
            self._call_times.append(now)
        any_call = bool(calling) or hot_water_on
        if any_call and self._call_since is None:
            self._call_since = now
            self._flame_in_call = self._open is not None
        elif not any_call:
            self._call_since = None
            self._flame_in_call = False

    def _state_at(self, ts: float) -> tuple[tuple[str, ...], bool]:
        i = bisect_right(self._call_times, ts) - 1
        if i < 0:
            return (), False
        return self._calls[i][1], self._calls[i][2]

    def _pipes_at(self, ts: float) -> tuple[float | None, float | None]:
        """The pipes at ``ts``: the latest report at or before it held (None
        while the view was stale), the first report when there is none."""
        for entry in reversed(self._pipes):
            if entry[0] <= ts:
                return entry[1], entry[2]
        if self._pipes:
            return self._pipes[0][1], self._pipes[0][2]
        return None, None

    def _spans(self, start_ts: float, end_ts: float, room: str | None = None,
               hot_water: bool = False) -> list[tuple[float, float]]:
        """The stretches of [start, end] when ``room`` was calling (or hot
        water was on)."""
        out: list[tuple[float, float]] = []
        if end_ts <= start_ts:
            return out
        i = bisect_right(self._call_times, start_ts) - 1
        t = start_ts
        while t < end_ts:
            if i < 0:
                calling, hw = (), False
            else:
                calling, hw = self._calls[i][1], self._calls[i][2]
            nxt = self._call_times[i + 1] if i + 1 < len(self._call_times) else math.inf
            hi = min(end_ts, nxt)
            on = hw if hot_water else (room in calling)
            if on and hi > t:
                if out and abs(out[-1][1] - t) < _EPS:
                    out[-1] = (out[-1][0], hi)
                else:
                    out.append((t, hi))
            t = hi
            i += 1
        return out

    # ------------------------------------------------------------------
    # Samples: burns, gas, degree days
    # ------------------------------------------------------------------

    def on_sample(self, view: ObserverView, events: list[BurnerEvent],
                  zones_calling: frozenset[str], hot_water_on: bool,
                  outdoor_c: float | None) -> None:
        """The observer's picture and events at ``view.ts``; the zones that
        call for heat and whether hot water is commanded."""
        now = view.ts
        if not _finite(now):
            return
        if self._last_ts is not None and now < self._last_ts - _CLOCK_BACK_S:
            self._clock_back(now)
        if self._last_ts is not None and now < self._last_ts:
            now = self._last_ts
        calling = frozenset(zones_calling)
        flow = view.flow_c if not view.stale else None
        ret = view.return_c if not view.stale else None
        self._note_calls(now, calling, bool(hot_water_on))
        if self._pipes and abs(self._pipes[-1][0] - now) < _EPS:
            self._pipes[-1] = (now, flow, ret)
        else:
            self._pipes.append((now, flow, ret))
        step = now - self._last_ts if self._last_ts is not None else 0.0
        if 0.0 < step <= self.cfg.max_step_s:
            if not view.stale:
                self.gas.add_coverage(self._last_ts, now)
            if _finite(outdoor_c):
                self._day(now)["degree_days"] += \
                    max(0.0, self.cfg.degree_day_base_c - outdoor_c) * step / 86400.0
        for event in events:
            self._on_event(event, now)
        self._integrate(now)
        self._last_ts = now
        self._settle_endings(now)
        self._advance_runs(now)
        self._advance_events(now)
        self._prune(now)

    def _clock_back(self, now: float) -> None:
        """The clock went back: what is later than now is not kept."""
        self._calls = [c for c in self._calls if c[0] <= now]
        self._call_times = [c[0] for c in self._calls]
        self._pipes = [p for p in self._pipes if p[0] <= now]
        if self._open is not None:
            if self._open.start_ts > now:
                self._truncate(self._open, self._open.start_ts)
                self._open = None
            elif self._open.cursor > now:
                self._truncate(self._open, now)
                self._open.cursor = now
        self._last_ts = now

    def _on_event(self, event: BurnerEvent, now: float) -> None:
        if event.kind is BurnerEventKind.FLAME_ON:
            if self._open is not None:
                self._close_burn(self._open.cursor, None, None)
            to_flame = None
            if self._call_since is not None and not self._flame_in_call \
                    and self._call_since <= event.ts + 1.0:
                to_flame = max(0.0, event.ts - self._call_since)
            self._flame_in_call = self._flame_in_call or self._call_since is not None
            self._open = _OpenBurn(start_ts=event.ts, cursor=event.ts, pause_s=event.pause_s,
                                   call_to_flame_s=to_flame)
            self._day(event.ts)["starts"] += 1
        elif event.kind is BurnerEventKind.FLAME_OUT:
            if self._open is None:
                return
            end = event.ts
            if event.burn_s is not None and _finite(event.burn_s) and event.burn_s >= 0:
                end = self._open.start_ts + event.burn_s
            end = max(end, self._open.start_ts)
            self._close_burn(end, event.peak_flow_c, None, out_ts=event.ts)
        elif event.kind is BurnerEventKind.ENDED_BY:
            for rec in reversed(self._records):
                if rec.ended_by is None and rec.end_ts <= event.ts + 1.0:
                    # A call ending read from an overtake our own command
                    # caused is not one (``booked_ending``).
                    booked = booked_ending(event, self._commands, self.obs_cfg)
                    rec.ended_by = booked or ENDED_BY_UNKNOWN
                    if rec.ended_by == ENDED_BY_CUT_OUT:
                        # To the day the burn ends on, as the rest of it.
                        self._day(rec.end_ts)["cut_outs"] += 1
                    break

    def _settle_endings(self, now: float) -> None:
        """A burn whose ending never came (the observer lost the pipes).
        Counted from when its flame-out was seen, which the ending follows by
        120 s: until 2.28.3 it was counted from the peak, and a flame-out seen
        69 s after it (6 Dec 2026 14:24, the 14:00 run's cut-out) was settled
        as not known 9 s before its cut-out arrived."""
        for rec in reversed(self._records[-6:]):
            if rec.ended_by is None and now - rec.seen_out_ts > self.cfg.ended_by_wait_s:
                rec.ended_by = ENDED_BY_UNKNOWN

    def note_command(self, ts: float) -> None:
        """A hot water command of Roomstat's own (a switch-on or a hand-back)
        went out at ``ts`` and may have landed (its outcome ok or unknown).
        The manager calls it in step order, before the steps that follow, so
        every ending booked after it sees it.  Not saved: an ending pending
        across a restart is never resolved (the observer starts afresh)."""
        if not _finite(ts):
            return
        self._commands.append(float(ts))
        cutoff = ts - COMMAND_KEEP_S
        self._commands = [t for t in self._commands if t >= cutoff][-COMMAND_KEEP_MAX:]

    # -- integration ----------------------------------------------------

    def _integrate(self, now: float) -> None:
        if self._open is not None:
            self._integrate_burn(self._open, now)

    def _integrate_burn(self, burn: _OpenBurn, upto: float) -> None:
        seg_s = self.cfg.segment_s
        t = burn.cursor
        while t < upto - _EPS:
            d = min(seg_s, upto - t)
            mid = t + d / 2.0
            flow, ret = self._pipes_at(mid)
            if flow is not None and ret is not None:
                calling, hw = self._state_at(mid)
                load = Load.JOINT if hw and calling else Load.HOT_WATER if hw else Load.ROOM
                kwh = self.gas.power_kw(flow, ret) * d / 3600.0
                burn.segs.append((t, d, load, ret < self.obs_cfg.condensing_return_c, kwh))
                self.gas.add_model(t, t + d, kwh)
            t += d
        burn.cursor = max(burn.cursor, upto)

    def _truncate(self, burn: _OpenBurn, end_ts: float) -> None:
        """Cut a burn back to ``end_ts`` (the flame-out is seen after the peak)."""
        while burn.segs and burn.segs[-1][0] >= end_ts - _EPS:
            start, dur, _load, _cond, kwh = burn.segs.pop()
            self.gas.add_model(start, start + dur, -kwh)
        if burn.segs:
            start, dur, load, cond, kwh = burn.segs[-1]
            if start + dur > end_ts + _EPS:
                keep = end_ts - start
                new_kwh = kwh * keep / dur
                self.gas.add_model(start + keep, start + dur, -(kwh - new_kwh))
                burn.segs[-1] = (start, keep, load, cond, new_kwh)
        burn.cursor = min(burn.cursor, end_ts)

    def _close_burn(self, end_ts: float, peak: float | None, ended_by: str | None,
                    *, out_ts: float | None = None) -> None:
        burn = self._open
        if burn is None:
            return
        self._open = None
        if burn.cursor < end_ts:
            self._integrate_burn(burn, end_ts)
        elif burn.cursor > end_ts:
            self._truncate(burn, end_ts)
        load_s = dict.fromkeys(LOADS, 0.0)
        cond_s = dict.fromkeys(LOADS, 0.0)
        gas = dict.fromkeys(LOADS, 0.0)
        # Wholly to the day the burn ends on (see the module docstring): the
        # counters of a day that has already reset never grow.
        end_day = self._day(max(end_ts, burn.start_ts))
        for start, dur, load, cond, kwh in burn.segs:
            load_s[load] += dur
            gas[load] += kwh
            if cond:
                cond_s[load] += dur
            day = end_day
            key = _key(load, cond)
            day["burn_s"][key] += dur
            day["gas"][key] += kwh
        record = BurnRecord(start_ts=burn.start_ts, end_ts=max(end_ts, burn.start_ts),
                            ended_by=ended_by, load_s=load_s, condensing_s=cond_s, gas_kwh=gas,
                            peak_flow_c=peak, call_to_flame_s=burn.call_to_flame_s,
                            pause_before_s=burn.pause_s, out_ts=out_ts)
        end_day["longest_burn_s"] = max(end_day["longest_burn_s"], record.duration_s)
        self._records.append(record)

    # ------------------------------------------------------------------
    # Daily and weekly figures
    # ------------------------------------------------------------------

    def _daily(self, day: str, scale: float, live: bool = True) -> DailyStats:
        """A day's figures.  ``live``: with the burn in progress counted so far
        (provisional); without, only burns that have ended, so the figures
        move once per burn and not at every report (the sensors' choice,
        see hotwater_sensors.py)."""
        raw = self._days.get(day) or _new_day()
        burn_s = dict(raw["burn_s"])
        gas = dict(raw["gas"])
        longest = raw["longest_burn_s"]
        if live and self._open is not None and self._day_of(self._open.cursor) == day:
            # Provisional: the whole burn so far, on the day it is in (it is
            # booked to the day it ends on).
            for _start, dur, load, cond, kwh in self._open.segs:
                key = _key(load, cond)
                burn_s[key] += dur
                gas[key] += kwh
            longest = max(longest, self._open.cursor - self._open.start_ts)
        return self._make_daily(day, raw, burn_s, gas, longest, scale)

    @staticmethod
    def _make_daily(day: str, raw: dict, burn_s: dict, gas: dict, longest: float,
                    scale: float) -> DailyStats:
        stats = DailyStats(day=day, starts=raw["starts"], cut_outs=raw["cut_outs"],
                           longest_burn_s=longest, burn_s=burn_s,
                           degree_days=raw["degree_days"], hw_saving_kwh=raw["saving_kwh"],
                           scale=scale)
        for load in LOADS:
            cond = gas[_key(load, True)] * scale
            non = gas[_key(load, False)] * scale
            stats.gas_kwh[load] = cond + non
            stats.gas_condensing_kwh += cond
            stats.gas_non_condensing_kwh += non
            stats.gas_split_kwh[_key(load, True)] = cond
            stats.gas_split_kwh[_key(load, False)] = non
        return stats

    def today(self, now: float, *, live: bool = True) -> DailyStats:
        return self._daily(self._day_of(now), self.factor, live)

    def day(self, day: str) -> DailyStats:
        return self._daily(day, self.factor)

    def week(self, now: float) -> DailyStats:
        """The last seven local days up to and including today."""
        today = datetime.fromtimestamp(now, self._tz).date()
        scale = self.factor
        total = DailyStats(day="", scale=scale)
        days = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
        for key in days:
            d = self._daily(key, scale)
            total.starts += d.starts
            total.cut_outs += d.cut_outs
            total.longest_burn_s = max(total.longest_burn_s, d.longest_burn_s)
            for k, v in d.burn_s.items():
                total.burn_s[k] += v
            for load in LOADS:
                total.gas_kwh[load] += d.gas_kwh[load]
            total.degree_days += d.degree_days
            total.hw_saving_kwh += d.hw_saving_kwh
            total.gas_condensing_kwh += d.gas_condensing_kwh
            total.gas_non_condensing_kwh += d.gas_non_condensing_kwh
            for k, v in d.gas_split_kwh.items():
                total.gas_split_kwh[k] += v
        total.day = f"{days[0]}/{days[-1]}"
        return total

    def days(self) -> list[str]:
        return sorted(self._days)

    # -- records --------------------------------------------------------

    def records(self, since: float | None = None) -> list[BurnRecord]:
        return [r for r in self._records if since is None or r.end_ts >= since]

    @property
    def last_burn(self) -> BurnRecord | None:
        return self._records[-1] if self._records else None

    @property
    def last_call_to_flame_s(self) -> float | None:
        for rec in reversed(self._records):
            if rec.call_to_flame_s is not None:
                return rec.call_to_flame_s
        return None

    @property
    def last_pause_s(self) -> float | None:
        for rec in reversed(self._records):
            if rec.pause_before_s is not None:
                return rec.pause_before_s
        return None

    @property
    def open_burn_s(self) -> float | None:
        """How long the burn in progress has run (provisional)."""
        if self._open is None:
            return None
        return max(0.0, self._open.cursor - self._open.start_ts)

    def gas_between(self, start_ts: float, end_ts: float, *, scaled: bool = True) -> float:
        """The model's gas of the burns over a span (a burn is shared out
        evenly over its time), scaled by the meter's factor."""
        total = 0.0
        for rec in self._records:
            if rec.end_ts <= start_ts or rec.start_ts >= end_ts or rec.duration_s <= 0:
                continue
            overlap = min(rec.end_ts, end_ts) - max(rec.start_ts, start_ts)
            total += rec.total_gas_kwh * overlap / rec.duration_s
        if self._open is not None:
            for start, dur, _load, _cond, kwh in self._open.segs:
                overlap = min(start + dur, end_ts) - max(start, start_ts)
                if overlap > 0:
                    total += kwh * overlap / dur
        return total * (self.factor if scaled else 1.0)

    # ------------------------------------------------------------------
    # The meter
    # ------------------------------------------------------------------

    def seed_meter(self) -> int:
        """Add the owner's seed readings that are not recorded yet."""
        added = 0
        for ts, m3 in SEED_READINGS:
            ok, text = self.gas.add_reading(ts, m3, force=True)
            if ok and text == "recorded":
                added += 1
        return added

    def add_meter_reading(self, ts: float, m3: float, *, force: bool = False) -> tuple[bool, str]:
        """Record a reading; the returned text is the activity line."""
        ok, text = self.gas.add_reading(ts, m3, force=force)
        if not ok:
            return False, f"Gas meter reading rejected: {text}"
        if text == "already recorded":
            return True, f"Gas meter {m3:.3f} m³ is already recorded"
        interval = next((i for i in self.gas.intervals() if i["to_ts"] == ts), None)
        line = f"Gas meter {m3:.3f} m³"
        if interval is not None:
            measured = interval["measured_kwh"]
            line += (f": {measured:.1f} kWh since {self._hhmm(interval['from_ts'], ts)} "
                     f"(model {interval['model_kwh']:.1f}")
            if interval["counts"] and interval["ratio"] is not None:
                line += f", ratio {interval['ratio']:.2f})"
            else:
                line += ", too short or not read throughout to calibrate)"
        self._lines.append(line)
        return True, line

    # ------------------------------------------------------------------
    # Room events: overlay effectiveness
    # ------------------------------------------------------------------

    def on_room(self, room: str, now: float, mode: str, full_push: bool,
                room_c: float | None, target_c: float | None) -> list[str]:
        """A room's regulator after a cycle.  Returns the activity lines that
        are ready (an event judged); ``take_lines`` has the rest."""
        if not _finite(now):
            return self.take_lines()
        room_ok = _finite(room_c) and _finite(target_c)
        self._last_room[room] = (now, room_c if _finite(room_c) else None,
                                 target_c if _finite(target_c) else None)
        starting = mode == MODE_HEAT or bool(full_push)
        active = starting or mode == MODE_COAST
        current = next((e for e in self._live if e.room == room and e.kind == KIND_HEATUP
                        and e.phase == "active"), None)
        if current is None and starting:
            for old in [e for e in self._live if e.room == room and e.kind == KIND_HEATUP]:
                self._finish(old, now, force_none=True)
            self._live.append(_Live(
                room=room, kind=KIND_HEATUP, start_ts=now,
                deficit_c=(target_c - room_c) if room_ok else None,
                target_c=float(target_c) if _finite(target_c) else None,
                saw_room=room_ok))
        elif current is not None and not active:
            current.phase = "closing"
            current.mode_left_ts = now
        for event in self._live:
            if event.room != room or event.kind != KIND_HEATUP:
                continue
            if room_ok:
                event.saw_room = True
                if event.target_c is None or event.reached_ts is not None:
                    continue
                if room_c >= event.target_c - self.cfg.target_reached_c:
                    event.reached_ts = now
                elif event.phase == "settling" and abs(target_c - event.target_c) > 0.05:
                    event.target_c = None            # the target moved: no landing to wait for
        self._advance_events(now)
        return self.take_lines()

    def _advance_events(self, now: float) -> None:
        for event in list(self._live):
            if event.phase == "closing":
                self._try_close(event, now)
            elif event.phase == "settling":
                self._try_settle(event, now)

    def _event_burns(self, event: _Live, end_ts: float | None = None) -> list[BurnRecord]:
        lead = self.cfg.burn_lead_s
        limit = event.mode_left_ts if end_ts is None else end_ts
        return [r for r in self._records
                if r.start_ts >= event.start_ts - lead and limit is not None
                and r.start_ts <= limit]

    def _try_close(self, event: _Live, now: float) -> None:
        left = event.mode_left_ts if event.mode_left_ts is not None else now
        if self._open is not None and self._open.start_ts <= left:
            return                                   # the burn under way has not ended
        burns = self._event_burns(event)
        wait = self.cfg.ended_by_wait_s
        if any(r.ended_by is None and now - r.seen_out_ts < wait for r in burns):
            return
        event.phase = "settling"
        self._try_settle(event, now)

    def _try_settle(self, event: _Live, now: float) -> None:
        cap_s = self.cfg.minutes_to_target_cap_min * 60.0
        if event.kind == KIND_BUFFER or event.reached_ts is not None or not event.saw_room \
                or event.target_c is None:
            self._finish(event, now)
        elif now - event.start_ts >= cap_s:
            self._finish(event, now, capped=True)

    def _finish(self, event: _Live, now: float, *, capped: bool = False,
                force_none: bool = False) -> None:
        if event in self._live:
            self._live.remove(event)
        left = event.mode_left_ts if event.mode_left_ts is not None else now
        burns = self._event_burns(event, left)
        end_ts = left
        for rec in burns:
            if rec.start_ts <= left:
                end_ts = max(end_ts, rec.end_ts)
        call_spans = self._spans(event.start_ts, end_ts, room=event.room)
        call_s = sum(b - a for a, b in call_spans)
        lit_s = 0.0
        for rec in burns:
            for a, b in call_spans:
                lit_s += max(0.0, min(b, rec.end_ts) - max(a, rec.start_ts))
        hw_spans = self._spans(event.start_ts, end_ts, hot_water=True)
        hw_s = sum(b - a for a, b in hw_spans)
        overlaid = True if event.kind == KIND_BUFFER else hw_s >= self.cfg.overlay_min_hot_water_s
        overlay_start = hw_spans[0][0] if hw_spans and overlaid else None
        durations = [r.duration_s for r in burns]
        total = sum(durations)
        cond = sum(sum(r.condensing_s.values()) for r in burns)
        minutes: float | None = None
        if force_none or event.kind == KIND_BUFFER:
            minutes = None
        elif event.reached_ts is not None:
            minutes = min(self.cfg.minutes_to_target_cap_min,
                          (event.reached_ts - event.start_ts) / 60.0)
        elif capped:
            minutes = self.cfg.minutes_to_target_cap_min
        scale = self.factor
        result = OverlayEvent(
            room=event.room, kind=event.kind, start_ts=event.start_ts, end_ts=end_ts,
            overlaid=overlaid, overlay_start_ts=overlay_start, deficit_c=event.deficit_c,
            burns=len(burns), cut_outs=sum(1 for r in burns if r.ended_by == ENDED_BY_CUT_OUT),
            longest_burn_s=max(durations, default=0.0),
            mean_burn_s=total / len(burns) if burns else 0.0, call_s=call_s,
            no_flame_s=max(0.0, call_s - lit_s),
            condensing_share=cond / total if total > 0 else 0.0,
            minutes_to_target=minutes,
            gas_kwh=sum(r.total_gas_kwh for r in burns) * scale, baseline={}, verdict="")
        result.baseline = self._baseline(result)
        result.judged = comparable(result.kind, result.call_s, result.baseline, self.cfg)
        result.verdict, line = self._verdict(result, event.room)
        self._events.append(result)
        if len(self._events) > self.cfg.keep_events:
            del self._events[:len(self._events) - self.cfg.keep_events]
        self._lines.append(line)

    # -- the baseline and the verdict -----------------------------------

    def _baseline(self, event: OverlayEvent) -> dict:
        pool = [e for e in self._events
                if e.room == event.room and e.kind == KIND_HEATUP and not e.overlaid]
        if event.kind == KIND_HEATUP and event.deficit_c is not None:
            pool = [e for e in pool if e.deficit_c is not None
                    and abs(e.deficit_c - event.deficit_c) <= self.cfg.baseline_deficit_tol_c]
        pool = pool[-self.cfg.baseline_events:]
        if len(pool) >= self.cfg.baseline_min_events:
            def med(values: list[float]) -> float:
                return float(statistics.median(values))

            minutes = [e.minutes_to_target for e in pool if e.minutes_to_target is not None]
            base = {
                "burns": med([e.burns for e in pool]),
                "cut_outs": med([e.cut_outs for e in pool]),
                "longest_burn_s": med([e.longest_burn_s for e in pool]),
                "mean_burn_s": med([e.mean_burn_s for e in pool]),
                "no_flame_share": med([e.no_flame_share for e in pool]),
                "condensing_share": med([e.condensing_share for e in pool]),
                "minutes_to_target": med(minutes) if minutes else None,
                "source": "own", "events": len(pool),
                "call_s": med([e.call_s for e in pool]),
            }
        else:
            base = {**REFERENCE_BASELINE, "source": "reference", "events": len(pool),
                    "call_s": REFERENCE_CALL_S}
        if event.kind == KIND_BUFFER and base["call_s"] > 0:
            ratio = event.call_s / base["call_s"]
            base["burns"] = round(base["burns"] * ratio, 1)
            base["cut_outs"] = round(base["cut_outs"] * ratio, 1)
            base["minutes_to_target"] = None
        return base

    def _verdict(self, event: OverlayEvent, room: str) -> tuple[str, str]:
        """The one-line verdict, and the activity line that carries it."""
        base = event.baseline
        b_cut = base["cut_outs"]
        what = "heat-up" if event.kind == KIND_HEATUP else "buffer attempt"
        cuts = _plural(event.cut_outs, "cut-out")
        if not event.judged:
            text = too_short_text(event.cut_outs, event.call_s, b_cut)
            return text, (f"{room} {what}: too short to judge: {cuts} in "
                          f"{event.call_s / 60:.0f} min of call, where {b_cut:g} were "
                          "expected without hot water, so fewer could not show; "
                          "not counted in the overlay's totals")
        if not event.overlaid:
            text = f"Alone: {cuts} (baseline {b_cut:g})"
            return text, f"{room} {what} alone: {cuts} (baseline {b_cut:g})"
        late = None
        if event.minutes_to_target is not None and base.get("minutes_to_target") is not None:
            diff = event.minutes_to_target - base["minutes_to_target"]
            if diff >= self.cfg.worse_late_min:
                late = diff
        c_now = _pct(event.condensing_share)
        c_base = _pct(base["condensing_share"])
        cond_up = event.condensing_share - base["condensing_share"] >= self.cfg.helped_condensing_pts
        helped = (event.cut_outs <= b_cut * self.cfg.helped_cut_out_frac
                  and event.cut_outs < b_cut) or (cond_up and event.cut_outs <= b_cut)
        suffix = f", landing {late:.0f} min later" if late is not None else ""
        compare = f"{cuts} vs {b_cut:g}"
        condensing = f", condensing {c_now} % vs {c_base} %"
        if event.cut_outs > b_cut:
            head, word, extra, lead = "Worse", "worse", suffix, ""
        elif helped:
            head, word, extra, lead = "Overlay helped", "overlay helped", condensing + suffix, ""
        elif late is not None:
            head, word, extra, lead = "Worse", "worse", "", f"landed {late:.0f} min later, "
        else:
            head, word, extra, lead = "No better", "no better", "", ""
        text = f"{head}: {lead}{compare}{extra}"
        alone = " expected for that call" if event.kind == KIND_BUFFER else " alone"
        where = "" if event.kind == KIND_BUFFER else " with hot water"
        line = f"{room} {what}{where}: {lead}{compare}{alone}{extra}: {word}"
        return text, line

    # -- the tally ------------------------------------------------------

    def events(self, count: int | None = None) -> list[OverlayEvent]:
        return list(self._events if count is None else self._events[-count:])

    @property
    def overlay_last(self) -> OverlayEvent | None:
        return self._events[-1] if self._events else None

    def overlay_tally(self, now: float, *, since: float | None = None) -> dict:
        """The overlay's running tally from ``since`` (everything kept when
        None): events overlaid, cut-outs and starts avoided (against the
        baselines; negative when it did worse), condensing burner minutes
        gained and the kWh estimate (a range and its middle)."""
        events = [e for e in self._events
                  if e.overlaid and e.judged and e.baseline
                  and (since is None or e.start_ts >= since)]
        cut_outs = sum(e.baseline["cut_outs"] - e.cut_outs for e in events)
        starts = sum(e.baseline["burns"] - e.burns for e in events)
        gained = sum((e.condensing_share - e.baseline["condensing_share"])
                     * e.burns * e.mean_burn_s / 60.0 for e in events)
        per_min = self.cfg.condensing_kwh_per_min * self.cfg.condensing_gain
        low = starts * self.cfg.kwh_per_start_low + gained * per_min
        high = starts * self.cfg.kwh_per_start_high + gained * per_min
        return {
            "events": len(events), "cut_outs_avoided": round(cut_outs, 1),
            "starts_avoided": round(starts, 1), "condensing_min_gained": round(gained, 1),
            "kwh_low": round(min(low, high), 2), "kwh_high": round(max(low, high), 2),
            "kwh": round((low + high) / 2.0, 2), "since": since, "estimate": True,
        }

    # ------------------------------------------------------------------
    # Hot water runs
    # ------------------------------------------------------------------

    def on_run_summary(self, summary) -> None:
        """A finished hot water run (``hotwater_judge.RunSummary``).  Its
        ``gas_kwh`` is filled now and again once the burn after the stop has
        ended (``run_gas_tail_s``); the saving against the old schedule is
        booked then."""
        if summary.stopped_ts is None or not _finite(summary.stopped_ts):
            return
        self._fill_gas(summary)
        meta = {"saving_kwh": 0.0, "done": False}
        self._runs.append((summary, meta))
        if summary.kind == KIND_BUFFER:
            self._start_buffer_event(summary)

    def _fill_gas(self, summary) -> None:
        end = summary.stopped_ts + self.cfg.run_gas_tail_s
        summary.gas_kwh = self.gas_between(summary.started_ts, end)

    def _advance_runs(self, now: float) -> None:
        for summary, meta in self._runs:
            if meta["done"] or now < summary.stopped_ts + self.cfg.run_gas_tail_s:
                continue
            self._fill_gas(summary)
            meta["done"] = True
            meta["saving_kwh"] = self._run_saving(summary)
            if meta["saving_kwh"]:
                self._day(summary.stopped_ts)["saving_kwh"] += meta["saving_kwh"]

    def _run_saving(self, summary) -> float:
        reason = getattr(summary.stop_reason, "value", summary.stop_reason)
        if reason in NO_CREDIT_REASONS or not summary.counts_as_reheat:
            return 0.0
        credit = self.hw_cfg.baseline_tail_kwh - self.hw_cfg.baseline_tail_credit_kwh
        if summary.kind in WINDOW_KINDS:
            saving = credit
            if reason == S1_REASON:
                saving += self.cfg.s1_saving_kwh
            elif reason == S2_REASON:
                saving += self.cfg.s2_saving_kwh
            return saving
        if summary.kind == FULL_CYCLE_KIND:
            return credit - self._tail_gas(summary)
        return 0.0

    def _tail_gas(self, summary) -> float:
        """The gas of a run's burns after its first (the cycling tail)."""
        end = summary.stopped_ts + self.cfg.run_gas_tail_s
        burns = [r for r in self._records
                 if r.start_ts >= summary.started_ts and r.start_ts <= end]
        return sum(r.total_gas_kwh for r in burns[1:]) * self.factor

    def runs(self) -> list[dict]:
        """The kept runs: the summary's fields plus the saving estimate."""
        out = []
        for summary, meta in self._runs:
            out.append({**summary.to_dict(), "saving_kwh": meta["saving_kwh"],
                        "done": meta["done"]})
        return out

    def _start_buffer_event(self, summary) -> None:
        calling, _hw = self._state_at(summary.started_ts)
        room = calling[0] if calling else ""
        if not room:
            recent = [(ts, r) for r, (ts, _c, _t) in self._last_room.items()
                      if summary.started_ts - 1800.0 <= ts <= summary.stopped_ts]
            room = max(recent)[1] if recent else ""
        seen = self._last_room.get(room)
        deficit = None
        if seen is not None and seen[1] is not None and seen[2] is not None:
            deficit = seen[2] - seen[1]
        self._live.append(_Live(room=room, kind=KIND_BUFFER, start_ts=summary.started_ts,
                                deficit_c=deficit, target_c=None, phase="closing",
                                mode_left_ts=summary.stopped_ts))

    # ------------------------------------------------------------------
    # Pruning and the Store
    # ------------------------------------------------------------------

    def _prune(self, now: float) -> None:
        if now - self._pruned_ts < _PRUNE_EVERY_S:
            return
        self._pruned_ts = now
        cfg = self.cfg
        cutoff = now - cfg.keep_burns_days * 86400.0
        self._records = [r for r in self._records if r.end_ts >= cutoff]
        if len(self._days) > cfg.keep_days:
            for key in sorted(self._days)[:len(self._days) - cfg.keep_days]:
                del self._days[key]
        runs_cutoff = now - cfg.keep_runs_days * 86400.0
        self._runs = [(s, m) for s, m in self._runs if s.stopped_ts >= runs_cutoff]
        calls_cutoff = now - cfg.keep_calls_h * 3600.0
        keep = [c for c in self._calls if c[0] >= calls_cutoff]
        older = [c for c in self._calls if c[0] < calls_cutoff]
        if older and (not keep or keep[0][0] > calls_cutoff):
            keep.insert(0, (calls_cutoff, older[-1][1], older[-1][2]))
        self._calls = keep
        self._call_times = [c[0] for c in keep]
        self._pipes = [p for p in self._pipes if p[0] >= now - 600.0]
        self.gas.prune(now, cfg.keep_ledger_days)

    def to_store(self) -> dict:
        """The Store's data (JSON-safe).  The model's own gas is kept, never
        scaled; an open burn rides along and is closed at its last report
        when it is taken back."""
        return {
            "records": [r.to_dict() for r in self._records],
            "open": self._open.to_dict() if self._open is not None else None,
            "days": {k: {**v, "burn_s": {a: round(b, 2) for a, b in v["burn_s"].items()},
                         "gas": {a: round(b, 5) for a, b in v["gas"].items()},
                         "degree_days": round(v["degree_days"], 5),
                         "saving_kwh": round(v["saving_kwh"], 4)}
                     for k, v in self._days.items()},
            "events": [e.to_dict() for e in self._events],
            "live": [e.to_dict() for e in self._live],
            "runs": [{**s.to_dict(), "saving_kwh": m["saving_kwh"], "done": m["done"]}
                     for s, m in self._runs],
            "meter": self.gas.to_dict(),
            "calls": [[ts, list(rooms), hw] for ts, rooms, hw in self._calls],
        }

    @classmethod
    def from_store(cls, data: object, obs_cfg: BoilerObserverConfig, gas_cfg: GasModelConfig,
                   hw_cfg: HotWaterConfig, tz: tzinfo, cfg: BoilerStatsConfig | None = None,
                   *, now: float | None = None) -> BoilerStats:
        """Take the Store's data back.  A section that cannot be read starts
        afresh, with a line (``take_lines``); the rest is kept.  Times from
        the future are not taken back."""
        stats = cls(obs_cfg, gas_cfg, hw_cfg, tz, cfg)
        if not isinstance(data, dict):
            if data not in (None, {}):
                stats._lines.append("Boiler statistics: the saved data could not be read, "
                                    "starting afresh")
            return stats

        def section(name: str, load) -> None:
            if name not in data:
                return
            try:
                load(data[name])
            except Exception:  # noqa: BLE001 - any malformed section starts afresh
                stats._lines.append(f"Boiler statistics: the saved {name} could not be read, "
                                    "starting it afresh")

        def load_records(raw: list) -> None:
            stats._records = sorted((BurnRecord.from_dict(r) for r in raw),
                                    key=lambda r: r.start_ts)

        def load_days(raw: dict) -> None:
            days = {}
            for key, value in raw.items():
                datetime.fromisoformat(str(key))
                day = _new_day()
                day["starts"] = int(value["starts"])
                day["cut_outs"] = int(value["cut_outs"])
                day["longest_burn_s"] = _num(value["longest_burn_s"])
                day["degree_days"] = _num(value["degree_days"])
                day["saving_kwh"] = _num(value.get("saving_kwh", 0.0))
                for name in ("burn_s", "gas"):
                    for k in BURN_KEYS:
                        day[name][k] = _num(value[name].get(k, 0.0))
                days[str(key)] = day
            stats._days = days

        def load_events(raw: list) -> None:
            stats._events = [OverlayEvent.from_dict(e) for e in raw]

        def load_live(raw: list) -> None:
            stats._live = [_Live.from_dict(e) for e in raw]

        def load_runs(raw: list) -> None:
            runs = []
            for item in raw:
                summary = _SavedRun.from_dict(item)
                runs.append((summary, {"saving_kwh": _num(item.get("saving_kwh", 0.0)),
                                       "done": bool(item.get("done", True))}))
            stats._runs = runs

        def load_meter(raw: dict) -> None:
            stats.gas = GasModel.from_dict(raw, gas_cfg)

        def load_calls(raw: list) -> None:
            calls = [(_num(ts), tuple(str(r) for r in rooms), bool(hw)) for ts, rooms, hw in raw]
            stats._calls = sorted(calls, key=lambda c: c[0])
            stats._call_times = [c[0] for c in stats._calls]

        section("records", load_records)
        section("days", load_days)
        section("events", load_events)
        section("live", load_live)
        section("runs", load_runs)
        section("meter", load_meter)
        section("calls", load_calls)
        if data.get("open") is not None:
            try:
                burn = _OpenBurn.from_dict(data["open"])
                stats._open = burn
                stats._close_burn(burn.cursor, None, ENDED_BY_UNKNOWN)
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                stats._open = None
                stats._lines.append("Boiler statistics: the burn that was lit when it stopped "
                                    "could not be read")
        if now is not None and _finite(now):
            stats._drop_future(now)
        return stats

    def _drop_future(self, now: float) -> None:
        self._records = [r for r in self._records if r.start_ts <= now]
        for rec in self._records:
            rec.end_ts = min(rec.end_ts, now)
        self._events = [e for e in self._events if e.start_ts <= now]
        self._live = [e for e in self._live if e.start_ts <= now]
        self._calls = [c for c in self._calls if c[0] <= now]
        self._call_times = [c[0] for c in self._calls]
        self._runs = [(s, m) for s, m in self._runs if s.started_ts <= now]


class _SavedRun:
    """A hot water run taken back from the Store (``RunSummary``'s fields,
    read by ``on_run_summary`` and ``runs``)."""

    def __init__(self, data: dict) -> None:
        self.kind = str(data["kind"])
        self.started_ts = _num(data["started_ts"])
        self.stopped_ts = _opt(data.get("stopped_ts"))
        self.stop_reason = data.get("stop_reason")
        self.first_burn_s = _opt(data.get("first_burn_s"))
        self.heavy = bool(data.get("heavy", False))
        stored = data.get("stored_kwh")
        self.stored_kwh = None if stored is None else (_num(stored[0]), _num(stored[1]))
        self.store_estimate_c = _opt(data.get("store_estimate_c"))
        self.gas_kwh = _num(data.get("gas_kwh", 0.0))
        self.counts_as_reheat = bool(data.get("counts_as_reheat", False))
        outcome = data.get("outcome")
        self.outcome = outcome if isinstance(outcome, str) else None
        if self.stopped_ts is None:
            raise ValueError("a saved run has stopped")

    @classmethod
    def from_dict(cls, data: dict) -> _SavedRun:
        return cls(data)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "started_ts": self.started_ts,
                "stopped_ts": self.stopped_ts, "stop_reason": self.stop_reason,
                "first_burn_s": self.first_burn_s, "heavy": self.heavy,
                "stored_kwh": list(self.stored_kwh) if self.stored_kwh else None,
                "store_estimate_c": self.store_estimate_c, "gas_kwh": self.gas_kwh,
                "counts_as_reheat": self.counts_as_reheat,
                **({"outcome": self.outcome} if self.outcome is not None else {})}
