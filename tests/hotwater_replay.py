"""The recorded pipes of 4-5 Dec 2026 (or another fixture of the same
format, ``fixture``) as the controller would have seen them.

Not a test module.  ``recording()`` drives the burner observer over
``tests/fixtures/pipes_2026_12_04_05.json`` exactly as the manager will: one
step at every flow or return report and one every 60 s, each with the
observer's view, the events it caused and the zones calling (the fixture's
Tado heating %).  The steps are computed once and shared by the judge, the
controller and the statistics tests.  Local time is UTC in December.
"""
from __future__ import annotations

import datetime as dt
import functools
import json
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path

from tests.pure_modules import boiler, parameters

FIXTURES = Path(__file__).parent / "fixtures"
OBSERVER_CFG = parameters.BoilerObserverConfig()
TICK_S = 60.0


def utc(day: int, h: int, m: int, s: float = 0.0, month: int = 12) -> float:
    """A time on 4 or 5 Dec 2026 (local time is UTC then)."""
    return dt.datetime(2026, month, day, h, m, tzinfo=dt.UTC).timestamp() + s


def hms(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%d %H:%M:%S")


@dataclass
class Step:
    now: float
    view: object                    # boiler.ObserverView
    events: list                    # list[boiler.BurnerEvent]
    zones: frozenset[str]
    pause_points: list = field(default_factory=list)
    report: bool = True             # a pipe report (not a tick)

    @property
    def hot_water_only(self) -> bool:
        return not self.zones


DAY_FIXTURE = "pipes_2026_12_04_05.json"


class Recording:
    def __init__(self, tick_s: float = TICK_S, fixture: str = DAY_FIXTURE,
                 observer_cfg: parameters.BoilerObserverConfig | None = None,
                 phase_s: float = 0.0) -> None:
        self.tick_s = tick_s
        self.observer_cfg = observer_cfg or OBSERVER_CFG
        self.phase_s = phase_s
        data = json.loads((FIXTURES / fixture).read_text())
        self.data = data
        self.expected = data["expected_burns"]
        self.hot_water_on = data["hot_water_on"]
        self.living_modes = data["living_room_mode"]
        self._zones = {room: ([t for t, _ in rows], [v for _, v in rows])
                       for room, rows in data["zone_heating_pct"].items()}
        self.reports = sorted(
            [(t, "f", v) for t, v in data["flow"]] + [(t, "r", v) for t, v in data["return"]])
        self.steps: list[Step] = []
        self._times: list[float] = []
        self._build()

    def zones_calling(self, ts: float) -> frozenset[str]:
        calling = set()
        for room, (times, values) in self._zones.items():
            i = bisect_right(times, ts) - 1
            if i >= 0 and values[i] > 0:
                calling.add(room)
        return frozenset(calling)

    def _build(self) -> None:
        obs = boiler.BurnerObserver(self.observer_cfg)
        flow = ret = None
        tick_s = self.tick_s
        next_tick = (self.reports[0][0] // tick_s + 1) * tick_s + self.phase_s

        def add(now: float, events: list, report: bool) -> None:
            points = obs.pause_points() if any(
                e.kind is boiler.BurnerEventKind.FLAME_ON for e in events) else []
            self.steps.append(Step(now, obs.view(now), events, self.zones_calling(now),
                                   points, report))
            self._times.append(now)

        for ts, kind, value in self.reports:
            while next_tick <= ts:
                add(next_tick, obs.tick(next_tick), False)
                next_tick += tick_s
            if kind == "f":
                flow = value
            else:
                ret = value
            add(ts, obs.feed(boiler.PipeSample(ts, flow, ret)), True)
        for _ in range(10):
            add(next_tick, obs.tick(next_tick), False)
            next_tick += tick_s

    def between(self, start: float, end: float) -> list[Step]:
        lo = bisect_right(self._times, start - 1e-6)
        hi = bisect_right(self._times, end)
        return self.steps[lo:hi]

    def call_at(self, ts: float) -> bool:
        """Tado's hot water call (the recorded windows)."""
        return any(a <= ts <= b for a, b, _ in self.hot_water_on)


@functools.lru_cache(maxsize=8)
def recording(tick_s: float = TICK_S, fixture: str = DAY_FIXTURE,
              observer_cfg: parameters.BoilerObserverConfig | None = None,
              phase_s: float = 0.0) -> Recording:
    """The steps at every report and every ``tick_s`` (the manager's 60 s),
    the first tick ``phase_s`` after a whole ``tick_s``; ``observer_cfg``: the
    observer's settings (the defaults when None)."""
    return Recording(tick_s, fixture, observer_cfg, phase_s)
