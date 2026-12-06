"""The comfort state's day through the real climate entity (2.28.2).

The owner, 6 Dec 2026 11:25: "Any chance we can incorporate these into the
custom module so I have a cleaner HA install?" (the Heating insights
dashboard's history_stats helpers: per room the hours today too cold, too
warm and warming up, and the "top-ups": the regulation mode entering hold).
Under test, on the entity and its four day sensors:
- the hours per state, the gap bound, local midnight (with and without a
  cycle at midnight, a restart across it);
- top-ups: a real one, several, none while not heating; the first
  regulated decision after a start or a reload: none while holding (the
  valve showing the hold, a command on its way), one for a release from a
  shut valve, none when the previous mode is not known (on its Tado
  schedule); a top-up counted once, whatever cycles follow;
- the day: midnight, a clock set back over midnight (a few seconds and an
  hour), a change of time zone;
- persistence: a reload the same day, a save of another day, a 2.28.1 save,
  malformed fields;
- the writes: at most every 5 min while counting, at once at the state's
  end, a top-up and the day's reset, a ceiling over a simulated day; the
  only attribute ``last_reset`` (state class ``total``), changing only with
  the day;
- a failure contained; the sensors' metadata; diagnostics.
"""
from __future__ import annotations

import datetime
import logging
from zoneinfo import ZoneInfo

import pytest

from tests.ha_harness import (
    TRV,
    WINDOW,
    _Extra,
    _make_entity,
    _run,
    _sensor,
    _start,
    drain_tasks,
    e2e,
    reset_timers,
    set_time_zone,
)
from tests.tado_plant import Clock, TadoPlant, room_entity, run_room
from tests.test_comfort_entity import Room, _attach, _climate, _cycle, _feed

pytestmark = e2e

MIN = 60.0
KEYS = ("too_cold", "too_warm", "warming_up", "top_ups")


@pytest.fixture(autouse=True)
def _reset():
    reset_timers()
    yield
    reset_timers()


class _DaySensor(_sensor.RoomstatComfortDaySensor if _sensor else object):
    """A day sensor recording what each write shows, with the time, and its
    attributes (``attrs``, one per row)."""

    def async_write_ha_state(self):
        import time
        self.rows.append((time.time(), self.native_value, self.available))
        self.attrs.append(self.state_attributes)


def attach_day(ent):
    sensors = {}
    for desc in _sensor.COMFORT_DAY_SENSORS:
        s = _DaySensor(ent.coordinator, ent._config_entry, desc)
        s.rows = []
        s.attrs = []
        s.hass = ent.hass
        sensors[desc.key] = s
    ent.coordinator.comfort_day_entities = sensors
    return sensors


class Day(Room):
    """A Room (tests/test_comfort_entity.py) with its day sensors.  The
    harness's valve reads off with no setpoint; ``valve`` overrides its
    coordinator data at every cycle (``tado_off``, ``tado_setpoint``,
    ``tado_scheduled``)."""

    def __init__(self, monkeypatch, *args, **kw):
        super().__init__(monkeypatch, *args, **kw)
        self.day = attach_day(self.ent)
        self.valve: dict = {}

    def minute(self, room, n=1):
        for _ in range(n):
            self.clock.tick(MIN)
            _feed(self.ent, room)
            self.ent.coordinator.data.update(self.valve)
            _cycle(self.ent)
        return self.state

    def reload(self, *, tick=30.0, saved=None):
        """A reload: a new entity started from the old one's save, the valve
        as ``valve`` says (at its start too)."""
        if saved is None:
            saved = self.ent.extra_restore_state_data.as_dict()
        self.clock.tick(tick)
        data = dict(self.ent.coordinator.data)
        data.update(self.valve)
        new = _make_entity(dict(self.ent._config_entry.options), window=True)
        new.hass.keep_tasks = True
        new.hass.set(WINDOW, "off")
        new.hass.set(TRV, "heat", {"temperature": 20.0})
        new.coordinator.data = data
        _attach(new)
        day = attach_day(new)
        _run(_start(new, extra=_Extra(saved)))
        drain_tasks(new)
        self.ent, self.day = new, day

    def value(self, key):
        return self.ent.comfort_day_value(key)

    def live(self, key):
        return self.ent._comfort_day.value(key, self.clock.now)

    def until_utc(self, hh, mm=0):
        """Minutes until the next hh:mm UTC (the harness's time zone)."""
        now = datetime.datetime.fromtimestamp(self.clock.now, datetime.UTC)
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        return (target - now).total_seconds() / 60.0


def _down(r, start, end, minutes):
    """The room falling steadily (no fast fall)."""
    return r.ramp(start, end, minutes)


# ===========================================================================
# The hours
# ===========================================================================

@e2e
class TestTheHours:
    def test_a_heat_up_counts_warming_up(self, monkeypatch):
        r = Day(monkeypatch, schedule="eco", room=18.5)
        r.minute(18.5, 3)
        r.schedule("comfort")
        assert r.minute(18.5) == "warming_up"
        r.ramp(18.5, 20.2, 60)
        assert r.state == "warming_up"
        r.minute(20.25)
        assert r.state == "on_target"
        # 61 intervals left in warming_up (the first, at the step, counted
        # from the step's own cycle).
        assert r.live("warming_up") == pytest.approx(62 / 60, abs=1 / 60)
        assert r.live("too_cold") == 0 and r.live("too_warm") == 0

    def test_too_cold_and_too_warm(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)                       # 30 min too cold after the first
        r.minute(20.5, 5)
        r.minute(20.9, 16)
        r.minute(20.5)
        assert r.live("too_cold") == pytest.approx(31 / 60)
        assert r.live("too_warm") == pytest.approx(16 / 60)

    def test_not_heating_counts_nothing(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 2)
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        drain_tasks(r.ent)
        before = r.live("too_cold")
        assert before == pytest.approx(1 / 60)   # the interval up to the Off
        r.minute(18.0, 60)
        assert r.live("too_cold") == pytest.approx(before)
        assert r.live("warming_up") == 0

    def test_a_held_reading_keeps_counting_the_state_before(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.15, 3)                       # too cold
        assert r.state == "too_cold"
        r.minute(19.5)                           # fell 0.65: held, not judged
        assert r.ent._last_result.room_held
        assert r.live("too_cold") == pytest.approx(3 / 60)

    def test_cycles_stopped_for_more_than_10_min_count_nothing(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 3)
        before = r.live("too_cold")
        r.clock.tick(20 * MIN)                   # no cycle for 20 min
        r.minute(20.1)
        assert r.live("too_cold") == pytest.approx(before)
        r.minute(20.1)
        assert r.live("too_cold") == pytest.approx(before + 1 / 60)


# ===========================================================================
# Top-ups
# ===========================================================================

def _stop_then_release(r):
    """The room over its target (stop), then falling to the release."""
    for room in (20.6, 20.7, 20.8, 20.85):
        r.minute(room)
    modes = []
    for i in range(1, 30):
        r.minute(round(20.85 - 0.02 * i, 2))
        modes.append(r.ent._last_result.mode)
    return modes


@e2e
class TestTopUps:
    def test_a_release_is_a_top_up(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        assert r.ent._last_result.mode == "stop"
        modes = _stop_then_release(r)
        assert "hold" in modes and modes[0] == "stop"
        assert r.value("top_ups") == 1
        assert r.day["top_ups"].rows[-1][1] == 1       # written at once

    def test_each_top_up_is_written_at_once(self, monkeypatch):
        """Two a minute apart (told directly, the room off so no regulated
        decision replaces it): two rows, not one after 5 min."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        drain_tasks(r.ent)
        rows = r.day["top_ups"].rows
        for n in (1, 2):
            r.ent._comfort_top_up = True
            r.minute(20.5)
            assert rows[-1][1] == n

    def test_several_in_a_day(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        for _ in range(3):
            _stop_then_release(r)
        assert r.value("top_ups") == 3

    def test_hold_to_hold_is_none(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        _stop_then_release(r)
        r.minute(20.3, 30)
        assert r.ent._last_result.mode == "hold"
        assert r.value("top_ups") == 1

    def test_none_on_a_reload_while_holding(self, monkeypatch):
        """The valve shows the hold's setpoint at the start: the room resumes
        in hold, and a hold on the first cycle is no top-up."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        _stop_then_release(r)
        assert r.ent._last_result.mode == "hold" and r.value("top_ups") == 1
        held = r.ent._last_heat_attempt_c
        r.valve = {"tado_off": False, "tado_setpoint": held}
        r.minute(20.3, 2)
        r.reload(tick=400)                           # past the command record
        assert r.ent._reg_state.mode == "hold"       # resumed from the valve
        assert not r.ent._resume_pending
        assert r.value("top_ups") == 1               # taken back, shown at once
        r.minute(20.3)
        assert r.ent._last_result.mode == "hold"
        assert r.value("top_ups") == 1               # no top-up added
        assert r.ent._comfort_day.top_ups == 1

    def test_none_on_a_reload_with_a_hold_command_on_its_way(self, monkeypatch):
        """A reload seconds after a hold command, the valve not showing it
        yet: the start resumes from the command (``_held_command``)."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        modes = []
        for room in (20.6, 20.7, 20.8, 20.85):
            r.minute(room)
        for i in range(1, 30):
            r.minute(round(20.85 - 0.02 * i, 2))
            modes.append(r.ent._last_result.mode)
            if r.ent._last_result.mode == "hold":
                break
        assert modes[-1] == "hold" and r.value("top_ups") == 1
        assert r.ent._last_reason.startswith("sent(")
        r.reload(tick=20)
        assert r.ent._reg_state.mode == "hold" and not r.ent._resume_pending
        r.minute(round(20.85 - 0.02 * (len(modes) + 1), 2))
        assert r.ent._last_result.mode == "hold"
        assert r.ent._comfort_day.top_ups == 1

    def test_a_release_on_the_first_cycle_after_a_reload_counts(self, monkeypatch):
        """The review's p7: stopped, the valve off (shut) at the reload, and
        the release on the first cycle after it is a top-up."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.8, 10)
        seq = []
        for i in range(8):
            r.minute(round(20.8 - 0.03 * i, 2))
            seq.append(r.ent._last_result.mode)
        assert set(seq) == {"stop"} and r.value("top_ups") == 0
        r.reload()
        assert r.ent._resume_pending                 # off: no setpoint shown
        after = []
        for i in range(8, 12):
            r.minute(round(20.8 - 0.03 * i, 2))
            after.append(r.ent._last_result.mode)
        assert after[0] == "hold"                    # released on the first cycle
        assert r.ent._comfort_day.top_ups == 1

    def test_none_when_the_previous_mode_is_not_known(self, monkeypatch):
        """The valve on its Tado schedule (no setpoint, not off) and no
        command on its way: the resume is still pending on the first cycle,
        its mode a default; a hold then is not counted.  A release after it
        is."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.8, 10)
        r.valve = {"tado_off": False, "tado_scheduled": True, "tado_setpoint": None}
        r.reload(tick=400)
        assert r.ent._resume_pending and r.ent._reg_state.mode == "stop"
        r.minute(20.3)
        assert r.ent._last_result.mode == "hold"
        assert r.ent._comfort_day.top_ups == 0
        _stop_then_release(r)
        assert r.ent._comfort_day.top_ups == 1

    def test_a_valve_that_reads_on_the_first_cycle_decides_the_resume(self, monkeypatch):
        """No valve reading at the start (not loaded yet): the first cycle
        that sees its setpoint resumes from it, so the previous mode is
        known."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        _stop_then_release(r)
        held = r.ent._last_heat_attempt_c
        r.valve = {"tado_off": False, "tado_setpoint": None,
                   "tado_internal_temp": None}
        r.reload(tick=400)
        assert r.ent._resume_pending
        r.valve = {"tado_off": False, "tado_setpoint": held}
        r.minute(20.3)
        assert r.ent._last_result.mode == "hold"
        assert r.ent._comfort_day.top_ups == 1        # the save's; none added

    def test_a_top_up_is_counted_once_whatever_cycles_follow(self, monkeypatch):
        """The cycle's flag is taken by the day's count: cycles that do not
        regulate (no valve reading: waiting) after a top-up add none."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        for room in (20.6, 20.7, 20.8, 20.85):
            r.minute(room)
        for i in range(1, 30):                   # to the release, no further
            r.minute(round(20.85 - 0.02 * i, 2))
            if r.ent._comfort_day.top_ups:
                break
        assert r.ent._last_result.mode == "hold"
        assert r.ent._comfort_day.top_ups == 1
        assert r.ent._comfort_top_up is False
        r.valve = {"tado_internal_temp": None}   # the very next cycles wait
        r.minute(20.3, 3)
        assert r.ent._last_reason == "waiting_for_sensors"
        assert r.ent._comfort_day.top_ups == 1
        r.valve = {}
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        drain_tasks(r.ent)
        r.minute(20.3, 3)
        assert r.ent._comfort_day.top_ups == 1

    def test_none_while_not_heating(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        _run(r.ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        drain_tasks(r.ent)
        for room in (20.6, 20.8, 20.6, 20.3, 20.2):
            r.minute(room, 5)
        assert r.value("top_ups") == 0

    def test_a_window_then_a_release_after_it_is_one(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.window("on")
        r.fire("_async_window_action")
        r.minute(20.3, 5)                          # a short airing, little lost
        assert r.ent._last_result.mode == "stop"   # the window's frost level
        assert r.value("top_ups") == 0
        r.window("off")                            # close delay 0: back at once
        r.minute(20.3)
        assert r.ent._last_result.mode == "hold"
        assert r.value("top_ups") == 1


# ===========================================================================
# Midnight and persistence
# ===========================================================================

@e2e
class TestMidnight:
    def test_the_counters_reset_at_midnight(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 2)
        left = int(r.until_utc(0)) - 1
        r.minute(20.1, left)                     # to 23:59
        before = r.live("too_cold")
        assert before > 1
        r.minute(20.1, 2)                        # 00:01
        assert r.live("too_cold") == pytest.approx(1 / 60)
        rows = [v for _t, v, _a in r.day["too_cold"].rows]
        # The last row of the day is its total at 23:59 (every change is
        # written in the last 5 min), then the new day's first value (0 at
        # 00:00, a new last_reset); today's next minute waits for the
        # throttle.
        assert rows[-1] == 0
        assert rows[-2] == pytest.approx(round(before, 3))
        resets = r.day["too_cold"].attrs
        assert resets[-1]["last_reset"] != resets[-2]["last_reset"]
        r.minute(20.1, 5)                        # 00:06: written at 00:05
        assert r.day["too_cold"].rows[-1][1] == pytest.approx(5 / 60, abs=0.001)

    def test_a_reset_is_the_new_days_value_with_a_new_last_reset(self, monkeypatch):
        """Cycles 30 s past the minute: the first of the new day already
        holds 30 s of it, written with the new day's last_reset (no 0
        first: a new last_reset starts a new cycle from 0 in Home
        Assistant's statistics, so the 30 s count)."""
        r = Day(monkeypatch)
        r.clock.tick(30)
        r.minute(20.5, 3)
        r.minute(20.1, 2)
        r.minute(20.1, int(r.until_utc(0)))     # to 23:59:30
        r.minute(20.1)                           # 00:00:30
        sensor = r.day["too_cold"]
        rows = [v for _t, v, _a in sensor.rows]
        assert rows[-1] == pytest.approx(round(30 / 3600, 3))
        assert rows[-2] > 1
        today = datetime.datetime.fromtimestamp(r.clock.now, datetime.UTC).date()
        midnight = datetime.datetime(today.year, today.month, today.day,
                                     tzinfo=datetime.UTC)
        assert sensor.attrs[-1] == {"last_reset": midnight.isoformat()}
        assert sensor.attrs[-2] == {
            "last_reset": (midnight - datetime.timedelta(days=1)).isoformat()
        }

    def test_a_value_of_a_day_that_ended_reads_zero_with_no_cycle(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 10)
        assert r.value("too_cold") > 0
        sensor = r.day["too_cold"]
        yesterday = sensor.last_reset
        r.clock.tick(r.until_utc(0) * MIN)       # midnight, no cycle
        assert r.value("too_cold") == 0
        assert r.value("top_ups") == 0
        # A coordinator refresh writes the 0 with the new day's last_reset.
        assert sensor.last_reset == yesterday + datetime.timedelta(days=1)

    def test_a_restart_across_midnight_starts_at_zero(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, int(r.until_utc(23, 55)))
        assert r.live("too_cold") > 1
        saved = r.ent.extra_restore_state_data.as_dict()
        r.clock.tick(10 * MIN)                   # 00:05
        new = _make_entity(dict(r.ent._config_entry.options), window=True)
        new.hass.keep_tasks = True
        new.hass.set(WINDOW, "off")
        new.hass.set(TRV, "heat", {"temperature": 20.0})
        new.coordinator.data = dict(r.ent.coordinator.data)
        _attach(new)
        day = attach_day(new)
        _run(_start(new, extra=_Extra(saved)))
        drain_tasks(new)
        r.ent, r.day = new, day
        assert all(r.value(k) is None for k in KEYS)   # nothing of today yet
        r.minute(20.1, 2)
        assert r.live("too_cold") == pytest.approx(1 / 60)


    def test_a_clock_set_back_a_few_seconds_over_midnight(self, monkeypatch):
        """The clock steps back 65 s from 00:01:03 to 23:59:58: the counters
        start at zero for the 6th (shown 0) and again at zero for the 7th a
        minute later.  The last_reset stays the 7th's: never earlier than
        one shown (the statistics read the 0 as the 7th's cycle going down,
        not the 6th's cycle falling by its whole total)."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 2)
        r.minute(20.1, int(r.until_utc(0)))      # to 00:00
        r.clock.tick(3)
        r.minute(20.1)                           # 00:01:03
        sensor = r.day["too_cold"]
        assert r.live("too_cold") == pytest.approx(63 / 3600)
        seventh = sensor.last_reset
        r.clock.tick(-65)                        # 23:59:58 on the 6th
        # Before a cycle: what is shown is of a day ahead, so it reads 0
        # (a coordinator refresh writes that), under the 7th's last_reset.
        assert sensor.native_value == 0 and sensor.last_reset == seventh
        _feed(r.ent, 20.1)
        _cycle(r.ent)
        assert r.ent._comfort_day.day == (seventh - datetime.timedelta(days=1)).date()
        assert r.live("too_cold") == 0 and r.value("too_cold") == 0
        assert sensor.rows[-1][1] == 0
        assert sensor.attrs[-1] == {"last_reset": seventh.isoformat()}
        r.minute(20.1)                           # 00:00:58 on the 7th
        assert r.ent._comfort_day.day == seventh.date()
        assert r.live("too_cold") == pytest.approx(58 / 3600)
        assert sensor.last_reset == seventh

    def test_a_clock_set_back_an_hour_over_midnight(self, monkeypatch):
        """Back from 00:30 to 23:30: the 6th's last half hour counts afresh
        from zero (the 6th's total, already in the statistics, is not
        shown again), the 7th starts at zero again at midnight."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, int(r.until_utc(0, 30)))  # to 00:30
        assert r.live("too_cold") == pytest.approx(0.5, abs=1 / 60)
        assert r.value("too_cold") > 0.4
        r.clock.tick(-3600)
        # Before a cycle: the 7th's value is of a day ahead: it reads 0.
        assert r.value("too_cold") == 0
        r.minute(20.1, 10)                       # 23:31 … 23:40
        assert r.live("too_cold") == pytest.approx(9 / 60)
        # Shown: the 0 at 23:31 (a new day for the counters), then the
        # throttle's 5 min.
        assert r.value("too_cold") == pytest.approx(round(5 / 60, 3))
        r.minute(20.1, 25)                       # 00:05 on the 7th
        assert r.live("too_cold") == pytest.approx(5 / 60)

    def test_last_reset_never_goes_earlier_with_no_cycle_after_midnight(self, monkeypatch):
        """Midnight passes with only a coordinator refresh (the 0 written
        with the 7th's last_reset), then the clock steps back: the 6th's 0
        still carries the 7th's last_reset."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 20)
        sensor = r.day["too_cold"]
        sixth = sensor.last_reset
        r.clock.tick(r.until_utc(0) * MIN + 30)  # 00:00:30, no cycle
        sensor.async_write_ha_state()            # a coordinator refresh
        assert sensor.rows[-1][1] == 0
        seventh = sixth + datetime.timedelta(days=1)
        assert sensor.attrs[-1] == {"last_reset": seventh.isoformat()}
        r.clock.tick(-60)                        # 23:59:30 on the 6th
        _feed(r.ent, 20.1)
        _cycle(r.ent)
        assert r.ent._comfort_day.day == sixth.date()
        assert sensor.attrs[-1] == {"last_reset": seventh.isoformat()}
        resets = [a["last_reset"] for a in sensor.attrs if a]
        assert resets == sorted(resets)

    def test_a_time_zone_further_east_moves_last_reset_on(self, monkeypatch):
        """London 20:00 on the 6th, the zone changed to Auckland (09:01 on
        the 7th there): a new day, and its own last_reset at once."""
        london, auckland = ZoneInfo("Europe/London"), ZoneInfo("Pacific/Auckland")
        set_time_zone(monkeypatch, london)
        r = Day(monkeypatch)
        r.clock.now = datetime.datetime(2026, 12, 6, 20, 0, tzinfo=london).timestamp()
        r.minute(20.5, 3)
        r.minute(20.1, 10)
        set_time_zone(monkeypatch, auckland)
        r.minute(20.1)
        sensor = r.day["too_cold"]
        assert r.ent._comfort_day.day == datetime.date(2026, 12, 7)
        assert sensor.last_reset == datetime.datetime(2026, 12, 7, tzinfo=auckland)
        assert sensor.rows[-1][1] == pytest.approx(round(1 / 60, 3))

    def test_a_change_of_time_zone(self, monkeypatch):
        """The review's p6: London 00:43 on the 6th, the zone changed to New
        York (19:43 on the 5th there): the counters start at zero for the
        5th and count on, the last_reset staying London's 6th (never
        earlier than one shown) until New York's midnight; back to London,
        zero again for the 6th."""
        london, new_york = ZoneInfo("Europe/London"), ZoneInfo("America/New_York")
        set_time_zone(monkeypatch, london)
        r = Day(monkeypatch)
        r.clock.now = datetime.datetime(2026, 12, 6, 0, 30, tzinfo=london).timestamp()
        r.minute(20.5, 3)
        r.minute(20.1, 10)                       # 00:43
        assert r.ent._comfort_day.day == datetime.date(2026, 12, 6)
        assert r.live("too_cold") == pytest.approx(9 / 60)
        sensor = r.day["too_cold"]
        set_time_zone(monkeypatch, new_york)
        r.minute(20.1, 60)                       # 20:43 on the 5th in New York
        assert r.ent._comfort_day.day == datetime.date(2026, 12, 5)
        assert r.live("too_cold") == pytest.approx(1.0)
        assert sensor.last_reset == datetime.datetime(2026, 12, 6, tzinfo=london)
        assert r.value("too_cold") == pytest.approx(round(r.live("too_cold"), 3), abs=0.09)
        set_time_zone(monkeypatch, london)
        r.minute(20.1, 2)                        # 01:45 on the 6th in London
        assert r.ent._comfort_day.day == datetime.date(2026, 12, 6)
        assert r.live("too_cold") == pytest.approx(2 / 60)
        assert sensor.last_reset == datetime.datetime(2026, 12, 6, tzinfo=london)


@e2e
class TestPersistence:
    def _reload(self, r, *, drop=False, extra=None):
        saved = r.ent.extra_restore_state_data.as_dict()
        if drop:
            saved.pop("comfort_day")
        if extra is not None:
            saved["comfort_day"] = extra
        new = _make_entity(dict(r.ent._config_entry.options), window=True)
        new.hass.keep_tasks = True
        new.hass.set(WINDOW, "off")
        new.hass.set(TRV, "heat", {"temperature": 20.0})
        new.coordinator.data = dict(r.ent.coordinator.data)
        _attach(new)
        day = attach_day(new)
        _run(_start(new, extra=_Extra(saved)))
        drain_tasks(new)
        r.ent, r.day = new, day

    def test_a_reload_the_same_day_carries_on(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        before = r.live("too_cold")
        r.clock.tick(30)
        self._reload(r)
        assert r.value("too_cold") == pytest.approx(round(before, 3))
        r.minute(20.1)
        assert r.live("too_cold") == pytest.approx(before + 1.5 / 60)

    def test_a_2_28_1_save_starts_at_zero(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        self._reload(r, drop=True)
        assert r.value("too_cold") is None
        r.minute(20.1, 2)
        assert r.live("too_cold") == pytest.approx(1 / 60)

    def test_a_malformed_save_starts_at_zero(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        self._reload(r, extra={"day": "yesterday", "seconds": 5})
        r.minute(20.1, 2)
        assert r.live("too_cold") == pytest.approx(1 / 60)

    def test_a_malformed_field_starts_that_counter_at_zero(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        saved = r.ent._comfort_day.to_dict()
        saved["seconds"] = dict(saved["seconds"], too_cold=True, too_warm=60.0)
        saved["top_ups"] = 10 ** 9
        r.clock.tick(30)
        self._reload(r, extra=saved)
        assert r.value("too_cold") == 0 and r.value("too_warm") == pytest.approx(
            round(60 / 3600, 3))
        assert r.value("top_ups") == 0
        r.minute(20.1)
        assert r.live("too_cold") == pytest.approx(1.5 / 60)


# ===========================================================================
# The writes
# ===========================================================================

@e2e
class TestTheWrites:
    def test_while_counting_at_most_every_5_min_and_at_once_at_the_end(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        rows = r.day["too_cold"].rows
        r.minute(20.1, 31)
        times = [t for t, v, _a in rows if v]
        assert len(times) <= 31 // 5 + 2
        assert all(b - a >= 300 for a, b in zip(times, times[1:], strict=False))
        r.minute(20.5)                           # too cold ends: written at once
        assert rows[-1][1] == pytest.approx(round(r.live("too_cold"), 3))
        n = len(rows)
        r.minute(20.5, 30)
        assert len(rows) == n                    # nothing to write while on target

    def test_a_clock_set_back_within_the_day_writes_the_next_change(self, monkeypatch):
        """The last write's time is ahead after the clock went back 10
        min: the next change is written at once, not after the clock has
        caught up and 5 more minutes."""
        r = Day(monkeypatch)
        r.clock.now = datetime.datetime(2026, 12, 6, 10, 0, tzinfo=datetime.UTC).timestamp()
        r.minute(20.5, 3)
        r.minute(20.1, 7)                        # too cold 10:04-10:10, a write at 10:09
        rows = r.day["too_cold"].rows
        last, n = rows[-1][0], len(rows)
        assert r.value("too_cold") < round(r.live("too_cold"), 3)
        r.clock.tick(-600)
        r.minute(20.1)                           # 10:01: the step adds nothing
        assert len(rows) == n + 1 and rows[-1][0] < last
        assert rows[-1][1] == pytest.approx(round(6 / 60, 3))

    def test_shown_is_the_value_last_written(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 2)                        # 4 min since the last write
        assert r.live("too_cold") == pytest.approx(1 / 60)
        assert r.value("too_cold") == 0          # held between writes

    def test_every_change_near_midnight(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 2)
        r.minute(20.1, int(r.until_utc(23, 54)))
        rows = r.day["too_cold"].rows
        n = len(rows)
        r.minute(20.1, 5)                        # 23:55 to 23:59
        assert len(rows) - n >= 4

    def test_a_day_stays_under_its_ceiling(self, monkeypatch):
        """A worst-case day: too cold all day, written at most every 5 min
        (288), every minute in the last 5 (5), the reset (2): under 300."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, int(r.until_utc(0)) + 1)    # to 00:01 of the next day
        for s in r.day.values():
            s.rows.clear()
        for _ in range(24 * 60):                    # a whole day, to 00:01
            r.minute(20.1)
        counts = {k: len(s.rows) for k, s in r.day.items()}
        assert 280 <= counts["too_cold"] <= 300, counts     # 292 measured
        assert counts["too_warm"] <= 2 and counts["warming_up"] <= 2
        assert counts["top_ups"] <= 2

    def test_a_typical_simulated_day(self, monkeypatch):
        """The Tado-like plant (Night 18.5, Comfort 06:00-22:00, Night):
        a handful of rows per sensor."""
        clock = Clock(monkeypatch)
        ent = room_entity({"eco_target": 18.5, "heat_timer_s": 0})
        _attach(ent)
        day = attach_day(ent)
        plant = TadoPlant(ent, clock, room=18.6, fall_c_per_h=0.5)
        plant.feed()
        _run(_start(ent))
        _run(ent.async_set_preset_mode("eco"))
        run_room(ent, clock, plant, 6 * 60)
        _run(ent.async_set_preset_mode("comfort"))
        run_room(ent, clock, plant, 16 * 60)
        _run(ent.async_set_preset_mode("eco"))
        run_room(ent, clock, plant, 2 * 60)
        counts = {k: len(s.rows) for k, s in day.items()}
        # 62 min warming up: 16 rows (one per 5 min, its end, the first
        # write and the midnight reset); the others two to four each: 24
        # measured.
        assert counts["warming_up"] <= 20, counts
        assert sum(counts.values()) <= 30, counts

    def test_the_only_attribute_is_last_reset(self, monkeypatch):
        r = Day(monkeypatch)
        for s in r.day.values():
            assert getattr(s, "extra_state_attributes", None) is None
            assert s.state_attributes is None       # nothing shown yet
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        today = datetime.datetime.fromtimestamp(r.clock.now, datetime.UTC).date()
        midnight = datetime.datetime(today.year, today.month, today.day,
                                     tzinfo=datetime.UTC).isoformat()
        for s in r.day.values():
            assert s.state_attributes == {"last_reset": midnight}
            # It changes only with the day: every row of the day has it.
            assert {a["last_reset"] for a in s.attrs if a} == {midnight}

    def test_last_reset_is_the_local_days_start(self, monkeypatch):
        """The instant itself: New York's midnight (05:00 UTC), not UTC's,
        as an aware datetime."""
        new_york = ZoneInfo("America/New_York")
        set_time_zone(monkeypatch, new_york)
        r = Day(monkeypatch)
        r.clock.now = datetime.datetime(2026, 12, 6, 3, 0, tzinfo=new_york).timestamp()
        r.minute(20.5, 3)
        reset = r.day["too_cold"].last_reset
        assert reset.tzinfo is not None
        assert reset == datetime.datetime(2026, 12, 6, 5, 0, tzinfo=datetime.UTC)
        assert r.ent._comfort_day.reset_ts == reset.timestamp()

    def test_a_save_from_the_earlier_build(self, monkeypatch):
        """A save without the cycle's start or the floor (the build before
        them): the cycle starts at the saved day's start in the current
        zone, and the floor follows."""
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        saved = r.ent.extra_restore_state_data.as_dict()
        saved["comfort_day"] = {k: v for k, v in saved["comfort_day"].items()
                                if k not in ("reset_ts", "floor_ts")}
        r.reload(saved=saved)
        today = datetime.datetime.fromtimestamp(r.clock.now, datetime.UTC).date()
        midnight = datetime.datetime(today.year, today.month, today.day, tzinfo=datetime.UTC)
        assert r.ent._comfort_day.reset_ts == midnight.timestamp()
        assert r.day["too_cold"].last_reset == midnight
        assert r.ent._comfort_day.floor_ts == midnight.timestamp()
        assert r.value("too_cold") == pytest.approx(round(31 / 60, 3), abs=0.09)

    @pytest.mark.parametrize("field", ["reset_ts", "floor_ts"])
    @pytest.mark.parametrize("value", [True, "x", float("nan"), None, 4e9])
    def test_a_malformed_cycle_start_or_floor(self, monkeypatch, field, value):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 31)
        saved = r.ent.extra_restore_state_data.as_dict()
        saved["comfort_day"] = dict(saved["comfort_day"], **{field: value})
        r.reload(saved=saved)
        today = datetime.datetime.fromtimestamp(r.clock.now, datetime.UTC).date()
        midnight = datetime.datetime(today.year, today.month, today.day, tzinfo=datetime.UTC)
        assert r.day["too_cold"].last_reset == midnight
        r.minute(20.1)
        assert r.live("too_cold") == pytest.approx(31.5 / 60)   # all taken back


# ===========================================================================
# Failure, metadata, diagnostics, the regulation
# ===========================================================================

@e2e
class TestAFailure:
    def test_contained_and_recovers(self, monkeypatch, caplog):
        r = Day(monkeypatch, room=19.0)
        r.minute(19.0, 3)
        real = r.ent._comfort_day.update

        def broken(*_a, **_k):
            raise RuntimeError("boom")

        monkeypatch.setattr(r.ent._comfort_day, "update", broken)
        sent = len(r.ent.hass.service_calls)
        with caplog.at_level(logging.ERROR):
            r.minute(19.0, 5)
        assert len(r.ent.hass.service_calls) >= sent      # the room regulates
        assert r.ent.comfort_state == "warming_up"        # the state is unaffected
        assert all(not s.available for s in r.day.values())
        assert all(s.rows[-1][2] is False for s in r.day.values())
        assert all(s.last_reset is None for s in r.day.values())
        failed = [x for x in caplog.records if "comfort day counters failed" in x.getMessage()]
        assert len(failed) == 1
        monkeypatch.setattr(r.ent._comfort_day, "update", real)
        r.minute(19.0)
        assert all(s.available for s in r.day.values())
        assert r.day["warming_up"].rows[-1][2] is True


@e2e
class TestTheSensors:
    def test_metadata(self, monkeypatch):
        r = Day(monkeypatch)
        by = {d.key: d for d in _sensor.COMFORT_DAY_SENSORS}
        assert set(by) == set(KEYS)
        for key in ("too_cold", "too_warm", "warming_up"):
            d = by[key]
            assert d.translation_key == f"{key}_today"
            assert d.device_class == _sensor.SensorDeviceClass.DURATION
            assert d.native_unit_of_measurement == "h"
            assert d.state_class == _sensor.SensorStateClass.TOTAL
            assert d.suggested_display_precision == 2
        t = by["top_ups"]
        assert t.translation_key == "top_ups_today" and t.device_class is None
        assert t.native_unit_of_measurement is None
        assert t.state_class == _sensor.SensorStateClass.TOTAL
        assert r.day["too_cold"]._attr_unique_id == "entry_too_cold_today"
        assert r.day["top_ups"]._attr_unique_id == "entry_top_ups_today"

    def test_unavailable_without_its_room(self, monkeypatch):
        r = Day(monkeypatch)
        r.ent.coordinator.climate_entity = None
        assert not r.day["too_cold"].available and r.day["too_cold"].native_value is None
        assert r.day["too_cold"].last_reset is None

    def test_diagnostics(self, monkeypatch):
        r = Day(monkeypatch)
        r.minute(20.5, 3)
        r.minute(20.1, 3)
        d = r.ent.comfort_state_diagnostics()
        assert d["today"]["seconds"]["too_cold"] == 120.0
        assert d["today_failure"] is None
