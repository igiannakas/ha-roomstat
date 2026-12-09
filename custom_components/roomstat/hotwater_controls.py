"""The hot water entry's binary sensors and buttons (design section 5.1).

- ``binary_sensor.roomstat_hot_water_calling``: on while a run of Roomstat's
  own is on (the Tado timer it set); heat that started outside Roomstat is
  observed, not "calling";
- ``binary_sensor.roomstat_hot_water_problem``: on while the sensors are
  stale, commands keep failing, the steps stalled or no reheat has come for
  12 hours; its ``reason`` says which;
- ``button.roomstat_hot_water_now`` and ``button.roomstat_hot_water_full_cycle_now``:
  a run now, as the services do (``roomstat.hot_water_run``).  A press that
  cannot start a run (one is on, or hot water is switched off) raises, so the
  frontend shows why;
- ``button.roomstat_hot_water_stop`` (2.28.7): stop the run of Roomstat's
  that is on, as ``roomstat.hot_water_stop`` does (handed back to Tado, not
  counted as a reheat; ``HotWaterController.stop_by_hand``).  Always
  available while the manager runs, like Now: a press with nothing of
  Roomstat's to stop (no run, a hand-back already on its way, heat someone
  else started, the owner's OFF in the Tado app) raises with the reason.
  The room card shows its own Stop control only while one would be taken
  (the water heater's ``run_can_stop``).
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .hotwater_base import DEVICE_HOT_WATER, HotWaterEntityBase, manager_of
from .hotwater_controller import RunKind


async def async_setup_hot_water_binary_sensors(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager = manager_of(hass)
    async_add_entities([HotWaterCallingSensor(manager, entry), HotWaterProblemSensor(manager, entry)])


async def async_setup_hot_water_buttons(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    manager = manager_of(hass)
    async_add_entities([
        HotWaterRunButton(manager, entry, full_cycle=False),
        HotWaterRunButton(manager, entry, full_cycle=True),
        HotWaterStopButton(manager, entry),
    ])


class HotWaterCallingSensor(HotWaterEntityBase, BinarySensorEntity):
    """Roomstat's own hot water command is on."""

    _attr_translation_key = "calling"

    def __init__(self, manager: Any, entry: ConfigEntry) -> None:
        super().__init__(manager, entry, DEVICE_HOT_WATER)
        self._attr_unique_id = f"{entry.entry_id}_calling"

    @property
    def is_on(self) -> bool:
        run = self.manager.controller.run
        return run is not None and run.kind != RunKind.OUTSIDE.value


class HotWaterProblemSensor(HotWaterEntityBase, BinarySensorEntity):
    """Something stops hot water control from working."""

    _attr_translation_key = "problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    # A change of the reason is a change of the problem, so it is recorded.

    def __init__(self, manager: Any, entry: ConfigEntry) -> None:
        super().__init__(manager, entry, DEVICE_HOT_WATER)
        self._attr_unique_id = f"{entry.entry_id}_problem"

    @property
    def is_on(self) -> bool:
        return self.manager.problem_reason() is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"reason": self.manager.problem_reason()}


class HotWaterRunButton(HotWaterEntityBase, ButtonEntity):
    """A hot water run now (a manual run, or a full cycle)."""

    def __init__(self, manager: Any, entry: ConfigEntry, *, full_cycle: bool) -> None:
        super().__init__(manager, entry, DEVICE_HOT_WATER)
        self._full_cycle = full_cycle
        key = "full_cycle_now" if full_cycle else "now"
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"

    async def async_press(self) -> None:
        started, reason = await self.manager.async_request_run(self._full_cycle)
        if not started:
            raise ServiceValidationError(
                f"Hot water run not started: {reason}", translation_domain=DOMAIN, translation_key="hw_run_refused",
                translation_placeholders={"reason": reason},
            )


class HotWaterStopButton(HotWaterEntityBase, ButtonEntity):
    """Stop the hot water run of Roomstat's that is on."""

    _attr_translation_key = "stop"

    def __init__(self, manager: Any, entry: ConfigEntry) -> None:
        super().__init__(manager, entry, DEVICE_HOT_WATER)
        self._attr_unique_id = f"{entry.entry_id}_stop"

    async def async_press(self) -> None:
        stopped, reason = await self.manager.async_stop_run()
        if not stopped:
            raise ServiceValidationError(
                f"Hot water not stopped: {reason}", translation_domain=DOMAIN,
                translation_key="hw_stop_refused", translation_placeholders={"reason": reason},
            )
