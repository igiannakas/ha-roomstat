"""The hot water entry's settings: keys, defaults, ranges and the form's checks.

HA-free: this module imports only parameters.py and hotwater_schedule.py, so
the tests load it on its own.  ``const.py`` re-exports the two keys that name
the entry kind.

The hot water controller is one config entry beside the rooms (``kind`` =
``hot_water`` in its data, unique ID ``hot_water``).  Everything it is set up
with lives in its options under ``hw_`` keys.  ``config_from_options`` turns
them into the controller's ``HotWaterConfig`` and the gas model's
``GasModelConfig``: a missing, non-numeric or out-of-range value keeps its
default (the options flow enforces the ranges; this guards against a
hand-edited entry), exactly as ``preheat.config_from_options`` does.

Owner decisions that shape the defaults (hot water design, decisions.md):
the buffer lockout is 30 minutes (so ``hw_buffer_lockout_min``, not hours),
the weekly full cycle runs on Sunday's 07:00 run, away mode keeps every run
and adds an arrival run, and the gas meter calibration keeps its minimum
span (a gas hob is used, so a reading span includes cooking).
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .hotwater_schedule import parse_anchor
from .parameters import GasModelConfig, HotWaterConfig

# The entry kind (config entry data) and its single unique ID.
CONF_KIND = "kind"
KIND_ROOM = "room"
KIND_HOT_WATER = "hot_water"
HW_UNIQUE_ID = "hot_water"
# Where the running hot water manager is kept in ``hass.data`` (the rooms' coordinators are under
# ``hass.data[DOMAIN][entry_id]``; the manager is not one of them).
HW_DATA_KEY = "roomstat_hot_water"
HW_TITLE = "Hot water"

# Entities.
CONF_HW_WATER_HEATER = "hw_water_heater_entity_id"
CONF_HW_FLOW = "hw_flow_entity_id"
CONF_HW_RETURN = "hw_return_entity_id"
CONF_HW_PRESENCE = "hw_presence_entity_id"
CONF_HW_ARRIVAL = "hw_arrival_entity_id"
CONF_HW_CLOSE = "hw_close_entity_id"
CONF_HW_OUTDOOR = "hw_outdoor_entity_id"
CONF_HW_GAS_METER = "hw_gas_meter_entity_id"
# The stored list of extra zones (heating % sensor, circuit select); the form
# offers one through the two fields below.
CONF_HW_EXTRA_ZONES = "hw_extra_zones"
CONF_HW_EXTRA_HEATING = "hw_extra_zone_heating_entity_id"
CONF_HW_EXTRA_CIRCUIT = "hw_extra_zone_circuit_entity_id"
EXTRA_ZONE_HEATING = "heating_entity_id"
EXTRA_ZONE_CIRCUIT = "circuit_entity_id"

# Schedule.
CONF_HW_ANCHOR_1 = "hw_anchor_1"
CONF_HW_ANCHOR_2 = "hw_anchor_2"
CONF_HW_ANCHOR_3 = "hw_anchor_3"
ANCHOR_KEYS = (CONF_HW_ANCHOR_1, CONF_HW_ANCHOR_2, CONF_HW_ANCHOR_3)
CONF_HW_EARLY_WINDOW = "hw_early_window_min"
CONF_HW_SKIP_WINDOW = "hw_skip_window_min"

# Stopping.
CONF_HW_STOP_MODE = "hw_stop_mode"
CONF_HW_HEAVY_FIRST_BURN = "hw_heavy_first_burn_min"
CONF_HW_FLOW_SETTING = "hw_flow_setting_c"

# Weekly full cycle.
CONF_HW_FULL_CYCLE_WEEKDAY = "hw_full_cycle_weekday"
CONF_HW_FULL_CYCLE_ANCHOR = "hw_full_cycle_anchor"
CONF_HW_FULL_CYCLE_INTERVAL = "hw_full_cycle_interval_days"

# Buffer runs.
CONF_HW_BUFFER = "hw_buffer"
CONF_HW_BUFFER_LOCKOUT = "hw_buffer_lockout_min"

# Away.
CONF_HW_AWAY_RUNS = "hw_away_runs"
CONF_HW_ARRIVAL_RUN = "hw_arrival_run"

# Gas.
CONF_HW_GAS_KWH_PER_M3 = "hw_gas_kwh_per_m3"
CONF_HW_PRICE = "hw_price_p_per_kwh"

# Fallback (pipe sensors stale).
CONF_HW_TIMED_RUN = "hw_timed_run_min"

STOP_MODES = ("adaptive", "efficient", "conservative", "cut_out")
AWAY_RUNS = ("all", "reduced")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

REQUIRED_ENTITY_KEYS = (CONF_HW_WATER_HEATER, CONF_HW_FLOW, CONF_HW_RETURN)
OPTIONAL_ENTITY_KEYS = (
    CONF_HW_PRESENCE, CONF_HW_ARRIVAL, CONF_HW_CLOSE, CONF_HW_OUTDOOR,
    CONF_HW_GAS_METER, CONF_HW_EXTRA_HEATING, CONF_HW_EXTRA_CIRCUIT,
)
ENTITY_KEYS = REQUIRED_ENTITY_KEYS + OPTIONAL_ENTITY_KEYS

# Two anchors closer than this leave no room for a run between them (a run
# lasts up to 75 minutes and a second run needs 90 minutes after the first).
MIN_ANCHOR_GAP_MIN = 180


@dataclass(frozen=True)
class NumberSpec:
    """One numeric setting: its option key, the config field it sets (on the
    controller's ``HotWaterConfig`` or the gas model's ``GasModelConfig``),
    and the option's unit (``scale`` converts it: minutes to seconds)."""

    key: str
    target: str            # "hot_water" or "gas"
    field: str
    scale: float
    minimum: float
    maximum: float
    step: float
    unit: str | None
    integer: bool = False

    @property
    def default(self) -> float:
        """The option's default, in its own unit."""
        base = HotWaterConfig() if self.target == "hot_water" else GasModelConfig()
        value = getattr(base, self.field) / self.scale
        return int(round(value)) if self.integer else round(value, 6)


NUMBER_SPECS: tuple[NumberSpec, ...] = (
    NumberSpec(CONF_HW_EARLY_WINDOW, "hot_water", "early_window_s", 60.0, 0, 90, 5, "min"),
    NumberSpec(CONF_HW_SKIP_WINDOW, "hot_water", "skip_window_s", 60.0, 0, 180, 5, "min"),
    NumberSpec(CONF_HW_HEAVY_FIRST_BURN, "hot_water", "heavy_first_burn_s", 60.0, 15, 60, 1, "min"),
    NumberSpec(CONF_HW_FLOW_SETTING, "hot_water", "flow_setting_c", 1.0, 50, 80, 1, "°C"),
    NumberSpec(CONF_HW_FULL_CYCLE_INTERVAL, "hot_water", "full_cycle_interval_days", 1.0,
               1, 14, 1, "d", integer=True),
    NumberSpec(CONF_HW_BUFFER_LOCKOUT, "hot_water", "buffer_lockout_s", 60.0, 5, 720, 5, "min"),
    NumberSpec(CONF_HW_TIMED_RUN, "hot_water", "timed_run_s", 60.0, 20, 75, 5, "min"),
    NumberSpec(CONF_HW_GAS_KWH_PER_M3, "gas", "kwh_per_m3", 1.0, 9.0, 13.0, 0.1, "kWh/m³"),
    NumberSpec(CONF_HW_PRICE, "gas", "price_p_per_kwh", 1.0, 1.0, 50.0, 0.01, "p/kWh"),
)
NUMBER_SPEC_BY_KEY = {spec.key: spec for spec in NUMBER_SPECS}

_DEFAULT_ANCHORS = HotWaterConfig().anchors


# The ESPHome boiler device publishes the corrected water temperatures itself;
# the setup form suggests its sensors (the options stay free entity choices).
DEFAULT_FLOW_ENTITY = "sensor.kitchen_boiler_temperature_flow"
DEFAULT_RETURN_ENTITY = "sensor.kitchen_boiler_temperature_return"


def default_options() -> dict[str, Any]:
    """The options a new hot water entry starts from (no entities)."""
    options: dict[str, Any] = {
        CONF_HW_ANCHOR_1: _DEFAULT_ANCHORS[0],
        CONF_HW_ANCHOR_2: _DEFAULT_ANCHORS[1],
        CONF_HW_ANCHOR_3: _DEFAULT_ANCHORS[2],
        CONF_HW_STOP_MODE: HotWaterConfig().stop_mode,
        CONF_HW_FULL_CYCLE_WEEKDAY: WEEKDAYS[HotWaterConfig().full_cycle_weekday],
        CONF_HW_FULL_CYCLE_ANCHOR: HotWaterConfig().full_cycle_anchor + 1,
        CONF_HW_BUFFER: HotWaterConfig().buffer_enabled,
        CONF_HW_AWAY_RUNS: HotWaterConfig().away_runs,
        CONF_HW_ARRIVAL_RUN: HotWaterConfig().arrival_run,
    }
    for spec in NUMBER_SPECS:
        options[spec.key] = spec.default
    return options


# ---------------------------------------------------------------------------
# Reading values
# ---------------------------------------------------------------------------

def _number(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def normalize_anchor(value: Any) -> str:
    """``"HH:MM"`` from a time as the form's time selector gives it
    (``"07:00:00"``) or as it is stored (``"07:00"``).  ValueError for
    anything else, including seconds that are not zero."""
    if not isinstance(value, str):
        raise ValueError(f"an anchor is a time, not {value!r}")
    text = value.strip()
    parts = text.split(":")
    if len(parts) == 3:
        if not parts[2].isdigit() or int(parts[2]) != 0:
            raise ValueError(f"{value!r} is not a time as HH:MM")
        text = ":".join(parts[:2])
    hour, minute = parse_anchor(text)
    return f"{hour:02d}:{minute:02d}"


def anchors_apart(anchors: Iterable[str]) -> bool:
    """Whether every two anchors, the last and the first of the next day
    included, are at least ``MIN_ANCHOR_GAP_MIN`` apart."""
    minutes = sorted(h * 60 + m for h, m in (parse_anchor(a) for a in anchors))
    if len(minutes) < 2:
        return True
    gaps = [b - a for a, b in zip(minutes, minutes[1:], strict=False)]
    gaps.append(minutes[0] + 1440 - minutes[-1])
    return min(gaps) >= MIN_ANCHOR_GAP_MIN


def _anchors_from(options: Mapping[str, Any]) -> tuple[str, str, str]:
    """The three anchors, or the defaults when one is missing, malformed or
    they are too close."""
    found: list[str] = []
    for key, default in zip(ANCHOR_KEYS, _DEFAULT_ANCHORS, strict=True):
        raw = options.get(key, default)
        try:
            found.append(normalize_anchor(raw))
        except ValueError:
            return _DEFAULT_ANCHORS
    if not anchors_apart(found):
        return _DEFAULT_ANCHORS
    return (found[0], found[1], found[2])


def weekday_index(value: Any) -> int | None:
    """0 (Monday) to 6 (Sunday) from ``"mon"``…``"sun"`` or a number."""
    if isinstance(value, str) and value.strip().lower() in WEEKDAYS:
        return WEEKDAYS.index(value.strip().lower())
    number = _number(value)
    if number is not None and number == int(number) and 0 <= number <= 6:
        return int(number)
    return None


def config_from_options(options: Mapping[str, Any]) -> tuple[HotWaterConfig, GasModelConfig]:
    """The controller's and the gas model's numbers from the entry options;
    anything missing or out of range keeps its default."""
    hot: dict[str, Any] = {}
    gas: dict[str, Any] = {}
    for spec in NUMBER_SPECS:
        value = _number(options.get(spec.key))
        if value is None or not spec.minimum <= value <= spec.maximum:
            continue
        converted: float | int = value * spec.scale
        if spec.integer:
            if value != int(value):
                continue
            converted = int(value)
        (hot if spec.target == "hot_water" else gas)[spec.field] = converted
    hot["anchors"] = _anchors_from(options)
    if options.get(CONF_HW_STOP_MODE) in STOP_MODES:
        hot["stop_mode"] = options[CONF_HW_STOP_MODE]
    if options.get(CONF_HW_AWAY_RUNS) in AWAY_RUNS:
        hot["away_runs"] = options[CONF_HW_AWAY_RUNS]
    weekday = weekday_index(options.get(CONF_HW_FULL_CYCLE_WEEKDAY))
    if weekday is not None:
        hot["full_cycle_weekday"] = weekday
    anchor = _number(options.get(CONF_HW_FULL_CYCLE_ANCHOR))
    if anchor is not None and anchor == int(anchor) and 1 <= anchor <= 3:
        hot["full_cycle_anchor"] = int(anchor) - 1
    for key, field in ((CONF_HW_BUFFER, "buffer_enabled"), (CONF_HW_ARRIVAL_RUN, "arrival_run")):
        if isinstance(options.get(key), bool):
            hot[field] = options[key]
    return HotWaterConfig(**hot), GasModelConfig(**gas)


# ---------------------------------------------------------------------------
# The extra zone, stored as a list, edited as two fields
# ---------------------------------------------------------------------------

def extra_zones(options: Mapping[str, Any]) -> list[dict[str, str]]:
    """The extra zones stored in the options: each with a heating % sensor
    and the select that says which circuit it heats.  Malformed entries are
    skipped."""
    raw = options.get(CONF_HW_EXTRA_ZONES)
    zones: list[dict[str, str]] = []
    if not isinstance(raw, (list, tuple)):
        return zones
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        heating = item.get(EXTRA_ZONE_HEATING)
        circuit = item.get(EXTRA_ZONE_CIRCUIT)
        if isinstance(heating, str) and heating and isinstance(circuit, str) and circuit:
            zones.append({EXTRA_ZONE_HEATING: heating, EXTRA_ZONE_CIRCUIT: circuit})
    return zones


def extra_zone_fields(options: Mapping[str, Any]) -> dict[str, str]:
    """The form's two fields for the first extra zone (empty if none)."""
    zones = extra_zones(options)
    if not zones:
        return {}
    return {
        CONF_HW_EXTRA_HEATING: zones[0][EXTRA_ZONE_HEATING],
        CONF_HW_EXTRA_CIRCUIT: zones[0][EXTRA_ZONE_CIRCUIT],
    }


def options_from_form(flat: Mapping[str, Any], previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The options to save from the flattened form: anchors as ``HH:MM``, the
    two extra-zone fields folded into ``hw_extra_zones`` (a zone beyond the
    first, set by hand in the entry, is kept), empty optional entities left
    out.  An option of ``previous`` that the form does not have (set by hand,
    or by a later version) is kept as it was.  The caller has checked
    ``form_errors``."""
    options: dict[str, Any] = {}
    for key, value in flat.items():
        if key in (CONF_HW_EXTRA_HEATING, CONF_HW_EXTRA_CIRCUIT):
            continue
        if value in (None, ""):
            continue
        options[key] = value
    for key in ANCHOR_KEYS:
        if key in options:
            options[key] = normalize_anchor(options[key])
    # Whole numbers are stored as such (the number selector gives floats).
    for key in (CONF_HW_FULL_CYCLE_ANCHOR, *(s.key for s in NUMBER_SPECS if s.integer)):
        number = _number(options.get(key))
        if number is not None and number == int(number):
            options[key] = int(number)
    heating = flat.get(CONF_HW_EXTRA_HEATING)
    circuit = flat.get(CONF_HW_EXTRA_CIRCUIT)
    zones: list[dict[str, str]] = []
    if heating and circuit:
        zones.append({EXTRA_ZONE_HEATING: heating, EXTRA_ZONE_CIRCUIT: circuit})
    zones.extend(extra_zones(previous or {})[1:])
    if zones:
        options[CONF_HW_EXTRA_ZONES] = zones
    form_keys = form_option_keys()
    for key, value in (previous or {}).items():
        if key not in form_keys and key not in options:
            options[key] = value
    return options


def form_option_keys() -> frozenset[str]:
    """Every option the form has a field for (the rest of an entry's options
    is not the form's to drop)."""
    return frozenset(ENTITY_KEYS) | frozenset(default_options()) | frozenset(
        (CONF_HW_EXTRA_ZONES, CONF_HW_EXTRA_HEATING, CONF_HW_EXTRA_CIRCUIT))


def form_values(options: Mapping[str, Any], entered: Mapping[str, Any]) -> dict[str, Any]:
    """The values the form is shown with: the saved options (the extra zone
    as its two fields), or, shown again after an error, what was just entered
    (an optional entity left empty stays empty)."""
    values = {k: v for k, v in options.items() if k != CONF_HW_EXTRA_ZONES}
    values.update(extra_zone_fields(options))
    if entered:
        for key in OPTIONAL_ENTITY_KEYS:
            values.pop(key, None)
        values.update({k: v for k, v in entered.items() if v not in (None, "")})
    return values


# ---------------------------------------------------------------------------
# What the form refuses
# ---------------------------------------------------------------------------

def form_errors(flat: Mapping[str, Any]) -> dict[str, str]:
    """What the setup and options forms must refuse: ``{field or base: error
    key}`` (the keys are in strings.json).  Required entities missing, an
    anchor that is no time, anchors less than three hours apart, a flow and a
    return sensor that are the same entity, half an extra zone."""
    errors: dict[str, str] = {}
    for key in REQUIRED_ENTITY_KEYS:
        if not flat.get(key):
            errors[key] = "hw_entity_required"
    if (flat.get(CONF_HW_FLOW) and flat.get(CONF_HW_FLOW) == flat.get(CONF_HW_RETURN)):
        errors["base"] = "hw_flow_return_same"
    anchors: list[str] = []
    for key in ANCHOR_KEYS:
        raw = flat.get(key)
        if raw in (None, ""):
            continue
        try:
            anchors.append(normalize_anchor(raw))
        except ValueError:
            errors[key] = "hw_anchor_invalid"
    if not any(key in errors for key in ANCHOR_KEYS) and not anchors_apart(anchors):
        errors.setdefault("base", "hw_anchors_too_close")
    if bool(flat.get(CONF_HW_EXTRA_HEATING)) != bool(flat.get(CONF_HW_EXTRA_CIRCUIT)):
        errors.setdefault("base", "hw_extra_zone_incomplete")
    for spec in NUMBER_SPECS:
        raw = flat.get(spec.key)
        if raw in (None, ""):
            continue
        value = _number(raw)
        if value is None or not spec.minimum <= value <= spec.maximum:
            errors[spec.key] = "hw_out_of_range"
    anchor_index = flat.get(CONF_HW_FULL_CYCLE_ANCHOR)
    if anchor_index not in (None, "") and _number(anchor_index) not in (1.0, 2.0, 3.0):
        errors[CONF_HW_FULL_CYCLE_ANCHOR] = "hw_out_of_range"
    if flat.get(CONF_HW_STOP_MODE) not in (None, *STOP_MODES):
        errors[CONF_HW_STOP_MODE] = "hw_out_of_range"
    if flat.get(CONF_HW_AWAY_RUNS) not in (None, *AWAY_RUNS):
        errors[CONF_HW_AWAY_RUNS] = "hw_out_of_range"
    if flat.get(CONF_HW_FULL_CYCLE_WEEKDAY) not in (None, "") and (
            weekday_index(flat.get(CONF_HW_FULL_CYCLE_WEEKDAY)) is None):
        errors[CONF_HW_FULL_CYCLE_WEEKDAY] = "hw_out_of_range"
    return errors


def entity_ids(options: Mapping[str, Any]) -> dict[str, str]:
    """Every entity the entry reads or commands, by its option key (the extra
    zones as ``hw_extra_zone_<n>_heating_entity_id`` and ``…circuit…``)."""
    found = {
        key: options[key] for key in REQUIRED_ENTITY_KEYS + (
            CONF_HW_PRESENCE, CONF_HW_ARRIVAL, CONF_HW_CLOSE, CONF_HW_OUTDOOR,
            CONF_HW_GAS_METER)
        if isinstance(options.get(key), str) and options.get(key)
    }
    for index, zone in enumerate(extra_zones(options), start=1):
        found[f"hw_extra_zone_{index}_heating_entity_id"] = zone[EXTRA_ZONE_HEATING]
        found[f"hw_extra_zone_{index}_circuit_entity_id"] = zone[EXTRA_ZONE_CIRCUIT]
    return found


def replace_entity(options: Mapping[str, Any], key: str, new_entity_id: str | None) -> dict[str, Any]:
    """The options with the entity under *key* (as ``entity_ids`` names it)
    replaced; empty removes an optional one.  The extra zones' keys edit the
    list; a zone that loses a half is dropped."""
    updated = dict(options)
    if key.startswith("hw_extra_zone_"):
        index = int(key.split("_")[3]) - 1
        part = EXTRA_ZONE_HEATING if key.endswith("_heating_entity_id") else EXTRA_ZONE_CIRCUIT
        zones = [dict(z) for z in extra_zones(options)]
        if 0 <= index < len(zones):
            if new_entity_id:
                zones[index][part] = new_entity_id
            else:
                del zones[index]
        if zones:
            updated[CONF_HW_EXTRA_ZONES] = zones
        else:
            updated.pop(CONF_HW_EXTRA_ZONES, None)
        return updated
    if new_entity_id:
        updated[key] = new_entity_id
    else:
        updated.pop(key, None)
    return updated
