"""A buffer run and the zones' heating sensors, through the real manager
(2.28.1, review 7 MAJOR 1 and MINOR 5).

The Tado integration's sensors are ``CoordinatorEntity`` sensors: one failed
refresh marks every zone unavailable until the next (the owner's instance
refreshes about every 3 min, and 30 s after each command), and a valve that
pulses in hold can show 0 % for one poll.  Before the fix a single such
reading ended a running buffer run at once ("no room calls"), and the
episode rule then kept the room cycling for the rest of its heat-up
(review 7, ``review7/e2e/test_blip.py``: the auto at 06:40:00).

Now a zone not known keeps its last known value for ``zone_unknown_keep_s``
(600 s), and "no room calls" ends a buffer run only after
``buffer_room_end_hold_s`` (240 s) of no zone calling.

The recorded 5 Dec morning (default options, the old windows as outside
heat) starts a buffer attempt at 06:38:47; the recorded pipes after it are
open loop and end it at the 06:44:35 cut-out, so after 06:40 the tests feed
steady pipes of a lit burner (no cut-out) and drive the living room's
heating sensor by hand.
"""
from __future__ import annotations

import dataclasses

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import utc
from tests.test_hotwater_controller import CFG, Bench, C, Kind, T, on
from tests.test_hotwater_entity import aio, hm, lines, recorded_day

pytestmark = e2e

ROOM = "living"


async def buffer_run_at_06_40(monkeypatch):
    start = utc(5, 5, 0)
    rig = await recorded_day(monkeypatch, start, outside=True)
    await rig.replay(start, utc(5, 6, 40))
    run = rig.manager.controller._run
    assert run is not None and run.kind.value == "buffer"
    assert [hm(t) for t, *_ in rig.starts()][-1] == "06:38:47"
    return rig


async def lit(rig, until):
    """A burner lit steadily (no cut-out) until ``until``, reported every 20 s."""
    await rig.burn(until - rig.clock.now, flow=65.0, ret=57.0, step=20.0)


def heating(rig):
    return rig.rooms[ROOM].heating


def buffer_stops(rig):
    return [t for t, *_ in rig.stops() if t > utc(5, 6, 38, 47)]


class TestABlipDoesNotEndABufferRun:
    @aio
    async def test_the_reviewers_unavailable_reading_no_longer_ends_it(self, monkeypatch):
        # review7/e2e/test_blip.py: unavailable at 06:40 ended it at once.
        rig = await buffer_run_at_06_40(monkeypatch)
        await rig.set(heating(rig), "unavailable")
        await rig.advance(5)
        assert buffer_stops(rig) == []
        await lit(rig, utc(5, 6, 42))                  # one refresh later
        await rig.set(heating(rig), "100")
        await lit(rig, utc(5, 7, 10))
        assert buffer_stops(rig) == []
        assert rig.manager.controller._run.kind.value == "buffer"
        assert not any("no room has called" in line or "no room calls any more" in line
                       for line in lines(rig))

    @aio
    async def test_one_poll_at_0_does_not_end_it(self, monkeypatch):
        rig = await buffer_run_at_06_40(monkeypatch)
        await rig.set(heating(rig), "0")
        await lit(rig, utc(5, 6, 43))                  # one 3-min poll at 0
        await rig.set(heating(rig), "100")
        await lit(rig, utc(5, 7, 10))
        assert buffer_stops(rig) == []
        assert rig.manager.controller._run.kind.value == "buffer"

    @aio
    async def test_unavailable_longer_than_the_keep_time_ends_it_after_the_hold(
            self, monkeypatch):
        rig = await buffer_run_at_06_40(monkeypatch)
        await rig.set(heating(rig), "unavailable")
        gone = rig.clock.now
        await lit(rig, utc(5, 7, 10))
        (stop,) = buffer_stops(rig)
        # Kept calling for 600 s from its last known reading (the step
        # before 06:40), then the 240-s hold: about 14 min after it went.
        assert gone + 600 + 240 - 60 <= stop <= gone + 600 + 240 + 60
        assert any("Hot water run ends: no room has called for heat for 4 min" in line
                   for line in lines(rig))

    @aio
    async def test_a_room_that_really_stops_ends_it_after_the_hold(self, monkeypatch):
        rig = await buffer_run_at_06_40(monkeypatch)
        await rig.set(heating(rig), "0")
        stopped = rig.clock.now
        await lit(rig, utc(5, 6, 50))
        (stop,) = buffer_stops(rig)
        assert stopped + 240 <= stop <= stopped + 240 + 60
        summary = rig.manager.controller.last_reheat
        assert summary is None or summary.kind != "buffer"      # no reheat
        assert any("Buffer attempt helped" in line or "Buffer attempt ended" in line
                   for line in lines(rig))
        assert rig.entity.extra_state_attributes["store_estimate_is_minimum"] is True
        assert rig.own_on is False


class TestTheZonesAsTheManagerReadsThem:
    @aio
    async def test_unavailable_and_unknown_are_not_known_and_kept_for_the_keep_time(
            self, monkeypatch):
        rig = await buffer_run_at_06_40(monkeypatch)
        manager = rig.manager
        now = rig.clock.now
        calling, unknown = manager._zone_states(now)
        assert ROOM in calling and unknown == frozenset()
        keep = CFG.zone_unknown_keep_s
        for state in ("unavailable", "unknown"):          # kept calling: known
            rig.hass.put(heating(rig), state)
            calling, unknown = manager._zone_states(now + 1)
            assert ROOM in calling and ROOM not in unknown
        calling, unknown = manager._zone_states(now + keep)
        assert ROOM in calling and ROOM not in unknown
        calling, unknown = manager._zone_states(now + keep + 1)   # no reading in the keep
        assert ROOM not in calling and ROOM in unknown
        rig.hass.put(heating(rig), "0")                  # a real 0 is not calling
        later = now + keep + 2
        calling, unknown = manager._zone_states(later)
        assert ROOM not in calling and ROOM not in unknown
        rig.hass.put(heating(rig), "unavailable")        # kept as known not calling
        calling, unknown = manager._zone_states(later + keep)
        assert ROOM not in calling and ROOM not in unknown
        calling, unknown = manager._zone_states(later + keep + 1)
        assert ROOM not in calling and ROOM in unknown

    @aio
    async def test_an_extra_zone_not_known(self, monkeypatch):
        from tests.hotwater_rig import Rig

        extra = [{"heating_entity_id": "sensor.bath_heating",
                  "circuit_entity_id": "select.bath_circuit"}]
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 40), options={"hw_extra_zones": extra})
        bath = "sensor.bath_heating"
        reads = rig.manager._zone_reads
        rig.hass.put("select.bath_circuit", "heating_circuit")
        rig.hass.put(bath, "50")
        assert reads()[bath] is True
        rig.hass.put("select.bath_circuit", "unavailable")      # the circuit not known
        assert reads()[bath] is None
        rig.hass.put("select.bath_circuit", "no_heating_circuit")
        assert reads()[bath] is False
        rig.hass.put("select.bath_circuit", "heating_circuit")
        rig.hass.put(bath, "unknown")                            # the sensor not known
        assert reads()[bath] is None
        rig.hass.put(bath, "0")                                  # a real 0, circuit or not
        rig.hass.put("select.bath_circuit", "unavailable")
        assert reads()[bath] is False

    @aio
    async def test_the_controller_is_told_the_zones_not_known(self, monkeypatch):
        rig = await buffer_run_at_06_40(monkeypatch)
        rig.hass.put(heating(rig), "unavailable")
        now = rig.clock.now
        inputs = rig.manager._inputs(rig.manager.observer.view(now), [])
        assert ROOM in inputs.zones_calling and ROOM not in inputs.zones_unknown
        later = now + CFG.zone_unknown_keep_s + 61
        inputs = rig.manager._inputs(rig.manager.observer.view(later), [])
        assert ROOM not in inputs.zones_calling and ROOM in inputs.zones_unknown


# ----------------------------------------------------------------------
# A zone not known is never "no zone calling" for a flame's proof, nor for
# the full cycle's pause
# ----------------------------------------------------------------------


class UnknownBench(Bench):
    def __init__(self, start, **state):
        self.unknown = frozenset()
        super().__init__(start, **state)

    def inputs(self, events=()):
        return dataclasses.replace(super().inputs(events), zones_unknown=self.unknown)


class TestAZoneNotKnownMayCall:
    def _anchor(self, unknown):
        b = UnknownBench(T(8, 6, 58), answer_shows=False, unknown=unknown)
        b.run_to(T(8, 7, 0))
        send = b.c._run.first_sent_ts
        b.step(60, events=[on(send + 120)], lit=True, flame_on=send + 120)
        b.step(60)
        return b.c._run

    def test_a_flame_with_a_zone_not_known_confirms_nothing(self):
        run = self._anchor(frozenset({ROOM}))
        assert not run.confirmed and run.confirmed_by is None

    def test_the_same_flame_with_every_zone_known_confirms(self):
        run = self._anchor(frozenset())
        assert run.confirmed and run.confirmed_by == "flame"

    @pytest.mark.parametrize("unknown, done", [(False, True), (True, False)])
    def test_the_full_cycles_pause_needs_every_zone_known(self, unknown, done):
        from tests.pure_modules import boiler, hotwater_judge

        judge = hotwater_judge.RunJudge(CFG, "anchor", 0.0, full_cycle=True)
        ev = boiler.BurnerEvent
        K = boiler.BurnerEventKind

        def view(ts, is_lit):
            return boiler.ObserverView(ts=ts, flow_c=60.0, return_c=50.0,
                                       flow_slope_c_per_min=0.0, lit=is_lit,
                                       flame_on_ts=None, last_flame_out_ts=None, stale=False)

        judge.update(view(60, True), [ev(60, K.FLAME_ON)], hot_water_only=True)
        judge.update(view(1200, False), [ev(1200, K.FLAME_OUT, likely_cut_out=True,
                                            burn_s=1140, peak_flow_c=69)],
                     hot_water_only=True)
        assert judge.past_first_cut_out
        judge.update(view(1400, False), [], hot_water_only=True, zone_unknown=unknown)
        judge.update(view(1600, True), [ev(1600, K.FLAME_ON, pause_s=400.0)],
                     hot_water_only=True)
        reason = judge.update(view(1800, False), [ev(1800, K.FLAME_OUT, likely_cut_out=True,
                                                     burn_s=200, peak_flow_c=69)],
                              hot_water_only=True)
        assert (reason is hotwater_judge.StopReason.FULL_CYCLE_DONE) is done


def test_the_controller_inputs_default_to_no_zone_unknown():
    assert C.ControllerInputs(now=0.0, mode="auto", vacation=False, view=None,
                              events=[]).zones_unknown == frozenset()


# ----------------------------------------------------------------------
# The fifth review's outage, with rooms (review 7 delta D-MAJOR 2)
# ----------------------------------------------------------------------


def landed_then_all_unavailable(rig, *, rooms_too=True):
    """Review 5's probe: the 07:00 write lands, its zone read raises, and
    Roomstat's refresh 30 s later fails: the zone is unavailable, and (one
    Tado coordinator) the rooms' heating sensors with it."""
    from tests.hotwater_rig import hw_entity
    from tests.test_hotwater_review5 import wrap

    state = {"n": 0}

    async def fn(domain, service, data, real):
        if service == "set_water_heater_timer" and state["n"] == 0:
            state["n"] += 1
            rig.never_shows = True
            await real(domain, service, data)
            raise hw_entity.HomeAssistantError("Error updating Tado zone 0")
        if domain == "homeassistant" and state["n"] == 1:
            state["n"] += 1
            rig.hass.service_calls.append((rig.clock.now, domain, service, dict(data)))
            rig.set_zone_available(False)
            if rooms_too:
                for room in rig.rooms.values():
                    rig.hass.emit(room.heating, "unavailable")
            return True
        return False

    wrap(rig, fn)


async def outage_day(monkeypatch, down_min, *, rooms_gone_at=None):
    from tests.hotwater_rig import Rig
    from tests.test_hotwater_review5 import SlugHouse

    rig = await Rig.create(monkeypatch, start=utc(5, 6, 30), start_entity=False)
    rig.add_room("living")
    rig.add_room("study")
    await rig.build()
    house = SlugHouse(rig, need_s=1500)
    if rooms_gone_at is not None:
        await house.run_to(rooms_gone_at)
        for room in rig.rooms.values():
            rig.hass.emit(room.heating, "unavailable")
    landed_then_all_unavailable(rig)
    await house.run_to(utc(5, 7, 0) + down_min * 60)
    rig.never_shows = False
    rig.set_zone_available(True)
    for room in rig.rooms.values():
        rig.hass.emit(room.heating, "0")
    await house.run_to(utc(5, 13, 0))
    return rig


class TestTheOutageWithTheRooms:
    @pytest.mark.parametrize("down_min", [60, 90])
    @aio
    async def test_the_flame_confirms_the_switch_on_that_landed(self, monkeypatch, down_min):
        # The rooms read 0 a moment before the outage: kept as known not
        # calling, so the 07:01 flame is ours, as in 2.28.0 and review 5.
        rig = await outage_day(monkeypatch, down_min)
        from tests.test_hotwater_review4 import NO_FLAME

        assert [hm(t) for t, *_ in rig.starts()] == ["07:00:00"]   # one switch-on
        last = rig.manager.controller.last_reheat
        assert last is not None and last.kind == "anchor" and hm(last.stopped_ts) == "07:27:00"
        assert last.stop_reason.value == "cut_out"
        c = rig.manager.controller
        assert not c.no_flame and c.warnings == [] and NO_FLAME not in rig.hass.issues
        assert any("so it landed (the zone went unavailable after the call" in line
                   for line in lines(rig))

    @aio
    async def test_rooms_with_no_reading_for_longer_than_the_keep_make_no_proof(
            self, monkeypatch):
        # The trade-off kept: the rooms' sensors gone since 06:40 (no reading
        # in the keep time) may hide a room's call, so the flame is no proof;
        # the zone's own state confirms the run when Tado is back (08:00),
        # and a cylinder the 07:00 write had already filled is then an alarm
        # (loud, never silent), as for any run with no flame.
        rig = await outage_day(monkeypatch, 60, rooms_gone_at=utc(5, 6, 40))
        c = rig.manager.controller
        assert c.last_reheat is None
        assert c.no_flame and "no_flame" in c.warnings
        assert any("Hot water switch-on: the zone shows heat, so it landed" in line
                   for line in lines(rig))
