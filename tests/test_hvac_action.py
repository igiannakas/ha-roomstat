"""The thermostat's hvac_action: heating only while the valve is really open
(2.28.8).

12 Dec 2026 03:14: the living room and the second bedroom were on target in
hold, each valve told 0.3-0.5 °C over its own reading ("Holding: on target,
valve pushed 0.3 over its reading … | TRV 16.5 heating | Tado 17.0"), both
zones at 0 % and the boiler idle, and the dashboard read "Heating · Living
Room, Second Bedroom": the thermostat said heating whenever the setpoint was
over the valve's reading.  Now, in order: switched off; the zone's heating
power (above 0 %); the TRV's own hvac_action; only then the setpoint rule.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from tests.ha_harness import _climate, _run, _start, e2e, reset_timers
from tests.tado_plant import POWER, Clock, cycle, room_entity

_ROOT = Path(__file__).parent.parent / "custom_components" / "roomstat"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"hvac_action_{name}", _ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"hvac_action_{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


_ctrl = _load("climate_controllers")
TrvReading = _ctrl.TrvReading
hvac_action_from = _ctrl.hvac_action_from

ASKING = TrvReading("climate.valve", internal_c=16.5, setpoint_c=17.0)   # +0.5
AT_READING = TrvReading("climate.valve", internal_c=16.5, setpoint_c=16.5)
UNKNOWN = TrvReading("climate.valve")


def _action(pct=None, trv=ASKING, off=False):
    return hvac_action_from(switched_off=off, heating_pct=pct, trv=trv)


# ---------------------------------------------------------------------------
# The rule (HA-free)
# ---------------------------------------------------------------------------

class TestTheRule:
    @pytest.mark.parametrize("pct", [None, 0.0, 40.0, 100.0])
    @pytest.mark.parametrize("heating", [None, True, False])
    def test_switched_off_is_off_whatever_the_valve(self, pct, heating):
        trv = TrvReading("climate.valve", 16.5, 17.0, heating=heating)
        assert _action(pct, trv, off=True) == "off"

    def test_the_heating_power_at_0_is_idle_however_far_the_push(self):
        """The owner's 03:14 case: the setpoint over the reading, the zone
        at 0 %."""
        assert _action(0.0) == "idle"
        assert _action(0, TrvReading("v", 16.5, 25.0)) == "idle"

    @pytest.mark.parametrize("pct", [0.5, 1, 5.0, 40.0, 100.0])
    def test_any_heating_power_above_0_is_heating(self, pct):
        """Above 0, as the hot water side reads a zone calling for heat,
        even with the setpoint under the reading."""
        assert _action(pct, AT_READING) == "heating"
        assert _action(pct, TrvReading("v", 16.5, 5.0)) == "heating"

    def test_the_heating_power_wins_over_the_trvs_own_word(self):
        assert _action(0.0, TrvReading("v", 16.5, 17.0, heating=True)) == "idle"
        assert _action(30.0, TrvReading("v", 16.5, 17.0, heating=False)) == "heating"

    @pytest.mark.parametrize("bad", [
        None, "unavailable", "unknown", "40", float("nan"), float("inf"),
        float("-inf"), True, False, object(),
    ])
    def test_an_unusable_heating_power_falls_through_to_the_trv(self, bad):
        assert _action(bad, TrvReading("v", 16.5, 17.0, heating=False)) == "idle"
        assert _action(bad, TrvReading("v", 16.5, 16.5, heating=True)) == "heating"

    @pytest.mark.parametrize("bad", [None, "unknown", float("nan"), True])
    def test_nothing_known_about_the_valve_keeps_the_setpoint_rule(self, bad):
        assert _action(bad, ASKING) == "heating"
        assert _action(bad, AT_READING) == "idle"
        assert _action(bad, TrvReading("v", 16.5, 16.55)) == "idle"      # the margin
        assert _action(bad, TrvReading("v", 16.5, 16.56)) == "heating"
        assert _action(bad, UNKNOWN) == "idle"
        assert _action(bad, TrvReading("v", 16.5, None)) == "idle"
        assert _action(bad, TrvReading("v", None, 17.0)) == "idle"

    @pytest.mark.parametrize("heating, want", [(True, "heating"), (False, "idle")])
    def test_the_trvs_own_word_wins_over_the_setpoint(self, heating, want):
        assert _action(None, TrvReading("v", 16.5, 17.0, heating=heating)) == want
        assert _action(None, TrvReading("v", 16.5, 16.0, heating=heating)) == want

    def test_a_valve_off_or_on_its_schedule_reads_by_the_same_order(self):
        """The real valve state wins: an off valve (no setpoint) or one on
        its Tado schedule showing a setpoint over its reading."""
        off = TrvReading("v", 16.5, None, off=True)
        sched = TrvReading("v", 16.5, 19.0, scheduled=True)
        assert _action(None, off) == "idle"
        assert _action(None, sched) == "heating"                 # nothing else known
        assert _action(0.0, sched) == "idle"
        assert _action(None, TrvReading("v", 16.5, 19.0, scheduled=True, heating=False)) == "idle"
        assert _action(60.0, off) == "heating"                   # a valve that kept heating


# ---------------------------------------------------------------------------
# Through the entity
# ---------------------------------------------------------------------------

@pytest.fixture
def _timers():
    reset_timers()
    yield
    reset_timers()


def _room(monkeypatch, options, *, power, trv_heating):
    """A room inside its band (20.42 against 20.5) with its valve reading
    16.5, as the living room at 03:14: the hold pushes the valve 0.3-0.5
    over its reading.  The coordinator data as __init__.py builds it; None
    for ``power`` is what it holds with no sensor set or an unusable
    value."""
    clock = Clock(monkeypatch)
    ent = room_entity(options)
    ent.coordinator.data = {
        "room_temp": 20.42, "room_temp_ts": clock.now,
        "tado_internal_temp": 16.5, "tado_setpoint": 17.0,
        "tado_min_temp": 5.0, "tado_max_temp": 25.0,
        "tado_off": False, "tado_cloud": True, "tado_scheduled": False,
        "tado_heating": trv_heating,
        "fallback_internal_temp": None, "fallback_setpoint": None,
        "heating_power": power, "heating_power_ts": clock.now if power is not None else None,
        "heating_power_reported_ts": clock.now if power is not None else None,
    }
    _run(_start(ent))
    return ent, clock


def _hold_on_target(ent, clock):
    """Minute cycles until the room holds on target; the valve then shows
    the command, over its reading."""
    for _ in range(5):
        clock.tick(60.0)
        ent.coordinator.data["room_temp_ts"] = clock.now
        cycle(ent)
        sent = [d for dom, svc, d in ent.hass.service_calls
                if dom == "climate" and svc == "set_temperature"]
        if sent:
            ent.coordinator.data["tado_setpoint"] = float(sent[-1]["temperature"])
    assert ent._reg_state.mode == "hold"
    assert 16.5 + 0.25 <= ent.coordinator.data["tado_setpoint"] <= 16.5 + 0.6


@e2e
@pytest.mark.usefixtures("_timers")
class TestThroughTheEntity:
    def test_the_owners_0314_case_reads_idle(self, monkeypatch):
        """Hold on target, the valve told over its reading, the zone at 0 %
        (the Tado entity itself saying heating, as the TRV column read)."""
        ent, clock = _room(monkeypatch, {"heating_power_entity_id": POWER},
                           power=0.0, trv_heating=True)
        _hold_on_target(ent, clock)
        assert ent.hvac_action == _climate.HVACAction.IDLE

    def test_the_same_with_the_zone_at_40_reads_heating(self, monkeypatch):
        ent, clock = _room(monkeypatch, {"heating_power_entity_id": POWER},
                           power=0.0, trv_heating=False)
        _hold_on_target(ent, clock)
        ent.coordinator.data["heating_power"] = 40.0
        assert ent.hvac_action == _climate.HVACAction.HEATING

    def test_an_unusable_heating_power_falls_to_the_trv(self, monkeypatch):
        """The coordinator holds None for an unavailable or non-numeric
        sensor (heating_report)."""
        ent, clock = _room(monkeypatch, {"heating_power_entity_id": POWER},
                           power=None, trv_heating=False)
        _hold_on_target(ent, clock)
        assert ent.hvac_action == _climate.HVACAction.IDLE

    @pytest.mark.parametrize("trv_heating, want", [
        (False, "idle"), (True, "heating"),
    ])
    def test_no_heating_sensor_the_trvs_own_word(self, monkeypatch, trv_heating, want):
        ent, clock = _room(monkeypatch, {}, power=None, trv_heating=trv_heating)
        _hold_on_target(ent, clock)
        assert ent.hvac_action == _climate.HVACAction(want)

    def test_neither_known_keeps_the_setpoint_rule(self, monkeypatch):
        ent, clock = _room(monkeypatch, {}, power=None, trv_heating=None)
        _hold_on_target(ent, clock)
        assert ent.hvac_action == _climate.HVACAction.HEATING
        ent.coordinator.data["tado_setpoint"] = 16.5
        assert ent.hvac_action == _climate.HVACAction.IDLE

    def test_switched_off_reads_off(self, monkeypatch):
        ent, _clock = _room(monkeypatch, {"heating_power_entity_id": POWER},
                            power=60.0, trv_heating=True)
        _run(ent.async_set_hvac_mode(_climate.HVACMode.OFF))
        assert ent.hvac_action == _climate.HVACAction.OFF

    def test_the_fallback_in_use_reads_its_own_word(self, monkeypatch):
        """With the configured TRV giving no reading the fallback is the TRV
        in use, and its hvac_action counts."""
        ent, _clock = _room(monkeypatch, {"fallback_entity_id": "climate.cloud"},
                            power=None, trv_heating=True)
        ent.coordinator.data.update({
            "tado_internal_temp": None, "tado_setpoint": None,
            "fallback_internal_temp": 16.5, "fallback_setpoint": 17.0,
            "fallback_heating": False,
        })
        assert ent.hvac_action == _climate.HVACAction.IDLE
