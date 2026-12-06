"""The fifth review of the hot water controller (2.28.0).

- MINOR 1: the zone being unavailable is weak proof that a switch-on did not
  land (in Home Assistant 2026.11 a write can land and its zone read fail).
  A flame lit within ``flame_confirm_s`` of such a switch-on, with no zone
  calling, confirms the run: judged from that flame, booked as a reheat, and
  no second switch-on onto a full cylinder.
- MINOR 2: the "commands failing" repair clears once Tado is back and nothing
  of ours is owed, failing or waiting to be sent.
- MINOR 3: "satisfied" (the cylinder did not ask) only right after a
  completed weekly full cycle: an ordinary run stops under the cylinder's
  thermostat, so a run with the zone on and no flame after one is the
  boiler's at once.
- MINOR 4 and 6: the owner's OFF in the Tado app (the zone ``off`` with its
  overlay on) is respected: nothing is sent while it lasts; a no-heat report
  with the overlay on proves nothing.
- MINOR 5: a room's flame never confirms a run that starts on a room's load
  (early, join, buffer).
- NOTEs: an owed run's texts say what is true.

Controller tests run on the benches of ``test_hotwater_controller.py`` and
``test_hotwater_review4.py``; the rest on the simulated house
(``tests/hotwater_rig.py``) with the fourth review's boiler model (``House``).
"""
from __future__ import annotations

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import FLOW, OVERLAY, RETURN, WATER_HEATER, Rig, hw_entity, utc
from tests.test_hotwater_controller import CFG, Bench, C, Kind, Reason, T, cfg_with, on, out
from tests.test_hotwater_entity import aio, hm, lines
from tests.test_hotwater_review3 import heat_spans, starts_at
from tests.test_hotwater_review4 import (
    FAILING,
    NO_FLAME,
    UNKNOWN,
    FreshBench,
    House,
    fail_unlanded,
    full_cycle_bench,
    reheat_of,
)

NOTE = "roomstat_hot_water_no_reheat"


class SlugHouse(House):
    """The fourth review's house with the pump's slug: when our timer opens
    the zone valve the pump starts and the flow first dips (5 Dec 20:05:33:
    55.3 -> 46.3 °C in 40 s), so the flame is dated after the call, as on the
    real pipes (the observer dates a flame at the lowest reading before the
    climb; with a flat flow before it that would be before the call)."""

    def __init__(self, rig, need_s=900.0, lights=True):
        super().__init__(rig, need_s, lights)
        self._was_on = False

    async def run_to(self, ts, step=30.0, check=None):
        rig = self.rig
        while rig.clock.now < ts:
            await rig.advance_to(min(rig.clock.now + step, ts))
            if rig.own_on and self.lights and self.burnt < self.need_s:
                if not self._was_on:
                    self.flow -= 4.0                      # the pump's slug first
                    self.ret -= 6.0
                else:
                    self.burnt += step
                    self.flow = min(72.0, self.flow + (3.0 if self.flow < 66 else 0.2) * step / 20)
                    self.ret = self.flow - 14.0
            else:
                self.flow = max(40.0, self.flow - 1.0 * step / 20)
                self.ret = max(39.0, min(self.ret + 0.5, self.flow - 0.5))
            self._was_on = rig.own_on
            rig.hass.emit(FLOW, round(self.flow, 1))
            rig.hass.emit(RETURN, round(self.ret, 1))
            await rig.hass.settle()
            if check is not None:
                check()


def wrap(rig, fn):
    """Route the house's service calls through ``fn(domain, service, data,
    real)``; ``fn`` returns True when it handled the call itself."""
    real = rig.hass._call

    async def call(domain, service, data=None, blocking=False, **kw):
        if await fn(domain, service, data or {}, real):
            return
        await real(domain, service, data, blocking, **kw)

    rig.hass.services.async_call = call


def landed_then_unavailable(rig):
    """The 07:00 switch-on lands, then the Tado integration's zone read
    raises (``set_zone_overlay`` -> ``_update_zone``, HA 2026.11); Home
    Assistant never shows the heat, and Roomstat's refresh 30 s later fails:
    the zone is unavailable."""

    state = {"n": 0}

    async def fn(domain, service, data, real):
        if service == "set_water_heater_timer" and state["n"] == 0:
            state["n"] += 1
            rig.never_shows = True                        # landed, not shown
            await real(domain, service, data)
            raise hw_entity.HomeAssistantError("Error updating Tado zone 0")
        if domain == "homeassistant" and state["n"] == 1:
            state["n"] += 1
            rig.hass.service_calls.append((rig.clock.now, domain, service, dict(data)))
            rig.set_zone_available(False)
            return True
        return False

    wrap(rig, fn)


async def app_off(rig):
    """The owner switches hot water off in the Tado app: the exact live shape
    (state ``off``, the overlay sensor on, ``termination: TIMER``)."""
    rig.hass.put(OVERLAY, "on", {"termination": "TIMER"})
    rig.hass.emit(WATER_HEATER, "off", {})
    await rig.hass.settle()


async def app_off_ends(rig):
    """The app's OFF timer runs out: no overlay, the zone back on its (empty)
    schedule."""
    rig.hass.put(OVERLAY, "off", {"termination": None})
    rig.hass.emit(WATER_HEATER, "auto", {})
    await rig.hass.settle()


# ----------------------------------------------------------------------
# MINOR 1: unavailability alone is weak proof
# ----------------------------------------------------------------------


@e2e
class TestAWriteThatLandedWhileTheZoneIsUnavailable:
    @pytest.mark.parametrize("down_min", [20, 60, 90, 180])
    @aio
    async def test_the_flame_confirms_it_and_the_cut_out_ends_it(self, monkeypatch, down_min):
        """The reviewer's probe: 60 min heated unjudged and ended at the cap;
        90 min lost the reheat, sent a second switch-on onto a full cylinder at
        08:35 and raised ``hw_no_flame`` on a healthy boiler."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = SlugHouse(rig, need_s=1500)
        landed_then_unavailable(rig)
        await house.run_to(utc(5, 7, 0) + down_min * 60)
        rig.never_shows = False
        rig.set_zone_available(True)
        await house.run_to(utc(5, 13, 0))
        assert any("the boiler lit with no zone calling, so it landed (the zone went "
                   "unavailable after the call: it was its read that failed)" in x
                   for x in lines(rig))
        assert starts_at(rig) == ["07:00:00"]               # no second switch-on
        reheat = reheat_of(rig)
        assert reheat is not None and reheat[1:] == ("cut_out", "anchor")
        assert "07:2" in reheat[0]                          # the cut-out, not the cap
        c = rig.manager.controller
        assert c.last_run_result == "reheat" and not c.no_flame
        assert NO_FLAME not in rig.hass.issues
        assert FAILING not in rig.hass.issues and rig.manager.controller_warnings() == []

    def test_on_the_controller(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.unavailable = True
        b.step(30)                                         # 07:00:30: owed
        run = b.c._run
        assert run.owed and run.unavailable_sends == [T(8, 7, 0)]
        b.burn(30, flow=60.0, ret=45.0)                    # lit 07:01, 60 s after the send
        run = b.c._run
        assert run.confirmed and run.confirmed_by == "flame" and run.live
        assert run.judge.first_on_ts == T(8, 7, 1) and run.unavailable_sends == []
        assert "switch_on_not_taken" not in b.c.warnings
        b.cut_out(600)
        assert b.finished[-1].stop_reason is Reason.CUT_OUT
        assert b.finished[-1].counts_as_reheat and b.reasons == ["anchor", "cut_out"]

    def test_a_flame_after_the_window_is_another_callers(self):
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.unavailable = True
        b.answers = [(False, "unavailable")] * 50
        b.run_to(T(8, 7, 5))
        b.burn(30, flow=60.0, ret=45.0)                    # 07:05:30: 330 s after the send
        assert not b.c._run.confirmed

    def test_a_report_with_no_heat_after_the_answer_is_proof_after_all(self):
        """Unavailable first (weak), then a fresh state without heat: the
        switch-on did not land, so a flame near it is another caller's."""
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.unavailable = True
        b.answers = [(False, "unavailable")] * 50
        b.step(30)
        assert b.c._run.unavailable_sends
        b.unavailable = False
        b.state_ts = T(8, 7, 0, 50)                         # reported after the answer
        b.burn(20, flow=60.0, ret=45.0)                     # 07:00:50
        assert not b.c._run.confirmed and b.c._run.unavailable_sends == []

    def test_a_proof_by_a_report_keeps_the_flame_away(self):
        """The fourth review's rule stands: proved by a report showing no heat
        (not by unavailability), an earlier send is not confirmed by a flame."""
        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN, (False, "busy")]
        b.run_to(T(8, 7, 0, 30))
        b.state_ts = T(8, 7, 0, 30)
        b.step()                                            # 07:01:30: owed by the report
        assert b.c._run.owed and b.c._run.unavailable_sends == []
        b.burn(0, flow=60.0, ret=45.0)
        assert not b.c._run.confirmed

    def test_the_weak_sends_are_saved(self):
        import datetime as dt
        import json

        b = FreshBench(T(8, 6, 50), answer_shows=False)
        b.answers = [UNKNOWN]
        b.run_to(T(8, 7, 0))
        b.unavailable = True
        b.answers = [(False, "unavailable")] * 50
        b.step(30)
        new = C.HotWaterController.restore(json.loads(json.dumps(b.c.to_dict())), CFG, dt.UTC,
                                           T(8, 7, 1))
        assert new._run.unavailable_sends == [T(8, 7, 0)]


# ----------------------------------------------------------------------
# MINOR 2: the commands repair clears once Tado is back
# ----------------------------------------------------------------------


@e2e
class TestTheCommandsRepairClearsWhenTadoIsBack:
    @aio
    async def test_the_reviewers_timeline(self, monkeypatch):
        """Unavailable 07:05-09:30 in a confirmed run: the hand-back could not
        be sent (shown), given up at 08:15 when Tado's timer ends it; Tado back
        at 09:30.  The repair stayed until the next command at 14:00."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        await house.run_to(utc(5, 7, 5))
        rig.set_zone_available(False)
        await house.run_to(utc(5, 8, 0))
        assert FAILING in rig.hass.issues                     # the auto cannot be sent
        await house.run_to(utc(5, 9, 29))
        assert FAILING in rig.hass.issues and rig.manager.consecutive_command_failures >= 3
        assert "commands_failing" in rig.manager.problem_reason()
        rig.set_zone_available(True)
        await house.run_to(utc(5, 9, 32))
        assert FAILING not in rig.hass.issues
        assert rig.manager.consecutive_command_failures == 0
        assert rig.manager.problem_reason() is None
        await house.run_to(utc(5, 14, 40))
        assert starts_at(rig)[-1] == "14:00:00" and FAILING not in rig.hass.issues

    @aio
    async def test_a_failure_that_goes_on_still_shows(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        await house.run_to(utc(5, 7, 5))
        rig.set_zone_available(False)
        await house.run_to(utc(5, 14, 30))
        assert FAILING in rig.hass.issues and rig.manager.consecutive_command_failures >= 3
        assert "commands_failing" in rig.manager.problem_reason()

    @aio
    async def test_not_while_a_run_is_still_failing(self, monkeypatch):
        """The zone unavailable at 07:00: the switch-on cannot be sent (tries
        at 07:00-07:05, then 07:10).  Back at 07:07:30, the run's switch-on
        is still waiting: the repair stays until it has gone out."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        await house.run_to(utc(5, 6, 55))
        rig.set_zone_available(False)
        await house.run_to(utc(5, 7, 7, 30))
        rig.set_zone_available(True)
        await house.run_to(utc(5, 7, 9, 30))
        assert rig.manager.consecutive_command_failures >= 3
        assert not rig.manager.controller.commands_settled
        assert "commands_failing" in rig.manager.problem_reason()
        assert FAILING in rig.hass.issues
        await house.run_to(utc(5, 7, 12))
        assert starts_at(rig) == ["07:10:00"]
        assert rig.manager.consecutive_command_failures == 0
        assert FAILING not in rig.hass.issues

    @aio
    async def test_not_while_a_run_is_owed(self, monkeypatch):
        """Owed (the call raised, then the zone went unavailable): back between
        two tries, the owed run is not settled until a try goes out."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        fail_unlanded(rig, utc(5, 7, 0, 10))
        await house.run_to(utc(5, 7, 0, 40))
        rig.set_zone_available(False)
        await house.run_to(utc(5, 7, 7, 30))
        assert rig.manager.controller._run.owed
        rig.set_zone_available(True)
        await house.run_to(utc(5, 7, 9, 30))
        assert rig.manager.consecutive_command_failures >= 3
        assert not rig.manager.controller.commands_settled
        await house.run_to(utc(5, 7, 12))
        assert rig.manager.consecutive_command_failures == 0
        assert rig.manager.controller._run.confirmed

    def test_settled_on_the_controller(self):
        b = Bench(T(8, 6, 50))
        b.run_to(T(8, 6, 59))
        assert b.c.commands_settled                          # idle
        b.answers = [(False, "unavailable")]
        b.step()                                             # 07:00: not sent
        assert not b.c.commands_settled
        b.step()                                             # 07:01: sent
        assert b.c.commands_settled
        b.step()                                             # 07:02: shown
        assert b.c._run.confirmed and b.c.commands_settled
        b.auto_answer = False
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)                                       # the auto is out, no answer
        assert not b.c.commands_settled
        b.answer(True)
        assert b.c.commands_settled


# ----------------------------------------------------------------------
# MINOR 3: "satisfied" only right after a completed full cycle
# ----------------------------------------------------------------------


class TestSatisfiedOnlyAfterAFullCycle:
    def test_after_an_ordinary_reheat_no_flame_is_the_boilers(self):
        b = Bench(T(8, 6, 50))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.cut_out(600)                                # 07:11 ordinary reheat (53-55 °C)
        b.run_to(T(8, 14, 21))
        assert b.finished[-1].outcome == "no_flame"
        assert b.c.no_flame and "no_flame" in b.c.warnings
        assert b.c.last_run_result == "no_flame" and b.c.satisfied_today == 0
        assert b.c.last_satisfied_ts is None
        (line,) = b.lines_with("the boiler did not fire")
        assert isinstance(line, C.WarningLine)
        assert not b.lines_with("did not ask for heat")
        assert b.reasons[-2:] == ["anchor", "no_flame"]      # no second switch-on

    def test_after_a_full_cycle_it_is_satisfied(self):
        b = full_cycle_bench(T(8, 6, 50))
        b.run_to(T(8, 14, 21))
        assert b.finished[-1].outcome == "satisfied" and not b.c.no_flame
        assert b.lines_with("the cylinder did not ask for heat (full cycle 6 h 9 min ago)")

    @aio
    async def test_the_reviewers_worst_case_is_found_at_the_next_run(self, monkeypatch):
        """The boiler dies at 14:30 after a real 14:00 reheat: until the fifth
        review 21:00 read as satisfied and the first sign came at 07:20 the
        next day (17 h); now the 21:00 run's end at 21:20."""
        rig = await _rig(monkeypatch)
        house = House(rig, need_s=900)
        await house.run_to(utc(5, 13, 0))
        house.drain(900)
        await house.run_to(utc(5, 14, 30))
        assert reheat_of(rig)[0].startswith("14:")
        house.lights = False
        house.drain(900)
        await house.run_to(utc(5, 21, 19, 30))
        assert NO_FLAME not in rig.hass.issues
        await house.run_to(utc(5, 21, 21))
        assert NO_FLAME in rig.hass.issues and FAILING not in rig.hass.issues


async def _rig(monkeypatch, start=None):
    return await Rig.create(monkeypatch, start=utc(5, 6, 50) if start is None else start)


# ----------------------------------------------------------------------
# MINOR 5: a room's flame never confirms a run that starts on a room's load
# ----------------------------------------------------------------------


def _room_load_run(kind):
    """A run of ``kind`` (early, join, buffer) whose switch-on the zone does
    not show; the room's burn is lit 2 min after the send while its zone
    reads 0 % (Tado's heating % lags the valve), so no zone is calling."""
    b = FreshBench(T(8, 6, 30), answer_shows=False, zones=frozenset({"living"}))
    if kind is Kind.EARLY:
        b.step(events=[out(b.now + 30)], episodes={"living": 1})
    elif kind is Kind.JOIN:
        b.run_to(T(8, 6, 46))
        b.step(lit=True, flame_on=T(8, 6, 43), firing=240.0)
    else:
        b.c = C.HotWaterController(CFG, b.tz)
        b.now = T(8, 9, 0)
        b.step(events=[out(b.now + 30)], episodes={"living": 1})
    run = b.c._run
    assert run is not None and run.kind is kind and run.live and not run.confirmed, b.text()
    send = run.first_sent_ts
    b.step(60, events=[out(b.now + 60, fast=True)], lit=False, firing=None)
    b.step(60, events=[on(send + 120)], lit=True, flame_on=send + 120, zones=frozenset())
    return b


class TestARoomsFlameNeverConfirmsARoomLoadRun:
    @pytest.mark.parametrize("kind", [Kind.EARLY, Kind.JOIN, Kind.BUFFER])
    def test_not_confirmed_by_the_flame(self, kind):
        # (A buffer run is still on here: its end for "no room calls" waits
        # for the hold, 240 s, since 2.28.1.)
        b = _room_load_run(kind)
        run = b.c._run
        assert run is not None and not run.confirmed and run.confirmed_by is None

    def test_an_anchor_with_the_same_flame_is_confirmed(self):
        """The same picture on a run that does not start on a room's load:
        confirmed (so the test above is the room-load rule's, not the
        window's or the zones')."""
        b = FreshBench(T(8, 6, 58), answer_shows=False)
        b.run_to(T(8, 7, 0))
        send = b.c._run.first_sent_ts
        b.step(60, events=[on(send + 120)], lit=True, flame_on=send + 120)
        b.step(60)
        assert b.c._run.confirmed and b.c._run.confirmed_by == "flame"


# ----------------------------------------------------------------------
# MINOR 4 and 6: the owner's OFF in the Tado app, and what counts as proof
# ----------------------------------------------------------------------


class OverlayBench(FreshBench):
    """The bench with the zone's overlay sensor (``overlay``: on, off or None)
    and the app's OFF (``app_off``: the zone ``off`` with its overlay on)."""

    def __init__(self, start, **state):
        self.overlay = False
        self.app_off = False
        super().__init__(start, **state)

    def inputs(self, events=()):
        inp = super().inputs(events)
        overlay = True if self.app_off else self.overlay
        return C.ControllerInputs(**{**inp.__dict__, "tado_overlay_on": overlay,
                                     "tado_held_off": self.app_off,
                                     "tado_heat_shown": False if self.app_off else inp.tado_heat_shown})


class TestTheAppsOffOnTheController:
    def test_an_anchor_in_it_waits_and_starts_when_it_ends(self):
        b = OverlayBench(T(8, 6, 40), app_off=True)
        b.run_to(T(8, 7, 30))
        assert b.commands == []
        run = b.c._run
        assert run is not None and run.kind is Kind.ANCHOR and run.held_since == T(8, 7, 0)
        assert b.c.phase is C.Phase.TADO_OFF and b.c.warnings == []
        assert b.lines_with("Hot water is switched off in the Tado app: Roomstat sends nothing")
        assert b.lines_with("Hot water run waits: switched off in the Tado app; it starts when "
                            "that ends (until 12:30)")
        b.step(app_off=False)                         # 07:31: the app's off ended
        assert b.reasons == ["retry"] and b.c._run.held_since is None
        assert b.lines_with("the off in the Tado app has ended")
        b.step()
        assert b.c._run.confirmed and b.c._run.judge.started_ts == T(8, 7, 31)

    def test_past_the_deadline_one_line_and_nothing_else(self):
        b = OverlayBench(T(8, 6, 40), app_off=True)
        b.run_to(T(8, 12, 32))
        assert b.commands == [] and b.c._run is None
        (line,) = b.lines_with("Hot water run given up: hot water was switched off in the Tado app")
        assert not isinstance(line, C.WarningLine)
        assert b.finished[-1].stop_reason is Reason.MODE_OFF
        assert b.c.consecutive_failed_runs == 0 and b.c.warnings == []
        assert b.c.last_reheat is None                # the 12-hour check does the rest
        assert "no_reheat" in b.c.warnings_at(T(8, 18, 41))
        b.step(app_off=False)
        assert b.commands == []                       # the next run is 14:00's

    def test_no_early_join_or_buffer_run_while_it_lasts(self):
        b = OverlayBench(T(8, 6, 20), app_off=True, zones=frozenset({"living"}))
        b.step(events=[out(b.now + 30)], episodes={"living": 1})          # early window
        b.step(lit=True, flame_on=b.now - 300, firing=300.0)              # a room burn
        b.now = T(8, 9, 0)
        b.step(events=[out(b.now + 30)], episodes={"living": 2})          # buffer
        assert b.c._run is None or b.c._run.kind is Kind.ANCHOR
        assert b.commands == []

    def test_an_unconfirmed_run_waits_and_sends_nothing(self):
        b = OverlayBench(T(8, 6, 50), answer_shows=False, shown=False)
        b.run_to(T(8, 7, 1))
        assert b.reasons == ["anchor"] and not b.c._run.confirmed
        b.run_to(T(8, 7, 30), app_off=True)           # the verify would re-send at 07:05
        assert b.reasons == ["anchor"]
        run = b.c._run
        assert not run.live and run.sent == 0 and run.held_since == T(8, 7, 2)
        assert b.c.warnings == [] and not b.c.switch_on_unconfirmed
        b.answer_shows = True
        b.step(app_off=False)
        assert b.reasons == ["anchor", "retry"]
        b.step()
        assert b.c._run.confirmed

    def test_its_own_confirmed_run_ends_with_no_auto(self):
        b = OverlayBench(T(8, 6, 50))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        assert b.c._run.confirmed
        b.step(app_off=True)                          # 07:02: switched off in the app
        assert b.reasons == ["anchor"] and b.c._run is None
        assert b.lines_with("Hot water run ends: switched off in the Tado app (not counted as "
                            "a reheat")
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.CALL_ENDED and not summary.counts_as_reheat
        assert summary.first_burn_s is not None       # what the judges saw
        assert b.c.last_reheat is None and b.c.warnings == []
        b.run_to(T(8, 7, 30), app_off=False)
        assert b.reasons == ["anchor"]

    def test_a_hand_back_waiting_is_not_sent_over_it(self):
        b = OverlayBench(T(8, 6, 50))
        b.run_to(T(8, 7, 0))
        b.burn(60, flow=60.0, ret=45.0)
        b.answers = [(False, "unavailable")] * 5      # the run's auto cannot be sent
        b.cut_out(600)
        assert b.c._stop is not None and "stop_failed" in b.c.warnings
        b.step(app_off=True)
        assert b.c._stop is None and b.c._run is None and b.reasons.count("cut_out") == 1
        assert b.c.warnings == []

    def test_off_in_roomstat_too_sends_no_hand_back(self):
        b = OverlayBench(T(8, 8, 0), app_off=True)
        b.step(mode="off")
        assert b.commands == [] and b.c.phase is C.Phase.OFF
        assert b.lines_with("it is switched off in the Tado app too; nothing is sent")

    @pytest.mark.parametrize("kind", [Kind.MANUAL, Kind.FULL_CYCLE])
    def test_the_buttons_are_refused(self, kind):
        b = OverlayBench(T(8, 8, 0), app_off=True)
        b.step()
        decision = b.c.request(kind, b.now, tado_held_off=True)
        assert decision.command is None
        assert decision.lines[-1] == (
            "Hot water run not started: hot water is switched off in the Tado app (end that "
            "off in the app, or let its timer run out, then try again)")

    def test_a_save_keeps_it(self):
        import datetime as dt
        import json

        b = OverlayBench(T(8, 6, 40), app_off=True)
        b.run_to(T(8, 7, 10))
        new = C.HotWaterController.restore(json.loads(json.dumps(b.c.to_dict())), CFG, dt.UTC,
                                           T(8, 7, 11))
        assert new._held_off and new._run.held_since == T(8, 7, 0)


class TestAnOverlayThatIsOnIsNoProof:
    def test_a_no_heat_report_with_the_overlay_on_proves_nothing(self):
        b = OverlayBench(T(8, 6, 50), answer_shows=False, overlay=True)
        b.fresh = True
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 7, 4))
        run = b.c._run
        assert run.live and run.unlanded == 0 and b.reasons == ["anchor"]
        assert not b.lines_with("Tado did not take")

    def test_with_the_overlay_off_it_is_proof(self):
        b = OverlayBench(T(8, 6, 50), answer_shows=False, overlay=False)
        b.fresh = True
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 7, 2))
        assert b.c._run.unlanded >= 1 and b.lines_with("Tado did not take")

    def test_with_no_overlay_sensor_it_is_proof_as_before(self):
        b = OverlayBench(T(8, 6, 50), answer_shows=False, overlay=None)
        b.fresh = True
        b.answers = [UNKNOWN] * 10
        b.run_to(T(8, 7, 2))
        assert b.c._run.unlanded >= 1


@e2e
class TestTheAppsOffThroughTheManager:
    @aio
    async def test_the_live_shape_at_an_anchor(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        house = House(rig, need_s=1500)
        await app_off(rig)
        assert rig.manager.tado_held_off and rig.manager.tado_overlay_on is True

        def nothing_raised():
            assert not rig.hass.issues and rig.manager.problem_reason() is None

        await house.run_to(utc(5, 8, 0), check=nothing_raised)
        assert rig.starts() == [] and rig.stops() == []
        attrs = rig.entity.extra_state_attributes
        assert attrs["phase"] == "tado_off" and attrs["warnings"] == []
        assert any("Hot water is switched off in the Tado app" in x for x in lines(rig))
        await app_off_ends(rig)
        await house.run_to(utc(5, 9, 0), check=nothing_raised)
        assert starts_at(rig) == ["08:00:00"]
        reheat = reheat_of(rig)
        assert reheat is not None and reheat[1:] == ("cut_out", "anchor")
        assert any("the off in the Tado app has ended" in x for x in lines(rig))

    @aio
    async def test_on_the_owed_path(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        fail_unlanded(rig, utc(5, 7, 30))
        await house.run_to(utc(5, 7, 10))
        assert rig.manager.controller._run.owed
        tries = len(rig.starts())
        await app_off(rig)
        await house.run_to(utc(5, 7, 40))
        assert len(rig.starts()) == tries             # no tries while it lasts
        assert rig.entity.extra_state_attributes["phase"] == "tado_off"
        await app_off_ends(rig)
        await house.run_to(utc(5, 9, 0))
        assert starts_at(rig)[-1] == "07:40:00"
        assert reheat_of(rig)[1:] == ("cut_out", "anchor")
        assert FAILING not in rig.hass.issues and rig.manager.controller_warnings() == []

    @aio
    async def test_mid_run_the_run_ends_and_nothing_is_sent(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        house = House(rig, need_s=1500)
        await house.run_to(utc(5, 7, 5))
        assert rig.manager.controller._run.confirmed
        rig.own_on = False                            # the app's off overrides our timer
        rig.timer_end = None
        await app_off(rig)
        await house.run_to(utc(5, 7, 30))
        assert starts_at(rig) == ["07:00:00"] and rig.stops() == []
        assert rig.manager.controller.run is None and reheat_of(rig) is None
        assert sum("Hot water run ends: switched off in the Tado app" in x
                   for x in lines(rig)) == 1
        runs = rig.manager.stats.runs()
        assert runs[-1]["stop_reason"] == "call_ended" and not runs[-1]["counts_as_reheat"]
        assert not rig.hass.issues
        await app_off_ends(rig)
        await house.run_to(utc(5, 14, 40))
        assert starts_at(rig) == ["07:00:00", "14:00:00"]

    @aio
    async def test_an_unconfirmed_run_is_not_sent_over_it(self, monkeypatch):
        """The reviewer's probe: the owner's off at 07:01 on a run the zone has
        not shown; the verify re-send went out at 07:05 over it."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        rig.never_shows = True
        house = House(rig, need_s=1500, lights=False)
        await house.run_to(utc(5, 7, 1))
        rig.never_shows = False
        rig.own_on = False
        await app_off(rig)
        await house.run_to(utc(5, 8, 0))
        assert starts_at(rig) == ["07:00:00"] and rig.stops() == []
        assert not rig.hass.issues
        house.lights = True
        await app_off_ends(rig)
        await house.run_to(utc(5, 9, 0))
        assert starts_at(rig) == ["07:00:00", "08:00:00"]
        assert reheat_of(rig)[1:] == ("cut_out", "anchor")

    @pytest.mark.parametrize("full_cycle", [False, True])
    @aio
    async def test_the_buttons(self, monkeypatch, full_cycle):
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        await app_off(rig)
        await rig.advance(60)
        started, why = await rig.manager.async_request_run(full_cycle)
        assert not started
        assert why == ("hot water is switched off in the Tado app (end that off in the app, "
                       "or let its timer run out, then try again)")
        assert rig.starts() == []

    @aio
    async def test_with_no_overlay_sensor_off_is_read_as_before(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.overlay_present = False
        rig.hass.remove(OVERLAY)
        rig.hass.emit(WATER_HEATER, "off", {})
        await rig.advance(60)
        assert not rig.manager.tado_held_off and rig.manager.tado_overlay_on is None
        await House(rig, need_s=1500).run_to(utc(5, 7, 2))
        assert starts_at(rig) == ["07:00:00"]


# ----------------------------------------------------------------------
# NOTEs: an owed run's texts say what is true
# ----------------------------------------------------------------------


@e2e
class TestAnOwedRunsTexts:
    @aio
    async def test_the_now_button_and_the_phase(self, monkeypatch):
        """The reviewer's probe: during an owed run the button answered
        "already running" and the phase read "waiting for the flame"."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        fail_unlanded(rig, utc(5, 9, 0))
        await rig.cool(20 * 60)                               # 07:10
        assert rig.manager.controller._run.owed
        attrs = rig.entity.extra_state_attributes
        assert attrs["phase"] == "calling"
        assert attrs["phase_reason"] == ("Tado has not taken the switch-on: trying again until "
                                         "12:30")
        started, why = await rig.manager.async_request_run(False)
        assert not started
        assert why == "Tado has not taken this run's switch-on; it is tried again until 12:30"

    def test_a_switch_on_that_could_not_be_sent(self):
        b = Bench(T(8, 6, 50))
        b.answers = [(False, "unavailable")] * 3
        b.run_to(T(8, 7, 1))
        assert b.c.phase is C.Phase.CALLING
        assert b.c.phase_reason == ("the switch-on could not be sent: trying again until "
                                    "12:30")
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.lines[-1] == ("Hot water run not started: this run's switch-on could "
                                      "not be sent; it is tried again until 12:30")

    def test_a_run_that_is_on_is_still_already_running(self):
        b = Bench(T(8, 6, 50))
        b.run_to(T(8, 7, 2))
        assert b.c._run.live
        assert b.c.phase_reason == "waiting for the flame"
        decision = b.c.request(Kind.MANUAL, b.now)
        assert decision.lines[-1] == "Hot water run not started: hot water is already running"
