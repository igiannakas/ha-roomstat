"""
Hot water schedule helpers: anchors, the early window, skipping and the
weekly full cycle.  HA-free: this module imports only parameters.py.

The hot water controller reheats the cylinder at three daily anchors (07:00,
14:00, 21:00 by default, local time).  Section 4 of the hot water design has
the rules; this module holds the calendar part of them, so the controller can
stay free of clocks and time zones.

- An anchor is a local time of day.  ``anchor_datetimes`` puts it on a date in
  a time zone: on a day the clocks change an anchor still falls at its local
  time, and the day is 23 or 25 hours long.  A local time that does not exist
  (the hour the clocks skip) is the same instant moved on by the gap; one that
  happens twice is its first.
- A run may start up to an hour early, on a room load, and never later than
  its anchor (``in_early_window``).
- No run if another reheat ended in the 90 minutes before the anchor
  (``anchor_covered``): 4 Dec 2026, a joint burn at 19:28 had already stored
  what the 21:00 window would have.
- The weekly full cycle (``full_cycle_due``) goes to 59-60 °C once a week
  (HSE guidance: store at 60 °C or above; the cylinder sits at 52-55 °C after
  each everyday run, so it is the owner's decision, see section 4.4).  It is
  due on its weekday at its anchor once the interval has passed since the last
  completed cycle, counted in calendar days: a cycle completed at 08:00
  last Sunday is due again on this Sunday's 07:00 run, which is 6 days 23
  hours later.  One that was missed or interrupted stays pending, and so does
  one that is overdue (the interval and two days since the last completed
  cycle): the next run of any kind becomes the full cycle.
"""
from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, timedelta, tzinfo

from .parameters import HotWaterConfig

_ANCHOR = re.compile(r"^\s*([0-9]{1,2}):([0-9]{2})\s*$")


def parse_anchor(text: str) -> tuple[int, int]:
    """(hour, minute) of ``"HH:MM"`` (24-hour); ValueError for anything else."""
    if not isinstance(text, str):
        raise ValueError(f"an anchor is a time as HH:MM, not {text!r}")
    found = _ANCHOR.match(text)
    if found is None:
        raise ValueError(f"{text!r} is not a time as HH:MM")
    hour, minute = int(found.group(1)), int(found.group(2))
    if hour > 23 or minute > 59:
        raise ValueError(f"{text!r} is not a time of day")
    return hour, minute


def _on(day: date, hour: int, minute: int, tz: tzinfo) -> datetime:
    naive = datetime(day.year, day.month, day.day, hour, minute)
    local = naive.replace(tzinfo=tz)
    # A local time inside the skipped hour reads back as a different wall
    # time: the instant with the old offset, which is the right one after the
    # gap.
    back = local.astimezone(UTC).astimezone(tz)
    if back.replace(tzinfo=None) != naive:
        return back
    return local


def anchor_datetimes(day: date, anchors: tuple[str, ...], tz: tzinfo) -> list[datetime]:
    """The anchors on ``day`` as aware datetimes in ``tz``, in the order given."""
    return [_on(day, *parse_anchor(text), tz) for text in anchors]


def next_anchor(now: datetime, anchors: tuple[str, ...]) -> tuple[int, datetime]:
    """(index, time) of the first anchor at or after ``now``.

    ``now`` is aware and in local time; its time zone and date place the
    anchors.  At the very second of an anchor it is still the next one: a run
    that starts at its anchor starts then, never later.  ValueError for a
    naive ``now`` or no anchors.
    """
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")
    if not anchors:
        raise ValueError("no anchors")
    best: tuple[int, datetime] | None = None
    for offset in (0, 1):
        day = now.date() + timedelta(days=offset)
        for index, moment in enumerate(anchor_datetimes(day, anchors, now.tzinfo)):
            # Instants, not wall times: two datetimes of the same zone compare
            # by their wall clock, which is wrong across a change of the clocks.
            if moment.timestamp() >= now.timestamp() and (
                    best is None or moment.timestamp() < best[1].timestamp()):
                best = (index, moment)
    if best is None:   # unreachable: tomorrow's anchors are all after now
        raise ValueError("no anchor ahead")
    return best


def in_early_window(now: datetime, anchor: datetime, early_window_s: float) -> bool:
    """``now`` is within ``early_window_s`` before ``anchor``, the anchor
    itself included (a run never starts later than its anchor)."""
    if not math.isfinite(early_window_s) or early_window_s < 0:
        return False
    # Instants: see next_anchor.
    return anchor.timestamp() - early_window_s <= now.timestamp() <= anchor.timestamp()


def anchor_covered(anchor: datetime, last_reheat_ts: float | None,
                   skip_window_s: float) -> bool:
    """Another run ended at a cut-out or efficient stop in the
    ``skip_window_s`` before the anchor (90 min): no run is needed.

    A reheat after the anchor, or none, covers nothing.
    """
    if last_reheat_ts is None or not math.isfinite(last_reheat_ts):
        return False
    if not math.isfinite(skip_window_s) or skip_window_s < 0:
        return False
    before = anchor.timestamp() - last_reheat_ts
    return 0.0 <= before <= skip_window_s


def _days_since(now: datetime, last_full_ts: float | None, day: date | None = None) -> int | None:
    """Calendar days from the day of the last full cycle to ``day`` (default:
    today), in ``now``'s zone; None when there is no usable time."""
    if last_full_ts is None or not math.isfinite(last_full_ts) or now.tzinfo is None:
        return None
    try:
        last = datetime.fromtimestamp(last_full_ts, tz=now.tzinfo)
    except (OverflowError, OSError, ValueError):
        return None
    return ((day or now.date()) - last.date()).days


def full_cycle_overdue(now: datetime, last_full_ts: float | None, cfg: HotWaterConfig) -> bool:
    """The last completed full cycle is ``full_cycle_interval_days`` plus
    ``full_cycle_overdue_grace_days`` or more calendar days old.

    A cycle never completed is not overdue (the first one comes on its
    weekday), and neither is one dated after today (the clock went back).
    """
    days = _days_since(now, last_full_ts)
    if days is None:
        return False
    return days >= cfg.full_cycle_interval_days + cfg.full_cycle_overdue_grace_days


def _anchor_day(now: datetime, anchor_index: int, cfg: HotWaterConfig) -> date | None:
    """The date of the anchor ``anchor_index`` that a run starting now belongs
    to: the nearest one, so an early run just before midnight is the next
    day's."""
    if not 0 <= anchor_index < len(cfg.anchors) or now.tzinfo is None:
        return None
    text = cfg.anchors[anchor_index]
    nearest: tuple[float, date] | None = None
    for offset in (-1, 0, 1):
        day = now.date() + timedelta(days=offset)
        moment = _on(day, *parse_anchor(text), now.tzinfo)
        distance = abs(moment.timestamp() - now.timestamp())
        if nearest is None or distance < nearest[0]:
            nearest = (distance, day)
    return nearest[1] if nearest else None


def full_cycle_due(now: datetime, anchor_index: int, last_full_ts: float | None,
                   cfg: HotWaterConfig, pending: bool) -> bool:
    """Should the run starting now, for anchor ``anchor_index``, be the full cycle?

    Yes when one is pending (missed or interrupted) or overdue: the next run
    of any kind, whatever its index.  Otherwise on ``full_cycle_weekday`` at
    anchor ``full_cycle_anchor``, once ``full_cycle_interval_days`` calendar
    days have passed since the last completed cycle (or none has, or its time
    cannot be read), counted to the anchor's day.
    The weekday is the anchor's own: an early run just before midnight for an
    anchor after it counts for the next day.
    """
    if pending or full_cycle_overdue(now, last_full_ts, cfg):
        return True
    if anchor_index != cfg.full_cycle_anchor:
        return False
    day = _anchor_day(now, anchor_index, cfg)
    if day is None or day.weekday() != cfg.full_cycle_weekday:
        return False
    days = _days_since(now, last_full_ts, day)
    if days is None:    # none completed yet, or a time that cannot be used
        return True
    return days >= cfg.full_cycle_interval_days


def next_full_cycle(now: datetime, last_full_ts: float | None, cfg: HotWaterConfig,
                    pending: bool, next_run_ts: float | None = None) -> datetime | None:
    """When the next full cycle is due, for display (``now`` aware, local).

    A pending or overdue cycle is the next run of any kind (``next_run_ts``,
    the controller's next anchor, when it is known).  Otherwise the first
    ``full_cycle_weekday`` at the ``full_cycle_anchor`` run, after ``now``,
    that is ``full_cycle_interval_days`` or more calendar days after the last
    completed cycle (or any, when none completed).  None when no such time
    lies within the next 4 weeks, or ``now`` is naive.
    """
    if now.tzinfo is None:
        return None
    if pending or full_cycle_overdue(now, last_full_ts, cfg):
        if next_run_ts is None or not math.isfinite(next_run_ts):
            return None
        return datetime.fromtimestamp(next_run_ts, tz=now.tzinfo)
    if not 0 <= cfg.full_cycle_anchor < len(cfg.anchors):
        return None
    hour, minute = parse_anchor(cfg.anchors[cfg.full_cycle_anchor])
    for offset in range(0, 29):
        day = now.date() + timedelta(days=offset)
        if day.weekday() != cfg.full_cycle_weekday:
            continue
        moment = _on(day, hour, minute, now.tzinfo)
        if moment.timestamp() < now.timestamp():
            continue
        days = _days_since(now, last_full_ts, day)
        if days is None or days >= cfg.full_cycle_interval_days:
            return moment
    return None
