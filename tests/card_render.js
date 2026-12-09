// Renders the room card in Chromium (Playwright) and prints what the tests in
// tests/test_card_render.py read.  Not a test module: run as
//   node tests/card_render.js <path to roomstat-card.js>
// Stubs: ha-card (a block with the card background), ha-icon (a square of its
// --mdc-icon-size), home-assistant (so the card registers).  Prints "SKIP: …"
// when Playwright or its browser is not there.
"use strict";
const fs = require("fs");

let chromium;
try {
  ({ chromium } = require("playwright"));
} catch (err) {
  console.log("SKIP: playwright is not installed");
  process.exit(0);
}

const CARD = fs.readFileSync(process.argv[2], "utf8");
const PAGE = `<!doctype html><html><head><meta charset="utf-8">
<style>
:root{--primary-text-color:#212121;--secondary-text-color:#727272;--rgb-primary-text-color:33,33,33;
  --card-background-color:#fff;--primary-color:#03a9f4;--red-color:#f44336;font-family:Arial,sans-serif}
body{margin:0;padding:8px}
.grid{display:grid;grid-template-columns:repeat(var(--cols,2),1fr);gap:8px;align-items:start}
</style>
<script>
customElements.define("ha-card", class extends HTMLElement { constructor() { super();
  this.attachShadow({ mode: "open" }).innerHTML = "<style>:host{display:block}</style><slot></slot>"; } });
customElements.define("ha-icon", class extends HTMLElement { connectedCallback() {
  this.style.display = "inline-block"; this.style.width = this.style.height = "var(--mdc-icon-size, 24px)"; } });
customElements.define("home-assistant", class extends HTMLElement {});
</script></head><body><div class="grid" id="g"></div></body></html>`;

// The owner's phone (390 px, a sections view at 6 of 12 columns: 2 cards a
// row), the same phone with full-width cards, and a desktop with 4 columns.
const SIZES = [["phone_2col", 390, 2], ["phone_1col", 390, 1], ["desktop_4col", 1280, 4]];
// What the water heater says: running (Stop shown or not), a full cycle
// switching on, a problem, idle.
const CASES = {
  heating: ["heating", false], heating_stop: ["heating", true],
  full: ["calling", false, { full: true }], full_stop: ["calling", true, { full: true }],
  problem: ["heating", false, { warnings: ["no_flame"] }],
  problem_stop: ["heating", true, { warnings: ["no_flame"] }],
};

(async () => {
  let browser;
  try {
    browser = await chromium.launch();
  } catch (err) {
    console.log("SKIP: no browser for Playwright: " + String(err).split("\n")[0]);
    return;
  }
  const result = { sizes: {}, interaction: null };
  for (const [name, width, cols] of SIZES) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, deviceScaleFactor: 1 });
    await page.setContent(PAGE);
    await page.addScriptTag({ content: CARD });
    await page.waitForFunction(() => customElements.get("roomstat-card"));
    result.sizes[name] = await page.evaluate(async ({ cols, cases }) => {
      document.getElementById("g").style.setProperty("--cols", cols);
      const hass = (phase, canStop, extra = {}) => ({
        states: {
          "climate.x": { state: "heat", attributes: { current_temperature: 20.4, temperature: 21,
                                                      preset_mode: "comfort", hvac_action: "heating" } },
          "water_heater.roomstat_hot_water": { state: "auto", attributes: {
            phase, run_can_stop: canStop, run_full_cycle: extra.full || false,
            run_first_burn_started_at: new Date(Date.now() - 12 * 60000).toISOString(),
            warnings: extra.warnings || [] } },
        },
        entities: {}, areas: {}, devices: {}, locale: { language: "en", time_format: "24" },
        callService: async () => {},
      });
      const cards = {};
      for (const [key, args] of Object.entries(cases)) {
        const el = document.createElement("roomstat-card");
        el.setConfig({ entity: "climate.x", hot_water_entity: "water_heater.roomstat_hot_water" });
        el.hass = hass(...args);
        document.getElementById("g").appendChild(el);
        cards[key] = el;
      }
      await new Promise((r) => setTimeout(r, 50));
      const out = {};
      for (const [key, el] of Object.entries(cards)) {
        const r = el.shadowRoot;
        const line = r.querySelector(".hotwater").getBoundingClientRect();
        const text = r.querySelector(".hwtext");
        const problem = r.querySelector(".hwproblem");
        const p = problem.getBoundingClientRect();
        const stop = r.querySelector(".hwstop");
        const s = stop.getBoundingClientRect();
        out[key] = {
          // The width the text line may take: the row's, less the pill when
          // the pill shares the line with it.
          textW: text.getBoundingClientRect().width,
          textNeedW: text.scrollWidth,
          rowW: r.querySelector(".hwrow").getBoundingClientRect().width,
          lineRight: line.right,
          problemVisible: !problem.hidden && p.width > 0 && p.right <= line.right + 0.5,
          stopVisible: stop.offsetParent !== null,
          stopOverlapsText: stop.offsetParent !== null && s.left < line.right - 0.5 && s.top < line.bottom - 0.5,
          headH: r.querySelector(".head").getBoundingClientRect().height,
        };
      }
      return out;
    }, { cols, cases: CASES });
    await page.close();
  }

  // Presses on the phone (2 columns): a double tap, a press begun beside the
  // pill and released on it, a right-click on it.
  const page = await browser.newPage({ viewport: { width: 390, height: 700 }, deviceScaleFactor: 1 });
  await page.setContent(PAGE);
  await page.addScriptTag({ content: CARD });
  await page.waitForFunction(() => customElements.get("roomstat-card"));
  await page.evaluate(() => {
    window.log = [];
    const states = {
      "climate.x": { state: "heat", attributes: { current_temperature: 20.4, temperature: 21,
                                                  preset_mode: "comfort" } },
      "water_heater.roomstat_hot_water": { state: "auto", attributes: {
        phase: "heating", run_can_stop: true, warnings: [] } },
    };
    let stopped = false;
    const el = document.createElement("roomstat-card");
    el.setConfig({ entity: "climate.x", hot_water_entity: "water_heater.roomstat_hot_water" });
    const hass = {
      states, entities: {}, areas: {}, devices: {}, locale: { language: "en", time_format: "24" },
      // As Home Assistant: the call takes a while; once a run is stopped a
      // second call is refused.  The state update hiding the pill comes a
      // little after the call's answer.
      callService: async (d, s, data) => {
        window.log.push(`call ${d}.${s} ${JSON.stringify(data)}`);
        await new Promise((r) => setTimeout(r, 120));
        if (stopped) throw new Error("Hot water not stopped: no hot water run of Roomstat's is on");
        stopped = true;
      },
    };
    el.hass = hass;
    el.addEventListener("hass-more-info", () => window.log.push("more-info"));
    el.addEventListener("hass-notification", (e) => window.log.push("notification " + e.detail.message));
    document.getElementById("g").appendChild(el);
    window.card = el;
    window.hassAfterStop = () => {
      el.hass = { ...hass, states: { ...states, "water_heater.roomstat_hot_water": {
        state: "auto", attributes: { phase: "idle", run_can_stop: false, warnings: [] } } } };
    };
  });
  const box = await (await page.evaluateHandle(
    () => window.card.shadowRoot.querySelector(".hwstop"))).boundingBox();
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const take = async () => {
    const log = await page.evaluate(() => window.log.splice(0));
    return log;
  };
  const interaction = {};
  // 1. A double tap: one call, no refusal (the state update comes 300 ms
  // after the answer, past both taps).
  await page.mouse.dblclick(cx, cy);
  await page.waitForTimeout(200);
  await page.mouse.click(cx, cy);             // a third tap before the state update
  await page.waitForTimeout(150);
  await page.evaluate(() => window.hassAfterStop());
  await page.waitForTimeout(100);
  interaction.double_tap = await take();
  interaction.hidden_after = await page.evaluate(
    () => window.card.shadowRoot.querySelector(".hwstop").offsetParent === null);
  // Back to a running state for the rest.
  await page.evaluate(() => {
    const el = window.card;
    el._stopSent = false;
    el.hass = { ...el._hass, callService: async () => { window.log.push("call"); },
                states: { ...el._hass.states, "water_heater.roomstat_hot_water": {
                  state: "auto", attributes: { phase: "heating", run_can_stop: true, warnings: [] } } } };
  });
  await page.waitForTimeout(50);
  // 2. A press begun 6 px left of the pill and released on it: no more-info.
  await page.mouse.move(box.x - 6, cy);
  await page.mouse.down();
  await page.mouse.move(cx, cy, { steps: 3 });
  await page.mouse.up();
  await page.waitForTimeout(700);
  interaction.press_beside_released_on = await take();
  // 3. A long press on the pill: no more-info.
  await page.mouse.move(cx, cy);
  await page.mouse.down();
  await page.waitForTimeout(700);
  await page.mouse.up();
  await page.waitForTimeout(100);
  interaction.long_press_on = await take();
  // 4. A right-click on the pill: the header's own handler keeps the
  // browser's menu away (its default is prevented), as on the rest of it.
  interaction.contextmenu_prevented = await page.evaluate(() => {
    const ev = new MouseEvent("contextmenu", { bubbles: true, composed: true, cancelable: true });
    window.card.shadowRoot.querySelector(".hwstop").dispatchEvent(ev);
    return ev.defaultPrevented;
  });
  // 5. A long press on the header still opens more-info.
  const name = await (await page.evaluateHandle(
    () => window.card.shadowRoot.querySelector(".name"))).boundingBox();
  await page.mouse.move(name.x + 5, name.y + 5);
  await page.mouse.down();
  await page.waitForTimeout(700);
  await page.mouse.up();
  interaction.long_press_header = await take();
  result.interaction = interaction;
  await browser.close();
  console.log(JSON.stringify(result));
})();
