// Behaviour tests for www/sun-sale-panel.js, run by tests/test_panel.py with
// `node --test`. The panel is loaded into a vm context with a fake DOM, a fake
// ECharts and a fake `hass`; every assertion is on what the panel shows, loads
// or fetches. Timers are captured and fired by hand, so nothing sleeps.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PANEL_PATH = path.join(
  __dirname, '..', '..', 'custom_components', 'sun_sale', 'www', 'sun-sale-panel.js');
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

class FakeEl {
  constructor() {
    this.writes = 0;
    this._html = '';
    this.style = {};
    this.textContent = '';
    this.openFlag = false;
    this.handlers = {};
    this.classList = {
      toggle: () => { this.openFlag = !this.openFlag; return this.openFlag; },
      contains: (c) => c === 'open' && this.openFlag,
    };
  }
  set innerHTML(v) { this.writes += 1; this._html = v; }
  get innerHTML() { return this._html; }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

const SHELL_IDS = [
  'battery', 'averages', 'generation', 'flow-section', 'flow-diagram',
  'status', 'chart', 'bill', 'schedule-panel', 'schedule-toggle',
];

/** Load the panel into a fresh context; return the panel element and its fakes. */
function loadPanel() {
  const timers = [];
  const scripts = [];
  const charts = [];
  const sandbox = {
    console,
    Date, Math, Intl, JSON, Object, Array, Set, Map, Promise, Number, String, parseFloat, isFinite,
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
    clearTimeout: (id) => { if (id) timers[id - 1] = null; },
    cancelAnimationFrame: () => {},
    requestAnimationFrame: () => 0,
    ResizeObserver: class { observe() {} disconnect() {} },
    customElements: { define: (_name, cls) => { sandbox.PanelClass = cls; } },
    HTMLElement: class {
      attachShadow() {
        const els = {};
        const shadow = {
          set innerHTML(_v) { for (const id of SHELL_IDS) els[id] = new FakeEl(); },
          querySelector: (sel) => els[sel.slice(1)] || null,
          els,
        };
        this.shadowRoot = shadow;
        return shadow;
      }
    },
    document: {
      head: { appendChild: (s) => scripts.push(s) },
      createElement: (tag) => (tag === 'canvas'
        ? { getContext: () => ({ measureText: (t) => ({ width: 6 * t.length }) }) }
        : { remove() {} }),
    },
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(PANEL_PATH, 'utf8'), sandbox);

  const panel = new sandbox.PanelClass();
  const installEcharts = () => {
    sandbox.echarts = {
      init: () => {
        const chart = new Proxy({ options: [] }, {
          get: (t, k) => {
            if (k === 'options') return t.options;
            if (k === 'setOption') return (o) => { t.options.push(o); };
            if (k === 'getOption') return () => ({});
            return () => {};
          },
        });
        charts.push(chart);
        return chart;
      },
    };
  };
  return { panel, timers, scripts, charts, installEcharts, shadow: () => panel.shadowRoot.els };
}

/** Let every pending promise continuation run. */
async function settle() {
  for (let i = 0; i < 20; i += 1) await new Promise((r) => setImmediate(r));
}

/** Fire the captured timers once (the panel re-arms new ones as it goes). */
async function fireTimers(ctx) {
  const due = ctx.timers.splice(0).filter(Boolean);
  for (const fn of due) fn();
  await settle();
}

function todayAt(hours, minutes) {
  const d = new Date();
  d.setHours(hours, minutes, 0, 0);
  return d;
}

const BASE_DASH = {
  now_ts: 1,
  currency: 'EUR',
  forecast_slots: [],
  buy_average_eur_kwh: 0.1,
  sell_average_eur_kwh: 0.2,
  forecast_daily_kwh: { yesterday: 1, today: 2, tomorrow: 3, d2: 4, d3: 5, d4: 6, d5: 7, d6: 8 },
  live_flow_sources: {
    solar: { entity_id: 'sensor.pv', scale: 1, sign: 1 },
    battery: null, grid: null, ac_port: null, backup: null,
  },
};

function makeHass(overrides = {}) {
  const fetches = [];
  const slotStart = todayAt(0, 0).toISOString();
  const states = {
    'sensor.sunsale_dashboard': {
      state: 'ok', last_updated: 'w1', attributes: { ...BASE_DASH },
    },
    'sensor.sunsale_pricing': {
      state: 'ok', last_updated: 'p1',
      attributes: { slots: [{ start: slotStart, buy_eur_kwh: 0.2, sell_eur_kwh: 0.1 }] },
    },
    'sensor.pv': { state: '1.0', attributes: {} },
    ...overrides,
  };
  return {
    states,
    fetches,
    fetchWithAuth: async (url) => { fetches.push(url); return { ok: true, json: async () => [] }; },
  };
}

/** A new hass object (as HA pushes) sharing the states, with some replaced. */
function push(hass, replaced) {
  return { ...hass, states: { ...hass.states, ...replaced } };
}

async function bootedPanel() {
  const ctx = loadPanel();
  ctx.installEcharts();
  const hass = makeHass();
  ctx.panel.hass = hass;
  await settle();
  return { ctx, hass };
}

// ── ECharts loading ──────────────────────────────────────────────────────────

test('panel_boot_loadsEchartsFromTheIntegrationsOwnStaticPath', async () => {
  const ctx = loadPanel();
  ctx.panel.hass = makeHass();
  await settle();
  assert.equal(ctx.scripts.length, 1);
  assert.match(ctx.scripts[0].src, /^\/sun_sale\/echarts\.min\.js\?v=5\.5\.1$/);
});

test('panel_echartsLoadFails_showsMessageThenRetriesAndDraws', async () => {
  const ctx = loadPanel();
  ctx.panel.hass = makeHass();
  await settle();
  ctx.scripts[0].onerror();
  await settle();
  assert.match(ctx.shadow().status.textContent, /^⚠ Could not load/);

  await fireTimers(ctx);          // the retry timer
  assert.equal(ctx.scripts.length, 2, 'a second load attempt was made');
  ctx.installEcharts();           // the library arrives with the second script
  ctx.scripts[1].onload();
  await settle();
  assert.equal(ctx.charts.length, 1, 'the chart is drawn once the library loads');
  assert.equal(ctx.shadow().status.textContent, '');
});

test('panel_twoPanelsBoot_shareOneScriptTag', async () => {
  const first = loadPanel();
  first.panel.hass = makeHass();
  await settle();
  // A second panel in the same page: same context in production; here the same
  // class is instantiated again.
  const second = new (first.panel.constructor)();
  second.hass = makeHass();
  await settle();
  assert.equal(first.scripts.length, 1);
});

// ── Time format ──────────────────────────────────────────────────────────────

async function chartOption() {
  const { ctx } = await bootedPanel();
  assert.equal(ctx.charts.length, 1);
  return ctx.charts[0].options.at(-1);
}

test('tooltip_justAfterMidnight_readsZeroZeroNotTwentyFour', async () => {
  const option = await chartOption();
  const at = todayAt(0, 15);
  const text = option.tooltip.formatter([{ axisValue: at.getTime() }]);
  const expected = `${String(at.getDate()).padStart(2, '0')} ${MONTHS[at.getMonth()]} 00:15`;
  assert.ok(text.includes(expected), `tooltip shows "${expected}", got: ${text}`);
  assert.ok(!text.includes('24:15'));
});

test('tooltip_and_axisLabel_showTheSameInstantTheSameWay', async () => {
  const option = await chartOption();
  const at = todayAt(13, 45);
  const axis = option.xAxis.axisLabel.formatter(at.getTime());
  assert.ok(option.tooltip.formatter([{ axisValue: at.getTime() }]).includes(axis));
});

// ── Render cost ──────────────────────────────────────────────────────────────

test('hassPush_nothingTheRowsReadChanged_rowsAreNotRewritten', async () => {
  const { ctx, hass } = await bootedPanel();
  ctx.panel.hass = push(hass, {});            // first push draws the rows
  const els = ctx.shadow();
  const before = ['battery', 'averages', 'generation', 'flow-diagram'].map((id) => els[id].writes);
  assert.ok(els['flow-diagram'].innerHTML.includes('flow-arr'), 'solar arrow is drawn');

  ctx.panel.hass = push(hass, { 'light.kitchen': { state: 'on', attributes: {} } });
  await settle();
  const after = ['battery', 'averages', 'generation', 'flow-diagram'].map((id) => els[id].writes);
  assert.deepEqual(after, before);
});

test('hassPush_liveSolarChanged_flowDiagramIsRewritten', async () => {
  const { ctx, hass } = await bootedPanel();
  ctx.panel.hass = push(hass, {});
  const flow = ctx.shadow()['flow-diagram'];
  const before = flow.writes;
  ctx.panel.hass = push(hass, { 'sensor.pv': { state: '3.5', attributes: {} } });
  assert.equal(flow.writes, before + 1);
  assert.ok(flow.innerHTML.includes('3.50'));
});

test('hassPush_dashboardRewritten_averagesRowShowsTheNewValue', async () => {
  const { ctx, hass } = await bootedPanel();
  ctx.panel.hass = push(hass, {});
  const dash = hass.states['sensor.sunsale_dashboard'];
  ctx.panel.hass = push(hass, {
    'sensor.sunsale_dashboard': {
      ...dash, last_updated: 'w2', attributes: { ...dash.attributes, buy_average_eur_kwh: 0.1234 },
    },
  });
  assert.ok(ctx.shadow().averages.innerHTML.includes('0.1234'));
});

test('dashboardWrite_onlyTimestampsChanged_noHistoryFetchAndNoRebuild', async () => {
  const { ctx, hass } = await bootedPanel();
  const fetchesAfterBoot = hass.fetches.length;
  const rebuilds = ctx.charts[0].options.length;
  const dash = hass.states['sensor.sunsale_dashboard'];
  ctx.panel.hass = push(hass, {
    'sensor.sunsale_dashboard': {
      ...dash, last_updated: 'w2',
      attributes: { ...dash.attributes, now_ts: 5000 },
    },
  });
  await fireTimers(ctx);
  assert.equal(hass.fetches.length, fetchesAfterBoot);
  assert.equal(ctx.charts[0].options.length, rebuilds);
});

test('dashboardWrite_nothingChangedButAQuarterHourPassed_chartIsRebuiltAndHistoryFetched', async () => {
  // A prices-only install can publish identical attributes for hours; the now
  // line, bill line and SoC history still have to move.
  const { ctx, hass } = await bootedPanel();
  const fetchesAfterBoot = hass.fetches.length;
  const rebuilds = ctx.charts[0].options.length;
  const dash = hass.states['sensor.sunsale_dashboard'];
  const quarterHourMs = 15 * 60 * 1000;
  ctx.panel.hass = push(hass, {
    'sensor.sunsale_dashboard': {
      ...dash, last_updated: 'w2',
      attributes: { ...dash.attributes, now_ts: dash.attributes.now_ts + quarterHourMs },
    },
  });
  await fireTimers(ctx);
  assert.equal(hass.fetches.length, fetchesAfterBoot + 1);
  assert.equal(ctx.charts[0].options.length, rebuilds + 1);
});

test('dashboardWrite_chartInputChanged_historyIsFetchedAndChartRebuilt', async () => {
  const { ctx, hass } = await bootedPanel();
  const fetchesAfterBoot = hass.fetches.length;
  const rebuilds = ctx.charts[0].options.length;
  const dash = hass.states['sensor.sunsale_dashboard'];
  ctx.panel.hass = push(hass, {
    'sensor.sunsale_dashboard': {
      ...dash, last_updated: 'w2',
      attributes: {
        ...dash.attributes,
        forecast_slots: [{ start: todayAt(12, 0).toISOString(), forecast_kwh: 1.5 }],
        observed_power_slots: { consumption: [{ t: todayAt(0, 30).getTime(), kw: 1.2 }] },
      },
    },
  });
  await fireTimers(ctx);
  assert.equal(hass.fetches.length, fetchesAfterBoot + 1);
  assert.equal(ctx.charts[0].options.length, rebuilds + 1);
});

// ── Entity lookup ────────────────────────────────────────────────────────────

test('scheduleDrawer_entityAppearsLater_isFoundWithoutReload', async () => {
  const { ctx, hass } = await bootedPanel();
  ctx.panel.hass = push(hass, {});
  const toggle = ctx.shadow()['schedule-toggle'];
  toggle.handlers.click();
  const drawer = ctx.shadow()['schedule-panel'];
  assert.ok(!drawer.innerHTML.includes('data-eid="switch.sunsale_automation"'));

  ctx.panel.hass = push(hass, { 'switch.sunsale_automation': { state: 'on', attributes: {} } });
  assert.ok(drawer.innerHTML.includes('data-eid="switch.sunsale_automation"'));
});
