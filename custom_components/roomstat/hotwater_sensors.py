"""The sensors of the hot water entry (design sections 5.1 to 5.4).

Four devices, one config entry (hotwater_base.py):

- "Roomstat hot water": the activity log, the controller's state, the next
  run, the last reheat and full cycle, the store estimate, the draw gauge and
  the day's gas saving;
- "Roomstat boiler": the burner's status and the day's counters (starts,
  cut-outs, burner minutes and gas by load and by condensing, the condensing
  share, the longest burn), the last burn, call-to-flame and pause, the share
  of hot water burned together with a room, and the overlay's verdict and
  tally;
- "Roomstat gas": the meter reading and what the meter measured against the
  estimate;
- "Roomstat": the degree days.

Every sensor is described by a ``HotWaterSensorDescription``: its device, its
value and its attributes as functions of the manager and the time.  The
manager writes them all after each step; a state that has not changed writes
no recorder row, so nothing here may drift between steps (nor an attribute,
recorded or not: any change of either is a state change and a row).  The day's counters
are ``total_increasing`` and restart from 0 at local midnight; within a day
they never go down (a calibration can rescale the gas), because Home
Assistant reads a fall as a new meter.  They count the burns that have ended
(``stats.today(now, live=False)``): the burn in progress would move them at
every pipe report, and every move is a recorder row.  The
overlay tallies can fall (the sum is of what the overlay saved, which can be
negative), so they are ``total``.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .activity import clip
from .boiler import STATUS_FIRING, STATUS_IDLE, STATUS_PAUSED, STATUS_STARTING
from .boiler_stats import BURN_KEYS, LOADS, Load, counted_events
from .hotwater_base import (
    DEVICE_BOILER,
    DEVICE_GAS,
    DEVICE_HOT_WATER,
    DEVICE_ROOMSTAT,
    HotWaterEntityBase,
    manager_of,
)
from .hotwater_controller import Phase

_LOGGER = logging.getLogger(__name__)

DEGREE_DAYS_UNIT = "°C·day"
RUNS_KEPT = 20
EVENTS_KEPT = 10
STATUSES = [STATUS_FIRING, STATUS_PAUSED, STATUS_STARTING, STATUS_IDLE]
PHASES = [phase.value for phase in Phase]
# What the gas saving is (2.28.5): an estimate, not a measurement.
SAVING_BASIS = ("estimate against three 75-min Tado windows a day: 0.83 kWh a "
                "scheduled run (0.33-1.33), from the money analysis of 7 Dec 2026")

# Attributes that are lists or move between steps: not recorded (the recorder
# keeps a row for each change of a recorded attribute).
UNRECORDED_ATTRIBUTES = frozenset({"log", "runs", "events", "room", "hot_water", "joint"})


def stamp(ts: float | None) -> datetime | None:
    """A timestamp sensor's value."""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def iso(ts: float | None) -> str | None:
    moment = stamp(ts)
    return moment.isoformat(timespec="seconds") if moment is not None else None


def minutes(seconds: float | None, digits: int = 1) -> float | None:
    return None if seconds is None else round(seconds / 60.0, digits)


def _today(manager: Any, now: float) -> Any:
    """The day's figures with the burns that have ended: a burn in progress
    would move every counter at every pipe report, and each move is a row in
    the recorder (an unrecorded attribute does not help: Home Assistant fires a
    state change, and the recorder keeps a row, for any attribute that changes)."""
    return manager.stats.today(now, live=False)


@dataclass(frozen=True, kw_only=True)
class HotWaterSensorDescription(SensorEntityDescription):
    """A sensor of the hot water entry.

    ``value_fn(manager, now)`` and ``attrs_fn(manager, now)``.  ``daily``:
    a counter of the local day (never down within the day).  ``name`` comes
    from the translation key (strings.json), which gives the entity ID.
    """

    device: str
    value_fn: Callable[[Any, float], Any]
    attrs_fn: Callable[[Any, float], dict[str, Any]] | None = None
    daily: bool = False


# ----------------------------------------------------------------------
# Values
# ----------------------------------------------------------------------


def _last_reheat_attrs(manager: Any, now: float) -> dict[str, Any]:
    last = manager.controller.last_reheat
    runs = manager.stats.runs()[-RUNS_KEPT:]
    attrs: dict[str, Any] = {"runs": list(reversed(runs))}
    if last is not None:
        stored = last.stored_kwh
        attrs.update({
            "kind": last.kind,
            "first_burn_min": minutes(last.first_burn_s),
            "stored_kwh": round(stored[1], 2) if stored else None,
            "stored_kwh_low": round(stored[0], 2) if stored else None,
            "stop_reason": last.stop_reason.value if last.stop_reason is not None else None,
            "gas_kwh": round(last.gas_kwh, 2) if last.gas_kwh else None,
            "store_estimate_c": last.store_estimate_c,
            # The pipes at its stop (2.28.10, recorded to set against tap
            # readings; the estimate does not read them): they change only
            # with the last reheat.
            "stop_return_c": last.stop_return_c,
            "stop_flow_c": last.stop_flow_c,
            "stop_shared": last.stop_shared,
        })
    return attrs


def _full_cycle_attrs(manager: Any, now: float) -> dict[str, Any]:
    ctl = manager.controller
    last = ctl.last_reheat
    estimate = None
    if (last is not None and ctl.last_full_cycle_ts is not None
            and last.stopped_ts is not None
            and abs(last.stopped_ts - ctl.last_full_cycle_ts) < 600.0):
        estimate = last.store_estimate_c
    return {"basis": ctl.last_full_cycle_basis, "store_estimate_c": estimate}


def _gas_saving_attrs(manager: Any, now: float) -> dict[str, Any]:
    """The saving is an estimate against Tado's three 75-min windows a day,
    not a measurement (2.28.5): its range comes with it.  Every figure here
    moves only with the state (a run booked), so no row of its own."""
    price = manager.gas_cfg.price_p_per_kwh / 100.0
    today = _today(manager, now)
    week = manager.stats.week(now)
    return {
        "pounds": round(today.hw_saving_kwh * price, 2),
        "kwh_low": round(today.hw_saving_low_kwh, 2),
        "kwh_high": round(today.hw_saving_high_kwh, 2),
        "week_kwh": round(week.hw_saving_kwh, 2),
        "week_kwh_low": round(week.hw_saving_low_kwh, 2),
        "week_kwh_high": round(week.hw_saving_high_kwh, 2),
        "week_pounds": round(week.hw_saving_kwh * price, 2),
        "estimate": True,
        "basis": SAVING_BASIS,
    }


def _store_estimate(manager: Any, now: float) -> float | None:
    """The estimate to the nearest half degree: it drifts all day, and each
    tenth would be a recorder row."""
    value = manager.controller.store_estimate_c(now)
    return None if value is None else round(value * 2.0) / 2.0


def _gas_attrs(load: Load | None) -> Callable[[Any, float], dict[str, Any]]:
    def attrs(manager: Any, now: float) -> dict[str, Any]:
        day = _today(manager, now)
        if load is None:
            cond, non = day.gas_condensing_kwh, day.gas_non_condensing_kwh
        else:
            cond, non = day.gas_condensing_of(load), day.gas_non_condensing_of(load)
        return {"condensing_kwh": round(cond, 2), "non_condensing_kwh": round(non, 2)}
    return attrs


def _share_attrs(manager: Any, now: float) -> dict[str, Any]:
    day = _today(manager, now)
    return {load.value: round(day.condensing_share_of(load) * 100.0) for load in LOADS}


def _last_burn_value(manager: Any, now: float) -> float | None:
    rec = manager.stats.last_burn
    return None if rec is None else minutes(rec.duration_s)


def _last_burn_attrs(manager: Any, now: float) -> dict[str, Any]:
    rec = manager.stats.last_burn
    if rec is None:
        return {}
    return {
        "load": rec.main_load.value, "ended_by": rec.ended_by,
        "condensing_share": round(rec.condensing_share * 100.0),
        "started": iso(rec.start_ts),
    }


def _event_fields(event: Any, counted: bool) -> dict[str, Any]:
    """One overlay event.  ``cut_outs`` and ``burns`` are what its verdict
    compared (from ``compared_from``, hot water on), beside the
    ``baseline_*`` expected over the same call (2.28.5); ``event_cut_outs``
    and ``event_burns`` are the whole event's.  ``counted``: in the overlay's
    tally (judged, overlaid, and not a buffer attempt counted with its
    heat-up)."""
    return {
        "room": event.room, "kind": event.kind, "start": iso(event.start_ts),
        "end": iso(event.end_ts), "overlaid": event.overlaid,
        "overlay_start": iso(event.overlay_start_ts), "deficit_c": event.deficit_c,
        "burns": int(event.compared_burns), "cut_outs": int(event.compared_cut_outs),
        "event_burns": event.burns, "event_cut_outs": event.cut_outs,
        "longest_burn_min": minutes(event.longest_burn_s),
        "mean_burn_min": minutes(event.mean_burn_s), "call_min": minutes(event.call_s),
        "compared_from": iso(event.compared["from_ts"]) if event.compared else None,
        "compared_call_min": minutes(event.compared_call_s),
        "no_flame_share": round(event.no_flame_share * 100.0),
        "condensing_share": round(event.condensing_share * 100.0),
        "minutes_to_target": event.minutes_to_target, "gas_kwh": round(event.gas_kwh, 2),
        "baseline_source": event.baseline.get("source"),
        "baseline_cut_outs": event.baseline.get("cut_outs"),
        "baseline_burns": event.baseline.get("burns"),
        "judged": event.judged, "counted": counted,
        "verdict": event.verdict,
    }


def _overlay_value(manager: Any, now: float) -> str | None:
    last = manager.stats.overlay_last
    return None if last is None else clip(last.verdict)


def _overlay_attrs(manager: Any, now: float) -> dict[str, Any]:
    last = manager.stats.overlay_last
    if last is None:
        return {"events": []}
    counted = {id(e) for e in counted_events(manager.stats.events())}
    attrs = _event_fields(last, id(last) in counted)
    attrs["events"] = [_event_fields(e, id(e) in counted)
                       for e in reversed(manager.stats.events(EVENTS_KEPT))]
    return attrs


def _tally(key: str) -> Callable[[Any, float], float]:
    def value(manager: Any, now: float) -> float:
        return float(manager.stats.overlay_tally(now)[key])
    return value


def _tally_attrs(manager: Any, now: float) -> dict[str, Any]:
    week = manager.stats.overlay_tally(now, since=now - 7 * 86400.0)
    total = manager.stats.overlay_tally(now)
    return {
        "events": total["events"], "kwh_low": total["kwh_low"], "kwh_high": total["kwh_high"],
        "week_events": week["events"], "week_cut_outs_avoided": week["cut_outs_avoided"],
        "week_starts_avoided": week["starts_avoided"], "week_kwh": week["kwh"],
        "estimate": True,
    }


def _meter_value(manager: Any, now: float) -> float | None:
    last = manager.stats.gas.last_reading
    return None if last is None else round(last[1], 3)


def _last_interval(manager: Any) -> dict | None:
    intervals = manager.stats.gas.intervals()
    return intervals[-1] if intervals else None


def _interval_value(manager: Any, now: float) -> float | None:
    interval = _last_interval(manager)
    return None if interval is None else round(interval["measured_kwh"], 2)


def _interval_attrs(manager: Any, now: float) -> dict[str, Any]:
    interval = _last_interval(manager)
    if interval is None:
        return {}
    span = interval["to_ts"] - interval["from_ts"]
    return {
        "from": iso(interval["from_ts"]), "to": iso(interval["to_ts"]),
        "kwh_per_day": round(interval["measured_kwh"] / span * 86400.0, 2) if span > 0 else None,
        "model_kwh": round(interval["model_kwh"], 2),
        "ratio": None if interval["ratio"] is None else round(interval["ratio"], 3),
        "counts": interval["counts"],
    }


def _burn_min(key: str) -> Callable[[Any, float], float]:
    return lambda manager, now: round(_today(manager, now).burn_s[key] / 60.0, 1)


def _gas_today(load: Load | None) -> Callable[[Any, float], float]:
    def value(manager: Any, now: float) -> float:
        day = _today(manager, now)
        return round(day.gas_total_kwh if load is None else day.gas_kwh[load], 2)
    return value


def _build_descriptions() -> tuple[HotWaterSensorDescription, ...]:
    energy = dict(device_class=SensorDeviceClass.ENERGY,
                  native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR)
    minutes_unit = dict(native_unit_of_measurement=UnitOfTime.MINUTES)
    out: list[HotWaterSensorDescription] = [
        HotWaterSensorDescription(
            key="state", device=DEVICE_HOT_WATER, translation_key="state",
            device_class=SensorDeviceClass.ENUM, options=PHASES,
            value_fn=lambda m, now: m.controller.phase.value),
        HotWaterSensorDescription(
            key="next_run", device=DEVICE_HOT_WATER, translation_key="next_run",
            device_class=SensorDeviceClass.TIMESTAMP,
            value_fn=lambda m, now: stamp(m.controller.next_run_ts),
            attrs_fn=lambda m, now: {"early_from": iso(m.controller.next_run_early_from_ts)}),
        HotWaterSensorDescription(
            key="last_reheat", device=DEVICE_HOT_WATER, translation_key="last_reheat",
            device_class=SensorDeviceClass.TIMESTAMP,
            value_fn=lambda m, now: stamp(
                m.controller.last_reheat.stopped_ts if m.controller.last_reheat else None),
            attrs_fn=_last_reheat_attrs),
        HotWaterSensorDescription(
            key="last_full_cycle", device=DEVICE_HOT_WATER, translation_key="last_full_cycle",
            device_class=SensorDeviceClass.TIMESTAMP,
            value_fn=lambda m, now: stamp(m.controller.last_full_cycle_ts),
            attrs_fn=_full_cycle_attrs),
        HotWaterSensorDescription(
            key="store_estimate", device=DEVICE_HOT_WATER, translation_key="store_estimate",
            device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            state_class=SensorStateClass.MEASUREMENT, value_fn=_store_estimate),
        HotWaterSensorDescription(
            key="last_first_burn", device=DEVICE_HOT_WATER, translation_key="last_first_burn",
            device_class=SensorDeviceClass.DURATION, state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda m, now: minutes(
                m.controller.last_reheat.first_burn_s if m.controller.last_reheat else None),
            **minutes_unit),
        HotWaterSensorDescription(
            key="gas_saving_today", device=DEVICE_HOT_WATER, translation_key="gas_saving_today",
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=lambda m, now: round(_today(m, now).hw_saving_kwh, 2),
            attrs_fn=_gas_saving_attrs, **energy),
        # The boiler.
        HotWaterSensorDescription(
            key="status", device=DEVICE_BOILER, translation_key="status",
            device_class=SensorDeviceClass.ENUM, options=STATUSES,
            value_fn=lambda m, now: m.boiler_status),
        HotWaterSensorDescription(
            key="starts_today", device=DEVICE_BOILER, translation_key="starts_today",
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=lambda m, now: _today(m, now).starts),
        HotWaterSensorDescription(
            key="cut_outs_today", device=DEVICE_BOILER, translation_key="cut_outs_today",
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=lambda m, now: _today(m, now).cut_outs),
    ]
    for key in BURN_KEYS:
        out.append(HotWaterSensorDescription(
            key=f"burn_{key}_today", device=DEVICE_BOILER, translation_key=f"burn_{key}_today",
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=_burn_min(key), **minutes_unit))
    for load in LOADS:
        out.append(HotWaterSensorDescription(
            key=f"gas_{load.value}_today", device=DEVICE_BOILER,
            translation_key=f"gas_{load.value}_today",
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=_gas_today(load), attrs_fn=_gas_attrs(load), **energy))
    out += [
        HotWaterSensorDescription(
            key="gas_today", device=DEVICE_BOILER, translation_key="gas_today",
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=_gas_today(None), attrs_fn=_gas_attrs(None), **energy),
        HotWaterSensorDescription(
            key="condensing_share_today", device=DEVICE_BOILER,
            translation_key="condensing_share_today",
            native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda m, now: round(_today(m, now).condensing_share * 100.0),
            attrs_fn=_share_attrs),
        HotWaterSensorDescription(
            key="longest_burn_today", device=DEVICE_BOILER, translation_key="longest_burn_today",
            device_class=SensorDeviceClass.DURATION, state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda m, now: minutes(_today(m, now).longest_burn_s), **minutes_unit),
        HotWaterSensorDescription(
            key="last_burn", device=DEVICE_BOILER, translation_key="last_burn",
            device_class=SensorDeviceClass.DURATION, state_class=SensorStateClass.MEASUREMENT,
            value_fn=_last_burn_value, attrs_fn=_last_burn_attrs, **minutes_unit),
        HotWaterSensorDescription(
            key="last_call_to_flame", device=DEVICE_BOILER, translation_key="last_call_to_flame",
            device_class=SensorDeviceClass.DURATION, state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value_fn=lambda m, now: _round(m.stats.last_call_to_flame_s, 0)),
        HotWaterSensorDescription(
            key="last_pause", device=DEVICE_BOILER, translation_key="last_pause",
            device_class=SensorDeviceClass.DURATION, state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTime.SECONDS,
            value_fn=lambda m, now: _round(m.stats.last_pause_s, 0)),
        HotWaterSensorDescription(
            key="hot_water_shared_share_today", device=DEVICE_BOILER,
            translation_key="hot_water_shared_share_today",
            native_unit_of_measurement=PERCENTAGE, state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda m, now: round(_today(m, now).shared_share * 100.0)),
        HotWaterSensorDescription(
            key="overlay_last", device=DEVICE_BOILER, translation_key="overlay_last",
            value_fn=_overlay_value, attrs_fn=_overlay_attrs),
        HotWaterSensorDescription(
            key="overlay_cut_outs_avoided", device=DEVICE_BOILER,
            translation_key="overlay_cut_outs_avoided",
            state_class=SensorStateClass.TOTAL, value_fn=_tally("cut_outs_avoided"),
            attrs_fn=_tally_attrs),
        HotWaterSensorDescription(
            key="overlay_starts_avoided", device=DEVICE_BOILER,
            translation_key="overlay_starts_avoided",
            state_class=SensorStateClass.TOTAL, value_fn=_tally("starts_avoided")),
        HotWaterSensorDescription(
            key="overlay_kwh_saved", device=DEVICE_BOILER, translation_key="overlay_kwh_saved",
            state_class=SensorStateClass.TOTAL, value_fn=_tally("kwh"),
            attrs_fn=lambda m, now: {
                "kwh_low": m.stats.overlay_tally(now)["kwh_low"],
                "kwh_high": m.stats.overlay_tally(now)["kwh_high"], "estimate": True},
            **energy),
        # The gas meter.
        HotWaterSensorDescription(
            key="gas_meter", device=DEVICE_GAS, translation_key="gas_meter",
            device_class=SensorDeviceClass.GAS, native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
            state_class=SensorStateClass.TOTAL_INCREASING, value_fn=_meter_value),
        HotWaterSensorDescription(
            key="gas_measured_last_interval", device=DEVICE_GAS,
            translation_key="gas_measured_last_interval",
            # No device class: an energy sensor may only be total or total
            # increasing, and this is the span's own figure (it goes down).
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.MEASUREMENT, value_fn=_interval_value,
            attrs_fn=_interval_attrs),
        HotWaterSensorDescription(
            key="gas_estimate_factor", device=DEVICE_GAS, translation_key="gas_estimate_factor",
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=lambda m, now: round(m.stats.factor, 3)),
        # The degree days.
        HotWaterSensorDescription(
            key="degree_days_today", device=DEVICE_ROOMSTAT, translation_key="degree_days_today",
            native_unit_of_measurement=DEGREE_DAYS_UNIT,
            state_class=SensorStateClass.TOTAL_INCREASING, daily=True,
            value_fn=lambda m, now: round(_today(m, now).degree_days, 1)),
    ]
    return tuple(out)


def _round(value: float | None, digits: int) -> float | int | None:
    if value is None:
        return None
    return int(round(value)) if digits == 0 else round(value, digits)


DESCRIPTIONS = _build_descriptions()


# ----------------------------------------------------------------------
# Entities
# ----------------------------------------------------------------------


async def async_setup_hot_water_sensors(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """The hot water entry's sensors (called from sensor.py)."""
    manager = manager_of(hass)
    activity = HotWaterActivitySensor(manager, entry)
    manager.activity_entity = activity
    async_add_entities([activity, *(HotWaterSensor(manager, entry, d) for d in DESCRIPTIONS)])


class HotWaterSensor(HotWaterEntityBase, SensorEntity):
    """A sensor described by a ``HotWaterSensorDescription``."""

    entity_description: HotWaterSensorDescription
    _unrecorded_attributes = UNRECORDED_ATTRIBUTES

    def __init__(self, manager: Any, entry: ConfigEntry,
                 description: HotWaterSensorDescription) -> None:
        super().__init__(manager, entry, description.device)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        # The day's counter: its day and the most it has read that day.
        self._day: str | None = None
        self._peak = 0.0
        # The last failure logged for each of the figures (once per distinct error).
        self._failed: dict[str, str] = {}

    def _failure(self, what: str, err: Exception) -> None:
        text = f"{type(err).__name__}: {err}"
        if self._failed.get(what) != text:
            self._failed[what] = text
            _LOGGER.error("Roomstat hot water sensor %s: its %s could not be worked out (%s); "
                          "its state is unknown until it can", self.entity_description.key,
                          what, text, exc_info=err)

    def _now(self) -> float:
        return time.time()

    @property
    def native_value(self) -> Any:
        description = self.entity_description
        now = self._now()
        try:
            value = description.value_fn(self.manager, now)
        except Exception as err:  # noqa: BLE001 - a state write must never fail on a figure
            self._failure("value", err)
            return None
        self._failed.pop("value", None)
        if description.daily and value is not None:
            day = datetime.fromtimestamp(now, tz=self.manager.tz).date().isoformat()
            if day != self._day:
                self._day, self._peak = day, 0.0
            value = max(value, self._peak)
            self._peak = value
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        description = self.entity_description
        if description.attrs_fn is None:
            return None
        try:
            attrs = description.attrs_fn(self.manager, self._now())
        except Exception as err:  # noqa: BLE001 - a state write must never fail on a figure
            self._failure("attributes", err)
            return None
        self._failed.pop("attributes", None)
        return attrs


class HotWaterActivitySensor(HotWaterEntityBase, SensorEntity):
    """What the hot water controller is doing and why: the latest line of its
    activity log (the same pattern as a room's, see RoomstatActivitySensor).

    The state's history is the log.  ``log`` (the recent lines, newest first)
    is unrecorded: only a new line changes it.
    """

    _attr_translation_key = "activity"
    _unrecorded_attributes = frozenset({"log"})

    def __init__(self, manager: Any, entry: ConfigEntry) -> None:
        super().__init__(manager, entry, DEVICE_HOT_WATER)
        self._attr_unique_id = f"{entry.entry_id}_activity"
        # Set while the manager writes a burst of lines one by one.
        self.pending_line: str | None = None

    @property
    def native_value(self) -> str | None:
        if self.pending_line is not None:
            return self.pending_line
        try:
            return self.manager.activity_state
        except Exception:  # noqa: BLE001 - a state write must never fail on the log
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        try:
            return {"log": self.manager.activity_log_lines()}
        except Exception:  # noqa: BLE001 - a state write must never fail on the log
            return {"log": []}
