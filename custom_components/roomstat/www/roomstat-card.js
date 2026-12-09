/*
 * Roomstat – room card
 *
 * One card per room for a roomstat thermostat: current → target
 * temperature, heating %, what the room is doing right now, and five mode
 * buttons (Off · Night · Day · Boost · Schedule). Boost asks for confirmation
 * in a built-in dialog. No templates or card-mod needed.
 *
 *   type: custom:roomstat-card
 *   entity: climate.living_room_thermostat
 *   name: Living Room          # optional, defaults to the area name
 *   icon: mdi:sofa             # optional, defaults to the area icon
 *   heating_entity: sensor.x   # optional, found automatically for Tado
 *   hot_water_entity: water_heater.roomstat_hot_water   # optional, one more line
 *                              # (with a Stop control while a run of Roomstat's is on)
 *
 * Served and registered by the roomstat integration; no resource to add.
 */

const CARD_VERSION = "1.7.0";

const MODE_NAMES = {
  comfort: "Day",
  eco: "Night",
  away: "Away",
  frost_protection: "Off",
  boost: "Boost",
  none: "Manual",
  schedule: "Schedule",
};

const BUTTONS = [
  { preset: "frost_protection", label: "Off", icon: "mdi:radiator-off", color: "var(--cyan-color, #00bcd4)" },
  { preset: "eco", label: "Night", icon: "mdi:weather-night", color: "var(--purple-color, #926bc7)" },
  { preset: "comfort", label: "Day", icon: "mdi:weather-sunny", color: "var(--amber-color, #ffc107)" },
  { preset: "boost", label: "Boost", icon: "mdi:fire", color: "var(--red-color, #f44336)", confirm: true },
  { preset: "schedule", label: "Schedule", icon: "mdi:calendar-sync", color: "var(--green-color, #4caf50)" },
];

const COLORS = {
  red: "var(--red-color, #f44336)",
  teal: "var(--teal-color, #009688)",
  grey: "var(--grey-color, #9e9e9e)",  // same grey as Mushroom / tile cards
  blue: "var(--blue-color, #2196f3)",
};

const HOLD_MS = 500;

const num = (v) => (v === null || v === undefined || v === "" || isNaN(Number(v)) ? null : Number(v));
const fmt1 = (v) => (v === null ? "–" : v.toFixed(1));
const fmtG = (v) => (v === null ? "–" : String(Math.round(v * 10) / 10));
const fmtMins = (m) => (m < 60 ? `${m} min` : m % 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m / 60} h`);
// What a preset or a manual temperature is called in the status line.
const modeLabel = (preset, target) => (preset === "none" ? `${fmt1(target)}°` : MODE_NAMES[preset] || preset);
// Whole minutes until an ISO time (null when none, or already past).
const minsUntil = (iso) => {
  if (!iso) return null;
  const mins = Math.ceil((Date.parse(iso) - Date.now()) / 60000);
  return mins > 0 ? mins : null;
};
// A clock time as Home Assistant writes one (null when none): the user's
// language, their 12/24-hour choice ("system": the browser's, "language":
// the language's), and the server's time zone when they asked for it.
const fmtClock = (hass, iso) => {
  const t = iso ? Date.parse(iso) : NaN;
  if (isNaN(t)) return null;
  const locale = (hass && hass.locale) || {};
  const opts = { hour: "numeric", minute: "2-digit" };
  if (locale.time_format === "12") opts.hour12 = true;
  else if (locale.time_format === "24") opts.hour12 = false;
  else if (locale.time_format === "system") {
    opts.hour12 = Boolean(new Intl.DateTimeFormat(undefined, { hour: "numeric" }).resolvedOptions().hour12);
  }
  if (locale.time_zone === "server" && hass.config && hass.config.time_zone) {
    opts.timeZone = hass.config.time_zone;
  }
  for (const lang of [locale.language || undefined, undefined]) {
    try {
      return new Intl.DateTimeFormat(lang, opts).format(t);
    } catch (e) {
      // An unknown language tag: the browser's, with the same options.
    }
  }
  return null;
};
// While nobody is home: what preheat on the way home heats the room to (only
// in its mode on, while it heats above Away; null otherwise).
const preheatStatus = (hass, a) => {
  const to = num(a.preheat_heating_to_c);
  if (to === null) return null;
  const temp = `${fmtG(to)} °C`;
  if (a.preheat_state === "close") return `Nobody home · Someone close · ${temp}`;
  if (a.preheat_state === "nearby") return `Nobody home · Someone nearby · ${temp}`;
  const eta = a.preheat_state === "due" ? fmtClock(hass, a.preheat_arrival_at) : null;
  return `Nobody home · Preheating to ${temp}` + (eta ? ` · ETA ${eta}` : "");
};
// Someone counted home, the home delay still running (card 1.5.7): the room
// is still held by away mode (or a change by hand) for a few seconds more.
// What it goes back to and when ("Home · Day in <1 min"), or, after
// a change by hand that simply stays, that mode now.  Never "Nobody home":
// 23 Nov 2026, every card read "Nobody home · Someon…" for the 30 s after
// the owner was counted home ("Home · Day in <1 min" fits a half-width card).
const arrivingStatus = (a, preset, target, boostUntil) => {
  if (a.presence_returns_to) {
    const to = modeLabel(a.presence_returns_to, num(a.presence_returns_to_c));
    // The delay is seconds (30 here): "<1 min" until a whole minute is left.
    const ms = Date.parse(a.presence_home_at) - Date.now();
    const when = ms >= 60000 ? fmtMins(Math.ceil(ms / 60000)) : "<1 min";
    return `Home · ${to} in ${when}`;
  }
  const now = `Home · ${modeLabel(preset, target)}`;
  return boostUntil ? `${now} · ${timeLeft(boostUntil)}` : now;
};
const tint = (color, pct) => `color-mix(in srgb, ${color} ${pct}%, transparent)`;
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// The window's status.  Once it has shut, heating waits for the close delay
// and for the room to stop re-warming by itself (at most 30 min from the
// close): until heating can first come back the line shows the range
// ("Window · 6–28 min"), then the most it can still take ("Window · up to
// 18 min"); a room that can't extend the wait shows just the minutes.  Its
// times past and the wait still on, it ends at the next regulation cycle
// ("Window · <1 min", card 1.5.4; a bare "Window" said nothing, 8 Nov 2026).
function windowStatus(a) {
  if (!a.window_close_delay_active) return "Window open";
  const early = minsUntil(a.window_heat_earliest);
  const late = minsUntil(a.window_heat_latest);
  if (early !== null && late !== null && late > early) return `Window · ${early}–${late} min`;
  if (early !== null) return `Window · ${early} min`;
  if (late !== null) return `Window · up to ${late} min`;
  if (a.window_heat_latest) return "Window · <1 min";
  return "Window";
}

// Time left until an ISO time, for a status line: "13 min", "1 h 5 min", or
// "<1 min" once it is due (the integration ends it at that moment; a bare
// mode would read as if nothing were running).
const timeLeft = (iso) => {
  const mins = minsUntil(iso);
  return mins !== null ? fmtMins(mins) : "<1 min";
};

// The earlier of two ISO times (either may be missing).
const earlier = (a, b) => (!a ? b : !b ? a : Date.parse(a) <= Date.parse(b) ? a : b);

// The Boost's confirmation text (card 1.5.5).  What it ends on is the
// integration's own word (boost_returns_to: its schedule, a preset, or a
// temperature set by hand; unknown while a window or away mode holds the
// room), and a Boost already running is restarted at full length.  With a
// schedule, the schedule's next change ends it too, at a time the
// integration does not know (an input_select's changes are events), so it
// promises no more than that (card 1.5.6; 20 Nov 2026, second bedroom: a
// 30-min Boost ended by the schedule 10 min early).
function boostConfirmText(s) {
  const parts = [];
  if (s.current !== null && s.current !== undefined) parts.push(`Currently ${fmt1(s.current)} °C.`);
  const to = s.boostTarget !== null && s.boostTarget !== undefined ? `${fmtG(s.boostTarget)} °C` : "its boost temperature";
  const forMins = s.boostMinutes ? `for ${fmtG(s.boostMinutes)} minutes` : "for the boost period";
  const back = s.boostReturnsTo;
  let after;
  if (back === "schedule") after = "or until the schedule next changes, then goes back to its schedule.";
  else if (back === "none" && s.boostReturnsToC !== null && s.boostReturnsToC !== undefined)
    after = `then goes back to ${fmtG(s.boostReturnsToC)} °C.`;
  else if (back && MODE_NAMES[back]) after = `then goes back to ${MODE_NAMES[back]}.`;
  else after = "then goes back to what it was on before.";
  if (s.preset === "boost" && s.boostUntil) {
    parts.push(`Boost is running, ${timeLeft(s.boostUntil)} left.`);
    parts.push(`Restarts it ${forMins}, ${after}`);
  } else {
    parts.push(`Heats to ${to} ${forMins}, ${after}`);
  }
  return parts.join(" ");
}

// The hot water row (card 1.6.0, optional ``hot_water_entity``): one line
// about the house's hot water controller, read from the Roomstat water
// heater's state and attributes.  What it is doing now, or when it next
// reheats; "problem" when the controller reports one (not the weekly full
// cycle being overdue, which the problem sensor leaves out too).  Null when
// the card is not set up for it, so a card without the option is as it was.
const HOT_WATER_PHASES = {
  vacation: "Vacation",
  calling: "Switching on",
  buffer_trial: "Trying a top-up",
  full_cycle: "Full cycle",
  timed: "Timed runs",
  tado_off: "Off in the Tado app",
};
// The line in two parts: what hot water is doing, and whether it reports a
// problem.  The card draws the problem as its own part that never shrinks, so
// a narrow card cuts the text before it, never "· problem" (2.28.7 review).
const hotWaterLine = (hass, config) => {
  const id = config.hot_water_entity;
  if (!id) return null;
  const st = hass.states[id];
  if (!st || st.state === "unavailable" || st.state === "unknown") {
    return { text: "Hot water · unavailable", problem: false };
  }
  if (st.state === "off") return { text: "Hot water · Off", problem: false };
  const a = st.attributes || {};
  // The weekly full cycle is named from the moment its run starts (the run's
  // own flag, not only the phase after the first cut-out).
  const full = a.run_full_cycle === true;
  let text;
  if (a.phase === "calling" && full) text = "Full cycle · switching on";
  else if (HOT_WATER_PHASES[a.phase]) text = HOT_WATER_PHASES[a.phase];
  else if (a.phase === "heating") {
    // The minutes are worked out here from when the first burn began (a time
    // that is fixed for the burn, so the recorder writes nothing as it
    // runs); the attribute that moves is only the fallback.
    const began = a.run_first_burn_started_at ? Date.parse(a.run_first_burn_started_at) : NaN;
    const mins = Number.isNaN(began) ? num(a.run_first_burn_min)
      : Math.max(0, (Date.now() - began) / 60000);
    const burn = mins === null ? null : fmtMins(Math.round(mins));
    if (full) text = burn === null ? "Full cycle" : `Full cycle · ${burn}`;
    else text = burn === null ? "Heating" : `Heating · ${burn}`;
  } else {
    const next = fmtClock(hass, a.next_run_at);
    text = next ? `Next ${next}` : "Idle";
  }
  const problem = Array.isArray(a.warnings) && a.warnings.some((w) => w !== "full_cycle_overdue");
  return { text: `Hot water · ${text}`, problem };
};
const hotWaterStatus = (hass, config) => {
  const line = hotWaterLine(hass, config);
  return line === null ? null : `${line.text}${line.problem ? " · problem" : ""}`;
};

// The hot water row's Stop control (card 1.7.0; owner, 9 Dec 2026: "Add me a
// button on the hot water card"): shown only while a run of Roomstat's is on
// that Stop would end, by the integration's own word (``run_can_stop``: not
// heat started in the Tado app, not a hand-back already on its way, not the
// owner's off in the app), so a press is never refused for a reason the card
// could have known.  It asks for no confirmation (only Boost does on this
// card); it sits at the end of the hot water line, away from the mode
// buttons, and a press there never starts the header's long-press.  Where
// the line's text and the pill do not both fit, the pill wraps to a line of
// its own under it (the row wraps), so the text keeps the whole width it has
// without the pill (2.28.7 review: on a half-width phone card the pill had
// cut the line to "Hot wa…" and hidden "· problem" for the whole run).
const hotWaterCanStop = (hass, config) => {
  const id = config.hot_water_entity;
  if (!id) return false;
  const st = hass.states[id];
  return Boolean(st && st.state === "auto" && st.attributes && st.attributes.run_can_stop === true);
};
// What Stop calls: the integration's service (the same as the Stop button
// entity), which hands the hot water back to Tado.
const stopHotWater = (hass) => hass.callService("roomstat", "hot_water_stop", {});

/* ------------------------------------------------------------------------ */
/* Room state – everything the card shows, derived from hass in one place    */
/* ------------------------------------------------------------------------ */

function roomState(hass, config, ids) {
  const st = hass.states[config.entity];
  if (!st) return null;
  const a = st.attributes;
  const current = num(a.current_temperature);
  const target = num(a.temperature);
  const preset = a.preset_mode;
  const schedPreset = a.schedule_preset || null;
  const override = Boolean(a.schedule_override_active);

  const heatState = ids.heating ? hass.states[ids.heating] : undefined;
  const heatPct = heatState ? num(heatState.state) : null;
  const heating = heatPct !== null ? heatPct > 0 : a.hvac_action === "heating";

  const off = st.state === "off";
  const summer = Boolean(a.summer_mode_active);
  const windowOpen = Boolean(a.window_open_active);
  // Open, but a change by hand overrode it: the room heats as if it were shut.
  const windowOverridden = Boolean(a.window_overridden);
  const awayHeld = Boolean(a.presence_override_active);
  // Following the schedule: not overridden, and someone is home (while
  // nobody is, Schedule takes the room back to Away).
  const followsSchedule = Boolean(schedPreset) && !override && !awayHeld && !a.presence_away_active;
  // A running Boost shows its own time left (card 1.5.5): the override it
  // starts ends with it, and so does the room's hold while nobody is home
  // whenever that comes first.
  const boostUntil = preset === "boost" ? a.boost_until || null : null;

  let status;
  if (summer) status = "Summer lock";
  else if (off) status = "Off";
  else if (windowOpen) status = windowStatus(a);
  else if (a.presence_arriving) status = arrivingStatus(a, preset, target, boostUntil);
  else if (a.presence_away_active) status = preheatStatus(hass, a) || "Away · nobody home";
  else if (awayHeld) {
    // Set by hand while nobody is home: it holds until someone is home,
    // or until the limit (then back to Away).
    // No end time: it lasts until someone is home.  One just passed: the
    // integration is about to take it back, so no time is shown.
    const mins = minsUntil(a.presence_override_until);
    status = `Nobody home · ${modeLabel(preset, target)}`;
    if (boostUntil) status += ` · ${timeLeft(earlier(boostUntil, a.presence_override_until))}`;
    else if (!a.presence_override_until) status += " · until home";
    else if (mins !== null) status += ` · ${fmtMins(mins)}`;
  } else if (override) {
    status = `Override · ${modeLabel(preset, target)}`;
    const mins = minsUntil(a.schedule_override_until);
    if (boostUntil) status += ` · ${timeLeft(boostUntil)}`;
    else if (mins !== null) status += ` · ${mins} min`;
  } else if (boostUntil) status = `${MODE_NAMES.boost} · ${timeLeft(boostUntil)}`;
  else if (schedPreset) status = `Schedule · ${MODE_NAMES[schedPreset] || schedPreset}`;
  else status = MODE_NAMES[preset] || preset || "–";

  const hotLine = hotWaterLine(hass, config);

  let color = COLORS.grey;
  if (off || summer || preset === "frost_protection") color = COLORS.grey;
  else if (heating) color = COLORS.red;
  else if (followsSchedule) color = COLORS.teal;

  let badge = null;
  if (windowOpen) badge = a.window_close_delay_active ? "mdi:window-closed-variant" : "mdi:window-open-variant";
  else if (windowOverridden) badge = "mdi:window-open-variant";
  else if (override || awayHeld) badge = "mdi:hand-back-right";

  return {
    stateObj: st,
    current,
    target,
    preset,
    schedPreset,
    override,
    heating,
    heatPct,
    status,
    color,
    badge,
    scheduleActive: followsSchedule,
    boostTarget: ids.boost ? num(hass.states[ids.boost]?.state) : null,
    boostMinutes: num(a.boost_duration_min),
    boostUntil,
    boostReturnsTo: a.boost_returns_to ?? null,
    boostReturnsToC: num(a.boost_returns_to_c),
    hotWater: hotWaterStatus(hass, config),
    hotWaterText: hotLine ? hotLine.text : null,
    hotWaterProblem: Boolean(hotLine && hotLine.problem),
    hotWaterStop: hotWaterCanStop(hass, config),
  };
}

/* Sibling entities: boost number on the proxy device, heating % on the Tado
 * device behind it (via the proxy's source_entity_id attribute). */
function discover(hass, config) {
  const ids = { heating: config.heating_entity || null, boost: null };
  const reg = hass.entities || {};
  const me = reg[config.entity];
  if (me?.device_id) {
    const boost = Object.values(reg).find(
      (e) => e.device_id === me.device_id && e.translation_key === "boost_target" && e.entity_id.startsWith("number."),
    );
    if (boost) ids.boost = boost.entity_id;
  }
  if (!ids.heating) {
    const source = hass.states[config.entity]?.attributes?.source_entity_id;
    const srcDev = source && reg[source]?.device_id;
    if (srcDev) {
      const heat = Object.values(reg).find(
        (e) => e.device_id === srcDev && e.translation_key === "heating" && e.entity_id.startsWith("sensor."),
      );
      if (heat) ids.heating = heat.entity_id;
    }
  }
  if (!ids.heating) {
    // The source may be the bare TRV (another integration) while Tado's room
    // device holds the heating %; fall back to the one Tado heating sensor in
    // the same area.
    const areaId = areaIdOf(hass, config.entity);
    const inArea = areaId
      ? Object.values(reg).filter(
          (e) =>
            e.platform === "tado" &&
            e.translation_key === "heating" &&
            e.entity_id.startsWith("sensor.") &&
            areaIdOf(hass, e.entity_id) === areaId,
        )
      : [];
    if (inArea.length === 1) ids.heating = inArea[0].entity_id;
  }
  return ids;
}

function areaIdOf(hass, entityId) {
  const ent = hass.entities?.[entityId];
  return ent?.area_id || hass.devices?.[ent?.device_id]?.area_id;
}

function areaOf(hass, entityId) {
  const areaId = areaIdOf(hass, entityId);
  return areaId ? hass.areas?.[areaId] : undefined;
}

/* ------------------------------------------------------------------------ */
/* Confirmation dialog (attached to <body> so no transform can clip it)      */
/* ------------------------------------------------------------------------ */

const DIALOG_CSS = `
  :host { position: fixed; inset: 0; z-index: 9999; display: flex; align-items: center; justify-content: center;
    font-family: var(--ha-font-family-body, Roboto, sans-serif); }
  .backdrop { position: absolute; inset: 0; background: rgba(0, 0, 0, 0.32);
    backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px); animation: fade 160ms ease-out; }
  .dialog { position: relative; box-sizing: border-box; width: min(400px, calc(100vw - 32px));
    padding: 25px 18px 18px; border-radius: 32px; color: var(--primary-text-color);
    background: color-mix(in srgb, var(--card-background-color, #fff) 94%, transparent);
    backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px);
    box-shadow: 0 12px 40px rgba(0, 0, 0, 0.25); animation: pop 180ms cubic-bezier(.2,.9,.3,1.2); }
  .row { display: flex; align-items: center; gap: 6px; padding-left: 8px; }
  .glyph { flex: 0 0 42px; height: 42px; display: flex; align-items: center; justify-content: center; border-radius: 50%; }
  .glyph ha-icon { --mdc-icon-size: 24px; }
  .title { font-size: 20px; line-height: 26px; font-weight: 600; }
  .body { margin-top: 20px; align-items: center; }
  .body .glyph { background: none; }
  .primary { font-size: 17px; line-height: 24px; font-weight: 600; }
  .secondary { font-size: 15px; line-height: 21px; color: var(--primary-text-color); margin-top: 2px; }
  .buttons { margin-top: 20px; display: grid; gap: 8px; }
  button { all: unset; box-sizing: border-box; display: flex; align-items: center; gap: 10px; height: 56px;
    padding-left: 10px; border-radius: 28px; cursor: pointer; font-size: 16px; font-weight: 600;
    background: rgba(var(--rgb-primary-text-color, 33, 33, 33), 0.07); color: var(--primary-text-color); }
  button .glyph { flex-basis: 36px; height: 36px; background: color-mix(in srgb, var(--grey-color, #9e9e9e) 20%, transparent); }
  button .glyph ha-icon { --mdc-icon-size: 22px; color: var(--grey-color, #9e9e9e); }
  button.confirm { color: #fff; }
  button.confirm .glyph { background: rgba(255, 255, 255, 0.2); }
  button.confirm .glyph ha-icon { color: #fff; }
  /* Cancel – it only dismisses the confirmation – is full size like the confirm button, in a plain
     light grey: quiet beside the coloured choice, never black text on a mid grey (design tokens → Dialogs). */
  button.dismiss { background: rgba(var(--rgb-primary-text-color, 33, 33, 33), 0.1); color: var(--primary-text-color); }
  button.dismiss .glyph { background: rgba(var(--rgb-primary-text-color, 33, 33, 33), 0.08); }
  button.dismiss .glyph ha-icon { color: var(--primary-text-color); }
  button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  button:active { filter: brightness(0.92); }
  @keyframes fade { from { opacity: 0; } }
  @keyframes pop { from { opacity: 0; transform: scale(0.94); } }
`;

function confirmDialog({ title, icon, color, bodyIcon, primary, secondary, confirmLabel }) {
  return new Promise((resolve) => {
    const host = document.createElement("roomstat-confirm-dialog");
    const root = host.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>${DIALOG_CSS}</style>
      <div class="backdrop"></div>
      <div class="dialog" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="row header">
          <div class="glyph" style="background:${tint(color, 20)}"><ha-icon icon="${esc(icon)}" style="color:${color}"></ha-icon></div>
          <div class="title">${esc(title)}</div>
        </div>
        <div class="row body">
          <div class="glyph"><ha-icon icon="${esc(bodyIcon)}" style="color:${color}"></ha-icon></div>
          <div><div class="primary">${esc(primary)}</div><div class="secondary">${esc(secondary)}</div></div>
        </div>
        <div class="buttons">
          <button class="confirm" style="background:${color}"><span class="glyph"><ha-icon icon="${esc(icon)}"></ha-icon></span>${esc(confirmLabel)}</button>
          <button class="cancel dismiss"><span class="glyph"><ha-icon icon="mdi:close"></ha-icon></span>Cancel</button>
        </div>
      </div>`;
    const done = (ok) => {
      document.removeEventListener("keydown", onKey, true);
      host.remove();
      resolve(ok);
    };
    const onKey = (ev) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        done(false);
      }
    };
    root.querySelector(".backdrop").addEventListener("click", () => done(false));
    root.querySelector(".cancel").addEventListener("click", () => done(false));
    root.querySelector(".confirm").addEventListener("click", () => done(true));
    document.addEventListener("keydown", onKey, true);
    document.body.appendChild(host);
    root.querySelector(".confirm").focus();
  });
}

/* ------------------------------------------------------------------------ */
/* The card                                                                  */
/* ------------------------------------------------------------------------ */

const CARD_CSS = `
  :host { display: block; }
  ha-card { container-type: inline-size; height: 100%; overflow: hidden; }
  .head { display: flex; align-items: center; gap: 12px; padding: 12px 12px 8px; cursor: pointer;
    -webkit-tap-highlight-color: transparent; user-select: none; -webkit-user-select: none; }
  .shape { position: relative; flex: 0 0 40px; height: 40px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center; transition: background-color 180ms; }
  .shape > .icon { --mdc-icon-size: 22px; transition: color 180ms; }
  .badge { position: absolute; top: -4px; right: -4px; width: 18px; height: 18px; border-radius: 50%;
    background: var(--red-color, #f44336); display: none; align-items: center; justify-content: center; }
  .badge.on { display: flex; }
  .badge ha-icon { --mdc-icon-size: 12px; color: #fff; }
  .info { min-width: 0; flex: 1; }
  .name { font-size: 14px; line-height: 20px; font-weight: 500; color: var(--primary-text-color);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .line { font-size: 12px; line-height: 16px; color: var(--secondary-text-color); letter-spacing: .2px; }
  .temps { display: flex; align-items: center; column-gap: 3px; white-space: nowrap; overflow: hidden; }
  .temps ha-icon { --mdc-icon-size: 13px; margin-bottom: 1px; }
  .status, .hotwater { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  /* The hot water line and, while a run of Roomstat's is on, its Stop pill at the right end.
     The row wraps: the line is laid out at its full text width (at most the row's), so when the
     text and the pill do not both fit the pill goes to a line of its own and the text keeps the
     width it has without it.  The pill is 22 px, 3 px of it above the line box and none below,
     so it keeps the header's bottom padding between it and the mode buttons: 3 px more height
     beside the text, 23 px (19 + the 4 px row gap) on its own line. */
  .hwrow { display: flex; flex-wrap: wrap; align-items: center; column-gap: 8px; row-gap: 4px; min-width: 0; }
  .hwrow[hidden] { display: none; }
  .hwrow .hotwater { flex: 0 1 auto; min-width: 0; max-width: 100%; display: flex; }
  .hotwater .hwtext { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  /* "· problem" never shrinks: a narrow card cuts the text before it. */
  .hotwater .hwproblem { flex: 0 0 auto; white-space: pre; }
  .hwstop { all: unset; box-sizing: border-box; flex: 0 0 auto; display: inline-flex; align-items: center; gap: 4px;
    height: 22px; margin: -3px 0 0 auto; padding: 0 10px 0 7px; border-radius: 11px; cursor: pointer;
    font-size: 12px; line-height: 16px; font-weight: 500; color: var(--primary-text-color);
    background: rgba(var(--rgb-primary-text-color, 33, 33, 33), 0.07); -webkit-tap-highlight-color: transparent; }
  .hwstop[hidden] { display: none; }
  .hwstop ha-icon { --mdc-icon-size: 16px; color: var(--red-color, #f44336); }
  .hwstop:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 1px; }
  .hwstop:active { filter: brightness(0.9); }
  .hwstop.busy { opacity: 0.5; pointer-events: none; }
  .modes { display: flex; justify-content: space-between; gap: 6px; padding: 0 12px 12px; }
  .mode { all: unset; box-sizing: border-box; flex: 0 0 auto; display: flex; align-items: center; justify-content: center;
    width: 34px; height: 34px; border-radius: 17px; cursor: pointer; transition: background-color 180ms;
    background: rgba(var(--rgb-primary-text-color, 33, 33, 33), 0.05); -webkit-tap-highlight-color: transparent; }
  .mode ha-icon { --mdc-icon-size: 20px; color: var(--grey-color, #9e9e9e); transition: color 180ms; }
  .mode:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 1px; }
  /* Press feedback without shrinking the target: a scale-down moves the edge out from under
     the finger and taps near it were lost. */
  .mode:active { filter: brightness(0.9); }
  .mode.busy { opacity: 0.5; pointer-events: none; }
  @container (max-width: 230px) {
    .head { padding: 10px 10px 6px; gap: 8px; }
    .shape { flex-basis: 36px; height: 36px; }
    .shape > .icon { --mdc-icon-size: 20px; }
    .modes { padding: 0 10px 8px; gap: 2px; }
    .mode { width: 28px; height: 28px; }
    .mode ha-icon { --mdc-icon-size: 18px; }
  }
  @container (min-width: 190px) and (max-width: 230px) {
    .modes { padding: 0 12px 8px; }
    .mode { width: 30px; height: 30px; }
    .mode ha-icon { --mdc-icon-size: 20px; }
  }
  @container (max-width: 167px) {
    .modes { padding: 0 6px 8px; gap: 1px; }
    .mode { width: 26px; height: 26px; }
    .mode ha-icon { --mdc-icon-size: 16px; }
  }
  .warning { padding: 12px; color: var(--error-color, #db4437); }
`;

class RoomstatCard extends HTMLElement {
  static getStubConfig(hass) {
    const first = Object.values(hass.entities || {}).find(
      (e) => e.platform === "roomstat" && e.entity_id.startsWith("climate."),
    );
    return { entity: first ? first.entity_id : "" };
  }

  static getConfigForm() {
    return {
      schema: [
        { name: "entity", required: true, selector: { entity: { domain: "climate", integration: "roomstat" } } },
        {
          type: "grid",
          name: "",
          schema: [
            { name: "name", selector: { text: {} } },
            { name: "icon", selector: { icon: {} } },
          ],
        },
        { name: "heating_entity", selector: { entity: { domain: "sensor" } } },
        { name: "hot_water_entity", selector: { entity: { domain: "water_heater", integration: "roomstat" } } },
      ],
      computeLabel: (s) =>
        ({
          entity: "Thermostat",
          name: "Name",
          icon: "Icon",
          heating_entity: "Heating % sensor (optional)",
          hot_water_entity: "Hot water (optional)",
        })[s.name],
      computeHelper: (s) =>
        ({
          heating_entity: "Found automatically for Tado. Set it only if the % stays empty.",
          hot_water_entity:
            "Adds a line with what the house's hot water is doing, with a Stop button while a run is on. Pick the Roomstat hot water entity.",
        })[s.name],
    };
  }

  setConfig(config) {
    if (!config || !config.entity || !String(config.entity).startsWith("climate.")) {
      throw new Error("Set 'entity' to a Roomstat climate entity");
    }
    this._config = { ...config };
    this._ids = null;
    this._built = false;
    if (this._hass) this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  getCardSize() {
    return 3;
  }

  getGridOptions() {
    return { columns: 6, rows: "auto", min_columns: 3 };
  }

  connectedCallback() {
    // Keep the "· 12 min" countdown fresh between state changes.
    this._timer = setInterval(() => this._hass && this._render(), 30000);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    clearTimeout(this._stopSentTimer);
  }

  _build() {
    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>${CARD_CSS}</style>
      <ha-card>
        <div class="head" role="button" tabindex="0" aria-label="Open thermostat (long-press)">
          <div class="shape"><ha-icon class="icon"></ha-icon><span class="badge"><ha-icon></ha-icon></span></div>
          <div class="info">
            <div class="name"></div>
            <div class="line temps"></div>
            <div class="line status"></div>
            <div class="hwrow" hidden>
              <div class="line hotwater"><span class="hwtext"></span><span class="hwproblem" hidden> · problem</span></div>
              <button class="hwstop" hidden title="Stop the hot water run" aria-label="Stop the hot water run"><ha-icon icon="mdi:stop"></ha-icon><span>Stop</span></button>
            </div>
          </div>
        </div>
        <div class="modes">
          ${BUTTONS.map(
            (b) =>
              `<button class="mode" data-preset="${b.preset}" title="${b.label}" aria-label="${b.label}"><ha-icon icon="${b.icon}"></ha-icon></button>`,
          ).join("")}
        </div>
      </ha-card>`;
    this._el = {
      head: root.querySelector(".head"),
      shape: root.querySelector(".shape"),
      icon: root.querySelector(".shape .icon"),
      badge: root.querySelector(".badge"),
      badgeIcon: root.querySelector(".badge ha-icon"),
      name: root.querySelector(".name"),
      temps: root.querySelector(".temps"),
      status: root.querySelector(".status"),
      hotWater: root.querySelector(".hotwater"),
      hwText: root.querySelector(".hwtext"),
      hwProblem: root.querySelector(".hwproblem"),
      hwRow: root.querySelector(".hwrow"),
      hwStop: root.querySelector(".hwstop"),
      modes: [...root.querySelectorAll(".mode")],
    };
    this._wireHold(this._el.head);
    this._el.head.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") this._moreInfo();
    });
    this._el.modes.forEach((btn) => btn.addEventListener("click", () => this._onMode(btn)));
    // Stop sits inside the header: a press on it must not start the header's
    // long-press (more-info) nor its Enter key.  Only those are kept from the
    // header: its pointerup still cancels a hold begun beside the pill, and
    // its contextmenu handler still keeps the browser's menu away.
    const stop = this._el.hwStop;
    stop.addEventListener("pointerdown", (ev) => ev.stopPropagation());
    stop.addEventListener("keydown", (ev) => ev.stopPropagation());
    stop.addEventListener("click", (ev) => {
      ev.stopPropagation();
      this._onHotWaterStop();
    });
    this._built = true;
  }

  _wireHold(el) {
    let timer = null;
    let start = null;
    const cancel = () => {
      clearTimeout(timer);
      timer = null;
    };
    el.addEventListener("pointerdown", (ev) => {
      start = [ev.clientX, ev.clientY];
      cancel();
      timer = setTimeout(() => {
        timer = null;
        this._haptic("medium");
        this._moreInfo();
      }, HOLD_MS);
    });
    el.addEventListener("pointermove", (ev) => {
      if (timer && start && Math.hypot(ev.clientX - start[0], ev.clientY - start[1]) > 10) cancel();
    });
    ["pointerup", "pointercancel", "pointerleave"].forEach((t) => el.addEventListener(t, cancel));
    el.addEventListener("contextmenu", (ev) => ev.preventDefault());
  }

  _render() {
    if (!this._config || !this._hass) return;
    const hass = this._hass;
    if (!this._ids) this._ids = discover(hass, this._config);
    const s = roomState(hass, this._config, this._ids);
    if (!s) {
      const root = this.shadowRoot || this.attachShadow({ mode: "open" });
      root.innerHTML = `<style>${CARD_CSS}</style><ha-card><div class="warning">Entity not found: ${esc(this._config.entity)}</div></ha-card>`;
      this._built = false;
      return;
    }
    if (!this._built) this._build();
    const area = areaOf(hass, this._config.entity);
    const name =
      this._config.name || area?.name || (s.stateObj.attributes.friendly_name || "").replace(/\s*thermostat$/i, "");
    const icon = this._config.icon || area?.icon || "mdi:thermostat";
    this._roomName = name;
    this._roomIcon = icon;

    const e = this._el;
    if (e.name.textContent !== name) e.name.textContent = name;
    e.icon.setAttribute("icon", icon);
    e.icon.style.color = s.color;
    e.shape.style.backgroundColor = tint(s.color, 20);
    e.badge.classList.toggle("on", Boolean(s.badge));
    if (s.badge) e.badgeIcon.setAttribute("icon", s.badge);

    const flame = s.heating
      ? `<ha-icon icon="mdi:fire" style="color:${COLORS.red}"></ha-icon>`
      : `<ha-icon icon="mdi:snowflake" style="color:${COLORS.blue}"></ha-icon>`;
    const pct = s.heatPct === null ? "" : `${Math.round(s.heatPct)}%`;
    const temps = `<span>${fmt1(s.current)}° → ${fmt1(s.target)}°</span>${flame}<span>${pct}</span>`;
    if (temps !== this._lastTemps) {
      e.temps.innerHTML = temps;
      this._lastTemps = temps;
    }
    if (e.status.textContent !== s.status) e.status.textContent = s.status;
    e.hwRow.hidden = s.hotWater === null;
    if (s.hotWaterText !== null && e.hwText.textContent !== s.hotWaterText) e.hwText.textContent = s.hotWaterText;
    e.hwProblem.hidden = !s.hotWaterProblem;
    if (e.hotWater.title !== (s.hotWater ?? "")) e.hotWater.title = s.hotWater ?? "";
    e.hwStop.hidden = !s.hotWaterStop;
    // A stop that went through keeps the pill busy until the state hides it
    // (or 5 s pass): a second tap in between would only be refused.
    if (!s.hotWaterStop) this._stopSent = false;
    e.hwStop.classList.toggle("busy", Boolean(this._stopBusy || this._stopSent));

    for (const btn of e.modes) {
      const def = BUTTONS.find((b) => b.preset === btn.dataset.preset);
      const active = def.preset === "schedule" ? s.scheduleActive : s.preset === def.preset;
      btn.style.backgroundColor = active ? tint(def.color, 20) : "";
      btn.querySelector("ha-icon").style.color = active ? def.color : "";
      btn.setAttribute("aria-pressed", String(active));
    }
    this._state = s;
  }

  async _onMode(btn) {
    const def = BUTTONS.find((b) => b.preset === btn.dataset.preset);
    this._haptic("light");
    if (def.confirm) {
      const ok = await confirmDialog({
        title: "Boost heating",
        icon: def.icon,
        color: def.color,
        bodyIcon: this._roomIcon,
        primary: this._roomName,
        secondary: boostConfirmText(this._state || {}),
        confirmLabel: "Boost heating",
      });
      if (!ok) return;
    }
    btn.classList.add("busy");
    try {
      await this._hass.callService("climate", "set_preset_mode", {
        entity_id: this._config.entity,
        preset_mode: def.preset,
      });
    } catch (err) {
      this.dispatchEvent(
        new CustomEvent("hass-notification", {
          detail: { message: err?.message || `Could not set ${def.label}` },
          bubbles: true,
          composed: true,
        }),
      );
    } finally {
      btn.classList.remove("busy");
    }
  }

  async _onHotWaterStop() {
    // One press at a time: a double tap calls the service once.  The class
    // alone is not the guard (a render may toggle it), these fields are.
    if (this._stopBusy || this._stopSent) return;
    const btn = this._el.hwStop;
    this._haptic("light");
    this._stopBusy = true;
    btn.classList.add("busy");
    try {
      await stopHotWater(this._hass);
      this._stopSent = true;
      clearTimeout(this._stopSentTimer);
      this._stopSentTimer = setTimeout(() => {
        this._stopSent = false;
        if (this._hass) this._render();
      }, 5000);
    } catch (err) {
      this.dispatchEvent(
        new CustomEvent("hass-notification", {
          detail: { message: err?.message || "Could not stop the hot water run" },
          bubbles: true,
          composed: true,
        }),
      );
    } finally {
      this._stopBusy = false;
      btn.classList.toggle("busy", Boolean(this._stopSent));
    }
  }

  _moreInfo() {
    this.dispatchEvent(
      new CustomEvent("hass-more-info", { detail: { entityId: this._config.entity }, bubbles: true, composed: true }),
    );
  }

  _haptic(kind) {
    this.dispatchEvent(new CustomEvent("haptic", { detail: kind, bubbles: true, composed: true }));
  }
}

/* Home Assistant swaps in a scoped custom-element registry while its frontend
 * boots, and this module (loaded by the integration as an extra module) can run
 * before that. An element defined in the original registry still renders, but
 * the dashboard asks the new registry and reports "custom element doesn't
 * exist". So wait until the app itself is defined, then register through
 * whichever registry is current at that point. */
async function registerCard() {
  await window.customElements.whenDefined("home-assistant");
  const registry = window.customElements;
  if (registry.get("roomstat-card")) return;
  registry.define("roomstat-card", RoomstatCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "roomstat-card",
    name: "Roomstat room",
    description: "Room temperature, heating and mode buttons for a Roomstat thermostat.",
    preview: true,
    documentationURL: "https://github.com/igiannakas/ha-roomstat#dashboard-card",
  });
  console.info(`%c ROOMSTAT-CARD %c ${CARD_VERSION} `, "background:#f44336;color:#fff", "");
}

registerCard();
