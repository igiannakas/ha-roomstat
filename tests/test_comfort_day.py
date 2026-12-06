"""The comfort state's day: the HA-free counters (comfort_day.py; 2.28.2).

The owner, 6 Dec 2026 11:25, of the 16 helpers his Heating insights
dashboard still needed outside Roomstat (per room: the hours today too
cold, too warm and warming up, and how often the regulation went back to
hold): "Any chance we can incorporate these into the custom module so I
have a cleaner HA install?"  Under test:
- an interval belongs to the state the earlier evaluation left;
- an interval longer than 10 min counts nothing; a clock going back adds
  nothing;
- the local day: split at midnight, a reset with no cycle at midnight,
  both DST days (23 and 25 hours) and a midnight that does not exist;
- top-ups on their day;
- persistence: today's save carries on, another day's or a malformed one
  starts at zero, a 2.28.1 save has none.
"""
from __future__ import annotations

import datetime
import math
from zoneinfo import ZoneInfo

import pytest

from tests import pure_modules

D = pure_modules._load("comfort_day")
C = pure_modules._load("comfort")
P = pure_modules.parameters

UTC = datetime.UTC
LONDON = ZoneInfo("Europe/London")
MIN = 60.0
H = 3600.0


def at(tz, y, mo, d, h=0, mi=0, s=0):
    return datetime.datetime(y, mo, d, h, mi, s, tzinfo=tz).timestamp()


def run(day, start, minutes, state, *, step=MIN):
    """Evaluations every ``step`` from ``start``, each leaving ``state``."""
    t = start
    for _ in range(int(minutes * MIN / step)):
        day.update(t, state)
        t += step
    return t


def hours(day, key, now):
    return day.value(key, now)


class TestCounting:
    def test_the_interval_belongs_to_the_state_left_before_it(self):
        d = D.ComfortDay(UTC)
        t0 = at(UTC, 2026, 12, 6, 8)
        d.update(t0, C.WARMING_UP)
        d.update(t0 + 60, C.ON_TARGET)          # 60 s of warming up
        d.update(t0 + 120, C.TOO_WARM)          # 60 s on target: not counted
        d.update(t0 + 180, C.TOO_WARM)          # 60 s too warm
        assert d.seconds == {C.TOO_COLD: 0.0, C.TOO_WARM: 60.0, C.WARMING_UP: 60.0}

    def test_each_counted_state(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 6)
        t = run(d, t, 90, C.WARMING_UP)
        t = run(d, t, 30, C.TOO_COLD)
        t = run(d, t, 45, C.TOO_WARM)
        d.update(t, C.ON_TARGET)
        assert hours(d, C.WARMING_UP, t) == pytest.approx(1.5)
        assert hours(d, C.TOO_COLD, t) == pytest.approx(0.5)
        assert hours(d, C.TOO_WARM, t) == pytest.approx(0.75)

    @pytest.mark.parametrize("state", [C.ON_TARGET, C.COOLING_DOWN, C.NOT_HEATING, None])
    def test_other_states_count_nothing(self, state):
        d = D.ComfortDay(UTC)
        t = run(d, at(UTC, 2026, 12, 6, 6), 60, state)
        d.update(t, C.ON_TARGET)
        assert all(v == 0 for v in d.seconds.values())

    def test_the_first_evaluation_counts_nothing(self):
        d = D.ComfortDay(UTC)
        d.update(at(UTC, 2026, 12, 6, 6), C.TOO_COLD)
        assert d.seconds[C.TOO_COLD] == 0

    def test_counting_is_whether_the_state_is_held_now(self):
        d = D.ComfortDay(UTC)
        d.update(at(UTC, 2026, 12, 6, 6), C.TOO_COLD)
        assert d.counting(C.TOO_COLD) and not d.counting(C.TOO_WARM)
        assert not d.counting(D.TOP_UPS)


class TestTheGapAndTheClock:
    def test_an_interval_of_10_min_counts(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 6)
        d.update(t, C.TOO_COLD)
        d.update(t + 600, C.TOO_COLD)
        assert d.seconds[C.TOO_COLD] == 600

    def test_a_longer_one_counts_nothing(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 6)
        d.update(t, C.TOO_COLD)
        d.update(t + 601, C.TOO_COLD)
        assert d.seconds[C.TOO_COLD] == 0
        d.update(t + 661, C.TOO_COLD)           # counting resumes after it
        assert d.seconds[C.TOO_COLD] == 60

    def test_the_bound_is_the_cycle_watchdog(self):
        assert D.GAP_MAX_S == P.RegulationConfig().cycle_watchdog_s

    def test_a_clock_that_went_back_adds_nothing(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 6)
        d.update(t, C.TOO_COLD)
        d.update(t + 120, C.TOO_COLD)
        d.update(t - 3000, C.TOO_COLD)          # back 52 min
        assert d.seconds[C.TOO_COLD] == 120
        d.update(t - 2940, C.TOO_COLD)          # the next minute counts
        assert d.seconds[C.TOO_COLD] == 180

    def test_a_clock_set_back_over_midnight_starts_the_earlier_day_at_zero(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 7, 0, 5)
        d.update(t, C.TOO_COLD, top_up=True)
        d.update(t + 60, C.TOO_COLD)
        d.update(t - 3600, C.TOO_COLD)          # 6 Dec 23:05
        assert d.day == datetime.date(2026, 12, 6)
        assert d.seconds[C.TOO_COLD] == 0 and d.top_ups == 0
        assert d.value(C.TOO_COLD, t - 3600) == 0
        d.update(t - 3540, C.TOO_COLD, top_up=True)   # counting goes on
        assert d.seconds[C.TOO_COLD] == 60 and d.top_ups == 1
        assert d.value(C.TOO_COLD, t - 3540) == 60 / 3600
        # Midnight again: the 7th starts at zero once more.
        d.update(at(UTC, 2026, 12, 7, 0, 0, 30), C.TOO_COLD)
        assert d.day == datetime.date(2026, 12, 7)

    def test_a_clock_set_back_a_few_seconds_over_midnight(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 7, 0, 0, 3)
        d.update(t, C.TOO_COLD)
        d.update(t - 5, C.TOO_COLD)             # 6 Dec 23:59:58
        assert d.day == datetime.date(2026, 12, 6) and d.seconds[C.TOO_COLD] == 0
        d.update(t + 55, C.TOO_COLD)            # 7 Dec 00:00:58
        assert d.day == datetime.date(2026, 12, 7)
        assert d.seconds[C.TOO_COLD] == 58      # from midnight
        assert d.value(C.TOO_COLD, t + 55) == 58 / 3600

    def test_a_top_up_while_the_date_is_behind_is_that_days(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 7, 0, 5)
        d.update(t, C.TOO_COLD, top_up=True)
        d.update(t - 3600, C.TOO_COLD, top_up=True)   # behind: the 6th
        assert d.top_ups == 1 and d.value(D.TOP_UPS, t - 3600) == 1
        assert d.value(D.TOP_UPS, t) == 0       # read on the 7th: another day
        d.update(t, C.TOO_COLD)                 # back on the 7th: zero again
        assert d.value(D.TOP_UPS, t) == 0
        d.update(t + 60, C.TOO_COLD, top_up=True)
        assert d.value(D.TOP_UPS, t + 60) == 1
        assert d.value(D.TOP_UPS, t - 3600) == 0   # read on the 6th: another day
        assert d.value(C.TOO_COLD, t - 3600) == 0

    def test_the_cycle_start(self):
        d = D.ComfortDay(LONDON)
        t = at(LONDON, 2026, 12, 6, 10)
        d.update(t, C.TOO_COLD)
        assert d.reset_ts == at(LONDON, 2026, 12, 6)
        assert d.last_reset_ts(t) == at(LONDON, 2026, 12, 6)
        # Read on the 7th with the 6th shown: the 7th's start.
        assert d.last_reset_ts(at(LONDON, 2026, 12, 7, 0, 1)) == at(LONDON, 2026, 12, 7)
        d.update(at(LONDON, 2026, 12, 7, 0, 2), C.TOO_COLD)
        assert d.reset_ts == at(LONDON, 2026, 12, 7)

    def test_a_zone_change_keeps_the_cycle_while_the_date_stays(self):
        d = D.ComfortDay(LONDON)
        t = at(LONDON, 2026, 12, 6, 11)
        d.update(t, C.TOO_COLD)
        d.update(t + 60, C.TOO_COLD)
        d.tz = ZoneInfo("America/New_York")      # 06:02 on the 6th there
        d.update(t + 120, C.TOO_COLD)
        assert d.day == datetime.date(2026, 12, 6) and d.seconds[C.TOO_COLD] == 120
        assert d.reset_ts == at(LONDON, 2026, 12, 6)
        assert d.last_reset_ts(t + 120) == at(LONDON, 2026, 12, 6)

    def test_the_floor(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 7, 0, 5)
        d.update(t, C.TOO_COLD)
        assert d.last_reset_ts(t) == at(UTC, 2026, 12, 7)
        d.update(t - 600, C.TOO_COLD)            # the 6th again
        assert d.reset_ts == at(UTC, 2026, 12, 6)
        assert d.last_reset_ts(t - 600) == at(UTC, 2026, 12, 7)
        assert d.floor_ts == at(UTC, 2026, 12, 7)

    def test_a_time_zone_change_moves_the_day(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 20)
        d.update(t, C.TOO_COLD)
        d.update(t + 60, C.TOO_COLD)
        assert d.seconds[C.TOO_COLD] == 60
        d.tz = ZoneInfo("Pacific/Auckland")     # 7 Dec 09:01 there
        d.update(t + 120, C.TOO_COLD)
        assert d.day == datetime.date(2026, 12, 7)
        # The interval is split at Auckland's midnight, long past: all of
        # it is on the 7th.
        assert d.seconds[C.TOO_COLD] == 60
        d.tz = ZoneInfo("America/Los_Angeles")  # 6 Dec 12:03 there
        d.update(t + 180, C.TOO_COLD)
        assert d.day == datetime.date(2026, 12, 6) and d.seconds[C.TOO_COLD] == 60

    def test_a_time_that_is_not_one_changes_nothing(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 6)
        d.update(t, C.TOO_COLD)
        with pytest.raises(ValueError):
            d.update(math.nan, C.TOO_COLD)
        assert d.last_ts == t and d.last_state == C.TOO_COLD


class TestMidnight:
    def test_an_interval_over_midnight_is_split(self):
        d = D.ComfortDay(LONDON)
        t = at(LONDON, 2026, 12, 6, 23, 58)
        d.update(t, C.TOO_COLD)
        d.update(t + 300, C.TOO_COLD)           # 00:03: 120 s yesterday, 180 today
        assert d.day == datetime.date(2026, 12, 7)
        assert d.seconds[C.TOO_COLD] == 180
        assert d.top_ups == 0

    def test_the_old_day_is_closed_and_today_starts_at_zero(self):
        d = D.ComfortDay(LONDON)
        t = run(d, at(LONDON, 2026, 12, 6, 20), 120, C.TOO_WARM)
        d.update(t, C.ON_TARGET)
        d.update(t + 2 * H, C.ON_TARGET)        # 00:00 next day, past the gap
        assert d.day == datetime.date(2026, 12, 7)
        assert d.seconds == dict.fromkeys(D.COUNTED, 0.0)

    def test_the_value_reads_zero_once_its_day_has_ended(self):
        d = D.ComfortDay(LONDON)
        t = run(d, at(LONDON, 2026, 12, 6, 22), 60, C.TOO_COLD)
        assert d.value(C.TOO_COLD, t) == pytest.approx(59 / 60)
        midnight = at(LONDON, 2026, 12, 7)
        assert d.value(C.TOO_COLD, midnight - 1) > 0
        assert d.value(C.TOO_COLD, midnight) == 0          # no cycle yet
        assert d.day == datetime.date(2026, 12, 6)         # nothing changed

    def test_a_room_too_cold_all_day(self):
        d = D.ComfortDay(LONDON)
        start = at(LONDON, 2026, 12, 6)
        t = run(d, start, 24 * 60, C.TOO_COLD)
        d.update(t - MIN + 1, C.TOO_COLD)       # 23:59:01, before midnight
        assert d.value(C.TOO_COLD, t - 1) == pytest.approx(24 - (59 / 3600))

    @pytest.mark.parametrize(("y", "m", "dd", "length"), [
        (2026, 3, 29, 23),                       # the clocks go forward
        (2026, 10, 25, 25),                      # and back
    ])
    def test_a_dst_day_has_its_own_length(self, y, m, dd, length):
        d = D.ComfortDay(LONDON)
        start = d.day_start(datetime.date(y, m, dd))
        end = d.day_start(datetime.date(y, m, dd) + datetime.timedelta(days=1))
        assert end - start == length * H
        t = start
        while t < end:
            d.update(t, C.TOO_COLD)
            t += MIN
        d.update(end - 1, C.TOO_COLD)
        assert d.value(C.TOO_COLD, end - 1) == pytest.approx(length - 1 / 3600)
        d.update(end + 59, C.TOO_COLD)          # split: 1 s that day, 59 the next
        assert d.value(C.TOO_COLD, end + 59) == pytest.approx(59 / 3600)

    def test_seconds_to_midnight_on_a_dst_day(self):
        d = D.ComfortDay(LONDON)
        noon = at(LONDON, 2026, 3, 29, 12)
        assert d.seconds_to_midnight(noon) == 12 * H
        assert d.seconds_to_midnight(at(LONDON, 2026, 3, 29, 0, 30)) == 22.5 * H

    def test_a_midnight_that_does_not_exist(self):
        """A zone whose DST change is at midnight (Chile, the spring
        forward): the day starts at its first instant, 01:00."""
        tz = ZoneInfo("America/Santiago")
        d = D.ComfortDay(tz)
        day = None
        probe = datetime.date(2026, 8, 1)
        for _ in range(120):
            if (datetime.datetime(probe.year, probe.month, probe.day, 12, tzinfo=tz).utcoffset()
                    != datetime.datetime(probe.year, probe.month, probe.day, tzinfo=tz)
                    .utcoffset()):
                day = probe
                break
            probe += datetime.timedelta(days=1)
        if day is None:
            pytest.skip("no midnight DST change found in this zone's data")
        start = d.day_start(day)
        assert d.day_of(start) == day
        assert d.day_of(start - 1) < day
        nxt = d.day_start(day + datetime.timedelta(days=1))
        assert nxt - start == 23 * H

    def test_top_ups_reset_at_midnight(self):
        d = D.ComfortDay(LONDON)
        t = at(LONDON, 2026, 12, 6, 23, 50)
        d.update(t, C.ON_TARGET, top_up=True)
        d.update(t + 60, C.ON_TARGET, top_up=True)
        assert d.value(D.TOP_UPS, t + 60) == 2
        d.update(t + 660, C.ON_TARGET, top_up=True)   # 00:01
        assert d.value(D.TOP_UPS, t + 660) == 1
        assert d.day == datetime.date(2026, 12, 7)


class TestTopUps:
    def test_counted_as_told(self):
        d = D.ComfortDay(UTC)
        t = at(UTC, 2026, 12, 6, 6)
        d.update(t, C.ON_TARGET)
        assert d.value(D.TOP_UPS, t) == 0
        for i in range(3):
            d.update(t + 60 * (i + 1), C.ON_TARGET, top_up=True)
        d.update(t + 300, C.ON_TARGET)
        assert d.value(D.TOP_UPS, t + 300) == 3

    def test_an_unknown_key(self):
        with pytest.raises(KeyError):
            D.ComfortDay(UTC).value("on_target", 0.0)

    def test_nothing_before_the_first_update(self):
        d = D.ComfortDay(UTC)
        assert d.value(C.TOO_COLD, 1e9) == 0 and d.to_dict() is None


class TestPersistence:
    def _day(self):
        d = D.ComfortDay(LONDON)
        t = run(d, at(LONDON, 2026, 12, 6, 7), 30, C.WARMING_UP)
        d.update(t, C.TOO_COLD, top_up=True)
        return d, t

    def test_today_carries_on(self):
        d, t = self._day()
        saved = d.to_dict()
        assert saved == {"day": "2026-12-06",
                         "seconds": {C.TOO_COLD: 0.0, C.TOO_WARM: 0.0, C.WARMING_UP: 1800.0},
                         "top_ups": 1, "last_ts": t, "last_state": C.TOO_COLD,
                         "reset_ts": at(LONDON, 2026, 12, 6), "floor_ts": None}
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t + 120)        # a restart of 2 min
        e.update(t + 120, C.TOO_COLD)
        assert e.seconds[C.TOO_COLD] == 120     # the restart's time counted
        assert e.value(D.TOP_UPS, t + 120) == 1

    def test_a_restart_longer_than_the_gap_counts_nothing(self):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(d.to_dict(), t + 1200)
        e.update(t + 1200, C.TOO_COLD)
        assert e.seconds[C.TOO_COLD] == 0
        assert e.seconds[C.WARMING_UP] == 1800

    def test_another_day_starts_at_zero(self):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert not e.restore(d.to_dict(), at(LONDON, 2026, 12, 7, 0, 2))
        assert e.day is None and e.value(C.WARMING_UP, at(LONDON, 2026, 12, 7, 0, 2)) == 0

    def test_a_restart_across_midnight(self):
        d = D.ComfortDay(LONDON)
        t = run(d, at(LONDON, 2026, 12, 6, 23, 50), 6, C.TOO_COLD)   # to 23:56
        saved = d.to_dict()
        e = D.ComfortDay(LONDON)
        later = at(LONDON, 2026, 12, 7, 0, 1)
        assert not e.restore(saved, later)
        e.update(later, C.TOO_COLD)
        e.update(later + 60, C.TOO_COLD)
        assert e.day == datetime.date(2026, 12, 7) and e.seconds[C.TOO_COLD] == 60
        assert t < later

    def test_a_save_from_2_28_1_has_none(self):
        e = D.ComfortDay(LONDON)
        assert not e.restore(None, at(LONDON, 2026, 12, 6, 9))
        assert e.day is None

    @pytest.mark.parametrize("mutate", [
        lambda s: s.update(day=None),
        lambda s: s.update(day="2026-13-40"),
        lambda s: s.update(day=20261206),
        lambda s: s.update(day="2026-12-05"),           # an earlier day
        lambda s: s.update(day="2026-12-07"),           # a later day
    ])
    def test_a_save_without_todays_day_is_not_taken_back(self, mutate):
        d, t = self._day()
        saved = d.to_dict()
        mutate(saved)
        e = D.ComfortDay(LONDON)
        assert not e.restore(saved, t)
        assert e.day is None and e.seconds == dict.fromkeys(D.COUNTED, 0.0)
        assert e.top_ups == 0 and e.last_ts is None

    @pytest.mark.parametrize("value", [
        -1.0, math.nan, math.inf, -math.inf, "1", None, True, False, [1],
        26 * H, D.LONGEST_DAY_S + D.GAP_MAX_S + 1, 10 ** 400,
    ])
    def test_a_counter_that_is_not_a_days_seconds_starts_at_zero(self, value):
        d, t = self._day()
        saved = d.to_dict()
        saved["seconds"] = dict(saved["seconds"], **{C.WARMING_UP: value})
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t)              # the rest is taken back
        assert e.seconds[C.WARMING_UP] == 0.0
        assert e.top_ups == 1 and e.last_ts == t and e.last_state == C.TOO_COLD

    @pytest.mark.parametrize("value", [0, 1, 25 * H, D.LONGEST_DAY_S + D.GAP_MAX_S, 3600.5])
    def test_a_counter_within_a_day_is_taken_back(self, value):
        d, t = self._day()
        saved = d.to_dict()
        saved["seconds"] = dict(saved["seconds"], **{C.WARMING_UP: value})
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t)
        assert e.seconds[C.WARMING_UP] == float(value)

    @pytest.mark.parametrize("seconds", [None, [], "x", 3])
    def test_counters_that_are_not_a_mapping_start_at_zero(self, seconds):
        d, t = self._day()
        saved = d.to_dict()
        saved["seconds"] = seconds
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t)
        assert e.seconds == dict.fromkeys(D.COUNTED, 0.0) and e.top_ups == 1

    def test_a_missing_counter_starts_at_zero(self):
        d, t = self._day()
        saved = d.to_dict()
        saved["seconds"] = {C.TOO_COLD: 60.0}
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t)
        assert e.seconds == {C.TOO_COLD: 60.0, C.TOO_WARM: 0.0, C.WARMING_UP: 0.0}

    @pytest.mark.parametrize("value", [
        -1, 1.5, 2.0, True, False, None, "3", D.MAX_TOP_UPS + 1, 10 ** 400,
    ])
    def test_top_ups_that_are_not_a_days_count_start_at_zero(self, value):
        d, t = self._day()
        saved = dict(d.to_dict(), top_ups=value)
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t)
        assert e.top_ups == 0 and e.seconds[C.WARMING_UP] == 1800.0

    @pytest.mark.parametrize("value", [0, 7, D.MAX_TOP_UPS])
    def test_top_ups_within_a_day_are_taken_back(self, value):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(dict(d.to_dict(), top_ups=value), t)
        assert e.top_ups == value

    def test_the_bounds(self):
        assert D.LONGEST_DAY_S == 25 * 3600
        assert D.MAX_TOP_UPS == 1500           # one per 60-s cycle of 25 h

    @pytest.mark.parametrize("change", [
        {"last_state": 3}, {"last_state": [C.TOO_COLD]}, {"last_ts": "x"},
        {"last_ts": True}, {"last_ts": math.nan}, {"last_ts": None},
    ])
    def test_a_last_evaluation_that_is_not_one_is_unknown(self, change):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(dict(d.to_dict(), **change), t + 60)
        assert e.last_ts is None and e.last_state is None
        e.update(t + 60, C.TOO_COLD)            # nothing counted for the gap
        assert e.seconds[C.TOO_COLD] == 0 and e.seconds[C.WARMING_UP] == 1800.0

    def test_no_last_state_is_kept(self):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(dict(d.to_dict(), last_state=None), t + 60)
        assert e.last_ts == t and e.last_state is None

    @pytest.mark.parametrize("saved", [[], "x", 3, {"day": 3}, {}])
    def test_not_a_save(self, saved):
        assert not D.ComfortDay(LONDON).restore(saved, at(LONDON, 2026, 12, 6, 9))

    def test_a_save_with_only_its_day(self):
        e = D.ComfortDay(LONDON)
        assert e.restore({"day": "2026-12-06"}, at(LONDON, 2026, 12, 6, 9))
        assert e.seconds == dict.fromkeys(D.COUNTED, 0.0) and e.top_ups == 0
        assert e.last_ts is None and e.day == datetime.date(2026, 12, 6)

    def test_the_cycle_start_and_the_floor_come_back(self):
        d, t = self._day()
        d.last_reset_ts(t)
        saved = d.to_dict()
        assert saved["floor_ts"] == saved["reset_ts"] == at(LONDON, 2026, 12, 6)
        e = D.ComfortDay(ZoneInfo("America/New_York"))   # the zone changed meanwhile
        assert e.restore(saved, t + 60)
        assert e.reset_ts == at(LONDON, 2026, 12, 6)     # kept, not recomputed
        assert e.floor_ts == at(LONDON, 2026, 12, 6)

    def test_a_save_without_them_takes_the_days_start(self):
        d, t = self._day()
        saved = {k: v for k, v in d.to_dict().items() if k not in ("reset_ts", "floor_ts")}
        e = D.ComfortDay(LONDON)
        assert e.restore(saved, t)
        assert e.reset_ts == at(LONDON, 2026, 12, 6) and e.floor_ts is None

    @pytest.mark.parametrize("value", [
        True, "x", math.nan, math.inf, None, 10 ** 400,
        at(LONDON, 2026, 12, 4),                 # more than 26 h before the day
        at(LONDON, 2026, 12, 6, 7, 31),          # after now
    ])
    def test_a_cycle_start_that_is_not_one_takes_the_days_start(self, value):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(dict(d.to_dict(), reset_ts=value), t)
        assert e.reset_ts == at(LONDON, 2026, 12, 6)
        assert e.seconds[C.WARMING_UP] == 1800.0

    def test_a_cycle_start_in_another_zone_is_kept(self):
        d, t = self._day()
        ny = at(ZoneInfo("America/New_York"), 2026, 12, 6)   # 05:00 UTC
        e = D.ComfortDay(LONDON)
        assert e.restore(dict(d.to_dict(), reset_ts=ny), t)
        assert e.reset_ts == ny

    @pytest.mark.parametrize("value", [True, "x", math.nan, -math.inf, 10 ** 400])
    def test_a_floor_that_is_not_an_instant_is_none(self, value):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(dict(d.to_dict(), floor_ts=value), t)
        assert e.floor_ts is None

    def test_a_floor_ahead_of_a_clock_set_back_comes_back(self):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        ahead = at(LONDON, 2026, 12, 7)
        assert e.restore(dict(d.to_dict(), floor_ts=ahead), t)
        assert e.floor_ts == ahead
        assert e.last_reset_ts(t) == ahead       # never earlier
        too_far = t + D.LONGEST_DAY_S + 1
        assert e.restore(dict(d.to_dict(), floor_ts=too_far), t)
        assert e.floor_ts is None

    def test_the_floor_comes_back_with_a_save_of_another_day(self):
        """A save of the 7th taken back on the 6th (a clock set back over
        midnight and a restart): the counters start at zero, the floor (the
        7th's start) is kept."""
        d = D.ComfortDay(LONDON)
        t = at(LONDON, 2026, 12, 7, 0, 3)
        d.update(t, C.TOO_COLD)
        d.last_reset_ts(t)
        e = D.ComfortDay(LONDON)
        assert not e.restore(d.to_dict(), t - 600)
        assert e.day is None and e.floor_ts == at(LONDON, 2026, 12, 7)
        e.update(t - 600, C.TOO_COLD)
        assert e.reset_ts == at(LONDON, 2026, 12, 6)
        assert e.last_reset_ts(t - 600) == at(LONDON, 2026, 12, 7)

    def test_a_save_from_the_future_does_not_count_its_interval(self):
        d, t = self._day()
        e = D.ComfortDay(LONDON)
        assert e.restore(d.to_dict(), t - 120)  # the clock went back 2 min
        assert e.last_ts is None and e.last_state is None
        e.update(t - 60, C.TOO_COLD)
        assert e.seconds[C.TOO_COLD] == 0
