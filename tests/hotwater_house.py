"""A boiler, a room and the cylinder in closed loop, for the buffer runs.

Not a test module.  The fourth review's ``House`` (test_hotwater_review4.py)
burns while our timer is on and knows no room; a buffer run is about a room
whose load is below the boiler's minimum output, so it cycles, and about a
cylinder that takes heat while it is cooler than the loop.  This model is
small and its numbers are round, chosen so that its shapes are those of the
recorded mornings (6 Dec 2026): a room-only first burn of about 15-25 min
ending at a cut-out (flow about 69.5 °C, gap about 6), room-only burns of
3-5 min after it with 2.5-min pauses, the flow sitting at about 65 °C with a
gap of 8-9 °C while hot water takes heat, the efficient point when the
cylinder reaches about 55 °C (the live store estimate there is 53).  It is not fitted; what is judged on it is the
controller's sequence of decisions, not the minutes.

- The loop: one lumped water mass (``C_LOOP_KJ_K``); the return temperature
  moves with burner power less the loads; the flow is the return plus the
  burner's power over the flow rate (``MCP_KW_K``), and drifts back to the
  return when the flame is out.
- The burner: lights on a demand once its anti-cycling wait (150 s) is over;
  modulates to hold the flow at 65.2 °C between 6.3 and 24 kW; cuts out
  when the flow reaches 69.6 °C (then the wait).  No demand: it goes out.
- The room: a fixed load while it calls (below the minimum output, so it
  cycles on its own).  The cylinder: a coil taking ``U_CYL_KW_K`` times the
  loop's mean over the store while hot water is on and the store is under
  its thermostat (``CYL_STAT_C``).

``Loop`` drives the real burner observer and a controller with it the way
the manager does: a flow and return report every 20 s, a tick every 60 s,
a step at each, every command answered at once and shown by the zone.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from tests.pure_modules import boiler, hotwater_controller, parameters

C = hotwater_controller

C_LOOP_KJ_K = 300.0
MCP_KW_K = 1.0
P_MIN_KW = 6.3
P_MAX_KW = 24.0
FLOW_TARGET_C = 65.2
CUT_OUT_C = 69.6
ANTI_CYCLE_S = 150.0
RELIGHT_BELOW_C = 62.0
ROOM_KW = 4.0
U_CYL_KW_K = 0.45
C_CYL_KJ_K = 177 * 4.18
CYL_STAT_C = 62.0
DT_S = 5.0


@dataclass
class House:
    """``room_calls``: (from, until) spans the room calls in."""

    t: float
    cyl_c: float
    room_calls: list[tuple[float, float]]
    loop_c: float = 25.0
    hw_on: bool = False
    lit: bool = False
    flow_c: float = field(init=False)
    ret_c: float = field(init=False)
    wait_until: float = -math.inf

    def __post_init__(self) -> None:
        self.flow_c = self.ret_c = self.loop_c

    def room_calling(self, ts: float | None = None) -> bool:
        ts = self.t if ts is None else ts
        return any(a <= ts < b for a, b in self.room_calls)

    def cyl_calling(self) -> bool:
        return self.hw_on and self.cyl_c < CYL_STAT_C

    def advance(self) -> None:
        room = self.room_calling()
        demand = room or self.cyl_calling()
        mean = (self.flow_c + self.ret_c) / 2.0
        l_room = ROOM_KW if room else 0.0
        l_cyl = U_CYL_KW_K * max(0.0, mean - self.cyl_c) if self.cyl_calling() else 0.0
        if self.lit and not demand:
            self.lit = False
            self.wait_until = self.t + ANTI_CYCLE_S
        if (not self.lit and demand and self.t >= self.wait_until
                and self.ret_c < RELIGHT_BELOW_C):
            self.lit = True
        power = 0.0
        if self.lit:
            power = min(P_MAX_KW, max(P_MIN_KW, (FLOW_TARGET_C - self.ret_c) * MCP_KW_K))
            self.flow_c = self.ret_c + power / MCP_KW_K
            if self.flow_c >= CUT_OUT_C:
                self.lit = False
                self.wait_until = self.t + ANTI_CYCLE_S
        if not self.lit:
            power = 0.0
            self.flow_c = self.ret_c + (self.flow_c - self.ret_c) * math.exp(-DT_S / 40.0)
        if demand:
            self.ret_c += (power - l_room - l_cyl) * DT_S / C_LOOP_KJ_K
        self.cyl_c += l_cyl * DT_S / C_CYL_KJ_K
        self.t += DT_S


class Loop:
    """The controller and the real observer on a ``House``."""

    def __init__(self, house: House, ctrl, *, room: str = "living") -> None:
        self.house = house
        self.ctrl = ctrl
        self.room = room
        self.obs = boiler.BurnerObserver(parameters.BoilerObserverConfig())
        self.episodes = 0
        self.was_calling = False
        self.stopped_ts: float | None = None
        self.flame_on_ts: float | None = None
        self.log: list[tuple[float, str]] = []
        self.commands: list[tuple[float, object]] = []
        self.finished: list = []
        self.events: list = []
        self.reports: list[tuple[float, float, float]] = []
        self.phases: list[tuple[float, object]] = []

    def _q(self, value: float) -> float:
        return round(value * 16.0) / 16.0

    def run_to(self, until: float) -> None:
        house = self.house
        while house.t < until:
            house.advance()
            calling = house.room_calling()
            if calling and not self.was_calling:
                self.episodes += 1
            if self.was_calling and not calling:
                self.stopped_ts = house.t
            self.was_calling = calling
            t = round(house.t)
            if t % 20 == 10:
                flow, ret = self._q(house.flow_c), self._q(house.ret_c)
                self.reports.append((house.t, flow, ret))
                self._step(self.obs.feed(boiler.PipeSample(house.t, flow, ret)))
            elif t % 60 == 0:
                self._step(self.obs.tick(house.t))

    def _step(self, events) -> None:
        house = self.house
        now = house.t
        self.events.extend(events)
        view = self.obs.view(now)
        zones = frozenset({self.room}) if house.room_calling() else frozenset()
        firing = (now - view.flame_on_ts if view.lit and view.flame_on_ts and zones
                  and not house.hw_on else None)
        decision = self.ctrl.step(C.ControllerInputs(
            now=now, mode="auto", vacation=False, view=view, events=list(events),
            tado_heat_shown=house.hw_on, zones_calling=zones, room_burn_firing_s=firing,
            room_heatup_episodes={self.room: self.episodes}, room_stopped_ts=self.stopped_ts,
            someone_home=True,
            pause_points=tuple(self.obs.pause_points()) if any(
                e.kind is boiler.BurnerEventKind.FLAME_ON for e in events) else ()))
        self._take(now, decision)
        while decision.command is not None:
            self.commands.append((now, decision.command))
            house.hw_on = decision.command.action == "timer_on"
            decision = self.ctrl.command_result(decision.command.action, True, now)
            self._take(now, decision)
        self.phases.append((now, self.ctrl.phase))

    def _take(self, now, decision) -> None:
        self.log.extend((now, line) for line in decision.lines)
        if decision.finished is not None:
            self.finished.append(decision.finished)

    # -- reads ----------------------------------------------------------

    def reasons(self) -> list[str]:
        return [c.reason for _, c in self.commands]

    def text(self) -> str:
        return "\n".join(line for _, line in self.log)
