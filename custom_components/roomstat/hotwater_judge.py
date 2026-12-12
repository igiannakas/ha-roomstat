"""
Run judges: when a hot water run stops, and whether a buffer attempt helped.

Dependency order (HA-free): parameters.py -> boiler.py -> hotwater_judge.py.
This module imports only those two and the standard library.

The controller starts a run, hands the judge the burner observer's picture
and events at every step, and sends the Tado "auto" when the judge names a
reason.  Section 3.3 of the hot water design has the rules and the evidence;
the thresholds themselves live in ``HotWaterConfig`` with their sources.

Run judge (:class:`RunJudge`), the first rule that fires stops the run:

- S1 already full: within 6 min of the run's first flame (the first 90 s
  ignored, counted from the flame, or from the switch-on for a run that
  joined a burn under way), the flow is at the setting, climbing 2 °C/min or
  more, with a gap of 7.5 °C or less (:func:`boiler.already_full`).  5 Dec
  10:45, a full cylinder, stops at 3.3 min instead of 5.6.  14:02 satisfies
  it only 49-80 s after the flame (the room's hot loop starts the flow at
  59.5 °C), so with the 90 s guard that run is stopped by S2, 2.5 min in.
- S2 efficient point, light-use runs only: the flow is 1.0 °C over the
  setting with a gap of 7.5 °C or less (6.5 conservative), both held 60 s
  (:func:`boiler.minimum_output`).  The recorded light runs stop 3.8-6.2 min
  before their cut-out.  Adaptive mode (the default) drops S2 once the first
  burn reaches 30 min: capacity is being used and the last 15-27 L matter on
  the same day.  The first 90 s of a burn are ignored here too: the pump
  mixes the pipes and the gap reads 0-9 °C whatever the cylinder takes.  The
  hold tolerates a reading beyond the line for one report spacing (the flow
  and return sensors report on their own clocks, ``EFFICIENT_FLICKER_S``).
- S3 first cut-out, the backstop of every run.  The fast flame-out flag is
  the early signal (it is wrong for 3 of the recorded call endings and
  silent for 2 of the 42 cut-outs), the observer's ``ended_by`` the
  authority: a burn that ended by the call is :attr:`StopReason.CALL_ENDED`.
- S4 the call ended by itself (the cylinder thermostat, never seen at a 64 °C
  flow; also the Tado timer or the app).
- S5 the cap: 75 min after the start, 120 for a full cycle (the Tado timer is
  set to match).

A run that joins a burn already under way (a room's burn the run's switch-on
met, or one whose flame-out is only seen up to two minutes after the peak) takes
it as its first burn, unless that burn ends within 90 s of the switch-on: the
room's cut-out says nothing of the hot water, and the next burn is the run's.

A buffer run (kind ``buffer``, :data:`BUFFER_KIND`) is there for a room's
heat-up, not for the cylinder, so S1 and S2 are not read: right after a
reheat the cylinder is near the state they look for and they would end it
within minutes while the room still cycles (6 Dec 2026: the early run ended
at the efficient point at 06:57:26, the room cut out at 07:04:35 and 07:10).
It ends instead (``ROOM_CALL_ENDED``) once no watched zone has called for
heat for ``buffer_room_end_hold_s`` (240 s, longer than one Tado cloud
poll, so a single 0 poll does not end it): its job is done.  The hold's
start (``room_end_since``) is saved with the judge; a save without it starts
the hold at the first step after the restart.  S3 (a cut-out with hot water on: the
cylinder takes no more), S4 and S5 apply as to any run, but for a cut-out that
follows the room's load going (2.28.6, :func:`room_left_before`): when no
watched zone calls and the last one stopped calling (or its Roomstat room
shut its valve) at least ``buffer_room_gone_min_s`` (30 s) and at most
``buffer_room_gone_s`` (180 s) before the flame-out was seen,
the cut-out is the room's valve closing on a boiler modulated for two loads,
not a full cylinder.  The run then ends as the room's call ending
(``ROOM_CALL_ENDED``: no reheat, no lockout), and a buffer attempt still
being judged ends as "the room's call ended", not as a failure.  8 Dec 2026:
the second bedroom's Boost ended (its regulator left heat at 04:53:09, the
zone's heating % read 0 at 04:53:39), the flow climbed 67.2 -> 68.2 °C and
the boiler cut out, seen at 04:54:53, 105 s and 74 s later; it was booked as
a reheat with the lockout, and the 06:30 anchor's early start was held off
by its 90-minute gap.

A full cycle skips S1-S3 and carries on through the cycling.  It is complete
at the earlier of (a) the cut-out of the burn that follows a pause of 5 min
or more in which no room called (the store is then at 59-60 °C; the
recorded 75-min windows reach it 48-53 min after their first cut-out:
03:53:55, 11:42:48 and 20:00:04 with the 60 s of command time) and (b)
60 min after the first cut-out.  A run with no flame in 10 min is
:attr:`StopReason.NO_FLAME` (the controller retries once).

The store without a cylinder sensor: a pause in which only hot water called
gives a fit (:func:`boiler.loop_decay_estimate`); a run that stops at the
first burn has no such pause, so the design's figure for its stopping point
stands in (``STORE_C_BY_REASON``, figures for a 64 °C flow setting, not
scaled).

The pipes at the stop are recorded, not used (2.28.10; owner, 12 Dec 2026:
"Keep the table and we will get more readings today to populate it"):
``RunSummary.stop_return_c`` / ``stop_flow_c`` and ``stop_shared``, data to
set against tap readings.  A stop in a lit burn (S1, S2, a full cycle's
limit or cap in a burn; the burn lit ``full_ignore_s`` or more, past the
pipes' mixing) takes the stopping step's readings; a stop after a burn
ended (a cut-out, a cap between burns) the run's last burn's readings at
the flow's peak (``BurnerEvent.peak_return_c`` / ``peak_flow_c``: the last
reading of the steady burn, before the pump carries the last hot slug round
and the return climbs for 20-60 s).  ``stop_shared``: a watched zone called
(or was not known) at a step of that burn, or the run joined it under way.
None when not usable: a stale view, a burn still mixing, a value that is not
finite, a stop decided away from the judge's own step (a restart past the
timer, a buffer verdict taken before the step's update).  Set against the
fixture's taps, return + 0 read 4.0-7.8 °C above them at hot-water-only
stops (the coil's outlet is warmer than the water the taps draw), so the
estimate stays on the table.

Buffer judge (:class:`BufferJudge`, section 3.4): a switch-on made at a room's
cut-out is judged from the first relight after it.  The flame stays on for
6 min, or 3 min after the relight the return is 4 °C below where the room's
own restarts began (59.2-60.1 °C): the buffer helped.  A cut-out within 6
min: it did not (the controller locks buffer use out).  No relight within 8
min: the room's call ended.  Room-only burns in cycling lasted 2.1-5.3 min
and hot water tails 2.0-3.3.
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from .boiler import (
    ENDED_BY_CALL,
    ENDED_BY_CUT_OUT,
    BurnerEvent,
    BurnerEventKind,
    ObserverView,
    already_full,
    loop_decay_estimate,
    minimum_output,
)
from .parameters import BoilerObserverConfig, HotWaterConfig


class StopReason(StrEnum):
    ALREADY_FULL = "already_full"
    EFFICIENT = "efficient"
    CUT_OUT = "cut_out"
    CALL_ENDED = "call_ended"
    CAP = "cap"
    NO_FLAME = "no_flame"
    BUFFER_FAILED = "buffer_failed"
    BUFFER_NO_RELIGHT = "buffer_no_relight"
    ROOM_CALL_ENDED = "room_call_ended"
    FULL_CYCLE_DONE = "full_cycle_done"
    FULL_CYCLE_CAP = "full_cycle_cap"
    MODE_OFF = "mode_off"
    VACATION = "vacation"
    SENSORS_STALE = "sensors_stale"
    COMMAND_FAILED = "command_failed"
    WATCHDOG = "watchdog"
    TIMED_DONE = "timed_done"
    # The owner pressed Stop (2.28.7, ``HotWaterController.stop_by_hand``).
    STOPPED_BY_HAND = "stopped_by_hand"


# A run that ended here has put its heat in the cylinder: it counts as a
# reheat (skips the next anchor within 90 min, keeps scheduled runs off for
# 90 min, and resets the 12-hour alert; buffer attempts ignore it since
# 2.28.1).  Section 3.4: a buffer run that ends at a
# cut-out counts, failures included (a joint cut-out means the store is at
# least as full as at an everyday first cut-out).  A full cylinder
# (ALREADY_FULL) counts too: it is at its cut-out level by the pipes' own
# word.  Not the endings that tell nothing about the store (no flame, a
# switch-off, a failed command, the call ended by something else, a buffer
# run ended because no room calls any more: how full it left the cylinder
# depends on how full it was, so the next anchor still runs and S1 stops it
# if the cylinder is full).  Nor a run stopped by hand (2.28.7): stopped at
# any moment, from before the flame to past the first cut-out, it tells
# nothing certain of the store, so nothing is booked that may not be there.
_REHEATS = frozenset({
    StopReason.ALREADY_FULL, StopReason.EFFICIENT, StopReason.CUT_OUT,
    StopReason.CAP, StopReason.FULL_CYCLE_DONE, StopReason.FULL_CYCLE_CAP,
    StopReason.BUFFER_FAILED, StopReason.TIMED_DONE,
})

# The store (°C) a stop leaves when no pause gave a fit (section 3.3, "what
# each stopping point leaves"; taps 53.3 °C after the 14:05 cut-out stop and
# 59.6 °C after two full windows on 5 Dec; store estimates 51-56 °C at every
# recorded first cut-out, 55.5-55.8 on the full cylinder of 10:45).
STORE_C_BY_REASON: dict[StopReason, float] = {
    StopReason.ALREADY_FULL: 55.0,
    StopReason.EFFICIENT: 53.0,
    StopReason.CUT_OUT: 54.0,
    StopReason.BUFFER_FAILED: 54.0,
    StopReason.FULL_CYCLE_DONE: 59.5,
    StopReason.FULL_CYCLE_CAP: 59.0,
    StopReason.TIMED_DONE: 54.0,
}

# The kind of a buffer run (the controller's ``RunKind.BUFFER``).
BUFFER_KIND = "buffer"

STOP_MODES = ("adaptive", "efficient", "conservative", "cut_out")

# The sensors report each change at most once every 20 s, flow and return on
# their own clocks, so the pair is out of step for up to that long: on 5 Dec
# 03:00-03:05 the gap read 0.6 °C over the 7.5 line for an instant between
# the flow's step and the return's, five times in 5 min, where the design's
# sweep (a 10-s grid) saw it hold.  A reading beyond the line for no longer
# than one report spacing does not break the 60-s hold of rule S2.
EFFICIENT_FLICKER_S = 20.0


def room_left_before(cut_out_ts: float, load_left_ts: float | None, window_s: float,
                     min_s: float = 0.0) -> float | None:
    """Seconds from the room's load going to a cut-out seen at
    ``cut_out_ts``, when that is at least ``min_s`` and at most ``window_s``
    (the cut-out followed the load going, late enough for the valve to have
    caused it); None otherwise.

    ``load_left_ts``: when the last watched zone stopped calling, or its
    Roomstat room shut its valve (the controller's; None while a zone still
    calls, or when no load went).  A cut-out seen before the load went, or
    at the same moment (the order is not known: one step showed both), is
    one with the load on, as since 2.28.1; so is one seen less than
    ``min_s`` after it (``buffer_room_gone_min_s``: a valve answers its
    command 6-13 s late and takes about 1.5 min to close, so a cut-out seen
    sooner was under way before the load went).  A window of 0 or less
    turns the rule off."""
    if (load_left_ts is None or not _finite(load_left_ts) or not _finite(cut_out_ts)
            or not _finite(window_s) or window_s <= 0 or not _finite(min_s)):
        return None
    after = cut_out_ts - load_left_ts
    return after if 0.0 < after and max(0.0, min_s) <= after <= window_s else None


@dataclass
class RunSummary:
    """What a run did.  ``kind`` is the controller's ``RunKind`` value.

    ``first_burn_s``: from the first flame to the top of the burn's last fall
    (or to the stop, while it is lit).  ``stored_kwh``: the (lower, upper)
    heat that burn put in.  ``store_estimate_c``: the store afterwards.
    ``gas_kwh`` is filled by the statistics (the judge has no gas model).
    """

    kind: str
    started_ts: float
    stopped_ts: float | None = None
    stop_reason: StopReason | None = None
    first_burn_s: float | None = None
    heavy: bool = False
    stored_kwh: tuple[float, float] | None = None
    store_estimate_c: float | None = None
    gas_kwh: float = 0.0
    counts_as_reheat: bool = False
    # How a run that saw no flame ended (the controller's): ``satisfied``
    # (the zone showed the switch-on and the cylinder did not ask for heat),
    # ``satisfied_again`` (a run asked for by hand right after one),
    # ``no_flame`` (the zone showed it, the boiler did not fire) or
    # ``unconfirmed`` (the zone never showed it); None for any other end.
    outcome: str | None = None
    # The pipes at the stop (2.28.10, recorded for calibration, read by
    # nothing in control; module docstring): the return and the flow, and
    # whether a room shared that burn.  None when not usable.
    stop_return_c: float | None = None
    stop_flow_c: float | None = None
    stop_shared: bool | None = None
    # The run was the weekly full cycle (2.28.10: it claims no saving
    # against the old schedule, whatever kind of run it started as).
    full_cycle: bool = False

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "started_ts": self.started_ts,
            "stopped_ts": self.stopped_ts,
            "stop_reason": self.stop_reason.value if self.stop_reason else None,
            "first_burn_s": self.first_burn_s, "heavy": self.heavy,
            "stored_kwh": list(self.stored_kwh) if self.stored_kwh else None,
            "store_estimate_c": self.store_estimate_c, "gas_kwh": self.gas_kwh,
            "counts_as_reheat": self.counts_as_reheat,
            **({"outcome": self.outcome} if self.outcome is not None else {}),
            **({"stop_return_c": self.stop_return_c, "stop_flow_c": self.stop_flow_c,
                "stop_shared": self.stop_shared}
               if self.stop_return_c is not None or self.stop_flow_c is not None else {}),
            "full_cycle": self.full_cycle,
        }

    @classmethod
    def from_dict(cls, data: dict) -> RunSummary:
        """Raises ValueError (KeyError, TypeError) for a save that is not one."""
        reason = data.get("stop_reason")
        stored = data.get("stored_kwh")
        return cls(
            kind=str(data["kind"]), started_ts=_number(data["started_ts"]),
            stopped_ts=_opt(data.get("stopped_ts")),
            stop_reason=StopReason(reason) if reason else None,
            first_burn_s=_opt(data.get("first_burn_s")),
            heavy=bool(data.get("heavy", False)),
            stored_kwh=(_number(stored[0]), _number(stored[1])) if stored else None,
            store_estimate_c=_opt(data.get("store_estimate_c")),
            gas_kwh=_number(data.get("gas_kwh", 0.0)),
            counts_as_reheat=bool(data.get("counts_as_reheat", False)),
            outcome=outcome if isinstance(outcome := data.get("outcome"), str) else None,
            stop_return_c=_opt_finite(data.get("stop_return_c")),
            stop_flow_c=_opt_finite(data.get("stop_flow_c")),
            stop_shared=shared if isinstance(shared := data.get("stop_shared"), bool) else None,
            full_cycle=data.get("full_cycle") is True,
        )


def stored_kwh(first_burn_s: float, cfg: HotWaterConfig) -> tuple[float, float]:
    """(lower, upper) heat in kWh that a first burn of ``first_burn_s`` put in.

    The upper bound is the table of the reheat from empty (5 Dec 13:00: the
    last m minutes of its 58.5-min burn), interpolated between its points; a
    burn longer than the table's last point is the full cylinder's figure
    (a cylinder cannot take more).  The lower bound, the temperature basis,
    is ``stored_kwh_lower_factor`` (0.55) of it.  A burn that is not a
    positive number of seconds stored nothing.
    """
    if not _finite(first_burn_s) or first_burn_s <= 0:
        return (0.0, 0.0)
    minutes = first_burn_s / 60.0
    table = cfg.stored_kwh_upper
    if minutes >= table[-1][0]:
        upper = table[-1][1]
    else:
        upper = table[0][1]
        for (m0, k0), (m1, k1) in zip(table, table[1:], strict=False):
            if m0 <= minutes <= m1:
                upper = k0 + (k1 - k0) * (minutes - m0) / (m1 - m0)
                break
    return (upper * cfg.stored_kwh_lower_factor, upper)


class RunJudge:
    """Decides when one run stops (see the module docstring).

    ``kind``: the run's kind, kept for the summary.  ``started_ts``: when it
    was switched on (the no-flame and cap clocks).  ``full_cycle``: the
    weekly 59-60 °C cycle.  ``skip_already_full``: leave out S1 (a run that
    joins a burn already under way, and a buffer success: the pipes' gap then
    carries a room's load).  A buffer run (``kind`` :data:`BUFFER_KIND`)
    reads neither S1 nor S2 and ends when no room calls any more (module
    docstring); it is taken from the kind, so a saved judge needs no field.

    Not saved with the controller's other state?  It is: :meth:`to_dict` and
    :meth:`restore` carry a run across a restart, which the observer (not
    saved) sees as a gap.
    """

    def __init__(self, cfg: HotWaterConfig, kind: str, started_ts: float, *,
                 full_cycle: bool, skip_already_full: bool = False,
                 observer_cfg: BoilerObserverConfig | None = None) -> None:
        self._cfg = cfg
        self._obs_cfg = observer_cfg or BoilerObserverConfig()
        self.kind = kind
        self.started_ts = started_ts
        self.full_cycle = full_cycle
        self.skip_already_full = skip_already_full
        self.room_buffer = kind == BUFFER_KIND
        mode = cfg.stop_mode if cfg.stop_mode in STOP_MODES else "adaptive"
        self._mode = mode
        # The first flame of the run and the state of its burns.
        self._first_on_ts: float | None = None
        self._joined = False
        self._burn_open = False
        self._awaiting_end = False
        self._cut_out_flagged = False
        self._first_out_seen = False
        self._first_burn_s: float | None = None
        # S2.
        self._eff_since: float | None = None
        self._eff_off_since: float | None = None
        self._heavy = False
        # The full cycle.
        self._first_cut_out_ts: float | None = None
        # The flame's time while the run was on (2.28.9): the burns that
        # ended, and when the open one lit (a burn joined under way counts
        # from the switch-on).  ``limit_burned_s``: what it was when a full
        # cycle reached its limit (set then, for the stop's line and the
        # basis); ``done_at_limit``: the limit counted as complete.
        self._burned_s = 0.0
        self._burn_on_ts: float | None = None
        self.limit_burned_s: float | None = None
        self.done_at_limit = False
        self._pause_open = False
        self._room_in_pause = False
        self._qualified = False
        self._fit_c: float | None = None
        # The pipes at the stop (2.28.10, recorded only): whether the open
        # burn had a room calling (or a zone not known) at any step, or was
        # joined under way; this step's readings while a burn of the run is
        # lit past its mixing (None otherwise, not saved: a stop decided
        # away from a step has no picture); the run's last ended burn's
        # readings at its peak and whether it was shared; and what the stop
        # recorded (``_at_stop``: return, flow, shared; None before it).
        self._burn_shared = False
        self._step_hw_only = False
        self._lit_pipes: tuple[float, float] | None = None
        self._last_out_return_c: float | None = None
        self._last_out_flow_c: float | None = None
        self._last_out_shared = True
        self._at_stop: tuple[float | None, float | None, bool | None] | None = None
        # A buffer run: since when no watched zone has called (None: one calls).
        self._room_end_since: float | None = None
        # A buffer run's cut-out read as the room's load going (2.28.6): the
        # seconds from the load going to it, for the stop's line.  The run
        # stops at that step, so it is not saved.
        self.room_left_s: float | None = None
        self._load_left_ts: float | None = None
        # The outcome.
        self._reason: StopReason | None = None
        self._stopped_ts: float | None = None
        self._last_ts = started_ts

    # ------------------------------------------------------------------
    # What the controller reads
    # ------------------------------------------------------------------

    @property
    def stopped(self) -> bool:
        return self._reason is not None

    @property
    def reason(self) -> StopReason | None:
        return self._reason

    @property
    def room_end_since(self) -> float | None:
        """A buffer run: since when no watched zone has called (None while
        one calls, and for every other run)."""
        return self._room_end_since

    @property
    def first_on_ts(self) -> float | None:
        """The run's first flame (a burn already under way when it joined it)."""
        return self._first_on_ts

    @property
    def heavy(self) -> bool:
        """The first burn reached ``heavy_first_burn_s`` (latched)."""
        return self._heavy

    @property
    def in_first_burn(self) -> bool:
        """The run's first burn is lit (the fill gauge reads only then)."""
        return self._burn_open and not self._first_out_seen

    @property
    def first_cut_out_ts(self) -> float | None:
        """Full cycle: when the first cut-out was seen."""
        return self._first_cut_out_ts

    @property
    def past_first_cut_out(self) -> bool:
        return self._first_cut_out_ts is not None

    @property
    def last_ts(self) -> float:
        """The judge's last step (a save's: what was seen before a restart)."""
        return self._last_ts

    def burned_s(self, now: float) -> float:
        """Seconds the flame burned while the run was on, up to ``now``:
        the burns that ended (each from the later of its flame and the
        switch-on to the top of its last fall) and the open one so far."""
        total = self._burned_s
        if self._burn_open and self._burn_on_ts is not None:
            total += max(0.0, now - max(self._burn_on_ts, self.started_ts))
        return max(0.0, total)

    def cap_reason(self, now: float) -> StopReason:
        """The run has reached its limit at ``now``: how it ends.

        A full cycle whose flame burned at least ``full_cycle_limit_burn_s``
        while it was on is complete (``FULL_CYCLE_CAP``, ``done_at_limit``;
        2.28.9, owner, 12 Dec 2026: the boiler modulates up to 25 kW, so a
        room sharing the burn never starves the cylinder, which gets
        flow-temperature water for the whole two hours); one whose flame
        dropped out is not (``CAP``, pending as before).  Any other run
        ends at ``CAP``."""
        if not self.full_cycle:
            return StopReason.CAP
        burned = self.burned_s(now)
        self.limit_burned_s = burned
        need = self._cfg.full_cycle_limit_burn_s
        if _finite(need) and need > 0 and burned >= need:
            self.done_at_limit = True
            return StopReason.FULL_CYCLE_CAP
        self.done_at_limit = False
        return StopReason.CAP

    def first_burn_s(self, now: float) -> float | None:
        """The first burn so far (or whole), None before a flame."""
        if self._first_burn_s is not None:
            return self._first_burn_s
        if self._first_on_ts is not None and self._burn_open:
            return max(0.0, now - self._first_on_ts)
        return None

    # ------------------------------------------------------------------
    # The step
    # ------------------------------------------------------------------

    def update(self, view: ObserverView, events: list[BurnerEvent], *,
               hot_water_only: bool, zone_unknown: bool = False,
               pause_points: Sequence[tuple[float, float]] | None = None,
               load_left_ts: float | None = None) -> StopReason | None:
        """Take one step: the observer's picture, the events since the last
        step, and whether no room is calling.  Returns the reason the run
        stops now (and every time after), else None.

        ``zone_unknown``: a watched zone's state is not known (its sensor
        unavailable).  The full cycle's pause then does not count as one
        with only hot water calling (it may have had a room); a buffer run's
        end reads ``hot_water_only`` alone (the manager keeps a zone's last
        known value for a while, ``zone_unknown_keep_s``).

        ``pause_points``: the observer's ``pause_points()``, read when a
        flame lights after a pause with no room calling, for the store fit.

        ``load_left_ts``: when the room's load went (the controller's: the
        last watched zone stopped calling, or its Roomstat room shut its
        valve), given only while no zone calls.  A buffer run's cut-out seen
        at most ``buffer_room_gone_s`` after it ends the run as the room's
        call ending, not S3 (:func:`room_left_before`).
        """
        if self._reason is not None:
            return self._reason
        now = view.ts
        self._last_ts = now
        self._load_left_ts = load_left_ts
        self._lit_pipes = None
        self._step_hw_only = hot_water_only and not zone_unknown
        if self._pause_open and (not hot_water_only or zone_unknown):
            self._room_in_pause = True
        if self._burn_open and not self._step_hw_only:
            self._burn_shared = True
        if (self._first_on_ts is None and view.lit and view.flame_on_ts is not None
                and view.flame_on_ts <= now):
            # Joining a burn that was already under way.
            self._first_on_ts = view.flame_on_ts
            self._joined = view.flame_on_ts < self.started_ts
            self._burn_open = True
            self._burn_on_ts = view.flame_on_ts
            # Its pipes before this step are not known to be hot water's.
            self._burn_shared = self._joined or not self._step_hw_only
        for event in events:
            stop = self._take(event, pause_points)
            if stop is not None:
                return self._stop(stop, now)
        if (not view.stale and self._burn_open and self._burn_on_ts is not None
                and view.return_c is not None and view.flow_c is not None
                and now - max(self._burn_on_ts, self.started_ts) >= self._cfg.full_ignore_s):
            self._lit_pipes = (view.return_c, view.flow_c)
        if self.room_buffer:
            # A buffer run is for a room's heat-up: once no zone has called
            # for the hold, its job is done (a cut-out among the events wins
            # above).  The hold outlasts one cloud poll's 0.
            if not hot_water_only:
                self._room_end_since = None
            elif self._room_end_since is None:
                self._room_end_since = now
            elif now - self._room_end_since >= self._cfg.buffer_room_end_hold_s:
                return self._stop(StopReason.ROOM_CALL_ENDED, now)
        stop = self._time_rules(view, now)
        if stop is not None:
            return self._stop(stop, now)
        return None

    def finish(self, reason: StopReason, now: float) -> StopReason:
        """The controller ends the run for a reason of its own (switched off,
        vacation, stale sensors, a failed command, the watchdog)."""
        if self._reason is None:
            self._stop(reason, now)
        assert self._reason is not None
        return self._reason

    def shift(self, delta_s: float) -> None:
        """The clock went back by ``-delta_s``: keep the elapsed times."""
        self.started_ts += delta_s
        self._last_ts += delta_s
        for name in ("_first_on_ts", "_eff_since", "_eff_off_since", "_first_cut_out_ts",
                     "_stopped_ts", "_room_end_since", "_burn_on_ts"):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, value + delta_s)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def _take(self, event: BurnerEvent,
              pause_points: Sequence[tuple[float, float]] | None) -> StopReason | None:
        if event.kind is BurnerEventKind.FLAME_ON:
            return self._on_flame(event, pause_points)
        if event.kind is BurnerEventKind.FLAME_OUT:
            return self._on_flame_out(event)
        return self._on_ended_by(event)

    def _on_flame(self, event: BurnerEvent,
                  pause_points: Sequence[tuple[float, float]] | None) -> None:
        new_burn = not self._burn_open or self._burn_on_ts is None
        if self._first_on_ts is None:
            self._first_on_ts = event.ts
            self._joined = event.ts < self.started_ts
        elif self._pause_open:
            hot_water_only = not self._room_in_pause
            if hot_water_only and pause_points:
                fit = loop_decay_estimate(list(pause_points), self._obs_cfg)
                if fit is not None:
                    self._fit_c = fit
            if (self.full_cycle and self._first_cut_out_ts is not None
                    and hot_water_only and event.pause_s is not None
                    and event.pause_s >= self._cfg.full_cycle_pause_s):
                self._qualified = True
        if new_burn:
            # A new burn (a flame read as the open burn carrying on, after a
            # restart, keeps its start).
            self._burn_on_ts = event.ts
            self._burn_shared = event.ts < self.started_ts or not self._step_hw_only
        elif not self._step_hw_only:
            self._burn_shared = True
        self._burn_open = True
        self._pause_open = False
        return None

    def _on_flame_out(self, event: BurnerEvent) -> StopReason | None:
        if not self._burn_open:
            return None        # a burn that ended before this run began
        if (self._joined and not self._first_out_seen and self._first_on_ts is not None
                and self._first_on_ts + (event.burn_s or 0.0)
                < self.started_ts + self._cfg.full_ignore_s):
            # The burn under way when the run began ended before the hot water
            # could have mattered (its flame-out is seen up to two minutes
            # late): it is the room's, and the run's first burn is the next.
            self._first_on_ts = None
            self._joined = False
            self._burn_open = False
            self._burn_on_ts = None
            return None
        if self._burn_on_ts is not None:
            on = self._burn_on_ts
            end = on + event.burn_s if event.burn_s is not None else event.ts
            self._burned_s += max(0.0, end - max(on, self.started_ts))
        self._burn_on_ts = None
        self._burn_open = False
        self._last_out_return_c = event.peak_return_c
        self._last_out_flow_c = event.peak_flow_c
        self._last_out_shared = self._burn_shared
        self._awaiting_end = True
        self._cut_out_flagged = event.likely_cut_out
        if not self._first_out_seen:
            self._first_out_seen = True
            self._first_burn_s = event.burn_s
            self._update_heavy(event.burn_s)
        self._pause_open = True
        self._room_in_pause = False
        if event.likely_cut_out:
            return self._cut_out(event.ts)
        return None

    def _on_ended_by(self, event: BurnerEvent) -> StopReason | None:
        if not self._awaiting_end:
            return None        # the ending of a burn from before the run
        self._awaiting_end = False
        if event.ended_by == ENDED_BY_CALL:
            return StopReason.CALL_ENDED
        if event.ended_by == ENDED_BY_CUT_OUT and not self._cut_out_flagged:
            return self._cut_out(event.ts, out_ts=event.flame_out_ts)
        return None

    def _cut_out(self, ts: float, *, out_ts: float | None = None) -> StopReason | None:
        """A burn of the run ended at a cut-out (``ts``: the event's time, the
        flame-out or its ending; ``out_ts``: when the flame-out was seen,
        where it is not ``ts``).  Only a buffer run's rule below reads
        ``out_ts``: the full cycle's first cut-out keeps the event's time,
        as before 2.28.6."""
        if self.room_buffer and not self.full_cycle:
            seen = out_ts if out_ts is not None else ts
            after = room_left_before(seen, self._load_left_ts, self._cfg.buffer_room_gone_s,
                                     self._cfg.buffer_room_gone_min_s)
            if after is not None:
                # The room's valve closed on a boiler modulated for two loads:
                # the cut-out is the room's going, not a full cylinder.
                self.room_left_s = after
                return StopReason.ROOM_CALL_ENDED
        if not self.full_cycle:
            return StopReason.CUT_OUT
        if self._qualified:
            return StopReason.FULL_CYCLE_DONE
        if self._first_cut_out_ts is None:
            self._first_cut_out_ts = ts
        return None

    # ------------------------------------------------------------------
    # The rules that read the clock and the pipes
    # ------------------------------------------------------------------

    def _time_rules(self, view: ObserverView, now: float) -> StopReason | None:
        cfg = self._cfg
        first_on = self._first_on_ts
        if first_on is not None and self._burn_open and not self._first_out_seen:
            self._update_heavy(now - first_on)
            if not view.stale:
                # The pipes before the switch-on are the room's: a run that
                # joins a burn under way reads its evidence from the switch-on.
                stop = self._pipe_rules(view, now, now - max(first_on, self.started_ts))
                if stop is not None:
                    return stop
        if self.full_cycle:
            cap = cfg.full_cycle_timer_s
            if (self._first_cut_out_ts is not None
                    and now - self._first_cut_out_ts >= cfg.full_cycle_cap_after_cutout_s):
                return StopReason.FULL_CYCLE_CAP
        else:
            cap = cfg.run_cap_s
        if now - self.started_ts >= cap:
            return self.cap_reason(now)
        # A stale picture cannot say the flame is missing (the controller's
        # timed mode runs such a run on its clock).
        if first_on is None and not view.stale and now - self.started_ts >= cfg.no_flame_s:
            return StopReason.NO_FLAME
        return None

    def _pipe_rules(self, view: ObserverView, now: float, since_flame: float) -> StopReason | None:
        """S1 and S2 on the first burn."""
        cfg = self._cfg
        if self.full_cycle or self.room_buffer or self._mode == "cut_out":
            return None
        flow, ret, slope = view.flow_c, view.return_c, view.flow_slope_c_per_min
        if flow is None or ret is None:
            self._eff_since = self._eff_off_since = None
            return None
        if since_flame < cfg.full_ignore_s:
            return None
        if (not self.skip_already_full and slope is not None
                and since_flame <= cfg.full_window_s
                and already_full(flow, ret, slope, cfg.flow_setting_c, cfg.full_gap_c,
                                 cfg.full_rise_c_per_min)):
            return StopReason.ALREADY_FULL
        if self._mode == "adaptive" and self._heavy:
            self._eff_since = self._eff_off_since = None
            return None
        gap = cfg.conservative_gap_c if self._mode == "conservative" else cfg.efficient_gap_c
        if minimum_output(flow, ret, cfg.flow_setting_c, cfg.efficient_margin_c, gap):
            self._eff_off_since = None
            if self._eff_since is None:
                self._eff_since = now
            elif now - self._eff_since >= cfg.efficient_hold_s:
                return StopReason.EFFICIENT
        elif self._eff_since is not None:
            if self._eff_off_since is None:
                self._eff_off_since = now
            elif now - self._eff_off_since > EFFICIENT_FLICKER_S:
                self._eff_since = self._eff_off_since = None
        return None

    def _update_heavy(self, burn_s: float | None) -> None:
        if burn_s is not None and burn_s >= self._cfg.heavy_first_burn_s:
            self._heavy = True

    # ------------------------------------------------------------------
    # The outcome
    # ------------------------------------------------------------------

    def _stop(self, reason: StopReason, now: float) -> StopReason:
        self._reason = reason
        self._stopped_ts = now
        self._at_stop = self._pipes_at_stop(now)
        return reason

    def _pipes_at_stop(self, now: float) -> tuple[float | None, float | None, bool | None]:
        """The return and flow at this stop and whether a room shared that
        burn (module docstring); (None, None, None) when there is no usable
        reading.  Recorded only: the estimate does not read it."""
        if now != self._last_ts:
            return (None, None, None)
        if self._burn_open:
            if self._lit_pipes is None:
                return (None, None, None)
            ret, flow = self._lit_pipes
            shared = self._burn_shared
        else:
            ret, flow = self._last_out_return_c, self._last_out_flow_c
            shared = self._last_out_shared
        ret, flow = _opt_finite(ret), _opt_finite(flow)
        if ret is None and flow is None:
            return (None, None, None)
        return (ret, flow, shared)

    def summary(self) -> RunSummary:
        """The run so far, or as it ended."""
        now = self._stopped_ts if self._stopped_ts is not None else self._last_ts
        first = self.first_burn_s(now)
        reason = self._reason
        store = None
        if reason is not None:
            store = self._fit_c if self._fit_c is not None else STORE_C_BY_REASON.get(reason)
        ret, flow, shared = self._at_stop or (None, None, None)
        return RunSummary(
            kind=self.kind, started_ts=self.started_ts, stopped_ts=self._stopped_ts,
            stop_reason=reason, first_burn_s=first, heavy=self._heavy,
            stored_kwh=stored_kwh(first, self._cfg) if first is not None else None,
            store_estimate_c=store,
            counts_as_reheat=reason in _REHEATS, full_cycle=self.full_cycle,
            stop_return_c=ret, stop_flow_c=flow, stop_shared=shared,
        )

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "started_ts": self.started_ts,
            "full_cycle": self.full_cycle, "skip_already_full": self.skip_already_full,
            "first_on_ts": self._first_on_ts, "joined": self._joined,
            "burn_open": self._burn_open,
            "awaiting_end": self._awaiting_end, "cut_out_flagged": self._cut_out_flagged,
            "first_out_seen": self._first_out_seen, "first_burn_s": self._first_burn_s,
            "eff_since": self._eff_since, "eff_off_since": self._eff_off_since, "heavy": self._heavy,
            "first_cut_out_ts": self._first_cut_out_ts, "pause_open": self._pause_open,
            "room_in_pause": self._room_in_pause, "qualified": self._qualified,
            "fit_c": self._fit_c, "room_end_since": self._room_end_since,
            "burned_s": self._burned_s, "burn_on_ts": self._burn_on_ts,
            "limit_burned_s": self.limit_burned_s, "done_at_limit": self.done_at_limit,
            "burn_shared": self._burn_shared, "last_out_return_c": self._last_out_return_c,
            "last_out_flow_c": self._last_out_flow_c,
            "last_out_shared": self._last_out_shared,
            **({"stop_return_c": self._at_stop[0], "stop_flow_c": self._at_stop[1],
                "stop_shared": self._at_stop[2]} if self._at_stop is not None else {}),
            "reason": self._reason.value if self._reason else None,
            "stopped_ts": self._stopped_ts, "last_ts": self._last_ts,
        }

    @classmethod
    def restore(cls, data: dict, cfg: HotWaterConfig, *,
                observer_cfg: BoilerObserverConfig | None = None) -> RunJudge:
        """Raises ValueError (KeyError, TypeError) for a save that is not one.

        The burn the save was in is not known to the new observer (a restart
        is a gap): its next flame is read as the burn carrying on, and its
        flame-out as that burn's end.
        """
        judge = cls(cfg, str(data["kind"]), _number(data["started_ts"]),
                    full_cycle=bool(data["full_cycle"]),
                    skip_already_full=bool(data.get("skip_already_full", False)),
                    observer_cfg=observer_cfg)
        judge._first_on_ts = _opt(data.get("first_on_ts"))
        judge._joined = bool(data.get("joined", False))
        judge._burn_open = bool(data.get("burn_open", False))
        judge._awaiting_end = bool(data.get("awaiting_end", False))
        judge._cut_out_flagged = bool(data.get("cut_out_flagged", False))
        judge._first_out_seen = bool(data.get("first_out_seen", False))
        judge._first_burn_s = _opt(data.get("first_burn_s"))
        judge._eff_since = _opt(data.get("eff_since"))
        judge._eff_off_since = _opt(data.get("eff_off_since"))
        judge._heavy = bool(data.get("heavy", False))
        judge._first_cut_out_ts = _opt(data.get("first_cut_out_ts"))
        judge._pause_open = bool(data.get("pause_open", False))
        judge._room_in_pause = bool(data.get("room_in_pause", False))
        judge._qualified = bool(data.get("qualified", False))
        judge._fit_c = _opt(data.get("fit_c"))
        # (A save from before 2.28.1's hold: the hold starts again at the
        # first step that sees no zone calling.)
        judge._room_end_since = _opt(data.get("room_end_since"))
        if "burned_s" in data:
            judge._burned_s = max(0.0, _number(data["burned_s"]))
            judge._burn_on_ts = _opt(data.get("burn_on_ts"))
        else:
            # A save from before 2.28.9: the first burn is known, later ones
            # are not (counted as none: the safe side, a cycle reaching its
            # limit on less is left pending as before).  An open burn after
            # the first counts from the save's last step.
            first_on, first_s = judge._first_on_ts, judge._first_burn_s
            if judge._first_out_seen and first_on is not None and first_s is not None:
                judge._burned_s = max(0.0, first_on + first_s - max(first_on, judge.started_ts))
            if judge._burn_open:
                judge._burn_on_ts = (first_on if not judge._first_out_seen
                                     else _number(data.get("last_ts", judge.started_ts)))
        judge.limit_burned_s = _opt(data.get("limit_burned_s"))
        judge.done_at_limit = bool(data.get("done_at_limit", False))
        # A save from before 2.28.10: the burns' sharing is not known (taken
        # as shared), nor are their readings; a stop it already decided
        # recorded none.
        judge._burn_shared = data.get("burn_shared", True) is not False
        judge._last_out_shared = data.get("last_out_shared", True) is not False
        judge._last_out_return_c = _opt_finite(data.get("last_out_return_c"))
        judge._last_out_flow_c = _opt_finite(data.get("last_out_flow_c"))
        if "stop_return_c" in data or "stop_flow_c" in data:
            shared = data.get("stop_shared")
            judge._at_stop = (_opt_finite(data.get("stop_return_c")),
                              _opt_finite(data.get("stop_flow_c")),
                              shared if isinstance(shared, bool) else None)
        reason = data.get("reason")
        judge._reason = StopReason(reason) if reason else None
        judge._stopped_ts = _opt(data.get("stopped_ts"))
        judge._last_ts = _number(data.get("last_ts", judge.started_ts))
        return judge

    def clamp_to(self, now: float) -> None:
        """Times from the future count as now (a save from a clock that ran ahead)."""
        self.started_ts = min(self.started_ts, now)
        self._last_ts = min(self._last_ts, now)
        for name in ("_first_on_ts", "_eff_since", "_eff_off_since", "_first_cut_out_ts",
                     "_stopped_ts", "_room_end_since", "_burn_on_ts"):
            value = getattr(self, name)
            if value is not None and value > now:
                setattr(self, name, now)


class BufferVerdict(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    NO_RELIGHT = "no_relight"


class BufferJudge:
    """Judges a buffer attempt (section 3.4) from the first relight after it.

    ``started_ts``: the switch-on.  ``pre_attempt_relight_return_c``: the
    return where the room's own burn began before the attempt (cycling
    restarts were at 59.2-60.1 °C); None skips the early success test.
    """

    def __init__(self, cfg: HotWaterConfig, started_ts: float,
                 pre_attempt_relight_return_c: float | None) -> None:
        self._cfg = cfg
        self.started_ts = started_ts
        self.pre_return_c = pre_attempt_relight_return_c
        self.relight_ts: float | None = None
        self._out_ts: float | None = None
        self._out_awaiting_end = False
        self._verdict = BufferVerdict.PENDING
        self.detail = ""
        # The attempt ended because the room's load went before its cut-out
        # (2.28.6): the seconds from the load going to the cut-out.  Set with
        # the verdict, which ends the run in the same step: not saved.
        self.room_left_s: float | None = None
        self._load_left_ts: float | None = None

    @property
    def verdict(self) -> BufferVerdict:
        return self._verdict

    def update(self, view: ObserverView, events: list[BurnerEvent], *,
               load_left_ts: float | None = None) -> BufferVerdict:
        """``load_left_ts``: as for :meth:`RunJudge.update`.  A cut-out that
        follows the room's load going is no failure: the attempt ends as "the
        room's call ended" (``NO_RELIGHT``, ``room_left_s`` set)."""
        if self._verdict is not BufferVerdict.PENDING:
            return self._verdict
        cfg = self._cfg
        now = view.ts
        self._load_left_ts = load_left_ts
        for event in events:
            if event.kind is BurnerEventKind.FLAME_ON:
                if self.relight_ts is None:
                    self.relight_ts = event.ts
            elif event.kind is BurnerEventKind.FLAME_OUT:
                if self.relight_ts is None or self._out_ts is not None:
                    continue       # the burn that was cutting out before the attempt
                self._out_ts = event.ts
                self._out_awaiting_end = True
                if event.likely_cut_out:
                    return self._failed(event.ts)
            elif self._out_awaiting_end:
                self._out_awaiting_end = False
                if event.ended_by == ENDED_BY_CALL:
                    return self._set(BufferVerdict.NO_RELIGHT, "the room's call ended")
                if event.ended_by == ENDED_BY_CUT_OUT:
                    return self._failed(self._out_ts or now)
        if self.relight_ts is None:
            if now - self.started_ts >= cfg.buffer_no_relight_s:
                return self._set(BufferVerdict.NO_RELIGHT, "no relight in "
                                 f"{cfg.buffer_no_relight_s / 60:.0f} min")
            return self._verdict
        if self._out_ts is not None:
            return self._verdict      # waiting for how that burn ended
        since = now - self.relight_ts
        if (view.lit and not view.stale and self.pre_return_c is not None
                and view.return_c is not None and since >= cfg.buffer_return_check_s
                and view.return_c <= self.pre_return_c - cfg.buffer_return_drop_c):
            self.detail = (f"return {view.return_c:.0f} against {self.pre_return_c:.1f} before")
            return self._set(BufferVerdict.SUCCESS, self.detail)
        if view.lit and not view.stale and since >= cfg.buffer_judge_s:
            self.detail = f"{since / 60:.0f} min without a cut-out"
            return self._set(BufferVerdict.SUCCESS, self.detail)
        return self._verdict

    def _failed(self, out_ts: float) -> BufferVerdict:
        assert self.relight_ts is not None
        left = room_left_before(out_ts, self._load_left_ts, self._cfg.buffer_room_gone_s,
                                self._cfg.buffer_room_gone_min_s)
        if left is not None:
            self.room_left_s = left
            return self._set(BufferVerdict.NO_RELIGHT,
                             f"the room's call ended {left:.0f} s before a cut-out")
        after = max(0.0, out_ts - self.relight_ts)
        if after <= self._cfg.buffer_judge_s:
            return self._set(BufferVerdict.FAILED,
                             f"cut-out {after / 60:.0f} min after the relight")
        # A cut-out after the judging time: the flame had stayed on, a success.
        return self._set(BufferVerdict.SUCCESS, f"{after / 60:.0f} min without a cut-out")

    def _set(self, verdict: BufferVerdict, detail: str) -> BufferVerdict:
        self._verdict = verdict
        if detail:
            self.detail = detail
        return verdict

    def shift(self, delta_s: float) -> None:
        self.started_ts += delta_s
        if self.relight_ts is not None:
            self.relight_ts += delta_s
        if self._out_ts is not None:
            self._out_ts += delta_s

    def to_dict(self) -> dict:
        return {"started_ts": self.started_ts, "pre_return_c": self.pre_return_c,
                "relight_ts": self.relight_ts, "out_ts": self._out_ts,
                "out_awaiting_end": self._out_awaiting_end,
                "verdict": self._verdict.value, "detail": self.detail}

    @classmethod
    def restore(cls, data: dict, cfg: HotWaterConfig) -> BufferJudge:
        """Raises ValueError (KeyError, TypeError) for a save that is not one."""
        judge = cls(cfg, _number(data["started_ts"]), _opt(data.get("pre_return_c")))
        judge.relight_ts = _opt(data.get("relight_ts"))
        judge._out_ts = _opt(data.get("out_ts"))
        judge._out_awaiting_end = bool(data.get("out_awaiting_end", False))
        judge._verdict = BufferVerdict(data.get("verdict", "pending"))
        judge.detail = str(data.get("detail", ""))
        return judge

    def clamp_to(self, now: float) -> None:
        self.started_ts = min(self.started_ts, now)
        if self.relight_ts is not None:
            self.relight_ts = min(self.relight_ts, now)
        if self._out_ts is not None:
            self._out_ts = min(self._out_ts, now)


def _finite(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _number(value: object) -> float:
    """A finite number from a save; ValueError otherwise."""
    if not _finite(value):
        raise ValueError(f"not a number: {value!r}")
    return float(value)  # type: ignore[arg-type]


def _opt_finite(value: object) -> float | None:
    """A finite number, else None (never raises)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _opt(value: object) -> float | None:
    return None if value is None else _number(value)
