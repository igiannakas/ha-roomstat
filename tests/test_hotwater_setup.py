"""The hot water entry: its settings, the setup and options forms, the entry
kind and its migration, the services and the strings (WP7).

The settings and their checks are HA-free (``hotwater_options``) and run on
their own; the forms run on the stub flow base classes of
``tests/hotwater_harness.py`` (voluptuous itself is not installed here).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import types

import pytest

from tests.ha_harness import _ROOT, _run, e2e
from tests.hotwater_harness import AbortFlow, load_flow_modules
from tests.pure_modules import hotwater_options as ho
from tests.pure_modules import parameters

STRINGS = json.loads((_ROOT / "strings.json").read_text(encoding="utf-8"))

ENTITIES = {
    "hw_water_heater_entity_id": "water_heater.hot_water",
    "hw_flow_entity_id": "sensor.boiler_flow",
    "hw_return_entity_id": "sensor.boiler_return",
}


# ---------------------------------------------------------------------------
# The settings, HA-free
# ---------------------------------------------------------------------------

class TestDefaults:
    def test_the_defaults_are_the_controllers(self):
        cfg, gas = ho.config_from_options(ho.default_options())
        assert cfg == parameters.HotWaterConfig()
        assert gas == parameters.GasModelConfig()

    def test_no_options_at_all_are_the_defaults(self):
        assert ho.config_from_options({}) == (
            parameters.HotWaterConfig(), parameters.GasModelConfig())

    def test_the_owners_decisions(self):
        cfg, gas = ho.config_from_options(ho.default_options())
        assert cfg.buffer_lockout_s == 1800.0          # 30 min, not hours (decisions.md)
        assert ho.default_options()["hw_buffer_lockout_min"] == 30
        assert cfg.anchors == ("07:00", "14:00", "21:00")
        assert (cfg.full_cycle_weekday, cfg.full_cycle_anchor) == (6, 0)   # Sunday, the 07:00 run
        assert cfg.away_runs == "all" and cfg.arrival_run is True
        assert cfg.stop_mode == "adaptive" and cfg.buffer_enabled is True
        assert gas.kwh_per_m3 == 11.2 and gas.price_p_per_kwh == 6.84

    def test_the_table_of_ranges(self):
        table = {
            "hw_early_window_min": (60, 0, 90), "hw_skip_window_min": (90, 0, 180),
            "hw_heavy_first_burn_min": (30, 15, 60), "hw_flow_setting_c": (64, 50, 80),
            "hw_full_cycle_interval_days": (7, 1, 14), "hw_buffer_lockout_min": (30, 5, 720),
            "hw_timed_run_min": (45, 20, 75), "hw_gas_kwh_per_m3": (11.2, 9, 13),
            "hw_price_p_per_kwh": (6.84, 1, 50),
        }
        assert {s.key for s in ho.NUMBER_SPECS} == set(table)
        for spec in ho.NUMBER_SPECS:
            default, low, high = table[spec.key]
            assert (spec.default, spec.minimum, spec.maximum) == (default, low, high)

    def test_every_number_reaches_the_config(self):
        options = {
            "hw_early_window_min": 30, "hw_skip_window_min": 120, "hw_heavy_first_burn_min": 40,
            "hw_flow_setting_c": 70, "hw_full_cycle_interval_days": 10,
            "hw_buffer_lockout_min": 45, "hw_timed_run_min": 60,
            "hw_gas_kwh_per_m3": 10.5, "hw_price_p_per_kwh": 7.5,
        }
        cfg, gas = ho.config_from_options(options)
        assert (cfg.early_window_s, cfg.skip_window_s, cfg.heavy_first_burn_s) == (1800, 7200, 2400)
        assert (cfg.flow_setting_c, cfg.full_cycle_interval_days) == (70, 10)
        assert (cfg.buffer_lockout_s, cfg.timed_run_s) == (2700, 3600)
        assert (gas.kwh_per_m3, gas.price_p_per_kwh) == (10.5, 7.5)
        # min_gap_s is not a setting: the skip window sets only skip_window_s.
        assert cfg.min_gap_s == parameters.HotWaterConfig().min_gap_s

    @pytest.mark.parametrize("bad", [-1, 1e9, "soon", None, True, float("nan"), float("inf")])
    def test_a_bad_number_keeps_its_default(self, bad):
        cfg, _ = ho.config_from_options({"hw_early_window_min": bad, "hw_flow_setting_c": bad})
        assert cfg.early_window_s == parameters.HotWaterConfig().early_window_s
        assert cfg.flow_setting_c == parameters.HotWaterConfig().flow_setting_c

    def test_the_choices(self):
        cfg, _ = ho.config_from_options({
            "hw_stop_mode": "conservative", "hw_away_runs": "reduced",
            "hw_full_cycle_weekday": "wed", "hw_full_cycle_anchor": 3,
            "hw_buffer": False, "hw_arrival_run": False,
        })
        assert (cfg.stop_mode, cfg.away_runs, cfg.full_cycle_weekday) == ("conservative", "reduced", 2)
        assert (cfg.full_cycle_anchor, cfg.buffer_enabled, cfg.arrival_run) == (2, False, False)
        bad, _ = ho.config_from_options({
            "hw_stop_mode": "wild", "hw_away_runs": "never", "hw_full_cycle_weekday": "someday",
            "hw_full_cycle_anchor": 4, "hw_buffer": "yes"})
        assert bad == parameters.HotWaterConfig()

    def test_the_weekday_may_be_a_number(self):
        assert ho.weekday_index(0) == 0 and ho.weekday_index("6") == 6
        assert ho.weekday_index(7) is None and ho.weekday_index("SUN") == 6
        assert ho.weekday_index(2.5) is None and ho.weekday_index(None) is None


class TestAnchors:
    @pytest.mark.parametrize("given, kept", [
        ("07:00", "07:00"), ("07:00:00", "07:00"), ("7:05", "07:05"), (" 21:30:00 ", "21:30")])
    def test_a_time_is_normalised(self, given, kept):
        assert ho.normalize_anchor(given) == kept

    @pytest.mark.parametrize("bad", ["", "25:00", "07:60", "07", "noon", "07:00:30", None, 7])
    def test_what_is_no_time(self, bad):
        with pytest.raises(ValueError):
            ho.normalize_anchor(bad)

    def test_three_hours_apart_including_the_wrap(self):
        assert ho.anchors_apart(["07:00", "14:00", "21:00"])
        assert ho.anchors_apart(["06:00", "09:00", "12:00"])          # exactly 3 h apart is allowed
        assert not ho.anchors_apart(["06:00", "08:59", "14:00"])
        assert ho.anchors_apart(["07:00", "14:00", "22:30"])          # 22:30 to 07:00 is 8.5 h: fine
        assert not ho.anchors_apart(["01:00", "14:00", "23:00"])      # the wrap: 2 h
        assert not ho.anchors_apart(["07:00", "07:00", "14:00"])

    def test_anchors_too_close_fall_back_to_the_defaults(self):
        cfg, _ = ho.config_from_options({
            "hw_anchor_1": "07:00", "hw_anchor_2": "08:00", "hw_anchor_3": "21:00"})
        assert cfg.anchors == ("07:00", "14:00", "21:00")

    def test_a_form_time_reaches_the_config(self):
        cfg, _ = ho.config_from_options(
            {"hw_anchor_1": "06:30:00", "hw_anchor_2": "13:00", "hw_anchor_3": "20:15:00"})
        assert cfg.anchors == ("06:30", "13:00", "20:15")


class TestFormErrors:
    def good(self, **extra):
        return {**ENTITIES, **extra}

    def test_a_good_form(self):
        assert ho.form_errors(self.good()) == {}
        assert ho.form_errors({**self.good(), **ho.default_options()}) == {}

    @pytest.mark.parametrize("key", list(ENTITIES))
    def test_each_required_entity(self, key):
        form = self.good()
        del form[key]
        assert ho.form_errors(form) == {key: "hw_entity_required"}
        form[key] = ""
        assert ho.form_errors(form) == {key: "hw_entity_required"}

    def test_flow_and_return_are_two_sensors(self):
        form = self.good(hw_return_entity_id=ENTITIES["hw_flow_entity_id"])
        assert ho.form_errors(form) == {"base": "hw_flow_return_same"}

    def test_an_anchor_that_is_no_time(self):
        assert ho.form_errors(self.good(hw_anchor_2="25:00")) == {"hw_anchor_2": "hw_anchor_invalid"}

    def test_anchors_less_than_three_hours_apart(self):
        form = self.good(hw_anchor_1="07:00", hw_anchor_2="09:30", hw_anchor_3="21:00")
        assert ho.form_errors(form) == {"base": "hw_anchors_too_close"}

    def test_the_wrap_counts(self):
        form = self.good(hw_anchor_1="01:00", hw_anchor_2="12:00", hw_anchor_3="23:00")
        assert ho.form_errors(form) == {"base": "hw_anchors_too_close"}

    def test_half_an_extra_zone(self):
        assert ho.form_errors(self.good(hw_extra_zone_heating_entity_id="sensor.bath")) == {
            "base": "hw_extra_zone_incomplete"}
        assert ho.form_errors(self.good(hw_extra_zone_circuit_entity_id="select.bath")) == {
            "base": "hw_extra_zone_incomplete"}
        assert ho.form_errors(self.good(
            hw_extra_zone_heating_entity_id="sensor.bath",
            hw_extra_zone_circuit_entity_id="select.bath")) == {}

    @pytest.mark.parametrize("key, value", [
        ("hw_early_window_min", 91), ("hw_skip_window_min", -5), ("hw_heavy_first_burn_min", 14),
        ("hw_flow_setting_c", 81), ("hw_full_cycle_interval_days", 0), ("hw_buffer_lockout_min", 2),
        ("hw_timed_run_min", 76), ("hw_gas_kwh_per_m3", 8.9), ("hw_price_p_per_kwh", 0.5),
        ("hw_stop_mode", "wild"), ("hw_away_runs", "never"), ("hw_full_cycle_weekday", "someday"),
        ("hw_full_cycle_anchor", 4), ("hw_early_window_min", "soon"),
    ])
    def test_a_value_out_of_its_range(self, key, value):
        assert ho.form_errors(self.good(**{key: value})) == {key: "hw_out_of_range"}

    def test_the_edges_are_inside(self):
        for spec in ho.NUMBER_SPECS:
            assert ho.form_errors(self.good(**{spec.key: spec.minimum})) == {}
            assert ho.form_errors(self.good(**{spec.key: spec.maximum})) == {}


class TestStoredOptions:
    def flat(self, **extra):
        return {**ENTITIES, "hw_anchor_1": "07:00:00", "hw_anchor_2": "14:00:00",
                "hw_anchor_3": "21:00:00", "hw_full_cycle_anchor": 1.0,
                "hw_full_cycle_interval_days": 7.0, "hw_buffer_lockout_min": 30.0,
                "hw_presence_entity_id": "", "hw_outdoor_entity_id": None, **extra}

    def test_the_form_becomes_options(self):
        options = ho.options_from_form(self.flat())
        assert options["hw_anchor_1"] == "07:00" and options["hw_anchor_3"] == "21:00"
        assert options["hw_full_cycle_anchor"] == 1 and isinstance(options["hw_full_cycle_anchor"], int)
        assert options["hw_full_cycle_interval_days"] == 7
        assert isinstance(options["hw_full_cycle_interval_days"], int)
        assert options["hw_buffer_lockout_min"] == 30.0
        assert "hw_presence_entity_id" not in options and "hw_outdoor_entity_id" not in options

    def test_the_extra_zone_is_folded_and_unfolded(self):
        options = ho.options_from_form(self.flat(
            hw_extra_zone_heating_entity_id="sensor.bath_heating",
            hw_extra_zone_circuit_entity_id="select.bath_circuit"))
        assert options["hw_extra_zones"] == [
            {"heating_entity_id": "sensor.bath_heating", "circuit_entity_id": "select.bath_circuit"}]
        assert "hw_extra_zone_heating_entity_id" not in options
        assert ho.extra_zone_fields(options) == {
            "hw_extra_zone_heating_entity_id": "sensor.bath_heating",
            "hw_extra_zone_circuit_entity_id": "select.bath_circuit"}
        shown = ho.form_values(options, {})
        assert "hw_extra_zones" not in shown
        assert shown["hw_extra_zone_circuit_entity_id"] == "select.bath_circuit"

    def test_a_second_zone_set_by_hand_is_kept(self):
        saved = {"hw_extra_zones": [
            {"heating_entity_id": "sensor.a", "circuit_entity_id": "select.a"},
            {"heating_entity_id": "sensor.b", "circuit_entity_id": "select.b"}]}
        options = ho.options_from_form(self.flat(
            hw_extra_zone_heating_entity_id="sensor.a2",
            hw_extra_zone_circuit_entity_id="select.a2"), saved)
        assert [z["heating_entity_id"] for z in options["hw_extra_zones"]] == ["sensor.a2", "sensor.b"]
        cleared = ho.options_from_form(self.flat(), saved)
        assert [z["heating_entity_id"] for z in cleared["hw_extra_zones"]] == ["sensor.b"]

    def test_malformed_extra_zones_are_skipped(self):
        assert ho.extra_zones({"hw_extra_zones": "sensor.a"}) == []
        assert ho.extra_zones({"hw_extra_zones": [None, {"heating_entity_id": "sensor.a"}, 3]}) == []

    def test_what_was_just_entered_is_shown_again(self):
        saved = {**ENTITIES, "hw_presence_entity_id": "binary_sensor.home", "hw_buffer": True}
        entered = {**ENTITIES, "hw_presence_entity_id": "", "hw_buffer": False}
        shown = ho.form_values(saved, entered)
        # An optional entity left empty stays empty; the rest is what was typed.
        assert "hw_presence_entity_id" not in shown and shown["hw_buffer"] is False
        assert ho.form_values(saved, {})["hw_presence_entity_id"] == "binary_sensor.home"

    def test_the_entities_in_use(self):
        options = {**ENTITIES, "hw_gas_meter_entity_id": "input_number.gas", "hw_extra_zones": [
            {"heating_entity_id": "sensor.a", "circuit_entity_id": "select.a"}], "hw_buffer": True}
        assert ho.entity_ids(options) == {
            **ENTITIES, "hw_gas_meter_entity_id": "input_number.gas",
            "hw_extra_zone_1_heating_entity_id": "sensor.a",
            "hw_extra_zone_1_circuit_entity_id": "select.a"}

    def test_replacing_an_entity(self):
        options = {**ENTITIES, "hw_presence_entity_id": "binary_sensor.home", "hw_extra_zones": [
            {"heating_entity_id": "sensor.a", "circuit_entity_id": "select.a"}]}
        assert ho.replace_entity(options, "hw_flow_entity_id", "sensor.flow2")[
            "hw_flow_entity_id"] == "sensor.flow2"
        assert "hw_presence_entity_id" not in ho.replace_entity(options, "hw_presence_entity_id", None)
        swapped = ho.replace_entity(options, "hw_extra_zone_1_circuit_entity_id", "select.z")
        assert swapped["hw_extra_zones"][0]["circuit_entity_id"] == "select.z"
        gone = ho.replace_entity(options, "hw_extra_zone_1_heating_entity_id", None)
        assert "hw_extra_zones" not in gone
        # The original is not touched.
        assert options["hw_extra_zones"][0]["heating_entity_id"] == "sensor.a"


# ---------------------------------------------------------------------------
# The forms
# ---------------------------------------------------------------------------

def _keys(schema):
    return {m.schema: m for m in schema.schema}


def _flatten_sections(schema):
    """{section: {field: marker}} of an options schema."""
    return {m.schema: _keys(v.schema) for m, v in schema.schema.items()}


@e2e
class TestConfigFlow:
    @pytest.fixture
    def flows(self, monkeypatch):
        return load_flow_modules(monkeypatch)

    def flow(self, flows, *, entries=()):
        _, config_flow = flows
        flow = config_flow.RoomstatConfigFlow()
        flow.current_entries = list(entries)
        return flow

    def test_the_first_step_is_a_menu(self, flows):
        result = _run(self.flow(flows).async_step_user())
        assert result["type"] == "menu" and result["menu_options"] == ["room", "hot_water"]

    def test_a_room_is_set_up_as_before(self, flows):
        flow = self.flow(flows)
        form = _run(flow.async_step_room())
        assert form["type"] == "form" and form["step_id"] == "room"
        assert set(_keys(form["data_schema"])) == {
            "source_entity_id", "external_temperature_entity_id", "name"}
        result = _run(flow.async_step_room({
            "source_entity_id": "climate.trv", "external_temperature_entity_id": "sensor.room",
            "name": " Study "}))
        assert result["type"] == "create_entry" and result["title"] == "Study"
        assert result["data"] == {
            "source_entity_id": "climate.trv", "name": "Study",
            "external_temperature_entity_id": "sensor.room"}
        assert flow.unique_id == "climate.trv"        # a room has no kind

    def test_a_room_already_set_up_is_refused(self, flows):
        flow = self.flow(flows)
        flow.configured_unique_ids = ["climate.trv"]
        with pytest.raises(AbortFlow) as err:
            _run(flow.async_step_room({
                "source_entity_id": "climate.trv", "external_temperature_entity_id": "sensor.room"}))
        assert err.value.reason == "already_configured"

    def test_hot_water_asks_for_its_entities(self, flows):
        form = _run(self.flow(flows).async_step_hot_water())
        assert form["type"] == "form" and form["step_id"] == "hot_water" and form["errors"] == {}
        keys = _keys(form["data_schema"])
        required = {k for k, m in keys.items() if type(m).__name__ == "Required"}
        assert required == set(ENTITIES)
        assert set(keys) - required == {
            "hw_presence_entity_id", "hw_arrival_entity_id", "hw_close_entity_id",
            "hw_outdoor_entity_id", "hw_gas_meter_entity_id"}

    def test_hot_water_is_created_with_the_defaults(self, flows):
        flow = self.flow(flows)
        result = _run(flow.async_step_hot_water({
            **ENTITIES, "hw_gas_meter_entity_id": "input_number.gas_meter"}))
        assert result["type"] == "create_entry" and result["title"] == "Hot water"
        assert result["data"] == {"kind": "hot_water"}
        assert flow.unique_id == "hot_water"
        assert result["data"].get("source_entity_id") is None
        options = result["options"]
        assert {k: options[k] for k in ENTITIES} == ENTITIES
        assert options["hw_gas_meter_entity_id"] == "input_number.gas_meter"
        assert {k: v for k, v in options.items() if k not in ho.ENTITY_KEYS} == ho.default_options()

    def test_there_is_one_hot_water_controller(self, flows):
        existing = types.SimpleNamespace(data={"kind": "hot_water"})
        room = types.SimpleNamespace(data={"source_entity_id": "climate.trv"})
        result = _run(self.flow(flows, entries=[room, existing]).async_step_hot_water())
        assert result == {"type": "abort", "reason": "hot_water_exists"}
        # Rooms in the list do not stop it.
        assert _run(self.flow(flows, entries=[room]).async_step_hot_water())["type"] == "form"
        # And the unique ID is the second guard.
        flow = self.flow(flows)
        flow.configured_unique_ids = ["hot_water"]
        with pytest.raises(AbortFlow):
            _run(flow.async_step_hot_water(dict(ENTITIES)))

    def test_a_setup_form_error_shows_what_was_entered(self, flows):
        flow = self.flow(flows)
        entered = {**ENTITIES, "hw_return_entity_id": ENTITIES["hw_flow_entity_id"],
                   "hw_outdoor_entity_id": "sensor.outside"}
        result = _run(flow.async_step_hot_water(entered))
        assert result["type"] == "form" and result["errors"] == {"base": "hw_flow_return_same"}
        suggested = {m.schema: (m.description or {}).get("suggested_value")
                     for m in result["data_schema"].schema}
        assert suggested["hw_outdoor_entity_id"] == "sensor.outside"
        assert suggested["hw_return_entity_id"] == ENTITIES["hw_flow_entity_id"]

    def test_the_setup_form_suggests_the_boiler_devices_corrected_sensors(self, flows):
        result = _run(self.flow(flows).async_step_hot_water())
        suggested = {m.schema: (m.description or {}).get("suggested_value")
                     for m in result["data_schema"].schema}
        assert suggested["hw_flow_entity_id"] == "sensor.kitchen_boiler_temperature_flow"
        assert suggested["hw_return_entity_id"] == "sensor.kitchen_boiler_temperature_return"
        # Only a suggestion: the stored defaults hold no entity, the user may pick others.
        assert not set(ho.default_options()) & set(ho.ENTITY_KEYS)

    def test_a_missing_entity_is_an_error_on_its_field(self, flows):
        result = _run(self.flow(flows).async_step_hot_water(
            {"hw_water_heater_entity_id": "water_heater.hot_water"}))
        assert result["errors"] == {
            "hw_flow_entity_id": "hw_entity_required", "hw_return_entity_id": "hw_entity_required"}

    def test_the_options_flow_is_the_entrys_kind(self, flows):
        hotwater_flow, config_flow = flows
        hot = types.SimpleNamespace(data={"kind": "hot_water"})
        room = types.SimpleNamespace(data={"source_entity_id": "climate.trv"})
        assert isinstance(config_flow.RoomstatConfigFlow.async_get_options_flow(hot),
                          hotwater_flow.HotWaterOptionsFlow)
        assert isinstance(config_flow.RoomstatConfigFlow.async_get_options_flow(room),
                          config_flow.RoomstatOptionsFlow)

    def test_the_class_version_is_still_the_last_migration_step(self, flows):
        _, config_flow = flows
        assert (config_flow.RoomstatConfigFlow.VERSION, config_flow.RoomstatConfigFlow.MINOR_VERSION) == (1, 3)


@e2e
class TestOptionsFlow:
    @pytest.fixture
    def flows(self, monkeypatch):
        return load_flow_modules(monkeypatch)

    def flow(self, flows, options=None):
        hotwater_flow, _ = flows
        flow = hotwater_flow.HotWaterOptionsFlow()
        flow.config_entry = types.SimpleNamespace(
            data={"kind": "hot_water"}, options={**ENTITIES, **ho.default_options(), **(options or {})})
        return flow

    @staticmethod
    def sectioned(**changes):
        """What the frontend sends: the form's sections, each a dict."""
        base = {**ENTITIES, **ho.default_options()}
        base.update(changes)
        out = {"entities": {}, "schedule": {}, "stopping": {}, "full_cycle": {},
               "buffer": {}, "away": {}, "gas": {}, "fallback": {}}
        place = {
            "schedule": ("hw_anchor_1", "hw_anchor_2", "hw_anchor_3", "hw_early_window_min",
                         "hw_skip_window_min"),
            "stopping": ("hw_stop_mode", "hw_heavy_first_burn_min", "hw_flow_setting_c"),
            "full_cycle": ("hw_full_cycle_weekday", "hw_full_cycle_anchor",
                           "hw_full_cycle_interval_days"),
            "buffer": ("hw_buffer", "hw_buffer_lockout_min"),
            "away": ("hw_away_runs", "hw_arrival_run"),
            "gas": ("hw_gas_kwh_per_m3", "hw_price_p_per_kwh"),
            "fallback": ("hw_timed_run_min",),
        }
        for key, value in base.items():
            home = next((s for s, keys in place.items() if key in keys), "entities")
            out[home][key] = value
        return out

    def test_the_form_has_eight_sections(self, flows):
        form = _run(self.flow(flows).async_step_init())
        assert form["step_id"] == "hot_water" and form["errors"] == {}
        sections = _flatten_sections(form["data_schema"])
        assert list(sections) == [
            "entities", "schedule", "stopping", "full_cycle", "buffer", "away", "gas", "fallback"]
        assert set(sections["schedule"]) == {
            "hw_anchor_1", "hw_anchor_2", "hw_anchor_3", "hw_early_window_min", "hw_skip_window_min"}
        assert set(sections["entities"]) == set(ho.ENTITY_KEYS)

    def test_the_defaults_shown_are_the_saved_options(self, flows):
        flow = self.flow(flows, {"hw_stop_mode": "efficient", "hw_flow_setting_c": 70,
                                 "hw_anchor_2": "13:30"})
        sections = _flatten_sections(_run(flow.async_step_init())["data_schema"])
        assert sections["stopping"]["hw_stop_mode"].default() == "efficient"
        assert sections["stopping"]["hw_flow_setting_c"].default() == 70
        # The time selector reads HH:MM:SS.
        assert sections["schedule"]["hw_anchor_2"].default() == "13:30:00"
        assert sections["schedule"]["hw_anchor_1"].default() == "07:00:00"
        assert sections["buffer"]["hw_buffer_lockout_min"].default() == 30

    def test_every_saved_entity_is_suggested(self, flows):
        flow = self.flow(flows, {"hw_presence_entity_id": "binary_sensor.home", "hw_extra_zones": [
            {"heating_entity_id": "sensor.bath", "circuit_entity_id": "select.bath"}]})
        sections = _flatten_sections(_run(flow.async_step_init())["data_schema"])
        suggested = {k: (m.description or {}).get("suggested_value")
                     for k, m in sections["entities"].items()}
        assert suggested["hw_water_heater_entity_id"] == "water_heater.hot_water"
        assert suggested["hw_presence_entity_id"] == "binary_sensor.home"
        assert suggested["hw_extra_zone_heating_entity_id"] == "sensor.bath"
        assert suggested["hw_extra_zone_circuit_entity_id"] == "select.bath"

    def test_the_options_round_trip(self, flows):
        flow = self.flow(flows, {"hw_presence_entity_id": "binary_sensor.home"})
        before = dict(flow.config_entry.options)
        result = _run(flow.async_step_init(self.sectioned(
            hw_presence_entity_id="binary_sensor.home", hw_anchor_1="07:00:00",
            hw_anchor_2="14:00:00", hw_anchor_3="21:00:00",
            hw_full_cycle_anchor=1.0, hw_full_cycle_interval_days=7.0)))
        assert result["type"] == "create_entry"
        assert result["data"] == before            # the same options, anchors back as HH:MM, whole numbers as ints
        assert type(result["data"]["hw_full_cycle_interval_days"]) is int

    def test_a_changed_setting_is_saved_and_read_by_the_controller(self, flows):
        flow = self.flow(flows)
        result = _run(flow.async_step_init(self.sectioned(
            hw_anchor_1="06:30:00", hw_stop_mode="cut_out", hw_buffer=False,
            hw_buffer_lockout_min=45, hw_full_cycle_weekday="sat", hw_full_cycle_anchor=2)))
        cfg, _ = ho.config_from_options(result["data"])
        assert cfg.anchors[0] == "06:30" and cfg.stop_mode == "cut_out"
        assert cfg.buffer_enabled is False and cfg.buffer_lockout_s == 2700
        assert (cfg.full_cycle_weekday, cfg.full_cycle_anchor) == (5, 1)

    def test_an_optional_entity_left_empty_is_removed(self, flows):
        flow = self.flow(flows, {"hw_presence_entity_id": "binary_sensor.home"})
        result = _run(flow.async_step_init(self.sectioned(hw_presence_entity_id=None)))
        assert "hw_presence_entity_id" not in result["data"]

    def test_the_extra_zone_is_saved_as_a_list(self, flows):
        flow = self.flow(flows)
        result = _run(flow.async_step_init(self.sectioned(
            hw_extra_zone_heating_entity_id="sensor.bath",
            hw_extra_zone_circuit_entity_id="select.bath")))
        assert result["data"]["hw_extra_zones"] == [
            {"heating_entity_id": "sensor.bath", "circuit_entity_id": "select.bath"}]

    @pytest.mark.parametrize("changes, errors", [
        ({"hw_flow_entity_id": "sensor.boiler_return"}, {"base": "hw_flow_return_same"}),
        ({"hw_anchor_2": "09:00:00"}, {"base": "hw_anchors_too_close"}),
        ({"hw_anchor_3": "25:00:00"}, {"hw_anchor_3": "hw_anchor_invalid"}),
        ({"hw_extra_zone_heating_entity_id": "sensor.bath"}, {"base": "hw_extra_zone_incomplete"}),
        ({"hw_flow_setting_c": 99}, {"hw_flow_setting_c": "hw_out_of_range"}),
        ({"hw_water_heater_entity_id": ""}, {"hw_water_heater_entity_id": "hw_entity_required"}),
    ])
    def test_each_error_shows_the_form_again_with_what_was_entered(self, flows, changes, errors):
        flow = self.flow(flows, {"hw_presence_entity_id": "binary_sensor.home"})
        result = _run(flow.async_step_init(self.sectioned(hw_presence_entity_id=None, **changes)))
        assert result["type"] == "form" and result["errors"] == errors
        sections = _flatten_sections(result["data_schema"])
        suggested = {k: (m.description or {}).get("suggested_value")
                     for k, m in sections["entities"].items()}
        assert suggested["hw_presence_entity_id"] is None        # emptied, not brought back
        # A changed field keeps the value that was typed.
        for key, value in changes.items():
            if key.startswith("hw_anchor") or value in ("", None):
                continue
            home = next(s for s, fields in sections.items() if key in fields)
            marker = sections[home][key]
            shown = (marker.description or {}).get("suggested_value")
            if shown is None:
                shown = marker.default()
            assert shown == value, key

    def test_every_field_has_a_label_and_a_help_text(self, flows):
        hotwater_flow, _ = flows
        step = STRINGS["options"]["step"]["hot_water"]
        sections = _flatten_sections(self.flow(flows).hw_options_schema({}))
        assert set(step["sections"]) == set(sections)
        for name, fields in sections.items():
            texts = step["sections"][name]
            assert texts["name"] and texts["description"], name
            assert set(texts["data"]) == set(fields) == set(texts["data_description"]), name
            for key in fields:
                assert texts["data"][key].strip() and texts["data_description"][key].strip(), key
        setup = STRINGS["config"]["step"]["hot_water"]
        setup_fields = set(_keys(self.flow(flows).hw_setup_schema({}).__class__ and
                                 self.flow(flows).hw_setup_schema({})))
        assert set(setup["data"]) == set(setup["data_description"]) == setup_fields

    def test_the_error_keys_are_in_the_strings(self):
        for scope in ("config", "options"):
            for key in ("hw_entity_required", "hw_flow_return_same", "hw_anchors_too_close",
                        "hw_anchor_invalid", "hw_extra_zone_incomplete", "hw_out_of_range"):
                assert STRINGS[scope]["error"][key].strip(), (scope, key)
        assert STRINGS["config"]["abort"]["hot_water_exists"]

    def test_the_choices_are_translated(self, flows):
        sections = _flatten_sections(self.flow(flows).hw_options_schema({}))
        translated = STRINGS["selector"]
        for section, field, key, options in (
                ("stopping", "hw_stop_mode", "hw_stop_mode", ho.STOP_MODES),
                ("full_cycle", "hw_full_cycle_weekday", "hw_weekday", ho.WEEKDAYS),
                ("away", "hw_away_runs", "hw_away_runs", ho.AWAY_RUNS)):
            selector = _selector_of(self.flow(flows).hw_options_schema({}), section, field)
            assert selector.config.translation_key == key
            assert list(selector.config.options) == list(options)
            assert set(translated[key]["options"]) == set(options)
        del sections

    def test_the_menu_texts(self):
        user = STRINGS["config"]["step"]["user"]
        assert set(user["menu_options"]) == {"room", "hot_water"}
        assert STRINGS["config"]["step"]["room"]["data"]["source_entity_id"]


def _selector_of(schema, section, field):
    for marker, value in schema.schema.items():
        if marker.schema == section:
            for key, selector in value.schema.schema.items():
                if key.schema == field:
                    return selector
    raise AssertionError(field)


# ---------------------------------------------------------------------------
# The entry kind and its migration
# ---------------------------------------------------------------------------

@e2e
class TestEntryKind:
    def test_the_constants(self):
        assert (ho.CONF_KIND, ho.KIND_HOT_WATER, ho.HW_UNIQUE_ID) == ("kind", "hot_water", "hot_water")
        from tests.test_migration import _integration

        const = __import__("sys").modules["roomstat_e2e.const"]
        assert const.CONF_KIND == "kind" and const.KIND_HOT_WATER == "hot_water"
        assert const.HW_DATA_KEY and const.KIND_ROOM == "room"
        del _integration

    def test_a_hot_water_entry_is_left_alone(self, caplog):
        from tests.test_migration import _entry, _hass, _integration

        mod = _integration()
        hass = _hass()
        entry = _entry(1, {"hw_buffer": True, "dosed_topups": True}, data={"kind": "hot_water"},
                       entry_id="hw", title="Hot water")
        with caplog.at_level(logging.INFO, logger="roomstat_e2e.integration"):
            assert _run(mod.async_migrate_entry(hass, entry)) is True
        assert hass.config_entries.updates == []
        assert entry.minor_version == 1 and entry.options == {"hw_buffer": True, "dosed_topups": True}
        assert not caplog.records

    def test_a_room_migrates_with_a_hot_water_entry_beside_it(self):
        from tests.test_migration import _V2, _entry, _hass, _integration

        mod = _integration()
        hass = _hass()
        hot = _entry(3, ho.default_options(), data={"kind": "hot_water"}, entry_id="hw")
        room = _entry(2, _V2)
        assert _run(mod.async_migrate_entry(hass, room)) is True
        assert _run(mod.async_migrate_entry(hass, hot)) is True
        assert room.minor_version == 3 and "dosed_topups" not in room.options
        assert hot.options == ho.default_options()
        assert len(hass.config_entries.updates) == 1       # only the room's

    def test_a_room_entry_has_no_kind_and_is_not_hot_water(self):
        from tests.test_migration import _entry, _integration

        mod = _integration()
        assert mod._is_hot_water(_entry(3, {}, data={"kind": "hot_water"})) is True
        assert mod._is_hot_water(_entry(3, {}, data={"source_entity_id": "climate.trv"})) is False
        assert mod._is_hot_water(_entry(3, {})) is False

    def test_the_platforms(self):
        from tests.test_migration import _integration

        mod = _integration()
        assert [str(p) for p in mod.HOT_WATER_PLATFORMS] == [
            "binary_sensor", "button", "sensor", "water_heater"]
        assert "water_heater" not in [str(p) for p in mod.PLATFORMS]

    def test_the_manifest_lists_the_platform(self):
        manifest = json.loads((_ROOT / "manifest.json").read_text(encoding="utf-8"))
        assert "water_heater" in manifest["platforms"]


# ---------------------------------------------------------------------------
# The services
# ---------------------------------------------------------------------------

class _Services:
    def __init__(self):
        self.handlers: dict = {}

    def has_service(self, domain, name):
        return (domain, name) in self.handlers

    def async_register(self, domain, name, handler, schema=None):
        self.handlers[(domain, name)] = (handler, schema)


class _FakeManager:
    def __init__(self):
        self.runs: list = []
        self.readings: list = []
        self.refuse: str | None = None
        self.reject: str | None = None
        self.stops = 0
        self.refuse_stop: str | None = None

    async def async_request_run(self, full_cycle):
        self.runs.append(full_cycle)
        return (self.refuse is None), (self.refuse or "started")

    async def async_add_gas_reading(self, m3, ts, force):
        self.readings.append((m3, ts, force))
        return (self.reject is None), (self.reject or "recorded")

    async def async_stop_run(self):
        self.stops += 1
        return (self.refuse_stop is None), (self.refuse_stop or "stopped")


@e2e
class TestServices:
    @pytest.fixture
    def env(self):
        from tests.test_migration import _integration

        _integration()
        import sys

        module = sys.modules["roomstat_e2e.hotwater_services"]
        hass = types.SimpleNamespace(services=_Services(), data={})
        module.async_register_services(hass)
        return module, hass

    @staticmethod
    def call(env, name, data):
        import sys

        module, hass = env
        handler, schema = hass.services.handlers[("roomstat", name)]
        service_call = sys.modules["homeassistant.core"].ServiceCall(
            hass, "roomstat", name, schema(data))
        return _run(handler(service_call))

    def test_both_services_are_registered_once(self, env):
        module, hass = env
        assert set(hass.services.handlers) == {
            ("roomstat", "hot_water_run"), ("roomstat", "hot_water_stop"),
            ("roomstat", "add_gas_meter_reading")}
        before = dict(hass.services.handlers)
        module.async_register_services(hass)
        assert hass.services.handlers == before

    def test_the_run_service(self, env):
        manager = _FakeManager()
        env[1].data["roomstat_hot_water"] = manager
        self.call(env, "hot_water_run", {})
        self.call(env, "hot_water_run", {"full_cycle": True})
        assert manager.runs == [False, True]

    def test_a_refused_run_says_why(self, env):
        from homeassistant.exceptions import ServiceValidationError

        manager = _FakeManager()
        manager.refuse = "hot water is switched off"
        env[1].data["roomstat_hot_water"] = manager
        with pytest.raises(ServiceValidationError) as err:
            self.call(env, "hot_water_run", {})
        assert err.value.translation_key == "hw_run_refused"
        assert "hot water is switched off" in str(err.value)

    def test_the_stop_service(self, env):
        manager = _FakeManager()
        env[1].data["roomstat_hot_water"] = manager
        self.call(env, "hot_water_stop", {})
        assert manager.stops == 1

    def test_a_refused_stop_says_why(self, env):
        from homeassistant.exceptions import ServiceValidationError

        manager = _FakeManager()
        manager.refuse_stop = "no hot water run of Roomstat's is on"
        env[1].data["roomstat_hot_water"] = manager
        with pytest.raises(ServiceValidationError) as err:
            self.call(env, "hot_water_stop", {})
        assert err.value.translation_key == "hw_stop_refused"
        assert str(err.value) == "Hot water not stopped: no hot water run of Roomstat's is on"

    def test_the_stop_service_takes_no_fields(self, env):
        manager = _FakeManager()
        env[1].data["roomstat_hot_water"] = manager
        with pytest.raises(Exception):  # noqa: B017 - voluptuous' own Invalid
            self.call(env, "hot_water_stop", {"full_cycle": True})
        assert manager.stops == 0

    def test_no_hot_water_entry(self, env):
        from homeassistant.exceptions import ServiceValidationError

        for name, data in (("hot_water_run", {}), ("hot_water_stop", {}),
                           ("add_gas_meter_reading", {"reading": 3500.0})):
            with pytest.raises(ServiceValidationError) as err:
                self.call(env, name, data)
            assert err.value.translation_key == "hw_not_set_up"

    def test_a_reading(self, env):
        manager = _FakeManager()
        env[1].data["roomstat_hot_water"] = manager
        self.call(env, "add_gas_meter_reading", {"reading": "3568.35"})
        at = dt.datetime(2026, 12, 5, 8, 30, tzinfo=dt.UTC)
        self.call(env, "add_gas_meter_reading", {"reading": 3570, "at": at, "force": True})
        assert manager.readings == [(3568.35, None, False), (3570.0, at.timestamp(), True)]

    def test_what_the_meter_rejects(self, env):
        from homeassistant.exceptions import ServiceValidationError

        manager = _FakeManager()
        manager.reject = "the reading is 40 m3 above the last one"
        env[1].data["roomstat_hot_water"] = manager
        with pytest.raises(ServiceValidationError) as err:
            self.call(env, "add_gas_meter_reading", {"reading": 3600})
        assert err.value.translation_key == "hw_reading_rejected"
        assert "40 m3" in str(err.value)

    @pytest.mark.parametrize("data", [{}, {"reading": 0}, {"reading": -3}, {"reading": "x"},
                                      {"reading": 3500, "extra": 1}])
    def test_a_bad_reading_never_reaches_the_manager(self, env, data):
        manager = _FakeManager()
        env[1].data["roomstat_hot_water"] = manager
        with pytest.raises(Exception):  # noqa: B017 - voluptuous' own Invalid
            self.call(env, "add_gas_meter_reading", data)
        assert manager.readings == []

    def test_the_services_are_documented(self):
        import re

        text = (_ROOT / "services.yaml").read_text(encoding="utf-8")
        assert re.search(r"^hot_water_run:", text, re.M) and re.search(r"^add_gas_meter_reading:", text, re.M)
        assert re.search(r"^hot_water_stop:$", text, re.M)          # no fields
        for field in ("full_cycle", "reading", "at", "force"):
            assert f"    {field}:" in text
        for name, fields in (("hot_water_run", {"full_cycle"}),
                             ("add_gas_meter_reading", {"reading", "at", "force"})):
            service = STRINGS["services"][name]
            assert service["name"] and service["description"]
            assert set(service["fields"]) == fields
            assert all(f["name"] and f["description"] for f in service["fields"].values())
        stop = STRINGS["services"]["hot_water_stop"]
        assert stop["name"] and stop["description"] and "fields" not in stop
        for key in ("hw_not_set_up", "hw_run_refused", "hw_stop_refused", "hw_reading_rejected"):
            assert STRINGS["exceptions"][key]["message"]
