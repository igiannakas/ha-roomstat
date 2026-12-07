"""Overlay verdicts against a baseline that fits the event (2.28.3, 2.28.5).

2.28.3: a buffer attempt whose baseline expected under one cut-out in its
call was "Too short to judge" (6 Dec 2026, 11:42: 0 cut-outs in 2.6 min of
call against 0.3 read "Overlay helped").

2.28.5 (the money analysis of 7 Dec 2026, ``preempt_analysis.md`` A4): a
heat-up was set against the 5 Dec reference's whole-heat-up figures (10
cut-outs in 83 min) whatever its length, so a 24-min Boost read "1 cut-out
vs 10 alone" and the tally claimed 33 cut-outs and 1.99 kWh over two days
where about 11-17 and 0.2-1 kWh were real.  Now every overlaid event is
compared from the moment hot water came on, against the reference profile
(a first burn of 29 min, then a cut-out every 6 min) over the call it had
from then; helped needs one whole cut-out fewer; condensing is shown, never
judged; a buffer attempt goes to the room that called longest; a buffer
attempt inside an overlaid heat-up of its room is counted once.  The 14
events stored by 7 Dec 19:40 (``tests/fixtures/overlay_store_2026_12_06_07.json``,
a 2.28.4-shaped Store) are judged again once by the migration to 1.3.
"""
from __future__ import annotations

import copy
import importlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.pure_modules import boiler_stats as S
from tests.pure_modules import parameters
from tests.test_boiler_stats import Bench, Room, new_stats, summary, utc

FIXTURES = Path(__file__).parent / "fixtures"
STATS_CFG = parameters.BoilerStatsConfig()
L, SB, M = "Living Room Thermostat", "Second Bedroom Thermostat", "Master Bedroom Thermostat"


def stored_events() -> list[dict]:
    """The five events 2.28.2 had stored by 6 Dec 17:10."""
    return json.loads((FIXTURES / "overlay_events_2026_12_06.json").read_text())["events"]


def store_2284() -> dict:
    """The 2.28.4 Store of 6-7 Dec (minor 2), as 2.28.4's ``to_store`` wrote it."""
    return json.loads((FIXTURES / "overlay_store_2026_12_06_07.json").read_text())["store"]


def load(data: dict) -> S.BoilerStats:
    return S.BoilerStats.from_store(data, parameters.BoilerObserverConfig(),
                                    parameters.GasModelConfig(), parameters.HotWaterConfig(), UTC)


def pruned(data: dict, cutoff: float | None) -> dict:
    """The call log as 48 h of pruning would leave it at a restart:
    nothing before ``cutoff`` but the state then (None: no log at all)."""
    data = copy.deepcopy(data)
    if cutoff is None:
        data["calls"] = []
        return data
    older = [c for c in data["calls"] if c[0] < cutoff]
    keep = [c for c in data["calls"] if c[0] >= cutoff]
    if older:
        keep.insert(0, [cutoff, older[-1][1], older[-1][2]])
    data["calls"] = keep
    return data


NOW = utc(7, 19, 40)


def hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%d %H:%M")


# ----------------------------------------------------------------------
# The rule
# ----------------------------------------------------------------------


class TestTheRule:
    def test_one_cut_out_expected_as_shown(self):
        assert S.MIN_EXPECTED_CUT_OUTS == 1.0
        assert S.comparable(600.0, {"cut_outs": 1.0}, STATS_CFG)
        assert S.comparable(600.0, {"cut_outs": 0.96}, STATS_CFG)       # shown as 1.0
        assert not S.comparable(600.0, {"cut_outs": 0.94}, STATS_CFG)   # shown as 0.9

    def test_and_two_minutes_of_call(self):
        assert not S.comparable(119.0, {"cut_outs": 5.0}, STATS_CFG)
        assert S.comparable(120.0, {"cut_outs": 5.0}, STATS_CFG)

    def test_a_baseline_that_says_nothing_is_not_compared(self):
        for base in ({}, {"cut_outs": None}, {"cut_outs": float("nan")}, "junk"):
            assert not S.comparable(600.0, base, STATS_CFG)

    def test_a_cycling_room_needs_343_s_of_call_with_the_reference(self):
        p = S.REFERENCE_PROFILE

        def expected(call_s):
            return round(p.cut_outs_by(p.first_burn_s + call_s) - p.cut_outs_by(p.first_burn_s), 1)

        assert expected(342.0) == 0.9 and expected(343.0) == 1.0
        assert not S.comparable(342.0, {"cut_outs": expected(342.0)}, STATS_CFG)
        assert S.comparable(343.0, {"cut_outs": expected(343.0)}, STATS_CFG)

    def test_a_room_in_its_first_burn_expects_nothing_for_29_min(self):
        p = S.REFERENCE_PROFILE
        assert p.cut_outs_by(29 * 60 - 1) == 0.0 and p.cut_outs_by(29 * 60) == 1.0


class TestTheWords:
    """A verdict never reads "0 min of call" or "0 expected" (7 Dec 2026,
    00:13: "Too short to judge: 0 cut-outs in 0 min of call, 0 expected")."""

    @pytest.mark.parametrize("cut_outs,call_s,expected,room,text", [
        (0, 0.0, 0.0, "Master", "Too short to judge: the room did not call while hot water "
                                "was on"),
        (0, 0.0, 0.0, "", "Too short to judge: no room called while hot water was on"),
        (0, 30.0, 0.1, "Master", "Too short to judge: the room's call ended within a minute"),
        (0, 400.0, 0.0, "Master", "Too short to judge: 0 cut-outs in 7 min of call, too short "
                                  "for a cut-out without hot water"),
        (1, 300.0, 0.8, "Master", "Too short to judge: 1 cut-out in 5 min of call, under one "
                                  "cut-out expected without hot water (0.8)"),
        (0, 70.0, 0.04, "Master", "Too short to judge: 0 cut-outs in 1 min of call, too short "
                                  "for a cut-out without hot water"),
    ])
    def test_too_short_in_plain_words(self, cut_outs, call_s, expected, room, text):
        assert S.too_short_text(cut_outs, call_s, expected, room) == text

    def test_no_stored_verdict_reads_zero_minutes_or_zero_expected(self):
        for cutoff in (utc(6, 5, 50), utc(6, 12, 0), None):
            stats = load(S.migrate_store(1, 2, pruned(store_2284(), cutoff)))
            for e in stats.events():
                assert not re.search(r"(?<![\d.])0 (min of call|expected|were expected)",
                                     e.verdict), e.verdict


# ----------------------------------------------------------------------
# New events
# ----------------------------------------------------------------------


def b_now(stats: S.BoilerStats) -> float:
    return max(e.end_ts for e in stats.events()) + 3600.0


class TestNewBufferAttempts:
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
        assert not e.judged and e.baseline["cut_outs"] < 0.95
        assert e.verdict == (f"Too short to judge: 0 cut-outs in {e.call_s / 60:.0f} min of call, "
                             f"under one cut-out expected without hot water "
                             f"({e.baseline['cut_outs']:.1f})")
        (line,) = stats.take_lines()
        assert line.startswith("Living room buffer attempt: too short to judge: 0 cut-outs in ")
        assert line.endswith("so fewer could not show; not counted in the overlay's totals")
        assert stats.overlay_tally(b_now(stats))["events"] == 0

    def test_a_long_one_is_judged(self):
        stats = self.attempt(14.0)
        (e,) = stats.events()
        assert e.judged and e.baseline["cut_outs"] >= 1.0
        assert e.verdict.startswith("Overlay helped: 0 cut-outs vs ")
        assert stats.overlay_tally(b_now(stats))["events"] == 1

    def test_the_flags_and_the_comparison_are_saved(self):
        stats = self.attempt(4.0)
        data = json.loads(json.dumps(stats.to_store()))
        assert data["events"][0]["judged"] is False
        again = load(data).events()[0]
        assert again.judged is False and again.compared == stats.events()[0].compared


class TestAttribution:
    """A buffer attempt belongs to the room that called longest while it ran."""

    def run(self, calls, minutes=14.0):
        stats = new_stats()
        b = Bench(stats, utc(10, 0, 0))
        start = b.now
        for seconds, calling in calls:
            b.sample(0.0, calling=calling, hw=True)
            b.run(seconds)
        stats.on_run_summary(summary("buffer", start, b.now, "room_call_ended"))
        b.sample(0.0, calling=set(), hw=False)
        b.run(300.0)
        return stats.events()[0]

    def test_the_7_dec_00_13_case(self):
        """The master bedroom's valve shut a second after the switch-on; the
        second bedroom called 23:59-00:06 and kept the run on."""
        e = self.run([(1.0, {M}), (195.0, set()), (404.0, {SB}), (287.0, set())])
        assert e.room == SB
        assert e.call_s == pytest.approx(404.0)
        assert e.baseline["cycling"] is False                  # it began to call later
        assert e.verdict == ("Too short to judge: 0 cut-outs in 7 min of call, too short for "
                             "a cut-out without hot water")

    def test_a_tie_goes_to_the_room_calling_at_the_start(self):
        e = self.run([(300.0, {"Study"}), (300.0, {"Living room"})])
        assert e.room == "Study"

    def test_the_busiest_room_whatever_the_start(self):
        assert S.busiest_room([(0.0, ("a",), True), (10.0, ("b",), True), (600.0, (), True)],
                              0.0, 700.0, "x") == "b"
        assert S.busiest_room([(0.0, (), True)], 0.0, 700.0, "x") == "x"
        assert S.busiest_room([], 0.0, 700.0, "") == ""


# ----------------------------------------------------------------------
# The Store of 6-7 Dec 2026
# ----------------------------------------------------------------------


# (start, room, kind, 2.28.5 verdict) for each stored event, the call log
# reaching back to them all (a restart within 48 h of 6 Dec 05:50).
VERDICTS_FULL_LOG = [
    ("06 06:00", L, "heatup", "Overlay helped: 2 cut-outs vs 7.5 expected; condensing 33 %, "
                              "higher than 20 % (not judged)"),
    ("06 09:33", SB, "heatup", "Alone: 0 cut-outs (the call ended within a minute)"),
    ("06 11:15", L, "heatup", "Alone: 0 cut-outs (none expected in 1 min of call)"),
    ("06 11:42", L, "buffer", "Too short to judge: 0 cut-outs in 3 min of call, under one "
                              "cut-out expected without hot water (0.4)"),
    ("06 14:51", L, "heatup", "Alone: 0 cut-outs (none expected in 14 min of call)"),
    ("06 18:53", SB, "buffer", "Overlay helped: 0 cut-outs vs 1.0 expected; condensing 100 %, "
                               "higher than 20 % (not judged)"),
    ("06 18:35", SB, "heatup", "Overlay helped: 0 cut-outs vs 1.0 expected; condensing 78 %, "
                               "higher than 20 % (not judged)"),
    ("06 22:52", L, "heatup", "Alone: 0 cut-outs (none expected in 8 min of call)"),
    ("06 23:56", SB, "buffer", "Too short to judge: 0 cut-outs in 7 min of call, too short for "
                               "a cut-out without hot water"),
    ("07 07:59", L, "buffer", "No better: 1 cut-out vs 1.1 expected; condensing 0 %, lower "
                              "than 20 % (not judged)"),
    ("07 06:00", L, "heatup", "Overlay helped: 1 cut-out vs 8.8 expected; condensing 17 %, "
                              "lower than 20 % (not judged)"),
    ("07 09:43", L, "buffer", "Overlay helped: 0 cut-outs vs 1.1 expected; condensing 100 %, "
                              "higher than 20 % (not judged)"),
    ("07 09:19", L, "heatup", "Overlay helped: 0 cut-outs vs 1.1 expected; condensing 66 %, "
                              "higher than 20 % (not judged)"),
    ("07 14:54", L, "heatup", "Alone: 0 cut-outs (none expected in 21 min of call)"),
]


class TestTheStoredEventsOf6And7Dec:
    def migrated(self, cutoff=utc(6, 5, 50)) -> S.BoilerStats:
        return load(S.migrate_store(1, 2, pruned(store_2284(), cutoff)))

    def test_the_2_28_4_verdicts_as_stored(self):
        events = store_2284()["events"]
        assert len(events) == 14
        helped = [e for e in events if e["verdict"].startswith("Overlay helped")]
        assert [e["baseline"]["cut_outs"] - e["cut_outs"] for e in helped] == [7, 9, 8, 9]

    def test_each_event_judged_again(self):
        stats = self.migrated()
        got = [(hm(e.start_ts), e.room, e.kind, e.verdict) for e in stats.events()]
        assert got == VERDICTS_FULL_LOG

    def test_the_tally_drops_to_the_honest_figure(self):
        """2.28.4 showed 33 cut-outs, 34 starts and 1.99 kWh avoided (4
        events); the analysis put the real figures at about 11-17 cut-outs,
        12-17 starts and 0.2-1 kWh."""
        tally = self.migrated().overlay_tally(NOW)
        assert tally["events"] == 5
        assert tally["cut_outs_avoided"] == pytest.approx(15.5)
        assert tally["starts_avoided"] == pytest.approx(14.8)
        assert (tally["kwh_low"], tally["kwh"], tally["kwh_high"]) == \
            pytest.approx((0.0, 0.74, 1.48))
        assert 11 <= tally["cut_outs_avoided"] <= 17 and 12 <= tally["starts_avoided"] <= 17
        assert 0.2 <= tally["kwh"] <= 1.0

    def test_what_each_counted_event_contributes(self):
        counted = S.counted_events(self.migrated().events())
        got = [(hm(e.start_ts), e.kind, round(e.baseline["cut_outs"] - e.compared_cut_outs, 1))
               for e in counted]
        assert got == [("06 06:00", "heatup", 5.5), ("06 18:35", "heatup", 1.0),
                       ("07 07:59", "buffer", 0.1), ("07 06:00", "heatup", 7.8),
                       ("07 09:19", "heatup", 1.1)]

    def test_the_buffer_attempts_inside_heat_ups_are_counted_with_them(self):
        stats = self.migrated()
        judged_buffers = [e for e in stats.events() if e.kind == "buffer" and e.judged]
        counted = S.counted_events(stats.events())
        assert [hm(e.start_ts) for e in judged_buffers] == ["06 18:53", "07 07:59", "07 09:43"]
        assert [hm(e.start_ts) for e in counted if e.kind == "buffer"] == ["07 07:59"]

    def test_the_heat_ups_are_compared_from_hot_water_on(self):
        events = {hm(e.start_ts): e for e in self.migrated().events() if e.kind == "heatup"}
        six = events["06 06:00"]
        assert six.compared["from_ts"] == pytest.approx(utc(6, 6, 27, 59))
        assert six.compared["cut_outs"] == 2 and six.compared["burns"] == 3
        assert six.compared["call_s"] / 60 == pytest.approx(45.1, abs=0.1)
        assert six.baseline["cycling"] is True and six.baseline["cut_outs"] == 7.5
        boost = events["06 18:35"]
        assert boost.compared["call_s"] / 60 == pytest.approx(6.2, abs=0.05)
        assert boost.compared["cut_outs"] == 0 and boost.cut_outs == 1   # the room's own first

    def test_the_23_56_attempt_goes_to_the_second_bedroom(self):
        e = next(e for e in self.migrated().events() if hm(e.start_ts) == "06 23:56")
        assert e.room == SB and e.call_s == pytest.approx(404.0, abs=1.0)
        assert not e.judged

    @pytest.mark.parametrize("cutoff,starts", [(utc(6, 12, 0), 14.7), (None, 14.6)])
    def test_an_older_call_log_gives_the_same_verdicts(self, cutoff, starts):
        """Events older than the call log (kept 48 h) are judged with the
        call taken as all the time before hot water came on, the rest of the
        call after it (or a buffer attempt's call from then).  Only the
        23:56 attempt cannot be moved to the second bedroom without the log."""
        stats = self.migrated(cutoff)
        got = [(hm(e.start_ts), e.room, e.kind, e.verdict) for e in stats.events()]
        want = list(VERDICTS_FULL_LOG)
        if cutoff is None:
            want[8] = ("06 23:56", M, "buffer",
                       "Too short to judge: the room did not call while hot water was on")
            want[13] = ("07 14:54", L, "heatup",
                        "Alone: 0 cut-outs (none expected in 20 min of call)")
        assert got == want
        tally = stats.overlay_tally(NOW)
        assert tally["cut_outs_avoided"] == pytest.approx(15.5)
        assert tally["starts_avoided"] == pytest.approx(starts)

    def test_an_event_whose_burns_are_gone_keeps_its_own_figures(self):
        """7 Dec 14:54: the live statistics held two burns (a restart counted
        the burn under way twice), the replayed records one; and with no
        records at all every event falls back to its own figures."""
        data = store_2284()
        data["records"] = []
        stats = load(S.migrate_store(1, 2, data))
        six = stats.events()[0]
        assert six.compared["from_ts"] == six.start_ts
        assert six.compared["cut_outs"] == 3 and six.compared["burns"] == 4
        # 72.9 min of call from the start: 1 + 9 x 43.9 / 54 cut-outs.
        assert six.baseline["cut_outs"] == pytest.approx(8.3)
        assert six.verdict.startswith("Overlay helped: 3 cut-outs vs 8.3 expected")

    def test_the_savings_are_based_again(self):
        """2.28.4 booked 4.7 kWh on 6 Dec and 2.8 by 19:25 on 7 Dec: 1.4 a
        window run, 0.5 more for 06:27's efficient stop.  Now 0.83 (0.33-
        1.33) a window run."""
        before = load(store_2284())
        assert before.day("2026-12-06").hw_saving_kwh == pytest.approx(4.7)
        stats = self.migrated()
        six, seven = stats.day("2026-12-06"), stats.day("2026-12-07")
        assert (six.hw_saving_low_kwh, six.hw_saving_kwh, six.hw_saving_high_kwh) == \
            pytest.approx((0.99, 2.49, 3.99))
        assert (seven.hw_saving_low_kwh, seven.hw_saving_kwh, seven.hw_saving_high_kwh) == \
            pytest.approx((0.66, 1.66, 2.66))
        week = stats.week(NOW)
        assert week.hw_saving_kwh == pytest.approx(4.15)
        runs = stats.runs()
        assert [r["saving_kwh"] for r in runs] == pytest.approx(
            [0.83, 0, 0.83, 0, 0.83, 0, 0.83, 0, 0, 0.83])

    def test_the_migration_runs_once(self):
        once = S.migrate_store(1, 2, store_2284())
        stats = load(copy.deepcopy(once))
        saved = json.loads(json.dumps(stats.to_store()))
        assert S.SAVING_FROM_RUNS_KEY not in saved
        assert S.migrate_store(1, 3, copy.deepcopy(saved)) == saved
        again = load(saved)
        assert [e.verdict for e in again.events()] == [e.verdict for e in stats.events()]
        assert again.day("2026-12-06").hw_saving_kwh == pytest.approx(2.49)

    def test_the_input_is_not_changed(self):
        data = store_2284()
        S.migrate_store(1, 2, data)
        assert data == store_2284()

    def test_a_downgrade_can_still_read_a_1_3_save(self):
        """2.28.4 passes a newer minor version through and reads events,
        runs and days by name: every key it reads is still there, with the
        types it reads."""
        saved = json.loads(json.dumps(load(S.migrate_store(1, 2, store_2284())).to_store()))
        for e in saved["events"]:
            for key in ("room", "kind", "start_ts", "end_ts", "overlaid", "burns", "cut_outs",
                        "longest_burn_s", "mean_burn_s", "call_s", "no_flame_s",
                        "condensing_share", "gas_kwh", "baseline", "verdict", "judged"):
                assert key in e
            for key in ("cut_outs", "burns", "condensing_share"):
                assert isinstance(e["baseline"][key], (int, float))
        for day in saved["days"].values():
            assert {"starts", "cut_outs", "saving_kwh", "burn_s", "gas"} <= set(day)
        for run in saved["runs"]:
            assert {"kind", "started_ts", "stopped_ts", "saving_kwh", "done"} <= set(run)


class TestThe2282Store:
    """The five events of 6 Dec 17:10 in a 1.1 or 1.0 save."""

    def test_a_1_1_save_is_judged_under_the_2_28_5_rules(self):
        data = S.migrate_store(1, 1, {"events": stored_events()})
        verdicts = [e["verdict"] for e in data["events"]]
        # No records: every event is set against the profile with its own
        # figures from its start.
        assert verdicts[0].startswith("Overlay helped: 3 cut-outs vs 8.3 expected")
        assert verdicts[3].startswith("Too short to judge: 0 cut-outs in 3 min of call")
        assert [e["judged"] for e in data["events"]] == [True, False, False, False, False]

    def test_a_1_0_save_is_migrated_all_steps(self):
        data = S.migrate_store(1, 0, {"days": {}, "runs": [], "events": stored_events()})
        assert [e["judged"] for e in data["events"]] == [True, False, False, False, False]

    def test_a_save_without_events_is_left_alone_but_for_the_runs(self):
        assert S.migrate_store(1, 2, {"days": {}}) == {"days": {}}

    def test_an_event_that_cannot_be_read_is_passed_through(self):
        junk = [5, {"kind": "buffer"}, {"kind": "buffer", "call_s": "x", "baseline": {},
                                        "cut_outs": 0, "verdict": "v"}]
        assert S.migrate_store(1, 2, {"events": copy.deepcopy(junk)})["events"] == junk

    def test_odd_records_and_calls_do_not_stop_it(self):
        data = {"events": stored_events(), "records": [5, {"start_ts": "x"}], "calls": [7, [1]]}
        out = S.migrate_store(1, 2, data)
        assert len(out["events"]) == 5

    def test_a_newer_minor_save_is_passed_through(self):
        data = S.migrate_store(1, 2, store_2284())
        assert S.migrate_store(1, 4, copy.deepcopy(data)) == data


# ----------------------------------------------------------------------
# The sensors
# ----------------------------------------------------------------------


class TestTheSensors:
    """Every sensor that counts overlay events reads the tally; the gas
    saving carries its range."""

    @pytest.fixture
    def sensors(self):
        import tests.ha_harness  # noqa: F401  (the stub Home Assistant)

        return importlib.import_module("roomstat_e2e.hotwater_sensors")

    def manager(self):
        stats = load(S.migrate_store(1, 2, store_2284()))
        return SimpleNamespace(stats=stats, gas_cfg=parameters.GasModelConfig())

    def describe(self, sensors, key):
        return next(d for d in sensors.DESCRIPTIONS if d.key == key)

    def test_the_tallies_and_their_attributes(self, sensors):
        m = self.manager()
        for key, value in (("overlay_cut_outs_avoided", 15.5), ("overlay_starts_avoided", 14.8),
                           ("overlay_kwh_saved", 0.74)):
            assert self.describe(sensors, key).value_fn(m, NOW) == pytest.approx(value)
        attrs = self.describe(sensors, "overlay_cut_outs_avoided").attrs_fn(m, NOW)
        assert attrs["events"] == 5 and attrs["week_events"] == 5
        kwh = self.describe(sensors, "overlay_kwh_saved").attrs_fn(m, NOW)
        assert kwh == {"kwh_low": 0.0, "kwh_high": 1.48, "estimate": True}

    def test_the_last_events_show_what_was_compared(self, sensors):
        attrs = self.describe(sensors, "overlay_last").attrs_fn(self.manager(), NOW)
        assert attrs["verdict"] == "Alone: 0 cut-outs (none expected in 21 min of call)"
        joined = next(e for e in attrs["events"] if e["start"] == "2026-12-07T06:00:00+00:00")
        assert joined["compared_from"] == "2026-12-07T06:22:32+00:00"
        # The pair the dashboard draws is the pair the verdict compared.
        assert joined["cut_outs"] == 1 and joined["baseline_cut_outs"] == 8.8
        assert joined["burns"] == 1 and joined["baseline_burns"] == 9.8
        assert joined["event_cut_outs"] == 2 and joined["event_burns"] == 2
        assert joined["judged"] is True and joined["counted"] is True
        by_start = {e["start"]: e for e in attrs["events"]}
        buffer = by_start["2026-12-07T09:43:55+00:00"]
        assert buffer["judged"] is True and buffer["counted"] is False   # with 09:19
        assert by_start["2026-12-07T09:19:49+00:00"]["counted"] is True
        assert attrs["counted"] is False                                 # 14:54, alone

    def test_the_gas_saving_is_an_estimate_with_its_range(self, sensors):
        m = self.manager()
        m.stats.today = lambda now, live=True: m.stats.day("2026-12-07")
        d = self.describe(sensors, "gas_saving_today")
        attrs = d.attrs_fn(m, NOW)
        assert attrs["estimate"] is True and "estimate" in attrs["basis"]
        assert (attrs["kwh_low"], attrs["kwh_high"]) == (0.66, 2.66)
        assert (attrs["week_kwh_low"], attrs["week_kwh"], attrs["week_kwh_high"]) == \
            (1.65, 4.15, 6.65)
        assert attrs["pounds"] == round(1.66 * 0.0684, 2)


# ----------------------------------------------------------------------
# The full cycle (review of 2.28.5, MINOR 1)
# ----------------------------------------------------------------------


def full_cycle_store() -> dict:
    """The 6-7 Dec Store with 7 Dec's 14:00 anchor a weekly full cycle that
    2.28.4 booked 1.4 less a 3.0-kWh tail (-1.6), its day so too."""
    data = store_2284()
    run = data["runs"][-1]
    run.update({"kind": "full_cycle", "stop_reason": "full_cycle_done", "saving_kwh": -1.6})
    data["days"]["2026-12-07"]["saving_kwh"] = 1.4 - 1.6
    return data


class TestTheFullCycle:
    def test_a_full_cycle_day_claims_only_its_window_runs(self):
        stats = load(S.migrate_store(1, 2, full_cycle_store()))
        seven = stats.day("2026-12-07")
        assert (seven.hw_saving_low_kwh, seven.hw_saving_kwh, seven.hw_saving_high_kwh) == \
            pytest.approx((0.33, 0.83, 1.33))                      # the 06:22 early run
        assert stats.runs()[-1]["saving_kwh"] == 0.0

    def test_a_week_with_one_is_never_less_for_it(self):
        stats = load(S.migrate_store(1, 2, full_cycle_store()))
        week = stats.week(NOW)
        assert week.hw_saving_kwh == pytest.approx(2.49 + 0.83)
        assert min(week.hw_saving_low_kwh, week.hw_saving_kwh, week.hw_saving_high_kwh) >= 0

    def test_a_negative_day_saved_by_2_28_4_reads_0(self):
        """A day none of whose runs is kept keeps its figure, floored at 0."""
        data = full_cycle_store()
        data["runs"] = []
        stats = load(S.migrate_store(1, 2, data))
        assert stats.day("2026-12-07").hw_saving_kwh == 0.0
        assert stats.week(NOW).hw_saving_kwh == pytest.approx(4.7)

    def test_no_run_can_be_negative(self):
        for kind in ("anchor", "early", "join", "full_cycle", "buffer", "manual", "timed"):
            for reason in ("cut_out", "efficient", "full_cycle_done", "no_flame"):
                for reheat in (True, False):
                    assert min(S.run_saving(kind, reason, reheat, STATS_CFG)) >= 0.0

    def test_the_sensor_never_reads_a_negative_amount(self):
        import tests.ha_harness  # noqa: F401  (the stub Home Assistant)

        sensors = importlib.import_module("roomstat_e2e.hotwater_sensors")
        data = full_cycle_store()
        data["runs"] = []
        stats = load(S.migrate_store(1, 2, data))
        stats.today = lambda now, live=True: stats.day("2026-12-07")
        m = SimpleNamespace(stats=stats, gas_cfg=parameters.GasModelConfig())
        d = next(d for d in sensors.DESCRIPTIONS if d.key == "gas_saving_today")
        assert d.value_fn(m, NOW) == 0.0
        attrs = d.attrs_fn(m, NOW)
        assert min(attrs["pounds"], attrs["kwh_low"], attrs["kwh_high"]) == 0.0


# ----------------------------------------------------------------------
# A migration that cannot fail (review of 2.28.5, MINOR 2)
# ----------------------------------------------------------------------


VALUES = [None, "x", -1, 0, 1e18, float("nan"), float("inf"), float("-inf"), [], {}, True,
          [1, 2], [[1, ["a"], True]], -5e9]


def corrupt(data: dict, rng) -> dict:
    """One to three random corruptions of events, records, calls, runs and
    days (the reviewer's fuzz, with days added)."""
    data = copy.deepcopy(data)
    for _ in range(rng.randint(1, 3)):
        section = rng.choice(["events", "records", "calls", "runs", "days"])
        if section == "days":
            day = data["days"][rng.choice(sorted(data["days"]))]
            day[rng.choice(sorted(day))] = rng.choice(VALUES)
            continue
        items = data[section]
        j = rng.randrange(len(items))
        item = items[j]
        if isinstance(item, dict) and item:
            key = rng.choice(sorted(item))
            if isinstance(item[key], dict) and item[key] and rng.random() < 0.5:
                item[key][rng.choice(sorted(item[key]))] = rng.choice(VALUES)
            elif rng.random() < 0.2:
                del item[key]
            else:
                item[key] = rng.choice(VALUES)
        else:
            items[j] = rng.choice(VALUES)
    return data


class TestAMigrationThatCannotFail:
    def test_a_corrupted_store_migrates_and_keeps_what_it_holds(self):
        import random

        rng = random.Random(1)
        base = store_2284()
        base["meter"] = {"readings": [[utc(6, 8, 57), 27536.4], [utc(7, 19, 20), 27542.17]],
                         "intervals": [{"from_ts": utc(6, 8, 57), "to_ts": utc(7, 19, 20),
                                        "from_m3": 27536.4, "to_m3": 27542.17,
                                        "measured_kwh": 64.5, "model_kwh": 70.0,
                                        "ratio": 0.92, "counts": True, "coverage": 0.99,
                                        "kwh_per_day": 45.0}],
                         "bins": [[1, 0.1]], "covered": [[0.0, 10.0]]}
        for _ in range(3000):
            data = corrupt(base, rng)
            out = S.migrate_store(1, 2, copy.deepcopy(data))
            assert out["meter"] == data["meter"] and out["calls"] == data["calls"]
            assert out["records"] == data["records"]
            for key, day in data["days"].items():
                assert {k: v for k, v in out["days"][key].items()} == day
            assert len(out["events"]) == len(data["events"])
            assert len(out["runs"]) == len(data["runs"])
            load(out)                                       # and it loads

    def test_one_bad_event_leaves_the_others_judged(self):
        data = store_2284()
        bad = data["events"][5]                             # 6 Dec 18:53
        bad["burns"] = float("inf")
        out = S.migrate_store(1, 2, data)
        assert out["events"][5] == bad                      # kept as saved
        others = [e for i, e in enumerate(out["events"]) if i != 5]
        assert all("compared" in e for e in others)
        verdicts = [e["verdict"] for e in others]
        assert verdicts == [v for i, (_, _, _, v) in enumerate(VERDICTS_FULL_LOG) if i != 5]
        stats = load(out)
        assert len(stats.events()) == 13                    # the loader drops it alone
        assert stats.take_lines() == ["Boiler statistics: 1 of the saved events could not be "
                                      "read and was dropped"]

    def test_an_event_that_cannot_be_judged_is_kept(self, monkeypatch):
        data = store_2284()

        def boom(event, *args):
            if event.kind == "buffer":
                raise ZeroDivisionError
            return real(event, *args)

        real = S._rejudge
        monkeypatch.setattr(S, "_rejudge", boom)
        out = S.migrate_store(1, 2, data)
        for before, after in zip(store_2284()["events"], out["events"], strict=True):
            if before["kind"] == "buffer":
                assert after == before
            else:
                assert "compared" in after

    def test_a_run_that_cannot_be_rebased_keeps_its_value(self):
        data = store_2284()
        del data["runs"][0]["kind"]
        data["runs"][2]["saving_kwh"] = float("inf")
        out = S.migrate_store(1, 2, copy.deepcopy(data))
        assert out["runs"][0] == data["runs"][0]             # kept as saved
        assert out["runs"][2] == data["runs"][2]
        assert out["runs"][4]["saving_kwh"] == 0.83          # the others re-based
