"""Stop a hot water run by hand (2.28.7) through the real manager, the Stop
button and ``roomstat.hot_water_stop`` on ``tests/hotwater_rig.py``.

The controller's rules are in ``tests/test_hotwater_stop.py``; here: what
goes to Tado, what the entities show, and that nothing comes back by itself.
"""
from __future__ import annotations

import pytest

from tests.ha_harness import e2e
from tests.hotwater_rig import Rig, utc
from tests.test_hotwater_buffer_zones import buffer_run_at_06_40, lit
from tests.test_hotwater_entity import aio, hm, lines
from tests.test_hotwater_review4 import fail_unlanded

pytestmark = e2e

STOP = "hw1_stop"


def stopped_lines(rig):
    return [x for x in lines(rig) if "stopped by hand" in x]


async def anchor_run_burning(monkeypatch):
    """The 14:00 anchor started and burning for 10 min."""
    rig = await Rig.create(monkeypatch, start=utc(5, 13, 50))
    await rig.platforms()
    await rig.cool(600)
    assert [hm(t) for t, *_ in rig.starts()] == ["14:00:00"]
    await rig.burn(600)
    assert rig.manager.controller.phase.value == "heating"
    assert rig.entity.extra_state_attributes["run_can_stop"] is True
    return rig


class TestAnAnchorRunStoppedMidBurn:
    @aio
    async def test_the_button_hands_the_zone_back(self, monkeypatch):
        rig = await anchor_run_burning(monkeypatch)
        pressed = rig.clock.now
        await rig.entities[STOP].async_press()
        (stop,) = rig.stops()
        assert stop[0] == pressed and stop[3] == {
            "entity_id": "water_heater.hot_water", "operation_mode": "auto"}
        assert rig.own_on is False
        assert rig.hass.states.get("water_heater.hot_water").state == "auto"
        attrs = rig.entity.extra_state_attributes
        assert attrs["run_can_stop"] is False and attrs["phase"] == "idle"
        assert attrs["run_kind"] is None and attrs["last_reheat_at"] is None
        assert attrs["next_run_at"] == "2026-12-05T21:00:00+00:00"
        assert rig.manager.controller_warnings() == []
        (line,) = stopped_lines(rig)
        assert line == ("14:10  Hot water run (14:00 anchor) stopped by hand after 10 min: "
                        "handing it back to Tado; not counted as a reheat; no early, join, "
                        "buffer or arrival run until 14:40; the next scheduled run: 21:00; no hot "
                        "water run before 21:00: press Now if you need one")
        # The run is booked by the statistics with its reason, no saving.
        (run,) = [r for r in rig.manager.stats.runs() if r["kind"] == "anchor"]
        assert run["stop_reason"] == "stopped_by_hand" and run["counts_as_reheat"] is False

    @aio
    async def test_nothing_comes_back_by_itself_and_the_next_anchor_runs(self, monkeypatch):
        rig = await anchor_run_burning(monkeypatch)
        await rig.entities[STOP].async_press()
        await rig.cool(3600)
        assert len(rig.starts()) == 1 and len(rig.stops()) == 1
        await rig.advance_to(utc(5, 21, 0, 30))
        assert [hm(t) for t, *_ in rig.starts()] == ["14:00:00", "21:00:00"]

    @aio
    async def test_a_second_press_says_why_it_does_nothing(self, monkeypatch):
        from homeassistant.exceptions import ServiceValidationError

        rig = await anchor_run_burning(monkeypatch)
        await rig.entities[STOP].async_press()
        with pytest.raises(ServiceValidationError, match="Hot water not stopped: no hot water "
                                                         "run of Roomstat's is on") as info:
            await rig.entities[STOP].async_press()
        assert info.value.translation_key == "hw_stop_refused"
        assert len(rig.stops()) == 1
        assert any("Hot water run not stopped: no hot water run of Roomstat's is on" in x
                   for x in lines(rig))

    @aio
    async def test_the_service_does_the_same(self, monkeypatch):
        rig = await anchor_run_burning(monkeypatch)
        await rig.service("hot_water_stop")
        assert len(rig.stops()) == 1 and rig.own_on is False
        from homeassistant.exceptions import ServiceValidationError

        with pytest.raises(ServiceValidationError, match="Hot water not stopped"):
            await rig.service("hot_water_stop")

    @aio
    async def test_a_restart_while_the_hand_back_is_out(self, monkeypatch):
        """The hand-back cannot be sent (the zone unavailable): the stop is
        saved, and a restart sends the ``auto`` again once Tado is back."""
        rig = await anchor_run_burning(monkeypatch)
        rig.set_zone_available(False)
        await rig.entities[STOP].async_press()
        assert rig.stops() == [] and rig.own_on is True          # not sent: still on
        assert rig.manager.controller._stop is not None
        await rig.crash()
        rig.set_zone_available(True)
        await rig.advance(60)
        (stop,) = rig.stops()
        assert rig.own_on is False
        assert any("a run was ending when Home Assistant restarted: sending auto again" in x
                   for x in lines(rig))
        assert rig.manager.controller.hand_stop_until is not None
        await rig.cool(1800)
        assert len(rig.starts()) == 1

    @aio
    async def test_a_hand_back_whose_answer_is_unknown(self, monkeypatch):
        from tests.test_hotwater_review3 import landed_then

        rig = await anchor_run_burning(monkeypatch)
        landed_then(rig, actions=("set_operation_mode",))
        await rig.entities[STOP].async_press()
        (stop,) = rig.stops()
        assert rig.own_on is False
        assert any("Hot water auto: no answer within 60 s; it may have landed" in x
                   for x in lines(rig))
        await rig.cool(900)
        # Taken once the zone showed no heat: never sent again, no warning.
        assert len(rig.stops()) == 1
        assert "stop_unconfirmed" not in rig.manager.controller_warnings()


class TestOtherRuns:
    @aio
    async def test_a_buffer_run(self, monkeypatch):
        rig = await buffer_run_at_06_40(monkeypatch)
        await rig.platforms()
        await lit(rig, utc(5, 6, 42))
        await rig.entities[STOP].async_press()
        assert hm(rig.stops()[-1][0]) == "06:42:00" and rig.own_on is False
        ctrl = rig.manager.controller
        assert ctrl.buffer_attempts_today[-1][1] == "stopped"
        assert ctrl.store_estimate_is_minimum is True
        # No buffer attempt (or early start) while the hold lasts, whatever
        # the rooms do.
        before = len(rig.starts())
        await rig.replay(utc(5, 6, 42), utc(5, 7, 11, 59))
        assert len(rig.starts()) == before
        (run,) = [r for r in rig.manager.stats.runs() if r["kind"] == "buffer"]
        assert run["stop_reason"] == "stopped_by_hand"

    @aio
    async def test_an_owed_run_is_given_up_and_handed_back(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 50))
        await rig.platforms()
        fail_unlanded(rig, utc(5, 9, 0))
        await rig.cool(20 * 60)                                  # 07:10, owed
        assert any("Tado did not take it" in x for x in lines(rig))
        tries = len(rig.starts())
        assert tries >= 2
        await rig.entities[STOP].async_press()
        assert rig.stops() and rig.stops()[-1][3]["operation_mode"] == "auto"
        await rig.cool(3 * 3600)
        assert len(rig.starts()) == tries                        # no try after the press
        assert rig.manager.controller.run is None

    @aio
    async def test_a_switch_on_that_could_not_be_sent(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 6, 55))
        await rig.platforms()
        rig.set_zone_available(False)
        await rig.cool(6 * 60)                                   # 07:01, retried each minute
        assert rig.starts() == [] and rig.manager.controller.run is not None
        assert rig.entity.extra_state_attributes["run_can_stop"] is True
        await rig.entities[STOP].async_press()
        assert rig.stops() == []                                 # nothing reached Tado
        assert any("none of its switch-ons reached Tado, so nothing is handed back" in x
                   for x in lines(rig))
        rig.set_zone_available(True)
        await rig.cool(3600)
        assert rig.starts() == [] and rig.stops() == []


class TestRefusals:
    @aio
    async def test_heat_from_the_tado_app_is_left_to_the_app(self, monkeypatch):
        from homeassistant.exceptions import ServiceValidationError

        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        await rig.platforms()
        await rig.cool(120)
        rig.set_outside(True)
        await rig.cool(120)
        assert rig.manager.controller.run.kind == "outside"
        assert rig.entity.extra_state_attributes["run_can_stop"] is False
        with pytest.raises(ServiceValidationError, match="end it in the Tado app"):
            await rig.entities[STOP].async_press()
        assert rig.stops() == [] and rig.outside is True

    @aio
    async def test_the_button_is_always_there_and_has_no_state(self, monkeypatch):
        rig = await Rig.create(monkeypatch, start=utc(5, 9, 0))
        await rig.platforms()
        button = rig.entities[STOP]
        assert rig.platform_of[STOP] == "button" and button.available
        assert getattr(button, "_attr_device_class", None) is None
        assert button._attr_translation_key == "stop"


class TestTheRecorder:
    @aio
    async def test_run_can_stop_changes_only_with_the_phase_or_the_run(self, monkeypatch):
        """``run_can_stop`` adds no row of its own: whenever it changes, a
        recorded attribute (the phase or its reason) changes with it."""
        rig = await anchor_run_burning(monkeypatch)
        entity = rig.entity
        unrec = entity._unrecorded_attributes
        assert "run_can_stop" in unrec

        def read():
            attrs = entity.extra_state_attributes
            return attrs["run_can_stop"], {k: v for k, v in attrs.items() if k not in unrec}

        seen = [read()]
        await rig.burn(300)
        seen.append(read())
        await rig.entities[STOP].async_press()
        seen.append(read())
        await rig.cool(600)
        seen.append(read())
        for (can_a, rec_a), (can_b, rec_b) in zip(seen, seen[1:], strict=False):
            if can_a != can_b:
                assert rec_a != rec_b
