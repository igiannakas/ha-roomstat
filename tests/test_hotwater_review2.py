"""The second review of the hot water controller (2.28.0): N1-N10 and what
each one needs to stay fixed.  Through the real manager and entities on the
stub Home Assistant (``tests/hotwater_rig.py``), whose Store now writes a
delayed save only after its delay, as Home Assistant does."""
from __future__ import annotations

import asyncio
import json

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import (
    PRESENCE,
    WATER_HEATER,
    Rig,
    hw_entity,
    utc,
)
from tests.test_hotwater_entity import OLD_WINDOWS_NO_BUFFER, SATURDAY, aio, hm, lines, recorded_day

pytestmark = e2e

STATE_KEY = hw_entity.STATE_STORE_KEY


def saved_state(rig):
    return json.loads(rig.hass.store_data[STATE_KEY])


# ----------------------------------------------------------------------
# N2: a run survives a restart at any moment
# ----------------------------------------------------------------------


class TestTheStubStoreIsHonest:
    """A delayed save is written after its delay, a crash sees only what was
    written, a normal stop writes what is pending (Home Assistant's final
    write)."""

    @aio
    async def test_a_delayed_save_is_written_only_after_its_delay(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        store = rig.manager._state_store
        store.async_delay_save(lambda: {"n": 1}, 30.0)
        rig.hass.run_due_saves()
        assert json.loads(rig.hass.store_data[STATE_KEY]) != {"n": 1}
        await rig.advance(31)
        assert json.loads(rig.hass.store_data[STATE_KEY]) == {"n": 1}

    @aio
    async def test_a_crash_loses_a_pending_delayed_save_a_normal_stop_keeps_it(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.manager._state_store.async_delay_save(lambda: {"n": 2}, 30.0)
        await rig.crash()
        assert json.loads(rig.hass.store_data[STATE_KEY]).get("n") != 2
        rig.manager._state_store.async_delay_save(lambda: {"n": 3}, 30.0)
        rig.hass.final_write()
        assert json.loads(rig.hass.store_data[STATE_KEY]) == {"n": 3}

    @aio
    async def test_an_immediate_save_replaces_a_delayed_one(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        store = rig.manager._state_store
        store.async_delay_save(lambda: {"n": 4}, 30.0)
        await store.async_save({"n": 5})
        await rig.advance(60)
        assert json.loads(rig.hass.store_data[STATE_KEY]) == {"n": 5}


class TestARunSurvivesARestartAtAnyMoment:
    """Review N2: nothing saved the state after a switch-on, and Home
    Assistant does not unload entries when it stops, so a restart 2 minutes
    into a run brought it back as someone else's heat, with no stop rules (a
    full cycle: with its bookkeeping lost, a second one next time)."""

    @pytest.mark.parametrize("before", [30.0, 90.0])
    @pytest.mark.parametrize("how", ["crash", "ha_restart"])
    @aio
    async def test_a_restart_two_minutes_into_the_anchor_run_keeps_its_stop_rules(
            self, monkeypatch, before, how):
        anchor = utc(4, 18, 45)
        start = anchor - before
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS_NO_BUFFER)
        await rig.replay(start, anchor + 125, outside=False)
        before_run = rig.manager.controller._run
        assert before_run is not None and before_run.kind.value == "anchor"
        await getattr(rig, how)()
        run = rig.manager.controller._run
        assert run is not None and run.kind.value == "anchor"
        assert run.observe_only is False, "Roomstat's own run came back as someone else's heat"
        assert run.acked is True
        await rig.replay(anchor + 125, utc(4, 19, 30), outside=False)
        assert len(rig.starts()) == 1, "the run was switched on again"
        (stop,) = rig.stops()
        assert hm(stop[0]) == "19:01:00", "the stop rule ended it as without the restart"

    @pytest.mark.parametrize("how", ["crash", "ha_restart"])
    @aio
    async def test_a_restart_into_the_sunday_full_cycle_keeps_its_bookkeeping(
            self, monkeypatch, how):
        anchor = utc(5, 2, 45)
        start = anchor - 60
        rig = await recorded_day(monkeypatch, start, SATURDAY)
        await rig.replay(start, anchor + 120, outside=False)
        run = rig.manager.controller._run
        assert run is not None and run.full_cycle is True
        await getattr(rig, how)()
        run = rig.manager.controller._run
        assert run is not None and run.full_cycle is True and not run.observe_only
        await rig.replay(anchor + 120, utc(5, 5, 0), outside=False)
        assert len(rig.starts()) == 1
        (stop,) = rig.stops()
        assert utc(5, 3, 53) <= stop[0] <= utc(5, 3, 56)
        ctl = rig.manager.controller
        assert ctl.full_cycle_pending is False and ctl.last_full_cycle_ts is not None
        # And no second full cycle at the next run.
        assert ctl.last_full_cycle_basis == "pause"

    @aio
    async def test_a_crash_right_after_the_switch_on_ack_resumes_it(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 59, 30))
        await rig.advance_to(utc(5, 7, 0, 5))
        assert rig.own_on and len(rig.starts()) == 1
        # Saved by the command's own answer, not by a delayed save.
        state = saved_state(rig)
        assert state["controller"]["run"]["acked"] is True
        await rig.crash()
        run = rig.manager.controller._run
        assert run is not None and run.kind.value == "anchor" and not run.observe_only
        await rig.cool(300)
        assert len(rig.starts()) == 1

    @aio
    async def test_a_crash_between_the_decision_and_the_answer_sends_the_switch_on_again(
            self, monkeypatch):
        """The state is saved before the command goes out: a crash while the
        call is in flight finds the run with its switch-on unanswered."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 59, 30))
        seen = {}
        original = rig.hass.on_call

        def spy(domain, service, data):
            if (domain, service) == ("tado", "set_water_heater_timer"):
                seen["run"] = json.loads(rig.hass.store_data[STATE_KEY])["controller"]["run"]
            original(domain, service, data)

        rig.hass.on_call = spy
        await rig.advance_to(utc(5, 7, 0, 5))
        assert seen["run"] is not None and seen["run"]["acked"] is False
        assert seen["run"]["kind"] == "anchor"

    @aio
    async def test_a_hand_back_is_saved_before_it_is_sent(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        await rig.manager.async_request_run(False)
        seen = {}
        original = rig.hass.on_call

        def spy(domain, service, data):
            if service == "set_operation_mode":
                seen["stop"] = json.loads(rig.hass.store_data[STATE_KEY])["controller"]["stop"]
            original(domain, service, data)

        rig.hass.on_call = spy
        await rig.manager.async_set_mode("off")
        assert seen["stop"] is not None

    @aio
    async def test_a_normal_stop_saves_the_state_through_the_stop_event(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 59, 30))
        await rig.advance_to(utc(5, 7, 0, 5))
        # Something that moved since the last command and no save is pending.
        rig.manager.controller.buffer_attempts_today.append((rig.clock.now, "success"))
        rig.hass.delayed_saves.clear()
        before = saved_state(rig)["controller"]["buffer_attempts_today"]
        await rig.hass.fire_stop()
        assert saved_state(rig)["controller"]["buffer_attempts_today"] != before

    @aio
    async def test_the_stop_listener_is_removed_on_unload(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        assert rig.hass.stop_listeners
        await rig.manager.async_stop()
        assert rig.hass.stop_listeners == []

    @aio
    async def test_a_failing_save_is_logged_once_and_never_stops_the_loop(
            self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))

        async def broken(self, data):
            raise OSError("disk full")

        monkeypatch.setattr(type(rig.manager._state_store), "async_save", broken)
        await rig.cool(1500)                                 # the 07:00 anchor goes out
        assert len(rig.starts()) == 1
        failures = [line for line in lines(rig) if "state save failed" in line]
        assert len(failures) == 1
        assert sum("disk full" in r.getMessage() for r in caplog.records
                   if r.levelname == "ERROR") == 1


# ----------------------------------------------------------------------
# N1: a failing step, or no step, is visible; the 12-hour check is the wall clock's
# ----------------------------------------------------------------------

STALLED = ("roomstat", "hw1_hw_stalled")
NO_REHEAT = ("roomstat", "hw1_hw_no_reheat")


def boom(*_args, **_kwargs):
    raise RuntimeError("controller bug")


class TestAStepThatKeepsFailingIsVisible:
    """Review N1: with the step raising and no run on, hot water stopped with
    no warning, no repair and no notification, and the 12-hour alert, computed
    from the last step's time, could not fire."""

    @aio
    async def test_a_step_raising_while_idle_is_a_stalled_controller_within_ten_minutes(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0))
        rig.manager.controller._advance = boom
        await rig.advance(11 * 60)
        assert "stalled" in rig.manager.controller.warnings_at(rig.clock.now, step_failing=True)
        assert "stalled" in (rig.manager.problem_reason() or "")
        assert STALLED in rig.hass.issues
        assert "stalled" in rig.entity.extra_state_attributes["warnings"]

    @aio
    async def test_it_clears_itself_once_steps_complete_again(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0))
        rig.manager.controller._advance = boom
        await rig.advance(15 * 60)
        assert STALLED in rig.hass.issues
        del rig.manager.controller._advance
        await rig.advance(120)
        assert STALLED not in rig.hass.issues
        assert rig.manager.problem_reason() is None
        assert "stalled" not in rig.entity.extra_state_attributes["warnings"]
        assert any("step works again" in line for line in lines(rig))

    @aio
    async def test_twelve_hours_without_a_reheat_alert_even_though_the_step_never_completes(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0))
        rig.manager.controller._advance = boom
        await rig.advance(11 * 3600)
        assert NO_REHEAT not in rig.hass.issues
        await rig.advance(2 * 3600)                          # past 12 h from 05:00
        assert NO_REHEAT in rig.hass.issues
        assert "no_reheat" in rig.entity.extra_state_attributes["warnings"]
        assert "no_reheat" in (rig.manager.problem_reason() or "")
        assert "roomstat_hot_water_no_reheat" in rig.hass.notifications
        del rig.manager.controller._advance
        await rig.cool(3 * 3600 + 1800, step=300)            # the steps run again: the 21:00 run
        assert hm(rig.starts()[0][0]) == "21:00:00"

    @aio
    async def test_a_step_that_failed_from_the_very_start_is_counted_from_the_start(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0), start_entity=False)
        monkeypatch.setattr(type(rig.manager.controller), "_observe", boom)
        await rig.build()
        await rig.advance(13 * 3600)
        assert NO_REHEAT in rig.hass.issues and STALLED in rig.hass.issues

    @aio
    async def test_no_step_at_all_while_idle_is_stalled_too(self, monkeypatch):
        """The tick never fires (a stuck timer); the watchdog's own timer sees
        that no step has completed for ten minutes."""
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0))
        rig.hass.intervals[:] = [(cb, every) for cb, every in rig.hass.intervals
                                 if cb.__name__ != "_async_tick"]
        await rig.advance(9 * 60)
        assert STALLED not in rig.hass.issues
        await rig.advance(3 * 60)
        assert STALLED in rig.hass.issues
        assert "stalled" in (rig.manager.problem_reason() or "")

    @aio
    async def test_a_healthy_idle_controller_is_never_stalled(self, monkeypatch):
        # Fourth review: from 08:00 (07:00 already missed), so the house is
        # idle: a 07:00 run in this rig sees no flame on the zone's heat, which
        # is now the boiler's own warning (``no_flame``, test_hotwater_review4).
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(3 * 3600, step=300)
        assert STALLED not in rig.hass.issues
        assert rig.manager.problem_reason() is None

    @aio
    async def test_the_watchdog_still_hands_back_a_run_when_no_step_runs(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 59, 30))
        await rig.advance(30)
        assert rig.own_on
        rig.hass.intervals[:] = [(cb, every) for cb, every in rig.hass.intervals
                                 if cb.__name__ != "_async_tick"]
        await rig.advance(12 * 60)
        assert rig.stops(), "the run was not handed back"
        assert STALLED in rig.hass.issues


class TestTheWatchdogAndTheLock:
    """Review (watchdog outside the lock): the hand-back ran concurrently with
    a drain.  It takes the lock now, but waits for it at most ten seconds."""

    @staticmethod
    def spy(rig):
        calls = []
        original = rig.manager.controller.watchdog

        def watchdog(now, mono=None):
            calls.append(now)
            return original(now, mono)

        rig.manager.controller.watchdog = watchdog
        return calls

    @aio
    async def test_it_waits_for_a_drain_that_holds_the_lock(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        calls = self.spy(rig)
        await rig.manager._lock.acquire()                    # a drain is sending a command
        task = asyncio.ensure_future(rig.manager._async_watchdog())
        await asyncio.sleep(0.05)
        assert calls == [] and not task.done()
        rig.manager._lock.release()
        await task
        assert len(calls) == 1
        assert not rig.manager._lock.locked()

    @aio
    async def test_a_drain_that_hangs_does_not_disable_it(self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        monkeypatch.setattr(hw_entity, "WATCHDOG_LOCK_TIMEOUT_S", 0.05)
        calls = self.spy(rig)
        await rig.manager._lock.acquire()                    # never released
        await rig.manager._async_watchdog()
        await rig.manager._async_watchdog()
        assert len(calls) == 2, "the watchdog did not act without the lock"
        assert sum("acts without it" in line for line in lines(rig)) == 1
        assert rig.manager._lock.locked(), "the watchdog released a lock it never took"

    @aio
    async def test_a_hand_back_is_never_sent_while_a_drain_sends_a_command(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        gate = asyncio.Event()
        original = rig.hass.services.async_call
        in_flight = []

        async def slow(domain, service, data=None, blocking=False, **kw):
            in_flight.append(service)
            await gate.wait()
            in_flight.remove(service)
            return await original(domain, service, data, blocking=blocking, **kw)

        rig.hass.services.async_call = slow
        task = asyncio.ensure_future(rig.manager.async_request_run(False))
        await asyncio.sleep(0.05)
        assert in_flight == ["set_water_heater_timer"]
        # The watchdog's moment comes: no step for an hour on the monotonic clock.
        rig.mono_offset += 3600
        watchdog = asyncio.ensure_future(rig.manager._async_watchdog())
        await asyncio.sleep(0.05)
        assert in_flight == ["set_water_heater_timer"], "a second command went out beside the first"
        gate.set()
        await asyncio.gather(task, watchdog)
        assert [s for _t, _d, s, _ in rig.calls()] == ["set_water_heater_timer",
                                                       "set_operation_mode"]


# ----------------------------------------------------------------------
# N3, N4, N9: a switch-on is judged on what shows, with the cloud's lag
# ----------------------------------------------------------------------


def starts_at(rig):
    return [hm(t) for t, *_ in rig.starts()]


def hands_back(rig):
    return [hm(t) for t, *_ in rig.stops()]


class TestTheCloudsLag:
    @aio
    async def test_a_200_s_lag_with_no_flame_sends_one_switch_on(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.state_lag_s = 200
        await rig.cool(1500)                                  # 07:05
        assert starts_at(rig) == ["07:00:00"]
        assert rig.manager.controller._run.confirmed is True
        assert "switch_on_unconfirmed" not in rig.manager.controller.warnings

    @aio
    async def test_a_320_s_lag_sends_a_second_and_cancels_nothing(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.state_lag_s = 320
        await rig.cool(1500)
        assert len(rig.starts()) == 2 and "07:05:00" <= starts_at(rig)[1] <= "07:06:00"
        assert rig.stops() == [] and rig.manager.controller.run is not None
        assert any("Tado does not show the switch-on after 300 s" in x for x in lines(rig))

    @aio
    async def test_a_button_run_whose_state_never_shows_but_whose_flame_does_runs_to_its_stop(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        rig.never_shows = True
        ok, _msg = await rig.manager.async_request_run(False)
        assert ok
        await rig.burn(1200, flow=70.0, ret=50.0)            # a flame lights and stays
        assert len(rig.starts()) == 1 and rig.stops() == []
        assert rig.manager.controller._run.confirmed is True
        await rig.cool(300)                                   # the cut-out
        assert len(rig.stops()) >= 1
        assert "switch_on_unconfirmed" not in rig.manager.controller.warnings

    @aio
    async def test_a_button_run_with_no_state_and_no_flame_ends_by_the_no_flame_rule(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        rig.never_shows = True
        await rig.manager.async_request_run(False)
        # Third review (P3): judged from its first send, so the no-flame rule
        # runs from 09:00: its retry at 09:10, the end at 09:20.
        await rig.cool(1140)                                  # 09:19
        assert rig.stops() == [], "the missing state alone must not end the run"
        assert len(rig.starts()) <= rig.manager.cfg.switch_on_max_sends
        await rig.cool(2400)                                  # the no-flame rule
        assert len(rig.stops()) >= 1
        assert any("no flame" in x.lower() for x in lines(rig))
        assert "switch_on_unconfirmed" in rig.manager.controller.warnings
        assert ("roomstat", "hw1_hw_commands_failing") in rig.hass.issues


def refreshes(rig):
    return [(t, d["entity_id"]) for t, _d, _s, d in rig.calls("homeassistant", "update_entity")]


class TestTheRefreshAfterACommand:
    @aio
    async def test_the_zone_is_refreshed_30_s_after_a_command(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1500)                                  # 07:00 switch-on
        sent = rig.starts()[0][0]
        found = refreshes(rig)
        assert len(found) == 1 and found[0][1] == [WATER_HEATER]
        assert 30 <= found[0][0] - sent <= 90

    @aio
    async def test_commands_within_the_delay_share_one_refresh(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.advance_to(utc(5, 8, 0))
        before = len(refreshes(rig))
        rig.manager._refresh_after_command(WATER_HEATER)
        await rig.advance(5)
        rig.manager._refresh_after_command(WATER_HEATER)
        await rig.advance(120)
        assert len(refreshes(rig)) - before == 1

    @aio
    async def test_unloading_cancels_a_pending_refresh(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.advance_to(utc(5, 8, 0))
        before = len(refreshes(rig))
        rig.manager._refresh_after_command(WATER_HEATER)
        await rig.manager.async_stop()
        await rig.advance(120)
        assert len(refreshes(rig)) == before

    @aio
    async def test_nothing_is_asked_while_home_assistant_stops(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.advance_to(utc(5, 8, 0))
        before = len(refreshes(rig))
        rig.manager._refresh_after_command(WATER_HEATER)
        rig.hass.is_stopping = True
        await rig.advance(120)
        assert len(refreshes(rig)) == before

    @aio
    async def test_a_failing_ask_stops_nothing(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.refresh_error = RuntimeError("no refresh")
        await rig.cool(1500)
        assert len(rig.starts()) == 1 and rig.manager.controller.run is not None
        assert rig.own_on is True


# ----------------------------------------------------------------------
# N5: malformed saved data starts fresh, never stops the setup
# ----------------------------------------------------------------------

STATS_KEY = hw_entity.STORE_KEY

BAD_STATES = [
    pytest.param({"version": 1, "last_command": [1.0, "auto"]}, id="last_command_a_list"),
    pytest.param({"version": 1, "saved_ts": "yesterday"}, id="saved_ts_text"),
    pytest.param({"version": 1, "buffer_attempts_today": 5}, id="attempts_a_number"),
    pytest.param({"version": 1, "run": {"kind": "anchor"}}, id="run_without_fields"),
    pytest.param({"version": 1, "run": [1, 2]}, id="run_a_list"),
    pytest.param({"version": 1, "last_reheat": "x"}, id="last_reheat_text"),
    pytest.param({"version": 1, "tado_calls_today": {"a": 1}}, id="calls_a_mapping"),
    pytest.param({"version": 1, "last_reheat": {"kind": 5, "started_ts": "a"}}, id="deep_types"),
    pytest.param({"version": "one"}, id="version_text"),
    pytest.param({"version": 99}, id="version_other"),
    pytest.param([1, 2, 3], id="a_list"),
    pytest.param("text", id="a_string"),
    pytest.param(5, id="a_number"),
]


def bad_wrapper(controller):
    return {"mode": "auto", "vacation": False, "controller": controller}


class TestMalformedSavedState:
    @aio
    @pytest.mark.parametrize("controller", BAD_STATES)
    async def test_a_malformed_controller_save_starts_fresh_with_a_line(
            self, monkeypatch, caplog, controller):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[STATE_KEY] = json.dumps(bad_wrapper(controller))
        with caplog.at_level("WARNING"):
            await rig.build()
        assert rig.manager.started and rig.manager.controller.run is None
        assert any("saved state could not be read" in x for x in lines(rig))
        assert sum("saved state could not be read" in r.getMessage()
                   for r in caplog.records) == 1
        # ... and it works: the anchor starts a run.
        await rig.cool(1500)
        assert len(rig.starts()) == 1

    @aio
    @pytest.mark.parametrize("saved", [
        pytest.param([1, 2], id="a_list"), pytest.param("x", id="a_string"),
        pytest.param({"mode": 7, "vacation": "yes", "activity": 5, "controller": None},
                     id="wrong_types"),
        pytest.param({"mode": {"a": 1}, "vacation": [], "activity": {"lines": 3},
                      "controller": 4}, id="deep_wrong_types"),
    ])
    async def test_a_malformed_wrapper_starts_the_entry_anyway(self, monkeypatch, saved):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[STATE_KEY] = json.dumps(saved)
        await rig.build()
        assert rig.manager.started
        assert rig.manager.mode == "auto" and rig.manager.vacation is False

    @aio
    async def test_setup_does_not_raise_for_saved_data(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[STATE_KEY] = json.dumps(bad_wrapper([1, 2]))
        rig.hass.store_data[STATS_KEY] = json.dumps(
            {"records": "x", "days": [1], "meter": 3, "calls": {"a": 1}})
        rig.hass.config_entries.async_forward_entry_setups = rig.hass._noop
        assert await hw_entity.async_setup_hot_water(rig.hass, rig.entry, [])
        assert rig.hass.data[hw_entity.HW_DATA_KEY].started

    @aio
    @pytest.mark.parametrize("stats", [
        pytest.param([1, 2], id="a_list"), pytest.param("x", id="a_string"),
        pytest.param({"records": "x"}, id="records_text"),
        pytest.param({"records": [1, 2]}, id="records_numbers"),
        pytest.param({"days": [1]}, id="days_a_list"),
        pytest.param({"days": {"2026-12-04": 5}}, id="a_day_a_number"),
        pytest.param({"meter": [1]}, id="meter_a_list"),
        pytest.param({"days": {"2026-12-04": {
            "starts": float("inf"), "cut_outs": 1, "longest_burn_s": 1, "degree_days": 1,
            "burn_s": {}, "gas": {}}}}, id="an_overflow"),
        pytest.param({"calls": {"a": 1}}, id="calls_a_mapping"),
        pytest.param({"events": [None], "live": [3], "runs": [[]]}, id="deep"),
    ])
    async def test_malformed_statistics_start_fresh_with_a_line(self, monkeypatch, stats):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[STATS_KEY] = json.dumps(stats)
        await rig.build()
        assert rig.manager.started
        assert any("Boiler statistics" in x or "boiler statistics" in x for x in lines(rig))

    @aio
    async def test_the_vacation_flag_needs_a_real_true(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[STATE_KEY] = json.dumps({"vacation": "no"})
        await rig.build()
        assert rig.manager.vacation is False


class TestANewerVersionIsKeptNotOverwritten:
    @aio
    async def test_newer_statistics_start_fresh_and_are_copied_aside(self, monkeypatch):
        # Fourth review MINOR 7: Home Assistant's Store raises
        # UnsupportedStorageVersionError for a newer major version before any
        # migrate function runs (the stub Store does too): the file on disk is
        # copied aside as it is.
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        newer = {"future": {"layout": [1, 2, 3]}}
        rig.hass.write_storage_file(STATS_KEY, 2, 0, newer)
        with open(rig.hass.config.path(".storage", STATS_KEY), encoding="utf-8") as handle:
            on_disk = handle.read()
        await rig.build()
        assert rig.manager.started
        path = rig.hass.config.path(".storage", STATS_KEY + hw_entity.NEWER_SUFFIX)
        with open(path, encoding="utf-8") as handle:
            kept = handle.read()
        assert kept == on_disk
        assert json.loads(kept)["version"] == 2 and json.loads(kept)["data"] == newer
        assert any("newer version of Roomstat" in x for x in lines(rig))
        # The next save is the fresh statistics, in this version's layout.
        await rig.manager._async_save_stats()
        assert "future" not in json.loads(rig.hass.store_data[STATS_KEY])
        await rig.restart()                                   # reads its own save again
        assert rig.manager.started

    @aio
    async def test_a_newer_state_starts_fresh_and_is_copied_aside(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        newer = {"mode": "off", "other": 1}
        rig.hass.write_storage_file(STATE_KEY, 3, 1, newer)
        await rig.build()
        assert rig.manager.started and rig.manager.mode == "auto"
        path = rig.hass.config.path(".storage", STATE_KEY + hw_entity.NEWER_SUFFIX)
        with open(path, encoding="utf-8") as handle:
            kept = json.load(handle)
        assert kept["version"] == 3 and kept["minor_version"] == 1 and kept["data"] == newer

    @aio
    async def test_an_older_minor_state_is_read_as_it_is(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[STATE_KEY] = json.dumps({"mode": "off"})
        rig.hass.store_versions[STATE_KEY] = (1, 0)
        await rig.build()
        assert rig.manager.mode == "off"


class TestOneBadSectionIsTheOnlyOneLost:
    @aio
    async def test_an_overflow_in_one_section_keeps_the_others(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        m = rig.manager
        good_events = []
        data = {"days": {"2026-12-04": {"starts": float("inf"), "cut_outs": 1,
                                        "longest_burn_s": 1, "degree_days": 1,
                                        "burn_s": {}, "gas": {}}},
                "events": good_events, "calls": [[1.0, ["living"], False]]}
        stats = hw_entity.BoilerStats.from_store(data, m.obs_cfg, m.gas_cfg, m.cfg, m.tz)
        notes = stats.take_lines()
        assert any("saved days could not be read" in x for x in notes)
        assert len(stats._calls) == 1


# ----------------------------------------------------------------------
# N6: deleting the entry deletes what it saved
# ----------------------------------------------------------------------


class TestDeletingTheEntry:
    @aio
    async def test_delete_and_add_again_starts_fresh(self, monkeypatch):
        from tests.test_migration import _integration

        mod = _integration()
        monkeypatch.setattr(mod, "async_delete_entity_issues", lambda *a, **k: None)
        monkeypatch.setattr(mod, "async_delete_hot_water_issues", lambda *a, **k: None)
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1500)                                  # a run, statistics, state
        await rig.burn(400)
        await rig.cool(300)
        assert rig.manager.stats._records, "the statistics hold a burn"
        rig.hass.store_data[STATE_KEY + hw_entity.NEWER_SUFFIX] = json.dumps({"x": 1})
        await rig.manager.async_stop()                        # the unload comes first
        assert STATE_KEY in rig.hass.store_data and STATS_KEY in rig.hass.store_data
        await mod.async_remove_entry(rig.hass, rig.entry)
        for key in hw_entity.store_keys():
            assert key not in rig.hass.store_data and key not in rig.hass.delayed_saves
        rig.hass.trackers.clear()
        rig.hass.intervals.clear()
        rig.hass.stop_listeners.clear()
        rig.own_on, rig.timer_end = False, None
        rig._show_heater(emit=False)                          # the zone is off by now
        await rig.build()
        assert rig.manager.controller.run is None and rig.manager.controller.last_reheat is None
        assert rig.manager.stats._records == []

    @aio
    async def test_a_failing_removal_does_not_stop_the_others(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.manager.async_stop()
        original = hw_entity.Store.async_remove

        async def fail_state(self):
            if self.key == STATE_KEY:
                raise OSError("disk")
            await original(self)

        monkeypatch.setattr(hw_entity.Store, "async_remove", fail_state)
        await hw_entity.async_remove_hot_water_data(rig.hass)
        assert STATE_KEY in rig.hass.store_data and STATS_KEY not in rig.hass.store_data

    @aio
    async def test_removing_a_room_touches_no_hot_water_data(self, monkeypatch):
        from tests.test_migration import _entry, _integration

        mod = _integration()
        monkeypatch.setattr(mod, "async_delete_entity_issues", lambda *a, **k: None)
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.manager.async_stop()
        before = dict(rig.hass.store_data)
        await mod.async_remove_entry(rig.hass, _entry(3, {}))
        assert rig.hass.store_data == before


# ----------------------------------------------------------------------
# The card's figures: a time fixed per burn, and the full cycle named at once
# ----------------------------------------------------------------------


class TestTheCardsAttributes:
    @aio
    async def test_the_first_burn_start_is_fixed_for_the_burn(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1500)                                  # 07:05, the run switched on
        attrs = rig.entity.extra_state_attributes
        assert attrs["run_first_burn_started_at"] is None and attrs["run_full_cycle"] is False
        await rig.burn(120, flow=70.0, ret=50.0, step=10.0)
        first = rig.entity.extra_state_attributes["run_first_burn_started_at"]
        assert first is not None and first.endswith("+00:00")
        seen = set()
        for _ in range(12):                                   # the burn goes on for minutes
            await rig.burn(30, flow=70.0, ret=50.0)
            seen.add(rig.entity.extra_state_attributes["run_first_burn_started_at"])
        assert seen == {first}, "it moves only when the burn or the run changes"

    @aio
    async def test_the_attribute_is_unrecorded_and_clears_with_the_run(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1500)
        await rig.burn(120, flow=70.0, ret=50.0)
        assert rig.entity.extra_state_attributes["run_first_burn_started_at"] is not None
        await rig.cool(900)                                   # the cut-out ends the run
        attrs = rig.entity.extra_state_attributes
        assert attrs["run_first_burn_started_at"] is None and attrs["run_full_cycle"] is None

    @aio
    async def test_the_sunday_full_cycle_is_named_from_the_moment_its_run_starts(
            self, monkeypatch):
        anchor = utc(5, 2, 45)
        start = anchor - 60
        rig = await recorded_day(monkeypatch, start, SATURDAY)
        await rig.replay(start, anchor + 30, outside=False)
        assert rig.manager.controller._run is not None
        attrs = rig.entity.extra_state_attributes
        assert attrs["run_full_cycle"] is True and attrs["run_kind"] in ("anchor", "full_cycle")
        assert attrs["phase"] in ("calling", "heating")        # not yet "full_cycle"


# ----------------------------------------------------------------------
# A listener part's failure is logged again after it works in between
# ----------------------------------------------------------------------


class TestAListenerPartThatWorksAgain:
    @aio
    async def test_a_second_failure_of_the_same_part_is_logged_again(self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        manager = rig.manager
        real = manager._pipe_sample

        def failing(_ts):
            raise RuntimeError("the sensor object is odd")

        def failures():
            return [r for r in caplog.records if "pipe report" in r.getMessage()
                    and "failed" in r.getMessage()]

        with caplog.at_level("WARNING"):
            manager._pipe_sample = failing
            await rig.pipes(55.0, 50.0)
            await rig.pipes(56.0, 50.0)
            assert len(failures()) == 1, "the same error is logged once"
            manager._pipe_sample = real
            await rig.pipes(57.0, 50.0)                       # it works again
            manager._pipe_sample = failing
            await rig.pipes(58.0, 50.0)
            assert len(failures()) == 2, "a new failure after a success is logged again"
        assert sum("pipe report" in x and "failed" in x for x in lines(rig)) == 2


# ----------------------------------------------------------------------
# N10: the vacation's return across a restart, and the gas reading's zone
# ----------------------------------------------------------------------


class TestTheReturnFromVacationAcrossARestart:
    @aio
    @pytest.mark.parametrize("how", ["crash", "ha_restart", "restart"])
    async def test_someone_home_before_the_restart_still_gets_the_return_full_cycle(
            self, monkeypatch, how):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.entity.async_turn_away_mode_on()
        await rig.set(PRESENCE, "off")                        # the last person leaves
        await rig.cool(600)
        assert rig.manager.controller.vacation_armed is True
        assert rig.starts() == []
        rig.hass.put(PRESENCE, "on")                          # back while Home Assistant is down
        await getattr(rig, how)()
        assert rig.manager.controller.vacation_armed is True, "the armed state came back"
        await rig.cool(300)
        starts = rig.starts()
        assert len(starts) == 1, "the return full cycle ran after the restart"
        assert starts[0][3]["time_period"] == "02:00:00"      # the full cycle's timer
        assert rig.manager.controller.run.kind == "vacation_return"
        assert rig.entity.is_away_mode_on is False

    @aio
    async def test_someone_home_the_whole_time_vacation_stays_without_a_run(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(300)
        await rig.crash()
        await rig.cool(600)
        assert rig.starts() == [] and rig.manager.controller.vacation_armed is False


class TestTheGasReadingTimeInAnotherZone:
    def test_a_naive_time_is_read_in_home_assistants_zone_not_the_processs(self, monkeypatch):
        import datetime as dt
        import importlib
        import os
        import time
        from zoneinfo import ZoneInfo

        services = importlib.import_module("roomstat_e2e.hotwater_services")
        # The process runs in Los Angeles; Home Assistant is in Auckland.
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        time.tzset()
        try:
            auckland = ZoneInfo("Pacific/Auckland")
            got = services.reading_timestamp(dt.datetime(2026, 12, 5, 12, 0), auckland)
            # NZDT is UTC+13: noon on the 5th is 23:00 on the 4th in UTC.
            assert dt.datetime.fromtimestamp(got, dt.UTC) == dt.datetime(
                2026, 12, 4, 23, 0, tzinfo=dt.UTC)
            winter = services.reading_timestamp(dt.datetime(2026, 7, 5, 12, 0), auckland)
            assert dt.datetime.fromtimestamp(winter, dt.UTC) == dt.datetime(
                2026, 7, 5, 0, 0, tzinfo=dt.UTC)               # NZST, UTC+12
        finally:
            monkeypatch.delenv("TZ", raising=False)
            if "TZ" in os.environ:
                del os.environ["TZ"]
            time.tzset()


class TestTheServiceTextSaysWhatItRefuses:
    def test_the_run_service_is_described_as_refused_during_a_vacation(self):
        from pathlib import Path

        root = Path(__file__).parent.parent / "custom_components" / "roomstat"
        text = (root / "strings.json").read_text(encoding="utf-8")
        assert text == (root / "translations" / "en.json").read_text(encoding="utf-8")
        data = json.loads(text)
        assert "vacation" in data["services"]["hot_water_run"]["description"]

    @aio
    async def test_and_it_is_refused(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.entity.async_turn_away_mode_on()
        ok, message = await rig.manager.async_request_run(False)
        assert ok is False and "vacation" in message.lower()
