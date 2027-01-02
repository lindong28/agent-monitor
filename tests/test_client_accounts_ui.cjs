const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createAccountController, continuationTargets, actionBlocked, quotaWindowText,
  renderPassive, loadPassive, readReceipts, accountBinding, accountUrl, hasLocalAccountOwner, mergeReceiptSources, createAccountPage} = require('../web/client-accounts.js');

// A DOM port for the ordinary module interface. No provider roots, sockets,
// native clients or browser profiles are involved in these synthetic tests.
class Element {
  constructor(tag, doc) {
    this.tagName = tag.toUpperCase(); this.doc = doc; this.children = []; this.dataset = {};
    this.style = {setProperty: (key, value) => {this.style[key] = value;}};
    this.listeners = new Map(); this.className = ''; this.value = ''; this._text = '';
    this.hidden = false; this.disabled = false; this.open = false;
  }
  set textContent(value) {this._text = String(value); this.children = [];}
  get textContent() {return this._text + this.children.map(child => child.textContent).join('\n');}
  append(...children) {for (const child of children) {child.parentElement = this; this.children.push(child);}}
  prepend(child) {child.parentElement = this; this.children.unshift(child);}
  replaceChildren(...children) {this.children = []; this._text = ''; this.append(...children);}
  remove() {if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(child => child !== this);}
  replaceWith(child) {const parent = this.parentElement; parent.children[parent.children.indexOf(this)] = child; child.parentElement = parent;}
  setAttribute(key, value) {this[key] = String(value);}
  removeAttribute(key) {if (key.startsWith('data-')) delete this.dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())]; else delete this[key];}
  addEventListener(event, fn) {if (!this.listeners.has(event)) this.listeners.set(event, new Set()); this.listeners.get(event).add(fn);}
  removeEventListener(event, fn) {this.listeners.get(event)?.delete(fn);}
  async emit(event) {for (const fn of this.listeners.get(event) || []) await fn({preventDefault() {}});}
  contains(child) {return child === this || this.children.some(item => item.contains(child));}
  focus() {this.doc.activeElement = this;}
  scrollIntoView() {this.scrolled = true;}
  matches(selector) {
    if (selector.startsWith('#')) return this.id === selector.slice(1);
    if (selector.startsWith('.')) return this.className.split(' ').includes(selector.slice(1));
    const match = selector.match(/^([a-z]+)?(?:\[([^\]]+)\])?$/);
    assert.ok(match, `unsupported DOM port selector: ${selector}`);
    if (match[1] && this.tagName !== match[1].toUpperCase()) return false;
    if (!match[2]) return true;
    if (match[2] === 'open') return this.open;
    const key = match[2].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    return this.dataset[key] !== undefined;
  }
  querySelectorAll(selector) {return this.children.flatMap(child => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);}
  querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
  showModal() {this.open = true;}
  close() {this.open = false; this.emit('close');}
}
const account = (id, overrides = {}) => ({id, name: id, managed: true, disabled: false,
  identity: {account_id: `identity-${id}`, email: `${id}@fixture.invalid`, workspace: 'workspace'},
  model: 'fixture-model', unavailable: {}, automatic: false, last: {}, quota: null, ...overrides});
const operation = (id, status) => ({id, action: 'send', status, reason: '', updated_at: '2026-01-01T00:00:00Z'});
function snapshot(agent = 'grok', accounts = [account('A'), account('B'), account('C')]) {
  return {management_machine: 'owner-fixture', providers: [{id: agent, label: agent, installed: true, busy: false,
    accounts, batches: {send: null, quota: null}, pause: null}], observed: []};
}
function fixture(initial = snapshot(), options = {}) {
  const document = {hidden: false, activeElement: null, listeners: new Map(),
    createElement(tag) {return new Element(tag, document);},
    addEventListener(type, fn) {this.listeners.set(type, fn);}, removeEventListener(type) {this.listeners.delete(type);}};
  const root = document.createElement('section');
  for (const [id, tag] of [['client-account-notice','p'], ['client-account-groups','div'], ['client-accounts-reload','button'], ['client-account-observed','div'],
    ['client-account-owner-control','div'],['client-account-owner','select'],['client-account-owner-note','p'],['client-device-status','p'],['client-device-cancel','button'],['accounts-reload','button']]) {
    const element = document.createElement(tag); element.id = id; root.append(element);
  }
  const ownerOption=document.createElement('option'); ownerOption.value='hub'; ownerOption.textContent='Hub'; root.querySelector('#client-account-owner').append(ownerOption);
  document.querySelector=selector=>root.querySelector(selector);
  const storage = options.storage || new Map(), timers = new Map(), cleanups = [], calls = [], previews = [], copied = [];
  let data = structuredClone(initial), active = true, connections = 0, timerId = 0;
  const window = {location:new URL('http://127.0.0.1:5555/accounts'), sessionStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)},
    confirm: () => options.confirm !== false, navigator: {clipboard: {writeText: async value => copied.push(value)}},
    setTimeout: fn => {timers.set(++timerId, fn); return timerId;}, clearTimeout: id => timers.delete(id)};
  const fetcher = async (url, request = {}) => {
    assert.ok(String(url).startsWith('/api/client-accounts'), 'all requests stay on the synthetic owner API');
    assert.equal(request.headers['X-Agent-Monitor'], 'action');
    const body = request.body ? JSON.parse(request.body) : undefined;
    calls.push({url, request, body});
    if (options.fetcher) {const result = await options.fetcher(url, request, body); if (result) return result;}
    if (url.endsWith('/set-disabled')) data.providers.find(provider => provider.id === body.agent_id).accounts.find(item => item.id === body.profile_id).disabled = body.disabled;
    if (url.endsWith('/release')) {
      const provider = data.providers.find(provider => provider.id === body.agent_id);
      if (body.profile_id) provider.accounts.find(item => item.id === body.profile_id).hold = null; else provider.pause = null;
    }
    return {ok: true, json: async () => structuredClone(data)};
  };
  window.history={replaceState:(_state,_title,url)=>{window.location=new URL(url,window.location.origin);}};
  const ui = createAccountController({root, document, window, fetcher, current: () => active, onCleanup: fn => cleanups.push(fn),
    requireDevice: () => {connections++; return Promise.resolve({id:'device', capability:'synthetic-capability'});},
    previewEgress: async (request, targets, signal, payload) => {previews.push({request, targets, signal, payload}); return options.approval === false ? null : 'synthetic-confirmation';}});
  return {ui, root, document, window, calls, previews, storage, timers, copied,
    provider: agent => root.querySelector(`#client-accounts-${agent}`),
    get data() {return data;}, set data(value) {data = structuredClone(value);},
    get connections() {return connections;}, dispose() {active = false; cleanups.forEach(fn => fn());}};
}
const buttons = root => root.querySelectorAll('button');
const button = (root, text) => buttons(root).find(item => item.textContent === text);
const notice = f => f.root.querySelector('#client-account-notice').textContent;
const card = (f, id) => f.root.querySelectorAll('article').find(item => item.dataset.id === id);

test('passive reads keep a rejected action visible without ever submitting it again', async () => {
  for (const agent of ['kimi', 'grok', 'agy']) {
    let disconnect = true, reading = true;
    const f = fixture(snapshot(agent), {fetcher: async url => {
      if (disconnect && url.endsWith('/start'))
        return {ok:false, status:409, json:async()=>({error:'浏览器所在设备的连接已断开。'})};
      if (!reading && url.endsWith('/receipts')) throw Error('读回失败');
    }});
    await f.ui.load();
    await f.ui.start(agent, 'quota', ['A']);
    assert.match(notice(f), /已断开/);
    await f.ui.load(true);
    assert.match(notice(f), /已断开/);
    reading = false;
    await f.ui.load(true);
    assert.match(notice(f), /已断开/);
    assert.match(notice(f), /读回失败/);
    reading = true;
    await f.ui.load(true);
    assert.match(notice(f), /已断开/);
    assert.doesNotMatch(notice(f), /读回失败/);
    assert.equal(f.calls.filter(c => c.body?.confirmation).length, 1);
    if (agent === 'kimi') await f.ui.load();
    else {
      disconnect = false;
      await f.ui.start(agent, 'quota', ['B']);
    }
    assert.doesNotMatch(notice(f), /已断开/);
    f.dispose();
  }
});

test('revoked automatic grant and unbound readings require recovery', async () => {
  const f = fixture(snapshot('kimi',[account('A',{automatic_notice:'原授权已变化，请重新确认。',bound:false,
    quota:{windows:[{label:'weekly',remaining:20,unit:'percent'}]}})]));
  await f.ui.load();
  assert.match(card(f,'A').textContent,/原授权已变化，请重新确认/);
  assert.match(card(f,'A').textContent,/历史值/);
  f.dispose();
});

test('Kimi recheck is scoped to the selected manual quota refresh', async () => {
  const f = fixture(snapshot('kimi'));
  await f.ui.load();
  await f.ui.start('kimi', 'quota', ['A'], {recheckIdentity: true});
  await f.ui.start('kimi', 'quota', ['B']);
  await f.ui.start('kimi', 'quota', ['A'], {batch:true, recheckIdentity:true});
  await f.ui.start('kimi', 'send', ['A'], {recheckIdentity:true});
  await f.ui.start('kimi', 'auto', ['A'], {recheckIdentity:true});
  await f.ui.start('kimi', 'auto', ['A']);
  const chosen = f.previews.map(p => p.payload.recheck_identity);
  assert.deepEqual(chosen, [true, undefined, undefined, undefined, true, undefined]);
  assert.deepEqual(f.calls.filter(c => c.body?.confirmation).map(c => c.body.recheck_identity), chosen);
  f.dispose();
});

for (const agent of ['grok', 'kimi', 'agy']) test(`${agent}: single and batch actions bind provider, owner, route and exact scope`, async () => {
  const f = fixture(snapshot(agent)); await f.ui.load();
  assert.equal(f.connections, 0, 'entry never pairs or calls upstream');
  await f.ui.start(agent, 'send', ['A']);
  await f.ui.start(agent, 'quota', ['B', 'C'], {batch: true});
  const starts = f.calls.filter(call => call.url.endsWith('/start'));
  assert.equal(starts.length, 2); assert.equal(f.connections, 2);
  assert.deepEqual(starts.map(call => [call.body.agent_id, call.body.action, call.body.batch, call.body.profile_ids]), [[agent, 'send', false, ['A']], [agent, 'quota', true, ['B','C']]]);
  for (const call of starts) {assert.equal(call.body.confirmation, 'synthetic-confirmation'); assert.equal(call.body.connection.id, 'device'); assert.equal(call.body.approval_action, undefined);}
  assert.equal(f.previews[0].payload.management_machine, 'owner-fixture');
  assert.deepEqual(f.previews[1].targets.map(item => item.id), ['B','C']);
  f.dispose(); assert.equal(f.timers.size, 0);
});

test('A completed, B unknown, C unsent: continuation preserves original order and excludes known or uncertain sends', async () => {
  const data = snapshot(); const provider = data.providers[0];
  provider.accounts[1].last.send = operation('B-send', 'unknown');
  provider.batches.send = {id: 'original-batch', action: 'send', updated_at: '2026-01-01T00:00:00Z', remaining: ['B','C'],
    items: ['A','B','C'].map((id, index) => ({profile_id:id, name:id, operation:operation(`${id}-send`, ['completed','unknown','not_sent'][index])}))};
  const f = fixture(data); await f.ui.load();
  assert.deepEqual(continuationTargets(provider, provider.batches.send), ['C']);
  await button(f.root, '继续未发送账号').emit('click');
  const sent = f.calls.find(call => call.url.endsWith('/start')).body;
  assert.deepEqual(sent.profile_ids, ['C']); assert.equal(sent.resume_id, 'original-batch'); assert.equal(sent.batch, true);
  assert.match(f.root.textContent, /结果未知/); assert.match(f.root.textContent, /已完成/);
  await f.ui.start('grok', 'send', ['B']);
  assert.equal(f.calls.filter(call => call.url.endsWith('/start')).length, 1);
  assert.match(notice(f), /未知/); f.dispose();
});

test('disabled or held remaining member stays recorded; release does not continue or send', async () => {
  const data = snapshot(); const provider = data.providers[0];
  provider.accounts[2].disabled = true; provider.pause = {id:'pause-1', reason:'fixture pause'};
  provider.batches.send = {id:'batch-1', action:'send', remaining:['C'], items:[{profile_id:'C', name:'C', operation:operation('C-send','not_sent')}]};
  const f = fixture(data); await f.ui.load();
  assert.equal(button(f.root, '继续未发送账号').disabled, true);
  await button(f.root, '解除此客户端暂停').emit('click');
  assert.equal(button(f.root, '继续未发送账号').disabled, true);
  assert.deepEqual(f.ui.snapshot().providers[0].batches.send.remaining, ['C']);
  assert.equal(f.connections, 0); assert.equal(f.calls.some(call => call.url.endsWith('/start')), false);
  assert.match(f.root.textContent, /未发送/); f.dispose();
});

test('enable switches retain the existing role and update only after confirmed owner acknowledgement', async () => {
  for (const confirmed of [true,false]) {
    const f=fixture(snapshot(),{confirm:confirmed}); await f.ui.load();
    const toggle=card(f,'A').querySelector('button[data-client-toggle]');
    assert.equal(toggle.role,'switch'); assert.equal(toggle['aria-checked'],'true');
    await toggle.emit('click');
    assert.equal(card(f,'A').querySelector('button[data-client-toggle]')['aria-checked'],confirmed?'false':'true');
    assert.equal(f.connections,0); f.dispose();
  }
});

test('scope changes and replaced identities fail before preview or start', async () => {
  for (const change of [data => data.providers[0].accounts[0].identity.account_id = 'replacement', data => data.management_machine = 'other-owner']) {
    const f = fixture(); await f.ui.load(); const next = structuredClone(f.data); change(next); f.data = next;
    await f.ui.start('grok','send',['A']);
    assert.equal(f.previews.length, 0); assert.equal(f.calls.some(call => call.url.endsWith('/start')), false);
    assert.match(notice(f), /已变化/); f.dispose();
  }
});

test('selection and disclosure survive refresh/back; identity changes invalidate only affected selections', async () => {
  const f = fixture(); await f.ui.load();
  const selection = card(f,'A').querySelector('input[data-client-select]'); selection.checked = true; await selection.emit('change');
  card(f,'A').querySelector('details').open = true; await card(f,'A').querySelector('details').emit('toggle');
  const search = f.provider('grok').querySelector('input'); search.value = 'B'; await search.emit('input');
  assert.match(f.root.textContent, /筛选外 1/);
  f.dispose();
  const returned = fixture(snapshot(), {storage:f.storage}); await returned.ui.load();
  assert.equal(card(returned,'A').querySelector('input[data-client-select]').checked, true);
  assert.equal(card(returned,'A').querySelector('details').open, true);
  assert.equal(card(returned,'A').hidden, true);
  const changed = structuredClone(returned.data); changed.providers[0].accounts[0].identity.account_id = 'replacement'; returned.data = changed;
  await returned.ui.load(true);
  assert.equal(card(returned,'A').querySelector('input[data-client-select]').checked, false);
  returned.dispose();
});

test('cancelled preview does not submit, replay or change a batch', async () => {
  const f = fixture(snapshot(), {approval:false}); await f.ui.load(); await f.ui.start('grok','send',['A']);
  assert.equal(f.calls.some(call => call.url.endsWith('/start')), false); assert.match(notice(f), /取消/); f.dispose();
});

test('cancelling a follow-up confirms the whole active batch and uses the read ID',async () => {
  const send={...operation('sent','completed'),batch_id:'batch'};
  const quota={...operation('read','running'),action:'quota',follows:'sent'};
  const f=fixture(snapshot('kimi',[account('A',{last:{send,quota}})]));
  await f.ui.load();
  const prompts=[];
  f.window.confirm=message=>{prompts.push(message);return prompts.length===2;};
  const cancel=button(card(f,'A'),'取消刷新额度');
  await cancel.emit('click');
  assert.equal(f.calls.filter(c=>c.url.endsWith('/cancel')).length,0);
  await cancel.emit('click');
  assert.equal(prompts.length,2);
  assert.match(prompts[1],/停止本批次/);
  assert.match(prompts[1],/无法撤回/);
  assert.deepEqual(f.calls.filter(c=>c.url.endsWith('/cancel')).map(c=>c.body),[{agent_id:'kimi',operation_id:'read'}]);
  assert.match(notice(f),/已请求停止/);
  f.dispose();
});

test('owner-only action responses cannot clear another machine reading, but an empty observation can', async () => {
  const data = snapshot('kimi');
  data.observed = [{machine:'remote-machine', agent_id:'agy', accounts:[account('remote')]}];
  let result = snapshot('kimi');
  const f = fixture(data,{fetcher:async (_,request) => {
    if (request.method === 'POST') return {ok:true,json:async () => structuredClone(result)};
  }});
  const observation = () => f.root.querySelector('#client-account-observed').textContent;
  await f.ui.load();
  assert.match(observation(),/remote-machine/);
  await f.ui.start('kimi','quota',['A']);
  assert.match(observation(),/remote-machine/);
  assert.equal(f.calls.length,3);
  await f.ui.local('set-disabled',{agent_id:'kimi',profile_id:'A',disabled:true});
  assert.match(observation(),/remote-machine/);
  assert.equal(f.calls.length,4);
  f.data = snapshot('kimi');
  await f.ui.load(true);
  assert.doesNotMatch(observation(),/remote-machine/);
  f.data = data;
  await f.ui.load();
  assert.match(observation(),/remote-machine/);
  result.management_machine = 'new-owner';
  await f.ui.local('set-disabled',{agent_id:'kimi',profile_id:'A',disabled:true});
  assert.doesNotMatch(observation(),/remote-machine/);
  f.dispose();
});

test('an unavailable observation is not a confirmed empty reading', async () => {
  const f = fixture({...snapshot(), observation_error:'暂未读到其他机器的额度。'});
  await f.ui.load();
  const message = () => f.root.querySelector('#client-account-observed').textContent;
  assert.match(message(),/暂未读到其他机器的额度/);
  assert.doesNotMatch(message(),/尚无新增/);
  f.data=snapshot();
  await f.ui.load();
  assert.match(message(),/尚无新增/);
  assert.doesNotMatch(message(),/暂未读到/);
  f.dispose();
});

test('an older Kimi send without a quota receipt stays complete, only unknown sends warn about repetition',async () => {
  const send={...operation('s','completed'),agent_id:'kimi'};
  const quota={...operation('q','unknown'),action:'quota'};
  const login={...operation('l','not_sent'),action:'login'};
  const f=fixture(snapshot('kimi',[account('A',{last:{send,quota,login}}),account('B',{last:{send:operation('b','unknown')}})]));
  await f.ui.load();
  const a=card(f,'A').textContent, b=card(f,'B').textContent;
  assert.match(a,/发测试消息 · 已完成/);
  assert.match(a,/没有完整的额度补查记录/);
  assert.match(a,/登录 · 未执行/);
  assert.match(a,/单独刷新/);
  assert.doesNotMatch(a,/可能已发送|勿重发/);
  assert.match(b,/可能已发送并消耗额度/);
  assert.match(b,/勿重发/);
  f.dispose();
});

test('uncertain POST response reads owner receipts once and never resubmits', async () => {
  const f = fixture(snapshot(), {fetcher: async url => {if (url.endsWith('/start')) throw Error('synthetic connection loss');}});
  await f.ui.load(); await f.ui.start('grok','send',['A']);
  assert.equal(f.calls.filter(call => call.url.endsWith('/start')).length, 1);
  assert.equal(f.calls.at(-1).url, '/api/client-accounts/receipts'); assert.match(notice(f), /不要重复发送/); f.dispose();
});

test('quota preserves exact units, unknown values and expired reset; failed later query does not erase an old reading', async () => {
  const windows = ['percent','count','credits','tokens','usd'].map((unit,index) => ({label:`window-${index}`, unit, remaining:index === 0 ? null : index * 10, reset_at:'2020-01-01T00:00:00Z'}));
  const data = snapshot('kimi', [account('A',{quota:{windows, source:'saved-fixture', observed_at:'2026-01-01T00:00:00Z'}, last:{quota:operation('quota-1','failed')}})]);
  const f = fixture(data); await f.ui.load();
  for (const expected of ['剩余 未知','剩余 10次','剩余 20积分','剩余 30 tokens','剩余 40 USD','上次预计重置时间已过','失败','saved-fixture']) assert.ok(f.root.textContent.includes(expected), expected);
  assert.equal(f.root.querySelectorAll('.quota-meter').length, 0, 'unknown denominator never becomes a percentage');
  assert.equal(quotaWindowText({remaining:0,unit:'percent',reset_at:'2099-01-01T00:00:00Z'}).value,'剩余 0%');
  f.dispose();
});

test('declared percentage and count denominators produce balance bars without changing their displayed units', async () => {
  const data=snapshot('agy',[account('A',{quota:{source:'fixture',observed_at:'2026-01-01T00:00:00Z',windows:[
    {label:'percentage',unit:'percent',remaining:60,reset_at:null},
    {label:'requests',unit:'count',remaining:3,limit:10,reset_at:null}]}})]);
  const f=fixture(data); await f.ui.load();
  assert.deepEqual(f.root.querySelectorAll('.quota-meter-fill').map(item=>item.style['--quota-fill']),['0.6','0.3']);
  assert.match(f.root.textContent,/剩余 60%/); assert.match(f.root.textContent,/剩余 3次 \/ 10次/); f.dispose();
});

test('live receipt refresh preserves the expanded account and its selected diagnostic disclosure', async () => {
  const data=snapshot('grok',[account('A',{last:{send:operation('send-A','running'),quota:operation('quota-A','completed')}})]);
  const f=fixture(data); await f.ui.load(); const row=card(f,'A'); row.querySelector('details').open=true;
  const evidence=row.querySelectorAll('details').find(item=>item.id.includes('operation-send')); evidence.open=true;
  evidence.querySelector('summary').focus();
  const next=structuredClone(data); next.providers[0].accounts[0].last.send.reason='later observation'; f.data=next; await f.ui.load(true);
  const refreshed=card(f,'A'); assert.equal(refreshed.querySelector('details').open,true);
  assert.equal(refreshed.querySelectorAll('details').find(item=>item.id.includes('operation-send')).open,true);
  assert.equal(refreshed.querySelectorAll('details').find(item=>item.id.includes('operation-quota')).open,false);
  assert.equal(f.document.activeElement.dataset.readerState,evidence.querySelector('summary').dataset.readerState); f.dispose();
});

test('passive pages keep remote accounts read-only and show optional client absence without touching Codex', async () => {
  const f = fixture(); const container = f.document.createElement('div');
  const data = snapshot('agy', []); data.providers[0].installed = false;
  data.observed = [{machine:'remote-fixture',agent_id:'kimi',accounts:[account('remote')]}];
  renderPassive(container,data,{document:f.document,diagnostics:true});
  assert.match(container.textContent,/尚未安装/); assert.match(container.textContent,/请在该机器管理/);
  assert.equal(container.querySelectorAll('a').length,1);
  let count = 0;
  await loadPassive(container,{document:f.document,fetcher:async url => {count++; assert.equal(url,'/api/client-accounts/receipts'); return {ok:false,status:404};}});
  assert.equal(count,1); assert.match(container.textContent,/现有账号功能仍可使用/); assert.match(container.textContent,/remote@fixture/);
  f.dispose();
});

test('Kimi registration requires an explicit region and does not preselect one', async () => {
  const f = fixture(snapshot('kimi',[])); await f.ui.load();
  const form = f.root.querySelector('form'); const region = form.querySelectorAll('select')[0];
  assert.equal(region.value,''); assert.equal(region.required,true);
  form.querySelectorAll('input')[0].value = 'Kimi personal';
  await form.emit('submit'); assert.equal(f.calls.some(call => call.url.endsWith('/add')),false);
  region.value = 'global'; await form.emit('submit');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.calls.find(call => call.url.endsWith('/add')).body.region,'global');
  assert.equal(f.connections,0); f.dispose();
});

test('uninstalled clients keep retained account evidence and controls unavailable', async () => {
  const data = snapshot('agy'); data.providers[0].installed = false;
  const f = fixture(data); await f.ui.load(); assert.ok(card(f,'A'));
  assert.equal(button(card(f,'A'),'登录').disabled,true); assert.match(card(f,'A').textContent,/尚未安装/); f.dispose();
});

test('launch commands render as literal text, copy only, and cannot become markup', async () => {
  const command = "agent-monitor account launch --name '<img src=x onerror=alert(1)>'";
  const f = fixture(snapshot('grok',[account('A',{launch:command})])); await f.ui.load();
  assert.equal(card(f,'A').querySelector('code').textContent,command);
  assert.equal(card(f,'A').querySelectorAll('img').length,0);
  await button(card(f,'A'),'复制启动命令').emit('click'); assert.deepEqual(f.copied,[command]);
  assert.equal(f.calls.length,1); f.dispose();
});

test('A held Kimi query points to the original event and release before rechecking', async () => {
  const reason='登录或配置可能已变化。请在 Monitor 原账号行刷新额度核实身份，未登录时请先登录。';
  const quota = {...operation('q1', 'failed'), action:'quota', reason};
  const unavailable = Object.fromEntries(['login','quota','send','launch','auto'].map(action=>[action,reason]));
  const f = fixture(snapshot('kimi', [account('A',{last:{quota},
    unavailable, hold:{id:'paused',operation_id:quota.id,action:'quota',reason}})]));
  await f.ui.load();
  const a=card(f,'A');
  assert.match(a.textContent,/核对原账号和暂停事件.*解除此账号暂停.*刷新额度/);
  assert.doesNotMatch(a.textContent,/本次刷新额度时/);
  assert.equal(a.textContent.split(reason).length-1,1);
  assert.ok(a.textContent.includes('当时提示「'+reason+'」'));
  for (const [diagnostics,remote] of [[true,false],[false,false],[true,true],[false,true]]) {
    const panel=f.document.createElement('section');
    const data = remote ? {observed:[{agent_id:'kimi',machine:'peer',accounts:f.data.providers[0].accounts}]} : f.data;
    renderPassive(panel,data,{document:f.document,diagnostics});
    assert.equal(panel.textContent.split(reason).length-1,diagnostics ? 1 : 0);
    if (diagnostics) assert.ok(panel.textContent.includes('当时提示「'+reason+'」'));
    assert.equal(panel.textContent.includes('请返回原机'),remote);
    assert.match(panel.textContent,/在账号管理中核对原账号和暂停事件/);
    assert.equal(buttons(panel).length,0);
  }
  // The service recalculates restrictions on the snapshot after release.
  f.data.providers[0].accounts[0].unavailable = {};
  await button(a,'解除此账号暂停').emit('click');
  assert.match(card(f,'A').textContent,/本次刷新额度时/);
  assert.equal(f.calls.some(call=>call.url.endsWith('/start')),false);
  f.dispose();
});

test('Kimi first trust guidance stays with the managed launch command', async () => {
  for (const agent of ['grok', 'kimi']) {
    const f = fixture(snapshot(agent, [account('A',{managed:true,launch:'native-launch'})]));
    await f.ui.load();
    const a = card(f, 'A');
    assert.equal(a.textContent.includes('首次信任项目'), agent === 'kimi');
    await button(a,'复制启动命令').emit('click');
    assert.deepEqual(f.copied,['native-launch']);
    f.dispose();
  }
});

test('passive account details retain a historical quota warning exactly once', () => {
  const f = fixture();
  const container = f.document.createElement('div');
  for (const diagnostics of [false,true]) {
    const row = account('native', {managed:false, quota_historical:true, quota:{
      windows:[{label:'week',unit:'percent',remaining:70}], observed_at:'2026-01-01T00:00:00Z'}});
    renderPassive(container,{observed:[{agent_id:'agy',machine:'peer',accounts:[row]}]}, {document:f.document,diagnostics});
    assert.equal((container.textContent.match(/历史值/g)||[]).length,1);
  }
});

test('restored native account can be found by expected team without claiming a current login', async () => {
  const row = account('native', {identity:null, managed:false, name:'原生默认', bound:false,
    expected_identity:'first@example.org · user-A · team-A', can_observe:true});
  const f = fixture(snapshot('grok',[row]));
  await f.ui.load();
  const search = f.provider('grok').querySelector('input');
  for (const [term,hidden] of [['team-B',true],['user-A',false],['first@example.org',false],['team-A',false]]) {
    search.value = term;
    await search.emit('input');
    assert.equal(card(f,'native').hidden, hidden);
  }
  assert.match(card(f,'native').textContent, /first@example.org · user-A · team-A · 登录身份未核实/);
  f.dispose();
});

test('Grok native account observation gets its own confirmation and cannot send or enroll', async () => {
  const row = account('native', {identity:null, managed:false, name:'原生默认', unregistered:true,
    can_observe:true, setup_only:true, launch:'grok', observe_launch:'agent-monitor client grok native'});
  const f = fixture(snapshot('grok',[row]), {approval:false});
  await f.ui.load();
  const main = card(f,'native');
  assert.equal(button(main,'发测试消息').disabled,true);
  assert.equal(button(main,'刷新额度').disabled,true);
  const control = button(main,'读取当前账号');
  assert.equal(control.disabled,false);
  await control.emit('click');
  assert.equal(f.previews.length,1);
  const preview = f.previews[0];
  assert.equal(preview.payload.approval_action,'observe');
  assert.equal(preview.payload.action,'observe');
  assert.equal(preview.targets[0].account_id,'当前原生登录');
  assert.equal(f.calls.some(call => call.url.endsWith('/start')),false);
  f.dispose();
});

test('Grok reads the current device without promising to find the last observer', async () => {
  const previous = {account_id:'past',workspace:'past-team',email:'old@fixture.invalid',source:'Grok 登录记录'};
  for (const hasEmail of [true, false]) {
    const seen = {...previous, email:hasEmail ? previous.email : null};
    const row = account('native',{identity:null,managed:false,can_observe:true,observed_identity:seen,
      unavailable:{login:"请在原机终端用 grok 登录，再读取当前账号。", send:"此处不能发送。"}});
    const f = fixture(snapshot('grok',[row]), {approval:false}); await f.ui.load();
    const main = card(f,'native');
    assert.doesNotMatch(main.textContent, /请在原机终端用 grok 登录/);
    if (!hasEmail) assert.doesNotMatch(main.textContent, /可在原机刷新额度/);
    await f.ui.start('grok','observe',['native']);
    const {targets} = f.previews.at(-1);
    assert.equal(targets.length, 1);
    assert.equal(targets[0].account_id,'当前原生登录');
    assert.doesNotMatch(JSON.stringify(targets), /old@fixture|past-team/);
    assert.equal(f.calls.some(call=>call.url.endsWith('/start')),false);
    f.dispose();
  }
});

test('one native login or test has a separate consent and cannot use a terminal-only observation', async () => {
  for (const provider of ['grok','agy']) {
    const email = 'first@example.org';
    const who = provider === 'grok' ? {account_id:'person-A',workspace:'team-A',email} : {account_id:email,email};
    const row = account('native',{identity:null,managed:false,login_target:who,
      observed_identity:provider === 'grok' ? who : null,quota:provider === 'agy' ? {observed_email:email,windows:[]} : null,
      native_query_at: '2026-10-01T09:00:00Z', last:{login:{status:'completed',identity:who}}});
    const f = fixture(snapshot(provider,[row]), {approval:false}); await f.ui.load();
    await f.ui.start(provider,'login',['native']);
    const {targets,payload} = f.previews.at(-1);
    assert.equal(payload.allow_shared_login,true);
    assert.equal(payload.allow_shared_send,undefined);
    assert.equal(targets[0].account_id,who.account_id);
    await f.ui.start(provider,'send',['native']);
    const send = f.previews.at(-1).payload;
    assert.equal(send.allow_shared_send,true);
    assert.equal(send.allow_shared_login,undefined);
    assert.equal(send.batch,false);
    assert.equal(f.calls.some(call=>call.url.endsWith('/start')),false);
    f.dispose();
  }
});

test('Grok refresh and enrollment preview bind the original account, team and email, never a send', async () => {
  const {previewEgress} = require('../web/account-egress.js');
  const who = {account_id:'person-A',workspace:'team-A',email:'A@fixture.invalid',source:'Grok 原生登录'};
  const row = account('native',{identity:null,managed:false,observed_identity:who,can_observe:true});
  const f = fixture(snapshot('grok',[row]), {approval:false}); await f.ui.load();
  const main = card(f,'native');
  assert.equal(button(main,'发测试消息').disabled,true);
  const previousDocument = globalThis.document;
  f.document.body = f.document.createElement('body'); globalThis.document = f.document;
  try {
    for (const [action,label] of [['quota','查询所选账号配额'], ['auto','启用所选账号的自动查询']]) {
      await f.ui.start('grok',action,['native']);
      const {targets,payload} = f.previews.at(-1);
      assert.equal(payload.action,action);
      assert.equal(payload.allow_shared_read,true);
      assert.equal(targets[0].account_id,who.account_id);
      for (const changed of [null,0,1,2,'missing']) {
        const login = ['person-A','team-A','a@fixture.invalid'];
        if (typeof changed === 'number') login[changed]='other';
        const result = previewEgress(async()=>({confirmation:'same-preview',checked_host:'test',
          origins:['https://cli-chat-proxy.grok.com'],shared_login:changed==='missing' ? null : login,
          targets:[{host:'chatgpt.com',ip:'192.0.2.1',country_code:'SG',observed_at:1,retry_after_seconds:0}]}),
        targets,new AbortController().signal,payload);
        await new Promise(resolve=>setImmediate(resolve));
        const dialog = f.document.body.querySelector('dialog');
        assert.match(dialog.textContent,/团队 team-A/);
        if (changed === null) {
          if (action==='auto') assert.match(dialog.textContent,/最短间隔一小时/);
          await button(dialog,'确认'+label).emit('click'); assert.equal(await result,'same-preview');
        } else {
          assert.match(dialog.textContent,/共享登录信息已变化/);
          assert.equal(button(dialog,'未能确认设备出口，请关闭后重试').disabled,true);
          await button(dialog,'关闭').emit('click'); assert.equal(await result,null);
        }
      }
    }
    assert.equal(f.calls.some(call=>call.url.endsWith('/start')),false);
  } finally {globalThis.document=previousDocument; f.dispose();}
});

test('one-session agy launch and terminal observation stay independent from account identity', async () => {
  const command = 'agent-monitor client agy native';
  const row = account('native', {identity:null, managed:false, name:'My label', launch:'agy', observe_launch:command,
    quota:{observed_at:'2026-01-01T00:00:00Z', observed_email:'signed-in@example.net', source:'agy 终端状态栏', windows:[
      {label:'weekly',unit:'percent',remaining:93.78,reset_at:'2020-01-01T00:00:00Z'},
      {label:'amount',unit:'unknown',remaining:5,reset_at:null},
      {label:'disabled',unit:'percent',remaining:null,disabled:true,reset_at:null}]}});
  const f = fixture(snapshot('agy',[row])); await f.ui.load();
  const main = card(f,'native');
  assert.deepEqual(main.querySelectorAll('code').map(item=>item.textContent),['agy',command]);
  for (const text of ['复制原命令','复制仅同步读数的命令']) await button(main,text).emit('click');
  assert.ok(!main.textContent.includes('复制按账号统计的命令'));
  assert.deepEqual(f.copied,['agy',command]); assert.equal(f.calls.length,1);
  for (const provider of ['grok','agy']) {
    const during = snapshot(provider,[account('native',{managed:false,launch:provider,identity:null})]);
    during.providers[0].busy = true;
    const busy = fixture(during); await busy.ui.load();
    const entry = card(busy,'native');
    assert.match(entry.textContent,/不按账号分配本次用量/);
    assert.match(entry.textContent,/等当前操作结束/);
    assert.ok(!entry.textContent.includes('复制启动命令'));
    await button(entry,'复制原命令').emit('click');
    assert.deepEqual(busy.copied,[provider]);
    busy.dispose();
  }
  const remote = f.document.createElement('section');
  renderPassive(remote, {observed:[{machine:'other',agent_id:'agy',accounts:[row]}]}, {document:f.document});
  for (const item of [main,remote]) {
    for (const part of ['My label','登录身份未核实','signed-in@example.net','agy 终端状态栏','剩余 93.78%','剩余 5（单位未说明）','此额度已停用','上次预计重置时间已过']) {
      assert.ok(item.textContent.includes(part),part);
    }
    assert.equal(item.querySelectorAll('.quota-meter').length,1);
  }
  assert.equal(remote.querySelectorAll('button').length,0);
  assert.equal(button(main,'发测试消息').disabled,true);
  f.dispose();
});

test('a fresh reading preserves the open label draft but a new stored name supersedes it', async () => {
  for (const agent of ['agy','kimi']) {
    const row = account('native',{managed:false, name:'Current', quota:{
      windows:[{label:'test', unit:'percent', remaining:80}], observed_at:'2026-07-01T00:00:00Z'}});
    const f = fixture(snapshot(agent,[row]));
    await f.ui.load();
    const field = () => card(f,'native').querySelector('.client-name-edit').querySelector('input');
    const original = field();
    original.value='Draft'; original.focus();
    const saved = f.data.providers[0].accounts[0];
    saved.quota.observed_at='2026-07-02T00:00:00Z';
    await f.ui.load(true);
    assert.equal(field().value,'Draft');
    saved.quota.windows[0].remaining=70;
    await f.ui.load();
    assert.equal(field().value,'Draft');
    assert.equal(field(),original);
    assert.equal(f.document.activeElement,original);
    assert.ok(card(f,'native').textContent.includes('剩余 70%'));
    saved.quota=null; saved.quota_notice='额度记录损坏';
    await f.ui.load(true);
    assert.ok(card(f,'native').textContent.includes('额度记录损坏'));
    assert.equal(field().value,'Draft');
    saved.name='Renamed';
    await f.ui.load();
    assert.equal(field().value,'Renamed');
    assert.equal(f.previews.length,0);
    f.dispose();
  }
});

test('a held managed account shows one notice and blocks operations until released', async () => {
  const reason = '账号使用中，退出后按自动查询周期补查。';
  const data = snapshot('kimi', [account('A', {automatic:true, quota_notice:reason,
    unavailable:{login:reason, send:reason, quota:reason}}), account('B')]);
  const f = fixture(data); await f.ui.load();
  const a = () => card(f, 'A');
  assert.equal(a().textContent.split(reason).length - 1, 1);
  assert.ok(!button(a(), '关闭自动查询').disabled);
  for (const action of ['登录','发测试消息','刷新额度']) {
    assert.ok(button(a(), action).disabled);
    assert.ok(!button(card(f, 'B'), action).disabled);
  }
  f.data.providers[0].accounts[0].unavailable = {};
  delete f.data.providers[0].accounts[0].quota_notice;
  await f.ui.load(true);
  assert.ok(!a().textContent.includes(reason) && !button(a(), '刷新额度').disabled);
  assert.equal(f.previews.length,0);
  f.dispose();
});

test('fixed owner reading becomes stale on reload without replacing the open card', async () => {
  const now = Date.now;
  try {
    for (const agent of ['agy','kimi']) {
      const row = account('native', {quota:{windows:[{label:'weekly',unit:'percent',remaining:70,reset_at:'2030-01-01T00:00:00Z'}]}});
      const f = fixture(snapshot(agent,[row]));
      Date.now = () => Date.parse('2029-12-31T23:59:00Z');
      await f.ui.load();
      const first = card(f,'native');
      first.querySelector('details').open=true;
      assert.ok(first.textContent.includes('预计重置') && !first.textContent.includes('已过'));
      Date.now = () => Date.parse('2030-01-01T00:00:01Z');
      await f.ui.load(true);
      assert.equal(card(f,'native'),first);
      assert.ok(first.textContent.includes('上次预计重置时间已过'));
      assert.equal(first.querySelectorAll('.is-stale').length,1);
      assert.equal(f.previews.length,0);
      f.dispose();
    }
  } finally { Date.now=now; }
});

test('older in-flight read cannot overwrite a newer acknowledged local mutation', async () => {
  let release; let reads = 0;
  const original = snapshot();
  const f = fixture(original,{fetcher:async url => {
    if (url.endsWith('/receipts') && ++reads === 1) return new Promise(resolve => {release = () => resolve({ok:true,json:async()=>structuredClone(original)});});
  }});
  await f.ui.load(); const oldRead = f.ui.load(true);
  await f.ui.local('set-disabled',{agent_id:'grok',profile_id:'A',disabled:true}); release(); await oldRead;
  assert.equal(f.ui.snapshot().providers[0].accounts[0].disabled,true); f.dispose();
});

test('navigation aborts local waits, retains submitted server work and never calls cancel', async () => {
  const data = snapshot('grok',[account('A',{last:{send:operation('send-1','running')}})]); data.providers[0].busy = true;
  const f = fixture(data); await f.ui.load(); assert.equal(f.timers.size,1);
  f.dispose(); assert.equal(f.timers.size,0); assert.equal(f.calls.some(call=>call.url.endsWith('/cancel')),false);
});

test('identity, URL and action guard include distinct region, account and pause scopes', () => {
  const a = account('A');
  assert.notEqual(accountBinding('one','kimi',a),accountBinding('two','kimi',a));
  assert.notEqual(accountBinding('one','kimi',{...a,region:'global'}),accountBinding('one','kimi',{...a,region:'mainland-cn'}));
  const url = new URL(accountUrl('kimi','a&b','/explore?account=fixture'),'http://fixture');
  assert.equal(url.searchParams.get('profile'),'a&b'); assert.equal(url.searchParams.get('return'),'/explore?account=fixture');
  assert.equal(actionBlocked(snapshot().providers[0],a,'send'),'');
  assert.match(actionBlocked(snapshot().providers[0],{...a,identity:null},'send'),/身份未核实/);
  assert.match(actionBlocked({...snapshot().providers[0],pause:{reason:'shared'}},a,'send'),/shared/);
});

test('server eligible limits continuation without losing original remaining members or order', async () => {
  const data = snapshot(); const provider = data.providers[0];
  provider.batches.send = {id:'batch-1',action:'send',remaining:['C','B','A'],eligible:['A','C'],
    items:['A','B','C'].map(id=>({profile_id:id,name:id,operation:operation(id,'not_sent')}))};
  assert.deepEqual(continuationTargets(provider,provider.batches.send),['C','A']);
  const f = fixture(data); await f.ui.load();
  assert.match(f.root.textContent,/B 暂不续办：服务端尚未允许/);
  await button(f.root,'继续未发送账号').emit('click');
  assert.deepEqual(f.calls.find(call=>call.url.endsWith('/start')).body.profile_ids,['C','A']);
  assert.deepEqual(f.ui.snapshot().providers[0].batches.send.remaining,['C','B','A']);
  const noEligible = structuredClone(data); noEligible.providers[0].batches.send.eligible=[]; f.data=noEligible; await f.ui.load(true);
  assert.equal(button(f.root,'继续未发送账号').disabled,true); f.dispose();
});

test('server-approved queued pending member can continue only while the provider is idle', async () => {
  const pending = operation('queued-C','pending');
  const data = snapshot('grok',[account('C',{last:{send:pending}})]); const provider = data.providers[0];
  provider.batches.send={id:'queued-batch',action:'send',remaining:['C'],eligible:['C'],items:[{profile_id:'C',name:'C',operation:pending}]};
  const f=fixture(data); await f.ui.load();
  assert.equal(f.timers.size,0,'an idle queued batch does not poll forever');
  assert.equal(button(f.root,'继续未发送账号').disabled,false);
  assert.equal(button(card(f,'C'),'发测试消息').disabled,true,'a new single send is not continuation');
  await button(f.root,'继续未发送账号').emit('click'); assert.deepEqual(f.calls.find(call=>call.url.endsWith('/start')).body.profile_ids,['C']);
  provider.busy=true; assert.deepEqual(continuationTargets(provider,provider.batches.send),[]); f.dispose();
});

test('login challenge stays in initiating page memory and disappears when the saved login settles', async () => {
  const data = snapshot('kimi',[account('A',{identity:null,region:'global'})]);
  const running = structuredClone(data); running.providers[0].accounts[0].last.login = {id:'login-1',action:'login',status:'running'};
  const f = fixture(data,{fetcher:async url => {
    if (url.endsWith('/start')) return {ok:true,json:async()=>({...structuredClone(running),challenge_token:'PRIVATE-CHALLENGE',operation_id:'login-1'})};
    if (url.endsWith('/challenge')) return {ok:true,json:async()=>({pending:false,challenge:{url:'https://official.fixture.invalid/activate',code:'SECRET-CODE'}})};
  }});
  await f.ui.load(); await f.ui.start('kimi','login',['A']);
  assert.match(card(f,'A').textContent,/SECRET-CODE/);
  assert.equal(card(f,'A').querySelector('a').rel,'noopener noreferrer');
  assert.equal(f.calls.filter(call=>call.url.endsWith('/start')).length,1);
  for (const value of f.storage.values()) for (const secret of ['PRIVATE-CHALLENGE','SECRET-CODE','official.fixture.invalid']) assert.equal(value.includes(secret),false);
  const returned = fixture(running,{storage:f.storage}); await returned.ui.load();
  assert.match(card(returned,'A').textContent,/最初发起的页面/); assert.equal(card(returned,'A').textContent.includes('SECRET-CODE'),false);
  const done = snapshot('kimi',[account('A',{last:{login:{id:'login-1',action:'login',status:'completed'}}})]); f.data = done; await f.ui.load(true);
  assert.equal(card(f,'A').textContent.includes('SECRET-CODE'),false);
  f.dispose(); returned.dispose();
});

test('login challenge rejects executable URLs and never inserts a link', async () => {
  const data = snapshot('grok',[account('A',{identity:null})]);
  const running = structuredClone(data); running.providers[0].accounts[0].last.login = {id:'login-1',action:'login',status:'running'};
  const f = fixture(data,{fetcher:async url => {
    if (url.endsWith('/start')) return {ok:true,json:async()=>({...structuredClone(running),challenge_token:'PRIVATE',operation_id:'login-1'})};
    if (url.endsWith('/challenge')) return {ok:true,json:async()=>({pending:false,challenge:{url:'javascript:alert(1)',code:'NEVER-SHOW'}})};
  }});
  await f.ui.load(); await f.ui.start('grok','login',['A']);
  assert.equal(card(f,'A').querySelector('a'),null); assert.match(notice(f),/地址未通过检查/);
  assert.equal(f.root.textContent.includes('NEVER-SHOW'),false); f.dispose();
});

test('shared egress dialog names native-client scope without promising Codex behavior', async () => {
  const {previewEgress} = require('../web/account-egress.js');
  const f = fixture(); const previousDocument = globalThis.document;
  f.document.body = f.document.createElement('body'); globalThis.document = f.document;
  try {
    const signal = new AbortController().signal;
    const result = previewEgress(async () => ({confirmation:'approved',checked_host:'device-fixture',origins:['https://api.fixture.invalid'],
      targets:[{host:'chatgpt.com',ip:'192.0.2.1',country_code:'US',observed_at:1,retry_after_seconds:0}]}),
    [{email:'A@fixture.invalid',account_id:'A',region:'global'}],signal,
    {agent_id:'kimi',provider_label:'Kimi Code',management_machine:'owner-fixture',action:'send',approval_action:'batch-start',profile_ids:['A'],batch:false});
    await new Promise(resolve=>setImmediate(resolve));
    const dialog = f.document.body.querySelector('dialog');
    assert.match(dialog.textContent,/Kimi Code/); assert.match(dialog.textContent,/api.fixture.invalid/);
    assert.match(dialog.textContent,/不能证明其他客户端业务域名/);
    assert.match(dialog.textContent,/最多发起 3 次模型请求/); assert.match(dialog.textContent,/每个账号发送 1 条/);
    assert.match(dialog.textContent,/2\.12\.0 限制为单步、单次尝试/);
    assert.equal(dialog.textContent.includes('随机抽取'),false); assert.equal(dialog.textContent.includes('补读一次配额'),false);
    assert.equal(dialog.textContent.includes('ChatGPT 业务'),false);
    await buttons(dialog).find(item=>item.textContent==='确认发送消息').emit('click');
    assert.equal(await result,'approved'); assert.equal(f.document.body.children.length,0);
  } finally {globalThis.document=previousDocument; f.dispose();}
});

test('Kimi quota preview blocks a missing or unsolicited identity recheck', async () => {
  const {previewEgress} = require('../web/account-egress.js');
  const f = fixture(snapshot('kimi')); const previousDocument = globalThis.document;
  f.document.body = f.document.createElement('body'); globalThis.document = f.document;
  try {
    for (const selected of [true, false]) {
      const result = previewEgress(async () => ({confirmation:'must-not-use',checked_host:'test',
        origins:['https://api.fixture.invalid'], ...(selected ? {} : {recheck_identity:true}),
        targets:[{host:'chatgpt.com',ip:'192.0.2.1',country_code:'US',observed_at:1,retry_after_seconds:0}]}),
      [],new AbortController().signal,{agent_id:'kimi',action:'quota',approval_action:'refresh-selected',
        ...(selected ? {recheck_identity:true} : {})});
      await new Promise(resolve=>setImmediate(resolve));
      const dialog = f.document.body.querySelector('dialog');
      assert.match(dialog.textContent,/未确认本次核实范围/);
      assert.equal(button(dialog,'未能确认设备出口，请关闭后重试').disabled,true);
      await button(dialog,'关闭').emit('click');
      assert.equal(await result,null);
    }
  } finally {globalThis.document=previousDocument; f.dispose();}
});

test('native-client egress preview cannot approve missing or non-origin business targets', async () => {
  const {previewEgress} = require('../web/account-egress.js');
  const f = fixture(); const previousDocument = globalThis.document;
  f.document.body = f.document.createElement('body'); globalThis.document = f.document;
  try {
    for (const origins of [[], ['https://api.fixture.invalid/path?secret=value']]) {
      const result = previewEgress(async()=>({confirmation:'must-not-use',checked_host:'device',origins,
        targets:[{host:'chatgpt.com',ip:'192.0.2.1',country_code:'US',observed_at:1,retry_after_seconds:0}]}),
      [],new AbortController().signal,{agent_id:'grok',action:'quota',approval_action:'refresh-selected'});
      await new Promise(resolve=>setImmediate(resolve));
      const dialog = f.document.body.querySelector('dialog');
      assert.equal(buttons(dialog).find(item=>item.textContent==='未能确认设备出口，请关闭后重试').disabled,true);
      assert.equal(dialog.textContent.includes('secret=value'),false);
      await button(dialog,'关闭').emit('click'); assert.equal(await result,null);
    }
  } finally {globalThis.document=previousDocument; f.dispose();}
});

const localRuntime = {local_network:true, statistics_source:'hub',local_account_machine:'local-fixture',hub_url:'http://hub.fixture.invalid'};
function pageFixture(options={}) {
  const f=fixture(); f.ui.dispose();
  f.window.location=new URL(`http://127.0.0.1:5555/accounts${options.query || ''}`);
  const hub=snapshot('grok',[account('A')]); hub.management_machine='hub-fixture';
  const local=snapshot('grok',[account('A')]); local.management_machine='local-fixture';
  const calls=[], connections=[], previews=[], cleanups=[], intervals=[];
  const env={...f,hub,local,calls,connections,previews,localAvailable:options.localAvailable !== false};
  const fetcher=async (url,request={})=> {
    const body=request.body?JSON.parse(request.body):null; calls.push({url,request,body});
    if (options.fetcher) {const result=await options.fetcher(url,request,body,env); if(result) return result;}
    const isLocal=url.startsWith('/api/local-client-accounts');
    assert.ok(isLocal || url.startsWith('/api/client-accounts') || url==='/api/codex-accounts/network-status',url);
    assert.equal(request.headers['X-Agent-Monitor'],url.startsWith('/api/codex-accounts')?'codex-accounts':'action');
    if(isLocal && !env.localAvailable) return {ok:false,status:404,json:async()=>({error:'local owner unavailable'})};
    if(url.endsWith('/network-status')) return {ok:true,json:async()=>({connected:true,label:'synthetic-device'})};
    return {ok:true,json:async()=>structuredClone(isLocal?local:hub)};
  };
  const monitor={pageScope:()=>()=>true,onPageCleanup:fn=>cleanups.push(fn),pageInterval:fn=>intervals.push(fn)};
  env.start=()=>createAccountPage({root:f.root,document:f.document,window:f.window,fetcher,monitor,runtime:options.runtime || localRuntime,
    createDeviceConnection:settings=>{connections.push(settings); return async()=>{const connection={id:'device',capability:'CAPABILITY'}; await settings.request('network-status',{connection}); return connection;};},
    previewEgress:async (_request,targets,signal,payload)=>{previews.push({targets,signal,payload}); return options.preview?options.preview({targets,signal,payload}):'ONE-TIME';}});
  env.cleanup=()=>{cleanups.forEach(fn=>fn());f.dispose();};
  return env;
}

test('local-owner selector requires all runtime and exact loopback-origin conditions', () => {
  const location=new URL('http://127.0.0.1:5555/accounts');
  assert.equal(hasLocalAccountOwner(localRuntime,location),true);
  for(const change of [{local_network:false},{statistics_source:'local'},{local_account_machine:''}]) assert.equal(hasLocalAccountOwner({...localRuntime,...change},location),false);
  for(const href of ['http://localhost:5555/accounts','https://127.0.0.1:5555/accounts','http://192.0.2.1/accounts']) assert.equal(hasLocalAccountOwner(localRuntime,new URL(href)),false);
});

test('passive local and Hub readings deduplicate by machine/provider with local precedence and owner-bound links', async()=>{
  const f=fixture(); const container=f.document.createElement('div');
  const hub=snapshot(); hub.management_machine='hub-fixture'; hub.observed=[{machine:'local-fixture',agent_id:'grok',accounts:[account('old-copy')]}];
  const local=snapshot('grok',[account('local-A')]);local.management_machine='local-fixture';
  const merged=mergeReceiptSources(hub,local);
  assert.equal(merged.providers.length,2);assert.equal(merged.observed.length,0);
  const calls=[];
  await loadPassive(container,{document:f.document,location:f.window.location,runtime:localRuntime,fetcher:async(url,request)=>{
    calls.push(url);assert.equal(request.headers['X-Agent-Monitor'],'action');return{ok:true,json:async()=>url.includes('/local-')?local:hub};}});
  assert.deepEqual(new Set(calls),new Set(['/api/client-accounts/receipts','/api/local-client-accounts/receipts']));
  const localLink=container.querySelectorAll('a').find(link=>link.href.includes('profile=local-A'));
  assert.equal(new URL(localLink.href,'http://fixture').searchParams.get('account_owner'),'local');
  assert.equal(container.textContent.includes('old-copy'),false);
  f.dispose();
});

test('passive partial owner failure preserves that owners prior records and updates the other independently', async()=>{
  const f=fixture(),container=f.document.createElement('div');
  const hub=snapshot('grok',[account('hub-A')]);hub.management_machine='hub-fixture';
  const local=snapshot('kimi',[account('local-A')]);local.management_machine='local-fixture';
  let failLocal=false;
  const options={document:f.document,location:f.window.location,runtime:localRuntime,fetcher:async url=>url.includes('/local-')&&failLocal
    ?{ok:false,status:503}:{ok:true,json:async()=>url.includes('/local-')?local:hub}};
  await loadPassive(container,options); failLocal=true;hub.providers[0].accounts[0].name='hub-updated';hub.providers[0].accounts[0].identity.email='updated@fixture.invalid';
  await loadPassive(container,options);
  assert.match(container.textContent,/local-A@fixture/);assert.match(container.textContent,/updated@fixture/);
  assert.match(container.textContent,/local-fixture.*仍显示该机器上次记录/);
  let groups;
  options.onGroups = result => { groups = result; };
  const historical = owner => groups.find(g=>g.account_owner===owner).accounts[0].interruptedReading;
  await loadPassive(container,options);
  assert.equal(historical('local'),true);
  assert.equal(historical('hub'),false);
  failLocal=false;
  const item=local.providers[0].accounts[0];
  for(const [bound,notice,expected] of [[true,null,false],[true,'原授权变化',true],[false,null,true],[true,null,false]]) {
    Object.assign(item,{bound,automatic_notice:notice});
    await loadPassive(container,options);
    assert.equal(historical('local'),expected);
  }
  for (const [automatic,quota_historical] of [[false,true],[true,true],[true,false]]) {
    Object.assign(item,{automatic,quota_historical});
    await loadPassive(container,options);
    assert.equal(historical('local'),quota_historical);
  }
  f.dispose();
});

test('a mismatched local machine is not relabeled as the local owner in passive records', async()=>{
  const f=fixture(),container=f.document.createElement('div'),hub=snapshot(),wrong=snapshot('kimi',[account('wrong-owner')]);
  hub.management_machine='hub-fixture';wrong.management_machine='other-fixture';
  await loadPassive(container,{document:f.document,location:f.window.location,runtime:localRuntime,
    fetcher:async url=>({ok:true,json:async()=>url.includes('/local-')?wrong:hub})});
  assert.match(container.textContent,/返回的管理机器不匹配/);assert.equal(container.textContent.includes('wrong-owner'),false);
  assert.equal(container.querySelectorAll('a').some(link=>link.href.includes('account_owner=local')),false);f.dispose();
});

test('owner switching keeps Hub default, separates drafts and uses only selected API and pairing owner', async()=>{
  const f=pageFixture();const page=await f.start();
  assert.equal(page.owner(),'hub');assert.equal(f.root.querySelector('#client-account-owner-control').hidden,false);
  const select=card(f,'A').querySelector('input[data-client-select]');select.checked=true;await select.emit('change');
  await page.switchOwner('local');assert.equal(page.owner(),'local');
  assert.equal(card(f,'A').querySelector('input[data-client-select]').checked,false);
  await page.controller().start('grok','send',['A']);
  assert.equal(f.calls.filter(call=>call.url.endsWith('/start')).at(-1).url,'/api/local-client-accounts/start');
  assert.equal(f.connections.at(-1).accountOwner,'local');
  assert.ok(f.calls.some(call=>call.url==='/api/local-client-accounts/network-status'));
  await page.switchOwner('hub');assert.equal(card(f,'A').querySelector('input[data-client-select]').checked,true);
  await page.controller().start('grok','send',['A']);
  assert.equal(f.calls.filter(call=>call.url.endsWith('/start')).at(-1).url,'/api/client-accounts/start');
  assert.equal(f.connections.at(-1).accountOwner,'hub');assert.ok(f.calls.some(call=>call.url==='/api/codex-accounts/network-status'));
  assert.equal(f.storage.size,2);for(const value of f.storage.values())assert.equal(value.includes('CAPABILITY'),false);
  f.cleanup();
});

test('an explicit unavailable local target never silently falls back to Hub', async()=>{
  const f=pageFixture({query:'?account_owner=local&agent=grok&profile=A',localAvailable:false});const page=await f.start();
  assert.equal(page.controller(),null);assert.equal(f.calls.some(call=>call.url==='/api/client-accounts'),false);
  assert.match(notice(f),/未读取或操作其他机器/);assert.equal(f.root.querySelector('#client-account-owner-control').hidden,true);f.cleanup();
});

test('an unqualified page neither probes nor offers the local owner', async()=>{
  const f=pageFixture({runtime:{...localRuntime,local_network:false}});const page=await f.start();
  assert.equal(page.owner(),'hub');assert.equal(f.calls.some(call=>call.url.includes('/local-')),false);
  assert.equal(f.root.querySelector('#client-account-owner-control').hidden,true);f.cleanup();
});

test('optional local discovery does not delay rendering the default Hub accounts', async()=>{
  let finishLocal;
  const f=pageFixture({fetcher:async(url,_request,_body,env)=>{
    if(url==='/api/local-client-accounts/receipts')return new Promise(resolve=>{finishLocal=()=>resolve({ok:true,json:async()=>structuredClone(env.local)});});
  }});const pending=f.start();await new Promise(resolve=>setImmediate(resolve));
  assert.ok(card(f,'A'));assert.match(f.root.textContent,/由 hub-fixture 管理/);
  finishLocal();const page=await pending;assert.equal(page.owner(),'hub');f.cleanup();
});

test('switching owners rejects an old pending preview and never spends its confirmation on either API', async()=>{
  let finishPreview;
  const f=pageFixture({preview:()=>new Promise(resolve=>{finishPreview=resolve;})});const page=await f.start();
  const pending=page.controller().start('grok','send',['A']);
  for(let count=0;count<20&&!finishPreview;count++)await new Promise(resolve=>setImmediate(resolve));
  assert.ok(finishPreview);const previousConnection=f.connections.at(-1);
  await page.switchOwner('local');assert.equal(previousConnection.controller.signal.aborted,true);
  finishPreview('OLD-APPROVAL');await pending;
  assert.equal(f.calls.some(call=>call.url.endsWith('/start')),false);assert.equal(page.owner(),'local');f.cleanup();
});

test('late Hub receipt cannot replace the selected local owner and local failure does not fall back', async()=>{
  let finishOld,hold=false;
  const f=pageFixture({fetcher:async(url,_request,_body,env)=>{
    if(hold&&url==='/api/client-accounts/receipts')return new Promise(resolve=>{finishOld=()=>resolve({ok:true,json:async()=>structuredClone(env.hub)});});
  }});const page=await f.start();hold=true;const pending=page.controller().load(true);
  await page.switchOwner('local');finishOld();await pending;
  assert.equal(page.controller().snapshot().management_machine,'local-fixture');
  f.localAvailable=false;const count=f.calls.length;await page.controller().load(true);
  assert.equal(f.calls.slice(count).every(call=>call.url.startsWith('/api/local-client-accounts')),true);
  assert.equal(page.controller().snapshot().management_machine,'local-fixture');assert.match(notice(f),/local owner unavailable/);f.cleanup();
});

test('switching owners discards the initiating login challenge without cancelling the saved login', async()=>{
  const f=pageFixture({query:'?account_owner=local',fetcher:async(url,_request,_body,env)=>{
    if(url==='/api/local-client-accounts/start'){
      env.local.providers[0].accounts[0].last.login={id:'local-login',action:'login',status:'running'};
      return {ok:true,json:async()=>({...structuredClone(env.local),challenge_token:'OWNER-SECRET',operation_id:'local-login'})};
    }
    if(url==='/api/local-client-accounts/challenge')return {ok:true,json:async()=>({pending:false,challenge:{url:'https://official.fixture.invalid/activate',code:'OWNER-CODE'}})};
  }});f.local.providers[0].accounts[0].identity=null;
  const page=await f.start();await page.controller().start('grok','login',['A']);
  assert.match(card(f,'A').textContent,/OWNER-CODE/);
  assert.equal(page.controller().snapshot().challenge_token,undefined);
  await page.switchOwner('hub');assert.equal(f.root.textContent.includes('OWNER-CODE'),false);
  await page.switchOwner('local');assert.equal(f.root.textContent.includes('OWNER-CODE'),false);
  assert.match(card(f,'A').textContent,/最初发起的页面/);
  assert.equal(f.calls.filter(call=>call.url.endsWith('/challenge')).length,1);
  assert.equal(f.calls.some(call=>call.url.endsWith('/cancel')),false);
  for(const value of f.storage.values())for(const secret of ['OWNER-CODE','OWNER-SECRET'])assert.equal(value.includes(secret),false);
  f.cleanup();
});

test('the real device pairing helper adds local ownership only for a local account selection', async()=>{
  const {createDeviceConnection}=require('../web/device-connection.js');
  const previousWindow=globalThis.window, previousLocation=globalThis.location;
  try{
    for(const accountOwner of ['hub','local']){
      let popup;const listeners=new Map();globalThis.location={origin:'http://127.0.0.1:5555'};
      globalThis.window={open:url=>(popup={url,closed:false,close(){this.closed=true;}}),addEventListener:(kind,fn)=>listeners.set(kind,fn),removeEventListener:kind=>listeners.delete(kind)};
      const controller=new AbortController();const requireDevice=createDeviceConnection({accountOwner,controller,request:async()=>({connected:true})});
      const result=requireDevice();const url=new URL(popup.url);
      assert.equal(url.searchParams.get('account_owner'),accountOwner==='local'?'local':null);
      assert.equal(url.searchParams.get('origin'),'http://127.0.0.1:5555');
      controller.abort();await assert.rejects(result,{name:'AbortError'});assert.equal(popup.closed,true);assert.equal(listeners.size,0);
    }
  }finally{globalThis.window=previousWindow;globalThis.location=previousLocation;}
});
