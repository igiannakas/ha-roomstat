"""The hot water entry's repairs (design 5.6, WP10).

The real repairs.py and the real manager on the stub Home Assistant
(tests/hotwater_rig.py): each problem repair raised and cleared with its
warning, the entity-gone repairs with their fix flow for every entity the
entry can hold, the persistent notification of the 12-hour alert, and the
texts every repair needs in strings.json.
"""
from __future__ import annotations

import dataclasses
import json
import re

import pytest

from tests.ha_harness import _ROOT, e2e
from tests.hotwater_rig import (
    ARRIVAL,
    CLOSE,
    FLOW,
    GAS_METER,
    OUTDOOR,
    PRESENCE,
    RETURN,
    WATER_HEATER,
    repairs,
    utc,
)
from tests.test_hotwater_entity import OLD_WINDOWS, aio, recorded_day

pytestmark = e2e

STRINGS = json.loads((_ROOT / "strings.json").read_text(encoding="utf-8"))
ISSUES = STRINGS["issues"]
EID = "hw1"
PROBLEMS = ("hw_sensors_stale", "hw_commands_failing", "hw_no_reheat",
            "hw_full_cycle_overdue", "hw_stalled", "hw_meter_rejected")
NOTIFICATION = "roomstat_hot_water_no_reheat"

# option key -> (entity, required)
CONFIGURED = {
    "hw_water_heater_entity_id": (WATER_HEATER, True),
    "hw_flow_entity_id": (FLOW, True),
    "hw_return_entity_id": (RETURN, True),
    "hw_presence_entity_id": (PRESENCE, False),
    "hw_arrival_entity_id": (ARRIVAL, False),
    "hw_close_entity_id": (CLOSE, False),
    "hw_outdoor_entity_id": (OUTDOOR, False),
    "hw_gas_meter_entity_id": (GAS_METER, False),
}


def issue(rig, key):
    return rig.hass.issues.get(("roomstat", f"{EID}_{key}"))


def entity_issue(rig, key):
    return rig.hass.issues.get(("roomstat", repairs.hw_entity_issue_id(EID, key)))


async def rig_at(monkeypatch, start=utc(5, 15, 0), **kw):
    from tests.hotwater_rig import Rig

    rig = await Rig.create(monkeypatch, start=start, **kw)
    await rig.cool(120)
    return rig


# ----------------------------------------------------------------------
# The problems
# ----------------------------------------------------------------------


class TestTheProblemRepairs:
    @aio
    async def test_a_quiet_house_has_no_repair(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        await rig.cool(600)
        assert rig.hass.issues == {}
        assert rig.hass.notifications == {}

    @aio
    async def test_the_pipes_going_quiet_raise_and_clear_the_repair(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        await rig.advance_to(utc(5, 15, 30))                 # no report for half an hour
        found = issue(rig, "hw_sensors_stale")
        assert found["severity"].value == "warning"
        assert found["translation_key"] == "hw_sensors_stale"
        assert found["is_fixable"] is False and found["is_persistent"] is False
        assert found["translation_placeholders"] == {}
        await rig.cool(300)
        assert issue(rig, "hw_sensors_stale") is None

    @aio
    async def test_failing_commands_raise_and_clear_the_repair(self, monkeypatch):
        from tests.hotwater_rig import hw_entity

        # Commands that do not go out (third review: a call that raises was
        # sent and may have landed, so it is no failure by itself).
        rig = await rig_at(monkeypatch, start=utc(5, 6, 40))
        assert hw_entity is not None
        rig.set_zone_available(False)
        await rig.cool(1500)
        assert issue(rig, "hw_commands_failing")["severity"].value == "warning"
        rig.set_zone_available(True)
        await rig.cool(900)
        assert issue(rig, "hw_commands_failing") is None

    @aio
    async def test_twelve_hours_without_a_reheat_is_an_error_and_a_notification(
            self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.manager.controller.cfg = dataclasses.replace(
            rig.manager.controller.cfg, no_heat_repair_s=3600.0)
        await rig.cool(3600)
        found = issue(rig, "hw_no_reheat")
        assert found["severity"].value == "error"
        assert found["translation_key"] == "hw_no_reheat" and found["is_fixable"] is False
        title, message = rig.hass.notifications[NOTIFICATION]
        assert title == "Roomstat hot water"
        assert "has not been reheated for 12 hours" in message
        await rig.cool(300)
        assert len(rig.hass.notifications) == 1          # one notification, not one a step

    @aio
    async def test_a_reheat_clears_the_repair_and_dismisses_the_notification(
            self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await recorded_day(monkeypatch, start, OLD_WINDOWS)
        rig.manager.controller.cfg = dataclasses.replace(
            rig.manager.controller.cfg, no_heat_repair_s=1800.0)
        await rig.replay(start, utc(4, 17, 45), outside=False)
        assert issue(rig, "hw_no_reheat") is not None
        assert NOTIFICATION in rig.hass.notifications
        await rig.replay(utc(4, 17, 45), utc(4, 19, 30), outside=False)
        assert rig.manager.controller.last_reheat is not None
        assert issue(rig, "hw_no_reheat") is None
        assert NOTIFICATION not in rig.hass.notifications

    @aio
    async def test_a_vacation_or_off_is_not_a_missing_reheat(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.manager.controller.cfg = dataclasses.replace(
            rig.manager.controller.cfg, no_heat_repair_s=3600.0)
        await rig.entity.async_set_operation_mode("off")
        await rig.cool(7200)
        assert issue(rig, "hw_no_reheat") is None and rig.hass.notifications == {}

    @aio
    async def test_the_overdue_full_cycle_is_a_warning(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.manager.controller.last_full_cycle_ts = utc(5, 15, 0) - 10 * 86400
        await rig.cool(300)
        found = issue(rig, "hw_full_cycle_overdue")
        assert found["severity"].value == "warning"
        assert rig.manager.problem_reason() is None      # a nag, not a fault
        rig.manager.controller.last_full_cycle_ts = utc(5, 15, 0) - 86400
        await rig.cool(300)
        assert issue(rig, "hw_full_cycle_overdue") is None

    @aio
    async def test_a_stalled_controller_is_an_error_until_it_steps_again(self, monkeypatch):
        rig = await rig_at(monkeypatch, start=utc(5, 6, 40))
        await rig.cool(1200)
        rig.clock.tick(11 * 60)
        await rig.manager._async_watchdog()
        rig.manager._check_repairs(rig.clock.now)
        assert issue(rig, "hw_stalled")["severity"].value == "error"
        await rig.cool(300)
        assert issue(rig, "hw_stalled") is None

    @aio
    async def test_a_refused_helper_reading_raises_the_repair_with_its_reason(
            self, monkeypatch):
        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0), start_entity=False)
        rig.hass.put(GAS_METER, "27536.000")
        await rig.build()
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27536.400")
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27536.100")
        await rig.cool(120)
        found = issue(rig, "hw_meter_rejected")
        assert found["severity"].value == "warning" and found["is_fixable"] is False
        assert "below the previous reading" in found["translation_placeholders"]["reason"]
        rig.clock.tick(600)
        await rig.set(GAS_METER, "27537.000")
        await rig.cool(120)
        assert issue(rig, "hw_meter_rejected") is None

    @aio
    async def test_the_repairs_go_with_the_entry(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.remove(FLOW)
        await rig.advance_to(rig.clock.now + 600)
        assert entity_issue(rig, "hw_flow_entity_id") is not None
        assert rig.hass.issues
        repairs.async_delete_hot_water_issues(rig.hass, EID)
        assert rig.hass.issues == {}

    @aio
    async def test_a_disabled_entry_clears_its_repairs(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        await rig.advance_to(utc(5, 15, 30))
        assert issue(rig, "hw_sensors_stale") is not None
        repairs.async_clear_hot_water_issues(rig.hass, EID)
        assert rig.hass.issues == {}

    @aio
    async def test_a_failing_check_does_not_stop_the_step_loop(self, monkeypatch, caplog):
        rig = await rig_at(monkeypatch)

        def broken(*a, **k):
            raise RuntimeError("registry gone")

        monkeypatch.setattr(
            sys_module("roomstat_e2e.hotwater_entity"), "async_check_hot_water_entities", broken)
        await rig.cool(600)
        assert rig.manager.started
        assert sum("repairs" in r.getMessage() for r in caplog.records) == 1


def sys_module(name):
    import sys

    return sys.modules[name]


# ----------------------------------------------------------------------
# An entity that is gone
# ----------------------------------------------------------------------


class TestEntityGone:
    @aio
    @pytest.mark.parametrize("key", sorted(CONFIGURED))
    async def test_every_entity_raises_its_repair_after_five_minutes(self, monkeypatch, key):
        entity, required = CONFIGURED[key]
        rig = await rig_at(monkeypatch)
        rig.hass.remove(entity)
        await rig.advance_to(rig.clock.now + 240)
        assert entity_issue(rig, key) is None            # not yet
        await rig.advance_to(rig.clock.now + 120)
        found = entity_issue(rig, key)
        assert found["translation_key"] == "hw_entity_missing"
        assert found["severity"].value == ("error" if required else "warning")
        assert found["is_fixable"] is True and found["is_persistent"] is False
        assert found["translation_placeholders"] == {"entity_id": entity}
        assert found["data"] == {"entry_id": EID, "key": key, "kind": "hot_water"}
        assert len([i for i in rig.hass.issues if "entity" in i[1]]) == 1

    @aio
    async def test_it_clears_when_the_entity_is_back(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.remove(OUTDOOR)
        await rig.cool(400)
        assert entity_issue(rig, "hw_outdoor_entity_id") is not None
        rig.hass.put(OUTDOOR, "3.0")
        await rig.cool(120)
        assert entity_issue(rig, "hw_outdoor_entity_id") is None

    @aio
    async def test_a_short_gap_is_not_reported(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.remove(OUTDOOR)
        await rig.cool(120)
        rig.hass.put(OUTDOOR, "3.0")
        await rig.cool(600)
        assert entity_issue(rig, "hw_outdoor_entity_id") is None

    @aio
    async def test_a_disabled_entity_has_its_own_text(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.entity_registry.entries[CLOSE].disabled_by = "user"
        await rig.cool(400)
        found = entity_issue(rig, "hw_close_entity_id")
        assert found["translation_key"] == "hw_entity_disabled"
        assert found["severity"].value == "warning"

    @aio
    async def test_an_entity_without_a_state_but_registered_is_still_loading(
            self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass._states.pop(OUTDOOR)                     # registered, no state yet
        await rig.cool(900)
        assert entity_issue(rig, "hw_outdoor_entity_id") is None

    @aio
    async def test_nothing_is_reported_before_home_assistant_runs(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.is_running = False
        rig.hass.remove(OUTDOOR)
        await rig.cool(900)
        assert entity_issue(rig, "hw_outdoor_entity_id") is None

    @aio
    async def test_an_unset_optional_entity_is_not_watched(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        opts = dict(rig.entry.options)
        opts.pop("hw_outdoor_entity_id")
        rig.entry.options = opts
        rig.hass.remove(OUTDOOR)
        await rig.cool(900)
        assert entity_issue(rig, "hw_outdoor_entity_id") is None


class TestTheFixFlow:
    @staticmethod
    async def flow_for(rig, key):
        found = entity_issue(rig, key)
        flow = await repairs.async_create_fix_flow(
            rig.hass, repairs.hw_entity_issue_id(EID, key), found["data"])
        flow.hass = rig.hass
        return flow

    @aio
    async def test_a_required_entity_is_replaced(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.remove(FLOW)
        await rig.advance_to(rig.clock.now + 400)
        flow = await self.flow_for(rig, "hw_flow_entity_id")
        assert isinstance(flow, repairs.HotWaterReplaceFlow)
        form = await flow.async_step_init()
        assert form["type"] == "form" and form["step_id"] == "replace"
        assert form["description_placeholders"] == {"entity_id": FLOW}
        (field,) = form["data_schema"].schema
        assert field.schema == "hw_flow_entity_id" and type(field).__name__ == "Required"
        selector = form["data_schema"].schema[field]
        assert selector[1] == {"domain": ["sensor"], "device_class": "temperature"}
        done = await flow.async_step_replace({"hw_flow_entity_id": "sensor.new_flow"})
        assert done["type"] == "create_entry"
        assert rig.entry.options["hw_flow_entity_id"] == "sensor.new_flow"
        assert rig.entry.options["hw_return_entity_id"] == RETURN        # the rest untouched

    @aio
    async def test_an_optional_entity_can_be_left_out(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.remove(OUTDOOR)
        await rig.cool(400)
        flow = await self.flow_for(rig, "hw_outdoor_entity_id")
        form = await flow.async_step_init()
        (field,) = form["data_schema"].schema
        assert type(field).__name__ == "Optional"
        done = await flow.async_step_replace({})
        assert done["type"] == "create_entry"
        assert "hw_outdoor_entity_id" not in rig.entry.options

    @aio
    @pytest.mark.parametrize("key,domains", [
        ("hw_water_heater_entity_id", ["water_heater"]),
        ("hw_presence_entity_id", ["binary_sensor", "input_boolean"]),
        ("hw_arrival_entity_id", ["sensor"]),
        ("hw_close_entity_id", ["binary_sensor"]),
        ("hw_gas_meter_entity_id", ["input_number", "sensor"]),
    ])
    async def test_each_role_offers_the_right_domains(self, monkeypatch, key, domains):
        entity, _ = CONFIGURED[key]
        rig = await rig_at(monkeypatch)
        rig.hass.remove(entity)
        await rig.cool(400)
        form = await (await self.flow_for(rig, key)).async_step_init()
        (field,) = form["data_schema"].schema
        assert form["data_schema"].schema[field][1]["domain"] == domains

    @aio
    async def test_the_fix_reloads_the_entry_through_the_options_update(self, monkeypatch):
        # The entry's update listener reloads on an options change: the flow
        # changes the options and nothing else.
        rig = await rig_at(monkeypatch)
        rig.hass.remove(PRESENCE)
        await rig.cool(400)
        before = dict(rig.entry.data)
        flow = await self.flow_for(rig, "hw_presence_entity_id")
        await flow.async_step_replace({"hw_presence_entity_id": "input_boolean.other"})
        assert rig.entry.data == before
        assert rig.entry.options["hw_presence_entity_id"] == "input_boolean.other"

    @aio
    async def test_an_extra_zone_is_replaced_by_its_number(self, monkeypatch):
        zones = [
            {"heating_entity_id": "sensor.up_heating", "circuit_entity_id": "select.up_circuit"},
            {"heating_entity_id": "sensor.dn_heating", "circuit_entity_id": "select.dn_circuit"},
        ]
        rig = await rig_at(monkeypatch, options={"hw_extra_zones": zones})
        for zone in zones:
            rig.hass.put(zone["heating_entity_id"], "0")
            rig.hass.put(zone["circuit_entity_id"], "heating")
        await rig.cool(120)
        rig.hass.remove("sensor.dn_heating")
        rig.hass.remove("select.up_circuit")
        await rig.cool(400)
        key_heating, key_circuit = "hw_extra_zone_2_heating_entity_id", "hw_extra_zone_1_circuit_entity_id"
        assert entity_issue(rig, key_heating)["translation_placeholders"] == {
            "entity_id": "sensor.dn_heating"}
        assert entity_issue(rig, key_circuit) is not None
        flow = await self.flow_for(rig, key_heating)
        form = await flow.async_step_init()
        (field,) = form["data_schema"].schema
        assert form["data_schema"].schema[field][1]["domain"] == ["sensor"]
        await flow.async_step_replace({key_heating: "sensor.dn_heating_2"})
        flow = await self.flow_for(rig, key_circuit)
        form = await flow.async_step_init()
        (field,) = form["data_schema"].schema
        assert form["data_schema"].schema[field][1]["domain"] == ["select", "input_select"]
        await flow.async_step_replace({key_circuit: "select.up_circuit_2"})
        assert rig.entry.options["hw_extra_zones"] == [
            {"heating_entity_id": "sensor.up_heating", "circuit_entity_id": "select.up_circuit_2"},
            {"heating_entity_id": "sensor.dn_heating_2", "circuit_entity_id": "select.dn_circuit"},
        ]

    @aio
    async def test_an_extra_zone_that_loses_a_half_is_dropped(self, monkeypatch):
        zones = [{"heating_entity_id": "sensor.up_heating",
                  "circuit_entity_id": "select.up_circuit"}]
        rig = await rig_at(monkeypatch, options={"hw_extra_zones": zones})
        rig.hass.put("sensor.up_heating", "0")
        rig.hass.put("select.up_circuit", "heating")
        await rig.cool(120)
        rig.hass.remove("select.up_circuit")
        await rig.cool(400)
        flow = await self.flow_for(rig, "hw_extra_zone_1_circuit_entity_id")
        await flow.async_step_replace({})
        assert "hw_extra_zones" not in rig.entry.options

    @aio
    async def test_a_flow_for_an_entry_that_is_gone_or_a_key_that_is_not_aborts(
            self, monkeypatch):
        rig = await rig_at(monkeypatch)
        gone = repairs.HotWaterReplaceFlow("nope", "hw_flow_entity_id")
        gone.hass = rig.hass
        assert (await gone.async_step_init())["reason"] == "entry_removed"
        odd = repairs.HotWaterReplaceFlow(EID, "hw_something_else")
        odd.hass = rig.hass
        assert (await odd.async_step_init())["reason"] == "entry_removed"

    @aio
    async def test_a_room_repair_still_gets_the_room_flow(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        flow = await repairs.async_create_fix_flow(
            rig.hass, "e1_source", {"entry_id": "e1", "key": "source_entity_id"})
        assert isinstance(flow, repairs.ReplaceEntityFlow)

    @aio
    async def test_after_the_fix_the_repair_clears(self, monkeypatch):
        rig = await rig_at(monkeypatch)
        rig.hass.remove(OUTDOOR)
        await rig.cool(400)
        flow = await self.flow_for(rig, "hw_outdoor_entity_id")
        await flow.async_step_replace({"hw_outdoor_entity_id": "sensor.new_outdoor"})
        rig.hass.put("sensor.new_outdoor", "4.0")
        await rig.cool(120)
        assert entity_issue(rig, "hw_outdoor_entity_id") is None


# ----------------------------------------------------------------------
# Texts
# ----------------------------------------------------------------------


class TestTheTexts:
    def test_every_repair_has_a_title_and_a_text(self):
        for key in PROBLEMS:
            assert ISSUES[key]["title"] and ISSUES[key]["description"], key
        for key in ("hw_entity_missing", "hw_entity_disabled"):
            assert ISSUES[key]["title"]
            step = ISSUES[key]["fix_flow"]["step"]["replace"]
            assert step["title"] and step["description"]
            assert ISSUES[key]["fix_flow"]["abort"]["entry_removed"]

    def test_the_fix_flow_labels_every_entity_the_entry_can_hold(self):
        for key in ("hw_entity_missing", "hw_entity_disabled"):
            labels = ISSUES[key]["fix_flow"]["step"]["replace"]["data"]
            assert set(labels) == set(repairs.hw_entity_keys()) - {
                "hw_extra_zone_heating_entity_id", "hw_extra_zone_circuit_entity_id"}
            assert all(labels.values())

    def test_every_key_the_code_can_raise_exists(self):
        raised = set(re.findall(r'"(hw_[a-z_]+)"', repairs.__loader__.get_source(
            "roomstat_e2e.repairs").split("def async_update_hot_water_issues")[1].split(
                "def async_clear")[0]))
        assert set(PROBLEMS) <= raised
        assert {"hw_entity_missing", "hw_entity_disabled"} <= set(ISSUES)

    def test_placeholders_in_the_texts_are_the_ones_the_code_gives(self):
        allowed = {"hw_entity_missing": {"entity_id"}, "hw_entity_disabled": {"entity_id"},
                   "hw_meter_rejected": {"reason"}}
        for key in (*PROBLEMS, "hw_entity_missing", "hw_entity_disabled"):
            texts = [ISSUES[key].get("title", ""), ISSUES[key].get("description", "")]
            if "fix_flow" in ISSUES[key]:
                step = ISSUES[key]["fix_flow"]["step"]["replace"]
                texts += [step["title"], step["description"]]
            used = set(re.findall(r"\{(\w+)\}", " ".join(texts)))
            assert used <= allowed.get(key, set()), key

    def test_the_repair_texts_say_nothing_about_a_correction(self):
        text = json.dumps(ISSUES).lower()
        assert "0.81" not in text and "correction" not in text

    def test_the_meter_help_names_the_hob(self):
        assert "hob" in ISSUES["hw_meter_rejected"]["description"]
