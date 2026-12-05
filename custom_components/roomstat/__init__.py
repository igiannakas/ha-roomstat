"""The Roomstat integration."""
from __future__ import annotations

import logging
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .card import async_register_card
from .climate_controllers import (
    DOSING_OPTIONS,
    MissingEntityWatch,
    heating_report,
    migrate_options_v1_to_v2,
    migrate_options_v2_to_v3,
    plausible_c,
    preset_temperature_changes,
    read_trv,
    trv_on_schedule,
)
from .const import (
    CLOUD_TRV_PLATFORMS,
    CONF_EXTERNAL_TEMPERATURE_ENTITY_ID,
    CONF_FALLBACK_ENTITY_ID,
    CONF_HEATING_POWER_ENTITY_ID,
    CONF_KIND,
    DOMAIN,
    KIND_HOT_WATER,
    TADO_DOMAIN,
)
from .hotwater_services import async_register_services
from .parameters import (
    ENTITY_MISSING_REPORT_S,
    REPORT_TS_MAX_AHEAD_S,
    ROOM_SENSOR_UNAVAILABLE_REPORT_S,
    CorrectionTuning,
)
from .repairs import (
    async_check_entities,
    async_delete_entity_issues,
    async_delete_hot_water_issues,
)

_LOGGER = logging.getLogger(__name__)
_COORDINATOR_LOGGER = logging.getLogger(f"{__name__}.coordinator")

# List the platforms that you want to support.
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
]

# The hot water entry (one per house) has its own entities.
HOT_WATER_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.WATER_HEATER,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _is_hot_water(entry: ConfigEntry) -> bool:
    """Whether the entry is the hot water controller (a room has no kind)."""
    return entry.data.get(CONF_KIND) == KIND_HOT_WATER


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the dashboard card (custom:roomstat-card) and the hot water
    services."""
    await async_register_card(hass)
    async_register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring options written by older versions to the current meaning.

    One step per minor version, in order, so an entry from any older
    version goes through every step after it.
    """
    if entry.version > 1:
        return False                 # written by a newer Roomstat
    if _is_hot_water(entry):
        # Made at the current option layout: the room steps never apply.
        return True
    if entry.minor_version < 2:
        defaults = CorrectionTuning()
        options = migrate_options_v1_to_v2(
            entry.options, defaults.kp, defaults.td_s / 60.0
        )
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
        _LOGGER.info(
            "%s: settings migrated to the current controller (Kp %s, braking "
            "time %s min, gain scheduling removed)",
            entry.title, options.get("correction_kp", defaults.kp),
            options.get("derivative_time_min", defaults.td_s / 60.0),
        )
    if entry.minor_version < 3:
        dropped = [key for key in DOSING_OPTIONS if key in entry.options]
        options = migrate_options_v2_to_v3(entry.options)
        sensor = _async_remove_topup_gain_sensor(hass, entry)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=3)
        _LOGGER.info(
            "%s: settings migrated: dosed top-ups are no longer part of Roomstat "
            "(settings dropped: %s; Top-up gain sensor: %s)",
            entry.title, ", ".join(dropped) or "none",
            f"{sensor} removed" if sensor is not None else "none registered",
        )
    return True


def _async_remove_topup_gain_sensor(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Remove the room's Top-up gain sensor from the entity registry.

    Every room had one while dosed top-ups existed (2.15.0 to 2.23.x);
    nothing provides it any more, so it would stay behind as an orphaned
    entity.  Safe to repeat.  Returns its entity ID, or None when it was
    not registered.
    """
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        Platform.SENSOR, DOMAIN, f"{entry.entry_id}_topup_dose"
    )
    if entity_id is not None:
        registry.async_remove(entity_id)
    return entity_id


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Roomstat from a config entry."""

    # 1. Ensure DOMAIN dict exists in hass.data
    hass.data.setdefault(DOMAIN, {})

    if _is_hot_water(entry):
        from .hotwater_entity import async_setup_hot_water

        return await async_setup_hot_water(hass, entry, HOT_WATER_PLATFORMS)

    # The Top-up gain sensor went with dosed top-ups (2.24.0).  The migration
    # to minor version 3 removes it; this catches one that an older Roomstat
    # made again after a downgrade, when no migration runs.  One registry
    # lookup.
    removed = _async_remove_topup_gain_sensor(hass, entry)
    if removed is not None:
        _LOGGER.info(
            "%s: removed %s, the Top-up gain sensor an older Roomstat made "
            "(dosed top-ups are no longer part of Roomstat)",
            entry.title, removed,
        )

    # A deleted, renamed or disabled entity, or a room sensor that stays
    # unavailable, becomes a repair (repairs.py).
    missing_watch = MissingEntityWatch(
        ENTITY_MISSING_REPORT_S, {"unavailable": ROOM_SENSOR_UNAVAILABLE_REPORT_S}
    )

    # 2. Define the data update method
    async def async_update_data():
        """Fetch data from entities (Source & External Sensor)."""
        source_entity_id = entry.data.get("source_entity_id")

        # Priority: Options (Dynamic) > Data (Initial Config)
        external_sensor_id = entry.options.get(
            CONF_EXTERNAL_TEMPERATURE_ENTITY_ID,
            entry.data.get(CONF_EXTERNAL_TEMPERATURE_ENTITY_ID)
        )

        data = {
            "room_temp": None,
            "room_temp_ts": None,
        }

        # Get Room Temp from External Sensor.  A value outside -30..60 °C is a
        # sensor fault (e.g. 0 after a reboot), never a real room: treated as
        # missing, so the sensor grace period and the hold below apply.
        if external_sensor_id:
            state = hass.states.get(external_sensor_id)
            if state and state.state not in ("unknown", "unavailable"):
                value = plausible_c(state.state)
                if value is not None:
                    data["room_temp"] = value
                    data["room_temp_ts"] = state.last_updated.timestamp()
                else:
                    _LOGGER.debug(
                        "Ignoring room temperature %r from %s",
                        state.state, external_sensor_id,
                    )

        # TRV's own reading, setpoint, accepted range and off state: the
        # source entity, and the optional fallback for the same room (used
        # while the source is unavailable, or first when preferred, see
        # climate_controllers.choose_trv).
        for entity_id, prefix in (
            (source_entity_id, "tado"),
            (entry.options.get(CONF_FALLBACK_ENTITY_ID), "fallback"),
        ):
            state = hass.states.get(entity_id) if entity_id else None
            trv = read_trv(
                state.state if state is not None else None,
                state.attributes if state is not None else None,
            )
            data[f"{prefix}_internal_temp"] = trv["internal"]
            data[f"{prefix}_setpoint"] = trv["setpoint"]
            data[f"{prefix}_min_temp"] = trv["min"]
            data[f"{prefix}_max_temp"] = trv["max"]
            # The setpoint step it takes (a Tado cloud zone: 0.5): commands
            # are sent on it (climate_controllers.to_valve_step).
            data[f"{prefix}_step"] = trv["step"]
            data[f"{prefix}_off"] = trv["off"]
            # What the valve says it is doing (hvac_action), for the
            # out-of-band sensor: None when the entity does not say.
            data[f"{prefix}_heating"] = trv["heating"]
            # Back on its own schedule: our overlay ran out or was ended
            # in the Tado app (the drift check sends the command again).
            data[f"{prefix}_scheduled"] = trv_on_schedule(
                state.state if state is not None else None,
                trv["internal"],
                trv["setpoint"],
            )
            # Which integration provides it: a cloud one is polled, so its
            # values can be minutes old (slower drift grace).
            reg_entry = er.async_get(hass).async_get(entity_id) if entity_id else None
            data[f"{prefix}_cloud"] = (
                reg_entry is not None and reg_entry.platform in CLOUD_TRV_PLATFORMS
            )

        # The zone's heating power (Tado's heating %): what the valve
        # look-ahead learns from, what the lost-off check reads after an off
        # and what the out-of-band sensor weighs the valve's heating by.  The
        # value and when it last changed (a new report of the cloud's
        # polling).  Read whenever the sensor is set: one state lookup.
        data.update(heating_report(None, None, changed_ts=0.0, reported_ts=0.0,
                                   from_tado=False, max_ahead_s=REPORT_TS_MAX_AHEAD_S))
        power_id = entry.options.get(CONF_HEATING_POWER_ENTITY_ID)
        state = hass.states.get(power_id) if power_id else None
        if state is not None:
            # When the value was last reported, a repeat of the same one
            # included (the lost-off check: a valve still at 100 % three
            # minutes after an off reports no change); and, from a Tado
            # zone's heating sensor only, when the valve itself made that
            # report (its ``time``): the look-ahead judges its answers by it,
            # and the lost-off check needs no allowance for the polling
            # (parameters.LOST_OFF_AFTER_TADO_S).
            reported = getattr(state, "last_reported", None) or state.last_updated
            power_reg = er.async_get(hass).async_get(power_id)
            data.update(heating_report(
                state.state, state.attributes,
                changed_ts=state.last_changed.timestamp(),
                reported_ts=reported.timestamp(),
                from_tado=power_reg is not None and power_reg.platform == TADO_DOMAIN,
                max_ahead_s=REPORT_TS_MAX_AHEAD_S,
            ))

        async_check_entities(
            hass, entry, missing_watch, time.time(),
            int(ROOM_SENSOR_UNAVAILABLE_REPORT_S // 60),
        )
        return data

    # 3. Create the Coordinator.  It gets its own logger: at debug it
    # reports every refresh ("Finished fetching ... data"), one a minute per
    # room, which buries the regulation trace when the package is set to
    # debug.  Leave custom_components.roomstat.coordinator at info.
    coordinator = DataUpdateCoordinator(
        hass,
        _COORDINATOR_LOGGER,
        name=f"{DOMAIN}_{entry.title}",
        update_method=async_update_data,
        update_interval=timedelta(seconds=60), # Poll every 60s as backup
    )

    # 4. Attach the config entry to the coordinator
    coordinator.config_entry = entry

    # 5. Perform initial refresh
    await coordinator.async_config_entry_first_refresh()

    # What the running room was set up with: a later update that changes
    # only preset temperatures is applied in place (_async_options_updated).
    coordinator.applied_entry = (dict(entry.data), dict(entry.options))

    # 6. Store coordinator
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # 7. Load the platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # 8. Reload integration when options change (e.g. from the options flow).
    # This listener fires AFTER HA has persisted the new options, so the
    # reload always sees the up-to-date values.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The entry changed: reload the room, unless only preset temperatures
    did (2.26.0), which the running thermostat takes as they are."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    applied = getattr(coordinator, "applied_entry", None)
    climate = getattr(coordinator, "climate_entity", None)
    if applied is not None and climate is not None:
        changed = preset_temperature_changes(
            applied[0], applied[1], entry.data, entry.options
        )
        if changed is not None:
            coordinator.applied_entry = (dict(entry.data), dict(entry.options))
            await climate.async_preset_temperatures_changed(changed)
            return
    await hass.config_entries.async_reload(entry.entry_id)

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if _is_hot_water(entry):
        from .hotwater_entity import async_unload_hot_water

        return await async_unload_hot_water(hass, entry, HOT_WATER_PLATFORMS)
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            # The last room is gone: no refresh after a command is due.
            from .climate_regulation import COMMAND_REFRESHER

            COMMAND_REFRESHER.cancel()
    # A disabled room no longer needs its entities.  (A plain reload keeps
    # its repairs: the check needs a few minutes to report them again.)
    if entry.disabled_by is not None:
        async_delete_entity_issues(hass, entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the repairs of a deleted room, or of the hot water entry (which
    also deletes what it saved: the state, the statistics, the gas readings)."""
    async_delete_entity_issues(hass, entry.entry_id)
    if _is_hot_water(entry):
        async_delete_hot_water_issues(hass, entry.entry_id)
        from .hotwater_entity import async_remove_hot_water_data

        await async_remove_hot_water_data(hass)
