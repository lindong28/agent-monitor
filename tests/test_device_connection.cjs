const {test, afterEach} = require('node:test');
const assert = require('node:assert/strict');
const {setImmediate: nextTurn} = require('node:timers');
const {init} = require('../web/codex-accounts.js');

const globalNames = ['window', 'document', 'location', 'fetch', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'];
const originals = Object.fromEntries(globalNames.map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]));
afterEach(() => {
  for (const name of globalNames) {
    if (originals[name]) Object.defineProperty(globalThis, name, originals[name]);
    else delete globalThis[name];
  }
});
const turn = () => new Promise(resolve => nextTurn(resolve));
async function until(read, description) {
  for (let attempt = 0; attempt < 100; attempt++) {
    const value = read();
    if (value) return value;
    await turn();
  }
  assert.fail(description);
}

class Element {
  constructor(tag = 'div') {
    this.tag = tag; this.children = []; this.dataset = {}; this.textContent = '';
    this.open = false; this.hidden = false; this.disabled = false; this.listeners = new Map();
  }
  append(...children) { for (const child of children) { child.parent = this; this.children.push(child); } }
  prepend(child) { child.parent = this; this.children.unshift(child); }
  setAttribute(key, value) { this[key] = value; }
  after(feedback) { this.nextFeedback = feedback; }
  scrollIntoView() { this.scrolled = true; }
  focus() { globalThis.document.activeElement = this; }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  addEventListener(event, listener) { this.listeners.set(event, listener); }
  removeEventListener(event, listener) { if (this.listeners.get(event) === listener) this.listeners.delete(event); }
  emit(event) { return this.listeners.get(event)?.(); }
  querySelector(tag) {
    for (const child of this.children) {
      if (child.tag === tag) return child;
      const nested = child.querySelector(tag); if (nested) return nested;
    }
    return null;
  }
  replaceWith(child) { const parent = this.parent; parent.children[parent.children.indexOf(this)] = child; child.parent = parent; }
  remove() { if (this.parent) { this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; } }
  insertBefore(child, before) { child.remove(); child.parent = this; this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, child); }
  showModal() { this.open = true; }
  close(value = '') { this.open = false; this.returnValue = value; this.emit('close'); }
}
function fixture({failReadback = false, blocked = false, statusError = false, holdStatus = false, accounts = [], batch = null, quota_batch = null, upstream_pause = null, management_machine} = {}) {
  const nodes = new Map();
  function node(id) { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); }
  const root = new Element('details'); root.querySelector = node;
  const body = new Element('body');
  const listeners = new Map(), timers = new Map(), intervals = new Map(), calls = [], popups = [], cleanups = [];
  let timerId = 0, resolveStatus, active = true;
  const snapshot = {accounts, batch, quota_batch, upstream_pause, management_machine};
  globalThis.location = {origin: 'http://hub.test'};
  globalThis.document = {hidden: false, body,
    querySelector: selector => selector === '#codex-account-actions' ? root : null,
    addEventListener() {}, removeEventListener() {}, createElement: tag => new Element(tag)};
  globalThis.window = {
    AgentMonitor: {pageScope: () => () => active, onPageCleanup: fn => cleanups.push(fn),
      pageInterval() {}, ensureTimezone: async () => {}, formatDate: value => value},
    addEventListener(event, listener) {listeners.set(event, listener);},
    removeEventListener(event, listener) {if (listeners.get(event) === listener) listeners.delete(event);},
    open(url) {if (blocked) return null; const popup = {url, closed: false, close() {this.closed = true;}}; popups.push(popup); return popup;},
  };
  globalThis.setTimeout = fn => {timers.set(++timerId, fn); return timerId;};
  globalThis.clearTimeout = id => timers.delete(id);
  globalThis.setInterval = fn => {intervals.set(++timerId, fn); return timerId;};
  globalThis.clearInterval = id => intervals.delete(id);
  globalThis.fetch = async (url, options) => {
    if (url === '/api/collection?scope=codex-accounts' && options.method === 'GET') return {ok: true, json: async () => ({accounts: []})};
    const action = String(url).split('/api/codex-accounts')[1]?.replace(/^\//, '');
    const payload = options.body ? JSON.parse(options.body) : undefined;
    // Every transport is closed over this fixture; an unexpected endpoint fails.
    assert.notEqual(action, undefined, String(url));
    let data;
    if (!action && failReadback) throw Error('fixture list unreadable');
    if (!action) data = snapshot;
    else if (action === 'set-disabled') {
      calls.push({action,payload});
      data = {...snapshot.accounts[0], disabled:payload.disabled ? {at:1} : undefined};
      snapshot.accounts=[data];
      data = {...data};
      delete data.eligible;
    }
    else {
      calls.push({action, payload});
      if (action === 'network-status') {
        if (holdStatus) await new Promise(resolve => resolveStatus = resolve);
        if (statusError) throw Error('fixture route unavailable');
        data = {connected: true, label: 'fixture-device'};
      } else if (action === 'egress-preview') data = {
        confirmation: 'receipt', checked_host: 'fixture-device',
        targets: [{host: 'chatgpt.com', ip: '192.0.2.1', country_code: 'US', observed_at: 1, retry_after_seconds: 0}],
      };
      else if (action === 'batch-start' || action === 'batch-retry' || action === 'retry-send' || action === 'refresh-selected') data = {};
      else assert.fail('unexpected action: ' + action);
    }
    return {ok: true, json: async () => data};
  };
  Object.assign(window.AgentMonitor, require("../web/quota.js")({platform:{window,document,fetch}}));
  const controller = init({autoLoad: false});
  controller.update(snapshot);
  function message(overrides = {}) {
    const popup = popups.at(-1), nonce = new URL(popup.url).searchParams.get('nonce');
    listeners.get('message')?.({origin: 'http://127.0.0.1:39002', source: popup,
      data: {type: 'agent-monitor-network', nonce, connection: {id: 'route', capability: 'fixture'}}, ...overrides});
  }
  function select(ids) {
    for (const card of node('#codex-account-list').children) {
      const checkbox = card.querySelector('input');
      if (checkbox) {checkbox.checked = ids.includes(card.dataset.id); checkbox.emit('change');}
    }
  }
  async function preview(accept = false) {
    const dialog = await until(() => body.querySelector('dialog'), 'egress dialog did not open');
    await until(() => calls.some(call => call.action === 'egress-preview'), 'egress request did not run');
    await turn();
    const controls = dialog.children.at(-1);
    if (accept) {const confirm = controls.children[1]; assert.equal(confirm.disabled, false); confirm.emit('click');}
    else controls.children[0].emit('click');
    return dialog;
  }
  function cleanup() {active = false; for (const dispose of cleanups) dispose();}
  return {node, load: controller.load, calls, popups, timers, intervals, listeners, message, select, preview, cleanup,
    connect: () => node('#codex-device-connect').emit('click'),
    batchStart: () => node('#codex-batch-start').emit('click'),
    retry: () => node('#codex-batch-retry').emit('click'),
    standalonePreview: () => node('#codex-egress-preview').emit('click'),
    completeStatus: () => resolveStatus?.(),
    error: () => node('#codex-account-notice').textContent,
  };
}
const account = id => ({id, email: id + '@example.test', account_id: 'workspace-' + id, has_credentials: true});

function elements(root) { return [root, ...root.children.flatMap(elements)]; }

test('a failed turn shows one warning and the server-scoped action on its row', async () => {
  for (const summary of [null, 'Codex（OpenAI）报告响应流在传输途中断开（HTTP 503）。']) {
    const op = {id:'failed', stage:'failed', message_status:'failed', failure:{stage:'sending',category:'unknown',summary},
      detail:'未能完成。可能已消耗额度。', diagnostics:{thread_id:'thread', turn_id:'turn'}};
    const binding = {id:'a', action:'release-send-pause', operation_id:op.id, batch_id:'b', pause_id:'p'};
    const f = fixture({accounts:[{...account('a'),operation:op,send_recovery:binding}, account('peer')],
        batch:{id:'b', items:[{profile_id:'a',operation:op},{profile_id:'peer',operation:{message_status:'not_sent'}}]},
        upstream_pause:{id:'p',source:{profile_id:'a', operation_id:'failed', action:'send'}}});
    const children = elements(f.node('#codex-account-list').children[0]);
    const explanation = children.find(n => n.className?.includes('account-send-guidance'));
    assert.ok(explanation?.textContent.includes(summary || '原记录缺少具体错误原因'));
    assert.match(explanation.textContent, /1 个账号尚未发送/);
    assert.equal(children.filter(n => n.textContent.includes('可能已消耗额度')).length, 1);
    let confirmation;
    window.confirm = value => { confirmation = value; return false; };
    await children.find(n => n.textContent === '解除本次暂停').emit('click');
    assert.match(confirmation, /共享.*自动查询/s);
    assert.match(confirmation, /不.*发送/);
    assert.equal(f.calls.length, 0);
    f.cleanup();
  }
});

test('collapsed batch preserves failures and counts each linked single result separately', () => {
  const cases = [
    ['succeeded', 'observed', '单号已发送'],
    ['succeeded', 'failed', '单号已发送，配额待补读'],
    ['failed', 'not_read', '单号重试失败'],
    ['unknown', 'not_read', '单号结果未知'],
    ['not_sent', 'observed', '单号未发送'],
    ['succeeded', 'observed', '单号已发送'],
  ];
  const items = cases.map((_, i) => ({profile_id:String(i), operation:{
    id:'original-'+i, batch_id:'b', stage:'failed', message_status:'failed',
  }}));
  const accounts = cases.map(([message_status, quota_status], i) => {
    const retry = {id:'test-'+i, stage:quota_status==='failed' ? 'partial' : message_status,
      message_status, quota_status, retry_of:{batch_id:'b',operation_id:items[i].operation.id}};
    return {...account(String(i)),operation:retry,send_retry_result:retry};
  });
  const f = fixture({accounts:accounts.reverse(),batch:{id:'b',items}});
  const status = f.node('#codex-batch-status').textContent;
  assert.match(status,/上批发送 · 发送失败 6/);
  assert.match(status,/单号已发送 2/);
  for (const [, , label] of cases.slice(1,5)) assert.ok(status.includes(label+' 1'),label);
  const roster = elements(f.node('#codex-send-items')).map(n=>n.textContent);
  for (const [, , label] of cases) assert.ok(roster.some(s=>s.includes('发送失败') && s.endsWith(label)));
  assert.equal(f.calls.length,0);
  f.cleanup();
});

test('a release, busy account or unrelated test never becomes a successful follow-up', () => {
  const operation = {id:'first',batch_id:'b',stage:'failed',message_status:'failed'};
  const binding = {action:'retry-send',id:'a',operation_id:'first',batch_id:'b',pause_id:'hold'};
  const retry = {id:'fresh',stage:'succeeded',message_status:'succeeded',quota_status:'observed',
    retry_of:{batch_id:'b',operation_id:'first'}};
  for (const [data, released] of [
    [{send_recovery:binding}, true],
    [{send_recovery:{...binding,pause_id:null}}, false],
    [{send_recovery:{...binding,operation_id:'other'}}, false],
    [{send_recovery:{...binding,id:'other'}}, false],
    [{send_recovery:{...binding,batch_id:'old'}}, false],
    [{busy:true,send_retry_result:retry}, false],
    [{busy:true,operation:retry,send_retry_result:retry}, false],
    [{send_retry_result:{...retry,id:operation.id}}, false],
    [{send_retry_result:{...retry,retry_of:{...retry.retry_of,batch_id:'previous'}}}, false],
    [{send_retry_result:{...retry,retry_of:{...retry.retry_of,operation_id:'other'}}}, false],
    [{}, false],
  ]) {
    const f = fixture({accounts:[{...account('a'),operation,...data}],
      batch:{id:'b',items:[{profile_id:'a',operation}]}});
    const status = f.node('#codex-batch-status').textContent;
    const processing = data.busy && !data.operation;
    assert.equal(status,processing ? '上批发送 · 处理中 1' : '上批发送 · 发送失败 1'+(released?' · 已解除暂停，尚未重试 1':''));
    const roster = elements(f.node('#codex-send-items')).map(n=>n.textContent).join(' ');
    assert.equal(roster.includes('已解除暂停，尚未重试'), released);
    assert.doesNotMatch(roster,/单号已发送/);
    f.cleanup();
  }
});

test('a recovered preflight from an earlier batch is distinct from the current result', () => {
  const operation = {id:'new',batch_id:'second',stage:'succeeded',message_status:'succeeded',quota_status:'observed'};
  for (const recovered of [true, false]) {
    const previous = {id:'old',batch_id:'first',message_status:'not_sent',stage:'interrupted',
      quota_status:'observed',recovery_pause_id:recovered ? 'hold' : null,after:{observed_at:'2026-01-01T00:01:00Z'}};
    const f = fixture({accounts:[{...account('a'),operation,batch_result:previous}],
      batch:{id:'second',items:[{profile_id:'a',operation}]}});
    const row = elements(f.node('#codex-account-list').children[0]);
    assert.equal(row.some(n=>n.textContent.includes('已补查发送前配额，当时没有发送消息')),recovered);
    assert.ok(row.some(n=>n.className==='account-outcome' && n.textContent==='已发送'));
    f.cleanup();
  }
});

test('a second failed turn compares only recorded error types and names the effect of release', () => {
  for (const [category, status, same] of [['responseStreamDisconnected',503,true],
    ['responseStreamDisconnected',429,false],['unknown',undefined,false]]) {
    const original = {id:'first',stage:'failed',message_status:'failed',
      failure:{stage:'sending',category:'responseStreamDisconnected',http_status:503}};
    const retry = {id:'again',stage:'failed',message_status:'failed',
      failure:{stage:'sending',turn_status:'failed',category,http_status:status}};
    const f = fixture({accounts:[{...account('a'),operation:retry,send_retry_result:retry,
      send_recovery:{action:'retry-send',pause_id:'second'}}],batch:{id:'b',items:[{profile_id:'a',operation:original}]}});
    const text = elements(f.node('#codex-account-list').children[0])
      .find(n=>n.className==='account-send-guidance').textContent;
    assert.equal(text.includes('错误类型与原批次相同'),same);
    assert.match(text,/解除时没有发送消息/);
    if (category==='unknown') assert.match(text,/原因未查明前不要反复测试/);
    f.cleanup();
  }
});

test('a partial retry reports the message separately from a missing quota or reset', () => {
  const initial = {id:'failed',stage:'failed',message_status:'failed',failure:{stage:'sending',category:'unknown'}};
  for (const quota of ['failed','observed']) {
    const op = {id:'retry',stage:'partial',message_status:'succeeded',quota_status:quota};
    const f = fixture({accounts:[{...account('a'),operation:op,send_retry_result:op}],
      batch:{id:'b',items:[{profile_id:'a',operation:initial}]}});
    const children = elements(f.node('#codex-account-list').children[0]);
    assert.ok(!children.some(n=>n.textContent==='重试成功' || n.textContent==='仅重试此账号'));
    const message = children.find(n=>n.className?.includes('account-send-guidance')).textContent;
    assert.match(message,quota==='failed' ? /已发送，配额待补读，请勿重发/ : /已发送，未取得重置时间/);
    f.cleanup();
  }
});

test('a shared quota check keeps the retry button disabled until a fresh owner read', async () => {
  const op = {id:'failed',stage:'failed',message_status:'failed',failure:{stage:'sending',turn_status:'failed'}};
  const a = {...account('a'),operation:op,send_retry_waiting:true};
  const f = fixture({accounts:[a],batch:{id:'b',items:[{profile_id:'a',operation:op}]}});
  await f.load(false);
  const row = () => elements(f.node('#codex-account-list').children[0]);
  const send = () => row().find(n=>n.dataset?.readerState==='codex-account:a:send');
  assert.equal(send()?.textContent,'仅重试此账号');
  assert.ok(send().disabled);
  assert.ok(row().some(n=>n.textContent.includes('通道正忙')));
  assert.ok(f.timers.size);
  delete a.send_retry_waiting;
  a.send_recovery = {id:'a',action:'retry-send',operation_id:op.id,batch_id:'b',pause_id:'p',revision:'two'};
  for (const tick of [...f.timers.values()]) await tick();
  assert.equal(send()?.textContent,'仅重试此账号');
  assert.equal(send().disabled,false);
  const pending = send().emit('click');
  f.message();
  await f.preview(true);
  await pending;
  assert.deepEqual(f.calls.map(c=>c.action),['network-status','egress-preview','retry-send']);
  f.cleanup();
});

test('retry uses the failed account and its own one-use preview, independent of selection', async () => {
  const op = {id:'failed', stage:'failed', message_status:'failed', failure:{stage:'sending',category:'unknown'}};
  const binding = {id:'a', action:'retry-send', operation_id:op.id, batch_id:'b', pause_id:'p', revision:'one'};
  const f = fixture({accounts:[{...account('a'),operation:op,send_recovery:binding}, account('peer')],
    batch:{id:'b',items:[{profile_id:'a',operation:op},{profile_id:'peer',operation:{message_status:'not_sent'}}]}});
  f.select(['peer']);
  const button = elements(f.node('#codex-account-list')).find(n => n.textContent === '仅重试此账号');
  assert.ok(button && !button.disabled);
  const pending = button.emit('click');
  f.message();
  const dialog = await f.preview(true);
  assert.ok(elements(dialog).some(n => n.textContent.includes('原批次') && n.textContent.includes('不会')));
  await pending;
  assert.deepEqual(f.calls.map(c => c.action), ['network-status','egress-preview','retry-send']);
  for (const {payload} of f.calls.slice(1)) {
    assert.equal(payload.approval_action, 'retry-send');
    assert.deepEqual(payload.approval_expected, binding);
    assert.deepEqual(payload.profile_ids, ['a']);
  }
  assert.equal(f.calls.at(-1).payload.id, 'a');
  assert.equal(f.calls.at(-1).payload.confirmation, 'receipt');
  f.cleanup();
});

test('account management identifies the server handling actions, independent of the browser host', () => {
  for (const management_machine of [undefined, null, 'mon-hub']) {
    const f = fixture({accounts:[account('a')], management_machine});
    assert.equal(f.node('#codex-accounts-heading').textContent,
      management_machine ? 'Codex 账号 · 由 mon-hub 管理' : 'Codex 账号');
    f.cleanup();
  }
});

test('enable switch distinguishes the acknowledged account from a failed list read', async () => {
  for (const disabled of [false,true]) for (const failReadback of [true,false]) {
    const f=fixture({accounts:[{...account('a'),disabled}],failReadback});
    window.confirm=()=>true;
    const toggle=()=>f.node('#codex-account-list').children[0].children.at(-1).children[0];
    assert.equal(toggle()['aria-checked'],String(!disabled));
    await toggle().emit('click');
    assert.equal(f.calls.length,1);
    assert.equal(toggle()['aria-checked'],String(disabled));
    assert.match(f.error(),disabled ? /已重新启用/ : /已停用/);
    assert.equal(f.error().includes('fixture list unreadable'),failReadback);
    assert.match(f.node('#codex-account-count').textContent,disabled ? /1 \/ 1 启用/ : /0 \/ 1 启用/);
    f.cleanup();
  }
});

test('a retained account outside the login roster is not re-enrolled by the switch receipt', async () => {
  const f=fixture({accounts:[{...account('a'),disabled:true,eligible:false}],failReadback:true});
  window.confirm=()=>true;
  const row=()=>f.node('#codex-account-list').children[0];
  await row().children.at(-1).children[0].emit('click');
  assert.equal(row().children.at(-1).children[0]['aria-checked'],'true');
  assert(row().querySelector('input').disabled);
  assert(f.node('#codex-select-all').disabled);
  assert.match(f.error(),/fixture list unreadable/);
  f.cleanup();
});

test('a channel pause keeps the pending count visible and prevents continuation and new sends', () => {
  for (const status of [null, 'succeeded', 'not_sent']) {
    const batch = status && {id:'prior', items:[{profile_id:'a', operation:{message_status:status}}]};
    const f = fixture({accounts:[account('a')], batch, upstream_pause:{id:'pause'}});
    assert.match(f.node('#codex-pause-summary').textContent, /查询.*发送.*暂停/);
    assert.doesNotMatch(f.node('#codex-pause-summary').textContent, /本机/);
    if (status === 'not_sent') {
      assert.equal(f.node('#codex-batch-status').textContent, '', 'do not repeat the pause notice');
      assert.equal(f.node('#codex-batch-retry').hidden, false);
      assert.match(f.node('#codex-batch-retry').textContent, /继续上批未发的 1 个/);
      assert(f.node('#codex-batch-retry').disabled);
    } else {
      assert.equal(f.node('#codex-batch-status').textContent, '');
    }
    assert(f.node('#codex-batch-blocked').hidden);
    f.select(['a']);
    assert.match(f.node('#codex-batch-blocked').textContent, /选择.*恢复/);
    assert(f.node(batch ? '#codex-batch-next' : '#codex-batch-start').disabled);
    assert.equal(f.calls.length, 0);
    f.cleanup();
  }
});

test('selected quota queries preview and submits only login-ready accounts through the paired route', async () => {
  const f = fixture({accounts: [account('ready'), {...account('expired'), login_required: true}]});
  f.select(['ready', 'expired']);
  const pending = f.node('#codex-refresh-selected').emit('click');
  f.message(); await f.preview(true); await pending;
  for (const action of ['egress-preview', 'refresh-selected']) {
    const call = f.calls.find(call => call.action === action);
    assert.deepEqual(call.payload.profile_ids, ['ready']);
    assert.equal(call.payload.connection.id, 'route');
  }
  assert.equal(f.calls.find(call => call.action === 'refresh-selected').payload.confirmation, 'receipt');
  assert.match(f.error(), /其余 1 个账号.*未纳入/);
  f.cleanup();
});

test('main action with no prior pairing opens synchronously and waits for validated device', async () => {
  const f = fixture(), pending = f.connect();
  assert.equal(f.popups.length, 1, 'one click must open pairing without a separate connect step');
  assert.equal(f.calls.length, 0); f.message(); await pending;
  assert.equal(f.calls[0].action, 'network-status');
  assert.equal(f.calls[0].payload.connection.id, 'route');
  assert.match(f.node('#codex-device-status').textContent, /已连接当前设备：fixture-device/);
  assert.equal(f.popups[0].closed, true); assert.equal(f.listeners.size, 0); assert.equal(f.timers.size, 0);
});
test('exact origin, source, nonce and message type gate the status request', async () => {
  const f = fixture(), pending = f.connect();
  for (const bad of [{origin: 'http://evil.test'}, {source: {}}, {data: {type: 'agent-monitor-network', nonce: 'wrong'}}, {data: {type: 'other'}}]) f.message(bad);
  assert.equal(f.calls.length, 0); f.message(); await pending; assert.equal(f.calls.length, 1);
});
test('duplicate action shares one handshake; later action and refreshed page pair again', async () => {
  const f = fixture(), first = f.connect();
  await f.connect(); assert.equal(f.popups.length, 1);
  f.message(); await first; assert.equal(f.calls.length, 1);
  const second = f.connect(); assert.equal(f.popups.length, 2); f.message(); await second;
  const fresh = fixture(), third = fresh.connect(); assert.equal(fresh.popups.length, 1); fresh.message(); await third;
});
test('popup denial reports the actionable browser phase and performs no network request', async () => {
  const f = fixture({blocked: true}); await f.connect(); assert.match(f.error(), /弹窗/);
  assert.equal(f.calls.length, 0); assert.equal(f.node('#codex-device-help').open, true);
});
test('timeout closes popup and rejects late responses, then a new action can recover', async () => {
  const f = fixture(), first = f.connect(), receive = f.listeners.get('message'), old = f.popups[0];
  [...f.timers.values()][0](); await first; assert.match(f.error(), /未收到/);
  assert.equal(old.closed, true); assert.equal(f.listeners.size, 0); assert.equal(f.intervals.size, 0);
  receive({origin: 'http://127.0.0.1:39002', source: old, data: {type: 'agent-monitor-network',
    nonce: new URL(old.url).searchParams.get('nonce'), connection: {id: 'late', capability: 'late'}}});
  assert.equal(f.calls.length, 0);
  const second = f.connect(); f.message(); await second; assert.equal(f.calls.length, 1);
});
test('closed popup and explicit cancellation release all resources without status or preview', async () => {
  for (const cancel of ['closed', 'button']) {
    const f = fixture(), pending = f.connect();
    if (cancel === 'closed') {f.popups[0].closed = true; [...f.intervals.values()][0]();}
    else f.node('#codex-device-cancel').emit('click');
    await pending; assert.match(f.error(), /未继续/);
    assert.equal(f.calls.length, 0); assert.equal(f.popups[0].closed, true); assert.equal(f.listeners.size, 0);
    assert.equal(f.timers.size, 0); assert.equal(f.intervals.size, 0);
  }
});
test('navigation during pairing or delayed server validation never returns a usable connection', async () => {
  for (const afterResponse of [false, true]) {
    const f = fixture({holdStatus: true}), pending = f.connect();
    if (afterResponse) f.message();
    f.cleanup(); await pending;
    f.completeStatus(); await turn();
    assert.equal(f.popups[0].closed, true); assert.equal(f.timers.size, 0); assert.equal(f.listeners.size, 0);
    assert.doesNotMatch(f.node('#codex-device-status').textContent, /已连接当前设备/);
    await f.connect(); assert.equal(f.popups.length, 1, 'disposed page cannot pair again');
    assert(f.calls.every(call => call.action === 'network-status'), 'navigation must not enable an account action');
  }
});
test('status validation failure and timeout fail closed and expose the failed phase', async () => {
  for (const timeout of [false, true]) {
    const f = fixture({statusError: !timeout, holdStatus: timeout}), pending = f.connect(); f.message();
    if (timeout) [...f.timers.values()][0]();
    await pending; assert.match(f.error(), /连接校验/); f.completeStatus(); await turn();
    assert.equal(f.node('#codex-device-help').open, true); assert.equal(f.popups[0].closed, true);
  }
});
test('local connector error is shown in main page without checking accounts', async () => {
  const f = fixture(), pending = f.connect(), nonce = new URL(f.popups[0].url).searchParams.get('nonce');
  f.message({data: {type: 'agent-monitor-network', nonce, error: '连接端尚未连接服务器'}});
  await pending; assert.match(f.error(), /连接端尚未连接服务器/); assert.equal(f.calls.length, 0);
});
test('batch action freezes selection, waits for pairing and preview, and submits once', async () => {
  const f = fixture({accounts: [account('a'), account('b')], batch: {id: 'old', items: []}});
  f.select(['a']);
  const pending = f.batchStart();
  f.select(['b']); await f.batchStart();
  assert.equal(f.popups.length, 1); assert.equal(f.calls.length, 0);
  f.message();
  const dialog = await f.preview(true); await pending;
  assert.deepEqual(f.calls.map(call => call.action), ['network-status', 'egress-preview', 'batch-start']);
  assert.deepEqual(f.calls[1].payload.profile_ids, ['a']);
  assert.deepEqual(f.calls[2].payload.profile_ids, ['a']); assert.equal(f.calls[2].payload.expected_batch_id, 'old');
  assert.equal(f.calls[2].payload.confirmation, 'receipt');
  const identities = dialog.children.find(child => child.tag === 'ul');
  assert.deepEqual(identities.children.map(child => child.textContent), ['a@example.test（workspace-a）']);
});
test('standalone preview and retry also pair on their own user gesture', async () => {
  for (const action of ['preview', 'retry']) {
    const f = fixture({accounts: [account('a')], batch: {
      id: 'original-batch', items: [{profile_id: 'a', operation: {message_status: 'not_sent'}}],
    }});
    const pending = action === 'preview' ? f.standalonePreview() : f.retry();
    assert.equal(f.popups.length, 1); assert.equal(f.calls.length, 0); f.message();
    if (action === 'preview') await f.preview();
    else await f.preview(true);
    await pending;
    if (action === 'preview') assert.deepEqual(f.calls.map(call => call.action), ['network-status', 'egress-preview']);
    else {assert.equal(f.calls[1].action, 'egress-preview'); assert.equal(f.calls[2].action, 'batch-retry'); assert.equal(f.calls[2].payload.batch_id, 'original-batch');}
  }
});
test('continuation previews and submits exactly the current unsent members', async () => {
  const accounts = [account('ready'), {...account('removed'), eligible:false},
    {...account('off'), disabled:true}, account('uncertain'), account('sent'), account('failed')];
  const states = ['not_sent', 'not_sent', 'not_sent', 'unknown', 'succeeded', 'failed'];
  const items = accounts.map((a, i) => ({profile_id:a.id, operation:{message_status:states[i]}}));
  const f = fixture({accounts, batch:{id:'original-batch', items}});
  const pending = f.retry();
  f.message();
  await f.preview(true);
  await pending;
  for (const request of f.calls.slice(1, 3)) assert.deepEqual(request.payload.profile_ids, ['ready']);
  assert.deepEqual(f.calls.slice(1, 3).map(op => op.action), ['egress-preview', 'batch-retry']);
});
test('a retry with no unsent targets opens no device or approval', async () => {
  const f = fixture({accounts: [account('a')], batch: {
    id: 'completed-batch', items: [{profile_id: 'a', operation: {message_status: 'succeeded'}}],
  }});
  await f.retry();
  assert.equal(f.popups.length, 0);
  assert.deepEqual(f.calls, []);
});
test('failed pairing and rejected exit confirmation never submit a batch', async () => {
  for (const cancelledPreview of [false, true]) {
    const f = fixture({statusError: !cancelledPreview, accounts: [account('a')]});
    f.select(['a']);
    const pending = f.batchStart(); f.message();
    if (cancelledPreview) await f.preview();
    await pending;
    if (cancelledPreview) assert.match(f.node('#codex-batch-start').nextFeedback.textContent, /已取消，本次未发送/);
    assert.deepEqual(f.calls.map(call => call.action), cancelledPreview ? ['network-status', 'egress-preview'] : ['network-status']);
  }
});
test('full-page navigation closes pending popup and detaches both window listeners', async () => {
  const f = fixture(), pending = f.connect(); f.listeners.get('pagehide')();
  await pending;
  assert.equal(f.popups[0].closed, true); assert.equal(f.listeners.size, 0); assert.equal(f.timers.size, 0);
  assert.doesNotMatch(f.node('#codex-device-status').textContent, /已连接当前设备/);
});

test('historical failures survive disabling and unrelated single reads are not batch progress', () => {
  const quota_batch = {id:'q1', items:[{profile_id:'a', operation:{stage:'failed', failure:{stage:'reading'}}}]};
  for (const disabled of [false, true]) {
    quota_batch.items[0].disabled = disabled;
    const single = {...account('b'), busy:true, operation:{refresh_only:true, stage:'reading'}};
    const f = fixture({accounts:[{...account('a'), disabled},single], quota_batch});
    assert.match(f.node('#codex-receipt-summary').textContent, /失败 1/);
    assert.doesNotMatch(f.node('#codex-quota-progress').textContent, /0\/1/);
    f.cleanup();
  }
  const current = {...account('a'), busy:true, operation:{refresh_only:true, stage:'reading', quota_batch_id:'q1'}};
  quota_batch.items[0] = {profile_id:'a', operation:current.operation};
  const f = fixture({accounts:[current], quota_batch});
  assert.match(f.node('#codex-quota-progress').textContent, /处理中 1/);
  f.cleanup();
});
