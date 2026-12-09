"""Stop a hot water run by hand (2.28.7), HA-free: the controller.

The owner, 9 Dec 2026, during the 21:00 run: "Is there a way to terminate
the hot water early? No button I can see" ... "Add me a button on the hot
water card".  ``HotWaterController.stop_by_hand`` ends the run of ours that
is on, of any kind, by the ordinary hand-back (``auto``; never a Tado OFF),
or closes it with nothing sent when none of its switch-ons went out.

What a stop books (``STOPPED_BY_HAND``): not a reheat (no store estimate, no
``last_reheat``), so the skip rule, the gap and the 12-hour check do not
count it and the next anchor runs at its own time; an anchor that came due
while the run was on is served by it; a full cycle stays pending; no early,
join, buffer or arrival run for ``hand_stop_hold_s``; the satisfied memory
untouched.  Refused, with a reason, when nothing of Roomstat's is on.

The manager, the button, the service and the card are in
``tests/test_hotwater_stop_entity.py`` and ``tests/test_card_status.py``.
"""
from __future__ import annotations

import dataclasses
import json

import pytest

from tests.pure_modules import boiler, hotwater_controller, hotwater_judge
from tests.test_hotwater_buffer_after_reheat import after_reheat
from tests.test_hotwater_controller import (
    CFG,
    UTC,
    Bench,
    T,
    a_run,
    reheat_summary,
    restored,
)

C = hotwater_controller
Phase = C.Phase
Kind = C.RunKind
Reason = hotwater_judge.StopReason
KIND = boiler.BurnerEventKind
HOLD = CFG.hand_stop_hold_s


def press(b: Bench, seconds: float = 0.0, *, held=None) -> C.Decision:
    """The owner presses Stop ``seconds`` from now (answers as the bench does)."""
    b.now += seconds
    decision = b.c.stop_by_hand(b.now, tado_held_off=held)
    b._collect(decision)
    b.decision = decision
    b._answer(decision)
    return decision


def step_with(b: Bench, seconds: float = 60.0, **extra) -> C.Decision:
    """A step with inputs the bench does not set (``tado_unavailable``,
    ``tado_held_off`` ...)."""
    b.now += seconds
    decision = b.c.step(dataclasses.replace(b.inputs(), **extra))
    b._collect(decision)
    b.decision = decision
    b._answer(decision)
    return decision


def stopped(b: Bench):
    (summary,) = [s for s in b.finished if s.stop_reason is Reason.STOPPED_BY_HAND]
    return summary


# ----------------------------------------------------------------------
# An anchor run stopped mid-burn
# ----------------------------------------------------------------------


class TestAnAnchorRunStoppedMidBurn:
    def stop_at_0710(self):
        b = a_run(Bench(T(8, 5, 0)))
        b.run_to(T(8, 7, 10), lit=True)
        assert b.c.can_stop and b.c.phase is Phase.HEATING
        press(b)
        return b

    def test_the_zone_is_handed_back_with_auto(self):
        b = self.stop_at_0710()
        assert b.reasons == ["anchor", "stopped_by_hand"]
        assert b.actions == ["timer_on", "auto"]
        assert b.commands[-1] == (T(8, 7, 10), C.Command("auto", None, "stopped_by_hand"))
        assert b.c.run is None and b.c._run is None and b.c._stop is None
        assert not b.c.can_stop
        # The verify of any hand-back: taken once the zone shows no heat.
        assert b.c._verify is not None and b.c._verify.action == "auto"

    def test_the_line_says_what_happened_and_what_comes_next(self):
        b = self.stop_at_0710()
        (line,) = b.lines_with("stopped by hand")
        assert line == ("Hot water run (07:00 anchor) stopped by hand after 10 min: handing it "
                        "back to Tado; not counted as a reheat; no early, join, buffer or "
                        "arrival run until 07:40; the next scheduled run: 14:00; no hot water "
                        "run before 14:00: press Now if you need one")
        assert "Hot water is off (auto)" in b.text()

    def test_it_is_not_a_reheat(self):
        b = self.stop_at_0710()
        summary = stopped(b)
        assert summary.kind == "anchor" and summary.started_ts == T(8, 7, 0)
        assert summary.stopped_ts == T(8, 7, 10)
        assert summary.counts_as_reheat is False
        assert summary.first_burn_s == pytest.approx(540.0)
        assert b.c.last_reheat is None
        assert b.c.store_estimate_c(b.now) is None
        assert "Hot water run not counted as a reheat" not in b.text()

    def test_no_run_starts_by_itself_until_the_hold_ends_and_the_next_anchor_runs(self):
        b = self.stop_at_0710()
        living = frozenset({"living"})
        b.step(60, lit=False, shown=False)
        # A room's cut-out minutes later, a new heat-up episode: no buffer
        # attempt while the hold lasts.
        b.cut_out(240, zones=living, episodes={"living": 1})
        b.run_to(T(8, 7, 39), zones=living)
        b.cut_out(0, episodes={"living": 2})
        assert b.reasons == ["anchor", "stopped_by_hand"]
        # After it, the next one may start.
        b.run_to(T(8, 7, 40))
        b.cut_out(30, episodes={"living": 3})
        assert b.reasons[-1] == "buffer"
        # ... and the 14:00 anchor is not skipped: no reheat was booked.
        b.run_to(T(8, 8, 30), zones=frozenset(), shown=False)
        b.run_to(T(8, 14, 1), zones=frozenset())
        assert b.reasons[-1] == "anchor"
        assert T(8, 14, 0) <= b.commands[-1][0] < T(8, 14, 1)

    def test_the_hold_is_saved(self):
        b = self.stop_at_0710()
        assert b.c.hand_stop_until == T(8, 7, 40)
        assert b.c.to_dict()["hand_stop_until"] == T(8, 7, 40)


# ----------------------------------------------------------------------
# Every state a run can be in when Stop is pressed
# ----------------------------------------------------------------------


class TestStopInEveryState:
    def test_waiting_for_the_flame_the_switch_on_shown(self):
        b = a_run(Bench(T(8, 5, 0)), to_flame=False)
        b.run_to(T(8, 7, 8))
        assert b.c.phase is Phase.CALLING
        press(b)
        assert b.actions == ["timer_on", "auto"]
        summary = stopped(b)
        assert summary.first_burn_s is None and not summary.counts_as_reheat
        # The no-flame retry never comes.
        b.run_to(T(8, 7, 40), shown=False)
        assert b.actions == ["timer_on", "auto"]

    def test_in_the_no_flame_wait_after_the_retry(self):
        b = a_run(Bench(T(8, 5, 0)), to_flame=False)
        b.run_to(T(8, 7, 11))           # no flame in 10 min: the zone shows it, waits 10 more
        assert "waiting 10 min more for a flame" in b.text() and b.reasons == ["anchor"]
        press(b, 120)
        assert b.reasons == ["anchor", "stopped_by_hand"]
        assert stopped(b).outcome is None          # not judged as a run with no flame
        assert not b.c.no_flame
        b.run_to(T(8, 8, 0), shown=False)
        assert len(b.commands) == 2

    def test_a_switch_on_the_zone_has_not_shown(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.run_to(T(8, 7, 2))
        assert b.actions == ["timer_on"] and not b.c._run.confirmed
        press(b)
        assert b.actions == ["timer_on", "auto"]
        b.run_to(T(8, 7, 30))                      # no verify re-send of the switch-on
        assert b.actions == ["timer_on", "auto"]

    def test_a_switch_on_whose_answer_is_unknown(self):
        b = Bench(T(8, 6, 50), answer_shows=False, answers=[("unknown", "no answer within 60 s")])
        b.run_to(T(8, 7, 1))
        assert b.c._run.live and not b.c._run.any_ok
        press(b, 30)
        assert b.actions == ["timer_on", "auto"]

    def test_a_switch_on_that_could_not_be_sent_nothing_is_handed_back(self):
        b = Bench(T(8, 6, 50), answers=[(False, "water_heater.x is unavailable")])
        b.run_to(T(8, 7, 0))
        run = b.c._run
        assert not run.live and run.attempts == 1 and run.next_try_ts is not None
        press(b, 20)
        assert b.actions == ["timer_on"]           # nothing went out: no auto
        assert "none of its switch-ons reached Tado, so nothing is handed back" in b.text()
        assert b.c._run is None and b.c._stop is None
        summary = stopped(b)
        assert not summary.counts_as_reheat
        # No retry of the switch-on, now or on the slow pace, until the hold
        # is over and the next anchor.
        b.run_to(T(8, 9, 0))
        assert b.actions == ["timer_on"]
        # A stop is not a failed run.
        assert b.c.consecutive_failed_runs == 0 and "runs_failing" not in b.c.warnings

    def test_an_owed_run_tado_did_not_take(self):
        b = Bench(T(8, 6, 50), answer_shows=False, answers=[("unknown", "timed out")] * 3)
        b.run_to(T(8, 7, 0))
        step_with(b, 60, tado_unavailable=True)          # proved not landed: tried again
        assert "Tado did not take it (the zone is unavailable" in b.text()
        run = b.c._run
        assert run.unlanded == 1 and b.actions == ["timer_on", "timer_on"]
        press(b, 10)
        # An owed run's switch-ons were each sent: one may be on the zone.
        assert b.actions[-1] == "auto" and b.reasons[-1] == "stopped_by_hand"
        for _ in range(120):
            step_with(b, 60, tado_unavailable=True)
        assert b.actions.count("timer_on") == 2
        # Tado's not taking a switch-on is still the commands' problem.
        assert b.c.switch_on_not_taken

    def test_a_buffer_run_still_being_judged(self):
        b = after_reheat()
        b.cut_out(30)
        assert b.reasons == ["buffer"] and b.c.phase is Phase.BUFFER_TRIAL
        b.burn(60, ret=60.0)
        run = b.c._run
        assert run.buffer_outcome is None                 # still judged
        press(b, 60)
        assert b.reasons == ["buffer", "stopped_by_hand"]
        assert b.c.buffer_attempts_today[-1][1] == "stopped"
        assert run.buffer_outcome == "stopped"
        summary = stopped(b)
        assert summary.kind == "buffer" and not summary.counts_as_reheat
        # Its bookkeeping as any buffer run's end: the spacing, the store
        # estimate a lower bound once it saw a flame; no lockout of its own.
        assert b.c._last_buffer_end_ts == b.now
        assert b.c.store_estimate_is_minimum is True
        assert b.c.buffer_lockout_until is None
        # The reheat before it still stands.
        assert b.c.last_reheat.stop_reason is Reason.EFFICIENT

    def test_a_buffer_run_with_no_flame_yet(self):
        b = after_reheat()
        b.cut_out(30)
        press(b, 30)
        assert b.reasons == ["buffer", "stopped_by_hand"]
        assert b.c.store_estimate_is_minimum is False

    def test_a_buffer_run_after_it_helped(self):
        from tests.test_hotwater_buffer_after_reheat import helped_buffer_run

        b = helped_buffer_run()
        press(b, 60)
        assert b.reasons == ["buffer", "stopped_by_hand"]
        assert b.c.buffer_attempts_today[-1][1] == "success"      # its verdict stands

    def test_a_full_cycle_past_its_first_cut_out_stays_pending(self):
        b = Bench(T(8, 9, 0))
        decision = b.c.request(Kind.FULL_CYCLE, b.now, full_cycle=True)
        b._collect(decision)
        b._answer(decision)
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(1800)
        b.burn(240)
        assert b.c.phase is Phase.FULL_CYCLE
        press(b, 300)
        assert b.reasons == ["full_cycle", "stopped_by_hand"]
        assert b.c.full_cycle_pending is True
        assert b.c.last_full_cycle_ts is None
        # Not "the next run of any kind": a Now run or a buffer run is not
        # the cycle; the next scheduled run is (2.28.7 review, MINOR-2).
        assert "the next run of any kind" not in b.text()
        (line,) = b.lines_with("stopped by hand")
        assert line.startswith("Hot water full cycle (full_cycle run requested) stopped by hand")
        assert line.endswith("; the next scheduled run: 14:00; the full cycle stays pending: "
                             "the 14:00 run will be it")
        # Not a reheat, though it passed a cut-out: the 14:00 anchor runs, as
        # the full cycle (2 h timer).
        b.run_to(T(8, 14, 0), lit=False, shown=False)
        assert b.commands[-1] == (T(8, 14, 0), C.Command("timer_on", 7200, "anchor"))

    def test_a_timed_run(self):
        b = Bench(T(8, 6, 40), stale=True)
        b.run_to(T(8, 7, 0))
        assert b.reasons == ["timed"] and b.c._run.kind is Kind.TIMED
        press(b, 600)
        assert b.reasons == ["timed", "stopped_by_hand"]
        assert stopped(b).kind == "timed"

    def test_the_vacations_return_run(self):
        b = Bench(T(8, 9, 0), vacation=True, home=False)
        b.step(60)
        b.step(60, home=True)
        assert b.reasons == ["vacation", "vacation_return"] and b.c.vacation_over
        press(b, 600)
        assert b.reasons == ["vacation", "vacation_return", "stopped_by_hand"]
        # The vacation is over all the same; the full cycle is still owed.
        assert b.c.vacation_over and b.c.full_cycle_pending
        b.step(60, vacation=False)
        assert b.c.phase is Phase.IDLE and len(b.commands) == 3

    def test_a_button_run_then_now_again_is_not_held_off(self):
        b = Bench(T(8, 9, 0))
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        press(b, 120)
        decision = b.c.request(Kind.MANUAL, b.now + 60)
        assert decision.command == C.Command("timer_on", 4500, "manual")


# ----------------------------------------------------------------------
# The anchors around a stop
# ----------------------------------------------------------------------


class TestTheAnchors:
    def test_an_anchor_that_came_due_during_the_run_is_served_by_it(self):
        b = Bench(T(8, 6, 40))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        b.burn(60)
        b.run_to(T(8, 7, 5))
        assert b.reasons == ["manual"]
        press(b)
        assert "07:00 run at 07:00 not started: it came due during the run stopped by hand" \
            in b.text()
        # No late start of the 07:00 anchor seconds after the press.
        b.run_to(T(8, 7, 40), shown=False)
        assert b.reasons == ["manual", "stopped_by_hand"]
        assert b.c.next_run_ts == T(8, 14, 0)

    def test_a_stop_in_the_early_window_holds_off_early_and_join_starts(self):
        b = Bench(T(8, 5, 50))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        press(b, 600)                                   # 06:01, the hold to 06:31
        living = frozenset({"living"})
        b.cut_out(600, zones=living, episodes={"living": 1})          # 06:11
        b.step(60, lit=True, flame_on=b.now, zones=living, firing=900.0)
        assert b.reasons == ["manual", "stopped_by_hand"]
        b.run_to(T(8, 6, 30), zones=living, lit=False)
        assert b.reasons == ["manual", "stopped_by_hand"]
        # After the hold the 07:00 anchor may start early at a room's cut-out.
        b.cut_out(120, zones=living, episodes={"living": 2})         # 06:32
        assert b.reasons[-1] == "early"

    def test_a_stop_just_before_an_anchor_leaves_it_at_its_time(self):
        """The anchor after the press runs at its own time: the stopped run
        booked no heat, and the next anchor is what makes sure there is hot
        water."""
        b = Bench(T(8, 6, 40))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        press(b, 17 * 60)                               # 06:58
        (line,) = b.lines_with("stopped by hand")
        assert line.endswith("the next scheduled run: 07:00")
        b.run_to(T(8, 7, 0), shown=False)
        assert b.reasons == ["manual", "stopped_by_hand", "anchor"]
        assert b.commands[-1][0] == T(8, 7, 0)

    def test_an_anchor_run_never_restarts_its_own_anchor(self):
        b = a_run(Bench(T(8, 5, 0)))
        press(b, 60)
        b.run_to(T(8, 13, 59), lit=False, shown=False)
        assert b.reasons == ["anchor", "stopped_by_hand"]

    def test_an_arrival_run_waits_for_the_hold(self):
        b = a_run(Bench(T(8, 5, 0), home=False))
        press(b, 300)                                   # 07:06, the hold to 07:36
        b.step(60, lit=False, shown=False, arrival=T(8, 7, 30))
        b.run_to(T(8, 7, 35))
        assert b.reasons == ["anchor", "stopped_by_hand"]
        b.run_to(T(8, 7, 37))
        assert b.reasons[-1] == "arrival"


# ----------------------------------------------------------------------
# The hand-back's outcome
# ----------------------------------------------------------------------


class TestTheHandBack:
    def test_an_unknown_outcome_is_verified_and_sent_again_over_heat_shown_throughout(self):
        b = a_run(Bench(T(8, 5, 0)))
        b.answers = [("unknown", "no answer within 60 s")]
        b.answer_shows = False                        # the zone keeps showing heat
        b.shown = True
        press(b, 300)
        assert b.actions == ["timer_on", "auto"]
        assert "Hot water auto: no answer within 60 s; it may have landed" in b.text()
        b.run_to(b.now + CFG.verify_s, shown=True)
        assert b.reasons[-1] == "verify_resend"
        # No switch-on ever again for that run.
        assert b.actions.count("timer_on") == 1

    def test_an_unknown_outcome_taken_once_the_zone_shows_no_heat(self):
        b = a_run(Bench(T(8, 5, 0)))
        b.answers = [("unknown", "no answer within 60 s")]
        press(b, 300)
        b.run_to(b.now + 900, shown=False)
        assert b.actions == ["timer_on", "auto"]
        assert not b.c.stop_unconfirmed

    def test_a_hand_back_that_cannot_be_sent_is_retried_every_30_s(self):
        b = a_run(Bench(T(8, 5, 0)))
        b.answers = [(False, "unavailable"), (False, "unavailable")]
        press(b, 300)
        assert b.actions == ["timer_on", "auto"] and b.c._stop is not None
        assert not b.c.can_stop
        b.step(30)
        assert b.actions == ["timer_on", "auto", "auto"]
        b.step(30)
        assert b.actions == ["timer_on", "auto", "auto", "auto"] and b.c._stop is None
        assert stopped(b).stop_reason is Reason.STOPPED_BY_HAND


# ----------------------------------------------------------------------
# Refusals: nothing of Roomstat's to stop
# ----------------------------------------------------------------------


def refused(b: Bench, *, held=None) -> str:
    before = (len(b.commands), b.c.to_dict())
    decision = press(b, held=held)
    assert decision.command is None and decision.refused
    assert decision.lines[-1] == f"Hot water run not stopped: {decision.refused}"
    after = b.c.to_dict()
    assert len(b.commands) == before[0]
    # Nothing changes but the clock's own bookkeeping.
    assert {k: v for k, v in after.items() if k != "saved_ts"} == \
        {k: v for k, v in before[1].items() if k != "saved_ts"}
    return decision.refused


class TestRefusals:
    def test_idle(self):
        b = Bench(T(8, 9, 0))
        b.step(60)
        assert refused(b) == "no hot water run of Roomstat's is on"
        assert b.c.hand_stop_until is None

    def test_a_hand_back_already_on_its_way(self):
        b = a_run(Bench(T(8, 5, 0)))
        b.auto_answer = False
        press(b, 60)
        assert b.c._stop is not None
        decision = b.c.stop_by_hand(b.now)
        assert decision.refused == "hot water is already being handed back to Tado"

    def test_heat_someone_else_started(self):
        b = Bench(T(8, 9, 0))
        b.step(60, shown=True)
        assert b.c._run.observe_only and not b.c.can_stop
        why = refused(b)
        assert why == ("the hot water on now was not started by Roomstat (the Tado app or an "
                       "automation): end it in the Tado app")

    def test_a_manual_heat_from_outside_too(self):
        b = Bench(T(8, 9, 0))
        b.step(60, shown=True, manual=True)
        assert "end it in the Tado app" in refused(b)

    def test_off_in_the_tado_app_with_a_run_waiting(self):
        b = Bench(T(8, 6, 50))
        step_with(b, 600, tado_held_off=True, tado_overlay_on=True)
        assert b.c._run is not None and b.c.phase is Phase.TADO_OFF and not b.c.can_stop
        why = refused(b, held=True)
        assert why.startswith("hot water is switched off in the Tado app, so nothing of "
                              "Roomstat's is on (its run waiting for that off starts when it "
                              "ends, until ")

    def test_off_in_the_tado_app_with_nothing_on(self):
        b = Bench(T(8, 9, 0))
        step_with(b, 60, tado_held_off=True, tado_overlay_on=True)
        assert refused(b, held=True) == ("hot water is switched off in the Tado app: no run "
                                         "of Roomstat's is on")

    def test_off_in_the_app_read_at_the_press(self):
        b = a_run(Bench(T(8, 5, 0)))
        # The step has not seen it yet; the zone read at the press has.
        assert refused(b, held=True).startswith("hot water is switched off in the Tado app")

    def test_switched_off_and_on_vacation(self):
        b = Bench(T(8, 9, 0))
        b.step(60, mode="off")
        assert refused(b) == "hot water is switched off, Tado has it: no run of Roomstat's is on"
        b = Bench(T(8, 9, 0))
        b.step(60, vacation=True)
        assert refused(b) == "vacation is on: no run of Roomstat's is on"

    def test_a_command_still_out(self):
        b = Bench(T(8, 6, 59), auto_answer=False)
        b.step(60)
        assert b.c._inflight is not None and b.c.can_stop
        decision = b.c.stop_by_hand(b.now)
        assert decision.refused == "a command to Tado is still on its way: try again in a minute"
        b.answer(ok=True)
        b.auto_answer = True
        press(b, 30)
        assert b.reasons == ["anchor", "stopped_by_hand"]


# ----------------------------------------------------------------------
# What a stop leaves alone
# ----------------------------------------------------------------------


class TestWhatAStopLeavesAlone:
    def test_the_satisfied_memory_and_the_no_flame_warning(self):
        ctrl = restored({"last_full_cycle_ts": T(8, 0, 30), "last_own_reheat_ts": T(8, 0, 30),
                         "last_reheat": reheat_summary(T(8, 0, 30), Reason.FULL_CYCLE_DONE,
                                                       "anchor").to_dict(),
                         "last_run_result": "reheat", "no_flame": True}, now=T(8, 6, 50))
        b = Bench(T(8, 6, 50), controller=ctrl)
        b.run_to(T(8, 7, 0))
        press(b, 120)
        assert b.c.last_run_result == "reheat" and b.c.no_flame is True
        assert b.c._last_own_reheat_ts == T(8, 0, 30)
        assert b.c.last_reheat.stopped_ts == T(8, 0, 30)

    def test_failed_runs_count_reset_only_by_a_flame(self):
        ctrl = restored({"consecutive_failed_runs": 2}, now=T(8, 6, 50))
        b = Bench(T(8, 6, 50), controller=ctrl)
        b.run_to(T(8, 7, 0))
        press(b, 120)
        assert b.c.consecutive_failed_runs == 2
        b.run_to(T(8, 14, 0), shown=False)
        b.burn(60)
        press(b, 120)
        assert b.c.consecutive_failed_runs == 0

    def test_the_12_hour_check_counts_from_the_reheat_before(self):
        ctrl = restored({"last_reheat": reheat_summary(T(7, 21, 30)).to_dict(),
                         "active_since": T(7, 20, 0)}, now=T(8, 6, 50))
        b = Bench(T(8, 6, 50), controller=ctrl)
        b.run_to(T(8, 7, 0))
        b.burn(60)
        press(b, 1200)
        assert b.c._no_reheat(T(8, 9, 29)) is False
        assert b.c._no_reheat(T(8, 9, 31)) is True


# ----------------------------------------------------------------------
# can_stop, the clock, restarts and saves
# ----------------------------------------------------------------------


class TestCanStop:
    def test_only_while_a_run_of_ours_is_on(self):
        b = Bench(T(8, 6, 50))
        b.step(60)
        assert not b.c.can_stop
        b.run_to(T(8, 7, 0))
        assert b.c.can_stop                              # calling
        b.burn(60)
        assert b.c.can_stop                              # heating
        b.auto_answer = False
        press(b, 60)
        assert not b.c.can_stop                          # being handed back
        b.answer(ok=True)
        assert not b.c.can_stop


class TestTheClockAndRestarts:
    def test_a_clock_that_went_back_shifts_the_hold(self):
        b = a_run(Bench(T(8, 5, 0)))
        press(b, 600)
        until, last = b.c.hand_stop_until, b.c._last_step
        b.step(-1200)
        assert b.c.hand_stop_until == until + (b.now - last) < until

    def test_a_restart_in_the_hand_back_sends_auto_again(self):
        b = a_run(Bench(T(8, 5, 0)))
        b.auto_answer = False
        press(b, 600)
        saved = json.loads(json.dumps(b.c.to_dict()))
        assert saved["run_summary"]["stop_reason"] == "stopped_by_hand"
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 90)
        assert ctrl.take_notes() == [
            "Hot water: a run was ending when Home Assistant restarted: sending auto again"]
        b2 = Bench(b.now + 90, controller=ctrl, shown=True)
        b2.step(30)
        assert b2.reasons == ["stopped_by_hand"]
        assert b2.finished[-1].stop_reason is Reason.STOPPED_BY_HAND
        assert b2.c.hand_stop_until == b.now + HOLD
        assert b2.c.last_reheat is None

    def test_once_handed_back_the_save_holds_no_stop_reason(self):
        """A downgrade to 2.28.6 cannot read ``stopped_by_hand``: only a save
        taken between the press and the hand-back's answer holds it."""
        b = a_run(Bench(T(8, 5, 0)))
        press(b, 600)
        b.step(60, shown=False)
        assert "stopped_by_hand" not in json.dumps(b.c.to_dict())

    def test_a_save_from_before_has_no_hold(self):
        b = a_run(Bench(T(8, 5, 0)))
        data = b.c.to_dict()
        data.pop("hand_stop_until")
        assert C.HotWaterController.restore(data, CFG, UTC, b.now).hand_stop_until is None

    def test_a_hold_from_the_future_is_at_most_its_length(self):
        b = a_run(Bench(T(8, 5, 0)))
        data = {**b.c.to_dict(), "hand_stop_until": b.now + 99_999}
        ctrl = C.HotWaterController.restore(data, CFG, UTC, b.now)
        assert ctrl.hand_stop_until == b.now + HOLD

    def test_a_bad_hold_starts_fresh_as_any_bad_save(self):
        b = a_run(Bench(T(8, 5, 0)))
        data = {**b.c.to_dict(), "hand_stop_until": "soon"}
        ctrl = C.HotWaterController.restore(data, CFG, UTC, b.now)
        assert ctrl._run is None and ctrl.take_notes()[0].startswith(
            "Hot water: the saved state could not be read")


class TestTheParameter:
    def test_thirty_minutes(self):
        assert CFG.hand_stop_hold_s == 1800.0 == CFG.buffer_lockout_s

    def test_not_a_reheat_and_no_store(self):
        assert Reason.STOPPED_BY_HAND not in hotwater_judge._REHEATS
        assert Reason.STOPPED_BY_HAND not in hotwater_judge.STORE_C_BY_REASON

    def test_no_saving_against_the_old_schedule(self):
        from tests.pure_modules import boiler_stats, parameters

        cfg = parameters.BoilerStatsConfig()
        for counts in (False, True):
            assert boiler_stats.run_saving("anchor", Reason.STOPPED_BY_HAND, counts, cfg) == (
                0.0, 0.0, 0.0)


class TestManyAnchorsPassed:
    def test_a_stop_before_the_first_step_after_a_long_outage_says_it_in_few_lines(self):
        b = Bench(T(8, 6, 50))
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        b.c._run.started_ts = b.now                # (as a fresh run of ours)
        press(b, 3 * 86400)                        # three days later, before any step
        assert len(b.lines_with("came due during the run stopped by hand")) == 4
        assert "Hot water: 6 more runs not started" in b.text()
        assert b.c._anchor_ts > b.now and b.c.next_run_ts == b.c._anchor_ts

    def test_the_next_run_tomorrow_is_said_so(self):
        b = Bench(T(8, 20, 50))
        b.run_to(T(8, 21, 0))
        b.burn(60)
        press(b, 600)
        (line,) = b.lines_with("stopped by hand")
        assert line.endswith("the next scheduled run: tomorrow 07:00; no hot water run before "
                             "tomorrow 07:00: press Now if you need one")


class TestALongGapIsSaid:
    """2.28.7 review, MINOR-1: a stop books no reheat and may serve the
    anchor, so nothing may reheat for long; the line says so."""

    def test_the_reviewers_morning(self):
        # The last reheat 21:30, Now at 06:59:30, Stop at 07:00:35: the 07:00
        # anchor is served by the stop, nothing reheats before 14:00 (about
        # 17 h after the last reheat), and the 12-hour alert comes at 09:30.
        ctrl = restored({"last_reheat": reheat_summary(T(7, 21, 30)).to_dict(),
                         "active_since": T(7, 20, 0)}, now=T(8, 6, 58))
        b = Bench(T(8, 6, 58), controller=ctrl)
        b.step(60)
        b.now = T(8, 6, 59, 30)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        press(b, 65)
        (line,) = b.lines_with("Hot water run (manual run requested) stopped by hand")
        assert line.endswith("; the next scheduled run: 14:00; no hot water run before 14:00: "
                             "press Now if you need one (the 12-hour no-reheat alert comes at "
                             "09:30)")
        assert "07:00 run at 07:00 not started" in b.text()
        b.run_to(T(8, 9, 29), shown=False)
        assert "no_reheat" not in b.c.warnings_at(T(8, 9, 29))
        assert "no_reheat" in b.c.warnings_at(T(8, 9, 31))
        assert b.reasons == ["manual", "stopped_by_hand"]

    def test_an_alert_already_due_reads_now(self):
        ctrl = restored({"last_reheat": reheat_summary(T(7, 13, 0)).to_dict(),
                         "active_since": T(7, 12, 0)}, now=T(8, 8, 58))
        b = Bench(T(8, 8, 58), controller=ctrl)
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        press(b, 120)
        (line,) = b.lines_with("Hot water run (manual run requested) stopped by hand")
        assert line.endswith("(the 12-hour no-reheat alert comes at 09:01)")

    def test_no_warning_when_the_next_run_is_near_and_the_alert_after_it(self):
        ctrl = restored({"last_reheat": reheat_summary(T(8, 8, 0)).to_dict(),
                         "active_since": T(8, 7, 0)}, now=T(8, 8, 58))
        b = Bench(T(8, 8, 58), controller=ctrl)
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._collect(decision)
        b._answer(decision)
        press(b, 600)
        (line,) = b.lines_with("Hot water run (manual run requested) stopped by hand")
        assert line.endswith("; the next scheduled run: 14:00")

    def test_the_warning_threshold(self):
        assert C.HAND_STOP_GAP_WARN_S == 6 * 3600.0
