"""The burner observer (boiler.py): the recorded pipes of 4-5 Dec 2026 replayed,
and the rules on synthetic pipes.

The fixture (``tests/fixtures/pipes_2026_12_04_05.json``) holds the corrected
flow and return sensors from 4 Dec 12:15 to 5 Dec 14:15 (UTC = local), the
hot water windows, the rooms' heating, two tap readings and the 57 burns (42
cut-outs) that the pipe physics gives with hindsight.  The observer is fed
every report in time order with a tick every 60 s, as the controller will.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import pytest

from tests.pure_modules import boiler, parameters

FIXTURES = Path(__file__).parent / "fixtures"
CFG = parameters.BoilerObserverConfig()
KIND = boiler.BurnerEventKind


def utc(day: int, h: int, m: int, s: float = 0.0) -> float:
    """5 Dec 2026 is day 5 of December."""
    return dt.datetime(2026, 12, day, h, m, tzinfo=dt.UTC).timestamp() + s


# ---------------------------------------------------------------------------
# The recording
# ---------------------------------------------------------------------------

class Replay:
    def __init__(self, stop: float | None = None, tick_s: float = 60.0,
                 name: str = "pipes_2026_12_04_05.json") -> None:
        data = json.loads((FIXTURES / name).read_text())
        self.data = data
        self.expected = data["expected_burns"]
        self.obs = boiler.BurnerObserver(CFG)
        self.events: list[boiler.BurnerEvent] = []
        # (the call that returned it, the event): ENDED_BY's and FLAME_OUT's
        # delays are measured against the time they were seen.
        self.seen: list[tuple[float, boiler.BurnerEvent]] = []
        reports = sorted(
            [(t, "f", v) for t, v in data["flow"]] + [(t, "r", v) for t, v in data["return"]])
        flow = ret = None
        next_tick = (reports[0][0] // tick_s + 1) * tick_s
        for ts, kind, value in reports:
            if stop is not None and ts > stop:
                break
            while next_tick <= ts:
                self._take(next_tick, self.obs.tick(next_tick))
                next_tick += tick_s
            if kind == "f":
                flow = value
            else:
                ret = value
            self._take(ts, self.obs.feed(boiler.PipeSample(ts, flow, ret)))
        self.end = stop if stop is not None else reports[-1][0]
        while next_tick <= self.end + 300:
            self._take(next_tick, self.obs.tick(next_tick))
            next_tick += tick_s

    def _take(self, now, events):
        for e in events:
            self.events.append(e)
            self.seen.append((now, e))

    def of(self, kind):
        return [e for e in self.events if e.kind is kind]


@pytest.fixture(scope="module")
def replay() -> Replay:
    return Replay()


# The 4 Dec 12:21:38 burn (3.3 min, ended by the call).  The pump started on
# a hot loop at 12:16:48: the flow climbed from 54.9 to 58.8 °C with the flow
# below the return, and the return then fell 9 °C in 20 s, opening an 8 °C gap
# with no flame.  By the rules this is a flame at 12:17:39, the gap never
# closes, and the real burn of 12:21:38 starts inside it.  The status template
# of 5 Dec reads the same recording the same way.
HOT_LOOP_START = utc(4, 12, 21, 38)
HOT_LOOP_PHANTOM = utc(4, 12, 16, 48)


class TestTheRecordedBurns:
    def test_every_burn_of_three_minutes_or_more_is_found(self, replay):
        # Each flame and the flame-out that follows it, with when it was seen.
        pairs = []
        on = None
        for now, e in replay.seen:
            if e.kind is KIND.FLAME_ON:
                on = e
            elif e.kind is KIND.FLAME_OUT:
                pairs.append((on, e, now))
        checked = 0
        for burn in replay.expected:
            if burn["end"] - burn["start"] < 180 or burn["start"] == HOT_LOOP_START:
                continue
            checked += 1
            found = [(on, out, now) for on, out, now in pairs if abs(on.ts - burn["start"]) <= 60]
            assert found, f"no flame at {burn['start']}"
            on, out, now = found[0]
            # The end reported for the burn is its peak, where the recorded burns end.
            assert on.ts + out.burn_s == pytest.approx(burn["end"], abs=5)
            # +90 s in the design; the slowest burn to end (5 Dec 07:38, ended
            # by the call) is seen 99 s after its peak: the flow fell 0.7 C in
            # 79 s and the gap closed only at the next report.
            assert 0 <= now - burn["end"] <= 120
        long_burns = [b for b in replay.expected if b["end"] - b["start"] >= 180]
        assert checked == len(long_burns) - 1
        assert checked >= 20

    def test_the_hot_loop_burn_cannot_be_seen_apart_from_the_pump_start_before_it(self, replay):
        ons = replay.of(KIND.FLAME_ON)
        assert any(abs(e.ts - HOT_LOOP_PHANTOM) <= 5 for e in ons)
        assert not any(abs(e.ts - HOT_LOOP_START) <= 120 for e in ons)
        burn = next(b for b in replay.expected if b["start"] == HOT_LOOP_START)
        outs = [e for e in replay.of(KIND.FLAME_OUT) if HOT_LOOP_PHANTOM < e.ts < HOT_LOOP_START + 900]
        assert len(outs) == 1
        assert 0 <= outs[0].ts - burn["end"] <= 90

    def test_all_57_burns_are_started_and_ended_once(self, replay):
        # 56: the 57 burns but the 12:21:38 one, which starts inside the hot
        # loop's phantom (above).  Until the pump slosh of 4 Dec 17:49:14 was
        # recognised (``relight_guard_s``) the count was 57 by coincidence:
        # that slosh, not a burn of the recording, made up for 12:21:38.
        assert len(replay.expected) == 57
        assert len(replay.of(KIND.FLAME_ON)) == 56
        assert len(replay.of(KIND.FLAME_OUT)) == 56
        assert len(replay.of(KIND.ENDED_BY)) == 56
        for burn in replay.expected:
            if burn["start"] != HOT_LOOP_START:
                assert any(abs(e.ts - burn["start"]) <= 60 for e in replay.of(KIND.FLAME_ON))

    def test_events_come_in_a_sensible_order(self, replay):
        lit = False
        for e in replay.events:
            if e.kind is KIND.FLAME_ON:
                assert not lit
                lit = True
            elif e.kind is KIND.FLAME_OUT:
                assert lit
                lit = False

    def test_the_fast_rule_finds_40_of_the_42_cut_outs_within_50_s(self, replay):
        outs = replay.of(KIND.FLAME_OUT)
        cut_outs = [b for b in replay.expected if b["ended_by"] == "cut-out"]
        assert len(cut_outs) == 42
        # The design gives whole seconds: 19-50.
        found = [b for b in cut_outs
                 if any(e.likely_cut_out and 0 <= e.ts - b["end"] <= 50.5 for e in outs)]
        assert len(found) >= 40
        # The two it cannot: the pump start on a hot loop (no flame to cut out)
        # and 5 Dec 13:00, a burn the Tado call ended at 68.4 °C, whose next
        # report came 80 s later.
        missed = [b["start"] for b in cut_outs if b not in found]
        assert len(missed) == 2
        assert any(abs(m - HOT_LOOP_PHANTOM) < 1 for m in missed)
        assert any(abs(m - utc(5, 13, 0, 23)) < 1 for m in missed)

    def test_no_likely_cut_out_is_far_from_the_end_of_a_burn(self, replay):
        ends = [b["end"] for b in replay.expected]
        likely = [e for e in replay.of(KIND.FLAME_OUT) if e.likely_cut_out]
        assert len(likely) >= 40
        for e in likely:
            assert any(-5 <= e.ts - end <= 120 for end in ends), e.ts

    def test_a_modulation_step_is_not_a_flame_out(self, replay):
        # 5 Dec 02:55:35: the flow reached 68.3 °C ten minutes before the real
        # cut-out (03:05:28), with a gap of 12 °C.
        quiet_from, quiet_to = utc(5, 2, 50), utc(5, 3, 5)
        assert not [e for e in replay.of(KIND.FLAME_OUT) if quiet_from <= e.ts <= quiet_to]

    def test_ended_by_agrees_with_the_recording_on_90_percent_of_burns(self, replay):
        expected = {"cut-out": boiler.ENDED_BY_CUT_OUT, "call": boiler.ENDED_BY_CALL}
        last_on = None
        ends = []
        for e in replay.events:
            if e.kind is KIND.FLAME_ON:
                last_on = e
            elif e.kind is KIND.FLAME_OUT:
                end_ts = last_on.ts + e.burn_s
            elif e.kind is KIND.ENDED_BY:
                ends.append((end_ts, e.ended_by))
        agree = 0
        for burn in replay.expected:
            mine = [by for end_ts, by in ends if abs(end_ts - burn["end"]) <= 5]
            if mine and mine[0] == expected[burn["ended_by"]]:
                agree += 1
        assert agree / len(replay.expected) >= 0.90
        assert agree >= 54

    def test_ended_by_comes_120_s_after_the_flame_out(self, replay):
        outs = replay.of(KIND.FLAME_OUT)
        ends = replay.of(KIND.ENDED_BY)
        for out, end in zip(outs, ends, strict=True):
            assert end.ts - out.ts == pytest.approx(CFG.call_end_window_s)
            assert end.peak_flow_c == out.peak_flow_c and end.burn_s == out.burn_s

    def test_a_burn_that_ended_by_the_call_overtook_the_flow(self, replay):
        # 5 Dec 07:21:53, the last burn of the morning's heat-up: the zone valve
        # shut and the return overtook the flow.
        last_on = None
        verdict = None
        for e in replay.events:
            if e.kind is KIND.FLAME_ON:
                last_on = e
            elif e.kind is KIND.ENDED_BY and abs(last_on.ts - utc(5, 7, 21, 53)) <= 30:
                verdict = e.ended_by
        assert verdict == boiler.ENDED_BY_CALL

    def test_the_pause_before_a_relight_is_counted_from_the_previous_peak(self, replay):
        # 19:09:51 on 4 Dec relit 2.7 min (the recording's "rest") after the
        # peak of the 18:46:40 burn.
        on = next(e for e in replay.of(KIND.FLAME_ON) if abs(e.ts - utc(4, 19, 9, 51)) <= 5)
        assert on.pause_s == pytest.approx(2.7 * 60, abs=15)
        first = replay.of(KIND.FLAME_ON)[0]
        assert first.pause_s is None

    def test_a_burn_is_timed_at_its_lowest_reading_not_when_it_is_seen(self, replay):
        for now, e in replay.seen:
            if e.kind is KIND.FLAME_ON:
                assert 0 <= now - e.ts <= 150


# The evening of 5 Dec 2026 on the new stream (a report on each 0.6 °C change,
# at most every 20 s): 4 burns, 2 cut-outs, read by hand from the raw curves
# (``tests/fixtures/pipes_2026_12_05_evening.json``; replay report
# /home/claude/hotwater_review/replay_2026_12_05_evening.md).  The truth is good
# to about 10-20 s.  Flame-on: seen at most 40 s before the ignition read from
# the curves (A's pump slug, 35 s; the report cannot tell it from the flame)
# and at most 60 s after it (D 34 s, from the 60-s slope's baseline); its
# ``ts`` is the lowest reading before the climb, up to 2 min earlier by design.
# Flame-out: seen 0-70 s after the burn's end (D's cut-out 60 s: the flow held
# within 0.6 °C of its peak for a minute, so no report came).
EVENING = "pipes_2026_12_05_evening.json"
EVENING_SLOSH = utc(5, 18, 20, 13)
EVENING_ENDED_BY = {"call": boiler.ENDED_BY_CALL, "cut-out": boiler.ENDED_BY_CUT_OUT}


@pytest.fixture(scope="module")
def evening() -> Replay:
    return Replay(name=EVENING)


def burns_seen(replay):
    """(flame_on, seen at, flame_out, seen at, ended_by event) per burn."""
    burns = []
    for now, e in replay.seen:
        if e.kind is KIND.FLAME_ON:
            burns.append([e, now, None, None, None])
        elif e.kind is KIND.FLAME_OUT:
            burns[-1][2:4] = [e, now]
        else:
            burns[-1][4] = e
    return burns


class TestTheEveningOf5Dec:
    def test_four_burns_and_none_invented(self, evening):
        assert len(evening.expected) == 4
        assert len(evening.of(KIND.FLAME_ON)) == 4
        assert len(evening.of(KIND.FLAME_OUT)) == 4
        assert len(evening.of(KIND.ENDED_BY)) == 4

    def test_each_burn_is_lit_and_put_out_within_the_tolerance(self, evening):
        for (on, on_seen, out, out_seen, _), burn in zip(burns_seen(evening), evening.expected,
                                                          strict=True):
            assert -40 <= on_seen - burn["start"] <= 60, burn["label"]
            assert -120 <= on.ts - burn["start"] <= 20, burn["label"]
            assert 0 <= out_seen - burn["end"] <= 70, burn["label"]

    def test_the_two_cut_outs_are_found_and_every_burn_is_labelled_right(self, evening):
        burns = burns_seen(evening)
        assert [b[2].likely_cut_out for b in burns] == [False, True, True, False]
        assert [b[4].ended_by for b in burns] == [EVENING_ENDED_BY[b["ended_by"]]
                                                   for b in evening.expected]
        for (_, _, out, _, _), burn in zip(burns, evening.expected, strict=True):
            assert out.peak_flow_c == pytest.approx(burn["peak_flow_c"])

    def test_the_pump_slosh_after_the_call_ended_is_no_flame(self, evening):
        # 18:20:13-18:21:53, 50 s after burn A's call ended: the flow 56.75 ->
        # 59.4 -> 56.75, the return 60.5 -> 54.9 -> 58.2 (2.69 °C/min).
        assert not [e for e in evening.events
                    if e.kind is KIND.FLAME_ON and EVENING_SLOSH - 120 <= e.ts <= EVENING_SLOSH + 300]
        # Burn A's ending is still known: the call.
        (a_end,) = [e for e in evening.of(KIND.ENDED_BY) if e.peak_flow_c == pytest.approx(65.625)]
        assert a_end.ended_by == boiler.ENDED_BY_CALL

    def test_the_cut_out_seen_a_minute_after_its_peak(self, evening):
        # D: the peak 69.44 at 19:41:13.6, then no report for 60 s.
        d = burns_seen(evening)[2]
        assert d[2].likely_cut_out and d[3] - evening.expected[2]["end"] == pytest.approx(59.4, abs=1)


# 4 Dec 17:49:14 in the 4-5 Dec recording is the same slosh: the call of the
# 17:43:46 burn ended at its 63.4 °C peak (17:48:24), the return overtook the
# flow at 17:49:14 and the loop sloshed (flow 53.6 -> 56.9, return 57.9 ->
# 51.4).  The recording's own burn list has no burn there.
FIXTURE_SLOSH = utc(4, 17, 49, 14)


class TestAPumpSloshAfterACallIsNoFlame:
    # A burn whose call ends at a 65.6 °C peak: the zone valves shut, the return
    # overtakes the flow, and the pump's overrun sloshes the loop at 2.7 °C/min.
    BURN = [(0, 40.0, 38.0), (300, 40.0, 38.0), (590, 40.0, 38.0), (600, 40.0, 38.0),
            (620, 44.0, 36.0), (640, 48.0, 36.0), (660, 52.0, 38.0), (700, 58.0, 42.0),
            (760, 63.0, 45.0), (800, 65.6, 47.0)]
    CALL_ENDS = [(820, 63.3, 52.0), (840, 57.9, 59.3), (850, 56.75, 60.5)]
    SLOSH = [(870, 57.8, 59.75), (890, 59.25, 55.8), (910, 59.44, 54.9), (930, 57.9, 56.9),
             (950, 56.75, 58.2)]

    def test_the_slosh_lights_nothing_and_the_call_is_the_ending(self):
        obs = boiler.BurnerObserver(CFG)
        events = feed_all(obs, self.BURN + self.CALL_ENDS + self.SLOSH)
        events += obs.tick(T0 + 1100)
        assert [e.kind for e in events] == [KIND.FLAME_ON, KIND.FLAME_OUT, KIND.ENDED_BY]
        assert events[-1].ended_by == boiler.ENDED_BY_CALL
        assert not obs.view(T0 + 950).lit

    def test_a_relight_after_the_boilers_wait_is_lit(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, self.BURN + self.CALL_ENDS + self.SLOSH)
        relight = [(1050, 56.0, 56.0), (1070, 59.0, 56.5), (1090, 62.0, 57.0), (1110, 65.0, 57.5)]
        ons = [e for e in feed_all(obs, relight) if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 1050

    def test_a_real_relight_130_s_after_the_peak_is_lit_at_its_own_time(self):
        # The upper side of the guard: the boiler's shortest recorded wait
        # after a call is about 130 s, so a climb that starts that long after
        # the peak is a flame, not the pump's overrun.  Since 2.28.3 the guard
        # (60 s) runs from the overtake (t=850): this climb begins 80 s after
        # it, as the 6 Dec 11:44:03 relight did (test_relight_guard.py).
        obs = boiler.BurnerObserver(CFG)
        quiet = [(870, 56.0, 60.0), (890, 54.5, 59.0), (910, 53.0, 58.0), (930, 52.0, 57.0)]
        relight = [(950, 56.0, 57.0), (970, 60.0, 57.5), (990, 64.0, 58.0), (1010, 68.0, 58.5)]
        events = feed_all(obs, self.BURN + self.CALL_ENDS + quiet)
        assert not [e for e in events if e.kind is KIND.FLAME_ON][1:]
        ons = [e for e in feed_all(obs, relight) if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 930
        assert 120 <= ons[0].ts - (T0 + 800) <= 140
        assert obs.view(T0 + 1010).lit

    def test_a_flame_out_seen_while_the_flame_burns_on_is_lit_again_at_once(self):
        # The fast rule on a modulation step (peak 68.0, a 1.2 °C drop, gap 5.8)
        # with the flame still on: the flow climbs again at once.  No wait
        # applies: the return never overtook the flow (a flame keeps the flow
        # above it), so the burn is seen again at the next climb.
        obs = boiler.BurnerObserver(CFG)
        climb = [(600, 54.0, 50.0), (620, 58.0, 52.0), (640, 62.0, 55.0), (660, 66.0, 59.0),
                 (700, 68.0, 61.0)]
        feed_all(obs, QUIET + climb)
        (out,) = feed_all(obs, [(720, 66.8, 61.0)])
        assert out.kind is KIND.FLAME_OUT and out.likely_cut_out
        events = feed_all(obs, [(740, 67.5, 61.5), (760, 69.0, 62.0), (780, 70.0, 62.5)])
        assert [e.kind for e in events] == [KIND.ENDED_BY, KIND.FLAME_ON]
        assert events[1].ts == T0 + 720 and obs.view(T0 + 780).lit

    def test_the_same_slosh_in_the_4_5_dec_recording_is_no_flame(self, replay):
        assert not [e for e in replay.of(KIND.FLAME_ON) if abs(e.ts - FIXTURE_SLOSH) <= 120]
        assert not [b for b in replay.expected if abs(b["start"] - FIXTURE_SLOSH) <= 120]


class TestACutOutNeedsTheCutOutRange:
    def ended(self, peak):
        """A burn whose flow peaks at ``peak`` and whose gap then closes with
        the return never overtaking the flow."""
        obs = boiler.BurnerObserver(CFG)
        rows = [(600, 54.5, 50.0), (620, 59.0, 51.0), (640, 63.0, 52.0), (700, peak - 0.3, 55.0),
                (760, peak, 58.0)]
        feed_all(obs, QUIET + rows)
        events = feed_all(obs, [(790, peak - 1.8, 61.0), (820, peak - 3.3, 61.0),
                                (850, peak - 4.8, 61.0)])
        events += obs.tick(T0 + 1100)
        return [e for e in events if e.kind is KIND.ENDED_BY]

    def test_a_burn_that_ended_under_the_cut_out_range_has_no_known_ending(self):
        (end,) = self.ended(64.8)
        assert end.ended_by is None and end.peak_flow_c == 64.8

    def test_one_that_reached_it_is_a_cut_out(self):
        (end,) = self.ended(CFG.cutout_peak_c)
        assert end.ended_by == boiler.ENDED_BY_CUT_OUT

    def test_the_overtake_is_the_call_at_any_peak(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, TestAPumpSloshAfterACallIsNoFlame.BURN
                 + TestAPumpSloshAfterACallIsNoFlame.CALL_ENDS)
        (end,) = [e for e in obs.tick(T0 + 1100) if e.kind is KIND.ENDED_BY]
        assert end.ended_by == boiler.ENDED_BY_CALL and end.peak_flow_c == 65.6


class TestStatusAgainstTheTemplate:
    def test_the_states_of_5_dec_06_00_to_07_30(self):
        data = json.loads((FIXTURES / "boiler_status_replay_2026_12_05.json").read_text())
        start, end = data["window"]
        calling = data["calling"]
        expected = data["states"]

        def called(ts):
            value = False
            for at, flag in calling:
                if at <= ts:
                    value = flag
            return value

        def template(ts):
            value = None
            for at, state in expected:
                if at <= ts:
                    value = state
            return value

        pipes = json.loads((FIXTURES / "pipes_2026_12_04_05.json").read_text())
        reports = sorted(
            [(t, "f", v) for t, v in pipes["flow"]] + [(t, "r", v) for t, v in pipes["return"]])
        obs = boiler.BurnerObserver(CFG)
        flow = ret = None
        i = 0
        agree = total = 0
        sequence: list[str] = []
        transitions = [at for at, _ in expected]
        ts = start - 3600.0
        while ts <= end:
            while i < len(reports) and reports[i][0] <= ts:
                at, kind, value = reports[i]
                if kind == "f":
                    flow = value
                else:
                    ret = value
                obs.feed(boiler.PipeSample(at, flow, ret))
                i += 1
            obs.tick(ts)
            state = obs.status(ts, called(ts))
            if ts >= start:
                total += 1
                if state == template(ts):
                    agree += 1
                else:
                    # A difference is only a transition seen earlier than the
                    # template's one-minute re-render: the fast flame-out.
                    assert min(abs(ts - at) for at in transitions) <= 45, (ts, state)
                if not sequence or sequence[-1] != state:
                    sequence.append(state)
            ts += 10.0
        collapsed = []
        for _, state in expected:
            if not collapsed or collapsed[-1] != state:
                collapsed.append(state)
        assert sequence == collapsed[1:] or sequence == collapsed
        assert agree / total >= 0.93


class TestTheStoreEstimate:
    @staticmethod
    def estimate(stop: float) -> float | None:
        r = Replay(stop=stop)
        return boiler.loop_decay_estimate(r.obs.pause_points(), CFG)

    def test_14_05_pause_is_within_2_degrees_of_the_tap(self):
        # Cut-out at 14:05:28; the call ended 14:09; tap 53.3 °C at 14:13.
        assert self.estimate(utc(5, 14, 9)) == pytest.approx(53.3, abs=2.0)

    def test_last_pause_of_the_02_45_window_is_within_2_degrees_of_the_tap(self):
        assert self.estimate(utc(5, 3, 59, 30)) == pytest.approx(59.6, abs=2.0)

    def test_last_pause_of_the_10_45_window_is_within_2_degrees_of_the_tap(self):
        assert self.estimate(utc(5, 11, 55, 40)) == pytest.approx(59.6, abs=2.0)

    def test_the_pause_stops_at_the_relight(self):
        r = Replay(stop=utc(5, 11, 55, 40))
        points = r.obs.pause_points()
        assert points[0][0] == pytest.approx(utc(5, 11, 50, 15), abs=2)
        assert points[-1][0] == pytest.approx(utc(5, 11, 55, 23), abs=2)


class TestAlreadyFullOnTheRecording:
    @staticmethod
    def views(stop_after: float, first: float):
        """The view every 10 s from the first flame, with the minutes since."""
        r = Replay(stop=first - 1.0)
        obs = r.obs
        rows = []
        reports = sorted(
            [(t, "f", v) for t, v in r.data["flow"]] + [(t, "r", v) for t, v in r.data["return"]])
        flow = ret = None
        i = 0
        ts = reports[0][0] + 120
        while ts <= first + stop_after:
            while i < len(reports) and reports[i][0] <= ts:
                at, kind, value = reports[i]
                if kind == "f":
                    flow = value
                else:
                    ret = value
                obs.feed(boiler.PipeSample(at, flow, ret))
                i += 1
            obs.tick(ts)
            v = obs.view(ts)
            if ts >= first and v.flow_slope_c_per_min is not None:
                rows.append(((ts - first) / 60.0, v))
            ts += 10.0
        return rows

    @staticmethod
    def full(v):
        return boiler.already_full(v.flow_c, v.return_c, v.flow_slope_c_per_min, 64.0, 7.5, 2.0)

    def test_true_at_10_45_in_minute_3_2(self):
        rows = self.views(480, utc(5, 10, 45, 57))
        assert any(self.full(v) for m, v in rows if 2.7 <= m <= 3.7)

    def test_true_at_14_02_in_minute_1(self):
        rows = self.views(480, utc(5, 14, 1, 49))
        assert any(self.full(v) for m, v in rows if 0.5 <= m <= 1.5)

    @pytest.mark.parametrize("label,first", [
        ("4 Dec 18:45", utc(4, 18, 46, 40)),
        ("5 Dec 02:45", utc(5, 2, 45, 49)),
        ("5 Dec 13:00", utc(5, 13, 0, 23)),
        ("4 Dec lunch", utc(4, 12, 38, 17)),
    ])
    def test_false_in_minutes_2_to_6_of_the_other_runs(self, label, first):
        rows = self.views(420, first)
        assert rows
        assert not [m for m, v in rows if 2.0 <= m <= 6.0 and self.full(v)], label


# ---------------------------------------------------------------------------
# Synthetic pipes
# ---------------------------------------------------------------------------

T0 = 1_800_000_000.0


def sample(t, flow, ret):
    return boiler.PipeSample(T0 + t, flow, ret)


def feed_all(obs, rows):
    events = []
    for t, flow, ret in rows:
        events += obs.feed(sample(t, flow, ret))
    return events


# One everyday cycle: a quiet loop, a flame lit at t=600 climbing to the
# cut-out peak at t=780, the flame out and the pipes converging.
QUIET = [(0, 55.0, 50.0), (300, 55.0, 50.0), (590, 55.0, 50.0)]
CLIMB = [(600, 54.5, 50.0), (620, 58.0, 50.5), (640, 62.0, 52.0), (660, 66.0, 54.0),
         (700, 69.0, 57.0), (740, 70.5, 59.0), (780, 70.9, 60.5)]
FALL = [(800, 69.0, 62.0), (820, 66.5, 63.5), (840, 64.0, 63.8)]


class TestIgnition:
    def test_a_climb_of_2_25_c_a_minute_lights_the_flame_timed_at_the_lowest_reading(self):
        obs = boiler.BurnerObserver(CFG)
        assert feed_all(obs, QUIET) == []
        events = feed_all(obs, CLIMB[:3])
        assert [e.kind for e in events] == [KIND.FLAME_ON]
        assert events[0].ts == T0 + 600
        assert events[0].pause_s is None
        assert events[0].likely_cut_out is False
        v = obs.view(T0 + 640)
        assert v.lit and v.flame_on_ts == T0 + 600 and not v.stale

    def test_a_slower_climb_does_not(self):
        obs = boiler.BurnerObserver(CFG)
        rows = QUIET + [(600 + 20 * i, 55.0 + 0.5 * i, 50.0) for i in range(1, 12)]
        # 0.5 °C a report, 1.5 °C a minute: a room warming, not an ignition.
        assert feed_all(obs, rows) == []
        assert not obs.view(T0 + 800).lit

    def test_the_ignition_threshold_is_the_configurations(self):
        cfg = parameters.BoilerObserverConfig(ignite_rate_c_per_min=1.0)
        obs = boiler.BurnerObserver(cfg)
        rows = QUIET + [(600 + 20 * i, 55.0 + 0.5 * i, 50.0) for i in range(1, 6)]
        assert [e.kind for e in feed_all(obs, rows)] == [KIND.FLAME_ON]

    def test_a_climb_seen_only_by_the_tick_is_found(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, [(0, 55.0, 50.0)])
        # The first report left no slope; a flat sensor then jumps: found once
        # the history covers the window.
        assert obs.feed(sample(20, 59.0, 50.0)) == []
        events = obs.tick(T0 + 60)
        assert [e.kind for e in events] == [KIND.FLAME_ON]
        assert events[0].ts == T0

    def test_the_next_flame_carries_the_pause_since_the_last_peak(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL)
        obs.tick(T0 + 900)
        relight = [(1000, 59.8, 59.8), (1020, 59.5, 59.8), (1040, 62.0, 59.9), (1060, 65.0, 60.5)]
        events = feed_all(obs, relight)
        ons = [e for e in events if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1
        assert ons[0].ts == T0 + 1020
        assert ons[0].pause_s == pytest.approx(1020 - 780)

    def test_a_burn_already_under_way_at_start_up_is_lit(self):
        obs = boiler.BurnerObserver(CFG)
        events = obs.feed(sample(0, 66.0, 54.0))
        assert [e.kind for e in events] == [KIND.FLAME_ON]
        assert events[0].ts == T0 and events[0].pause_s is None
        assert obs.view(T0).lit

    @pytest.mark.parametrize("flow,ret", [
        (66.0, 62.0),    # gap under 5
        (56.0, 40.0),    # flow under 58
    ])
    def test_a_warm_loop_at_start_up_is_not_a_burn(self, flow, ret):
        obs = boiler.BurnerObserver(CFG)
        assert obs.feed(sample(0, flow, ret)) == []
        assert not obs.view(T0).lit

    def test_the_start_up_rule_applies_to_the_first_report_only(self):
        obs = boiler.BurnerObserver(CFG)
        assert obs.feed(sample(0, 50.0, 45.0)) == []
        # A hot, open gap later, with no climb: not an ignition.
        assert obs.feed(sample(30, 59.0, 45.0)) == []
        assert not obs.view(T0 + 30).lit


class TestFlameOut:
    def test_the_fast_rule_flags_a_cut_out_at_the_first_drop(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB)
        events = feed_all(obs, FALL[:1])
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        out = events[0]
        assert out.likely_cut_out and out.ts == T0 + 800
        assert out.peak_flow_c == 70.9
        assert out.burn_s == pytest.approx(780 - 600)
        assert not obs.view(T0 + 800).lit
        assert obs.view(T0 + 800).last_flame_out_ts == T0 + 800

    def test_a_drop_below_the_peak_threshold_is_not_a_cut_out(self):
        obs = boiler.BurnerObserver(CFG)
        rows = [(t, min(f, 67.0), r) for t, f, r in CLIMB]
        feed_all(obs, QUIET + rows)
        assert feed_all(obs, [(800, 65.8, 62.0)]) == []
        assert obs.view(T0 + 800).lit

    def test_a_drop_smaller_than_one_degree_is_not_a_cut_out(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB)
        assert feed_all(obs, [(800, 70.5, 62.0)]) == []

    def test_a_wide_gap_is_not_a_cut_out(self):
        # The modulation step of 5 Dec 02:55:35: 68.3 °C with a 12 °C gap.
        obs = boiler.BurnerObserver(CFG)
        rows = [(t, f, min(r, 56.0)) for t, f, r in CLIMB]
        feed_all(obs, QUIET + rows)
        assert feed_all(obs, [(800, 67.0, 55.0)]) == []
        assert obs.view(T0 + 800).lit

    def test_a_slow_fall_is_a_cut_out_as_soon_as_it_is_a_degree_below_the_peak(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB)
        events = feed_all(obs, [(790, 70.4, 61.0), (800, 70.0, 62.0), (810, 69.8, 63.0),
                                (820, 69.5, 63.4), (830, 69.0, 63.8)])
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        assert events[0].likely_cut_out
        assert events[0].ts == T0 + 810   # 70.9 - 1.1

    def test_the_gap_closing_ends_a_burn_that_never_reached_the_cut_out(self):
        obs = boiler.BurnerObserver(CFG)
        rows = [(600, 54.5, 50.0), (620, 59.0, 51.0), (640, 63.0, 52.0), (700, 64.5, 55.0),
                (760, 64.8, 58.0)]
        feed_all(obs, QUIET + rows)
        events = feed_all(obs, [(790, 63.0, 61.0), (820, 61.5, 61.0), (850, 60.0, 61.0)])
        outs = [e for e in events if e.kind is KIND.FLAME_OUT]
        assert len(outs) == 1
        assert outs[0].likely_cut_out is False
        assert outs[0].peak_flow_c == 64.8
        assert outs[0].burn_s == pytest.approx(760 - 600)

    def test_a_tick_ends_a_burn_when_the_pipes_stop_reporting_flat(self):
        # Converged and flat: no report to feed, the rule is read on the tick.
        obs = boiler.BurnerObserver(CFG)
        rows = [(600, 54.5, 50.0), (620, 59.0, 51.0), (640, 63.0, 52.0), (700, 63.5, 55.0),
                (740, 63.5, 57.5), (800, 64.1, 63.2)]
        feed_all(obs, QUIET + rows)
        # Gap 0.9, but the flow still rose 0.6 °C/min over the last minute.
        assert obs.view(T0 + 800).lit
        events = obs.tick(T0 + 870)
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        assert events[0].ts == T0 + 870
        assert not obs.view(T0 + 870).lit

    def test_the_peak_is_the_top_of_the_last_fall_not_the_highest_reading(self):
        obs = boiler.BurnerObserver(CFG)
        rows = [(600, 54.5, 50.0), (620, 59.0, 51.0), (640, 63.0, 52.0), (660, 68.3, 53.0),
                (700, 64.0, 56.0), (760, 64.8, 58.0), (800, 65.0, 60.0)]
        feed_all(obs, QUIET + rows)
        events = feed_all(obs, [(830, 63.0, 62.5), (860, 61.0, 62.0), (890, 60.0, 61.5)])
        outs = [e for e in events if e.kind is KIND.FLAME_OUT]
        assert len(outs) == 1
        assert outs[0].peak_flow_c == 65.0
        assert outs[0].burn_s == pytest.approx(800 - 600)


class TestHowABurnEnded:
    def run_to_end(self, tail):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL[:1])
        events = feed_all(obs, tail)
        events += obs.tick(T0 + 800 + 130)
        return [e for e in events if e.kind is KIND.ENDED_BY], obs

    def test_the_pipes_converging_is_a_cut_out(self):
        ended, _ = self.run_to_end([(820, 66.5, 63.5), (860, 64.0, 63.8), (900, 63.0, 63.2)])
        assert len(ended) == 1
        assert ended[0].ended_by == boiler.ENDED_BY_CUT_OUT
        assert ended[0].ts == T0 + 800 + CFG.call_end_window_s

    def test_the_return_overtaking_the_flow_is_the_call_ending(self):
        ended, _ = self.run_to_end([(820, 64.0, 64.5), (850, 61.0, 63.0), (890, 58.0, 61.0)])
        assert [e.ended_by for e in ended] == [boiler.ENDED_BY_CALL]

    def test_an_overtake_before_the_flame_out_was_seen_counts(self):
        # The return crossed the flow after the peak and before the fast rule
        # saw the drop (a late report).
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB)
        feed_all(obs, [(785, 70.9, 72.5)])
        events = feed_all(obs, [(800, 69.0, 71.0)])
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        ended = obs.tick(T0 + 930)
        assert ended[0].ended_by == boiler.ENDED_BY_CALL

    def test_an_overtake_after_the_window_is_not_counted(self):
        ended, _ = self.run_to_end([(820, 66.5, 63.5), (860, 64.0, 63.8), (950, 61.0, 63.0)])
        assert [e.ended_by for e in ended] == [boiler.ENDED_BY_CUT_OUT]

    def test_unusable_pipes_at_that_moment_leave_it_unknown(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL[:1])
        obs.feed(sample(830, None, 63.0))
        ended = obs.tick(T0 + 930)
        assert [e.ended_by for e in ended] == [None]

    def test_a_relight_inside_the_window_resolves_the_ending_first(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL[:1])
        feed_all(obs, [(810, 66.0, 64.0), (820, 60.0, 60.5), (840, 59.5, 59.8)])
        events = feed_all(obs, [(850, 59.2, 59.8), (870, 62.5, 60.0), (890, 65.0, 60.5)])
        kinds = [e.kind for e in events]
        assert kinds == [KIND.ENDED_BY, KIND.FLAME_ON]
        assert events[0].ended_by == boiler.ENDED_BY_CUT_OUT
        assert events[1].ts == T0 + 850


class TestStaleAndBadReadings:
    def test_nothing_fed_is_stale(self):
        assert boiler.BurnerObserver(CFG).view(T0).stale

    def test_good_samples_are_not_stale(self):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 55.0, 50.0))
        v = obs.view(T0 + 10)
        assert not v.stale and v.flow_c == 55.0 and v.return_c == 50.0

    @pytest.mark.parametrize("flow,ret", [
        (None, 50.0), (55.0, None), (4.9, 50.0), (55.0, 95.1), (math.nan, 50.0),
        (55.0, math.inf), (-40.0, 50.0), (150.0, 50.0),
    ])
    def test_an_unavailable_or_implausible_value_makes_it_stale_until_a_good_report(
            self, flow, ret):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 55.0, 50.0))
        assert obs.feed(sample(60, flow, ret)) == []
        v = obs.view(T0 + 60)
        assert v.stale and v.flow_c is None and v.return_c is None
        obs.feed(sample(90, 55.0, 50.0))
        assert not obs.view(T0 + 90).stale

    def test_the_range_edges_are_plausible(self):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 5.0, 95.0))
        assert not obs.view(T0).stale

    def test_silence_for_15_minutes_is_stale_and_14_is_not(self):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 55.0, 50.0))
        assert not obs.view(T0 + 899).stale
        assert obs.view(T0 + 900).stale

    def test_a_heartbeat_every_10_minutes_keeps_it_fresh(self):
        obs = boiler.BurnerObserver(CFG)
        for k in range(6):
            obs.feed(sample(600 * k, 55.0, 50.0))
            obs.tick(T0 + 600 * k + 300)
            assert not obs.view(T0 + 600 * k + 599).stale

    def test_a_bad_sample_is_kept_out_of_the_slopes(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET)
        obs.feed(sample(595, 90.0, None))
        events = feed_all(obs, [(600, 55.0, 50.0)])
        assert events == []
        assert obs.view(T0 + 600).flow_slope_c_per_min == pytest.approx(0.0)

    def test_a_burn_in_progress_is_closed_at_the_last_good_report_after_15_minutes(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB[:5])
        events = obs.tick(T0 + 700 + 900)
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        assert events[0].ts == T0 + 700
        assert events[0].likely_cut_out is False
        assert not obs.view(T0 + 1700).lit
        assert obs.view(T0 + 1700).stale
        # Only once.
        assert obs.tick(T0 + 1800) == []

    def test_the_gap_forgets_the_slopes_and_the_next_report_starts_afresh(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB[:5])
        obs.tick(T0 + 1700)
        # An hour-old low reading must not make the new one a climb.
        events = obs.feed(sample(1800, 59.0, 57.0))
        assert events == []
        assert obs.view(T0 + 1800).flow_slope_c_per_min is None
        assert not obs.view(T0 + 1800).stale

    def test_the_gap_found_by_the_next_report_closes_the_burn_too(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB[:5])
        events = obs.feed(sample(700 + 1000, 58.0, 54.0))
        assert [e.kind for e in events][:1] == [KIND.FLAME_OUT]
        assert events[0].ts == T0 + 700

    def test_a_pending_ending_is_unknown_when_the_gap_closes_it(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL[:1])
        obs.feed(sample(805, None, 63.0))
        events = obs.tick(T0 + 810 + 905)
        ended = [e for e in events if e.kind is KIND.ENDED_BY]
        assert [e.ended_by for e in ended] == [None]

    def test_a_restart_in_a_burn_is_the_start_up_rule(self):
        fresh = boiler.BurnerObserver(CFG)
        events = fresh.feed(sample(700, 69.0, 57.0))
        assert [e.kind for e in events] == [KIND.FLAME_ON]
        assert fresh.view(T0 + 700).lit


class TestTimeGoingBackwards:
    def test_a_sample_older_than_the_last_is_ignored(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET)
        before = obs.view(T0 + 600)
        assert obs.feed(sample(100, 80.0, 20.0)) == []
        assert obs.view(T0 + 600) == before

    def test_a_sample_at_the_same_time_is_taken(self):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 55.0, 50.0))
        obs.feed(sample(0, 56.0, 50.0))
        assert obs.view(T0).flow_c == 56.0

    @pytest.mark.parametrize("ts", [math.nan, math.inf, -math.inf])
    def test_a_sample_with_no_time_is_ignored(self, ts):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 55.0, 50.0))
        assert obs.feed(boiler.PipeSample(ts, 55.0, 50.0)) == []
        assert obs.view(T0).flow_c == 55.0

    def test_a_tick_into_the_past_is_ignored(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL[:1])
        assert obs.tick(T0 + 100) == []
        assert obs.tick(math.nan) == []

    def test_a_late_sample_after_a_later_tick_is_still_taken_in_order(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET)
        obs.tick(T0 + 700)
        events = feed_all(obs, [(650, 55.5, 50.0)])
        assert events == []
        assert obs.view(T0 + 700).flow_c == 55.5

    def test_a_tick_before_any_report_does_nothing(self):
        obs = boiler.BurnerObserver(CFG)
        assert obs.tick(T0) == []
        assert obs.pause_points() == []


class TestView:
    def test_the_slope_is_per_minute_over_the_window(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, [(0, 50.0, 40.0), (30, 52.0, 40.0), (60, 53.0, 40.0)])
        assert obs.view(T0 + 60).flow_slope_c_per_min == pytest.approx(3.0)

    def test_the_slope_is_unknown_until_the_history_covers_the_window(self):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 50.0, 40.0))
        assert obs.view(T0 + 30).flow_slope_c_per_min is None

    def test_a_flat_sensor_has_no_slope_however_long_since_the_report(self):
        obs = boiler.BurnerObserver(CFG)
        obs.feed(sample(0, 50.0, 40.0))
        assert obs.view(T0 + 500).flow_slope_c_per_min == pytest.approx(0.0)

    def test_the_view_changes_nothing(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB)
        a = obs.view(T0 + 800)
        b = obs.view(T0 + 800)
        assert a == b

    def test_a_long_burn_does_not_keep_every_reading_for_ever(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB[:4])
        for k in range(5000):
            flow = 65.0 + (0.5 if k % 2 else 0.0)
            obs.feed(sample(700 + 20 * k, flow, 55.0))
        assert obs.view(T0 + 700 + 20 * 4999).lit
        assert len(obs._burn) <= 2000


class TestPausePoints:
    def test_the_points_run_from_the_peak_and_grow_with_each_new_flow_value(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL)
        points = obs.pause_points()
        assert points[0] == (T0 + 780, 70.9)
        assert [f for _, f in points] == [70.9, 69.0, 66.5, 64.0]

    def test_a_return_only_report_adds_no_point(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL)
        n = len(obs.pause_points())
        obs.feed(sample(850, 64.0, 63.7))
        assert len(obs.pause_points()) == n

    def test_the_points_are_a_copy(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL)
        obs.pause_points().clear()
        assert obs.pause_points()

    def test_a_relight_cuts_the_pause_at_the_lowest_reading(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + FALL)
        feed_all(obs, [(1000, 59.5, 59.8), (1020, 59.0, 59.8), (1040, 62.0, 59.9),
                       (1060, 65.0, 60.5)])
        points = obs.pause_points()
        assert points[-1] == (T0 + 1020, 59.0)

    def test_before_the_first_flame_out_there_is_no_pause(self):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET)
        assert obs.pause_points() == []


class TestStatus:
    def make(self):
        return boiler.BurnerObserver(CFG)

    def test_nothing_called_and_not_burning_is_idle(self):
        obs = self.make()
        feed_all(obs, QUIET)
        assert obs.status(T0 + 590, False) == boiler.STATUS_IDLE

    def test_a_call_shown_after_a_restart_waits_for_the_burner(self):
        obs = self.make()
        obs.feed(sample(0, 40.0, 38.0))
        assert obs.status(T0, True) == boiler.STATUS_STARTING

    def test_a_new_call_after_idle_is_starting(self):
        obs = self.make()
        feed_all(obs, QUIET)
        assert obs.status(T0 + 100, False) == boiler.STATUS_IDLE
        assert obs.status(T0 + 200, True) == boiler.STATUS_STARTING

    def test_a_call_already_shown_when_idle_began_is_not_a_new_call_until_the_pump_starts(self):
        obs = self.make()
        feed_all(obs, QUIET)
        assert obs.status(T0 + 100, True) == boiler.STATUS_STARTING
        assert obs.status(T0 + 200, False) == boiler.STATUS_IDLE
        # Called again: a change, so starting.
        assert obs.status(T0 + 250, True) == boiler.STATUS_STARTING

    def test_the_pump_starting_on_cold_radiators_is_starting_while_the_call_is_still_shown(self):
        # The call ended through the bypass but Tado still shows it (1-3 min);
        # 3 min on, the return falls 3 °C/min: the pump starts for a new call.
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        obs.status(T0 + 780, True)
        feed_all(obs, [(790, 70.0, 71.8), (800, 68.0, 71.0)])
        assert obs.status(T0 + 800, True) == boiler.STATUS_IDLE
        feed_all(obs, [(900, 60.0, 62.0)])
        assert obs.status(T0 + 900, True) == boiler.STATUS_IDLE
        feed_all(obs, [(960, 59.0, 61.0), (1040, 58.0, 59.0), (1060, 57.5, 58.0)])
        assert obs.status(T0 + 1060, True) == boiler.STATUS_STARTING

    def test_a_falling_return_before_3_minutes_or_a_slow_one_is_not_a_pump_start(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        obs.status(T0 + 780, True)
        feed_all(obs, [(790, 70.0, 71.8), (800, 68.0, 71.0), (900, 60.0, 62.0), (940, 59.0, 59.0)])
        assert obs.status(T0 + 940, True) == boiler.STATUS_IDLE       # 140 s after the idle
        feed_all(obs, [(1000, 58.5, 58.6), (1060, 58.0, 58.0)])
        assert obs.status(T0 + 1060, True) == boiler.STATUS_IDLE      # return falling 0.6 °C/min

    def test_a_flame_is_firing_and_a_cut_out_is_paused_while_called(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        assert obs.status(T0 + 780, True) == boiler.STATUS_FIRING
        feed_all(obs, FALL[:1])
        assert obs.status(T0 + 800, True) == boiler.STATUS_PAUSED

    def test_a_flame_out_with_the_return_overtaking_is_idle(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        obs.status(T0 + 780, True)
        feed_all(obs, [(790, 70.0, 71.8), (800, 68.0, 71.0)])
        assert obs.status(T0 + 800, True) == boiler.STATUS_IDLE

    def test_a_flame_out_with_no_call_is_idle(self):
        obs = self.make()
        feed_all(obs, QUIET + CLIMB)
        assert obs.status(T0 + 780, False) == boiler.STATUS_FIRING
        feed_all(obs, FALL[:1])
        assert obs.status(T0 + 800, False) == boiler.STATUS_IDLE

    def test_the_call_ending_during_a_pause_is_idle(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        obs.status(T0 + 780, True)
        feed_all(obs, FALL[:1])
        assert obs.status(T0 + 800, True) == boiler.STATUS_PAUSED
        assert obs.status(T0 + 830, False) == boiler.STATUS_IDLE

    def test_a_pause_longer_than_10_minutes_is_idle(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        obs.status(T0 + 780, True)
        feed_all(obs, FALL[:1])
        obs.status(T0 + 800, True)
        feed_all(obs, [(900, 63.0, 63.0)])
        assert obs.status(T0 + 800 + 599, True) == boiler.STATUS_PAUSED
        assert obs.status(T0 + 800 + 600, True) == boiler.STATUS_IDLE

    def test_a_relight_is_firing_again(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 590, True)
        feed_all(obs, CLIMB)
        obs.status(T0 + 780, True)
        feed_all(obs, FALL[:1])
        obs.status(T0 + 800, True)
        feed_all(obs, [(1000, 59.8, 59.8), (1020, 59.5, 59.8), (1040, 62.0, 59.9),
                       (1060, 65.0, 60.5)])
        assert obs.status(T0 + 1060, True) == boiler.STATUS_FIRING

    def test_the_status_is_kept_while_the_pipes_cannot_be_read(self):
        obs = self.make()
        feed_all(obs, QUIET + CLIMB)
        assert obs.status(T0 + 780, True) == boiler.STATUS_FIRING
        obs.feed(sample(800, None, None))
        assert obs.status(T0 + 800, True) == boiler.STATUS_FIRING

    def test_a_gap_makes_it_idle(self):
        obs = self.make()
        feed_all(obs, QUIET + CLIMB)
        obs.status(T0 + 780, True)
        obs.tick(T0 + 780 + 900)
        assert obs.status(T0 + 780 + 900, True) == boiler.STATUS_IDLE

    def test_before_any_report_it_is_idle(self):
        assert self.make().status(T0, True) == boiler.STATUS_IDLE

    def test_a_status_time_in_the_past_changes_nothing(self):
        obs = self.make()
        feed_all(obs, QUIET)
        obs.status(T0 + 500, False)
        assert obs.status(T0 + 100, True) == boiler.STATUS_IDLE
        assert obs.status(math.nan, True) == boiler.STATUS_IDLE


class TestLoopDecayEstimate:
    TAU = CFG.decay_tau_s

    def curve(self, tc, amplitude=14.0, span=300.0, step=20.0, start=0.0, skip=CFG.decay_skip_s):
        """Readings of an exact decay, counted from a peak at ``start``."""
        points = [(T0 + start, tc + amplitude)]
        t = skip
        while t <= span:
            points.append((T0 + start + t, round(tc + amplitude * math.exp(-(t - skip) / self.TAU), 3)))
            t += step
        return points

    def test_it_finds_the_asymptote_and_adds_the_offset(self):
        est = boiler.loop_decay_estimate(self.curve(52.0), CFG)
        assert est == pytest.approx(52.0 + CFG.decay_offset_c, abs=0.05)

    def test_the_readings_of_the_first_40_seconds_are_not_used(self):
        points = self.curve(52.0)
        points.insert(1, (T0 + 10.0, 90.0))
        points.insert(2, (T0 + 20.0, 85.0))
        est = boiler.loop_decay_estimate(points, CFG)
        assert est == pytest.approx(52.0 + CFG.decay_offset_c, abs=0.05)

    def test_unsorted_points_are_sorted(self):
        points = list(reversed(self.curve(52.0)))
        assert boiler.loop_decay_estimate(points, CFG) == pytest.approx(53.5, abs=0.05)

    def test_a_flow_still_falling_slowly_gives_a_warm_store(self):
        warm = boiler.loop_decay_estimate(self.curve(59.0, amplitude=5.0), CFG)
        cool = boiler.loop_decay_estimate(self.curve(51.0, amplitude=13.0), CFG)
        assert warm > cool

    def test_too_few_points_is_none(self):
        points = [(T0, 70.0), (T0 + 60, 66.0), (T0 + 120, 63.0), (T0 + 180, 61.0)]
        assert boiler.loop_decay_estimate(points, CFG) is None   # 3 after the skip

    def test_a_pause_shorter_than_90_seconds_after_the_skip_is_none(self):
        points = [(T0, 70.0)] + [(T0 + 40 + 10 * k, 66.0 - k) for k in range(6)]
        assert boiler.loop_decay_estimate(points, CFG) is None

    def test_a_rising_flow_is_not_a_decay(self):
        points = [(T0, 60.0)] + [(T0 + 40 + 20 * k, 52.0 + 1.5 * k) for k in range(12)]
        assert boiler.loop_decay_estimate(points, CFG) is None

    def test_identical_times_are_degenerate(self):
        points = [(T0, 70.0)] + [(T0 + 100, 60.0)] * 6
        assert boiler.loop_decay_estimate(points, CFG) is None

    def test_no_points_is_none(self):
        assert boiler.loop_decay_estimate([], CFG) is None

    def test_values_that_are_not_numbers_are_left_out(self):
        points = self.curve(52.0)
        points.append((T0 + 310, math.nan))
        points.append((math.nan, 55.0))
        points.append((T0 + 320, 200.0))
        assert boiler.loop_decay_estimate(points, CFG) == pytest.approx(53.5, abs=0.05)

    def test_an_asymptote_that_is_no_temperature_is_none(self):
        # Readings that all lie above 5 °C but decay towards -10 °C.
        assert boiler.loop_decay_estimate(self.curve(-10.0, amplitude=70.0, span=250.0), CFG) is None

    def test_the_time_constant_is_the_configurations(self):
        cfg = parameters.BoilerObserverConfig(decay_tau_s=0.0)
        assert boiler.loop_decay_estimate(self.curve(52.0), cfg) is None

    def test_the_minimum_points_are_the_configurations(self):
        cfg = parameters.BoilerObserverConfig(decay_min_points=30)
        assert boiler.loop_decay_estimate(self.curve(52.0), cfg) is None


class TestStopRuleTests:
    def test_already_full_needs_the_flow_at_the_setting_a_rise_and_a_small_gap(self):
        assert boiler.already_full(65.0, 59.0, 3.0, 64.0, 7.5, 2.0)
        assert boiler.already_full(64.0, 56.5, 2.0, 64.0, 7.5, 2.0)             # all on the edge
        assert not boiler.already_full(63.9, 59.0, 3.0, 64.0, 7.5, 2.0)        # flow short
        assert not boiler.already_full(65.0, 59.0, 1.9, 64.0, 7.5, 2.0)        # not rising enough
        assert not boiler.already_full(65.0, 57.4, 3.0, 64.0, 7.5, 2.0)        # gap 7.6
        assert not boiler.already_full(66.0, 50.0, 3.0, 64.0, 7.5, 2.0)        # room in the cylinder

    def test_already_full_with_a_slope_that_is_not_a_number_is_false(self):
        assert not boiler.already_full(65.0, 59.0, math.nan, 64.0, 7.5, 2.0)

    def test_minimum_output_needs_the_flow_over_the_setting_and_a_small_gap(self):
        assert boiler.minimum_output(65.0, 58.0, 64.0, 1.0, 7.5)
        assert boiler.minimum_output(65.0, 57.5, 64.0, 1.0, 7.5)              # on the edge
        assert not boiler.minimum_output(64.9, 58.0, 64.0, 1.0, 7.5)          # flow short
        assert not boiler.minimum_output(65.0, 57.4, 64.0, 1.0, 7.5)          # gap 7.6
        # flow alone is wrong: 68.3 with a 12 °C gap (5 Dec 02:55:35)
        assert not boiler.minimum_output(68.3, 56.3, 64.0, 1.0, 7.5)

    def test_the_conservative_gap_is_tighter(self):
        assert boiler.minimum_output(65.5, 58.8, 64.0, 1.0, 7.5)
        assert not boiler.minimum_output(65.5, 58.8, 64.0, 1.0, 6.5)

    def test_minimum_output_with_a_value_that_is_not_a_number_is_false(self):
        assert not boiler.minimum_output(math.nan, 58.0, 64.0, 1.0, 7.5)
        assert not boiler.minimum_output(65.0, math.nan, 64.0, 1.0, 7.5)
