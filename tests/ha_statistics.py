"""A transcription of Home Assistant 2026.11.0's long-term statistics for a
sensor with a ``sum`` (a helper for tests, not a test module).

- ``components/sensor/recorder.py`` ``compile_statistics``, lines 770-871:
  for state class ``total`` a ``last_reset`` (compared in UTC, lines
  555-568) different from the last one compiled starts a new cycle whose
  first value counts in full; otherwise the sum follows the state up and
  down.  For ``total_increasing`` a value under 0.9 x the previous is a
  meter reset (``reset_detected``, 524-552).
- Each 5-min period is compiled once (``recorder/statistics.py`` 768-770),
  when the wall clock is 12 s past its end, from the rows recorded by then;
  its start state is the latest row before it (``include_start_time_state``,
  ``sensor/recorder.py`` 598-605), rows ordered by their time (ties in the
  order written).  A clock set back writes rows into periods already
  compiled.
- A row is recorded when the state or ``last_reset`` changes.
- A day's ``change`` is the last sum in the day minus the last sum before it
  (``recorder/statistics.py`` ``_augment_result_with_change``), the day
  bucketed in the zone the statistics are read in.
"""
from __future__ import annotations

import datetime
import math

TOTAL, TOTAL_INCREASING = "total", "total_increasing"
SETTLE_S = 12.0


def _utc_iso(last_reset: datetime.datetime | None) -> str | None:
    return None if last_reset is None else last_reset.astimezone(datetime.UTC).isoformat()


class Recorder:
    """One sensor's recorded rows and its 5-min statistics."""

    def __init__(self, state_class: str = TOTAL) -> None:
        self.state_class = state_class
        self.rows: list[tuple[float, object, str | None]] = []
        self.compiled: dict[float, tuple[float, float, str | None]] = {}
        self._last_key: object = object()
        self._next: float | None = None

    def write(self, wall: float, value, last_reset, available: bool = True) -> None:
        """A state write at wall time ``wall``."""
        self.tick(wall)
        state = "unavailable" if not available else (
            "unknown" if value is None else float(value))
        reset = _utc_iso(last_reset) if isinstance(state, float) else None
        if (state, reset) != self._last_key:
            self._last_key = (state, reset)
            self.rows.append((wall, state, reset))
            if self._next is None:
                self._next = wall - wall % 300

    def tick(self, wall: float) -> None:
        """The wall clock reached ``wall``: compile the periods now over."""
        while self._next is not None and self._next + 300 + SETTLE_S <= wall:
            self._compile(self._next)
            self._next += 300

    def _compile(self, start: float) -> None:
        rows = sorted(self.rows, key=lambda r: r[0])     # stable: ties as written
        before = [r for r in rows if r[0] < start]
        states = ([before[-1]] if before else []) + [
            r for r in rows if start <= r[0] < start + 300]
        floats = [(s, lr) for _w, s, lr in states if isinstance(s, float) and math.isfinite(s)]
        if not floats:
            return
        last_reset = old_last_reset = None
        new_state = old_state = None
        total = 0.0
        if self.compiled:
            total, new_state, last_reset = self.compiled[max(self.compiled)]
            old_state, old_last_reset = new_state, last_reset
        for value, reset_iso in floats:
            reset = False
            if self.state_class != TOTAL_INCREASING and (
                (last_reset := reset_iso) != old_last_reset and last_reset is not None
            ):
                reset = True
            elif old_state is None and last_reset is None:
                reset = True
            elif self.state_class == TOTAL_INCREASING and (
                old_state is None or value < 0.9 * new_state
            ):
                reset = True
            if reset:
                if old_state is not None and new_state is not None:
                    total += new_state - old_state
                new_state = value
                old_last_reset = last_reset
                old_state = 0.0 if old_state is not None else new_state
            else:
                new_state = value
        total += new_state - old_state
        self.compiled[start] = (total, new_state, last_reset)

    def day_change(self, tz: datetime.tzinfo, day: datetime.date) -> float | None:
        start = datetime.datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
        nxt = day + datetime.timedelta(days=1)
        end = datetime.datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).timestamp()
        keys = sorted(self.compiled)
        inday = [k for k in keys if start <= k < end]
        before = [k for k in keys if k < start]
        if not inday:
            return None
        return self.compiled[inday[-1]][0] - (self.compiled[before[-1]][0] if before else 0.0)

    def cycles(self) -> list[tuple[str | None, float]]:
        """Each ``last_reset`` cycle the sensor showed, in the order written,
        and the last value shown in it."""
        out: list[tuple[str | None, float]] = []
        for _w, s, lr in self.rows:
            if not isinstance(s, float):
                continue
            if out and out[-1][0] == lr:
                out[-1] = (lr, s)
            else:
                out.append((lr, s))
        return out
