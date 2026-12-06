"""The comfort state's day: how long today a room was too cold, too warm or
warming up, and how many top-ups (2.28.2).

HA-free, like comfort.py.  The climate entity (climate_comfort.py) feeds
:class:`ComfortDay` at the end of every regulation cycle, after the comfort
state, and four sensors per room show it: the hours today in ``too_cold``,
``too_warm`` and ``warming_up``, and the top-ups today.

The owner (6 Dec 2026, 11:25), of the 16 helpers his Heating insights
dashboard still needed outside Roomstat (three history_stats per room on
the comfort sensor, one counting the regulation mode's ``hold``): "Any
chance we can incorporate these into the custom module so I have a cleaner
HA install?"

The rule.

- **Time** comes from the evaluations: the interval between two belongs to
  the state the earlier one left.  An evaluation that did not judge the
  room (no reading yet, a held reading) leaves that state as it was, so its
  interval counts to it.
- **A long gap counts nothing**: an interval longer than ``gap_max_s``
  (600 s, ``RegulationConfig.cycle_watchdog_s``) is not counted, to any
  state: nobody judged the room then (Home Assistant down, cycles
  stalled).  A clock that went back adds nothing for that step (the
  interval is negative); the next interval counts from the new time.
- **The day** is Home Assistant's local day (its time zone; a DST day has
  23 or 25 hours).  The counters belong to the local day of the latest
  evaluation: whenever that day differs from the counters' day, earlier or
  later (midnight passing, a clock set back over midnight, a change of
  time zone), the counters start at zero for it.  Only an interval forward
  in time is split at the local midnights it spans, its share on the new
  day counted; the share before midnight belongs to a day that is over and
  is never shown.  Read at any moment (:meth:`value`), the counters of
  another day than the current one read zero, so nothing written after
  midnight shows yesterday's total as today's, whether a cycle has run yet
  or not.
- **Top-ups** are counted as the caller says (it has the modes; see
  ``climate_comfort``), on the day of the evaluation that made one.
- **The cycle's start** (``reset_ts``, the sensors' ``last_reset``): the
  instant the counters' day began, the start of their local day in the
  time zone in force when they started at zero.  It is kept, not
  recomputed, while the date stays the same, so a change of time zone that
  keeps the date carries the cycle on.  :meth:`last_reset_ts` gives it, or
  the current day's start while the counters' day is another, and never one
  earlier than it has given before (``floor_ts``): a day that goes back (a
  clock set back over midnight, a zone further west) shows the later
  start, so Home Assistant's statistics read its 0 as that cycle going
  down, not as the earlier day's cycle falling by its whole total.
- **A save** (:meth:`restore`) follows the same rule: the counters are
  taken back only on the local day they belong to, the floor always.  Each
  field is checked: a counter that is not a finite number of seconds
  within a day's length (25 h, the longest local day, plus the gap bound)
  starts at zero, and so does a top-up count that is not a whole number
  within one per minute of such a day; a cycle start that is not an
  instant within 26 h of the saved day's start in the current zone (or
  none, a save of an earlier build) is that day's start; a floor that is
  not an instant, or is more than 25 h ahead, is none.  Nothing in a save
  can raise.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Mapping
from typing import Any

from .comfort import TOO_COLD, TOO_WARM, WARMING_UP

# The states counted (their names are the sensors' and the save's keys).
COUNTED: tuple[str, ...] = (TOO_COLD, TOO_WARM, WARMING_UP)
TOP_UPS = "top_ups"

# An interval longer than this is not counted (the regulation's cycle
# watchdog, RegulationConfig.cycle_watchdog_s; a test keeps them equal).
GAP_MAX_S = 600.0

# The longest local day (a DST day of 25 h): a saved counter above it, plus
# the gap bound, is not a day's count.
LONGEST_DAY_S = 25 * 3600.0
_MAX_SAVED_S = LONGEST_DAY_S + GAP_MAX_S
# At most one top-up per regulation cycle (60 s) of the longest day.
MAX_TOP_UPS = int(LONGEST_DAY_S // 60)
# A day's start in any zone is within 26 h of its start in another (UTC-12
# to UTC+14).
_ZONE_SPREAD_S = 26 * 3600.0


def _finite(value: Any) -> float | None:
    """A finite float, or None (a bool, a string, NaN, inf, or an integer
    too large for a float)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


class ComfortDay:
    """Today's comfort counters for one room (see the module docstring)."""

    def __init__(self, tz: datetime.tzinfo, gap_max_s: float = GAP_MAX_S) -> None:
        self.tz = tz
        self.gap_max_s = gap_max_s
        self.reset()

    def reset(self) -> None:
        """Forget everything: nothing counted, no day yet."""
        self.day: datetime.date | None = None
        self.seconds: dict[str, float] = dict.fromkeys(COUNTED, 0.0)
        self.top_ups = 0
        # The previous evaluation: when, and the state it left.
        self.last_ts: float | None = None
        self.last_state: str | None = None
        # The instant the counters' day began, and the latest last_reset
        # given (see the module docstring).
        self.reset_ts: float | None = None
        self.floor_ts: float | None = None

    # -- the calendar ------------------------------------------------------
    def day_of(self, ts: float) -> datetime.date:
        """Home Assistant's local date at ``ts``."""
        return datetime.datetime.fromtimestamp(ts, self.tz).date()

    def day_start(self, day: datetime.date) -> float:
        """The instant ``day`` starts: local midnight.  With Home
        Assistant's zoneinfo time zones (PEP 495, ``fold`` 0) a midnight a
        DST change skips reads as the change itself, and one it repeats as
        its first occurrence: either way the day's first instant."""
        return datetime.datetime(day.year, day.month, day.day, tzinfo=self.tz).timestamp()

    def seconds_to_midnight(self, now: float) -> float:
        """Seconds from ``now`` to the end of its local day."""
        return self.day_start(self.day_of(now) + datetime.timedelta(days=1)) - now

    # -- counting ------------------------------------------------------------
    def update(self, now: float, state: str | None, *, top_up: bool = False) -> None:
        """Count the interval since the previous evaluation to the state it
        left, add a top-up if told, and remember ``state`` from ``now``.
        Nothing is changed unless the whole update succeeds."""
        if not math.isfinite(now):
            raise ValueError(f"not a time: {now!r}")
        day_now = self.day_of(now)
        if self.day == day_now:
            seconds, top_ups = dict(self.seconds), self.top_ups
            reset_ts = self.reset_ts
        else:
            # A new day, later or earlier: start at zero, the cycle from
            # the day's start in the zone in force now.
            seconds, top_ups = dict.fromkeys(COUNTED, 0.0), 0
            reset_ts = self.day_start(day_now)

        last = self.last_ts
        if (
            last is not None
            and self.last_state in COUNTED
            and 0.0 < now - last <= self.gap_max_s
        ):
            # Forward in time: split at each local midnight the interval
            # spans, and count the share on the current day.
            start = last
            while start < now:
                piece_day = self.day_of(start)
                end = min(now, self.day_start(piece_day + datetime.timedelta(days=1)))
                if end <= start:  # never loop on a calendar oddity
                    break
                if piece_day == day_now:
                    seconds[self.last_state] += end - start
                start = end

        if top_up:
            top_ups += 1

        self.day, self.seconds, self.top_ups = day_now, seconds, top_ups
        self.reset_ts = reset_ts
        self.last_ts, self.last_state = now, state

    # -- reading -------------------------------------------------------------
    def value(self, key: str, now: float) -> float | int:
        """Today's hours in ``key`` (a counted state) or top-ups
        (``top_ups``); zero before anything was counted and whenever the
        counters' day is not the current one."""
        if key != TOP_UPS and key not in COUNTED:
            raise KeyError(key)
        if self.day is None or self.day_of(now) != self.day:
            return 0
        if key == TOP_UPS:
            return self.top_ups
        return self.seconds[key] / 3600.0

    def last_reset_ts(self, now: float) -> float:
        """The ``last_reset`` (an instant) of the values shown at ``now``:
        the cycle's start while the counters' day is the current one, else
        the current day's start (their values read 0); never earlier than
        one given before (it raises the floor)."""
        today = self.day_of(now)
        if self.day == today:
            reset = self.reset_ts
        else:
            reset = self.day_start(today)
        if self.floor_ts is not None and self.floor_ts > reset:
            return self.floor_ts
        self.floor_ts = reset
        return reset

    def counting(self, key: str) -> bool:
        """Whether ``key``'s counter is running (its state is held now)."""
        return key in COUNTED and self.last_state == key

    # -- persistence -----------------------------------------------------------
    def to_dict(self) -> dict[str, Any] | None:
        """For the restore-state extra data (None before the first update)."""
        if self.day is None:
            return None
        return {
            "day": self.day.isoformat(),
            "seconds": dict(self.seconds),
            "top_ups": self.top_ups,
            "last_ts": self.last_ts,
            "last_state": self.last_state,
            "reset_ts": self.reset_ts,
            "floor_ts": self.floor_ts,
        }

    def restore(self, data: Any, now: float) -> bool:
        """Take a save back when it belongs to the current local day; one of
        another day (earlier or later), one without a readable day, or none
        (2.28.1) leaves the counters at zero.  The floor is taken back
        whatever the day (a save of a day ahead after a clock set back is
        exactly when it matters).  False when the counters were not taken
        back.  A field that is not right starts at zero (a counter, the
        top-ups), as unknown (the last evaluation, the floor) or as the
        day's start (the cycle's); nothing raises.  The interval since the
        save counts as any other: the gap bound applies, so a restart of
        more than 10 min adds nothing."""
        self.reset()
        if not isinstance(data, Mapping):
            return False
        floor = _finite(data.get("floor_ts"))
        if floor is not None and floor <= now + LONGEST_DAY_S:
            self.floor_ts = floor
        raw_day = data.get("day")
        if not isinstance(raw_day, str):
            return False
        try:
            day = datetime.date.fromisoformat(raw_day)
        except ValueError:
            return False
        if day != self.day_of(now):
            return False
        raw = data.get("seconds")
        if not isinstance(raw, Mapping):
            raw = {}
        seconds: dict[str, float] = {}
        for key in COUNTED:
            value = _finite(raw.get(key))
            seconds[key] = value if value is not None and 0.0 <= value <= _MAX_SAVED_S else 0.0
        top_ups = data.get("top_ups")
        if (
            isinstance(top_ups, bool)
            or not isinstance(top_ups, int)
            or not 0 <= top_ups <= MAX_TOP_UPS
        ):
            top_ups = 0
        last_state = data.get("last_state")
        last_ts = _finite(data.get("last_ts"))
        if last_ts is None or last_ts > now or not (
            last_state is None or isinstance(last_state, str)
        ):
            last_ts, last_state = None, None
        start = self.day_start(day)
        reset_ts = _finite(data.get("reset_ts"))
        if reset_ts is None or abs(reset_ts - start) > _ZONE_SPREAD_S or reset_ts > now:
            reset_ts = start
        self.day, self.seconds, self.top_ups = day, seconds, top_ups
        self.reset_ts = reset_ts
        self.last_ts, self.last_state = last_ts, last_state
        return True
