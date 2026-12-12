"""The run judges (hotwater_judge.py): when a hot water run stops and whether a
buffer attempt helped.

Replay tests drive the burner observer over the recorded pipes of 4-5 Dec 2026
(``tests/hotwater_replay.py``) with the zones the Tado heating % shows calling;
synthetic tests build the observer's views and events by hand.  The judge
replays use a 10-s tick, the grid of the design's sweeps; one test shows what
the manager's 60-s tick adds.
"""
from __future__ import annotations

import dataclasses
import math

import pytest

from tests.hotwater_replay import recording, utc
from tests.pure_modules import boiler, hotwater_judge, parameters

J = hotwater_judge
KIND = boiler.BurnerEventKind
CFG = parameters.HotWaterConfig()
Reason = J.StopReason


def cfg_with(**kw) -> parameters.HotWaterConfig:
    return dataclasses.replace(CFG, **kw)


def replay_judge(start, end, *, full_cycle=False, skip=False, cfg=CFG, tick=10.0, kind="anchor"):
    """The judge started at ``start`` and fed every step to ``end``:
    (reason, time it stopped, judge)."""
    judge = J.RunJudge(cfg, kind, start, full_cycle=full_cycle, skip_already_full=skip)
    for step in recording(tick).between(start, end):
        reason = judge.update(step.view, step.events, hot_water_only=step.hot_water_only,
                              pause_points=step.pause_points)
        if reason is not None:
            return reason, step.now, judge
    return None, None, judge


# The recorded first burns: the command, the flame, the top of the first
# burn's fall (the recording's cut-out) and the sweep's minutes before it.
RUNS = {
    "10:45": (utc(5, 10, 45), utc(5, 10, 45, 56), utc(5, 10, 51, 16)),
    "18:45": (utc(4, 18, 45), utc(4, 18, 46, 40), utc(4, 19, 7, 10)),
    "02:45": (utc(5, 2, 45), utc(5, 2, 45, 49), utc(5, 3, 5, 28)),
    "lunch": (utc(4, 12, 39), utc(4, 12, 38, 17), utc(4, 12, 53, 47)),
    "13:00": (utc(5, 13, 0), utc(5, 13, 0, 23), utc(5, 13, 58, 50)),
    "14:02": (utc(5, 14, 0, 30), utc(5, 14, 1, 49), utc(5, 14, 5, 28)),
}
END = {"10:45": utc(5, 12, 0), "18:45": utc(4, 20, 0), "02:45": utc(5, 4, 0),
       "lunch": utc(4, 13, 6), "13:00": utc(5, 14, 2), "14:02": utc(5, 14, 10)}
# The design's sweep (section 3.3): minutes before the cut-out.
SWEEP = {"18:45": 6.2, "02:45": 4.3, "lunch": 3.8}


# ---------------------------------------------------------------------------
# stored_kwh
# ---------------------------------------------------------------------------

class TestStoredKwh:
    TABLE = [(5, 0.36), (10, 0.75), (15, 1.17), (20, 1.60), (25, 2.08), (30, 2.63),
             (40, 4.02), (58.5, 7.60)]

    @pytest.mark.parametrize("minutes,upper", TABLE)
    def test_matches_the_design_table(self, minutes, upper):
        lower, up = J.stored_kwh(minutes * 60, CFG)
        assert up == pytest.approx(upper)
        assert lower == pytest.approx(upper * 0.55)

    def test_interpolates_between_the_points(self):
        lower, upper = J.stored_kwh(12.5 * 60, CFG)
        assert upper == pytest.approx((0.75 + 1.17) / 2)
        assert lower == pytest.approx(upper * 0.55)

    def test_a_joint_first_burn_of_24_minutes_is_the_design_example(self):
        # "first burn 24 min, about 1.1-2.0 kWh stored" (section 5.6)
        lower, upper = J.stored_kwh(24 * 60, CFG)
        assert (round(lower, 1), round(upper, 1)) == (1.1, 2.0)

    def test_beyond_the_table_is_a_full_cylinder(self):
        assert J.stored_kwh(75 * 60, CFG)[1] == pytest.approx(7.60)

    @pytest.mark.parametrize("bad", [0.0, -5.0, math.nan, math.inf])
    def test_nothing_stored_in_no_time(self, bad):
        assert J.stored_kwh(bad, CFG) == (0.0, 0.0)

    def test_uses_the_configured_factor(self):
        assert J.stored_kwh(600, cfg_with(stored_kwh_lower_factor=0.5))[0] == pytest.approx(0.375)


# ---------------------------------------------------------------------------
# Everyday runs on the recording
# ---------------------------------------------------------------------------

class TestEverydayRunsOnTheRecording:
    def test_10_45_full_cylinder_is_already_full_at_3_2_minutes(self):
        start, flame, _ = RUNS["10:45"]
        reason, at, judge = replay_judge(start, END["10:45"])
        assert reason is Reason.ALREADY_FULL
        assert (at - flame) / 60 == pytest.approx(3.2, abs=0.5)
        summary = judge.summary()
        assert summary.counts_as_reheat and not summary.heavy
        assert summary.store_estimate_c == J.STORE_C_BY_REASON[Reason.ALREADY_FULL]

    def test_14_02_the_hot_loop_start_is_caught_by_the_efficient_stop_2_5_minutes_in(self):
        # The flow starts from the room's hot loop (59.5 °C) and S1's test
        # holds only 49-80 s after the flame: inside the first 90 s that the
        # rule ignores.  S2 holds the cylinder as full 2.5 min in, against the
        # cut-out at 4.3.
        start, flame, peak = RUNS["14:02"]
        reason, at, _ = replay_judge(start, END["14:02"])
        assert reason is Reason.EFFICIENT
        assert 120 <= at - flame <= 180
        assert at < peak

    def test_14_02_is_already_full_within_2_minutes_with_a_45_second_guard(self):
        start, flame, _ = RUNS["14:02"]
        reason, at, _ = replay_judge(start, END["14:02"], cfg=cfg_with(full_ignore_s=45.0))
        assert reason is Reason.ALREADY_FULL
        assert at - flame <= 120

    @pytest.mark.parametrize("label", ["18:45", "02:45", "lunch"])
    def test_light_runs_stop_at_the_efficient_point_of_the_sweep(self, label):
        start, flame, peak = RUNS[label]
        reason, at, judge = replay_judge(start, END[label])
        assert reason is Reason.EFFICIENT
        assert at == pytest.approx(peak - SWEEP[label] * 60, abs=30)
        assert not judge.heavy
        summary = judge.summary()
        assert summary.counts_as_reheat
        assert summary.stop_reason is Reason.EFFICIENT
        assert summary.first_burn_s == pytest.approx(at - judge.first_on_ts)
        assert summary.stored_kwh == J.stored_kwh(summary.first_burn_s, CFG)

    def test_with_the_managers_60_second_tick_the_stop_is_at_most_a_minute_late(self):
        start, _, peak = RUNS["02:45"]
        reason, at, _ = replay_judge(start, END["02:45"], tick=60.0)
        assert reason is Reason.EFFICIENT
        assert 0 <= at - (peak - SWEEP["02:45"] * 60) <= 60

    @pytest.mark.parametrize("label", ["18:45", "02:45", "lunch"])
    def test_conservative_stops_at_the_cut_out_on_the_light_runs(self, label):
        start, _, peak = RUNS[label]
        reason, at, _ = replay_judge(start, END[label], cfg=cfg_with(stop_mode="conservative"))
        assert reason is Reason.CUT_OUT
        assert 0 <= at - peak <= 50.5

    @pytest.mark.parametrize("label", ["10:45", "18:45", "02:45", "lunch"])
    def test_cut_out_mode_stops_within_50_s_of_the_peak(self, label):
        start, _, peak = RUNS[label]
        reason, at, judge = replay_judge(start, END[label], cfg=cfg_with(stop_mode="cut_out"))
        assert reason is Reason.CUT_OUT
        assert 0 <= at - peak <= 50.5
        assert judge.summary().counts_as_reheat

    def test_reheat_from_empty_is_not_stopped_early_in_adaptive_mode(self):
        start, flame, peak = RUNS["13:00"]
        reason, at, judge = replay_judge(start, END["13:00"])
        assert reason is Reason.CUT_OUT
        # The one-off automation ended this burn at 68.4 °C and the next
        # report came 80 s later, so the flame-out is read late.
        assert at - peak == pytest.approx(80, abs=30)
        assert judge.heavy
        summary = judge.summary()
        assert summary.heavy and summary.first_burn_s / 60 == pytest.approx(58.5, abs=0.2)
        assert summary.stored_kwh == pytest.approx((7.6 * 0.55, 7.6), abs=0.1)

    def test_reheat_from_empty_is_stopped_at_43_7_minutes_in_efficient_mode(self):
        start, flame, _ = RUNS["13:00"]
        reason, at, _ = replay_judge(start, END["13:00"], cfg=cfg_with(stop_mode="efficient"))
        assert reason is Reason.EFFICIENT
        assert (at - flame) / 60 == pytest.approx(43.7, abs=0.5)

    def test_reheat_from_empty_is_stopped_at_47_5_minutes_in_conservative_mode(self):
        # The sweep's conservative line: 11.0 min before the 58.5-min cut-out.
        start, flame, _ = RUNS["13:00"]
        reason, at, _ = replay_judge(start, END["13:00"], cfg=cfg_with(stop_mode="conservative"))
        assert reason is Reason.EFFICIENT
        assert (at - flame) / 60 == pytest.approx(47.5, abs=0.5)

    def test_skip_already_full_leaves_s1_out(self):
        start, flame, _ = RUNS["10:45"]
        reason, at, _ = replay_judge(start, END["10:45"], skip=True)
        # S2 still holds the full cylinder after S1's moment.
        assert reason is Reason.EFFICIENT
        assert at - flame > 3.3 * 60

    def test_a_flame_out_before_the_run_is_not_the_runs_cut_out(self):
        # 4 Dec 12:21:38 ended by the call at 12:25; a run switched on at
        # 12:26 sees that burn's flame-out and ending (up to 120 s later) and
        # ignores them: the first thing it stops for is its own missing flame.
        reason, at, judge = replay_judge(utc(4, 12, 25, 20), utc(4, 12, 37))
        assert reason is Reason.NO_FLAME
        assert at - utc(4, 12, 25, 20) == pytest.approx(600, abs=15)
        assert judge.first_on_ts is None


class TestFullCycleOnTheRecording:
    @pytest.mark.parametrize("label,done", [
        ("02:45", utc(5, 3, 53, 55)), ("10:45", utc(5, 11, 42, 48)), ("18:45", utc(4, 20, 0, 4)),
    ])
    def test_completes_at_the_first_five_minute_hot_water_only_pause(self, label, done):
        start, _, _ = RUNS[label]
        reason, at, judge = replay_judge(start, END[label], full_cycle=True)
        assert reason is Reason.FULL_CYCLE_DONE
        assert at == pytest.approx(done, abs=60)
        summary = judge.summary()
        assert summary.counts_as_reheat
        # The pause's fit (57-60 °C) stands for the store.
        assert 55.0 <= summary.store_estimate_c <= 62.0

    def test_the_first_cut_out_does_not_stop_it(self):
        start, _, peak = RUNS["02:45"]
        judge = J.RunJudge(CFG, "full_cycle", start, full_cycle=True)
        for step in recording(10.0).between(start, peak + 600):
            assert judge.update(step.view, step.events, hot_water_only=step.hot_water_only,
                                pause_points=step.pause_points) is None
        assert judge.past_first_cut_out
        assert judge.first_cut_out_ts == pytest.approx(peak, abs=60)

    def test_a_pause_with_a_room_calling_does_not_complete_it(self):
        # 4 Dec 19:12-19:40 the living room called with the hot water; the
        # pauses there are 3.2-4.8 min.  With the threshold at 170 s they
        # would complete the cycle at 19:18 if the room did not matter; the
        # room calling keeps them out, and the first hot-water-only pause
        # that long is 19:43-19:48.
        start, _, _ = RUNS["18:45"]
        cfg = cfg_with(full_cycle_pause_s=170.0)
        judge = J.RunJudge(cfg, "full_cycle", start, full_cycle=True)
        done = {}
        for flag in ("rooms", "ignored"):
            judge = J.RunJudge(cfg, "full_cycle", start, full_cycle=True)
            for s in recording(10.0).between(start, END["18:45"]):
                only = s.hot_water_only if flag == "rooms" else True
                reason = judge.update(s.view, s.events, hot_water_only=only,
                                      pause_points=s.pause_points)
                if reason is not None:
                    done[flag] = (reason, s.now)
                    break
        assert done["ignored"][0] is Reason.FULL_CYCLE_DONE
        assert done["ignored"][1] < utc(4, 19, 20)
        assert done["rooms"][0] is Reason.FULL_CYCLE_DONE
        assert utc(4, 19, 48) < done["rooms"][1] < utc(4, 19, 53)

    def test_the_sixty_minute_cap_after_the_first_cut_out(self):
        start, _, peak = RUNS["02:45"]
        # (The 02:45 window ends at 04:00, 54 min after its first cut-out, so
        # the cap is shortened to 30 min here to fall inside it.)
        reason, at, judge = replay_judge(
            start, END["02:45"], full_cycle=True,
            cfg=cfg_with(full_cycle_pause_s=3600.0, full_cycle_cap_after_cutout_s=1800.0))
        assert reason is Reason.FULL_CYCLE_CAP
        assert at - judge.first_cut_out_ts == pytest.approx(1800, abs=15)
        assert judge.summary().counts_as_reheat


# ---------------------------------------------------------------------------
# Synthetic steps
# ---------------------------------------------------------------------------

T0 = 1_800_000_000.0


def view(t, flow=60.0, ret=50.0, slope=0.0, *, lit=True, flame_on=None, stale=False):
    return boiler.ObserverView(
        ts=T0 + t, flow_c=None if stale else flow, return_c=None if stale else ret,
        flow_slope_c_per_min=None if stale else slope, lit=lit,
        flame_on_ts=None if flame_on is None else T0 + flame_on, last_flame_out_ts=None,
        stale=stale)


def on(t, pause_s=None):
    return boiler.BurnerEvent(ts=T0 + t, kind=KIND.FLAME_ON, pause_s=pause_s)


def out(t, *, fast=True, burn_s=600.0, peak=69.0):
    return boiler.BurnerEvent(ts=T0 + t, kind=KIND.FLAME_OUT, likely_cut_out=fast,
                              peak_flow_c=peak, burn_s=burn_s)


def ended(t, by, burn_s=600.0, peak=69.0):
    return boiler.BurnerEvent(ts=T0 + t, kind=KIND.ENDED_BY, ended_by=by, peak_flow_c=peak,
                              burn_s=burn_s)


def judge_of(*, full_cycle=False, skip=False, cfg=CFG, kind="anchor", started=0.0):
    return J.RunJudge(cfg, kind, T0 + started, full_cycle=full_cycle, skip_already_full=skip)


def step(judge, v, events=(), *, only=True, points=None):
    return judge.update(v, list(events), hot_water_only=only, pause_points=points)


class TestRunJudgeEnds:
    def test_the_fast_flag_stops_the_run_at_once(self):
        judge = judge_of()
        assert step(judge, view(100, flow=55, ret=45, slope=3), [on(60)]) is None
        assert step(judge, view(700, flow=68), [out(700)]) is Reason.CUT_OUT
        assert judge.summary().stop_reason is Reason.CUT_OUT

    def test_a_flame_out_without_the_flag_waits_for_how_it_ended(self):
        judge = judge_of()
        step(judge, view(100), [on(60)])
        assert step(judge, view(700), [out(700, fast=False)]) is None
        assert step(judge, view(820, lit=False), [ended(820, boiler.ENDED_BY_CUT_OUT)]) is Reason.CUT_OUT

    def test_a_burn_ended_by_the_call_is_not_a_cut_out(self):
        judge = judge_of()
        step(judge, view(100), [on(60)])
        step(judge, view(700), [out(700, fast=False)])
        assert step(judge, view(820, lit=False), [ended(820, boiler.ENDED_BY_CALL)]) is Reason.CALL_ENDED
        assert not judge.summary().counts_as_reheat

    def test_the_fast_flag_on_a_burn_the_call_ended_still_stops_the_run(self):
        # Three of the recorded hits were flame-outs at the end of a call.
        judge = judge_of()
        step(judge, view(100), [on(60)])
        assert step(judge, view(700), [out(700)]) is Reason.CUT_OUT
        assert step(judge, view(820), [ended(820, boiler.ENDED_BY_CALL)]) is Reason.CUT_OUT

    def test_an_ending_the_sensors_could_not_tell_leaves_the_run_going(self):
        judge = judge_of()
        step(judge, view(100), [on(60)])
        step(judge, view(700), [out(700, fast=False)])
        assert step(judge, view(820, stale=True, lit=False), [ended(820, None)]) is None
        assert not judge.stopped

    def test_the_burn_before_the_run_is_not_its_burn(self):
        # A room burn cut out just before the switch-on: its flame-out and its
        # ending arrive during the run, before its own first flame.
        judge = judge_of(started=0.0)
        assert step(judge, view(30, lit=False), [out(30), ended(150, boiler.ENDED_BY_CUT_OUT)]) is None
        assert judge.first_on_ts is None
        assert step(judge, view(200, flow=58, slope=3), [on(170)]) is None
        assert judge.first_on_ts == T0 + 170

    def test_a_burn_already_under_way_is_joined(self):
        judge = judge_of(started=300.0)
        assert step(judge, view(310, flame_on=120)) is None
        assert judge.first_on_ts == T0 + 120
        assert step(judge, view(900), [out(900)]) is Reason.CUT_OUT
        assert judge.summary().first_burn_s == pytest.approx(600)

    def test_a_joined_burn_that_ends_within_90_seconds_is_the_rooms(self):
        # Switched on during a room burn whose cut-out is seen 20 s later (its
        # peak was before the switch-on): no stop, no credit.
        judge = judge_of(started=300.0)
        step(judge, view(310, flame_on=120))
        assert step(judge, view(320, lit=False), [out(320, burn_s=170.0)]) is None
        assert judge.first_on_ts is None
        assert step(judge, view(440, lit=False), [ended(440, boiler.ENDED_BY_CUT_OUT)]) is None
        # Its own burn then runs as any other.
        step(judge, view(500), [on(480)])
        assert step(judge, view(1000), [out(1000, burn_s=500.0)]) is Reason.CUT_OUT
        assert judge.summary().first_burn_s == pytest.approx(500)

    def test_a_joined_burn_that_lasts_is_the_runs_first_burn(self):
        judge = judge_of(started=300.0)
        step(judge, view(310, flame_on=120))
        assert step(judge, view(420), [out(420, burn_s=300.0)]) is Reason.CUT_OUT

    def test_a_joined_burns_pipes_before_the_switch_on_are_not_evidence(self):
        # A room's burn with flow 66, gap 5, climbing 3 °C/min: S1's picture,
        # but not the cylinder's.  The 90 s count from the switch-on.
        judge = judge_of(started=300.0)
        pipes = dict(flow=66.0, ret=61.0, slope=3.0)
        assert step(judge, view(330, flame_on=120, **pipes)) is None
        assert step(judge, view(380, flame_on=120, **pipes)) is None
        assert step(judge, view(395, flame_on=120, **pipes)) is Reason.ALREADY_FULL

    def test_a_flame_out_after_a_restart_closes_the_burn_the_save_was_in(self):
        judge = judge_of()
        step(judge, view(100), [on(60)])
        again = J.RunJudge.restore(judge.to_dict(), CFG)
        # The new observer lights the burn under way at its first report.
        assert step(again, view(700), [on(690), out(700)]) is Reason.CUT_OUT
        assert again.first_on_ts == T0 + 60


class TestAlreadyFullAndEfficient:
    FULL = dict(flow=65.5, ret=59.0, slope=3.0)

    def test_the_first_90_seconds_and_the_window_after_6_minutes_are_ignored(self):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(100)])
        assert step(judge, view(180, **self.FULL)) is None       # 80 s in
        assert step(judge, view(190, **self.FULL)) is Reason.ALREADY_FULL
        late = judge_of(skip=False)
        step(late, view(100, flow=55, ret=45, slope=3), [on(100)])
        assert step(late, view(461, **self.FULL)) is None        # 361 s in: S2's hold starts

    def test_a_cylinder_with_room_in_it_is_not_already_full(self):
        judge = judge_of()
        step(judge, view(100, flow=55, ret=45, slope=3), [on(100)])
        assert step(judge, view(250, flow=65.5, ret=48.0, slope=3.0)) is None

    def test_the_efficient_stop_holds_for_60_seconds(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        pipes = dict(flow=65.2, ret=58.0, slope=0.5)
        assert step(judge, view(500, **pipes)) is None
        assert step(judge, view(540, **pipes)) is None
        assert step(judge, view(560, **pipes)) is Reason.EFFICIENT

    def test_a_break_longer_than_a_report_spacing_restarts_the_hold(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        good = dict(flow=65.2, ret=58.0, slope=0.5)
        bad = dict(flow=65.2, ret=50.0, slope=0.5)
        assert step(judge, view(500, **good)) is None
        assert step(judge, view(530, **bad)) is None
        assert step(judge, view(560, **bad)) is None       # 30 s over the line: broken
        assert step(judge, view(570, **good)) is None
        assert step(judge, view(620, **good)) is None       # only 50 s since 570
        assert step(judge, view(632, **good)) is Reason.EFFICIENT

    def test_a_break_of_one_report_spacing_does_not(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        good = dict(flow=65.2, ret=58.0, slope=0.5)
        bad = dict(flow=65.2, ret=58.0 - 1.0, slope=0.5)    # gap 8.2: one report's flicker
        step(judge, view(500, **good))
        assert step(judge, view(540, **bad)) is None
        assert step(judge, view(550, **good)) is None
        assert step(judge, view(561, **good)) is Reason.EFFICIENT

    def test_adaptive_drops_the_efficient_stop_once_the_first_burn_is_heavy(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        assert not judge.heavy
        good = dict(flow=65.2, ret=58.0, slope=0.5)
        # 30 min into the burn: heavy, and the good pipes stop nothing.
        assert step(judge, view(1900, flow=64.0, ret=40.0)) is None
        assert judge.heavy
        assert step(judge, view(1960, **good)) is None
        assert step(judge, view(2100, **good)) is None
        assert judge.summary().heavy

    def test_efficient_mode_keeps_it_after_30_minutes_and_conservative_uses_6_5(self):
        loose = judge_of(cfg=cfg_with(stop_mode="efficient"))
        step(loose, view(100, flow=60, ret=50, slope=1), [on(100)])
        step(loose, view(1900, flow=64.0, ret=40.0))
        pipes = dict(flow=65.2, ret=58.0, slope=0.5)       # gap 7.2
        step(loose, view(1960, **pipes))
        assert step(loose, view(2025, **pipes)) is Reason.EFFICIENT
        strict = judge_of(cfg=cfg_with(stop_mode="conservative"))
        step(strict, view(100, flow=60, ret=50, slope=1), [on(100)])
        step(strict, view(1960, **pipes))
        assert step(strict, view(2025, **pipes)) is None

    def test_an_unknown_stop_mode_is_adaptive(self):
        judge = judge_of(cfg=cfg_with(stop_mode="nonsense"))
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        step(judge, view(1900, flow=64.0, ret=40.0))
        assert judge.heavy
        good = dict(flow=65.2, ret=58.0, slope=0.5)
        step(judge, view(1960, **good))
        assert step(judge, view(2030, **good)) is None

    def test_a_stale_picture_stops_nothing(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        assert step(judge, view(200, stale=True)) is None
        assert step(judge, view(300, stale=True)) is None

    def test_a_missing_slope_is_not_a_rise(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        pipes = dict(flow=65.5, ret=59.0, slope=None)
        assert step(judge, view(200, **pipes)) is None

    def test_only_the_first_burn_is_judged_by_the_pipes(self):
        judge = judge_of(full_cycle=False, skip=True)
        step(judge, view(100), [on(100)])
        step(judge, view(300, lit=False), [out(300, fast=False, burn_s=200.0)])
        step(judge, view(420), [on(400)])
        good = dict(flow=65.2, ret=58.0, slope=0.5)
        assert step(judge, view(500, **good)) is None
        assert step(judge, view(600, **good)) is None


class TestCapNoFlameAndFullCycleEnds:
    def test_75_minutes_is_the_cap(self):
        judge = judge_of(skip=True)
        step(judge, view(100, flow=60, ret=40), [on(100)])
        assert step(judge, view(4499, flow=60, ret=40)) is None
        assert step(judge, view(4500, flow=60, ret=40)) is Reason.CAP
        assert judge.summary().counts_as_reheat

    def test_a_full_cycles_cap_is_the_120_minute_timer(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        assert step(judge, view(4600)) is None
        assert step(judge, view(7199)) is None
        # Burning since 100 s (2.28.9): its two hours are a full cycle.
        assert step(judge, view(7200)) is Reason.FULL_CYCLE_CAP
        assert judge.done_at_limit and judge.limit_burned_s == 7100.0

    def test_a_full_cycles_cap_without_the_flame_is_the_run_cap(self):
        judge = judge_of(full_cycle=True, cfg=cfg_with(full_cycle_limit_burn_s=0.0))
        step(judge, view(100), [on(100)])
        assert step(judge, view(7200)) is Reason.CAP

    def test_no_flame_in_10_minutes(self):
        judge = judge_of()
        assert step(judge, view(599, lit=False)) is None
        assert step(judge, view(600, lit=False)) is Reason.NO_FLAME
        summary = judge.summary()
        assert summary.first_burn_s is None and not summary.counts_as_reheat
        assert summary.store_estimate_c is None

    def test_a_stale_picture_is_not_a_missing_flame(self):
        # The controller's timed mode runs such a run on its clock.
        judge = judge_of()
        assert step(judge, view(900, lit=False, stale=True)) is None
        assert step(judge, view(1200, lit=False, stale=True)) is None
        assert step(judge, view(1300, lit=False)) is Reason.NO_FLAME

    def test_a_flame_cancels_the_no_flame_clock(self):
        judge = judge_of()
        step(judge, view(500, lit=False))
        step(judge, view(550), [on(520)])
        assert step(judge, view(700, flow=60, ret=40)) is None

    def test_a_full_cycle_through_the_cycling_to_a_five_minute_pause(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        assert step(judge, view(1300), [out(1300, burn_s=1200)]) is None
        assert judge.past_first_cut_out
        step(judge, view(1500), [ended(1420, boiler.ENDED_BY_CUT_OUT, burn_s=1200)])
        # A pause of 3 min: not enough.
        step(judge, view(1500), [on(1480, pause_s=180)])
        assert step(judge, view(1600), [out(1600, burn_s=100)]) is None
        # A pause of 5 min with only hot water calling: the next cut-out completes it.
        step(judge, view(1960), [on(1900, pause_s=300)])
        assert step(judge, view(2100), [out(2100, burn_s=150)]) is Reason.FULL_CYCLE_DONE
        assert judge.summary().store_estimate_c == J.STORE_C_BY_REASON[Reason.FULL_CYCLE_DONE]

    def test_a_pause_a_room_called_in_does_not_count(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        step(judge, view(1300), [out(1300, burn_s=1200)])
        step(judge, view(1500, lit=False), only=False)           # the room calls in the pause
        step(judge, view(1600), [on(1500, pause_s=320)])
        assert step(judge, view(1700), [out(1700, burn_s=200)]) is None
        # The next pause is hot-water-only.
        step(judge, view(2100), [on(2000, pause_s=300)])
        assert step(judge, view(2200), [out(2200, burn_s=200)]) is Reason.FULL_CYCLE_DONE

    def test_the_boundary_pause_is_five_minutes(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        step(judge, view(1300), [out(1300, burn_s=1200)])
        step(judge, view(1700), [on(1600, pause_s=299.9)])
        assert step(judge, view(1800), [out(1800, burn_s=100)]) is None
        step(judge, view(2200), [on(2100, pause_s=300.0)])
        assert step(judge, view(2300), [out(2300, burn_s=100)]) is Reason.FULL_CYCLE_DONE

    def test_the_first_burn_cannot_be_the_qualifying_burn(self):
        # A pause_s on the very first flame (a burn after a long wait) is not a
        # pause of the cycle: nothing has cut out yet.
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100, pause_s=900)])
        assert step(judge, view(900), [out(900, burn_s=800)]) is None
        assert judge.past_first_cut_out

    def test_sixty_minutes_after_the_first_cut_out_is_complete(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        step(judge, view(1300), [out(1300, burn_s=1200)])
        assert step(judge, view(1300 + 3599)) is None
        assert step(judge, view(1300 + 3600)) is Reason.FULL_CYCLE_CAP
        summary = judge.summary()
        assert summary.counts_as_reheat
        assert summary.store_estimate_c == J.STORE_C_BY_REASON[Reason.FULL_CYCLE_CAP]

    def test_the_call_ending_a_full_cycle_stops_it_without_completing_it(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        step(judge, view(1300), [out(1300, burn_s=1200)])
        step(judge, view(1500), [on(1480, pause_s=180)])
        step(judge, view(1700, lit=False), [out(1700, fast=False, burn_s=200)])
        assert step(judge, view(1820), [ended(1820, boiler.ENDED_BY_CALL)]) is Reason.CALL_ENDED

    def test_a_full_cycle_ignores_the_pipe_rules(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(100, flow=60, ret=50, slope=1), [on(100)])
        pipes = dict(flow=65.5, ret=59.0, slope=3.0)
        assert step(judge, view(200, **pipes)) is None
        assert step(judge, view(300, **pipes)) is None

    def test_the_fit_of_a_hot_water_only_pause_is_the_store(self):
        # A clean decay to 56 °C: the fit reads 57.5 whatever the nominal figure.
        points = [(T0 + 1300 + i * 20, 56.0 + 8.0 * math.exp(-i * 20 / 190)) for i in range(0, 16)]
        judge = judge_of(full_cycle=True)
        step(judge, view(100), [on(100)])
        step(judge, view(1300), [out(1300, burn_s=1200)])
        step(judge, view(1700), [on(1620, pause_s=300)], points=points)
        step(judge, view(1800), [out(1800, burn_s=100)])
        assert judge.stopped
        assert judge.summary().store_estimate_c == pytest.approx(57.5, abs=0.3)


class TestSummaryAndOutcome:
    @pytest.mark.parametrize("reason,counts", [
        (Reason.ALREADY_FULL, True), (Reason.EFFICIENT, True), (Reason.CUT_OUT, True),
        (Reason.CAP, True), (Reason.FULL_CYCLE_DONE, True), (Reason.FULL_CYCLE_CAP, True),
        (Reason.BUFFER_FAILED, True),
        (Reason.CALL_ENDED, False), (Reason.NO_FLAME, False), (Reason.BUFFER_NO_RELIGHT, False),
        (Reason.MODE_OFF, False), (Reason.VACATION, False), (Reason.SENSORS_STALE, False),
        (Reason.COMMAND_FAILED, False), (Reason.WATCHDOG, False),
    ])
    def test_which_endings_count_as_a_reheat(self, reason, counts):
        judge = judge_of()
        step(judge, view(100), [on(100)])
        assert judge.finish(reason, T0 + 300) is reason
        summary = judge.summary()
        assert summary.counts_as_reheat is counts
        assert summary.stopped_ts == T0 + 300
        assert summary.first_burn_s == pytest.approx(200)

    def test_a_run_in_progress_reports_its_first_burn_so_far(self):
        judge = judge_of()
        step(judge, view(100), [on(100)])
        step(judge, view(400, flow=60, ret=40))
        summary = judge.summary()
        assert summary.stop_reason is None and summary.stopped_ts is None
        assert summary.first_burn_s == pytest.approx(300)
        assert summary.stored_kwh == J.stored_kwh(300, CFG)
        assert not summary.counts_as_reheat

    def test_an_ended_run_stays_ended(self):
        judge = judge_of()
        step(judge, view(100), [on(100)])
        assert step(judge, view(700), [out(700)]) is Reason.CUT_OUT
        assert step(judge, view(800), [on(790)]) is Reason.CUT_OUT
        assert judge.finish(Reason.WATCHDOG, T0 + 900) is Reason.CUT_OUT
        assert judge.summary().stopped_ts == T0 + 700

    def test_kind_is_kept(self):
        assert judge_of(kind="early").summary().kind == "early"

    def test_the_nominal_store_by_stopping_point(self):
        for reason, c in J.STORE_C_BY_REASON.items():
            judge = judge_of()
            step(judge, view(100), [on(100)])
            judge.finish(reason, T0 + 200)
            assert judge.summary().store_estimate_c == c
        assert 52 <= J.STORE_C_BY_REASON[Reason.EFFICIENT] <= 54
        assert 53 <= J.STORE_C_BY_REASON[Reason.CUT_OUT] <= 55
        assert J.STORE_C_BY_REASON[Reason.FULL_CYCLE_DONE] >= 59


class TestPersistenceAndTheClock:
    def test_a_run_round_trips_mid_burn(self):
        judge = judge_of(skip=True, kind="early")
        step(judge, view(100), [on(100)])
        step(judge, view(1900, flow=64.0, ret=40.0))
        again = J.RunJudge.restore(judge.to_dict(), CFG)
        assert again.to_dict() == judge.to_dict()
        assert again.heavy and again.kind == "early" and again.skip_already_full
        assert again.first_on_ts == T0 + 100

    def test_a_stopped_run_round_trips(self):
        judge = judge_of()
        step(judge, view(100), [on(100)])
        step(judge, view(700), [out(700)])
        again = J.RunJudge.restore(judge.to_dict(), CFG)
        assert again.reason is Reason.CUT_OUT
        assert again.summary().stopped_ts == judge.summary().stopped_ts

    @pytest.mark.parametrize("bad", [
        {}, {"kind": "x"}, {"kind": "x", "started_ts": "now", "full_cycle": False},
        {"kind": "x", "started_ts": math.nan, "full_cycle": False},
        {"kind": "x", "started_ts": 1.0, "full_cycle": False, "reason": "nonsense"},
    ])
    def test_a_corrupt_save_raises_value_error(self, bad):
        with pytest.raises((ValueError, KeyError, TypeError)):
            J.RunJudge.restore(bad, CFG)

    def test_the_summary_round_trips(self):
        judge = judge_of()
        step(judge, view(100), [on(100)])
        step(judge, view(700), [out(700)])
        summary = judge.summary()
        assert J.RunSummary.from_dict(summary.to_dict()) == summary
        with pytest.raises((ValueError, KeyError, TypeError)):
            J.RunSummary.from_dict({"kind": "x", "started_ts": "never"})

    def test_a_clock_that_went_back_keeps_the_elapsed_times(self):
        judge = judge_of()
        step(judge, view(100, flow=60, ret=40), [on(100)])
        judge.shift(-1800.0)   # the wall clock went back 30 min
        # 74 min after the start by the elapsed time: not yet the cap.
        assert step(judge, view(4440 - 1800, flow=60, ret=40)) is None
        assert step(judge, view(4500 - 1800, flow=60, ret=40)) is Reason.CAP

    def test_a_save_from_a_fast_clock_counts_as_now(self):
        judge = judge_of(started=500.0)
        step(judge, view(550), [on(520)])
        judge.clamp_to(T0 + 100)
        assert judge.started_ts == T0 + 100 and judge.first_on_ts == T0 + 100


# ---------------------------------------------------------------------------
# The buffer judge
# ---------------------------------------------------------------------------

def buffer_judge(pre=59.6, started=0.0, cfg=CFG):
    return J.BufferJudge(cfg, T0 + started, pre)


def bstep(judge, v, events=()):
    return judge.update(v, list(events))


class TestBufferJudge:
    V = J.BufferVerdict

    def test_the_flame_staying_on_for_six_minutes_is_a_success(self):
        judge = buffer_judge(pre=None)
        assert bstep(judge, view(150, flow=60, ret=55, flame_on=130), [on(130)]) is self.V.PENDING
        assert bstep(judge, view(130 + 359, flow=66, ret=58, flame_on=130)) is self.V.PENDING
        assert bstep(judge, view(130 + 360, flow=66, ret=58, flame_on=130)) is self.V.SUCCESS
        assert "6 min" in judge.detail

    def test_the_return_falling_4_degrees_after_3_minutes_is_an_early_success(self):
        judge = buffer_judge(pre=59.6)
        bstep(judge, view(150, ret=59.0, flame_on=130), [on(130)])
        assert bstep(judge, view(130 + 170, ret=55.0, flame_on=130)) is self.V.PENDING   # too early
        assert bstep(judge, view(130 + 180, ret=55.7, flame_on=130)) is self.V.PENDING   # 3.9 down
        assert bstep(judge, view(130 + 200, ret=55.6, flame_on=130)) is self.V.SUCCESS
        assert judge.detail == "return 56 against 59.6 before"

    def test_a_return_that_does_not_fall_waits_for_the_six_minutes(self):
        judge = buffer_judge(pre=59.6)
        bstep(judge, view(150, ret=59.0, flame_on=130), [on(130)])
        assert bstep(judge, view(130 + 300, ret=59.5, flame_on=130)) is self.V.PENDING
        assert bstep(judge, view(130 + 360, ret=59.5, flame_on=130)) is self.V.SUCCESS

    def test_a_cut_out_within_six_minutes_fails(self):
        judge = buffer_judge()
        bstep(judge, view(150, flame_on=130), [on(130)])
        assert bstep(judge, view(130 + 160, lit=False), [out(130 + 160)]) is self.V.FAILED
        assert "cut-out 3 min after the relight" in judge.detail

    def test_the_ending_decides_a_flame_out_without_the_flag(self):
        judge = buffer_judge()
        bstep(judge, view(150, flame_on=130), [on(130)])
        assert bstep(judge, view(300, lit=False), [out(290, fast=False)]) is self.V.PENDING
        assert bstep(judge, view(420, lit=False), [ended(410, boiler.ENDED_BY_CUT_OUT)]) is self.V.FAILED

    def test_a_burn_that_the_call_ended_is_no_failure(self):
        judge = buffer_judge()
        bstep(judge, view(150, flame_on=130), [on(130)])
        bstep(judge, view(300, lit=False), [out(290, fast=False)])
        assert bstep(judge, view(420, lit=False), [ended(410, boiler.ENDED_BY_CALL)]) is self.V.NO_RELIGHT

    def test_no_relight_in_eight_minutes(self):
        judge = buffer_judge()
        assert bstep(judge, view(479, lit=False)) is self.V.PENDING
        assert bstep(judge, view(480, lit=False)) is self.V.NO_RELIGHT
        assert "8 min" in judge.detail

    def test_the_burn_that_cut_out_before_the_attempt_is_not_the_relight(self):
        judge = buffer_judge()
        events = [out(20), ended(140, boiler.ENDED_BY_CUT_OUT)]
        assert bstep(judge, view(150, lit=False), events) is self.V.PENDING
        assert judge.relight_ts is None

    def test_a_late_cut_out_report_after_six_minutes_is_a_success(self):
        # The flame stayed on 400 s; the update that carries the flame-out is
        # the first since the relight.
        judge = buffer_judge()
        bstep(judge, view(150, flame_on=130), [on(130)])
        assert bstep(judge, view(130 + 400, lit=False), [out(130 + 400)]) is self.V.SUCCESS

    def test_a_verdict_stands(self):
        judge = buffer_judge()
        bstep(judge, view(150, flame_on=130), [on(130)])
        bstep(judge, view(300, lit=False), [out(290)])
        assert bstep(judge, view(900, flame_on=130)) is self.V.FAILED

    def test_stale_pipes_are_no_success(self):
        judge = buffer_judge(pre=None)
        bstep(judge, view(150, flame_on=130), [on(130)])
        assert bstep(judge, view(130 + 400, stale=True, flame_on=130)) is self.V.PENDING

    def test_round_trip_and_the_clock(self):
        judge = buffer_judge()
        bstep(judge, view(150, flame_on=130), [on(130)])
        again = J.BufferJudge.restore(judge.to_dict(), CFG)
        assert again.to_dict() == judge.to_dict()
        again.shift(-600.0)
        assert again.started_ts == T0 - 600 and again.relight_ts == T0 + 130 - 600
        again.clamp_to(T0 - 700)
        assert again.relight_ts == T0 - 700
        with pytest.raises((ValueError, KeyError, TypeError)):
            J.BufferJudge.restore({"started_ts": "x"}, CFG)
        with pytest.raises((ValueError, KeyError, TypeError)):
            J.BufferJudge.restore({"started_ts": 1.0, "verdict": "maybe"}, CFG)


class TestBufferJudgeOnTheRecording:
    """4 Dec 19:09-19:36: after the first window's cut-out the living room called
    with the hot water, and the joint burns cut out again and again."""

    @staticmethod
    def judge(started, pre):
        verdict_at = None
        j = J.BufferJudge(CFG, started, pre)
        for s in recording(10.0).between(started, started + 900):
            verdict = j.update(s.view, s.events)
            if verdict is not J.BufferVerdict.PENDING:
                verdict_at = s.now
                break
        return j.verdict, verdict_at, j

    def test_the_two_short_joint_burns_fail(self):
        # Attempt after the 19:12:49 peak, the burn at 19:15:58 cuts out 2.7 min on.
        verdict, at, j = self.judge(utc(4, 19, 13, 20), 59.4)
        assert verdict is J.BufferVerdict.FAILED
        assert at - utc(4, 19, 15, 58) < 6 * 60
        # And the next, 19:22:07, 2.3 min.
        verdict, at, _ = self.judge(utc(4, 19, 19, 0), 59.4)
        assert verdict is J.BufferVerdict.FAILED
        assert at - utc(4, 19, 22, 7) < 6 * 60

    def test_the_8_minute_joint_burn_is_an_early_success_on_the_return(self):
        # The return fell to 50.5 °C three minutes into the burn, 9 below
        # where the room's restarts began (59.7): the hot water took the heat.
        verdict, at, j = self.judge(utc(4, 19, 25, 0), 59.7)
        assert verdict is J.BufferVerdict.SUCCESS
        assert at - utc(4, 19, 28, 24) == pytest.approx(186, abs=15)
        assert "against 59.7 before" in j.detail

    def test_the_same_burn_without_a_return_to_compare_succeeds_at_six_minutes(self):
        verdict, at, j = self.judge(utc(4, 19, 25, 0), None)
        assert verdict is J.BufferVerdict.SUCCESS
        assert at - utc(4, 19, 28, 24) == pytest.approx(360, abs=15)

    def test_a_room_that_stopped_calling_is_no_relight(self):
        # 4 Dec 20:18: the living room's hold ended at 20:18:16 and nothing
        # relit: an attempt switched on right after it hears no flame.
        verdict, at, _ = self.judge(utc(4, 20, 19, 0), 59.5)
        assert verdict is J.BufferVerdict.NO_RELIGHT
        assert at - utc(4, 20, 19, 0) == pytest.approx(480, abs=15)
