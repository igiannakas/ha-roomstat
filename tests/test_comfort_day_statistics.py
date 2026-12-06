"""The comfort day's sensors as Home Assistant's long-term statistics see
them (2.28.2), through the real entity and ``tests/ha_statistics.py`` (a
transcription of 2026.11.0's sum compile, each 5-min period compiled once
in wall time).

What the statistics must give: for every ``last_reset`` cycle the sensors
show, the last value shown in it, no more (no value counted twice) and no
less (no day negative).  The cases are the reviews' probes: the crash that
takes back an older save (p2), a clock set back over midnight with a reload
while the date is behind (delta d11, d12), a change of time zone that keeps
the date (d5) and one that moves it back (d10).
"""
from __future__ import annotations

import copy
import datetime
import time
from zoneinfo import ZoneInfo

import pytest

from tests.ha_harness import e2e, reset_timers, set_time_zone
from tests.ha_statistics import TOTAL, TOTAL_INCREASING, Recorder
from tests.test_comfort_day_entity import Day

pytestmark = e2e

LON = ZoneInfo("Europe/London")
NY = ZoneInfo("America/New_York")
D5, D6, D7 = (datetime.date(2026, 12, d) for d in (5, 6, 7))


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    reset_timers()
    set_time_zone(monkeypatch, LON)
    yield
    reset_timers()


class Stats:
    """Every write of the room's ``too_cold`` sensor, recorded as Home
    Assistant would (one recorder per state class), across reloads."""

    def __init__(self, r: Day) -> None:
        self.r = r
        self.recs = {sc: Recorder(sc) for sc in (TOTAL, TOTAL_INCREASING)}
        self.hook()

    def hook(self) -> None:
        sensor = self.r.day["too_cold"]

        def write(s=sensor):
            for rec in self.recs.values():
                rec.write(time.time(), s.native_value, s.last_reset, s.available)

        sensor.async_write_ha_state = write

    def minute(self, room: float, n: int = 1) -> None:
        """Cycles a minute apart, each followed by a coordinator refresh."""
        for _ in range(n):
            self.r.minute(room)
            self.r.day["too_cold"].async_write_ha_state()
            for rec in self.recs.values():
                rec.tick(self.r.clock.now)

    def reload(self, saved=None) -> None:
        self.r.reload(tick=30.0, saved=saved)
        self.hook()
        self.r.day["too_cold"].async_write_ha_state()

    def change(self, day, tz=LON, sc=TOTAL):
        return self.recs[sc].day_change(tz, day)

    def check(self, days, tz=LON) -> dict:
        """The statistics' days add up to the cycles' last values, none
        negative; returns {day: change}."""
        rec = self.recs[TOTAL]
        rec.tick(self.r.clock.now + 900)        # the last periods compiled
        changes = {d: rec.day_change(tz, d) for d in days}
        assert all(c is None or c > -1e-9 for c in changes.values()), changes
        finals = sum(v for _lr, v in rec.cycles())
        assert sum(c or 0.0 for c in changes.values()) == pytest.approx(finals, abs=1e-6)
        return changes


def _at(r, tz, *a):
    r.clock.now = datetime.datetime(*a, tzinfo=tz).timestamp()


def test_a_crash_that_takes_back_an_older_save(monkeypatch):
    """p2: the save made 15 min before a crash is taken back; the day's
    statistic is the counter's (total_increasing counted the value shown
    before the crash again)."""
    r = Day(monkeypatch)
    _at(r, LON, 2026, 12, 6, 10, 0, 0)
    st = Stats(r)
    st.minute(20.5, 3)
    st.minute(20.1, 30)
    stale = copy.deepcopy(r.ent.extra_restore_state_data.as_dict())
    st.minute(20.1, 15)
    r.clock.tick(90)
    st.reload(stale)
    st.minute(20.1, 43)
    st.minute(20.5, 5)
    _at(r, LON, 2026, 12, 7, 0, 30)
    st.minute(20.5)
    counter = r.ent._comfort_day.seconds["too_cold"]
    assert st.change(D6) == pytest.approx(1.2, abs=0.02)
    assert st.change(D6, sc=TOTAL_INCREASING) == pytest.approx(1.9, abs=0.02)
    assert counter == 0.0                        # the 7th's
    st.check([D6, D7])


def _clock_back(monkeypatch, minutes, back_s, reload):
    """Too cold from 22:04 on the 6th; ``minutes`` after 22:00:30 the clock
    is set back ``back_s`` over midnight, a cycle runs, the room is reloaded
    from its save (or not), then an hour too cold, then the 8th."""
    r = Day(monkeypatch)
    _at(r, LON, 2026, 12, 6, 22, 0, 30)
    st = Stats(r)
    st.minute(20.5, 3)
    st.minute(20.1, minutes - 3)
    r.clock.tick(-back_s)
    st.minute(20.1)
    if reload:
        saved = copy.deepcopy(r.ent.extra_restore_state_data.as_dict())
        st.reload(saved)
    st.minute(20.1, 60)
    _at(r, LON, 2026, 12, 8, 0, 30, 30)
    st.minute(20.1)
    return r, st


@pytest.mark.parametrize(("minutes", "back_s", "reload"), [
    (123, 1800, False), (123, 1800, True), (132, 1800, True), (121, 90, True),
    (123, 1790, True), (123, 1810, True), (123, 1790, False),
])
def test_a_clock_set_back_over_midnight_and_a_reload(monkeypatch, minutes, back_s, reload):
    """Delta d12 (``back1810@00:03:30 reload`` gave the 7th -0.978 h while the
    floor was not saved): the 6th keeps its total, the 7th is what its
    cycle showed last, never negative."""
    r, st = _clock_back(monkeypatch, minutes, back_s, reload)
    changes = st.check([D6, D7])
    first_pass = (datetime.datetime(2026, 12, 7, tzinfo=LON).timestamp()
                  - datetime.datetime(2026, 12, 6, 22, 4, 30, tzinfo=LON).timestamp()) / 3600
    assert changes[D6] == pytest.approx(first_pass, abs=2 / 60)
    assert changes[D7] > 0.3
    # One cycle for the 7th: the second pass of the 6th is shown under it.
    seventh = datetime.datetime(2026, 12, 7, tzinfo=LON).astimezone(datetime.UTC).isoformat()
    assert [lr for lr, _v in st.recs[TOTAL].cycles()].count(seventh) == 1


def test_a_save_while_behind_then_a_reload(monkeypatch):
    """Delta d11: ten cycles on the 6th again after the clock was set back,
    then a save and a reload: the floor comes back with the save."""
    r = Day(monkeypatch)
    _at(r, LON, 2026, 12, 6, 22, 0, 30)
    st = Stats(r)
    st.minute(20.5, 3)
    st.minute(20.1, 120)                      # to 00:03:30 on the 7th
    r.clock.tick(-1800)                       # 23:33:30 on the 6th
    st.minute(20.1, 10)
    saved = copy.deepcopy(r.ent.extra_restore_state_data.as_dict())
    assert saved["comfort_day"]["day"] == "2026-12-06"
    assert saved["comfort_day"]["floor_ts"] == datetime.datetime(
        2026, 12, 7, tzinfo=LON).timestamp()
    st.reload(saved)
    assert r.day["too_cold"].last_reset == datetime.datetime(2026, 12, 7, tzinfo=LON)
    st.minute(20.1, 60)
    _at(r, LON, 2026, 12, 8, 0, 30, 30)
    st.minute(20.1)
    changes = st.check([D6, D7])
    assert changes[D7] > 0.3


def test_a_zone_change_that_keeps_the_date(monkeypatch):
    """Delta d5 case 0: London 10:03 on the 6th, an hour too cold, New York
    (06:03 on the 6th there) for an hour, London again for an hour: the
    date never changes, so neither does the cycle (its start, London's
    midnight, is kept): the London day's statistic is what the sensor
    showed (it read 3.817 h for a counter of 2.983 h while last_reset moved
    to New York's midnight)."""
    r = Day(monkeypatch)
    _at(r, LON, 2026, 12, 6, 10, 0, 30)
    st = Stats(r)
    st.minute(20.5, 3)
    st.minute(20.1, 60)
    set_time_zone(monkeypatch, NY)
    st.minute(20.1, 60)
    assert r.day["too_cold"].last_reset == datetime.datetime(2026, 12, 6, tzinfo=LON)
    set_time_zone(monkeypatch, LON)
    st.minute(20.1, 60)
    shown = r.ent.comfort_day_value("too_cold")
    assert r.ent._comfort_day.seconds["too_cold"] / 3600 == pytest.approx(2.983, abs=0.01)
    _at(r, LON, 2026, 12, 7, 0, 30)
    st.minute(20.5)
    assert len(st.recs[TOTAL].cycles()) == 2         # the 6th, then the 7th's 0
    assert st.change(D6) == pytest.approx(shown, abs=1e-6)
    st.check([D6, D7])


def test_a_zone_change_that_moves_the_date_back(monkeypatch):
    """Delta d10: London 00:43 on the 6th, the zone changed to New York
    (19:43 on the 5th): New York's 5th starts at zero and is shown under
    London's 6th (the floor), so that cycle's last value is New York's 5th
    total; the 43 min of London's 6th shown before it are not in the
    statistics, as on the sensor, which replaced them.  New York's 5th
    bucket also holds London's 5th evening (in recorder time): the
    statistics' day is the zone they are read in."""
    r = Day(monkeypatch)
    _at(r, LON, 2026, 12, 5, 22, 0, 30)
    st = Stats(r)
    st.minute(20.5, 3)
    st.minute(20.1, 160)                      # to 00:43 on London's 6th
    set_time_zone(monkeypatch, NY)
    st.minute(20.1, 6 * 60)                   # to 01:43 on New York's 6th
    cycles = st.recs[TOTAL].cycles()
    assert [lr[:13] for lr, _v in cycles] == [
        "2026-12-05T00", "2026-12-06T00", "2026-12-06T05"]
    ny5 = cycles[1][1]                        # New York's 5th, as last shown
    assert ny5 == pytest.approx(4.25, abs=0.1)
    changes = st.check([D5, D6], tz=NY)
    assert changes[D6] == pytest.approx(cycles[2][1], abs=1e-6)
    assert changes[D5] == pytest.approx(cycles[0][1] + ny5, abs=1e-6)
