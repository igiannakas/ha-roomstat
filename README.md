# Roomstat

[![Tests](https://github.com/igiannakas/ha-roomstat/actions/workflows/tests.yml/badge.svg)](https://github.com/igiannakas/ha-roomstat/actions/workflows/tests.yml)
![Version](https://img.shields.io/badge/version-2.28.10-blue)
![HA](https://img.shields.io/badge/Home%20Assistant-2026.11%2B-41BDF5)

Roomstat heats each room to the temperature measured by a sensor in the room,
not the temperature at the radiator. It works with Tado V3+ and Tado X radiator
thermostats in Home Assistant.

Roomstat is based on
**[Tado X Proxy Thermostat](https://github.com/kinimodb/ha-tadox-proxy)** by
kinimodb. Read the upstream README for what the integration does, how it
regulates and what its settings mean. This page lists only what Roomstat
changes.

## What's different

**Tado V3+**
- **Works with Tado V3+ radiator thermostats**, not just Tado X. Connect them
  through Home Assistant's **HomeKit Device** integration, paired with the Tado
  Internet Bridge. That connection is local and fast, with no daily limit.
- **Commands stay at 25 °C or below**, the highest value V3+ accepts. The
  original sent up to 30 °C. V3+ refused those commands, so the room didn't
  heat.
- **Cloud fallback.** A valve sometimes drops off HomeKit for a few minutes
  or longer. Pick the room's Tado cloud thermostat under **Configure → TRV
  Communication → Fallback thermostat**, and Roomstat controls the room
  through it until the valve is back. Auto-tune keeps learning meanwhile.
  If the cloud is the more reliable link for you, turn on **Use the fallback
  first**: Roomstat then commands the room through the cloud and uses HomeKit
  only while the cloud is down, still reading the valve over HomeKit for
  auto-tune. Each cloud command costs Tado API calls, so this needs a plan
  with enough daily quota (Auto-Assist).
- **Cloud only.** To stop using HomeKit altogether, pick the room's Tado
  cloud thermostat as **Configure → TRV Communication → Thermostat (TRV)**
  (if it was the fallback, the fallback is removed), then disable the
  HomeKit Device integration. Roomstat recognises a cloud thermostat and
  allows for its polling delay before it re-sends a command. Turn on
  **Configure → TRV Communication → Refresh the cloud thermostat after a
  command** to see each answer half a minute after the command instead of
  at the next poll; commands to several rooms within that time share one
  refresh, and each refresh costs Tado API calls (about 5 with polling
  trimmed).
- **Gentle on the bridge.** Commands from different rooms go out at least
  5 seconds apart. Roomstat checks every minute that each valve still holds
  its last command, and sends it again only if it doesn't, so you can set
  **Overlay refresh interval** to 0. A valve that keeps not showing a command
  is asked less and less often, down to once every 30 minutes.
- **Commands on the valve's own step.** A Tado cloud zone takes half
  degrees: it holds 17.7 °C as 17.5. Roomstat sends each command the way the
  valve will hold it, so a change that rounds to what the valve already
  holds isn't sent, and the valve's rounding never counts as a lost command.
  A command near the middle of two steps stays where it is until it is
  0.1 °C past the middle, so the valve doesn't flip between them. With this,
  a **Minimum change threshold** under 0.5 °C costs nothing extra on such a
  valve.
- **Quick changes don't reach the valve.** After a change from the
  dashboard, a script or a voice assistant (a preset, a temperature, a
  preset temperature, on/off, resume schedule), more heat waits until
  nothing has changed for 15 seconds, so pressing Comfort then Frost
  protection sends nothing. A Tado valve that gets an off seconds after a
  heat command can heat for a quarter of an hour anyway, so an off sent
  within a minute of a heat command is sent once more a minute later. With
  the zone's heating power sensor set (**Configure → Valve look-ahead →
  Valve heating power sensor**), a valve that still reports heating after
  an off gets it again, at most twice per heat command: 3 minutes after the
  off on a Tado zone, whose heating sensor says when the valve itself
  reported, 8 minutes otherwise. More heat also waits while a window's open
  delay runs. Less heat and off always go at once; the schedule, presence
  and windows wait only within those 15 seconds. **Heat** sent to a room
  that is already heating no longer ends an open window's frost protection.
- **"Heating" means the valve is open.** The thermostat reports heating
  (its `hvac_action`) only while the zone's heating power sensor reads above
  0 %; without that sensor, what the valve itself reports; only with
  neither, its setpoint over the valve's reading. A Tado valve often stays
  shut on a small push over its reading, so the setpoint alone showed rooms
  heating while the boiler was idle.
- **You can override an open window.** A preset, Boost or temperature you
  pick while a window is open (from the card, a script or the thermostat)
  heats the room now, as if the window were shut, until the window closes;
  the next opening acts as usual. Resume schedule goes back to the window's
  frost protection while it is still open; the schedule itself never
  overrides it. The card then shows the open-window badge.
- **Handles failures.** A valve that is off isn't sent temperatures it would
  refuse. A failed command is tried again a few minutes later and logged
  once, not every time; the thermostat's `last_command_error` attribute shows
  it. **Off** stays off and is sent again if the valve doesn't take it. A
  valve put back on its Tado schedule (from the app, or by an expired timer)
  gets its command again.
- **Fails cold.** Full power on a Tado cloud thermostat can be a timer, so a
  dead Home Assistant, network or cloud can't leave a radiator on for hours.
  A watchdog shuts the valve if regulation stops, and an **Out of band**
  sensor per room reports a room stuck too warm or too cold. See
  [Fail safe](#fail-safe).
- **Repairs for lost entities.** If the valve, the room sensor or any helper
  a room uses is deleted, renamed or disabled, a repair appears under
  **Settings → Repairs** after 5 minutes. **Fix** lets you pick the entity to
  use instead. A room sensor with no reading for 15 minutes is reported there
  too; until it's back, the radiator keeps its last setting.

**Control**
- **A controller made for the Tado valve.** A Tado valve has its own
  controller: it only opens fully when asked for much more than it reads,
  only stays shut when asked for much less, and in between reacts late and
  partly. So Roomstat heats up at full power and shuts the valve early
  enough for the radiator's leftover heat to reach the target. Near the
  target it adjusts the valve firmly (**Kp**, 4 by default), shuts it a
  little ahead of an overshoot, and keeps it shut until the room needs heat
  again: a Tado asked for just under its own reading trickles heat into a
  room that is already warm enough. Rooms hold within about 0.05 °C.
  Settings under **Configure → Controller**.
- **Off means off.** When a room needs no heat, Roomstat switches its valve
  off instead of setting 5 °C, and a valve it finds on its Tado schedule is
  taken back. A valve is always either heating at Roomstat's setpoint or off.
  Heating again is one command: setting a temperature turns an off valve back
  on.
- **Heat-up braking.** **Heat-up braking time** (10 minutes by default) is
  how far ahead Roomstat predicts where the radiator's leftover heat will
  carry the room, so heating stops before the target rather than after it.
  A small deficit that the controller still answers with a strong push
  (2.5 °C or more over the valve's reading, which a Tado answers at about
  full power) stops the same way. Near the target the valve is shut at least 10
  minutes ahead. If a long braking time sees an overshoot coming while the
  room is still below the heat-again line, the valve is shut until the room
  stops rising (it heats again if it stalls short), instead of being
  switched off and on again. 0 = no anticipation in heat-ups. Auto-tune can
  learn it.
- **The band near the target is yours to set.** **Stop this far over the
  target** and **Heat again this far under the target** (Controller section,
  0.1 °C each by default, 0.1–0.5 in steps of 0.05) are where the valve is shut ahead of an
  overshoot and where heating starts again. A wider band means fewer stops
  and restarts and a bigger swing; auto-tune allows for the band's own swing.
  **Heat again look-ahead** (10 minutes by default, 0–30) is how far ahead a
  cooling room is released, so the heat arrives about when it bottoms out.
  Until 2.21.0 it was 20 minutes, which released rooms while they were still
  warm, often above the target.
- **After a window closes, the room gets time to re-warm by itself.** The
  walls, furniture and radiator kept their heat; only the air went, and it
  comes back on its own within 15–40 minutes. **Window close delay** is the
  minimum: heating then waits until the room is rising less than 1 °C/h
  (at most 30 minutes after the close). 0 resumes at once. Meanwhile the
  card says how long: "Window · 6–28 min" until heating can first
  come back, then "Window · up to 18 min" while the room is still re-warming (the
  activity log adds the re-warm rate), and "Window · <1 min" for the last
  minute. The wait ends at the first reading that shows the room has
  stopped re-warming. A preset, Boost or temperature you
  pick meanwhile ends the wait; Resume schedule and the schedule itself
  don't: they take effect when it ends. Resume schedule after such a change
  goes back to the wait, if the room would still be in it. Auto-tune does
  not learn from the heating that follows a window.
- **Auto-tune.** Learns Kp, Ki and the braking time of each room in the
  background, from everyday heat-ups. Off by default. See [Auto-tune](#auto-tune).
- **Valve look-ahead.** A Tado valve looks ahead on how fast its own
  reading moves. After a heat-up, when the radiator cools and the valve's
  reading falls, it opens harder than Roomstat asked. With this on,
  Roomstat lowers its hold commands while the valve's reading falls, by a
  look-ahead it learns from the valve's own answers. Off by default. See
  [Valve look-ahead](#valve-look-ahead).
- **A trace per room.** Diagnostic sensors for the command sent to the valve,
  the room error and the regulation mode, updated every cycle. The first two
  keep long-term statistics, so you can look at a room's behaviour weeks later
  even after the recorder has purged the detail. With debug logging on for
  `custom_components.roomstat`, every cycle also writes one line to the log
  with its whole decision.
- **An activity log per room.** The **Activity** sensor says in a line what
  the room is doing and why, and why it isn't doing something else (no full
  heat yet, a command waiting for the rate limit), with the valve's own
  reading and what the valve has been told. It also notes events (modes,
  schedule, windows, presence, failed commands) and what auto-tune changed
  or why it changed nothing. See [Activity log](#activity-log).
- **A comfort state per room.** The **Comfort** sensor reads `on_target`,
  `warming_up`, `too_cold`, `too_warm`, `cooling_down` or `not_heating`
  (within 0.3 °C of the target counts as on target). A room above a target
  that was just lowered (a schedule change, a Boost ending, Away) is cooling
  down, not too warm, and a room below a target that was just raised is
  warming up, not too cold, until it first gets there or for at most 3
  hours. A change of the target smaller than 0.3 °C changes nothing. While
  nobody is home a room above Away is cooling down, never too warm. Off,
  summer mode, an open window and Frost protection read `not_heating`.
- **The comfort state's day.** Four sensors per room count today's hours
  **Too cold**, **Too warm** and **Warming up**, and today's **Top-ups**
  (Roomstat going back to holding the room's temperature after a heat-up
  or with the valve shut). They reset at local midnight and keep long-term
  statistics, so a dashboard can read a day's total without History stats
  helpers.
- **A preset temperature takes effect without a reload.** Changing a
  preset's temperature (the number entities) is applied to the running
  room at once; upstream reloads the room for it. Any other setting still
  reloads the room.

**Modes**
- **Schedule.** The room follows a helper that your scheduler sets. Manual
  changes win for a while, then the schedule takes over again. See
  [Schedule](#schedule).
- **Summer mode.** One switch turns every valve off and keeps it off. See
  [Summer mode](#summer-mode).
- **Away and Off stay** until you change them, also when the schedule moves on.
  An Off ends when someone comes home after everyone was out (below).
- **Eco is called Night.**
- **Presence** can be an `input_boolean` as well as a binary sensor. While
  the home delay runs after someone is counted home, the card reads
  `Home · Day in <1 min` (what comes back, and when), not
  `Nobody home` (since 2.27.6).
- **A change by hand while nobody is home takes effect.** Pick a mode or a
  temperature on your way home and the room heats straight away. The change
  lasts until someone is home, or at most **Configure → Presence sensor →
  Change while away lasts** (240 minutes by default, 0 = until someone is
  home); then the room goes back to Away. A temperature that heats less than
  Away stays. Anything that sets a mode or temperature counts, an automation
  too, so keep schedules in the schedule helper. The original only saved the
  change for when you got back.
- **Off lasts while nobody is home.** Pick **Off** (Frost protection) while
  out, or leave with a room on Off, and it stays Off, not Away, with no
  limit. When someone comes home the schedule comes back (Comfort without a
  schedule). An Off picked while you stay home lasts until you change it.
- **Away or Resume schedule while nobody is home is back to automatic.** Any
  change by hand, an Off included, ends: the room goes to Away (with preheat
  on the way home), and coming home brings back the schedule. It is the easy
  way to undo whatever was set while out, from the cards' Away or Schedule
  buttons or a script. Switching the room off and on again does the same.
- **Preheat on the way home.** While nobody is home, Roomstat works out from
  [Home ETA](https://github.com/igiannakas/ha-home-eta) what each room should
  aim for, and heats it there: the temperature coming home restores once
  someone is close to home or heading home in time, a little lower while
  someone is nearby, Away otherwise. A Shadow mode only logs it. See
  [Preheat on the way home](#preheat-on-the-way-home).
- **Fixes:**
  - the chosen mode survives restarts, reloads and window open/close;
  - a running Boost carries on after a restart;
  - a warm-up running during a restart still stops on time: Roomstat keeps
    the room's recent readings it predicts from;
  - what the controller has learned a room needs near its target (its
    integral) carries on after a restart or a settings change, unless the
    room was down for more than an hour. It is also kept while the room is
    on Frost protection, its window is open or it is switched off, for up to
    3 hours, so the room does not run short when it heats again;
  - a Boost saved by the window or presence logic comes back as Comfort.

**Hot water and boiler**
- **Hot water control.** Add one **Hot water** entry for the house and
  Roomstat runs the Tado hot water zone from the boiler's own pipes: three
  reheats a day, each started up to an hour early when a room is making the
  boiler cycle, each ended when the cylinder stops taking useful heat instead
  of cycling on until a timer ends; hot water as a buffer when a room's
  heating makes the boiler cut out; a weekly full cycle to about 60 °C;
  away, vacation and an off switch. See [Hot water](#hot-water).
- **Boiler statistics.** From the same two pipe sensors: burns, starts and
  cut-outs, condensing and non-condensing time split by room heating, hot
  water and both, a gas estimate calibrated by the meter readings you type
  in, and a verdict on every room heat-up with and without hot water.

**Dashboard**
- A room card comes with the integration, with an optional hot water line.
  See [Dashboard card](#dashboard-card).

**Renamed**
- New name and internal ID (`roomstat`). Rooms set up in Tado X Proxy aren't
  taken over; add them again in Roomstat.

**Removed**
- The "Follow physical thermostat" switch and its two settings. If you turn
  the dial on the radiator, the next command from Roomstat overrides it.
- The original PI controller, its derivative brake and adaptive gain
  scheduling (with its four settings), replaced by the controller above.
  Rooms set up before 2.2 are converted on the first start: Kp becomes 4,
  and a braking time of 0 becomes 10 minutes.

## Install

Roomstat needs Home Assistant 2026.11 or later (since 2.23.0).

1. In HACS, open **⋮ → Custom repositories**. Add
   `https://github.com/igiannakas/ha-roomstat` as an **Integration**.
2. Download **Roomstat** and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Roomstat**.
4. Pick **Room**, then the radiator thermostat (for V3+, the one from
   HomeKit Device), a temperature sensor in the room, and a name. Add one
   entry per radiator thermostat. Hot water is one more entry: see
   [Hot water](#hot-water).

Everything else is under **Configure** on each entry.

## Auto-tune

Turn it on per room: **Configure → Auto-tune → Enable auto-tune**.

- It learns from heat-ups: a target that rises by 0.5 °C or more while the
  room is cooler, for example a schedule going from Night to Comfort. The
  dead time and heat-up rate need a rise of 0.6 °C or more.
- The rise is counted from the last target that stood for 15 seconds or
  more. A target picked by mistake and taken back within seconds (say 15.5,
  then Resume schedule) is not where a heat-up starts from.
- It measures a heat-up only up to the room's own peak. If the room's rise
  slows after the valve shuts and then speeds up again with no heat (people,
  sun), that later rise is not counted. The status shows how much was left
  out. A rise after the valve shuts that lasts longer than any radiator's
  leftover heat (more than 45 minutes' worth) is not counted at all: it
  came from something else. That heat-up's dead time and heat-up rate are
  then measured only up to the moment the valve shut.
- It learns only from heat-ups that ran at full power. Below 0.8 °C short
  of the target the hold runs the climb instead of a full heat-up, unless
  its push gets strong enough to count as one. How such a climb ends, and
  how far it overshoots, says nothing about the radiator's leftover heat
  that the braking time stands for. Such a heat-up is shown in the activity
  log with what it measured, and nothing of it is counted (since 2.27.1).
- Near the target it lowers Kp or Ki only for a swing the gains made: one
  where the hold's integral winds up and drains with the room, cycle after
  cycle. The usual stop and top-up cycle (shut a little early, the room
  carried over by the radiator, people or the sun with the valve shut,
  heating again just under the target) is shown in the activity log as
  "the stop/release cycle, not the gains: no cut" (since 2.27.2). Until then
  such evenings cut Kp and Ki a little at a time, with no way back up. A
  swing is judged over the last 6 hours (since 2.27.5; a whole day until
  then, which could piece an evening of people, the night's sag and a
  top-up into one "swing" and cut both gains for it).
- Saved heat-ups are checked once against those rules when the room starts
  (since 2.23.2, 2.24.2 and 2.27.1). A braking time that such a heat-up had
  pulled up goes back to what the room's other heat-ups give. A dead time or
  heat-up rate it may have taken from the room's own rise is dropped. The
  activity log says what changed.
- The first values appear after the first heat-up, and they settle in about a
  week.
- A heat-up carries on after a restart or a settings change. If readings stop
  for more than 10 minutes (a long restart, or a valve that drops off), it
  ends early but keeps what it measured.
- It changes values a little at a time, stays within safe limits around your
  own values, and undoes any change that makes things worse.
- A change towards more heat (less braking, more Ki) is on trial: it is
  judged on the next two heat-ups that run their course, and undone if they
  overshoot more. Meanwhile nothing else changes. The trial ends, the change
  kept, after 3 days (7 until 2.27.3), or at once when such a heat-up lands
  more than 0.2 °C short of the target: an early stop is not what the trial
  guards against, and the "less braking" that landing asks for can then
  follow (since 2.27.3). The activity log says when a trial ends either way.
- The braking time leans towards stopping early. More braking (a cooler
  landing, topped up after) is taken in full steps. Less braking (a warmer
  landing) moves only part of the way after each heat-up, about 1–2 minutes,
  because one heat-up's result says more about people and the weather than
  about the radiator.
- Sensors per room:
  - Kp, Ki and braking time in use;
  - auto-tune status;
  - what it measured (dead time, coast time, heat-up rate, last overshoot).
- **Reset auto-tune** forgets everything it learned. Changing the braking
  time yourself also starts learning again.
- Changing Kp or Ki yourself keeps what full-power heat-ups taught (dead
  time, heating rate, coast, the learned braking time, and so preheat's
  heat-up time): Kp and Ki play no part in them. It restarts only what the
  gains shaped: their own adjustments and the hold windows (heat-ups the
  hold ran are not kept at all). The activity log says so after the room's
  start line (since 2.27.3), and also when it ends a Kp or Ki change on
  trial.

You can set the braking time by hand instead, under **Configure →
Controller → Heat-up braking time**, with **Learn heat-up braking** off.

## Valve look-ahead

Turn it on per room: **Configure → Valve look-ahead**, then pick the
zone's heating power sensor (for a Tado zone, `sensor.<zone>_heating`).
The sensor is worth setting with the look-ahead off too: Roomstat also uses
it to catch an off the valve didn't take (see "Quick changes don't reach
the valve" above) and to weigh the [Out of band](#fail-safe) evidence.

- While the room holds near its target, each command is lowered by the
  look-ahead times how fast the valve's own reading is falling (at most
  1.5 °C). A flat or rising reading changes nothing, and heat-ups at full
  power are not touched, so it only ever takes heat away.
- The look-ahead starts at 0. Each top-up from a shut valve teaches it: the
  valve's first heating power report, against what it was asked and how fast
  its reading fell. It moves only once at least 6 top-ups, 3 of them on a
  reading falling 1 °C/h or more and with pushes varied enough to show how
  the valve answers a push, pin the look-ahead down to within about ±5
  minutes; then it goes half the way to what they show per top-up (up to
  20 minutes). On a Tado zone each answer is timed by the valve's own
  report.
- The **Valve look-ahead** sensor shows the value in use, with what the
  learning has seen. The activity log has a line for each top-up it learns
  from.
- The trade-off: in a simulation of a living room it cut the valve's first
  heat after a heat-up by about a quarter, but the overshoot after top-ups
  barely moved, and the room spent more time a little under its target.
  Judge it on your own room's trace sensors.
- **Reset auto-tune** forgets the learned look-ahead too. Another valve
  (a changed TRV) starts afresh.

## Activity log

Each room has a sensor named **Activity** (its entity ID follows the room's
name, for example `sensor.living_room_thermostat_activity`). Its state is the
latest line, so its history (and the logbook) is the room's log. For example:

```
Holding (the coast stalled 0.5 short): 0.5 below, valve pushed 1.9 over its
reading (P +1.4, I +0.00; I rests outside ±0.3; full heat only from 0.8 below)
| room 19.5 → 20.0 Comfort | TRV 19.2 heating | Tado 21.1
```

- A new line is written when the decision changes (the mode, what the valve
  is told, the valve's own state, a command waiting or failing, the target),
  and every 5 minutes while only the numbers move. The thermostat's
  `activity` attribute is always the live line.
- Events get a line too: a mode or temperature change, the schedule, a
  window, nobody home, a command that failed or was sent again, a restart,
  and each auto-tune verdict (what it changed, or why it changed nothing). A
  verdict longer than a state allows continues on the next line (`…`).
- The `log` attribute keeps the last 30 lines, newest first. It isn't stored
  in the recorder. To read it on a dashboard:

```yaml
type: markdown
content: >-
  {% for line in state_attr('sensor.living_room_thermostat_activity', 'log') %}
  - {{ line }}
  {% endfor %}
```

## Preheat on the way home

While nobody is home, Roomstat works out what each room should aim for and,
in mode **On**, heats it there: the room stays in Away (coming home restores
the schedule as always), but its target is the one below instead of the Away
temperature. In **Shadow** it only logs what it would do and the room stays
at Away: a way to check its decisions against real arrivals first.

**Set up**, per room, under **Configure → Preheat on the way home**:

- **Mode:** **Off**, **Shadow** (log only) or **On**.
- **Expected arrival:** a timestamp of the first expected arrival home,
  such as Home ETA's `sensor.home_eta_expected_home`.
- **Someone close to home:** on while someone is home or within 800 m, such
  as `binary_sensor.home_eta_someone_close_to_home`.
- **Someone nearby:** on while someone is within their near-home radius,
  such as `binary_sensor.home_eta_someone_nearby`.

The room needs a presence sensor and at least one of the three entities:
preheat only works while away mode is in charge (nobody home, no change by
hand, no window open, heating on, not summer mode). The Preheat sensor says
**Not in charge** otherwise, with the reason in its attributes.

**What each room aims for**, the warmest that applies:

- **Someone close to home:** the temperature coming home restores (the
  schedule's, for example Comfort 20 °C), however long they stay.
- **Someone nearby:** the **30-minute temperature**: the temperature coming
  home restores, less what this room typically recovers in its first 30
  minutes of heating, rounded down to 0.1 °C. The room is then back at its
  target about 30 minutes after someone walks in, up to about 45 on a slow
  day.
- **Someone heading home:** the temperature coming home restores, from the
  room's heat-up time before the expected arrival. The heat-up time is the
  room's dead time, plus the degrees to go at its heating rate (both learned
  by auto-tune), plus a lead. It stops when the trip home is over, when the
  arrival slips later and the room isn't due any more (it starts again when
  the new arrival is due), or after the longest preheat.
- **Otherwise** Away.

If coming home would heat no more than Away (the schedule says Away or
Frost protection), there is nothing to preheat.

Coming home is the normal restore: a room preheated to its target is
already there, so nothing more is sent. In mode On a change from Home ETA
that moves the target reaches the valve at once (more heat after it has
stood 15 seconds, so a burst of updates can't send heat and an off seconds
apart); a new expected arrival that leaves it where it was sends nothing. A
schedule that switches to Away while you're out is followed: nothing to
preheat, and coming home during that block restores Away.

**Manual control wins.** While nobody is home, **Off** keeps the room off
with no preheat until someone is home (then the schedule comes back), and
any other mode or temperature takes effect at once (see "A change by hand
while nobody is home" above); preheat stands aside until either ends.
**Away** or **Resume schedule** puts the room back to automatic: Away, with
preheat. An Away picked while someone is home isn't carried into the
absence: when the house empties it becomes away mode and preheat applies as
usual.

**The settings**, under **Configure → Preheat timing** (each is explained
there too):

- **Lead** (5 minutes): added to the heat-up time, so the room is at its
  temperature a little before the expected arrival, not on the dot. Raise
  it if arrivals often come earlier than expected.
- **Heating rate factor** (0.8): the heat-up time uses this share of the
  room's learned heating rate. Auto-tune's rate is the steepest rise of a
  heat-up; the whole heat-up averages slower. Lower starts earlier. With
  0.8, 34 of 37 recorded heat-ups would have started early enough, typically
  24 minutes early; with 1.0, rooms start only 4–8 minutes later and three
  more would have been late.
- **Arrival slip** (20 minutes): if the expected arrival moves more than
  this much later than when the room started, and the room isn't due yet for
  the new time, it stops heating rather than waste it. It starts again when
  the new arrival is due. Raise it if traffic stops it too often.
- **Longest preheat** (240 minutes): a preheat for someone heading home
  stops this long after it first started for that trip home, and doesn't
  start again on it. Slips, restarts and breaks (a window, a change by hand)
  don't reset it. A backstop for a trip home that never ends.
- **Level drop delay** (10 minutes): a drop to a cooler level (close to
  home, then nearby, then Away) waits this long; a rise applies at once. A
  phone hovering at 800 m or at the near-home radius can't make the target
  flap.
- **Arrival lost grace** (10 minutes): if the expected arrival goes unknown
  (the trip home is over, or Home ETA is reloading), a room already heating
  for it carries on this long before it stops. Nothing new starts meanwhile.
- **Default 30-minute recovery** (0.5 °C): used for the nearby temperature
  until the room has learned its own from two heat-ups.
- **Default heating rate** (1.0 °C/h) and **default start-up delay** (20
  minutes): used for the heat-up time until auto-tune has learned the room's
  own, or while auto-tune is off. Slow on purpose: starting early wastes a
  little, starting late arrives cold.

The 800 m and the near-home radius are Home ETA's.

**What it shows**, per room:

- **Preheat** sensor: the decision (Off, Not in charge, Away, Someone
  nearby, Someone close, Heading home). Its attributes are what the
  decision was made with (the target, the room's temperature, the heat-up
  time, when it was due, the expected arrival, the learned values it used),
  fixed until the next decision, so its history is a list of decisions.
- **30-minute recovery** sensor: how much the room typically rises in its
  first 30 minutes after its target rises by 0.5 °C or more, with the room
  0.5 °C or more below it (the median of the last 10). Not counted: Boost,
  the half hour after a window, a heat-up interrupted (a window, the room
  switched off, the target changed), and one that reaches its target within
  the 30 minutes (it shows only that the room can do at least that much). It
  learns whatever the mode, so a room has its own value by the time preheat
  is switched on.
- The thermostat's `preheat_*` attributes: the live numbers, updated every
  minute (not recorded: the Preheat sensor's history has the decisions).
  `preheat_heating_to_c` is the target preheat gives the room right now (mode
  On, while it heats above Away), and the thermostat's target temperature
  shows it.
- The activity log: one line per change of decision, for example
  `Preheat (shadow): heading home: it would heat to 20.0 °C now for the
  expected arrival at 18:42: from 17.4 °C it needs 106 min (start-up 22 min,
  2.6 °C at 0.8 × 2.5 °C/h, lead 5 min)` (in mode On `Preheat: heading home:
  it heats to …`), and one per learned 30-minute recovery. In mode On the
  room's decision lines name it too: `room 18.4 → 20.0 Away, nobody home,
  preheat: heading home`.
- The card, in mode On: `Nobody home · Preheating to 20 °C · ETA 18:42`,
  `Nobody home · Someone close · 20 °C` or `Nobody home · Someone nearby ·
  19.4 °C` while it heats; `Away · nobody home` otherwise. Once someone is
  counted home: `Home · Day in <1 min` until the home delay ends.

## Hot water

Roomstat can run the Tado hot water zone, reading the boiler's flow and
return pipes to see what the burner does. It is one entry for the house:
**Add integration → Roomstat → Hot water**.

**It needs**
- The Tado **hot water** entity (a `water_heater`, from the Tado
  integration).
- Two temperature sensors on the boiler's **flow** and **return** pipes,
  reporting the water temperature. Roomstat expects the real temperature, so
  apply any correction in the sensor's own device, not in Home Assistant. One
  that reports each half degree of change within 20 seconds is enough.
- The Tado hot water **schedule empty (off all week)**, set in the Tado app.
  Roomstat switches hot water on with a timer and ends a run by handing it
  back to that schedule, so the schedule must not heat it; Roomstat does not
  see a schedule block either (Tado shows it as `auto`). There is no backstop
  in Tado: while Home Assistant or the Tado cloud is down nothing reheats the
  cylinder, which loses about 8 °C a day unused.
- To stop hot water, use Roomstat's **Off** or **vacation**. An off set in
  the Tado app is respected while it lasts: Roomstat sends nothing (no
  switch-on, no `auto`), shows "Off in the Tado app", refuses **Now** with a
  message saying so, and starts a run that fell in it once it ends (until 90
  minutes before the next run time). A run of Roomstat's that the app's off
  ends is over (not counted as a reheat). This needs the zone's overlay
  sensor (the Tado integration's `binary_sensor.…_overlay`); without it an
  off in the app is switched on again at the next run time.
- Optional: someone home (as for preheat), Home ETA's expected arrival and
  someone close, the outdoor temperature (for degree days), a gas meter
  helper, and under **Configure → Entities** one more zone that heats from
  the boiler (the heating % sensor and the select that says which circuit it
  heats), so its calls count as a room's. Set it to any other thermostat that
  can call the boiler, a hall thermostat for example: Roomstat does not see
  that thermostat otherwise, and a flame it lights could be taken as proof
  that a hot water switch-on landed. One such zone can be set.

**What it does**
- **Three reheats a day**, at 07:00, 14:00 and 21:00 (**Configure →
  Schedule**). A run may start up to an hour early, at a room's boiler
  cut-out or on a room burn already firing, so the cylinder shares a burn
  that was cycling anyway. It never starts later than its time. It is
  skipped when another reheat ended in the 90 minutes before it.
- **A run ends when the cylinder stops taking useful heat**, not after a
  fixed window. Within the first minutes it stops if the pipes show the
  cylinder already full; after light use it stops at the efficient point,
  before the boiler's overheat cut-out starts its short burns; once the first
  burn has lasted 30 minutes (heavy use) it goes on to the first cut-out. A
  drained cylinder gets a long run, up to 75 minutes. None is brought
  forward or added after heavy use. Between runs extra capacity comes only
  from buffer runs and the **Now** button.
- **Buffer runs.** When a room's heat-up makes the boiler cut out and no hot
  water is on, Roomstat switches hot water on to give the burner more to do,
  however recently the cylinder was reheated (it may then end up hotter
  than the usual 52–55 °C). It helped if the flame stays on for 6 minutes
  (or the return is 4 °C lower); a cut-out within 6 minutes means it did
  not, hot water goes back and no new attempt is made for 30 minutes. One
  that helped stays on until no room has called for 4 minutes (a single
  missed or zero reading of a room's heating does not end it), a cut-out
  (the cylinder takes no more: again 30 minutes without an attempt) or 75
  minutes. A cut-out seen 30 seconds to 3 minutes after the last calling
  room's valve closed (its zone reading 0 %, or its Roomstat room going to
  coast or stop), with no other room calling, is the room's load going, not
  a full cylinder: the run ends as when the room's call ends, with no reheat
  booked and no 30-minute wait. The cylinder may still be full then; if the
  next run finds no flame, its alarm says so. One attempt per room heat-up, and none in the 10 minutes after
  a buffer run ends. After one, the water heater's `store_estimate_is_minimum`
  says the cylinder may be hotter than its estimate (up to 60–65 °C):
  test bath water by hand. **Configure → Buffer runs** turns them off.
- **A full cycle every week**, on Sunday's 07:00 run (the day and run are in
  **Configure → Weekly full cycle**): it carries on through the
  cycling to about 59–60 °C (the store reaches it at the first pause of 5
  minutes with only hot water calling, or 60 minutes after the first
  cut-out). A cycle that reaches its two hours without a cut-out (a room
  sharing the burn all along) is complete too, as long as the boiler burned
  for at least 90 of the 120 minutes. The rest of the week the cylinder sits at about 52–55 °C. A
  cycle that is missed or interrupted stays pending and takes the next run
  (not a buffer run).
  Water at 59–60 °C can scald: test bath water on that day.
- **The boiler's flow setting** (**Configure → Stopping a run**, 64 °C by
  default): set it to what the boiler is set to. The stop rules read the
  flow against it and the boiler's cut-out is looked for 3.5 °C over it.
  The cylinder cannot get hotter than the water the boiler sends it: set
  below 60 °C, the weekly full cycle cannot reach 60 °C.
- **Away:** all runs go on, plus an arrival run when someone is due within 45
  minutes or is close and the last reheat is over 4 hours old (**Reduced**
  gives one run every 12 hours instead). **Vacation** (the water heater's
  away mode): no runs, and a full cycle on the way home. Vacation switched
  on while you are at home stays on: the full cycle on the way home starts
  only once Roomstat has seen everyone away (or an arrival expected), and
  that is kept across a restart. While it is on, **Now** is refused with a
  message. **Off** (its
  operation mode): Roomstat sends Tado `auto` once (again at most twice, and
  only if the zone still shows heat 5 minutes after it), then leaves it
  alone: a timer you start yourself after that is not ended.
- **Fails safe.** Every switch-on is a Tado timer (75 minutes, 2 hours for a
  full cycle), every end is Tado's `auto`, and a manual off is never sent, so
  if Roomstat stops, Tado's timer ends the hot water. If the pipe sensors
  are silent for 20 minutes (or one reads unavailable for 5) it runs a
  45-minute timer at each time instead.
- **Problems are shown, from the clock.** A repair appears for sensors that
  stay silent, commands that keep failing (cleared once Tado is back and
  nothing is owed or waiting to be sent), a boiler that did not fire for a
  hot water run, a missing entity, a full cycle
  overdue, a **stalled** controller and **no reheat for 12 hours** (with a
  notification). Both of the last two are worked out from the wall clock, not
  from the last step that worked: a controller whose step keeps failing, or
  that has not completed a step for 10 minutes, is stalled (an error repair,
  the problem sensor on, the water heater's `warnings`), and clears itself
  when it steps again. The 10 minutes are counted on a clock that does not
  jump, so setting the system clock (by hand or from the network) is never
  taken for a stall. The watchdog waits up to 90 seconds for a command in
  flight and then acts without it.
- **The zone's state counts, not the call's answer.** A call to Tado either
  went through, could not be sent (the Tado entity missing or unavailable:
  the only real failure), or has no known outcome: Tado's own call waits for
  a full refresh from the cloud, so Roomstat gives it 60 seconds, and one
  that runs out or errors may still have landed. Roomstat asks Home
  Assistant to refresh the zone 30 seconds after every command and reads it:
  - a switch-on counts as soon as the zone shows heat (or, for a run Roomstat
    started on its own, the boiler lights within 5 minutes of it with no zone
    Roomstat knows of calling), whatever the call answered; the log says so
    ("no answer within 60 s; the zone shows heat, so it landed"), and no
    repair is raised. Heat that was already shown when the switch-on went out
    (the last run's, before its hand-back shows) counts only once the zone
    has been seen without heat and then with heat, or 5 minutes after the
    switch-on. No switch-on is ever sent while the zone shows heat; the one
    retry after 10 minutes without a flame goes out only if the zone no
    longer shows heat;
  - a run is judged from its first switch-on that went out, so its stop
    rules work even when that call had no answer;
  - a switch-on that has not shown after 5 minutes (the cloud's whole lag) is
    sent again, twice at most; then the run is **kept** and a warning and the
    commands repair say so. It ends by its own rules (no flame, the cap, a
    cut-out) or Tado's timer, never by an `auto` for that alone. On a run
    that starts at a room's burn (join, early, buffer) only the zone showing
    heat counts, because the flame is the room's: such a run that is never
    shown is not counted as a reheat and does not serve the next run time;
  - no run sends more than 5 switch-ons; beyond that a warning and the
    commands repair, and the run ends by its rules or its Tado timer;
  - a hand-back (`auto`) counts once the zone is seen without heat after it.
    It is sent again, twice at most, only if the zone shows heat for the
    whole 5 minutes after it; heat that comes after the zone was seen
    without heat is someone else's and is left alone (taken as manual after
    3 minutes if the overlay sensor says nothing, and handed back after 75).
- **A switch-on that cannot be sent** (the Tado entity missing or
  unavailable) is tried every minute for 5 minutes (a scheduled run then
  every 5 minutes, until the deadline below), with the commands repair; it
  starts as soon as the Tado entity is back, so Tado loading after Roomstat at
  boot costs nothing.
- **A Tado outage at a run time does not cost the run.** For a scheduled run
  (the three daily runs, started early or not, the timed run, the arrival run
  and the return from a vacation) a switch-on that Tado did not take, because
  the call errored and the zone was then reported without heat (or went
  unavailable), is owed: the log says "keeps failing: trying every 5 min
  until 12:30 (Tado did not take the switch-on)", Roomstat tries every minute for the first 5 minutes and
  then every 5 minutes, at most 77 switch-ons, until 90 minutes before the
  next run time (6 hours at most), and the reheat starts as soon as a try lands,
  with the commands repair until then. If the deadline passes with nothing
  taken, one warning says the run was given up, the repair stays and the
  12-hour check does the rest. The zone going unavailable after a call that
  errored is weaker proof (Tado's write can land and its read fail), so a
  flame within 5 minutes of that switch-on, with no zone calling, still
  counts as it landing: the run goes on to its cut-out, and nothing more is
  sent. A zone report with its overlay on is never taken as "not landed". A zone whose state stops being reported is
  never taken as "not landed": then the rules above hold (2 more tries, the
  run kept with a warning). A button or buffer run is not owed: press again.
- **A full cylinder is not a fault, right after the weekly full cycle.** The
  cylinder has its own thermostat (set at 60-65 °C here): after the full
  cycle (59-60 °C) it may not ask for heat, and the boiler then does not fire
  although the zone shows the switch-on. Such a run is handed back after the
  20 minutes without a flame, says "the cylinder did not ask for heat (full
  cycle 6 h 4 min ago): nothing to do", raises nothing, is not counted as a
  reheat and counts once as proof of hot water for the 12-hour check. Only a
  run right after a completed full cycle (of the last 9 hours) is read so,
  never two in a row. An ordinary run stops at about 53-55 °C, under that
  thermostat, so any other run with the zone on and no flame is reported at
  once as **the boiler did not fire**, with its own repair (check the
  boiler's display, the cylinder thermostat and the zone valve), which stays
  until a real reheat. A switch-on the zone never showed is the commands'
  problem, not this one.
- **Each command costs Tado API calls**: the write, a zone read and one or two
  full refreshes in the Tado integration, plus Roomstat's own refresh 30
  seconds later: about 30–35 calls with 7 zones before any trim.
- If the overlay sensor
  says nothing about when a Tado overlay ends, it is taken as manual after 3
  minutes (a repair follows after 5), so a heat that Roomstat did not start
  is still handed back.
- **Statistics are optional:** if they fail, the controller carries on, the
  error is logged once (again if it comes back after working in between) and
  a repair shows it.
- **What is saved, and when.** The mode, vacation, the controller's state
  (a run in progress, the weekly cycle, the last reheat) and the log are in
  one Home Assistant Store (`roomstat.hot_water_state`); the statistics and
  gas meter readings are in another (`roomstat.boiler_stats`). The state is
  saved before and after every command to Tado, when a run ends, when the
  mode or vacation changes, and when Home Assistant stops, so a restart or
  crash two minutes into a run, the Sunday full cycle or right after a
  command keeps it, with its switch-ons counted, a check that was waiting
  for the zone and its warnings; a command that was out when it stopped is
  settled by the zone's state. Home Assistant logs a save that cannot be
  written itself. Saved data that cannot be read starts that part fresh,
  with a line in the log; a file saved by a newer Roomstat (which Home
  Assistant refuses to read) is copied as it is to the same name with
  `.newer` (one copy, replaced by a later one), so it is not overwritten. **Deleting the entry deletes both
  Stores, with the statistics and the gas readings**; adding it again starts
  fresh. Disabling or reloading it does not.
- **There is no cylinder sensor.** The **Store estimate** is the temperature
  worked out at the last stop, less the standing loss; hot water used since
  is not seen. The **Last reheat** sensor also records the return and flow
  temperatures at each stop and whether a room shared the burn
  (`stop_return_c`, `stop_flow_c`, `stop_shared`), to compare with
  readings at the tap; the estimate does not use them.

**Buttons and services:** **Now** and **Full cycle now** start a run at once
(`roomstat.hot_water_run`, with `full_cycle: true` for the cycle); they are
refused while one is on, hot water is off or the house is on vacation.
**Stop** (`roomstat.hot_water_stop`, and a Stop control on the room card's
hot water line) ends the run Roomstat has on, of any kind, and hands hot
water back to Tado (`auto`; nothing is sent if no switch-on of it reached
Tado). The stopped run is not counted as a reheat, so the next scheduled run
happens at its own time; a run whose time came while it was on is not
started late; a weekly full cycle stays due and the next scheduled run is it
(a Now run or a top-up is not); and no run starts by itself (early, join,
top-up or arrival) for 30 minutes. So a stop can leave a long gap: stopping
a morning run (or a Now run at 07:00) means nothing reheats until 14:00, and
the 12-hour no-reheat alert may fire before then. The activity log names
the next scheduled run, and says "press Now if you need one" when it is
more than 6 hours away or the alert comes first. Stop is refused when no
run of Roomstat's is on, including hot water started in the Tado app (end
that in the app) and while hot water is off in the Tado app.

**Boiler statistics** (same entry; the **Roomstat boiler**, **Roomstat gas**
and **Roomstat hot water** devices):
- A cut-out is read from the pipes: the flow, after reaching the boiler's
  cut-out temperature, drops at once (0.8 °C or more within 30 s) while it
  is less than 8 °C above the return. A burning boiler that sags slowly near
  that temperature is not a cut-out.
- Starts, cut-outs, burner minutes and gas by load (room heating, hot water,
  both) and by condensing (the return under 54 °C), the condensing share, the
  longest and last burn, the delay from a call to the flame, the boiler's
  anti-cycling pauses and the share of hot water burned together with a
  room. The day's counters restart at midnight and keep long-term
  statistics. A burn over midnight is counted wholly on the day it ends, its
  cut-out too, so a day that has reset never grows. The **Activity** sensor is the log, as for a room.
- **Gas.** Gas power is worked out from the flow and return gap (0.78 kW per
  °C, within the boiler's 6.3–25.6 kW). On three spans of 5 Dec 2026 it gave
  3.85, 8.1–8.4 and 1.7–1.8 kWh against 3.9, 8.1 and 1.95 on the meter. Type
  the meter (m³) into the helper you picked, or use
  `roomstat.add_gas_meter_reading`: two readings at least 6 hours apart, with
  at least 5 kWh of boiler gas between them, scale the displayed figures
  (0.7–1.4, the median of the last 10). A span includes cooking and
  everything else on the meter, so do not read it while the gas hob is on.
  Control never uses the scale.
- **A verdict on every room heat-up and buffer attempt**, with and without
  hot water. From the moment hot water came on, the cut-outs are set against
  what the room alone would have done in the same call time: the living
  room's heat-up of 5 Dec 2026 (a first burn of 29 minutes, then a cut-out
  every 6 minutes), or the room's own once it has three heat-ups alone that
  cycled. `Overlay helped: 1 cut-out vs 8.8 expected` needs at least one
  whole cut-out fewer; `No better` or `Worse` otherwise. The condensing share
  is shown, not judged. An event whose call is too short to expect even one
  cut-out reads `Too short to judge` and is left out of the tally. A buffer
  attempt belongs to the room that called longest while it ran, and one
  inside a heat-up of that room is counted once. A running tally counts the
  cut-outs and starts avoided and estimates the kWh.
- **Recorder load.** The day's counters change only when a burn has ended
  (not on every pipe report), and the water heater's fast-moving attributes
  are held for 5 minutes, because Home Assistant records a row for any
  attribute change.
- **Gas saving today** compares with three 75-minute Tado windows a day. It
  is an estimate, not a measurement: 0.83 kWh for each scheduled run (2.5
  kWh a day), with its range (`kwh_low`, `kwh_high`: 1 to 4 kWh a day) in
  the attributes. The weekly full cycle claims nothing, whatever run it
  started as, and the saving is never negative.

## Schedule

**Configure → Schedule → Schedule helper:** an `input_select` that your
scheduler sets to `comfort`, `night`, `away` or `frost_protection`.

- The room switches to whatever the helper says.
- A manual change (preset, temperature or Boost) wins until the next schedule
  change, or until the **Override duration** has passed. 0 means until the
  next schedule change. A Boost wins until it ends, whatever the Override
  duration, or until the next schedule change if that comes first, then the
  room follows the schedule. The activity log says when the schedule ended a
  Boost early, and how much was left.
- **Resume schedule** (a button, and a preset) ends a manual change straight
  away.

## Summer mode

**Configure → Summer mode switch:** an `input_boolean`. Use the same one for
every room.

- **On:** every valve is held off. Changes from Home Assistant are refused,
  and a turn of the dial on the radiator is put back.
- **Off:** every room goes back to its schedule, or to Comfort.

## Fail safe

Every command Roomstat sends stays on the valve until the next one. If Home
Assistant, the network or the Tado cloud stop while a room heats at full
power, the valve stays open. With Tado cloud thermostats, full power can
expire on its own:

1. In the Tado app, set the schedule of every zone Roomstat controls to
   **Off**, all day. When full power expires, or you end Roomstat's
   setting in the app, the zone goes back to this schedule, and Roomstat
   takes it back (heat at its setpoint, or off) once it notices.
2. Then, per room, set **Configure → TRV Communication → Full-power time
   limit** to 3600 s. Full power then goes to Tado as a one-hour timer,
   renewed every half hour while it's still needed (one extra command per
   half hour of heating). Everything else, off included, stays until the
   next command. 0, the default, leaves full power on until the next command.

If no regulation cycle completes for 10 minutes (Home Assistant busy, no
reading from the valve, an error), Roomstat logs a warning, sets the
thermostat's `regulation_stalled` attribute, and switches a valve left at
full power off.

Roomstat never sends 5 °C to shut a valve, because "5 °C" isn't 5 °C in the
room if you set negative temperature offsets on the valves in the Tado app
(they read low by that much): a valve at 5 °C opens when the room falls to
about 10–15 °C. That still applies to a 5 °C Tado schedule, and possibly to
a valve's own frost protection while it is off (untested).

**Out of band.** Each room has an **Out of band** sensor (named after the
room's device: look under **Settings → Devices**). It turns on when the room
stays 0.5 °C too warm for 30 minutes, or 0.5 °C too cold for 2 hours, while
heating is on, with no summer mode, no window open and a working room sensor:

- A room still cooling down after its target was lowered (Night) isn't too
  warm. One that warms up again by 0.5 °C from its lowest point is — if the
  radiator did it: the valve reported heating while the room was too warm,
  or it heated long enough in the half hour before to explain the rise
  (7.5 minutes at full output for 0.5 °C, so a short top-up can't; with a
  heating power sensor set, 15 minutes at 50 % count as 7.5), or the
  valve's own reading stands 2 °C further above the room than when the
  radiator was cold. That last comparison leaves out the time a window is
  open and the room's re-warm after it: the draught chills the valve, under
  the window, far more than the room. A room warmed by the sun, people or an
  appliance is **warm**, not an alarm: the sensor stays off and `reason`
  says `warm`.
- The 2 hours start again with each rise of the target, so a heat-up doesn't
  count.
- Attributes: `reason` (`hot`, `cold`, or `warm` while off), `deviation_c`
  (room minus target), `since` (when it went out of band, set while on or
  warm), `radiator_heated`, and the evidence for it: `heated_during`,
  `heated_before_min` (minutes at full output when
  `heated_before_full_open` is true) and `radiator_rise_c`. They are the
  verdict: as they stood when the sensor last turned hot, cold or warm, kept
  until it changes again, and empty otherwise: within the band, or before
  the 30 minutes or 2 hours are up. So the recorder stores a row per
  verdict, not one a minute. The **Room error** sensor has the live
  difference (target minus room). The room's activity log says the same in
  words.
- Change the limits under **Configure → Out-of-band alarm**.

A notification for it (put your own entity ids in):

```yaml
alias: Room out of band
triggers:
  - trigger: state
    entity_id:
      - binary_sensor.living_room_thermostat_out_of_band
      - binary_sensor.study_thermostat_out_of_band
    to: "on"
actions:
  - action: notify.notify
    data:
      title: "{{ state_attr(trigger.entity_id, 'friendly_name') }}"
      message: >-
        Too {{ state_attr(trigger.entity_id, 'reason') }}:
        {{ state_attr(trigger.entity_id, 'deviation_c') }} °C off the target
        since {{ as_timestamp(state_attr(trigger.entity_id, 'since'))
        | timestamp_custom('%H:%M') }}.
```

## Dashboard card

Add a card, choose **Roomstat room** and pick the thermostat. Or use YAML:

```yaml
type: custom:roomstat-card
entity: climate.living_room_thermostat
```

| Option | What it does |
|---|---|
| `entity` | The Roomstat thermostat (required). |
| `name` | The title. Defaults to the area name. |
| `icon` | The room icon. Defaults to the area icon. |
| `heating_entity` | The valve's heating % sensor, if it isn't found automatically. |
| `hot_water_entity` | The Roomstat hot water entity (`water_heater.roomstat_hot_water`). Adds a line under the status: `Hot water · Next 14:00`, `Heating · 12 min`, `Off` and so on, with `· problem` when hot water reports one. The minutes are counted from when the first burn began, and the weekly full cycle is named from the moment its run starts (`Full cycle · switching on`, `Full cycle · 9 min`). While a run of Roomstat's is on, a **Stop** button at the end of the line stops it (`roomstat.hot_water_stop`; no confirmation, and not shown for hot water started in the Tado app); on a card too narrow for both it sits on its own line under the text, so the text is never shortened for it, and `· problem` is never the part cut off. |

It shows the room and target temperature, the heating %, and what the room is
doing. Buttons: Off, Night, Day, Boost and Schedule. During a Boost it shows
the minutes the Boost has left (`Override · Boost · 13 min`). Boost asks first
and says what the room goes back to after it, or that a running Boost starts
again at full length. With a schedule it says the next schedule change ends
the Boost too: Roomstat can't know when that comes, so the minutes shown are
the Boost's own, and the line shows the schedule as soon as it takes over.

## License

MIT. The original work is © kinimodb, and the Roomstat changes are
© igiannakas. See [LICENSE](LICENSE).
