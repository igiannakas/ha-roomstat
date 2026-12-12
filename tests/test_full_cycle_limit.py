"""A full cycle that reaches its two-hour limit with the boiler burning
throughout is complete (2.28.9).

12 Dec 2026, the first weekly full cycle: the 06:30 anchor joined the
living room's burn at 06:15 (lit for 25 min), the room called at 100 % all
morning and the boiler burned for 146 min without a cut-out (flow 64-66 °C,
return levelling at 57-59 °C).  The completion rule needs a cut-out, so at
its 120-min Tado timer (08:15) the run ended at "the run cap", the cycle
stayed pending, and the 14:00 run would have repeated it on a cylinder the
owner measured at 61.8 °C at 08:45.  Owner: "a simple - did we hit 2 hours
- is enough".  The guard (``full_cycle_limit_burn_s``, 90 min) keeps a
flame that dropped out (a boiler fault) from counting.

Also here: the one-off repair at start of a cycle a build before 2.28.9
left pending (``repair_full_cycle_at_limit``), and the replays.
"""
from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import Rig
from tests.pure_modules import boiler, hotwater_judge, parameters
from tests.test_boiler_observer import CLIMB, FALL, QUIET, feed_all
from tests.test_hotwater_controller import CFG, UTC, Bench, C, T, on, out
from tests.test_hotwater_entity import aio, hm, lines
from tests.test_hotwater_judge import T0, judge_of, step, view
from tests.test_hotwater_judge import on as j_on
from tests.test_hotwater_judge import out as j_out

J = hotwater_judge
Reason = J.StopReason
LIMIT = CFG.full_cycle_timer_s


def cfg_with(**kw):
    return dataclasses.replace(CFG, **kw)


# ----------------------------------------------------------------------
# The rule on the judge
# ----------------------------------------------------------------------


class TestTheJudgeAtTheLimit:
    def test_the_defaults(self):
        assert CFG.full_cycle_timer_s == 7200.0
        assert CFG.full_cycle_limit_burn_s == 5400.0      # 90 of the 120 min
        assert CFG.run_cap_s < CFG.full_cycle_timer_s     # an ordinary run never reaches it

    def test_burning_throughout_is_a_complete_cycle(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60), [j_on(60)])
        assert step(judge, view(LIMIT - 1)) is None
        assert step(judge, view(LIMIT)) is Reason.FULL_CYCLE_CAP
        assert judge.done_at_limit and judge.limit_burned_s == LIMIT - 60
        summary = judge.summary()
        assert summary.counts_as_reheat and summary.full_cycle
        assert summary.store_estimate_c == J.STORE_C_BY_REASON[Reason.FULL_CYCLE_CAP]
        # Recorded, not used (2.28.10): the pipes at the stop, hot water alone.
        assert (summary.stop_return_c, summary.stop_flow_c, summary.stop_shared) == \
            (50.0, 60.0, False)

    def test_a_joined_burn_counts_only_from_the_switch_on(self):
        judge = judge_of(full_cycle=True, kind="join", skip=True)
        # The room's burn lit 25 min before the switch-on (the 12 Dec case).
        step(judge, view(60, flame_on=-1500))
        assert step(judge, view(LIMIT)) is Reason.FULL_CYCLE_CAP
        assert judge.limit_burned_s == LIMIT
        assert judge.first_burn_s(T0 + LIMIT) == LIMIT + 1500

    def test_a_flame_that_dropped_out_is_not_complete(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60), [j_on(60)])
        step(judge, view(1900, lit=False), [j_out(1860, fast=False, burn_s=1800.0)])
        assert step(judge, view(LIMIT, lit=False)) is Reason.CAP
        assert not judge.done_at_limit and judge.limit_burned_s == 1800.0
        assert judge.summary().counts_as_reheat       # a reheat, as before

    def test_burns_add_up(self):
        def run(second_s):
            judge = judge_of(full_cycle=True)
            step(judge, view(0), [j_on(0)])
            # Ended not by a cut-out (its ending not known): the run goes on.
            step(judge, view(3600, lit=False), [j_out(3600, fast=False, burn_s=3600.0)])
            start = LIMIT - second_s
            step(judge, view(start), [j_on(start, pause_s=start - 3600)])
            return step(judge, view(LIMIT)), judge.limit_burned_s
        assert run(1800.0) == (Reason.FULL_CYCLE_CAP, 5400.0)
        assert run(1740.0) == (Reason.CAP, 5340.0)

    def test_a_burn_counts_to_the_top_of_its_last_fall(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(0), [j_on(0)])
        # Seen 60 s after its peak: the peak is the burn's end.
        step(judge, view(5460, lit=False), [j_out(5460, fast=False, burn_s=5340.0)])
        assert step(judge, view(LIMIT, lit=False)) is Reason.CAP
        assert judge.limit_burned_s == 5340.0

    def test_a_cut_out_before_the_limit_keeps_the_existing_rule(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60), [j_on(60)])
        step(judge, view(1300), [j_out(1300, burn_s=1240.0)])
        step(judge, view(1500), [j_on(1500, pause_s=200.0)])
        assert step(judge, view(1300 + 3600)) is Reason.FULL_CYCLE_CAP
        assert not judge.done_at_limit and judge.limit_burned_s is None

    def test_a_late_first_cut_out_then_the_limit(self):
        # A first cut-out 100 min in: 60 min after it is past the limit, so
        # the limit decides, on the flame (until 2.28.9: pending).
        judge = judge_of(full_cycle=True)
        step(judge, view(0), [j_on(0)])
        step(judge, view(6000), [j_out(6000, burn_s=6000.0)])
        step(judge, view(6300), [j_on(6300, pause_s=300.0)])
        assert step(judge, view(LIMIT)) is Reason.FULL_CYCLE_CAP
        assert judge.done_at_limit and judge.limit_burned_s == 6900.0

    @pytest.mark.parametrize("kind", ["anchor", "buffer"])
    def test_other_runs_at_their_cap_are_unchanged(self, kind):
        judge = judge_of(kind=kind)
        step(judge, view(60), [j_on(60)], only=False)      # a room calls
        assert step(judge, view(CFG.run_cap_s), only=False) is Reason.CAP
        assert judge.limit_burned_s is None and not judge.done_at_limit

    def test_the_rule_off(self):
        judge = judge_of(full_cycle=True, cfg=cfg_with(full_cycle_limit_burn_s=0.0))
        step(judge, view(60), [j_on(60)])
        assert step(judge, view(LIMIT)) is Reason.CAP

    def test_a_stop_by_hand_is_unchanged(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60), [j_on(60)])
        assert judge.finish(Reason.STOPPED_BY_HAND, T0 + LIMIT - 60) is Reason.STOPPED_BY_HAND
        assert not judge.done_at_limit


class TestTheJudgesSave:
    def _mid_burn(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(60), [j_on(60)])
        step(judge, view(3600))
        return judge

    def test_saved_and_restored_mid_cycle(self):
        judge = self._mid_burn()
        data = judge.to_dict()
        assert data["burned_s"] == 0.0 and data["burn_on_ts"] == T0 + 60
        back = J.RunJudge.restore(data, CFG)
        assert back.burned_s(T0 + 3600) == 3540.0
        assert step(back, view(LIMIT)) is Reason.FULL_CYCLE_CAP

    def test_the_outcome_is_saved(self):
        judge = self._mid_burn()
        step(judge, view(LIMIT))
        back = J.RunJudge.restore(judge.to_dict(), CFG)
        assert back.done_at_limit and back.limit_burned_s == LIMIT - 60
        assert back.reason is Reason.FULL_CYCLE_CAP

    def test_a_2_28_8_save_in_its_first_burn(self):
        data = self._mid_burn().to_dict()
        for key in ("burned_s", "burn_on_ts", "limit_burned_s", "done_at_limit"):
            del data[key]
        back = J.RunJudge.restore(data, CFG)
        assert back.burned_s(T0 + 3600) == 3540.0
        assert step(back, view(LIMIT)) is Reason.FULL_CYCLE_CAP

    def test_a_2_28_8_save_after_its_first_burn_counts_that_burn_and_the_rest_from_the_save(self):
        judge = judge_of(full_cycle=True)
        step(judge, view(0), [j_on(0)])
        step(judge, view(3000, lit=False), [j_out(3000, fast=False, burn_s=3000.0)])
        step(judge, view(3300), [j_on(3300, pause_s=300.0)])
        step(judge, view(4000))
        assert judge.burned_s(T0 + 4000) == 3700.0
        data = judge.to_dict()
        for key in ("burned_s", "burn_on_ts", "limit_burned_s", "done_at_limit"):
            del data[key]
        back = J.RunJudge.restore(data, CFG)
        # The second burn from the save's last step (4000), not its flame.
        assert back.burned_s(T0 + 4000) == 3000.0
        assert step(back, view(LIMIT)) is Reason.FULL_CYCLE_CAP
        assert back.limit_burned_s == 3000.0 + LIMIT - 4000

    def test_a_restart_is_a_flame_carrying_on(self):
        back = J.RunJudge.restore(self._mid_burn().to_dict(), CFG)
        step(back, view(4000), [j_on(3990)])            # the new observer lights it again
        assert back.burned_s(T0 + 4000) == 3940.0

    def test_the_clock(self):
        judge = self._mid_burn()
        judge.shift(-100.0)
        assert judge.burned_s(T0 + 3500) == 3540.0
        judge = self._mid_burn()
        judge.clamp_to(T0 + 30)
        assert judge.to_dict()["burn_on_ts"] == T0 + 30


# ----------------------------------------------------------------------
# The controller: 12 Dec 2026 and the bookkeeping
# ----------------------------------------------------------------------

SATURDAY = 12
MORNING_CFG = cfg_with(anchors=("06:30", "14:00", "21:00"), full_cycle_weekday=5)
FLAME = T(SATURDAY, 5, 50)              # the living room's burn, 25 min before the join


def the_morning(cfg=MORNING_CFG, until=T(SATURDAY, 8, 30)):
    """12 Dec 2026 on the bench: the living room calling at 100 % and the
    boiler lit from 05:50 throughout, steady pipes (flow 64.5, return 57.5)."""
    b = Bench(T(SATURDAY, 5, 40), cfg=cfg)
    b.run_to(FLAME)
    b.step(0, events=[on(FLAME)], lit=True, flame_on=FLAME, zones=frozenset({"living"}),
           flow=64.5, ret=57.5)
    while b.now + 60 <= until:
        b.firing = b.now + 60 - FLAME
        b.step(60)
    return b


class TestTheMorningOf12December:
    def test_done_at_the_limit(self):
        b = the_morning()
        assert b.reasons == ["join", "full_cycle_cap"]
        start, stop = b.commands[0][0], b.commands[1][0]
        assert (start, stop) == (T(SATURDAY, 6, 15), T(SATURDAY, 8, 15))
        assert b.lines_with("full cycle started")[0].startswith(
            "Hot water full cycle started (06:30 anchor joined a room burn firing for")
        assert ("Hot water run ends: the full cycle's 120 min are up with the boiler burning "
                "for 120 of them: done, first burn 145.0 min") in b.text()
        assert "Full cycle complete: the store is at about 59 °C" in b.text()
        assert "did not finish" not in b.text()
        ctl = b.c
        assert not ctl.full_cycle_pending
        assert ctl.last_full_cycle_ts == stop and ctl.last_full_cycle_basis == "limit"
        assert ctl.last_reheat.stop_reason is Reason.FULL_CYCLE_CAP
        assert ctl.last_reheat.store_estimate_c == 59.0
        assert ctl.last_run_result == C.RESULT_REHEAT and ctl._last_own_reheat_ts == stop
        summary = b.finished[-1]
        assert summary.kind == "join" and summary.counts_as_reheat
        assert summary.stop_reason is Reason.FULL_CYCLE_CAP

    def test_2_28_8_left_it_pending(self):
        b = the_morning(cfg_with(**{**dataclasses.asdict(MORNING_CFG),
                                    "full_cycle_limit_burn_s": 0.0}))
        assert b.reasons[:2] == ["join", "cap"]
        assert "Hot water run ends: the run cap, first burn 145.0 min" in b.text()
        assert "The full cycle did not finish: the next run of any kind will be it" in b.text()
        assert b.c.full_cycle_pending and b.c.last_full_cycle_ts is None

    def test_the_next_cycle_is_due_a_week_later(self):
        b = the_morning(until=T(SATURDAY, 14, 5))
        assert b.commands[-1][1].timer_s == 4500          # 14:00: an ordinary run
        ctl = b.c
        due = C.full_cycle_due

        def at(day):
            return dt.datetime.fromtimestamp(T(day, 6, 30), UTC)
        assert not due(at(SATURDAY), 0, ctl.last_full_cycle_ts, MORNING_CFG, False)
        assert due(at(19), 0, ctl.last_full_cycle_ts, MORNING_CFG, ctl.full_cycle_pending)

    def test_a_no_flame_at_14_00_reads_satisfied(self):
        # The cylinder at its thermostat after the cycle: the 14:00 run's
        # zone shows the switch-on and the boiler does not fire.
        b = the_morning()
        b.step(60, events=[out(b.now + 60, fast=False, burn_s=b.now + 60 - FLAME)],
               lit=False, flame_on=None, zones=frozenset(), firing=None, flow=45.0, ret=44.0)
        b.run_to(T(SATURDAY, 14, 25))
        assert b.finished[-1].outcome == C.OUTCOME_SATISFIED

    def test_a_flame_dropped_out_leaves_it_pending(self):
        b = Bench(T(SATURDAY, 5, 40), cfg=MORNING_CFG)
        b.run_to(FLAME)
        b.step(0, events=[on(FLAME)], lit=True, flame_on=FLAME, zones=frozenset({"living"}),
               flow=64.5, ret=57.5)
        while b.now + 60 <= T(SATURDAY, 7, 0):
            b.firing = b.now + 60 - FLAME
            b.step(60)
        # The flame goes out at 07:00 and does not come back (a lockout).
        b.step(60, events=[out(b.now + 60, fast=False, burn_s=b.now + 60 - FLAME)],
               lit=False, flame_on=None, firing=None, flow=50.0, ret=48.0)
        b.run_to(T(SATURDAY, 8, 30))
        assert b.reasons[:2] == ["join", "cap"]
        assert ("Hot water run ends: the run cap (the boiler burned only 46 of 120 min, "
                "under the 90 a full cycle needs at its limit)") in b.text()
        assert "The full cycle did not finish" in b.text()
        assert b.c.full_cycle_pending and b.c.last_full_cycle_ts is None

    def test_a_restart_past_the_limit_judges_the_flame_seen(self):
        b = the_morning(until=T(SATURDAY, 7, 30))
        data = b.c.to_dict()
        ctrl = C.HotWaterController.restore(data, MORNING_CFG, UTC, T(SATURDAY, 9, 0))
        notes = ctrl.take_notes()
        # Seen burning 06:15-07:30: 75 min, under the 90: not complete.
        assert ctrl.full_cycle_pending
        assert any("counted as ended at its cap (the run cap (the boiler burned only 75 of"
                   in n for n in notes)

    def test_a_restart_past_the_limit_after_90_minutes_seen(self):
        b = the_morning(until=T(SATURDAY, 8, 0))
        ctrl = C.HotWaterController.restore(b.c.to_dict(), MORNING_CFG, b.tz,
                                            T(SATURDAY, 9, 0))
        notes = ctrl.take_notes()
        assert not ctrl.full_cycle_pending and ctrl.last_full_cycle_basis == "limit"
        assert any("burning for 105 of them: done" in n for n in notes)

    def test_a_restart_mid_cycle_carries_the_flame_on(self):
        b = the_morning(until=T(SATURDAY, 7, 0))
        ctrl = C.HotWaterController.restore(b.c.to_dict(), MORNING_CFG, b.tz, T(SATURDAY, 7, 3))
        b2 = Bench(T(SATURDAY, 7, 3), cfg=MORNING_CFG, controller=ctrl, lit=True,
                   flame_on=FLAME, zones=frozenset({"living"}), flow=64.5, ret=57.5,
                   shown=True)
        b2.step(0, events=[on(T(SATURDAY, 7, 2))])
        b2.run_to(T(SATURDAY, 8, 30))
        assert b2.reasons[-1] == "full_cycle_cap"
        assert not b2.c.full_cycle_pending

    def test_a_stop_by_hand_is_unchanged(self):
        b = the_morning(until=T(SATURDAY, 8, 0))
        decision = b.c.stop_by_hand(b.now)
        b._collect(decision)
        b._answer(decision)
        assert b.reasons[-1] == "stopped_by_hand"
        assert b.c.full_cycle_pending and b.c.last_full_cycle_ts is None


# ----------------------------------------------------------------------
# The one-off repair of a 2.28.8 save
# ----------------------------------------------------------------------


def pending_2_28_8(**over):
    """The controller and the statistics' runs and burns as 2.28.8 left them
    after 12 Dec: the full cycle at its cap, then the 08:16 buffer run."""
    b = the_morning(cfg_with(**{**dataclasses.asdict(MORNING_CFG), "full_cycle_limit_burn_s": 0.0}))
    stopped = b.commands[1][0]
    data = b.c.to_dict()
    run = b.finished[-1].to_dict()
    assert run["stop_reason"] == "cap" and run["stopped_ts"] == stopped
    assert data["full_cycle_pending"] and data["last_own_reheat_ts"] == stopped
    assert data["last_run_result"] == "reheat" and data["last_full_cycle_ts"] is None
    # The buffer run that followed, as the last reheat.
    buffer = J.RunSummary(kind="buffer", started_ts=stopped + 60, stopped_ts=stopped + 720,
                          stop_reason=Reason.CUT_OUT, first_burn_s=300.0,
                          store_estimate_c=54.0, counts_as_reheat=True)
    data["last_reheat"] = buffer.to_dict()
    runs = [run, {**buffer.to_dict(), "saving_kwh": 0.0}]
    burns = [(FLAME, stopped + 40.0), (stopped + 300, stopped + 700)]
    data.update(over.pop("data", {}))
    return data, runs, burns, stopped


def repaired(data, runs, burns, now=T(SATURDAY, 9, 0), cfg=MORNING_CFG):
    ctrl = C.HotWaterController.restore(data, cfg, UTC, now)
    return ctrl, ctrl.repair_full_cycle_at_limit(runs, burns, now)


class TestTheRepairOnLoad:
    def test_this_morning_counts_as_done_once(self):
        data, runs, burns, stopped = pending_2_28_8()
        ctrl, line = repaired(data, runs, burns)
        assert line == ("The full cycle of 08:15 counts as done: it ran its 120 min with the "
                        "boiler burning for 120 of them (2.28.9)")
        assert not ctrl.full_cycle_pending
        assert ctrl.last_full_cycle_ts == stopped and ctrl.last_full_cycle_basis == "limit"
        # Nothing else moves: the last reheat is the buffer run's.
        assert ctrl.last_reheat.kind == "buffer" and ctrl._last_own_reheat_ts == stopped
        assert ctrl.repair_full_cycle_at_limit(runs, burns, T(SATURDAY, 9, 0)) is None
        again = C.HotWaterController.restore(ctrl.to_dict(), MORNING_CFG, ctrl.tz,
                                             T(SATURDAY, 9, 5))
        assert again.repair_full_cycle_at_limit(runs, burns, T(SATURDAY, 9, 5)) is None
        assert again.last_full_cycle_ts == stopped

    def test_the_14_00_run_is_then_ordinary(self):
        data, runs, burns, _ = pending_2_28_8()
        ctrl, _line = repaired(data, runs, burns)
        b = Bench(T(SATURDAY, 9, 0), cfg=MORNING_CFG, controller=ctrl)
        b.run_to(T(SATURDAY, 14, 1))
        assert b.commands[-1][1] == C.Command("timer_on", 4500, "anchor")
        b2_data, runs2, burns2, _ = pending_2_28_8()
        b2 = Bench(T(SATURDAY, 9, 0), cfg=MORNING_CFG,
                   controller=C.HotWaterController.restore(b2_data, MORNING_CFG, b.tz,
                                                           T(SATURDAY, 9, 0)))
        b2.run_to(T(SATURDAY, 14, 1))
        assert b2.commands[-1][1] == C.Command("timer_on", 7200, "anchor")   # unrepaired

    def test_an_ordinary_run_at_its_cap_is_left_alone(self):
        data, runs, burns, stopped = pending_2_28_8()
        runs[0] = {**runs[0], "started_ts": stopped - CFG.run_cap_s}
        assert repaired(data, runs, burns)[1] is None

    def test_a_full_cycle_stopped_by_hand_is_left_alone(self):
        data, runs, burns, _ = pending_2_28_8()
        runs[0] = {**runs[0], "stop_reason": "stopped_by_hand", "counts_as_reheat": False}
        assert repaired(data, runs, burns)[1] is None

    def test_a_first_burn_shorter_than_the_run_is_left_alone(self):
        data, runs, burns, _ = pending_2_28_8()
        runs[0] = {**runs[0], "first_burn_s": 3000.0}
        assert repaired(data, runs, burns)[1] is None

    def test_burns_short_of_the_guard_are_left_alone(self):
        data, runs, burns, stopped = pending_2_28_8()
        assert repaired(data, runs, [(FLAME, stopped - 7200 + 5000)])[1] is None
        assert repaired(data, runs, [])[1] is None

    def test_a_cycle_already_done_is_left_alone(self):
        data, runs, burns, stopped = pending_2_28_8(
            data={"full_cycle_pending": False, "last_full_cycle_ts": None})
        assert repaired(data, runs, burns)[1] is None

    def test_an_older_run_is_left_alone(self):
        data, runs, burns, stopped = pending_2_28_8()
        # A later reheat of ours: the capped run is no longer the last.
        data["last_own_reheat_ts"] = stopped + 3600
        assert repaired(data, runs, burns)[1] is None
        data, runs, burns, stopped = pending_2_28_8()
        assert repaired(data, runs, burns, now=stopped + 8 * 86400)[1] is None

    def test_a_restart_past_the_timer_is_left_alone(self):
        # 2.28.8 ended a run whose timer ran out while Home Assistant was
        # down at the restart's time: longer than the limit plus 5 min.
        data, runs, burns, stopped = pending_2_28_8()
        runs[0] = {**runs[0], "stopped_ts": stopped + 1200, "first_burn_s": 99999.0}
        data["last_own_reheat_ts"] = stopped + 1200
        assert repaired(data, runs, burns, now=stopped + 3600)[1] is None

    def test_another_result_or_a_cycle_dated_inside_the_run_is_left_alone(self):
        data, runs, burns, _ = pending_2_28_8(data={"last_run_result": "satisfied"})
        assert repaired(data, runs, burns)[1] is None
        data, runs, burns, stopped = pending_2_28_8(data={"last_full_cycle_ts": FLAME + 3600})
        assert repaired(data, runs, burns)[1] is None

    @pytest.mark.parametrize("bad", [
        [None, 3, "x"], [{"stopped_ts": "x"}], [{"stopped_ts": float("nan")}]])
    def test_malformed_statistics_never_raise(self, bad):
        data, _runs, burns, _ = pending_2_28_8()
        ctrl, line = repaired(data, bad, burns)
        assert line is None and ctrl.full_cycle_pending
        ctrl2, line2 = repaired(data, _runs, [("a", None), (1, 2, 3)])
        assert line2 is None and ctrl2.full_cycle_pending


# ----------------------------------------------------------------------
# The boiler setting (2.28.9)
# ----------------------------------------------------------------------


class TestTheObserverFollowsTheSetting:
    def test_at_64_it_is_exactly_the_recorded_values(self):
        base = parameters.BoilerObserverConfig()
        assert parameters.observer_config_for(64.0) == base
        assert parameters.observer_config_for(64) == base

    @pytest.mark.parametrize("setting, peak, underway", [(70.0, 73.5, 64.0), (58.0, 61.5, 52.0)])
    def test_the_cut_out_range_moves(self, setting, peak, underway):
        cfg = parameters.observer_config_for(setting)
        assert cfg.cutout_peak_c == peak and cfg.underway_flow_c == underway
        base = parameters.BoilerObserverConfig()
        for name in ("condensing_return_c", "cutout_drop_c", "cutout_gap_c", "cutout_fall_c",
                     "ignite_rate_c_per_min", "decay_offset_c", "off_gap_c"):
            assert getattr(cfg, name) == getattr(base, name)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), None, "64", True])
    def test_a_setting_that_is_not_a_number_keeps_the_defaults(self, bad):
        assert parameters.observer_config_for(bad) == parameters.BoilerObserverConfig()


def burn_and_cut_out(cfg, peak):
    """The observer tests' everyday cycle (a burn climbing to its peak, a
    cut-out's fast fall, the pipes converging), moved so that it peaks at
    ``peak``; the observer's events."""
    shift = peak - CLIMB[-1][1]
    rows = [(t, f + shift, r + shift) for t, f, r in QUIET + CLIMB + FALL]
    obs = boiler.BurnerObserver(cfg)
    return feed_all(obs, rows) + feed_all(obs, [(900 + 20 * i, *rows[-1][1:]) for i in range(10)])


class TestTheCutOutAtAnotherSetting:
    KIND = boiler.BurnerEventKind

    def _outs(self, cfg, peak):
        events = burn_and_cut_out(cfg, peak)
        assert any(e.kind is self.KIND.FLAME_ON for e in events)
        return [e for e in events if e.kind is self.KIND.FLAME_OUT]

    def test_at_64_the_recorded_threshold(self):
        cfg = parameters.observer_config_for(64.0)
        assert self._outs(cfg, 69.0)[0].likely_cut_out
        assert not self._outs(cfg, 67.0)[0].likely_cut_out

    def test_at_70_a_cut_out_at_the_setting_plus_5(self):
        cfg = parameters.observer_config_for(70.0)
        assert self._outs(cfg, 75.0)[0].likely_cut_out

    def test_at_70_the_old_threshold_alone_is_no_cut_out(self):
        # 69 °C is over the old 67.5 but under 70 + 3.5: a boiler set to 70
        # is still modulating there.
        cfg = parameters.observer_config_for(70.0)
        out_events = self._outs(cfg, 69.0)
        assert out_events and not out_events[0].likely_cut_out

    def test_at_58_a_cut_out_at_the_setting_plus_5(self):
        cfg = parameters.observer_config_for(58.0)
        assert self._outs(cfg, 63.0)[0].likely_cut_out
        assert not self._outs(parameters.BoilerObserverConfig(), 63.0)[0].likely_cut_out


class TestTheStopRulesReadTheSetting:
    @pytest.mark.parametrize("setting", [58.0, 70.0])
    def test_s2_at_the_setting(self, setting):
        cfg = cfg_with(flow_setting_c=setting)
        judge = judge_of(cfg=cfg)
        step(judge, view(0, flow=setting - 10, ret=setting - 20), [j_on(0)])
        stop = None
        t = 120.0
        while stop is None and t < 1200:
            stop = step(judge, view(t, flow=setting + 1.0, ret=setting - 6.0))
            t += 10.0
        assert stop is Reason.EFFICIENT
        # Under the setting it is not the efficient point.
        judge = judge_of(cfg=cfg)
        step(judge, view(0, flow=setting - 10, ret=setting - 20), [j_on(0)])
        assert all(step(judge, view(t, flow=setting - 1.0, ret=setting - 6.0)) is None
                   for t in range(120, 1200, 10))

    def test_the_fill_gauge_follows_the_setting(self):
        for setting, ret, pct in ((64.0, 62.0, 100), (64.0, 48.5, 50), (70.0, 51.5, 50)):
            b = Bench(T(8, 6, 50), cfg=cfg_with(flow_setting_c=setting))
            b.run_to(T(8, 7, 0))
            b.burn(60.0, flow=setting, ret=ret)
            assert b.c.fill_gauge_pct(b.view()) == pct


# ----------------------------------------------------------------------
# Through the real manager (tests/hotwater_rig.py)
# ----------------------------------------------------------------------

async def morning_rig(monkeypatch, **cfg_over):
    """12 Dec 2026 on the rig: anchors 06:30/14:00/21:00, the full cycle on
    Saturdays, the living room at 100 % and the boiler lit from 05:50 with
    steady pipes (flow 64.5, return 57.5) reported every 20 s.  ``cfg_over``:
    settings the options do not hold (``full_cycle_limit_burn_s`` 0: 2.28.8)."""
    rig = await Rig.create(monkeypatch, start=T(SATURDAY, 5, 40),
                           options={"hw_anchor_1": "06:30", "hw_full_cycle_weekday": "sat"},
                           pipes=(40.0, 38.0), start_entity=False)
    rig.add_room("living")
    await rig.build()
    if cfg_over:
        cfg = dataclasses.replace(rig.manager.cfg, **cfg_over)
        rig.manager.cfg = cfg
        rig.manager.controller.cfg = cfg
    await rig.advance_to(FLAME - 60)
    await rig.room_heating("living", 100)
    rig.room_mode("living", "heat")
    climb = [(40.0, 38.0), (46.0, 40.0), (52.0, 44.0), (58.0, 49.0), (62.0, 53.0), (64.5, 57.5)]
    for i, (flow, ret) in enumerate(climb):
        await rig.pipes(flow, ret, at=FLAME - 10 + 20 * i)
    return rig


class TestThroughTheManager:
    pytestmark = e2e

    @aio
    async def test_the_morning_is_a_complete_cycle(self, monkeypatch):
        rig = await morning_rig(monkeypatch)
        await rig.burn(T(SATURDAY, 8, 30) - rig.clock.now, flow=64.5, ret=57.5, step=20.0)
        assert [hm(t) for t, *_ in rig.starts()] == ["06:15:00"]
        assert [hm(t) for t, *_ in rig.stops()] == ["08:15:00"]
        text = "\n".join(lines(rig))
        assert "full cycle started (06:30 anchor joined a room burn" in text
        assert ("the full cycle's 120 min are up with the boiler burning for 120 of them: "
                "done") in text
        assert "did not finish" not in text
        ctl = rig.manager.controller
        assert not ctl.full_cycle_pending and ctl.last_full_cycle_basis == "limit"
        assert ctl.last_full_cycle_ts == T(SATURDAY, 8, 15)
        run = rig.manager.stats.runs()[-1]
        assert run["stop_reason"] == "full_cycle_cap" and run["counts_as_reheat"]
        # 2.28.10: the full cycle claims no saving though it started as a
        # join run; the pipes at its stop are recorded (a room shared the
        # burn), the estimate is the table's.
        assert run["full_cycle"] is True and run["done"]
        assert (run["saving_kwh"], run["saving_low_kwh"], run["saving_high_kwh"]) == (0, 0, 0)
        assert run["store_estimate_c"] == 59.0
        assert (run["stop_return_c"], run["stop_flow_c"], run["stop_shared"]) == \
            (57.5, 64.5, True)
        assert rig.manager.stats.day(rig.manager.stats._day_of(T(SATURDAY, 8, 15))) \
            .hw_saving_kwh == 0.0

    @aio
    async def test_a_2_28_8_save_is_repaired_once_at_start(self, monkeypatch):
        rig = await morning_rig(monkeypatch, full_cycle_limit_burn_s=0.0)      # 2.28.8
        await rig.burn(T(SATURDAY, 8, 16) - rig.clock.now, flow=64.5, ret=57.5, step=20.0)
        # The room's burn cuts out after the hand-back, and the room stops.
        await rig.burn(60.0, flow=68.5, ret=60.0, step=20.0)
        await rig.room_heating("living", 0)
        rig.room_mode("living", "coast")
        await rig.burn(600.0, flow=55.0, ret=54.5, step=20.0)
        ctl = rig.manager.controller
        assert ctl.full_cycle_pending and ctl.last_full_cycle_ts is None
        assert any("The full cycle did not finish" in line for line in lines(rig))
        run = [r for r in rig.manager.stats.runs() if r["kind"] == "join"][-1]
        assert run["stop_reason"] == "cap" and run["stopped_ts"] == T(SATURDAY, 8, 15)
        assert run["first_burn_s"] >= run["stopped_ts"] - run["started_ts"]
        assert any(r.start_ts <= run["started_ts"] and r.end_ts >= run["stopped_ts"]
                   for r in rig.manager.stats.records())
        await rig.restart()                              # 2.28.9 starts on that save
        ctl = rig.manager.controller
        assert not ctl.full_cycle_pending and ctl.last_full_cycle_basis == "limit"
        assert ctl.last_full_cycle_ts == T(SATURDAY, 8, 15)
        newest = lines(rig)                              # newest first
        done = [i for i, line in enumerate(newest) if "counts as done" in line]
        assert len(done) == 1
        assert newest[done[0]].endswith("The full cycle of 08:15 counts as done: it ran its "
                                        "120 min with the boiler burning for 120 of them "
                                        "(2.28.9)")
        started = next(i for i, line in enumerate(newest) if "Started: hot water" in line)
        assert done[0] < started                          # the line after the start line
        await rig.restart()                              # once only
        assert len([line for line in lines(rig) if "counts as done" in line]) == 1
        assert not rig.manager.controller.full_cycle_pending


class TestTheSettingThroughTheManager:
    pytestmark = e2e

    @aio
    async def test_at_64_the_observer_is_the_recorded_one(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=T(SATURDAY, 5, 40))
        assert rig.manager.cfg.flow_setting_c == 64.0
        # (Another load of the module: compared field by field.)
        assert (dataclasses.asdict(rig.manager.obs_cfg)
                == dataclasses.asdict(parameters.BoilerObserverConfig()))

    @aio
    async def test_the_option_moves_the_cut_out_range_and_a_reload_reads_it(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=T(SATURDAY, 5, 40),
                               options={"hw_flow_setting_c": 70})
        m = rig.manager
        assert m.cfg.flow_setting_c == 70
        assert (m.obs_cfg.cutout_peak_c, m.obs_cfg.underway_flow_c) == (73.5, 64.0)
        # One observer config for the observer, the controller and the statistics.
        assert m.observer._cfg is m.obs_cfg and m.controller._obs_cfg is m.obs_cfg
        assert m.stats.obs_cfg is m.obs_cfg
        rig.entry.options = {**rig.entry.options, "hw_flow_setting_c": 58}
        await rig.restart()                              # an options change reloads
        assert rig.manager.obs_cfg.cutout_peak_c == 61.5
        assert rig.manager.cfg.flow_setting_c == 58
