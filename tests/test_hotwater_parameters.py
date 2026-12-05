"""The hot water controller's parameters (parameters.py): the defaults of the
design, and the relations between them that the controller relies on.

The numbers come from the recorded pipes of 4-5 Dec 2026 (see the dataclass
docstrings); this file pins them so a change is deliberate.
"""
from __future__ import annotations

import dataclasses

import pytest

from tests.pure_modules import parameters

BoilerObserverConfig = parameters.BoilerObserverConfig
GasModelConfig = parameters.GasModelConfig
HotWaterConfig = parameters.HotWaterConfig

REHEAT_FROM_EMPTY_S = 58.5 * 60.0


class TestBoilerObserverDefaults:
    def test_the_status_template_numbers(self):
        c = BoilerObserverConfig()
        assert c.ignite_rate_c_per_min == 2.25
        assert c.slope_window_s == 60.0
        assert c.off_gap_c == 3.0
        assert c.off_fall_c_per_min == -1.0
        assert c.converged_gap_c == 1.5
        assert c.rising_c_per_min == 0.5

    def test_the_fast_cut_out_numbers(self):
        c = BoilerObserverConfig()
        assert (c.cutout_peak_c, c.cutout_drop_c, c.cutout_gap_c) == (67.5, 1.0, 8.0)

    def test_the_burn_already_under_way_numbers(self):
        c = BoilerObserverConfig()
        assert (c.underway_gap_c, c.underway_flow_c, c.underway_fall_c_per_min) == (
            5.0, 58.0, -1.5)

    def test_how_a_burn_ended_numbers(self):
        c = BoilerObserverConfig()
        assert (c.call_end_overtake_c, c.call_end_window_s) == (1.5, 120.0)

    def test_staleness_and_plausibility(self):
        c = BoilerObserverConfig()
        assert (c.stale_s, c.plausible_min_c, c.plausible_max_c) == (900.0, 5.0, 95.0)

    def test_the_store_estimate_numbers(self):
        c = BoilerObserverConfig()
        assert (c.decay_tau_s, c.decay_offset_c, c.decay_skip_s, c.decay_min_points) == (
            190.0, 1.5, 40.0, 4)
        assert c.condensing_return_c == 54.0

    def test_the_stale_limit_is_longer_than_the_sensors_heartbeat(self):
        # Both pipe sensors report at least every 10 minutes; a silence that
        # short must never read as stale.
        assert BoilerObserverConfig().stale_s > 600.0

    def test_the_plausible_range_holds_every_recorded_reading(self):
        c = BoilerObserverConfig()
        assert c.plausible_min_c < c.cutout_peak_c < c.plausible_max_c
        assert c.plausible_min_c < c.underway_flow_c < c.plausible_max_c

    def test_the_fall_limits_are_falls_and_the_gaps_are_ordered(self):
        c = BoilerObserverConfig()
        assert c.off_fall_c_per_min < 0 and c.underway_fall_c_per_min < 0
        assert c.converged_gap_c < c.off_gap_c < c.underway_gap_c < c.cutout_gap_c


class TestGasModelDefaults:
    def test_the_defaults(self):
        c = GasModelConfig()
        assert (c.kw_per_k, c.min_kw, c.max_kw) == (0.78, 6.3, 25.6)
        assert c.kwh_per_m3 == 11.2
        assert (c.calib_min_interval_s, c.calib_min_kwh) == (21600.0, 5.0)
        assert (c.calib_window, c.calib_min, c.calib_max) == (10, 0.7, 1.4)
        assert c.price_p_per_kwh == 6.84

    def test_the_power_limits_and_the_calibration_clamp_are_ordered(self):
        c = GasModelConfig()
        assert 0 < c.min_kw < c.max_kw
        assert 0 < c.calib_min < 1.0 < c.calib_max


class TestHotWaterDefaults:
    def test_schedule_and_skip(self):
        c = HotWaterConfig()
        assert c.anchors == ("07:00", "14:00", "21:00")
        assert (c.early_window_s, c.join_burn_s, c.join_burn_min_firing_s) == (
            3600.0, 900.0, 120.0)
        assert (c.skip_window_s, c.min_gap_s, c.flow_setting_c) == (5400.0, 5400.0, 64.0)

    def test_stop_rules(self):
        c = HotWaterConfig()
        assert c.stop_mode == "adaptive"
        assert (c.full_ignore_s, c.full_window_s, c.full_gap_c, c.full_rise_c_per_min) == (
            90.0, 360.0, 7.5, 2.0)
        assert (c.efficient_margin_c, c.efficient_gap_c, c.conservative_gap_c,
                c.efficient_hold_s) == (1.0, 7.5, 6.5, 60.0)
        assert (c.heavy_first_burn_s, c.run_cap_s, c.no_flame_s, c.no_flame_retries) == (
            1800.0, 4500.0, 600.0, 1)

    def test_buffer(self):
        c = HotWaterConfig()
        assert c.buffer_enabled is True
        assert (c.buffer_judge_s, c.buffer_return_check_s, c.buffer_return_drop_c) == (
            360.0, 180.0, 4.0)
        assert (c.buffer_no_relight_s, c.buffer_lockout_s, c.buffer_room_stop_guard_s) == (
            480.0, 1800.0, 180.0)

    def test_full_cycle(self):
        c = HotWaterConfig()
        assert (c.full_cycle_weekday, c.full_cycle_anchor, c.full_cycle_interval_days) == (
            6, 0, 7)
        assert (c.full_cycle_pause_s, c.full_cycle_cap_after_cutout_s,
                c.full_cycle_timer_s, c.full_cycle_overdue_grace_days) == (
            300.0, 3600.0, 7200.0, 2)

    def test_away_and_vacation(self):
        c = HotWaterConfig()
        assert c.away_runs == "all"
        assert c.away_interval_s == 43200.0
        assert c.arrival_run is True
        assert (c.arrival_lead_s, c.arrival_min_age_s, c.vacation_return_lead_s) == (
            2700.0, 14400.0, 7200.0)

    def test_timed_mode_and_safety(self):
        c = HotWaterConfig()
        assert (c.timed_run_s, c.timed_full_cycle_s) == (2700.0, 6000.0)
        assert (c.command_retry_s, c.command_retry_for_s, c.stop_retry_s) == (
            60.0, 300.0, 30.0)
        assert (c.watchdog_s, c.no_heat_repair_s, c.standing_loss_c_per_h) == (
            600.0, 43200.0, 0.35)

    def test_the_stored_heat_table_and_the_baseline(self):
        c = HotWaterConfig()
        assert c.stored_kwh_upper == (
            (0, 0.0), (5, 0.36), (10, 0.75), (15, 1.17), (20, 1.60),
            (25, 2.08), (30, 2.63), (40, 4.02), (58.5, 7.60))
        assert c.stored_kwh_lower_factor == 0.55
        assert (c.baseline_tail_kwh, c.baseline_tail_credit_kwh) == (2.5, 1.1)


class TestRelationsTheControllerRelies:
    def test_the_cap_is_above_the_reheat_from_empty_plus_the_no_flame_wait(self):
        # 5 Dec 13:00: a cylinder emptied to a 23 C tap burned 58.5 min.  A run
        # that waited the whole no-flame time for its flame must still fit.
        c = HotWaterConfig()
        assert c.run_cap_s > REHEAT_FROM_EMPTY_S + c.no_flame_s

    def test_the_full_cycle_cap_reaches_the_longest_recorded_completion(self):
        # Recorded windows complete 48-53 min after the first cut-out (03:53:55,
        # 11:42:48, 20:00:04); 3180 s is 53 min.
        assert HotWaterConfig().full_cycle_cap_after_cutout_s >= 3180.0

    def test_a_heavy_first_burn_is_inside_the_run_cap(self):
        c = HotWaterConfig()
        assert c.heavy_first_burn_s < c.run_cap_s

    def test_the_full_cycle_timer_outlasts_its_own_cap_and_the_everyday_cap(self):
        c = HotWaterConfig()
        assert c.full_cycle_timer_s > c.run_cap_s
        assert c.full_cycle_timer_s > c.full_cycle_cap_after_cutout_s

    def test_the_timed_runs_fit_inside_their_timers(self):
        c = HotWaterConfig()
        assert c.timed_run_s <= c.run_cap_s
        assert c.timed_full_cycle_s <= c.full_cycle_timer_s

    def test_a_skip_window_never_lets_a_run_start_inside_the_minimum_gap(self):
        c = HotWaterConfig()
        assert c.skip_window_s == c.min_gap_s

    def test_the_already_full_window_is_longer_than_its_ignored_start(self):
        c = HotWaterConfig()
        assert c.full_window_s > c.full_ignore_s

    def test_the_conservative_gap_is_tighter_than_the_efficient_one(self):
        c = HotWaterConfig()
        assert c.conservative_gap_c < c.efficient_gap_c

    def test_the_stored_heat_table_rises_with_the_first_burn(self):
        table = HotWaterConfig().stored_kwh_upper
        minutes = [m for m, _ in table]
        kwh = [k for _, k in table]
        assert minutes == sorted(minutes) and kwh == sorted(kwh)
        assert len(set(minutes)) == len(minutes)

    def test_the_stored_heat_table_ends_at_the_reheat_from_empty(self):
        minutes, kwh = HotWaterConfig().stored_kwh_upper[-1]
        assert minutes == 58.5
        assert kwh == pytest.approx(7.6)

    def test_the_anchors_are_three_distinct_times_at_least_three_hours_apart(self):
        a = HotWaterConfig().anchors
        minutes = sorted(int(t[:2]) * 60 + int(t[3:]) for t in a)
        assert len(set(minutes)) == 3
        assert all(b - x >= 180 for x, b in zip(minutes, minutes[1:], strict=False))

    def test_the_full_cycle_anchor_is_one_of_the_anchors(self):
        c = HotWaterConfig()
        assert 0 <= c.full_cycle_anchor < len(c.anchors)
        assert 0 <= c.full_cycle_weekday <= 6


class TestFrozen:
    @pytest.mark.parametrize("config", [BoilerObserverConfig, GasModelConfig, HotWaterConfig])
    def test_a_setting_cannot_be_changed_in_place(self, config):
        c = config()
        field = dataclasses.fields(c)[0].name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(c, field, 0)

    @pytest.mark.parametrize("config", [BoilerObserverConfig, GasModelConfig, HotWaterConfig])
    def test_replace_makes_a_changed_copy_and_keeps_the_rest(self, config):
        c = config()
        field = dataclasses.fields(c)[0]
        other = dataclasses.replace(c, **{field.name: getattr(c, field.name)})
        assert other == c
        assert hash(other) == hash(c)

    def test_a_configuration_is_hashable_so_it_can_key_a_cache(self):
        assert len({HotWaterConfig(), HotWaterConfig(), HotWaterConfig(stop_mode="efficient")}) == 2
