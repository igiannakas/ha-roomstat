# CLAUDE.md – project instructions

## Project

**Roomstat** (domain `roomstat`, repo `igiannakas/ha-roomstat`): a Home Assistant
custom integration (HACS) that runs a proxy thermostat for each Tado radiator
thermostat (TRV). The main target is Tado V3+, ideally through HA's HomeKit
Device integration (local, no API quota); Tado X works too. Control on an
external room sensor: full-power heat-ups with a predicted stop, a
feedforward + PI hold with a firm stop ahead of an overshoot, and background
auto-tune.

Roomstat started as a fork of
[kinimodb/ha-tadox-proxy](https://github.com/kinimodb/ha-tadox-proxy) (MIT).
The README describes only what Roomstat changes and points to upstream for
everything else. Keep it that way.

## Language

English everywhere: talking to the user, code, comments, commits and docs.

## Working rules

- Make changes on `main`. No feature branches and no pull requests.
- All tests and the linter must pass: `python -m pytest tests/ -q` and
  `ruff check .`
- **Then release it yourself** (owner, 13 Nov 2026: "commit all, pull via
  hacs and restart. From now on do this automatically"; until then the
  owner committed with GitHub Desktop): commit as the owner (the repo's own
  git user), push `main`, update Roomstat in HACS to that commit, restart
  Home Assistant, and check that the rooms come back loaded on the new
  version. The repo has no releases, so HACS installs from the default
  branch.
- **Agents do the work, the main session reviews it** (owner, 15 Nov 2026:
  "Always spin up agents with appropriate intelligence to do the work then
  you review the outputs and ask appropriate agents to deploy and restart
  HA."): the analysis, simulation, implementation and deployment are
  delegated to agents on a model suited to each task; the main session
  reviews their output before anything is released; the release steps
  above (commit as the owner, push, the HACS update, the Home Assistant
  restart, the checks) are then carried out by an agent too.
- Commit titles: `feat: …`, `fix: …`, `docs: …` or `refactor: …`, with `!`
  for breaking changes (`feat!: …`).

## Architecture

```
HA-free (testable directly):        HA bridge:
parameters.py → regulation.py       climate.py (entity, mixin composition)
parameters.py → autotune.py         ├─ climate_regulation.py (RegulationMixin)
climate_controllers.py              ├─ climate_presets.py (PresetMixin)
regulation.py → activity.py         ├─ climate_schedule.py (ScheduleMixin)
parameters.py → preheat.py          ├─ climate_summer.py (SummerMixin)
parameters.py → lookahead.py        ├─ climate_activity.py (ActivityMixin)
                                    ├─ climate_preheat.py (PreheatMixin)
                                    ├─ climate_lookahead.py (LookaheadMixin)
                                    └─ __init__.py (coordinator), config_flow.py

Hot water entry (2.28.0), HA-free:  HA bridge:
parameters.py → boiler.py           hotwater_entity.py (HotWaterManager)
boiler.py → hotwater_judge.py       ├─ water_heater.py, hotwater_sensors.py
hotwater_schedule.py                ├─ hotwater_controls.py, hotwater_services.py
→ hotwater_controller.py            ├─ hotwater_flow.py, hotwater_options.py
boiler.py → boiler_stats.py         └─ hotwater_base.py, repairs.py, diagnostics.py
```

Build new logic in the HA-free modules first (`parameters.py`,
`regulation.py`, `autotune.py`, `climate_controllers.py`, `activity.py`,
`preheat.py`, `lookahead.py`, `boiler.py`, `hotwater_schedule.py`,
`hotwater_judge.py`, `hotwater_controller.py`, `boiler_stats.py`), then wire
it into the HA modules.

### Key files

- `parameters.py`: all defaults (RegulationConfig, PresetConfig,
  CorrectionTuning, BehaviourConfig, AutotuneConfig, LookaheadConfig).
- `regulation.py`: the controller (modes heat / coast / hold / stop);
  `outlook()` holds the predictions a mode is decided on, which the
  activity log explains with; `lookahead_correction_c` (the valve
  look-ahead's lowering of a hold command; it stays in this module so
  regulation.py imports nothing but parameters.py, which the tests that load
  it on its own rely on).
- `lookahead.py`: the valve look-ahead's learner (`LookaheadLearner`, see
  "Valve look-ahead" below), HA-free.
- `autotune.py`: background tuning of Kp, Ki and the braking time Td. Each
  judged episode leaves a verdict (`last_verdict`, `last_verdict_until`,
  `verdicts`): what it changed, or why it changed nothing (a vote short, on
  trial, rate limit, at the targets).
- `activity.py`: the activity log (`ActivityLog`), the decision line per
  cycle (`describe_cycle`, `decision_key`) and `RoomLogAdapter` (see
  "Activity log" below).
- `climate_controllers.py`: window, presence, summer and schedule state
  machines (`window_recovery_wait`: the close delay runs on until the room
  has stopped re-warming by itself), restart persistence helpers,
  `choose_trv` (configured TRV or its fallback), `trv_on_schedule`,
  `to_valve_step` (a command on the valve's own setpoint step), the
  last command's bookkeeping (`pending_command`, `resend_grace_s`,
  `trv_holds_command`, `CommandRecord`), the
  fail-cold helpers (timer overlays, watchdog test, `OutOfBandMonitor`),
  the valve's own report time (`tado_report_ts`), the planner of the
  refresh after a command (`RefreshPlanner`), the config entry option
  migration, and the options form's checks
  (`options_form_errors`, `options_form_values`: shown again after an
  error with what was entered).
- `climate.py`: the ClimateEntity (properties, lifecycle, options). It serves
  HA's native temperature API (2.23.0: `_attr_native_temperature_unit`,
  `native_current_temperature`, `native_target_temperature`; the old names
  are deprecated in HA 2026.11 and stop working in 2027.11, so Roomstat
  needs HA 2026.11, `hacs.json`). Don't bring the old names back: the
  harness's ClimateEntity refuses them (`tests/test_climate_native.py`).
  **`hvac_action` is heating only while the valve is really open** (2.28.8,
  `climate_controllers.hvac_action_from`; owner, 12 Dec 2026): Roomstat
  switched off → off; else the zone's heating power (the coordinator's
  `heating_power`, the reading the out-of-band monitor and the lost-off
  check use; None with no sensor set or an unusable value) above 0 % →
  heating, 0 → idle; else the TRV in use's own `hvac_action`
  (`TrvReading.heating`); only with neither, the old rule (setpoint over
  the valve's reading by more than 0.05). Above 0, not the lost-off
  check's 20 %: "the zone calls for heat" as the hot water side reads it
  (`HotWaterManager._zone_reads`, `power > 0`) and as the card already
  decides its heating badge (`heatPct > 0`, falling back to `hvac_action`).
  Summer mode has no branch of its own (the valve's state decides, as
  before). Evidence: 12 Dec 2026 03:14, living room and second bedroom both
  on target in hold, each valve pushed 0.3–0.5 over its reading ("TRV 16.5
  heating | Tado 17.0"), both zones at 0 %, the Tado zones' own
  `hvac_action` idle, the boiler idle, and the dashboard's header (rooms
  whose thermostat reports heating) read "Heating · Living Room, Second
  Bedroom": a Tado valve stays shut on a small push (see "The Tado needs
  strong signals"). Display only: nothing in Roomstat reads its own
  thermostat's `hvac_action` (the regulation, auto-tune, preheat, the
  out-of-band monitor and the hot water manager read the TRV and the
  heating sensor directly). The heating % is polled (up to a poll late
  after a command; see "Refresh after a command"). Tested in
  `tests/test_hvac_action.py`.
- `climate_regulation.py`: regulation cycle, rate limiting, TRV commands
  (`COMMAND_PACER`, `COMMAND_REFRESHER`), feeding the auto-tuner. At debug it logs one line per cycle with the
  whole decision (mode, setpoint, room and slope, the valve's reading and
  state, the command relative to that reading, P, I, send reason). The
  coordinator's own refresh chatter is on
  `custom_components.roomstat.coordinator`: set the package to debug and
  that logger to info (the owner does it with a `logger.set_level`
  automation on HA start).
- `climate_presets.py`: presets, boost timer, window and presence actions
  (the window close action polls the recovery, see "Windows" below; a
  change by hand while nobody is home, see "Presence" below). Its log lines,
  and the schedule's, name the room.
- `climate_schedule.py`: follows an `input_select` schedule helper, with
  manual overrides that expire. **A Boost's override ends with the Boost**
  (2.27.4, `_schedule_override_with_boost`, `ScheduleController.start_override(until=…)`):
  a Boost picked by hand starts its override in `_route_preset`, with the
  Boost's own end (`_boost_end_ts`), whatever `schedule_override_min` is (0
  included); `_schedule_note_manual_preset` leaves Boost alone. Both timers
  fire at that end and whichever comes first ends both, as the Boost's end
  (`_async_schedule_override_expired` hands a running Boost to
  `_async_boost_expired`, which clears the override in every branch). Pressed
  again, both restart (`Boost restarted for 15 min (9 min were left)`). At
  startup (`_startup_boost_override`) a resumed Boost's override takes its
  end (a 2.27.3 save ran to its own length: `Startup: the schedule override
  now ends with the Boost`), and one over while HA was down takes its
  override with it, so the schedule follows, as its own end would. A window
  or away mode that ends a Boost leaves its override to the Boost's planned
  end. Owner, 20 Nov 2026 ("This call out is wrong" … "Look at the
  inconsistency"), living room, Boost 15 min, override 30: the dialog said
  "then goes back to its schedule" (true), the card read "Override · Boost ·
  27 min" from the override's `until`, which the Boost's end cleared 15 min
  early; a Boost longer than the override was cut back to the schedule at
  the override's end. The same day's "Startup: boost resumed, 10 min
  remaining" then "Schedule override started (30.0 min)" and "Boost started
  for 15 min" was a second `set_preset_mode` (the only path that writes
  both), not a restart restarting it; a reload keeps both ends
  (`tests/test_boost_override.py`). **The schedule moving on still ends a
  running Boost** (its override is not sticky; owner, 22 Nov 2026: "Don't
  fix 3 but make sure the card shows how long till it finishes"), and since
  2.27.5 says so: `_route_preset(trigger="schedule")` logs `Boost ended by
  the schedule (10 min were left)` between `Schedule switching to eco` and
  `Preset Boost → Night`; the state written with the preset clears
  `boost_until`, so the card reads `Schedule · Night` at once. Roomstat
  cannot know when the schedule will next change (the helper's changes are
  events; nothing it reads holds the next one), so the card counts down
  the Boost's own end and the confirmation says `or until the schedule
  next changes` (card 1.5.6). 20 Nov 2026, second bedroom: a Boost
  restarted at 19:39:52 for 30 min, ended by the 20:00:00 change with 10
  min left; the log read only the schedule and preset lines. Not logged for
  a Boost's own end, a preset by hand, or a window that ended it first.
- `climate_summer.py`: summer lock (valve off, service calls refused, TRV held).
- `preheat.py`: preheat on the way home, HA-free (see "Preheat on the way
  home" below): `PreheatController` (the decision per evaluation, the
  heading-home latch, persistence), `RecoveryLearner` (the 30-minute
  recovery), `describe` (the log line for a change of decision),
  `target_in_use` (the setpoint a decision gives the room in mode on),
  `TIMING_OPTIONS` / `config_from_options` (the settings), and the Home
  ETA parsers. `PreheatConfig` / `RecoveryConfig` are in `parameters.py`.
- `climate_preheat.py`: preheat on the entity (`PreheatMixin`): the inputs
  (`_preheat_inputs`, `_preheat_scheduled_c`), the evaluation at the start
  of every cycle and on a Home ETA change, the target in use in mode on
  (`_preheat_target_c`, read by `_effective_setpoint`) and the retarget
  between cycles (`_preheat_refresh`), the learner's
  feed, persistence (`preheat`), the attributes and sensors' values.
- `climate_lookahead.py`: the valve look-ahead on the entity
  (`LookaheadMixin`): the valve reading's slope and the look-ahead for the
  regulator (`_lookahead_inputs`), releases and their answers
  (`_lookahead_after_send`, `_lookahead_observe`), persistence
  (`lookahead`, with the TRV it was learned on), the sensor's values.
- `climate_activity.py`: the room's activity log on the entity: a decision
  line at every cycle exit, events from `self._log(_LOGGER)`, auto-tune
  verdicts, the sensor's state and attributes, persistence (`activity`).
- `number.py`: preset temperatures (tenths, step 0.1 since 2.21.0, as the
  thermostat). `sensor.py`: boost remaining, schedule
  override remaining, auto-tune sensors, and the regulation trace (command to
  the valve, room error as measurement sensors — long-term statistics outlive
  the recorder's purge, 7 days on the owner's 3-GB MariaDB — and the mode as
  an enum), the activity log (`RoomstatActivitySensor`), preheat's
  decision (`preheat`, an enum), preheat's 30-minute recovery
  (`preheat_recovery`) and the valve look-ahead in use (`valve_lookahead`,
  only while its option is on), and the comfort state (`comfort`,
  `RoomstatComfortSensor`, 2.28.1; `comfort.py` the rule, HA-free,
  `climate_comfort.py` the entity's side, see "Comfort state") with its
  day (`too_cold_today`, `too_warm_today`, `warming_up_today`,
  `top_ups_today`, `RoomstatComfortDaySensor`, 2.28.2; `comfort_day.py`,
  HA-free).
  `button.py`: resume schedule, reset auto-tune.
  `binary_sensor.py`: sensor degraded, out of band.
- `config_flow.py`: setup and the options flow (sections). The Ki field
  steps by `"any"` (2.25.1; owner, 13 Nov 2026: it "cannot accept
  multi-decimal values": with step 0.001, the finest Home Assistant allows
  as a number, the frontend refused 0.00036).
- `repairs.py`: repairs for entity settings whose entity was deleted, renamed
  or disabled, with a fix flow to pick a replacement.
- `card.py` + `www/roomstat-card.js`: the dashboard card
  (`custom:roomstat-card`). Served by `async_setup` and added as a dashboard
  resource (a frontend module when resources are in YAML). It registers only
  after `home-assistant` is defined (scoped registry), and reads
  `boost_duration_min` and `source_entity_id` from the climate attributes,
  and (card 1.5.5) `boost_until` (the running Boost's end; status `Override ·
  Boost · 13 min`, `Boost · 8 min` without a schedule, the earlier of it and
  `presence_override_until` while nobody is home, `<1 min` once due) and
  `boost_returns_to` / `boost_returns_to_c` (`_boost_returns_to`: `schedule`,
  the preset or temperature it ends on, None while a window or away mode
  holds the room) for the confirmation (`boostConfirmText`: `then goes back
  to Night.`; running, `Boost is running, 9 min left. Restarts it for 15
  minutes, …`; with a schedule, card 1.5.6, `for 15 minutes, or until the
  schedule next changes, then goes back to its schedule.`, as the schedule's
  next change ends it at a time Roomstat does not know). Until 1.5.4 it said
  `then switches to Day.` without a schedule, where the Boost goes back to
  the preset before it. While the home delay runs (card 1.5.7,
  `arrivingStatus`, ahead of away mode and preheat, after a window, Off and
  summer) it reads `presence_arriving`, `presence_home_at`,
  `presence_returns_to` and `presence_returns_to_c`
  (`PRESENCE_ARRIVING_ATTRIBUTES`, unrecorded; see "Presence"). With
  `hot_water_entity` set, the hot water line (card 1.6.0, `hotWaterStatus`)
  and, since card 1.7.0 (2.28.7), a **Stop** pill at its end
  (`hotWaterCanStop`, `stopHotWater`; the row is `.hwrow`, the pill
  `.hwstop`), shown only while the water heater's `run_can_stop` is a real
  `true` and its state `auto`; it calls `roomstat.hot_water_stop` with no
  confirmation (Boost is the card's only confirmed action), a refusal shown
  as a notification (see "Stop by hand" under "Hot water"). **Layout (2.28.7
  review, MAJOR-1):** the row wraps (`flex-wrap`), the line (`.hotwater`,
  `max-width: 100%`, `flex: 0 1 auto`) laid out at its whole text width, so
  where the text and the pill do not both fit the pill goes to a line of its
  own under it, right-aligned, and the text keeps the width it has without
  the pill; where both fit it stays on the line. The line is two parts,
  `.hwtext` (cut with an ellipsis) and `.hwproblem` (" · problem", never
  shrinks; `hotWaterLine` gives `{text, problem}`, `hotWaterStatus` the
  joined string), so a narrow card cuts the text, never "· problem"; the
  whole line is the row's `title`. The pill is 22 px, 3 px of it above the
  line box and none below (the header's bottom padding stays between it
  and the mode buttons): +3 px of height beside the text, +23 px on its
  own line, only while Stop is shown. Measured in Chromium (tests'
  `card_render.js`; before → after, the text's width with the pill / the
  header's growth): the owner's phone at 2 cards a row (line 119 px) 49 →
  119 px / +14 → +23 px; at 1 card a row 228 → 156 of 156 (all of it) /
  +14 → +3; a 4-column desktop, "Full cycle · switching on" 164 of 196 →
  196 / +14 → +23, "Heating · 12 min" all of it / +14 → +3. Until the review
  the pill shared the line and took its width: "Hot wa…" on the phone for
  the whole run, and "· problem" cut off on the phone and the desktop. The
  pill keeps only `pointerdown` and its keys from the header (no long-press
  or Enter from it); its `pointerup` and `contextmenu` reach the header, so
  a hold begun beside the pill and released on it is cancelled and a
  right-click on it gets no browser menu, as on the rest of the header. A
  press is one call: a stop that went through keeps the pill busy until
  the state hides it (at most 5 s), so a double tap never shows a refusal. The resource
  URL carries a hash of the file (`card.py`), so any change to the card
  reaches browsers after the update; `CARD_VERSION` is only the console
  banner, bumped with each change.
- `boiler.py`, `hotwater_*.py`, `boiler_stats.py`, `water_heater.py`: the
  hot water entry and the boiler statistics (2.28.0), see "Hot water and
  boiler statistics" below. `config_flow.py` offers Room or Hot water at
  setup; a room entry has no `kind`.
- `const.py`: DOMAIN, option keys, custom preset names, `safe_float()`.
- `strings.json` + `translations/en.json`: UI texts, English only (owner,
  1 Nov 2026: no other languages, to save tokens; German was removed in
  2.17.0). Keep `strings.json` and `en.json` identical. No `<word>` in a
  string: the frontend reads it as a markup tag and shows
  "Translation error: UNCLOSED_TAG" (`tests/test_translations.py`).
- `manifest.json`: version and metadata.

## Regulation concepts

Read this before changing `regulation.py` or `parameters.py`.

- **The Tado needs strong signals.** Recorder data (Oct 2026, V3+ over
  HomeKit, heating % from the cloud): the valve is fully open only when its
  setpoint is ≥ ~5 °C above its own reading; at +1..+3 °C it throttles and
  pulses (30–40 % average in the living room), because its controller
  anticipates on its own reading, which climbs fast next to the radiator.
  It stays shut only at ≤ ~−2 °C; just below its reading it re-opens as the
  radiator cools.
- **Feedforward** compensates the TRV's placement bias (radiator vs room)
  in hold: `command = setpoint + (trv_reading − room) + Kp·error + I`.
- **Loop gain is (1 + Kp).** The feedforward cancels the TRV's own reading, so
  the Tado controller acts on `(1 + Kp)·error + I`. Kp = 0 does not mean "no
  proportional action".
- **Modes** (one controller since 2.2; config names in `RegulationConfig`):
  - `heat` (maximum): a deficit ≥ `heatup_enter_c` (0.8 °C since 2.8.2,
    owner's choice on trial; 1.0 before: a 0.8–0.9 deficit then ran as a
    hold at +4 above the valve's reading — full power, but ended by the
    stop rule instead of the Td exit and coast, and a mid-range command is
    no strong signal: the second bedroom's valve stayed idle 21 min on it,
    19 Oct 2026, while 25 °C commands are answered in 1–3 min; simulated
    0.7 vs 1.0 at 0.6–0.9 deficits: peaks lower everywhere, commands
    −5…−12 %, 14–26 min slower in the slow rooms). Ends when the
    coast is predicted to land within `heatup_exit_c` (0.1 °C): error −
    Td × rise ≤ 0.1, Td = the braking time (default 10 min, 0 = no lead).
  - `coast` (minimum): after a heat-up (or a full push), while the room is
    below the target and still rising. One that reaches the target (error ≤
    0) becomes a stop; one that stalls short hands over to hold.
  - `hold`: the feedforward + PI command. Kp is the gain near the target:
    high (default 4) because a Tado answers small pushes late and partly.
    The integral only moves in hold. **A full push ends like a heat-up**
    (2.10.4, `hold_push_c` 2.5, `RegulationState.full_push`): once the
    hold's push over the valve's reading ((1 + Kp) × error + I) reaches
    2.5 °C, the valve is at or near full output and fills the radiator as
    a heat-up does, so until the room leaves the hold it coasts on the
    heat-up's exit (error − Td × rise ≤ 0.1, rising only) instead of
    waiting for the stop rule's 0.1 over. A hold entered afresh starts
    gentle, also after a reload (the flag is not kept: a push still at
    2.5 °C sets it again; the integral is kept since 2.25.3, see "The
    integral across a restart"). 26 Oct 2026, second bedroom:
    0.76 below at 06:00 (just under `heatup_enter_c`), +3.1 over the valve,
    which ran at 100 %; the stop rule shut it at 06:31, the heat-up exit
    says 06:28 (Td 25 min, replayed in `tests/test_control.py`), and the
    room rose on the radiator's heat for 24 min after. 2.5 is the owner's
    choice (3.0 proposed). Simulated (four rooms, 5–12 °C, deficits
    0.4–1.2, two seeds): morning peaks +0.19…+0.22 → +0.10…+0.14 in the
    generic living room at 0.6–0.7 deficits (Td 15–18 min learned), up to
    0.06 lower in the generic slow room, the fitted living room within
    ±0.01, the fitted second bedroom +0.01…+0.03 (its coast stalls just
    short and is topped up), hold RMS within ±0.01 (+0.02 once), commands
    −9…+13 %, heat-ups unchanged. 3.0 helped the generic living room less
    (+0.15 at 12 °C / 0.6); every rising hold (no threshold) is the
    dropped "stop at the target" (more than twice the commands in the
    fitted second bedroom).
  - `stop` (minimum): a firm stop ahead of an overshoot, once error −
    max(`stop_lead_s` (10 min), Td) × rise ≤ −`stop_over_c` (0.1 °C): the
    radiator's coast is the same however the heat got there (11 Oct: a
    0.6 °C step handled by hold got a 10-min look-ahead while the coast was
    19 min, +0.5 °C peak). Released only once the room is predicted to
    need heat: error + `release_lead_s` (10 min since 2.21.0, see below) × fall ≥
    `release_below_c` (0.1 °C below the target; 0.05 in 2.7.0, 0.1 since
    2.7.1 by the owner's choice: some time a little under rather than
    always a little over. Simulated: hold RMS +0.01, overshoot and
    commands unchanged, time > 0.05 under 4 → 8 % in the fitted living
    room; 0.15 doubles the RMS in the generic rooms). A falling room is
    released 20 min ahead, so the radiator is warm again in time; a flat
    one at or just above the target stays shut. **Never release above the
    target** (until 2.7 it released 0.02 above): a hold entered there
    commands 0.2–0.5 below the valve's reading, where a Tado trickles on
    its own (17 Oct 2026, three rooms, trace sensors: 16 % for 10 min,
    valve reading +2.8 °C, room +0.2…+0.4 for the next 1–2 h with the valve
    shut again). The same trickle followed every HA restart, when a shut
    valve resumed as coast and fell through to hold — hence coast → stop
    above. In the simulator the two changes are neutral (fitted rooms
    0.030 → 0.025 °C RMS, generic living room +0.01, commands unchanged);
    the simulator does not reproduce the trickle, so the live traces are
    the evidence.
    **Both lines are options per room** (2.20.0, `hold_stop_over_c` /
    `hold_release_below_c`, Controller section, 0.1–0.5 in 0.05 steps
    (2.20.0, and again since 2.25.0: owner, 13 Nov 2026, "I think we need
    to tighten the allowable over/under runs. -0.15 to +0.15"; in tenths
    2.21.0–2.24.2 after the owner's 3 Nov "these numbers must be at 0.1C
    granularity", so values saved then are steps too),
    `hold_band_option`: read to the nearest 0.05, halves up, out of range
    keeps 0.1; owner, 3 Nov 2026: "The -0.1 / +0.1 target is currently hard
    coded. Can you make this a parameter?"). The minimum 0.1 keeps the two
    rules above: no stop at the target itself, no flat release at or above
    it. Estimated on the living room's 35 top-ups of 5–12 Nov 2026 (the
    release 0.05 higher, each top-up's swing unchanged; the stop line's own
    0.05 not counted), −0.2/+0.1 → −0.15/+0.15: cold-night top-ups' troughs
    −0.20 → −0.15 (median) and landings +0.06 → +0.11; the short ones of
    mild nights peak +0.24 → +0.29, over +0.25 8 → 12 of 20 (their swing,
    0.41, is wider than either band). The activity line names a line
    between tenths with two decimals (`_line_c`: "heats again at 19.85"). The
    auto-tuner is told the band (`AutotuneConfig.hold_band_over_c` /
    `hold_band_under_c`, `Autotuner.set_hold_band`; see "Auto-tune").
    Simulated (`plant_sim`,
    eight days, daily schedule, Kp 2.5, auto-tune on, 8 and 2 °C outside),
    ±0.1 → ±0.2: stop/release cycles 5.8 → 4.0 a day in the generic living
    room (0–4.5 → 0–0.5 in the fitted rooms, which then mostly hold), daytime
    RMS 0.075 → 0.13 generic living, 0.028 → 0.043 fitted living, 0.041 →
    0.087 fitted second bedroom at 8 °C; commands not reliably fewer
    (fitted second bedroom at 8 °C 25 → 36 a day: the hold runs where it
    stopped before). With the stock tuner thresholds the generic living
    room's Ki went 0.0003 → 0.00005 (a rollback, then cuts); following the
    band it stayed at 0.00035. A higher stop line also keeps the hold
    running over the target, commanding under the valve's reading, where a
    Tado trickles (the help text says so).
    **The release look-ahead is 10 min and an option** (2.21.0,
    `hold_release_lead_min`, Controller section, 0–30 min, 0 = only at the
    line, `release_lead_option`; owner, 3 Nov 2026). It was 20 min from
    11 Oct 2026, set then for a radiator lag of 30–35 min and never
    measured. Measured on 43 clean releases 25 Oct – 3 Nov 2026 (stop →
    hold, the room falling, no window, target step or new stop before its
    trough; scratch `release_lead/`): the 20-min forecast, not the line,
    released 42 of them, 16 while the room was still above the target (15 of
    25 in the living room), where the hold asks for less than the valve's
    reading; the valve answered a median 1.4 min after, and the room
    bottomed out a median 4.5 min after (IQR 3–9.5; the second bedroom 5–52
    min, its pushes only +0.1–0.3) and only 0.04 lower, 0.07 under the
    target: the band's lower half went mostly unused, and the peaks after
    were +0.20 median (+0.26 after a release above the target, +0.17 at or
    under it). Straight-line replay of the same releases at a 0.2 line: 20
    → 10 min, releases above the target 9 → 2 of 43, troughs 0.12 → 0.18
    under (5 min: 0 and 0.20). 10, not the 4.5 measured: part of that quick
    turn is the room's fall slowing by itself after a stop, and 10 is the
    stop's own minimum look-ahead. Not the braking time, which is a full
    radiator's coast after a heat-up (10–30 min here, the second bedroom's
    30); a release opens the valve partly on a radiator still warm. Not
    learned per room yet: the troughs are noisy (the second bedroom's
    spread) and biased short. A side effect: rooms spend longer shut, so
    the auto-tuner's hold windows reach its 20 % heating bar less often;
    `test_coarse_sensor_still_calms_oscillation` (a simulator room whose
    valve heats long after a stop, 23 → 17 % in hold) is calmed on 20 min
    and left alone on 10, its swing no worse than untuned. The regulation
    trace test (`tests/test_regulation_trace.py`, a run recorded on
    2.14.1) runs on 2.14.1's 20 min.
    **A stop under the release line is a coast** (2.23.2, `_next_mode`):
    a stop forecast while the room is still `release_below_c` or more
    under the target (a long braking time on a rising room) would be
    released at the next cycle, the release seeing only the error while
    the room rises, and taken again a cycle later. So the room coasts
    instead, as after a heat-up: shut while it rises short, a stop once
    it reaches the target, the hold if it stalls short. 8–9 Nov 2026,
    second bedroom, braking 39.7 min (see "Auto-tune": a coast that was
    not the radiator's): the stop looked 40 min ahead from 0.4 under, and
    the valve went off, on, off, on between 23:59 and 00:04. The
    activity line reads `Coasting ahead of an overshoot: valve shut 0.4
    below, rising 0.8 °C/h would pass 20.9 within 40 min; heats again if
    it stalls short`. In `tests/test_control.py`'s 26 Oct replay the
    06:31 stop (0.2 under, Td 25 min) is now a coast, the same off.
    Simulated with the braking time fixed at 25 and 40 min (`plant_sim`,
    four rooms, mild and cold, three seeds, 20 days, people on half the
    heat-ups, auto-tune off; scratch `coast2232/`): stops a day fewer
    (fitted second bedroom at 40 min 8.1 → 4.7 mild, 8.3 → 6.2 cold),
    stops taken again within 10 min of a release 1.28 → 0.46 / 0.90 →
    0.41 a day there, commands equal or fewer (−0.1…−1.4 a day), valve
    time and peaks equal (±0.01, the fitted second bedroom −0.03 at
    40 min). The price is shorter landings where the braking time is too
    long: in the fitted second bedroom at 40 min heat-ups under −0.05
    33 → 41 % mild, 47 → 56 % cold, the target reached 7–8 min later
    (at 25 min 9 → 15 % mild, cold equal); elsewhere ±2 points. That is
    the side the owner wants a wrong braking time to err on (see
    "Auto-tune", `_td_step`).

  A fifth mode, `dose` (dosed top-ups, 2.15.0–2.23.2), was removed in
  2.24.0 (see "Removed" below).

  Everything but hold is a strong command: it skips the rate limit once
  (not on retries). A reload resumes from what the TRV holds
  (`resume_mode`: maximum → heat, minimum → coast, which the next cycle
  turns into stop or hold; unknown → stop, since 2.8.1). After a restart
  the TRV entity may not have loaded when the room is added
  (`_resume_pending`): the mode is then decided again from the valve on
  the first cycle that sees it, before anything is sent. 18 Oct 2026,
  right after the 2.8.0 restart: the study's valve held 5 but its entity
  had no state yet, the resume defaulted to hold, and the first cycle
  (0.07 above the target) commanded 0.3 below the valve's reading — the
  grey zone again. A heat-up, or any maximum the TRV holds, is ended
  (coast) when the room sensor is lost — also one found on the valve after
  a restart with the sensor dead.
  Why this shape (simulated in the fitted rooms below, valve modulating or
  pulsing): only 25/5 (2.1's first version) has nothing between full and
  shut, so near the target it is a relay (0.06–0.12 °C RMS); the
  high-gain hold with the firm stop roughly halves that. The old PI (Kp
  0.8 with a derivative brake and gain scheduling, removed in 2.2) held 0.19–0.27 °C. Only a high-gain PI,
  without full-power heat-ups, overshoots +0.6 °C in rooms with quicker
  radiators. Without the firm stop the valve keeps heating just below its
  reading (+0.3 °C peaks). Tried and dropped: heating at target + 1.5 °C
  instead of 25 (slower, not tighter), stopping at the target itself (2–3×
  the commands), cancelling the Tado's own anticipation (+40–50 % commands
  for ~5 %), Kp above 4 (commands rise fast for little gain), a derivative
  term in hold (the firm stop anticipates), a shorter slope window for the
  stop and the heat-up end (Theil–Sen 15 → 10 or 8 min, 16 Oct 2026, after
  a real stop came 7 min after the rise was visible): no change in heat-up
  overshoot or cold-start peaks in any of the four rooms, +15–30 % commands
  in the fitted living room (a noisier slope toggles hold ↔ stop), Kp below
  4 (16 Oct 2026, owner's settings, auto-tune on: Kp 0.8 doubles the hold
  RMS in the fitted rooms, 0.03 → 0.06, worst 0.08 → 0.16; Kp 2 costs
  +0.01 RMS for 10–25 % fewer commands; the heat-up overshoot is the same
  at every Kp, and a cold radiator takes full power on any push).
- **Predictions are one-sided.** The heat-up end and the stop use the rise
  rate only while the room rises (slope deadband 0.1 °C/h); only the
  release looks at a fall, and it only hands back to hold. A falling reading
  (window, glitch) must never add heat. No slope (sensor degraded): no
  prediction. **Never make them two-sided.** A reading that fell
  `fast_fall_c` (0.5 °C) since the previous cycle is a draught or a glitch:
  that cycle keeps the previous reading (`RegulationState.last_room_c`,
  `RegulationResult.room_held`, marked in the debug line), so neither a
  heat-up nor a hold push starts on it; a fall that goes on is accepted one
  cycle later, a one-sample glitch never (2.8.3; 19 Oct 2026: 19.94 → 18.92
  in one minute as a window opened, 25 °C sent 16 s before the window
  action's 5 °C).
- **Stock values come from real rooms.** `tests/plant_sim.py`
  `LIVING_ROOM_FIT` / `SECOND_BEDROOM_FIT` were fitted to the morning of
  11 Oct 2026 by replaying the real valve setpoints and fitting room,
  radiator, TRV and Tado-controller parameters to the room sensor, TRV
  reading and cloud heating % (RMS 0.14 / 0.08 °C). Findings: a strongly
  non-linear valve (30 % open ≈ 50–65 % flow), warm radiator air reaching
  the room sensor (+0.5 / +1.3 °C at full output), radiator lag 30–35 min,
  and the Tado anticipating on its own reading (up to 13 min). In those
  rooms and two generic ones, at 5 and 11 °C outdoors, with the valve
  modulating or pulsing (opening fully for part of a 20-min cycle) and
  auto-tune on, the stock values hold 0.04–0.08 °C RMS on average,
  heat-up overshoot ≤ ~0.2 °C, 45–100 commands a day at 180 s / 0.3 °C.
  Sunny days overshoot with every variant (nothing can cool). Re-check
  against these presets when changing them (`tests/test_control.py`).
- **Integral deadband (0.3 °C):** the integral only accumulates near the
  target, and decays outside it, so a heat-up never winds it up. **Ki
  default 0.001** (2.8.0; 0.003 before): with the stop released only 0.1 °C
  under the target the integral winds up while the room waits there (17 Oct
  2026: +0.2 in 9 min at 0.003) and the hold then pushes above it; 0.001
  was the owner's choice on 17 Oct for all four rooms (simulated sweep: a
  hold RMS within 0.01 of 0.003, fewer commands), and the auto-tuner's
  SIMC Ki raises it where a room's dead time asks for more. Draining or
  resetting the integral in stop was rejected (it hurts cold, high-loss
  rooms with the tuner on).
- **Anti-windup:** no integration outside hold or while the command is
  saturated, plus the deadband decay above. The integral is clamped to
  ±2 °C.
- **The integral is kept at a frost-level target** (2.27.0,
  `regulation.frost_level`, `frost_hold_step`;
  `RegulationConfig.integral_hold_frost_margin_c` 2.0,
  `integral_hold_frost_max_s` 10800 = 3 h, 0 = off; not an option per
  room, no migration): while the setpoint is at most `min_target_c` + 2.0,
  7.0 °C (Frost protection picked by hand, an open window's frost
  protection, Roomstat switched off), the integral is neither decayed nor grown, for
  at most 3 h of frost-level time without a break
  (`RegulationState.integral_held_s`, summed from each cycle's
  `time_delta_s`: 0 on a first cycle, at most two cycles after a pause;
  back to 0 on any cycle whose target is not at the frost level). Then it
  decays as before: an Off that lasts all day carries no stale integral.
  `RegulationResult.integral_kept` says when it held. Why: the decay runs
  every cycle the room is 0.3 or more from the target, in any mode, so at
  an error of about −16 the integral, the room's slow balance, was gone
  within the hour and the next hold ran short. 14 Nov 2026, living room
  (Kp 2.0, Ki 0.00036): Frost protection by hand 22:20–23:00 took it
  +0.42 → +0.05 (0.42 × 0.95⁴⁰), the room was 0.27 under at 23:00 with the
  valve at 59 %, and it took the night to rebuild to +0.64. Simulated (a
  replay of that day and synthetic days with windows and Frost presses;
  project docs `claude/roomstat-integral-hold-simulation-2026-11-15.md`
  and `claude/heating-review-2026-11-15.md`, variant "Gf"): 15–25 % fewer
  degree-minutes under the target after such an event, for 3–6 % more
  valve-open time and night peaks up to 0.07 °C higher; commands and valve
  on-periods within ±1 %; no effect at all on days without such an event
  (`tests/test_integral_frost_hold.py` checks the simulator's traces
  identical with the rule on and off on an ordinary schedule). Rejected
  in the same run: holding it whenever the room is far over the target
  (it also fires on bedroom Night setbacks: the study used 15 % more
  valve-open time), from 0.5 over (it carries a stale integral into the
  evening after a sunny day), through any heat-up (peaks +0.04, +11 %
  valve-open time), and keeping a positive integral while under in hold
  (valve on-periods +17–30 % in cool weather). Not covered, deliberately:
  a Boost, and time 0.3–0.5 over the target (after a Boost, in the sun),
  where it still drains by design; that, not the window, emptied it
  before the 14 Nov evening sag. The margin is 2.0 (the simulation ran
  1.0) so that the stock Frost protection preset (`PresetConfig`, 7.0 °C;
  the owner's rooms sit at 5.0) counts too: at 7.0 the command is a real
  setpoint, not an off, and the integral is still kept; a test keeps the
  two defaults together. Night, Away, Comfort and a temperature set by
  hand can go down to 5.0 (the number entities' and the thermostat's
  minimum), so one set at 7.0 or lower is a frost-level target too.
- **Command clamp 5–25 °C.** Tado V3+ rejects anything above 25 (upstream
  sent up to 30, so V3+ rooms never heated). Clamp in the regulator, not at
  send time, so anti-windup stays honest.
- **Options migration:** the config entry's `MINOR_VERSION` (3 since
  2.24.0) marks the option layout. `__init__.py` `async_migrate_entry`
  converts older entries step by step, v1 → v2 → v3
  (`migrate_options_v1_to_v2`: obsolete keys out, Kp → 4, braking time 0 →
  10 min; `migrate_options_v2_to_v3` in `climate_controllers.py`: the
  removed dosed top-ups' options out, `DOSING_OPTIONS` = `dosed_topups`,
  `dose_zone_above_c`, `dose_zone_below_c`). For an entry below minor 3
  it also removes the room's orphaned Top-up gain sensor from the entity
  registry, with one info line per room; `async_setup_entry` removes one
  too (`_async_remove_topup_gain_sensor`, safe to repeat), since 2.23
  takes a 1.3 entry after a downgrade and registers the sensor again, and
  no migration runs on the way back up. The options flow drops
  `OBSOLETE_OPTIONS` and the dosing keys on save. Tested in
  `tests/test_migration.py`. When an option changes meaning or goes, bump
  the minor version and migrate. The hot water entry (2.28.0) is a new
  entry kind with its own settings (`hotwater_options`), not a new room
  layout: room entries stay at minor 3 and a room entry is untouched
  (`tests/test_migration.py`).
- **Rate limit:** default 180 s between commands to save TRV batteries. Don't
  lower the default.
- **TRV fallback** (option `fallback_entity_id`): a second climate entity for
  the same room, typically the Tado cloud thermostat behind a HomeKit valve.
  Each cycle uses the configured TRV whenever it gives a reading, otherwise
  the fallback (`choose_trv`); readings, commands, HVAC on/off and the summer
  lock all go through the one chosen. On a switch the last sent setpoint is
  forgotten, so the next command is compared with what the newly used entity
  holds. On the fallback the auto-tuner keeps learning from the room sensor,
  but gets no TRV reading (it can be minutes old from cloud polling), so the
  TRV demand is unknown for those cycles. Each cloud command costs Tado API
  calls, so the fallback is never the default path.
- **Prefer the fallback** (option `prefer_fallback`, off by default): for an
  owner whose local link drops out more than the cloud (and who has the API
  quota, Auto-Assist), the roles swap in `choose_trv`: the fallback whenever
  it reads (or when neither does), the configured TRV only while the
  fallback is down. A fallback reading keeps `is_fallback` (slower drift
  grace) either way. The auto-tuner still gets the configured TRV's own
  reading while it is available (the same valve, pushed at once over
  HomeKit), even when the commands go through the fallback. Leaving the
  preferred entity is logged as a warning, coming back as info.
- **Cloud TRVs** (`CLOUD_TRV_PLATFORMS`, today `tado`): the coordinator marks
  each TRV entity from a cloud integration (`<prefix>_cloud`, from the entity
  registry), and `TrvReading.slow` (fallback or cloud) picks the 6-min drift
  grace. So a room can run on the Tado cloud thermostat alone, with HomeKit
  disabled (owner, Oct 2026: HomeKit was suspected of locking up the
  bridge). Then the cloud reading also feeds the auto-tuner, as the only
  one there is: the demand crossing comes from the command step, which the
  command's own refresh shows at once. The TRV can be changed in the options
  flow (TRV section); it is written to the entry data and unique ID together
  with the options (`change_trv`, one reload), and a fallback that becomes
  the TRV is removed with "prefer the fallback".
- **Refresh after a command** (2.19.0, option `refresh_after_command`,
  off by default, TRV section): after every TRV service call to a cloud
  TRV (`_async_call_trv`; of the failed ones only a timeout, which may have
  landed: one that keeps failing would cost a refresh per rate-limit
  interval), one `homeassistant.update_entity` on it
  `COMMAND_REFRESH_DELAY_S` (30 s) later (`COMMAND_REFRESHER`, one for all
  rooms, with the HA-free `RefreshPlanner`): commands to other cloud TRVs
  within the delay share it, which then waits for the last of them, at most
  `COMMAND_REFRESH_MAX_WAIT_S` (60 s) after the first, and a TRV commanded
  less than `COMMAND_REFRESH_MIN_AGE_S` (15 s) before it waits for the next
  one (its answer must exist first); for a Tado home one refresh updates
  every zone. The call does not block (2.19.0 review: a 10-s timeout cut a
  slow refresh short with its 16–21 calls spent); a failure to ask is logged
  once per distinct error, the refresh's own failures by HA; nothing while
  HA stops, and the last room unloading cancels a pending one.
  Evidence (2 Nov 2026, project doc `claude/tado-polling-2026-11-02.md`): a
  Tado valve answers 6–13 s after a command, and HA saw the answer 53–180 s
  later (median 152 s), because the Tado integration's own refresh after the
  command runs before the answer exists and the next poll is the owner's
  3-min `update_entity` automation (HA's own interval is 5 min while any
  zone heats, 30 min otherwise, not configurable). Cost: 5 API calls per
  refresh with ha-tado-quota's trim, about 21 without (seven zones);
  40–170 commands a day. What it changes: the valve's state and heating %
  show half a minute after a command (card, activity log, the look-ahead's
  answer when it comes that early); the lost-off check above runs on the
  polls after it. Polling faster all the time was rejected: about +2,000
  calls a day trimmed (+8,400 untrimmed, over the 20,000 quota) for little
  that changes behaviour.
- **Command spacing:** one `CommandPacer` for all rooms keeps TRV commands at
  least `TRV_COMMAND_SPACING_S` (5 s) apart. All rooms run their cycle on the
  same minute after a restart, and all V3+ valves share one bridge.
- **Lost commands:** if the TRV still reports a different setpoint
  `TRV_DRIFT_GRACE_S` (2 min; 6 min on a fallback or cloud TRV) after a command, the
  command is sent again (`trv_setpoint_drifted`). This covers a command lost
  on the way and a Tado schedule block that ended the override, so blind
  overlay refreshes are not needed with HomeKit (`overlay_refresh_s` 0).
  A valve that is off while the last command asked for heat (switched off in
  the Tado app) counts as drifted too, and so does a valve back on its
  schedule (see "Failure handling"). An off command is held only while the
  valve reports `off` (see "Shut is off"). A valve that keeps not showing a
  command it took (a state that stopped updating, a zone that overrides it)
  is asked again less and less often (2.8.6, `resend_grace_s`): the grace
  doubles per resend in a row, up to `RESEND_BACKOFF_MAX_S` (30 min: at 0,
  6, 18, 42 min, then every 30 on a cloud TRV; 2.8.5 sent 60 offs in 6 h to
  a zone stuck on `auto`). The back-off ends only when the valve is seen
  holding our command (`trv_holds_command`), or on an entity switch; a hold
  command creeping by 0.1 °C does not end it, and a resend of a command the
  valve had shown and then left does not add to it. The same pacing holds
  for the summer lock and Roomstat's own off.
- **Commands on the valve's own step (2.25.2, `to_valve_step`):** the
  coordinator reads the TRV's `target_temp_step` (`TrvReading.step_c`; 0.5
  on a Tado cloud zone, which holds 17.7 as 17.5, 16.8 as 17.0), and a heat
  command is sent on that step, after `command_limits`: the nearest step,
  kept inside the range, never rounded down to the frost level (that is an
  off; it takes the first step above). A command moves from the step the
  valve holds (the baseline, `current_tado_setpoint`) to the next only once
  it is `VALVE_STEP_HYSTERESIS_FRAC` (0.2) of a step past their midpoint
  (17.0 → 17.5 from 17.4, back from 17.1), so a hold hovering at a
  midpoint does not flip the valve every rate-limit interval. One that
  rounds to the step held is `already_at_target`. The drift check and
  `trv_holds_command` take a setpoint within half the step of the command
  as held (`_setpoint_matches`), so a command from before 2.25.2 (17.7 held
  as 17.5) is not sent again. A step of a tenth or finer, or none, changes
  nothing (the HomeKit valves, and the test harness by default). Evidence:
  13 Nov 2026, living room, minimum change 0.1 (the owner's, from about
  04:00): every command off the half degree read as lost after the drift
  grace, 20 resends with back-off, 121 commands in a day against 43–75
  before (at 0.3, the most the rounding moves, 0.25, never counted). In
  `tests/test_valve_step.py`'s six hours on a half-degree zone: 36 → 11
  commands at 0.1, 13 → 11 at 0.3. The activity line's `Tado` note compares
  the command on the step (`CycleFacts.valve_command_c`); its push, and the
  command trace sensor, are the regulator's command before rounding. The
  valve look-ahead books the command sent, the auto-tuner the setpoint held.

## Activity log

The owner's request (25 Oct 2026): one sensor per room that reads like a
debug log — what Roomstat does and why, why it does *not* do something, the
valve's reading and what the valve has been told, events, and what
auto-tune changed or why not — so the diagnostics and the HA log need not
be read.

- **The sensor** (`sensor.<room>_activity`, "Activity"): the state is the
  latest line, so its history and the logbook are the log. It is written
  once per line (`_activity_write`), so an event and the decision after it
  in one cycle are both recorded. Its only attribute is `log` (the last 30
  lines, newest first, `HH:MM  text`, unrecorded), which changes only with
  a new line: anything that drifts every cycle would make the recorder
  write a `states` row per coordinator refresh (2.10.0 review). The live
  decision line is the thermostat's `activity` attribute (unrecorded).
  Lines fit HA's 255 characters: a decision line shortens its phrase, never
  the `| room … | TRV … | Tado …` tail; a longer event is split into
  `… `-continued lines (`split_lines`).
- **Decision lines** (`describe_cycle`): `<what and why>[; why not] | room R
  → S <preset> | TRV T [heating / off / on its Tado schedule] | Tado <what it
  was told>[ (X waits: rate limit / X waits: a change by hand settling / X
  waits: the window's delay / X wanted: under the 0.3 step / X failed)]`. The first decision after a
  start is no transition (a shut valve resumes as coast, then stop: no coast
  happened), and the line uses the braking time the cycle decided with, not
  one the tuner set after, and the preset and window as the cycle decided
  (`_activity_decided_as`, read before the send: 25 Oct 17:12 a line read
  `room 16.6 → 20.0 Frost protection`, the preset picked while the 25 °C
  went out). The phrases use the
  regulator's own predictions (`regulation.outlook`): what stopping a
  heat-up now would leave, the coast's predicted landing, the stop's
  look-ahead, how far a stop is from its release; in hold P and I, and why
  not more (`I rests outside ±0.3`, `full heat only from 0.8 below`). A stop
  names what keeps it shut (2.10.4): still rising below the stop's line,
  the overshoot forecast (`on that slope it would pass 20.1 within 25 min,
  so it stays off`); otherwise where it heats again (`heats again at 19.9,
  or 10 min ahead of it once falling`, the release look-ahead, with its forecast only while
  falling). 26 Oct 06:42 it read `heats again once heading 0.1 below within
  20 min (predicted: 0.11 below)` — met on paper while the valve stayed
  shut, the release only looking at falls. A coast whose target fell below
  the room (a lower preset mid heat-up) reads `Heat-up ended` on the cycle
  the coast begins (2.13.0: one that carries on is still short by the
  regulator's own error, so a result rounded to 0.00 reads `Coasting`; 28
  Oct 06:45, study), a hold a
  target step released reads `Holding (released): 0.76 below` (two
  decimals where one would read as the 0.8 of `full heat only from 0.8
  below`), a full push `Holding, full push: … stops once the leftover heat
  covers the rest` and its end `Full push ended, coasting`, and an open window
  promises `valve off after its delay` only while the open delay runs
  (`WindowAutomationController.open_delay_active`; otherwise `not acted on
  until it next opens`). Every
  cycle exit writes one (summer, off, no data, room sensor lost, waiting,
  regulated). A new line at once when the decision changes
  (`decision_key`: the mode (a full push counts as its own), the window,
  the target and preset, what the valve is told, a waiting or failed
  command), and at most every
  `DECISION_REFRESH_S` (5 min) while only its numbers move; always after an
  event, so the latest line is again what the room is doing. A toy heat-up,
  coast and hold wrote 32 lines in 150 min (125 without the refresh rule).
- **Events**: every room message at info or above goes through
  `self._log(_LOGGER)` (a `RoomLogAdapter`: the room's name in front, and a
  line in the activity log whatever the logger's level — HA logs only
  warnings by default). **New room-level log calls must use it**, not
  `_LOGGER` with `self._config_entry.title`. Preset changes (`(by hand)`),
  temperatures set, switching on and off, and every start are events.
- **Auto-tune**: the tuner keeps a numbered journal (`journal_since`): each
  event (`last_event` is a property that journals), and each verdict merged
  with the episode it judges. After each cycle `_activity_tuner` logs what
  is new, in order (`auto-tune: <episode> → <verdict>`, "possible from
  HH:MM" for a rate-limited change), so a heat-up judged and the next one
  started in the same sample are both logged. The journal's entries from
  taking a save back count as old (the entity skips them at start); what
  the load itself changed is `take_load_notes`, logged after the start
  line: the coast-rule re-checks and, since 2.27.3, a learning restart (a
  new configured Kp or Ki, `_restart_gains`; a new braking time). 19 Nov
  2026, two rooms: "configured Kp or Ki changed: gain learning restarted;
  kept 5 full-power heat-ups and the braking time 35.0 min" was on the
  status sensor, the activity log had only "Started".
- The lines ride along in the restore-state extra data (`activity`), so a
  reload (an options change) keeps them; local times use HA's
  time zone (`dt_util.get_default_time_zone`).

## Failure handling

Read this before changing the send path or the cycle's early returns. The
loop must keep running, and the TRV must never be left on a command nobody
is updating.

- **Shut is off (2.8.4, owner's decision, urgent):** every command at the
  frost level (`is_off_command`: ≤ `min_target_c` + 0.05 — coast, stop, a
  hold clamped there, the frost preset, window and away shuts, the
  room-sensor-lost end of a maximum, the watchdog, the summer lock) goes to
  the TRV as `climate.set_hvac_mode off` (`_async_send_off_to_tado`; on a
  Tado cloud zone a never-ending Manual OFF overlay), never as a 5 °C
  setpoint. It is done only while the TRV reports `off`: a valve in heat at
  any setpoint (a Manual 5 °C of an older version included) or on its Tado
  schedule (`auto`; the owner: "auto isn't usable in tado, it has to be
  either heating or off") is switched off, a new off skips the rate limit
  when strong or an urgent decrease, and an off that went out gets the drift
  grace to show before it is sent again. After an off the baseline is the
  frost level (`_last_sent_setpoint`; the auto-tuner still sees a negative
  demand). **A state right after a command is not believed**
  (`pending_command`, 2.8.5, judged on the last command *tried* since
  2.8.6): for the drift grace after a heat command an "off" or "auto" may
  be the state from before it, so an off is sent at once rather than taken
  as done, and the heat command is not re-sent until the grace has passed;
  an off the TRV took is likewise given the grace before it is sent again.
  19 Oct 2026, second bedroom: the target went 20 → 22 → 20 within 10 s,
  25 °C went out, the cloud state still showed off, 2.8.4 took the off as
  done and the valve ran at 100 % until switched off by hand. 2.8.5 judged
  on the last command the TRV *took*, which left the same 25 °C for 5–6 min
  after a heat call that timed out but landed, after a fallback switch
  (which forgets the last sent setpoint), and after an entry reload (2.8.6
  review, all reproduced). So every send path (regulation, keep-off,
  summer, watchdog) books its attempt with `_note_attempt`: the command,
  whether its call succeeded, its entity, and what the sending cycle saw.
  The last heat command is kept apart (`_last_heat_attempt_*`) until the
  state shows it or an off is *taken*: a failed off does not end it (a
  second review found the stale "off" then taken as done after all,
  clearing the maximum so a coordinator outage left the 25 °C on with the
  watchdog disarmed). A failed heat call counts as pending for the plain
  grace only (it may have landed), a failed off not at all (retried at the
  rate limit). A command has been *shown* (`_note_trv_shows`) only when the
  state reads like it after having read otherwise since it was tried: a
  state that looked like it all along may be a stale one from before (an
  "off" from before the heat, a 25 °C from before the off), so it proves
  nothing; once shown, the state is current, and a later change (app, dial,
  schedule) is a new event — taken back at the rate limit, not after the
  grace, and no reason to back off. Heat from an off (or scheduled)
  valve is never "already at target", whatever setpoint it shows (Tado
  reports 5 °C while off), and is
  **one** `climate.set_temperature` with `hvac_mode: heat`: HA's Tado
  integration (2026.10.1, `tado/climate.py` async_set_temperature) and
  HomeKit's thermostat switch an off valve to heat and set the temperature
  in the same call — checked live on the second bedroom, 19 Oct 2026 (off,
  then `set_temperature 6` → heat at 6). Never `set_hvac_mode heat` first:
  Tado re-uses the last temperature HA sent (25 °C after a heat-up) until
  the second call lands, or for good if it fails. A timer overlay
  (`tado.set_climate_timer`) switches to heat by itself. Reasons:
  finding M6 (a 5 °C setpoint opens the valve once its offset-corrected
  reading nears 5: a real 11–15 °C here) and the owner's rule that a valve is
  only ever heating or off. Whether Tado's own frost protection in OFF uses
  the corrected reading is still untested (plan §5H.1). The debug line shows
  `cmd off`, and ` off` / ` auto` after the valve's reading; the command
  trace sensor shows 5.0 for off.
- **Valve off:** a HomeKit Tado valve that is off has no setpoint, and HA
  accepts only 7–35 °C for it (5–25 °C in heat); every command is clamped to
  the TRV's current `min_temp`/`max_temp` (`command_limits`). The
  coordinator reads min/max/off with `read_trv`.
- **Commands never raise:** `_async_call_trv` catches everything except
  cancellation. A failure is logged once per distinct error (an unexpected
  exception type keeps its traceback), shown as `last_command_error`, and
  the reason becomes `send_failed(…)`. A failed command still counts for the
  rate limit, so an outage costs one attempt per interval. The baseline stays
  at what the TRV last took, so the next cycle sends again.
- **Off stays off:** a failed OFF keeps Roomstat off (no revert). Switching
  Roomstat off runs a regulation cycle (2.8.6, `_async_keep_trv_off(user=True)`,
  under the regulation lock, so a cycle in progress can't overtake the off
  with a heat command), which switches the TRV off at once unless it is off
  (and no heat command of ours may be landing): one API call fewer. While
  off, a failed OFF, or one the valve showed and then left (app, dial), is
  sent again once per rate-limit interval; one the TRV took but never showed
  after the drift grace, with the back-off (see "Lost commands"). Summer
  mode starting sends its off at once the same way. OFF → HEAT forwards no
  mode change to the TRV (2.8.4): the
  regulation takes the valve out of off with one
  `set_temperature` (`hvac_mode: heat`) once the change has settled (see
  below), or leaves it off if the room needs
  no heat (`set_hvac_mode heat` would heat a Tado zone at the last
  temperature HA sent, 25 °C after a heat-up).
- **A change by hand settles before it adds heat (2.10.4,
  `MANUAL_SETTLE_S` 15 s):** a preset, temperature, preset temperature
  (the number entities), HVAC mode or resume schedule accepted from a
  service call (`note_change_by_hand`, after the call is validated: an
  unknown preset or a resume without a schedule is no change) holds back
  any command that gives the valve more heat than it may hold until no
  further change has come for 15 s (`_hold_back`; a cycle is scheduled for
  then, `_schedule_settled_cycle`, reason `settling(Ns)`, the activity line
  `X waits: a change by hand settling`). "May hold": a heat command of ours
  that may be on its way (`pending_command`, a timed-out one included),
  else the setpoint it shows (on its Tado schedule, the block's); off, an
  off of ours on its way, or nothing known is the frost level. Less heat
  and off go at once. The wait is by time, not by who asks: within the
  15 s an automation's heat waits too (the press may yet be taken back);
  outside it nothing waits. Preheat's new target in mode on settles the
  same way (`PREHEAT_SETTLE_S`, see "Preheat on the way home"). A clock
  that went back ends it, and the time
  rides along in the restore-state extra data (`manual_change_ts`, taken
  back only within the 15 s), since an options change reloads
  the room (it matters only when an event runs a cycle within those 15 s:
  the first timed cycle after a reload comes after the 60-s interval).
  More heat is committed only after its turn at the bridge
  (`_wait_for_command_slot` before the check is asked again, then
  `paced=True` to the send): after a heating script four rooms queue
  0–15 s, and a change by hand during that wait was not seen (its own
  cycle waits for the lock), so the stale heat went out with the off 5 s
  behind it (2.10.4 review). While a window's open delay runs
  (`open_delay_active`, reason `window_pending`, `X waits: the window's
  delay`), more heat waits too, for the whole delay: the window is open
  and its off is due. The window action marks its timer fired first
  (`open_timer_fired`); one that finds the sensor shut runs a cycle, and
  so does a window shut again within the delay. A repeated "on" (an
  attribute update, on → unavailable → on) keeps the first open timer:
  restarting it, as before 2.10.4, kept the window's off away for as long
  as the sensor kept reporting. Presses further apart than the 15 s
  (Comfort, then Frost 20 s later, sends the heat at 15 s and the off 5 s
  after it) are caught by the **confirmation off** (`OFF_CONFIRM_S` 60 s,
  owner's choice): an off the TRV took less than 60 s after a heat command
  was tried (`_last_heat_command_ts`, `off_confirm_after`) is sent once
  more at the first cycle 60 s or more after it (`_off_confirm_due`,
  reason `off_confirm`, an event line "Sending the off again"), in every off path
  (regulation, Roomstat's own off, summer), whatever the state shows: the
  zone showed off at once on 25 Oct while the valve heated. A heat command
  in between cancels it; a failed one is retried at the rate limit; the
  confirmation itself comes a minute after the heat, so it is never
  confirmed again; both times ride along in `CommandRecord`
  (`heat_sent_ts`, `off_confirm_ts`). Whether a second off reaches a valve
  that kept the heat over the first is not proven yet: check the zone's
  heating % after the next one. Reason: a Tado valve that gets an off seconds
  after a heat command can take the heat and not the off. 25 Oct 2026:
  25 °C then off 5 s later (master bedroom 11:09) and 15 s later (second
  bedroom 17:12, Comfort then Frost protection picked 9 s apart); both zones
  showed off at once (Roomstat logged "Tado off") while the valves heated
  at 100 % for 15 and 13 min (the zones' heating %). Over 19–26 Oct those
  were the only two valves heating while told off; an off half an hour
  after the heat is taken within 5 min. 19 Oct: 20 → 22 → 20 within 10 s
  had sent 25 °C too.
- **A lost off (2.15.0, every room with a heating power sensor;
  `lost_off_due`, `_check_lost_off`; through the entity in
  `tests/test_lost_off.py`):** a zone still reporting
  heating ≥ `LOST_OFF_MIN_PCT` (20 %) in a report made `LOST_OFF_AFTER_S`
  (8 min) or more after an off the valve took, with no heat command since,
  gets the off again at once through the confirmation-off path
  (`_off_confirm_reason` "lost": a warning, "Sending the off again: the
  valve still reports heating …"), at most `LOST_OFF_MAX_RESENDS` (2) per
  heat command (the count is not kept across a reload; the command record
  is only taken back within 360 s, so a reload ends the check anyway). The
  report time is the heating sensor's `last_reported`
  (`heating_power_reported_ts`), so a report from before the off never
  counts. 8 min, not 3: the zone's heating % reaches HA 10–276 s after the
  valve and the valve takes 1.5 min to close; at 3 min a zone whose reports
  came 200 s late got every off twice, a heat-up's end included, and
  at 7 min again with 370 s (2.15.0 reviews). The 25 Oct valves heated
  13–15 min. The confirmation off covers offs within a minute of a
  heat command; this covers any later one. **With the valve's
  own report time (2.19.0):** a Tado zone's heating sensor carries it as
  `time` (`heating_report` / `tado_report_ts` → `heating_power_valve_ts`;
  read only from a sensor of the `tado` platform; a value more than
  `REPORT_TS_MAX_AHEAD_S`, 20 s, after the poll that brought it is a clock
  out of step and not used: a report is made before the poll that brings
  it, and at 120 s the review's Tado clock 90 s ahead made a report from
  just before an off read as made after it), and then a poll `LOST_OFF_AFTER_TADO_S`
  (3 min) or more after the off still at 20 % is a lost off, and a report
  the valve itself made `LOST_OFF_REPORTED_AFTER_S` (60 s) or more after
  the off saying it heats is one at once; without it, 8 min as above. 2 Nov
  2026, 16 offs from 100 % in four zones: every valve reported under 20 %
  2–10 s after the off on Tado's clock, HA saw it 5–178 s later (the next
  poll), and a refresh 5–14 s after an off already showed it; the 2.15.0
  review's "reports 200 s late" was the simulator's model, where HA's poll
  time advanced while the value lagged, which a polled cloud does not do.
  Tado re-reports a steady value only about every 20 min, so a valve that
  dropped the off and stays at 100 % is caught by the poll rule, not by
  its own report. 3 min, not 2: 18 times the slowest report seen, and safe
  if the cloud is ever slow (a false positive costs one extra off).
- **Room sensor lost:** the room sensor is meant to be reliable (owner's
  decision), so a gap is only bridged with the last value for the sensor
  grace period, counted from the first cycle without a reading. After that
  the TRV keeps its last setpoint, except a maximum (heat, or a hold clamped
  at 25), which is ended; the loss is logged once, and after
  `ROOM_SENSOR_UNAVAILABLE_REPORT_S` (15 min) it becomes a repair. Don't
  hold the room on the TRV's own reading: the Tado offsets (−5 to −9.9 °C
  here) and the radiator's heat make its relation to the room swing by
  10 °C, so any fixed "target + offset" overheats some rooms.
- **Pauses and the clock:** the integral covers at most
  `MAX_INTEGRATION_STEP_S` (2 cycles) per cycle (`integration_step`). A last
  command time in the future (clock went back) is reset, so commands are not
  blocked until the clock catches up; its age is unknown, so it no longer
  counts as on its way either (reset to before the longest back-off).
- **The last command across a reload (2.8.6):** every preset temperature
  change reloads the room, so the last command is kept in the restore-state
  extra data (`command`, `CommandRecord`: attempt, its time, success,
  entity and whether it was shown, the heat command on its way, the last
  setpoint the TRV took, the timer's start). It is taken
  back only when younger than the longest drift grace (360 s) and sent to
  the configured TRV or the fallback; then the rate limit carries on, the
  resume mode is decided from a command still on its way (`_held_command`:
  a 25 °C in flight resumes as heat, an off as coast), and the timer is not
  renewed needlessly. 2.8.5 forgot it: a reload 10 s after a 25 °C command
  took the stale "off" as done (2.8.6 review).
- **A preset temperature needs no reload (2.26.0,
  `preset_temperature_changes`, `async_preset_temperatures_changed`):**
  `__init__._async_options_updated` keeps what the room was set up with
  (`coordinator.applied_entry`, data and options) and reloads the room
  unless the update changed only preset temperatures
  (`PRESET_TEMPERATURE_OPTIONS`: Comfort, Night, Boost, Away, Frost
  protection; the Boost duration is not one). Those go to the running
  thermostat: under the regulation lock it rebuilds its config from the
  options (`_async_config_entry_updated`, the tuner's gains put back by
  `_apply_active_tuning`), writes an event line per temperature (`Comfort
  temperature 21.0 → 21.2 °C`), and runs a cycle at once (trigger
  `preset_temperature`) when the room's setpoint moved; otherwise preheat
  decides again. It never raises. The thermostat no longer has an update
  listener of its own. Everything else (any other option, the TRV, an
  update that changed nothing, no thermostat yet) reloads as before, so
  **where this file says a preset temperature change reloads the room,
  read "an options change"**: the restore-state extras are still what a
  reload takes back. Owner, 14 Nov 2026 ("Implement 3" of the regulation
  review, project doc `claude/heating-review-2026-11-14-regulation.md`):
  the living room restarted or reloaded 58 times in 5–14 Nov, 30 of them
  preset temperatures; a reload costs the full-push flag, a cycle and a
  "Started" line. Tested in `tests/test_preset_temperature_in_place.py`.
- **The integral across a restart (2.25.3, `restore_integral`):** the
  hold's integral rides along in the restore-state extra data (`integral`:
  its value, when it was saved, the TRV) and is taken back when the save is
  at most `INTEGRAL_KEEP_S` (1 h) old, not from the future, and from the
  same TRV, inside the integral's limits; the start line says so
  (`Started …; integral +0.28 carried on`). A restart is then a gap between
  cycles, as for the auto-tuner's episode: the integral is the room's slow
  balance (the valve controller's bias and the heat loss), and it is kept
  across a target step at run time too (it decays outside the deadband by
  itself). Until 2.25.3 it started from 0 after every restart and reload
  (and until 2.26.0 a preset temperature change reloaded the room): 13 Nov 2026, living
  room at Kp 1.5, seven restarts and reloads, and after two of them the
  room sat 0.2–0.4 under for 20–80 min while the integral climbed back from
  0 to +0.25–0.39 (the release push near the target is only (1 + Kp) ×
  error). Not kept: the full-push flag (above), and the integral over an
  hour-long outage or after summer mode (`_exit_summer_mode` starts fresh).
  Tested in `tests/test_integral_restore.py`.
- **The integral at the frost level on the entity (2.27.0;** the rule is
  under "Regulation concepts"): Frost protection and an open window's
  frost protection call the regulator with the frost setpoint, so the rule
  covers them as it is. Switched off, no regulator cycle runs
  (`_async_keep_trv_off`), and until 2.27.0 the integral simply waited,
  however long the room was off (nothing reset it on off or on Off → Heat,
  which only sets `_last_regulation_ts` to 0 so the first cycle's step is
  0; and a restart while off took it back, the save being fresh). Now the
  off path runs `FeedforwardPiRegulator.switched_off` each cycle, with the
  step from `integration_step` (`_last_regulation_ts` now moves while
  off): the same 3 h, the time carried on from a Frost spell before it,
  then the decay once per cycle as in a regulated cycle; with the limit at
  0 it waits as before. The held time rides along with the integral
  (`integral` → `held_s`, `integral_record` leaves 0 out,
  `restore_integral_held_s`; taken back only with the integral, under
  `restore_integral`'s rules; a save from before reads as 0), so a reload
  in a Frost spell does not start the 3 h again; the restart's own gap is
  not counted (its first cycle's step is 0). The decision line names it
  when it is at least ±0.05 (`CycleFacts.frost_integral_c`, regulated and
  off paths): `…; integral +0.42 kept`, and once the 3 h are up `…;
  integral +0.30 decays after 3 h` (a new line at once, `decision_key`);
  the note is never cut by the phrase's shortening. The debug line marks
  `I +0.42 kept`. Tested in `tests/test_integral_frost_hold.py`.
- **The room slope across a restart (2.9.1):** the heat-up end and the stop
  predict from the 15-min slope, which needs 7.5 min of readings. The
  samples ride along in the restore-state extra data (`slope`,
  `SlopeEstimator.to_dict` / `restore`) and are taken back only when they
  still join up with now (last sample within the estimator's own 300-s gap
  rule, none in the future, in order); the spike filter is primed with the
  last one. 23 Oct 2026: a restart at 20:18 left the slope unknown for 8 min
  in the middle of four heat-ups; the study and the second bedroom, due to
  stop at 20:19 (replayed), ran at full power until 20:28 (study +0.35 °C).
  A window open at startup still drops the history on the first cycle.
- **Faulty readings:** room and TRV readings outside −30…60 °C are treated as
  missing (`plausible_c`).
- **Windows (2.8.0):** while the window sensor is on, or the window
  automation is active and not yet in its close delay, the room readings are
  the draught: the slope history is dropped each cycle (`_window_airing`)
  and refilled from the close on. The configured close delay is a minimum:
  when its timer fires, `_async_window_close_action` asks
  `window_recovery_wait` and re-arms the timer every
  `WINDOW_RECOVERY_POLL_S` (60 s) while the fresh slope is unknown (6
  samples, 7.5 min) or ≥ `WINDOW_RECOVERY_RATE_C_PER_H` (1 °C/h, faster than
  any radiator here heats), up to `WINDOW_RECOVERY_MAX_S` (30 min) after
  the close; a room sensor that has never read, or is degraded, ends the
  wait at the configured delay, and a close delay of 0 skips it. Evidence
  (18 Oct 2026, four rooms): the air comes back 60–90 % within 10–20 min
  of the close (study +1.9 °C in 9 min after a 3.5 °C dip), decelerating
  over 15–40 min; at the end of a 5-min delay the slope still carried the
  dip, so a hold pushed full power for 3 min on a room rising 2.5 °C/h by
  itself (master bedroom), and the living room flapped heat → coast →
  heat on a 7–11 °C/h recovery slope. The auto-tuner starts no heat-up
  episode within `window_settle_s` (30 min) of a window (see "Auto-tune").
  The simulator has no windows; this is judged on the trace sensors.
  While the wait runs the thermostat says how long (2.18.1, owner, 2 Nov
  2026: "Window open" gave no idea of the wait; `_window_wait`,
  `window_wait_bounds`, unrecorded `WINDOW_WAIT_ATTRIBUTES`):
  `window_closed_at`, `window_heat_earliest` (the configured delay, or the
  fresh slope's first reading, 7.5 min, if later), `window_heat_latest`
  (30 min after the close; the earliest once the room re-warms slower than
  1 °C/h, or with no room sensor to show a recovery) and
  `window_rewarm_c_per_h`. The card reads `Window · 6–28 min` until
  the earliest, then `Window · up to 18 min` (2.18.2: shorter, to fit an
  iPhone), with a window-closed badge; the
  activity line `…; heats again in 6–28 min` or `… at +2.4 °C/h; heats
  again once under 1.0 °C/h, at most 18 min`. Only shown: the close action
  decides as before.
  **The wait ends at the cycle that shows it is over, and the earliest is
  that cycle** (2.23.1; owner, 8 Nov 2026, "Fix this": the second
  bedroom's card read a bare `Window` for 1.5 min). The window reported
  shut at 20:11:26, the cycles ran at :31, the room re-warmed 0.8 °C/h by
  itself. The card's earliest was the close + 7.5 min (20:18:56), but the
  fresh slope is first known at the cycle 7.5 min after the *first
  reading* (20:19:31: `SlopeEstimator.known_at`, from the first cycle after
  the close, `_first_cycle_after`, while no reading has come yet), and the
  wait ended only at the close timer's next poll (20:20:26, on the close's
  own phase). Now `window_wait_bounds` takes that time (`slope_known_ts`),
  and every regulation cycle with a fresh reading asks the close wait
  again (`_window_wait_check`, step 3b, after the slope is fed): once past
  the configured delay and over by `window_recovery_wait`, it queues the
  close action (`from_cycle=True`: it only ends a wait that is over, never
  re-arms one, and cancels the pending poll, `stop_close_timer`). The poll
  stays for a room with no fresh reading (sensor degraded or bridged) and
  for the configured delay itself; the 30-min end comes at whichever of
  the two is first. Should the bounds
  still pass (a cycle late, a slope that needs one more reading), the card
  reads `Window · <1 min` (card 1.5.4) and the activity line `heats again
  within a minute`, never a bare `Window`. Replayed in
  `tests/test_window_recovery.py` (`TestTheWaitEndsAtTheCycleThatKnows`).
  Switching on or off by hand ends the window state (its saved preset is
  restored; OFF → HEAT re-arms the window if it is still open), but **Heat
  while already heating is no change and leaves the window alone** (2.10.4;
  also its close delay; to end the window state by hand, Off then Heat):
  the owner's heating scripts send `set_hvac_mode heat` to every room
  before each preset, which until then ended the frost protection of any
  room with a window open and restored its saved preset, and the preset
  after it then heated at full power with the window open (25 Oct 2026,
  master bedroom 11:09 and second bedroom 17:12: 25 °C sent, then the
  preset's off seconds later, and the valves heated 13–15 min anyway; see
  "A change by hand settles").
  **A change by hand overrides an open window** (2.22.0,
  `_end_window_by_hand`, `WindowAutomationController.override_open`;
  owner, 3 Nov 2026, after two taps on Day in the study at 09:37 with its
  window open were only saved for the close: "open window could not be
  overriden", and the rules are to be "the same as the open window after
  the sensor reports shut", i.e. the close delay's below): a preset or
  Boost picked, or a temperature set, while the window's frost protection
  runs or its open delay is due, takes the room back quietly to what the
  window had saved and applies the change now. Every service call counts,
  the heating scripts' too (they already ended the close delay): one press
  of "Heating - Comfort" heats every room with a window open. The window
  is then `overridden` until the sensor reports it shut: a repeated "on"
  (on → unavailable → on) arms nothing, the close restores nothing (an
  event line says so) and the next opening acts again. The readings are
  still the draught (`_window_airing`: no slope), and the auto-tuner learns
  nothing while the sensor reads open (`_autotune_eligible` uses
  `_window_open`). Not changes by hand, as for the close delay: the
  schedule, Resume schedule, an override running out, a boost ending.
  Resume schedule while overridden goes back to the frost protection
  (`_resume_window_wait` → `resume_open`, the schedule's preset saved for
  the close, a cycle at once, a Boost ended). Off or Heat by hand forgets
  it (`forget_override`; Heat from Off re-arms the open window), and so
  does summer mode. It rides along in the restore-state extra data
  (`window_overridden`): a reload, which every preset temperature change
  causes, keeps it while the sensor still reads open and forgets it once
  shut. The thermostat's `window_overridden` attribute; the card shows the
  open-window badge over the mode (card 1.5.3); the decision line reads
  `Window open, overridden by hand: …` (`WINDOW_OVERRIDDEN`).
  **The change keeps its own schedule override** (2.22.1,
  `_restore_window_state(by_hand=True)`): ending the window's hold for a
  change by hand (open or in its close delay) takes the room back to what
  the window had saved, but must not run `_drop_stale_sticky_override`:
  the change has already started its override, and an Off or Away picked
  by hand starts a sticky one. 6 Nov 2026, study: Off picked during the
  re-warm wait at 08:19 and again at 08:20 (after a Resume schedule) was
  left Off with no override each time ("the Away or Off picked by hand is
  over" logged between the restore and the Off): the card read "Schedule ·
  Day" without the hand, and the next schedule change would have heated the
  room. The window's own restore (the close, the startup) still drops one
  left behind.
- **Fail cold (timer overlays):** a maximum command left behind by a dead
  HA, network or cloud kept the valve open (plan H2). With `heat_timer_s` > 0
  (TRV option, default 0: the safe landing needs the Tado app schedule at
  Off, which Roomstat cannot check), a maximum (≥ the TRV's max −
  0.05, any mode) to a cloud TRV is `tado.set_climate_timer` {temperature,
  time_period}; everything else stays Manual, off included. Renewed at
  half life while the target is still the maximum (strong: skips the rate
  limit once); with the start unknown (reload, TRV switch, clock back) at
  once. At least `HEAT_TIMER_MIN_S` (900 s: shorter only costs renewals).
  Simulated kill mid heat-up (3600 s): valve shut 3,660 s after the last
  command, peak 20.1 / 19.3 °C vs 26.2 / 23.4 °C Manual; running, the room's
  path is unchanged and renewals add 1–4 commands/day.
- **A TRV back on its schedule** (hvac_mode `auto`, or a reading without a
  setpoint; `trv_on_schedule`, `TrvReading.scheduled`, kept apart from
  `off`) holds no command of ours: a timer ran out or the app ended it. An
  Off block shows `auto` with no setpoint, which the drift check used to
  ignore, stalling a heat-up shut. Now a heat command is re-sent (as a timer
  when enabled), and so is an off, whatever the schedule's block (2.8.4;
  until then a shut block counted as holding the frost-level command). An
  unknown setpoint with no reading is still not drift.
- **Watchdog** (own `async_track_time_interval` callback, never the
  cycle's; `cycle_watchdog_s` 600 s, deliberately not an option): no cycle
  reached its decision (regulated, summer lock, off, or the room-sensor
  pause with the TRV readable) for 10 min → one warning, attribute
  `regulation_stalled`, and if the last command the TRV took was the maximum
  the valve is switched off (strong; retried per rate-limit interval), only
  if it gives a reading and still shows the maximum (one that is off, on its
  schedule or lower is left for the regulation to take back).
- **Out-of-band sensor** (`binary_sensor.<room>_out_of_band`, reporting
  only): while heating, no summer lock, no window open and a fresh room
  reading. Hot: room ≥ max(setpoint, `min_since`) + 0.5 °C for 30 min,
  `min_since` = the lowest reading since the setpoint was last lowered
  (persisted; the first reading when nothing is saved), **and the radiator
  is the cause** (2.10.3): the TRV reported heating (`TrvReading.heating`,
  the entity's `hvac_action`; the Tado cloud derives it from the zone's
  heating power, HomeKit from the valve) *during* the excursion (Roomstat
  never heats a room 0.5 over its target), or it heated at least band /
  `RADIATOR_MAX_RATE_C_PER_H` (4 °C/h: 7.5 min for 0.5 °C) in the 30 min
  before it began (`HEATED_LOOKBACK_S`: the heat arrives after the valve
  shut; each report stands until the next, at most `HEATING_SAMPLE_MAX_S`;
  taken once, when the excursion begins), or the TRV − room gap stands
  ≥ 2 °C (`RADIATOR_RISE_C`) above its lowest of the last 3 h
  (`GAP_WINDOW_S`: the radiator cold; a hot radiator lifts the valve's
  reading far more than the room, the sun lifts both; judged each update,
  so a radiator that cools turns hot into warm). Otherwise the state is
  `warm`: attributes only, sensor off, one info log. The evidence is in
  `BandState` (`heated_during`, `heated_before_s`, `radiator_rise_c`, also
  attributes) and the log line says it in words
  (`OutOfBandMonitor.describe`). 16 Oct 2026: a sunny afternoon lifted four
  rooms 1.5–2.3 °C with every valve at 0 % and produced four hot alarms
  under the plain rule; the replay in `tests/test_fail_cold.py` is warm.
  2.10.3 (`TestOutOfBandReplays`, every alarm of 18–25 Oct): until then any
  heating in the look-back counted and the gap needed only 1 °C. 25 Oct,
  second bedroom: a hold's top-up heated 8 min (3 in the look-back), Frost
  was picked, and the room rose 1.5 °C with the valve shut and its reading
  flat — hot. 22 Oct, study: the valve shut all day, its reading fell
  15.4 → 13.9 and recovered with the room flat (the gap swung 1.0–1.4) —
  three hot alarms. 25 Oct, study: a 12-min heat-up landed at +0.06, the
  room went on to +0.9 by itself while the radiator cooled (gap +1.6) —
  hot. All warm now. Still hot: 22 Oct, living room, full power 12 min
  right before a +0.7 overshoot after a window (gap only +1.1, so the
  look-back carries it). The thresholds: 25 Oct, 12 min (study) and 35 min
  (living room) at full power lifted the gap 4–5 °C and it stayed 2 °C up
  for about an hour; the fastest rise per hour of heating seen is 3.3 °C
  (the study's 12 minutes gave 0.66 °C, coast included). With nothing
  known about the valve (no `hvac_action`, no reading) hot needs no
  evidence. The 11 Oct setback (20 → 18 at 21:30, still 18.66 at 06:00)
  never fires; "setpoint + 0.5" alone was on all night. Cold: 0.5 °C below
  for 120 min, restarted by every setpoint rise. `since` is set while on or
  warm.
  **Weighed by the zone's heating % (2.23.0;** owner, 8 Nov 2026, after the
  7 Nov review): with a heating power sensor set, the look-back counts
  full-open-equivalent time, each report weighed by the zone's heating %
  (`valve_open_pct`, the coordinator's `heating_power`; a report without
  one counts as full output while the valve reports heating, the safe
  side), since 4 °C/h is a rate at full output. Without the sensor,
  minutes reported heating as before. `BandState.heated_before_full_open`
  (attribute `heated_before_full_open`) says which; the log line reads
  "the equivalent of N min at full output". "During" is still the valve's
  own word. 3 Nov 2026, living room: hot at 14:22 (+0.95) and 22:21
  (+0.50) on 9 and 15 min reported heating at 21–61 % (4.6 and 5.2
  full-open minutes, about 0.2 °C there) while the room rose about 1 °C by
  itself at lunch and in the evening: warm now. Still hot: 6 Nov, study,
  Comfort heating cut by Night (gap +4.1). All three are replayed minute by
  minute from Roomstat's own records (`tests/fixtures/out_of_band_2026_11.json`,
  `TestOutOfBandWeighedByHeatingPower`). A valve's flow is not linear in
  its opening (30 % open ≈ 50–65 % of the flow), so the share understates a
  part-open valve's heat; the gap rule is the backstop for a radiator that
  is really hot.
  **A window's draught is no radiator (2.24.1):** the TRV − room gap is not
  kept while a window holds the room (`_window_open`: the sensor open, the
  close delay and the re-warm wait; `OutOfBandMonitor.update(window=…)`).
  The valve sits by the radiator under the window, so the draught chills
  its reading far more than the room's, and once shut it climbs back
  faster. 9 Nov 2026, study, valve shut all night: aired 00:48–01:24, the
  valve's reading fell 12.7 → 10.4, the room 20.1 → 19.0 (gap −7.2 →
  −8.6); with the window shut the gap stood 2.07 over that low and the
  room was "hot" 02:23–04:27, until the low left the 3 h. Without the
  window's samples it stands at most 1.19 over its low: warm. Replayed minute by minute from the room sensor and the Tado zone
  (`study_9_nov_window` in `tests/fixtures/out_of_band_2026_11.json`,
  `TestOutOfBandAfterAWindow`; through the entity in
  `tests/test_window_recovery.py`). Unchanged: the master bedroom's hot
  02:04–02:36 the same night (gap 2.03 over a low taken just after its
  re-warm wait, 6.8 full-open minutes): its valve had run 8 min at full
  power after the window, so borderline, not a draught.
  **The sensor shows the verdict (2.24.1):** its attributes are
  `OutOfBandMonitor.verdict`, the state as it was when the verdict (on,
  reason, since) last changed, kept until the next change and empty
  outside an excursion; `state` stays the latest update's, live (the log
  lines are worded from it). With the live deviation in its attributes the
  sensor wrote a recorder row almost every cycle: 9 Nov 2026, 2,310 rows in
  17 h for four rooms, 34 of them a change of state. The live difference
  (target minus room) is the Room error sensor.
- **Entity gone:** every coordinator update checks the entity settings (TRV,
  room sensor, fallback, window, presence, summer, schedule). One with
  neither a state nor a registry entry (deleted, renamed), or disabled in the
  registry, for `ENTITY_MISSING_REPORT_S` (5 min, only once HA is running)
  becomes a repair (`repairs.py`; error for the TRV and room sensor, warning
  otherwise). A registered entity without a state (still loading,
  unavailable) is not a problem. The fix flow writes the replacement (the
  TRV into the entry data, the rest into the options; empty removes an
  optional setting), and the update listener reloads the room. Repairs are
  not persistent, clear themselves when the entity is back, and are removed
  with the room. A room sensor that exists but has no usable value for 15
  min is reported too (`entity_unavailable`, no fix flow).

## Presence

Read this before changing the presence logic (`PresenceAutomationController`,
`climate_presets.py`).

- Priority, highest first: summer → open window → presence away → manual
  override → schedule. While away, the schedule and a boost ending only
  update what coming home restores: the schedule's Away too (2.18.0, owner,
  1 Nov 2026, "follow the schedule": until then a scheduled Away while out
  was never saved, so coming home restored the preset from before it, and
  preheat in mode on heated the empty room to that; coming home during an
  Away block now restores Away until the schedule moves on).
- **A change by hand while nobody is home takes effect (2.9.0).** A
  temperature, a preset or a Boost picked by the user (`manual=True` through
  `_route_preset`, or `async_set_temperature`) calls `_presence_takeover`:
  the controller leaves `active` for `override` (`nobody_home` covers both)
  and the room is regulated as if someone were home. It lasts until someone
  is home (after the home delay, so a flicker back keeps it; nothing is
  restored, the change stays) or `presence_override_max_min` after the last
  change (option, 240 min by default, 0 = until home; each change restarts
  it). Then the away action runs again and saves the current preset, so
  coming home carries on with the change. Evidence: 23 Oct 2026, the owner
  left at 13:18 and from 18:16 to 18:19 pressed Comfort / Night / Boost ~30
  times on the way home (the heating scripts and single rooms); each press
  was only saved for the return, and the rooms got heat when he walked in at
  19:32 (17.4–19.0 °C against 20). A 60-min limit (the schedule override's)
  would have dropped back to Away 15 min before he arrived, and a Comfort
  that matches the schedule starts no schedule override at all, hence the
  separate limit.
- Leaving away mode for an override, the room first takes back the preset
  away mode had saved (as coming home would), so a Boost started then ends on
  it, never on Away. That pre-away state is kept (`_before_override`,
  persisted) for a cancel.
- **Away or Resume schedule picked while nobody is home is back to
  automatic** (2.12.0, `_async_back_to_automatic`; owner, 27 Oct 2026: "an
  easy way to reset the heating status to be automatic"), never a manual
  (sticky) Away: it cancels an override (an Off too) and any schedule
  override, and coming home restores `_automatic_return`: the schedule's
  preset, without one the pre-change state, never an Off, Away or Boost
  (Comfort then). With an override the base is applied quietly
  (`_apply_quietly`) before the away action, so no heat call is sent and
  taken back; already in away mode only what comes back with you changes
  (until 2.11.0 Away then left an Off picked before leaving saved for the
  return, and preheat held the room cold). Once the sensor reads home again
  (home delay running), Away is an ordinary Away picked by someone at home.
  Switching the room back on (Off → Heat) while nobody is home is back to
  automatic too (2.12.0 review: it routed the schedule's Comfort into an Off
  until home, heating the empty house with no limit). Not
  changes by hand: the schedule, Off → Heat (it resumes the schedule), Heat
  when already heating (the heating scripts send it before the preset; it
  leaves an open window alone too, see "Windows"). Every user call still
  starts the settle before more heat (`MANUAL_SETTLE_S`).
  Every other service call counts, an automation's or a voice assistant's
  too: a pre-heat from an automation should work the same (deliberate; the
  owner has no automation setting presets, schedules go through the helper).
- **Off picked by hand lasts until someone is home (2.12.0, owner, 27 Oct
  2026).** Frost protection picked while nobody is home, or the one the room
  is in when everyone leaves (`_off_picked_by_hand`: with a schedule a sticky
  schedule override, the schedule's own Off is ordinary away mode; without
  one any Off; with a window open what it will restore), is an override with
  no limit (`off_until_home`, persisted): the room stays Off, not Away, and
  preheat stands aside (`off_by_hand`). Coming home ends it
  (`_end_off_until_home`): the schedule's preset (Comfort without one), its
  sticky override dropped, the window's restore target with a window open.
  An Off picked once the sensor reads home again (home delay running) is an
  ordinary change and stays. Evidence: 27 Oct, Off picked at 08:48 in all
  four rooms, out 12:34–17:50; replayed, the rooms were still Off two days
  later (only a Resume schedule at 13:11 undid it), and Away while out
  wouldn't have. A pre-2.12 snapshot of away mode entered from an Off picked
  by hand is read with these rules (`_load_presence_snapshot`; such a
  snapshot has no `presence_override_off_until_home`): away mode entered
  from an Off picked by hand becomes this override, the same after an Away
  picked while out (2.11.0's preheat `held_cold`) is back to automatic, and
  an Off picked while out (then a change with a limit) gets the flag; the
  line saying so is logged unless summer mode is on. A Boost started from an
  Off while nobody is home ends back on the Off until home (without a
  schedule; with one it ends on the schedule's preset). At startup the
  schedule's state is taken back before presence and window
  (`_startup_schedule_state`; following it stays last, `_startup_schedule`),
  so their restores see its preset and override as at any other time
  (2.12.0 review: with a window open at a startup restore, Comfort came back
  and the Off's sticky override hid the schedule).
- **The limit only guards against heating an empty house.** When it fires
  and the change heats no more than away would (the room switched off, a
  temperature at or below the away target; with a window open, what the
  window will restore), the change stays and is looked at again after
  another limit. When it fires with the presence sensor reporting nothing
  (unavailable, unknown), the room goes back to away anyway
  (`unknown_is_away`): skipping, as a stale away timer does, left the change
  heating with no limit until the sensor next read off.
- A change by hand overrides an open window too (2.22.0, see "Windows";
  until then it was saved for the close). An override
  whose limit runs out with the window open goes back to away through the
  window branch (Away saved for the close). A change by hand during the
  close delay ends the wait (`_end_window_close_delay`): the room first takes
  back what the window had saved, timer cancelled, then the change applies.
  Before, the close delay was simply cancelled, so a Boost picked then
  ended on the window's frost protection and stayed Off (also when home),
  and a temperature set then waited for the end of the re-warm wait.
  **Resume schedule, the schedule moving on and an override running out
  do not end it** (2.19.2, `_route_preset` ends it only for `manual`; owner,
  3 Nov 2026): they ask for no heat now, so they are saved for the wait's
  end, as while the window is open. 3 Nov, living room: Resume schedule 19
  min after the close, the room 0.3 under Comfort and re-warming 1.8 °C/h
  by itself, ended the wait, and the hold sent 18.9 (1.2 over the valve's
  reading, 93 % until Frost protection was picked 24 s later).
  **Resume schedule after a change by hand goes back to the wait** (2.19.3;
  owner, 3 Nov 2026: "If I manually override and then press resume
  schedule it should resume with the open window"): a change by hand that
  ends it keeps when the window closed (`interrupt_close_delay`,
  `interrupted_close`), and Resume schedule (`_resume_window_wait`, also
  while nobody is home) puts the room back in the window's frost
  protection, the wait counted from the close, while it would still run:
  within the configured delay (the timer for the rest of it), or while
  `window_recovery_wait` says the room still re-warms (a 60-s poll); then
  a cycle at once, so heat the change started is taken back. Not once the
  wait would be over, after a new open or close, or after Off or Heat by
  hand (`forget_interrupted_close`); not kept across a reload (the wait
  itself restarts from a reload). 08:24 that morning: Comfort by hand ended
  the wait, then Night, then Resume schedule gave Comfort with a 0.6 °C
  push due once settled.
- A sticky schedule override belongs to an Away or Off picked by hand. Away
  mode turns a manual Away into away mode (it never saves AWAY), so the away
  action clears the sticky override then; one still left behind (older
  versions) is cleared whenever an automation restores another preset
  (`_drop_stale_sticky_override`: presence and window restores, and at
  startup after the schedule state is loaded). It hid the schedule until the
  next change by hand, or kept a room Off for good when the schedule's own
  preset was Off when leaving.
- The override survives a restart or reload (`presence_override_*` in the
  restore data). At startup: someone home, or no sensor → it ends, the change
  stays; still nobody, or not reported yet → its limit is re-armed for the
  rest; one that ran out while HA was down fires at once and is handled like
  any expiry.
- The card shows `Nobody home · <mode> · <time left | until home>`
  (`presence_override_active`, `presence_override_until`); while nobody is
  home the Schedule button is not shown as active (pressing it goes back to
  Away). `tests/test_card_status.py` runs the card's `roomState` in Node.
- **Someone counted home: the words, not the delay (2.27.6;** owner, 23
  Nov 2026: "Stopped ignoring but why it's still away??"). The sensor
  (`input_boolean.home_master`) read home at 16:56:18 and the rooms left
  away mode about 16:56:48, after the home delay (30 s); meanwhile every
  card read `Nobody home · Someon…` (preheat's "Someone close", already at
  the restore target). The delay stays as it was; while it runs the
  controller keeps its end (`home_at`, set in `handle_presence_home`,
  cleared by a flicker, the restore, `home_timer_fired`, `cancel_timer`;
  `arriving` = `home_at` set and `nobody_home`), and the thermostat shows
  it (`_presence_arrival_attributes`, unrecorded, not persisted: a reload
  inside the delay restores at once, as before): `presence_arriving`,
  `presence_home_at`, and what comes back then (`_presence_returns_to`,
  mirroring `_restore_presence_state`: away mode's saved preset, a Boost
  as the schedule's, the schedule's after an Off by hand; None when a
  change by hand stays or a window holds the room) as
  `presence_returns_to` / `presence_returns_to_c`. The card reads `Home · Day
  in <1 min` (`<1 min` under a whole minute, then `2 min`), after a change
  by hand that stays `Home · Night` (a Boost with its own time); never
  `Nobody home`, and preheat's text does not win. `Home`, not `Someone
  home`: a half-width iPhone card shows 19–20 characters, and the
  complaint began with a cut line (review, 23 Nov 2026). The
  start writes the state and an event line (`Someone is home: back to
  Comfort after the home delay (30 s)`; `the change by hand stays`), a
  flicker another (`Nobody home again within the home delay: nothing
  restored, …`), and the decision line's label reads `Away, someone home:
  back to Comfort at 16:56` (a clock time, so the line's key stays put;
  `Night, someone home: the change by hand stays`). Display only: in
  `tests/test_presence_arriving.py` an arrival with preheat on sends the
  same commands at the same setpoints with the display path switched off.
  A presence sensor gone unavailable within the delay leaves it shown: the
  home action restores unless the sensor reads off.

## Preheat on the way home

Read this before changing `preheat.py`, `climate_preheat.py` or the presence
paths that call it.  The plan, its evidence and the owner's decisions:
project doc `claude/roomstat-preheat-wiring-plan-2026-10-24.md`.

- **Modes `off` / `shadow` / `on`** (`preheat_mode`, default off). Shadow
  (2.11.0, owner, 27 Oct 2026: gather data first) works the decision out,
  shows and logs it, and touches no setpoint or command:
  `tests/test_preheat_entity.py` proves shadow sends exactly what off sends
  over a whole outing. **On (2.18.0, owner, 1 Nov 2026: "move it to
  production", after two shadow outings, 27 Oct and 1 Nov; project doc
  `claude/preheat-shadow-week-2026-10.md`)**: while away mode is in charge
  the room's setpoint is the decision's target (`_effective_setpoint`, Away
  → `_preheat_target_c` → `preheat.target_in_use`: nearby, close or due,
  finite and above Away; else the Away temperature). The decision is the
  one last evaluated (at the start of every cycle, before step 3, so the
  cycle regulates on it), so `_preheat_target_c` checks the room itself too:
  mode on, the preset Away, `presence_ctrl.is_active` (not an override),
  heating on, no window's frost, no summer — a change by hand between
  evaluations takes the room off it at once. A change between cycles that
  moves the target in use runs a cycle at once (`_preheat_refresh`, trigger
  `preheat` / the caller's; `_async_preheat_cycle` runs nothing once the
  entity is removed, a reload): a Home ETA entity
  (`_async_preheat_input_changed`), the schedule while away
  (`_async_apply_preset` saving for the return; a Boost never ends while
  away mode is in charge: leaving, a window and back to automatic cancel
  it), Away or Resume schedule while out already in away mode
  (`_async_back_to_automatic`); one that leaves it where it was (a new
  expected arrival every few minutes, not yet due) runs none, and in
  shadow and off none ever runs (`tests/test_preheat_on.py`). **More heat
  from a new target settles first** (`PREHEAT_SETTLE_S`, 15 s, the
  change-by-hand rule): every change of the target in use, between cycles
  or at a cycle's own evaluation, notes `_preheat_change_ts`, and
  `_hold_back` holds back more heat until it has stood 15 s (reason
  `preheat_settling(Ns)`, activity `X waits: preheat's new target
  settling`, a settled cycle scheduled for then); less heat and off go at
  once. 2.18.0 review: Home ETA updates 5 s apart moving the arrival
  40 → 90 → 40 → 90 min sent 25 °C, off, 25 °C, off and the confirmation
  off within 75 s, and an arrival that slipped while a cycle waited for
  the bridge sent the stale 25 °C with the off straight after; the
  re-check after `_wait_for_command_slot` now sees it. **A decision that
  can't be worked out fails cold**: the evaluation's except branch drops
  the decision (the room at Away, a cycle at once) instead of keeping the
  last target with no cap, slip or grace (review: 8 h at 20.5 °C). At
  startup preheat decides once after the restores (end of
  `async_added_to_hass`), so a room that was preheating keeps its target
  from the start (review: it read Away for a minute, and the recorded
  target dropped). Nothing else in the rule changed. Coming
  home is the ordinary restore: a room preheated to the schedule's
  temperature is already at it, so no command follows. The auto-tuner
  learns nothing while away mode is in charge (`_autotune_eligible`), and
  on arrival books no heat-up preheat was already doing (resuming counts
  only after a target a heat-up step lower, `resumed_heatup`; see
  "Auto-tune"). The 30-minute recovery learns only from a step out of a
  settled room (see below). The restore after a restart in away mode takes
  the last state's `temperature` (now preheat's target) into `_target_temp`
  as it took the Away temperature before; with the preset Away it is
  unused (Comfort comes back at its option, Manual with its own saved
  temperature).
- **Inputs** (`_preheat_inputs`), from Home ETA (igiannakas/ha-home-eta 2.3.0):
  the first expected arrival (`sensor.home_eta_expected_home`, a timestamp;
  unknown while nobody is heading home), someone close to home
  (`binary_sensor.home_eta_someone_close_to_home`: home or within 800 m) and
  someone nearby (`binary_sensor.home_eta_someone_nearby`: within each
  person's near-home radius, 3 km here). Home ETA's group sensors are
  unknown while a member could change the answer; unknown and anything but
  on / off count as no (`parse_on_off`), an arrival without a UTC offset as
  none (`parse_arrival`). From the room: away mode in charge
  (`_preheat_inactive_reason`: summer, off, no presence sensor, a change by
  hand, someone home, a window open — `_window_open`, the sensor too),
  the target coming home would restore (`_preheat_scheduled_c`, mirroring
  `_restore_presence_state` and `_effective_setpoint`: the saved preset,
  Boost replaced by the schedule's, Comfort at its option; a test checks it
  against the restore), the room reading, the auto-tuner's heating rate and
  dead time (`Autotuner.heatup_model`, only while auto-tune is on), the
  learned 30-minute recovery.
- **The rule** (`PreheatController.evaluate`, every regulation cycle at its
  start — so the cycle's own state write carries it — and on every change
  of a Home ETA entity):
  - not in charge → `inactive`. Someone home, no presence sensor or none of
    the three entities set (`no_home_eta`) end the trip home too (everything
    reset, `_ENDS_THE_TRIP`); any other reason — a window, a change by hand,
    an Off picked by hand (`off_by_hand`), switched off, summer, nothing
    warmer than Away to restore (a schedule at Away or Frost protection) —
    only stand preheat aside (`_stand_aside`: no latch, no level) and keep
    the trip's start, its cap and its arrival's missing time, so a short
    break can't re-arm the cap (review finding: a window opened and shut
    after the cap gave 4 more hours of "due"). The decision's key includes
    the reason, so the sensor shows it; the thermostat's
    `preheat_inactive_reason` is live;
  - close → the restore target (`close`); nearby → the **30-minute
    temperature** `floor_tenth(restore − recovery)`, never below Away
    (`nearby`; the owner, 25 Oct 2026: aim for 30 min, not aggressively, up
    to 45 is fine, hence the median and the rounding down: the study 19.4,
    not 19.9); otherwise Away (`waiting`). The level is the warmest wanted
    at any time in the last `fall_delay_s` (`_level_now`, the wanted levels
    with their times): a rise at once, a drop only once nothing warmer was
    wanted for the whole delay — on the level, not the temperature, so a
    schedule change while away applies at once (review finding: counting
    from the first drop let close → none → nearby within seconds read
    close, waiting, nearby);
  - heading home: due once `now >= arrival − needed`, `needed = dead time
    + max(0, restore − room) / (rate_factor × rate) + lead` (`due`, the
    restore target). An arrival in the past counts as now; one more than 12 h
    ahead is ignored (and counts as missing). It ends when the arrival has
    been missing for `arrival_grace_s` (the trip is over: `arrival_lost`;
    counted through breaks too), `cap_s` after the trip's first start (`cap`;
    slips, restarts and breaks can't stretch it; no new start until that
    trip is over, `capped`), or when
    the arrival is more than `slip_s` later than the one it started for and
    the room is not due for the new one (`slipped`: no waste, owner's
    decision; due again later starts it again). "Not due" alone never ends
    it: a room that warmed up needs less time and would stop ahead of
    schedule. With no room reading nothing new starts; a started one
    carries on (a slip still ends it);
  - the target is the restore target while due, else the level's.
- **Evidence for the heat-up time** (Step 1, 25 Oct 2026, 37 heat-ups
  18–25 Oct, four rooms, today's learned rates 2.52 / 1.75 / 1.80 / 2.41
  °C/h and dead times 22.3 / 12.7 / 10.2 / 27.9 min): with 0.8 and 5 min,
  34 (92 %) would have started early enough (to within 0.3 °C), typically
  24 min early (−24 … +69). The three late: the living room on 24 and 25
  Oct at 06:00 (within 0.4 °C at 51–53 min of the 81–84 allowed, then heat
  → coast at 19.2–19.4 and a crawl to 19.7: a regulation question), and
  the master bedroom right after airing to 15.8 °C. 1.0 starts rooms 4–8 min
  later (median) and makes three more late. The study starts about 30 min
  early whatever the deficit: its learned dead time alone is most of it
  (watch in the shadow week).
- **The 30-minute recovery** (`RecoveryLearner`, fed by every regulated
  cycle after the regulator, whatever the mode; every other cycle — off,
  summer, no data, the room sensor lost, an error — feeds it an unusable
  one from `_async_regulation_cycle`'s `finally`, `_recovery_fed`): an
  episode starts on a target rise ≥ 0.5 °C that leaves the room ≥ 0.5 °C
  below, from a room less than 0.5 °C (`min_deficit_c`) below the previous
  target (not mid heat-up: 2.18.0 review, preheat's nearby → close during
  its own ramp booked 0.93 °C on a hot radiator for a room that recovers
  0.16 from cold, which lowers the nearby target; the 06:00 steps start
  within 0.1–0.2 of Night), not within 30 min of a window; it is dropped when the target
  changes, a window opens, a cycle is unusable (no fresh reading — a bridged
  one counts as none —, Boost, off, summer), cycles stop for more than 10
  min, or the room comes within `reach_c` (0.1 °C) of the target by its 30
  min (review finding: its rise is capped by the deficit, so it would
  understate the room and make the nearby target too warm); at 30 min
  (interpolated) the rise is kept, the median of the last 10 is used once
  there are 2 (as the auto-tuner's dead time).
  Heat or hold alike: from a 30-minute temperature a room is 0.4–0.8 °C
  short, either side of `heatup_enter_c`. Measured 18–25 Oct: living room
  0.60–0.95 (median 0.77), master 0.30–0.57 (0.43), second 0.50–0.56 (0.54),
  study 0.43–0.65 (0.58); `tests/test_preheat.py` replays four mornings.
- **Changes by hand while nobody is home** (2.12.0, see "Presence"): Away
  or Resume schedule is back to automatic, where preheat works (it decides
  again at once on what was saved for the return); an Off picked by hand
  holds the room off until someone is home (`off_by_hand`); any other change
  is in charge until its limit or until someone is home (`change_by_hand`).
  The 2.11.0 Away held cold (owner, 25 Oct 2026, "an explicit Away must not
  be second-guessed") went on 27 Oct 2026, when the owner asked for Away to
  mean "back to automatic"; Off keeps a room cold now. A 2.11.0 save's
  `held_cold` is ignored, and a decision logged as held cold is not taken
  back. An Away picked at home is not carried: the away action turns it into
  away mode, as before.
- **Shown and logged:** a line per change of decision (`decision.key`: the
  state and the target to 0.1 °C) through `self._log(_LOGGER)` with the
  prefix `preheat (shadow)` (`preheat` in mode on), worded by `describe`
  (what it would heat to, in mode on `live=True`: what it heats to; why,
  the heat-up time's parts, why a heading-home start ended); off to
  inactive and inactive to inactive say nothing. In mode on the decision
  line's label names it (`Away, nobody home, preheat: heading home`,
  `PREHEAT_LABELS`), the thermostat's `preheat_heating_to_c` (live,
  unrecorded) is the target in use, and the card shows `Nobody home ·
  Preheating to 20 °C · ETA 18:42` (the user's language, 12/24-hour choice
  and time zone setting), `Nobody home · Someone close · 20 °C` or `Nobody
  home · Someone nearby · 19.4 °C` from it (`preheatStatus`, card 1.5.0). The Preheat sensor's state
  and attributes are the decision last logged (`LoggedDecision`, fixed until
  the next, one recorder row per decision); the live numbers are the
  thermostat's `preheat_*` attributes, unrecorded
  (`PREHEAT_LIVE_ATTRIBUTES`: the climate entity writes a row every cycle,
  and ten more attributes on it were about 2 MB a day for four rooms). A
  learned recovery is an event line too.
- **Never stops the regulation:** the evaluation, the learner (with their
  log lines and state writes) and the restore catch everything (logged once
  per distinct error, with the traceback; a save that can't be taken back
  starts preheat afresh).
- **Persistence** (`preheat` in the restore-state extra data): the
  controller (latch, the arrival it started for, the trip's start and cap,
  the level and its pending drop, the arrival's missing time), the learner
  and the decision last logged (a reload, which every
  preset temperature change causes, writes no second line). Times from the
  future count as now.
- **Settings** (`TIMING_OPTIONS`, section "Preheat timing"; each one's help
  text is in `strings.json`, the README explains them too): lead 5 min,
  heating rate factor 0.8, arrival slip 20 min, longest preheat 240 min,
  level drop delay 10 min, arrival lost grace 10 min, default 30-minute
  recovery 0.5 °C, default heating rate 1.0 °C/h and start-up delay 20 min
  (until auto-tune has learned them; slow on purpose). Out-of-range or
  non-numeric values keep the default (`config_from_options`). The three
  entities join the entity-gone repairs (warnings) while preheat is not off
  (`PREHEAT_ROLES`).

## Valve look-ahead (2.14.0)

Read this before changing `lookahead.py`, `climate_lookahead.py`,
`LookaheadConfig` or `regulation.lookahead_correction_c`.  Evidence: project
doc `claude/roomstat-valve-lookahead-2026-10-30.md`.

- **The owner's request (30 Oct 2026):** a negative adjustment to the hold
  command, from how fast the valve's own reading falls, starting low and
  learned. An option per room (`valve_lookahead`, off by default) with the
  zone's heating power sensor it learns from (`heating_power_entity_id`,
  Tado's `sensor.<zone>_heating`; the options form refuses the option
  without it, `options_form_errors`). The owner chose it knowing the
  simulation below; holding the release until the slide slows was
  rejected (the room may cool too far). **A regular option since 2.24.0**
  (owner, 9 Nov 2026; it was labelled experimental until then): on in all
  four of the owner's rooms from 2 Nov 2026, **off in all four since 19 Nov
  2026** (owner: "All look ahead should be off."); still off by default,
  its behaviour unchanged.
- **The mechanism (real data, living room, 36 releases 23-30 Oct 2026):** a
  Tado looks ahead on its own reading. Its first answer to a release follows
  push + 13 min × fall (r = 0.85; push alone 0.50; fit: first % = 16 + 38 ×
  (push + 15 × fall per min), R² 0.73; a dynamic P + I + look-ahead fit on
  the heating % series gives 8.5-15 min). Fast slides (≥ 2.5 °C/h) got 5.7
  valve-minutes in the first 10 min against 1.4 for slow ones, and peaked
  +0.29 (median) against +0.15. **But a release's peak does not follow its
  valve-minutes** (r = 0.04), and night releases (no people or sun, reading
  falling 0.9 °C/h) still peak +0.21: most of a top-up's overshoot is the
  7-9-min dead time (no feedback on the room can give less; a derivative
  only sees the rise once the heat is committed), the look-ahead adds at
  most ~0.1 on morning re-fires.
- **What it does:** in hold only, the command is lowered by
  `lookahead_correction_c` = look-ahead × (fall − 0.3 °C/h deadband), at
  most 1.5 °C (`lookahead_deadband_c_per_h`, `lookahead_cap_c`). One-sided:
  a flat, rising or unknown reading changes nothing; heat, coast and stop are
  untouched. The full push is decided on the uncorrected push; the
  integral's saturation check uses the command actually sent
  (`raw − lookahead`), and the lowering is not "saturated". The slope is a
  12-min Theil-Sen (`SlopeEstimator`, 4 samples, 400-s gap) over the
  reading of the TRV entity in use, fed every regulated cycle; a switch of
  entity starts it afresh, a gap over 400 s clears it.
- **Learning (`LookaheadLearner`):** a release is a hold command sent while
  the valve was shut (`_lookahead_valve_shut`: `trv.off`, or the frost
  level as the baseline with no heat setpoint showing; never while a heat
  command of ours may still be on its way, whose stale "off" a cloud zone
  shows for a minute), with the reading's slope known and a heating power
  sensor set. The command booked is the one tried (`_last_attempt_c`, kept
  inside what the valve accepts). Its answer is the first heating power
  report above 0 whose report time is after the command and within
  `observe_s` (8 min): the valve's own (Tado's `time`, 2.19.0,
  `heating_power_valve_ts`), else the state's `last_changed`; cycles that
  skip the look-ahead (room sensor lost, no data, waiting) must not make a
  later report the answer. The release is given up `answer_seen_late_s`
  (240 s) after the window, since a report made within it reaches HA up to
  a poll later (and a reload takes a pending one back within the same). The push is the setpoint the valve first shows after
  the command's own cycle (`note_setpoint(seen_ts=…)`; a cloud zone rounds
  to 0.5 °C: 18.3 → 18.5) minus its reading at the send.
  A report ≥ 98 % (fully open) is not counted; an off or full power sent
  before the answer cancels it (also Roomstat's own off, summer, the
  watchdog: `_lookahead_observe` checks the last attempt). Least squares
  over the last 24 releases, response = a + b × push + d × fall, look-ahead
  = d / b, trusted from 6 releases when 3 of them came on a reading falling
  ≥ 1 °C/h (`min_falling`, `falling_c_per_h`: only those show the
  look-ahead), the fall rates spread ≥ 0.5 °C/h, b ≥ 10 %/°C, |r(push,
  fall)| ≤ 0.9 (with the look-ahead in use the push is lowered on a falling
  reading, so they correlate), the valve's answer per °C of push is known
  to within ± 30 % (`max_push_gain_rel_uncertainty`: the look-ahead is a
  ratio over it, and the delta method understates its error when it is
  not) and the look-ahead's standard error (delta method on the slopes'
  covariance, residuals over n − 3, scaled to one sigma of Student's t for
  those few degrees of freedom: × 1.20 at 6 releases) is ≤ 5 min
  (`max_uncertainty_s`). The study's real releases on 2 Nov (pushes only
  −0.2…+0.9) give 16.5 ± 3.1 min but its answer per °C of push ± 36–56 %
  with a sixth like them: one release with a bigger push makes the fit
  (14.8 ± 2.5 min); in the simulation below the push check changed nothing
  (pushes there spread wider). The value in use starts at 0 and moves half the
  way to a trusted fit per release (`step_frac`; gap under 1 min left
  alone), within 0-20 min. Until 2.18.2: 8 releases, no falling count or
  uncertainty, at most 2 min per release. 2 Nov 2026, the owner asked why
  all four read 0: master 7 releases (one falling, answers scattering about
  20 %), living room and study 5 (the dosed top-ups' trial, removed in
  2.24.0, had replaced the hold there since 31 Oct / 1 Nov), second
  bedroom none (it sits above target, valve shut); the master's next
  release would have made a fit of 5-15 min depending on that
  one answer. On a synthetic Tado (scratch `la_gate/`: 16 + 38 × (push + L
  × fall), 8-12 % noise, the rooms' release mixes, the push lowered by the
  look-ahead in use and rounded to 0.5 °C, 250 runs each) runs that ever
  used ≥ 5 min too much 26 → 13 % (worst 49 → 26 %); releases to within
  3 min of a 13-min valve for good 12 → 11-12 at 8 % noise, 12-13 → 19-20
  at 12 %; ±4 min halved the wrong runs again but was slower. The study's
  five releases already give 16.5 ± 3.1 min. Each release's lesson is an
  activity line (`valve look-ahead: the valve answered 62 % to a push of
  +0.5 on a reading falling 3.0 °C/h → …`).
- **The auto-tuner** gets the look-ahead taken off the command the valve
  holds (`AutotuneSample.lookahead_c`, `_held_lookahead_c`, set with each
  command sent, 0 for an off and on a drift): its demand is the push the
  valve answers. Without it a top-up on a falling reading could read as no
  top-up (demand under `heatup_reheat_demand_c`) and its heat as coast,
  inflating the braking time.
- **Simulated** (scratch `lookahead/sim.py`: the room fitted to seven
  mornings, room rms 0.09-0.14 °C, 30 Oct reproduced: 06:00 18.54 against
  18.55, target in 61 min against 57, the re-fire at +90 against +88; the
  valve reading fitted separately, its slide −1.2…−4.6 °C/h against
  −1.1…−4.6; the Tado fit above; cloud steps, latency, off, 3-min polls;
  the real regulator and learner; 3 plants × 3 outdoor temperatures × 3
  seeds × with and without people and sun, 8 days, metrics from day 4):
  the learner settles at 11-20 min for a 13-min valve (once 8; it learns in
  its own 12-min slope, which lags the valve's instant one) and 2-20 for an
  8.5-min one, and cuts a fast-slide release's first opening 73 → 52 % and
  its valve-minutes in the first 10 min by a quarter, but **the peaks
  after top-ups barely move** (median 0…−0.01, −0.01…−0.03 with a faster
  reading slide; p90 within
  −0.015…+0.002; the worst peak +0.00…+0.02), time below −0.2 rises 52-84
  → 72-124 min/day, below −0.3 0.3-9 → 20-59 min/day, commands +14-27 %,
  heat −0.2…−0.8 %. The simulator's top-ups are
  gentler than the real ones (its peaks about half), so it may understate
  the benefit; the cost (heat later on a cooling room) is mechanistic.
  This matches "tried and dropped: cancelling the Tado's own anticipation"
  under Regulation concepts. Judge it live on the trace sensors.
- **On the entity:** the sensor `valve_lookahead` (minutes in use, only while
  the option is on; attributes: the fit and its uncertainty, releases and
  those on a falling reading with what each needs, the last lesson), the
  thermostat's `valve_lookahead_min` and `valve_lookahead_c` (this cycle's
  lowering, unrecorded), the hold's activity phrase (`0.6 off for its
  reading falling 2.8 °C/h`), the debug line (`, look-ahead -0.62` and the
  reading's slope), diagnostics. **Reset auto-tune** forgets it too. The
  learner rides along in the restore-state extra data (`lookahead`, with
  the TRV it was learned on: another valve starts afresh), with the
  reading's slope samples (taken back under the SlopeEstimator's own
  rules) and the look-ahead taken off the command the valve holds (taken
  back only with that command, `CommandRecord`): a reload, which every
  preset temperature change causes, neither sends an unlowered hold on a
  still-sliding reading nor understates the tuner's demand. The off
  baseline (`_note_trv_holds_off`, `_async_send_off_to_tado`) zeroes the
  held look-ahead. With the option
  on and no heating sensor (a repair can remove it) a warning at start; the
  look-ahead then stays where it is. The heating sensor joins the
  entity-gone repairs (warning) whenever it is set (2.24.0; before, only
  while the look-ahead or dosed top-ups were on): the lost-off check and
  the out-of-band evidence read it with the look-ahead off too, and would
  quietly stop without it.
- **Never stops the regulation:** every step catches everything, logs once
  with the traceback, and switches the look-ahead off for the session
  (`lookahead_active`).

## Auto-tune

Read this before changing `autotune.py` or `AutotuneConfig`.

- The radiator keeps heating after its demand turns negative (the "coast").
  The demand crosses zero at the `coast` command, so the measured coast is
  the radiator's own (about 0–20 min, short where warm radiator air reaches
  the sensor; 30–60 min under the old weak PI, when the TRV's integrator
  unwound slowly), and Td, the heat-up lead, is learned from it. A demand ≥
  `heatup_reheat_demand_c` after the crossing (a top-up, e.g. the hold
  picking up a shortfall) ends the episode: counting the top-up as coast
  inflated Td, which ended the next heat-up earlier, needing another top-up
  (a loop the simulator showed: Td 28 → 44 min in five days).
- Kp bounds (`kp_min`/`kp_max` 0.5–8, and 0.25–2× the configured value)
  are for the hold gain. In practice Kp only moves down, and since 2.27.2
  only in an emergency (a large swing the integral cycled with, below): it
  moves up only on stalls with no braking time set.
- **The hold's swing thresholds follow the hold's band** (2.20.0,
  `AutotuneConfig.band_widening_c` / `band_middle_c`): an oscillation is a
  swing beyond `osc_amplitude_c` (±0.15) plus however much the band is
  wider than `osc_band_ref_c` (0.1) each side, the emergency line moves by
  the same, and a lasting offset is measured from the band's middle (a
  band of 0.1 over and 0.3 under sits 0.1 under by design). A narrower band
  keeps the stock thresholds. Changing the band drops the hold window being
  gathered (`set_hold_band`; judged with a narrower band's thresholds, a
  wider band's swings would read as an oscillation); heat-ups stay. The
  stop-to-release cycle is the band's own swing, not a gain problem: with
  the stock thresholds a ±0.2 band cut the generic living room's Ki to its
  floor in the simulator (see the `stop` mode above).
- **A swing is the gains' only when the integral swung with it** (2.27.2,
  `AutotuneSample.integral_c` = `RegulationState.integral_c` after each
  cycle, `analyse_hold` → `HoldMetrics.swinging` / `integral_swing_c`,
  `osc_integral_swing_c` 0.2 °C). A swing's shape (≥ 3 half-cycles beyond
  the band-widened ±0.15 around the mean, heating in the buffer, not slower
  than 12 h) is `swinging`; `oscillating` (a cut) needs also the
  integral's swing per cycle between the first and last crossing, the
  lesser of its total rise and its total fall over the full cycles
  (`_integral_swing`), ≥ 0.2. In a gain limit cycle the integral is the
  state that cycles: it winds up while the room is under, opens the valve
  wide, and drains in the overshoot (the deadband decay), every cycle. The
  lesser of rise and fall, not the range or the climb: a rise that stays
  (16 Nov 2026 19:14–19:54, living room 0.25 under, the integral 0.23 →
  0.42, which a climb would count 0.19 a cycle) or a drain that stays (the
  decay in an overshoot people made, then a slow rebuild at Ki 0.00036,
  which a range would count) is the integral doing its job. A swing
  without it is the hold's stop/release cycle: logged (`hold: swing ±0.23
  °C, period 79 min → the integral held steady (0.01 °C a cycle, needs
  0.20): the stop/release cycle, not the gains: no cut`), the window
  cleared as after an oscillation, the Ki vote reset, no cut, no
  emergency, and no rollback of a change on trial (`ref_osc` and the
  rollback look at `oscillating`). An integral cycle cuts Ki (×0.7)
  whatever its period (`the integral swung with it (0.62 °C a cycle): less
  Ki (×0.7)`): the old split, a period under 6 θ is Kp's, used θ = 15 min
  where none was learned (the living room's 78-min swing read fast, the
  97-min one slow). An emergency (amplitude ≥ 0.3 + widening) still cuts
  both, for an integral cycle only. A caller that does not tell the
  integral (None; a save's `HoldMetrics` without `swinging` reads its
  `oscillating` as the shape, `swung`) is judged as before 2.27.2, the
  period split included. Hold windows are not saved, so nothing migrates.
  Evidence, living room (Kp 2.0–2.5, Ki 0.00036, band 0.1/0.2 on 12 Nov,
  0.1/0.1 after): 12 Nov 19:19 `oscillation ±0.28 °C, period 69 min → a
  fast swing: less Kp` 2.5 → 2.12; 17 Nov 00:21 ±0.23, 78 min, Kp 2.0 →
  1.7; 06:21 ±0.26, 97 min, `a slow swing: less Ki` 0.00036 → 0.00025, with
  no way back up (a cut is gentler, accepted at once). In those windows
  the room was in stop 67–76 % of the time, the valve open 20–27 % (at
  most 54–58 %), every peak (+0.2…+0.35) came in stop with the valve at
  0 %, the lows were 0.05–0.24 under, the mean −0.07…−0.09 (so "0.15 from
  the mean" was 0.06 under the target on that side), and the integral
  moved 0.03 / 0.01 / 0.01 °C a cycle. The cycle: released about 0.05
  under, a 13–33 min hold at 26–58 %, a stop on its forecast near the
  target, the room carried over by the radiator and people (CO2 1060–1105
  ppm) with the valve shut, a slow fall to the release line. The review's
  night swing was 0.26–0.30 at Kp 1.5, 2.0 and 1.7 alike. Replayed minute by
  minute through `observe` (recorder room error, the zone's setpoint and
  the valve's reading for the demand, the integral from the decision
  lines, restarts clearing the hold window; scratch `review_1119/
  tuner_fix/`): 2.27.1 makes the three cuts at 19:18, 00:19 and 06:19
  (±0.29 / 0.23 / 0.26, 69 / 79 / 97 min), 2.27.2 none. Every 3-h window
  12–19 Nov (30-min steps, steady target, heating ≥ 20 %): living room 87,
  2.27.1 flags 16 (one ±0.40 in the sun, 16 Nov 15:00, at emergency size),
  2.27.2 none; study 22, second bedroom 5, master bedroom 22 (from 14 Nov):
  none swung. The largest integral swing in any recorded swing is 0.09 a
  cycle (12 Nov 19:00). No recorded window in any room looks like a gain
  cycle. Simulated (`plant_sim`; the generic living and slow rooms on the
  measured Tado controller, `TADO_V3`, the two fitted rooms, and
  `test_calms_an_oscillating_room`'s room, whose valve opens fully at +0.7
  over its reading; outdoor 0–5 or 8–12 °C day to day, the daily
  schedule, people on alternate evenings at +0.2–0.6 °C/h, 14 days, two
  seeds, from day 4, 180 s / 0.3 °C; starts Kp 4 / Ki 0.001, Ki 0.01, Kp
  8; scratch `review_1119/tuner_fix/study.py`):
  - the fitted rooms: identical in every metric (no swing reached a cut);
  - generic living: 2.27.1 cut 7–11 times a pair of seeds in the cold (0–2
    mild), 2.27.2 never; hold RMS ±0.004, commands ±5 a day;
  - generic slow: 2.27.1 cut 18–28 times in the cold, 6–23 mild, Ki to its
    floor (0.00005) from stock, Kp to 1.1–1.5 in mild weather; 2.27.2 0–1.
    Cold: time > 0.2 under 28 → 15 %, 20 → 14 %, 20 → 12 % (by start), RMS
    0.210 → 0.172, 0.178 → 0.162, 0.176 → 0.149, commands +8–15 a day.
    Mild from stock: under 18.6 → 5.9 %, over 7.5 → 14.6 %, RMS 0.208 →
    0.252 (Kp 4 instead of the cut 1.1–1.5 takes the people evenings over);
  - the test's room (a valve fully open on a small push): from stock, cold,
    RMS 0.207 → 0.265, over 19 → 39 %; elsewhere ±0.005.

  Flat 20 °C at 0 °C (scratch `calmstudy.py`), from Ki 0.01: the test's
  room calmed as before (RMS days 5–9 0.21–0.22 → 0.22–0.23, untuned 0.35;
  Ki → 0.00058 both), the plain-PI valve room (`LIVING` in the tests) 0.15
  both (untuned 0.21; Ki → 0.0008–0.0012, 2.27.1 0.00058). From Kp 8 / Ki
  0.003: the plain-PI room 0.155 both; the test's room 0.23 → 0.30
  (untuned 0.35; Kp 8 → 5.8 against 3.0). **The limit:** a swing the
  proportional push makes (a valve that opens fully on a small push, so a
  bigger Kp fills the radiator more before the stop) leaves the integral
  steady, and the tuner, which does not know the valve's opening, cannot
  tell it from the stop/release cycle: in the test's room at Ki 0.0005,
  Kp 8 holds 0.31 RMS, Kp 2 0.21. In the four Tado rooms a lower Kp never
  helped (equal or worse at every Ki tried), Tado valves throttle at +1…+3
  (see "The Tado needs strong signals"), and live the swing did not follow
  Kp. `test_calms_an_oscillating_room` now ends at Kp 2.09 (2.27.1: one
  more emergency cut on a ±0.31 swing whose integral moved 0.14 a cycle,
  1.77), swing 0.65 against 0.63 (untuned 0.82).
  Rejected: (a) not counting a peak reached in stop or with the valve shut
  (the review's first idea): the test room's integral cycle peaks in stop
  with the valve shut too (its overshoot is the radiator's coast after a
  hold that opened the valve wide), and the live rises began in hold; (b)
  judging the swing against the band (under the release line and over the
  stop line by a margin): a genuine integral cycle here is one-sided as
  well (−0.6 / +0.15 in the test's room: the release and the heat-up keep
  it from going deep under), so it would be missed; (c) the integral's
  range or climb per cycle: a sag's rebuild (above, 0.19 a cycle) and a
  drain after people overshoot; its swing relative to the P push ((1 + Kp)
  × the deepest under): estimated, a 40-min 0.25-under sag at the master
  bedroom's Ki 0.00084 scores as a Ki 0.0012 cycle does (0.57 / 0.56); (d) letting cuts relax back after clean
  windows: with the false alarms gone a cut rests on a cycle, relaxing
  would re-propose it (hunting) through a new "more heat" path, and the
  existing Ki vote (≥ 0.15 under, ≤ 1 half-cycle, two windows) stays.
  The 0.2: live at most 0.09; in the test's room the integral cycles
  1.1–1.75 a cycle at Ki 0.01, 0.62 at 0.0049, 0.45 at 0.0034, 0.28 at
  0.0012, and 0.12–0.24 once calmed at its Ki floor (four seeds: 0.15
  calms them the same, 0.25 one seed less, 0.3 leaves three at Ki 0.0012,
  their swing days 5–7 0.72–0.75 against 0.65–0.76 at 0.2). Cuts already made by the false alarm are not undone (the
  owner restores the living room by hand).
- **A swing is judged over the last 6 h** (2.27.5, `hold_buffer_s` 24 h →
  6 h; owner, 22 Nov 2026: "Fix 1 & 2"). A hold window is judged every 3 h,
  and one that ends in "no change" is not cleared, so while the target
  stands its samples ran on for up to 24 h. 22 Nov 2026 03:20, living room
  (Kp 2.2, Ki 0.00046, band 0.1/0.1, one target 21.0 day and night):
  `hold: oscillation ±0.39 °C, period 318 min → the integral swung with it
  (0.27 °C a cycle): less Ki (×0.7); a large swing: emergency cut of Kp and
  Ki; changed Kp 2.20→1.87, Ki 0.00046→0.00032`, then 06:20 `no
  oscillation … changed Ki 0.00032→0.00023`. The buffer reached back to
  21 Nov 18:20; its crossings were people at 21:29 (+0.54, the valve shut,
  CO2 1,055 → 1,333 ppm; the deadband decay took the integral +0.29 →
  +0.03), the rebuild over 4 h (0.14 under at 01:40) and an ordinary top-up
  (+0.37 at 02:44, 81 % before): one people-driven drain and its rebuild,
  read as the integral swinging. Replayed through `observe` from the
  recorder and the decision lines (`tests/fixtures/hold_window_living_2026_11_22.json`,
  the integral carried between holds with the deadband decay): 24 h as
  live (3 half-cycles, ±0.39, 318 min, 0.27); 6 h from 21:20, 2
  half-cycles, no swing. **The number:** every buffer from 7.5 h up flags
  that night, 7.25 h and less do not, so 8 h would not have fixed it;
  three crossings take one and a half periods after the first excursion,
  so 6 h holds them for a cycle up to 3.5 h wherever the window starts,
  4.5 h in about half the windows (they slide every 3 h), 6 h never.
  plant_sim's integral-driven cycles (untuned, flat 20 °C, Kp 4, Ki
  0.001–0.01; scratch `review_1122/tuner_window/characterize*.py`): the
  oscillating test room 2.4–3.0 h at 0 °C, 3.4–4.4 h at 8 °C, the integral
  0.16–1.8 °C a cycle; slower variants of it (slower radiator or room)
  4–7 h, mostly under the 20 % heating bar; none in the four Tado rooms
  at any Ki to 0.01 (the fitted ones do not swing; the generic ones'
  swing is the stop/release cycle, as large at every Ki, its integral
  under 0.2 a cycle but at Ki 0.01 in the generic slow room, 0.22, which
  24 h flagged in 14 of 24 windows and 6 h in 1). **The price:** the
  coarse-sensor variant (0.1 °C, 30 or 300 s) with the 20-min release
  look-ahead (2.20's, an option) cycles in 5.6–6.8 h, the integral 0.4–1.1
  a cycle: 24 h calmed
  it (swing 0.86 → 0.47, 1.05 → 0.52, Ki 0.01 → 0.00058), 6 h leaves it as
  untuned (8 h 0.57/0.63, 10 h as 24 h); on the stock 10 min it is never
  judged at any buffer (`test_coarse_sensor_oscillation_is_slower_than_the_buffer`).
  `osc_max_period_s` (12 h) is gone: three crossings inside the buffer
  bound the period counted, and `analyse_hold` itself judges only the last
  `hold_buffer_s` of what it is given (the tracker keeps no more). Hold
  windows are not saved (a restart starts a new one), so nothing migrates;
  the living room's cut stays until the owner re-enters the gains.
  **The 06:20 step is intended:** the integral verdict trims Ki ×0.7 and
  the emergency, anchored to the values in use, ×0.7 again (×0.49), and a
  change moves Ki one `ki_step_down` (×0.7) towards its target; the rest
  came with the next window's `_maybe_update`, a gentler change, at the
  3-h `min_interval_down_s`, whatever that window showed. Rejected: (a)
  an emergency that cuts each gain once (no double Ki trim, no follow-on
  step): in `test_calms_an_oscillating_room`'s room (seeds 3, 7, 11) Ki
  ended 0.0049 / 0.00058 / 0.0034 against 0.00058 in all three, the swing
  days 5–7 0.84 / 0.79 / 0.83 against 0.65 / 0.75 / 0.76 (untuned 0.82):
  the double cut is what calms an integral-heavy room within a week (the
  first cut is also already taken back when a trial is rolled back, which
  re-anchors the trims; left as it is); (b) 8 h (above); (c) clearing the
  window after every verdict (a 3-h buffer: nothing slower than about 2
  h); (d) two
  integral cycles (five half-cycles, or two flagged windows in a row)
  before a cut, with a longer buffer: a 6-h cycle then needs 12–18 h, where
  pieced-together days come back, and it is a new rule the owner did not
  ask for. Simulated (`plant_sim`, 14 days, seeds 3 and 7, metrics from
  day 4; generic living and slow, the two fitted rooms, the oscillating
  test room; mild 8–12 and cold 0–5 °C day to day; one target all day
  (20.0) and the daily schedule; people every evening, +0.3–0.6 °C/h for
  1–2 h from 18:30–21:00; from Kp 4 / Ki 0.001, Ki 0.01 and Kp 8; 180 s /
  0.3 °C; scratch `review_1122/tuner_window/study.py`), 2.27.4 → 2.27.5:
  - the fitted rooms: identical in every run; the daily schedule:
    identical but for the generic slow room (cuts 8 → 7, cold from Kp 8);
  - one target all day: cuts in the generic living room 19 → 6
    (emergencies 5 → 0), hold RMS 0.146 → 0.135, over 14.3 → 12.7 %;
    generic slow 45 → 21 (27 → 7), RMS 0.174 → 0.156, under 10.6 → 7.7 %,
    over 11.8 → 10.1 %, commands 121 → 127 a day; from Ki 0.01 the generic
    slow room keeps Ki 0.0049 (2.27.4: 0.00058), RMS 0.156 → 0.131 cold,
    under 11.4 → 5.9 %, and the generic living room mild RMS 0.197 →
    0.149, over 26 → 15 %;
  - worse: generic living mild from Kp 8 RMS 0.179 → 0.182, over 18.2 →
    20.8 %; generic slow cold from Kp 8 0.120 → 0.125; generic slow, one
    target, 4–10 more commands a day in four of its six cases;
  - still cut: in the generic slow room with people the 6 h still holds an
    evening's drain and rebuild now and then (cold from stock, 8 cuts, 2
    emergencies, Ki 0.001 → 0.00017; none without people), and the lower
    Kp then leaves the integral swinging 0.16–0.24 a cycle, cut again;
  - the oscillating test room: 7 → 6 cuts, RMS equal (from Ki 0.01 at 180
    s / 0.3 its windows seldom reach the 20 % heating bar, 0–1 judged in
    14 days); in its own test (60 s / 0.1, seeds 3, 7, 11) calmed exactly
    as before (Kp 2.09, Ki 0.00058, swing days 5–7 0.65 / 0.75 / 0.76).
- The tuner learns only from everyday episodes, never from test signals:
  - **heat-ups** (setpoint step ≥ 0.5 °C with the room ≥ 0.4 °C below) give
    the dead time θ (tangent method), the heating rate, the coast and the
    overshoot. θ and the rate need a rise ≥ 0.6 °C (`theta_min_step_c`,
    `rate_min_step_c`): with 0.8, mild nights (living room, 15 Oct 2026:
    0.75 °C to climb) never gave a θ, so the SIMC Ki never came. Simulated
    (four rooms, five outdoor temperatures): no change in 23 of 24 cases;
    the generic living room at 15 °C went 0.061 → 0.033 °C RMS (its learned
    θ brings the SIMC Ki, 0.003 → 0.0005). Tried and dropped (Oct 2026):
    judging swinging hold windows that heated < 20 % of the time — it calms
    badly swinging rooms (0.31 → 0.14 °C RMS) but made moderately swinging
    ones worse (up to +0.03 °C RMS);
  - **holds** (steady setpoint, valve actually heating) give offset and
    oscillation. "Actually heating" is `hold_min_heating_fraction` (20 %
    of the 3-h window): on a mild day the owner's rooms heat 4–7 % of the
    time and the tuner stands back, by design (see "tried and dropped"
    above). Since the stop is released only 0.1 °C under the target
    (2.7.1), a badly set room swings with the valve shut most of the time
    too, so it is only calmed on cold days (`test_calms_an_oscillating_room`
    runs at 0 °C: 21 % heating, Ki 0.01 → 0.0006 in a week; at 12 °C, 7 %
    and nothing happens). Since 2.27.2 a swing cuts only when the integral
    swung with it (above).

  Heat-ups cut short by the schedule are kept when they carry enough
  information. **No episode starts within `window_settle_s` (30 min) of a
  window** (open, or in its close delay; `AutotuneSample.window`, the time
  is persisted with the episode): heating resuming after a window used to
  count as a heat-up (`resumed`), but the room's rise is its own recovery.
  18 Oct 2026, living room: the 10 min after a close gave a heating rate
  of 3.73 °C/h (real 1.4–2.2), a 5-min "coast" and an overshoot of −1.16
  (one stall vote); the study's episode would have booked its 45-min
  recovery as coast. Resuming after presence-away, summer or off still
  counts: there the room really cooled — but only when the target was at
  least `heatup_min_step_c` lower meanwhile (2.18.0, `resumed_heatup`;
  review: preheat in mode on heats the room while away, so on arrival it
  is mid-ramp on a hot radiator at the same target, and the rest of that
  ramp booked dead times of 16–21 min for a room of 27, which preheat then
  starts later on; a Boost ends the same way). A gap (restart, a valve
  that dropped off) resumes as before.

  **A heat-up's step is measured from the last target that stood**
  (2.24.2, `_step_reference`, `heatup_step_settle_s` = `MANUAL_SETTLE_S`,
  15 s): a target taken back within that time is skipped, for the step
  and for heating that resumes (`resumed_heatup`). Off (no target) is a
  target too: Off that stood and heating back is a heat-up, Off taken back
  in seconds is not. The step is still judged only on the cycle where the
  target moved; the target held, since when, and the one that stood ride
  along in `episode` (`sp_held`, `sp_held_since`, `sp_settled`; a save
  from before takes its last target as one that stood). 10 Nov 2026
  15:01, study: 15.5 °C by hand and Resume schedule 3 s later, the room
  0.48 under Comfort 20.0 on a radiator still hot from preheat, read as a
  step 15.5 → 20.0 and booked as a heat-up (no dead time, a 20.5-min coast,
  +0.15). As the fifth kept, it pushed out one with an 8.9-min dead time;
  with 8.5 and 7 Nov's 28.6 left, the dead time went 18.5 min, the heating
  rate 1.76 → 1.42 °C/h, Ki 0.00068 → 0.00048 towards a SIMC 0.00032, and
  preheat started the study with a 19-min start-up on 11 Nov. A target
  that stood 20 s still counts (Frost, then Comfort 20 s later).
  Replayed in `tests/test_heatup_start.py`, also through the entity.
  Not done: keeping heat-ups after hours off out of the dead time (the
  11 Nov review's option): the study's 4 Nov one measured 8.2–8.9 min
  like its mornings, and its 28.6 was the measuring error below; the
  master's after-off dead times (43–46 min, measured before the stop) are
  real and stay.

  **A heat-up is measured only up to its own first peak** (2.9.2,
  `_coast_end`). Once the room, having risen, has stalled after the stop
  (10-min slope ≤ `coast_stall_c_per_h`, 0.1 °C/h) and then rises again
  (≥ `rate_min_c_per_h`, 0.2 °C/h), the new rise is not this radiator: the
  peak, overshoot, coast and the dead-time tangent end where it began
  (`HeatupMetrics.later_rise_c`, shown in the status). A coast that just
  creeps on is kept whole, and a stall before the room was seen rising
  (inside the dead time) is not one. Only the shape is used, no CO2 or
  presence. Evidence, living room: 23 Oct (on target at 07:05, people from
  07:40 took it to 20.35: booked +0.35, coast 20 min) and 24 Oct lunch
  (stalled at 19.97, guests took it to 20.49: +0.48, coast 33 min, θ 46 min)
  raised Td 7.9 → 13.1 min and cut the SIMC Ki 0.00056 → 0.0003 (θ median
  22 min); on 25 Oct the morning heat-up stopped 0.74 short and peaked
  −0.35. Replayed 21–25 Oct: those two become +0.05 / −0.02 with 11-min
  coasts and θ 12 / 10.5 min, the five others are unchanged, and the
  learned Td is 7.6 instead of 13.2 min, Ki 0.00045 instead of 0.0003.
  Simulator (four rooms, 5 and 11 °C, two seeds, heat-ups at 06:00 and
  12:00): empty rooms unchanged (hold RMS 0.060, commands, no rollbacks);
  with +0.8 °C/h of people after each heat-up, rollbacks 18 → 4, hold RMS
  0.144 → 0.140, lowest heat-up peak −0.68 → −0.63, highest +0.02. Stored
  episodes are kept on the update (owner's decision: no learning reset);
  the two bad ones roll out of the 5-episode history. Not handled: people
  in the room *during* a heat-up steepen its rise, so the exit predicts too
  much coast (25 Oct: 3.3 °C/h at the exit against about 2.5 on empty
  mornings).

  **…also where the rise speeds up again without a full stall** (2.23.2,
  `_coast_end`, `coast_slow_frac` 0.5, `coast_rebound_c_per_h` 0.3): once
  the rise since the stop has slowed to half the fastest it was since
  (judged on 10-min windows wholly after the stop, since the radiator's
  heat and air may speed it up for a few minutes first), a window 0.3 °C/h
  faster than the slowest since (and ≥ `rate_min_c_per_h`) ends the coast
  at that slowest point. 4 Nov 2026, second bedroom: stopped at 22:05
  rising 0.2 °C/h, 0.4 for 10 min, 0.1 at 22:20, then 0.7, 1.0, 2.1,
  2.5 °C/h by 22:35 with the valve shut and its own reading falling:
  booked as a 133-min coast and +0.36 (the coast is the rise after the
  stop over the rise rate at it, 0.5 ÷ 0.225 °C/h), it took the braking
  time 26.4 → 39.7 min, its trim to 1.15. Now −0.07, the later rise
  +0.43 shown, not counted. 7 Nov, master bedroom: 0.1 → 0.4–0.5 °C/h
  30–48 min after the stop, booked 26 min and +0.08, now 18 min and 0.00.
  **A coast longer than any radiator's is not counted**
  (`HeatupMetrics.coast_not_radiator`, `analyse_heatup`): over `td_max_s`
  (45 min; once the valve shuts a radiator's output only falls, its
  fitted time constant 30–35 min) the rise had another source, so the
  coast and the overshoot are dropped; the episode line adds `rose +0.71
  °C after the stop, longer than any radiator's coast` and the verdict
  reads `not the radiator's rise: no coast or overshoot counted`. **Its
  dead time and heating rate are measured only up to the stop** (2.24.2;
  2.23.2 kept them as measured up to the peak, which for such a heat-up
  is in the room's own creep): otherwise the steepest 10-min rise may
  lie after the stop (often rightly: the radiator is full; the study's
  6 Nov steepest window ended 10 min after it). 7 Nov, study: after
  7.75 h off, a 70-min heat-up stopped at 16:27 rising 0.8 °C/h and the
  room crept on +0.71 for 100 min (51 min); its steepest window ended
  31 min after the stop and gave 28.1 min and 1.08 °C/h (live 28.6),
  up to the stop 15.5 min and 0.96 °C/h. Replayed on all 29 heat-ups the four rooms'
  tuners judged 1–9 Nov (`tests/fixtures/heatups_2026_11.json`, rebuilt
  from the recorded activity, room-error and command data): those three
  change, nothing else (the second bedroom's own 1.9 → 3.2 °C/h speed-up
  right after its 2 Nov stop is kept). **Older saves are re-checked
  once** (`coast_rules` 2 in the save, `_recheck_coasts`): the stored
  heat-ups keep only their results, so only the radiator bound applies
  to them. A dropped overshoot that had voted for more braking takes its
  trim step back (÷ 1.15, never under 1.0), and a braking time more than
  the 2-min dead-band above what the other heat-ups give goes down to it
  at once, not on trial, and so does one in the values a rollback would
  restore (the last good values, a trial's fallback; a change on trial
  stays on trial). Each change is
  an activity line after the start line (`take_load_notes`, with the
  heat-up's local time from `local_day_hhmm`: the journal's entries from
  a load count as old). The 9 Nov 2026 states: second bedroom 39.7 → 31.4
  min (trim 1.0); the study's 7 Nov heat-up (59 min, +0.80 in its save)
  dropped, its 17.8 min kept (16.2 is inside the dead-band); master
  bedroom and living room unchanged. The master's stored 7 Nov heat-up
  can't be re-measured (no readings): measured now it would give 13.8,
  also inside the dead-band of its 15.7, so it stays until heat-ups
  measured under the new rules replace it. **`coast_rules` 3** (2.24.2,
  `_recheck_rise_after_coast`): a stored heat-up whose coast was not the
  radiator's loses its dead time and heating rate (where they were
  measured is not saved), with an activity line for each and one for the
  model (`dead time 18.5 min→not known until 2 heat-ups give one;
  heating rate 1.42→1.76 °C/h`, the study's 12 Nov save,
  `tests/fixtures/autotune_study_2026_11_12.json`). Only the model moves:
  Kp, Ki and the braking time in use follow at the tuner's own pace (the
  study's Ki target becomes its configured 0.00057 × 1.04, a raise on
  trial). The study then needs two heat-ups with a dead time (the next
  pushes out 6 Nov's 8.5 min); meanwhile preheat uses its own start-up
  delay (20 min). Of the four rooms' saves on 12 Nov only the study's
  has such a heat-up; the 9 Nov saves (`heatups_2026_11.json`) also lose
  the second bedroom's 4 Nov 2.43 °C/h, the room's jump with the valve
  shut. A changed braking time's
  verdict names its basis (`…; the braking time follows the learned
  coast, 31.4 min × 1.00`): on 7 Nov "vote 1 of 2 for a little less
  braking; changed braking 26.4→39.7 min" read as a contradiction.
  Simulated (`plant_sim`, the four rooms, 40 days, the daily schedule,
  people on half the heat-ups at +0.5–1.0 °C/h for 45–120 min from 15–75
  min in, outdoor 5–13 °C or −2–6 °C day to day, six seeds, from day 7;
  scratch `coast2232/`), 2.23.1 → 2.23.2:
  - empty rooms: identical in every metric (generic living and slow,
    three seeds, braking 9.6 / 9.4 min): an empty heat-up's coast is
    never cut;
  - the fitted rooms: braking −0.7…+0.1 min, peaks ±0.01, commands
    −0.5…0 a day;
  - the generic rooms in the cold: within ±0.02 (generic living braking
    24.8 → 23.7 min);
  - the generic rooms in mild weather brake less. Braking 32.9 → 24.1 min
    (generic living) and 25.6 → 22.1 (generic slow), the target reached
    27 / 7 min sooner, rollbacks 6.5 → 4.5 / 5.3 → 4.5, empty heat-ups'
    own first peaks less short (one seed: −0.46 → −0.33). But heat-ups
    with people peak hotter: +0.50 → +0.63 / +0.25 → +0.29 (the window's
    highest reading, top-ups included), above +0.3 34 → 40 % / 20 → 22 %.

  That last trade-off is the radiator bound's, not the speed-up rule's
  (without the speed-up rule: +0.60 / +0.29). People booked as coast had
  pushed the braking time to 2.5–3.5 times the radiator's own (33 against
  9.6 min empty), braking every heat-up for them. The bound is what
  undoes the second bedroom's 133-min coast. This is the 2.13.0 oracle's
  trade-off in part (see `_td_step` below: ignoring heat-ups with people
  left nothing braking for them).
- **A heat-up the hold ran, never at full power, teaches nothing**
  (2.27.1, `AutotuneSample.full_power`, `_HeatupTracker.ran_full` /
  `ran_held`, `HeatupMetrics.full_power`, `_on_hold_run_heatup`). Each
  regulated cycle tells the tuner whether its command was full power: mode
  heat, or a hold's full push (`result.mode == MODE_HEAT or
  result.full_push`, `climate_regulation._feed_autotune`; `plant_sim`
  likewise). An episode none of whose cycles was (the cycle a re-heat ends
  it on is not its own) is logged with what it measured and nothing of it
  is kept: no trim vote, no place among the `history_len` heat-ups (it
  pushed full-power ones out), no dead time or heating rate for SIMC or
  preheat, not counted in a change's trial. The activity line reads
  `Auto-tune: heat-up from 0.43 below, run by the hold: overshoot +0.45
  °C, coast 16 min → never at full power, so not the radiator's coast,
  overshoot or heating rate: nothing counted; no change: …`. Why: the
  braking time is a full radiator's coast after full power (the heat-up
  exit and the full push's exit end on it); a hold modulates the valve
  and ends on the stop's forecast, often while the rise is still speeding
  up, so its coast (rise after the stop ÷ the rise at it) and overshoot
  measure the hold, the stop and the room, and its small rise at part
  output is not the heating rate or dead time preheat plans a full
  heat-up with. A full push (push ≥ `hold_push_c`) fills the radiator and
  ends on the heat-up exit: it counts, from any deficit (and stays on a
  gain change, `_restart_gains`). A caller that says nothing
  (`full_power` None, the tests' old samples) is taken as full power, as
  before. Evidence: 15 Nov 2026, living room (Kp 2.0, Ki 0.00036): Frost
  protection by hand 17:42–18:26, back to 20.9 with the room 0.43 under;
  the hold pushed +1.4 over the valve's reading (17.0 on the half-degree
  zone; 100 % for 14 min, then 77, 47, 34, 11 %), the stop came at 18:44
  rising 1.3 °C/h (the decision's 15-min slope) while the rise was still
  speeding up (1.8, 2.4, 2.5 °C/h after), and the room went to 21.36 at
  19:18 with people in all evening (CO2 960–1040 ppm, steady, as before
  the Frost spell): booked as +0.45 and a 16-min coast, a ×1.15 vote, the
  braking time 16.4 → 21.3 min (coast 16.1 × 1.32), the heat-up pushing
  out a full-power one. Classified (`tests/fixtures/heatups_2026_11.json`,
  1–9 Nov, and the four rooms' activity logs, 9–16 Nov): 12 of 46 judged
  heat-ups were the hold's, all from 0.43–0.75 under with a peak demand
  of 1.3–2.4 °C (full power: 8.1–13.6). Overshoot median +0.14 (n 8)
  against −0.07 (n 15) at full power; coast against the same room's
  full-power median: living room 19.5 and 16 min against 7.3, study 18.7
  and 21 against 12.4, but second bedroom 11–23 (median 18) against 26,
  master 4 and 7 against 8, so noise both ways rather than one bias; dead
  times 15.7 (living, its full-power ones 6.4–10.7) and 16.8 (second);
  heating rates 0.8 (living, against 1.8–3.0) and 3.2 °C/h (second,
  against 0.9–1.4). What they did: the living room's 15 Nov ×1.15 and
  16.4 → 21.3 min; ×0.9 "less braking" trims from −0.15 landings in the
  master bedroom (13 Nov) and the second bedroom (9 Nov); the second
  bedroom's 15 Nov one (9.6 min, 1.75 °C/h) in its dead time and rate.
  Rejected: (a) excluding every episode that started under 0.8 (the old
  `_restart_gains` test): a full push from 0.6 is a radiator episode, and
  one from 0.8 or more the regulator held (rising fast enough that the
  heat-up exit was already met) is not; the tuner is told how each cycle
  ran instead of guessing from the start; (b) excluding only episodes
  after Frost or Off: the master's and second bedroom's came from ordinary
  0.5–0.75 schedule steps; (c) weighting them: they measure a different
  quantity, no weight makes them a radiator's coast; (d) keeping their
  overshoot as a "more braking" vote only (the stop does use max(10 min,
  Td)): a longer braking time stops every full-power heat-up early for a
  stop whose overshoot here came from a short push still accelerating
  and from people, and a ×0.9 from their short landings is as wrong the
  other way. The hold's own gains are judged on hold windows, unchanged.
  **`coast_rules` 4** (`_recheck_hold_run`): a save from before has no
  record of how its heat-ups ran; one that started under
  `full_power_step_c` with its peak demand in the first 15 min
  (`demand0_c`) under `full_power_demand_c` (2.5, = `hold_push_c`, a test
  keeps them equal; `inferred_full_power`) is dropped once, with an
  activity line, and the ×1.15 its overshoot voted for (> target + 0.1) is
  taken back (÷ 1.15, never under 1.0, as `_recheck_radiator_bound`); the
  braking time comes down by at most what the target itself fell
  (`_lower_braking_to_model(max_drop_s=…)`, also the trial's fallback and
  the last good values), so one above its target for another reason (a
  smoothed step towards less braking, on trial) carries on at the tuner's
  pace. A heat-up in progress saved before (no `ran_full` / `ran_held` /
  `told_from_start`) is judged the same way at its end unless a cycle
  since shows full power. Not repaired: a ×0.9 a hold-run landing voted for
  (it needs two votes and which cast them is not saved; it leans towards
  a later stop, which the next full-power landings vote on), a
  vote still counted, a full push that began after its first 15 min (read
  as the hold's). The live saves of 16 Nov 2026: living room 21.3 → 16.4
  min (trim 1.32 → 1.15, coast 16.1 → 14.2 min: 7 Nov's cut-short 22.9-min
  lower bound and 7 Nov's 5.5, the rest of the living room's long braking
  time, is not this rule's); master bedroom drops 14 Nov 08:06 (coast 7,
  cut short), braking 14.2 unchanged (its smoothed way to 10.9 goes on);
  second bedroom drops 15 Nov 17:38, dead time 8.5 → 7.8 min, heating rate
  1.75 → 1.50 °C/h, braking 35.0 unchanged; study: none stored. The
  master's heat-up in progress then (16 Nov 08:20, 0.74 under, demand
  2.0–2.2) ends as the hold's. Of the 9 Nov saves only the study's holds
  one (7 Nov 05:30, +0.25, no vote: its coast model 19.6 → 20.6 min, the
  braking 17.8 min stays); its 12 Nov save drops that and the 10 Nov tap
  (then three heat-ups are kept, and the next one gives a dead time with 6
  Nov's 8.5 min). Simulated (`plant_sim`, the four rooms, 20 days, 5 and
  11 °C, three seeds, with and without people (+0.8 °C/h for 90 min after
  half the heat-ups), from day 7; scratch `sim/`): the daily schedule
  (18 → 20 at 06:00) has no hold-run heat-up, every run identical; with a
  45-min Frost spell at noon and an evening 19.4 → 20.0 step, 24 of 48
  runs move: mean braking −0.5…+0.6 min, the fitted second bedroom with
  people 5.2 → 6.5 (its hold-run landings had voted for less braking),
  morning, noon and evening peaks within ±0.01, commands ±0.7 a day, hold
  RMS ±0.01. The simulator's hold recoveries are gentler than the living
  room's (no +0.45), so the live records are the evidence.
- **SIMC is used only for Ti** (= 4(τc + θ), τc = 1.5 θ), as a basis for Ki,
  and as the justification for Td ≈ coast. **SIMC's Kc is not used:** the only
  gain estimate (rate / demand) is self-referential, because the demand is
  proportional to Kc. In simulation it ratcheted Kp down to its floor. Kp moves
  only on evidence: down on oscillation, up on repeated stalls short of the
  target.
- **Safety:**
  - hard bounds, plus bounds relative to the configured values;
  - small steps and dead-bands;
  - **the braking time leans towards stopping early** (2.13.0, `_td_step`;
    the owner, 28 Oct 2026: a room that lands short and takes another go is
    better than one that lands hot and needs a window opened). More braking
    steps as before (50 % or 5 min, a step under the 2-min dead-band
    dropped); less braking is a moving average: `td_less_smoothing` (30 %)
    of the way to the target, at most `td_less_step_frac` (15 %) or
    `td_less_step_min_s` (1 min), and only once the target is the dead-band
    below, so it settles up to 2 min above the model. Its steps are smaller
    than the dead-band, so the dead-band is on the gap, not the step; any
    step down is still "more heat" (12 h, on trial). The verdict names the
    target (`…, a step towards 8.0`). Evidence, living room 21–28 Oct: heat-
    up results scattered ±0.33 °C (sd) around +0.04, the coast 4–12 min
    empty and 15–33 min with people, while 5 min of braking moves a landing
    by only 0.1–0.25 °C; full steps chased it (11.0 → 7.9 → 10.3 → 13.1 →
    8.4 → 13.1 rollback → 8.0 min). Those 12 heat-ups replayed: 9.0–13.2,
    down at most 1.6 min a time. Simulated (`plant_sim`, four rooms, 40
    days, people on half the heat-ups at +0.5–1.0 °C/h for 45–120 min from
    15–75 min in, outdoor 5–13 °C day to day, six seeds, from day 7):
    heat-ups with people peak +0.60/+0.32/+0.60/+0.27 → +0.50/+0.26/+0.57/
    +0.24 (generic living, generic slow, fitted living, fitted second
    bedroom), the share above +0.3 down 5–9 points, empty rooms' peaks
    unchanged (±0.02), more short landings in the generic slow room (34 →
    45 %), heat-ups 0–12 min slower, commands +2–9 %, rollbacks −2…+0.4,
    the braking time's swing −24 % / ±0 / ±0 / −12 %. Tried: the same
    smoothing both ways calms the swing more (−40…−61 % in three rooms) but
    lands hotter with people than this; a 9-episode median drifts up to 16
    min on the real heat-ups; ignoring heat-ups with people (an oracle)
    holds the braking time steady but then nothing brakes for them (+0.96
    against +0.60 in the generic living room). From the 10-min default an
    empty fitted second bedroom takes about 6 days to come down (to 2.3
    min; 1 day to 0.6 before), the generic living room as before, the
    generic slow room a few days longer;
  - rate limits (3 h gentler, 12 h "more heat");
  - two agreeing episodes needed for "more heat";
  - a watchdog rolls back a "more heat" change if overshoot rises or an
    oscillation appears. There is no freeze after a rollback and no blocked
    moves (owner's decision);
  - **a trial and how it ends** (`_pending`; 2.27.3, owner, 19 Nov 2026:
    "Do one and two"). A "more heat" change is on trial:
    judged on the next `confirm_up` (2) heat-ups with a known overshoot
    (`_on_heatup`; a hold-run one never counts, and a cut-short one only
    with a known overshoot, which is then over the target), rolled back
    if their median overshoot rose (`_trial_overshoot_rose`:
    `rollback_margin_c` over the reference and over `overshoot_target_c`)
    or on an oscillation (`_on_hold`, unchanged); meanwhile `_maybe_update`
    refuses every change but an emergency. It ends, the change kept as a
    passed trial (`_last_good`):
    - early, on a judged heat-up that lands more than `undershoot_sag_c`
      (0.2) short with the valve told to stop (`crossed`) and not cut
      short, unless the overshoots the trial judged so far, this one
      included, would roll it back (with `confirm_up` 2 that can't happen
      on the first; it guards a larger `confirm_up`). The verdict says
      `the change on trial is kept: a landing 0.51 °C short is not what a
      trial guards against (1 of 2 heat-ups judged)`, and `_maybe_update`
      runs in the same call, so the vote that landing cast is applied at
      once, the rate limits as ever (12 h after the last change for more
      heat: "possible from"). A landing not told to stop or cut short says
      nothing about the braking or the gains, so it does not end it;
    - after `pending_timeout_s` (**3 days**; 7 until 2.27.3) whatever was
      judged, with a journal line (`_accept_timed_out`: `trial over after
      3.0 days with 0 of 2 heat-ups judged: braking 35.0→29.8 min kept`),
      on the first cycle after it, a restart's included.
    Why: a trial guards against a change making heat-ups overshoot; a
    short landing is the opposite, and judged heat-ups are rare (14–19 Nov
    2026: 2, 1, 1 and 1 in the four rooms; the schedule, windows and
    changes by hand cut most short), so every smoothed "less braking" step
    cost about 7 days. Second bedroom: on trial from 15 Nov 07:27 (Ki
    0.000513 → 0.000594, braking 36.1 → 35.0 min); 18 Nov 08:08 a heat-up
    stopped 0.95 under (91 min to come within 0.1) and landed −0.51:
    "stopped 0.51 °C short: less braking (×0.85, 2 of 2 votes); no change
    while the last one is on trial (1 of 2 heat-ups judged)", braking 35.0
    against a target of 15.1 (coast 17.2 min × 0.88). Replayed
    (`tests/test_trial_rules.py`, the live numbers on a synthetic state)
    and carried on with one episode a day and no further judged heat-up:
    2.27.2 35.0 until 23 Nov, 29.8 until 1 Dec, 25.4 on 6 Dec; 2.27.3 29.8
    at 08:08, 25.4 on 22 Nov, 22.3 on 26 Nov, 20.1 on 30 Nov, 18.6 on 4 Dec.
    Saves taken back with a trial older than 3 days end it on their first
    cycle (study since 14 Nov, master bedroom since 15 Nov). A new
    configured Kp or Ki ends a gain change on trial (`_restart_gains`),
    and says so since 2.27.3 (`; the gain change on trial ended with
    them`): the second bedroom's, 19 Nov 2026, went without a word.
    Simulated (`plant_sim`, the four rooms, mild 5–13 and cold −2–6 °C, 35
    days, three seeds, people on half the heat-ups at +0.5–1.0 °C/h for
    45–120 min from 15–75 min in, braking from 10 or 35 min, metrics from
    day 7; a daily 18 → 20 schedule, and one cutting two heat-ups in three
    short at 40 min as live; scratch `trialsim.py`), 2.27.2 → 2.27.3:
    - a too-long braking time comes down sooner: from 35 min, under 20
      min on day 7–8 → 3–4 (fitted living), 7–11 → 4–6 (fitted second
      bedroom), the generic living room on the cut schedule 32–33 → 8–28;
      on day 14 fitted second bedroom 11–13 → 7–9 min;
    - rollbacks 49 → 38 (cut) and 65 → 52 (daily) in all, trials started
      +18 % / +10 %, commands −1 a day, hold RMS +0.003 / +0.002;
    - short landings (own peak under −0.05) 59 → 54 % / 56 → 52 %;
    - the price, as for any less braking: peaks over +0.3 within 3 h 16.4
      → 22.2 % on the cut schedule (median +0.08 → +0.10), almost all in
      the generic living room with people (14–31 → 28–48 %; its braking
      lower by 1–5 min); daily 16.7 → 17.0 %. The fitted living room up to
      +7 points, the fitted second bedroom up to +4,
      their medians ±0.01;
    - worse once: the generic slow room, cold, cut, from 35 min ended at
      25.5 min against 18.8 (a rollback more, 13 → 16 over three seeds):
      a trial ended early let the next step go on trial and roll back.
  - emergency detune;
  - any tuner exception falls back to the configured values.
- Learned values live **only** in the restore-state extra data (key
  `autotune`). Never write them to the config entry options: that would
  reload the integration.
- A heat-up in progress and the previous cycle's setpoint are saved there too
  (`episode`), because changing a preset temperature reloads the entry. A
  restart is then just a gap between cycles. A gap longer than `max_gap_s`
  (10 min: a long restart, or a HomeKit valve that drops off, which stops the
  cycle feeding the tuner) ends the heat-up early like a schedule change: what
  came before is kept as a cut-short episode, which can only ever argue for
  more braking. Hold windows are not saved.
- **A new configured Kp or Ki restarts only what the gains shaped**
  (2.19.1, `_restart_gains`; owner, 2 Nov 2026: "changing p or I should
  not reset most if not all of these as they are not used during the heat
  up phase"). A heat-up that started `full_power_step_c` (0.8, equal to
  `heatup_enter_c`, a test keeps them so) or more below the target ran at
  full power and coasted on the braking time, Kp and Ki unused: it stays,
  with its dead time, heating rate, coast and overshoot, and the braking
  time learned from them (its trim and votes, the rate-limit clock, the
  counters); since 2.27.1 so does one a full push ran
  (`HeatupMetrics.full_power`, `_ran_full_power`). Restarted: the Kp and
  Ki trims and votes, the hold windows, heat-ups not known to have run at
  full power (one the hold ran is no longer kept at all; one from an older
  save that started closer with no full-push demand; one in progress that
  started closer and has not reached full power, by the step the finished
  episode would measure), and a gain change on trial. A braking-time change on trial stays on trial, its fallback the
  new gains, and an ordinary oscillation does not roll it back (the new
  gains are the likelier cause; an emergency still does). Kp and Ki in use
  are the new configured values; the SIMC Ki then comes from the kept dead
  time at the tuner's usual pace. Both paths: `set_baseline` (options
  updated in place) and `_load` (a save made under other gains, taken back
  under its own baseline, then restarted; an unreadable one starts
  afresh; since 2.27.3 its event is an activity line after the start line,
  `take_load_notes`). A new configured braking time still restarts everything, as
  does a save with no baseline. Until 2.19.0 any change restarted
  everything, and preheat fell back to its default heating rate and
  start-up delay until two heat-ups had been learned again.
- All limits live in `AutotuneConfig` (`parameters.py`). `tests/plant_sim.py`
  simulates room + radiator + Tado TRV (with its own PI) + proxy in closed
  loop. Check control or auto-tune changes against it.

## Comfort state (2.28.1; its day, 2.28.2)

Read this before changing `comfort.py`, `climate_comfort.py`,
`ComfortConfig` or `RoomstatComfortSensor`.

- **The owner's request (6 Dec 2026, 08:15):** "Don't count as too warm if
  we are above the schedule temp due to a schedule change? Same for an
  overrun following a boost?" The Heating insights dashboard counted each
  room's time too cold, too warm and warming up today with four template
  helpers outside Roomstat, which see the room and its target but not why
  the target moved. At 08:00 the schedule lowered three rooms' targets (the
  master bedroom Night 20.5 → Day 18.5 with the room at 20.9) and they
  counted as too warm from that minute. The helpers also said "warming up"
  only in the regulator's heat and coast modes, so a recovery the hold ran
  after a 0.5 °C schedule step counted as too cold. Roomstat knows when and
  why a target moved, so it says it: one enum sensor per room,
  `sensor.<room>_comfort` ("Comfort", unique ID `<entry_id>_comfort`),
  states `on_target`, `warming_up`, `too_cold`, `too_warm`, `cooling_down`,
  `not_heating` (`comfort.STATES`; the dashboard is pointed at these
  strings). On 6 Dec the master bedroom had been on Night overnight, so at
  20.9 it read `too_warm` before 08:00 (truly: 0.4 over the target it had
  reached) and `cooling_down` from 08:00 (`tests/test_comfort_entity.py`,
  `test_the_6_dec_case`).
- **The rule** (`ComfortTracker.update`, HA-free): a band of `band_c`
  (0.3 °C, `ComfortConfig`) either side of the target the room is
  regulated to (the effective setpoint: away mode's and preheat's
  included, a Boost's own temperature while it runs). Two flags remember
  whether the room has arrived since the target last moved:
  `pending_down` is set when the target falls by the band or more (a
  schedule step down, a Boost ending, a lower preset or temperature by
  hand, away mode starting, preheat's target dropping, a preset
  temperature lowered in place) and `pending_up` when it rises by the band
  or more; both when heating resumes. Each clears on any evaluation that
  finds the room not over (not under) the band; `pending_up` also runs out
  after `warming_max_s` (below).

  | room | memory | state |
  |---|---|---|
  | over the band | `pending_down` | `cooling_down` (fine: nobody heated it there) |
  | over the band | not, away mode in charge | `cooling_down` (nobody there; below) |
  | over the band | not | `too_warm` (it arrived, then went over) |
  | inside | (both clear; the reference moves here) | `on_target` |
  | under the band | `pending_up`, the warm-up under 3 h | `warming_up` (fine) |
  | under the band | not, or the warm-up past 3 h | `too_cold` (a sag after arriving, or never got there) |
  | not heated, or the room sensor lost | (memory forgotten) | `not_heating` |
  | no reading yet (sensor not lost), or a held reading | (unchanged) | as it was |

  A fall leaves `pending_up` alone and a rise `pending_down`: a room too
  cold stays too cold when its target is lowered but still above it (and
  too warm when raised but still under it); one warming up stays warming
  up when its target is lowered short of it; a fall of the band on a room
  already too warm makes it cooling down; a target moved so the room is
  inside the new band is on target, arrived. Clearing on "not over", not
  on "inside", means a room that passes the whole band between two cycles
  has arrived (beyond the band on the side the target moved from).
- **Small moves reclassify nothing** (review m3 / M1b, 6 Dec 2026): a move
  counts once it reaches the band (0.3 °C) from the **reference**
  (`ref_c`): the target at which the room was last inside the band, or the
  last move that counted (heating resumed sets it too); **or** when one
  step from the previous evaluation's target (`target_c`, already in the
  save) is the band or more (delta review d1: arrived at 20.5, the sun to
  21.2, `too_warm`; a nudge to 20.75, then the schedule's real step to
  20.25, only 0.25 from the reference, was not counted and stayed
  `too_warm`; now `cooling_down`, and the mirror on the cold side
  `warming_up` with a new warm-up). The reference always stays within the
  band of the previous target, so the two rules never point opposite
  ways; a counted move, by either, sets the reference to the new target.
  There is no previous target after `not_heating` (heating resumed
  instead), and a save from before either rule loads (its target is the
  previous one, its reference the target when it has none). So a 0.1 nudge of
  a preset temperature, a schedule step of 0.2 or preheat's tenths never
  turn `too_cold` into `warming_up` (nor restart the warm-up's clock) or
  `too_warm` into `cooling_down`. **Accumulation:** several small moves
  count once together they reach the band from the reference, and then
  the reference moves to that target: a room that arrived at 20.0 and sags
  is too cold at 20.0, 20.1 and 20.2 and warming up (a new warm-up) from
  20.3; after that, moves are judged from 20.3. Small moves back and forth
  never add up (each step under the band, and measured from the reference,
  not summed step to step), and a room that keeps up with nudges moves the
  reference with it (arrived at each). A small move keeps the hysteresis; a
  move that counts, by either rule, judges the new band plainly; a counted
  rise starts a new warm-up, a counted fall does not touch its clock. Every
  single step of the band or more (a schedule step, a Boost, Away, coming
  home, preheat's nearby or close level from Away) counts, whatever small
  nudges came before it.
- **A warm-up runs out after 3 h** (`ComfortConfig.warming_max_s`, 10800
  s; review M1, 6 Dec 2026: until then `warming_up` never ended, so a room
  stuck 0.4 under its target read as fine all day, and the earlier claim
  here that the out-of-band sensor covered it was wrong: its cold alarm
  needs 0.5 °C under for 2 h and starts again at every setpoint rise, so a
  room 0.3–0.5 under never alarms). Counted from the rise of the band or
  the resumed heating that started the warm-up (`warm_elapsed_s`), over the
  evaluations' own times: a cycle that is not judged (no reading yet, a
  held reading) still counts when the next one is; the time Home Assistant
  was down counts (the save's last evaluation to the first after the
  restart); a clock that went back adds nothing for that step and takes
  nothing (`max(0, now − ts)`), so it cannot extend a warm-up; one step
  forward counts at most `keep_s` (1 h; delta review n-b: a wall clock
  that jumped 4 h ended a warm-up at once). The cap costs nothing real: a
  cycle runs every minute, and a restart's down time is one step that is
  never longer than 1 h either, since an older save is not taken back
  (the start is then heating resumed, a fresh warm-up), so time Home
  Assistant was down still counts in full. Past it the
  room reads `too_cold` (`warming_expired`, diagnostics) until it arrives
  or the target next rises by the band from the reference; a lower target
  it still misses stays too cold. A small rise does not restart the clock.
  **Why 3 h, fixed, not learned:** the longest heat-ups this file records
  are the living room's 06:00 runs: on 24 and 25 Oct 2026 it was still
  0.4 °C short at 51–53 min and then crawled, late against the 81–84 min
  preheat allowed it ("Preheat on the way home"), and on 5 Dec 2026 it
  took 133 min (the hot water section's baseline heat-up); preheat's own
  longest start is 240 min
  (`cap_s`), the most the house ever heats ahead. 3 h leaves the slowest
  recorded heat-up 47 min of margin and still names a room that has not
  got there by mid-morning as too cold. The auto-tuner's heating rate and
  dead time could size it per room, but they are learned only with
  auto-tune on, from full-power heat-ups, and a room that never arrives is
  exactly the one whose model is least trustworthy.
- **Hysteresis** (`hysteresis_c`, 0.05): a room over (under) the band
  leaves that side only at 0.25 inside, whatever the side's state (so
  `warming_up` → `on_target` at 0.25 under, and a room then hovering at
  0.30/0.31 under does not flap to `too_cold`); a move that counts judges
  the new band plainly, a small one keeps it. Differences are rounded to a
  thousandth: 20.8 against 20.5 is on the line, not 0.3000000000000007 over.
- **Away mode in charge reads `cooling_down` over the band, never
  `too_warm`** (review n2, the owner's decision via the coordinator, 6 Dec
  2026): while `_presence_ctrl.is_active` (nobody home and not a change by
  hand: the test the auto-tuner and preheat use for "away mode in charge"),
  nobody is there to be too warm, and the sun on an empty house is not the
  heating's failure. The memory is not touched; the cold side is unchanged
  (a room sagging under Away is too cold); a change by hand while out is
  not away mode (counted as ever); coming home is a target move like any
  other (Away 16 → 20.5: warming up; a move smaller than the band: judged
  as is). Tested with preheat off, shadow and on.
- **Not heating** (`climate_comfort._comfort_state_read_inputs`, the
  reason kept for diagnostics only): summer mode, Roomstat switched off, a
  window holding the room (`_window_open()`: the sensor on, its open delay,
  the window's frost protection, its close delay and re-warm wait; **not**
  while a change by hand overrides the open window, `overridden`: the room
  is regulated then, and counted), a frost-level target
  (`regulation.frost_level`, the integral's own test: at most
  `min_target_c` + 2.0, Frost protection; a Night of 7.5 is a target), or
  the room sensor counted as lost (`COMFORT_LOST`, after the sensor grace).
  Leaving it is **heating resumed**: both flags set, the reference the
  target, a new warm-up, so a room over the band reads `cooling_down`,
  under it `warming_up` (a room aired to 18.4 after a window: warming up,
  not too cold, for at most 3 h). A start with nothing saved is the same.
- **When and on what** (`_comfort_state_cycle`, called in
  `_async_regulation_cycle`'s `finally`): once per regulation cycle, every
  path (regulated, off, summer, no data, the room sensor lost, waiting, an
  error), never per sensor report; a change by hand, a preset temperature
  changed in place and preheat's retarget all run a cycle.
  - **The target, heated or not, and away** are what the cycle decided
    with: a cycle that regulated keeps them at its step 3, beside
    `decided_as` (`_comfort_state_note_inputs`, `ComfortInputs`; it never
    raises, and a failure leaves them to be read at the end). A change by
    hand that lands while the cycle awaits its send (service calls do not
    take the regulation lock) is judged at the next cycle, as the regulator
    judges it (review m2). A cycle that never reached step 3 (off, summer,
    no data, waiting, the sensor lost, an error) reads them at its end:
    nothing was regulated on, so the target now is the one.
  - **The reading** is the one the cycle regulated on (`_comfort_room_c`):
    the last valid one while a short gap is bridged (no change of state for
    the grace's minutes of silence). A cycle with **no reading while the
    room sensor does not count as lost** (the waiting path; the first
    cycles after a restart, before the sensor has reported; a no-data
    cycle without one) is not judged (`COMFORT_NOT_JUDGED`): state and
    memory stay as they were, so a `too_cold` taken back across a restart
    stays `too_cold` (review m1; until then the first cycle after a
    restart without a reading wiped it to `not_heating`, then
    `warming_up`). A cycle without a valve reading still judges the room.
    **A reading the fast-fall rule held** (`RegulationResult.room_held`)
    is not judged either: the regulator keeps its previous reading
    through an Off (`switched_off` does not touch
    `RegulationState.last_room_c`), so the first cycle back after a long
    Off would judge an 18.0 room on the 20.5 of hours before. A fall that
    goes on counts a cycle later; a one-sample glitch never. Only a sensor
    that counts as lost reads `not_heating` (reason `room sensor lost`),
    and its return is heating resumed (`warming_up` for at most 3 h, then
    `too_cold`: a sag through a lost sensor is hidden for at most the
    warm-up's limit).
- **What counts as fine** for the dashboard: `on_target`, `warming_up`,
  `cooling_down`; `not_heating` is neither. Only `too_cold` and `too_warm`
  are the room's failures.
- **Persistence:** the memory (`ComfortTracker.to_dict`: state, target,
  reference, the two flags, the warm-up's time and whether it ran out, the
  time of the last evaluation) rides along in the restore-state extra data
  (`comfort`), taken back when the last evaluation is at most `keep_s`
  (1 h, = `INTEGRAL_KEEP_S`, a test keeps them equal) old (a time in the
  future counts as now); older, malformed or absent (a save from before
  2.28.1): the first cycle is heating resumed, so over the band reads
  `cooling_down`, under it `warming_up` until the room arrives or 3 h
  pass. The sensor shows the state taken back at once
  (`_comfort_state_write` at the end of `async_added_to_hass`), unknown
  when there is none.
- **Recorder:** the sensor has no attributes at all, and the entity writes
  it only when its state or availability changes (`_comfort_written`); the
  coordinator's own refreshes rewrite the same state, which records no row.
  A simulated day on the Tado-like plant (`tests/tado_plant.py`: Night
  18.5, Comfort 20.5 06:00–22:00, Night) is four states: `on_target`,
  `warming_up` (the first 62 min of Comfort), `on_target`, `cooling_down`
  (`TestTheSensor`: at most 8 states, no write without a change). Options listed
  for the enum device class; an icon per state (`icons.json`).
- **Never stops the regulation:** anything `_comfort_state_cycle` raises is
  caught; a failure of the rule is logged once per distinct error with its
  traceback through the room's logger (so also an activity line), the
  memory is forgotten and the sensor is unavailable until a cycle
  evaluates again (then afresh, as heating resumed); a failure of the write
  itself is logged at debug and not retried by the entity (Home
  Assistant's own coordinator refreshes write the live value again). The
  cycle's own commands are untouched (the review compared every command,
  state write and decision of a 15.5-h day with and without the change:
  identical).
- **Diagnostics:** `comfort` (`comfort_state_diagnostics`): the state,
  available, why not heating, the memory, the band, hysteresis and
  warm-up limit, the last failure.
- **Not covered, deliberately:** a target that moves and comes back
  between two cycles is not seen; a room passing the whole band in one
  cycle is taken as arrived; a target that rises by the band again and
  again (preheat's nearby level returning after a drop of the band to
  Away, each a real request for heat) starts a new 3-h warm-up each time;
  nothing is judged by how long a room has been cooling down after a
  setback (it does no harm); the out-of-band sensor (`min_since`, 0.5 °C,
  30 min / 2 h) is unchanged and separate. Nothing here sends a command,
  and nothing in the regulation reads it.

### The comfort state's day (2.28.2)

- **The owner's request (6 Dec 2026, 11:25):** "Any chance we can
  incorporate these into the custom module so I have a cleaner HA
  install?" "These": the 16 helpers his Heating insights dashboard still
  needed outside Roomstat, per room three history_stats on the comfort
  sensor (the hours today `too_cold`, `too_warm`, `warming_up`,
  `sensor.heating_insights_<room>_<state>_today`) and one counting the
  regulation mode sensor entering `hold` (`..._hold_starts_today`, shown as
  "top-ups"). Roomstat now gives the four per room
  (`comfort_day.py`, HA-free, `ComfortDay`; `climate_comfort.py`
  `_comfort_day_*`; `sensor.py` `COMFORT_DAY_SENSORS`,
  `RoomstatComfortDaySensor`): `sensor.<device>_too_cold_today`,
  `_too_warm_today`, `_warming_up_today` (duration, hours, state class
  `total`, display precision 2) and `_top_ups_today` (state class `total`,
  a count), each with `last_reset` (below), unique IDs
  `<entry_id>_<key>_today`.
- **Time** comes from the comfort evaluations (once per regulation cycle):
  the interval between two belongs to the state the earlier one left. A
  cycle that did not judge the room (no reading yet, a held reading) keeps
  the state, so its interval counts to it. **An interval longer than 600 s
  counts nothing** (`GAP_MAX_S`, = `RegulationConfig.cycle_watchdog_s`, a
  test keeps them equal): nobody judged the room then (Home Assistant
  down, cycles stalled), and a restart of a few minutes still counts as
  the state it left. A clock that went back adds nothing for that step;
  the next interval counts from the new time.
- **The day** is Home Assistant's local day (`dt_util.get_default_time_zone`,
  read at every evaluation; a DST day counts 23 or 25 hours). **The
  counters belong to the local day of the latest evaluation; any other
  day, earlier or later, starts them at zero** (review, 6 Dec 2026, item
  3: until then only a later day did, so a clock set back over midnight
  froze the counting until the clock caught up). Only an interval forward
  in time is split, at each local midnight it spans, and only its share on
  the current day counts; the share before midnight belongs to a day that
  is over and is never shown. Read at any moment (`ComfortDay.value`,
  `comfort_day_value`), a value of another day than the current one reads
  0, so nothing written after midnight shows yesterday's total. With Home
  Assistant's zoneinfo zones a midnight that a DST change skips or repeats
  reads as the day's first instant (`day_start`, PEP 495's `fold` 0;
  tested on Chile's midnight change). **The cycle's start**
  (`ComfortDay.reset_ts`, the sensors' `last_reset`; delta review, 6 Dec
  2026) is the instant the counters' day began: the start of their local
  day in the zone in force when they started at zero, stored, not
  recomputed. **After a change of time zone "the same day" is the same
  date in the new zone**: the counters and their cycle carry on, its start
  kept (London's midnight while in New York); a different date starts the
  counters at zero, the cycle from that date's start in the new zone.
  What a step of the clock or the zone does (through the entity,
  `TestMidnight`; the statistics through `tests/test_comfort_day_statistics.py`,
  below):
  - a clock set back a few seconds over midnight (00:01:03 → 23:59:58):
    the sensors show 0 for the 6th, then the 7th's count from 00:00 at
    the next cycle; the statistics give the 6th its total (the late 0 is
    written into a period already compiled) and the 7th its count;
  - set back an hour (00:30 → 23:30): the 6th's last half hour counts
    again from zero (on the 6th's counters, shown under the 7th's
    `last_reset`), and is taken off again at the real midnight: the
    statistics give the 7th what its counters show; with a reload or
    restart while the date is behind too (the floor comes back with the
    save; the delta review's d12, `back1810@00:03:30 reload`: the 7th
    −0.978 h before, +0.514 h now, the 6th 1.917 h both);
  - a change of time zone that keeps the date (London 11:03 → New York
    06:03, both the 6th; the delta review's d5): nothing changes, the
    cycle carries on; the London day's statistic is what the sensor
    showed (2.95 h for a counter of 2.983 h; 3.90 h before, when
    `last_reset` moved to New York's midnight and the day so far was
    counted again);
  - one that moves the date back (London 00:43 → New York, 19:43 on the
    5th there; d10): the counters start at zero for New York's 5th, shown
    under London's 6th `last_reset` (the floor) until New York's
    midnight, so that cycle ends on New York's 5th total (4.27 h) and the
    43 min of London's 6th shown before it are gone from the statistics,
    as from the sensor, which replaced them; the statistics' New York 5th
    (6.18 h) also holds London's 5th evening (1.92 h), since their day is
    the zone they are read in; every cycle's last value is counted once;
  - a zone further east (London 20:13 → Auckland, 09:13 on the 7th) is a
    new date: its own cycle at once.
- **Top-ups** (`_comfort_state_note_decision`, called by the regulated path
  right after the regulator): a regulated decision of `hold` whose previous
  regulated decision was another mode (heat, coast or stop), counted on the
  day of its evaluation. **The first regulated decision after a start or a
  reload counts only when its previous mode is known** (review, item 2;
  until then it never counted, so a release on that cycle was lost):

  | at the first regulated cycle | previous mode | a `hold` then |
  |---|---|---|
  | a command of ours on its way (`_held_command`, the saved `CommandRecord` within 360 s): heat or hold | `resume_mode` of it: heat, hold | counted unless hold (a restart while holding adds none) |
  | the same, an off on its way | coast | counted (shut) |
  | the valve showing a setpoint (at the start, or first seen on this cycle) | `resume_mode`: heat, coast at the frost level, else hold | counted unless hold |
  | the valve off, no setpoint shown (`_resume_pending`, `trv.off`) | stop (`resume_mode(None)`) | counted: the valve is shut |
  | the valve not off and no setpoint shown (on its Tado schedule) with nothing on its way (`_resume_pending` and not `trv.off`) | stop, a default | **not counted** (`resume_known` False) |

  Later cycles are counted as ever (`_comfort_decided`). Cycles that do
  not regulate (off, summer, no data, waiting, the room sensor lost) are
  no decisions: a stop, an hour of Off, then a hold is a top-up (the valve
  was shut); a hold, Off, then a hold is none. A window's frost protection
  is regulated (stop), so the hold after its close is one. The cycle's flag
  (`_comfort_top_up`) is taken by its day count, so the cycles after it
  add none. The old helper counted every change of the regulation mode
  sensor to `hold`, including the one after Home Assistant restarted
  (unavailable, then `hold`).
- **Persistence** (`comfort_day` in the restore-state extra data: the day,
  the three counters in seconds, the top-ups, the last evaluation's time
  and state, the cycle's start `reset_ts` and the floor `floor_ts`): a save of today (local) carries on, the interval since it
  under the same gap bound; a save of another day, earlier or later, one
  without a readable day, or none (2.28.1) starts at zero. **Each field is
  checked on its own** (review, item 5): a counter that is not a finite
  number (a bool is not one, nor an integer too large for a float) within
  0 and `LONGEST_DAY_S` + `GAP_MAX_S` (25 h + 600 s) starts at zero, the
  others kept; top-ups that are not an int (a bool is not one) within 0
  and `MAX_TOP_UPS` (1,500: one per 60-s cycle of a 25-h day) start at
  zero; a last evaluation whose time is not one, is in the future, or
  whose state is not a string is unknown (no interval counted to it); the
  cycle's start (`reset_ts`) that is not an instant (finite, not a bool),
  is after now or more than 26 h from the saved day's start in the
  current zone (UTC−12 to UTC+14), or is missing (a save of the build
  before it), is the saved day's start in the current zone; the floor
  (`floor_ts`) is taken back **whatever the save's day** (a save of the 7th
  taken back on the 6th after a clock set back is exactly when it is
  needed) unless it is not an instant or is more than 25 h ahead (then
  none). Nothing in a save raises. The sensors show what was taken back at the
  start (`_comfort_day_show_restored`), unknown when there is none. The
  extra data is written every 15 min and at a clean stop, so after a crash
  it can be older than the sensors' last rows: the counters then go back
  to the save, and the statistics follow them down (below).
- **The statistic the dashboard reads, and `total` with `last_reset`**
  (review, item 1; source checked: Home Assistant **2026.11.0**,
  `components/sensor/recorder.py` `compile_statistics` lines 770-871 and
  `_last_reset_as_utc_isoformat` 555-568, `reset_detected` 524-552, the
  history fetch 598-605; `components/sensor/entity.py` `last_reset`
  293-298 and the final `state_attributes` 385-411; `sensor/const.py`
  `DEVICE_CLASS_UNITS` 674 and `DEVICE_CLASS_STATE_CLASSES` 835;
  `recorder/statistics.py` 768-770, a 5-min period is compiled once). The
  insights card asks `recorder/statistics_during_period` with `period:
  "day"`, `types: ["change"]`. For state class `total`, a `last_reset`
  different from the last one compiled starts a new cycle whose first
  value counts in full from 0; within a cycle the sum follows the state
  down as well as up. So a day's `change` is what the counters showed that
  day, even when a restart takes back an older save. `total_increasing`
  (until this review; the old helpers') reads any value under 0.9 × the
  previous as a meter reset and adds the new value again: in the review's
  p2 a crash 45 min into a cold spell took back the save made 15 min
  before it, the counter went on to 1.20 h and the statistics said 1.90 h:
  the value last shown before the crash (0.70 h) was counted again
  (replayed again: `total_increasing` 1.90, `total` 1.20). `last_reset`
  is the cycle's start (above) as an aware datetime (its zone is only
  for display: the statistics compare the instant in UTC; a test pins the
  instant, New York's midnight, not the zone)
  (`comfort_day_last_reset`, `ComfortDay.last_reset_ts`), or the current
  day's start while the counters' day is another, **never earlier than one
  given before** (`ComfortDay.floor_ts`, one for the four sensors: they
  are written together from the same counters, so a value one of them
  showed is the one the others show; saved with the counters): with the
  earlier day's own, the 0 written after a clock set back over midnight
  (its row timed before midnight, in a period already compiled, so the
  start state of the next) continued the earlier day's cycle and took its
  whole total off the new day (replayed: −1.53 h); kept at the later one,
  the 0 is that cycle going down. **The floor is saved** (delta review,
  MINOR 1): a restart or reload while the date is behind, before a period
  after midnight has been compiled, found the statistics' last cycle still
  the earlier day's, and without the floor the 0 continued it (d12:
  −0.978 h). Neither the hours (duration accepts every state class and
  hours) nor the count (no device class, no unit) raise a warning;
  `last_reset` with any state class but `total` raises in
  `state_attributes` (the harness's `SensorEntity` does the same). **No 0
  is written first at the day's reset** (2.28.2 before the review did,
  against the meter-reset rule): a new `last_reset` already counts the new
  day's first value from 0, and a 0 first would only add a row.
  Replayed (`tests/ha_statistics.py`, a helper: the sum compile for both
  state classes, each 5-min period compiled once in wall time from the
  rows recorded by then; `tests/test_comfort_day_statistics.py` asserts
  through the entity that every `last_reset` cycle's last shown value is
  counted once and no day is negative: p2, the delta review's d11 and d12
  variants, d5 and d10; scratch replays also covered an ordinary day, a
  day of 0, a clean restart mid-day, a 2.28.1 save (unknown at first:
  `total_increasing` 1.28 h for a counter of 0.67, `total` 0.67), London's
  23-h and 25-h days and midnight (the review's p1: the day's last 30 s,
  after its last row, are not in the statistics, as before)). In every
  case the statistics count each cycle's last shown value once; a day's
  `change` is the sensor's day when the zone did not change.
- **Recorder:** each sensor's only attribute is `last_reset`, which
  changes at the day's reset, in the same write as its value: one
  attributes row per sensor per day, and on a day whose value stays 0 that
  write changes only the attribute, one state row more; each sensor shows the value last written (`comfort_day_value`),
  not the live count, so the coordinator's refreshes record nothing new; a
  value of another day reads 0, so a refresh after midnight writes the
  reset (0, the new `last_reset`) even before a cycle has run. (The
  comfort sensor itself still has no attributes.) Written
  (`_comfort_day_due`): at most every `DAY_WRITE_INTERVAL_S` (300 s, the
  hot water side's `VOLATILE_REFRESH_S`) while its state is counted; at
  every change in the last 300 s before local midnight, so the day's last
  row holds its total to within a cycle; at once when its state ends, for
  a top-up, and at the day's reset. A day's statistics miss at most the
  one cycle before midnight (about 60 s) per counted state. Rows a day per
  room (four sensors): the simulated day on `tests/tado_plant.py` (Night,
  Comfort 06:00–22:00, Night) 24; the worst case, a room too cold
  all day, 292 for that sensor (288 at 5 min, 4 more before midnight, the
  reset) and a few for the others (`TestTheWrites`).
- **Never stops the regulation:** the counting and the writes are
  contained (`_comfort_day_cycle`), a failure logged once per distinct
  error with its traceback through the room's logger; the four sensors are
  then unavailable until a cycle counts again (the counters are kept). The
  comfort state itself is unaffected. A before/after run of the review's
  15.5-h day (`compare_scenario.py`, the regulation's every command, state
  write, mode, integral and setpoint, and the restore data but the comfort
  keys) is identical with and without the day sensors attached.
- **Diagnostics:** the comfort block's `today` (the save) and
  `today_failure`.
- **Not covered, deliberately:** the hours `cooling_down`, `on_target` and
  `not_heating` (no sensor asked for them); a top-up's size or length; an
  interval within the gap bound across a restart counts to the state it
  left even if the room changed meanwhile; time zones whose midnight a
  non-zoneinfo tzinfo misplaces; a failure is logged once per consecutive
  message (two failures whose messages alternate are each logged every
  time); a write that fails is retried only at the next change that makes
  one due (the value is booked as shown); a restart across midnight loses
  up to 5 minutes of the old day (from its last row, written at most 5 min
  before, to midnight) in the statistics; a forward clock glitch (the
  clock a day or more ahead, then back) leaves the floor at that day until
  the date catches up (saved with it; a save more than 25 h ahead is
  dropped), each midnight's drop read within its cycle meanwhile; two
  top-up consequences of the resume table: Roomstat switched Off across a
  restart counts one on the first hold after On (the valve reads off with
  no setpoint: shut), and a hold whose command was at the frost level
  (sent as an off) counts one on a restart.

## Removed

- **Dosed top-ups (2.15.0–2.23.2) were removed in 2.24.0** (owner, 9 Nov
  2026). Once a room had landed, they replaced the hold with full-power
  pulses sized by a Smith predictor (the `dose` mode), learned per room and
  timed across the house for an on/off boiler. Why: the simulation had
  failed the owner's boiler-calls gate (10.5 → 15.4 a day, 31 Oct 2026),
  and after the live trial (the living room from 31 Oct, then the study
  and the second bedroom) they were switched off in every room on 2 Nov
  2026, the valve look-ahead on in all four instead (itself switched off
  in all four on 19 Nov 2026, see "Valve look-ahead").
  - Gone: `dosing.py`, `climate_dosing.py` (`DosingMixin`,
    `PulseCoordinator`), `DoseConfig`, `RegulationConfig.dose`,
    `dose_zone_option`, the `dose` mode (`MODE_DOSE`), the regulator's
    dosing arguments, `_dose_step` and the `dose_*` helpers,
    `AutotuneSample.dosed`, the Top-up gain sensor (`topup_dose`) and the
    thermostat's `topup_*` attributes, the options `dosed_topups`,
    `dose_zone_above_c`, `dose_zone_below_c` and their options-flow
    section, the diagnostics' `dosed_topups` block, and their tests and
    fixtures. A save with the `dosing` restore-state key loads and the key
    is ignored; the options and the orphaned sensor go in the migration to
    minor 3 (see "Options migration").
  - Kept, as they are not dosing: the valve look-ahead, the lost-off check
    and the out-of-band weighting by heating % (2.23.0), which read the
    zone's heating power sensor, and the confirmation off.
  - Rollback point with them still in the code: 2.23.2, commit 5f1a35f.
    Design and evidence: project docs
    `claude/roomstat-smith-predictor-dosed-topups-2026-10-30.md`,
    `claude/roomstat-dosed-topups-implementation-guide-2026-10-30.md`,
    `claude/roomstat-pooled-dose-learner-2026-11-01.md`,
    `claude/roomstat-dosed-topups-simulation-results-2026-10-31.md` and
    `claude/dosing-vs-hold-2026-11-02.md`.

## Hot water and boiler statistics (2.28.0)

Read this before changing `boiler.py`, `hotwater_*.py`, `boiler_stats.py`,
`water_heater.py` or the hot water parts of `parameters.py`. Design, evidence
and the owner's decisions: project docs `claude/boiler-*.md`,
`claude/living-room-morning-2026-12-05.md` and the design in
`/home/claude/hotwater_design/` (`design.md`, `decisions.md`). All numbers
below come from the pipe recordings of 4-5 Dec 2026
(`tests/fixtures/pipes_2026_12_04_05.json`), the boiler's status replay
(`tests/fixtures/boiler_status_replay_2026_12_05.json`) and the gas meter.

- **The owner's request (5 Dec 2026, 14:11 and after):** run the Tado hot
  water zone from the boiler's own behaviour instead of a fixed Tado window,
  keep the cylinder at about 52-55 °C with a weekly full cycle to 59-60 °C,
  use hot water as a buffer when a room's heat-up makes the boiler cut out,
  and keep statistics that show whether any of it helped. No shadow mode
  (the owner went straight to live control). Test it on the recordings,
  not on the house.
- **One entry for the house** (`kind=hot_water`, unique ID `hot_water`; a
  room entry has no `kind`; `__init__._is_hot_water`). The setup menu offers
  Room and Hot water. The entry makes a controller, a burner observer and
  the statistics; it needs the Tado `water_heater` and two pipe sensors
  (flow and return, **water temperatures**: the corrections belong in the
  sensors' own device, Roomstat applies none). Optional: presence, Home ETA's
  two entities and expected arrival, outdoor temperature, a gas meter helper,
  and one more zone that heats from the boiler (its heating % sensor and the
  circuit select). The room entries keep minor version 3; the hot water entry
  has its own layout (`hotwater_options`, `migrate_store` for the statistics).
- **Modules.** HA-free: `boiler.py` (the burner observer), `hotwater_schedule.py`
  (anchors, early window, full cycle due), `hotwater_judge.py` (when a run
  stops, whether a buffer attempt helped), `hotwater_controller.py` (the
  state machine), `boiler_stats.py` (counters, gas model, overlay events,
  savings, the Store, `migrate_store`), `hotwater_options.py` (settings and
  their checks), `parameters.py` (`HotWaterConfig`, `BoilerObserverConfig`,
  `GasModelConfig`, `BoilerStatsConfig`). HA bridge: `hotwater_entity.py`
  (`HotWaterManager`: the pipes, the commands, the retries, the watchdog,
  persistence), `water_heater.py` (the entity), `hotwater_sensors.py`,
  `hotwater_controls.py` (buttons, switches, numbers), `hotwater_flow.py`
  (config and options forms), `hotwater_services.py`, `hotwater_base.py`,
  plus `repairs.py`, `diagnostics.py`, `services.yaml`.
- **The burner observer** (`boiler.py`): flame on when the flow rises at
  least 2.25 °C/min over 60 s. A burn ends in a **cut-out** (fast: flow peak
  at least 67.5 °C, a drop of at least 1.0 °C, flow - return under 8 °C,
  and since 2.28.6 a fall of 0.8 °C within 30 s, below; it
  found 40 of 42 cut-outs in the recording) or **by the call** (the return
  overtakes the flow by at least 1.5 °C within 120 s: the demand ended and
  the boiler shut itself). Pipes older than 900 s make the observer stale,
  and the controller falls back (below).
  - **A slow sag near the cut-out temperature is no cut-out** (2.28.6,
    `cutout_fall_c` 0.8 °C, `cutout_fall_s` 30 s, `_recent_high`): the fast
    rule also needs the flow 0.8 °C or more below the highest value it held
    in the last 30 s (the reports inside the window and the value held at
    its start, the last report before it). 8 Dec 2026, a buffer run from
    06:23 with the living room at 100 %: the flow sagged 68.5625 (07:00:43)
    -> 67.875 (07:03:42) -> 67.25 (07:04:32), 0.34 °C/min over 4 min, the
    gap 7.5, and the rule read a cut-out at 07:04:32 ("Hot water run ends: a
    cut-out with hot water on, first burn 35.5 min", hot water handed back,
    the lockout, a reheat booked). **It was not one** (owner's reading,
    checked on the raw history): the gap never closed (7.5-10 °C, at least
    6.6 at every report to 07:12:30), flow and return rose together from
    07:06:42 (65.56 / 56.94) to 07:12:19 (68.25 / 60.88), which only a flame
    does, and the sensor node read `firing` from 06:25:53 to 07:12:49 and
    counted no cut-out until 07:14:49. The dip to 65.56 after 07:05 was the
    hot water valve shutting behind Roomstat's own hand-back (the return
    fell 59.75 -> 56.94 with it). The real cut-out came at 07:12:49 (68.25
    -> 66.375 in 30 s); the observer, out since 07:04:32 and needing a climb
    of 2.25 °C/min to light again, missed it and lit only the next climb
    (from 07:14:49, seen 07:15:48). What the
    false flame-out did: the status read `paused` from 07:04:32 and `idle`
    from 07:14:42 while the flame burned, the burn was booked as ended at
    its 07:00:43 peak (the 8 min of flame to 07:12:19 not counted in the
    burner minutes and gas), and the day's cut-outs held the false one in
    place of the real one (the same count). The sensors publish each 0.6 °C
    change, so a sag arrives as 0.6-0.7 °C steps a minute or more apart; a
    cut-out drops the flow at once. **Measured** on every recording (the
    six pipe fixtures and the recorder's history of 6 Dec 00:55 - 8 Dec
    07:59, 75 fast flame-outs, 74 of them real cut-outs, 20 tick phases; scratch `r2286/fast.py`,
    `probe_b2.py`, `margins.py`): every real cut-out fell 1.00 °C or more
    over the 30 s before the report that flagged it (on the old 4-5 Dec
    sensors too; as a single report's step 0.92 or more), the sag 0.625;
    every report that flagged one was itself 0.92-3.2 °C below the one
    before it. A window of 20-45 s and a fall of 0.7-0.9 °C read every
    recording the same (at 50 s the sag's previous report, 49.6 s earlier,
    enters the window and it fires; at a fall of 0.95 the old sensors' 4
    Dec 13:30:18 loses its fast flag and is seen 20 s later). 0.8 and 30 s:
    0.175 °C over the sag, 0.2 under the smallest real fall; 15-20 s of
    window either side. The rule is the same at every tick phase: with no
    new report the window can only hold less, so a tick never fires what a
    report did not. **The difference, everywhere:** 8 Dec 07:04:32 is no
    flame-out (nor its `cut_out` at 07:06:32), and 07:12:49 is a fast
    flame-out with its `cut_out` at 07:14:49 (the node's count came at
    07:14:49.09); every other event of every recording at every phase is
    identical (`tests/test_cut_out_fall.py`). Why a window and not the
    report's own step (first built): with no report inside the window the
    two are the same on the 0.6 °C stream (the flow stayed within the
    publish delta of the last report until the sample that published), but
    a finer stream (a smaller publish delta, or the 2.28.0 test's 0.2-0.5
    °C every 10 s) reports a real cut-out in small steps, which a step rule
    would miss. Rejected: the 60-s slope on held values (at 07:04:32 it read
    -1.31 °C/min: the value held 60 s back was the peak reported 4 min
    earlier, so held values overstate a sag's fall by up to the publish
    delta); a rate from the peak's report (7 Dec 14:39:07, a real cut-out
    whose flow held within 0.6 °C of its peak for 2 min, reads 0.53 °C/min,
    the sag 0.34); relighting a flame-out whose gap stays open (a new rule
    that would take back events the judges already acted on: the hand-back
    had gone out); the gap limit (real cut-outs flagged with gaps up to
    8.06 against the sag's 7.5). A sag still fires if it puts two reports
    inside 30 s (1.2 °C/min or more); the gap limit still stands.
    **Known limit, the price (review MINOR 4):** a real cut-out whose flow
    falls slowly in 0.6 °C publish steps 31 s or more apart is never
    flagged fast. On synthetic pipes (`r2286_review/synth_b.py`): steps of
    0.625 °C every 31 s move the flame-out from +62 s to +155 s after the
    cut-out (its `cut_out` ending from +182 s to +279 s), every 40 s from
    +80 to +200 s (+200 to +320 s), 0.625-0.75 °C every 60 s from +120 s
    to +420-480 s (+240 to +540-600 s); and a cut-out the boiler relights
    before the general flame-out (130 s or more, e.g. 0.625 every 35-45 s
    with a relight at 150 s) is not seen at all, the two burns merging.
    Meanwhile: no `likely_cut_out`, so no buffer attempt or early start at
    it; S3 (and the buffer judge) only at its `ended_by`, the general
    flame-out + 120 s, or not at all if the boiler relights first (then the
    cap or the call ends the run); the statistics count one cut-out fewer.
    Always more heat into the cylinder, never less. No recorded cut-out
    behaves so (with a real fall of about 1.6 °C/min or more two 0.6 °C
    reports fall inside 30 s, a fall of 1.2 or more); on the recordings
    with the fast path off the general flame-out came 0-50 s later (median
    20 s; `margins2.py`). Not repaired: the 8 Dec statistics as stored (the burn record ending at the
    sag, the missing 8 min of burner time and gas, the false cut-out in the
    day's count and in the living room's 06:23 attempt's verdict "1 cut-out
    against 6.9", the 07:04 buffer run booked as a reheat): the Store is
    unchanged and they age out.
  - **A pump slosh after a call is no flame** (2.28.3: `relight_guard_s`
    60 s **from the overtake**, and the confirmation; until then 90 s from
    the peak, the fifth review's G, below). A climb that starts at or after
    the overtake (the first reading after the last burn's peak, while its
    ending was open, with the return `call_end_overtake_c` over the flow:
    `_overtake_ts`, set in `_flame_out` from the history or in
    `_watch_overtake`) and less than 60 s after it is set aside
    (`_slosh`, `_hold`); a climb that began before the overtake is lit as
    any. **Why the overtake** (6 Dec 2026, the ESPHome node's first
    comparison, `.claude/handover/boiler-node-first-comparison-2026-12-06.md`):
    the slosh follows the valves shutting, not the peak. Measured with the
    observer (scratch `r2283/measure2.py`; 20-s data on all four
    recordings): the six recorded sloshes began 0 s (4 Dec 17:49:14, 5 Dec
    18:20:13, 6 Dec 01:12:43: the climb's low is the overtake's reading),
    20.3 s (6 Dec 11:20:03, A), 20.4 s (11:51:01, B) and 19.4 s (12:47:42,
    C) after the overtake, but 49.8-70.2 s after the peak, and C 109 s
    after the burn's highest reading (the living room's valve throttled the
    burn, 59 → 14 → 0 %, before the call ended; Roomstat's peak is the top
    of the last fall, 12:46:33, so its 90-s rule held C by 20 s, the node's
    110-s rule did not). The real relights after an overtaken burn: 6 Dec
    11:44:03, 80 s after the 11:42:43 overtake (a hot water burn; whether
    Roomstat's 60-s slope sees it depends on the tick's phase, see the
    known limits; live it was lit at 11:48:02), then 416 s and more. 60 s: 39.6 s over the
    latest slosh, 20 s under that relight (the brief's bar was 20 s either
    side; at 20-s resolution each figure is good to about 20 s). Rejected:
    keeping the peak (the six spread 50-109 s, where relights begin at
    129-150 s from the peak); the node's 110 s on the overtake (it would
    hold the 80-s relight and rest it on the confirmation).
    **One reading is two reports** (2.28.4, `READING_PAIR_S` 1.0 s in
    `_slosh`; owner's report via the coordinator, 7 Dec 2026: Roomstat
    showed "firing" for 38 s with no flame, the node nothing). The node
    publishes each reading as two reports, flow then return, 4-25 ms
    apart (all 1,582 pairs, 6 Dec 16:15 - 7 Dec 19:25; the return always
    second), and two readings of one pipe come at least 8.2 s apart. The
    overtake is dated at the report that showed it, the climb's start at
    its lowest flow report, and 2.28.3 compared the two as times. When the
    return's report shows the overtake, the climb that starts on that
    reading starts some milliseconds *before* it, so it was no slosh and
    the ordinary rule lit it. 6 Dec 20:25:59: burn peak 62.625 at 20:25:19,
    the flow report at .345 (54.31, the climb's low; return still 52.94),
    the return report at .357 (58.31: the overtake, 12 ms later); the
    manager's tick at 20:27:00.962 lit it, flame-out 20:27:38 (2.28.2's 90
    s from the peak would have held it). Now a start up to 1.0 s before the
    overtake is on its reading: 40 times the widest pair, an eighth of the
    nearest two readings. Not `CONFIRM_SPACING_S` (10 s): live readings
    come 8.2-9.6 s apart at times, so 10 s would take a climb that began a
    reading before the overtake for a slosh. A guard of 0 stays no guard
    (`relight_guard_s > 0` now said: with the tolerance a 0-s guard would
    have held the 1-s band). **What 2.28.3's "0 s" really was:** of the
    three sloshes that start on the overtake's reading, 5 Dec 18:20:13 and
    6 Dec 01:12:43 were overtaken on the flow's report (held whatever the
    pairing); 4 Dec 17:49:14 was overtaken on the return's (flow 53.62
    against the return's 52.92, then 57.78), and was held only because that
    recording (the old sensors, rebuilt) gives both reports one timestamp:
    on the node's stream it would have been lit. Replayed old (da0c968)
    against new, every report as it came, ticks at 20 phases (scratch
    `r2284/replay.py`): the four fixtures identical; the history from 6
    Dec 16:15 three sloshes overtaken on the return's report, all set
    aside and dropped now: 6 Dec 18:08:02 (lit at 6 of 20 phases, not
    live), 20:25:59 (7 of 20, live at 20:27:00) and 7 Dec 11:09:34 (20 of
    20, live at 11:10:34, flame-out 11:11:13). Nothing else moves but the
    `pause_s` of the burn after each (6 Dec 18:37:19, 20:41:43, 7 Dec
    12:29:16, now from the real previous peak) and the time the previous
    burn's `ended_by` is given (its due time, not the phantom's flame).
    The live statistics booked the two live phantoms as burns (each with a
    flame-out and an ending not known): not repaired (see "Persistence").
    `booked_ending`'s `out <= command < overtake` reads the same report
    times and is left: a command between a reading's two reports would
    have to fall in those milliseconds, and no valve a command moves shows
    in the pipes that fast. The confirmation's two pictures already take
    reports under 10 s apart as one reading. Tests:
    `TestTheOvertakeOnTheReturnsReport` (`tests/test_relight_guard.py`,
    `tests/fixtures/pipes_2026_12_06_07_pairs.json`: every recorded value
    around the three, in three spans).
    **The confirmation** (`relight_confirm_s` 120 s, `_check_held`; the
    node's `boiler_relight_confirm_s`): a climb set aside is lit after
    all, timed at its own start (`BurnerEvent.confirmed`, `start_return_c`,
    `pause_s` from the peak, the burn's flow since the start kept for its
    peak), when from 120 s after it began the gap is still `off_gap_c`
    (3.0) on two **reports** 10 s or more apart (`CONFIRM_SPACING_S`: the
    node's two readings are 10 s apart; Home Assistant's two sensors report
    within milliseconds, so closer reports are one reading). **A tick never
    confirms** (`_evaluate(fresh=False)`; review of 2.28.3, A2): the node
    reads both sensors every 10 s, Roomstat knows only what was published,
    so a held value a tick re-reads is not a reading. Until the review the
    tick counted, and a slosh followed by silent sensors whose last report
    showed the flow 3.5 °C over the return was lit by two ticks (the
    reviewer's `case_stagnant`, `test_a_slosh_then_silent_sensors_with_the_gap_open_is_never_lit`:
    now held until the stale rule forgets it 15 min after the last report,
    never lit). On the 20-s stream a held climb whose rise eases under
    2.25 °C/min within its first 2 min is confirmed 140-160 s after its
    start (the first report at or after 120 s, then the next), timed at
    its own start; later when the pipes report less often. **A climb that
    keeps rising at 2.25 °C/min or more is not confirmed** (review of
    2.28.4, m1; documented in 2.28.5, the observer unchanged): `_flame_on`
    takes a climb's start as the lowest flow of the last 120 s, which slides
    forward on a steady climb, and `_hold` keeps a held climb's clock only
    while its start is the same, so the clock starts again at each slide;
    once the start has slid past overtake + 60 s the climb is lit as an
    ordinary ignition, about 180 s after it began, dated about 60 s late
    (the start it slid to) and not marked `confirmed` (the reviewer's
    `worst.py`: a burn ending at 850, the overtake at 850.012, the flow
    rising 1.2 °C every 20 s: FLAME_ON seen at 1030.012, timed 910.012,
    `confirmed=False`; the same on 2.28.3). It is lit, never sooner than
    the confirmation would have; matching a held climb by containment
    instead of an equal start would fix it in a later release. Any picture, a tick's
    included, with the gap under 3.0 drops it (the latest values show no
    flame), and a dropped climb is not set aside again (`_dropped_start`; the
    same climb seen again keeps its clock); an unusable reading decides
    nothing; a gap of `stale_s` forgets it; an ordinary ignition (a later
    climb past the guard) lights instead and forgets it; a restart forgets
    it (the observer is not saved; the start-up rule may light a burn under
    way at the first report). While held nothing shows it (`held_since`
    only): not lit, the status not firing. The six sloshes read -2.1 to
    +1.1 °C at the test and are dropped; no recorded climb is confirmed.
    This is not the rejected "confirming by the gap" below: that read every
    climb at 60 s (4 Dec 14:55:26 closes its gap within 60 s); this reads
    only a climb set aside, at 120 s, and 14:55:26 began before its
    overtake. **What reads a flame lit up to 3 min late** (traced): the
    controller's flame proof of a switch-on (`_flame_after`: the flame's
    `ts` within 300 s of the send, read at every step, so a confirmed flame
    proves it within the verify wait of 300 s for a flame lit up to about
    2 min after the send); the judges (first burn, S1 and S2 count from the
    event's `ts`; no-flame at 10 min); the buffer judge (`relight_ts` =
    `ts`); the controller's `_relight_return_c` for the buffer's early test
    (a confirmed flame's `start_return_c`, the return two minutes into the
    burn being warmer; ordinary flames unchanged, `hotwater_controller`);
    the room-burn firing time for a join (`now - flame_on_ts`, true as
    back-dated); the statistics (the burn opened at `ts` and integrated
    over the pipes they kept, 600 s; its start booked to the day of its
    flame, as for any back-dated start, up to 3 min instead of 2); the
    pause points (cut at the start, as for any ignition). Tested in
    `tests/test_relight_guard.py`. History, 2.28.0 to 2.28.2 (the fifth
    review's G): a climb within 90 s of the last burn's peak was no
    ignition once the return had overtaken the flow since that peak. When a call ends the zone valves shut and the pump's
    overrun through the bypass sloshes the loop: 5 Dec 18:20:13 (flow 56.75
    -> 59.4 -> 56.75, return 60.5 -> 54.9 -> 58.2, 2.69 °C/min) and 4 Dec
    17:49:14 (3.3 °C/min), both 50 s after the peak of a burn whose call
    ended; both were read as burns. The boiler waits 2.2-6.1 min after a
    stop (its manual); the shortest recorded relight started 129 s after
    the previous peak. A flame keeps the flow above the return, so a
    flame-out seen while the flame still burns is never followed by the
    wait (the next climb lights it again, tested); the plain "no ignition
    within N s of a flame-out" rule would have made such a mistake last N
    s. Rejected: confirming by the gap (4 Dec 14:55:26, a burn of the
    recording, closes its gap within 60 s as a slosh does; relights after a
    cut-out show gaps of 0.1-4 °C when seen), and a minimum peak or a
    sustained rise (14:55:26 peaks at 46.3 °C). Not caught then: a slosh
    after a burn whose flow peaked more than 90 s before the call ended (a
    plateau, as 5 Dec 20:06's; 6 Dec 12:47 came within 20 s of it): the
    overtake anchor of 2.28.3 covers it. The 4 Dec 12:16:48 hot-loop
    "flame" (a pump start before any burn, in the recording's own burn
    list) is unchanged. On 4-5 Dec the observer now finds 56 burns (the 57
    of the recording but 12:21:38, inside the hot-loop start; the slosh at
    17:49 had made up the count), every flame-on and flame-out of a real
    burn at the same time as before; the burn after a slosh now counts its
    `pause_s` from the real previous peak (4 Dec 18:46:40: 3377 -> 3496 s;
    5 Dec 19:13:14: 3121 -> 3231 s), and the call-ended burn's `ended_by`
    comes at its own time, 120 s after its flame-out, not at the slosh.
  - **A cut-out needs the cut-out range**: `ended_by` is `"call"` when the
    return overtook the flow, `"cut_out"` only when the flow reached
    `cutout_peak_c` (67.5 °C), otherwise None (not known; the statistics
    book it `unknown`, the judges and the buffer judge read nothing from
    it, so S3 stops a run only at a real cut-out). Before, every burn the
    return did not overtake was a cut-out (the 18:20 slosh at 59.4 °C, 4
    Dec 13:58 at 52.6 and 5 Dec 03:59 at 67.3, the last two ended by the
    call in the recording).
  - **How the statistics book an ending** (2.28.3; `boiler.booked_ending`,
    `BoilerStats.note_command`, `HotWaterManager._note_command`). The
    observer's `ended_by` is unchanged, and it is what the run judges and
    the buffer judge read (`_on_ended_by`: `call` → `CALL_ENDED`, `cut_out`
    unflagged → S3; the buffer judge: `call` → `no_relight`, `cut_out` →
    failed): control reads the pipes alone. The `ended_by` event now
    carries `flame_out_ts` and `overtake_ts`, and the manager tells the
    statistics (only them) the send time of every switch-on and hand-back
    that may have landed (`ok` or `unknown`; `not sent` is not told), at
    the call, under the lock. An ending of `call` whose first overtake came
    after such a command sent at or after the flame-out was reported (`out
    ≤ command < overtake`) is booked from the peak alone: `cut_out` at
    `cutout_peak_c` or more, else not known (the valve our command moved
    can make the return overtake the flow). An overtake seen at or before
    the command is the call; a command sent before the flame-out was
    reported (an S2, cap or room-call-ended stop while the flame burns:
    the boiler stops because of it) leaves the call. Why the statistics
    and not the observer, as first designed: (a) the judges read the
    observer's label, and a different label can stop a run differently
    (a buffer judge awaiting its relight's ending: `call` gives
    `no_relight`, `cut_out` a failure and the 30-min lockout); (b) the
    observer runs ahead of the steps (fed at report time; a step waits up
    to 85 s for a command), so a note could arrive after the ending it
    concerns, while the statistics take a step's events and the commands
    in step order. Evidence, 6 Dec 2026: 11:42:23 a buffer attempt switched
    the zone on at a room's flame-out report (on the readings the pads
    inflated: peak 73.5; corrected from the raw sensor, 65.5 °C, no
    cut-out and no fast flag) and the return overtook the flow 19 s later
    (11:42:43): booked `call` live, now not known. The 14:24 ending the
    brief cited was not this: the pipes showed no overtake after the S3
    hand-back (the return at most level with the flow), and the observer
    said `cut_out`; the statistics had settled it `unknown` first (below).
    On the recorded days through the real manager (4-5 Dec with the old
    windows, `cut_out` stop mode and Tado's own schedule; scratch
    `r2283/rig_labels.py`) no note changes any label. Not covered: a
    room's valve closing right after a cut-out (a room going heat → coast,
    a Tado zone's own end) moves the pipes the same way and is still read
    as the call: only Roomstat's own hot water commands are known.
  - **An ending is waited for from the flame-out** (2.28.3,
    `BurnRecord.out_ts`, `seen_out_ts`; `ended_by_wait_s` 180 → 240 s):
    the statistics settled an ending as not known 180 s after the burn's
    **peak**, but the observer gives it 120 s after the flame-out is
    **seen**, 19-120 s after the peak, at the next report or minute. 6 Dec
    2026 14:24: the 14:00 anchor's cut-out (peak 68.31 °C at 14:23:26, seen
    14:24:35) was settled `unknown` at 14:26:34, 9 s before its `cut_out`
    came (the last burn sensor read `unknown`, `cut_outs_today` stayed 4;
    the node counted it). The same lost 4-5 Dec's 07:38:45, 08:52:09 and
    09:34:32 (`call`), 13:00:23 (`cut_out`, the recording's own label) and
    5 Dec 20:06:12 (`call`), and 6 Dec 09:01:29 live. Now counted from the
    flame-out (a record saved before has none: its peak stands in), 240 s.
    The statistics run on the observer's own times (each step's
    `view.ts`, queued in observer order), so the ending, which rides in the
    first observer call at or after the flame-out + 120 s, is booked at
    the latest at the flame-out + 180 s with the 60-s tick, before any
    later step could settle it; 240 s leaves 60 s over that for a late
    tick. (A command delaying a step does not matter: the steps keep
    their own times; the review's B3.) The
    recorded days' cut-outs after 12:17 are 41, the recording's.
  - **The new stream** (0.6 °C steps, about 20 s apart; evening of 5 Dec,
    `tests/fixtures/pipes_2026_12_05_evening.json`, 17:15-20:53): 4 of 4
    burns and 2 of 2 cut-outs found, none invented (one before the slosh
    rule), labels right; flame-ons seen 35 s before to 34 s after the
    ignition read from the curves (the 60-s slope's baseline), flame-outs
    20-60 s after the end. A cut-out can be seen up to about 60 s after its
    peak (19:41:13: the flow held within 0.6 °C of its peak for a minute,
    so no report came), against the design's 19-50 s. The **store estimate** is a
  loop-decay fit with tau 190 s of the return pipe, plus 1.5 °C: there is
  no cylinder sensor, and hot water used since is not seen.
  Without a fit the estimate is the fixed figure for the stop
  (`STORE_C_BY_REASON`), which assumes the 64 °C flow setting and is not
  scaled. **The pipes at each stop are recorded, not used** (2.28.10; owner,
  12 Dec 2026 09:49: "Keep the table and we will get more readings today
  to populate it with various temperatures during the day"): the judge
  records the return and the flow at the stop and whether a room shared
  that burn (`RunSummary.stop_return_c` / `stop_flow_c` / `stop_shared`,
  `RunJudge._pipes_at_stop`), saved with the statistics' runs and shown on
  the last reheat sensor (attributes that change only with the last
  reheat; nothing on the water heater, no activity line, so every line is
  byte for byte as before). **Which reading:** a stop in a lit burn (S1,
  S2, a full cycle's limit or cap in a burn) the stopping step's, the burn
  lit `full_ignore_s` (90 s) or more (the pipes mix before); a stop after a
  burn ended (a cut-out, fast or from its ending; a cap between burns) the
  run's last burn's at the flow's peak (`BurnerEvent.peak_return_c`, new:
  the latest return report at or within `READING_PAIR_S` after the peak,
  from a return history of its own, `_RETURN_KEEP_S` 1200 s; the flow is
  `peak_flow_c`). Why the peak: it is the last reading of the steady burn;
  after it the pump carries the last hot slug round and the return climbs
  for 20-60 s (5 Dec: 61.1 at the 14:05:28 peak, 61.6 at 14:05:48, 55.6 by
  14:14:25). **Shared** (`_burn_shared`): a watched zone called, or was not
  known (`zones_unknown`), at a step of that burn while it was open, or the
  run joined it under way or it lit before the switch-on. None when not
  usable: a stale view, a burn still mixing (the burn before it says
  nothing of now), a value that is not finite, a stop decided away from
  the judge's own step (a restart past the timer, a buffer verdict taken
  before the step's update). Saved with the judge (`burn_shared`,
  `last_out_return_c`, `last_out_flow_c`, `last_out_shared`,
  `stop_return_c`, `stop_flow_c`, `stop_shared`); a 2.28.9 save takes its
  burns as shared and a stop it already decided recorded nothing; 2.28.9
  reads a 2.28.10 save (extra keys; 165 controller saves of the recorded
  day, none started fresh). Nothing in control reads it. **Why the
  estimate stays on the table** (the owner's first decision, 09:22, was
  the return + 0 as "the worst case"; checked before release): at a
  hot-water-only stop the return is the coil's outlet, warmer than the
  water the taps draw. 5 Dec 14:05:28 cut-out, tap 53.3 at 14:13: return
  61.1 (+7.8; the table's 54, +0.7); the same run at S2, 14:05:00: 60.6
  (+7.3; the table's 53, −0.3); the 10:45 window's last cut-out before the
  tap of 59.65: 63.6 (+4.0; the fit of a full cycle there 60.25, +0.6). The
  return is under the tap only where rooms share the burn (12 Dec: 57-59
  against 61.8). On the replays the hot-water-only S1/S2 stops record
  57.7-61.6 (table 53 and 55), shared ones 57.8-62.6. The owner's tap
  readings across the day are to populate the table. The replays (2.28.9
  against 2.28.10: the 4-5 Dec, 5 Dec evening, 6 Dec and 8 Dec fixtures,
  anchors 07:00 and 06:30 and the old windows, all seven full-cycle
  weekdays, with and without the recorded windows as outside heat, four
  tick phases: 504) give the same commands, stop reasons, times, estimates
  and lines. Not covered: the 11 Dec 23:30 tap of 55 (no recording); draws
  since the stop. Tested in `tests/test_stop_pipes.py`. **The return
  under 54 °C is condensing**; the statistics split every burn by that and by
  load (room heating, hot water, both: from the zones' heating %).
- **Reheats.** Anchors 07:00, 14:00 and 21:00. A run may start up to 60 min
  early, on a room's cut-out or a room burn already firing;
  a late anchor still starts when at most 30 min late; an anchor is skipped
  when a reheat ended within 90 min before it (also the minimum gap of the
  anchor, early, join and timed runs; a buffer run has none since 2.28.1).
  Rejected (design section 3, `decisions.md`): a **daily full cycle** (the
  owner decided weekly; hygiene needs no daily soak, as the store is already
  53-55 °C at the first cut-out), a **Tado backstop** block (owner: none;
  the accepted risk is that while Home Assistant, Roomstat or the Tado cloud
  is down nothing reheats the cylinder, which loses about 8 °C a day
  unused), **shadow mode** (the controller goes live on its first release),
  **bringing a run forward** or adding one after heavy use (capacity
  between runs comes only from buffer runs and the Now button), **firing the
  boiler through the hall thermostat** (`climate.home_home`: it can only
  add a call, never gate one, it heats the unvalved hall radiator, and every
  stop is followed by the boiler's anti-cycling wait), a **cylinder sensor**
  (none fitted; the store is estimated at each stop and the next run's first
  burn shows how much was used) and **stopping at a flow threshold** (on 5
  Dec 02:55 the flow reached 68.3 °C during a modulation step ten minutes
  before the real cut-out, with a 12 °C gap; the boiler's anti-cycling wait
  follows any stop, so nothing is gained).
- **When a run stops** (`hotwater_judge.py`, in order): S1 already full (the
  gap at most 7.5 °C, the flow at its setting, the rise at least 2 °C/min,
  only in the first 6 min, the first 90 s ignored); S2 efficient (flow at
  least the setting + 1.0, gap at most 7.5, held 60 s, light runs only: an
  adaptive rule drops it once the first burn reaches 30 min, a heavy use);
  S3 the first cut-out; S4 the call ended; S5 the cap at 75 min (4500 s). No
  flame within 10 min is retried once (the switch-on is sent again only if
  the zone does not show it; otherwise the judges just wait 10 min more),
  then handed back and booked as satisfied, the boiler's fault or the
  commands' (see "A run with no flame"). A run is a Tado timer of 75 min (a full cycle 7200 s), so
  a failure on our side ends it. A buffer run reads neither S1 nor S2 and
  ends when no room calls (see "Buffer runs").
- **The weekly full cycle** (default Sunday, the 07:00 run: `full_cycle_weekday`
  6, `full_cycle_anchor`; every 7 days, `full_cycle_interval_days`): the
  run carries on through the cycling and completes at the cut-out of a burn
  after a hot-water-only pause of at least 300 s, or 3600 s after the first
  cut-out. A cycle that does not complete stays pending and takes the next
  run of any kind but a buffer run (2.28.1, see "Buffer runs"); it is overdue at the interval + 2 days (a warning and a repair).
  The cylinder reaches 59-60 °C: the card and the water heater name it so
  that the baby's bath is tested by hand that day (owner). A buffer run
  can bring it there on any day: the water heater's
  `store_estimate_is_minimum` and a line say so (see "Buffer runs").
  **Two hours with the boiler burning are a full cycle** (2.28.9;
  `RunJudge.cap_reason`, `HotWaterConfig.full_cycle_limit_burn_s` 5400 s,
  not an option; owner, 12 Dec 2026: "I'd think that a simple - did we hit
  2 hours - is enough to cover it no? The boiler is way oversized."). A
  full cycle that reaches its limit (`full_cycle_timer_s`, 120 min) ends as
  `FULL_CYCLE_CAP` (the existing reason: a reheat, store 59.0 °C, done,
  `last_full_cycle_ts` its end, not pending, the next one due a week on)
  when the flame burned at least 90 min while the run was on
  (`RunJudge.burned_s`: each burn from the later of its flame and the
  switch-on to the top of its last fall, a joined burn from the switch-on,
  the open one to now; saved as `burned_s` / `burn_on_ts`, a 2.28.8 save
  counts its first burn and an open later one from the save's last step).
  `done_at_limit` / `limit_burned_s` (saved) tell it from the cut-out
  rule's `FULL_CYCLE_CAP`; its basis is `limit` (`BASIS_LIMIT`), the line
  `Hot water run ends: the full cycle's 120 min are up with the boiler
  burning for 120 of them: done, first burn 145.0 min`. Under 90 min it
  ends at `CAP` as before (pending; a reheat), the line `the run cap (the
  boiler burned only 46 of 120 min, under the 90 a full cycle needs at its
  limit)`. 90 min: half again the longest first burn recorded from a cool
  cylinder (62.6 min, 7 Dec; 58.5 from empty, 5 Dec 13:00), so the cylinder
  has had more than a reheat from empty at flow temperature, with room for
  about five relights' anti-cycling waits (2.2-6.1 min) in the other 30;
  it guards only against a flame that dropped out (a boiler fault). No
  flow, gap or return test (the owner rejected a more complex rule): the
  boiler modulates up to 25 kW, so a room sharing the burn never starves
  the cylinder. A cut-out's rules still come first (60 min after a first
  cut-out under an hour in). A restart past the timer judges the flame seen
  before Home Assistant stopped (`cap_reason(last_ts)`), not the time it
  was down. The timed mode (pipes stale) is unchanged: its 100-min cycle
  was already done at its timer (`TIMED_DONE`), the same answer. An
  ordinary or buffer run's cap, a stop by hand, and every recorded fixture
  day (none has a full cycle reaching its limit: all four pipe days, 7
  weekdays, both anchor sets, with and without the old windows, three tick
  phases, compared with 2.28.8 line by line and command by command) are
  unchanged. Evidence, 12 Dec 2026, the first weekly cycle: the 06:30
  anchor joined the living room's burn at 06:15 (lit 25 min), the room at
  100 % all morning, the boiler burned 146 min without a cut-out (flow
  64-66, return levelling at 57-59 from 07:10, gap about 7); 2.28.8 ended
  it at 08:15 at "the run cap", "the full cycle did not finish", and a
  buffer attempt at 08:16 cut out at 08:27; the tap read 61.8 °C at 08:45
  (one reading). Replayed in `tests/test_full_cycle_limit.py` (the bench
  and the real manager). **The one-off repair** (`HotWaterManager.
  _repair_full_cycle_at_limit` → `HotWaterController.
  repair_full_cycle_at_limit`, at start, after the start line): a cycle a
  build before 2.28.9 left pending at its limit counts as done, as of its
  end, when the cycle is pending with no run or hand-back on,
  `last_run_result` is `reheat`, the statistics' kept run that ended at
  `last_own_reheat_ts` (within 1 s) is no buffer or outside run, ended at
  `cap`, counted as a reheat, lasted 120 to 125 min (an ordinary run's cap
  is 75 min; a restart past a timer ends a run at its restart time),
  ended at most 7 days ago and after the last completed cycle, its first
  burn spanned it (`first_burn_s` at least its length), and the statistics'
  burn records give 90 min of flame inside it. One line (`The full cycle
  of 08:15 counts as done: it ran its 120 min with the boiler burning for
  120 of them (2.28.9)`); not pending afterwards, so it does not repeat;
  never raises. The statistics as stored (the run's `cap`, the controller's
  last reheat, the buffer run's) are not rewritten. **Not covered:** hot
  water drawn during the cycle (no cylinder sensor), one tap reading as
  the evidence, a boiler that burns at a low modulation for two hours
  with a room taking most of it (the owner's judgement: the boiler is
  oversized). A downgrade to 2.28.8 reads a 2.28.9 save (the judge's new
  keys are ignored, the basis `limit` is a string it shows as it is, and
  no new stop reason was added).
- **The boiler's flow setting** (2.28.9; owner, 12 Dec 2026: "Can you also
  make the boiler temperature configurable? Today we are targeting 64C I
  believe in all the internal design assumptions?"). The option
  `hw_flow_setting_c` (50-80 °C, default 64, `HotWaterConfig.
  flow_setting_c`) already set S1 and S2. Now also, as offsets from it
  (`parameters.observer_config_for`, built by the manager from the options;
  an options change reloads the entry): the observer's cut-out range
  `cutout_peak_c` = setting + 3.5 (`CUTOUT_PEAK_OVER_SETTING_C`; the boiler's
  overheat cut-out sits a fixed step over its setting, peaks 68.3-70.9 at
  64) and the start-up's burn under way `underway_flow_c` = setting - 6
  (`UNDERWAY_FLOW_UNDER_SETTING_C`); and the fill gauge's full end, the
  return's ceiling, setting - 2 (`GAUGE_FULL_UNDER_SETTING_C`, 62 at 64). At
  64 every number is exactly as before (`observer_config_for(64)` equals
  the defaults; tested). Not the setting's, left fixed: the observer's
  rates, gaps and fall (pipe movement), the store fit (the coil's decay),
  `condensing_return_c` 54 (flue-gas physics), the gas model (kW per K of
  gap), the buffer judge (it reads the return measured before the attempt),
  the statistics' reference profile (one recorded morning at 64; it cannot
  be scaled honestly), and `STORE_C_BY_REASON` (display: what a stop leaves
  depends on the cylinder's own thermostat, 60-65 °C, as much as on the
  flow, so shifting it would be a guess). The texts that say 59-60 °C or
  52-55 °C describe 64 °C and are not reworded. Set below 60 °C, the full
  cycle cannot reach 60 °C (the cylinder cannot exceed the flow): no rule,
  the option's help text and the README say so (2.28.10; 2.28.9 said
  "below about 64 °C", owner, 12 Dec 2026 09:23: "the warning should be at
  60C not 64C"). Tested in `tests/test_full_cycle_limit.py`
  (a synthetic cut-out at the setting + 5 is one at 58 and 70; at 70 a peak
  of 69, over the old 67.5, is not; S2 at the setting; the gauge; the
  options through the real manager and a reload).
- **Buffer runs** (`hw_buffer_lockout_min`, 30 min, the owner's choice): a
  room heat-up with a likely cut-out (the flow near its peak, the room
  boiler call alone) starts hot water to give the burner more to do. Judged
  successful at 6 min, or when the return falls 4 °C at 3 min; no relight in 8
  min; one attempt per heat-up episode; a 30-min lockout after an attempt
  that failed (the code since 2.28.0; this file said "whatever the verdict",
  which it never did) and, since 2.28.1, after a buffer run a cut-out ended.
  Each attempt and each room heat-up gets an **overlay verdict** in the
  statistics.
  **However recently a reheat ended** (2.28.1; owner, 6 Dec 2026 08:10,
  told that every extra run takes the cylinder above the ~53 °C a run
  leaves, up to the 59-60 °C of a full cycle, its thermostat at 60-65 °C:
  "That's fine, no? [...] Let it start again if the room ends up
  cycling"). Until 2.28.0 an attempt needed `min_gap_s` (90 min) since the
  last run that was not a failed attempt (`_last_non_buffer_fail_ts`, gone;
  a 2.28.0 save's key is ignored). The first live morning, 6 Dec 2026: the
  living room heated 19.0 → 20.8 °C from 06:00, the boiler lit 06:01 and cut
  out at 06:26:58 (flow 68.8); the 07:00 anchor started early at 06:27:59,
  flame 06:29:57, the flow at 65.0 from 06:41 to 06:56 with the return 55 →
  58.4, and ended at the efficient point at 06:57:26 (first burn 27.5 min,
  store estimate 53 °C); then, with no hot water, the flow climbed 65 → 69.7
  and the boiler cut out at 07:04:35, relit 07:07, cut out at 07:10:03,
  relit 07:12:52, and the room's valve shut at 07:13:05: no attempt, the
  reheat 7 and 13 min old. The gap guarded the cylinder against more heat
  right after a reheat, and kept a reheat's successor from a flicker run
  (below); the ping-pong it also prevented is now bounded by the episode
  rule, the lockout (after a failure or a cut-out only: a run the room's
  call ended sets none) and the spacing (below).
  **What starts one now** (`_buffer_trigger`): buffer runs on, the pipes
  fresh and not in the timed mode, no run of ours on and no `auto` waiting,
  the zone showing no heat, not off in the Tado app, not reduced away mode;
  a `likely_cut_out` with a watched zone calling and no room gone from heat
  to coast or stop in the last 3 min (`buffer_room_stop_guard_s`); no
  lockout; at least `buffer_min_spacing_s` (600 s) since the last buffer
  run ended, whatever its ending (`_last_buffer_end_ts`, saved; review 7
  NOTE 7: insurance against an episode-rate ping-pong, where a run the
  room's call ended sets no lockout); a room's heat-up counter moved since
  the last attempt. Kept: the
  episode rule (with the run lasting the episode, one attempt is what the
  owner asked for; a run a cut-out ended leaves a cylinder that takes no
  more), the lockout, the guard, the rest. **A buffer run is never the
  weekly full cycle** (`_start`; 2.28.0 made it the cycle when one was
  pending or overdue): it ends with the room's call, which a cycle to 59-60
  °C must not; the pending cycle takes the next run of another kind. A
  2.28.0 save with such a run in progress loads it as a buffer run (its
  7200-s Tado timer as sent; the cycle stays pending).
  **How it stops** (`RunJudge.room_buffer`, from the kind, nothing saved):
  until 2.28.0 a buffer attempt that helped "carried on as an everyday run"
  and S2 ended it; right after a reheat the cylinder is at the efficient
  point within minutes (5 Dec replayed with the old windows as anchors:
  the 06:30:51 attempt, 3.5 h after the 02:45 reheat, ended at S2 at
  06:35:59), so the room cycled again and the episode rule
  blocked a second try. Now S1 and S2 are not read for it, and it ends at
  the first of: the buffer judge's failure (a cut-out within 6 min of the
  relight: `buffer_failed`, lockout) or no relight (`buffer_no_relight`);
  **no watched zone calling for `buffer_room_end_hold_s`** (240 s;
  `ROOM_CALL_ENDED`, `room_call_ended`, the line `Hot water run ends: no
  room has called for heat for 4 min`: its job is done; before the relight
  booked as `no_relight`, after it as `success`; while the hold runs the
  phase reason reads `buffer run: no room calls; ends at 07:17 unless one
  calls again`, also while the attempt is still judged (the phase then
  stays `buffer_trial`), with the minute the run ends in, rounded up
  (`_hhmm_up`: the step that ends it comes at or after the hold's end).
  2.28.5, display only (`_run_phase`): 6 Dec 2026 the second bedroom
  stopped calling at 18:59:57 and the reason read "judging the buffer
  attempt" until the verdict at 19:01:45, then "ends at 19:03" for a run
  the 19:04:01 step ended); a cut-out (S3, `cut_out`: the cylinder takes no more, the
  lockout, the line `Buffer run: a cut-out with hot water on, the cylinder
  takes no more; no buffer attempt for 30 min`); the call ending (S4); the
  cap (75 min). A cut-out and the room's end in one step is the cut-out.
  Any watched zone calling (another room, or the extra zone) carries it on.
  **A cut-out right after the room's load went is the room's** (2.28.6,
  `room_left_before`, `buffer_room_gone_s` 180 s; the controller's
  `_track_load`, `ControllerInputs.rooms_shut`, the manager's
  `_room_shut`; `buffer_room_gone_min_s` 30 s, the review's MINOR 3): with
  no zone calling, a buffer run's cut-out seen 30 to 180 s after the load
  went ends the run as `ROOM_CALL_ENDED` (not a reheat, no lockout, no store
  estimate; `_buffer_cut_out_ts` is set, review MINOR 1: the run did end at
  a cut-out with hot water on, so a "no flame" at the next anchor keeps the
  words "a buffer run ended at a cut-out at 04:54, so the cylinder may
  simply be full: if the taps run hot, nothing is wrong", within the 9-h
  age; words only, nothing else reads it), and an
  attempt still being judged ends as `no_relight` ("the room's call ended
  N s before a cut-out"), not as a failure. The line: `Hot water run ends:
  the room's call ended (Second Bedroom Thermostat stopped calling 105 s
  before a cut-out: the room's valve closing, not a full cylinder), first
  burn 20.5 min`. When the load went: the step at which the last calling
  zone stopped calling, or, if earlier, the moment its Roomstat room went
  to coast or stop from another mode (the regulator commands the valve
  shut; the cloud's heating % follows 30 s to 3 min later), so a zone
  whose room shut its valve within the window no longer counts as calling
  for this rule whatever its % shows; past the window the % is believed (a
  valve that kept heating after its off does show, the lost-off check's
  evidence). A zone that left because its sensor stopped reading
  (`zones_unknown`) is no valve closing. A cut-out seen before the load
  went, or at the same step (the order is not known), is the cylinder's,
  as since 2.28.1, and so is one seen less than 30 s after it: a Tado valve
  answers its command 6-13 s late and takes about 1.5 min to close, the
  flow must climb to the cut-out, and the flame-out is seen 20-60 s after
  the peak. **The lower bound's evidence:** 5 Dec 2026 19:42 (the evening
  fixture), the living room's regulator went to coast at 19:42:04 and its
  zone read 0 % at 19:42:11, but the flow had peaked at 19:41:13 (69.44 °C)
  and the flame-out was seen at 19:42:13.3: 9 s and 2 s, a cut-out the
  valve did not cause (the review replayed it as `room_call_ended` at tick
  phase 11; live, the manager steps on the shut and the zone event, so it
  would have been one at every phase); with the bound it stays
  `buffer_failed` at every phase. 8 Dec 04:54: 105 s from the regulator,
  74 s from the 0 %. 30 s leaves 21 s over 5 Dec from the regulator (28 s
  from its 0 %) and 44 s under 8 Dec from its 0 % (75 s from the
  regulator). Only buffer runs: an anchor, early or join run stops at its
  first cut-out as before, and the full cycle's first cut-out keeps the
  event's own time (an unflagged one: its ending, the flame-out + 120 s;
  review MINOR 5: only the buffer-run rule reads `flame_out_ts`). **Evidence:** 8 Dec 2026, a buffer run from
  04:32:14 (the second bedroom's cut-out, the room in a Boost by hand,
  100 %), helped at 04:40; the Boost ended, the room's regulator went to
  coast at 04:53:08.8 (stop at 04:53:42) and its zone read 0 % at 04:53:39
  (Roomstat's refresh 30 s after its command); the flow, at 67.2 °C on a
  boiler modulated for two loads (gap 7.5), climbed to 68.19 at 04:54:23
  and the boiler cut out, seen at 04:54:53.47: 104.7 s after the command,
  74.4 s after the 0 %. 2.28.5 logged "Buffer run: a cut-out with hot water
  on, the cylinder takes no more", booked a reheat (store estimate 54 °C)
  and the lockout; with that reheat the 06:30 anchor could not start early
  or join before 06:24:53 (its 90-min gap), so the living room's 06:23:14
  cut-out started a buffer run in its place, the anchor came while it ran,
  and at its end (07:04:32, the false cut-out above) it was "missed (more
  than 30 min late)". The other recorded cut-outs with no zone calling: 5
  Dec 19:42 (no hot water) 2 s, and 7 Dec 07:27 (the 06:22 early run after
  a 62.6-min first burn, left as it is: an early run's S3) 48 s after a
  zone's 0 %; the full-cylinder cut-outs with hot water alone (6 Dec 14:24,
  7 Dec 14:39) came 97 and 123 min after the last call; every buffer
  failure on record came with a room calling (7 Dec 08:05:41, the living
  room), which the rule does not touch. 180 s is the stop guard's own
  figure for the same physics (`buffer_room_stop_guard_s`: a cut-out within
  3 min of a room's stop is that stop's), 75 s over the 8 Dec case from
  Roomstat's own command, and under the 240-s hold, so a cut-out late in
  the hold is still the cylinder's. **Honest note, the accepted residual
  (review MINOR 2):** the pipes at 04:54 also say the cylinder was warm
  (the return 61.4 °C, the gap 7.5 with two loads, after two buffer runs
  that night), so the cut-out would probably have come within minutes
  anyway; it is not booked because it does not measure the cylinder. If a
  buffer run did take the cylinder to its thermostat (60-65 °C), the next
  anchor's switch-on finds a cylinder that does not call: the boiler does
  not fire, S1 and S2 never act, and the run ends `no_flame` after 20 min
  (two `no_flame_s` windows) with the `no_flame` warning and the
  `hw_no_flame` repair, whose line then says the buffer run's cut-out may
  mean a full cylinder ("if the taps run hot, nothing is wrong"). It books
  no reheat, so a night of such runs leaves the 12-hour no-reheat check to
  the anchors (a satisfied run counts only after a full cycle). Unlikely
  (the cylinder loses about 8 °C a day), and an alarm with the right
  words rather than silence; 2.28.5 booked the cut-out as a reheat instead
  and skipped or held off the anchor.
  Rejected: carrying the run on under the hold (the boiler is in its
  anti-cycling wait; a relight for hot water alone in the hold's last
  minutes would be handed back mid-burn, and the anchor does the reheat
  properly); a new stop reason (the run did end because the room's call
  ended, and `room_call_ended`'s bookkeeping is exactly the one wanted; the
  line says why); reading the cut-out's peak or the return (no recording
  separates a load change from a full cylinder on them); applying it to
  anchor, early and join runs (the owner's scope: buffer runs only).
  **Statistics:** unchanged and honest as they were: the burn is still a
  cut-out (the boiler did cut out), and the overlay verdict still counts it
  against the attempt ("1 cut-out against 3.6 expected", as live): with no
  hot water the room's valve closing would have ended the burn by the
  call, so the cut-out is the overlay's. Saved with the controller
  (`load_calling`, `load_left_ts`, `load_left_names`; a save from before
  reads none, 2.28.5 ignores the keys): a restart between the room going
  and the cut-out keeps the moment; a save from while the room called whose
  zone reads 0 at the first step after the restart takes that step as the
  moment (no earlier one is known), so a cut-out within 3 min of a restart
  reads as the room's (the safe side). Not repaired: the 8 Dec 04:54:53 run
  as stored (a `cut_out` reheat in the statistics' runs, the
  `last_reheat` of the night until 07:04), and the missed 06:30 anchor.
  Anchor, early, join, timed, arrival, button and full-cycle runs stop as
  before.
  **The hold and the zones not known** (review 7 MAJOR 1). Until this
  round one reading ended the run: the Tado sensors are
  `CoordinatorEntity` sensors, so a single failed refresh marks every zone
  unavailable until the next, `_float` read that as 0, and the run ended
  within seconds (the reviewer's rig: unavailable at 06:40, the `auto` at
  06:40:00, no new attempt in the episode); a valve pulsing in hold can
  also read 0 for one poll. Now (a) the manager reads each zone as calling,
  not calling (a real 0, or an extra zone on its no-heating circuit) or
  not known (its heating sensor, or the extra zone's circuit select,
  unavailable, unknown or missing: `_zone_reads`), and a zone not read
  keeps its last reading for `zone_unknown_keep_s` (600 s), **both ways**
  (`_zone_states`, `_zone_known`, not saved: after a restart a zone not
  read has no last reading): kept calling is in `zones_calling`, kept not
  calling is known not calling; only a zone with no reading in the keep
  time is in `zones_unknown`, one that may call. Both ways since the delta
  review (D-MAJOR 2): with "every zone not read now" in `zones_unknown`,
  the fifth review's outage (the 07:00 write lands, its zone read raises,
  and one Tado coordinator marks the zone and the rooms' heating sensors
  unavailable together) left the 07:01 flame no proof, so the reheat was
  lost, `hw_no_flame` came on a healthy boiler, and at 90 min a second
  switch-on went onto a full cylinder (`TestTheOutageWithTheRooms`: now
  one switch-on, the reheat booked at 07:27, no warning, at 60 and 90
  min). The readers, and a zone with no reading for longer than the keep
  (every sensor unavailable for good), each bounded:

  | Reader | Reads | Kept (≤ 600 s) | No reading in the keep |
  |---|---|---|---|
  | buffer run's end | `zones_calling` | as last read | not calling: the run ends after the hold (≤ 600 + 240 s + a step after the last reading) |
  | buffer and early attempts, a join | `zones_calling` | as last read (a stale "calling" can start one at another caller's cut-out) | not calling: nothing starts |
  | flame proof of a switch-on (`_confirm`) | `zones_calling`, `zones_unknown` | as last read | may call: no proof by flame; the zone's own state confirms (an anchor confirms when Tado is back; a write that had filled the cylinder then ends as `no_flame`, an alarm, never silence) |
  | full cycle's pause (judge `zone_unknown`) | both | as last read | may call: the cycle completes at its 60-min cap |
  | boiler status, statistics' load split | `zones_calling` | as last read (up to 10 min of burner time booked to "room") | not calling |

  The other direction of the keep (the second delta review's MINOR 3): a
  kept "not calling" hides a zone that starts calling while its sensor is
  unavailable, for up to `zone_unknown_keep_s` after its last reading.
  Within that time a room's burn lit within `flame_confirm_s` of our
  switch-on can confirm it by flame, so the run is judged and its first
  cut-out (the room's) is booked as a reheat even if the write did not
  land, and the full cycle's pause can count as hot water only and
  complete the cycle early. It needs an outage and a room starting in it,
  and lasts at most 600 s; 2.28.0 read an unavailable zone as 0 with no
  time limit.

  A heating sensor removed for good stays without a reading: no proof by
  flame and the full cycle by its cap, as above; the entity-gone repairs
  name it. A real 0 means what it meant. (b) The hold: 240 s outlasts one cloud poll's 0
  (the owner's 3-min refresh, 30 s after each command; Home Assistant's
  own interval is 5 min while a zone heats, so a 0 that stands a whole
  5-min poll would still end the run). Its start
  (`RunJudge.room_end_since`) is saved with the judge; a save without it
  (2.28.0) starts the hold again at the first step after the restart. The
  cost: hot water on for 4 min more after a room really stops (the
  cylinder takes it, or S3 ends it at a cut-out). Through the manager
  (`tests/test_hotwater_buffer_zones.py`, steady pipes after 06:40): the
  sensor unavailable for 2 min, or one 3-min poll at 0: the run goes on;
  unavailable for good: it ends 600 + 240 s after the last known reading;
  the room at 0 for good: 240-300 s after (the next step past the hold).
  **Bookkeeping:** `room_call_ended` is not a reheat (`_REHEATS`, no store
  estimate): how full it left the cylinder depends on how full it was, so
  `last_reheat`, the skip rule, the 90-minute gap of the other runs, the
  arrival's age and the store estimate read the reheat before it; the next
  anchor runs, and S1 stops it if the cylinder is full. A buffer run ended
  by a cut-out, a failure or the cap is a reheat as before. A buffer run
  claims no saving against the old schedule (not a window kind) and makes
  one overlay event. **The store estimate is a lower bound after one**
  (review 7 MINOR 3): the water heater's `store_estimate_is_minimum`
  (`HotWaterController.store_estimate_is_minimum`, saved, a 2.28.0 save
  reads false) is true from the end of any buffer run that saw a flame
  (whatever its ending) until the next reheat of another kind that books
  an estimate, and the run that turns it on (only that one: the delta
  review saw it 3-6 times a day) writes the line `The cylinder may now be
  hotter than the store estimate, up to its thermostat (60-65 °C): test
  bath water by hand`; it changes only when a run ends (recorded). No
  temperature is invented: the estimate itself is unchanged (a cut-out
  books 54 °C).
  **Evidence:** the morning's pipes (`tests/fixtures/pipes_2026_12_06_morning.json`,
  every recorded value 05:55-07:30) replayed: the early run at 06:27:59
  and its efficient stop seen at the 06:58:00 tick (the live 06:57:26 was
  the manager's own 60-s phase); the 2.28.0 rule refuses the cut-outs seen
  at 07:05:05 and 07:10:23 for the gap alone; 2.28.1 starts an attempt at
  07:05:05. After it the recording is open loop (a boiler that got no hot
  water), so its verdict there means nothing. Closed loop
  (`tests/hotwater_house.py`: a room load below the burner's minimum, a
  coil, round numbers, not fitted): the same morning gives the early run
  06:24:50-06:51:10 (efficient), an attempt at the first cut-out after it,
  07:03:10, the flame on from the 07:05 relight with S2's picture held, no
  cut-out, and the end at 07:17:00, the hold after the room's call ends at
  07:13:00 (the 2.28.0
  rule: the room cuts out at 07:03 and 07:09 with no attempt); a cylinder
  at its thermostat fails 5 min after the relight with the lockout; one at
  56 °C carries the room 39 min, to its thermostat (62 °C), then the cut-out
  ends it with the lockout, and the room's next heat-up gets an attempt.
  **Ping-pong bounds** (the reviewer's closed-loop scenarios,
  `review7/scen.py`, rerun): a room pulsing 10 on / 4 off with every call a
  new episode, 24 commands in 3 h before, 8 now (the hold spans the
  4-min gaps, so one run carries several calls until a cut-out, then the
  lockout); 10 on / 6 off, 10 commands in 3 h (the spacing and the
  episode rule: one attempt per run end + 10 min at most); two rooms
  alternating, back-to-back heat-ups: 8 in 4 h (the lockout); one 0 poll
  or a 2-min unavailability mid-run: 2 (one run to its cut-out).
  **Downgrade:** 2.28.0 cannot read `room_call_ended`: a save taken
  between such a stop's `auto` and its answer makes 2.28.0 start its
  controller state fresh (review 7 MINOR 6; downgrades are not supported).
  **Not verified:** live; how often the zones' heating % reads 0 or
  unavailable during a real heat-up, and for how long; how hot the
  cylinder gets in a long heat-up (the model's 62 °C is its thermostat;
  the owner accepted 59-60 °C and more). Rejected: counting
  `room_call_ended` as a reheat (the next anchor could be skipped on a
  cylinder a short run barely warmed). (Until review 7 this file rejected
  a hold "since a short hold changes nothing"; a hold longer than one poll
  does absorb a single 0 poll, and that reason did not consider an
  unavailable sensor at all.)
- **Away, vacation, off.** Away mode: runs "all" (the schedule as at home,
  plus an arrival run when someone is due in 45 min or close and the last
  reheat is over 4 h old) or "reduced" (one run every 12 h). **Vacation**
  (the water heater's away mode): no runs; a full cycle on the way home.
  **Off**: one `auto`, then at most the two verify re-sends (only while the
  zone shows heat for the whole 5 min after it), then nothing (the schedule
  being off, the cylinder cools); heat that comes after the zone was seen
  without heat is the owner's and is left alone. No shadow mode and no Tado
  off command are sent anywhere. A Tado schedule block is not seen by
  Roomstat (it shows `auto`): the owner keeps the Tado hot water schedule
  empty. An OFF the owner sets in the Tado app is respected (below).
- **The owner's OFF in the Tado app** (fifth review MINOR 4; the zone
  `off` with its overlay sensor on, `termination: TIMER` for a timed OFF,
  seen live 5 Dec 21:15; `HotWaterManager.tado_held_off` from
  `_sync_water_heater` and `_overlay_on`, `ControllerInputs.tado_held_off`,
  the controller's `_held_off`, saved): while it lasts nothing is sent, no
  switch-on (anchor, verify re-send, owed try, no-flame retry: the gate is
  `_send_switch_on`) and no `auto` (`_begin_stop` closes the run without
  one, a waiting hand-back is dropped in `_due_command`, Roomstat's own Off
  sends none, `_advance_handback`). No early, join or buffer run starts.
  A run whose time falls in it (`_Run.held_since`, saved) waits and starts
  when it ends, until its deadline (`_held_deadline`: a scheduled run's
  owed deadline, the next anchor less 90 min, at most 6 h; any other
  run's retry window); past it, one line (`Hot water run given up: hot
  water was switched off in the Tado app until its deadline …`), booked as
  `mode_off` (not failed, no warning, no repair) and the 12-hour check does
  the rest (it may fire: that is right). A run of ours that the zone has
  not shown waits the same way, its switch-ons void (the app's off
  overrode whatever landed). **Its own confirmed run** that the app's off
  ends (`_hold_for_app`) is over: booked by what its judges saw as
  `call_ended` (the judge's S4, "also the Tado timer or the app"), so not
  a reheat (the cylinder may be short: the next anchor runs), no `auto`,
  no re-send, one line. The **Now** and **Full cycle now** buttons are
  refused: `hot water is switched off in the Tado app (end that off in the
  app, or let its timer run out, then try again)` (a timer would end the
  owner's explicit choice). Shown as the phase `tado_off` ("Off in the
  Tado app" on the card and the state sensor) and an activity line when it
  starts and ends; not a warning, no repair (the owner's doing). Without a
  working overlay sensor (missing, unavailable) an `off` is read as no heat,
  as before, and an anchor switches the zone on over it. Tests:
  `TestTheAppsOffOnTheController`, `TestTheAppsOffThroughTheManager`.
- **Stop by hand** (2.28.7; owner, 9 Dec 2026, during the 21:00 run: "Is
  there a way to terminate the hot water early? No button I can see" …
  "Add me a button on the hot water card"; until then only the Tado app's
  timer could end a run). `HotWaterController.stop_by_hand`, the
  `button.roomstat_hot_water_stop` entity (`HotWaterStopButton`, always
  available like Now, refusing with the reason), the service
  `roomstat.hot_water_stop` (no fields: the counterpart of
  `roomstat.hot_water_run`, as the Stop button is of Now; nothing else was
  added to the API), the manager's `async_stop_run` (under the lock, the
  zone's app-off read at the press) and the card's Stop pill.
  - **What it ends:** the run of ours that is on, any kind (anchor, early,
    join, buffer, timed, arrival, the vacation's return, a button run, the
    full cycle), in any state (calling, unconfirmed, owed or retried,
    waiting for its flame or its no-flame retry, burning, past the first
    cut-out). A run any of whose switch-ons went out (`_may_have_landed`:
    judged, confirmed, out now, sent, or owed, whose proof of not landing may
    be the zone's unavailability alone) is handed back by the ordinary
    `auto` (`_begin_stop`, reason `stopped_by_hand`, with the outcome,
    retry, verify and restart rules of any stop; never a Tado OFF); one none
    of whose switch-ons went out (each could not be sent, or none tried
    yet) is closed with nothing sent. No switch-on goes out for it again.
    An `auto` too many costs a Tado call and hands back to Tado's schedule
    (at Off); one too few leaves the zone heating up to 75 min.
  - **Refused** (`Decision.refused`, a line `Hot water run not stopped:
    …`, the button and the service raise `hw_stop_refused`, nothing
    changes): no run of ours (idle; switched off; vacation); a hand-back
    already on its way; **heat someone else started** ("end it in the Tado
    app": the design leaves outside heat to run and observes it, ending only
    a MANUAL one after 75 min; it may be the owner's or an automation's
    explicit choice, and the button is Roomstat's Stop, as the calling
    sensor is Roomstat's call); the owner's OFF in the Tado app (nothing of
    ours is on; an `auto` would end that off; a run of ours waiting for it
    starts when it ends, which the message says); a command still out (in
    practice never: commands go out under the manager's lock).
  - **Bookkeeping** (`StopReason.STOPPED_BY_HAND`, not in `_REHEATS` or
    `STORE_C_BY_REASON`): stopped at any moment, from before the flame to
    past the first cut-out, it tells nothing certain of the store, so
    nothing is booked that may not be there.

    | What | A stop by hand |
    |---|---|
    | reheat (`last_reheat`, store estimate, skip rule, 90-minute gap, arrival's age, 12-hour check) | not one: they read the reheat before it; the next anchor runs and S1 stops it if the cylinder is full |
    | the anchor it served (anchor, early, join, timed) | consumed at its start, as ever: it does not run again |
    | an anchor that came due while it ran (a button, buffer, arrival or return run spanning one) | served by it (`_serve_anchors_by_stop`, a line `07:00 run at 07:00 not started: it came due during the run stopped by hand`): no late start seconds after the press |
    | the next anchor after the press | at its own time (the line always names it: `the next scheduled run: 21:00`, `tomorrow 07:00`) |
    | a long gap | said: when the next scheduled run is more than `HAND_STOP_GAP_WARN_S` (6 h) away or the 12-hour no-reheat alert comes first, the line adds `no hot water run before 14:00: press Now if you need one (the 12-hour no-reheat alert comes at 09:30)` |
    | early and join starts, buffer attempts, the arrival run | none for `hand_stop_hold_s` (30 min, `hand_stop_until`, saved) |
    | Now, Full cycle now | not held off (the owner asks) |
    | a full cycle | stays pending, as an incomplete one, and the next **scheduled** run is it (anchor, early, join, timed, arrival: their `full` is decided by `full_cycle_due`; a Now run and a buffer run are never the cycle): the line says `the full cycle stays pending: the 14:00 run will be it`, in place of the generic `The full cycle did not finish: the next run of any kind will be it` (that older wording, for a cycle that did not finish by itself, is left as it is: it is in the replays compared byte for byte) |
    | `last_run_result`, `_last_own_reheat_ts`, `no_flame`, `satisfied` | unchanged (it says nothing of the cylinder) |
    | `consecutive_failed_runs` | cleared if it saw a flame (as any run), else unchanged: not a failed run |
    | `switch_on_unconfirmed`, `switch_on_not_taken` | as at any end (a switch-on the zone never showed, Tado not taking one: still the commands' problem) |
    | a buffer run | its spacing from the end, the store estimate a lower bound once it saw a flame, no lockout of its own; an attempt still judged is booked `stopped` in `buffer_attempts_today` |
    | statistics | the run summary with `stopped_by_hand`, `counts_as_reheat` false: no window saving (`run_saving`; also in `NO_CREDIT_REASONS`); a buffer run's overlay event as any |

    **A stop can leave a long gap** (2.28.7 review, MINOR-1): it books no
    reheat, and serves the anchor its run consumed or that came due during
    it. The last reheat 21:30, a Now run 06:59:30 stopped 07:00:35: the
    07:00 anchor is served, nothing reheats until 14:00 (about 17 h), and
    the 12-hour no-reheat alert (an error repair and a notification) fires
    at 09:30 after a deliberate press; stopping any morning run (anchor,
    early, join: their anchor was consumed when they started) does the
    same. That is the price of the two rules (no reheat booked that may not
    be there; no late start after the press), and it is said, not changed:
    the line names the next run and warns (above); the alert is true.

    Why 30 min of hold and the anchor at its own time: the hold keeps a
    room's cut-out seconds after the press from starting a buffer attempt
    (the episode rule does not stop one after a non-buffer run) or an early
    start; 30 min is the owner's buffer lockout and the late-anchor window.
    Rejected: skipping the next anchor too (with no reheat booked the
    cylinder could go 7 h or more with nothing to make sure of it: a
    newborn's bath), delaying it to the hold's end (a start 30 min after the
    press, a surprise), booking a stop past the first cut-out as a reheat
    (a full cycle stopped there has heated, but the next anchor's S1 costs a
    few minutes at most, while a wrong reheat skips a run), the existing
    buffer lockout for the hold (it would say "buffer" for early and join
    starts too, and its option is the owner's for failures), a confirmation
    on the card (only Boost confirms), handing back outside heat (above), a
    `stop` field on `roomstat.hot_water_run` (a run service that stops).
  - **`run_can_stop`** (water heater attribute, unrecorded; `can_stop`): a
    run of ours, not observe-only, no hand-back pending, not the app's off,
    in auto, not on vacation. It changes only with the phase, its reason or
    `run_full_cycle` (a run starting or ending, its hand-back, the app's
    off), so it adds no row (`TestTheRecorder` in
    `tests/test_hotwater_stop_entity.py`).
  - **Restart and downgrade:** the stop rides with the run and its `_Stop`
    in the state Store; a restart before the `auto` was answered sends it
    again (`_resume_run`), `hand_stop_until` is saved (clamped to the hold;
    a save from before has none). 2.28.6 cannot read `stopped_by_hand`
    (`StopReason`): a save taken between the press and the hand-back's
    answer (the run's judge and summary hold it) makes 2.28.6 start its
    controller state fresh, as 2.28.0 did with `room_call_ended`; once the
    `auto` is answered nothing in the state Store holds it, and the
    statistics keep it as a string, which 2.28.6 reads (no saving).
    Downgrades are not supported.
  - With Stop never pressed nothing changes: every fixture day replayed
    through the controller (4-5 Dec, 5 Dec evening, 6 Dec morning, 8 Dec
    morning; three tick phases; with and without the old windows) and the
    recorded days through the real manager on the rig give the same
    commands, lines and run summaries on 2.28.6 and 2.28.7 (scratch
    `r2287/same_commands.py`).
  - Tests: `tests/test_hotwater_stop.py` (HA-free: every state and kind,
    the hand-back's outcomes, refusals, the anchors, the hold, what a stop
    leaves alone, the clock, restarts and saves),
    `tests/test_hotwater_stop_entity.py` (the real manager: an anchor stopped
    mid-burn by the button and the service, the next anchor, a crash with
    the hand-back out, an unknown hand-back, a buffer run, an owed run, a
    switch-on never sent, heat from the app refused, the recorder), the
    services in `tests/test_hotwater_setup.py`, the card in
    `tests/test_card_status.py` and, rendered in Chromium,
    `tests/test_card_render.py` (with `tests/card_render.js`, a helper, not
    a test module; skipped without Node, Playwright or its browser): the
    text's width with and without the pill at the phone's 2 and 1 columns
    and a 4-column desktop, "· problem" always shown, the heights, a double
    tap, a press beside the pill, a long press, a right-click.
- **Timed mode** (the observer stale for `STALE_GRACE_S`, 300 s: so 20 min
  of pipe silence, the observer's 15-min `stale_s` plus the grace, or 5 min
  of a sensor reading unavailable or out of range): the controller cannot see
  the burner, so it runs a 45-min timer at each anchor and a 100-min full
  cycle; back to the observer when the pipes report again.
- **A command's outcome: the zone's state is the truth, a call's result only
  a hint** (third review B1, m2, m3, m4; 2.28.0). Home Assistant's Tado
  services set the overlay and then await a full Tado refresh (several cloud
  calls) before they return, so a call can time out, or raise, after its
  overlay landed. Before this, a timed-out switch-on was "failed": the run
  was never acked or judged and a scheduled run re-sent the 75-min timer
  every 1-5 min for hours (the reviewer's replay: 83 switch-ons, 6 h of
  continuous heat), and a timed-out `auto` was re-sent every step (39 times;
  after Off it ended a timer the owner started 2 min later).
  - **Three outcomes** (`OUTCOME_OK`, `OUTCOME_NOT_SENT`, `OUTCOME_UNKNOWN`;
    `HotWaterManager._async_send` → `command_result`, a bool still reads as
    ok / not sent): **not sent** (the water heater entity missing,
    unavailable or unknown, `_heater_unavailable`: nothing went out; HA's
    entity services skip such an entity without an error) is the only
    certain failure; **unknown** is a call that was sent and timed out
    (`HW_COMMAND_TIMEOUT_S`, **60 s**, not the rooms' 10 s) or raised, and a
    command the manager never answered (`RESULT_TIMEOUT_S`, 120 s). Unknown is
    handled as ok: the zone decides. `last_command` carries the outcome (the
    water heater's `last_tado_command.outcome`).
  - **A switch-on that was sent** (ok or unknown, `_note_sent`) makes the run
    judged from that send (`_Run.live`, `first_sent_ts`; the judges are
    restarted only on the first send after attempts that could not be sent,
    `_go_live`, when they had seen nothing). **Confirmed** (`_confirm`, at the
    start of every step) by the zone showing heat that is the run's own
    (`_heat_is_new`, fourth review MINOR 5: heat already shown when the
    series of switch-ons began, `_Run.heat_at_send`, from the last step or,
    for a button, the zone read at the press, `request(tado_heat_shown=…)`,
    may be the previous run's inside its hand-back's lag; it counts only once
    the zone was seen without heat since the first send, `tado_off_seen_ts`,
    or once `HW_STATE_LAG_S` has passed since it and the previous hand-back,
    `stale_auto_ts`, is settled), or, for a kind that does not start at a
    room's burn, a flame lit within `flame_confirm_s` (300 s) of a send
    (`_flame_after`, fourth review MINOR 1: about 1 min to the flame, up to
    3 min of anti-cycling, a minute for Tado; a burn later in the wait is
    another caller's, such as the hall thermostat, which Roomstat sees only
    as the extra zone) while no zone Roomstat knows of calls; for
    `_ROOM_LOAD` kinds (join, early, buffer) only the zone's heat.
    `_Run.confirmed_by` is "zone" or "flame". Once confirmed no switch-on is
    sent again for the run: the retries and the verify stop. **No switch-on
    is ever sent while the zone shows heat** (the verify and the no-flame
    retry wait; the judges give the flame `no_flame_s` more). An unknown that
    the zone then shows reads `Hot water switch-on: no answer within 60 s; the
    zone shows heat, so it landed`.
  - **Verify** (`_follow_up_switch_on`, after the judges are fed in the same
    step, so no event is dropped): a sent switch-on not shown `verify_s`
    (300 s, `HW_STATE_LAG_S`, tied to `OUTSIDE_LAG_S` by a test) after its
    answer is sent again, only on a state that says no heat (None waits), at
    most `verify_max_resends` (2) times per run; then the run is kept with
    `switch_on_unconfirmed` (the `hw_commands_failing` repair) and no `auto`
    for that alone. A run that ends never shown after its lag keeps the
    warning until the next run starts. A room-load run that never showed is
    not booked as a reheat and does not serve the next anchor. The manager
    asks for one `homeassistant.update_entity` 30 s after every command it
    sent (`_refresh_after_command`, a `CommandRefresher` of its own) and reads
    the zone right after the call, unknown or ok.
  - **Not sent**: the old retry schedule, only for this: every 60 s for 300
    s, a scheduled run then every `command_retry_slow_s` (300) until
    `min(anchor - min_gap_s, now + scheduled_retry_max_s)` (6 h), then given
    up (`_check_giveup`, only for a run that is not judged). Every retry
    first runs `_confirm` (heat shown from an earlier send ends the retries).
    A judged run's re-send that cannot go out is retried in its own window,
    then dropped with the warning; its judges end the run. The "keeps
    failing: trying every 5 min until HH:MM" line is written only for a run
    that is not judged (fourth review MINOR 2).
  - **Owed: a scheduled run whose switch-ons Tado did not take** (fourth
    review MAJOR 1; `_not_landed`, `_owe`, `_owed_give_up`). A real Tado
    outage: the write raises (`UpdateFailed`) and the entity stays
    available until a refresh fails (`CoordinatorEntity.available` is
    `last_update_success`), which Roomstat's own refresh 30 s later does.
    A write can also land and then raise: `set_zone_overlay` writes, then
    `_update_zone` reads the zone and can raise (tado/coordinator.py,
    2026.11), so an unavailable zone is weak proof (below). Until 2.28.0's fourth round such an anchor ended "no flame"
    at 07:20 and the reheat waited 7 h. Now a `_SCHEDULED` run (anchor,
    early, join, timed, arrival, the vacation's return; not the buttons or a
    buffer attempt: the owner is there, or it was opportunistic) whose
    switch-ons were all sent with an **unknown** outcome (none `ok`:
    `_Run.any_ok` closes the path, as Tado took that write), none confirmed,
    none out, is proved not landed when the zone is **unavailable**
    (`ControllerInputs.tado_unavailable`) or shows **no heat in a state
    reported after the last switch-on's answer** (`tado_state_ts`, HA's
    `last_reported`, which every write moves, an unchanged state's included,
    core.py `async_set_internal`; `_Run.last_answer_ts`) **with the zone's
    overlay sensor not on** (`_no_heat_reported`, fifth review MINOR 6: an
    overlay that is on has taken something, whatever the mode shows; an
    overlay sensor missing or unavailable is read as before). A state reported
    before the answer, or a zone whose reports stopped (frozen), never proves
    it: the run keeps the rules above (re-sends after the lag, the bound of
    5, `switch_on_unconfirmed`). Proved, the switch-ons are booked as not
    landed (`_Run.unlanded`; `sent` goes back to 0, so `switch_on_max_sends`
    keeps its meaning for switch-ons that may have landed), the run is no
    longer judged (`live` False: no "no flame" while nothing is on), and it
    is tried again a minute after the last try for the first
    `command_retry_for_s` from its first switch-on (`owed_first_ts`,
    `_pace_base`), then every `command_retry_slow_s`, until its deadline
    (`owed_until_ts`, fixed at the start: `min(next anchor - min_gap_s,
    start + scheduled_retry_max_s)`). A try that lands (the zone shows heat,
    or a flame within the window) starts the reheat with judges fresh from
    that send (`_go_live`). **The bound** `owed_max_sends` (77 = the 5 of
    the first window + 72 at the slow pace over the longest deadline, 6 h;
    a test keeps it so) counts per anchor run, saved. At the deadline or the
    bound: one warning line (`WarningLine`, logged at warning: `Tado did not
    take any of N tries since 07:00: run given up`), `COMMAND_FAILED`, the
    `switch_on_not_taken` warning (the `hw_commands_failing` repair) stays
    until a switch-on of any run is confirmed (or hot water goes to Tado:
    Off, vacation), and the 12-hour check does the rest. Lines: `Tado did not
    take it (the zone shows no heat after the call: …); trying again` once,
    `keeps failing: trying every 5 min until 12:30 (Tado did not take the
    switch-on)` at the slow pace, and `…, so it landed (after 12 not
    taken)`. Meanwhile the phase is `calling` with the reason `Tado has not
    taken the switch-on: trying again until 12:30` (`the switch-on could not
    be sent: …` for one not sent), and **Now** answers `Tado has not taken
    this run's switch-on; it is tried again until 12:30` (fifth review
    NOTE 2; until then "waiting for the flame" and "already running"). The
    state sensor's `calling` reads "Switching on". A restart keeps it (`unlanded`, `owed_*`, `any_ok`,
    `last_answer_ts`, `unavailable_sends`), and a run that is not judged (owed, or never sent)
    is not ended "at its cap" by a restart however late (no Tado timer
    runs: `_resume_run`, `timer_running`; until this round a restart 75 min
    after a run whose switch-on could not be sent lost the anchor). A save
    from the previous build reads a judged run as `any_ok` (its old rules).
    **Unavailability alone is weak proof** (fifth review MINOR 1,
    `_Run.unavailable_sends`, `_flame_sends`): the switch-ons booked as not
    landed on the zone's unavailability alone still take a flame lit within
    `flame_confirm_s` (300 s) of them with no zone calling as their own, so
    the run is confirmed by it, judged from that flame (the judges join the
    burn under way), booked as a reheat when it stops, and no further
    switch-on goes out; a state reported after the answer that shows no
    heat proves them not landed after all (forgotten). The reviewer's probe
    (the write lands, its zone read raises, the zone unavailable for 60 or
    90 min): 60 min ran unjudged to the cap; 90 min lost the reheat, sent a
    second switch-on onto a full cylinder at 08:35 and raised `hw_no_flame`
    on a healthy boiler. Now every case ends at the cut-out (07:2x), one
    switch-on, booked, the line `…, so it landed (the zone went unavailable
    after the call: it was its read that failed)`. A send proved by a
    report is still never confirmed by a flame near it.
    Measured on the rig (the house model burns while our timer is on):
    outages from 06:55 of 15 / 45 / 180 min give the reheat at 07:14 / 07:44
    / 09:59 with 7 / 13 / 40 switch-ons (API errors, entity available),
    07:15 / 07:45 / 10:00 with 2 (the entity unavailable after the first
    call) or 1 (unavailable from before). Tests:
    `tests/test_hotwater_review4.py`, and the second review's API-error
    tests restored in `test_hotwater_review.py`.
  - **The bound** (`switch_on_max_sends`, 5: the first, two verify re-sends,
    the no-flame retry and one for a restart that cut a call short): every
    sent switch-on counts (`_Run.sent`, saved), not-sent ones do not; at the
    bound `_send_switch_on` sends none more, `switch_on_limit` (warning and
    repair, kept until the next run starts), and the run ends by its rules or
    its Tado timer.
  - **The hand-back** (`_auto_result`, `_check_verify`): an `auto` that was
    sent (ok or unknown) closes the stop; it counts as taken once the zone is
    seen without heat at or after the send (`tado_off_seen_ts`); only heat
    shown for the whole `verify_s` since sends it again, at most twice, then
    `stop_unconfirmed`; never once per step. Not sent: retried every 30 s
    until the run's Tado timer would end it (`stop_failed`).
  - **Saved** (m4): `_Run.sent`, `first_sent_ts`, `last_sent_ts`,
    `verify_until_ts`, `sending_ts` (set at the send, so the save before it
    carries it: a restart reads a call that was out with no answer as unknown,
    `_resume_run`), `unknown_error`; the controller's `verify` (the
    hand-back's check: while it is kept the zone has not been seen without
    heat since its `sent_ts`), `verify_resends`, `stop_unconfirmed`,
    `switch_on_unconfirmed`, `switch_on_limit`. A save from the previous build
    loads with safe defaults: `acked` → `live` with one send, no check
    pending, no warning; a run acked but unconfirmed gets its check re-armed
    a lag from the restart; a run not acked reads as one send at its first
    try with an unknown outcome.
  - A stale anchor (a clock step or an outage of over 400 anchors) is skipped
    (`_sync_anchor`). The manager's worst case, the pacer's queue (5 s for
    each of four rooms and this one) plus the 60-s call, is under the 120-s
    result timeout; pipe reports that come during a call are fed to the
    observer at once and their steps run in order after it (tested).
  - Tests: `tests/test_hotwater_review3.py` (below), and
    `TestConfirmingASwitchOn`, `TestARoomsFlameIsNoProofOfTheSwitchOn`,
    `TestAHandBackIsNotSentOverSomeoneElsesHeat` (`test_hotwater_controller.py`),
    `TestTheCloudsLag`, `TestTheRefreshAfterACommand`
    (`test_hotwater_review2.py`, the rig's `state_lag_s` / `never_shows`).
- **A run with no flame: satisfied, the boiler's fault, or the commands'**
  (fourth review MAJOR 2 and MINOR 3; `_no_flame_outcome`,
  `_account_no_flame`, `RunSummary.outcome`). The cylinder has its own
  thermostat (at or above about 60 °C: on 5 Dec the boiler was still called
  at a 59.6 °C store); ordinary runs stop at about 53-55 °C, the weekly full
  cycle reaches 59-60 °C, so a zone that shows the switch-on while the
  boiler never fires can be read as a satisfied cylinder only right after
  a full cycle (the owner's thermostat is set at 60-65 °C). A run that ends `NO_FLAME` (two `no_flame_s` windows: the zone
  is on 20 min, then handed back; no second switch-on while it shows heat) is
  - **satisfied** when the zone confirmed it (`confirmed_by == "zone"`) and
    the last completed run (`last_run_result`, saved) was a **completed
    weekly full cycle** (fifth review MINOR 3; since 2.28.1 the last
    reheat that was not a buffer run, `_last_own_reheat_ts`, saved, is the
    full cycle, `last_full_cycle_ts`) that ended at most `satisfied_max_age_s`
    (9 h: one anchor interval, 7 h, plus the early window and a late
    start's margin) ago. The cylinder's thermostat is set at 60-65 °C and an
    ordinary run stops at about 53-55 °C, so after an ordinary reheat the
    cylinder always asks: a run with no flame then is `no_flame` at once.
    Line `the cylinder did not ask for heat (full cycle 6 h 4 min ago):
    nothing to do`; no
    warning, repair or notification; the anchor is served; not a reheat
    (`last_reheat`, the skip rule, the 90-minute gap, the arrival's age and
    the store estimate are unchanged, so a "Now" pressed after it is not
    refused and the next anchor runs; no buffer lockout, which is for a
    failed buffer attempt and a buffer run a cut-out ended); `last_satisfied_ts` (saved) counts **once** as
    proof for the 12-hour check (`_no_reheat`: the later of it and the last
    reheat); counted in `satisfied_today` / `satisfied_total` (the water
    heater's `satisfied_runs_today`, `last_satisfied_at`, diagnostics) and in
    the statistics' runs (`outcome`). Never two in a row: the run after one
    is judged on its own result (a buffer run between them changes neither
    `last_run_result` nor the last reheat of another kind, so it cannot
    make the next one satisfied again).
  - **satisfied_again**: a run asked for by hand (`_BY_HAND`: Now, Full cycle
    now) right after a satisfied run, within the age: the same cylinder;
    neither a fault nor proof, and `last_run_result` is left as it was (the
    next scheduled run is still the one that finds a dead boiler).
  - **no_flame**: the zone showed it and none of the above: `the zone
    switched on but the boiler did not fire` (a warning line), the
    `no_flame` warning and the `hw_no_flame` WARNING repair (its text: the
    boiler's display, the cylinder thermostat, the zone valve), the problem
    sensor; kept until a real reheat; **not** counted towards `runs_failing`
    (the commands were taken) and no proof of hot water.
  - **unseen**: the pipe sensors were stale during the run (`_Run.blind`):
    a flame may have come unseen; nothing is changed.
  - **unconfirmed**: the zone never showed it: the commands' problem, as
    before (`consecutive_failed_runs`, `runs_failing`, `switch_on_unconfirmed`).

  Timelines (rig, `TestASatisfiedCylinder`): Sunday's full cycle at 07:00,
  14:00 satisfied (zone on 14:00-14:20), 21:00 a reheat: nothing raised all
  day. A boiler that dies at 10:00 after a good ordinary 07:00 run (reheat
  07:1x): the first visible sign is the 14:00 run's end, 14:20, `no_flame`
  and its repair (until the fifth review 14:20 read as satisfied and the
  sign came at 21:20); the 12-hour notification 12 h after the 07:1x
  reheat; nothing cleared until the next real reheat. The reviewer's worst
  case (dies at 14:30 after a real 14:00 reheat): 21:20, not 07:20 the next
  day. A save from the previous build reads `last_run_result` as a
  reheat when one is booked and no run has failed since, else none.
  **A buffer run's flame is the room's** (2.28.1; review 7 MAJOR 2 and
  its delta's D-BLOCKER 1, `TestASatisfiedCylinderAfterABufferRun`,
  `TestADeadHotWaterValve`). A buffer run's reheat (`cut_out`,
  `buffer_failed`, `cap`) is booked as in 2.28.0: it is `last_reheat`, so
  the skip rule, the 90-minute gap of the other runs, the arrival's age,
  the store estimate and the 12-hour check read it, and its flame resets
  `consecutive_failed_runs`. It never sets `last_run_result` or
  `_last_own_reheat_ts`, the memory "satisfied" is judged on, and it does
  not clear a standing `no_flame` warning (the second delta review's
  MINOR 2; 2.28.0 cleared it, so a
  dead valve's repair went off at every buffer run): the warning, and so
  the `hw_no_flame` repair, the problem sensor and the water heater's
  `warnings`, which all read it through `warnings_at`, stays until a
  reheat of another kind (a save keeps it). A cut-out on the room's own load shows nothing of the
  cylinder when the hot water zone valve or the cylinder thermostat never
  opened. Timelines: the full cycle at 07:50 and a buffer run from 07:57
  of any ending: 14:20 satisfied (until review 7 a false `no_flame`: the
  buffer run had replaced the cycle as the memory); a satisfied 14:20 and
  a buffer failure at 15:0x: 21:20 `no_flame` (never two in a row). The
  delta review's dead valve (rooms heating 06:00, 11:00, 17:00, every
  buffer attempt failing on the room's burn): `no_flame` and its repair
  at 14:20 and 21:20, as 2.28.0 (the fix round's rule read both as
  satisfied, the cylinder cold with no warning ever), and the warning
  stays up through the 17:10 buffer failure (2.28.0 cleared it at 17:08). A boiler that dies
  at 10:00 after a 07:15 reheat and a 07:45 buffer cut-out: 14:20
  `no_flame` and its repair, as without the buffer run; the 12-hour
  notification 12 h after the buffer run's reheat (19:45, against 19:15
  without it), as 2.28.0 counted a buffer reheat. Rejected: "satisfied"
  after a buffer run a cut-out ended (the fix round; a dead valve then
  hid for as long as rooms cycle). **The residual case, an alarm by
  design:** after an ordinary reheat a long buffer run may really fill
  the cylinder to its thermostat, and the next anchor then finds no flame
  on a healthy system: `no_flame` and its repair as for any, and the line
  adds (`_buffer_cut_out_ts`, saved, set by a buffer run ended by
  `cut_out` or `buffer_failed`, cleared by a reheat of another kind) `; a
  buffer run ended at a cut-out at 07:45, so the cylinder may simply be
  full: if the taps run hot, nothing is wrong`, only while that cut-out
  is at most `satisfied_max_age_s` (9 h) before the alarm (an older one
  says nothing of the cylinder now; the second delta review saw the words
  on an alarm 23.5 h later), naming the day when it is not today
  (`yesterday 23:20`, `_day_hhmm`). The field is not cleared when the
  words are shown: a second alarm within the 9 h may have the same cause,
  and the age already retires them. Only the words change. A
  2.28.0 save takes its last reheat as `_last_own_reheat_ts` unless that
  is a buffer run's (then none until a reheat of another kind).
- **Overlay sensor** (`_overlay_termination`): an unknown termination is
  MANUAL after `OVERLAY_UNKNOWN_GRACE_S` (180 s), so an outside heat is
  handed back (about 75 min); a warning once the problem has lasted
  `OVERLAY_UNKNOWN_GRACE_S` (once per problem, `_overlay_warned`, again
  after a fix), and the `hw_overlay_sensor` repair after 5 min. 2.28.5:
  until then the warning came at once, and at every Home Assistant start
  (the Tado entities load after Roomstat) the log and the activity log
  had "… is missing" and "… is unavailable" within seconds, both cleared
  by themselves. Only the warning waits: `overlay_problem` and how a heat
  with no known end is treated are unchanged.
- **Vacation is armed by an absence** (`_vacation_armed`, `arm_vacation`):
  set when someone_home is False, or None with a valid arrival;
  `_due_for_return` needs it; persisted (`vacation_armed`). Vacation
  switched on at home stays on. `request()` during vacation is refused
  with a message.
- **Optional parts never stop the controller** (`_optional`, `_error_once`):
  the controller steps first, then statistics ("statistics (sample)", "(run
  summary)", "(rooms)"), the water heater state and rooms; each failure is
  logged once per distinct error with a traceback, an activity line, the
  problem sensor and the `hw_statistics_failing` repair. Sensors'
  `native_value` log the same way (`_failure`). A step that raises does
  not reset the watchdog clock. The listener parts ("pipe report", "input
  change", "meter reading", "zone change", "room change") log the exception
  itself, and their failure is forgotten on the next success (`_part_ok`), so
  a new failure after one that worked is logged again.
- **Stalled from a monotonic clock, no reheat from the wall clock** (second
  review N1, third review). `HotWaterController.warnings_at(now,
  step_failing=…, mono=…)`, read by
  `manager.controller_warnings()` (the repairs, the notification, the problem
  sensor, the water heater's `warnings`, diagnostics): `stalled` when
  `watchdog_s` (600 s) passed with no completed step (`_not_stepping`,
  `_mono_age`: on the manager's monotonic clock, `HotWaterManager.monotonic`,
  `ControllerInputs.mono`, `watchdog(now, mono)`; counted from the last step,
  or from when the controller was first asked on that clock), so a step of
  the wall clock (either way, any size: a machine setting its time from the
  network after boot) never makes `stalled`, the `hw_stalled` repair or the
  watchdog's hand-back by itself; or
  the step is failing (`"step" in manager._failing`): the `hw_stalled` ERROR
  repair, the problem sensor on, and it clears itself. `no_reheat` is
  `_no_reheat(now)`: 12 h from the later of the last reheat and the time the
  controller was last alive, whether or not a step completes, so a failing
  step cannot hide it (`last_reheat` is only set by a completed step). The
  watchdog callback runs `_check_repairs` first, then takes the manager lock
  with a timeout (`WATCHDOG_LOCK_TIMEOUT_S`, `HW_COMMAND_TIMEOUT_S` + 30 s:
  a drain holds the lock through a command, which may take the pacer's queue
  and the 60-s call); without the lock it acts anyway and logs once. The
  12-hour no-reheat check and the anchors stay on the wall clock (a forward
  step of days may raise no-reheat at once; that is the wall clock's
  business). Tests: `TestAStepThatKeepsFailingIsVisible`,
  `TestTheWatchdogAndTheLock` (`test_hotwater_review2.py`),
  `TestAWallClockStepIsNoStall` (`test_hotwater_review3.py`).
- **Recorder rules.** HA writes a row when the state or ANY attribute
  changes; `_unrecorded_attributes` only keeps the blob out of the
  database, so unrecorded attributes are no cure. Daily counters count
  closed burns only (`stats.today(live=False)`), **each booked wholly to the
  day it ends on** (second review N8: gas, minutes and the longest burn;
  third review m1: its cut-out too, `_on_event`'s ENDED_BY, which comes
  after the flame-out; a start to its flame's day), so a day that has reset
  never grows; a burn in progress is counted, provisionally, on the day it is
  in (`live=True`; `TestMidnight`). The card's minutes come from
  `run_first_burn_started_at` (the first flame's time, fixed for the burn, so
  it writes one row when the burn starts and none as it goes on) and
  `run_full_cycle` (fixed per run); the held `run_first_burn_min` is the
  card's fallback. The water heater holds
  `run_first_burn_min`, `fill_gauge_pct`, `store_estimate_c` for
  `VOLATILE_REFRESH_S` (300 s) or until (phase, run kind, run start)
  changes; the store estimate sensor rounds to 0.5.
  `gas_measured_last_interval` has no device class. Test: an hour with
  burns and a run, with a ceiling of rows per entity
  (`tests/test_hotwater_review.py`).
- **State ownership.** The manager has its own Store
  (`roomstat.hot_water_state`: mode, vacation, the controller's state and
  the activity log), started at entry level (`async_start()` after the
  platforms), so it runs with the water heater entity disabled; the entity is
  a view. It is the only place the state is kept: the water heater entity has
  no restore-state extra data for it (the 2.28.0 docs said it did; they were
  wrong). **Saved, awaited and contained** (second review N2,
  `_async_save_state`): at the end of `async_start` (so a newer save copied
  aside is replaced at once, `test_a_start_writes_this_versions_state_at_once`),
  **before a command is sent and after its result**, when a run ends, when
  the mode or vacation changes, when the vacation's armed state changes or
  a vacation ends, every 5 ticks, on unload, and on
  `EVENT_HOMEASSISTANT_STOP` (Home Assistant does not unload entries when it
  stops, so `async_stop` does not run then; the statistics are saved on that
  event too). A crash therefore finds a run, the Sunday full cycle or a
  command's result as they were at the last command. The statistics use
  `async_delay_save`, which Home Assistant writes after its delay or at the
  final write of a normal stop (a crash loses it); the test stub's Store
  does the same on the rig's clock (`Rig.crash()` sees only what was written,
  `Rig.ha_restart()` runs the stop event and the final write without
  unloading). A failed write (disk full, data that will not serialise) is
  caught and logged by Home Assistant's Store itself, on every write; it
  never reaches `_async_save_state`, so Roomstat cannot show it. What
  `_async_save_state` catches (anything `async_save` itself raises) is
  logged once per distinct error. Tests: `TestARunSurvivesARestartAtAnyMoment`,
  `TestTheStubStoreIsHonest`.
- **Malformed saved data starts fresh** (second review N5). Whatever the
  state Store, the controller's save, the log or the statistics Store hold
  (`except Exception`, never `BaseException`; `HotWaterController.restore`,
  `BoilerStats.from_store` per section, `async_start`'s own reads, a vacation
  only on a real `True`), that part starts fresh with one warning and one
  activity line, and `async_setup_hot_water` does not raise because of saved
  data. A file written by a **newer major version** is not read and is not
  overwritten (fourth review MINOR 7): Home Assistant's `Store` raises
  `UnsupportedStorageVersionError` before any migrate function runs
  (helpers/storage.py, 2026.11: `data["version"] > max_readable_version`,
  which defaults to the Store's version), so `_async_load_one` catches it
  and copies the file as it is on disk (`store.path`, read and written in an
  executor job, `_copy_storage_file`: a temporary file renamed over the
  copy, so a later one replaces it) to the same name + `.newer`
  (`NEWER_SUFFIX`), with one warning and one activity line; that part starts
  fresh. A downgrade that is undone finds it there. The harness's stub Store
  raises as Home Assistant does (it used to call the migrate function, so
  the earlier copy aside passed tests and never ran in Home Assistant), and
  the rig keeps Store files on disk (`FakeHass.write_storage_file`,
  `config.path`). Tests: `TestMalformedSavedState`,
  `TestANewerVersionIsKeptNotOverwritten`, `TestOneBadSectionIsTheOnlyOneLost`,
  `TestANewerStoreFile`.
- **Deleting the entry deletes what it saved** (second review N6):
  `async_remove_entry` for the hot water kind calls
  `async_remove_hot_water_data`, which removes `roomstat.hot_water_state`,
  `roomstat.boiler_stats` (the statistics and the gas meter readings) and the
  two `.newer` keys with `Store.async_remove()`, each contained. Adding the
  entry again starts fresh. A room entry's removal is unchanged. Unloading
  (disable, reload) removes nothing. Test: `TestDeletingTheEntry`.
- **The water heater serves the native temperature API** (fourth review
  MINOR 6, as `climate.py` since 2.23.0): `_attr_native_temperature_unit`.
  HA 2026.11's `WaterHeaterEntity` serves `_attr_temperature_unit`,
  `temperature_unit` and the other old temperature names through
  `DeprecatedEntityAttr` / `DeprecatedEntityProperty` (a warning at every
  start for a custom integration, gone in 2027.11, when
  `native_temperature_unit` would raise and the final `state_attributes`
  could not be written). `state` is final and is `current_operation`
  (`auto` / `off`); with no temperature feature the temperatures are None
  and `min_temp` / `max_temp` are 110 / 140 °F in °C. The harness's
  `WaterHeaterEntity` has the base's `state`, `state_attributes`,
  `capability_attributes` and min/max, reads them at every write, and refuses
  a subclass that provides an old name or overrides a final member. Don't
  bring the old names back. Tests: `TestTheNativeTemperatureAPI`.
- **Listeners.** Every listener passed to HA must be a `@callback` or a
  coroutine function, or HA runs it in an executor thread. The harness
  stub and `hotwater_rig` refuse others (`require_loop_safe`), and an AST
  test walks every registration.
- **Other.** The options flow keeps options the form does not show
  (`options_from_form(previous)`). A naive gas reading `at` is read in
  HA's time zone (`reading_timestamp`; tested with Home Assistant in
  Pacific/Auckland and the process in Los Angeles, `TestTheGasReadingTimeInAnotherZone`).
  The `hot_water_run` service is refused during a vacation, and its
  description in `strings.json` / `translations/en.json` says so.
- **Commands (details).** Only `tado.set_water_heater_timer` (`time_period` as
  HH:MM:SS, and `temperature` if the zone shows one) and
  `water_heater.set_operation_mode auto`. **A MANUAL off is never sent.**
  **API cost** (fourth review NOTE 0, Tado 2026.11.0): one command is the
  overlay write, a zone read (`_update_zone`), one or two full refreshes
  (debounced, 10-s cooldown; "9 + zones" calls each) and Roomstat's own
  refresh 30 s later: about 30-35 Tado calls with 7 zones before any trim.
  Each call has 60 s (`HW_COMMAND_TIMEOUT_S`). Retries only for a call that
  could not be sent: a switch-on every 60 s for 300 s; the `auto` every 30 s
  (see "A command's outcome"). The watchdog (600 s on the monotonic clock,
  its own 60-s timer) warns and hands the zone back when no cycle ran (it
  checks the repairs first and takes the manager lock, see "Stalled"). Never
  raises: errors are logged once per distinct error. `manifest.json` has no
  `after_dependencies` (third review m6: `["tado"]` made every room wait for
  Tado's setup at boot); a Tado entity that is not there yet is a command
  not sent, retried, and the run starts once it appears.
- **Persistence.** Two Stores only (nothing rides in the water heater's
  restore-state extra data): `roomstat.hot_water_state` (version 1: the
  mode, vacation, the controller's state (the run, the full cycle pending,
  the lockout, the last reheat and stops, `vacation_armed`) and the activity
  log) and the statistics in `roomstat.boiler_stats` (version 1, minor 4
  since 2.28.10, minor 3 since 2.28.5, `migrate_store`; 1.4: see "Saving
  against the old Tado schedule"): the day's counters, long-term totals, the
  gas model's readings and calibration, the overlay events and the savings.
  Minor 3 (2.28.5) judges every saved overlay event again under 2.28.5's
  rules (`rejudge_saved`: from the saved burn records, kept 7 days, and
  call log, kept 48 h; see "Overlay verdicts" for what it does without
  them), adds `compared` per event, re-bases every finished run's saving
  (`_rebase_run`, `run_saving`; a full cycle's becomes 0) with
  `saving_low_kwh` / `saving_high_kwh` per run
  and day, and sets `saving_days_from_runs` (`SAVING_FROM_RUNS_KEY`), on
  which `from_store` sums each day's saving again from its kept runs (a day
  is a local date; the migrate function has no time zone); `to_store`
  never writes the flag, so it is done once. A day none of whose runs is
  kept keeps its figure (none yet: runs are kept 60 days, the statistics
  began on 5 Dec; such a day, if 2.28.4 saved it negative, reads 0: every
  day's saving is floored at 0 when read). **The migration never takes the
  statistics down** (review of 2.28.5, MINOR 2): an exception in the
  Store's migrate function makes the Store start the whole statistics
  afresh (days, totals, meter readings and calibration, call log), so each
  saved event is read and judged on its own (`_read_event`, `except
  Exception`: the reviewer's fuzz of 20,000 corruptions raised
  `OverflowError` from `int(inf)` 82 times), one that cannot be is kept as
  it was saved (the loader drops what it cannot read) and the others are
  judged; the events step as a whole, each run's re-base (`_rebase_run`)
  and each run's share of a day's re-sum (`_sum_savings_from_runs`) are
  contained the same way, leaving the stored value
  (`TestAMigrationThatCannotFail`). Loading reads the events one by one
  too: one that cannot be read is dropped with a line (`N of the saved
  events could not be read and was dropped`), the others kept (until
  2.28.5 one bad event dropped them all). Not repaired: on the release day the
  long-term statistics of the gas saving and the overlay tally sensors
  show a one-off step that nothing reads (the Energy dashboard has no gas
  entries; the Heating insights cards read states and attributes): today's
  `gas_saving_today` falls at the restart if runs were booked that day
  (6-7 Dec: 2.8 → 1.66 kWh), and being `total_increasing` the recorder
  reads that as a meter reset, so the day's statistic is about 5.3 kWh
  (2.8 + the day's final 2.49) instead of 2.49; the overlay tallies are
  `total` and their sum follows the state down (cut-outs avoided 33 →
  15.5: a step of −17.5). A
  downgrade to 2.28.4 loads a minor-3 save with no line (checked: its
  migrate function passes it through and every key it reads is there); its
  tally then sets the whole event's cut-outs against the expected figure
  from hot water on and counts a buffer attempt inside a heat-up twice
  (13.6 cut-outs, 11.2 starts on the 6-7 Dec save), and new events go back
  to its rules.
  Minor 2 adds `judged` per overlay event (each saved event re-judged once
  by `comparable`; one that cannot be compared gets the "Too short to
  judge" verdict, the rest keep theirs word for word) and `out_ts` per burn
  record (None in older saves). Not repaired: the counts already stored
  (today's `cut_outs_today` and the long-term totals miss the 14:24
  cut-out; the burn records of 6 Dec keep their `unknown` and `call`
  until they age out after 7 days), nor (2.28.4) the two phantom burns
  2.28.3 lit on pump sloshes, 6 Dec 20:27:00 and 7 Dec 11:10:34 (in those
  days' burn counts, burner minutes and gas, and the long-term totals; the
  burn records keep them, with an ending not known, until they age out;
  no store change). A downgrade to 2.28.2 loads a minor-2
  save (its migrate function passes it through; the extra keys are
  ignored; the tally reads the verdict's words, which say "Too short"). A reload
  keeps both; see "State ownership" for when they are written, and "Malformed
  saved data" and "Deleting the entry" for what unreadable and deleted mean.
- **The gas model** (`GasModelConfig`): power = clamp(0.78 kW/K x flow-return
  gap, 6.3, 25.6) kW. On three recorded meter spans it gave 3.85 / 8.1-8.4 /
  1.7-1.8 kWh against 3.9 / 8.1 / 1.95 on the meter. 11.2 kWh/m3, 6.84 p/kWh.
  The meter readings the owner types in (a helper, or
  `roomstat.add_gas_meter_reading`) calibrate it: an interval needs at least
  6 h, 5 kWh and 90 % pipe coverage; the factor is the median of the last
  10 ratios, clamped 0.7-1.4; a jump over 30 m3 needs `force`; seven seed
  readings are in the code. Cooking is absorbed in the factor. **Control
  never uses the factor**, only the displayed gas.
- **Overlay verdicts** (`boiler_stats.py`; 2.28.5 after the money
  analysis of 7 Dec 2026, project doc `claude/hot-water-control-money-verdict-2026-12-07.md`
  A4; owner, 7 Dec: "Judge efficiency as that's the most important metric.
  As in money out the door", and to fix the figures). Verdicts: Overlay
  helped, No better, Worse, Alone, Too short to judge.
  - **The baseline fits the event** (`compare`, `Profile`,
    `REFERENCE_PROFILE`, `own_profile`, `baseline_of`). An overlaid event
    is compared from the moment hot water came on (`compared.from_ts`: the
    first hot water in a heat-up's window, a buffer attempt's start) to its
    end, against what the room alone would have done in the call it had
    from then. A stand-alone heat-up is a profile: a first burn of
    `first_burn_s` of call to its cut-out, then `cycling_s` of call with
    `cut_outs` cut-outs, `starts` relights and `no_flame_s` without a flame,
    spread evenly; never extrapolated past its own call. The reference is
    the 5 Dec 06:00 living room heat-up (29 min, then 9 cut-outs and 10
    relights in 54 min: a cut-out every 6 min, 27 min without a flame); it
    reproduces itself (`Alone: 10 cut-outs (10.0 expected)` on the replay).
    Where the room was at `from_ts`: a heat-up with a cut-out of its own
    before it is cycling, entered at the profile's first cut-out whatever
    the room's own first burn was (the second bedroom's was 15.8 min, the
    living room's 19-22); one without is in its first burn at the call it
    had had; a buffer attempt starts at a calling room's cut-out, so a room
    calling at its start is cycling and one that began to call later starts
    its own first burn. Counted from `from_ts`: cut-outs of burns ending
    after it, flames lit at or after it (a burn joined under way is no start
    of hot water's), call without a flame. An event alone, or with hot water
    from within `burn_lead_s` of its start and no cut-out before, counts all
    its burns (a first flame is back-dated before the event's first step).
    The event keeps its whole figures (`burns`, `cut_outs`, ...) and
    `compared` (`from_ts`, `call_s`, `cut_outs`, `burns`, `no_flame_s`,
    saved); `baseline` holds the expected figures over the same call
    (`cut_outs`, `burns` to 0.1, `no_flame_share`, the profile's
    `condensing_share`, `source`, `events`, `call_s`, `from_ts`,
    `cycling`; `minutes_to_target` None: a scaled baseline has no landing,
    so `worse_late_min` went, and the landing is shown, not judged). A
    room's own profile needs three stand-alone heat-ups that cycled (two
    cut-outs or more) among its last five of a similar deficit: every
    stand-alone heat-up stored by 7 Dec was 1-21 min with no cut-out, and a
    median of whole short heat-ups is no baseline for a long one (until
    2.28.5 the living room's own "0 cut-outs" medians were the buffer
    attempts' baseline: "0 expected"). Why from hot water on, not the whole
    heat-up scaled to its call: the room's own first burn before hot water
    came on is the room alone and cannot be credited to the overlay, and a
    first burn's length is the room's (a whole-call scaling credited the
    second bedroom's 6 Dec Boost with 2.9 cut-outs against the analysis's
    1). Why not the room's own history: none of it cycled.
  - **Compared only when one cut-out is expected** (`comparable`,
    `MIN_EXPECTED_CUT_OUTS` 1.0 on the figure as shown, to 0.1, and
    `buffer_min_call_s` of call), heat-ups as buffer attempts (2.28.3 for
    buffer attempts only): a cycling room needs 343 s of call with the
    reference, a room in its first burn 29 min. Otherwise `Too short to
    judge`, in plain words (`too_short_text`, never "0 min of call" or "0
    expected"): `the room did not call while hot water was on` (`no room
    called` without one), `the room's call ended within a minute`, `N
    cut-outs in M min of call, too short for a cut-out without hot water`
    (0.0 expected), `…, under one cut-out expected without hot water (0.8)`.
    An event alone reads `Alone: N cut-outs (X expected)`, `(none expected
    in M min of call)` or `(the call ended within a minute)`.
  - **Helped needs a real improvement** (`verdict`): at least
    `verdict_min_cut_outs` (one whole) cut-out fewer than expected and at
    most `helped_cut_out_frac` (half) of them; worse at least one whole more;
    else no better. With the half rule and one expected, one fewer follows
    (an equivalent mutant). The condensing share is shown beside the
    profile's, `; condensing 17 %, lower than 20 % (not judged)`, never as a
    gain: the reference's 20 % is a 133-min cycling heat-up's, short
    heat-ups alone condense 67-100 % (6 Dec 14:51 and 22:52, 7 Dec 14:54),
    and 7 Dec 06:00 (17 % against 20 %) read "Overlay helped" on it
    (`helped_condensing_pts` went).
  - **Attributed to the room that called** (`busiest_room`): a buffer
    attempt belongs to the room that called longest while the run was on
    (a tie to the one calling at its start; none calling, the room calling
    at the start, else the last room seen). 7 Dec 2026 00:13: a run switched
    on at 23:56:00 at the master bedroom's cut-out, whose valve shut at
    23:56:01, kept on by the second bedroom 23:59-00:06, read `Too short to
    judge: 0 cut-outs in 0 min of call, 0 expected` for the master; now
    the second bedroom, `0 cut-outs in 7 min of call, too short for a
    cut-out without hot water` (it began to call 3 min in: its first burn).
  - **The tally** (`overlay_tally`, `counted_events`): the judged, overlaid
    events, a buffer attempt starting inside an overlaid, judged heat-up of
    its room counted once, with the heat-up (the same overlay over the same
    call; until 2.28.5 both could count); cut-outs and starts avoided are
    expected less counted from hot water on; the kWh is the starts at
    `kwh_per_start_low`-`high` (0-0.1); condensing minutes are no longer
    credited (`condensing_min_gained`, `condensing_kwh_per_min`,
    `condensing_gain` went: no scaled baseline has a condensing share).
  - **The 14 events stored by 7 Dec 19:40**, judged again by the migration
    to minor 3 (`tests/fixtures/overlay_store_2026_12_06_07.json`, a
    2.28.4-shaped Store: the events from the overlay sensor's attributes,
    the burn records from Roomstat's observer replayed over the pipes, the
    call log from the zones' heating sensors and the runs; with the call log
    reaching back to them all):

    | Event | 2.28.4 | 2.28.5 |
    |---|---|---|
    | 6 Dec 06:00 living, early run | helped, 3 vs 10 | helped, 2 vs 7.5 from 06:27:59 (45 min) |
    | 6 Dec 11:42 living, buffer | too short, 0.3 | too short, 3 min, under one (0.4) |
    | 6 Dec 18:35 second bedroom, Boost | helped, 1 vs 10 | helped, 0 vs 1.0 (6.2 min after its own cut-out) |
    | 6 Dec 18:53 second bedroom, buffer | too short, 0.8 | helped, 0 vs 1.0; counted with 18:35 |
    | 6 Dec 23:56 master → second bedroom, buffer | too short, "0 min, 0 expected" | too short, 7 min, its first burn |
    | 7 Dec 06:00 living, early run | helped, 2 vs 10 | helped, 1 vs 8.8 from 06:22:32 (64 min) |
    | 7 Dec 07:59 living, buffer | too short, "0 expected" | no better, 1 vs 1.1 |
    | 7 Dec 09:19 living, after a window | helped, 1 vs 10 | helped, 0 vs 1.1 (6.4 min) |
    | 7 Dec 09:43 living, buffer | too short, "0 expected" | helped, 0 vs 1.1; counted with 09:19 |
    | 6 Dec 09:33, 11:15, 14:51, 22:52, 7 Dec 14:54, alone | "0 (baseline 10)" | `Alone: 0 cut-outs (none expected in …)` |

    The tally: 4 events, 33 cut-outs, 34 starts, 1.99 kWh (0.29-3.69) →
    5 events, 15.5 cut-outs (5.5 + 1.0 + 0.1 + 7.8 + 1.1), 14.8 starts,
    0.74 kWh (0-1.48); the analysis's realistic 11-17, 12-17 and 0.2-1.0.
    With the call log pruned (a restart 48 h after 6 Dec 12:00) the same
    verdicts, 14.7 starts; with none, the 23:56 attempt stays the master
    bedroom's (`the room did not call while hot water was on`) and 14.6.
    Without a call log an older heat-up's call before hot water came on is
    all the time before it (the room is in heat from the event's start), the
    rest after it, or the call of a buffer attempt of its room that started
    with the hot water; an event whose saved burn records do not add up to
    its own count (records pruned after 7 days; 7 Dec 14:54, where a
    restart counted the burn under way twice) is set against the profile
    with its own figures from its start. **Known limits** (review of
    2.28.5): (a) the reference profile rests on one sample of room-only
    cycling, 5 Dec 06:00: a first burn of 29.0 min (06:01:00-06:30:02),
    then 9 cut-outs 06:38-07:19, about one every 5.1 min, where the model
    spreads 9 over 54 min (one every 6: a little low, so conservative);
    every other recorded room-only episode was throttled and ended by the
    call (5 Dec 07:38-09:46: 0 cut-outs in about 70 min), which the profile
    does not model, so a buffer attempt compared during a throttled hold
    would expect too many (a buffer attempt starts only at a cut-out,
    evidence of cycling). (b) What an overlay leaves behind after its event
    is not charged: 7 Dec 06:00 claims 7.8 cut-outs avoided where the
    analysis says about 4, as the 62.6-min reheat left the cylinder full
    and the living room's hold then cut out four times after the event
    ended (07:59, 08:05, 08:14, 08:32; 5 Dec's had none; blaming them on
    the overlay is itself one sample against one), worth 0-0.38 kWh
    (about 3.8 starts at 0-0.1). The smallest fix would charge the room's
    own cut-outs for about 60 min after an overlaid heat-up ends (expected
    0, while the room still calls and no other event covers them): a new
    rule, not built. (c) The baseline is rounded to 0.1 before it is
    compared: 0.95 expected counts as 1.0 avoided, at most +0.05 an event.
    Rejected: the whole heat-up
    scaled to its call (above); the room's own history alone (none
    cycled); judging the condensing share against a scaled baseline.
  - **Saving against the old Tado schedule** (`run_saving`,
    `window_saving_kwh` 0.83, `window_saving_low_kwh` 0.33,
    `window_saving_high_kwh` 1.33 in `BoilerStatsConfig`): each scheduled
    run (anchor, early, join) that counts as a reheat earns one window's
    estimate; anything else nothing, **the weekly full cycle included**
    (review of 2.28.5, MINOR 1: it was credited the window less its own
    cycling tail, 0.83 - 3 = -2.2 kWh, as 2.28.4 booked 1.4 less it; the
    window figure is already net of a Tado window's tail, so that counted
    the cycling twice, and the full cycle is extra heat on purpose, for
    hygiene: it claims nothing). No run, day or week saving is negative:
    every run's is 0 or more, and a day's is floored at 0 when read (a day
    2.28.4 saved negative), so the card and the sensors never read a
    negative amount (`TestTheFullCycle`). **Whatever kind of run it
    started as** (2.28.10; owner's approval, 12 Dec 2026 09:22):
    `run_saving` checked the run's kind, so a full cycle that started as an
    anchor, early or join run earned the window (12 Dec 2026, the 06:15
    join run, booked at `cap` by 2.28.8: 0.83 kWh). Now the run's own flag
    (`RunSummary.full_cycle`, the judge's, saved with the statistics' runs)
    makes it 0, low and high. A run saved before has none: `run_was_full_cycle`
    takes one that ended at `full_cycle_done` / `full_cycle_cap` or lasted
    more than the run cap + 5 min (`FULL_CYCLE_INFER_MIN_S`, 80 min) as a
    full cycle (conservative: an ordinary run that only looks that long, a
    restart past its timer ending it at the restart, loses its credit,
    never gains one). The Store's 1.4 migration (`migrate_store`, minor 4)
    re-bases every saved run with it and sums the days again on load, the
    1.3 pattern (each run contained, `_rebase_run` returns one it cannot
    read untouched, a day none of whose runs is kept keeps its figure;
    tested on 2,000 random corruptions). Recommended over leaving the
    stored figures: the pattern exists and is fuzz-tested, and the one
    known wrong credit (12 Dec) is today's. Its price, as at 1.3: today's
    `gas_saving_today` falls at the restart (12 Dec: by 0.83 kWh), which its
    long-term statistic (`total_increasing`) reads as a meter reset, so
    that one day's statistic is too high; nothing reads it. A downgrade to
    2.28.9 reads a 1.4 Store (its migrate function passes a newer minor
    through; `full_cycle` and the stop's pipes are extra keys).
    Derivation (analysis A2): Tado's 75-min windows cycled the cylinder to
    its thermostat three times a day, tails of 2.0-3.5 kWh of gas each (mean
    2.7, 19-22 starts a day); a later run must supply the heat a tail
    stored (+6.3 °C at the taps, about 1.65 kWh of gas a window) and 50-90 %
    of the tail's pipe heat warmed the house in winter, so 0.2-0.6 kWh net a
    window, plus the starts (19 × 0.01-0.03 kWh) and a cooler cylinder's
    lower standing loss (0.1-0.2 kWh a day): 1-3.5 kWh a day; the
    hot-water-attributable gas of the Tado day (13-14 kWh) against 6 Dec
    (8.7) gives 3-4 net. The analysis's verdict, 1-4 kWh a day, central 2.5
    (7-27 p, central 17 p), over three windows: 0.83 (0.33-1.33) a run. On
    the runs of 6 and 7 Dec (06:27 early, 14:00 anchor, 20:45 join; 06:22
    early, 14:00 anchor, 21:00 anchor) that gives 2.49 kWh a day (0.99-3.99).
    Until 2.28.5 a run earned 2.5 - 1.1 = 1.4 kWh (`HotWaterConfig.baseline_tail_kwh`
    / `baseline_tail_credit_kwh`, gone) plus 0.275 for an S1 stop or 0.5 for
    S2 (`s1_saving_kwh` / `s2_saving_kwh`, gone): 4.7 kWh on 6 Dec, 4.2 a
    day otherwise, about 33 p a day against the analysis's 7-24 p: a whole
    tail's net credited to every run, and the S1/S2 gas counted twice (the
    window figure is already what shorter runs save). The meter cannot
    confirm any of it (its daily noise is ±5 kWh; 50 days per arm). The
    sensor (`gas_saving_today`, state and unit unchanged) says so in its
    attributes: `estimate` true, `basis`, `kwh_low` / `kwh_high` and
    `week_kwh_low` / `week_kwh_high` beside `week_kwh`, `pounds` and
    `week_pounds` (all move only with the state: no extra rows). Rejected:
    a measured hot-water-attributable gas against a fixed Tado-day baseline
    (the analysis's other option): draws are not measured and the model
    splits joint burns ±30 %, so it would be no less an estimate.
- **Entities** (four devices: Roomstat hot water, Roomstat boiler, Roomstat
  gas, Roomstat): the water heater `water_heater.roomstat_hot_water` (its
  `phase`, `next_run_at`, `run_first_burn_min`, `warnings` attributes are
  what the room card reads), sensors for the store estimate, the run, the
  burner and the day's statistics, binary sensors for the pipes and the
  burner, Now, Full cycle now and Stop buttons, services `roomstat.hot_water_run`,
  `roomstat.hot_water_stop` and `roomstat.add_gas_meter_reading` (registered
  in `async_setup`), the
  Activity sensor as a room's. Counters that reset at midnight are
  measurements with long-term statistics (a burn over midnight is booked
  wholly to the day it ends on); the recorder keeps no per-cycle rows (the
  attributes that move are unrecorded). **The card's figures:** `Heating · N
  min` is worked out in the card from `run_first_burn_started_at` (falling
  back to `run_first_burn_min`), and a full cycle is named from the moment its
  run starts from `run_full_cycle` (`Full cycle · switching on`, `Full cycle ·
  9 min`; `test_card_status.py`). `CARD_VERSION` 1.7.0 since 2.28.7 (the Stop
  pill, from `run_can_stop`; see "Stop by hand"). The overlay's
  last event (`overlay_last`, and each of its `events`) since 2.28.5: `cut_outs`
  and `burns` are what the verdict compared (from `compared_from`, over
  `compared_call_min`), the pair to `baseline_cut_outs` / `baseline_burns`
  (the expected figures over that call), `event_cut_outs` / `event_burns`
  the whole event's, `judged`, and `counted` (in the tally; a buffer attempt
  counted with its heat-up is not); they change only with a new event (a
  buffer attempt's `counted` turns false when the heat-up it falls inside
  closes after it: the new event is that heat-up). The
  Heating insights dashboard draws `cut_outs` against `baseline_cut_outs`
  per event: with 2.28.4's attributes 7 Dec 06:00 would have read 2 against
  8.8 where 1 was compared.
- **Repairs:** pipe sensors silent, commands failing (calls that could not be
  sent, three in a row (`consecutive_command_failures`; forgotten, fifth
  review MINOR 2, once the zone reads available again and the controller
  has nothing owed, failing or waiting to be sent, `commands_settled`, at
  the end of a step: until then it stayed until the next command, 07:27 to
  14:00 in the reviewer's probe) or a run's switch-on, a switch-on or hand-back the
  zone never showed: `switch_on_unconfirmed`, `stop_unconfirmed`, the bound
  reached: `switch_on_limit`, a scheduled run's switch-on Tado did not take:
  `switch_on_not_taken`; a call that timed out and whose zone then
  showed it is no failure), the boiler did not fire (`hw_no_flame`, warning:
  the zone showed a switch-on, no flame, no fresh reheat before it), a
  stalled controller (error), a missing entity (with
  the fix flow), a full cycle overdue, no reheat for 12 h (with a
  notification; error). The hot water entry's diagnostics leave the
  absolute gas meter readings out (`tests/test_hotwater_diagnostics.py`).
- **Known limits and open questions** (design section 12): no cylinder
  sensor, so the store estimate is blind to use since the last stop; the
  pipes recorded are 25 h of one day, so the cut-out and call rules are
  fitted to it and need the first weeks live to confirm (S2's threshold, the
  buffer's success time, the condensing share); the gas model is judged on
  three spans; a cooking hob on the meter spoils a reading; the Tado
  integration's timer command is the only way in and its API quota counts;
  the full cycle's 59-60 °C is a scald risk (test the water). A run that
  starts at a room's load (early, join, buffer) is booked as a reheat from
  the room's flame even if the hot water zone valve never opened (the
  delta review's dead valve: the morning's early run "efficient" at 06:28),
  which clears `no_flame` and counts for the 12-hour check: not changed in
  2.28.1. A room's valve closing right after a cut-out (a room going from
  heat to coast, a Tado zone's own end) makes the return overtake the flow
  as a call end does, and the burn is booked `call`: only Roomstat's own
  hot water commands are known to the statistics (2.28.3).
  **The relight guard runs from the overtake alone** (review of 2.28.3,
  A1; kept, as on the node: a cap from the peak brings back the weakness
  the re-anchor removed, a throttled ending puts the peak minutes before
  the flame-out, 6 Dec 12:47). 2.28.2 held climbs that started before
  peak + 90 s; 2.28.3 holds climbs from the overtake to overtake + 60 s
  (from 1 s before it since 2.28.4, the overtake's own reading);
  the overtake came 30-119 s after the peak on the recordings (24
  overtaken burns), so a climb that starts between max(peak + 90 s,
  overtake) and overtake + 60 s was lit at once by 2.28.2 and is now lit
  only by the confirmation, 140 s or more after its start (on the 20-s
  stream), with its own start time; and a real burn in that window
  shorter than about 2 minutes is not seen at all (no flame-on, flame-out
  or cut-out flag: no S3, no buffer trigger at its cut-out). Exposure:
  the boiler's anti-cycling wait puts a relight at peak + 130 s or later,
  inside the window only when the overtake came more than about 70 s
  after the peak, 4 of the 24 recorded overtakes (79.5, 80.5, 90.3,
  118.9 s); no recorded relight is nearer than 80 s to its overtake. It
  matters most for a hot water switch-on shortly after a room's call
  ended (the boiler relights within a minute or so of the overtake).
  Pinned by `TestKnownLimitAnOvertakeLateAfterThePeak` in
  `tests/test_relight_guard.py` (the reviewer's reproducer: peak at t=800,
  overtake at 900, relight from 930: 2.28.2 lit it at 970, 2.28.3 at 1070
  with its own start; the 100-s burn not seen).
  **Open, for a later release: the 60-s slope depends on the tick's
  phase** (review B1; in 2.28.2 too, not changed in this release). The
  slope compares the latest reading with the one held 60 s before;
  whether that reference lands before a plunge, or on a slow climb, depends
  on when the minute's tick falls against the reports. On the 6 Dec midday
  span replayed at 60 tick phases: 11:44:03 (a climb from a plunge, 50.75
  → 42.94 °C in 20 s) is seen at its start in 40 of 60 phases, otherwise
  lit at 11:48:02, as live (4 min of burn lost); 15:51:30 (a slow climb,
  +3 °C in 49 s) in 30 of 60, otherwise at 15:55:18; every other burn of
  the four fixtures in all 60. A slope from the window's minimum, or over
  reports only, would remove the dependence.
  `strings.json`'s
  `add_gas_meter_reading` `force` text says a reading going backwards is
  also let through; the code lets only a jump through (a backwards reading is
  still refused): the text is wrong, the code is as designed.
- **Tests:** `tests/test_boiler_observer.py` (the recording replayed,
  synthetic pipes), `test_hotwater_judge.py`, `test_hotwater_schedule.py`,
  `test_hotwater_controller.py` (the day replayed through the controller),
  `test_hotwater_parameters.py`, `test_hotwater_setup.py` (settings, forms,
  strings, services), `test_hotwater_entity.py` (the real manager on
  `tests/hotwater_rig.py`: a simulated Tado and boiler),
  `test_hotwater_platforms.py` (the entities), `test_hotwater_repairs.py`,
  `test_hotwater_diagnostics.py`, `test_boiler_stats.py` (counters, gas model,
  overlay events, savings, the Store; `TestMidnight`: a burn over midnight
  booked wholly to the day it ends), `test_migration.py` (a room entry is
  untouched), and the card's hot water line in `test_card_status.py` (the
  minutes from `run_first_burn_started_at`, the full cycle named at once).
  The second review (`tests/test_hotwater_review2.py`, on a rig whose Store
  writes a delayed save only after its delay, with `state_lag_s` /
  `never_shows` for a lagging cloud, `crash()` / `ha_restart()` / `restart()`
  and a Store that emulates versions): the stub Store, a run surviving a
  restart or crash at any moment (anchor, Sunday full cycle, right after the
  ack, saves before and after a send, the stop event), a failing step shown
  as stalled and the 12-hour alert from the clock, the watchdog and the lock,
  the cloud's lag (200 s sends one switch-on, 320 s a second, a button run
  that never shows with and without a flame), the refresh after a command,
  malformed saved data and a newer Store version, deleting the entry, the
  card's attributes, a listener part's failure logged again, the vacation's
  return across a restart, the gas reading's time zone, and the `hot_water_run`
  description. The controller's own: `TestConfirmingASwitchOn`,
  `TestARoomsFlameIsNoProofOfTheSwitchOn`,
  `TestAHandBackIsNotSentOverSomeoneElsesHeat`,
  `TestTheNewRunFieldsAreSaved` in `test_hotwater_controller.py`.
  The third review (`tests/test_hotwater_review3.py`): the three outcomes,
  the zone confirming (and a flame with no room calling, not one while a
  room calls or lit before the send), the judges from the first send (m2,
  m3), an unknown outcome waiting for the state, the bound, the hand-back
  (unknown, Off and vacation, the watchdog's, not sent), every run kind
  (button, full cycle, arrival, buffer, early, join, timed, the vacation's
  return), what a restart keeps (m4, a previous build's save, a call cut
  short), through the manager (a call that lands and times out or raises,
  one that raises without landing, an `auto` that times out, Off with the
  owner's timer after it, not sent, the 60-s timeout, a slow call with pipe
  reports and the watchdog meanwhile), the recorded day under each fault
  (P9), Tado loading late (m6), a step of the wall clock, a cut-out over
  midnight and a restart in a burn (m1), and the two mutation survivors
  (`step_failing` at once, the save at the end of the start). The rig's
  `landed_then`, `set_zone_available`, `jump_wall` and `mono`.
  The fourth review (`tests/test_hotwater_review4.py`, with a small boiler
  model, `House`, and a bench that gives the zone's report time,
  `FreshBench`): the outage table (15 / 45 / 180 min, API errors with the
  entity available, unavailable after the first call, unavailable from
  before), the owed path's lines, bound, deadline, kinds, save and a restart
  (also more than 75 min in), a frozen zone and an `ok` answer that keep the
  old rules; the satisfied cylinder's timelines (i)-(vi), never two in a
  row, the 12-hour proof once, the 20 minutes on; a flame only near a send;
  stale heat (an anchor and a button after a stop, landing or not, a buffer);
  the water heater's native API; a newer Store file copied aside.
  The fifth review (`tests/test_hotwater_review5.py`, with `SlugHouse`, the
  house with the pump's slug before the flame, and `OverlayBench`, a bench
  with the overlay sensor and the app's OFF): a write that landed while the
  zone is unavailable (20 / 60 / 90 / 180 min, the flame confirms it, the
  window, a later report as proof, a save), the commands repair clearing
  when Tado is back (the reviewer's timeline, a failure that goes on, not
  while a run is failing or owed), satisfied only after a full cycle (the
  reviewer's worst case), a room's flame never confirming an early, join
  or buffer run, the app's OFF (an anchor in it, the deadline, no early,
  join or buffer run, an unconfirmed run, its own confirmed run, a waiting
  hand-back, Roomstat's Off, the buttons, a save; through the manager in the
  live shape at an anchor, on the owed path, mid-run, the buttons and with
  no overlay sensor), an overlay that is on is no proof, and an owed run's
  texts. `tests/test_hotwater_buffer_after_reheat.py` (2.28.1): the morning
  of 6 Dec replayed (`pipes_2026_12_06_morning.json`, through
  `hotwater_replay.recording(fixture=…)`; the 2.28.0 rule put back in a
  subclass for its refusals), the same morning, a full and a filling
  cylinder in closed loop (`tests/hotwater_house.py`, not a test module),
  each kept condition right after a reheat, the spacing, a buffer run's
  stop rules and its hold (saved, a save without it), a restart in one,
  the bookkeeping (the skip rule, the arrival, the statistics, the full
  cycle), a satisfied cylinder only after the full cycle, buffer runs or
  not (the reviewer's timeline, never two in a row, the residual alarm's
  words, the dead boiler, a dead hot water valve in closed loop), the
  store estimate as a minimum and its line once, and 2.28.0 saves. `tests/test_hotwater_buffer_zones.py`
  (review 7): the zones' sensors through the real manager (unavailable
  for a refresh, one 0 poll, unavailable for good, a room that really
  stops, an extra zone's circuit not known, the readings kept both ways),
  a zone not known for a flame's proof and the full cycle's pause, and the
  fifth review's outage with the rooms' sensors unavailable too (60 and 90
  min) and with them gone before it.
  `tests/test_boiler_observer.py`: the evening of 5 Dec
  (`pipes_2026_12_05_evening.json`, `expected_burns` from the replay
  report's truth table), the pump slosh after a call (and a flame-out seen
  while the flame burns on, lit again at once), the cut-out range.
  2.28.3: `tests/test_relight_guard.py` (the six recorded sloshes held and
  dropped, their timings from the overtake and the peak, C with a finer
  slope, the four burns after the flash at their live times, guard off
  against on, and on synthetic pipes the anchor, a climb before the
  overtake, the confirmation and its edges, and what reads a flame lit
  late), with `tests/fixtures/pipes_2026_12_06_midday.json` (every
  recorded value of 6 Dec in three spans, 00:55-01:30, 11:10-11:30 and
  11:42:13-16:15, the inflated 11:30-11:42 left out, the commands, the
  sloshes, the live burns), and since 2.28.4 `TestTheOvertakeOnTheReturnsReport`
  with `tests/fixtures/pipes_2026_12_06_07_pairs.json` (the three sloshes
  overtaken on the return's report, set aside and dropped at nine tick
  phases, the live phantoms' phase among them; a climb from the flow
  report of the overtake's reading on synthetic pipes, a return report
  1.5 s or more later as another reading, the before-the-overtake case on
  paired reports); `tests/test_booked_ending.py` (the rule, the
  events' times, 14:24 replayed, the recorded days, the wait from the
  flame-out, and through the real manager an S3 stop, an S2 stop, an
  overtake before the command, a hand-back not sent, a buffer start at a
  room's cut-out, a call ending of no command). After the review: a tick
  never confirms, reports alone do, the reviewer's `case_stagnant`, and the
  known limit of a late overtake (`TestKnownLimitAnOvertakeLateAfterThePeak`).
  2.28.5: `tests/test_overlay_verdicts.py` (rewritten: the rule and its
  edges, 343 s for a cycling room, the plain words of a "Too short", new
  buffer attempts, the attribution (7 Dec 00:13, a tie, none calling), the
  14 stored events of 6-7 Dec in a 2.28.4-shaped Store
  (`tests/fixtures/overlay_store_2026_12_06_07.json`, built by
  `/home/claude/hotwater_review/r2285/build_fixture.py`) judged again with
  the call log, a pruned one and none, each event's share of the tally,
  the burn records gone, the savings re-based, the migration once, a
  downgrade's keys, the 2.28.2 save of five events, and the sensors:
  tallies, the last events' `compared_*`, the gas saving's range; after
  the review: `TestTheFullCycle` (a full-cycle day and a week with one,
  a negative day saved by 2.28.4 read as 0, no run or sensor negative) and
  `TestAMigrationThatCannotFail` (3,000 random corruptions of events,
  records, calls, runs and days migrate without raising and keep the day
  totals, meter readings, calibration and call log exactly; one bad event
  kept as saved and the 13 others judged; an event whose judging raises;
  a run that cannot be re-based));
  `tests/test_boiler_stats.py`'s overlay classes (a heat-up joined after
  its own cut-out, helped / no better / worse at one whole cut-out and the
  half rule, condensing never judged and a lower share said so, hot water
  from the start and a back-dated first flame, the landing not judged, the
  own profile from heat-ups that cycled, `TestProfile`, the tally from hot
  water on with a buffer attempt counted once, the window saving and its
  range); `tests/test_hotwater_buffer_after_reheat.py` (the room-end hold
  shown while the attempt is judged, the minute rounded up);
  `tests/test_hotwater_review.py` (Tado loading after Roomstat logs no
  overlay-sensor warning, a lasting one warned once and again after a
  fix, control unchanged inside the grace).
  2.28.6: `tests/fixtures/pipes_2026_12_08_morning.json` (every recorded
  value 04:20-07:45 of the pipes, the four rooms' heating % and regulator
  modes, the hot water zone, Roomstat's boiler status, the node's state and
  cut-out counter, the hot water activity lines; built by
  `/home/claude/hotwater_review/r2286/build_fixture.py`; the pipes after
  04:54:53 and 07:04:32 follow the live hand-backs, so open loop for a
  replay that keeps hot water on). `tests/test_cut_out_fall.py` (the rule
  on synthetic pipes: a sag in publish steps, a cut-out on the 0.6 °C
  stream, a fall in small reports, a slow fall in small reports, the line
  either side, the value held at the window's start, two reports inside
  the window, ticks, the gap rule after a sag, the rule off; 8 Dec: the
  flame burning on in the raw pipes, 2.28.5's 07:04:32 and now the real
  07:12:49 at 20 tick phases, nothing else moving; every other fixture
  identical at four phases with the rule on and off; the smallest real
  fall 1.00 against the sag's 0.625; the statistics: one burn to 07:12, the
  same cut-out count, the 8 min of burner time back) and
  `tests/test_buffer_room_left.py` (the rule's window, the judges, through
  the controller: a cut-out after the zone's 0, after the room's own shut
  with the % still 100, a shut long ago believed, another zone calling, the
  window's edges, the same step, a sensor gone, an attempt still judged,
  the save and a 2.28.5 save, a restart either side, the clock; the 8 Dec
  morning through the controller (2.28.5 reproduced with both rules off:
  the false "full" at 04:54:53, the buffer run at 06:23:14, the false
  cut-out at 07:04:32, the anchor missed; now `room_call_ended` at
  04:54:53, the 06:30 anchor joining the living room's burn at 06:15:00,
  no cut-out at 07:04, an attempt at 07:12:49; at four tick phases) and
  through the real manager on `tests/hotwater_rig.py` (the same, the
  statistics' run and burn records and the overlay's verdict); after the
  review: the lower bound (5 Dec 19:42 on the evening fixture, with the
  living room's regulator at 19:42:04, `buffer_failed` at six tick phases
  and both anchor sets, `room_call_ended` without the bound), the words
  after a run the rule ended (and not after one the hold ended), the full
  cycle's first cut-out at the ending's time, and a room first seen in stop
  left out of `rooms_shut` through the manager, also after a restart). The
  fixture's `extra_zone` holds the master bathroom's heating % (11-58 %
  05:03-06:12) and its circuit select (`no_heating_circuit` all morning):
  the manager read it as not calling, and the replays leave it out. The rig's
  `replay` and `prime_recording` take a `fixture` and every room's modes
  (`room_modes`); `tests/hotwater_replay.recording` takes the observer's
  settings and a tick phase.

## Brand assets

- Home Assistant (2026.3+) loads the integration logo locally from
  `custom_components/roomstat/brand/` (`icon.png` 256×256, `icon@2x.png`
  512×512, `logo.png` 256×256). A `brand/` folder in the repo root is not read.
- The HACS store resolves icons from brands.home-assistant.io, which needs a PR
  to `home-assistant/brands` (`custom_integrations/roomstat/`).

## Tests

```bash
python -m pytest tests/ -q
ruff check .
```

- `tests/ha_harness.py` provides a minimal HA stub, so end-to-end tests run the
  real `RoomstatClimate` code (`test_frost_preset_persistence.py`,
  `test_summer_mode.py`, `test_schedule.py`, `test_autotune_climate.py`,
  `test_fail_cold_entity.py`) and the binary sensors. It needs Python ≥ 3.11
  (`asyncio.timeout`); CI uses 3.12.
- `tests/test_preheat.py` (the rule, the learner, the log lines shadow and
  live, the target in use, HA-free), `tests/test_preheat_entity.py`
  (through the entity: shadow sends what off sends, an outing line by line,
  changes by hand while out, restarts) and `tests/test_preheat_on.py`
  (mode on: each level heats, the heading-home heat-up after its settle
  and a restore with no extra command, a cycle at once only when the target
  moves, the schedule and back to automatic while out, what still wins,
  endings, a restart that carries the start over, and the 2.18.0 review's
  findings: a burst of Home ETA updates, a change during the bridge wait, a
  scheduled Away, a failing decision, an arrival mid-preheat and the
  auto-tuner, a retarget after removal).
- `tests/test_lookahead.py` (the correction, the regulator's hold, the
  tuner's demand, the learner on a synthetic Tado, persistence, the options
  form's checks) and `tests/test_lookahead_entity.py` (through the entity:
  a release and its answer, the lowered command, the tuner's sample, an off
  before the answer, no heating sensor, persistence with its TRV, reset, a
  failure that leaves the room regulated).
- `tests/tado_plant.py`: helpers the entity tests share (a clock, a
  Tado-like plant that holds every command as a Tado does, an entity
  factory).
- `tests/test_regulation_trace.py` (2.24.0, moved from the dosed top-ups'
  entity tests): six hours on a Tado-like valve, every command and its
  time compared with the run recorded on commit f293136 (2.14.1),
  `tests/fixtures/regulation_trace_2_14_1_calls.json`.
- `tests/test_lost_off.py` (2.24.0, moved from the same file): the lost-off
  check through the entity.
- `tests/test_migration.py` (2.24.0): the config entry migration to minor 3
  (`async_migrate_entry` on the stubbed Home Assistant: the dosing options
  and the Top-up gain sensor go, a v1 entry takes both steps, a current one
  is left alone), the sensor removed again at setup after a downgrade, and
  a 2.23 save with a pulse running loading with its `dosing` key ignored.
- `tests/test_tado_report_time.py` (2.19.0: Tado's report time, the
  lost-off rule with and without it, through the entity on a zone polled
  every 3 min, the refresh planner and the refresh after a command).
- `tests/test_hold_band.py` (2.20.0: the hold's band options, the
  regulator's stop and release on them, the activity line's numbers, the
  tuner's thresholds following the band, through the entity with and
  without a reload; 2.21.0: the release look-ahead option; 2.25.0: 0.05
  steps, the owner's ±0.15).
- `tests/test_window_override.py` (2.22.0: a change by hand overrides an
  open window, the study's 3 Nov 2026 presses, the open delay, Frost and
  Boost, what does not override it, while overridden, Resume schedule back
  to the window, Off then Heat, the tuner, a reload, the controller;
  2.22.1: an Off or Away picked by hand keeps its sticky override, the
  study's 6 Nov 2026 presses replayed).
- `tests/test_climate_native.py` (2.23.0: the native temperature API, no
  old name anywhere in the thermostat's classes).
- `tests/test_preset_temperature_in_place.py` (2.26.0: the rule, through
  the entity: the target moves at once on the same room, learning and
  slope stay, the learned gains stay in use, more heat still settles, a
  failure leaves the room regulating; the listener: in place or a reload).
- `tests/test_integral_restore.py` (2.25.3: the rule, and through the
  entity: saved with the room, carried on by a reload and used by the first
  hold after it, not after an hour, from another TRV or a save from
  before).
- `tests/test_integral_frost_hold.py` (2.27.0: the rule on the regulator,
  kept at the frost level and still decaying elsewhere, the margin, the
  3-h limit and its counter, the limit at 0 as before, `switched_off`; the
  activity line and the record; the simulator's traces identical on an
  ordinary schedule; through the entity: Frost protection by hand and
  back, compared with the rule off, an open window, more than 3 h, a
  reload in a Frost spell, a save from before, switched off; the living
  room's 14 Nov 2026 evening replayed, +0.42 kept against +0.05).
- `tests/test_valve_step.py` (2.25.2: a half-degree Tado zone through the
  entity: commands on the step, nothing sent again, fewer commands, a
  minimum change of 0.1 no dearer than 0.3, the activity line, a command
  from before the change held as the zone rounded it).
- `tests/test_coast_rules.py` (2.23.2: the 29 recorded heat-ups of 1–9 Nov
  2026, `tests/fixtures/heatups_2026_11.json`, measured as before but the
  three whose room rose by itself; the coast's end on synthetic shapes; the
  one-time re-check of the four rooms' saves of 9 Nov and its activity
  lines through the entity).
- `tests/test_heatup_start.py` (2.24.2: a heat-up's step from the last
  target that stood, the study's 10 Nov tap through the tuner and the
  entity, Off, preheat's arrival, a reload, an older save, the clock; the
  study's 12 Nov save re-checked, `tests/fixtures/autotune_study_2026_11_12.json`).
- `tests/test_hold_run_heatups.py` (2.27.1: a heat-up the hold ran is
  logged and not counted, at full power and a full push as before, the
  re-heat that ends it, a trial, the kept five, a reload mid-episode and
  one saved before, a gain change; the living room's 15 Nov 2026 evening
  replayed from `tests/fixtures/living_room_2026_11_15.json`, as booked
  and as now; its 16 Nov save re-checked (21.3 → 16.4 min, once, only what
  it pulled up, the trial's fallback); the 29 recorded heat-ups (four the
  hold's) and the 9 Nov saves; through the entity: each cycle's flag, and
  the re-check's activity lines).
- `tests/test_hold_swing.py` (2.27.2: a swing is the gains' only when the
  integral swung with it; the living room's three windows of 12 and 17 Nov
  2026, `tests/fixtures/hold_swings_living_2026_11.json`, judged on their
  shape as live and as the stop/release cycle with the integral, the
  evidence in them (stop, valve, peaks), the night of 16–17 Nov through
  `observe` with and without the integral (the live Kp and Ki cuts); the
  rule on synthetic swings (cycling, rising, falling, the threshold, not
  told); the verdicts (Ki only, the emergency, no emergency or rollback for
  the stop/release cycle, no Ki vote, the window cleared); persistence of
  `HoldMetrics` and older saves; closed loop, a generic living room whose
  stop/release cycle took Ki 0.0004 → 0.00005 in two days on the shape
  alone, left alone; through the entity, each cycle tells the integral).
- `tests/test_hold_buffer.py` (2.27.5: a swing is judged over the last 6
  h; the living room's night of 21–22 Nov 2026,
  `tests/fixtures/hold_window_living_2026_11_22.json`, as live with a 24-h
  buffer (the 03:20 cut and the 06:20 follow-on step, the trim and its
  steps) and no swing with 6 h, where a buffer starts to flag it (7.5 h),
  the evidence in it (people, the valve shut, the drain and the rebuild),
  through `observe` both ways; the 20 Nov 03:35 window still the
  stop/release cycle; `analyse_hold` judging only the last 6 h, how slow a
  cycle 6 h sees, the tracker's 6 h, hold windows not saved). With it,
  `tests/test_boost_override.py`'s `TestTheScheduleEndsABoost` (the 20 Nov
  second bedroom's Boost ended by the schedule, the line and the
  attributes; not for its own end, a preset by hand or a window) and the
  card's `Schedule · Night` after it and its confirmation text
  (`tests/test_card_status.py`).
- `tests/test_presence_arriving.py` (2.27.6: someone counted home while
  the home delay runs, through the entity: from away mode shown then
  cleared at the restore, the schedule moving on meanwhile, a repeated
  "on", a flicker, a home action that finds the sensor off, a reload
  inside the delay, summer mode, a window; a change by hand that stays and
  an Off by hand that ends; the event and decision lines; preheat on with
  someone close (the owner's 23 Nov 2026 case); the same commands and
  setpoints with the display path off). With it, the controller's
  `home_at` (`tests/test_presence_override.py`) and the card's
  `Home · …` lines (`tests/test_card_status.py`).
- `tests/test_trial_rules.py` (2.27.3: a short landing ends a trial, the
  vote applied at once or after the 12-h limit, 0.15 short or exactly 0.2
  does not, a cut-short, never-told-to-stop or hold-run heat-up does not,
  not when the trial's overshoots so far would roll it back (`confirm_up`
  3), the second judged one as before, an oscillation, a reload; the 3-day
  timeout and its line, a stale save ended on its first cycle; a new
  configured gain ending a gain change on trial says so; the second
  bedroom's 15–18 Nov 2026 replayed; through the entity: a stale trial's
  line, a fresh one carried on, a new configured Kp or braking time as a
  line after "Started").
- The hot water entry's tests (2.28.0) are listed under "Hot water and
  boiler statistics"; `tests/hotwater_harness.py`, `hotwater_replay.py`,
  `hotwater_rig.py` and `vol_stub.py` are their helpers, not test modules.
- `tests/test_comfort_day.py` (2.28.2: the day's counters, HA-free: the
  hours, the gap, midnight and DST, a clock set back over midnight and a
  change of time zone, the cycle's start and the floor, each save field),
  `tests/test_comfort_day_statistics.py` (the sensors' statistics through
  the entity and `tests/ha_statistics.py`, a helper, not a test module)
  and
  `tests/test_comfort_day_entity.py` (through the entity and its four
  sensors: top-ups and the first decision after a start, midnight, a clock
  set back, a change of time zone (`ha_harness.set_time_zone`), the writes,
  `last_reset`, a day's rows), see "Comfort state".
- `tests/test_comfort.py` (2.28.1: the comfort state's rule, HA-free) and
  `tests/test_comfort_entity.py` (through the entity and its sensor), see
  "Comfort state".
- `tests/test_preset_numbers.py` (2.21.0: the preset temperature numbers
  step and store tenths, as the thermostat does; a step of 0.5 refused a
  Comfort of 20.6 in the UI).
- `tests/test_off_and_automatic_while_away.py` (Off until someone is home,
  Away and Resume schedule while out back to automatic, the 27 Oct 2026 day
  replayed, restarts and pre-2.12 snapshots).
- `tests/plant_sim.py` models timer overlays (`ProxySettings.heat_timer_s`,
  `PlantParams.tado_schedule_c`: 5 °C, or None for Off) and
  `RoomSim.kill()` (the proxy stops, the room and valve carry on); the
  fail-cold checks are in `tests/test_fail_cold.py`.
- Tests bypass `__init__.py` by loading modules with
  `importlib.util.spec_from_file_location`.

## Versions and releases

- Bump together: `manifest.json` → `"version"`, and the version badge in
  `README.md` (2.28.10; the room card is 1.7.0, `CARD_VERSION`). The minimum Home Assistant version is `hacs.json` →
  `"homeassistant"` (2026.11.0 since 2.23.0) and the HA badge in `README.md`.
- Release notes (GitHub release, English, Markdown):

  ```
  ## v{VERSION} – Short title

  ### New
  - …

  ### Fixes
  - …

  ### Breaking changes (if any)
  - What changed and what users need to do

  ### Installation
  Via HACS → Roomstat → Update, then restart Home Assistant.
  ```

## Documentation

- One file: `README.md`. Plain, short English.
- It lists only what Roomstat changes compared with upstream, plus how to
  install and use those changes. Point to the upstream README for everything
  else. No parameter tables.
- When a feature changes, update its line in "What's different".
- Design rationale belongs in code docstrings and in this file, not in extra
  docs.

## Known quirks

- **iOS Companion App:** `ha-entity-picker` crashes in the iOS WebView. It's an
  HA bug, not this integration. Use a browser for the options flow.
