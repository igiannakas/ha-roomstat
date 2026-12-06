"""Diagnostics support for Roomstat."""
from __future__ import annotations

import dataclasses
import enum
import re
import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import hotwater_options as hw_options
from .const import (
    CONF_EXTERNAL_TEMPERATURE_ENTITY_ID,
    CONF_FALLBACK_ENTITY_ID,
    CONF_PREFER_FALLBACK,
    CONF_SCHEDULE_ENTITY_ID,
    CONF_SOURCE_ENTITY_ID,
    CONF_SUMMER_MODE_ENTITY_ID,
    DOMAIN,
    HW_DATA_KEY,
    KIND_HOT_WATER,
)

TO_REDACT: list[str] = []

# The gas meter's absolute readings say what the household burns and when it is
# at home: the hot water diagnostics keep the intervals' derived figures and
# drop the readings themselves.
HW_TO_REDACT = ["readings", "from_m3", "to_m3"]
REDACTED = "**REDACTED**"
# A meter reading in a text (an activity line, a refusal): 27536.400 m³.
_READING_IN_TEXT = re.compile(r"\d+\.\d+ m³")


def _effective_entity_id(entry: ConfigEntry, key: str) -> str | None:
    """Options override config entry data."""
    return entry.options.get(key) or entry.data.get(key)


def _state_snapshot(hass: HomeAssistant, entity_id: str) -> dict[str, Any] | None:
    """Return a JSON-serializable snapshot of an entity state."""
    st = hass.states.get(entity_id)
    if st is None:
        return None

    return {
        "state": st.state,
        "attributes": dict(st.attributes),
        "last_changed": st.last_changed.isoformat(),
        "last_updated": st.last_updated.isoformat(),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    if config_entry.data.get(hw_options.CONF_KIND) == KIND_HOT_WATER:
        return await _async_hot_water_diagnostics(hass, config_entry)
    source_entity_id = config_entry.data.get(CONF_SOURCE_ENTITY_ID)
    ext_temp_id = _effective_entity_id(config_entry, CONF_EXTERNAL_TEMPERATURE_ENTITY_ID)

    summer_id = config_entry.options.get(CONF_SUMMER_MODE_ENTITY_ID)
    schedule_id = config_entry.options.get(CONF_SCHEDULE_ENTITY_ID)
    fallback_id = config_entry.options.get(CONF_FALLBACK_ENTITY_ID)

    selected_entities: list[str] = [
        eid
        for eid in [source_entity_id, fallback_id, ext_temp_id, summer_id, schedule_id]
        if eid
    ]

    # Proxy entities created by this config entry
    ent_reg = er.async_get(hass)
    proxy_entities: list[dict[str, Any]] = []
    for reg_entry in er.async_entries_for_config_entry(ent_reg, config_entry.entry_id):
        proxy_entities.append(
            {
                "entity_id": reg_entry.entity_id,
                "unique_id": reg_entry.unique_id,
                "platform": reg_entry.platform,
                "device_id": reg_entry.device_id,
                "disabled_by": reg_entry.disabled_by,
            }
        )

    return {
        "config_entry": {
            "entry_id": config_entry.entry_id,
            "title": config_entry.title,
            "data": async_redact_data(dict(config_entry.data), TO_REDACT),
            "options": async_redact_data(dict(config_entry.options), TO_REDACT),
        },
        "effective_selection": {
            "source_entity_id": source_entity_id,
            "fallback_entity_id": fallback_id,
            "prefer_fallback": bool(config_entry.options.get(CONF_PREFER_FALLBACK)),
            "external_temperature_entity_id": ext_temp_id,
            "summer_mode_entity_id": summer_id,
            "schedule_entity_id": schedule_id,
        },
        "proxy_entities": proxy_entities,
        "states": {eid: _state_snapshot(hass, eid) for eid in selected_entities},
        "autotune": _autotune_snapshot(hass, config_entry),
        "preheat": _preheat_snapshot(hass, config_entry),
        "valve_lookahead": _lookahead_snapshot(hass, config_entry),
        "comfort": _comfort_snapshot(hass, config_entry),
    }


def _comfort_snapshot(hass: HomeAssistant, config_entry: ConfigEntry) -> dict[str, Any] | None:
    """The comfort state (2.28.1): the state, its memory, why not heating."""
    coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    climate = getattr(coordinator, "climate_entity", None)
    if climate is None:
        return None
    return climate.comfort_state_diagnostics()


def _lookahead_snapshot(hass: HomeAssistant, config_entry: ConfigEntry) -> dict[str, Any] | None:
    """The valve look-ahead: on or not, what it learned and from which releases."""
    coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    climate = getattr(coordinator, "climate_entity", None)
    if climate is None:
        return None
    return {
        "enabled": climate.lookahead_enabled,
        "summary": climate.valve_lookahead_summary(),
        "state": climate._lookahead.to_dict(),
    }


def _preheat_snapshot(hass: HomeAssistant, config_entry: ConfigEntry) -> dict[str, Any] | None:
    """Preheat: its settings, the live decision and its saved state."""
    coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    climate = getattr(coordinator, "climate_entity", None)
    if climate is None:
        return None
    return climate.preheat_diagnostics()


def _autotune_snapshot(hass: HomeAssistant, config_entry: ConfigEntry) -> dict[str, Any] | None:
    """Auto-tune summary plus the full learned state (episodes, trims, votes)."""
    coordinator = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    climate = getattr(coordinator, "climate_entity", None)
    if climate is None:
        return None
    return {
        "summary": climate.autotune_summary(),
        "state": climate._autotuner.as_dict(),
    }


def _plain(value: Any) -> Any:
    """JSON-safe: enums by value, dataclasses and tuples as plain containers,
    keys as strings, anything else unknown as its text."""
    if isinstance(value, enum.Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _plain(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(_plain(k)): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _scrub(value: Any) -> Any:
    """The text of the report with every meter reading in it hidden."""
    if isinstance(value, str):
        return _READING_IN_TEXT.sub(f"{REDACTED} m³", value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _redact(report: dict[str, Any]) -> dict[str, Any]:
    return _scrub(async_redact_data(report, HW_TO_REDACT))


def _safe(label: str, make: Any) -> Any:
    """One block of the report: a failure in it is the block's content, never
    the report's."""
    try:
        return _plain(make())
    except Exception as err:  # noqa: BLE001 - diagnostics must always come back
        return {"error": f"{label}: {type(err).__name__}: {err}"}


async def _async_hot_water_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any]:
    """The hot water entry: its settings and entities, the controller's saved
    state, the burner observer, today's and the week's statistics, the gas
    model and what it is configured with.  Absolute meter readings are
    redacted."""
    manager = hass.data.get(HW_DATA_KEY)
    options = dict(config_entry.options)
    entity_ids = hw_options.entity_ids(options)
    ent_reg = er.async_get(hass)
    entities = [
        {
            "entity_id": reg_entry.entity_id,
            "unique_id": reg_entry.unique_id,
            "platform": reg_entry.platform,
            "device_id": reg_entry.device_id,
            "disabled_by": reg_entry.disabled_by,
        }
        for reg_entry in er.async_entries_for_config_entry(ent_reg, config_entry.entry_id)
    ]
    used = {
        key: {"entity_id": eid, "state": _state_snapshot(hass, eid)}
        for key, eid in entity_ids.items()
    }
    meter = used.get(hw_options.CONF_HW_GAS_METER)
    if meter is not None and meter["state"] is not None:
        # The helper's state is the meter reading itself.
        meter["state"] = {**meter["state"], "state": REDACTED}
    report: dict[str, Any] = {
        "config_entry": {
            "entry_id": config_entry.entry_id,
            "title": config_entry.title,
            "data": dict(config_entry.data),
            "options": options,
        },
        "entities_used": used,
        "entities_created": entities,
        "running": manager is not None,
    }
    if manager is None:
        return _redact(report)
    now = time.time()
    stats = manager.stats
    report.update({
        "started": bool(manager.started),
        "warnings": _safe("warnings", lambda: manager.controller_warnings()),
        "problem": _safe("problem", manager.problem_reason),
        "command_failures_in_a_row": manager.consecutive_command_failures,
        "last_command_error": getattr(manager, "_last_error", None),
        "meter_rejected": manager.meter_rejected,
        "controller_config": _safe("controller_config", lambda: manager.cfg),
        "controller": _safe("controller", manager.controller.to_dict),
        "observer_config": _safe("observer_config", lambda: manager.obs_cfg),
        "observer": _safe("observer", lambda: manager.observer.view(now)),
        "boiler_status": manager.boiler_status,
        "today": _safe("today", lambda: stats.today(now)),
        "week": _safe("week", lambda: stats.week(now)),
        "gas": {
            "config": _safe("gas_config", lambda: manager.gas_cfg),
            "factor": _safe("factor", lambda: stats.factor),
            "model": _safe("gas_model", stats.gas.to_dict),
        },
        "overlay_tally": _safe("overlay_tally", lambda: stats.overlay_tally(now)),
        "recent_runs": _safe("recent_runs", lambda: stats.runs()[-20:]),
        "recent_overlay_events": _safe("events", lambda: stats.events(20)),
        "activity_log": _safe("activity_log", manager.activity_log_lines),
    })
    return _redact(report)
