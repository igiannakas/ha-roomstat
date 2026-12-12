"""The hot water manager: the controller, the burner observer and the boiler
statistics on Home Assistant.

``HotWaterManager`` is what the hot water entry runs.  It is not an entity;
the entities (water_heater.py, hotwater_sensors.py, hotwater_controls.py)
read it and call its methods.  It

- listens to the boiler's flow and return sensors (each report feeds the
  burner observer), the presence, arrival and "someone close" entities, the
  Tado water heater, the gas meter helper, every Roomstat room (its regulator's
  mode and its zone's heating %) and the extra zones with their circuit
  selects;
- steps the controller (hotwater_controller.py) at every pipe report, at
  every change of what it reads and every 60 s, and feeds the boiler
  statistics (boiler_stats.py) the same samples;
- sends the one command a step may carry through the shared command pacer
  (the Tado bridge is shared with the rooms' valves): the Tado timer
  ``tado.set_water_heater_timer`` to switch on, ``water_heater.set_operation_mode``
  ``auto`` to hand back; it never sends a manual off;
- keeps the activity log, the statistics' Store, the repairs and the
  watchdog.

Nothing here raises into Home Assistant: a step that fails is logged once per
distinct error with its traceback and the next one runs.  The controller and
the statistics are HA-free and tested on their own; the entity tests drive
this manager through a simulated Tado water heater and the recorded pipes.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .activity import ActivityLog, RoomLogAdapter, clip, event_text
from .boiler import (
    STATUS_IDLE,
    BurnerEvent,
    BurnerEventKind,
    BurnerObserver,
    ObserverView,
    PipeSample,
)
from .boiler_stats import (
    STORE_KEY,
    STORE_MINOR_VERSION,
    STORE_VERSION,
    BoilerStats,
    migrate_store,
)
from .climate_regulation import COMMAND_PACER, CommandRefresher
from .const import CONF_HEATING_POWER_ENTITY_ID, DOMAIN, HW_DATA_KEY
from .hotwater_controller import (
    ACTION_AUTO,
    ACTION_TIMER_ON,
    MODE_AUTO,
    MODE_OFF,
    OUTCOME_NOT_SENT,
    OUTCOME_OK,
    OUTCOME_UNKNOWN,
    Command,
    ControllerInputs,
    Decision,
    HotWaterController,
    RunKind,
    WarningLine,
)
from .hotwater_options import (
    CONF_HW_ARRIVAL,
    CONF_HW_CLOSE,
    CONF_HW_FLOW,
    CONF_HW_GAS_METER,
    CONF_HW_OUTDOOR,
    CONF_HW_PRESENCE,
    CONF_HW_RETURN,
    CONF_HW_WATER_HEATER,
    CONF_KIND,
    EXTRA_ZONE_CIRCUIT,
    EXTRA_ZONE_HEATING,
    KIND_HOT_WATER,
    config_from_options,
    extra_zones,
)
from .parameters import (
    COMMAND_REFRESH_DELAY_S,
    COMMAND_REFRESH_MAX_WAIT_S,
    COMMAND_REFRESH_MIN_AGE_S,
    ENTITY_MISSING_REPORT_S,
    HW_COMMAND_TIMEOUT_S,
    BoilerStatsConfig,
    observer_config_for,
)
from .preheat import parse_arrival, parse_on_off
from .regulation import MODE_COAST, MODE_HEAT, MODE_STOP
from .repairs import (
    async_check_hot_water_entities,
    async_clear_hot_water_issues,
    async_update_hot_water_issues,
)

_LOGGER = logging.getLogger(__name__)

# The controller is stepped this often when nothing else steps it, and the
# watchdog looks this often.
TICK_S = 60.0
WATCHDOG_S = 60.0
# The watchdog takes the manager's lock, but not for longer than this: a drain
# that hangs while holding it must not disable the watchdog.  A drain holds it
# through a command, which may take the pacer's queue and the hot water
# call's own timeout (``HW_COMMAND_TIMEOUT_S``): waiting that long is normal
# and no reason to act without the lock.  The repairs are checked before the
# wait, so nothing the owner sees waits for it.
WATCHDOG_LOCK_TIMEOUT_S = HW_COMMAND_TIMEOUT_S + 30.0
# The statistics are saved every this many ticks, and soon after a run, a
# meter reading or a change of settings.
SAVE_EVERY_TICKS = 5
SAVE_DELAY_S = 30.0
# The state Store (mode, vacation, controller, log) saves sooner: a run in
# progress must come back right after a crash.
STATE_SAVE_DELAY_S = 5.0
# What a circuit select reads for a zone that does not heat through the boiler.
NO_HEATING_CIRCUIT = "no_heating_circuit"
# Several answers in a row (a give-up ``auto`` after a failure).
MAX_COMMANDS_PER_STEP = 4
NOTIFICATION_ID = "roomstat_hot_water_no_reheat"
# The parts whose failure shows on the problem sensor and in the repairs.
FAILING_PARTS = frozenset({"statistics", "step", "tick", "watchdog", "repairs"})
# The name the hot water log lines carry in Home Assistant's log.
LOG_NAME = "Roomstat"
# The sibling Tado entity that says how an overlay ends.
OVERLAY_SUFFIX = "_overlay"
# Tado heat shown with no known end (no overlay sensor, or one that says nothing)
# is taken as a MANUAL overlay after this long: the cloud's lag between the
# water heater and its overlay sensor is 1-3 minutes (design 3.9).
OVERLAY_UNKNOWN_GRACE_S = 180.0
# The mode and the controller's state, saved on change (the entry owns them;
# the water heater entity is only a view).
STATE_STORE_KEY = "roomstat.hot_water_state"
STATE_STORE_VERSION = 1
# A save written by a NEWER major version is not read (an older Roomstat
# cannot know its layout): Home Assistant's Store raises
# ``UnsupportedStorageVersionError`` before any migrate function runs.  The
# file is copied, as it is on disk, to the same key with this suffix (one
# copy, replaced by a later one) before the first save overwrites it, so a
# downgrade that is undone finds it.  Deleting the entry removes these too.
NEWER_SUFFIX = ".newer"


def timer_period(timer_s: int | float) -> str:
    """``HH:MM:SS`` of a Tado timer (4500 s is ``01:15:00``)."""
    total = max(0, int(round(timer_s)))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _float(state: Any) -> float | None:
    """A state's value as a finite float; None for unavailable, unknown and
    anything else that is not a number."""
    raw = getattr(state, "state", None)
    if raw in (None, "unknown", "unavailable", ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _state_ts(state: Any) -> float:
    """When a state was last reported (a repeat of the same value included)."""
    stamps = [getattr(state, name, None) for name in ("last_reported", "last_updated")]
    return max(s.timestamp() for s in stamps if s is not None)


class _BoilerStore(Store):
    """The statistics' Store; a later minor version migrates in place.  A newer
    major version never reaches this function (Home Assistant's Store raises
    ``UnsupportedStorageVersionError`` first; ``_async_load_one``)."""

    async def _async_migrate_func(self, old_major_version, old_minor_version, old_data):
        return migrate_store(old_major_version, old_minor_version, old_data)


class _StateStore(Store):
    """The hot water state's Store (mode, vacation, controller, log).  Another
    minor version is read as it is (a newer major one never reaches this
    function, as for the statistics)."""

    async def _async_migrate_func(self, old_major_version, old_minor_version, old_data):
        if old_major_version == STATE_STORE_VERSION:
            return old_data
        raise ValueError(f"unknown state version {old_major_version}.{old_minor_version}")


def _copy_storage_file(source: str, target: str) -> None:
    """Copy a Store's file as it is on disk to ``target``, replacing an older
    copy (written to a temporary file first, then renamed over it).  Runs in
    an executor thread."""
    with open(source, "rb") as handle:
        raw = handle.read()
    temporary = f"{target}.tmp"
    with open(temporary, "wb") as handle:
        handle.write(raw)
    os.replace(temporary, target)


def store_keys() -> tuple[str, ...]:
    """Every Store key the hot water entry writes (deleting the entry removes
    them all)."""
    return (STATE_STORE_KEY, STORE_KEY,
            STATE_STORE_KEY + NEWER_SUFFIX, STORE_KEY + NEWER_SUFFIX)


@dataclass
class _RoomLink:
    """A Roomstat room the manager watches."""

    name: str
    entity_id: str
    climate: Any
    coordinator: Any
    heating_entity_id: str | None
    unsub: Callable[[], None]


class HotWaterManager:
    """What the hot water entry runs.  See the module docstring."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.cfg, self.gas_cfg = config_from_options(entry.options)
        # The cut-out range follows the boiler's flow setting (2.28.9); an
        # options change reloads the entry, so this is built again then.
        self.obs_cfg = observer_config_for(self.cfg.flow_setting_c)
        self.tz = dt_util.get_default_time_zone()
        self.observer = BurnerObserver(self.obs_cfg)
        self.controller = HotWaterController(self.cfg, self.tz, observer_cfg=self.obs_cfg)
        self.stats = BoilerStats(self.obs_cfg, self.gas_cfg, self.cfg, self.tz,
                                 BoilerStatsConfig())
        self.mode = MODE_AUTO
        self.vacation = False
        # The water heater's own report of what Tado shows.
        self.tado_heat_shown: bool | None = None
        self.tado_heat_manual = False
        # The last time the zone was read as not heating (None: never).  A
        # state that went off and on between two steps still shows in it.
        self.tado_off_seen_ts: float | None = None
        # When Home Assistant last reported the zone's state (``last_reported``,
        # moved by every write, an unchanged state's included), and whether
        # the zone's entity is missing or unavailable: a state reported after
        # a switch-on's answer that shows no heat proves it did not land.
        self.tado_state_ts: float | None = None
        self.tado_unavailable = False
        # The zone's overlay sensor (None: missing, unavailable or unknown),
        # and the owner's OFF in the Tado app: the zone ``off`` with its
        # overlay on (fifth review MINOR 4).  Without a working overlay
        # sensor an ``off`` is read as no heat, as before.
        self.tado_overlay_on: bool | None = None
        self.tado_held_off = False
        # One refresh of the zone after a command (the rooms' refresher class,
        # an instance of our own: the rooms' one is theirs to cancel).
        self._refresher = CommandRefresher(
            COMMAND_REFRESH_DELAY_S, COMMAND_REFRESH_MAX_WAIT_S, COMMAND_REFRESH_MIN_AGE_S)
        # What the problem repairs and the sensors read.
        self.consecutive_command_failures = 0
        self.meter_rejected: str | None = None
        self.started = False
        # The boiler's status as the observer reads it (stepped with the controller).
        self.boiler_status = STATUS_IDLE
        self.activity = ActivityLog()
        self.activity_entity: Any = None
        self._log = RoomLogAdapter(_LOGGER, LOG_NAME, self._activity_event)
        self._listeners: list[Callable[[], None]] = []
        self._lock = asyncio.Lock()
        self._queue: list[tuple[ObserverView, list[BurnerEvent]]] = []
        self._tasks: set[asyncio.Future] = set()
        self._unsubs: list[Callable[[], None]] = []
        self._zone_unsub: Callable[[], None] | None = None
        self._zone_ids: tuple[str, ...] = ()
        self._rooms: dict[str, _RoomLink] = {}
        self._episodes: dict[str, int] = {}
        self._room_pushing: dict[str, bool] = {}
        self._room_stopped_ts: float | None = None
        # Per room: its regulator's last mode, and when it went to coast or
        # stop (its valve told to shut) from another mode (2.28.6: a buffer
        # run's cut-out right after it is the room's, ``rooms_shut``).
        self._room_mode: dict[str, str] = {}
        self._room_shut: dict[str, float] = {}
        self._last_calling: frozenset[str] = frozenset()
        # Each zone's last known reading (calling, when read): kept for
        # ``zone_unknown_keep_s`` while its sensor is not known.
        self._zone_known: dict[str, tuple[bool, float]] = {}
        self._last_error: str | None = None
        self._step_error: str | None = None
        # The last failure logged for each other part (repairs, tick, ...): a
        # step that works does not make the same failure of another part new.
        self._part_errors: dict[str, str] = {}
        self._store: _BoilerStore | None = None
        self._state_store: Store | None = None
        self._saved_state: dict | None = None
        self._load_notes: list[str] = []
        self._save_pending = False
        self._state_save_pending = False
        self._armed_saved = False
        # Parts that failed on their last run (cleared when they work again):
        # the problem sensor and the repairs read them.
        self._failing: dict[str, str] = {}
        # Why the zone's overlay sensor tells nothing about an overlay's end:
        # "missing" or "unavailable" (None when it does).
        self.overlay_problem: str | None = None
        self._overlay_unknown_since: float | None = None
        self._overlay_problem_since: float | None = None
        # The overlay sensor's problem last warned about (None: none, or it
        # was fixed since).
        self._overlay_warned: str | None = None
        # Heat is shown and the overlay sensor, though it exists, says nothing
        # about its end (taken as MANUAL).
        self.overlay_end_unknown = False
        self._ticks = 0
        self._no_reheat_notified = False
        self._shown_warnings: tuple[str, ...] = ()
        self._watch = None
        self._overlay_entity_id: str | None = None
        # The monotonic clock the watchdog's "no step for 10 minutes" is
        # judged on (a test drives it; a step of the wall clock is no stall).
        self.monotonic: Callable[[], float] = time.monotonic

    # ------------------------------------------------------------------
    # Entities: listeners and the activity log
    # ------------------------------------------------------------------

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """``listener`` is called after every step (an entity writes its
        state); returns what removes it."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - one entity must not stop the rest
                _LOGGER.debug("A hot water entity could not write its state", exc_info=True)

    def _activity_event(self, level: int, text: str) -> None:
        added = self.activity.add_event(time.time(), event_text(level, text))
        self._activity_write(added)

    def _activity_write(self, lines: int) -> None:
        """Write the activity sensor once per new line, so the state history
        keeps every line, not just the last of a burst."""
        sensor = self.activity_entity
        if lines <= 0 or sensor is None or getattr(sensor, "hass", None) is None:
            return
        loop = getattr(self.hass, "loop", None)
        loop_thread = getattr(self.hass, "loop_thread_id", None)
        if loop is not None and loop_thread is not None and threading.get_ident() != loop_thread:
            loop.call_soon_threadsafe(sensor.async_write_ha_state)
            return
        for entry in reversed(self.activity.entries()[:lines]):
            sensor.pending_line = entry.text
            sensor.async_write_ha_state()
        sensor.pending_line = None

    @property
    def activity_state(self) -> str | None:
        """The latest line (the activity sensor's state)."""
        latest = self.activity.latest
        return clip(latest.text) if latest is not None else None

    def activity_log_lines(self) -> list[str]:
        """The recent lines, newest first, with their local time."""
        now = time.time()
        return [f"{self._hhmm(e.ts, now)}  {e.text}" for e in self.activity.entries()]

    def _hhmm(self, ts: float, now: float) -> str:
        try:
            when = datetime.fromtimestamp(ts, tz=self.tz)
            today = datetime.fromtimestamp(now, tz=self.tz)
        except (OverflowError, OSError, ValueError):
            return "?"
        return when.strftime("%H:%M" if when.date() == today.date() else "%a %H:%M")

    def _log_lines(self, lines: list[str]) -> None:
        for line in lines:
            if isinstance(line, WarningLine):
                self._log.warning("%s", line)
            else:
                self._log.info("%s", line)

    # ------------------------------------------------------------------
    # Start and stop
    # ------------------------------------------------------------------

    async def async_load_store(self) -> None:
        """Take the statistics back from the Store; a save that cannot be
        read starts afresh, with a line."""
        self._store = _BoilerStore(self.hass, STORE_VERSION, STORE_KEY,
                                   minor_version=STORE_MINOR_VERSION)
        now = time.time()
        # Whatever the saved data holds, the entry sets up: unreadable data
        # starts that part fresh, with one warning and one activity line.
        data = await self._async_load_one(self._store, "boiler statistics", STORE_KEY)
        try:
            self.stats = BoilerStats.from_store(
                data, self.obs_cfg, self.gas_cfg, self.cfg, self.tz, BoilerStatsConfig(),
                now=now)
        except Exception as err:  # noqa: BLE001 - never stop the setup for old statistics
            self._load_failed("boiler statistics", f"{type(err).__name__}: {err}")
            self.stats = BoilerStats.from_store(
                None, self.obs_cfg, self.gas_cfg, self.cfg, self.tz, BoilerStatsConfig(),
                now=now)
        self._load_notes.extend(self.stats.take_lines())
        added = self.stats.seed_meter()
        if added:
            self._load_notes.append(f"Gas meter: {added} earlier readings recorded")
        self._state_store = _StateStore(self.hass, STATE_STORE_VERSION, STATE_STORE_KEY)
        loaded = await self._async_load_one(self._state_store, "hot water state",
                                            STATE_STORE_KEY)
        if loaded is not None and not isinstance(loaded, dict):
            self._load_failed("hot water state", f"a {type(loaded).__name__}, not a mapping")
            loaded = None
        self._saved_state = loaded

    def _load_failed(self, what: str, why: str) -> None:
        """One warning and one activity line (kept for the start: the log is
        taken back from the Store after the Stores load)."""
        text = f"Hot water: the saved {what} could not be read ({why}): starting fresh"
        _LOGGER.warning("%s", text)
        self._load_notes.append(text)

    async def _async_load_one(self, store: Any, what: str, key: str) -> Any:
        """The Store's data, or None when it cannot be loaded.  Never raises.

        A file from a newer major version makes Home Assistant's Store raise
        ``UnsupportedStorageVersionError`` before any migrate function runs
        (helpers/storage.py, 2026.11): the file is then copied, as it is, to
        ``key`` + ``.newer`` (in an executor job), so the fresh start's first
        save does not destroy it; one warning and one activity line say so."""
        try:
            return await store.async_load()
        except asyncio.CancelledError:
            raise
        except UnsupportedStorageVersionError as err:
            kept = key + NEWER_SUFFIX
            try:
                source = store.path
                await self.hass.async_add_executor_job(
                    _copy_storage_file, source, source + NEWER_SUFFIX)
                where = f"the newer data is kept under {kept}"
            except asyncio.CancelledError:
                raise
            except Exception as copy_err:  # noqa: BLE001 - a fresh start still beats none
                where = f"the newer data could not be kept ({type(copy_err).__name__}: {copy_err})"
            found = getattr(err, "found_version", "?")
            self._load_failed(what, f"saved by a newer version of Roomstat (version {found}); "
                                    f"{where}")
            return None
        except Exception as err:  # noqa: BLE001 - a new start beats no start
            self._load_failed(what, f"{type(err).__name__}: {err}")
            return None

    async def async_start(self, saved: dict | None = None) -> None:
        """The entry is set up (``async_setup_hot_water``, whether or not the
        water heater entity is enabled): take the controller, the mode and the
        log back from the state Store (or ``saved``), listen and start the
        timers."""
        if self.started:
            return
        now = time.time()
        if saved is None:
            saved = self._saved_state
        saved = saved if isinstance(saved, dict) else {}
        mode = saved.get("mode")
        if mode not in (MODE_AUTO, MODE_OFF):
            mode = MODE_AUTO
        self.mode = mode
        # Only a real ``True`` puts the entry on vacation (a malformed value
        # must not stop the reheats); the log and the controller read what
        # they can and start fresh on the rest.
        self.vacation = saved.get("vacation") is True
        try:
            self.activity.restore(saved.get("activity"))
        except Exception as err:  # noqa: BLE001 - a lost log is not a lost controller
            _LOGGER.warning("The hot water activity log could not be read: %s", err)
        controller_data = saved.get("controller")
        if controller_data is not None:
            self.controller = HotWaterController.restore(
                controller_data, self.cfg, self.tz, now, observer_cfg=self.obs_cfg)
        self._armed_saved = self.controller.vacation_armed
        notes = self.controller.take_notes()
        for note in notes:
            if "could not be read" in note:
                _LOGGER.warning("%s", note)
        resumed = self.controller.run is not None
        self._log_lines(self._load_notes)
        self._load_notes = []
        self._log.info(
            "Started: hot water %s%s%s", self.mode, ", on vacation" if self.vacation else "",
            f", run in progress ({self.controller.run.kind})" if resumed else "")
        self._log_lines(notes)
        self._repair_full_cycle_at_limit(now)
        self._watch = None
        self._sync_water_heater(now)
        self._sync_rooms()
        self._seed_pipes(now)
        self._listen()
        self.started = True
        self._unsubs.append(async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=TICK_S)))
        self._unsubs.append(async_track_time_interval(
            self.hass, self._async_watchdog, timedelta(seconds=WATCHDOG_S)))
        # Home Assistant does not unload config entries when it stops, so
        # ``async_stop`` does not run then: this listener saves.
        self._unsubs.append(self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_on_ha_stop))
        self._enqueue(now, [])
        await self._async_drain()
        await self._async_save_state()

    def _repair_full_cycle_at_limit(self, now: float) -> None:
        """2.28.9, once: a full cycle a build before it left pending at its
        two-hour limit with the boiler burning throughout counts as done
        (``HotWaterController.repair_full_cycle_at_limit``, which says what
        it matches on).  Contained: a repair that cannot be made is not."""
        try:
            line = self.controller.repair_full_cycle_at_limit(
                self.stats.runs(), [(r.start_ts, r.end_ts) for r in self.stats.records()], now)
        except Exception:  # noqa: BLE001 - never stop the start for a repair
            _LOGGER.debug("The full cycle repair could not be made", exc_info=True)
            return
        if line:
            self._log.info("%s", line)

    async def _async_on_ha_stop(self, _event: Any = None) -> None:
        """Home Assistant is stopping: save the state and the statistics now
        (awaited, so the save is done before the final write).  A run in
        progress is left to its Tado timer."""
        await self._async_save_state()
        await self._async_save_stats()

    async def async_stop(self) -> None:
        """Unload: stop listening, save the statistics.  A run in progress is
        left to its Tado timer and picked up again at the next start."""
        self.started = False
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001 - a listener that already ran (the stop event)
                _LOGGER.debug("A hot water listener could not be removed", exc_info=True)
        self._unsubs.clear()
        if self._zone_unsub is not None:
            self._zone_unsub()
            self._zone_unsub = None
        for link in self._rooms.values():
            link.unsub()
        self._rooms.clear()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._refresher.cancel()
        await self._async_save_stats()
        await self._async_save_state()

    async def _async_save_stats(self) -> None:
        """Save the statistics now (contained)."""
        if self._store is None:
            return
        self._save_pending = False       # an immediate save replaces a delayed one
        try:
            await self._store.async_save(self.stats.to_store())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never stop an unload for a save
            _LOGGER.warning("The boiler statistics could not be saved", exc_info=True)

    async def _async_save_state(self) -> None:
        """Save the mode, the vacation, the controller and the log now.

        Awaited and contained: a save that fails is logged once per distinct
        error (and in the activity log) and never stops the loop; the next
        save tries again.  Home Assistant's ``Store.async_save`` replaces a
        delayed save that is waiting (its data function is then never called),
        so the delayed-save flag is reset here."""
        if self._state_store is None:
            return
        self._state_save_pending = False
        try:
            await self._state_store.async_save(self.extra_data())
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - never stop a change or an unload for a save
            self._error_once("state save", err)
        else:
            self._part_ok("state save")

    def _schedule_state_save(self) -> None:
        """Save the state in a few seconds (one delayed save at a time): the
        periodic save.  Every command, its answer, the end of a run and a
        change of the mode or vacation are saved at once instead
        (``_async_save_state``, awaited): a restart at any moment resumes the
        run, a crash loses what happened since the last command and the last
        periodic save."""
        if self._state_store is None or self._state_save_pending:
            return
        self._state_save_pending = True

        def data() -> dict:
            self._state_save_pending = False
            return self.extra_data()

        self._state_store.async_delay_save(data, STATE_SAVE_DELAY_S)

    def extra_data(self) -> dict[str, Any]:
        """What the state Store saves: the mode and the vacation (also the
        controller's own ``vacation_armed``), the controller and the log."""
        return {
            "controller": self.controller.to_dict(), "mode": self.mode,
            "vacation": self.vacation, "activity": self.activity.as_dict(),
        }

    # ------------------------------------------------------------------
    # Listening
    # ------------------------------------------------------------------

    def _listen(self) -> None:
        opts = self.entry.options
        pipes = [opts[k] for k in (CONF_HW_FLOW, CONF_HW_RETURN) if opts.get(k)]
        for tracker in (async_track_state_change_event, async_track_state_report_event):
            self._unsubs.append(tracker(self.hass, pipes, self._on_pipe_event))
        inputs = [opts[k] for k in (CONF_HW_PRESENCE, CONF_HW_ARRIVAL, CONF_HW_CLOSE,
                                    CONF_HW_WATER_HEATER) if opts.get(k)]
        self._unsubs.append(async_track_state_change_event(
            self.hass, inputs, self._on_input_event))
        if opts.get(CONF_HW_GAS_METER):
            self._unsubs.append(async_track_state_change_event(
                self.hass, [opts[CONF_HW_GAS_METER]], self._on_meter_event))

    @callback
    def _on_pipe_event(self, event: Any) -> None:
        """A pipe sensor reported: feed the observer and step."""
        try:
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            sample = self._pipe_sample(_state_ts(new_state))
            events = self.observer.feed(sample)
            self._enqueue(sample.ts, events)
        except Exception as err:  # noqa: BLE001 - a bad report must not stop the listener
            self._error_once("pipe report", err)
        else:
            self._part_ok("pipe report")

    def _pipe_sample(self, ts: float) -> PipeSample:
        opts = self.entry.options
        flow = _float(self.hass.states.get(opts.get(CONF_HW_FLOW, "")))
        ret = _float(self.hass.states.get(opts.get(CONF_HW_RETURN, "")))
        return PipeSample(ts, flow, ret)

    def _seed_pipes(self, now: float) -> None:
        """The pipe sensors' current readings, so a start does not wait for
        the next change (a first sample can show no flame, so it has no events)."""
        opts = self.entry.options
        states = [self.hass.states.get(opts.get(k, "")) for k in (CONF_HW_FLOW, CONF_HW_RETURN)]
        stamps = [_state_ts(s) for s in states if s is not None]
        if stamps:
            self.observer.feed(self._pipe_sample(min(now, max(stamps))))

    @callback
    def _on_input_event(self, event: Any) -> None:
        """Presence, arrival, someone close or the water heater changed."""
        try:
            now = time.time()
            if event.data.get("entity_id") == self.entry.options.get(CONF_HW_WATER_HEATER):
                self._optional("water heater state", self._sync_water_heater, now)
            self._enqueue(now, [])
        except Exception as err:  # noqa: BLE001 - never raise into the event loop
            self._error_once("input change", err)
        else:
            self._part_ok("input change")

    @callback
    def _on_meter_event(self, event: Any) -> None:
        """The gas meter helper changed: a reading, if it went from one
        number to another."""
        try:
            old, new = event.data.get("old_state"), event.data.get("new_state")
            before, after = _float(old), _float(new)
            if before is None or after is None:
                return
            ok, line = self.stats.add_meter_reading(new.last_updated.timestamp(), after)
            self._log_lines(self.stats.take_lines())
            if ok:
                self.meter_rejected = None
            else:
                self.meter_rejected = line.removeprefix("Gas meter reading rejected: ")
                self._log.warning("%s", line)
            self._schedule_save()
            self._notify()
        except Exception as err:  # noqa: BLE001 - never raise into the event loop
            self._error_once("meter reading", err)
        else:
            self._part_ok("meter reading")

    @callback
    def _on_zone_event(self, _event: Any) -> None:
        """A zone's heating % changed: step when who is calling changed."""
        try:
            calling = self._zones_calling()
            if calling != self._last_calling:
                self._enqueue(time.time(), [])
        except Exception as err:  # noqa: BLE001 - never raise into the event loop
            self._error_once("zone change", err)
        else:
            self._part_ok("zone change")

    @callback
    def _on_room_event(self, event: Any) -> None:
        """A room's thermostat wrote its state: its regulator's mode."""
        try:
            entity_id = event.data.get("entity_id")
            link = next((r for r in self._rooms.values() if r.entity_id == entity_id), None)
            if link is not None:
                self._room_cycle(link, time.time())
        except Exception as err:  # noqa: BLE001 - never raise into the event loop
            self._error_once("room change", err)
        else:
            self._part_ok("room change")

    # ------------------------------------------------------------------
    # The rooms and the zones
    # ------------------------------------------------------------------

    def _sync_rooms(self) -> None:
        """Find the loaded Roomstat rooms (they load in any order, and a
        reload gives a room a new thermostat object)."""
        domain_data = self.hass.data.get(DOMAIN, {})
        seen: set[str] = set()
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self.entry.entry_id or entry.data.get(CONF_KIND) == KIND_HOT_WATER:
                continue
            coordinator = domain_data.get(entry.entry_id)
            climate = getattr(coordinator, "climate_entity", None)
            entity_id = getattr(climate, "entity_id", None)
            if climate is None or not entity_id:
                continue
            seen.add(entry.entry_id)
            link = self._rooms.get(entry.entry_id)
            if link is not None and link.climate is climate:
                link.coordinator = coordinator
                continue
            if link is not None:
                link.unsub()
            link = self._rooms[entry.entry_id] = _RoomLink(
                name=entry.title, entity_id=entity_id, climate=climate, coordinator=coordinator,
                heating_entity_id=entry.options.get(CONF_HEATING_POWER_ENTITY_ID),
                unsub=async_track_state_change_event(self.hass, [entity_id], self._on_room_event),
            )
            self._room_cycle(link, time.time())
        for entry_id in set(self._rooms) - seen:
            self._rooms.pop(entry_id).unsub()
        self._sync_zone_listener()

    def _sync_zone_listener(self) -> None:
        ids: set[str] = {r.heating_entity_id for r in self._rooms.values() if r.heating_entity_id}
        for zone in extra_zones(self.entry.options):
            ids.update((zone[EXTRA_ZONE_HEATING], zone[EXTRA_ZONE_CIRCUIT]))
        wanted = tuple(sorted(ids))
        if wanted == self._zone_ids and (self._zone_unsub is not None or not wanted):
            return
        if self._zone_unsub is not None:
            self._zone_unsub()
            self._zone_unsub = None
        self._zone_ids = wanted
        if wanted:
            self._zone_unsub = async_track_state_change_event(
                self.hass, list(wanted), self._on_zone_event)

    def _room_cycle(self, link: _RoomLink, now: float) -> None:
        """A room's regulator after a cycle: the statistics' overlay events,
        and the heat-up episodes and stops the controller's buffer rule reads."""
        result = getattr(link.climate, "last_regulation", None)
        if result is None:
            return
        mode = getattr(result, "mode", None)
        full_push = bool(getattr(result, "full_push", False))
        pushing = mode == MODE_HEAT or full_push
        was = self._room_pushing.get(link.name, False)
        if pushing and not was:
            self._episodes[link.name] = self._episodes.get(link.name, 0) + 1
        if was and not pushing and mode in (MODE_COAST, MODE_STOP):
            self._room_stopped_ts = now
        self._room_pushing[link.name] = pushing
        shut = mode in (MODE_COAST, MODE_STOP)
        before = self._room_mode.get(link.name)
        self._room_mode[link.name] = str(mode)
        shut_changed = False
        if not shut:
            shut_changed = self._room_shut.pop(link.name, None) is not None
        elif before is not None and before not in (MODE_COAST, MODE_STOP):
            # Shut from a mode that could open the valve; a room first seen
            # shut has no known moment and is left out.
            self._room_shut[link.name] = now
            shut_changed = True
        room_c = getattr(link.climate, "native_current_temperature", None)
        target_c = getattr(link.climate, "native_target_temperature", None)
        self._optional("statistics (rooms)", self._stats_room, link.name, now, str(mode), full_push,
                       room_c, target_c)
        if pushing != was or shut_changed:
            self._enqueue(now, [])

    def _stats_room(self, name: str, now: float, mode: str, full_push: bool,
                    room_c: Any, target_c: Any) -> None:
        self._log_lines(self.stats.on_room(name, now, mode, full_push, room_c, target_c))

    def _zone_heating(self, entity_id: str | None) -> float | None:
        return _float(self.hass.states.get(entity_id)) if entity_id else None

    def _zones_calling(self, now: float | None = None) -> frozenset[str]:
        """The zones that call for heat (``_zone_states``)."""
        return self._zone_states(time.time() if now is None else now)[0]

    def _zone_reads(self) -> dict[str, bool | None]:
        """Each watched zone as read now: calling (True), not calling (False:
        a real 0, or an extra zone on its no-heating circuit) or not known
        (None: its heating sensor, or an extra zone's circuit select,
        unavailable, unknown or missing).  A room with no heating sensor set
        reads the coordinator's heating power, None there being 0 as
        before (no sensor: not watched)."""
        reads: dict[str, bool | None] = {}
        for link in self._rooms.values():
            if link.heating_entity_id:
                power = self._zone_heating(link.heating_entity_id)
                reads[link.name] = None if power is None else power > 0
            else:
                power = (getattr(link.coordinator, "data", None) or {}).get("heating_power")
                reads[link.name] = isinstance(power, (int, float)) and power > 0
        for zone in extra_zones(self.entry.options):
            power = self._zone_heating(zone[EXTRA_ZONE_HEATING])
            circuit = getattr(self.hass.states.get(zone[EXTRA_ZONE_CIRCUIT]), "state", None)
            name = zone[EXTRA_ZONE_HEATING]
            if power is not None and power <= 0:
                reads[name] = False
            elif circuit == NO_HEATING_CIRCUIT:
                reads[name] = False
            elif power is None or circuit in (None, "unknown", "unavailable", ""):
                reads[name] = None
            else:
                reads[name] = True
        return reads

    def _zone_states(self, now: float) -> tuple[frozenset[str], frozenset[str]]:
        """(calling, not known).  A zone not read now keeps its last known
        value for ``zone_unknown_keep_s`` (a failed Tado refresh marks every
        zone unavailable until the next one), both ways: calling if it last
        called, known not calling if it last did not.  "Not known" is a zone
        with no reading inside the keep time: for a flame's proof that no
        zone calls, and for the full cycle's pause, such a zone may call
        (the controller's ``zones_unknown``)."""
        keep = self.controller.cfg.zone_unknown_keep_s
        calling: set[str] = set()
        unknown: set[str] = set()
        for name, value in self._zone_reads().items():
            if value is not None:
                self._zone_known[name] = (value, now)
                if value:
                    calling.add(name)
                continue
            last = self._zone_known.get(name)
            if last is not None and 0.0 <= now - last[1] <= keep:
                # Kept both ways: calling stays calling, and not calling
                # stays known not calling (a failed Tado refresh marks the
                # rooms' sensors unavailable with the hot water zone: a
                # flame then must still confirm our switch-on, fifth review
                # MINOR 1; review 7 delta D-MAJOR 2).
                if last[0]:
                    calling.add(name)
                continue
            unknown.add(name)
        return frozenset(calling), frozenset(unknown)

    # ------------------------------------------------------------------
    # The Tado water heater
    # ------------------------------------------------------------------

    def _sync_water_heater(self, now: float) -> None:
        """What Tado shows: heat (a timer or manual overlay) or not, and
        whether the overlay has no end.

        A heat whose end is not known (the zone's overlay sensor is missing,
        unavailable or says nothing) is taken as MANUAL once it has been
        shown for ``OVERLAY_UNKNOWN_GRACE_S``: the controller then hands it
        back after the run cap, as it does a MANUAL one.  The other way would
        trust a timer that may not exist."""
        termination = self._overlay_termination()
        state = self.hass.states.get(self.entry.options.get(CONF_HW_WATER_HEATER, ""))
        shown = getattr(state, "state", None)
        self.tado_overlay_on = self._overlay_on()
        self.tado_held_off = shown == "off" and self.tado_overlay_on is True
        self.tado_unavailable = shown in (None, "unavailable")
        try:
            self.tado_state_ts = _state_ts(state) if state is not None else None
        except (AttributeError, TypeError, ValueError):
            self.tado_state_ts = None
        if shown in (None, "unknown", "unavailable"):
            self.tado_heat_shown = None
            self.tado_heat_manual = False
            self._overlay_unknown_since = None
            self.overlay_end_unknown = False
            return
        self.tado_heat_shown = shown == "heat"
        if not self.tado_heat_shown:
            self.tado_off_seen_ts = now
            self.tado_heat_manual = False
            self._overlay_unknown_since = None
            self.overlay_end_unknown = False
            return
        if termination is None:
            if self._overlay_unknown_since is None:
                self._overlay_unknown_since = now
            self.tado_heat_manual = now - self._overlay_unknown_since >= OVERLAY_UNKNOWN_GRACE_S
            self.overlay_end_unknown = self.tado_heat_manual
            return
        self._overlay_unknown_since = None
        self.overlay_end_unknown = False
        self.tado_heat_manual = termination.upper() == "MANUAL"

    def _overlay_termination(self) -> str | None:
        """How the zone's overlay ends (``MANUAL``, ``TIMER``, ...), None when
        the zone's overlay sensor cannot say; ``overlay_problem`` says why."""
        entity_id = self._find_overlay_entity()
        state = self.hass.states.get(entity_id) if entity_id else None
        if entity_id is None or state is None:
            problem: str | None = "missing"
        elif getattr(state, "state", None) in ("unavailable", "unknown"):
            problem = "unavailable"
        else:
            problem = None
        if problem is not None and self.overlay_problem is None:
            self._overlay_problem_since = time.time()
        if problem is None:
            self._overlay_problem_since = None
            self._overlay_warned = None
        self.overlay_problem = problem
        # Warned once the problem has lasted OVERLAY_UNKNOWN_GRACE_S (2.28.5):
        # at every Home Assistant start the Tado entities load after Roomstat
        # and read missing, then unavailable, for a few seconds, which logged
        # two warnings and two activity lines each time.  Only the warning
        # waits: how a heat with no known end is treated is unchanged.
        if (problem is not None and problem != self._overlay_warned
                and self._overlay_problem_since is not None
                and time.time() - self._overlay_problem_since >= OVERLAY_UNKNOWN_GRACE_S):
            self._overlay_warned = problem
            self._log.warning(
                "The Tado overlay sensor of the hot water zone is %s: a heat from outside "
                "Roomstat is treated as MANUAL and handed back after the run cap", problem)
        if problem is not None:
            return None
        termination = (getattr(state, "attributes", None) or {}).get("termination")
        return termination if isinstance(termination, str) and termination else None

    def _overlay_on(self) -> bool | None:
        """The zone's overlay sensor: on, off, or None when it cannot say
        (missing, unavailable, unknown)."""
        entity_id = self._find_overlay_entity()
        value = getattr(self.hass.states.get(entity_id) if entity_id else None, "state", None)
        return {"on": True, "off": False}.get(value)

    def _find_overlay_entity(self) -> str | None:
        if self._overlay_entity_id is not None:
            return self._overlay_entity_id
        try:
            registry = er.async_get(self.hass)
            heater = registry.async_get(self.entry.options.get(CONF_HW_WATER_HEATER, ""))
            if heater is None or heater.device_id is None:
                return None
            for item in er.async_entries_for_device(registry, heater.device_id):
                if item.domain == "binary_sensor" and item.entity_id.endswith(OVERLAY_SUFFIX):
                    self._overlay_entity_id = item.entity_id
                    return item.entity_id
        except Exception:  # noqa: BLE001 - a heat overlay with no known end is left to run
            _LOGGER.debug("Could not look up the zone's overlay sensor", exc_info=True)
        return None

    def _tado_temperature(self) -> float | None:
        """The target the zone shows, for a zone that sets a temperature: a
        timer then needs it (Tado heats to the zone's minimum without one);
        an on/off zone shows none and Tado drops it anyway."""
        state = self.hass.states.get(self.entry.options.get(CONF_HW_WATER_HEATER, ""))
        value = (getattr(state, "attributes", None) or {}).get("temperature")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
        return float(value)

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def _enqueue(self, now: float, events: list[BurnerEvent]) -> None:
        """Queue the observer's picture at ``now`` and its events, and drain
        the queue in the background."""
        self._queue.append((self.observer.view(now), events))
        if self.started:
            task = self.hass.async_create_task(self._async_drain())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _async_drain(self) -> None:
        """Process the queued samples in order (a step each)."""
        async with self._lock:
            while self._queue:
                view, events = self._queue.pop(0)
                try:
                    await self._async_process(view, events)
                    self._part_ok("step")
                    self._step_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - the loop must keep running
                    self._error_once("step", err)
            self._notify()

    def _inputs(self, view: ObserverView, events: list[BurnerEvent]) -> ControllerInputs:
        opts = self.entry.options
        now = view.ts
        arrival = parse_arrival(getattr(self.hass.states.get(opts.get(CONF_HW_ARRIVAL, "")),
                                        "state", None))
        pause_points = ()
        if any(e.kind is BurnerEventKind.FLAME_ON for e in events):
            pause_points = tuple(self.observer.pause_points())
        # A room's burn: lit while a zone calls and no run of ours is on.
        zones, unknown = self._zone_states(now)
        firing = None
        if view.lit and view.flame_on_ts is not None and zones and self.controller.run is None:
            firing = max(0.0, now - view.flame_on_ts)
        return ControllerInputs(
            now=now, mode=self.mode, vacation=self.vacation, view=view, events=events,
            tado_heat_shown=self.tado_heat_shown, zones_calling=zones,
            room_burn_firing_s=firing, room_heatup_episodes=dict(self._episodes),
            room_stopped_ts=self._room_stopped_ts,
            someone_home=parse_on_off(getattr(self.hass.states.get(
                opts.get(CONF_HW_PRESENCE, "")), "state", None)),
            arrival_ts=arrival,
            someone_close=parse_on_off(getattr(self.hass.states.get(
                opts.get(CONF_HW_CLOSE, "")), "state", None)),
            pause_points=pause_points, tado_heat_manual=self.tado_heat_manual,
            tado_off_seen_ts=self.tado_off_seen_ts, mono=self.monotonic(),
            tado_state_ts=self.tado_state_ts, tado_unavailable=self.tado_unavailable,
            tado_overlay_on=self.tado_overlay_on, tado_held_off=self.tado_held_off,
            zones_unknown=unknown, rooms_shut=dict(self._room_shut),
        )

    async def _async_process(self, view: ObserverView, events: list[BurnerEvent]) -> None:
        inputs = self._inputs(view, events)
        self._last_calling = inputs.zones_calling
        hot_water_on = self.controller.run is not None or bool(self.tado_heat_shown)
        outdoor = _float(self.hass.states.get(self.entry.options.get(CONF_HW_OUTDOOR, "")))
        # The controller first: control never depends on reporting.  The
        # statistics, the boiler's status and every sensor write come after it
        # and each fails on its own (``_optional``).
        decision = self.controller.step(inputs)
        self._optional("statistics (sample)", self._sample_statistics, view, events, inputs,
                       hot_water_on, outdoor)
        await self._async_apply(decision)
        if (self.consecutive_command_failures and self._heater_unavailable() is None
                and self.controller.commands_settled):
            # Tado is back and nothing of ours is owed, failing or waiting to
            # be sent: the calls that could not be sent are over (fifth
            # review MINOR 2: the repair stayed until the next command, hours
            # later).
            self.consecutive_command_failures = 0

    def _sample_statistics(self, view: ObserverView, events: list[BurnerEvent],
                           inputs: ControllerInputs, hot_water_on: bool,
                           outdoor: float | None) -> None:
        self.boiler_status = self.observer.status(
            view.ts, bool(inputs.zones_calling) or hot_water_on)
        self.stats.on_sample(view, events, inputs.zones_calling, hot_water_on, outdoor)
        self._log_lines(self.stats.take_lines())

    def _optional(self, part: str, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a part the controller does not need (the statistics, the
        sensors' writes): a failure is logged once per distinct error with its
        traceback, shown on the problem sensor and as a repair, and never
        reaches the controller.  Returns None when it failed."""
        try:
            result = fn(*args)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - reporting must never stop control
            self._error_once(part, err)
            return None
        self._part_ok(part)
        return result

    async def _async_apply(self, decision: Decision) -> None:
        """Log what the controller said, book a finished run and send the
        command, answering each until none is left.

        The state is saved (awaited) before a command goes out, after its
        answer, and when a run ends or the vacation's armed state or end
        changes, so a restart at any moment finds the run as it was: with the
        switch-on not yet answered it is sent again, with the stop not yet
        taken the ``auto`` is sent again."""
        armed = self.controller.vacation_armed
        if armed != self._armed_saved:
            # An absence seen during a vacation arms its return: kept at once,
            # so a restart does not forget it.
            self._armed_saved = armed
            await self._async_save_state()
        for _ in range(MAX_COMMANDS_PER_STEP):
            self._log_lines(decision.lines)
            if decision.finished is not None:
                self._optional("statistics (run summary)", self.stats.on_run_summary, decision.finished)
                self._schedule_save()
                await self._async_save_state()
            if self.vacation and self.controller.vacation_over:
                self.vacation = False
                await self._async_save_state()
            command = decision.command
            if command is None:
                return
            await self._async_save_state()
            outcome, error = await self._async_send(command)
            decision = self.controller.command_result(command.action, outcome, time.time(), error)
            await self._async_save_state()
        self._log_lines(decision.lines)

    async def _async_send(self, command: Command) -> tuple[str, str | None]:
        """One Tado call, in its turn at the bridge.  Never raises.  Returns
        the outcome and an error text:

        - ``not_sent``: the water heater entity is missing, unavailable or
          unknown, so nothing went out (Home Assistant's entity services skip
          such an entity without an error: a call would "succeed" and do
          nothing).  The only certain failure.
        - ``unknown``: the call was sent and timed out (``HW_COMMAND_TIMEOUT_S``)
          or raised.  Home Assistant's Tado services set the overlay and then
          await a full Tado refresh, so such a call has often landed; the
          zone's state decides (the controller).
        - ``ok``.

        The turn is the rooms' pacer's (``COMMAND_PACER``, one for the whole
        bridge): a command waits behind the ones the rooms booked before it,
        ``TRV_COMMAND_SPACING_S`` (5 s) each.  The worst case is every room
        commanding in the same second: 5 s for each of four rooms and the
        extra zone's (25 s), then the call's own 60 s, inside the
        controller's ``RESULT_TIMEOUT_S`` (120 s).  The wait holds the
        drain's lock, which is right: the step after it would decide on a
        command not yet sent.  Pipe reports that come meanwhile are fed to
        the observer at once and their steps queue (``_enqueue``), to run in
        order when the command is answered; the watchdog checks the repairs
        without the lock."""
        heater = self.entry.options.get(CONF_HW_WATER_HEATER, "")
        if command.action == ACTION_TIMER_ON:
            domain, service = "tado", "set_water_heater_timer"
            data: dict[str, Any] = {"entity_id": heater,
                                    "time_period": timer_period(command.timer_s or 0)}
            temperature = self._tado_temperature()
            if temperature is not None:
                data["temperature"] = temperature
        else:
            domain, service = "water_heater", "set_operation_mode"
            data = {"entity_id": heater, "operation_mode": ACTION_AUTO}
        gone = self._heater_unavailable()
        if gone is not None:
            self.consecutive_command_failures += 1
            self._command_error_once(f"{domain}.{service}", gone, None)
            return OUTCOME_NOT_SENT, gone
        delay = COMMAND_PACER.reserve(time.monotonic())
        if delay > 0:
            await asyncio.sleep(delay)
        sent_ts = time.time()
        try:
            async with asyncio.timeout(HW_COMMAND_TIMEOUT_S):
                await self.hass.services.async_call(domain, service, data, blocking=True)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - any failure is reported, never raised
            text = (f"no answer within {HW_COMMAND_TIMEOUT_S:.0f} s"
                    if isinstance(err, TimeoutError) else (str(err) or type(err).__name__))
            # Sent: it may have landed.  Not a failure of the commands (the
            # repair is for calls that do not go out, and for a zone that
            # never shows what was sent): the zone is asked and read.
            self.consecutive_command_failures = 0
            self._command_error_once(f"{domain}.{service}", text, err, unknown=True)
            self._note_command(sent_ts)
            self._refresh_after_command(heater)
            self._optional("water heater state", self._sync_water_heater, time.time())
            return OUTCOME_UNKNOWN, text
        self._note_command(sent_ts)
        self._refresh_after_command(heater)
        self.consecutive_command_failures = 0
        self._last_error = None
        self._optional("water heater state", self._sync_water_heater, time.time())
        return OUTCOME_OK, None

    def _note_command(self, sent_ts: float) -> None:
        """Tell the statistics a switch-on or hand-back went out at
        ``sent_ts`` and may have landed (``ok`` or ``unknown``; a command
        not sent changes nothing on the zone and is not told): the pipes
        moving after it say nothing of how a burn already out had ended
        (``boiler.booked_ending``).  Commands go out under the manager's
        lock (a drain, a user's action, the watchdog unless the step loop
        hangs), and the statistics take a step's events under it too, so
        every ending booked after the command's step sees it; the booking
        itself compares the times.  The observer and the controller are not
        told: control reads the pipes alone."""
        self._optional("statistics (command)", self.stats.note_command, sent_ts)

    def _refresh_after_command(self, heater: str) -> None:
        """Ask Home Assistant to refresh the zone ``COMMAND_REFRESH_DELAY_S``
        after a command (the Tado integration's own refresh after a command
        runs before the valve's answer exists, and the next poll is minutes
        away), so the controller's check ``verify_s`` later reads a fresh
        state.  Commands within the delay share one refresh.  Not blocking; a
        failure to ask is logged once per distinct error by the refresher;
        nothing while Home Assistant stops; cancelled on unload.  Never
        raises."""
        try:
            self._refresher.request(self.hass, heater, time.time())
        except Exception as err:  # noqa: BLE001 - a refresh is only a courtesy
            self._error_once("refresh after command", err)
        else:
            self._part_ok("refresh after command")

    def _heater_unavailable(self) -> str | None:
        """Why a command cannot reach the Tado water heater (None when it
        can): its entity has no state, or is unavailable or unknown."""
        heater = self.entry.options.get(CONF_HW_WATER_HEATER, "")
        state = getattr(self.hass.states.get(heater), "state", None)
        if state is None:
            return f"{heater} does not exist (is the Tado integration loaded?)"
        if state in ("unavailable", "unknown"):
            return f"{heater} is {state}"
        return None

    def _command_error_once(self, what: str, text: str, err: Exception | None, *,
                            unknown: bool = False) -> None:
        heater = self.entry.options.get(CONF_HW_WATER_HEATER, "")
        if unknown:
            message = (f"{what} to {heater}: {text}; it was sent and may have landed, the "
                       "zone's state decides")
        else:
            message = f"{what} to {heater} was not sent: {text}"
        if message == self._last_error:
            _LOGGER.debug("%s", message)
        elif err is None or isinstance(err, (TimeoutError, HomeAssistantError)):
            _LOGGER.warning("%s", message)
        else:
            _LOGGER.error("%s", message, exc_info=err)
        self._last_error = message

    def _error_once(self, what: str, err: Exception | None, *, text: str | None = None) -> None:
        """A failure of ours (never the user's): once per distinct error, with
        its traceback in the log and a line in the activity log.  The next
        success of the part (``_part_ok``) forgets it, so a new failure is
        logged again.  ``text``: a failure that has no exception."""
        if text is None:
            text = f"{what}: {type(err).__name__ if err else 'failed'}: {err}" if err else what
        else:
            text = f"{what}: {text}"
        known = self._step_error if what == "step" else self._part_errors.get(what)
        if what in FAILING_PARTS or what.startswith("statistics"):
            self._failing[what] = text
        if text != known:
            if what == "step":
                self._step_error = text
            else:
                self._part_errors[what] = text
            if err is not None:
                _LOGGER.exception("The hot water manager failed (%s)", text)
            else:
                _LOGGER.warning("The hot water manager: %s", text)
            detail = f"{type(err).__name__}: {err}" if err else (text if text != what
                                                                   else "an unexpected error")
            self._activity_event(logging.ERROR, f"Hot water {what} failed ({detail}): "
                                 "the controller carries on, see the Home Assistant log")

    def _part_ok(self, what: str) -> None:
        """A part that failed works again: its failure is forgotten, so the
        next one is logged again."""
        if what == "step":
            self._step_error = None
        else:
            self._part_errors.pop(what, None)
        if self._failing.pop(what, None) is not None:
            self._log.info("Hot water %s works again", what)

    # ------------------------------------------------------------------
    # Timers
    # ------------------------------------------------------------------

    async def _async_tick(self, _now: Any = None) -> None:
        """Every 60 s: the observer's clock, a step, the rooms found again,
        the repairs and now and then a save."""
        try:
            now = time.time()
            self._optional("rooms", self._sync_rooms)
            self._optional("water heater state", self._sync_water_heater, now)
            events = self.observer.tick(now)
            self._enqueue(now, events)
            await self._async_drain()
            self._ticks += 1
            if self._ticks % SAVE_EVERY_TICKS == 0:
                self._schedule_save()
                self._schedule_state_save()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the next tick runs
            self._error_once("tick", err)
        else:
            self._part_ok("tick")

    async def _async_watchdog(self, _now: Any = None) -> None:
        """Its own timer, whatever the step loop does.  It checks the repairs
        (a failing or silent step, twelve hours without a reheat: nothing
        here waits for a step) and hands back a run that has had no step for
        ten minutes.

        The hand-back runs under the manager's lock, so it never interleaves
        with a drain (a command in flight); but the lock is waited for at most
        ``WATCHDOG_LOCK_TIMEOUT_S``: a drain that hangs with the lock held
        must not disable the watchdog, so then it acts anyway (logged once)."""
        self._check_repairs(time.time())
        try:
            locked = await self._async_take_lock()
            try:
                decision = self.controller.watchdog(time.time(), self.monotonic())
                if decision.command is not None or decision.lines:
                    await self._async_apply(decision)
                    self._notify()
            finally:
                if locked:
                    self._lock.release()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the next check runs
            self._error_once("watchdog", err)
        else:
            self._part_ok("watchdog")
        warnings = tuple(self.controller_warnings())
        if warnings != self._shown_warnings:
            self._shown_warnings = warnings
            self._notify()

    async def _async_take_lock(self) -> bool:
        """The lock, or False after ``WATCHDOG_LOCK_TIMEOUT_S`` (then logged
        once: a drain has held it that long)."""
        try:
            async with asyncio.timeout(WATCHDOG_LOCK_TIMEOUT_S):
                await self._lock.acquire()
        except TimeoutError:
            self._error_once("watchdog lock", None, text=(
                f"the step loop has held the lock for {WATCHDOG_LOCK_TIMEOUT_S:.0f} s: "
                "the watchdog acts without it"))
            return False
        self._part_ok("watchdog lock")
        return True

    # ------------------------------------------------------------------
    # The user's actions
    # ------------------------------------------------------------------

    async def async_set_mode(self, mode: str) -> None:
        """The water heater's operation mode: ``auto`` (Roomstat runs hot
        water) or ``off`` (handed back to Tado once, then left alone)."""
        if mode not in (MODE_AUTO, MODE_OFF) or mode == self.mode:
            return
        self.mode = mode
        self._log.info("Hot water %s", "switched off" if mode == MODE_OFF else "switched on (auto)")
        await self._async_save_state()          # at once: a crash must not revert it
        self._enqueue(time.time(), [])
        await self._async_drain()

    async def async_set_vacation(self, on: bool) -> None:
        """The water heater's away mode: a vacation."""
        if on == self.vacation:
            return
        self.vacation = on
        self._log.info("Vacation %s", "started" if on else "ended by hand")
        await self._async_save_state()
        self._enqueue(time.time(), [])
        await self._async_drain()
        await self._async_save_state()          # the step may have armed or cleared it

    async def async_request_run(self, full_cycle: bool) -> tuple[bool, str]:
        """A run now (the buttons and the service): (started, why not)."""
        async with self._lock:
            now = time.time()
            kind = RunKind.FULL_CYCLE if full_cycle else RunKind.MANUAL
            self._optional("water heater state", self._sync_water_heater, now)
            decision = self.controller.request(kind, now, full_cycle=full_cycle,
                                               tado_heat_shown=self.tado_heat_shown,
                                               tado_held_off=self.tado_held_off)
            started = decision.command is not None
            reason = "not started"
            for line in decision.lines:
                if "not started" in line:
                    reason = line.split("not started:", 1)[-1].strip()
            await self._async_apply(decision)
            self._notify()
        return started, ("started" if started else reason)

    async def async_stop_run(self) -> tuple[bool, str]:
        """Stop the run of Roomstat's that is on (the Stop button and the
        ``roomstat.hot_water_stop`` service): (stopped, why not).  Under the
        lock, so it never interleaves with a step or a command in flight; the
        hand-back goes out at once (``_async_apply``), with the outcome and
        verify rules of any stop."""
        async with self._lock:
            now = time.time()
            self._optional("water heater state", self._sync_water_heater, now)
            decision = self.controller.stop_by_hand(now, tado_held_off=self.tado_held_off)
            refused = decision.refused
            await self._async_apply(decision)
            self._notify()
        return (refused is None), ("stopped" if refused is None else refused)

    async def async_add_gas_reading(self, m3: float, ts: float | None,
                                    force: bool) -> tuple[bool, str]:
        """A meter reading from the service: (recorded, why not)."""
        when = time.time() if ts is None else ts
        ok, line = self.stats.add_meter_reading(when, m3, force=force)
        self._log_lines(self.stats.take_lines())
        if ok:
            self.meter_rejected = None
            self._schedule_save()
            self._notify()
            return True, "recorded"
        reason = line.removeprefix("Gas meter reading rejected: ")
        self._log.warning("%s", line)
        return False, reason

    # ------------------------------------------------------------------
    # Statistics, repairs
    # ------------------------------------------------------------------

    def _schedule_save(self) -> None:
        """Save the statistics soon (one save at a time)."""
        if self._store is None or self._save_pending:
            return
        self._save_pending = True

        def data() -> dict:
            self._save_pending = False
            return self.stats.to_store()

        self._store.async_delay_save(data, SAVE_DELAY_S)

    @property
    def statistics_failing(self) -> bool:
        """Any part of the boiler statistics raised its last time."""
        return any(part.startswith("statistics") for part in self._failing)

    def overlay_sensor_problem(self, now: float) -> str | None:
        """What is wrong with the zone's overlay sensor, once it has been so
        for ``ENTITY_MISSING_REPORT_S`` (the Tado integration may load after
        Roomstat): ``missing``, ``unavailable`` or ``says nothing about the
        end``; None when it works."""
        if self.overlay_problem is not None and self._overlay_problem_since is not None \
                and now - self._overlay_problem_since >= ENTITY_MISSING_REPORT_S:
            return self.overlay_problem
        if self.overlay_end_unknown:
            return "says nothing about the end"
        return None

    def controller_warnings(self, now: float | None = None) -> list[str]:
        """The controller's warnings at the wall clock, with whether the last
        step raised: the checks for a failing controller do not depend on the
        step that is failing."""
        return self.controller.warnings_at(
            time.time() if now is None else now, step_failing="step" in self._failing,
            mono=self.monotonic())

    def problem_reason(self) -> str | None:
        """Why the problem binary sensor is on (None when it is off)."""
        found = [w for w in self.controller_warnings() if w != "full_cycle_overdue"]
        if self.consecutive_command_failures >= 3 and "runs_failing" not in found:
            found.append("commands_failing")
        if self.statistics_failing:
            found.append("statistics_failing")
        if self.overlay_sensor_problem(time.time()) is not None:
            found.append("overlay_sensor")
        return ", ".join(found) if found else None

    def _check_repairs(self, now: float) -> None:
        """Raise or clear the repairs (repairs.py)."""
        try:
            if self._watch is None:
                from .climate_controllers import MissingEntityWatch

                self._watch = MissingEntityWatch(ENTITY_MISSING_REPORT_S)
            async_check_hot_water_entities(self.hass, self.entry, self._watch, now)
            async_update_hot_water_issues(
                self.hass, self.entry, self.controller_warnings(now),
                commands_failing=self.consecutive_command_failures >= 3,
                meter_rejected=self.meter_rejected,
                statistics_failing=self.statistics_failing,
                overlay_sensor=self.overlay_sensor_problem(now))
            self._notify_no_reheat()
        except Exception as err:  # noqa: BLE001 - repairs are never worth a failed tick
            self._error_once("repairs", err)
        else:
            self._part_ok("repairs")

    def _notify_no_reheat(self) -> None:
        """No reheat for 12 hours: one persistent notification besides the
        repair, dismissed when a reheat comes."""
        wanted = "no_reheat" in self.controller_warnings()
        if wanted and not self._no_reheat_notified:
            persistent_notification.async_create(
                self.hass,
                "Hot water has not been reheated for 12 hours. Check the Tado hot water "
                "zone, the boiler pipe sensors and Roomstat's hot water activity log.",
                title="Roomstat hot water", notification_id=NOTIFICATION_ID)
            self._no_reheat_notified = True
        elif not wanted and self._no_reheat_notified:
            persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)
            self._no_reheat_notified = False


async def async_setup_hot_water(hass: HomeAssistant, entry: ConfigEntry, platforms: list) -> bool:
    """Set up the hot water entry: the manager (with its saved statistics),
    its entities, and a reload when the options change.

    The manager is the entry's: it starts here, after its entities have been
    added, whether or not the water heater entity is enabled (that entity is
    only a view of it)."""
    manager = HotWaterManager(hass, entry)
    await manager.async_load_store()
    hass.data[HW_DATA_KEY] = manager
    await hass.config_entries.async_forward_entry_setups(entry, platforms)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await manager.async_start()
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Any change of the hot water options reloads it."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_hot_water_data(hass: HomeAssistant) -> None:
    """The hot water entry is deleted (not only unloaded): remove what it
    saved, the state, the statistics (with the gas meter readings) and the
    copies of newer saves, so adding it again starts fresh.  Each removal is
    contained: one that fails is logged and the others still run."""
    for key in store_keys():
        try:
            await Store(hass, 1, key).async_remove()
        except Exception as err:  # noqa: BLE001 - a Store that cannot be removed is no reason to keep the entry
            _LOGGER.warning("The saved data %s could not be removed: %s", key, err)


async def async_unload_hot_water(hass: HomeAssistant, entry: ConfigEntry, platforms: list) -> bool:
    """Unload the hot water entry."""
    manager = hass.data.get(HW_DATA_KEY)
    if manager is not None:
        await manager.async_stop()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unload_ok:
        hass.data.pop(HW_DATA_KEY, None)
        if entry.disabled_by is not None:
            async_clear_hot_water_issues(hass, entry.entry_id)
    return unload_ok
