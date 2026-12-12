"""
The burner observer: what the boiler is doing, read from its two pipes.

Why the pipes
-------------
The boiler has no interface Home Assistant can read for its flame.  Two
temperature sensors on the flow and return pipes (the corrected sensors
``sensor.boiler_flow_temperature`` and ``_return_temperature``) tell enough:

- A burning boiler keeps the flow well above the return (gap 4-26 °C)
  whatever the flow does while it modulates.
- A flame lighting makes the flow climb fast (2.5-8 °C/min).
- Once the flame goes out the pump makes the two pipes converge within about
  a minute: the gap closes.
- The overheat cut-out stops the flame at about 69 °C (peaks 68.3-70.9 on
  the recorded pipes of 4-5 Dec 2026); the flow then drops at once.
- When a call ends instead, the zone valves shut and the pump overruns
  through the bypass: the return overtakes the flow.

The sensors report each 0.6 °C change, no more than once every 20 s (about
20 s apart while the pipes move; a few 10 s apart), with a 10-minute
heartbeat.  The observer is fed every report in time order and
keeps its own 60-second slopes.  The rules are the boiler status template of
5 Dec 2026 (rebuilt from the same recording) and the fast flame-out below;
section 3.1-3.2 of the hot water design has the evidence.  On the 57 burns
and 42 cut-outs recorded between 4 Dec 12:15 and 5 Dec 14:15 the fast rule
caught 40 of the 42 cut-outs 19-50 s after the peak (the two misses were a
test artefact and a burn ended by the call).

What it does
------------
``feed`` takes a pipe sample, ``tick`` moves time on when nothing has been
reported (the flame goes out as the pipes converge, with flat sensors), and
both return the events (:class:`BurnerEvent`) that came of it:

- ``flame_on``: the flow climbs 2.25 °C/min or more over 60 s.  Its ``ts``
  is the lowest reading just before the climb (the start of the burn, as the
  recorded burns are timed), not the time the climb was seen, so it can lie
  up to two minutes before the call that returns it.  At start-up only,
  a burn already under way (gap 5 °C or more, flow 58 °C or more, flow not
  falling 1.5 °C/min) is lit too, timed at the first report.
- The relight guard (2.28.3): a climb that starts at or after the first
  reading, since the last burn's peak and while its ending was open, at
  which the return was above the flow by ``call_end_overtake_c`` (the
  overtake), and less than ``relight_guard_s`` (60 s) after it, is set
  aside: the call has ended, the zone valves are shut and the pump's
  overrun through the bypass sloshes the loop (the flow climbs 2.7-3.3
  °C/min with no flame).  The six recorded sloshes (4 Dec 17:49, 5 Dec
  18:20, 6 Dec 01:12, 11:20, 11:51, 12:47) began 0-20.4 s after the
  overtake but 49.8-70.2 s after the peak (C, 12:47, 109 s after the
  highest reading of a burn its valve throttled): the slosh follows the
  valves, not the peak.  The nearest real relight after an overtaken burn
  began 80 s after the overtake (6 Dec 11:44:03).  A climb that began before
  the overtake is no overrun.  A reading is two reports, flow then return,
  milliseconds apart: a climb that starts on the flow's report of the
  reading whose return report shows the overtake starts on the overtake's
  reading (``READING_PAIR_S``, 2.28.4; 2.28.3 compared the report times and
  lit 6 Dec 20:25:59 and 7 Dec 11:09:34, both sloshes).  Until 2.28.3 the guard was 90 s from the
  peak.  A climb set aside is lit after all, timed at its own start
  (``confirmed``, with ``start_return_c``), when from ``relight_confirm_s``
  (120 s) after it began the flow is still ``off_gap_c`` (3.0 °C) above the
  return on two reports ``CONFIRM_SPACING_S`` (10 s) or more apart: a flame
  keeps the flow above the return, and every recorded slosh had its gap at
  -2.1 to +1.1 °C by then.  Only a report confirms (``feed``): the node
  reads both sensors every 10 s, Roomstat knows only what was published, so
  a value a tick re-reads is not a reading (review of 2.28.3, A2: silent
  sensors after a slosh whose last report showed the gap open lit a
  phantom flame from two ticks).  Any picture, a tick's included, with the
  gap under 3.0 drops the climb, and a dropped climb is not set aside
  again; an unusable reading decides nothing; a gap of ``stale_s`` forgets
  it; an ordinary ignition (a later climb past the guard) lights instead
  and forgets it.  While a climb is set aside nothing shows it
  (``held_since`` only): the observer is not lit, the status is not firing.
  Such a flame is reported 140-160 s after its start on the 20-s stream
  (the first report at or after 120 s, then the next one), later when the
  pipes report less often.  Known limit (review A1, kept as on the node):
  the guard runs from the overtake alone, which came 30-119 s after the
  peak on the recordings, so a climb starting between max(peak + 90 s,
  overtake) and overtake + 60 s, which 2.28.2 lit at once, is now lit only
  by the confirmation, and a real burn there shorter than about two
  minutes is not seen at all (no flame-on, flame-out or cut-out flag).
  A flame keeps the flow above the return, so a flame-out seen while the
  flame burns on is never followed by the guard: the next climb lights it
  again.
- ``flame_out``: the gap closes (under 3 °C with the flow falling 1 °C/min,
  or under 1.5 °C with the flow not rising 0.5 °C/min), or fast: the flow
  peaked at 67.5 °C or more, a report is 1.0 °C lower, the gap is under
  8 °C, and the flow has fallen ``cutout_fall_c`` (0.8 °C) or more from the
  highest value it held in the last ``cutout_fall_s`` (30 s)
  (``likely_cut_out``).  Its ``ts`` is when it was seen.
- The fall (2.28.6): a cut-out stops the flame and the flow drops at once
  (the report that shows it 0.92-3.2 °C below the one before); a burning boiler that
  modulates down sags slowly, and the sensors publish each 0.6 °C change,
  so a sag arrives as steps of 0.6-0.7 °C a minute or more apart and still
  ends up 1.0 °C below its peak.  8 Dec 2026, 07:04:32: the flow sagged
  68.5625 (07:00:43) -> 67.875 (07:03:42) -> 67.25 (07:04:32), 0.34 °C/min
  over the 4 min, with the flame on (the gap stayed 7.5-10 °C, flow and
  return rose together from 07:06:42 to 07:12:19, and the sensor node read
  firing throughout); the fast rule read a cut-out, the run handed hot
  water back, and the observer stayed out until the next climb (from
  07:14:49, seen 07:15:48), missing the real cut-out at 07:12:49 (68.25 ->
  66.375).  The last 30 s held at most 67.875 there, a fall of 0.625.  On
  every recording (4-8 Dec, 75 fast flame-outs, 74 of them real cut-outs,
  at 20 tick phases) the reports that flagged a real cut-out fell 1.00 °C
  or more over their last 30 s; the rule reads them
  all the same with a window of 20-45 s and a fall of 0.7-0.9 °C.  When no
  report came in the window, the value held at its start is the last one
  reported, good to the 0.6 °C publish delta (the flow stayed within it
  until the sample that published), so on the 0.6 °C stream the rule is the
  report's own step; on a finer stream it is the fall over 30 s.  A sag
  would need two reports within the window (1.2 °C/min or more) to reach
  it, and the gap limit still stands.
  ``peak_flow_c`` is the top of the flow's last fall and ``burn_s`` the time
  from the flame to that peak, as the recorded burns end.
- ``ended_by``: 120 s after the flame-out, how the burn ended: the return
  overtook the flow by 1.5 °C or more since the peak, so the call ended
  (``"call"``), or else, when the flow reached the cut-out range
  (``cutout_peak_c``, 67.5 °C), the boiler stopped itself (``"cut_out"``).
  ``None`` (not known) when neither, or when the sensors were unusable at
  that moment: a cut-out is never a default.  The event carries when the
  flame-out was seen and the overtake (``flame_out_ts``, ``overtake_ts``):
  the statistics book the ending with :func:`booked_ending`, which reads an
  overtake that followed one of Roomstat's own hot water commands as no
  sign of a call ending.  The observer itself knows nothing of commands,
  and the run judges read its ``ended_by`` as it is.

No early stop at a flow threshold: at 02:55:35 on 5 Dec the flow touched
68.3 °C during a modulation step, ten minutes before the real cut-out (gap
12 °C).  The gap limit of the fast rule is what keeps that out.

Samples
-------
A :class:`PipeSample` is the whole picture at ``ts``: the latest value of
both sensors.  ``None`` means that sensor is unavailable or unknown, and a
value that is not a number or outside the plausible range counts the same.
Such a sample is kept out of the slopes and marks the observer stale until a
good one comes.  A sample whose time is older than the last one is ignored.
No report for ``stale_s`` (15 min, the heartbeat being 10) is a gap, as a
restart is: a burn in progress is closed at the last good report, the slopes
and the pause are forgotten, and the next report starts afresh.  The
observer's state is not saved: a restart forgets a climb set aside (the
next report's start-up rule may light a burn under way, at that report).

Status
------
``status`` is the boiler status template as a method: firing, paused (went
out while a call is still shown: a cut-out and the boiler's anti-cycling
wait), starting (a call is shown and the burner has not lit; the pump runs
1-6 min before ignition) or idle (nothing calls, or the call has ended
although Tado still shows it for 1-3 min).

The store without a cylinder sensor
-----------------------------------
During a pause in a hot water call the pump keeps running through the coil,
so the flow decays towards the water around it: flow = Tc + A·e^(-t/τ), τ
190 s over all 24 recorded pauses.  ``pause_points`` hands the pause's flow
readings and :func:`loop_decay_estimate` fits Tc; the store is Tc + 1.5 °C,
±2 °C (14:05 cut-out on 5 Dec: 51.7-53.5 °C against a tap of 53.3; the end
of the 75-minute windows: 57.4-58.8 against 59.6).

Stop rules
----------
:func:`already_full` and :func:`minimum_output` are the two tests the run
judge applies to a reading (section 3.3, S1 and S2); the judge holds them
for the times the design gives.

HA-free: this module imports only parameters.py.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from enum import StrEnum

from .parameters import BoilerObserverConfig

# How a burn ended (``BurnerEvent.ended_by``).
ENDED_BY_CALL = "call"
ENDED_BY_CUT_OUT = "cut_out"

# What the burner is doing (``BurnerObserver.status``).
STATUS_FIRING = "firing"
STATUS_PAUSED = "paused"
STATUS_STARTING = "starting"
STATUS_IDLE = "idle"

# The status template's own numbers that are not the observer's settings
# (5 Dec 2026).  A pause longer than any anti-cycling wait (the boiler waits
# 2.2-6.5 min after a stop) means the call is over although Tado still shows
# it.  The pump starting on cold radiators makes the return fall at least
# 2 °C/min, 3 min or more after the status went idle: a call is on the way.
PAUSE_MAX_S = 600.0
PUMP_START_FALL_C_PER_MIN = -2.0
PUMP_START_GUARD_S = 180.0

# The confirmation of a climb the relight guard set aside reads the gap on two
# reports at least this far apart: the node's two readings are 10 s apart,
# and Home Assistant's two pipe sensors report within milliseconds of each
# other, so reports closer than this are one reading (6 Dec 2026).
CONFIRM_SPACING_S = 10.0

# One sensor reading of the two pipes reaches Home Assistant as two reports,
# flow then return, milliseconds apart: 4-25 ms on all 1,582 pairs of the
# sensor node, 6 Dec 16:15 - 7 Dec 19:25 2026 (the return always second),
# while two readings of one pipe are at least 8.2 s apart.  The relight guard
# takes a climb starting this little before the overtake as starting on the
# overtake's own reading (2.28.4; 6 Dec 20:25:59, below).
READING_PAIR_S = 1.0

# A pause shorter than this has no decay to fit (the reference fit needs
# 90 s between the skipped start and the relight).
DECAY_MIN_SPAN_S = 90.0
# The fit's flow may fall by more than this above its asymptote; a flow still
# rising is not a decay (sensor steps are 0.5 °C).
DECAY_RISE_TOLERANCE_C = 0.5

# History kept for the slopes and the trough search, in slope windows.  Three
# cover the two windows the trough search looks back; the burn's end needs the
# call-end window as well (see ``_keep_s``).
_HISTORY_WINDOWS = 3
# The flow readings of one burn are kept for its peak; a flame that never
# goes out must not grow them without limit.
_BURN_KEEP = 2000
# The return readings kept for the return at a burn's peak (2.28.10, the
# store estimate's fallback): longer than the latest a flame-out is seen
# after its peak (a slow sag in 0.6 °C steps a minute apart: up to about
# 480 s, the 2.28.6 known limit), so the peak's reading is still held.
# Kept apart from the slopes' history, which nothing here lengthens.
_RETURN_KEEP_S = 1200.0


class BurnerEventKind(StrEnum):
    FLAME_ON = "flame_on"
    FLAME_OUT = "flame_out"
    ENDED_BY = "ended_by"


@dataclass(frozen=True)
class PipeSample:
    """The two pipe temperatures at ``ts`` (seconds, UTC epoch).

    ``None``: that sensor is unavailable or unknown.
    """

    ts: float
    flow_c: float | None
    return_c: float | None


@dataclass(frozen=True)
class BurnerEvent:
    """Something the burner did.

    ``ts``: flame_on, the start of the burn; flame_out, when it was seen;
    ended_by, 120 s after the flame-out.  ``likely_cut_out``: the fast
    flame-out rule fired.  ``ended_by``: ``"call"`` or ``"cut_out"`` (a
    cut-out only for a flow that reached ``cutout_peak_c``); None on a
    flame_out, and on an ended_by that is not known (neither, or the sensors
    were unusable).
    ``peak_flow_c`` and ``burn_s``: on flame_out and ended_by, the top of the
    flow's last fall and the time from the flame to it.  ``pause_s``: on
    flame_on, the time from the previous burn's peak to this flame (None
    for the first burn seen).
    ``peak_return_c``: on flame_out, the return reported with the flow's
    peak (the latest return report at or within ``READING_PAIR_S`` after it:
    the same reading); None when the flame-out closes a gap in the pipes or
    no return was held then (2.28.10; only the store estimate reads it).
    ``confirmed`` and ``start_return_c``: on flame_on, the climb was set
    aside by the relight guard and lit by the confirmation, up to about three
    minutes after it began (``ts`` is still its start); the return at that
    start.  ``flame_out_ts`` and ``overtake_ts``: on ended_by, when the
    flame-out was reported, and the first reading after the peak at which
    the return was above the flow by ``call_end_overtake_c`` (None when it
    never was): :func:`booked_ending` reads them.
    """

    ts: float
    kind: BurnerEventKind
    likely_cut_out: bool = False
    ended_by: str | None = None
    peak_flow_c: float | None = None
    burn_s: float | None = None
    pause_s: float | None = None
    confirmed: bool = False
    start_return_c: float | None = None
    flame_out_ts: float | None = None
    overtake_ts: float | None = None
    peak_return_c: float | None = None


@dataclass(frozen=True)
class ObserverView:
    """The observer's picture at ``ts``.

    ``flow_c`` / ``return_c``: the latest usable readings, None when the
    latest report of that sensor was not usable or the observer is stale.
    ``flow_slope_c_per_min``: over the slope window, None until the history
    covers it.  ``flame_on_ts``: the start of the burn in progress, or of the
    last one.  ``stale``: the latest picture cannot be used (nothing yet, a
    sensor unavailable, a value out of range, or no report for ``stale_s``).
    """

    ts: float
    flow_c: float | None
    return_c: float | None
    flow_slope_c_per_min: float | None
    lit: bool
    flame_on_ts: float | None
    last_flame_out_ts: float | None
    stale: bool


@dataclass
class _Pending:
    """A flame-out whose ending is not yet known."""

    out_ts: float
    due_ts: float
    peak_ts: float
    peak_c: float
    burn_s: float
    overtaken: bool
    overtake_ts: float | None = None


@dataclass
class _Held:
    """A climb the relight guard set aside, waiting for its confirmation."""

    start_ts: float
    start_c: float
    start_return_c: float | None
    # The first picture at or after the test with the gap still open.
    ok_ts: float | None = None


class BurnerObserver:
    """Reads the burner from the pipe samples (see the module docstring)."""

    def __init__(self, cfg: BoilerObserverConfig) -> None:
        self._cfg = cfg
        self._keep_s = max(_HISTORY_WINDOWS * cfg.slope_window_s,
                           2.0 * cfg.call_end_window_s)
        self._reset_history()
        self._last_ts: float | None = None
        self._now: float = -math.inf
        self._bad = False
        self._flow: float | None = None
        self._ret: float | None = None
        self._last_good_ts: float | None = None
        self._closed = False
        # The burner.
        self._lit = False
        self._has_state = False
        self._on_ts: float | None = None
        self._burn: list[tuple[float, float]] = []
        self._last_out_ts: float | None = None
        self._last_end_ts: float | None = None
        self._pending: _Pending | None = None
        self._out_overtaken = False
        # The first reading after the last burn's peak with the return above
        # the flow (while its ending was open): the relight guard's anchor.
        self._overtake_ts: float | None = None
        # A climb the relight guard set aside, and the start of the last one
        # dropped (the same climb seen again is not set aside again).
        self._held: _Held | None = None
        self._dropped_start: float | None = None
        # The latest pause (in progress or the last one).
        self._pause: list[tuple[float, float]] = []
        self._pause_open = False
        # The status template's own state.
        self._status: str | None = None
        self._status_changed_ts = 0.0
        self._status_now = -math.inf
        self._calling: bool | None = None
        self._call_edge_ts: float | None = None

    # ------------------------------------------------------------------
    # Feeding
    # ------------------------------------------------------------------

    def feed(self, sample: PipeSample) -> list[BurnerEvent]:
        """Take the next report (in time order) and return what it caused.

        A sample that is not finite in time or older than the last one is
        ignored.
        """
        ts = sample.ts
        if not _finite(ts) or (self._last_ts is not None and ts < self._last_ts):
            return []
        now = max(ts, self._now)
        events = self._advance(now)
        self._last_ts = ts
        self._now = now
        flow = self._usable(sample.flow_c)
        ret = self._usable(sample.return_c)
        self._flow, self._ret = flow, ret
        if flow is None or ret is None:
            self._bad = True
            return events
        self._bad = False
        self._closed = False
        self._record(ts, flow, ret)
        self._last_good_ts = ts
        events += self._evaluate(now, fresh=True)
        return events

    def tick(self, now: float) -> list[BurnerEvent]:
        """Move time on to ``now`` without a report; return what that caused.

        The sensors report only changes, so a flame that goes out leaves the
        pipes flat and nothing to feed: the rules are read again on the held
        values.  A ``now`` older than one already seen is ignored.
        """
        if not _finite(now) or now < self._now:
            return []
        events = self._advance(now)
        self._now = now
        if self._usable_now():
            events += self._evaluate(now, fresh=False)
        return events

    def view(self, now: float) -> ObserverView:
        """The picture at ``now`` (no state changes)."""
        stale = self._stale(now)
        usable = not stale
        return ObserverView(
            ts=now,
            flow_c=self._flow if usable else None,
            return_c=self._ret if usable else None,
            flow_slope_c_per_min=self._slope(self._f, now) if usable else None,
            lit=self._lit,
            flame_on_ts=self._on_ts,
            last_flame_out_ts=self._last_out_ts,
            stale=stale,
        )

    @property
    def held_since(self) -> float | None:
        """The start of a climb the relight guard has set aside and not yet
        confirmed or dropped (None when there is none).  Nothing else shows
        it: the observer is not lit meanwhile (``view``, ``status``)."""
        return self._held.start_ts if self._held is not None else None

    def pause_points(self) -> list[tuple[float, float]]:
        """(ts, flow) readings of the latest pause, from the burn's peak.

        The first point is the peak, which :func:`loop_decay_estimate` skips
        to the end of the flame-out's mixing.  A pause in progress grows with
        every new flow value; after a relight it stops at the lowest reading
        before the climb.  Empty before the first flame-out.
        """
        return list(self._pause)

    def status(self, now: float, calling: bool) -> str:
        """Firing, paused, starting or idle, as the boiler status template.

        ``calling``: Tado shows a call for heat.  Call this on every report
        and every minute (the controller does): the changes of ``calling``
        are noticed here.  While the pipes cannot be read the last status is
        kept; a gap of ``stale_s`` makes it idle.
        """
        if not _finite(now) or now < self._status_now:
            return self._status or STATUS_IDLE
        self._status_now = now
        if self._calling is not None and calling != self._calling:
            self._call_edge_ts = now
        self._calling = calling
        if not self._usable_now() or not self._has_state:
            if self._status is None:
                self._status = STATUS_IDLE
                self._status_changed_ts = now
            return self._status
        previous = self._status
        if self._lit:
            new = STATUS_FIRING
        elif previous == STATUS_FIRING:
            overran = self._out_overtaken
            new = STATUS_PAUSED if calling and not overran else STATUS_IDLE
        elif previous == STATUS_PAUSED:
            since = now - self._status_changed_ts
            if not calling or self._out_overtaken or since >= PAUSE_MAX_S:
                new = STATUS_IDLE
            else:
                new = STATUS_PAUSED
        elif not calling:
            new = STATUS_IDLE
        elif previous == STATUS_IDLE:
            since = now - self._status_changed_ts
            return_slope = self._slope(self._r, now)
            call_changed = (self._call_edge_ts is not None
                            and self._call_edge_ts > self._status_changed_ts)
            pump_started = (since >= PUMP_START_GUARD_S and return_slope is not None
                            and return_slope <= PUMP_START_FALL_C_PER_MIN)
            new = STATUS_STARTING if call_changed or pump_started else STATUS_IDLE
        else:
            # starting stays so; with no state of its own (a restart) a call
            # waits for the burner.
            new = STATUS_STARTING
        if new != previous:
            self._status = new
            if previous == STATUS_FIRING and self._last_out_ts is not None:
                self._status_changed_ts = self._last_out_ts
            else:
                self._status_changed_ts = now
        return new

    # ------------------------------------------------------------------
    # The rules
    # ------------------------------------------------------------------

    def _evaluate(self, now: float, *, fresh: bool) -> list[BurnerEvent]:
        """The rules on the latest values.  ``fresh``: a report came now
        (``feed``); a tick only re-reads the values last reported."""
        cfg = self._cfg
        flow, ret = self._f[-1], self._r[-1]
        gap = flow - ret
        slope = self._slope(self._f, now)
        events: list[BurnerEvent] = []
        if self._lit:
            if self._burn_changed(flow):
                self._burn.append((self._t[-1], flow))
                if len(self._burn) > _BURN_KEEP:
                    del self._burn[: _BURN_KEEP // 2]
            peak_c = self._burn_peak()[1]
            fast = (
                peak_c >= cfg.cutout_peak_c
                and peak_c - flow >= cfg.cutout_drop_c
                and gap < cfg.cutout_gap_c
                and self._recent_high(now) - flow >= cfg.cutout_fall_c
            )
            s = 0.0 if slope is None else slope
            general = ((gap < cfg.off_gap_c and s <= cfg.off_fall_c_per_min)
                       or (gap < cfg.converged_gap_c and s < cfg.rising_c_per_min))
            if fast or general:
                events.append(self._flame_out(now, likely_cut_out=fast))
            return events
        if self._pause_open and self._burn_changed_pause(flow):
            self._pause.append((self._t[-1], flow))
        if self._pending is not None:
            self._watch_overtake(self._t[-1], gap)
        if self._held is not None:
            events += self._check_held(now, gap, fresh=fresh)
            if self._lit:
                return events
        ignition = slope is not None and slope >= cfg.ignite_rate_c_per_min
        underway = (
            not self._has_state
            and gap >= cfg.underway_gap_c
            and flow >= cfg.underway_flow_c
            and (slope is None or slope > cfg.underway_fall_c_per_min)
        )
        self._has_state = True
        if ignition or underway:
            events += self._flame_on(now, ignition=ignition)
        return events

    def _flame_on(self, now: float, *, ignition: bool) -> list[BurnerEvent]:
        start_ts, start_c = self._t[-1], self._f[-1]
        start_r: float | None = self._r[-1]
        if ignition:
            floor = max(now - 2.0 * self._cfg.slope_window_s,
                        self._last_end_ts if self._last_end_ts is not None else -math.inf)
            best: tuple[float, float, float] | None = None
            previous_f: float | None = None
            for ts, f, r in zip(self._t, self._f, self._r, strict=True):
                # A run of equal readings is one report (the others are the
                # return's); of equally low reports the latest is the start.
                if ts < floor:
                    continue
                if f != previous_f and (best is None or f <= best[1]):
                    best = (ts, f, r)
                previous_f = f
            if best is not None:
                start_ts, start_c, start_r = best
            if self._slosh(start_ts):
                # The call ended (the return overtook the flow): the zone
                # valves are shut and the pump's overrun sloshes the loop, no
                # flame.  Set the climb aside for the confirmation; nothing
                # else changes.
                self._hold(start_ts, start_c, start_r)
                return []
        return self._light(start_ts, start_c, ignition=ignition)

    def _slosh(self, start_ts: float) -> bool:
        """A climb starting at ``start_ts`` is the pump's overrun after a call
        ended: the last burn was overtaken (its return rose above its flow
        while its ending was open), the climb began at or after the first
        reading that showed it, and less than ``relight_guard_s`` after.

        The overtake is dated at the report that showed it, the climb's start
        at its lowest flow report; when the return's report of that same
        reading showed the overtake, it came milliseconds after the flow's,
        so a start up to ``READING_PAIR_S`` before the overtake is on its
        reading (2.28.4).  A guard of 0 is no guard."""
        overtake = self._overtake_ts
        return (self._cfg.relight_guard_s > 0
                and self._out_overtaken and overtake is not None
                and overtake - READING_PAIR_S <= start_ts
                < overtake + self._cfg.relight_guard_s)

    def _hold(self, start_ts: float, start_c: float, start_r: float | None) -> None:
        """Set a climb aside for the confirmation.  The same climb seen again
        keeps its clock, and one already dropped is not set aside again."""
        if self._cfg.relight_confirm_s <= 0:
            return
        held = self._held
        if held is not None and held.start_ts == start_ts:
            return
        if self._dropped_start == start_ts:
            return
        self._held = _Held(start_ts=start_ts, start_c=start_c, start_return_c=start_r)

    def _check_held(self, now: float, gap: float, *, fresh: bool) -> list[BurnerEvent]:
        """The confirmation of a climb the relight guard set aside: from
        ``relight_confirm_s`` after it began, the gap is still at least
        ``off_gap_c`` on two reports ``CONFIRM_SPACING_S`` or more apart (a
        flame keeps the flow above the return; every recorded slosh has
        closed its gap by then).  Only a report (``fresh``) confirms: the
        node reads both sensors every 10 s, Roomstat knows only what was
        published, so a value a tick re-reads is not a reading (review of
        2.28.3, A2: a slosh followed by silent sensors whose last report
        showed the gap open would otherwise be lit by two ticks).  Any
        picture with the gap under it, a tick's included, drops the climb:
        the latest values then show no flame."""
        held = self._held
        assert held is not None  # callers check
        if now - held.start_ts < self._cfg.relight_confirm_s:
            return []
        if gap < self._cfg.off_gap_c:
            self._dropped_start = held.start_ts
            self._held = None
            return []
        if not fresh:
            return []
        if held.ok_ts is None:
            held.ok_ts = now
            return []
        if now - held.ok_ts < CONFIRM_SPACING_S:
            return []
        return self._light(held.start_ts, held.start_c, ignition=True, held=held)

    def _light(self, start_ts: float, start_c: float, *, ignition: bool,
               held: _Held | None = None) -> list[BurnerEvent]:
        events: list[BurnerEvent] = []
        if self._pending is not None:
            events.append(self._resolve(ended_by_known=True))
        pause_s = (None if self._last_end_ts is None or not ignition
                   else max(0.0, start_ts - self._last_end_ts))
        self._lit = True
        self._on_ts = start_ts
        self._burn = [(start_ts, start_c)]
        if held is not None:
            # Lit up to minutes after it began: the flow since then, for the
            # burn's peak.
            for ts, f in zip(self._t, self._f, strict=True):
                if ts > start_ts and self._burn_changed(f):
                    self._burn.append((ts, f))
        elif self._t[-1] > start_ts and self._f[-1] != start_c:
            self._burn.append((self._t[-1], self._f[-1]))
        if self._pause_open:
            self._pause = [p for p in self._pause if p[0] <= start_ts]
            self._pause_open = False
        self._held = None
        events.append(BurnerEvent(
            ts=start_ts, kind=BurnerEventKind.FLAME_ON, pause_s=pause_s,
            confirmed=held is not None,
            start_return_c=held.start_return_c if held is not None else None))
        return events

    def _flame_out(self, now: float, *, likely_cut_out: bool) -> BurnerEvent:
        peak_ts, peak_c = self._burn_peak()
        on_ts = self._on_ts if self._on_ts is not None else peak_ts
        burn_s = max(0.0, peak_ts - on_ts)
        self._lit = False
        self._last_out_ts = now
        self._last_end_ts = peak_ts
        self._pause = [(peak_ts, peak_c)] + [(t, f) for t, f in self._burn if t > peak_ts]
        self._pause_open = True
        overtake_ts = next(
            (t for t, f, r in zip(self._t, self._f, self._r, strict=True)
             if t >= peak_ts and r - f >= self._cfg.call_end_overtake_c), None)
        overtaken = overtake_ts is not None
        self._pending = _Pending(
            out_ts=now, due_ts=now + self._cfg.call_end_window_s, peak_ts=peak_ts,
            peak_c=peak_c, burn_s=burn_s, overtaken=overtaken, overtake_ts=overtake_ts)
        self._out_overtaken = overtaken
        self._overtake_ts = overtake_ts
        return BurnerEvent(ts=now, kind=BurnerEventKind.FLAME_OUT,
                           likely_cut_out=likely_cut_out, peak_flow_c=peak_c,
                           burn_s=burn_s, peak_return_c=self._return_at(peak_ts))

    def _return_at(self, ts: float) -> float | None:
        """The return held at the reading of ``ts``: the latest usable
        return report at or within ``READING_PAIR_S`` after it (a reading's
        return comes milliseconds after its flow).  None when none is kept."""
        returns = self._returns
        i = bisect_right(returns, (ts + READING_PAIR_S, math.inf)) - 1
        return returns[i][1] if i >= 0 else None

    def _burn_peak(self) -> tuple[float, float]:
        """The top of the flow's last fall: where the burn ended."""
        burn = self._burn
        p = len(burn) - 1
        while p > 0 and burn[p - 1][1] >= burn[p][1]:
            p -= 1
        return burn[p]

    def _watch_overtake(self, ts: float, gap: float) -> None:
        pending = self._pending
        if (pending is not None and ts >= pending.peak_ts
                and gap <= -self._cfg.call_end_overtake_c):
            if pending.overtake_ts is None:
                pending.overtake_ts = ts
                self._overtake_ts = ts
            pending.overtaken = True
            self._out_overtaken = True

    def _resolve(self, *, ended_by_known: bool) -> BurnerEvent:
        pending = self._pending
        assert pending is not None  # callers check
        self._pending = None
        ended_by: str | None = None
        if ended_by_known and pending.overtaken:
            ended_by = ENDED_BY_CALL
        elif ended_by_known and pending.peak_c >= self._cfg.cutout_peak_c:
            # A cut-out needs the flow in the cut-out range (the boiler stops
            # itself at about 69 °C); a burn that ended below it and not by
            # the call ended for a reason the pipes do not tell.
            ended_by = ENDED_BY_CUT_OUT
        return BurnerEvent(ts=pending.due_ts, kind=BurnerEventKind.ENDED_BY,
                           ended_by=ended_by, peak_flow_c=pending.peak_c,
                           burn_s=pending.burn_s, flame_out_ts=pending.out_ts,
                           overtake_ts=pending.overtake_ts if ended_by_known else None)

    def _advance(self, now: float) -> list[BurnerEvent]:
        """What time alone does: a pending ending falls due, a gap closes a burn."""
        events: list[BurnerEvent] = []
        pending = self._pending
        if pending is not None and now >= pending.due_ts:
            events.append(self._resolve(ended_by_known=self._usable_now()))
        last_good = self._last_good_ts
        if (last_good is not None and not self._closed
                and now - last_good >= self._cfg.stale_s):
            events += self._close_gap(now)
        return events

    def _close_gap(self, now: float) -> list[BurnerEvent]:
        """No usable report for ``stale_s``: end what was running, forget the slopes."""
        events: list[BurnerEvent] = []
        last_good = self._last_good_ts
        assert last_good is not None  # callers check
        if self._lit:
            peak_ts, peak_c = self._burn_peak()
            on_ts = self._on_ts if self._on_ts is not None else peak_ts
            self._lit = False
            self._last_out_ts = last_good
            self._last_end_ts = peak_ts
            events.append(BurnerEvent(
                ts=last_good, kind=BurnerEventKind.FLAME_OUT, peak_flow_c=peak_c,
                burn_s=max(0.0, peak_ts - on_ts)))
            self._pause = [(peak_ts, peak_c)]
        if self._pending is not None:
            events.append(self._resolve(ended_by_known=False))
        # A climb set aside is forgotten with the slopes (the node's stale rule).
        self._held = None
        self._pause_open = False
        self._has_state = False
        self._closed = True
        self._reset_history()
        self._status = STATUS_IDLE
        self._status_changed_ts = now
        return events

    # ------------------------------------------------------------------
    # History and slopes
    # ------------------------------------------------------------------

    def _reset_history(self) -> None:
        self._t: list[float] = []
        self._f: list[float] = []
        self._r: list[float] = []
        # (ts, return) of the usable reports, a change each (the value holds
        # until the next), for the return at a burn's peak (``_return_at``).
        self._returns: list[tuple[float, float]] = []

    def _record(self, ts: float, flow: float, ret: float) -> None:
        self._t.append(ts)
        self._f.append(flow)
        self._r.append(ret)
        returns = self._returns
        if not returns or returns[-1][1] != ret:
            returns.append((ts, ret))
        keep = bisect_right(returns, (ts - _RETURN_KEEP_S, math.inf)) - 1
        if keep > 0:
            del returns[:keep]
        # Keep what the slopes, the trough search and the ending look back on,
        # and the one reading before it, which still holds at the cut-off.
        cutoff = ts - self._keep_s
        drop = bisect_right(self._t, cutoff) - 1
        if drop > 0:
            del self._t[:drop], self._f[:drop], self._r[:drop]

    def _slope(self, series: list[float], now: float) -> float | None:
        """°C per minute over the slope window, on the held values."""
        if not self._t:
            return None
        window = self._cfg.slope_window_s
        i = bisect_right(self._t, now - window) - 1
        if i < 0:
            return None
        return (series[-1] - series[i]) / window * 60.0

    def _recent_high(self, now: float) -> float:
        """The highest flow held at any moment of the last
        ``cutout_fall_s``: the reports inside the window and the value held
        at its start (the last report before it)."""
        i = max(0, bisect_right(self._t, now - self._cfg.cutout_fall_s) - 1)
        return max(self._f[i:])

    def _burn_changed(self, flow: float) -> bool:
        return not self._burn or self._burn[-1][1] != flow

    def _burn_changed_pause(self, flow: float) -> bool:
        return not self._pause or self._pause[-1][1] != flow

    # ------------------------------------------------------------------
    # Readings
    # ------------------------------------------------------------------

    def _usable(self, value: float | None) -> float | None:
        if value is None or not _finite(value):
            return None
        if not self._cfg.plausible_min_c <= value <= self._cfg.plausible_max_c:
            return None
        return float(value)

    def _usable_now(self) -> bool:
        return bool(self._t) and not self._bad and not self._closed

    def _stale(self, now: float) -> bool:
        if self._last_good_ts is None or self._bad or self._closed:
            return True
        return now - self._last_good_ts >= self._cfg.stale_s


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def loop_decay_estimate(points: list[tuple[float, float]],
                        cfg: BoilerObserverConfig) -> float | None:
    """The store temperature (°C) from a pause's flow readings, or None.

    ``points``: (ts, flow) from the burn's peak (``BurnerObserver.pause_points``).
    The first ``decay_skip_s`` are the flame going out and the pipes mixing
    and are left out; the rest is fitted as flow = Tc + A·e^(-t/τ) with τ =
    ``decay_tau_s`` (least squares in Tc and A), and the store is Tc +
    ``decay_offset_c``.  None when fewer than ``decay_min_points`` readings
    remain, they cover less than 90 s, the fit is degenerate, the flow is
    rising (not a decay) or Tc is not a plausible temperature.  Meant for a
    pause of a hot water call with no room calling: a room's call keeps the
    loop warmer.
    """
    clean = sorted((t, f) for t, f in points if _finite(t) and _finite(f))
    if not clean:
        return None
    start = clean[0][0] + cfg.decay_skip_s
    used = [(t - start, f) for t, f in clean
            if t >= start and cfg.plausible_min_c <= f <= cfg.plausible_max_c]
    if len(used) < cfg.decay_min_points or used[-1][0] - used[0][0] < DECAY_MIN_SPAN_S:
        return None
    tau = cfg.decay_tau_s
    if not _finite(tau) or tau <= 0:
        return None
    n = float(len(used))
    xs = [math.exp(-t / tau) for t, _ in used]
    ys = [f for _, f in used]
    sx, sy = sum(xs), sum(ys)
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, ys, strict=True))
    det = n * sxx - sx * sx
    if det < 1e-9:
        return None
    tc = (sy * sxx - sx * sxy) / det
    amplitude = (n * sxy - sx * sy) / det
    if amplitude < -DECAY_RISE_TOLERANCE_C:
        return None
    if not cfg.plausible_min_c <= tc <= cfg.plausible_max_c:
        return None
    return tc + cfg.decay_offset_c


def booked_ending(event: BurnerEvent, command_ts: list[float] | tuple[float, ...],
                  cfg: BoilerObserverConfig) -> str | None:
    """How a burn's ending (an ``ended_by`` event) is booked, given the
    times of Roomstat's own hot water commands that may have landed (a
    switch-on or a hand-back sent, its outcome ok or unknown).

    The observer says ``"call"`` when the return overtook the flow after the
    peak: the zone valves shut and the pump overran through the bypass.  When
    Roomstat itself switched the hot water zone on or handed it back after the
    flame-out was reported and before that overtake, the pipes moved because
    of the command (a valve opening or shutting), so the overtake says
    nothing of how the burn ended: the ending is then read from the peak
    alone, a cut-out when the flow reached ``cutout_peak_c``, else not known
    (None).  An overtake seen at or before the command still means the call
    ended, and a command sent before the flame-out was reported (a run ended
    at the efficient point, then the boiler stopped because of it) leaves
    the call.  Every other ending is the observer's.

    The observer's own ``ended_by`` is unchanged: the run judges read it
    (fix of 6 Dec 2026, no control change; see CLAUDE.md).
    """
    if event.ended_by != ENDED_BY_CALL:
        return event.ended_by
    out_ts, overtake_ts = event.flame_out_ts, event.overtake_ts
    if out_ts is None or overtake_ts is None:
        return event.ended_by
    if any(_finite(ts) and out_ts <= ts < overtake_ts for ts in command_ts):
        peak = event.peak_flow_c
        if peak is not None and peak >= cfg.cutout_peak_c:
            return ENDED_BY_CUT_OUT
        return None
    return ENDED_BY_CALL


def minimum_output(flow_c: float, return_c: float, setting_c: float,
                   margin_c: float, gap_c: float) -> bool:
    """Rule S2's test: the flow is ``margin_c`` over the setting and the gap
    is ``gap_c`` or less (the boiler has modulated down: the cylinder is
    taking little).  The judge holds it for 60 s.

    Flow alone is wrong: at 02:55:35 on 5 Dec the flow was at 68.3 with a gap
    of 12, and on the reheat from empty it fires at minute 7.
    """
    return flow_c >= setting_c + margin_c and flow_c - return_c <= gap_c


def already_full(flow_c: float, return_c: float, slope: float, setting_c: float,
                 gap_c: float, rise: float) -> bool:
    """Rule S1's test: the flow is at the setting, still climbing ``rise``
    °C/min or more, with a gap of ``gap_c`` or less: the pipes are warm
    because the cylinder gives the heat no way out.

    A full cylinder on 5 Dec 10:45 showed a gap of 5.1-6.4 with the flow
    climbing 3-4 °C/min through 64, and 14:02 a gap of 6.0-7.3 at 65-66;
    with room in the cylinder the gap is 14-19 from minute 2.  In the first
    30-90 s of any burn the gap reads 0-9 while the pump mixes, which the
    judge ignores.  A slope that is not a number is not a rise.
    """
    return flow_c >= setting_c and slope >= rise and flow_c - return_c <= gap_c


def _finite(value: float) -> bool:
    return isinstance(value, int | float) and math.isfinite(value)
