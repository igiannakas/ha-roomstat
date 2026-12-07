"""The independent review of the hot water controller (2.28.0): the findings and
what each one needs to stay fixed.

B1 the tracker listeners are loop-safe, M1 the statistics never stop the
controller, M2 a command must reach an available Tado zone and show, M3 an
overlay with no known end is MANUAL, M4 a vacation armed only by an absence,
M5 the recorder's rows, and the minors.  Through the real manager and
entities on the stub Home Assistant (``tests/hotwater_rig.py``).
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import functools
import json
import logging
import types
from pathlib import Path

import pytest

from tests.ha_harness import _ROOT, e2e, loop_safe, require_loop_safe
from tests.hotwater_rig import (
    ARRIVAL,
    FLOW,
    OVERLAY,
    PRESENCE,
    RETURN,
    WATER_HEATER,
    Rig,
    hw_entity,
    utc,
    water_heater,
)
from tests.test_hotwater_entity import OLD_WINDOWS_NO_BUFFER, aio, hm, lines

pytestmark = e2e

PACKAGE = _ROOT


def started(rig, kind=None):
    return [t for t, *_ in rig.starts()]


def stopped(rig):
    return [t for t, *_ in rig.stops()]


# ----------------------------------------------------------------------
# B1: the listeners
# ----------------------------------------------------------------------

LISTENER_REGISTRARS = ("async_track_state_change_event", "async_track_state_report_event",
                       "async_track_time_interval", "async_call_later", "async_listen",
                       "async_listen_once", "async_track_point_in_time",
                       "async_track_point_in_utc_time", "async_track_time_change",
                       "async_track_template_result", "async_track_entity_registry_updated_event",
                       "async_track_device_registry_updated_event")
HOT_WATER_MODULES = ("hotwater_entity", "hotwater_base", "hotwater_controls",
                     "hotwater_sensors", "hotwater_services", "water_heater")


def _decorated_with_callback(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if isinstance(node, ast.AsyncFunctionDef):
        return True
    for deco in node.decorator_list:
        name = deco.attr if isinstance(deco, ast.Attribute) else getattr(deco, "id", None)
        if name == "callback":
            return True
    return False


def _registrations(path: Path):
    """Every call that hands a callable to Home Assistant's trackers and
    listeners, and the functions the module defines by name.  The shape is
    ``register(hass, ..., self._method, ...)``: the first argument is the
    ``hass`` object (the loop over ``async_track_state_change_event`` and
    ``async_track_state_report_event`` in ``_listen`` calls it ``tracker``, so
    the callee's name is not what is matched)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.setdefault(node.name, node)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        is_hass = (isinstance(first, ast.Attribute) and first.attr == "hass") or (
            isinstance(first, ast.Name) and first.id == "hass")
        if not is_hass:
            continue
        for arg in node.args[1:]:
            if (isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name)
                    and arg.value.id == "self" and arg.attr in functions):
                found.append((arg.attr, node))
            elif isinstance(arg, ast.Lambda):
                found.append(("<lambda>", node))
    return found, functions


class TestEveryListenerIsLoopSafe:
    """Review B1: a callable that is neither a coroutine function nor a
    ``@callback`` runs in an executor thread in Home Assistant, where
    ``hass.async_create_task`` and the manager's state are not safe."""

    def test_the_stub_refuses_a_listener_that_would_run_in_a_thread(self):
        def plain(event):
            return None

        @__import__("homeassistant.core", fromlist=["callback"]).callback
        def safe(event):
            return None

        async def coroutine(event):
            return None

        with pytest.raises(TypeError, match="executor thread"):
            require_loop_safe(plain, "async_track_state_change_event")
        for listener in (safe, coroutine, functools.partial(safe, 1)):
            require_loop_safe(listener, "async_track_state_change_event")
        assert not loop_safe(plain) and loop_safe(safe) and loop_safe(coroutine)
        assert not loop_safe(functools.partial(plain, 1))

    def test_every_listener_registered_by_the_hot_water_modules_is_a_callback_or_a_coroutine(self):
        seen = set()
        for module in HOT_WATER_MODULES:
            found, functions = _registrations(PACKAGE / f"{module}.py")
            for name, call in found:
                where = f"{module}.py:{call.lineno} {name}"
                assert name != "<lambda>", f"{where}: a lambda is not a @callback"
                assert _decorated_with_callback(functions[name]), (
                    f"{where}: neither a @callback nor a coroutine function")
                seen.add(name)
        # The five state listeners and the two timers: nothing was missed.
        assert seen == {"_on_pipe_event", "_on_input_event", "_on_meter_event", "_on_zone_event",
                        "_on_room_event", "_async_tick", "_async_watchdog"}

    @aio
    async def test_the_manager_registers_only_loop_safe_listeners(self, monkeypatch):
        """The rig's trackers refuse what Home Assistant would put in a thread."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.add_room("living")
        await rig.advance(120)                  # the tick finds the room and listens to it
        kinds = {t.kind for t in rig.hass.trackers}
        assert kinds == {"change", "report"}
        assert len(rig.hass.trackers) >= 5
        for tracker in rig.hass.trackers:
            assert loop_safe(tracker.callback), tracker.callback
        for callback, _every in rig.hass.intervals:
            assert loop_safe(callback)

    @aio
    async def test_a_plain_function_as_a_listener_is_refused_by_the_rig(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)

        def undecorated(self, event):
            return None

        monkeypatch.setattr(hw_entity.HotWaterManager, "_on_pipe_event", undecorated)
        with pytest.raises(TypeError, match="executor thread"):
            rig.manager._listen()

    @aio
    async def test_listeners_run_on_the_loop_so_the_step_follows_a_report_at_once(self, monkeypatch):
        """The consequence the review feared: a pipe report must reach the
        controller by itself (not with the next 60-s tick)."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        before = rig.manager.controller._last_step
        rig.clock.tick(7)
        rig.hass.emit(FLOW, 60.0)
        rig.hass.emit(RETURN, 45.0)
        await rig.hass.settle()
        assert rig.manager.controller._last_step == before + 7


# ----------------------------------------------------------------------
# M1: the statistics never stop the controller
# ----------------------------------------------------------------------


async def day_rig(monkeypatch, until=None):
    """The recorded 4 Dec, 17:00 on, with the 18:45 anchor ahead."""
    from tests.test_hotwater_entity import recorded_day

    start = utc(4, 17, 0)
    return await recorded_day(monkeypatch, start, OLD_WINDOWS_NO_BUFFER), start


class TestTheStatisticsNeverStopTheController:
    """Review M1: ``stats.on_sample`` ran before ``controller.step``, so an
    exception in the 1,570-line statistics module meant no anchors and no
    stops."""

    async def _run_with(self, monkeypatch, caplog, target: str, name: str = "stats boom"):
        rig, start = await day_rig(monkeypatch)
        broken = {"on": True}
        real = getattr(rig.manager.stats, target)

        def boom(*args, **kwargs):
            if broken["on"]:
                raise RuntimeError(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(rig.manager.stats, target, boom)
        with caplog.at_level(logging.WARNING):
            await rig.replay(start, utc(4, 19, 20), outside=False)
        return rig, broken, real

    @aio
    async def test_a_failing_sample_does_not_stop_a_run_or_start_one(self, monkeypatch, caplog):
        rig, broken, _ = await self._run_with(monkeypatch, caplog, "on_sample")
        assert [hm(t) for t in started(rig)] == ["18:45:00"]
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01"]
        assert rig.own_on is False
        assert rig.manager.controller.last_reheat.stop_reason.value == "efficient"

    @aio
    async def test_the_failure_is_logged_once_with_its_traceback_and_in_the_activity_log(
            self, monkeypatch, caplog):
        rig, broken, _ = await self._run_with(monkeypatch, caplog, "on_sample")
        records = [r for r in caplog.records if "The hot water manager failed (statistics (sample)" in r.getMessage()]
        assert len(records) == 1 and records[0].exc_info is not None
        mine = [line for line in lines(rig) if "Hot water statistics (sample) failed" in line]
        assert len(mine) == 1 and "stats boom" in mine[0] and "carries on" in mine[0]

    @aio
    async def test_it_shows_on_the_problem_sensor_and_as_a_repair_until_it_works_again(
            self, monkeypatch, caplog):
        rig, broken, _ = await self._run_with(monkeypatch, caplog, "on_sample")
        assert "statistics_failing" in rig.manager.problem_reason()
        assert ("roomstat", "hw1_hw_statistics_failing") in rig.hass.issues
        broken["on"] = False
        await rig.replay(utc(4, 19, 20), utc(4, 19, 40), outside=False)
        assert rig.manager.problem_reason() is None
        assert ("roomstat", "hw1_hw_statistics_failing") not in rig.hass.issues
        assert any("statistics (sample) works again" in line for line in lines(rig))

    @aio
    async def test_a_failing_run_summary_still_ends_the_run_and_the_next_one_starts(
            self, monkeypatch, caplog):
        rig, broken, _ = await self._run_with(monkeypatch, caplog, "on_run_summary")
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01"]
        assert rig.manager.controller.run is None
        assert "statistics_failing" in rig.manager.problem_reason()

    @aio
    async def test_a_failing_room_update_still_steps_the_controller(self, monkeypatch, caplog):
        rig, broken, _ = await self._run_with(monkeypatch, caplog, "on_room")
        assert [hm(t) for t in started(rig)] == ["18:45:00"]
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01"]

    @aio
    async def test_a_failing_activity_sensor_does_not_stop_anything(self, monkeypatch, caplog):
        rig, start = await day_rig(monkeypatch)

        def boom():
            raise RuntimeError("sensor write")

        rig.activity_sensor.async_write_ha_state = boom
        await rig.replay(start, utc(4, 19, 20), outside=False)
        assert [hm(t) for t in started(rig)] == ["18:45:00"]
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01"]

    @aio
    async def test_a_failing_water_heater_state_sync_does_not_stop_the_step(
            self, monkeypatch, caplog):
        rig, start = await day_rig(monkeypatch)
        real = rig.manager._sync_water_heater
        calls = {"n": 0}

        def flaky(now):
            calls["n"] += 1
            if calls["n"] % 3 == 0:
                raise RuntimeError("heater state")
            return real(now)

        monkeypatch.setattr(rig.manager, "_sync_water_heater", flaky)
        with caplog.at_level(logging.WARNING):
            await rig.replay(start, utc(4, 19, 20), outside=False)
        assert [hm(t) for t in started(rig)] == ["18:45:00"]
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01"]

    @aio
    async def test_the_controller_is_stepped_before_the_statistics_see_the_sample(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        order = []
        real_step = rig.manager.controller.step
        real_sample = rig.manager.stats.on_sample
        monkeypatch.setattr(rig.manager.controller, "step",
                            lambda inp: (order.append("step"), real_step(inp))[1])
        monkeypatch.setattr(rig.manager.stats, "on_sample",
                            lambda *a, **k: (order.append("stats"), real_sample(*a, **k))[1])
        await rig.pipes(40.0, 39.0)
        assert order[:2] == ["step", "stats"]


# ----------------------------------------------------------------------
# M2: a command must reach an available zone and show
# ----------------------------------------------------------------------


class TestACommandMustReachTheZoneAndShow:
    """Review M2: HA's entity services skip an unavailable entity without an
    error, so the controller booked a switch-on that never happened (and, with
    the old 5-minute give-up, lost the anchor)."""

    @aio
    async def test_an_unavailable_zone_is_a_failed_command_and_nothing_is_sent(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.heater_unavailable = True
        rig.hass.put(WATER_HEATER, "unavailable")
        await rig.cool(1200)                                 # the 07:00 anchor
        assert rig.starts() == []                            # no call to an entity that is not there
        command = rig.entity.extra_state_attributes["last_tado_command"]
        assert command["ok"] is False and "unavailable" in command["error"]
        assert WATER_HEATER in command["error"]
        assert "switch_on_failed" in rig.entity.extra_state_attributes["warnings"]
        assert any("switch-on failed" in line and "unavailable" in line for line in lines(rig))

    @aio
    async def test_a_missing_zone_entity_is_a_failed_command_too(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.remove(WATER_HEATER)
        await rig.cool(1200)
        assert rig.starts() == []
        error = rig.entity.extra_state_attributes["last_tado_command"]["error"]
        assert "does not exist" in error

    @aio
    async def test_the_anchor_starts_when_the_zone_comes_back_within_the_window(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.heater_unavailable = True
        rig.hass.put(WATER_HEATER, "unavailable")
        await rig.cool(2400)                                 # 07:20, past the first 5 minutes
        assert rig.starts() == [] and rig.own_on is False
        rig.heater_unavailable = False
        rig.hass.emit(WATER_HEATER, "auto")
        await rig.cool(600)
        assert len(rig.starts()) == 1 and rig.own_on is True
        assert "07:20:00" <= hm(rig.starts()[0][0]) <= "07:26:00"
        assert rig.manager.controller.run.kind == "anchor"

    @aio
    async def test_a_call_that_lands_and_does_nothing_is_sent_again_after_the_cloud_lag(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.swallow_calls = 1
        await rig.cool(1500)                                 # 07:05
        times = [hm(t) for t in started(rig)]
        assert len(times) == 2 and times[0] == "07:00:00"
        assert "07:05:00" <= times[1] <= "07:06:00"          # verify_s 300 s, then the step
        assert rig.own_on is True
        assert any("Tado does not show the switch-on after 300 s" in line for line in lines(rig))

    @aio
    async def test_a_hand_back_that_does_not_show_is_sent_again_then_reported(self, monkeypatch):
        rig, start = await day_rig(monkeypatch)
        await rig.replay(start, utc(4, 19, 0, 30), outside=False)
        assert rig.own_on is True
        rig.swallow_calls = 1
        await rig.replay(utc(4, 19, 0, 30), utc(4, 19, 12), outside=False)
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01", "19:06"]
        assert rig.own_on is False
        assert "stop_unconfirmed" not in rig.manager.controller.warnings

    @aio
    async def test_a_hand_back_that_never_shows_is_reported_and_left_to_the_tado_timer(
            self, monkeypatch):
        rig, start = await day_rig(monkeypatch)
        await rig.replay(start, utc(4, 19, 0, 30), outside=False)
        rig.swallow_calls = 10
        await rig.replay(utc(4, 19, 0, 30), utc(4, 19, 30), outside=False)
        assert len(stopped(rig)) == 3                        # the stop and two resends
        assert "stop_unconfirmed" in rig.manager.controller.warnings
        assert ("roomstat", "hw1_hw_commands_failing") in rig.hass.issues
        assert any("giving up, its timer ends the run" in line for line in lines(rig))

    @aio
    async def test_a_scheduled_anchor_keeps_trying_past_the_first_five_minutes(self, monkeypatch):
        # The second review's test as it was (fourth review MAJOR 1): Tado API
        # errors, the entity available.  Each switch-on raises; the refresh
        # after it shows the zone without heat, so Tado did not take it and
        # the run is owed.
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.call_error = hw_entity.HomeAssistantError("Tado is down")
        rig.hass.call_failures_left = 10_000
        await rig.cool(3600)                                 # 07:40
        attempts = [hm(t) for t in started(rig)]
        assert len(attempts) >= 5 + 6                        # a minute apart, then every 5 minutes
        assert attempts[-1] > "07:30:00"
        assert ("roomstat", "hw1_hw_commands_failing") in rig.hass.issues
        assert any("keeps failing: trying every 5 min" in line for line in lines(rig))
        rig.hass.call_failures_left = 0
        await rig.cool(600)
        assert rig.own_on is True
        assert rig.manager.controller.run.kind == "anchor"
        assert ("roomstat", "hw1_hw_commands_failing") not in rig.hass.issues

    @aio
    async def test_a_scheduled_anchor_is_given_up_ninety_minutes_before_the_next_one(
            self, monkeypatch):
        # The second review's test as it was (fourth review MAJOR 1).
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.call_error = hw_entity.HomeAssistantError("Tado is down")
        rig.hass.call_failures_left = 10_000
        await rig.cool(6 * 3600)                             # to 12:40: past 12:30
        assert any("run given up" in line for line in lines(rig))
        assert rig.manager.controller.run is None
        rig.hass.call_failures_left = 0
        await rig.cool(2 * 3600)                             # the 14:00 anchor goes through
        after = [hm(t) for t in started(rig) if t >= utc(5, 13, 0)]
        assert after[0] == "14:00:00"

    @aio
    async def test_a_scheduled_anchor_keeps_trying_while_the_zone_is_unavailable(
            self, monkeypatch):
        # Third review: calls that cannot be sent (the zone unavailable) are
        # the certain failure the long retry is for; nothing goes out.
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        tries = []
        real = rig.manager.controller.command_result

        def spy(action, outcome, now, error=None):
            tries.append((now, outcome))
            return real(action, outcome, now, error)

        rig.manager.controller.command_result = spy
        rig.set_zone_available(False)
        await rig.cool(3600)                                 # 07:40
        attempts = [hm(t) for t, outcome in tries if outcome == "not_sent"]
        assert rig.starts() == []
        assert len(attempts) >= 5 + 6                        # a minute apart, then every 5 minutes
        assert attempts[-1] > "07:30:00"
        assert ("roomstat", "hw1_hw_commands_failing") in rig.hass.issues
        assert any("keeps failing: trying every 5 min" in line for line in lines(rig))
        rig.set_zone_available(True)
        await rig.cool(600)
        assert rig.own_on is True
        assert rig.manager.controller.run.kind == "anchor"
        assert ("roomstat", "hw1_hw_commands_failing") not in rig.hass.issues

    @aio
    async def test_a_scheduled_anchor_is_given_up_while_the_zone_stays_unavailable(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.set_zone_available(False)
        await rig.cool(6 * 3600)                             # to 12:40: past 12:30
        assert any("run given up" in line for line in lines(rig))
        assert rig.manager.controller.run is None
        rig.set_zone_available(True)
        await rig.cool(2 * 3600)                             # the 14:00 anchor goes through
        after = [hm(t) for t in started(rig) if t >= utc(5, 13, 0)]
        assert after[0] == "14:00:00"

    @aio
    async def test_a_button_run_is_not_retried_for_hours(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        rig.set_zone_available(False)
        await rig.cool(120)
        tries = []
        real = rig.manager.controller.command_result

        def spy(action, outcome, now, error=None):
            tries.append(action)
            return real(action, outcome, now, error)

        rig.manager.controller.command_result = spy
        started_ok, reason = await rig.manager.async_request_run(False)
        await rig.cool(1200)
        assert tries.count("timer_on") <= 6                  # the first window only
        assert any("run given up" in line for line in lines(rig))

    def test_the_manifest_does_not_need_tado(self):
        # Third review m6: no ``after_dependencies`` either (it made every
        # room wait for Tado's setup); a Tado entity that is not there yet is
        # a command not sent, retried (test_hotwater_review3.py).
        manifest = json.loads((_ROOT / "manifest.json").read_text(encoding="utf-8"))
        assert "tado" not in manifest.get("after_dependencies", [])
        assert "tado" not in manifest["dependencies"]


# ----------------------------------------------------------------------
# M3: an overlay whose end is not known is taken as MANUAL
# ----------------------------------------------------------------------


class TestAnOverlayWithNoKnownEndIsManual:
    """Review M3: with the zone's overlay sensor missing, a MANUAL heat started
    outside Roomstat was treated as bounded by a timer it did not have, and
    ran for ever."""

    async def _outside_heat(self, monkeypatch, *, prepare, minutes=95):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0), start_entity=False)
        prepare(rig)
        await rig.build()
        await rig.cool(120)
        rig.set_outside(True)                                # a heat from the app
        await rig.cool(minutes * 60)
        return rig

    @aio
    async def test_no_overlay_sensor_at_all_the_heat_is_handed_back_at_the_cap(self, monkeypatch):
        def prepare(rig):
            rig.overlay_present = False
            rig.hass.remove(OVERLAY)

        rig = await self._outside_heat(monkeypatch, prepare=prepare)
        (stop,) = rig.stops()
        assert "09:14:00" <= hm(stop[0]) <= "09:19:00"       # 75 min after it was seen, near 08:02
        assert any("a MANUAL heat from outside has run 75 min" in line for line in lines(rig))
        assert rig.manager.overlay_problem == "missing"

    @aio
    async def test_an_unavailable_overlay_sensor_is_the_same(self, monkeypatch):
        def prepare(rig):
            rig.overlay_present = False
            rig.hass.put(OVERLAY, "unavailable", {})

        rig = await self._outside_heat(monkeypatch, prepare=prepare)
        assert len(rig.stops()) == 1
        assert rig.manager.overlay_problem == "unavailable"

    @aio
    async def test_a_sensor_that_says_nothing_about_the_end_is_the_same(self, monkeypatch):
        def prepare(rig):
            rig.overlay_present = False
            rig.hass.put(OVERLAY, "on", {})                  # present, no termination

        rig = await self._outside_heat(monkeypatch, prepare=prepare, minutes=10)
        assert rig.manager.overlay_problem is None and rig.manager.overlay_end_unknown is True
        assert rig.manager.overlay_sensor_problem(rig.clock.now) == "says nothing about the end"
        await rig.cool(85 * 60)
        assert len(rig.stops()) == 1

    @aio
    async def test_a_timer_overlay_that_the_sensor_reports_is_left_to_run(self, monkeypatch):
        rig = await self._outside_heat(monkeypatch, prepare=lambda rig: None)
        assert rig.stops() == []
        assert rig.manager.tado_heat_manual is False
        assert rig.manager.overlay_sensor_problem(rig.clock.now) is None

    @aio
    async def test_a_manual_overlay_is_handed_back_at_the_cap_as_before(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        rig.set_outside(True, manual=True)
        await rig.cool(95 * 60)
        assert len(rig.stops()) == 1

    @aio
    async def test_the_cloud_lag_of_the_sensor_does_not_make_a_timer_manual(self, monkeypatch):
        """The water heater shows heat a minute before its overlay sensor does:
        the grace keeps that from being read as an overlay with no end."""
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        rig.hass.put(OVERLAY, "off", {"termination": None})
        rig.hass.emit(WATER_HEATER, "heat", {})
        await rig.cool(60)
        assert rig.manager.tado_heat_manual is False         # inside the grace
        rig.hass.emit(OVERLAY, "on", {"termination": "TIMER"})
        await rig.cool(300)
        assert rig.manager.tado_heat_manual is False
        assert rig.manager.overlay_end_unknown is False

    @aio
    async def test_a_missing_sensor_is_a_repair_after_five_minutes_and_a_log_line(
            self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0), start_entity=False)
        rig.overlay_present = False
        rig.hass.remove(OVERLAY)
        with caplog.at_level(logging.WARNING):
            await rig.build()
            await rig.cool(240)
            assert ("roomstat", "hw1_hw_overlay_sensor") not in rig.hass.issues
            await rig.cool(180)
        assert ("roomstat", "hw1_hw_overlay_sensor") in rig.hass.issues
        assert "overlay_sensor" in rig.manager.problem_reason()
        assert sum("overlay sensor of the hot water zone is missing" in r.getMessage()
                   for r in caplog.records) == 1
        assert any("overlay sensor of the hot water zone is missing" in line for line in lines(rig))
        # It comes back: the repair clears.
        rig.overlay_present = True
        rig.hass.put(OVERLAY, "off", {"termination": None})
        rig.hass.entity_registry.entries[OVERLAY] = type(rig.hass.entity_registry.entries.get(
            WATER_HEATER))(OVERLAY, "tado_device")
        await rig.cool(120)
        assert ("roomstat", "hw1_hw_overlay_sensor") not in rig.hass.issues

    @aio
    async def test_tado_loading_after_roomstat_logs_no_warning(self, monkeypatch, caplog):
        """2.28.5: at every Home Assistant start the Tado entities load after
        Roomstat, so the overlay sensor reads missing, then unavailable, for
        seconds; until then each logged a warning and an activity line.  A
        warning now waits for the problem to last OVERLAY_UNKNOWN_GRACE_S."""
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0), start_entity=False)
        rig.overlay_present = False
        rig.hass.remove(OVERLAY)
        with caplog.at_level(logging.WARNING):
            await rig.build()
            await rig.cool(30)
            assert rig.manager.overlay_problem == "missing"
            rig.hass.put(OVERLAY, "unavailable", {})
            rig.hass.entity_registry.entries[OVERLAY] = type(
                rig.hass.entity_registry.entries.get(WATER_HEATER))(OVERLAY, "tado_device")
            await rig.cool(60)
            assert rig.manager.overlay_problem == "unavailable"
            rig.overlay_present = True
            rig.hass.put(OVERLAY, "off", {"termination": None})
            await rig.cool(600)
        assert rig.manager.overlay_problem is None
        assert not any("overlay sensor" in r.getMessage() for r in caplog.records)
        assert not any("overlay sensor" in line for line in lines(rig))

    @aio
    async def test_a_problem_that_lasts_is_warned_once_and_again_after_a_fix(
            self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        with caplog.at_level(logging.WARNING):
            rig.hass.put(OVERLAY, "unavailable", {})
            await rig.cool(150)
            assert not any("overlay sensor" in r.getMessage() for r in caplog.records)
            await rig.cool(60)
            await rig.cool(600)
            first = [r for r in caplog.records if "overlay sensor" in r.getMessage()]
            assert len(first) == 1 and "is unavailable" in first[0].getMessage()
            rig.hass.put(OVERLAY, "off", {"termination": None})
            await rig.cool(120)
            rig.hass.put(OVERLAY, "unavailable", {})
            await rig.cool(240)
        assert sum("overlay sensor" in r.getMessage() for r in caplog.records) == 2

    @aio
    async def test_the_control_is_the_same_inside_the_grace(self, monkeypatch):
        """Only the warning waits: a heat from outside with no overlay sensor
        is still taken as MANUAL after OVERLAY_UNKNOWN_GRACE_S."""
        def prepare(rig):
            rig.overlay_present = False
            rig.hass.remove(OVERLAY)

        rig = await self._outside_heat(monkeypatch, prepare=prepare, minutes=4)
        assert rig.manager.tado_heat_manual is True

# ----------------------------------------------------------------------
# M4: a vacation is armed by an absence
# ----------------------------------------------------------------------


class TestAVacationSwitchedOnAtHomeStaysOn:
    """Review M4: the vacation ended as soon as it began when someone was
    home, with a 120-minute full cycle.  People set it before they leave."""

    @aio
    async def test_switched_on_with_someone_home_it_stays_on_and_runs_nothing(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))      # presence is on
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(3600)
        assert rig.entity.is_away_mode_on is True
        assert rig.entity.extra_state_attributes["phase"] == "vacation"
        assert rig.starts() == []
        assert rig.manager.controller.vacation_armed is False

    @aio
    async def test_away_then_back_is_one_full_cycle_and_ends_the_vacation(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(600)
        await rig.set(PRESENCE, "off")
        await rig.cool(1800)
        assert rig.manager.controller.vacation_armed is True and rig.starts() == []
        await rig.set(PRESENCE, "on")
        await rig.cool(120)
        (call,) = rig.starts()
        assert call[3]["time_period"] == "02:00:00"
        assert rig.entity.is_away_mode_on is False
        assert rig.manager.controller.run.kind == "vacation_return"

    @aio
    async def test_a_restart_before_anyone_left_keeps_it_unarmed(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(300)
        await rig.crash()
        assert rig.entity.is_away_mode_on is True
        await rig.cool(600)
        assert rig.manager.controller.vacation_armed is False and rig.starts() == []
        await rig.set(PRESENCE, "off")
        await rig.cool(300)
        await rig.crash()                                    # restart while away: armed, kept
        assert rig.manager.controller.vacation_armed is True
        await rig.set(PRESENCE, "on")
        await rig.cool(120)
        assert len(rig.starts()) == 1 and rig.entity.is_away_mode_on is False

    @aio
    async def test_a_restart_with_someone_home_again_after_the_return_does_not_start_another(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(300)
        await rig.set(PRESENCE, "on")
        await rig.cool(300)
        assert len(rig.starts()) == 1
        control = len(rig.starts())
        await rig.cool(600)
        with_no_crash = len(rig.starts())                    # the run's own no-flame retry
        rig2 = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig2.set(PRESENCE, "off")
        await rig2.entity.async_turn_away_mode_on()
        await rig2.cool(300)
        await rig2.set(PRESENCE, "on")
        await rig2.cool(300)
        await rig2.crash()
        await rig2.cool(600)
        assert control == 1 and len(rig2.starts()) == with_no_crash
        assert rig2.entity.is_away_mode_on is False

    @aio
    async def test_a_run_asked_for_during_a_vacation_is_refused_with_the_way_out(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(120)
        started_ok, reason = await rig.manager.async_request_run(False)
        assert started_ok is False and "vacation is on" in reason and "away mode" in reason
        assert any("run not started: vacation is on" in line for line in lines(rig))
        assert rig.starts() == []
        with pytest.raises(Exception, match="vacation is on"):
            await rig.service("hot_water_run")
        await rig.entity.async_turn_away_mode_off()
        started_ok, _ = await rig.manager.async_request_run(False)
        assert started_ok is True


# ----------------------------------------------------------------------
# M5: the recorder
# ----------------------------------------------------------------------


def full_signature(entity):
    """What makes Home Assistant fire a state change, and the recorder write a
    row: the state or any attribute (``_unrecorded_attributes`` only keeps the
    attribute blob out of the database)."""
    attrs = getattr(entity, "extra_state_attributes", None) or {}
    if hasattr(entity, "current_operation"):
        state = (entity.current_operation, entity.is_away_mode_on)
    elif hasattr(entity, "native_value"):
        state = entity.native_value
    else:
        state = entity.is_on
    return json.dumps([str(state), attrs], sort_keys=True, default=str)


async def count_rows(rig, start, end, *, step=30):
    from tests.test_hotwater_platforms import by_id

    found = {e: x for e, x in by_id(rig).items() if not e.startswith("button.")}
    previous = {e: full_signature(x) for e, x in found.items()}
    rows: dict[str, int] = {}
    t = start
    while t < end:
        t += step
        await rig.replay(rig.clock.now, t, outside=False)
        for entity_id, entity in found.items():
            now = full_signature(entity)
            if now != previous[entity_id]:
                rows[entity_id] = rows.get(entity_id, 0) + 1
            previous[entity_id] = now
    return rows


class TestTheRecorderDuringABurn:
    """Review M5: the daily counters included the burn in progress and moved at
    every pipe report (an estimated 6,000 rows a day); the water heater's
    volatile attributes did the same, unrecorded or not."""

    async def _hour(self, monkeypatch):
        from tests.test_hotwater_platforms import house

        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS_NO_BUFFER)
        await rig.replay(start, utc(4, 18, 30), outside=False)
        return rig

    @aio
    async def test_an_hour_with_burns_and_a_run_in_progress_has_a_ceiling_per_entity(
            self, monkeypatch):
        rig = await self._hour(monkeypatch)
        burns_before = len(rig.manager.stats.records())
        rows = await count_rows(rig, utc(4, 18, 30), utc(4, 19, 30))
        burns = len(rig.manager.stats.records()) - burns_before
        assert burns >= 2 and len(rig.starts()) == 1 and len(rig.stops()) == 1   # a run and burns
        # Every entity moves with a burn's start or end, never with a report: at
        # most one row for each end and one for each start, and a few for what
        # the run itself changes.  (The unthrottled version had 60-180 each.)
        ceiling = 2 * burns + 4
        for entity_id, count in rows.items():
            limit = {"water_heater.roomstat_hot_water": 12,
                     "sensor.roomstat_boiler_status": 2 * burns + 6}.get(entity_id, ceiling)
            assert count <= limit, (entity_id, count, limit, rows)
        assert sum(rows.values()) <= 14 * burns + 20, rows

    @aio
    async def test_the_day_counters_do_not_move_during_a_burn(self, monkeypatch):
        rig = await self._hour(monkeypatch)
        from tests.test_hotwater_platforms import by_id

        found = by_id(rig)
        daily = [e for e in found if e.endswith("_today") and e.startswith("sensor.")
                 and "degree" not in e and "saving" not in e]
        # Follow one burn: a flame is lit between 18:45 and 19:01.
        while rig.manager.stats.open_burn_s is None:
            await rig.replay(rig.clock.now, rig.clock.now + 30, outside=False)
            assert rig.clock.now < utc(4, 19, 0)
        await rig.replay(rig.clock.now, rig.clock.now + 60, outside=False)
        assert rig.manager.stats.open_burn_s is not None
        before = {e: found[e].native_value for e in daily}
        end = rig.clock.now + 90
        await rig.replay(rig.clock.now, end, outside=False)
        assert rig.manager.stats.open_burn_s is not None     # still burning
        assert {e: found[e].native_value for e in daily} == before

    @aio
    async def test_the_counters_catch_up_when_the_burn_ends(self, monkeypatch):
        rig = await self._hour(monkeypatch)
        from tests.test_hotwater_platforms import by_id

        sensor = by_id(rig)["sensor.roomstat_boiler_gas_today"]
        before = sensor.native_value
        await rig.replay(rig.clock.now, utc(4, 19, 30), outside=False)
        assert sensor.native_value > before

    @aio
    async def test_the_control_the_old_live_counters_wrote_far_more_rows(self, monkeypatch):
        """The counting itself would have seen the old behaviour: with the open
        burn counted again the daily counters change at every report."""
        rig = await self._hour(monkeypatch)
        real = rig.manager.stats.today
        rig.manager.stats.today = lambda now, live=False: real(now, live=True)
        rows = await count_rows(rig, utc(4, 18, 30), utc(4, 19, 30))
        assert rows["sensor.roomstat_boiler_gas_today"] > 15
        assert rows["sensor.roomstat_boiler_gas_today"] > 3 * 2

    @aio
    async def test_the_water_heaters_moving_attributes_are_held_between_reads(self, monkeypatch):
        rig = await self._hour(monkeypatch)
        entity = rig.entity
        while entity.extra_state_attributes["phase"] != "heating":
            await rig.replay(rig.clock.now, rig.clock.now + 30, outside=False)
            assert rig.clock.now < utc(4, 19, 0)
        first = entity.extra_state_attributes
        read_at = entity._held[1]
        values = {k: first[k] for k in water_heater.VOLATILE}
        reads = 0
        while rig.clock.now - read_at < water_heater.VOLATILE_REFRESH_S - 60:
            await rig.replay(rig.clock.now, rig.clock.now + 30, outside=False)
            if entity.extra_state_attributes["phase"] != "heating":
                break
            reads += 1
            assert {k: entity.extra_state_attributes[k] for k in water_heater.VOLATILE} == values
        assert reads >= 3
        # Past the refresh time the values are read again.
        if entity.extra_state_attributes["phase"] == "heating":
            await rig.replay(rig.clock.now, read_at + water_heater.VOLATILE_REFRESH_S + 30,
                             outside=False)
            entity.extra_state_attributes
            assert entity._held[1] > read_at

    @aio
    async def test_the_store_estimate_is_in_half_degrees(self, monkeypatch):
        rig = await self._hour(monkeypatch)
        from tests.test_hotwater_platforms import by_id

        sensor = by_id(rig)["sensor.roomstat_hot_water_store_estimate"]
        for _ in range(20):
            await rig.replay(rig.clock.now, rig.clock.now + 180, outside=False)
            value = sensor.native_value
            assert value is None or value * 2 == int(value * 2)


# ----------------------------------------------------------------------
# The minors
# ----------------------------------------------------------------------

# Home Assistant's DEVICE_CLASS_STATE_CLASSES for the device classes the hot
# water sensors use (homeassistant/components/sensor/const.py, 2026.x): a
# combination outside it is a warning in the log.
ALLOWED_STATE_CLASSES = {
    "energy": {"total", "total_increasing"},
    "gas": {"total", "total_increasing"},
    "duration": {"measurement", "total", "total_increasing"},
    "temperature": {"measurement"},
    "enum": set(),
    "timestamp": set(),
}


class TestTheSensorsAreValid:
    def test_every_device_class_has_a_state_class_home_assistant_accepts(self):
        import importlib

        sensors = importlib.import_module("roomstat_e2e.hotwater_sensors")
        checked = 0
        for description in sensors.DESCRIPTIONS:
            device_class = getattr(description.device_class, "value", description.device_class)
            state_class = getattr(description.state_class, "value", description.state_class)
            if device_class is None:
                continue
            assert device_class in ALLOWED_STATE_CLASSES, (description.key, device_class)
            allowed = ALLOWED_STATE_CLASSES[device_class]
            if state_class is None:
                continue
            assert state_class in allowed, (description.key, device_class, state_class)
            checked += 1
        assert checked >= 15

    def test_the_last_gas_interval_is_not_an_energy_sensor(self):
        import importlib

        sensors = importlib.import_module("roomstat_e2e.hotwater_sensors")
        (description,) = [d for d in sensors.DESCRIPTIONS if d.key == "gas_measured_last_interval"]
        assert description.device_class is None
        assert description.native_unit_of_measurement == "kWh"
        assert getattr(description.state_class, "value", description.state_class) == "measurement"

    @aio
    async def test_a_figure_that_cannot_be_worked_out_is_logged_once_per_distinct_error(
            self, monkeypatch, caplog):
        from tests.test_hotwater_platforms import by_id, house

        rig = await house(monkeypatch, utc(5, 6, 0))
        sensor = by_id(rig)["sensor.roomstat_boiler_starts_today"]
        failing = {"error": RuntimeError("first")}

        def broken(manager, now):
            raise failing["error"]

        # A copy on this entity only (the description is shared, module-level
        # state: changing it in place broke later tests; fifth review MINOR 5).
        monkeypatch.setattr(sensor, "entity_description",
                            dataclasses.replace(sensor.entity_description, value_fn=broken))
        with caplog.at_level(logging.ERROR):
            for _ in range(5):
                assert sensor.native_value is None
            first = [r for r in caplog.records if "starts_today" in r.getMessage()]
            assert len(first) == 1 and first[0].exc_info is not None
            assert "first" in first[0].getMessage()
            failing["error"] = ValueError("second")
            assert sensor.native_value is None
        second = [r for r in caplog.records if "starts_today" in r.getMessage()]
        assert len(second) == 2 and "second" in second[1].getMessage()

    @aio
    async def test_a_failing_attribute_is_logged_too(self, monkeypatch, caplog):
        from tests.test_hotwater_platforms import by_id, house

        rig = await house(monkeypatch, utc(5, 6, 0))
        sensor = by_id(rig)["sensor.roomstat_boiler_gas_today"]

        def broken(manager, now):
            raise RuntimeError("attrs")

        monkeypatch.setattr(sensor, "entity_description",
                            dataclasses.replace(sensor.entity_description, attrs_fn=broken))
        with caplog.at_level(logging.ERROR):
            assert sensor.extra_state_attributes is None
            assert sensor.extra_state_attributes is None
        assert len([r for r in caplog.records if "attributes could not be worked out" in r.getMessage()]) == 1


class TestTheCommandPacerWorstCase:
    """Review minor: the pacer is shared with the rooms (5 s apart), so a stop
    may queue behind their commands; tests ran it at spacing 0."""

    @aio
    async def test_a_stop_queued_behind_room_commands_waits_its_turn_and_still_goes_out(
            self, monkeypatch):
        import time

        rig, start = await day_rig(monkeypatch)
        await rig.replay(start, utc(4, 19, 0, 30), outside=False)
        assert rig.own_on is True
        from roomstat_e2e.climate_controllers import CommandPacer

        pacer = CommandPacer(5.0)
        monkeypatch.setattr(hw_entity, "COMMAND_PACER", pacer)
        rooms = 4                                            # the four rooms' commands, just before
        for _ in range(rooms):
            pacer.reserve(time.monotonic())
        waited: list[float] = []

        async def sleep(seconds):
            waited.append(seconds)
            rig.clock.now += seconds

        monkeypatch.setattr(hw_entity.asyncio, "sleep", sleep)
        await rig.replay(rig.clock.now, utc(4, 19, 5), outside=False)
        (delay,) = waited
        assert 5.0 * rooms - 1.0 <= delay <= 5.0 * rooms        # behind the four, 20 s at worst here
        assert rig.own_on is False                            # the stop went out
        assert [hm(t)[:5] for t in stopped(rig)] == ["19:01"]
        # The controller waits a command's answer for RESULT_TIMEOUT_S: the wait
        # may not come near it (4 rooms + this one = 25 s of its 120 s).
        assert delay < 120.0 / 2

    def test_the_worst_case_is_documented(self):
        text = (_ROOT / "hotwater_entity.py").read_text(encoding="utf-8")
        assert "worst case" in text and "TRV_COMMAND_SPACING_S" in text


class TestTheGasReadingTime:
    """Review minor: ``at`` with no offset was read in the process's time
    zone, not Home Assistant's."""

    def test_a_time_with_no_offset_is_local_time(self):
        import datetime as dt
        import importlib
        from zoneinfo import ZoneInfo

        services = importlib.import_module("roomstat_e2e.hotwater_services")
        london = ZoneInfo("Europe/London")
        summer = services.reading_timestamp(dt.datetime(2026, 6, 15, 12, 0), london)
        assert dt.datetime.fromtimestamp(summer, dt.UTC).hour == 11       # BST: an hour behind UTC
        winter = services.reading_timestamp(dt.datetime(2026, 12, 5, 12, 0), london)
        assert dt.datetime.fromtimestamp(winter, dt.UTC).hour == 12

    def test_around_midnight_and_the_clock_changes(self):
        import datetime as dt
        import importlib
        from zoneinfo import ZoneInfo

        services = importlib.import_module("roomstat_e2e.hotwater_services")
        london = ZoneInfo("Europe/London")

        def utc_of(*args):
            return dt.datetime.fromtimestamp(
                services.reading_timestamp(dt.datetime(*args), london), dt.UTC)

        assert utc_of(2026, 6, 15, 0, 0) == dt.datetime(2026, 6, 14, 23, 0, tzinfo=dt.UTC)
        assert utc_of(2026, 6, 14, 23, 59) == dt.datetime(2026, 6, 14, 22, 59, tzinfo=dt.UTC)
        # Clocks go back on 25 Oct 2026 at 02:00 BST: 01:30 happens twice; the first.
        assert utc_of(2026, 10, 25, 1, 30) == dt.datetime(2026, 10, 25, 0, 30, tzinfo=dt.UTC)
        assert utc_of(2026, 10, 25, 2, 30) == dt.datetime(2026, 10, 25, 2, 30, tzinfo=dt.UTC)
        # Clocks go forward on 29 Mar 2026 at 01:00: 01:30 does not exist.
        assert utc_of(2026, 3, 29, 0, 30) == dt.datetime(2026, 3, 29, 0, 30, tzinfo=dt.UTC)
        assert utc_of(2026, 3, 29, 2, 30) == dt.datetime(2026, 3, 29, 1, 30, tzinfo=dt.UTC)
        skipped = utc_of(2026, 3, 29, 1, 30)
        assert dt.datetime(2026, 3, 29, 0, 30, tzinfo=dt.UTC) <= skipped <= dt.datetime(
            2026, 3, 29, 1, 30, tzinfo=dt.UTC)

    def test_a_time_with_an_offset_and_none_are_left_alone(self):
        import datetime as dt
        import importlib

        services = importlib.import_module("roomstat_e2e.hotwater_services")
        aware = dt.datetime(2026, 6, 15, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))
        assert services.reading_timestamp(aware) == aware.timestamp()
        assert services.reading_timestamp(None) is None

    @aio
    async def test_through_the_service_the_reading_is_at_the_local_time(self, monkeypatch):
        import datetime as dt
        from zoneinfo import ZoneInfo

        rig = await Rig.create(monkeypatch, start=utc(6, 12, 0, month=6))
        rig.manager.tz = ZoneInfo("Europe/London")
        await rig.service("add_gas_meter_reading", {"reading": 2000.0, "at": "2026-06-06 08:00:00"})
        (reading,) = [r for r in rig.manager.stats.gas._readings if r[1] == 2000.0]
        stamp = dt.datetime.fromtimestamp(reading[0], dt.UTC)
        assert stamp == dt.datetime(2026, 6, 6, 7, 0, tzinfo=dt.UTC)       # 08:00 BST


class TestTheOptionsFlowKeepsWhatItDoesNotShow:
    def test_an_option_the_form_does_not_have_is_kept(self):
        import importlib

        ho = importlib.import_module("roomstat_e2e.hotwater_options")
        previous = {"hw_future_option": 42, "hw_extra_zones": [], "hw_anchor_1": "06:00"}
        flat = {ho.CONF_HW_WATER_HEATER: "water_heater.a", ho.CONF_HW_FLOW: "sensor.f",
                ho.CONF_HW_RETURN: "sensor.r", ho.CONF_HW_ANCHOR_1: "07:00:00",
                ho.CONF_HW_ANCHOR_2: "14:00:00", ho.CONF_HW_ANCHOR_3: "21:00:00",
                ho.CONF_HW_PRESENCE: ""}
        saved = ho.options_from_form(flat, previous)
        assert saved["hw_future_option"] == 42
        assert saved[ho.CONF_HW_ANCHOR_1] == "07:00"            # the form's value wins
        assert ho.CONF_HW_PRESENCE not in saved                 # a field left empty is removed

    def test_an_emptied_form_field_is_not_brought_back_from_the_old_options(self):
        import importlib

        ho = importlib.import_module("roomstat_e2e.hotwater_options")
        previous = {ho.CONF_HW_PRESENCE: "input_boolean.home", ho.CONF_HW_OUTDOOR: "sensor.out"}
        flat = {ho.CONF_HW_WATER_HEATER: "water_heater.a", ho.CONF_HW_FLOW: "sensor.f",
                ho.CONF_HW_RETURN: "sensor.r"}
        saved = ho.options_from_form(flat, previous)
        assert ho.CONF_HW_PRESENCE not in saved and ho.CONF_HW_OUTDOOR not in saved

    def test_every_option_the_form_writes_is_a_form_key(self):
        import importlib

        ho = importlib.import_module("roomstat_e2e.hotwater_options")
        written = set(ho.default_options()) | set(ho.ENTITY_KEYS) | {ho.CONF_HW_EXTRA_ZONES}
        assert written <= ho.form_option_keys()
