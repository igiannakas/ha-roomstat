"""Sensor entities for Roomstat.

* boost and schedule-override countdowns;
* the controller gains in use (Kp, Ki, braking time) and the auto-tuner's
  status and learned room model, as measurement sensors so Home Assistant
  keeps long-term statistics of how the tuning evolves;
* the regulation trace: the command sent to the valve, the room error and
  the controller mode, each cycle.  The first two are measurement sensors,
  so their 5-minute statistics outlive the recorder's purge and a season of
  behaviour can be analysed after the fact; the mode is an enum;
* the activity log: what the room is doing and why, in plain lines
  (activity.py, climate_activity.py);
* preheat on the way home (climate_preheat.py): the decision last made
  (state and what it was made with, one recorder row per decision) and the
  room's learned 30-minute recovery;
* the valve look-ahead in use (climate_lookahead.py, only while its option
  is on), with what its learning has seen;
* the comfort state (comfort.py, climate_comfort.py; 2.28.1): on target,
  warming up, too cold, too warm, cooling down or not heating, knowing why
  the target moved;
* its day (comfort_day.py; 2.28.2): the hours today too cold, too warm and
  warming up, and the top-ups today, each reset at local midnight.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .autotune import STATUSES
from .comfort import STATES as COMFORT_STATES
from .comfort_day import TOP_UPS
from .const import CONF_KIND, DOMAIN, KIND_HOT_WATER
from .preheat import STATES as PREHEAT_STATES
from .regulation import MODES


@dataclass(frozen=True, kw_only=True)
class TuningSensorDescription(SensorEntityDescription):
    """A sensor read from the climate entity's tuning / auto-tune state."""

    value_fn: Callable[[Any], Any]
    attrs_fn: Callable[[Any], dict[str, Any]] | None = None
    # Model sensors are only meaningful while auto-tune is on.
    needs_autotune: bool = False
    # Only while the valve look-ahead option is on.
    needs_lookahead: bool = False


def _gain_attrs(name: str) -> Callable[[Any], dict[str, Any]]:
    def attrs(climate: Any) -> dict[str, Any]:
        configured = getattr(climate.configured_tuning, name)
        if name == "td_s":
            configured = round(configured / 60.0, 1)
        return {
            "configured": configured,
            "source": "auto-tune" if climate.autotune_enabled else "configured",
        }
    return attrs


def _summary(key: str) -> Callable[[Any], Any]:
    return lambda climate: climate.autotune_summary().get(key)


def _status_attrs(climate: Any) -> dict[str, Any]:
    s = dict(climate.autotune_summary())
    s.pop("status", None)
    return s


def _regulation(field: str) -> Callable[[Any], Any]:
    """A field of the last regulation result (None before the first cycle)."""
    def value(climate: Any) -> Any:
        result = climate.last_regulation
        return None if result is None else getattr(result, field, None)
    return value


TUNING_SENSORS: tuple[TuningSensorDescription, ...] = (
    TuningSensorDescription(
        key="pi_kp",
        translation_key="pi_kp",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: round(c.active_tuning.kp, 3),
        attrs_fn=_gain_attrs("kp"),
    ),
    TuningSensorDescription(
        key="pi_ki",
        translation_key="pi_ki",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=5,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: round(c.active_tuning.ki, 6),
        attrs_fn=_gain_attrs("ki"),
    ),
    TuningSensorDescription(
        key="pi_td",
        translation_key="pi_td",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: round(c.active_tuning.td_s / 60.0, 1),
        attrs_fn=_gain_attrs("td_s"),
    ),
    TuningSensorDescription(
        key="autotune_status",
        translation_key="autotune_status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUSES,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_summary("status"),
        attrs_fn=_status_attrs,
    ),
    TuningSensorDescription(
        key="autotune_dead_time",
        translation_key="autotune_dead_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_summary("dead_time_min"),
        needs_autotune=True,
    ),
    TuningSensorDescription(
        key="autotune_coast_time",
        translation_key="autotune_coast_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_summary("coast_time_min"),
        needs_autotune=True,
    ),
    TuningSensorDescription(
        key="autotune_heating_rate",
        translation_key="autotune_heating_rate",
        native_unit_of_measurement="°C/h",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_summary("heating_rate_c_per_h"),
        needs_autotune=True,
    ),
    # The regulation trace (see the module docstring).
    TuningSensorDescription(
        key="regulation_command",
        translation_key="regulation_command",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement="°C",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_regulation("target_for_tado_c"),
    ),
    TuningSensorDescription(
        key="regulation_error",
        translation_key="regulation_error",
        # A temperature difference (setpoint − room): no temperature device
        # class, so no unit-conversion offset.
        native_unit_of_measurement="°C",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_regulation("error_c"),
    ),
    TuningSensorDescription(
        key="regulation_mode",
        translation_key="regulation_mode",
        device_class=SensorDeviceClass.ENUM,
        options=list(MODES),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_regulation("mode"),
    ),
    # Preheat on the way home: the decision last made.  Its attributes are
    # what it was made with, fixed until the next decision.
    TuningSensorDescription(
        key="preheat",
        translation_key="preheat",
        device_class=SensorDeviceClass.ENUM,
        options=list(PREHEAT_STATES),
        value_fn=lambda c: c.preheat_sensor_state,
        attrs_fn=lambda c: c.preheat_sensor_attributes(),
    ),
    # How much the room recovers in the first 30 min of heating (learned
    # whatever preheat's mode; unknown until two heat-ups are seen).
    TuningSensorDescription(
        key="preheat_recovery",
        translation_key="preheat_recovery",
        native_unit_of_measurement="°C",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.preheat_recovery_c,
        attrs_fn=lambda c: c.preheat_recovery_attributes(),
    ),
    # The valve's learned look-ahead (minutes), and the releases it learns
    # from.  Its attributes change only when a release is counted or given up.
    TuningSensorDescription(
        key="valve_lookahead",
        translation_key="valve_lookahead",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.valve_lookahead_min,
        attrs_fn=lambda c: c.valve_lookahead_summary(),
        needs_lookahead=True,
    ),
    TuningSensorDescription(
        key="autotune_last_overshoot",
        translation_key="autotune_last_overshoot",
        # A temperature *difference*: no temperature device class, so Home
        # Assistant does not apply a unit conversion offset to it.
        native_unit_of_measurement="°C",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_summary("last_overshoot_c"),
        needs_autotune=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Roomstat sensor entities."""
    if entry.data.get(CONF_KIND) == KIND_HOT_WATER:
        from .hotwater_sensors import async_setup_hot_water_sensors

        await async_setup_hot_water_sensors(hass, entry, async_add_entities)
        return
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entity = RoomstatBoostTimerSensor(coordinator, entry)
    coordinator.sensor_entity = entity
    override = RoomstatScheduleOverrideSensor(coordinator, entry)
    coordinator.schedule_sensor_entity = override
    tuning = [RoomstatTuningSensor(coordinator, entry, d) for d in TUNING_SENSORS]
    # Written by the regulation cycle so a tuning change shows immediately.
    coordinator.tuning_entities = tuning
    # Written at once when preheat's decision changes.
    coordinator.preheat_entity = next(
        t for t in tuning if t.entity_description.key == "preheat"
    )
    activity = RoomstatActivitySensor(coordinator, entry)
    # Written by every cycle and every event (climate_activity.py).
    coordinator.activity_entity = activity
    comfort = RoomstatComfortSensor(coordinator, entry)
    # Written when its state changes (climate_comfort.py).
    coordinator.comfort_entity = comfort
    day = [RoomstatComfortDaySensor(coordinator, entry, d) for d in COMFORT_DAY_SENSORS]
    # Written by the comfort state's day when due (climate_comfort.py).
    coordinator.comfort_day_entities = {s.entity_description.key: s for s in day}
    async_add_entities([entity, override, *tuning, activity, comfort, *day])


class RoomstatTuningSensor(CoordinatorEntity, SensorEntity):
    """Controller gain or auto-tune diagnostic, read from the climate entity."""

    _attr_has_entity_name = True
    entity_description: TuningSensorDescription

    def __init__(self, coordinator, entry: ConfigEntry,
                 description: TuningSensorDescription) -> None:
        """Initialize the tuning sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears on the same device."""
        return DeviceInfo(identifiers={(DOMAIN, self._entry.entry_id)})

    @property
    def _climate(self) -> Any:
        return getattr(self.coordinator, "climate_entity", None)

    @property
    def available(self) -> bool:
        """Model sensors are unavailable while auto-tune is off."""
        climate = self._climate
        if climate is None:
            return False
        if self.entity_description.needs_autotune and not climate.autotune_enabled:
            return False
        if self.entity_description.needs_lookahead and not climate.lookahead_enabled:
            return False
        return True

    @property
    def native_value(self) -> Any:
        """Return the current value from the climate entity."""
        climate = self._climate
        if climate is None:
            return None
        return self.entity_description.value_fn(climate)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the configured value / auto-tune detail."""
        climate = self._climate
        fn = self.entity_description.attrs_fn
        if climate is None or fn is None:
            return None
        return fn(climate)


class RoomstatBoostTimerSensor(CoordinatorEntity, SensorEntity):
    """Sensor showing remaining boost timer minutes.

    Reports 0 when boost is not active, otherwise the remaining
    minutes rounded up to the next whole minute.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0
    _attr_translation_key = "boost_remaining"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        """Initialize the boost timer sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_boost_remaining"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears on the same device."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.entry_id)},
        )

    @property
    def native_value(self) -> int:
        """Return remaining boost minutes."""
        climate = getattr(self.coordinator, "climate_entity", None)
        if climate is None:
            return 0
        return climate.boost_remaining_minutes


class RoomstatScheduleOverrideSensor(CoordinatorEntity, SensorEntity):
    """Minutes left before a manual change hands back to the schedule.

    0 when the schedule is being followed, or when the override has no timer
    (override duration 0 = until the schedule changes; manual Away).  The
    climate entity's ``schedule_override_active`` attribute tells those apart.
    Unavailable when no schedule helper is configured.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0
    _attr_translation_key = "schedule_override_remaining"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        """Initialize the schedule override sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_schedule_override_remaining"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears on the same device."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.entry_id)},
        )

    @property
    def available(self) -> bool:
        """Only meaningful when a schedule helper is configured."""
        climate = getattr(self.coordinator, "climate_entity", None)
        return (
            super().available
            and climate is not None
            and climate.schedule_configured
        )

    @property
    def native_value(self) -> int:
        """Return remaining override minutes."""
        climate = getattr(self.coordinator, "climate_entity", None)
        if climate is None:
            return 0
        return climate.schedule_override_remaining_minutes


class RoomstatActivitySensor(CoordinatorEntity, SensorEntity):
    """What the room is doing and why: the latest line of its activity log.

    The state's history is the log: one line per regulation decision,
    written when something in it changes, and one per event (presets,
    schedule, window, presence, commands that failed or went out again,
    auto-tune verdicts).  ``log`` holds the last lines, newest first, for a
    quick read (a Markdown card), and ``doing`` the current decision.  None
    of the attributes go to the recorder: the state history already has
    every line, and the numbers have their own trace sensors.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "activity"
    # The lines are already in the state history.
    _unrecorded_attributes = frozenset({"log"})

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        """Initialize the activity sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_activity"
        # Set while the climate entity writes a burst of lines one by one.
        self.pending_line: str | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears on the same device."""
        return DeviceInfo(identifiers={(DOMAIN, self._entry.entry_id)})

    @property
    def _climate(self) -> Any:
        return getattr(self.coordinator, "climate_entity", None)

    @property
    def available(self) -> bool:
        """Available once the room's climate entity is."""
        return self._climate is not None

    @property
    def native_value(self) -> str | None:
        """The latest line (or the line being written)."""
        if self.pending_line is not None:
            return self.pending_line
        climate = self._climate
        try:
            return None if climate is None else climate.activity_state
        except Exception:  # noqa: BLE001 - a state write must never fail on the log
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The recent lines, newest first.  Only a new line changes them, so
        a coordinator refresh writes no new state."""
        climate = self._climate
        if climate is None:
            return None
        try:
            return {"log": climate.activity_log_lines()}
        except Exception:  # noqa: BLE001 - a state write must never fail on the log
            return {"log": []}


class RoomstatComfortSensor(CoordinatorEntity, SensorEntity):
    """The room's comfort state (2.28.1): ``on_target``, ``warming_up``,
    ``too_cold``, ``too_warm``, ``cooling_down`` or ``not_heating``.

    Unlike a template on the room and its target, it knows why a target
    moved: a room over a target that was just lowered (a schedule step, a
    Boost ending) is cooling down, not too warm; a room under a target that
    was just raised is warming up, not too cold (comfort.py).  Its state
    changes a handful of times a day and it has no attributes, so the
    recorder writes a row only when the state changes.  Unavailable after a
    failure of the rule, until a cycle evaluates it again.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "comfort"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(COMFORT_STATES)

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        """Initialize the comfort sensor."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_comfort"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears on the same device."""
        return DeviceInfo(identifiers={(DOMAIN, self._entry.entry_id)})

    @property
    def _climate(self) -> Any:
        return getattr(self.coordinator, "climate_entity", None)

    @property
    def available(self) -> bool:
        """Available once the room's climate entity is, unless the rule failed."""
        climate = self._climate
        if climate is None:
            return False
        try:
            return bool(climate.comfort_state_available)
        except Exception:  # noqa: BLE001 - a state write must never fail on it
            return False

    @property
    def native_value(self) -> str | None:
        """The comfort state (unknown before the room's first cycle)."""
        climate = self._climate
        try:
            return None if climate is None else climate.comfort_state
        except Exception:  # noqa: BLE001 - a state write must never fail on it
            return None


# The comfort state's day (2.28.2): today's hours too cold, too warm and
# warming up, and today's top-ups.  State class ``total`` with ``last_reset``
# the start of the counters' local day: Home Assistant's long-term
# statistics (sensor/recorder.py, 2026.11.0) start a new cycle from 0 at
# each new ``last_reset`` and, within a cycle, follow the value down as well
# as up, so a day's ``change`` (what the Heating insights card's "usual"
# reads) is that day's count even when a restart takes back an older save
# (``total_increasing`` read that drop as a meter reset and added the value
# again).
COMFORT_DAY_SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="too_cold",
        translation_key="too_cold_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="too_warm",
        translation_key="too_warm_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="warming_up",
        translation_key="warming_up_today",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key=TOP_UPS,
        translation_key="top_ups_today",
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=0,
    ),
)


class RoomstatComfortDaySensor(CoordinatorEntity, SensorEntity):
    """One of the comfort state's day counters (2.28.2).

    It shows the value the room last wrote (climate_comfort.py writes it at
    most every 5 min while its state is counted, at once when the state ends,
    and at the day's reset), so the coordinator's refreshes record no row
    between; a value of another day than the current one reads 0.  Its only
    attribute is ``last_reset`` (the start of the day its value counts), which
    changes only with the value at the day's reset, so it adds no recorder
    row.  Unavailable after a failure of the counters, until a cycle counts
    again.
    """

    _attr_has_entity_name = True
    entity_description: SensorEntityDescription

    def __init__(self, coordinator, entry: ConfigEntry,
                 description: SensorEntityDescription) -> None:
        """Initialize the day sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{description.translation_key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears on the same device."""
        return DeviceInfo(identifiers={(DOMAIN, self._entry.entry_id)})

    @property
    def _climate(self) -> Any:
        return getattr(self.coordinator, "climate_entity", None)

    @property
    def available(self) -> bool:
        """Available once the room's climate entity is, unless the counters
        failed."""
        climate = self._climate
        if climate is None:
            return False
        try:
            return bool(climate.comfort_day_available)
        except Exception:  # noqa: BLE001 - a state write must never fail on it
            return False

    @property
    def native_value(self) -> Any:
        """Today's value as last written (unknown before the first count)."""
        climate = self._climate
        try:
            return (
                None if climate is None
                else climate.comfort_day_value(self.entity_description.key)
            )
        except Exception:  # noqa: BLE001 - a state write must never fail on it
            return None

    @property
    def last_reset(self) -> datetime | None:
        """The start of the local day the value counts (None while the
        sensor shows nothing)."""
        climate = self._climate
        try:
            return (
                None if climate is None
                else climate.comfort_day_last_reset(self.entity_description.key)
            )
        except Exception:  # noqa: BLE001 - a state write must never fail on it
            return None
