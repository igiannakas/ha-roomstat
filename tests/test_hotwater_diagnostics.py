"""Diagnostics of the hot water entry (WP10): what the report holds, that it
is JSON, that absolute gas meter readings never leave it, and that a room's
report is unchanged."""
from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import GAS_METER, utc
from tests.test_hotwater_entity import OLD_WINDOWS, aio, recorded_day

pytestmark = e2e


def _redact(data, to_redact):
    """Home Assistant's async_redact_data: matching keys, at any depth."""
    if not isinstance(data, (dict, list)):
        return data
    if isinstance(data, list):
        return [_redact(v, to_redact) for v in data]
    return {k: ("**REDACTED**" if k in to_redact else _redact(v, to_redact))
            for k, v in data.items()}


def diagnostics_module(rig):
    sys.modules["homeassistant.components.diagnostics"] = types.ModuleType(
        "homeassistant.components.diagnostics")
    sys.modules["homeassistant.components.diagnostics"].async_redact_data = _redact
    er = sys.modules["homeassistant.helpers.entity_registry"]
    er.async_entries_for_config_entry = lambda registry, entry_id: [
        types.SimpleNamespace(entity_id=f"sensor.{uid}", unique_id=f"{entry_id}_{uid}",
                              platform="roomstat", device_id="d1", disabled_by=None)
        for uid in rig.entities]
    sys.modules.pop("roomstat_e2e.diagnostics", None)
    return importlib.import_module("roomstat_e2e.diagnostics")


async def report_of(monkeypatch, start=utc(4, 17, 0), end=utc(5, 12, 30)):
    rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
    await rig.platforms()
    await rig.replay(start, end, outside=False)
    rig.hass.data["roomstat_hot_water"] = rig.manager
    diagnostics = diagnostics_module(rig)
    return rig, await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)


class TestTheReport:
    @aio
    async def test_the_report_holds_the_whole_picture_and_is_json(self, monkeypatch):
        rig, report = await report_of(monkeypatch)
        text = json.dumps(report)                       # nothing Home Assistant cannot store
        assert {"config_entry", "entities_used", "entities_created", "running", "started",
                "warnings", "problem", "controller_config", "controller", "observer_config",
                "observer", "boiler_status", "today", "week", "gas", "overlay_tally",
                "recent_runs", "recent_overlay_events", "activity_log"} <= set(report)
        assert report["running"] is True and report["started"] is True
        assert report["config_entry"]["data"] == {"kind": "hot_water"}
        assert report["config_entry"]["options"] == json.loads(json.dumps(rig.entry.options))
        assert len(report["entities_created"]) == len(rig.entities)
        assert '"error"' not in text

    @aio
    async def test_no_block_failed(self, monkeypatch):
        _, report = await report_of(monkeypatch)
        for key in ("controller", "controller_config", "observer", "today", "week",
                    "overlay_tally", "recent_runs", "recent_overlay_events", "activity_log"):
            value = report[key]
            assert not (isinstance(value, dict) and set(value) == {"error"}), key
        assert set(report["gas"]) == {"config", "factor", "model"}

    @aio
    async def test_the_entities_used_carry_their_states(self, monkeypatch):
        rig, report = await report_of(monkeypatch)
        used = report["entities_used"]
        assert used["hw_flow_entity_id"]["entity_id"] == "sensor.boiler_flow"
        assert used["hw_flow_entity_id"]["state"]["state"] is not None
        assert set(used) >= {"hw_water_heater_entity_id", "hw_flow_entity_id",
                             "hw_return_entity_id"}

    @aio
    async def test_the_controllers_saved_state_and_the_day_are_there(self, monkeypatch):
        rig, report = await report_of(monkeypatch)
        assert report["controller"] == json.loads(json.dumps(rig.manager.controller.to_dict()))
        assert report["today"]["starts"] == rig.manager.stats.today(rig.clock.now).starts
        assert report["today"]["gas_kwh"].keys() == {"room", "hot_water", "joint"}
        assert report["observer"]["stale"] is False
        assert report["boiler_status"] == rig.manager.boiler_status
        assert report["activity_log"] == rig.manager.activity_log_lines()
        assert report["activity_log"][0].endswith(rig.manager.activity_state)

    @aio
    async def test_the_warnings_and_the_problem_show(self, monkeypatch):
        rig, _ = await report_of(monkeypatch)
        rig.manager.consecutive_command_failures = 4
        diagnostics = diagnostics_module(rig)
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)
        assert report["command_failures_in_a_row"] == 4
        assert "commands_failing" in report["problem"]

    @aio
    async def test_an_entry_that_is_not_running_still_reports_its_settings(self, monkeypatch):
        rig, _ = await report_of(monkeypatch)
        rig.hass.data.clear()
        diagnostics = diagnostics_module(rig)
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)
        assert report["running"] is False
        assert report["config_entry"]["options"]
        assert "controller" not in report

    @aio
    async def test_a_block_that_fails_is_reported_not_raised(self, monkeypatch):
        rig, _ = await report_of(monkeypatch)

        def broken(now):
            raise RuntimeError("no stats")

        rig.manager.stats.week = broken
        diagnostics = diagnostics_module(rig)
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)
        assert report["week"] == {"error": "week: RuntimeError: no stats"}
        assert report["today"]["starts"] >= 0


class TestTheMeterReadingsAreRedacted:
    @aio
    async def test_no_absolute_reading_is_in_the_report(self, monkeypatch):
        rig, report = await report_of(monkeypatch)
        # A refused reading and an accepted one both leave their numbers in
        # the activity log, the refusal and the model.
        await rig.manager.async_add_gas_reading(27536.4, utc(5, 12, 31), False)
        await rig.manager.async_add_gas_reading(27500.0, utc(5, 12, 32), False)
        diagnostics = diagnostics_module(rig)
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)
        text = json.dumps(report)
        for reading in ("27535.762", "27536.4", "27500.0", "27536.400", "27500.000"):
            assert reading not in text, reading
        assert "**REDACTED**" in text

    @aio
    async def test_the_models_readings_and_intervals_are_redacted_the_rest_is_kept(
            self, monkeypatch):
        rig, report = await report_of(monkeypatch)
        model = report["gas"]["model"]
        assert model["readings"] == "**REDACTED**"
        assert model["intervals"]
        for interval in model["intervals"]:
            assert interval["from_m3"] == interval["to_m3"] == "**REDACTED**"
            assert {"from_ts", "to_ts"} <= set(interval)
            assert isinstance(interval["from_ts"], float)

    @aio
    async def test_the_meter_helpers_state_is_redacted(self, monkeypatch):
        rig, report = await report_of(monkeypatch)
        rig.hass.put(GAS_METER, "27541.250")
        diagnostics = diagnostics_module(rig)
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)
        meter = report["entities_used"]["hw_gas_meter_entity_id"]
        assert meter["entity_id"] == GAS_METER
        assert meter["state"]["state"] == "**REDACTED**"
        assert "27541.250" not in json.dumps(report)

    @aio
    async def test_a_refused_readings_reason_is_scrubbed(self, monkeypatch):
        rig, _ = await report_of(monkeypatch)
        rig.manager.meter_rejected = "27500.000 m³ is below the previous reading 27536.400 m³"
        diagnostics = diagnostics_module(rig)
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, rig.entry)
        assert report["meter_rejected"] == (
            "**REDACTED** m³ is below the previous reading **REDACTED** m³")

    @aio
    async def test_the_report_has_no_email_address_or_account_field(self, monkeypatch):
        _, report = await report_of(monkeypatch)
        text = json.dumps(report)
        assert "@" not in text
        assert "token" not in text.lower() and "password" not in text.lower()


class TestRoomsAreUntouched:
    @aio
    async def test_a_room_entry_takes_the_old_path(self, monkeypatch):
        rig, _ = await report_of(monkeypatch)
        diagnostics = diagnostics_module(rig)
        room = types.SimpleNamespace(
            entry_id="r1", title="Bedroom", data={"source_entity_id": "climate.trv"},
            options={})
        report = await diagnostics.async_get_config_entry_diagnostics(rig.hass, room)
        assert set(report) == {"config_entry", "effective_selection", "proxy_entities",
                               "states", "autotune", "preheat", "valve_lookahead",
                               "comfort"}
        assert report["effective_selection"]["source_entity_id"] == "climate.trv"
