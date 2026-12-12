"""The hot water entry's sensors, binary sensors and buttons (design 5.1-5.4).

The real entities on the stub Home Assistant, driven by the manager and the
recorded pipes of 4-5 Dec 2026 (tests/hotwater_rig.py): which entities exist
and what they are called, their device classes, units and state classes, what
they read in each phase, the day's counters and their midnight reset, the
buttons and the services, and what the recorder would write.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest

from tests.ha_harness import _ROOT, e2e
from tests.hotwater_rig import PRESENCE, utc
from tests.test_hotwater_entity import (
    OLD_WINDOWS,
    OLD_WINDOWS_NO_BUFFER,
    SATURDAY,
    aio,
    recorded_day,
)

pytestmark = e2e

STRINGS = json.loads((_ROOT / "strings.json").read_text(encoding="utf-8"))
ICONS = json.loads((_ROOT / "icons.json").read_text(encoding="utf-8"))

HW = "roomstat_hot_water"
BOILER = "roomstat_boiler"
GAS = "roomstat_gas"
LOADS = ("room", "hot_water", "joint")
CONDS = ("condensing", "non_condensing")

# entity id -> (device class, unit, state class); the design's tables.
SENSORS = {
    f"sensor.{HW}_activity": (None, None, None),
    f"sensor.{HW}_state": ("enum", None, None),
    f"sensor.{HW}_next_run": ("timestamp", None, None),
    f"sensor.{HW}_last_reheat": ("timestamp", None, None),
    f"sensor.{HW}_last_full_cycle": ("timestamp", None, None),
    f"sensor.{HW}_store_estimate": ("temperature", "°C", "measurement"),
    f"sensor.{HW}_last_first_burn": ("duration", "min", "measurement"),
    f"sensor.{HW}_gas_saving_today": ("energy", "kWh", "total_increasing"),
    f"sensor.{BOILER}_status": ("enum", None, None),
    f"sensor.{BOILER}_starts_today": (None, None, "total_increasing"),
    f"sensor.{BOILER}_cut_outs_today": (None, None, "total_increasing"),
    f"sensor.{BOILER}_gas_today": ("energy", "kWh", "total_increasing"),
    f"sensor.{BOILER}_condensing_share_today": (None, "%", "measurement"),
    f"sensor.{BOILER}_longest_burn_today": ("duration", "min", "measurement"),
    f"sensor.{BOILER}_last_burn": ("duration", "min", "measurement"),
    f"sensor.{BOILER}_last_call_to_flame": ("duration", "s", "measurement"),
    f"sensor.{BOILER}_last_pause": ("duration", "s", "measurement"),
    f"sensor.{BOILER}_hot_water_shared_share_today": (None, "%", "measurement"),
    f"sensor.{BOILER}_overlay_last": (None, None, None),
    f"sensor.{BOILER}_overlay_cut_outs_avoided": (None, None, "total"),
    f"sensor.{BOILER}_overlay_starts_avoided": (None, None, "total"),
    f"sensor.{BOILER}_overlay_kwh_saved": ("energy", "kWh", "total"),
    f"sensor.{GAS}_meter": ("gas", "m³", "total_increasing"),
    f"sensor.{GAS}_measured_last_interval": (None, "kWh", "measurement"),
    f"sensor.{GAS}_estimate_factor": (None, None, "measurement"),
    "sensor.roomstat_degree_days_today": (None, "°C·day", "total_increasing"),
}
for _load in LOADS:
    SENSORS[f"sensor.{BOILER}_gas_{_load}_today"] = ("energy", "kWh", "total_increasing")
    for _cond in CONDS:
        SENSORS[f"sensor.{BOILER}_burn_{_load}_{_cond}_today"] = (
            "duration", "min", "total_increasing")
BINARY = {f"binary_sensor.{HW}_calling": None, f"binary_sensor.{HW}_problem": "problem"}
BUTTONS = [f"button.{HW}_now", f"button.{HW}_full_cycle_now", f"button.{HW}_stop"]
DAILY = [e for e, spec in SENSORS.items() if spec[2] == "total_increasing"
         and not e.endswith("_meter") and "gas_saving" not in e] + [
    f"sensor.{HW}_gas_saving_today"]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def entity_id_of(entity, platform: str) -> str:
    if platform == "water_heater":
        return f"water_heater.{slug(entity._attr_device_info['name'])}"
    key = getattr(entity, "_attr_translation_key", None)
    if key is None:
        key = entity.entity_description.translation_key
    label = STRINGS["entity"][platform][key]["name"]
    return f"{platform}.{slug(entity._attr_device_info['name'] + ' ' + label)}"


async def house(monkeypatch, start, options=None, *, outside=False, rooms=True):
    """The recorded day's house with every platform's entities added."""
    rig = await recorded_day(monkeypatch, start, options, outside=outside)
    await rig.platforms()
    return rig


def by_id(rig) -> dict:
    return {entity_id_of(e, rig.platform_of[uid]): e for uid, e in rig.entities.items()}


def value(rig, entity_id):
    entity = by_id(rig)[entity_id]
    return entity.is_on if entity_id.startswith("binary_sensor.") else entity.native_value


# ----------------------------------------------------------------------
# What exists
# ----------------------------------------------------------------------


class TestTheEntities:
    @aio
    async def test_every_entity_of_the_design_exists_with_its_id(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        ids = set(by_id(rig))
        expected = set(SENSORS) | set(BINARY) | set(BUTTONS) | {"water_heater.roomstat_hot_water"}
        assert ids == expected

    @aio
    async def test_unique_ids_are_unique_and_carry_the_entry(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        uids = list(rig.entities)
        assert len(uids) == len(set(uids)) == len(SENSORS) + len(BINARY) + len(BUTTONS) + 1
        assert all(uid.startswith("hw1_") for uid in uids)

    @aio
    async def test_the_devices(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        devices = {}
        for entity_id, entity in by_id(rig).items():
            info = entity._attr_device_info
            devices.setdefault(info["name"], set()).add(entity_id)
            assert info["identifiers"] <= {("roomstat", f"hw1_{d}") for d in
                                           ("hot_water", "boiler", "gas", "roomstat")}
        assert set(devices) == {"Roomstat hot water", "Roomstat boiler", "Roomstat gas",
                                "Roomstat"}
        assert devices["Roomstat gas"] == {f"sensor.{GAS}_{k}" for k in (
            "meter", "measured_last_interval", "estimate_factor")}
        assert devices["Roomstat"] == {"sensor.roomstat_degree_days_today"}
        assert f"sensor.{HW}_gas_saving_today" in devices["Roomstat hot water"]
        assert all(e.startswith(f"sensor.{BOILER}_") for e in devices["Roomstat boiler"])

    @aio
    async def test_device_classes_units_and_state_classes_are_the_designs(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        found = by_id(rig)
        for entity_id, (device_class, unit, state_class) in SENSORS.items():
            description = found[entity_id].entity_description if hasattr(
                found[entity_id], "entity_description") else None
            if entity_id.endswith("_activity"):
                continue
            got = (
                getattr(description.device_class, "value", description.device_class),
                description.native_unit_of_measurement,
                getattr(description.state_class, "value", description.state_class))
            assert got == (device_class, unit, state_class), entity_id
        problem = found[f"binary_sensor.{HW}_problem"]
        assert problem._attr_device_class.value == "problem"

    @aio
    async def test_the_enum_sensors_list_every_state_they_can_read(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        found = by_id(rig)
        assert found[f"sensor.{HW}_state"].entity_description.options == [
            "off", "vacation", "idle", "calling", "heating", "buffer_trial", "full_cycle",
            "timed", "tado_off"]
        assert found[f"sensor.{BOILER}_status"].entity_description.options == [
            "firing", "paused", "starting", "idle"]
        for key in ("state", "status"):
            states = STRINGS["entity"]["sensor"][key]["state"]
            options = found[f"sensor.{HW if key == 'state' else BOILER}_{key}"] \
                .entity_description.options
            assert set(states) == set(options)

    @aio
    async def test_every_entity_has_a_name_and_an_icon(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        for entity_id, entity in by_id(rig).items():
            platform = entity_id.split(".")[0]
            if platform == "water_heater":
                assert entity._attr_icon
                continue
            key = getattr(entity, "_attr_translation_key", None) or \
                entity.entity_description.translation_key
            assert STRINGS["entity"][platform][key]["name"], entity_id
            assert ICONS["entity"][platform][key]["default"].startswith("mdi:"), entity_id

    @aio
    async def test_no_polling_and_the_manager_says_when_to_write(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        for entity in rig.entities.values():
            assert entity._attr_should_poll is False and entity._attr_has_entity_name is True
        sensor = rig.entities["hw1_starts_today"]
        writes = getattr(sensor, "state_writes", 0)
        await rig.pipes(40.0, 39.0)
        assert sensor.state_writes > writes

    @aio
    async def test_a_room_entry_sets_up_only_its_own_entities(self, monkeypatch):
        # The platforms branch on the entry's kind: a room entry has no kind,
        # so none of the hot water classes are created for it.
        import importlib

        hotwater_sensors = importlib.import_module("roomstat_e2e.hotwater_sensors")
        called = []
        monkeypatch.setattr(hotwater_sensors, "async_setup_hot_water_sensors",
                            lambda *a, **k: called.append(a))
        for name in ("sensor", "binary_sensor", "button"):
            module = importlib.import_module(f"roomstat_e2e.{name}")
            room = type("E", (), {"data": {"source_entity_id": "climate.trv"}, "entry_id": "r",
                                  "options": {}})()
            hass = type("H", (), {"data": {"roomstat": {}}})()
            with pytest.raises(KeyError):                 # it looks for its coordinator
                await module.async_setup_entry(hass, room, lambda e: None)
        assert called == []


# ----------------------------------------------------------------------
# What they read
# ----------------------------------------------------------------------


class TestStatesByPhase:
    @aio
    async def test_idle_before_any_reheat(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 8, 0))
        await rig.cool(120)
        assert value(rig, f"sensor.{HW}_state") == "idle"
        assert value(rig, f"sensor.{HW}_next_run") == dt.datetime(2026, 12, 5, 14, 0, tzinfo=dt.UTC)
        found = by_id(rig)
        assert found[f"sensor.{HW}_next_run"].extra_state_attributes == {
            "early_from": "2026-12-05T13:00:00+00:00"}
        assert value(rig, f"sensor.{HW}_last_reheat") is None
        assert value(rig, f"sensor.{HW}_last_full_cycle") is None
        assert value(rig, f"sensor.{HW}_store_estimate") is None
        assert value(rig, f"sensor.{HW}_last_first_burn") is None
        assert value(rig, f"binary_sensor.{HW}_calling") is False
        assert found[f"binary_sensor.{HW}_problem"].is_on is False
        assert found[f"binary_sensor.{HW}_problem"].extra_state_attributes == {"reason": None}
        assert value(rig, f"sensor.{BOILER}_status") == "idle"
        assert value(rig, f"sensor.{BOILER}_overlay_last") is None
        assert found[f"sensor.{BOILER}_overlay_last"].extra_state_attributes == {"events": []}
        assert value(rig, f"sensor.{BOILER}_last_burn") is None
        assert value(rig, f"sensor.{GAS}_meter") == 27535.762      # the seeds

    @aio
    async def test_during_a_run_and_after_it(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS_NO_BUFFER)
        found = by_id(rig)
        await rig.replay(start, utc(4, 18, 50), outside=False)
        assert value(rig, f"sensor.{HW}_state") in ("calling", "heating")
        assert found[f"binary_sensor.{HW}_calling"].is_on is True
        assert value(rig, f"sensor.{BOILER}_status") == "firing"
        assert value(rig, f"sensor.{HW}_next_run") is None             # one is on
        await rig.replay(utc(4, 18, 50), utc(4, 19, 30), outside=False)
        assert value(rig, f"sensor.{HW}_state") == "idle"
        assert found[f"binary_sensor.{HW}_calling"].is_on is False
        last = value(rig, f"sensor.{HW}_last_reheat")
        assert last.isoformat().startswith("2026-12-04T19:01")
        attrs = found[f"sensor.{HW}_last_reheat"].extra_state_attributes
        assert attrs["kind"] == "anchor" and attrs["stop_reason"] == "efficient"
        assert attrs["first_burn_min"] == 14.3
        assert attrs["stored_kwh"] > attrs["stored_kwh_low"] > 0
        assert attrs["store_estimate_c"] == 53.0
        # The pipes at the stop (2.28.10, recorded only): hot water alone.
        assert attrs["stop_return_c"] == pytest.approx(57.7)
        assert attrs["stop_flow_c"] == pytest.approx(65.11)
        assert attrs["stop_shared"] is False
        assert value(rig, f"sensor.{HW}_last_first_burn") == 14.3
        assert 52.0 < value(rig, f"sensor.{HW}_store_estimate") <= 53.0
        runs = attrs["runs"]
        assert runs[0]["stop_reason"] == "efficient" and runs[0]["kind"] == "anchor"
        json.dumps(attrs)

    @aio
    async def test_the_full_cycle_phase_and_its_record(self, monkeypatch):
        start = utc(5, 1, 30)
        rig = await house(monkeypatch, start, SATURDAY)
        found = by_id(rig)
        await rig.replay(start, utc(5, 3, 30), outside=False)
        assert value(rig, f"sensor.{HW}_state") == "full_cycle"
        await rig.replay(utc(5, 3, 30), utc(5, 5, 0), outside=False)
        assert value(rig, f"sensor.{HW}_state") == "idle"
        done = value(rig, f"sensor.{HW}_last_full_cycle")
        assert done.isoformat().startswith("2026-12-05T03:53")
        attrs = found[f"sensor.{HW}_last_full_cycle"].extra_state_attributes
        assert attrs["basis"] == "pause" and attrs["store_estimate_c"] == pytest.approx(59.5, abs=1)

    @aio
    async def test_a_buffer_attempt_reads_as_a_trial(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        seen = set()
        for minute in range(0, 25):
            await rig.replay(max(start, utc(5, 6, 29) + minute * 30 - 30) if minute else
                             utc(4, 17, 0), utc(5, 6, 29) + minute * 30, outside=False) \
                if minute < 1 else await rig.replay(
                    rig.clock.now, utc(5, 6, 29) + minute * 30, outside=False)
            seen.add(value(rig, f"sensor.{HW}_state"))
        assert "buffer_trial" in seen

    @aio
    async def test_off_vacation_and_timed(self, monkeypatch):
        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40))
        await rig.platforms()
        await rig.entity.async_set_operation_mode("off")
        assert value(rig, f"sensor.{HW}_state") == "off"
        assert value(rig, f"sensor.{HW}_next_run") is None
        await rig.entity.async_set_operation_mode("auto")
        await rig.set(PRESENCE, "off")
        await rig.entity.async_turn_away_mode_on()
        assert value(rig, f"sensor.{HW}_state") == "vacation"
        await rig.entity.async_turn_away_mode_off()
        await rig.advance_to(utc(5, 14, 1))                   # the pipes are silent
        assert value(rig, f"sensor.{HW}_state") == "timed"
        assert by_id(rig)[f"binary_sensor.{HW}_problem"].is_on is True
        assert by_id(rig)[f"binary_sensor.{HW}_problem"].extra_state_attributes == {
            "reason": "sensors_stale"}
        assert value(rig, f"sensor.{BOILER}_status") == "idle"

    @aio
    async def test_the_boiler_status_follows_the_burner(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        statuses = set()
        end = utc(4, 21, 0)
        t = start
        while t < end:
            t = min(end, t + 120)
            await rig.replay(rig.clock.now, t, outside=False)
            statuses.add(value(rig, f"sensor.{BOILER}_status"))
        assert {"firing", "idle"} <= statuses
        assert statuses <= {"firing", "paused", "starting", "idle"}

    @aio
    async def test_the_day_so_far(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(5, 12, 30), outside=False)
        found = by_id(rig)
        today = rig.manager.stats.today(rig.clock.now)
        assert value(rig, f"sensor.{BOILER}_starts_today") == today.starts > 0
        assert value(rig, f"sensor.{BOILER}_cut_outs_today") == today.cut_outs > 0
        for load in LOADS:
            for cond in CONDS:
                assert value(rig, f"sensor.{BOILER}_burn_{load}_{cond}_today") == round(
                    today.burn_s[f"{load}_{cond}"] / 60.0, 1)
        assert value(rig, f"sensor.{BOILER}_gas_today") == round(today.gas_total_kwh, 2)
        parts = sum(value(rig, f"sensor.{BOILER}_gas_{load}_today") for load in LOADS)
        assert parts == pytest.approx(value(rig, f"sensor.{BOILER}_gas_today"), abs=0.02)
        total = found[f"sensor.{BOILER}_gas_today"].extra_state_attributes
        assert total["condensing_kwh"] + total["non_condensing_kwh"] == pytest.approx(
            value(rig, f"sensor.{BOILER}_gas_today"), abs=0.02)
        room = found[f"sensor.{BOILER}_gas_room_today"].extra_state_attributes
        assert set(room) == {"condensing_kwh", "non_condensing_kwh"}
        share = found[f"sensor.{BOILER}_condensing_share_today"]
        assert share.native_value == round(today.condensing_share * 100.0)
        assert set(share.extra_state_attributes) == set(LOADS)
        assert value(rig, f"sensor.{BOILER}_longest_burn_today") == round(
            today.longest_burn_s / 60.0, 1)
        assert value(rig, f"sensor.{BOILER}_hot_water_shared_share_today") == round(
            today.shared_share * 100.0)
        assert value(rig, "sensor.roomstat_degree_days_today") == round(today.degree_days, 1) > 0
        last = rig.manager.stats.last_burn
        assert value(rig, f"sensor.{BOILER}_last_burn") == round(last.duration_s / 60.0, 1)
        assert found[f"sensor.{BOILER}_last_burn"].extra_state_attributes["ended_by"] in (
            "call", "cut_out", "unknown")
        assert value(rig, f"sensor.{BOILER}_last_call_to_flame") == round(
            rig.manager.stats.last_call_to_flame_s)
        assert value(rig, f"sensor.{BOILER}_last_pause") == round(rig.manager.stats.last_pause_s)

    @aio
    async def test_the_saving_against_the_old_schedule_is_priced(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(5, 12, 30), outside=False)
        kwh = value(rig, f"sensor.{HW}_gas_saving_today")
        attrs = by_id(rig)[f"sensor.{HW}_gas_saving_today"].extra_state_attributes
        assert kwh > 0
        assert attrs["pounds"] == round(kwh * 0.0684, 2)
        assert attrs["week_kwh"] >= kwh and attrs["estimate"] is True
        assert attrs["week_pounds"] == round(attrs["week_kwh"] * 0.0684, 2)

    @aio
    async def test_the_price_follows_the_option(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, {**OLD_WINDOWS, "hw_price_p_per_kwh": 10.0})
        await rig.replay(start, utc(5, 12, 30), outside=False)
        kwh = value(rig, f"sensor.{HW}_gas_saving_today")
        attrs = by_id(rig)[f"sensor.{HW}_gas_saving_today"].extra_state_attributes
        assert attrs["pounds"] == round(kwh * 0.10, 2)

    @aio
    async def test_the_overlay_verdict_and_tally(self, monkeypatch):
        start = utc(4, 18, 0)
        rig = await house(monkeypatch, start, outside=True)
        await rig.replay(start, utc(5, 10, 30))
        found = by_id(rig)
        verdict = value(rig, f"sensor.{BOILER}_overlay_last")
        assert verdict and len(verdict) <= 255
        attrs = found[f"sensor.{BOILER}_overlay_last"].extra_state_attributes
        assert attrs["verdict"] == rig.manager.stats.overlay_last.verdict
        assert attrs["room"] == "living" and attrs["kind"] in ("heatup", "buffer")
        assert 1 <= len(attrs["events"]) <= 10
        assert attrs["events"][0]["verdict"] == attrs["verdict"]       # newest first
        json.dumps(attrs)
        tally = rig.manager.stats.overlay_tally(rig.clock.now)
        assert value(rig, f"sensor.{BOILER}_overlay_cut_outs_avoided") == tally["cut_outs_avoided"]
        assert value(rig, f"sensor.{BOILER}_overlay_starts_avoided") == tally["starts_avoided"]
        assert value(rig, f"sensor.{BOILER}_overlay_kwh_saved") == tally["kwh"]
        tallies = found[f"sensor.{BOILER}_overlay_cut_outs_avoided"].extra_state_attributes
        assert tallies["estimate"] is True and tallies["events"] == tally["events"]

    @aio
    async def test_a_long_verdict_is_clipped_to_the_state_limit(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        event = type("Event", (), {"verdict": "x" * 400})()
        rig.manager.stats._events.append(event)
        try:
            assert len(value(rig, f"sensor.{BOILER}_overlay_last")) <= 255
        finally:
            rig.manager.stats._events.pop()

    @aio
    async def test_the_gas_meter_entities(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 15, 0))
        found = by_id(rig)
        assert value(rig, f"sensor.{GAS}_meter") == 27535.762
        assert value(rig, f"sensor.{GAS}_estimate_factor") == 1.0
        ok, _ = await rig.manager.async_add_gas_reading(27537.0, utc(5, 15, 0), False)
        assert ok
        assert value(rig, f"sensor.{GAS}_meter") == 27537.0
        interval = found[f"sensor.{GAS}_measured_last_interval"]
        assert interval.native_value == round((27537.0 - 27535.762) * 11.2, 2)
        attrs = interval.extra_state_attributes
        assert attrs["from"] == "2026-12-05T14:03:00+00:00"
        assert attrs["to"] == "2026-12-05T15:00:00+00:00"
        assert attrs["kwh_per_day"] == pytest.approx(attrs["to"] and 13.8656 / (57 * 60) * 86400,
                                                      rel=0.01)
        assert {"model_kwh", "ratio", "counts"} <= set(attrs)
        json.dumps(attrs)

    @aio
    async def test_a_figure_that_cannot_be_worked_out_is_unknown_not_an_error(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        sensor = rig.entities["hw1_gas_today"]
        rig.manager.stats = None                      # anything raising in a value function
        assert sensor.native_value is None
        assert sensor.extra_state_attributes is None

    @aio
    async def test_the_activity_sensor_is_the_log(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 40))
        activity = rig.entities["hw1_activity"]
        assert rig.manager.activity_entity is activity
        assert activity._unrecorded_attributes == {"log"}
        await rig.cool(1200)
        assert activity.native_value == "Hot water is on (the Tado timer is set)"
        log = activity.extra_state_attributes["log"]
        assert log[0] == "07:00  Hot water is on (the Tado timer is set)"
        assert log[1].startswith("07:00  Hot water run started")
        activity.pending_line = "a line being written"
        assert activity.native_value == "a line being written"
        assert activity.extra_state_attributes["log"] == log      # only a new line changes it

    @aio
    async def test_every_line_is_written_as_a_state_of_its_own(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 40))
        written = []
        activity = rig.entities["hw1_activity"]
        activity.async_write_ha_state = lambda: written.append(activity.native_value)
        await rig.cool(1200)
        lines = [w for i, w in enumerate(written) if i == 0 or w != written[i - 1]]
        log = [line.split("  ", 1)[1] for line in reversed(activity.extra_state_attributes["log"])]
        started = log.index(next(t for t in log if t.startswith("Hot water run started")))
        # every line of the log reached the state, in order, one by one
        assert lines[-(len(log) - started):] == log[started:]
        assert log[-1] == "Hot water is on (the Tado timer is set)"

    @aio
    async def test_the_entities_are_unavailable_until_the_manager_starts(self, monkeypatch):
        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), start_entity=False)
        await rig.platforms()
        assert all(e.available is False for uid, e in rig.entities.items()
                   if uid != rig.entity._attr_unique_id)


# ----------------------------------------------------------------------
# The day's counters
# ----------------------------------------------------------------------


class TestTheDaysCounters:
    @aio
    async def test_a_counter_never_goes_down_within_a_day(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        found = by_id(rig)
        last: dict[str, float] = {}
        t = start
        while t < utc(4, 23, 59, 0):
            t = min(utc(4, 23, 59), t + 150)
            await rig.replay(rig.clock.now, t, outside=False)
            for entity_id in DAILY:
                now = found[entity_id].native_value
                assert now >= last.get(entity_id, 0), (entity_id, t)
                last[entity_id] = now
        assert last[f"sensor.{BOILER}_starts_today"] > 0

    @aio
    async def test_a_provisional_figure_that_falls_back_is_held_at_its_peak(self, monkeypatch):
        rig = await house(monkeypatch, utc(5, 6, 0))
        sensor = rig.entities["hw1_gas_today"]
        rig.manager.stats.today = lambda now, **_: type("D", (), {"gas_total_kwh": 5.0})()
        assert sensor.native_value == 5.0
        rig.manager.stats.today = lambda now, **_: type("D", (), {"gas_total_kwh": 4.6})()
        assert sensor.native_value == 5.0

    @aio
    async def test_the_counters_start_again_at_local_midnight(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        found = by_id(rig)
        await rig.replay(start, utc(4, 23, 55), outside=False)
        before = {e: found[e].native_value for e in DAILY}
        assert before[f"sensor.{BOILER}_starts_today"] >= 5
        assert before[f"sensor.{BOILER}_gas_today"] > 5
        await rig.replay(utc(4, 23, 55), utc(5, 0, 4), outside=False)
        after = {e: found[e].native_value for e in DAILY}
        for entity_id in DAILY:
            assert after[entity_id] <= before[entity_id], entity_id
        assert after[f"sensor.{BOILER}_starts_today"] <= 1
        assert after[f"sensor.{BOILER}_gas_today"] < 1.0
        assert after["sensor.roomstat_degree_days_today"] < 0.1
        assert after[f"sensor.{HW}_gas_saving_today"] == 0

    @aio
    async def test_the_midnight_follows_the_home_assistant_time_zone(self, monkeypatch):
        import zoneinfo

        rig = await house(monkeypatch, utc(5, 6, 0))
        rig.manager.tz = zoneinfo.ZoneInfo("Europe/London")
        sensor = rig.entities["hw1_starts_today"]
        assert sensor.native_value is not None
        assert sensor._day == "2026-12-05"

    def test_the_counters_are_total_increasing_and_the_overlay_tallies_total(self):
        import importlib

        sensors = importlib.import_module("roomstat_e2e.hotwater_sensors")
        for description in sensors.DESCRIPTIONS:
            state_class = getattr(description.state_class, "value", description.state_class)
            if description.daily:
                assert state_class == "total_increasing", description.key
            if description.key.startswith("overlay_") and description.key != "overlay_last":
                assert state_class == "total", description.key


# ----------------------------------------------------------------------
# The recorder
# ----------------------------------------------------------------------


def snapshot(entity):
    """What the recorder would compare: the state and the recorded attributes."""
    attrs = getattr(entity, "extra_state_attributes", None) or {}
    recorded = {k: v for k, v in attrs.items()
                if k not in getattr(entity, "_unrecorded_attributes", ())}
    state = entity.native_value if hasattr(entity, "native_value") else entity.is_on
    return json.dumps([str(state), recorded], sort_keys=True, default=str)


class TestTheRecorder:
    def test_lists_and_drifting_attributes_are_unrecorded(self):
        import importlib

        sensors = importlib.import_module("roomstat_e2e.hotwater_sensors")
        assert sensors.UNRECORDED_ATTRIBUTES == {"log", "runs", "events", "room", "hot_water",
                                                 "joint"}
        assert sensors.HotWaterSensor._unrecorded_attributes is sensors.UNRECORDED_ATTRIBUTES
        assert sensors.HotWaterActivitySensor._unrecorded_attributes == {"log"}

    @aio
    async def test_an_idle_hour_writes_rows_only_for_the_slow_drifters(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(5, 11, 30), outside=False)
        found = by_id(rig)
        await rig.replay(utc(5, 11, 30), utc(5, 11, 55), outside=False)
        changes: dict[str, int] = {}
        previous = {e: snapshot(entity) for e, entity in found.items()
                    if not e.startswith(("button.", "water_heater."))}
        # Idle: no pipe report changes anything, the clock moves on.
        for _ in range(60):
            await rig.advance(60)
            await rig.pipes(24.0, 23.5)
            for entity_id, before in list(previous.items()):
                now = snapshot(found[entity_id])
                if now != before:
                    changes[entity_id] = changes.get(entity_id, 0) + 1
                previous[entity_id] = now
        assert set(changes) <= {f"sensor.{HW}_store_estimate", f"sensor.{BOILER}_status",
                                f"sensor.{HW}_last_reheat",
                                "sensor.roomstat_degree_days_today"}, changes
        # A tenth of a degree day an hour at most (it is rounded to a tenth).
        assert changes.get("sensor.roomstat_degree_days_today", 0) <= 6
        # The store estimate loses a tenth of a degree every few minutes: a few
        # rows an hour, not one per step.
        assert changes.get(f"sensor.{HW}_store_estimate", 0) <= 12

    @aio
    async def test_the_water_heaters_recorded_attributes_do_not_drift(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        await rig.replay(start, utc(5, 11, 30), outside=False)
        water_heater = rig.entity

        def recorded():
            attrs = water_heater.extra_state_attributes
            return {k: v for k, v in attrs.items() if k not in water_heater._unrecorded_attributes}

        first = recorded()
        for _ in range(45):
            await rig.advance(60)
            await rig.pipes(24.0, 23.5)
        assert recorded() == first

    @aio
    async def test_a_counter_writes_a_row_only_when_it_changes(self, monkeypatch):
        start = utc(4, 17, 0)
        rig = await house(monkeypatch, start, OLD_WINDOWS)
        entity = by_id(rig)[f"sensor.{BOILER}_starts_today"]
        rows = 0
        previous = snapshot(entity)
        t = start
        while t < utc(4, 21, 0):
            t += 30
            await rig.replay(rig.clock.now, t, outside=False)
            now = snapshot(entity)
            rows += now != previous
            previous = now
        assert rows == entity.native_value                  # one row per start


# ----------------------------------------------------------------------
# The buttons and the services
# ----------------------------------------------------------------------


class TestButtonsAndServices:
    @aio
    async def test_the_now_button_starts_a_run(self, monkeypatch):
        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.platforms()
        await rig.cool(120)
        await rig.entities["hw1_now"].async_press()
        (call,) = rig.starts()
        assert call[3]["time_period"] == "01:15:00"
        assert value(rig, f"binary_sensor.{HW}_calling") is True
        assert value(rig, f"sensor.{HW}_state") == "calling"
        assert rig.entity.extra_state_attributes["run_kind"] == "manual"

    @aio
    async def test_the_full_cycle_button_starts_a_two_hour_run(self, monkeypatch):
        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.platforms()
        await rig.cool(120)
        await rig.entities["hw1_full_cycle_now"].async_press()
        (call,) = rig.starts()
        assert call[3]["time_period"] == "02:00:00"
        assert rig.entity.extra_state_attributes["run_kind"] == "full_cycle"

    @aio
    async def test_a_press_that_cannot_start_a_run_says_why(self, monkeypatch):
        from homeassistant.exceptions import ServiceValidationError

        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.platforms()
        await rig.cool(120)
        await rig.entities["hw1_now"].async_press()
        with pytest.raises(ServiceValidationError, match="already running") as info:
            await rig.entities["hw1_now"].async_press()
        assert info.value.translation_key == "hw_run_refused"
        assert len(rig.starts()) == 1

    @aio
    async def test_the_buttons_have_no_state_of_their_own(self, monkeypatch):
        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.platforms()
        for uid in ("hw1_now", "hw1_full_cycle_now"):
            assert rig.platform_of[uid] == "button"
            assert getattr(rig.entities[uid], "_attr_device_class", None) is None

    @aio
    async def test_the_run_service_on_the_real_manager(self, monkeypatch):
        from homeassistant.exceptions import ServiceValidationError

        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        await rig.platforms()
        await rig.cool(120)
        await rig.service("hot_water_run", {"full_cycle": True})
        (call,) = rig.starts()
        assert call[3]["time_period"] == "02:00:00"
        with pytest.raises(ServiceValidationError, match="Hot water run not started"):
            await rig.service("hot_water_run", {})
        assert rig.entity.extra_state_attributes["run_kind"] == "full_cycle"

    @aio
    async def test_the_gas_reading_service_records_and_rejects(self, monkeypatch):
        from homeassistant.exceptions import ServiceValidationError

        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 15, 0))
        await rig.platforms()
        await rig.service("add_gas_meter_reading", {"reading": 27536.2})
        assert value(rig, f"sensor.{GAS}_meter") == 27536.2
        await rig.service("add_gas_meter_reading", {
            "reading": 27535.9, "at": dt.datetime(2026, 12, 5, 14, 30, tzinfo=dt.UTC)})
        assert len(rig.manager.stats.gas.readings) == 9              # 7 seeds and the 2 new
        with pytest.raises(ServiceValidationError, match="below the previous reading") as info:
            await rig.service("add_gas_meter_reading", {
                "reading": 27500.0, "at": dt.datetime(2026, 12, 5, 15, 10, tzinfo=dt.UTC)})
        assert info.value.translation_key == "hw_reading_rejected"
        later = {"at": dt.datetime(2026, 12, 5, 15, 20, tzinfo=dt.UTC)}
        with pytest.raises(ServiceValidationError, match="a jump of"):
            await rig.service("add_gas_meter_reading", {"reading": 27700.0, **later})
        await rig.service("add_gas_meter_reading", {"reading": 27700.0, "force": True, **later})
        assert value(rig, f"sensor.{GAS}_meter") == 27700.0
        with pytest.raises(Exception, match="too small"):
            await rig.service("add_gas_meter_reading", {"reading": -1})

    @aio
    async def test_a_service_with_no_hot_water_entry_running_is_refused(self, monkeypatch):
        from homeassistant.exceptions import ServiceValidationError

        from tests.hotwater_rig import Rig

        rig = await Rig.create(monkeypatch, start=utc(5, 8, 0))
        rig.hass.data.clear()
        with pytest.raises(ServiceValidationError, match="not set up") as info:
            await rig.service("hot_water_run")
        assert info.value.translation_key == "hw_not_set_up"

    def test_the_services_have_strings_and_icons(self):
        for name in ("hot_water_run", "add_gas_meter_reading"):
            assert STRINGS["services"][name]["name"]
            assert ICONS["services"][name]["service"].startswith("mdi:")
        assert {"hw_run_refused", "hw_reading_rejected", "hw_not_set_up"} <= set(
            STRINGS["exceptions"])
        assert Path(_ROOT / "services.yaml").read_text().count("hot_water_run") >= 1
