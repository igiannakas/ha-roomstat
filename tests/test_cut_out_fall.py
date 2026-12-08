"""A slow sag near the cut-out temperature with the flame on is no cut-out
(2.28.6).

8 Dec 2026, a buffer run from 06:23 with the living room at 100 %: the flow
sagged 68.5625 (07:00:43) -> 67.875 (07:03:42) -> 67.25 (07:04:32), 1.3 °C
in 4 min, the gap 7.5 °C, and the fast flame-out rule (the flow peaked at
67.5 °C or more, a report 1.0 °C below the peak, the gap under 8 °C) read a
cut-out at 07:04:32.  The run ended "a cut-out with hot water on" and handed
hot water back.  The flame had not gone out: the gap stayed 7.5-10 °C, flow
and return rose together from 07:06:42 (65.56 / 56.94) to 07:12:19 (68.25 /
60.88), which only a flame does, and the sensor node read ``firing`` from
06:25:53 to 07:12:49.  The dip to 65.56 after 07:05 was the hot water valve
shutting behind Roomstat's own hand-back.  The real cut-out came at 07:12:49
(68.25 -> 66.375 in 30 s); the observer, out since 07:04:32, missed it, and
the node counted it at 07:14:49.

The fix: the fast rule also needs the flow to have fallen ``cutout_fall_c``
(0.8 °C) from the highest value it held in the last ``cutout_fall_s`` (30 s).
The sensors publish each 0.6 °C change, so a sag comes as 0.6-0.7 °C steps a
minute or more apart; a cut-out drops the flow at once.  On every recording
(``tests/fixtures/pipes_*.json`` and the 6 Dec - 8 Dec recorder history,
75 fast flame-outs, 74 of them real cut-outs, 20 tick phases) every real cut-out's report fell 1.00 °C
or more over its last 30 s; the sag 0.625.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from tests.hotwater_replay import recording, utc
from tests.pure_modules import boiler, boiler_stats, parameters
from tests.test_boiler_observer import CLIMB, QUIET, T0, feed_all

FIXTURES = Path(__file__).parent / "fixtures"
CFG = parameters.BoilerObserverConfig()
OFF = dataclasses.replace(CFG, cutout_fall_c=0.0)          # the rule off: 2.28.5
KIND = boiler.BurnerEventKind
MORNING = "pipes_2026_12_08_morning.json"
ALL = ("pipes_2026_12_04_05.json", "pipes_2026_12_05_evening.json",
       "pipes_2026_12_06_morning.json", "pipes_2026_12_06_midday.json",
       "pipes_2026_12_06_07_pairs.json", MORNING)
PHASES = tuple(float(p) for p in range(0, 60, 3))


def fast_outs(rec):
    return [e for step in rec.steps for e in step.events
            if e.kind is KIND.FLAME_OUT and e.likely_cut_out]


def outs(rec, lo, hi):
    return [(e.ts, e.likely_cut_out) for step in rec.steps for e in step.events
            if e.kind is KIND.FLAME_OUT and lo <= e.ts <= hi]


def events_key(rec):
    return [(e.kind.value, round(e.ts, 3), e.likely_cut_out, e.ended_by, e.peak_flow_c)
            for step in rec.steps for e in step.events]


def spans_of(name):
    """The fixture's spans (each replayed with a fresh observer, as their
    own tests do), or the whole fixture."""
    data = json.loads((FIXTURES / name).read_text())
    return data.get("spans") or [None]


# ----------------------------------------------------------------------
# The rule on synthetic pipes
# ----------------------------------------------------------------------


def lit():
    obs = boiler.BurnerObserver(CFG)
    feed_all(obs, QUIET + CLIMB)                       # peak 70.9 at t=780, gap 10.4
    assert obs.view(T0 + 780).lit
    return obs


class TestTheRule:
    def test_a_sag_in_publish_steps_is_no_cut_out(self):
        # 0.6-0.7 °C steps 50-180 s apart, the gap 7.5: the 8 Dec shape.
        obs = lit()
        rows = [(960, 70.25, 63.0), (1010, 69.6, 62.6), (1060, 68.95, 62.2),
                (1110, 68.3, 61.7)]
        assert feed_all(obs, rows) == []
        assert obs.view(T0 + 1110).lit

    def test_a_cut_out_on_the_publish_stream_is_seen_at_its_report(self):
        obs = lit()
        events = feed_all(obs, [(800, 69.8, 62.0)])        # a step of 1.1 °C
        assert [(e.kind, e.likely_cut_out, e.ts) for e in events] == [
            (KIND.FLAME_OUT, True, T0 + 800)]

    def test_a_fall_in_small_reports_counts_over_the_window(self):
        # A finer stream (steps of 0.2-0.5 °C every 10 s): the fall over the
        # last 30 s is what counts, not one report's step (2.28.0's test).
        obs = lit()
        events = feed_all(obs, [(790, 70.4, 61.0), (800, 70.0, 62.0), (810, 69.8, 63.0)])
        assert [(e.kind, e.likely_cut_out, e.ts) for e in events] == [
            (KIND.FLAME_OUT, True, T0 + 810)]

    def test_a_slow_fall_in_small_reports_is_no_cut_out(self):
        # 0.1 °C every 10 s (0.6 °C/min) from the peak: 1.0 below it after
        # 100 s, but only 0.3 in any 30 s.
        obs = lit()
        rows = [(780 + 10 * k, round(70.9 - 0.1 * k, 2), 64.0) for k in range(1, 16)]
        assert feed_all(obs, rows) == []
        assert obs.view(T0 + 930).lit

    @pytest.mark.parametrize("fall,fires", [(0.6875, False), (0.75, False), (0.8125, True),
                                            (0.875, True)])
    def test_the_fall_line(self, fall, fires):
        # 0.4 below the peak at 900, then ``fall`` more at 960 (the sensors
        # read in 1/16 °C: 0.75 and 0.8125 are the steps either side of the
        # line): 60 s apart, so the 30-s window holds only the report at 900.
        obs = lit()
        assert feed_all(obs, [(900, 70.5, 63.0)]) == []
        events = feed_all(obs, [(960, 70.5 - fall, 63.0)])
        assert bool(events) is fires
        if fires:
            assert events[0].likely_cut_out

    def test_the_window_holds_the_value_held_at_its_start(self):
        # The last report before the window stands for its start: the flow
        # stayed within the 0.6 °C publish delta of it until it published.
        obs = lit()
        events = feed_all(obs, [(1500, 69.8, 62.0)])       # 720 s after the peak's report
        assert events and events[0].likely_cut_out

    def test_two_sag_reports_inside_the_window_count_together(self):
        # 1.3 °C in 20 s is 3.9 °C/min: fast, whatever the steps.
        obs = lit()
        assert feed_all(obs, [(900, 70.25, 63.0)]) == []
        events = feed_all(obs, [(920, 69.6, 63.0)])
        assert events and events[0].likely_cut_out

    def test_a_tick_never_makes_it_fire_later(self):
        # The window slides on: with no new report the fall it holds can only
        # shrink, so a report that did not fire is not fired by a tick.
        obs = lit()
        feed_all(obs, [(900, 70.25, 63.0), (950, 69.6, 62.6)])
        for t in range(960, 1300, 7):
            assert obs.tick(T0 + t) == []
        assert obs.view(T0 + 1300).lit

    def test_the_gap_rule_still_ends_a_sag_once_the_flame_is_out(self):
        obs = lit()
        feed_all(obs, [(960, 70.25, 63.0), (1010, 69.6, 62.6)])
        # The flame goes out quietly: the gap closes while the flow keeps
        # sagging in publish steps (the general rule, not a cut-out).
        events = feed_all(obs, [(1060, 68.95, 66.5)])
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        assert not events[0].likely_cut_out

    def test_zero_turns_the_rule_off(self):
        obs = boiler.BurnerObserver(OFF)
        feed_all(obs, QUIET + CLIMB)
        events = feed_all(obs, [(960, 70.25, 63.0), (1010, 69.6, 62.6)])
        assert events and events[0].likely_cut_out
        assert events[0].ts == T0 + 1010

    def test_the_settings(self):
        assert (CFG.cutout_fall_c, CFG.cutout_fall_s) == (0.8, 30.0)


# ----------------------------------------------------------------------
# 8 Dec 2026
# ----------------------------------------------------------------------


class TestTheEighthOfDecember:
    def test_the_fixture(self):
        rec = recording(60.0, MORNING)
        data = rec.data
        assert data["flow"][0][0] == utc(8, 4, 20) and data["flow"][-1][0] <= utc(8, 7, 45)
        flow = dict((round(t, 3), v) for t, v in data["flow"])
        assert flow[round(utc(8, 7, 0, 43.877121), 3)] == 68.5625
        assert flow[round(utc(8, 7, 3, 42.98768), 3)] == 67.875
        assert flow[round(utc(8, 7, 4, 32.564359), 3)] == 67.25
        # The node: firing from 06:25:53 to 07:12:49 with no pause between.
        node = [(t, s) for t, s in data["node_state"] if utc(8, 6, 25) < t < utc(8, 7, 13)]
        assert [s for _, s in node] == ["firing", "paused"]
        assert round(node[1][0]) == round(utc(8, 7, 12, 49.135462))

    def test_the_flame_burned_on_after_07_04(self):
        """What the pipes say: the gap never closed, and both pipes rose
        together for six minutes, which needs a flame."""
        data = recording(60.0, MORNING).data
        reports = sorted([(t, "f", v) for t, v in data["flow"]]
                         + [(t, "r", v) for t, v in data["return"]])
        f = r = None
        gaps = []
        for t, kind, v in reports:
            f, r = (v, r) if kind == "f" else (f, v)
            if utc(8, 7, 4, 32) <= t <= utc(8, 7, 12, 30):
                gaps.append(f - r)
        assert min(gaps) >= 6.6
        flow = [v for t, v in data["flow"] if utc(8, 7, 6, 40) <= t <= utc(8, 7, 12, 20)]
        ret = [v for t, v in data["return"] if utc(8, 7, 6, 40) <= t <= utc(8, 7, 12, 20)]
        assert flow == sorted(flow) and ret == sorted(ret)
        assert flow[-1] - flow[0] > 2.5 and ret[-1] - ret[0] > 3.5

    @pytest.mark.parametrize("phase", PHASES)
    def test_2_28_5_read_the_sag_as_a_cut_out(self, phase):
        rec = recording(60.0, MORNING, OFF, phase)
        seen = outs(rec, utc(8, 6, 30), utc(8, 7, 14))
        assert [(round(t, 1), fast) for t, fast in seen] == [
            (round(utc(8, 7, 4, 32.564359), 1), True)]

    @pytest.mark.parametrize("phase", PHASES)
    def test_now_the_burn_runs_on_to_the_real_cut_out(self, phase):
        rec = recording(60.0, MORNING, None, phase)
        seen = outs(rec, utc(8, 6, 30), utc(8, 7, 14))
        assert [(round(t, 1), fast) for t, fast in seen] == [
            (round(utc(8, 7, 12, 49.115235), 1), True)]
        # Its ending: a cut-out, 120 s on (the node counted it at 07:14:49).
        ended = [e for step in rec.steps for e in step.events
                 if e.kind is KIND.ENDED_BY and utc(8, 7, 12) < e.ts < utc(8, 7, 16)]
        assert [(e.ended_by, e.peak_flow_c) for e in ended] == [("cut_out", 68.25)]
        # The burn is one, lit from 06:25 to 07:12.
        view = [s.view for s in rec.steps if s.now < utc(8, 7, 12, 49)][-1]
        assert view.lit and utc(8, 6, 25) < view.flame_on_ts < utc(8, 6, 26)

    def test_the_fall_the_window_held(self):
        rec = recording(60.0, MORNING)
        flows = sorted(rec.data["flow"])
        t_sag = utc(8, 7, 4, 32.564359)
        held = [v for t, v in flows if t <= t_sag - 30.0][-1]
        assert held - 67.25 == pytest.approx(0.625)

    def test_nothing_else_on_the_morning_moves(self):
        old = recording(60.0, MORNING, OFF)
        new = recording(60.0, MORNING)
        def outside(rec):
            return [k for k in events_key(rec) if not utc(8, 7, 4) <= k[1] <= utc(8, 7, 15)]
        assert outside(old) == outside(new)


# ----------------------------------------------------------------------
# Every recording: no real cut-out lost or moved
# ----------------------------------------------------------------------


class TestEveryRecording:
    @pytest.mark.parametrize("name", ALL[:-1])
    @pytest.mark.parametrize("phase", (0.0, 17.0, 31.0, 47.0))
    def test_the_other_recordings_read_the_same(self, name, phase):
        for span in spans_of(name):
            old = _replay(name, span, OFF, phase)
            new = _replay(name, span, CFG, phase)
            assert old == new

    def test_every_real_cut_out_fell_at_least_one_degree_in_its_last_30_s(self):
        smallest = []
        for name in ALL:
            for span in spans_of(name):
                rec_events, flows = _replay(name, span, OFF, 0.0, flows=True)
                for kind, ts, fast, _by, _peak in rec_events:
                    if kind != "flame_out" or not fast:
                        continue
                    held = [v for t, v in flows if t <= ts - 30.0]
                    window = [v for t, v in flows if ts - 30.0 < t <= ts]
                    now = [v for t, v in flows if t <= ts][-1]
                    fall = max(held[-1:] + window) - now
                    smallest.append((round(fall, 3), name, ts))
        smallest.sort()
        # The 8 Dec sag is the only one under the line; the smallest real
        # fall is 1.00 °C (0.2 over the line).
        assert smallest[0][0] == 0.625 and smallest[0][2] == pytest.approx(
            utc(8, 7, 4, 32.564359))
        assert smallest[1][0] == 1.0
        assert len(smallest) >= 50


def _replay(name, span, cfg, phase, *, flows=False):
    data = json.loads((FIXTURES / name).read_text())
    rows = sorted([(t, "f", v) for t, v in data["flow"]] + [(t, "r", v) for t, v in data["return"]])
    if span is not None:
        rows = [x for x in rows if span[0] <= x[0] <= span[1]]
    obs = boiler.BurnerObserver(cfg)
    out = []
    f = r = None
    nt = (rows[0][0] // 60 + 1) * 60 + phase
    for t, kind, v in rows:
        while nt <= t:
            out += obs.tick(nt)
            nt += 60
        f, r = (v, r) if kind == "f" else (f, v)
        out += obs.feed(boiler.PipeSample(t, f, r))
    for _ in range(10):
        out += obs.tick(nt)
        nt += 60
    if flows:
        return ([(e.kind.value, e.ts, e.likely_cut_out, e.ended_by, e.peak_flow_c) for e in out],
                sorted((t, v) for t, k, v in rows if k == "f"))
    return [(e.kind.value, round(e.ts, 3), e.likely_cut_out, e.ended_by, e.peak_flow_c)
            for e in out]


# ----------------------------------------------------------------------
# What the false flame-out did to the statistics, and does no more
# ----------------------------------------------------------------------


def _stats(rec):
    stats = boiler_stats.BoilerStats(parameters.BoilerObserverConfig(),
                                     parameters.GasModelConfig(), parameters.HotWaterConfig(),
                                     dt.UTC, boiler_stats.BoilerStatsConfig())
    for step in rec.steps:
        stats.on_sample(step.view, step.events, step.zones, rec.call_at(step.now), 5.0)
    return stats


class TestTheStatistics:
    def test_the_burn_is_one_and_its_cut_out_is_the_real_one(self):
        old = _stats(recording(60.0, MORNING, OFF))
        new = _stats(recording(60.0, MORNING))
        def burns(stats):
            return [(round(r.start_ts), round(r.end_ts), r.ended_by) for r in stats.records()
                    if utc(8, 6, 20) < r.start_ts < utc(8, 7, 14)]
        # 2.28.5: the burn split at 07:04 (its last 8 min unbooked) and a
        # cut-out booked at the sag, none at 07:12.
        (b_old,) = burns(old)
        assert b_old[2] == "cut_out" and b_old[1] < utc(8, 7, 5)
        (b_new,) = burns(new)
        assert b_new[2] == "cut_out" and utc(8, 7, 12) < b_new[1] < utc(8, 7, 13)
        # The same number of cut-outs that morning, one real one for the
        # false one; the burner minutes now hold the 8 min of flame.
        day = "2026-12-08"
        assert new.day(day).cut_outs == old.day(day).cut_outs
        assert new.day(day).starts == old.day(day).starts
        # The burn now reaches its real peak (07:12:19), where 2.28.5 ended
        # it at the sag's (07:00:43).
        assert new.day(day).burn_total_s - old.day(day).burn_total_s == pytest.approx(
            utc(8, 7, 12, 19.391539) - utc(8, 7, 0, 43.877121), abs=120)
