"""
Hot water controller: when to switch the Tado hot water on and hand it back.

Dependency order (HA-free): parameters.py -> boiler.py -> hotwater_schedule.py
-> hotwater_judge.py -> hotwater_controller.py.  The module imports only
those and the standard library; the manager (WP8) feeds it and sends what it
says.

The manager calls :meth:`HotWaterController.step` every 60 s and at every
pipe report with the observer's view and events (:class:`ControllerInputs`),
and sends the one command a :class:`Decision` may carry:

- ``timer_on``: ``tado.set_water_heater_timer`` with ``timer_s`` as the
  ``time_period``.  Every switch-on is timed to the run's cap (75 min, 120
  for a full cycle), so a dead Home Assistant, Roomstat or network ends the
  hot water by itself.
- ``auto``: ``water_heater.set_operation_mode: auto``, the one way a run ends.
  A MANUAL off is never sent (Tado's own schedule is at Off, so ``auto`` is
  off).

The manager answers each command with :meth:`command_result` and one of
three outcomes.  **The zone's state is the truth; a call's result is only a
hint.**

- ``ok``: the call went through.
- ``not_sent``: nothing went out (the Tado entity is missing or unavailable).
  The only certain failure: a switch-on is retried every minute for 5 min
  and then given up (a scheduled run, see ``_SCHEDULED``, goes on every 5
  min until the next anchor less the 90-minute gap, so a Tado outage at
  07:00 does not cost the run; so does one whose sends were proved not to
  have landed, the owed path below), an ``auto`` every 30 s (the Tado timer
  is the backstop).  Each retry first looks at the zone: heat shown from this
  run's earlier send confirms it, and nothing more is sent.
- ``unknown``: the call was sent and timed out or raised.  Home Assistant's
  Tado services set the overlay and then await a full Tado refresh, so such
  a call has often landed.  It is handled exactly as ``ok``: the run is
  judged from that send on, and the zone's state decides.

A switch-on that was sent (``ok`` or ``unknown``) is confirmed by the zone
showing heat that is its own (``_heat_is_new``), or (a run that does not
start on a room's burn) by a flame lit within ``flame_confirm_s`` of a send
while no zone Roomstat knows of calls; until then it is *verified*: not
shown after ``verify_s``, it is sent again, at most ``verify_max_resends``
times, then the run goes on with the ``switch_on_unconfirmed`` warning.  A
run never sends more than ``switch_on_max_sends`` switch-ons that may have
landed (``switch_on_limit``), and none while the zone shows heat.

A scheduled run whose switch-ons were proved not to have landed (every one
``unknown``, and the zone unavailable or reported without heat after the
last answer: ``_not_landed``) is *owed*: not judged, tried again on the
pace until its deadline, at most ``owed_max_sends`` times (``_owe``).

A run that saw no flame ends as ``satisfied`` (the zone showed it, right
after a completed weekly full cycle: the cylinder did not ask), ``no_flame``
(the boiler did not fire: its own warning), or as before when the zone never
showed it (``_no_flame_outcome``).  An ``auto`` that was sent counts as taken once the
zone is seen without heat after it; only heat shown for the whole
``verify_s`` since sends it again, at most ``verify_max_resends`` times.
What a run does and when
it stops is the judges' (hotwater_judge.py); what this module adds is the
rest of section 3-4 of the design: the calendar (anchors, the early window,
the skip rule, the 90-minute gap), buffer attempts at a room's cut-out, the
weekly full cycle, away, arrival and vacation, off, the timed mode when the
pipe sensors are stale, hot water that someone else started, restarts and a
clock that went back.

States (``Phase``), section 3.5: off, vacation, idle, calling (switched on,
waiting for the flame), heating (the first burn), buffer_trial, full_cycle
(past the first cut-out), timed (the pipe sensors are stale), tado_off (the
owner holds hot water off in the Tado app).

The owner's OFF in the Tado app (the zone ``off`` with its overlay on,
``ControllerInputs.tado_held_off``; fifth review MINOR 4) wins while it
lasts: no switch-on and no ``auto`` is sent.  A run that falls in it waits
(``_Run.held_since``) and starts when it ends, until its deadline; a
confirmed run of ours that it ends is over (booked as ended by the call, not
a reheat).  The buttons are refused.

Run starts, in the order an idle step looks for them:

1. hot water that someone else started (the Tado app, an automation) is
   observed as an ``outside`` run: left to run, judged for the books, and a
   MANUAL heat is ended after 75 min;
2. the vacation's return (a full cycle) once someone is home, close, or due
   within 120 min, but only after presence has been seen away since the
   vacation began (switched on while at home, it just stops the runs until
   it is switched off);
3. the arrival run while away: someone due within 45 min or close, the last
   reheat over 4 h old;
4. the anchor: from an hour before it, the first of a room-only
   ``likely_cut_out`` (early), a room burn already firing for 2 min in the
   last 15 min (join) and the anchor itself;
5. a buffer attempt at a room's cut-out, anywhere in the day.

A run never starts later than its anchor, except one that Home Assistant
missed (down, or the controller off the air): it is started late when it is
at most 30 min late, and counted missed beyond that (the full cycle then
stays pending).  The skip rule (a reheat ended in the 90 min before the
anchor) and the 90-minute gap apply to anchor, early and join runs; the
button, the full cycle, the arrival, the vacation's return and buffer
attempts are exempt.

Buffer attempts (section 3.4) need a ``likely_cut_out`` with a watched zone
calling and no room stopping its own heat in the last 3 min, an idle
controller in auto (no run on, no ``auto`` waiting, the zone showing no heat,
not switched off in the Tado app, the pipes not stale, not reduced away
mode), no lockout, and no attempt yet in this heat-up episode (a room's
episode counter has not moved since the last attempt).  How recently a
reheat ended does not matter (owner, 6 Dec 2026: "Let it start again if the
room ends up cycling"; until 2.28.1 no attempt came within 90 min of a
reheat, which on 6 Dec left the living room cycling at 07:04 and 07:10, 7
and 13 min after the early run's efficient stop).  A buffer attempt is
never the weekly full cycle: a pending one waits for the next run of another
kind.  The lockout is 30 min after an attempt that failed (owner, 5 Dec
2026) and after a buffer run that a cut-out with hot water on ended (the
cylinder takes no more); with the episode rule and a 10-min spacing after
any buffer run's end (``buffer_min_spacing_s``) it keeps attempts from
repeating.  A buffer run is not stopped by S1 or S2: it lasts until no room
has called for ``buffer_room_end_hold_s`` (``ROOM_CALL_ENDED``), a cut-out,
the call ending or the cap (the judge's module docstring).  A cut-out that
follows the room's load going (2.28.6: no zone calling, the last one gone
``buffer_room_gone_min_s`` to ``buffer_room_gone_s`` before the flame-out
was seen) is the room's valve
closing, not a full cylinder: the run ends as ``ROOM_CALL_ENDED``, with no
lockout and no reheat (a later "no flame" still says the cylinder may be
full, ``_buffer_cut_out_ts``).  The controller keeps when the load went
(``_track_load``): the step at which the last calling zone stopped calling,
or, earlier, the moment its Roomstat room went to coast or stop
(``rooms_shut``; a zone whose room shut its valve within the window no
longer counts as calling whatever its heating % still shows).  A zone whose
sensor is not read keeps its last reading for ``zone_unknown_keep_s``, both
ways (the manager's); one with no reading in that time is in
``zones_unknown``, one that may call for a flame's proof and the full
cycle's pause.  A buffer run's flame is the room's: its reheat is booked
(``last_reheat``) but never touches what a satisfied cylinder is judged on
(``last_run_result``, ``_last_own_reheat_ts``), so a run with no flame is
satisfied only after a completed full cycle, buffer runs or not; a "no
flame" after a buffer run a cut-out ended says the cylinder may be full.  A
buffer run that saw a flame makes the store estimate a lower bound
(``store_estimate_is_minimum``).

Stop by hand (2.28.7, ``stop_by_hand``; owner, 9 Dec 2026: "Is there a way
to terminate the hot water early?"): the Stop button and the
``roomstat.hot_water_stop`` service end the run of ours that is on, of any
kind, by the ordinary hand-back (``auto``, with its outcome and verify
rules; never a Tado OFF), or close it with nothing sent when none of its
switch-ons went out.  Refused, with a reason, when there is nothing of
Roomstat's to stop: no run, a hand-back already on its way, hot water that
someone else started (left to run and observed: it is ended in the Tado
app), the owner's OFF in the Tado app, a command still out.  The stopped
run (``STOPPED_BY_HAND``) is not a reheat: no store estimate, no
``last_reheat``, so the skip rule, the 90-minute gap and the 12-hour check
do not count it and the next anchor runs at its own time; an anchor that
came due while it ran is served by it (no late start after the press); a
full cycle stays pending; no early, join, buffer or arrival run starts for
``hand_stop_hold_s`` (``hand_stop_until``).  The memory a satisfied
cylinder is judged on (``last_run_result``) is left as it was.

Not in the manager's way: nothing here reads a clock but the ``now`` it is
given, and the observer's timestamps (``view.ts``) are the same clock.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from enum import StrEnum

from .boiler import BurnerEvent, BurnerEventKind, ObserverView
from .hotwater_judge import (
    BufferJudge,
    BufferVerdict,
    RunJudge,
    RunSummary,
    StopReason,
)
from .hotwater_schedule import (
    anchor_covered,
    full_cycle_due,
    full_cycle_overdue,
    in_early_window,
    next_anchor,
)
from .parameters import HW_STATE_LAG_S, BoilerObserverConfig, HotWaterConfig

SAVE_VERSION = 1

MODE_AUTO = "auto"
MODE_OFF = "off"

ACTION_TIMER_ON = "timer_on"
ACTION_AUTO = "auto"

# What a call came to (``command_result``).  ``not_sent`` is the only certain
# failure; ``unknown`` (a timeout, or an error raised after the call went
# out) may have landed and is settled by the zone's state.
OUTCOME_OK = "ok"
OUTCOME_NOT_SENT = "not_sent"
OUTCOME_UNKNOWN = "unknown"
_OUTCOMES = (OUTCOME_OK, OUTCOME_NOT_SENT, OUTCOME_UNKNOWN)

# An anchor Home Assistant missed is started when it is at most this late.
# The 75-min windows of the old schedule are the yardstick: a run that starts
# within half an hour of its anchor still serves the hour it was meant for.
LATE_ANCHOR_S = 1800.0

# The pipe sensors must be stale this long before the timed mode starts.  The
# observer's own "stale" is 15 min of silence, or a sensor reporting
# unavailable (which a restart of the sensor does for seconds); this keeps one
# dropped report from switching a judged run to the fixed timer.
STALE_GRACE_S = 300.0

# The wall clock went back when a step is earlier than the last one by more
# than this (a step may legitimately repeat the same second).
CLOCK_BACK_S = 5.0

# A command the manager never answered has an unknown outcome after this long
# (it may be stuck in a call that landed).
RESULT_TIMEOUT_S = 120.0

# A Tado cloud state shows a new overlay 6-180 s after a command (median 152
# s, 2 Nov 2026), so "Tado shows heat" is not believed this long after our
# own last command: it may be ours that it shows.
OUTSIDE_LAG_S = HW_STATE_LAG_S

# A run that shows no flame this many times in a row is a repair (section
# 3.7: "repair after 3 runs in a row").
FAILED_RUNS_REPAIR = 3

# The fill gauge: the return climbs from the mains-fed 35 °C to 62 °C as the
# cylinder fills (design 5.2).  The full end is the return's ceiling, 2 °C
# under the flow the boiler is set to (2.28.9: it follows
# ``flow_setting_c``; 62 at the recorded 64).
GAUGE_EMPTY_C = 35.0
GAUGE_FULL_C = 62.0
GAUGE_FULL_UNDER_SETTING_C = 64.0 - GAUGE_FULL_C

_MAX_ANCHOR_STEPS = 400

# A stop by hand warns when the next scheduled run is further away than this
# (2.28.7 review, MINOR-1): a whole anchor interval (7 h) less the hour's
# early window, so a morning or afternoon run stopped by hand says it, and
# the evening run stopped (the 07:00 run next, 10 h away) does too.
HAND_STOP_GAP_WARN_S = 6 * 3600.0

# How a run that saw no flame ended (``RunSummary.outcome``, ``_no_flame_outcome``).
OUTCOME_SATISFIED = "satisfied"
OUTCOME_SATISFIED_AGAIN = "satisfied_again"
OUTCOME_NO_FLAME = "no_flame"
OUTCOME_UNCONFIRMED = "unconfirmed"
OUTCOME_UNSEEN = "unseen"
# What the last completed run of ours came to (the "not two satisfied runs in
# a row" memory): a real reheat, a satisfied run, a run whose switch-on the
# zone showed but the boiler did not fire for, or a failed one.
RESULT_REHEAT = "reheat"
RESULT_SATISFIED = "satisfied"
RESULT_NO_FLAME = "no_flame"
RESULT_FAILED = "failed"
_RESULTS = (RESULT_REHEAT, RESULT_SATISFIED, RESULT_NO_FLAME, RESULT_FAILED)
# ``last_full_cycle_basis`` of a full cycle complete at its two-hour limit
# with the boiler burning for most of it (2.28.9); the others are "pause",
# "cap" (60 min after the first cut-out) and "timed".
BASIS_LIMIT = "limit"
# The one-off repair of a full cycle a build before 2.28.9 left pending at
# its limit (``repair_full_cycle_at_limit``): how far over the limit its end
# may be (the step that ended it), and how old it may be (the burn records
# are kept 7 days).
REPAIR_LIMIT_SLACK_S = 300.0
REPAIR_MAX_AGE_S = 7 * 86400.0


class WarningLine(str):
    """An activity line the manager logs as a warning (a run given up, a
    boiler that did not fire), not as info."""

    __slots__ = ()


class Phase(StrEnum):
    OFF = "off"
    VACATION = "vacation"
    IDLE = "idle"
    CALLING = "calling"
    HEATING = "heating"
    BUFFER_TRIAL = "buffer_trial"
    FULL_CYCLE = "full_cycle"
    TIMED = "timed"
    TADO_OFF = "tado_off"


class RunKind(StrEnum):
    ANCHOR = "anchor"
    EARLY = "early"
    JOIN = "join"
    BUFFER = "buffer"
    MANUAL = "manual"
    FULL_CYCLE = "full_cycle"
    ARRIVAL = "arrival"
    VACATION_RETURN = "vacation_return"
    TIMED = "timed"
    OUTSIDE = "outside"


# Kinds the manager may ask for with request().
_REQUESTABLE = frozenset({
    RunKind.MANUAL, RunKind.FULL_CYCLE, RunKind.ARRIVAL, RunKind.VACATION_RETURN,
    RunKind.ANCHOR, RunKind.EARLY, RunKind.JOIN,
})
# Runs that keep trying to switch on after the first 5 minutes (a slow retry
# until ``_Run.retry_until_ts``): the anchors and what stands in for them.  A
# button press, a buffer attempt and the full cycle button are given up after
# the first window: the owner is there to press again.
_SCHEDULED = frozenset({
    RunKind.ANCHOR, RunKind.EARLY, RunKind.JOIN, RunKind.TIMED,
    RunKind.ARRIVAL, RunKind.VACATION_RETURN,
})
# Runs the owner asked for by hand: one that finds no flame right after a
# satisfied run is the same cylinder, still satisfied (not a fault, not proof).
_BY_HAND = frozenset({RunKind.MANUAL, RunKind.FULL_CYCLE})
# Kinds that ignore the 90-minute gap, the skip rule and the buffer lockout.
_EXEMPT = frozenset({
    RunKind.MANUAL, RunKind.FULL_CYCLE, RunKind.ARRIVAL, RunKind.VACATION_RETURN,
})
# Runs that start at a room's cut-out or on a burn under way: the pipes' gap
# then carries the room's load, so the "already full" rule is not read
# (judge docstring, ``skip_already_full``).
_ROOM_LOAD = frozenset({RunKind.EARLY, RunKind.JOIN, RunKind.BUFFER})


@dataclass(frozen=True)
class ControllerInputs:
    """What the controller wants at each step (the manager fills it).

    ``mode``: the water heater's operation mode, ``"auto"`` or ``"off"``.
    ``vacation``: its away mode.  ``view`` and ``events``: the burner
    observer's picture and the events since the last step.
    ``tado_heat_shown``: the Tado water heater shows heat (None unknown).
    ``zones_calling``: the watched zones whose Tado heating % is above 0 (the
    Roomstat rooms, and the master bathroom while its circuit is not
    ``no_heating_circuit``).  ``room_burn_firing_s``: how long a burn that is
    not ours has been lit, None when none is.  ``room_heatup_episodes``: per
    room, a counter that moves when it enters ``heat`` or a full push.
    ``room_stopped_ts``: when a room last went from heat to coast or stop.
    ``someone_home`` (None unknown), ``arrival_ts`` (the first expected
    arrival), ``someone_close``.

    Beyond the design's list, both optional: ``pause_points`` is the
    observer's ``pause_points()`` read when a flame lit after a pause with no
    room calling (the store fit of a full cycle), and ``tado_heat_manual`` is
    True when the heat Tado shows is a MANUAL overlay with no end (the water
    heater's ``overlay`` attribute), which is stopped after the run cap where
    a timer from outside is left to run.  ``tado_off_seen_ts`` is the last
    time the manager read the zone as not heating (None: never): a state that
    went off and on again between two steps still shows in it, so an ``auto``
    that did take is not sent again over someone else's heat.  ``mono``: a
    monotonic clock (None: the wall clock stands in), on which "no step for
    ``watchdog_s``" is judged, so a step of the wall clock is no stall.
    ``tado_state_ts``: when Home Assistant last reported the zone's state
    (its ``last_reported``, moved by every write, an unchanged state's
    included; None: not known).  A state reported after a switch-on's answer
    is the cloud's own data then: showing no heat, it proves the switch-on
    did not land.  ``tado_unavailable``: the zone's entity is missing or
    unavailable (a Tado refresh failed).  With neither, nothing is proved
    and a run keeps the rules for a switch-on that may have landed.
    ``tado_overlay_on``: the zone's overlay sensor (None: not configured,
    missing or unavailable).  An overlay that is on means the zone has taken
    something, whatever its mode shows, so it is never proof that a
    switch-on did not land.  ``tado_held_off``: the zone shows ``off`` with
    its overlay on: the owner holds hot water off in the Tado app (a timed or
    manual OFF there); nothing is sent while it lasts.
    ``rooms_shut``: per Roomstat room whose regulator is in coast or stop
    (the valve told to shut), when it went there from another mode (rooms
    not shut, or shut since before the manager saw them, are left out).  A
    zone whose room shut its valve within ``buffer_room_gone_s`` counts as
    no longer calling for a buffer run's cut-out, whatever its heating %
    still shows (the cloud's % follows the valve 30 s to 3 min late).
    ``zones_unknown``: the watched zones whose heating sensor (or circuit
    select) is unavailable or unknown now.  ``zones_calling`` holds such a
    zone while its last known value was calling and is at most
    ``zone_unknown_keep_s`` old (the manager's); for a flame's proof that no
    zone calls, and for the full cycle's pause, a zone in
    ``zones_unknown`` counts as one that may call.
    """

    now: float
    mode: str
    vacation: bool
    view: ObserverView
    events: list[BurnerEvent]
    tado_heat_shown: bool | None = None
    zones_calling: frozenset[str] = frozenset()
    room_burn_firing_s: float | None = None
    room_heatup_episodes: dict[str, int] = field(default_factory=dict)
    room_stopped_ts: float | None = None
    someone_home: bool | None = None
    arrival_ts: float | None = None
    someone_close: bool | None = None
    pause_points: tuple[tuple[float, float], ...] = ()
    tado_heat_manual: bool = False
    tado_off_seen_ts: float | None = None
    mono: float | None = None
    tado_state_ts: float | None = None
    tado_unavailable: bool = False
    tado_overlay_on: bool | None = None
    tado_held_off: bool = False
    zones_unknown: frozenset[str] = frozenset()
    rooms_shut: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Command:
    """``action``: ``"timer_on"`` or ``"auto"``.  ``timer_s``: the Tado
    timer of a switch-on (None for auto).  ``reason``: for the activity log."""

    action: str
    timer_s: int | None
    reason: str


@dataclass
class Decision:
    """What a call decided: at most one command, the activity lines to log
    (oldest first), ``finished``: the run that was closed by this call (its
    stop acknowledged or given up), for the statistics, and ``refused``: why
    a stop by hand did nothing."""

    command: Command | None = None
    lines: list[str] = field(default_factory=list)
    finished: RunSummary | None = None
    # Why a stop by hand was refused (``stop_by_hand``; None: not refused,
    # or not a stop by hand).
    refused: str | None = None


# ----------------------------------------------------------------------
# The state of a run in progress
# ----------------------------------------------------------------------


@dataclass
class _Stop:
    """An ``auto`` that is due (a run's end, or the hand-back of off and
    vacation), until the manager says it was taken."""

    reason: str                  # the command's reason
    first_ts: float
    next_try_ts: float
    deadline_ts: float
    attempts: int = 0
    handback: bool = False

    def to_dict(self) -> dict:
        return {"reason": self.reason, "first_ts": self.first_ts,
                "next_try_ts": self.next_try_ts, "deadline_ts": self.deadline_ts,
                "attempts": self.attempts, "handback": self.handback}

    @classmethod
    def from_dict(cls, data: dict) -> _Stop:
        return cls(str(data["reason"]), _num(data["first_ts"]), _num(data["next_try_ts"]),
                   _num(data["deadline_ts"]), int(data.get("attempts", 0)),
                   bool(data.get("handback", False)))


@dataclass
class _Verify:
    """An ``auto`` that was sent (``ok`` or ``unknown``), until the zone is
    seen without heat after it (a switch-on's check is the run's own,
    ``_Run.verify_until_ts``).  While it is kept, the zone has not been seen
    without heat since ``sent_ts``: the moment it is, the check is dropped."""

    action: str
    deadline_ts: float
    sent_ts: float = 0.0         # when the command went out

    def to_dict(self) -> dict:
        return {"action": self.action, "deadline_ts": self.deadline_ts,
                "sent_ts": self.sent_ts}

    @classmethod
    def from_dict(cls, data: dict) -> _Verify:
        return cls(str(data["action"]), _num(data["deadline_ts"]), _num(data["sent_ts"]))


@dataclass
class _Run:
    kind: RunKind
    full_cycle: bool
    timer_s: int
    started_ts: float
    judge: RunJudge
    buffer: BufferJudge | None = None
    # A switch-on of this run has been sent (``ok`` or ``unknown``): it may
    # have landed, so the run is judged from that send on (``first_sent_ts``).
    live: bool = False
    # When the current series of switch-on attempts began (the pace and the
    # window of the retries of a switch-on that could not be sent).
    first_try_ts: float = 0.0
    # The retry of a switch-on that could not be sent (None: none due), and
    # how many could not be sent in a row.
    next_try_ts: float | None = None
    attempts: int = 0
    no_flame_used: int = 0
    timed_end_ts: float | None = None
    observe_only: bool = False
    outside_manual: bool = False
    saw_flame: bool = False
    buffer_outcome: str | None = None
    reason_text: str = ""
    retry_until_ts: float | None = None
    slow_noted: bool = False
    # The switch-on is known to have landed: the zone showed heat after it
    # was sent, or (a kind that does not start on a room's own burn) a flame
    # lit after it while no room called.  A run that never confirms is not
    # booked as a reheat (``_begin_stop``).
    confirmed: bool = False
    # Switch-ons sent again because the zone did not show the last one.
    verify_resends: int = 0
    # Switch-ons that were sent (``ok`` or ``unknown``; the bound,
    # ``switch_on_max_sends``), the first and the last one's time, the
    # moment the last must show by (None: nothing to check), the one that is
    # out with no answer yet (a restart reads it as ``unknown``), and the
    # error of the last unknown outcome (for the line when the zone shows it).
    sent: int = 0
    first_sent_ts: float | None = None
    last_sent_ts: float | None = None
    verify_until_ts: float | None = None
    sending_ts: float | None = None
    unknown_error: str | None = None
    # When the last switch-on's answer came (or its outcome was taken as
    # unknown): a zone state reported after it is the cloud's data from then.
    last_answer_ts: float | None = None
    # A switch-on of this run was answered ``ok``: Tado took the write, so a
    # zone that then shows no heat is a frozen or lying state, not proof that
    # nothing landed (the owed path is closed for the run).
    any_ok: bool = False
    # The owed path (a scheduled run whose switch-ons Tado did not take):
    # its deadline (fixed at the start), the switch-ons proved not to have
    # landed (bounded by ``owed_max_sends``), the first of them (the pace),
    # and whether the slow pace was said.
    owed_until_ts: float | None = None
    unlanded: int = 0
    owed_first_ts: float | None = None
    owed_slow_noted: bool = False
    # Switch-ons of an owed run whose only proof of not landing was the zone
    # being unavailable: in Home Assistant 2026.11 a write can land and its
    # zone read then fail (fifth review MINOR 1), so a flame lit within
    # ``flame_confirm_s`` of one of them, with no zone calling, still
    # confirms the run (until a state reported after the answer shows no
    # heat, which is proof).
    unavailable_sends: list[float] = field(default_factory=list)
    # The owner holds hot water off in the Tado app: since when this run has
    # waited for that to end (None: not waiting).  Nothing is sent meanwhile.
    held_since: float | None = None
    # Heat was shown when this series of switch-ons began (the previous run's
    # heat inside its hand-back's lag): such heat proves nothing (``_heat_is_new``).
    heat_at_send: bool = False
    # The previous run's ``auto`` was still waiting to show when this run began.
    stale_auto_ts: float | None = None
    # What confirmed the switch-on: "zone" (it showed heat) or "flame".
    confirmed_by: str | None = None
    # How a run that saw no flame ends (``RunSummary.outcome``).
    no_flame_outcome: str | None = None
    # The pipe sensors were stale during the run: its "no flame" may be a
    # flame nobody could see.
    blind: bool = False

    @property
    def owed(self) -> bool:
        """Switch-ons of this run were proved not to have landed, and none
        is out or judged now: the run is owed its reheat."""
        return self.unlanded > 0 and not self.live

    @property
    def acked(self) -> bool:
        """The run is judged: a switch-on was sent (the earlier name)."""
        return self.live

    def to_dict(self) -> dict:
        return {
            "kind": self.kind.value, "full_cycle": self.full_cycle, "timer_s": self.timer_s,
            "started_ts": self.started_ts, "judge": self.judge.to_dict(),
            "buffer": self.buffer.to_dict() if self.buffer else None,
            # ``acked`` for a downgrade: the earlier build reads it as "judged".
            "live": self.live, "acked": self.live, "first_try_ts": self.first_try_ts,
            "next_try_ts": self.next_try_ts, "attempts": self.attempts,
            "no_flame_used": self.no_flame_used, "timed_end_ts": self.timed_end_ts,
            "observe_only": self.observe_only, "outside_manual": self.outside_manual,
            "saw_flame": self.saw_flame, "buffer_outcome": self.buffer_outcome,
            "reason_text": self.reason_text, "retry_until_ts": self.retry_until_ts,
            "confirmed": self.confirmed, "verify_resends": self.verify_resends,
            "sent": self.sent, "first_sent_ts": self.first_sent_ts,
            "last_sent_ts": self.last_sent_ts, "verify_until_ts": self.verify_until_ts,
            "sending_ts": self.sending_ts, "unknown_error": self.unknown_error,
            "last_answer_ts": self.last_answer_ts, "any_ok": self.any_ok,
            "owed_until_ts": self.owed_until_ts, "unlanded": self.unlanded,
            "owed_first_ts": self.owed_first_ts, "owed_slow_noted": self.owed_slow_noted,
            "unavailable_sends": list(self.unavailable_sends), "held_since": self.held_since,
            "heat_at_send": self.heat_at_send, "stale_auto_ts": self.stale_auto_ts,
            "confirmed_by": self.confirmed_by, "no_flame_outcome": self.no_flame_outcome,
            "blind": self.blind,
        }

    @classmethod
    def from_dict(cls, data: dict, cfg: HotWaterConfig,
                  observer_cfg: BoilerObserverConfig) -> _Run:
        buffer = data.get("buffer")
        # A save from the previous build has ``acked`` (an ``ok`` answer came)
        # and none of the send bookkeeping: an acked run had sent one.
        live = _bool(data.get("live", data.get("acked", False)))
        first_try = _num(data.get("first_try_ts", 0.0))
        unknown = data.get("unknown_error")
        sending = _opt(data.get("sending_ts"))
        if "live" not in data and not live:
            # The previous build saved before each send and read a timeout
            # as a failure: a run not acked there may have a switch-on out
            # that landed.  Read as one sent at the first try (unknown).
            sending = first_try
        kind = RunKind(data["kind"])
        full_cycle = bool(data["full_cycle"])
        judge = RunJudge.restore(data["judge"], cfg, observer_cfg=observer_cfg)
        if kind is RunKind.BUFFER and full_cycle:
            # 2.28.0 made a buffer attempt the full cycle when one was
            # pending.  A buffer run is never one now: it carries on as a
            # buffer run (the cycle is still pending: only a completed cycle
            # clears it), its Tado timer as it was sent.
            full_cycle = False
            judge.full_cycle = False
        return cls(
            kind=kind, full_cycle=full_cycle,
            timer_s=int(data["timer_s"]), started_ts=_num(data["started_ts"]),
            judge=judge,
            buffer=BufferJudge.restore(buffer, cfg) if buffer else None,
            live=live, first_try_ts=first_try,
            next_try_ts=_opt(data.get("next_try_ts")), attempts=int(data.get("attempts", 0)),
            no_flame_used=int(data.get("no_flame_used", 0)),
            timed_end_ts=_opt(data.get("timed_end_ts")),
            observe_only=_bool(data.get("observe_only", False)),
            outside_manual=_bool(data.get("outside_manual", False)),
            saw_flame=_bool(data.get("saw_flame", False)),
            buffer_outcome=data.get("buffer_outcome"),
            reason_text=str(data.get("reason_text", "")),
            retry_until_ts=_opt(data.get("retry_until_ts")),
            # A save from before the field: the run counts as it did.
            confirmed=_bool(data.get("confirmed", True)),
            verify_resends=int(data.get("verify_resends", 0)),
            sent=int(data.get("sent", 1 if live else 0)),
            first_sent_ts=_opt(data.get("first_sent_ts", first_try if live else None)),
            last_sent_ts=_opt(data.get("last_sent_ts", first_try if live else None)),
            verify_until_ts=_opt(data.get("verify_until_ts")),
            sending_ts=sending,
            unknown_error=None if unknown is None else str(unknown),
            last_answer_ts=_opt(data.get("last_answer_ts")),
            # A save from before the owed path: a judged run may have had an
            # ``ok`` answer, so it keeps the rules for a switch-on that may
            # have landed.
            any_ok=_bool(data.get("any_ok", live)),
            owed_until_ts=_opt(data.get("owed_until_ts")),
            unlanded=_int(data.get("unlanded", 0)),
            owed_first_ts=_opt(data.get("owed_first_ts")),
            owed_slow_noted=_bool(data.get("owed_slow_noted", False)),
            unavailable_sends=[_num(t) for t in data.get("unavailable_sends", [])],
            held_since=_opt(data.get("held_since")),
            heat_at_send=_bool(data.get("heat_at_send", False)),
            stale_auto_ts=_opt(data.get("stale_auto_ts")),
            confirmed_by=_str_or_none(data.get("confirmed_by")),
            no_flame_outcome=_str_or_none(data.get("no_flame_outcome")),
            blind=_bool(data.get("blind", False)),
        )


class HotWaterController:
    """The hot water controller.  See the module docstring.

    Public state (read by the manager, the sensors and the card):
    ``phase`` / ``phase_reason``; ``run``: the summary of the run in progress
    (or the one just ended, until its ``auto`` is taken), None when idle;
    ``last_reheat``: the last run that put heat in the cylinder;
    ``last_full_cycle_ts`` / ``last_full_cycle_basis`` / ``full_cycle_pending``;
    ``next_run_ts`` / ``next_run_early_from_ts``; ``buffer_lockout_until``;
    ``hand_stop_until``; ``can_stop``;
    ``buffer_attempts_today``; ``tado_calls_today``; ``last_command``;
    ``warnings``; ``vacation_over`` (the vacation has ended by itself: the
    manager clears the water heater's away mode); ``stalled``;
    ``consecutive_failed_runs``.
    """

    def __init__(self, cfg: HotWaterConfig, tz: tzinfo, *,
                 observer_cfg: BoilerObserverConfig | None = None) -> None:
        self.cfg = cfg
        self.tz = tz
        self._obs_cfg = observer_cfg or BoilerObserverConfig()
        self.phase = Phase.IDLE
        self.phase_reason = ""
        self.run: RunSummary | None = None
        self.last_reheat: RunSummary | None = None
        self.last_full_cycle_ts: float | None = None
        self.last_full_cycle_basis: str | None = None
        self.full_cycle_pending = False
        self.next_run_ts: float | None = None
        self.next_run_early_from_ts: float | None = None
        self.buffer_lockout_until: float | None = None
        # After a stop by hand, no run starts by itself (early, join, buffer,
        # arrival) until then (``hand_stop_hold_s``); anchors run as ever.
        self.hand_stop_until: float | None = None
        self.buffer_attempts_today: list[tuple[float, str]] = []
        self.tado_calls_today = 0
        self.last_command: tuple[float, str, bool, str | None, str] | None = None
        self.stalled = False
        self.vacation_over = False
        self.consecutive_failed_runs = 0
        self._run: _Run | None = None
        self._stop: _Stop | None = None
        self._inflight: tuple[str, float] | None = None
        self._last_step: float | None = None
        # The same two moments on the monotonic clock (``ControllerInputs.
        # mono``): "no step for ``watchdog_s``" is judged on it.
        self._last_step_mono: float | None = None
        self._first_seen_mono: float | None = None
        self._first_seen_ts: float | None = None
        self._day: str | None = None
        self._anchor_ts: float | None = None
        self._anchor_index = 0
        self._anchor_from: float | None = None
        self._mode_off = False
        self._vacation = False
        self._timed = False
        self._stale_since: float | None = None
        self._active_since: float | None = None
        self._relight_return_c: float | None = None
        self._attempt_snapshot: dict[str, int] | None = None
        # When the last buffer run ended (any ending): the next attempt waits
        # ``buffer_min_spacing_s`` from it.
        self._last_buffer_end_ts: float | None = None
        # The room's load (2.28.6, ``_track_load``): the zones calling at the
        # last step (those whose room shut its valve within
        # ``buffer_room_gone_s`` left out), and, while none calls, when the
        # last of them went and which (None: a zone calls, or none went).
        self._load_calling: frozenset[str] = frozenset()
        self._load_left_ts: float | None = None
        self._load_left_names: tuple[str, ...] = ()
        # The store estimate is a lower bound: a buffer run that saw a flame
        # ended since the last reheat that booked an estimate (it may have
        # taken the cylinder up to its thermostat).
        self.store_estimate_is_minimum = False
        # The end of the last reheat that was not a buffer run (a satisfied
        # cylinder is judged on it), and the end of the last buffer run a
        # cut-out ended since then (only the words of a "no flame" line).
        self._last_own_reheat_ts: float | None = None
        self._buffer_cut_out_ts: float | None = None
        self._handback_done = False
        self._vacation_returned = False
        self._vacation_armed = False
        self._verify: _Verify | None = None
        self._verify_resends = 0
        self.stop_unconfirmed = False
        # The switch-on was sent again ``verify_max_resends`` times and the
        # zone still does not show it: the run goes on (its Tado timer and the
        # no-flame and cap rules bound it), the warning says so.
        self.switch_on_unconfirmed = False
        # The run sent ``switch_on_max_sends`` switch-ons and wanted another:
        # none more is sent (kept until the next run starts).
        self.switch_on_limit = False
        # Tado did not take a scheduled run's switch-on (the owed path): kept
        # until a switch-on of any run is confirmed, or hot water is handed
        # to Tado (off, vacation).
        self.switch_on_not_taken = False
        # A run whose switch-on the zone showed found no flame and was not a
        # satisfied cylinder: kept until a real reheat.
        self.no_flame = False
        # The last completed run of ours (``RESULT_*``) and the last
        # satisfied run's end: one satisfied run counts once as proof of hot
        # water for the 12-hour check, never two in a row.
        self.last_run_result: str | None = None
        self.last_satisfied_ts: float | None = None
        self.satisfied_today = 0
        self.satisfied_total = 0
        # The zone's heat as the last step saw it (a switch-on sent while it
        # is shown cannot be confirmed by that heat alone).
        self._shown_last: bool | None = None
        self._arrival_done = False
        # The owner holds hot water off in the Tado app (the last step's
        # ``tado_held_off``): nothing is sent while it lasts.
        self._held_off = False
        self._last_error: str | None = None
        self._notes: list[str] = []
        self._finished: list[RunSummary] = []

    # ------------------------------------------------------------------
    # Public reads
    # ------------------------------------------------------------------

    @property
    def warnings(self) -> list[str]:
        """Problems the manager shows, as of the last completed step (the HA
        side asks :meth:`warnings_at` with the wall clock instead)."""
        return self.warnings_at(self._last_step)

    def warnings_at(self, now: float | None, *, step_failing: bool = False,
                    mono: float | None = None) -> list[str]:
        """Problems the manager shows (``Hot water problem``, repairs), judged
        at ``now``.

        The manager passes the wall clock and whether its last step raised:
        the checks that tell a failing controller from a working one must not
        depend on the step that is failing.  ``stalled``: the last step raised
        (``step_failing``), or no step has completed for ``watchdog_s`` (a run
        or not), on the monotonic clock ``mono`` when the manager gives one
        (a step of the wall clock is no stall).  ``no_reheat``: no reheat for
        ``no_heat_repair_s`` since the
        later of the last one and when the controller was last active, read
        from the clock, not from the last step's time."""
        found: list[str] = []
        if self._timed:
            found.append("sensors_stale")
        if self.stalled or (now is not None and self._not_stepping(now, step_failing, mono)):
            found.append("stalled")
        if self._stop is not None and self._stop.attempts > 0:
            found.append("stop_failed")
        if self.consecutive_failed_runs >= FAILED_RUNS_REPAIR:
            found.append("runs_failing")
        if self._run is not None and not self._run.confirmed and self._run.attempts > 0:
            found.append("switch_on_failed")
        if self.stop_unconfirmed:
            found.append("stop_unconfirmed")
        if self.switch_on_unconfirmed:
            found.append("switch_on_unconfirmed")
        if self.switch_on_limit:
            found.append("switch_on_limit")
        if self.switch_on_not_taken:
            found.append("switch_on_not_taken")
        if self.no_flame:
            found.append("no_flame")
        if now is not None and self._no_reheat(now):
            found.append("no_reheat")
        if now is not None and full_cycle_overdue(self._dt(now), self.last_full_cycle_ts,
                                                  self.cfg):
            found.append("full_cycle_overdue")
        return found

    def _not_stepping(self, now: float, step_failing: bool, mono: float | None = None) -> bool:
        """The step raised, or none has completed for ``watchdog_s`` (on the
        monotonic clock when there is one)."""
        if step_failing:
            return True
        if mono is not None:
            return self._mono_age(mono) >= self.cfg.watchdog_s
        return now - self._last_alive(now) >= self.cfg.watchdog_s

    def _mono_age(self, mono: float) -> float:
        """Monotonic seconds since the last completed step, or since the
        controller was first asked about on this clock (a restart starts a
        new monotonic clock: a saved step time means nothing on it)."""
        if self._first_seen_mono is None or self._first_seen_mono > mono:
            self._first_seen_mono = mono
        last = self._last_step_mono
        alive = self._first_seen_mono if last is None else max(last, self._first_seen_mono)
        return mono - alive

    def _last_alive(self, now: float) -> float:
        """The later of the last completed step and the first time the
        controller was asked about (a restored save's step time can be hours
        old, a controller whose step never completed has none)."""
        if self._first_seen_ts is None or self._first_seen_ts > now:
            self._first_seen_ts = now
        last = self._last_step
        return self._first_seen_ts if last is None else max(last, self._first_seen_ts)

    @property
    def commands_settled(self) -> bool:
        """Nothing of ours is waiting to go out or owed: no command in flight,
        no ``auto`` waiting to be taken, and no run whose switch-on is waiting
        for a retry, could not be sent, is owed or is out with no answer.
        With the zone available again this is the evidence that the commands
        work (the manager then forgets the calls that could not be sent;
        fifth review MINOR 2)."""
        if self._inflight is not None or self._stop is not None:
            return False
        run = self._run
        if run is None or run.observe_only:
            return True
        return not (run.owed or run.attempts > 0 or run.next_try_ts is not None
                    or run.sending_ts is not None)

    @property
    def can_stop(self) -> bool:
        """A run of Roomstat's is on that Stop would end now (the card shows
        its Stop control from this, ``run_can_stop``): a run of ours (not
        heat someone else started), not already being handed back, and not
        held by the owner's OFF in the Tado app, in auto, not on vacation.
        Changes only when the run starts or ends, the hand-back begins, or
        the phase changes (the app's off), never within a run."""
        run = self._run
        return (run is not None and not run.observe_only and self._stop is None
                and not self._held_off and not self._mode_off and not self._vacation)

    @property
    def full_cycle_overdue_now(self) -> bool:
        if self._last_step is None:
            return False
        return full_cycle_overdue(self._dt(self._last_step), self.last_full_cycle_ts, self.cfg)

    def store_estimate_c(self, now: float) -> float | None:
        """The cylinder's mean temperature: the last reheat's estimate less
        the standing loss since (draws are not known, so a drawn store is
        lower still).  None before any reheat."""
        last = self.last_reheat
        if last is None or last.store_estimate_c is None or last.stopped_ts is None:
            return None
        hours = max(0.0, now - last.stopped_ts) / 3600.0
        return last.store_estimate_c - self.cfg.standing_loss_c_per_h * hours

    def fill_gauge_pct(self, view: ObserverView) -> int | None:
        """How full the cylinder reads during the first burn: the return from
        35 °C to 2 °C under the flow setting (62 °C at 64), as a percentage.  None outside a first burn, or when the
        picture cannot be used."""
        run = self._run
        if run is None or self._stop is not None or not run.judge.in_first_burn:
            return None
        if view.stale or view.return_c is None or not math.isfinite(view.return_c):
            return None
        full_c = self.cfg.flow_setting_c - GAUGE_FULL_UNDER_SETTING_C
        if not full_c > GAUGE_EMPTY_C + 1.0:
            full_c = GAUGE_FULL_C
        pct = (view.return_c - GAUGE_EMPTY_C) / (full_c - GAUGE_EMPTY_C) * 100.0
        return int(round(min(100.0, max(0.0, pct))))

    def repair_full_cycle_at_limit(self, runs: Sequence[object],
                                   burns: Sequence[tuple[float, float]],
                                   now: float) -> str | None:
        """Once, at start (2.28.9): a full cycle a build before 2.28.9 ended
        at its two-hour limit with the boiler burning throughout, booked as
        not finished (``cap``, the cycle pending), counts as done under the
        new rule (:meth:`RunJudge.cap_reason`).  Returns the activity line,
        or None when nothing matches; never raises.

        ``runs``: the statistics' kept runs (``BoilerStats.runs()``: each a
        run summary's dict).  ``burns``: (start, end) of the statistics'
        burn records.  It matches only when every one of these holds, so it
        cannot take an older or a different run:

        - the cycle is pending, no run or hand-back is on, and the last run
          of ours that was a reheat (``last_run_result`` ``reheat``, at
          ``last_own_reheat_ts``) ended after the last completed cycle;
        - the kept run that ended then (within 1 s) is not a buffer run or
          heat from outside, ended at ``cap``, counted as a reheat, lasted
          the full cycle's limit (``full_cycle_timer_s`` to 5 min over it:
          an ordinary run's cap is ``run_cap_s``, 75 min; a restart past a
          run's timer ends it at its restart time, which this window and the
          burns below leave out), at most 7 days ago;
        - its first burn spanned it (``first_burn_s`` at least its length);
        - the burn records give the flame ``full_cycle_limit_burn_s`` or
          more inside it (the new rule's own guard).

        Done: the cycle is dated at the run's end (``last_full_cycle_ts``,
        the next one due ``full_cycle_interval_days`` from it), its basis
        ``limit``, nothing pending.  Nothing else changes (the last reheat,
        the store estimate, the statistics as stored).  Once done the cycle
        is not pending, so a second call changes nothing.
        """
        try:
            return self._repair_full_cycle_at_limit(runs, burns, now)
        except Exception:  # noqa: BLE001 - a repair that cannot be made is not made
            return None

    def _repair_full_cycle_at_limit(self, runs: Sequence[object],
                                    burns: Sequence[tuple[float, float]],
                                    now: float) -> str | None:
        cfg = self.cfg
        end = self._last_own_reheat_ts
        if (not self.full_cycle_pending or self._run is not None or self._stop is not None
                or self.last_run_result != RESULT_REHEAT or not _finite(end)
                or not _finite(now) or not 0.0 <= now - end <= REPAIR_MAX_AGE_S
                or cfg.run_cap_s >= cfg.full_cycle_timer_s
                or not (_finite(cfg.full_cycle_limit_burn_s)
                        and cfg.full_cycle_limit_burn_s > 0)):
            return None
        match = None
        for item in runs:
            if not isinstance(item, dict):
                continue
            stopped = item.get("stopped_ts")
            if _finite(stopped) and abs(stopped - end) <= 1.0:
                match = item
        if match is None:
            return None
        started, first = match.get("started_ts"), match.get("first_burn_s")
        if (match.get("kind") in (RunKind.BUFFER.value, RunKind.OUTSIDE.value)
                or match.get("stop_reason") != StopReason.CAP.value
                or match.get("counts_as_reheat") is not True
                or not _finite(started) or not _finite(first)):
            return None
        stopped = float(match["stopped_ts"])
        length = stopped - started
        if not cfg.full_cycle_timer_s <= length <= cfg.full_cycle_timer_s + REPAIR_LIMIT_SLACK_S:
            return None
        if first < length:
            return None
        last = self.last_full_cycle_ts
        if last is not None and last >= started:
            return None
        burned = 0.0
        for burn in burns:
            b0, b1 = burn
            if _finite(b0) and _finite(b1):
                burned += max(0.0, min(b1, stopped) - max(b0, started))
        if burned < cfg.full_cycle_limit_burn_s:
            return None
        self.last_full_cycle_ts = stopped
        self.last_full_cycle_basis = BASIS_LIMIT
        self.full_cycle_pending = False
        return (f"The full cycle of {self._hhmm(stopped)} counts as done: it ran its "
                f"{length / 60:.0f} min with the boiler burning for "
                f"{min(burned, length) / 60:.0f} of them (2.28.9)")

    def take_notes(self) -> list[str]:
        """Lines from restoring (a corrupt save, a run closed by its timer):
        the next call carries them too, so this is for a manager that wants
        them at start."""
        notes, self._notes = self._notes, []
        return notes

    # ------------------------------------------------------------------
    # The step
    # ------------------------------------------------------------------

    def step(self, inp: ControllerInputs) -> Decision:
        """One step.  The clock of the watchdog (``_last_step``) moves only
        when the step has run to its end: a step that raises must not look
        like a controller that is alive."""
        lines = self._take_lines()
        try:
            return self._step(inp, lines)
        except BaseException:
            self._notes = lines + self._notes
            raise

    def _step(self, inp: ControllerInputs, lines: list[str]) -> Decision:
        now = inp.now
        self._clock(now, lines)
        self._roll_day(now)
        self._mode_off = inp.mode == MODE_OFF
        if inp.mode not in (MODE_AUTO, MODE_OFF) and self._last_error != f"mode:{inp.mode}":
            self._last_error = f"mode:{inp.mode}"
            lines.append(f"Hot water mode {inp.mode!r} is not known: handled as auto")
        if not inp.vacation:
            self._vacation_returned = False
            self._vacation_armed = False
        elif self._seen_away(inp):
            self._vacation_armed = True
        self.vacation_over = inp.vacation and self._vacation_returned
        self._vacation = inp.vacation and not self._vacation_returned
        self._observe(inp, lines)
        self._track_load(inp)
        self._note_held_off(bool(inp.tado_held_off), lines)
        self._shown_last = inp.tado_heat_shown
        if self._run is not None:
            self._confirm(self._run, inp, lines)

        if self.stop_unconfirmed and inp.tado_heat_shown is False:
            # The zone shows no heat at last (its timer ran out, or someone
            # ended it): the warning that the hand-back did not show is over.
            self.stop_unconfirmed = False
            self._verify_resends = 0
        command = self._expire_inflight(now, lines)
        if command is None:
            command = self._check_verify(inp, lines)
        if command is None:
            command = self._advance(inp, lines)
        if command is None:
            command = self._due_command(now, lines)
        self._last_step = now
        if inp.mono is not None:
            self._last_step_mono = inp.mono
            if self._first_seen_mono is None:
                self._first_seen_mono = inp.mono
        if self.stalled:
            self.stalled = False
            lines.append("Hot water steps are running again")
        self._refresh_phase(now)
        self._publish(now)
        return Decision(command, lines, self._pop_finished())

    def _note_held_off(self, held: bool, lines: list[str]) -> None:
        """The owner's OFF in the Tado app began or ended: one line each."""
        if held == self._held_off:
            return
        self._held_off = held
        lines.append("Hot water is switched off in the Tado app: Roomstat sends nothing until "
                     "that ends" if held else "Hot water: the off in the Tado app has ended")

    @staticmethod
    def _seen_away(inp: ControllerInputs) -> bool:
        """Presence says someone is away (or, with no presence reading, an
        arrival is expected, which only an absence makes)."""
        if inp.someone_home is False:
            return True
        return (inp.someone_home is None and inp.arrival_ts is not None
                and math.isfinite(inp.arrival_ts))

    @property
    def vacation_armed(self) -> bool:
        """Presence has been seen away since the vacation began, so its
        return (a full cycle) may start."""
        return self._vacation_armed

    def arm_vacation(self, armed: bool) -> None:
        """The manager's saved state says the vacation was armed."""
        self._vacation_armed = bool(armed)

    def request(self, kind: RunKind, now: float, *, full_cycle: bool = False,
                tado_heat_shown: bool | None = None,
                tado_held_off: bool | None = None) -> Decision:
        """A run the user (or the manager) asks for: "Hot water now", "Full
        cycle now", the arrival and the vacation's return.  Started at once,
        whatever the 90-minute gap, the skip rule and the lockout say; refused
        while switched off, while a run is on, and while an ``auto`` is
        waiting to be taken, and while the owner holds hot water off in the
        Tado app (``tado_held_off``, the zone read at the press; None: the
        last step's): a timer would end that off, the owner's explicit
        choice, so the message says how to end it instead."""
        lines = self._take_lines()
        if kind not in _REQUESTABLE:
            raise ValueError(f"a {kind} run cannot be requested")
        if tado_heat_shown is not None:
            # What the zone shows now (the last step may be seconds old): heat
            # shown as the switch-on goes out is not its own (``_heat_is_new``).
            self._shown_last = tado_heat_shown
        if self._last_step is not None and now < self._last_step - CLOCK_BACK_S:
            self._clock(now, lines)
        if self._mode_off:
            lines.append("Hot water run not started: hot water is switched off")
            return Decision(None, lines, self._pop_finished())
        if self._vacation:
            lines.append("Hot water run not started: vacation is on (switch the away mode off "
                         "to run hot water again)")
            return Decision(None, lines, self._pop_finished())
        held = self._held_off if tado_held_off is None else bool(tado_held_off)
        if held:
            lines.append("Hot water run not started: hot water is switched off in the Tado app "
                         "(end that off in the app, or let its timer run out, then try again)")
            return Decision(None, lines, self._pop_finished())
        run = self._run
        if (self._stop is None and run is not None and not run.observe_only and not run.live
                and (run.owed or run.attempts > 0)):
            # A run whose switch-on Tado has not taken (owed) or that could
            # not be sent is not running: the button cannot help it.
            why = ("Tado has not taken this run's switch-on" if run.owed
                   else "this run's switch-on could not be sent")
            lines.append(f"Hot water run not started: {why}; it is tried again until "
                         f"{self._hhmm(self._retry_deadline(run))}")
            return Decision(None, lines, self._pop_finished())
        if self._run is not None or self._stop is not None:
            what = "stopping" if self._stop is not None else "already running"
            lines.append(f"Hot water run not started: hot water is {what}")
            return Decision(None, lines, self._pop_finished())
        full = full_cycle or kind in (RunKind.FULL_CYCLE, RunKind.VACATION_RETURN)
        command = self._start(kind, now, lines, full=full, text=f"{kind.value} run requested")
        self._refresh_phase(now)
        self._publish(now)
        return Decision(command, lines, self._pop_finished())

    def stop_by_hand(self, now: float, *, tado_held_off: bool | None = None) -> Decision:
        """The owner pressed Stop (the button, ``roomstat.hot_water_stop``):
        end the run of ours that is on, of any kind, now.

        - Refused (``Decision.refused``, and a line ``Hot water run not
          stopped: …``) when there is nothing of Roomstat's to stop
          (``_stop_refusal``); nothing changes then.
        - A run any of whose switch-ons went out (``_may_have_landed``) is
          handed back with the ordinary ``auto`` (its outcome, retries and
          verify as for any stop; never a Tado OFF); one none of whose
          switch-ons went out (each could not be sent, or none was tried
          yet) is closed with nothing sent.  Either way no switch-on goes
          out for it again (owed, retried or waiting for its flame).
        - Booked as ``STOPPED_BY_HAND``: not a reheat (``_REHEATS``), so the
          store estimate, ``last_reheat``, the skip rule, the 90-minute gap,
          the arrival's age and the 12-hour check read the reheat before
          it, and the next anchor runs at its own time; ``last_run_result``
          (a satisfied cylinder's memory) is left as it was; a flame seen
          clears ``consecutive_failed_runs`` as for any run that saw one.  A
          full cycle stays pending (the next run of any kind is it).  A
          buffer run keeps its bookkeeping (the spacing from its end, the
          store estimate a lower bound once it saw a flame).
        - An anchor that came due while the run was on is served by it (no
          late start seconds after the press), and for ``hand_stop_hold_s``
          no run starts by itself (``hand_stop_until``: no early or join
          start, no buffer attempt, no arrival run); the next anchor after
          the press runs at its own time, and the buttons still start one.

        ``tado_held_off``: the zone read at the press (None: the last
        step's)."""
        lines = self._take_lines()
        if self._last_step is not None and now < self._last_step - CLOCK_BACK_S:
            self._clock(now, lines)
        held = self._held_off if tado_held_off is None else bool(tado_held_off)
        why = self._stop_refusal(held)
        if why is not None:
            lines.append(f"Hot water run not stopped: {why}")
            return Decision(None, lines, self._pop_finished(), refused=why)
        run = self._run
        assert run is not None
        cfg = self.cfg
        landed = self._may_have_landed(run)
        # Nothing is sent for the run again (a retry, an owed try, a
        # no-flame retry, a verify re-send: all go through the run).
        run.next_try_ts = None
        if run.buffer is not None and run.buffer_outcome is None:
            run.buffer_outcome = "stopped"
            if self.buffer_attempts_today:
                ts, _ = self.buffer_attempts_today[-1]
                self.buffer_attempts_today[-1] = (ts, "stopped")
        self.hand_stop_until = now + cfg.hand_stop_hold_s
        served: list[str] = []
        self._serve_anchors_by_stop(now, served)
        what = "full cycle" if run.full_cycle else "run"
        why_on = f" ({run.reason_text})" if run.reason_text else ""
        sent = ("handing it back to Tado" if landed
                else "none of its switch-ons reached Tado, so nothing is handed back")
        nxt = self._after_stop_text(run, now)
        lines.append(
            f"Hot water {what}{why_on} stopped by hand after "
            f"{_hours_minutes(now - run.started_ts)}: {sent}; not counted as a reheat; no "
            f"early, join, buffer or arrival run until {self._hhmm(self.hand_stop_until)}{nxt}")
        lines.extend(served)
        command = self._begin_stop(StopReason.STOPPED_BY_HAND, "stopped_by_hand", now, lines,
                                   send=landed)
        self._refresh_phase(now)
        self._publish(now)
        return Decision(command, lines, self._pop_finished())

    def _after_stop_text(self, run: _Run, now: float) -> str:
        """The end of a stop's line: the next scheduled run and its time, a
        stopped full cycle's place (it stays pending and the next scheduled
        run is it: a Now run and a buffer run are not), and a plain warning
        when nothing reheats for long (2.28.7 review, MINOR-1): the next run
        more than ``HAND_STOP_GAP_WARN_S`` away, or the 12-hour no-reheat
        alert due before it (a stop is not a reheat, so the alert counts
        from the reheat before it)."""
        nxt = self._anchor_ts
        if nxt is None:
            return "; no hot water run is scheduled: press Now if you need one"
        at = self._ahead_hhmm(nxt, now)
        text = f"; the next scheduled run: {at}"
        if run.full_cycle:
            text += f"; the full cycle stays pending: the {at} run will be it"
        base = self._no_reheat_base(now)
        alert = None if base is None else base + self.cfg.no_heat_repair_s
        alert_first = alert is not None and alert < nxt
        if nxt - now > HAND_STOP_GAP_WARN_S or alert_first:
            text += f"; no hot water run before {at}: press Now if you need one"
            if alert_first:
                text += (" (the 12-hour no-reheat alert comes at "
                         f"{self._ahead_hhmm(max(alert, now), now)})")
        return text

    def _stop_refusal(self, held: bool) -> str | None:
        """Why Stop cannot end anything now (None: it can)."""
        if self._stop is not None:
            return "hot water is already being handed back to Tado"
        run = self._run
        if run is None:
            if self._mode_off:
                return "hot water is switched off, Tado has it: no run of Roomstat's is on"
            if self._vacation:
                return "vacation is on: no run of Roomstat's is on"
            if held:
                return "hot water is switched off in the Tado app: no run of Roomstat's is on"
            return "no hot water run of Roomstat's is on"
        if run.observe_only:
            # Heat someone else started (the Tado app, an automation) is left
            # to run and observed: ending it is the owner's, in the app.
            return ("the hot water on now was not started by Roomstat (the Tado app or an "
                    "automation): end it in the Tado app")
        if held:
            # The app's off holds the zone off already; an ``auto`` would end
            # it.  A run of ours waiting for it starts when it ends.
            return ("hot water is switched off in the Tado app, so nothing of Roomstat's is on "
                    f"(its run waiting for that off starts when it ends, until "
                    f"{self._hhmm(self._held_deadline(run))})")
        if self._mode_off or self._vacation:
            return "hot water is being handed back to Tado"
        if self._inflight is not None:
            return "a command to Tado is still on its way: try again in a minute"
        return None

    @staticmethod
    def _may_have_landed(run: _Run) -> bool:
        """A switch-on of the run went out and may be on the zone (answered
        ``ok`` or ``unknown``, out now, judged, or owed: an owed run's
        switch-ons were each sent, and the proof that none landed may be the
        zone's unavailability alone).  Only a run none of whose switch-ons
        went out (each could not be sent, none tried yet, or voided by the
        app's off) has nothing on the zone.  An ``auto`` too many costs one
        Tado call and hands back to Tado's schedule, which is at Off; one
        too few leaves the zone heating up to 75 min."""
        return (run.live or run.confirmed or run.sending_ts is not None or run.sent > 0
                or run.unlanded > 0 or bool(run.unavailable_sends))

    def _serve_anchors_by_stop(self, now: float, lines: list[str]) -> None:
        """Anchors that came due while the stopped run was on are served by
        it: the owner stopped hot water, so none starts late seconds after
        the press.  A full cycle due at one stays pending."""
        if self._anchor_ts is None:
            # (No idle step has placed it yet, e.g. a run restored and
            # stopped before its first step: as ``_sync_anchor`` would.)
            self._set_anchor(self._anchor_from if self._anchor_from is not None else now)
            self._anchor_from = None
        served = 0
        for _ in range(_MAX_ANCHOR_STEPS):
            ts = self._anchor_ts
            if ts is None or ts > now:
                break
            if served < 3:
                label = self.cfg.anchors[self._anchor_index]
                lines.append(f"{label} run at {self._hhmm(ts)} not started: it came due during "
                             "the run stopped by hand")
            served += 1
            self._consume_anchor(lines, "stopped")
        else:
            # (A controller restored after a long outage, Stop pressed before
            # its first step: the anchor ahead of now, as ``_sync_anchor``.)
            self._anchor_ts = None
            self._set_anchor(now)
        if served > 3:
            lines.append(f"Hot water: {served - 3} more runs not started: they came due during "
                         "the run stopped by hand")

    def _hand_hold(self, now: float) -> bool:
        """A stop by hand holds off the runs that start by themselves (early,
        join, buffer, arrival) until ``hand_stop_until``."""
        until = self.hand_stop_until
        return until is not None and now < until

    def command_result(self, action: str, outcome: str | bool, now: float,
                       error: str | None = None) -> Decision:
        """The manager's answer to a command: ``outcome`` is ``ok``,
        ``not_sent`` or ``unknown`` (see the module docstring).  A bool is
        read as ``ok`` (True) or ``not_sent`` (False), the only certain
        failure."""
        lines = self._take_lines()
        command = self._result(action, _outcome(outcome), now, error, lines)
        return Decision(command, lines, self._pop_finished())

    def _result(self, action: str, outcome: str, now: float, error: str | None,
                lines: list[str]) -> Command | None:
        sent_ts = (self._inflight[1] if self._inflight is not None
                   and self._inflight[0] == action else now)
        self._inflight = None
        ok = outcome == OUTCOME_OK
        if outcome != OUTCOME_NOT_SENT:
            self.tado_calls_today += 1
        self.last_command = (now, action, ok, None if ok else (error or "failed"), outcome)
        command: Command | None = None
        had_stop = self._stop is not None
        if action == ACTION_TIMER_ON:
            command = self._switch_on_result(outcome, now, error, sent_ts, lines)
        elif action == ACTION_AUTO:
            self._auto_result(outcome, now, error, lines)
        else:
            lines.append(f"Hot water command result for {action!r} is not known")
        if ok:
            self._last_error = None
        if (outcome != OUTCOME_NOT_SENT and action == ACTION_AUTO and had_stop
                and self._stop is None):
            # Sent (it may have landed): taken once the zone is seen without
            # heat after it; sent again only if it shows heat throughout.
            self._verify = _Verify(action, now + self.cfg.verify_s, sent_ts)
        self._refresh_phase(now)
        self._publish(now)
        return command

    def watchdog(self, now: float, mono: float | None = None) -> Decision:
        """Called by the manager's own 60-s timer, whatever the step loop
        does: no step for ``watchdog_s`` while a run is on ends the run.
        The age is read on the monotonic clock ``mono`` when the manager
        gives one, so a step of the wall clock never ends a run."""
        lines = self._take_lines()
        run = self._run
        last = self._last_step
        if mono is not None:
            age: float | None = self._mono_age(mono)
        else:
            age = None if last is None else now - last
        if (run is None or run.observe_only or age is None or self._stop is not None
                or age < self.cfg.watchdog_s):
            return Decision(None, lines, self._pop_finished())
        self.stalled = True
        lines.append(f"Hot water: no step for {age / 60:.0f} min with a run on: "
                     "handing back to auto")
        command = self._begin_stop(StopReason.WATCHDOG, "watchdog", now, lines)
        self._refresh_phase(now)
        return Decision(command, lines, self._pop_finished())

    # ------------------------------------------------------------------
    # Clock, day, inputs
    # ------------------------------------------------------------------

    def _dt(self, ts: float) -> datetime:
        return datetime.fromtimestamp(ts, self.tz)

    def _hhmm(self, ts: float) -> str:
        return self._dt(ts).strftime("%H:%M")

    def _hhmm_up(self, ts: float) -> str:
        """``HH:MM`` of the minute an event due at ``ts`` happens in, at the
        latest: a time within a minute is shown as the minute after it
        (19:03:57 reads 19:04, the run then ended at the 19:04:01 step)."""
        when = self._dt(ts)
        if when.second or when.microsecond:
            when = when.replace(second=0, microsecond=0) + timedelta(minutes=1)
        return when.strftime("%H:%M")

    def _day_hhmm(self, ts: float, now: float) -> str:
        """``HH:MM`` today, ``yesterday HH:MM`` the day before, else the
        weekday too (the manager's activity log shows another day so)."""
        when, today = self._dt(ts).date(), self._dt(now).date()
        if when == today:
            return self._hhmm(ts)
        if (today - when).days == 1:
            return f"yesterday {self._hhmm(ts)}"
        return self._dt(ts).strftime("%a %H:%M")

    def _ahead_hhmm(self, ts: float, now: float) -> str:
        """``HH:MM`` today, ``tomorrow HH:MM`` the day after, else the
        weekday too (a time ahead of ``now``)."""
        when, today = self._dt(ts).date(), self._dt(now).date()
        if when == today:
            return self._hhmm(ts)
        if (when - today).days == 1:
            return f"tomorrow {self._hhmm(ts)}"
        return self._dt(ts).strftime("%a %H:%M")

    def _clock(self, now: float, lines: list[str]) -> None:
        last = self._last_step
        if last is None or now >= last - CLOCK_BACK_S:
            return
        delta = now - last
        lines.append(f"Clock went back {-delta / 60:.0f} min: the run's elapsed times are kept")
        run = self._run
        if run is not None:
            run.judge.shift(delta)
            if run.buffer is not None:
                run.buffer.shift(delta)
            run.started_ts += delta
            run.first_try_ts += delta
            for name in ("next_try_ts", "timed_end_ts", "first_sent_ts", "last_sent_ts",
                         "verify_until_ts", "sending_ts", "retry_until_ts", "last_answer_ts",
                         "owed_until_ts", "owed_first_ts", "stale_auto_ts", "held_since"):
                value = getattr(run, name)
                if value is not None:
                    setattr(run, name, value + delta)
            run.unavailable_sends = [t + delta for t in run.unavailable_sends]
        stop = self._stop
        if stop is not None:
            stop.first_ts += delta
            stop.next_try_ts += delta
            stop.deadline_ts += delta
        if self._inflight is not None:
            self._inflight = (self._inflight[0], self._inflight[1] + delta)
        if self._verify is not None:
            self._verify.sent_ts += delta
            self._verify.deadline_ts += delta
        if self.buffer_lockout_until is not None:
            self.buffer_lockout_until += delta
        if self.hand_stop_until is not None:
            self.hand_stop_until += delta
        if self._stale_since is not None:
            self._stale_since += delta
        for name in ("last_reheat",):
            summary = getattr(self, name)
            if summary is not None and summary.stopped_ts is not None:
                summary.stopped_ts = min(summary.stopped_ts, now)
        if self.last_satisfied_ts is not None:
            self.last_satisfied_ts = min(self.last_satisfied_ts, now)
        if self._last_buffer_end_ts is not None:
            self._last_buffer_end_ts = min(self._last_buffer_end_ts, now)
        if self._load_left_ts is not None:
            self._load_left_ts = min(self._load_left_ts, now)
        if self._last_own_reheat_ts is not None:
            self._last_own_reheat_ts = min(self._last_own_reheat_ts, now)
        if self._buffer_cut_out_ts is not None:
            self._buffer_cut_out_ts = min(self._buffer_cut_out_ts, now)
        if self.last_full_cycle_ts is not None:
            self.last_full_cycle_ts = min(self.last_full_cycle_ts, now)
        if self._active_since is not None:
            self._active_since = min(self._active_since, now)
        if self.last_command is not None and self.last_command[0] > now:
            self.last_command = (now, *self.last_command[1:])
        self.buffer_attempts_today = [(min(ts, now), what) for ts, what in
                                      self.buffer_attempts_today]
        self._anchor_ts = None
        self._anchor_from = now
        self._last_step = now

    def _roll_day(self, now: float) -> None:
        day = self._dt(now).date().isoformat()
        if day != self._day:
            self._day = day
            self.buffer_attempts_today = []
            self.tado_calls_today = 0
            self.satisfied_today = 0

    def _calling_load(self, inp: ControllerInputs) -> frozenset[str]:
        """The watched zones calling, less those whose Roomstat room shut
        its valve within ``buffer_room_gone_s`` (the cloud's heating % shows
        the valve 30 s to 3 min late; past the window the % is believed, as a
        valve that kept heating after its off does show)."""
        window = self.cfg.buffer_room_gone_s
        shut = inp.rooms_shut or {}
        gone = {name for name in inp.zones_calling
                if _finite(shut.get(name)) and 0.0 <= inp.now - shut[name] <= window}
        return inp.zones_calling - gone

    def _track_load(self, inp: ControllerInputs) -> None:
        """When the room's load went: the step at which the last calling
        zone stopped calling, or the moment its room shut its valve if that
        was earlier.  A zone that left because its sensor is no longer read
        (``zones_unknown``) is not a valve closing."""
        now = inp.now
        calling = self._calling_load(inp)
        if calling:
            self._load_left_ts = None
            self._load_left_names = ()
        elif self._load_calling:
            left = sorted(name for name in self._load_calling - calling
                          if name not in inp.zones_unknown)
            if left:
                shut = inp.rooms_shut or {}
                times = [shut[name] for name in left
                         if _finite(shut.get(name)) and shut[name] <= now]
                self._load_left_ts = min([*times, now])
                self._load_left_names = tuple(left)
            else:
                self._load_left_ts = None
                self._load_left_names = ()
        self._load_calling = calling

    def _load_left(self) -> float | None:
        """When the room's load went, while no zone calls (for the judges)."""
        return None if self._load_calling else self._load_left_ts

    def _observe(self, inp: ControllerInputs, lines: list[str]) -> None:
        """Bookkeeping that reads the inputs whatever the state."""
        now = inp.now
        if self._active_since is None:
            self._active_since = now
        view = inp.view
        if view.stale:
            if self._stale_since is None:
                self._stale_since = now
        else:
            self._stale_since = None
        stale_long = self._stale_since is not None and now - self._stale_since >= STALE_GRACE_S
        if stale_long and not self._timed:
            self._timed = True
            lines.append("Hot water: the pipe sensors are stale: timed runs at the anchors "
                         "until they report again")
        elif not stale_long and self._timed and not view.stale:
            self._timed = False
            lines.append("Hot water: the pipe sensors report again")
        # The return where a room's own burn lit, for a buffer attempt's early test.
        for event in inp.events:
            if event.kind is not BurnerEventKind.FLAME_ON:
                continue
            # A relight the observer confirmed is seen two minutes or more
            # after it began, with the return already warmed by it: the
            # return at its start is the one an ordinary relight is read at.
            ret = event.start_return_c if event.confirmed else view.return_c
            if ret is not None and (self._run is None or self._run.observe_only):
                self._relight_return_c = ret
        if inp.someone_home is True:
            self._arrival_done = False
        if self._mode_off or self._vacation:
            self._active_since = None
        elif self._active_since is None:
            self._active_since = now

    # ------------------------------------------------------------------
    # The advance: what the step decides
    # ------------------------------------------------------------------

    def _advance(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        now = inp.now
        if self._mode_off or self._vacation:
            # Tado has the hot water: no run of ours is owed.
            self.switch_on_not_taken = False
        if self._mode_off:
            return self._advance_handback(inp, lines, off=True)
        if self._vacation:
            command = self._advance_vacation(inp, lines)
            return command
        self._handback_done = False
        run = self._run
        if run is not None:
            if self._stop is not None:
                return None
            if run.observe_only:
                return self._advance_outside(inp, lines)
            return self._advance_run(inp, lines)
        if self._stop is not None:
            return None
        self._sync_anchor(now, lines, allow_late=True)
        outside = self._outside_start(inp, lines)
        if outside:
            return None
        return self._advance_idle(inp, lines)

    # -- off and vacation ---------------------------------------------

    def _end_run_for(self, reason: StopReason, text: str, cmd_reason: str, inp: ControllerInputs,
                     lines: list[str]) -> Command | None:
        run = self._run
        if run is None or self._stop is not None:
            return None
        if run.observe_only:
            self._close_observed(reason, inp.now, lines)
            return None
        lines.append(text)
        return self._begin_stop(reason, cmd_reason, inp.now, lines)

    def _advance_handback(self, inp: ControllerInputs, lines: list[str], *,
                          off: bool) -> Command | None:
        """Switched off (or on vacation): one ``auto``, then nothing."""
        now = inp.now
        self._sync_anchor(now, lines, allow_late=False)
        label = "off" if off else "vacation"
        command = self._end_run_for(
            StopReason.MODE_OFF if off else StopReason.VACATION,
            "Hot water switched off: ending the run" if off
            else "Vacation: ending the run", f"mode_{label}" if off else "vacation", inp, lines)
        if command is not None:
            self._stop.handback = True
            self._handback_done = True
            return command
        if self._run is None and self._stop is None and not self._handback_done:
            self._handback_done = True
            if self._held_off:
                # The app's off holds the zone off already; an ``auto`` would
                # end it (it ends by itself, back to Tado's empty schedule).
                lines.append("Hot water off: it is switched off in the Tado app too; nothing "
                             "is sent")
                return None
            self._stop = _Stop(f"mode_{label}" if off else "vacation", now, now,
                               now + self.cfg.command_retry_for_s, handback=True)
            lines.append("Hot water off: handed back to Tado (auto)" if off
                         else "Vacation: hot water handed back to Tado (auto)")
            return self._emit(ACTION_AUTO, None, self._stop.reason, now)
        return None

    def _advance_vacation(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        now = inp.now
        if self._run is None and self._stop is None and self._due_for_return(inp):
            self._sync_anchor(now, lines, allow_late=False)
            self._vacation_returned = True
            self._vacation = False
            self.vacation_over = True
            self._handback_done = False
            lines.append("Vacation over: someone is on the way home, full cycle run")
            return self._start(RunKind.VACATION_RETURN, now, lines, full=True,
                               text="the vacation's return")
        return self._advance_handback(inp, lines, off=False)

    def _due_for_return(self, inp: ControllerInputs) -> bool:
        """Someone is home, close or due, after presence has been seen away
        since the vacation began.  Switched on while at home, the vacation
        only stops the runs: "someone is home" is then no return."""
        if not self._vacation_armed:
            return False
        if inp.someone_home is True or inp.someone_close is True:
            return True
        return (inp.arrival_ts is not None and math.isfinite(inp.arrival_ts)
                and inp.arrival_ts - inp.now <= self.cfg.vacation_return_lead_s
                and inp.arrival_ts - inp.now > -3600.0)

    # -- idle ----------------------------------------------------------

    def _gap_ok(self, now: float) -> bool:
        """No reheat in the last ``min_gap_s`` (anchor, early, join and
        timed runs; a buffer attempt does not ask, 2.28.1)."""
        ts = self._last_reheat_ts()
        return ts is None or now - ts >= self.cfg.min_gap_s

    def _last_reheat_ts(self) -> float | None:
        last = self.last_reheat
        return None if last is None else last.stopped_ts

    def _advance_idle(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        cfg = self.cfg
        now = inp.now
        view = inp.view
        away = inp.someone_home is False
        # The vacation's own return was handled; the arrival run while away.
        if (away and cfg.arrival_run and not self._arrival_done and not self._hand_hold(now)
                and self._arrival_due(inp)):
            self._arrival_done = True
            return self._start(RunKind.ARRIVAL, now, lines, text="arrival run")
        if self._anchor_ts is None:
            return None
        anchor_ts = self._anchor_ts
        anchor_dt = self._dt(anchor_ts)
        label = self.cfg.anchors[self._anchor_index]
        # Skip: another reheat in the 90 min before the anchor.
        if (now >= anchor_ts - cfg.early_window_s
                and anchor_covered(anchor_dt, self._last_reheat_ts(), cfg.skip_window_s)):
            lines.append(f"{label} run skipped: the reheat that ended at "
                         f"{self._hhmm(self._last_reheat_ts())} covers it")
            self._consume_anchor(lines, "skipped")
            return None
        reduced_block = away and cfg.away_runs == "reduced" and not self._away_run_due(now)
        if now >= anchor_ts:
            if reduced_block:
                lines.append(f"{label} run not started: nobody is home (one run every "
                             f"{cfg.away_interval_s / 3600:.0f} h)")
                self._consume_anchor(lines, "away")
                return None
            if self._timed:
                return self._start_timed_anchor(inp, lines)
            if not self._gap_ok(now):
                lines.append(f"{label} run skipped: a reheat ended at "
                             f"{self._hhmm(self._last_reheat_ts())}, under "
                             f"{cfg.min_gap_s / 60:.0f} min ago")
                self._consume_anchor(lines, "gap")
                return None
            index = self._anchor_index
            self._consume_anchor(lines, None)
            return self._start(RunKind.ANCHOR, now, lines, anchor_index=index,
                               text=f"{label} anchor")
        if self._timed or view.stale or reduced_block or self._held_off or self._hand_hold(now):
            # (Switched off in the Tado app: no early, join or buffer run;
            # the anchor's own run waits for that off to end.  Stopped by
            # hand: none until ``hand_stop_until``; the anchor runs at its
            # own time.)
            return None
        if not (self._gap_ok(now) and in_early_window(self._dt(now), anchor_dt,
                                                      cfg.early_window_s)):
            return self._buffer_trigger(inp, lines)
        # In the early window: the first of a room-only cut-out and a room burn
        # already firing; the anchor itself comes above.
        index = self._anchor_index
        if self._room_only_cut_out(inp):
            self._consume_anchor(lines, None)
            return self._start(RunKind.EARLY, now, lines, anchor_index=index,
                               text=f"{label} anchor started early at a room's cut-out")
        firing = inp.room_burn_firing_s
        if (anchor_ts - now <= cfg.join_burn_s and view.lit and firing is not None
                and firing >= cfg.join_burn_min_firing_s):
            self._consume_anchor(lines, None)
            return self._start(RunKind.JOIN, now, lines, anchor_index=index,
                               text=f"{label} anchor joined a room burn firing for "
                                    f"{firing / 60:.0f} min")
        return self._buffer_trigger(inp, lines)

    def _room_only_cut_out(self, inp: ControllerInputs) -> bool:
        """A ``likely_cut_out`` with a room calling, and not a room's own stop."""
        if not any(e.kind is BurnerEventKind.FLAME_OUT and e.likely_cut_out
                   for e in inp.events):
            return False
        if not inp.zones_calling or inp.tado_heat_shown:
            return False
        stopped = inp.room_stopped_ts
        return stopped is None or inp.now - stopped >= self.cfg.buffer_room_stop_guard_s

    def _arrival_due(self, inp: ControllerInputs) -> bool:
        cfg = self.cfg
        last = self._last_reheat_ts()
        if last is not None and inp.now - last <= cfg.arrival_min_age_s:
            return False
        if inp.someone_close is True:
            return True
        arrival = inp.arrival_ts
        return (arrival is not None and math.isfinite(arrival)
                and -1800.0 <= arrival - inp.now <= cfg.arrival_lead_s)

    def _away_run_due(self, now: float) -> bool:
        last = self._last_reheat_ts()
        return last is None or now - last >= self.cfg.away_interval_s

    def _buffer_trigger(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        cfg = self.cfg
        now = inp.now
        reduced_away = inp.someone_home is False and cfg.away_runs == "reduced"
        if (not cfg.buffer_enabled or self._timed or inp.view.stale or self._run is not None
                or inp.tado_heat_shown or reduced_away):
            return None
        if not self._room_only_cut_out(inp):
            return None
        if self.buffer_lockout_until is not None and now < self.buffer_lockout_until:
            return None
        if self._hand_hold(now):
            return None              # the owner stopped a run (``hand_stop_until``)
        # No reheat gap (owner, 6 Dec 2026): a reheat that ended minutes ago
        # leaves the cylinder near full, and the run then lasts while the
        # room calls (the judge reads neither S1 nor S2 for it); the lockout
        # and the episode rule below keep attempts from repeating, and the
        # spacing bounds them whatever the last one's ending.
        if (self._last_buffer_end_ts is not None
                and now - self._last_buffer_end_ts < cfg.buffer_min_spacing_s):
            return None
        if (self._attempt_snapshot is not None
                and self._attempt_snapshot == inp.room_heatup_episodes):
            return None
        self._attempt_snapshot = dict(inp.room_heatup_episodes)
        self.buffer_attempts_today.append((now, "pending"))
        return self._start(RunKind.BUFFER, now, lines,
                           text="buffer attempt at a room's cut-out")

    # -- the anchors ---------------------------------------------------

    def _sync_anchor(self, now: float, lines: list[str], *, allow_late: bool) -> None:
        """Keep ``_anchor_ts`` at the next anchor not yet served; anchors that
        passed unserved are missed (the full cycle then stays pending)."""
        for _ in range(_MAX_ANCHOR_STEPS):
            if self._anchor_ts is None:
                start = self._anchor_from if self._anchor_from is not None else now
                self._set_anchor(start)
            late = LATE_ANCHOR_S if allow_late else 0.0
            if self._anchor_ts + late >= now:
                break
            label = self.cfg.anchors[self._anchor_index]
            if allow_late:
                why = f"missed (more than {LATE_ANCHOR_S / 60:.0f} min late)"
            else:
                why = "not run: " + ("switched off" if self._mode_off else "vacation")
            lines.append(f"{label} run at {self._hhmm(self._anchor_ts)} {why}")
            self._consume_anchor(lines, "missed")
        else:
            # More anchors than a run of the loop passed (a controller saved
            # months ago and started again now): the rest are missed too, and
            # the next anchor is the one ahead of now, never an old one.
            self._anchor_ts = None
            self._set_anchor(now)
            lines.append("Hot water: the anchors missed while it was not running are skipped")
        self._anchor_from = None

    def _set_anchor(self, from_ts: float) -> None:
        index, moment = next_anchor(self._dt(from_ts), self.cfg.anchors)
        self._anchor_index = index
        self._anchor_ts = moment.timestamp()

    def _consume_anchor(self, lines: list[str], why: str | None) -> None:
        """The anchor is served (``why`` None: a run starts for it) or
        passed.  A full cycle due at it that does not happen stays pending."""
        ts = self._anchor_ts
        if ts is None:
            return
        if why is not None and full_cycle_due(self._dt(ts), self._anchor_index,
                                              self.last_full_cycle_ts, self.cfg,
                                              self.full_cycle_pending):
            if not self.full_cycle_pending:
                lines.append("The full cycle did not run: the next run of any kind will be it")
            self.full_cycle_pending = True
        self._set_anchor(ts + 1.0)

    # -- starting a run ------------------------------------------------

    def _start(self, kind: RunKind, now: float, lines: list[str], *, full: bool | None = None,
               anchor_index: int = -1, text: str = "") -> Command | None:
        cfg = self.cfg
        if kind is RunKind.BUFFER:
            # Never the weekly full cycle (a pending one waits for the next
            # run of another kind): a buffer run serves a room and ends with
            # its call, which a cycle to 59-60 °C must not.
            full = False
        if full is None:
            full = kind is not RunKind.TIMED and full_cycle_due(
                self._dt(now), anchor_index, self.last_full_cycle_ts, cfg,
                self.full_cycle_pending)
        if kind is RunKind.TIMED:
            timer_s = cfg.timed_full_cycle_s if full else cfg.timed_run_s
        else:
            timer_s = cfg.full_cycle_timer_s if full else cfg.run_cap_s
        skip_s1 = kind in _ROOM_LOAD
        judge = RunJudge(cfg, kind.value, now, full_cycle=full, skip_already_full=skip_s1,
                         observer_cfg=self._obs_cfg)
        buffer = None
        if kind is RunKind.BUFFER:
            buffer = BufferJudge(cfg, now, self._relight_return_c)
        run = _Run(kind=kind, full_cycle=full, timer_s=int(timer_s), started_ts=now,
                   judge=judge, buffer=buffer, first_try_ts=now, reason_text=text)
        if kind is RunKind.TIMED:
            run.timed_end_ts = now + timer_s
        self._set_retry_until(run, now)
        if kind in _SCHEDULED:
            # The owed path's deadline, fixed now: the next anchor less the
            # 90-minute gap, at most ``scheduled_retry_max_s`` (a run that
            # began later would be covered by that anchor anyway).
            run.owed_until_ts = run.retry_until_ts
        if self._verify is not None:
            # The previous run's hand-back has not shown yet: heat the zone
            # shows now may be that run's (``_heat_is_new``).
            run.stale_auto_ts = self._verify.sent_ts
        self._verify = None
        self._verify_resends = 0
        self.stop_unconfirmed = False
        self.switch_on_unconfirmed = False
        self.switch_on_limit = False
        self._run = run
        what = "full cycle" if full else "run"
        lines.append(f"Hot water {what} started ({text}), timer {int(timer_s) // 60} min")
        self.run = judge.summary()
        return self._send_switch_on(run, now, kind.value, lines)

    def _start_timed_anchor(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        now = inp.now
        label = self.cfg.anchors[self._anchor_index]
        if not self._gap_ok(now):
            lines.append(f"{label} timed run skipped: a reheat ended at "
                         f"{self._hhmm(self._last_reheat_ts())}")
            self._consume_anchor(lines, "gap")
            return None
        index = self._anchor_index
        self._consume_anchor(lines, None)
        full = full_cycle_due(self._dt(now), index, self.last_full_cycle_ts, self.cfg,
                              self.full_cycle_pending)
        return self._start(RunKind.TIMED, now, lines, full=full, anchor_index=index,
                           text=f"{label} anchor, pipe sensors stale")

    # -- a run in progress ---------------------------------------------

    def _advance_run(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        now = inp.now
        run = self._run
        assert run is not None
        cfg = self.cfg
        # The run's own clock when the sensors are stale (or it started so).
        if self._timed:
            run.blind = True
        if self._timed and run.timed_end_ts is None:
            length = cfg.timed_full_cycle_s if run.full_cycle else cfg.timed_run_s
            run.timed_end_ts = run.started_ts + length
            lines.append("Hot water run carries on on its timer: the pipe sensors are stale")
        elif not self._timed and run.timed_end_ts is not None and run.kind is not RunKind.TIMED:
            run.timed_end_ts = None
        if self._held_off:
            if self._inflight is not None or run.sending_ts is not None:
                return None          # the answer first
            command = self._hold_for_app(run, now, lines)
            if self._run is not run:
                return command
        if run.held_since is not None and not run.live:
            if now > self._held_deadline(run):
                return self._held_give_up(run, now, lines)
            if self._held_off:
                return None
        if not run.live:
            # Nothing has gone out yet (the zone missing or unavailable), or
            # nothing that went out landed (owed): not judged, so a run whose
            # switch-on Tado has not taken is not ended by "no flame"
            # meanwhile; the judges' clocks start at the next send.
            return self._check_giveup(now, lines)
        if self._not_landed(run, inp):
            return self._owe(run, inp, lines)
        # Judged from the first send on, whatever its call returned, and at
        # every step: a step that also sends the switch-on again feeds its
        # events first (none is dropped).
        reason = self._feed_judges(inp, lines)
        view = inp.view
        if run.judge.first_on_ts is not None and not run.saw_flame:
            run.saw_flame = True
            self.consecutive_failed_runs = 0
        if reason is None and run.timed_end_ts is not None and now >= run.timed_end_ts:
            run.judge.finish(StopReason.TIMED_DONE, now)
            reason = StopReason.TIMED_DONE
            lines.append("Hot water timed run is over")
        if reason is None:
            return self._follow_up_switch_on(inp, lines)
        if reason is StopReason.NO_FLAME and run.no_flame_used < cfg.no_flame_retries:
            return self._retry_no_flame(now, lines, shown=inp.tado_heat_shown)
        if reason is StopReason.NO_FLAME:
            run.no_flame_outcome = self._no_flame_outcome(run, now)
            lines.append(self._no_flame_line(run, now))
        else:
            lines.append(self._stop_line(reason, run, view, now))
        return self._begin_stop(reason, reason.value, now, lines)

    # -- switched off in the Tado app -----------------------------------

    def _hold_for_app(self, run: _Run, now: float, lines: list[str]) -> Command | None:
        """The owner holds hot water off in the Tado app (fifth review MINOR
        4).  A confirmed run of ours is over: booked by what its judges saw
        as ended by the call (the judge's S4: the app ended it), so not a
        reheat (the cylinder may be short of its stopping point: the next
        anchor is not skipped), with no ``auto`` (it would end the app's
        off).  A run whose switch-on never showed waits, its switch-ons void
        (the app's off overrode whatever landed), and starts again when that
        off ends, until its deadline (``_held_deadline``)."""
        if run.confirmed:
            lines.append("Hot water run ends: switched off in the Tado app (not counted as a "
                         "reheat; nothing is sent until that off ends)")
            return self._begin_stop(StopReason.CALL_ENDED, "tado_app_off", now, lines)
        if run.live:
            run.live = False
            run.sent = 0
            run.any_ok = False
            run.first_sent_ts = run.last_sent_ts = run.last_answer_ts = None
            run.verify_until_ts = None
            run.verify_resends = 0
            run.no_flame_used = 0
            run.unknown_error = None
            run.unavailable_sends = []
        if run.next_try_ts is None:
            run.next_try_ts = now
        self._note_held(run, now, lines)
        return None

    def _note_held(self, run: _Run, now: float, lines: list[str]) -> None:
        if run.held_since is None:
            run.held_since = now
            lines.append("Hot water run waits: switched off in the Tado app; it starts when "
                         f"that ends (until {self._hhmm(self._held_deadline(run))})")

    def _held_deadline(self, run: _Run) -> float:
        """How long a run waits for the app's off to end: a scheduled run's
        owed deadline (the next anchor less the 90-minute gap, at most 6 h),
        any other run's retry window."""
        if run.owed_until_ts is not None:
            return run.owed_until_ts
        return self._retry_deadline(run)

    def _held_give_up(self, run: _Run, now: float, lines: list[str]) -> Command | None:
        """The app's off outlasted the run's deadline: one line, no warning or
        repair (it is the owner's doing), not counted as failed; the 12-hour
        check does the rest.  Nothing of ours is on: no ``auto``."""
        lines.append("Hot water run given up: hot water was switched off in the Tado app "
                     f"until its deadline ({self._hhmm(now)}); the next run is at its own time")
        run.next_try_ts = None
        return self._begin_stop(StopReason.MODE_OFF, "tado_app_off", now, lines, send=False)

    # -- a switch-on Tado did not take (the owed path) -------------------

    def _not_landed(self, run: _Run, inp: ControllerInputs) -> bool:
        """The run's switch-ons are proved not to have landed: a scheduled
        run, none of whose switch-ons was answered ``ok`` or confirmed (by
        the zone's heat, or a flame that is its own), none out now, and the
        zone either unavailable or reported without heat in a state written
        after the last switch-on's answer (Home Assistant's ``last_reported``:
        that state is the cloud's own data, which shows a landed overlay as
        heat).  A state from before the answer proves nothing, and a zone
        whose reports stopped (frozen) never proves it: such a run keeps the
        rules for a switch-on that may have landed."""
        if (run.kind not in _SCHEDULED or run.confirmed or run.any_ok or not run.live
                or run.sending_ts is not None or self._inflight is not None):
            return False
        if run.last_answer_ts is None:
            return False
        if inp.tado_unavailable:
            return True
        return self._no_heat_reported(run, inp)

    @staticmethod
    def _no_heat_reported(run: _Run, inp: ControllerInputs) -> bool:
        """The zone reported no heat in a state written after the last
        switch-on's answer, with its overlay sensor not on (fifth review MINOR
        6: an overlay that is on has taken something, whatever the mode shows;
        an overlay sensor that cannot say is read as before): the cloud's own
        word that nothing landed."""
        answer = run.last_answer_ts
        return (answer is not None and inp.tado_heat_shown is False
                and inp.tado_state_ts is not None and inp.tado_state_ts > answer
                and inp.tado_overlay_on is not True)

    def _owe(self, run: _Run, inp: ControllerInputs, lines: list[str]) -> Command | None:
        """Tado did not take the run's switch-ons: they are booked as not
        landed (``unlanded``, not against ``switch_on_max_sends``, which is
        for switch-ons that may have landed), the run is no longer judged,
        and it is tried again on the pace (a minute apart for the first
        window, then every ``command_retry_slow_s``) until its deadline
        (``owed_until_ts``) or ``owed_max_sends``.  The next try that lands
        starts the reheat, its judges fresh from that send."""
        cfg = self.cfg
        now = inp.now
        first = run.unlanded == 0
        if run.owed_first_ts is None:
            run.owed_first_ts = (run.first_sent_ts if run.first_sent_ts is not None
                                 else run.last_sent_ts if run.last_sent_ts is not None else now)
        if inp.tado_unavailable:
            # Proved only by the zone being unavailable: a flame near these
            # sends may still be theirs (``_flame_sends``).  Older ones are
            # past their flame window.
            run.unavailable_sends = sorted({
                t for t in (*run.unavailable_sends, run.first_sent_ts, run.last_sent_ts)
                if t is not None and t >= now - cfg.flame_confirm_s})
        run.unlanded += run.sent
        run.sent = 0
        run.live = False
        run.first_sent_ts = None
        run.verify_until_ts = None
        run.verify_resends = 0
        run.no_flame_used = 0
        run.attempts += 1
        run.retry_until_ts = run.owed_until_ts if run.owed_until_ts is not None else now
        why = "the zone is unavailable" if inp.tado_unavailable else \
            "the zone shows no heat after the call"
        error = f": {run.unknown_error}" if run.unknown_error else ""
        run.unknown_error = None
        self.switch_on_not_taken = True
        pace = self._owed_pace(run, now)
        last = run.last_sent_ts if run.last_sent_ts is not None else now
        run.next_try_ts = max(now, last + pace)
        deadline = self._retry_deadline(run)
        if run.next_try_ts > deadline or run.unlanded >= cfg.owed_max_sends:
            return self._owed_give_up(run, now, lines)
        if first:
            lines.append(f"Hot water switch-on: Tado did not take it ({why}{error}); "
                         "trying again")
        if pace >= cfg.command_retry_slow_s and not run.owed_slow_noted:
            run.owed_slow_noted = True
            lines.append("Hot water switch-on keeps failing: trying every "
                         f"{cfg.command_retry_slow_s / 60:.0f} min until "
                         f"{self._hhmm(deadline)} (Tado did not take the switch-on)")
        return None

    def _owed_pace(self, run: _Run, now: float) -> float:
        """An owed run's tries: a minute apart for ``command_retry_for_s``
        from its first switch-on, then every ``command_retry_slow_s``."""
        cfg = self.cfg
        base = run.owed_first_ts if run.owed_first_ts is not None else now
        if now - base >= cfg.command_retry_for_s:
            return cfg.command_retry_slow_s
        return cfg.command_retry_s

    def _owed_give_up(self, run: _Run, now: float, lines: list[str]) -> Command | None:
        """The owed run's deadline (or its bound) has come with nothing
        landed: one warning; ``switch_on_not_taken`` stays (the commands
        failing repair), and the 12-hour check does the rest."""
        since = run.owed_first_ts if run.owed_first_ts is not None else run.started_ts
        lines.append(WarningLine(
            f"Hot water switch-on: Tado did not take any of {run.unlanded} tries since "
            f"{self._hhmm(since)}: run given up; the next run is at its own time"))
        self.switch_on_not_taken = True
        run.next_try_ts = None
        return self._begin_stop(StopReason.COMMAND_FAILED, "switch_on_given_up", now, lines)

    # -- a run with no flame ---------------------------------------------

    def _no_flame_outcome(self, run: _Run, now: float) -> str:
        """How a run that saw no flame ends.

        - ``satisfied``: the zone showed the switch-on, and the last
          completed run was a completed weekly full cycle (the store at
          59-60 °C) that ended at most ``satisfied_max_age_s`` ago: the
          cylinder's own thermostat (set at 60-65 °C) did not ask for heat.
          An ordinary run stops at about 53-55 °C, under that thermostat, so
          the cylinder still asks after one: a run with no flame after it
          is the boiler's (``no_flame``).  Never two in a row: the run after
          it is judged on its own result.
        - ``satisfied_again``: a run asked for by hand (the Now or Full cycle
          button) right after a satisfied run: the same cylinder, still
          satisfied; neither a fault nor proof of hot water, and it changes
          nothing the next scheduled run is judged on.
        - ``no_flame``: the zone showed the switch-on and the boiler did not
          fire, with no fresh full cycle before it: a boiler fault, or a
          cylinder thermostat or zone valve that does not call.
        - ``unseen``: the pipe sensors were stale during the run, so a
          flame may have come unseen: neither a fault nor proof, and the
          memory of the last run is left as it was.
        - ``unconfirmed``: the zone never showed the switch-on (the rules
          for a switch-on that may not have landed)."""
        if not run.confirmed or run.confirmed_by != "zone":
            return OUTCOME_UNCONFIRMED
        if run.blind:
            return OUTCOME_UNSEEN
        age = self.cfg.satisfied_max_age_s
        last = self._last_own_reheat_ts
        if (self.last_run_result == RESULT_REHEAT and last is not None
                and self.last_full_cycle_ts == last and 0.0 <= now - last <= age):
            # The last reheat that was not a buffer run is the completed full
            # cycle (its end is the full cycle's: ``_account``).  A buffer
            # run since does not count either way: its flame is the room's,
            # so it says nothing of the cylinder (review 7 delta D-BLOCKER 1).
            return OUTCOME_SATISFIED
        if (run.kind in _BY_HAND and self.last_run_result == RESULT_SATISFIED
                and self.last_satisfied_ts is not None
                and 0.0 <= now - self.last_satisfied_ts <= age):
            return OUTCOME_SATISFIED_AGAIN
        return OUTCOME_NO_FLAME

    def _no_flame_line(self, run: _Run, now: float) -> str:
        outcome = run.no_flame_outcome
        waited = (run.no_flame_used + 1) * self.cfg.no_flame_s / 60
        if outcome == OUTCOME_SATISFIED:
            last = self.last_full_cycle_ts
            ago = _hours_minutes(now - last) if last is not None else "?"
            return ("Hot water run ends: the cylinder did not ask for heat (full cycle "
                    f"{ago} ago): nothing to do")
        if outcome == OUTCOME_SATISFIED_AGAIN:
            at = self._hhmm(self.last_satisfied_ts) if self.last_satisfied_ts else "?"
            return ("Hot water run ends: the cylinder did not ask for heat (it did not at "
                    f"{at} either): nothing to do")
        if outcome == OUTCOME_UNSEEN:
            return ("Hot water run ends: no flame seen since the pipe sensors reported again "
                    "(a flame while they were stale cannot be seen)")
        if outcome == OUTCOME_NO_FLAME:
            full = ""
            cut = self._buffer_cut_out_ts
            if cut is not None and 0.0 <= now - cut <= self.cfg.satisfied_max_age_s:
                # Only the words: a buffer run may really have filled the
                # cylinder to its thermostat, or its cut-out was the room's
                # own (a dead valve): the alarm stands either way.
                # Only within ``satisfied_max_age_s`` (an older cut-out says
                # nothing of the cylinder now), and the field is kept: the
                # next alarm in that time may have the same cause.
                full = (f"; a buffer run ended at a cut-out at "
                        f"{self._day_hhmm(cut, now)}, so the cylinder may simply "
                        "be full: if the taps run hot, nothing is wrong")
            return WarningLine(
                "Hot water run ends: the zone switched on but the boiler did not fire (no "
                f"flame in {waited:.0f} min): check the boiler's display, the cylinder "
                f"thermostat and the hot water zone valve{full}")
        return f"Hot water run ends: no flame in {waited:.0f} min"

    def _follow_up_switch_on(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        """A run that is judged but whose switch-on has not shown: the retry
        of a send that could not go out, or the check of one that did.

        - Nothing is sent once the zone has shown the switch-on
          (``_confirm`` clears both), nor while a command is out.
        - A switch-on that could not be sent is tried again on the retry
          pace, within the run's window; after it, the run goes on with the
          warning (its judges end it, or its Tado timer).
        - One that was sent (``ok`` or ``unknown``) and is not shown
          ``verify_s`` after its answer is sent again, but only on a state
          that says so (an unknown state waits), at most
          ``verify_max_resends`` times; then the run goes on with the
          ``switch_on_unconfirmed`` warning, never ended for that alone."""
        run = self._run
        assert run is not None
        now = inp.now
        cfg = self.cfg
        if run.confirmed or self._inflight is not None:
            return None
        if run.next_try_ts is not None:
            if now < run.next_try_ts:
                return None
            if now > self._retry_deadline(run):
                run.next_try_ts = None
                run.attempts = 0
                self.switch_on_unconfirmed = True
                lines.append("Hot water: the switch-on could not be sent again: the run goes on "
                             "on its Tado timer and its own rules")
                return None
            return self._send_switch_on(run, now, "retry", lines)
        if run.verify_until_ts is None or now < run.verify_until_ts:
            return None
        if inp.tado_heat_shown is None:
            return None              # a state that says nothing: wait for one that does
        if inp.tado_heat_shown is True:
            return None              # never sent over heat the zone shows
        run.verify_until_ts = None
        if run.verify_resends >= cfg.verify_max_resends:
            self.switch_on_unconfirmed = True
            lines.append(
                f"Hot water: the Tado zone never showed the switch-on "
                f"({run.verify_resends + 1} tries): the run goes on on its Tado timer and "
                "its own rules")
            return None
        run.verify_resends += 1
        run.first_try_ts = now
        self._set_retry_until(run, now)
        lines.append(f"Hot water: Tado does not show the switch-on after {cfg.verify_s:.0f} s "
                     "(the zone is not heating): sending it again")
        return self._send_switch_on(run, now, "verify_resend", lines)

    def _send_switch_on(self, run: _Run, now: float, reason: str,
                        lines: list[str]) -> Command | None:
        """Send the run's switch-on, unless it has sent ``switch_on_max_sends``
        already (a backstop against anything unforeseen): then none, with
        the ``switch_on_limit`` warning, and the run ends by its own rules or
        its Tado timer."""
        if self._held_off:
            # The owner holds hot water off in the Tado app: nothing is sent
            # (the run waits, ``_advance_run``, and goes out once it ends).
            if run.next_try_ts is None:
                run.next_try_ts = now
            self._note_held(run, now, lines)
            return None
        if run.unlanded >= self.cfg.owed_max_sends:
            # A backstop: ``_owe`` gives such a run up first.
            run.next_try_ts = None
            return None
        if run.sent >= self.cfg.switch_on_max_sends:
            run.next_try_ts = None
            if not self.switch_on_limit:
                self.switch_on_limit = True
                lines.append(f"Hot water: {run.sent} switch-ons sent for this run, the most a "
                             "run sends: no more; it ends by its own rules or its Tado timer")
            return None
        if not run.live:
            # The first switch-on of a series: heat already shown now is not
            # its own (``_heat_is_new``).
            run.heat_at_send = self._shown_last is True
        run.held_since = None
        run.sending_ts = now
        return self._emit(ACTION_TIMER_ON, run.timer_s, reason, now)

    def _feed_judges(self, inp: ControllerInputs, lines: list[str]) -> StopReason | None:
        run = self._run
        assert run is not None
        now = inp.now
        view = inp.view
        load_left = self._load_left()
        if run.buffer is not None and run.buffer_outcome is None:
            verdict = run.buffer.update(view, inp.events, load_left_ts=load_left)
            if verdict is BufferVerdict.NO_RELIGHT and run.buffer.room_left_s is not None:
                # A cut-out that followed the room's load going: the room's
                # call ended, the attempt did not fail (2.28.6).
                self._buffer_done(run, "no_relight", now, run.buffer.detail, lines)
                return run.judge.finish(StopReason.ROOM_CALL_ENDED, now)
            if verdict is BufferVerdict.FAILED:
                self._buffer_done(run, "failed", now, run.buffer.detail, lines)
                self.buffer_lockout_until = now + self.cfg.buffer_lockout_s
                return run.judge.finish(StopReason.BUFFER_FAILED, now)
            if verdict is BufferVerdict.NO_RELIGHT:
                self._buffer_done(run, "no_relight", now, run.buffer.detail, lines)
                return run.judge.finish(StopReason.BUFFER_NO_RELIGHT, now)
            if verdict is BufferVerdict.SUCCESS:
                self._buffer_done(run, "success", now, run.buffer.detail, lines)
        reason = run.judge.update(view, inp.events, hot_water_only=not inp.zones_calling,
                                  zone_unknown=bool(inp.zones_unknown),
                                  pause_points=inp.pause_points or None,
                                  load_left_ts=load_left)
        if reason is not None and run.buffer is not None and run.buffer_outcome is None:
            # The run's own rules ended it before the buffer judge had a verdict.
            if reason in (StopReason.EFFICIENT, StopReason.ALREADY_FULL):
                # (Not for a buffer run since 2.28.1: kept for a judge that
                # reads them.)
                self._buffer_done(run, "success", now, f"stopped at {reason.value}", lines,
                                  carries_on=False)
            elif reason is StopReason.CUT_OUT:
                self._buffer_done(run, "failed", now, "cut-out", lines)
                self.buffer_lockout_until = now + self.cfg.buffer_lockout_s
            elif reason is StopReason.ROOM_CALL_ENDED and run.judge.room_left_s is not None:
                self._buffer_done(run, "no_relight", now,
                                  f"the room's call ended {run.judge.room_left_s:.0f} s "
                                  "before a cut-out", lines)
            elif reason is StopReason.ROOM_CALL_ENDED and run.buffer.relight_ts is not None:
                # The flame stayed on from the relight until the room's call
                # ended: the buffer did its job.
                self._buffer_done(run, "success", now, "no cut-out until no room called",
                                  lines, carries_on=False)
            elif reason is StopReason.ROOM_CALL_ENDED:
                self._buffer_done(run, "no_relight", now, "no room calls any more", lines)
            else:
                self._buffer_done(run, "no_relight", now, reason.value, lines)
        elif reason is StopReason.CUT_OUT and run.kind is RunKind.BUFFER:
            # A cut-out with hot water on after the attempt helped: the
            # cylinder takes no more.  The lockout keeps the next room's
            # attempt off it (owner's 30 min).
            self.buffer_lockout_until = now + self.cfg.buffer_lockout_s
            lines.append("Buffer run: a cut-out with hot water on, the cylinder takes no more; "
                         f"no buffer attempt for {self.cfg.buffer_lockout_s / 60:.0f} min")
        return reason

    def _buffer_done(self, run: _Run, outcome: str, now: float, detail: str,
                     lines: list[str], *, carries_on: bool = True) -> None:
        run.buffer_outcome = outcome
        if self.buffer_attempts_today:
            ts, _ = self.buffer_attempts_today[-1]
            self.buffer_attempts_today[-1] = (ts, outcome)
        text = {"success": "Buffer attempt helped", "failed": "Buffer attempt failed",
                "no_relight": "Buffer attempt ended"}[outcome]
        lines.append(f"{text}: {detail}" + (
            "; carries on until no room calls, a cut-out or the cap"
            if outcome == "success" and carries_on else ""))
        if outcome == "failed":
            lines[-1] += f"; no buffer attempt for {self.cfg.buffer_lockout_s / 60:.0f} min"

    def _retry_no_flame(self, now: float, lines: list[str], *,
                        shown: bool | None = None) -> Command | None:
        run = self._run
        assert run is not None
        run.no_flame_used += 1
        # The judges start again (no flame was seen, so nothing is lost) and
        # are fed from now, whatever this send returns: the run is judged.
        run.judge = RunJudge(self.cfg, run.kind.value, now, full_cycle=run.full_cycle,
                             skip_already_full=run.judge.skip_already_full,
                             observer_cfg=self._obs_cfg)
        run.first_try_ts = now
        run.next_try_ts = None
        run.attempts = 0
        self._set_retry_until(run, now)
        if shown is True:
            # The zone shows heat (this run's switch-on, or heat not yet
            # known to be its own): no switch-on is sent over it.  The judges
            # give the flame another ``no_flame_s``.
            lines.append(f"Hot water: no flame in {self.cfg.no_flame_s / 60:.0f} min; the "
                         "zone shows the switch-on, so it is not sent again: waiting "
                         f"{self.cfg.no_flame_s / 60:.0f} min more for a flame")
            return None
        lines.append(f"Hot water: no flame in {self.cfg.no_flame_s / 60:.0f} min, "
                     "switching on once more")
        return self._send_switch_on(run, now, "no_flame_retry", lines)

    def _stop_line(self, reason: StopReason, run: _Run, view: ObserverView, now: float) -> str:
        first = run.judge.first_burn_s(now)
        burn = f", first burn {first / 60:.1f} min" if first else ""
        nice = {
            StopReason.ALREADY_FULL: "the cylinder was already full",
            StopReason.EFFICIENT: "the efficient point",
            StopReason.CUT_OUT: "the first cut-out",
            StopReason.CALL_ENDED: "the call ended by itself",
            StopReason.CAP: "the run cap",
            StopReason.NO_FLAME: "no flame",
            StopReason.FULL_CYCLE_DONE: "the full cycle is complete (a pause with only hot water "
                                        "calling)",
            StopReason.FULL_CYCLE_CAP: "the full cycle is complete (60 min after the first "
                                       "cut-out)",
            StopReason.BUFFER_FAILED: "the buffer attempt failed",
            StopReason.BUFFER_NO_RELIGHT: "no relight after the buffer attempt",
            StopReason.ROOM_CALL_ENDED: (f"no room has called for heat for "
                                         f"{self.cfg.buffer_room_end_hold_s / 60:.0f} min"),
        }.get(reason, reason.value)
        if run.kind is RunKind.BUFFER and reason is StopReason.CUT_OUT:
            nice = "a cut-out with hot water on"
        nice = self._limit_words(run, reason) or nice
        left_s = run.judge.room_left_s
        if left_s is None and run.buffer is not None:
            left_s = run.buffer.room_left_s
        if reason is StopReason.ROOM_CALL_ENDED and left_s is not None:
            names = ", ".join(self._load_left_names) or "the room"
            nice = (f"the room's call ended ({names} stopped calling {left_s:.0f} s before a "
                    "cut-out: the room's valve closing, not a full cylinder)")
        return f"Hot water run ends: {nice}{burn}"

    def _limit_words(self, run: _Run, reason: StopReason) -> str | None:
        """A full cycle that reached its two-hour limit (2.28.9): done when
        the boiler burned for most of it, else not finished, and why."""
        judge = run.judge
        burned = judge.limit_burned_s
        need = self.cfg.full_cycle_limit_burn_s
        if not run.full_cycle or burned is None or not (_finite(need) and need > 0):
            return None       # (the rule off: the run cap, as before 2.28.9)
        limit = self.cfg.full_cycle_timer_s / 60
        minutes = burned / 60
        if reason is StopReason.FULL_CYCLE_CAP and judge.done_at_limit:
            return (f"the full cycle's {limit:.0f} min are up with the boiler burning for "
                    f"{min(minutes, limit):.0f} of them: done")
        if reason is StopReason.CAP:
            return (f"the run cap (the boiler burned only {minutes:.0f} of {limit:.0f} min, "
                    f"under the {need / 60:.0f} a full cycle needs at its limit)")
        return None

    # -- the end of a run ----------------------------------------------

    def _begin_stop(self, reason: StopReason, command_reason: str, now: float,
                    lines: list[str], *, send: bool = True) -> Command | None:
        run = self._run
        if run is None:
            return None
        if not run.judge.stopped:
            run.judge.finish(reason, now)
        summary = run.judge.summary()
        summary.kind = run.kind.value
        summary.started_ts = run.started_ts
        if summary.stopped_ts is None:
            summary.stopped_ts = now
        if reason is StopReason.NO_FLAME:
            summary.outcome = run.no_flame_outcome or OUTCOME_UNCONFIRMED
        if (not run.confirmed and run.sent > 0
                and (run.verify_resends > 0 or (run.verify_until_ts is not None
                                                and now >= run.verify_until_ts))):
            # The run ends with its switch-on never shown, after the zone had
            # its whole lag to show it: the warning stays until the next run
            # starts, so a run that did nothing is not forgotten at its end.
            self.switch_on_unconfirmed = True
        if not run.confirmed and summary.counts_as_reheat:
            # The switch-on never showed (the zone showed no heat, and a flame
            # on a run that starts at a room's burn proves nothing): not a
            # reheat, so the skip rule and the gap do not count it, and the
            # next anchor still runs.
            summary.counts_as_reheat = False
            lines.append("Hot water run not counted as a reheat: the Tado zone never showed "
                         "the switch-on")
        self.run = summary
        self._account(run, summary, now, lines)
        if not send or self._held_off:
            # Nothing of ours is on, or the owner holds hot water off in the
            # Tado app: an ``auto`` would only end that off.  The run is over.
            self._close_run(now)
            return None
        self._stop = _Stop(command_reason, now, now,
                           max(run.started_ts + run.timer_s, now + self.cfg.command_retry_for_s))
        return self._emit(ACTION_AUTO, None, command_reason, now)

    def _account(self, run: _Run, summary: RunSummary, now: float, lines: list[str]) -> None:
        """What a run that has ended changes: the last reheat, the full cycle,
        the counters of runs that failed."""
        reason = summary.stop_reason
        buffer = run.kind is RunKind.BUFFER
        if buffer:
            self._last_buffer_end_ts = summary.stopped_ts
            if run.saw_flame and not self.store_estimate_is_minimum:
                self.store_estimate_is_minimum = True
                lines.append("The cylinder may now be hotter than the store estimate, up to "
                             "its thermostat (60-65 °C): test bath water by hand")
            room_left = (run.judge.room_left_s is not None
                         or (run.buffer is not None and run.buffer.room_left_s is not None))
            if (reason in (StopReason.CUT_OUT, StopReason.BUFFER_FAILED)
                    or (reason is StopReason.ROOM_CALL_ENDED and room_left)):
                # A cut-out with hot water on ended it.  One read as the
                # room's (2.28.6) books no reheat, but the cylinder may still
                # be full: a "no flame" after it keeps its words.
                self._buffer_cut_out_ts = summary.stopped_ts
        elif summary.counts_as_reheat and summary.store_estimate_c is not None:
            self.store_estimate_is_minimum = False
        if summary.counts_as_reheat:
            # A buffer run's reheat is booked as in 2.28.0 (the skip rule,
            # the gap, the store estimate and the 12-hour check read it), but
            # its flame is the room's: it never changes the memory a satisfied
            # cylinder is judged on (``last_run_result``, the last reheat of
            # another kind), so it can neither make the next run "satisfied"
            # nor turn a satisfied one after the full cycle into "no flame"
            # (review 7 MAJOR 2 and its delta's D-BLOCKER 1).  Nor does it
            # clear a standing "no flame" warning (second delta, MINOR 2):
            # that stays until a reheat of another kind.
            self.last_reheat = summary
            if not buffer:
                self.no_flame = False
                self.last_run_result = RESULT_REHEAT
                self._last_own_reheat_ts = summary.stopped_ts
                self._buffer_cut_out_ts = None
        if run.full_cycle:
            done = reason in (StopReason.FULL_CYCLE_DONE, StopReason.FULL_CYCLE_CAP,
                              StopReason.TIMED_DONE)
            if done:
                self.last_full_cycle_ts = summary.stopped_ts
                self.last_full_cycle_basis = {
                    StopReason.FULL_CYCLE_DONE: "pause", StopReason.FULL_CYCLE_CAP: "cap",
                    StopReason.TIMED_DONE: "timed"}[reason]
                if reason is StopReason.FULL_CYCLE_CAP and run.judge.done_at_limit:
                    # Its two hours with the boiler burning (2.28.9).
                    self.last_full_cycle_basis = BASIS_LIMIT
                self.full_cycle_pending = False
                store = summary.store_estimate_c
                lines.append("Full cycle complete" + (
                    f": the store is at about {store:.0f} °C" if store is not None else ""))
            else:
                self.full_cycle_pending = True
                if reason is not StopReason.STOPPED_BY_HAND:
                    # (A stop by hand says where the cycle goes in its own
                    # line: the next scheduled run.)
                    lines.append("The full cycle did not finish: the next run of any kind will "
                                 "be it")
        if reason is StopReason.NO_FLAME and not run.observe_only:
            self._account_no_flame(summary)
        elif reason is StopReason.COMMAND_FAILED:
            self.consecutive_failed_runs += 1
            self.last_run_result = RESULT_FAILED
        elif run.saw_flame:
            self.consecutive_failed_runs = 0

    def _account_no_flame(self, summary: RunSummary) -> None:
        """A run that saw no flame (``_no_flame_outcome``).  A satisfied run
        is the anchor served and, once, proof of hot water for the 12-hour
        check (``last_satisfied_ts``); it is not a reheat: the skip rule, the
        90-minute gap, the arrival's age and the store estimate still read
        the last real reheat, so the next anchor runs and a "Now" pressed
        after it is not refused, and it starts no buffer lockout (that is
        for a failed buffer attempt only).  A zone that showed the switch-on
        with no flame and no fresh reheat is the boiler's problem
        (``no_flame``), not the commands': it is not counted towards
        ``runs_failing``.  A switch-on never shown is (``runs_failing``)."""
        outcome = summary.outcome
        if outcome == OUTCOME_SATISFIED:
            self.last_run_result = RESULT_SATISFIED
            self.last_satisfied_ts = summary.stopped_ts
            self.satisfied_today += 1
            self.satisfied_total += 1
        elif outcome == OUTCOME_SATISFIED_AGAIN:
            self.satisfied_today += 1
            self.satisfied_total += 1
        elif outcome == OUTCOME_NO_FLAME:
            self.last_run_result = RESULT_NO_FLAME
            self.no_flame = True
        elif outcome == OUTCOME_UNSEEN:
            pass
        else:
            self.consecutive_failed_runs += 1
            self.last_run_result = RESULT_FAILED

    def _close_run(self, now: float) -> None:
        """The run's ``auto`` was taken (or given up): the run is over."""
        run = self._run
        if run is None:
            return
        summary = self.run if self.run is not None else run.judge.summary()
        self._finished.append(summary)
        self._run = None
        self.run = None

    # -- outside heat --------------------------------------------------

    def _outside_start(self, inp: ControllerInputs, lines: list[str]) -> bool:
        """Hot water that someone else started: observed, not commanded."""
        now = inp.now
        if not inp.tado_heat_shown or self._timed:
            return False
        last = self.last_command
        if last is not None and now - last[0] < OUTSIDE_LAG_S:
            return False
        judge = RunJudge(self.cfg, RunKind.OUTSIDE.value, now, full_cycle=False,
                         skip_already_full=True, observer_cfg=self._obs_cfg)
        self._run = _Run(kind=RunKind.OUTSIDE, full_cycle=False, timer_s=int(self.cfg.run_cap_s),
                         started_ts=now, judge=judge, live=True, first_try_ts=now,
                         observe_only=True, outside_manual=bool(inp.tado_heat_manual),
                         reason_text="started outside Roomstat", confirmed=True)
        self.run = judge.summary()
        kind = "a MANUAL heat" if inp.tado_heat_manual else "a timer"
        lines.append(f"Hot water is on and not Roomstat's ({kind} from outside): "
                     "left to run and observed")
        return True

    def _advance_outside(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        now = inp.now
        run = self._run
        assert run is not None
        if inp.tado_heat_manual:
            run.outside_manual = True
        reason = None
        if not run.judge.stopped:
            reason = run.judge.update(inp.view, inp.events, hot_water_only=not inp.zones_calling,
                                      zone_unknown=bool(inp.zones_unknown),
                                      pause_points=inp.pause_points or None)
            if reason is not None:
                summary = run.judge.summary()
                self.run = summary
                self._account(run, summary, now, lines)
                lines.append("Hot water from outside: "
                             + self._stop_line(reason, run, inp.view, now).replace(
                                 "Hot water run ends: ", "", 1))
        else:
            self.run = run.judge.summary()
        if inp.tado_heat_shown is False:
            if not run.judge.stopped:
                run.judge.finish(StopReason.CALL_ENDED, now)
                self.run = run.judge.summary()
                self.run.kind = RunKind.OUTSIDE.value
                self.run.started_ts = run.started_ts
                self._account(run, self.run, now, lines)
            lines.append("Hot water from outside has ended")
            self._close_run(now)
            return None
        if run.outside_manual and now - run.started_ts >= self.cfg.run_cap_s:
            lines.append("Hot water: a MANUAL heat from outside has run "
                         f"{self.cfg.run_cap_s / 60:.0f} min: handing back to auto")
            return self._begin_stop(StopReason.CAP, "outside_manual_cap", now, lines)
        return None

    def _close_observed(self, reason: StopReason, now: float, lines: list[str]) -> None:
        run = self._run
        if run is None:
            return
        if not run.judge.stopped:
            run.judge.finish(reason, now)
        self.run = run.judge.summary()
        self.run.kind = RunKind.OUTSIDE.value
        self.run.started_ts = run.started_ts
        self._close_run(now)

    # ------------------------------------------------------------------
    # Commands and their answers
    # ------------------------------------------------------------------

    def _emit(self, action: str, timer_s: int | None, reason: str, now: float) -> Command:
        self._inflight = (action, now)
        return Command(action, timer_s, reason)

    def _expire_inflight(self, now: float, lines: list[str]) -> Command | None:
        inflight = self._inflight
        if inflight is None or now - inflight[1] < RESULT_TIMEOUT_S:
            return None
        action = inflight[0]
        lines.append(f"Hot water {action} got no answer in {RESULT_TIMEOUT_S:.0f} s: "
                     "it may have gone out, the zone's state decides")
        return self._result(action, OUTCOME_UNKNOWN, now,
                            f"no answer in {RESULT_TIMEOUT_S:.0f} s", lines)

    def _due_command(self, now: float, lines: list[str]) -> Command | None:
        """A retry that is due."""
        if self._inflight is not None:
            return None
        stop = self._stop
        if stop is not None and self._held_off:
            # Switched off in the Tado app: the zone is off, and an ``auto``
            # would end the owner's off.  The hand-back is not needed.
            lines.append("Hot water: switched off in the Tado app, so the hand-back is not sent")
            self._stop = None
            self._close_run(now)
            return None
        if stop is not None:
            if now >= stop.deadline_ts and stop.attempts > 0:
                self._stop_giveup(now, lines)
                return None
            if now >= stop.next_try_ts:
                return self._emit(ACTION_AUTO, None, stop.reason, now)
            return None
        run = self._run
        # A run that has sent nothing yet (its retries once it has are the
        # judged run's own, ``_follow_up_switch_on``).  ``_confirm`` has run
        # this step: heat shown from a send clears the retry.
        if (run is not None and not run.live and not run.observe_only
                and run.next_try_ts is not None and now >= run.next_try_ts):
            return self._send_switch_on(run, now, "retry", lines)
        return None

    def _set_retry_until(self, run: _Run, now: float) -> None:
        """How long a failing switch-on is tried for: the first window for
        every run; a scheduled run until the next anchor less the 90-minute
        gap (a run that began then would be skipped as covered anyway), at
        most ``scheduled_retry_max_s``."""
        cfg = self.cfg
        until = now + cfg.command_retry_for_s
        if run.kind in _SCHEDULED and self._anchor_ts is not None:
            until = max(until, min(self._anchor_ts - cfg.min_gap_s,
                                   now + cfg.scheduled_retry_max_s))
        run.retry_until_ts = until

    def _retry_deadline(self, run: _Run) -> float:
        if run.retry_until_ts is not None:
            return run.retry_until_ts
        return run.first_try_ts + self.cfg.command_retry_for_s

    def _retry_pace(self, run: _Run, now: float) -> float:
        """Every minute for the first window, then (a scheduled run) every
        ``command_retry_slow_s``."""
        cfg = self.cfg
        if run.kind in _SCHEDULED and now - self._pace_base(run) >= cfg.command_retry_for_s:
            return cfg.command_retry_slow_s
        return cfg.command_retry_s

    @staticmethod
    def _pace_base(run: _Run) -> float:
        """When the run's failing switch-ons began: an owed run's first
        switch-on (a send that went out restarts ``first_try_ts``)."""
        return run.owed_first_ts if run.owed_first_ts is not None else run.first_try_ts

    def _check_giveup(self, now: float, lines: list[str], *,
                      after_failure: bool = False) -> Command | None:
        """The switch-on failed for its whole window: give the run up.  Right
        after a failed try: when the next retry would fall outside the window
        (with the first window's minute pace: retries at 1, 2, 3, 4 and 5 min,
        none at 6); in a step: once the window has run out."""
        run = self._run
        if run is None or run.live or run.attempts == 0:
            return None
        deadline = self._retry_deadline(run)
        if after_failure:
            if now + self._retry_pace(run, now) <= deadline:
                return None
        elif now <= deadline:
            return None
        if run.unlanded:
            return self._owed_give_up(run, now, lines)
        waited = now - run.first_try_ts
        lines.append("Hot water switch-on failed for "
                     f"{waited / 60:.0f} min: run given up")
        return self._begin_stop(StopReason.COMMAND_FAILED, "switch_on_given_up", now, lines)

    def _restart_judges(self, run: _Run, now: float) -> None:
        """The first switch-on that went out, after attempts that could not
        be sent: the run (its timer, its judges' clocks) begins now.  Only
        ever for a run that was not judged yet, so nothing the judges saw is
        lost."""
        run.started_ts = now
        run.first_try_ts = now
        run.judge = RunJudge(self.cfg, run.kind.value, now, full_cycle=run.full_cycle,
                             skip_already_full=run.judge.skip_already_full,
                             observer_cfg=self._obs_cfg)
        if run.kind is RunKind.BUFFER:
            run.buffer = BufferJudge(self.cfg, now, self._relight_return_c)
        if run.timed_end_ts is not None:
            run.timed_end_ts = now + run.timer_s
        self.run = run.judge.summary()

    def _switch_on_result(self, outcome: str, now: float, error: str | None, sent_ts: float,
                          lines: list[str]) -> Command | None:
        run = self._run
        if run is None or run.observe_only:
            return None
        run.sending_ts = None
        if outcome != OUTCOME_NOT_SENT:
            # Sent: it may have landed whatever the call returned.
            if outcome == OUTCOME_OK:
                run.any_ok = True
            self._note_sent(run, sent_ts, now)
            if self._stop is not None:
                return None          # a late answer to a run that is being ended
            if outcome == OUTCOME_OK:
                if not run.confirmed:
                    lines.append("Hot water is on (the Tado timer is set)")
            else:
                run.unknown_error = error or "no answer"
                if not run.unlanded:
                    # (An owed run's tries are said once, by ``_owe``.)
                    lines.append(f"Hot water switch-on: {run.unknown_error}; it may have "
                                 f"landed: waiting up to {self.cfg.verify_s / 60:.0f} min "
                                 "for the Tado zone to show it")
            return None
        if self._stop is not None:
            return None
        run.attempts += 1
        run.next_try_ts = now + self._retry_pace(run, now)
        if error != self._last_error:
            self._last_error = error
            lines.append(f"Hot water switch-on failed: {error or 'no reason given'}")
        if (run.kind in _SCHEDULED and not run.slow_noted and not run.live
                and not run.owed_slow_noted
                and now - self._pace_base(run) >= self.cfg.command_retry_for_s):
            run.slow_noted = True
            lines.append("Hot water switch-on keeps failing: trying every "
                         f"{self.cfg.command_retry_slow_s / 60:.0f} min until "
                         f"{self._hhmm(self._retry_deadline(run))}")
        if run.live:
            return None              # judged already: ``_follow_up_switch_on`` paces it
        return self._check_giveup(now, lines, after_failure=True)

    def _note_sent(self, run: _Run, sent_ts: float, now: float) -> None:
        """A switch-on went out (``ok`` or ``unknown``): it counts against the
        bound, the run is judged from its first send, and, unless the zone
        has shown it already, it must show within ``verify_s``."""
        run.sent += 1
        run.attempts = 0
        run.next_try_ts = None
        run.slow_noted = False
        run.last_sent_ts = sent_ts
        run.last_answer_ts = now
        if not run.live:
            self._go_live(run, sent_ts)
        if not run.confirmed:
            run.verify_until_ts = now + self.cfg.verify_s

    def _go_live(self, run: _Run, sent_ts: float) -> None:
        """The run's first switch-on went out at ``sent_ts``: judged from
        then.  Its judges were not fed before, so restarting them there (after
        attempts that could not be sent) loses nothing."""
        if sent_ts > run.judge.started_ts:
            self._restart_judges(run, sent_ts)
        run.live = True
        run.first_sent_ts = sent_ts

    def _confirm(self, run: _Run, inp: ControllerInputs, lines: list[str]) -> None:
        """The switch-on is known to have landed, whatever its call returned:

        - the zone shows heat that is this run's (``_heat_is_new``): heat
          already shown when the switch-on went out may be the previous
          run's, inside its hand-back's lag;
        - or (a kind that does not start on a room's own burn) the boiler lit
          within ``flame_confirm_s`` of a switch-on while no zone Roomstat
          knows of calls: a burn later in the wait is another caller's (a
          thermostat Roomstat does not watch).

        A run that starts at a room's burn or cut-out (``_ROOM_LOAD``) takes
        only the zone's heat: the flame there is the room's.  From then on
        the run is judged and no switch-on is sent again for it (the
        no-flame retry excepted, the judges' own, and never over shown
        heat)."""
        if run.confirmed or run.observe_only:
            return
        sends = [t for t in (run.first_sent_ts, run.last_sent_ts, run.sending_ts)
                 if t is not None]
        if not sends:
            return                   # nothing has gone out: heat on the zone is not ours
        ref = min(sends)
        if inp.tado_heat_shown is True and self._heat_is_new(run, inp, ref):
            what, by = "the zone shows heat", "zone"
        elif (run.kind not in _ROOM_LOAD and not inp.zones_calling
              and not inp.zones_unknown
              and self._flame_after(inp, self._flame_sends(run, sends, inp),
                                    self.cfg.flame_confirm_s)):
            what, by = "the boiler lit with no zone calling", "flame"
        else:
            return
        # Confirmed by a flame near a switch-on the zone's unavailability had
        # been taken to disprove (``unavailable_sends``).
        read_failed = by == "flame" and run.owed and bool(run.unavailable_sends)
        if not run.live:
            start = run.first_sent_ts if run.first_sent_ts is not None else (
                run.sending_ts if run.sending_ts is not None else ref)
            self._go_live(run, start)
        run.confirmed = True
        run.confirmed_by = by
        run.unavailable_sends = []
        run.verify_until_ts = None
        run.next_try_ts = None
        run.attempts = 0
        run.slow_noted = False
        self.switch_on_unconfirmed = False
        self.switch_on_not_taken = False
        if run.unknown_error is not None or run.unlanded:
            tries = f" (after {run.unlanded} not taken)" if run.unlanded else ""
            if read_failed:
                tries = (" (the zone went unavailable after the call: it was its read that "
                         "failed)")
            error = f"{run.unknown_error}; " if run.unknown_error is not None else ""
            lines.append(f"Hot water switch-on: {error}{what}, so it landed{tries}")
            run.unknown_error = None

    def _flame_sends(self, run: _Run, sends: list[float],
                     inp: ControllerInputs) -> list[float]:
        """The switch-ons a flame may confirm: an owed run's earlier ones were
        proved not to have landed (a flame near them is another caller's),
        so only the one out now, and those whose only proof was the zone
        being unavailable (``unavailable_sends``: a write can land and its
        zone read fail).  A state reported after the answer that shows no
        heat proves those too: they are then forgotten."""
        if not run.owed:
            return sends
        allowed = [run.sending_ts] if run.sending_ts is not None else []
        if run.unavailable_sends and self._no_heat_reported(run, inp):
            run.unavailable_sends = []
        return allowed + run.unavailable_sends

    def _heat_is_new(self, run: _Run, inp: ControllerInputs, ref: float) -> bool:
        """Heat the zone shows is this run's: none was shown when its
        switch-ons began; or the zone has been seen without heat since the
        first of them (and shows heat again); or the previous run's
        hand-back has been settled (seen taken, or its own check is over)
        and ``HW_STATE_LAG_S`` has passed since the switch-on, so the state
        is past any lag the previous run's heat could still be shown in."""
        if not run.heat_at_send:
            return True
        off = inp.tado_off_seen_ts
        if off is not None and off >= ref:
            return True
        now = inp.now
        auto = run.stale_auto_ts
        settled = (auto is None or (off is not None and off >= auto)
                   or now - auto >= self.cfg.verify_s)
        return settled and now - ref >= OUTSIDE_LAG_S

    @staticmethod
    def _flame_after(inp: ControllerInputs, sends: list[float], window: float) -> bool:
        """A flame lit within ``window`` after one of the switch-ons ``sends``
        (the observer's picture, or this step's events)."""
        view = inp.view
        lit = [e.ts for e in inp.events if e.kind is BurnerEventKind.FLAME_ON]
        if view.lit and view.flame_on_ts is not None:
            lit.append(view.flame_on_ts)
        return any(s <= t <= s + window for s in sends for t in lit)

    def _check_verify(self, inp: ControllerInputs, lines: list[str]) -> Command | None:
        """An ``auto`` that was sent (``ok`` or ``unknown``) must show on the
        Tado zone: it is taken once the zone is seen without heat at or after
        the send (heat after that is someone else's, never ended).  Only if
        the zone shows heat for the whole ``verify_s`` since the send is it
        sent again, at most ``verify_max_resends`` times; then the warning
        says so and the Tado timer is the backstop.  Never once per step.
        (A switch-on is checked by its run, ``_follow_up_switch_on``.)"""
        v = self._verify
        if v is None:
            return None
        now = inp.now
        shown = inp.tado_heat_shown
        cfg = self.cfg
        if v.action != ACTION_AUTO:
            self._verify = None
            return None
        if self._run is not None or self._stop is not None or self._inflight is not None:
            self._verify = None          # a new run, or another stop, took over
            return None
        if shown is False or (inp.tado_off_seen_ts is not None
                              and inp.tado_off_seen_ts >= v.sent_ts):
            # The hand-back took (the zone has been seen without heat since it
            # was sent): heat that shows now is someone else's.
            self._verify = None
            self._verify_resends = 0
            self.stop_unconfirmed = False
            return None
        if shown is None or now < v.deadline_ts:
            return None
        self._verify = None
        if self._verify_resends >= cfg.verify_max_resends:
            self.stop_unconfirmed = True
            lines.append(f"Hot water: Tado still shows heat after auto was sent "
                         f"{self._verify_resends + 1} times: giving up, its timer ends the run")
            return None
        self._verify_resends += 1
        self._stop = _Stop("verify_resend", now, now, now + cfg.command_retry_for_s, handback=True)
        lines.append(f"Hot water: Tado still shows heat {cfg.verify_s:.0f} s after auto: "
                     "sending it again")
        return self._emit(ACTION_AUTO, None, "verify_resend", now)

    def _auto_result(self, outcome: str, now: float, error: str | None,
                     lines: list[str]) -> None:
        stop = self._stop
        if stop is None:
            return
        if outcome != OUTCOME_NOT_SENT:
            # Sent: taken as handed back, the zone's state checks it
            # (``_check_verify``); never re-sent on the retry pace.
            self._stop = None
            if outcome == OUTCOME_OK:
                lines.append("Hot water handed back to auto" if stop.handback
                             else "Hot water is off (auto)")
            else:
                lines.append(f"Hot water auto: {error or 'no answer'}; it may have landed: "
                             "taken as handed back once the Tado zone shows no heat")
            self._close_run(now)
            return
        stop.attempts += 1
        stop.next_try_ts = now + self.cfg.stop_retry_s
        if error != self._last_error:
            self._last_error = error
            lines.append(f"Hot water auto failed: {error or 'no reason given'}; retrying every "
                         f"{self.cfg.stop_retry_s:.0f} s, the Tado timer ends it")
        if now >= stop.deadline_ts:
            self._stop_giveup(now, lines)

    def _stop_giveup(self, now: float, lines: list[str]) -> None:
        """The ``auto`` kept failing until the Tado timer would have ended the
        run itself (at least ``command_retry_for_s``): give it up."""
        lines.append("Hot water auto given up: the Tado timer ends the run")
        self._stop = None
        self._close_run(now)

    # ------------------------------------------------------------------
    # Phase and published values
    # ------------------------------------------------------------------

    def _run_phase(self, run: _Run) -> tuple[Phase, str]:
        judge = run.judge
        if run.observe_only:
            return Phase.HEATING, "hot water started outside Roomstat"
        if self._held_off or (run.held_since is not None and not run.live):
            return Phase.TADO_OFF, ("switched off in the Tado app: the run starts when that "
                                    "ends, until " + self._hhmm(self._held_deadline(run)))
        if not run.live and (run.owed or run.attempts > 0):
            why = ("Tado has not taken the switch-on" if run.owed
                   else "the switch-on could not be sent")
            return Phase.CALLING, (f"{why}: trying again until "
                                   f"{self._hhmm(self._retry_deadline(run))}")
        if self._timed:
            return Phase.TIMED, "pipe sensors stale: fixed timer"
        trial = run.buffer is not None and run.buffer.verdict is BufferVerdict.PENDING \
            and run.buffer_outcome is None
        if run.kind is RunKind.BUFFER and judge.room_end_since is not None:
            # The room-end hold says when the run ends even while the attempt
            # is still judged (2.28.5; 6 Dec 2026 18:59:57-19:01:45 read
            # "judging the buffer attempt"), and names the minute it ends in:
            # the step that ends it comes at or after the hold's end.
            end = judge.room_end_since + self.cfg.buffer_room_end_hold_s
            return (Phase.BUFFER_TRIAL if trial else Phase.HEATING,
                    f"buffer run: no room calls; ends at {self._hhmm_up(end)} "
                    "unless one calls again")
        if trial:
            return Phase.BUFFER_TRIAL, "judging the buffer attempt"
        if run.kind is RunKind.BUFFER and judge.first_on_ts is not None:
            return Phase.HEATING, "buffer run: on until no room calls, a cut-out or the cap"
        if judge.first_on_ts is None:
            return Phase.CALLING, "waiting for the flame"
        if run.full_cycle and judge.past_first_cut_out:
            return Phase.FULL_CYCLE, "past the first cut-out: the full cycle goes on"
        return Phase.HEATING, "in the first burn"

    def _refresh_phase(self, now: float) -> None:
        run = self._run
        if run is not None:
            self.phase, self.phase_reason = self._run_phase(run)
            if self._stop is not None:
                self.phase_reason = "ending: waiting for auto to be taken"
            return
        if self._mode_off:
            self.phase, self.phase_reason = Phase.OFF, "switched off: Tado has the hot water"
        elif self._vacation:
            self.phase, self.phase_reason = Phase.VACATION, "vacation: waiting for the way home"
        elif self._held_off:
            self.phase, self.phase_reason = (Phase.TADO_OFF, "switched off in the Tado app: "
                                             "nothing is sent until that ends")
        elif self._timed:
            self.phase, self.phase_reason = Phase.TIMED, "pipe sensors stale: timed runs"
        else:
            self.phase, self.phase_reason = Phase.IDLE, "waiting for the next run"

    @property
    def run_first_burn_started_ts(self) -> float | None:
        """When the run's first flame lit (None before it, or with no run of
        ours).  Fixed for the burn, so an attribute made of it is written once
        and the card works out the minutes itself."""
        run = self._run
        if run is None or run.observe_only or self._stop is not None:
            return None
        return run.judge.first_on_ts

    @property
    def run_is_full_cycle(self) -> bool | None:
        """Whether the run in progress is the weekly full cycle (None: no run
        of ours)."""
        run = self._run
        if run is None or run.observe_only or self._stop is not None:
            return None
        return bool(run.full_cycle)

    def _publish(self, now: float) -> None:
        run = self._run
        if run is not None and self._stop is None and not run.observe_only:
            summary = run.judge.summary()
            summary.kind = run.kind.value
            summary.started_ts = run.started_ts
            self.run = summary
        if (self.phase in (Phase.IDLE, Phase.TIMED) and not self._mode_off
                and not self._vacation and self._anchor_ts is not None):
            self.next_run_ts = self._anchor_ts
            self.next_run_early_from_ts = self._anchor_ts - self.cfg.early_window_s
        else:
            self.next_run_ts = None
            self.next_run_early_from_ts = None

    def _no_reheat(self, now: float) -> bool:
        """No reheat for ``no_heat_repair_s`` in auto, not on vacation.  Read
        from the clock at ``now``: ``last_reheat`` is only ever set by a
        completed step, so a failing step cannot move it, and a controller
        whose steps never completed counts from when it was first asked."""
        base = self._no_reheat_base(now)
        return base is not None and now - base >= self.cfg.no_heat_repair_s

    def _no_reheat_base(self, now: float) -> float | None:
        """What the 12-hour check counts from (None: switched off or on
        vacation, no check): the later of the last reheat, the last
        satisfied run and when the controller was last active."""
        if self._mode_off or self._vacation:
            return None
        since = self._active_since if self._active_since is not None else self._last_alive(now)
        last = self._last_reheat_ts()
        # A satisfied run (the cylinder did not ask for heat) is proof too,
        # once: the run after it is never satisfied as well.
        proofs = [t for t in (last, self.last_satisfied_ts) if t is not None]
        return max([since, *proofs])

    def _take_lines(self) -> list[str]:
        lines, self._notes = self._notes, []
        return lines

    def _pop_finished(self) -> RunSummary | None:
        return self._finished.pop(0) if self._finished else None

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "version": SAVE_VERSION, "saved_ts": self._last_step,
            "phase": self.phase.value, "phase_reason": self.phase_reason,
            "run": self._run.to_dict() if self._run else None,
            "run_summary": self.run.to_dict() if self.run else None,
            "stop": self._stop.to_dict() if self._stop else None,
            "last_reheat": self.last_reheat.to_dict() if self.last_reheat else None,
            "last_full_cycle_ts": self.last_full_cycle_ts,
            "last_full_cycle_basis": self.last_full_cycle_basis,
            "full_cycle_pending": self.full_cycle_pending,
            "buffer_lockout_until": self.buffer_lockout_until,
            "hand_stop_until": self.hand_stop_until,
            "attempt_snapshot": self._attempt_snapshot,
            "last_buffer_end_ts": self._last_buffer_end_ts,
            "load_calling": sorted(self._load_calling),
            "load_left_ts": self._load_left_ts,
            "load_left_names": list(self._load_left_names),
            "store_estimate_is_minimum": self.store_estimate_is_minimum,
            "last_own_reheat_ts": self._last_own_reheat_ts,
            "buffer_cut_out_ts": self._buffer_cut_out_ts,
            "buffer_attempts_today": [[ts, what] for ts, what in self.buffer_attempts_today],
            "tado_calls_today": self.tado_calls_today, "day": self._day,
            "last_command": list(self.last_command) if self.last_command else None,
            "anchor_ts": self._anchor_ts, "anchor_index": self._anchor_index,
            "vacation_returned": self._vacation_returned, "vacation_armed": self._vacation_armed,
            "arrival_done": self._arrival_done, "held_off": self._held_off,
            "handback_done": self._handback_done, "mode_off": self._mode_off,
            "vacation": self._vacation, "timed": self._timed,
            "consecutive_failed_runs": self.consecutive_failed_runs,
            "active_since": self._active_since, "relight_return_c": self._relight_return_c,
            "finished": [summary.to_dict() for summary in self._finished],
            # The hand-back's check (while it is kept, the zone has not been
            # seen without heat since its send) and the warnings a restart
            # must not drop.
            "verify": self._verify.to_dict() if self._verify is not None else None,
            "verify_resends": self._verify_resends,
            "stop_unconfirmed": self.stop_unconfirmed,
            "switch_on_unconfirmed": self.switch_on_unconfirmed,
            "switch_on_limit": self.switch_on_limit,
            "switch_on_not_taken": self.switch_on_not_taken,
            "no_flame": self.no_flame,
            "last_run_result": self.last_run_result,
            "last_satisfied_ts": self.last_satisfied_ts,
            "satisfied_today": self.satisfied_today,
            "satisfied_total": self.satisfied_total,
        }

    @classmethod
    def restore(cls, data: dict, cfg: HotWaterConfig, tz: tzinfo, now: float, *,
                observer_cfg: BoilerObserverConfig | None = None) -> HotWaterController:
        """A controller from what :meth:`to_dict` saved.  A save that cannot
        be read starts a fresh controller (with a line, ``take_notes``);
        times from the future count as now; a run whose timer has run out
        while Home Assistant was down is ended (reason ``cap``); one whose
        timer still runs is resumed, its switch-on sent again if it was never
        answered, and a stop that was waiting is sent again."""
        try:
            if not isinstance(data, dict) or data.get("version") != SAVE_VERSION:
                raise ValueError("not a hot water save of this version")
            ctrl = cls(cfg, tz, observer_cfg=observer_cfg)
            ctrl._load(data, now)
        except Exception as err:  # noqa: BLE001 - any malformed save starts fresh
            # Not only the shapes a bad save is known to give: whatever it
            # holds, a controller that starts beats one that cannot (the
            # house needs hot water).  ``BaseException`` (a cancellation)
            # is not caught.
            fresh = cls(cfg, tz, observer_cfg=observer_cfg)
            fresh._notes.append(f"Hot water: the saved state could not be read "
                                f"({type(err).__name__}: {err}): starting fresh")
            fresh._anchor_from = now
            return fresh
        return ctrl

    def _load(self, data: dict, now: float) -> None:
        cfg = self.cfg
        saved = _opt(data.get("saved_ts"))
        saved = None if saved is None else min(saved, now)
        self._last_step = saved
        self._anchor_from = saved if saved is not None else now
        self._day = data.get("day") if isinstance(data.get("day"), str) else None
        self.tado_calls_today = int(data.get("tado_calls_today", 0))
        self.buffer_attempts_today = [(min(_num(ts), now), str(what))
                                      for ts, what in data.get("buffer_attempts_today", [])]
        last = data.get("last_reheat")
        self.last_reheat = RunSummary.from_dict(last) if last else None
        if self.last_reheat is not None and self.last_reheat.stopped_ts is not None:
            self.last_reheat.stopped_ts = min(self.last_reheat.stopped_ts, now)
        # (A 2.28.0 save's ``last_non_buffer_fail_ts`` is not read: buffer
        # attempts have no reheat gap since 2.28.1.)
        self.last_full_cycle_ts = _clamp(_opt(data.get("last_full_cycle_ts")), now)
        basis = data.get("last_full_cycle_basis")
        self.last_full_cycle_basis = basis if isinstance(basis, str) else None
        self.full_cycle_pending = bool(data.get("full_cycle_pending", False))
        lockout = _opt(data.get("buffer_lockout_until"))
        self.buffer_lockout_until = None if lockout is None else min(
            lockout, now + cfg.buffer_lockout_s)
        # (A save from before 2.28.7: no stop by hand holding anything off.)
        hold = _opt(data.get("hand_stop_until"))
        self.hand_stop_until = None if hold is None else min(hold, now + cfg.hand_stop_hold_s)
        # (2.28.0 saves: no buffer run's end known, the estimate an estimate.)
        self._last_buffer_end_ts = _clamp(_opt(data.get("last_buffer_end_ts")), now)
        # The room's load (2.28.6; a save from before: none calling, none
        # gone).  Only a few minutes matter, so a field that is not one is
        # simply dropped.
        self._load_calling = _names(data.get("load_calling"))
        left_ts = data.get("load_left_ts")
        self._load_left_ts = _clamp(left_ts, now) if _finite(left_ts) else None
        self._load_left_names = (tuple(sorted(_names(data.get("load_left_names"))))
                                 if self._load_left_ts is not None else ())
        self.store_estimate_is_minimum = _bool(data.get("store_estimate_is_minimum", False))
        # A save without it (2.28.0): the last reheat, unless a buffer run's
        # (then none: no satisfied cylinder until a reheat of another kind).
        if "last_own_reheat_ts" in data:
            self._last_own_reheat_ts = _clamp(_opt(data.get("last_own_reheat_ts")), now)
        elif self.last_reheat is not None and self.last_reheat.kind != RunKind.BUFFER.value:
            self._last_own_reheat_ts = self.last_reheat.stopped_ts
        self._buffer_cut_out_ts = _clamp(_opt(data.get("buffer_cut_out_ts")), now)
        snapshot = data.get("attempt_snapshot")
        self._attempt_snapshot = ({str(k): int(v) for k, v in snapshot.items()}
                                  if isinstance(snapshot, dict) else None)
        command = data.get("last_command")
        if command:
            ok = bool(command[2])
            outcome = (str(command[4]) if len(command) > 4 and command[4] in _OUTCOMES
                       else _outcome(ok))
            self.last_command = (min(_num(command[0]), now), str(command[1]), ok,
                                 None if command[3] is None else str(command[3]), outcome)
        self._anchor_ts = _opt(data.get("anchor_ts"))
        self._anchor_index = int(data.get("anchor_index", 0))
        if self._anchor_index < 0 or self._anchor_index >= len(cfg.anchors):
            self._anchor_ts = None
            self._anchor_index = 0
        self._vacation_returned = bool(data.get("vacation_returned", False))
        self._vacation_armed = bool(data.get("vacation_armed", False))
        self._arrival_done = bool(data.get("arrival_done", False))
        self._held_off = _bool(data.get("held_off", False))
        self._handback_done = bool(data.get("handback_done", False))
        self._mode_off = bool(data.get("mode_off", False))
        self._vacation = bool(data.get("vacation", False))
        self.consecutive_failed_runs = int(data.get("consecutive_failed_runs", 0))
        self._active_since = _clamp(_opt(data.get("active_since")), now)
        self._relight_return_c = _opt(data.get("relight_return_c"))
        self._finished = [RunSummary.from_dict(item) for item in data.get("finished", [])]
        # A save from the previous build has none of these: no check pending,
        # no warning standing.
        verify = data.get("verify")
        if verify:
            check = _Verify.from_dict(verify)
            check.sent_ts = min(check.sent_ts, now)
            check.deadline_ts = min(check.deadline_ts, now + cfg.verify_s)
            self._verify = check if check.action == ACTION_AUTO else None
        self._verify_resends = int(data.get("verify_resends", 0))
        self.stop_unconfirmed = _bool(data.get("stop_unconfirmed", False))
        self.switch_on_unconfirmed = _bool(data.get("switch_on_unconfirmed", False))
        self.switch_on_limit = _bool(data.get("switch_on_limit", False))
        self.switch_on_not_taken = _bool(data.get("switch_on_not_taken", False))
        self.no_flame = _bool(data.get("no_flame", False))
        result = data.get("last_run_result")
        if "last_run_result" not in data:
            # A save from before the satisfied rule: the last run was a real
            # reheat when one is booked and no run has failed since, else the
            # next run that finds no flame is judged on its own (a fault).
            result = (RESULT_REHEAT if self.last_reheat is not None
                      and self.consecutive_failed_runs == 0 else None)
        if result is not None and result not in _RESULTS:
            raise ValueError(f"not a run result: {result!r}")
        self.last_run_result = result
        self.last_satisfied_ts = _clamp(_opt(data.get("last_satisfied_ts")), now)
        self.satisfied_today = _int(data.get("satisfied_today", 0))
        self.satisfied_total = _int(data.get("satisfied_total", 0))
        # The timed mode is decided again from the first picture.
        self._timed = False
        summary = data.get("run_summary")
        run_data = data.get("run")
        stop_data = data.get("stop")
        if run_data:
            run = _Run.from_dict(run_data, cfg, self._obs_cfg)
            run.started_ts = min(run.started_ts, now)
            run.first_try_ts = min(run.first_try_ts, now)
            for name in ("first_sent_ts", "last_sent_ts", "sending_ts", "held_since"):
                value = getattr(run, name)
                if value is not None:
                    setattr(run, name, min(value, now))
            run.unavailable_sends = [min(t, now) for t in run.unavailable_sends]
            if run.verify_until_ts is not None:
                run.verify_until_ts = min(run.verify_until_ts, now + cfg.verify_s)
            run.judge.clamp_to(now)
            if run.buffer is not None:
                run.buffer.clamp_to(now)
            self._resume_run(run, summary, stop_data, now)
        elif stop_data:
            stop = _Stop.from_dict(stop_data)
            stop.first_ts = min(stop.first_ts, now)
            stop.next_try_ts = now
            stop.deadline_ts = min(stop.deadline_ts, now + cfg.command_retry_for_s)
            self._stop = stop
        self.phase, self.phase_reason = Phase.IDLE, "restored"

    def _resume_run(self, run: _Run, summary: object, stop_data: object, now: float) -> None:
        cfg = self.cfg
        if run.observe_only:
            # Heat someone else started: seen again at the first step if it is
            # still on (a restart is a gap for the observer too).
            self._notes.append("Hot water: a run observed from outside was not kept over the "
                               "restart")
            return
        timer_end = run.started_ts + run.timer_s
        if stop_data:
            stop = _Stop.from_dict(stop_data)
            stop.first_ts = min(stop.first_ts, now)
            stop.next_try_ts = now
            stop.deadline_ts = max(min(stop.deadline_ts, now + cfg.command_retry_for_s), now)
            if isinstance(summary, dict):
                self.run = RunSummary.from_dict(summary)
            self._run = run
            self._stop = stop
            self._notes.append("Hot water: a run was ending when Home Assistant restarted: "
                               "sending auto again")
            return
        # A Tado timer runs only if a switch-on went out (or may have): a run
        # whose switch-ons could not be sent, or were proved not taken (owed),
        # has no timer to run out, and goes on trying until its own deadline
        # (``_check_giveup``), however long Home Assistant was down.
        timer_running = run.live or run.sending_ts is not None
        if now >= timer_end and timer_running:
            # A full cycle is judged on the flame seen before Home Assistant
            # stopped (2.28.9): the time it was down is not known to have
            # burned.
            run.judge.finish(run.judge.cap_reason(min(run.judge.last_ts, timer_end)), now)
            summ = run.judge.summary()
            summ.kind = run.kind.value
            summ.started_ts = run.started_ts
            if not run.confirmed:
                summ.counts_as_reheat = False
            self.run = summ
            lines: list[str] = []
            self._account(run, summ, now, lines)
            self._notes.extend(lines)
            limit = self._limit_words(run, summ.stop_reason) if summ.stop_reason else None
            self._notes.append("Hot water: the run's Tado timer ran out while Home Assistant "
                               "was down: counted as ended at its cap"
                               + (f" ({limit})" if limit else ""))
            self._finished.append(summ)
            self.run = None
            return
        self._run = run
        self.run = run.judge.summary()
        if run.sending_ts is not None:
            # A switch-on was out with no answer when Home Assistant stopped:
            # it may have landed.  An unknown outcome: the zone's state
            # decides, at the first step on (no send before it).
            sent_at = run.sending_ts
            run.sending_ts = None
            self._note_sent(run, sent_at, sent_at)
            self._notes.append("Hot water: a switch-on was out when Home Assistant stopped: "
                               "the zone's state decides whether it landed")
        elif not run.live:
            run.next_try_ts = now
        if run.live and not run.confirmed and run.verify_until_ts is None:
            # A run judged but not yet shown, from a save with no check of
            # its own (the previous build): checked again a lag from now.
            run.verify_until_ts = now + cfg.verify_s
        if run.live:
            cap_end = run.started_ts + (cfg.full_cycle_timer_s if run.full_cycle
                                        else cfg.run_cap_s)
            # (A 2.28.0 buffer run that was the full cycle keeps its 120-min
            # Tado timer, but its cap is a run's.)
            cap = (f", its cap at {self._hhmm(cap_end)}" if cap_end < timer_end else "")
            self._notes.append(f"Hot water: resumed a {run.kind.value} run started at "
                               f"{self._hhmm(run.started_ts)}, timer until "
                               f"{self._hhmm(timer_end)}{cap}")
        else:
            self._notes.append(f"Hot water: resumed a {run.kind.value} run whose switch-on Tado "
                               "has not taken yet: trying again until "
                               f"{self._hhmm(self._retry_deadline(run))}")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _outcome(value: str | bool) -> str:
    """A command's outcome; a bool is ``ok`` or ``not_sent``."""
    if value is True:
        return OUTCOME_OK
    if value is False:
        return OUTCOME_NOT_SENT
    if value in _OUTCOMES:
        return str(value)
    raise ValueError(f"not a command outcome: {value!r}")


def _num(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"not a number: {value!r}")
    return float(value)


def _opt(value: object) -> float | None:
    return None if value is None else _num(value)


def _hours_minutes(seconds: float) -> str:
    minutes = max(0, int(round(seconds / 60.0)))
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def _bool(value: object) -> bool:
    """A saved flag: only a real bool (``bool("false")`` would be True)."""
    if not isinstance(value, bool):
        raise ValueError(f"not a flag: {value!r}")
    return value


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"not a count: {value!r}")
    return value


def _str_or_none(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"not a text: {value!r}")
    return value


def _names(value: object) -> frozenset[str]:
    """Zone names from a save (anything else: none)."""
    if not isinstance(value, list | tuple):
        return frozenset()
    return frozenset(v for v in value if isinstance(v, str))


def _finite(value: object) -> bool:
    return (isinstance(value, int | float) and not isinstance(value, bool)
            and math.isfinite(value))


def _clamp(value: float | None, now: float) -> float | None:
    return None if value is None else min(value, now)
