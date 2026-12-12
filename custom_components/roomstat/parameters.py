"""Central parameter defaults for roomstat."""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

# ---------------------------------------------------------------------------
# Behavioural thresholds (climate-entity logic, independent of the PI engine)
# ---------------------------------------------------------------------------

@dataclass
class BehaviourConfig:
    """Thresholds for the send-decision logic.

    These values can be overridden via config-entry options so operators can
    tune the integration's responsiveness without touching source code.
    """

    # Rate-limit bypass: immediately send if the new target is this many °C
    # below the current Tado setpoint (urgent cool-down).
    urgent_decrease_threshold_c: float = 1.0


# ---------------------------------------------------------------------------
# Integration behaviour defaults
# ---------------------------------------------------------------------------

DEFAULT_CONTROL_INTERVAL_S: int = 60   # seconds between regulation cycles
# The watchdog (RegulationConfig.cycle_watchdog_s) checks on its own timer,
# never from the regulation cycle it watches.
WATCHDOG_CHECK_INTERVAL_S: int = 60
# The shortest timer overlay for a maximum command (RegulationConfig.
# heat_timer_s).  It is renewed every half, so each halving of the timer
# doubles the renewals (API calls, valve wake-ups) for a bound the watchdog
# already gives at 10 min; below 15 min that is no longer worth it.
HEAT_TIMER_MIN_S: float = 900.0
FROST_PROTECT_C: float = 5.0           # target temperature when HVAC is OFF
DEFAULT_SENSOR_GRACE_S: int = 300      # seconds to use last-valid room_temp when sensor is unavailable

# Minimum time between any two TRV commands, across all rooms.  Every room
# runs its cycle on the same minute after a restart, and all Tado V3+ valves
# share one bridge; spacing the commands means it never gets a burst.
TRV_COMMAND_SPACING_S: float = 5.0

# More heat asked for by a change by hand (a preset, a temperature, Heat,
# resume schedule) waits this long after the last such change, so a second
# press replaces it instead of following it.  Less heat and off go at once.
# A Tado valve that gets an off seconds after a heat command can take the
# heat and not the off: 25 Oct 2026, 25 °C followed by off 5 s (master
# bedroom) and 15 s later (second bedroom), the zones showed off at once and
# the valves heated at 100 % for 15 and 13 min; an off half an hour after
# the heat is taken within 5 min.  The presses came 9 s apart (Comfort, then
# Frost protection), 19 Oct 10 s (20 → 22 → 20).
MANUAL_SETTLE_S: float = 15.0
# Preheat in mode on (2.18.0): a change of the target it gives the room
# holds back more heat the same way, until it has stood for this long, so a
# burst of Home ETA updates (arrival 40 -> 90 -> 40 min within seconds) or a
# change while a cycle waits for the bridge can't send heat and an off
# seconds apart (2.18.0 review; the 25 Oct 2026 pattern).  Less heat and
# off go at once.
PREHEAT_SETTLE_S: float = MANUAL_SETTLE_S

# An off sent less than this after a heat command to the same valve is sent
# once more this long after it (climate_controllers.off_confirm_after).  The
# settle above only joins presses less than MANUAL_SETTLE_S apart: Comfort,
# then Frost protection 20 s later, sends the heat at 15 s and the off 5 s
# after it, the pattern of 25 Oct (2.10.4 review).  One extra command, only
# in that case; the owner's choice (26 Oct 2026).  Whether a second off
# reaches a valve that kept the heat over the first is not proven yet: watch
# the zones' heating % after one.
OFF_CONFIRM_S: float = 60.0

# A valve that still reports heating (the zone's heating %, at least
# LOST_OFF_MIN_PCT) in a report made LOST_OFF_AFTER_S or more after an off it
# took, with no heat command of ours since, kept the heat and dropped the
# off: the off is sent again, at most LOST_OFF_MAX_RESENDS times per heat
# command (2.15.0, climate_controllers.lost_off_due).  25 Oct 2026: two zones
# showed off at once while their valves heated at 100 % for 13-15 min; the
# confirmation off above covers only offs within a minute of a heat command.
# 8 min: the zone's heating % reaches HA up to 4.6 min after the valve
# (first reports 10-276 s after a command, 25-30 Oct 2026), and the valve
# takes 1.5 min to close: a report that late still at 20 % is a valve that
# kept heating, with 2 min to spare.  3 min sent every off twice on a zone
# whose reports came 200 s late (2.15.0 review), 7 min again at 370 s.
# The 25 Oct valves heated 13-15 min.  Needs the zone's heating power
# sensor.
LOST_OFF_AFTER_S: float = 480.0
LOST_OFF_MIN_PCT: float = 20.0
LOST_OFF_MAX_RESENDS: int = 2
# A heating sensor that carries the valve's own report time (Tado's ``time``
# attribute, climate_controllers.tado_report_ts) shows how late a report is,
# so the wait is the valve's, not the polling's (2.19.0).  2 Nov 2026, 16
# offs from 100 % in four zones: each valve reported under 20 % 2-10 s after
# the off on Tado's clock, and refreshes 5-14 s after an off already showed
# it; the 5-178 s HA took otherwise was the wait for the next poll.  So a
# poll LOST_OFF_AFTER_TADO_S or more after an off that still shows heating
# is a valve that kept the heat (3 min: 18 times the slowest report seen,
# and safe if the cloud is ever slow), and a report the valve itself made
# LOST_OFF_REPORTED_AFTER_S or more after the off saying it heats is one at
# once.
LOST_OFF_AFTER_TADO_S: float = 180.0
LOST_OFF_REPORTED_AFTER_S: float = 60.0
# A valve report time more than this after the poll that brought it is a
# clock out of step: the report time is not used (2.19.0 review: at 120 s a
# Tado clock 90 s ahead made a report from just before an off read as one
# made after it).  A report is made before the poll that brings it, so any
# lead at all is skew; servers keep NTP time to well under a second.
REPORT_TS_MAX_AHEAD_S: float = 20.0

# Refresh after a command (option ``refresh_after_command``, 2.19.0): one
# homeassistant.update_entity on a cloud TRV this long after a command to
# it, so its answer is seen then rather than at the next poll (2 Nov 2026:
# a Tado valve answers 6-13 s after a command, and HA saw it 53-180 s later,
# median 152 s, because the integration's own refresh after the command runs
# before the answer exists).  Commands to other cloud TRVs within the delay
# share the refresh, which waits at most COMMAND_REFRESH_MAX_WAIT_S after
# the first (a heating script commands four rooms within 15 s).  Each
# refresh costs Tado API calls (5 with ha-tado-quota's trim, about 21
# without, for seven zones).
COMMAND_REFRESH_DELAY_S: float = 30.0
COMMAND_REFRESH_MAX_WAIT_S: float = 60.0
# A TRV commanded less than this before the shared refresh waits for the
# next one (a valve answers 6-13 s after a command).
COMMAND_REFRESH_MIN_AGE_S: float = 15.0

# The Tado cloud shows a new hot water overlay 6-180 s after a command (median
# 152 s, 2 Nov 2026).  The hot water controller waits this long before it takes
# a state that does not show a switch-on as a miss (``HotWaterConfig.verify_s``),
# and does not believe heat on the zone as someone else's this long after its
# own command (``hotwater_controller.OUTSIDE_LAG_S``): one lag, one number.
HW_STATE_LAG_S: float = 300.0

# A TRV whose setpoint still differs from the last command this long after it
# was sent did not take it (lost on the way, or a Tado schedule block ended
# the override): the command is sent again.  This replaces blind periodic
# re-sends.  Longer for the fallback entity and for any cloud entity
# (const.CLOUD_TRV_PLATFORMS), whose readings come from cloud polling (every
# 5-30 min; a command's own refresh shows at once).
TRV_DRIFT_GRACE_S: float = 120.0
FALLBACK_DRIFT_GRACE_S: float = 360.0

# A TRV that keeps not showing a command it took (a state that no longer
# updates, a zone that overrides it) is asked again after the grace above,
# then after twice that, four times that, … but never less often than this.
# Each command to a cloud zone costs API calls, and each to a HomeKit valve
# battery: without a limit such a valve got one every 6 min for as long as
# it lasted (2.8.5 review: 60 in 6 h).
RESEND_BACKOFF_MAX_S: float = 1800.0

# A TRV command that takes longer than this has failed (it may still arrive;
# the drift check above then sees it).
TRV_COMMAND_TIMEOUT_S: float = 10.0

# A hot water command (``tado.set_water_heater_timer``, ``water_heater.
# set_operation_mode``) is waited for this long.  Home Assistant's Tado
# integration sets the overlay and then awaits a full Tado refresh (several
# cloud calls in a row) before the call returns, so a call can outlast the
# rooms' 10 s although its overlay landed in the first second.  A call that
# runs out of this time, or raises, after it was sent has an unknown outcome:
# the zone's state, not the call, says whether it landed
# (``hotwater_controller``).  Kept under the controller's own
# ``RESULT_TIMEOUT_S`` (120 s) with the pacer's worst queue (about 25 s).
HW_COMMAND_TIMEOUT_S: float = 60.0

# The integral never covers more than this per cycle, so a pause (a sensor
# gap, HA busy or restarting) cannot add a large step in one go.
MAX_INTEGRATION_STEP_S: float = 2 * DEFAULT_CONTROL_INTERVAL_S

# A configured entity (TRV, room sensor, helpers) that was deleted, renamed or
# disabled is reported as a Home Assistant repair after this long, counted
# only once HA has started (integrations load in any order).
ENTITY_MISSING_REPORT_S: float = 300.0

# A room sensor without a usable reading for this long is reported as a
# repair too.  Nothing else happens meanwhile: the radiator keeps the last
# setpoint it was sent (the room sensor is expected to be reliable).
ROOM_SENSOR_UNAVAILABLE_REPORT_S: float = 900.0

# After a window closes the room re-warms on its own: the walls, furniture
# and radiator are still warm, only the air was changed (18 Oct 2026: the
# study +1.9 °C in 9 min after a 3.5 °C dip, the living room +2.8 °C in
# 8 min, all four rooms decelerating over 15-40 min).  Heating that joins in
# overshoots (a 3-min full-power burst on a room rising 2.5 °C/h), and for
# 15 min the slope estimate still carries the dip.  So once the configured
# close delay has run, heating waits until the room's own rise (measured
# from fresh readings since the close) has slowed below this rate - faster
# than any radiator here heats, 1.4-2.2 °C/h at full power - polling every
# WINDOW_RECOVERY_POLL_S, for at most WINDOW_RECOVERY_MAX_S after the close.
# A close delay of 0 skips the wait.
WINDOW_RECOVERY_RATE_C_PER_H: float = 1.0
WINDOW_RECOVERY_MAX_S: float = 1800.0
WINDOW_RECOVERY_POLL_S: float = 60.0


# ---------------------------------------------------------------------------
# Tuning (the three values in the options flow, and what auto-tune learns)
# ---------------------------------------------------------------------------

@dataclass
class CorrectionTuning:
    """Gains of the controller (regulation.py).

    kp: the gain near the target (hold).  A Tado answers small pushes late
        and partly, so it is high: the valve is pushed by (1 + kp) x error.
        In the two rooms fitted to real data (tests/plant_sim.py) 3-6 all
        hold within about 0.03 °C; above 4 commands rise fast for little
        gain.
    ki: integral gain near the target, for a lasting offset.  0.001 since
        2.8.0 (0.003 before): with the stop released only once the room is
        0.1 °C under the target, the integral winds up while the room waits
        there and the hold then pushes above it (17 Oct 2026: +0.2 in 9 min
        at 0.003); 0.001 keeps a slow correction for a lasting offset and
        leaves the auto-tuner's SIMC Ki (learned from the dead time) to
        raise it where a room needs more.
    td_s: the braking time: how far ahead a heat-up predicts where the heat
        still in the radiator will carry the room (lead x rise rate), and so
        how early it stops.  0 = no anticipation.  Auto-tune learns it from
        the coast after each heat-up.
    """

    kp: float = 4.0
    ki: float = 0.001
    td_s: float = 600.0


# ---------------------------------------------------------------------------
# Auto-tune (see autotune.py and CLAUDE.md)
# ---------------------------------------------------------------------------

@dataclass
class AutotuneConfig:
    """Bounds, thresholds and step limits for the background auto-tuner."""

    # Absolute hard bounds on the tuned values.  Nothing the tuner does can
    # leave these, whatever the measurements say.
    kp_min: float = 0.5
    kp_max: float = 8.0
    ki_min: float = 0.00005
    ki_max: float = 0.005
    td_max_s: float = 2700.0           # 45 min

    # Bounds relative to the user's configured values (the baseline).
    kp_rel_min: float = 0.25
    kp_rel_max: float = 2.0
    ki_rel_min: float = 0.05
    ki_rel_max: float = 2.0

    # Largest change per update (multiplicative).
    kp_step_down: float = 0.85
    kp_step_up: float = 1.10
    ki_step_down: float = 0.7
    ki_step_up: float = 1.2
    # More braking (an earlier stop, a cooler landing: the safe direction)
    # moves at most 50 % (or 5 min) per update.
    td_step_frac: float = 0.5
    td_step_min_s: float = 300.0
    # Less braking (a later stop, a warmer landing) is a moving average: each
    # update moves Td this share of the way to its target, at most
    # td_less_step_frac of its value (or td_less_step_min_s), and only once
    # the target is td_deadband_s or more below it (2.13.0).  The owner (28
    # Oct 2026): a room that lands short and takes another go is better than
    # one that lands hot and needs a window opened.  Evidence, living room
    # 21-28 Oct: heat-up results scattered +-0.33 C around zero, set by people
    # and the weather (the coast: 4-12 min empty, 15-33 min with people), while
    # 5 min of braking moves a landing by only 0.1-0.25 C; full steps chased
    # that noise (11.0 -> 7.9 -> 10.3 -> 13.1 -> 8.4 -> 13.1 rollback -> 8.0).
    # Those 12 heat-ups replayed: 9.0-13.2 min, down at most 1.6 min a time
    # (up as before, after the guests' +0.48 and the people's +0.45).
    td_less_smoothing: float = 0.3
    td_less_step_frac: float = 0.15
    td_less_step_min_s: float = 60.0
    # Changes smaller than these are ignored (noise, not evidence).
    kp_deadband_rel: float = 0.05
    ki_deadband_rel: float = 0.15
    td_deadband_s: float = 120.0

    # Minimum time between parameter changes, so each change can be judged
    # before the next one.  Detuning (making things gentler) waits less.
    min_interval_up_s: float = 12 * 3600.0
    min_interval_down_s: float = 3 * 3600.0

    # SIMC: tau_c = lambda * theta.  1.5 rather than SIMC's default 1.0
    # because overshoot costs hours here (passive cooling is slow).
    simc_lambda: float = 1.5
    # Ti may not drop below this multiple of (tau_c + theta).  SIMC uses 4.
    simc_ti_factor_min: float = 2.0
    # Heat-ups with a dead time needed before the SIMC Ki is used.
    simc_min_episodes: int = 2

    # Heat-up episode detection.
    heatup_min_step_c: float = 0.5     # setpoint step that starts an episode
    heatup_min_error_c: float = 0.4    # room must be at least this far below
    # The step is measured from the last target that stood at least this
    # long (2.24.2): one taken back within the settle of a change by hand is
    # no target the room was on.  10 Nov 2026, study: 15.5 °C picked by hand
    # and Resume schedule 3 s later, the room 0.48 under Comfort on a
    # radiator still hot from preheat, read as a step 15.5 -> 20.0 and
    # booked as a heat-up; it pushed a heat-up with an 8.9-min dead time out
    # of the five kept, and the dead time went to 18.5 min.
    heatup_step_settle_s: float = MANUAL_SETTLE_S
    # An episode that started this far below the target or more ran at full
    # power, heat then coast, with Kp and Ki unused (RegulationConfig's
    # heatup_enter_c, kept equal by a test); one that started closer was a
    # hold's, which Kp and Ki shape.  So a change of the configured Kp or Ki
    # keeps the first kind and the braking time learned from them, and
    # drops the second (Autotuner._restart_gains, 2.19.1).
    full_power_step_c: float = 0.8
    # A heat-up the hold ran, never at full power (2.27.1): no cycle of it
    # was in mode heat or a hold's full push (AutotuneSample.full_power).
    # Its coast and overshoot are the hold's and the stop's, not a full
    # radiator's after full power, which is what the braking time is, and its
    # rise is not the heating rate preheat plans with: it is judged and
    # logged, and nothing of it is counted or kept (Autotuner._on_heatup).
    # 15 Nov 2026, living room: Frost protection by hand 17:42-18:26, then
    # back 0.43 under; the hold pushed +1.4 over the valve's reading, the
    # stop came 18 min in on a rise still speeding up, and the room peaked
    # +0.45 (people in, CO2 ~1000 ppm all evening): booked as a heat-up, its
    # 16-min coast and +0.45 took the braking time 16.4 -> 21.3 min.  A save
    # from before has no record of how an episode ran: one that started
    # under full_power_step_c with its peak demand in the first 15 min
    # (demand0_c) under full_power_demand_c is taken as hold-run and dropped
    # once on load (Autotuner._recheck_hold_run).  RegulationConfig's
    # hold_push_c (a hold's push from which it is a full push; a test keeps
    # them equal): a heat command is 25 °C, 5-12 °C over the valve's reading.
    full_power_demand_c: float = 2.5
    heatup_max_s: float = 5 * 3600.0   # give up if the target is not reached
    heatup_settle_s: float = 45 * 60.0 # flat/falling this long after the peak
    # A TRV demand this high after the demand went <= 0 means heating
    # restarted (a stepped top-up): the episode ends there.
    heatup_reheat_demand_c: float = 1.0
    # A heat-up is measured up to its own first peak: once the TRV was told
    # to stop and the room, having risen, rises no faster than this over 10
    # min, its coast has stalled, and a rise after that (rate_min_c_per_h or
    # faster) is people, sun or a small hold push, not this heat-up's
    # radiator (24 Oct 2026, living room: the room stalled at 19.97, then
    # lunch guests took it to 20.49 with the valve shut; booked as a 33-min
    # coast, +0.48 °C and a 46-min dead time, it raised the braking time
    # 10.3 -> 13.1 min and the next morning stopped 0.35 °C short).  The
    # regulator's slope deadband.
    coast_stall_c_per_h: float = 0.1
    # The same without a full stall (2.23.2): once the room's rise after the
    # stop has slowed to ``coast_slow_frac`` of the fastest it rose since
    # the stop (the heat already in the radiator and the air still arrives
    # for a few minutes, so the rise may first speed up), a rise
    # ``coast_rebound_c_per_h`` faster than the slowest since (and at least
    # ``rate_min_c_per_h``) is not the radiator, whose heat only tails off,
    # and the coast ends at that slowest point.  4 Nov 2026, second bedroom:
    # stopped at 22:05 rising 0.2 °C/h, 0.4 for 10 min, 0.1 at 22:20, then
    # 0.7, 1.0, 2.1, 2.5 °C/h by 22:35 with the valve shut and its own
    # reading falling (the room itself at bedtime): booked as a 133-min
    # coast and +0.36, it took the braking time 26.4 -> 39.7 min.  7 Nov,
    # master bedroom: the same at 0.1 -> 0.4-0.5 °C/h, 30-48 min after the
    # stop (booked as a 26-min coast and +0.08; measured to its slowest
    # point, 18 min and 0.00).  Replayed on every recorded heat-up of 1-9
    # Nov (four rooms, ``tests/fixtures/heatups_2026_11.json``), nothing
    # else moved: the radiator's own speed-up right after a stop (second
    # bedroom, 2 Nov: 1.9 -> 3.2 °C/h in the 9 min after) comes before the
    # rise has slowed.
    coast_slow_frac: float = 0.5
    coast_rebound_c_per_h: float = 0.3
    # Smaller steps still show overshoot and coast, but the dead time and
    # heating rate need a bigger rise to stand out from sensor noise.  0.6
    # for both: with a 0.01 °C sensor a 0.6 °C rise is 60 steps, and in mild
    # weather a night setback can leave less than 0.8 °C to climb (living
    # room, 15 Oct 2026: 0.75 °C), so with 0.8 no dead time, and so no SIMC
    # Ki, was ever learned there.
    theta_min_step_c: float = 0.6
    rate_min_step_c: float = 0.6
    # An episode cut short by the schedule is kept if the TRV demand had
    # already gone <= 0 at least this long before (coast as a lower bound),
    # or if it ran at least this long (dead time and heating rate only).
    truncated_min_after_cross_s: float = 15 * 60.0
    truncated_min_duration_s: float = 45 * 60.0
    # A longer gap between two regulation cycles ends the episode in
    # progress.  This also decides whether a heat-up survives a restart.
    max_gap_s: float = 600.0
    # No heat-up episode starts within this long after a window was open:
    # the room's rise is its own recovery, not the radiator's (18 Oct 2026,
    # living room: a heating rate of 3.7 °C/h, a "coast" of 5 min and an
    # overshoot of -1.16 °C learned from the 10 min after a window closed;
    # the study booked its whole 45-min recovery as coast).
    window_settle_s: float = 1800.0

    # Hold windows (steady setpoint, room near target, heating active).
    hold_window_s: float = 3 * 3600.0  # evaluated every window
    # A swing is judged over the last 6 h of the hold (2.27.5; 24 h until
    # then).  A window that changes nothing is not cleared, so while the
    # target stands its samples run on, and with 24 h a cycle could be
    # pieced together from unrelated events: 22 Nov 2026 03:20, living room
    # (one target, 21.0, day and night), the buffer reached back to 18:20
    # and its three crossings were an evening of people (+0.54 at 21:29,
    # the valve shut, the deadband decay draining the integral +0.29 ->
    # +0.03), its rebuild over 4 h (0.14 under at 01:40) and an ordinary
    # top-up (+0.37 at 02:44): "oscillation ±0.39 °C, period 318 min, the
    # integral swung with it (0.27 °C a cycle)", an emergency, Kp 2.20 ->
    # 1.87 and Ki 0.00046 -> 0.00032 -> 0.00023.  Replayed, a buffer of
    # 7.5 h or more flags it, 7.25 h or less does not (8 h would not have
    # fixed it).  Three crossings take one and a half periods after the
    # first excursion: 6 h holds them for a cycle up to 3.5 h wherever the
    # window starts, 4.5 h in about half the windows (they slide every 3 h),
    # 6 h never.  plant_sim's integral cycles: the oscillating test room
    # 2.4-3.0 h at 0 °C and 3.4-4.4 h at 8 °C (Ki 0.001-0.01), still seen
    # and calmed as fast; none in the four Tado rooms at any Ki up to 0.01.
    # The price: the coarse-sensor variant of that room with the 20-min
    # release look-ahead (2.20's; an option) cycles in 5.6-6.8 h, which 24
    # h calmed (swing 0.86 -> 0.47) and 6 h leaves as it is; with the stock
    # 10 min it is never judged at all.  Three half-cycles inside the
    # buffer also bound the slowest period counted, so the 12-h cap
    # (osc_max_period_s) is gone: it could no longer be reached.
    hold_buffer_s: float = 6 * 3600.0
    hold_settle_s: float = 3600.0      # setpoint unchanged this long first
    hold_after_heatup_s: float = 1800.0  # and this long after a heat-up ended
    hold_start_max_error_c: float = 0.5
    hold_min_heating_fraction: float = 0.2  # passive cool-downs are not holds
    hold_offset_c: float = 0.15        # mean error that counts as an offset
    osc_amplitude_c: float = 0.15      # swing beyond +/- this around the mean
    osc_min_half_cycles: int = 3
    # Oscillation faster than this many dead times is blamed on Kp, slower
    # on Ki (an integrating loop with too much P rings at ~4 theta).
    osc_fast_period_factor: float = 6.0
    # Emergency detune when the swing is this many times osc_amplitude_c.
    emergency_amplitude_factor: float = 2.0
    # A swing is the gains' only when the hold's integral swung with it
    # (2.27.2, AutotuneSample.integral_c, HoldMetrics.integral_swing_c): by
    # at least this much a cycle, the lesser of its total rise and its
    # total fall between the swing's first and last crossing.  In a gain
    # limit cycle the integral is the state that cycles: it winds up while
    # the room is under, opens the valve wide, and drains in the overshoot
    # (the deadband decay), cycle after cycle.  Otherwise the swing is the
    # hold's own stop/release cycle (the stop on its forecast, the room
    # carried over by the radiator, people or the sun with the valve shut,
    # a slow fall to the release line): no gain made it and no gain cut
    # ends it.  Live, 12 and 16-17 Nov 2026, living room: three such swings
    # (±0.23-0.29 °C) cut Kp 2.5 -> 2.12, 2.0 -> 1.7 and Ki 0.00036 ->
    # 0.00025; the room was in stop 67-76 % of each window, the valve open
    # 20-27 % (never over 58 %), every peak came with it shut, and the
    # integral swung 0.01-0.03 °C a cycle (0.09 at most in any recorded
    # swing, four rooms, 12-19 Nov).  In plant_sim's oscillating test room
    # it swings 1.1-1.75 a cycle at Ki 0.01, 0.28 at 0.0012.
    osc_integral_swing_c: float = 0.2
    # The hold's band (RegulationConfig.stop_over_c / release_below_c, an
    # option per room since 2.20.0).  The stop and the release swing the room
    # across it by design, so the swing thresholds above were set for a band
    # of osc_band_ref_c either side of the target and widen by as much as the
    # band is wider (never narrow), and a lasting offset is measured from the
    # band's middle.  Without that a wider band reads as a gain problem: every
    # stop-to-release cycle an oscillation, Kp and Ki cut for it.
    hold_band_over_c: float = 0.1
    hold_band_under_c: float = 0.1
    osc_band_ref_c: float = 0.1

    def band_widening_c(self) -> float:
        """How much wider the hold's band is than the one the swing
        thresholds were set for, each side (0 when it is not wider)."""
        half = (self.hold_band_over_c + self.hold_band_under_c) / 2.0
        return max(0.0, half - self.osc_band_ref_c)

    def band_middle_c(self) -> float:
        """The hold's band's middle as an error (positive: under the target)."""
        return (self.hold_band_under_c - self.hold_band_over_c) / 2.0

    # Targets.
    overshoot_target_c: float = 0.2    # acceptable heat-up overshoot
    undershoot_sag_c: float = 0.2      # peak this far below target = braked too early

    # Trim factors applied on top of the model-based targets.
    kp_trim_min: float = 0.25          # = kp_rel_min
    kp_trim_max: float = 1.5
    ki_trim_min: float = 0.05          # = ki_rel_min
    ki_trim_max: float = 3.0
    td_trim_min: float = 0.5
    td_trim_max: float = 2.5

    # Evidence: number of episodes kept for medians, and how many must agree
    # before a value moves in the "more heat" direction.
    history_len: int = 5
    confirm_up: int = 2

    # Watchdog: an update is rolled back if the next episodes are worse by
    # this much (overshoot, °C) or a new oscillation appears.
    # After a rollback the tuner carries on straight away (no freeze, nothing
    # blocked); a retry needs fresh evidence and the normal rate limit.
    rollback_margin_c: float = 0.2
    # A trial ends, the change kept, after this long whatever was judged
    # (2.27.3: 3 days; 7 until then).  Judged heat-ups are rare (14-19 Nov
    # 2026: 1-2 a room in five days), so at 7 days every smoothed "less
    # braking" step cost about a week.  It also ends early on a judged
    # heat-up that lands undershoot_sag_c short (Autotuner._on_heatup).
    pending_timeout_s: float = 3 * 86400.0

    # Plausibility of identified values; anything outside is discarded.
    theta_min_s: float = 180.0
    theta_max_s: float = 3600.0
    rate_min_c_per_h: float = 0.2
    rate_max_c_per_h: float = 10.0


# ---------------------------------------------------------------------------
# Preset defaults
# ---------------------------------------------------------------------------

@dataclass
class PresetConfig:
    """Temperature settings for each preset mode."""

    comfort_target_c: float = 20.0   # default comfort temperature
    eco_target_c: float = 17.0       # fixed eco temperature (independent of comfort)
    boost_target_c: float = 25.0     # fixed target during boost
    boost_duration_min: int = 30     # auto-revert to comfort after this many minutes
    away_target_c: float = 17.0      # fixed target when away
    frost_protection_target_c: float = 7.0   # frost protection temperature


# ---------------------------------------------------------------------------
# Full regulation config with safety rails
# ---------------------------------------------------------------------------

@dataclass
class RegulationConfig:
    """All regulation parameters and safety limits."""

    tuning: CorrectionTuning = field(default_factory=CorrectionTuning)
    presets: PresetConfig = field(default_factory=PresetConfig)

    # Absolute temperature limits for commands sent to Tado.
    #
    # Tado V3+ radiator thermostats (reached over HomeKit or the cloud
    # integration) accept 5–25 °C only.  Commanding above 25 makes
    # ``climate.set_temperature`` raise ServiceValidationError
    # ("Provided temperature X is not valid. Accepted range is 5 to 25"),
    # so every write is rejected and the room never heats.  Because the
    # regulator clamps to these limits *before* deciding, keeping the
    # ceiling here (rather than clamping at send time) also keeps the
    # anti-windup saturation logic honest.
    min_target_c: float = 5.0
    max_target_c: float = 25.0

    # Anti-windup limits for the integral correction term
    integral_min_c: float = -2.0
    integral_max_c: float = 2.0

    # Integral deadband: only accumulate integral when |error| < this value.
    # Outside this zone the integral decays, preventing buildup during gross
    # heating/cooling transients that would cause overshoot.
    integral_deadband_c: float = 0.3

    # Decay factor applied to the integral each cycle when |error| >= deadband.
    # 0.95 means ~5% reduction per 60s cycle → drains in ~15 min.
    integral_decay: float = 0.95

    # The integral is kept while the room's target is at the frost level
    # (2.27.0): neither decayed nor grown while the setpoint is at most
    # min_target_c + integral_hold_frost_margin_c, 7.0 °C (Frost protection
    # picked by hand, its stock 7.0 included, an open window's frost
    # protection, Roomstat switched off), for at most integral_hold_frost_max_s of frost-level time without a
    # break (counted from the cycles' own time steps); after that it decays
    # as above, so an Off that lasts all day carries no stale integral.
    # 0 = off (the integral decays at the frost level as at any target far
    # below the room).  The integral is the room's slow balance, the push
    # the hold has learned it needs; decaying it at -16 °C error emptied it
    # within the hour, and the next hold ran short (14 Nov 2026, living
    # room: Frost protection by hand 22:20-23:00 took it +0.42 -> +0.05, the
    # room 0.27 under at 23:00, rebuilt to +0.64 only by morning).  An
    # ordinary setback (Night, Away), a heat-up, a Boost and an overshoot
    # still decay it (regulation.py, "Integral").
    integral_hold_frost_margin_c: float = 2.0
    integral_hold_frost_max_s: float = 10800.0

    # Rate limiting: minimum seconds between commands to Tado (battery saving)
    min_command_interval_s: float = 180.0

    # Minimum difference to current Tado setpoint before sending a new command
    min_change_threshold_c: float = 0.3

    # Room slopes below this (°C/h) are treated as flat, so sensor jitter
    # does not count as rising or falling.
    slope_deadband_c_per_h: float = 0.1

    # A room reading that fell this much since the previous cycle is a
    # draught or a glitch, never a heating need: that cycle keeps the
    # previous reading, so neither a heat-up nor a hold push starts on it.
    # A fall that goes on is accepted one cycle later (the window action,
    # when there is a sensor, has usually taken over by then).  19 Oct 2026,
    # living room: the sensor fell 19.94 -> 18.92 in one minute as a window
    # opened and 25 °C went out 16 s before the window action's 5 °C.
    fast_fall_c: float = 0.5

    # The controller (regulation.py).  The Tado's own controller opens the
    # valve fully only when its setpoint is well above its own reading
    # (about +5 °C) and stays shut only well below it (about -2 °C); in
    # between it throttles, pulses and re-opens by itself as its reading
    # falls.  So heat-ups run at full power and end with a firm stop, and
    # near the target fine adjustments are cut by a firm stop ahead of an
    # overshoot.
    #
    # Stock values from two real rooms (11 Oct 2026, Tado V3+ over HomeKit;
    # tests/plant_sim.py LIVING_ROOM_FIT / SECOND_BEDROOM_FIT) and two
    # generic ones, at 5 and 11 °C outdoors, with a valve that modulates and
    # one that pulses, auto-tune on: room RMS error 0.04-0.08 °C on average
    # while holding (only 25/5: 0.06-0.12; the old PI: 0.19-0.27), heat-up
    # overshoot <= ~0.2 °C, 45-100 commands a day (25/5: 20-60; old PI:
    # 70-110).
    #
    # Heat-ups: a deficit of heatup_enter_c or more heats at full power (the
    # maximum) until the heat still in the radiator is predicted to carry
    # the room to within heatup_exit_c of the target: error - Td x rise
    # rate.  Then the minimum while the room still rises (coast).  0.1 stops
    # a little short: the slope estimate lags while the room is still
    # accelerating, and the hold picks up any shortfall.
    # 0.8 since 2.8.2 (1.0 before; owner's choice, on trial): a morning
    # deficit of 0.8-0.9 °C ran as a hold whose command sat +4 above the
    # valve's reading, which is full power anyway, but (a) it ended on the
    # stop rule, not the heat-up's Td exit and coast, and (b) a mid-range
    # command is not the strong signal a Tado answers at once: the second
    # bedroom's valve stayed idle for 21 min on a +4.3 hold (19 Oct 2026)
    # and 9 min the day before, while every 25 °C command was answered in
    # 1-3 min.  Simulated (four rooms, deficits 0.6-0.9, 8 and 12 °C
    # outside, 0.7 vs 1.0): morning peak +0.24 -> +0.14 in the generic
    # living room, +0.08 -> +0.06 fitted second bedroom, commands -5..-12 %,
    # hold RMS unchanged, 14-26 min slower to the target in the two slow
    # rooms (Td exit, then coast).
    heatup_enter_c: float = 0.8
    heatup_exit_c: float = 0.1
    # A hold that pushes hard ends like a heat-up (2.10.4).  Once the hold's
    # push (command - the valve's reading = (1 + Kp) x error + I) reaches
    # hold_push_c, the valve is at or near full output and the radiator
    # fills with heat as in a heat-up: the push then ends on the heat-up's
    # exit (error - Td x rise <= heatup_exit_c) and coasts, until the hold
    # is left (coast, stop or heat-up).  Without it such a push ended on the
    # stop rule, 0.2 °C of landing later.  26 Oct 2026, second bedroom: a
    # 0.76 deficit at 06:00 (just under heatup_enter_c) ran as a hold at
    # +3.1 over the valve's reading, which the valve answered at 100 %; the
    # stop rule shut it at 06:31, the heat-up exit would have at 06:28 (Td
    # 25 min), and the room went on rising for 24 min on the radiator's
    # heat.  2.5 (owner's choice, 26 Oct 2026; 3.0 was proposed): the Tado
    # answers +1..+3 by throttling and pulsing (30-40 % on average) once its
    # radiator is warm, +3 and more from a cold radiator at full power.
    # Simulated (four rooms, 5-12 °C outside, morning deficits 0.4-1.2, two
    # seeds, auto-tune on; tests/plant_sim.py), 2.5 against today: morning
    # peak +0.19..+0.22 -> +0.10..+0.14 in the generic living room at 0.6-0.7
    # deficits (Td 15-18 min learned), +0.24 -> +0.18 in the generic slow
    # room at a 0.4 deficit and +0.16 -> +0.13 at 5 °C; the fitted living
    # room within +-0.01; the fitted second bedroom +0.01..+0.03 (it learns a
    # Td of about 0: its coast stalls just short and the hold tops up); hold
    # RMS within +-0.01 except +0.02 in the generic living room at a 0.4
    # deficit; commands -9..+13 %; heat-ups (deficit 1.2) unchanged.  3.0
    # left the generic living room at +0.15 at 12 °C / 0.6 (2.5: +0.10) and
    # the 0.4 deficits as they are, with the fitted rooms the same within
    # 0.02.  2.0 did no better.  Any rising hold (no threshold) halved the
    # generic rooms' hold RMS but more than doubled the fitted second
    # bedroom's commands (stopping at the target, again).
    hold_push_c: float = 2.5
    # Near the target, a firm stop (the minimum) once the room is predicted
    # to be stop_over_c over the target within the braking time Td, but at
    # least stop_lead_s, so the radiator's leftover heat lands at most
    # there (the coast is the same however the heat got there).  Released
    # only once the room is predicted to *need* heat: release_below_c
    # below the target within release_lead_s (a falling room is released
    # that far ahead, so the radiator is warm again in time; a flat one
    # waits until it is there).  Until 2.7 the release came while the room
    # was still 0.02 above the target: the hold then commanded 0.2-0.5
    # below the valve's reading, where a Tado trickles on its own (17 Oct
    # 2026, three rooms: 16 % for 10 min, +0.2-0.4 °C for the next 1-2 h).
    # 0.1 below (owner's choice, 2.7.1): the room spends part of its time a
    # little under the target instead of always a little over.  Simulated
    # (fitted rooms, auto-tune on): hold RMS +0.01, overshoot and commands
    # unchanged, time more than 0.05 under 4 -> 8 %; 0.15 doubles the RMS
    # in the generic rooms.  Without the firm stop the valve keeps heating
    # just below its reading (0.05-0.08 °C RMS, +0.3 °C peaks).
    # Both are options per room since 2.20.0 (hold_band_option; owner, 3 Nov
    # 2026: "The -0.1 / +0.1 target is currently hard coded. Can you make
    # this a parameter?"), 0.1-0.5 in 0.05 steps (tenths 2.21.0-2.24.2).
    stop_over_c: float = 0.1
    stop_lead_s: float = 600.0
    release_below_c: float = 0.10
    # The release's look-ahead: 10 min since 2.21.0 (20 since 11 Oct 2026,
    # chosen then for a radiator lag of 30-35 min, never measured), and an
    # option per room (release_lead_option; owner, 3 Nov 2026).  Measured on
    # 43 clean releases, 25 Oct - 3 Nov 2026 (stop -> hold, the room
    # falling, no window, target step or new stop before its trough): the
    # 20-min forecast, not the line, released 42 of them, 16 while the room
    # was still above the target (15 of 25 in the living room), where the
    # hold asks for less than the valve's reading and a Tado trickles; the
    # valve answered a median 1.4 min after, the room bottomed out a median
    # 4.5 min after (3-9.5; the second bedroom 5-52 on pushes of +0.1-0.3)
    # only 0.04 lower, so 0.07 under the target: the band's lower half went
    # mostly unused, and the peaks after were +0.20 median (+0.26 after a
    # release above the target, +0.17 at or under it).  Replayed on the same
    # releases (straight-line falls), 20 -> 10 min at a 0.2 line: releases
    # above the target 9 -> 2 of 43, troughs 0.12 -> 0.18 under.  10, not
    # the 4.5 measured: part of that quick turn is the room's own fall
    # slowing after a stop, and 10 is the stop's own minimum look-ahead.
    # The braking time is not this delay: it is a full radiator's coast
    # after a heat-up (10-30 min here), a release opens the valve partly on
    # a radiator still warm.
    release_lead_s: float = 600.0

    # Valve look-ahead (lookahead.py, an option per room, 2.14.0): while the
    # valve's own reading falls faster than this, a hold command is lowered
    # by the learned look-ahead times the fall beyond it, at most by
    # lookahead_cap_c.  The deadband keeps the reading's 0.1 °C steps (a
    # cloud zone's reading is polled every ~3 min) from moving the command.
    lookahead_deadband_c_per_h: float = 0.3
    lookahead_cap_c: float = 1.5

    # Fail cold (see CLAUDE.md "Failure handling").  Every command is an
    # overlay that lasts until the next one, so a maximum command left in
    # place by a dead Home Assistant, network or cloud keeps the valve open
    # (with the negative valve offsets, 25 °C is a real 30-35 °C).  With
    # heat_timer_s > 0 a maximum command to a cloud TRV
    # (const.CLOUD_TRV_PLATFORMS) is a Tado timer overlay of this length
    # instead: if nobody renews it, the zone falls back to its Tado app
    # schedule, which must then be 5 °C or Off.  It is renewed once half of
    # it has passed while the command is still the maximum (one extra
    # command per heat_timer_s / 2 while heating).  0 = off: the
    # integration cannot check the Tado schedule, so the owner enables it
    # per room once the schedules are at the floor.  At least
    # HEAT_TIMER_MIN_S when on.
    heat_timer_s: float = 0.0
    # No regulation cycle completed for this long (cycles stopped, or
    # returning early every time): the room is reported as stalled, and a
    # maximum command still in place is replaced by the minimum.
    cycle_watchdog_s: float = 600.0


# ---------------------------------------------------------------------------
# Valve look-ahead (lookahead.py, climate_lookahead.py)
# ---------------------------------------------------------------------------

@dataclass
class LookaheadConfig:
    """How the valve's look-ahead is learned (lookahead.LookaheadLearner).

    A release is a hold command to a shut valve.  Its sample is the valve's
    first heating power report above 0 within ``observe_s`` of the command,
    against the push the valve held (its setpoint minus its reading) and how
    fast its reading fell.  Living room, 23-30 Oct 2026 (36 releases): the
    first response follows push + 13 min x fall (r = 0.85; first % = 16 +
    38 x (push + 15 x fall per min), R^2 0.73), and comes 1-6 min after the
    command, so 8 min is enough for the cloud's 3-minute polls.
    """

    # Releases kept for the fit, and how many before it is trusted.
    window: int = 24
    min_samples: int = 6
    observe_s: float = 480.0
    # An answer is judged by its report time (the valve's own when the
    # sensor carries it), so one made within observe_s may reach Home
    # Assistant up to a poll later: the release is given up only this much
    # after the window.
    answer_seen_late_s: float = 240.0
    # The look-ahead shows only in releases on a falling reading: a fit is
    # trusted once min_falling of them fell falling_c_per_h or more, and the
    # look-ahead is known to within max_uncertainty_s (one standard error).
    # 2 Nov 2026: with a count alone (8, until 2.18.2), the master bedroom's
    # first fit rested on one falling release among seven (its answers
    # scatter about 20 %), and one more release would have swung it 5-15
    # min.  On a synthetic Tado (16 + 38 x (push + L x fall), 8-12 % noise,
    # the rooms' release mixes, 250 runs each; scratch la_gate/): runs that
    # ever used 5 min or more too much 26 % -> 13 % (worst case 49 -> 26 %),
    # releases to within 3 min of a 13-min valve for good 12 -> 11-12 at 8 %
    # noise and 12-13 -> 19-20 at 12 %.  ±4 min halved the wrong runs again
    # (9 %) but was slower (14-22).
    min_falling: int = 3
    falling_c_per_h: float = 1.0
    max_uncertainty_s: float = 300.0
    # And the valve's answer per °C of push must itself be known to within
    # this share (one standard error): the look-ahead is a ratio over it,
    # and the delta method understates its error when it is not (2.19.0
    # review).  The look-ahead's error is also scaled to one sigma of
    # Student's t for the fit's few degrees of freedom.
    max_push_gain_rel_uncertainty: float = 0.3
    # The look-ahead in use starts at 0 and moves step_frac of the way to a
    # trusted fit per release (until 2.18.2 at most 2 min per release, which
    # took 7 releases to reach 13 min); a gap under deadband_s is left alone.
    step_frac: float = 0.5
    deadband_s: float = 60.0
    max_lookahead_s: float = 1200.0
    # The fit is trusted only when the releases spread enough in fall rate
    # (sd, °C/h) for the look-ahead to show, the valve clearly answers the
    # push (%/°C), and push and fall are not too entangled (|r|): with the
    # look-ahead in use the push is lowered on a falling reading, so the
    # two become correlated.
    min_fall_spread_c_per_h: float = 0.5
    min_push_gain_pct_per_c: float = 10.0
    max_push_fall_correlation: float = 0.9
    # A report at or above this is the valve fully open: the push no
    # longer shows in it, so it says nothing about the look-ahead.
    saturated_pct: float = 98.0
    # The valve's reading slope (Theil-Sen, autotune.SlopeEstimator): a
    # 12-min window, known once it has 4 samples.
    slope_window_s: float = 720.0
    slope_min_samples: int = 4
    slope_max_gap_s: float = 400.0


# ---------------------------------------------------------------------------
# Controller options per room (the hold's band, the release's look-ahead)
# ---------------------------------------------------------------------------

def _option_in_range(value: object, default: float, lo: float, hi: float) -> float:
    """An option (°C): the value when it is a number within lo..hi,
    otherwise the default."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number) or not lo - 1e-9 <= number <= hi + 1e-9:
        return default
    return round(number, 3)


def _stepped_option(value: object, default: float, lo: float, hi: float, step: float) -> float:
    """A temperature option in steps of ``step`` (°C): the value, to the
    nearest step (halves up), when that is within lo..hi, otherwise the
    default."""
    number = _option_in_range(value, float("nan"), -math.inf, math.inf)
    if math.isnan(number):
        return default
    steps = math.floor(number / step + 0.5 + 1e-9)
    stepped = round(steps * step, 3)
    if not lo - 1e-9 <= stepped <= hi + 1e-9:
        return default
    return stepped


# The hold's band (RegulationConfig.stop_over_c / release_below_c), options
# per room since 2.20.0, °C.  In 0.05 steps (2.20.0, and again since 2.25.0:
# the owner, 13 Nov 2026, "-0.15 to +0.15"); in tenths 2.21.0-2.24.2 (the
# owner, 3 Nov 2026: "these numbers must be at 0.1C granularity"), so
# values saved then are steps too.  At least 0.1: a stop at the target
# itself was dropped (2-3x the commands), and a release at or above it parks
# the hold just below the valve's reading, where a Tado trickles.
HOLD_BAND_MIN_C = 0.1
HOLD_BAND_MAX_C = 0.5
HOLD_BAND_STEP_C = 0.05


def hold_band_option(value: object, default: float) -> float:
    """A hold band option (°C): the value to the nearest 0.05 (halves up)
    when within HOLD_BAND_MIN_C..HOLD_BAND_MAX_C, otherwise the default."""
    return _stepped_option(value, default, HOLD_BAND_MIN_C, HOLD_BAND_MAX_C, HOLD_BAND_STEP_C)


# The release's look-ahead (RegulationConfig.release_lead_s), an option per
# room since 2.21.0, in minutes.  0: heat again only at the release line.
RELEASE_LEAD_MIN_MIN = 0
RELEASE_LEAD_MAX_MIN = 30


def release_lead_option(value: object, default_s: float) -> float:
    """The release look-ahead option (minutes) as seconds: the value when it
    is a number within RELEASE_LEAD_MIN_MIN..RELEASE_LEAD_MAX_MIN, otherwise
    the default (seconds)."""
    minutes = _option_in_range(value, float("nan"), RELEASE_LEAD_MIN_MIN, RELEASE_LEAD_MAX_MIN)
    return default_s if math.isnan(minutes) else minutes * 60.0


# ---------------------------------------------------------------------------
# Preheat on the way home (preheat.py, climate_preheat.py)
# ---------------------------------------------------------------------------

@dataclass
class PreheatConfig:
    """The numbers of the preheat rule (preheat.PreheatController).

    The owner's choices (25 Oct 2026); each is an option under Configure →
    Preheat timing, explained there.

    lead_s: added to the heat-up time, so a room is at its temperature a
        little before the expected arrival, not on the dot (an arrival that
        comes a few minutes early is still warm).
    rate_factor: the heat-up time uses this share of the room's learned
        heating rate.  The auto-tuner's rate is the steepest rise of a
        heat-up; the start (valve opening, radiator warming) and the end are
        slower.  On 37 recorded heat-ups (18-25 Oct 2026) 0.8 started 34 early
        enough (typically 24 min early); 1.0 would have started rooms 4-8 min
        later and made three more late.  Lower starts earlier.
    slip_s: a heading-home preheat stops when the expected arrival moves more
        than this much later than when it started and the room is no longer
        due (the owner: no wasted heat); it starts again when the new arrival
        is due.  Home ETA's estimate wobbles by a few minutes with traffic.
    cap_s: a heading-home preheat stops this long after it first started
        for a trip home, and starts no more on that trip (a backstop: a trip
        home that never ends).  Slips, restarts and breaks (a window, a
        change by hand) don't re-arm it; the trip ends when its expected
        arrival is gone for ``arrival_grace_s`` or someone is home.
    fall_delay_s: a drop to a cooler level (close → nearby → away) waits
        this long; a rise applies at once.  A phone hovering at 800 m or at
        the near-home radius can't make the target flap.
    arrival_grace_s: an expected arrival that goes unknown (the trip home
        ended, or Home ETA reloading) ends a heading-home preheat only after
        this long; nothing new starts meanwhile.
    recovery_default_c: the 30-minute recovery until the room has learned
        its own (preheat.RecoveryLearner).
    fallback_rate_c_per_h / fallback_dead_time_s: the heat-up time's
        heating rate and dead time until the auto-tuner has learned them
        (deliberately slow: a room that starts early wastes a little, one
        that starts late arrives cold).
    max_arrival_ahead_s: an expected arrival further ahead than this is a
        fault, not a trip home, and is ignored.
    """

    lead_s: float = 300.0
    rate_factor: float = 0.8
    slip_s: float = 1200.0
    cap_s: float = 4 * 3600.0
    fall_delay_s: float = 600.0
    arrival_grace_s: float = 600.0
    recovery_default_c: float = 0.5
    fallback_rate_c_per_h: float = 1.0
    fallback_dead_time_s: float = 1200.0
    max_arrival_ahead_s: float = 12 * 3600.0


@dataclass
class RecoveryConfig:
    """How the 30-minute recovery is learned (preheat.RecoveryLearner).

    An episode is a target rise of ``min_step_c`` or more (the auto-tuner's
    heat-up step) that leaves the room ``min_deficit_c`` or more below it.
    One in which the room comes within ``reach_c`` of the target by its 30
    minutes is dropped: its rise is capped by the deficit, so it would
    understate the room (a 0.6 °C step reached in 25 min says only "0.6 or
    more").  ``min_episodes``: as for the auto-tuner's dead time, one
    heat-up is not enough.  No episode starts within
    ``window_settle_s`` of a window (the auto-tuner's rule: the room then
    re-warms on its own), and a gap of more than ``max_gap_s`` between
    cycles ends one (the auto-tuner's ``max_gap_s``).
    """

    window_s: float = 1800.0
    min_step_c: float = 0.5
    min_deficit_c: float = 0.5
    reach_c: float = 0.1
    history_len: int = 10
    min_episodes: int = 2
    window_settle_s: float = 1800.0
    max_gap_s: float = 600.0


# ---------------------------------------------------------------------------
# Comfort state (sensor.<room>_comfort, comfort.py; 2.28.1)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ComfortConfig:
    """How the comfort state reads a room against the target it is
    regulated to (``comfort.ComfortTracker``).

    ``band_c``: on target within this either side (the owner's Heating
    insights dashboard counted "too cold" / "too warm" at 0.3 °C before
    2.28.1).  ``hysteresis_c``: a room over or under the band leaves that
    side only once it is this much back inside, so a room sitting on the
    line does not flap; a target move smaller than the band does not
    reclassify the room (see comfort.py).  ``keep_s``: a saved memory older
    than this is not taken back (nothing was regulated meanwhile: the start
    counts as heating resumed), as the hold's integral
    (``INTEGRAL_KEEP_S``).  ``warming_max_s``: a warm-up (a target rise of
    the band or more, or heating resumed with the room under the band) that
    has not reached the band within this long reads too cold until it
    arrives or the target next rises by the band or more.  3 h, fixed, not
    learned: the longest heat-ups recorded here took about 2 h 15 min (the
    living room's 06:00 of 5 Dec 2026, 133 min), and preheat's longest is
    4 h (CLAUDE.md, "Comfort state").
    """

    band_c: float = 0.3
    hysteresis_c: float = 0.05
    keep_s: float = 3600.0
    warming_max_s: float = 10800.0


# ---------------------------------------------------------------------------
# Out-of-band alarm (binary_sensor.<room>_out_of_band)
# ---------------------------------------------------------------------------

@dataclass
class OutOfBandConfig:
    """When a room counts as stuck outside its target band.

    Hot: the room is ``band_c`` or more above ``max(setpoint, the lowest
    reading since the setpoint was last lowered)`` for ``band_min``.  The
    second term keeps a room that is still cooling after a setback from
    counting: on 11 Oct 2026 the living room went 20 -> 18 °C at 21:30 and
    was still at 18.66 °C at 06:00, so "0.5 above the setpoint" alone would
    have been on all night.
    Cold: the room is ``band_c`` or more below the setpoint for
    ``cold_band_min``, counted again from every setpoint rise, so a normal
    heat-up never counts.
    """

    band_c: float = 0.5
    band_min: float = 30.0
    cold_band_min: float = 120.0


# ---------------------------------------------------------------------------
# Hot water control and boiler statistics (boiler.py, hotwater_*.py)
# ---------------------------------------------------------------------------
# Every number below comes from the recorded pipes of 4-5 Dec 2026 (flow and
# return, 12:15 on the 4th to 14:15 on the 5th; ``tests/fixtures/
# pipes_2026_12_04_05.json``), the boiler status template of 5 Dec 2026 and
# the owner's meter readings.  Frozen: they are the controller's settings,
# not its state.

@dataclass(frozen=True)
class BoilerObserverConfig:
    """How the burner is read from the two pipe sensors (boiler.BurnerObserver).

    The sensors report each 0.6 °C change, at most once every 20 s (about
    20 s apart while the pipes move, a few 10 s apart), with a 10-minute
    heartbeat; the observer keeps its own slopes over
    ``slope_window_s`` (in °C per minute).  The first six numbers are the
    boiler status template of 5 Dec 2026, rebuilt from the pipe physics: a
    burning boiler keeps the flow well above the return (gap 4-26 °C)
    whatever the flow does while it modulates, and once the flame goes out
    the pump makes the two pipes converge within about a minute.

    ignite_rate_c_per_min: a flame lights when the flow climbs at least this
        fast over the window (ignitions climb 2.5-8 °C/min).
    off_gap_c / off_fall_c_per_min: the flame is out when the gap is under
        ``off_gap_c`` and the flow falls at least this fast (negative).
    converged_gap_c / rising_c_per_min: or when the gap is under
        ``converged_gap_c`` and the flow is not rising ``rising_c_per_min``.
    cutout_peak_c / cutout_drop_c / cutout_gap_c: the fast flame-out
        (``likely_cut_out``): the flow peaked at ``cutout_peak_c`` or more,
        a report is ``cutout_drop_c`` or more lower, the gap is under
        ``cutout_gap_c``, and the flow fell fast (``cutout_fall_c``, below).
        Caught 40 of the 42 cut-outs of 4-5 Dec,
        19-50 s after the peak; the boiler cuts out at about 69 °C (peaks
        68.3-70.9).  At 02:55:35 on 5 Dec the flow touched 68.3 °C on a
        modulation step ten minutes before the real cut-out, with a gap of
        12 °C: the gap limit is what keeps that out.  On the 0.6 °C stream a
        cut-out can be seen up to about 60 s after its peak (the evening of
        5 Dec: 20 and 60 s, the flow holding within 0.6 °C of its peak for a
        minute).  A burn is labelled a cut-out only when its flow reached
        ``cutout_peak_c``.
    cutout_fall_c / cutout_fall_s: the fast flame-out also needs the flow
        ``cutout_fall_c`` or more below the highest value it held in the
        last ``cutout_fall_s`` (2.28.6): a cut-out drops the flow at once, a
        burning boiler's sag near the cut-out temperature does not.  8 Dec
        2026 07:04:32: a sag of 0.34 °C/min over 4 min (steps 0.69 and
        0.625, the flame on, the gap 7.5 °C) was read as a cut-out; its last
        30 s held 67.875, a fall of 0.625.  The other 74 fast flame-outs
        recorded on 4-8 Dec (real cut-outs) fell 1.00 °C or more over their
        last 30 s; any window of 20-45 s with a fall of 0.7-0.9 °C reads
        every recording the same (at 50 s the sag's earlier report, 49.6 s
        before, would count).  0.8 and 30 s leave 0.175 °C over the sag and
        0.2 under the smallest real fall.  With no report inside the window
        the value held at its start is the last report, good to the 0.6 °C
        publish delta.
    underway_gap_c / underway_flow_c / underway_fall_c_per_min: at start-up
        only (no state yet), a burn already under way: gap at least
        ``underway_gap_c``, flow at least ``underway_flow_c`` and not
        falling faster than this (negative).
    call_end_overtake_c / call_end_window_s: how a burn ended.  Within
        ``call_end_window_s`` of the flame-out the return overtook the flow
        by ``call_end_overtake_c`` or more: the zone valves shut and the
        pump overran through the bypass, so the call ended.  Otherwise, for
        a flow that reached ``cutout_peak_c``, the boiler stopped itself (a
        cut-out); below it the ending is not known.
    relight_guard_s: a climb that starts at or after the first reading
        with the return above the flow by ``call_end_overtake_c`` (since the
        last burn's peak, while its ending was open: the overtake), and less
        than this long after it, is set aside as no flame: the call ended,
        the zone valves shut and the pump's overrun sloshes the loop (the
        flow climbs 2.7-3.3 °C/min with no flame and the pipes come together
        again).  2.28.3: 60 s from the overtake (until then 90 s from the
        peak).  Measured on 20-s data, the six recorded sloshes (4 Dec
        17:49:14, 5 Dec 18:20:13, 6 Dec 01:12:43, 11:20:03, 11:51:01,
        12:47:42) began 0, 0, 0, 20.3, 20.4 and 19.4 s after the overtake,
        but 49.8-70.2 s after the peak (12:47:42 109 s after the burn's
        highest reading: its valve throttled the burn down before the call
        ended); the nearest real relight after an overtaken burn began 80 s
        after it (6 Dec 11:44:03, a hot water burn; the others 416 s or
        more), so 60 s leaves 39.6 s over the sloshes and 20 s under that
        relight.  A climb that began before the overtake is no overrun.
    relight_confirm_s: a climb the guard set aside is lit after all, at its
        own start, when from this long after it began the flow is still
        ``off_gap_c`` above the return on two reports 10 s or more apart
        (``boiler.CONFIRM_SPACING_S``; a tick re-reads held values and
        never confirms, but drops it when they show the gap under the
        line).  On the 20-s stream that is 140-160 s after the start.  The
        recorded sloshes read -2.1 to +1.1 °C at that test, real burns 4.1 or
        more (the node's 74 burns of 4-6 Dec; one at 0.0, 5 Dec 04:01:50).
        The node's rule (``boiler_relight_confirm_s``, 6 Dec 2026).  0: no
        confirmation (the guard alone).
    stale_s / plausible_min_c / plausible_max_c: the pipes are not read
        when no report has come for ``stale_s`` (the heartbeat is 10
        minutes), or a value is outside the plausible range.
    decay_tau_s / decay_offset_c / decay_skip_s / decay_min_points: the
        store temperature without a cylinder sensor.  In a pause of a hot
        water call the pump keeps running and the flow decays towards the
        water around the coil, flow = Tc + A·e^(-t/τ).  A fit over all 24
        such pauses gives a shared τ of 190 s; the store is Tc +
        ``decay_offset_c`` (±2 °C).  ``decay_skip_s``: the first 40 s after
        the peak are the flame going out and the pipes mixing.  Against the
        tap: 51.7-53.5 °C at the 14:05 cut-out (tap 53.3), 57.4-58.8 °C at
        the end of a 75-minute window (tap 59.6).
    condensing_return_c: a burn with the return under this is condensing.
    """

    ignite_rate_c_per_min: float = 2.25
    slope_window_s: float = 60.0
    off_gap_c: float = 3.0
    off_fall_c_per_min: float = -1.0
    converged_gap_c: float = 1.5
    rising_c_per_min: float = 0.5
    cutout_peak_c: float = 67.5
    cutout_drop_c: float = 1.0
    cutout_gap_c: float = 8.0
    cutout_fall_c: float = 0.8
    cutout_fall_s: float = 30.0
    underway_gap_c: float = 5.0
    underway_flow_c: float = 58.0
    underway_fall_c_per_min: float = -1.5
    call_end_overtake_c: float = 1.5
    call_end_window_s: float = 120.0
    relight_guard_s: float = 60.0
    relight_confirm_s: float = 120.0
    stale_s: float = 900.0
    plausible_min_c: float = 5.0
    plausible_max_c: float = 95.0
    decay_tau_s: float = 190.0
    decay_offset_c: float = 1.5
    decay_skip_s: float = 40.0
    decay_min_points: int = 4
    condensing_return_c: float = 54.0


# The boiler flow setting every recorded number was taken at (4-8 Dec 2026),
# ``HotWaterConfig.flow_setting_c``'s default.
REFERENCE_FLOW_SETTING_C = 64.0
# The observer's thresholds that follow the setting (2.28.9; owner, 12 Dec
# 2026: "make the boiler temperature configurable"), as offsets from it, so
# that at 64 °C they are exactly the recorded values.  The boiler's overheat
# cut-out sits a fixed step over the flow it is set to (peaks 68.3-70.9 °C
# at 64, about 5 over it), so the cut-out range is the setting + 3.5 (67.5
# at 64).  A burn already under way at start-up is told from a warm, cooling
# loop by a flow near where the flame takes it, the setting less 6 (58 at
# 64).  The rest is not the setting's: the rates and gaps are how pipes
# move, the store fit is the coil's decay, and 54 °C is where flue gas
# condenses (``condensing_return_c``), whatever the boiler is set to.
CUTOUT_PEAK_OVER_SETTING_C = BoilerObserverConfig.cutout_peak_c - REFERENCE_FLOW_SETTING_C
UNDERWAY_FLOW_UNDER_SETTING_C = REFERENCE_FLOW_SETTING_C - BoilerObserverConfig.underway_flow_c


def observer_config_for(flow_setting_c: float,
                        base: BoilerObserverConfig | None = None) -> BoilerObserverConfig:
    """The observer's settings for a boiler set to ``flow_setting_c``: the
    cut-out range and the start-up's burn under way follow it (see above);
    a setting that is not a finite number keeps ``base`` as it is."""
    base = base or BoilerObserverConfig()
    if not isinstance(flow_setting_c, (int, float)) or isinstance(flow_setting_c, bool) \
            or not math.isfinite(flow_setting_c):
        return base
    return replace(base,
                   cutout_peak_c=flow_setting_c + CUTOUT_PEAK_OVER_SETTING_C,
                   underway_flow_c=flow_setting_c - UNDERWAY_FLOW_UNDER_SETTING_C)


@dataclass(frozen=True)
class GasModelConfig:
    """The gas estimate from the pipes, calibrated by meter readings.

    Gas power while lit = clamp(``kw_per_k`` × (flow − return), ``min_kw``,
    ``max_kw``) kW, integrated over each burn, with no start surcharge.
    Measured on 5 Dec 2026 against the meter: the 10:45 window 3.85 kWh
    (meter 3.9), the reheat from empty 8.1-8.4 (8.1), the 12:36 top-up
    1.7-1.8 (1.95).  Gas is m³ × ``kwh_per_m3``.

    Calibration: an interval between two meter readings counts when it is
    at least ``calib_min_interval_s`` long and the model puts at least
    ``calib_min_kwh`` in it; its ratio is measured ÷ model.  The scale
    factor is the median of the last ``calib_window`` ratios, kept between
    ``calib_min`` and ``calib_max``.  It scales the displayed gas figures,
    never the control.  ``price_p_per_kwh`` prices the saving figures.
    ``calib_min_coverage``: an interval counts only when the pipe sensors
    were read for at least this share of it (a reading span from before the
    install, or across an outage, would put the missing burns into the
    ratio).  ``max_jump_m3``: a reading more than this above the previous
    one is refused unless forced (a typing slip: the house uses 1-3 m³ a
    day).
    """

    kw_per_k: float = 0.78
    min_kw: float = 6.3
    max_kw: float = 25.6
    kwh_per_m3: float = 11.2
    calib_min_interval_s: float = 21600.0
    calib_min_kwh: float = 5.0
    calib_window: int = 10
    calib_min: float = 0.7
    calib_max: float = 1.4
    price_p_per_kwh: float = 6.84
    calib_min_coverage: float = 0.9
    max_jump_m3: float = 30.0


@dataclass(frozen=True)
class HotWaterConfig:
    """The hot water controller's numbers (hotwater_*.py).

    Anchors and runs:
    anchors: the three daily runs (local time).  early_window_s: a run may
        start up to this long before its anchor, on a room load.
        join_burn_s / join_burn_min_firing_s: in the last 15 min before an
        anchor, a room burn already firing for 2 min is joined.
        skip_window_s / min_gap_s: no run if another reheat ended in the 90
        min before the anchor, and no scheduled run within 90 min of the
        last reheat (a buffer run asks for no gap since 2.28.1: owner, 6 Dec
        2026, "Let it start again if the room ends up cycling").  flow_setting_c: the flow setting the stop
        rules read (64 °C); the observer's cut-out range and the fill gauge
        follow it too (2.28.9, ``observer_config_for``).

    Stopping (``stop_mode``: adaptive, efficient, conservative or cut_out):
    full_ignore_s / full_window_s / full_gap_c / full_rise_c_per_min: rule
        S1, already full: in the first 6 min after the flame (ignored the
        first 90 s) the flow is at the setting, rising 2 °C/min or more,
        and the gap is 7.5 °C or less (10:45 on 5 Dec, a full cylinder: gap
        5.1-6.4 with the flow climbing 3-4 °C/min; with room in the
        cylinder the gap is 14-19 from minute 2).
    efficient_margin_c / efficient_gap_c / conservative_gap_c /
    efficient_hold_s: rule S2, the efficient point: flow at the setting plus
        1.0 and gap 7.5 (6.5 conservative), both held 60 s.  Stops light
        runs 4-6 min early; on the reheat from empty (58.5 min) it would
        fire at 43.7 min.
    heavy_first_burn_s: a first burn this long or longer is a heavy-use
        run and goes on to the first cut-out (adaptive).
    run_cap_s / no_flame_s / no_flame_retries: a run lasts 75 min at most
        (the reheat from empty took 58.5 min plus about 1 to the flame);
        no flame in 10 min is retried once.

    Buffer runs (hot water switched on to absorb a room's cycling):
    buffer_judge_s: success when the flame stays on this long (room-only
        burns in cycling lasted 2.1-5.3 min, hot-water tails 2.0-3.3).
        buffer_return_check_s / buffer_return_drop_c: success early when
        the return is this much below the pre-attempt relight return
        (cycling restarts were at 59.2-60.1 °C).  buffer_no_relight_s:
        no relight in 8 min means the room's call ended.  buffer_lockout_s:
        no buffer attempt for 30 min after a failure (owner, 5 Dec 2026), or
        after a buffer run a cut-out with hot water on ended (the cylinder
        takes no more; 2.28.1), unless the cut-out followed the room's load
        going (``buffer_room_gone_s``, 2.28.6).  A buffer run is not stopped by S1 or S2: it
        lasts until no room calls, a cut-out, the call ending or the cap.
        buffer_room_end_hold_s: "no room calls" ends a buffer run only once
        no watched zone has called for this long (240 s).  A zone's heating %
        comes from the Tado cloud: the owner's instance refreshes Tado every
        3 min (an ``update_entity`` automation; Home Assistant's own interval
        is 5 min while a zone heats), and once 30 s after each command, so a
        single poll's 0 (a valve pulsing in hold) stands for up to about 180
        s; 240 s outlasts it with a minute to spare.  A room that really
        stops costs at most 4 more minutes of hot water, which the cylinder
        takes or S3 ends at a cut-out.  buffer_min_spacing_s: no buffer
        attempt within 10 min of the end of the last buffer run, whatever its
        ending (insurance against episode-rate ping-pong: a run the room's
        call ended sets no lockout).  zone_unknown_keep_s: a zone whose
        heating sensor (or circuit select) is unavailable or unknown keeps
        its last reading this long, both ways (600 s: a failed Tado refresh
        marks every zone, the hot water zone too, unavailable until the
        next one, 3-5 min).  After it, a zone with no reading counts as not
        calling for a buffer run's end and the attempts, and as one that
        may call for confirming a switch-on by a flame and for the full
        cycle's pause.
        A failed attempt costs almost nothing (the room was already making
        the boiler cycle; the attempt adds one switch-on and one stop), a
        heavy draw can empty the 177-litre cylinder within the hour, and
        one attempt per heat-up episode already prevents ping-pong: the
        lockout only stops repeats across back-to-back episodes.
        buffer_room_stop_guard_s: a room that went from
        heat to coast or stop in the last 3 min is not a trigger.
        buffer_room_gone_s: a buffer run's cut-out seen at most this long
        after the room's load went (the last watched zone stopped calling,
        or its Roomstat room went to coast or stop) with no zone calling is
        the room's valve closing on a boiler modulated for two loads, not a
        full cylinder: the run ends as the room's call ending (no reheat, no
        lockout), and an attempt still being judged is not a failure
        (2.28.6).  8 Dec 2026: the second bedroom's regulator left heat at
        04:53:09, its zone read 0 % at 04:53:39 (Roomstat's refresh 30 s
        after its command), the flow climbed 67.2 -> 68.2 °C and the cut-out
        was seen at 04:54:53: 105 s and 74 s.  The other recorded cut-outs
        with no zone calling: 5 Dec 19:42 (no hot water) 2 s and 7 Dec 07:27
        (an early run, not a buffer run) 48 s after a zone's 0; the ones a
        full cylinder made with hot water alone (6 Dec 14:24, 7 Dec 14:39)
        came 97 and 123 min after the last call.  180 s is the stop guard's
        own figure for the same physics (a cut-out within 3 min of a room's
        stop is that stop's), 75 s over the 8 Dec case from Roomstat's own
        command, and under the 240-s hold, so a cut-out late in the hold is
        still the cylinder's.  0 turns it off.
        buffer_room_gone_min_s: and at least this long after it (30 s): a
        cut-out seen sooner was under way before the load went (review of
        2.28.6, MINOR 3).  A Tado valve answers its command 6-13 s late and
        takes about 1.5 min to close, the flow must then climb to the cut-out,
        and the flame-out is seen 20-60 s after the peak.  5 Dec 2026 19:42:
        the living room's regulator went to coast at 19:42:04 and its zone
        read 0 % at 19:42:11, but the flow had peaked at 19:41:13 (69.44 °C)
        and the flame-out was seen at 19:42:13: 9 s and 2 s, a cut-out the
        valve did not cause.  8 Dec 04:54: 105 s and 74 s.  30 s leaves 21 s
        over the 5 Dec case from the regulator (28 s from its 0 %) and 44 s
        under 8 Dec from its 0 % (75 s from the regulator).

    Stop by hand (2.28.7): hand_stop_hold_s: after the owner stops a run
        (the Stop button, ``roomstat.hot_water_stop``), no run of Roomstat's
        starts by itself for this long: no early or join start, no buffer
        attempt, no arrival run.  An anchor still runs at its own time (a
        run stopped by hand books no heat, so the next anchor is what makes
        sure there is hot water), and the button and the service still start
        a run.  30 min: the owner's buffer lockout and the late-anchor window,
        the time a room's heat-up or cycling takes to pass; long enough that
        a room's cut-out seconds after the press does not start a buffer
        attempt, short enough that the next early window is not lost.

    Weekly full cycle (owner's decision): full_cycle_weekday (0 Monday,
        6 Sunday), full_cycle_anchor (index into ``anchors``: the 07:00
        run), full_cycle_interval_days, full_cycle_pause_s (a
        hot-water-only pause of 5.0 min means the store is at 59-60 °C),
        full_cycle_cap_after_cutout_s (60 min after the first cut-out
        counts as complete; the recorded windows complete 48-53 min after
        it), full_cycle_timer_s (the Tado timer of a full cycle, 120 min),
        full_cycle_limit_burn_s (2.28.9: a full cycle that reaches its
        120-min limit with the boiler burning for at least 90 min of it,
        counted from the switch-on, is complete too; see below),
        full_cycle_overdue_grace_days (overdue after the interval plus
        this, and the next run of any kind becomes the full cycle).

    Away and vacation: away_runs (all, or reduced to one run every
        away_interval_s), arrival_run, arrival_lead_s / arrival_min_age_s
        (an arrival run when someone is due within 45 min and the last
        reheat is over 4 h old), vacation_return_lead_s.

    Timed mode (pipe sensors stale): a fixed 45-min run at each anchor
        (timed_run_s) and a 100-min full cycle (timed_full_cycle_s).
    Command and safety: a switch-on that fails is retried every
        command_retry_s for command_retry_for_s, a stop every stop_retry_s
        (the Tado timer is the backstop).  A scheduled run (an anchor, its
        early and join starts, the timed anchor, the arrival and the
        vacation's return) goes on trying every command_retry_slow_s after
        that, until the next anchor less min_gap_s (never more than
        scheduled_retry_max_s), so a Tado or network outage at 07:00 does
        not cost the day's run.  A command the Tado zone does not show after
        verify_s (HW_STATE_LAG_S, 5 min: the cloud shows a new overlay 6-180
        s after it) is sent again, at most verify_max_resends times (a stop
        only while the zone has shown heat since it was sent); after that
        the run goes on and the warning says the zone never showed it.  A
        call that timed out or raised after it was sent is waited for in
        the same way, never retried on the minute pace (that pace is for a
        call that could not be sent: the zone missing or unavailable).
        switch_on_max_sends: the most switch-ons a run ever sends (the
        first, two re-sends for a zone that does not show it, the no-flame
        retry, and one more for a restart that cut a call short); then none
        more, with a warning, and the run ends by its own rules or its
        Tado timer.
        owed_max_sends: a scheduled run whose switch-ons Tado did not take
        (each call raised or timed out, and the zone was then reported
        without heat after its answer, or unavailable) is owed: it keeps
        trying, a minute apart for command_retry_for_s and then every
        command_retry_slow_s, until its deadline.  77 bounds those tries per
        anchor: the 5 of the first window plus 72 at the slow pace, which is
        the longest deadline (scheduled_retry_max_s, 6 h) and no more.  Each
        try is one timed Tado switch-on (75 min at most), and none is sent
        while the zone shows heat.
        flame_confirm_s: a flame confirms a switch-on (when no zone Roomstat
        knows of calls) only if it lit within 5 min of a send: the boiler
        answers a hot water call in about 1 min (design section 3.6), plus
        up to 3.0 min of anti-cycling wait after a burn (room-only pauses
        2.2-3.0 min, design section 3.1) and a minute for Tado to reach
        the zone.  A burn later in the wait is someone else's call (the
        hall thermostat, which Roomstat does not watch unless it is set
        as the extra zone).
        satisfied_max_age_s: a run whose switch-on the zone showed and
        that saw no flame is "satisfied" (the cylinder's own thermostat
        did not ask for heat) only if the last completed run was a
        completed weekly full cycle (the store at 59-60 °C) that ended at
        most this long ago: 9 h, one anchor interval (7 h) plus the early
        window (1 h) and a late start's margin, and never right after
        another satisfied run.  The cylinder's thermostat is set at 60-65
        °C and an ordinary run stops at about 53-55 °C, so after one the
        cylinder always asks: a run with no flame then is the boiler's
        (fifth review MINOR 3).
        watchdog_s: no step for 10 min is a stalled controller (with a run on
        it also hands the zone back); no_heat_repair_s: no reheat for 12 h;
        standing_loss_c_per_h: a store at about 54 °C loses about 8 °C a
        day unused.

    stored_kwh_upper: the heat a first burn of m minutes put in, from the
        last m minutes of the reheat from empty on 5 Dec 13:00 (upper bound,
        the gap curve; kWh against minutes).  stored_kwh_lower_factor: the
        temperature-basis lower bound is about 0.55 times these.
    """

    anchors: tuple[str, str, str] = ("07:00", "14:00", "21:00")
    early_window_s: float = 3600.0
    join_burn_s: float = 900.0
    join_burn_min_firing_s: float = 120.0
    skip_window_s: float = 5400.0
    min_gap_s: float = 5400.0
    flow_setting_c: float = 64.0
    stop_mode: str = "adaptive"
    full_ignore_s: float = 90.0
    full_window_s: float = 360.0
    full_gap_c: float = 7.5
    full_rise_c_per_min: float = 2.0
    efficient_margin_c: float = 1.0
    efficient_gap_c: float = 7.5
    conservative_gap_c: float = 6.5
    efficient_hold_s: float = 60.0
    heavy_first_burn_s: float = 1800.0
    run_cap_s: float = 4500.0
    no_flame_s: float = 600.0
    no_flame_retries: int = 1
    buffer_enabled: bool = True
    buffer_judge_s: float = 360.0
    buffer_return_check_s: float = 180.0
    buffer_return_drop_c: float = 4.0
    buffer_no_relight_s: float = 480.0
    buffer_lockout_s: float = 1800.0
    buffer_room_stop_guard_s: float = 180.0
    buffer_room_end_hold_s: float = 240.0
    buffer_room_gone_s: float = 180.0
    buffer_room_gone_min_s: float = 30.0
    buffer_min_spacing_s: float = 600.0
    hand_stop_hold_s: float = 1800.0
    zone_unknown_keep_s: float = 600.0
    full_cycle_weekday: int = 6
    full_cycle_anchor: int = 0
    full_cycle_interval_days: int = 7
    full_cycle_pause_s: float = 300.0
    full_cycle_cap_after_cutout_s: float = 3600.0
    full_cycle_timer_s: float = 7200.0
    # 2.28.9 (owner, 12 Dec 2026: "a simple - did we hit 2 hours - is
    # enough"): a full cycle that reaches ``full_cycle_timer_s`` is complete
    # when the flame burned at least this long while the run was on.  90 min
    # (three quarters of the two hours): half again the longest first burn
    # recorded from a cool cylinder (62.6 min, 7 Dec; 58.5 min from empty, 5
    # Dec 13:00), so the cylinder has had more than a reheat from empty at
    # flow temperature, and room for about five relights' anti-cycling waits
    # (2.2-6.1 min each) in the other 30 min.  It guards only against a
    # flame that dropped out (a boiler fault); 0 turns the rule off.
    full_cycle_limit_burn_s: float = 5400.0
    full_cycle_overdue_grace_days: int = 2
    away_runs: str = "all"
    away_interval_s: float = 43200.0
    arrival_run: bool = True
    arrival_lead_s: float = 2700.0
    arrival_min_age_s: float = 14400.0
    vacation_return_lead_s: float = 7200.0
    timed_run_s: float = 2700.0
    timed_full_cycle_s: float = 6000.0
    command_retry_s: float = 60.0
    command_retry_for_s: float = 300.0
    command_retry_slow_s: float = 300.0
    scheduled_retry_max_s: float = 21600.0
    verify_s: float = HW_STATE_LAG_S
    verify_max_resends: int = 2
    switch_on_max_sends: int = 5
    owed_max_sends: int = 77
    flame_confirm_s: float = 300.0
    satisfied_max_age_s: float = 32400.0
    stop_retry_s: float = 30.0
    watchdog_s: float = 600.0
    no_heat_repair_s: float = 43200.0
    standing_loss_c_per_h: float = 0.35
    stored_kwh_upper: tuple[tuple[float, float], ...] = (
        (0, 0.0), (5, 0.36), (10, 0.75), (15, 1.17), (20, 1.60),
        (25, 2.08), (30, 2.63), (40, 4.02), (58.5, 7.60),
    )
    stored_kwh_lower_factor: float = 0.55


@dataclass(frozen=True)
class BoilerStatsConfig:
    """The boiler statistics' numbers (boiler_stats.py), apart from the gas model.

    Burns: ``segment_s`` is the step a burn is cut into to be classed by
    load and by return temperature and integrated for gas (10 s: a burn is
    2-30 min); ``max_step_s``: a sample step longer than this is a gap, not
    integrated (the observer calls a silence of 15 min stale); degree days
    are max(0, ``degree_day_base_c`` - outdoor) x time, the UK base 15.5 °C.

    Overlay events (the owner's second ask, design section 5.3): a burn
    belongs to a room's event when it starts at most ``burn_lead_s`` before
    the event (the flame comes about a minute after the call, and the first
    flame is back-dated) and before the event's end; the event is overlaid
    when hot water was on for ``overlay_min_hot_water_s`` (5 min) of it;
    ``ended_by_wait_s``: a burn's ending comes 120 s after its flame-out is
    seen, at the first report or minute after that; a burn and an event wait
    this long from the flame-out for it, then call it not known.  The
    statistics run on the observer's own times (each step's ``view.ts``,
    queued in observer order), so the ending is booked at the latest at the
    flame-out + 180 s with the 60-s tick, before any later step could settle
    it; 240 s leaves 60 s over that for a tick that comes late (2.28.3;
    until then 180 s counted from the peak, and the 14:00 run's
    cut-out of 6 Dec 2026, seen 69 s after its peak, was settled as not
    known 9 s before its ending came).  ``target_reached_c`` /
    ``minutes_to_target_cap_min``: the landing is the time until the room is
    within 0.1 °C of the target, watched for at most 240 min (shown; since
    2.28.5 never judged: a baseline scaled to the event has no landing).

    The baseline (2.28.5, ``boiler_stats.Profile``): what a stand-alone
    heat-up does, as a first burn and then cycling, scaled to the event's own
    call time from the moment hot water came on.  The 5 Dec 2026 06:00 living
    room heat-up is the reference profile; a room with ``baseline_min_events``
    stand-alone heat-ups of its own that cycled (at least two cut-outs),
    among its last ``baseline_events`` whose starting deficit was within
    ``baseline_deficit_tol_c`` of this one, has its own profile.  Verdicts:
    an overlaid event is compared only when its baseline expects at least
    one cut-out (``boiler_stats.MIN_EXPECTED_CUT_OUTS``) in at least
    ``buffer_min_call_s`` of call; helped when its cut-outs are at least
    ``verdict_min_cut_outs`` (one whole cut-out) fewer than expected and at
    most ``helped_cut_out_frac`` of them, worse when at least one whole
    cut-out more, else no better.  The condensing share is shown, never
    judged.

    The estimate of what the overlay saved: each start avoided costs between
    ``kwh_per_start_low`` and ``kwh_per_start_high`` (unsettled: hypothesis
    C1).  Condensing minutes are not credited since 2.28.5 (a baseline
    scaled to a short call has no condensing share of its own: short
    heat-ups alone condense 67-100 %, the reference 20 %).

    The saving against the old schedule (2.28.5, the money analysis of 7 Dec
    2026, project doc ``claude/hot-water-control-money-verdict-2026-12-07.md``,
    A2): each scheduled run (anchor, early or join) that counts as a reheat
    stands in for one of Tado's three 75-min windows a day and saves
    ``window_saving_kwh`` (0.83: 2.5 kWh a day, the
    analysis's central estimate, over three windows), between
    ``window_saving_low_kwh`` (0.33: 1 kWh a day) and
    ``window_saving_high_kwh`` (1.33: 4 kWh a day).  The physics of the
    removed tails gives 0.2-0.6 kWh net a window (2.0-3.5 kWh of tail gas,
    less the 1.65 kWh of gas the next run must supply for the heat the tail
    stored and the 50-90 % of the pipe heat that warmed the house), plus
    19 starts a day at 0.01-0.03 kWh and 0.1-0.2 kWh a day of standing loss
    from a cooler cylinder: 1-3.5 kWh a day; the hot-water-attributable gas
    of the Tado day against 6 Dec gives 3-4.  Until 2.28.5 a run was
    credited 2.5 - 1.1 = 1.4 kWh plus 0.275 (S1) or 0.5 (S2), 4.2-4.7 kWh a
    day, which credited a whole tail's net to every run and the S1/S2 gas
    twice.  The weekly full cycle claims nothing (extra heat on purpose,
    for hygiene; the window figure is already net of a window's tail, so
    its own tail charged against it counted that cycling twice and booked
    0.83 - 3 = -2.2 kWh).  No run, day or week saving is ever negative.
    ``run_gas_tail_s``: a run's gas is counted this long after its
    stop (the valve closes within a minute or two; the flame stays lit).

    Retention (the Store): burn records ``keep_burns_days``, daily
    summaries ``keep_days``, overlay events ``keep_events``, hot water runs
    ``keep_runs_days``, the gas ledger ``keep_ledger_days`` (a reading span
    needs it for its model; 35 days covers a monthly reading), the call log
    ``keep_calls_h``.
    """

    segment_s: float = 10.0
    max_step_s: float = 900.0
    degree_day_base_c: float = 15.5
    burn_lead_s: float = 120.0
    ended_by_wait_s: float = 240.0
    overlay_min_hot_water_s: float = 300.0
    baseline_events: int = 5
    baseline_min_events: int = 3
    baseline_deficit_tol_c: float = 0.5
    target_reached_c: float = 0.1
    minutes_to_target_cap_min: float = 240.0
    helped_cut_out_frac: float = 0.5
    verdict_min_cut_outs: float = 1.0
    buffer_min_call_s: float = 120.0
    kwh_per_start_low: float = 0.0
    kwh_per_start_high: float = 0.1
    window_saving_kwh: float = 0.83
    window_saving_low_kwh: float = 0.33
    window_saving_high_kwh: float = 1.33
    run_gas_tail_s: float = 120.0
    keep_burns_days: int = 7
    keep_days: int = 400
    keep_events: int = 200
    keep_runs_days: int = 60
    keep_ledger_days: int = 35
    keep_calls_h: float = 48.0
