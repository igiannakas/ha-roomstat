"""The hot water manager and its water heater entity, end to end.

Runs the real ``HotWaterManager`` and ``RoomstatHotWater`` on the stub Home
Assistant (tests/hotwater_rig.py): a simulated Tado water heater that holds
every command as Tado does, the boiler's pipe sensors driven by the recorded
pipes of 4-5 Dec 2026, fake Roomstat rooms, the shared command pacer and the
statistics' Store.  The controller's and the statistics' own rules are tested
on their own (test_hotwater_controller.py, test_boiler_stats.py); what is
tested here is what this module adds: the wiring, the calls, the saved state
and the failure paths.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import functools
import json
import logging

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import (
    ARRIVAL,
    CLOSE,
    FLOW,
    GAS_METER,
    PRESENCE,
    RETURN,
    WATER_HEATER,
    Rig,
    hw_entity,
    utc,
    water_heater,
)

pytestmark = e2e

# The old schedule's windows as anchors (the controller's own replay uses the
# same, test_hotwater_controller.py ``old_windows``).
OLD_WINDOWS = {"hw_anchor_1": "18:45", "hw_anchor_2": "02:45", "hw_anchor_3": "10:45",
               "hw_full_cycle_weekday": "thu"}
# The old windows with buffer runs off, for the tests of the anchor runs
# themselves: the recording is open loop, and since 2.28.1 (no reheat gap
# for a buffer attempt) the room's cut-out at 19:07:41, 6 min after the
# 18:45 run's efficient stop, starts a buffer run at 19:13:09 (the 5 Dec
# morning's the same at 06:38:47), which those tests are not about.
OLD_WINDOWS_NO_BUFFER = {**OLD_WINDOWS, "hw_buffer": False}
SATURDAY = {"hw_anchor_1": "02:45", "hw_anchor_2": "10:45", "hw_anchor_3": "21:00",
            "hw_full_cycle_weekday": "sat"}


def aio(fn):
    """Run an async test body (the manager's tasks need one running loop)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        asyncio.run(fn(*args, **kwargs))
    return wrapper


async def recorded_day(monkeypatch, start, options=None, *, outside=False):
    """A rig on the recorded day at ``start`` with the four rooms."""
    rig = await Rig.create(monkeypatch, start=start, options=options, start_entity=False)
    rig.prime_recording(start, outside=outside)
    await rig.build()
    return rig


def at(rig_calls, ts):
    return [c for c in rig_calls if c[0] == ts]


def lines(rig):
    return rig.manager.activity_log_lines()


def hm(ts):
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%H:%M:%S")


# ----------------------------------------------------------------------
# Setup
# ----------------------------------------------------------------------


class TestSetup:
    @aio
    async def test_the_entity_starts_the_manager(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        assert rig.manager.started
        assert rig.entity.available
        assert rig.entity.current_operation == "auto"
        assert rig.entity.is_away_mode_on is False
        assert rig.entity.entity_id == "water_heater.roomstat_hot_water"
        assert rig.entity._attr_unique_id == "hw1_water_heater"
        assert rig.entity._attr_operation_list == ["auto", "off"]
        feature = water_heater.WaterHeaterEntityFeature
        assert rig.entity._attr_supported_features == feature.OPERATION_MODE | feature.AWAY_MODE
        assert not rig.entity._attr_supported_features & feature.TARGET_TEMPERATURE
        assert not rig.entity._attr_supported_features & feature.ON_OFF

    @aio
    async def test_the_entity_is_unavailable_until_the_manager_has_started(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0), start_entity=False)
        assert rig.entity.available is False
        await rig.entity.async_added_to_hass()
        assert rig.entity.available is False            # the manager is the entry's
        await rig.manager.async_start()
        assert rig.entity.available is True

    @aio
    async def test_the_device_and_the_name_make_the_entity_id(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        info = rig.entity._attr_device_info
        assert info["name"] == "Roomstat hot water"
        assert info["identifiers"] == {("roomstat", "hw1_hot_water")}
        assert rig.entity._attr_has_entity_name is True
        assert rig.entity._attr_name is None
        assert rig.entity._attr_should_poll is False

    @aio
    async def test_it_listens_to_the_pipes_the_inputs_and_the_meter(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        by_kind = {}
        for tracker in rig.hass.trackers:
            by_kind.setdefault(tracker.kind, []).append(tracker.ids)
        # Both the change and the report of a pipe sensor step the controller:
        # a boiler holding its temperature reports the same value.
        assert {FLOW, RETURN} in by_kind["change"]
        assert {FLOW, RETURN} in by_kind["report"]
        assert {PRESENCE, ARRIVAL, CLOSE, WATER_HEATER} in by_kind["change"]
        assert {GAS_METER} in by_kind["change"]
        assert sorted(every for _cb, every in rig.hass.intervals) == [60.0, 60.0]

    @aio
    async def test_the_start_is_a_line_and_the_seed_readings_are_recorded(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        text = lines(rig)
        assert any("Started: hot water auto" in line for line in text)
        assert any("Gas meter: 7 earlier readings recorded" in line for line in text)
        # The seeds are not added twice by the next start.
        await rig.restart()
        assert not any("earlier readings recorded" in line
                       for line in lines(rig)[:2])

    @aio
    async def test_a_report_with_the_same_value_steps_the_controller(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        await rig.pipes(40.0, 39.0)
        before = rig.manager.controller._last_step
        rig.clock.tick(20.0)
        await rig.pipes(40.0, 39.0)       # unchanged: a state report, not a change
        assert rig.manager.controller._last_step == before + 20.0

    @aio
    async def test_a_pipe_sensor_without_a_state_does_not_break_the_start(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0), start_entity=False)
        rig.hass.remove(FLOW)
        rig.hass.remove(RETURN)
        await rig.entity.async_added_to_hass()
        await rig.manager.async_start()
        assert rig.manager.started
        assert rig.manager.controller.phase.value in ("idle", "timed")

    @aio
    async def test_setup_and_unload_go_through_the_entry(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0), start_entity=False)
        rig.hass.data.clear()
        forwarded = []

        async def forward(entry, platforms):
            forwarded.append(list(platforms))

        rig.hass.config_entries.async_forward_entry_setups = forward
        assert await hw_entity.async_setup_hot_water(rig.hass, rig.entry, ["water_heater"])
        assert forwarded == [["water_heater"]]
        manager = rig.hass.data["roomstat_hot_water"]
        assert isinstance(manager, hw_entity.HotWaterManager)
        assert "roomstat" not in rig.hass.data       # the rooms' data is not touched
        assert await hw_entity.async_unload_hot_water(rig.hass, rig.entry, ["water_heater"])
        assert "roomstat_hot_water" not in rig.hass.data

    @aio
    async def test_a_change_of_options_reloads_the_entry(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        await hw_entity._async_options_updated(rig.hass, rig.entry)
        assert rig.hass.reloads == ["hw1"]

    @aio
    async def test_unloading_stops_listening_and_saves_the_statistics(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 0))
        await rig.manager.async_stop()
        assert rig.manager.started is False
        assert rig.hass.trackers == []
        assert rig.hass.intervals == []
        saved = json.loads(rig.hass.store_data[hw_entity.STORE_KEY])
        assert saved["records"] == [] and "days" in saved


# ----------------------------------------------------------------------
# The recorded day through the manager
# ----------------------------------------------------------------------


class TestScheduledRuns:
    """The runs of the recorded 4-5 Dec on the simulated Tado zone: the
    manager must make the same calls at the same times as the controller's
    own replay (test_hotwater_controller.py)."""

    @aio
    async def test_the_whole_day_with_the_old_windows_as_outside_heat(self, monkeypatch):
        start = utc(4, 18, 0)
        rig = await recorded_day(monkeypatch, start, outside=True)
        await rig.replay(start, utc(5, 14, 15))
        starts = [(t, d["time_period"]) for t, *_ in rig.starts() for d in [_[2]]]
        # 21:00 finds no flame; the zone shows the switch-on, so the no-flame
        # retry sends nothing (third review, P2).  The buffer attempt is the
        # room's cut-out at 06:38:47, 3 min after the early run's efficient
        # stop (2.28.1: no reheat gap for a buffer attempt), and so the same
        # heat-up episode makes none at 08:07:51 (2.28.0's).
        assert [(hm(t), p) for t, p in starts] == [
            ("21:00:00", "01:15:00"), ("06:30:51", "01:15:00"),
            ("06:38:47", "01:15:00"), ("14:00:00", "01:15:00")]
        stops = [t for t, *_ in rig.stops()]
        assert [hm(t) for t in stops][-1] == "14:05:00"
        # Only the two commands the design allows, and never an off (and the
        # refresh of the zone after a command, which changes nothing).
        assert {(d, s) for _t, d, s, _data in rig.hass.service_calls} == {
            ("tado", "set_water_heater_timer"), ("water_heater", "set_operation_mode"),
            ("homeassistant", "update_entity")}
        assert {s for _t, d, s, _data in rig.hass.service_calls if d == "homeassistant"} == {
            "update_entity"}
        assert all(data.get("operation_mode", "auto") == "auto"
                   for _t, _d, _s, data in rig.hass.service_calls)

    @aio
    async def test_the_14_00_anchor_run_stops_at_the_efficient_point(self, monkeypatch):
        start = utc(4, 18, 0)
        rig = await recorded_day(monkeypatch, start, outside=True)
        await rig.replay(start, utc(5, 14, 15))
        assert any("14:00  Hot water run started (14:00 anchor), timer 75 min" in line
                   for line in lines(rig))
        assert any("14:05  Hot water run ends: the efficient point, first burn 3.2 min" in line
                   for line in lines(rig))
        last = rig.manager.controller.last_reheat
        assert last.stop_reason.value == "efficient"
        assert last.kind == "anchor"
        # The Tado timer was ended by our auto, not left to run its 75 minutes.
        assert rig.own_on is False
        assert rig.entity.extra_state_attributes["last_reheat_stop_reason"] == "efficient"

    @aio
    async def test_the_run_stops_as_already_full(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(5, 12, 30), outside=False)
        stop = [t for t, *_ in rig.stops() if utc(5, 10, 0) < t < utc(5, 12, 0)]
        assert len(stop) == 1
        assert utc(5, 10, 48) <= stop[0] <= utc(5, 10, 50)
        assert any("the cylinder was already full" in line for line in lines(rig))
        assert rig.manager.controller.last_reheat.stop_reason.value == "already_full"

    @aio
    async def test_the_run_stops_at_the_efficient_point_on_the_old_windows(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS_NO_BUFFER)
        await rig.replay(start, utc(5, 12, 30), outside=False)
        stops = [hm(t) for t, *_ in rig.stops()]
        assert stops[0].startswith("19:01") and stops[1].startswith("03:01")
        # 18:45 and 02:45.  2.28.0 had a third: the 06:30:51 buffer attempt,
        # which S2 ended at 06:35:59; a buffer run reads no S2 since 2.28.1.
        assert sum("the efficient point" in line for line in lines(rig)) == 2

    @aio
    async def test_the_cut_out_stop_mode_stops_at_the_first_cut_out(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, {**OLD_WINDOWS, "hw_stop_mode": "cut_out"})
        await rig.replay(start, utc(5, 12, 30), outside=False)
        stops = [t for t, *_ in rig.stops()]
        assert hm(stops[0]) == "19:07:41"          # the 18:45 run's first cut-out
        assert any("Hot water run ends: the first cut-out, first burn 20.5 min" in line
                   for line in lines(rig))
        assert rig.manager.controller.last_reheat.stop_reason.value == "cut_out"

    @aio
    async def test_a_buffer_attempt_starts_from_a_rooms_cut_out(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(5, 8, 30), outside=False)
        text = lines(rig)
        assert any("buffer attempt at a room's cut-out" in line for line in text)
        buffer_start = [t for t, *_ in rig.starts() if utc(5, 6, 0) < t < utc(5, 7, 0)]
        assert len(buffer_start) == 1
        assert abs(buffer_start[0] - utc(5, 6, 30, 51)) <= 60
        # The room's heat-up the manager counted from the regulator's modes.
        assert rig.manager._episodes["living"] >= 1
        assert rig.manager._room_stopped_ts is not None

    @aio
    async def test_a_buffer_attempt_minutes_after_a_reheat_hands_back(self, monkeypatch):
        # 2.28.1: the room's cut-out 3 min after the early run's efficient
        # stop starts a buffer attempt (2.28.0 waited 90 min and made one at
        # 08:07:51 that found no relight).  The recording is open loop: the
        # pipes after 06:38:47 are a boiler that got no hot water, so the
        # judge's verdict on them says nothing; the test is that the attempt
        # starts, ends by its rules and hands the zone back.
        start = utc(4, 18, 0)
        rig = await recorded_day(monkeypatch, start, outside=True)
        await rig.replay(start, utc(5, 8, 30))
        starts = [t for t, *_ in rig.starts() if utc(5, 6, 36) < t < utc(5, 8, 30)]
        assert [hm(t) for t in starts] == ["06:38:47"]
        assert any("buffer attempt at a room's cut-out" in line for line in lines(rig))
        assert any("Buffer attempt failed: cut-out 4 min after the relight" in line
                   for line in lines(rig))
        run = [t for t, *_ in rig.stops() if utc(5, 6, 38) < t < utc(5, 8, 30)]
        assert [hm(t) for t in run] == ["06:44:35"]
        assert rig.manager.controller.run is None
        assert rig.own_on is False

    @aio
    async def test_the_buffer_option_off_starts_no_buffer_attempt(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, {**OLD_WINDOWS, "hw_buffer": False})
        await rig.replay(start, utc(5, 8, 30), outside=False)
        assert not any("buffer attempt" in line for line in lines(rig))
        assert not [t for t, *_ in rig.starts() if utc(5, 6, 0) < t < utc(5, 8, 30)]

    @aio
    async def test_the_weekly_full_cycle_runs_through_the_cut_outs(self, monkeypatch):
        start = utc(5, 1, 30)
        rig = await recorded_day(monkeypatch, start, SATURDAY)
        await rig.replay(start, utc(5, 5, 0), outside=False)
        (start_call,) = rig.starts()
        assert hm(start_call[0]) == "02:45:00"
        assert start_call[3]["time_period"] == "02:00:00"
        (stop_call,) = rig.stops()
        assert utc(5, 3, 53) <= stop_call[0] <= utc(5, 3, 56)
        attrs = rig.entity.extra_state_attributes
        assert attrs["last_reheat_stop_reason"] == "full_cycle_done"
        assert attrs["last_full_cycle_at"].startswith("2026-12-05T03:53")
        assert attrs["next_full_cycle_at"].startswith("2026-12-12T02:45")
        assert attrs["full_cycle_pending"] is False
        assert attrs["store_estimate_c"] == 59.5
        assert any("Full cycle complete: the store is at about 60 °C" in line
                   for line in lines(rig))

    @aio
    async def test_the_full_cycle_button_path_runs_a_two_hour_timer(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        started, why = await rig.manager.async_request_run(True)
        assert started and why == "started"
        (call,) = rig.starts()
        assert call[3]["time_period"] == "02:00:00"
        assert rig.entity.extra_state_attributes["phase"] in ("calling", "full_cycle")
        assert rig.entity.extra_state_attributes["run_kind"] == "full_cycle"

    @aio
    async def test_a_manual_run_is_refused_while_one_is_on_or_switched_off(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(120)
        started, _ = await rig.manager.async_request_run(False)
        assert started
        again, why = await rig.manager.async_request_run(False)
        assert not again and "already running" in why
        await rig.entity.async_set_operation_mode("off")
        await rig.cool(120)
        again, why = await rig.manager.async_request_run(False)
        assert not again and "switched off" in why
        assert len(rig.starts()) == 1


# ----------------------------------------------------------------------
# What reaches Tado
# ----------------------------------------------------------------------


class TestTheCalls:
    def test_the_timer_period_is_hh_mm_ss(self):
        assert hw_entity.timer_period(4500) == "01:15:00"
        assert hw_entity.timer_period(7200) == "02:00:00"
        assert hw_entity.timer_period(2700) == "00:45:00"
        assert hw_entity.timer_period(59.6) == "00:01:00"
        assert hw_entity.timer_period(-5) == "00:00:00"

    @aio
    async def test_the_switch_on_is_the_tado_timer_without_a_temperature(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        (call,) = rig.starts()
        assert call[1:] == ("tado", "set_water_heater_timer", {
            "entity_id": WATER_HEATER, "time_period": "01:15:00"})

    @aio
    async def test_a_zone_that_sets_a_temperature_gets_it_with_the_timer(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.heater_attributes = {"temperature": 60.0}
        rig.hass.put(WATER_HEATER, "auto", {"temperature": 60.0})
        await rig.cool(1200)
        (call,) = rig.starts()
        assert call[3] == {"entity_id": WATER_HEATER, "time_period": "01:15:00",
                           "temperature": 60.0}

    @aio
    async def test_the_hand_back_is_auto_never_off_never_a_setpoint(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        await rig.manager.async_request_run(False)     # refused: one is on
        await rig.entity.async_set_operation_mode("off")
        (stop,) = rig.stops()
        assert stop[1:] == ("water_heater", "set_operation_mode", {
            "entity_id": WATER_HEATER, "operation_mode": "auto"})
        names = {(d, s) for _t, d, s, _x in rig.hass.service_calls}
        assert names <= {("tado", "set_water_heater_timer"),
                         ("water_heater", "set_operation_mode")}

    @aio
    async def test_every_call_takes_its_turn_at_the_shared_command_pacer(self, monkeypatch):
        reserved = []

        class Pacer:
            spacing_s = 0.0

            def reserve(self, now):
                reserved.append(now)
                return 0.01

        monkeypatch.setattr(hw_entity, "COMMAND_PACER", Pacer())
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        assert len(reserved) == 1 and len(rig.starts()) == 1

    @aio
    async def test_the_call_is_the_one_the_rooms_pacer_spaces(self, monkeypatch):
        # The room thermostats' commands and the hot water calls share one
        # pacer object (one bridge).
        assert hw_entity.COMMAND_PACER is __import__(
            "roomstat_e2e.climate_regulation", fromlist=["COMMAND_PACER"]).COMMAND_PACER

    @aio
    async def test_the_call_is_blocking(self, monkeypatch):
        seen = []
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        original = rig.hass.services.async_call

        async def spy(domain, service, data=None, blocking=False, **kw):
            seen.append(blocking)
            return await original(domain, service, data, blocking=blocking, **kw)

        rig.hass.services.async_call = spy
        await rig.cool(1200)
        assert seen == [True]


class TestCommandFailures:
    @aio
    async def test_a_failed_switch_on_is_retried_and_clears(self, monkeypatch, caplog):
        # A switch-on that cannot be sent (the zone unavailable): the only
        # certain failure, retried on the minute (third review: one that was
        # sent and raised may have landed, test_hotwater_review3.py).
        caplog.set_level(logging.DEBUG)
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.set_zone_available(False)
        await rig.cool(1200)                          # 07:00: the first cannot be sent
        attrs = rig.entity.extra_state_attributes
        assert rig.manager.consecutive_command_failures >= 1
        assert attrs["last_tado_command"]["ok"] is False
        assert attrs["last_tado_command"]["outcome"] == "not_sent"
        assert "unavailable" in attrs["last_tado_command"]["error"]
        assert "switch_on_failed" in attrs["warnings"]
        assert rig.manager.problem_reason() == "switch_on_failed"
        await rig.cool(90)
        rig.set_zone_available(True)
        await rig.cool(210)
        # Retried at the controller's pace until a call goes out.
        assert len(rig.starts()) == 1
        assert rig.own_on is True
        attrs = rig.entity.extra_state_attributes
        assert attrs["last_tado_command"]["ok"] is True
        assert "switch_on_failed" not in attrs["warnings"]
        assert rig.manager.consecutive_command_failures == 0
        # One warning for the repeated error, not one per attempt.
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING
                    and "unavailable" in r.getMessage() and "not sent" in r.getMessage()]
        assert len(warnings) == 1

    @aio
    async def test_a_timeout_is_reported_as_no_answer(self, monkeypatch):
        # Third review: a timeout is an unknown outcome (60 s), not a failure.
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.call_error = TimeoutError()
        rig.hass.call_failures_left = 1
        # Observe the send itself: the step's own reset (the zone is available
        # and the run settled) would hide a timeout counted as a failure.
        sent: list[tuple[tuple[str, str | None], int]] = []
        real_send = rig.manager._async_send

        async def watching(command):
            before = rig.manager.consecutive_command_failures
            result = await real_send(command)
            sent.append((result, rig.manager.consecutive_command_failures - before))
            return result

        monkeypatch.setattr(rig.manager, "_async_send", watching)
        await rig.cool(1200)
        timed_out = [entry for entry in sent if entry[0][1] == "no answer within 60 s"]
        assert len(timed_out) == 1
        (outcome, error), added = timed_out[0]
        assert outcome == "unknown" and added == 0
        assert rig.manager.consecutive_command_failures == 0
        command = rig.entity.extra_state_attributes["last_tado_command"]
        assert command["ok"] is False and command["error"] == "no answer within 60 s"
        assert command["outcome"] == "unknown"
        assert any("switch-on: no answer within 60 s; it may have landed" in line
                   for line in lines(rig))

    @aio
    async def test_an_unexpected_error_is_logged_with_its_traceback_and_never_raised(
            self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.call_error = ValueError("odd")
        rig.hass.call_failures_left = 1
        with caplog.at_level(logging.ERROR):
            await rig.cool(1200)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR
                  and "odd" in r.getMessage()]
        assert len(errors) == 1 and errors[0].exc_info is not None
        assert rig.manager.started

    @aio
    async def test_three_failures_in_a_row_make_the_problem(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.set_zone_available(False)                 # the calls cannot be sent
        await rig.cool(1500)
        assert rig.manager.consecutive_command_failures >= 3
        assert "commands_failing" in rig.manager.problem_reason()
        assert ("roomstat", "hw1_hw_commands_failing") in rig.hass.issues
        rig.set_zone_available(True)
        await rig.cool(900)
        assert rig.manager.consecutive_command_failures == 0
        assert ("roomstat", "hw1_hw_commands_failing") not in rig.hass.issues

    @aio
    async def test_a_failed_hand_back_is_retried(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS_NO_BUFFER)
        await rig.replay(start, utc(4, 18, 59), outside=False)
        rig.hass.call_error = hw_entity.HomeAssistantError("no answer")
        rig.hass.call_failures_left = 1
        await rig.replay(utc(4, 18, 59), utc(4, 19, 20), outside=False)
        stops = rig.stops()
        assert len(stops) == 2 and stops[1][0] > stops[0][0]
        assert rig.own_on is False
        assert rig.entity.extra_state_attributes["last_tado_command"]["ok"] is True


# ----------------------------------------------------------------------
# Modes
# ----------------------------------------------------------------------


class TestOffAndVacation:
    @aio
    async def test_off_hands_back_once_and_starts_no_run(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.entity.async_set_operation_mode("off")
        await rig.cool(1800)
        assert [hm(t) for t, *_ in rig.stops()] == ["06:40:00"]
        assert rig.starts() == []
        attrs = rig.entity.extra_state_attributes
        assert attrs["phase"] == "off"
        assert rig.entity.current_operation == "off"
        assert any("07:00 run at 07:00 not run: switched off" in line for line in lines(rig))

    @aio
    async def test_switching_on_again_resumes_the_schedule(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.entity.async_set_operation_mode("off")
        await rig.cool(600)
        assert rig.starts() == []
        await rig.entity.async_set_operation_mode("auto")
        await rig.cool(900)
        assert rig.entity.current_operation == "auto"
        assert any("Hot water switched on (auto)" in line for line in lines(rig))
        assert [hm(t) for t, *_ in rig.starts()] == ["07:00:00"]

    @aio
    async def test_a_mode_it_does_not_know_changes_nothing(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.entity.async_set_operation_mode("eco")
        assert rig.entity.current_operation == "auto"
        await rig.entity.async_set_operation_mode("auto")      # no change either
        assert not any("switched" in line for line in lines(rig))

    @aio
    async def test_vacation_hands_back_and_runs_nothing_until_someone_is_home(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(1800)
        assert rig.entity.is_away_mode_on is True
        assert rig.entity.extra_state_attributes["phase"] == "vacation"
        assert rig.starts() == []
        assert [hm(t) for t, *_ in rig.stops()] == ["06:40:00"]

    @aio
    async def test_the_vacations_return_is_a_full_cycle_and_ends_the_vacation(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(1800)
        await rig.set(PRESENCE, "on")
        await rig.cool(120)
        (call,) = rig.starts()
        assert call[3]["time_period"] == "02:00:00"
        assert rig.entity.is_away_mode_on is False          # the manager read vacation_over
        assert rig.entity.extra_state_attributes["run_kind"] == "vacation_return"
        assert any("Vacation over: someone is on the way home, full cycle run" in line
                   for line in lines(rig))

    @aio
    async def test_an_arrival_time_close_enough_ends_the_vacation_too(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(600)
        soon = dt.datetime.fromtimestamp(rig.clock.now + 600, dt.UTC).isoformat()
        await rig.set(ARRIVAL, soon)
        await rig.cool(120)
        assert len(rig.starts()) == 1
        assert rig.entity.is_away_mode_on is False

    @aio
    async def test_ending_the_vacation_by_hand(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.cool(300)
        await rig.entity.async_turn_away_mode_off()
        assert rig.entity.is_away_mode_on is False
        assert any("Vacation ended by hand" in line for line in lines(rig))
        await rig.entity.async_turn_away_mode_off()            # again: no change
        assert sum("Vacation ended by hand" in line for line in lines(rig)) == 1

    @aio
    async def test_mode_and_vacation_ride_along_in_the_saved_state(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        await rig.entity.async_set_operation_mode("off")
        saved = rig.manager.extra_data()
        assert saved["mode"] == "off" and saved["vacation"] is True
        json.dumps(saved)                                       # serialisable
        await rig.restart()
        assert rig.entity.current_operation == "off"
        assert rig.entity.is_away_mode_on is True

    @aio
    async def test_a_mode_change_is_saved_at_once_and_survives_a_crash(self, monkeypatch):
        """Review 2.28.0: the mode came back only from the 15-minute
        restore-state save, so a change just before a crash reverted."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(PRESENCE, "off")
        await rig.entity.async_set_operation_mode("off")
        await rig.entity.async_turn_away_mode_on()
        # No unload, no delayed save: only what the changes wrote themselves.
        rig.hass.delayed_saves.clear()
        await rig.crash()
        assert rig.entity.current_operation == "off"
        assert rig.entity.is_away_mode_on is True
        await rig.entity.async_set_operation_mode("auto")
        await rig.entity.async_turn_away_mode_off()
        rig.hass.delayed_saves.clear()
        await rig.crash()
        assert rig.entity.current_operation == "auto"
        assert rig.entity.is_away_mode_on is False

    @aio
    async def test_an_unreadable_state_store_starts_in_auto(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[hw_entity.STATE_STORE_KEY] = json.dumps(["not", "a", "dict"])
        await rig.build()
        assert rig.manager.mode == "auto" and rig.manager.vacation is False
        assert rig.manager.started

    @aio
    async def test_the_manager_runs_when_the_water_heater_entity_is_not_added(self, monkeypatch):
        """Review 2.28.0: the manager started in the entity's
        ``async_added_to_hass``, so a disabled entity meant no controller.  The
        entry starts it; the entity is a view."""
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        await rig.manager.async_start()                      # the entity is never added
        assert rig.manager.started
        await rig.advance_to(utc(5, 7, 5))
        assert rig.starts(), "the 07:00 anchor ran with no water heater entity"


# ----------------------------------------------------------------------
# Restarts
# ----------------------------------------------------------------------


class TestRestart:
    @aio
    async def test_a_restart_mid_run_takes_the_run_back_and_ends_it(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS_NO_BUFFER)
        await rig.replay(start, utc(4, 18, 52), outside=False)
        before = rig.manager.controller.run
        assert before is not None and before.kind == "anchor"
        await rig.restart()
        after = rig.manager.controller.run
        assert after is not None and after.kind == "anchor"
        assert after.started_ts == before.started_ts
        assert any("run in progress (anchor)" in line for line in lines(rig))
        assert any("resumed a anchor run started at 18:45" in line for line in lines(rig))
        await rig.replay(utc(4, 18, 52), utc(4, 19, 30), outside=False)
        # One switch-on in all, one hand-back, at the same minute as without the restart.
        assert len(rig.starts()) == 1
        (stop,) = rig.stops()
        assert hm(stop[0]) == "19:01:00"
        assert rig.manager.controller.run is None

    @aio
    async def test_the_activity_log_survives_a_restart(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        before = [line for line in lines(rig) if "run started" in line]
        assert before
        await rig.restart()
        assert before[0] in lines(rig)
        assert any("resumed a anchor run started at 07:00" in line for line in lines(rig))

    @aio
    async def test_the_statistics_survive_a_restart_through_the_store(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(4, 20, 30), outside=False)
        assert not rig.manager.observer.view(rig.clock.now).lit      # no burn open to close
        before = rig.manager.stats.to_store()
        assert before["records"] and before["days"]
        await rig.restart()
        after = rig.manager.stats.to_store()
        assert json.dumps(after, sort_keys=True) == json.dumps(before, sort_keys=True)

    @aio
    async def test_the_statistics_are_saved_soon_after_a_run(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        rig.hass.delayed_saves.clear()
        await rig.replay(start, utc(4, 19, 30), outside=False)
        assert hw_entity.STORE_KEY in rig.hass.delayed_saves
        data = rig.hass.delayed_saves[hw_entity.STORE_KEY]()
        json.dumps(data)
        # ... and written once its delay has passed, not only queued.
        rig.hass.store_data.pop(hw_entity.STORE_KEY, None)
        await rig.advance(120)
        assert hw_entity.STORE_KEY in rig.hass.store_data
        assert hw_entity.STORE_KEY not in rig.hass.delayed_saves

    @aio
    async def test_an_unreadable_save_starts_afresh_with_a_line(self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.hass.store_data[hw_entity.STORE_KEY] = json.dumps({"version": 1, "junk": 7})
        await rig.build()
        assert rig.manager.started
        rig2 = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)

        async def broken(self):
            raise OSError("disk")

        monkeypatch.setattr(hw_entity._BoilerStore, "async_load", broken)
        with caplog.at_level(logging.WARNING):
            await rig2.build()
        assert any("could not be read (OSError: disk)" in r.getMessage() for r in caplog.records)
        assert rig2.manager.started
        assert any("saved boiler statistics could not be read" in line for line in lines(rig2))


# ----------------------------------------------------------------------
# Sensors lost
# ----------------------------------------------------------------------


class TestTimedMode:
    @aio
    async def test_stale_pipes_at_an_anchor_start_a_fixed_timer(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 30))
        await rig.advance_to(utc(5, 7, 1))          # no pipe report for half an hour
        (call,) = rig.starts()
        assert call[3]["time_period"] == "00:45:00"
        attrs = rig.entity.extra_state_attributes
        assert attrs["phase"] == "timed"
        assert attrs["fallback"] == "timed"
        assert attrs["warnings"] == ["sensors_stale"]
        assert rig.manager.problem_reason() == "sensors_stale"

    @aio
    async def test_the_pipes_coming_back_end_the_timed_mode(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 30))
        await rig.advance_to(utc(5, 7, 1))
        assert rig.entity.extra_state_attributes["fallback"] == "timed"
        await rig.cool(3600)                       # the timer runs out, the pipes report
        attrs = rig.entity.extra_state_attributes
        assert attrs["fallback"] is None
        assert "sensors_stale" not in attrs["warnings"]
        assert attrs["phase"] == "idle"

    @aio
    async def test_the_stale_pipes_raise_a_repair_that_clears_with_them(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 30))
        await rig.advance_to(utc(5, 7, 5))
        assert ("roomstat", "hw1_hw_sensors_stale") in rig.hass.issues
        await rig.cool(3600)
        assert ("roomstat", "hw1_hw_sensors_stale") not in rig.hass.issues

    @aio
    async def test_an_unavailable_pipe_sensor_is_stale_not_an_error(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 30))
        await rig.cool(600)
        await rig.set(FLOW, "unavailable")
        for _ in range(45):                          # the return keeps reporting
            await rig.advance(30)
            rig.hass.emit(RETURN, "39.0")
            await rig.hass.settle()
        (call,) = rig.starts()
        assert hm(call[0]) == "07:00:00" and call[3]["time_period"] == "00:45:00"
        assert rig.manager.controller.warnings == ["sensors_stale"]
        assert rig.manager.started
        await rig.set(FLOW, "40.0")
        await rig.cool(3600)
        assert rig.manager.controller.warnings == []


# ----------------------------------------------------------------------
# What the manager reads
# ----------------------------------------------------------------------


class TestReadingTheHouse:
    @aio
    async def test_a_tado_overlay_without_an_end_is_seen_as_manual(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.set_outside(True, manual=True)
        await rig.hass.settle()
        assert rig.manager.tado_heat_shown is True
        assert rig.manager.tado_heat_manual is True
        # The overlay's end shows at the next sync (the zone's state did not
        # change, so no event: the 60-s tick reads it).
        rig.set_outside(True, manual=False)
        await rig.advance(60)
        assert rig.manager.tado_heat_shown is True
        assert rig.manager.tado_heat_manual is False
        rig.set_outside(False)
        await rig.hass.settle()
        assert rig.manager.tado_heat_shown is False

    @aio
    async def test_the_heater_going_unavailable_is_unknown_not_off(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.set(WATER_HEATER, "unavailable")
        assert rig.manager.tado_heat_shown is None
        assert rig.manager.tado_heat_manual is False

    @aio
    async def test_a_manual_overlay_is_stopped_after_the_run_cap(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        await rig.cool(60)
        rig.set_outside(True, manual=True)
        await rig.cool(30 * 60, step=60)
        assert rig.stops() == []                    # a timer from outside is left to run
        await rig.cool(3 * 3600, step=300)
        assert rig.stops(), "a manual overlay with no end is handed back after the cap"

    @aio
    async def test_the_presence_the_arrival_and_the_close_entity_are_read(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(120)
        view = rig.manager.observer.view(rig.clock.now)
        arrival = utc(5, 18, 0)
        await rig.set(ARRIVAL, dt.datetime.fromtimestamp(arrival, dt.UTC).isoformat())
        await rig.set(CLOSE, "on")
        await rig.set(PRESENCE, "off")
        inputs = rig.manager._inputs(view, [])
        assert inputs.someone_home is False
        assert inputs.someone_close is True
        assert inputs.arrival_ts == arrival
        await rig.set(ARRIVAL, "unknown")
        await rig.set(PRESENCE, "unavailable")
        inputs = rig.manager._inputs(view, [])
        assert inputs.arrival_ts is None and inputs.someone_home is None

    @aio
    async def test_a_room_calls_for_heat_while_its_heating_percentage_is_above_zero(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.add_room("living")
        rig.add_room("study")
        await rig.build()
        assert rig.manager._zones_calling() == frozenset()
        await rig.room_heating("living", 40)
        assert rig.manager._zones_calling() == frozenset({"living"})
        await rig.room_heating("study", 0)
        await rig.room_heating("living", 0)
        assert rig.manager._zones_calling() == frozenset()

    @aio
    async def test_an_extra_zone_counts_only_on_a_heating_circuit(self, monkeypatch):
        extra = [{"heating_entity_id": "sensor.bath_heating",
                  "circuit_entity_id": "select.bath_circuit"}]
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), options={"hw_extra_zones": extra})
        rig.hass.put("select.bath_circuit", "heating_circuit")
        await rig.set("sensor.bath_heating", "50")
        assert rig.manager._zones_calling() == frozenset({"sensor.bath_heating"})
        await rig.set("select.bath_circuit", "no_heating_circuit")
        assert rig.manager._zones_calling() == frozenset()

    @aio
    async def test_a_room_that_loads_later_is_found_at_the_next_tick(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        assert rig.manager._rooms == {}
        rig.add_room("living")
        await rig.cool(120)
        assert set(rig.manager._rooms) == {"room_living"}
        # A reload gives it a new thermostat object: followed, not duplicated.
        rig.rooms["living"].entry  # the entry stays
        rig.hass.data["roomstat"]["room_living"].climate_entity = type(
            "C", (), {"entity_id": "climate.living", "last_regulation": None,
                      "native_current_temperature": 19.0, "native_target_temperature": 20.0})()
        await rig.cool(120)
        assert len(rig.manager._rooms) == 1
        # A room that is removed is dropped.
        del rig.hass.entries["room_living"]
        await rig.cool(120)
        assert rig.manager._rooms == {}

    @aio
    async def test_the_hot_water_entry_is_not_taken_for_a_room(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.hass.data.setdefault("roomstat", {})["hw1"] = type(
            "X", (), {"climate_entity": type("C", (), {"entity_id": "climate.x"})()})()
        await rig.cool(120)
        assert rig.manager._rooms == {}

    @aio
    async def test_a_room_heat_up_is_an_episode_and_its_stop_is_noted(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.add_room("living")
        await rig.build()
        rig.room_mode("living", "hold")
        await rig.hass.settle()
        assert rig.manager._episodes.get("living", 0) == 0
        rig.room_mode("living", "heat")
        await rig.hass.settle()
        assert rig.manager._episodes["living"] == 1
        rig.room_mode("living", "heat")                     # the same heat-up
        assert rig.manager._episodes["living"] == 1
        rig.clock.tick(300)
        rig.room_mode("living", "coast")
        assert rig.manager._room_stopped_ts == rig.clock.now
        rig.room_mode("living", "hold", full_push=True)     # a full push is one too
        assert rig.manager._episodes["living"] == 2

    @aio
    async def test_a_room_event_for_an_unknown_entity_or_a_room_without_a_result_is_ignored(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        rig.add_room("living")
        await rig.build()
        rig.hass.emit("climate.living", "heat", {"x": 1})   # last_regulation is None
        rig.manager._on_room_event(type("E", (), {"data": {"entity_id": "climate.other"}})())
        assert rig.manager._episodes == {}


# ----------------------------------------------------------------------
# The gas meter
# ----------------------------------------------------------------------


class TestGasReadings:
    @aio
    async def test_a_reading_through_the_service_is_recorded(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0))
        ok, text = await rig.manager.async_add_gas_reading(27536.1, None, False)
        assert (ok, text) == (True, "recorded")
        assert any("Gas meter 27536.100 m³" in line for line in lines(rig))
        assert rig.manager.meter_rejected is None
        assert hw_entity.STORE_KEY in rig.hass.delayed_saves

    @aio
    async def test_a_reading_below_the_last_is_rejected_with_the_reason(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0))
        ok, text = await rig.manager.async_add_gas_reading(27530.0, utc(5, 15, 0), False)
        assert ok is False
        assert "is below the previous reading" in text
        assert any("Gas meter reading rejected" in line for line in lines(rig))

    @aio
    async def test_a_big_jump_needs_force(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0))
        ok, text = await rig.manager.async_add_gas_reading(27600.0, None, False)
        assert not ok and "a jump of" in text
        ok, text = await rig.manager.async_add_gas_reading(27600.0, None, True)
        assert ok and text == "recorded"

    @aio
    async def test_the_same_reading_again_is_accepted_and_changes_nothing(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0))
        assert (await rig.manager.async_add_gas_reading(27536.1, utc(5, 15, 0), False))[0]
        ok, text = await rig.manager.async_add_gas_reading(27536.1, utc(5, 15, 0), False)
        assert ok

    @aio
    async def test_a_not_a_number_reading_is_rejected(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0))
        ok, text = await rig.manager.async_add_gas_reading(float("nan"), None, False)
        assert not ok and text == "not a valid reading"

    @aio
    async def test_the_meter_helper_changing_is_a_reading(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0), start_entity=False)
        rig.hass.put(GAS_METER, "27536.000")
        await rig.build()
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27536.400")
        assert any("Gas meter 27536.400 m³" in line for line in lines(rig))
        assert rig.manager.meter_rejected is None

    @aio
    async def test_a_helper_value_that_goes_down_is_rejected_and_raises_the_repair(
            self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0), start_entity=False)
        rig.hass.put(GAS_METER, "27536.000")
        await rig.build()
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27536.400")
        assert rig.manager.meter_rejected is None
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27536.100")
        assert "is below the previous reading" in rig.manager.meter_rejected
        await rig.cool(120)
        assert ("roomstat", "hw1_hw_meter_rejected") in rig.hass.issues
        # A good reading clears it.
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27537.000")
        assert rig.manager.meter_rejected is None
        await rig.cool(120)
        assert ("roomstat", "hw1_hw_meter_rejected") not in rig.hass.issues

    @aio
    async def test_a_helper_going_unavailable_is_no_reading(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0), start_entity=False)
        rig.hass.put(GAS_METER, "27536.400")
        await rig.build()
        await rig.set(GAS_METER, "unavailable")
        await rig.set(GAS_METER, "27537.0")                  # from unavailable: no reading
        assert rig.manager.meter_rejected is None
        assert not any("Gas meter 27537" in line for line in lines(rig))


# ----------------------------------------------------------------------
# The watchdog and the loop
# ----------------------------------------------------------------------


class TestWatchdogAndLoop:
    @aio
    async def test_a_run_with_no_step_for_ten_minutes_is_handed_back(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        assert rig.manager.controller.run is not None
        # The step loop stalls: the clock moves, no tick and no report.
        rig.clock.tick(11 * 60)
        await rig.manager._async_watchdog()
        assert [hm(t) for t, *_ in rig.stops()] == ["07:11:00"]
        assert rig.manager.controller.stalled is True
        assert "stalled" in rig.entity.extra_state_attributes["warnings"]
        assert any("no step for 11 min with a run on: handing back to auto" in line
                   for line in lines(rig))

    @aio
    async def test_the_watchdog_does_nothing_while_the_steps_run(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        await rig.manager._async_watchdog()
        assert rig.stops() == []

    @aio
    async def test_a_failing_step_is_logged_once_and_the_loop_goes_on(self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        real = rig.manager.controller.step
        calls = {"n": 0}

        def broken(inputs):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise RuntimeError("boom")
            return real(inputs)

        monkeypatch.setattr(rig.manager.controller, "step", broken)
        with caplog.at_level(logging.ERROR):
            await rig.cool(600)
        failures = [r for r in caplog.records if "The hot water manager failed" in r.getMessage()]
        assert len(failures) == 1
        assert calls["n"] > 3
        assert rig.manager.started

    @aio
    async def test_a_bad_pipe_report_does_not_stop_the_listener(self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        with caplog.at_level(logging.ERROR):
            rig.manager._on_pipe_event(type("E", (), {"data": {"new_state": object()}})())
            rig.manager._on_pipe_event(type("E", (), {"data": {"new_state": None}})())
        await rig.cool(120)
        assert rig.manager.started

    @aio
    async def test_the_entities_write_their_state_after_a_step(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        writes = getattr(rig.entity, "state_writes", 0)
        await rig.pipes(40.0, 39.0)
        assert rig.entity.state_writes > writes

    @aio
    async def test_one_failing_listener_does_not_stop_the_others(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        seen = []

        def bad():
            raise RuntimeError("x")

        rig.manager.add_listener(bad)
        remove = rig.manager.add_listener(lambda: seen.append(1))
        await rig.pipes(40.0, 39.0)
        assert seen and set(seen) == {1}
        count = len(seen)
        remove()
        remove()                                   # twice is harmless
        await rig.pipes(40.0, 39.0)
        assert len(seen) == count

    @aio
    async def test_every_activity_line_writes_the_activity_sensor_once(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.activity_sensor.written.clear()
        await rig.cool(1200)
        new = [line for line in rig.activity_sensor.written if line]
        assert any("Hot water run started" in line for line in new)
        assert any("Hot water is on" in line for line in new)
        assert len(new) == len(set(new))
        assert rig.activity_sensor.pending_line is None
        assert rig.manager.activity_state == "Hot water is on (the Tado timer is set)"

    @aio
    async def test_the_activity_state_fits_the_state_limit(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        rig.manager._log.info("%s", "x " * 400)
        assert len(rig.manager.activity_state) <= 255

    @aio
    async def test_the_hot_water_log_goes_through_the_room_adapter(self, monkeypatch, caplog):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        with caplog.at_level(logging.INFO):
            rig.manager._log.info("An event")
        assert any(r.getMessage().startswith("Roomstat: An event") or
                   r.getMessage().endswith("An event") for r in caplog.records)
        assert any(line.endswith("An event") for line in lines(rig))


# ----------------------------------------------------------------------
# The attributes
# ----------------------------------------------------------------------


class TestAttributes:
    EXPECTED = {
        "phase", "phase_reason", "run_kind", "run_started", "run_first_burn_min",
        "run_first_burn_started_at", "run_full_cycle", "run_can_stop", "fill_gauge_pct",
        "store_estimate_c", "store_estimate_is_minimum",
        "last_reheat_at", "last_reheat_kind", "last_reheat_first_burn_min", "last_reheat_stored_kwh", "last_reheat_stored_kwh_low",
        "last_reheat_stop_reason", "last_reheat_gas_kwh", "next_run_at", "next_run_early_from",
        "last_full_cycle_at", "next_full_cycle_at", "full_cycle_pending",
        "satisfied_runs_today", "last_satisfied_at", "buffer_attempts_today", "buffer_lockout_until", "last_tado_command",
        "tado_calls_today", "fallback", "warnings",
    }

    @aio
    async def test_the_attributes_are_the_designed_set_and_json(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        attrs = rig.entity.extra_state_attributes
        assert set(attrs) == self.EXPECTED
        json.dumps(attrs)

    def test_the_unrecorded_attributes_are_the_ones_that_move_within_a_run(self):
        assert water_heater.UNRECORDED == {
            "run_kind", "run_started", "run_first_burn_min", "fill_gauge_pct",
            "run_first_burn_started_at", "run_full_cycle", "run_can_stop",
            "store_estimate_c", "buffer_attempts_today", "last_tado_command",
            "tado_calls_today", "warnings"}
        assert water_heater.UNRECORDED <= self.EXPECTED
        assert water_heater.RoomstatHotWater._unrecorded_attributes is water_heater.UNRECORDED
        for volatile in ("fill_gauge_pct", "store_estimate_c", "last_tado_command",
                         "warnings", "run_first_burn_min"):
            assert volatile in water_heater.UNRECORDED

    @aio
    async def test_the_recorded_attributes_do_not_drift_with_the_clock(self, monkeypatch):
        """The recorder writes a row when the state or a recorded attribute
        changes: an idle room's recorded attributes must stand still."""
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(4, 19, 30), outside=False)

        def recorded():
            return {k: v for k, v in rig.entity.extra_state_attributes.items()
                    if k not in water_heater.UNRECORDED}

        first = recorded()
        await rig.replay(utc(4, 19, 30), utc(4, 19, 50), outside=False)
        assert recorded() == first

    @aio
    async def test_the_store_estimate_is_rounded_to_half_a_degree(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(4, 19, 30), outside=False)
        values = set()
        for minutes in (0, 7, 13, 31, 59):
            rig.clock.now = utc(4, 19, 30) + minutes * 60
            value = rig.entity.extra_state_attributes["store_estimate_c"]
            assert value * 2 == int(value * 2)
            values.add(value)
        assert len(values) <= 3

    @aio
    async def test_a_run_shows_its_kind_start_and_fill_gauge(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(4, 18, 55), outside=False)
        attrs = rig.entity.extra_state_attributes
        assert attrs["run_kind"] == "anchor"
        assert attrs["run_started"] == "2026-12-04T18:45:00+00:00"
        assert attrs["phase"] in ("calling", "heating")
        assert attrs["run_first_burn_min"] is not None
        assert attrs["last_tado_command"]["action"] == "timer_on"
        assert attrs["tado_calls_today"] == 1

    @aio
    async def test_the_next_run_and_the_early_window(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.cool(60)
        attrs = rig.entity.extra_state_attributes
        assert attrs["next_run_at"] == "2026-12-05T14:00:00+00:00"
        assert attrs["next_run_early_from"] == "2026-12-05T13:00:00+00:00"
        assert attrs["next_full_cycle_at"] == "2026-12-06T07:00:00+00:00"

    @aio
    async def test_a_failed_buffer_attempt_shows_its_lockout(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, {**OLD_WINDOWS, "hw_stop_mode": "cut_out"})
        await rig.replay(start, utc(5, 7, 0), outside=False)
        attrs = rig.entity.extra_state_attributes
        assert attrs["buffer_lockout_until"] is not None
        assert attrs["buffer_attempts_today"] == 1
        until = dt.datetime.fromisoformat(attrs["buffer_lockout_until"]).timestamp()
        assert until == pytest.approx(utc(5, 6, 38, 47) + 30 * 60, abs=120)

    @aio
    async def test_the_time_helpers_cope_with_nothing_and_with_nonsense(self):
        assert water_heater.iso(None) is None
        assert water_heater.iso(float("inf")) is None
        assert water_heater.minutes(None) is None
        assert water_heater.minutes(90.0) == 1.5
        assert water_heater.half_degrees(None) is None
        assert water_heater.half_degrees(53.26) == 53.5
        assert water_heater.half_degrees(53.24) == 53.0


# ----------------------------------------------------------------------
# The options in use
# ----------------------------------------------------------------------


class TestOptionsReachTheController:
    @aio
    async def test_the_anchors_and_the_timer_follow_the_options(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 0), options={
            "hw_anchor_1": "06:00", "hw_anchor_2": "13:00", "hw_anchor_3": "20:00",
            "hw_timed_run_min": 30})
        await rig.advance_to(utc(5, 6, 1))
        (call,) = rig.starts()
        assert hm(call[0]) == "06:00:00"
        assert call[3]["time_period"] == "00:30:00"       # stale pipes: the timed run

    @aio
    async def test_bad_options_keep_the_defaults(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 5, 50), options={
            "hw_timed_run_min": "nonsense", "hw_anchor_1": "25:99"})
        assert rig.manager.cfg.timed_run_s == 45 * 60
        assert rig.manager.cfg.anchors == ("07:00", "14:00", "21:00")
