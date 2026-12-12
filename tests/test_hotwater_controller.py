"""The hot water controller (hotwater_controller.py).

Replay tests drive the controller over the recorded pipes of 4-5 Dec 2026
(``tests/hotwater_replay.py``) the way the manager will: one step at every pipe
report and every 60 s, the fixture's zones calling and the living room's
modes, every command answered at once.  The recording is open loop (the old
schedule's windows are in it), so the old windows reach the controller as hot
water that someone else started, and what the controller does is read against
the design's tables.  Synthetic tests use a ``Bench``: one clock, one observer
picture, every command answered by a queue of outcomes.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

from tests.hotwater_replay import recording, utc
from tests.pure_modules import boiler, hotwater_controller, hotwater_judge, parameters

C = hotwater_controller
Phase = C.Phase
Kind = C.RunKind
Reason = hotwater_judge.StopReason
KIND = boiler.BurnerEventKind
CFG = parameters.HotWaterConfig()
UTC = dt.UTC
LONDON = ZoneInfo("Europe/London")


def cfg_with(**kw) -> parameters.HotWaterConfig:
    return dataclasses.replace(CFG, **kw)


def T(day: int, h: int = 0, m: int = 0, s: float = 0.0, month: int = 12, year: int = 2026) -> float:
    return dt.datetime(year, month, day, h, m, tzinfo=UTC).timestamp() + s


def hhmm(ts: float, tz=UTC) -> str:
    return dt.datetime.fromtimestamp(ts, tz).strftime("%H:%M:%S")


# ----------------------------------------------------------------------
# A synthetic bench
# ----------------------------------------------------------------------


def on(ts, pause_s=None):
    return boiler.BurnerEvent(ts=ts, kind=KIND.FLAME_ON, pause_s=pause_s)


def out(ts, *, fast=True, burn_s=600.0, peak=69.0):
    return boiler.BurnerEvent(ts=ts, kind=KIND.FLAME_OUT, likely_cut_out=fast,
                              peak_flow_c=peak, burn_s=burn_s)


def ended(ts, by, burn_s=600.0, peak=69.0):
    return boiler.BurnerEvent(ts=ts, kind=KIND.ENDED_BY, ended_by=by, peak_flow_c=peak,
                              burn_s=burn_s)


class Bench:
    """One clock, one observer picture, a queue of answers to the commands."""

    def __init__(self, start, cfg=CFG, tz=UTC, controller=None, **state):
        self.cfg = cfg
        self.tz = tz
        self.c = controller or C.HotWaterController(cfg, tz)
        self.now = start
        self.mode = "auto"
        self.vacation = False
        self.lit = False
        self.flame_on = None
        self.flow = 45.0
        self.ret = 38.0
        self.slope = 0.0
        self.stale = False
        self.shown = False
        self.off_seen = None
        self.answer_shows = True
        self.manual = False
        self.zones = frozenset()
        self.firing = None
        self.episodes = {}
        self.room_stopped = None
        self.home = True
        self.arrival = None
        self.close = None
        self.points = ()
        self.answers: list = []
        self.auto_answer = True
        self.log: list[tuple[float, str]] = []
        self.commands: list[tuple[float, C.Command]] = []
        self.finished: list = []
        for key, value in state.items():
            setattr(self, key, value)

    # -- the picture --------------------------------------------------

    def view(self):
        return boiler.ObserverView(
            ts=self.now, flow_c=None if self.stale else self.flow,
            return_c=None if self.stale else self.ret,
            flow_slope_c_per_min=None if self.stale else self.slope, lit=self.lit,
            flame_on_ts=self.flame_on, last_flame_out_ts=None, stale=self.stale)

    def inputs(self, events=()):
        return C.ControllerInputs(
            now=self.now, mode=self.mode, vacation=self.vacation, view=self.view(),
            events=list(events), tado_heat_shown=self.shown, zones_calling=self.zones,
            room_burn_firing_s=self.firing, room_heatup_episodes=dict(self.episodes),
            room_stopped_ts=self.room_stopped, someone_home=self.home, arrival_ts=self.arrival,
            someone_close=self.close, pause_points=tuple(self.points),
            tado_heat_manual=self.manual, tado_off_seen_ts=self.off_seen)

    # -- stepping -----------------------------------------------------

    def _collect(self, decision):
        for line in decision.lines:
            self.log.append((self.now, line))
        if decision.finished is not None:
            self.finished.append(decision.finished)

    def step(self, seconds=60.0, events=(), **state):
        self.now += seconds
        for key, value in state.items():
            setattr(self, key, value)
        decision = self.c.step(self.inputs(events))
        self._collect(decision)
        self.decision = decision
        self._answer(decision)
        return decision

    def _answer(self, decision):
        command = decision.command
        guard = 0
        while command is not None and guard < 30:
            guard += 1
            self.commands.append((self.now, command))
            if not self.auto_answer:
                return
            ok, error = self.answers.pop(0) if self.answers else (True, None)
            if ok and self.answer_shows:
                self.shown = command.action == "timer_on"
            result = self.c.command_result(command.action, ok, self.now, error)
            self._collect(result)
            command = result.command

    def answer(self, ok=True, error=None, seconds=0.0):
        """Answer the last command by hand (``auto_answer`` off)."""
        self.now += seconds
        action = self.commands[-1][1].action
        result = self.c.command_result(action, ok, self.now, error)
        self._collect(result)
        self.decision = result
        self._answer(result)
        return result

    def run_to(self, until, every=60.0, **state):
        """Step every ``every`` s up to ``until``."""
        while self.now + every <= until + 1e-6:
            self.step(every, **state)
            state = {}

    def burn(self, seconds=0.0, *, pause_s=None, **state):
        """The flame lights ``seconds`` after now."""
        self.step(seconds, events=[on(self.now + seconds, pause_s)], lit=True,
                  flame_on=self.now + seconds, **state)

    def cut_out(self, seconds=0.0, *, fast=True, burn_s=600.0, **state):
        """The flame goes out ``seconds`` from now, flagged as a cut-out."""
        self.step(seconds, events=[out(self.now + seconds, fast=fast, burn_s=burn_s)],
                  lit=False, **state)

    # -- reads ----------------------------------------------------------

    @property
    def actions(self):
        return [c.action for _, c in self.commands]

    @property
    def reasons(self):
        return [c.reason for _, c in self.commands]

    def text(self):
        return "\n".join(line for _, line in self.log)

    def lines_with(self, needle):
        return [line for _, line in self.log if needle in line]


def start_of(day=8, h=0, m=0, month=12, year=2026):
    return T(day, h, m, month=month, year=year)


def a_run(b: Bench, *, to_flame=True):
    """Bring an idle bench to its 07:00 anchor and the run started there."""
    b.run_to(T(8, 7, 0))
    assert b.actions == ["timer_on"], b.text()
    if to_flame:
        b.burn(60.0, flow=60.0, ret=45.0)
    return b


# ----------------------------------------------------------------------
# The recorded day
# ----------------------------------------------------------------------


class Replay:
    """The controller on the recorded pipes from ``start`` to ``end``.

    ``outside``: the recorded old-schedule windows show as Tado heat (the
    controller starts none of them).  Our own switch-ons show immediately and
    our ``auto`` ends them.  ``episodes``: the living room's heat-up counter.
    """

    def __init__(self, start, end, cfg=CFG, *, outside=True, ctrl=None, tz=UTC,
                 stop=None, rec=None):
        rec = rec or recording(60.0)
        self.rec = rec
        self.ctrl = ctrl or C.HotWaterController(cfg, tz)
        self.commands: list[tuple[float, C.Command]] = []
        self.log: list[tuple[float, str]] = []
        self.finished: list = []
        self.phases: list[tuple[float, Phase]] = []
        own_on = False
        # Our ``auto`` ends a window of the old schedule that is still on in
        # the recording (Tado hands back to its schedule, which is at Off).
        ended_by_us = False
        mode = None
        episodes = 0
        stopped_ts = None
        for step in rec.steps:
            if step.now < start or step.now > end:
                continue
            new = self._mode_at(step.now)
            if new != mode:
                if new == "heat":
                    episodes += 1
                if mode == "heat" and new in ("coast", "stop"):
                    stopped_ts = step.now
                mode = new
            window = outside and rec.call_at(step.now)
            if not window:
                ended_by_us = False
            shown = own_on or (window and not ended_by_us)
            view = step.view
            firing = (step.now - view.flame_on_ts
                      if view.lit and view.flame_on_ts and step.zones and not own_on else None)
            decision = self.ctrl.step(C.ControllerInputs(
                now=step.now, mode="auto", vacation=False, view=view, events=step.events,
                tado_heat_shown=shown, zones_calling=step.zones, room_burn_firing_s=firing,
                room_heatup_episodes={"living": episodes}, room_stopped_ts=stopped_ts,
                someone_home=True, pause_points=tuple(step.pause_points)))
            self._take(step.now, decision)
            while decision.command is not None:
                self.commands.append((step.now, decision.command))
                own_on = decision.command.action == "timer_on"
                ended_by_us = not own_on
                decision = self.ctrl.command_result(decision.command.action, True, step.now)
                self._take(step.now, decision)
            self.phases.append((step.now, self.ctrl.phase))
            if stop is not None and stop(self):
                break

    def _mode_at(self, ts):
        mode = None
        for t, value in self.rec.living_modes:
            if t <= ts:
                mode = value
        return mode

    def _take(self, ts, decision):
        self.log.extend((ts, line) for line in decision.lines)
        if decision.finished is not None:
            self.finished.append(decision.finished)

    def starts(self):
        return [(t, c) for t, c in self.commands if c.action == "timer_on"]

    def stops(self):
        return [(t, c) for t, c in self.commands if c.action == "auto"]


@pytest.fixture(scope="module")
def day():
    """4 Dec 18:00 -> 5 Dec 14:15 with the old windows as outside heat."""
    return Replay(utc(4, 18, 0), utc(5, 14, 15))


class TestTheRecordedDay:
    def test_only_timer_on_and_auto_are_ever_sent(self, day):
        assert {c.action for _, c in day.commands} == {"timer_on", "auto"}
        assert all(c.timer_s in (None, 4500, 7200) for _, c in day.commands)

    def test_the_old_windows_are_observed_not_commanded(self, day):
        # No switch-on at 18:45, 02:45, 10:45 or 13:00 (the old schedule's
        # windows) and no auto in them.
        for window in ((18, 45, 4), (2, 45, 5), (10, 45, 5), (13, 0, 5)):
            h, m, d = window
            lo, hi = utc(d, h, m, -1), utc(d, h, m, 75 * 60)
            assert not [t for t, _ in day.commands if lo <= t <= hi
                        if d != 5 or h != 13], window
        observed = [s for s in day.finished if s.kind == "outside"]
        assert len(observed) == 4
        assert [s.stop_reason for s in observed] == [
            Reason.EFFICIENT, Reason.EFFICIENT, Reason.EFFICIENT, Reason.CALL_ENDED]

    def test_observed_windows_count_as_reheats_except_the_one_the_call_ended(self, day):
        observed = [s for s in day.finished if s.kind == "outside"]
        assert [s.counts_as_reheat for s in observed] == [True, True, True, False]
        # 18:45 window: first cut-out 19:08, efficient point 19:01.
        assert utc(4, 19, 0) <= observed[0].stopped_ts <= utc(4, 19, 2)
        # 10:45 window: the full cylinder.
        assert utc(5, 10, 50) <= observed[2].stopped_ts <= utc(5, 10, 52)

    def test_the_morning_run_starts_early_at_the_rooms_cut_out(self, day):
        starts = [(t, c) for t, c in day.starts() if c.reason == "early"]
        assert len(starts) == 1
        t, command = starts[0]
        assert abs(t - utc(5, 6, 30, 51)) <= 60
        assert command.timer_s == 4500

    def test_the_early_run_stops_at_the_efficient_point(self, day):
        stop = [(t, c) for t, c in day.stops() if c.reason == "efficient"
                and utc(5, 6, 0) < t < utc(5, 7, 30)]
        assert len(stop) == 1
        assert utc(5, 6, 33) <= stop[0][0] <= utc(5, 6, 38)

    def test_the_anchor_it_started_early_is_not_run_again(self, day):
        morning = [t for t, c in day.starts()
                   if utc(5, 6, 0) <= t <= utc(5, 8, 0) and c.reason != "buffer"]
        assert len(morning) == 1

    def test_a_buffer_attempt_comes_minutes_after_the_early_runs_efficient_stop(self, day):
        # 2.28.1 (owner, 6 Dec 2026): no reheat gap for a buffer attempt.  The
        # room's cut-out 3 min after the early run's efficient stop (06:35:59)
        # starts one; 2.28.0 refused everything inside the 90 minutes and made
        # its one attempt at 08:07:51, which found no relight.  The pipes after
        # 06:38:47 are open loop (a boiler that got no hot water), so the
        # verdict on them says nothing.
        buffers = [(t, c) for t, c in day.starts() if c.reason == "buffer"]
        assert [t for t, _ in buffers] == [pytest.approx(utc(5, 6, 38, 47), abs=1)]
        ends = [(t2, c.reason) for t2, c in day.stops() if utc(5, 6, 38) <= t2 <= utc(5, 8, 30)]
        assert [r for _, r in ends] == ["buffer_failed"]
        # The same heat-up episode: no second attempt at 07:24 or 08:07.
        assert not [t for t, c in day.starts() if utc(5, 6, 45) <= t <= utc(5, 9, 0)]

    def test_the_14_00_run_starts_at_the_anchor_and_stops_at_the_efficient_point(self, day):
        starts = [(t, c) for t, c in day.starts() if c.reason == "anchor"
                  and t >= utc(5, 13, 0)]
        assert len(starts) == 1
        assert starts[0][0] == utc(5, 14, 0)
        stops = [(t, c) for t, c in day.stops() if t >= utc(5, 14, 0)]
        assert [c.reason for _, c in stops] == ["efficient"]
        assert utc(5, 14, 3) <= stops[0][0] <= utc(5, 14, 6)

    def test_the_13_00_reheat_the_call_ended_does_not_skip_the_14_00_run(self, day):
        # The reheat from empty ended by the call at 13:58:50, not at a
        # cut-out: it does not count as a reheat, so 14:00 runs.
        assert any(c.reason == "anchor" and t == utc(5, 14, 0) for t, c in day.starts())

    def test_the_21_00_run_finds_no_flame_in_the_recorded_pipes(self, day):
        # No burn at all in the recording after 20:15 on 4 Dec, so the run has
        # nothing to judge: 10 more minutes, then it stops for no flame at
        # 21:20.  The zone shows the switch-on, so the no-flame retry sends
        # nothing (third review, P2: never a switch-on over one the zone
        # shows).
        starts = [(t, c.reason) for t, c in day.starts() if utc(4, 20, 30) <= t <= utc(4, 22, 0)]
        assert starts == [(utc(4, 21, 0), "anchor")]
        assert any(ts == utc(4, 21, 10) and "so it is not sent again" in line
                   for ts, line in day.log)
        stop = [(t, c.reason) for t, c in day.stops() if utc(4, 21, 0) <= t <= utc(4, 22, 0)]
        assert stop == [(utc(4, 21, 20), "no_flame")]
        failed = [s for s in day.finished if s.stop_reason is Reason.NO_FLAME]
        assert len(failed) == 1 and not failed[0].counts_as_reheat

    def test_no_run_for_the_02_45_or_10_45_windows_when_the_pipes_are_open_loop(self, day):
        assert not [t for t, _ in day.starts()
                    if abs(t - utc(5, 2, 45)) < 3600 or abs(t - utc(5, 10, 45)) < 3600]

    def test_the_controller_is_idle_between_runs(self, day):
        at = dict(day.phases)
        assert at[utc(5, 5, 0)] is Phase.IDLE
        assert at[utc(5, 12, 30)] is Phase.IDLE

    def test_the_recorded_runs_are_summarised(self, day):
        mine = [s for s in day.finished if s.kind in ("early", "anchor")]
        efficient = [s for s in mine if s.stop_reason is Reason.EFFICIENT]
        assert {s.kind for s in efficient} == {"early", "anchor"}
        assert all(s.counts_as_reheat and s.store_estimate_c == 53.0 for s in efficient)
        assert all(s.first_burn_s is not None and s.stored_kwh is not None for s in efficient)


@pytest.fixture(scope="module")
def old_windows():
    cfg = cfg_with(anchors=("18:45", "02:45", "10:45"), full_cycle_weekday=3)
    return Replay(utc(4, 17, 0), utc(5, 12, 30), cfg, outside=False)


@pytest.fixture(scope="module")
def saturday():
    cfg = cfg_with(anchors=("02:45", "10:45", "21:00"), full_cycle_weekday=5)
    return Replay(utc(5, 1, 30), utc(5, 5, 0), cfg, outside=False)


class TestTheOldWindowsAsAnchors:
    """The controller owning the recorded 18:45 / 02:45 / 10:45 starts: the
    judges' stops of section 3.3 through the controller (and its 60-s tick)."""

    def test_18_45_stops_at_the_efficient_point(self, old_windows):
        stop = [(t, c) for t, c in old_windows.stops() if utc(4, 18, 0) < t < utc(4, 20, 0)]
        # Then the room's cut-out at 19:07:41 starts a buffer attempt at
        # 19:13:09 (no reheat gap since 2.28.1; open loop after it).
        assert [c.reason for _, c in stop] == ["efficient", "buffer_failed"]
        assert utc(4, 18, 59) <= stop[0][0] <= utc(4, 19, 3)

    def test_02_45_stops_at_the_efficient_point(self, old_windows):
        stop = [(t, c) for t, c in old_windows.stops() if utc(5, 2, 0) < t < utc(5, 4, 0)]
        assert [c.reason for _, c in stop] == ["efficient"]
        assert utc(5, 3, 0) <= stop[0][0] <= utc(5, 3, 4)

    def test_10_45_the_full_cylinder_stops_as_already_full(self, old_windows):
        stop = [(t, c) for t, c in old_windows.stops() if utc(5, 10, 0) < t < utc(5, 12, 0)]
        assert [c.reason for _, c in stop] == ["already_full"]
        assert utc(5, 10, 48) <= stop[0][0] <= utc(5, 10, 50)

    def test_each_run_is_a_reheat_with_the_stops_store_estimate(self, old_windows):
        done = [s for s in old_windows.finished if s.counts_as_reheat]
        assert {s.stop_reason for s in done} >= {Reason.EFFICIENT, Reason.ALREADY_FULL}
        assert all(s.store_estimate_c in (53.0, 55.0) for s in done
                   if s.stop_reason in (Reason.EFFICIENT, Reason.ALREADY_FULL))

    def test_a_room_cut_out_after_the_efficient_stop_is_no_buffer_attempt(self, old_windows):
        # 02:45's window is full of cut-outs after 03:08, but no room calls
        # then (the window's own cycling): nothing to buffer.
        assert not [t for t, c in old_windows.starts() if c.reason == "buffer"
                    and utc(5, 3, 2) <= t <= utc(5, 4, 30)]


class TestAFullCycleOnTheRecording:
    def test_the_saturday_anchor_is_the_full_cycle(self, saturday):
        (t, command), = saturday.starts()
        assert t == utc(5, 2, 45)
        assert command.timer_s == 7200

    def test_it_runs_through_the_cycling_and_completes_at_the_5_minute_pause(self, saturday):
        (t, command), = saturday.stops()
        assert command.reason == "full_cycle_done"
        # Design 4.4: 03:53:55 for the recorded window (+ the 60-s tick).
        assert utc(5, 3, 53) <= t <= utc(5, 3, 56)

    def test_the_cycle_is_recorded_with_its_basis(self, saturday):
        ctrl = saturday.ctrl
        assert ctrl.last_full_cycle_ts == pytest.approx(utc(5, 3, 54), abs=120)
        assert ctrl.last_full_cycle_basis == "pause"
        assert not ctrl.full_cycle_pending
        summary = saturday.finished[-1]
        assert summary.stop_reason is Reason.FULL_CYCLE_DONE
        assert summary.store_estimate_c == pytest.approx(59.5, abs=1.0)

    def test_the_phase_reads_full_cycle_after_the_first_cut_out(self, saturday):
        at = dict(saturday.phases)
        assert at[utc(5, 2, 50)] in (Phase.CALLING, Phase.HEATING)
        assert at[utc(5, 3, 20)] is Phase.FULL_CYCLE


# ----------------------------------------------------------------------
# The calendar
# ----------------------------------------------------------------------


def reheat_summary(stopped_ts, reason=Reason.EFFICIENT, kind="anchor"):
    return hotwater_judge.RunSummary(
        kind=kind, started_ts=stopped_ts - 600.0, stopped_ts=stopped_ts, stop_reason=reason,
        first_burn_s=300.0, store_estimate_c=53.0, counts_as_reheat=True)


def restored(data, *, now, cfg=CFG, tz=UTC):
    return C.HotWaterController.restore({"version": C.SAVE_VERSION, **data}, cfg, tz, now)


def bench_after_reheat(start, stopped_ts, *, cfg=CFG, tz=UTC, **state):
    """A bench whose controller has a reheat that ended at ``stopped_ts``
    (not after ``start``: a save from the future counts as now)."""
    assert stopped_ts <= start
    ctrl = restored({"last_reheat": reheat_summary(stopped_ts).to_dict()},
                    now=start, cfg=cfg, tz=tz)
    return Bench(start, cfg, tz, controller=ctrl, **state)


class TestTheAnchors:
    def test_the_run_starts_at_the_anchor_tick(self):
        b = Bench(T(8, 5, 0))
        b.run_to(T(8, 6, 59))
        assert b.commands == []
        b.step(60)
        (ts, command), = b.commands
        assert ts == T(8, 7, 0)
        assert command == C.Command("timer_on", 4500, "anchor")
        assert b.c.phase is Phase.CALLING

    def test_next_run_and_the_start_of_its_early_window_are_published(self):
        b = Bench(T(8, 5, 0))
        b.step(60)
        assert b.c.next_run_ts == T(8, 7, 0)
        assert b.c.next_run_early_from_ts == T(8, 6, 0)
        b.run_to(T(8, 7, 0))
        assert b.c.next_run_ts is None          # a run is on
        b.cut_out(60 * 5)
        b.run_to(T(8, 8, 0))
        assert b.c.next_run_ts == T(8, 14, 0)

    def test_a_cut_out_before_the_early_window_is_no_early_start(self):
        # At most a buffer attempt (anywhere in the day, section 4.2).
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 5, 50))
        b.cut_out(60)
        assert b.reasons == ["buffer"]
        b.run_to(T(8, 7, 0))
        assert "07:00 anchor" not in b.text().split("buffer")[0]

    def test_a_room_cut_out_in_the_early_window_starts_the_run_early(self):
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 19))
        b.cut_out(60)
        (ts, command), = b.commands
        assert ts == T(8, 6, 20)
        assert command.reason == "early"
        assert "started early at a room's cut-out" in b.text()
        # The anchor is served: no second run at 07:00 (this one finds no flame
        # in the bench and is retried and given up by itself).
        b.run_to(T(8, 7, 5))
        assert "anchor" not in b.reasons
        assert b.reasons[0] == "early"

    def test_no_zone_calling_is_no_room_cut_out(self):
        b = Bench(T(8, 5, 0))
        b.run_to(T(8, 6, 19))
        b.cut_out(60)
        assert b.commands == []
        b.run_to(T(8, 7, 0))
        assert b.reasons == ["anchor"]

    def test_a_room_that_just_stopped_its_own_heat_is_not_a_cut_out(self):
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 19))
        b.cut_out(60, room_stopped=b.now + 60 - 120)       # 2 min ago
        assert b.commands == []
        b.cut_out(600, room_stopped=b.now - 600 - 200)     # 3 min 20 s before it
        assert b.reasons == ["early"]

    def test_a_cut_out_while_tado_shows_heat_is_not_ours(self):
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 19))
        b.cut_out(60, shown=True)
        assert b.commands == []

    def test_a_room_burn_firing_for_two_minutes_in_the_last_15_is_joined(self):
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 44))
        b.step(60, lit=True, flame_on=b.now - 60, firing=119.0)
        assert b.commands == []                                # not yet 2 min
        b.step(60, lit=True, firing=120.0)
        (ts, command), = b.commands
        assert (ts, command.reason) == (T(8, 6, 46), "join")
        assert b.c.phase is Phase.HEATING or b.c.phase is Phase.CALLING

    def test_a_room_burn_earlier_than_15_minutes_before_is_not_joined(self):
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 40))
        b.step(60, lit=True, flame_on=b.now - 600, firing=600.0)
        assert b.commands == []

    def test_a_joined_run_takes_the_burn_under_way_as_its_first(self):
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 46))
        b.step(60, lit=True, flame_on=T(8, 6, 44, 0), firing=180.0, flow=60.0, ret=45.0)
        assert b.reasons == ["join"]
        b.step(60, lit=True, flow=60.0, ret=45.0)
        assert b.c.phase is Phase.HEATING
        assert b.c.run.first_burn_s is not None

    def test_the_early_window_is_not_used_by_a_buffer_less_config(self):
        cfg = cfg_with(early_window_s=0.0)
        b = Bench(T(8, 5, 0), cfg, zones=frozenset({"living"}))
        b.run_to(T(8, 6, 19))
        b.cut_out(60, episodes={"living": 1})
        # Not in the window; it is a buffer attempt (the anchor still comes).
        assert b.reasons == ["buffer"]

    def test_a_skip_when_a_reheat_ended_in_the_90_minutes_before_the_anchor(self):
        b = bench_after_reheat(T(8, 5, 50), T(8, 5, 45))
        b.run_to(T(8, 7, 5))
        assert b.commands == []
        assert "07:00 run skipped: the reheat that ended at 05:45 covers it" in b.text()
        assert b.c.next_run_ts == T(8, 14, 0)

    def test_a_reheat_100_minutes_before_the_anchor_does_not_skip_it(self):
        b = bench_after_reheat(T(8, 5, 30), T(8, 5, 20))
        b.run_to(T(8, 7, 0))
        assert b.reasons == ["anchor"]

    def test_a_reheat_20_minutes_before_the_anchor_covers_it(self):
        b = bench_after_reheat(T(8, 6, 45), T(8, 6, 40))
        b.run_to(T(8, 7, 5))
        assert b.commands == []
        assert "covers it" in b.text()

    def test_the_gap_keeps_early_runs_out(self):
        # Last reheat 05:00; the anchor at 07:00 is 120 min later (not covered),
        # a cut-out at 06:20 is only 80 min after it.  (Buffer runs off: a
        # buffer attempt asks for no gap since 2.28.1, next test.)
        b = bench_after_reheat(T(8, 5, 10), T(8, 5, 0), cfg=cfg_with(buffer_enabled=False),
                               zones=frozenset({"living"}))
        b.run_to(T(8, 6, 19))
        b.cut_out(60)                                   # 80 min after the reheat
        assert b.commands == []
        b.run_to(T(8, 6, 29))
        b.cut_out(60)                                   # exactly 90 min on
        assert b.reasons == ["early"]

    def test_inside_the_gap_a_room_cut_out_is_a_buffer_attempt_not_the_early_run(self):
        # 2.28.0 refused both here (the 90-minute gap); 2.28.1 makes the
        # buffer attempt and leaves the anchor for its own time.
        b = bench_after_reheat(T(8, 5, 10), T(8, 5, 0), zones=frozenset({"living"}),
                               episodes={"living": 1})
        b.run_to(T(8, 6, 19))
        b.cut_out(60)                                   # 80 min after the reheat
        assert b.reasons == ["buffer"]
        assert b.c._anchor_ts == T(8, 7, 0)             # not served by it
        assert "07:00 anchor" not in b.text()

    def test_a_cut_out_91_minutes_after_a_reheat_starts_the_early_run(self):
        b = bench_after_reheat(T(8, 5, 10), T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 30))
        b.cut_out(60)
        assert b.reasons == ["early"]

    def test_the_button_ignores_the_gap_and_the_skip(self):
        b = bench_after_reheat(T(8, 6, 0), T(8, 5, 55))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.command == C.Command("timer_on", 4500, "manual")

    def test_a_late_anchor_the_gap_blocks_is_skipped_with_its_line(self):
        # The anchor was served late by Home Assistant's restart, and a manual
        # run ended at 07:10, after it: not covered, but under 90 min ago.
        ctrl = restored({"saved_ts": T(8, 6, 55), "anchor_ts": T(8, 7, 0), "anchor_index": 0,
                         "last_reheat": reheat_summary(T(8, 7, 10), kind="manual").to_dict()},
                        now=T(8, 7, 12))
        b = Bench(T(8, 7, 11), controller=ctrl)
        b.step(60)
        assert b.commands == []
        assert "07:00 run skipped: a reheat ended at 07:10, under 90 min ago" in b.text()

    def test_a_missed_anchor_within_half_an_hour_is_started_late(self):
        ctrl = restored({"saved_ts": T(8, 6, 55), "anchor_ts": T(8, 7, 0), "anchor_index": 0},
                        now=T(8, 7, 20))
        b = Bench(T(8, 7, 19), controller=ctrl)
        b.step(60)
        assert b.reasons == ["anchor"]
        assert b.commands[0][0] == T(8, 7, 20)

    def test_a_missed_anchor_beyond_half_an_hour_is_missed(self):
        ctrl = restored({"saved_ts": T(8, 6, 55), "anchor_ts": T(8, 7, 0), "anchor_index": 0},
                        now=T(8, 7, 40))
        b = Bench(T(8, 7, 39), controller=ctrl)
        b.step(60)
        assert b.commands == []
        assert "07:00 run at 07:00 missed" in b.text()
        assert b.c.next_run_ts == T(8, 14, 0)

    def test_a_missed_sunday_anchor_leaves_the_full_cycle_pending(self):
        ctrl = restored({"saved_ts": T(6, 6, 55), "anchor_ts": T(6, 7, 0), "anchor_index": 0},
                        now=T(6, 9, 0))
        b = Bench(T(6, 8, 59), controller=ctrl)
        b.step(60)
        assert b.c.full_cycle_pending
        assert "The full cycle did not run" in b.text()

    def test_the_second_and_third_anchors_follow(self):
        b = Bench(T(8, 13, 0))
        b.run_to(T(8, 14, 0))
        assert b.reasons == ["anchor"]
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)
        assert b.actions == ["timer_on", "auto"]
        b.run_to(T(8, 21, 0))
        assert b.actions == ["timer_on", "auto", "timer_on"]
        assert b.commands[-1][0] == T(8, 21, 0)

    def test_a_fresh_controller_at_the_anchor_does_not_run_a_passed_one(self):
        b = Bench(T(8, 7, 10))
        b.run_to(T(8, 7, 30))
        assert b.commands == []
        assert b.c.next_run_ts == T(8, 14, 0)


def anchors_seen(b, until):
    """The times of the anchor runs over a day: each run is given a flame and a
    cut-out so it ends before the next anchor."""
    seen = []
    while b.now < until:
        b.step(60)
        command = b.decision.command
        if command is not None and command.reason == "anchor":
            seen.append(b.now)
            b.burn(60, flow=60.0, ret=45.0)
            b.cut_out(600)
    return seen


class TestTheCalendarAcrossTheClockChanges:
    def test_the_anchor_is_its_local_time_on_the_spring_forward_day(self):
        # 28 Mar 2027: the clocks go forward at 01:00 UTC; 07:00 is 06:00 UTC.
        start = T(28, 3, 0, month=3, year=2027)
        b = Bench(start, tz=LONDON)
        b.run_to(T(28, 5, 59, month=3, year=2027))
        assert b.commands == []
        b.step(60)
        assert b.commands[0][0] == T(28, 6, 0, month=3, year=2027)

    def test_the_anchor_is_its_local_time_on_the_autumn_day(self):
        # 25 Oct 2026: the clocks go back at 01:00 UTC; 07:00 is 07:00 UTC.
        b = Bench(T(25, 5, 0, month=10), tz=LONDON)
        b.run_to(T(25, 6, 59, month=10))
        assert b.commands == []
        b.run_to(T(25, 7, 0, month=10))
        assert b.commands[0][0] == T(25, 7, 0, month=10)

    def test_the_early_window_is_an_hour_of_real_time_on_a_dst_day(self):
        b = Bench(T(28, 3, 0, month=3, year=2027), tz=LONDON, zones=frozenset({"living"}))
        b.run_to(T(28, 5, 0, month=3, year=2027))
        b.cut_out(60)                                  # 05:01 UTC (06:01 local): 59 min before it
        assert b.reasons == ["early"]

    def test_a_cut_out_69_minutes_before_the_anchor_on_a_dst_day_is_no_early_start(self):
        b = Bench(T(28, 3, 0, month=3, year=2027), tz=LONDON, zones=frozenset({"living"}))
        b.run_to(T(28, 4, 50, month=3, year=2027))
        b.cut_out(60)                                  # 04:51 UTC: 69 min before 06:00 UTC
        assert b.reasons == ["buffer"]

    def test_a_23_hour_day_has_its_three_anchors(self):
        b = Bench(T(28, 0, 30, month=3, year=2027), tz=LONDON)
        seen = anchors_seen(b, T(29, 0, 0, month=3, year=2027))
        assert seen == [T(28, 6, 0, month=3, year=2027), T(28, 13, 0, month=3, year=2027),
                        T(28, 20, 0, month=3, year=2027)]

    def test_a_25_hour_day_has_its_three_anchors(self):
        b = Bench(T(25, 0, 30, month=10), tz=LONDON)
        seen = anchors_seen(b, T(26, 0, 0, month=10))
        assert seen == [T(25, 7, 0, month=10), T(25, 14, 0, month=10), T(25, 21, 0, month=10)]


# ----------------------------------------------------------------------
# A run: what the judges stop and what the controller does about it
# ----------------------------------------------------------------------


class TestARun:
    def test_the_phases_follow_the_run(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        assert b.c.phase is Phase.CALLING
        b.burn(60, flow=60.0, ret=45.0)
        assert b.c.phase is Phase.HEATING
        assert b.c.run.kind == "anchor" and b.c.run.stopped_ts is None
        b.cut_out(600)
        assert b.actions == ["timer_on", "auto"]
        assert b.c.phase is Phase.IDLE and b.c.run is None

    def test_the_first_cut_out_stops_a_heavy_run(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 41), flow=62.0, ret=47.0)         # a 40-min first burn
        assert b.actions == ["timer_on"]                   # no efficient stop once heavy
        b.cut_out(60, burn_s=2460.0)
        assert b.reasons == ["anchor", "cut_out"]
        summary = b.finished[-1]
        assert summary.heavy and summary.stop_reason is Reason.CUT_OUT
        assert summary.counts_as_reheat and summary.store_estimate_c == 54.0
        assert summary.stored_kwh[1] == pytest.approx(4.2, abs=0.1)

    def test_the_efficient_point_stops_a_light_run(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60)                                          # flame at 07:01
        b.run_to(T(8, 7, 2), flow=66.0, ret=59.0)           # 60 s in: inside the 90 s
        assert b.actions == ["timer_on"]
        b.step(60, flow=66.0, ret=59.0)                     # 07:03, 2 min in: hold starts
        b.step(60, flow=66.0, ret=59.0)                     # 07:04, held 60 s
        assert b.reasons == ["anchor", "efficient"]
        assert b.finished[-1].store_estimate_c == 53.0

    def test_a_full_cylinder_stops_as_already_full(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60)
        b.run_to(T(8, 7, 2), flow=60.0, ret=45.0)
        b.step(60, flow=66.0, ret=60.0, slope=3.0)
        assert b.reasons == ["anchor", "already_full"]
        assert b.finished[-1].store_estimate_c == 55.0

    def test_a_call_that_ended_by_itself_stops_the_run(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.step(300, events=[out(b.now + 300, fast=False), ended(b.now + 300, "call")],
               lit=False)
        assert b.reasons == ["anchor", "call_ended"]
        assert not b.finished[-1].counts_as_reheat

    def test_75_minutes_is_the_cap(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(T(8, 8, 14), flow=62.0, ret=47.0)
        assert b.actions == ["timer_on"]
        b.step(60, flow=62.0, ret=47.0)
        assert b.reasons == ["anchor", "cap"]
        assert b.finished[-1].counts_as_reheat

    def test_the_fill_gauge_reads_the_return_in_the_first_burn_only(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        assert b.c.fill_gauge_pct(b.view()) is None         # no flame yet
        b.burn(60, flow=60.0, ret=48.5)
        assert b.c.fill_gauge_pct(b.view()) == 50
        for ret, pct in ((35.0, 0), (62.0, 100), (80.0, 100), (20.0, 0)):
            b.ret = ret
            assert b.c.fill_gauge_pct(b.view()) == pct
        b.stale = True
        assert b.c.fill_gauge_pct(b.view()) is None
        b.stale = False
        b.ret = 48.5
        b.cut_out(60)
        assert b.c.fill_gauge_pct(b.view()) is None         # no run, no burn

    def test_the_run_summary_is_live_while_it_runs(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.step(120, flow=60.0, ret=45.0)
        assert b.c.run.first_burn_s == pytest.approx(120.0)
        assert b.c.run.started_ts == T(8, 7, 0)


# ----------------------------------------------------------------------
# Buffer attempts
# ----------------------------------------------------------------------


def buffer_bench(start=T(8, 9, 0), **state):
    state.setdefault("zones", frozenset({"living"}))
    state.setdefault("episodes", {"living": 1})
    b = Bench(start, **state)
    b.step(60)
    return b


class TestBufferAttempts:
    def test_a_room_cut_out_starts_an_attempt_that_is_being_judged(self):
        b = buffer_bench()
        b.cut_out(60)
        (ts, command), = b.commands
        assert command == C.Command("timer_on", 4500, "buffer")
        assert b.c.phase is Phase.BUFFER_TRIAL
        assert b.c.buffer_attempts_today == [(ts, "pending")]
        assert "buffer attempt at a room's cut-out" in b.text()

    def test_it_needs_a_room_calling(self):
        b = buffer_bench(zones=frozenset())
        b.cut_out(60)
        assert b.commands == []

    def test_it_needs_a_cut_out(self):
        b = buffer_bench()
        b.cut_out(60, fast=False)
        assert b.commands == []

    def test_a_room_that_went_from_heat_to_coast_in_the_last_3_minutes_is_not_a_trigger(self):
        b = buffer_bench()
        b.cut_out(60, room_stopped=b.now + 60 - 179)
        assert b.commands == []
        b.cut_out(120, room_stopped=b.now + 120 - 181)
        assert b.reasons == ["buffer"]

    def test_it_is_not_made_while_tado_shows_hot_water(self):
        b = buffer_bench(shown=True)
        b.cut_out(60)
        assert [c.reason for _, c in b.commands] == []

    def test_it_can_be_switched_off(self):
        b = buffer_bench()
        b.c.cfg = cfg_with(buffer_enabled=False)
        b.cut_out(60)
        assert b.commands == []

    def test_a_flame_for_6_minutes_is_a_success_that_carries_on_as_a_run(self):
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)                                # the relight
        b.run_to(b.now + 300, ret=60.0)
        assert b.c.phase is Phase.BUFFER_TRIAL
        b.step(60, ret=60.0)                                # 6 min on
        assert b.c.phase is Phase.HEATING
        assert b.c.buffer_attempts_today[-1][1] == "success"
        assert b.lines_with("Buffer attempt helped: 6 min without a cut-out; carries on")
        assert b.c.run.kind == "buffer" and b.actions == ["timer_on"]

    def test_a_return_4_degrees_under_the_relight_return_is_an_early_success(self):
        b = buffer_bench()
        b.burn(60, ret=60.0)                                # the room's own restart: 60 °C
        b.cut_out(180)
        b.cut_out(120)                                      # the trigger (a second cut-out)
        assert b.reasons == ["buffer"]
        b.burn(60, ret=60.0)                                # relight
        b.step(120, ret=57.0)
        assert b.c.phase is Phase.BUFFER_TRIAL
        b.step(60, ret=55.5)                                # 3 min on, 4.5 °C lower
        assert b.c.phase is Phase.HEATING
        assert "return 56 against 60.0 before" in b.text()

    def test_a_cut_out_within_6_minutes_is_a_failure_that_counts_as_a_reheat(self):
        b = buffer_bench()
        b.cut_out(60)
        started = b.now
        b.burn(60, ret=60.0)
        b.cut_out(180)
        assert b.reasons == ["buffer", "buffer_failed"]
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.BUFFER_FAILED and summary.counts_as_reheat
        assert b.c.last_reheat is summary
        assert b.c.buffer_attempts_today[-1] == (started, "failed")
        assert b.c.buffer_lockout_until == pytest.approx(b.now + 1800.0)
        assert "no buffer attempt for 30 min" in b.text()

    def test_no_relight_in_8_minutes_ends_it_with_no_lockout_and_no_reheat(self):
        b = buffer_bench()
        b.cut_out(60)
        started = b.now
        b.run_to(started + 480)
        assert b.reasons == ["buffer", "buffer_no_relight"]
        assert b.now == started + 480
        assert b.c.buffer_lockout_until is None
        assert b.c.last_reheat is None
        assert not b.finished[-1].counts_as_reheat
        assert b.c.buffer_attempts_today[-1][1] == "no_relight"

    def test_the_lockout_is_30_minutes_after_a_failure(self):
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.cut_out(180)
        failed = b.now
        # A new episode at once: still locked out.
        b.run_to(failed + 20 * 60)
        b.cut_out(60, episodes={"living": 2})
        assert b.reasons == ["buffer", "buffer_failed"]
        # 31 minutes on, a new episode: allowed (the failed attempt counts as a
        # reheat for the anchors, not for the next attempt).
        b.run_to(failed + 31 * 60)
        b.cut_out(60, episodes={"living": 3})
        assert b.reasons == ["buffer", "buffer_failed", "buffer"]

    def test_one_attempt_per_heat_up_episode(self):
        b = buffer_bench()
        b.cut_out(60)
        b.run_to(b.now + 480)                               # no relight: no lockout
        assert b.reasons == ["buffer", "buffer_no_relight"]
        b.cut_out(600)
        assert b.reasons == ["buffer", "buffer_no_relight"]    # the same episode
        b.cut_out(60, episodes={"living": 2})
        assert b.reasons[-1] == "buffer" and len(b.reasons) == 3

    def test_a_counter_that_goes_back_is_a_new_episode(self):
        b = buffer_bench(episodes={"living": 5})
        b.cut_out(60)
        b.run_to(b.now + 480)
        b.cut_out(600, episodes={"living": 0})              # the manager restarted
        assert b.reasons.count("buffer") == 2

    def test_two_hours_of_cycling_make_one_attempt(self):
        b = buffer_bench()
        for _ in range(20):                                 # a burn of 3 min, 3 min off
            b.burn(0, ret=60.0)
            b.run_to(b.now + 120)
            b.cut_out(60)
            b.run_to(b.now + 180)
        assert b.reasons.count("buffer") == 1
        assert b.now < T(8, 14, 0) - 3600

    def test_a_failed_attempt_blocks_the_anchor_it_covers(self):
        b = buffer_bench(start=T(8, 19, 0))
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.cut_out(180)                                      # fails at about 19:05
        b.run_to(T(8, 21, 1))
        assert b.reasons == ["buffer", "buffer_failed", "anchor"]   # 21:00 is 115 min on
        b2 = buffer_bench(start=T(8, 19, 30))
        b2.cut_out(60)
        b2.burn(60, ret=60.0)
        b2.cut_out(180)                                     # fails at about 19:36
        b2.run_to(T(8, 21, 5))
        assert b2.reasons == ["buffer", "buffer_failed"]    # 21:00 covered
        assert "covers it" in b2.text()

    def test_the_efficient_point_does_not_stop_a_buffer_run_the_rooms_call_does(self):
        # 2.28.0 stopped this at the efficient point, 5 min in; a buffer run
        # reads no S1 or S2 since 2.28.1 and lasts while a room calls.
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.step(120, ret=60.0)
        b.run_to(b.now + 600, flow=66.0, ret=59.0)        # S2's picture for 10 min
        assert b.reasons == ["buffer"]
        assert b.c.buffer_attempts_today[-1][1] == "success"
        assert b.c.phase is Phase.HEATING
        assert "buffer run: on until no room calls" in b.c.phase_reason
        b.step(60, zones=frozenset())                     # the room's valve shuts
        b.run_to(b.now + 180)
        assert b.reasons == ["buffer"]                    # the hold (240 s) runs
        b.step(60)
        assert b.reasons == ["buffer", "room_call_ended"]
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.ROOM_CALL_ENDED and not summary.counts_as_reheat
        assert b.c.last_reheat is None and b.c.buffer_lockout_until is None
        assert "Hot water run ends: no room has called for heat for 4 min" in b.text()

    def test_a_cut_out_after_the_buffer_helped_ends_it_with_the_lockout(self):
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)                   # helped at 6 min
        assert b.c.buffer_attempts_today[-1][1] == "success"
        b.cut_out(60)                                     # the cylinder takes no more
        assert b.reasons == ["buffer", "cut_out"]
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.CUT_OUT and summary.counts_as_reheat
        assert b.c.buffer_attempts_today[-1][1] == "success"
        assert b.c.buffer_lockout_until == pytest.approx(b.now + 1800.0)
        assert ("Buffer run: a cut-out with hot water on, the cylinder takes no more; "
                "no buffer attempt for 30 min") in b.text()
        assert "Hot water run ends: a cut-out with hot water on" in b.text()

    def test_the_attempts_of_a_day_are_cleared_at_midnight(self):
        b = buffer_bench(start=T(8, 22, 0))
        b.cut_out(60)
        b.run_to(b.now + 480)
        assert len(b.c.buffer_attempts_today) == 1
        b.run_to(T(9, 0, 5))
        assert b.c.buffer_attempts_today == []

    def test_the_pre_attempt_return_comes_from_the_last_relight_of_a_room(self):
        b = buffer_bench(zones=frozenset())                  # no room calling: no attempt
        b.burn(60, ret=59.4)
        b.cut_out(120)
        b.burn(300, ret=60.1)
        b.cut_out(120, zones=frozenset({"living"}))
        assert b.reasons == ["buffer"]
        assert b.c.to_dict()["run"]["buffer"]["pre_return_c"] == pytest.approx(60.1)


# ----------------------------------------------------------------------
# The weekly full cycle
# ----------------------------------------------------------------------

SUNDAY = 6          # 6 Dec 2026


def sunday_bench(**state):
    b = Bench(T(SUNDAY, 5, 0), **state)
    b.run_to(T(SUNDAY, 7, 0))
    return b


class TestTheFullCycle:
    def test_it_is_due_on_sunday_at_the_first_anchor(self):
        b = sunday_bench()
        assert b.commands[0][1] == C.Command("timer_on", 7200, "anchor")
        assert "full cycle started" in b.text()

    def test_other_anchors_and_days_are_everyday_runs(self):
        b = Bench(T(SUNDAY, 13, 0))
        b.run_to(T(SUNDAY, 14, 0))
        assert b.commands[0][1].timer_s == 4500
        b = Bench(T(7, 5, 0))                                   # Monday
        b.run_to(T(7, 7, 0))
        assert b.commands[0][1].timer_s == 4500

    def test_the_interval_must_have_passed(self):
        ctrl = restored({"last_full_cycle_ts": T(3, 8, 0)}, now=T(SUNDAY, 5, 0))
        b = Bench(T(SUNDAY, 5, 0), controller=ctrl)
        b.run_to(T(SUNDAY, 7, 0))
        assert b.commands[0][1].timer_s == 4500
        ctrl = restored({"last_full_cycle_ts": T(29, 8, 0, month=11)}, now=T(SUNDAY, 5, 0))
        b = Bench(T(SUNDAY, 5, 0), controller=ctrl)
        b.run_to(T(SUNDAY, 7, 0))
        assert b.commands[0][1].timer_s == 7200

    def test_the_first_flame_the_first_cut_out_and_the_phases(self):
        b = sunday_bench()
        b.burn(60, flow=60.0, ret=45.0)
        assert b.c.phase is Phase.HEATING
        b.cut_out(19 * 60, burn_s=1140.0)
        assert b.actions == ["timer_on"]                        # the cut-out does not stop it
        assert b.c.phase is Phase.FULL_CYCLE

    def test_a_hot_water_only_pause_of_5_minutes_completes_it_at_the_next_cut_out(self):
        b = sunday_bench()
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        b.burn(400, pause_s=400.0, flow=62.0, ret=50.0)
        assert b.actions == ["timer_on"]
        b.cut_out(180)
        assert b.reasons == ["anchor", "full_cycle_done"]
        assert b.c.last_full_cycle_ts == b.now
        assert b.c.last_full_cycle_basis == "pause"
        assert not b.c.full_cycle_pending
        assert b.finished[-1].store_estimate_c == 59.5
        assert "Full cycle complete: the store is at about 60 °C" in b.text()

    def test_a_pause_with_a_room_calling_is_not_the_pause(self):
        b = sunday_bench()
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        b.step(60, zones=frozenset({"living"}))
        b.burn(400, pause_s=400.0, flow=62.0, ret=50.0)
        b.cut_out(180)
        assert b.actions == ["timer_on"]

    def test_60_minutes_after_the_first_cut_out_it_counts_as_complete(self):
        b = sunday_bench()
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        first = b.now
        b.run_to(first + 3540)
        assert b.actions == ["timer_on"]
        b.step(60)
        assert b.reasons == ["anchor", "full_cycle_cap"]
        assert b.c.last_full_cycle_basis == "cap"
        assert b.finished[-1].store_estimate_c == 59.0

    def test_off_mid_cycle_leaves_it_pending_and_the_next_run_is_the_cycle(self):
        b = sunday_bench()
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        b.step(60, mode="off")
        assert b.reasons == ["anchor", "mode_off"]
        assert b.c.full_cycle_pending
        assert b.c.last_full_cycle_ts is None
        b.step(60, mode="auto")
        b.run_to(T(SUNDAY, 14, 0))
        assert b.commands[-1][1] == C.Command("timer_on", 7200, "anchor")

    def test_a_cycle_that_did_not_start_stays_pending_and_the_next_anchor_is_it(self):
        ctrl = restored({"last_reheat": reheat_summary(T(SUNDAY, 6, 0)).to_dict()},
                        now=T(SUNDAY, 6, 10))
        b = Bench(T(SUNDAY, 6, 10), controller=ctrl)
        b.run_to(T(SUNDAY, 7, 5))
        assert b.commands == [] and b.c.full_cycle_pending
        assert "The full cycle did not run" in b.text()
        b.run_to(T(SUNDAY, 14, 0))
        assert b.commands[0][1] == C.Command("timer_on", 7200, "anchor")

    def test_a_pending_cycle_is_not_taken_by_a_buffer_attempt(self):
        # 2.28.0 made this buffer attempt the full cycle (7200 s).  A buffer
        # run ends with the room's call, so it is never the cycle (2.28.1):
        # the cycle stays pending for the next run of another kind.
        ctrl = restored({"full_cycle_pending": True}, now=T(8, 9, 0))
        b = Bench(T(8, 9, 0), controller=ctrl, zones=frozenset({"living"}),
                  episodes={"living": 1})
        b.step(60)
        b.cut_out(60)
        assert b.commands[0][1] == C.Command("timer_on", 4500, "buffer")
        assert b.c._run.full_cycle is False and b.c._run.judge.full_cycle is False
        assert "Hot water run started" in b.text() and "full cycle started" not in b.text()
        b.burn(60, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)
        b.cut_out(60)                                     # ends at a cut-out
        assert b.reasons == ["buffer", "cut_out"]
        assert b.c.full_cycle_pending and b.c.last_full_cycle_ts is None
        assert "The full cycle did not finish" not in b.text()
        b.run_to(T(8, 14, 0), zones=frozenset())
        assert b.commands[-1][1] == C.Command("timer_on", 7200, "anchor")

    def test_a_cycle_overdue_by_the_interval_and_two_days_becomes_the_next_run(self):
        ctrl = restored({"last_full_cycle_ts": T(29, 8, 0, month=11)}, now=T(8, 5, 0))
        b = Bench(T(8, 5, 0), controller=ctrl)                  # a Tuesday, 9 days on
        b.run_to(T(8, 7, 0))
        assert b.commands[0][1].timer_s == 7200
        assert "full_cycle_overdue" in b.c.warnings

    def test_a_cycle_8_days_old_is_not_yet_overdue(self):
        ctrl = restored({"last_full_cycle_ts": T(30, 8, 0, month=11)}, now=T(8, 5, 0))
        b = Bench(T(8, 5, 0), controller=ctrl)
        b.run_to(T(8, 7, 0))
        assert b.commands[0][1].timer_s == 4500
        assert "full_cycle_overdue" not in b.c.warnings

    def test_an_early_start_on_the_cycles_day_is_the_cycle(self):
        b = Bench(T(SUNDAY, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(SUNDAY, 6, 29))
        b.cut_out(60)
        assert b.commands[0][1] == C.Command("timer_on", 7200, "early")

    def test_the_button_asks_for_the_cycle_by_name(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now, full_cycle=True)
        assert decision.command == C.Command("timer_on", 7200, "manual")
        b2 = Bench(T(8, 9, 0))
        b2.step(60)
        assert b2.c.request(Kind.FULL_CYCLE, b2.now).command.timer_s == 7200

    def test_a_timer_ending_a_cycle_without_a_cut_out_is_complete_when_it_burned(self):
        # 2.28.9 (owner, 12 Dec 2026): two hours with the boiler burning
        # throughout are a full cycle, cut-out or not (until then: pending).
        b = sunday_bench()
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(T(SUNDAY, 9, 0), flow=62.0, ret=47.0)          # 120 min: the timer
        assert b.reasons[-1] == "full_cycle_cap"
        assert not b.c.full_cycle_pending and b.c.last_full_cycle_ts == b.now
        assert b.c.last_full_cycle_basis == C.BASIS_LIMIT

    def test_a_timer_ending_a_cycle_whose_flame_dropped_out_is_not_complete(self):
        b = sunday_bench()
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(b.now + 1800, flow=62.0, ret=47.0)
        b.step(0, events=[out(b.now, fast=False, burn_s=1800.0)], lit=False)
        b.run_to(T(SUNDAY, 9, 0), flow=50.0, ret=48.0)
        assert b.reasons[-1] == "cap"
        assert b.c.full_cycle_pending and b.c.last_full_cycle_ts is None


# ----------------------------------------------------------------------
# The timed mode: the pipe sensors are stale
# ----------------------------------------------------------------------


class TestTheTimedMode:
    def test_5_minutes_of_stale_sensors_make_it_timed(self):
        b = Bench(T(8, 9, 0))
        b.run_to(T(8, 9, 4), stale=True)
        assert b.c.phase is Phase.IDLE and "sensors_stale" not in b.c.warnings
        b.run_to(T(8, 9, 6))
        assert b.c.phase is Phase.TIMED
        assert "sensors_stale" in b.c.warnings
        assert "the pipe sensors are stale" in b.text()

    def test_a_dropped_report_does_not(self):
        b = Bench(T(8, 9, 0))
        b.run_to(T(8, 9, 3), stale=True)
        b.run_to(T(8, 9, 10), stale=False)
        assert b.c.phase is Phase.IDLE and b.lines_with("stale") == []

    def test_the_sensors_coming_back_ends_it(self):
        b = Bench(T(8, 9, 0))
        b.run_to(T(8, 9, 7), stale=True)
        b.step(60, stale=False)
        assert b.c.phase is Phase.IDLE
        assert "the pipe sensors report again" in b.text()
        assert "sensors_stale" not in b.c.warnings

    def test_an_anchor_in_timed_mode_is_a_45_minute_run_ended_by_the_clock(self):
        b = Bench(T(8, 6, 0), stale=True)
        b.run_to(T(8, 7, 0))
        assert b.commands[0][1] == C.Command("timer_on", 2700, "timed")
        assert b.c.phase is Phase.TIMED
        b.run_to(T(8, 7, 44))
        assert b.actions == ["timer_on"]
        b.step(60)
        assert b.reasons == ["timed", "timed_done"]
        assert b.finished[-1].counts_as_reheat and b.finished[-1].kind == "timed"
        assert b.c.phase is Phase.TIMED                         # still stale, idle

    def test_a_timed_run_does_not_wait_for_the_next_anchor_to_skip_what_covers_it(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 6, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 6, 0)}, now=T(8, 6, 10))
        b = Bench(T(8, 6, 10), controller=ctrl, stale=True)
        b.run_to(T(8, 7, 5))
        assert b.commands == []

    def test_the_sundays_timed_cycle_is_100_minutes_and_counts(self):
        b = Bench(T(SUNDAY, 6, 0), stale=True)
        b.run_to(T(SUNDAY, 7, 0))
        assert b.commands[0][1] == C.Command("timer_on", 6000, "timed")
        b.run_to(T(SUNDAY, 8, 40))
        assert b.reasons == ["timed", "timed_done"]
        assert b.c.last_full_cycle_basis == "timed"
        assert b.c.last_full_cycle_ts == b.now
        assert not b.c.full_cycle_pending

    def test_a_run_under_way_carries_on_to_its_timer(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(T(8, 7, 20), flow=62.0, ret=47.0)
        b.run_to(T(8, 7, 30), stale=True)
        b.run_to(T(8, 7, 36))
        assert b.c.phase is Phase.TIMED and b.actions == ["timer_on"]
        b.run_to(T(8, 7, 44))
        assert b.actions == ["timer_on"]
        b.step(60)
        assert b.reasons == ["anchor", "timed_done"]            # 45 min after the start
        assert "carries on on its timer" in b.text()

    def test_a_run_already_older_than_the_timer_ends_when_it_goes_timed(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(T(8, 7, 55), flow=62.0, ret=47.0)
        b.run_to(T(8, 8, 1), stale=True)
        b.run_to(T(8, 8, 7))
        assert b.reasons == ["anchor", "timed_done"]

    def test_the_sensors_back_before_the_timer_end_the_judges_rule_again(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(T(8, 7, 20), flow=62.0, ret=47.0)
        b.run_to(T(8, 7, 30), stale=True)
        b.run_to(T(8, 7, 36))
        b.step(60, stale=False, flow=62.0, ret=47.0)
        assert b.c.phase is Phase.HEATING
        b.run_to(T(8, 7, 50), flow=62.0, ret=47.0)
        assert b.actions == ["timer_on"]                        # past 45 min, still on

    def test_no_early_start_join_or_buffer_in_timed_mode(self):
        b = Bench(T(8, 5, 0), stale=True, zones=frozenset({"living"}), episodes={"living": 1})
        b.run_to(T(8, 6, 20))
        b.cut_out(60)
        b.step(60, lit=True, flame_on=b.now - 300, firing=300.0)
        assert b.commands == []


# ----------------------------------------------------------------------
# Away, arrival, vacation and off
# ----------------------------------------------------------------------


class TestAway:
    def test_all_three_runs_go_on_while_nobody_is_home(self):
        b = Bench(T(8, 6, 0), home=False)
        b.run_to(T(8, 7, 0))
        assert b.reasons == ["anchor"]

    def test_reduced_runs_one_every_12_hours(self):
        cfg = cfg_with(away_runs="reduced")
        ctrl = restored({"last_reheat": reheat_summary(T(8, 2, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 2, 0)}, now=T(8, 5, 0), cfg=cfg)
        b = Bench(T(8, 5, 0), cfg, controller=ctrl, home=False)
        b.run_to(T(8, 7, 5))
        assert b.commands == []                                 # 5 h on: not yet
        assert "nobody is home" in b.text()
        b.run_to(T(8, 14, 1))
        assert b.reasons == ["anchor"]                          # 12 h passed

    def test_reduced_makes_no_buffer_attempts(self):
        cfg = cfg_with(away_runs="reduced")
        b = Bench(T(8, 9, 0), cfg, home=False, zones=frozenset({"living"}),
                  episodes={"living": 1})
        b.step(60)
        b.cut_out(60)
        assert b.commands == []

    def test_a_cycle_the_away_runs_skipped_stays_pending(self):
        cfg = cfg_with(away_runs="reduced")
        ctrl = restored({"last_reheat": reheat_summary(T(SUNDAY, 2, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(SUNDAY, 2, 0)}, now=T(SUNDAY, 5, 0),
                        cfg=cfg)
        b = Bench(T(SUNDAY, 5, 0), cfg, controller=ctrl, home=False)
        b.run_to(T(SUNDAY, 7, 5))
        assert b.c.full_cycle_pending


class TestTheArrivalRun:
    def away(self, **state):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 3, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 3, 0)}, now=T(8, 9, 0))
        return Bench(T(8, 9, 0), controller=ctrl, home=False, **state)

    def test_someone_due_within_45_minutes_starts_it(self):
        b = self.away(arrival=T(8, 10, 0))
        b.step(60)
        assert b.commands == []                                 # 59 min away
        b.step(60, arrival=T(8, 9, 45))
        assert b.commands[0][1] == C.Command("timer_on", 4500, "arrival")

    def test_someone_close_starts_it(self):
        b = self.away(close=True)
        b.step(60)
        assert b.reasons == ["arrival"]

    def test_the_last_reheat_must_be_over_4_hours_old(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 6, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 6, 0)}, now=T(8, 9, 0))
        b = Bench(T(8, 9, 0), controller=ctrl, home=False, close=True)
        b.step(60)
        assert b.commands == []
        b.run_to(T(8, 10, 1))
        assert b.reasons == ["arrival"]                         # 4 h and 1 min on

    def test_once_per_trip(self):
        b = self.away(close=True)
        b.step(60)
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)
        b.step(60, close=True)
        b.step(60, close=True)
        assert b.reasons == ["arrival", "cut_out"]
        b.step(60, home=True, close=False)
        b.step(60, home=False, close=True, arrival=None)         # the next trip:
        assert b.reasons.count("arrival") == 1                  # the 4-h rule holds it

    def test_not_when_someone_is_home(self):
        b = self.away(close=True)
        b.step(60, home=True)
        assert b.commands == []

    def test_it_can_be_switched_off(self):
        b = self.away(close=True)
        b.c.cfg = cfg_with(arrival_run=False)
        b.step(60)
        assert b.commands == []

    def test_it_ignores_the_skip_rule_and_the_gap(self):
        # The anchor 21:00 is covered by a reheat at 19:40; the arrival is not.
        ctrl = restored({"last_reheat": reheat_summary(T(8, 14, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 14, 0)}, now=T(8, 18, 30))
        b = Bench(T(8, 18, 30), controller=ctrl, home=False, close=True)
        b.step(60)
        assert b.reasons == ["arrival"]


class TestVacation:
    def test_entering_it_sends_one_auto_and_then_nothing(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        assert b.commands == [(T(8, 9, 1), C.Command("auto", None, "vacation"))]
        assert b.c.phase is Phase.VACATION
        b.run_to(T(8, 22, 0))
        assert b.actions == ["auto"]
        assert b.lines_with("14:00 run at 14:00 not run: vacation")

    def test_a_run_under_way_is_ended_by_it(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.step(60, vacation=True)
        assert b.reasons == ["anchor", "vacation"]
        assert b.finished[-1].stop_reason is Reason.VACATION
        assert not b.finished[-1].counts_as_reheat
        assert b.c.phase is Phase.VACATION
        assert b.actions == ["timer_on", "auto"]

    def test_someone_close_starts_the_return_as_a_full_cycle(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.run_to(T(8, 10, 0))
        b.step(60, close=True)
        assert b.commands[-1][1] == C.Command("timer_on", 7200, "vacation_return")
        assert b.c.vacation_over
        assert b.c.phase in (Phase.CALLING, Phase.HEATING)

    def test_someone_due_within_120_minutes_starts_it(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False, arrival=T(8, 13, 0))
        b.step(60)
        assert b.actions == ["auto"]
        b.step(60, arrival=T(8, 11, 1))                         # 120 min from 09:02
        assert b.reasons == ["vacation", "vacation_return"]

    def test_someone_home_starts_it_at_once(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        assert b.reasons == ["vacation"]                    # away: handed back once
        b.step(60, home=True)
        assert b.reasons == ["vacation", "vacation_return"]
        assert b.c.vacation_over

    def test_the_return_ignores_the_gap_and_the_skip(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 8, 50)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 8, 50)}, now=T(8, 9, 0))
        b = Bench(T(8, 9, 0), controller=ctrl, vacation=True, home=False)
        b.step(60)
        b.step(60, home=True)
        assert b.reasons == ["vacation", "vacation_return"]

    def test_the_return_survives_the_vacation_input_staying_on(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        b.step(60, home=True)
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        b.burn(400, pause_s=400.0, flow=62.0, ret=50.0)
        b.cut_out(180)
        assert b.reasons == ["vacation", "vacation_return", "full_cycle_done"]
        b.step(60)
        assert b.c.phase is Phase.IDLE and b.c.vacation_over     # still True: clear the away mode
        assert b.actions == ["auto", "timer_on", "auto"]
        b.step(60, vacation=False)
        assert not b.c.vacation_over

    def test_the_full_cycle_flag_clears_the_pending_one(self):
        ctrl = restored({"full_cycle_pending": True}, now=T(8, 9, 0))
        b = Bench(T(8, 9, 0), controller=ctrl, vacation=True, home=False)
        b.step(60)
        b.step(60, home=True)
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        b.burn(400, pause_s=400.0, flow=62.0, ret=50.0)
        b.cut_out(180)
        assert not b.c.full_cycle_pending

    def test_a_sunday_anchor_missed_on_vacation_is_not_a_pending_cycle_at_the_return(self):
        # The return is a full cycle anyway; the pending flag is only a memory.
        b = Bench(T(SUNDAY, 5, 0), vacation=True, home=False)
        b.run_to(T(SUNDAY, 7, 5))
        assert b.c.full_cycle_pending


class TestOff:
    def test_off_sends_one_auto_and_nothing_after(self):
        b = Bench(T(8, 5, 0), mode="off")
        b.step(60)
        assert b.commands == [(T(8, 5, 1), C.Command("auto", None, "mode_off"))]
        assert b.c.phase is Phase.OFF
        b.run_to(T(8, 22, 0))
        assert b.actions == ["auto"]                            # the anchors pass

    def test_off_ends_a_run(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.step(60, mode="off")
        assert b.reasons == ["anchor", "mode_off"]
        assert b.finished[-1].stop_reason is Reason.MODE_OFF
        assert not b.finished[-1].counts_as_reheat
        assert b.c.phase is Phase.OFF

    def test_back_to_auto_is_idle_and_the_next_anchor_is_waited_for(self):
        b = Bench(T(8, 5, 0), mode="off")
        b.run_to(T(8, 13, 0))
        b.step(60, mode="auto")
        assert b.c.phase is Phase.IDLE
        assert b.c.next_run_ts == T(8, 14, 0)
        b.run_to(T(8, 14, 0))
        assert b.actions == ["auto", "timer_on"]

    def test_hot_water_that_tado_shows_is_not_observed_while_off(self):
        b = Bench(T(8, 5, 0), mode="off", shown=True)
        b.run_to(T(8, 6, 0))
        assert b.actions == ["auto"] and b.c.run is None

    def test_a_failed_auto_is_retried_every_30_seconds_until_it_lands(self):
        b = Bench(T(8, 5, 0), mode="off")
        b.answers = [(False, "cloud down"), (False, "cloud down")]
        b.step(60)
        assert len(b.commands) == 1
        b.step(29)
        assert len(b.commands) == 1
        b.step(1)
        b.step(30)
        assert [ts - b.commands[0][0] for ts, _ in b.commands] == [0.0, 30.0, 60.0]
        b.step(30)
        b.step(30)
        assert len(b.commands) == 3                             # landed: nothing more
        assert b.lines_with("auto failed: cloud down; retrying every 30 s") != []
        assert len(b.lines_with("auto failed")) == 1            # one line per distinct error

    def test_a_run_on_off_while_an_outside_run_is_observed_is_closed_quietly(self):
        b = Bench(T(8, 9, 0), shown=True)
        b.step(60)
        assert b.c.run.kind == "outside"
        b.step(60, mode="off", shown=True)
        assert b.c.run is None
        assert b.actions == ["auto"]

    def test_an_unknown_mode_is_treated_as_auto_with_one_line(self):
        b = Bench(T(8, 6, 0), mode="heat")
        b.run_to(T(8, 7, 0))
        assert b.reasons == ["anchor"]
        assert len(b.lines_with("is not known: handled as auto")) == 1


# ----------------------------------------------------------------------
# Hot water that someone else started
# ----------------------------------------------------------------------


class TestOutsideHeat:
    def test_it_is_observed_not_commanded(self):
        b = Bench(T(8, 9, 0), shown=True)
        b.step(60)
        assert b.commands == []
        assert b.c.phase is Phase.HEATING
        assert b.c.run.kind == "outside"
        assert "not Roomstat's (a timer from outside)" in b.text()

    def test_it_ends_when_tado_stops_showing_heat_and_a_call_that_ended_is_no_reheat(self):
        b = Bench(T(8, 9, 0), shown=True)
        b.step(60)
        b.burn(60, flow=60.0, ret=45.0)
        b.step(60, shown=False)
        assert b.c.run is None and b.c.phase is Phase.IDLE
        summary = b.finished[-1]
        assert summary.kind == "outside" and summary.stop_reason is Reason.CALL_ENDED
        assert not summary.counts_as_reheat and b.c.last_reheat is None
        assert b.commands == []

    def test_its_stop_by_the_pipes_is_a_reheat_for_the_skip_rule(self):
        b = Bench(T(8, 5, 35), shown=True)
        b.step(60)
        b.burn(60)
        b.run_to(b.now + 120, flow=66.0, ret=59.0)
        b.step(60, flow=66.0, ret=59.0)
        assert b.commands == []                              # nothing sent to someone's run
        assert b.c.last_reheat.kind == "outside"
        assert b.c.last_reheat.stop_reason is Reason.EFFICIENT
        assert b.c.phase is Phase.HEATING                    # still on until Tado says off
        # 07:00 is 79 min after: covered.
        b.step(60, shown=False)
        b.run_to(T(8, 7, 5))
        assert b.commands == []

    def test_a_manual_heat_is_ended_after_75_minutes_a_timer_is_not(self):
        b = Bench(T(8, 9, 0), shown=True, manual=True)
        b.step(60)
        b.run_to(T(8, 10, 15), shown=True)
        assert b.commands == []
        b.step(60, shown=True)
        assert b.commands == [(b.now, C.Command("auto", None, "outside_manual_cap"))]
        b2 = Bench(T(8, 9, 0), shown=True, manual=False)
        b2.run_to(T(8, 11, 0), shown=True)
        assert b2.commands == []

    def test_a_manual_heat_that_shows_later_is_taken_as_manual(self):
        b = Bench(T(8, 9, 0), shown=True)
        b.step(60)
        b.step(60, shown=True, manual=True)
        b.run_to(T(8, 10, 16), shown=True)
        assert b.reasons == ["outside_manual_cap"]

    def test_the_state_right_after_our_own_command_is_not_believed(self):
        b = Bench(T(8, 6, 0), cfg=cfg_with(verify_s=100000.0))   # the lag, not the resend, is the subject
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)                                       # our auto at 07:11
        stop = b.now
        b.step(60, shown=True)
        b.run_to(stop + 240, shown=True)
        assert b.c.run is None
        b.step(61, shown=True)
        assert b.c.run is not None and b.c.run.kind == "outside"

    def test_unknown_is_not_heat(self):
        b = Bench(T(8, 9, 0), shown=None)
        b.step(60)
        assert b.c.run is None

    def test_none_while_the_sensors_are_stale(self):
        b = Bench(T(8, 9, 0), stale=True)
        b.run_to(T(8, 9, 7))
        b.step(60, shown=True)
        assert b.c.run is None

    def test_a_cap_stop_that_fails_is_retried(self):
        b = Bench(T(8, 9, 0), shown=True, manual=True)
        b.step(60)
        b.answers = [(False, "boom")]
        b.run_to(T(8, 10, 16), shown=True)
        assert b.reasons == ["outside_manual_cap"]
        b.step(30, shown=True)
        assert b.reasons == ["outside_manual_cap", "outside_manual_cap"]


# ----------------------------------------------------------------------
# Commands, retries and the watchdog
# ----------------------------------------------------------------------


class TestCommands:
    def test_a_switch_on_that_fails_is_retried_every_minute_for_5_minutes_then_given_up(self):
        # A button press or any run that is not scheduled: the first window only
        # (a scheduled run goes on, see TestAScheduledSwitchOnKeepsTrying).
        b = Bench(T(8, 6, 0), cfg=cfg_with(scheduled_retry_max_s=0.0))
        b.answers = [(False, "no route")] * 6 + [(True, None)]
        b.run_to(T(8, 6, 59))
        b.step(60)                                           # 07:00, the first try
        assert b.c.phase is Phase.CALLING and "switch_on_failed" in b.c.warnings
        b.run_to(T(8, 7, 5))
        assert b.reasons == ["anchor"] + ["retry"] * 5 + ["switch_on_given_up"]
        stamps = [ts for ts, _ in b.commands[:6]]
        assert stamps == [T(8, 7, m) for m in range(0, 6)]
        assert b.actions[-1] == "auto"
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.COMMAND_FAILED and not summary.counts_as_reheat
        assert b.c.consecutive_failed_runs == 1
        assert b.c.phase is Phase.IDLE
        assert len(b.lines_with("switch-on failed: no route")) == 1
        assert "run given up" in b.text()

    def test_a_retry_that_lands_carries_the_run_on(self):
        b = Bench(T(8, 6, 0))
        b.answers = [(False, "timeout")]
        b.run_to(T(8, 7, 2))
        assert b.reasons == ["anchor", "retry"]
        assert b.c.phase is Phase.CALLING
        assert b.lines_with("Hot water is on")
        b.burn(60, flow=60.0, ret=45.0)
        assert b.c.phase is Phase.HEATING and b.c.consecutive_failed_runs == 0

    def test_a_command_nobody_answers_is_an_unknown_outcome_after_2_minutes(self):
        # Third review (B1): it may be stuck in a call that landed, so it is
        # not a failure retried at once; the zone's state decides.
        b = Bench(T(8, 6, 0), auto_answer=False)
        b.run_to(T(8, 7, 0))
        assert b.actions == ["timer_on"]
        b.step(119)
        assert "got no answer" not in b.text()
        b.step(2)
        assert "timer_on got no answer in 120 s: it may have gone out" in b.text()
        b.step(60)
        assert b.reasons == ["anchor"]
        b.step(30, shown=True)
        assert b.c._run.confirmed and b.reasons == ["anchor"]

    def test_a_stop_that_fails_is_retried_every_30_seconds_until_the_timer_would_end_it(self):
        cfg = cfg_with(run_cap_s=900.0)
        b = Bench(T(8, 6, 0), cfg)
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.answers = [(False, "cloud")] * 40
        b.cut_out(300)                                       # 07:06: the stop, failing
        assert b.reasons == ["anchor", "cut_out"]
        for _ in range(10):
            b.step(30)
        assert b.reasons.count("cut_out") == 11 and "stop_failed" in b.c.warnings
        b.run_to(T(8, 7, 15), every=30.0)                    # the timer's own end
        assert "auto given up: the Tado timer ends the run" in b.text()
        b.step(30, shown=False)
        assert b.c.phase is Phase.IDLE and b.c.run is None
        assert b.finished[-1].stop_reason is Reason.CUT_OUT
        assert len(b.lines_with("auto failed: cloud")) == 1

    def test_no_flame_in_10_minutes_is_retried_once_then_stops(self):
        # The zone does not show the switch-on: the retry is sent.
        b = Bench(T(8, 6, 0), answer_shows=False)
        b.run_to(T(8, 7, 10))
        assert b.reasons == ["anchor", "verify_resend", "no_flame_retry"]
        b.run_to(T(8, 7, 20))
        assert b.reasons[-1] == "no_flame" and b.reasons.count("no_flame_retry") == 1
        assert b.finished[-1].stop_reason is Reason.NO_FLAME
        assert b.c.consecutive_failed_runs == 1
        assert not b.finished[-1].counts_as_reheat

    def test_no_flame_with_the_zone_showing_heat_waits_without_a_second_switch_on(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 10))
        assert b.reasons == ["anchor"]
        assert b.lines_with("so it is not sent again")
        b.run_to(T(8, 7, 20))
        assert b.reasons == ["anchor", "no_flame"]
        assert b.finished[-1].stop_reason is Reason.NO_FLAME

    def test_three_runs_without_a_flame_in_a_row_raise_a_warning_a_flame_clears_it(self):
        # Fourth review MINOR 3: this holds for switch-ons the zone never
        # showed (the commands' problem).  Shown switch-ons with no flame are
        # the boiler's (``no_flame``, test_hotwater_review4.py).
        b = Bench(T(8, 6, 0), answer_shows=False)
        for anchor in ((8, 7), (8, 14), (8, 21)):
            b.run_to(T(*anchor, 0) + 1260)
        assert b.c.consecutive_failed_runs == 3 and "runs_failing" in b.c.warnings
        b.run_to(T(9, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        assert b.c.consecutive_failed_runs == 0 and "runs_failing" not in b.c.warnings

    def test_three_shown_runs_without_a_flame_are_the_boilers_problem_not_the_commands(self):
        b = Bench(T(8, 6, 0))
        for anchor in ((8, 7), (8, 14), (8, 21)):
            b.run_to(T(*anchor, 0) + 1260)
        assert b.c.consecutive_failed_runs == 0 and "runs_failing" not in b.c.warnings
        assert "no_flame" in b.c.warnings
        assert [f.outcome for f in b.finished] == ["no_flame"] * 3

    def test_calls_to_tado_are_counted_per_day(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)
        assert b.c.tado_calls_today == 2
        assert b.c.last_command == (T(8, 7, 11), "auto", True, None, "ok")
        b.run_to(T(9, 0, 5))
        assert b.c.tado_calls_today == 0

    def test_the_last_command_records_a_failure(self):
        b = Bench(T(8, 6, 0))
        b.answers = [(False, "boom")]
        b.run_to(T(8, 7, 0))
        assert b.c.last_command == (T(8, 7, 0), "timer_on", False, "boom", "not_sent")

    def test_the_timer_of_every_switch_on_is_the_runs_cap(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        assert b.commands[0][1].timer_s == 4500
        b2 = Bench(T(8, 9, 0))
        b2.step(60)
        assert b2.c.request(Kind.MANUAL, b2.now).command.timer_s == 4500


class TestRequests:
    def test_hot_water_now_starts_at_once_and_stops_adaptively(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.command == C.Command("timer_on", 4500, "manual")
        b.commands.append((b.now, decision.command))
        b.c.command_result("timer_on", True, b.now)
        assert b.c.phase is Phase.CALLING
        b.burn(60)
        b.run_to(b.now + 120, flow=66.0, ret=59.0)
        b.step(60, flow=66.0, ret=59.0)
        assert b.reasons[-1] == "efficient"

    def test_it_is_refused_while_a_run_is_on(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        b.c.request(Kind.MANUAL, b.now)
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.command is None and "already running" in decision.lines[0]

    def test_it_is_refused_while_a_stop_waits_to_be_taken(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.auto_answer = False
        b.cut_out(600)
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.command is None and "stopping" in decision.lines[0]

    def test_it_is_refused_while_switched_off(self):
        b = Bench(T(8, 9, 0), mode="off")
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.command is None and "switched off" in decision.lines[0]

    def test_it_is_refused_on_vacation_and_says_why(self):
        """A run asked for during a vacation would be ended by the next step
        (2.28.0 review): it is refused, with the way out."""
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.command is None
        assert "not started: vacation is on" in decision.lines[0]
        assert b.c.run is None
        b.step(60, vacation=False)
        assert b.c.request(Kind.MANUAL, b.now).command is not None

    def test_kinds_that_only_the_controller_starts_are_refused(self):
        b = Bench(T(8, 9, 0))
        for kind in (Kind.BUFFER, Kind.TIMED, Kind.OUTSIDE):
            with pytest.raises(ValueError):
                b.c.request(kind, b.now)

    def test_a_requested_run_in_timed_mode_is_on_the_clock(self):
        b = Bench(T(8, 9, 0), stale=True)
        b.run_to(T(8, 9, 7))
        decision = b.c.request(Kind.MANUAL, b.now)
        b.commands.append((b.now, decision.command))
        b.c.command_result("timer_on", True, b.now)
        b.shown = True                                       # Tado shows the timer
        b.run_to(b.now + 2700)
        assert b.reasons == ["manual", "timed_done"]


class TestTheWatchdog:
    def test_no_step_for_10_minutes_with_a_run_on_hands_it_back(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        decision = b.c.watchdog(b.now + 600)
        assert decision.command == C.Command("auto", None, "watchdog")
        assert b.c.stalled and "stalled" in b.c.warnings
        assert b.c.run.stop_reason is Reason.WATCHDOG
        assert "no step for 10 min with a run on" in decision.lines[0]

    def test_it_waits_for_the_ten_minutes(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        assert b.c.watchdog(b.now + 599).command is None
        assert not b.c.stalled

    def test_nothing_when_no_run_is_on(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        assert b.c.watchdog(b.now + 3600).command is None

    def test_nothing_for_heat_that_is_not_ours(self):
        b = Bench(T(8, 9, 0), shown=True)
        b.step(60)
        assert b.c.watchdog(b.now + 3600).command is None

    def test_nothing_twice(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.c.watchdog(b.now + 600)
        assert b.c.watchdog(b.now + 660).command is None

    def test_the_step_that_follows_clears_it_and_takes_the_stop_through(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        decision = b.c.watchdog(b.now + 600)
        b.now += 600
        b.commands.append((b.now, decision.command))
        b.answer()
        b.step(60)
        assert not b.c.stalled and "steps are running again" in b.text()
        assert b.c.run is None and b.finished[-1].stop_reason is Reason.WATCHDOG
        assert not b.finished[-1].counts_as_reheat


# ----------------------------------------------------------------------
# The clock
# ----------------------------------------------------------------------


class TestTheClock:
    def test_a_clock_that_goes_back_keeps_the_runs_elapsed_times(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=62.0, ret=47.0)
        b.run_to(T(8, 7, 31), flow=62.0, ret=47.0)             # 31 min in
        b.step(-40 * 60, flow=62.0, ret=47.0)                   # the clock: 06:51
        assert "Clock went back 40 min: the run's elapsed times are kept" in b.text()
        back = b.now
        b.run_to(back + 43 * 60, flow=62.0, ret=47.0)
        assert b.actions == ["timer_on"]
        b.run_to(back + 45 * 60, flow=62.0, ret=47.0)           # 75 min since the start
        assert b.reasons == ["anchor", "cap"]

    def test_a_step_a_few_seconds_back_is_not_a_clock_that_went_back(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        b.step(-3)
        assert b.lines_with("Clock went back") == []

    def test_the_anchor_that_comes_again_is_skipped_by_the_run_that_just_ended(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)                                          # a reheat at 07:11
        b.step(-60 * 60)                                        # the clock: 06:11
        assert b.c.last_reheat.stopped_ts == b.now              # from the future: now
        b.run_to(T(8, 7, 5))
        assert b.actions == ["timer_on", "auto"]
        assert "07:00 run skipped" in b.text()

    def test_the_lockout_keeps_its_elapsed_time(self):
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.cut_out(180)
        locked = b.c.buffer_lockout_until - b.now
        b.step(-3600)
        assert b.c.buffer_lockout_until - b.now == pytest.approx(locked)

    def test_the_stale_clock_follows_it(self):
        b = Bench(T(8, 9, 0), stale=True)
        b.run_to(T(8, 9, 3))
        b.step(-1800)
        b.run_to(b.now + 60)
        assert b.c.phase is Phase.IDLE                          # 3 + 1 min, not 4 + 30
        b.run_to(b.now + 120)
        assert b.c.phase is Phase.TIMED

    def test_a_pending_command_keeps_its_elapsed_time(self):
        b = Bench(T(8, 6, 0), auto_answer=False)
        b.run_to(T(8, 7, 0))
        b.step(60)
        b.step(-3600)
        b.step(30)
        assert "got no answer" not in b.text()
        b.step(40)
        assert "got no answer" in b.text()


# ----------------------------------------------------------------------
# Persistence
# ----------------------------------------------------------------------


def roundtrip(b: Bench, *, now=None, **state) -> Bench:
    """A new bench whose controller is the old one saved as JSON and restored."""
    data = json.loads(json.dumps(b.c.to_dict()))
    now = b.now if now is None else now
    ctrl = C.HotWaterController.restore(data, b.cfg, b.tz, now)
    fresh = Bench(now, b.cfg, b.tz, controller=ctrl, lit=b.lit, flame_on=b.flame_on,
                  flow=b.flow, ret=b.ret, shown=b.shown, zones=b.zones, episodes=b.episodes)
    for key, value in state.items():
        setattr(fresh, key, value)
    return fresh


class TestPersistence:
    def test_an_idle_controller_round_trips(self):
        b = Bench(T(8, 9, 0))
        b.run_to(T(8, 9, 10))
        data = b.c.to_dict()
        again = C.HotWaterController.restore(json.loads(json.dumps(data)), CFG, UTC, b.now)
        assert again.to_dict() == {**data, "phase": "idle", "phase_reason": "restored"}

    def test_a_run_in_its_first_burn_is_resumed_and_judged(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.step(300, flow=60.0, ret=45.0)
        new = roundtrip(b, now=b.now + 120)
        new.step(10, flow=60.0, ret=45.0)
        assert "resumed a anchor run started at 07:00, timer until 08:15" in new.text()
        assert new.c.phase is Phase.HEATING and new.commands == []
        new.cut_out(600, burn_s=900.0)
        assert new.reasons == ["cut_out"]
        assert new.finished[-1].first_burn_s == 900.0

    def test_a_full_cycle_past_its_first_cut_out_is_resumed_there(self):
        b = sunday_bench()
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(19 * 60)
        new = roundtrip(b, now=b.now + 100)
        new.step(10)
        assert new.c.phase is Phase.FULL_CYCLE
        new.burn(400, pause_s=400.0, flow=62.0, ret=50.0)
        new.cut_out(180)
        assert new.reasons == ["full_cycle_done"]

    def test_a_buffer_trial_is_resumed(self):
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)
        new = roundtrip(b, now=b.now + 60)
        new.step(10, ret=60.0, lit=True)
        assert new.c.phase is Phase.BUFFER_TRIAL
        new.run_to(new.now + 300, ret=60.0, lit=True)
        assert new.c.phase is Phase.HEATING

    def test_a_switch_on_nobody_answered_is_an_unknown_outcome_the_zone_settles(self):
        # Third review (B1, m4): it was saved before it went out and may have
        # landed, so it is not sent again at once.  Shown: nothing more.
        b = Bench(T(8, 6, 0), auto_answer=False)
        b.run_to(T(8, 7, 0))
        new = roundtrip(b, now=b.now + 20)
        new.step(10, shown=True)
        assert new.commands == [] and new.c._run.confirmed
        # Not shown by its lag: sent again then.
        other = roundtrip(b, now=b.now + 20)
        other.run_to(T(8, 7, 4, 30), shown=False)
        assert other.commands == []
        other.step(60, shown=False)
        assert other.commands == [(other.now, C.Command("timer_on", 4500, "verify_resend"))]

    def test_a_stop_that_was_waiting_is_sent_again(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.auto_answer = False
        b.cut_out(600)
        new = roundtrip(b, now=b.now + 20)
        new.step(10)
        assert new.actions == ["auto"]
        assert "sending auto again" in new.text()
        new.answer()
        assert new.c.run is None and new.finished[-1].stop_reason is Reason.CUT_OUT

    def test_a_run_whose_timer_has_run_out_is_ended_at_its_cap(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        new = roundtrip(b, now=T(8, 8, 30), shown=False)
        new.step(10)
        assert new.commands == [] and new.c.run is None
        assert new.finished[-1].stop_reason is Reason.CAP and new.finished[-1].counts_as_reheat
        assert "timer ran out while Home Assistant was down" in new.text()
        assert new.c.last_reheat is new.finished[-1] or new.c.last_reheat.kind == "anchor"

    def test_the_lockout_and_the_episode_are_kept(self):
        b = buffer_bench()
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.cut_out(180)
        new = roundtrip(b, now=b.now + 120)
        assert new.c.buffer_lockout_until == b.c.buffer_lockout_until
        new.step(10)
        new.cut_out(60, episodes={"living": 2})
        assert new.commands == []                              # locked out
        new.run_to(b.now + 31 * 60, zones=frozenset({"living"}))
        new.cut_out(60, episodes={"living": 1})
        assert new.commands == []                              # the same episode
        new.cut_out(60, episodes={"living": 2})
        assert new.reasons == ["buffer"]

    def test_the_pending_cycle_and_the_last_cycle_are_kept(self):
        ctrl = restored({"full_cycle_pending": True, "last_full_cycle_ts": T(1, 8, 0),
                         "last_full_cycle_basis": "pause"}, now=T(8, 9, 0))
        new = roundtrip(Bench(T(8, 9, 0), controller=ctrl))
        assert new.c.full_cycle_pending
        assert new.c.last_full_cycle_ts == T(1, 8, 0) and new.c.last_full_cycle_basis == "pause"

    def test_the_attempts_and_calls_of_the_day_are_kept_and_cleared_on_a_new_day(self):
        b = buffer_bench()
        b.cut_out(60)
        b.run_to(b.now + 480)
        calls = b.c.tado_calls_today
        assert calls > 0
        new = roundtrip(b, now=b.now + 60)
        new.step(10)
        assert len(new.c.buffer_attempts_today) == 1
        assert new.c.tado_calls_today == calls
        later = roundtrip(b, now=T(9, 3, 0))
        later.step(10)
        assert later.c.buffer_attempts_today == [] and later.c.tado_calls_today == 0

    def test_a_vacation_return_in_progress_is_not_started_again(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        b.step(60, home=True)
        b.burn(60, flow=60.0, ret=45.0)
        new = roundtrip(b, now=b.now + 60, vacation=True, home=True)
        new.step(10)
        assert new.commands == [] and new.c.phase in (Phase.HEATING, Phase.FULL_CYCLE)
        assert new.c.vacation_over

    def test_a_run_seen_from_outside_is_not_kept_but_seen_again(self):
        b = Bench(T(8, 9, 0), shown=True)
        b.step(60)
        new = roundtrip(b, now=b.now + 60)
        assert new.c.run is None
        new.step(10)
        assert new.c.run is not None and new.c.run.kind == "outside"

    def test_the_off_hand_back_is_not_sent_again_after_a_restart(self):
        b = Bench(T(8, 9, 0), mode="off")
        b.step(60)
        new = roundtrip(b, now=b.now + 60, mode="off")
        new.step(10)
        assert new.commands == []

    def test_a_save_from_the_future_counts_as_now(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        new = roundtrip(b, now=T(8, 6, 30))                    # an hour back
        data = new.c.to_dict()
        assert data["saved_ts"] == T(8, 6, 30)
        assert data["run"]["started_ts"] == T(8, 6, 30)
        assert data["run"]["judge"]["last_ts"] <= T(8, 6, 30)
        new.step(60)
        assert new.c.phase in (Phase.CALLING, Phase.HEATING)

    def test_times_from_the_future_in_the_history_count_as_now(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 12, 0)).to_dict(),
                         "last_non_buffer_fail_ts": T(8, 12, 0),
                         "last_full_cycle_ts": T(8, 12, 0),
                         "buffer_lockout_until": T(9, 12, 0), "active_since": T(8, 12, 0),
                         "last_command": [T(8, 12, 0), "auto", True, None]}, now=T(8, 9, 0))
        assert ctrl.last_reheat.stopped_ts == T(8, 9, 0)
        assert ctrl.last_full_cycle_ts == T(8, 9, 0)
        assert ctrl.buffer_lockout_until == T(8, 9, 0) + 1800.0
        assert ctrl.last_command[0] == T(8, 9, 0)

    @pytest.mark.parametrize("save", [
        None, [], "x", {}, {"version": 2}, {"version": 1, "saved_ts": "x"},
        {"version": 1, "run": {"kind": "nonsense"}},
        {"version": 1, "last_reheat": {"kind": 1}},
        {"version": 1, "last_reheat": {"kind": "anchor", "started_ts": float("nan")}},
        {"version": 1, "anchor_ts": "soon"},
        {"version": 1, "buffer_attempts_today": [["x"]]},
        {"version": 1, "run": {"kind": "anchor", "full_cycle": False, "timer_s": 4500,
                               "started_ts": 1.0, "judge": {}}},
    ])
    def test_a_save_that_cannot_be_read_starts_fresh_with_a_line(self, save):
        ctrl = C.HotWaterController.restore(save, CFG, UTC, T(8, 6, 0))
        assert ctrl.phase is Phase.IDLE and ctrl.run is None and ctrl.last_reheat is None
        b = Bench(T(8, 6, 0), controller=ctrl)
        b.step(60)
        assert "the saved state could not be read" in b.text()
        b.run_to(T(8, 7, 0))
        assert b.reasons == ["anchor"]                          # and it works

    def test_the_notes_can_be_taken_at_start(self):
        ctrl = C.HotWaterController.restore({}, CFG, UTC, T(8, 6, 0))
        assert "starting fresh" in ctrl.take_notes()[0]
        assert ctrl.take_notes() == []

    def test_a_missed_run_during_the_downtime_is_counted_missed(self):
        b = Bench(T(8, 5, 0))
        b.run_to(T(8, 5, 5))
        new = roundtrip(b, now=T(8, 12, 0))
        new.step(60)
        assert new.commands == []
        assert "07:00 run at 07:00 missed" in new.text()
        assert new.c.next_run_ts == T(8, 14, 0)


# ----------------------------------------------------------------------
# Values for the sensors
# ----------------------------------------------------------------------


class TestPublishedValues:
    def test_the_store_loses_0_35_degrees_an_hour_after_a_reheat(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 7, 0)).to_dict()}, now=T(8, 7, 0))
        assert ctrl.store_estimate_c(T(8, 7, 0)) == 53.0
        assert ctrl.store_estimate_c(T(8, 13, 0)) == pytest.approx(53.0 - 6 * 0.35)
        assert C.HotWaterController(CFG, UTC).store_estimate_c(T(8, 7, 0)) is None

    def test_no_reheat_for_12_hours_in_auto_is_a_warning(self):
        ctrl = restored({"active_since": T(8, 0, 0)}, now=T(8, 11, 58))
        b = Bench(T(8, 11, 58), controller=ctrl)
        b.step(60)
        assert "no_reheat" not in b.c.warnings                  # 12 h less a minute
        b.step(120)
        assert "no_reheat" in b.c.warnings

    def test_a_reheat_resets_it_and_vacation_and_off_do_not_have_it(self):
        ctrl = restored({"active_since": T(7, 0, 0),
                         "last_reheat": reheat_summary(T(8, 6, 0)).to_dict()}, now=T(8, 12, 0))
        b = Bench(T(8, 12, 0), controller=ctrl)
        b.step(60)
        assert "no_reheat" not in b.c.warnings
        for state in ({"vacation": True, "home": False}, {"mode": "off"}):
            ctrl = restored({"active_since": T(7, 0, 0)}, now=T(8, 12, 0))
            b = Bench(T(8, 12, 0), controller=ctrl, **state)
            b.step(60)
            assert "no_reheat" not in b.c.warnings

    def test_coming_back_from_off_starts_the_12_hours_again(self):
        ctrl = restored({"active_since": T(7, 0, 0)}, now=T(8, 12, 0))
        b = Bench(T(8, 12, 0), controller=ctrl, mode="off")
        b.step(60)
        b.step(60, mode="auto")
        assert "no_reheat" not in b.c.warnings

    def test_a_clean_controller_has_no_warnings(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        assert b.c.warnings == []


# ----------------------------------------------------------------------
# The 2.28.0 review: commands that must show, retries, vacation arming
# ----------------------------------------------------------------------


class TestACommandMustShow:
    """Review M2: a command Tado took without effect is not a started run."""

    def test_a_switch_on_the_zone_does_not_show_is_sent_again_after_the_cloud_lag(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        assert b.actions == ["timer_on"]
        b.shown = False                                       # the call landed, nothing happened
        b.run_to(T(8, 7, 4, 50))
        assert b.actions == ["timer_on"]                      # still inside verify_s (300 s)
        b.step(60)
        assert b.actions == ["timer_on", "timer_on"] and b.reasons[-1] == "verify_resend"
        assert "Tado does not show the switch-on after 300 s" in b.text()
        assert b.c.run is not None and b.c.run.kind == "anchor"

    def test_a_zone_that_shows_heat_inside_the_lag_is_left_alone(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.shown = False
        b.run_to(T(8, 7, 2, 0))
        b.step(30, shown=True)                                # the cloud caught up
        b.run_to(T(8, 7, 10, 0), shown=True)
        assert b.actions == ["timer_on"]

    def test_a_flame_is_evidence_too(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.shown = False
        b.burn(70.0, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 10, 0))
        assert b.actions == ["timer_on"]

    def test_a_hand_back_still_shown_as_heat_is_sent_again_twice_then_reported(self):
        b = Bench(T(8, 6, 0))
        a_run(b)
        b.cut_out(600)
        assert b.actions == ["timer_on", "auto"]
        b.auto_answer = True
        b.shown = True                                        # the zone still shows heat
        # the Bench shows an ``auto`` as ended: keep it showing heat by hand
        for _ in range(3):
            b.run_to(b.now + 310, shown=True)
        assert b.actions == ["timer_on", "auto", "auto", "auto"]
        assert b.reasons[-2:] == ["verify_resend", "verify_resend"]
        assert "stop_unconfirmed" in b.c.warnings
        assert "giving up, its timer ends the run" in b.text()
        b.step(60, shown=False)
        assert "stop_unconfirmed" not in b.c.warnings

    def test_an_unknown_zone_state_sends_nothing_again(self):
        b = Bench(T(8, 6, 0))
        a_run(b)
        b.cut_out(600)
        b.run_to(b.now + 600, shown=None)
        assert b.actions == ["timer_on", "auto"]

    def test_a_failed_command_is_not_verified(self):
        b = Bench(T(8, 6, 0), cfg=cfg_with(scheduled_retry_max_s=0.0))
        b.answers = [(False, "boom")]
        b.run_to(T(8, 7, 0))
        assert b.c._run is not None and not b.c._run.acked
        assert b.c._verify is None


class TestAScheduledSwitchOnKeepsTrying:
    """Review M2: the 5-minute give-up cost the next 7 hours of hot water."""

    def failing(self, n=1000):
        return [(False, "Tado is down")] * n

    def test_the_anchor_goes_on_every_5_minutes_after_the_first_5(self):
        b = Bench(T(8, 6, 0))
        b.answers = self.failing()
        b.run_to(T(8, 8, 0))
        times = [round(t - T(8, 7, 0)) // 60 for t, _ in b.commands]
        assert times[:6] == [0, 1, 2, 3, 4, 5]
        assert times[6:] == [10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60][:len(times) - 6]
        assert b.c.run is not None
        assert "keeps failing: trying every 5 min until 12:30" in b.text()
        assert "switch_on_failed" in b.c.warnings

    def test_it_is_given_up_90_minutes_before_the_next_anchor(self):
        b = Bench(T(8, 6, 0))
        b.answers = self.failing()
        b.run_to(T(8, 12, 40))
        assert b.c.run is None
        assert "switch-on failed for 330 min: run given up" in b.text()
        assert hm_last(b.commands, "timer_on") == "12:30"
        assert b.c.warnings.count("switch_on_failed") == 0

    def test_it_starts_when_the_zone_comes_back_late_and_the_run_begins_then(self):
        b = Bench(T(8, 6, 0))
        b.answers = self.failing(10)
        b.run_to(T(8, 7, 35))
        assert b.c._run is not None and b.c._run.acked
        assert b.c._run.started_ts > T(8, 7, 10)              # its timer and judges start then
        assert "Hot water is on (the Tado timer is set)" in b.text()

    def test_a_run_that_is_not_scheduled_gives_up_after_the_first_5_minutes(self):
        b = Bench(T(8, 8, 0))
        b.step(60)
        b.answers = self.failing()
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        b.run_to(b.now + 900)
        assert "run given up" in b.text()
        assert b.actions.count("timer_on") <= 6               # the first window, no slow pace
        assert b.c.last_command is not None

    def test_the_longer_window_survives_a_restart(self):
        b = Bench(T(8, 6, 0))
        b.answers = self.failing()
        b.run_to(T(8, 7, 20))
        new = roundtrip(b)
        new.answers = self.failing()
        new.run_to(T(8, 12, 40))
        assert new.c.run is None and "run given up" in new.text()


def hm_last(commands, action):
    return hhmm([t for t, c in commands if c.action == action][-1])[:5]


class TestAVacationIsArmedByAnAbsence:
    """Review M4."""

    def test_switched_on_at_home_it_stays_on(self):
        b = Bench(T(8, 9, 0), vacation=True, home=True)
        b.step(60)
        b.run_to(T(8, 12, 0))
        assert b.reasons == ["vacation"]                      # handed back once, nothing more
        assert b.c.vacation_over is False and b.c.phase is Phase.VACATION
        assert b.c.vacation_armed is False

    def test_someone_close_or_an_arrival_do_not_end_it_unarmed_either(self):
        b = Bench(T(8, 9, 0), vacation=True, home=True, close=True,
                  arrival=T(8, 9, 5))
        b.step(60)
        b.run_to(T(8, 10, 0))
        assert b.reasons == ["vacation"] and b.c.vacation_over is False

    def test_an_absence_arms_it_and_the_return_is_the_full_cycle(self):
        b = Bench(T(8, 9, 0), vacation=True, home=True)
        b.step(60)
        b.step(60, home=False)
        assert b.c.vacation_armed is True
        b.step(60, home=True)
        assert b.reasons == ["vacation", "vacation_return"]
        assert b.c.run.kind == "vacation_return" and b.c.vacation_over is True
        assert "Vacation over" in b.text()

    def test_the_arrival_arms_it_when_there_is_no_presence_reading(self):
        b = Bench(T(8, 9, 0), vacation=True, home=None, arrival=T(8, 20, 0))
        b.step(60)
        assert b.c.vacation_armed is True
        b.run_to(T(8, 19, 0), home=None)
        assert b.reasons[:2] == ["vacation", "vacation_return"]

    def test_someone_close_returns_it_only_when_armed(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        b.step(60, home=False, close=True)
        assert b.reasons == ["vacation", "vacation_return"]

    def test_switching_it_off_forgets_the_absence(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        assert b.c.vacation_armed is True
        b.step(60, vacation=False, home=True)
        assert b.c.vacation_armed is False
        b.step(60, vacation=True, home=True)
        b.run_to(T(8, 11, 0))
        assert b.c.vacation_over is False and "vacation_return" not in b.reasons

    def test_the_arming_is_saved_and_restored(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        new = roundtrip(b, vacation=True, home=False)
        assert new.c.vacation_armed is True
        new.step(60, home=True)
        assert new.reasons == ["vacation_return"]

    def test_an_unarmed_vacation_is_restored_unarmed(self):
        b = Bench(T(8, 9, 0), vacation=True, home=True)
        b.step(60)
        new = roundtrip(b, vacation=True, home=True)
        assert new.c.vacation_armed is False
        new.run_to(T(8, 10, 0), home=True)
        assert new.reasons == [] and new.c.phase is Phase.VACATION

    def test_a_save_from_before_the_arming_reads_as_unarmed(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        data = json.loads(json.dumps(b.c.to_dict()))
        data.pop("vacation_armed")
        ctrl = C.HotWaterController.restore(data, b.cfg, b.tz, b.now)
        assert ctrl.vacation_armed is False

    def test_arm_vacation_sets_it_by_hand(self):
        ctrl = C.HotWaterController(CFG, UTC)
        ctrl.arm_vacation(True)
        assert ctrl.vacation_armed is True
        ctrl.arm_vacation(False)
        assert ctrl.vacation_armed is False


class TestAStepThatRaisesIsNotAliveness:
    """Review minor: ``_last_step`` moved before ``_advance``, so a step that
    raised still reset the watchdog's clock."""

    def test_the_clock_of_the_watchdog_stays_where_the_last_good_step_left_it(self):
        b = Bench(T(8, 6, 0))
        b.step(60)
        good = b.c._last_step

        def boom(*args, **kwargs):
            raise RuntimeError("advance")

        b.c._advance = boom
        with pytest.raises(RuntimeError):
            b.step(60)
        assert b.c._last_step == good

    def test_the_watchdog_then_hands_a_run_back(self):
        b = Bench(T(8, 6, 0))
        a_run(b)
        b.c._advance = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("advance"))
        for _ in range(11):
            with pytest.raises(RuntimeError):
                b.step(60)
        decision = b.c.watchdog(b.now)
        assert decision.command is not None and decision.command.reason == "watchdog"

    def test_the_lines_of_a_step_that_raised_are_kept_for_the_next_one(self):
        b = Bench(T(8, 6, 0))
        b.step(60)
        b.c._notes.append("kept")
        real = b.c._advance
        b.c._advance = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("advance"))
        with pytest.raises(RuntimeError):
            b.step(60)
        b.c._advance = real
        b.step(60)
        assert "kept" in b.text()


class TestAnAnchorFromMonthsAgo:
    """Review note: after more than 400 missed anchors (133 days down) the loop
    ended with an old anchor, which then started a run."""

    def test_the_old_anchor_is_skipped_and_the_next_one_is_ahead_of_now(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        old = T(8, 7, 0) - 200 * 86400.0
        b.c._anchor_ts = old
        b.step(60)
        assert b.actions == []
        assert b.c._anchor_ts > b.now
        assert "anchors missed while it was not running are skipped" in b.text()
        b.run_to(T(8, 14, 0))
        assert b.actions == ["timer_on"] and b.reasons == ["anchor"]


# ----------------------------------------------------------------------
# Confirming a switch-on (second review N3, N4, N9)
# ----------------------------------------------------------------------


def a_manual_run(b: Bench):
    decision = b.c.request(Kind.MANUAL, b.now)
    b._collect(decision)
    b._answer(decision)


class TestConfirmingASwitchOn:
    """A switch-on whose service call succeeded is never cancelled merely
    because Home Assistant was slow to show it, and never taken as confirmed
    by evidence that does not prove it."""

    def test_the_verify_wait_is_the_clouds_whole_lag(self):
        assert CFG.verify_s == C.OUTSIDE_LAG_S == parameters.HW_STATE_LAG_S == 300.0

    def test_a_lag_under_the_wait_sends_one_switch_on(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.answer_shows, b.shown = False, False
        b.run_to(T(8, 7, 4, 0))                              # 4 min of lag, no flame
        b.step(30, shown=True)
        b.run_to(T(8, 7, 9, 0), shown=True)
        assert b.actions == ["timer_on"]

    def test_a_lag_over_the_wait_sends_a_second_and_the_run_keeps_its_first_send(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.answer_shows, b.shown = False, False
        b.run_to(T(8, 7, 5, 20))
        assert b.actions == ["timer_on", "timer_on"]
        # Third review (P3): the run is judged from its first send, which may
        # have landed; a re-send never restarts its clocks.
        assert b.c._run.started_ts == T(8, 7, 0, 0)
        b.step(20, shown=True)
        b.run_to(T(8, 7, 9, 0), shown=True)
        assert b.actions == ["timer_on", "timer_on"] and b.c._run.confirmed

    def test_a_resend_after_a_flame_keeps_the_runs_clocks(self):
        """A room-load run: the room's burn is a flame, but no proof."""
        b = Bench(T(8, 5, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 6, 46))
        b.answer_shows, b.shown = False, False
        b.step(60, lit=True, flame_on=T(8, 6, 44, 0), firing=180.0, flow=60.0, ret=45.0)
        assert b.reasons == ["join"]
        b.step(60, lit=True, flow=60.0, ret=45.0)
        started = b.c._run.started_ts
        first_on = b.c._run.judge.first_on_ts
        assert first_on is not None
        b.run_to(T(8, 6, 53), lit=True, flow=60.0, ret=45.0)
        assert b.actions == ["timer_on", "timer_on"], "the room's flame confirmed the switch-on"
        assert b.c._run.started_ts == started
        assert b.c._run.judge.first_on_ts == first_on

    def test_a_flame_on_a_run_of_ours_confirms_it(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.answer_shows, b.shown = False, False
        b.burn(70.0, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 20, 0), lit=True, flow=60.0, ret=45.0)
        assert b.actions == ["timer_on"] and b.c._run.confirmed

    def test_resends_used_up_the_run_goes_on_with_a_warning_and_no_auto(self):
        # A run whose judges keep it going (a room calls, so the flame is no
        # proof): the first, two re-sends, then the warning and no auto.
        b = Bench(T(8, 6, 0), zones=frozenset({"living"}))
        b.run_to(T(8, 7, 0))
        b.answer_shows, b.shown = False, False
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 16, 0), lit=True)
        assert b.actions == ["timer_on"] * 3, b.text()        # the first and two resends
        assert "switch_on_unconfirmed" in b.c.warnings
        assert "auto" not in b.actions and b.c.run is not None
        assert "never showed the switch-on" in b.text()

    def test_with_no_flame_either_the_no_flame_rule_ends_it_and_the_warning_stays(self):
        # Third review (P3): judged from the first send, so the no-flame rule
        # runs from 07:00 (its retry at 07:10 is one of the switch-ons) and
        # ends the run at 07:20; the warning stays until the next run.
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.answer_shows, b.shown = False, False
        b.run_to(T(8, 7, 45, 0))
        assert b.reasons == ["anchor", "verify_resend", "no_flame_retry", "verify_resend",
                             "no_flame"], b.text()
        assert b.actions[-1] == "auto"
        assert "switch_on_unconfirmed" in b.c.warnings
        assert not b.finished[-1].counts_as_reheat

    def test_a_button_run_is_not_cancelled_by_misses_of_the_state(self):
        b = Bench(T(8, 8, 0))
        b.step(60)
        b.answer_shows, b.shown = False, False
        a_manual_run(b)
        b.run_to(b.now + 540)                                 # past a verify miss
        assert "run given up" not in b.text()
        assert "switch_on_given_up" not in b.reasons and "auto" not in b.actions
        assert b.c.run is not None and b.c.run.kind == "manual"
        # Its end is its own rule (no flame), never a give-up for the state.
        b.run_to(b.now + 1200)
        assert "switch_on_given_up" not in b.reasons and b.reasons[-1] == "no_flame"

    def test_a_button_run_with_a_flame_and_no_state_runs_to_its_normal_stop(self):
        b = Bench(T(8, 8, 0))
        b.step(60)
        b.answer_shows, b.shown = False, False
        a_manual_run(b)
        b.burn(70.0, flow=60.0, ret=45.0)
        b.run_to(b.now + 1200, lit=True, flow=60.0, ret=45.0)
        assert b.actions == ["timer_on"]
        b.cut_out(60)
        assert b.actions == ["timer_on", "auto"] and b.reasons[-1] == "cut_out"
        assert b.finished[-1].counts_as_reheat

    def test_a_resend_that_cannot_be_sent_is_retried_in_its_own_window(self):
        # Third review: the run was judged from its first send, so a re-send
        # that cannot go out is retried within its own window and then
        # dropped with the warning; the run is never "given up" for it, its
        # judges end it.
        b = Bench(T(8, 8, 0))
        b.step(60)
        b.answer_shows, b.shown = False, False
        a_manual_run(b)
        b.run_to(b.now + 299)
        b.answers = [(False, "boom")] * 1000                  # the resends cannot be sent
        b.run_to(b.now + 120)
        assert b.actions.count("timer_on") >= 3               # the re-send and its retries
        assert "run given up" not in b.text()
        b.run_to(b.now + 1800)
        assert "run given up" not in b.text()
        assert "could not be sent again" in b.text()
        assert "switch_on_unconfirmed" in b.c.warnings
        assert "no_flame" in b.reasons


class TestARoomsFlameIsNoProofOfTheSwitchOn:
    """N4: a call that lands and does nothing, on a run that starts at a
    room's burn, must not be booked as a reheat or serve the next anchor."""

    def a_buffer_run(self, *, shows: bool):
        b = Bench(T(8, 12, 50), zones=frozenset({"living"}), episodes={"living": 1})
        b.step(60)
        b.answer_shows = shows
        b.shown = False
        b.cut_out(60)
        assert b.reasons == ["buffer"]
        b.burn(60, ret=60.0)
        return b

    def test_a_room_load_run_whose_switch_on_never_shows_is_sent_again_then_warned(self):
        b = self.a_buffer_run(shows=False)
        b.run_to(b.now + 1000, ret=60.0, lit=True)
        assert b.actions == ["timer_on"] * 3
        assert "switch_on_unconfirmed" in b.c.warnings

    def test_it_is_not_booked_as_a_reheat_and_the_next_anchor_still_runs(self):
        b = self.a_buffer_run(shows=False)
        b.run_to(b.now + 1000, ret=60.0, lit=True)
        b.cut_out(60)
        assert b.actions[-1] == "auto"
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.CUT_OUT and summary.counts_as_reheat is False
        assert b.c.last_reheat is None
        assert "not counted as a reheat" in b.text()
        b.run_to(T(8, 14, 5), lit=False)
        assert "anchor" in b.reasons, "the 14:00 anchor was taken as served"
        assert "run skipped" not in b.text()

    def test_the_same_run_that_shows_is_booked_and_serves_the_anchor(self):
        b = self.a_buffer_run(shows=True)
        b.run_to(b.now + 1000, ret=60.0, lit=True)
        b.cut_out(60)
        assert b.finished[-1].counts_as_reheat and b.c.last_reheat is not None
        b.run_to(T(8, 14, 5), lit=False)
        assert "anchor" not in b.reasons
        assert "07:00 run skipped" not in b.text() and "14:00 run skipped" in b.text()

    def test_the_zone_showing_heat_late_confirms_it(self):
        b = self.a_buffer_run(shows=False)
        b.run_to(b.now + 400, ret=60.0, lit=True)             # one resend so far
        b.step(30, shown=True, ret=60.0, lit=True)
        b.run_to(b.now + 900, ret=60.0, lit=True, shown=True)
        assert b.actions == ["timer_on", "timer_on"] and "switch_on_unconfirmed" not in b.c.warnings
        assert b.c._run.confirmed


class TestAHandBackIsNotSentOverSomeoneElsesHeat:
    """N9."""

    def stopped_run(self):
        b = Bench(T(8, 6, 0))
        a_run(b)
        b.cut_out(600)
        assert b.actions == ["timer_on", "auto"]
        return b

    def test_heat_that_comes_after_the_zone_was_seen_off_is_left_alone(self):
        b = self.stopped_run()
        sent = b.commands[-1][0]
        b.off_seen = sent + 5                                  # seen off after the hand-back
        b.answer_shows = False
        b.run_to(b.now + 1200, shown=True)                     # the owner's heat
        assert b.actions == ["timer_on", "auto"]
        assert "stop_unconfirmed" not in b.c.warnings

    def test_heat_shown_throughout_is_still_sent_again(self):
        b = self.stopped_run()
        b.off_seen = b.commands[-1][0] - 30                    # last seen off before the hand-back
        b.answer_shows = False                                 # the zone keeps showing heat
        b.run_to(b.now + 1000, shown=True)
        assert b.actions.count("auto") == 3
        assert "stop_unconfirmed" in b.c.warnings


class TestTheNewRunFieldsAreSaved:
    def test_confirmation_and_resends_survive_a_save(self):
        b = Bench(T(8, 6, 0))
        b.run_to(T(8, 7, 0))
        b.answer_shows, b.shown = False, False
        b.run_to(T(8, 7, 6, 0))
        saved = json.loads(json.dumps(b.c.to_dict()))
        assert saved["run"]["verify_resends"] == 1 and saved["run"]["confirmed"] is False
        back = C.HotWaterController.restore(saved, CFG, UTC, T(8, 7, 7))
        assert back._run.verify_resends == 1 and back._run.confirmed is False

    def test_a_save_from_before_the_field_counts_as_confirmed(self):
        b = Bench(T(8, 6, 0))
        a_run(b)
        saved = json.loads(json.dumps(b.c.to_dict()))
        for name in ("confirmed", "verify_resends", "resend_pending"):
            saved["run"].pop(name, None)
        back = C.HotWaterController.restore(saved, CFG, UTC, b.now + 60)
        assert back._run.confirmed is True
