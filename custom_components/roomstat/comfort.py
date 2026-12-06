"""The comfort state: is the room where it should be, and if not, why not.

HA-free, like regulation.py and preheat.py.  The climate entity
(climate_comfort.py) feeds :class:`ComfortTracker` once at the end of every
regulation cycle, whatever path the cycle took, and the room's Comfort sensor
(``sensor.<room>_comfort``) shows its state.

The owner (6 Dec 2026, 08:15, after the 08:00 schedule step lowered three
rooms' targets, the master bedroom 20.5 -> 18.5 with the room at 20.9, and
the Heating insights dashboard counted them "too warm" from that minute):
"Don't count as too warm if we are above the schedule temp due to a schedule
change?  Same for an overrun following a boost?"  A template outside
Roomstat sees the target and the room, not why the target moved; Roomstat
does.

The rule.  The band is ``band_c`` (0.3 °C) either side of the target the room
is regulated to (the effective setpoint: away mode's and preheat's
included).  Two flags remember whether the room has *arrived* since the
target last moved:

- ``pending_down``: the target fell by the band or more (a schedule step
  down, a Boost ending, a lower preset or temperature by hand, away mode
  starting, preheat's target dropping) or heating resumed, and the room has
  not been at or under target + band since.  Cleared by any evaluation that
  finds the room not over the band.
- ``pending_up``: the mirror, a rise by the band or more (or heating
  resumed); cleared by any evaluation that finds the room not under it.
  It also runs out ``warming_max_s`` (3 h) after the rise or resume that
  set it, counted over the evaluations' own times (never backwards, at
  most ``keep_s`` (1 h) a step, a restart's down time included): a room
  that never gets there is too cold.

A move counts when it reaches the band from ``ref_c`` (the target at which
the room was last inside the band, or the last move that counted), or when
one step from the previous evaluation's target is the band or more; a
counted move sets ``ref_c`` to the new target.  So a move smaller than the
band changes nothing (a 0.1 nudge of a preset, preheat's levels a tenth or
two apart), several small moves count once together they reach the band
from the reference (a room too cold at 20.0 is too cold at 20.1 and 20.2
and warming up, a new 3-h warm-up, from 20.3), back-and-forth nudges never
add up, and a real step of the band counts even after a small nudge the
other way (20.5, nudged to 20.75, then stepped to 20.25).

Then: over the band, ``cooling_down`` while ``pending_down`` (nobody heated
it there: fine), or while away mode is in charge (nobody is there to be too
warm; the sun on an empty house is not the heating's failure), else
``too_warm`` (it had arrived and went over: an overshoot, the sun, people).
Under the band, ``warming_up`` while ``pending_up``, else ``too_cold`` (a
sag after arrival, or a warm-up that ran out).  Inside it, ``on_target``.
A fall leaves ``pending_up`` alone and a rise ``pending_down``: a room
already too cold stays too cold when its target is lowered but still above
it, a room already too warm stays too warm when its target is raised but
still under it, and a room warming up stays so when its target is lowered
short of it.  A room that passes the whole band between two evaluations has
been beyond it on the side the target moved from, which counts as arrived
(each flag clears on "not over" / "not under", not on "inside").

``not_heating``: the room is not being heated to a target (switched off,
summer mode, a window holding the room, a frost-level target, the room
sensor lost).  Leaving it is *heating resumed*: both flags set, the
reference the target, a new warm-up, so a room found over the band reads
``cooling_down``, under it ``warming_up``.  A first start with nothing
saved (or a save too old to trust) is the same.

Hysteresis: a room over (under) the band leaves that side only once it is
``hysteresis_c`` back inside, unless a move counted; a move that counted
judges the new band plainly.  Differences are rounded to a thousandth so a reading
exactly on the line is on it, not a float's width past it.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from .parameters import ComfortConfig

ON_TARGET = "on_target"
WARMING_UP = "warming_up"
TOO_COLD = "too_cold"
TOO_WARM = "too_warm"
COOLING_DOWN = "cooling_down"
NOT_HEATING = "not_heating"

# The Comfort sensor's options (an enum; the dashboard reads these strings).
STATES: tuple[str, ...] = (
    ON_TARGET, WARMING_UP, TOO_COLD, TOO_WARM, COOLING_DOWN, NOT_HEATING,
)
_OVER = frozenset({TOO_WARM, COOLING_DOWN})
_UNDER = frozenset({TOO_COLD, WARMING_UP})

# Targets are tenths of a degree; anything finer is not a move.
_TARGET_DIGITS = 2


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


class ComfortTracker:
    """The comfort state and its memory (see the module docstring)."""

    def __init__(self, config: ComfortConfig | None = None) -> None:
        self.cfg = config or ComfortConfig()
        self.reset()

    def reset(self) -> None:
        """Forget everything: the next heating evaluation is a resume."""
        self.state: str | None = None
        # The target the memory refers to; None while not heating (or never),
        # so the next heating evaluation is "heating resumed".
        self.target_c: float | None = None
        # The target a move is judged against: where the room last arrived
        # (was inside the band) or the last move that counted.
        self.ref_c: float | None = None
        self.pending_down = False
        self.pending_up = False
        # How long the warm-up has run (while pending_up; None otherwise),
        # counted from the evaluations' own times, never backwards.
        self.warm_elapsed_s: float | None = None
        # The last warm-up ran out (warming_max_s): too cold until it arrives
        # or the target next rises by the band.  For diagnostics.
        self.warming_expired = False
        # When it was last evaluated (the age of a save, the warm-up's time).
        self.ts: float | None = None
        # Why it is not heating, for diagnostics only (not an attribute).
        self.reason: str | None = None

    def update(
        self,
        now: float,
        *,
        heating: bool,
        target_c: float | None,
        room_c: float | None,
        reason: str | None = None,
        away: bool = False,
    ) -> str:
        """Evaluate one cycle and return the state.

        ``heating``: the room is being heated to ``target_c`` (False: off,
        summer, a window, a frost-level target, the room sensor lost;
        ``reason`` says which).  ``room_c``: the reading the cycle regulated
        on.  ``away``: away mode is in charge (nobody home, no change by
        hand): over the band then reads cooling down, never too warm.
        Nothing is changed unless the whole evaluation succeeds.
        """
        target = _finite(target_c)
        room = _finite(room_c)
        if not heating or target is None or room is None:
            if not heating:
                why = reason or "not heating"
            else:
                why = "no target" if target is None else "no room reading"
            self.state, self.target_c, self.ref_c = NOT_HEATING, None, None
            self.pending_down = self.pending_up = False
            self.warm_elapsed_s, self.warming_expired = None, False
            self.ts, self.reason = now, why
            return NOT_HEATING

        band, hyst = self.cfg.band_c, self.cfg.hysteresis_c
        target = round(target, _TARGET_DIGITS)
        pending_down, pending_up = self.pending_down, self.pending_up
        warm, expired = self.warm_elapsed_s, self.warming_expired
        side: str | None = None
        if self.ref_c is None:
            # Heating resumed (or a first start with nothing saved).
            pending_down = pending_up = True
            ref, warm, expired = target, 0.0, False
        else:
            ref = self.ref_c
            if pending_up and warm is not None and self.ts is not None:
                # A clock that went back adds nothing (and takes nothing);
                # one step counts at most keep_s (a wall clock jumping
                # forward; a restart's down time is never longer, as an
                # older save is not taken back).
                warm += min(max(0.0, now - self.ts), self.cfg.keep_s)
            # A move counts when it reaches the band from the reference, or
            # when one step from the previous evaluation's target does
            # (a real step after a small nudge the other way).  The
            # reference is always within the band of the previous target,
            # so the two can never point opposite ways.
            move = round(target - ref, _TARGET_DIGITS)
            step = (
                round(target - self.target_c, _TARGET_DIGITS)
                if self.target_c is not None else 0.0
            )
            if move >= band or step >= band:
                # A rise of the band or more: a new warm-up.
                pending_up, ref, warm, expired = True, target, 0.0, False
            elif move <= -band or step <= -band:
                pending_down, ref = True, target
            elif self.state in _OVER:
                side = "over"
            elif self.state in _UNDER:
                side = "under"

        diff = round(room - target, 3)
        over = diff > (band - hyst if side == "over" else band)
        under = -diff > (band - hyst if side == "under" else band)
        if not over:
            pending_down = False
        if not under:
            pending_up, warm = False, None
        if not over and not under:
            # Arrived at this target: small moves are judged from here.
            ref, expired = target, False
        if pending_up and warm is not None and warm > self.cfg.warming_max_s:
            pending_up, warm, expired = False, None, True
        if over:
            state = COOLING_DOWN if pending_down or away else TOO_WARM
        elif under:
            state = WARMING_UP if pending_up else TOO_COLD
        else:
            state = ON_TARGET

        self.state, self.target_c, self.ref_c = state, target, ref
        self.pending_down, self.pending_up = pending_down, pending_up
        self.warm_elapsed_s, self.warming_expired = warm, expired
        self.ts, self.reason = now, None
        return state

    # -- persistence ---------------------------------------------------------
    def to_dict(self) -> dict[str, Any] | None:
        """The memory for the restore-state extra data (None before the
        first evaluation: nothing to take back)."""
        if self.state is None or self.ts is None:
            return None
        return {
            "state": self.state,
            "target_c": self.target_c,
            "ref_c": self.ref_c,
            "pending_down": self.pending_down,
            "pending_up": self.pending_up,
            "warm_elapsed_s": self.warm_elapsed_s,
            "warming_expired": self.warming_expired,
            "ts": self.ts,
        }

    def restore(self, data: Any, now: float) -> bool:
        """Take a saved memory back; False (and nothing changed) when there
        is none, it is malformed, or older than ``keep_s`` (a time in the
        future counts as now).  A save from before 2.28.1 has none: the
        first evaluation is then heating resumed.  The warm-up's time runs on
        from the save's own time, so the time Home Assistant was down
        counts."""
        if not isinstance(data, Mapping):
            return False
        state = data.get("state")
        ts = _finite(data.get("ts"))
        down, up = data.get("pending_down"), data.get("pending_up")
        if (
            state not in STATES
            or ts is None
            or not isinstance(down, bool)
            or not isinstance(up, bool)
            or now - ts > self.cfg.keep_s
        ):
            return False
        target = _finite(data.get("target_c"))
        ref = _finite(data.get("ref_c"))
        warm = _finite(data.get("warm_elapsed_s"))
        expired = data.get("warming_expired", False)
        if not isinstance(expired, bool):
            return False
        if state == NOT_HEATING:
            target = ref = warm = None
            down = up = expired = False
        elif target is None:
            return False
        else:
            target = round(target, _TARGET_DIGITS)
            ref = target if ref is None else round(ref, _TARGET_DIGITS)
            if not up:
                warm = None
            elif warm is None or warm < 0:
                warm = 0.0
        self.state, self.target_c, self.ref_c = state, target, ref
        self.pending_down, self.pending_up = down, up
        self.warm_elapsed_s, self.warming_expired = warm, expired
        self.ts = min(ts, now)
        self.reason = None
        return True
