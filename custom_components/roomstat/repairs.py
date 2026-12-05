"""Repairs for configured entities that were deleted, renamed or disabled,
and for a room sensor that stays unavailable.

A room set up with an entity that no longer exists would otherwise just wait
("waiting_for_sensors"), or silently lose a feature (window, presence,
schedule, summer, fallback), with nothing in the UI to say why.  The
coordinator calls ``async_check_entities`` every update; an entity that has
been a problem for ``ENTITY_MISSING_REPORT_S`` since HA started is reported
as a repair under Settings → Repairs.  Its fix flow picks the entity to use
instead (or, for an optional setting, none) and reloads the room.

A room sensor without a usable reading for ``ROOM_SENSOR_UNAVAILABLE_REPORT_S``
is reported as well (no fix flow: the sensor itself needs looking at).  The
room is not regulated meanwhile; the radiator keeps its last setpoint.

Every repair disappears by itself once the entity is back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import selector

from . import hotwater_options as hw_options
from .climate_controllers import (
    MissingEntityWatch,
    entity_problem,
    plausible_c,
    replace_entity_setting,
)
from .const import (
    CONF_EXTERNAL_TEMPERATURE_ENTITY_ID,
    CONF_FALLBACK_ENTITY_ID,
    CONF_HEATING_POWER_ENTITY_ID,
    CONF_PREHEAT_ARRIVAL_ENTITY_ID,
    CONF_PREHEAT_CLOSE_ENTITY_ID,
    CONF_PREHEAT_MODE,
    CONF_PREHEAT_NEARBY_ENTITY_ID,
    CONF_PRESENCE_SENSOR_ID,
    CONF_SCHEDULE_ENTITY_ID,
    CONF_SOURCE_ENTITY_ID,
    CONF_SUMMER_MODE_ENTITY_ID,
    CONF_WINDOW_SENSOR_ID,
    DOMAIN,
)

# The hot water entry's repairs (WP10): one per problem, none per entity role
# beyond the entity-gone ones (``hw_entity_<key>``).
HW_PROBLEM_ISSUES = (
    "hw_sensors_stale", "hw_commands_failing", "hw_no_reheat",
    "hw_full_cycle_overdue", "hw_stalled", "hw_meter_rejected",
    "hw_statistics_failing", "hw_overlay_sensor", "hw_no_flame",
)
# The extra zones the entity-gone repairs can name (the form offers one; the
# options may hold more).
MAX_EXTRA_ZONES = 4


# What the options flow accepts for each hot water entity setting (the fix
# flow offers the same).  Required: the water heater and the two pipe sensors.
HW_ROLES: dict[str, EntityRole] = {}


def hw_entity_issue_id(entry_id: str, key: str) -> str:
    return f"{entry_id}_hw_entity_{key}"


def hw_entity_keys() -> list[str]:
    """Every key an entity-gone repair of the hot water entry can carry."""
    keys = list(hw_options.ENTITY_KEYS)
    for index in range(1, MAX_EXTRA_ZONES + 1):
        keys.append(f"hw_extra_zone_{index}_heating_entity_id")
        keys.append(f"hw_extra_zone_{index}_circuit_entity_id")
    return keys


def async_delete_hot_water_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Remove every repair of the hot water entry (it was removed)."""
    for key in HW_PROBLEM_ISSUES:
        ir.async_delete_issue(hass, DOMAIN, f"{entry_id}_{key}")
    for key in hw_entity_keys():
        ir.async_delete_issue(hass, DOMAIN, hw_entity_issue_id(entry_id, key))


def _hw_role(key: str) -> EntityRole | None:
    """The role of a hot water entity key; the extra zones' keys are
    ``hw_extra_zone_<n>_heating_entity_id`` / ``…_circuit_entity_id``."""
    if key in HW_ROLES:
        return HW_ROLES[key]
    if key.startswith("hw_extra_zone_") and key.endswith("_heating_entity_id"):
        return EntityRole(key, ("sensor",))
    if key.startswith("hw_extra_zone_") and key.endswith("_circuit_entity_id"):
        return EntityRole(key, ("select", "input_select"))
    return None


def async_check_hot_water_entities(
    hass: HomeAssistant, entry: ConfigEntry, watch: MissingEntityWatch, now: float
) -> None:
    """Raise or clear the entity-gone repairs of the hot water entry (a
    deleted, renamed or disabled entity, after ``ENTITY_MISSING_REPORT_S``)."""
    if not hass.is_running:
        return
    registry = er.async_get(hass)
    configured = hw_options.entity_ids(entry.options)
    problems: dict[str, str | None] = {}
    for key, entity_id in configured.items():
        reg_entry = registry.async_get(entity_id)
        problems[key] = entity_problem(
            has_state=hass.states.get(entity_id) is not None,
            registered=reg_entry is not None,
            disabled=reg_entry is not None and reg_entry.disabled_by is not None,
        )
    report = watch.update(now, problems)
    for key in hw_entity_keys():
        iid = hw_entity_issue_id(entry.entry_id, key)
        if key in report:
            role = _hw_role(key)
            ir.async_create_issue(
                hass, DOMAIN, iid, is_fixable=True, is_persistent=False,
                severity=(ir.IssueSeverity.ERROR if role is not None and role.required
                          else ir.IssueSeverity.WARNING),
                translation_key=f"hw_entity_{report[key]}",
                translation_placeholders={"entity_id": configured[key]},
                data={"entry_id": entry.entry_id, "key": key, "kind": hw_options.KIND_HOT_WATER},
            )
        elif problems.get(key) is None:
            ir.async_delete_issue(hass, DOMAIN, iid)


def async_update_hot_water_issues(
    hass: HomeAssistant, entry: ConfigEntry, warnings: list[str], *,
    commands_failing: bool = False, meter_rejected: str | None = None,
    statistics_failing: bool = False, overlay_sensor: str | None = None,
) -> None:
    """Raise or clear the problem repairs from the controller's warnings (each
    clears itself when its warning does).  ``statistics_failing``: the boiler
    statistics raise an error (the controller runs on regardless);
    ``overlay_sensor``: why the zone's overlay sensor cannot say how an overlay
    ends (a heat from outside is then taken as MANUAL)."""
    wanted: dict[str, tuple[ir.IssueSeverity, dict[str, str]]] = {}
    if "sensors_stale" in warnings:
        wanted["hw_sensors_stale"] = (ir.IssueSeverity.WARNING, {})
    if commands_failing or {"runs_failing", "switch_on_failed", "stop_failed",
                            "stop_unconfirmed", "switch_on_unconfirmed",
                            "switch_on_not_taken"} & set(warnings):
        wanted["hw_commands_failing"] = (ir.IssueSeverity.WARNING, {})
    if "no_flame" in warnings:
        # The zone showed the switch-on and the boiler did not fire: the
        # boiler's problem, not the commands' (its own repair and text).
        wanted["hw_no_flame"] = (ir.IssueSeverity.WARNING, {})
    if "no_reheat" in warnings:
        wanted["hw_no_reheat"] = (ir.IssueSeverity.ERROR, {})
    if "full_cycle_overdue" in warnings:
        wanted["hw_full_cycle_overdue"] = (ir.IssueSeverity.WARNING, {})
    if "stalled" in warnings:
        wanted["hw_stalled"] = (ir.IssueSeverity.ERROR, {})
    if meter_rejected is not None:
        wanted["hw_meter_rejected"] = (ir.IssueSeverity.WARNING, {"reason": meter_rejected})
    if statistics_failing:
        wanted["hw_statistics_failing"] = (ir.IssueSeverity.WARNING, {})
    if overlay_sensor is not None:
        wanted["hw_overlay_sensor"] = (ir.IssueSeverity.WARNING, {"problem": overlay_sensor})
    for key in HW_PROBLEM_ISSUES:
        iid = f"{entry.entry_id}_{key}"
        if key in wanted:
            severity, placeholders = wanted[key]
            ir.async_create_issue(
                hass, DOMAIN, iid, is_fixable=False, is_persistent=False, severity=severity,
                translation_key=key, translation_placeholders=placeholders,
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, iid)


def async_clear_hot_water_issues(hass: HomeAssistant, entry_id: str) -> None:
    """The hot water entry is disabled: its repairs go."""
    async_delete_hot_water_issues(hass, entry_id)


@dataclass(frozen=True)
class EntityRole:
    """A setting that names an entity, with what the config flow accepts."""

    key: str
    domains: tuple[str, ...]
    required: bool = False
    in_data: bool = False            # stored in the entry data, not options
    device_class: str | None = None
    watch_unavailable: bool = False  # also report a long run without a value


ROLES: tuple[EntityRole, ...] = (
    EntityRole(CONF_SOURCE_ENTITY_ID, ("climate",), required=True, in_data=True),
    EntityRole(
        CONF_EXTERNAL_TEMPERATURE_ENTITY_ID, ("sensor",), required=True,
        device_class="temperature", watch_unavailable=True,
    ),
    EntityRole(CONF_FALLBACK_ENTITY_ID, ("climate",)),
    EntityRole(CONF_WINDOW_SENSOR_ID, ("binary_sensor",)),
    EntityRole(CONF_PRESENCE_SENSOR_ID, ("binary_sensor", "input_boolean")),
    EntityRole(CONF_SUMMER_MODE_ENTITY_ID, ("input_boolean", "binary_sensor")),
    EntityRole(CONF_SCHEDULE_ENTITY_ID, ("input_select", "select")),
    # Preheat's Home ETA entities: the first expected arrival, someone close
    # to home, someone nearby.
    EntityRole(CONF_PREHEAT_ARRIVAL_ENTITY_ID, ("sensor",), device_class="timestamp"),
    EntityRole(CONF_PREHEAT_CLOSE_ENTITY_ID, ("binary_sensor",)),
    EntityRole(CONF_PREHEAT_NEARBY_ENTITY_ID, ("binary_sensor",)),
    # The zone's heating power (Tado's heating %): the valve look-ahead
    # learns from it, the lost-off check and the out-of-band sensor's
    # evidence read it.  Watched whenever it is set: without it the lost-off
    # check quietly stops, whether the look-ahead is on or not.
    EntityRole(CONF_HEATING_POWER_ENTITY_ID, ("sensor",)),
)
ROLE_BY_KEY = {role.key: role for role in ROLES}
HW_ROLES.update({
    hw_options.CONF_HW_WATER_HEATER: EntityRole(
        hw_options.CONF_HW_WATER_HEATER, ("water_heater",), required=True),
    hw_options.CONF_HW_FLOW: EntityRole(
        hw_options.CONF_HW_FLOW, ("sensor",), required=True, device_class="temperature"),
    hw_options.CONF_HW_RETURN: EntityRole(
        hw_options.CONF_HW_RETURN, ("sensor",), required=True, device_class="temperature"),
    hw_options.CONF_HW_PRESENCE: EntityRole(
        hw_options.CONF_HW_PRESENCE, ("binary_sensor", "input_boolean")),
    hw_options.CONF_HW_ARRIVAL: EntityRole(hw_options.CONF_HW_ARRIVAL, ("sensor",)),
    hw_options.CONF_HW_CLOSE: EntityRole(hw_options.CONF_HW_CLOSE, ("binary_sensor",)),
    hw_options.CONF_HW_OUTDOOR: EntityRole(
        hw_options.CONF_HW_OUTDOOR, ("sensor",), device_class="temperature"),
    hw_options.CONF_HW_GAS_METER: EntityRole(
        hw_options.CONF_HW_GAS_METER, ("input_number", "sensor")),
})
# Read only while preheat is on (shadow): not watched while it is off.
PREHEAT_ROLES = frozenset({
    CONF_PREHEAT_ARRIVAL_ENTITY_ID, CONF_PREHEAT_CLOSE_ENTITY_ID, CONF_PREHEAT_NEARBY_ENTITY_ID,
})


def configured_entities(entry: ConfigEntry) -> dict[str, str]:
    """Setting key -> entity id, for every entity setting in use."""
    out: dict[str, str] = {}
    preheat_off = entry.options.get(CONF_PREHEAT_MODE, "off") == "off"
    for role in ROLES:
        if preheat_off and role.key in PREHEAT_ROLES:
            continue
        if role.in_data:
            entity_id = entry.data.get(role.key)
        else:
            entity_id = entry.options.get(role.key, entry.data.get(role.key))
        if entity_id:
            out[role.key] = entity_id
    return out


def issue_id(entry_id: str, key: str) -> str:
    return f"{entry_id}_{key}"


def async_check_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    watch: MissingEntityWatch,
    now: float,
    unavailable_minutes: int = 15,
) -> None:
    """Raise or clear the repairs for this room's entity settings."""
    if not hass.is_running:
        return
    registry = er.async_get(hass)
    configured = configured_entities(entry)
    problems: dict[str, str | None] = {}
    for key, entity_id in configured.items():
        reg_entry = registry.async_get(entity_id)
        state = hass.states.get(entity_id)
        problems[key] = entity_problem(
            has_state=state is not None,
            registered=reg_entry is not None,
            disabled=reg_entry is not None and reg_entry.disabled_by is not None,
            unavailable=(
                ROLE_BY_KEY[key].watch_unavailable
                and state is not None
                and plausible_c(state.state) is None
            ),
        )
    report = watch.update(now, problems)
    for role in ROLES:
        iid = issue_id(entry.entry_id, role.key)
        if role.key in report:
            problem = report[role.key]
            ir.async_create_issue(
                hass,
                DOMAIN,
                iid,
                # A sensor that stops reporting needs looking at, not replacing.
                is_fixable=problem != "unavailable",
                is_persistent=False,
                severity=(
                    ir.IssueSeverity.ERROR if role.required else ir.IssueSeverity.WARNING
                ),
                translation_key=f"entity_{problem}",
                translation_placeholders={
                    "room": entry.title,
                    "entity_id": configured[role.key],
                    "minutes": str(unavailable_minutes),
                },
                data={"entry_id": entry.entry_id, "key": role.key},
            )
        elif problems.get(role.key) is None:
            # Fine again, or no longer configured.  (A problem still within
            # the delay keeps an existing repair, e.g. across a reload.)
            ir.async_delete_issue(hass, DOMAIN, iid)


def async_delete_entity_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Remove every repair of a room (it was removed or disabled)."""
    for role in ROLES:
        ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id, role.key))


class ReplaceEntityFlow(RepairsFlow):
    """Pick the entity a room should use instead of one that is gone."""

    def __init__(self, entry_id: str, key: str) -> None:
        self._entry_id = entry_id
        self._key = key

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        return await self.async_step_replace()

    async def async_step_replace(self, user_input: dict[str, Any] | None = None):
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        role = ROLE_BY_KEY.get(self._key)
        if entry is None or role is None:
            return self.async_abort(reason="entry_removed")

        if user_input is not None:
            data, options = replace_entity_setting(
                entry.data,
                entry.options,
                role.key,
                user_input.get(role.key) or None,
                in_data=role.in_data,
            )
            # The entry's update listener reloads the room.
            self.hass.config_entries.async_update_entry(entry, data=data, options=options)
            return self.async_create_entry(data={})

        config: dict[str, Any] = {"domain": list(role.domains)}
        if role.device_class:
            config["device_class"] = role.device_class
        field = vol.Required(role.key) if role.required else vol.Optional(role.key)
        return self.async_show_form(
            step_id="replace",
            data_schema=vol.Schema(
                {field: selector.EntitySelector(selector.EntitySelectorConfig(**config))}
            ),
            description_placeholders={
                "room": entry.title,
                "entity_id": configured_entities(entry).get(role.key, ""),
            },
        )


class HotWaterReplaceFlow(RepairsFlow):
    """Pick the entity the hot water controller should use instead of one
    that is gone (an optional one can be left empty to stop using it)."""

    def __init__(self, entry_id: str, key: str) -> None:
        self._entry_id = entry_id
        self._key = key

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        return await self.async_step_replace()

    async def async_step_replace(self, user_input: dict[str, Any] | None = None):
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        role = _hw_role(self._key)
        if entry is None or role is None:
            return self.async_abort(reason="entry_removed")
        if user_input is not None:
            options = hw_options.replace_entity(
                entry.options, self._key, user_input.get(self._key) or None)
            # The entry's update listener reloads the hot water controller.
            self.hass.config_entries.async_update_entry(entry, options=options)
            return self.async_create_entry(data={})
        config: dict[str, Any] = {"domain": list(role.domains)}
        if role.device_class:
            config["device_class"] = role.device_class
        field = vol.Required(self._key) if role.required else vol.Optional(self._key)
        return self.async_show_form(
            step_id="replace",
            data_schema=vol.Schema(
                {field: selector.EntitySelector(selector.EntitySelectorConfig(**config))}
            ),
            description_placeholders={
                "entity_id": hw_options.entity_ids(entry.options).get(self._key, ""),
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for one of Roomstat's entity repairs."""
    data = data or {}
    if data.get("kind") == hw_options.KIND_HOT_WATER:
        return HotWaterReplaceFlow(str(data.get("entry_id", "")), str(data.get("key", "")))
    return ReplaceEntityFlow(str(data.get("entry_id", "")), str(data.get("key", "")))
