"""The relight guard (2.28.3): a climb after a call ended is the pump's
overrun sloshing the loop, timed from the return overtaking the flow, and a
climb the guard set aside is lit after all when its gap stays open.

The recorded sloshes: 4 Dec 17:49:14 (``pipes_2026_12_04_05.json``), 5 Dec
18:20:13 (``pipes_2026_12_05_evening.json``) and 6 Dec 01:12:43, 11:20:03
(A), 11:51:01 (B) and 12:47:42 (C) (``pipes_2026_12_06_midday.json``, every
recorded value in three spans, the readings the thermal pads inflated left
out).  Measured from the first reading with the return above the flow they
start 0-20.4 s after it; from the burn's peak 49.8-70.2 s.  The nearest real
relight after an overtaken burn: 6 Dec 11:44:03, 80 s after the 11:42:43
overtake.  The guard is 60 s: 39.6 s over the latest slosh, 20 s under that
relight.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from tests.pure_modules import boiler, hotwater_controller, parameters

FIXTURES = Path(__file__).parent / "fixtures"
CFG = parameters.BoilerObserverConfig()
KIND = boiler.BurnerEventKind
MIDDAY = "pipes_2026_12_06_midday.json"


def utc(day: int, h: int, m: int, s: float = 0.0) -> float:
    return dt.datetime(2026, 12, day, h, m, tzinfo=dt.UTC).timestamp() + s


class Replay:
    """A fixture fed report by report with a tick every 60 s; a fixture with
    ``spans`` gets a fresh observer for each (the left-out stretches are
    gaps).  ``held`` lists every climb set aside: (its start, the overtake,
    the burn's peak, when it was set aside), and ``dropped`` / ``lit`` what
    became of it."""

    def __init__(self, name: str, cfg: parameters.BoilerObserverConfig = CFG) -> None:
        data = json.loads((FIXTURES / name).read_text())
        self.data = data
        self.events: list[tuple[float, boiler.BurnerEvent]] = []
        self.held: list[dict] = []
        spans = data.get("spans") or [[-float("inf"), float("inf")]]
        for start, end in spans:
            rows = sorted([(t, "f", v) for t, v in data["flow"] if start <= t < end]
                          + [(t, "r", v) for t, v in data["return"] if start <= t < end])
            self._span(cfg, rows, rows[-1][0] + 600.0)

    def _span(self, cfg, rows, end) -> None:
        obs = boiler.BurnerObserver(cfg)
        flow = ret = None
        tick = (rows[0][0] // 60 + 1) * 60

        def take(now, events):
            self.events += [(now, e) for e in events]
            since = obs.held_since
            if since is not None and (not self.held or self.held[-1]["start"] != since):
                self.held.append({"start": since, "overtake": obs._overtake_ts,
                                  "peak": obs._last_end_ts, "at": now, "end": None})
            elif since is None and self.held and self.held[-1]["end"] is None:
                lit = any(e.kind is KIND.FLAME_ON for e in events)
                self.held[-1]["end"] = ("lit" if lit else "dropped", now)

        for ts, kind, value in rows:
            while tick <= ts:
                take(tick, obs.tick(tick))
                tick += 60
            if kind == "f":
                flow = value
            else:
                ret = value
            take(ts, obs.feed(boiler.PipeSample(ts, flow, ret)))
        while tick <= end:
            take(tick, obs.tick(tick))
            tick += 60

    def of(self, kind):
        return [e for _, e in self.events if e.kind is kind]


@pytest.fixture(scope="module")
def midday() -> Replay:
    return Replay(MIDDAY)


@pytest.fixture(scope="module")
def recorded() -> dict[str, Replay]:
    return {"4-5 Dec": Replay("pipes_2026_12_04_05.json"),
            "5 Dec evening": Replay("pipes_2026_12_05_evening.json"),
            "6 Dec morning": Replay("pipes_2026_12_06_morning.json"),
            "6 Dec midday": Replay(MIDDAY)}


# ---------------------------------------------------------------------------
# The recorded sloshes
# ---------------------------------------------------------------------------

class TestTheSixRecordedSloshes:
    def test_the_guard_is_60_s_and_the_confirmation_120(self):
        assert CFG.relight_guard_s == 60.0 and CFG.relight_confirm_s == 120.0
        assert boiler.CONFIRM_SPACING_S == 10.0

    def test_every_slosh_is_set_aside_then_dropped_and_nothing_else_is_held(self, recorded):
        held = [(name, h) for name, rep in recorded.items() for h in rep.held]
        starts = sorted(h["start"] for _, h in held)
        assert starts == pytest.approx(sorted((
            utc(4, 17, 49, 14), utc(5, 18, 20, 13), utc(6, 1, 12, 43.8), utc(6, 11, 20, 3.4),
            utc(6, 11, 51, 1.5), utc(6, 12, 47, 42.8))), abs=1.0)
        for _, h in held:
            assert h["end"][0] == "dropped"
        # The 6 Dec morning has no slosh.
        assert recorded["6 Dec morning"].held == []

    def test_from_the_overtake_they_start_within_20_4_s_from_the_peak_up_to_70(self, recorded):
        held = [h for rep in recorded.values() for h in rep.held]
        from_overtake = [h["start"] - h["overtake"] for h in held]
        from_peak = [h["start"] - h["peak"] for h in held]
        assert max(from_overtake) == pytest.approx(20.4, abs=0.1)
        assert min(from_overtake) == pytest.approx(0.0, abs=0.01)
        assert min(from_peak) == pytest.approx(49.8, abs=0.2)
        assert max(from_peak) == pytest.approx(70.2, abs=0.1)
        # 39.6 s to spare under the guard.
        assert CFG.relight_guard_s - max(from_overtake) >= 39.5

    def test_the_fixtures_slosh_table_is_the_observers(self, midday):
        table = midday.data["sloshes"]
        assert [s["label"] for s in table] == ["night", "A", "B", "C"]
        for row, h in zip(table, midday.held, strict=True):
            assert (row["overtake"], row["climb"], row["peak"]) == pytest.approx(
                (h["overtake"], h["start"], h["peak"]), abs=0.01)

    def test_no_slosh_is_lit(self, recorded):
        for rep in recorded.values():
            ons = rep.of(KIND.FLAME_ON)
            for h in rep.held:
                assert not [e for e in ons if abs(e.ts - h["start"]) <= 120]

    def test_every_slosh_has_closed_its_gap_at_the_test(self, recorded):
        """A flame keeps the flow above the return: at the first picture 120 s
        or more after each slosh began, the gap is under 3 °C (it is -1.8 to
        +0.9 on the recorded ones)."""
        for name, rep in recorded.items():
            data = rep.data
            flows = sorted(data["flow"])
            rets = sorted(data["return"])
            for h in rep.held:
                when = h["end"][1]
                assert h["start"] + CFG.relight_confirm_s <= when <= h["start"] + 200, name
                flow = [v for t, v in flows if t <= when][-1]
                ret = [v for t, v in rets if t <= when][-1]
                assert flow - ret < CFG.off_gap_c, name
                assert -2.1 <= flow - ret <= 1.1, name

    def test_c_is_held_with_40_s_to_spare(self, midday):
        c = midday.held[-1]
        assert c["start"] - c["overtake"] == pytest.approx(19.4, abs=0.1)
        assert CFG.relight_guard_s - (c["start"] - c["overtake"]) == pytest.approx(40.6, abs=0.1)
        # From the burn's own peak (the top of its last fall, 12:46:33) it began
        # 69.6 s later, and from its highest reading (12:45:53, 65.5 °C, the
        # node's peak) 109 s: an anchor on the peak spreads the sloshes over
        # 50-109 s, where the real relights after a stop begin (129-150 s).
        assert c["start"] - c["peak"] == pytest.approx(69.6, abs=0.1)
        highest = max((v, t) for t, v in midday.data["flow"]
                      if utc(6, 12, 38) <= t <= utc(6, 12, 47))
        assert highest[0] == 65.5 and c["start"] - highest[1] == pytest.approx(109.3, abs=0.5)

    def test_c_with_a_finer_slope_is_still_no_flame(self):
        """With a 40-s slope C's climb (2.5 °C in 40 s) is fast enough to be
        an ignition; the guard holds it all the same."""
        fine = dataclasses.replace(CFG, slope_window_s=40.0)
        rep = Replay(MIDDAY, fine)
        assert [h["end"][0] for h in rep.held if abs(h["start"] - utc(6, 12, 47, 42.8)) < 1] \
            == ["dropped"]
        assert not [e for e in rep.of(KIND.FLAME_ON) if abs(e.ts - utc(6, 12, 47, 42.8)) <= 120]
        # Without the guard the same slope lights it.
        bare = Replay(MIDDAY, dataclasses.replace(fine, relight_guard_s=0.0))
        assert [e for e in bare.of(KIND.FLAME_ON) if abs(e.ts - utc(6, 12, 47, 42.8)) <= 1]


class TestTheRealBurnsAreUnchanged:
    def test_the_four_burns_after_the_flash_are_found_as_live(self, midday):
        starts = [e.ts for e in midday.of(KIND.FLAME_ON) if e.ts >= utc(6, 12, 28)]
        live = [b["start"] for b in midday.data["live_burns"] if b["start"] >= utc(6, 12, 28)]
        assert starts == pytest.approx(live, abs=1.0)
        assert len(starts) == 4

    def test_with_the_guard_off_only_the_sloshes_are_added(self, recorded):
        """Every flame the observer lights with the guard off is lit with it
        on, at the same time, but the six sloshes."""
        for name, rep in recorded.items():
            bare = Replay({"4-5 Dec": "pipes_2026_12_04_05.json",
                           "5 Dec evening": "pipes_2026_12_05_evening.json",
                           "6 Dec morning": "pipes_2026_12_06_morning.json",
                           "6 Dec midday": MIDDAY}[name],
                          dataclasses.replace(CFG, relight_guard_s=0.0))
            with_guard = {round(e.ts, 3) for e in rep.of(KIND.FLAME_ON)}
            without = {round(e.ts, 3) for e in bare.of(KIND.FLAME_ON)}
            assert with_guard <= without, name
            extra = sorted(without - with_guard)
            assert extra == pytest.approx(sorted(h["start"] for h in rep.held), abs=0.01), name

    def test_no_confirmed_flame_in_the_recordings(self, recorded):
        for rep in recorded.values():
            assert not [e for e in rep.of(KIND.FLAME_ON) if e.confirmed]


# ---------------------------------------------------------------------------
# Synthetic pipes
# ---------------------------------------------------------------------------

T0 = 1_800_000_000.0


def feed_all(obs, rows):
    events = []
    for t, flow, ret in rows:
        events += obs.feed(boiler.PipeSample(T0 + t, flow, ret))
    return events


QUIET = [(0, 40.0, 38.0), (300, 40.0, 38.0), (590, 40.0, 38.0)]
CLIMB = [(600, 44.0, 36.0), (620, 48.0, 36.0), (640, 52.0, 38.0), (660, 56.0, 40.0),
         (700, 60.0, 43.0), (760, 63.0, 45.0)]
# The call ends at a 65.6 °C peak (t=800): the valves shut, the flow falls,
# the return overtakes it at t=850 (by 3.75 °C).
PEAK = [(800, 65.6, 47.0)]
CALL_ENDS = [(820, 63.3, 52.0), (840, 57.9, 59.3), (850, 56.75, 60.5)]
# The pump's overrun: the flow climbs 2.7 °C/min from t=870 (20 s after the
# overtake) and the pipes come together again.
SLOSH = [(870, 56.0, 60.0), (890, 59.25, 55.8), (910, 59.44, 54.9), (930, 57.9, 56.9),
         (950, 56.75, 58.2), (990, 56.5, 57.0), (1010, 56.4, 56.6)]


def call_ended(obs):
    return feed_all(obs, QUIET + CLIMB + PEAK + CALL_ENDS)


class TestTheAnchor:
    def test_a_slosh_20_s_after_the_overtake_is_set_aside_and_dropped(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        events = feed_all(obs, SLOSH[:3])
        assert obs.held_since == T0 + 870
        assert not [e for e in events if e.kind is KIND.FLAME_ON]
        events += feed_all(obs, SLOSH[3:])
        events += obs.tick(T0 + 1100)
        assert obs.held_since is None
        assert [e.kind for e in events] == [KIND.ENDED_BY]
        assert events[0].ended_by == boiler.ENDED_BY_CALL
        assert not obs.view(T0 + 1100).lit

    def test_a_plateau_peak_90_s_before_the_flame_out_is_no_reason_to_light_it(self):
        """C's shape: the flow peaks, stays near it while the valve throttles,
        and the flame goes out 90 s later; the overtake and the slosh follow.
        From the peak the slosh begins 150 s on (an anchor on the peak would
        light it at any guard under that); from the overtake, 20 s."""
        obs = boiler.BurnerObserver(CFG)
        plateau = [(800, 65.6, 47.0), (830, 65.4, 48.0), (860, 65.3, 49.0), (890, 64.9, 50.0)]
        ends = [(910, 63.3, 52.0), (930, 57.9, 59.3), (940, 56.75, 60.5)]
        slosh = [(t + 90, f, r) for t, f, r in SLOSH]
        events = feed_all(obs, QUIET + CLIMB + plateau + ends)
        assert obs._last_end_ts == T0 + 800 and obs._overtake_ts == T0 + 940
        events = feed_all(obs, slosh)
        assert obs.held_since is None                  # set aside, then dropped
        assert not [e for e in events + obs.tick(T0 + 1300) if e.kind is KIND.FLAME_ON]

    def test_a_climb_that_began_before_the_overtake_is_lit(self):
        """A relight whose climb has begun when the return overtakes the flow
        (a cut-out, the pump mixing): the overtake came after it, so it is no
        overrun."""
        obs = boiler.BurnerObserver(CFG)
        cut = [(780, 68.4, 60.0), (800, 67.0, 61.0), (820, 64.0, 62.5), (840, 62.0, 62.5),
               (860, 61.5, 62.0)]
        feed_all(obs, QUIET + [(600, 44.0, 36.0), (640, 54.0, 40.0), (700, 62.0, 50.0),
                               (760, 67.0, 58.0)] + cut)
        assert not obs.view(T0 + 860).lit
        # The climb starts from 61.5 at t=860; at t=880 the return reads 1.6
        # above the flow (an overtake, while the ending is open), then the flame.
        events = feed_all(obs, [(880, 63.0, 64.6), (900, 66.0, 62.0), (920, 69.0, 62.5)])
        assert obs._overtake_ts == T0 + 880
        ons = [e for e in events if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 860 and not ons[0].confirmed

    def test_a_climb_60_s_after_the_overtake_is_lit_by_the_ordinary_rule(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        quiet = [(870, 56.0, 58.0), (890, 55.0, 57.0), (910, 54.0, 56.0)]
        relight = [(930, 58.0, 56.0), (950, 62.0, 56.5), (970, 66.0, 57.0)]
        feed_all(obs, quiet)
        ons = [e for e in feed_all(obs, relight) if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 910 and not ons[0].confirmed
        assert ons[0].ts - (T0 + 850) == CFG.relight_guard_s


# ---------------------------------------------------------------------------
# One reading, two reports (2.28.4)
# ---------------------------------------------------------------------------

PAIRS = "pipes_2026_12_06_07_pairs.json"
# The manager's tick phase when 2.28.3 lit 6 Dec 20:25:59 at its 20:27:00.962
# tick.  7 Dec 11:09:34 was lit at every phase, at the 11:10:34.48 flow
# report (the status went firing at 11:10:34.487).
LIVE_PHASE = 0.962


def replay_at(name, phase, cfg=CFG):
    """Each span of a fixture fed report by report, ticks every 60 s at
    ``phase`` past the minute; per span the events (seen at, event) and
    every climb set aside with what became of it."""
    data = json.loads((FIXTURES / name).read_text())
    spans = []
    for start, end in data["spans"]:
        rows = sorted([(t, "f", v) for t, v in data["flow"] if start <= t < end]
                      + [(t, "r", v) for t, v in data["return"] if start <= t < end])
        obs = boiler.BurnerObserver(cfg)
        flow = ret = None
        tick = (rows[0][0] // 60 + 1) * 60 + phase
        events, held = [], []

        def take(now, new, obs=obs, events=events, held=held):
            events.extend((now, e) for e in new)
            since = obs.held_since
            if since is not None and (not held or held[-1]["start"] != since):
                held.append({"start": since, "overtake": obs._overtake_ts, "end": None})
            elif since is None and held and held[-1]["end"] is None:
                lit = any(e.kind is KIND.FLAME_ON for e in new)
                held[-1]["end"] = "lit" if lit else "dropped"

        for ts, kind, value in rows:
            while tick <= ts:
                take(tick, obs.tick(tick))
                tick += 60
            if kind == "f":
                flow = value
            else:
                ret = value
            take(ts, obs.feed(boiler.PipeSample(ts, flow, ret)))
        for _ in range(8):
            take(tick, obs.tick(tick))
            tick += 60
        spans.append((events, held))
    return data, spans


class TestTheOvertakeOnTheReturnsReport:
    """6 Dec 2026 20:25:59: the flow's report of the reading that showed the
    overtake came 12 ms before the return's.  The climb's start is the flow
    report, the overtake the return report, and 2.28.3 compared them as
    times: 12 ms before the overtake, no slosh, and the manager's tick at
    20:27:00.962 lit it (38 s of "firing", no flame).  Also 6 Dec 18:08:02
    (lit at a third of the tick phases, not live) and 7 Dec 11:09:34 (lit at
    every phase, live at the 11:10:34.48 report)."""

    def test_the_constant_is_far_from_both_measured_spacings(self):
        # One reading's two reports: 4-25 ms (1,582 pairs, 6-7 Dec); two
        # readings of one pipe: 8.2 s or more.
        assert boiler.READING_PAIR_S == 1.0
        assert 0.025 * 10 < boiler.READING_PAIR_S < 8.2 / 4

    def test_the_fixtures_sloshes_start_on_the_overtakes_flow_report(self):
        data = json.loads((FIXTURES / PAIRS).read_text())
        for slosh in data["sloshes"]:
            gap = slosh["overtake"] - slosh["climb"]
            assert 0.004 <= gap <= 0.025, slosh["label"]
            flows = {t for t, _ in data["flow"]}
            rets = {t for t, _ in data["return"]}
            assert slosh["climb"] in flows and slosh["overtake"] in rets

    @pytest.mark.parametrize("phase", [LIVE_PHASE, 0.0, 7.5, 15.0, 22.5, 30.0, 34.5, 45.0, 52.5])
    def test_each_slosh_is_set_aside_and_dropped_at_any_tick_phase(self, phase):
        data, spans = replay_at(PAIRS, phase)
        for slosh, (events, held) in zip(data["sloshes"], spans, strict=True):
            ons = [e for _, e in events if e.kind is KIND.FLAME_ON]
            assert not [e for e in ons if abs(e.ts - slosh["climb"]) <= 120], slosh["label"]
            # One real burn per span, and it is before the slosh.
            assert len(ons) == 1 and ons[0].ts < slosh["peak"], slosh["label"]
            assert all(h["end"] == "dropped" for h in held), slosh["label"]
            assert all(h["start"] == pytest.approx(slosh["climb"], abs=0.001) for h in held)
            assert all(h["overtake"] == pytest.approx(slosh["overtake"], abs=0.001)
                       for h in held)
            enders = [e for _, e in events if e.kind is KIND.ENDED_BY]
            assert [e.ended_by for e in enders] == [boiler.ENDED_BY_CALL], slosh["label"]

    def test_the_live_phantoms_were_set_aside(self):
        """At the live phase each phantom's climb is set aside (it was what
        2.28.3 lit); every slosh is set aside at some phase."""
        data, _ = replay_at(PAIRS, 0.0)
        for phase, label in ((LIVE_PHASE, "20:25"), (LIVE_PHASE, "11:09"), (34.5, "11:09")):
            _, spans = replay_at(PAIRS, phase)
            i = [s["label"] for s in data["sloshes"]].index(label)
            assert [h["end"] for h in spans[i][1]] == ["dropped"], label
        for i, slosh in enumerate(data["sloshes"]):
            assert any(replay_at(PAIRS, p)[1][i][1] for p in (0.0, 7.5, 15.0, 22.5)), \
                slosh["label"]

    def test_without_the_guard_the_live_phantoms_are_lit_when_they_were(self):
        bare = dataclasses.replace(CFG, relight_guard_s=0.0)
        data, spans = replay_at(PAIRS, LIVE_PHASE, bare)
        seen = [now for events, _ in spans for now, e in events if e.kind is KIND.FLAME_ON]
        for live in data["live_phantoms"]:
            assert [s for s in seen if abs(live - s) < 0.01], live

    def _call_ends_on_the_returns_report(self, delay):
        """The flame goes out at a flow report (gap +1.0); the return's report
        of the same reading, ``delay`` later, shows the overtake (gap -3.5);
        the flow then climbs 2.7 °C/min with no flame."""
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + PEAK + [(820, 63.3, 52.0), (840, 59.0, 54.0)])
        events = feed_all(obs, [(850, 55.0, 54.0)])
        assert [e.kind for e in events] == [KIND.FLAME_OUT]
        feed_all(obs, [(850 + delay, 55.0, 58.5)])
        assert obs._overtake_ts == T0 + 850 + delay
        slosh = [(870, 57.5, 58.0), (890, 59.25, 55.8), (910, 59.44, 54.9)]
        return obs, events + feed_all(obs, slosh)

    @pytest.mark.parametrize("delay", [0.004, 0.012, 0.025, 0.999])
    def test_a_climb_from_the_flow_report_of_the_overtakes_reading_is_a_slosh(self, delay):
        obs, events = self._call_ends_on_the_returns_report(delay)
        assert obs.held_since == T0 + 850
        assert not [e for e in events if e.kind is KIND.FLAME_ON]
        events = feed_all(obs, [(930, 57.9, 56.9), (950, 56.75, 58.2), (990, 56.5, 57.0),
                                (1010, 56.4, 56.6)]) + obs.tick(T0 + 1100)
        assert obs.held_since is None
        assert [e.kind for e in events] == [KIND.ENDED_BY]
        assert events[0].ended_by == boiler.ENDED_BY_CALL

    @pytest.mark.parametrize("delay", [1.5, 8.2])
    def test_a_climb_from_an_earlier_reading_is_lit(self, delay):
        """A return report more than ``READING_PAIR_S`` after the flow's is
        another reading: the climb began before the overtake."""
        obs, events = self._call_ends_on_the_returns_report(delay)
        ons = [e for e in events if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 850 and not ons[0].confirmed

    def test_a_climb_a_reading_before_the_overtake_with_paired_reports_is_lit(self):
        """The before-the-overtake case on the node's stream: each reading's
        return report 9 ms after its flow's; the climb starts at 860, the
        overtake shows at the next reading's return report (880.009)."""
        obs = boiler.BurnerObserver(CFG)
        rows = QUIET + [(600, 44.0, 36.0), (640, 54.0, 40.0), (700, 62.0, 50.0),
                        (760, 67.0, 58.0), (780, 68.4, 60.0), (800, 67.0, 61.0),
                        (820, 64.0, 62.5), (840, 62.0, 62.5), (860, 61.5, 62.0)]
        prev_r = 38.0
        paired = []
        for t, f, r in rows:
            paired += [(t, f, prev_r), (t + 0.009, f, r)]
            prev_r = r
        feed_all(obs, paired)
        assert not obs.view(T0 + 860.009).lit
        events = feed_all(obs, [(880, 63.0, 62.0), (880.009, 63.0, 64.6),
                                (900, 66.0, 64.6), (900.009, 66.0, 62.0),
                                (920, 69.0, 62.0), (920.009, 69.0, 62.5)])
        assert obs._overtake_ts == T0 + 880.009
        ons = [e for e in events if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 860 and not ons[0].confirmed


class TestKnownLimitAnOvertakeLateAfterThePeak:
    """Known limit (review A1, kept as on the node): the guard runs from the
    overtake alone.  When the overtake comes late after the peak (30-119 s
    on the recordings; 4 of 24 overtakes 79-119 s), a climb starting after
    peak + 90 s but within overtake + 60 s was lit at once by 2.28.2 and is
    now lit only by the confirmation, 140 s or more after its start (on the
    20-s stream), at its own start; a real burn there shorter than about 2
    min is not seen at all.  Most exposed: a hot water switch-on shortly
    after a room's call ended.  No recorded relight is nearer than 80 s to
    its overtake.  A cap from the peak was rejected: a throttled ending puts
    the peak minutes before the flame-out (6 Dec 12:47, C)."""

    # Peak at t=800 (65.6 °C), the flame-out seen at 900, the overtake at 900
    # (100 s after the peak), a real relight climbing from 930.
    PLATEAU = [(800, 65.6, 47.0), (830, 65.4, 49.0), (860, 64.9, 52.0)]
    ENDS = [(880, 62.0, 59.0), (900, 58.0, 60.5), (920, 57.5, 60.0)]

    def run(self, relight):
        obs = boiler.BurnerObserver(CFG)
        feed_all(obs, QUIET + CLIMB + self.PLATEAU + self.ENDS)
        assert obs._last_end_ts == T0 + 800 and obs._overtake_ts == T0 + 900
        events = []
        for t, f, r in relight:
            events += [(t, e) for e in obs.feed(boiler.PipeSample(T0 + t, f, r))]
        return obs, events

    def test_a_relight_30_s_after_a_late_overtake_is_lit_late_with_its_own_start(self):
        relight = [(930, 56.0, 59.0)] + [(930 + 20 * i, 56.0 + 3.0 * i, 58.0)
                                         for i in range(1, 4)] \
            + [(1010 + 20 * i, 66.0, 58.0 + 0.1 * i) for i in range(1, 6)]
        obs, events = self.run(relight)
        ons = [(t, e) for t, e in events if e.kind is KIND.FLAME_ON]
        # 2.28.2 (peak + 90 = 890 < 930) lit it at once, at about t=970.
        assert [(t, e.ts, e.confirmed) for t, e in ons] == [(1070, T0 + 930, True)]

    def test_a_100_s_real_burn_there_is_not_seen_at_all(self):
        relight = [(930, 56.0, 59.0), (950, 59.0, 58.0), (970, 62.0, 57.5), (990, 65.0, 57.5),
                   (1010, 66.0, 59.0), (1030, 64.0, 63.5), (1050, 61.0, 62.0),
                   (1070, 59.0, 59.5), (1090, 58.0, 58.5)]
        obs, events = self.run(relight)
        events += [(t, e) for t in (1150, 1210, 1300) for e in obs.tick(T0 + t)]
        # 2.28.2 saw a flame-on, a flame-out and its ending here.
        assert not [e for _, e in events if e.kind in (KIND.FLAME_ON, KIND.FLAME_OUT)]
        assert obs.held_since is None


class TestTheConfirmation:
    RELIGHT = [(870, 56.0, 60.0), (890, 60.0, 59.0), (910, 64.0, 58.0), (930, 66.0, 57.0),
               (950, 67.0, 57.5), (970, 67.5, 58.0), (990, 67.8, 58.5)]

    def test_a_real_relight_inside_the_guard_is_lit_with_its_own_start(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        events = feed_all(obs, self.RELIGHT)
        assert obs.held_since == T0 + 870 and not obs.view(T0 + 990).lit
        assert obs.status(T0 + 990, True) != boiler.STATUS_FIRING
        # The ending of the burn before it is settled meanwhile, by time.
        assert [e.kind for e in events + obs.tick(T0 + 980)] == [KIND.ENDED_BY]
        # The first picture 120 s on (t=990) has the gap open (9.3 °C); the
        # next one 10 s or more later confirms it.
        assert not feed_all(obs, [(995, 68.0, 59.0)]) and obs.held_since == T0 + 870
        events = feed_all(obs, [(1000, 68.1, 59.2)])
        (on,) = events
        assert on.kind is KIND.FLAME_ON and on.confirmed
        assert on.ts == T0 + 870 and on.start_return_c == 60.0
        assert on.pause_s == pytest.approx(70.0)              # from the 65.6 peak at t=800
        assert obs.held_since is None
        view = obs.view(T0 + 1000)
        assert view.lit and view.flame_on_ts == T0 + 870

    def test_the_burn_lit_late_keeps_its_peak(self):
        """The flow between the climb's start and its confirmation is the
        burn's: a peak inside the hold is where a fast flame-out reads it."""
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:3] + [(930, 69.0, 61.0), (950, 67.8, 61.0),
                                          (990, 67.0, 61.0), (1010, 66.8, 61.0)])
        assert obs.view(T0 + 1010).lit
        events = feed_all(obs, [(1030, 65.5, 62.0)])
        (out,) = events
        assert out.kind is KIND.FLAME_OUT and out.likely_cut_out
        assert out.peak_flow_c == 69.0 and out.burn_s == pytest.approx(60.0)

    def test_a_gap_under_3_at_the_test_drops_it(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:3] + [(930, 60.0, 59.0), (960, 59.0, 58.0)])
        assert obs.held_since == T0 + 870
        events = feed_all(obs, [(990, 59.0, 56.1)])         # 2.9 °C at the test
        assert obs.held_since is None
        events += feed_all(obs, [(1010, 59.0, 50.0), (1030, 59.0, 50.0)])
        assert not [e for e in events if e.kind is KIND.FLAME_ON]

    def test_a_gap_that_closes_at_the_second_picture_drops_it(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT)
        assert obs.held_since == T0 + 870                  # open at t=990
        feed_all(obs, [(1000, 60.0, 59.0)])
        assert obs.held_since is None

    def test_pictures_closer_than_10_s_are_one_reading(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT)                        # open at t=990
        assert not feed_all(obs, [(990.01, 67.8, 58.5), (999.0, 67.9, 58.6)])
        assert [e.confirmed for e in feed_all(obs, [(1000, 68.0, 58.6)])] == [True]

    def test_a_tick_never_confirms(self):
        """Only a report confirms: a tick re-reads the values last reported,
        and a held value is not a reading (review A2).  The node reads its
        sensors every 10 s; Roomstat knows only what was published."""
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:5])                    # last report t=950, gap 9.5
        for t in (1000, 1060, 1120, 1180):
            assert not [e for e in obs.tick(T0 + t) if e.kind is KIND.FLAME_ON]
        assert obs.held_since == T0 + 870
        # The next two reports, 10 s or more apart, confirm it.
        assert not feed_all(obs, [(1190, 67.9, 58.6)])
        (on,) = feed_all(obs, [(1210, 68.0, 58.7)])
        assert on.confirmed and on.ts == T0 + 870

    def test_reports_every_20_s_confirm_about_140_s_after_the_start(self):
        """A relight on the 20-s stream: the first report at or after +120
        (t=990) and the next one (t=1010); ticks in between change nothing."""
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        events = []
        rows = self.RELIGHT + [(1010, 68.0, 59.0), (1030, 68.2, 59.2)]
        tick = 900.0
        for t, f, r in rows:
            while tick <= t:
                events += obs.tick(T0 + tick)
                tick += 60
            events += [(t, e) for e in obs.feed(boiler.PipeSample(T0 + t, f, r))]
        ons = [(t, e) for t, e in (x for x in events if isinstance(x, tuple))
               if e.kind is KIND.FLAME_ON]
        assert [(t, e.ts, e.confirmed) for t, e in ons] == [(1010, T0 + 870, True)]
        assert ons[0][0] - 870 == 140

    def test_a_pair_of_reports_milliseconds_apart_is_one_reading(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:6])
        assert not feed_all(obs, [(990, 67.8, 58.5), (990.008, 67.8, 58.5)])
        assert obs.held_since == T0 + 870
        (on,) = feed_all(obs, [(1000, 67.9, 58.6)])
        assert on.confirmed

    def test_a_tick_still_drops_a_climb_whose_gap_has_closed(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:3] + [(930, 60.0, 59.0)])   # gap 1.0 from t=930
        obs.tick(T0 + 1000)
        assert obs.held_since is None and obs._dropped_start == T0 + 870

    def test_a_slosh_then_silent_sensors_with_the_gap_open_is_never_lit(self):
        """The review's ``case_stagnant``: a slosh, then both sensors go
        quiet on a last report showing the flow 3.5 °C over the return.
        Ticks never confirm it; the stale rule forgets it 15 min after the
        last report, and nothing is lit."""
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, [(870, 56.0, 60.0), (890, 61.5, 60.0), (910, 64.0, 60.5),
                       (930, 63.0, 59.5)])
        assert obs.held_since == T0 + 870
        events = []
        for t in range(960, 930 + int(CFG.stale_s) + 120, 60):
            events += obs.tick(T0 + t)
            if t < 930 + CFG.stale_s:
                assert obs.held_since == T0 + 870, t     # held, never confirmed
        assert obs.held_since is None                    # forgotten at the stale rule
        assert not [e for e in events if e.kind is KIND.FLAME_ON]
        assert not obs.view(T0 + 2000).lit

    def test_an_unusable_reading_at_the_test_decides_nothing(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:6])
        assert not obs.feed(boiler.PipeSample(T0 + 990, None, 58.5))
        assert not obs.tick(T0 + 1000)                     # still unusable
        assert obs.held_since == T0 + 870
        feed_all(obs, [(1010, 68.0, 59.0)])
        (on,) = feed_all(obs, [(1020, 68.0, 59.2)])
        assert on.confirmed and on.ts == T0 + 870

    def test_pipes_gone_stale_forget_it(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:4])
        assert obs.held_since == T0 + 870
        events = obs.tick(T0 + 930 + CFG.stale_s)
        assert obs.held_since is None
        # The next report starts afresh: a burn under way at a start is lit
        # as at any start, timed at that report, never at the climb.
        events += feed_all(obs, [(930 + CFG.stale_s + 10, 68.0, 58.0)])
        ons = [e for e in events if e.kind is KIND.FLAME_ON]
        assert [(e.ts, e.confirmed) for e in ons] == [(T0 + 930 + CFG.stale_s + 10, False)]

    def test_the_same_climb_seen_again_keeps_its_clock(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:3])
        first = obs._held
        feed_all(obs, self.RELIGHT[3:5])                   # still climbing, same start
        assert obs._held is first and obs.held_since == T0 + 870

    def test_a_dropped_climb_is_not_set_aside_again(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT[:3] + [(930, 60.0, 59.0), (960, 59.5, 58.0),
                                          (990, 59.0, 58.0)])
        assert obs.held_since is None and obs._dropped_start == T0 + 870
        obs._hold(T0 + 870, 56.0, 60.0)
        assert obs.held_since is None

    def test_an_ordinary_ignition_while_one_is_held_wins(self):
        """A slosh set aside, then a separate climb more than the guard after
        the overtake: lit at its own start, the held one forgotten."""
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, SLOSH[:4])
        assert obs.held_since == T0 + 870
        relight = [(950, 55.0, 57.0), (970, 59.0, 57.0), (990, 63.0, 57.5), (1010, 66.0, 58.0)]
        ons = [e for e in feed_all(obs, relight) if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and ons[0].ts == T0 + 950 and not ons[0].confirmed
        assert obs.held_since is None

    def test_confirm_0_is_the_guard_alone(self):
        obs = boiler.BurnerObserver(dataclasses.replace(CFG, relight_confirm_s=0.0))
        call_ended(obs)
        events = feed_all(obs, self.RELIGHT + [(1010, 68.0, 59.0), (1030, 68.0, 59.0)])
        assert obs.held_since is None
        assert not [e for e in events if e.kind is KIND.FLAME_ON]

    def test_guard_0_has_no_slosh_logic(self):
        obs = boiler.BurnerObserver(dataclasses.replace(CFG, relight_guard_s=0.0))
        call_ended(obs)
        ons = [e for e in feed_all(obs, SLOSH[:3]) if e.kind is KIND.FLAME_ON]
        assert len(ons) == 1 and obs.held_since is None

    def test_the_pause_stops_at_the_climbs_start(self):
        obs = boiler.BurnerObserver(CFG)
        call_ended(obs)
        feed_all(obs, self.RELIGHT)
        assert [t for t, _ in obs.pause_points()][-1] > T0 + 870   # the climb, while held
        feed_all(obs, [(1000, 68.1, 59.2)])
        assert obs.view(T0 + 1000).lit
        assert [t for t, _ in obs.pause_points()][-1] <= T0 + 870


# ---------------------------------------------------------------------------
# What reads a flame lit late
# ---------------------------------------------------------------------------

class TestAConfirmedFlameDownstream:
    def test_the_controller_takes_the_return_at_the_climbs_start(self):
        """The buffer attempt's early test compares the return with where the
        room's own relight began: for a confirmed relight that is its start
        (the return has warmed for two minutes when it is seen)."""
        hw = parameters.HotWaterConfig()
        ctrl = hotwater_controller.HotWaterController(hw, dt.UTC)
        view = boiler.ObserverView(ts=T0, flow_c=68.0, return_c=63.0, flow_slope_c_per_min=0.5,
                                   lit=True, flame_on_ts=T0 - 140, last_flame_out_ts=None,
                                   stale=False)
        confirmed = boiler.BurnerEvent(T0 - 140, KIND.FLAME_ON, confirmed=True,
                                       start_return_c=59.5)
        ordinary = boiler.BurnerEvent(T0 - 40, KIND.FLAME_ON)
        ctrl.step(hotwater_controller.ControllerInputs(
            now=T0, mode="auto", vacation=False, view=view, events=[confirmed]))
        assert ctrl._relight_return_c == 59.5
        ctrl.step(hotwater_controller.ControllerInputs(
            now=T0 + 60, mode="auto", vacation=False,
            view=dataclasses.replace(view, ts=T0 + 60), events=[ordinary]))
        assert ctrl._relight_return_c == 63.0

    def test_the_statistics_book_the_burn_from_its_start(self):
        from tests.pure_modules import boiler_stats as S

        stats = S.BoilerStats(CFG, parameters.GasModelConfig(), parameters.HotWaterConfig(),
                              dt.UTC)
        obs = boiler.BurnerObserver(CFG)
        rows = (QUIET + CLIMB + PEAK + CALL_ENDS + TestTheConfirmation.RELIGHT
                + [(1000, 68.0, 59.0), (1010, 68.1, 59.2), (1060, 68.2, 59.5),
                   (1080, 66.5, 61.0), (1100, 64.0, 62.0)])
        for t, flow, ret in rows:
            events = obs.feed(boiler.PipeSample(T0 + t, flow, ret))
            stats.on_sample(obs.view(T0 + t), events, frozenset({"living"}), False, None)
        for t in (1200, 1300, 1400):
            stats.on_sample(obs.view(T0 + t), obs.tick(T0 + t), frozenset(), False, None)
        recs = stats.records()
        assert len(recs) == 2
        relit = recs[1]
        assert relit.start_ts == T0 + 870 and relit.pause_before_s == pytest.approx(70.0)
        assert relit.end_ts == T0 + 1060                      # its peak (68.2)
        # Integrated from the start, on the pipes recorded while it was held.
        assert sum(relit.load_s.values()) == pytest.approx(190.0, abs=0.5)
        assert stats.today(T0 + 1400).starts == 2

    def test_the_run_judge_counts_its_first_burn_from_the_start(self):
        from tests.pure_modules import hotwater_judge as J

        hw = parameters.HotWaterConfig()
        judge = J.RunJudge(hw, "anchor", T0 - 300, full_cycle=False)
        view = boiler.ObserverView(ts=T0, flow_c=60.0, return_c=50.0, flow_slope_c_per_min=2.0,
                                   lit=True, flame_on_ts=T0 - 140, last_flame_out_ts=None,
                                   stale=False)
        judge.update(view, [boiler.BurnerEvent(T0 - 140, KIND.FLAME_ON, confirmed=True,
                                               start_return_c=48.0)], hot_water_only=True)
        assert judge.first_on_ts == T0 - 140 and judge.first_burn_s(T0) == 140.0

    def test_the_buffer_judge_times_the_relight_from_its_start(self):
        from tests.pure_modules import hotwater_judge as J

        judge = J.BufferJudge(parameters.HotWaterConfig(), T0 - 300, 59.5)
        view = boiler.ObserverView(ts=T0, flow_c=60.0, return_c=50.0, flow_slope_c_per_min=2.0,
                                   lit=True, flame_on_ts=T0 - 140, last_flame_out_ts=None,
                                   stale=False)
        judge.update(view, [boiler.BurnerEvent(T0 - 140, KIND.FLAME_ON, confirmed=True)])
        assert judge.relight_ts == T0 - 140
