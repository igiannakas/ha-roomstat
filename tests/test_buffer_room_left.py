"""A buffer run's cut-out right after the room's load went is the room's,
not a full cylinder (2.28.6).

8 Dec 2026: a buffer run started at 04:32:14 at the second bedroom's cut-out
(the room in a Boost by hand, its valve at 100 %).  The Boost ended: the
room's regulator left heat at 04:53:09 (coast, then stop at 04:53:42) and
its zone read 0 % at 04:53:39 (Roomstat's own refresh, 30 s after the
command).  With the room's load gone the flow, at 67.2 °C on a boiler
modulated for two loads, climbed to 68.2 and the boiler cut out, seen at
04:54:53.  2.28.5 read it as S3: "Buffer run: a cut-out with hot water on,
the cylinder takes no more", a reheat booked, the 30-min lockout.  With that
reheat the 06:30 anchor could not start early (its 90-min gap ran to
06:24:53), so the living room's 06:23:14 cut-out started a buffer run
instead, which ran past the anchor; at its end (07:04:32, the false cut-out
of ``test_cut_out_fall.py``) the anchor was "missed (more than 30 min
late)".

The fix (``hotwater_judge.room_left_before``, ``buffer_room_gone_s``
180 s): a buffer run's cut-out seen at most 180 s after the room's load went
(the last watched zone stopped calling, or its Roomstat room went to coast
or stop; ``ControllerInputs.rooms_shut``), with no zone calling, ends the
run as the room's call ending (``ROOM_CALL_ENDED``: no reheat, no lockout),
and a buffer attempt still being judged ends as "the room's call ended", not
as a failure.  The cut-out stays in the statistics (the boiler did cut out).
"""
from __future__ import annotations

import asyncio
import dataclasses
import functools
import importlib

import pytest

from tests.ha_harness import e2e
from tests.hotwater_replay import recording, utc
from tests.pure_modules import hotwater_controller, hotwater_judge, parameters
from tests.test_hotwater_buffer_after_reheat import after_reheat, helped_buffer_run
from tests.test_hotwater_controller import CFG, UTC, Bench, T, hhmm, out

C = hotwater_controller
J = hotwater_judge
Reason = J.StopReason
MORNING = "pipes_2026_12_08_morning.json"
OBS_OFF = dataclasses.replace(parameters.BoilerObserverConfig(), cutout_fall_c=0.0)
SHUT = ("coast", "stop")


# ----------------------------------------------------------------------
# The rule
# ----------------------------------------------------------------------


class TestTheRule:
    @pytest.mark.parametrize("after,expected", [(-5.0, None), (0.0, None), (0.5, 0.5),
                                                (104.0, 104.0), (180.0, 180.0),
                                                (180.5, None)])
    def test_the_window(self, after, expected):
        assert J.room_left_before(1000.0 + after, 1000.0, 180.0) == expected

    @pytest.mark.parametrize("after,expected", [(9.0, None), (29.9, None), (30.0, 30.0),
                                                (74.0, 74.0), (105.0, 105.0)])
    def test_the_lower_bound(self, after, expected):
        assert J.room_left_before(1000.0 + after, 1000.0, 180.0, 30.0) == expected

    def test_no_load_gone_or_no_window(self):
        assert J.room_left_before(1050.0, None, 180.0) is None
        assert J.room_left_before(1050.0, 1000.0, 0.0) is None
        assert J.room_left_before(float("nan"), 1000.0, 180.0) is None
        assert J.room_left_before(1050.0, float("inf"), 180.0) is None

    def test_the_setting(self):
        assert CFG.buffer_room_gone_s == 180.0
        assert CFG.buffer_room_gone_min_s == 30.0
        # The same physics as the trigger's stop guard (a cut-out within 3
        # min of a room's stop is that stop's), and shorter than the hold, so
        # a cut-out late in the hold is still the cylinder's.
        assert CFG.buffer_room_gone_s == CFG.buffer_room_stop_guard_s
        assert CFG.buffer_room_gone_s < CFG.buffer_room_end_hold_s


class TestTheJudges:
    def _judge(self, kind="buffer"):
        judge = J.RunJudge(CFG, kind, 1000.0, full_cycle=False)
        view = _view(1010.0, lit=True, flame_on=1005.0)
        judge.update(view, [_on(1005.0)], hot_water_only=False)
        return judge

    def test_a_buffer_runs_cut_out_after_the_load_went(self):
        judge = self._judge()
        reason = judge.update(_view(1200.0), [out(1200.0)], hot_water_only=True,
                              load_left_ts=1100.0)
        assert reason is Reason.ROOM_CALL_ENDED and judge.room_left_s == 100.0
        summary = judge.summary()
        assert not summary.counts_as_reheat and summary.store_estimate_c is None

    def test_too_long_after_it_is_the_cylinders(self):
        judge = self._judge()
        reason = judge.update(_view(1300.0), [out(1300.0)], hot_water_only=True,
                              load_left_ts=1100.0)
        assert reason is Reason.CUT_OUT and judge.room_left_s is None

    def test_with_a_zone_calling_the_controller_gives_no_time(self):
        judge = self._judge()
        assert judge.update(_view(1200.0), [out(1200.0)], hot_water_only=False) is Reason.CUT_OUT

    def test_an_unflagged_cut_out_is_measured_from_its_flame_out(self):
        judge = self._judge()
        assert judge.update(_view(1200.0), [out(1200.0, fast=False)], hot_water_only=True,
                            load_left_ts=1100.0) is None
        ended = _ended(1320.0, "cut_out", out_ts=1200.0)
        assert judge.update(_view(1320.0), [ended], hot_water_only=True,
                            load_left_ts=1100.0) is Reason.ROOM_CALL_ENDED
        assert judge.room_left_s == 100.0

    def test_a_load_gone_after_the_flame_out_does_not_count(self):
        judge = self._judge()
        judge.update(_view(1200.0), [out(1200.0, fast=False)], hot_water_only=False)
        ended = _ended(1320.0, "cut_out", out_ts=1200.0)
        assert judge.update(_view(1320.0), [ended], hot_water_only=True,
                            load_left_ts=1250.0) is Reason.CUT_OUT

    @pytest.mark.parametrize("kind", ["anchor", "early", "join", "manual", "arrival"])
    def test_other_runs_still_stop_at_their_cut_out(self, kind):
        judge = self._judge(kind)
        assert judge.update(_view(1200.0), [out(1200.0)], hot_water_only=True,
                            load_left_ts=1100.0) is Reason.CUT_OUT

    def test_the_buffer_judge_reads_the_rooms_call_ending_not_a_failure(self):
        bj = J.BufferJudge(CFG, 1000.0, None)
        bj.update(_view(1010.0, lit=True, flame_on=1005.0), [_on(1005.0)])
        verdict = bj.update(_view(1120.0), [out(1120.0)], load_left_ts=1060.0)
        assert verdict is J.BufferVerdict.NO_RELIGHT and bj.room_left_s == 60.0
        assert bj.detail == "the room's call ended 60 s before a cut-out"

    def test_the_buffer_judge_fails_as_before_otherwise(self):
        bj = J.BufferJudge(CFG, 1000.0, None)
        bj.update(_view(1010.0, lit=True, flame_on=1005.0), [_on(1005.0)])
        assert bj.update(_view(1120.0), [out(1120.0)]) is J.BufferVerdict.FAILED


def _view(ts, *, lit=False, flame_on=None):
    from tests.pure_modules import boiler
    return boiler.ObserverView(ts=ts, flow_c=60.0, return_c=55.0, flow_slope_c_per_min=0.0,
                               lit=lit, flame_on_ts=flame_on, last_flame_out_ts=None,
                               stale=False)


def _on(ts):
    from tests.test_hotwater_controller import on
    return on(ts)


def _ended(ts, by, *, out_ts):
    from tests.pure_modules import boiler
    return boiler.BurnerEvent(ts, boiler.BurnerEventKind.ENDED_BY, ended_by=by,
                              peak_flow_c=69.0, burn_s=600.0, flame_out_ts=out_ts)


# ----------------------------------------------------------------------
# Through the controller
# ----------------------------------------------------------------------


class RoomsBench(Bench):
    """The bench with ``rooms_shut`` and ``zones_unknown`` among the inputs."""

    def __init__(self, *args, **state):
        state.setdefault("rooms_shut", {})
        state.setdefault("unknown", frozenset())
        super().__init__(*args, **state)

    def inputs(self, events=()):
        return dataclasses.replace(super().inputs(events), rooms_shut=dict(self.rooms_shut),
                                   zones_unknown=frozenset(self.unknown))


def helped(**state):
    """A buffer run that has helped (6 min after the relight), the living
    room calling, on a bench that knows the rooms' shuts."""
    b = helped_buffer_run()
    base = {"zones": b.zones, "episodes": dict(b.episodes), "shown": b.shown, "lit": b.lit,
            "flame_on": b.flame_on, "flow": b.flow, "ret": b.ret}
    rb = RoomsBench(b.now, controller=b.c, **{**base, **state})
    rb.commands, rb.log, rb.finished = list(b.commands), list(b.log), list(b.finished)
    return rb


class TestThroughTheController:
    def test_a_cut_out_after_the_room_stopped_calling_is_the_rooms(self):
        b = helped()
        b.step(60, zones=frozenset())                       # the zone reads 0 %
        left = b.now
        b.cut_out(74)
        assert b.reasons == ["buffer", "room_call_ended"]
        summary = b.finished[-1]
        assert summary.stop_reason is Reason.ROOM_CALL_ENDED and not summary.counts_as_reheat
        assert b.c.buffer_lockout_until is None
        assert b.c.last_reheat is None or b.c.last_reheat.stopped_ts < left
        assert "the cylinder takes no more" not in b.text()
        assert ("Hot water run ends: the room's call ended (living stopped calling 74 s "
                "before a cut-out: the room's valve closing, not a full cylinder)") in b.text()

    def test_the_rooms_own_shut_counts_before_its_zone_reads_0(self):
        # The cloud's % follows the valve 30 s to 3 min late: Roomstat's own
        # coast or stop is the moment the load went.
        b = helped()
        b.step(30, rooms_shut={"living": b.now + 30})
        shut = b.now
        b.cut_out(90)                                      # the zone still reads 100 %
        assert b.reasons == ["buffer", "room_call_ended"]
        assert "living stopped calling 90 s before a cut-out" in b.text()
        assert b.now - shut == 90

    def test_a_shut_long_ago_with_the_zone_still_heating_is_believed(self):
        # Past the window the % is believed: a valve that kept heating after
        # its off does show (the lost-off check's evidence).
        b = helped()
        b.step(30, rooms_shut={"living": b.now + 30})
        b.run_to(b.now + 240)
        b.cut_out(30)
        assert b.reasons == ["buffer", "cut_out"]
        assert b.c.buffer_lockout_until is not None

    def test_another_zone_still_calling_is_a_real_cut_out(self):
        b = helped(zones=frozenset({"living", "study"}))
        b.step(60, zones=frozenset({"study"}))
        b.cut_out(60)
        assert b.reasons == ["buffer", "cut_out"]
        assert "the cylinder takes no more" in b.text()

    def test_under_30_s_after_is_the_cylinder(self):
        # A valve answers 6-13 s late and takes about 1.5 min to close: a
        # cut-out seen sooner was under way before the load went.
        b = helped()
        b.step(60, zones=frozenset())
        b.cut_out(CFG.buffer_room_gone_min_s - 1)
        assert b.reasons == ["buffer", "cut_out"]
        assert b.c.buffer_lockout_until is not None

    def test_three_minutes_after_is_the_cylinder(self):
        b = helped()
        b.step(60, zones=frozenset())
        b.cut_out(CFG.buffer_room_gone_s + 1)
        assert b.reasons == ["buffer", "cut_out"]

    def test_at_the_window_it_is_the_rooms(self):
        b = helped()
        b.step(60, zones=frozenset())
        b.cut_out(CFG.buffer_room_gone_s)
        assert b.reasons == ["buffer", "room_call_ended"]

    def test_the_same_step_is_the_cut_out(self):
        # 2.28.1's rule: one step that shows both cannot tell the order.
        b = helped()
        b.cut_out(60, zones=frozenset())
        assert b.reasons == ["buffer", "cut_out"]

    def test_a_zone_whose_sensor_went_is_no_load_going(self):
        b = helped()
        b.step(60, zones=frozenset(), unknown={"living"})
        b.cut_out(60)
        assert b.reasons == ["buffer", "cut_out"]

    def test_an_attempt_still_judged_ends_as_the_rooms_call(self):
        b = after_reheat()
        b.cut_out(30)
        b.burn(60, ret=60.0)                               # the relight: judged 6 min
        rb = RoomsBench(b.now, controller=b.c, zones=b.zones, episodes=dict(b.episodes),
                        shown=b.shown, lit=True, flame_on=b.flame_on)
        rb.commands = list(b.commands)
        rb.step(60, zones=frozenset())
        rb.cut_out(60)
        assert rb.reasons == ["buffer", "room_call_ended"]
        assert rb.c.buffer_attempts_today[-1][1] == "no_relight"
        assert rb.c.buffer_lockout_until is None
        assert "Buffer attempt ended: the room's call ended 60 s before a cut-out" in rb.text()
        assert not rb.finished[-1].counts_as_reheat

    def test_the_next_anchor_is_not_held_off(self):
        # 8 Dec: no reheat booked, so an early start at a room's cut-out is
        # not held off by the 90-min gap.
        b = helped()
        before = b.c.last_reheat
        b.step(60, zones=frozenset())
        b.cut_out(74)
        assert b.c.last_reheat is before and before.stopped_ts < b.now - 600

    def test_the_load_is_saved_and_taken_back(self):
        b = helped()
        b.step(60, zones=frozenset())
        saved = b.c.to_dict()
        assert saved["load_left_ts"] == b.now and saved["load_left_names"] == ["living"]
        assert saved["load_calling"] == []
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 30)
        assert ctrl._load_left_ts == b.now and ctrl._load_left_names == ("living",)
        # A save from before (no fields), or fields that are not ones.
        for bad in ({}, {"load_left_ts": "x", "load_calling": 3, "load_left_names": [1]}):
            ctrl = C.HotWaterController.restore({**saved, **bad} if bad else
                                                {k: v for k, v in saved.items()
                                                 if not k.startswith("load_")},
                                                CFG, UTC, b.now + 30)
            assert ctrl._load_left_ts is None and ctrl._load_calling == frozenset()

    def test_a_restart_between_the_room_going_and_the_cut_out(self):
        # The run, its judge and the load ride across the restart; the
        # manager's own map of the rooms' shuts starts empty.
        b = helped()
        b.step(60, zones=frozenset())
        left = b.now
        ctrl = C.HotWaterController.restore(b.c.to_dict(), CFG, UTC, b.now + 45)
        rb = RoomsBench(b.now, controller=ctrl, zones=frozenset(), episodes=dict(b.episodes),
                        shown=True, lit=True, flame_on=b.flame_on)
        rb.step(45)
        rb.cut_out(30)
        assert rb.reasons == ["room_call_ended"]
        assert "living stopped calling 75 s before a cut-out" in rb.text()
        assert rb.now - left == 75

    def test_a_save_from_while_the_room_called(self):
        # Saved while the room still called, its zone reads 0 at the first
        # step after the restart: the load went then (no earlier moment is
        # known), so a cut-out within 3 min of the restart is the room's.
        b = helped()
        saved = b.c.to_dict()
        assert saved["load_calling"] == ["living"]
        ctrl = C.HotWaterController.restore(saved, CFG, UTC, b.now + 300)
        rb = RoomsBench(b.now, controller=ctrl, zones=frozenset(), episodes=dict(b.episodes),
                        shown=True, lit=True, flame_on=b.flame_on)
        rb.step(300)
        restart = rb.now
        rb.cut_out(60)
        assert rb.reasons == ["room_call_ended"]
        assert rb.now - restart == 60

    def test_a_clock_gone_back_keeps_it_in_the_past(self):
        b = helped()
        b.step(60, zones=frozenset())
        left = b.c._load_left_ts
        b.now -= 3600
        b.step(1)
        assert b.c._load_left_ts <= b.now < left


# ----------------------------------------------------------------------
# The morning of 8 Dec 2026, through the controller
# ----------------------------------------------------------------------


def eighth_cfg(*, fixed=True) -> parameters.HotWaterConfig:
    cfg = dataclasses.replace(CFG, anchors=("06:30", "14:00", "21:00"), full_cycle_weekday=5)
    return cfg if fixed else dataclasses.replace(cfg, buffer_room_gone_s=0.0)


def eighth_controller(cfg, start):
    """The live state at 04:20: the 21:00 anchor's reheat (7 Dec 20:59, the
    efficient point), the 03:47 buffer run over at 04:05:42."""
    ctrl = C.HotWaterController(cfg, UTC)
    ctrl._load({"version": C.SAVE_VERSION, "last_full_cycle_ts": T(5, 6, 30),
                "last_reheat": {"kind": "join", "started_ts": T(7, 20, 50, 17),
                                "stopped_ts": T(7, 20, 59, 4), "stop_reason": "efficient",
                                "counts_as_reheat": True, "store_estimate_c": 53.0},
                "last_buffer_end_ts": T(8, 4, 5, 42)}, start)
    return ctrl


class EighthReplay:
    """The controller on the recorded morning: every room's heating % and
    regulator mode (the moment each went to coast or stop is its
    ``rooms_shut``), our own switch-ons shown at once."""

    def __init__(self, *, fixed=True, phase=0.0, start=utc(8, 4, 20), end=utc(8, 7, 45),
                 fixture=MORNING, modes=None, ctrl=None):
        rec = recording(60.0, fixture, None if fixed else OBS_OFF, phase)
        self.ctrl = ctrl or eighth_controller(eighth_cfg(fixed=fixed), start)
        modes = modes if modes is not None else rec.data["room_modes"]
        changes = sorted((t, room, m) for room, rows in modes.items() for t, m in rows)
        mode = {room: None for room in modes}
        episodes = dict.fromkeys(modes, 0)
        shut: dict[str, float] = {}
        stopped = None
        own_on = False
        self.log: list[tuple[float, str]] = []
        self.commands: list[tuple[float, C.Command]] = []
        self.finished: list = []
        k = 0
        for step in rec.steps:
            while k < len(changes) and changes[k][0] <= step.now:
                t, room, m = changes[k]
                k += 1
                was = mode[room]
                if m == "heat" and was is not None and was != "heat":
                    episodes[room] += 1
                if was == "heat" and m in SHUT:
                    stopped = t
                if m in SHUT and was is not None and was not in SHUT:
                    shut[room] = t
                elif m not in SHUT:
                    shut.pop(room, None)
                mode[room] = m
            if step.now < start or step.now > end:
                continue
            view = step.view
            firing = (step.now - view.flame_on_ts
                      if view.lit and view.flame_on_ts and step.zones and not own_on else None)
            decision = self.ctrl.step(C.ControllerInputs(
                now=step.now, mode="auto", vacation=False, view=view, events=step.events,
                tado_heat_shown=own_on, zones_calling=step.zones, room_burn_firing_s=firing,
                room_heatup_episodes=dict(episodes), room_stopped_ts=stopped,
                someone_home=True, pause_points=tuple(step.pause_points),
                rooms_shut=dict(shut)))
            while True:
                self.log += [(step.now, line) for line in decision.lines]
                if decision.finished is not None:
                    self.finished.append(decision.finished)
                if decision.command is None:
                    break
                self.commands.append((step.now, decision.command))
                own_on = decision.command.action == "timer_on"
                decision = self.ctrl.command_result(decision.command.action, True, step.now)

    def reasons(self):
        return [(hhmm(t), c.reason) for t, c in self.commands]

    def text(self):
        return "\n".join(line for _, line in self.log)


@pytest.fixture(scope="module")
def live_rules():
    return EighthReplay(fixed=False)


@pytest.fixture(scope="module")
def fixed():
    return EighthReplay(fixed=True)


class TestTheEighthOfDecember:
    def test_the_fixture(self):
        data = recording(60.0, MORNING).data
        second = data["zone_heating_pct"]["second"]
        assert [(hhmm(t), v) for t, v in second if t > utc(8, 4, 20)] == [
            ("04:23:54", 100.0), ("04:53:39", 0.0)]
        modes = data["room_modes"]["second"]
        assert [(hhmm(t), m) for t, m in modes if t > utc(8, 4, 20)] == [
            ("04:23:08", "heat"), ("04:53:08", "coast"), ("04:53:41", "stop")]
        # The extra zone (the master bathroom) heated that morning on its own
        # circuit: the manager read it as not calling, and the replay leaves
        # it out as the live config did.
        extra = data["extra_zone"]
        assert {state for _, state in extra["circuit"]} == {"no_heating_circuit"}
        assert max(v for _, v in extra["heating"]) == 58.0
        assert set(data["zone_heating_pct"]) == {"living", "master", "second", "study"}
        live = [line for _, line in data["activity"]]
        assert "Buffer run: a cut-out with hot water on, the cylinder takes no more; no " \
               "buffer attempt for 30 min" in live
        assert "06:30 run at 06:30 missed (more than 30 min late)" in live

    def test_2_28_5_is_reproduced(self, live_rules):
        """The live morning: the false "full" at 04:54:53, the buffer run at
        06:23:14 in place of the anchor's early start, the false cut-out at
        07:04:32 and the anchor missed."""
        assert live_rules.reasons() == [
            ("04:32:14", "buffer"), ("04:54:53", "cut_out"),
            ("06:23:14", "buffer"), ("07:04:32", "cut_out")]
        text = live_rules.text()
        assert text.count("Buffer run: a cut-out with hot water on, the cylinder takes no "
                          "more; no buffer attempt for 30 min") == 2
        assert "06:30 run at 06:30 missed (more than 30 min late)" in text
        first = live_rules.finished[0]
        assert first.stop_reason is Reason.CUT_OUT and first.counts_as_reheat
        # The live lines, against the replay (its ticks fall on the minute).
        live = recording(60.0, MORNING).data["activity"]
        assert [round(t) for t, line in live if line.startswith("Hot water run ends")] == [
            round(utc(8, 4, 54, 53.472607)), round(utc(8, 7, 4, 32.56733))]

    def test_now_04_54_is_the_rooms_call_ending(self, fixed):
        assert fixed.reasons()[:2] == [("04:32:14", "buffer"), ("04:54:53", "room_call_ended")]
        first = fixed.finished[0]
        assert first.stop_reason is Reason.ROOM_CALL_ENDED and not first.counts_as_reheat
        assert ("Hot water run ends: the room's call ended (second stopped calling 105 s "
                "before a cut-out: the room's valve closing, not a full cylinder), first burn "
                "20.5 min") in fixed.text()
        assert "the cylinder takes no more" not in fixed.text()

    def test_now_the_06_30_anchor_runs(self, fixed):
        """No reheat booked at 04:54, so the anchor's own rules: in the 15
        min before it, it joins the living room's burn under way (firing
        since 06:06)."""
        (t, command) = fixed.commands[2]
        assert (hhmm(t), command.reason) == ("06:15:00", "join")
        assert "06:30 anchor joined a room burn firing for 10 min" in fixed.text()
        assert "missed" not in fixed.text()

    def test_after_06_15_the_recording_is_open_loop(self, fixed):
        """The pipes after 06:15 are those of a boiler that got no hot water
        until 06:23:14: the join run ends at the room's 06:23:14 cut-out (S3)
        and the replay's later runs say nothing of what the cylinder would
        have done.  What holds: no cut-out at 07:04, the real one at 07:12:49
        starts a buffer attempt, and the run ends by its rules."""
        reasons = fixed.reasons()
        assert ("07:04:32", "buffer") not in reasons and ("07:04:32", "cut_out") not in reasons
        assert ("07:12:49", "buffer") in reasons
        assert fixed.ctrl.run is None

    @pytest.mark.parametrize("phase", [7.0, 23.0, 41.0, 59.0])
    def test_at_other_tick_phases(self, phase):
        old = EighthReplay(fixed=False, phase=phase)
        new = EighthReplay(fixed=True, phase=phase)
        assert [r for _, r in old.reasons()][:2] == ["buffer", "cut_out"]
        assert [r for _, r in new.reasons()][:3] == ["buffer", "room_call_ended", "join"]
        assert "missed" in old.text() and "missed" not in new.text()


# ----------------------------------------------------------------------
# Through the manager
# ----------------------------------------------------------------------


async def eighth_rig(monkeypatch, *, fixed):
    """The real manager on the recorded morning (every report, every room's
    heating % and regulator mode, our own switch-ons on the simulated Tado),
    from the live state at 04:20.  ``fixed`` False: both rules of 2.28.6 off,
    as 2.28.5 ran."""
    from tests.hotwater_rig import Rig, controller_mod, hw_entity
    if not fixed:
        params = importlib.import_module("roomstat_e2e.parameters")
        real_cfg = hw_entity.config_from_options

        def cfg_2285(options):
            cfg, gas = real_cfg(options)
            return dataclasses.replace(cfg, buffer_room_gone_s=0.0), gas

        monkeypatch.setattr(hw_entity, "config_from_options", cfg_2285)
        # (2.28.9: the manager builds the observer's settings from the
        # boiler's flow setting.)
        monkeypatch.setattr(hw_entity, "observer_config_for",
                            lambda setting: dataclasses.replace(
                                params.observer_config_for(setting), cutout_fall_c=0.0))
    start = utc(8, 4, 20)
    rig = await Rig.create(monkeypatch, start=start, start_entity=False, options={
        "hw_anchor_1": "06:30", "hw_anchor_2": "14:00", "hw_anchor_3": "21:00",
        "hw_full_cycle_weekday": "sat"})
    rig.prime_recording(start, outside=False, fixture=MORNING)
    await rig.build()
    rig.manager.controller._load(
        {"version": controller_mod.SAVE_VERSION, "last_full_cycle_ts": T(5, 6, 30),
         "last_reheat": {"kind": "join", "started_ts": T(7, 20, 50, 17),
                         "stopped_ts": T(7, 20, 59, 4), "stop_reason": "efficient",
                         "counts_as_reheat": True, "store_estimate_c": 53.0},
         "last_buffer_end_ts": T(8, 4, 5, 42)}, start)
    await rig.replay(start, utc(8, 7, 45), outside=False, fixture=MORNING)
    return rig


def _aio(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        asyncio.run(fn(*args, **kwargs))
    return wrapper


def rig_lines(rig):
    return [e.text for e in reversed(rig.manager.activity.entries())]


@e2e
class TestTheEighthThroughTheManager:
    @_aio
    async def test_2_28_5_is_reproduced(self, monkeypatch):
        rig = await eighth_rig(monkeypatch, fixed=False)
        starts = [hhmm(t) for t, *_ in rig.starts()]
        stops = [hhmm(t) for t, *_ in rig.stops()]
        assert starts == ["04:32:14", "06:23:14"]
        assert stops == ["04:54:53", "07:04:32"]
        text = "\n".join(rig_lines(rig))
        assert text.count("the cylinder takes no more") == 2
        assert "06:30 run at 06:30 missed (more than 30 min late)" in text

    @_aio
    async def test_now(self, monkeypatch):
        rig = await eighth_rig(monkeypatch, fixed=True)
        starts = [hhmm(t) for t, *_ in rig.starts()]
        stops = [hhmm(t) for t, *_ in rig.stops()]
        assert starts[:2] == ["04:32:14", "06:15:00"]
        assert stops[0] == "04:54:53"
        text = "\n".join(rig_lines(rig))
        # The regulator's coast at 04:53:08.8 is when the load went (its event
        # steps the manager at once), 104.7 s before the flame-out was seen.
        assert ("Hot water run ends: the room's call ended (second stopped calling 105 s "
                "before a cut-out: the room's valve closing, not a full cylinder)") in text
        assert "06:30 anchor joined a room burn firing" in text
        assert "missed" not in text
        assert "07:04" not in " ".join(stops)
        first = rig.manager.stats.runs()[0]
        assert first["stop_reason"] == "room_call_ended" and not first["counts_as_reheat"]
        # The 04:54 cut-out stays in the statistics: the boiler did cut out.
        records = [(hhmm(r.start_ts), hhmm(r.end_ts), r.ended_by)
                   for r in rig.manager.stats.records() if utc(8, 4, 30) < r.start_ts < utc(8, 5, 0)]
        assert records == [("04:33:54", "04:54:23", "cut_out")]
        # And so does the overlay's verdict on the attempt: the cut-out came
        # with hot water on after the room's call (the room alone would have
        # ended by its call), so it counts against the overlay, as live.
        assert ("Second buffer attempt with hot water: 1 cut-out against 3.6 expected without "
                "it in 21 min of call") in text
        live = [line for _, line in recording(60.0, MORNING).data["activity"]]
        assert any(line.startswith("Second Bedroom Thermostat buffer attempt with hot water: 1 "
                                   "cut-out against 3.6 expected without it in 21 min of call")
                   for line in live)


# ----------------------------------------------------------------------
# Review fixes (2.28.6)
# ----------------------------------------------------------------------


class TestTheWordsAfterTheRoomsCutOut:
    """MINOR 1: a buffer run the rule ended did end at a cut-out with hot
    water on.  Its cylinder may be at its thermostat, so the next anchor may
    find no flame: that alarm keeps the words "the cylinder may simply be
    full" (within ``satisfied_max_age_s``), as when 2.28.5 booked the
    cut-out."""

    def _after(self):
        from tests.test_hotwater_buffer_after_reheat import DAY, day_after
        from tests.test_hotwater_controller import reheat_summary
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        b.cut_out(60)
        b.burn(150, ret=60.0)
        b.run_to(b.now + 600, ret=60.0)                   # helped
        b.step(60, zones=frozenset())                      # the room's zone reads 0
        b.cut_out(74)
        assert b.reasons[-2:] == ["buffer", "room_call_ended"]
        b.run_to(b.now + 60, zones=frozenset(), lit=False)
        return b, DAY

    def test_the_field_is_set_and_nothing_else_moves(self):
        b, _day = self._after()
        assert b.c._buffer_cut_out_ts == b.finished[-1].stopped_ts
        assert not b.finished[-1].counts_as_reheat
        assert b.c.last_reheat.kind != "buffer" and b.c.buffer_lockout_until is None

    def test_a_no_flame_after_it_keeps_the_words(self):
        b, day = self._after()
        cut = b.c._buffer_cut_out_ts
        b.run_to(T(day, 14, 25))
        assert b.reasons[-2:] == ["anchor", "no_flame"]
        assert b.finished[-1].outcome == "no_flame" and b.c.no_flame
        line = b.lines_with("the boiler did not fire")[-1]
        assert line.endswith(f"; a buffer run ended at a cut-out at {hhmm(cut)[:5]}, so the "
                             "cylinder may simply be full: if the taps run hot, nothing is "
                             "wrong")

    def test_not_after_a_run_the_hold_ended(self):
        from tests.test_hotwater_buffer_after_reheat import DAY, buffer_then, day_after
        from tests.test_hotwater_controller import reheat_summary
        b = day_after(reheat_summary(T(DAY, 7, 15)), now=T(DAY, 7, 20))
        buffer_then(b, "room")
        assert b.reasons[-1] == "room_call_ended" and b.c._buffer_cut_out_ts is None


class TestTheFullCycleKeepsTheEventsTime:
    """MINOR 5: an unflagged cut-out's ending gives the full cycle's first
    cut-out the ending's time (the flame-out + 120 s), as in 2.28.5; only a
    buffer run's rule reads the flame-out's own time."""

    def test_the_first_cut_out_time(self):
        judge = J.RunJudge(CFG, "anchor", 1000.0, full_cycle=True)
        judge.update(_view(1010.0, lit=True, flame_on=1005.0), [_on(1005.0)],
                     hot_water_only=True)
        judge.update(_view(2000.0), [out(2000.0, fast=False)], hot_water_only=True)
        ended = _ended(2120.0, "cut_out", out_ts=2000.0)
        assert judge.update(_view(2120.0), [ended], hot_water_only=True) is None
        assert judge.first_cut_out_ts == 2120.0


def _five_dec_modes(rec):
    """The living room's regulator on 5 Dec evening, from its zone: heat when
    the zone went to 100 % (19:12:49, the command a few seconds before) and
    coast at 19:42:04 (review of 2.28.6, MINOR 3: the regulator's own
    record)."""
    start = rec.data["flow"][0][0]
    return {"living": [[start, "stop"], [utc(5, 19, 12, 40), "heat"],
                       [utc(5, 19, 42, 4), "coast"]]}


class TestTheFifthOfDecemberAt1942:
    """MINOR 3: the living room's regulator went to coast at 19:42:04, its
    zone read 0 % at 19:42:11, but the flow had peaked at 19:41:13 and the
    flame-out was seen at 19:42:13: 9 s and 2 s.  The valve did not cause
    that cut-out: the buffer attempt fails at it, at every tick phase."""

    @pytest.mark.parametrize("phase", [0.0, 11.0, 13.0, 29.0, 47.0, 59.0])
    @pytest.mark.parametrize("anchors", [("07:00", "14:00", "21:00"), ("06:30", "14:00", "21:00")])
    def test_it_stays_a_real_cut_out(self, phase, anchors):
        rec = recording(60.0, "pipes_2026_12_05_evening.json")
        start = rec.data["flow"][0][0] + 1
        ctrl = C.HotWaterController(dataclasses.replace(CFG, anchors=anchors), UTC)
        replay = EighthReplay(fixture="pipes_2026_12_05_evening.json", phase=phase,
                              start=start, end=rec.data["flow"][-1][0], ctrl=ctrl,
                              modes=_five_dec_modes(rec))
        ends = [(hhmm(t), c.reason) for t, c in replay.commands if c.action == "auto"]
        assert ("19:42:13", "buffer_failed") in ends
        assert "room_call_ended" not in [r for _, r in ends]
        assert replay.ctrl.buffer_lockout_until is not None

    def test_without_the_lower_bound_it_would_be_the_rooms(self):
        rec = recording(60.0, "pipes_2026_12_05_evening.json")
        start = rec.data["flow"][0][0] + 1
        ctrl = C.HotWaterController(dataclasses.replace(CFG, buffer_room_gone_min_s=0.0), UTC)
        replay = EighthReplay(fixture="pipes_2026_12_05_evening.json", phase=11.0,
                              start=start, end=rec.data["flow"][-1][0], ctrl=ctrl,
                              modes=_five_dec_modes(rec))
        ends = [(hhmm(t), c.reason) for t, c in replay.commands if c.action == "auto"]
        assert ("19:42:13", "room_call_ended") in ends


@e2e
class TestARoomFirstSeenShut:
    """MINOR 6: a room the manager first sees in coast or stop (at start-up,
    after a restart) has no known moment it shut, so it is not in
    ``rooms_shut``: for 3 min after a restart a resumed buffer run's cut-out
    is not the room's for that alone."""

    @_aio
    async def test_first_seen_in_stop_is_left_out(self, monkeypatch):
        from tests.hotwater_rig import Rig
        rig = await Rig.create(monkeypatch, start=T(8, 9, 0), start_entity=False)
        rig.add_room("living")
        rig.room_mode("living", "stop", silent=True)
        await rig.build()
        await rig.advance(60)
        assert rig.manager._room_shut == {}
        rig.room_mode("living", "stop")                    # seen again: still unknown
        await rig.hass.settle()
        assert rig.manager._room_shut == {}
        rig.room_mode("living", "heat")
        await rig.hass.settle()
        rig.room_mode("living", "coast")
        await rig.hass.settle()
        assert rig.manager._room_shut == {"living": rig.clock.now}
        await rig.restart()
        await rig.advance(60)
        assert rig.manager._room_shut == {}
