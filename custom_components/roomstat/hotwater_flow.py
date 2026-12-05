"""Setup and options forms of the hot water entry.

The hot water controller is one config entry beside the rooms (see
hotwater_options.py).  Setting it up asks only for its entities; every other
setting starts at its default and is changed in the options (gear icon).  The
checks and the conversions between the form and the stored options are in
hotwater_options.py (HA-free, tested on their own); this module only builds
the forms.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .hotwater_options import (
    AWAY_RUNS,
    CONF_HW_ARRIVAL,
    CONF_HW_ARRIVAL_RUN,
    CONF_HW_AWAY_RUNS,
    CONF_HW_BUFFER,
    CONF_HW_BUFFER_LOCKOUT,
    CONF_HW_CLOSE,
    CONF_HW_EARLY_WINDOW,
    CONF_HW_EXTRA_CIRCUIT,
    CONF_HW_EXTRA_HEATING,
    CONF_HW_FLOW,
    CONF_HW_FLOW_SETTING,
    CONF_HW_FULL_CYCLE_ANCHOR,
    CONF_HW_FULL_CYCLE_INTERVAL,
    CONF_HW_FULL_CYCLE_WEEKDAY,
    CONF_HW_GAS_KWH_PER_M3,
    CONF_HW_GAS_METER,
    CONF_HW_HEAVY_FIRST_BURN,
    CONF_HW_OUTDOOR,
    CONF_HW_PRESENCE,
    CONF_HW_PRICE,
    CONF_HW_RETURN,
    CONF_HW_SKIP_WINDOW,
    CONF_HW_STOP_MODE,
    CONF_HW_TIMED_RUN,
    CONF_HW_WATER_HEATER,
    NUMBER_SPEC_BY_KEY,
    OPTIONAL_ENTITY_KEYS,
    STOP_MODES,
    WEEKDAYS,
    default_options,
    form_errors,
    form_values,
    normalize_anchor,
    options_from_form,
)

ANCHOR_FIELDS = ("hw_anchor_1", "hw_anchor_2", "hw_anchor_3")


def _time_default(value: Any, fallback: str) -> str:
    """HH:MM:SS for the time selector from a stored or entered anchor."""
    try:
        return f"{normalize_anchor(value)}:00"
    except ValueError:
        return f"{fallback}:00"


def _entity(domain: str | list[str], **config: Any) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain, **config))


def _number(key: str, values: dict[str, Any], *, step: float | None = None) -> Any:
    """A required number field: its range, step and unit from the spec, the
    value from the form or the default."""
    spec = NUMBER_SPEC_BY_KEY[key]
    return vol.Required(key, default=values.get(key, spec.default)), selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=spec.minimum, max=spec.maximum, step=step or spec.step,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement=spec.unit,
        )
    )


def _select(options: list[str], translation_key: str) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options, mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key=translation_key,
        )
    )


def entity_fields(*, with_extra_zone: bool = True) -> dict:
    """The entity fields: three required, the rest optional (an optional one
    left empty is removed)."""
    fields: dict = {
        vol.Required(CONF_HW_WATER_HEATER): _entity("water_heater"),
        vol.Required(CONF_HW_FLOW): _entity("sensor", device_class="temperature"),
        vol.Required(CONF_HW_RETURN): _entity("sensor", device_class="temperature"),
        vol.Optional(CONF_HW_PRESENCE): _entity(["binary_sensor", "input_boolean"]),
        vol.Optional(CONF_HW_ARRIVAL): _entity("sensor"),
        vol.Optional(CONF_HW_CLOSE): _entity("binary_sensor"),
        vol.Optional(CONF_HW_OUTDOOR): _entity("sensor", device_class="temperature"),
        vol.Optional(CONF_HW_GAS_METER): _entity(["input_number", "sensor"]),
    }
    if with_extra_zone:
        fields[vol.Optional(CONF_HW_EXTRA_HEATING)] = _entity("sensor")
        fields[vol.Optional(CONF_HW_EXTRA_CIRCUIT)] = _entity(["select", "input_select"])
    return fields


def flatten(user_input: dict[str, Any]) -> dict[str, Any]:
    """The form's sections as one flat dict (the stored options are flat)."""
    flat: dict[str, Any] = {}
    for key, value in user_input.items():
        if isinstance(value, dict):
            flat.update(value)
        else:
            flat[key] = value
    return flat


class HotWaterFormMixin:
    """The forms, for the config flow (setup) and the options flow."""

    def hw_setup_schema(self, values: dict[str, Any]):
        """The setup form: the entities, with ``values`` suggested."""
        schema = vol.Schema(entity_fields(with_extra_zone=False))
        suggested = {k: v for k, v in values.items() if k in OPTIONAL_ENTITY_KEYS or k in (
            CONF_HW_WATER_HEATER, CONF_HW_FLOW, CONF_HW_RETURN)}
        return self.add_suggested_values_to_schema(schema, suggested)

    def hw_options_schema(self, values: dict[str, Any]):
        """The options form: eight sections, ``values`` as the defaults and
        the suggested entities."""
        entities = vol.Schema(entity_fields())
        entities = self.add_suggested_values_to_schema(
            entities, {k: v for k, v in values.items() if k in (
                CONF_HW_WATER_HEATER, CONF_HW_FLOW, CONF_HW_RETURN, *OPTIONAL_ENTITY_KEYS)}
        )
        defaults = default_options()
        # The time selector gives HH:MM:SS; the stored anchors are HH:MM.
        time_fields: dict = {
            vol.Required(key, default=_time_default(values.get(key), defaults[key])): selector.TimeSelector()
            for key in ANCHOR_FIELDS
        }
        schedule = {**time_fields, **dict([_number(CONF_HW_EARLY_WINDOW, values),
                                           _number(CONF_HW_SKIP_WINDOW, values)])}
        stopping = {
            vol.Required(CONF_HW_STOP_MODE, default=values.get(CONF_HW_STOP_MODE, defaults[CONF_HW_STOP_MODE])):
                _select(list(STOP_MODES), "hw_stop_mode"),
            **dict([_number(CONF_HW_HEAVY_FIRST_BURN, values), _number(CONF_HW_FLOW_SETTING, values)]),
        }
        full_cycle = {
            vol.Required(
                CONF_HW_FULL_CYCLE_WEEKDAY,
                default=values.get(CONF_HW_FULL_CYCLE_WEEKDAY, defaults[CONF_HW_FULL_CYCLE_WEEKDAY]),
            ): _select(list(WEEKDAYS), "hw_weekday"),
            vol.Required(
                CONF_HW_FULL_CYCLE_ANCHOR,
                default=values.get(CONF_HW_FULL_CYCLE_ANCHOR, defaults[CONF_HW_FULL_CYCLE_ANCHOR]),
            ): selector.NumberSelector(selector.NumberSelectorConfig(
                min=1, max=3, step=1, mode=selector.NumberSelectorMode.BOX)),
            **dict([_number(CONF_HW_FULL_CYCLE_INTERVAL, values)]),
        }
        buffer = {
            vol.Required(CONF_HW_BUFFER, default=values.get(CONF_HW_BUFFER, defaults[CONF_HW_BUFFER])):
                selector.BooleanSelector(),
            **dict([_number(CONF_HW_BUFFER_LOCKOUT, values)]),
        }
        away = {
            vol.Required(CONF_HW_AWAY_RUNS, default=values.get(CONF_HW_AWAY_RUNS, defaults[CONF_HW_AWAY_RUNS])):
                _select(list(AWAY_RUNS), "hw_away_runs"),
            vol.Required(
                CONF_HW_ARRIVAL_RUN, default=values.get(CONF_HW_ARRIVAL_RUN, defaults[CONF_HW_ARRIVAL_RUN])
            ): selector.BooleanSelector(),
        }
        gas = dict([_number(CONF_HW_GAS_KWH_PER_M3, values), _number(CONF_HW_PRICE, values, step=0.01)])
        fallback = dict([_number(CONF_HW_TIMED_RUN, values)])
        return vol.Schema({
            vol.Required("entities"): section(entities, {"collapsed": False}),
            vol.Required("schedule"): section(vol.Schema(schedule), {"collapsed": True}),
            vol.Required("stopping"): section(vol.Schema(stopping), {"collapsed": True}),
            vol.Required("full_cycle"): section(vol.Schema(full_cycle), {"collapsed": True}),
            vol.Required("buffer"): section(vol.Schema(buffer), {"collapsed": True}),
            vol.Required("away"): section(vol.Schema(away), {"collapsed": True}),
            vol.Required("gas"): section(vol.Schema(gas), {"collapsed": True}),
            vol.Required("fallback"): section(vol.Schema(fallback), {"collapsed": True}),
        })


class HotWaterOptionsFlow(HotWaterFormMixin, config_entries.OptionsFlow):
    """The hot water entry's options (gear icon)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        return await self.async_step_hot_water(user_input)

    async def async_step_hot_water(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        entered: dict[str, Any] = {}
        if user_input is not None:
            flat = flatten(user_input)
            errors = form_errors(flat)
            if errors:
                entered = flat
            else:
                # Options not on the form (the extra zones beyond the first)
                # are kept; a field left empty is removed.
                saved = options_from_form(flat, self.config_entry.options)
                return self.async_create_entry(title="", data=saved)
        values = form_values(self.config_entry.options, entered)
        return self.async_show_form(
            step_id="hot_water", data_schema=self.hw_options_schema(values), errors=errors,
        )
