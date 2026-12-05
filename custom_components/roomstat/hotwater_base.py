"""What every hot water entity shares: its device and the manager's updates.

The hot water entry has four devices (all of the same config entry): the hot
water controller itself, the boiler statistics, the gas estimate and one
called plain "Roomstat" (the degree days).  Their names make the entity IDs
(``sensor.roomstat_boiler_starts_today``), so they are part of the interface.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN, HW_DATA_KEY

DEVICE_HOT_WATER = "hot_water"
DEVICE_BOILER = "boiler"
DEVICE_GAS = "gas"
DEVICE_ROOMSTAT = "roomstat"

_DEVICES = {
    DEVICE_HOT_WATER: ("Roomstat hot water", "Hot water controller"),
    DEVICE_BOILER: ("Roomstat boiler", "Boiler statistics"),
    DEVICE_GAS: ("Roomstat gas", "Gas estimate"),
    DEVICE_ROOMSTAT: ("Roomstat", "Degree days"),
}


def device_info(entry: ConfigEntry, device: str) -> DeviceInfo:
    """The device an entity of the hot water entry belongs to."""
    name, model = _DEVICES[device]
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_{device}")},
        name=name, manufacturer="Roomstat", model=model,
    )


def manager_of(hass: Any) -> Any:
    """The running hot water manager (set up before its platforms)."""
    return hass.data[HW_DATA_KEY]


class HotWaterEntityBase:
    """Mixin for the hot water entities: no polling, the manager says when to
    write the state, and the entity is available once the manager has started."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: Any, entry: ConfigEntry, device: str) -> None:
        self.manager = manager
        self._entry = entry
        self._attr_device_info = device_info(entry, device)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.manager.add_listener(self._handle_manager_update))

    def _handle_manager_update(self) -> None:
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return bool(self.manager.started)
