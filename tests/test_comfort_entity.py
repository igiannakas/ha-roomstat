"""The comfort state through the real climate entity (2.28.1).

The owner, 6 Dec 2026 08:15 (the master bedroom's Night 20.5 -> Day 18.5 at
08:00 with the room at 20.9, counted "too warm" by the Heating insights
dashboard from that minute): "Don't count as too warm if we are above the
schedule temp due to a schedule change?  Same for an overrun following a
boost?"  Under test, on the entity and its Comfort sensor:
- the 6 Dec case, a Boost ending, an overshoot after a heat-up, a schedule
  step up the hold runs, a sag after arriving, the fast-fall rule's held
  reading, a bridged and a lost room sensor;
- not heating: a window (open, its delay, its close delay; not while a
  change by hand overrides it), Off, summer mode, Frost protection, and
  heating resumed after each;
- away mode and coming home, preheat in mode on, a preset temperature
  changed in place;
- a reload or restart keeps the memory; a save from before has none;
- the sensor: an enum with the six states, no attributes, written only when
  its state changes, a handful of changes over a simulated day;
- a failure in the rule leaves the room regulating, logged once, the sensor
  unavailable until a cycle evaluates again.
"""
from __future__ import annotations

import logging

import pytest

import tests.test_preheat_entity as pe
from tests.ha_harness import (
    PRESENCE,
    SCHEDULE,
    SUMMER,
    TRV,
    WINDOW,
    _active_timers,
    _climate,
    _event,
    _Extra,
    _make_entity,
    _restart_from,
    _run,
    _sensor,
    _start,
    drain_tasks,
    e2e,
    reset_timers,
)
from tests.tado_plant import Clock, TadoPlant, room_entity, run_room

pytestmark = e2e

MIN = 60.0
DAY_C, NIGHT_C = 18.5, 20.5   # the master bedroom's, 6 Dec 2026


@pytest.fixture(autouse=True)
def _reset():
    reset_timers()
    yield
    reset_timers()


class _Sensor(_sensor.RoomstatComfortSensor if _sensor else object):
    """The Comfort sensor, recording what each write shows."""

    def async_write_ha_state(self):
        self.shown.append((self.native_value, self.available))


def _attach(ent):
    ent.coordinator.climate_entity = ent
    sensor = _Sensor(ent.coordinator, ent._config_entry)
    sensor.shown = []
    sensor.hass = ent.hass
    ent.coordinator.comfort_entity = sensor
    return sensor


def _feed(ent, room, *, internal=None):
    ent.coordinator.data = {
        "room_temp": room, "room_temp_ts": None,
        "tado_internal_temp": (round(room - 3.0, 1) if room is not None else 17.0)
        if internal is None else internal,
        "tado_setpoint": None, "tado_min_temp": 5.0, "tado_max_temp": 25.0,
        "tado_off": True, "tado_cloud": False, "tado_scheduled": False,
        "tado_heating": False,
        "fallback_internal_temp": None, "fallback_setpoint": None,
    }


def _cycle(ent):
    _run(ent._async_regulation_cycle("timer"))
    drain_tasks(ent)


class Room:
    """The entity, its Comfort sensor and a clock, a cycle a minute."""

    def __init__(self, monkeypatch, options=None, *, schedule=None, presence=False,
                 summer=False, room=20.5):
        self.clock = Clock(monkeypatch)
        opts = {"heat_timer_s": 0, "window_delay_s": 30, "window_close_delay_s": 0,
                "presence_away_delay_s": 60, "presence_home_delay_s": 30,
                "away_target": 16.0, "sensor_grace_s": 300, **(options or {})}
        self.ent = _make_entity(opts, window=True, presence=presence, summer=summer,
                                schedule=schedule is not None)
        self.ent.hass.keep_tasks = True
        hass = self.ent.hass
        if schedule is not None:
            hass.set(SCHEDULE, schedule)
        hass.set(WINDOW, "off")
        hass.set(PRESENCE, "on")
        hass.set(SUMMER, "off")
        hass.set(TRV, "heat", {"temperature": 20.0})
        self.sensor = _attach(self.ent)
        _feed(self.ent, room)
        _run(_start(self.ent))
        drain_tasks(self.ent)

    @property
    def state(self):
        return self.ent.comfort_state

    def minute(self, room, n=1):
        for _ in range(n):
            self.clock.tick(MIN)
            _feed(self.ent, room)
            _cycle(self.ent)
        return self.state

    def ramp(self, start, end, minutes):
        """The room moving steadily from *start* to *end*; the states seen."""
        seen = []
        for i in range(1, minutes + 1):
            seen.append(self.minute(round(start + (end - start) * i / minutes, 2)))
        return seen

    def schedule(self, preset):
        self.ent.hass.set(SCHEDULE, preset)
        self.ent._async_schedule_changed(_event(preset))
        drain_tasks(self.ent)

    def preset(self, preset):
        _run(self.ent.async_set_preset_mode(preset))
        drain_tasks(self.ent)

    def window(self, state):
        self.ent.hass.set(WINDOW, state)
        self.ent._async_window_changed(_event(state))
        drain_tasks(self.ent)

    def fire(self, name):
        (entry,) = [t for t in _active_timers()
                    if getattr(t["callback"], "__name__", "") == name]
        entry["cancelled"] = True
        _run(entry["callback"](None))
        drain_tasks(self.ent)

    def changes(self):
        """The sensor's states in order, repeats dropped (the recorder's rows;
        "unknown" before the first cycle left out)."""
        out = []
        for value, available in self.sensor.shown:
            if value is None and available:
                continue
            shown = value if available else "unavailable"
            if not out or out[-1] != shown:
                out.append(shown)
        return out


def _heat_sent(ent):
    return [d["temperature"] for dom, svc, d in ent.hass.service_calls
            if dom == "climate" and svc == "set_temperature" and d["temperature"] > 5.05]


# ===========================================================================
# The owner's cases
# ===========================================================================

@e2e
class TestTheScheduleLowersTheTarget:
    def _bedroom(self, monkeypatch, room):
        r = Room(monkeypatch, {"comfort_target": DAY_C, "eco_target": NIGHT_C},
                 schedule="eco", room=room)
        return r

    def test_the_6_dec_case(self, monkeypatch):
        """Night 20.5, the room on it overnight, then 20.9 before 08:00: 0.4
        over the target it had reached, so too warm (truly, against Night).
        At 08:00 Day 18.5: cooling down, on target once it comes down, too
        warm only if it then rises over again."""
        r = self._bedroom(monkeypatch, 20.5)
        assert r.minute(20.5, 5) == "on_target"
        r.ramp(20.5, 20.9, 20)
        assert r.state == "too_warm"
        r.schedule("comfort")
        assert r.ent._effective_setpoint() == DAY_C
        assert r.state == "cooling_down"
        assert r.minute(20.9) == "cooling_down"
        assert set(r.ramp(20.9, 18.8, 120)) == {"cooling_down"}
        assert r.minute(18.75) == "on_target"
        assert r.minute(18.85) == "too_warm"
        assert r.changes() == ["on_target", "too_warm", "cooling_down", "on_target",
                               "too_warm"]

    def test_the_step_from_on_target(self, monkeypatch):
        """The same step with the room on Night (20.7) at 08:00."""
        r = self._bedroom(monkeypatch, 20.7)
        assert r.minute(20.7, 5) == "on_target"
        r.schedule("comfort")
        assert r.ent._effective_setpoint() == DAY_C
        assert r.state == "cooling_down"
        assert r.minute(20.9) == "cooling_down"
        assert set(r.ramp(20.9, 18.8, 120)) == {"cooling_down"}
        assert r.minute(18.75) == "on_target"
        assert r.minute(18.8, 10) == "on_target"
        assert r.minute(18.85) == "too_warm"
        assert r.changes() == ["on_target", "cooling_down", "on_target", "too_warm"]

    def test_a_schedule_step_down_smaller_than_the_band_changes_nothing(
            self, monkeypatch):
        r = Room(monkeypatch, {"comfort_target": 20.3, "eco_target": 20.5},
                 schedule="eco", room=20.5)
        r.minute(20.5, 3)
        assert r.minute(20.9, 2) == "too_warm"
        r.schedule("comfort")                      # 20.5 -> 20.3
        assert r.ent._effective_setpoint() == 20.3
        assert r.state == "too_warm"


@e2e
class TestABoostEnding:
    def test_the_overrun_after_a_boost_is_cooling_down(self, monkeypatch):
        r = Room(monkeypatch, {"boost_target": 22.0, "boost_duration": 15})
        assert r.minute(20.5, 3) == "on_target"
        r.preset("boost")
        assert r.ent._effective_setpoint() == 22.0
        r.minute(20.5)
        assert r.state == "warming_up"           # until it arrives or the Boost ends
        assert set(r.ramp(20.5, 21.6, 14)) == {"warming_up"}
        r.fire("_async_boost_expired")
        assert r.ent.preset_mode == "comfort"
        assert r.minute(21.6) == "cooling_down"
        assert set(r.ramp(21.6, 20.8, 40)) == {"cooling_down"}
        assert r.minute(20.75) == "on_target"
        assert r.changes() == ["on_target", "warming_up", "cooling_down", "on_target"]

    def test_a_boost_that_arrives_then_ends(self, monkeypatch):
        r = Room(monkeypatch, {"boost_target": 21.0, "boost_duration": 30})
        r.minute(20.5, 3)
        r.preset("boost")
        r.minute(20.5)
        assert r.minute(20.8) == "on_target"     # 0.2 under the Boost's 21.0
        assert r.minute(21.0) == "on_target"
        r.fire("_async_boost_expired")
        assert r.state == "cooling_down"          # 0.5 over Comfort: not too warm
        assert r.minute(21.0) == "cooling_down"

    def test_a_boost_ending_with_the_room_in_comforts_band_is_on_target(
            self, monkeypatch):
        r = Room(monkeypatch, {"boost_target": 21.0, "boost_duration": 30})
        r.minute(20.5, 3)
        r.preset("boost")
        r.minute(20.8)
        r.fire("_async_boost_expired")
        assert r.state == "on_target"            # 20.8: within Comfort's 0.3
        assert r.minute(21.0) == "too_warm"      # it had arrived


@e2e
class TestHeatUps:
    def test_an_overshoot_after_a_comfort_heat_up(self, monkeypatch):
        r = Room(monkeypatch, schedule="eco", room=18.5)
        assert r.minute(18.5, 3) == "on_target"
        r.schedule("comfort")
        assert r.minute(18.5) == "warming_up"
        assert r.ent._last_result.mode == "heat"
        assert set(r.ramp(18.5, 20.2, 60)) == {"warming_up"}
        assert r.minute(20.25) == "on_target"
        assert r.minute(20.7, 5) == "on_target"
        assert r.minute(20.85) == "too_warm"
        assert r.changes() == ["on_target", "warming_up", "on_target", "too_warm"]

    def test_a_schedule_step_up_the_hold_runs_is_warming_up(self, monkeypatch):
        """A 0.5 step: the hold runs it (no heat-up below 0.8), and until
        2.28.1 the dashboard counted it too cold."""
        r = Room(monkeypatch, {"eco_target": 20.0}, schedule="eco", room=20.0)
        assert r.minute(20.0, 3) == "on_target"
        r.schedule("comfort")
        assert r.minute(20.0) == "warming_up"
        assert r.ent._last_result.mode == "hold"
        assert set(r.ramp(20.0, 20.2, 30)) == {"warming_up"}
        assert r.minute(20.25) == "on_target"

    def test_a_sag_after_arriving_is_too_cold(self, monkeypatch):
        r = Room(monkeypatch)
        assert r.minute(20.5, 5) == "on_target"
        r.ramp(20.5, 20.15, 30)
        assert r.state == "too_cold"
        assert r.ramp(20.15, 20.25, 10)[-1] == "on_target"

    def test_the_fast_fall_rules_held_reading_is_what_counts(self, monkeypatch):
        r = Room(monkeypatch)
        assert r.minute(20.5, 5) == "on_target"
        # 0.6 down in a minute: a draught or a glitch, the previous reading
        # regulated on.
        assert r.minute(19.9) == "on_target"
        assert r.ent._last_result.room_held
        assert r.minute(20.5) == "on_target"     # a one-sample glitch: never counted
        r.minute(19.9)
        assert r.minute(19.9) == "too_cold"      # a fall that goes on


@e2e
class TestTheRoomSensor:
    def test_a_bridged_gap_keeps_the_state_and_a_lost_sensor_is_not_heating(
            self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.9) == "too_warm"
        assert r.minute(None, 6) == "too_warm"   # bridged on 20.9 for the grace
        assert r.minute(None) == "not_heating"   # lost: 360 s > 300
        assert r.ent._comfort_tracker.reason == "room sensor lost"
        assert r.minute(20.9) == "cooling_down"  # back: heating resumed

    def test_p9_a_sag_through_a_lost_sensor(self, monkeypatch):
        """Too cold, the sensor lost, back: too cold through the grace, not
        heating while lost, heating resumed after (warming up), and the
        warm-up's 3 h bound that."""
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.1) == "too_cold"
        assert [r.minute(None) for _ in range(6)] == ["too_cold"] * 6
        assert r.minute(None) == "not_heating"
        assert r.minute(20.1) == "warming_up"
        assert r.minute(20.1, 180) == "warming_up"   # 3 h to the minute
        assert r.minute(20.1) == "too_cold"

    def test_p1_a_restart_with_the_room_sensor_late_keeps_the_state(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 5)
        assert r.minute(20.1, 3) == "too_cold"
        r.clock.tick(30)
        _reloaded(r, monkeypatch)
        _feed(r.ent, None)                         # not reported yet
        assert r.state == "too_cold"               # taken back
        assert r.minute(None) == "too_cold"        # waiting: nothing judged
        assert r.ent._last_reason == "waiting_for_sensors"
        assert r.minute(None, 2) == "too_cold"
        assert r.minute(20.1, 3) == "too_cold"     # not warming up
        assert r.changes() == ["too_cold"]

    def test_a_cycle_without_a_valve_reading_still_judges_the_room(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        r.clock.tick(MIN)
        _feed(r.ent, 20.1)
        r.ent.coordinator.data["tado_internal_temp"] = None
        _cycle(r.ent)
        assert r.ent._last_reason == "waiting_for_sensors"
        assert r.state == "too_cold"


# ===========================================================================
# Not heating, and heating resumed
# ===========================================================================

@e2e
class TestAWindow:
    def test_open_its_delay_frost_and_back(self, monkeypatch):
        r = Room(monkeypatch, {"window_close_delay_s": 120})
        r.minute(20.5, 3)
        r.window("on")
        assert r.ent._window_ctrl.open_delay_active
        assert r.minute(20.3) == "not_heating"
        r.fire("_async_window_action")
        assert r.ent.preset_mode == "frost_protection"
        assert r.minute(18.4, 5) == "not_heating"
        assert r.ent._comfort_tracker.reason == "window"
        r.window("off")
        assert r.ent._window_ctrl.close_delay_active
        assert r.minute(18.4) == "not_heating"
        # The close delay, then the re-warm wait: until the cycle that ends
        # it (that cycle's own state is still the window's).
        for _ in range(40):
            state = r.minute(18.4)
            if not r.ent._window_ctrl.close_delay_active:
                break
            assert state == "not_heating"
        assert r.ent.preset_mode == "comfort"
        # Heating resumed under the band: warming up, not too cold.
        assert r.minute(18.4) == "warming_up"
        assert r.changes() == ["on_target", "not_heating", "warming_up"]

    def test_overridden_by_hand_is_regulated_and_counted(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        r.window("on")
        r.fire("_async_window_action")
        assert r.minute(19.0) == "not_heating"
        r.preset("comfort")
        assert r.ent._window_ctrl.overridden
        assert r.minute(19.0) == "warming_up"
        assert r.minute(20.3) == "on_target"
        assert r.minute(20.1) == "too_cold"      # the window still open: counted


@e2e
class TestOffSummerFrost:
    def test_off_and_back_over(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.9) == "too_warm"
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        drain_tasks(r.ent)
        assert r.state == "not_heating"
        assert r.minute(21.0) == "not_heating"
        assert r.ent._comfort_tracker.reason == "switched off"
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.HEAT))
        drain_tasks(r.ent)
        assert r.minute(21.0) == "cooling_down"  # nobody heated it there

    def test_off_and_back_under(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        drain_tasks(r.ent)
        r.minute(18.0, 10)
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.HEAT))
        drain_tasks(r.ent)
        # The first cycle back: the regulator still holds 20.5 from before
        # the Off (18.0 fell 2.5 since), so the comfort state judges nothing
        # (on that stale reading it would read on target, then too cold).
        assert r.ent._last_result.room_held
        assert r.state == "not_heating"
        assert r.minute(18.0) == "warming_up"

    def test_summer_mode(self, monkeypatch):
        r = Room(monkeypatch, summer=True)
        r.minute(20.5, 3)
        r.ent.hass.set(SUMMER, "on")
        r.ent._async_summer_changed(_event("on"))
        drain_tasks(r.ent)
        assert r.minute(23.0) == "not_heating"
        assert r.ent._comfort_tracker.reason == "summer mode"
        r.ent.hass.set(SUMMER, "off")
        r.ent._async_summer_changed(_event("off"))
        drain_tasks(r.ent)
        assert r.minute(23.0) == "cooling_down"

    def test_frost_protection_is_not_heating(self, monkeypatch):
        r = Room(monkeypatch, {"frost_protection_target": 7.0})
        r.minute(20.5, 3)
        r.preset("frost_protection")
        assert r.minute(20.0) == "not_heating"
        assert r.ent._comfort_tracker.reason == "frost-level target"
        r.preset("comfort")
        assert r.minute(19.0) == "warming_up"

    def test_a_low_night_is_heating(self, monkeypatch):
        """Above the frost level (7.0) a setback is a target like any other."""
        r = Room(monkeypatch, {"eco_target": 7.5})
        r.minute(20.5, 3)
        r.preset("eco")
        assert r.minute(20.0) == "cooling_down"


@e2e
class TestAwayAndPreheat:
    def test_away_mode_and_coming_home(self, monkeypatch):
        r = Room(monkeypatch, presence=True)
        r.minute(20.5, 3)
        r.ent.hass.set(PRESENCE, "off")
        r.ent._async_presence_changed(_event("off"))
        r.fire("_async_presence_away_action")
        assert r.ent.preset_mode == "away"
        assert r.minute(20.4) == "cooling_down"   # Away 16.0
        assert set(r.ramp(20.4, 16.3, 60)) == {"cooling_down"}
        assert r.minute(16.25) == "on_target"
        r.ent.hass.set(PRESENCE, "on")
        r.ent._async_presence_changed(_event("on"))
        r.fire("_async_presence_home_action")
        assert r.ent.preset_mode == "comfort"
        assert r.minute(16.25) == "warming_up"

    def test_preheat_on(self, monkeypatch):
        clock = pe._Clock(monkeypatch)
        ent = pe._entity(mode="on")
        sensor = _attach(ent)
        pe._set(ent, pe.CLOSE, "off")
        pe._set(ent, pe.NEARBY, "off")
        pe._leave(ent)

        def minute(room):
            clock.tick(MIN)
            pe._feed(ent, room)
            pe._cycle(ent)
            return ent.comfort_state

        assert ent._effective_setpoint() == 16.0
        assert minute(20.4) == "cooling_down"
        for i in range(1, 42):
            minute(round(20.4 - 0.1 * i, 2))   # down to 16.3
        assert ent.comfort_state == "cooling_down"
        assert minute(16.25) == "on_target"
        # Someone close: preheat raises the target to what coming home
        # restores.
        pe._set(ent, pe.CLOSE, "on")
        drain_tasks(ent)
        assert ent._preheat_target_c() == 20.5
        assert minute(16.3) == "warming_up"
        for i in range(1, 40):
            assert minute(round(16.3 + 0.1 * i, 2)) == "warming_up"   # to 20.2
        assert minute(20.25) == "on_target"
        assert sensor.shown[-1] == ("on_target", True)


@e2e
class TestPresetTemperatureInPlace:
    def _set(self, ent, **options):
        old = dict(ent._config_entry.options)
        ent._config_entry.options = {**old, **options}
        changed = {k: (old.get(k), v) for k, v in options.items() if old.get(k) != v}
        _run(ent.async_preset_temperatures_changed(changed))
        drain_tasks(ent)

    def test_lowered_is_cooling_down(self, monkeypatch):
        r = Room(monkeypatch)
        assert r.minute(20.5, 3) == "on_target"
        self._set(r.ent, comfort_target=19.5)
        assert r.ent._effective_setpoint() == 19.5
        assert r.state == "cooling_down"          # the cycle it runs at once

    def test_raised_is_warming_up(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        self._set(r.ent, comfort_target=21.5)
        assert r.state == "warming_up"


# ===========================================================================
# A reload or restart
# ===========================================================================

def _reloaded(r, monkeypatch, *, drop_comfort=False):
    new = _make_entity(dict(r.ent._config_entry.options), window=True)
    new.hass.keep_tasks = True
    new.hass.set(WINDOW, "off")
    new.hass.set(TRV, "heat", {"temperature": 20.0})
    sensor = _attach(new)
    new.coordinator.data = dict(r.ent.coordinator.data)
    if drop_comfort:
        saved = r.ent.extra_restore_state_data.as_dict()
        saved.pop("comfort")
        new._stub_last_extra = _Extra(saved)
        _run(_start(new, extra=_Extra(saved)))
    else:
        _restart_from(r.ent, new)
    drain_tasks(new)
    r.ent, r.sensor = new, sensor
    return r


@e2e
class TestAReload:
    def test_cooling_down_carries_on(self, monkeypatch):
        r = Room(monkeypatch, {"comfort_target": DAY_C, "eco_target": NIGHT_C},
                 schedule="eco", room=20.7)
        r.minute(20.7, 3)
        r.schedule("comfort")
        assert r.minute(20.6) == "cooling_down"
        saved = r.ent.extra_restore_state_data.as_dict()["comfort"]
        assert saved["state"] == "cooling_down" and saved["pending_down"] is True
        r.clock.tick(30)
        _reloaded(r, monkeypatch)
        # Shown at once, before the first cycle.
        assert r.sensor.shown == [("cooling_down", True)]
        assert r.minute(20.5) == "cooling_down"

    def test_too_warm_stays_too_warm(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.9) == "too_warm"
        _reloaded(r, monkeypatch)
        assert r.minute(20.9) == "too_warm"

    def test_a_save_from_before_has_none(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.9) == "too_warm"
        _reloaded(r, monkeypatch, drop_comfort=True)
        assert r.ent.comfort_state is None
        assert r.minute(20.9) == "cooling_down"

    def test_a_save_older_than_an_hour_starts_afresh(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.9) == "too_warm"
        r.clock.tick(3601)
        _reloaded(r, monkeypatch)
        assert r.ent.comfort_state is None
        assert r.minute(20.9) == "cooling_down"


# ===========================================================================
# The sensor
# ===========================================================================

@e2e
class TestTheSensor:
    def test_an_enum_with_the_six_states_and_no_attributes(self, monkeypatch):
        r = Room(monkeypatch)
        s = _sensor.RoomstatComfortSensor(r.ent.coordinator, r.ent._config_entry)
        assert s._attr_options == ["on_target", "warming_up", "too_cold", "too_warm",
                                   "cooling_down", "not_heating"]
        assert s._attr_device_class == _sensor.SensorDeviceClass.ENUM
        assert s._attr_translation_key == "comfort"
        assert s._attr_unique_id == "entry_comfort"
        assert getattr(s, "extra_state_attributes", None) is None
        r.minute(20.5)
        assert (s.native_value, s.available) == ("on_target", True)

    def test_unavailable_without_its_room(self, monkeypatch):
        r = Room(monkeypatch)
        r.ent.coordinator.climate_entity = None
        assert not r.sensor.available and r.sensor.native_value is None

    def test_written_only_when_its_state_changes(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 30)
        r.minute(20.6, 30)
        assert r.sensor.shown == [(None, True), ("on_target", True)]

    def test_a_simulated_day_is_a_handful_of_changes(self, monkeypatch):
        """Night 18.5 to 06:00, Comfort 20.5 to 22:00, Night again; the
        Tado-like valve and room of tests/tado_plant.py."""
        clock = Clock(monkeypatch)
        ent = room_entity({"eco_target": 18.5, "heat_timer_s": 0})
        sensor = _attach(ent)
        plant = TadoPlant(ent, clock, room=18.6, fall_c_per_h=0.5)
        plant.feed()
        _run(_start(ent))
        _run(ent.async_set_preset_mode("eco"))
        run_room(ent, clock, plant, 6 * 60)
        _run(ent.async_set_preset_mode("comfort"))
        run_room(ent, clock, plant, 16 * 60)
        _run(ent.async_set_preset_mode("eco"))
        run_room(ent, clock, plant, 2 * 60)
        shown = []
        for value, _available in sensor.shown:
            if value is not None and (not shown or shown[-1] != value):
                shown.append(value)
        assert shown[:3] == ["on_target", "warming_up", "on_target"]
        assert "too_cold" not in shown
        assert shown[-1] == "cooling_down"
        assert len(shown) <= 8, shown
        # No write without a change (the first: unknown, before any cycle).
        assert sensor.shown[0] == (None, True)
        assert len(sensor.shown) == len(shown) + 1


# ===========================================================================
# A failure
# ===========================================================================

@e2e
class TestAFailure:
    def test_it_leaves_the_room_regulating(self, monkeypatch, caplog):
        r = Room(monkeypatch)
        r.minute(20.5, 3)

        def broken(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(r.ent._comfort_tracker, "update", broken)
        sent = len(_heat_sent(r.ent))
        with caplog.at_level(logging.ERROR):
            r.minute(19.0, 5)                    # cold: the heat-up goes out
        assert len(_heat_sent(r.ent)) > sent
        assert r.ent._last_result.mode == "heat"
        assert r.ent.comfort_state is None
        assert r.sensor.shown[-1] == (None, False)
        failed = [rec for rec in caplog.records if "comfort state failed" in rec.getMessage()]
        assert len(failed) == 1 and failed[0].exc_info is not None
        assert any("the comfort state failed" in e.text for e in r.ent._activity.entries())
        monkeypatch.undo()
        r.clock = Clock(monkeypatch, start=r.clock.now)
        # Evaluated again: available, afresh (heating resumed).
        assert r.minute(19.0) == "warming_up"
        assert r.sensor.shown[-1] == ("warming_up", True)

    def test_a_failing_input_is_caught_too(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        monkeypatch.setattr(r.ent, "_effective_setpoint", lambda: 1 / 0)
        r.clock.tick(MIN)
        _feed(r.ent, 20.5)
        # The cycle itself raises (it reads the setpoint too); the comfort
        # state must not add a second error on top.
        with pytest.raises(ZeroDivisionError):
            _run(r.ent._async_regulation_cycle("timer"))
        assert r.ent.comfort_state is None and not r.ent.comfort_state_available


@e2e
class TestDiagnostics:
    def test_the_state_and_its_memory(self, monkeypatch):
        r = Room(monkeypatch, {"comfort_target": DAY_C, "eco_target": NIGHT_C},
                 schedule="eco", room=20.7)
        r.minute(20.7, 3)
        r.schedule("comfort")
        d = r.ent.comfort_state_diagnostics()
        assert d["state"] == "cooling_down" and d["available"]
        assert d["memory"]["target_c"] == DAY_C and d["memory"]["pending_down"]
        assert d["not_heating_because"] is None
        assert (d["band_c"], d["hysteresis_c"]) == (0.3, 0.05)
        r.preset("frost_protection")
        r.minute(20.0)
        assert r.ent.comfort_state_diagnostics()["not_heating_because"] == "frost-level target"


# ===========================================================================
# The review's fixes: the warm-up's limit, small moves, the setpoint
# regulated on, away mode
# ===========================================================================

@e2e
class TestTheWarmUpLimitOnTheEntity:
    def test_p2_a_room_that_never_arrives(self, monkeypatch):
        r = Room(monkeypatch, room=19.5)
        r.minute(19.5, 2)
        r.preset("comfort")                        # 19.5 -> 20.5 (eco 18.5 before)
        seen = [r.minute(20.1) for _ in range(12 * 60)]
        assert seen[:179] == ["warming_up"] * 179
        assert set(seen[181:]) == {"too_cold"}
        assert r.changes()[-1] == "too_cold"

    def test_the_limit_across_a_reload(self, monkeypatch):
        r = Room(monkeypatch, {"eco_target": 19.0}, schedule="eco", room=19.0)
        r.minute(19.0, 3)
        r.schedule("comfort")
        assert r.minute(20.0, 150) == "warming_up"
        r.clock.tick(25 * MIN)                     # down 25 min, counted
        _reloaded(r, monkeypatch)
        assert r.state == "warming_up"
        assert r.minute(20.0, 3) == "warming_up"   # 150 + 25 + 3 = 178 min
        assert r.minute(20.0, 3) == "too_cold"

    def test_a_preset_nudge_does_not_rearm_a_sag(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        assert r.minute(20.1) == "too_cold"
        old = dict(r.ent._config_entry.options)
        r.ent._config_entry.options = {**old, "comfort_target": 20.6}
        _run(r.ent.async_preset_temperatures_changed({"comfort_target": (20.5, 20.6)}))
        drain_tasks(r.ent)
        assert r.ent._effective_setpoint() == 20.6
        assert r.minute(20.1) == "too_cold"


@e2e
class TestTheSetpointRegulatedOn:
    def test_p5_a_change_during_the_send_is_judged_at_the_next_cycle(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        ent = r.ent
        orig = ent._async_decide_and_send
        used = {}

        async def send(now, trv, target, **kw):
            used["setpoint"] = ent._effective_setpoint()
            ent._target_temp = 22.0                # a service call during the await
            return await orig(now, trv, target, **kw)

        monkeypatch.setattr(ent, "_async_decide_and_send", send)
        r.clock.tick(MIN)
        _feed(ent, 20.5)
        _run(ent._async_regulation_cycle("timer"))
        assert used["setpoint"] == 20.5
        assert ent._comfort_tracker.target_c == 20.5
        assert ent.comfort_state == "on_target"
        monkeypatch.setattr(ent, "_async_decide_and_send", orig)
        assert r.minute(20.5) == "warming_up"     # judged on 22.0 now
        assert ent._comfort_tracker.target_c == 22.0

    def test_paths_before_step_3_read_the_target_at_their_end(self, monkeypatch):
        r = Room(monkeypatch)
        r.minute(20.5, 3)
        r.ent.coordinator.last_update_success = False   # the no-data path
        r.ent._target_temp = 22.0
        assert r.minute(20.5) == "warming_up"
        assert r.ent._comfort_tracker.target_c == 22.0
        assert r.ent._comfort_inputs is None


@e2e
class TestAwayModeInCharge:
    """Over the band while away mode is in charge reads cooling down, never
    too warm (owner's decision, review n2); the cold side as ever."""

    def _sunny_away(self, r):
        r.minute(20.5, 3)
        r.ent.hass.set(PRESENCE, "off")
        r.ent._async_presence_changed(_event("off"))
        r.fire("_async_presence_away_action")
        assert r.ent._presence_ctrl.is_active
        assert set(r.ramp(20.5, 16.25, 60)) <= {"cooling_down", "on_target"}
        assert r.state == "on_target"              # arrived at Away
        return r.ramp(16.25, 17.5, 30)             # the sun on an empty house

    def test_preheat_off(self, monkeypatch):
        r = Room(monkeypatch, presence=True)
        assert set(self._sunny_away(r)) <= {"on_target", "cooling_down"}
        assert r.state == "cooling_down"
        assert r.ramp(17.5, 15.6, 40)[-1] == "too_cold"   # the cold side unchanged

    @pytest.mark.parametrize("mode", ["shadow", "on"])
    def test_preheat_shadow_and_on(self, monkeypatch, mode):
        clock = pe._Clock(monkeypatch)
        ent = pe._entity(mode=mode)
        _attach(ent)
        pe._set(ent, pe.CLOSE, "off")
        pe._set(ent, pe.NEARBY, "off")
        pe._leave(ent)
        assert ent._effective_setpoint() == 16.0

        def minute(room):
            clock.tick(MIN)
            pe._feed(ent, room)
            pe._cycle(ent)
            return ent.comfort_state

        for i in range(42):
            minute(round(20.4 - 0.1 * i, 2))       # down to 16.3
        assert minute(16.25) == "on_target"
        seen = [minute(round(16.3 + 0.05 * i, 2)) for i in range(25)]   # to 17.5
        assert set(seen) <= {"on_target", "cooling_down"}
        assert ent.comfort_state == "cooling_down"
        for i in range(1, 39):
            minute(round(17.5 - 0.05 * i, 2))       # down to 15.6
        assert ent.comfort_state == "too_cold"

    def test_a_change_by_hand_while_out_is_not_away_mode(self, monkeypatch):
        r = Room(monkeypatch, presence=True)
        self._sunny_away(r)
        r.preset("comfort")                        # by hand while out
        assert not r.ent._presence_ctrl.is_active
        assert r.ent._presence_ctrl.nobody_home
        assert r.minute(17.5) == "warming_up"
        r.ramp(17.5, 20.3, 30)
        assert r.state == "on_target"
        assert r.minute(20.9) == "too_warm"

    def test_coming_home_is_a_move_like_any_other(self, monkeypatch):
        r = Room(monkeypatch, presence=True)
        self._sunny_away(r)
        r.ent.hass.set(PRESENCE, "on")
        r.ent._async_presence_changed(_event("on"))
        r.fire("_async_presence_home_action")
        assert r.minute(17.5) == "warming_up"
