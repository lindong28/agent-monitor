const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const scripts = ['charts', 'quota', 'network', 'sessions', 'collection', 'overview', 'app', 'pivot'];
function platform() {
  const timers = new Set(), cleared = [];
  const context = {
    URL, URLSearchParams, Date, Intl, AbortController, console,
    document: {readyState: 'loading', addEventListener() {},
      querySelector: () => null, querySelectorAll: () => []},
    window: {location: new URL('http://fixture/'),
      setInterval(handler, interval) {const id = {handler, interval}; timers.add(id); return id;},
      clearInterval(id) {cleared.push(id); timers.delete(id);}},
    fetch() {throw Error('bootstrap must not fetch before initialization');},
  };
  return {context, timers, cleared};
}
// Execute exactly the classic browser resources, without CommonJS or source rewriting.
for (const file of fs.readdirSync(path.join(root, 'web')).filter(name => name.endsWith('.html'))) {
  const html = fs.readFileSync(path.join(root, 'web', file), 'utf8');
  let previous = -1;
  for (const name of scripts) {
    const position = html.indexOf(`<script src="/web/${name}.js"></script>`);
    assert(position > previous, `${file}: ${name} must load after its dependencies`);
    previous = position;
  }
}
const first = platform();
vm.createContext(first.context);
for (const name of scripts) vm.runInContext(fs.readFileSync(path.join(root, 'web', name + '.js'), 'utf8'), first.context, {filename: name + '.js'});
const ui = first.context.window.AgentMonitor;
for (const name of ['initOverview', 'initSessions', 'initCollection', 'initNetwork']) assert.equal(typeof ui[name], 'function');
assert.equal(typeof first.context.window.AgentMonitorPivot.init, 'function');
const current = ui.pageScope();
let cleaned = 0, destroyed = 0;
ui.pageInterval(() => {}, 30000);
ui.pageInterval(() => {}, 1000);
ui.onPageCleanup(() => cleaned++);
first.context.window.ttWebCharts.fixture = {destroy() {destroyed++;}};
assert.equal(current(), true);
ui.endPageLifetime();
assert.equal(current(), false);
assert.equal(first.timers.size, 0);
assert.equal(first.cleared.length, 2);
assert.equal(cleaned, 1);
assert.equal(destroyed, 1);
ui.endPageLifetime();
assert.equal(cleaned, 1);
assert.equal(destroyed, 1);
assert.equal(ui.pageScope()(), true);
// Each app owns its own state even though Node caches the module factories.
const second = platform(), third = platform();
const createApp = require('../web/app.js');
const two = createApp(second.context), three = createApp(third.context);
two.quotaFilter.provider = 'codex';
two.sessionsView.rows.push({session_id: 'only-two'});
assert.equal(three.quotaFilter.provider, 'all');
assert.equal(three.sessionsView.rows.length, 0);
assert.notEqual(second.context.window.ttWebCharts, third.context.window.ttWebCharts);
// A missing dependency must fail, so this fixture cannot pass on an empty bootstrap.
const incomplete = platform();
vm.createContext(incomplete.context);
assert.throws(() => vm.runInContext(fs.readFileSync(path.join(root, 'web/app.js'), 'utf8'), incomplete.context));
console.log('browser scripts: 9 pages; lifetime: 2 timers, 2 teardowns; independent app instances: 2; missing dependency: rejected');
two.sessionsView.rows = Array.from({length:151}, (_, index) => ({session_id:`id-${index}`, title:index === 150 ? '中文 Recovery Task' : 'other'}));
two.sessionsView.search = 'ID-150';
assert.deepEqual(two.filteredSessions().map(row=>row.session_id), ['id-150']);
two.sessionsView.search = '中文 recovery';
assert.deepEqual(two.filteredSessions().map(row=>row.session_id), ['id-150']);
two.sessionsView.search = 'missing';
assert.equal(two.filteredSessions().length, 0);
two.sessionsView.search = ' ';
assert.equal(two.filteredSessions().length, 151);
const resetUi = require('../web/quota.js')({platform:second.context, fmtAbs:()=>'recorded-time'});
assert.match(resetUi.resetText(1, 2000), /预计.*已过/);
assert.doesNotMatch(resetUi.resetText(1, 2000), /已于.*重置/);
assert.match(resetUi.resetText(3, 2000), /预计/);


// Exercise the shared recovery consumer with scoped and legacy HTTP contracts.
(async () => {
  function element(tag) {
    let text = '';
    return {tag, children: [], attrs: {}, listeners: {}, hidden: false, disabled: false,
      set textContent(value) {text = String(value); this.children = [];},
      get textContent() {return text + this.children.map(child => child.textContent).join('\n');},
      setAttribute(key, value) {this.attrs[key] = value;},
      append(...children) {this.children.push(...children);},
      appendChild(child) {this.children.push(child); return child;},
      replaceChildren(...children) {text = ''; this.children = children;},
      addEventListener(key, handler) {this.listeners[key] = handler;},
      click() {return this.listeners.click?.();},
    };
  }
  const flatten = node => [node, ...node.children.flatMap(flatten)];
  const action = (panel, name) => flatten(panel).find(node => node.attrs['data-recovery-action'] === name);
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const calls = [], approvals = [];
  let saved = 0;
  let events = 0;
  let immediateRefusal, loseReply = false, previewFailure;
  const profile = 'monitor-00000000-0000-4000-8000-000000000001';
  let value = {machine: 'self', observed_at: '2026-11-07T00:00:00Z', active: null,
    pause_scope: 'account', pause: {id: 'pause-a', failure: {
      stage: 'quota_read', kind: 'rpc_error', http_status: 401, upstream_code: 'token_revoked'}},
    account: {account_id: 'workspace-a', account_label: 'a@example.test', quota_profile: profile,
      source: 'managed', auth_recovery_available: true}};
  const ui = require('../web/quota.js')({platform: {
    document: {createElement: element, dispatchEvent() {events++;}},
    window: {AgentMonitor: {onPageCleanup() {}, previewUpstream: async (targets, options) => {
      if (previewFailure) throw previewFailure;
      approvals.push({targets, options}); return 'fixture-confirmation';
    }}},
    fetch: async (url, options = {}) => {
      calls.push({url, options});
      if (options.method === 'POST' && loseReply) throw new Error('reply lost');
      if (options.method === 'POST' && immediateRefusal) {
        return {ok: false, status: 409, json: async () => ({ok: false, started:false, reason:"route_changed",
          retry_after_seconds:19, error: immediateRefusal})};
      }
      return {ok: true, status: 200, json: async () => options.method === 'POST' ? {ok: true} : value};
    },
  }, formatDate: String});
  const panel = ui.createRecoveryPanel('self', {profile, pauseScope: 'account', appendLoginControls() {},
    getConnection: async () => ({id:'fixture',capability:'fixture'}), onSaved: () => {saved++;}});
  await tick();
  const query = new URL(calls[0].url, 'http://fixture').searchParams;
  assert.equal(query.get('profile'), profile);
  assert.equal(query.get('pause_scope'), 'account');
  assert.equal(action(panel, 'probe').textContent, '刷新认证并检查配额');
  await action(panel, 'probe').click();
  const recovery = calls.find(call => call.options.method === 'POST');
  assert.equal(JSON.parse(recovery.options.body).pause_scope, 'account');
  assert.deepEqual(approvals[0].options.approval_scope,
    ['self', 'workspace-a', 'a@example.test', 'profile:' + profile, 'renew_auth', 'account']);
  assert.equal(events, 2, 'status refresh emits the existing owning-view update event');
  value = {...value, account: {...value.account, auth_recovery_available: false,
    local_commit: {operation_id: 'operation-a', pause_id: 'pause-a'}},
    pause: {id: 'pause-a', failure: {stage: 'recovery_commit'}}};
  await panel.refresh();
  assert.equal(action(panel, 'commit').hidden, false);
  await action(panel, 'commit').click();
  const commit = calls.find(call => call.url === '/api/codex-accounts/commit-recovery');
  assert.equal(JSON.parse(commit.options.body).pause_scope, 'account');
  assert.equal(approvals.length, 1, 'local save needs no upstream preview');
  assert.equal(saved, 2, "successful recovery and local commit both refresh saved quota consumers");
  const managedState = value;
  const managedCalls = [...calls];
  for (const source of ['default', 'configured']) {
    calls.length = 0;
    value = {...managedState, pause_scope: undefined, pause: {id: 'pause-native', failure: {
      stage: 'quota_read', kind: 'rpc_error', http_status: 401, upstream_code: 'token_expired'}}, account: {
      account_id: 'native-workspace', account_label: 'native@example.test', source,
      quota_profile: '', auth_recovery_available: true, source_digest: 'a'.repeat(64)}};
    const native = ui.createRecoveryPanel('self');
    await tick();
    assert.equal(action(native, 'probe').textContent, '刷新认证并检查配额');
    await action(native, 'probe').click();
    const posted = JSON.parse(calls.find(call => call.options.method === 'POST').options.body);
    assert.equal(posted.source_digest, 'a'.repeat(64));
    assert.equal(posted.mode, 'renew_auth');
    assert.deepEqual(approvals.at(-1).options.approval_scope,
      ['self', 'native-workspace', 'native@example.test', 'source:native', 'renew_auth', 'a'.repeat(64)]);
  }
  immediateRefusal = '设备网络已变化，出口确认失效；请重新查看出口并确认。';
  value = {...managedState, pause:{id:'pause-a', failure:{stage:'quota_read', kind:'rpc_error',
    http_status:401, upstream_code:'token_revoked'}},
    account:{...managedState.account, local_commit:null, auth_recovery_available:true}};
  await panel.refresh();
  await action(panel, 'probe').click();
  assert.match(panel.textContent, /Monitor HTTP 409/);
  assert(panel.textContent.includes(immediateRefusal));
  const submittedCount = calls.filter(call => call.options.method === 'POST').length;
  await panel.refresh();
  assert(panel.textContent.includes(immediateRefusal));
  assert.match(panel.textContent, /19 秒/);
  assert(action(panel, 'probe').disabled);
  await action(panel, 'probe').click();
  assert.equal(calls.filter(call => call.options.method === 'POST').length, submittedCount);
  value.network_context = {operation_id:'updated'};
  await panel.refresh();
  assert(!panel.textContent.includes(immediateRefusal));
  assert.match(panel.textContent, /原检查未启动.*任务已变化/);
  await panel.refresh();
  assert.match(panel.textContent, /原检查未启动.*任务已变化/);
  assert(!action(panel, 'probe').disabled);
  previewFailure = new Error("暂未取得当前网络观测", {cause:{reason:'observation_unavailable'}});
  await action(panel, 'probe').click();
  await panel.refresh();
  assert.match(panel.textContent, /暂未取得当前网络观测/);
  assert.doesNotMatch(panel.textContent, /已取消检查/);
  assert.equal(calls.filter(call => call.options.method === 'POST').length, submittedCount);
  previewFailure = null;
  immediateRefusal = undefined;
  const original = {machine:'self', account_id:'workspace-a', account_label:'A@example.test',
    profile, operation_id:'updated', pause_id:'pause-a', pause_scope:'account', mode:'renew_auth'};
  value.last_recovery = {ok:false, observed_at:'2026-01-01T10:00:00Z', request:original};
  await panel.refresh();
  loseReply = true;
  await action(panel, 'probe').click();
  loseReply = false;
  assert.match(panel.textContent, /本次检查结果尚未确认/);
  for (const other of [{machine:'peer'}, {account_id:'workspace-b'}, {account_label:'other@example.test'},
                       {operation_id:'other'}, {pause_id:'other'}, {profile:'another'}, {mode:'probe'}]) {
    value.last_recovery = {ok:true, observed_at:'2026-01-01T10:01:00Z', request:{...original, ...other}};
    await panel.refresh();
    assert.match(panel.textContent, /本次检查结果尚未确认/);
    assert.doesNotMatch(panel.textContent, /当次成功/);
    assert(action(panel, 'probe').disabled);
  }
  const originalPause = value.pause;
  value.pause = null;
  const after = {observed_at:'2026-01-01T10:01:00Z', seven_day_used_pct:8};
  value.last_recovery = {ok:true, observed_at:after.observed_at, request:{...original, operation_id:'other'}};
  await panel.refresh();
  panel.setRecoveryAccount({id:profile.slice(8), last_quota:after,
    operation:{id:'other', stage:'succeeded', quota_status:'observed', after}});
  assert.match(panel.textContent, /未取得该次结果记录/);
  assert.doesNotMatch(panel.textContent, /已复验并保存此账号/);
  value.pause = originalPause;
  value.last_recovery.request = original;
  await panel.refresh();
  assert.doesNotMatch(panel.textContent, /本次检查结果尚未确认/);
  value = {...managedState, last_recovery_refusal: {observed_at: "2026-01-01T10:00:00Z",
    detail: "设备出口确认已失效，请重新预览并确认。"}};
  await panel.refresh();
  assert.match(panel.textContent, /最近一次恢复未启动/);
  assert.match(panel.textContent, /设备出口确认已失效/);
  assert.equal(saved, 2, "a local refusal never reports a new saved result");
  value = {...managedState, pause:{id:'pause-a', source:{action:'login'}}, account:{...managedState.account,
    local_commit:null, login_recovery:{operation_id:'original', pause_id:'pause-a'}},
    last_recovery_refusal:{request_id:'older', detail:'先前的本地拒绝'}};
  await panel.refresh();
  assert.equal(action(panel, 'reauthorize').hidden, false);
  loseReply = true;
  await action(panel, 'reauthorize').click();
  loseReply = false;
  const requestId = JSON.parse(calls.findLast(call => call.options.method === 'POST').options.body).request_id;
  assert.match(requestId, /^[a-f0-9]{32}$/);
  assert.match(panel.textContent, /本次检查结果尚未确认/);
  assert.match(panel.textContent, /当前提交仍待核对/);
  assert.equal(action(panel, 'reauthorize').hidden, true);
  value.last_recovery_refusal = {request_id:requestId, detail:'本次的本地拒绝'};
  await panel.refresh();
  assert.doesNotMatch(panel.textContent, /本次检查结果尚未确认/);
  assert.equal(action(panel, 'reauthorize').hidden, false);
  assert.match(panel.textContent, /本次的本地拒绝/);
  value = managedState;
  calls.splice(0, calls.length, ...managedCalls);
  value = {...value, pause: {id:'local-pause'}, shared_pause: {id:'f'.repeat(32)},
    account: {...value.account, blocked_reason:'shared protection', account_quota_pause:{id:'local-pause'}}};
  await panel.refresh();
  assert.equal(action(panel, 'probe').disabled, true);
  assert.equal(action(panel, 'help').hidden, false);
  await action(panel, 'help').click();
  assert.match(panel.textContent, /先由维护者检查/);
  assert(panel.textContent.includes('agent-monitor upstream-holds resume codex --pause-id '+'f'.repeat(32)));
  for (const [evidence, expected] of [['confirmed_generation_changed', /出口确认已失效/],
    ['prior_connections_only', /轮询中断原因尚未确认/]]) {
    value.account.login_transport_evidence = evidence;
    await panel.refresh();
    assert.match(panel.textContent, expected);
    assert.equal(action(panel, 'reauthorize').hidden, true);
    assert.equal(action(panel, 'probe').disabled, true);
  }
  delete value.account.login_transport_evidence;
  const postsBeforeHelp = calls.filter(call => call.options.method === 'POST').length;
  assert.equal(postsBeforeHelp, 2, 'guidance never acknowledges or queries automatically');
  value = {...value, pause:null, shared_pause:null, account:{...value.account, blocked_reason:null, account_quota_pause:null}};
  await panel.refresh();
  assert.match(panel.children[0].textContent, /此账号当前没有配额暂停/);
  value = {...value, account: {...value.account, quota_profile: 'monitor-other'}};
  await panel.refresh();
  assert.equal(action(panel, 'probe').disabled, true, 'wrong target must fail closed');
  assert.match(panel.textContent, /所选对象不一致/);
  delete value.pause_scope;
  const legacy = ui.createRecoveryPanel('self');
  await tick();
  assert.equal(new URL(calls.at(-1).url, 'http://fixture').searchParams.has('pause_scope'), false);
  value = {...value, pause: {id:'f'.repeat(32)}, account:{...value.account, blocked_reason:'account hold', account_quota_pause:{id:'local-pause'}}};
  await legacy.refresh();
  assert.equal(action(legacy, 'help').hidden, false, 'global panel explains the same layered condition');
  for (const [reason, expected] of [['missing', /未找到.*原账号/], ['identity_changed', /当前登录.*不同/], ['ambiguous', /多个.*来源/], ['source_inconsistent', /配置与凭据身份不一致/]]) {
    value = {...value, pause:{id:'f'.repeat(32)}, account:{account_id:null, account_label:null, resolution_reason:reason}};
    await legacy.refresh();
    assert.match(legacy.textContent, expected);
    assert.equal(action(legacy, 'probe').hidden, true);
    assert.match(legacy.textContent, /已有用量/);
  }
  value = {...value, pause:null, account:{account_id:'current', account_label:'current@example.test'},
    last_recovery:{ok:true, observed_at:'2026-11-10T00:00:00Z',
      request:{machine:'self', account_id:'original', account_label:'original@example.test'}}};
  await legacy.refresh();
  assert.match(legacy.children[3].textContent, /original@example.test/);
  assert.doesNotMatch(legacy.textContent, /检查对象：self · current@example.test/);
  value = {...value, pause:{id:'new-pause', failure:{stage:'quota_read', detail:'CURRENT_FAILURE_MARKER'}}, last_recovery:{...value.last_recovery, ok:false,
    original_pause:{id:'old-pause', at:1700000000, failure:{detail:'ORIGINAL_FAILURE_MARKER'}}}};
  await legacy.refresh();
  assert.match(legacy.textContent, /检查对象：self · current@example.test/);
  assert.match(legacy.children[3].textContent, /original@example.test/);
  assert.match(legacy.textContent, /CURRENT_FAILURE_MARKER/);
  assert.match(legacy.textContent, /ORIGINAL_FAILURE_MARKER/);
  value = {...value, pause:null, last_recovery:{ok:true, observed_at:'2026-11-10T00:00:00Z'}};
  await legacy.refresh();
  assert.match(legacy.textContent, /检查对象未记录/);
  value = {...value, pause:{id:'original-pause'}, last_recovery:null};
  const pinned = ui.createRecoveryPanel('self', {machinePauseId:'original-pause'});
  await tick();
  assert.equal(action(pinned, 'probe').disabled, false);
  value = {...value, pause:{id:'another-pause'}, account:{account_id:'other', account_label:'other@example.test'}};
  await pinned.refresh();
  assert.match(pinned.textContent, /原暂停记录已更新/);
  assert.equal(action(pinned, 'probe').disabled, true);
  const priorApprovals = approvals.length;
  await action(pinned, 'probe').click();
  assert.equal(approvals.length, priorApprovals, 'replacement incident cannot reach egress preview');
  value = {...value, pause:null};
  await pinned.refresh();
  assert.match(pinned.textContent, /原暂停已结束/);
  pinned.dispose();
  // The local save never asks for a new upstream confirmation. A lost
  // response still needs its own login child, parent, event and identity.
  const callsAtSave = calls.length, approvalsAtSave = approvals.length, savesBefore = saved;
  const retained = {...managedState, source_host_identity:'host-a', account:{...managedState.account,
    local_commit:{...managedState.account.local_commit, quota_operation_id:'parent-a',
      reading_observed_at:after.observed_at, mode:'verify_login'}}};
  value = retained;
  const localPanel = ui.createRecoveryPanel('self', {profile, pauseScope:'account',
    appendLoginControls() {}, onSaved:()=>{saved++;}});
  await tick();
  const correct = {ok:true, observed_at:'2026-11-07T00:02:00Z', reading_observed_at:after.observed_at,
    reauthorization_operation_id:'operation-a',
    request:{machine:'self', account_id:'workspace-a', account_label:'a@example.test', profile,
      operation_id:'parent-a', pause_id:'pause-a', pause_scope:'account', mode:'verify_login'}};
  const released = {...retained, pause:null, account:{...retained.account,local_commit:null}};
  loseReply = true;
  value = {...released, last_recovery:{...correct, reauthorization_operation_id:'login-b'}};
  await action(localPanel, 'commit').click();
  loseReply = false;
  localPanel.setRecoveryAccount({id:profile.slice(8), last_quota:after,
    operation:{id:'parent-a', stage:'succeeded', quota_status:'observed', after}});
  for (const diff of [{reauthorization_operation_id:'login-b'}, {request:{pause_id:'pause-b'}},
                      {request:{mode:'reauthorize'}}, {reading_observed_at:'2026-01-01T10:05:00Z'},
                      {request:{machine:'peer'}}, {request:{profile:'monitor-other'}},
                      {request:{account_id:'other'}}, {request:{account_label:'b@example.test'}},
                      {request:{operation_id:'parent-b'}}, {request:{pause_scope:'native'}}]) {
    value = {...released, last_recovery:{...correct, ...diff, request:{...correct.request, ...diff.request}}};
    await localPanel.refresh();
    assert.doesNotMatch(localPanel.textContent, /已复验并保存此账号/);
    assert.match(localPanel.textContent, /本地保存.*未核实/);
    assert.equal(saved, savesBefore);
  }
  value = {...released, source_host_identity:'host-b', last_recovery:correct};
  await localPanel.refresh();
  assert.equal(saved,savesBefore);
  assert.doesNotMatch(localPanel.textContent, /已复验并保存此账号/);
  value = {...released, last_recovery:correct};
  await localPanel.refresh();
  await localPanel.refresh();
  assert.match(localPanel.textContent, /已复验并保存此账号/);
  assert.doesNotMatch(localPanel.textContent, /回执未取得|本地保存.*未核实/);
  assert.equal(saved,savesBefore+1);
  assert.equal(approvals.length,approvalsAtSave);
  assert.equal(calls.slice(callsAtSave).filter(c=>c.options.method==='POST').length,1);
  localPanel.dispose();
  value = retained;
  const reconciled = ui.createRecoveryPanel('self',{profile,pauseScope:'account',
    appendLoginControls(){},onSaved:()=>{
      saved++;
      reconciled.setRecoveryAccount({id:profile.slice(8), last_quota:after,
        operation:{id:'parent-a', stage:'succeeded', quota_status:'observed', after}});
    }});
  await tick();
  loseReply = true;
  value = {...released,last_recovery:correct};
  await action(reconciled,'commit').click();
  loseReply = false;
  assert.equal(saved,savesBefore+2);
  assert.match(reconciled.textContent,/已复验并保存此账号/);
  assert.doesNotMatch(reconciled.textContent,/回执未取得|本地保存.*未核实/);
  const different = {...after,observed_at:'2026-01-01T10:05:00Z'};
  reconciled.setRecoveryAccount({id:profile.slice(8),last_quota:different,
    operation:{id:'parent-a',stage:'succeeded',quota_status:'observed',after:different}});
  assert.doesNotMatch(reconciled.textContent,/已复验并保存此账号/);
  assert.equal(approvals.length,approvalsAtSave);
  assert.equal(calls.slice(callsAtSave).filter(c=>c.options.method==='POST').length,2);
  reconciled.dispose();
  const queued = {...managedState, pause:{id:'pause-a', source:{action:'login'}}, account:{...managedState.account,
    local_commit:null, login_recovery:{operation_id:'parent-a', pause_id:'pause-a'}},
    last_recovery_refusal:{request_id:'new', detail:'排队时网络变化', reason:'route_changed', retry_after_seconds:20,
      pause_id:'pause-a', operation_id:'parent-a', observed_at:'2026-11-07T00:00:00Z'}};
  value = {...queued, observed_at:'2026-11-07T00:00:09Z'};
  const queuedPanel = ui.createRecoveryPanel('self',{profile,pauseScope:'account',appendLoginControls(){}});
  await tick();
  assert.match(queuedPanel.textContent, /还需等待 11 秒/);
  assert.equal(action(queuedPanel,'reauthorize').disabled,true);
  value = {...queued, observed_at:'2026-11-07T00:00:21Z'};
  await queuedPanel.refresh();
  assert.equal(action(queuedPanel,'reauthorize').disabled,false);
  assert.match(queuedPanel.textContent, /重新预览出口/);
  queuedPanel.dispose();
  panel.dispose(); legacy.dispose();

  global.document = {createElement:element};
  global.window = {AgentMonitor:{formatDate:String,latestCodexQuotaReading:()=>null}};
  const {renderAccountBatch} = require('../web/codex-accounts.js');
  const controls = {root:{querySelector:()=>null},batchHelp:{replaceChildren(){}}};
  for (const key of ['batchStart','batchNext','batchRetry','batchStatus','blockedReason']) controls[key]={};
  const state = {accounts:[{id:'paused',email:'a@example.test',eligible:true,has_credentials:true,account_quota_pause:{id:'p'}}],
    selectedIds:new Set(['paused']),batch:null,busy:false,upstreamPause:null};
  renderAccountBatch(state,controls);
  assert.equal(controls.batchStart.disabled,true);
  assert.match(controls.blockedReason.textContent,/恢复此账号的额度查询/);
  state.batch={id:'b',created_at:'2026-11-07T00:00:00Z',items:[{profile_id:'paused',operation:{message_status:'not_sent'}}]};
  renderAccountBatch(state,controls);
  assert.equal(controls.batchRetry.disabled,true);
  state.accounts[0].account_quota_pause=null;
  renderAccountBatch(state,controls);
  assert.equal(controls.batchStart.disabled,false);
  assert.equal(controls.batchRetry.disabled,false);
  console.log('recovery consumer: account/global selection; auth confirmation binding; local commit; wrong-target rejection');
})().catch(error => {console.error(error); process.exitCode = 1;});
