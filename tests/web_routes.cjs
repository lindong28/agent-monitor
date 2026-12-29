// Exercise production route initializers with synthetic API data and DOM ports.
// Layout and browser interaction acceptance are separate from this Node fixture.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const createApp = require('../web/app.js');
const createPivot = require('../web/pivot.js');
const root = path.resolve(__dirname, '..');

const pages = new Map([
  ['/', 'index.html'], ['/explore', 'explore.html'], ['/sessions', 'sessions.html'],
  ['/network', 'network.html'], ['/collection', 'collection.html'],
  ['/guide', 'guide.html'], ['/guide/sources', 'guide.html'],
  ['/guide/collection', 'guide-collection.html'], ['/guide/setup', 'guide-setup.html'],
  ['/guide/questions', 'guide-questions.html'],
]);

function element(tag = 'div') {
  const node = {
    tagName: tag.toUpperCase(), children: [], dataset: {}, style: {setProperty() {}},
    listeners: {}, className: '', hidden: false, value: '', textContent: '', innerHTML: '',
    options: [], selectedOptions: [{textContent: 'fixture'}],
    addEventListener(type, listener) { this.listeners[type] = listener; },
    setAttribute(name, value) { this[name] = String(value); },
    getAttribute(name) { return this[name] || null; },
    hasAttribute(name) { return this[name] !== undefined; },
    appendChild(child) { child.parentNode = child.parentElement = this; this.children.push(child); return child; },
    replaceChildren(...children) { this.children = []; children.forEach(child => this.appendChild(child)); },
    remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(child => child !== this); },
    before() {}, focus() {}, contains() { return false; }, closest() { return null; },
    querySelector(selector) { return this.children.find(child => '#' + child.id === selector) || null; },
    querySelectorAll() { return []; },
    checkValidity() { return true; },
    getContext() { return {clearRect() {}}; },
    getBoundingClientRect() { return {height: 0}; },
  };
  node.classList = {add(...values) {node.className += ' ' + values.join(' ');}, toggle() {}};
  Object.defineProperty(node, 'tBodies', {get: () => node.children.filter(child => child.tagName === 'TBODY')});
  return node;
}

function fixture() {
  let active;
  const requests = [], errors = [], charts = [], intervals = new Set(), windowEvents = new Map(), documentEvents = new Map();
  const status = {instance_id: 'fixture-server', syncing: false, machines: [], coverage: {admitted: 0, declared: 0}};
  const overview = {today: {cost_usd: 2}, week: {cost_usd: 3}, range: {cost_usd: 4},
    cost_over_time: {columns: ['codex', 'claude-code'], rows: [
      {x: '2026-11-17', values: {codex: 2, 'claude-code': null}},
      {x: '2026-11-18', values: {codex: 0, 'claude-code': 3}}]},
    tokens_over_time: {columns: ['codex', 'claude-code'], rows: [
      {x: '2026-11-17', values: {codex: 1600, 'claude-code': 800}},
      {x: '2026-11-18', values: {codex: 0, 'claude-code': 2400}}]},
    top_projects_week: [], model_mix_month: [],
    rate_limits: {}, sync: status};
  const payloads = {
    '/api/runtime-context': {statistics_source: 'local'},
    '/api/codex-accounts': {accounts: []},
    '/api/timezone': {timezone: 'UTC'}, '/api/overview': overview,
    '/api/collection': {sync: status, rate_limits: {}}, '/api/cost-diagnostics': {groups: []},
    '/api/sync-status': status, '/api/sessions': {sessions: [], filters: {}},
    '/api/pivot-filters': {}, '/api/pivot': {dimensions: ['day'], rows: []},
    '/api/network': {verdict: 'low', coverage: {missing: []}, public: {}, conclusions: []},
  };
  function addEvent(map, type, listener) {
    if (!map.has(type)) map.set(type, new Set());
    map.get(type).add(listener);
  }
  function page(html) {
    const nodes = new Map(), main = element('main');
    // IDs are read from the actual served HTML, so missing page controls fail.
    for (const match of html.matchAll(/<([\w-]+)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
      const node = element(match[1]);
      node.id = match[3];
      node.value = match[2].match(/\bvalue="([^"]*)"/)?.[1] || '';
      node.href = match[2].match(/\bhref="([^"]*)"/)?.[1];
      node.hidden = /\bhidden\b/.test(match[2]);
      for (const attr of match[2].matchAll(/data-([\w-]+)="([^"]*)"/g)) {
        node.dataset[attr[1].replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = attr[2];
      }
      if (/\bdata-preserve-range\b/.test(match[2])) node.dataset.preserveRange = '';
      node.parentElement = main;
      node.before = child => {
        if (!child.id) return;
        nodes.set('#' + child.id, child);
        child.remove = () => nodes.delete('#' + child.id);
      };
      nodes.set('#' + node.id, node);
    }
    if (nodes.has('#pivot-chart')) {
      const box = element();
      box.className = 'chart-box';
      box.appendChild(nodes.get('#pivot-chart'));
      nodes.get('#pivot-chart').closest = selector => selector === '.chart-box' ? box : null;
    }
    if (nodes.has('#range')) nodes.get('#range').value = '30d';
    if (nodes.has('#sort')) nodes.get('#sort').value = 'time';
    main.replaceWith = next => { active = next.page; };
    main.insertAdjacentHTML = (_, text) => errors.push(text);
    main.page = {nodes, main};
    return main.page;
  }
  const document = {
    readyState: 'loading', hidden: false, title: '', documentElement: {dataset: {}},
    addEventListener: (type, listener) => addEvent(documentEvents, type, listener),
    removeEventListener: (type, listener) => documentEvents.get(type)?.delete(listener),
    createElement: element, createTextNode: text => Object.assign(element('#text'), {textContent: text}),
    querySelector: selector => selector === 'main' ? active.main : active.nodes.get(selector) || null,
    querySelectorAll: selector => selector === '[data-filter-control]'
      ? [...active.nodes.values()].filter(node => node.dataset.filterControl)
      : selector === '[data-preserve-range]' ? [...active.nodes.values()].filter(node => Object.hasOwn(node.dataset, 'preserveRange'))
      : selector === '[data-trend-metric]' ? [...active.nodes.values()].filter(node => node.dataset.trendMetric) : [],
  };
  const window = {
    location: new URL('http://fixture/'),
    history: {
      pushState(_, __, url) { window.location = new URL(url, window.location); },
      replaceState(_, __, url) { window.location = new URL(url, window.location); },
    },
    addEventListener: (type, listener) => addEvent(windowEvents, type, listener),
    removeEventListener: (type, listener) => windowEvents.get(type)?.delete(listener),
    setInterval(handler, ms) {const timer = {handler, ms}; intervals.add(timer); return timer;},
    clearInterval(timer) { intervals.delete(timer); }, scrollTo() {},
    Chart: class {
      constructor(canvas, config) { this.config = config; this.destroyed = 0; charts.push(this); }
      destroy() { this.destroyed += 1; }
    },
  };
  async function fetch(raw) {
    const url = new URL(raw, window.location);
    requests.push(url);
    if (pages.has(url.pathname)) return {ok: true, text: async () => fs.readFileSync(path.join(root, 'web', pages.get(url.pathname)), 'utf8')};
    assert(Object.hasOwn(payloads, url.pathname), `unexpected API request: ${url.pathname}`);
    const value = typeof payloads[url.pathname] === 'function' ? await payloads[url.pathname](url) : payloads[url.pathname];
    return {ok: true, json: async () => value};
  }
  class DOMParser {
    parseFromString(html) { const next = page(html); return {title: 'fixture page', querySelector: selector => selector === 'main' ? next.main : null}; }
  }
  active = page(fs.readFileSync(path.join(root, 'web/index.html'), 'utf8'));
  return {window, document, fetch, DOMParser, requests, errors, charts, intervals, windowEvents, documentEvents, payloads, overview};
}

// Read production outputs, never function bodies: the same tests tolerate local
// names/control-flow refactors but reject changes in requests and rendered data.
async function checkPivotBehavior(env, ui, enter) {
  const filters = {
    agent: 'codex', project: '/work/team/alpha & <demo>', model: 'model-a', machine: 'mac-one',
  };
  const alternatives = {agent: 'claude', project: '/work/other/beta', model: 'model-b', machine: 'mac-two'};
  env.payloads['/api/pivot-filters'] = Object.fromEntries(
    Object.keys(filters).map(name => [name, [filters[name], alternatives[name]]])
  );
  const request = () => env.requests.filter(url => url.pathname === '/api/pivot').at(-1);
  const assertFilters = expected => {
    for (const name of Object.keys(filters)) {
      assert.equal(ui.qs(`#${name}-filter`).value, expected[name] || '', `${name}: selected control`);
      assert.deepEqual(env.window.location.searchParams.getAll(name), expected[name] ? [expected[name]] : [], `${name}: URL`);
      assert.deepEqual(request().searchParams.getAll(name), expected[name] ? [expected[name]] : [], `${name}: API`);
    }
  };
  const initial = new URLSearchParams({range: 'custom', start: '2026-10-01', end: '2026-10-02', group_by: 'day,project', metric: 'total', ...filters});
  await enter('/explore?' + initial);
  assertFilters(filters);
  for (const [name, value] of Object.entries({range: 'custom', start: '2026-10-01', end: '2026-10-02', group_by: 'day,project', metric: 'total'})) {
    assert.equal(request().searchParams.get(name), value);
  }
  const selected = {...filters};
  for (const name of Object.keys(filters)) {
    ui.qs(`#${name}-filter`).value = alternatives[name];
    selected[name] = alternatives[name];
    const beforeChange = env.requests.length;
    await ui.qs(`#${name}-filter`).listeners.change();
    assert(env.requests.slice(beforeChange).some(url => url.pathname === '/api/pivot'));
    assertFilters(selected);
  }
  for (const name of Object.keys(filters)) {
    ui.qs(`#${name}-filter`).value = '';
    delete selected[name];
    await ui.qs(`#${name}-filter`).listeners.change();
    assertFilters(selected);
  }

  const rows = [
    {key: ['2026-10-01', filters.project], value: 12},
    {key: ['2026-10-02', filters.project], value: 34},
    {key: ['2026-10-01', alternatives.project], value: 7},
  ];
  env.payloads['/api/pivot'] = {dimensions: ['day', 'project'], rows};
  await enter('/explore?group_by=day,project&metric=total');
  const chart = env.window.ttWebCharts.pivot.config;
  assert.deepEqual(chart.data.datasets.map(dataset => dataset.label), ['会话目录：team/alpha & <demo>', '会话目录：other/beta']);
  assert.deepEqual(chart.data.datasets.map(dataset => dataset.fullLabel), [filters.project, alternatives.project].map(project => '会话目录：' + project));
  const tooltip = chart.options.plugins.tooltip.callbacks;
  assert.equal(tooltip.title([{dataIndex: 0}]), '2026-10-01');
  assert(tooltip.label({dataset: chart.data.datasets[0], raw: 12, dataIndex: 0}).includes(filters.project));
  // Exercise project labels on the horizontal/vertical axis as well as series.
  const pivot = env.window.AgentMonitorPivot;
  const projects = {dimensions: ['project'], rows: [
    {key: [filters.project], value: 12}, {key: ['relative-name'], value: 3},
  ]};
  pivot.renderChart(pivot.chartData(projects, 'total'), 'project', 'total');
  const projectChart = env.window.ttWebCharts.pivot.config;
  assert.deepEqual(projectChart.data.labels, ['team/alpha & <demo>', 'relative-name']);
  assert.equal(projectChart.options.plugins.tooltip.callbacks.title([{dataIndex: 0}]), filters.project);
  assert.equal(projectChart.options.plugins.tooltip.callbacks.title([{dataIndex: 1}]), 'relative-name');

  for (const [dimension, label] of [['day', '每日明细'], ['week', '每周明细'], ['month', '每月明细']]) {
    env.payloads['/api/pivot'] = {dimensions: [dimension, 'project'], rows};
    await enter(`/explore?group_by=${dimension},project&metric=total`);
    const html = ui.qs('#group-ranking').innerHTML;
    const details = [...html.matchAll(/<details\b[^>]*>([\s\S]*?)<\/details>/g)].map(match => match[1]);
    assert.equal(details.length, 2, `${dimension}: one disclosure per group`);
    assert(details[0].includes(`<summary>${label} · 2 期</summary>`));
    assert(details[1].includes(`<summary>${label} · 1 期</summary>`));
    const periods = [...details[0].matchAll(/<div class="ranking-period"><span>([^<]+)<\/span><span class="reading-amount">([^<]+)<\/span><\/div>/g)];
    assert.deepEqual(periods.map(match => match.slice(1)), [['2026-10-01', '12'], ['2026-10-02', '34']]);
    assert(html.includes('/work/team/alpha &amp; &lt;demo&gt;'), 'ranking must retain and escape the full project name');
    assert.equal(ui.qs('#ranking-count').textContent, '2 个组合');
  }
  env.payloads['/api/pivot'] = projects;
  await enter('/explore?group_by=project&metric=total');
  assert(!ui.qs('#group-ranking').innerHTML.includes('<details'), 'no time dimension means no period disclosure');

  const report = '/explore?range=custom&start=2026-09-29&end=2026-09-29&group_by=project&metric=cost&machine=B&agent=codex';
  env.payloads['/api/pivot'] = {dimensions: ['project'], rows: [
    {key: [filters.project], value: 47.608798, cost_coverage: {known: 3, unknown: 0}},
    {key: ['unpriced'], value: null, cost_coverage: {known: 0, unknown: 2}},
  ]};
  await enter(report);
  const ranking = ui.qs('#group-ranking').innerHTML;
  assert.equal(ui.qs('#ranking-data').open, true);
  assert(ranking.includes('$47.6088'));
  assert.equal(ranking.split('无已知金额').length - 1, 1, 'one unknown project has one missing-amount label');
  const drill = new URL(ranking.match(/href="([^"]+)"/)[1].replaceAll('&amp;', '&'), env.window.location.origin);
  assert.equal(drill.searchParams.get('project'), filters.project);
  assert.equal(drill.searchParams.get('return'), report);

  // Refresh in place, so stale charts/data cannot hide behind a route teardown.
  env.payloads['/api/pivot'] = {dimensions: ['day', 'project'], rows};
  await enter('/explore?group_by=day,project&metric=total');
  const previous = env.window.ttWebCharts.pivot;
  env.payloads['/api/pivot'] = {dimensions: ['day', 'project'], rows: []};
  ui.qs('#metric').value = 'cache_read';
  ui.qs('#metric').selectedOptions = [{textContent: '缓存读取'}];
  const changingMetric = ui.qs('#metric').listeners.change();
  assert.equal(ui.qs('#ranking-panel').hidden, true, 'old drill-down must disappear before the next request resolves');
  assert.equal(ui.qs('#pivot-panel').hidden, true, 'old chart belongs to the previous selection');
  assert(ui.qs('#query-summary').textContent.includes('缓存读取'));
  await changingMetric;
  assert.equal(ui.qs('#ranking-panel').hidden, false);
  assert.equal(previous.destroyed, 1);
  assert.equal(env.window.ttWebCharts.pivot, undefined);
  const canvas = ui.qs('#pivot-chart'), empty = canvas.closest('.chart-box').querySelector('#pivot-chart-empty');
  assert.equal(canvas.hidden, true);
  assert.equal(empty.hidden, false);
  assert.equal(empty.textContent, '当前范围内无记录，请检查日期与筛选条件。');
  assert.equal(ui.qs('#pivot-status').textContent, '当前日期与筛选范围内无记录');
  assert.equal(ui.qs('#group-ranking').innerHTML, '<li class="empty-state">当前范围内无记录，请检查日期与筛选条件。</li>');
  assert.equal(ui.qs('#ranking-count').textContent, '0 个组合');
  env.payloads['/api/pivot'] = {dimensions: ['day', 'project'], rows: [],
    cost_coverage: {known: 0, unknown: 0}, excluded_rollup_dates: ['2026-07-17']};
  ui.qs('#metric').value = 'cost';
  await ui.qs('#metric').listeners.change();
  assert.match(ui.qs('#pivot-status').textContent, /无可计入的已知金额.*2026-07-17/);
  assert.match(empty.textContent, /排除受影响的历史汇总后/);
  assert.match(ui.qs('#group-ranking').innerHTML, /排除受影响的历史汇总后/);
  env.payloads['/api/pivot'] = {dimensions: ['day', 'project'], rows};
  await ui.qs('#metric').listeners.change();
  assert.equal(canvas.hidden, false);
  assert.equal(empty.hidden, true);
  assert.equal(ui.qs('#ranking-count').textContent, '2 个组合');
  console.log('pivot: 4 filters x 3 states; project labels on series/axis; 3 period dimensions + no-time; populated/empty/populated refresh');
}

function checkQuotaDeparture(destinationPath, expectedHash, credits = true) {
  const env = fixture();
  const ui = createApp(env);
  ui.initClientNavigation();
  Object.assign(ui.quotaFilter, {provider: 'codex', search: 'fixture', window: 'seven_day', sort: 'remaining_desc', credits});
  const explorer = ui.qs('#quota-explorer');
  env.window.innerHeight = 900;
  explorer.closest = () => ({getBoundingClientRect: () => ({top: -180, bottom: 400})});
  explorer.getBoundingClientRect = () => ({top: -100});
  const link = element('a');
  link.href = destinationPath;
  const target = {closest: selector => selector === 'a[href]' ? link : null};
  for (const listener of env.documentEvents.get('click')) listener({button: 0, target});
  const destination = new URL(link.href, env.window.location);
  assert.equal(destination.hash, expectedHash);
  const back = new URL(destination.searchParams.get('return'), env.window.location);
  assert.equal(back.searchParams.get('quota_search'), 'fixture');
  assert.equal(back.searchParams.get('quota_provider'), 'codex');
  assert.equal(back.searchParams.get('quota_sort'), 'remaining_desc');
  assert.equal(back.searchParams.get('quota_credits'), credits ? '1' : '0');
  assert.equal(back.searchParams.get('quota_offset'), '100');
  assert.equal(back.hash, '#quota-explorer');
  assert.equal(env.window.location.href, back.href, 'browser Back must restore the same comparison');
}

function overviewWithDeadlines() {
  const env = fixture();
  Object.assign(globalThis, {window: env.window, document: env.document, Chart: env.window.Chart});
  const timers = new Set();
  env.window.setTimeout = callback => { timers.add(callback); return callback; };
  env.window.clearTimeout = callback => timers.delete(callback);
  return {env, ui: createApp(env), timers};
}

async function checkOverviewRecovery() {
  const flush = () => new Promise(resolve => setImmediate(resolve));
  for (const [before, after] of [['30d', '7d'], ['7d', '30d']]) {
    const env = fixture();
    Object.assign(globalThis, {window: env.window, document: env.document, Chart: env.window.Chart});
    const ui = createApp(env);
    const select = ui.qs('#range');
    select.value = before;
    const requests = [];
    env.payloads['/api/overview'] = url => new Promise((resolve, reject) => {
      requests.push({range: url.searchParams.get('range'), resolve, reject});
    });
    const original = ui.initOverview();
    await flush();
    select.value = after;
    select.listeners.change();
    await flush();
    assert.deepEqual(requests.map(row => row.range), [before, after]);
    requests[1].reject(new Error('current failure'));
    await flush();
    requests[0].resolve(env.overview);
    await original;
    assert.match(ui.qs('#overview-load-error').textContent, /current failure/);
    const [cost, token] = ui.qsa('[data-trend-metric]');
    for (const button of [cost, token]) {
      button.listeners.click();
      assert.equal(button['aria-pressed'], 'true');
      assert.equal(ui.qs('#trend-token-note').hidden, button !== token);
      assert.equal(ui.qs('#trend-cost-notes').hidden, button === token);
      assert.equal(new URL(ui.qs('#cost-over-time-link').href, env.window.location).searchParams.get('metric'),
        button.dataset.trendMetric);
    }
    assert.equal(ui.qs('#range-cost').textContent, '—');
    assert.equal(ui.qs('#daily-cost-data').hidden, true);
    const again = [...env.intervals][0].handler();
    await flush();
    requests[2].resolve(env.overview);
    await again;
    assert.equal(ui.qs('#overview-load-error'), null);
    assert.equal(ui.qs('#range-cost').textContent, '$4.00');
    assert.equal(ui.qs('#daily-cost-data').hidden, false);
    select.value = before;
    select.listeners.change();
    assert.equal(ui.qs('#range-cost').textContent, '—', 'no previous value beside a new selection');
    assert.equal(ui.qs('#daily-cost-plot').hidden, true);
    select.value = after;
    select.listeners.change();
    await flush();
    requests[4].resolve({...env.overview, range: {cost_usd: 8}});
    await flush();
    requests[3].reject(new Error('old failure'));
    await flush();
    assert.equal(ui.qs('#overview-load-error'), null);
    assert.equal(ui.qs('#range-cost').textContent, '$8.00');
  }

  await checkPassiveReadDeadlines(flush);
  await checkQuotaDeadline(flush);
  await checkContextRetry(flush);
  await checkOverviewDependencies(flush);
}

async function checkPassiveReadDeadlines(flush) {
  // The 30s poll may fire just before the equally long passive-read deadline.
  for (const pollFirst of [true, false]) {
    const {env, ui, timers} = overviewWithDeadlines();
    const profiles = [];
    env.payloads['/api/codex-accounts'] = () => new Promise(resolve => profiles.push(resolve));
    env.payloads['/api/runtime-context'] = () => new Promise(() => {});
    await ui.initOverview();
    await flush();
    const firstDeadlines = [...timers];
    const poll = [...env.intervals][0].handler;
    env.overview.range = {cost_usd: 11};
    if (pollFirst) await poll();
    for (const expire of firstDeadlines) expire();
    await flush();
    assert.match(ui.qs('#quota-profile-status').textContent, /未取得/, 'a background poll cannot hide the profile timeout');
    assert.match(ui.qs('#client-quota-status').textContent, /未更新/);
    assert.equal(profiles.length, 1);
    env.payloads['/api/runtime-context'] = {statistics_source: 'local'};
    if (pollFirst) assert.equal(ui.qs('#range-cost').textContent, '$11.00');
    await poll();
    assert.equal(profiles.length, 2);
    profiles[1]({accounts: []});
    await flush();
    assert.equal(ui.qs('#quota-profile-status').textContent, '');
    profiles[0]({accounts: []});
    await flush();
    assert.equal(ui.qs('#range-cost').textContent, '$11.00');
    assert(!env.requests.some(url => url.pathname === '/api/refresh'));
  }
}

async function checkQuotaDeadline(flush) {
  // A new statistics read can start before the old quota deadline but finish
  // after it. Keep the outcome attached to the last accepted source.
  for (const retained of [false, true]) {
    const {env, ui, timers} = overviewWithDeadlines();
    const {rate_limits, ...statistics} = env.overview;
    const quotas = [];
    let stats = () => statistics;
    env.payloads['/api/overview'] = url => url.searchParams.get('scope') === 'statistics'
      ? stats() : new Promise(resolve => quotas.push(resolve));
    await ui.initOverview();
    const poll = [...env.intervals][0].handler;
    const notice = ui.qs('#overview-quota-status');
    if (retained) {
      quotas.shift()({sync: statistics.sync, rate_limits});
      await flush();
      await poll();
    }
    await flush();
    const pending = [...timers];
    let complete;
    stats = () => new Promise(resolve => { complete = resolve; });
    const polling = poll();
    await flush();
    for (const expire of pending) expire();
    await flush();
    assert.match(notice.textContent, /超时/, 'a statistics read has not yet replaced the quota source');
    assert.equal(ui.qs('#quota-snapshot').hidden, !retained);
    complete(statistics);
    await polling;
    assert.match(notice.textContent, /超时/, 'starting the retry is not a successful read');
    quotas.shift()({sync: statistics.sync, rate_limits});
    await flush();
    assert.match(notice.textContent, /超时/);
    const other = {...statistics, sync: {...statistics.sync, instance_id: 'different'}};
    stats = () => other;
    await poll();
    assert.doesNotMatch(notice.textContent, /超时/);
    assert.equal(ui.qs('#quota-snapshot').hidden, true);
    quotas.shift()({sync: statistics.sync, rate_limits});
    await flush();
    assert.equal(ui.qs('#quota-snapshot').hidden, true);
    quotas.shift()({sync: other.sync, rate_limits});
    await flush();
    assert.equal(notice.hidden, true);
    assert.equal(ui.qs('#quota-snapshot').hidden, false);

    // A failed statistics refresh leaves the last accepted source in place.
    await poll();
    stats = () => { throw new Error('statistics unavailable'); };
    await poll();
    const updated = {...rate_limits};
    quotas.shift()({sync: other.sync, rate_limits: updated});
    await flush();
    assert.equal(ui.quotaSnapshot(), updated);
    assert.match(ui.qs('#overview-load-error').textContent, /statistics unavailable/);
  }
  // A service can publish a new generation before each passive quota deadline.
  for (const pollFirst of [true, false]) {
    const {env, ui, timers} = overviewWithDeadlines();
    const {rate_limits, ...base} = env.overview;
    const balance = [];
    let version = 0;
    const snapshot = () => ({...base.sync, machines: [
      {name: 'workstation', admitted: true, generation_id: String(version)}
    ], coverage: {declared: 1, admitted: 1}});
    env.payloads['/api/overview'] = url => url.searchParams.get('scope') === 'statistics'
      ? {...base, sync: snapshot(), range: {cost_usd: version + 4}}
      : new Promise(resolve => balance.push(resolve));
    await ui.initOverview();
    await flush();
    const poll = [...env.intervals][0].handler;
    const notice = ui.qs('#overview-quota-status');
    const readings = [];
    for (let round = 1; round <= 3; round++) {
      version = round;
      const expiring = [...timers];
      if (pollFirst) await poll();
      for (const expire of expiring) expire();
      await flush();
      if (!pollFirst) await poll();
      await flush();
      assert.equal(ui.qs('#range-cost').textContent, '$' + (version + 4) + '.00');
      assert.equal(ui.qs('#quota-snapshot').hidden, true);
      readings.push(notice.textContent);
    }
    assert.ok(readings.every(s => s.includes('失败')), 'repeated publications must not hide a stuck quota');
    assert.ok(readings.every(s => !s.includes('保留上次读数')));
    balance.at(-1)({sync: snapshot(), rate_limits});
    await flush();
    assert.equal(notice.hidden, true);
    assert.equal(ui.qs('#quota-snapshot').hidden, false);
  }
  // Late failures cannot cross a successful read or a service change.
  for (const replaceService of [false, true]) {
    const {env, ui} = overviewWithDeadlines();
    const {rate_limits, ...base} = env.overview;
    const balance = [];
    let sync = base.sync;
    env.payloads['/api/overview'] = url => url.searchParams.get('scope') === 'statistics'
      ? {...base, sync} : new Promise((resolve, reject) => balance.push({resolve, reject}));
    await ui.initOverview();
    await flush();
    const poll = [...env.intervals][0].handler;
    const notice = ui.qs('#overview-quota-status');
    sync = {...sync, machines: [{name: 'workstation', admitted: true, generation_id: 'new'}]};
    if (replaceService) sync.instance_id = 'another-service';
    await poll();
    await flush();
    if (!replaceService) {
      balance[1].resolve({sync, rate_limits});
      await flush();
      await poll();
      await flush();
    }
    const expected = notice.textContent;
    balance[0].reject(new Error('old failure'));
    await flush();
    assert.equal(notice.textContent, expected);
    assert.doesNotMatch(notice.textContent, /old failure|失败/);
  }
  await checkConfirmedRemoval(flush);
}

async function checkConfirmedRemoval(flush) {
  for (const path of ['failed-poll', 'overlapping-poll', 'combined', 'late-error']) {
    const {env, ui} = overviewWithDeadlines();
    const past = {account_id: 'removed', presence: 'remembered', updated_at: '2026-11-10T12:00:00Z'};
    const before = {claude: {accounts: [past]}};
    env.overview.rate_limits = before;
    await ui.initOverview();
    const {rate_limits, ...statistics} = env.overview;
    const poll = [...env.intervals][0].handler;
    const reads = [];
    let stats = () => statistics;
    env.payloads['/api/overview'] = url => url.searchParams.get('scope') === 'statistics'
      ? stats() : new Promise(resolve => reads.push(resolve));
    let finish;
    if (path === 'combined') stats = () => new Promise(resolve => { finish = resolve; });
    const prior = poll();
    await flush();
    if (path === 'failed-poll') {
      stats = () => { throw new Error('statistics unavailable'); };
      await poll();
    }
    assert.equal(ui.quotaSnapshot(), before);
    ui.removeRenderedAccount('claude', past.account_id, past.updated_at);
    const after = ui.quotaSnapshot();
    assert.deepEqual(after.claude.accounts, []);
    if (path === 'overlapping-poll') await poll();
    if (path === 'combined') finish(env.overview);
    else if (path === 'late-error') reads.shift()(Promise.reject(new Error('removed history')));
    else reads.shift()({sync: statistics.sync, rate_limits: before});
    await prior;
    await flush();
    assert.equal(ui.quotaSnapshot(), after, 'a delayed read cannot undo a confirmed removal');
    if (path === 'late-error') {
      assert.doesNotMatch(ui.qs('#overview-quota-status').textContent, /失败|removed history/);
      await poll();
    }
    if (path === 'failed-poll') {
      assert.match(ui.qs('#overview-load-error').textContent, /statistics unavailable/);
      stats = () => statistics;
      await poll();
    }
    const current = {claude: {accounts: []}};
    assert.equal(reads.length, 1);
    reads.shift()({sync: statistics.sync, rate_limits: current});
    await flush();
    assert.equal(ui.quotaSnapshot(), current);
  }
}

async function checkContextRetry(flush) {
  const {env, ui, timers} = overviewWithDeadlines();
  env.payloads['/api/runtime-context'] = () => new Promise(() => {});
  await ui.initOverview();
  await flush();
  const poll = [...env.intervals][0].handler;
  const notice = ui.qs('#overview-context-status');
  for (const expire of [...timers]) expire();
  await flush();
  assert.match(notice.textContent, /位置/);
  await poll();
  assert.match(notice.textContent, /位置/, 'a pending retry has not confirmed the location');
  assert.doesNotMatch(notice.textContent, /时区/);
  for (const expire of [...timers]) expire();
  await flush();
  env.payloads['/api/runtime-context'] = {statistics_source: 'local'};
  await poll();
  await flush();
  assert.equal(notice.hidden, true);
}

async function checkOverviewDependencies(flush) {
  const {env, ui, timers} = overviewWithDeadlines();
  const expire = async () => { for (const callback of [...timers]) callback(); await flush(); };
  const hang = () => new Promise(() => {});
  const originalFetch = env.fetch;
  let blockBody = true;
  env.fetch = async (url, options) => {
    const response = await originalFetch(url, options);
    if (blockBody && url.pathname === '/api/timezone') response.json = hang;
    return response;
  };
  env.payloads['/api/runtime-context'] = hang;
  const {rate_limits, ...base} = env.overview;
  const sync = {...base.sync, coverage: {admitted: 2, declared: 2}, machines: [
    {name: 'north', admitted: true, generation_id: 'a', last_attempt_outcome: 'collector_busy',
      statistics: {observed_at: '2026-11-18T10:00:00Z'}},
    {name: 'south', admitted: true, generation_id: 'b'}]};
  const statistics = {...base, sync};
  let quota = hang;
  env.payloads['/api/overview'] = url => {
    const scope = url.searchParams.get('scope');
    if (scope === 'statistics') return statistics;
    assert.equal(scope, 'quota');
    assert.equal(url.searchParams.get('sync'), '0');
    return quota();
  };
  const initial = ui.initOverview();
  await flush();
  assert.equal(ui.qs('#range-cost').textContent, '$4.00', 'hanging support reads must not delay statistics');
  assert.match(ui.qs('#spend-coverage').textContent, /north.*2026/);
  assert.match(ui.qs('#overview-context-status').textContent, /时区/);
  const displayedTime = ui.qs('#overview-source-time').textContent;
  assert.match(displayedTime, /north.*2026/);
  ui.renderSyncStatus({...sync, machines: [{name: 'other', admitted: true, generation_id: 'c'}]});
  assert.equal(ui.qs('#overview-source-time').textContent, displayedTime, 'live progress is not snapshot time');
  assert.match(ui.qs('#spend-coverage').textContent, /north.*2026/);
  await expire();
  await initial;
  assert.match(ui.qs('#overview-context-status').textContent, /位置.*时区/);
  assert.match(ui.qs('#overview-quota-status').textContent, /失败/);
  assert.equal(ui.qs('#overview-quota-status').textContent.split('自动重试').length, 2);
  assert.equal(ui.qs('#quota-snapshot').hidden, true);
  const reload = [...env.intervals][0].handler;
  blockBody = false;
  env.payloads['/api/runtime-context'] = {statistics_source: 'hub', hub_url: 'http://hub.test'};
  quota = () => ({rate_limits, sync: {...sync, machines: [...sync.machines].reverse()}});
  await reload();
  await flush();
  assert.equal(ui.hubUrl(), 'http://hub.test');
  env.payloads['/api/health'] = {instance_id: 'local-client', stale: false};
  const previousPolls = env.requests.filter(url => url.pathname === '/api/sync-status').length;
  await ui.pollFreshness();
  await ui.pollFreshness();
  assert.equal(env.requests.filter(url => url.pathname === '/api/sync-status').length, previousPolls,
    'the Hub identifier is not the local client process');
  assert.equal(ui.qs('#overview-context-status').hidden, true);
  assert.equal(ui.qs('#overview-quota-status').hidden, true);
  assert.equal(ui.qs('#quota-snapshot').hidden, false);
  assert.equal(env.requests.filter(url => url.pathname === '/api/timezone').length, 2);
  const prior = sync.machines;
  statistics.sync = {...sync, machines: [{...prior[0], generation_id: 'c'}, prior[1]]};
  statistics.range = {cost_usd: 9};
  await reload();
  await flush();
  assert.equal(ui.qs('#range-cost').textContent, '$9.00');
  assert.equal(ui.qs('#quota-snapshot').hidden, true);
  assert.match(ui.qs('#overview-quota-status').textContent, /未对齐/);
  quota = () => ({rate_limits, sync: statistics.sync});
  await reload();
  await flush();
  assert.equal(ui.qs('#quota-snapshot').hidden, false);
  const saved = env.payloads['/api/overview'];
  env.payloads['/api/overview'] = hang;
  const stalled = reload();
  await flush();
  await expire();
  await stalled;
  assert.match(ui.qs('#overview-load-error').textContent, /超时/);
  env.payloads['/api/overview'] = saved;
  await reload();
  await flush();
  assert.equal(ui.qs('#overview-load-error'), null);
  assert.equal(timers.size, 0);
  env.payloads['/api/sync-status'] = hang;
  const status = ui.api('/api/sync-status');
  await flush();
  const deadline = assert.rejects(status, error => /超时/.test(error.message) && !/自动重试/.test(error.message));
  await expire();
  await deadline;
  assert(!env.requests.some(url => url.pathname === '/api/refresh' || url.searchParams.has('force')));
  console.log('overview: delayed reads, superseded ranges, dependency recovery and generation changes');
}

async function checkOverviewProgress() {
  const env = fixture();
  Object.assign(globalThis, {window: env.window, document: env.document, Chart: env.window.Chart});
  const ui = createApp(env);
  const flush = () => new Promise(resolve => setImmediate(resolve));
  let resolveZone;
  env.payloads['/api/timezone'] = () => new Promise(resolve => { resolveZone = resolve; });
  const idle = env.overview.sync;
  const busy = {...idle, syncing: true, quota_refresh: {revision: 0}};
  const progressing = {...busy, quota_refresh: {revision: 1, running: true}};
  env.payloads['/api/refresh'] = busy;
  env.payloads['/api/sync-status'] = progressing;
  let progress = idle;
  const {rate_limits, ...statistics} = env.overview;
  env.payloads['/api/overview'] = url => url.searchParams.get('scope') === 'quota'
    ? {sync: progress, rate_limits} : statistics;
  await ui.initOverview();
  await flush();
  assert.equal(ui.quotaSnapshot(), rate_limits);
  // A successful removal replaces the quota snapshot while timezone is pending.
  const remaining = {codex: {accounts: []}};
  ui.renderQuotaAccounts(remaining);
  resolveZone({timezone:'Asia/Singapore'});
  await flush();
  assert.equal(ui.quotaSnapshot(), remaining, 'timezone redraw must use the post-removal snapshot');
  progress = progressing;
  const previous = global.setTimeout;
  const polls = [];
  global.setTimeout = (fn, ms) => ms === 2000 ? polls.push(fn) : previous(fn, ms);
  try {
    await ui.qs('#refresh').listeners.click();
    const receipt = ui.qs('#refresh-status');
    assert.equal(receipt.dataset.pending, 'true');
    polls.shift()();
    await flush();
    assert.equal(receipt.dataset.pending, 'true', 'a quota revision is not a completed statistics refresh');
    assert.match(receipt.textContent, /后台更新中/);
    assert.equal(env.requests.filter(url => url.searchParams.get('scope') === 'statistics').length, 1);
    assert.equal(env.requests.filter(url => url.searchParams.get('scope') === 'quota').length, 2);
    progress = env.payloads['/api/sync-status'] = idle;
    polls.shift()();
    await flush();
    assert.equal(receipt.dataset.pending, undefined);
    assert.match(receipt.textContent, /已结束/);
    assert.equal(env.requests.filter(url => url.pathname === '/api/refresh').length, 1);
  } finally { global.setTimeout = previous; }
}

async function run() {
  await checkOverviewProgress();
  await checkOverviewRecovery();
  checkQuotaDeparture('/accounts#account-query', '#account-query');
  checkQuotaDeparture('/collection#quota-diagnostics', '#quota-diagnostics', false);
  const env = fixture();
  let redirected;
  // Pivot's existing browser DOM references resolve through these ports.
  Object.assign(globalThis, {window: env.window, document: env.document, DOMParser: env.DOMParser, Chart: env.window.Chart});
  const ui = createApp(env);
  env.window.AgentMonitorPivot = createPivot(ui);
  const enter = async (url, push = true) => {
    const previous = ui.pageScope();
    const oldTimers = [...env.intervals], oldCharts = env.charts.slice();
    if (!push) {
      env.window.location = new URL(url, env.window.location);
      env.window.location.replace = value => { redirected = value; };
    }
    assert.equal(await ui.renderRoute(new URL(url, env.window.location), {push}), true, url);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(previous(), false, `${url}: old page scope must expire`);
    for (const timer of oldTimers) assert(!env.intervals.has(timer), `${url}: previous timer survives`);
    for (const chart of oldCharts) assert.equal(chart.destroyed, 1, `${url}: chart cleanup must run once`);
    assert.deepEqual(env.errors, [], `${url}: route initializer failed`);
  };
  await enter('/?range=7d');
  assert.equal(ui.qs('#today-cost').textContent, '$2.00');
  assert.equal(ui.qs('#range-label').textContent, '近 7 天成本');
  assert.equal(env.requests.find(url => url.pathname === '/api/overview').searchParams.get('range'), '7d');
  const trendButtons = ui.qsa('[data-trend-metric]');
  assert.equal(trendButtons.length, 2);
  const [costButton, tokenButton] = trendButtons;
  const requestsBeforeSwitch = env.requests.length;
  assert.match(ui.qs('#daily-cost-chart').getAttribute('aria-label'), /Token/);
  assert.equal(tokenButton['aria-pressed'], 'true');
  assert.equal(costButton['aria-pressed'], 'false');
  let trend = env.window.ttWebCharts.dailyCost.config;
  assert.deepEqual(trend.data.datasets.map(series => series.data), [[1600, 0], [800, 2400]]);
  assert.equal(trend.options.scales.y.ticks.callback(1600), '1.6K');
  assert.equal(trend.options.plugins.tooltip.callbacks.label({dataset: {label: 'Codex'}, raw: 1600}), 'Codex: 1,600 tokens');
  assert.match(ui.qs('#cost-over-time-link').href, /metric=total/);
  assert.equal(ui.qs('#trend-cost-notes').hidden, true);
  assert.equal(ui.qs('#trend-token-note').hidden, false);
  // A new range/refresh must keep the chosen metric and use its new data.
  env.overview.tokens_over_time.rows[0].values.codex = 3200;
  env.overview.today.cost_coverage = {known: 2, unknown: 5};
  env.overview.cost_over_time.rows[0].cost_coverage = {codex: {known: 2, unknown: 5}};
  await [...env.intervals][0].handler();
  assert.equal(ui.qs('#today-pricing').textContent, '历史汇总中 5 条记录未计价');
  assert.equal(ui.qs('#today-pricing').hidden, false);
  assert.equal(env.window.ttWebCharts.dailyCost.config.data.datasets[0].data[0], 3200);
  costButton.listeners.click();
  assert.match(ui.qs('#daily-cost-chart').getAttribute('aria-label'), /成本/);
  assert.equal(costButton['aria-pressed'], 'true');
  assert.equal(tokenButton['aria-pressed'], 'false');
  trend = env.window.ttWebCharts.dailyCost.config;
  assert.deepEqual(trend.data.datasets.map(series => series.data), [[2, 0], [null, 3]]);
  assert.match(trend.options.plugins.tooltip.callbacks.label({
    dataset: {label: 'Codex'}, raw: 2, dataIndex: 0, datasetIndex: 0
  }), /5 条记录未计价/);
  assert.match(trend.options.scales.y.ticks.callback(2), /^\$/);
  assert.equal(ui.qs('#trend-cost-notes').hidden, false);
  assert.match(ui.qs('#cost-over-time-link').href, /metric=cost/);
  tokenButton.listeners.click();
  assert.equal(env.window.ttWebCharts.dailyCost.config.data.datasets[0].data[0], 3200);
  assert.equal(env.requests.length, requestsBeforeSwitch + 2, 'only the periodic overview/account reads may request data');
  assert.equal(env.intervals.size, 1);
  assert.equal([...env.intervals][0].ms, 30000);
  const firstOverviewTimer = [...env.intervals][0];
  const firstCharts = env.charts.slice();
  const returnUrl = '/?range=7d&quota_provider=codex&quota_search=fixture';
  await enter('/collection?range=7d&return=' + encodeURIComponent(returnUrl));
  assert.equal(ui.qs('#collection-return').href, returnUrl);
  for (const id of ['#collection-quota-return', '#collection-known-accounts']) {
    assert.equal(ui.qs(id).href, returnUrl + '#quota-explorer', 'return from diagnostics keeps the active comparison');
  }
  assert.match(ui.qs('#cost-diagnostics-status').textContent, /已留存明细中有 0 条金额未知记录/);
  assert.equal(env.intervals.size, 1);
  const beforeStaleTick = env.requests.length;
  await firstOverviewTimer.handler();
  assert.equal(env.requests.length, beforeStaleTick, 'departed overview timer cannot load');
  await enter(returnUrl, false);
  assert.equal(ui.quotaFilter.provider, 'codex');
  assert.equal(ui.quotaFilter.search, 'fixture');
  assert.equal(ui.quotaFilter.window, 'seven_day');
  assert.equal(ui.quotaFilter.sort, 'reset');
  const tokenHistory = env.overview.tokens_over_time;
  delete env.overview.tokens_over_time;
  await [...env.intervals][0].handler();
  assert.equal(ui.qs('#trend-metric-cost')['aria-pressed'], 'true');
  assert.equal(ui.qs('#trend-metric-total').disabled, true);
  assert.match(ui.qs('#cost-over-time-link').href, /metric=cost/);
  env.overview.tokens_over_time = tokenHistory;
  await [...env.intervals][0].handler();
  assert.equal(ui.qs('#trend-metric-total')['aria-pressed'], 'true');
  assert.equal(ui.qs('#trend-metric-total').disabled, false);
  assert.equal(env.window.ttWebCharts.dailyCost.config.data.datasets[0].data[0], 3200);
  const rangeControl = ui.qs('#range');
  rangeControl.value = 'all';
  rangeControl.listeners.change();
  const trendUrl = () => new URL(ui.qs('#cost-over-time-link').href, env.window.location);
  assert.equal(trendUrl().searchParams.get('range'), 'all', 'drill down must follow the new selection immediately');
  ui.qs('#trend-metric-cost').listeners.click();
  assert.equal(trendUrl().searchParams.get('range'), 'all', 'rendering the last chart must not restore its old range');
  assert.equal(trendUrl().searchParams.get('metric'), 'cost');
  assert.equal(ui.autoTimeDim(trendUrl().searchParams.get('range')), 'month');
  assert.equal(env.intervals.size, 1, 'Back must establish one fresh watcher');
  assert(env.charts.length > firstCharts.length, 'Back recreates chart instances');
  assert.equal(env.windowEvents.get('focus').size, 1);
  assert.equal(env.documentEvents.get('visibilitychange').size, 1);
  const expected = [
    ['/explore', '/api/pivot', '#pivot-status', '当前日期与筛选范围内无记录'],
    ['/sessions', '/api/sessions', '#session-count', '0 个会话'],
    ['/network', '/api/network', '#network-verdict', '未发现已知高风险信号 · 本地规则评估'],
  ];
  for (const [url, endpoint, selector, reading] of expected) {
    const begin = env.requests.length;
    await enter(url);
    if (url === '/network') {
      assert.equal(env.requests.slice(begin).filter(request => request.pathname === endpoint).length, 1, 'empty network entry automatically requests one detection');
      assert(!ui.qs('#process-network'), 'network page is server-only');
    }
    assert(env.requests.slice(begin).some(request => request.pathname === endpoint), `${url}: route did not call its API`);
    assert.equal(ui.qs(selector).textContent, reading, `${url}: route did not render`);
  }
  await enter('/sessions?range=30d&q=missing');
  assert.equal(ui.qs('#session-search').value, 'missing');
  assert.match(ui.qs('#session-count').textContent, /0.*匹配/);
  assert.equal(env.requests.filter(url=>url.pathname === '/api/sessions').at(-1).searchParams.has('q'), false);
  const beforeSearch = env.requests.length;
  ui.qs('#session-search').value = '';
  ui.qs('#session-search').listeners.input();
  assert.equal(new URL(env.window.location).searchParams.has('q'), false);
  assert.equal(env.requests.length, beforeSearch, 'searching loaded data does not issue API requests');
  assert.equal(ui.qs('#session-search').disabled, false, 'empty results can still be cleared');
  await checkPivotBehavior(env, ui, enter);
  for (const url of ['/guide/sources', '/guide/collection', '/guide/setup', '/guide/questions']) {
    const begin = env.requests.length;
    await enter(url);
    assert.deepEqual(env.requests.slice(begin).map(request => request.pathname),
      url === '/guide/collection' ? [url, '/api/sync-status'] : [url], 'only the collection guide reads status');
  }
  // Legacy route must still invoke its redirect initializer.
  await enter('/guide?range=90d', false);
  assert.equal(redirected, '/guide/sources?range=90d');
  // A response from the departed page must not render into shared element IDs.
  function hold(endpoint) {
    let release, arrived;
    const response = new Promise(resolve => { release = resolve; });
    const requested = new Promise(resolve => { arrived = resolve; });
    const original = env.payloads[endpoint];
    env.payloads[endpoint] = () => { arrived(); return response; };
    return {release, requested, restore() {env.payloads[endpoint] = original;}, original};
  }
  const lateOverview = hold('/api/overview');
  const loadingOverview = ui.renderRoute(new URL('/?range=90d', env.window.location), {push: true});
  await lateOverview.requested;
  await enter('/collection?range=90d');
  for (const id of ['#collection-quota-return', '#collection-known-accounts']) {
    assert.equal(ui.qs(id).href, '/#quota-explorer', 'direct visits start a fresh quota comparison');
  }
  lateOverview.restore();
  lateOverview.release({...env.overview, sync: {polling_error: 'departed overview', machines: []}});
  await loadingOverview;
  assert.equal(ui.qs('#sync-summary').textContent, '未取得机器记录');
  assert.equal(ui.qs('#today-cost'), null);
  const lateCollection = hold('/api/collection');
  const loadingCollection = ui.renderRoute(new URL('/collection?range=30d', env.window.location), {push: true});
  await lateCollection.requested;
  await enter('/?range=30d');
  lateCollection.restore();
  lateCollection.release({rate_limits: {}, sync: {machines: [{name: 'departed', admitted: true, stale: true}]}});
  await loadingCollection;
  assert.equal(ui.qs('#today-cost').textContent, '$2.00');
  assert.equal(ui.qs('#spend-coverage').hidden, true);
  assert.equal(ui.qs('#spend-coverage').textContent, '');
  assert.deepEqual(env.errors, []);
  for (const url of ['/not-a-route', 'http://other/collection', '/collection#cost-diagnostics']) {
    const begin = env.requests.length, scope = ui.pageScope();
    assert.equal(await ui.renderRoute(new URL(url, env.window.location), {push: true}), false);
    assert.equal(env.requests.length, begin);
    assert.equal(scope(), true, 'unhandled navigation must retain current page');
  }
  // Positive control: a missing public route handler must be observable as a
  // failed page, even though the navigation was already claimed by the shell.
  const pivot = env.window.AgentMonitorPivot, report = console.error;
  env.window.AgentMonitorPivot = {};
  try {
    console.error = () => {};
    await ui.renderRoute(new URL('/explore', env.window.location), {push: true});
    assert.equal(env.errors.length, 1);
    assert.match(env.errors[0], /页面未能完整加载/);
  } finally {
    env.window.AgentMonitorPivot = pivot;
    console.error = report;
  }
  ui.endPageLifetime();
  assert.equal(env.intervals.size, 0);
  assert.equal(env.windowEvents.get('focus').size, 0);
  assert.equal(env.documentEvents.get('visibilitychange').size, 0);
  console.log('routes: 10 paths; overview/collection reentry and 2 late responses; rejected targets: 3; 30s watchers and chart cleanup; missing-handler control: detected');
}

run().catch(error => {console.error(error); process.exitCode = 1;});
