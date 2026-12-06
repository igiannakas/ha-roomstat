"""How a burn's ending is booked (2.28.3): an overtake that followed one of
Roomstat's own hot water commands is no sign of a call ending, and an
ending is waited for from the flame-out, not from the peak.

The observer reads a burn as ended by the call when the return overtakes the
flow after its peak: the zone valves shut and the pump overruns through the
bypass.  When Roomstat itself switches the hot water zone on or hands it back
after the flame-out was reported, the pipes move because of the command; the
statistics then read the ending from the peak alone (``boiler.booked_ending``).
The observer's own label, which the run judges read, is unchanged.

The second finding: until 2.28.3 the statistics settled an ending as not
known 180 s after the burn's peak, but the observer gives it 120 s after the
flame-out is seen, which can be 50-120 s after the peak.  6 Dec 2026 14:24,
the 14:00 anchor's cut-out (peak 68.31 °C at 14:23:26, seen at 14:24:35, no
overtake after the hand-back) was booked "unknown" 9 s before its cut-out
came; on 4-5 Dec five other endings went the same way.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import functools
import json
from pathlib import Path

import pytest

from tests.ha_harness import e2e
from tests.hotwater_replay import recording
from tests.hotwater_rig import FLOW, RETURN, Rig, utc
from tests.pure_modules import boiler, boiler_stats, parameters

FIXTURES = Path(__file__).parent / "fixtures"
CFG = parameters.BoilerObserverConfig()
KIND = boiler.BurnerEventKind
CALL, CUT_OUT = boiler.ENDED_BY_CALL, boiler.ENDED_BY_CUT_OUT


def ended(*, peak, out=1000.0, overtake=1030.0, ended_by=CALL):
    return boiler.BurnerEvent(out + 120.0, KIND.ENDED_BY, ended_by=ended_by, peak_flow_c=peak,
                              burn_s=600.0, flame_out_ts=out,
                              overtake_ts=overtake if ended_by == CALL else None)


class TestTheRule:
    def test_no_command_leaves_the_call(self):
        assert boiler.booked_ending(ended(peak=68.4), [], CFG) == CALL

    def test_a_command_between_the_flame_out_and_the_overtake_reads_the_peak(self):
        assert boiler.booked_ending(ended(peak=68.4), [1005.0], CFG) == CUT_OUT
        assert boiler.booked_ending(ended(peak=CFG.cutout_peak_c), [1005.0], CFG) == CUT_OUT
        # Under the cut-out range the pipes cannot tell.
        assert boiler.booked_ending(ended(peak=65.5), [1005.0], CFG) is None

    def test_a_command_at_the_flame_out_report_counts(self):
        """S3 answers the flame-out's own report: its command is that step's."""
        assert boiler.booked_ending(ended(peak=68.4), [1000.0], CFG) == CUT_OUT

    def test_a_command_before_the_flame_out_was_reported_leaves_the_call(self):
        """A stop on the efficient point, the cap or a buffer run's room
        ending while the flame burns: the boiler stopped because of it."""
        assert boiler.booked_ending(ended(peak=68.4), [999.9], CFG) == CALL

    def test_an_overtake_seen_before_the_command_is_the_call(self):
        assert boiler.booked_ending(ended(peak=68.4), [1030.0], CFG) == CALL
        assert boiler.booked_ending(ended(peak=68.4), [1040.0], CFG) == CALL
        assert boiler.booked_ending(ended(peak=68.4, overtake=1000.0), [1000.0], CFG) == CALL

    def test_other_endings_are_the_observers(self):
        for label in (CUT_OUT, None):
            event = ended(peak=68.4, ended_by=label)
            assert boiler.booked_ending(event, [1005.0], CFG) == label

    def test_an_event_without_its_times_is_the_observers(self):
        event = dataclasses.replace(ended(peak=68.4), flame_out_ts=None)
        assert boiler.booked_ending(event, [1005.0], CFG) == CALL

    def test_a_time_that_is_not_a_number_is_ignored(self):
        assert boiler.booked_ending(ended(peak=68.4), [float("nan")], CFG) == CALL


class TestTheObserverSaysWhen:
    T0 = 1_800_000_000.0

    def feed(self, obs, rows):
        out = []
        for t, f, r in rows:
            out += obs.feed(boiler.PipeSample(self.T0 + t, f, r))
        return out

    def test_the_ending_carries_the_flame_out_and_the_first_overtake(self):
        obs = boiler.BurnerObserver(CFG)
        rows = [(0, 40.0, 38.0), (300, 40.0, 38.0), (600, 44.0, 36.0), (620, 48.0, 36.0),
                (640, 52.0, 38.0), (700, 60.0, 43.0), (800, 65.6, 47.0), (820, 63.3, 52.0),
                (840, 57.9, 59.3), (850, 56.75, 60.5), (870, 55.0, 59.0)]
        self.feed(obs, rows)
        (end,) = [e for e in obs.tick(self.T0 + 1000) if e.kind is KIND.ENDED_BY]
        assert end.ended_by == CALL
        assert end.flame_out_ts == self.T0 + 840 and end.overtake_ts == self.T0 + 850

    def test_an_ending_not_known_has_no_overtake(self):
        obs = boiler.BurnerObserver(CFG)
        rows = [(0, 40.0, 38.0), (300, 40.0, 38.0), (600, 44.0, 36.0), (620, 48.0, 36.0),
                (640, 52.0, 38.0), (700, 60.0, 43.0), (800, 65.6, 47.0), (820, 63.3, 52.0),
                (840, 57.9, 59.3), (850, 56.75, 60.5)]
        self.feed(obs, rows)
        obs.feed(boiler.PipeSample(self.T0 + 900, None, 60.0))       # unusable at the due time
        (end,) = [e for e in obs.tick(self.T0 + 1000) if e.kind is KIND.ENDED_BY]
        assert end.ended_by is None and end.overtake_ts is None


# ---------------------------------------------------------------------------
# 6 Dec 2026 14:24 (pipes_2026_12_06_midday.json)
# ---------------------------------------------------------------------------

def midday_steps():
    """The midday fixture's span from 11:42:13 as the manager steps it: each
    report and each minute, with the observer's view and events."""
    data = json.loads((FIXTURES / "pipes_2026_12_06_midday.json").read_text())
    start, end = data["spans"][-1]
    rows = sorted([(t, "f", v) for t, v in data["flow"] if start <= t < end]
                  + [(t, "r", v) for t, v in data["return"] if start <= t < end])
    obs = boiler.BurnerObserver(CFG)
    steps = []
    flow = ret = None
    tick = (rows[0][0] // 60 + 1) * 60
    for ts, kind, value in rows:
        while tick <= ts:
            steps.append((tick, obs.tick(tick), obs.view(tick)))
            tick += 60
        if kind == "f":
            flow = value
        else:
            ret = value
        steps.append((ts, obs.feed(boiler.PipeSample(ts, flow, ret)), obs.view(ts)))
    for _ in range(10):
        steps.append((tick, obs.tick(tick), obs.view(tick)))
        tick += 60
    return data, steps


def book(steps, commands, cfg=None):
    stats = boiler_stats.BoilerStats(CFG, parameters.GasModelConfig(),
                                     parameters.HotWaterConfig(), dt.UTC,
                                     cfg or parameters.BoilerStatsConfig())
    pending = sorted(commands)
    for now, events, view in steps:
        stats.on_sample(view, events, frozenset(), False, None)
        # The manager notes a command after the step that sent it.
        while pending and pending[0] <= now:
            stats.note_command(pending.pop(0))
    return stats


class TestTheAnchorsCutOutAt1424:
    def test_the_pipes_show_no_overtake_after_the_hand_back(self):
        _data, steps = midday_steps()
        ends = [e for _, events, _ in steps for e in events
                if e.kind is KIND.ENDED_BY and e.peak_flow_c == 68.3125]
        (end,) = ends
        assert end.ended_by == CUT_OUT and end.overtake_ts is None
        assert end.flame_out_ts == pytest.approx(utc(6, 14, 24, 35.8), abs=0.1)
        # Its peak (14:23:26) was 69 s before the flame-out was seen, and the
        # ending came 189 s after the peak.
        assert end.ts - (end.flame_out_ts - 69.1) == pytest.approx(189.1, abs=0.2)

    def test_booked_as_a_cut_out_with_or_without_the_commands(self):
        data, steps = midday_steps()
        commands = [c[0] for c in data["commands"]]
        for notes in (commands, []):
            stats = book(steps, notes)
            (rec,) = [r for r in stats.records() if r.peak_flow_c == 68.3125]
            assert rec.ended_by == CUT_OUT
            assert stats.today(utc(6, 16, 15)).cut_outs == 1

    def test_2_28_2s_wait_from_the_peak_lost_it(self):
        """180 s from the peak (14:26:26) came before the ending (14:26:35)."""
        _data, steps = midday_steps()
        saved = boiler_stats.BurnRecord.seen_out_ts
        boiler_stats.BurnRecord.seen_out_ts = property(lambda r: r.end_ts)
        try:
            stats = book(steps, [], dataclasses.replace(parameters.BoilerStatsConfig(),
                                                        ended_by_wait_s=180.0))
        finally:
            boiler_stats.BurnRecord.seen_out_ts = saved
        (rec,) = [r for r in stats.records() if r.peak_flow_c == 68.3125]
        assert rec.ended_by == boiler_stats.ENDED_BY_UNKNOWN

    def test_the_other_endings_of_the_afternoon_are_the_live_ones(self):
        data, steps = midday_steps()
        stats = book(steps, [c[0] for c in data["commands"]])
        live = {round(b["start"]): b["ended_by"] for b in data["live_burns"]}
        for rec in stats.records():
            key = round(rec.start_ts)
            if key in live and rec.peak_flow_c != 68.3125:
                assert rec.ended_by == live[key]


class TestTheRecordedDays:
    """No command note on the recorded pipes changes a label; what changed
    against 2.28.2 is the wait (five endings settled as not known before
    they came)."""

    def labels(self, fixture, commands=()):
        rec = recording(60.0, fixture)
        stats = boiler_stats.BoilerStats(CFG, parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), dt.UTC)
        observed = []
        pending = sorted(commands)
        for step in rec.steps:
            stats.on_sample(step.view, step.events, step.zones, rec.call_at(step.now), None)
            observed += [e for e in step.events if e.kind is KIND.ENDED_BY]
            while pending and pending[0] <= step.now:
                stats.note_command(pending.pop(0))
        return stats, observed

    @pytest.mark.parametrize("fixture", ["pipes_2026_12_04_05.json",
                                         "pipes_2026_12_05_evening.json",
                                         "pipes_2026_12_06_morning.json"])
    def test_every_burn_is_booked_as_the_observer_read_it(self, fixture):
        stats, observed = self.labels(fixture)
        recs = [r for r in stats.records() if r.ended_by is not None]
        assert len(recs) == len(observed)
        booked = [r.ended_by for r in recs]
        assert booked.count(boiler_stats.ENDED_BY_UNKNOWN) == sum(
            1 for e in observed if e.ended_by is None)
        assert booked.count(CALL) == sum(1 for e in observed if e.ended_by == CALL)
        assert booked.count(CUT_OUT) == sum(1 for e in observed if e.ended_by == CUT_OUT)

    def test_the_6_dec_morning_with_its_two_commands(self):
        """The early run's switch-on (06:27:59) and its stop at the efficient
        point (06:57:26) both came before the flame-outs they could touch."""
        commands = [utc(6, 6, 27, 59.0), utc(6, 6, 57, 26.0)]
        with_notes, _ = self.labels("pipes_2026_12_06_morning.json", commands)
        without, _ = self.labels("pipes_2026_12_06_morning.json")
        assert [r.ended_by for r in with_notes.records()] == \
            [r.ended_by for r in without.records()]


# ---------------------------------------------------------------------------
# Through the real manager (tests/hotwater_rig.py)
# ---------------------------------------------------------------------------

def aio(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        asyncio.run(fn(*args, **kwargs))
    return wrapper


async def report(rig, t, flow, ret):
    await rig.advance_to(t)
    rig.hass.emit(FLOW, flow)
    rig.hass.emit(RETURN, ret)
    await rig.hass.settle()


async def play(rig, start, rows):
    for dt_s, flow, ret in rows:
        await report(rig, start + dt_s, flow, ret)


# A burn lit 60 s after the switch-on, climbing to a 68.4 °C peak with the
# gap at 10-15 °C (no S1: the gap is never 7.5 or less).
CLIMB = [(30, 40.0, 38.0), (60, 40.0, 37.5), (80, 46.0, 36.0), (100, 52.0, 37.0),
         (120, 56.0, 40.0), (180, 60.0, 45.0), (300, 63.0, 50.0), (600, 66.0, 53.0),
         (900, 67.5, 55.0), (1000, 68.4, 56.0)]
# The cut-out: the flow falls 1.4 °C with the gap under 8 (the fast rule).
CUT = [(1020, 67.0, 61.0)]
# The pipes after the hand-back: the return overtakes the flow by 2 °C.
OVERTAKE = [(1040, 63.0, 65.0), (1060, 61.0, 63.5), (1090, 60.0, 61.0), (1150, 59.0, 59.5),
            (1210, 58.5, 58.6)]


async def anchor_rig(monkeypatch, options=None):
    rig = await Rig.create(monkeypatch, start=utc(6, 13, 58), pipes=(40.0, 38.0),
                           options={"hw_buffer": False, **(options or {})})
    await rig.advance_to(utc(6, 14, 0, 5))
    assert len(rig.starts()) == 1
    return rig


def burns(rig):
    return [(r.peak_flow_c, r.ended_by) for r in rig.manager.stats.records()]


@e2e
class TestThroughTheManager:
    @aio
    async def test_an_anchor_run_ending_at_its_first_cut_out_books_the_cut_out(self, monkeypatch):
        rig = await anchor_rig(monkeypatch, {"hw_stop_mode": "cut_out"})
        start = utc(6, 14, 0)
        await play(rig, start, CLIMB + CUT)
        (stop,) = rig.stops()
        assert stop[0] == start + 1020                    # S3 at the flame-out's report
        await play(rig, start, OVERTAKE)
        await rig.advance(300)
        assert burns(rig) == [(68.4, CUT_OUT)]
        assert rig.manager.stats.today(start + 1500, live=False).cut_outs == 1

    @aio
    async def test_without_the_note_it_would_be_the_call(self, monkeypatch):
        rig = await anchor_rig(monkeypatch, {"hw_stop_mode": "cut_out"})
        monkeypatch.setattr(rig.manager.stats, "note_command", lambda ts: None)
        start = utc(6, 14, 0)
        await play(rig, start, CLIMB + CUT + OVERTAKE)
        await rig.advance(300)
        assert burns(rig) == [(68.4, CALL)]

    @aio
    async def test_the_run_judge_reads_the_observers_label(self, monkeypatch):
        """Control is unchanged: the run had stopped at the fast flag; the
        observer's own ending of that burn is still the call."""
        rig = await anchor_rig(monkeypatch, {"hw_stop_mode": "cut_out"})
        seen = []
        real = rig.manager.controller.step

        def step(inp):
            # (The manager's modules are the e2e copies: compare by value.)
            seen.extend(e.ended_by for e in inp.events if e.kind == "ended_by")
            return real(inp)

        monkeypatch.setattr(rig.manager.controller, "step", step)
        start = utc(6, 14, 0)
        await play(rig, start, CLIMB + CUT + OVERTAKE)
        await rig.advance(300)
        assert seen == [CALL]
        assert rig.manager.controller.last_reheat.stop_reason.value == "cut_out"

    @aio
    async def test_an_overtake_before_the_command_is_the_call(self, monkeypatch):
        """The flame-out's own report already has the return 2 °C over the
        flow: the call had ended when S3 answered it."""
        rig = await anchor_rig(monkeypatch, {"hw_stop_mode": "cut_out"})
        start = utc(6, 14, 0)
        await play(rig, start, CLIMB + [(1020, 63.0, 65.0)])
        assert [t for t, *_ in rig.stops()] == [start + 1020]
        await play(rig, start, OVERTAKE[1:])
        await rig.advance(300)
        assert burns(rig) == [(68.4, CALL)]

    @aio
    async def test_a_hand_back_not_sent_is_no_command(self, monkeypatch):
        rig = await anchor_rig(monkeypatch, {"hw_stop_mode": "cut_out"})
        start = utc(6, 14, 0)
        await play(rig, start, CLIMB)
        rig.set_zone_available(False)
        await play(rig, start, CUT + OVERTAKE)
        await rig.advance(300)
        assert not rig.stops()
        assert burns(rig) == [(68.4, CALL)]

    @aio
    async def test_a_stop_at_the_efficient_point_still_books_the_call(self, monkeypatch):
        """S2 hands back while the flame burns; the boiler stops because of
        it, after the command: the overtake that follows is the call."""
        rig = await anchor_rig(monkeypatch)
        start = utc(6, 14, 0)
        # (No S1: the flow climbs under 2 °C/min once the gap is 7.5 or less.)
        plateau = [(240, 63.5, 54.0), (300, 65.2, 57.5), (330, 65.3, 58.2), (360, 65.3, 58.2),
                   (395, 65.3, 58.3)]
        await play(rig, start, CLIMB[:6] + plateau)
        (stop,) = rig.stops()
        assert stop[0] == start + 395                     # held 60 s from 330
        await play(rig, start, [(420, 64.0, 60.5), (440, 61.0, 62.0), (460, 59.5, 62.0),
                                (500, 59.0, 60.0), (560, 58.5, 59.0)])
        await rig.advance(300)
        assert burns(rig) == [(65.3, CALL)]

    @aio
    async def test_a_call_ending_with_no_command_of_ours_is_the_call(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(6, 10, 0), pipes=(40.0, 38.0))
        start = utc(6, 10, 0)
        await play(rig, start, CLIMB + CUT + OVERTAKE)
        await rig.advance(300)
        assert not rig.starts() and not rig.stops()
        assert burns(rig) == [(68.4, CALL)]

    @aio
    async def test_a_buffer_run_started_at_a_rooms_cut_out_books_that_cut_out(self, monkeypatch):
        """A room's burn cuts out, the buffer attempt switches the hot water
        zone on at that report, and the pipes then show the return above the
        flow (the coil's valve opening): the room's burn was a cut-out."""
        rig = await Rig.create(monkeypatch, start=utc(6, 10, 0), pipes=(40.0, 38.0))
        rig.add_room("living")
        await rig.room_heating("living", 100)
        rig.room_mode("living", "heat")
        start = utc(6, 10, 0)
        await play(rig, start, CLIMB + CUT)
        starts = [t for t, *_ in rig.starts()]
        assert starts == [start + 1020]
        assert any("buffer attempt at a room's cut-out" in line
                   for line in rig.manager.activity_log_lines())
        await play(rig, start, OVERTAKE)
        await rig.advance(60)
        assert burns(rig)[0] == (68.4, CUT_OUT)


class TestTheWaitRunsFromTheFlameOut:
    """A flame-out can be seen long after its peak (a burn that fades); its
    ending comes 120 s after that, at the next report or minute."""

    T0 = 1_800_000_000.0

    def run(self, seen_after_peak: float, ending_after_out: float):
        stats = boiler_stats.BoilerStats(CFG, parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), dt.UTC)
        t = self.T0

        def sample(at, events=()):
            view = boiler.ObserverView(ts=at, flow_c=60.0, return_c=50.0,
                                       flow_slope_c_per_min=None, lit=False, flame_on_ts=None,
                                       last_flame_out_ts=None, stale=False)
            stats.on_sample(view, list(events), frozenset(), False, None)

        sample(t, [boiler.BurnerEvent(t, KIND.FLAME_ON)])
        peak = t + 600.0
        out = peak + seen_after_peak
        for at in range(int(t) + 30, int(out), 30):
            sample(float(at))
        sample(out, [boiler.BurnerEvent(out, KIND.FLAME_OUT, peak_flow_c=68.4, burn_s=600.0)])
        for at in range(int(out) + 30, int(out + ending_after_out), 30):
            sample(float(at))
        due = out + 120.0
        sample(out + ending_after_out, [boiler.BurnerEvent(
            due, KIND.ENDED_BY, ended_by=CUT_OUT, peak_flow_c=68.4, burn_s=600.0,
            flame_out_ts=out)])
        (rec,) = stats.records()
        return rec

    def test_seen_150_s_after_the_peak_its_cut_out_is_booked(self):
        rec = self.run(150.0, 179.0)
        assert rec.out_ts == rec.end_ts + 150.0
        assert rec.ended_by == CUT_OUT

    def test_an_ending_that_never_comes_is_not_known_240_s_after_the_flame_out(self):
        rec = self.run(150.0, 300.0)
        assert rec.ended_by == boiler_stats.ENDED_BY_UNKNOWN
        assert parameters.BoilerStatsConfig().ended_by_wait_s == 240.0

    def test_a_record_saved_before_has_its_peak_as_the_flame_out(self):
        rec = boiler_stats.BurnRecord.from_dict({
            "start_ts": 1.0, "end_ts": 2.0, "ended_by": None, "load_s": {}, "condensing_s": {},
            "gas_kwh": {}})
        assert rec.out_ts is None and rec.seen_out_ts == 2.0
