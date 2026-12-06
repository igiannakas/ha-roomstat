"""The comfort state: the HA-free rule (comfort.py; 2.28.1).

The owner, 6 Dec 2026 08:15, after the 08:00 schedule step lowered the
master bedroom 20.5 -> 18.5 with the room at 20.9 and the Heating insights
dashboard counted it "too warm" from that minute: "Don't count as too warm
if we are above the schedule temp due to a schedule change?  Same for an
overrun following a boost?"  Under test:
- the band (0.3 either side) and its hysteresis (0.05, at the same target);
- over the band: cooling down until the room has been at or under target +
  band since the target fell or heating resumed, too warm after;
- under the band, the mirror: warming up, then too cold;
- a fall leaves the cold side's memory alone and a rise the warm side's
  (too cold stays too cold on a lower target still above it, too warm on a
  raised target still under it);
- a room that passes the whole band between two evaluations has arrived;
- not heating (off, summer, a window, a frost-level target, no reading or
  target), and heating resumed over and under;
- persistence: the memory taken back, a save too old, malformed or from
  before 2.28.1 (none).
"""
from __future__ import annotations

import math

import pytest

from tests import pure_modules

C = pure_modules._load("comfort")
P = pure_modules.parameters

T0 = 1_796_536_800.0  # 6 Dec 2026 06:00 UTC
MIN = 60.0


class Room:
    """A tracker fed one evaluation per minute."""

    def __init__(self, tracker=None):
        self.t = tracker or C.ComfortTracker()
        self.now = T0

    def __call__(self, room, target, *, heating=True, reason=None, away=False):
        self.now += MIN
        return self.t.update(self.now, heating=heating, target_c=target,
                             room_c=room, reason=reason, away=away)


def arrived(target=20.5):
    """A room that has settled on *target*."""
    r = Room()
    assert r(target, target) == C.ON_TARGET
    return r


class TestTheStates:
    def test_the_strings_the_dashboard_reads(self):
        assert C.STATES == ("on_target", "warming_up", "too_cold", "too_warm",
                            "cooling_down", "not_heating")

    def test_nothing_before_the_first_evaluation(self):
        t = C.ComfortTracker()
        assert t.state is None and t.to_dict() is None

    @pytest.mark.parametrize("room", [20.2, 20.3, 20.5, 20.7, 20.8])
    def test_inside_the_band_is_on_target_lines_included(self, room):
        r = arrived()
        assert r(room, 20.5) == C.ON_TARGET

    def test_just_over_after_arriving_is_too_warm(self):
        r = arrived()
        assert r(20.81, 20.5) == C.TOO_WARM

    def test_just_under_after_arriving_is_too_cold(self):
        r = arrived()
        assert r(20.19, 20.5) == C.TOO_COLD

    def test_a_float_on_the_line_is_on_it(self):
        # 20.8 - 20.5 is 0.3000000000000007 in floating point.
        r = arrived()
        assert r(20.8, 20.5) == C.ON_TARGET
        assert r(20.2, 20.5) == C.ON_TARGET


class TestHysteresis:
    def test_over_leaves_only_once_back_by_005(self):
        r = arrived()
        assert r(20.85, 20.5) == C.TOO_WARM
        assert r(20.78, 20.5) == C.TOO_WARM      # inside the band, not by 0.05
        assert r(20.76, 20.5) == C.TOO_WARM
        assert r(20.75, 20.5) == C.ON_TARGET
        assert r(20.8, 20.5) == C.ON_TARGET      # back on the line: on target
        assert r(20.81, 20.5) == C.TOO_WARM

    def test_under_leaves_only_once_back_by_005(self):
        r = arrived()
        assert r(20.15, 20.5) == C.TOO_COLD
        assert r(20.22, 20.5) == C.TOO_COLD
        assert r(20.25, 20.5) == C.ON_TARGET
        assert r(20.2, 20.5) == C.ON_TARGET

    def test_a_room_on_the_line_does_not_flap(self):
        r = arrived()
        states = [r(room, 20.5) for room in (20.79, 20.81, 20.79, 20.82, 20.78, 20.81, 20.77)]
        assert states == [C.ON_TARGET] + [C.TOO_WARM] * 6

    def test_cooling_down_keeps_the_hysteresis_too(self):
        r = arrived(20.5)
        assert r(20.9, 18.5) == C.COOLING_DOWN
        assert r(18.78, 18.5) == C.COOLING_DOWN  # inside, not by 0.05: not arrived
        assert r(18.75, 18.5) == C.ON_TARGET     # arrived
        assert r(18.81, 18.5) == C.TOO_WARM

    def test_a_move_that_counts_judges_the_new_band_plainly(self):
        r = arrived(20.5)
        assert r(21.15, 20.5) == C.TOO_WARM
        # 21.08 against 20.5 is still too warm; against 20.8 (a rise of the
        # band) 0.28 over: inside, plainly, so on target.
        assert r(21.08, 20.8) == C.ON_TARGET

    def test_a_small_move_keeps_the_hysteresis(self):
        r = arrived(20.5)
        assert r(20.85, 20.5) == C.TOO_WARM
        # 0.30 over a target nudged to 20.48: by the hysteresis still over.
        assert r(20.78, 20.48) == C.TOO_WARM
        assert r(20.73, 20.48) == C.ON_TARGET


class TestTheTargetFalls:
    def test_the_6_dec_case(self):
        """Night 20.5 -> Day 18.5 at 08:00 with the room at 20.9: 0.4 over
        Night after arriving at it reads too warm before 08:00, cooling
        down after."""
        r = arrived(20.5)
        assert r(20.9, 20.5) == C.TOO_WARM
        assert r(20.9, 18.5) == C.COOLING_DOWN
        for room in (20.6, 20.1, 19.4, 18.9, 18.8):
            assert r(room, 18.5) == C.COOLING_DOWN
        assert r(18.75, 18.5) == C.ON_TARGET
        assert r(18.85, 18.5) == C.TOO_WARM

    def test_the_6_dec_step_from_on_target(self):
        r = arrived(20.5)
        assert r(20.7, 20.5) == C.ON_TARGET
        assert r(20.9, 18.5) == C.COOLING_DOWN
        for room in (20.6, 20.1, 19.4, 18.9, 18.8):
            assert r(room, 18.5) == C.COOLING_DOWN   # 18.8: the hysteresis
        assert r(18.75, 18.5) == C.ON_TARGET
        assert r(18.8, 18.5) == C.ON_TARGET
        # Only a rise after arriving is too warm.
        assert r(18.85, 18.5) == C.TOO_WARM

    def test_a_room_already_too_warm_whose_target_falls_is_cooling_down(self):
        r = arrived(20.5)
        assert r(20.9, 20.5) == C.TOO_WARM
        assert r(20.9, 18.5) == C.COOLING_DOWN

    def test_a_fall_into_the_band_is_on_target(self):
        r = arrived(21.0)
        assert r(20.7, 20.5) == C.ON_TARGET

    def test_a_fall_with_the_room_still_under_keeps_too_cold(self):
        r = arrived(21.0)
        assert r(20.4, 21.0) == C.TOO_COLD
        assert r(20.4, 20.8) == C.TOO_COLD        # lowered, still 0.4 under

    def test_a_fall_short_of_a_room_warming_up_keeps_it_warming_up(self):
        r = arrived(18.5)
        assert r(18.5, 21.0) == C.WARMING_UP
        assert r(19.0, 20.0) == C.WARMING_UP     # lowered to 20.0, still 1.0 short
        assert r(19.8, 20.0) == C.ON_TARGET

    def test_a_room_that_passes_the_whole_band_has_arrived(self):
        r = arrived(20.5)
        assert r(20.9, 18.5) == C.COOLING_DOWN
        # From 0.4 over to 0.4 under between two evaluations: arrived
        # beyond the band on the side the target moved from.
        assert r(18.1, 18.5) == C.TOO_COLD
        # And back over in one go: it had arrived, so too warm.
        assert r(18.9, 18.5) == C.TOO_WARM

    def test_a_fall_of_the_band_counts(self):
        r = arrived(20.5)
        assert r(20.85, 20.5) == C.TOO_WARM
        assert r(20.85, 20.2) == C.COOLING_DOWN


class TestTheTargetRises:
    def test_a_step_up_is_warming_up_until_it_arrives(self):
        r = arrived(20.0)
        assert r(20.0, 20.6) == C.WARMING_UP     # 0.6 under the new target
        for room in (20.05, 20.1, 20.2, 20.3, 20.34):
            assert r(room, 20.6) == C.WARMING_UP  # 20.3, 20.34: the hysteresis
        assert r(20.35, 20.6) == C.ON_TARGET
        assert r(20.3, 20.6) == C.ON_TARGET      # back on the line
        assert r(20.29, 20.6) == C.TOO_COLD      # a sag after arriving

    def test_a_small_step_into_the_band_is_on_target(self):
        r = arrived(20.0)
        assert r(20.0, 20.3) == C.ON_TARGET

    def test_a_heat_up_then_an_overshoot(self):
        r = arrived(18.5)
        assert r(18.5, 20.5) == C.WARMING_UP
        assert r(20.3, 20.5) == C.ON_TARGET
        assert r(20.9, 20.5) == C.TOO_WARM

    def test_a_room_too_cold_whose_target_rises_is_warming_up(self):
        r = arrived(18.5)
        assert r(18.1, 18.5) == C.TOO_COLD
        assert r(18.1, 20.5) == C.WARMING_UP

    def test_a_rise_with_the_room_still_over_keeps_too_warm(self):
        r = arrived(18.5)
        assert r(19.2, 18.5) == C.TOO_WARM
        assert r(19.2, 18.8) == C.TOO_WARM       # raised, still 0.4 over
        assert r(19.0, 18.8) == C.ON_TARGET      # raised into the band: on target

    def test_a_rise_into_the_band_is_on_target(self):
        r = arrived(18.5)
        assert r(19.2, 18.5) == C.TOO_WARM
        assert r(19.2, 19.0) == C.ON_TARGET

    def test_a_rise_short_of_a_room_cooling_down_keeps_it_cooling_down(self):
        r = arrived(20.5)
        assert r(20.9, 18.5) == C.COOLING_DOWN
        assert r(20.8, 19.0) == C.COOLING_DOWN

    def test_a_boost_and_its_end(self):
        """Comfort 20.5, a Boost to 25 that ends before the room gets
        there, the room 21.5 over the Comfort it returns to."""
        r = arrived(20.5)
        assert r(20.5, 25.0) == C.WARMING_UP
        assert r(21.5, 25.0) == C.WARMING_UP
        assert r(21.5, 20.5) == C.COOLING_DOWN
        assert r(20.75, 20.5) == C.ON_TARGET

    def test_the_mirror_passing_the_whole_band(self):
        r = arrived(18.5)
        assert r(18.5, 20.5) == C.WARMING_UP
        assert r(20.9, 20.5) == C.TOO_WARM


class TestNotHeating:
    @pytest.mark.parametrize("reason", ["switched off", "summer mode", "window",
                                        "frost-level target"])
    def test_not_heating_for_any_reason(self, reason):
        r = arrived()
        assert r(20.5, 5.0, heating=False, reason=reason) == C.NOT_HEATING
        assert r.t.reason == reason

    @pytest.mark.parametrize(("room", "target", "why"), [
        (None, 20.5, "no room reading"), (math.nan, 20.5, "no room reading"),
        (20.5, None, "no target"), (20.5, math.inf, "no target"),
        ("20.5", 20.5, "no room reading"), (True, 20.5, "no room reading"),
    ])
    def test_no_usable_reading_or_target(self, room, target, why):
        r = arrived()
        assert r(room, target) == C.NOT_HEATING
        assert r.t.reason == why

    def test_heating_resumed_over_is_cooling_down(self):
        r = arrived()
        r(20.5, 5.0, heating=False)
        assert r(21.0, 20.5) == C.COOLING_DOWN
        assert r(20.75, 20.5) == C.ON_TARGET

    def test_heating_resumed_under_is_warming_up(self):
        r = arrived()
        assert r(20.15, 20.5) == C.TOO_COLD
        r(18.0, 5.0, heating=False)
        assert r(18.0, 20.5) == C.WARMING_UP
        assert r(20.25, 20.5) == C.ON_TARGET

    def test_heating_resumed_in_the_band_is_on_target(self):
        r = arrived()
        r(20.5, 5.0, heating=False)
        assert r(20.6, 20.5) == C.ON_TARGET

    def test_resumed_at_the_same_target_is_still_a_resume(self):
        r = arrived()
        assert r(20.9, 20.5) == C.TOO_WARM
        r(20.9, 20.5, heating=False, reason="window")
        assert r(20.9, 20.5) == C.COOLING_DOWN

    def test_a_first_evaluation_is_heating_resumed(self):
        assert Room()(21.0, 20.5) == C.COOLING_DOWN
        assert Room()(20.0, 20.5) == C.WARMING_UP


class TestPersistence:
    def test_the_memory_is_taken_back(self):
        r = arrived(20.5)
        r(20.9, 18.5)
        saved = r.t.to_dict()
        assert saved == {"state": "cooling_down", "target_c": 18.5, "ref_c": 18.5,
                         "pending_down": True, "pending_up": False,
                         "warm_elapsed_s": None, "warming_expired": False,
                         "ts": r.now}
        t = C.ComfortTracker()
        assert t.restore(saved, r.now + 5 * MIN)
        assert t.state == C.COOLING_DOWN
        r2 = Room(t)
        r2.now = r.now + 5 * MIN
        assert r2(20.4, 18.5) == C.COOLING_DOWN
        assert r2(18.7, 18.5) == C.ON_TARGET

    def test_too_warm_stays_too_warm_across_a_reload(self):
        r = arrived(20.5)
        r(20.9, 20.5)
        t = C.ComfortTracker()
        assert t.restore(r.t.to_dict(), r.now + 30)
        r2 = Room(t)
        r2.now = r.now
        assert r2(20.9, 20.5) == C.TOO_WARM
        # The hysteresis carries on with the state.
        assert r2(20.77, 20.5) == C.TOO_WARM

    def test_not_heating_taken_back_resumes(self):
        r = arrived()
        r(20.9, 5.0, heating=False)
        t = C.ComfortTracker()
        assert t.restore(r.t.to_dict(), r.now)
        assert t.state == C.NOT_HEATING and t.target_c is None
        r2 = Room(t)
        assert r2(20.9, 20.5) == C.COOLING_DOWN

    def test_a_save_older_than_an_hour_is_not_taken_back(self):
        r = arrived()
        r(20.9, 20.5)
        saved = r.t.to_dict()
        t = C.ComfortTracker()
        assert not t.restore(saved, r.now + 3601)
        assert t.state is None
        assert t.restore(saved, r.now + 3600)

    def test_a_save_from_the_future_counts_as_now(self):
        r = arrived()
        r(20.9, 20.5)
        saved = r.t.to_dict()
        t = C.ComfortTracker()
        assert t.restore(saved, r.now - 600)
        assert t.ts == r.now - 600

    @pytest.mark.parametrize("saved", [
        None, [], "too_warm", {},
        {"state": "hot", "target_c": 20.5, "pending_down": False, "pending_up": False,
         "ts": T0},
        {"state": "too_warm", "target_c": None, "pending_down": False,
         "pending_up": False, "ts": T0},
        {"state": "too_warm", "target_c": "20.5", "pending_down": False,
         "pending_up": False, "ts": T0},
        {"state": "too_warm", "target_c": 20.5, "pending_down": 0, "pending_up": False,
         "ts": T0},
        {"state": "too_warm", "target_c": 20.5, "pending_down": False,
         "pending_up": False, "ts": None},
        {"state": "too_warm", "target_c": 20.5, "pending_down": False,
         "pending_up": False, "ts": math.nan},
    ])
    def test_a_malformed_save_is_not_taken_back(self, saved):
        t = C.ComfortTracker()
        assert not t.restore(saved, T0 + MIN)
        assert t.state is None and t.target_c is None

    def test_a_save_from_before_2_28_1_has_none(self):
        """No ``comfort`` key: the first evaluation is heating resumed."""
        t = C.ComfortTracker()
        assert not t.restore(None, T0)
        r = Room(t)
        assert r(20.9, 20.5) == C.COOLING_DOWN
        t = C.ComfortTracker()
        assert Room(t)(20.0, 20.5) == C.WARMING_UP

    def test_reset_forgets(self):
        r = arrived()
        r(20.9, 20.5)
        r.t.reset()
        assert r.t.state is None and r.t.to_dict() is None
        assert r(20.9, 20.5) == C.COOLING_DOWN


class TestConfig:
    def test_the_defaults(self):
        cfg = P.ComfortConfig()
        assert (cfg.band_c, cfg.hysteresis_c, cfg.keep_s, cfg.warming_max_s) == (
            0.3, 0.05, 3600.0, 10800.0)

    def test_the_hour_is_the_integrals(self):
        cc = pure_modules.climate_controllers
        assert P.ComfortConfig().keep_s == cc.INTEGRAL_KEEP_S

    def test_a_wider_band(self):
        t = C.ComfortTracker(P.ComfortConfig(band_c=0.5))
        r = Room(t)
        assert r(20.5, 20.5) == C.ON_TARGET
        assert r(20.95, 20.5) == C.ON_TARGET
        assert r(21.01, 20.5) == C.TOO_WARM


class TestSmallMoves:
    """A move smaller than the band reclassifies nothing (review m3, M1b)."""

    def test_p3_too_warm_and_a_tenth_lower_stays_too_warm(self):
        r = arrived(21.0)
        assert r(21.5, 21.0) == C.TOO_WARM
        assert r(21.5, 20.9) == C.TOO_WARM
        assert r(21.5, 20.8) == C.TOO_WARM
        assert r(21.5, 20.7) == C.COOLING_DOWN       # 0.3 below where it arrived

    def test_p3_mirror_too_cold_and_a_tenth_higher_stays_too_cold(self):
        r = arrived(20.9)
        assert r(20.4, 20.9) == C.TOO_COLD
        assert r(20.4, 21.0) == C.TOO_COLD
        assert r(20.4, 21.1) == C.TOO_COLD

    def test_the_accumulation_counts_from_where_it_arrived(self):
        """Nudges of 0.1: judged against the target at which the room was
        last inside the band, so they count once together they reach it."""
        r = arrived(20.0)
        assert r(19.6, 20.0) == C.TOO_COLD
        assert r(19.6, 20.1) == C.TOO_COLD
        assert r(19.6, 20.2) == C.TOO_COLD
        assert r(19.6, 20.3) == C.WARMING_UP          # 0.3 from 20.0: a move
        assert r.t.ref_c == 20.3 and r.t.warm_elapsed_s == 0.0
        # Further nudges are judged from 20.3, where the move counted.
        assert r(19.6, 20.4) == C.WARMING_UP
        assert r.t.warm_elapsed_s == MIN              # the clock not restarted
        assert r(19.6, 20.2) == C.WARMING_UP          # a small fall: nothing

    def test_nudges_back_and_forth_never_walk_the_state(self):
        r = arrived(20.0)
        assert r(19.6, 20.0) == C.TOO_COLD
        # Every step and every distance from 20.0 under the band (a step of
        # the band in one go counts: TestASingleStepOfTheBand).
        for target in (20.2, 20.0, 20.2, 20.0, 19.9, 20.1):
            assert r(19.6, target) == C.TOO_COLD

    def test_a_room_that_keeps_up_moves_the_reference(self):
        r = arrived(20.0)
        for target, room in ((20.1, 20.1), (20.2, 20.2), (20.3, 20.3)):
            assert r(room, target) == C.ON_TARGET
        assert r.t.ref_c == 20.3
        assert r(19.9, 20.3) == C.TOO_COLD            # 0.4 under, arrived
        assert r(19.9, 20.5) == C.TOO_COLD            # 0.2 from 20.3: small

    def test_the_reference_is_where_the_room_last_arrived(self):
        """Nudged up 0.2 with the room keeping up, then lowered 0.3 below
        that: a fall of the band from where it arrived, though only 0.1
        below the last move that counted."""
        r = arrived(20.0)
        assert r(20.2, 20.2) == C.ON_TARGET
        assert r.t.ref_c == 20.2
        assert r(20.4, 19.9) == C.COOLING_DOWN

    def test_p4_preheat_levels_do_not_rearm_a_sag(self):
        """Away 16.0, arrived, a sag; preheat's levels 16.0 / 16.2."""
        r = arrived(16.0)
        assert r(15.6, 16.0) == C.TOO_COLD
        for target in (16.2, 16.0, 16.2, 16.0):
            assert r(15.6, target) == C.TOO_COLD

    def test_p4_a_level_of_the_band_or_more_is_a_warm_up(self):
        r = arrived(16.0)
        assert r(15.6, 16.0) == C.TOO_COLD
        assert r(15.6, 19.4) == C.WARMING_UP          # nearby
        assert r(15.6, 16.0) == C.WARMING_UP          # back to Away, still under
        # Nearby again: a new move of the band from 16.0, a new warm-up clock.
        assert r(15.6, 19.4) == C.WARMING_UP
        assert r.t.warm_elapsed_s == 0.0

    def test_a_small_rise_into_the_band_is_on_target(self):
        r = arrived(20.0)
        assert r(20.4, 20.0) == C.TOO_WARM
        assert r(20.4, 20.2) == C.ON_TARGET           # the room is inside it


class TestTheWarmUpLimit:
    """A warm-up runs out after 3 h (review M1a)."""

    def test_p2_a_room_that_never_arrives_is_too_cold_after_3_hours(self):
        r = arrived(19.5)
        states = [r(20.1, 20.5)] + [r(20.1, 20.5) for _ in range(12 * 60)]
        # Every minute from the rise: 180 min warming up, then too cold.
        assert states[:181] == [C.WARMING_UP] * 181
        assert set(states[181:]) == {C.TOO_COLD}
        assert r.t.warming_expired

    def test_it_ends_at_arrival_and_then_a_sag_is_too_cold(self):
        r = arrived(18.5)
        assert r(18.5, 20.5) == C.WARMING_UP
        for _ in range(170):
            r(19.5, 20.5)
        assert r(20.25, 20.5) == C.ON_TARGET
        assert r.t.warm_elapsed_s is None
        assert r(20.1, 20.5) == C.TOO_COLD

    def test_after_it_ran_out_arriving_ends_it(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(185):
            r(19.6, 20.5)
        assert r.t.state == C.TOO_COLD and r.t.warming_expired
        assert r(20.25, 20.5) == C.ON_TARGET
        assert not r.t.warming_expired

    def test_after_it_ran_out_a_rise_of_the_band_starts_a_new_one(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(185):
            r(19.6, 20.5)
        assert r(19.6, 20.7) == C.TOO_COLD            # small: still too cold
        assert r(19.6, 20.8) == C.WARMING_UP          # 0.3 from 20.5
        assert r.t.warm_elapsed_s == 0.0

    def test_after_it_ran_out_a_fall_still_above_the_room_is_too_cold(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(185):
            r(19.6, 20.5)
        assert r(19.6, 20.1) == C.TOO_COLD            # a lower target it misses

    def test_heating_resumed_starts_a_new_one(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(185):
            r(19.6, 20.5)
        r(19.6, 5.0, heating=False)
        assert r(19.6, 20.5) == C.WARMING_UP
        assert r.t.warm_elapsed_s == 0.0

    def test_a_small_rise_does_not_restart_it(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(170):
            r(19.6, 20.5)
        assert r(19.6, 20.7) == C.WARMING_UP          # 0.2: no restart
        for _ in range(9):
            r(19.6, 20.7)
        assert r(19.6, 20.7) == C.TOO_COLD            # 181 min after 20.5

    def test_a_clock_that_went_back_does_not_extend_it(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(120):
            r(19.6, 20.5)
        assert r.t.warm_elapsed_s == 120 * MIN
        r.now -= 2 * 3600.0                           # the clock goes back 2 h
        assert r(19.6, 20.5) == C.WARMING_UP
        assert r.t.warm_elapsed_s == 120 * MIN        # nothing added, nothing taken
        for _ in range(60):
            r(19.6, 20.5)
        assert r(19.6, 20.5) == C.TOO_COLD            # 181 min of its own time

    def test_the_time_while_down_counts_across_a_restore(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(150):
            r(19.6, 20.5)
        saved = r.t.to_dict()
        assert saved["warm_elapsed_s"] == 150 * MIN
        t = C.ComfortTracker()
        assert t.restore(saved, r.now + 40 * MIN)     # down 40 min
        assert t.state == C.WARMING_UP
        r2 = Room(t)
        r2.now = r.now + 39 * MIN                     # the first cycle: +40 min
        assert r2(19.6, 20.5) == C.TOO_COLD           # 190 min in all
        assert t.warming_expired

    def test_an_expired_warm_up_is_taken_back(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        for _ in range(185):
            r(19.6, 20.5)
        t = C.ComfortTracker()
        assert t.restore(r.t.to_dict(), r.now)
        assert t.state == C.TOO_COLD and t.warming_expired
        r2 = Room(t)
        r2.now = r.now
        assert r2(19.6, 20.5) == C.TOO_COLD

    def test_a_save_without_the_clock_starts_it_at_the_restore(self):
        r = arrived(19.5)
        r(19.5, 20.5)
        saved = {k: v for k, v in r.t.to_dict().items()
                 if k not in ("warm_elapsed_s", "warming_expired", "ref_c")}
        t = C.ComfortTracker()
        assert t.restore(saved, r.now)
        assert t.warm_elapsed_s == 0.0 and t.ref_c == 20.5

    @pytest.mark.parametrize("expired", [1, "yes", None])
    def test_a_malformed_expired_flag_is_not_taken_back(self, expired):
        r = arrived(19.5)
        r(19.5, 20.5)
        saved = dict(r.t.to_dict(), warming_expired=expired)
        assert not C.ComfortTracker().restore(saved, r.now)


class TestAway:
    """Away mode in charge: over the band is cooling down, never too warm
    (owner's decision, review n2)."""

    def test_over_after_arriving_is_cooling_down_while_away(self):
        r = arrived(16.0)
        assert r(17.0, 16.0, away=True) == C.COOLING_DOWN
        assert r(17.0, 16.0) == C.TOO_WARM           # someone home: as ever

    def test_the_cold_side_is_unchanged_while_away(self):
        r = arrived(16.0)
        assert r(15.6, 16.0, away=True) == C.TOO_COLD

    def test_coming_home_is_a_move_like_any_other(self):
        r = arrived(16.0)
        assert r(17.0, 16.0, away=True) == C.COOLING_DOWN
        assert r(17.0, 20.5) == C.WARMING_UP
        r = arrived(16.0)
        assert r(17.0, 16.0, away=True) == C.COOLING_DOWN
        assert r(17.0, 16.2) == C.TOO_WARM           # a small move: arrived


class TestASingleStepOfTheBand:
    """A step of the band from the previous target counts, even after a
    small nudge the other way (delta review d1, probes N1 and N1b)."""

    def test_n1_a_real_step_down_after_a_nudge_up(self):
        r = arrived(20.5)
        assert r(21.2, 20.5) == C.TOO_WARM
        assert r(21.2, 20.75) == C.TOO_WARM          # +0.25: not counted
        assert r.t.ref_c == 20.5
        assert r(21.2, 20.25) == C.COOLING_DOWN      # -0.5 in one step
        assert r.t.ref_c == 20.25

    def test_n1b_a_real_step_up_after_a_nudge_down(self):
        r = arrived(20.5)
        assert r(19.8, 20.5) == C.TOO_COLD
        assert r(19.8, 20.25) == C.TOO_COLD          # -0.25: not counted
        assert r(19.8, 20.75) == C.WARMING_UP        # +0.5 in one step
        assert r.t.ref_c == 20.75 and r.t.warm_elapsed_s == 0.0

    @pytest.mark.parametrize(("before", "after", "room", "state"), [
        (20.75, 20.45, 21.2, C.COOLING_DOWN),        # exactly -0.3, one step
        (20.25, 20.55, 19.8, C.WARMING_UP),          # exactly +0.3, one step
        (20.75, 20.46, 21.2, C.TOO_WARM),            # -0.29: neither counts
        (20.25, 20.54, 19.8, C.TOO_COLD),            # +0.29: neither counts
    ])
    def test_exactly_the_band(self, before, after, room, state):
        r = arrived(20.5)
        r(room, 20.5)
        r(room, before)                              # a nudge of 0.25
        assert r(room, after) == state

    def test_after_several_nudges_each_way(self):
        r = arrived(20.5)
        assert r(21.2, 20.5) == C.TOO_WARM
        for target in (20.6, 20.7, 20.6, 20.7):      # small, back and forth
            assert r(21.2, target) == C.TOO_WARM
        assert r.t.ref_c == 20.5
        assert r(21.2, 20.4) == C.COOLING_DOWN       # -0.3 in one step
        assert r.t.ref_c == 20.4
        r = arrived(20.5)
        assert r(19.8, 20.5) == C.TOO_COLD
        for target in (20.4, 20.3, 20.4, 20.3):
            assert r(19.8, target) == C.TOO_COLD
        assert r(19.8, 20.6) == C.WARMING_UP         # +0.3 in one step
        assert r.t.ref_c == 20.6
        # Small nudges are judged from the new reference again.
        assert r(19.8, 20.7) == C.WARMING_UP
        assert r.t.warm_elapsed_s == MIN             # not restarted by 0.1

    def test_back_and_forth_still_never_adds_up(self):
        r = arrived(20.5)
        assert r(21.2, 20.5) == C.TOO_WARM
        for target in (20.75, 20.5, 20.25, 20.5, 20.75, 20.5, 20.3):
            assert r(21.2, target) == C.TOO_WARM     # every step 0.25 or less

    def test_a_single_step_judges_the_new_band_plainly(self):
        r = arrived(20.5)
        assert r(20.85, 20.5) == C.TOO_WARM
        assert r(20.85, 20.25) == C.TOO_WARM         # a nudge down
        # One step of +0.3 to 20.55: 0.30 over, on the line plainly (the
        # hysteresis would have kept it over).
        assert r(20.85, 20.55) == C.ON_TARGET

    def test_a_single_step_down_does_not_restart_the_clock(self):
        r = arrived(19.0)
        r(19.0, 20.5)
        r(19.0, 20.75)                               # +0.25
        assert r.t.warm_elapsed_s == MIN
        assert r(19.0, 20.25) == C.WARMING_UP        # a counted fall
        assert r.t.warm_elapsed_s == 2 * MIN

    def test_restored_mid_sequence(self):
        r = arrived(20.5)
        r(21.2, 20.5)
        r(21.2, 20.75)                               # the nudge
        t = C.ComfortTracker()
        assert t.restore(r.t.to_dict(), r.now + 30)
        assert (t.target_c, t.ref_c) == (20.75, 20.5)
        r2 = Room(t)
        r2.now = r.now
        assert r2(21.2, 20.25) == C.COOLING_DOWN     # the previous target saved

    def test_a_save_from_before_this_round_loads(self):
        r = arrived(20.5)
        r(21.2, 20.75)
        saved = {k: v for k, v in r.t.to_dict().items()
                 if k not in ("ref_c", "warm_elapsed_s", "warming_expired")}
        t = C.ComfortTracker()
        assert t.restore(saved, r.now)
        assert (t.target_c, t.ref_c) == (20.75, 20.75)

    def test_no_previous_target_after_not_heating(self):
        r = arrived(20.5)
        assert r(21.2, 20.5) == C.TOO_WARM
        r(21.2, 5.0, heating=False)
        assert r.t.target_c is None and r.t.ref_c is None
        # Back at 20.0: heating resumed, not a step from 5.0 or 20.5.
        assert r(21.2, 20.0) == C.COOLING_DOWN
        assert r.t.ref_c == 20.0 and r.t.warm_elapsed_s is None


class TestAForwardClockStep:
    """One step counts at most keep_s (1 h) towards the warm-up (delta
    review n-b)."""

    def test_a_forward_jump_counts_at_most_an_hour(self):
        r = arrived(19.0)
        r(19.0, 20.5)
        r.now += 4 * 3600.0                          # the wall clock jumps 4 h
        assert r(19.0, 20.5) == C.WARMING_UP
        assert r.t.warm_elapsed_s == 3600.0          # one step: at most 1 h
        for _ in range(120):
            assert r(19.0, 20.5) == C.WARMING_UP
        assert r(19.0, 20.5) == C.TOO_COLD           # 3 h 1 min counted

    def test_an_hour_down_counts_in_full(self):
        r = arrived(19.0)
        r(19.0, 20.5)
        t = C.ComfortTracker()
        assert t.restore(r.t.to_dict(), r.now + 3600.0)
        r2 = Room(t)
        r2.now = r.now + 3600.0 - MIN
        r2(19.0, 20.5)
        assert t.warm_elapsed_s == 3600.0
