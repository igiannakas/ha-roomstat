"""An overlay event too short to compare gets no verdict (2.28.3).

6 Dec 2026, 11:42: hot water joined the living room's call of 2.6 min with
the room 0.01 °C under its target.  As a buffer attempt it was set against
the reference's cut-outs scaled to its call (10 in 83 min: 0.3), so its 0
cut-outs read "Overlay helped" and it counted as a joined heat-up in the
overlay's totals.  A buffer attempt is now compared only when its baseline
expects at least one cut-out in its call (``boiler_stats.comparable``):
with less, a call with none is what the room would have done alone.  The
five events stored by then (``tests/fixtures/overlay_events_2026_12_06.json``)
are re-judged once when the Store is migrated to 1.2.
"""
from __future__ import annotations

import copy
import importlib
import json
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.pure_modules import boiler_stats as S
from tests.pure_modules import parameters
from tests.test_boiler_stats import Bench, Room, new_stats, summary, utc

FIXTURES = Path(__file__).parent / "fixtures"
STATS_CFG = parameters.BoilerStatsConfig()


def stored_events() -> list[dict]:
    return json.loads((FIXTURES / "overlay_events_2026_12_06.json").read_text())["events"]


def load(data: dict) -> S.BoilerStats:
    return S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                    parameters.GasModelConfig(), parameters.HotWaterConfig(), UTC)


NOW = utc(6, 17, 10)


class TestTheRule:
    def test_a_heat_up_is_always_compared(self):
        assert S.comparable("heatup", 0.0, {"cut_outs": 0.0}, STATS_CFG)

    def test_a_buffer_attempt_needs_one_cut_out_expected(self):
        base = {"cut_outs": 1.0}
        assert S.comparable("buffer", 600.0, base, STATS_CFG)
        assert not S.comparable("buffer", 600.0, {"cut_outs": 0.9}, STATS_CFG)
        assert S.MIN_EXPECTED_CUT_OUTS == 1.0

    def test_and_two_minutes_of_call(self):
        assert not S.comparable("buffer", 119.0, {"cut_outs": 5.0}, STATS_CFG)
        assert S.comparable("buffer", 120.0, {"cut_outs": 5.0}, STATS_CFG)

    def test_a_baseline_that_says_nothing_is_not_compared(self):
        for base in ({}, {"cut_outs": None}, {"cut_outs": float("nan")}, "junk"):
            assert not S.comparable("buffer", 600.0, base, STATS_CFG)

    def test_with_the_reference_a_call_needs_about_8_minutes(self):
        """The reference baseline's 10 cut-outs in 83 min, scaled and shown
        to 0.1 (as the event keeps it): 1.0 from 474 s of call."""
        def expected(call_s):
            return round(10 * call_s / S.REFERENCE_CALL_S, 1)

        assert expected(473.0) == 0.9 and expected(474.0) == 1.0
        assert not S.comparable("buffer", 473.0, {"cut_outs": expected(473.0)}, STATS_CFG)
        assert S.comparable("buffer", 474.0, {"cut_outs": expected(474.0)}, STATS_CFG)


class TestNewEvents:
    def attempt(self, minutes: float) -> S.BoilerStats:
        stats = new_stats()
        b = Bench(stats, utc(10, 9, 0))
        Room(b, "Living room").mode("hold", room_c=19.99, target_c=20.0)
        b.sample(0.0, calling={"Living room"})
        start = b.now
        b.run(60.0)
        b.burn(minutes - 1.0, hw=True, ended_by="call")
        stats.on_run_summary(summary("buffer", start, b.now - 100.0, "room_call_ended"))
        b.run(300.0)
        return stats

    def test_a_short_buffer_attempt_is_too_short_to_judge(self):
        stats = self.attempt(4.0)
        (e,) = stats.events()
        assert not e.judged
        assert e.baseline["cut_outs"] < 1.0
        assert e.verdict == f"Too short to judge: 0 cut-outs in {e.call_s / 60:.0f} min of call, " \
                            f"{e.baseline['cut_outs']:g} expected"
        (line,) = stats.take_lines()
        assert line.startswith("Living room buffer attempt: too short to judge: 0 cut-outs in ")
        assert "were expected without hot water, so fewer could not show" in line
        assert line.endswith("not counted in the overlay's totals")
        assert stats.overlay_tally(b_now(stats))["events"] == 0

    def test_a_long_one_is_judged_as_before(self):
        stats = self.attempt(14.0)
        (e,) = stats.events()
        assert e.judged and e.baseline["cut_outs"] >= 1.0
        assert e.verdict.startswith("Overlay helped: 0 cut-outs vs ")
        assert stats.overlay_tally(b_now(stats))["events"] == 1

    def test_a_heat_up_keeps_its_verdict(self):
        stats = new_stats()
        Room(Bench(stats, utc(10, 6, 0))).heat_up(3, hot_water=True, cond_ret=45.0)
        (e,) = stats.events()
        assert e.judged and e.verdict.startswith("Overlay helped: 3 cut-outs vs 10")

    def test_the_flag_is_saved(self):
        stats = self.attempt(4.0)
        data = json.loads(json.dumps(stats.to_store()))
        assert data["events"][0]["judged"] is False
        assert load(data).events()[0].judged is False


def b_now(stats: S.BoilerStats) -> float:
    return max(e.end_ts for e in stats.events()) + 3600.0


class TestTheStoredEventsOf6Dec:
    def test_2_28_2_counted_two_joined_heat_ups(self):
        """As stored, an unmigrated save reads its verdicts: both overlaid
        events are in the tally."""
        stats = load({"events": stored_events()})
        assert stats.overlay_tally(NOW)["events"] == 2

    def test_the_migration_takes_11_42_out_and_keeps_6_00(self):
        data = S.migrate_store(1, 1, {"events": stored_events()})
        events = data["events"]
        buffer = events[3]
        assert buffer["kind"] == "buffer" and buffer["judged"] is False
        assert buffer["verdict"] == "Too short to judge: 0 cut-outs in 3 min of call, 0.3 expected"
        for before, after in zip(stored_events(), events, strict=True):
            if after is not buffer:
                assert after["judged"] is True
                assert after["verdict"] == before["verdict"]
        assert events[0]["verdict"] == "Overlay helped: 3 cut-outs vs 10, condensing 33 % vs 20 %"
        stats = load(data)
        tally = stats.overlay_tally(NOW)
        assert tally["events"] == 1
        assert tally["cut_outs_avoided"] == 7.0 and tally["starts_avoided"] == 7.0
        week = stats.overlay_tally(NOW, since=NOW - 7 * 86400.0)
        assert week["events"] == 1

    def test_what_the_migration_takes_off_the_totals(self):
        before = load({"events": stored_events()}).overlay_tally(NOW)
        after = load(S.migrate_store(1, 1, {"events": stored_events()})).overlay_tally(NOW)
        assert before["cut_outs_avoided"] - after["cut_outs_avoided"] == pytest.approx(0.3)
        assert before["starts_avoided"] - after["starts_avoided"] == pytest.approx(-0.7)

    def test_the_migration_runs_once(self):
        once = S.migrate_store(1, 1, {"events": stored_events()})
        assert S.migrate_store(1, 1, copy.deepcopy(once)) == once
        assert S.migrate_store(1, 2, copy.deepcopy(once)) == once

    def test_a_1_0_save_is_migrated_both_steps(self):
        data = S.migrate_store(1, 0, {"days": {}, "runs": [], "events": stored_events()})
        assert [e["judged"] for e in data["events"]] == [True, True, True, False, True]

    def test_a_save_with_no_such_event_is_unchanged_but_for_the_flag(self):
        events = [e for e in stored_events() if e["kind"] != "buffer"]
        data = S.migrate_store(1, 1, {"events": copy.deepcopy(events)})
        assert [{k: v for k, v in e.items() if k != "judged"} for e in data["events"]] == events
        assert all(e["judged"] for e in data["events"])

    def test_a_save_without_events_is_left_alone(self):
        assert S.migrate_store(1, 1, {"days": {}}) == {"days": {}}

    def test_an_event_that_cannot_be_read_is_passed_through(self):
        junk = [5, {"kind": "buffer"}, {"kind": "buffer", "call_s": "x", "baseline": {},
                                        "cut_outs": 0, "verdict": "v"}]
        assert S.migrate_store(1, 1, {"events": copy.deepcopy(junk)})["events"] == junk

    def test_a_too_short_verdict_already_stored_stays(self):
        event = {**stored_events()[3], "call_s": 60.0,
                 "verdict": "Too short to judge: 0 cut-outs in 1 min of call"}
        (out,) = S.migrate_store(1, 1, {"events": [event]})["events"]
        assert out["judged"] is False and out["verdict"] == event["verdict"]

    def test_a_newer_minor_save_is_passed_through(self):
        """A downgrade is not supported, but must not crash: 2.28.2 runs its
        own migrate function on a 1.2 save (Home Assistant calls it on any
        other minor version) and reads the events by name."""
        data = S.migrate_store(1, 1, {"events": stored_events()})
        assert S.migrate_store(1, 3, copy.deepcopy(data)) == data
        assert len(load(data).events()) == 5


class TestTheSensors:
    """Every sensor that counts overlay events reads the tally."""

    @pytest.fixture
    def sensors(self):
        import tests.ha_harness  # noqa: F401  (the stub Home Assistant)

        return importlib.import_module("roomstat_e2e.hotwater_sensors")

    def manager(self, migrated: bool):
        data = {"events": stored_events()}
        if migrated:
            data = S.migrate_store(1, 1, data)
        return SimpleNamespace(stats=load(data))

    def describe(self, sensors, key):
        return next(d for d in sensors.DESCRIPTIONS if d.key == key)

    def test_the_tallies_and_their_attributes(self, sensors):
        old, new = self.manager(False), self.manager(True)
        for key, before, after in (("overlay_cut_outs_avoided", 7.3, 7.0),
                                   ("overlay_starts_avoided", 6.3, 7.0)):
            d = self.describe(sensors, key)
            assert d.value_fn(old, NOW) == pytest.approx(before)
            assert d.value_fn(new, NOW) == pytest.approx(after)
        attrs = self.describe(sensors, "overlay_cut_outs_avoided").attrs_fn(new, NOW)
        assert attrs["events"] == 1 and attrs["week_events"] == 1
        kwh = self.describe(sensors, "overlay_kwh_saved")
        assert kwh.value_fn(new, NOW) == new.stats.overlay_tally(NOW)["kwh"]

    def test_the_last_events_show_the_new_verdict(self, sensors):
        attrs = self.describe(sensors, "overlay_last").attrs_fn(self.manager(True), NOW)
        verdicts = [e["verdict"] for e in attrs["events"]]
        assert "Too short to judge: 0 cut-outs in 3 min of call, 0.3 expected" in verdicts


class TestAReal2282Store:
    """The migration on a payload shaped as ``BoilerStats.to_store`` writes
    it (review B5): a day, burn records, the open burn, runs, the meter, the
    call log and the five stored events, JSON round-tripped, with the keys
    2.28.3 added (``judged``, ``out_ts``) taken out as 2.28.2 wrote it."""

    def store_2282(self) -> dict:
        stats = new_stats()
        b = Bench(stats, utc(6, 11, 0))
        b.sample(0.0, calling={"Living Room Thermostat"})
        b.burn(5.0, ended_by="call")
        b.run(300.0)
        stats.on_run_summary(summary("anchor", utc(6, 11, 0), b.now, "efficient"))
        stats._events = [S.OverlayEvent.from_dict(e) for e in stored_events()]
        data = json.loads(json.dumps(stats.to_store()))
        for e in data["events"]:
            e.pop("judged")
        for r in data["records"]:
            r.pop("out_ts")
        return data

    def test_it_migrates_and_loads(self):
        data = self.store_2282()
        assert set(data) >= {"records", "open", "days", "events", "live", "runs", "meter",
                             "calls"}
        before = load(copy.deepcopy(data))
        assert before.overlay_tally(NOW)["events"] == 2
        migrated = S.migrate_store(1, 1, copy.deepcopy(data))
        stats = load(migrated)
        assert stats.take_lines() == []
        verdicts = [e.verdict for e in stats.events()]
        assert verdicts[3] == "Too short to judge: 0 cut-outs in 3 min of call, 0.3 expected"
        assert [e.judged for e in stats.events()] == [True, True, True, False, True]
        assert stats.overlay_tally(NOW)["events"] == 1
        assert len(stats.records()) == len(before.records()) >= 1
        assert all(r.out_ts is None for r in stats.records())
        assert stats.day("2026-12-06").starts == before.day("2026-12-06").starts

    def test_a_save_of_the_migrated_statistics_migrates_to_itself(self):
        stats = load(S.migrate_store(1, 1, self.store_2282()))
        again = json.loads(json.dumps(stats.to_store()))
        assert S.migrate_store(1, 2, copy.deepcopy(again)) == again
