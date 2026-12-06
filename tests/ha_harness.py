"""Shared end-to-end harness: the real RoomstatClimate on a stubbed HA.

Installs a minimal Home Assistant stub (only when Home Assistant itself is not
importable) and loads the integration package under ``roomstat_e2e`` so the
real climate / preset / summer code can be exercised without an HA bootstrap.

Not a test module (no ``test_`` prefix); imported by the e2e test files.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime
import enum
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent / "custom_components" / "roomstat"

try:  # pragma: no cover - depends on the environment
    import homeassistant  # noqa: F401
    _HA_INSTALLED = True
except ImportError:
    _HA_INSTALLED = False

_CALL_LATER: list[dict] = []


def _hass_callback(func):
    """Home Assistant's ``@callback``: it only marks the function as one that
    is safe to run in the event loop (``homeassistant.core.callback``)."""
    func._hass_callback = True
    return func


def loop_safe(func) -> bool:
    """What Home Assistant's ``get_hassjob_callable_job_type`` accepts as
    running in the event loop: a coroutine function or a ``@callback``,
    looked at through ``functools.partial`` and bound methods.  Anything
    else runs in an executor thread in real Home Assistant."""
    import functools
    import inspect

    while isinstance(func, functools.partial):
        func = func.func
    if inspect.iscoroutinefunction(func):
        return True
    return bool(getattr(func, "_hass_callback", False))


def require_loop_safe(func, where: str) -> None:
    """The stub's trackers refuse a listener Home Assistant would run in an
    executor thread (B1 of the 2.28.0 hot water review)."""
    if not loop_safe(func):
        raise TypeError(
            f"{where}: {getattr(func, '__qualname__', func)!r} is neither a @callback nor a "
            "coroutine function, so Home Assistant would run it in an executor thread")


def _stub_call_later(hass, delay, callback):
    require_loop_safe(callback, "async_call_later")
    entry = {"delay": delay, "callback": callback, "cancelled": False}
    _CALL_LATER.append(entry)

    def cancel():
        entry["cancelled"] = True

    return cancel


def _stub_tracker(name: str, index: int):
    """A tracker that listens to nothing and refuses a listener that is not
    loop-safe (``index``: where the listener is among the arguments)."""
    def track(*args, **kwargs):
        listener = kwargs.get("action") or kwargs.get("callback") or args[index]
        require_loop_safe(listener, name)
        return lambda: None
    return track


def _install_ha_stubs() -> None:
    def mod(name: str, **attrs) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    class HVACMode(str, enum.Enum):  # noqa: UP042 - StrEnum needs py3.11+
        OFF = "off"
        HEAT = "heat"

    class HVACAction(str, enum.Enum):  # noqa: UP042
        OFF = "off"
        HEATING = "heating"
        IDLE = "idle"

    class ClimateEntityFeature(enum.IntFlag):
        TARGET_TEMPERATURE = 1
        PRESET_MODE = 16
        TURN_OFF = 128
        TURN_ON = 256

    class _Entity:
        hass = None

        async def async_added_to_hass(self):
            return None

        async def async_will_remove_from_hass(self):
            return None

        def async_on_remove(self, func):
            return None

        def async_write_ha_state(self):
            self.state_writes = getattr(self, "state_writes", 0) + 1

    # HA 2026.11 serves the native temperature API; the old names are
    # deprecated and stop working in 2027.11.  Providing any of them is an
    # error here, so a regression shows in every entity test.
    deprecated_climate = frozenset({
        "temperature_unit", "_attr_temperature_unit",
        "current_temperature", "_attr_current_temperature",
        "target_temperature", "_attr_target_temperature",
        "target_temperature_high", "_attr_target_temperature_high",
        "target_temperature_low", "_attr_target_temperature_low",
    })

    class ClimateEntity(_Entity):
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__(**kwargs)
            for klass in cls.__mro__:
                if klass is ClimateEntity:
                    break
                old = deprecated_climate & set(vars(klass))
                if old:
                    raise TypeError(
                        f"{klass.__name__} provides the deprecated climate "
                        f"temperature API: {sorted(old)}"
                    )

    class RestoreEntity(_Entity):
        _stub_last_state = None
        _stub_last_extra = None

        async def async_get_last_state(self):
            return self._stub_last_state

        async def async_get_last_extra_data(self):
            return self._stub_last_extra

    class ExtraStoredData:
        def as_dict(self):  # pragma: no cover - abstract in HA
            raise NotImplementedError

    class CoordinatorEntity(_Entity):
        def __init__(self, coordinator):
            self.coordinator = coordinator

    class HomeAssistantError(Exception):
        def __init__(self, *args, translation_domain=None, translation_key=None,
                     translation_placeholders=None):
            super().__init__(*args)
            self.translation_domain = translation_domain
            self.translation_key = translation_key

    class ServiceValidationError(HomeAssistantError):
        pass

    class UnsupportedStorageVersionError(HomeAssistantError):
        """As HA 2026.11's (homeassistant/exceptions.py)."""

        def __init__(self, storage_key, found_version, max_supported_version):
            super().__init__(
                f"Storage file {storage_key} has version {found_version} which is newer "
                f"than the max supported version {max_supported_version}")
            self.storage_key = storage_key
            self.found_version = found_version
            self.max_supported_version = max_supported_version

    from tests import vol_stub

    vol_stub.install()
    mod("homeassistant")
    mod("homeassistant.components")
    mod(
        "homeassistant.components.climate",
        PRESET_AWAY="away", PRESET_BOOST="boost", PRESET_COMFORT="comfort",
        PRESET_ECO="eco", PRESET_NONE="none", HVACMode=HVACMode,
        HVACAction=HVACAction, ClimateEntity=ClimateEntity,
        ClimateEntityFeature=ClimateEntityFeature,
    )
    class BinarySensorDeviceClass(str, enum.Enum):  # noqa: UP042
        PROBLEM = "problem"

    class BinarySensorEntity(_Entity):
        pass

    class EntityCategory(str, enum.Enum):  # noqa: UP042
        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"

    mod(
        "homeassistant.components.binary_sensor",
        BinarySensorDeviceClass=BinarySensorDeviceClass,
        BinarySensorEntity=BinarySensorEntity,
    )

    class SensorDeviceClass(str, enum.Enum):  # noqa: UP042
        DURATION = "duration"
        ENERGY = "energy"
        ENUM = "enum"
        GAS = "gas"
        TEMPERATURE = "temperature"
        TIMESTAMP = "timestamp"

    class SensorStateClass(str, enum.Enum):  # noqa: UP042
        MEASUREMENT = "measurement"
        TOTAL = "total"
        TOTAL_INCREASING = "total_increasing"

    @dataclasses.dataclass(frozen=True, kw_only=True)
    class SensorEntityDescription:
        key: str
        translation_key: str | None = None
        device_class: object = None
        native_unit_of_measurement: str | None = None
        state_class: object = None
        suggested_display_precision: int | None = None
        entity_category: object = None
        options: list | None = None

    class SensorEntity(_Entity):
        """``state_class``, ``last_reset`` and the final ``state_attributes``
        as Home Assistant 2026.11.0's (sensor/entity.py): ``last_reset``
        is an attribute only with the state class ``total``, and any other
        state class with one set raises."""

        @property
        def state_class(self):
            if hasattr(self, "_attr_state_class"):
                return self._attr_state_class
            description = getattr(self, "entity_description", None)
            return getattr(description, "state_class", None)

        @property
        def last_reset(self):
            return getattr(self, "_attr_last_reset", None)

        @property
        def state_attributes(self):
            if last_reset := self.last_reset:
                if self.state_class != SensorStateClass.TOTAL:
                    raise ValueError(
                        f"state_class {self.state_class} has set last_reset"
                    )
                return {"last_reset": last_reset.isoformat()}
            return None

    mod(
        "homeassistant.components.sensor",
        SensorDeviceClass=SensorDeviceClass, SensorEntity=SensorEntity,
        SensorEntityDescription=SensorEntityDescription, SensorStateClass=SensorStateClass,
    )

    class ButtonEntity(_Entity):
        pass

    mod("homeassistant.components.button", ButtonEntity=ButtonEntity)

    class NumberDeviceClass(str, enum.Enum):  # noqa: UP042
        TEMPERATURE = "temperature"

    class NumberMode(str, enum.Enum):  # noqa: UP042
        BOX = "box"

    class NumberEntity(_Entity):
        pass

    mod(
        "homeassistant.components.number",
        NumberDeviceClass=NumberDeviceClass, NumberEntity=NumberEntity, NumberMode=NumberMode,
    )

    class Platform(enum.StrEnum):
        BINARY_SENSOR = "binary_sensor"
        BUTTON = "button"
        CLIMATE = "climate"
        NUMBER = "number"
        SENSOR = "sensor"
        WATER_HEATER = "water_heater"

    mod("homeassistant.config_entries", ConfigEntry=object)
    mod("homeassistant.const", ATTR_TEMPERATURE="temperature", PRECISION_TENTHS=0.1,
        EVENT_HOMEASSISTANT_STOP="homeassistant_stop",
        UnitOfTemperature=types.SimpleNamespace(CELSIUS="°C"),
        UnitOfTime=types.SimpleNamespace(HOURS="h", MINUTES="min", SECONDS="s"),
        UnitOfEnergy=types.SimpleNamespace(KILO_WATT_HOUR="kWh"),
        UnitOfVolume=types.SimpleNamespace(CUBIC_METERS="m³"),
        PERCENTAGE="%",
        EntityCategory=EntityCategory, Platform=Platform)
    class ServiceCall:
        def __init__(self, hass, domain, service, data):
            self.hass = hass
            self.domain = domain
            self.service = service
            self.data = data

    mod("homeassistant.core", CALLBACK_TYPE=object, HomeAssistant=object,
        ServiceCall=ServiceCall, callback=_hass_callback)
    mod("homeassistant.exceptions", HomeAssistantError=HomeAssistantError,
        ServiceValidationError=ServiceValidationError,
        UnsupportedStorageVersionError=UnsupportedStorageVersionError)
    mod("homeassistant.helpers")
    # For the integration's __init__.py (tests/test_migration.py); a test
    # gives its hass object an entity registry.
    def _boolean(value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "on", "yes", "1", "enable"):
            return True
        if isinstance(value, str) and value.lower() in ("false", "off", "no", "0", "disable"):
            return False
        raise ValueError(f"invalid boolean {value!r}")

    def _datetime(value):
        if isinstance(value, datetime.datetime):
            return value
        return datetime.datetime.fromisoformat(str(value))

    mod("homeassistant.helpers.config_validation",
        config_entry_only_config_schema=lambda domain: None,
        boolean=_boolean, datetime=_datetime)
    mod("homeassistant.helpers.entity_registry", async_get=lambda hass: hass.entity_registry,
        async_entries_for_device=lambda registry, device_id: registry.entries_for_device(device_id))
    mod("homeassistant.helpers.typing", ConfigType=dict)
    mod("homeassistant.helpers.device_registry", DeviceInfo=dict)
    mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    mod(
        "homeassistant.helpers.event",
        async_call_later=_stub_call_later,
        async_track_state_change_event=_stub_tracker("async_track_state_change_event", 2),
        async_track_state_report_event=_stub_tracker("async_track_state_report_event", 2),
        async_track_time_interval=_stub_tracker("async_track_time_interval", 1),
    )
    # The hot water entry (tests/hotwater_rig.py drives these).
    class WaterHeaterEntityFeature(enum.IntFlag):
        TARGET_TEMPERATURE = 1
        OPERATION_MODE = 2
        AWAY_MODE = 4
        ON_OFF = 8

    # HA 2026.11's WaterHeaterEntity (components/water_heater/entity.py):
    # ``state`` is final and is ``current_operation``; ``state_attributes``
    # (final) and ``capability_attributes`` read ``native_temperature_unit``
    # and the native temperatures; with no temperature feature ``min_temp`` /
    # ``max_temp`` are 110 / 140 °F in the native unit.  The old temperature
    # names are deprecated (they stop working in 2027.11): providing any of
    # them is an error here, as for the climate entity.
    deprecated_water_heater = frozenset({
        "temperature_unit", "_attr_temperature_unit",
        "current_temperature", "_attr_current_temperature",
        "target_temperature", "_attr_target_temperature",
        "target_temperature_high", "_attr_target_temperature_high",
        "target_temperature_low", "_attr_target_temperature_low",
    })
    final_water_heater = frozenset({"state", "state_attributes"})

    def _show_temp(hass, temperature, unit, precision):
        if temperature is None:
            return None
        if not isinstance(temperature, (int, float)):
            raise TypeError(f"Temperature is not a number: {temperature}")
        if unit != hass.config.units.temperature_unit:
            raise AssertionError("the stub converts no units")
        if precision == 0.5:
            return round(temperature * 2) / 2.0
        if precision == 0.1:
            return round(temperature, 1)
        return round(temperature)

    class WaterHeaterEntity(_Entity):
        _attr_current_operation = None
        _attr_is_away_mode_on = None
        _attr_native_current_temperature = None
        _attr_native_target_temperature = None
        _attr_native_target_temperature_high = None
        _attr_native_target_temperature_low = None
        _attr_operation_list = None
        _attr_supported_features = WaterHeaterEntityFeature(0)
        _attr_target_temperature_step = None

        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__(**kwargs)
            for klass in cls.__mro__:
                if klass is WaterHeaterEntity:
                    break
                old = deprecated_water_heater & set(vars(klass))
                if old:
                    raise TypeError(
                        f"{klass.__name__} provides the deprecated water heater "
                        f"temperature API: {sorted(old)}")
                overridden = final_water_heater & set(vars(klass))
                if overridden:
                    raise TypeError(f"{klass.__name__} overrides final {sorted(overridden)}")

        @property
        def state(self):
            return self.current_operation

        @property
        def native_temperature_unit(self):
            return self._attr_native_temperature_unit

        @property
        def current_operation(self):
            return self._attr_current_operation

        @property
        def operation_list(self):
            return self._attr_operation_list

        @property
        def native_current_temperature(self):
            return self._attr_native_current_temperature

        @property
        def native_target_temperature(self):
            return self._attr_native_target_temperature

        @property
        def native_target_temperature_high(self):
            return self._attr_native_target_temperature_high

        @property
        def native_target_temperature_low(self):
            return self._attr_native_target_temperature_low

        @property
        def target_temperature_step(self):
            return self._attr_target_temperature_step

        @property
        def is_away_mode_on(self):
            return self._attr_is_away_mode_on

        @property
        def supported_features(self):
            return self._attr_supported_features

        @property
        def precision(self):
            if hasattr(self, "_attr_precision"):
                return self._attr_precision
            return 0.1 if self.hass.config.units.temperature_unit == "°C" else 1.0

        def _from_f(self, value):
            unit = self.native_temperature_unit
            return (value - 32.0) * 5.0 / 9.0 if unit == "°C" else float(value)

        @property
        def min_temp(self):
            if hasattr(self, "_attr_min_temp"):
                return self._attr_min_temp
            return self._from_f(110)

        @property
        def max_temp(self):
            if hasattr(self, "_attr_max_temp"):
                return self._attr_max_temp
            return self._from_f(140)

        @property
        def capability_attributes(self):
            unit = self.native_temperature_unit
            data = {
                "min_temp": _show_temp(self.hass, self.min_temp, unit, self.precision),
                "max_temp": _show_temp(self.hass, self.max_temp, unit, self.precision),
            }
            if step := self.target_temperature_step:
                data["target_temp_step"] = step
            if WaterHeaterEntityFeature.OPERATION_MODE in self.supported_features:
                data["operation_list"] = self.operation_list
            return data

        @property
        def state_attributes(self):
            unit = self.native_temperature_unit
            p = self.precision
            data = {
                "current_temperature": _show_temp(self.hass, self.native_current_temperature,
                                                  unit, p),
                "temperature": _show_temp(self.hass, self.native_target_temperature, unit, p),
                "target_temp_high": _show_temp(self.hass, self.native_target_temperature_high,
                                               unit, p),
                "target_temp_low": _show_temp(self.hass, self.native_target_temperature_low,
                                              unit, p),
                "temperature_unit": self.hass.config.units.temperature_unit,
            }
            features = self.supported_features
            if WaterHeaterEntityFeature.OPERATION_MODE in features:
                data["operation_mode"] = self.current_operation
            if WaterHeaterEntityFeature.AWAY_MODE in features:
                data["away_mode"] = "on" if self.is_away_mode_on else "off"
            return data

        def async_write_ha_state(self):
            # As Home Assistant: every write reads the state and every
            # attribute, so a name the base no longer serves fails here.
            self.last_written = self.written_state()
            super().async_write_ha_state()

        def written_state(self):
            """What ``async_write_ha_state`` would write: the state and every
            attribute (the stub's own reading of HA's state machine)."""
            attrs = {**self.capability_attributes, **self.state_attributes,
                     **(getattr(self, "extra_state_attributes", None) or {})}
            return self.state, attrs

    mod("homeassistant.components.water_heater", WaterHeaterEntity=WaterHeaterEntity,
        WaterHeaterEntityFeature=WaterHeaterEntityFeature)

    def _notify_create(hass, message, title=None, notification_id=None):
        hass.notifications[notification_id] = (title, message)

    def _notify_dismiss(hass, notification_id):
        hass.notifications.pop(notification_id, None)

    mod("homeassistant.components.persistent_notification",
        async_create=_notify_create, async_dismiss=_notify_dismiss)

    class Store:
        """HA's Store on ``hass.store_data`` (saved as JSON, as on disk)."""

        def __init__(self, hass, version, key, *, minor_version=1, max_readable_version=None,
                     **_):
            self.hass = hass
            self.version = version
            self.key = key
            self.minor_version = minor_version
            self._max_readable_version = (max_readable_version if max_readable_version
                                          is not None else version)

        @property
        def path(self):
            """The file on disk (``hass.config.path(".storage", key)``)."""
            return self.hass.config.path(".storage", self.key)

        async def _async_migrate_func(self, old_major_version, old_minor_version, old_data):
            # As Home Assistant's base Store: no migration unless overridden.
            raise NotImplementedError

        async def async_load(self):
            raw = self.hass.store_data.get(self.key)
            if raw is None:
                return None
            data = json.loads(raw)
            # ``hass.store_versions[key] = (major, minor)``: what the file was
            # written with; a Store of another version migrates it, as HA's.
            written = getattr(self.hass, "store_versions", {}).get(self.key)
            if written is not None and tuple(written) != (self.version, self.minor_version):
                # As HA 2026.11 (helpers/storage.py): a newer major version
                # raises before the migrate function is called.
                if written[0] > self._max_readable_version:
                    raise UnsupportedStorageVersionError(
                        self.key, written[0], self._max_readable_version)
                data = await self._async_migrate_func(written[0], written[1], data)
            return data

        async def async_save(self, data):
            # As Home Assistant's: a save now replaces a delayed one, whose
            # data function is then never called.
            self.hass.delayed_saves.pop(self.key, None)
            getattr(self.hass, "delayed_due", {}).pop(self.key, None)
            self.hass.store_data[self.key] = json.dumps(data)
            getattr(self.hass, "store_versions", {}).pop(self.key, None)

        async def async_remove(self):
            self.hass.delayed_saves.pop(self.key, None)
            getattr(self.hass, "delayed_due", {}).pop(self.key, None)
            self.hass.store_data.pop(self.key, None)
            getattr(self.hass, "store_versions", {}).pop(self.key, None)
            # The file on disk too, where the hass object has one (the rig's).
            config = getattr(self.hass, "config", None)
            if config is not None and hasattr(config, "path"):
                try:
                    os.unlink(self.path)
                except FileNotFoundError:
                    pass

        def async_delay_save(self, data_func, delay=0):
            # Written ``delay`` seconds later (on the clock ``time.time`` reads:
            # the e2e rig's ``run_due_saves`` does it), or at the final write
            # of a normal stop; a crash loses it.
            self.hass.delayed_saves[self.key] = data_func
            if not hasattr(self.hass, "delayed_due"):
                self.hass.delayed_due = {}
            self.hass.delayed_due[self.key] = time.time() + delay

    mod("homeassistant.helpers.storage", Store=Store)
    mod("homeassistant.helpers.restore_state", ExtraStoredData=ExtraStoredData,
        RestoreEntity=RestoreEntity)
    mod("homeassistant.helpers.update_coordinator", CoordinatorEntity=CoordinatorEntity,
        DataUpdateCoordinator=object)
    mod("homeassistant.util")
    mod("homeassistant.util.dt", get_default_time_zone=lambda: datetime.UTC)


def _load_entity_package():
    pkg_name = "roomstat_e2e"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(_ROOT)]
    sys.modules[pkg_name] = pkg
    for name in ("climate", "binary_sensor", "sensor", "number"):
        spec = importlib.util.spec_from_file_location(f"{pkg_name}.{name}", _ROOT / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{pkg_name}.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{pkg_name}.climate"]


if not _HA_INSTALLED:
    _install_ha_stubs()
    _climate = _load_entity_package()
    # Commands are spaced in real time in production; tests send many in a
    # row and must not wait (test_trv_fallback.py covers the spacing).
    sys.modules["roomstat_e2e.climate_regulation"].COMMAND_PACER.spacing_s = 0.0
    _binary_sensor = sys.modules["roomstat_e2e.binary_sensor"]
    _sensor = sys.modules["roomstat_e2e.sensor"]
    _number = sys.modules["roomstat_e2e.number"]
else:  # pragma: no cover
    _climate = None
    _binary_sensor = None
    _sensor = None
    _number = None

e2e = pytest.mark.skipif(
    _HA_INSTALLED, reason="end-to-end stubs are only used when HA is not installed"
)

WINDOW = "binary_sensor.window"
PRESENCE = "binary_sensor.presence"
SUMMER = "input_boolean.summer_mode"
SCHEDULE = "input_select.room_schedule"
TRV = "climate.trv"


class _State:
    def __init__(self, state, attributes=None):
        self.state = state
        self.attributes = attributes or {}


class _Hass:
    def __init__(self):
        self.states_by_id: dict[str, _State] = {}
        self.states = types.SimpleNamespace(get=self.states_by_id.get)
        self.service_calls: list[tuple[str, str, dict]] = []
        self.services = types.SimpleNamespace(async_call=self._async_call)
        # When keep_tasks is True, created tasks are queued for drain_tasks()
        # instead of being discarded.
        self.keep_tasks = False
        self.tasks: list = []

    def set(self, entity_id, state, attributes=None):
        self.states_by_id[entity_id] = _State(state, attributes)

    async def _async_call(self, domain, service, service_data=None, blocking=False, **_):
        self.service_calls.append((domain, service, dict(service_data or {})))

    def async_create_task(self, coro, *args, **kwargs):
        if self.keep_tasks:
            self.tasks.append(coro)
        else:
            coro.close()


class _Entry:
    def __init__(self, options, entry_id="entry", title="Test"):
        self.entry_id = entry_id
        self.title = title
        self.data = {"source_entity_id": TRV}
        self.options = options

    def add_update_listener(self, _listener):
        return lambda: None


class _Coordinator:
    last_update_success = True

    def __init__(self):
        # No sensor data → regulation cycle stops at "waiting_for_sensors",
        # so no service calls are attempted.
        self.data = {"room_temp": None, "tado_internal_temp": None,
                     "tado_setpoint": None, "room_temp_ts": None}


_BASE_OPTIONS = {
    "comfort_target": 20.5,
    "eco_target": 18.5,
    "frost_protection_target": 5.0,
    "window_delay_s": 30,
    "window_close_delay_s": 0,
}


def _make_entity(options=None, *, window=True, presence=False, summer=False,
                 schedule=False, entry_id="entry", title="Test"):
    opts = dict(_BASE_OPTIONS)
    if window:
        opts["window_sensor_id"] = WINDOW
    if presence:
        opts["presence_sensor_id"] = PRESENCE
    if summer:
        opts["summer_mode_entity_id"] = SUMMER
    if schedule:
        opts["schedule_entity_id"] = SCHEDULE
    opts.update(options or {})
    ent = _climate.RoomstatClimate(
        coordinator=_Coordinator(), unique_id="u",
        config_entry=_Entry(opts, entry_id=entry_id, title=title),
    )
    ent.hass = _Hass()
    return ent


def _run(coro):
    return asyncio.run(coro)


def _event(state):
    return types.SimpleNamespace(data={"new_state": _State(state)})


def _fire_last_timer():
    """Run the most recent non-cancelled call_later callback."""
    pending = [c for c in _CALL_LATER if not c["cancelled"]]
    assert pending, "no timer scheduled"
    entry = pending[-1]
    entry["cancelled"] = True
    result = entry["callback"](None)
    if asyncio.iscoroutine(result):
        _run(result)


def _active_timers():
    return [c for c in _CALL_LATER if not c["cancelled"]]


def _settle(clock=None):
    """Let a change by hand settle (parameters.MANUAL_SETTLE_S): move the
    test clock past it (when the test has one) and run the cycle that was
    scheduled for then."""
    if clock is not None:
        clock.tick(sys.modules["roomstat_e2e.parameters"].MANUAL_SETTLE_S + 1.0)
    pending = [
        c for c in _CALL_LATER
        if not c["cancelled"]
        and getattr(c["callback"], "__name__", "") == "_async_settled_cycle"
    ]
    assert pending, "no settled cycle scheduled"
    entry = pending[-1]
    entry["cancelled"] = True
    _run(entry["callback"](None))


def set_time_zone(monkeypatch, tz: datetime.tzinfo) -> None:
    """Home Assistant's time zone from now on (``dt_util.get_default_time_zone``;
    UTC by default), as a change of the configured zone would; ``monkeypatch``
    puts the default back after the test."""
    monkeypatch.setattr(
        sys.modules["homeassistant.util.dt"], "get_default_time_zone", lambda: tz
    )


def reset_timers() -> None:
    """Forget all recorded call_later timers (call before/after each test),
    and a refresh after a command still pending (one per process, like the
    pacer)."""
    _CALL_LATER.clear()
    reg = sys.modules.get("roomstat_e2e.climate_regulation")
    if reg is not None:
        reg.COMMAND_REFRESHER.cancel()


async def _start(ent, *, last_state=None, extra=None):
    ent._stub_last_state = last_state
    ent._stub_last_extra = extra
    await ent.async_added_to_hass()


class _Extra:
    def __init__(self, data):
        self._data = data

    def as_dict(self):
        return self._data


def _restart_from(old, new):
    """Simulate HA persisting *old* and restoring it into *new*."""
    attrs = {
        "preset_mode": old.preset_mode,
        "temperature": old.native_target_temperature,
        "window_open_active": old._window_ctrl.is_active,
    }
    last_state = _State(old.hvac_mode.value, attrs)
    extra = _Extra(old.extra_restore_state_data.as_dict())
    _run(_start(new, last_state=last_state, extra=extra))


async def _select_preset(ent, preset):
    await ent.async_set_preset_mode(preset)



def drain_tasks(ent) -> None:
    """Run the tasks an entity queued via hass.async_create_task (keep_tasks)."""
    while ent.hass.tasks:
        _run(ent.hass.tasks.pop(0))
