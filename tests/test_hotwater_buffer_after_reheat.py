"""Buffer runs at a room's cycling, however recently a reheat ended (2.28.1).

The owner, 6 Dec 2026 08:10, on the first live morning: the 07:00 anchor
started early at the living room's 06:26:58 cut-out and ended at the
efficient point at 06:57:26; without hot water the boiler then cut out at
07:04:35 and 07:10:03 while the room still heated (its valve shut at
07:13:05), and 2.28.0 made no buffer attempt because a reheat had ended 7
and 13 min before.  "That's fine, no? [...] Let it start again if the room
ends up cycling."  So a buffer attempt no longer asks how long ago a reheat
ended, and a buffer run is not ended by S1 or S2 (which a cylinder just
reheated meets at once): it lasts until no room calls, a cut-out with hot
water on, the call ending or its cap.

- The recorded morning (``tests/fixtures/pipes_2026_12_06_morning.json``),
  open loop: the controller's decisions up to the buffer attempt, and the
  2.28.0 rule's refusals, are the live ones; after the attempt starts the
  recorded pipes are a boiler that got no hot water, so nothing is read
  from them.
- The same morning in closed loop (``tests/hotwater_house.py``), and a full
  and a filling cylinder.
- The conditions that stay, each right after a reheat; a restart in a
  buffer run; the bookkeeping; a 2.28.0 save.
"""
from __future__ import annotations

import dataclasses
import math

import pytest

from tests.hotwater_house import House, Loop
from tests.hotwater_replay import recording, utc
from tests.pure_modules import boiler, hotwater_controller, hotwater_judge
from tests.test_boiler_stats import Bench as StatsBench
from tests.test_boiler_stats import new_stats
from tests.test_boiler_stats import summary as stats_summary
from tests.test_hotwater_controller import (
    CFG,
    UTC,
    Bench,
    Replay,
    T,
    cfg_with,
    hhmm,
    out,
    reheat_summary,
    restored,
)

C = hotwater_controller
Phase = C.Phase
Kind = C.RunKind
Reason = hotwater_judge.StopReason
KIND = boiler.BurnerEventKind
FIXTURE = "pipes_2026_12_06_morning.json"
# The last full cycle before the morning: 6 Dec is a Sunday, and the live
# controller's 07:00 run was an everyday run (its weekly cycle was not due).
LAST_FULL_CYCLE = utc(5, 3, 54)


class Rule2280(C.HotWaterController):
    """The controller with 2.28.0's buffer condition put back: no attempt
    within ``min_gap_s`` of the last reheat (2.28.0 read the last reheat that
    was not a failed buffer attempt; with no buffer attempt before, the same
    moment).  ``refused``: (when, the reheat's end) for every room-only
    cut-out it refused for that alone."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.refused: list[tuple[float, float]] = []

    def _buffer_trigger(self, inp, lines):
        last = self._last_reheat_ts()
        if (last is not None and inp.now - last < self.cfg.min_gap_s
                and self._run is None and self._room_only_cut_out(inp)):
            # The other conditions, so the gap is the only reason.
            assert self.cfg.buffer_enabled and not self._timed and not inp.view.stale
            assert not inp.tado_heat_shown and not self._held_off
            assert self.buffer_lockout_until is None or inp.now >= self.buffer_lockout_until
            assert self._attempt_snapshot != inp.room_heatup_episodes
            self.refused.append((inp.now, last))
            return None
        return super()._buffer_trigger(inp, lines)


def morning_controller(cls=C.HotWaterController, cfg=CFG, now=utc(6, 5, 55)):
    ctrl = cls(cfg, UTC)
    ctrl._load({"version": C.SAVE_VERSION, "last_full_cycle_ts": LAST_FULL_CYCLE}, now)
    return ctrl


# ----------------------------------------------------------------------
# The recorded morning of 6 Dec 2026
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def rec():
    return recording(60.0, FIXTURE)


@pytest.fixture(scope="module")
def now_rule(rec):
    return Replay(utc(6, 5, 55), utc(6, 7, 30), outside=False, rec=rec,
                  ctrl=morning_controller())


@pytest.fixture(scope="module")
def old_rule(rec):
    return Replay(utc(6, 5, 55), utc(6, 7, 30), outside=False, rec=rec,
                  ctrl=morning_controller(Rule2280))


def cut_outs_seen(rec):
    """When the observer saw each room-only cut-out (the report that showed
    the flow's fall), and its peak."""
    return [(step.now, e.peak_flow_c) for step in rec.steps for e in step.events
            if e.kind is KIND.FLAME_OUT and e.likely_cut_out]


class TestTheRecordedMorning:
    def test_the_fixture_holds_every_recorded_value(self, rec):
        data = rec.data
        assert len(data["flow"]) == 122 and len(data["return"]) == 128
        assert data["flow"][0][0] == utc(6, 5, 55) and data["flow"][-1][0] < utc(6, 7, 30)
        assert data["hot_water_on"][0][:2] == [utc(6, 6, 27, 59.5), utc(6, 6, 57, 26.9)]
        assert data["zone_heating_pct"]["living"] == [
            [utc(6, 5, 55), 0], [utc(6, 6, 0, 11.2), 100], [utc(6, 7, 13, 5.4), 0]]

    def test_the_observer_sees_the_three_cut_outs(self, rec):
        seen = cut_outs_seen(rec)
        assert [(hhmm(t), peak) for t, peak in seen] == [
            ("06:27:59", 68.8125), ("07:05:05", 69.6875), ("07:10:23", 69.625)]

    def test_the_early_run_is_the_live_one(self, now_rule):
        # Live: switched on at 06:27:59, ended at the efficient point at
        # 06:57:26 (first burn 27.5 min).  The replay steps on the minute
        # between reports (the manager's own 60-s timer has another phase),
        # so the stop is seen at the 06:58:00 tick.
        (t0, start), (t1, stop) = now_rule.commands[:2]
        assert (hhmm(t0), start.reason, start.timer_s) == ("06:27:59", "early", 4500)
        assert (hhmm(t1), stop.reason) == ("06:58:00", "efficient")
        early = now_rule.finished[0]
        assert early.counts_as_reheat and early.store_estimate_c == 53.0
        assert early.first_burn_s == pytest.approx(28.0 * 60, abs=60)

    def test_with_the_2_28_0_rule_the_room_cycles_with_no_attempt(self, old_rule):
        assert [c.reason for _, c in old_rule.commands] == ["early", "efficient"]
        reheat = old_rule.ctrl.last_reheat.stopped_ts
        assert hhmm(reheat) == "06:58:00"
        # Refused for the gap alone, 7 and 12 min after the reheat.
        assert [(hhmm(t), hhmm(r)) for t, r in old_rule.ctrl.refused] == [
            ("07:05:05", "06:58:00"), ("07:10:23", "06:58:00")]

    def test_with_the_new_rule_an_attempt_starts_at_the_07_04_cut_out(self, now_rule, rec):
        seen = cut_outs_seen(rec)[1][0]
        buffers = [(t, c) for t, c in now_rule.commands if c.reason == "buffer"]
        assert [(t, c.timer_s) for t, c in buffers] == [(seen, 4500)]
        assert hhmm(seen) == "07:05:05"
        assert any(t == seen and "buffer attempt at a room's cut-out" in line
                   for t, line in now_rule.log)

    def test_after_the_attempt_starts_the_recording_is_open_loop(self, now_rule):
        # The pipes after 07:05:05 are a boiler that got no hot water: the
        # judge's verdict on them ("failed" at the 07:10 cut-out) says
        # nothing about the buffer.  What holds: the run ends by its rules,
        # hands the zone back, and no second attempt comes in the episode.
        assert [c.reason for _, c in now_rule.commands] == [
            "early", "efficient", "buffer", "buffer_failed"]
        assert now_rule.ctrl.run is None


# ----------------------------------------------------------------------
# The morning in closed loop
# ----------------------------------------------------------------------


def morning_loop(cls=C.HotWaterController, *, cyl_c=45.0, until=T(8, 7, 30)):
    """8 Dec 2026 (a Tuesday): the living room heats 06:00-07:13 from a cold
    loop, the cylinder at ``cyl_c`` after the night."""
    house = House(T(8, 5, 55), cyl_c=cyl_c, room_calls=[(T(8, 6, 0), T(8, 7, 13))])
    ctrl = morning_controller(cls, now=T(8, 5, 55))
    ctrl.last_full_cycle_ts = T(6, 7, 30)
    loop = Loop(house, ctrl)
    loop.run_to(until)
    return loop


def efficient_picture_held(loop, start, end, hold_s=60.0):
    """Rule S2's picture (flow at the setting + 1.0, gap 7.5 or less) held
    ``hold_s`` between ``start`` and ``end``: 2.28.0 ended a buffer run on it."""
    since = None
    for ts, flow, ret in loop.reports:
        if not start <= ts <= end:
            continue
        if boiler.minimum_output(flow, ret, CFG.flow_setting_c, CFG.efficient_margin_c,
                                 CFG.efficient_gap_c):
            since = ts if since is None else since
            if ts - since >= hold_s:
                return True
        else:
            since = None
    return False


class TestTheMorningInClosedLoop:
    def test_the_buffer_run_lasts_until_the_rooms_call_ends(self):
        loop = morning_loop()
        assert loop.reasons() == ["early", "efficient", "buffer", "room_call_ended"]
        (t_early, _), (t_reheat, _), (t_buffer, _), (t_end, _) = loop.commands
        assert hhmm(t_early) == "06:24:50" and hhmm(t_reheat) == "06:51:10"
        # The first room-only cut-out after the reheat, 12 min after it.
        assert hhmm(t_buffer) == "07:03:10"
        # The room's call ends at 07:13:00; the run ends after the hold
        # (240 s, longer than one Tado poll's 0).
        assert hhmm(t_end) == "07:17:00"
        early, buffer = loop.finished
        assert early.stop_reason is Reason.EFFICIENT and early.counts_as_reheat
        assert buffer.kind == "buffer" and buffer.stop_reason is Reason.ROOM_CALL_ENDED
        assert not buffer.counts_as_reheat and buffer.store_estimate_c is None
        assert loop.ctrl.last_reheat.stopped_ts == t_reheat
        assert loop.ctrl.buffer_attempts_today[-1] == (t_buffer, "success")
        assert loop.ctrl.buffer_lockout_until is None
        assert "Buffer attempt helped: 6 min without a cut-out; carries on until no room " \
               "calls, a cut-out or the cap" in loop.text()
        assert "Hot water run ends: no room has called for heat for 4 min" in loop.text()

    def test_the_buffer_run_holds_the_efficient_picture_2_28_0_stopped_on(self):
        loop = morning_loop()
        (_, _), (_, _), (t_buffer, _), (t_end, _) = loop.commands
        # Helped 6 min after the relight; S2 reads the burn from 90 s on.
        helped = [t for t, line in loop.log if line.startswith("Buffer attempt helped")][0]
        relight = helped - 360.0
        assert t_buffer < relight
        assert efficient_picture_held(loop, relight + 90.0, t_end)

    def test_no_cut_out_while_the_buffer_run_is_on(self):
        loop = morning_loop()
        (_, _), (_, _), (t_buffer, _), (t_end, _) = loop.commands
        cut = [e.ts for e in loop.events
               if e.kind is KIND.FLAME_OUT and e.likely_cut_out and t_buffer < e.ts <= t_end]
        assert cut == []
        assert loop.house.cyl_c < 62.0                      # the cylinder still took heat

    def test_with_the_2_28_0_rule_the_room_cycles_on(self):
        loop = morning_loop(Rule2280)
        assert loop.reasons() == ["early", "efficient"]
        reheat = loop.commands[1][0]
        assert [hhmm(t) for t, _ in loop.ctrl.refused] == ["07:03:10", "07:09:50"]
        assert all(t - reheat < CFG.min_gap_s for t, _ in loop.ctrl.refused)

    def test_a_full_cylinder_fails_at_its_cut_out_with_the_lockout(self):
        # The cylinder at its thermostat (62 °C): the coil takes nothing, the
        # room's burn cuts out within 6 min of the relight.
        house = House(T(8, 9, 0), cyl_c=62.0, room_calls=[(T(8, 9, 0), T(8, 10, 30))],
                      loop_c=50.0)
        ctrl = restored({"last_full_cycle_ts": T(6, 7, 30),
                         "last_reheat": reheat_summary(T(8, 8, 55)).to_dict()}, now=T(8, 9, 0))
        loop = Loop(house, ctrl)
        loop.run_to(T(8, 10, 40))
        assert loop.reasons() == ["buffer", "buffer_failed"]
        (t_buffer, _), (t_failed, _) = loop.commands
        assert t_buffer - T(8, 8, 55) < CFG.min_gap_s          # inside the old gap
        assert ctrl.buffer_lockout_until == pytest.approx(t_failed + 1800.0)
        assert "Buffer attempt failed: cut-out 5 min after the relight; no buffer attempt " \
               "for 30 min" in loop.text()
        # The room cycled on for an hour after it: no second attempt (the
        # reasons above), and the failure counts as a reheat (section 3.4).
        assert loop.finished[-1].counts_as_reheat

    def test_a_filling_cylinder_carries_the_room_until_it_takes_no_more(self):
        house = House(T(8, 9, 0), cyl_c=56.0,
                      room_calls=[(T(8, 9, 0), T(8, 10, 30)), (T(8, 11, 0), T(8, 11, 40))],
                      loop_c=50.0)
        ctrl = restored({"last_full_cycle_ts": T(6, 7, 30),
                         "last_reheat": reheat_summary(T(8, 8, 55)).to_dict()}, now=T(8, 9, 0))
        loop = Loop(house, ctrl)
        loop.run_to(T(8, 10, 40))
        assert loop.reasons() == ["buffer", "cut_out"]
        (t_buffer, _), (t_end, _) = loop.commands
        assert t_end - t_buffer > 30 * 60                       # it carried the room
        summary = loop.finished[-1]
        assert summary.stop_reason is Reason.CUT_OUT and summary.counts_as_reheat
        assert ctrl.last_reheat is summary
        assert ctrl.buffer_lockout_until == pytest.approx(t_end + 1800.0)
        assert "Hot water run ends: a cut-out with hot water on" in loop.text()
        # The room cycles on until 10:30 in the same episode: no new attempt.
        # Its next heat-up (11:00, the lockout over) gets one.
        loop.run_to(T(8, 11, 40))
        assert loop.reasons()[:3] == ["buffer", "cut_out", "buffer"]
        assert loop.commands[2][0] >= T(8, 11, 0)


# ----------------------------------------------------------------------
# The conditions, right after a reheat
# ----------------------------------------------------------------------


def after_reheat(minutes_ago=5.0, **state):
    """A bench at 09:00 with a reheat that ended ``minutes_ago``, the living
    room calling in its first heat-up episode."""
    now = T(8, 9, 0)
    state.setdefault("zones", frozenset({"living"}))
    state.setdefault("episodes", {"living": 1})
    ctrl = restored({"last_reheat": reheat_summary(now - minutes_ago * 60).to_dict()}, now=now)
    b = Bench(now, controller=ctrl, **{k: v for k, v in state.items() if k != "cfg"})
    if "cfg" in state:
        b.c.cfg = state["cfg"]
    b.step(1)
    return b


class TestTheConditionsRightAfterAReheat:
    @pytest.mark.parametrize("minutes_ago", [0.5, 5.0, 89.0, 91.0])
    def test_the_reheat_gap_is_gone(self, minutes_ago):
        b = after_reheat(minutes_ago)
        b.cut_out(30)
        assert b.reasons == ["buffer"]

    def test_the_lockout_stays(self):
        b = after_reheat()
        b.c.buffer_lockout_until = b.now + 600
        b.cut_out(30, episodes={"living": 2})
        assert b.commands == []
        b.step(600)
        b.cut_out(30, episodes={"living": 3})
        assert b.reasons == ["buffer"]

    def test_one_attempt_per_heat_up_episode_stays(self):
        b = after_reheat()
        b.cut_out(30)
        b.run_to(b.now + 600)                              # no relight: ends
        assert b.reasons == ["buffer", "buffer_no_relight"]
        b.cut_out(60)
        assert b.reasons == ["buffer", "buffer_no_relight"]
        b.run_to(b.now + CFG.buffer_min_spacing_s)         # past the spacing
        b.cut_out(60)
        assert b.reasons == ["buffer", "buffer_no_relight"]
        b.cut_out(60, episodes={"living": 2})
        assert b.reasons[-1] == "buffer"

    def test_the_spacing_after_any_buffer_run(self):
        # NOTE 7: a run the room's call ended sets no lockout; a new episode
        # right after it still waits 10 min from that end.
        b = helped_buffer_run()
        room_stops(b)
        end = b.commands[-1][0]
        assert b.reasons == ["buffer", "room_call_ended"]
        assert b.c.buffer_lockout_until is None
        b.cut_out(60, episodes={"living": 2}, zones=frozenset({"living"}))
        assert b.reasons == ["buffer", "room_call_ended"]
        b.run_to(end + CFG.buffer_min_spacing_s - 61)
        b.cut_out(60, episodes={"living": 3})
        assert b.reasons == ["buffer", "room_call_ended"]  # 599 s after the end
        b.cut_out(60, episodes={"living": 4})
        assert b.reasons[-1] == "buffer"
        saved = b.c.to_dict()
        assert saved["last_buffer_end_ts"] == end

    def test_the_spacing_survives_a_restart(self):
        b = helped_buffer_run()
        room_stops(b)
        end = b.commands[-1][0]
        ctrl = C.HotWaterController.restore(b.c.to_dict(), CFG, UTC, b.now + 60)
        b2 = Bench(b.now, controller=ctrl, zones=frozenset({"living"}),
                   episodes={"living": 2})
        b2.step(60)
        b2.cut_out(60)
        assert b2.commands == [] and b2.now < end + CFG.buffer_min_spacing_s

    def test_the_room_stop_guard_stays(self):
        b = after_reheat()
        b.cut_out(30, room_stopped=b.now + 30 - 120)
        assert b.commands == []

    def test_not_while_a_run_is_on(self):
        b = after_reheat(91.0)
        b.c.request(Kind.MANUAL, b.now)
        b.step(1)
        n = len(b.commands)
        b.cut_out(30)
        assert all(c.reason != "buffer" for _, c in b.commands[n - 1:])

    def test_not_while_the_zone_shows_heat(self):
        # The zone still shows the reheat's heat inside the hand-back's lag
        # (not yet someone else's: our ``auto`` went out a minute ago).
        b = after_reheat(1.0)
        b.c.last_command = (b.now - 60, "auto", True, None, "ok")
        b.cut_out(30, shown=True)
        assert b.commands == [] and b.c._run is None

    def test_not_while_the_previous_runs_auto_is_waiting(self):
        b = after_reheat()
        b.c._stop = C._Stop("efficient", b.now, b.now + 600, b.now + 900)
        b.cut_out(30)
        assert b.commands == []

    def test_not_while_hot_water_is_off_in_the_tado_app(self):
        b = after_reheat()
        inp = b.inputs([out(b.now + 30)])
        b.now += 30
        decision = b.c.step(dataclasses.replace(inp, now=b.now, view=b.view(),
                                                tado_held_off=True, tado_overlay_on=True))
        assert decision.command is None and b.c.phase is Phase.TADO_OFF

    def test_not_with_stale_pipes(self):
        b = after_reheat()
        b.cut_out(30, stale=True)
        assert b.commands == []

    def test_not_while_away_reduced(self):
        b = after_reheat(cfg=cfg_with(away_runs="reduced"), home=False)
        b.cut_out(30)
        assert "buffer" not in b.reasons

    def test_not_when_buffer_runs_are_off(self):
        b = after_reheat(cfg=cfg_with(buffer_enabled=False))
        b.cut_out(30)
        assert b.commands == []

    def test_a_failed_attempt_right_after_a_reheat_locks_out_and_counts(self):
        b = after_reheat(1.0)
        b.cut_out(30)
        b.burn(60, ret=60.0)
        b.cut_out(180)
        assert b.reasons == ["buffer", "buffer_failed"]
        assert b.c.buffer_lockout_until == pytest.approx(b.now + 1800.0)
        assert b.c.last_reheat.stop_reason is Reason.BUFFER_FAILED


# ----------------------------------------------------------------------
# A buffer run's stop rules
# ----------------------------------------------------------------------


def room_stops(b, **state):
    """The room's call ends (no zone calling from the next step) and the
    hold runs out: the run ends at the step 240 s after the first."""
    b.step(60, zones=frozenset(), **state)
    since = b.now
    b.run_to(since + CFG.buffer_room_end_hold_s)
    return since


def helped_buffer_run(**state):
    b = after_reheat(**state)
    b.cut_out(30)
    b.burn(60, ret=60.0)
    b.run_to(b.now + 420, ret=60.0)
    assert b.c.buffer_attempts_today[-1][1] == "success"
    return b


class TestABufferRunsStops:
    def test_s1_and_s2_are_not_read(self):
        b = helped_buffer_run()
        # The already-full picture (flow at the setting, climbing, small gap)
        # and the efficient one (flow 66, gap 6) for 20 min.
        b.run_to(b.now + 1200, flow=66.0, ret=60.0, slope=3.0)
        assert b.reasons == ["buffer"]

    def test_the_rooms_call_ends_it_after_the_hold(self):
        b = helped_buffer_run()
        b.step(60, zones=frozenset())
        since = b.now
        b.run_to(since + 180)
        assert b.reasons == ["buffer"]
        # The minute the run ends in, at the latest (2.28.5: rounded up; the
        # step that ends it comes at or after the hold's end).
        end = since + 240
        shown = hhmm(math.ceil(end / 60.0) * 60.0)[:5]
        assert b.c.phase_reason == ("buffer run: no room calls; ends at "
                                    f"{shown} unless one calls again")
        b.step(60)
        assert b.reasons == ["buffer", "room_call_ended"]
        assert b.commands[-1][0] == since + 240

    def test_the_hold_is_shown_while_the_attempt_is_still_judged(self):
        """6 Dec 2026: the second bedroom stopped calling at 18:59:57 with
        the attempt still judged; the reason read "judging the buffer
        attempt" until the verdict at 19:01:45 (2.28.5: the hold's words)."""
        b = after_reheat()
        b.cut_out(30)
        b.burn(60, ret=60.0)                              # the relight: judged for 6 min
        b.step(60, zones=frozenset())
        since = b.now
        b.step(60)
        assert b.c.buffer_attempts_today[-1][1] == "pending"
        assert b.c.phase is C.Phase.BUFFER_TRIAL
        end = since + CFG.buffer_room_end_hold_s
        shown = hhmm(math.ceil(end / 60.0) * 60.0)[:5]
        assert b.c.phase_reason == (f"buffer run: no room calls; ends at {shown} unless one "
                                    "calls again")
        b.step(60, zones=frozenset({"living"}))          # a room calls again
        assert b.c.phase_reason == "judging the buffer attempt"

    @pytest.mark.parametrize("seconds,shown", [(0.0, "09:13"), (0.5, "09:14"), (57.0, "09:14"),
                                               (59.999, "09:14")])
    def test_the_end_is_shown_as_the_minute_it_ends_in(self, seconds, shown):
        b = after_reheat()
        assert b.c._hhmm_up(T(8, 9, 13) + seconds) == shown

    def test_one_poll_at_0_does_not_end_it(self):
        b = helped_buffer_run()
        b.step(60, zones=frozenset())
        b.run_to(b.now + 180)                              # a 3-min poll at 0
        b.step(60, zones=frozenset({"living"}))
        b.step(60, zones=frozenset())                      # the hold starts again
        b.run_to(b.now + 180)
        assert b.reasons == ["buffer"]
        b.step(60, zones=frozenset({"living"}))
        b.run_to(b.now + 1800)
        assert b.reasons == ["buffer"]

    def test_the_hold_is_saved_with_the_run(self):
        b = helped_buffer_run()
        b.step(60, zones=frozenset())
        since = b.now
        saved = b.c.to_dict()
        assert saved["run"]["judge"]["room_end_since"] == since
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 60)
        b2 = Bench(b.now, controller=ctrl, zones=frozenset(), episodes={"living": 1},
                   shown=True, lit=True, flame_on=b.flame_on)
        b2.run_to(since + 180)
        assert b2.commands == []
        b2.step(60)
        assert b2.reasons == ["room_call_ended"] and b2.commands[0][0] == since + 240

    def test_a_save_without_the_hold_starts_it_again(self):
        b = helped_buffer_run()
        b.step(60, zones=frozenset())
        saved = b.c.to_dict()
        del saved["run"]["judge"]["room_end_since"]           # a 2.28.0 judge
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 60)
        b2 = Bench(b.now, controller=ctrl, zones=frozenset(), episodes={"living": 1},
                   shown=True, lit=True, flame_on=b.flame_on)
        b2.step(60)
        restart = b2.now
        b2.run_to(restart + 240)
        assert b2.reasons == ["room_call_ended"] and b2.commands[0][0] == restart + 240

    def test_another_zone_calling_carries_it_on(self):
        # Any watched zone: another room or the extra zone.
        b = helped_buffer_run()
        b.run_to(b.now + 900, zones=frozenset({"bathroom"}))
        assert b.reasons == ["buffer"]
        b.run_to(b.now + 900, zones=frozenset({"study"}))
        assert b.reasons == ["buffer"]

    def test_the_rooms_call_ending_before_the_relight_is_no_relight(self):
        b = after_reheat()
        b.cut_out(30)
        room_stops(b)
        assert b.reasons == ["buffer", "room_call_ended"]
        assert b.c.buffer_attempts_today[-1][1] == "no_relight"
        assert "Buffer attempt ended: no room calls any more" in b.text()
        assert b.c.buffer_lockout_until is None

    def test_the_rooms_call_ending_after_the_relight_inside_6_minutes_helped(self):
        b = after_reheat()
        b.cut_out(30)
        b.burn(60, ret=60.0)
        room_stops(b, ret=60.0)                            # 5 min after the relight
        assert b.reasons == ["buffer", "room_call_ended"]
        assert b.c.buffer_attempts_today[-1][1] == "success"
        assert "Buffer attempt helped: no cut-out until no room called" in b.text()

    def test_a_cut_out_and_the_rooms_end_in_one_step_is_the_cut_out(self):
        b = helped_buffer_run()
        b.cut_out(60, zones=frozenset())
        assert b.reasons == ["buffer", "cut_out"]
        assert b.c.buffer_lockout_until is not None

    def test_the_cap_ends_it(self):
        b = helped_buffer_run()
        started = b.c._run.started_ts
        b.run_to(started + 4500 + 60, flow=66.0, ret=60.0)
        assert b.reasons == ["buffer", "cap"]
        assert b.finished[-1].counts_as_reheat

    def test_other_runs_still_stop_at_the_efficient_point(self):
        b = Bench(T(8, 6, 58))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.step(120, flow=60.0, ret=45.0)
        b.run_to(b.now + 180, flow=66.0, ret=60.0)
        assert b.reasons == ["anchor", "efficient"]

    def test_a_cut_out_that_ends_another_run_starts_no_lockout(self):
        b = Bench(T(8, 6, 58), cfg=cfg_with(stop_mode="cut_out"))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)
        assert b.reasons == ["anchor", "cut_out"]
        assert b.c.buffer_lockout_until is None
        assert "Buffer run" not in b.text()

    def test_the_judge_reads_neither_rule_for_a_buffer_kind_only(self):
        assert hotwater_judge.RunJudge(CFG, "buffer", 0.0, full_cycle=False).room_buffer
        for kind in ("anchor", "early", "join", "manual", "arrival", "timed", "outside"):
            assert not hotwater_judge.RunJudge(CFG, kind, 0.0, full_cycle=False).room_buffer


class TestARestartInABufferRun:
    def test_the_run_comes_back_as_a_buffer_run_with_its_rules(self):
        b = helped_buffer_run()
        saved = b.c.to_dict()
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 30)
        b2 = Bench(b.now, controller=ctrl, zones=frozenset({"living"}),
                   episodes={"living": 1}, shown=True, lit=True, flame_on=b.flame_on)
        b2.step(30, flow=66.0, ret=60.0)
        b2.run_to(b2.now + 600, flow=66.0, ret=60.0)
        run = ctrl._run
        assert run is not None and run.kind is Kind.BUFFER and not run.full_cycle
        assert run.judge.room_buffer and b2.commands == []
        room_stops(b2)
        assert b2.reasons == ["room_call_ended"]


# ----------------------------------------------------------------------
# Bookkeeping
# ----------------------------------------------------------------------


class TestBookkeeping:
    def test_a_buffer_run_the_room_ended_is_no_reheat_and_the_next_anchor_runs(self):
        # Reheat 05:00 (120 min before 07:00: not covered); a buffer run
        # 06:20-06:40 ended by the room: the anchor still runs at 07:00.
        ctrl = restored({"last_reheat": reheat_summary(T(8, 5, 0)).to_dict()}, now=T(8, 5, 50))
        b = Bench(T(8, 5, 50), controller=ctrl, zones=frozenset({"living"}),
                  episodes={"living": 1})
        b.run_to(T(8, 5, 55))
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)
        room_stops(b)
        assert b.reasons == ["buffer", "room_call_ended"]
        assert b.c.last_reheat.stopped_ts == T(8, 5, 0)
        b.run_to(T(8, 7, 0), zones=frozenset())
        assert b.reasons[-1] == "anchor" and b.commands[-1][0] == T(8, 7, 0)

    def test_a_buffer_run_a_cut_out_ended_is_a_reheat_the_skip_rule_reads(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 5, 0)).to_dict()}, now=T(8, 5, 50))
        b = Bench(T(8, 5, 50), controller=ctrl, zones=frozenset({"living"}),
                  episodes={"living": 1})
        b.run_to(T(8, 5, 55))
        b.cut_out(60)
        b.burn(60, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)
        b.cut_out(60)
        assert b.reasons == ["buffer", "cut_out"]
        assert b.c.last_reheat.stop_reason is Reason.CUT_OUT
        assert b.c.last_reheat.store_estimate_c == 54.0
        b.run_to(T(8, 7, 5), zones=frozenset())
        assert b.reasons == ["buffer", "cut_out"]
        assert "07:00 run skipped: the reheat that ended at 06:" in b.text()

    def test_the_arrival_run_reads_the_last_reheat_not_a_room_ended_buffer(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 4, 0)).to_dict()}, now=T(8, 9, 0))
        b = Bench(T(8, 9, 0), controller=ctrl, zones=frozenset({"living"}),
                  episodes={"living": 1}, home=False)
        b.step(1)
        b.cut_out(30)
        b.burn(60, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)
        room_stops(b)
        assert b.reasons == ["buffer", "room_call_ended"]
        b.step(60, close=True)
        assert b.reasons[-1] == "arrival"

    def test_counts_as_reheat_by_how_a_buffer_run_ends(self):
        for reason, reheat in ((Reason.ROOM_CALL_ENDED, False), (Reason.CUT_OUT, True),
                               (Reason.BUFFER_FAILED, True), (Reason.CAP, True),
                               (Reason.BUFFER_NO_RELIGHT, False), (Reason.CALL_ENDED, False)):
            judge = hotwater_judge.RunJudge(CFG, "buffer", 0.0, full_cycle=False)
            judge.finish(reason, 600.0)
            assert judge.summary().counts_as_reheat is reheat, reason

    def test_the_statistics_book_an_overlay_event_and_no_saving(self):
        stats = new_stats()
        bench = StatsBench(stats, utc(10, 9, 0))
        bench.sample(0.0, calling={"Living room"})
        start = bench.now
        bench.burn(12, hw=True, ended_by="call")
        stats.on_run_summary(stats_summary("buffer", start, bench.now, "room_call_ended",
                                           reheat=False))
        bench.run(400.0)
        (event,) = stats.events()
        assert event.kind == "buffer" and event.room == "Living room"
        assert stats.today(bench.now).hw_saving_kwh == 0.0
        assert stats.runs()[0]["stop_reason"] == "room_call_ended"

    def test_a_buffer_run_never_completes_or_resets_the_full_cycle(self):
        ctrl = restored({"last_full_cycle_ts": T(6, 7, 30)}, now=T(8, 9, 0))
        b = Bench(T(8, 9, 0), controller=ctrl, zones=frozenset({"living"}),
                  episodes={"living": 1})
        b.step(1)
        b.cut_out(30)
        b.burn(60, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)
        b.cut_out(60)
        assert b.c.last_full_cycle_ts == T(6, 7, 30) and not b.c.full_cycle_pending


class TestASaveFrom2_28_0:
    def test_its_buffer_gap_is_not_read_and_not_written(self):
        now = T(8, 9, 0)
        ctrl = restored({"last_reheat": reheat_summary(now - 300).to_dict(),
                         "last_non_buffer_fail_ts": now - 300}, now=now)
        b = Bench(now, controller=ctrl, zones=frozenset({"living"}), episodes={"living": 1})
        b.step(1)
        b.cut_out(30)
        assert b.reasons == ["buffer"]
        assert "last_non_buffer_fail_ts" not in ctrl.to_dict()

    def test_a_buffer_run_it_made_the_full_cycle_carries_on_as_a_buffer_run(self):
        # 2.28.0 made a buffer attempt the cycle when one was pending.
        b = Bench(T(8, 9, 0), zones=frozenset({"living"}), episodes={"living": 1})
        b.c.full_cycle_pending = True
        b.step(1)
        b.cut_out(30)
        b.burn(60, ret=60.0)
        b.run_to(b.now + 420, ret=60.0)
        saved = b.c.to_dict()
        saved["run"]["full_cycle"] = True
        saved["run"]["timer_s"] = 7200
        saved["run"]["judge"]["full_cycle"] = True
        saved.pop("last_non_buffer_fail_ts", None)
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 30)
        run = ctrl._run
        assert run.kind is Kind.BUFFER and not run.full_cycle and not run.judge.full_cycle
        assert run.timer_s == 7200 and ctrl.full_cycle_pending
        # The resume note names the run's cap (75 min) beside its Tado timer.
        started = run.started_ts
        note = [n for n in ctrl._notes if n.startswith("Hot water: resumed a buffer run")]
        assert note == [f"Hot water: resumed a buffer run started at {hhmm(started)[:5]}, "
                        f"timer until {hhmm(started + 7200)[:5]}, its cap at "
                        f"{hhmm(started + 4500)[:5]}"]
        b2 = Bench(b.now, controller=ctrl, zones=frozenset({"living"}),
                   episodes={"living": 1}, shown=True, lit=True, flame_on=b.flame_on)
        b2.step(30)
        b2.cut_out(60)                                     # ends it, as a buffer run
        assert b2.reasons == ["cut_out"]
        assert ctrl.full_cycle_pending and ctrl.last_full_cycle_ts is None


# ----------------------------------------------------------------------
# A satisfied cylinder after a buffer run (review 7, MAJOR 2)
# ----------------------------------------------------------------------

DAY = 13            # Sunday 13 Dec 2026


def day_after(last, *, run_result="reheat", full_cycle_ts=None, now=T(DAY, 7, 55)):
    """A bench at ``now`` whose last reheat is ``last`` (a summary), the 14:00
    anchor next, the living room heating."""
    data = {"last_reheat": last.to_dict(), "last_run_result": run_result,
            "saved_ts": now, "anchor_ts": T(DAY, 14, 0), "anchor_index": 1,
            "active_since": T(DAY, 0, 0)}
    if full_cycle_ts is not None:
        data["last_full_cycle_ts"] = full_cycle_ts
    ctrl = restored(data, now=now)
    b = Bench(now, controller=ctrl, zones=frozenset({"living"}), episodes={"living": 1})
    b.step(60)
    return b


def buffer_then(b, ending):
    """A buffer attempt at the room's next cut-out that ends by ``ending``:
    "failed" (a cut-out 3 min after the relight), "cut_out" (helped, then a
    cut-out), "room" (helped, then the room's call ends)."""
    b.cut_out(60)
    b.burn(150, ret=60.0)
    if ending == "failed":
        b.cut_out(180)
    elif ending == "cut_out":
        b.run_to(b.now + 600, ret=60.0)
        b.cut_out(600)
    else:
        b.run_to(b.now + 600, ret=60.0)
        room_stops(b)
    b.run_to(b.now + 60, zones=frozenset(), lit=False)


def full_cycle_summary(ts):
    s = reheat_summary(ts, reason=Reason.FULL_CYCLE_DONE)
    s.kind = "anchor"
    return s


class TestASatisfiedCylinderAfterABufferRun:
    """The cylinder thermostat (60-65 °C) says no at the next anchor: the
    zone shows the switch-on and the boiler does not fire.  Satisfied only
    after a completed full cycle (as in 2.28.0); a buffer run's flame is the
    room's, so it neither makes the next run satisfied nor stops one after
    the full cycle from being so (review 7 MAJOR 2, delta D-BLOCKER 1)."""

    @pytest.mark.parametrize("ending", ["failed", "cut_out", "room"])
    def test_after_the_full_cycle_the_next_anchor_is_satisfied(self, ending):
        # Review 7's timeline: full cycle completed 07:50, a buffer run from
        # the room's 07:57 cut-out, the 14:00 anchor finds no flame.
        b = day_after(full_cycle_summary(T(DAY, 7, 50)), full_cycle_ts=T(DAY, 7, 50))
        buffer_then(b, ending)
        assert b.c.last_run_result == "reheat"
        b.run_to(T(DAY, 14, 25))
        assert b.reasons[-2:] == ["anchor", "no_flame"]
        assert b.finished[-1].outcome == "satisfied"
        assert not b.c.no_flame and "no_flame" not in b.c.warnings
        assert b.c.last_run_result == "satisfied"
        assert "the cylinder did not ask for heat (full cycle 6 h 30 min ago)" in b.text()

    @pytest.mark.parametrize("ending", ["failed", "cut_out"])
    def test_a_buffer_cut_out_after_the_full_cycle_still_books_its_reheat(self, ending):
        # Booked as in 2.28.0 (the skip rule, the gap, the store estimate and
        # the 12-hour check read it), but not the memory "satisfied" reads.
        b = day_after(full_cycle_summary(T(DAY, 7, 50)), full_cycle_ts=T(DAY, 7, 50))
        buffer_then(b, ending)
        assert b.c.last_reheat.kind == "buffer" and b.c.last_reheat.counts_as_reheat
        assert b.c._last_own_reheat_ts == T(DAY, 7, 50)

    def test_never_two_satisfied_in_a_row_with_buffer_runs_between(self):
        b = day_after(full_cycle_summary(T(DAY, 7, 50)), full_cycle_ts=T(DAY, 7, 50))
        b.run_to(T(DAY, 14, 25), zones=frozenset())
        assert b.finished[-1].outcome == "satisfied"
        b.run_to(T(DAY, 15, 0), zones=frozenset({"living"}), episodes={"living": 2})
        buffer_then(b, "failed")                        # a reheat, of a buffer run
        assert b.reasons[-2:] == ["buffer", "buffer_failed"]
        assert b.c.last_reheat.kind == "buffer"
        assert b.c.last_run_result == "satisfied"
        b.run_to(T(DAY, 21, 25), zones=frozenset())
        assert b.finished[-1].outcome == "no_flame" and b.c.no_flame
        assert "no_flame" in b.c.warnings

    @pytest.mark.parametrize("ending", ["failed", "cut_out"])
    def test_after_an_ordinary_reheat_a_buffer_cut_out_is_still_an_alarm_that_says_so(
            self, ending):
        # The residual case, an alarm by design: the buffer run may have
        # filled the cylinder, or its cut-out was the room's (a dead valve).
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, ending)
        cut = b.c._buffer_cut_out_ts
        b.run_to(T(DAY, 14, 25))
        assert b.finished[-1].outcome == "no_flame" and b.c.no_flame
        line = b.lines_with("the boiler did not fire")[-1]
        assert isinstance(line, C.WarningLine)
        assert line.endswith(f"; a buffer run ended at a cut-out at {hhmm(cut)[:5]}, so the "
                             "cylinder may simply be full: if the taps run hot, nothing is "
                             "wrong")

    @pytest.mark.parametrize("ending", ["room", "cap", None])
    def test_the_words_are_only_there_after_a_buffer_cut_out(self, ending):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        if ending == "cap":
            b.cut_out(60)
            b.burn(150, ret=60.0)
            b.run_to(b.c._run.started_ts + 4500 + 60, ret=60.0)
            assert b.reasons[-1] == "cap"
            b.run_to(b.now + 60, zones=frozenset(), lit=False)
        elif ending == "room":
            buffer_then(b, "room")
        b.run_to(T(DAY, 14, 25), zones=frozenset())
        assert b.finished[-1].outcome == "no_flame"
        line = b.lines_with("the boiler did not fire")[-1]
        assert line.endswith("the cylinder thermostat and the hot water zone valve")

    def test_the_words_only_within_the_age(self):
        # A cut-out more than ``satisfied_max_age_s`` (9 h) before the alarm
        # says nothing of the cylinder now: no words.
        b = day_after(reheat_summary(T(DAY, 4, 0)), now=T(DAY, 4, 5))
        buffer_then(b, "cut_out")
        cut = b.c._buffer_cut_out_ts
        b.run_to(T(DAY, 14, 25))
        assert T(DAY, 14, 20) - cut > CFG.satisfied_max_age_s
        assert b.finished[-1].outcome == "no_flame"
        line = b.lines_with("the boiler did not fire")[-1]
        assert line.endswith("the cylinder thermostat and the hot water zone valve")
        assert b.c._buffer_cut_out_ts == cut              # kept: only the words go

    def test_the_words_stay_for_a_second_alarm_within_the_age(self):
        # The field is kept when the words are shown: the Now button pressed
        # after the 14:20 alarm, no flame again at 14:50, the same cause.
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, "cut_out")
        b.run_to(T(DAY, 14, 25), zones=frozenset())
        assert b.finished[-1].outcome == "no_flame"
        b._answer(b.c.request(Kind.MANUAL, b.now))
        b.run_to(T(DAY, 14, 50), zones=frozenset())
        assert b.reasons[-2:] == ["manual", "no_flame"]
        lines = b.lines_with("the boiler did not fire")
        assert len(lines) == 2
        assert all("so the cylinder may simply be full" in line for line in lines)

    def test_the_words_name_yesterday_across_midnight(self):
        now = T(DAY, 22, 50)
        ctrl = restored({"last_reheat": reheat_summary(T(DAY, 21, 15)).to_dict(),
                         "last_run_result": "reheat", "last_full_cycle_ts": T(DAY, 7, 50),
                         "saved_ts": now, "anchor_ts": T(DAY + 1, 7, 0), "anchor_index": 0,
                         "active_since": T(DAY, 0, 0)}, now=now)
        b = Bench(now, controller=ctrl, zones=frozenset({"living"}), episodes={"living": 1})
        b.step(60)
        buffer_then(b, "cut_out")
        cut = b.c._buffer_cut_out_ts
        assert hhmm(cut) > "23:00"
        b.run_to(T(DAY + 1, 7, 25), zones=frozenset())
        assert b.reasons[-2:] == ["anchor", "no_flame"]
        line = b.lines_with("the boiler did not fire")[-1]
        assert line.endswith(f"; a buffer run ended at a cut-out at yesterday "
                             f"{hhmm(cut)[:5]}, so the cylinder may simply be full: if the "
                             "taps run hot, nothing is wrong")

    def test_a_reheat_of_another_kind_clears_the_words(self):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, "cut_out")
        assert b.c._buffer_cut_out_ts is not None
        b.run_to(T(DAY, 14, 0, 30), zones=frozenset())
        b.burn(30, flow=60.0, ret=45.0)
        b.cut_out(600)
        assert b.reasons[-1] == "cut_out" and b.c.last_run_result == "reheat"
        assert b.c._buffer_cut_out_ts is None

    def test_a_buffer_run_does_not_clear_a_standing_no_flame_warning(self):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        b.c.no_flame = True
        buffer_then(b, "cut_out")
        assert b.c.last_reheat.kind == "buffer" and b.c.no_flame
        assert "no_flame" in b.c.warnings
        # A reheat of another kind clears it.
        b.run_to(T(DAY, 14, 0, 30), zones=frozenset())
        b.burn(30, flow=60.0, ret=45.0)
        b.cut_out(600)
        assert b.reasons[-1] == "cut_out" and not b.c.no_flame
        assert "no_flame" not in b.c.warnings

    def test_a_save_with_the_warning_standing_keeps_it(self):
        ctrl = restored({"last_reheat": reheat_summary(T(DAY, 7, 15)).to_dict(),
                         "no_flame": True}, now=T(DAY, 8, 0))
        assert ctrl.no_flame and "no_flame" in ctrl.warnings_at(T(DAY, 8, 1))

    def test_a_boiler_that_dies_after_a_buffer_run(self):
        # Reheat 07:15, a buffer cut-out about 07:45, the boiler dead from
        # 10:00: as in 2.28.0, 14:20 no_flame and its warning; the 12-hour
        # check counts the buffer run's reheat (19:45), as 2.28.0 did.
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, "cut_out")
        cut_end = b.c.last_reheat.stopped_ts
        assert T(DAY, 7, 25) < cut_end < T(DAY, 7, 50)
        b.run_to(T(DAY, 14, 19))
        assert not b.c.no_flame
        b.run_to(T(DAY, 14, 21))
        assert b.finished[-1].outcome == "no_flame" and b.c.no_flame
        assert "no_reheat" not in b.c.warnings_at(cut_end + 43200 - 60)
        assert "no_reheat" in b.c.warnings_at(cut_end + 43200 + 60)

    def test_the_same_boiler_without_the_buffer_run(self):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        b.run_to(T(DAY, 14, 21), zones=frozenset())
        assert b.finished[-1].outcome == "no_flame" and b.c.no_flame
        assert "no_reheat" not in b.c.warnings_at(T(DAY, 19, 14))
        assert "no_reheat" in b.c.warnings_at(T(DAY, 19, 16))

    def test_the_memory_survives_a_restart(self):
        b = day_after(full_cycle_summary(T(DAY, 7, 50)), full_cycle_ts=T(DAY, 7, 50))
        buffer_then(b, "cut_out")
        cut = b.c._buffer_cut_out_ts
        ctrl = C.HotWaterController.restore(b.c.to_dict(), CFG, UTC, b.now + 60)
        assert ctrl._last_own_reheat_ts == T(DAY, 7, 50)
        assert ctrl._buffer_cut_out_ts == cut is not None
        assert ctrl.last_reheat.kind == "buffer"

    def test_a_2_28_0_save_whose_last_reheat_is_a_buffer_run(self):
        last = reheat_summary(T(DAY, 7, 50), reason=Reason.CUT_OUT, kind="buffer")
        ctrl = restored({"last_reheat": last.to_dict(), "last_run_result": "reheat",
                         "last_full_cycle_ts": T(DAY, 7, 50)}, now=T(DAY, 8, 0))
        assert ctrl._last_own_reheat_ts is None        # no satisfied until another reheat
        last = reheat_summary(T(DAY, 7, 50), reason=Reason.FULL_CYCLE_DONE)
        ctrl = restored({"last_reheat": last.to_dict(), "last_run_result": "reheat",
                         "last_full_cycle_ts": T(DAY, 7, 50)}, now=T(DAY, 8, 0))
        assert ctrl._last_own_reheat_ts == T(DAY, 7, 50)
        assert ctrl.to_dict()["last_own_reheat_ts"] == T(DAY, 7, 50)


class DeadValve(House):
    """The hot water zone valve (or the cylinder thermostat) never opens:
    Tado shows the switch-on, the boiler never gets a hot water call."""

    def cyl_calling(self) -> bool:
        return False


class TestADeadHotWaterValve:
    """Review 7 delta D-BLOCKER 1 (``review7/deadvalve.py``): the rooms heat
    06:00, 11:00 and 17:00, every buffer attempt sees only the room's burn
    and fails.  As in 2.28.0 the 14:00 and 21:00 anchors find no flame and
    raise the warning (``hw_no_flame``); "satisfied" never hides it."""

    def _day(self, full_cycle_ts=T(6, 7, 30)):
        rooms = [(T(8, 6, 0), T(8, 7, 13)), (T(8, 11, 0), T(8, 12, 30)),
                 (T(8, 17, 0), T(8, 18, 30))]
        house = DeadValve(T(8, 5, 0), cyl_c=50.0, room_calls=rooms, loop_c=30.0)
        ctrl = restored({"last_full_cycle_ts": full_cycle_ts,
                         "last_reheat": reheat_summary(T(7, 21, 20)).to_dict(),
                         "saved_ts": T(8, 5, 0)}, now=T(8, 5, 0))
        loop = Loop(house, ctrl)
        return loop

    def test_the_anchors_raise_the_warning_at_14_20_and_21_20(self):
        loop = self._day()
        loop.run_to(T(8, 14, 21))
        assert loop.reasons()[-2:] == ["anchor", "no_flame"]
        assert loop.finished[-1].outcome == "no_flame" and loop.ctrl.no_flame
        assert "no_flame" in loop.ctrl.warnings
        assert loop.commands[-1][0] == T(8, 14, 20)
        assert "buffer_failed" in loop.reasons()
        # The 17:10 buffer failure (the room's burn) leaves the warning up.
        loop.run_to(T(8, 17, 30))
        assert loop.reasons()[-1] == "buffer_failed" and loop.commands[-1][0] > T(8, 17, 0)
        assert loop.ctrl.no_flame and "no_flame" in loop.ctrl.warnings
        loop.run_to(T(8, 21, 21))
        assert loop.reasons()[-2:] == ["anchor", "no_flame"] and loop.commands[-1][0] == T(8, 21, 20)
        assert loop.finished[-1].outcome == "no_flame" and "no_flame" in loop.ctrl.warnings
        # The words say a buffer run ended at a cut-out: the alarm stands.
        assert "so the cylinder may simply be full" in loop.text()


# ----------------------------------------------------------------------
# The store estimate is a lower bound after a buffer run (MINOR 3)
# ----------------------------------------------------------------------


class TestTheStoreEstimateIsAMinimum:
    @pytest.mark.parametrize("ending", ["failed", "cut_out", "room"])
    def test_set_by_a_buffer_run_that_saw_a_flame(self, ending):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        assert not b.c.store_estimate_is_minimum
        buffer_then(b, ending)
        assert b.c.store_estimate_is_minimum
        assert ("The cylinder may now be hotter than the store estimate, up to its "
                "thermostat (60-65 °C): test bath water by hand") in b.text()
        assert b.c.to_dict()["store_estimate_is_minimum"] is True

    def test_the_line_comes_only_when_it_turns_on(self):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, "room")
        b.run_to(b.now + CFG.buffer_min_spacing_s, zones=frozenset({"living"}),
                 episodes={"living": 2})
        buffer_then(b, "room")
        assert b.reasons.count("buffer") == 2 and b.c.store_estimate_is_minimum
        assert len(b.lines_with("test bath water by hand")) == 1

    def test_not_by_a_buffer_run_with_no_flame(self):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        b.cut_out(60)
        b.run_to(b.now + 600)                            # no relight
        assert b.reasons[-1] == "buffer_no_relight"
        assert not b.c.store_estimate_is_minimum

    def test_cleared_by_the_next_reheat_that_books_an_estimate(self):
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, "room")
        b.run_to(T(DAY, 14, 0, 30), zones=frozenset())
        assert b.reasons[-1] == "anchor" and b.c.store_estimate_is_minimum
        b.burn(30, flow=60.0, ret=45.0)
        b.cut_out(600)
        assert b.reasons[-1] == "cut_out" and b.c.last_reheat.store_estimate_c == 54.0
        assert not b.c.store_estimate_is_minimum

    def test_a_2_28_0_save_reads_it_as_false(self):
        ctrl = restored({"last_reheat": reheat_summary(T(DAY, 7, 15)).to_dict()},
                        now=T(DAY, 8, 0))
        assert ctrl.store_estimate_is_minimum is False
        assert ctrl.to_dict()["store_estimate_is_minimum"] is False
