"""Boiler statistics (boiler_stats.py): burns by load and condensing, the gas
model and the meter, overlay events, hot water run savings and the Store.

Replay tests drive the burner observer over the recorded pipes of 4-5 Dec 2026
(``tests/hotwater_replay.py``) at the manager's 60-s tick, the zones calling
from the Tado heating %, the hot water call from the recorded windows and the
living room's recorded regulator modes; data before 4 Dec 12:17:34 is outside
the valid recording (a phantom flame hides the 12:21:38 burn).  Synthetic
tests build the observer's views and events by hand.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import zoneinfo
from types import SimpleNamespace

import pytest

from tests.hotwater_replay import recording, utc
from tests.pure_modules import boiler, boiler_stats, parameters

S = boiler_stats
KIND = boiler.BurnerEventKind
UTC = dt.UTC
LONDON = zoneinfo.ZoneInfo("Europe/London")
VALID_FROM = utc(4, 12, 17, 34)


def new_stats(tz=UTC, **cfg) -> S.BoilerStats:
    stats_cfg = dataclasses.replace(parameters.BoilerStatsConfig(), **cfg)
    return S.BoilerStats(parameters.BoilerObserverConfig(), parameters.GasModelConfig(),
                         parameters.HotWaterConfig(), tz, stats_cfg)


def restored(stats: S.BoilerStats, *, now=None, tz=UTC) -> S.BoilerStats:
    data = json.loads(json.dumps(stats.to_store()))
    return S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                    parameters.GasModelConfig(), parameters.HotWaterConfig(),
                                    tz, now=now)


# ----------------------------------------------------------------------
# The recorded 4-5 Dec, as the manager will feed it
# ----------------------------------------------------------------------

_REPLAY: dict = {}


def replayed() -> S.BoilerStats:
    """The statistics after the whole recording (built once, never changed)."""
    if "stats" not in _REPLAY:
        rec = recording(60.0)
        stats = new_stats()
        modes = list(rec.living_modes)
        i = 0
        mode = "stop"
        for step in rec.steps:
            if step.now < VALID_FROM:
                continue
            while i < len(modes) and modes[i][0] <= step.now:
                mode = modes[i][1]
                i += 1
                stats.on_room("living", step.now, mode, False, None, None)
            stats.on_sample(step.view, step.events, step.zones, rec.call_at(step.now), 5.0)
            stats.on_room("living", step.now, mode, False, None, None)
        _REPLAY["stats"] = stats
        _REPLAY["rec"] = rec
    return _REPLAY["stats"]


# ----------------------------------------------------------------------
# A synthetic boiler
# ----------------------------------------------------------------------


class Bench:
    """Feeds ``on_sample`` hand-made views and events."""

    def __init__(self, stats: S.BoilerStats | None = None, start: float = 1_000_000.0,
                 tz=UTC) -> None:
        self.s = stats or new_stats(tz)
        self.now = start
        self.calling: frozenset[str] = frozenset()
        self.hw = False
        self.flow = 40.0
        self.ret = 38.0
        self.outdoor: float | None = None

    def sample(self, dt_s: float = 0.0, *, events=(), stale=False, **state) -> None:
        self.now += dt_s
        for key, value in state.items():
            setattr(self, key, frozenset(value) if key == "calling" else value)
        view = boiler.ObserverView(
            ts=self.now, flow_c=None if stale else self.flow, return_c=None if stale else self.ret,
            flow_slope_c_per_min=None, lit=False, flame_on_ts=None, last_flame_out_ts=None,
            stale=stale)
        self.s.on_sample(view, list(events), self.calling, self.hw, self.outdoor)

    def run(self, seconds: float, step: float = 30.0, **state) -> None:
        """Samples every ``step`` s for ``seconds``."""
        first = True
        left = seconds
        while left > 1e-9:
            d = min(step, left)
            self.sample(d, **(state if first else {}))
            first = False
            left -= d

    def burn(self, minutes: float, *, ended_by="cut_out", pause_s=None, flow=62.0, ret=45.0,
             wait_ended=True, **state) -> float:
        """A burn of ``minutes`` (flame to peak); the flame-out is seen 30 s
        after it and the ending 120 s after that.  Returns the start."""
        start = self.now
        self.flow, self.ret = flow, ret
        ev = boiler.BurnerEvent(start, KIND.FLAME_ON, pause_s=pause_s)
        self.sample(0.0, events=[ev], **state)
        self.run(minutes * 60.0)
        out = boiler.BurnerEvent(self.now + 30.0, KIND.FLAME_OUT, peak_flow_c=flow,
                                 burn_s=minutes * 60.0)
        self.sample(30.0, events=[out], flow=40.0, ret=39.0)
        if wait_ended:
            self.ended(ended_by)
        return start

    def ended(self, ended_by="cut_out") -> None:
        self.run(120.0)
        self.sample(0.0, events=[boiler.BurnerEvent(self.now, KIND.ENDED_BY, ended_by=ended_by)])


class Run(SimpleNamespace):
    """A ``hotwater_judge.RunSummary`` as the statistics read it."""

    def to_dict(self) -> dict:
        return {"kind": self.kind, "started_ts": self.started_ts, "stopped_ts": self.stopped_ts,
                "stop_reason": self.stop_reason, "first_burn_s": 300.0, "heavy": False,
                "stored_kwh": [1.0, 1.4], "store_estimate_c": 53.0, "gas_kwh": self.gas_kwh,
                "counts_as_reheat": self.counts_as_reheat}


def summary(kind="anchor", started=1_000_000.0, stopped=1_000_600.0, reason="efficient",
            reheat=True, gas=0.0) -> Run:
    return Run(kind=kind, started_ts=started, stopped_ts=stopped, stop_reason=reason,
               gas_kwh=gas, counts_as_reheat=reheat)


# ----------------------------------------------------------------------
# The gas model
# ----------------------------------------------------------------------


class TestGasPower:
    def test_power_is_the_gap_times_the_constant(self):
        gas = S.GasModel()
        assert gas.power_kw(62.0, 45.0) == pytest.approx(0.78 * 17.0)

    def test_power_is_clamped_to_the_boilers_range(self):
        gas = S.GasModel()
        assert gas.power_kw(50.0, 49.0) == 6.3
        assert gas.power_kw(40.0, 50.0) == 6.3                  # the return over the flow
        assert gas.power_kw(90.0, 20.0) == 25.6

    def test_a_reading_that_is_not_a_number_is_the_minimum(self):
        assert S.GasModel().power_kw(float("nan"), 40.0) == 6.3


class TestGasSpans:
    """The model on the recorded pipes against the meter (design 5.2)."""

    def test_the_three_metered_spans(self):
        stats = replayed()
        assert stats.gas_between(utc(5, 10, 15), utc(5, 12, 8), scaled=False) == \
            pytest.approx(3.85, abs=0.1)                         # the 10:45 window; meter 3.9
        assert stats.gas_between(utc(5, 13, 0), utc(5, 14, 3), scaled=False) == \
            pytest.approx(8.3, abs=0.2)                          # the reheat from empty; 8.1
        assert stats.gas_between(utc(5, 12, 8), utc(5, 12, 57), scaled=False) == \
            pytest.approx(1.75, abs=0.1)                         # the 12:36 top-up; 1.95

    def test_the_ledger_agrees_with_the_burns(self):
        stats = replayed()
        for a, b in ((utc(5, 10, 15), utc(5, 12, 8)), (utc(5, 12, 8), utc(5, 12, 57)),
                     (utc(5, 12, 57), utc(5, 14, 3))):
            assert stats.gas.model_kwh(a, b) == pytest.approx(
                stats.gas_between(a, b, scaled=False), abs=0.15)

    def test_the_pipes_were_read_throughout(self):
        assert replayed().gas.coverage(utc(4, 12, 20), utc(5, 14, 10)) > 0.99

    def test_the_overnight_interval_calibrates_a_ratio_near_one(self):
        stats = new_stats()
        stats.gas = replayed().gas.__class__.from_dict(replayed().gas.to_dict())
        stats.seed_meter()
        overnight = stats.gas.intervals()[0]
        assert (overnight["from_ts"], overnight["to_ts"]) == (utc(4, 20, 5), utc(5, 10, 15))
        assert overnight["counts"] is True
        assert overnight["measured_kwh"] == pytest.approx(1.7 * 11.2)
        assert overnight["ratio"] == pytest.approx(0.96, abs=0.05)


class TestLedger:
    def test_a_burn_shared_over_bins_adds_up(self):
        gas = S.GasModel()
        gas.add_model(90.0, 400.0, 3.1)
        assert gas.model_kwh(0.0, 1000.0) == pytest.approx(3.1)
        assert gas.model_kwh(120.0, 240.0) == pytest.approx(1.2)
        # Inside a bin the kWh are shared evenly (the ledger's 120-s resolution).
        assert gas.model_kwh(90.0, 245.0) == pytest.approx(1.55, abs=0.25)

    def test_a_span_inside_a_bin_gets_its_share(self):
        gas = S.GasModel()
        gas.add_model(0.0, 120.0, 1.2)
        assert gas.model_kwh(30.0, 90.0) == pytest.approx(0.6)

    def test_negative_kwh_takes_back(self):
        gas = S.GasModel()
        gas.add_model(0.0, 300.0, 3.0)
        gas.add_model(150.0, 300.0, -1.5)
        assert gas.model_kwh(0.0, 300.0) == pytest.approx(1.5)

    def test_empty_and_non_finite_input_changes_nothing(self):
        gas = S.GasModel()
        gas.add_model(10.0, 20.0, 0.0)
        gas.add_model(float("nan"), 20.0, 1.0)
        gas.add_model(0.0, 20.0, float("inf"))
        gas.add_coverage(5.0, 5.0)
        assert gas.to_dict()["bins"] == [] and gas.to_dict()["covered"] == []
        assert gas.model_kwh(20.0, 10.0) == 0.0

    def test_a_zero_length_burn_lands_in_its_bin(self):
        gas = S.GasModel()
        gas.add_model(500.0, 500.0, 0.2)
        assert gas.model_kwh(480.0, 600.0) == pytest.approx(0.2)

    def test_coverage_joins_contiguous_spans_and_keeps_gaps(self):
        gas = S.GasModel()
        gas.add_coverage(0.0, 60.0)
        gas.add_coverage(60.0, 120.0)
        gas.add_coverage(1000.0, 1100.0)
        assert gas.coverage(0.0, 120.0) == 1.0
        assert gas.coverage(0.0, 1100.0) == pytest.approx(220.0 / 1100.0)
        assert gas.coverage(500.0, 500.0) == 0.0

    def test_prune_drops_old_bins_and_coverage(self):
        gas = S.GasModel()
        gas.add_model(0.0, 120.0, 1.0)
        gas.add_coverage(0.0, 120.0)
        gas.add_model(90 * 86400.0, 90 * 86400.0 + 120.0, 1.0)
        gas.add_coverage(90 * 86400.0, 90 * 86400.0 + 120.0)
        gas.prune(90 * 86400.0 + 200.0, 35)
        assert gas.model_kwh(0.0, 200.0) == 0.0 and gas.coverage(0.0, 200.0) == 0.0
        assert gas.model_kwh(90 * 86400.0, 90 * 86400.0 + 120.0) == pytest.approx(1.0)


# ----------------------------------------------------------------------
# The meter
# ----------------------------------------------------------------------


def filled_model(kwh_per_day=24.0, days=3.0) -> S.GasModel:
    """A model that put ``kwh_per_day`` into every day and was read throughout."""
    gas = S.GasModel()
    gas.add_coverage(0.0, days * 86400.0)
    gas.add_model(0.0, days * 86400.0, kwh_per_day * days)
    return gas


class TestMeter:
    def test_seed_readings_are_the_owners_seven(self):
        stats = new_stats()
        assert stats.seed_meter() == 7
        readings = stats.gas.readings
        assert len(readings) == 7
        assert readings[0] == (utc(4, 20, 5), 27532.80)
        assert readings[-1] == (utc(5, 14, 3), 27535.762)
        assert stats.seed_meter() == 0                           # idempotent

    def test_the_first_reading_has_no_interval(self):
        gas = S.GasModel()
        assert gas.add_reading(1000.0, 100.0) == (True, "recorded")
        assert gas.intervals() == [] and gas.factor() == 1.0

    def test_a_reading_below_the_previous_is_rejected(self):
        gas = S.GasModel()
        gas.add_reading(1000.0, 100.0)
        ok, text = gas.add_reading(2000.0, 99.0)
        assert not ok and "below the previous reading 100.000" in text
        assert gas.readings == [(1000.0, 100.0)]

    def test_a_back_dated_reading_above_a_later_one_is_rejected(self):
        gas = S.GasModel()
        gas.add_reading(1000.0, 100.0)
        gas.add_reading(3000.0, 105.0)
        ok, text = gas.add_reading(2000.0, 106.0)
        assert not ok and "above the later reading" in text

    def test_a_jump_is_rejected_unless_forced(self):
        gas = S.GasModel()
        gas.add_reading(1000.0, 100.0)
        ok, text = gas.add_reading(2000.0, 131.0)
        assert not ok and "30 m³" in text
        assert gas.add_reading(2000.0, 130.0) == (True, "recorded")      # exactly 30 passes
        assert gas.add_reading(3000.0, 200.0)[0] is False
        assert gas.add_reading(3000.0, 200.0, force=True) == (True, "recorded")

    def test_force_does_not_pass_a_reading_below_the_previous(self):
        gas = S.GasModel()
        gas.add_reading(1000.0, 100.0)
        assert gas.add_reading(2000.0, 90.0, force=True)[0] is False

    @pytest.mark.parametrize("ts,m3", [(float("nan"), 1.0), (1.0, float("nan")),
                                        (1.0, float("inf")), (1.0, -1.0)])
    def test_garbage_is_rejected(self, ts, m3):
        assert S.GasModel().add_reading(ts, m3) == (False, "not a valid reading")

    def test_the_same_reading_twice_changes_nothing(self):
        gas = S.GasModel()
        gas.add_reading(1000.0, 100.0)
        assert gas.add_reading(1000.0, 100.0) == (True, "already recorded")
        assert len(gas.readings) == 1

    def test_another_value_at_the_same_time_is_rejected(self):
        gas = S.GasModel()
        gas.add_reading(1000.0, 100.0)
        ok, text = gas.add_reading(1000.4, 101.0)
        assert not ok and "different reading" in text

    def test_an_interval_carries_its_numbers(self):
        gas = filled_model(24.0, 3.0)
        gas.add_reading(0.0, 100.0)
        gas.add_reading(86400.0, 102.0)                          # 22.4 kWh in a day
        (interval,) = gas.intervals()
        assert interval["measured_kwh"] == pytest.approx(22.4)
        assert interval["model_kwh"] == pytest.approx(24.0)
        assert interval["ratio"] == pytest.approx(22.4 / 24.0)
        assert interval["kwh_per_day"] == pytest.approx(22.4)
        assert interval["counts"] is True and interval["coverage"] == 1.0

    def test_the_factor_is_the_median_of_the_last_ten(self):
        gas = S.GasModel()
        gas.add_coverage(0.0, 20 * 86400.0)
        gas.add_model(0.0, 20 * 86400.0, 20 * 24.0)
        gas.add_reading(0.0, 0.0)
        total = 0.0
        # Twelve daily intervals: the first two ratios 1.3, the last ten 1.0..1.09.
        ratios = [1.3, 1.3] + [1.0 + 0.01 * i for i in range(10)]
        for day, ratio in enumerate(ratios, start=1):
            total += 24.0 * ratio / 11.2
            gas.add_reading(day * 86400.0, total)
        last_ten = sorted(ratios[-10:])
        expected = (last_ten[4] + last_ten[5]) / 2.0
        assert gas.factor() == pytest.approx(expected)

    @pytest.mark.parametrize("ratio,expected", [(2.0, 1.4), (0.3, 0.7)])
    def test_the_factor_is_clamped(self, ratio, expected):
        gas = filled_model(24.0, 2.0)
        gas.add_reading(0.0, 0.0)
        gas.add_reading(86400.0, 24.0 * ratio / 11.2)
        assert gas.factor() == expected

    def test_a_short_interval_does_not_calibrate(self):
        gas = filled_model(240.0, 1.0)
        gas.add_reading(0.0, 0.0)
        gas.add_reading(5.9 * 3600.0, 12.0)                      # 5.9 h, plenty of gas
        assert gas.intervals()[0]["counts"] is False
        gas.add_reading(5.9 * 3600.0 + 6.1 * 3600.0, 24.0)       # 6.1 h
        assert gas.intervals()[1]["counts"] is True

    def test_a_quiet_interval_does_not_calibrate(self):
        gas = filled_model(4.0, 1.0)                              # 4.0 kWh in 24 h
        gas.add_reading(0.0, 0.0)
        gas.add_reading(86400.0, 0.4)
        assert gas.intervals()[0]["model_kwh"] == pytest.approx(4.0)
        assert gas.intervals()[0]["counts"] is False

    def test_exactly_five_kwh_counts(self):
        gas = filled_model(5.0, 1.0)
        gas.add_reading(0.0, 0.0)
        gas.add_reading(86400.0, 0.5)
        assert gas.intervals()[0]["counts"] is True

    def test_an_interval_the_pipes_were_not_read_for_does_not_calibrate(self):
        gas = S.GasModel()
        gas.add_coverage(0.0, 86400.0 * 0.5)
        gas.add_model(0.0, 86400.0 * 0.5, 12.0)
        gas.add_reading(0.0, 0.0)
        gas.add_reading(86400.0, 2.0)
        interval = gas.intervals()[0]
        assert interval["coverage"] == pytest.approx(0.5) and interval["counts"] is False
        assert gas.factor() == 1.0

    def test_a_back_dated_reading_splits_the_interval(self):
        gas = filled_model(24.0, 3.0)
        gas.add_reading(0.0, 0.0)
        gas.add_reading(2 * 86400.0, 4.0)
        assert len(gas.intervals()) == 1
        gas.add_reading(86400.0, 2.0)
        spans = [(i["from_ts"], i["to_ts"]) for i in gas.intervals()]
        assert spans == [(0.0, 86400.0), (86400.0, 2 * 86400.0)]
        assert all(i["counts"] for i in gas.intervals())

    def test_the_reading_is_the_activity_line(self):
        stats = new_stats()
        stats.gas = filled_model(24.0, 3.0)
        stats.add_meter_reading(0.0, 100.0)
        ok, line = stats.add_meter_reading(86400.0, 102.0)
        assert ok
        assert line == "Gas meter 102.000 m³: 22.4 kWh since 01 Jan 00:00 (model 24.0, ratio 0.93)"
        assert stats.take_lines() == [
            "Gas meter 100.000 m³", line]

    def test_a_short_interval_says_why_it_does_not_calibrate(self):
        stats = new_stats()
        stats.add_meter_reading(utc(5, 10, 15), 27534.50)
        ok, line = stats.add_meter_reading(utc(5, 10, 47), 27534.568)
        assert ok and "0.8 kWh since 10:15" in line and "too short or not read" in line

    def test_a_rejected_reading_says_so(self):
        stats = new_stats()
        stats.add_meter_reading(utc(5, 10, 15), 100.0)
        ok, line = stats.add_meter_reading(utc(5, 12, 0), 90.0)
        assert not ok and line.startswith("Gas meter reading rejected: 90.000 m³ is below")

    def test_a_repeated_reading_is_acknowledged(self):
        stats = new_stats()
        stats.add_meter_reading(utc(5, 10, 15), 100.0)
        ok, line = stats.add_meter_reading(utc(5, 10, 15), 100.0)
        assert ok and "already recorded" in line


# ----------------------------------------------------------------------
# Burns
# ----------------------------------------------------------------------


class TestBurnClasses:
    def test_a_room_burn(self):
        b = Bench()
        b.burn(10, calling={"living"})
        (rec,) = b.s.records()
        assert rec.duration_s == pytest.approx(600.0)
        assert rec.main_load is S.Load.ROOM
        assert rec.load_s[S.Load.ROOM] == pytest.approx(600.0)
        assert rec.load_s[S.Load.HOT_WATER] == 0.0 and rec.load_s[S.Load.JOINT] == 0.0
        assert rec.condensing_s[S.Load.ROOM] == pytest.approx(600.0)         # return 45
        assert rec.gas_kwh[S.Load.ROOM] == pytest.approx(0.78 * 17.0 * 10 / 60, rel=1e-3)

    def test_a_hot_water_burn(self):
        b = Bench()
        b.burn(10, hw=True)
        assert b.s.records()[0].main_load is S.Load.HOT_WATER

    def test_a_burn_with_both_is_joint(self):
        b = Bench()
        b.burn(10, hw=True, calling={"living"})
        rec = b.s.records()[0]
        assert rec.main_load is S.Load.JOINT and rec.load_s[S.Load.JOINT] == pytest.approx(600.0)

    def test_a_burn_with_no_call_known_is_a_room_burn(self):
        b = Bench()
        b.burn(5)
        assert b.s.records()[0].main_load is S.Load.ROOM

    def test_the_load_is_judged_by_the_segment(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0,
                 calling={"living"})
        b.run(300.0)                                              # 5 min of room
        b.sample(0.0, hw=True)
        b.run(300.0)                                              # 5 min joint
        b.sample(30.0, events=[boiler.BurnerEvent(b.now + 30.0, KIND.FLAME_OUT, burn_s=600.0,
                                                  peak_flow_c=62.0)])
        rec = b.s.records()[0]
        assert rec.load_s[S.Load.ROOM] == pytest.approx(300.0, abs=10.0)
        assert rec.load_s[S.Load.JOINT] == pytest.approx(300.0, abs=10.0)
        assert rec.load_s[S.Load.HOT_WATER] == 0.0

    def test_condensing_is_the_return_under_54(self):
        b = Bench()
        b.burn(4, ret=53.9)
        b.burn(4, ret=54.0)
        first, second = b.s.records()
        assert first.condensing_share == pytest.approx(1.0)
        assert second.condensing_share == 0.0

    def test_the_condensing_split_follows_the_return(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        b.sample(0.0, ret=58.0)
        b.run(300.0)
        b.sample(30.0, events=[boiler.BurnerEvent(b.now + 30.0, KIND.FLAME_OUT, burn_s=600.0)])
        rec = b.s.records()[0]
        assert rec.condensing_share == pytest.approx(0.5, abs=0.04)

    def test_gas_follows_the_pipe_gap_clamped(self):
        b = Bench()
        b.burn(10, flow=60.0, ret=59.0)                           # gap 1: the 6.3 kW floor
        assert b.s.records()[0].total_gas_kwh == pytest.approx(6.3 * 10 / 60, rel=1e-3)

    def test_the_flame_out_cuts_the_burn_back_to_the_peak(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(660.0)                                              # integrated 11 min
        assert b.s.open_burn_s == pytest.approx(660.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, burn_s=600.0,
                                                 peak_flow_c=62.0)])
        rec = b.s.records()[0]
        assert rec.duration_s == pytest.approx(600.0)
        assert rec.total_gas_kwh == pytest.approx(0.78 * 17.0 * 10 / 60, rel=1e-3)
        assert b.s.gas.model_kwh(0.0, 2e6) == pytest.approx(rec.total_gas_kwh, rel=1e-3)
        assert b.s.open_burn_s is None

    def test_a_flame_out_with_no_burn_is_ignored(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, burn_s=60.0)])
        assert b.s.records() == []

    def test_a_flame_on_while_lit_closes_the_burn_it_lost(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)])
        b.run(60.0)
        assert [r.ended_by for r in b.s.records()] == [None]
        assert b.s.records()[0].duration_s == pytest.approx(300.0)
        assert b.s.open_burn_s == pytest.approx(60.0)

    def test_the_back_dated_flame_counts_from_its_start(self):
        b = Bench()
        b.sample(60.0)
        start = b.now - 60.0
        b.sample(30.0, events=[boiler.BurnerEvent(start, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        assert b.s.open_burn_s == pytest.approx(90.0)

    def test_the_ending_is_the_authority_for_a_cut_out(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, likely_cut_out=True,
                                                 burn_s=300.0)])
        assert b.s.today(b.now).cut_outs == 0                    # the fast flag counts for nothing
        assert b.s.last_burn.ended_by is None
        b.ended("call")
        assert b.s.last_burn.ended_by == "call" and b.s.today(b.now).cut_outs == 0

    def test_a_cut_out_is_counted_when_its_ending_arrives(self):
        b = Bench()
        b.burn(5, ended_by="cut_out")
        b.burn(5, ended_by="call")
        today = b.s.today(b.now)
        assert today.starts == 2 and today.cut_outs == 1
        assert [r.ended_by for r in b.s.records()] == ["cut_out", "call"]

    def test_an_ending_with_the_next_flame_is_matched_to_its_burn(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        b.sample(30.0, events=[boiler.BurnerEvent(b.now + 30.0, KIND.FLAME_OUT, burn_s=300.0)])
        b.run(90.0)
        now = b.now
        b.sample(0.0, events=[boiler.BurnerEvent(now, KIND.FLAME_ON, pause_s=150.0),
                              boiler.BurnerEvent(now, KIND.ENDED_BY, ended_by="cut_out")])
        assert b.s.records()[0].ended_by == "cut_out"
        assert b.s.open_burn_s is not None
        assert b.s.today(b.now).starts == 2 and b.s.today(b.now).cut_outs == 1

    def test_an_ending_the_sensors_could_not_tell_is_unknown(self):
        b = Bench()
        b.burn(5, wait_ended=False)
        b.run(120.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.ENDED_BY, ended_by=None)])
        assert b.s.last_burn.ended_by == "unknown" and b.s.today(b.now).cut_outs == 0

    def test_an_ending_that_never_comes_becomes_unknown(self):
        b = Bench()
        b.burn(5, wait_ended=False)
        b.run(100.0)
        assert b.s.last_burn.ended_by is None
        b.run(200.0)
        assert b.s.last_burn.ended_by == "unknown"

    def test_pause_and_call_to_flame(self):
        b = Bench()
        b.sample(0.0, calling={"living"})
        b.run(90.0)
        b.burn(5, pause_s=None, calling={"living"})
        b.burn(5, pause_s=185.0)
        first, second = b.s.records()
        assert first.call_to_flame_s == pytest.approx(90.0)
        assert first.pause_before_s is None
        assert second.call_to_flame_s is None                    # a relight in the same call
        assert second.pause_before_s == 185.0
        assert b.s.last_pause_s == 185.0 and b.s.last_call_to_flame_s == pytest.approx(90.0)

    def test_a_burn_joined_has_no_call_to_flame(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(60.0)
        b.sample(0.0, hw=True)
        b.run(120.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, burn_s=180.0)])
        assert b.s.records()[0].call_to_flame_s is None

    def test_a_stale_view_adds_nothing_and_does_not_break_the_burn(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(120.0)
        b.sample(120.0, stale=True)
        b.run(120.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, burn_s=360.0)])
        rec = b.s.records()[0]
        assert rec.duration_s == pytest.approx(360.0)
        # The step after the stale report has no pipes; the stale step itself is held from the
        # report before it.
        assert sum(rec.load_s.values()) == pytest.approx(330.0, abs=10.0)
        assert b.s.gas.coverage(b.now - 360.0, b.now) < 1.0

    def test_a_clock_that_goes_back_drops_what_came_after(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        b.sample(-120.0)
        assert b.s.open_burn_s == pytest.approx(180.0, abs=1.0)
        b.run(60.0)
        assert b.s.gas.model_kwh(0.0, 2e6) == pytest.approx(0.78 * 17.0 * 240 / 3600, rel=0.05)

    def test_a_clock_back_before_the_burn_started_drops_it(self):
        b = Bench()
        b.sample(300.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(60.0)
        b.sample(-400.0)
        assert b.s.open_burn_s is None and b.s.gas.model_kwh(0.0, 2e6) == pytest.approx(0.0)

    def test_a_small_step_back_is_ignored(self):
        b = Bench()
        b.run(60.0)
        b.sample(-2.0)
        assert b.s._last_ts == pytest.approx(1_000_060.0)


class TestMainLoad:
    def test_a_zero_length_burn_is_a_room_burn(self):
        rec = S.BurnRecord(0.0, 0.0, None, dict.fromkeys(S.LOADS, 0.0),
                           dict.fromkeys(S.LOADS, 0.0), dict.fromkeys(S.LOADS, 0.0))
        assert rec.main_load is S.Load.ROOM and rec.condensing_share == 0.0

    def test_a_tie_goes_to_the_joint(self):
        loads = {S.Load.ROOM: 60.0, S.Load.HOT_WATER: 0.0, S.Load.JOINT: 60.0}
        rec = S.BurnRecord(0.0, 120.0, "call", loads, dict.fromkeys(S.LOADS, 0.0),
                           dict.fromkeys(S.LOADS, 0.0))
        assert rec.main_load is S.Load.JOINT

    def test_the_record_round_trips(self):
        b = Bench()
        b.burn(5, hw=True, pause_s=200.0)
        rec = b.s.records()[0]
        again = S.BurnRecord.from_dict(json.loads(json.dumps(rec.to_dict())))
        assert again.to_dict() == rec.to_dict()
        assert again.main_load is S.Load.HOT_WATER


# ----------------------------------------------------------------------
# The day and the week
# ----------------------------------------------------------------------


class TestDays:
    def test_the_daily_figures_by_class(self):
        b = Bench()
        b.burn(6, calling={"living"}, ret=45.0)
        b.burn(4, hw=True, calling=set(), ret=58.0)
        b.burn(3, hw=True, calling={"living"}, ret=45.0)
        d = b.s.today(b.now)
        assert d.starts == 3 and d.cut_outs == 3
        assert d.burn_s["room_condensing"] == pytest.approx(360.0)
        assert d.burn_s["hot_water_non_condensing"] == pytest.approx(240.0)
        assert d.burn_s["joint_condensing"] == pytest.approx(180.0)
        assert sum(d.burn_s.values()) == pytest.approx(780.0)
        assert d.condensing_share == pytest.approx(540.0 / 780.0)
        assert d.condensing_share_of(S.Load.HOT_WATER) == 0.0
        assert d.shared_share == pytest.approx(180.0 / 420.0)
        assert d.longest_burn_s == pytest.approx(360.0)
        assert set(d.burn_s) == set(S.BURN_KEYS) and len(S.BURN_KEYS) == 6

    def test_the_gas_split_adds_up(self):
        b = Bench()
        b.burn(6, calling={"living"}, ret=45.0)
        b.burn(4, hw=True, calling=set(), ret=58.0)
        d = b.s.today(b.now)
        assert d.gas_total_kwh == pytest.approx(d.gas_condensing_kwh + d.gas_non_condensing_kwh)
        assert d.gas_kwh[S.Load.ROOM] == pytest.approx(0.78 * 17.0 * 6 / 60, rel=1e-3)
        assert d.gas_kwh[S.Load.HOT_WATER] == pytest.approx(6.3 * 4 / 60, rel=1e-3)   # the floor
        assert d.gas_condensing_kwh == pytest.approx(d.gas_kwh[S.Load.ROOM], rel=1e-3)

    def test_the_gas_of_each_class_is_kept_and_summed_over_the_week(self):
        b = Bench()
        b.burn(6, calling={"living"}, ret=45.0)
        b.burn(4, hw=True, calling=set(), ret=58.0)
        d = b.s.today(b.now)
        assert set(d.gas_split_kwh) == set(S.BURN_KEYS)
        assert d.gas_condensing_of(S.Load.ROOM) == pytest.approx(d.gas_kwh[S.Load.ROOM])
        assert d.gas_non_condensing_of(S.Load.ROOM) == 0.0
        assert d.gas_non_condensing_of(S.Load.HOT_WATER) == pytest.approx(
            d.gas_kwh[S.Load.HOT_WATER])
        assert d.gas_condensing_of(S.Load.JOINT) == 0.0
        assert sum(d.gas_split_kwh.values()) == pytest.approx(d.gas_total_kwh)
        week = b.s.week(b.now)
        assert week.gas_split_kwh == pytest.approx(d.gas_split_kwh)

    def test_a_burn_in_progress_counts_provisionally(self):
        b = Bench()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        d = b.s.today(b.now)
        assert d.starts == 1 and d.burn_total_s == pytest.approx(300.0)
        assert d.longest_burn_s == pytest.approx(300.0)
        assert d.gas_total_kwh == pytest.approx(0.78 * 17.0 * 5 / 60, rel=1e-3)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, burn_s=300.0)])
        again = b.s.today(b.now)
        assert again.burn_total_s == pytest.approx(300.0)
        assert again.gas_total_kwh == pytest.approx(d.gas_total_kwh)

    def test_the_meter_factor_scales_the_gas_and_not_the_minutes(self):
        b = Bench()
        b.burn(10)
        raw = b.s.today(b.now)
        b.s.gas = filled_model(24.0, 3.0)
        b.s.gas.add_reading(0.0, 0.0)
        b.s.gas.add_reading(86400.0, 2.4 / 1.0)                  # ratio 26.88/24 = 1.12
        scale = b.s.factor
        assert scale == pytest.approx(1.12)
        scaled = b.s.today(b.now)
        assert scaled.scale == pytest.approx(1.12)
        assert scaled.gas_total_kwh == pytest.approx(raw.gas_total_kwh * 1.12)
        assert scaled.burn_total_s == raw.burn_total_s
        assert b.s.to_store()["days"][b.s._day_of(b.now)]["gas"]["room_condensing"] == \
            pytest.approx(raw.gas_total_kwh, rel=1e-3)           # the Store keeps the model's own

    def test_degree_days(self):
        b = Bench(start=utc(10, 0, 5))
        b.outdoor = 5.5
        b.sample(0.0)
        b.run(86400.0 / 2, step=600.0)
        assert b.s.today(b.now).degree_days == pytest.approx(10.0 * 0.5, rel=1e-3)

    def test_no_degree_days_above_the_base_or_without_an_outdoor_reading(self):
        b = Bench()
        b.outdoor = 20.0
        b.run(3600.0)
        b.sample(0.0, outdoor=None)
        b.run(3600.0)
        assert b.s.today(b.now).degree_days == 0.0

    def test_a_gap_is_not_integrated(self):
        b = Bench()
        b.outdoor = 5.5
        b.sample(0.0)
        b.sample(7200.0)                                          # a 2-h silence
        assert b.s.today(b.now).degree_days == 0.0
        assert b.s.gas.coverage(b.now - 7200.0, b.now) == 0.0

    def test_the_week_sums_seven_days(self):
        b = Bench(start=utc(10, 12, 0))
        for _ in range(9):
            b.burn(5, calling={"living"})
            b.sample(86400.0 - 5 * 60 - 150.0)
        week = b.s.week(b.now)
        assert week.day == "2026-12-13/2026-12-19"            # days 13-18 had a burn
        assert week.starts == 6 and week.cut_outs == 6
        assert week.burn_total_s == pytest.approx(6 * 300.0)
        assert week.longest_burn_s == pytest.approx(300.0)

    def test_the_days_listed_are_those_with_data(self):
        b = Bench(start=utc(10, 12, 0))
        b.burn(5)
        assert b.s.days() == ["2026-12-10"]
        assert b.s.day("2026-12-10").starts == 1
        assert b.s.day("2026-01-01").starts == 0


class TestMidnight:
    """A closed burn is booked wholly to the day it ENDS on (second review N8):
    a counter never grows after its day has reset.  A start belongs to its
    flame's day."""

    def test_a_burn_over_midnight_is_booked_wholly_to_the_day_it_ends(self):
        b = Bench(start=utc(10, 23, 50), tz=UTC)
        b.burn(20, calling={"living"})                            # 23:50 - 00:10
        before = b.s.day("2026-12-10")
        after = b.s.day("2026-12-11")
        assert before.burn_total_s == 0.0 and before.gas_total_kwh == 0.0
        assert before.longest_burn_s == 0.0
        assert after.burn_total_s == pytest.approx(1200.0, abs=10.0)
        assert before.starts == 1 and after.starts == 0           # a start belongs to its flame
        # The cut-out, as the rest of the burn, to the day it ends on (third
        # review m1: it was booked to the day it started, already reset).
        assert before.cut_outs == 0 and after.cut_outs == 1
        assert after.longest_burn_s == pytest.approx(1200.0)
        assert after.gas_total_kwh == pytest.approx(0.78 * 17.0 * 20 / 60, rel=1e-3)

    def test_the_day_that_has_reset_is_not_added_to_after_midnight(self):
        b = Bench(start=utc(10, 23, 50), tz=UTC)
        b.burn(5)                                                 # 23:50 - 23:55, closed
        evening = b.s.day("2026-12-10")
        snapshot = (evening.burn_total_s, evening.gas_total_kwh, evening.longest_burn_s)
        b.burn(20)                                                # 23:55 - 00:15 ends the 11th
        again = b.s.day("2026-12-10")
        assert (again.burn_total_s, again.gas_total_kwh, again.longest_burn_s) == snapshot
        assert b.s.day("2026-12-11").burn_total_s > 0.0

    def test_the_burn_in_progress_counts_on_the_day_it_is_in(self):
        b = Bench(start=utc(10, 23, 50), tz=UTC)
        b.flow, b.ret = 62.0, 45.0
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)])
        b.run(20 * 60.0)                                          # 00:10, still burning
        assert b.s.day("2026-12-10").burn_total_s == 0.0
        live = b.s.today(b.now, live=True)
        assert live.burn_total_s == pytest.approx(1200.0, abs=10.0)
        assert live.longest_burn_s == pytest.approx(1200.0, abs=10.0)
        assert b.s.today(b.now, live=False).burn_total_s == 0.0

    def test_the_split_follows_the_local_midnight_not_utc(self):
        # BST: 23:50 local on 24 Oct is 22:50 UTC; the local midnight is 23:00 UTC.
        start = dt.datetime(2026, 10, 24, 23, 50, tzinfo=LONDON).timestamp()
        b = Bench(start=start, tz=LONDON)
        b.burn(20)
        assert b.s.day("2026-10-24").burn_total_s == 0.0
        assert b.s.day("2026-10-25").burn_total_s == pytest.approx(1200.0, abs=10.0)

    def test_the_day_the_clocks_go_back_is_25_hours_and_adds_up(self):
        # 25 Oct 2026: 02:00 BST -> 01:00 GMT.  A burn at 01:50 BST and one at the repeated
        # 01:30 GMT are both on the 25th; the next midnight is 00:00 GMT (00:00 UTC on 26th).
        first = dt.datetime(2026, 10, 25, 0, 50, tzinfo=UTC).timestamp()   # 01:50 BST
        b = Bench(start=first, tz=LONDON)
        b.burn(5)
        b.sample(60.0 * 60)
        b.burn(5)
        assert b.s.day("2026-10-25").starts == 2
        b2 = Bench(start=dt.datetime(2026, 10, 25, 23, 55, tzinfo=UTC).timestamp(), tz=LONDON)
        b2.burn(10)                                               # 23:55 GMT to 00:05 GMT
        assert b2.s.day("2026-10-25").burn_total_s == 0.0
        assert b2.s.day("2026-10-26").burn_total_s == pytest.approx(600.0, abs=10.0)

    def test_the_day_the_clocks_go_forward_is_23_hours_and_adds_up(self):
        # 28 Mar 2027: 01:00 GMT -> 02:00 BST; local midnight 28/29 Mar is 23:00 UTC on the 28th.
        start = dt.datetime(2027, 3, 28, 22, 55, tzinfo=UTC).timestamp()
        b = Bench(start=start, tz=LONDON)
        b.burn(10)
        assert b.s.day("2027-03-28").burn_total_s == 0.0
        assert b.s.day("2027-03-29").burn_total_s == pytest.approx(600.0, abs=10.0)
        # Across the change itself: 00:55 GMT to 01:05 GMT is 00:55 GMT to 02:05 BST.
        early = dt.datetime(2027, 3, 28, 0, 55, tzinfo=UTC).timestamp()
        b3 = Bench(start=early, tz=LONDON)
        b3.burn(10)
        assert b3.s.day("2027-03-28").burn_total_s == pytest.approx(600.0, abs=1.0)
        assert b3.s.day("2027-03-28").starts == 1

    def test_the_recorded_days_split_at_midnight_and_sum_to_the_total(self):
        stats = replayed()
        four, five = stats.day("2026-12-04"), stats.day("2026-12-05")
        total = sum(r.duration_s for r in stats.records())
        assert four.burn_total_s + five.burn_total_s == pytest.approx(total, abs=1.0)
        assert four.gas_total_kwh + five.gas_total_kwh == pytest.approx(
            sum(r.total_gas_kwh for r in stats.records()) * stats.factor, rel=1e-6)
        # 56: the pump slosh of 4 Dec 17:49:14, 50 s after a call ended, is no burn
        # (``relight_guard_s``; it was counted, 57, until 2.28.0's fifth review).
        assert four.starts + five.starts == len(stats.records()) == 56
        # The recording's 41 cut-outs after 12:17.  A cut-out needs the flow at 67.5 °C: the
        # slosh at 17:49 (56.6 °C) and the 03:59 burn the call ended (67.3 °C) are no longer
        # counted as cut-outs.  Until 2.28.3, 40: 5 Dec 13:00's cut-out (seen 80 s after its
        # peak) was settled as not known before its ending came (the wait ran from the peak).
        assert four.cut_outs + five.cut_outs == sum(
            1 for r in stats.records() if r.ended_by == "cut_out") == 41
        assert stats.days() == ["2026-12-04", "2026-12-05"]

    def test_the_week_of_the_recording_is_the_two_days(self):
        stats = replayed()
        week = stats.week(utc(5, 14, 15))
        assert week.burn_total_s == pytest.approx(
            stats.day("2026-12-04").burn_total_s + stats.day("2026-12-05").burn_total_s)


# ----------------------------------------------------------------------
# The recorded 4-5 Dec
# ----------------------------------------------------------------------


class TestTheRecordedBurns:
    def test_the_burns_match_the_recording(self):
        stats = replayed()
        rec = recording(60.0)
        expected = [e for e in rec.expected if e["start"] >= VALID_FROM + 60.0]
        burns = [r for r in stats.records() if r.start_ts >= VALID_FROM + 60.0]
        # 56 recorded burns after the valid start.  The observer reads the 12:21:38 one as part of
        # the phantom flame it starts with (the pump slosh at 17:49, which it counted until
        # 2.28.0's fifth review, is no burn).
        assert len(expected) == 56 and len(burns) == 55
        matched = 0
        for want in expected:
            got = min(burns, key=lambda r: abs(r.start_ts - want["start"]))
            if abs(got.start_ts - want["start"]) < 120.0:
                matched += 1
                if abs(want["start"] - utc(4, 13, 58, 5)) > 5.0:       # the removed samples
                    assert abs(got.end_ts - want["end"]) < 90.0
        assert matched == 55

    def test_every_recorded_burn_has_a_match_within_two_minutes(self):
        stats = replayed()
        rec = recording(60.0)
        starts = [r.start_ts for r in stats.records()]
        missing = [e for e in rec.expected if e["start"] > VALID_FROM + 60.0 and
                   not any(abs(s - e["start"]) < 120.0 for s in starts)]
        assert len(missing) <= 1

    def test_the_joint_burns_of_the_evening_are_joint(self):
        stats = replayed()
        joint = [r for r in stats.records() if utc(4, 19, 15) <= r.start_ts <= utc(4, 19, 37)]
        starts = {round(r.start_ts) for r in joint}
        # The 19:15:58, 19:22:07 and 19:28:24 burns have hot water and the living room both.
        assert len(joint) == 3
        assert all(r.main_load is S.Load.JOINT for r in joint), starts
        assert all(r.load_s[S.Load.JOINT] > 0.9 * r.duration_s for r in joint)

    def test_the_hot_water_only_burns_are_hot_water(self):
        stats = replayed()
        night = [r for r in stats.records() if utc(5, 2, 45) <= r.start_ts <= utc(5, 4, 0)]
        assert len(night) >= 8
        assert all(r.main_load is S.Load.HOT_WATER for r in night)

    def test_the_morning_heat_up_is_a_room_load(self):
        stats = replayed()
        morning = [r for r in stats.records() if utc(5, 6, 0) <= r.start_ts <= utc(5, 7, 30)]
        assert len(morning) == 11
        assert all(r.main_load is S.Load.ROOM for r in morning)
        assert sum(1 for r in morning if r.ended_by == "cut_out") == 10

    def test_the_cycling_burns_are_mostly_non_condensing(self):
        stats = replayed()
        cycling = [r for r in stats.records() if utc(5, 3, 8) <= r.start_ts <= utc(5, 3, 53)]
        assert all(r.condensing_share < 0.2 for r in cycling)
        first = [r for r in stats.records() if abs(r.start_ts - utc(5, 2, 45, 49)) < 120]
        assert first and first[0].condensing_share > 0.3

    def test_the_day_totals(self):
        five = replayed().day("2026-12-05")
        assert five.starts >= 20 and five.cut_outs >= 18
        assert 0.0 < five.condensing_share < 0.5
        assert five.shared_share >= 0.0
        assert five.longest_burn_s >= 58.0 * 60            # the reheat from empty, 58.5 min

    def test_the_last_values_for_the_sensors(self):
        stats = replayed()
        assert stats.last_burn is not None and stats.last_burn.start_ts >= utc(5, 14, 0)
        assert stats.last_pause_s is not None
        assert stats.last_call_to_flame_s is not None


# ----------------------------------------------------------------------
# Overlay events
# ----------------------------------------------------------------------


class Room:
    """A room's regulator over a synthetic boiler: ``heat_up`` starts an event
    and returns the bench; ``cycle`` makes the burns."""

    def __init__(self, bench: Bench | None = None, name="Living room") -> None:
        self.b = bench or Bench(start=utc(10, 6, 0))
        self.name = name
        self.lines: list[str] = []

    def mode(self, mode, full_push=False, room_c=None, target_c=None):
        self.lines += self.b.s.on_room(self.name, self.b.now, mode, full_push, room_c, target_c)

    def heat_up(self, cut_outs: int, *, hot_water=False, cond_ret=45.0, deficit=None,
                target=20.0, burn_min=3.0, pause_s=150.0, calling=True):
        """``cut_outs`` cycling burns, each ended by a cut-out, then a last one the
        call ends; mode heat -> coast -> hold afterwards."""
        b = self.b
        room_c = None if deficit is None else target - deficit
        b.sample(0.0, calling={self.name} if calling else set(), hw=hot_water)
        self.mode("heat", room_c=room_c, target_c=None if deficit is None else target)
        b.run(60.0)
        for _ in range(cut_outs):
            b.burn(burn_min, ret=cond_ret, pause_s=pause_s)
            b.run(pause_s - 30.0)
        b.burn(burn_min, ret=cond_ret, ended_by="call", pause_s=pause_s)
        b.sample(0.0, calling=set(), hw=False)
        self.mode("coast", room_c=room_c, target_c=None if deficit is None else target)
        b.run(300.0)
        self.mode("hold", room_c=None if deficit is None else target,
                  target_c=None if deficit is None else target)      # landed
        b.run(400.0)
        self.lines += b.s.take_lines()


class TestOverlayEvents:
    def test_the_recorded_morning_is_a_stand_alone_event(self):
        events = [e for e in replayed().events() if e.start_ts >= utc(5, 5, 0)]
        assert len(events) == 1
        e = events[0]
        assert e.room == "living" and e.kind == "heatup" and not e.overlaid
        assert e.overlay_start_ts is None
        assert e.burns == 11 and e.cut_outs == 10
        assert abs(e.start_ts - utc(5, 6, 0)) <= 61.0        # the first step after the mode change
        assert 83 * 60 - 120 <= e.call_s <= 83 * 60 + 120
        assert 24 * 60 <= e.no_flame_s <= 30 * 60                 # 27 +- 3 of 83 call minutes
        assert 0.15 <= e.condensing_share <= 0.25                 # about 20 % (+-5)
        assert e.longest_burn_s == pytest.approx(29.0 * 60, abs=90.0)
        assert e.mean_burn_s == pytest.approx(312.0, abs=45.0)
        assert e.verdict == "Alone: 10 cut-outs (baseline 10)"
        assert e.baseline["source"] == "reference"
        assert e.minutes_to_target is None                        # the recording has no room reading

    def test_the_morning_event_ends_with_the_mode_and_the_burn(self):
        e = [e for e in replayed().events() if e.start_ts >= utc(5, 5, 0)][0]
        assert utc(5, 7, 23, 0) <= e.end_ts <= utc(5, 7, 40)

    def test_the_midday_test_with_hot_water_is_overlaid(self):
        early = [e for e in replayed().events() if e.start_ts < utc(5, 0, 0)]
        assert len(early) == 1
        e = early[0]
        assert e.overlaid and abs(e.start_ts - utc(4, 12, 59, 36)) < 5.0
        assert e.overlay_start_ts is not None and e.overlay_start_ts < utc(4, 13, 0)
        assert e.verdict.startswith("Overlay helped: 2 cut-outs vs 10")

    def test_the_lines_the_replay_made(self):
        stats = new_stats()
        rec = recording(60.0)
        lines = []
        mode = "stop"
        modes = [m for m in rec.living_modes if m[0] >= utc(5, 5, 0)]
        i = 0
        for step in rec.between(utc(5, 5, 50), utc(5, 9, 0)):
            while i < len(modes) and modes[i][0] <= step.now:
                mode = modes[i][1]
                i += 1
                lines += stats.on_room("living", step.now, mode, False, None, None)
            stats.on_sample(step.view, step.events, step.zones, False, None)
            lines += stats.on_room("living", step.now, mode, False, None, None)
        lines += stats.take_lines()
        assert lines == ["living heat-up alone: 10 cut-outs (baseline 10)"]

    def test_a_heat_up_helped_by_the_overlay(self):
        stats = new_stats()
        living = Room(Bench(stats, utc(10, 6, 0)))
        living.heat_up(3, hot_water=True, cond_ret=45.0)
        (e,) = stats.events()
        assert e.overlaid and e.cut_outs == 3 and e.burns == 4
        assert e.verdict == "Overlay helped: 3 cut-outs vs 10, condensing 100 % vs 20 %"
        assert living.lines == [
            "Living room heat-up with hot water: 3 cut-outs vs 10 alone, condensing 100 % vs "
            "20 %: overlay helped"]

    def test_a_heat_up_the_overlay_did_not_help(self):
        living = Room()
        living.heat_up(9, hot_water=True, cond_ret=58.0)
        (e,) = living.b.s.events()
        assert e.verdict == "No better: 9 cut-outs vs 10"
        assert "overlay" not in living.lines[0] and living.lines[0].endswith(": no better")

    def test_a_heat_up_the_overlay_made_worse(self):
        living = Room()
        living.heat_up(13, hot_water=True, cond_ret=58.0)
        (e,) = living.b.s.events()
        assert e.verdict == "Worse: 13 cut-outs vs 10"
        assert living.lines[0].endswith(": worse")

    def test_condensing_alone_can_help(self):
        living = Room()
        living.heat_up(10, hot_water=True, cond_ret=45.0)
        (e,) = living.b.s.events()
        assert e.verdict == "Overlay helped: 10 cut-outs vs 10, condensing 100 % vs 20 %"

    def test_condensing_up_with_more_cut_outs_is_not_helped(self):
        living = Room()
        living.heat_up(11, hot_water=True, cond_ret=45.0)
        assert living.b.s.events()[0].verdict.startswith("Worse")

    def test_half_the_baseline_cut_outs_is_helped(self):
        living = Room()
        living.heat_up(5, hot_water=True, cond_ret=58.0)
        assert living.b.s.events()[0].verdict.startswith("Overlay helped: 5 cut-outs vs 10")

    def test_hot_water_for_less_than_five_minutes_is_not_an_overlay(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name}, hw=False)
        living.mode("heat")
        b.run(60.0)
        b.burn(3, pause_s=150.0)
        b.sample(0.0, hw=True)
        b.run(299.0)
        b.sample(0.0, hw=False)
        b.burn(3, ended_by="call")
        b.sample(0.0, calling=set())
        living.mode("hold")
        b.run(400.0)
        e = b.s.events()[0]
        assert not e.overlaid and e.verdict.startswith("Alone:")
        b2 = Room()
        b2.b.sample(0.0, calling={b2.name})
        b2.mode("heat")
        b2.b.run(60.0)
        b2.b.sample(0.0, hw=True)
        b2.b.run(301.0)
        b2.b.sample(0.0, hw=False, calling=set())
        b2.mode("hold")
        b2.b.run(400.0)
        e2 = b2.b.s.events()[0]
        assert e2.overlaid and e2.overlay_start_ts == pytest.approx(e2.start_ts + 60.0, abs=2.0)

    def test_an_event_waits_for_the_burn_under_way(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat")
        b.run(60.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        living.mode("hold")
        assert b.s.events() == []                                # the burn has not ended
        b.run(300.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_OUT, burn_s=600.0)])
        assert b.s.events() == []                                # its ending is not known yet
        b.ended("call")
        (e,) = b.s.events()
        assert e.burns == 1 and e.end_ts == pytest.approx(b.now - 120.0 - 30.0, abs=30.0)

    def test_a_full_push_starts_an_event_and_coast_keeps_it_going(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("hold", full_push=True)
        b.run(60.0)
        living.mode("hold", full_push=True)
        b.burn(4, ended_by="call")
        living.mode("coast")
        b.run(300.0)
        assert b.s.events() == []
        living.mode("hold")
        b.run(10.0)
        assert len(b.s.events()) == 1

    def test_heat_coast_heat_is_one_event(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat")
        b.run(60.0)
        living.mode("coast")
        b.run(60.0)
        living.mode("heat")
        b.burn(4, ended_by="call")
        living.mode("hold")
        b.run(10.0)
        assert len(b.s.events()) == 1

    def test_a_hold_that_never_heats_makes_no_event(self):
        living = Room()
        living.mode("hold")
        living.b.run(600.0)
        living.mode("stop")
        assert living.b.s.events() == []

    def test_each_room_has_its_own_event(self):
        b = Bench(start=utc(10, 6, 0))
        a, c = Room(b, "Living room"), Room(b, "Study")
        b.sample(0.0, calling={"Living room", "Study"})
        a.mode("heat")
        c.mode("heat")
        b.run(60.0)
        b.burn(4, ended_by="call")
        b.sample(0.0, calling=set())
        a.mode("hold")
        b.run(10.0)
        assert [e.room for e in b.s.events()] == ["Living room"]
        c.mode("hold")
        b.run(10.0)
        assert [e.room for e in b.s.events()] == ["Living room", "Study"]
        assert b.s.events()[1].burns == 1                         # the burn is the boiler's, shared

    def test_the_lines_come_out_of_take_lines_when_the_burn_ends_later(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat")
        b.run(60.0)
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(120.0)
        assert living.b.s.on_room(living.name, b.now, "hold", False, None, None) == []
        b.sample(30.0, events=[boiler.BurnerEvent(b.now + 30.0, KIND.FLAME_OUT, burn_s=150.0)])
        b.ended("call")
        assert len(b.s.take_lines()) == 1
        assert b.s.take_lines() == []

    def test_a_new_event_while_one_waits_to_land_ends_the_old_one(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat", room_c=19.0, target_c=20.0)
        b.run(60.0)
        b.burn(3, ended_by="call")
        living.mode("hold", room_c=19.5, target_c=20.0)
        b.run(600.0)
        assert b.s.events() == []                                 # not within 0.1 of the target yet
        living.mode("heat", room_c=19.5, target_c=20.0)
        assert len(b.s.events()) == 1 and b.s.events()[0].minutes_to_target is None

    def test_events_are_kept_to_the_limit(self):
        stats = new_stats(keep_events=3)
        living = Room(Bench(stats, utc(10, 6, 0)))
        for _ in range(5):
            living.heat_up(1)
        assert len(stats.events()) == 3
        assert stats.events(2) == stats.events()[-2:]
        assert stats.overlay_last is stats.events()[-1]

    def test_an_event_round_trips(self):
        living = Room()
        living.heat_up(3, hot_water=True)
        e = living.b.s.events()[0]
        again = S.OverlayEvent.from_dict(json.loads(json.dumps(e.to_dict())))
        assert again == e


class TestLanding:
    def test_the_landing_is_the_time_to_within_a_tenth(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat", room_c=19.2, target_c=20.0)           # deficit 0.8
        b.run(600.0)
        living.mode("heat", room_c=19.8, target_c=20.0)
        b.burn(3, ended_by="call")
        living.mode("coast", room_c=19.85, target_c=20.0)
        b.run(300.0)
        living.mode("hold", room_c=19.85, target_c=20.0)
        assert b.s.events() == []                                 # still landing
        b.run(600.0)
        living.mode("hold", room_c=19.9, target_c=20.0)           # within 0.1
        (e,) = b.s.events()
        assert e.deficit_c == pytest.approx(0.8)
        assert e.minutes_to_target == pytest.approx((b.now - e.start_ts) / 60.0, abs=0.5)

    def test_a_landing_never_reached_is_capped_at_240_minutes(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat", room_c=19.0, target_c=20.0)
        b.burn(3, ended_by="call")
        living.mode("hold", room_c=19.4, target_c=20.0)
        b.run(230 * 60.0, step=600.0)
        living.mode("hold", room_c=19.4, target_c=20.0)
        assert b.s.events() == []
        b.run(12 * 60.0, step=60.0)
        assert b.s.events()[0].minutes_to_target == 240.0

    def test_a_target_that_moves_ends_the_wait(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat", room_c=19.0, target_c=20.0)
        b.burn(3, ended_by="call")
        living.mode("hold", room_c=19.4, target_c=20.0)
        b.run(60.0)
        living.mode("hold", room_c=19.4, target_c=18.0)           # a lower preset
        assert b.s.events()[0].minutes_to_target is None

    def test_a_later_landing_is_worse(self):
        stats = new_stats()
        for i in range(3):                                        # three own stand-alone events
            living = Room(Bench(stats, utc(10 + i, 6, 0)))
            living.mode("heat", room_c=19.2, target_c=20.0)
            living.b.sample(0.0, calling={living.name})
            living.b.burn(3, ended_by="call")
            living.mode("hold", room_c=20.0, target_c=20.0)
            living.b.run(600.0)
        assert [e.baseline["source"] for e in stats.events()] == ["reference"] * 3
        base_minutes = [e.minutes_to_target for e in stats.events()]
        assert all(m is not None and m < 6 for m in base_minutes)
        late = Room(Bench(stats, utc(14, 6, 0)))
        late.b.sample(0.0, calling={late.name}, hw=True)
        late.mode("heat", room_c=19.2, target_c=20.0)
        late.b.burn(3, ended_by="call")
        late.b.run(360.0)
        late.mode("hold", room_c=19.5, target_c=20.0)
        late.b.run(30 * 60.0)
        late.mode("hold", room_c=19.95, target_c=20.0)
        e = stats.events()[-1]
        assert e.baseline["source"] == "own" and e.overlaid
        assert e.minutes_to_target > 30
        assert e.verdict == "Worse: landed 43 min later, 4 cut-outs vs 10" or \
            e.verdict.startswith("Worse")


class TestBaseline:
    def seeded(self, count, cut_outs=6, deficit=0.8):
        stats = new_stats()
        for i in range(count):
            living = Room(Bench(stats, utc(1 + i, 6, 0)))
            living.heat_up(cut_outs, deficit=deficit)
        return stats

    def test_fewer_than_three_own_events_use_the_reference(self):
        stats = self.seeded(2)
        living = Room(Bench(stats, utc(20, 6, 0)))
        living.heat_up(2, hot_water=True, deficit=0.8)
        e = stats.events()[-1]
        assert e.baseline["source"] == "reference" and e.baseline["events"] == 2
        assert e.baseline["cut_outs"] == REFERENCE["cut_outs"]
        assert {k: e.baseline[k] for k in REFERENCE} == REFERENCE

    def test_three_own_events_are_the_baseline(self):
        stats = self.seeded(3)
        living = Room(Bench(stats, utc(20, 6, 0)))
        living.heat_up(2, hot_water=True, deficit=0.8)
        e = stats.events()[-1]
        assert e.baseline["source"] == "own" and e.baseline["events"] == 3
        assert e.baseline["cut_outs"] == 6 and e.baseline["burns"] == 7
        assert e.verdict.startswith("Overlay helped: 2 cut-outs vs 6")

    def test_the_median_of_the_last_five(self):
        stats = new_stats()
        for i, cuts in enumerate([20, 20, 4, 6, 8, 10, 12]):
            Room(Bench(stats, utc(1 + i, 6, 0))).heat_up(cuts, deficit=0.8)
        living = Room(Bench(stats, utc(20, 6, 0)))
        living.heat_up(3, hot_water=True, deficit=0.8)
        e = stats.events()[-1]
        assert e.baseline["events"] == 5 and e.baseline["cut_outs"] == 8        # 4 6 8 10 12

    def test_only_events_of_a_similar_deficit_count(self):
        stats = self.seeded(4, deficit=1.6)
        living = Room(Bench(stats, utc(20, 6, 0)))
        living.heat_up(2, hot_water=True, deficit=0.8)
        assert stats.events()[-1].baseline["source"] == "reference"
        living2 = Room(Bench(stats, utc(21, 6, 0)))
        living2.heat_up(2, hot_water=True, deficit=1.4)
        assert stats.events()[-1].baseline["source"] == "own"

    def test_overlaid_events_and_other_rooms_are_not_a_baseline(self):
        stats = new_stats()
        for i in range(3):
            Room(Bench(stats, utc(1 + i, 6, 0))).heat_up(6, hot_water=True, deficit=0.8)
        for i in range(3):
            Room(Bench(stats, utc(5 + i, 6, 0)), "Study").heat_up(6, deficit=0.8)
        living = Room(Bench(stats, utc(20, 6, 0)))
        living.heat_up(2, hot_water=True, deficit=0.8)
        assert stats.events()[-1].baseline["source"] == "reference"

    def test_unknown_deficits_take_any_event(self):
        stats = self.seeded(3, deficit=None)
        living = Room(Bench(stats, utc(20, 6, 0)))
        living.heat_up(2, hot_water=True)
        assert stats.events()[-1].baseline["source"] == "own"


REFERENCE = S.REFERENCE_BASELINE


class TestReference:
    def test_the_reference_is_the_5_dec_morning(self):
        assert REFERENCE == {"burns": 11, "cut_outs": 10, "longest_burn_s": 1740,
                             "mean_burn_s": 312, "no_flame_share": 27 / 83,
                             "condensing_share": 0.20, "minutes_to_target": 133}


class TestTally:
    def run_events(self, specs):
        stats = new_stats()
        for i, (cuts, hot_water, ret) in enumerate(specs):
            Room(Bench(stats, utc(1 + i, 6, 0))).heat_up(cuts, hot_water=hot_water, cond_ret=ret)
        return stats

    def test_cut_outs_and_starts_avoided(self):
        stats = self.run_events([(3, True, 58.0), (5, True, 58.0), (9, False, 58.0)])
        tally = stats.overlay_tally(utc(10, 0, 0))
        assert tally["events"] == 2                               # the stand-alone one is not overlaid
        assert tally["cut_outs_avoided"] == (10 - 3) + (10 - 5)
        assert tally["starts_avoided"] == (11 - 4) + (11 - 6)
        assert tally["estimate"] is True

    def test_the_tally_can_be_negative(self):
        stats = self.run_events([(14, True, 58.0), (12, True, 58.0)])
        tally = stats.overlay_tally(utc(10, 0, 0))
        assert tally["cut_outs_avoided"] == (10 - 14) + (10 - 12)
        assert tally["starts_avoided"] < 0
        assert tally["kwh_low"] <= tally["kwh"] <= tally["kwh_high"] and tally["kwh"] < 0.0

    def test_the_kwh_estimate_is_a_range(self):
        stats = self.run_events([(3, True, 58.0)])
        tally = stats.overlay_tally(utc(10, 0, 0))
        assert tally["starts_avoided"] == 7.0
        per_min = 0.11 * 0.08
        assert tally["kwh_low"] == pytest.approx(tally["condensing_min_gained"] * per_min, abs=0.01)
        assert tally["kwh_high"] == pytest.approx(0.7 + tally["condensing_min_gained"] * per_min,
                                                  abs=0.01)
        assert tally["kwh_low"] <= tally["kwh"] <= tally["kwh_high"]

    def test_condensing_minutes_gained_are_worth_eight_points(self):
        stats = self.run_events([(3, True, 45.0)])
        tally = stats.overlay_tally(utc(10, 0, 0))
        e = stats.events()[0]
        gained = (1.0 - 0.20) * 4 * e.mean_burn_s / 60.0
        assert tally["condensing_min_gained"] == pytest.approx(gained, abs=0.1)
        assert tally["kwh_low"] == pytest.approx(gained * 0.11 * 0.08, abs=0.02)

    def test_since_limits_the_tally(self):
        stats = self.run_events([(3, True, 58.0), (5, True, 58.0)])
        later = stats.overlay_tally(utc(10, 0, 0), since=utc(2, 0, 0))
        assert later["events"] == 1 and later["cut_outs_avoided"] == 5
        assert stats.overlay_tally(utc(10, 0, 0), since=utc(9, 0, 0))["events"] == 0

    def test_an_empty_tally_is_zero(self):
        tally = new_stats().overlay_tally(0.0)
        assert tally["events"] == 0 and tally["cut_outs_avoided"] == 0
        assert tally["kwh"] == 0.0

    def test_a_buffer_attempt_too_short_is_not_counted(self):
        stats = new_stats()
        b = Bench(stats, utc(10, 6, 0))
        b.sample(0.0, calling={"Living room"})
        start = b.now
        b.run(60.0)
        stats.on_run_summary(summary("buffer", start, b.now, "buffer_failed"))
        b.run(200.0)
        (e,) = stats.events()
        assert e.verdict.startswith("Too short to judge")
        assert stats.overlay_tally(b.now)["events"] == 0


class TestBufferEvents:
    def attempt(self, *, cut_outs, minutes=14.0):
        stats = new_stats()
        b = Bench(stats, utc(10, 9, 0))
        Room(b, "Living room").mode("hold", room_c=19.5, target_c=20.0)
        b.sample(0.0, calling={"Living room"})
        start = b.now
        b.run(60.0)
        for _ in range(cut_outs):
            b.burn(3, hw=True, calling={"Living room"}, pause_s=150.0)
        b.burn(minutes - 3.0 * cut_outs - 1.0, hw=True, ended_by="call")
        stop = b.now - 100.0
        stats.on_run_summary(summary("buffer", start, stop, "cut_out"))
        b.run(300.0)
        return stats

    def test_a_buffer_attempt_that_stopped_the_cycling_helped(self):
        stats = self.attempt(cut_outs=0, minutes=12.0)
        (e,) = stats.events()
        assert e.kind == "buffer" and e.overlaid and e.room == "Living room"
        assert e.deficit_c == pytest.approx(0.5)
        assert e.verdict.startswith("Overlay helped: 0 cut-outs vs ")
        assert "expected for that call" in stats.take_lines()[0]

    def test_a_buffer_attempt_that_cycled_as_much_was_no_better(self):
        stats = self.attempt(cut_outs=3, minutes=30.0)
        (e,) = stats.events()
        expected = e.baseline["cut_outs"]
        assert expected == pytest.approx(10 * e.call_s / (83 * 60), abs=0.1)
        assert e.verdict.startswith(("No better", "Worse", "Overlay helped"))

    def test_the_buffer_baseline_is_scaled_to_the_call(self):
        stats = self.attempt(cut_outs=0, minutes=12.0)
        e = stats.events()[0]
        assert e.baseline["minutes_to_target"] is None
        assert e.baseline["cut_outs"] == round(10 * e.call_s / (83 * 60), 1)
        assert e.minutes_to_target is None

    def test_the_room_is_the_one_calling(self):
        stats = new_stats()
        b = Bench(stats, utc(10, 9, 0))
        b.sample(0.0, calling={"Study", "Living room"})
        start = b.now
        b.run(600.0)
        stats.on_run_summary(summary("buffer", start, b.now, "buffer_no_relight"))
        b.run(200.0)
        assert stats.events()[0].room == "Living room"

    def test_with_nothing_calling_the_last_room_seen_is_used(self):
        stats = new_stats()
        b = Bench(stats, utc(10, 9, 0))
        Room(b, "Study").mode("hold", room_c=19.0, target_c=20.0)
        start = b.now
        b.run(600.0)
        stats.on_run_summary(summary("buffer", start, b.now, "buffer_no_relight"))
        b.run(200.0)
        assert stats.events()[0].room == "Study"

    def test_with_no_room_known_it_is_blank(self):
        stats = new_stats()
        b = Bench(stats, utc(10, 9, 0))
        start = b.now
        b.run(600.0)
        stats.on_run_summary(summary("buffer", start, b.now, "buffer_no_relight"))
        b.run(200.0)
        assert stats.events()[0].room == ""


# ----------------------------------------------------------------------
# Hot water runs
# ----------------------------------------------------------------------


class TestRuns:
    def make(self):
        stats = new_stats()
        b = Bench(stats, utc(10, 7, 0))
        return stats, b

    def test_the_gas_of_a_run_is_filled_and_finished_after_the_tail(self):
        stats, b = self.make()
        start = b.now
        b.burn(8, hw=True, ended_by="cut_out")
        run = summary("anchor", start, b.now - 10.0, "efficient")
        stats.on_run_summary(run)
        first = run.gas_kwh
        assert first == pytest.approx(0.78 * 17.0 * 8 / 60, rel=1e-3)
        b.run(60.0)
        assert stats.runs()[0]["done"] is False
        b.run(120.0)
        assert stats.runs()[0]["done"] is True
        assert run.gas_kwh >= first

    def test_gas_between_shares_a_burn_evenly(self):
        stats, b = self.make()
        start = b.burn(10, hw=True)
        total = stats.gas_between(start, start + 600.0)
        assert stats.gas_between(start, start + 300.0) == pytest.approx(total / 2.0)
        assert stats.gas_between(start + 600.0, start + 900.0) == 0.0

    def test_gas_between_counts_the_burn_in_progress(self):
        stats, b = self.make()
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        assert stats.gas_between(b.now - 300.0, b.now) == pytest.approx(0.78 * 17.0 * 5 / 60,
                                                                       rel=1e-3)

    def test_gas_between_is_scaled_by_the_factor(self):
        stats, b = self.make()
        start = b.burn(10)
        stats.gas = filled_model(24.0, 2.0)
        stats.gas.add_reading(0.0, 0.0)
        stats.gas.add_reading(86400.0, 24.0 * 1.2 / 11.2)
        assert stats.gas_between(start, start + 600.0) == pytest.approx(
            stats.gas_between(start, start + 600.0, scaled=False) * 1.2)

    @pytest.mark.parametrize("reason,extra", [
        ("already_full", 0.275), ("efficient", 0.5), ("cut_out", 0.0), ("cap", 0.0)])
    def test_a_window_run_saves_its_tail_less_the_credit(self, reason, extra):
        stats, b = self.make()
        start = b.now
        b.burn(6, hw=True)
        stats.on_run_summary(summary("anchor", start, start + 400.0, reason))
        b.run(200.0)
        assert stats.today(b.now).hw_saving_kwh == pytest.approx(2.5 - 1.1 + extra)

    @pytest.mark.parametrize("kind", ["early", "join"])
    def test_early_and_joined_runs_are_windows_too(self, kind):
        stats, b = self.make()
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary(kind, start, start + 300.0, "cut_out"))
        b.run(200.0)
        assert stats.today(b.now).hw_saving_kwh == pytest.approx(1.4)

    @pytest.mark.parametrize("kind", ["buffer", "manual", "arrival", "vacation_return",
                                      "timed", "outside"])
    def test_other_runs_claim_nothing(self, kind):
        stats, b = self.make()
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary(kind, start, start + 300.0, "cut_out"))
        b.run(200.0)
        assert stats.today(b.now).hw_saving_kwh == 0.0

    @pytest.mark.parametrize("reason", ["no_flame", "command_failed", "watchdog",
                                        "sensors_stale", "mode_off", "vacation"])
    def test_a_run_that_put_no_heat_in_claims_nothing(self, reason):
        stats, b = self.make()
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary("anchor", start, start + 300.0, reason))
        b.run(200.0)
        assert stats.today(b.now).hw_saving_kwh == 0.0

    def test_a_run_that_is_no_reheat_claims_nothing(self):
        stats, b = self.make()
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary("anchor", start, start + 300.0, "cut_out", reheat=False))
        b.run(200.0)
        assert stats.today(b.now).hw_saving_kwh == 0.0

    def test_a_full_cycle_gives_the_credit_back_with_its_tail(self):
        stats, b = self.make()
        start = b.now
        b.burn(15, hw=True, pause_s=None)                         # the first burn
        for _ in range(6):
            b.run(120.0)
            b.burn(3, hw=True, pause_s=150.0)                     # the cycling tail
        stop = b.now - 60.0
        stats.on_run_summary(summary("full_cycle", start, stop, "full_cycle_done"))
        b.run(200.0)
        tail = 6 * 0.78 * 17.0 * 3 / 60
        assert stats.today(b.now).hw_saving_kwh == pytest.approx(1.4 - tail, rel=0.05)
        assert stats.today(b.now).hw_saving_kwh < 0.0

    def test_the_saving_lands_on_the_day_the_run_stopped(self):
        stats, b = self.make()
        b.sample(0.0)
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary("anchor", start, start + 300.0, "cut_out"))
        b.run(200.0)
        assert stats.day("2026-12-10").hw_saving_kwh == pytest.approx(1.4)
        assert stats.day("2026-12-11").hw_saving_kwh == 0.0

    def test_a_summary_that_never_stopped_is_ignored(self):
        stats, b = self.make()
        run = summary("anchor", b.now, None, None)
        stats.on_run_summary(run)
        assert stats.runs() == []

    def test_the_run_records_carry_the_saving(self):
        stats, b = self.make()
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary("anchor", start, start + 300.0, "efficient"))
        b.run(200.0)
        (run,) = stats.runs()
        assert run["saving_kwh"] == pytest.approx(1.9) and run["done"] is True
        assert run["kind"] == "anchor" and run["gas_kwh"] > 0


# ----------------------------------------------------------------------
# The Store
# ----------------------------------------------------------------------


class TestStore:
    def busy(self) -> Bench:
        stats = new_stats()
        b = Bench(stats, utc(10, 6, 0))
        living = Room(b)
        b.outdoor = 4.0
        living.heat_up(3, hot_water=True, deficit=0.8)
        start = b.burn(6, hw=True)
        stats.on_run_summary(summary("anchor", start, start + 360.0, "efficient"))
        b.run(300.0)
        stats.seed_meter()
        return b

    def test_the_round_trip_changes_nothing(self):
        b = self.busy()
        again = restored(b.s)
        assert json.loads(json.dumps(again.to_store())) == json.loads(json.dumps(b.s.to_store()))
        assert again.today(b.now).burn_s == b.s.today(b.now).burn_s
        assert [e.to_dict() for e in again.events()] == [e.to_dict() for e in b.s.events()]
        assert again.gas.intervals() == b.s.gas.intervals()
        assert again.runs() == b.s.runs()

    def test_the_store_is_json(self):
        data = self.busy().s.to_store()
        assert json.loads(json.dumps(data)) == data

    def test_an_open_burn_is_closed_when_it_is_taken_back(self):
        b = Bench(start=utc(10, 6, 0))
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], flow=62.0, ret=45.0)
        b.run(300.0)
        again = restored(b.s)
        assert again.open_burn_s is None
        (rec,) = again.records()
        assert rec.duration_s == pytest.approx(300.0) and rec.ended_by == "unknown"
        assert again.today(b.now).burn_total_s == pytest.approx(300.0)
        assert again.today(b.now).starts == 1

    def test_the_model_gas_survives_and_the_meter_still_calibrates(self):
        b = Bench(start=0.0)
        b.s.gas.add_reading(0.0, 0.0)
        b.run(86400.0, step=600.0)
        again = restored(b.s)
        assert again.gas.coverage(0.0, 86400.0) == pytest.approx(1.0, abs=0.01)
        ok, _ = again.gas.add_reading(86400.0, 0.1)
        assert ok

    def test_events_waiting_to_land_survive(self):
        living = Room()
        b = living.b
        b.sample(0.0, calling={living.name})
        living.mode("heat", room_c=19.0, target_c=20.0)
        b.burn(3, ended_by="call")
        living.mode("hold", room_c=19.4, target_c=20.0)
        b.run(60.0)
        again = restored(b.s)
        assert again.events() == []
        again.on_room(living.name, b.now + 600.0, "hold", False, 19.95, 20.0)
        assert len(again.events()) == 1 and again.events()[0].minutes_to_target > 5

    def test_the_first_sample_after_a_restart_starts_afresh(self):
        b = self.busy()
        again = restored(b.s)
        view = boiler.ObserverView(b.now + 7200.0, 40.0, 38.0, None, False, None, None, False)
        again.outdoor = None
        again.on_sample(view, [], frozenset(), False, 5.0)
        assert again.today(b.now + 7200.0).degree_days == pytest.approx(
            b.s.today(b.now).degree_days, abs=1e-4)

    def test_runs_not_finished_are_finished_after_a_restart(self):
        stats = new_stats()
        b = Bench(stats, utc(10, 7, 0))
        start = b.burn(5, hw=True)
        stats.on_run_summary(summary("anchor", start, b.now - 10.0, "cut_out"))
        again = restored(stats)
        assert again.runs()[0]["done"] is False
        b.run(200.0)
        again.on_sample(boiler.ObserverView(b.now, 40.0, 38.0, None, False, None, None, False),
                        [], frozenset(), False, None)
        assert again.runs()[0]["done"] is True
        assert again.today(b.now).hw_saving_kwh == pytest.approx(1.4)

    def test_times_from_the_future_are_not_taken_back(self):
        b = self.busy()
        again = restored(b.s, now=utc(10, 6, 30))
        assert all(r.start_ts <= utc(10, 6, 30) for r in again.records())
        assert all(r.end_ts <= utc(10, 6, 30) for r in again.records())
        assert all(e.start_ts <= utc(10, 6, 30) for e in again.events())

    @pytest.mark.parametrize("data", [None, {}])
    def test_empty_data_starts_fresh_without_a_line(self, data):
        stats = S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                         parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), UTC)
        assert stats.records() == [] and stats.take_lines() == []

    @pytest.mark.parametrize("data", [[], "x", 5])
    def test_data_that_is_not_a_dict_starts_fresh_with_a_line(self, data):
        stats = S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                         parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), UTC)
        assert stats.records() == []
        assert "could not be read" in stats.take_lines()[0]

    @pytest.mark.parametrize("section,bad", [
        ("records", [{"start_ts": 1.0}]), ("days", {"2026-12-01": {}}), ("days", {"x": {}}),
        ("events", [{"room": "a"}]), ("live", [{"room": "a", "kind": "heatup"}]),
        ("runs", [{"kind": "anchor"}]), ("meter", {"readings": [[1.0]]}),
        ("calls", [[1.0]]), ("records", "text"), ("events", 5)])
    def test_a_section_that_cannot_be_read_is_dropped_with_a_line(self, section, bad):
        good = self.busy().s.to_store()
        data = json.loads(json.dumps(good))
        data[section] = bad
        stats = S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                         parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), UTC)
        lines = stats.take_lines()
        assert any(section in line and "could not be read" in line for line in lines)
        for other in ("records", "events", "days"):
            if other != section and good[other]:
                assert getattr(stats, {"records": "_records", "events": "_events",
                                       "days": "_days"}[other])

    def test_an_open_burn_that_cannot_be_read_is_dropped_with_a_line(self):
        data = json.loads(json.dumps(self.busy().s.to_store()))
        data["open"] = {"start_ts": "x"}
        stats = S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                         parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), UTC)
        assert any("burn that was lit" in line for line in stats.take_lines())

    def test_retention_prunes_old_data(self):
        stats = new_stats(keep_burns_days=1, keep_days=2, keep_runs_days=1, keep_calls_h=1.0,
                          keep_ledger_days=1)
        b = Bench(stats, utc(1, 6, 0))
        for _ in range(4):
            start = b.burn(5, hw=True, calling={"x"})
            stats.on_run_summary(summary("anchor", start, start + 300.0, "cut_out"))
            b.run(86400.0 - 600.0, step=3000.0)
        b.sample(600.0)
        assert len(stats.records()) <= 1
        assert len(stats.days()) <= 3
        assert len(stats.runs()) <= 1
        assert all(idx * S.LEDGER_BIN_S >= b.now - 86400.0 - 600.0
                   for idx, _ in stats.gas.to_dict()["bins"])

    def test_the_calls_are_kept_for_a_while_and_the_state_at_the_cut_is_not_lost(self):
        stats = new_stats(keep_calls_h=1.0)
        b = Bench(stats, utc(1, 6, 0))
        b.sample(0.0, calling={"a"}, hw=True)
        b.run(5 * 3600.0, step=900.0)
        b.sample(900.0)
        calls = stats.to_store()["calls"]
        assert calls and calls[0][1] == ["a"] and calls[0][2] is True


class TestMigration:
    def v10(self):
        return {
            "records": [], "open": None, "events": [], "live": [], "meter": {
                "readings": [], "intervals": [], "bins": [], "covered": []},
            "days": {"2026-12-05": {
                "starts": 3, "cut_outs": 2, "longest_burn_s": 600.0, "degree_days": 1.5,
                "burn_s": dict.fromkeys(S.BURN_KEYS, 1.0), "gas": dict.fromkeys(S.BURN_KEYS, 0.1)}},
            "runs": [{"kind": "anchor", "started_ts": 1.0, "stopped_ts": 2.0,
                      "stop_reason": "efficient", "gas_kwh": 1.0, "counts_as_reheat": True}],
            "calls": [],
        }

    def test_the_current_version(self):
        assert (S.STORE_KEY, S.STORE_VERSION, S.STORE_MINOR_VERSION) == \
            ("roomstat.boiler_stats", 1, 2)

    def test_1_0_gains_the_saving_fields(self):
        data = S.migrate_store(1, 0, self.v10())
        assert data["days"]["2026-12-05"]["saving_kwh"] == 0.0
        assert data["runs"][0]["saving_kwh"] == 0.0 and data["runs"][0]["done"] is True

    def test_a_migrated_save_loads(self):
        data = S.migrate_store(1, 0, self.v10())
        stats = S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                         parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), UTC)
        assert stats.take_lines() == []
        assert stats.day("2026-12-05").starts == 3
        assert stats.runs()[0]["done"] is True

    def test_the_old_save_loads_even_unmigrated(self):
        stats = S.BoilerStats.from_store(self.v10(), parameters.BoilerObserverConfig(),
                                         parameters.GasModelConfig(),
                                         parameters.HotWaterConfig(), UTC)
        assert stats.take_lines() == [] and stats.day("2026-12-05").hw_saving_kwh == 0.0

    def test_the_current_version_is_left_alone(self):
        data = self.busy_store()
        assert S.migrate_store(1, 1, data) == data

    def busy_store(self):
        return {"days": {"2026-12-05": {"saving_kwh": 2.0}}, "runs": [{"saving_kwh": 1.0}]}

    def test_existing_values_are_kept(self):
        data = {"days": {"d": {"saving_kwh": 3.0}}, "runs": [{"saving_kwh": 1.0, "done": False}]}
        out = S.migrate_store(1, 0, data)
        assert out["days"]["d"]["saving_kwh"] == 3.0
        assert out["runs"][0] == {"saving_kwh": 1.0, "done": False}

    def test_the_input_is_not_changed(self):
        data = self.v10()
        S.migrate_store(1, 0, data)
        assert "saving_kwh" not in data["days"]["2026-12-05"]

    def test_a_newer_major_version_cannot_be_read(self):
        with pytest.raises(ValueError):
            S.migrate_store(2, 0, {})

    def test_odd_sections_do_not_crash_the_migration(self):
        assert S.migrate_store(1, 0, {"days": 5, "runs": "x"}) == {"days": 5, "runs": "x"}
        assert S.migrate_store(1, 0, "junk") == {}


# ----------------------------------------------------------------------
# The numbers
# ----------------------------------------------------------------------


class TestConfig:
    def test_the_defaults_are_the_designs(self):
        cfg = parameters.BoilerStatsConfig()
        assert cfg.segment_s == 10.0 and cfg.degree_day_base_c == 15.5
        assert cfg.overlay_min_hot_water_s == 300.0
        assert (cfg.baseline_events, cfg.baseline_min_events) == (5, 3)
        assert cfg.baseline_deficit_tol_c == 0.5 and cfg.minutes_to_target_cap_min == 240.0
        assert (cfg.keep_burns_days, cfg.keep_days, cfg.keep_events, cfg.keep_runs_days) == \
            (7, 400, 200, 60)
        assert cfg.kwh_per_start_low == 0.0 and cfg.kwh_per_start_high == 0.1
        assert cfg.condensing_kwh_per_min * cfg.condensing_gain == pytest.approx(0.0088)

    def test_the_tail_numbers_are_the_hot_water_configs(self):
        hw = parameters.HotWaterConfig()
        assert (hw.baseline_tail_kwh, hw.baseline_tail_credit_kwh) == (2.5, 1.1)
        assert parameters.GasModelConfig().price_p_per_kwh == 6.84

    def test_the_s1_and_s2_savings_are_inside_the_designs_ranges(self):
        cfg = parameters.BoilerStatsConfig()
        assert 0.2 <= cfg.s1_saving_kwh <= 0.35 and 0.33 <= cfg.s2_saving_kwh <= 0.70

    def test_the_config_is_frozen(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            parameters.BoilerStatsConfig().segment_s = 1.0

    def test_a_finer_segment_gives_the_same_gas(self):
        for seg in (5.0, 10.0, 30.0):
            b = Bench(new_stats(segment_s=seg))
            b.burn(10)
            assert b.s.today(b.now).gas_total_kwh == pytest.approx(0.78 * 17.0 * 10 / 60, rel=1e-3)

    def test_helpers(self):
        assert S._plural(1, "cut-out") == "1 cut-out" and S._plural(0, "cut-out") == "0 cut-outs"
        assert S._plural(2.5, "cut-out") == "2.5 cut-outs"
        assert S._pct(0.2) == 20 and S._pct(0.449) == 45
        assert not S._finite(True) and not S._finite(math.nan) and S._finite(1)
        with pytest.raises(ValueError):
            S._num("x")
