import json
import re
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

def app_source():
    return "\n".join((ROOT / "web" / name).read_text() for name in ("app.js", "charts.js", "quota.js", "network.js", "sessions.js", "collection.js", "overview.js"))


class WebStaticTests(unittest.TestCase):
    def test_send_admission_and_quota_refresh_recovery(self):
        script = r'''
const assert = require('assert');
const {renderAccountBatch, accountSendBlocked} = require('./web/codex-accounts.js');
const node = () => ({textContent:'', hidden:false, disabled:false, children:[], append(...n){this.children.push(...n)}, replaceChildren(...n){this.children=n}});
global.document = {createElement:node};
global.window = {AgentMonitor:{formatDate:x=>x, latestCodexQuotaReading:()=>null}};
const nodes = {};
const root = {querySelector:id=>nodes[id] ||= node()};
const controls = {root};
for (const key of ['batchStart','batchNext','batchRetry','batchStatus','batchHelp','blockedReason']) controls[key]=node();
const account = {id:'a',email:'a@example.test',has_credentials:true,eligible:true,restrictions:{quota:{}}};
const other = {id:'b',email:'b@example.test',has_credentials:true,eligible:true};
const unsent = {message_status:'not_sent',stage:'failed'};
const state = {accounts:[account,other],selectedIds:new Set(['a']),unavailable:[],busy:false};
const render = () => renderAccountBatch(state,controls);
render();
assert(controls.batchStart.disabled, 'new batch must reject a quota-held selection');
assert(controls.blockedReason.textContent.includes('刷新配额'));
state.batch = {id:'batch',created_at:'2026-01-01T00:00:00Z',items:[{profile_id:'a',operation:unsent}]};
render();
assert(controls.batchNext.disabled && controls.batchRetry.disabled);
assert(nodes['#codex-batch-continuation-blocked'].textContent.includes('刷新配额'));
account.last_quota={observed_at:'2020-01-01T00:00:00Z',seven_day_resets_at:1600000000,seven_day_used_pct:100};
account.restrictions.quota.created_at='2020-01-01T00:00:00Z'; render();
assert(!controls.batchNext.disabled && !controls.batchRetry.disabled, 'expired history permits a fresh send preflight');
account.last_quota.observed_at=new Date().toISOString();render();
assert(controls.batchNext.disabled && controls.batchRetry.disabled, 'a fresh denial stays effective even with an old reset timestamp');
account.last_quota={observed_at:'2020-01-01T00:00:00Z',five_hour_used_pct:100,five_hour_resets_at:1600000000,
 seven_day_used_pct:20,seven_day_resets_at:4102444800};render();
assert(!controls.batchNext.disabled && !controls.batchRetry.disabled, 'an unfilled weekly window does not block an expired five-hour hold');
account.last_quota.seven_day_used_pct=100;render();assert(controls.batchNext.disabled);
account.last_quota=null;
state.selectedIds.add('b'); render();
assert(controls.batchNext.disabled, 'mixed selection must explain held members');
for (const restrictions of [{authentication:{}},{unknown:{}},{rate_limit:{}},{login_rate_limit:{}}]) {
  account.restrictions=restrictions;render();
  assert(controls.batchNext.disabled && controls.batchRetry.disabled);
}
account.restrictions={}; render();
assert(!accountSendBlocked(account));
assert(!controls.batchNext.disabled && !controls.batchRetry.disabled, 'confirmed recovery enables explicit continuation');
account.account_quota_pause={};render();assert(controls.batchNext.disabled && controls.batchRetry.disabled);
delete account.account_quota_pause;
state.selectedIds=new Set(['b']);account.restrictions={quota:{}};render();
assert(!controls.batchNext.disabled, 'independent selection remains available');
account.disabled=true;render();assert(!controls.batchRetry.disabled, 'disabled members are skipped without blocking healthy continuation');
delete account.disabled;
for (const message_status of ['succeeded','unknown','failed']) {
 state.batch.items[0].operation={stage:'failed',message_status};render();assert(controls.batchRetry.hidden, message_status);
}
'''
        subprocess.run(['node', '-e', script], cwd=ROOT, check=True, capture_output=True, text=True)

    def test_codex_latest_plan_replaces_old_login_plan(self):
        script = r'''
const assert = require('assert');
function node(tag) {
  let ownText = '';
  const item = {tagName: tag.toUpperCase(), children: [], dataset: {}, className: '',
    appendChild(child) { this.children.push(child); return child; },
    setAttribute() {}, addEventListener() {}};
  Object.defineProperty(item, 'textContent', {
    get() { return ownText + this.children.map(child => child.textContent).join(''); },
    set(value) { ownText = String(value); this.children = []; }
  });
  return item;
}
const quota = require('./web/quota.js')({
  platform: {window: {}, document: {createElement: node}}, formatDate: value => value, collectionUrl: hash => '/collection'+hash,
});
const codex = {key: 'codex'}, claude = {key: 'claude'};
const known = {account_id: 'acct', account_label: 'fixture@example.test', account_state: 'known',
  account_plan: 'promax', reading_plan: 'promax', credential_plan: 'pro',
  updated_at: '2026-11-05T10:01:42Z', reading_from: 'source-machine', quota_observation: {source: 'active_query'}};
for (const [raw, label] of [['pro', 'Pro (More)'], ['prolite', 'Pro'], ['promax', 'Pro (Max)']]) {
  assert.equal(quota.quotaPlanLabel(raw, codex), label);
}
assert.equal(quota.quotaPlanLabel('pro', claude), 'Pro');
assert.equal(quota.quotaPlanLabel('default_claude_pro', claude), 'Pro');
assert.equal(quota.quotaPlanLabel('future_tier', codex), 'future_tier');
for (const value of ['toString', '__proto__', 'constructor']) {
  assert.equal(quota.quotaPlanLabel(value, codex), value);
}
const cell = quota.quotaPlanCell(known, codex);
assert.equal(cell.children[0].textContent, 'Pro (Max)');
assert.ok(!cell.children.some(child => child.tagName === 'DETAILS'));
assert.equal(cell.textContent, 'Pro (Max)');
const detailText = account => quota.quotaUpdatedCell(codex, account, null).textContent;
const details = quota.quotaUpdatedCell(codex, known, null).children[0];
assert.ok(details && !details.open);
assert.ok(!details.textContent.includes('套餐来源'));
assert.equal(details.textContent.split(known.updated_at).length - 1, 1);
assert.equal(details.textContent.split('主动查询').length - 1, 1);
assert.ok(details.textContent.includes('来源机器：source-machine'));
assert.ok(!details.textContent.includes('promax'));
assert.ok(!details.textContent.includes('本地登录信息'));
assert.ok(!details.textContent.includes('更新时间未知'));
assert.ok(details.textContent.includes(known.updated_at));
assert.ok(!details.textContent.includes('原因尚未核实'));
assert.ok(!cell.textContent.includes('plan 不一致'));
for (const reading_plan of ['pro', null]) {
  const text = detailText({...known, account_plan: 'pro', reading_plan});
  assert.ok(!text.includes('原因尚未核实'));
}
const missingTime = detailText({...known, updated_at: 'invalid'});
assert.ok(missingTime.includes('未取得观测时间'));
const passive = detailText({...known, quota_observation: {source: 'codex_session'}});
assert.ok(passive.includes('会话日志'));
assert.ok(!passive.includes('主动查询'));
const legacyAccount = {account_state: 'known', account_plan: 'pro'};
const legacy = detailText(legacyAccount);
assert.ok(quota.quotaPlanCell(legacyAccount, codex).textContent.includes('来源未记录'));
assert.ok(!quota.quotaPlanCell({...known, reading_plan:null}, codex).textContent.includes('登录信息'));
assert.ok(quota.quotaPlanCell({...known, presence:'remembered'}, codex).textContent.includes('历史记录'));
assert.ok(!legacy.includes('套餐来源'));
assert.ok(!legacy.includes('配额记录中的套餐未取得'));
assert.ok(!legacy.includes('未提供套餐'));
// A newer account-action observation replaces the plan and numbers together.
quota.updateCodexQuotaReadings([{account_id: 'acct', email: 'fixture@example.test',
  last_quota: {observed_at: '2026-11-05T11:00:00Z', plan: 'promax', seven_day_used_pct: 1}}]);
const before = {...known, account_plan: 'pro', reading_plan: 'pro', seven_day_used_pct: 80};
const after = quota.quotaDisplayReading(codex, before);
assert.equal(after.account_plan, 'promax');
assert.equal(after.seven_day_used_pct, 1);
assert.equal(after.updated_at, '2026-11-05T11:00:00Z');
assert.equal(after.credential_plan, 'pro');
assert.ok(!detailText(after).includes('更新时间未知'));
for (const presence of ['in_use', 'remembered']) {
  const fresh = quota.quotaDisplayReading(codex, {...before, presence});
  assert.equal(quota.quotaPlanCell(fresh, codex).textContent, 'Pro (Max)');
  assert.ok(!quota.quotaPlanCell(fresh, codex).textContent.includes('历史记录'));
  assert.ok(detailText(fresh).includes('原始值：promax'));
  assert.ok(!detailText(fresh).includes('原始值：pro）'));
  const loginOnly = {...fresh, reading_plan:null, account_plan:'pro'};
  assert.ok(!quota.quotaPlanCell(loginOnly, codex).textContent.includes('登录信息'));
}
const newer = {...before, updated_at: '2026-11-05T12:00:00Z'};
assert.strictEqual(quota.quotaDisplayReading(codex, newer), newer);
quota.quotaFilter.search = 'Pro (Max)';
assert.ok(quota.quotaMatches(codex, before));
quota.quotaFilter.search = 'Pro (More)';
assert.ok(!quota.quotaMatches(codex, before));
quota.quotaFilter.search = 'prolite';
assert.ok(!quota.quotaMatches(codex, {...before, credential_plan: 'prolite'}));
// A later downgrade is also authoritative; an older receipt cannot undo it.
quota.updateCodexQuotaReadings([{account_id: 'acct', email: 'fixture@example.test',
  operation: {before: {observed_at:'2026-11-05T11:00:00Z', plan:'promax'}},
  last_quota: {observed_at:'2026-11-05T13:00:00Z', plan:'prolite', seven_day_used_pct:4}}]);
const downgraded = quota.quotaDisplayReading(codex, after);
assert.equal(downgraded.account_plan, 'prolite');
assert.equal(quota.quotaPlanCell(downgraded, codex).textContent, 'Pro');
assert.equal(downgraded.updated_at, '2026-11-05T13:00:00Z');
quota.quotaFilter.search = 'promax';
assert.ok(!quota.quotaMatches(codex, {...after, credential_plan:'promax'}));
quota.quotaFilter.search = 'prolite';
assert.ok(quota.quotaMatches(codex, after));
'''
        result = subprocess.run(['node', '-e', script], cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reader_state_survives_explicit_asset_refresh(self):
        script = r'''
const assert = require('assert');
const storage = new Map();
let reloaded = false, restoredScroll;
const summary = {tagName: 'SUMMARY', focus(options) {document.activeElement = this; this.focusOptions = options;}};
const button = {tagName: 'BUTTON', id: '', dataset: {readerState: 'codex-account:fixture:start'}, focus(options) {document.activeElement = this; this.focusOptions = options;}};
const detail = {tagName: 'DETAILS', id: '', open: true, dataset: {observationKey: 'machine-a'}, closest(selector) {return selector === 'details' ? this : null;}, querySelector(selector) {return selector === 'summary' ? summary : null;}};
summary.closest = selector => selector === 'details' ? detail : null;
const body = {querySelector() {return null;}};
global.document = {
  readyState: 'loading', activeElement: summary, body,
  addEventListener() {}, getElementById() {return null;},
  querySelector(selector) {return selector === 'meta[name="asset-version"]' ? null : null;},
  querySelectorAll(selector) {
    if (selector === 'details[open]') return detail.open ? [detail] : [];
    if (selector === 'details') return [detail];
    if (selector === '[data-reader-state]') return [button];
    return [];
  },
};
global.window = {
  location: {origin: 'http://fixture.invalid', reload() {reloaded = true;}},
  sessionStorage: {setItem(key, value) {storage.set(key, value);}, getItem(key) {return storage.get(key) || null;}, removeItem(key) {storage.delete(key);}},
  scrollX: 13, scrollY: 987, scrollTo(options) {restoredScroll = options;},
};
require('./web/app.js')();
window.AgentMonitor.reloadPreservingReaderState();
assert.equal(reloaded, true);
detail.open = false; document.activeElement = {};
assert.equal(window.AgentMonitor.restoreReaderState(), true);
assert.equal(detail.open, true);
assert.deepEqual(summary.focusOptions, {preventScroll: true});
assert.deepEqual(restoredScroll, {left: 13, top: 987, behavior: 'auto'});
reloaded = false; detail.open = true; document.activeElement = button;
window.AgentMonitor.reloadPreservingReaderState();
detail.open = false; document.activeElement = {};
assert.equal(window.AgentMonitor.restoreReaderState(), true);
assert.equal(detail.open, true);
assert.deepEqual(button.focusOptions, {preventScroll: true});
'''
        result = subprocess.run(['node', '-e', script], cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_restart_conflict_is_not_reported_as_syntax_error(self):
        script = r'''
const fs=require('fs'), assert=require('assert');
global.document={readyState:'loading',addEventListener(){}};
global.window={location:{origin:'http://fixture.invalid',reload(){throw Error('must not reload on rejection');}}};
require("./web/app.js")();
(async()=>{
  for(const status of [409,200]) {
    global.fetch=async()=>({status,json:async()=>({restarting:false,error:'fixture diagnostic'})});
    const button={}; await window.AgentMonitor.restartAndReload(button);
    assert.equal(button.disabled,false); assert.equal(button.title,'fixture diagnostic');
    assert.equal(button.textContent,status===409?'正在部署或重启，请稍后重试':'重启失败，请检查服务状态');
  }
})().catch(e=>{console.error(e);process.exitCode=1});
'''
        result = subprocess.run(['node', '-e', script], cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_network_provider_readings_preserve_partial_zero_errors_and_raw(self):
        script = r'''
const fs=require("fs"), assert=require("assert"), node={innerHTML:""};
global.document={readyState:"loading",addEventListener(){},querySelector(){return node;}};
global.window={};
require("./web/app.js")();
const render=data=>{window.AgentMonitor.renderRiskNetwork(data);return node.innerHTML;};
let html=render({risk:null,spam:null,public:{},errors:[]});
assert.equal((html.match(/未取得读数/g)||[]).length,2);
assert(!html.includes('垃圾评分</div>'));assert(html.includes('未知'));
html=render({public:{proxy:false,hosting:false},risk:{score:0,level:"low",marked_proxy:true},spam:{frequency:0},errors:[]});
assert(html.includes('0/100 low'));assert(html.includes('举报次数</div><div class="value">0'));
assert(html.includes('标记为代理</div><div class="value"><span class="status-pill ok">否'));
assert(html.includes('机房 IP</div><div class="value"><span class="status-pill ok">否'));
html=render({risk:{type:'<type>'},spam:{score:12,raw_lines:['<raw>']},errors:[{section:'risk',message:'<failed>'},{section:'spam',message:'partial'}]});
for(const v of ['&lt;type&gt;','&lt;raw&gt;','&lt;failed&gt;','partial','12%']) assert(html.includes(v),v);
assert(!html.includes('<raw>'));assert(!html.includes('<failed>'));
assert(html.includes('标记来自 ip-api 分类'));
html=render({spam:{raw_lines:['未收录 低风险 ✓']},risk:{score:0,type:'住宅'},errors:[]});
assert(html.includes('未收录 低风险 ✓'));assert(!html.includes('未取得读数'));
html=render({spam:{raw_lines:['查询失败']},risk:{score:0,type:'住宅'},errors:[]});
assert(html.includes('查询失败'));assert(!html.includes('未取得读数'));

html=render({risk:null,spam:null,errors:[{section:'risk',message:'timeout'}]});
assert(html.includes('timeout'));assert.equal((html.match(/未取得读数/g)||[]).length,1);
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_area_navigation_preserves_full_console_context(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
const consoleLink = {dataset: {area: "console"}, setAttribute(k,v) {this[k]=v;}};
const guideLink = {dataset: {area: "guide"}, setAttribute(k,v) {this[k]=v;}};
const consoleNav = {}, guideNav = {}, chapter = {href: "/guide/setup", setAttribute(k,v){this[k]=v;}};
const nodes = {'[data-area="console"]':consoleLink, '.sidebar .nav':consoleNav, '.guide-nav':guideNav};
global.document = {readyState:"loading", addEventListener(){}, querySelector(s){return nodes[s]||null;},
  querySelectorAll(s){return s==="[data-area]"?[consoleLink,guideLink]:s===".guide-nav a"?[chapter]:[];}};
global.window = {location:{origin:"http://example.test",pathname:"/guide",search:"?range=7d",hash:""}};
require("./web/app.js")();
const sync = window.AgentMonitor.updateAreaNavigation;
sync(); assert.equal(consoleLink.href,"/?range=7d");
for (const query of ["?range=custom&start=2026-10-01&end=2026-10-14&session=s1&session_machine=m1&sort=tokens&page=2", "?range=7d&machine=m2&model=a%2Fb&sort=cost"]) {
  Object.assign(window.location,{pathname:"/sessions",search:query,hash:"#detail"}); sync();
  const expected="/sessions"+query+"#detail";
  assert.equal(consoleLink.href,expected); assert.equal(consoleNav.hidden,false); assert.equal(guideNav.hidden,true);
  Object.assign(window.location,{pathname:"/guide/setup",search:"?range=30d",hash:""}); sync(); sync();
  assert.equal(consoleLink.href,expected,"guide must not normalize the return URL");
  assert.equal(consoleNav.hidden,true); assert.equal(guideNav.hidden,false); assert.equal(guideLink['aria-current'],"page");
  assert.equal(chapter.href,"/guide/setup?range=30d");
  assert.equal(chapter["aria-current"],"page");
  for (const path of ["/guide/sources", "/guide/collection", "/guide/questions"]) {
    window.location.pathname=path; sync();
    assert.equal(consoleLink.href,expected); assert.equal(guideNav.hidden,false);
    assert.equal(chapter["aria-current"],"false");
  }
  Object.assign(window.location,{pathname:"/sessions",search:query,hash:"#detail"}); sync();
  assert.equal(consoleLink['aria-current'],"page"); assert.equal(guideLink['aria-current'],"false");
}
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_guide_pages_and_legacy_urls_do_not_load_unrelated_status(self):
        script = r'''
const fs=require("fs"),assert=require("assert");
global.document={readyState:"loading",addEventListener(){},querySelector(){return null;},querySelectorAll(){return [];}};
let redirects=[];
global.window={location:{origin:"http://example.test",pathname:"/guide",search:"?range=7d&model=a%2Fb",hash:"",replace(url){redirects.push(url);}}};
global.fetch=()=>{throw Error("static guide must not fetch collection status");};
require("./web/app.js")();
(async()=>{
 for(const chapter of ["sources","collection","setup","questions"]){
  window.location.pathname="/guide"; window.location.hash="#"+chapter;
  await window.AgentMonitor.initGuide();
  assert.equal(redirects.pop(),"/guide/"+chapter+"?range=7d&model=a%2Fb");
 }
 window.location.hash="";await window.AgentMonitor.initGuide();
 assert.equal(redirects.pop(),"/guide/sources?range=7d&model=a%2Fb");
 for(const chapter of ["sources","setup","questions"]){
  window.location.pathname="/guide/"+chapter;
  await window.AgentMonitor.initGuide();
 }
 assert.equal(redirects.length,0);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_guide_copy_reports_real_success_and_failure(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
global.document={readyState:"loading",addEventListener(){},getElementById(){return {textContent:"first\nsecond"};}};
global.window={};
require("./web/app.js")();
(async()=>{
  let copied;
  Object.defineProperty(globalThis,"navigator",{value:{clipboard:{async writeText(s){copied=s;}}},configurable:true});
  const button={dataset:{copyCode:"example"},textContent:"复制命令"};
  await window.AgentMonitor.copyGuideCode(button);
  assert.equal(copied,"first\nsecond");assert.equal(button.textContent,"已复制");
  navigator.clipboard.writeText=async()=>{throw new Error("denied")};
  await window.AgentMonitor.copyGuideCode(button);assert.equal(button.textContent,"复制失败，请手动选择");
  delete navigator.clipboard;
  let selected=false,removed=false,focused=false,value;
  document.createElement=()=>({style:{},set value(v){value=v;},select(){selected=true;},remove(){removed=true;}});
  document.body={appendChild(){}};document.execCommand=()=>true;button.focus=()=>{focused=true;};
  await window.AgentMonitor.copyGuideCode(button);
  assert.equal(value,"first\nsecond");assert(selected&&removed&&focused);assert.equal(button.textContent,"已复制");
  document.execCommand=()=>false;await window.AgentMonitor.copyGuideCode(button);assert.equal(button.textContent,"复制失败，请手动选择");
})().catch(e=>{console.error(e);process.exit(1)});
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_chart_style_preserves_single_observation_and_caller_options(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
global.window = { location: { origin: "http://example.test", pathname: "/", search: "" }, history: { replaceState() {} } };
global.document = { readyState: "loading", addEventListener() {} };
require("./web/app.js")();
const ui = window.AgentMonitor;
for (const values of [[0], [null, 8, null], [undefined, 4]]) {
  assert(ui.dataset("sample", values, 0).pointRadius > 0, "one valid observation must remain visible");
}
for (const values of [[], [null, undefined], [0, 8]]) {
  assert.strictEqual(ui.dataset("sample", values, 0).pointRadius, 0);
}
const title = () => "full project path", tick = x => `${x} tokens`;
const config = ui.chartOptions({indexAxis: "y", plugins: {legend: {display: false}, tooltip: {callbacks: {title}}}, scales: {x: {ticks: {callback: tick}}, y: {ticks: {autoSkip: false}}}});
assert.strictEqual(config.plugins.tooltip.callbacks.title, title);
assert.strictEqual(config.plugins.tooltip.enabled, true);
assert.strictEqual(config.scales.x.ticks.callback, tick);
assert.strictEqual(config.scales.y.ticks.autoSkip, false);
assert.strictEqual(config.plugins.legend.display, false);
assert.strictEqual(config.scales.x.beginAtZero, true);
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_chart_data_readings_preserve_unknown_zero_and_full_labels(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
function node(tag) {
  return {tag, children: [], textContent: "", appendChild(child) {this.children.push(child); return child;},
    replaceChildren(...children) {this.children = children;}};
}
const table = node("table");
global.window = {location: {origin: "http://example.test", pathname: "/", search: ""}, history: {replaceState() {}}};
global.document = {readyState: "loading", addEventListener() {},
  querySelector(selector) {return selector === "#sample table" ? table : null;}, createElement: node};
require("./web/app.js")();
const ui = window.AgentMonitor;
assert.strictEqual(ui.chartReading(null, "USD"), "未知");
assert.strictEqual(ui.chartReading(undefined, "tokens"), "未知");
assert.strictEqual(ui.chartReading(NaN, "tokens"), "未知");
assert.strictEqual(ui.chartReading(0, "USD"), "$0.0000");
assert.strictEqual(ui.chartReading(12003, "tokens"), "12,003 tokens");
assert.strictEqual(ui.chartReading(1195.4737, "USD"), "$1,195.4737");
assert.strictEqual(ui.money(.001), "<$0.01");
assert.strictEqual(ui.money(0), "$0.00");
assert.strictEqual(ui.moneyPrecise(1e-9), "$1.00e-9");
const full = "host/owner/a-long-project-that-must-not-be-truncated-in-the-data-table";
ui.renderChartTable("sample", ["会话目录", "成本 · USD"], [[full, ui.chartReading(0, "USD")], ["missing", ui.chartReading(null, "USD")]]);
assert.strictEqual(table.children[0].children[0].children[0].scope, "col");
assert.strictEqual(table.children[1].children[0].children[0].scope, "row");
assert.strictEqual(table.children[1].children[0].children[0].textContent, full);
assert.strictEqual(table.children[1].children[1].children[1].textContent, "未知");
ui.renderChartTable("sample", ["模型", "tokens"], []);
assert.strictEqual(table.children[1].children.length, 1);
assert.strictEqual(table.children[1].children[0].children[0].colSpan, 2);
assert.strictEqual(table.children[1].children[0].children[0].textContent, "该范围暂无数据");
ui.renderChartTable("missing", [], []); // Older cached HTML has no data-table slot.
global.getComputedStyle = () => ({fontFamily: "sans-serif"});
const ctx = {save() {}, restore() {}, measureText(text) {return {width: text.length * 12};}};
for (const width of [254, 324, 1000]) {
  const scale = {chart: {width, ctx}, maxWidth: (width - 64) / 2, getLabelForValue: () => full};
  const label = ui.categoryTick.call(scale, 0);
  assert(ctx.measureText(label).width <= Math.min(220, width * .38, scale.maxWidth - 16));
  assert(label.includes("…"));
}
assert.strictEqual(ui.categoryTick.call({chart: {width: 324, ctx}, getLabelForValue: () => "短名"}, 0), "短名");
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_small_cost_ticks_and_readings_do_not_round_positive_values_to_zero(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
global.window = {location: {origin: "http://example.test", pathname: "/", search: ""}, history: {replaceState() {}}};
global.document = {readyState: "loading", addEventListener() {}};
const ui = require("./web/app.js")();
ui.callback = ui.chartMoneyTick;
const configs = {};
const createOverview = require("./web/overview.js");
createOverview({platform: {window, document}, qs: () => ({setAttribute() {}}), qsa: () => [], money: ui.money,
  integer: ui.integer, chart: (key, id, config) => { configs[key] = config; },
  chartOptions: ui.chartOptions, dataset: ui.dataset, chartMoneyTick: ui.chartMoneyTick,
  barValueLabels: ui.barValueLabels, compactNumber: ui.compactNumber,
  renderQuotaAccounts() {}, renderChartTable() {}, agentLabel: ui.agentLabel,
}).renderOverview({today: {}, week: {}, range: {}, top_projects_week: [], model_mix_month: [],
  cost_over_time: {columns: [], rows: []}}, "7d");
ui.callback = configs.dailyCost.options.scales.y.ticks.callback;
for (const values of [[0, .001, .002, .003, .004], [0, .000001, .000002, .000003], [0, 10, 20, 30]]) {
  const labels = values.map(ui.callback);
  assert.strictEqual(new Set(labels).size, values.length, `distinct ticks collapsed: ${labels}`);
  assert(labels.every(label => label.startsWith("$")));
}
for (const value of [1e-5, 1e-9, Number.MIN_VALUE]) {
  const label = ui.chartReading(value, "USD");
  assert(Number(label.replace(/^\$/, "").replace(/ USD$/, "")) > 0, `positive value rendered as zero: ${label}`);
}
assert.strictEqual(ui.chartReading(0, "USD"), "$0.0000");
assert.strictEqual(ui.chartReading(null, "USD"), "未知");
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_collapsed_account_summary_exposes_load_failure_and_recovers(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
function node() {return {dataset: {}, children: [], textContent: "", addEventListener() {}, replaceChildren(...children) {this.children = children;}};}
const nodes = Object.fromEntries(["#codex-account-list", "#codex-account-notice", "#codex-batch-start", "#codex-batch-next", "#codex-batch-retry", "#codex-batch-status", "#codex-batch-help", "#codex-account-unavailable", "#codex-select-all", "#codex-select-none", "#codex-selection-count", "#codex-send-receipt"].map(id => [id, node()]));
nodes["#codex-batch-status"].textContent = "正在读取账号…";
const root = node(); root.querySelector = id => nodes[id];
global.document = {hidden: false, querySelector: () => root, addEventListener() {}, createElement: node};
global.window = {AgentMonitor: {latestCodexQuotaReading: () => undefined, pageScope: () => () => true, ensureTimezone: async () => {}, onPageCleanup() {}, pageInterval() {}, formatDate: x => x}};
let failure = true;
global.fetch = async (url, options) => {
  assert.strictEqual(options.method, "GET");
  if (failure) throw Error("test unavailable");
  return {ok: true, json: async () => ({accounts: [], unavailable_accounts: [], batch: {id: "b1", created_at: "2026-10-09T00:00:00Z", items: [{profile_id: "former", operation: {message_status: "succeeded"}}]}})};
};
const controller = require("./web/codex-accounts.js").init({autoLoad: false});
(async () => {
  await controller.load();
  assert(nodes["#codex-batch-status"].textContent.includes("读取失败"));
  assert(!nodes["#codex-batch-status"].textContent.includes("正在读取"));
  failure = false; await controller.load();
  const good = nodes["#codex-batch-status"].textContent;
  assert.equal(good, "");
  assert(nodes["#codex-send-receipt"].textContent.includes("本轮发送成功 1/1"));
  assert(!good.includes("读取失败"));
  failure = true; await controller.load();
  const stale = nodes["#codex-batch-status"].textContent;
  assert(stale.includes(good), "preserve the last batch result when refresh fails");
  assert(stale.includes("刷新失败"));
  await controller.load();
  assert.strictEqual(nodes["#codex-batch-status"].textContent, stale, "repeated failure must not duplicate notices");
  failure = false; await controller.load();
  assert.strictEqual(nodes["#codex-batch-status"].textContent, good);
  assert.strictEqual(nodes["#codex-account-notice"].textContent, "");
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_daily_pages_keep_refresh_receipts_and_cost_coverage_without_sync_panel(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
const nodes = {
  "#refresh-status": {dataset: {}, textContent: ""},
  "#spend-coverage": {hidden: true, textContent: ""},
  "#overview-load-error": {textContent: ""},
};
global.window = {location: {origin: "http://example.test", pathname: "/", search: "?range=7d", hash: ""}};
global.document = {readyState: "loading", addEventListener() {}, querySelector: key => nodes[key] || null, querySelectorAll: () => []};
require("./web/app.js")();
const machine = {name: "fixture", admitted: true, stale: false, availability: "reachable", last_attempt_outcome: "success"};
for (const route of ["/", "/explore", "/sessions"]) {
  window.location.pathname = route;
  nodes["#refresh-status"].textContent = "";
  for (const syncing of [false, true]) {
    window.AgentMonitor.renderSyncStatus({syncing, machines: [machine]});
    assert.equal(nodes["#refresh-status"].textContent, "", "automatic work does not create action feedback");
    assert(nodes["#spend-coverage"].hidden);
  }
  for (const change of [{admitted: false}, {stale: true}, {availability: "unreachable"}, {availability: "unknown"}, ...["failure", "cleanup_failed", "malformed_result"].map(last_attempt_outcome => ({last_attempt_outcome}))]) {
    window.AgentMonitor.renderSyncStatus({syncing: true, machines: [{...machine, ...change}]});
    assert.equal(nodes["#refresh-status"].textContent, "", "automatic exceptions do not create a replacement notice");
  }
  window.AgentMonitor.renderSyncStatus({machines: [{...machine, stale: true}]});
  assert(!nodes["#spend-coverage"].hidden, "cost completeness remains beside the figures without a sync panel");
  assert(nodes["#spend-coverage"].textContent.includes("fixture"));
  const oldObservation = "2020-04-03T00:00:00Z";
  window.AgentMonitor.renderSyncStatus({machines: [{...machine, stale: true, generated_at: "2025-04-03T00:00:00Z",
    statistics: {observed_at: oldObservation}, last_attempt_outcome: "collector_busy"}]});
  assert(nodes["#spend-coverage"].textContent.includes("2020"));
  nodes["#refresh-status"].dataset.pending = "true";
  window.AgentMonitor.renderSyncStatus({syncing: true, machines: [machine]});
  assert.equal(nodes["#refresh-status"].textContent, "已受理 · 后台更新中");
  window.AgentMonitor.renderSyncStatus({syncing: false, machines: [machine]});
  assert.equal(nodes["#refresh-status"].textContent, "更新已结束");
  assert.equal(nodes["#refresh-status"].dataset.pending, undefined);
  assert(nodes["#spend-coverage"].hidden, "recovery removes obsolete cost qualification");
  const scan = {...machine, name:"source", statistics:{scan_complete:false, blocked_source_count:2}};
  window.location.search = route === "/explore" ? "?machine=fixture" : "";
  window.AgentMonitor.renderSyncStatus({machines: [scan, machine]});
  if (route === "/explore") assert(nodes["#spend-coverage"].hidden, "filtered-out origin");
  window.location.search = "?machine=source";
  window.AgentMonitor.renderSyncStatus({machines: [scan, machine]});
  assert.doesNotMatch(nodes["#spend-coverage"].textContent, /用量记录无法核实|所选日期是否少计/);
  assert.match(nodes["#spend-coverage"].textContent, /项目归属待确认.*无法核实待归属用量是否已计入总量/);
  window.AgentMonitor.renderSyncStatus({machines: [{...scan, statistics:{scan_complete:true, blocked_source_count:0}}]});
  assert(nodes["#spend-coverage"].hidden);
  window.location.search = "";
  window.AgentMonitor.renderSyncStatus({syncing: true, machines: [machine]});
  assert.equal(nodes["#refresh-status"].textContent, "更新已结束", "automatic updates preserve the action receipt");
  nodes["#refresh-status"].dataset.pending = "true";
  window.AgentMonitor.renderSyncStatus({syncing: false, machines: [machine], polling_error: "同步状态不可用"});
  assert(nodes["#refresh-status"].textContent.includes("采集与诊断"));
  window.AgentMonitor.renderSyncStatus({syncing: false, machines: [machine]});
  assert.equal(nodes["#refresh-status"].textContent, "更新已结束");
  nodes["#refresh-status"].dataset.pending = "true";
  window.AgentMonitor.showOverviewLoadError(new Error("读取失败"));
  assert(nodes["#refresh-status"].textContent.includes("更新未完成"));
  window.AgentMonitor.renderSyncStatus({syncing: false, machines: [machine]});
  assert.equal(nodes["#refresh-status"].textContent, "更新已结束");
}
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_spend_and_machine_details_follow_each_snapshots_total_basis(self):
        script = r'''
const assert = require("node:assert/strict");
const nodes = Object.fromEntries(["#spend-coverage", "#sync-summary", "#sync-machines"].map(id => [id, {}]));
const location = {pathname:"/collection", search:""};
const ui = require("./web/collection.js")({platform:{window:{location}, document:{}},
  params:() => new URLSearchParams(location.search), qs:key => nodes[key], qsa:() => [],
  integer:String, escapeHtml:String, formatDate:String});
const cases = [
  ["independent", "project_independent_usage", /待归属用量计入独立计算的总量/],
  ["mixed", "usage_with_legacy_project_fallback", /部分总量来自历史项目汇总/],
  ["legacy", "legacy_project_derived", /总量来自历史项目汇总，待归属用量可能同时影响总量和项目小计/],
  ["unspecified", undefined, /无法核实待归属用量是否已计入总量/],
];
const machines = cases.map(([name, basis]) => ({name, admitted:true, availability:"reachable",
  ...(basis ? {generation_totals_basis:basis} : {}), statistics:{scan_complete:true, blocked_source_count:1}}));
for (const [name, basis, expected] of cases) {
  location.search = "?machine="+name;
  ui.renderSyncStatus({machines:[...machines]});
  const note = nodes["#spend-coverage"].textContent;
  assert.match(note, expected);
  ui.renderSyncStatus({machines:[{...machines.find(m => m.name === name), statistics:{scan_complete:false, blocked_source_count:1}}]});
  assert.match(nodes["#spend-coverage"].textContent, /有用量记录无法核实/);
  assert(cases.every(([other]) => other === name || !note.includes(other)));
  ui.renderSyncStatus({machines:[machines.find(m => m.name === name)]});
  assert.match(nodes["#sync-machines"].innerHTML, expected);
  if (basis !== "project_independent_usage") {
    for (const text of [note, nodes["#sync-machines"].innerHTML])
      assert.doesNotMatch(text, /待归属用量计入独立计算的总量|这些用量已计入模型和 Agent 合计/);
  }
}
location.search = "";
ui.renderSyncStatus({machines:machines.map(m => ({...m,statistics:{blocked_source_count:0}}))});
assert(nodes["#spend-coverage"].hidden);
'''
        subprocess.run(["node", "-e", script], cwd=ROOT, check=True, capture_output=True, text=True)

    def test_collection_keeps_source_scan_completeness_separate_from_sync_success(self):
        script = r'''
const assert = require('node:assert/strict');
const nodes = Object.fromEntries(['#sync-coverage','#sync-summary','#sync-machines','#refresh-status'].map(id=>[id,{textContent:'',innerHTML:'',dataset:{}}]));
const ui = require('./web/collection.js')({
  platform:{window:{},document:{}},qs:key=>nodes[key]||null,qsa:()=>[],
  onServerInstance(){},integer:String,formatDate:String,escapeHtml:String,
});
const stamp='2026-12-07T10:22:11Z';
const base={name:'source-machine',admitted:true,availability:'reachable',last_attempt_outcome:'success',
  generated_at:stamp,statistics:{observed_at:stamp,scan_complete:false,source_error_count:340}};
function render(machine){
  nodes['#refresh-status'].dataset.pending='true';
  ui.renderSyncStatus({syncing:false,coverage:{admitted:1,declared:1},machines:[machine]});
  return nodes['#sync-machines'].innerHTML;
}
const partial=render(base);
assert.match(partial,/源扫描不完整/);
assert.match(partial,/快照可读/);
assert.doesNotMatch(partial,/刷新失败/);
assert.match(partial,/340 条源错误/);
assert.match(partial,/不是失败调用次数或缺失用量条数/);
assert.match(nodes['#sync-summary'].textContent,/统计可能不完整/);
assert(partial.includes(stamp));
assert.match(partial,/agent-monitor rollup --check/);
assert.match(nodes['#sync-summary'].textContent,/1 台源扫描不完整/);
const automatic={...base,statistics:{...base.statistics,source_error_count:1,source_error_counts:{unresolved_ancestor:1}}};
render(automatic);
assert.match(nodes['#refresh-status'].textContent,/可能不完整/);
assert.doesNotMatch(nodes['#refresh-status'].textContent,/需关注/);
for (const admitted of [false,true]){
  const busy=render({...base,admitted,stale:true,statistics:{scan_complete:true},last_attempt_outcome:'collector_busy'});
  assert.doesNotMatch(nodes['#refresh-status'].textContent,/需关注/);
  assert.doesNotMatch(busy,/检查这台机器的接入配置|返回业务页更新/);
  assert.match(nodes['#sync-summary'].textContent,/等待|重试/);
}
for (const [change,reason] of [
  [{exclusion_reason:'digest',last_attempt_outcome:'collector_busy'},'数据版本摘要不一致'],
  [{exclusion_reason:'source_host_identity_collision',statistics_syncing:true,syncing:true},'来源机器身份冲突'],
]){
  const rejected=render({...base,admitted:false,availability:null,generated_at:null,statistics:null,...change});
  assert(rejected.includes(reason));
  assert.doesNotMatch(rejected,/等待首份快照/);
  assert.match(nodes['#refresh-status'].textContent,/需关注/);
}
render(base);
assert.match(partial,/340 条源诊断 · 原机核对/);
assert.match(nodes['#refresh-status'].textContent,/部分机器需关注/);
assert.match(partial,/尚未提供原因分类/);
const missingBreakdown=render({...base,statistics:{...base.statistics,source_error_counts:{}}});
assert.match(missingBreakdown,/原机核对/);
assert.doesNotMatch(missingBreakdown,/来源变化后自动复查/);
const classified=render({...base,statistics:{...base.statistics,source_error_count:7,
  blocked_source_count:2,source_error_counts:{
    child_counter_baseline:3,unresolved_ancestor:1,missing_fork_cutoff:2,conflicting_usage:1}}});
assert.match(classified,/3 条<\/strong> · Codex 子会话的起始用量/);
assert.match(classified,/7 条源诊断 · 来源变化后自动复查/);
assert.match(classified,/1 条<\/strong> · Codex 会话引用的历史记录/);
assert.match(classified,/2 条<\/strong> · 旧 Codex 会话/);
assert.match(classified,/1 条<\/strong> · 同一请求/);
assert.match(classified,/2 个来源的项目归属/);
assert.match(classified,/agent-monitor rollup blockers/);
assert.doesNotMatch(classified,/rollup --check|尚未提供原因分类/);
const native=render({...base,statistics:{...base.statistics,source_error_count:6,
  source_error_counts:{grok_usage:1,agy_usage:2,kimi_steps:2,kimi_cache:1}}});
assert.match(native,/Grok 会话缺少原生用量/);
assert.match(native,/agy 的记录未覆盖全部用量。已报告的计数仍保留/);
assert.match(native,/Kimi Code 缺少可核实的逐步用量/);
assert.match(native,/Kimi Code 未报告缓存读取明细/);
assert.match(native,/6 条源诊断 · 来源变化后自动复查/);
assert.doesNotMatch(native,/rollup --check|其他用量来源异常/);
const identity=render({...base,statistics:{...base.statistics,source_error_count:2,
  source_error_counts:{kimi_binding:1,agy_profile:1}}});
assert.match(identity,/2 条源诊断 · 原机核对/);
assert.match(identity,/原账号行刷新额度/);
assert.match(identity,/agy 的配置无法核对/);
const blockedOnly=render({...base,statistics:{...base.statistics,scan_complete:true,
  source_error_count:0,source_error_counts:{},blocked_source_count:2}});
assert.match(blockedOnly,/项目归属待确认/);
assert.match(blockedOnly,/agent-monitor rollup blockers/);
assert.doesNotMatch(blockedOnly,/源扫描不完整|条源错误/);
assert.match(nodes['#sync-summary'].textContent,/需要关注/);
const unclassified=render({...base,statistics:{...base.statistics,source_error_count:1,
  source_error_counts:{other:1}}});
assert.match(unclassified,/其他用量来源异常/);
assert.match(unclassified,/rollup --check/);
const failed=render({...base,availability:'unreachable',reason:'saved transport diagnostic'});
assert.match(failed,/刷新失败/);assert.match(failed,/源扫描不完整/);
assert.match(failed,/saved transport diagnostic/);
assert.match(failed,/用的是上次的数据/);
const unknownCount=render({...base,statistics:{observed_at:stamp,scan_complete:false}});
assert.match(unknownCount,/源错误条数未提供/);
assert.doesNotMatch(unknownCount,/0 条源错误/);
for(const statistics of [{observed_at:stamp,scan_complete:true,source_error_count:0},undefined]){
  const clean=render({...base,statistics});
  assert.doesNotMatch(clean,/源扫描不完整|条源错误|rollup --check/);
  assert.equal(nodes['#sync-summary'].textContent,'使用已采集数据 · 自动更新');
}
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_collection_navigation_preserves_dates_and_diagnostics_keep_all_machines(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
const link = {href: "http://example.test/collection#cost-diagnostics"};
const nodes = Object.fromEntries(["#spend-coverage", "#sync-coverage", "#sync-summary", "#sync-machines"].map(id => [id, {textContent: "", innerHTML: ""}]));
global.window = {location: {origin: "http://example.test", pathname: "/sessions", search: "?range=custom&start=2026-10-01&end=2026-10-12&model=fixture", hash: ""}};
global.document = {readyState: "loading", addEventListener() {}, querySelector: key => nodes[key] || null, querySelectorAll: selector => selector.includes("data-collection-link") ? [link] : []};
require("./web/app.js")();
window.AgentMonitor.updateSyncOverviewLink();
const target = new URL(link.href, window.location.origin);
assert.equal(target.pathname, "/collection");
assert.equal(target.hash, "#cost-diagnostics");
assert.equal(target.searchParams.get("return"), "/sessions" + window.location.search);
assert.equal(target.searchParams.get("start"), "2026-10-01");
window.location.search = "?range=7d";
window.AgentMonitor.updateSyncOverviewLink();
assert.equal(new URL(link.href, window.location.origin).searchParams.get("return"), "/sessions?range=7d");
window.history = {replaceState(a,b,path){
  window.location = new URL(path, window.location.origin);
}};
for (const query of ["&machine=m1&agent=codex&model=a%2Fb&project=p", "&machine=m2", ""]) {
  const route = "/explore?range=7d" + query;
  window.AgentMonitor.replaceCurrentUrl(route);
  const linked = new URL(link.href, window.location.origin);
  assert.equal(linked.searchParams.get("return"), route);
  linked.searchParams.delete("return");
  assert.equal(linked.search, "?range=7d" + query);
}
window.location = {origin:"http://example.test",pathname:"/explore",search:"?range=7d",hash:""};
window.AgentMonitor.renderSyncStatus({machines:[{name:"outside",admitted:false}]});
assert.match(nodes["#spend-coverage"].textContent,/outside 未计入合计/);
window.location.pathname = "/collection";
const healthy = {name: "healthy", admitted: true, availability: "reachable", statistics: {scan_complete: true, usage_quality_counts: {observed: 12, incomplete: 0, unknown: 0}}};
const failed = {...healthy, name: "failed", availability: "unreachable", generated_at: "2026-10-12T00:00:00Z"};
window.AgentMonitor.renderSyncStatus({coverage: {admitted: 2, declared: 2}, machines: [healthy, failed]});
assert.equal(nodes["#sync-coverage"].textContent, "机器快照可读：2/2 台");
assert(nodes["#sync-summary"].textContent.includes("1 台需要关注：failed"));
assert(nodes["#sync-machines"].innerHTML.includes("failed"));
assert(nodes["#sync-machines"].innerHTML.includes("healthy"));
for (const machine of ["excluded", "gone"]) {
  window.location.search = "?range=7d&machine=" + machine;
  window.AgentMonitor.renderSyncStatus({machines:[healthy, failed, {name:"excluded", admitted:false}]});
  assert(nodes["#spend-coverage"].textContent.includes(machine + " 未计入合计"));
  assert.doesNotMatch(nodes["#spend-coverage"].textContent, /failed/);
}
window.location.search = "?range=7d&machine=healthy";
window.AgentMonitor.renderSyncStatus({machines:[healthy,failed]});
assert(nodes["#spend-coverage"].hidden);
window.location.search = "?range=7d";
window.AgentMonitor.renderSyncStatus({machines: [healthy, {...failed, syncing: true}]});
assert(nodes["#sync-machines"].innerHTML.includes("刷新中 · 显示上次快照"));
assert(nodes["#sync-machines"].innerHTML.includes("采集详情"));
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_account_rows_keep_snapshot_time_errors_and_disclosure_state(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
class Node {
  constructor(tag = "div") {this.tag = tag; this.children = []; this.dataset = {}; this.textContent = ""; this.open = false; this.listeners = {};}
  append(...nodes) {for (const n of nodes) {n.parent = this; this.children.push(n);}}
  prepend(n) {n.parent=this;this.children.unshift(n);}
  setAttribute(k,v) {this[k]=v;}
  replaceChildren(...nodes) {this.children = []; this.append(...nodes);}
  addEventListener(event, listener) {this.listeners[event] = listener;}
  querySelector(tag) {for (const n of this.children) {if (n.tag === tag) return n; const nested = n.querySelector(tag); if (nested) return nested;} return null;}
  replaceWith(n) {const p = this.parent, index = p.children.indexOf(this); p.children[index] = n; n.parent = p;}
  remove() {this.parent.children.splice(this.parent.children.indexOf(this), 1);}
  insertBefore(n, ref) {if (n.parent) n.remove(); const index = ref ? this.children.indexOf(ref) : this.children.length; this.children.splice(index, 0, n); n.parent = this;}
}
const nodes = Object.fromEntries(["#codex-account-list", "#codex-account-notice", "#codex-batch-start", "#codex-batch-next", "#codex-batch-retry", "#codex-batch-status", "#codex-batch-help", "#codex-account-unavailable", "#codex-select-all", "#codex-select-none", "#codex-selection-count", "#codex-refresh-selected", "#codex-account-search", "#codex-account-filter", "#codex-select-only", "#codex-batch-panel", "#codex-account-count", "#codex-account-empty"].map(id => [id, new Node()]));
const root = new Node(); root.querySelector = id => nodes[id];
for (const key of ["selection-review","selection-list","receipt-summary","send-results","send-items","query-results","query-items","operation-history","refresh-exclusions","account-columns","selectable"]) nodes["#codex-"+key] = new Node();
global.document = {hidden: false, querySelector: () => root, addEventListener() {}, createElement: tag => new Node(tag), createTextNode: text => {const n=new Node();n.textContent=text;return n;}};
global.window = {AgentMonitor: {pageScope: () => () => true, onPageCleanup() {}, formatDate: x => x, latestCodexQuotaReading: () => null}};
Object.assign(window.AgentMonitor, require("./web/quota.js")({platform:{window,document}, qs:()=>null, fmtAbs:String,formatDate:String}));
const draftStore = new Map();
nodes["#codex-account-draft-status"] = new Node();
window.sessionStorage = {getItem: k => draftStore.get(k) ?? null, setItem: (k,v) => draftStore.set(k,v), removeItem: k => draftStore.delete(k)};
const controller = require("./web/codex-accounts.js").init({autoLoad: false});
nodes["#codex-account-search"].value = "";
nodes["#codex-account-filter"].value = "all";
function chooseAll(checked = true) {
  const input = nodes["#codex-select-all"];
  input.checked = checked;
  input.listeners.change();
}
assert(!nodes["#codex-batch-panel"].hidden);
const renderAccounts = (accounts, batch = null) => controller.update({accounts, batch});
const oldTime = "2026-10-08T02:00:00.000Z";
const values = [
  {id: "a", email: "a@example.test", has_credentials: true, operation: {id: "send-a", stage: "succeeded", message: "现在几点了？", message_status: "succeeded", started_at: oldTime, after: {seven_day_used_pct: 8, observed_at: oldTime}}},
  {id: "b", email: "b@example.test", has_credentials: true, login_required: true, operation: {stage: "failed", message_status: "not_sent", detail: "登录态不可用，请单独登录；本次未发送消息。", failure: {stage: "checking", category: "needsLogin"}, started_at: oldTime, after: {seven_day_used_pct: null, observed_at: oldTime}}},
];
const text = n => n.textContent + n.children.map(text).join(" ");
const visible = n => n.tag === "details" && !n.open ? text(n.children[0]) : n.textContent + n.children.map(visible).join(" ");
renderAccounts(values);
const list = nodes["#codex-account-list"]; let card = list.children[0];
assert(visible(card).includes("a@example.test") && visible(card).includes("已发送"));
const workspaceId = "12345678-0000-4321-abcd-0123456789ab";
const otherId = "12345678-1234-4321-abcd-0123456789ab";
const primaryProfile = {...values[0], account_id:workspaceId};
renderAccounts([primaryProfile, {...values[1],account_id:workspaceId}]);
assert(visible(list.children[0]).includes("12345678…89ab"));
assert(!visible(list.children[0]).includes(workspaceId));
assert(text(list.children[0]).includes(workspaceId));
renderAccounts([primaryProfile, {...values[1],account_id:otherId,disabled:true}]);
assert(visible(list.children[0]).includes(workspaceId));
assert(visible(list.children[1]).includes(otherId));
renderAccounts([primaryProfile, {...values[1],account_id:"工作室"}]);
assert(visible(list.children[0]).includes("12345678…89ab"));
assert(visible(list.children[1]).includes("工作室"));
for (const query of [workspaceId, "12345678…89ab"]) {
  nodes["#codex-account-search"].value = query;
  nodes["#codex-account-search"].listeners.input();
  assert(!list.children[0].hidden && list.children[1].hidden);
}
nodes["#codex-account-search"].value = "";
nodes["#codex-account-search"].listeners.input();
const otherBatch = {id:"later",items:[{profile_id:"b",operation:values[1].operation}]};
renderAccounts(values,otherBatch);
assert.match(visible(list.children[0]),/此前已发/);
renderAccounts([{...values[0],operation:{refresh_only:true},batch_result:{message_status:"unknown"}},values[1]],otherBatch);
assert.match(visible(list.children[0]),/此前 · 结果未知/);
assert.doesNotMatch(visible(list.children[0]),/待续/);
renderAccounts(values); card=list.children[0];
assert(!visible(card).includes(oldTime));
assert.doesNotMatch(visible(card), /5 小时|7 天|发送一条消息|刷新配额|详情与维护/);
for (const row of list.children) row.querySelector("details").open = true;
values[1].operation.after.five_hour_used_pct = 0;
renderAccounts(values);
assert(visible(list.children[0]).includes("5 小时 未知") && visible(list.children[1]).includes("5 小时 100%"));
delete values[1].operation.after.five_hour_used_pct;
values[0].last_quota={observed_at:"2026-11-10T00:00:00Z",seven_day_used_pct:19};
renderAccounts(values);
assert(visible(list.children[0]).includes("7 天 81%"), "a newer saved quota wins over an older operation reading");
assert(text(list.children[0].querySelector("details")).includes(oldTime), "the older operation retains its time in history");
const originalNow=Date.now; let now=Date.now(); Date.now=()=>now;
values[0].last_quota.five_hour_resets_at=(now+1000)/1000;
renderAccounts(values);
assert(!visible(list.children[0]).includes("窗口已过期"));
now+=2000; renderAccounts(values);
assert(visible(list.children[0]).includes("窗口已过期"), "unchanged snapshot refreshes the five-hour expiry state");
Date.now=originalNow;
delete values[0].last_quota; renderAccounts(values); card=list.children[0];
assert(visible(card).includes("7 天 92%"), "latest quota result is available under the account name");
assert(visible(card).includes(oldTime), "the current observation time is visible with the quota");
assert(!text(card.querySelector("details")).includes("本次操作的最近观测"), "identical primary and operation readings only need one copy");
assert(text(card.querySelector("details")).includes("本次抽取的消息：现在几点了？"));
assert(!text(list.children[1].querySelector("details")).includes("抽取的消息"), "legacy records must not invent selected text");
assert(visible(list.children[1]).includes("需要重新登录"));
assert(text(list.children[1]).includes("登录态不可用"));
assert(text(list.children[1].querySelector("details")).includes("重置时间未知"));
const cardButtons = n => {
  const result = [];
  if (n.tag === "button") result.push(n);
  for (const child of n.children) result.push(...cardButtons(child));
  return result;
};
const loginButtons = cardButtons(list.children[1]);
assert(loginButtons.some(button => button.textContent === "单独登录"), "invalid saved login must expose re-login");
assert(loginButtons.filter(button => ["发送一条消息", "刷新配额"].includes(button.textContent)).every(button => button.disabled), "invalid saved login must block upstream actions");
assert(visible(list.children[1]).includes("需要重新登录"), "invalid saved login must be visible in the account status");
assert(text(list.children[1]).includes("最近配额查询") || text(list.children[1]).includes("最近发送操作"));
assert.equal(nodes["#codex-refresh-selected"].textContent, "刷新配额");
assert.equal(loginButtons.find(button => button.textContent === "单独登录").disabled, false);
const switches = node => cardButtons(node).filter(button => button.role === "switch");
assert.equal(switches(card).length, 1);
assert.equal(switches(card)[0]["aria-checked"], "true");
assert.equal(switches(card.querySelector("details")).length, 0);
assert(visible(card).includes("发送一条消息"), "opening the account reveals the single-account action");
card.querySelector("details").open = false;
values[0].disabled = true; renderAccounts(values);
assert(visible(list.children[0]).includes("已停用"));
assert.equal(switches(list.children[0])[0]["aria-checked"], "false");
delete values[0].disabled; renderAccounts(values); card = list.children[0];
const previousAccount = values[1], recoveredTime = "2026-11-06T12:00:00.000Z";
values[1] = {...previousAccount, login_required:false, operation:{stage:"succeeded", refresh_only:true,
  message_status:"not_sent", started_at:oldTime, recovery_pause_id:"fixture-repair", after:{observed_at:recoveredTime}}};
renderAccounts(values);
assert(visible(list.children[1]).includes(recoveredTime), "recovery summary uses the new quota observation time");
values[1] = previousAccount; renderAccounts(values);
const priorOp=values[1].operation;
const bCard=()=>list.children.find(n=>n.dataset.id==='b');
values[1].operation={stage:'login',login_only:true,message_status:'not_sent',verification_url:'https://auth.openai.com/codex/device',user_code:'SYNTHETIC',started_at:oldTime};
renderAccounts(values);
assert(text(bCard()).includes('仅保存登录态，不自动发送或查询'));
values[1].operation.recovery={pause_id:'synthetic'};renderAccounts(values);
assert(text(bCard()).includes('将复验一次配额'));
assert(!text(bCard()).includes('仅保存登录态，不自动发送或查询'));
values[1].operation={stage:'failed',login_only:true,message_status:'not_sent',started_at:oldTime,
  diagnostics:{login_completion:{success:false,detail:'synthetic completion failure'}}};renderAccounts(values);
assert(text(bCard()).includes('synthetic completion failure'));
assert(text(bCard()).includes('回执失败可能已保存凭据'));
values[1].last_failure={id:'historical-auth',stage:'failed',started_at:oldTime,detail:'fixture historical auth failure',diagnostics:{login_completion:{success:false,detail:'synthetic historical completion'}}};
renderAccounts(values);
assert(text(bCard()).includes('历史官方授权完成回执：synthetic historical completion'));
delete values[1].last_failure;
values[1].operation=priorOp;renderAccounts(values);
values[1].restrictions = {authentication: true}; renderAccounts(values);
assert(cardButtons(list.children[1]).find(button => button.textContent === "单独登录").disabled);
assert(cardButtons(list.children[1]).find(button => button.textContent === "刷新配额").disabled);
delete values[1].restrictions;
values[1].has_credentials = false; renderAccounts(values);
assert(text(list.children[1]).includes("登录态：需要官方授权"));
values[1].has_credentials = true; values[1].login_required = false;
values[1].operation = {stage: "succeeded", login_only: true, message_status: "not_sent", started_at: oldTime};
renderAccounts(values);
assert(!cardButtons(list.children[1]).some(button => button.textContent === "单独登录"));
assert(!cardButtons(list.children[1]).find(button => button.textContent === "刷新配额").disabled);
assert.equal(nodes["#codex-refresh-selected"].textContent, "刷新配额");
assert(!text(list).includes("将在操作时检查有效性"), "common saved-login explanation belongs outside the repeated records");
card.querySelector("details").open = true;
renderAccounts(values);
assert.strictEqual(list.children[0], card, "unchanged poll must preserve the focused card");
values[0].operation.after.seven_day_used_pct = 9;
renderAccounts(values);
assert(list.children[0].querySelector("details").open, "changed result must preserve detail expansion");
assert(visible(list.children[0]).includes("配额重置时间") && visible(list.children[0]).includes("7 天 91%"));
assert(!text(list.children[0]).includes("7 天窗口已用"), "the primary usage is not repeated in details");
const selected = () => list.children.map(n => n.querySelector("input").checked);
chooseAll();
const first = list.children[0].querySelector("input");
first.checked = false; first.listeners.change();
assert(nodes["#codex-selection-count"].textContent.includes("1 / 2"));
assert(nodes["#codex-select-all"].indeterminate);
chooseAll();
assert.deepEqual(selected(), [true, true]);
assert.strictEqual(list.children[0].querySelector("input"), first, "selection changes preserve focused input");
first.checked = false; first.listeners.change();
nodes["#codex-select-none"].listeners.click();
assert.deepEqual(selected(), [false, false]);
assert.equal(nodes["#codex-selection-count"].textContent, "未选账号");
nodes["#codex-account-search"].value = "b@example";
nodes["#codex-account-search"].listeners.input();
chooseAll();
assert.deepEqual(selected(), [false, true], "select all is limited to current search results");
nodes["#codex-account-search"].value = "a@example";
nodes["#codex-account-search"].listeners.input();
assert(nodes["#codex-selection-count"].textContent.includes("筛选外 1 个"));
assert.deepEqual(list.children.map(n => n.hidden), [false, true]);
assert(text(nodes["#codex-selection-list"]).includes("b@example.test 筛选外"));
const preservedRemove = nodes["#codex-selection-list"].querySelector("button");
nodes["#codex-account-search"].listeners.input();
assert.strictEqual(nodes["#codex-selection-list"].querySelector("button"),preservedRemove);
assert(!nodes["#codex-select-only"].hidden);
chooseAll();
assert.deepEqual(selected(), [true, true], "checking the filtered list preserves selections outside the filter");
chooseAll(false);
assert.deepEqual(selected(), [false, true], "unchecking the filtered list preserves selections outside the filter");
Node.prototype.focus = function() {};
nodes["#codex-selection-list"].querySelector("button").listeners.click();
assert(nodes["#codex-selection-review"].hidden);
assert.deepEqual(selected(), [false, false]);
chooseAll();
nodes["#codex-account-search"].value = "b@example";
nodes["#codex-account-search"].listeners.input();
nodes["#codex-select-only"].listeners.click();
assert.deepEqual(selected(), [false, true], "only explicit replacement discards selections outside the filter");
nodes["#codex-account-search"].value = "none";
nodes["#codex-account-search"].listeners.input();
assert(!nodes["#codex-account-empty"].hidden);
assert(nodes["#codex-account-columns"].hidden && nodes["#codex-select-all"].disabled);
assert(nodes["#codex-selection-count"].textContent.includes("筛选外 1 个"));
nodes["#codex-account-search"].value = "";
nodes["#codex-account-search"].listeners.input();
nodes["#codex-select-none"].listeners.click();

values[0].batch_result = {...values[0].operation, batch_id: "old-batch"};
values[0].operation = {id: "refresh-a", stage: "succeeded", refresh_only: true, started_at: oldTime};
renderAccounts(values);
assert(text(list.children[0].querySelector("details")).includes("保留的批次消息：现在几点了？"));
assert(!text(list.children[0].querySelector("details")).includes("本次抽取的消息"), "quota refresh does not select another message");
for (const stage of ["failed", "succeeded"]) {
  const op = {id: `new-${stage}`, batch_id: "new-batch", stage, started_at: oldTime,
    message_status: stage === "succeeded" ? "succeeded" : "not_sent",
    ...(stage === "succeeded" ? {message: "你好！"} : {})};
  values[0].operation = op;
  renderAccounts(values, {id: "new-batch", created_at: oldTime, items: [{profile_id: "a", operation: op}]});
  const detailText = text(list.children[0].querySelector("details"));
  assert(detailText.includes("保留的批次结果"));
  assert(detailText.includes("保留的批次消息：现在几点了？"), `${stage}: previous batch text must remain visible`);
  assert.equal(detailText.includes("本次抽取的消息：你好！"), stage === "succeeded");
  assert(!detailText.includes("保留的批次消息：你好！"), "current operation must not be repeated as retained");
}
values[0].batch_result = values[0].operation;
controller.update({accounts:values, batch:{id:"new-batch",created_at:oldTime,items:[{profile_id:"a",operation:values[0].operation}]},
  quota_batch:{id:"q",created_at:oldTime,items:[{profile_id:"b",operation:{stage:"failed"}}]}});
assert.equal(nodes["#codex-receipt-summary"].textContent,"发送成功 1/1 · 配额查询完成 0/1 · 失败 1");
assert.match(text(nodes["#codex-send-items"]),/a@example.test 发送成功/);
assert.match(text(nodes["#codex-query-items"]),/b@example.test 失败/);
assert(!nodes["#codex-batch-panel"].hidden && !nodes["#codex-operation-history"].hidden);
renderAccounts(values, {id: "new-batch", created_at: oldTime, items: [{profile_id: "a", operation: values[0].operation}]});
assert(!text(list.children[0].querySelector("details")).includes("保留的批次消息"), "the same operation is shown only once");

values[0].restrictions = {quota: {created_at: oldTime}};
values[0].restriction_messages = {quota: "旧的额度限制说明"};
values[0].restriction_details = ["旧的额度限制说明"];
values[0].last_quota = {observed_at: oldTime, seven_day_used_pct: 100, seven_day_resets_at: 1,
  ordinary_usage_allowed: false, rate_limit_reached_type: "workspace_member_credits_depleted"};
values[0].operation = {id: "blocked-send", stage: "failed", started_at: oldTime,
  message_status: "not_sent", failure: {category: "locallyPaused", stage: "queued"}};
renderAccounts(values);
assert(visible(list.children[0]).includes("未发送"));
assert(visible(list.children[0]).includes("上次配额窗口已过，当前额度待复查"));
assert(visible(list.children[0]).includes("上次余量"));
assert(visible(list.children[0]).includes("刷新配额"));
assert(!visible(list.children[0]).includes("最近发送：未完成"));
values[0].operation = {id: "failed-query", refresh_only: true, stage: "failed", started_at: "2026-11-05T08:27:21Z",
  detail: "本次未取得新读数", message_status: "not_sent", failure: {category: "unknown", stage: "reading"},
  diagnostics: {last_request: "account/rateLimits/read", rpc_failure: {rpc_code: -32603, http_status: 401,
    upstream_code: "token_revoked", detail: "session expired"}}};
controller.update({accounts: values, upstream_pause: {id: "pause"}});
let failed = list.children[0];
assert(visible(failed).includes("配额查询失败"));
assert(visible(failed).includes("发送受限"));
assert(text(failed).includes("发送仍因此前额度限制暂停"));
assert(text(failed).includes("工作区成员额度已耗尽") && text(failed).includes(oldTime));
assert(text(failed).includes("通道暂停与检查"));
assert(!text(failed).includes("记录于"), "same restriction and observation time is shown once in the explanation");
const originalFormatDate = window.AgentMonitor.formatDate;
window.AgentMonitor.formatDate = value => new Date(value).toISOString().slice(0, 19);
values[0].restrictions.quota.created_at = "2026-10-08T02:00:00.001037+00:00";
renderAccounts(values);
assert(!text(list.children[0]).includes("记录于"), "subsecond differences must not repeat the same displayed time");
values[0].restrictions.quota.created_at = "2026-11-04T08:27:21Z";
renderAccounts(values);
assert(text(list.children[0]).includes("记录于"), "a separate restriction time must remain available");
window.AgentMonitor.formatDate = originalFormatDate;
values[0].restrictions.quota.created_at = oldTime;
controller.update({accounts: values, upstream_pause: {id: "pause"}});
failed = list.children[0];
assert(!visible(failed).includes("可刷新配额"), "paused channel must not recommend a disabled refresh action");
assert(text(failed).includes("观测于") && text(failed).includes("7 天 0%"), "failed read retains dated last successful quota");
assert(text(failed).includes("RPC -32603 · 上游 HTTP 401 · 上游代码 token_revoked"));
assert(text(failed).includes("session expired"));
assert(cardButtons(failed).find(button => button.textContent === "刷新配额").disabled);
values[0].operation.failure.category = "locallyPaused";
renderAccounts(values);
assert(visible(list.children[0]).includes("配额查询未执行"));
values[0].operation.stage = "succeeded";
values[0].last_failure = {...values[0].operation, stage: "failed"};
values[0].operation.recovery_pause_id = "pause";
delete values[0].operation.failure;
renderAccounts(values);
assert(!visible(list.children[0]).includes("最近查询完成"));
assert(!text(list.children[0]).includes("最近查询已完成"), "completed quota result is already on the card");
assert(text(list.children[0]).includes("最近配额查询：已完成"));
assert(visible(list.children[0]).includes("发送受限"), "successful query does not imply send permission");
const sections = list.children[0].querySelector("details").querySelector("div").children;
assert(sections.find(s=>text(s.children[0]) === "历史记录") && text(sections.find(s=>text(s.children[0]) === "历史记录")).includes("历史请求错误摘要（已脱敏）：session expired"));
assert(!sections.find(s=>text(s.children[0]) === "技术细节"), "recovered operation must not show stale failure as current diagnostics");
assert(!cardButtons(list.children[0]).find(button => button.textContent === "刷新配额").disabled);
assert(cardButtons(list.children[0]).find(button => button.textContent === "发送一条消息").disabled);

// Recreating the controller models both a document reload and SPA re-entry.
values[0].account_id = "workspace-a";
values[1].account_id = "workspace-b";
let confirmText;
window.confirm = message => {confirmText = message; return false;};
renderAccounts([values[0], {...values[1], email: values[0].email}]);
switches(list.children[1])[0].listeners.click();
assert.match(confirmText, /a@example.test.*workspace-b/);
assert(!confirmText.includes("workspace-a"));
renderAccounts(values);
nodes["#codex-account-search"].value = "a@example";
nodes["#codex-account-search"].listeners.input();
chooseAll();
assert.deepEqual(selected(), [true, false]);
function reload() {
  delete root.dataset.initialized;
  list.replaceChildren();
  nodes["#codex-account-search"].value = "";
  nodes["#codex-account-filter"].value = "all";
  const next = require("./web/codex-accounts.js").init({autoLoad: false});
  next.update({accounts: values});
  return next;
}
let next = reload();
assert.equal(nodes["#codex-account-search"].value, "a@example", "reload retains the reader filter");
assert(!nodes["#codex-batch-panel"].hidden);
assert.deepEqual(selected(), [true, false], "reload retains the exact selected identity");
const inherited = new Map(draftStore);
for (const [key, value] of inherited) draftStore.set(key, JSON.stringify({...JSON.parse(value), batchMode: false}));
reload();
assert.deepEqual(selected(), [false, false], "an older draft with batch mode off must not restore a stale selection");
for (const entry of inherited) draftStore.set(...entry);
next = reload();
values[0] = {...values[0], email: "changed@example.test"};
next.update({accounts: values});
assert.deepEqual(selected(), [false, false], "same profile with changed email is not the selected identity");
values[0] = {...values[0], email: "a@example.test"};
draftStore.clear(); for (const entry of inherited) draftStore.set(...entry);
next = reload();
assert.deepEqual(selected(), [true, false], "browser-copied valid drafts still undergo restoration");
values[0] = {...values[0], account_id: "different-workspace"};
next.update({accounts: values});
assert.deepEqual(selected(), [false, false]);
chooseAll();
values[0] = {...values[0], disabled: true};
next.update({accounts: values});
assert.deepEqual(selected(), [false, false]);
values[0] = {...values[0], disabled: false};
chooseAll();
values[0] = {...values[0], eligible: false};
next.update({accounts: values});
assert(!nodes["#codex-selection-count"].textContent.includes("已选 1"));
values[0] = {...values[0], eligible: true};
next.update({accounts: values});
chooseAll();
next.update({accounts: [values[1]]});
assert.equal(nodes["#codex-selection-count"].textContent, "未选账号", "removed identities leave selection");
next.update({accounts: values});
chooseAll();
nodes["#codex-select-none"].listeners.click();
reload();
assert.deepEqual(selected(), [false, false], "ending selection survives reload");
assert(!nodes["#codex-batch-panel"].hidden);
for (const key of draftStore.keys()) draftStore.set(key, "{bad json");
reload();
assert.deepEqual(selected(), [false, false], "malformed storage cannot invent selection");
chooseAll();
const retained = new Map(draftStore);
window.sessionStorage.setItem = () => {throw Error("storage blocked");};
nodes["#codex-select-none"].listeners.click();
reload();
assert.deepEqual(selected(), [false, false], "failed draft write must remove the earlier cancelled selection");
assert(!nodes["#codex-batch-panel"].hidden);
nodes["#codex-account-search"].value = "b@example";
nodes["#codex-account-search"].listeners.input();
assert.deepEqual(list.children.map(n => n.hidden), [true, false], "storage failure does not break filtering");
assert(nodes["#codex-account-draft-status"].textContent.includes("无法保留"));
for (const entry of retained) draftStore.set(...entry);
window.sessionStorage.removeItem = () => {throw Error("all storage mutations blocked");};
nodes["#codex-account-search"].listeners.input();
assert(nodes["#codex-account-draft-status"].textContent.includes("旧草稿仍可能恢复"));

// A shortcut may outlive its pause. Resolve it against the newly loaded snapshot.
Node.prototype.scrollIntoView = function() {};
Node.prototype.focus = function() {};
nodes["#codex-recovery-body"] = new Node();
nodes["#codex-recovery-body"].appendChild = node => nodes["#codex-recovery-body"].append(node);
const openedPanels = [];
window.AgentMonitor.createRecoveryPanel = (machine, options) => {
  openedPanels.push([machine, options.profile, options.pauseScope]);
  return new Node();
};
window.location = {pathname:"/accounts", search:"?profile=b&task=quota-recovery"};
values[1] = {...values[1], account_quota_pause:{id:"pause-b"}};
reload();
assert.deepEqual(openedPanels, [["self", "monitor-b", "account"]]);
values[1] = {...values[1], account_quota_pause:null};
reload();
assert.equal(openedPanels.length, 1, "a cleared pause must not open another recovery");
assert(nodes["#codex-account-notice"].textContent.includes("当前没有配额暂停"));

// A shared pause can block a different account from the one that must be checked.
window.location.search = "";
const pauses = {id:"shared", source:{profile_id:"a"}};
const origin = {id:"b", email:"b@example.test", account_id:"workspace-b", eligible:true};
let returnToWork, routeNote, focused = null, reads = 0, failRead = false;
Node.prototype.focus = function() {focused = this;};
window.AgentMonitor.ensureTimezone = async () => {};
window.AgentMonitor.createRecoveryPanel = (machine, options) => {
  assert.equal(machine, "self");
  assert.equal(options.profile, undefined, "checking the shared pause must not target the blocked card");
  returnToWork = options.onContinue;
  routeNote = options.quotaPauseRouteNote;
  return new Node();
};
draftStore.clear();
for (const id of ["#codex-pause-recovery", "#codex-quota-retry", "#codex-operation-history", "#codex-quota-batch-status"]) nodes[id] = new Node();
const view = reload();
let currentBatch = null;
let currentAccounts = [values[0], origin];
global.fetch = async (url, options) => {
  assert.equal(url, "/api/codex-accounts");
  assert.equal(options.method, "GET");
  reads++;
  if (failRead) throw Error("fixture unavailable");
  return {ok:true, json:async () => ({accounts:currentAccounts, quota_batch:currentBatch})};
};
async function checkCardReturn() {
  view.update({accounts:currentAccounts, upstream_pause:pauses});
  const blocked = list.children.find(card => card.dataset.id === "b");
  assert(!cardButtons(blocked).some(b => b.textContent === "查看通道恢复操作"));
  blocked.querySelector("details").open = true;
  nodes["#codex-pause-recovery"].listeners.click();
  assert.equal(reads, 0, "opening the recovery panel does not run an account operation");
  await returnToWork();
  assert.equal(focused?.dataset.id, "b");
  assert(!cardButtons(focused).some(b => b.textContent === "查看通道恢复操作"));
  assert(!selected().some(Boolean), "returning to one account must not select a batch");
  focused = null;
  currentAccounts = [values[0], {...origin, account_id:"different-workspace"}];
  const changed = await returnToWork();
  assert.equal(focused, null, "a replacement must not inherit the original action");
  assert(changed.includes("原账号"));
  failRead = true;
  await returnToWork();
  assert.equal(focused, null, "a failed read must not navigate using stale account data");
  assert(nodes["#codex-account-notice"].textContent.includes("更新账号状态"));

  failRead = false;
  const at = "2026-12-03T09:42:05Z";
  const event = {scope:"b".repeat(32), target:"https://chatgpt.com", result:"confirmed_generation_changed", at};
  const trace = {last_request:"account/rateLimits/read", last_request_at:at, rpc_failure:{stage:"quota_read", rpc_code:-32603},
    network:{coverage:"recent_connections_only", events:[event]}};
  currentAccounts = [{...origin, last_failure:{id:"last-failed", stage:"failed", diagnostics:trace}}];
  currentBatch = {id:"original", items:[{profile_id:"b", operation:{stage:"failed"}}]};
  view.update({accounts:currentAccounts, quota_batch:currentBatch, upstream_pause:pauses});
  list.children[0].querySelector("details").open = false;
  nodes["#codex-pause-recovery"].listeners.click();
  const failurePause = {source:{profile_id:"b", operation_id:"last-failed"}};
  assert.match(routeNote(failurePause), /出口确认已失效/);
  assert(text(list).includes("出口确认已失效"), "the original account also shows its saved observation");
  assert(!routeNote({source:{profile_id:"b", operation_id:"different"}}));
  for (const bad of [{...event, at:"2026-12-02T00:00:00Z"}, {...event, target:"https://auth.openai.com"},
                     {...event, scope:""}]) {
    trace.network.events = [bad];
    assert(!routeNote(failurePause), "unrelated connections must not explain the quota failure");
  }
  trace.network.events = [event, {...event, scope:"different"}];
  assert(!routeNote(failurePause));
  trace.network.events = [event];
  await returnToWork();
  assert.equal(focused, nodes["#codex-quota-retry"], "pending work still leads to continuation");
  currentBatch.items[0].operation.stage = "succeeded";
  await returnToWork();
  assert(nodes["#codex-operation-history"].open, "finishing the batch must reveal its receipt");
  assert.equal(focused, nodes["#codex-quota-batch-status"]);
  assert(focused.textContent.includes("1/1 已完成"));
  focused = null;
  currentBatch = {...currentBatch, id:"replacement"};
  assert((await returnToWork()).includes("批次已变化"));
  assert.equal(focused, null, "do not redirect to the replacement batch");
}
checkCardReturn().catch(error => {console.error(error); process.exitCode = 1;});



'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_batch_status_and_chart_tables_remain_keyboard_readable(self):
        from html.parser import HTMLParser

        class Tree(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.locations = {}

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get("id"):
                    self.locations[attrs["id"]] = (list(self.stack), attrs)
                if tag not in {"meta", "link", "input", "br", "hr"}:
                    self.stack.append((tag, attrs))

            def handle_endtag(self, tag):
                for index in range(len(self.stack) - 1, -1, -1):
                    if self.stack[index][0] == tag:
                        del self.stack[index:]
                        break

        tree = Tree()
        tree.feed((ROOT / "web/accounts.html").read_text())
        parents, attrs = tree.locations["codex-batch-status"]
        self.assertEqual(parents[-1][1]["id"], "codex-batch-continuation")
        self.assertIn("codex-recent-tasks", [attrs.get("id") for _, attrs in parents])
        self.assertNotIn("codex-batch-panel", [attrs.get("id") for _, attrs in parents])
        self.assertEqual(attrs["aria-live"], "polite")
        tree = Tree()
        tree.feed((ROOT / "web/index.html").read_text())
        for name in ("daily-cost-data", "top-projects-data", "model-mix-data"):
            self.assertIn("chart-data-disclosure", tree.locations[name][1]["class"])

    def test_refresh_all_quota_action_is_visible_and_uses_approval_action(self):
        index = (ROOT / "web/accounts.html").read_text()
        accounts = (ROOT / "web/codex-accounts.js").read_text()
        egress = (ROOT / "web/account-egress.js").read_text()
        self.assertNotIn('id="codex-refresh-all"', index)
        self.assertIn('id="codex-refresh-selected"', index)
        self.assertIn('refreshSelected?.addEventListener("click", () => refreshAllQuotas("refresh-selected"))', accounts)
        self.assertIn('approval_action: action', accounts)
        self.assertIn('"refresh-all":"刷新全部账号配额"', egress)

    def test_session_detail_preserves_refresh_collection_and_page_watch(self):
        script = r'''
const fs = require("fs"), assert = require("assert");
const calls = [], timers = [], listeners = [];
function node() {
  return { hidden: false, textContent: "", innerHTML: "", value: "30d",
    addEventListener(k, fn) { this[k] = fn; }, setAttribute() {}, appendChild() {} };
}
const nodes = Object.fromEntries([
  "#session-list-panel", "main h1", "#range", "#sort", "main",
  "#session-identity", "#session-copy", "#session-detail-content", "#refresh",
  "#session-scope-toggle", "#session-scope", "#session-title", "#session-time"
].map(k => [k, node()]));
global.window = {
  location: { origin: "http://example.test", pathname: "/sessions",
    search: "?session=s1&session_machine=node-b",
    href: "http://example.test/sessions?session=s1&session_machine=node-b" },
  history: { replaceState() {} },
  setInterval(fn, ms) { timers.push({fn, ms}); },
  addEventListener(k, fn) { listeners.push({k, fn}); }
};
global.document = {
  readyState: "loading", addEventListener(k) { listeners.push({k}); },
  querySelector(k) { return nodes[k] || null; }, querySelectorAll() { return []; },
  createElement() { return node(); }
};
global.fetch = async u => {
  calls.push(String(u));
  return { ok: true, json: async () => String(u).includes("/api/timezone")
    ? {timezone: "UTC"} : String(u).includes("/api/refresh")
    ? {machines: [], refresh_requested: 1, refresh_completed: 1, syncing: false}
    : {entries: []} };
};
require("./web/app.js")();
(async () => {
  await window.AgentMonitor.initSessions(); calls.length = 0;
  Object.defineProperty(globalThis, "navigator", {value: {}, configurable: true});
  let clipboard, field;
  document.body = {appendChild(el) { field = el; }};
  document.createElement = () => ({style: {}, select() {}, remove() {}});
  document.execCommand = () => { clipboard = field.value; return true; };
  nodes["#session-copy"].focus = () => {};
  await nodes["#session-copy"].click({currentTarget: nodes["#session-copy"], target: nodes["#session-copy"]});
  assert.equal(clipboard, "s1", "HTTP detail must copy the actual session ID");
  assert.equal(nodes["#session-copy"].textContent, "已复制");
  document.execCommand = () => false;
  await nodes["#session-copy"].click({currentTarget: nodes["#session-copy"], target: nodes["#session-copy"]});
  assert.equal(nodes["#session-copy"].textContent, "复制失败，请选中 ID 复制");
  await nodes["#refresh"].click();
  assert.deepStrictEqual(calls, ["http://example.test/api/refresh",
    "http://example.test/api/session/s1?session=s1&session_machine=node-b&machine=node-b"]);
  assert.deepStrictEqual(timers.map(t => t.ms), [30000]);
  assert(listeners.some(t => t.k === "focus"));
  assert(listeners.some(t => t.k === "visibilitychange"));
  calls.length = 0; await timers[0].fn();
  assert.deepStrictEqual(calls, ["http://example.test/api/session/s1?session=s1&session_machine=node-b&machine=node-b"]);
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_overview_supports_reported_codex_five_hour_quota(self):
        """Both reported windows render; absent observations remain unknown."""
        js = app_source()

        claude = self.quota_provider_config(js, "claude")
        codex = self.quota_provider_config(js, "codex")

        self.assertIn("QUOTA_WINDOW_5H", claude)
        self.assertIn("QUOTA_WINDOW_7D", claude)
        self.assertIn("QUOTA_WINDOW_5H", codex)
        self.assertIn("QUOTA_WINDOW_7D", codex)
        # The config constrains rendering only if the renderer reads it. Without
        # these, a row that emitted a value for every column would leave the
        # assertions above true while every Codex row grew a 5h figure.
        self.assertIn("row.appendChild(quotaWindowCell(provider, spec, display))", js)
        # "n/a" and the em dash are different facts: no such window at all, vs
        # no reading for one that exists. One glyph in two weights carries
        # neither to a screen reader nor to anyone who cannot hover a tooltip.
        self.assertIn('cell.textContent = "不适用"', js)
        self.assertIn("window.key === spec.key", js)
        self.assertIn("没有 ${spec.key} 窗口", js)

    def test_overview_spend_names_the_machines_it_is_not_counting(self):
        """Spend totals are fleet sums; a machine whose refresh failed is
        silently absent from them. The qualifier lives beside the figures, not
        only in the sync panel a section above."""
        script = r'''
const fs = require("fs");
const nodes = {
  "#sync-panel": { open: false },
  "#sync-coverage": { textContent: "" },
  "#sync-summary": { textContent: "" },
  "#sync-machines": { innerHTML: "" },
  "#spend-coverage": { textContent: "", hidden: true },
};
global.window = { location: { origin: "http://example.test", pathname: "/", search: "" }, history: { replaceState() {} } };
global.document = {
  readyState: "loading", addEventListener() {},
  querySelector(selector) { return nodes[selector] || null; },
  querySelectorAll() { return []; },
};
require("./web/app.js")();
function base(name) {
  return { name, admitted: true, availability: "reachable", stale: false, syncing: false, reason: null,
    generated_at: "2026-09-14T08:15:42Z", last_attempt_outcome: "success", totals_schema_version: 2,
    generation_totals_basis: "project_independent_usage", generation_legacy_fallback_bucket_count: 0 };
}
function status(machines) {
  return { coverage: { admitted: machines.length, declared: machines.length }, syncing: false, machines };
}
const behind = Object.assign(base("node-b"), { availability: "unreachable", stale: true, reason: "Export refused" });
const excluded = Object.assign(base("node-a"), { admitted: false, availability: "never", generated_at: null });
window.AgentMonitor.renderSyncStatus(status([behind, base("node-c"), excluded]));
require("assert").equal(nodes["#sync-panel"].open, false, "failure summary must not push the KPI below the fold");
require("assert").match(nodes["#sync-summary"].textContent, /node-b/);
require("assert").match(nodes["#sync-machines"].innerHTML, /采集详情/);
require("assert").match(nodes["#sync-machines"].innerHTML, /检查.*采集/);
const shown = { text: nodes["#spend-coverage"].textContent, hidden: nodes["#spend-coverage"].hidden };
// Stale after a server restart: reachable is unknown and nothing has failed,
// so the note must not claim a refresh failure.
const restarted = Object.assign(base("node-c"), { stale: true, availability: "unknown", last_attempt_outcome: "unknown_since_restart" });
window.AgentMonitor.renderSyncStatus(status([restarted]));
const staleOnly = { text: nodes["#spend-coverage"].textContent, hidden: nodes["#spend-coverage"].hidden };
window.AgentMonitor.renderSyncStatus(status([base("node-b"), base("node-c")]));
const healthy = { text: nodes["#spend-coverage"].textContent, hidden: nodes["#spend-coverage"].hidden };
const future = Object.assign(base("clock-ahead"), {generated_at: new Date(Date.now() + 86400000).toISOString()});
window.AgentMonitor.renderSyncStatus(status([future]));
require("assert").match(nodes["#sync-machines"].innerHTML, /更新时间超前/);
window.AgentMonitor.renderSyncStatus(status([Object.assign(base("recent"), {generated_at: new Date(Date.now() - 10000).toISOString()})]));
require("assert").match(nodes["#sync-machines"].innerHTML, /刚刚/);
require("assert").doesNotMatch(nodes["#sync-machines"].innerHTML, /更新时间超前/);
process.stdout.write(JSON.stringify({ shown, staleOnly, healthy }));
'''
        self.assertIn('id="spend-coverage"', (ROOT / "web" / "index.html").read_text())
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["shown"]["hidden"])
        self.assertIn("node-b", payload["shown"]["text"])
        self.assertIn("2026", payload["shown"]["text"])
        self.assertIn("当前金额小计可能不完整", payload["shown"]["text"])
        self.assertFalse(payload["staleOnly"]["hidden"])
        self.assertIn("node-c", payload["staleOnly"]["text"])
        self.assertNotIn("失败", payload["staleOnly"]["text"])
        # Overview has no machine coverage count. An excluded source did
        # not contribute at all, unlike a stale admitted source.
        self.assertIn("node-a 未计入合计", payload["shown"]["text"])
        self.assertNotIn("node-c", payload["shown"]["text"])
        self.assertTrue(payload["healthy"]["hidden"])
        self.assertEqual(payload["healthy"]["text"], "")

    def test_chart_box_says_so_when_the_chart_library_did_not_load(self):
        """The production reading was three empty panels and no message when
        /web/vendor/chart.umd.min.js returned 404. Empty must not read as
        "nothing spent"."""
        script = r'''
const fs = require("fs");
// The box already holds Explore's hidden no-data element, which shares the
// .chart-empty-state class; the library note must still be added beside it.
const box = {
  children: [{ id: "pivot-chart-empty", className: "empty-state chart-empty-state", hidden: true }],
  querySelector(sel) { return this.children.find((c) => (" " + c.className + " ").includes(" " + sel.slice(1) + " ")) || null; },
  appendChild(n) { this.children.push(n); },
};
const canvas = { parentElement: box };
global.window = { location: { origin: "http://example.test", pathname: "/", search: "" }, history: { replaceState() {} } };
global.document = {
  readyState: "loading", addEventListener() {},
  querySelector(selector) { return selector === "#daily-cost-chart" ? canvas : null; },
  querySelectorAll() { return []; },
  createElement(tag) { return { tag, className: "", textContent: "" }; },
};
require("./web/app.js")();
window.AgentMonitor.chart("dailyCost", "daily-cost-chart", { type: "line" });
window.AgentMonitor.chart("dailyCost", "daily-cost-chart", { type: "line" });
process.stdout.write(JSON.stringify(box.children));
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        children = json.loads(result.stdout)
        self.assertEqual(len(children), 2, "one note per box, not one per render")
        self.assertIn("chart.umd.min.js", children[1]["textContent"])
        self.assertIn("chart-library-missing", children[1]["className"])

    def test_overview_range_card_names_the_window_it_reports(self):
        """A cost figure whose window comes from a control elsewhere on the page
        has to carry that window in its own heading, and must not claim a wider
        one than the stored history covers.

        Driven through renderRangeCost rather than grepped: the label is built,
        not literal, and the coverage qualifier appears only for some payloads.
        """
        script = r'''
const fs = require("fs");

function makeNode() {
  return { textContent: "" };
}

const nodes = {
  "#range-label": makeNode(),
  "#range-cost": makeNode(),
  "#range-context": makeNode(),
};

global.window = {
  location: { origin: "http://example.test", pathname: "/", search: "" },
  history: { replaceState() {} },
};
global.document = {
  readyState: "loading",
  body: { appendChild() {} },
  addEventListener() {},
  querySelector(selector) { return nodes[selector] || null; },
  querySelectorAll() { return []; },
  createElement() { return makeNode(); },
};

require("./web/app.js")();

const spend = { cost_usd: 54057.3423242, tokens: 68056341922 };

function read(range, selected, coverage) {
  Object.values(nodes).forEach((node) => { node.textContent = ""; });
  window.AgentMonitor.renderRangeCost(range, selected, coverage);
  return {
    label: nodes["#range-label"].textContent,
    cost: nodes["#range-cost"].textContent,
    context: nodes["#range-context"].textContent,
  };
}

const partial = { earliest_date: "2026-04-21", partial_before_range: true };
const complete = { earliest_date: "2026-04-21", partial_before_range: false };

process.stdout.write(JSON.stringify({
  thirtyDays: read(spend, "30d", complete),
  allHistory: read(spend, "all", complete),
  allHistoryPartial: read(spend, "all", partial),
  noCoverage: read(spend, "30d", null),
  // What `_rollup_coverage` returns on a host that has never rolled up:
  // a full dict that knows nothing. The zeros are what such a host reports.
  emptyRollup: read({ cost_usd: 0, tokens: 0 }, "all",
    { earliest_date: null, range_start: null, partial_before_range: false }),
  // Positively partial but with no date to name — no current producer emits
  // this, but the branch must not read it as "covered".
  partialNoDate: read(spend, "all", { partial_before_range: true, earliest_date: null }),
  legacyPayload: read(undefined, "30d", complete),
}));
'''
        html = (ROOT / "web" / "index.html").read_text()
        # The stub below answers to these three selector strings whatever the
        # markup says, so the behavioural half of this test passes even if an id
        # is renamed. Pin them here, as #quota-accounts already is.
        for element_id in ("range-label", "range-cost", "range-context"):
            self.assertIn(f'id="{element_id}"', html)
        self.assertNotIn('id="today-tokens"', html)
        self.assertNotIn('id="week-tokens"', html)
        self.assertIn('id="week-context"', html)

        result = subprocess.run(
            ["node", "-e", script], cwd=ROOT, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)

        # The heading, not the toolbar, says which window the figure covers.
        self.assertEqual(payload["thirtyDays"]["label"], "近 30 天成本")
        self.assertEqual(payload["allHistory"]["label"], "全部历史成本")
        self.assertEqual(payload["thirtyDays"]["cost"], "$54,057.34")

        # "All history" is the widest claim on the page and the one this host
        # cannot honour: the rollup starts at a collection date. The qualifier
        # travels with the figure rather than living a screen below it.
        self.assertEqual(payload["allHistory"]["context"], "")
        self.assertEqual(payload["allHistoryPartial"]["context"], "自 2026-04-21 起")
        self.assertNotIn("tokens", payload["allHistoryPartial"]["context"])
        # Silence about coverage is not a report of full coverage. The branch
        # keys on what coverage said, not on whether the object arrived — the
        # producer returns a full dict even when it knows nothing.
        self.assertEqual(payload["noCoverage"]["context"], "覆盖范围未知")
        self.assertEqual(payload["partialNoDate"]["context"], "覆盖范围未知")
        self.assertEqual(payload["thirtyDays"]["context"], "")

        # An empty rollup DB is the case that matters most, because its numbers
        # are zeros: "we collected nothing" must not render as "you spent
        # nothing ever" under the widest heading the page can show.
        self.assertEqual(payload["emptyRollup"]["label"], "全部历史成本")
        self.assertEqual(payload["emptyRollup"]["cost"], "$0.00")
        self.assertEqual(payload["emptyRollup"]["context"], "覆盖范围未知")

        # A server that predates the field must not leave a live-looking heading
        # over a zero or a stale figure.
        self.assertEqual(payload["legacyPayload"]["cost"], "—")
        self.assertEqual(payload["legacyPayload"]["context"], "此服务未提供")

        js = app_source()
        self.assertIn('自周一 00:00', js)
        self.assertIn('日期按 GMT+8', (ROOT / 'web/index.html').read_text())

    def test_overview_quota_is_a_table_with_a_column_per_window(self):
        """Alignment across rows is what the reader compares on. A table gives
        it by construction; the card layout it replaced needed fixed CSS slots
        to simulate it, and got it wrong by 260px before that."""
        html = (ROOT / "web" / "index.html").read_text()
        js = app_source()
        prose = " ".join(html.split())

        self.assertIn('<table id="quota-accounts"', prose)
        header = re.search(r"<thead>\s*<tr>(.*?)</tr>\s*</thead>", prose).group(1)
        self.assertEqual(
            [re.sub(r"<[^>]+>", "", cell).replace("↕", "").replace("↑", "").strip() for cell in re.findall(r"<th[^>]*>(.*?)</th>", header)],
            ["账号", "服务商", "5 小时余量", "5 小时重置", "7 天余量", "7 天重置", "额外重置次数", "套餐", "关联机器", "配额更新"],
        )
        # Two files decide one thing. The header row is static markup; the cells
        # under it are emitted in QUOTA_COLUMNS order. Reorder one and every
        # figure lands under the wrong heading with nothing failing — the values
        # are all still there, just relabelled.
        columns = re.search(r"const QUOTA_COLUMNS = \[([^\]]+)\]", js).group(1)
        self.assertEqual(
            [name.strip() for name in columns.split(",") if name.strip()],
            ["QUOTA_WINDOW_5H", "QUOTA_WINDOW_7D"],
        )
        self.assertIn("renderQuotaAccounts", js)
        # A value belongs under the header of the window it came from. The
        # collapsed group's highest-usage pill was placed in the second cell
        # regardless of which window produced it, so a 5h figure could sit under
        # "7d used" — in a table the column is the claim.
        self.assertIn("${worst.spec.key} 已用 ${worst.used}%", js)
        # The one thing the numbers cannot say for themselves: rows are per
        # account and must not be added up.
        self.assertIn("当前配额不随报表日期变化。", prose)

    def test_overview_compares_remaining_quota_and_retains_consumption(self):
        """Expose the metric explanation once, including the difference between exhaustion and missing data."""
        html = (ROOT / "web" / "index.html").read_text()
        js = app_source()
        prose = " ".join(html.split())

        self.assertIn("配额用量", prose)
        self.assertIn('id="quota-window-guide"', prose)
        self.assertIn("0% 表示该窗口用尽", prose)
        self.assertIn("未知表示没有读数", prose)

    def test_overview_quota_uses_numeric_headroom_without_duplicate_warnings(self):
        js = app_source()
        cell = js[js.index("  function quotaWindowCell"):js.index("  function quotaResetCell")]
        self.assertIn('fill.style.setProperty("--quota-fill", String(remaining / 100))', cell)
        self.assertNotIn("quotaBandPill", cell)
        self.assertIn('cell.appendChild(reset)', cell)

    def test_plan_details_show_only_the_selected_source(self):
        """Old login metadata must not compete with the selected quota plan."""
        script = r'''
const fs = require("fs");

function makeNode(tagName = "div") {
  let ownText = "";
  const node = {
    tagName: String(tagName).toUpperCase(),
    className: "",
    dataset: {},
    attributes: {},
    children: [],
    style: { values: {}, setProperty(name, value) { this.values[name] = String(value); } },
    listeners: {},
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] || null; },
    addEventListener(name, callback) { this.listeners[name] = callback; },
  };
  node.classList = {
    add(...names) {
      const values = new Set(node.className.split(/\s+/).filter(Boolean));
      names.forEach((name) => values.add(name));
      node.className = Array.from(values).join(" ");
    },
    contains(name) { return node.className.split(/\s+/).includes(name); },
  };
  Object.defineProperty(node, "textContent", {
    get() { return ownText + node.children.map((child) => child.textContent || "").join(""); },
    set(value) { ownText = String(value); node.children = []; },
  });
  return node;
}

function descendants(node) {
  return [node].concat(node.children.flatMap((child) => descendants(child)));
}

global.window = {
  location: { origin: "http://example.test", pathname: "/", search: "" },
  history: { replaceState() {} },
};
global.document = {
  readyState: "loading",
  body: makeNode("body"),
  addEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  createElement(tagName) { return makeNode(tagName); },
  createTextNode(text) { const node = makeNode("#text"); node.textContent = text; return node; },
};

require("./web/app.js")();

function reading(account) {
  const cell = makeNode("section");
  window.AgentMonitor.appendQuotaSourceFacts(cell, {key:"codex"}, account);
  const marker = descendants(cell)
    .find((node) => node.tagName === "SPAN" && node.textContent.includes("两份套餐记录不同"));
  return {
    text: cell.textContent,
    marker: marker ? { text: marker.textContent, title: marker.title || "" } : null,
    planText: window.AgentMonitor.quotaPlanCell(account).textContent,
  };
}

const known = {
  account_id: "acct-1",
  account_label: "a@b.c",
  account_state: "known",
  presence: "in_use",
};

process.stdout.write(JSON.stringify({
  disagree: reading({
    ...known, account_plan: "pro", reading_plan: "pro", credential_plan: "prolite",
  }),
  agree: reading({
    ...known, account_plan: "pro", reading_plan: "pro", credential_plan: "pro",
  }),
  // Login metadata is a fallback only when the quota reading has no plan.
  credentialOnly: reading({
    ...known, account_plan: "prolite", reading_plan: null, credential_plan: "prolite",
  }),
  readingOnly: reading({
    ...known, account_plan: "pro", reading_plan: "pro", credential_plan: null,
  }),
  // An older exporter sends neither raw field, and its account_plan still
  // carries the old meaning — the credential plan. Using "pro" here would
  // pin nothing: it is the value the new semantics produce.
  olderExporter: reading({ ...known, account_plan: "prolite" }),
  // Both of these mirror what the exporter can actually emit. Signed out means
  // no account object, so there is no credential plan to carry; unstamped means
  // a block old enough to have no account key at all, which cannot have these
  // fields either. Fixtures that gave them a credential plan would have pinned
  // the account_state guard against a shape no producer reaches.
  signedOut: reading({
    ...known,
    account_state: "signed_out",
    account_plan: "pro",
    reading_plan: "pro",
    credential_plan: null,
  }),
  unstamped: reading({ ...known, account_state: "unstamped", account_plan: "prolite" }),
  remembered: reading({
    ...known,
    presence: "remembered",
    account_plan: "pro",
    reading_plan: null,
    credential_plan: null,
  }),
  planless: reading({ ...known, account_plan: null, credential_plan: "prolite" }),
  nonString: reading({
    ...known, account_plan: "pro", reading_plan: "pro", credential_plan: 7,
  }),
}));
'''
        result = subprocess.run(
            ["node", "-e", script], cwd=ROOT, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)

        selected = payload["disagree"]
        self.assertIsNone(selected["marker"])
        self.assertIn("配额记录中的套餐：Pro (More)", selected["text"])
        self.assertNotIn("原始值：prolite", selected["text"])
        self.assertNotIn("本地登录信息", selected["text"])
        self.assertNotIn("记录不同", selected["planText"])
        fallback = payload["credentialOnly"]["text"]
        self.assertIn("本地登录信息中的套餐：Pro（原始值：prolite）", fallback)
        self.assertIn("更新时间未知", fallback)
        self.assertNotIn("配额记录中的套餐", fallback)
        for case, value in payload.items():
            with self.subTest(case=case):
                self.assertIsNone(value["marker"])
                self.assertNotIn("记录不同", value["planText"])

        # No plan at all keeps the existing placeholder (ux-contract G4c);
        # a credential-side plan does not get promoted into the empty slot.
        self.assertEqual(payload["planless"]["planText"], "—")

    def test_remembered_quota_rows_are_historical_without_changing_live_alerts(self):
        """A frozen reading is historical context, not a present-tense alarm.

        The same remembered account exercises both sides of its own reset time.
        Live rows are the negative control: their provider/plan badges, stale
        warning and usage warning remain exactly where the existing UI put them.
        """
        script = r'''
const fs = require("fs");

function makeNode(tagName = "div") {
  let ownText = "";
  const node = {
    tagName: String(tagName).toUpperCase(),
    className: "",
    dataset: {},
    attributes: {},
    children: [],
    style: {
      values: {},
      setProperty(name, value) { this.values[name] = String(value); },
    },
    listeners: {},
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] || null; },
    addEventListener(name, callback) { this.listeners[name] = callback; },
  };
  node.classList = {
    add(...names) {
      const values = new Set(node.className.split(/\s+/).filter(Boolean));
      names.forEach((name) => values.add(name));
      node.className = Array.from(values).join(" ");
    },
    contains(name) { return node.className.split(/\s+/).includes(name); },
  };
  Object.defineProperty(node, "textContent", {
    get() { return ownText + node.children.map((child) => child.textContent || "").join(""); },
    set(value) { ownText = String(value); node.children = []; },
  });
  Object.defineProperty(node, "cells", {
    get() { return node.children.filter((child) => child.tagName === "TD"); },
  });
  return node;
}

function descendants(node) {
  return [node].concat(node.children.flatMap((child) => descendants(child)));
}

function byClass(node, name) {
  return descendants(node).filter((item) => item.className.split(/\s+/).includes(name));
}

global.window = {
  location: { origin: "http://example.test", pathname: "/", search: "" },
  history: { replaceState() {} },
};
global.document = {
  readyState: "loading",
  body: makeNode("body"),
  addEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  createElement(tagName) { return makeNode(tagName); },
  createTextNode(text) { const node = makeNode("#text"); node.textContent = text; return node; },
};

require("./web/app.js")();

const now = 2000000000;
Date.now = () => now * 1000;
const futureReset = now + 3600;
const pastReset = now - 3600;
const provider = {
  key: "claude",
  label: "Claude",
  pill: "agent-claude-code",
  windows: [
    { key: "7d", used: "seven_day_used_pct", reset: "seven_day_resets_at" },
    { key: "5h", used: "five_hour_used_pct", reset: "five_hour_resets_at" },
  ],
};
const base = {
  account_id: "historical-account",
  account_label: "history@example.test",
  account_plan: "default_claude_max_20x",
  account_state: "known",
  presence: "remembered",
  // Deliberately unequal, and both still above the "almost out" threshold: with
  // one figure in both windows every assertion below reads the same whichever
  // column each landed in, so the fixture that looks like it guards placement
  // guards nothing. The two values are what make the column order observable.
  five_hour_used_pct: 96,
  five_hour_resets_at: futureReset,
  seven_day_used_pct: 91,
  seven_day_resets_at: futureReset,
  updated_at: "2026-08-20T07:53:00Z",
  machines: [],
  this_machine: null,
};

function reading(row) {
  const field = label => descendants(row).find(node => node.dataset.label === label || node.dataset.quotaField === label);
  const windows = [field("5 小时余量"), field("7 天余量")];
  return {
    cellCount: row.cells.length,
    rowClass: row.className,
    providerText: field("服务商").textContent,
    providerPillClass: byClass(field("服务商"), "pill")[0]?.className || "",
    planText: field("套餐").textContent,
    accountText: row.cells[0].textContent,
    updateText: field("配额更新").textContent,
    warningTexts: byClass(row, "status-pill")
      .map((node) => node.textContent)
      .filter((text) => text === "余量偏低" || text === "即将用尽"),
    staleWarningCount: descendants(row)
      .filter((node) => node.textContent === "读数过期").length,
    historyMarkerCount: descendants(row).filter((node) => node.textContent === "已登出").length,
    historyNoteCount: descendants(row)
      .filter((node) => node.className === "quota-history-note" && node.textContent === "历史读数，不代表当前状态").length,
    observedTexts: byClass(row, "quota-window-observed").map((node) => node.textContent),
    amounts: windows.map((cell) => byClass(cell, "quota-window-value")[0]?.textContent || null),
    remaining: windows.map((cell) => byClass(cell, "quota-window-remaining")[0]?.textContent || null),
    fills: windows.map((cell) => byClass(cell, "quota-meter-fill")[0]?.style.values["--quota-fill"] || null),
    resets: [field("5 小时重置"), field("7 天重置")].map((cell) => {
      const reset = byClass(cell, "quota-window-reset")[0];
      return reset ? { text: reset.textContent, title: reset.title || byClass(cell, "quota-tooltip-details")[0]?.textContent || "" } : null;
    }),
  };
}

function windowReading(cell) {
  const reset = byClass(cell, "quota-window-reset")[0];
  return {
    warningTexts: byClass(cell, "status-pill")
      .map((node) => node.textContent)
      .filter((text) => text === "余量偏低" || text === "即将用尽"),
    observedTexts: byClass(cell, "quota-window-observed").map((node) => node.textContent),
    amount: byClass(cell, "quota-window-value")[0]?.textContent || null,
    fill: byClass(cell, "quota-meter-fill")[0]?.style.values["--quota-fill"] || null,
    reset: reset ? { text: reset.textContent, title: reset.title || byClass(cell, "quota-tooltip-details")[0]?.textContent || "" } : null,
  };
}

const rememberedFuture = reading(window.AgentMonitor.quotaAccountRow(provider, base));
const rememberedPast = reading(window.AgentMonitor.quotaAccountRow(provider, {
  ...base,
  five_hour_resets_at: pastReset,
  seven_day_resets_at: pastReset,
}));
const rememberedUnknown = reading(window.AgentMonitor.quotaAccountRow(provider, {
  ...base,
  five_hour_resets_at: null,
  seven_day_resets_at: null,
}));
const livePast = reading(window.AgentMonitor.quotaAccountRow(provider, {
  ...base,
  presence: "in_use",
  machines: ["node-b"],
  this_machine: "node-b",
  five_hour_resets_at: pastReset,
  seven_day_resets_at: pastReset,
}));
const planless = reading(window.AgentMonitor.quotaAccountRow(provider, {
  ...base,
  presence: "in_use",
  account_plan: null,
  updated_at: "2099-01-01T00:00:00Z",
}));

let boundaryClockReads = 0;
Date.now = () => {
  boundaryClockReads += 1;
  return boundaryClockReads === 1 ? now * 1000 - 1 : now * 1000 + 1;
};
const rememberedBoundary = windowReading(window.AgentMonitor.quotaResetCell(
  provider,
  provider.windows[0],
  { ...base, seven_day_resets_at: now },
));
Date.now = () => now * 1000;

process.stdout.write(JSON.stringify({
  rememberedFuture,
  rememberedPast,
  rememberedUnknown,
  rememberedBoundary,
  boundaryClockReads,
  livePast,
  planless,
  futureTitle: window.AgentMonitor.resetText(futureReset),
  pastTitle: window.AgentMonitor.resetText(pastReset),
  boundaryTitle: window.AgentMonitor.resetText(now, now * 1000 - 1),
}));
'''
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        future = payload["rememberedFuture"]
        past = payload["rememberedPast"]
        unknown = payload["rememberedUnknown"]
        boundary = payload["rememberedBoundary"]
        live = payload["livePast"]

        self.maxDiff = None
        self.assertEqual(
            {
                "F1 unknown reset": {
                    "warnings": unknown["warningTexts"],
                    "reset_texts": [reset["text"] for reset in unknown["resets"]],
                    "observed_count": len(unknown["observedTexts"]),
                },
                "F2 boundary reset": {
                    "warnings": boundary["warningTexts"],
                    "reset_text": boundary["reset"]["text"],
                    "observed_count": len(boundary["observedTexts"]),
                    "clock_reads": payload["boundaryClockReads"],
                },
            },
            {
                "F1 unknown reset": {
                    "warnings": [],
                    "reset_texts": ["重置时间未知", "重置时间未知"],
                    "observed_count": 0,
                },
                "F2 boundary reset": {
                    "warnings": [],
                    "reset_text": "1 分钟后重置",
                    "observed_count": 0,
                    "clock_reads": 1,
                },
            },
        )

        self.assertEqual(future["cellCount"], 10)
        self.assertEqual(future["providerText"], "Claude")
        self.assertIn("agent-claude-code", future["providerPillClass"])
        self.assertEqual(future["planText"], "Max 20×历史记录")
        self.assertIn("history@example.test", future["accountText"])
        self.assertEqual(payload["planless"]["planText"], "—")

        for remembered in (future, past, unknown):
            self.assertIn("remembered", remembered["rowClass"])
            self.assertIn("stale", remembered["rowClass"])
            self.assertEqual(remembered["historyMarkerCount"], 0)
            self.assertEqual(remembered["historyNoteCount"], 0)
            self.assertEqual(remembered["staleWarningCount"], 0)
            # 5h first, then 7d — the fixture's two windows carry different
            # values, so this pair fails if the columns are ever swapped without
            # the header being swapped with them.
            self.assertEqual(remembered["amounts"], ["上次 4%", "上次 9%"])
            self.assertEqual(remembered["remaining"], [None, None])
            self.assertEqual(remembered["fills"], ["0.04", "0.09"])

        self.assertEqual(future["warningTexts"], [])
        self.assertTrue(all(reset["text"].endswith("后重置") for reset in future["resets"]))
        self.assertEqual(
            [reset["title"] for reset in future["resets"]],
            [payload["futureTitle"], payload["futureTitle"]],
        )

        self.assertEqual(past["warningTexts"], [])
        self.assertEqual([reset["text"] for reset in past["resets"]], ["上次重置时间已过", "上次重置时间已过"])
        self.assertEqual(
            [reset["title"] for reset in past["resets"]],
            [payload["pastTitle"], payload["pastTitle"]],
        )
        self.assertEqual(past["observedTexts"], [])
        self.assertNotIn("观测", past["accountText"])
        self.assertNotIn("历史读数，不代表当前状态", past["updateText"])
        self.assertIn("当前未在已纳入的机器上使用", past["updateText"])
        self.assertNotIn("账号操作", past["updateText"])
        self.assertTrue(all(text.startswith("观测于 ") for text in past["observedTexts"]))

        self.assertEqual(unknown["warningTexts"], [])
        self.assertEqual([reset["text"] for reset in unknown["resets"]], ["重置时间未知"] * 2)
        self.assertEqual([reset["title"] for reset in unknown["resets"]], [""] * 2)
        self.assertEqual(unknown["observedTexts"], [])
        self.assertNotIn("观测", unknown["accountText"])
        self.assertNotIn("历史读数，不代表当前状态", unknown["updateText"])
        self.assertTrue(all(text.startswith("观测于 ") for text in unknown["observedTexts"]))

        self.assertEqual(boundary["warningTexts"], [])
        self.assertEqual(
            boundary["reset"],
            {"text": "1 分钟后重置", "title": payload["boundaryTitle"]},
        )
        self.assertEqual(boundary["observedTexts"], [])
        self.assertEqual(payload["boundaryClockReads"], 1)

        self.assertNotIn("remembered", live["rowClass"])
        self.assertIn("stale", live["rowClass"])
        self.assertEqual(live["providerText"], "Claude")
        self.assertEqual(live["planText"], "Max 20×来源未记录")
        self.assertEqual(live["warningTexts"], [])
        self.assertEqual(live["staleWarningCount"], 0)
        self.assertEqual(live["historyMarkerCount"], 0)
        self.assertEqual(live["historyNoteCount"], 0)
        self.assertEqual(live["observedTexts"], [])

        css = (ROOT / "web" / "styles.css").read_text()
        self.assertIn(".quota-row.remembered", css)
        self.assertIn(".quota-history-note", css)

    def test_overview_renders_all_live_accounts_before_any_remembered_account(self):
        """Only identified accounts participate in live/history account ordering."""
        script = r'''
const fs = require("fs");

function makeNode(tagName = "div") {
  let ownText = "";
  const node = {
    tagName: String(tagName).toUpperCase(),
    className: "",
    dataset: {},
    attributes: {},
    children: [],
    parentNode: null,
    style: { setProperty() {} },
    listeners: {},
    hidden: false,
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    remove() {
      if (this.parentNode) {
        this.parentNode.children = this.parentNode.children.filter((child) => child !== this);
        this.parentNode = null;
      }
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return this.attributes[name] || null; },
    addEventListener(name, callback) { this.listeners[name] = callback; },
    click() { if (this.listeners.click) this.listeners.click(); },
  };
  node.classList = {
    add(...names) {
      const values = new Set(node.className.split(/\s+/).filter(Boolean));
      names.forEach((name) => values.add(name));
      node.className = Array.from(values).join(" ");
    },
    toggle(name) {
      const values = new Set(node.className.split(/\s+/).filter(Boolean));
      const enabled = !values.has(name);
      enabled ? values.add(name) : values.delete(name);
      node.className = Array.from(values).join(" ");
      return enabled;
    },
  };
  Object.defineProperty(node, "textContent", {
    get() { return ownText + node.children.map((child) => child.textContent || "").join(""); },
    set(value) { ownText = String(value); node.children = []; },
  });
  Object.defineProperty(node, "tBodies", {
    get() { return node.children.filter((child) => child.tagName === "TBODY"); },
  });
  Object.defineProperty(node, "cells", {
    get() { return node.children.filter((child) => child.tagName === "TD"); },
  });
  return node;
}

const table = makeNode("table");
global.window = {
  location: { origin: "http://example.test", pathname: "/", search: "" },
  history: { replaceState() {} },
};
global.document = {
  readyState: "loading",
  body: makeNode("body"),
  addEventListener() {},
  querySelector(selector) { return selector === "#quota-accounts" ? table : null; },
  querySelectorAll() { return []; },
  createElement(tagName) { return makeNode(tagName); },
  createTextNode(text) { const node = makeNode("#text"); node.textContent = text; return node; },
};

require("./web/app.js")();

function account(id, state, machines, presence) {
  const row = {
    account_id: id,
    account_label: id ? `${id}@example.test` : null,
    account_plan: null,
    account_state: state,
    five_hour_used_pct: 10,
    five_hour_resets_at: 4102444800,
    seven_day_used_pct: 20,
    seven_day_resets_at: 4102444800,
    updated_at: "2099-01-01T00:00:00Z",
    machines,
    this_machine: null,
  };
  if (presence !== undefined) row.presence = presence;
  return row;
}

function renderedRows() {
  return table.tBodies.flatMap((body) => body.children
    .filter((row) => row.tagName === "TR")
    .map((row) => ({
      bodyClass: body.className,
      bodyHidden: body.hidden,
      bodyText: body.textContent,
      presence: row.dataset.presence || null,
      accountId: row.dataset.accountId || null,
      columnTotal: row.cells.reduce((total, cell) => total + (cell.colSpan || 1), 0),
    })));
}

window.AgentMonitor.renderQuotaAccounts({
  claude: {
    accounts: [
      account(null, "unstamped", ["legacy-a"], "in_use"),
      account(null, "signed_out", ["legacy-b"], "in_use"),
      account("remembered-claude", "known", [], "remembered"),
    ],
    unavailable_reason: null,
  },
  codex: {
    accounts: [account("live-codex", "known", ["node-b"], "in_use")],
    unavailable_reason: null,
  },
});
const mixed = renderedRows();
const historyToggle = table.tBodies
  .flatMap((body) => body.children)
  .flatMap((row) => row.children)
  .flatMap((cell) => cell.children)
  .find((node) => node.tagName === "BUTTON" && node.textContent.includes("历史账号"));
const historyBody = table.tBodies.find((body) => body.className.includes("quota-history"));
const collapsedHistory = {
  text: historyToggle && historyToggle.textContent,
  expanded: historyToggle && historyToggle.getAttribute("aria-expanded"),
  hidden: historyBody && historyBody.hidden,
};
if (historyToggle) historyToggle.click();
const expandedHistory = {
  expanded: historyToggle && historyToggle.getAttribute("aria-expanded"),
  hidden: historyBody && historyBody.hidden,
};
window.AgentMonitor.removeRenderedAccount(
  "claude",
  "remembered-claude",
  "2099-01-01T00:00:00Z",
);
const afterLastHistoryRemoval = {
  summaryBodies: table.tBodies.filter((body) => body.className === "quota-past-summary").length,
  historyBodies: table.tBodies.filter((body) => body.className === "quota-history").length,
  rememberedRows: renderedRows().filter((row) => row.presence === "remembered").length,
};

window.AgentMonitor.renderQuotaAccounts({
  claude: {
    accounts: [
      account("remembered-first", "known", [], "remembered"),
      account("remembered-second", "known", [], "remembered"),
    ],
    unavailable_reason: "missing Claude",
  },
  codex: { accounts: [], unavailable_reason: "missing Codex" },
});
const partialToggle = table.tBodies
  .flatMap((body) => body.children)
  .flatMap((row) => row.children)
  .flatMap((cell) => cell.children)
  .find((node) => node.tagName === "BUTTON" && node.textContent.includes("历史账号"));
if (partialToggle) partialToggle.click();
window.AgentMonitor.removeRenderedAccount(
  "claude",
  "remembered-first",
  "2099-01-01T00:00:00Z",
);
const remainingToggle = table.tBodies
  .flatMap((body) => body.children)
  .flatMap((row) => row.children)
  .flatMap((cell) => cell.children)
  .find((node) => node.tagName === "BUTTON" && node.textContent.includes("历史账号"));
const remainingHistory = table.tBodies.find((body) => body.className === "quota-history");
const afterPartialHistoryRemoval = {
  text: remainingToggle && remainingToggle.textContent,
  expanded: remainingToggle && remainingToggle.getAttribute("aria-expanded"),
  hidden: remainingHistory && remainingHistory.hidden,
  rememberedRows: renderedRows().filter((row) => row.presence === "remembered").length,
};

window.AgentMonitor.renderQuotaAccounts({
  claude: {
    accounts: [account("old-server-claude", "known", ["node-b"])],
    unavailable_reason: null,
  },
  codex: {
    accounts: [account(null, "signed_out", ["node-c"])],
    unavailable_reason: null,
  },
});
const missingPresence = renderedRows();

window.AgentMonitor.renderQuotaAccounts({
  claude: { accounts: [], unavailable_reason: "missing Claude" },
  codex: { accounts: [], unavailable_reason: "missing Codex" },
});
const unavailable = renderedRows();

window.AgentMonitor.renderQuotaAccounts({
  claude: {
    accounts: [account("remembered-only", "known", [], "remembered")],
    unavailable_reason: "missing Claude",
  },
  codex: { accounts: [], unavailable_reason: "missing Codex" },
});
const onlyRemembered = renderedRows();
window.AgentMonitor.removeRenderedAccount(
  "claude",
  "remembered-only",
  "2099-01-01T00:00:00Z",
);
const afterOnlyRememberedRemoval = renderedRows();

process.stdout.write(JSON.stringify({
  mixed,
  collapsedHistory,
  expandedHistory,
  afterLastHistoryRemoval,
  afterPartialHistoryRemoval,
  missingPresence,
  unavailable,
  onlyRemembered,
  afterOnlyRememberedRemoval,
}));
'''
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)

        mixed = payload["mixed"]
        ordered_presence = [row["presence"] for row in mixed if row["presence"]]
        with self.subTest("collapsed unattributed live group"):
            self.assertEqual(
                ordered_presence,
                ["in_use", "remembered"],
            )
            collapsed = [row for row in mixed if "quota-unknown" in row["bodyClass"]]
            self.assertEqual(len(collapsed), 0)
            self.assertEqual(
                [row["presence"] for row in collapsed],
                [],
            )
            self.assertEqual(payload["collapsedHistory"], {
                "text": "历史账号（1）",
                "expanded": "false",
                "hidden": True,
            })
            self.assertEqual(payload["expandedHistory"], {
                "expanded": "true",
                "hidden": False,
            })
            self.assertEqual(payload["afterLastHistoryRemoval"], {
                "summaryBodies": 0,
                "historyBodies": 0,
                "rememberedRows": 0,
            })
            self.assertEqual(payload["afterPartialHistoryRemoval"], {
                "text": "历史账号（1）",
                "expanded": "true",
                "hidden": False,
                "rememberedRows": 1,
            })
        with self.subTest("old server payload without presence"):
            self.assertEqual(
                [row["presence"] for row in payload["missingPresence"] if row["presence"]],
                ["in_use"],
            )
        history_rows = [
            row for row in payload["onlyRemembered"]
            if row["presence"] == "remembered"
        ]
        self.assertEqual(len(history_rows), 1)
        self.assertTrue(history_rows[0]["bodyHidden"])
        self.assertTrue(any(
            "历史账号（1）" in row["bodyText"]
            for row in payload["onlyRemembered"]
        ))
        self.assertEqual(
            [
                row["bodyText"]
                for row in payload["afterOnlyRememberedRemoval"]
            ],
            [
                "Claude不可用missing Claude",
                "Codex不可用missing Codex",
            ],
        )
        for state in (
            payload["mixed"],
            payload["missingPresence"],
            payload["unavailable"],
            payload["onlyRemembered"],
        ):
            with self.subTest("every rendered row spans the comparison columns"):
                self.assertTrue(state)
                self.assertEqual({row["columnTotal"] for row in state}, {10})

    def test_only_remembered_rows_offer_confirmed_removal(self):
        script = r'''
const fs = require("fs");

function makeNode(tagName = "div") {
  let ownText = "";
  const node = {
    tagName: String(tagName).toUpperCase(),
    className: "",
    dataset: {},
    children: [],
    parentNode: null,
    style: { setProperty() {} },
    listeners: {},
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    remove() {
      if (this.parentNode) {
        this.parentNode.children = this.parentNode.children.filter((child) => child !== this);
        this.parentNode = null;
      }
    },
    setAttribute(name, value) { this[name] = String(value); },
    addEventListener(name, callback) { this.listeners[name] = callback; },
  };
  node.classList = { add(...names) { node.className += ` ${names.join(" ")}`; } };
  Object.defineProperty(node, "textContent", {
    get() { return ownText + node.children.map((child) => child.textContent || "").join(""); },
    set(value) { ownText = String(value); node.children = []; },
  });
  Object.defineProperty(node, "tBodies", {
    get() { return node.children.filter((child) => child.tagName === "TBODY"); },
  });
  return node;
}

function findButtons(node) {
  return (node.className === "quota-account-remove" ? [node] : []).concat(
    node.children.flatMap((child) => findButtons(child))
  );
}

const confirmMessages = [];
const confirmResults = [false, true, true, true];
const fetchCalls = [];
const quotaTable = makeNode("table");
let finishRemoval;
global.window = {
  location: { origin: "http://example.test", pathname: "/", search: "" },
  history: { replaceState() {} },
  confirm(message) { confirmMessages.push(message); return confirmResults.shift(); },
  alert() {},
};
global.fetch = (url, options) => {
  fetchCalls.push({ url: String(url), options });
  return new Promise((resolve) => {
    finishRemoval = () => resolve({
      ok: true,
      status: 200,
      async json() {
        return { account_label: "old@example.test", observed_at: "2026-08-20T07:53:00Z" };
      },
    });
  });
};
global.document = {
  readyState: "loading",
  body: makeNode("body"),
  addEventListener() {},
  querySelector(selector) { return selector === "#quota-accounts" ? quotaTable : null; },
  querySelectorAll() { return []; },
  createElement(tagName) { return makeNode(tagName); },
  createTextNode(text) { const node = makeNode("#text"); node.textContent = text; return node; },
};

require("./web/app.js")();

const account = {
  account_id: "old-account",
  account_label: "old@example.test",
  account_plan: "pro",
  account_state: "known",
  presence: "remembered",
  five_hour_used_pct: 12,
  five_hour_resets_at: 4102444800,
  seven_day_used_pct: 24,
  seven_day_resets_at: 4102444800,
  updated_at: "2026-08-20T07:53:00Z",
  machines: [],
  this_machine: null,
};
const provider = { key: "claude", label: "Claude", pill: "agent-claude-code", windows: [
  { key: "7d", used: "seven_day_used_pct", reset: "seven_day_resets_at" },
  { key: "5h", used: "five_hour_used_pct", reset: "five_hour_resets_at" },
] };

(async () => {
  const body = makeNode("tbody");
  quotaTable.appendChild(body);
  const remembered = window.AgentMonitor.quotaAccountRow(provider, account);
  body.appendChild(remembered);
  const buttons = findButtons(remembered);
  const live = window.AgentMonitor.quotaAccountRow(provider, { ...account, presence: "in_use" });

  await buttons[0].listeners.click();
  const afterCancel = { connected: remembered.parentNode === body, fetchCount: fetchCalls.length };
  const removal = buttons[0].listeners.click();
  await Promise.resolve();
  body.remove();
  const replacementBody = makeNode("tbody");
  const replacement = window.AgentMonitor.quotaAccountRow(provider, account);
  replacementBody.appendChild(replacement);
  quotaTable.appendChild(replacementBody);
  finishRemoval();
  await removal;

  const nextBody = makeNode("tbody");
  const nextRemembered = window.AgentMonitor.quotaAccountRow(provider, account);
  nextBody.appendChild(nextRemembered);
  quotaTable.appendChild(nextBody);
  const nextButtons = findButtons(nextRemembered);
  const liveRemoval = nextButtons[0].listeners.click();
  await Promise.resolve();
  nextBody.remove();
  const liveReplacementBody = makeNode("tbody");
  const liveReplacement = window.AgentMonitor.quotaAccountRow(
    provider,
    { ...account, presence: "in_use" },
  );
  liveReplacementBody.appendChild(liveReplacement);
  quotaTable.appendChild(liveReplacementBody);
  finishRemoval();
  await liveRemoval;

  const versionBody = makeNode("tbody");
  const versionRemembered = window.AgentMonitor.quotaAccountRow(provider, account);
  versionBody.appendChild(versionRemembered);
  quotaTable.appendChild(versionBody);
  const versionButtons = findButtons(versionRemembered);
  const versionRemoval = versionButtons[0].listeners.click();
  await Promise.resolve();
  versionBody.remove();
  const newerBody = makeNode("tbody");
  const newerRemembered = window.AgentMonitor.quotaAccountRow(
    provider,
    { ...account, updated_at: "2026-08-20T09:53:00Z" },
  );
  newerBody.appendChild(newerRemembered);
  quotaTable.appendChild(newerBody);
  finishRemoval();
  await versionRemoval;

  process.stdout.write(JSON.stringify({
    buttonCount: buttons.length,
    liveButtonCount: findButtons(live).length,
    ariaLabel: buttons[0]["aria-label"],
    confirmMessages,
    formattedObservation: window.AgentMonitor.formatDate(account.updated_at),
    afterCancel,
    afterConfirm: {
      originalConnected: body.parentNode === quotaTable && remembered.parentNode === body,
      replacementConnected: replacementBody.parentNode === quotaTable && replacement.parentNode === replacementBody,
      fetchCount: fetchCalls.length,
    },
    afterLiveRerender: {
      replacementConnected: liveReplacementBody.parentNode === quotaTable && liveReplacement.parentNode === liveReplacementBody,
      buttonCount: findButtons(liveReplacement).length,
      fetchCount: fetchCalls.length,
    },
    afterNewerRerender: {
      replacementConnected: newerBody.parentNode === quotaTable && newerRemembered.parentNode === newerBody,
      fetchCount: fetchCalls.length,
    },
    request: fetchCalls[0],
  }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)

        self.assertEqual(payload["buttonCount"], 1)
        self.assertEqual(payload["liveButtonCount"], 0)
        self.assertIn("old@example.test", payload["ariaLabel"])
        self.assertEqual(payload["afterCancel"], {"connected": True, "fetchCount": 0})
        self.assertEqual(
            payload["afterConfirm"],
            {
                "originalConnected": False,
                "replacementConnected": False,
                "fetchCount": 3,
            },
        )
        self.assertEqual(
            payload["afterLiveRerender"],
            {
                "replacementConnected": True,
                "buttonCount": 0,
                "fetchCount": 3,
            },
        )
        self.assertEqual(
            payload["afterNewerRerender"],
            {"replacementConnected": True, "fetchCount": 3},
        )
        for message in payload["confirmMessages"]:
            self.assertIn("old@example.test", message)
            self.assertIn(payload["formattedObservation"], message)
            self.assertIn("7 天已用 24%", message)
            self.assertIn("不可恢复", message)
        self.assertEqual(
            payload["request"]["url"],
            "http://example.test/api/account-memory/remove",
        )
        self.assertEqual(payload["request"]["options"]["method"], "POST")
        self.assertEqual(
            payload["request"]["options"]["headers"]["Content-Type"],
            "application/json",
        )
        self.assertEqual(
            json.loads(payload["request"]["options"]["body"]),
            {
                "provider": "claude",
                "account_id": "old-account",
                "account_label": "old@example.test",
                "observed_at": "2026-08-20T07:53:00Z",
            },
        )

    def test_overview_quota_reset_times_are_durations_with_no_zero_case(self):
        """A clock time makes the reader subtract, and is ambiguous the moment
        the reset is not today. Durations answer the question directly — but
        must never round the nearly-there case down to a bare "0h"."""
        js = app_source()

        # The invariant, not the expression that currently carries it: a floor of
        # one minute, and no clock-time formatting left to be ambiguous across a
        # day boundary. Pinning the whole template would fail a rewrite that is
        # still correct.
        self.assertIn("Math.max(1,", js)
        self.assertNotIn("sameServerDay", js)
        self.assertNotIn("fmtClock", js)

    def test_overview_collapsed_unknown_group_still_raises_high_usage(self):
        """Collapsing rows that have no account must not silence them: a machine
        at 96% used is still at 96% used, and 'the fleet is behind on updates' is
        exactly when it has no account stamp."""
        js = app_source()

        self.assertIn("quotaWorstUsage", js)
        self.assertIn("${worst.machine} 观测：${worst.spec.key} 已用 ${worst.used}%", js)
        # Each state names its own machines: one needs agent-monitor updated, the other
        # needs someone to sign in, and one lumped sentence serves neither.
        self.assertIn("请更新 ${machines} 上的 agent-monitor", js)
        self.assertIn('account.account_state === "signed_out" ? "未登录" : "账号未识别"', js)

    @staticmethod
    def quota_provider_config(js, key):
        """The QUOTA_PROVIDERS entry for one provider, as source text."""
        start = js.index('key: "%s"' % key)
        return js[start : js.index("]", start)]

    def test_overview_keeps_the_latest_successful_response(self):
        js = app_source()

        self.assertIn("overviewGeneration", js)
        self.assertIn("renderedOverviewGeneration", js)
        self.assertIn("generation < renderedOverviewGeneration", js)
        self.assertIn("overview-load-error", js)

    def test_new_javascript_removes_the_visible_legacy_codex_card(self):
        js = app_source()

        self.assertIn('qs("#codex-five-hour")', js)
        self.assertIn('closest(".kpi-card")', js)

    def test_console_primary_content_precedes_low_frequency_operations(self):
        from html.parser import HTMLParser
        class Controls(HTMLParser):
            def __init__(self):
                super().__init__()
                self.advanced = False
                self.primary = []
                self.collapsed = []
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "details" and attrs.get("id") in {"codex-account-actions", "llm-filter-disclosure"}:
                    self.collapsed.append("open" not in attrs)
                    self.advanced = attrs.get("id") == "llm-filter-disclosure"
                if "data-filter" in attrs and not self.advanced:
                    self.primary.append(attrs["data-filter"])
            def handle_endtag(self, tag):
                if tag == "details":
                    self.advanced = False
        overview = (ROOT / "web/index.html").read_text()
        self.assertIn('id="top-projects-chart"', overview)
        self.assertIn('id="model-mix-chart"', overview)
        self.assertNotIn('id="codex-account-actions"', overview)
        self.assertIn('href="/accounts"', overview)
        parser = Controls()
        parser.feed(overview)
        self.assertEqual(parser.collapsed, [])
        self.assertEqual(parser.primary, [])

    def test_overview_side_panel_links_use_card_windows(self):
        html = (ROOT / "web" / "index.html").read_text()
        self.assertIn('id="top-projects-link"', html)
        self.assertIn('id="model-mix-link"', html)
        self.assertNotIn('data-preserve-range href="/explore?x=project', html)
        self.assertNotIn('data-preserve-range href="/explore?x=model', html)
        self.assertIn('<a class="brand" data-preserve-range href="/">', html)

    def test_sessions_retention_note_describes_mixed_source_retention(self):
        html = (ROOT / "web" / "sessions.html").read_text()

        self.assertIn("已采集的会话统计不随本地日志清理而丢失", html)
        self.assertIn("采集前就删掉的历史找不回来", html)

    def test_sessions_table_has_an_immediate_loading_state(self):
        html = " ".join((ROOT / "web" / "sessions.html").read_text().split())

        self.assertIn('<tbody id="sessions-body" aria-busy="true">', html)
        self.assertIn('data-session-state="loading"', html)
        self.assertIn("加载中…", html)
        self.assertIn('<button id="page-prev" type="button" disabled>', html)
        self.assertIn('<button id="page-next" type="button" disabled>', html)

    def test_sessions_loader_distinguishes_loading_empty_error_and_retry(self):
        js = app_source()

        self.assertIn('renderSessionState("loading")', js)
        self.assertIn('renderSessionState("empty"', js)
        self.assertIn('renderSessionState("error"', js)
        self.assertIn("isValidSessionsPayload(data)", js)
        self.assertIn("generation !== sessionsGeneration", js)
        self.assertIn('sessionsView.status !== "ready"', js)
        self.assertIn("setSessionFiltersDisabled(true)", js)
        self.assertIn('retry.textContent = "重试"', js)
        self.assertIn('retry.addEventListener("click", load)', js)
        self.assertIn('tbody.setAttribute("aria-busy", state === "loading" ? "true" : "false")', js)

    def test_sessions_endpoint_keeps_live_raw_entries_as_its_source(self):
        from types import SimpleNamespace
        from unittest import mock
        from agent_monitor.contracts.usage import UsageEntry
        from agent_monitor.views.sessions import SessionsView
        now = datetime.now(timezone.utc)
        entry = UsageEntry(now, "raw-session", "message", "request", "fixture-model",
                           12, 3, 0, 0, 0.01, "fixture-project", "codex")
        source = SimpleNamespace(load_all_entries=mock.Mock(return_value=[entry]))
        machines = SimpleNamespace(load_machine_config=lambda: SimpleNamespace(
            self_machine=SimpleNamespace(name="fixture-machine")))
        view = SessionsView(mock.Mock(), source, machines=machines,
                            mode=SimpleNamespace(enabled=lambda: False), clock=lambda: now)
        with mock.patch("agent_monitor.accounting.rollup.query_pivot", side_effect=AssertionError("rollup is not the raw session source")):
            rows = view.list({"range": ["all"]})
        source.load_all_entries.assert_called_once_with()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], "raw-session")
        self.assertEqual(rows[0]["tokens"], 15)

    def test_g2_explore_has_four_single_select_filter_controls(self):
        html = (ROOT / "web" / "explore.html").read_text()

        for name, label, all_label in [
            ("agent", "Agent 类型", "全部 Agent"),
            ("project", "会话目录", "全部会话目录"),
            ("model", "模型", "全部模型"),
            ("machine", "机器", "全部机器"),
        ]:
            with self.subTest(name=name):
                self.assertIn(f'<label for="{name}-filter">{label}</label>', html)
                self.assertIn(f'id="{name}-filter"', html)
                self.assertIn(f'data-filter-control="{name}"', html)
                self.assertIn(f'aria-label="{label}"', html)
                self.assertIn(f'<option value="">{all_label}</option>', html)
        self.assertNotIn("multiple", html)
        self.assertNotIn("size=\"2\"", html)
        self.assertNotIn("size=\"4\"", html)
        self.assertNotIn("clear-filters", html)
        self.assertNotIn("filter-summary", html)
        self.assertNotIn('data-filter-control="machine"', (ROOT / "web" / "index.html").read_text())

    def test_g4_status_surface_and_refresh_terminal_polling_are_present(self):
        overview = (ROOT / "web" / "index.html").read_text()
        explore = (ROOT / "web" / "explore.html").read_text()
        app = app_source()

        sessions = (ROOT / "web" / "sessions.html").read_text()
        for html in (overview, explore, sessions):
            self.assertNotIn('id="sync-panel"', html)
            self.assertNotIn('id="sync-summary"', html)
            self.assertNotIn('id="sync-machines"', html)
            self.assertIn('href="/collection"', html)
        for html in (explore, sessions):
            self.assertIn('data-collection-link', html)
        collection = (ROOT / "web" / "collection.html").read_text()
        for element in ("sync-panel", "sync-coverage", "sync-summary", "sync-machines"):
            self.assertIn(f'id="{element}"', collection)
        for token in (
            "coverageElement.textContent = `机器快照可读：${coverage.admitted}/${coverage.declared} 台`",
            'statusChip("bad", "未纳入")',
            'statusChip("warn", "刷新失败")',
            'statusChip("warn", "数据过期")',
            'statusChip("warn", "未检查")',
            'statusChip("ok", "快照可读")',
            "用的是上次的数据",
            "waitForSyncTerminal",
        ):
            self.assertIn(token, app)

    def test_network_and_sessions_explain_their_scope(self):
        html = (ROOT / "web" / "network.html").read_text()
        self.assertIn("检测服务端系统网络；不代表 Agent 的连接或账号可用性", html)
        self.assertIn('id="network-conclusion"', html)
        self.assertNotIn('id="process-network', html)
        for kind in ("timezone", "local", "public", "risk"):
            self.assertIn(f'id="network-{kind}-reading"', html)
            self.assertIn(f'id="network-{kind}"', html)
        self.assertIn('<article class="network-card network-card-conclusion">', html)
        sessions = (ROOT / "web" / "sessions.html").read_text()
        self.assertIn("汇集已纳入机器的会话", sessions)
        self.assertIn('id="filter-machine"', sessions)

    def test_explore_explains_codex_cost_estimates(self):
        html = (ROOT / "web" / "explore.html").read_text()

        self.assertIn("Codex 按已识别模型估算", html)
        self.assertIn("费用仅含可计价记录，非账单", html)
        self.assertIn("GLM-5.1/5.2 按随程序提供的 GLM-5 定价推算", html)

    def test_usage_event_labels_do_not_call_codex_events_messages(self):
        sessions = (ROOT / "web" / "sessions.html").read_text()
        explore = (ROOT / "web" / "explore.html").read_text()
        app = app_source()

        self.assertIn("用量事件数", sessions)
        self.assertIn('<option value="messages">用量事件数</option>', explore)
        self.assertIn('const numberFields = ["tokens", "usage_events"]', app)
        self.assertIn("integer(entries.length)", app)
        self.assertNotIn("integer(row.messages)", app)

    def test_pivot_has_no_legacy_table(self):
        # Behavioral period/filter/label/empty-state checks run through the
        # public route entry in web_routes.cjs, invoked below.
        self.assertNotIn("pivot-table", (ROOT / "web" / "explore.html").read_text())


class ClientNavigationPrerequisitesTests(unittest.TestCase):
    """Every page must carry the code every other page needs.

    Client navigation swaps `<main>` without reloading the document, so a
    `<script>` arriving inside the swapped markup never executes: whatever a
    later tab needs has to be present from the first load. Nothing else enforces
    this, and the failure is quiet — `clientRouteFor` matches on pathname alone,
    so a page missing a script still claims the navigation, tears down the
    current page, pushes the URL, swaps the markup, and only then throws. The
    fallback to a real navigation has already been passed by that point, so the
    reader is left on a rendered page with no data and a URL that says it
    arrived.
    """

    PAGES = ("index.html", "explore.html", "sessions.html", "network.html")
    REQUIRED = ("/web/charts.js", "/web/quota.js", "/web/network.js", "/web/sessions.js", "/web/collection.js", "/web/overview.js", "/web/app.js", "/web/pivot.js", "/web/vendor/chart.umd.min.js")

    def test_every_page_loads_every_route_handler_it_might_have_to_run(self):
        for name in self.PAGES:
            html = (ROOT / "web" / name).read_text(encoding="utf-8")
            for script in self.REQUIRED:
                with self.subTest(page=name, script=script):
                    self.assertIn(f'<script src="{script}"></script>', html)

    def test_route_handlers_execute_through_the_application(self):
        """Run served routes through normal module imports and navigation."""
        result = subprocess.run(
            ["node", "tests/web_routes.cjs"], cwd=ROOT,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SignedOutMachinesReadAsStateNotFailureTests(unittest.TestCase):
    """The reader is told why a machine is absent, without being told to fix it.

    Two things have to be true at once, and each is the other's failure mode.
    Saying nothing leaves "node-c is not in the Claude row" and "node-c's
    Claude number failed to arrive" looking identical. Saying it in the table,
    beside accounts that have quota, puts a machine with nothing to report in
    the same visual class as one that does — and the columns it would leave
    empty are the reason the table exists.
    """

    def test_collection_summary_distinguishes_pause_skip_busy_and_other_errors(self):
        failures = [
            {"machine": "first", "reason": "本机已暂停该服务的自动请求；原始诊断未记录"},
            {"machine": "second", "reason": "本轮前序机器查询异常；本机尚未尝试。触发原因：first / 本机已暂停该服务的自动请求"},
            {"machine": "third", "reason": "同一服务已有操作，本次未发出请求。"},
            {"machine": "fourth", "reason": "远端响应异常"},
        ]
        result = self.render_with([], [], refresh_errors=failures)
        self.assertIn("1 台暂停，1 台本轮未尝试，1 台通道占用未查询，1 台查询异常", result["tableText"])
        for failure in failures:
            self.assertIn(failure["reason"], result["tableText"])
        recovered = self.render_with([], [], refresh_errors=failures, recover=True)
        self.assertNotIn("采集详情", recovered["tableText"])

    def test_account_notice_does_not_recommend_retry_for_a_pause_or_skip(self):
        account = {"account_id": "a", "account_label": "a@example.test", "account_state": "known",
                   "presence": "in_use", "machines": ["node-b"], "reading_from": "node-b",
                   "updated_at": "2026-01-01T00:00:00Z", "seven_day_used_pct": 20}
        for reason, expected in (
            ("本机已暂停该服务的自动请求；暂停标识：fixture", "查询已暂停"),
            ("本轮前序机器查询异常；本机尚未尝试，请先核对原始失败。", "上次查询未执行"),
            ("本轮前序机器查询异常；本机尚未尝试。触发原因：first / 本机已暂停该服务的自动请求", "上次查询未执行"),
            ("同一服务已有操作，本次未发出请求。", "查询通道占用"),
        ):
            with self.subTest(reason=reason):
                result = self.render_with([], [], [{"machine": "node-b", "reason": reason}], [account])
                row = result["rows"][0]
                self.assertIn(expected, row)
                self.assertIn("采集与诊断", row)
                self.assertNotIn("可点击刷新重试", row)
                self.assertIn(reason, result["details"][0]["text"])

    def test_legacy_skips_are_not_inferred_to_be_pauses(self):
        result = self.render_with([], [], refresh_errors=[
            {"machine": "m", "reason": "本轮前序机器查询异常；本机尚未尝试，请先核对原始失败。"},
            {"machine": "n", "reason": "unknown: 本机已暂停该服务的自动请求"},
        ])
        self.assertIn("1 台本轮未尝试，1 台查询异常", result["tableText"])

    def render_with(self, claude_signed_out, codex_signed_out, refresh_errors=(), claude_accounts=(), recover=False, diagnostic=True):
        script = r'''
const fs = require("fs");

function makeNode(tagName = "div") {
  let ownText = "";
  const node = {
    tagName: String(tagName).toUpperCase(),
    className: "", dataset: {}, attributes: {}, children: [], hidden: false,
    style: { setProperty() {} },
    appendChild(child) { node.children.push(child); child.parent = node; return child; },
    append(...children) { children.forEach(child => node.appendChild(child)); },
    removeChild(child) { node.children = node.children.filter((c) => c !== child); },
    remove() { if (node.parent) node.parent.removeChild(node); },
    setAttribute(name, value) { node.attributes[name] = String(value); },
    getAttribute(name) { return node.attributes[name] ?? null; },
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  node.classList = { add() {}, toggle() { return false; } };
  Object.defineProperty(node, "textContent", {
    get() { return ownText + node.children.map((c) => c.textContent || "").join(""); },
    set(value) { ownText = String(value); node.children = []; },
  });
  Object.defineProperty(node, "tBodies", {
    get() { return node.children.filter((c) => c.tagName === "TBODY"); },
  });
  return node;
}

const table = makeNode("table");
const note = makeNode("p");
note.hidden = true;
global.window = {
  location: { origin: "http://example.test", pathname: "/", search: "" },
  history: { replaceState() {} },
};
global.document = {
  readyState: "loading",
  body: makeNode("body"),
  documentElement: makeNode("html"),
  addEventListener() {},
  querySelector(selector) {
    if (selector === "#quota-accounts") return table;
    if (selector === "#quota-signed-out") return note;
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tagName) { return makeNode(tagName); },
  createTextNode(text) { const n = makeNode("#text"); n.textContent = text; return n; },
};

require("./web/app.js")();

const payload = __PAYLOAD__;
window.AgentMonitor.renderQuotaAccounts(payload);
if (__RECOVER__) {
  payload.claude.refresh_errors = [];
  window.AgentMonitor.renderQuotaAccounts(payload);
}
window.AgentMonitor.renderQuotaSignedOut(payload, __DIAGNOSTIC__);
function all(node) { return [node, ...node.children.flatMap(all)]; }

console.log(JSON.stringify({
  noteHidden: note.hidden,
  noteTone: note.dataset.tone || null,
  noteText: note.textContent,
  tableText: table.textContent,
  rows: all(table).filter(n => n.dataset.accountId).map(n => n.textContent),
  details: all(table).filter(n => n.tagName === "DETAILS" && n.className.split(" ").includes("quota-failure-details")).map(n => ({text: n.textContent, open: !!n.open})),
}));
'''
        payload = {
            "claude": {
                "accounts": list(claude_accounts),
                "refresh_errors": list(refresh_errors),
                "signed_out_machines": list(claude_signed_out),
                "unavailable_reason": None,
            },
            "codex": {
                "accounts": [],
                "refresh_errors": [],
                "signed_out_machines": list(codex_signed_out),
                "unavailable_reason": None,
            },
        }
        script = script.replace("__PAYLOAD__", json.dumps(payload))
        script = script.replace("__RECOVER__", json.dumps(recover))
        script = script.replace("__DIAGNOSTIC__", json.dumps(diagnostic))
        result = subprocess.run(
            ["node", "-e", script], cwd=ROOT, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_absent_machine_inventory_is_only_shown_in_diagnostics(self):
        rendered = self.render_with(["node-e"], ["node-c"], diagnostic=False)
        self.assertTrue(rendered["noteHidden"])
        self.assertEqual(rendered["noteText"], "")

    def test_the_machines_are_named_outside_the_table_and_not_as_a_failure(self):
        rendered = self.render_with(["node-e"], ["node-e", "node-c"])

        self.assertFalse(rendered["noteHidden"])
        self.assertEqual(rendered["noteTone"], "neutral")
        self.assertIn("node-e", rendered["noteText"])
        self.assertIn("node-c", rendered["noteText"])
        self.assertIn("未提供账号配额", rendered["noteText"])
        # Nothing that reads as something to go and fix.
        for alarm in ("失败", "错误", "更新", "无法确认", "告警", "请", "需"):
            self.assertNotIn(alarm, rendered["noteText"])
        # And no row of its own: the table is for accounts that have quota.
        self.assertNotIn("node-e", rendered["tableText"])

    def test_a_lapsed_sign_in_is_not_described_as_uncounted(self):
        """The machine is named in both places, and only one sentence fits it.

        A lapsed sign-in keeps its row — that frozen reading with its own age is
        the only remaining cue the machine stopped reporting. So the note sits
        directly under a table that *is* counting the machine it names, and
        "not counted above" contradicts the row a few pixels above it.
        """
        rendered = self.render_with(
            ["node-d"],
            [],
            claude_accounts=[
                {
                    "account_id": "acct-lapsed",
                    "account_label": "me@example.test",
                    "account_state": "known",
                    "presence": "in_use",
                    "five_hour_used_pct": 8,
                    "seven_day_used_pct": 41,
                    "five_hour_resets_at": None,
                    "seven_day_resets_at": None,
                    "updated_at": "2026-09-10T00:00:00Z",
                    "machines": ["node-d"],
                    # This row's figure is node-d's own, which is what makes
                    # "stops advancing" the true sentence for it.
                    "reading_from": "node-d",
                    "this_machine": None,
                }
            ],
        )

        self.assertIn("node-d", rendered["noteText"])
        self.assertIn("来源机器未登录", rendered["noteText"])
        self.assertNotIn("失效", rendered["noteText"])
        self.assertEqual(rendered["noteTone"], "warning")
        self.assertNotIn("未提供账号配额", rendered["noteText"])
        # Its row is still there — that is what makes the other wording false.
        self.assertIn("node-d", rendered["tableText"])

    def test_a_lapsed_machine_sharing_an_account_is_not_called_frozen(self):
        """One account across several machines is the documented normal shape.

        The row shows the freshest machine's reading, so a lapsed machine that
        merely appears in that row's machine list has not frozen anything — the
        figure beside the sentence came from its still-working sibling and is
        minutes old. Classifying on list membership said otherwise; the
        discriminator is which machine the shown reading came from.
        """
        rendered = self.render_with(
            ["node-d"],
            [],
            claude_accounts=[
                {
                    "account_id": "acct-shared",
                    "account_label": "me@example.test",
                    "account_state": "known",
                    "presence": "in_use",
                    "five_hour_used_pct": 8,
                    "seven_day_used_pct": 41,
                    "five_hour_resets_at": None,
                    "seven_day_resets_at": None,
                    "updated_at": "2026-09-15T12:00:00Z",
                    "machines": ["node-b", "node-d"],
                    # node-b's reading is the one on screen, and node-b is fine.
                    "reading_from": "node-b",
                    "this_machine": None,
                }
            ],
        )

        self.assertIn("node-d", rendered["noteText"])
        self.assertNotIn("失效", rendered["noteText"])
        self.assertEqual(rendered["noteTone"], "neutral")
        self.assertNotIn("停在最后一次读数", rendered["noteText"])
        self.assertIn("未提供账号配额", rendered["noteText"])

    def test_the_note_disappears_when_every_machine_is_signed_in(self):
        """Empty must render as absent, not as an empty sentence."""
        rendered = self.render_with([], [])

        self.assertTrue(rendered["noteHidden"])
        self.assertEqual(rendered["noteText"], "")

    def test_a_real_refresh_failure_still_reaches_the_table(self):
        """Suppressing the signed-out case must not suppress actual failures."""
        rendered = self.render_with(
            ["node-e"], [], refresh_errors=[{"machine": "node-c", "reason": "timed out."}]
        )

        self.assertIn("node-c", rendered["tableText"])
        self.assertIn("timed out", rendered["tableText"])
        self.assertIn("node-e", rendered["noteText"])

    def test_quota_failure_is_scoped_to_the_displayed_account_reading(self):
        fresh = datetime.now(timezone.utc).isoformat()
        account = {"account_id": "a", "account_label": "a@example.test", "account_state": "known",
                   "presence": "in_use", "machines": ["node-b", "node-d"],
                   "reading_from": "node-d", "updated_at": fresh, "five_hour_used_pct": 0, "seven_day_used_pct": 20}
        failure = [{"machine": "node-b", "reason": "timed out"}]
        cases = [
            ({}, [], None),
            ({"reading_from": "node-b"}, [], "更新延迟"),
            ({"reading_from": None}, [], "更新延迟"),
            ({"updated_at": "invalid"}, [], "更新延迟"),
            ({"updated_at": (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()}, [], "更新延迟"),
            ({"five_hour_used_pct": None, "seven_day_used_pct": None}, [], "暂不可用"),
            ({}, ["node-d"], "更新延迟"),
            ({"machines": ["other"], "reading_from": "other"}, [], None),
            ({"presence": "remembered"}, [], None),
        ]
        for changes, signed_out, expected in cases:
            with self.subTest(changes=changes, signed_out=signed_out):
                rendered = self.render_with(signed_out, [], failure, [{**account, **changes}])
                row = rendered["rows"][0]
                if expected:
                    self.assertIn(expected, row)
                    self.assertIn("可点击刷新重试", row)
                else:
                    self.assertNotIn("更新延迟", row)
                    self.assertNotIn("暂不可用", row)
                self.assertEqual(len(rendered["details"]), 1)
                self.assertFalse(rendered["details"][0]["open"])
                self.assertIn("node-b：上次配额采集记录；当前暂停状态需另行核对。", rendered["details"][0]["text"])
                self.assertIn("timed out", rendered["details"][0]["text"])
                self.assertNotIn("此前读数", rendered["tableText"])

        recovered = self.render_with([], [], failure, [{**account, "reading_from": "node-b"}], recover=True)
        self.assertEqual(recovered["details"], [])
        self.assertEqual(len(recovered["rows"]), 1)
        self.assertNotIn("更新延迟", recovered["tableText"])
        self.assertNotIn("timed out", recovered["tableText"])


if __name__ == "__main__":
    unittest.main()
