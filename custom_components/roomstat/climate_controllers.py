"""Internal state-machine controllers for RoomstatClimate.

These classes hold their own state and can be tested independently of Home
Assistant.  They only import HA helpers lazily (inside methods that schedule
timers), so a plain ``import`` in tests works without an HA bootstrap.

Architecture
------------
- ``WindowAutomationController``  – window-open/close delays & state;
  ``window_recovery_wait`` keeps heating off after a close while the room is
  still re-warming on its own
- ``PresenceAutomationController`` – presence-away delay & state
- ``SavedState``                  – lightweight snapshot dataclass
- ``PersistedAutomationState``    – automation snapshot that survives an HA
  restart or config-entry reload (stored via RestoreEntity extra data)
- ``normalize_restored_preset`` / ``resolve_boost_restore`` /
  ``window_startup_action`` / ``presence_startup_action`` – pure startup
  decisions used by ``async_added_to_hass``
- ``resolve_summer_state`` / ``summer_enforcement_needed`` – summer-mode lock
- ``TrvReading`` / ``read_trv`` / ``choose_trv`` / ``command_limits`` – read
  the configured TRV, or a fallback entity for the same room while it is
  unavailable, and keep commands inside the range it accepts right now
- ``trv_on_schedule`` – a TRV back on its own (Tado app) schedule holds no
  command of ours
- ``is_off_command`` – a shut command goes to the TRV as hvac mode off
- ``to_valve_step`` – a command on the setpoint step the TRV takes (a Tado
  cloud zone: half degrees)
- ``trv_setpoint_drifted`` / ``CommandPacer`` – re-send a command the TRV did
  not take, and keep commands from all rooms apart
- ``pending_command`` / ``resend_grace_s`` / ``trv_holds_command`` /
  ``CommandRecord`` – a command still on its way into the TRV's state (judged
  on the last one tried), a back-off for a TRV that keeps not showing one,
  and the last command kept across an entry reload
- ``heat_timer_duration`` / ``heat_timer_refresh_due`` / ``format_time_period``
  – maximum commands to a cloud TRV as Tado timer overlays (fail cold)
- ``cycle_stalled`` – the regulation watchdog's test
- ``OutOfBandMonitor`` – a room stuck too hot or too cold (the out-of-band
  binary sensor)
- ``plausible_c`` / ``integration_step`` – guards against faulty readings and
  pauses
- ``entity_problem`` / ``MissingEntityWatch`` / ``replace_entity_setting`` –
  notice a configured entity that was deleted, renamed or disabled (or a room
  sensor that stays unavailable), and replace it (the repairs in repairs.py)
- ``ScheduleController`` / ``parse_schedule_preset`` – follow an external
  schedule helper, with manual overrides that end at the next schedule change
  or after a configurable time (whichever comes first)
"""
from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Type alias for the cancel-callback returned by async_call_later
_CancelFn = Callable[[], None]
# Signature of async_call_later (or test stub)
_CallLaterFn = Callable[[Any, float, Callable], _CancelFn]

# Preset and state names used by the pure helpers in this module.  They mirror
# Home Assistant's PRESET_* values and const.PRESET_FROST_PROTECTION, which
# cannot be imported here without pulling in Home Assistant.
PRESET_COMFORT_NAME = "comfort"
PRESET_BOOST_NAME = "boost"
PRESET_FROST_NAME = "frost_protection"
PRESET_ECO_NAME = "eco"
PRESET_AWAY_NAME = "away"
_UNAVAILABLE_STATES = ("unavailable", "unknown")


@dataclass
class SavedState:
    """Snapshot of preset and temperature for later restoration."""

    preset: str | None = None
    temp: float | None = None


# ---------------------------------------------------------------------------
# Window automation
# ---------------------------------------------------------------------------

def _time_now() -> float:
    return time.time()


def window_recovery_wait(
    slope_c_per_s: float | None,
    waited_s: float,
    *,
    sensor_ok: bool,
    max_wait_s: float,
    rate_c_per_h: float,
) -> bool:
    """Whether heating should keep waiting after a window closed.

    After the configured close delay the room is usually still re-warming on
    its own (the walls, furniture and radiator kept their heat; 18 Oct 2026:
    +1.9 °C in 9 min, decelerating over 15-40 min).  Heating that joins in
    overshoots, and for 15 min the slope still carries the dip, so the
    predictions are blind.  Wait while the fresh slope (readings since the
    close) is unknown or shows the room rising at ``rate_c_per_h`` or more;
    give up waiting after ``max_wait_s`` from the close, or at once when the
    room sensor cannot show a recovery (``sensor_ok`` False).
    """
    if not sensor_ok or waited_s >= max_wait_s:
        return False
    if slope_c_per_s is None or not math.isfinite(slope_c_per_s):
        return True            # not enough fresh readings yet
    return slope_c_per_s * 3600.0 >= rate_c_per_h


def window_wait_bounds(
    closed_ts: float,
    close_delay_s: float,
    *,
    slope_known_ts: float | None,
    max_wait_s: float,
    sensor_ok: bool,
) -> tuple[float, float]:
    """When heating can come back after a window closed: the earliest and
    the latest time (epoch s), for the card and the activity log.

    The earliest is the configured close delay, or the regulation cycle
    that first gives the room's fresh slope (*slope_known_ts*, from
    ``SlopeEstimator.known_at``: until then :func:`window_recovery_wait`
    keeps waiting) if that comes later; the latest ``max_wait_s`` after the
    close, never before the configured delay.  A room sensor that can't
    show a recovery ends the wait at the configured delay (both the same).
    Between the two it ends at the first cycle whose fresh reading shows the
    room's own rise below the recovery rate (2.23.1: that cycle ends it, not
    the next 60-s poll).  Until 2.23.1 the earliest was the close plus the
    slope's bare 7.5-min span, and the wait ended at the poll after the
    cycle that knew: 8 Nov 2026, second bedroom, the card's 20:18:56 came
    and went, the slope was known at the 20:19:31 cycle, and the wait ended
    at the 20:20:26 poll, with the card on a bare "Window" meanwhile."""
    delay = max(0.0, float(close_delay_s))
    if not sensor_ok:
        end = closed_ts + delay
        return end, end
    latest = closed_ts + max(delay, float(max_wait_s))
    known = closed_ts if slope_known_ts is None else float(slope_known_ts)
    earliest = min(max(closed_ts + delay, known), latest)
    return earliest, latest


class WindowAutomationController:
    """Manages window-sensor automation with configurable open/close delays.

    State transitions::

        idle ──(open)──► open_pending ──(delay)──► active
                ▲                                      │
                │        (close)                       │
                └───────── close_pending ◄─────────────┘
                                │ (delay expires, room no longer
                                ▼  re-warming on its own)
                              idle

    The close delay is a minimum.  When it expires the entity asks
    :func:`window_recovery_wait` whether the room is still re-warming on
    its own and, if so, extends the delay (``extend_close_delay``) until it
    has slowed down or ``WINDOW_RECOVERY_MAX_S`` has passed since the close.

    A change by hand ends either wait: the close delay (``interrupt_close_delay``)
    or the open window itself, pending or active (``override_open``: then
    ``overridden`` until the sensor reports it shut).  Resume schedule goes
    back to either while it would still run (``resume_close_delay``,
    ``resume_open``).
    """

    def __init__(self) -> None:
        self.is_active: bool = False
        self._open_timer: _CancelFn | None = None
        self._close_timer: _CancelFn | None = None
        self._close_since: float | None = None
        self._close_delay_s: float = 0.0     # the configured delay of the wait running
        # A close delay a change by hand ended (``interrupt_close_delay``):
        # when the window closed and the configured delay, so Resume
        # schedule can go back to the wait (``resume_close_delay``).
        self._interrupted_since: float | None = None
        self._interrupted_delay_s: float = 0.0
        # The opening a change by hand overrode (``override_open``): the
        # room is regulated as if the window were shut until the sensor
        # reports it shut, and a repeated "on" (an attribute update, on ->
        # unavailable -> on) arms nothing.  Resume schedule goes back to
        # the window's frost protection (``resume_open``).
        self._overridden: bool = False
        self._saved: SavedState = SavedState()

    # ------------------------------------------------------------------
    # Read-only accessors
    # ------------------------------------------------------------------

    @property
    def close_delay_active(self) -> bool:
        """True while the post-close restoration timer is running."""
        return self._close_timer is not None

    @property
    def open_delay_active(self) -> bool:
        """True while the window-open delay runs (the frost action is due).

        More heat waits meanwhile (the entity's ``_hold_back``): the window
        is open and its off is due, and a heat command that an off follows
        within seconds may be the one a Tado valve keeps (25 Oct 2026, see
        MANUAL_SETTLE_S)."""
        return self._open_timer is not None and not self.is_active

    def close_delay_elapsed_s(self, now: float) -> float:
        """Seconds since the window closed (0 when no close delay runs)."""
        if self._close_since is None:
            return 0.0
        return max(0.0, now - self._close_since)

    @property
    def close_since(self) -> float | None:
        """When the window closed, while its close delay runs (else None)."""
        return self._close_since if self._close_timer is not None else None

    @property
    def close_delay_s(self) -> float:
        """The configured close delay of the wait running (0 when none)."""
        return self._close_delay_s if self._close_timer is not None else 0.0

    @property
    def interrupted_close(self) -> tuple[float, float] | None:
        """A close delay a change by hand ended: when the window closed and
        the configured delay (None when there is none to go back to)."""
        if self._interrupted_since is None:
            return None
        return self._interrupted_since, self._interrupted_delay_s

    @property
    def overridden(self) -> bool:
        """The window is open, and a change by hand overrode it: no frost
        protection until the sensor reports it shut and it opens again."""
        return self._overridden

    @property
    def open_in_charge(self) -> bool:
        """The window is open and its frost protection is due or running
        (not overridden, not yet closed): what a change by hand overrides."""
        if self._close_timer is not None:
            return False
        return self.is_active or self._open_timer is not None

    def get_saved(self) -> SavedState:
        """Return a copy of the currently saved preset/temperature."""
        return SavedState(preset=self._saved.preset, temp=self._saved.temp)

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def handle_window_opened(
        self,
        hass: Any,
        delay_s: float,
        on_open_action: Callable,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> None:
        """React to a window-opened event.

        Special case: if a close-delay timer is running (window reopened
        during the restore countdown), cancel that timer and stay in frost
        protection without restarting the open-delay countdown.

        An opening a change by hand overrode arms nothing: the sensor has
        not reported it shut since, so this is the same opening again.
        """
        if self._overridden:
            _LOGGER.debug("Window open event ignored – overridden by hand until it closes")
            return
        self.forget_interrupted_close()      # a new airing: that wait is over
        if self._close_timer is not None:
            self._close_timer()
            self._close_timer = None
            self._close_since = None
            self._close_delay_s = 0.0
            _LOGGER.debug("Window reopened during close delay – staying in frost protection")
            return

        # Already in window mode (e.g. the sensor went on → unavailable → on,
        # or only its attributes changed while "on"): do not arm a second open
        # action.  It would snapshot the current frost-protection preset as the
        # "previous" preset and the real pre-open preset would be lost.
        if self.is_active:
            _LOGGER.debug("Window open event ignored – window mode already active")
            return

        # The same open again (an attribute update while "on", or on ->
        # unavailable -> on): the delay runs from the first.  Restarting it
        # would put the window's off back by a whole delay on every update,
        # for as long as the sensor keeps reporting (and more heat waits
        # meanwhile, see open_delay_active).
        if self._open_timer is not None:
            _LOGGER.debug("Window open event ignored – the open delay already runs")
            return
        _cl = call_later or _get_call_later()
        self._open_timer = _cl(hass, delay_s, on_open_action)
        _LOGGER.debug("Window opened – frost-protection action in %ds", delay_s)

    def handle_window_closed(
        self,
        hass: Any,
        close_delay_s: float,
        on_timer_expire: Callable,
        *,
        call_later: _CallLaterFn | None = None,
        now: float | None = None,
    ) -> bool:
        """React to a window-closed event.

        Returns ``True`` when the caller should trigger an *immediate* restore
        (``close_delay_s == 0`` and the window-open mode was active).
        Returns ``False`` in all other cases (timer scheduled, nothing to do).
        ``now`` (``time.time()`` by default) marks when the window closed, for
        :meth:`close_delay_elapsed_s`.
        """
        if self._open_timer is not None:
            self._open_timer()
            self._open_timer = None
        if self._close_timer is not None:
            self._close_timer()
            self._close_timer = None
        self._close_since = None
        self._close_delay_s = 0.0
        self.forget_interrupted_close()
        self._overridden = False             # shut: the next opening acts again

        if not self.is_active:
            # Window closed before the open-delay fired, or after a change
            # by hand overrode it – nothing to restore.
            return False

        if close_delay_s > 0:
            _cl = call_later or _get_call_later()
            self._close_timer = _cl(hass, close_delay_s, on_timer_expire)
            self._close_since = _time_now() if now is None else now
            self._close_delay_s = float(close_delay_s)
            _LOGGER.debug("Window closed – restoring previous preset in %ds", close_delay_s)
            return False

        # Zero delay: caller should restore immediately (synchronously)
        return True

    def extend_close_delay(
        self,
        hass: Any,
        delay_s: float,
        on_timer_expire: Callable,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> None:
        """Re-arm the close timer: the room is still re-warming on its own.

        Called from the close timer's own callback, so the previous timer has
        already fired; the close delay stays active and ``close_since`` is
        kept, so the wait is bounded from the close, not from each poll.
        """
        if not self.is_active:
            return
        if self._close_since is None:
            self._close_since = _time_now()
        _cl = call_later or _get_call_later()
        self._close_timer = _cl(hass, delay_s, on_timer_expire)

    def stop_close_timer(self) -> None:
        """The wait ends before its pending timer fires (a regulation
        cycle's fresh reading shows the room has stopped re-warming,
        2.23.1): cancel the timer, so it can't fire after the restore.  The
        caller restores next (:meth:`restore`)."""
        if self._close_timer is not None:
            self._close_timer()

    def interrupt_close_delay(self) -> None:
        """A change by hand ends the close delay: its timer is cancelled,
        and when the window closed is kept for :meth:`resume_close_delay`.
        The caller restores the saved state (:meth:`restore`) next."""
        if self._close_timer is None:
            return
        self._interrupted_since = self._close_since
        self._interrupted_delay_s = self._close_delay_s
        self._close_timer()
        self._close_timer = None

    def resume_close_delay(
        self,
        hass: Any,
        delay_s: float,
        on_timer_expire: Callable,
        saved: SavedState,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> bool:
        """Go back to the close delay a change by hand ended (Resume
        schedule): active again with *saved* as what the end of the wait
        restores, the close timer armed in *delay_s*, and the wait still
        counted from the close.  False (nothing changed) when there is no
        such wait, or the window is open or pending again."""
        if self._interrupted_since is None or self.is_active or self._open_timer is not None:
            return False
        _cl = call_later or _get_call_later()
        self._saved = SavedState(preset=saved.preset, temp=saved.temp)
        self.is_active = True
        self._close_since = self._interrupted_since
        self._close_delay_s = self._interrupted_delay_s
        self._close_timer = _cl(hass, delay_s, on_timer_expire)
        self.forget_interrupted_close()
        return True

    def forget_interrupted_close(self) -> None:
        """No going back to an ended close delay (a new airing, the room
        switched off or on by hand, or the wait would be over)."""
        self._interrupted_since = None
        self._interrupted_delay_s = 0.0

    def override_open(self) -> bool:
        """A change by hand overrides the open window (owner, 3 Nov 2026:
        the same as after the sensor reports it shut): the open delay is
        cancelled, and the window is overridden until the sensor reports it
        shut.  The caller restores the saved state (:meth:`restore`) first
        when the window was active.  False (nothing changed) when no open
        window is in charge."""
        if not self.open_in_charge:
            return False
        if self._open_timer is not None:
            self._open_timer()
            self._open_timer = None
        self._overridden = True
        return True

    def mark_overridden(self) -> None:
        """Take back an override at startup (the restore data says so and
        the sensor has not reported the window shut): a repeated "on" arms
        nothing."""
        if not self.is_active:
            self._overridden = True

    def resume_open(self, saved: SavedState) -> bool:
        """Go back to the window's frost protection after an override
        (Resume schedule while it is still open): active again, with
        *saved* as what the close restores.  False when not overridden."""
        if not self._overridden or self.is_active:
            return False
        self._overridden = False
        self._saved = SavedState(preset=saved.preset, temp=saved.temp)
        self.is_active = True
        return True

    def forget_override(self) -> None:
        """No override any more (switched off or on by hand, the sensor
        gone or found shut at startup): the next "on" acts again."""
        self._overridden = False

    # ------------------------------------------------------------------
    # State mutations called by the climate entity
    # ------------------------------------------------------------------

    def open_timer_fired(self) -> None:
        """The open delay has run out (the timer's callback has started):
        nothing is pending any more, whether the action then activates or
        is skipped (window mode already on, summer, the sensor shut)."""
        self._open_timer = None

    def activate(self, preset: str, temp: float | None) -> None:
        """Record the pre-open state and mark window automation as active."""
        self._open_timer = None
        self._saved = SavedState(preset=preset, temp=temp)
        self.is_active = True

    def restore(self) -> SavedState:
        """Clear active state and return the saved preset/temp for restoration."""
        saved = SavedState(preset=self._saved.preset, temp=self._saved.temp)
        self._close_timer = None
        self._close_since = None
        self._close_delay_s = 0.0
        self._saved = SavedState()
        self.is_active = False
        return saved

    def update_saved(self, preset: str, temp: float | None) -> None:
        """Update the saved preset/temp without changing active state.

        Used when the user changes preset while frost protection is active
        so that the new preset is restored when the window closes.
        """
        self._saved = SavedState(preset=preset, temp=temp)

    def cancel_timers(self) -> None:
        """Cancel pending timers but keep the active flag and saved state.

        Used on entity removal so the automation snapshot can still be
        persisted and re-armed after a restart or reload.
        """
        if self._open_timer:
            self._open_timer()
            self._open_timer = None
        if self._close_timer:
            self._close_timer()
            self._close_timer = None
        self._close_since = None
        self._close_delay_s = 0.0

    def cancel_all(self) -> None:
        """Cancel all timers and reset to idle state (e.g. user override)."""
        self.cancel_timers()
        self.forget_interrupted_close()
        self._overridden = False
        self.is_active = False
        self._saved = SavedState()


# ---------------------------------------------------------------------------
# Presence automation
# ---------------------------------------------------------------------------

class PresenceAutomationController:
    """Manages presence-sensor automation with configurable away/home delays.

    State transitions::

        home ──(away)──► away_pending ──(delay)──► active ──(home)──► home_pending ──(delay)──► home
          ▲                                         │  ▲  (away cancels home timer)                │
          └─────────────────────────────────────────┼──┼───────────────────────────────────────────┘
                                   (change by hand) │  │ (limit ran out, Away or
                                                    ▼  │  Resume schedule by hand)
                                                  override ──(home)──► home_pending ──(delay)──► home

    A change made by hand while nobody is home (a temperature, a preset, a
    boost) takes effect at once: the controller leaves ``active`` for
    ``override``, where the room is regulated as if someone were home.  The
    override lasts until someone is home – then nothing is restored, the
    change simply stays – or at most ``limit`` seconds after the change
    (0 = no limit), when the room goes back to away.  23 Oct 2026: on the way
    home the owner pressed Comfort ~30 times over 2 min and every press was
    only saved for the return; the rooms got heat when he walked in.

    An Off picked by hand (frost protection) while nobody is home, or one
    the room was in when everyone left, is an override with no limit that
    ends when someone is home (``off_until_home``): the room then goes back
    to the schedule instead of keeping the Off (owner, 27 Oct 2026).

    While the home delay runs (``home_pending``) the room is still held by
    away mode or the override, but someone has been counted home:
    ``home_at`` is when the delay ends and ``arriving`` says so (2.27.6,
    display only: the card and the activity line say someone is home rather
    than nobody; the delay and what it restores are unchanged).
    """

    def __init__(self) -> None:
        self.is_active: bool = False
        self._away_timer: _CancelFn | None = None
        self._home_timer: _CancelFn | None = None
        # Wall-clock end of the home delay while its timer runs (else None).
        self.home_at: float | None = None
        self._saved: SavedState = SavedState()
        # Override: nobody is home, but a change by hand holds away off.
        self.override_active: bool = False
        # Wall-clock end of the override (None = until someone is home).
        self.override_until: float | None = None
        self._override_timer: _CancelFn | None = None
        # What away mode had saved before the change by hand: the room goes
        # back to it when the change is cancelled (Away picked by hand).
        self._before_override: SavedState = SavedState()
        # The change is an Off picked by hand: it lasts until someone is
        # home, and coming home brings back the schedule.
        self.off_until_home: bool = False

    @property
    def nobody_home(self) -> bool:
        """True while the room is away, or held off away by a change by hand."""
        return self.is_active or self.override_active

    @property
    def arriving(self) -> bool:
        """Someone has been counted home and the home delay runs: the room
        is still held by away mode or the override until ``home_at``."""
        return self.home_at is not None and self.nobody_home

    def _cancel_home_timer(self) -> None:
        if self._home_timer is not None:
            self._home_timer()
            self._home_timer = None
        self.home_at = None

    def home_timer_fired(self) -> None:
        """The home-delay timer has fired (its action is running)."""
        self._home_timer = None
        self.home_at = None

    def handle_presence_away(
        self,
        hass: Any,
        delay_s: float,
        on_away_action: Callable,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> None:
        """React to a presence-away event; schedule the away action.

        If a home-delay timer is pending (presence flickered Home then back to
        Away), cancel it so that the restore never fires and away stays active.

        If already active (rooms already in AWAY mode), only cancel the home
        timer – do **not** schedule a new away timer, because that would
        overwrite the saved pre-away state with the current AWAY preset.
        """
        # Cancel any pending home-delay timer (flicker protection)
        if self._home_timer is not None:
            _LOGGER.debug("Presence away during home delay – cancelled restore, staying away")
        self._cancel_home_timer()

        # Already in away mode: nothing more to do.  Starting a new away
        # timer would cause _async_presence_away_action to overwrite the
        # saved preset with PRESET_AWAY, destroying the original state.
        # Held off away by a change by hand: that change carries on.
        if self.is_active or self.override_active:
            _LOGGER.debug("Presence away event ignored – already away or overridden")
            return

        if self._away_timer is not None:
            self._away_timer()
        _cl = call_later or _get_call_later()
        self._away_timer = _cl(hass, delay_s, on_away_action)
        _LOGGER.debug("Presence away – switching to AWAY preset in %ds", delay_s)

    def handle_presence_home(
        self,
        hass: Any = None,
        delay_s: float = 0,
        on_home_action: Callable | None = None,
        *,
        call_later: _CallLaterFn | None = None,
        now: float | None = None,
    ) -> bool:
        """React to a presence-home event; cancel any pending away timer.

        When *delay_s* is 0 (or the controller is not active), behaves as
        before: returns ``True`` when the caller should trigger an immediate
        restore (presence-away mode was active).

        When *delay_s* > 0 **and** the controller is active, a home-delay
        timer is scheduled instead of restoring immediately.  The method
        returns ``False`` in that case so the caller does **not** restore yet.

        An override is ended the same way (after the home delay, so a flicker
        back to away keeps it): the caller's restore then keeps the change.
        ``home_at`` is when the delay ends (*now*, default the clock, plus
        *delay_s*).
        """
        if self._away_timer is not None:
            self._away_timer()
            self._away_timer = None

        if not (self.is_active or self.override_active):
            return False

        if delay_s > 0 and on_home_action is not None:
            # Cancel any previously pending home timer
            self._cancel_home_timer()
            _cl = call_later or _get_call_later()
            self._home_timer = _cl(hass, delay_s, on_home_action)
            self.home_at = (time.time() if now is None else now) + delay_s
            _LOGGER.debug("Presence home – restoring preset in %ds", delay_s)
            return False

        # No delay: immediate restore
        return True

    def get_saved(self) -> SavedState:
        """Return a copy of the currently saved preset/temperature."""
        return SavedState(preset=self._saved.preset, temp=self._saved.temp)

    def away_timer_fired(self) -> None:
        """The away-delay timer has fired (its action is running)."""
        self._away_timer = None

    def activate(self, preset: str, temp: float | None) -> None:
        """Record the pre-away state and mark presence automation as active."""
        self._away_timer = None
        self.end_override()
        self._saved = SavedState(preset=preset, temp=temp)
        self.is_active = True

    def restore(self) -> SavedState:
        """Clear active state and return the saved preset/temp for restoration.

        An override ends too; it has nothing saved (the change by hand is
        the room's state), so an empty snapshot comes back.
        """
        self._cancel_home_timer()
        self.end_override()
        saved = SavedState(preset=self._saved.preset, temp=self._saved.temp)
        self._saved = SavedState()
        self.is_active = False
        return saved

    # ------------------------------------------------------------------
    # Override: a change by hand while nobody is home
    # ------------------------------------------------------------------

    def start_override(
        self,
        hass: Any,
        now: float,
        limit_s: float,
        on_expire: Callable,
        *,
        off_until_home: bool = False,
        call_later: _CallLaterFn | None = None,
    ) -> None:
        """A change by hand while nobody is home: hold away off.

        Leaves ``active`` and lasts until someone is home, or ``limit_s``
        from *now* (0 = no limit).  A further change restarts the limit.  A
        pending home-delay timer is kept: its restore ends the override.
        The pre-away state is no longer restored on coming home (the change
        replaces it) but kept for a cancel (:meth:`get_before_override`).
        ``off_until_home``: the change is an Off that ends with the absence
        (each change sets or clears it).
        """
        if self._away_timer is not None:
            self._away_timer()
            self._away_timer = None
        self._cancel_override_timer()
        if self.is_active:
            self._before_override = self._saved
        self.is_active = False
        self._saved = SavedState()
        self.override_active = True
        self.off_until_home = off_until_home
        if limit_s > 0:
            self.override_until = now + limit_s
            _cl = call_later or _get_call_later()
            self._override_timer = _cl(hass, limit_s, on_expire)
        else:
            self.override_until = None

    def end_override(self) -> bool:
        """End an override (someone is home, or back to away).

        Returns True when one was running.
        """
        was = self.override_active
        self._cancel_override_timer()
        self.override_active = False
        self.override_until = None
        self._before_override = SavedState()
        self.off_until_home = False
        return was

    def override_timer_fired(self) -> None:
        """The override's limit ran out (its timer has already fired)."""
        self._override_timer = None
        self.override_active = False
        self.override_until = None
        self._before_override = SavedState()
        self.off_until_home = False

    def extend_override(
        self,
        hass: Any,
        now: float,
        delay_s: float,
        on_expire: Callable,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> None:
        """Keep a running override for another *delay_s* (its limit fired,
        but going back to away would heat more than the change does)."""
        if not self.override_active or delay_s <= 0:
            return
        self._cancel_override_timer()
        self.override_until = now + delay_s
        _cl = call_later or _get_call_later()
        self._override_timer = _cl(hass, delay_s, on_expire)

    def clear_limit(self) -> None:
        """Keep a running override with no limit (until someone is home)."""
        self._cancel_override_timer()
        if self.override_active:
            self.override_until = None

    def get_before_override(self) -> SavedState:
        """What away mode had saved before the change by hand (a copy)."""
        return SavedState(
            preset=self._before_override.preset, temp=self._before_override.temp
        )

    def override_remaining_s(self, now: float) -> float | None:
        """Seconds left on the override (None when none runs or it has no limit)."""
        if not self.override_active or self.override_until is None:
            return None
        return max(0.0, self.override_until - now)

    def load_override(
        self,
        until: float | None,
        before: SavedState | None = None,
        *,
        off_until_home: bool = False,
    ) -> None:
        """Take back a persisted override (startup); no timer yet, see rearm."""
        self._cancel_override_timer()
        self.is_active = False
        self.override_active = True
        self.override_until = None if off_until_home else until
        self._before_override = before or SavedState()
        self.off_until_home = off_until_home

    def rearm_override(
        self,
        hass: Any,
        now: float,
        on_expire: Callable,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> bool:
        """Re-arm a loaded override's timer for the rest of its limit.

        Returns True when the limit ran out while HA was down: the timer is
        then armed to fire at once, so the expiry is handled as at any other
        time (back to away, or kept when the change heats no more than away).
        A clock that went back cannot make the remaining time longer than it
        was: ``until`` is kept.
        """
        if not self.override_active or self.override_until is None:
            return False
        remaining = max(0.0, self.override_until - now)
        self._cancel_override_timer()
        _cl = call_later or _get_call_later()
        self._override_timer = _cl(hass, remaining, on_expire)
        return remaining == 0.0

    def _cancel_override_timer(self) -> None:
        if self._override_timer is not None:
            self._override_timer()
            self._override_timer = None

    def update_saved(self, preset: str, temp: float | None) -> None:
        """Update the saved preset/temp without changing active state.

        Used when an external preset change arrives while away mode is active
        so that the new preset is restored when presence returns.
        """
        self._saved = SavedState(preset=preset, temp=temp)

    def cancel_timer(self) -> None:
        """Cancel the pending timers without changing the active flags.

        The override keeps its end time, so it is persisted and re-armed
        after a restart or reload (see :meth:`rearm_override`).
        """
        if self._away_timer is not None:
            self._away_timer()
            self._away_timer = None
        self._cancel_home_timer()
        self._cancel_override_timer()


# ---------------------------------------------------------------------------
# Persistence across restart / reload (pure logic, no HA imports)
# ---------------------------------------------------------------------------

def _as_opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _as_opt_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


@dataclass
class PersistedAutomationState:
    """Automation state that must survive an HA restart or entry reload.

    The climate entity exposes this through ``extra_restore_state_data`` and
    reads it back in ``async_added_to_hass`` to re-arm the controllers.
    """

    window_active: bool = False
    window_saved: SavedState = field(default_factory=SavedState)
    # A change by hand overrode the open window (2.22.0): no frost
    # protection until the sensor reports it shut (a reload, which every
    # preset temperature change causes, must not re-arm it).
    window_overridden: bool = False
    presence_active: bool = False
    presence_saved: SavedState = field(default_factory=SavedState)
    # Nobody home, but a change by hand holds away off (until = wall-clock
    # end of its limit, None = until someone is home).
    presence_override_active: bool = False
    presence_override_until: float | None = None
    presence_override_before: SavedState = field(default_factory=SavedState)
    # The change by hand is an Off that lasts until someone is home (2.12.0;
    # None: a snapshot from before, read with the 2.12.0 rules at startup).
    presence_override_off_until_home: bool | None = None
    # Wall-clock end of a running boost (0.0 = no boost running).
    boost_end_ts: float = 0.0
    # Preset/temperature to return to when the boost ends.
    boost_saved: SavedState = field(default_factory=SavedState)
    # Summer mode was locking the thermostat (used to leave summer mode
    # correctly when the switch was turned off while HA was down).
    summer_active: bool = False
    # Schedule following: last valid schedule preset and a manual override.
    schedule_preset: str | None = None
    schedule_override_active: bool = False
    schedule_override_until: float | None = None
    schedule_override_sticky: bool = False

    VERSION = 1

    def as_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-safe dict."""
        return {
            "version": self.VERSION,
            "window_active": self.window_active,
            "window_saved_preset": self.window_saved.preset,
            "window_saved_temp": self.window_saved.temp,
            "window_overridden": self.window_overridden,
            "presence_active": self.presence_active,
            "presence_saved_preset": self.presence_saved.preset,
            "presence_saved_temp": self.presence_saved.temp,
            "presence_override_active": self.presence_override_active,
            "presence_override_until": self.presence_override_until,
            "presence_override_before_preset": self.presence_override_before.preset,
            "presence_override_before_temp": self.presence_override_before.temp,
            "presence_override_off_until_home": self.presence_override_off_until_home,
            "boost_end_ts": self.boost_end_ts,
            "boost_saved_preset": self.boost_saved.preset,
            "boost_saved_temp": self.boost_saved.temp,
            "summer_active": self.summer_active,
            "schedule_preset": self.schedule_preset,
            "schedule_override_active": self.schedule_override_active,
            "schedule_override_until": self.schedule_override_until,
            "schedule_override_sticky": self.schedule_override_sticky,
        }

    @classmethod
    def from_dict(cls, data: Any) -> PersistedAutomationState | None:
        """Parse a stored dict; return None when it is missing or unusable."""
        if not isinstance(data, Mapping) or "version" not in data:
            return None
        return cls(
            window_active=data.get("window_active") is True,
            window_saved=SavedState(
                preset=_as_opt_str(data.get("window_saved_preset")),
                temp=_as_opt_float(data.get("window_saved_temp")),
            ),
            window_overridden=data.get("window_overridden") is True,
            presence_active=data.get("presence_active") is True,
            presence_saved=SavedState(
                preset=_as_opt_str(data.get("presence_saved_preset")),
                temp=_as_opt_float(data.get("presence_saved_temp")),
            ),
            presence_override_active=data.get("presence_override_active") is True,
            presence_override_until=_as_opt_float(data.get("presence_override_until")),
            presence_override_before=SavedState(
                preset=_as_opt_str(data.get("presence_override_before_preset")),
                temp=_as_opt_float(data.get("presence_override_before_temp")),
            ),
            presence_override_off_until_home=_as_opt_bool(
                data.get("presence_override_off_until_home")
            ),
            boost_end_ts=_as_opt_float(data.get("boost_end_ts")) or 0.0,
            boost_saved=SavedState(
                preset=_as_opt_str(data.get("boost_saved_preset")),
                temp=_as_opt_float(data.get("boost_saved_temp")),
            ),
            summer_active=data.get("summer_active") is True,
            schedule_preset=_as_opt_str(data.get("schedule_preset")),
            schedule_override_active=data.get("schedule_override_active") is True,
            schedule_override_until=_as_opt_float(data.get("schedule_override_until")),
            schedule_override_sticky=data.get("schedule_override_sticky") is True,
        )


def normalize_restored_preset(
    preset: str,
    persisted: PersistedAutomationState | None,
    legacy_window_active: bool = False,
) -> str:
    """Return the preset to resume with after a restart or reload.

    With a persisted automation snapshot every preset is kept as-is; a
    window-driven frost protection is forced back to frost so the re-armed
    window controller and the preset agree.  BOOST is kept here and resolved
    by :func:`resolve_boost_restore`.

    Without a snapshot (first start after upgrading from a version that did
    not persist it) BOOST falls back to COMFORT (its timer is gone) and frost
    protection falls back to COMFORT only when the restored state says the
    window automation had set it (``legacy_window_active``).  A frost
    protection preset the user selected is kept.
    """
    if persisted is not None:
        if persisted.window_active:
            return PRESET_FROST_NAME
        return preset
    if preset == PRESET_BOOST_NAME:
        return PRESET_COMFORT_NAME
    if preset == PRESET_FROST_NAME and legacy_window_active:
        return PRESET_COMFORT_NAME
    return preset


@dataclass
class BoostRestore:
    """Outcome of :func:`resolve_boost_restore`."""

    resume: bool
    remaining_s: float = 0.0
    fallback: SavedState = field(default_factory=SavedState)


def resolve_boost_restore(
    persisted: PersistedAutomationState | None,
    now: float,
) -> BoostRestore:
    """Decide how a restored BOOST preset continues after restart/reload.

    ``resume=True`` → restart the boost timer for ``remaining_s`` seconds.
    ``resume=False`` → the boost already ended while HA was down; switch to
    ``fallback`` (the pre-boost preset, COMFORT if unknown).
    """
    saved = persisted.boost_saved if persisted is not None else SavedState()
    fallback = SavedState(
        preset=saved.preset or PRESET_COMFORT_NAME,
        temp=saved.temp,
    )
    if persisted is not None and persisted.boost_end_ts > now:
        return BoostRestore(
            resume=True, remaining_s=persisted.boost_end_ts - now, fallback=fallback
        )
    return BoostRestore(resume=False, fallback=fallback)


# Startup actions returned by the *_startup_action helpers
STARTUP_NONE = "none"          # nothing to do
STARTUP_KEEP = "keep"          # keep the re-armed automation active
STARTUP_RESTORE = "restore"    # restore the saved preset now
STARTUP_ARM_OPEN = "arm_open"  # window is open: start the normal open delay


def window_startup_action(
    active: bool,
    sensor_configured: bool,
    sensor_state: str | None,
) -> str:
    """Reconcile a (re-armed) window controller with the sensor at startup."""
    if active:
        if not sensor_configured:
            # Sensor removed from the config while frost was active – nothing
            # would ever end window mode, so restore now.
            return STARTUP_RESTORE
        if sensor_state == "off":
            # Window closed while HA was down.
            return STARTUP_RESTORE
        # Still open, or not reported yet (unavailable / unknown / not loaded):
        # stay in window mode; the state listener handles the next change.
        return STARTUP_KEEP
    if sensor_configured and sensor_state == "on":
        return STARTUP_ARM_OPEN
    return STARTUP_NONE


def presence_startup_action(
    active: bool,
    sensor_configured: bool,
    sensor_state: str | None,
) -> str:
    """Reconcile a re-armed presence controller with the sensor at startup.

    Only covers the re-armed (active) case; an inactive controller is handled
    by the regular startup logic in the climate entity.
    """
    if not active:
        return STARTUP_NONE
    if not sensor_configured:
        return STARTUP_RESTORE
    if sensor_state is None or sensor_state in _UNAVAILABLE_STATES or sensor_state == "off":
        return STARTUP_KEEP
    return STARTUP_RESTORE


# ---------------------------------------------------------------------------
# Summer mode (pure logic)
# ---------------------------------------------------------------------------

def resolve_summer_state(entity_state: str | None, current: bool) -> bool:
    """Return whether summer mode is active for a given switch state.

    Only a definite ``on`` / ``off`` changes the lock.  ``unavailable``,
    ``unknown`` or a missing entity keep the current value, so a flaky helper
    can never unlock (or lock) the heating by accident.
    """
    if entity_state == "on":
        return True
    if entity_state == "off":
        return False
    return current


def summer_enforcement_needed(trv_state: str | None) -> bool:
    """Return True when the TRV must be switched off again for the summer lock.

    The summer lock holds the valve in hvac mode ``off`` (2.8.4; a 5 °C
    setpoint before).  Anything else (heat at any setpoint, or ``auto``: the
    valve back on its Tado schedule, which the owner does not use) is sent
    OFF again.  Nothing is sent while the TRV is missing or unavailable (the
    command could not be delivered).
    """
    if trv_state is None or trv_state in _UNAVAILABLE_STATES:
        return False
    return trv_state != "off"


# ---------------------------------------------------------------------------
# TRV source: the configured valve, or a fallback entity for the same room
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TrvReading:
    """What one TRV climate entity tells us this cycle."""

    entity_id: str | None
    internal_c: float | None = None   # the TRV's own temperature reading
    setpoint_c: float | None = None   # the setpoint it currently holds
    is_fallback: bool = False
    # The setpoint range the entity accepts right now.  Home Assistant checks
    # a command against it, and it can depend on the mode: a HomeKit Tado
    # valve accepts 5-25 °C in heat mode but 7-35 °C while it is off.
    min_c: float | None = None
    max_c: float | None = None
    off: bool = False                 # the entity is in hvac mode "off"
    # Read through a polled cloud API (e.g. the Tado integration): its
    # readings and setpoint can be minutes old.
    is_cloud: bool = False
    # Back on its own schedule (Tado app), holding no overlay of ours: a
    # timer overlay ran out, or the overlay was ended from the app (see
    # trv_on_schedule).  Kept apart from ``off``: an OFF of ours is an
    # overlay, an Off block of the schedule is not.
    scheduled: bool = False
    # The valve says it is heating (the entity's ``hvac_action``: the Tado
    # cloud reports it from the zone's heating power, HomeKit from the
    # valve itself).  None when the entity does not say.
    heating: bool | None = None
    # The setpoint step the entity takes (its ``target_temp_step``): 0.5 on
    # a Tado cloud zone, which holds 17.7 as 17.5.  None when it does not
    # say (see to_valve_step).
    step_c: float | None = None

    @property
    def slow(self) -> bool:
        """Readings arrive by cloud polling: allow longer before a command
        that does not show up counts as lost."""
        return self.is_fallback or self.is_cloud

    @property
    def usable(self) -> bool:
        return self.entity_id is not None and self.internal_c is not None

    @property
    def shut_without_setpoint(self) -> bool:
        """The valve is shut with no setpoint to compare a command with: off,
        or on an Off block of its schedule.  A frost-level command is then
        already in effect."""
        return self.off or (self.scheduled and self.setpoint_c is None)


# What the thermostat reports as its hvac_action (Home Assistant's HVACAction
# values; the entity maps them).
HVAC_ACTION_OFF = "off"
HVAC_ACTION_HEATING = "heating"
HVAC_ACTION_IDLE = "idle"

# A setpoint this far over the valve's own reading counts as heating, when
# nothing tells whether the valve is open (hvac_action_from's last rule).
ASKING_MARGIN_C = 0.05


def hvac_action_from(
    *, switched_off: bool, heating_pct: Any, trv: TrvReading
) -> str:
    """The thermostat's ``hvac_action``: whether the valve is really open
    (2.28.8), first from what is known best:

    - Roomstat switched off: ``off``.
    - The zone's heating power (the room's heating power sensor, the
      coordinator's ``heating_power``, the reading the out-of-band monitor
      and the lost-off check use; *heating_pct* None when no sensor is set
      or its value is unusable, and anything not a finite number counts as
      unusable): ``heating`` above 0 %, else ``idle``.  Above 0, not a
      threshold such as the lost-off check's 20 %: this is "the zone calls
      for heat", as the hot water side reads a room's zone
      (``HotWaterManager._zone_reads``: ``power > 0``), and the Tado cloud
      derives the zone's own ``hvac_action`` from the same figure.  A valve
      pulsing at 5 % is open, and the boiler fires for it.
    - The TRV in use says what it is doing (``TrvReading.heating``, its own
      ``hvac_action``: HomeKit's from the valve, the Tado cloud's from the
      zone's heating power): that.
    - Nothing known about the valve: ``heating`` while its setpoint is over
      its own reading (by more than ``ASKING_MARGIN_C``), else ``idle``,
      the rule before 2.28.8.

    The real valve state wins over the setpoint in every case: a valve
    that is off, or back on its Tado schedule, reads by the same order.
    Why: a Tado valve often stays shut on a small push over its reading
    (see "The Tado needs strong signals"), so a setpoint over the reading
    is the thermostat asking, not heating.  12 Dec 2026 03:14, living room
    and second bedroom both on target in hold, each valve told 0.3-0.5 over
    its reading, both zones at 0 % and the boiler idle: the dashboard read
    "Heating · Living Room, Second Bedroom"."""
    if switched_off:
        return HVAC_ACTION_OFF
    if (
        isinstance(heating_pct, (int, float)) and not isinstance(heating_pct, bool)
        and math.isfinite(heating_pct)
    ):
        return HVAC_ACTION_HEATING if heating_pct > 0 else HVAC_ACTION_IDLE
    if trv.heating is not None:
        return HVAC_ACTION_HEATING if trv.heating else HVAC_ACTION_IDLE
    if (
        trv.internal_c is not None and trv.setpoint_c is not None
        and trv.setpoint_c > trv.internal_c + ASKING_MARGIN_C
    ):
        return HVAC_ACTION_HEATING
    return HVAC_ACTION_IDLE


# Readings outside this range are sensor faults (a reboot reporting 0 °C, an
# error code), never a real room or radiator: they are treated as missing.
_PLAUSIBLE_C = (-30.0, 60.0)


def plausible_c(value: Any) -> float | None:
    """A finite temperature inside the plausible range, else None."""
    v = _as_opt_float(value)
    if v is None or not _PLAUSIBLE_C[0] <= v <= _PLAUSIBLE_C[1]:
        return None
    return v


def read_trv(
    state: str | None, attributes: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Everything Roomstat uses from a TRV climate entity: own reading,
    setpoint, accepted range and setpoint step, whether it is off, and
    whether it says it is heating (``hvac_action``; None when the entity has
    none).  Missing or unavailable gives no values (an unavailable entity
    may keep stale attributes)."""
    if state is None or state in _UNAVAILABLE_STATES:
        return {
            "internal": None, "setpoint": None, "min": None, "max": None,
            "step": None, "off": False, "heating": None,
        }
    attrs = attributes or {}
    action = attrs.get("hvac_action")
    step = _as_opt_float(attrs.get("target_temp_step"))
    return {
        "internal": plausible_c(attrs.get("current_temperature")),
        "setpoint": _as_opt_float(attrs.get("temperature")),
        "min": _as_opt_float(attrs.get("min_temp")),
        "max": _as_opt_float(attrs.get("max_temp")),
        "step": step if step is not None and step > 0 else None,
        "off": state == "off",
        "heating": None if action is None else str(action) == "heating",
    }


# The hvac mode of a TRV that follows its own schedule (Tado: smart schedule,
# no overlay; HomeKit Tado: "auto").  Roomstat never sends it.
_SCHEDULE_MODE = "auto"


def trv_on_schedule(
    state: str | None, internal_c: float | None, setpoint_c: float | None
) -> bool:
    """True when the TRV follows its own (Tado app) schedule, not a command.

    Roomstat only ever sends a setpoint (with hvac mode heat) or off, so
    ``auto``, or a reading with no setpoint while not off, means the overlay
    is gone: a timer overlay ran out, or it was ended from the Tado app.
    With the schedule at Off the Tado cloud entity then shows ``auto`` with
    no setpoint (python-tado 0.18.16 sends no temperature for an Off block,
    HA 2026.10.1); with it at 5 °C, ``auto`` at 5.  A missing or unavailable
    entity is not on its schedule (nothing is known).  Read next to
    ``read_trv`` by the coordinator.
    """
    if state is None or state in _UNAVAILABLE_STATES or state == "off":
        return False
    if state == _SCHEDULE_MODE:
        return True
    return internal_c is not None and setpoint_c is None


def command_limits(
    cfg_min: float, cfg_max: float, trv_min: float | None, trv_max: float | None
) -> tuple[float, float]:
    """The range a command may use: Roomstat's own, narrowed to what the TRV
    accepts right now (anything outside it is refused before it is sent)."""
    lo = max(cfg_min, trv_min) if trv_min is not None else cfg_min
    hi = min(cfg_max, trv_max) if trv_max is not None else cfg_max
    return (lo, hi) if lo <= hi else (cfg_min, cfg_max)


def choose_trv(
    primary: TrvReading, fallback: TrvReading | None, prefer_fallback: bool = False
) -> TrvReading:
    """The TRV to read and command this cycle.

    The configured valve whenever it gives a reading.  When it does not
    (e.g. its HomeKit link dropped) and the fallback does (e.g. the room's
    Tado cloud thermostat, which reaches the same valve another way), the
    fallback.  Otherwise the configured valve, so the cycle waits for it as
    before.  A fallback that is the configured valve itself is ignored.

    With ``prefer_fallback`` the roles swap: the fallback whenever it gives
    a reading (or when neither does, so the cycle waits for the preferred
    one), the configured valve only while the fallback is unavailable.  A
    reading from the fallback entity is always marked ``is_fallback``, so it
    keeps its slower grace periods whichever entity is preferred.
    """
    if fallback is None or fallback.entity_id == primary.entity_id:
        return primary
    if prefer_fallback:
        if fallback.usable or not primary.usable:
            return replace(fallback, is_fallback=True)
        return primary
    if primary.usable or not fallback.usable:
        return primary
    return replace(fallback, is_fallback=True)


def change_trv(
    data: Mapping[str, Any], options: Mapping[str, Any], new_source: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Entry data and options after the room's TRV is changed to *new_source*.

    A fallback that is now the TRV itself is removed, together with "prefer
    the fallback" (e.g. moving a room from its HomeKit valve to the Tado cloud
    thermostat that was its fallback, to stop using HomeKit).
    """
    # Keys as in const.py (this module stays free of Home Assistant imports).
    new_data = {**data, "source_entity_id": new_source}
    new_options = dict(options)
    if new_options.get("fallback_entity_id") == new_source:
        new_options.pop("fallback_entity_id", None)
        new_options.pop("prefer_fallback", None)
    return new_data, new_options


def options_form_errors(flat: Mapping[str, Any]) -> dict[str, str]:
    """What the options form must refuse (``base`` error keys, strings.json).

    The valve look-ahead learns from the zone's heating power sensor, so it
    can't be switched on without one.  (Keys as in const.py.)"""
    if flat.get("valve_lookahead") and not flat.get("heating_power_entity_id"):
        return {"base": "lookahead_needs_heating_power"}
    return {}


def options_form_values(
    options: Mapping[str, Any],
    entered: Mapping[str, Any],
    optional_entity_keys: Iterable[str],
) -> dict[str, Any]:
    """The values the options form is shown with: the saved options, or,
    shown again after an error, what was just entered (an optional entity
    left empty stays empty)."""
    values = dict(options)
    if entered:
        for key in optional_entity_keys:
            values.pop(key, None)
        values.update({k: v for k, v in entered.items() if v not in (None, "")})
    return values


# A command this close to the frost level counts as "off".
OFF_TOLERANCE_C = 0.05


def is_off_command(target_c: float, floor_c: float) -> bool:
    """Whether *target_c* asks for the valve to be shut: the frost level
    (``floor_c``, ``RegulationConfig.min_target_c``) or below.  Since 2.8.4
    such a command goes to the TRV as hvac mode ``off``, never as a 5 °C
    setpoint: a 5 °C setpoint opens the valve once its offset-corrected
    reading falls towards 5 (finding M6: a real 11-15 °C in the owner's
    rooms), and the owner wants every valve either heating or off."""
    return target_c <= floor_c + OFF_TOLERANCE_C


# Roomstat's commands are in tenths: a valve that takes tenths or finer
# needs no rounding.
_TENTH_C = 0.1
# A command moves to the next step of a coarser valve only once it is this
# share of a step past the midpoint between the steps (0.1 °C for half
# degrees), so a command hovering at a midpoint does not flip the valve
# between the two every rate-limit interval.
VALVE_STEP_HYSTERESIS_FRAC = 0.2


def _on_step(value_c: float, step_c: float) -> bool:
    return abs(value_c / step_c - round(value_c / step_c)) < 1e-6


def to_valve_step(
    target_c: float,
    step_c: float | None,
    lo_c: float,
    hi_c: float,
    *,
    floor_c: float,
    held_c: float | None = None,
) -> float:
    """*target_c* (inside ``lo_c``..``hi_c``) on the setpoint step the TRV
    takes (its ``target_temp_step``), as the valve would round it: to the
    nearest step.

    A Tado cloud zone takes half degrees (``target_temp_step`` 0.5 in Home
    Assistant's Tado integration) and holds 17.7 as 17.5, 16.8 as 17.0.
    Sent in tenths, every command off the half degree read as not held: on
    13 Nov 2026 the living room (minimum change 0.1) sent 20 of them again,
    121 commands in a day against 43-75 before, for a resolution the valve
    does not have.  Sent as the valve will hold it, a command is compared
    with what the valve really holds, and one that rounds to what it holds
    already is not sent at all (2.25.2).

    ``held_c``: the step the valve holds now.  The command moves from it to
    the next step only once it is ``VALVE_STEP_HYSTERESIS_FRAC`` of a step
    past their midpoint (17.0 → 17.5 from 17.4, back from 17.1).  A held
    value off the valve's step (a command from before 2.25.2) has no
    hysteresis.

    Kept inside ``lo_c``..``hi_c`` (rounded the other way at an end), and a
    heat command is never rounded down to the frost level: that is an off,
    which goes to the TRV as hvac mode off (is_off_command), so it takes the
    first step above it.  No step, one of a tenth or finer, or a range
    narrower than a step: *target_c* unchanged.
    """
    if step_c is None or not math.isfinite(step_c) or step_c <= _TENTH_C + 1e-9:
        return target_c
    value = math.floor(target_c / step_c + 0.5 + 1e-9) * step_c
    if (
        held_c is not None
        and _on_step(held_c, step_c)
        and abs(abs(value - held_c) - step_c) < 1e-6
        and abs(target_c - held_c) - abs(target_c - value)
        < 2.0 * VALVE_STEP_HYSTERESIS_FRAC * step_c - 1e-9
    ):
        value = held_c
    if value > hi_c + 1e-9:
        value = math.floor(hi_c / step_c + 1e-9) * step_c
    if value < lo_c - 1e-9:
        value = math.ceil(lo_c / step_c - 1e-9) * step_c
    if is_off_command(value, floor_c) and not is_off_command(target_c, floor_c):
        value = (math.floor((floor_c + OFF_TOLERANCE_C) / step_c + 1e-9) + 1) * step_c
    value = round(value, 2)
    if not lo_c - 1e-9 <= value <= hi_c + 1e-9:
        return target_c
    return value


def _setpoint_matches(
    sent_c: float, held_c: float, threshold_c: float, step_c: float | None
) -> bool:
    """The TRV's setpoint *held_c* is our command *sent_c*: within the
    minimum change, or within half the valve's own setpoint step (a valve
    on a coarser step rounds a command to it, see to_valve_step)."""
    diff = abs(held_c - sent_c)
    if diff < threshold_c:
        return True
    return (
        step_c is not None
        and math.isfinite(step_c)
        and step_c > 0
        and diff <= step_c / 2.0 + 1e-6
    )


def trv_setpoint_drifted(
    last_sent_c: float | None,
    trv_setpoint_c: float | None,
    since_sent_s: float,
    grace_s: float,
    threshold_c: float,
    *,
    trv_off: bool = False,
    floor_c: float = 5.0,
    trv_scheduled: bool = False,
    step_c: float | None = None,
) -> bool:
    """True when the TRV no longer holds the last command.

    Only checked once ``grace_s`` has passed since the command, so the TRV's
    state has had time to report it.  A difference below ``threshold_c`` is
    not worth a command, and one within half the valve's own setpoint step
    (``step_c``) is the valve's rounding, not a lost command (2.25.2: a Tado
    cloud zone holds 17.7 as 17.5).

    An off command (``last_sent_c`` at the frost level, see is_off_command)
    is held only while the TRV is ``off``: a valve in heat at any setpoint,
    or back on its schedule (``trv_scheduled``, see trv_on_schedule: a timer
    ran out, or the overlay was ended from the Tado app), is switched off
    again.  A heat command is lost when the TRV is off (switched off from
    outside, e.g. in the Tado app) or on its schedule, whatever the schedule
    says.  A setpoint that is simply unknown (no reading either) is not
    drift.
    """
    if last_sent_c is None or since_sent_s < grace_s:
        return False
    if is_off_command(last_sent_c, floor_c):
        if trv_off:
            return False
        return trv_scheduled or trv_setpoint_c is not None
    if trv_off or trv_scheduled:
        return True
    if trv_setpoint_c is None:
        return False
    return not _setpoint_matches(last_sent_c, trv_setpoint_c, threshold_c, step_c)


def trv_holds_command(
    last_sent_c: float | None,
    trv_setpoint_c: float | None,
    threshold_c: float,
    *,
    trv_off: bool = False,
    floor_c: float = 5.0,
    trv_scheduled: bool = False,
    step_c: float | None = None,
) -> bool:
    """True when the TRV's state shows the last command it took: off for an
    off, that setpoint in heat for a heat command (within ``threshold_c``,
    or within half the valve's own setpoint step ``step_c``).  Nothing known
    (no command, no setpoint) is not holding."""
    if last_sent_c is None:
        return False
    if is_off_command(last_sent_c, floor_c):
        return trv_off
    if trv_off or trv_scheduled or trv_setpoint_c is None:
        return False
    return _setpoint_matches(last_sent_c, trv_setpoint_c, threshold_c, step_c)


def resend_grace_s(base_s: float, resends: int, cap_s: float) -> float:
    """How long a command the TRV took is given to show in its state before
    it is sent again: ``base_s`` (the drift grace), doubled for each time in
    a row it has already been sent again without showing, up to ``cap_s``
    (parameters.RESEND_BACKOFF_MAX_S).  Never less than ``base_s``."""
    if resends <= 0:
        return base_s
    return max(base_s, min(cap_s, base_s * 2.0 ** min(resends, 16)))


# What pending_command returns: a heat command of ours, or an off of ours,
# that the TRV's state may not show yet.
PENDING_HEAT = "heat"
PENDING_OFF = "off"


def pending_command(
    *,
    attempt_c: float | None,
    attempt_ok: bool,
    attempt_shown: bool,
    since_s: float,
    heat_since_s: float | None,
    heat_ok: bool,
    base_grace_s: float,
    grace_s: float,
    floor_c: float,
) -> str | None:
    """Whether a command of ours may still be on its way into the TRV's state.

    A cloud zone's state follows a command by up to a minute or more, so an
    ``off`` (or ``auto``) shown right after a heat command may be the state
    from before it, and a heat setpoint shown right after an off likewise.
    Judged on the commands *tried*, not the last one confirmed: a call that
    timed out may still have landed (2.8.6 review: a heat command that timed
    out, then an off taken as done while the zone ran at 25 °C).

    * ``PENDING_OFF``: the last command was an off the TRV took, less than
      ``grace_s`` ago (``since_s``), and its state has not shown it yet
      (``attempt_shown``): it is given that long before it is sent again.
      A successful off ends any heat command before it.
    * ``PENDING_HEAT``: the last heat command (``heat_since_s`` ago; None
      when there is none on its way: none sent, the state showed it, or a
      successful off followed) is less than ``grace_s`` old, or
      ``base_grace_s`` if its call failed (it may have landed, but it is
      retried once the rate limit allows).  A failed off after it does not
      end it: the 25 °C may be running.  An "off" state is not believed.
    * None: the TRV's state is what it holds.

    ``grace_s`` is the drift grace after any back-off (resend_grace_s).
    """
    if attempt_c is not None and attempt_ok and is_off_command(attempt_c, floor_c):
        if not attempt_shown and 0.0 <= since_s < grace_s:
            return PENDING_OFF
        return None
    if heat_since_s is not None and heat_since_s >= 0.0:
        window = grace_s if heat_ok else base_grace_s
        if heat_since_s < window:
            return PENDING_HEAT
    return None


def off_confirm_after(
    off_ts: float, heat_ts: float | None, window_s: float
) -> float | None:
    """When an off sent at *off_ts* is to be sent once more: *window_s*
    after it, if a heat command went out less than *window_s* before it
    (*heat_ts*), else None.  A Tado valve that gets an off seconds after a
    heat command can keep the heat and drop the off, while its zone shows
    off at once (25 Oct 2026: 13-15 min at 100 %; OFF_CONFIRM_S)."""
    if heat_ts is None or not 0.0 <= off_ts - heat_ts < window_s:
        return None
    return off_ts + window_s


def lost_off_due(
    *, off_ts: float | None, off_taken: bool, heat_since_off: bool,
    confirm_pending: bool, heating_pct: float | None, reported_ts: float | None,
    resends: int, after_s: float, min_pct: float, max_resends: int,
    valve_report_ts: float | None = None, after_tado_s: float | None = None,
    reported_after_s: float | None = None,
) -> bool:
    """An off the valve took has been dropped: the zone still reports
    heating (at least *min_pct*) in a report made *after_s* or more after
    the off (*reported_ts*: when the state was last reported, a repeat of
    the same value included), no heat command of ours went out since, no
    confirmation off is already due, and fewer than *max_resends* were sent
    for this heat command (parameters.LOST_OFF_AFTER_S).

    With the valve's own report time (*valve_report_ts*, Tado's ``time``
    attribute) the wait is *after_tado_s* instead, and a report the valve
    made *reported_after_s* or more after the off saying it heats is due at
    once (parameters.LOST_OFF_AFTER_TADO_S)."""
    values = (off_ts, heating_pct, reported_ts)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values):
        return False
    if not off_taken or heat_since_off or confirm_pending or resends >= max_resends:
        return False
    if heating_pct < min_pct:
        return False
    if (
        isinstance(valve_report_ts, (int, float)) and math.isfinite(valve_report_ts)
        and isinstance(after_tado_s, (int, float))
    ):
        if (
            isinstance(reported_after_s, (int, float))
            and valve_report_ts - off_ts >= reported_after_s
        ):
            return True
        return reported_ts - off_ts >= after_tado_s
    return reported_ts - off_ts >= after_s


def heating_report(
    value: Any, attributes: Mapping[str, Any] | None, *, changed_ts: float,
    reported_ts: float, from_tado: bool, max_ahead_s: float,
) -> dict[str, float | None]:
    """A zone's heating power sensor for the coordinator's data: its value
    (0-100 %), when it last changed and was last reported in Home Assistant,
    and the valve's own report time (only a Tado heating sensor's ``time``,
    tado_report_ts).  All None when the value is unusable."""
    out: dict[str, float | None] = {
        "heating_power": None, "heating_power_ts": None,
        "heating_power_reported_ts": None, "heating_power_valve_ts": None,
    }
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return out
    if not math.isfinite(pct) or not 0.0 <= pct <= 100.0:
        return out
    out["heating_power"] = pct
    out["heating_power_ts"] = changed_ts
    out["heating_power_reported_ts"] = reported_ts
    if from_tado:
        out["heating_power_valve_ts"] = tado_report_ts(
            (attributes or {}).get("time"), reported_ts, max_ahead_s=max_ahead_s
        )
    return out


def tado_report_ts(value: Any, polled_ts: float | None, *, max_ahead_s: float) -> float | None:
    """When the valve itself made the heating report Home Assistant shows.

    HA's Tado integration puts the zone's heating power timestamp in the
    heating sensor's ``time`` attribute (an ISO 8601 UTC string such as
    ``2026-11-01T16:52:36.240Z``; a steady value is reported again about
    every 20 min).  None when it is missing or unreadable, has no UTC
    offset, or lies more than *max_ahead_s* after the poll that brought it
    (*polled_ts*: a clock out of step), so the caller keeps Home Assistant's
    own times."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00", 1) if text.endswith("Z") else text)
        except ValueError:
            return None
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    ts = parsed.timestamp()
    if not math.isfinite(ts):
        return None
    if isinstance(polled_ts, (int, float)) and math.isfinite(polled_ts):
        if ts - polled_ts > max_ahead_s:
            return None
    return ts


class RefreshPlanner:
    """Which cloud TRVs to refresh after commands, and when (HA-free; the
    entity's ``COMMAND_REFRESHER`` in climate_regulation.py arms the timer).

    A command asks for a refresh *delay_s* later; commands to other TRVs
    within that time share it, which then waits for the last of them, but at
    most *max_wait_s* after the first.  A TRV commanded less than
    *min_age_s* before the refresh waits for the next one, so its answer
    has time to exist (parameters.COMMAND_REFRESH_DELAY_S)."""

    def __init__(self, delay_s: float, max_wait_s: float, min_age_s: float = 0.0) -> None:
        self.delay_s = max(0.0, float(delay_s))
        self.max_wait_s = max(self.delay_s, float(max_wait_s))
        self.min_age_s = min(self.delay_s, max(0.0, float(min_age_s)))
        self._requested: dict[str, float] = {}
        self._first_ts: float | None = None

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(sorted(self._requested))

    def _delay(self, now: float) -> float:
        last = max(self._requested.values())
        fire_ts = min(self._first_ts + self.max_wait_s, last + self.delay_s)
        return max(0.0, fire_ts - now)

    def request(self, now: float, entity_id: str) -> float:
        """A command went to *entity_id*: the seconds from *now* until the
        refresh."""
        if (
            not self._requested or self._first_ts is None or now < self._first_ts
            or any(now < t for t in self._requested.values())
        ):
            # The first of a batch, or the clock went back: start afresh.
            self._first_ts = now
            self._requested = {e: now for e in self._requested}
        self._requested[entity_id] = now
        return self._delay(now)

    def take(self, now: float) -> tuple[tuple[str, ...], float | None]:
        """The timer fired at *now*: the TRVs to refresh, and the seconds
        until the next refresh for those commanded too recently (None when
        there are none)."""
        due = sorted(
            e for e, t in self._requested.items() if now - t >= self.min_age_s or now < t
        )
        self._requested = {e: t for e, t in self._requested.items() if e not in due}
        if not self._requested:
            self._first_ts = None
            return tuple(due), None
        self._first_ts = min(self._requested.values())
        return tuple(due), self._delay(now)

    def clear(self) -> None:
        self._requested.clear()
        self._first_ts = None


@dataclass(frozen=True)
class CommandRecord:
    """The last TRV commands, kept across an entry reload or a quick restart.

    Every preset temperature change reloads the entry: without this a
    reload seconds after a heat command forgot it, took the valve's stale
    "off" as the state, and a 25 °C command that landed after the reload ran
    until the drift grace was over (2.8.6 review).  Only a record younger
    than the longest drift grace is used: an older one says nothing the
    TRV's state does not.  See pending_command for the fields' meaning.
    """

    entity_id: str | None
    attempt_c: float | None          # last command tried (frost level = off)
    attempt_ts: float                # when (wall clock; 0 = never)
    attempt_ok: bool                 # the TRV took it
    sent_c: float | None             # last command the TRV took
    heat_timer_ts: float | None = None   # when it took our timer overlay
    attempt_shown: bool = False      # its state has shown the last command
    attempt_seen_other: bool = False  # it read otherwise since it was tried
    heat_c: float | None = None      # a heat command still on its way
    heat_ts: float | None = None
    heat_ok: bool = False
    heat_sent_ts: float | None = None  # the last heat command tried (off_confirm_after)
    off_confirm_ts: float | None = None  # when an off is to be sent once more

    VERSION = 1

    def as_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-safe dict."""
        return {
            "version": self.VERSION,
            "entity_id": self.entity_id,
            "attempt_c": self.attempt_c,
            "attempt_ts": self.attempt_ts,
            "attempt_ok": self.attempt_ok,
            "attempt_shown": self.attempt_shown,
            "attempt_seen_other": self.attempt_seen_other,
            "sent_c": self.sent_c,
            "heat_timer_ts": self.heat_timer_ts,
            "heat_c": self.heat_c,
            "heat_ts": self.heat_ts,
            "heat_ok": self.heat_ok,
            "heat_sent_ts": self.heat_sent_ts,
            "off_confirm_ts": self.off_confirm_ts,
        }

    @classmethod
    def from_dict(cls, data: Any) -> CommandRecord | None:
        """Parse a stored dict; None when it is missing or unusable."""
        if not isinstance(data, Mapping) or data.get("version") != cls.VERSION:
            return None
        attempt_ts = _as_opt_float(data.get("attempt_ts"))
        if attempt_ts is None:
            return None
        heat_c = _as_opt_float(data.get("heat_c"))
        heat_ts = _as_opt_float(data.get("heat_ts"))
        if heat_c is None or heat_ts is None:
            heat_c = heat_ts = None
        return cls(
            entity_id=_as_opt_str(data.get("entity_id")),
            attempt_c=_as_opt_float(data.get("attempt_c")),
            attempt_ts=attempt_ts,
            attempt_ok=data.get("attempt_ok") is True,
            sent_c=_as_opt_float(data.get("sent_c")),
            heat_timer_ts=_as_opt_float(data.get("heat_timer_ts")),
            attempt_shown=data.get("attempt_shown") is True,
            attempt_seen_other=data.get("attempt_seen_other") is True,
            heat_c=heat_c,
            heat_ts=heat_ts,
            heat_ok=data.get("heat_ok") is True,
            heat_sent_ts=_as_opt_float(data.get("heat_sent_ts")),
            off_confirm_ts=_as_opt_float(data.get("off_confirm_ts")),
        )

    def usable(self, now: float, max_age_s: float, entity_ids: Iterable[str | None]) -> bool:
        """Recent enough to matter (sent less than ``max_age_s`` ago, not in
        the future), and to one of the entities the room uses now (a TRV
        changed in the options gets no command of the old one)."""
        return (
            self.attempt_c is not None
            and self.entity_id is not None
            and self.entity_id in set(entity_ids)
            and 0.0 <= now - self.attempt_ts < max_age_s
        )


class CommandPacer:
    """Keeps TRV commands from all rooms at least ``spacing_s`` apart.

    ``reserve(now)`` books the next free slot and returns how long the caller
    must wait for it.  It never awaits, so callers running at the same moment
    in one event loop each get their own slot.
    """

    def __init__(self, spacing_s: float) -> None:
        self.spacing_s = spacing_s
        self._next_free = -math.inf

    def reserve(self, now: float) -> float:
        slot = max(now, self._next_free)
        self._next_free = slot + self.spacing_s
        return slot - now


# ---------------------------------------------------------------------------
# Fail cold: timer overlays for maximum commands, and the watchdog
# ---------------------------------------------------------------------------

# A command this close to the highest one the TRV takes is "the maximum".
MAXIMUM_TOLERANCE_C = 0.05


def is_maximum(target_c: float, max_c: float) -> bool:
    """Whether *target_c* is the maximum command (*max_c*: the highest the TRV
    takes right now, see command_limits)."""
    return target_c >= max_c - MAXIMUM_TOLERANCE_C


def heat_timer_duration(
    target_c: float, max_c: float, *, cloud: bool, heat_timer_s: float
) -> float | None:
    """How long a timer overlay carrying *target_c* lasts, or None for a
    Manual overlay (``climate.set_temperature``).

    Only the maximum command to a cloud TRV (``tado.set_climate_timer``
    exists only there) becomes a timer, and only with ``heat_timer_s`` > 0.
    Everything else stays Manual, and the minimum is a Manual OFF overlay
    (``climate.set_hvac_mode off``): shut is the safe state, so it may last
    forever.
    """
    if heat_timer_s > 0 and cloud and is_maximum(target_c, max_c):
        return heat_timer_s
    return None


def heat_timer_refresh_due(now: float, sent_ts: float | None, timer_s: float) -> bool:
    """Whether the timer overlay must be renewed: half of it has passed, or
    its start is unknown (after a reload or a TRV switch, or a Manual
    maximum sent before the timer was enabled)."""
    return sent_ts is None or now - sent_ts >= timer_s / 2.0


def format_time_period(seconds: float) -> str:
    """``HH:MM:SS`` for the Tado timer service's ``time_period``."""
    total = max(0, int(round(seconds)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def cycle_stalled(now: float, last_completed_ts: float, limit_s: float) -> bool:
    """No regulation cycle has completed for *limit_s* (the watchdog)."""
    return now - last_completed_ts >= limit_s


# ---------------------------------------------------------------------------
# Out-of-band alarm (binary_sensor.<room>_out_of_band)
# ---------------------------------------------------------------------------

BAND_HOT = "hot"
BAND_COLD = "cold"
# Too warm, but the radiator is not the cause (the valve has not heated, the
# TRV's reading has not climbed): sun, people, an appliance.  Reported in
# the attributes, never an alarm.
BAND_WARM = "warm"
# Setpoints move in steps of 0.1 °C or more; smaller changes are noise.
_SETPOINT_CHANGE_C = 0.05
# Readings are rounded to 0.01 °C: a difference this close to the band counts.
_BAND_TOLERANCE_C = 1e-6
# The radiator's heat reaches the room sensor well after the valve shut (the
# coast is 10–20 min, the lag 30–35 min): heating in this long before the
# room went hot can still be the cause.
HEATED_LOOKBACK_S = 1800.0
# The fastest a radiator here lifts its room, per hour of heating, its coast
# included: 3.3 °C (25 Oct 2026: the study rose 0.66 °C on 12 minutes of
# heating, the living room 3.3 °C/h at the end of a heat-up with people in
# it; 1.4–2.5 °C/h on empty mornings).  Heating for less than band / this
# rate in the look-back cannot have lifted the room by the band (7.5 min for
# 0.5 °C).  25 Oct 2026, second bedroom: a hold's top-up heated 8 minutes,
# 3 of them in the look-back; the room then rose 1.5 °C with the valve shut
# and its reading flat, and the plain "heated in the look-back" rule called
# it hot.  That rate is at full output, so with the zone's heating % known
# (its heating power sensor) the heating is counted as full-open-equivalent
# time, each report weighed by its heating % (2.23.0).  3 Nov 2026, living
# room: two hot alarms (14:22, 22:21) on 9 and 15 minutes reported heating at
# 21-61 % (4.6 and 5.2 full-open minutes, about 0.2 °C there) while the room
# rose about 1 °C by itself, at lunch and in the evening.  A valve's flow is
# not linear in its opening (30 % open passes 50-65 % of full flow), so this
# can understate a part-open valve's heat; the TRV − room gap below is the
# backstop for a radiator that is really hot (6 Nov 2026, study: 4.1 °C).
RADIATOR_MAX_RATE_C_PER_H = 4.0
# The longest one heating report counts for (the cycle is 60 s; a pause,
# a restart, is no evidence of more).
HEATING_SAMPLE_MAX_S = 120.0
# A hot radiator lifts the TRV's own reading several degrees above the room;
# the sun lifts both alike.  The gap (TRV − room) standing this much above
# its lowest value of the last GAP_WINDOW_S (the radiator cold) is radiator
# heat, even when the valve reports none (a stuck pin).  25 Oct 2026: full
# power for 12 (study) and 35 minutes (living room) lifted it 4–5 °C, and it
# stayed 2 °C up for about an hour; with the valve shut all day it swung
# 1.0–1.4 °C (22 Oct, study: its reading fell 15.4 → 13.9 and recovered with
# the room flat), which at 1.0 gave three false hot alarms.  The gap is not
# kept while a window holds the room (open, or in its close delay and re-warm
# wait, 2.24.1): the valve sits by the radiator, under the window, and the
# draught chills its reading far more than the room's, so a low taken then
# made the valve's own recovery read as a hot radiator.  9 Nov 2026, study,
# valve shut all night: in a 36-min airing its reading fell 12.7 → 10.4 and
# the room 20.1 → 19.0 (gap −7.2 → −8.6); with the window shut the valve's
# reading climbed back faster than the room, the gap stood 2.07 over that
# low, and the room was "hot" from 02:23 to 04:27.  Without the window's
# samples it stood at most 1.19 over its low: warm, never an alarm.
RADIATOR_RISE_C = 2.0
GAP_WINDOW_S = 3 * 3600.0


def _heating_share(pct: float | None) -> float | None:
    """A zone's heating power (0-100 %) as a share of full output; None
    when it is missing or unusable."""
    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not math.isfinite(pct):
        return None
    return min(1.0, max(0.0, float(pct) / 100.0))


@dataclass(frozen=True)
class BandState:
    """What the out-of-band sensor shows after an update."""

    on: bool = False
    reason: str | None = None          # BAND_HOT / BAND_COLD while on; BAND_WARM (off)
    since: float | None = None         # when the excursion began (on, or warm)
    deviation_c: float | None = None   # room - setpoint
    reference_c: float | None = None   # what "hot" is measured from
    # Whether the radiator is behind a hot or warm excursion (see
    # OutOfBandMonitor).  None when there is no excursion, or nothing is
    # known about the valve.
    radiator_heated: bool | None = None
    # The evidence, while an excursion is judged: the valve reported heating
    # during it; how long it heated in the HEATED_LOOKBACK_S before it began
    # (None: nothing known), as full-open-equivalent time when
    # heated_before_full_open (the zone's heating % was known); how far the
    # TRV − room gap stands above its lowest of the last GAP_WINDOW_S (None:
    # no TRV reading).
    heated_during: bool | None = None
    heated_before_s: float | None = None
    heated_before_full_open: bool | None = None
    radiator_rise_c: float | None = None


class OutOfBandMonitor:
    """Reports a room stuck too hot or too cold, outside the control loop.

    Fed once per regulation cycle with the room reading and the effective
    setpoint.  Only while *eligible* (heating on, no summer lock, no window
    open, room sensor not degraded) does it time an excursion:

    * **hot**: room >= ref + band for the hot delay, ref = max(setpoint,
      ``min_since``), *and the radiator is the cause*.  ``min_since`` is the
      lowest reading since the setpoint was last lowered, a running minimum
      every update, reset to the current reading when the setpoint is
      lowered and on the very first update.  A room still cooling after a
      setback therefore never counts, and once the low reaches the setpoint,
      ref is the setpoint.  A setpoint rise leaves it alone.  The radiator
      is the cause when

      - the valve reported heating during the excursion (Roomstat never
        heats a room that is 0.5 °C over its target: something else is);
      - or it heated at least band / ``RADIATOR_MAX_RATE_C_PER_H`` in the
        ``HEATED_LOOKBACK_S`` before the excursion began (less cannot have
        lifted the room by the band: a hold's short top-up is no cause).
        With the zone's heating % known, that is full-open-equivalent time
        (each report weighed by its heating %; one without a heating %
        counts as full output while the valve reports heating);
      - or the TRV's own reading stands ``RADIATOR_RISE_C`` further above
        the room than at its lowest in the last ``GAP_WINDOW_S`` (a hot
        radiator next to a valve that reports nothing).  That gap is not
        kept while a window holds the room (``window``): a draught chills
        the valve's reading far more than the room's.

      Otherwise the room was warmed by something else (sun, people, an
      appliance: on 16 Oct 2026 four rooms rose 1.5–2.3 °C with every valve
      shut) and the state is **warm**: reported, not an alarm.  With
      nothing ever known about the valve (no ``hvac_action``, no reading),
      hot does not need the evidence.  The look-back is taken once, when
      the excursion begins; heating during it and the TRV's reading are
      judged on every update, so a radiator that cools while the room stays
      warm turns hot into warm.
    * **cold**: setpoint - room >= band for the cold delay, counted again
      from every setpoint rise (and from a restart), so each schedule step
      gets a full heat-up's allowance.

    ``state`` is the latest update's, its numbers live (the log lines are
    worded from it); ``verdict`` is the state as it was when the verdict
    (on, reason, since) last changed, and stays as it was until the next
    change: an empty ``BandState`` outside an excursion.  The sensor shows
    the verdict, so the recorder writes a row per verdict, not one a minute
    as the deviation moves (2.24.1; 9 Nov 2026: 2,310 rows in 17 h for four
    rooms, 34 of them a change of state).

    ``min_since`` and the setpoint it belongs to are persisted (``as_dict``
    / ``restore``), so a reload in the middle of a setback keeps the low;
    the excursion timers start again after a restart.
    """

    def __init__(self) -> None:
        self.min_since: float | None = None
        self.setpoint: float | None = None
        self._hot_since: float | None = None
        self._cold_since: float | None = None
        # Radiator evidence: when the valve last reported heating, whether
        # it ever reported anything, what it reported over the last
        # HEATED_LOOKBACK_S (time, the share of full output it stands for,
        # whether that came from the zone's heating %), how long it heated
        # in the look-back before the current excursion (and whether that is
        # full-open-equivalent time), and the TRV − room gap over the last
        # GAP_WINDOW_S (its minimum is the radiator cold).
        self._last_heated_ts: float | None = None
        self._heating_known: bool = False
        self._heat_reports: deque[tuple[float, float, bool]] = deque()
        self._heated_before_s: float | None = None
        self._heated_before_full_open: bool | None = None
        self._gaps: deque[tuple[float, float]] = deque()
        self.state = BandState()
        self.verdict = BandState()

    def update(
        self,
        now: float,
        room_c: float | None,
        setpoint_c: float | None,
        *,
        eligible: bool,
        band_c: float,
        hot_after_s: float,
        cold_after_s: float,
        valve_heating: bool | None = None,
        trv_c: float | None = None,
        valve_open_pct: float | None = None,
        window: bool = False,
    ) -> BandState:
        """Take one reading; return (and keep in ``state``) what to show.

        ``valve_heating``: what the valve reports this update (None: not
        known); ``trv_c``: the TRV's own reading (None: not known);
        ``valve_open_pct``: the zone's heating power, 0-100 % (None: no
        heating power sensor, or no usable value), which weighs this
        update's heating in the look-back; ``window``: a window holds the
        room (open, or in its close delay and re-warm wait), so the TRV −
        room gap is the draught's and is not kept (see RADIATOR_RISE_C).
        """
        pct = _heating_share(valve_open_pct)
        if valve_heating is not None or pct is not None:
            self._heating_known = True
        if valve_heating:
            self._last_heated_ts = now
        if pct is not None:
            self._note_heating(now, pct, True)
        else:
            self._note_heating(now, 1.0 if valve_heating else 0.0, False)
        if room_c is not None and trv_c is not None and not window:
            if self._gaps and (now < self._gaps[-1][0] or now - self._gaps[-1][0] > GAP_WINDOW_S):
                self._gaps.clear()               # clock went back, or a long gap
            self._gaps.append((now, trv_c - room_c))
            while self._gaps and now - self._gaps[0][0] > GAP_WINDOW_S:
                self._gaps.popleft()

        if room_c is None or setpoint_c is None:
            # Nothing to judge (no reading): no excursion runs.
            self._hot_since = self._cold_since = None
            self._heated_before_s = self._heated_before_full_open = None
            return self._keep(BandState())

        if self.setpoint is None or self.min_since is None:
            if self.min_since is None:
                self.min_since = room_c
        elif setpoint_c < self.setpoint - _SETPOINT_CHANGE_C:
            self.min_since = room_c
        elif setpoint_c > self.setpoint + _SETPOINT_CHANGE_C:
            self._cold_since = None            # a full allowance again
        self.setpoint = setpoint_c
        self.min_since = min(self.min_since, room_c)

        reference = max(setpoint_c, self.min_since)
        deviation = room_c - setpoint_c
        hot = eligible and room_c - reference >= band_c - _BAND_TOLERANCE_C
        cold = eligible and setpoint_c - room_c >= band_c - _BAND_TOLERANCE_C
        if not hot:
            self._hot_since = None
            self._heated_before_s = self._heated_before_full_open = None
        elif self._hot_since is None:
            self._hot_since = now
            if self._heating_known:
                self._heated_before_s, self._heated_before_full_open = (
                    self._heating_time(now - HEATED_LOOKBACK_S, now)
                )
            else:
                self._heated_before_s = self._heated_before_full_open = None
        if not cold:
            self._cold_since = None
        elif self._cold_since is None:
            self._cold_since = now

        on, reason, since, heated = False, None, None, None
        during = before = full_open = rise = None
        if self._hot_since is not None and now - self._hot_since >= hot_after_s:
            during = (
                self._last_heated_ts is not None and self._last_heated_ts >= self._hot_since
                if self._heating_known else None
            )
            before = self._heated_before_s
            full_open = self._heated_before_full_open if before is not None else None
            rise = self._radiator_rise_c()
            heated = self._radiator_heated(during, before, rise, band_c)
            since = self._hot_since
            if heated is None or heated:
                on, reason = True, BAND_HOT
            else:
                reason = BAND_WARM
        elif self._cold_since is not None and now - self._cold_since >= cold_after_s:
            on, reason, since = True, BAND_COLD, self._cold_since
        return self._keep(BandState(
            on=on,
            reason=reason,
            since=since,
            deviation_c=round(deviation, 2),
            reference_c=round(reference, 2),
            radiator_heated=heated,
            heated_during=during,
            heated_before_s=round(before, 1) if before is not None else None,
            heated_before_full_open=full_open,
            radiator_rise_c=round(rise, 2) if rise is not None else None,
        ))

    def _keep(self, state: BandState) -> BandState:
        """Keep *state* as the latest, and as the verdict when the verdict
        (on, reason, since) has changed: the state then, or an empty one
        outside an excursion."""
        self.state = state
        verdict = self.verdict
        if (state.on, state.reason, state.since) != (verdict.on, verdict.reason, verdict.since):
            self.verdict = state if state.reason is not None else BandState()
        return state

    @staticmethod
    def heated_min_s(band_c: float) -> float:
        """The least heating in the look-back that can have lifted a room by
        *band_c* (see RADIATOR_MAX_RATE_C_PER_H)."""
        return band_c / RADIATOR_MAX_RATE_C_PER_H * 3600.0

    def _radiator_heated(
        self,
        during: bool | None,
        before_s: float | None,
        rise_c: float | None,
        band_c: float,
    ) -> bool | None:
        """Whether the radiator is behind the current hot excursion (see the
        class docstring).  None when neither the valve nor its reading is
        known."""
        if during:
            return True
        if before_s is not None and before_s >= self.heated_min_s(band_c) - 1e-6:
            return True
        if rise_c is not None:
            # The TRV's reading tells on its own: a radiator hot enough to
            # lift the room lifts the valve next to it far more.
            return rise_c >= RADIATOR_RISE_C
        return False if self._heating_known else None

    def _radiator_rise_c(self) -> float | None:
        """How far the TRV − room gap stands above its lowest of the last
        GAP_WINDOW_S; None without a TRV reading."""
        if not self._gaps:
            return None
        return self._gaps[-1][1] - min(g for _, g in self._gaps)

    def _note_heating(self, now: float, share: float, from_pct: bool) -> None:
        """Keep what the valve reported over the last HEATED_LOOKBACK_S: the
        share of full output this report stands for (an unknown report
        counts as not heating: no evidence), and whether it came from the
        zone's heating %."""
        reports = self._heat_reports
        if reports and now < reports[-1][0]:
            reports.clear()                      # the clock went back
        reports.append((now, share, from_pct))
        horizon = now - HEATED_LOOKBACK_S - HEATING_SAMPLE_MAX_S
        while len(reports) > 1 and reports[0][0] < horizon:
            reports.popleft()

    def _heating_time(self, start: float, end: float) -> tuple[float, bool]:
        """How long the valve heated between *start* and *end*, and whether
        that is full-open-equivalent time.

        Each report stands until the next one, for at most
        HEATING_SAMPLE_MAX_S, weighed by its share of full output.  The time
        is full-open-equivalent when any report in the span came with the
        zone's heating % (one without it counts as full output while the
        valve reports heating, the safe side for the alarm)."""
        total = 0.0
        full_open = False
        reports = list(self._heat_reports)
        for i, (ts, share, from_pct) in enumerate(reports):
            until = reports[i + 1][0] if i + 1 < len(reports) else end
            stop = min(until, ts + HEATING_SAMPLE_MAX_S, end)
            span = stop - max(ts, start)
            if span <= 0.0:
                continue
            full_open = full_open or from_pct
            total += share * span
        return total, full_open

    def as_dict(self) -> dict[str, Any]:
        """The part that survives a restart (restore-state extra data)."""
        return {"min_since": self.min_since, "setpoint": self.setpoint}

    @classmethod
    def describe(cls, state: BandState, setpoint_c: float | None, band_c: float) -> str:
        """What an excursion is measured from, and the radiator evidence, in
        words (the log line when the sensor turns hot, cold or warm)."""
        if setpoint_c is None or state.deviation_c is None or state.reference_c is None:
            return "no reading"
        room = setpoint_c + state.deviation_c
        if state.reason == BAND_COLD:
            return f"room {room:.2f} °C, {-state.deviation_c:.2f} under the target {setpoint_c:.1f}"
        over = room - state.reference_c
        if state.reference_c > setpoint_c + 0.005:
            # min_since: its low since the target was last lowered
            text = (f"room {room:.2f} °C, {over:.2f} over its low of "
                    f"{state.reference_c:.2f} (target {setpoint_c:.1f})")
        else:
            text = f"room {room:.2f} °C, {over:.2f} over the target {setpoint_c:.1f}"
        # Hot: what made the radiator the cause.  Warm: each piece of
        # evidence, and what it would have needed.
        cause = state.radiator_heated is True
        lookback = round(HEATED_LOOKBACK_S / 60.0)
        evidence = []
        if state.heated_during:
            evidence.append("the valve heated while the room was too warm")
        if state.heated_before_s is not None:
            enough = state.heated_before_s >= cls.heated_min_s(band_c) - 1e-6
            if enough or not cause:
                needed = "" if enough else f" ({cls.heated_min_s(band_c) / 60.0:g} needed)"
                if state.heated_before_full_open:
                    evidence.append(
                        f"the valve heated the equivalent of "
                        f"{state.heated_before_s / 60.0:.1f} min at full output "
                        f"in the {lookback} min before" + needed
                    )
                else:
                    evidence.append(
                        f"the valve heated {state.heated_before_s / 60.0:.0f} of the "
                        f"{lookback} min before" + needed
                    )
        if state.radiator_rise_c is not None:
            hot = state.radiator_rise_c >= RADIATOR_RISE_C
            if hot or not cause:
                reading = "its reading" if evidence else "the valve's reading"
                evidence.append(
                    f"{reading} is {state.radiator_rise_c:.1f} °C over its cold level"
                    + (" (a hot radiator)" if hot else f" ({RADIATOR_RISE_C:.1f} needed)")
                )
        if not evidence:
            evidence.append("nothing known about the valve")
        return f"{text}; " + ", ".join(evidence)

    def restore(self, data: Any) -> None:
        """Load ``as_dict`` output; anything unusable is ignored."""
        if not isinstance(data, Mapping):
            return
        min_since = plausible_c(data.get("min_since"))
        setpoint = plausible_c(data.get("setpoint"))
        if min_since is not None and setpoint is not None:
            self.min_since, self.setpoint = min_since, setpoint


# ---------------------------------------------------------------------------
# Schedule following
# ---------------------------------------------------------------------------

# Presets a schedule may ask for.  BOOST (a short one-off) and manual mode are
# deliberately excluded.  "night" is the user-facing name of the eco preset.
_SCHEDULE_PRESETS = {
    "comfort": "comfort",
    "eco": PRESET_ECO_NAME,
    "night": PRESET_ECO_NAME,
    "away": PRESET_AWAY_NAME,
    "frost_protection": PRESET_FROST_NAME,
    "frost": PRESET_FROST_NAME,
}


def parse_schedule_preset(state: str | None) -> str | None:
    """Map a schedule helper state to an internal preset name.

    Case and spaces are ignored ("Night", "Frost Protection").  Returns None
    for anything that is not a schedulable preset, including
    ``unavailable`` / ``unknown`` – callers then keep the last valid value.
    """
    if not isinstance(state, str):
        return None
    key = state.strip().lower().replace(" ", "_").replace("-", "_")
    return _SCHEDULE_PRESETS.get(key)


class ScheduleController:
    """Tracks the schedule preset and a manual override of it.

    Override semantics:

    - A manual change starts an override.  It ends at the next change of the
      schedule preset, or after ``duration_min`` minutes when that is > 0 –
      whichever comes first.
    - A *sticky* override (Away or Off picked by hand) ignores schedule
      changes and has no timer; it ends when the user changes the preset or
      resumes, or with the home status (see climate_schedule.py).
    - A Boost's override ends when the Boost does (``until``, 2.27.4),
      whatever ``duration_min`` is.
    """

    def __init__(self) -> None:
        self.schedule_preset: str | None = None
        self.override_active: bool = False
        self.override_until: float | None = None
        self.override_sticky: bool = False
        self._timer: _CancelFn | None = None

    # ------------------------------------------------------------------
    def schedule_changed(self, preset: str | None) -> bool:
        """Record a schedule value.  Returns True when it must be applied now."""
        if preset is None or preset == self.schedule_preset:
            return False
        self.schedule_preset = preset
        if self.override_active and not self.override_sticky:
            _LOGGER.debug("Schedule changed to %s – override ended", preset)
            self.clear_override()
        return not self.override_active

    def start_override(
        self,
        hass: Any,
        duration_min: float,
        now: float,
        on_expire: Callable,
        *,
        sticky: bool = False,
        until: float | None = None,
        call_later: _CallLaterFn | None = None,
    ) -> None:
        """Start (or restart) a manual override.

        ``until``: the override ends then, not ``duration_min`` from now (a
        Boost's, which ends with the Boost)."""
        self.cancel_timer()
        self.override_active = True
        self.override_sticky = sticky
        if sticky or (until is None and duration_min <= 0):
            self.override_until = None
            return
        if until is not None:
            delay_s = max(0.0, until - now)
            self.override_until = until
        else:
            delay_s = duration_min * 60
            self.override_until = now + delay_s
        _cl = call_later or _get_call_later()
        self._timer = _cl(hass, delay_s, on_expire)

    def rearm(
        self,
        hass: Any,
        now: float,
        on_expire: Callable,
        *,
        call_later: _CallLaterFn | None = None,
    ) -> bool:
        """Re-arm the override timer after a restart.

        Returns True when the override already expired (it is then cleared and
        the caller should return to the schedule).
        """
        if not self.override_active or self.override_until is None:
            return False
        remaining = self.override_until - now
        if remaining <= 0:
            self.clear_override()
            return True
        self.cancel_timer()
        _cl = call_later or _get_call_later()
        self._timer = _cl(hass, remaining, on_expire)
        return False

    def timer_fired(self) -> None:
        """Mark the override as ended by its own timer."""
        self._timer = None
        self.override_active = False
        self.override_until = None
        self.override_sticky = False

    def clear_override(self) -> None:
        """End any override (resume the schedule)."""
        self.cancel_timer()
        self.override_active = False
        self.override_until = None
        self.override_sticky = False

    def cancel_timer(self) -> None:
        """Cancel the expiry timer but keep the override state."""
        if self._timer is not None:
            self._timer()
            self._timer = None

    def remaining_minutes(self, now: float) -> int:
        """Minutes left on a timed override (0 when none / untimed)."""
        if not self.override_active or self.override_until is None:
            return 0
        return max(0, math.ceil((self.override_until - now) / 60))

    def load(self, persisted: PersistedAutomationState | None) -> None:
        """Restore state (without timers) from a persisted snapshot."""
        if persisted is None:
            return
        self.schedule_preset = persisted.schedule_preset
        self.override_active = persisted.schedule_override_active
        self.override_until = (
            persisted.schedule_override_until if self.override_active else None
        )
        self.override_sticky = self.override_active and persisted.schedule_override_sticky



# ---------------------------------------------------------------------------
# Resilience helpers
# ---------------------------------------------------------------------------

def integration_step(now: float, last_ts: float, max_s: float) -> float:
    """Seconds the integral may cover this cycle.

    0 on the first cycle and when the clock went backwards.  At most
    ``max_s`` after a pause (sensor gap, HA busy or restarting), so a long
    gap cannot add a large step to the integral in one cycle.
    """
    if last_ts <= 0 or now <= last_ts:
        return 0.0
    return min(now - last_ts, max_s)


# The hold's integral is taken back after a restart or reload saved at most
# this long ago (2.25.3).  Every restart and reload (and a preset
# temperature change reloads the room) is minutes at most; after a longer
# outage the house and the weather may have moved on, and starting from 0 is
# the safe default.
INTEGRAL_KEEP_S = 3600.0


def integral_record(
    integral_c: float, now: float, trv: str | None, held_s: float = 0.0
) -> dict[str, Any]:
    """The hold's integral for the restore-state store: its value, when it
    was saved and the TRV it was built on; and, while the target is at the
    frost level, how long it has been kept there (``held_s``, 2.27.0;
    regulation.frost_hold_step), so a reload in a Frost spell does not
    start its limit again.  0 is left out (a save from before reads as 0)."""
    record: dict[str, Any] = {"c": round(float(integral_c), 4), "ts": now, "trv": trv}
    if isinstance(held_s, (int, float)) and math.isfinite(held_s) and held_s > 0:
        record["held_s"] = round(float(held_s), 1)
    return record


def restore_integral(
    data: Any, now: float, trv: str | None, lo_c: float, hi_c: float
) -> float | None:
    """The hold's integral saved with the room, if it may be taken back.

    The integral is the push the hold has learned it needs near the target
    beyond its proportional term: the valve controller's own bias and the
    room's heat loss, which change over hours, not minutes.  Until 2.25.3 it
    started from 0 after every restart and reload; at a low Kp the hold then
    leaned on a small proportional push alone until it had built up again
    (13 Nov 2026, living room at Kp 1.5: seven restarts and reloads, 0.2-0.4
    under for 20-80 min after two of them, the integral climbing back from 0
    to +0.25-0.39).  So a restart is a gap between cycles, as for the
    auto-tuner's episode.

    Taken back when it was saved at most ``INTEGRAL_KEEP_S`` ago (a save
    from the future, a clock that went back, is not), on the same TRV, and
    kept inside the integral's own limits.  None otherwise.
    """
    if not isinstance(data, dict):
        return None
    value = data.get("c")
    ts = data.get("ts")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    if not (math.isfinite(value) and math.isfinite(ts)):
        return None
    if not 0.0 <= now - ts <= INTEGRAL_KEEP_S:
        return None
    if data.get("trv") != trv:
        return None
    return max(lo_c, min(hi_c, float(value)))


def restore_integral_held_s(data: Any) -> float:
    """How long the integral taken back (restore_integral) had been kept at
    a frost-level target (``held_s``, 2.27.0): 0 when the save has none (a
    save from before) or it is not a finite number of seconds.  Only read
    when restore_integral took the integral back."""
    value = data.get("held_s") if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    if not math.isfinite(value) or value < 0:
        return 0.0
    return float(value)


# ---------------------------------------------------------------------------
# Configured entities that disappear
# ---------------------------------------------------------------------------

def entity_problem(
    has_state: bool, registered: bool, disabled: bool, unavailable: bool = False
) -> str | None:
    """Why a configured entity can't be used, or None.

    ``"disabled"``: disabled in the entity registry, so it never reports.
    ``"missing"``: neither a state nor a registry entry, so it was deleted or
    renamed.  ``"unavailable"``: it exists but gives no usable value (only
    checked for the room sensor, see repairs.py).  An entity that is
    registered but has no state yet (its integration is still loading) is
    not a problem.
    """
    if disabled:
        return "disabled"
    if not has_state and not registered:
        return "missing"
    if has_state and unavailable:
        return "unavailable"
    return None


class MissingEntityWatch:
    """Report a configured entity only once it has been a problem for
    ``delay_s`` (after a restart, integrations load in any order), or for the
    delay given per problem in ``delays``."""

    def __init__(self, delay_s: float, delays: Mapping[str, float] | None = None) -> None:
        self.delay_s = delay_s
        self.delays = dict(delays or {})
        self._since: dict[str, float] = {}

    def update(self, now: float, problems: Mapping[str, str | None]) -> dict[str, str]:
        """Settings to report now (setting key -> problem).

        ``problems`` holds every configured entity's setting key and its
        problem (None when fine).  A setting that is fine again, or no longer
        configured, starts from zero next time.
        """
        report: dict[str, str] = {}
        for key, problem in problems.items():
            if problem is None:
                self._since.pop(key, None)
                continue
            since = self._since.setdefault(key, now)
            if now - since >= self.delays.get(problem, self.delay_s):
                report[key] = problem
        for key in [k for k in self._since if k not in problems]:
            del self._since[key]
        return report


def replace_entity_setting(
    data: Mapping[str, Any],
    options: Mapping[str, Any],
    key: str,
    new_entity_id: str | None,
    *,
    in_data: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """New (data, options) of a config entry with setting *key* pointing at
    *new_entity_id*.

    The TRV lives in the entry data (``in_data``); everything else in the
    options, which win over the data (the room sensor starts in the data).
    ``None`` removes an optional setting.
    """
    new_data, new_options = dict(data), dict(options)
    if in_data:
        if not new_entity_id:
            raise ValueError(f"{key} is required")
        new_data[key] = new_entity_id
    elif new_entity_id:
        new_options[key] = new_entity_id
    else:
        new_options.pop(key, None)
    return new_data, new_options

# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------

def _get_call_later() -> _CallLaterFn:
    """Return HA's ``async_call_later`` (imported lazily to stay HA-free at module level)."""
    from homeassistant.helpers.event import async_call_later  # noqa: PLC0415
    return async_call_later


# ---------------------------------------------------------------------------
# Config entry migration (__init__.py async_migrate_entry)
# ---------------------------------------------------------------------------

# Options of entries made before 2.2 (config entry minor version 1), when the
# controller had a switch (deliberate valve control on or off), gain
# scheduling and a plain PI path with a small Kp.  Keys as in const.py.
OBSOLETE_OPTIONS = (
    "stepped_heating_enabled",
    "gain_scheduling_enabled",
    "gain_fine_multiplier",
    "gain_startup_multiplier",
    "gain_startup_threshold_c",
    "gain_fine_threshold_c",
)


def migrate_options_v1_to_v2(
    options: Mapping[str, Any], kp: float, braking_time_min: float,
) -> dict[str, Any]:
    """Options of a minor version 1 entry, in the current meaning.

    The obsolete keys go.  Kp was the plain PI path's gain (around 0.6-0.8),
    a different scale from the gain near the target now (``kp``, 4), so a
    stored Kp is replaced.  A braking time of 0 meant "10 minutes ahead"
    with deliberate valve control, which is now the visible default
    (``braking_time_min``); any other value already was the heat-up lead
    and is kept.  The changed values restart auto-tune's learning (its
    baseline changes), so what it learned with the old controller goes too.
    """
    new = {k: v for k, v in options.items() if k not in OBSOLETE_OPTIONS}
    if "correction_kp" in new:
        new["correction_kp"] = kp
    if "derivative_time_min" in new:
        try:
            td_min = float(new["derivative_time_min"])
        except (TypeError, ValueError):
            td_min = 0.0
        if not math.isfinite(td_min) or td_min <= 0:
            new["derivative_time_min"] = braking_time_min
    return new


# Options of dosed top-ups (2.15.0 to 2.23.x, config entry minor version 2),
# a mode the owner removed on 9 Nov 2026: full-power pulses in place of the
# hold near the target, and the zone the pulses kept the room in.  Keys as
# in const.py had them.
DOSING_OPTIONS = ("dosed_topups", "dose_zone_above_c", "dose_zone_below_c")

# The preset temperatures (the number entities; const.py's CONF_*_TARGET).
PRESET_TEMPERATURE_OPTIONS = (
    "comfort_target",
    "eco_target",
    "boost_target",
    "away_target",
    "frost_protection_target",
)


def preset_temperature_changes(
    old_data: Mapping[str, Any],
    old_options: Mapping[str, Any],
    new_data: Mapping[str, Any],
    new_options: Mapping[str, Any],
) -> dict[str, tuple[Any, Any]] | None:
    """What a config entry update changed, when that is only preset
    temperatures: ``{option: (old, new)}``.  None when anything else changed
    too, or nothing did: the room is then reloaded as before.

    2.26.0: a preset temperature is applied to the running room.  Until then
    every one reloaded it (owner's rooms, 5-14 Nov 2026: 58 restarts and
    reloads of the living room in nine days, 30 of them preset temperatures),
    and a reload costs the room its full-push flag, a cycle, the Tado's
    refresh and a "Started" line, and before 2.25.3 the hold's integral.
    """
    if dict(old_data) != dict(new_data):
        return None
    changed = {
        key: (old_options.get(key), new_options.get(key))
        for key in set(old_options) | set(new_options)
        if old_options.get(key) != new_options.get(key)
    }
    if not changed or any(key not in PRESET_TEMPERATURE_OPTIONS for key in changed):
        return None
    return changed



def migrate_options_v2_to_v3(options: Mapping[str, Any]) -> dict[str, Any]:
    """Options of a minor version 2 entry, in the current meaning.

    The dosed top-ups' keys go; a room that was dosed is regulated by the
    hold again.  Everything else stays, the zone's heating power sensor
    included: the valve look-ahead learns from it, the lost-off check and
    the out-of-band sensor read it whenever it is set.
    """
    return {k: v for k, v in options.items() if k not in DOSING_OPTIONS}

