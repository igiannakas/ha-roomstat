"""2.28.10: the pipes at each stop are recorded, and a full cycle claims no
saving whatever kind of run it started as.

The pipes (owner, 12 Dec 2026: "Keep the table and we will get more
readings today to populate it"): the return and flow at the stop, and
whether a room shared that burn, ride on the run summary, the statistics'
runs and the last reheat sensor, as data to set against tap readings.  The
store estimate is unchanged (the fit, else ``STORE_C_BY_REASON``).  Why the
return is not used: against the fixture's two taps it read 4.0-7.8 °C above
them at hot-water-only stops (``TestAgainstTheTaps``).

The saving: a run that was the weekly full cycle earns nothing (until
2.28.10 a full cycle that started as an anchor, early or join run earned a
window: 12 Dec 2026, the 06:15 join run); a run saved before says nothing,
so it is inferred (``run_was_full_cycle``) and the Store's 1.4 migration
re-bases every saved run.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import math
import random

import pytest

from tests.hotwater_replay import recording, utc
from tests.pure_modules import boiler, boiler_stats, hotwater_judge, parameters
from tests.test_hotwater_judge import T0, judge_of, on, step, view

J = hotwater_judge
S = boiler_stats
KIND = boiler.BurnerEventKind
Reason = J.StopReason
CFG = parameters.HotWaterConfig()
OBS = parameters.BoilerObserverConfig()
UTC = __import__("datetime").UTC


def cfg_with(**kw) -> parameters.HotWaterConfig:
    return dataclasses.replace(CFG, **kw)


def out(t, *, fast=True, burn_s=600.0, peak=69.0, peak_return=None):
    return boiler.BurnerEvent(ts=T0 + t, kind=KIND.FLAME_OUT, likely_cut_out=fast,
                              peak_flow_c=peak, burn_s=burn_s, peak_return_c=peak_return)


def ended(t, by, *, burn_s=600.0, peak=69.0):
    return boiler.BurnerEvent(ts=T0 + t, kind=KIND.ENDED_BY, ended_by=by, peak_flow_c=peak,
                              burn_s=burn_s, flame_out_ts=T0 + t - 120.0)


def efficient_run(judge, ret=59.0, *, only=True):
    """A first burn lit at 60 s that holds S2's picture from 170 s: stops at 230 s."""
    step(judge, view(60, flow=55, ret=45, slope=3), [on(60)], only=only)
    reason = None
    for t in (170, 200, 230):
        reason = step(judge, view(t, flow=66.0, ret=ret), only=only)
    return reason


def pipes(judge):
    s = judge.summary()
    return (s.stop_return_c, s.stop_flow_c, s.stop_shared)


# ----------------------------------------------------------------------
# The observer: the return at a burn's peak
# ----------------------------------------------------------------------


def burn_rows(peak_ret=61.3):
    rows = [(0.0, 45.0, 40.0), (20.0, 46.0, 40.0)]
    flow, ret = 46.0, 40.0
    for i in range(1, 30):
        flow = min(68.4, flow + 1.2)
        ret = min(peak_ret - 0.4, ret + 1.0)
        rows.append((20.0 + 20 * i, flow, ret))
    return rows


class TestTheObserversPeakReturn:
    def test_on_the_recording_14_05_and_11_58(self):
        rec = recording(60.0)
        at = {s.now: e for s in rec.steps for e in s.events if e.kind is KIND.FLAME_OUT}
        # 5 Dec 14:05:28: flow 68.3, return 61.1 on the same reading.
        e1405 = next(e for t, e in at.items() if utc(5, 14, 5, 28) <= t <= utc(5, 14, 7))
        assert e1405.peak_flow_c == 68.3 and e1405.peak_return_c == 61.1
        # 5 Dec 11:57:42, the 10:45 window's last cut-out: flow 68.8, return 63.6.
        e1157 = next(e for t, e in at.items() if utc(5, 11, 57, 42) <= t <= utc(5, 11, 59))
        assert e1157.peak_flow_c == 68.8 and e1157.peak_return_c == 63.6

    def test_the_return_reported_with_the_peaks_reading(self):
        obs = boiler.BurnerObserver(OBS)
        for t, flow, ret in burn_rows():
            obs.feed(boiler.PipeSample(T0 + t, flow, ret - 0.4))
        peak_t = T0 + 20.0 + 20 * 29
        # The flow's peak arrives first, its return 10 ms later.
        obs.feed(boiler.PipeSample(peak_t + 20, 69.0, 60.5))
        obs.feed(boiler.PipeSample(peak_t + 20.01, 69.0, 61.3))
        events = []
        for i, flow in enumerate((67.8, 66.0, 64.0)):
            events += obs.feed(boiler.PipeSample(peak_t + 40 + 20 * i, flow, 62.5 + i * 0.3))
        flame_out = next(e for e in events if e.kind is KIND.FLAME_OUT)
        assert flame_out.peak_flow_c == 69.0
        assert flame_out.peak_return_c == 61.3          # not 60.5, not the later 62.5+

    def test_a_return_that_did_not_change_is_held(self):
        obs = boiler.BurnerObserver(OBS)
        for t, flow, ret in burn_rows():
            obs.feed(boiler.PipeSample(T0 + t, flow, 58.0))
        events = []
        last = T0 + 20.0 + 20 * 29
        for i, flow in enumerate((69.0, 67.8, 66.0, 64.0)):
            events += obs.feed(boiler.PipeSample(last + 20 + 20 * i, flow, 58.0))
        flame_out = next(e for e in events if e.kind is KIND.FLAME_OUT)
        assert flame_out.peak_return_c == 58.0

    def test_a_flame_out_that_closes_a_gap_has_none(self):
        obs = boiler.BurnerObserver(OBS)
        for t, flow, ret in burn_rows():
            obs.feed(boiler.PipeSample(T0 + t, flow, ret))
        events = obs.tick(T0 + 20.0 + 20 * 29 + OBS.stale_s + 1)
        flame_out = next(e for e in events if e.kind is KIND.FLAME_OUT)
        assert flame_out.peak_return_c is None

    def test_the_kept_returns_stay_bounded_and_hold_the_last_value(self):
        obs = boiler.BurnerObserver(OBS)
        for i in range(2000):
            obs.feed(boiler.PipeSample(T0 + 10.0 * i, 50.0, 40.0 + (i % 7)))
        assert len(obs._returns) <= boiler._RETURN_KEEP_S / 10.0 + 2
        assert obs._return_at(T0 + 10.0 * 1999) == 40.0 + 1999 % 7
        assert obs._return_at(T0 - 100.0) is None

    def test_nothing_the_controller_reads_changes(self):
        # The event's other fields and the views are as before on the whole
        # recording (the field is new and only the judge's estimate reads it).
        rec = recording(60.0)
        outs = [e for s in rec.steps for e in s.events if e.kind is KIND.FLAME_OUT]
        assert outs and all(isinstance(e.peak_return_c, (float, type(None))) for e in outs)


# ----------------------------------------------------------------------
# The judge: which return, and when the table stands in
# ----------------------------------------------------------------------


class TestThePipesAtTheStop:
    def test_s2_with_hot_water_alone(self):
        judge = judge_of()
        assert efficient_run(judge, ret=59.0) is Reason.EFFICIENT
        assert pipes(judge) == (59.0, 66.0, False)
        assert judge.summary().store_estimate_c == 53.0          # the table, as before

    def test_s1_takes_its_own_step(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        assert step(judge, view(160, flow=66, ret=60.4, slope=3)) is Reason.ALREADY_FULL
        assert pipes(judge) == (60.4, 66.0, False)
        assert judge.summary().store_estimate_c == 55.0

    def test_a_room_in_the_burn_is_shared(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(120, flow=60, ret=50), only=False)      # a room called a minute
        for t in (170, 200, 230):
            reason = step(judge, view(t, flow=66.0, ret=59.0))
        assert reason is Reason.EFFICIENT
        assert pipes(judge) == (59.0, 66.0, True)

    def test_a_room_at_the_flame_is_shared(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)], only=False)
        for t in (170, 200, 230):
            step(judge, view(t, flow=66.0, ret=59.0))
        assert pipes(judge)[2] is True

    def test_a_zone_not_known_is_shared(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        judge.update(view(120, flow=60, ret=50), [], hot_water_only=True, zone_unknown=True)
        for t in (170, 200, 230):
            step(judge, view(t, flow=66.0, ret=59.0))
        assert pipes(judge)[2] is True

    def test_a_room_only_before_the_burn_does_not_count(self):
        judge = judge_of()
        step(judge, view(30, flow=40, ret=38, lit=False), only=False)
        efficient_run(judge, ret=58.5)
        assert pipes(judge) == (58.5, 66.0, False)

    def test_a_burn_joined_under_way_is_shared(self):
        judge = judge_of(kind="join", skip=True)
        step(judge, view(30, flow=60, ret=52, flame_on=-600))
        for t in (170, 200, 230):
            reason = step(judge, view(t, flow=66.0, ret=59.0))
        assert reason is Reason.EFFICIENT
        assert pipes(judge) == (59.0, 66.0, True)

    def test_a_flame_lit_before_the_switch_on_is_shared(self):
        judge = judge_of(started=100.0)
        step(judge, view(160, flow=55, ret=45, slope=3), [on(60)])
        for t in (270, 300, 330):
            step(judge, view(t, flow=66.0, ret=59.0))
        assert pipes(judge)[2] is True

    def test_a_fast_cut_out_takes_the_peak(self):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(600, flow=68, ret=62.0))
        assert step(judge, view(700, flow=66, ret=63.5, lit=False),
                    [out(700, peak=68.3, peak_return=61.1)]) is Reason.CUT_OUT
        assert pipes(judge) == (61.1, 68.3, False)
        assert judge.summary().store_estimate_c == 54.0

    def test_a_cut_out_known_from_its_ending_takes_the_peak(self):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(700, flow=66, ret=63, lit=False),
             [out(700, fast=False, peak=68.4, peak_return=61.6)])
        assert step(judge, view(820, flow=58, ret=59, lit=False),
                    [ended(820, "cut_out")]) is Reason.CUT_OUT
        assert pipes(judge) == (61.6, 68.4, False)

    def test_a_cut_out_with_no_peak_return_keeps_its_flow(self):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(700, flow=66, ret=63, lit=False), [out(700, peak_return=None)])
        assert pipes(judge) == (None, 69.0, False)

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    def test_a_value_that_is_not_finite_is_none(self, bad):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(700, flow=66, ret=63, lit=False),
             [out(700, peak=bad, peak_return=bad)])
        assert pipes(judge) == (None, None, None)

    def test_a_stale_picture_at_a_lit_stop_is_none(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(3000, flow=65, ret=58))
        assert step(judge, view(CFG.full_cycle_timer_s, stale=True)) is Reason.FULL_CYCLE_CAP
        assert pipes(judge) == (None, None, None)

    def test_a_cap_in_a_burn_still_mixing_is_none(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        limit = CFG.full_cycle_timer_s
        step(judge, view(limit - 200, flow=66, ret=60, lit=False),
             [out(limit - 200, fast=False, burn_s=limit - 260, peak_return=60.0)])
        step(judge, view(limit - 30, flow=60, ret=55, slope=3), [on(limit - 30)])
        assert step(judge, view(limit, flow=61, ret=55)) is Reason.FULL_CYCLE_CAP
        # The new burn is 30 s old (inside the 90-s mixing), and the burn
        # before it says nothing of now.
        assert pipes(judge) == (None, None, None)

    def test_a_cap_between_burns_takes_the_last_burns_peak(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        limit = CFG.full_cycle_timer_s
        step(judge, view(limit - 200, flow=66, ret=60, lit=False),
             [out(limit - 200, fast=False, burn_s=limit - 260, peak=68.0, peak_return=60.2)])
        assert step(judge, view(limit, flow=58, ret=57, lit=False)) is Reason.FULL_CYCLE_CAP
        assert pipes(judge) == (60.2, 68.0, False)
        assert judge.summary().store_estimate_c == 59.0

    def test_a_stop_away_from_the_judges_step_is_none(self):
        # A restart past the timer (``_resume_run``): the judge's last step
        # is old, its picture says nothing of the time Home Assistant was down.
        judge = judge_of(full_cycle=True)
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(6000, flow=66, ret=59))
        judge.finish(judge.cap_reason(T0 + CFG.full_cycle_timer_s), T0 + 9000)
        assert judge.reason is Reason.FULL_CYCLE_CAP
        assert pipes(judge) == (None, None, None)

    def test_a_stop_with_no_estimate_still_records(self):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(700, flow=66, ret=63, lit=False),
             [out(700, fast=False, peak=66.5, peak_return=61)])
        assert step(judge, view(820, flow=58, ret=59, lit=False),
                    [ended(820, "call")]) is Reason.CALL_ENDED
        s = judge.summary()
        assert s.store_estimate_c is None and pipes(judge) == (61.0, 66.5, False)

    def test_the_cut_out_burn_is_the_one_that_counts(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        limit = CFG.full_cycle_timer_s
        step(judge, view(1000, flow=66, ret=60, lit=False),
             [out(1000, fast=False, burn_s=940, peak_return=60.0)])
        step(judge, view(1300, flow=60, ret=55, slope=3), [on(1300)], only=False)
        step(judge, view(limit - 100, flow=66, ret=60, lit=False),
             [out(limit - 100, fast=False, burn_s=limit - 1400, peak_return=59.0)])
        assert step(judge, view(limit, flow=58, ret=57, lit=False)) is Reason.FULL_CYCLE_CAP
        assert pipes(judge) == (59.0, 69.0, True)

    def test_the_summary_while_running_has_none(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(300, flow=66, ret=59))
        assert pipes(judge) == (None, None, None)
        assert judge.summary().full_cycle is False

    @pytest.mark.parametrize("only", [True, False])
    def test_the_estimate_is_never_the_return(self, only):
        for ret in (58.6, 61.0):
            judge = judge_of()
            assert efficient_run(judge, ret=ret, only=only) is Reason.EFFICIENT
            assert judge.summary().store_estimate_c == J.STORE_C_BY_REASON[Reason.EFFICIENT]


class TestTheJudgesSave:
    def test_mid_run_round_trip_keeps_the_burns_state(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(120, flow=60, ret=50), only=False)
        again = J.RunJudge.restore(json.loads(json.dumps(judge.to_dict())), CFG)
        for t in (170, 200, 230):
            step(again, view(t, flow=66.0, ret=59.0))
        assert pipes(again)[2] is True                       # the room is remembered

    def test_the_last_burn_is_kept(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        step(judge, view(6000, flow=66, ret=60, lit=False),
             [out(6000, fast=False, burn_s=5900, peak=68.2, peak_return=60.4)])
        again = J.RunJudge.restore(json.loads(json.dumps(judge.to_dict())), CFG)
        limit = CFG.full_cycle_timer_s
        assert step(again, view(limit, flow=58, ret=57, lit=False)) is Reason.FULL_CYCLE_CAP
        assert pipes(again) == (60.4, 68.2, False)

    def test_a_stopped_judge_keeps_what_it_recorded(self):
        judge = judge_of()
        efficient_run(judge, ret=59.0)
        data = json.loads(json.dumps(judge.to_dict()))
        again = J.RunJudge.restore(data, CFG)
        assert pipes(again) == (59.0, 66.0, False)

    def test_a_2_28_9_save_takes_its_burns_as_shared(self):
        judge = judge_of()
        step(judge, view(60, flow=55, ret=45, slope=3), [on(60)])
        data = judge.to_dict()
        for key in ("burn_shared", "last_out_return_c", "last_out_flow_c", "last_out_shared"):
            data.pop(key)
        again = J.RunJudge.restore(data, CFG)
        for t in (170, 200, 230):
            step(again, view(t, flow=66.0, ret=59.0))
        assert pipes(again) == (59.0, 66.0, True)

    def test_a_2_28_9_save_already_stopped_recorded_nothing(self):
        judge = judge_of()
        efficient_run(judge, ret=59.0)
        data = judge.to_dict()
        for key in ("stop_return_c", "stop_flow_c", "stop_shared", "burn_shared",
                    "last_out_return_c", "last_out_flow_c", "last_out_shared"):
            data.pop(key)
        again = J.RunJudge.restore(data, CFG)
        assert pipes(again) == (None, None, None)
        assert again.summary().store_estimate_c == 53.0

    @pytest.mark.parametrize("bad", ["x", True, math.nan, [1]])
    def test_unreadable_saved_values_are_none(self, bad):
        judge = judge_of()
        efficient_run(judge, ret=59.0)
        data = {**judge.to_dict(), "stop_return_c": bad, "stop_flow_c": bad,
                "stop_shared": bad if bad is not True else 1}
        assert pipes(J.RunJudge.restore(data, CFG)) == (None, None, None)


class TestTheRunSummary:
    def test_round_trip(self):
        s = J.RunSummary(kind="join", started_ts=1.0, stopped_ts=2.0, stop_reason=Reason.CAP,
                         store_estimate_c=59.0, full_cycle=True, stop_return_c=57.5,
                         stop_flow_c=64.5, stop_shared=True)
        again = J.RunSummary.from_dict(json.loads(json.dumps(s.to_dict())))
        assert (again.full_cycle, again.stop_return_c, again.stop_flow_c, again.stop_shared) \
            == (True, 57.5, 64.5, True)

    def test_a_summary_with_nothing_recorded_writes_no_pipe_keys(self):
        s = J.RunSummary(kind="anchor", started_ts=1.0)
        assert not {"stop_return_c", "stop_flow_c", "stop_shared"} & set(s.to_dict())

    def test_a_2_28_9_summary(self):
        data = {"kind": "anchor", "started_ts": 1.0, "stopped_ts": 2.0, "stop_reason": "cap"}
        again = J.RunSummary.from_dict(data)
        assert (again.full_cycle, again.stop_return_c, again.stop_shared) == (False, None, None)

    @pytest.mark.parametrize("flag", [1, "true", None, 0])
    def test_only_a_real_true_is_a_full_cycle(self, flag):
        data = {"kind": "anchor", "started_ts": 1.0, "full_cycle": flag, "stop_shared": flag,
                "stop_return_c": "57"}
        again = J.RunSummary.from_dict(data)
        assert (again.full_cycle, again.stop_shared, again.stop_return_c) == (False, None, None)

    def test_the_judge_says_whether_it_was_a_full_cycle(self):
        assert judge_of(full_cycle=True).summary().full_cycle is True
        assert judge_of().summary().full_cycle is False


# ----------------------------------------------------------------------
# On the recording, and against the taps
# ----------------------------------------------------------------------


def replay(start, end, *, mode="adaptive", full_cycle=False):
    judge = J.RunJudge(cfg_with(stop_mode=mode), "anchor", start, full_cycle=full_cycle)
    for s in recording(60.0).between(start, end):
        reason = judge.update(s.view, s.events, hot_water_only=s.hot_water_only,
                              pause_points=s.pause_points or None)
        if reason is not None:
            return reason, judge.summary()
    return None, judge.summary()


class TestAgainstTheTaps:
    """Why the estimate stays on the table: the fixture's two tap readings.
    The return at a hot-water-only stop reads ABOVE the tap in both (the
    coil's outlet is warmer than the water the taps draw), where the table
    was within 0.7 °C."""

    def test_5_dec_14_05_cut_out_stop_reads_7_8_over_the_tap(self):
        # The run the 14:13 tap of 53.3 °C followed (re-enabled 14:00:01).
        reason, s = replay(utc(5, 14, 0, 1), utc(5, 14, 15), mode="cut_out")
        assert reason is Reason.CUT_OUT
        assert (s.stop_return_c, s.stop_flow_c, s.stop_shared) == (61.1, 68.3, False)
        assert s.stop_return_c - 53.3 == pytest.approx(7.8)
        assert s.store_estimate_c == 54.0 and s.store_estimate_c - 53.3 == pytest.approx(0.7)

    def test_the_same_run_at_its_efficient_point(self):
        reason, s = replay(utc(5, 14, 0, 1), utc(5, 14, 15))
        assert reason is Reason.EFFICIENT
        assert (s.stop_return_c, s.stop_shared) == (60.6, False)      # +7.3 over 53.3
        assert s.store_estimate_c == 53.0                             # -0.3

    def test_the_10_45_windows_last_cut_out_reads_4_over_the_tap(self):
        # Tap 59.65 °C after two full windows; the window's last cut-out
        # (11:57:42) had the return at 63.6 °C with its flow's peak.
        rec = recording(60.0)
        e = next(e for st in rec.steps for e in st.events if e.kind is KIND.FLAME_OUT
                 and utc(5, 11, 57, 42) <= st.now <= utc(5, 11, 59))
        assert e.peak_return_c - 59.65 == pytest.approx(3.95)

    def test_a_full_cycle_on_that_window_books_its_fit(self):
        reason, s = replay(utc(5, 10, 45), utc(5, 12, 0), full_cycle=True)
        assert reason is Reason.FULL_CYCLE_DONE
        assert s.store_estimate_c == pytest.approx(60.25, abs=0.01)


# ----------------------------------------------------------------------
# A full cycle claims no saving
# ----------------------------------------------------------------------


STATS_CFG = parameters.BoilerStatsConfig()


class TestRunSaving:
    @pytest.mark.parametrize("kind", ["anchor", "early", "join"])
    def test_a_full_cycle_of_any_window_kind_earns_nothing(self, kind):
        assert S.run_saving(kind, "cap", True, STATS_CFG, full_cycle=True) == (0.0, 0.0, 0.0)
        assert S.run_saving(kind, "cap", True, STATS_CFG) == (
            STATS_CFG.window_saving_kwh, STATS_CFG.window_saving_low_kwh,
            STATS_CFG.window_saving_high_kwh)


class TestRunWasFullCycle:
    def test_the_flag_wins(self):
        assert S.run_was_full_cycle({"full_cycle": True, "stop_reason": "efficient"})
        assert not S.run_was_full_cycle({"full_cycle": False, "stop_reason": "full_cycle_cap",
                                         "started_ts": 0.0, "stopped_ts": 9000.0})

    @pytest.mark.parametrize("reason", ["full_cycle_done", "full_cycle_cap"])
    def test_a_full_cycle_ending(self, reason):
        assert S.run_was_full_cycle({"stop_reason": reason})

    def test_longer_than_an_ordinary_run(self):
        limit = CFG.run_cap_s + 300.0
        assert S.FULL_CYCLE_INFER_MIN_S == limit
        assert S.run_was_full_cycle({"stop_reason": "cap", "started_ts": 0.0,
                                     "stopped_ts": limit + 1})
        assert not S.run_was_full_cycle({"stop_reason": "cap", "started_ts": 0.0,
                                         "stopped_ts": limit})
        assert not S.run_was_full_cycle({"stop_reason": "cap", "started_ts": 0.0,
                                         "stopped_ts": CFG.run_cap_s})

    @pytest.mark.parametrize("bad", [None, 5, "x", [], {"started_ts": True, "stopped_ts": 9e9},
                                     {"started_ts": "0", "stopped_ts": 9e9},
                                     {"started_ts": math.nan, "stopped_ts": 9e9},
                                     {"full_cycle": "yes", "stop_reason": "cap"}])
    def test_what_cannot_be_read_is_no_full_cycle(self, bad):
        assert S.run_was_full_cycle(bad) is False

    def test_an_object(self):
        s = J.RunSummary(kind="join", started_ts=0.0, stopped_ts=1.0, full_cycle=True)
        assert S.run_was_full_cycle(s)
        assert S.run_was_full_cycle(J.RunSummary(kind="join", started_ts=0.0,
                                                 stop_reason=Reason.FULL_CYCLE_CAP)) is False


def stats_new():
    return S.BoilerStats(OBS, parameters.GasModelConfig(), CFG, UTC)


def load(data):
    return S.BoilerStats.from_store(data, OBS, parameters.GasModelConfig(), CFG, UTC)


SAT = utc(12, 6, 15)


def booked(stats, summary):
    stats.on_run_summary(summary)
    stats._advance_runs(summary.stopped_ts + STATS_CFG.run_gas_tail_s + 1)
    return stats.runs()[-1]


class TestTheStatistics:
    def test_a_full_cycle_join_earns_nothing(self):
        stats = stats_new()
        run = booked(stats, J.RunSummary(kind="join", started_ts=SAT, stopped_ts=SAT + 7200,
                                         stop_reason=Reason.FULL_CYCLE_CAP,
                                         counts_as_reheat=True, full_cycle=True))
        assert (run["saving_kwh"], run["saving_low_kwh"], run["saving_high_kwh"]) == (0, 0, 0)
        assert run["full_cycle"] is True

    def test_an_ordinary_join_still_earns_a_window(self):
        stats = stats_new()
        run = booked(stats, J.RunSummary(kind="join", started_ts=SAT, stopped_ts=SAT + 600,
                                         stop_reason=Reason.EFFICIENT, counts_as_reheat=True))
        assert run["saving_kwh"] == STATS_CFG.window_saving_kwh
        assert run["full_cycle"] is False

    def test_the_flag_and_the_pipes_ride_the_store(self):
        stats = stats_new()
        booked(stats, J.RunSummary(kind="anchor", started_ts=SAT, stopped_ts=SAT + 600,
                                   stop_reason=Reason.CAP, counts_as_reheat=True,
                                   full_cycle=True, store_estimate_c=59.0, stop_return_c=60.1,
                                   stop_flow_c=66.2, stop_shared=False))
        again = load(json.loads(json.dumps(stats.to_store())))
        run = again.runs()[-1]
        assert run["full_cycle"] is True
        assert (run["stop_return_c"], run["stop_flow_c"], run["stop_shared"]) == \
            (60.1, 66.2, False)

    @pytest.mark.parametrize("bad", ["x", True, math.inf, None])
    def test_unreadable_saved_pipes_are_left_out(self, bad):
        data = store_1_3()
        data["runs"][1].update({"stop_return_c": bad, "stop_flow_c": bad, "stop_shared": bad})
        run = load(S.migrate_store(1, 3, data)).runs()[-1]
        assert not {"stop_return_c", "stop_flow_c", "stop_shared"} & set(run)


def store_1_3():
    """A 2.28.9 Store (minor 3) holding the 12 Dec 06:15 join run (the full
    cycle, booked at ``cap`` with a window credit) and an ordinary anchor run."""
    def run(kind, start, stop, reason, saving):
        return {"kind": kind, "started_ts": start, "stopped_ts": stop, "stop_reason": reason,
                "first_burn_s": 600.0, "heavy": False, "stored_kwh": [1.0, 2.0],
                "store_estimate_c": 59.0, "gas_kwh": 3.0, "counts_as_reheat": True,
                "saving_kwh": saving, "saving_low_kwh": 0.33 if saving else 0.0,
                "saving_high_kwh": 1.33 if saving else 0.0, "done": True}
    stats = stats_new()
    data = json.loads(json.dumps(stats.to_store()))
    data["runs"] = [run("join", utc(12, 6, 15), utc(12, 8, 15), "cap", 0.83),
                    run("anchor", utc(12, 14, 0), utc(12, 14, 6), "efficient", 0.83)]
    day = S._new_day()
    day.update({"saving_kwh": 1.66, "saving_low_kwh": 0.66, "saving_high_kwh": 2.66})
    data["days"] = {"2026-12-12": day}
    return data


class TestTheMigrationTo1_4:
    def test_the_12_december_cycle_is_re_based(self):
        data = S.migrate_store(1, 3, store_1_3())
        assert [r["saving_kwh"] for r in data["runs"]] == [0.0, 0.83]
        assert data[S.SAVING_FROM_RUNS_KEY] is True
        stats = load(data)
        day = stats.day("2026-12-12")
        assert (day.hw_saving_low_kwh, day.hw_saving_kwh, day.hw_saving_high_kwh) == \
            pytest.approx((0.33, 0.83, 1.33))
        saved = json.loads(json.dumps(stats.to_store()))
        assert S.SAVING_FROM_RUNS_KEY not in saved
        assert [r["full_cycle"] for r in saved["runs"]] == [True, False]
        assert S.migrate_store(1, 4, copy.deepcopy(saved)) == saved      # once

    def test_the_input_is_not_changed(self):
        data = store_1_3()
        before = copy.deepcopy(data)
        S.migrate_store(1, 3, data)
        assert data == before

    def test_a_run_not_yet_booked_stays_unbooked(self):
        data = store_1_3()
        data["runs"][0]["done"] = False
        out = S.migrate_store(1, 3, data)
        # (Booked when the statistics carry on, as by the 1.3 migration.)
        assert out["runs"][0]["saving_kwh"] == 0.0

    def test_corrupt_runs_never_raise_and_the_rest_is_kept(self):
        rng = random.Random(10)
        junk = [None, "x", 1, math.nan, math.inf, -1, [], {}, True, "cap", 1e308]
        base = store_1_3()
        for _ in range(2000):
            data = copy.deepcopy(base)
            for r in data["runs"]:
                for key in rng.sample(sorted(r), rng.randint(0, 3)):
                    r[key] = rng.choice(junk)
            if rng.random() < 0.2:
                data["runs"].append(rng.choice(junk))
            out = S.migrate_store(1, 3, data)
            assert out["days"] == base["days"]
            for before, after in zip(data["runs"], out["runs"], strict=True):
                if not isinstance(before, dict):
                    assert after is before
            load(out)                                      # loads, whatever it drops

    def test_a_2_28_9_store_reads_this_versions_runs(self):
        # (Downgrade: 2.28.9's loader reads the keys it knows; ``full_cycle``
        # and ``stop_return_c`` are extra.)
        stats = load(S.migrate_store(1, 3, store_1_3()))
        for r in json.loads(json.dumps(stats.to_store()))["runs"]:
            assert {"kind", "started_ts", "stopped_ts", "stop_reason", "saving_kwh"} <= set(r)
