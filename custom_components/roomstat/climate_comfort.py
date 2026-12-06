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
- **The sensor** is written only when its state or availability changes; it
  has no attributes.  A failure is logged once per distinct error with its
  traceback through the room's logger, the memory is forgotten and the
  sensor is unavailable until a cycle evaluates again.  It never stops the
  regulation.
"""
from __future__ import annotations

import logging
from typing import Any, NamedTuple

from homeassistant.components.climate import HVACMode

from .comfort import NOT_HEATING, ComfortTracker
from .parameters import ComfortConfig
from .regulation import frost_level

_LOGGER = logging.getLogger(__name__)

# The cycle has not set the reading it regulated on (_comfort_room_c).
_UNSET: Any = object()
# No reading to judge this cycle (held by the fast-fall rule, or none yet
# while the sensor does not count as lost): state and memory stay.
COMFORT_NOT_JUDGED: Any = object()
# The room sensor counts as lost: not heating.
COMFORT_LOST: Any = object()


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
        }
