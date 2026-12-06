"""The comfort state on the climate entity (ComfortStateMixin; 2.28.1).

The rule is HA-free (comfort.py).  Here: what it is fed and when, the
Comfort sensor's writes, persistence and diagnostics.

- **When**: once at the end of every regulation cycle, whatever path it took
  (regulated, off, summer, no data, the room sensor lost, waiting, an
  error): ``_async_regulation_cycle`` calls :meth:`_comfort_state_cycle` in
  its ``finally``.  Never on a sensor report: the state changes a handful of
  times a day.
- **The inputs**: a cycle that regulated is judged on what it decided with,
  read at its step 3 (:meth:`_comfort_state_note_inputs`, beside
  ``decided_as``): the setpoint, whether the room is heated, whether away
  mode is in charge.  A change by hand that lands while the cycle awaits
  its send is judged at the next cycle, as the regulator judges it.  A cycle
  that never got there (off, summer, no data, waiting, the room sensor lost,
  an error) reads them at its end.
- **The reading**: the one the cycle regulated on (``_comfort_room_c``):
  the last valid one while a short gap is bridged.  A cycle with no reading
  while the room sensor does not count as lost yet (the waiting path, the
  first cycles after a restart, a no-data cycle without one), and a cycle
  whose reading the fast-fall rule held (it fell 0.5 °C or more in a cycle:
  a draught or a glitch), leave the state and its memory as they were
  (``COMFORT_NOT_JUDGED``): the held reading may be long stale (the
  regulator keeps it through an Off), and a fall that goes on counts a
  cycle later.  Only a sensor that counts as lost (``COMFORT_LOST``) reads
  ``not_heating``, and its return is heating resumed.
- **Not heating**: Roomstat switched off, summer mode, a window holding the
  room (open, its open delay, its close delay and re-warm wait; not while a
  change by hand overrides it), a frost-level target
  (``regulation.frost_level``), or the room sensor lost.
- **Away**: away mode in charge (``_presence_ctrl.is_active``: nobody home,
  not a change by hand; the test the auto-tuner and preheat use): over the
  band reads ``cooling_down``, never ``too_warm``.
- **The day's counters** (2.28.2, comfort_day.py): after the state, the
  same evaluation counts the interval since the previous one to the state
  that one left, and the top-up this cycle made, if any
  (:meth:`_comfort_state_note_decision`: a regulated ``hold`` after another
  mode; the first regulated decision after a start or a reload only when
  its previous mode is known from the valve or a command on its way).
  Four sensors show them (state class ``total``, ``last_reset`` the instant
  the counters' cycle began, :meth:`comfort_day_last_reset`), each written
  at most every ``DAY_WRITE_INTERVAL_S`` while its state is being counted
  (at every change in the last ``DAY_WRITE_INTERVAL_S`` before local
  midnight), at once when its state ends or a top-up comes, and at the
  day's reset (a new ``last_reset`` starts a new cycle in Home Assistant's
  statistics, from 0).  Between writes they show the value last written,
  and a value of another day than the current one (ended, or ahead after a
  clock set back) reads 0, so a coordinator refresh after midnight writes
  the reset even with no cycle.  A failure is contained like the state's,
  with its own flag.
- **The sensor** is written only when its state or availability changes; it
  has no attributes.  A failure is logged once per distinct error with its
  traceback through the room's logger, the memory is forgotten and the
  sensor is unavailable until a cycle evaluates again.  It never stops the
  regulation.
"""
from __future__ import annotations

import datetime
import logging
import time
from typing import Any, NamedTuple

from homeassistant.components.climate import HVACMode
from homeassistant.util import dt as dt_util

from .comfort import NOT_HEATING, ComfortTracker
from .comfort_day import COUNTED, TOP_UPS, ComfortDay
from .parameters import ComfortConfig
from .regulation import MODE_HOLD, frost_level

_LOGGER = logging.getLogger(__name__)

# The cycle has not set the reading it regulated on (_comfort_room_c).
_UNSET: Any = object()
# No reading to judge this cycle (held by the fast-fall rule, or none yet
# while the sensor does not count as lost): state and memory stay.
COMFORT_NOT_JUDGED: Any = object()
# The room sensor counts as lost: not heating.
COMFORT_LOST: Any = object()

# The day's sensors (comfort_day.py): their keys, in the order shown.
DAY_KEYS: tuple[str, ...] = (*COUNTED, TOP_UPS)
# While a state is being counted its sensor is written at most this often
# (the hot water side's VOLATILE_REFRESH_S is the same 5 min).
DAY_WRITE_INTERVAL_S = 300.0
# Hours are shown to the thousandth (3.6 s); top-ups are whole.
HOURS_PLACES = 3


class ComfortInputs(NamedTuple):
    """What the comfort state judges a cycle on (besides the reading)."""

    target_c: float
    not_heating: str | None     # why the room is not heated (None: it is)
    away: bool                  # away mode in charge


class ComfortStateMixin:
    """The room's comfort state (sensor.<room>_comfort)."""

    def _comfort_state_setup(self) -> None:
        self._comfort_tracker = ComfortTracker(ComfortConfig())
        self._comfort_failure: str | None = None
        # The reading this cycle regulated on (set by the cycle's paths).
        self._comfort_room_c: Any = _UNSET
        # What this cycle decided with, read at its step 3 (None: read at
        # the end).
        self._comfort_inputs: ComfortInputs | None = None
        # What the sensor last showed: (state, available).
        self._comfort_written: tuple[str | None, bool] | None = None
        # The day's counters (2.28.2).
        self._comfort_day = ComfortDay(dt_util.get_default_time_zone())
        self._comfort_day_failure: str | None = None
        # A regulated decision has been made since the start (the first one
        # is never a top-up), and whether this cycle's was one.
        self._comfort_decided = False
        self._comfort_top_up = False
        # Per day's sensor: what it shows, the counters' day, available, and
        # when it was written: {key: (value, day, available, ts)}.
        self._comfort_day_shown: dict[str, tuple[Any, Any, bool, float]] = {}

    # -- inputs ---------------------------------------------------------------
    def _comfort_state_read_inputs(self) -> ComfortInputs:
        target = self._effective_setpoint()
        if self._summer_active:
            why = "summer mode"
        elif self._hvac_mode == HVACMode.OFF:
            why = "switched off"
        elif self._window_open() and not self._window_ctrl.overridden:
            why = "window"
        elif frost_level(target, self._config):
            why = "frost-level target"
        else:
            why = None
        return ComfortInputs(target, why, bool(self._presence_ctrl.is_active))

    def _comfort_state_note_inputs(self) -> None:
        """Keep what the cycle decides with (step 3).  Never raises: a
        failure leaves them to be read at the cycle's end."""
        try:
            self._comfort_inputs = self._comfort_state_read_inputs()
        except Exception:  # noqa: BLE001 - it must never stop the regulation
            self._comfort_inputs = None

    def _comfort_state_note_decision(self, prev_mode: str | None, mode: str,
                                     prev_known: bool = True) -> None:
        """A regulated decision (called by the regulated path after the
        regulator): a top-up is ``hold`` after another mode.  The first
        regulated decision after a start or a reload counts only when its
        previous mode is known (``prev_known``): taken back from a command
        still on its way or the setpoint the valve shows (``resume_mode``),
        or the valve read off on the first cycle (shut).  It is not known
        while the resume is still pending on a valve that is not off (no
        command on its way, and no setpoint shown at the start or on this
        first cycle: on its Tado schedule): the mode then is a default, not
        what the valve did.  Never raises."""
        try:
            self._comfort_top_up = (
                mode == MODE_HOLD
                and prev_mode != MODE_HOLD
                and (self._comfort_decided or bool(prev_known))
            )
            self._comfort_decided = True
        except Exception:  # noqa: BLE001 - it must never stop the regulation
            self._comfort_top_up = False

    def _comfort_state_reading(self) -> Any:
        room = self._comfort_room_c
        if room is _UNSET:
            room = (self.coordinator.data or {}).get("room_temp")
        if room is None:
            # No reading yet, the sensor not lost: nothing to judge.
            return COMFORT_NOT_JUDGED
        return room

    # -- the cycle ------------------------------------------------------------
    def _comfort_state_cycle(self, now: float) -> None:
        """Evaluate the comfort state for the cycle that just ended (it
        never raises)."""
        try:
            try:
                inputs = self._comfort_inputs or self._comfort_state_read_inputs()
                room = self._comfort_state_reading()
                reason = inputs.not_heating
                if reason is None and room is COMFORT_LOST:
                    reason = "room sensor lost"
                if reason is not None or room is not COMFORT_NOT_JUDGED:
                    self._comfort_tracker.update(
                        now,
                        heating=reason is None,
                        target_c=inputs.target_c,
                        room_c=room if reason is None else None,
                        reason=reason,
                        away=inputs.away,
                    )
                self._comfort_failure = None
            except Exception as err:  # noqa: BLE001 - it must never stop the regulation
                what = f"{type(err).__name__}: {err}"
                if what != self._comfort_failure:
                    self._comfort_failure = what
                    self._log(_LOGGER).exception("the comfort state failed")
                # Unavailable until a cycle evaluates again, then afresh.
                self._comfort_tracker.reset()
            finally:
                self._comfort_room_c = _UNSET
                self._comfort_inputs = None
            self._comfort_state_write()
        except Exception:  # noqa: BLE001 - not even the log or the write may stop it
            _LOGGER.debug("%s: comfort state write failed", self._config_entry.title,
                          exc_info=True)
        self._comfort_day_cycle(now)

    # -- the day's counters (2.28.2) -------------------------------------------
    def _comfort_day_cycle(self, now: float) -> None:
        """Count this cycle into today's counters and write the day's
        sensors that are due (it never raises)."""
        top_up, self._comfort_top_up = self._comfort_top_up, False
        try:
            try:
                self._comfort_day.tz = dt_util.get_default_time_zone()
                self._comfort_day.update(now, self.comfort_state, top_up=top_up)
                self._comfort_day_failure = None
            except Exception as err:  # noqa: BLE001 - it must never stop the regulation
                what = f"{type(err).__name__}: {err}"
                if what != self._comfort_day_failure:
                    self._comfort_day_failure = what
                    self._log(_LOGGER).exception("the comfort day counters failed")
            self._comfort_day_write(now)
        except Exception:  # noqa: BLE001 - not even the log or the write may stop it
            _LOGGER.debug("%s: comfort day write failed", self._config_entry.title,
                          exc_info=True)

    def _comfort_day_due(self, key: str, value: Any, day: Any, available: bool,
                         now: float) -> bool:
        """Whether ``key``'s sensor is to be written now (see the module
        docstring)."""
        shown = self._comfort_day_shown.get(key)
        if shown is None:
            return True
        old_value, old_day, old_available, written_ts = shown
        if (old_value, old_day, old_available) == (value, day, available):
            return False
        if old_available != available or old_day != day or not available:
            return True
        if value < old_value or not self._comfort_day.counting(key):
            # A reset, its state just ended, or a top-up (top-ups are never
            # "counting"): at once.
            return True
        if not 0.0 <= now - written_ts < DAY_WRITE_INTERVAL_S:
            return True
        return self._comfort_day.seconds_to_midnight(now) <= DAY_WRITE_INTERVAL_S

    def _comfort_day_write(self, now: float) -> None:
        """Write each day's sensor that is due."""
        sensors = getattr(self.coordinator, "comfort_day_entities", None) or {}
        available = self._comfort_day_failure is None
        day = self._comfort_day.day
        for key in DAY_KEYS:
            sensor = sensors.get(key)
            if sensor is None or getattr(sensor, "hass", None) is None:
                continue
            value = None
            if available and day is not None:
                value = self._comfort_day.value(key, now)
                if key != TOP_UPS:
                    value = round(value, HOURS_PLACES)
            if value is None and available:
                continue  # nothing counted yet
            if not self._comfort_day_due(key, value, day, available, now):
                continue
            self._comfort_day_shown[key] = (value, day, available, now)
            sensor.async_write_ha_state()

    def comfort_day_value(self, key: str) -> Any:
        """What ``key``'s sensor shows: the value last written, 0 once its
        day has ended (None before anything was counted, or after a
        failure)."""
        shown = self._comfort_day_shown.get(key)
        if shown is None:
            return None
        value, day, available, _ts = shown
        if not available or value is None or day is None:
            return None
        if self._comfort_day.day_of(time.time()) != day:
            return 0
        return value

    def comfort_day_last_reset(self, key: str) -> datetime.datetime | None:
        """``key``'s sensor's ``last_reset`` (state class ``total``), None
        while the sensor shows nothing: the instant the counters' cycle
        began (``ComfortDay.reset_ts``, kept while the date stays the same,
        a change of time zone included), or the current day's start while
        the counters' day is another; never earlier than one given before, for
        any of the four (``ComfortDay.floor_ts``, saved with the counters).

        Never earlier: when the counters' day goes back (a clock set back
        over midnight, a time zone further west), the 0 shown for it keeps
        the later ``last_reset``, which Home Assistant's statistics take as
        that cycle going down (sensor/recorder.py, 2026.11.0: within a
        cycle the sum follows the state).  With the earlier day's own, the
        0's row, timed before midnight in a period already compiled, is the
        start state of the next period and continues the earlier day's
        cycle: the sum fell by that day's whole total on the new day
        (replayed: -1.53 h; and -0.98 h after a reload while the date was
        behind, before the floor was saved)."""
        if self.comfort_day_value(key) is None:
            return None
        ts = self._comfort_day.last_reset_ts(time.time())
        return datetime.datetime.fromtimestamp(ts, self._comfort_day.tz)

    @property
    def comfort_day_available(self) -> bool:
        """False after a failure of the counters, until a cycle counts."""
        return self._comfort_day_failure is None

    def _comfort_day_show_restored(self) -> None:
        """At the start: the sensors show what was taken back (it never
        raises)."""
        try:
            self._comfort_day_write(time.time())
        except Exception:  # noqa: BLE001 - never stops the start
            _LOGGER.debug("%s: comfort day write failed", self._config_entry.title,
                          exc_info=True)

    def _comfort_state_write(self) -> None:
        """Write the Comfort sensor when what it shows changed."""
        shown = (self.comfort_state, self.comfort_state_available)
        if shown == self._comfort_written:
            return
        sensor = getattr(self.coordinator, "comfort_entity", None)
        if sensor is None or getattr(sensor, "hass", None) is None:
            return
        self._comfort_written = shown
        sensor.async_write_ha_state()

    # -- what the sensor reads -----------------------------------------------
    @property
    def comfort_state(self) -> str | None:
        """The state (None before the first evaluation, or after a failure)."""
        if self._comfort_failure is not None:
            return None
        return self._comfort_tracker.state

    @property
    def comfort_state_available(self) -> bool:
        """False after a failure, until a cycle evaluates again."""
        return self._comfort_failure is None

    # -- persistence and diagnostics -------------------------------------------
    def _comfort_state_save(self) -> dict[str, Any] | None:
        try:
            return self._comfort_tracker.to_dict()
        except Exception:  # noqa: BLE001 - a save must never fail on it
            return None

    def _comfort_day_save(self) -> dict[str, Any] | None:
        try:
            return self._comfort_day.to_dict()
        except Exception:  # noqa: BLE001 - a save must never fail on it
            return None

    def _comfort_day_restore(self, data: Any, now: float) -> None:
        """Take today's counters back (a save of another day, a malformed
        one or none starts at zero)."""
        try:
            self._comfort_day.tz = dt_util.get_default_time_zone()
            self._comfort_day.restore(data, now)
        except Exception:  # noqa: BLE001 - a bad save starts at zero
            self._comfort_day.reset()
            _LOGGER.debug("%s: comfort day counters not taken back",
                          self._config_entry.title, exc_info=True)

    def _comfort_state_restore(self, data: Any, now: float) -> None:
        """Take the saved memory back (a reload or restart keeps it; none
        saved, or older than an hour: the first cycle is heating resumed)."""
        try:
            if not self._comfort_tracker.restore(data, now):
                self._comfort_tracker.reset()
        except Exception:  # noqa: BLE001 - a bad save starts afresh
            self._comfort_tracker.reset()
            _LOGGER.debug("%s: comfort state save not taken back",
                          self._config_entry.title, exc_info=True)

    def comfort_state_diagnostics(self) -> dict[str, Any]:
        """The state and its memory, and why it is not heating."""
        t = self._comfort_tracker
        return {
            "state": self.comfort_state,
            "available": self.comfort_state_available,
            "not_heating_because": t.reason if t.state == NOT_HEATING else None,
            "memory": t.to_dict(),
            "band_c": t.cfg.band_c,
            "hysteresis_c": t.cfg.hysteresis_c,
            "warming_max_min": t.cfg.warming_max_s / 60.0,
            "failure": self._comfort_failure,
            "today": self._comfort_day.to_dict(),
            "today_failure": self._comfort_day_failure,
        }
