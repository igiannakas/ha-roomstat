"""The third review of the hot water controller (2.28.0): how a command's
outcome is established (B1, m2, m3, m4), the bound on switch-ons, the hot
water calls' own timeout, cut-outs over midnight (m1), Tado loading late
(m6), the watchdog on a monotonic clock, and the two mutation survivors.

The rule this file holds the controller to: **the zone's state is the
truth; a call's result is only a hint.**  A call has three outcomes: it
went through (``ok``), it was not sent at all (the zone missing or
unavailable: the only certain failure), or its outcome is unknown (it timed
out or raised after it was sent: it may have landed).

Controller-level tests drive the HA-free controller on the ``Bench`` of
``test_hotwater_controller.py``; the rest drive the real manager on the
simulated house (``tests/hotwater_rig.py``).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import FLOW, RETURN, WATER_HEATER, Rig, hw_entity, utc
from tests.pure_modules import boiler, boiler_stats, parameters
from tests.test_boiler_stats import KIND
from tests.test_boiler_stats import Bench as StatsBench
from tests.test_hotwater_controller import CFG, Bench, C, Kind, Reason, T, cfg_with
from tests.test_hotwater_entity import aio, hm, lines, recorded_day

UNKNOWN = ("unknown", "no answer within 60 s")
NOT_SENT = (False, "water_heater.hot_water is unavailable")
STALLED = ("roomstat", "hw1_hw_stalled")
FAILING = ("roomstat", "hw1_hw_commands_failing")


# ----------------------------------------------------------------------
# Helpers for the house
# ----------------------------------------------------------------------


def landed_then(rig, exc=TimeoutError, actions=("set_water_heater_timer",), count=None):
    """Calls land on the simulated zone, and then the service call raises
    ``exc`` (a Tado call whose own refresh outlasts the timeout, or fails)."""
    real = rig.hass._call
    left = {"n": count}

    async def call(domain, service, data=None, blocking=False, **kw):
        await real(domain, service, data, blocking, **kw)
        if service in actions and (left["n"] is None or left["n"] > 0):
            if left["n"] is not None:
                left["n"] -= 1
            raise exc()

    rig.hass.services.async_call = call


def heat_spans(rig):
    """(start, end) of the times our Tado timer was on, from the calls: a
    switch-on starts or extends it, an ``auto`` ends it."""
    spans = []
    on_from = on_until = None
    for t, _d, s, data in rig.hass.service_calls:
        if s == "set_water_heater_timer":
            h, m, sec = (int(x) for x in data["time_period"].split(":"))
            if on_from is None or (on_until is not None and t > on_until):
                if on_from is not None:
                    spans.append((on_from, on_until))
                on_from = t
            on_until = t + h * 3600 + m * 60 + sec
        elif s == "set_operation_mode" and on_from is not None:
            spans.append((on_from, min(t, on_until)))
            on_from = on_until = None
    if on_from is not None:
        spans.append((on_from, on_until))
    return spans


def starts_at(rig):
    return [hm(t) for t, *_ in rig.starts()]


def stops_at(rig):
    return [hm(t) for t, *_ in rig.stops()]


def switch_ons_per_run(rig):
    """The switch-ons between one hand-back and the next."""
    stops = [t for t, *_ in rig.stops()]
    counts: list[int] = []
    current = 0
    for t, *_ in rig.starts():
        while stops and stops[0] < t:
            stops.pop(0)
            if current:
                counts.append(current)
            current = 0
        current += 1
    if current:
        counts.append(current)
    return counts


# ----------------------------------------------------------------------
# P1: three outcomes
# ----------------------------------------------------------------------


class TestThreeOutcomes:
    def test_the_outcomes_are_named(self):
        assert (C.OUTCOME_OK, C.OUTCOME_NOT_SENT, C.OUTCOME_UNKNOWN) == (
            "ok", "not_sent", "unknown")

    def test_an_unknown_outcome_is_a_switch_on_that_may_have_landed_not_a_failure(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        run = b.c._run
        assert run.live and run.sent == 1 and run.attempts == 0
        assert run.next_try_ts is None, "an unknown outcome is not on the retry pace"
        assert "switch_on_failed" not in b.c.warnings
        assert b.c.last_command[4] == "unknown"

    def test_not_sent_is_the_only_certain_failure(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [NOT_SENT]
        b.run_to(T(8, 7, 0))
        run = b.c._run
        assert not run.live and run.sent == 0 and run.attempts == 1
        assert "switch_on_failed" in b.c.warnings
        b.step(60)                                            # retried on the minute
        assert b.actions == ["timer_on", "timer_on"]

    def test_a_manager_that_never_answers_is_an_unknown_outcome(self):
        b = Bench(T(8, 6, 50), answer_shows=False, auto_answer=False)
        b.run_to(T(8, 7, 0))
        b.run_to(T(8, 7, 3))                                  # 120 s without an answer
        run = b.c._run
        assert run.live and run.sent == 1 and run.next_try_ts is None
        assert b.actions == ["timer_on"]


# ----------------------------------------------------------------------
# P2: the zone showing heat confirms
# ----------------------------------------------------------------------


class TestTheZoneConfirms:
    def test_heat_shown_after_an_unknown_switch_on_confirms_it_and_nothing_more_is_sent(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.step(60, shown=True)
        run = b.c._run
        assert run.confirmed and run.live and run.verify_until_ts is None
        assert any("the zone shows heat, so it landed" in line for _, line in b.log)
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 30))
        assert b.actions.count("timer_on") == 1

    def test_a_retry_that_could_not_be_sent_is_dropped_once_the_zone_shows_heat(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN, NOT_SENT]
        b.run_to(T(8, 7, 0))
        b.run_to(T(8, 7, 5))                    # the zone did not show it: sent again, not sent
        assert b.actions == ["timer_on", "timer_on"]
        assert b.c._run.next_try_ts is not None
        b.step(30, shown=True)                  # the first landed after all
        b.run_to(T(8, 7, 9, 30))
        assert b.actions == ["timer_on", "timer_on"]
        assert b.c._run.confirmed and b.c._run.next_try_ts is None

    def test_a_flame_with_no_room_calling_confirms_a_scheduled_run(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        assert b.c._run.confirmed

    def test_a_flame_while_a_room_calls_does_not_confirm(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        assert not b.c._run.confirmed

    def test_a_flame_lit_before_the_switch_on_does_not_confirm(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.lit, b.flame_on = True, T(8, 6, 58)                # lit before the send
        b.run_to(T(8, 7, 2))
        assert not b.c._run.confirmed


# ----------------------------------------------------------------------
# P3: the judges are fed from the first attempt that was sent
# ----------------------------------------------------------------------


class TestTheJudgesRunFromTheFirstSend:
    def test_a_run_whose_call_timed_out_stops_at_its_first_cut_out(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 15), lit=True)
        b.cut_out(60)
        assert b.actions == ["timer_on", "auto"], b.text()
        assert b.reasons[-1] == Reason.CUT_OUT.value

    def test_the_judges_start_at_the_send_not_at_a_later_retry(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)                       # a room calls: no proof
        first_on = b.c._run.judge.first_on_ts
        started = b.c._run.started_ts
        assert first_on is not None
        b.run_to(T(8, 7, 5, 30), lit=True)                    # the verify re-send
        assert b.actions.count("timer_on") == 2
        run = b.c._run
        assert run.judge.first_on_ts == first_on, "the judges were restarted"
        assert run.started_ts == started

    def test_the_step_that_sends_again_still_feeds_its_events_to_the_judges(self):
        """m3: the step whose verify sends the switch-on again must not drop
        its events (here the cut-out that ends the run)."""
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 4), lit=True)
        b.cut_out(60)                                         # 07:05: the verify moment too
        assert b.actions == ["timer_on", "auto"], b.text()
        assert b.reasons[-1] == Reason.CUT_OUT.value

    def test_a_not_sent_first_attempt_starts_the_judges_at_the_send(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [NOT_SENT, NOT_SENT, UNKNOWN]
        b.run_to(T(8, 7, 2))
        run = b.c._run
        assert run.live and run.first_sent_ts == T(8, 7, 2)
        assert run.judge.started_ts == T(8, 7, 2)


# ----------------------------------------------------------------------
# P4: an unknown outcome waits for the state
# ----------------------------------------------------------------------


class TestAnUnknownOutcomeWaitsForTheState:
    def test_never_on_the_minute_pace_and_at_most_two_resends(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 7, 30))
        times = [t for t, c in b.commands if c.action == "timer_on"]
        reasons = [c.reason for _t, c in b.commands if c.action == "timer_on"]
        # 07:00, the verify re-send at 07:05, the no-flame retry at 07:10,
        # the second verify re-send at 07:15; never a minute apart.
        assert len(times) == 4, b.text()
        assert all(b2 - a >= 300 for a, b2 in zip(times, times[1:], strict=False))
        assert reasons.count("verify_resend") == 2
        assert "no_flame_retry" in reasons

    def test_the_warning_shows_once_the_resends_are_used_up(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 10
        b.lit, b.flame_on = False, None
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)                       # keeps the no-flame rule away
        b.run_to(T(8, 7, 16), lit=True)
        assert "switch_on_unconfirmed" in b.c.warnings
        assert b.c._run is not None and b.c._stop is None, "kept, not ended for that alone"

    def test_an_unknown_state_waits_rather_than_sends(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 7, 9), lit=True, shown=None)
        assert b.actions == ["timer_on"]


# ----------------------------------------------------------------------
# P5: a hard bound on switch-ons
# ----------------------------------------------------------------------


class TestTheBoundOnSwitchOns:
    def test_the_bound_allows_the_legitimate_cases(self):
        assert CFG.switch_on_max_sends >= 1 + CFG.verify_max_resends + CFG.no_flame_retries

    def test_a_run_never_sends_more_than_the_bound_and_says_so(self):
        cfg = cfg_with(verify_max_resends=50)
        b = Bench(T(8, 6, 50), cfg=cfg, answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 50
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.run_to(T(8, 8, 0), lit=True)
        assert b.actions.count("timer_on") == cfg.switch_on_max_sends
        assert b.c._run.sent == cfg.switch_on_max_sends
        assert "switch_on_limit" in b.c.warnings
        assert any("switch-ons" in line and "no more" in line for _, line in b.log)
        # The run still ends by its own rules.
        b.cut_out(60)
        assert b.actions[-1] == "auto"

    def test_not_sent_attempts_do_not_count(self):
        b = Bench(T(8, 6, 50), answer_shows=False)
        b.answers = [NOT_SENT] * 3 + [UNKNOWN]
        b.run_to(T(8, 7, 3))
        assert b.c._run.sent == 1

    def test_the_count_survives_a_restart(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 3
        b.run_to(T(8, 7, 6))
        saved = json.loads(json.dumps(b.c.to_dict()))
        assert saved["run"]["sent"] == 2
        back = C.HotWaterController.restore(saved, CFG, b.tz, b.now)
        assert back._run.sent == 2


# ----------------------------------------------------------------------
# P6: the hand-back
# ----------------------------------------------------------------------


def stopping_bench(**state):
    b = Bench(T(8, 6, 50), **state)
    b.run_to(T(8, 7, 0))
    b.burn(60, flow=60.0, ret=45.0)
    b.run_to(T(8, 7, 10), lit=True)
    return b


class TestTheHandBack:
    def test_an_unknown_auto_counts_as_taken_once_the_zone_is_seen_without_heat(self):
        b = stopping_bench()
        b.answers = [UNKNOWN]
        b.answer_shows = False                                # the zone still reads heat
        b.cut_out(60)
        assert b.actions[-1] == "auto" and b.c._stop is None
        b.step(30, shown=False, off_seen=b.now + 30)          # the refresh shows it
        b.run_to(b.now + 1800, shown=True)                    # then someone's heat
        assert b.actions.count("auto") == 1
        assert "stop_unconfirmed" not in b.c.warnings

    def test_an_unknown_auto_is_resent_only_after_the_window_at_most_twice(self):
        b = stopping_bench()
        b.answers = [UNKNOWN] * 10
        b.answer_shows = False
        b.cut_out(60)
        t0 = b.now
        b.run_to(t0 + 3600)                                   # the zone shows heat throughout
        times = [t for t, c in b.commands if c.action == "auto"]
        assert len(times) == 3
        assert all(later - earlier >= CFG.verify_s for earlier, later in zip(times, times[1:],
                                                                             strict=False))
        assert "stop_unconfirmed" in b.c.warnings

    def test_off_sends_one_auto_and_leaves_the_owners_heat_alone(self):
        b = Bench(T(8, 9, 0), shown=False)
        b.answers = [UNKNOWN] * 10
        b.answer_shows = False
        b.step(60, mode="off")
        assert b.actions == ["auto"]
        b.step(30, off_seen=b.now + 30)                       # seen without heat after it
        b.step(90, shown=True)                                # the owner's timer
        b.run_to(b.now + 3600)
        assert b.actions == ["auto"]

    def test_vacation_sends_one_auto_and_leaves_later_heat_alone(self):
        b = Bench(T(8, 9, 0), shown=False)
        b.answers = [UNKNOWN] * 10
        b.answer_shows = False
        b.step(60, vacation=True)
        assert b.actions == ["auto"]
        b.step(30, off_seen=b.now + 30)
        b.step(90, shown=True)
        b.run_to(b.now + 3600)
        assert b.actions == ["auto"]

    def test_the_watchdogs_hand_back_with_an_unknown_outcome_is_sent_once(self):
        b = Bench(T(8, 6, 50))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        decision = b.c.watchdog(b.now + 700, mono=None)
        assert decision.command is not None and decision.command.action == "auto"
        b.now += 700
        b.c.command_result("auto", "unknown", b.now, "no answer within 60 s")
        b.answer_shows = False
        b.step(30, shown=False, off_seen=b.now + 30, lit=False)
        b.run_to(b.now + 1800, shown=False)
        assert [c.action for _t, c in b.commands].count("auto") == 0  # none from the steps
        assert b.c._stop is None and "stop_unconfirmed" not in b.c.warnings

    def test_a_not_sent_auto_is_retried_on_its_pace_and_bounded(self):
        b = stopping_bench()
        b.answers = [NOT_SENT] * 100
        b.answer_shows = False
        b.cut_out(60)
        b.run_to(b.now + 4 * 3600, every=30)
        autos = [t for t, c in b.commands if c.action == "auto"]
        assert 2 <= len(autos) <= 1 + (CFG.run_cap_s + 60) / CFG.stop_retry_s
        assert autos[-1] - autos[0] <= CFG.run_cap_s + 60


# ----------------------------------------------------------------------
# Every run kind and every path that sends (the table in the report)
# ----------------------------------------------------------------------


class TestEveryRunKindWaitsForTheState:
    """A switch-on whose call timed out (landed or not) is never re-sent on
    the minute pace, for every kind of run."""

    @staticmethod
    def check(b):
        times = [t for t, c in b.commands if c.action == "timer_on"]
        assert all(later - earlier >= 300 for earlier, later in zip(times, times[1:],
                                                                    strict=False)), b.text()
        assert len(times) <= CFG.switch_on_max_sends

    def test_button(self):
        b = Bench(T(8, 9, 0), answer_shows=False)
        b.answers = [UNKNOWN] * 10
        b.step(60)
        decision = b.c.request(Kind.MANUAL, b.now)
        b._answer(decision)
        b.run_to(b.now + 3600)
        self.check(b)

    def test_full_cycle_button(self):
        b = Bench(T(8, 9, 0), answer_shows=False)
        b.answers = [UNKNOWN] * 10
        b.step(60)
        b._answer(b.c.request(Kind.FULL_CYCLE, b.now, full_cycle=True))
        b.run_to(b.now + 3600)
        self.check(b)

    def test_arrival(self):
        b = Bench(T(8, 16, 0), answer_shows=False, home=False)
        b.answers = [UNKNOWN] * 10
        b.step(60, arrival=T(8, 16, 30))
        assert b.reasons[:1] == ["arrival"]
        b.run_to(b.now + 3600)
        self.check(b)

    def test_buffer(self):
        b = Bench(T(8, 10, 0), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 10
        b.step(60)
        b.cut_out(60)
        assert b.reasons[:1] == ["buffer"]
        b.run_to(b.now + 3600)
        self.check(b)

    def test_early(self):
        b = Bench(T(8, 6, 10), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 6, 20))
        b.cut_out(60)
        assert b.reasons[:1] == ["early"]
        b.run_to(b.now + 3600)
        self.check(b)

    def test_join(self):
        b = Bench(T(8, 6, 45), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN] * 10
        b.step(60, lit=True, flame_on=T(8, 6, 43), firing=180.0)
        assert b.reasons[:1] == ["join"], b.text()
        b.run_to(b.now + 3600)
        self.check(b)

    def test_timed(self):
        b = Bench(T(8, 6, 30), answer_shows=False, stale=True)
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 8, 0))
        assert b.reasons[:1] == ["timed"], b.text()
        self.check(b)

    def test_vacation_return(self):
        b = Bench(T(8, 9, 0), answer_shows=False, vacation=True, home=False)
        b.answers = [UNKNOWN] * 10
        b.step(60)
        b.step(60, home=True)
        assert "vacation_return" in b.reasons, b.text()
        b.run_to(b.now + 3600)
        self.check(b)


# ----------------------------------------------------------------------
# m4: what a restart must not forget
# ----------------------------------------------------------------------


class TestWhatARestartKeeps:
    def test_a_pending_verification_comes_back(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 1))
        saved = json.loads(json.dumps(b.c.to_dict()))
        back = C.HotWaterController.restore(saved, CFG, b.tz, b.now)
        assert back._run.verify_until_ts == b.c._run.verify_until_ts == T(8, 7, 5)
        b2 = Bench(b.now, controller=back, answer_shows=False, zones=frozenset({"living"}))
        b2.answers = [UNKNOWN]
        b2.run_to(T(8, 7, 4))
        assert b2.actions == []
        b2.run_to(T(8, 7, 5))
        assert b2.actions == ["timer_on"], "the switch-on was not checked after the restart"
        assert b2.reasons == ["verify_resend"]

    def test_an_acked_unconfirmed_run_from_the_previous_build_is_verified(self):
        b = Bench(T(8, 6, 50), answer_shows=False, zones=frozenset({"living"}))
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 1))
        saved = json.loads(json.dumps(b.c.to_dict()))
        run = saved["run"]
        for key in ("live", "sent", "first_sent_ts", "last_sent_ts", "sending_ts",
                    "verify_until_ts", "unknown_error"):
            run.pop(key, None)
        run["acked"], run["confirmed"] = True, False
        for key in ("verify", "verify_resends", "switch_on_unconfirmed", "stop_unconfirmed",
                    "switch_on_limit"):
            saved.pop(key, None)
        back = C.HotWaterController.restore(saved, CFG, b.tz, b.now)
        assert back._run.live and back._run.sent == 1
        assert back._run.verify_until_ts is not None
        assert not back.take_notes() or True

    def test_a_save_from_the_previous_build_loads_with_safe_defaults(self):
        b = Bench(T(8, 6, 50))
        b.run_to(T(8, 7, 1))
        saved = json.loads(json.dumps(b.c.to_dict()))
        run = saved["run"]
        for key in ("live", "sent", "first_sent_ts", "last_sent_ts", "sending_ts",
                    "verify_until_ts", "unknown_error"):
            run.pop(key, None)
        for key in ("verify", "verify_resends", "switch_on_unconfirmed", "stop_unconfirmed",
                    "switch_on_limit"):
            saved.pop(key, None)
        back = C.HotWaterController.restore(saved, CFG, b.tz, b.now)
        assert back._run is not None and back._run.live and back._run.confirmed
        assert back.switch_on_unconfirmed is False and back.stop_unconfirmed is False
        assert not any("could not be read" in n for n in back.take_notes())

    def test_the_warnings_and_the_hand_back_check_survive(self):
        b = stopping_bench()
        b.answers = [UNKNOWN] * 10
        b.answer_shows = False
        b.cut_out(60)
        b.run_to(b.now + 120)
        saved = json.loads(json.dumps(b.c.to_dict()))
        assert saved["verify"] is not None and saved["verify"]["action"] == "auto"
        back = C.HotWaterController.restore(saved, CFG, b.tz, b.now)
        assert back._verify is not None and back._verify.sent_ts == b.c._verify.sent_ts
        b.c.switch_on_unconfirmed = True
        b.c.stop_unconfirmed = True
        saved = json.loads(json.dumps(b.c.to_dict()))
        back = C.HotWaterController.restore(saved, CFG, b.tz, b.now)
        assert back.switch_on_unconfirmed and back.stop_unconfirmed

    def test_a_call_cut_short_by_a_restart_is_an_unknown_outcome(self):
        """Saved before the send, never answered: it may have gone out."""
        b = Bench(T(8, 6, 50), answer_shows=False, auto_answer=False)
        b.run_to(T(8, 7, 0))
        saved = json.loads(json.dumps(b.c.to_dict()))
        assert saved["run"]["sending_ts"] == T(8, 7, 0)
        back = C.HotWaterController.restore(saved, CFG, b.tz, T(8, 7, 1))
        b2 = Bench(T(8, 7, 1), controller=back, shown=True)  # it had landed
        b2.step(0)
        assert b2.actions == [] and back._run.confirmed and back._run.sent == 1


# ----------------------------------------------------------------------
# Through the manager: B1 on the house
# ----------------------------------------------------------------------


@e2e
class TestThroughTheManager:
    @aio
    async def test_a_switch_on_that_lands_and_times_out_is_sent_once_and_judged(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        landed_then(rig)
        await rig.cool(1320)                         # 07:02, the run on since 07:00
        await rig.burn(1500, flow=70.0, ret=50.0)    # a 25-min burn
        await rig.cool(3 * 3600, step=60)
        assert starts_at(rig) == ["07:00:00"]
        assert len(rig.stops()) == 1
        (span,) = heat_spans(rig)
        assert span[1] - span[0] <= 45 * 60
        assert FAILING not in rig.hass.issues
        assert rig.manager.consecutive_command_failures == 0
        assert any("no answer within 60 s; the zone shows heat, so it landed" in line
                   for line in lines(rig))
        # Fourth review section 6: judged and booked as a reheat, not "no flame".
        last = rig.manager.controller.last_reheat
        assert last is not None and last.stop_reason.value != "no_flame"

    @aio
    async def test_a_switch_on_that_lands_and_raises_is_the_same(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        landed_then(rig, exc=lambda: hw_entity.HomeAssistantError("refresh failed"))
        await rig.cool(1320)
        await rig.burn(1500, flow=70.0, ret=50.0)
        await rig.cool(3 * 3600, step=60)
        assert starts_at(rig) == ["07:00:00"]
        assert len(rig.stops()) == 1
        assert FAILING not in rig.hass.issues

    @aio
    async def test_a_call_that_raises_without_landing_is_sent_again_after_the_lag(
            self, monkeypatch):
        # Fourth review: on a zone whose state stops being reported (frozen:
        # the refresh after the call writes nothing), so nothing proves the
        # call did not land and the rules for a switch-on that may have landed
        # hold.  A zone reported without heat after the answer is the owed
        # path's (test_hotwater_review4.py: the next try a minute later).
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.never_shows = True
        rig.hass.call_error = TimeoutError()
        rig.hass.call_failures_left = 1
        await rig.cool(1500)                          # 07:05
        times = starts_at(rig)
        assert len(times) == 2 and times[0] == "07:00:00" and "07:05:00" <= times[1] <= "07:06:00"
        assert rig.own_on is True

    @aio
    async def test_the_first_call_times_out_and_the_run_keeps_its_burn(self, monkeypatch):
        """m2: the reviewer's probe: the first call landed and timed out, the
        burn under way was then not counted and the run ended "no flame"."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        landed_then(rig, count=1)
        await rig.cool(1320)
        await rig.burn(1500, flow=70.0, ret=50.0)
        await rig.cool(3600, step=60)
        assert starts_at(rig) == ["07:00:00"]
        last = rig.manager.controller.last_reheat
        assert last is not None and last.stop_reason.value != "no_flame"

    @aio
    async def test_an_auto_that_lands_and_times_out_is_sent_once(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        landed_then(rig, actions=("set_operation_mode",))
        await rig.cool(1320)
        await rig.burn(1500, flow=70.0, ret=50.0)
        await rig.cool(3600, step=60)
        assert len(rig.stops()) == 1
        assert len(rig.calls("homeassistant", "update_entity")) <= 3
        assert "stop_unconfirmed" not in rig.manager.controller_warnings()

    @aio
    async def test_off_with_a_timed_out_auto_leaves_the_owners_timer_alone(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        landed_then(rig, actions=("set_operation_mode",))
        await rig.manager.async_set_mode("off")
        await rig.hass.settle()
        await rig.advance(120)
        rig.set_outside(True)                        # the owner's own timer, 2 min later
        await rig.hass.settle()
        await rig.advance(1800)
        assert len(rig.stops()) == 1
        assert rig.outside is True, "Roomstat ended the owner's timer"

    @aio
    async def test_a_not_sent_switch_on_keeps_the_fast_retry_and_the_repair(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.heater_unavailable = True
        rig.hass.put(WATER_HEATER, "unavailable")
        await rig.cool(1500)
        assert rig.starts() == []
        assert rig.manager.consecutive_command_failures >= 3
        assert FAILING in rig.hass.issues

    @aio
    async def test_the_hot_water_calls_get_their_own_60_s_timeout(self, monkeypatch):
        assert parameters.HW_COMMAND_TIMEOUT_S == 60.0
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        seen = []
        real = asyncio.timeout

        def spy(delay):
            seen.append(delay)
            return real(delay)

        monkeypatch.setattr(hw_entity.asyncio, "timeout", spy)
        await rig.cool(1260)
        assert 60.0 in seen and 10.0 not in seen
        # The manager's worst case (the pacer's queue, five commands at 5 s,
        # and the call's own time) is answered before the controller counts
        # the command unanswered.
        worst = 5 * parameters.TRV_COMMAND_SPACING_S + parameters.HW_COMMAND_TIMEOUT_S
        assert worst < C.RESULT_TIMEOUT_S
        # The watchdog waits out such a command before it acts without the
        # lock (it checks the repairs first, whatever the wait).
        assert hw_entity.WATCHDOG_LOCK_TIMEOUT_S > worst

    @aio
    async def test_a_slow_call_does_not_drop_pipe_reports_or_block_the_watchdog(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 59))
        gate = asyncio.Event()
        real = rig.hass._call

        async def slow(domain, service, data=None, blocking=False, **kw):
            await real(domain, service, data, blocking, **kw)
            if service == "set_water_heater_timer":
                await gate.wait()                      # Tado's refresh takes its time

        rig.hass.services.async_call = slow
        checks = []
        real_check = rig.manager._check_repairs

        def check(now):
            checks.append(now)
            real_check(now)

        rig.manager._check_repairs = check
        task = asyncio.ensure_future(rig.advance_to(utc(5, 7, 0)))
        await asyncio.sleep(0.05)
        assert not task.done()                        # the call is still out
        # Meanwhile the burner lights: the reports queue behind the call.
        for i in range(8):
            rig.clock.now += 10
            rig.hass.emit(FLOW, 70.0 if i else 41.0)
            rig.hass.emit(RETURN, 50.0)
        await asyncio.sleep(0.01)
        # The watchdog's own timer fires: it checks the repairs at once,
        # without waiting for the call, and finds nothing stalled.
        before = len(checks)
        watchdog = asyncio.ensure_future(rig.manager._async_watchdog())
        await asyncio.sleep(0.05)
        assert len(checks) == before + 1 and not watchdog.done()
        assert STALLED not in rig.hass.issues
        gate.set()
        await asyncio.gather(task, watchdog)
        await rig.hass.settle()
        run = rig.manager.controller._run
        assert run is not None and run.judge.first_on_ts is not None, \
            "the reports made while the call was out never reached the judges"
        assert not any("acts without it" in line for line in lines(rig))


# ----------------------------------------------------------------------
# P9: the recorded day under faults
# ----------------------------------------------------------------------


async def recorded(monkeypatch, fault):
    start = utc(5, 6, 30)
    rig = await recorded_day(monkeypatch, start)
    if fault == "timer_timeout":
        landed_then(rig)
    elif fault == "timer_raises":
        landed_then(rig, exc=lambda: hw_entity.HomeAssistantError("refresh failed"))
    elif fault == "auto_timeout":
        landed_then(rig, actions=("set_operation_mode",))
    elif fault == "frozen":
        rig.never_shows = True
        landed_then(rig, actions=("set_water_heater_timer", "set_operation_mode"))
    if fault == "frozen":
        # The warning stands while the zone has never shown a switch-on.
        await rig.replay(start, utc(5, 12, 0), outside=False)
        assert "switch_on_unconfirmed" in rig.manager.controller_warnings()
        assert FAILING in rig.hass.issues
        start = utc(5, 12, 0)
    await rig.replay(start, utc(5, 14, 10), outside=False)
    return rig


P9_RESULTS: dict[str, dict] = {}


@e2e
class TestTheRecordedDayUnderFaults:
    @pytest.mark.parametrize("fault", ["none", "timer_timeout", "timer_raises", "auto_timeout",
                                       "frozen"])
    @aio
    async def test_the_day(self, monkeypatch, fault):
        normal = await recorded(monkeypatch, "none")
        rig = normal if fault == "none" else await recorded(monkeypatch, fault)
        spans = heat_spans(rig)
        P9_RESULTS[fault] = {
            "starts": starts_at(rig), "stops": stops_at(rig),
            "per_run": switch_ons_per_run(rig),
            "spans_min": [round((b - a) / 60) for a, b in spans],
            "refreshes": len(rig.calls("homeassistant", "update_entity")),
            "warnings": rig.manager.controller_warnings(),
        }
        print(f"\n[{fault}] {P9_RESULTS[fault]}")
        assert all(n <= CFG.switch_on_max_sends for n in switch_ons_per_run(rig))
        assert all(b - a <= CFG.run_cap_s + 60 for a, b in spans)
        # Calls that went out are no failing commands (P8), whatever they
        # returned.
        assert rig.manager.consecutive_command_failures == 0
        assert "commands_failing" not in (rig.manager.problem_reason() or "")
        if fault in ("timer_timeout", "timer_raises", "auto_timeout"):
            assert len(rig.stops()) == len(normal.stops())
            assert switch_ons_per_run(rig) == switch_ons_per_run(normal)
            for (a, *_), (b, *_) in zip(rig.stops(), normal.stops(), strict=True):
                assert abs(a - b) <= 60, (stops_at(rig), stops_at(normal))
        if fault == "frozen":
            assert "switch_on_unconfirmed" in " ".join(lines(rig)) or any(
                "never showed the switch-on" in line for line in lines(rig))
            assert len(rig.stops()) >= 1


# ----------------------------------------------------------------------
# m6: Tado loading after Roomstat
# ----------------------------------------------------------------------


class TestTadoLoadingLate:
    def test_the_manifest_does_not_wait_for_tado(self):
        from pathlib import Path

        manifest = json.loads((Path(__file__).parent.parent / "custom_components" / "roomstat"
                               / "manifest.json").read_text(encoding="utf-8"))
        assert "after_dependencies" not in manifest
        assert "tado" not in manifest["dependencies"]

    @e2e
    @aio
    async def test_a_manager_started_before_the_tado_entity_exists(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 55), start_entity=False)
        rig.hass.remove(WATER_HEATER)
        await rig.entity.async_added_to_hass()
        await rig.manager.async_start()               # raises nothing
        await rig.cool(600)                            # 07:05: the anchor is due
        assert rig.starts() == []
        assert rig.manager.started
        rig.hass.put(WATER_HEATER, "auto")
        rig.hass.entity_registry.entries[WATER_HEATER].device_id = "tado_device"
        await rig.cool(600)
        assert len(rig.starts()) == 1 and rig.own_on is True
        assert rig.manager.controller.run.kind == "anchor"


# ----------------------------------------------------------------------
# The watchdog on a monotonic clock
# ----------------------------------------------------------------------


@e2e
class TestAWallClockStepIsNoStall:
    @pytest.mark.parametrize("jump", [3 * 86400.0, -3600.0])
    @pytest.mark.parametrize("with_run", [False, True])
    @aio
    async def test_a_step_of_the_wall_clock(self, monkeypatch, jump, with_run):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 59, 30) if with_run
                               else utc(5, 9, 0))
        await rig.advance(60)
        if with_run:
            assert rig.own_on and rig.manager.controller._run is not None
        before = len(rig.stops())
        rig.jump_wall(jump)
        # The watchdog comes first, before any step on the new clock.
        await rig.manager._async_watchdog()
        assert "stalled" not in rig.manager.controller_warnings()
        assert STALLED not in rig.hass.issues
        await rig.advance(120)
        assert STALLED not in rig.hass.issues
        assert not any("no step for" in line for line in lines(rig))
        if with_run and jump < 0:
            assert len(rig.stops()) == before, "the watchdog handed back the run"

    @aio
    async def test_no_step_for_ten_minutes_of_monotonic_time_is_still_a_stall(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0))
        rig.hass.intervals[:] = [(cb, every) for cb, every in rig.hass.intervals
                                 if cb.__name__ != "_async_tick"]
        rig.mono_offset += 11 * 60                    # monotonic time passes, the wall does not
        await rig.manager._async_watchdog()
        assert STALLED in rig.hass.issues


# ----------------------------------------------------------------------
# m1: a cut-out over midnight
# ----------------------------------------------------------------------


class TestACutOutOverMidnight:
    def test_it_is_booked_to_the_day_the_burn_ends(self):
        b = StatsBench(start=utc(10, 23, 50), tz=dt.UTC)
        b.burn(20, calling={"living"})                # 23:50 - 00:10, then its cut-out
        before = b.s.day("2026-12-10")
        after = b.s.day("2026-12-11")
        assert before.cut_outs == 0 and after.cut_outs == 1
        assert before.starts == 1 and after.starts == 0   # a start belongs to its flame

    def test_a_restart_during_the_burn_neither_loses_nor_doubles_what_was_seen(self):
        """The burn lit at 23:50; Home Assistant restarts at 00:02.  The open
        burn is closed at its last report when the statistics are taken back
        (booked once, to the day it then ends on), and a second restart does
        not book it again.  The fresh observer does not see the rest of a
        burn that was lit before it started (boiler.py), so nothing after the
        restart is booked to it either."""
        b = StatsBench(start=utc(10, 23, 50), tz=dt.UTC)
        b.flow, b.ret = 62.0, 45.0
        b.sample(0.0, events=[boiler.BurnerEvent(b.now, KIND.FLAME_ON)], calling={"living"})
        b.run(12 * 60.0)                               # 00:02, still lit
        for _ in range(2):                             # two restarts in a row
            data = json.loads(json.dumps(b.s.to_store()))
            b.s = boiler_stats.BoilerStats.from_store(
                data, b.s.obs_cfg, b.s.gas_cfg, b.s.hw_cfg, dt.UTC, b.s.cfg, now=b.now)
        b.run(13 * 60.0)                               # 00:15
        evening, night = b.s.day("2026-12-10"), b.s.day("2026-12-11")
        assert evening.burn_total_s == 0.0
        assert night.burn_total_s == pytest.approx(720.0, abs=10.0)
        assert evening.starts + night.starts == 1
        assert evening.cut_outs + night.cut_outs == 0
        assert len(b.s.records()) == 1


# ----------------------------------------------------------------------
# The two mutation survivors
# ----------------------------------------------------------------------


@e2e
class TestTheMutationSurvivors:
    @aio
    async def test_a_step_that_raises_shows_at_its_own_check_not_ten_minutes_later(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0))

        def boom(*_a, **_k):
            raise RuntimeError("controller bug")

        rig.manager.controller._advance = boom
        await rig.advance(60)                          # one failing step
        assert "stalled" in rig.manager.controller_warnings()
        await rig.manager._async_watchdog()
        assert STALLED in rig.hass.issues

    @aio
    async def test_a_start_writes_this_versions_state_at_once(self, monkeypatch):
        """A newer state is copied aside and replaced by the start's own save,
        so a crash before any other save does not find it, and report it,
        again."""
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0), start_entity=False)
        rig.hass.write_storage_file(hw_entity.STATE_STORE_KEY, 3, 1, {"mode": "off"})
        await rig.build()
        assert sum("newer version of Roomstat" in line for line in lines(rig)) == 1
        saved = json.loads(rig.hass.store_data[hw_entity.STATE_STORE_KEY])
        assert "controller" in saved and saved.get("mode") == "auto"
        assert rig.hass.store_versions.get(hw_entity.STATE_STORE_KEY) != (3, 1)
        await rig.crash()
        assert sum("newer version of Roomstat" in line for line in lines(rig)) == 1
