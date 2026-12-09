"""The card's status line, run in Node (skipped when Node is not installed).

``roomState`` in ``www/roomstat-card.js`` turns the climate attributes into
what the card shows, ``boostConfirmText`` into the Boost button's
confirmation text, and ``hotWaterStatus`` (through ``roomState``) the
optional hot water row (card 1.6.0) from the Roomstat water heater.  Only the pure part of the file (constants, helpers and
``roomState``) is evaluated; nothing touches the DOM.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_CARD = Path(__file__).parent.parent / "custom_components" / "roomstat" / "www" / "roomstat-card.js"
_NODE = shutil.which("node")

_RUNNER = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const start = src.indexOf("const CARD_VERSION");
const end = src.indexOf("\n}\n", src.indexOf("function roomState")) + 3;
const { roomState, boostConfirmText } = new Function(
  src.slice(start, end) + "\nreturn { roomState, boostConfirmText };")();
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const now = Date.now();
const out = cases.map((c) => {
  const a = { current_temperature: 17.4, temperature: 20, hvac_action: "idle", ...c.attrs };
  for (const key of ["presence_override_until", "schedule_override_until",
                     "window_heat_earliest", "window_heat_latest", "boost_until",
                     "presence_home_at", "run_first_burn_started_at"]) {
    if (typeof a[key] === "number") a[key] = new Date(now + a[key] * 1000).toISOString();
  }
  for (const st of Object.values(c.states || {})) {
    const at = (st && st.attributes) || {};
    if (typeof at.run_first_burn_started_at === "number") {
      at.run_first_burn_started_at = new Date(now + at.run_first_burn_started_at * 1000).toISOString();
    }
  }
  const hass = { states: { "climate.x": { state: c.state || "heat", attributes: a },
                           ...(c.states || {}) },
                 ...(c.hass || {}) };
  const s = roomState(hass, { entity: "climate.x", ...(c.config || {}) }, {});
  return { status: s.status, badge: s.badge, scheduleActive: s.scheduleActive,
           hotWater: s.hotWater,
           confirm: boostConfirmText({ ...s, boostTarget: c.boostTarget ?? null }) };
});
process.stdout.write(JSON.stringify(out));
"""

# Times are seconds from now (converted to ISO in Node, so they match its clock).
_CASES = [
    ({"preset_mode": "away", "presence_away_active": True, "schedule_preset": "comfort"},
     "Away · nobody home", None, False),
    ({"preset_mode": "comfort", "presence_override_active": True,
      "presence_override_until": 240 * 60 - 1, "schedule_preset": "comfort"},
     "Nobody home · Day · 4 h", "mdi:hand-back-right", False),
    ({"preset_mode": "none", "temperature": 21.5, "presence_override_active": True,
      "presence_override_until": 90 * 60 - 1},
     "Nobody home · 21.5° · 1 h 30 min", "mdi:hand-back-right", False),
    ({"preset_mode": "eco", "presence_override_active": True,
      "presence_override_until": 59 * 60 - 1},
     "Nobody home · Night · 59 min", "mdi:hand-back-right", False),
    ({"preset_mode": "boost", "presence_override_active": True,
      "presence_override_until": None},
     "Nobody home · Boost · until home", "mdi:hand-back-right", False),
    # An Off picked by hand while out, or on when everyone left (2.12.0).
    ({"preset_mode": "frost_protection", "presence_override_active": True,
      "presence_override_until": None, "schedule_preset": "comfort",
      "schedule_override_active": True},
     "Nobody home · Off · until home", "mdi:hand-back-right", False),
    # Just past its end: the integration is about to take it back.
    ({"preset_mode": "comfort", "presence_override_active": True,
      "presence_override_until": -30},
     "Nobody home · Day", "mdi:hand-back-right", False),
    # Nobody home wins over a schedule override running alongside.
    ({"preset_mode": "eco", "presence_override_active": True,
      "presence_override_until": 120 * 60 - 1, "schedule_preset": "comfort",
      "schedule_override_active": True, "schedule_override_until": 3600},
     "Nobody home · Night · 2 h", "mdi:hand-back-right", False),
    ({"preset_mode": "eco", "schedule_preset": "comfort", "schedule_override_active": True,
      "schedule_override_until": 45 * 60 - 1},
     "Override · Night · 45 min", "mdi:hand-back-right", False),
    ({"preset_mode": "comfort", "schedule_preset": "comfort"},
     "Schedule · Day", None, True),
    ({"preset_mode": "comfort", "presence_override_active": True, "window_open_active": True},
     "Window open", "mdi:window-open-variant", False),
    # Preheat on the way home, mode on (2.18.0): what it heats the room to.
    ({"preset_mode": "away", "presence_away_active": True, "schedule_preset": "comfort",
      "temperature": 20.0, "preheat_mode": "on", "preheat_state": "due",
      "preheat_heating_to_c": 20.0, "preheat_arrival_at": "2026-11-01T18:42:10+00:00"},
     "Nobody home · Preheating to 20 °C · ETA 18:42", None, False),
    ({"preset_mode": "away", "presence_away_active": True, "temperature": 20.5,
      "preheat_mode": "on", "preheat_state": "close", "preheat_heating_to_c": 20.5},
     "Nobody home · Someone close · 20.5 °C", None, False),
    ({"preset_mode": "away", "presence_away_active": True, "temperature": 19.3,
      "preheat_mode": "on", "preheat_state": "nearby", "preheat_heating_to_c": 19.3},
     "Nobody home · Someone nearby · 19.3 °C", None, False),
    # Due with no arrival known (it is being lost): no ETA.
    ({"preset_mode": "away", "presence_away_active": True,
      "preheat_mode": "on", "preheat_state": "due", "preheat_heating_to_c": 20.0,
      "preheat_arrival_at": None},
     "Nobody home · Preheating to 20 °C", None, False),
    # Waiting, or shadow (the attribute is only set while it heats): Away.
    ({"preset_mode": "away", "presence_away_active": True, "preheat_mode": "on",
      "preheat_state": "waiting", "preheat_heating_to_c": None},
     "Away · nobody home", None, False),
    ({"preset_mode": "away", "presence_away_active": True, "preheat_mode": "shadow",
      "preheat_state": "due", "preheat_target_c": 20.0, "preheat_heating_to_c": None},
     "Away · nobody home", None, False),
    # Shut, its close delay running (2.18.1): until heating can first come
    # back, the range; then the most it can still take while the room
    # re-warms by itself; a wait that can't be extended, just the minutes.
    ({"preset_mode": "frost_protection", "window_open_active": True,
      "window_close_delay_active": True, "window_heat_earliest": 6 * 60 - 1,
      "window_heat_latest": 28 * 60 - 1},
     "Window · 6–28 min", "mdi:window-closed-variant", False),
    ({"preset_mode": "frost_protection", "window_open_active": True,
      "window_close_delay_active": True, "window_heat_earliest": -60,
      "window_heat_latest": 18 * 60 - 1, "window_rewarm_c_per_h": 2.4},
     "Window · up to 18 min", "mdi:window-closed-variant", False),
    ({"preset_mode": "frost_protection", "window_open_active": True,
      "window_close_delay_active": True, "window_heat_earliest": 3 * 60 - 1,
      "window_heat_latest": 3 * 60 - 1},
     "Window · 3 min", "mdi:window-closed-variant", False),
    # Its times past and the wait still on (2.23.1, card 1.5.4): it ends at
    # the next regulation cycle.
    ({"preset_mode": "frost_protection", "window_open_active": True,
      "window_close_delay_active": True, "window_heat_earliest": -120,
      "window_heat_latest": -30},
     "Window · <1 min", "mdi:window-closed-variant", False),
    ({"preset_mode": "frost_protection", "window_open_active": True,
      "window_close_delay_active": True},
     "Window", "mdi:window-closed-variant", False),
    # Open, overridden by hand (2.22.0): the mode it heats on, with the
    # open window as the badge (over the hand of the schedule's override).
    ({"preset_mode": "comfort", "window_overridden": True, "schedule_preset": "eco",
      "schedule_override_active": True, "schedule_override_until": 60 * 60 - 1},
     "Override · Day · 60 min", "mdi:window-open-variant", False),
    ({"preset_mode": "comfort", "window_overridden": True, "schedule_preset": "comfort"},
     "Schedule · Day", "mdi:window-open-variant", True),
    # A running Boost shows its own time left (2.27.4, card 1.5.5).  The
    # owner's case, 20 Nov 2026: Boost 15 min, the override 30 min; the card
    # read "Override · Boost · 27 min" from the override.  The override now
    # ends with the Boost, and the card reads the Boost's end even from an
    # integration whose override still runs longer.
    ({"preset_mode": "boost", "temperature": 22.0, "schedule_preset": "comfort",
      "schedule_override_active": True, "schedule_override_until": 27 * 60 - 1,
      "boost_until": 13 * 60 - 1},
     "Override · Boost · 13 min", "mdi:hand-back-right", False),
    ({"preset_mode": "boost", "schedule_preset": "comfort",
      "schedule_override_active": True, "schedule_override_until": 90 * 60 - 1,
      "boost_until": 90 * 60 - 1},
     "Override · Boost · 1 h 30 min", "mdi:hand-back-right", False),
    # Its end just passed: the integration is ending it.
    ({"preset_mode": "boost", "schedule_preset": "comfort",
      "schedule_override_active": True, "schedule_override_until": -20,
      "boost_until": -20},
     "Override · Boost · <1 min", "mdi:hand-back-right", False),
    # No schedule: no override, the Boost's own time (none shown before).
    ({"preset_mode": "boost", "boost_until": 8 * 60 - 1},
     "Boost · 8 min", None, False),
    # Resumed after a reload: the end saved with it, the rest of the time.
    ({"preset_mode": "boost", "schedule_preset": "eco", "schedule_override_active": True,
      "schedule_override_until": 10 * 60 - 1, "boost_until": 10 * 60 - 1},
     "Override · Boost · 10 min", "mdi:hand-back-right", False),
    # Nobody home: the Boost's time, not the hold's 4 h (the Boost ends
    # first, then the hold carries on with what it ends on) ...
    ({"preset_mode": "boost", "presence_override_active": True,
      "presence_override_until": 240 * 60 - 1, "schedule_preset": "comfort",
      "schedule_override_active": True, "schedule_override_until": 15 * 60 - 1,
      "boost_until": 15 * 60 - 1},
     "Nobody home · Boost · 15 min", "mdi:hand-back-right", False),
    ({"preset_mode": "boost", "presence_override_active": True,
      "presence_override_until": None, "boost_until": 12 * 60 - 1},
     "Nobody home · Boost · 12 min", "mdi:hand-back-right", False),
    # ... unless the hold's limit comes first: back to away ends the Boost.
    ({"preset_mode": "boost", "presence_override_active": True,
      "presence_override_until": 5 * 60 - 1, "boost_until": 60 * 60 - 1},
     "Nobody home · Boost · 5 min", "mdi:hand-back-right", False),
    # The schedule moved on mid-Boost (2.27.5): the thermostat's next state
    # is the schedule's preset, its override and boost_until cleared, so the
    # line reads the schedule at once, with no time left shown.
    ({"preset_mode": "eco", "temperature": 18.0, "schedule_preset": "eco",
      "schedule_override_active": False, "schedule_override_until": None,
      "boost_until": None, "boost_returns_to": "schedule"},
     "Schedule · Night", None, True),
    # Someone counted home, the home delay running (2.27.6, card 1.5.7).
    # The owner's case, 23 Nov 2026: preheat had the room at the restore
    # target ("Someone close"), and every card read "Nobody home · Someon…"
    # for the 30 s.  Now what it goes back to, and when.
    ({"preset_mode": "away", "presence_away_active": True, "schedule_preset": "comfort",
      "temperature": 20.5, "preheat_mode": "on", "preheat_state": "close",
      "preheat_heating_to_c": 20.5, "presence_arriving": True, "presence_home_at": 29,
      "presence_returns_to": "comfort", "presence_returns_to_c": 20.5},
     "Home · Day in <1 min", None, False),
    ({"preset_mode": "away", "presence_away_active": True, "presence_arriving": True,
      "presence_home_at": 2 * 60 - 1, "presence_returns_to": "eco",
      "presence_returns_to_c": 18.5},
     "Home · Night in 2 min", None, False),
    ({"preset_mode": "away", "presence_away_active": True, "presence_arriving": True,
      "presence_home_at": 10, "presence_returns_to": "none", "presence_returns_to_c": 21.5},
     "Home · 21.5° in <1 min", None, False),
    # Its time just passed: the restore is running.
    ({"preset_mode": "away", "presence_away_active": True, "presence_arriving": True,
      "presence_home_at": -2, "presence_returns_to": "comfort"},
     "Home · Day in <1 min", None, False),
    # A change by hand while nobody was home simply stays: that mode, now.
    ({"preset_mode": "eco", "presence_override_active": True,
      "presence_override_until": 200 * 60, "presence_arriving": True,
      "presence_home_at": 29, "presence_returns_to": None},
     "Home · Night", "mdi:hand-back-right", False),
    ({"preset_mode": "boost", "presence_override_active": True,
      "presence_override_until": None, "boost_until": 12 * 60 - 1,
      "presence_arriving": True, "presence_home_at": 29},
     "Home · Boost · 12 min", "mdi:hand-back-right", False),
    # An Off picked by hand while nobody was home ends: the schedule's Day.
    ({"preset_mode": "frost_protection", "presence_override_active": True,
      "presence_override_until": None, "schedule_preset": "comfort",
      "schedule_override_active": True, "presence_arriving": True,
      "presence_home_at": 29, "presence_returns_to": "comfort",
      "presence_returns_to_c": 20.5},
     "Home · Day in <1 min", "mdi:hand-back-right", False),
    # A window still holds the room: its status wins.
    ({"preset_mode": "frost_protection", "presence_away_active": True,
      "window_open_active": True, "presence_arriving": True, "presence_home_at": 29},
     "Window open", "mdi:window-open-variant", False),
    # Off and summer win as ever.
    ({"preset_mode": "away", "presence_away_active": True, "presence_arriving": True,
      "presence_home_at": 29, "presence_returns_to": "comfort"},
     "Off", None, False, "off"),
]

# The clock in the user's language, 24-hour choice and the server's time zone.
_HASS = {"locale": {"language": "en-GB", "time_format": "24", "time_zone": "server"},
         "config": {"time_zone": "Europe/London"}}


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
def test_status_lines(tmp_path):
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    payload = json.dumps([
        {"attrs": attrs, "hass": _HASS, "state": rest[3] if len(rest) > 3 else "heat"}
        for attrs, *rest in _CASES
    ])
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)], input=payload, capture_output=True,
        text=True, timeout=30, check=True,
    )
    results = json.loads(proc.stdout)
    for (_attrs, status, badge, schedule_active, *_state), got in zip(
        _CASES, results, strict=True
    ):
        got.pop("confirm")
        # No hot water entity set on the card: no row.
        assert got.pop("hotWater") is None
        assert got == {"status": status, "badge": badge, "scheduleActive": schedule_active}


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
@pytest.mark.parametrize(("hass", "expected"), [
    # Summer time in London: the server's zone, 24 h.
    ({"locale": {"language": "en-GB", "time_format": "24", "time_zone": "server"},
      "config": {"time_zone": "Europe/London"}}, "18:42"),
    ({"locale": {"language": "en-GB", "time_format": "24", "time_zone": "server"},
      "config": {"time_zone": "Europe/Athens"}}, "20:42"),
    ({"locale": {"language": "en-US", "time_format": "12", "time_zone": "server"},
      "config": {"time_zone": "Europe/London"}}, "6:42 PM"),
    # The language's own choice, and an unknown language tag (the browser's).
    ({"locale": {"language": "en-US", "time_format": "language", "time_zone": "server"},
      "config": {"time_zone": "Europe/London"}}, "6:42 PM"),
    ({"locale": {"language": "not a tag!", "time_format": "24", "time_zone": "server"},
      "config": {"time_zone": "Europe/London"}}, "18:42"),
])
def test_the_eta_reads_as_the_user_asked(tmp_path, hass, expected):
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    attrs = {"preset_mode": "away", "presence_away_active": True, "preheat_mode": "on",
             "preheat_state": "due", "preheat_heating_to_c": 20.0,
             "preheat_arrival_at": "2026-07-01T17:42:00+00:00"}
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)],
        input=json.dumps([{"attrs": attrs, "hass": hass}]),
        capture_output=True, text=True, timeout=30, check=True,
    )
    (got,) = json.loads(proc.stdout)
    assert got["status"] == f"Nobody home · Preheating to 20 °C · ETA {expected}"


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
@pytest.mark.parametrize(("browser", "language", "expected"), [
    # "Use system settings": the browser's 12/24-hour choice, not the
    # language's (Node takes its default locale from LC_ALL).
    ("en_US.UTF-8", "en-GB", "6:42 pm"),
    ("en_GB.UTF-8", "en-US", "18:42"),
])
def test_the_system_choice_is_the_browsers(tmp_path, browser, language, expected):
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    attrs = {"preset_mode": "away", "presence_away_active": True, "preheat_mode": "on",
             "preheat_state": "due", "preheat_heating_to_c": 20.0,
             "preheat_arrival_at": "2026-07-01T17:42:00+00:00"}
    hass = {"locale": {"language": language, "time_format": "system", "time_zone": "server"},
            "config": {"time_zone": "Europe/London"}}
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)],
        input=json.dumps([{"attrs": attrs, "hass": hass}]),
        capture_output=True, text=True, timeout=30, check=True,
        env={**os.environ, "LC_ALL": browser, "LANG": browser},
    )
    (got,) = json.loads(proc.stdout)
    assert got["status"] == f"Nobody home · Preheating to 20 °C · ETA {expected}"


# The Boost button's confirmation text (2.27.4, card 1.5.5): what the Boost
# ends on is the integration's ``boost_returns_to``; one already running is
# restarted at full length.
_CONFIRM_CASES = [
    # The owner's case: a schedule, so back to it; and the schedule's next
    # change ends it too, at a time the integration does not know (card
    # 1.5.6; 20 Nov 2026, second bedroom: a 30-min Boost ended 10 min early).
    ({"current_temperature": 21.3, "preset_mode": "comfort", "schedule_preset": "comfort",
      "boost_duration_min": 15, "boost_returns_to": "schedule"},
     "Currently 21.3 °C. Heats to 22 °C for 15 minutes, or until the schedule next "
     "changes, then goes back to its schedule."),
    # Pressed again while one runs: it says so, and what is left.
    ({"current_temperature": 21.3, "preset_mode": "boost", "schedule_preset": "comfort",
      "schedule_override_active": True, "boost_duration_min": 15,
      "boost_until": 9 * 60 - 1, "boost_returns_to": "schedule"},
     "Currently 21.3 °C. Boost is running, 9 min left. Restarts it for 15 minutes, "
     "or until the schedule next changes, then goes back to its schedule."),
    # No schedule: the preset it was on (until 2.27.3 always "then switches
    # to Day.", while the Boost went back to the preset before it).
    ({"current_temperature": 18.0, "preset_mode": "eco", "boost_duration_min": 15,
      "boost_returns_to": "eco"},
     "Currently 18.0 °C. Heats to 22 °C for 15 minutes, then goes back to Night."),
    ({"current_temperature": 18.0, "preset_mode": "none", "temperature": 19.5,
      "boost_duration_min": 15, "boost_returns_to": "none", "boost_returns_to_c": 19.5},
     "Currently 18.0 °C. Heats to 22 °C for 15 minutes, then goes back to 19.5 °C."),
    ({"current_temperature": 18.0, "preset_mode": "boost", "boost_duration_min": 15,
      "boost_until": -10, "boost_returns_to": "frost_protection"},
     "Currently 18.0 °C. Boost is running, <1 min left. Restarts it for 15 minutes, "
     "then goes back to Off."),
    # Nobody home, no schedule: away mode first takes the room back to what
    # it saved, which the integration does not guess.
    ({"current_temperature": 16.0, "preset_mode": "away", "presence_away_active": True,
      "boost_duration_min": 15, "boost_returns_to": None},
     "Currently 16.0 °C. Heats to 22 °C for 15 minutes, then goes back to what it was on before."),
]


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
def test_boost_confirmation_text(tmp_path):
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    payload = json.dumps(
        [{"attrs": attrs, "hass": _HASS, "boostTarget": 22} for attrs, _ in _CONFIRM_CASES]
    )
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)], input=payload, capture_output=True,
        text=True, timeout=30, check=True,
    )
    results = json.loads(proc.stdout)
    for (_attrs, text), got in zip(_CONFIRM_CASES, results, strict=True):
        assert got["confirm"] == text


# The hot water row (2.28.0, card 1.6.0): the card's optional
# ``hot_water_entity`` is the Roomstat water heater; the row says what hot
# water is doing, from the controller's own phase.  Times are ISO strings in
# the server's time zone (London, summer: 13:00 UTC is 14:00).
_HW = "water_heater.roomstat_hot_water"
_HW_CASES = [
    # Waiting for the next run: its time, as the user's clock writes it.
    ({"state": "auto", "attributes": {"phase": "idle", "next_run_at": "2026-07-01T13:00:00+00:00",
                                      "warnings": []}},
     "Hot water · Next 14:00"),
    ({"state": "auto", "attributes": {"phase": "idle", "next_run_at": None, "warnings": []}},
     "Hot water · Idle"),
    ({"state": "auto", "attributes": {"phase": "calling", "warnings": []}},
     "Hot water · Switching on"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_first_burn_min": 12.4,
                                      "warnings": []}},
     "Hot water · Heating · 12 min"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_first_burn_min": 75,
                                      "warnings": []}},
     "Hot water · Heating · 1 h 15 min"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_first_burn_min": None,
                                      "warnings": []}},
     "Hot water · Heating"),
    # The minutes come from when the first burn began (seconds from now, so a
    # whole figure is the clock's, not a held attribute's) ...
    ({"state": "auto", "attributes": {"phase": "heating", "run_first_burn_started_at": -(12 * 60 + 20),
                                      "run_first_burn_min": 3.0, "warnings": []}},
     "Hot water · Heating · 12 min"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_first_burn_started_at": -(75 * 60 + 5),
                                      "run_first_burn_min": 3.0, "warnings": []}},
     "Hot water · Heating · 1 h 15 min"),
    # ... and the held figure only when there is no start time.
    ({"state": "auto", "attributes": {"phase": "heating", "run_first_burn_started_at": None,
                                      "run_first_burn_min": 7.4, "warnings": []}},
     "Hot water · Heating · 7 min"),
    # The weekly full cycle is named from the moment its run starts.
    ({"state": "auto", "attributes": {"phase": "calling", "run_full_cycle": True,
                                      "warnings": []}},
     "Hot water · Full cycle · switching on"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_full_cycle": True,
                                      "run_first_burn_started_at": -(9 * 60 + 10),
                                      "warnings": []}},
     "Hot water · Full cycle · 9 min"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_full_cycle": True,
                                      "warnings": []}},
     "Hot water · Full cycle"),
    ({"state": "auto", "attributes": {"phase": "heating", "run_full_cycle": False,
                                      "run_first_burn_started_at": -(9 * 60 + 10),
                                      "warnings": []}},
     "Hot water · Heating · 9 min"),
    ({"state": "auto", "attributes": {"phase": "buffer_trial", "warnings": []}},
     "Hot water · Trying a top-up"),
    ({"state": "auto", "attributes": {"phase": "full_cycle", "warnings": []}},
     "Hot water · Full cycle"),
    ({"state": "auto", "attributes": {"phase": "timed", "warnings": ["sensors_stale"]}},
     "Hot water · Timed runs · problem"),
    ({"state": "auto", "attributes": {"phase": "vacation", "warnings": []}},
     "Hot water · Vacation"),
    # The owner holds hot water off in the Tado app (fifth review MINOR 4): no
    # problem, it is the owner's doing.
    ({"state": "auto", "attributes": {"phase": "tado_off", "warnings": []}},
     "Hot water · Off in the Tado app"),
    # Switched off: Tado has the hot water.
    ({"state": "off", "attributes": {"phase": "off", "warnings": []}}, "Hot water · Off"),
    # A problem is named whatever the phase; a weekly cycle overdue is not one.
    ({"state": "auto", "attributes": {"phase": "idle", "next_run_at": "2026-07-01T20:00:00+00:00",
                                      "warnings": ["no_reheat"]}},
     "Hot water · Next 21:00 · problem"),
    ({"state": "auto", "attributes": {"phase": "idle", "next_run_at": "2026-07-01T20:00:00+00:00",
                                      "warnings": ["full_cycle_overdue"]}},
     "Hot water · Next 21:00"),
    # Not there, or not reporting.
    ({"state": "unavailable", "attributes": {}}, "Hot water · unavailable"),
    (None, "Hot water · unavailable"),
]


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
def test_the_hot_water_row(tmp_path):
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    payload = json.dumps([
        {"attrs": {"preset_mode": "comfort", "schedule_preset": "comfort"}, "hass": _HASS,
         "config": {"hot_water_entity": _HW}, "states": {} if heater is None else {_HW: heater}}
        for heater, _ in _HW_CASES
    ])
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)], input=payload, capture_output=True,
        text=True, timeout=30, check=True,
    )
    results = json.loads(proc.stdout)
    for (_heater, text), got in zip(_HW_CASES, results, strict=True):
        assert got["hotWater"] == text
        # The room's own status line is not touched by it.
        assert got["status"] == "Schedule · Day"


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
def test_a_card_without_the_option_has_no_row(tmp_path):
    """The water heater being in hass changes nothing for a card that was not
    set up for it (every card made before 1.6.0)."""
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    heater = {"state": "auto", "attributes": {"phase": "heating", "run_first_burn_min": 5,
                                              "warnings": []}}
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)],
        input=json.dumps([{"attrs": {"preset_mode": "comfort"}, "hass": _HASS,
                           "states": {_HW: heater}}]),
        capture_output=True, text=True, timeout=30, check=True,
    )
    (got,) = json.loads(proc.stdout)
    assert got["hotWater"] is None


def test_the_card_offers_and_draws_the_hot_water_row():
    """The editor picks a Roomstat water heater, the card has a line for it
    that stays hidden without one (the row with the Stop control since 1.7.0),
    and the version says what changed."""
    js = _CARD.read_text(encoding="utf-8")
    assert 'const CARD_VERSION = "1.7.0";' in js
    assert 'name: "hot_water_entity", selector: { entity: { domain: "water_heater", integration: "roomstat" } }' in js
    assert '<div class="hwrow" hidden>' in js
    assert ('<div class="line hotwater"><span class="hwtext"></span>'
            '<span class="hwproblem" hidden> · problem</span></div>') in js
    assert "e.hwRow.hidden = s.hotWater === null;" in js


# The hot water row's Stop control (2.28.7, card 1.7.0): shown only while the
# water heater says a run of Roomstat's is on that Stop would end
# (``run_can_stop``), and it calls ``roomstat.hot_water_stop``.
_STOP_CASES = [
    # A run of ours on, whatever its phase: Stop.
    ({"state": "auto", "attributes": {"phase": "heating", "run_can_stop": True, "warnings": []}},
     True),
    ({"state": "auto", "attributes": {"phase": "calling", "run_can_stop": True, "warnings": []}},
     True),
    ({"state": "auto", "attributes": {"phase": "buffer_trial", "run_can_stop": True,
                                      "warnings": []}}, True),
    ({"state": "auto", "attributes": {"phase": "full_cycle", "run_full_cycle": True,
                                      "run_can_stop": True, "warnings": []}}, True),
    # Heat someone else started, a hand-back on its way, the app's off: no Stop.
    ({"state": "auto", "attributes": {"phase": "heating", "run_can_stop": False,
                                      "warnings": []}}, False),
    ({"state": "auto", "attributes": {"phase": "tado_off", "run_can_stop": False,
                                      "warnings": []}}, False),
    ({"state": "auto", "attributes": {"phase": "idle", "run_can_stop": False, "warnings": []}},
     False),
    # An integration from before 2.28.7 (no attribute): never shown.
    ({"state": "auto", "attributes": {"phase": "heating", "warnings": []}}, False),
    # Only a real true counts.
    ({"state": "auto", "attributes": {"phase": "heating", "run_can_stop": "true",
                                      "warnings": []}}, False),
    # Switched off or not reporting: no Stop, whatever a stale attribute says.
    ({"state": "off", "attributes": {"phase": "off", "run_can_stop": True, "warnings": []}},
     False),
    ({"state": "unavailable", "attributes": {"run_can_stop": True}}, False),
    (None, False),
]

_STOP_RUNNER = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const start = src.indexOf("const CARD_VERSION");
const end = src.indexOf("\n}\n", src.indexOf("function roomState")) + 3;
const { roomState, stopHotWater } = new Function(
  src.slice(start, end) + "\nreturn { roomState, stopHotWater };")();
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const out = cases.map((c) => {
  const hass = { states: { "climate.x": { state: "heat", attributes: { preset_mode: "comfort",
                                                                       temperature: 20 } },
                           ...(c.states || {}) } };
  const s = roomState(hass, { entity: "climate.x", ...(c.config || {}) }, {});
  return { stop: s.hotWaterStop, hotWater: s.hotWater };
});
const calls = [];
const hass = { callService: (d, svc, data) => { calls.push([d, svc, data]); return Promise.resolve("ok"); } };
stopHotWater(hass).then((r) => {
  process.stdout.write(JSON.stringify({ out, calls, result: r }));
});
"""


@pytest.mark.skipif(_NODE is None, reason="Node is not installed")
def test_the_stop_control_shows_only_while_a_run_of_roomstats_can_be_stopped(tmp_path):
    runner = tmp_path / "runner.js"
    runner.write_text(_STOP_RUNNER)
    payload = [{"config": {"hot_water_entity": _HW}, "states": {} if heater is None else {_HW: heater}}
               for heater, _ in _STOP_CASES]
    # A card without the hot water option never shows it, whatever the heater says.
    payload.append({"states": {_HW: _STOP_CASES[0][0]}})
    proc = subprocess.run(
        [_NODE, str(runner), str(_CARD)], input=json.dumps(payload), capture_output=True,
        text=True, timeout=30, check=True,
    )
    got = json.loads(proc.stdout)
    for (_heater, shown), result in zip(_STOP_CASES, got["out"][:-1], strict=True):
        assert result["stop"] is shown, (_heater, result)
    assert got["out"][-1] == {"stop": False, "hotWater": None}
    # Stop calls the integration's service, with nothing else.
    assert got["calls"] == [["roomstat", "hot_water_stop", {}]]
    assert got["result"] == "ok"


def test_the_card_draws_and_wires_the_stop_control():
    """The Stop pill sits in the hot water row, hidden until the state says
    so, keeps its presses out of the header's long-press and Enter key, shows
    a refusal as a notification, and asks for no confirmation (only Boost
    does)."""
    js = _CARD.read_text(encoding="utf-8")
    assert ('<button class="hwstop" hidden title="Stop the hot water run" '
            'aria-label="Stop the hot water run">') in js
    assert "e.hwStop.hidden = !s.hotWaterStop;" in js
    # Only the press itself and its keys are kept from the header: its
    # pointerup still cancels a hold begun beside the pill, its contextmenu
    # handler still keeps the browser's menu away.
    assert 'stop.addEventListener("pointerdown", (ev) => ev.stopPropagation());' in js
    assert 'stop.addEventListener("keydown", (ev) => ev.stopPropagation());' in js
    assert '"pointerup", "contextmenu"].forEach' not in js
    handler = js[js.index("async _onHotWaterStop()"):js.index("_moreInfo() {")]
    assert "await stopHotWater(this._hass);" in handler
    assert "hass-notification" in handler and "confirmDialog" not in handler
    assert js.count("confirmDialog(") == 2          # its definition and Boost's call
