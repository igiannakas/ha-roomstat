"""The hot water services: ``roomstat.hot_water_run``,
``roomstat.hot_water_stop`` (2.28.7) and ``roomstat.add_gas_meter_reading``.

Registered once by the integration's ``async_setup`` (so they exist whether or
not the hot water entry is loaded); a call with no hot water entry running is
refused with a message that says so.  The work is the manager's
(hotwater_entity.py): ``async_request_run``, ``async_stop_run`` and
``async_add_gas_reading``.
"""
from __future__ import annotations

import logging
from datetime import datetime, tzinfo

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN, HW_DATA_KEY

_LOGGER = logging.getLogger(__name__)

SERVICE_HOT_WATER_RUN = "hot_water_run"
SERVICE_HOT_WATER_STOP = "hot_water_stop"
SERVICE_ADD_GAS_READING = "add_gas_meter_reading"

ATTR_FULL_CYCLE = "full_cycle"
ATTR_READING = "reading"
ATTR_AT = "at"
ATTR_FORCE = "force"

RUN_SCHEMA = vol.Schema({vol.Optional(ATTR_FULL_CYCLE, default=False): cv.boolean})
STOP_SCHEMA = vol.Schema({})
READING_SCHEMA = vol.Schema({
    vol.Required(ATTR_READING): vol.All(vol.Coerce(float), vol.Range(min=0, min_included=False)),
    vol.Optional(ATTR_AT): cv.datetime,
    vol.Optional(ATTR_FORCE, default=False): cv.boolean,
})


def _manager(hass: HomeAssistant):
    manager = hass.data.get(HW_DATA_KEY)
    if manager is None:
        raise ServiceValidationError(
            "The hot water controller is not set up.",
            translation_domain=DOMAIN, translation_key="hw_not_set_up",
        )
    return manager


async def _async_hot_water_run(call: ServiceCall) -> None:
    """Start a hot water run now (``full_cycle``: to 59-60 °C)."""
    manager = _manager(call.hass)
    started, reason = await manager.async_request_run(bool(call.data[ATTR_FULL_CYCLE]))
    if not started:
        raise ServiceValidationError(
            f"Hot water run not started: {reason}",
            translation_domain=DOMAIN, translation_key="hw_run_refused",
            translation_placeholders={"reason": reason},
        )


async def _async_hot_water_stop(call: ServiceCall) -> None:
    """Stop the hot water run of Roomstat's that is on (the Stop button)."""
    manager = _manager(call.hass)
    stopped, reason = await manager.async_stop_run()
    if not stopped:
        raise ServiceValidationError(
            f"Hot water not stopped: {reason}",
            translation_domain=DOMAIN, translation_key="hw_stop_refused",
            translation_placeholders={"reason": reason},
        )


def reading_timestamp(at: datetime | None, tz: tzinfo | None = None) -> float | None:
    """``at`` as a timestamp.  A time with no offset is Home Assistant's local
    time (``cv.datetime`` gives it naive, and ``.timestamp()`` would read it in
    the process's time zone: an hour out for half the year in the UK).  A time
    that happens twice at the clocks going back is read as its first
    occurrence, one that does not exist (the clocks going forward) as the
    time the clock then showed before the jump."""
    if at is None:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=tz or dt_util.get_default_time_zone(), fold=0)
    return at.timestamp()


async def _async_add_gas_reading(call: ServiceCall) -> None:
    """Record a reading of the gas meter (m³), now or at ``at``."""
    manager = _manager(call.hass)
    at: datetime | None = call.data.get(ATTR_AT)
    ok, text = await manager.async_add_gas_reading(
        float(call.data[ATTR_READING]), reading_timestamp(at, getattr(manager, "tz", None)),
        bool(call.data[ATTR_FORCE]),
    )
    if not ok:
        raise ServiceValidationError(
            text, translation_domain=DOMAIN, translation_key="hw_reading_rejected",
            translation_placeholders={"reason": text},
        )


def async_register_services(hass: HomeAssistant) -> None:
    """Register the services (safe to call again)."""
    if not hass.services.has_service(DOMAIN, SERVICE_HOT_WATER_RUN):
        hass.services.async_register(DOMAIN, SERVICE_HOT_WATER_RUN, _async_hot_water_run,
                                     schema=RUN_SCHEMA)
    if not hass.services.has_service(DOMAIN, SERVICE_HOT_WATER_STOP):
        hass.services.async_register(DOMAIN, SERVICE_HOT_WATER_STOP, _async_hot_water_stop,
                                     schema=STOP_SCHEMA)
    if not hass.services.has_service(DOMAIN, SERVICE_ADD_GAS_READING):
        hass.services.async_register(DOMAIN, SERVICE_ADD_GAS_READING, _async_add_gas_reading,
                                     schema=READING_SCHEMA)
