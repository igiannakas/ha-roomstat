"""The fourth review of the hot water controller (2.28.0).

- MAJOR 1: a Tado error at a run time must not cost the run.  A scheduled
  run whose switch-ons Tado did not take (the call raised or timed out, and
  the zone was then reported without heat after its answer, or went
  unavailable) is owed: it keeps trying until its deadline, bounded by
  ``owed_max_sends``, and starts the reheat as soon as a try lands.  A zone
  whose state stops being reported never proves "not landed".
- MAJOR 2: a full cylinder is not a failure.  A run whose switch-on the zone
  showed and that saw no flame right after a real reheat is "satisfied";
  never two in a row; otherwise "the boiler did not fire" (``no_flame``,
  its own repair), which is not "commands failing".
- MINOR 1: a flame confirms a switch-on only within ``flame_confirm_s`` of
  a send.  MINOR 5: heat already shown when a switch-on went out is not its
  own.  MINOR 6: the water heater's native temperature API.  MINOR 7: a
  Store file from a newer major version is copied aside as a file.

Controller tests run on the ``Bench`` of ``test_hotwater_controller.py``
(with the zone's report time added); the rest on the simulated house
(``tests/hotwater_rig.py``) with a small boiler model (``House``: it burns
while our Tado timer is on and the cylinder still wants heat).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import FLOW, RETURN, WATER_HEATER, Rig, hw_entity, utc, water_heater
from tests.test_hotwater_controller import CFG, Bench, C, Kind, Reason, T, cfg_with, on
from tests.test_hotwater_entity import aio, hm, lines
from tests.test_hotwater_review3 import heat_spans, starts_at, stops_at

FAILING = ("roomstat", "hw1_hw_commands_failing")
NO_FLAME = ("roomstat", "hw1_hw_no_flame")
NO_REHEAT = ("roomstat", "hw1_hw_no_reheat")
NOTE = "roomstat_hot_water_no_reheat"
UNKNOWN = ("unknown", "Tado API error 500")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


class FreshBench(Bench):
    """The bench with the zone's report time (``state_ts``; None: not known)
    and its availability, as the manager gives them."""

    def __init__(self, start, **state):
        self.state_ts = None
        self.unavailable = False
        self.fresh = False            # every step's state is reported at the step
        super().__init__(start, **state)

    def inputs(self, events=()):
        inp = super().inputs(events)
        ts = self.now if self.fresh else self.state_ts
        return C.ControllerInputs(**{**inp.__dict__, "tado_state_ts": ts,
                                     "tado_unavailable": self.unavailable})


class House:
    """A boiler that burns while our Tado timer is on, the cylinder still
    wants heat (``need_s`` of burning fills it; ``drain`` draws some) and the
    boiler works (``lights``); the flow ramps up so the observer dates the
    flame where it lit."""

    def __init__(self, rig, need_s=900.0, lights=True):
        self.rig = rig
        self.need_s = need_s
        self.burnt = 0.0
        self.lights = lights
        self.flow = 40.0
        self.ret = 39.0

    async def run_to(self, ts, step=30.0, check=None):
        rig = self.rig
        while rig.clock.now < ts:
            await rig.advance_to(min(rig.clock.now + step, ts))
            if rig.own_on and self.lights and self.burnt < self.need_s:
                self.burnt += step
                self.flow = min(72.0, self.flow + (3.0 if self.flow < 66 else 0.2) * step / 20)
                self.ret = self.flow - 14.0
            else:
                self.flow = max(40.0, self.flow - 1.0 * step / 20)
                self.ret = max(39.0, min(self.ret + 0.5, self.flow - 0.5))
            rig.hass.emit(FLOW, round(self.flow, 1))
            rig.hass.emit(RETURN, round(self.ret, 1))
            await rig.hass.settle()
            if check is not None:
                check()

    def drain(self, s=900.0):
        self.burnt = max(0.0, self.burnt - s)


def fail_unlanded(rig, until_ts):
    """Every Tado call raises without landing until ``until_ts`` (the Tado
    integration's ``UpdateFailed`` on a write; the entity stays available)."""
    real = rig.hass._call

    async def call(domain, service, data=None, blocking=False, **kw):
        if domain != "homeassistant" and rig.clock.now < until_ts:
            rig.hass.service_calls.append((rig.clock.now, domain, service, dict(data or {})))
            raise hw_entity.HomeAssistantError("Tado API error 500")
        await real(domain, service, data, blocking, **kw)

    rig.hass.services.async_call = call


def owed_lines(rig):
    return [x for x in lines(rig) if "Tado did not take" in x]


def reheat_of(rig):
    last = rig.manager.controller.last_reheat
    return None if last is None else (hm(last.stopped_ts), last.stop_reason.value, last.kind)


# ----------------------------------------------------------------------
# MAJOR 1: a Tado error at a run time does not cost the run
# ----------------------------------------------------------------------


# (outage minutes from 06:55, variant) -> (the switch-on that landed, switch-ons sent)
OUTAGES = {
    (15, "available"): ("07:14:00", 7),
    (45, "available"): ("07:44:00", 13),
    (180, "available"): ("09:59:00", 40),
    (15, "unavailable_after_first_call"): ("07:15:00", 2),
    (45, "unavailable_after_first_call"): ("07:45:00", 2),
    (180, "unavailable_after_first_call"): ("10:00:00", 2),
    (15, "unavailable_before"): ("07:15:00", 1),
    (45, "unavailable_before"): ("07:45:00", 1),
    (180, "unavailable_before"): ("10:00:00", 1),
}


@e2e
class TestATadoOutageAtARunTime:
    @pytest.mark.parametrize(("minutes", "variant"), list(OUTAGES))
    @aio
    async def test_the_reheat_runs_as_soon_as_tado_takes_it(self, monkeypatch, minutes, variant):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        end = utc(5, 6, 55) + minutes * 60
        if variant == "unavailable_before":
            await house.run_to(utc(5, 6, 55))
            rig.set_zone_available(False)
        else:
            fail_unlanded(rig, end)
            if variant == "unavailable_after_first_call":
                # The real sequence: the write raises, the refresh 30 s later
                # fails too, and the entity goes unavailable.
                await house.run_to(utc(5, 7, 0, 40))
                rig.set_zone_available(False)
        if minutes >= 45:
            await house.run_to(utc(5, 7, 30))
            assert FAILING in rig.hass.issues                 # visible while owed
            assert rig.manager.controller.run is not None
        await house.run_to(end)
        if variant != "available":
            rig.set_zone_available(True)
        await house.run_to(utc(5, 13, 0))
        landed, sent = OUTAGES[(minutes, variant)]
        times = starts_at(rig)
        assert len(times) == sent and times[-1] == landed
        assert times[0] == ("07:00:00" if variant != "unavailable_before" else landed)
        assert len(rig.stops()) == 1
        reheat = reheat_of(rig)
        assert reheat is not None and reheat[1] == "cut_out" and reheat[2] == "anchor"
        assert hm(rig.stops()[0][0]) > landed                 # the reheat after the landing
        assert FAILING not in rig.hass.issues and rig.manager.controller_warnings() == []

    @aio
    async def test_the_line_says_tado_did_not_take_it_and_until_when(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        fail_unlanded(rig, utc(5, 9, 0))
        await rig.cool(30 * 60)                               # 07:20
        assert any("Tado did not take it (the zone shows no heat after the call: Tado API "
                   "error 500); trying again" in x for x in lines(rig))
        assert any("Hot water switch-on keeps failing: trying every 5 min until 12:30 (Tado "
                   "did not take the switch-on)" in x for x in lines(rig))
        # Each try is not a new "may have landed" line.
        assert sum("it may have landed" in x for x in lines(rig)) == 1

    @pytest.mark.parametrize("kind", ["crash", "clean"])
    @pytest.mark.parametrize("at_s", [960, 1150])
    @aio
    async def test_a_restart_while_owed_keeps_the_run(self, monkeypatch, kind, at_s):
        """The review's probe: Tado back at 07:16 (or 07:19), Home Assistant
        restarted then: the run is still owed and lands."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 55))
        house = House(rig, need_s=1500)
        fail_unlanded(rig, utc(5, 7, 0) + at_s)
        await house.run_to(utc(5, 7, 0) + at_s)
        assert rig.manager.controller._run.unlanded >= 5
        if kind == "crash":
            await rig.crash()
        else:
            await rig.ha_restart()
        house.rig = rig
        await house.run_to(utc(5, 9, 0))
        reheat = reheat_of(rig)
        assert reheat is not None and reheat[1] == "cut_out"
        assert rig.manager.controller_warnings() == []

    @pytest.mark.parametrize("variant", ["unavailable", "available"])
    @aio
    async def test_a_restart_long_after_the_first_try_keeps_the_run(self, monkeypatch, variant):
        """Nothing landed, so no Tado timer runs: a restart more than 75 min
        after the run began does not end it "at its cap" (it did, and the
        anchor was lost, for a run whose switch-on could not be sent)."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        if variant == "unavailable":
            await house.run_to(utc(5, 6, 55))
            rig.set_zone_available(False)
        else:
            fail_unlanded(rig, utc(5, 10, 0))
        await house.run_to(utc(5, 8, 30))
        await rig.crash()
        house.rig = rig
        if variant == "unavailable":
            assert any("whose switch-on Tado has not taken yet: trying again until 12:30" in x
                       for x in lines(rig))
        await house.run_to(utc(5, 10, 0))
        rig.set_zone_available(True)
        await house.run_to(utc(5, 11, 0))
        reheat = reheat_of(rig)
        assert reheat is not None and reheat[1:] == ("cut_out", "anchor")
        assert "10:00:00" <= starts_at(rig)[-1] <= "10:05:00"

    @aio
    async def test_a_frozen_zone_is_never_taken_as_not_landed(self, monkeypatch):
        """The calls raise and the zone's state is never reported again (the
        refresh writes nothing): nothing proves the switch-ons did not land,
        so the run keeps the rules for a switch-on that may have landed:
        bounded, kept, warned."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        rig.never_shows = True
        fail_unlanded(rig, utc(5, 7, 45))
        await rig.cool(50 * 60)                               # 07:40
        assert owed_lines(rig) == []
        assert len(rig.starts()) <= CFG.switch_on_max_sends
        assert rig.manager.controller.run is None             # ended by its own rules
        assert "switch_on_unconfirmed" in rig.manager.controller_warnings()
        assert FAILING in rig.hass.issues


class TestTheOwedPathOnTheController:
    def test_an_ok_answer_closes_the_owed_path(self):
        """A switch-on answered ``ok`` was taken by Tado: a zone that then
        shows no heat is a state that lies, not proof (round 3's rules)."""
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.fresh = True
        b.run_to(T(8, 7, 6))
        assert b.c._run.any_ok and b.c._run.unlanded == 0 and b.c._run.live
        assert b.reasons == ["anchor", "verify_resend"]       # after the lag, not owed
        assert not b.lines_with("Tado did not take")

    def test_a_state_reported_before_the_answer_proves_nothing(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.state_ts = T(8, 6, 0)                       # never reported since
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 7, 4))
        assert b.c._run.live and b.c._run.unlanded == 0 and b.reasons == ["anchor"]
        b.state_ts = T(8, 7, 4, 30)                   # a refresh after the answer
        b.step()
        assert b.c._run.unlanded == 1 and b.reasons == ["anchor", "retry"]

    def test_unavailable_is_proof_and_its_tries_are_not_sent(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN] + [(False, "unavailable")] * 50
        b.run_to(T(8, 7, 0))
        b.unavailable = True
        b.run_to(T(8, 7, 30))
        run = b.c._run
        assert run.unlanded == 1 and not run.live and run.attempts > 0
        assert "switch_on_failed" in b.c.warnings and "switch_on_not_taken" in b.c.warnings

    def test_the_bound_gives_the_run_up_with_one_warning(self):
        b = FreshBench(T(8, 6, 50), cfg=cfg_with(owed_max_sends=3), answer_shows=False)
        b.fresh = True
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 7, 10))
        assert b.reasons == ["anchor", "retry", "retry", "switch_on_given_up"]
        (line,) = b.lines_with("Tado did not take any of")
        assert isinstance(line, C.WarningLine) and "3 tries since 07:00: run given up" in line
        assert b.finished[-1].stop_reason is Reason.COMMAND_FAILED
        assert "switch_on_not_taken" in b.c.warnings         # the repair stays
        assert b.c.consecutive_failed_runs == 1

    def test_the_deadline_gives_the_run_up(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.fresh = True
        b.answers = [UNKNOWN] * 200
        b.run_to(T(8, 12, 40))
        assert b.reasons[-1] == "switch_on_given_up"
        given_up = [ts for ts, c in b.commands if c.reason == "switch_on_given_up"]
        # The 12:29 try's answer is proved not taken at 12:30, and the next
        # (12:34) would be past the deadline (12:30, 90 min before 14:00).
        assert dt.datetime.fromtimestamp(given_up[0], dt.UTC).strftime("%H:%M") == "12:30"
        tries = b.reasons.count("anchor") + b.reasons.count("retry")
        assert tries == 5 + (12 * 60 + 30 - (7 * 60 + 4)) // 5     # the pace, to 12:29
        assert tries <= CFG.owed_max_sends
        assert "switch_on_not_taken" in b.c.warnings          # the repair stays
        assert len(b.lines_with("run given up")) == 1

    def test_the_bound_covers_the_longest_deadline_at_the_slow_pace(self):
        cfg = CFG
        first = int(cfg.command_retry_for_s // cfg.command_retry_s)
        slow = int(cfg.scheduled_retry_max_s // cfg.command_retry_slow_s)
        assert cfg.owed_max_sends == first + slow == 77

    def test_the_owed_state_is_saved(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.fresh = True
        b.answers = [UNKNOWN] * 20
        b.run_to(T(8, 7, 2, 30))
        run = b.c._run
        assert run.unlanded == 2
        new = C.HotWaterController.restore(json.loads(json.dumps(b.c.to_dict())), CFG, dt.UTC,
                                           T(8, 7, 3))
        again = new._run
        assert (again.unlanded, again.owed_until_ts, again.owed_first_ts) == (
            run.unlanded, run.owed_until_ts, run.owed_first_ts)
        assert new.switch_on_not_taken

    @pytest.mark.parametrize("kind", [Kind.ARRIVAL, Kind.VACATION_RETURN, Kind.ANCHOR])
    def test_scheduled_kinds_are_owed(self, kind):
        b = FreshBench(T(8, 8, 0), answer_shows=False)
        b.fresh = True
        b.step()
        b.answers = [UNKNOWN] * 10
        b._answer(b.c.request(kind, b.now))
        b.run_to(T(8, 8, 3))
        assert b.c._run.unlanded >= 1

    @pytest.mark.parametrize("kind", [Kind.MANUAL, Kind.FULL_CYCLE])
    def test_runs_asked_for_by_hand_keep_round_three_rules(self, kind):
        b = FreshBench(T(8, 8, 0), answer_shows=False)
        b.fresh = True
        b.step()
        b.answers = [UNKNOWN] * 10
        b._answer(b.c.request(kind, b.now))
        b.run_to(T(8, 8, 22))
        assert b.c._run is None or b.c._run.unlanded == 0
        assert not b.lines_with("Tado did not take")
        assert b.finished[-1].stop_reason is Reason.NO_FLAME

    def test_the_kinds(self):
        assert C._SCHEDULED == {Kind.ANCHOR, Kind.EARLY, Kind.JOIN, Kind.TIMED, Kind.ARRIVAL,
                                Kind.VACATION_RETURN}

    def test_a_landing_try_starts_a_fresh_reheat(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.fresh = True
        b.answers = [UNKNOWN] * 3
        b.run_to(T(8, 7, 3))
        assert b.c._run.unlanded == 3 and b.reasons[-1] == "retry"
        # The fourth try (07:03) lands and shows.
        b.shown = True
        b.step()
        run = b.c._run
        assert run.confirmed and run.live and run.judge.started_ts == T(8, 7, 3)
        assert b.lines_with("so it landed (after 3 not taken)")
        assert "switch_on_not_taken" not in b.c.warnings


# ----------------------------------------------------------------------
# MAJOR 2: a satisfied cylinder, and a boiler that does not fire
# ----------------------------------------------------------------------


def full_cycle_bench(start, *, anchor=0, **cfg):
    """A bench whose first anchor run (``anchor``: its index; Tuesday 8 Dec is
    the full cycle's day here) is the weekly full cycle: lit a minute in, its
    first cut-out 10 min later, complete 60 min after that (fifth review MINOR
    3: only a completed full cycle makes the next run's missing flame a
    satisfied cylinder)."""
    b = Bench(start, cfg=cfg_with(full_cycle_weekday=1, full_cycle_anchor=anchor, **cfg))
    b.run_to(b.c._anchor_ts if b.c._anchor_ts is not None else start + 600)
    while b.c._run is None:
        b.step()
    assert b.c._run.full_cycle
    b.burn(60, flow=60.0, ret=45.0)
    b.cut_out(600)
    done = b.now + CFG.full_cycle_cap_after_cutout_s
    b.run_to(done)
    assert b.c.last_full_cycle_ts == b.c.last_reheat.stopped_ts == done
    return b


def no_alarm(rig):
    issues = set(rig.hass.issues)
    assert not issues, issues
    assert not rig.hass.notifications
    assert rig.manager.problem_reason() is None


@e2e
class TestASatisfiedCylinder:
    @aio
    async def test_i_sunday_full_cycle_then_satisfied_then_a_reheat(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(6, 6, 50))       # a Sunday
        house = House(rig)
        await house.run_to(utc(6, 13, 0), check=lambda: no_alarm(rig))
        assert rig.manager.controller.last_full_cycle_ts is not None
        reheat = rig.manager.controller.last_reheat.stopped_ts
        await house.run_to(utc(6, 20, 0), check=lambda: no_alarm(rig))
        assert [(hm(a), hm(b)) for a, b in heat_spans(rig)][1] == ("14:00:00", "14:20:00")
        assert any("the cylinder did not ask for heat (full cycle 6 h " in x
                   and x.endswith("min ago): nothing to do") for x in lines(rig))
        c = rig.manager.controller
        assert c.last_reheat.stopped_ts == reheat                   # not a reheat
        assert c.satisfied_today == 1 and hm(c.last_satisfied_ts) == "14:20:00"
        assert c.buffer_lockout_until is None
        runs = rig.manager.stats.runs()
        assert runs[-1]["outcome"] == "satisfied" and not runs[-1]["counts_as_reheat"]
        assert rig.entity.extra_state_attributes["satisfied_runs_today"] == 1
        house.drain()
        await house.run_to(utc(7, 6, 0), check=lambda: no_alarm(rig))
        assert reheat_of(rig)[1] == "cut_out" and reheat_of(rig)[0].startswith("21:1")

    @aio
    async def test_ii_a_boiler_that_dies_is_found(self, monkeypatch):
        """Fifth review MINOR 3: an ordinary run stops at about 53-55 °C, under
        the cylinder's thermostat (60-65 °C), so the run after it always asks
        for heat: one with the zone on and no flame is the boiler's at once.
        The first sign of a boiler that dies at 10:00 after a good 07:00 run
        is the 14:00 run's end at 14:20 (until the fifth review, 14:20 read as
        satisfied and the first sign came at 21:20)."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig)
        await house.run_to(utc(5, 10, 0))
        assert reheat_of(rig)[1] == "cut_out" and reheat_of(rig)[0] < "07:20"
        reheat = rig.manager.controller.last_reheat.stopped_ts
        house.lights = False                          # the boiler dies at 10:00
        house.drain()
        await house.run_to(utc(5, 14, 19, 30), check=lambda: no_alarm(rig))
        await house.run_to(utc(5, 14, 21))
        assert rig.manager.controller.last_run_result == "no_flame"
        assert NO_FLAME in rig.hass.issues and FAILING not in rig.hass.issues
        assert "no_flame" in rig.manager.problem_reason()
        assert rig.manager.controller.satisfied_today == 0
        assert any("Warning: Hot water run ends: the zone switched on but the boiler did not "
                   "fire" in x for x in lines(rig))
        # The 12-hour check: from the 07:1x reheat (no satisfied run counts).
        await house.run_to(reheat + 12 * 3600 - 60)
        assert NOTE not in rig.hass.notifications and NO_REHEAT not in rig.hass.issues
        await house.run_to(reheat + 12 * 3600 + 60)
        assert NOTE in rig.hass.notifications and NO_REHEAT in rig.hass.issues
        await house.run_to(utc(6, 8, 0))              # Sunday 07:00 finds no flame again
        assert {NO_FLAME, NO_REHEAT} <= set(rig.hass.issues) and FAILING not in rig.hass.issues
        assert rig.manager.controller.satisfied_today == 0
        house.lights = True                           # mended: the next real reheat clears
        await house.run_to(utc(6, 17, 0))
        assert reheat_of(rig)[1] in ("cut_out", "full_cycle_cap", "full_cycle_done")
        assert NO_FLAME not in rig.hass.issues and NO_REHEAT not in rig.hass.issues
        assert NOTE not in rig.hass.notifications

    @aio
    async def test_iii_three_runs_with_no_flame_never_say_commands_failing(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, lights=False)

        def no_command_alarm():
            assert FAILING not in rig.hass.issues

        await house.run_to(utc(5, 22, 0), check=no_command_alarm)
        assert len(rig.starts()) == 3 and len(rig.stops()) == 3
        assert NO_FLAME in rig.hass.issues
        c = rig.manager.controller
        assert c.consecutive_failed_runs == 0 and "runs_failing" not in c.warnings
        assert [r["outcome"] for r in rig.manager.stats.runs()] == ["no_flame"] * 3

    @aio
    async def test_iv_the_now_button_right_after_a_satisfied_run(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(6, 6, 50))       # Sunday's full cycle
        house = House(rig)
        await house.run_to(utc(6, 14, 30))
        assert rig.manager.controller.last_run_result == "satisfied"
        started, why = await rig.manager.async_request_run(False)
        assert started, why                           # not refused: not a reheat
        await house.run_to(utc(6, 20, 0), check=lambda: no_alarm(rig))
        assert any("the cylinder did not ask for heat (it did not at 14:20 either)" in x
                   for x in lines(rig))
        c = rig.manager.controller
        assert hm(c.last_satisfied_ts) == "14:20:00"  # not a second proof
        assert c.last_run_result == "satisfied" and c.satisfied_today == 2
        # The next scheduled run with no flame is the boiler's warning.
        await house.run_to(utc(6, 21, 21))
        assert NO_FLAME in rig.hass.issues

    @pytest.mark.parametrize("kind", ["crash", "clean", "reload"])
    @aio
    async def test_v_a_restart_keeps_not_two_in_a_row(self, monkeypatch, kind):
        rig = await Rig.create(monkeypatch, start=utc(6, 6, 50))       # Sunday's full cycle
        house = House(rig)
        await house.run_to(utc(6, 15, 0))
        await {"crash": rig.crash, "clean": rig.ha_restart, "reload": rig.restart}[kind]()
        house.rig = rig
        c = rig.manager.controller
        assert c.last_run_result == "satisfied" and hm(c.last_satisfied_ts) == "14:20:00"
        await house.run_to(utc(6, 21, 21))
        assert NO_FLAME in rig.hass.issues

    def test_vi_a_save_from_the_previous_build_loads_with_safe_defaults(self):
        b = Bench(T(8, 6, 50))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)
        b.run_to(T(8, 8, 0))
        saved = json.loads(json.dumps(b.c.to_dict()))
        for key in ("switch_on_not_taken", "no_flame", "last_run_result", "last_satisfied_ts",
                    "satisfied_today", "satisfied_total"):
            saved.pop(key)
        new = C.HotWaterController.restore(saved, CFG, dt.UTC, T(8, 8, 1))
        assert new.take_notes() == []
        assert new.last_run_result == "reheat" and new.last_satisfied_ts is None
        assert not new.no_flame and not new.switch_on_not_taken and new.satisfied_today == 0
        # With a failed run since (or no reheat), a run with no flame is judged on its own.
        saved["consecutive_failed_runs"] = 1
        assert C.HotWaterController.restore(saved, CFG, dt.UTC, T(8, 8, 1)).last_run_result is None

    def test_vi_a_run_saved_by_the_previous_build_keeps_round_three_rules(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 1))
        saved = json.loads(json.dumps(b.c.to_dict()))
        for key in ("last_answer_ts", "any_ok", "owed_until_ts", "unlanded", "owed_first_ts",
                    "owed_slow_noted", "heat_at_send", "stale_auto_ts", "confirmed_by",
                    "no_flame_outcome", "blind"):
            saved["run"].pop(key)
        new = C.HotWaterController.restore(saved, CFG, dt.UTC, T(8, 7, 1))
        assert new._run.live and new._run.any_ok and new._run.unlanded == 0

    def test_a_satisfied_run_is_not_a_reheat_for_the_gap_or_the_lockout(self):
        b = full_cycle_bench(T(8, 6, 50))             # 07:00 full cycle, complete 08:11
        b.run_to(T(8, 14, 21))
        assert b.finished[-1].outcome == "satisfied"
        assert b.c.last_reheat.stopped_ts == T(8, 8, 11)
        assert b.c.buffer_lockout_until is None and "no_flame" not in b.c.warnings
        # The 12-hour check counts it once: 14:20 + 12 h.
        b.run_to(T(9, 2, 19))
        assert "no_reheat" not in b.c.warnings_at(T(9, 2, 19))
        assert "no_reheat" in b.c.warnings_at(T(9, 2, 21))

    def test_a_satisfied_run_needs_a_full_cycle_of_the_last_nine_hours(self):
        b = full_cycle_bench(T(8, 6, 50))
        b.run_to(T(8, 14, 21))
        assert b.finished[-1].outcome == "satisfied"
        # The 21:00 full cycle (complete 22:11), then 07:00 (9 h 9 min).
        b2 = full_cycle_bench(T(8, 20, 50), anchor=2)
        b2.run_to(T(9, 7, 21))
        assert b2.finished[-1].outcome == "no_flame"

    def test_never_two_satisfied_runs_in_a_row_even_within_the_age(self):
        """Anchors 3 h apart: 10:00 is satisfied (a full cycle 2 h before),
        13:00 has a full cycle of the last 9 h too, but the run before it was
        itself satisfied: the boiler's warning."""
        b = full_cycle_bench(T(8, 6, 50), anchors=("07:00", "10:00", "13:00"))
        b.run_to(T(8, 13, 21))
        assert [f.outcome for f in b.finished] == [None, "satisfied", "no_flame"]
        assert "no_flame" in b.c.warnings

    def test_a_run_never_shown_is_not_satisfied(self):
        b = full_cycle_bench(T(8, 6, 50))
        b.answer_shows = False
        b.shown = False
        b.run_to(T(8, 14, 21))
        assert b.finished[-1].outcome == "unconfirmed"
        assert b.c.consecutive_failed_runs == 1 and "no_flame" not in b.c.warnings

    def test_the_satisfied_run_hands_the_zone_back_after_twenty_minutes(self):
        b = full_cycle_bench(T(8, 6, 50))
        b.run_to(T(8, 14, 30))
        assert b.finished[-1].outcome == "satisfied"
        on_ts = [ts for ts, c in b.commands if c.reason == "anchor"][-1]
        off_ts = [ts for ts, c in b.commands if c.reason == "no_flame"][-1]
        assert off_ts - on_ts == 2 * CFG.no_flame_s
        assert b.reasons[-2:] == ["anchor", "no_flame"]    # no second switch-on


# ----------------------------------------------------------------------
# MINOR 1: a flame confirms only within a few minutes of a switch-on
# ----------------------------------------------------------------------


class TestAFlameConfirmsOnlyNearASend:
    def _button(self):
        # The zone's state says nothing (no re-send at the verify), so the
        # run's only switch-on is the one at 09:01.
        b = FreshBench(T(8, 9, 0), answer_shows=False, shown=None)
        b.step()
        b.answers = [UNKNOWN]
        b._answer(b.c.request(Kind.MANUAL, b.now))
        return b

    def test_a_flame_lit_long_after_the_send_is_another_callers(self):
        b = self._button()
        b.run_to(T(8, 9, 6))
        b.burn(60, flow=60.0, ret=45.0)               # lit at 09:07, 7 min after the send
        assert not b.c._run.confirmed

    def test_a_flame_lit_soon_after_the_send_confirms(self):
        b = self._button()
        b.burn(90, flow=60.0, ret=45.0)               # lit 1.5 min after the send
        assert b.c._run.confirmed and b.c._run.confirmed_by == "flame"

    def test_not_while_a_known_zone_calls(self):
        b = self._button()
        b.burn(90, flow=60.0, ret=45.0, zones=frozenset({"living"}))
        assert not b.c._run.confirmed

    def test_a_flame_near_a_switch_on_proved_not_taken_is_another_callers(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN] * 3
        b.run_to(T(8, 7, 0, 30))
        b.state_ts = T(8, 7, 0, 30)                   # reported after the answer: no heat
        b.step()                                      # 07:01:30: owed, tried again
        b.state_ts = T(8, 7, 1, 45)
        b.step(30)                                    # 07:02: the 07:01:30 try not taken
        assert b.c._run.owed and b.c._run.unlanded == 2
        b.burn(0, flow=60.0, ret=45.0)                # the hall thermostat's burn
        assert not b.c._run.confirmed

    def test_the_window(self):
        assert CFG.flame_confirm_s == 300.0


# ----------------------------------------------------------------------
# MINOR 5: heat already shown when a switch-on goes out is not its own
# ----------------------------------------------------------------------


class TestStaleHeat:
    def _after_a_stop(self, h=6, **state):
        """A button run that found no flame, handed back at h:59; the zone
        still shows its heat (the hand-back's lag)."""
        b = FreshBench(T(8, h, 38), **state)
        b.step()
        b._answer(b.c.request(Kind.MANUAL, b.now))   # h:39
        b.run_to(T(8, h, 59, 30))
        assert b.reasons == ["manual", "no_flame"]
        b.shown = True                                # stale: the auto has not shown
        return b

    def test_an_anchor_that_lands_is_confirmed_only_after_the_lag(self):
        b = self._after_a_stop()
        b.run_to(T(8, 7, 0, 30))
        assert b.reasons[-1] == "anchor" and b.c._run.heat_at_send
        b.run_to(T(8, 7, 4, 30))
        assert not b.c._run.confirmed and not b.lines_with("so it landed")
        b.run_to(T(8, 7, 5, 30))
        assert b.c._run.confirmed and b.c._run.confirmed_by == "zone"
        assert b.reasons[-1] == "anchor"              # nothing sent over the heat

    def test_an_anchor_seen_off_then_on_is_confirmed_at_once(self):
        b = self._after_a_stop()
        b.run_to(T(8, 7, 0, 30))
        b.step(shown=False, off_seen=b.now)
        b.step(shown=True)
        assert b.c._run.confirmed

    def test_an_anchor_that_does_not_land_is_owed_not_confirmed(self):
        b = self._after_a_stop()
        b.answers = [UNKNOWN] * 5
        b.run_to(T(8, 7, 0, 30))
        assert not b.c._run.confirmed
        b.fresh = True
        b.step(shown=False, off_seen=b.now)           # the hand-back shows at last
        assert not b.c._run.confirmed and b.c._run.unlanded == 1
        assert not b.lines_with("so it landed")

    def test_a_buffer_does_not_start_over_stale_heat(self):
        b = self._after_a_stop(h=9, zones=frozenset({"living"}))
        from tests.test_hotwater_controller import out
        b.step(events=[out(b.now + 30)], episodes={"living": 1})
        assert b.reasons[-1] != "buffer"
        b.step(shown=False, off_seen=b.now + 60)
        b.step(events=[out(b.now + 30)], episodes={"living": 2})
        assert b.c._run is not None and b.c._run.kind is Kind.BUFFER
        assert not b.c._run.heat_at_send


@e2e
class TestStaleHeatThroughTheManager:
    async def _stopped(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        house = House(rig, need_s=600)
        await rig.manager.async_request_run(False)
        await house.run_to(utc(5, 8, 30))
        assert len(rig.stops()) == 1
        # The zone still shows heat for a minute after the hand-back.
        rig.hass.put(WATER_HEATER, "heat", {})
        rig.manager._sync_water_heater(rig.clock.now)
        return rig, house

    @aio
    async def test_a_button_20_s_after_a_stop_that_does_not_land(self, monkeypatch):
        rig, house = await self._stopped(monkeypatch)
        fail_unlanded(rig, utc(5, 10, 0))
        await rig.advance(20)
        started, why = await rig.manager.async_request_run(False)
        assert started, why
        await house.run_to(utc(5, 8, 31))
        rig._show_heater(emit=True)                   # the hand-back shows
        await house.run_to(utc(5, 9, 30))
        assert not any("so it landed" in x for x in lines(rig))
        assert "switch_on_unconfirmed" in rig.manager.controller_warnings()
        assert FAILING in rig.hass.issues

    @aio
    async def test_a_button_20_s_after_a_stop_that_lands(self, monkeypatch):
        rig, house = await self._stopped(monkeypatch)
        house.drain()
        await rig.advance(20)
        started, why = await rig.manager.async_request_run(False)
        assert started, why
        await house.run_to(utc(5, 9, 30))
        last = rig.manager.controller.last_reheat
        assert last is not None and last.kind == "manual" and hm(last.started_ts) > "08:30"
        assert rig.manager.controller_warnings() == []


# ----------------------------------------------------------------------
# MINOR 6: the water heater serves the native temperature API
# ----------------------------------------------------------------------

_OLD = (
    "temperature_unit", "_attr_temperature_unit",
    "current_temperature", "_attr_current_temperature",
    "target_temperature", "_attr_target_temperature",
    "target_temperature_high", "_attr_target_temperature_high",
    "target_temperature_low", "_attr_target_temperature_low",
)


@e2e
class TestTheNativeTemperatureAPI:
    def test_no_class_of_the_water_heater_provides_the_old_names(self):
        base = sys.modules["homeassistant.components.water_heater"].WaterHeaterEntity
        for klass in water_heater.RoomstatHotWater.__mro__:
            if klass is base:
                break
            assert not set(_OLD) & set(vars(klass)), klass.__name__
            assert not {"state", "state_attributes"} & set(vars(klass)), klass.__name__
        assert water_heater.RoomstatHotWater._attr_native_temperature_unit == "°C"

    @pytest.mark.parametrize("name", _OLD)
    def test_the_harness_refuses_the_old_names(self, name):
        base = sys.modules["homeassistant.components.water_heater"].WaterHeaterEntity
        with pytest.raises(TypeError, match="deprecated water heater"):
            type("Old", (base,), {name: None})

    @aio
    async def test_the_state_and_attributes_written_with_no_temperature(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        state, attrs = rig.entity.written_state()
        assert state == "auto"
        assert attrs["temperature"] is None and attrs["current_temperature"] is None
        assert attrs["target_temp_high"] is None and attrs["target_temp_low"] is None
        assert attrs["min_temp"] == 43.3 and attrs["max_temp"] == 60.0
        assert attrs["operation_list"] == ["auto", "off"]
        assert attrs["operation_mode"] == "auto" and attrs["away_mode"] == "off"
        assert attrs["temperature_unit"] == "°C"
        await rig.manager.async_set_vacation(True)
        assert rig.entity.written_state()[1]["away_mode"] == "on"
        await rig.manager.async_set_mode("off")
        assert rig.entity.written_state()[0] == "off"
        assert rig.entity.last_written[0] == "off"   # every write reads the base


# ----------------------------------------------------------------------
# MINOR 7: a Store file from a newer Roomstat is copied aside as a file
# ----------------------------------------------------------------------


@e2e
class TestANewerStoreFile:
    @aio
    async def test_the_copy_is_replaced_not_appended(self, monkeypatch, caplog):
        key = hw_entity.STATE_STORE_KEY
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.write_storage_file(key, 2, 0, {"first": True})
        with caplog.at_level(logging.WARNING):
            await rig.build()
        warnings = [r for r in caplog.records if "newer version of Roomstat" in r.getMessage()]
        assert len(warnings) == 1
        assert sum("newer version of Roomstat" in x for x in lines(rig)) == 1
        # Another downgrade later, with Home Assistant down (no save between).
        rig.hass.write_storage_file(key, 3, 0, {"second": True})
        await rig.crash()
        path = rig.hass.config.path(".storage", key + hw_entity.NEWER_SUFFIX)
        with open(path, encoding="utf-8") as handle:
            kept = json.load(handle)
        assert kept["version"] == 3 and kept["data"] == {"second": True}
        assert not os.path.exists(path + ".tmp")

    @aio
    async def test_the_copy_goes_with_the_entry(self, monkeypatch):
        key = hw_entity.STORE_KEY
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.write_storage_file(key, 2, 0, {"future": 1})
        await rig.build()
        path = rig.hass.config.path(".storage", key + hw_entity.NEWER_SUFFIX)
        assert os.path.exists(path)
        await hw_entity.async_remove_hot_water_data(rig.hass)
        assert not os.path.exists(path)

    @aio
    async def test_a_copy_that_cannot_be_made_still_starts(self, monkeypatch):
        key = hw_entity.STATE_STORE_KEY
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.write_storage_file(key, 2, 0, {"mode": "off"})
        os.remove(rig.hass.config.path(".storage", key))     # nothing on disk to copy
        await rig.build()
        assert rig.manager.started and rig.manager.mode == "auto"
        assert any("the newer data could not be kept" in x for x in lines(rig))

    def test_the_stub_store_raises_before_migrating_as_home_assistant(self):
        storage = sys.modules["homeassistant.helpers.storage"]
        errors = sys.modules["homeassistant.exceptions"]
        called = []

        class Probe(storage.Store):
            async def _async_migrate_func(self, *args):
                called.append(args)
                return {}

        hass = type("H", (), {"store_data": {"k": "{}"}, "store_versions": {"k": (2, 0)},
                              "delayed_saves": {}})()
        import asyncio

        with pytest.raises(errors.UnsupportedStorageVersionError):
            asyncio.run(Probe(hass, 1, "k").async_load())
        assert called == []
