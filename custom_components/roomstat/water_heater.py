"""The hot water entity: ``water_heater.roomstat_hot_water``.

Its operation mode is ``auto`` (Roomstat runs the hot water) or ``off``
(Roomstat hands hot water back to Tado's own schedule once, which is set to
Off, and leaves it alone); its away mode is a vacation (no runs until
someone comes home, then a full cycle).  It has no target temperature: what
a run does is decided by the controller from the burner's pipes.

Its attributes carry the controller's state.  Home Assistant fires a state
change, and the recorder writes a row, for a change of the state or of *any*
attribute, recorded or not (``_unrecorded_attributes`` only keeps the
attribute blob out of the database).  So the attributes that move within a run
or with the clock (the draw gauge, the first burn so far, the store estimate)
are unrecorded *and* held: they are read again at most every
``VOLATILE_REFRESH_S`` and when the phase or the run changes, and the estimate
is rounded to half a degree.  The controller, the mode and the activity log are
saved by the manager's own Store (hotwater_entity.py), not with this entity:
the manager runs whether or not the entity is enabled.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.water_heater import WaterHeaterEntity, WaterHeaterEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .hotwater_base import DEVICE_HOT_WATER, HotWaterEntityBase, manager_of
from .hotwater_controller import MODE_AUTO, MODE_OFF, Phase
from .hotwater_schedule import next_full_cycle

# How often the attributes that move within a run are read again.
VOLATILE_REFRESH_S = 300.0
VOLATILE = ("run_first_burn_min", "fill_gauge_pct", "store_estimate_c")

# What changes within a run, or with the clock, or in a list: not recorded.
UNRECORDED = frozenset({
    "run_kind", "run_started", "run_first_burn_min", "fill_gauge_pct", "store_estimate_c",
    "run_first_burn_started_at", "run_full_cycle", "run_can_stop",
    "buffer_attempts_today", "last_tado_command", "tado_calls_today", "warnings",
})


def iso(ts: float | None) -> str | None:
    """A time as ISO 8601 in UTC (Home Assistant shows it in local time)."""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def minutes(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds / 60.0, 1)


def half_degrees(value: float | None) -> float | None:
    """A temperature to the nearest half degree (it drifts all day)."""
    return None if value is None else round(value * 2.0) / 2.0


def hot_water_attributes(manager: Any, now: float) -> dict[str, Any]:
    """The water heater's attributes (the design's WP7 list)."""
    ctl = manager.controller
    run = ctl.run if ctl.phase not in (Phase.IDLE, Phase.OFF, Phase.VACATION) else None
    last = ctl.last_reheat
    full_next = next_full_cycle(
        datetime.fromtimestamp(now, tz=manager.tz), ctl.last_full_cycle_ts, ctl.cfg,
        ctl.full_cycle_pending, ctl.next_run_ts)
    command = ctl.last_command
    stored = last.stored_kwh if last is not None else None
    return {
        "phase": ctl.phase.value,
        "phase_reason": ctl.phase_reason,
        "run_kind": run.kind if run is not None else None,
        "run_started": iso(run.started_ts) if run is not None else None,
        "run_first_burn_min": minutes(run.first_burn_s) if run is not None else None,
        # Fixed for the burn (it changes when the burn or the run does, not as
        # the burn goes on): the card works the minutes out from it.
        "run_first_burn_started_at": iso(ctl.run_first_burn_started_ts) if run is not None else None,
        "run_full_cycle": ctl.run_is_full_cycle if run is not None else None,
        # A run of Roomstat's is on that Stop would end (the card's Stop
        # control): it changes only with the phase, the run or its hand-back,
        # so it adds no row of its own.
        "run_can_stop": ctl.can_stop,
        "fill_gauge_pct": ctl.fill_gauge_pct(manager.observer.view(now)),
        "store_estimate_c": half_degrees(ctl.store_estimate_c(now)),
        # True from the end of any buffer run that saw a flame until the next
        # reheat that books an estimate: the cylinder may be hotter than the
        # estimate, up to its thermostat (60-65 °C).  Fixed between run ends
        # (recorded).
        "store_estimate_is_minimum": ctl.store_estimate_is_minimum,
        "last_reheat_at": iso(last.stopped_ts) if last is not None else None,
        "last_reheat_kind": last.kind if last is not None else None,
        "last_reheat_first_burn_min": minutes(last.first_burn_s) if last is not None else None,
        "last_reheat_stored_kwh": round(stored[1], 2) if stored else None,
        "last_reheat_stored_kwh_low": round(stored[0], 2) if stored else None,
        "last_reheat_stop_reason": (last.stop_reason.value if last is not None
                                    and last.stop_reason is not None else None),
        "last_reheat_gas_kwh": round(last.gas_kwh, 2) if last is not None and last.gas_kwh else None,
        "next_run_at": iso(ctl.next_run_ts),
        "next_run_early_from": iso(ctl.next_run_early_from_ts),
        "last_full_cycle_at": iso(ctl.last_full_cycle_ts),
        "next_full_cycle_at": iso(full_next.timestamp()) if full_next is not None else None,
        "full_cycle_pending": ctl.full_cycle_pending,
        # Runs that found the cylinder satisfied (no call, no flame): not
        # reheats, not faults (how often the cylinder's own thermostat says no).
        "satisfied_runs_today": ctl.satisfied_today,
        "last_satisfied_at": iso(ctl.last_satisfied_ts),
        "buffer_attempts_today": len(ctl.buffer_attempts_today),
        "buffer_lockout_until": iso(ctl.buffer_lockout_until),
        "last_tado_command": None if command is None else {
            "at": iso(command[0]), "action": command[1], "ok": command[2], "error": command[3],
            "outcome": command[4] if len(command) > 4 else None},
        "tado_calls_today": ctl.tado_calls_today,
        "fallback": "timed" if ctl.phase is Phase.TIMED else None,
        "warnings": manager.controller_warnings(now),
    }


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the hot water entity (the entry's manager is already built)."""
    async_add_entities([RoomstatHotWater(manager_of(hass), entry)])


class RoomstatHotWater(HotWaterEntityBase, WaterHeaterEntity):
    """The hot water controller as a water heater."""

    _attr_name = None
    _attr_icon = "mdi:water-boiler"
    # The native temperature API (HA 2026.11 deprecates ``_attr_temperature_unit``
    # and the other old names; they stop working in 2027.11, and a custom
    # integration providing one logs a warning at every start).  There is no
    # target or current temperature: the base's state attributes show None
    # for them, and min / max fall back to 110 / 140 °F in this unit.
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        WaterHeaterEntityFeature.OPERATION_MODE | WaterHeaterEntityFeature.AWAY_MODE
    )
    _attr_operation_list = [MODE_AUTO, MODE_OFF]
    _unrecorded_attributes = UNRECORDED

    def __init__(self, manager: Any, entry: ConfigEntry) -> None:
        super().__init__(manager, entry, DEVICE_HOT_WATER)
        self._attr_unique_id = f"{entry.entry_id}_water_heater"
        # (phase, run kind, run start), when read, the held values.
        self._held: tuple[tuple, float, dict[str, Any]] | None = None

    @property
    def current_operation(self) -> str:
        return self.manager.mode

    @property
    def is_away_mode_on(self) -> bool:
        return bool(self.manager.vacation)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = time.time()
        attrs = hot_water_attributes(self.manager, now)
        # What moves within a run is held between reads (see the docstring).
        key = (attrs["phase"], attrs["run_kind"], attrs["run_started"])
        held = self._held
        if held is None or key != held[0] or not 0.0 <= now - held[1] < VOLATILE_REFRESH_S:
            held = self._held = (key, now, {name: attrs[name] for name in VOLATILE})
        attrs.update(held[2])
        return attrs

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        await self.manager.async_set_mode(operation_mode)

    async def async_turn_away_mode_on(self) -> None:
        await self.manager.async_set_vacation(True)

    async def async_turn_away_mode_off(self) -> None:
        await self.manager.async_set_vacation(False)
