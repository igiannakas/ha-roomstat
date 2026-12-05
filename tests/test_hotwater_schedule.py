"""Hot water schedule helpers (hotwater_schedule.py): anchors, the early
window, skipping a covered anchor and the weekly full cycle."""
from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from tests.pure_modules import hotwater_schedule as hs
from tests.pure_modules import parameters

LONDON = ZoneInfo("Europe/London")
ANCHORS = ("07:00", "14:00", "21:00")
CFG = parameters.HotWaterConfig()


def at(y, mo, d, h=0, mi=0, s=0, tz=LONDON):
    return datetime(y, mo, d, h, mi, s, tzinfo=tz)


def ts(moment: datetime) -> float:
    return moment.timestamp()


class TestParseAnchor:
    @pytest.mark.parametrize(("text", "expected"), [
        ("07:00", (7, 0)), ("14:00", (14, 0)), ("21:00", (21, 0)), ("00:00", (0, 0)),
        ("23:59", (23, 59)), ("7:05", (7, 5)), (" 07:30 ", (7, 30)),
    ])
    def test_a_time_of_day(self, text, expected):
        assert hs.parse_anchor(text) == expected

    @pytest.mark.parametrize("text", [
        "", "7", "0700", "07-00", "07:0", "07:000", "24:00", "12:60", "-1:00", "ab:cd",
        "07:00:00", "7:5", "07:00 pm", "٠٧:٠٠", "07:00\n07:00",
    ])
    def test_anything_else_is_refused(self, text):
        with pytest.raises(ValueError):
            hs.parse_anchor(text)

    @pytest.mark.parametrize("value", [None, 7, 7.0, ("07", "00")])
    def test_not_text_is_refused(self, value):
        with pytest.raises(ValueError):
            hs.parse_anchor(value)


class TestAnchorDatetimes:
    def test_an_ordinary_day(self):
        got = hs.anchor_datetimes(date(2026, 12, 5), ANCHORS, LONDON)
        assert got == [at(2026, 12, 5, 7), at(2026, 12, 5, 14), at(2026, 12, 5, 21)]
        assert all(g.tzinfo is LONDON for g in got)

    def test_the_order_given_is_kept(self):
        got = hs.anchor_datetimes(date(2026, 12, 5), ("21:00", "07:00"), LONDON)
        assert [g.hour for g in got] == [21, 7]

    def test_a_bad_anchor_is_refused(self):
        with pytest.raises(ValueError):
            hs.anchor_datetimes(date(2026, 12, 5), ("07:00", "25:00"), LONDON)

    def test_the_day_the_clocks_go_forward_is_23_hours_and_the_anchors_keep_their_local_time(self):
        spring = hs.anchor_datetimes(date(2026, 3, 29), ANCHORS, LONDON)
        before = hs.anchor_datetimes(date(2026, 3, 28), ANCHORS, LONDON)
        assert [a.hour for a in spring] == [7, 14, 21]
        assert spring[0].utcoffset() == timedelta(hours=1)          # BST
        assert before[0].utcoffset() == timedelta(0)                # GMT
        assert spring[0].timestamp() - before[0].timestamp() == 23 * 3600
        assert spring[2].timestamp() - spring[0].timestamp() == 14 * 3600

    def test_the_day_the_clocks_go_back_is_25_hours_and_the_anchors_keep_their_local_time(self):
        autumn = hs.anchor_datetimes(date(2026, 10, 25), ANCHORS, LONDON)
        before = hs.anchor_datetimes(date(2026, 10, 24), ANCHORS, LONDON)
        assert [a.hour for a in autumn] == [7, 14, 21]
        assert autumn[0].utcoffset() == timedelta(0)                # GMT
        assert before[0].utcoffset() == timedelta(hours=1)          # BST
        assert autumn[0].timestamp() - before[0].timestamp() == 25 * 3600

    def test_a_time_inside_the_skipped_hour_is_moved_on_by_the_gap(self):
        # 01:30 does not exist on 29 Mar 2026 in London (01:00 became 02:00).
        got = hs.anchor_datetimes(date(2026, 3, 29), ("01:30",), LONDON)[0]
        assert (got.hour, got.minute) == (2, 30)
        assert got.utcoffset() == timedelta(hours=1)
        assert got.astimezone(UTC) == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)

    def test_a_time_that_happens_twice_is_its_first(self):
        got = hs.anchor_datetimes(date(2026, 10, 25), ("01:30",), LONDON)[0]
        assert got.utcoffset() == timedelta(hours=1)                # BST, the first 01:30
        assert got.astimezone(UTC) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)

    def test_a_fixed_offset_zone(self):
        tz = timezone(timedelta(hours=2))
        got = hs.anchor_datetimes(date(2026, 12, 5), ("07:00",), tz)[0]
        assert got.astimezone(UTC) == datetime(2026, 12, 5, 5, 0, tzinfo=UTC)

    def test_utc(self):
        got = hs.anchor_datetimes(date(2026, 12, 5), ("07:00",), UTC)[0]
        assert got == datetime(2026, 12, 5, 7, 0, tzinfo=UTC)


class TestNextAnchor:
    def test_between_anchors(self):
        assert hs.next_anchor(at(2026, 12, 5, 10), ANCHORS) == (1, at(2026, 12, 5, 14))
        assert hs.next_anchor(at(2026, 12, 5, 3), ANCHORS) == (0, at(2026, 12, 5, 7))
        assert hs.next_anchor(at(2026, 12, 5, 15, 30), ANCHORS) == (2, at(2026, 12, 5, 21))

    def test_after_the_last_anchor_it_is_the_first_of_tomorrow(self):
        assert hs.next_anchor(at(2026, 12, 5, 22), ANCHORS) == (0, at(2026, 12, 6, 7))

    def test_across_midnight_and_a_month_and_a_year(self):
        assert hs.next_anchor(at(2026, 12, 31, 23, 59, 59), ANCHORS) == (0, at(2027, 1, 1, 7))
        assert hs.next_anchor(at(2026, 12, 31, 0, 0, 0), ANCHORS) == (0, at(2026, 12, 31, 7))
        assert hs.next_anchor(at(2028, 2, 28, 22), ANCHORS) == (0, at(2028, 2, 29, 7))   # leap day

    def test_at_the_very_second_of_an_anchor_it_is_still_the_next(self):
        assert hs.next_anchor(at(2026, 12, 5, 14), ANCHORS) == (1, at(2026, 12, 5, 14))
        assert hs.next_anchor(at(2026, 12, 5, 14, 0, 1), ANCHORS) == (2, at(2026, 12, 5, 21))

    def test_the_index_is_the_position_in_the_configuration_not_the_order_in_time(self):
        assert hs.next_anchor(at(2026, 12, 5, 10), ("21:00", "14:00", "07:00")) == (
            1, at(2026, 12, 5, 14))

    def test_a_single_anchor(self):
        assert hs.next_anchor(at(2026, 12, 5, 10), ("07:00",)) == (0, at(2026, 12, 6, 7))

    def test_the_night_the_clocks_go_forward(self):
        # 28 Mar 21:30 GMT: the next anchor is 07:00 BST, 8.5 h later in real time.
        idx, moment = hs.next_anchor(at(2026, 3, 28, 21, 30), ANCHORS)
        assert idx == 0 and moment == at(2026, 3, 29, 7)
        assert moment.timestamp() - at(2026, 3, 28, 21, 30).timestamp() == 8.5 * 3600
        assert moment.utcoffset() == timedelta(hours=1)

    def test_the_night_the_clocks_go_back(self):
        idx, moment = hs.next_anchor(at(2026, 10, 24, 21, 30), ANCHORS)
        assert idx == 0 and moment == at(2026, 10, 25, 7)
        assert moment.timestamp() - at(2026, 10, 24, 21, 30).timestamp() == 10.5 * 3600

    def test_on_the_day_the_clocks_change(self):
        assert hs.next_anchor(at(2026, 3, 29, 8), ANCHORS) == (1, at(2026, 3, 29, 14))
        assert hs.next_anchor(at(2026, 10, 25, 8), ANCHORS) == (1, at(2026, 10, 25, 14))

    def test_in_the_repeated_hour(self):
        first = datetime(2026, 10, 25, 1, 30, tzinfo=LONDON)                      # BST
        second = datetime(2026, 10, 25, 1, 30, fold=1, tzinfo=LONDON)             # GMT
        assert first.timestamp() < second.timestamp()
        assert hs.next_anchor(second, ANCHORS) == (0, at(2026, 10, 25, 7))
        assert hs.next_anchor(first, ANCHORS) == (0, at(2026, 10, 25, 7))

    def test_utc_now_given_in_another_zone_is_placed_by_its_own_zone(self):
        now = datetime(2026, 12, 5, 10, tzinfo=timezone(timedelta(hours=2)))
        assert hs.next_anchor(now, ANCHORS)[1] == datetime(
            2026, 12, 5, 14, tzinfo=timezone(timedelta(hours=2)))

    def test_a_naive_time_is_refused(self):
        with pytest.raises(ValueError):
            hs.next_anchor(datetime(2026, 12, 5, 10), ANCHORS)

    def test_no_anchors_is_refused(self):
        with pytest.raises(ValueError):
            hs.next_anchor(at(2026, 12, 5, 10), ())

    def test_a_bad_anchor_is_refused(self):
        with pytest.raises(ValueError):
            hs.next_anchor(at(2026, 12, 5, 10), ("07:00", "nonsense"))


class TestEarlyWindow:
    ANCHOR = at(2026, 12, 5, 7)

    def test_the_edges(self):
        w = 3600.0
        assert hs.in_early_window(self.ANCHOR - timedelta(seconds=w), self.ANCHOR, w)      # opens
        assert not hs.in_early_window(self.ANCHOR - timedelta(seconds=w + 1), self.ANCHOR, w)
        assert hs.in_early_window(self.ANCHOR - timedelta(seconds=w - 1), self.ANCHOR, w)
        assert hs.in_early_window(self.ANCHOR, self.ANCHOR, w)                             # the anchor
        assert not hs.in_early_window(self.ANCHOR + timedelta(seconds=1), self.ANCHOR, w)

    def test_the_middle_of_the_window(self):
        assert hs.in_early_window(at(2026, 12, 5, 6, 30), self.ANCHOR, 3600.0)

    def test_a_configured_window(self):
        assert hs.in_early_window(at(2026, 12, 5, 6, 40), self.ANCHOR, 1199.0) is False
        assert hs.in_early_window(at(2026, 12, 5, 6, 40), self.ANCHOR, 1200.0) is True

    def test_no_early_window_is_the_anchor_alone(self):
        assert hs.in_early_window(self.ANCHOR, self.ANCHOR, 0.0)
        assert not hs.in_early_window(self.ANCHOR - timedelta(seconds=1), self.ANCHOR, 0.0)

    @pytest.mark.parametrize("window", [-1.0, math.nan, -math.inf])
    def test_a_window_that_is_not_a_length_is_closed(self, window):
        assert not hs.in_early_window(self.ANCHOR, self.ANCHOR, window)

    def test_across_the_clocks_going_forward(self):
        # 29 Mar 07:00 BST is 06:00 UTC: the hour before it is 05:00-06:00 UTC,
        # 05:00-06:00 GMT of the wall clock before the change would be wrong.
        anchor = at(2026, 3, 29, 7)
        assert hs.in_early_window(datetime(2026, 3, 29, 5, 30, tzinfo=UTC), anchor, 3600.0)
        assert not hs.in_early_window(datetime(2026, 3, 29, 4, 30, tzinfo=UTC), anchor, 3600.0)

    def test_the_window_may_cross_midnight(self):
        anchor = at(2026, 12, 6, 0, 30)
        assert hs.in_early_window(at(2026, 12, 5, 23, 40), anchor, 3600.0)


class TestAnchorCovered:
    ANCHOR = at(2026, 12, 5, 14)

    def covered(self, minutes_before, window=5400.0):
        return hs.anchor_covered(self.ANCHOR, ts(self.ANCHOR) - minutes_before * 60.0, window)

    def test_covered_at_89_minutes(self):
        assert self.covered(89)

    def test_not_covered_at_91_minutes(self):
        assert not self.covered(91)

    def test_covered_on_the_edge_of_the_window(self):
        assert self.covered(90)
        assert not hs.anchor_covered(self.ANCHOR, ts(self.ANCHOR) - 5400.5, 5400.0)

    def test_a_reheat_at_the_anchor_itself_covers_it(self):
        assert self.covered(0)

    def test_a_reheat_after_the_anchor_covers_nothing(self):
        assert not hs.anchor_covered(self.ANCHOR, ts(self.ANCHOR) + 1.0, 5400.0)

    def test_no_reheat_covers_nothing(self):
        assert not hs.anchor_covered(self.ANCHOR, None, 5400.0)

    @pytest.mark.parametrize("last", [math.nan, math.inf, -math.inf])
    def test_a_time_that_is_not_a_time_covers_nothing(self, last):
        assert not hs.anchor_covered(self.ANCHOR, last, 5400.0)

    @pytest.mark.parametrize("window", [-1.0, math.nan])
    def test_a_window_that_is_not_a_length_covers_nothing(self, window):
        assert not self.covered(10, window)

    def test_the_configured_window(self):
        assert self.covered(60, window=3600.0)
        assert not self.covered(61, window=3600.0)

    def test_the_default_skip_window_is_90_minutes(self):
        assert CFG.skip_window_s == 5400.0
        assert hs.anchor_covered(self.ANCHOR, ts(self.ANCHOR) - 89 * 60, CFG.skip_window_s)
        assert not hs.anchor_covered(self.ANCHOR, ts(self.ANCHOR) - 91 * 60, CFG.skip_window_s)


# 2026-12-06 is a Sunday; the full cycle runs on Sundays at anchor 0.
SUNDAY = at(2026, 12, 6, 6, 40)
LAST_SUNDAY = at(2026, 11, 29, 8, 5)


class TestFullCycleDue:
    def due(self, now, index=0, last=ts(LAST_SUNDAY), pending=False, cfg=CFG):
        return hs.full_cycle_due(now, index, last, cfg, pending)

    def test_due_on_its_weekday_at_its_anchor_a_week_after_the_last(self):
        # The last cycle finished 6 days 22.5 hours before: due by the calendar.
        assert self.due(SUNDAY)

    def test_not_on_another_anchor_that_day(self):
        assert not self.due(at(2026, 12, 6, 13, 40), index=1)
        assert not self.due(at(2026, 12, 6, 20, 40), index=2)

    def test_not_on_another_weekday(self):
        # Interval 1 and no overdue: only the weekday is left to say no.
        cfg = parameters.HotWaterConfig(full_cycle_interval_days=1,
                                        full_cycle_overdue_grace_days=30)
        for day in (30, 1, 2, 3, 4, 5):               # Mon 30 Nov .. Sat 5 Dec
            month = 11 if day == 30 else 12
            assert not self.due(at(2026, month, day, 6, 40), cfg=cfg), day
        assert self.due(SUNDAY, cfg=cfg)

    def test_not_before_the_interval_has_passed(self):
        assert not self.due(SUNDAY, last=ts(at(2026, 12, 3, 9)))       # 3 days
        assert not self.due(SUNDAY, last=ts(at(2026, 12, 6, 0, 10)))   # earlier today

    def test_the_first_ever_cycle_is_due_on_its_weekday(self):
        assert self.due(SUNDAY, last=None)
        assert not self.due(at(2026, 12, 5, 6, 40), last=None)         # a Saturday

    def test_the_interval_is_the_configurations(self):
        cfg = parameters.HotWaterConfig(full_cycle_interval_days=14)
        assert not self.due(SUNDAY, cfg=cfg)                            # 7 days
        assert self.due(at(2026, 12, 13, 6, 40), cfg=cfg)               # 14 days

    def test_the_weekday_and_anchor_are_the_configurations(self):
        cfg = parameters.HotWaterConfig(full_cycle_weekday=2, full_cycle_anchor=1)
        last = ts(at(2026, 11, 25, 15))
        assert self.due(at(2026, 12, 2, 13, 40), index=1, last=last, cfg=cfg)
        assert not self.due(at(2026, 12, 2, 6, 40), index=0, last=last, cfg=cfg)
        assert not self.due(at(2026, 12, 6, 13, 40), index=1, last=ts(at(2026, 11, 29, 15)),
                            cfg=cfg)

    def test_a_pending_cycle_makes_the_next_run_of_any_kind_the_full_cycle(self):
        for index in (0, 1, 2, -1, 7):
            assert self.due(at(2026, 12, 3, 13, 40), index=index, pending=True)

    def test_an_overdue_cycle_makes_the_next_run_of_any_kind_the_full_cycle(self):
        last = ts(at(2026, 11, 26, 8))                  # a Thursday
        now = at(2026, 12, 5, 13, 40)                   # 9 days later, a Saturday
        assert self.due(now, index=1, last=last)
        assert self.due(now, index=-1, last=last)

    def test_not_overdue_a_day_early_so_nothing_else_is_a_full_cycle(self):
        last = ts(at(2026, 11, 27, 8))
        assert not self.due(at(2026, 12, 5, 13, 40), index=1, last=last)    # 8 days

    def test_the_weekday_is_the_anchors_for_an_early_run_before_midnight(self):
        cfg = parameters.HotWaterConfig(anchors=("00:30", "14:00", "21:00"),
                                        full_cycle_weekday=6, full_cycle_anchor=0)
        saturday_late = at(2026, 12, 5, 23, 40)         # early run for Sunday 00:30
        assert hs.full_cycle_due(saturday_late, 0, ts(LAST_SUNDAY), cfg, False)
        sunday_late = at(2026, 12, 6, 23, 40)           # early run for Monday 00:30
        assert not hs.full_cycle_due(sunday_late, 0, ts(LAST_SUNDAY), cfg, False)

    def test_a_late_start_after_the_anchor_is_still_that_day(self):
        assert self.due(at(2026, 12, 6, 7, 20))

    def test_the_weekly_cycle_on_the_clocks_going_forward(self):
        # Sun 29 Mar 2026 (23-hour day): last cycle Sun 22 Mar.
        assert self.due(at(2026, 3, 29, 6, 40), last=ts(at(2026, 3, 22, 8, 5)))

    def test_the_weekly_cycle_on_the_clocks_going_back(self):
        assert self.due(at(2026, 10, 25, 6, 40), last=ts(at(2026, 10, 18, 8, 5)))

    def test_a_last_cycle_in_the_future_is_not_due_and_not_overdue(self):
        future = ts(SUNDAY + timedelta(days=3))
        assert not self.due(SUNDAY, last=future)

    @pytest.mark.parametrize("last", [math.nan, math.inf, -math.inf, 1e30])
    def test_a_last_cycle_time_that_cannot_be_read_counts_as_none_yet(self, last):
        assert self.due(SUNDAY, last=last)
        assert not self.due(at(2026, 12, 5, 6, 40), last=last)

    def test_a_naive_time_is_never_the_scheduled_cycle(self):
        assert not hs.full_cycle_due(datetime(2026, 12, 6, 6, 40), 0, None, CFG, False)


class TestFullCycleOverdue:
    def overdue(self, days, cfg=CFG, hour=13):
        last = at(2026, 11, 20, 8, 5)
        return hs.full_cycle_overdue(at(2026, 11, 20, hour) + timedelta(days=days), ts(last), cfg)

    def test_after_interval_plus_two_days(self):
        assert not self.overdue(8)
        assert self.overdue(9)
        assert self.overdue(30)

    def test_it_counts_calendar_days_not_hours(self):
        # The cycle finished at 08:05 on the 20th.  Late on the 28th it is
        # 8 days 15 hours old, day 8; just after midnight it is day 9 though
        # only 8 days 16 hours have passed.
        last = ts(at(2026, 11, 20, 8, 5))
        assert not hs.full_cycle_overdue(at(2026, 11, 28, 23, 59), last, CFG)
        assert hs.full_cycle_overdue(at(2026, 11, 29, 0, 1), last, CFG)

    def test_never_done_is_not_overdue(self):
        assert not hs.full_cycle_overdue(SUNDAY, None, CFG)

    def test_the_grace_and_interval_are_the_configurations(self):
        cfg = parameters.HotWaterConfig(full_cycle_interval_days=3, full_cycle_overdue_grace_days=0)
        assert not self.overdue(2, cfg)
        assert self.overdue(3, cfg)

    def test_a_cycle_dated_after_now_is_not_overdue(self):
        assert not hs.full_cycle_overdue(SUNDAY, ts(SUNDAY + timedelta(days=30)), CFG)

    @pytest.mark.parametrize("last", [math.nan, math.inf, 1e30])
    def test_a_time_that_cannot_be_read_is_not_overdue(self, last):
        assert not hs.full_cycle_overdue(SUNDAY, last, CFG)

    def test_across_the_clocks_changing_the_day_count_is_the_calendars(self):
        last = at(2026, 3, 20, 23, 30)
        assert hs.full_cycle_overdue(at(2026, 3, 29, 0, 10), ts(last), CFG)        # 9 days
        assert not hs.full_cycle_overdue(at(2026, 3, 28, 23, 50), ts(last), CFG)   # 8 days


class TestNextFullCycle:
    """The display time of the next weekly full cycle."""

    def test_the_first_sunday_anchor_after_now(self):
        now = at(2026, 12, 5, 10, 0)                       # a Saturday
        got = hs.next_full_cycle(now, None, CFG, False)
        assert got == at(2026, 12, 6, 7, 0)

    def test_today_counts_before_the_anchor_but_not_after(self):
        before = hs.next_full_cycle(at(2026, 12, 6, 6, 0), None, CFG, False)
        after = hs.next_full_cycle(at(2026, 12, 6, 7, 30), None, CFG, False)
        assert before == at(2026, 12, 6, 7, 0)
        assert after == at(2026, 12, 13, 7, 0)

    def test_the_interval_since_the_last_cycle_is_kept(self):
        last = ts(at(2026, 12, 6, 7, 40))
        got = hs.next_full_cycle(at(2026, 12, 7, 9, 0), last, CFG, False)
        assert got == at(2026, 12, 13, 7, 0)
        long = parameters.HotWaterConfig(full_cycle_interval_days=14)
        assert hs.next_full_cycle(at(2026, 12, 7, 9, 0), last, long, False) == at(2026, 12, 20, 7, 0)

    def test_a_pending_cycle_is_the_next_run_of_any_kind(self):
        now = at(2026, 12, 8, 9, 0)
        nxt = ts(at(2026, 12, 8, 14, 0))
        assert hs.next_full_cycle(now, None, CFG, True, nxt) == at(2026, 12, 8, 14, 0)
        assert hs.next_full_cycle(now, None, CFG, True, None) is None
        assert hs.next_full_cycle(now, None, CFG, True, math.nan) is None

    def test_an_overdue_cycle_is_the_next_run_too(self):
        last = ts(at(2026, 11, 1, 8, 0))
        nxt = ts(at(2026, 12, 8, 14, 0))
        assert hs.next_full_cycle(at(2026, 12, 8, 9, 0), last, CFG, False, nxt) == at(
            2026, 12, 8, 14, 0)

    def test_the_weekday_and_the_anchor_follow_the_config(self):
        cfg = parameters.HotWaterConfig(full_cycle_weekday=5, full_cycle_anchor=2)
        assert hs.next_full_cycle(at(2026, 12, 7, 9, 0), None, cfg, False) == at(
            2026, 12, 12, 21, 0)

    def test_a_naive_time_or_a_bad_anchor_index_gives_none(self):
        assert hs.next_full_cycle(datetime(2026, 12, 5, 10, 0), None, CFG, False) is None
        bad = parameters.HotWaterConfig(full_cycle_anchor=7)
        assert hs.next_full_cycle(at(2026, 12, 5, 10, 0), None, bad, False) is None

    def test_it_follows_local_time_across_the_clock_change(self):
        got = hs.next_full_cycle(at(2027, 3, 27, 12, 0), None, CFG, False)
        assert got == at(2027, 3, 28, 7, 0)
        assert got.utcoffset() == timedelta(hours=1)
