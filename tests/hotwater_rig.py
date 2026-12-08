"""A simulated house for the hot water entry's end-to-end tests.

Not a test module.  ``Rig`` runs the real ``HotWaterManager`` and the real
water heater entity (``roomstat_e2e.hotwater_entity`` / ``water_heater``) on
the stub Home Assistant of ``tests/ha_harness.py`` with

- a wall clock the test moves (``time.time``), and the manager's 60-s tick and
  watchdog called at every minute the clock passes;
- state objects for the boiler's flow and return sensors, the presence and
  arrival entities, the zones' heating % and the gas meter, with the state
  change and state report events HA would fire;
- a simulated Tado water heater: ``tado.set_water_heater_timer`` makes it show
  heat until the timer ends, ``water_heater.set_operation_mode auto`` ends the
  overlay, and a call can be made to fail;
- fake Roomstat rooms (a thermostat object with the regulator's last result,
  a heating sensor) the manager finds through ``hass.data``;
- the recorded pipes of 4-5 Dec 2026 (``Rig.replay``), fed report by report
  exactly as Home Assistant would deliver them.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import tempfile
import types
from bisect import bisect_right
from collections.abc import Callable

import tests.ha_harness  # noqa: F401  (installs the stub Home Assistant)
from tests.ha_harness import require_loop_safe
from tests.hotwater_replay import DAY_FIXTURE, recording
from tests.tado_plant import Clock
from tests.test_repairs import _install_stubs as _install_repairs_stubs

_install_repairs_stubs()

import importlib  # noqa: E402

hw_options = importlib.import_module("roomstat_e2e.hotwater_options")
hw_entity = importlib.import_module("roomstat_e2e.hotwater_entity")
water_heater = importlib.import_module("roomstat_e2e.water_heater")
const = importlib.import_module("roomstat_e2e.const")
controller_mod = importlib.import_module("roomstat_e2e.hotwater_controller")
climate_regulation = importlib.import_module("roomstat_e2e.climate_regulation")
repairs = importlib.import_module("roomstat_e2e.repairs")

WATER_HEATER = "water_heater.hot_water"
OVERLAY = "binary_sensor.hot_water_overlay"
FLOW = "sensor.boiler_flow"
RETURN = "sensor.boiler_return"
PRESENCE = "input_boolean.home_master"
ARRIVAL = "sensor.home_eta_expected_home"
CLOSE = "binary_sensor.home_eta_someone_close_to_home"
OUTDOOR = "sensor.outdoor_temperature"
GAS_METER = "input_number.gas_meter"
ENTRY_ID = "hw1"

DEFAULT_ENTITIES = {
    hw_options.CONF_HW_WATER_HEATER: WATER_HEATER,
    hw_options.CONF_HW_FLOW: FLOW,
    hw_options.CONF_HW_RETURN: RETURN,
    hw_options.CONF_HW_PRESENCE: PRESENCE,
    hw_options.CONF_HW_ARRIVAL: ARRIVAL,
    hw_options.CONF_HW_CLOSE: CLOSE,
    hw_options.CONF_HW_OUTDOOR: OUTDOOR,
    hw_options.CONF_HW_GAS_METER: GAS_METER,
}


def utc(day: int, h: int = 0, m: int = 0, s: float = 0.0, month: int = 12) -> float:
    return dt.datetime(2026, month, day, h, m, tzinfo=dt.UTC).timestamp() + s


class _State:
    def __init__(self, state, attributes, ts):
        self.state = str(state)
        self.attributes = attributes or {}
        stamp = dt.datetime.fromtimestamp(ts, dt.UTC)
        self.last_updated = stamp
        self.last_reported = stamp
        self.last_changed = stamp


class _Event:
    def __init__(self, entity_id, old, new):
        self.data = {"entity_id": entity_id, "old_state": old, "new_state": new}


class _Tracker:
    def __init__(self, kind, ids, callback):
        self.kind, self.ids, self.callback = kind, set(ids), callback


class _RegEntry:
    def __init__(self, entity_id, device_id=None, disabled_by=None):
        self.entity_id = entity_id
        self.domain = entity_id.split(".")[0]
        self.device_id = device_id
        self.disabled_by = disabled_by


class _Registry:
    def __init__(self):
        self.entries: dict[str, _RegEntry] = {}

    def async_get(self, entity_id):
        return self.entries.get(entity_id)

    def entries_for_device(self, device_id):
        return [e for e in self.entries.values() if e.device_id == device_id]


class FakeHass:
    def __init__(self, clock: Clock):
        self.clock = clock
        self.is_running = True
        self.data: dict = {}
        self.issues: dict = {}
        self.notifications: dict = {}
        self.store_data: dict = {}
        self.store_versions: dict = {}
        self.delayed_saves: dict = {}
        self.delayed_due: dict = {}
        self.stop_listeners: list = []
        self.later: list[dict] = []
        self.bus = types.SimpleNamespace(async_listen_once=self._listen_once)
        self.service_calls: list[tuple[float, str, str, dict]] = []
        self.trackers: list[_Tracker] = []
        self.intervals: list[tuple[Callable, float]] = []
        self.tasks: list[asyncio.Future] = []
        self.entity_registry = _Registry()
        self._states: dict[str, _State] = {}
        self._rooms: list = []
        self.states = types.SimpleNamespace(get=self._states.get)
        self.registered: dict[tuple[str, str], tuple] = {}
        self.services = types.SimpleNamespace(
            async_call=self._call, async_register=self._register, has_service=self._has_service)
        self.config_entries = types.SimpleNamespace(
            async_entries=self._entries, async_get_entry=self._get_entry,
            async_update_entry=self._update_entry, async_reload=self._reload,
            async_forward_entry_setups=self._noop, async_unload_platforms=self._unload)
        self.entries: dict[str, object] = {}
        self.reloads: list[str] = []
        self.on_call: Callable[[str, str, dict], None] | None = None
        self.call_error: Exception | None = None
        self.call_failures_left = 0
        self.refresh_error: Exception | None = None
        # The configuration directory (Store files on disk: a newer save is
        # copied aside as a file) and the unit system.
        self.config_dir: str | None = None
        self.config = types.SimpleNamespace(
            path=self._config_path, units=types.SimpleNamespace(temperature_unit="°C"))

    def _config_path(self, *parts: str) -> str:
        if self.config_dir is None:            # made on first use only
            self.config_dir = tempfile.mkdtemp(prefix="roomstat_hw_")
        return os.path.join(self.config_dir, *parts)

    async def async_add_executor_job(self, func, *args):
        """As Home Assistant's (run here, in the test's thread)."""
        return func(*args)

    def write_storage_file(self, key: str, major: int, minor: int, data) -> None:
        """A Store file on disk as Home Assistant writes it, and the stub
        Store's view of it (so a load raises for a newer major version)."""
        path = self.config.path(".storage", key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"version": major, "minor_version": minor, "key": key, "data": data},
                      handle)
        self.store_data[key] = json.dumps(data)
        self.store_versions[key] = (major, minor)

    # -- core ----------------------------------------------------------------
    def _listen_once(self, event_type, listener):
        """``bus.async_listen_once``: only the stop event is simulated."""
        require_loop_safe(listener, "bus.async_listen_once")
        item = (event_type, listener)
        self.stop_listeners.append(item)
        return lambda: self.stop_listeners.remove(item) if item in self.stop_listeners else None

    def call_later(self, hass, delay, callback):
        """``async_call_later``: fired by the rig's clock (``fire_later``)."""
        require_loop_safe(callback, "async_call_later")
        item = {"due": self.clock.now + delay, "callback": callback, "cancelled": False}
        self.later.append(item)

        def cancel():
            item["cancelled"] = True

        return cancel

    def next_later(self) -> float | None:
        live = [i["due"] for i in self.later if not i["cancelled"]]
        return min(live) if live else None

    async def fire_later(self) -> None:
        for item in sorted(self.later, key=lambda i: i["due"]):
            if not item["cancelled"] and item["due"] <= self.clock.now:
                item["cancelled"] = True
                await item["callback"](None)
        self.later[:] = [i for i in self.later if not i["cancelled"]]

    def run_due_saves(self) -> None:
        """The delayed saves whose delay has passed on the rig's clock are
        written, as Home Assistant's timer does."""
        for key in [k for k, due in self.delayed_due.items() if due <= self.clock.now]:
            func = self.delayed_saves.pop(key, None)
            self.delayed_due.pop(key, None)
            if func is not None:
                self.store_data[key] = json.dumps(func())

    def final_write(self) -> None:
        """Home Assistant's final write at a normal stop: every pending
        delayed save is written now."""
        for key, func in list(self.delayed_saves.items()):
            self.store_data[key] = json.dumps(func())
        self.delayed_saves.clear()
        self.delayed_due.clear()

    async def fire_stop(self) -> None:
        """``EVENT_HOMEASSISTANT_STOP``: the listeners run (a coroutine
        function as a task Home Assistant waits for), then the final write."""
        for event_type, listener in list(self.stop_listeners):
            if event_type == "homeassistant_stop":
                result = listener(types.SimpleNamespace(event_type=event_type, data={}))
                if asyncio.iscoroutine(result):
                    await result
        self.final_write()

    def async_create_task(self, coro, *args, **kwargs):
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(task)
        return task

    async def settle(self) -> None:
        """Let every task the manager created run to its end."""
        for _ in range(100):
            pending = [t for t in self.tasks if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
        self.tasks[:] = [t for t in self.tasks if not t.done()]

    async def _call(self, domain, service, data=None, blocking=False, **_):
        self.service_calls.append((self.clock.now, domain, service, dict(data or {})))
        if domain == "homeassistant" and self.refresh_error is not None:
            raise self.refresh_error
        if self.call_failures_left > 0 and domain != "homeassistant":
            self.call_failures_left -= 1
            raise self.call_error or RuntimeError("the call failed")
        if self.on_call is not None:
            self.on_call(domain, service, dict(data or {}))

    def _register(self, domain, service, handler, schema=None):
        self.registered[(domain, service)] = (handler, schema)

    def _has_service(self, domain, service):
        return (domain, service) in self.registered

    async def _noop(self, *a, **k):
        return None

    async def _unload(self, *a, **k):
        return True

    async def _reload(self, entry_id):
        self.reloads.append(entry_id)

    def _entries(self, domain=None):
        return list(self.entries.values())

    def _get_entry(self, entry_id):
        return self.entries.get(entry_id)

    def _update_entry(self, entry, *, data=None, options=None, **_):
        if data is not None:
            entry.data = data
        if options is not None:
            entry.options = options
        return True

    # -- states and events ---------------------------------------------------
    def put(self, entity_id, state, attributes=None, *, register=True):
        """Set a state without an event."""
        self._states[entity_id] = _State(state, attributes, self.clock.now)
        if register and entity_id not in self.entity_registry.entries:
            self.entity_registry.entries[entity_id] = _RegEntry(entity_id)

    def remove(self, entity_id):
        self._states.pop(entity_id, None)
        self.entity_registry.entries.pop(entity_id, None)

    def emit(self, entity_id, state, attributes=None):
        """Set a state and fire what HA fires: a state change for a new value
        or attributes, a state report for the same value."""
        old = self._states.get(entity_id)
        new = _State(state, attributes if attributes is not None
                     else (old.attributes if old else {}), self.clock.now)
        changed = old is None or old.state != new.state or old.attributes != new.attributes
        self._states[entity_id] = new
        if entity_id not in self.entity_registry.entries:
            self.entity_registry.entries[entity_id] = _RegEntry(entity_id)
        kind = "change" if changed else "report"
        for tracker in list(self.trackers):
            if tracker.kind == kind and entity_id in tracker.ids:
                tracker.callback(_Event(entity_id, old, new))

    def track(self, kind):
        def register(hass, ids, callback):
            # As Home Assistant would run it: anything that is neither a
            # @callback nor a coroutine function goes to an executor thread.
            require_loop_safe(callback, f"async_track_state_{kind}_event")
            tracker = _Tracker(kind, ids if not isinstance(ids, str) else [ids], callback)
            self.trackers.append(tracker)
            return lambda: self.trackers.remove(tracker) if tracker in self.trackers else None
        return register

    def interval(self, hass, callback, every):
        require_loop_safe(callback, "async_track_time_interval")
        item = (callback, every.total_seconds())
        self.intervals.append(item)
        return lambda: self.intervals.remove(item) if item in self.intervals else None


class Rig:
    """The house.  Build with ``await Rig.create(monkeypatch)``."""

    def __init__(self, monkeypatch, *, start: float, options: dict | None = None,
                 entities: dict | None = None):
        self.monkeypatch = monkeypatch
        self.clock = Clock(monkeypatch, start)
        self.hass = FakeHass(self.clock)
        self.tz = dt.UTC
        opts = {**hw_options.default_options(), **(entities or DEFAULT_ENTITIES), **(options or {})}
        self.entry = types.SimpleNamespace(
            entry_id=ENTRY_ID, title="Hot water", data={hw_options.CONF_KIND: hw_options.KIND_HOT_WATER},
            options=opts, disabled_by=None, unload_callbacks=[],
            add_update_listener=lambda listener: (lambda: None),
            async_on_unload=lambda f: None)
        self.hass.entries[ENTRY_ID] = self.entry
        monkeypatch.setattr(hw_entity, "async_track_state_change_event", self.hass.track("change"))
        monkeypatch.setattr(hw_entity, "async_track_state_report_event", self.hass.track("report"))
        monkeypatch.setattr(hw_entity, "async_track_time_interval", self.hass.interval)
        monkeypatch.setattr(climate_regulation, "async_call_later", self.hass.call_later)
        self.manager = None
        self.entity = None
        # The manager's monotonic clock: it moves with the wall clock unless a
        # test steps the wall clock by itself (``jump_wall``, as a machine
        # setting its clock from the network does).
        self.mono_offset = 1_000_000.0 - start
        self.activity_sensor = types.SimpleNamespace(
            hass=self.hass, pending_line=None, written=[],
            async_write_ha_state=lambda: self.activity_sensor.written.append(
                self.activity_sensor.pending_line))
        # The Tado zone.
        self.own_on = False
        self.timer_end: float | None = None
        self.outside = False
        self.heater_attributes: dict = {}
        self.hass.on_call = self._tado_call
        # A call that lands and does nothing (``swallow_calls``: how many), the
        # zone gone unavailable, the overlay sensor missing.
        self.swallow_calls = 0
        # The cloud's lag: a call lands (the zone heats) but Home Assistant
        # shows it ``state_lag_s`` later and ignores ``update_entity`` meanwhile
        # (``never_shows``: not at all).
        self.state_lag_s: float | None = None
        self.never_shows = False
        self.heater_unavailable = False
        self.overlay_present = True
        self.rooms: dict[str, types.SimpleNamespace] = {}

    # -- building ------------------------------------------------------------
    @classmethod
    async def create(cls, monkeypatch, *, start: float, options=None, entities=None,
                     pipes=(55.0, 50.0), start_entity=True):
        """``start_entity``: add the water heater entity and start the manager
        (False: built and loaded only; call ``build()`` later)."""
        rig = cls(monkeypatch, start=start, options=options, entities=entities)
        rig.populate(pipes)
        await rig.build(start_entity=start_entity)
        return rig

    def populate(self, pipes=(55.0, 50.0)) -> None:
        h = self.hass
        h.put(FLOW, pipes[0], {"unit_of_measurement": "°C"})
        h.put(RETURN, pipes[1], {"unit_of_measurement": "°C"})
        h.put(WATER_HEATER, "auto", dict(self.heater_attributes))
        device = "tado_device"
        h.entity_registry.entries[WATER_HEATER].device_id = device
        h.put(OVERLAY, "off", {"termination": None})
        h.entity_registry.entries[OVERLAY].device_id = device
        h.put(PRESENCE, "on")
        h.put(ARRIVAL, "unknown")
        h.put(CLOSE, "off")
        h.put(OUTDOOR, "6.0")
        h.put(GAS_METER, "1000.0")

    def mono(self) -> float:
        """The manager's monotonic clock (see ``jump_wall``)."""
        return self.clock.now + self.mono_offset

    def jump_wall(self, seconds: float) -> None:
        """The wall clock steps by ``seconds`` (either way) and the
        monotonic clock does not."""
        self.clock.now += seconds
        self.mono_offset -= seconds

    async def build(self, *, start_entity=True) -> None:
        self.manager = hw_entity.HotWaterManager(self.hass, self.entry)
        self.manager.monotonic = self.mono
        self.manager.activity_entity = self.activity_sensor
        await self.manager.async_load_store()
        self.hass.data[const.HW_DATA_KEY] = self.manager
        self.entity = water_heater.RoomstatHotWater(self.manager, self.entry)
        self.entity.hass = self.hass
        self.entity.entity_id = "water_heater.roomstat_hot_water"
        if start_entity:
            # As the entry's setup does: the entity is added, then the manager
            # (the entry's, not the entity's) starts from its own Store.
            await self.entity.async_added_to_hass()
            await self.manager.async_start()
            await self.hass.settle()

    async def service(self, name: str, data: dict | None = None):
        """Call one of the entry's services as Home Assistant does (schema
        first, then the handler on the real manager)."""
        hotwater_services = importlib.import_module("roomstat_e2e.hotwater_services")
        hotwater_services.async_register_services(self.hass)
        handler, schema = self.hass.registered[("roomstat", name)]
        core = importlib.import_module("homeassistant.core")
        call = core.ServiceCall(self.hass, "roomstat", name, schema(data or {}))
        result = await handler(call)
        await self.hass.settle()
        return result

    async def platforms(self) -> dict[str, object]:
        """Set up the sensor, binary sensor and button platforms of the entry
        (as Home Assistant does) and add their entities; returns them by
        unique ID (the water heater too)."""
        found: list = []
        self.platform_of = {}
        for name in ("sensor", "binary_sensor", "button"):
            module = importlib.import_module(f"roomstat_e2e.{name}")
            added: list = []
            await module.async_setup_entry(self.hass, self.entry, added.extend)
            for entity in added:
                self.platform_of[entity._attr_unique_id] = name
            found.extend(added)
        for entity in found:
            entity.hass = self.hass
            await entity.async_added_to_hass()
        self.platform_of[self.entity._attr_unique_id] = "water_heater"
        self.entities = {e._attr_unique_id: e for e in [*found, self.entity]}
        return self.entities

    async def restart(self):
        """The entry is reloaded (an options change): the unload saves, a new
        manager starts."""
        await self.manager.async_stop()
        self.hass.trackers.clear()
        self.hass.intervals.clear()
        self.hass.stop_listeners.clear()
        await self.build()

    async def ha_restart(self):
        """A normal Home Assistant stop and start: the stop event runs its
        listeners, the final write flushes the pending delayed saves, the
        entry is NOT unloaded (Home Assistant does not unload entries at
        shutdown), a new manager starts."""
        await self.hass.fire_stop()
        self.hass.trackers.clear()
        self.hass.intervals.clear()
        self.hass.stop_listeners.clear()
        await self.build()

    async def crash(self):
        """Home Assistant dies: only what was really saved is there: the saves
        that were written (delayed ones whose delay had passed included).  No
        unload, no stop event, no final write."""
        self.hass.run_due_saves()
        self.hass.delayed_saves.clear()
        self.hass.delayed_due.clear()
        self.hass.trackers.clear()
        self.hass.intervals.clear()
        self.hass.stop_listeners.clear()
        await self.build()

    # -- the Tado zone -------------------------------------------------------
    def _tado_call(self, domain, service, data):
        if domain == "homeassistant" and (self.state_lag_s is not None or self.never_shows):
            return          # the refresh does not hurry a lagging cloud
        if self.swallow_calls > 0:
            self.swallow_calls -= 1
            return
        if (domain, service) == ("tado", "set_water_heater_timer"):
            h, m, s = (int(x) for x in data["time_period"].split(":"))
            self.own_on = True
            self.timer_end = self.clock.now + h * 3600 + m * 60 + s
            if self.never_shows:
                return
            if self.state_lag_s is not None:
                self.hass.call_later(self.hass, self.state_lag_s, self._show_late)
                return
        elif (domain, service) == ("water_heater", "set_operation_mode"):
            assert data["operation_mode"] == "auto"
            self.own_on = False
            self.timer_end = None
            # Handing back ends an overlay that is still shown from outside too.
            self.outside = False
            self.outside_manual = False
        self._show_heater(emit=False)

    async def _show_late(self, _now) -> None:
        self._show_heater(emit=True)

    def _heat(self) -> bool:
        return self.own_on or self.outside

    def _show_heater(self, *, emit: bool) -> None:
        state = "heat" if self._heat() else "auto"
        if self.heater_unavailable:
            state = "unavailable"
        attrs = dict(self.heater_attributes)
        # The overlay sensor first: a state change of the heater makes the
        # manager read it.
        termination = None
        if self._heat():
            termination = "MANUAL" if self.outside_manual and not self.own_on else "TIMER"
        if self.overlay_present:
            self.hass.put(OVERLAY, "on" if self._heat() else "off", {"termination": termination})
        if emit:
            self.hass.emit(WATER_HEATER, state, attrs)
        else:
            self.hass.put(WATER_HEATER, state, attrs)

    outside_manual = False

    def set_zone_available(self, available: bool) -> None:
        """The Tado hot water entity goes unavailable (a call to it is then
        not sent at all) or comes back."""
        self.heater_unavailable = not available
        self._show_heater(emit=True)

    def set_outside(self, on: bool, *, manual: bool = False) -> None:
        """Heat that is not ours (the schedule, the app): an overlay."""
        self.outside = on
        self.outside_manual = manual and on
        self._show_heater(emit=True)

    # -- calls ---------------------------------------------------------------
    def calls(self, domain=None, service=None, *, since=None):
        return [(t, d, s, data) for t, d, s, data in self.hass.service_calls
                if (domain is None or d == domain) and (service is None or s == service)
                and (since is None or t >= since)]

    def starts(self):
        return self.calls("tado", "set_water_heater_timer")

    def stops(self):
        return self.calls("water_heater", "set_operation_mode")

    # -- time ----------------------------------------------------------------
    async def advance_to(self, ts: float) -> None:
        """Move the clock to ``ts``, calling the 60-s tick and watchdog at
        every full minute on the way (and ending a Tado timer that ran out)."""
        while True:
            minute = (self.clock.now // 60 + 1) * 60
            later = self.hass.next_later()
            nxt = minute if later is None or later > minute else max(later, self.clock.now)
            if nxt > ts:
                break
            self.clock.now = nxt
            self.hass.run_due_saves()
            await self.hass.fire_later()
            if nxt == minute:
                await self._minute()
        self.clock.now = ts
        self.hass.run_due_saves()
        await self.hass.fire_later()

    async def _minute(self) -> None:
        if self.timer_end is not None and self.clock.now >= self.timer_end:
            self.own_on = False
            self.timer_end = None
            self._show_heater(emit=True)
        for callback, _every in list(self.hass.intervals):
            await callback(None)
        await self.hass.settle()

    async def advance(self, seconds: float) -> None:
        await self.advance_to(self.clock.now + seconds)

    # -- inputs --------------------------------------------------------------
    async def pipes(self, flow, ret, *, at=None):
        """A flow and a return report (the sensors report together)."""
        if at is not None:
            await self.advance_to(at)
        self.hass.emit(FLOW, flow)
        self.hass.emit(RETURN, ret)
        await self.hass.settle()

    async def burn(self, seconds, *, flow=62.0, ret=48.0, step=10.0):
        """A burn: the pipes hot and diverging for ``seconds``, reporting every
        ``step`` s."""
        end = self.clock.now + seconds
        while self.clock.now < end:
            await self.advance_to(min(self.clock.now + step, end))
            self.hass.emit(FLOW, flow)
            self.hass.emit(RETURN, ret)
            await self.hass.settle()

    async def cool(self, seconds, *, flow=40.0, ret=39.0, step=30.0):
        await self.burn(seconds, flow=flow, ret=ret, step=step)

    async def set(self, entity_id, state, attributes=None):
        self.hass.emit(entity_id, state, attributes)
        await self.hass.settle()

    # -- rooms ---------------------------------------------------------------
    def add_room(self, name: str):
        """A Roomstat room the manager can find: its entry, thermostat object
        and heating sensor."""
        entry_id = f"room_{name}"
        heating = f"sensor.{name}_heating"
        climate = types.SimpleNamespace(
            entity_id=f"climate.{name}", last_regulation=None,
            native_current_temperature=19.5, native_target_temperature=20.0)
        coordinator = types.SimpleNamespace(climate_entity=climate, data={})
        entry = types.SimpleNamespace(
            entry_id=entry_id, title=name, data={"source_entity_id": f"climate.{name}_trv"},
            options={const.CONF_HEATING_POWER_ENTITY_ID: heating})
        self.hass.entries[entry_id] = entry
        self.hass.data.setdefault(const.DOMAIN, {})[entry_id] = coordinator
        self.hass.put(heating, "0")
        self.hass.put(climate.entity_id, "heat")
        self.rooms[name] = types.SimpleNamespace(climate=climate, heating=heating, entry=entry)
        return self.rooms[name]

    def room_mode(self, name, mode, *, full_push=False, silent=False):
        room = self.rooms[name]
        room.climate.last_regulation = types.SimpleNamespace(mode=mode, full_push=full_push)
        self._room_events = getattr(self, "_room_events", 0) + 1
        if not silent:
            self.hass.emit(room.climate.entity_id, "heat", {"n": self._room_events})

    async def room_heating(self, name, pct):
        self.hass.emit(self.rooms[name].heating, str(pct))
        await self.hass.settle()

    # -- the recorded day ----------------------------------------------------
    async def replay(self, start: float, end: float, *, outside: bool = True,
                     fixture: str = DAY_FIXTURE) -> None:
        """Feed the recorded pipes from ``start`` to ``end`` through the
        manager (``start`` already built; the rig's clock is at ``start``).

        Every recorded report, the rooms' regulator modes (the living room's,
        or every room's where the fixture has ``room_modes``), every zone's
        heating % and (``outside``) the old schedule's windows arrive as the
        events HA would fire, with the 60-s tick between them."""
        rec = recording(60.0, fixture)
        events: list[tuple[float, int, str, object]] = []
        for t, kind, value in rec.reports:
            events.append((t, 1, "pipe", (kind, value)))
        for room, rows in _room_modes(rec).items():
            for t, mode in rows:
                events.append((t, 0, "mode", (room, mode)))
        for room, (times, values) in rec._zones.items():
            for t, v in zip(times, values, strict=True):
                events.append((t, 0, "zone", (room, v)))
        if outside:
            for a, b, _why in rec.hot_water_on:
                events.append((a, 0, "outside", True))
                events.append((b, 0, "outside", False))
        events.sort(key=lambda e: (e[0], e[1]))
        for t, _order, kind, payload in events:
            if t <= start or t > end:
                continue
            await self.advance_to(t)
            if kind == "pipe":
                self.hass.emit(FLOW if payload[0] == "f" else RETURN, payload[1])
            elif kind == "mode":
                self.room_mode(*payload)
            elif kind == "zone":
                self.hass.emit(self.rooms[payload[0]].heating, str(payload[1]))
            else:
                self.set_outside(payload)
            await self.hass.settle()
        await self.advance_to(end)

    def prime_recording(self, start: float, *, outside: bool = True,
                        fixture: str = DAY_FIXTURE) -> None:
        """The states at ``start`` of the recorded day (no events): the pipes'
        last reports, the zones, the rooms' modes, the old window."""
        rec = recording(60.0, fixture)
        last = {"f": None, "r": None}
        for t, kind, value in rec.reports:
            if t <= start:
                last[kind] = value
        self.hass.put(FLOW, last["f"])
        self.hass.put(RETURN, last["r"])
        for name in ("living", "master", "second", "study"):
            if name not in self.rooms:
                self.add_room(name)
            times, values = rec._zones[name]
            i = bisect_right(times, start) - 1
            self.hass.put(self.rooms[name].heating, str(values[i] if i >= 0 else 0))
        for room, rows in _room_modes(rec).items():
            mode = None
            for t, m in rows:
                if t <= start:
                    mode = m
            if mode is not None:
                self.room_mode(room, mode, silent=True)
        if outside:
            self.outside = rec.call_at(start)
            self._show_heater(emit=False)


def _room_modes(rec) -> dict[str, list]:
    """Each room's recorded regulator modes: the fixture's ``room_modes``,
    or the living room's alone (the 4-5 Dec recording)."""
    modes = rec.data.get("room_modes")
    if isinstance(modes, dict):
        return modes
    return {"living": rec.living_modes}
