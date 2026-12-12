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
attempt.  Room names (``on_room``'s ``room``) must be the names
``zones_calling`` uses; a buffer attempt belongs to the room that called
longest while it ran (2.28.5).

Since 2.28.5 an overlaid event is compared from the moment hot water came
on (``from_ts``), against what the room would have done alone in the call
time it had from then (:func:`compare`): a :class:`Profile` (a first burn,
then cycling) scaled to that call, entered where the room was when hot
water came on (still in its first burn, or cycling since its first
cut-out).  The profile is the 5 Dec 2026 06:00 living room heat-up (a first
burn of 29 min to its cut-out, then 9 cut-outs and 10 relights in 54 min of
call), or the room's own when it has three stand-alone heat-ups that
cycled.  It is never extrapolated past its own call.  Until 2.28.5 a
heat-up was set against the reference's whole-heat-up figures whatever its
length (6 Dec 2026 18:35, a 24-min Boost: "1 cut-out vs 10 alone").  An
event whose baseline expects under one cut-out is "Too short to judge"
(:func:`comparable`).  Helped needs at least one whole cut-out fewer than
expected (and at most half of them); the condensing share is shown, never
judged.  The overlay's tally counts a buffer attempt that falls inside an
overlaid heat-up of its room once, with the heat-up.

The old-schedule saving
-----------------------
Against Tado's three 75-min windows a day, every scheduled run (anchor,
early or joined) that counts as a reheat earns ``window_saving_kwh`` (0.83
kWh, between 0.33 and 1.33: 2.5 kWh a day, 1-4, the money analysis of
7 Dec 2026, project doc ``claude/hot-water-control-money-verdict-2026-12-07.md``).
The weekly full cycle, and every other run, claims nothing.  The three
windows a day are earned run by run, so a day without runs (off,
vacation) claims nothing.  No run, day or week is ever negative.  It is
an estimate, not a measurement: the sensor carries its range.

Store
-----
:meth:`BoilerStats.to_store` / :meth:`BoilerStats.from_store` are the
``roomstat.boiler_stats`` Store's data (``STORE_VERSION`` 1,
``STORE_MINOR_VERSION`` 4; :func:`migrate_store` is its migrate function).
Nothing in it is large per recorded attribute: it is Store data only.
"""
from __future__ import annotations

import math
import statistics
from bisect import bisect_right
from dataclasses import dataclass, field, replace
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
STORE_MINOR_VERSION = 4

# The regulator's mode names (regulation.MODE_HEAT / MODE_COAST).
MODE_HEAT = "heat"
MODE_COAST = "coast"

ENDED_BY_UNKNOWN = "unknown"

KIND_HEATUP = "heatup"
KIND_BUFFER = "buffer"

# 5 Dec 2026, 06:00 living room heat-up with nothing else calling (deficit
# 1.93 °C): the reference until a room has profiles of its own.
REFERENCE_BASELINE = {"burns": 11, "cut_outs": 10, "longest_burn_s": 1740, "mean_burn_s": 312,
                      "no_flame_share": 27 / 83, "condensing_share": 0.20,
                      "minutes_to_target": 133}
# Its call time (06:00:31-07:23:50).
REFERENCE_CALL_S = 83 * 60.0

# The run kinds that earn a window against the old schedule.
WINDOW_KINDS = ("anchor", "early", "join")
# A run that ended for these reasons put no heat in the cylinder the old
# schedule would have: no window credit.  (A run stopped by hand, 2.28.7, is
# no reheat anyway; listed so that its reason alone says so.)
NO_CREDIT_REASONS = ("no_flame", "command_failed", "watchdog", "sensors_stale",
                     "mode_off", "vacation", "stopped_by_hand")
# A saved run from before 2.28.10 does not say whether it was the weekly full
# cycle (``run_was_full_cycle``): one that ended as a full cycle, or ran
# longer than an ordinary run can (the 75-min cap, plus 5 min for the
# commands), is taken as one.  Conservative: a run that only looks that long
# (a restart past its timer ends it at the restart time) loses its window
# credit, never gains one.
FULL_CYCLE_REASONS = ("full_cycle_done", "full_cycle_cap")
FULL_CYCLE_INFER_MIN_S = HotWaterConfig().run_cap_s + 300.0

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
    present).  ``hw_saving_kwh`` is the estimate against the old schedule,
    between ``hw_saving_low_kwh`` and ``hw_saving_high_kwh``.
    """

    day: str
    starts: int = 0
    cut_outs: int = 0
    longest_burn_s: float = 0.0
    burn_s: dict[str, float] = field(default_factory=lambda: dict.fromkeys(BURN_KEYS, 0.0))
    gas_kwh: dict[Load, float] = field(default_factory=lambda: dict.fromkeys(LOADS, 0.0))
    degree_days: float = 0.0
    hw_saving_kwh: float = 0.0
    hw_saving_low_kwh: float = 0.0
    hw_saving_high_kwh: float = 0.0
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
    capped at 240 (None when the room's readings never came); shown, not
    judged.  ``burns`` .. ``condensing_share`` are the whole event's.
    ``compared`` (2.28.5; None in older saves, which then read as the whole
    event): what was compared, from ``from_ts`` (hot water on; the event's
    start for a buffer attempt or an event alone) to the end: ``call_s``,
    ``cut_outs``, ``burns`` (flames lit from then), ``no_flame_s``.
    ``baseline`` is what the room alone was expected to do over the same
    call (``cut_outs``, ``burns``, ``no_flame_share``, the profile's
    ``condensing_share``, ``source``, ``events``, ``call_s``, ``from_ts``,
    ``cycling``).  ``gas_kwh`` is the model's gas, scaled by the meter's
    factor when the event closed.  ``judged``: the verdict compares it with
    its baseline (False: "Too short to judge", :func:`comparable`; left out
    of the overlay's tally).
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
    compared: dict | None = None

    @property
    def no_flame_share(self) -> float:
        return self.no_flame_s / self.call_s if self.call_s > 0 else 0.0

    @property
    def compared_cut_outs(self) -> float:
        return float(self.compared["cut_outs"]) if self.compared else float(self.cut_outs)

    @property
    def compared_burns(self) -> float:
        return float(self.compared["burns"]) if self.compared else float(self.burns)

    @property
    def compared_call_s(self) -> float:
        return float(self.compared["call_s"]) if self.compared else self.call_s

    def to_dict(self) -> dict:
        out = {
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
        if self.compared is not None:
            out["compared"] = dict(self.compared)
        return out

    @classmethod
    def from_dict(cls, data: dict) -> OverlayEvent:
        baseline = data.get("baseline")
        if not isinstance(baseline, dict):
            raise ValueError("baseline")
        compared = data.get("compared")
        if compared is not None:
            compared = {"from_ts": _num(compared["from_ts"]),
                        "call_s": _num(compared["call_s"]),
                        "cut_outs": int(_num(compared["cut_outs"])),
                        "burns": int(_num(compared["burns"])),
                        "no_flame_s": _num(compared["no_flame_s"])}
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
            verdict=str(data["verdict"]), judged=_judged(data), compared=compared)


# ----------------------------------------------------------------------
# The baseline: what the room alone would have done (2.28.5)
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    """A stand-alone heat-up, as a first burn and then cycling.

    ``first_burn_s``: the call time to the first cut-out; then
    ``cycling_s`` of call with ``cut_outs`` cut-outs, ``starts`` relights
    and ``no_flame_s`` of call with no flame, spread evenly over it.  The
    expected figures over a stretch of call are the differences of the
    cumulative ones (``*_by``) at its two ends, in the profile's own time;
    past ``first_burn_s + cycling_s`` nothing more is expected: the profile
    is not extrapolated past what it saw.
    """

    first_burn_s: float
    cycling_s: float
    cut_outs: float
    starts: float
    no_flame_s: float
    condensing_share: float
    mean_burn_s: float
    source: str = "reference"
    events: int = 0

    def _cycled(self, t: float) -> float:
        if self.cycling_s <= 0:
            return 0.0
        return min(max(t - self.first_burn_s, 0.0), self.cycling_s) / self.cycling_s

    def cut_outs_by(self, t: float) -> float:
        if t < self.first_burn_s:
            return 0.0
        return 1.0 + self.cut_outs * self._cycled(t)

    def starts_by(self, t: float) -> float:
        if t <= 0:
            return 0.0
        return 1.0 + self.starts * self._cycled(t)

    def no_flame_by(self, t: float) -> float:
        return self.no_flame_s * self._cycled(t)


# The 5 Dec 2026 06:00 living room heat-up as a profile: a first burn of 29
# min (06:01-06:30:51) to its cut-out, then 9 cut-outs and 10 relights in the
# remaining 54 min of call, with 27 min of it without a flame.
REFERENCE_PROFILE = Profile(
    first_burn_s=float(REFERENCE_BASELINE["longest_burn_s"]),
    cycling_s=REFERENCE_CALL_S - float(REFERENCE_BASELINE["longest_burn_s"]),
    cut_outs=float(REFERENCE_BASELINE["cut_outs"]) - 1.0,
    starts=float(REFERENCE_BASELINE["burns"]) - 1.0,
    no_flame_s=REFERENCE_BASELINE["no_flame_share"] * REFERENCE_CALL_S,
    condensing_share=REFERENCE_BASELINE["condensing_share"],
    mean_burn_s=float(REFERENCE_BASELINE["mean_burn_s"]))


def own_profile(room: str, kind: str, deficit_c: float | None, prior: list[OverlayEvent],
                cfg: BoilerStatsConfig) -> Profile:
    """The room's own profile, from its last ``baseline_events`` stand-alone
    heat-ups that cycled (two cut-outs or more: one that never cut out says
    nothing about cycling; every stand-alone heat-up stored by 7 Dec 2026
    was 1-20 min with none), of a similar deficit for a heat-up; needs
    ``baseline_min_events`` of them, else the reference."""
    pool = [e for e in prior if e.room == room and e.kind == KIND_HEATUP and not e.overlaid
            and e.cut_outs >= 2 and e.call_s > e.longest_burn_s > 0]
    if kind == KIND_HEATUP and deficit_c is not None:
        pool = [e for e in pool if e.deficit_c is not None
                and abs(e.deficit_c - deficit_c) <= cfg.baseline_deficit_tol_c]
    pool = pool[-cfg.baseline_events:]
    if len(pool) < cfg.baseline_min_events:
        return replace(REFERENCE_PROFILE, events=len(pool))

    def med(values: list[float]) -> float:
        return float(statistics.median(values))

    return Profile(
        first_burn_s=med([e.longest_burn_s for e in pool]),
        cycling_s=med([e.call_s - e.longest_burn_s for e in pool]),
        cut_outs=med([e.cut_outs - 1.0 for e in pool]),
        starts=med([e.burns - 1.0 for e in pool]),
        no_flame_s=med([e.no_flame_s for e in pool]),
        condensing_share=med([e.condensing_share for e in pool]),
        mean_burn_s=med([e.mean_burn_s for e in pool]), source="own", events=len(pool))


def call_spans(calls: list[tuple[float, tuple[str, ...], bool]], start_ts: float,
               end_ts: float, room: str | None = None,
               hot_water: bool = False) -> list[tuple[float, float]]:
    """The stretches of [start, end] when ``room`` was calling (or hot water
    was on), from a call log of (time, rooms calling, hot water on)."""
    out: list[tuple[float, float]] = []
    if end_ts <= start_ts:
        return out
    times = [c[0] for c in calls]
    i = bisect_right(times, start_ts) - 1
    t = start_ts
    while t < end_ts:
        if i < 0:
            calling, hw = (), False
        else:
            calling, hw = calls[i][1], calls[i][2]
        nxt = times[i + 1] if i + 1 < len(times) else math.inf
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


def _span_s(spans: list[tuple[float, float]], lo: float, hi: float) -> float:
    return sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in spans)


@dataclass(frozen=True)
class Comparison:
    """An event set against its profile from ``from_ts``: the actual figures
    and the expected ones over the same call."""

    from_ts: float
    call_s: float
    cut_outs: int
    burns: int
    no_flame_s: float
    expected_cut_outs: float
    expected_burns: float
    expected_no_flame_s: float
    cycling: bool

    def compared(self) -> dict:
        return {"from_ts": self.from_ts, "call_s": round(self.call_s, 1),
                "cut_outs": self.cut_outs, "burns": self.burns,
                "no_flame_s": round(self.no_flame_s, 1)}


def compare(kind: str, start_ts: float, end_ts: float, from_ts: float,
            burns: list[BurnRecord], spans: list[tuple[float, float]], profile: Profile,
            lead_s: float) -> Comparison:
    """What the event did from ``from_ts`` and what the room alone would
    have done in the same call.

    ``spans``: the room's call over [start, end].  Where the room was in the
    profile at ``from_ts``: a heat-up whose room had a cut-out before then is
    cycling, entered at its first cut-out (the profile's ``first_burn_s``,
    whatever the room's own first burn was); one without is still in its
    first burn, at the call it had had.  A buffer attempt starts at a calling
    room's cut-out, so a room calling when it starts is cycling; one that
    began to call later starts its own first burn.  Counted from
    ``from_ts``: cut-outs of burns that end after it, flames lit at or after
    it (a burn joined under way is not a start of hot water's), the call
    without a flame.  An event compared from its start (alone, or hot water
    on from within ``lead_s`` of it before any cut-out) counts all its burns.
    """
    call_all = _span_s(spans, start_ts, end_ts)
    call_before = _span_s(spans, start_ts, from_ts)
    cut_before = [r for r in burns if r.ended_by == ENDED_BY_CUT_OUT and r.end_ts <= from_ts]
    if kind == KIND_BUFFER:
        cycling = any(a <= start_ts + 1.0 < b for a, b in spans)
        shift = profile.first_burn_s if cycling else 0.0
    elif cut_before:
        cycling = True
        first = min(r.end_ts for r in cut_before)
        shift = profile.first_burn_s - _span_s(spans, start_ts, first)
    else:
        cycling = False
        shift = 0.0
    lo, hi = call_before + shift, call_all + shift
    from_start = not cycling and call_before <= lead_s
    if from_start:
        mine = burns
        cut_outs = sum(1 for r in burns if r.ended_by == ENDED_BY_CUT_OUT)
        lo = 0.0 if kind != KIND_BUFFER else lo
        counted_from = start_ts
    else:
        mine = [r for r in burns if r.start_ts >= from_ts]
        cut_outs = sum(1 for r in burns
                       if r.ended_by == ENDED_BY_CUT_OUT and r.end_ts > from_ts)
        counted_from = from_ts
    lit = 0.0
    for rec in burns:
        for a, b in spans:
            lit += max(0.0, min(b, rec.end_ts) - max(a, rec.start_ts, counted_from))
    call = call_all - (0.0 if from_start else call_before)
    return Comparison(
        from_ts=counted_from, call_s=call, cut_outs=cut_outs, burns=len(mine),
        no_flame_s=max(0.0, call - lit),
        expected_cut_outs=profile.cut_outs_by(hi) - profile.cut_outs_by(lo),
        expected_burns=profile.starts_by(hi) - profile.starts_by(lo),
        expected_no_flame_s=profile.no_flame_by(hi) - profile.no_flame_by(lo),
        cycling=cycling)


def baseline_of(comp: Comparison, profile: Profile) -> dict:
    """The event's baseline: the expected figures, to 0.1 as shown."""
    return {
        "burns": round(comp.expected_burns, 1), "cut_outs": round(comp.expected_cut_outs, 1),
        "longest_burn_s": profile.first_burn_s, "mean_burn_s": profile.mean_burn_s,
        "no_flame_share": (comp.expected_no_flame_s / comp.call_s) if comp.call_s > 0 else 0.0,
        "condensing_share": profile.condensing_share, "minutes_to_target": None,
        "source": profile.source, "events": profile.events, "call_s": round(comp.call_s, 1),
        "from_ts": comp.from_ts, "cycling": comp.cycling,
    }


# The fewest cut-outs an overlaid event's baseline must expect over its call
# before "fewer" can show (2.28.3 for buffer attempts, 2.28.5 for heat-ups).
MIN_EXPECTED_CUT_OUTS = 1.0
TOO_SHORT = "Too short to judge"


def comparable(call_s: float, baseline: dict, cfg: BoilerStatsConfig) -> bool:
    """Whether an overlaid event's verdict can compare it with its baseline:
    ``buffer_min_call_s`` of call from hot water on, and a baseline that
    expects at least one cut-out (``MIN_EXPECTED_CUT_OUTS``, against the
    figure as shown, to 0.1) in it.  With less, a call with no cut-out is
    what the room would have done alone, and "fewer" cannot show.  6 Dec
    2026, 11:42: hot water joined the living room's call of 2.6 min, the
    room 0.01 °C under its target; 0 cut-outs against 0.3 read "Overlay
    helped" (2.28.3).  6 Dec 18:35: the second bedroom's 24-min Boost read
    "1 cut-out vs 10 alone" (2.28.5: from hot water on, 6.2 min of call
    cycling, 1.0 expected).  With the reference, a room already cycling
    needs 343 s (5.7 min: 0.95, shown as 1.0) of call."""
    if not _finite(call_s) or call_s < cfg.buffer_min_call_s:
        return False
    expected = baseline.get("cut_outs") if isinstance(baseline, dict) else None
    return _finite(expected) and round(expected, 1) >= MIN_EXPECTED_CUT_OUTS


def _minutes(call_s: float) -> str:
    return f"{max(1.0, call_s / 60.0):.0f} min"


def too_short_text(cut_outs: float, call_s: float, expected: float, room: str = "x") -> str:
    """The verdict of an overlaid event that cannot be compared, in plain
    words: never "0 min of call" or "0 expected" (7 Dec 2026, 00:13: "0
    cut-outs in 0 min of call, 0 expected" for a room whose call ended a
    second after hot water came on)."""
    if not _finite(call_s) or call_s < 1.0:
        why = "no room called" if not room else "the room did not call"
        return f"{TOO_SHORT}: {why} while hot water was on"
    if call_s < 60.0:
        return f"{TOO_SHORT}: the room's call ended within a minute"
    cuts = _plural(cut_outs, "cut-out")
    if not _finite(expected) or round(expected, 1) <= 0.0:
        return (f"{TOO_SHORT}: {cuts} in {_minutes(call_s)} of call, too short for a "
                "cut-out without hot water")
    return (f"{TOO_SHORT}: {cuts} in {_minutes(call_s)} of call, under one cut-out "
            f"expected without hot water ({expected:.1f})")


def _judged(data: dict) -> bool:
    """A saved event's ``judged``: a save from before 2.28.3 has none, and
    its verdict says (a "Too short" one was never judged); ``migrate_store``
    re-judges such saves first."""
    judged = data.get("judged")
    if isinstance(judged, bool):
        return judged
    return not str(data.get("verdict", "")).startswith(TOO_SHORT)


def _condensing_words(event: OverlayEvent) -> str:
    """The condensing share beside the reference's: shown, never judged.  A
    heat-up's own share against a 133-min cycling heat-up's 20 % says little
    either way (short heat-ups alone condense 67-100 %), and a lower share
    is said to be lower (7 Dec 2026 06:00: 17 % against 20 % read
    "Overlay helped")."""
    now = _pct(event.condensing_share)
    base = _pct(event.baseline.get("condensing_share", 0.0))
    rel = (f"lower than {base} %" if now < base else f"higher than {base} %" if now > base
           else f"the same as {base} %")
    return f"; condensing {now} %, {rel} (not judged)"


def verdict(event: OverlayEvent, cfg: BoilerStatsConfig) -> tuple[str, str]:
    """The one-line verdict and the activity line that carries it.  The
    event's ``baseline``, ``compared`` and ``judged`` are set."""
    room = event.room or "No room"
    what = "heat-up" if event.kind == KIND_HEATUP else "buffer attempt"
    expected = float(event.baseline.get("cut_outs") or 0.0)
    actual = event.compared_cut_outs
    call_s = event.compared_call_s
    cuts = _plural(actual, "cut-out")
    if not event.overlaid:
        if call_s < 60.0:
            exp = "the call ended within a minute"
        elif round(expected, 1) <= 0.0:
            exp = f"none expected in {_minutes(call_s)} of call"
        else:
            exp = f"{expected:.1f} expected"
        text = f"Alone: {cuts} ({exp})"
        return text, f"{room} {what} alone: {cuts} ({exp})"
    if not event.judged:
        text = too_short_text(actual, call_s, expected, event.room)
        why = text[len(TOO_SHORT) + 2:]
        return text, (f"{room} {what}: too short to judge: {why}, so fewer could not "
                      "show; not counted in the overlay's totals")
    fewer = round(expected, 1) - actual
    if fewer >= cfg.verdict_min_cut_outs and actual <= expected * cfg.helped_cut_out_frac:
        head, word = "Overlay helped", "overlay helped"
    elif -fewer >= cfg.verdict_min_cut_outs:
        head, word = "Worse", "worse"
    else:
        head, word = "No better", "no better"
    cond = _condensing_words(event)
    text = f"{head}: {cuts} vs {expected:.1f} expected{cond}"
    since = "" if event.kind == KIND_BUFFER else " from hot water on"
    line = (f"{room} {what} with hot water: {cuts}{since} against {expected:.1f} expected "
            f"without it in {_minutes(call_s)} of call{cond}: {word}")
    return text, line


def judge(event: OverlayEvent, burns: list[BurnRecord], spans: list[tuple[float, float]],
          prior: list[OverlayEvent], cfg: BoilerStatsConfig) -> tuple[str, str]:
    """Set an event's baseline, comparison, ``judged`` and verdict (from its
    burns and its room's call over [start, end]); returns the verdict and
    its activity line."""
    profile = own_profile(event.room, event.kind, event.deficit_c, prior, cfg)
    from_ts = event.start_ts
    if event.kind == KIND_HEATUP and event.overlaid and event.overlay_start_ts is not None:
        from_ts = max(event.start_ts, event.overlay_start_ts)
    comp = compare(event.kind, event.start_ts, event.end_ts, from_ts, burns, spans, profile,
                   cfg.burn_lead_s)
    event.compared = comp.compared()
    event.baseline = baseline_of(comp, profile)
    event.judged = event.overlaid and comparable(comp.call_s, event.baseline, cfg)
    event.verdict, line = verdict(event, cfg)
    return event.verdict, line


def counted_events(events: list[OverlayEvent]) -> list[OverlayEvent]:
    """The overlaid, judged events the tally counts: a buffer attempt that
    starts inside an overlaid, judged heat-up of its room is that heat-up's
    overlay, compared over the same call, and is counted once, with it."""
    heatups = [e for e in events if e.kind == KIND_HEATUP and e.overlaid and e.judged]
    out = []
    for e in events:
        if not (e.overlaid and e.judged and e.baseline):
            continue
        if e.kind == KIND_BUFFER and any(h.room == e.room and h.start_ts <= e.start_ts <= h.end_ts
                                         for h in heatups):
            continue
        out.append(e)
    return out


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


def _opt_finite_or_none(value: object) -> float | None:
    """A finite number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if _finite(value) else None


def run_was_full_cycle(run: object) -> bool:
    """Whether a saved run (a dict, or an object with the same fields) was
    the weekly full cycle: its own ``full_cycle`` flag when it has one (a
    real bool, saved since 2.28.10), else inferred (``FULL_CYCLE_REASONS``,
    ``FULL_CYCLE_INFER_MIN_S``).  Never raises: what cannot be read is no
    full cycle."""
    def field(name: str) -> object:
        return run.get(name) if isinstance(run, dict) else getattr(run, name, None)
    try:
        flag = field("full_cycle")
        if isinstance(flag, bool):
            return flag
        reason = field("stop_reason")
        reason = getattr(reason, "value", reason)
        if reason in FULL_CYCLE_REASONS:
            return True
        started, stopped = field("started_ts"), field("stopped_ts")
        if (isinstance(started, (int, float)) and isinstance(stopped, (int, float))
                and not isinstance(started, bool) and not isinstance(stopped, bool)
                and _finite(started) and _finite(stopped)):
            return stopped - started > FULL_CYCLE_INFER_MIN_S
    except Exception:  # noqa: BLE001 - not readable: no full cycle
        return False
    return False


def run_saving(kind: str, reason: object, counts_as_reheat: bool,
               cfg: BoilerStatsConfig, *, full_cycle: bool = False) -> tuple[float, float, float]:
    """A finished run's saving against the old schedule: (central, low,
    high), never negative.  A window kind (anchor, early, join) that counts
    as a reheat earns one window's ``window_saving_*``; anything else,
    the weekly full cycle included, nothing.  ``full_cycle``: the run was
    the weekly full cycle, whatever kind it started as (2.28.10: until then
    a full cycle that started as an anchor, early or join run earned the
    window; 12 Dec 2026, the 06:15 join run).

    The full cycle claims no saving (2.28.5 review, MINOR 1): it is extra
    heat on purpose, for hygiene, and the window figure is already net of a
    Tado window's cycling tail, so charging the full cycle its own tail as
    well (until then: the window less its tail, 0.83 - 3 = -2.2 kWh on a
    Sunday) counted that cycling twice and made a day's saving negative."""
    reason = getattr(reason, "value", reason)
    if (full_cycle or reason in NO_CREDIT_REASONS or not counts_as_reheat
            or kind not in WINDOW_KINDS):
        return 0.0, 0.0, 0.0
    return cfg.window_saving_kwh, cfg.window_saving_low_kwh, cfg.window_saving_high_kwh


# Set by ``migrate_store`` for ``BoilerStats.from_store``: the days' savings
# are to be summed again from the re-based runs (a day is a local date, and
# the migrate function has no time zone).
SAVING_FROM_RUNS_KEY = "saving_days_from_runs"


def migrate_store(old_major: int, old_minor: int, data: dict) -> dict:
    """The Store's migrate function: older data to ``STORE_VERSION`` /
    ``STORE_MINOR_VERSION``.

    1.0 kept no saving estimate (the figure was worked out on read): 1.1
    keeps ``saving_kwh`` per day and per run, ``done`` per run.  1.2 (2.28.3)
    kept ``judged`` per overlay event.  1.3 (2.28.5): every saved overlay
    event is judged again under 2.28.5's rules (:func:`rejudge_saved`), from
    the saved burn records and call log; each finished run's saving is
    worked out again with the new window figures (:func:`run_saving`), with
    its range (``saving_low_kwh``, ``saving_high_kwh``), and the days'
    savings are summed again from the runs when the statistics are loaded
    (``SAVING_FROM_RUNS_KEY``).  Burn records gained ``out_ts`` in 1.2
    (None in older saves).  1.4 (2.28.10): every finished run's saving is
    worked out again with the full cycle claiming nothing whatever kind it
    started as (:func:`run_was_full_cycle` infers it for a run saved before),
    and the days' savings summed again from the runs.  A newer minor version
    (a downgrade) is passed
    through: its extra keys are ignored.  A newer major version cannot be
    read (``ValueError``: the Store then starts the statistics afresh).
    """
    if old_major != STORE_VERSION:
        raise ValueError(f"unknown Store version {old_major}.{old_minor}")
    data = dict(data) if isinstance(data, dict) else {}
    cfg = BoilerStatsConfig()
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
    if old_minor < 3:
        # Each step is contained (2.28.5 review, MINOR 2): an exception here
        # would make the Store start the whole statistics afresh (the days,
        # the totals, the meter readings and calibration, the call log).
        # What cannot be judged or re-based again is kept as it was saved.
        events = data.get("events")
        if isinstance(events, list):
            try:
                data["events"] = rejudge_saved(events, data.get("records"), data.get("calls"),
                                               cfg)
            except Exception:  # noqa: BLE001 - the events stay as saved
                data["events"] = events
    if old_minor < 4:
        # 1.3's re-base (2.28.5's figures) and 1.4's (the full cycle claims
        # nothing) are one: each run contained, the days summed again on load.
        runs = data.get("runs")
        if isinstance(runs, list):
            data["runs"] = [_rebase_run(r, old_minor, cfg) for r in runs]
            data[SAVING_FROM_RUNS_KEY] = True
    return data


def _rebase_run(run: object, old_minor: int, cfg: BoilerStatsConfig) -> object:
    """A saved run's saving with 2.28.5's figures, the full cycle earning
    nothing (2.28.10, :func:`run_was_full_cycle`).  A run not yet booked
    (``done`` False) is booked when the statistics carry on; one from a 1.0
    save was never booked (0, as the 1.1 migration left it).  One that
    cannot be read is returned untouched (the loader drops it)."""
    if not isinstance(run, dict):
        return run
    try:
        old = max(0.0, _num(run.get("saving_kwh", 0.0)))
        done = bool(run.get("done", True))
        kind = str(run["kind"])
        out = dict(run)
        if not done or old_minor < 1:
            value = 0.0 if not done else old
            out.update({"saving_kwh": value, "saving_low_kwh": value, "saving_high_kwh": value})
            return out
        central, low, high = run_saving(kind, run.get("stop_reason"),
                                        bool(run.get("counts_as_reheat", False)), cfg,
                                        full_cycle=run_was_full_cycle(run))
        out.update({"saving_kwh": round(central, 4), "saving_low_kwh": round(low, 4),
                    "saving_high_kwh": round(high, 4)})
        return out
    except Exception:  # noqa: BLE001 - a run that cannot be re-based stays as saved
        return run


def _parse_calls(raw: object) -> list[tuple[float, tuple[str, ...], bool]]:
    calls = []
    if isinstance(raw, list):
        for item in raw:
            try:
                ts, rooms, hw = item
                calls.append((_num(ts), tuple(str(r) for r in rooms), bool(hw)))
            except Exception:  # noqa: BLE001 - an entry that is not one
                continue
    return sorted(calls, key=lambda c: c[0])


def rejudge_saved(events: list, records: object, calls: object,
                  cfg: BoilerStatsConfig) -> list:
    """Saved overlay events (any 1.x save) judged under 2.28.5's rules, in
    order (a room's own profile is made from the events before it).

    The burns are the saved burn records (kept 7 days) that the event held;
    where they do not add up to the event's own count, the event is set
    against its profile with its own figures from its start.  The room's
    call is the saved call log (kept 48 h) where it reaches back to the
    event's start: a buffer attempt then goes to the room that called
    longest while it ran.  Older events have no call log: a heat-up's call
    before hot water came on is taken as all the time before it (the room is
    in heat from the event's start), the rest of its call as what remains, or
    as the call of a buffer attempt of its room that started with the hot
    water (that buffer attempt's call is the room's call from then); a
    buffer attempt keeps its room and is taken as calling from its start.
    Anything that is not a readable event is passed through untouched (the
    Store's loader drops what it cannot read)."""
    recs: list[BurnRecord] = []
    if isinstance(records, list):
        for raw in records:
            try:
                recs.append(BurnRecord.from_dict(raw))
            except Exception:  # noqa: BLE001 - a record that cannot be read
                continue
    recs.sort(key=lambda r: r.start_ts)
    log = _parse_calls(calls)
    known: list[OverlayEvent] = []
    for raw in events:
        event = _read_event(raw)
        if event is not None:
            known.append(event)
    out: list = []
    prior: list[OverlayEvent] = []
    for raw in events:
        # Each event on its own (2.28.5 review, MINOR 2): one that cannot be
        # read or judged is kept as it was saved, and the others are judged.
        event = _read_event(raw)
        if event is None:
            out.append(raw)
            continue
        try:
            _rejudge(event, recs, log, known, prior, cfg)
            judged = event.to_dict()
        except Exception:  # noqa: BLE001 - kept as saved
            out.append(raw)
            continue
        prior.append(event)
        out.append(judged)
    return out


def _read_event(raw: object) -> OverlayEvent | None:
    """A saved event, or None when it is not one (any exception: a value out
    of range, ``int(inf)``, a wrong type)."""
    if not isinstance(raw, dict):
        return None
    try:
        return OverlayEvent.from_dict(raw)
    except Exception:  # noqa: BLE001 - not a readable event
        return None


def _rejudge(event: OverlayEvent, records: list[BurnRecord],
             log: list[tuple[float, tuple[str, ...], bool]], events: list[OverlayEvent],
             prior: list[OverlayEvent], cfg: BoilerStatsConfig) -> None:
    lead = cfg.burn_lead_s
    burns = [r for r in records if event.start_ts - lead <= r.start_ts <= event.end_ts]
    covered = bool(log) and log[0][0] <= event.start_ts
    if covered and event.kind == KIND_BUFFER:
        event.room = busiest_room(log, event.start_ts, event.end_ts, event.room)
    if covered:
        spans = call_spans(log, event.start_ts, event.end_ts, room=event.room)
        event.call_s = sum(b - a for a, b in spans)
    else:
        spans = _approximate_spans(event, events)
    if len(burns) == event.burns:
        judge(event, burns, spans, prior, cfg)
        return
    # The burns are no longer kept (or not as they were): the event's own
    # figures, from its start.
    profile = own_profile(event.room, event.kind, event.deficit_c, prior, cfg)
    call = event.call_s
    lo = profile.first_burn_s if event.kind == KIND_BUFFER and call > 0 else 0.0
    comp = Comparison(
        from_ts=event.start_ts, call_s=call, cut_outs=event.cut_outs, burns=event.burns,
        no_flame_s=event.no_flame_s,
        expected_cut_outs=profile.cut_outs_by(lo + call) - profile.cut_outs_by(lo),
        expected_burns=profile.starts_by(lo + call) - profile.starts_by(lo),
        expected_no_flame_s=profile.no_flame_by(lo + call) - profile.no_flame_by(lo),
        cycling=lo > 0)
    event.compared = comp.compared()
    event.baseline = baseline_of(comp, profile)
    event.judged = event.overlaid and comparable(comp.call_s, event.baseline, cfg)
    event.verdict, _line = verdict(event, cfg)


def _approximate_spans(event: OverlayEvent,
                       events: list[OverlayEvent]) -> list[tuple[float, float]]:
    """The room's call for an event older than the call log (see
    :func:`rejudge_saved`)."""
    start, call = event.start_ts, max(0.0, event.call_s)
    split = event.overlay_start_ts
    if event.kind != KIND_HEATUP or not event.overlaid or split is None or split <= start:
        return [(start, start + call)] if call > 0 else []
    before = min(call, split - start)
    after = call - before
    for other in events:
        if (other.kind == KIND_BUFFER and other.room == event.room
                and abs(other.start_ts - split) <= 60.0 and other.call_s <= call):
            after = other.call_s
            before = min(before, call - after)
            break
    spans = []
    if before > 0:
        spans.append((split - before, split))
    if after > 0:
        spans.append((split, split + after))
    return spans


def busiest_room(log: list[tuple[float, tuple[str, ...], bool]], start_ts: float,
                 end_ts: float, fallback: str) -> str:
    """The room that called longest over [start, end] (2.28.5): the one a
    buffer attempt belongs to.  A tie goes to the room calling at the start;
    with no room calling, ``fallback``.  7 Dec 2026, 00:13: a buffer run
    switched on at 23:56:00 at the master bedroom's cut-out was booked to
    the master bedroom, whose valve shut at 23:56:01; the second bedroom
    called 23:59-00:06 and kept the run on."""
    times = [c[0] for c in log]
    i = bisect_right(times, start_ts) - 1
    at_start = set(log[i][1]) if i >= 0 else set()
    rooms = set(at_start)
    for ts, calling, _hw in log:
        if start_ts <= ts < end_ts:
            rooms.update(calling)
    best, best_s = fallback, 0.0
    for room in sorted(rooms):
        total = sum(b - a for a, b in call_spans(log, start_ts, end_ts, room=room))
        if total > best_s + _EPS or (abs(total - best_s) <= _EPS and total > 0
                                    and room in at_start and best not in at_start):
            best, best_s = room, total
    return best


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
            "degree_days": 0.0, "saving_kwh": 0.0, "saving_low_kwh": 0.0,
            "saving_high_kwh": 0.0}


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
        return call_spans(self._calls, start_ts, end_ts, room=room, hot_water=hot_water)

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
                           degree_days=raw["degree_days"],
                           # Never negative (2.28.5): a day saved by 2.28.4
                           # with a full cycle's negative credit reads 0.
                           hw_saving_kwh=max(0.0, raw["saving_kwh"]),
                           hw_saving_low_kwh=max(0.0, raw["saving_low_kwh"]),
                           hw_saving_high_kwh=max(0.0, raw["saving_high_kwh"]), scale=scale)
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
            total.hw_saving_low_kwh += d.hw_saving_low_kwh
            total.hw_saving_high_kwh += d.hw_saving_high_kwh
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
        spans = self._spans(event.start_ts, end_ts, room=event.room)
        call_s = sum(b - a for a, b in spans)
        lit_s = 0.0
        for rec in burns:
            for a, b in spans:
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
        _verdict, line = judge(result, burns, spans, self._events, self.cfg)
        self._events.append(result)
        if len(self._events) > self.cfg.keep_events:
            del self._events[:len(self._events) - self.cfg.keep_events]
        self._lines.append(line)

    # -- the tally ------------------------------------------------------

    def events(self, count: int | None = None) -> list[OverlayEvent]:
        return list(self._events if count is None else self._events[-count:])

    @property
    def overlay_last(self) -> OverlayEvent | None:
        return self._events[-1] if self._events else None

    def overlay_tally(self, now: float, *, since: float | None = None) -> dict:
        """The overlay's running tally from ``since`` (everything kept when
        None): events counted (:func:`counted_events`), cut-outs and starts
        avoided against their baselines from hot water on (negative when it
        did worse), and the kWh estimate from the starts (a range and its
        middle).  Condensing minutes are not credited (2.28.5: no baseline
        scaled to a short call has a condensing share of its own)."""
        events = [e for e in counted_events(self._events)
                  if since is None or e.start_ts >= since]
        cut_outs = sum(e.baseline["cut_outs"] - e.compared_cut_outs for e in events)
        starts = sum(e.baseline["burns"] - e.compared_burns for e in events)
        low = starts * self.cfg.kwh_per_start_low
        high = starts * self.cfg.kwh_per_start_high
        return {
            "events": len(events), "cut_outs_avoided": round(cut_outs, 1),
            "starts_avoided": round(starts, 1),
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
        meta = {"saving_kwh": 0.0, "saving_low_kwh": 0.0, "saving_high_kwh": 0.0,
                "done": False}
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
            central, low, high = self._run_saving(summary)
            meta.update({"saving_kwh": central, "saving_low_kwh": low, "saving_high_kwh": high})
            if central or low or high:
                day = self._day(summary.stopped_ts)
                day["saving_kwh"] += central
                day["saving_low_kwh"] += low
                day["saving_high_kwh"] += high

    def _run_saving(self, summary) -> tuple[float, float, float]:
        return run_saving(summary.kind, summary.stop_reason, summary.counts_as_reheat, self.cfg,
                          full_cycle=run_was_full_cycle(summary))

    def runs(self) -> list[dict]:
        """The kept runs: the summary's fields plus the saving estimate."""
        out = []
        for summary, meta in self._runs:
            out.append({**summary.to_dict(), "saving_kwh": meta["saving_kwh"],
                        "saving_low_kwh": meta["saving_low_kwh"],
                        "saving_high_kwh": meta["saving_high_kwh"], "done": meta["done"]})
        return out

    def _start_buffer_event(self, summary) -> None:
        calling, _hw = self._state_at(summary.started_ts)
        room = busiest_room(self._calls, summary.started_ts, summary.stopped_ts,
                            calling[0] if calling else "")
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
                         "saving_kwh": round(v["saving_kwh"], 4),
                         "saving_low_kwh": round(v["saving_low_kwh"], 4),
                         "saving_high_kwh": round(v["saving_high_kwh"], 4)}
                     for k, v in self._days.items()},
            "events": [e.to_dict() for e in self._events],
            "live": [e.to_dict() for e in self._live],
            "runs": [{**s.to_dict(), "saving_kwh": m["saving_kwh"],
                      "saving_low_kwh": m["saving_low_kwh"],
                      "saving_high_kwh": m["saving_high_kwh"], "done": m["done"]}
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
                # A save from before 2.28.5 has no range: the saving it holds
                # is its own range until the runs sum it again.
                day["saving_low_kwh"] = _num(value.get("saving_low_kwh", day["saving_kwh"]))
                day["saving_high_kwh"] = _num(value.get("saving_high_kwh", day["saving_kwh"]))
                for name in ("burn_s", "gas"):
                    for k in BURN_KEYS:
                        day[name][k] = _num(value[name].get(k, 0.0))
                days[str(key)] = day
            stats._days = days

        def load_events(raw: list) -> None:
            # Each event on its own (2.28.5): one that cannot be read is
            # dropped with a line, the others kept.
            events = [_read_event(e) for e in raw]
            stats._events = [e for e in events if e is not None]
            dropped = len(events) - len(stats._events)
            if dropped:
                stats._lines.append(f"Boiler statistics: {dropped} of the saved events could "
                                    f"not be read and {'was' if dropped == 1 else 'were'} "
                                    "dropped")

        def load_live(raw: list) -> None:
            stats._live = [_Live.from_dict(e) for e in raw]

        def load_runs(raw: list) -> None:
            runs = []
            for item in raw:
                summary = _SavedRun.from_dict(item)
                saving = max(0.0, _num(item.get("saving_kwh", 0.0)))
                runs.append((summary, {
                    "saving_kwh": saving,
                    "saving_low_kwh": max(0.0, _num(item.get("saving_low_kwh", saving))),
                    "saving_high_kwh": max(0.0, _num(item.get("saving_high_kwh", saving))),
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
        if data.get(SAVING_FROM_RUNS_KEY) is True:
            stats._sum_savings_from_runs()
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

    def _sum_savings_from_runs(self) -> None:
        """After ``migrate_store`` re-based the runs' savings (1.3): each day
        that holds a finished run kept is their sum again (a day is the local
        date a run stopped on).  A day none of whose runs is kept (runs are
        kept 60 days, the statistics began on 5 Dec 2026) keeps its figure."""
        sums: dict[str, list[float]] = {}
        for summary, meta in self._runs:
            try:
                if not meta["done"]:
                    continue
                values = [max(0.0, _num(meta[k]))
                          for k in ("saving_kwh", "saving_low_kwh", "saving_high_kwh")]
                key = self._day_of(summary.stopped_ts)
            except Exception:  # noqa: BLE001 - a run that cannot be summed is left out
                continue
            day = sums.setdefault(key, [0.0, 0.0, 0.0])
            for i, value in enumerate(values):
                day[i] += value
        for key, (central, low, high) in sums.items():
            day = self._days.get(key)
            if day is None:
                continue
            day["saving_kwh"], day["saving_low_kwh"], day["saving_high_kwh"] = central, low, high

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
        # The pipes at the stop (2.28.10, recorded for calibration).
        self.stop_return_c = _opt_finite_or_none(data.get("stop_return_c"))
        self.stop_flow_c = _opt_finite_or_none(data.get("stop_flow_c"))
        shared = data.get("stop_shared")
        self.stop_shared = shared if isinstance(shared, bool) else None
        self.full_cycle = run_was_full_cycle(data)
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
                **({"outcome": self.outcome} if self.outcome is not None else {}),
                **({"stop_return_c": self.stop_return_c, "stop_flow_c": self.stop_flow_c,
                    "stop_shared": self.stop_shared}
                   if self.stop_return_c is not None or self.stop_flow_c is not None else {}),
                "full_cycle": self.full_cycle}
