"""Exercise the production renderer with synthetic quota records, without provider I/O."""
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class QuotaExplorerTests(unittest.TestCase):
    def test_filters_notices_polling_and_removal_keep_full_snapshot(self):
        # Give independent notice regressions their own renderer and assertion report.
        def check(scenario, script):
            with self.subTest(scenario=scenario):
                result = subprocess.run(["node", "-e", renderer + script], cwd=ROOT, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)

        renderer = r'''
const fs = require('fs'), assert = require('assert');
function node(tag = 'div') {
  let text = '';
  const n = { tagName: tag.toUpperCase(), children: [], dataset: {}, attributes: {},
    className: '', hidden: false, value: '', listeners: {}, style: {setProperty() {}},
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    append(...children) { children.forEach(c => this.appendChild(c)); },
    remove() { this.parentNode.children = this.parentNode.children.filter(c => c !== this); },
    querySelector(selector) { return selector === '.quota-sort-icon' ? this.children[0] : null; },
    setAttribute(k,v) { this.attributes[k] = String(v); }, getAttribute(k) { return this.attributes[k]; },
    addEventListener(k,f) { this.listeners[k] = f; }, click() { this.listeners.click?.(); },
    contains(other) { return descendants(this).includes(other); },
    focus() { document.activeElement=this; this.parentNode?.listeners.focusin?.(); },
    querySelectorAll(selector) {
      if (selector === 'button[data-quota-sort]') return descendants(this).filter(c => c.tagName === 'BUTTON' && c.dataset.quotaSort);
      if (selector === '[data-quota-tooltip-key]') return descendants(this).filter(c => c.dataset.quotaTooltipKey);
      if (selector.startsWith('.quota-observation-details')) return descendants(this).filter(c =>
        c !== this && c.className.split(/\s+/).includes('quota-observation-details') && (!selector.endsWith('[open]') || c.open));
      return this.children;
    }
  };
  n.classList = {add(c) { n.className += ' '+c; }, toggle(c) { n.className += ' '+c; }};
  Object.defineProperties(n, {
    textContent: {get() { return text+n.children.map(c=>c.textContent).join(''); }, set(v) { text=String(v); n.children=[]; }},
    tBodies: {get() { return n.children.filter(c=>c.tagName==='TBODY'); }},
    cells: {get() { return n.children.filter(c=>c.tagName==='TD'); }}
  });
  return n;
}
const ids = ['quota-accounts','quota-explorer','quota-window-status','quota-window-guide','quota-search','quota-most-weekly','quota-clear','quota-window','quota-window-control','quota-sort','quota-match-count','quota-signed-out','quota-machine-records','quota-machine-notice'];
const nodes = Object.fromEntries(ids.map(id=>['#'+id,node(id==='quota-accounts'?'table':'div')]));
const buttons = ['all','claude','codex'].map(p=> {const b=node('button'); b.dataset.quotaProvider=p; return b;});
nodes['#quota-explorer'].children=buttons;
function descendants(n) {return [n,...n.children.flatMap(descendants)];}
function field(row,label) {return descendants(row).find(node=>node.dataset.label===label || node.dataset.quotaField===label);}
function dismiss(cell) {
  let consumed = 0;
  const escape = {key:'Escape',preventDefault:()=>{ consumed++; }};
  cell.listeners.keydown(escape);
  assert.equal(consumed,1,'Escape dismisses the open detail only');
  cell.listeners.keydown(escape);
  assert.equal(consumed,1,'a closed detail leaves Escape to the browser');
}
global.window={location:{origin:'http://fixture.test',pathname:'/fixture',search:''},history:{replaceState(){}}};
global.document={readyState:'loading',body:node(),addEventListener(){},querySelector(s){return nodes[s]||descendants(nodes['#quota-accounts']).find(n=>'#'+n.id===s)||null;},
  querySelectorAll(){return [];},createElement:node,createTextNode(t){const n=node();n.textContent=t;return n;}};
require('./web/app.js')();
const ui=window.AgentMonitor, table=nodes['#quota-accounts'];
function sourceFacts(cell, accounts, sync) {
  const link=descendants(cell).find(n=>n.className.includes('quota-source-link'));
  assert(link,'account-scoped diagnostics are reachable');
  assert.equal(descendants(cell).filter(n=>n.className.includes('quota-source-link')).length,1);
  const section=nodes['#quota-source-details']=node('section');
  nodes['#quota-diagnostic-table']=node('table');
  window.location.hash=new URL(link.href,window.location.origin).hash;
  ui.renderQuotaDiagnostics({codex:{accounts}}, undefined, sync);
  assert(!section.hidden);
  delete nodes['#quota-diagnostic-table'];
  delete nodes['#quota-source-details'];
  window.location.hash='';
  return section.textContent;
}
const head=node('thead');
for (const match of fs.readFileSync('./web/index.html','utf8').matchAll(/<button[^>]*data-quota-sort="([^"]+)"(?: data-quota-window="([^"]+)")?[^>]*>/g)) {
  const th=node('th'), button=node('button');
  button.dataset.quotaSort=match[1];
  if(match[2]) button.dataset.quotaWindow=match[2];
  button.appendChild(node('span'));
  th.appendChild(button); head.appendChild(th);
}
table.appendChild(head);
const headers=head.children.map(th=>th.children[0]);
assert.equal(headers.length,5);
function account(id,state='known',presence='in_use',machine='alpha') {
  return {account_id:id,account_label:id+'@example.test',account_state:state,account_plan:'pro',presence,
    quota_observation:{source:'active_query',observed_at:'2026-01-01T00:00:00Z'},
    machines:[machine],reading_from:machine,five_hour_used_pct:91,seven_day_used_pct:37,
    five_hour_resets_at:4102444800,seven_day_resets_at:4102444800,updated_at:'2026-01-01T00:00:00Z'};
}
'''
        script = r'''
// Older Hubs can send a percentage and no source. The table must leave it
// out of the current reading and of remaining-quota ranking.
const uncertain={...account('unknown-source'),seven_day_used_pct:5};
delete uncertain.quota_observation;
const proven={...account('own-query'),seven_day_used_pct:69};
const rawAccounts=[uncertain,proven];
const displayUnknown=ui.quotaDisplayReading({key:'codex'},uncertain,rawAccounts);
assert.equal(displayUnknown.seven_day_used_pct,null);
assert.equal(displayUnknown.last_observation.seven_day_used_pct,5);
const initialSort=ui.quotaFilter.sort;
ui.quotaFilter.sort='remaining_desc';
assert.deepEqual(ui.sortQuotaAccounts({key:'codex'},rawAccounts).map(row=>row.account_id),['own-query','unknown-source']);
ui.quotaFilter.sort=initialSort;
ui.renderQuotaAccounts({codex:{accounts:[{...account('daily'),additional_windows:[
  {minutes:1440,used_pct:23,resets_at:1900000000},{minutes:90,used_pct:0,resets_at:100}]}]}});
const daily=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='daily');
assert(daily.textContent.includes('1 天 已用 23%'));
assert(daily.textContent.includes('90 分钟 已用 0%（已过重置时间）'));
// The selected action reading carries its own plan to the final cell.
for (const [value, label, detail] of [
  [null, '未知', '尚未取得额外重置次数'],
  [{available_count:0,credits:[]}, '0 次', '额外重置次数：0 次'],
  [{available_count:3,credits:[{expires_at:1900000000},{expires_at:null},{}]}, '3 次', '到期时间未知'],
  [{available_count:3,credits:[{expires_at:null}]}, '3 次', '仅返回 1 / 3 笔明细'],
  [{available_count:2,credits:null}, '2 次', '服务端未返回到期明细'],
]) {
  ui.renderQuotaAccounts({codex:{accounts:[{...account('reset-credit'),reset_credits:value}]}});
  const row=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='reset-credit');
  const cell=field(row,'额外重置次数'),button=cell.children[0],popup=cell.children[1];
  assert.equal(button.textContent,label);
  assert(popup.textContent.includes(detail));
  assert.equal(popup.hidden,true);
  button.click();
  assert.equal(popup.hidden,false,'touch/click fallback opens details');
  dismiss(cell);
  assert.equal(popup.hidden,true);
}
const closedCreditRow=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='reset-credit');
const closedCreditButton=field(closedCreditRow,'额外重置次数').children[0];
closedCreditButton.focus();
assert.equal(field(closedCreditRow,'额外重置次数').children[1].hidden,false);
dismiss(field(closedCreditRow,'额外重置次数'));
ui.renderQuotaAccounts({codex:{accounts:[account('reset-credit')]}});
const restoredCreditRow=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='reset-credit');
assert.equal(document.activeElement,field(restoredCreditRow,'额外重置次数').children[0]);
assert.equal(field(restoredCreditRow,'额外重置次数').children[1].hidden,true,'dismissed focused detail stays closed after redraw');
document.activeElement=null;
// Both informational columns share immediate hover and keyboard dismissal.
for (const label of ['5 小时余量', '5 小时重置', '7 天余量', '7 天重置', '额外重置次数']) {
  const cell=field(restoredCreditRow,label), trigger=cell.children[0], detail=cell.children[1];
  assert.equal(trigger.title,undefined,'custom tooltip must not also show a delayed native title');
  assert.equal(trigger.attributes['aria-describedby'],detail.id);
  cell.listeners.mouseenter();
  assert.equal(detail.hidden,false,'opens synchronously without a hover timer');
  cell.listeners.mouseleave();
  assert.equal(detail.hidden,true);
  trigger.focus();
  assert.equal(detail.hidden,false);
  dismiss(cell);
  assert.equal(detail.hidden,true);
  document.activeElement=null;
}
assert(field(restoredCreditRow,'7 天重置').children[1].textContent.includes(ui.formatDate(4102444800000)));
assert(field(restoredCreditRow,'5 小时重置').children[1].textContent.includes(ui.formatDate(4102444800000)));
const missingPlan={...account('plan'), quota_observation:{source:'active_query'}, account_plan:null, reading_plan:null, credential_plan:null, plan_verification:'unverified'};
ui.updateCodexQuotaReadings([{account_id:'plan',email:'plan@example.test',last_quota:{observed_at:'2026-02-01T00:00:00Z',plan:'promax',seven_day_used_pct:42}}]);
const displayed=ui.quotaDisplayReading({key:'codex'},missingPlan);
const extraOnly=[{minutes:43200,used_pct:21,resets_at:2100000000}];
assert.deepEqual(ui.quotaDisplayReading({key:'codex'},{...missingPlan,additional_windows:extraOnly}).additional_windows,[]);
ui.updateCodexQuotaReadings([{account_id:'plan',email:'plan@example.test',last_quota:{observed_at:'2026-02-01T00:00:00Z',additional_windows:extraOnly}}]);
assert.deepEqual(ui.quotaDisplayReading({key:'codex'},missingPlan).additional_windows,extraOnly);
assert.equal(ui.quotaDuration(43200),'30 天');
ui.updateCodexQuotaReadings([{account_id:'plan',email:'plan@example.test',last_quota:{observed_at:'2026-02-01T00:00:00Z',plan:'promax',seven_day_used_pct:42}}]);
assert.equal(displayed.account_plan,'promax');
assert.deepEqual(displayed.quota_observation,{source:'active_query',observed_at:'2026-02-01T00:00:00Z'});
assert.equal(ui.quotaPlanCell(displayed,{key:'codex'}).children[0].textContent,'Pro (Max)');
ui.renderQuotaAccounts({codex:{accounts:[missingPlan]}});
assert(table.textContent.includes('Pro (Max)'));
assert(!descendants(table).some(n => n.className.includes('quota-plan-details')));
const planDetails = descendants(table).find(n => n.className === 'quota-observation-details');
assert.equal(descendants(table).filter(n => n.className === 'quota-observation-details').length, 1);
planDetails.open = true;
ui.renderQuotaAccounts({codex:{accounts:[missingPlan]}});
assert(descendants(table).find(n => n.dataset.observationKey === planDetails.dataset.observationKey).open);
assert(descendants(table).find(n => n.className === 'quota-observation-details').open);
assert(!table.textContent.includes('套餐未核实'));
assert(table.textContent.includes('读数来源：账号操作中的配额查询'));
ui.quotaFilter.search='Pro (Max)';
assert(ui.quotaMatches({key:'codex'},missingPlan));
ui.quotaFilter.search='';
assert.equal(ui.quotaDisplayReading({key:'codex'},{...missingPlan,updated_at:'2026-03-01T00:00:00Z'}).account_plan,null);
assert.equal(ui.quotaDisplayReading({key:'codex'},{...missingPlan,account_label:'other@example.test'}).account_plan,null);
ui.updateCodexQuotaReadings([]);

// A disabled profile is folded without changing persisted presence/removal rights.
{
const disabled = account('disabled'), active = {...account('disabled'),account_label:'other@example.test'};
const past = account('past','known','remembered');
const disabledProfile = {id:'disabled-profile',account_id:'disabled',email:'disabled@example.test',disabled:false};
ui.updateCodexQuotaReadings([disabledProfile]);
ui.renderQuotaAccounts({codex:{accounts:[disabled,active,past]}});
ui.updateCodexQuotaReadings([{...disabledProfile,disabled:true}]);
let folded = table.tBodies.find(b=>b.id==='quota-past-accounts');
assert(folded.hidden);
assert.equal(folded.children.length,2);
const disabledRow=folded.children.find(r=>r.dataset.accountId==='disabled');
assert.equal(disabledRow.dataset.presence,'in_use');
assert(descendants(disabledRow).some(n=>n.textContent==='已停用' && n.className==='status-pill bad'));
assert(!descendants(disabledRow).some(n=>n.textContent==='移除' || n.textContent==='刷新配额'));
assert(table.tBodies.filter(b=>b!==folded).flatMap(b=>b.children).some(r=>r.dataset.accountLabel===JSON.stringify(active.account_label)));
const foldToggle=descendants(table).find(n=>n.tagName==='BUTTON' && n.attributes['aria-controls']==='quota-past-accounts');
assert.match(foldToggle.textContent,/已停用与历史账号（2）/);
foldToggle.click();
ui.updateCodexQuotaReadings([{...disabledProfile,disabled:false}]);
folded=table.tBodies.find(b=>b.id==='quota-past-accounts');
assert(!folded.hidden,'status changes preserve the disclosure');
assert.equal(folded.children.length,1);
assert(!table.textContent.includes('已停用'));
const pastProfile={id:'past-profile',account_id:'past',email:'past@example.test',disabled:false};
for (const held of [false,true]) {
  ui.updateCodexQuotaReadings([{...pastProfile,quota_query_allowed:!held,account_quota_pause:held}]);
  const history=table.tBodies.find(b=>b.id==='quota-past-accounts');
  assert(!history.hidden);
  const identity=history.children[0].cells[0];
  const buttons=descendants(identity).filter(n=>n.tagName==='BUTTON');
  assert(buttons.some(n=>n.textContent==='刷新配额' && n.disabled===held),'history keeps the scoped refresh in the account cell');
  assert.equal(buttons.some(n=>n.textContent==='恢复此账号的额度查询'),held);
  assert(buttons.some(n=>n.textContent==='移除'));
}
ui.updateCodexQuotaReadings([]);
}

// A first quota response can precede or follow the independent account list.
{
const self={...account('scope'), account_profile:'monitor-fixture', quota_usage_denied:false,
  operator_disabled:true, operator_checked_at:20};
const peer={...self,account_label:'peer@example.test',operator_disabled:false};
const remote={...account('remote'),operator_disabled:false};
const member={id:'scope',account_id:'scope',email:'SCOPE@EXAMPLE.TEST'};
const payload={codex:{accounts:[self,peer,remote]}};
const count=()=>nodes['#quota-match-count'].textContent;
const folded=()=>table.tBodies.find(body=>body.id==='quota-past-accounts');
for (const managementFirst of [false,true]) {
  ui.resetQuotaReadings();
  if(managementFirst) ui.updateCodexQuotaReadings([{...member,disabled:false}],null,10);
  ui.renderQuotaAccounts(payload);
  assert.match(count(),/当前 2 个 · 已停用与历史 1 个/);
  assert.equal(folded().children[0].dataset.accountLabel,JSON.stringify(self.account_label));
  assert(!folded().children[0].cells[0].textContent.includes('允许普通使用'));
  if(!managementFirst) ui.updateCodexQuotaReadings([{...member,disabled:false}],null,10);
  assert.match(count(),/当前 2 个 · 已停用与历史 1 个/);
  ui.updateCodexQuotaReadings([{...member,disabled:false}],null,30);
  assert.match(count(),/当前 3 个 · 历史 0 个/);
  ui.updateCodexQuotaReadings(null);
  assert.match(count(),/当前 3 个 · 历史 0 个/,'a failed action read does not undo a newer confirmed enable');
  ui.renderQuotaAccounts({codex:{accounts:[{...self,operator_checked_at:40},peer,remote]}});
  assert.match(count(),/当前 2 个 · 已停用与历史 1 个/);
}
ui.resetQuotaReadings();
ui.renderQuotaAccounts({codex:{accounts:[{...self,operator_disabled:null},remote]}});
assert.match(count(),/当前 1 个.*停用状态待核 1 个/);
const unresolved=table.tBodies.flatMap(body=>body.children).find(row=>row.dataset.accountId==='scope');
assert.match(unresolved.cells[0].textContent,/停用状态待核实/);
assert(!unresolved.cells[0].textContent.includes('允许普通使用'));
ui.updateCodexQuotaReadings(null);
assert.match(count(),/停用状态待核 1 个/);
ui.updateCodexQuotaReadings([{...member,disabled:true}],null,50);
assert.match(count(),/当前 1 个 · 已停用与历史 1 个/);
ui.resetQuotaReadings();
const legacy={...self}; delete legacy.operator_disabled; delete legacy.operator_checked_at;
ui.renderQuotaAccounts({codex:{accounts:[legacy,account('unmanaged')]}});
assert.match(count(),/当前 1 个.*停用状态待核 1 个/);
ui.updateCodexQuotaReadings([member],null,60);
assert.match(count(),/当前 2 个 · 历史 0 个/);
ui.resetQuotaReadings();
}
// Restore expansion even when disabled profiles arrive after the overview.
{
  table.children=[head];
  ui.resetQuotaReadings({rememberedExpanded:false});
  const initial={...ui.quotaFilter};
  Object.assign(ui.quotaFilter,{window:'five_hour',sort:'remaining_desc'});
  const short={value:'five_hour'};
  nodes['#quota-window'].options=[short,{value:'seven_day'}];
  const weekly={...account('week-only'),five_hour_used_pct:null,five_hour_resets_at:null};
  const past=account('short-in-history','known','remembered');
  const render=(...accounts)=>ui.renderQuotaAccounts({codex:{accounts}});
  render(weekly,past);
  assert.equal(nodes['#quota-window'].value,'seven_day');
  assert.equal(ui.quotaFilter.window,'five_hour','temporary fallback retains the requested sort');
  assert(short.disabled);
  assert.equal(table.dataset.shortUnknown,'true');
  assert.match(nodes['#quota-window-status'].textContent,/5 小时余量暂无读数/);
  assert.match(table.textContent,/已用 37% · 5 小时余量未知/);
  descendants(table).find(n=>n.className.includes('quota-past-toggle')).click();
  const history=table.tBodies.find(b=>b.id==='quota-past-accounts');
  assert(!history.hidden);
  assert.match(history.children[0].cells[0].textContent,/5 小时 · 上次余量 9%/);
  assert.equal(table.dataset.shortUnknown,'true');
  assert(short.disabled);
  Object.assign(ui.quotaFilter,{window:'five_hour',sort:'reset'});
  render({...weekly,five_hour_resets_at:4102444800});
  assert(!short.disabled);
  assert.equal(table.dataset.shortUnknown,'true');
  assert.equal(table.dataset.shortResetUnknown,'false');
  ui.quotaFilter.sort='remaining';
  render(weekly,{...account('zero-used'),five_hour_used_pct:0},{...account('empty'),five_hour_used_pct:100});
  assert(!short.disabled);
  assert.equal(table.dataset.shortUnknown,'false');
  assert(nodes['#quota-window-status'].hidden);
  assert.match(table.textContent,/余量 100% · 已用 0%/);
  assert.match(table.textContent,/余量 0% · 已用 100%/);
  Object.assign(ui.quotaFilter,initial);
}
{
  const initial={...ui.quotaFilter};
  const rows=['one','two'].map((id,i)=>({...account(id),five_hour_used_pct:null,
    five_hour_resets_at:null,seven_day_used_pct:10+i,quota_usage_denied:false,
    reading_plan:'pro',account_plan:'pro'}));
  const profiles=rows.map((row,i)=>({id:'profile-'+i,account_id:row.account_id,email:row.account_label,
    last_quota:{observed_at:'2026-02-01T00:00:00Z',five_hour_used_pct:30-i,five_hour_resets_at:4102444800,
      seven_day_used_pct:10+i,seven_day_resets_at:4102444800,quota_usage_denied:true,plan:'plus'}}));
  for(const profilesFirst of [true,false]) {
    table.children=[head];
    ui.resetQuotaReadings();
    ui.restoreQuotaFilter(new URLSearchParams('quota_provider=all&quota_window=five_hour&quota_sort=remaining_desc'));
    if(profilesFirst)ui.updateCodexQuotaReadings(profiles);
    ui.renderQuotaAccounts({codex:{accounts:rows}});
    if(!profilesFirst)ui.updateCodexQuotaReadings(profiles);
    const ordered=table.tBodies.flatMap(body=>body.children).filter(row=>row.dataset.accountId);
    assert.deepEqual(ordered.map(row=>row.dataset.accountId),['two','one']);
    assert.equal(nodes['#quota-window'].value,'five_hour');
    assert.equal(headers[0].parentNode.getAttribute('aria-sort'),'descending');
    assert.match(ordered[0].textContent,/使用受限/);
    const facts=sourceFacts(field(ordered[0],'配额更新'),rows);
    assert.match(facts,/机器采集详情/);
    assert.match(facts,/账号操作/);
    assert.doesNotMatch(facts,/上次配额查询允许普通使用/);
  }
  ui.resetQuotaReadings();
  Object.assign(ui.quotaFilter,initial);
}
{
const row=account('late-disabled');
const profile={id:'late-profile',account_id:row.account_id,email:row.account_label,disabled:true};
for (const profilesFirst of [false,true]) {
  table.children=[head];
  ui.resetQuotaReadings({rememberedExpanded:true});
  if (profilesFirst) ui.updateCodexQuotaReadings([profile]);
  ui.renderQuotaAccounts({codex:{accounts:[row]}});
  if (!profilesFirst) ui.updateCodexQuotaReadings([profile]);
  assert.equal(table.tBodies.find(b=>b.id==='quota-past-accounts').hidden,false);
  descendants(table).find(n=>n.className.includes('quota-past-toggle')).click();
  ui.renderQuotaAccounts({codex:{accounts:[row]}});
  assert.equal(table.tBodies.find(b=>b.id==='quota-past-accounts').hidden,true);
}
ui.resetQuotaReadings();
table.children=[head];
}

// Compare the whole visible group, not just the winner. Eligibility is
// independent of a metric, as is the reason for needing a new reading.
{
const group=[
  {...account('regular'),seven_day_used_pct:10},
  {...account('pending'),seven_day_used_pct:0,quota_updates:[{last_used_at:'2026-01-02T00:00:00Z'}]},
  {...account('checking'),operator_disabled:null,quota_usage_denied:true,seven_day_used_pct:1},
  {...account('denied'),quota_usage_denied:true,seven_day_used_pct:2},
  {...account('short-full'),five_hour_used_pct:100,seven_day_used_pct:3},
  {...account('expired'),seven_day_resets_at:1,seven_day_used_pct:80},
  {...account('missing'),seven_day_used_pct:null},
];
const order=['pending','checking','denied','short-full','regular'];
ui.updateCodexQuotaReadings(group.filter(a=>a.account_id!=='checking').map(a=>({
  id:'p-'+a.account_id,account_id:a.account_id,email:a.account_label,disabled:false,quota_query_allowed:true})));
for(const sort of ['default','remaining_desc','remaining']){
  ui.quotaFilter.sort=sort;
  ui.renderQuotaAccounts({codex:{accounts:group}});
  const visible=table.tBodies[0].children;
  assert.deepEqual(visible.map(r=>r.dataset.accountId),sort==='default'?group.map(r=>r.account_id):
      [...(sort==='remaining_desc'?order:[...order].reverse()),'expired','missing']);
  for(const row of visible){
    const identity=field(row,'账号');
    const refresh=descendants(identity).filter(n=>n.tagName==='BUTTON'&&n.textContent==='刷新配额');
    if(row.dataset.accountId==='checking'){
      assert.match(identity.textContent,/停用状态待核实/);
      assert.match(identity.textContent,/使用受限/);
      assert.equal(refresh.length,0);
    }else{
      assert.equal(refresh.length,1,row.dataset.accountId);
      assert.equal(refresh[0].disabled,false);
    }
    if(row.dataset.accountId==='denied')assert.match(identity.textContent,/使用受限/);
  }
}
ui.resetQuotaReadings();
ui.quotaFilter.sort='reset';
table.children=[head];
}

// Sorting uses the selected window and compares providers within each group.
{
const now=1000, provider={key:'codex'};
const samples=[['full',100,1001],['unknown',null,1002],['later',0,1200],['soon',90,1100],
  ['tie-more',20,1100],['expired',0,999],['invalid',101,1003],['no-reset',0,null]]
  .map(([id,used,reset])=>({...account(id),five_hour_used_pct:used,five_hour_resets_at:reset}));
assert.equal(ui.quotaFilter.window,'seven_day');
assert.equal(ui.quotaFilter.sort,'reset');
ui.renderQuotaAccounts({claude:{accounts:[{...account('later'),seven_day_resets_at:4102444801}]},
  codex:{accounts:[account('sooner'),{...account('unknown'),seven_day_resets_at:null}]}});
assert.deepEqual(table.tBodies.flatMap(b=>b.children).filter(r=>r.dataset.accountId).map(r=>r.dataset.accountId),['sooner','later','unknown']);
assert.equal(headers[3].parentNode.getAttribute('aria-sort'),'ascending');
ui.quotaFilter.window='five_hour';
assert.deepEqual(ui.sortQuotaAccounts(provider,samples,now).map(a=>a.account_id),
  ['full','unknown','invalid','soon','tie-more','later','expired','no-reset']);
ui.quotaFilter.sort='reset_desc';
assert.deepEqual(ui.sortQuotaAccounts(provider,samples,now).map(a=>a.account_id),
  ['later','soon','tie-more','invalid','unknown','full','expired','no-reset']);
ui.quotaFilter.window='seven_day';
assert.deepEqual(ui.sortQuotaAccounts(provider,[{...account('a'),seven_day_used_pct:100,seven_day_resets_at:1001},
  {...account('b'),seven_day_used_pct:0,seven_day_resets_at:1100}],now).map(a=>a.account_id),['b','a']);
ui.quotaFilter.window='five_hour';
ui.quotaFilter.sort='remaining_desc';
ui.renderQuotaAccounts({claude:{accounts:[{...account('claude'),five_hour_used_pct:80}]},
  codex:{accounts:[{...account('codex'),five_hour_used_pct:20}]}});
assert.deepEqual(table.tBodies.flatMap(b=>b.children).filter(r=>r.dataset.accountId).map(r=>r.dataset.accountId),['codex','claude']);
headers[0].click();
assert.equal(ui.quotaFilter.sort,'remaining');
assert.equal(headers[0].parentNode.getAttribute('aria-sort'),'ascending');
assert.equal(headers[0].children[0].textContent,'↑');
assert.deepEqual(table.tBodies.flatMap(b=>b.children).filter(r=>r.dataset.accountId).map(r=>r.dataset.accountId),['claude','codex']);
nodes['#quota-window'].value='seven_day';nodes['#quota-window'].listeners.change();
nodes['#quota-sort'].value='reset_desc';nodes['#quota-sort'].listeners.change();
assert.equal(ui.quotaFilter.sort,'reset_desc');
assert.equal(ui.quotaFilter.window,'seven_day');
headers[4].click();
assert.equal(ui.quotaFilter.sort,'observed');
headers[4].click();
assert.equal(ui.quotaFilter.sort,'observed_asc');
nodes['#quota-most-weekly'].click();
assert.equal(ui.quotaFilter.sort,'remaining_desc');
assert.equal(ui.quotaFilter.window,'seven_day');
assert.equal(nodes['#quota-most-weekly'].hidden,true);
assert.equal(headers[1].parentNode.getAttribute('aria-sort'),'descending');
ui.renderQuotaAccounts({codex:{accounts:[
  {...account('unknown'),seven_day_used_pct:null}, {...account('full'),seven_day_used_pct:100},
  {...account('unused'),seven_day_used_pct:60}, {...account('expired'),seven_day_used_pct:0,seven_day_resets_at:1},
  {...account('uncertain-reset'),seven_day_used_pct:5,seven_day_resets_at:null}]}});
const weeklyRows=table.tBodies.flatMap(b=>b.children).filter(r=>r.dataset.accountId);
assert.deepEqual(weeklyRows.map(r=>r.dataset.accountId),['unused','full','uncertain-reset','expired','unknown']);
assert.deepEqual(weeklyRows.map(r=>field(r,'7 天余量').children[0].textContent),['40%','0%','95%','上次 100%','未知']);
assert(field(weeklyRows[3],'7 天余量').textContent.includes('重置后待更新'));
ui.quotaFilter.window='five_hour';
ui.quotaFilter.sort='remaining';
assert.deepEqual(ui.sortQuotaAccounts(provider,samples,now).map(a=>a.account_id),
  ['full','soon','tie-more','later','no-reset','expired','unknown','invalid']);
ui.quotaFilter.window='seven_day';
ui.quotaFilter.sort='remaining_desc';
const actionRow={...account('action','known','remembered'), seven_day_used_pct:3};
const actionProfile={id:'my-action',account_id:'action',email:actionRow.account_label,last_quota:{
  observed_at:actionRow.updated_at,five_hour_used_pct:actionRow.five_hour_used_pct,five_hour_resets_at:actionRow.five_hour_resets_at,
  seven_day_used_pct:3,seven_day_resets_at:actionRow.seven_day_resets_at}};
ui.updateCodexQuotaReadings([actionProfile]);
const rememberedAction=ui.quotaDisplayReading({key:'codex'},actionRow,[actionRow]);
assert.equal(rememberedAction.quota_source,'account_action');
assert.equal(ui.accountCardQuota(actionProfile,[actionRow]).note,'');
ui.updateCodexQuotaReadings([]);
const codexProvider=ui.QUOTA_PROVIDERS.find(p=>p.key==='codex');
assert.equal(ui.quotaWindowCell(codexProvider,codexProvider.windows[1],rememberedAction).children[0].textContent,'97%');
nodes['#quota-clear'].click();
assert.equal(nodes['#quota-most-weekly'].hidden,false);
assert.deepEqual(headers.map(b=>b.parentNode.getAttribute('aria-sort')),['none','none','none','ascending','none']);
}

// Current state must supersede historical collection failures without touching quota.
const currentAccount = {...account('current'), machines:['alpha','beta'], reading_from:'beta',
  updated_at:new Date().toISOString(), seven_day_used_pct:100};
const currentSnapshot = {codex:{accounts:[currentAccount],refresh_errors:['alpha','beta'].map(machine => ({
  machine, account_id:'current',account_label:'current@example.test',query_state:'paused',reason:'old pause',pause:{id:'old'}}))}};
ui.updateCodexQuotaReadings([{id:'profile-current',account_id:'current',email:'current@example.test',quota_query_allowed:true,restrictions:{quota:{}}}]);
ui.renderQuotaAccounts(currentSnapshot);
const waitingRow = table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='current');
assert(!waitingRow.textContent.includes('等待核对暂停状态'));
assert(!waitingRow.textContent.includes('暂停状态未核实'));
assert(!descendants(waitingRow).some(n=>n.tagName==='A' && n.textContent.includes('查看状态与诊断')));

ui.updateQuotaMachineState('alpha', {machine:'alpha',observed_at:new Date().toISOString(),pause:{id:'still-held'},active:null});
ui.updateQuotaMachineState('beta', {machine:'beta',observed_at:new Date().toISOString(),pause:null,active:null});
let currentRow = () => table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='current');
const machineLink = () => descendants(currentRow()).find(e=>e.tagName==='A' && e.href?.includes('#quota-recovery=alpha'));
assert(!machineLink(), 'a pause without confirmed attribution is not an account-row recovery link');
ui.updateQuotaMachineState('alpha',{machine:'alpha',observed_at:new Date().toISOString(),active:null,
  pause:{id:'current-pause',failure:{account_fingerprint:'original'}},account:{account_id:'current',account_label:'current@example.test'}});
assert(machineLink()?.href.endsWith('#quota-recovery=alpha&machine-pause=current-pause'), 'the matching row must retain the original machine pause');
assert(!currentRow().textContent.includes('发送已暂停'));
assert.equal(descendants(currentRow()).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').disabled,false);
assert(!currentRow().textContent.includes('额度已用尽'));
// A quota observation alone must not become a sending restriction.
ui.updateCodexQuotaReadings([{id:'profile-current',account_id:'current',email:'current@example.test',quota_query_allowed:true,restrictions:{}}]);
assert(field(currentRow(),'7 天余量').children[0].textContent==='0%');
assert(!currentRow().textContent.includes('发送已暂停'));
assert(!descendants(currentRow()).some(n=>n.className==='quota-scope' && n.textContent==='可查询配额'));
assert.equal(descendants(currentRow()).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').disabled,false);
ui.updateCodexQuotaReadings([{id:'profile-current',account_id:'current',email:'current@example.test',quota_query_allowed:true,restrictions:{quota:{}}}]);
assert(currentRow().textContent.includes('alpha 自动查询已暂停'));
assert(!currentRow().textContent.includes('beta 自动查询已暂停'));
assert(!currentRow().textContent.includes('历史采集'));
assert(field(currentRow(),'7 天余量').children[0].textContent==='0%');
assert.equal(descendants(currentRow()).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').disabled,false);
ui.updateQuotaMachineState('alpha', {machine:'alpha',observed_at:new Date().toISOString(),pause:null,active:null});
assert(!machineLink(), 'the shortcut disappears once the current machine pause clears');
assert(!currentRow().textContent.includes('自动查询已暂停'));
ui.updateQuotaMachineState('beta', null);
assert(currentRow().textContent.includes('beta 暂停状态未核实'));
ui.updateQuotaMachineState('alpha',null);
for(const machine of ['alpha','beta']) {
  const links=descendants(field(currentRow(),'配额更新').children[0]).filter(n=>n.tagName==='A' && n.href?.endsWith('#quota-recovery='+machine));
  assert.equal(links.length,1,'each unchecked machine retains its diagnostic route');
}
ui.updateQuotaMachineState('alpha', {machine:'alpha',observed_at:new Date().toISOString(),pause:null,active:null});
ui.updateCodexQuotaReadings([{id:'profile-current',account_id:'current',email:'current@example.test',quota_query_allowed:false,restrictions:{authentication:{}}}]);
assert.equal(descendants(currentRow()).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').disabled,true);
assert(!currentRow().textContent.includes('查询受限'));
const managedProfile={id:'profile-current',account_id:'current',email:'current@example.test',quota_query_allowed:false,restrictions:{}};
const recoveryButton=()=>descendants(currentRow()).find(n=>n.tagName==='BUTTON' && n.textContent==='恢复此账号的额度查询');
ui.updateCodexQuotaReadings([managedProfile]);
assert(!recoveryButton(), 'a different restriction must not offer account-pause recovery');
ui.updateCodexQuotaReadings([{...managedProfile,account_quota_pause:{id:'held'}}]);
assert(currentRow().textContent.includes('此账号配额查询已暂停'));
assert(descendants(currentRow()).find(n=>n.textContent==='刷新配额').disabled);
assert(recoveryButton() && !recoveryButton().disabled, 'a held account needs an actionable recovery entry');
let openedRecovery;
window.AgentMonitor.openCodexAccount=(...args)=>{openedRecovery=args;};
recoveryButton().click();
assert.deepEqual(openedRecovery,['profile-current','quota-recovery']);
ui.updateCodexQuotaReadings(null);
assert(!recoveryButton(), 'do not act on a cached pause when current permissions are unknown');
ui.updateCodexQuotaReadings([{...managedProfile,quota_query_allowed:true}]);
assert(!recoveryButton());
assert(!descendants(currentRow()).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').disabled);
ui.updateCodexQuotaReadings(null);
assert(currentRow().textContent.includes('查询权限未核实'));
ui.resetQuotaReadings();
ui.updateQuotaMachineState('alpha', {machine:'alpha',observed_at:new Date().toISOString(),pause:{id:'current'},active:null});

// Fresh passive readings must not be called stale because active queries pause.
const sessionEvidence=(id)=>({source:'codex_session',observed_at:new Date().toISOString(),
  managed_account:{account_id:id,email:id+'@example.test',private_since:'2025-01-01T00:00:00Z'}});
const passive={...account('passive'),updated_at:new Date().toISOString(),
  quota_observation:sessionEvidence('passive')};
ui.renderQuotaAccounts({codex:{accounts:[passive],refresh_errors:[{machine:'alpha',
  reason:'Codex 配额请求失败，请检查网络',query_state:'paused',account_id:'passive',account_label:'passive@example.test',pause:{id:'a'.repeat(32),at:1}}]}});
assert(table.textContent.includes('读数来源：会话日志'));
assert(table.textContent.includes('自动查询已暂停'));
assert(table.textContent.includes('alpha 自动查询已暂停'));
assert(!table.textContent.includes('更新延迟'));
const explorer=nodes['#quota-explorer'];
delete nodes['#quota-explorer'];
ui.renderQuotaAccounts(ui.quotaSnapshot());
const recoverButton=descendants(table).find(n=>n.tagName==='BUTTON' && n.textContent==='查看当前状态与恢复');
assert(recoverButton, 'Collection retains the read-only recovery entry');
nodes['#quota-explorer']=explorer;
ui.renderQuotaAccounts(ui.quotaSnapshot());
assert(!descendants(table).some(n=>n.tagName==='BUTTON' && n.textContent==='查看当前状态与恢复'), 'Overview omits historical diagnostic controls');

// A machine pause for another account must not be projected onto this row.
const unrelated={...account('other'),updated_at:new Date().toISOString(),
  quota_observation:sessionEvidence('other')};
ui.renderQuotaAccounts({codex:{accounts:[unrelated],refresh_errors:[{machine:'alpha',
  reason:'other account paused',query_state:'paused',account_id:'passive',account_label:'passive@example.test'}]}});
assert(!table.textContent.includes('主动查询已暂停'));

// A matching pause on another machine is harmless while the displayed source is healthy.
const healthySource={...account('passive','known','in_use','alpha'),reading_from:'beta',
  updated_at:new Date().toISOString(),quota_observation:sessionEvidence('passive')};
ui.renderQuotaAccounts({codex:{accounts:[healthySource],refresh_errors:[{machine:'alpha',
  reason:'same account paused elsewhere',query_state:'paused',account_id:'passive',account_label:'passive@example.test'}]}});
assert(table.textContent.includes('alpha 自动查询已暂停'));

// A machine-only failure may keep the legacy row notice when the machine has
// exactly one live account; it must not be guessed when accounts are shared.
ui.renderQuotaAccounts({codex:{accounts:[{...unrelated,machines:['alpha']}],refresh_errors:[{machine:'alpha',
  reason:'identity unavailable',query_state:'paused'}]}});
assert(table.textContent.includes('alpha 自动查询已暂停'));
const sharedMachineAccounts=[{...account('first'),machines:['alpha']},{...account('second'),machines:['alpha']}];
ui.renderQuotaAccounts({codex:{accounts:sharedMachineAccounts,refresh_errors:[{machine:'alpha',
  reason:'identity unavailable',query_state:'paused'}]}});
assert(!table.textContent.includes('主动查询已暂停'));
ui.resetQuotaReadings();
// A current managed profile with no plan source must be visibly unverified.
const managedWithoutPlan = {...account('managed-without-plan'), account_plan:null,
  reading_plan:null, credential_plan:null, plan_verification:'unverified', updated_at:new Date().toISOString()};
ui.renderQuotaAccounts({codex:{accounts:[managedWithoutPlan]}});
const managedRow=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='managed-without-plan');
assert.equal(field(managedRow,'套餐').textContent,'套餐未核实');
assert(!managedRow.cells[0].textContent.includes('套餐未核实'));

// Confirmed lack of a subscription must not look like available current quota.
const unsubscribed = {...account('unsubscribed'), quota_status:'no_subscription',
  quota_status_reason:'无有效 Claude Code 订阅（用户已确认）', plan_verification:'unverified',
  five_hour_used_pct:null, seven_day_used_pct:null, updated_at:null,
  last_observation:{five_hour_used_pct:0,seven_day_used_pct:7,observed_at:null,source:'legacy_unknown'}};
ui.renderQuotaAccounts({claude:{accounts:[unsubscribed]}});
const unsubscribedRow=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='unsubscribed');
assert(field(unsubscribedRow,'套餐').textContent.includes('无有效订阅'));
assert(!unsubscribedRow.cells[0].textContent.includes('无有效订阅'));
assert(!unsubscribedRow.cells[0].textContent.includes('Pro'));
assert.equal(field(unsubscribedRow,'7 天余量').textContent,'不适用');
assert(field(unsubscribedRow,'配额更新').textContent.includes('历史配额'));
assert(field(unsubscribedRow,'配额更新').textContent.includes('7%'));
assert(!field(unsubscribedRow,'配额更新').textContent.includes('分钟前'));
ui.renderQuotaAccounts({claude:{accounts:[{...unsubscribed,account_id:null,account_label:null,account_state:'signed_out',
  last_observation:{five_hour_used_pct:0,seven_day_used_pct:7,five_hour_resets_at:1,seven_day_resets_at:2,observed_at:null}}]}});
assert(nodes['#quota-machine-records'].textContent.includes('已用 7%'));
assert(nodes['#quota-machine-records'].textContent.includes('观测时间未知'));
assert(!nodes['#quota-machine-records'].children[0].textContent.includes('余量偏低'));
// An account table must not turn a machine observation into an account.
for (const state of ['unstamped', 'signed_out', 'known']) {
  for (const size of [1,2]) {
    const samples=['old-a','old-b'].slice(0,size).map((machine,index)=>({...account('known-'+index,state,'in_use',machine),
      ...(state==='known'?{}:{account_id:null,account_label:null}), five_hour_used_pct:96,seven_day_used_pct:0}));
    const readings={codex:{accounts:samples,signed_out_machines:state==='signed_out'?['old-a']:[]}};
    const original=JSON.stringify(readings);
    ui.renderQuotaAccounts(readings);
    const machineRecords=nodes['#quota-machine-records'];
    if (state === 'known') {
      assert.equal(table.tBodies.flatMap(b=>b.children).filter(r=>r.dataset.accountId).length,size);
      assert(machineRecords.hidden);
      assert(nodes['#quota-machine-notice'].hidden);
      let details=table.querySelectorAll('.quota-observation-details').filter(d=>d.className==='quota-observation-details');
      details[0].open=true;
      ui.renderQuotaAccounts(readings);
      details=table.querySelectorAll('.quota-observation-details').filter(d=>d.className==='quota-observation-details');
      assert.deepEqual(details.map(d=>d.open),size===1?[true]:[true,false]);
    } else {
      assert(!table.textContent.includes('old-a'),'unidentified machine must leave account comparison');
      assert(!machineRecords.hidden);
      assert(machineRecords.textContent.includes('old-a'));
      assert(machineRecords.textContent.includes(state==='signed_out'?'未登录':'更新'));
      assert(machineRecords.textContent.includes('0%'),'zero observation is retained');
      assert(machineRecords.textContent.includes(ui.formatDate(samples[0].updated_at)));
      const summary=machineRecords.children[0];
      for(const value of ['96%','5h','old-a','即将用尽']) assert(summary.textContent.includes(value),value);
      machineRecords.open=true;
      ui.renderQuotaAccounts(readings);
      assert(machineRecords.open,'poll must preserve disclosure');
      assert(!nodes['#quota-signed-out'].textContent.includes('账号配额保留最后一次读数'));
      const missing={...samples[0],five_hour_used_pct:null,five_hour_resets_at:null};
      ui.renderQuotaAccounts({codex:{accounts:[missing]}});
      assert(machineRecords.textContent.includes('用量未知'));
      assert(!machineRecords.textContent.includes('天后重置'),'raw history must not acquire a live countdown');
    }
    if (state !== 'known') {
      ui.renderQuotaAccounts(readings);
      assert(!nodes['#quota-machine-notice'].hidden);
      assert(nodes['#quota-machine-notice'].textContent.includes('96%'));
      let zone = 'browser-time';
      const notice = node();
      const renderer = require('./web/quota.js')({platform:{document,window}, qs:()=>notice,
        formatDate:()=>zone, currentPageUrl:()=>'/fixture', collectionUrl:()=>'/collection'});
      renderer.renderQuotaMachineNotice(readings);
      assert(notice.textContent.includes(zone));
      zone = 'service-time';
      renderer.renderQuotaMachineNotice(readings);
      assert(notice.textContent.includes(zone), 'unchanged machine evidence needs the confirmed timezone');
      const normal = JSON.parse(JSON.stringify(readings));
      normal.codex.accounts.forEach(account => {account.five_hour_used_pct=0;account.seven_day_used_pct=null;});
      ui.renderQuotaAccounts(normal);
      assert(nodes['#quota-machine-notice'].hidden, 'normal machine evidence belongs on diagnostics');
      assert(nodes['#quota-machine-records'].textContent.includes('用量未知'));
    }
    assert.equal(JSON.stringify(readings),original,'renderer must not change snapshot');
  }
}
// Malformed remote timestamps must not interrupt other account rows.
for (const reset of [10000000000000, Number.MAX_VALUE]) {
  const damaged={...account(null,'signed_out','in_use','invalid-clock'),account_label:null,
    seven_day_resets_at:reset};
  ui.renderQuotaAccounts({codex:{accounts:[damaged,account('retained','known','remembered')]}});
  assert(nodes['#quota-machine-records'].textContent.includes('重置时间无效'));
  assert(table.textContent.includes('retained@example.test'),'bad machine timestamp must not interrupt history rendering');
}
const data={claude:{accounts:[account('alice'),account('past','known','remembered'),account('u1','unstamped','in_use','old-a'),account('u2','unstamped','in_use','old-b')],
  refresh_errors:[{machine:'alpha',reason:'fixture failure'}],signed_out_machines:['signedout']},
  codex:{accounts:[account('bob')],refresh_errors:[]}};
// Reader tasks: identity, machine relation, and age of the displayed observation.
'''
        clock = r'''
const fixedNow=Date.parse('2026-10-16T12:00:00Z'), realNow=Date.now;
Date.now=()=>fixedNow;
'''
        script += clock + r'''
for (const [machines, source, expected] of [
  [['alpha'], 'alpha', 'alpha'],
  [['alpha','beta'], 'beta', 'alpha · beta'],
  [['alpha','alpha','beta'], 'beta', 'alpha · beta'],
  [['alpha','alpha'], 'alpha', 'alpha'],
  [['alpha'], 'beta', 'alpha'],
  [[], 'beta', '—'],
  [['alpha'], null, 'alpha'],
]) {
  const sample={...account('source-context'), machines, reading_from:source, updated_at:'2026-10-16T11:57:00Z'};
  ui.renderQuotaAccounts({codex:{accounts:[sample]}});
  const row=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='source-context');
  assert(!row.cells[0].textContent.includes('观测'), 'quota time must leave identity');
  assert.equal(field(row,'机器').textContent,expected,JSON.stringify({machines,source}));
  assert.equal(field(row,'配额更新').dataset.label,'配额更新');
  if (source) assert(field(row,'配额更新').textContent.includes('来源机器：'+source));
  assert(descendants(field(row,'配额更新')).some(n=>n.tagName==='SUMMARY'&&n.textContent==='3 分钟前'));
  assert(!field(row,'配额更新').textContent.includes('配额来源未知'));
  assert.equal(descendants(field(row,'配额更新')).filter(n=>n.tagName==='DETAILS').some(n=>n.textContent.includes('未取得读数来源机器')),source===null);
  assert(field(row,'配额更新').textContent.includes(ui.formatDate(sample.updated_at)));
}
for (const [stamp,expected] of [
  ['2026-10-16T11:59:40Z','刚刚'], ['2026-10-16T10:00:00Z','2 小时前'],
  ['2026-10-14T12:00:00Z','2 天前'], [null,'时间未知'], ['', '时间未知'],
  ['invalid','时间未知'], ['2026-10-16T13:00:00Z','时间超前'],
]) {
  ui.renderQuotaAccounts({codex:{accounts:[{...account('age'),updated_at:stamp}]}});
  const row=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='age');
  assert(descendants(field(row,'配额更新')).some(n=>n.tagName==='SUMMARY'&&n.textContent===expected),expected);
}
// A signed-out reading source needs a short status, with recovery in details.
for (const [provider,label] of [['claude','Claude'],['codex','Codex']]) {
  for (const kind of ['signed-out-source','healthy-source','other-machine','remembered','account-action']) {
    const sample=account('login-context','known',kind==='remembered'?'remembered':'in_use');
    if (kind==='account-action') sample.quota_source='account_action';
    const signedOut=kind==='healthy-source'?[]:[kind==='other-machine'?'beta':'alpha'];
    ui.renderQuotaAccounts({[provider]:{accounts:[sample],signed_out_machines:signedOut}});
    const row=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='login-context');
    const cell=field(row,'配额更新'), detail=cell.children.find(n=>n.tagName==='DETAILS');
    const inline=cell.children.filter(n=>n.tagName!=='DETAILS').map(n=>n.textContent).join('');
    const affected=kind==='signed-out-source';
    assert(!nodes['#quota-signed-out'].textContent.includes('登录已失效'));
    assert.equal(inline.includes('来源机器未登录'),affected,provider+': '+kind);
    assert(!cell.textContent.includes('登录已失效'));
    assert(!inline.includes('保留旧值'));
    assert(!inline.includes('读数可能过期'));
    if (kind==='account-action') {
      assert(!inline.includes('账号操作读数'));
      assert(detail.textContent.includes('读数来源：账号操作中的配额查询'));
    }
    if (affected) {
      assert(inline.endsWith('来源机器未登录'));
      assert(!inline.includes('读数过期'));
      for (const text of ['alpha',label,'最后一次','登录此账号','更新统计与配额'])
        assert(detail.textContent.includes(text),text);
      assert.equal(sample.five_hour_used_pct,91,'copy must not alter the reading');
    }
  }
}
'''
        check("stale account action without a false alarm", clock + r'''
const staleAction = {...account('stale-action'), updated_at:'2026-10-14T12:00:00Z', quota_source:'account_action'};
ui.renderQuotaAccounts({codex:{accounts:[staleAction]}});
const staleRow=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='stale-action');
assert(field(staleRow,'配额更新').textContent.includes('读数来源：账号操作中的配额查询'));
assert(!field(staleRow,'配额更新').textContent.includes('读数过期'));
assert(!field(staleRow,'配额更新').textContent.includes('已超过 6 小时'));
assert(!field(staleRow,'配额更新').textContent.includes('读数可能过期'));
''')
        check("last use without a covering observation", clock + r'''
// A last-use timestamp alone is not proof of a covering observation.
for (const [change, expected] of [
  [{last_used_at:'2026-01-01T00:00:00.000001Z'}, '有新使用，余量可能已变'],
  [{last_used_at:'2025-12-31T23:59:59Z'}, '账号读数已覆盖最近使用'],
  [{last_used_at:'2025-12-31T23:59:59Z', coverage_required_after:'2026-01-02T00:00:00Z'}, '旧版启动器登记的任务已退出'],
  [{last_used_at:'unreadable'}, '使用记录未核实'],
]) {
  const row={...account('partial'),quota_updates:[{machine:'alpha',...change}]};
  ui.renderQuotaAccounts({codex:{accounts:[row]}});
  const rendered=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='partial');
  const details=field(rendered,'配额更新');
  assert(sourceFacts(details,[row]).includes('alpha · '+expected),expected);
  assert.doesNotMatch(table.textContent,/使用后的余量待更新|有新使用|读数已覆盖最近记录的使用/);
}
''')
        sources = r'''
const usageOwner={machine:'alpha',profile:'work',eligible:true,follow_used:true,usage_pending:true,
  last_used_at:'2026-10-16T11:57:00Z',observed_at:'2026-10-15T10:05:00Z',interval_seconds:1800};
const otherOwner={...usageOwner,machine:'beta',usage_pending:false,eligible:false,observed_at:'2026-10-16T11:58:00Z'};
const coverage={observed_at:(fixedNow-60000)/1000,valid_until:(fixedNow+60000)/1000};
const selectedRead='2026-10-16T11:58:00Z', pastReset=(fixedNow-1000)/1000;
'''
        script += sources + r'''
const cycleAccount={...account('used'),machines:['alpha','beta','legacy'],reading_from:'beta',quota_updates:[usageOwner,otherOwner]};
for (const [changed,expected] of [
  [{},'使用后的读数待更新'],[{disabled:true},'已停用，跳过'],[{query_state:'paused'},'在查询范围内，最近采集受暂停保护'],
  [{query_state:'skipped'},'上次跳过，等待本来源下轮复查 · 原因未记录'],[{eligible:false,follow_used:false},'使用后的读数待更新，未开启按使用更新'],
  [{eligible:false,usage_pending:false,last_used_at:null,usage_error:'本机记录无法读取'},'使用记录未核实'],
  [{disabled:null,eligible:false,eligibility_error:'设置暂不可读'},'采集资格未核实，跳过'],
  [{update_reason:'window_reset'},'已到配额窗口重置时间，待正常周期更新'],
  [{update_reason:'after_use'},'有新使用，余量可能已变，待正常周期更新'],
  [{update_reason:'legacy_task_exit'},'旧版启动器登记的任务已退出，尚缺退出后的配额读数，待正常周期更新'],
  [{update_reason:'missing_reading'},'使用后尚无有效读数，待正常周期更新'],
  [{update_reason:'running'},'任务运行中，按周期更新'],
  [{fixed:true,update_reason:'fixed'},'按固定设置周期更新'],
  [{query_state:'pending'},'本轮查询时间已用完，待后续采集接续'],
  [{native:true,profile:null,last_used_at:null,usage_pending:null},'原生 Codex 按正常周期更新'],
]) {
  ui.renderQuotaAccounts({codex:{accounts:[{...cycleAccount,quota_updates:[{...usageOwner,...changed},otherOwner]}]}});
  const cell=field(table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='used'),'配额更新');
  const inline=cell.children.filter(n=>n.tagName!=='DETAILS').map(n=>n.textContent).join(' ');
  assert(!inline.includes('alpha /'));
  assert(!cell.children[0].textContent.includes('正常采集间隔'));
  const accountData={...cycleAccount,quota_updates:[{...usageOwner,...changed},otherOwner]};
  const opened=sourceFacts(cell,[accountData,{...accountData,account_id:'other',quota_updates:[]}]);
  assert(sourceFacts(cell,[accountData,accountData]).includes('未找到唯一'));
  assert(opened.includes((changed.native ? 'alpha / 原生 Codex · ' : 'alpha / work · ')+expected));
  assert(!inline.includes('beta / work'));
  assert(opened.includes('beta / work · 读数已覆盖最近使用'));
  assert(cell.children[0].textContent.includes('来源机器：beta'));
  if(changed.eligibility_error) assert(opened.includes(changed.eligibility_error));
  for(const text of ['该来源上次有效读数','正常采集间隔 30 分钟','legacy 未提供本轮按使用更新的范围']) assert(opened.includes(text),text);
}
for(const [use,visible] of [['2026-10-16T11:59:00Z',true],['invalid',false],['2026-10-17T00:00:00Z',false]]){
  const sample={...cycleAccount,quota_updates:[{...usageOwner,disabled:false,last_used_at:use}]};
  ui.renderQuotaAccounts({codex:{accounts:[sample]}});
  const cell=field(table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='used'),'配额更新');
  assert.equal(cell.children[0].textContent.includes('最近记录的使用时间'),visible);
}
for(const stale of [true,false]) {
  ui.renderQuotaAccounts({codex:{accounts:[cycleAccount]}},{sync:{machines:[
    {name:"alpha",stale,generated_at:"2026-10-16T11:59:00Z"}]}});
  const cell=field(table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='used'),'配额更新');
  assert.equal(cell.textContent.includes("同步待核实"),stale);
  assert(cell.children[0].textContent.includes("alpha 采集时间"));
  const details=sourceFacts(cell,[cycleAccount],{machines:[{name:'alpha',stale}]});
  assert.equal(details.includes("来源机器同步待核实"),stale);
}
{
  const panel=node("section"), reason="network ".repeat(10)+"x".repeat(4000);
  const held={...usageOwner,disabled:false,query_state:"paused",eligible:false,reason};
  ui.appendQuotaSourceFacts(panel,ui.QUOTA_PROVIDERS.find(p=>p.key==="codex"),{...cycleAccount,quota_updates:[held]});
  const visible=panel.children.filter(n=>n.tagName!=="DETAILS").map(n=>n.textContent).join(" ");
  assert(visible.includes("按恢复卡处理") && !visible.includes(reason));
  const more=panel.children.find(n=>n.tagName==="DETAILS");
  assert(more && !more.open && more.textContent.includes(reason));
}
{
  const historical={...account("history"),presence:"remembered",updated_at:"2026-01-01T00:00:00Z"};
  ui.renderQuotaAccounts({codex:{accounts:[cycleAccount]},claude:{accounts:[historical]}},
    {sync:{machines:[{name:"legacy",stale:true}]}});
  assert(table.textContent.includes("legacy 同步待核实"));
  ui.removeRenderedAccount("claude","history",historical.updated_at);
  assert(!ui.quotaSnapshot().claude.accounts.length && table.textContent.includes("legacy 同步待核实"));
  ui.renderQuotaAccounts({codex:{accounts:[cycleAccount]}},{sync:{machines:[{name:"legacy",stale:false}]}});
  assert(!table.textContent.includes("legacy 同步待核实"));
}
const checkedAt='2026-10-16T11:57:00.123450Z';
for (const [readAt,checked,change,hasLater] of [
  ['2026-10-16T11:57:00.123451Z',checkedAt,{},true],
  [checkedAt,checkedAt,{},false],
  ['2026-10-16T11:50:00Z',checkedAt,{},false],
  ['2026-10-16T11:58:00Z',null,{},false],
  ['2026-10-16T11:58:00Z',checkedAt,{quota_status:'historical'},false],
  ['2026-10-16T11:58:00Z',checkedAt,{unverified_session:true,quota_observation:null},false],
  ['2026-10-16T11:58:00Z',checkedAt,{updated_at:'2026-10-16T11:59:00Z'},false],
  ['2026-10-17T11:58:00Z',checkedAt,{},false],
]) {
  const reason='出口检查的有效期已过，本批自动查询已停止。';
  const skip={...usageOwner,query_state:'skipped',skip_checked_at:checked,reason};
  const row={...cycleAccount,updated_at:readAt,quota_observation:{source:'active_query',observed_at:readAt},
    quota_updates:[skip,otherOwner],...change};
  ui.renderQuotaAccounts({codex:{accounts:[row]}});
  const cell=field(table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='used'),'配额更新');
  const visible=cell.children.filter(n=>n.tagName!=='DETAILS').map(n=>n.textContent).join(' ');
  const diagnostic=sourceFacts(cell,[row]);
  assert(!visible.includes(reason),visible);
  assert(diagnostic.includes(reason),diagnostic);
  assert.equal(diagnostic.includes('账号此后已有新读数'),hasLater,diagnostic);
  assert.equal(diagnostic.includes('等待本来源下轮复查'),!hasLater,diagnostic);
}
const inactive={...usageOwner,eligible:false,usage_pending:false,query_state:'skipped',
  skip_checked_at:'2026-10-16T11:00:00Z',reason:'本机上次出口握手失败'};
for (const [change,expected] of [
  [{update_reason:'peer_covered',peer_coverage:coverage},'本轮共用其他机器的同账号读数'],
  [{update_reason:'peer_covered',peer_coverage:coverage,last_used_at:'2026-10-16T11:59:00.000001Z'},'读数覆盖待复核'],
  [{update_reason:'peer_covered',peer_coverage:coverage,coverage_required_after:'bad'},'读数覆盖待复核'],
  [{update_reason:'peer_covered',peer_coverage:{...coverage,valid_until:fixedNow/1000}},'读数覆盖待复核'],
  [{update_reason:'peer_covered',peer_coverage:{...coverage,observed_at:fixedNow/1000+1}},'读数覆盖待复核'],
  [{update_reason:'peer_covered',peer_coverage:coverage,query_state:'paused'},'本机采集受暂停保护'],
  [{native:true,update_reason:'native_idle'},'本机暂无待更新的使用，新使用后再查'],
  [{native:true,update_reason:'native_unverified',usage_error:'归属无法核实'},'本机使用记录未核实'],
  [{native:true,eligible:true,update_reason:'after_use'},'上次跳过，等待本来源下轮复查'],
]) {
  ui.renderQuotaAccounts({codex:{accounts:[{...cycleAccount,quota_updates:[{...inactive,...change}]}]}});
  const cell=field(table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='used'),'配额更新');
  const visible=cell.children.filter(n=>n.tagName!=='DETAILS').map(n=>n.textContent).join(' ');
  assert(!visible.includes(expected),visible);
  const source=sourceFacts(cell,[{...cycleAccount,quota_updates:[{...inactive,...change}]}]);
  assert(source.includes(expected),expected);
  assert(source.includes(inactive.reason));
}
'''
        notices = clock + sources + r'''
// Due times belong to the machine and account; observations belong to the displayed member.
ui.resetQuotaReadings();
const originalRead='2026-10-16T10:30:00Z';
const dueOwner={...usageOwner,disabled:false,native:false,observed_at:originalRead,
  update_reason:'after_use',query_state:'succeeded',attempted_at:'2026-10-16T11:30:00Z'};
function updateView(update={}, changes={}, siblings=[]) {
  const sample={...account('cycle'),updated_at:originalRead,...changes,quota_updates:[{...dueOwner,...update},...siblings]};
  sample.quota_observation={source:'active_query',observed_at:sample.updated_at};
  ui.renderQuotaAccounts({codex:{accounts:[sample]}});
  const rendered=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='cycle');
  const cell=field(rendered,'配额更新');
  return {row:rendered.textContent, inline:cell.children.slice(1).map(n=>n.textContent).join(' '),detail:cell.children[0].textContent,
    source:sample.presence==='remembered' ? '' : sourceFacts(cell,[sample]),summary:cell.children[0].children[0].textContent};
}
const recent={attempted_at:'2026-10-16T11:50:00Z'};
const waitingRead={updated_at:'2026-10-16T11:50:04Z'};
const freshPeer={updated_at:selectedRead,reading_from:'beta',machines:['alpha','beta']};
'''
        check("an earlier recheck does not explain a new interruption", notices + r'''
const skip={query_state:'skipped',skip_checked_at:'2026-10-16T11:50:00Z',
  refresh_skip:{reason:'route_changed',guard_reason:'automatic_route_changed',dispatch:'unknown',
    reader_stage:'after_start',network_change:'address'}};
const previous={triggered_at:'2026-10-16T10:20:00Z',checked_at:originalRead,
  outcome:'admitted',network_change:'proxy',observed_at:originalRead};
const interrupted=updateView({...skip,egress_recheck:previous});
assert.match(interrupted.inline,/网络配置变更，本轮未更新/);
assert.match(interrupted.source,/查询进程启动后.*不提前重发.*历史复查.*代理设置.*出口复查通过.*已取得新额度读数/s);
assert.doesNotMatch(interrupted.inline,/复查通过|待自动复查/);
const again=updateView({...skip,egress_recheck:{...previous,checked_at:skip.skip_checked_at,outcome:'route_changed'}});
assert.match(again.inline,/复查时网络配置再次变更/);
assert.doesNotMatch(again.source,/历史复查/);
const legacy=updateView({...skip,refresh_skip:{...skip.refresh_skip,reader_stage:undefined}});
assert.match(legacy.source,/无法确认该账号是否已发出查询/);
assert.doesNotMatch(legacy.source,/查询进程启动后/);
''')
        check("overdue reading", notices + r'''
const overdue=updateView();
assert.equal(overdue.inline,'');
assert.match(overdue.detail,/起可再次查询.*查看机器采集详情/);
assert.match(overdue.source,/上报时间未核实.*当前记录尚未显示到点后的查询结果/);
assert.match(overdue.detail,/最近查询尝试/);
assert(overdue.detail.includes(ui.formatDate(dueOwner.attempted_at)));
assert.equal(overdue.summary,'上次读数 '+ui.quotaObservationAge(originalRead));
assert.equal(updateView({...recent,interval_seconds:300}).inline,'');
''')
        check("routine waits with and without a peer", notices + r'''
for (const siblings of [[],[otherOwner]]) {
  const waiting=updateView(recent,waitingRead,siblings);
  assert.equal(waiting.inline,'');
  assert.match(waiting.detail,/同机查询间隔未到期/);
  assert(waiting.detail.includes(ui.formatDate('2026-10-16T12:20:00Z')));
  assert.match(waiting.source,/同机查询间隔未到期/);
}
''')
        native_source = notices + r'''
// The same member can appear as both native and managed on one machine.
const native={...dueOwner,...recent,profile:null,native:true,follow_used:false,update_reason:'native_schedule',
  usage_pending:null,last_used_at:null,observed_at:waitingRead.updated_at};
'''
        check("native and managed readings on one machine", native_source + r'''
const dual=updateView(recent,waitingRead,[native]);
assert.equal(dual.inline,'');
assert.equal(dual.detail.split('最近查询尝试').length,2);
assert.equal(updateView(recent,waitingRead,[{...native,attempted_at:selectedRead}]).detail.split('最近查询尝试').length,3);
assert.match(dual.detail,/同机查询间隔未到期/);
assert.match(dual.source,/原生 Codex 按正常周期更新/);
assert.doesNotMatch(dual.detail+dual.source,/下次查询时间未核实/);
''')
        check("native reading after use", native_source + r'''
const nativeUse=updateView({...native,follow_used:true,usage_pending:true,last_used_at:usageOwner.last_used_at,
  update_reason:'after_use'},waitingRead);
assert.equal(nativeUse.inline,'');
assert.match(nativeUse.detail,/最近查询尝试/);
assert.doesNotMatch(nativeUse.detail,/同机查询间隔/);
''')
        check("expired native reading", native_source + r'''
const expiredNative=updateView({...native,observed_at:originalRead,attempted_at:originalRead});
assert.equal(expiredNative.inline,'');
assert.match(expiredNative.source,/读数已超过采集周期/);
assert.doesNotMatch(expiredNative.inline,/已到期|更新时间待核实/);
assert.doesNotMatch(expiredNative.source,/原生 Codex 按正常周期更新/);
assert.doesNotMatch(expiredNative.source,/原生 Codex · 原生 Codex/);
''')
        check("idle, incomplete and failed native checks", native_source + r'''
assert.equal(updateView({...native,follow_used:true,eligible:false,update_reason:'native_idle'}).inline,'');
for (const incomplete of [{attempted_at:null},{observed_at:null},{observed_at:originalRead},
    {observed_at:'2026-10-16T11:50:04'},{interval_seconds:null},{attempted_at:'2027-01-01T00:00:00Z'}]) {
  assert.match(updateView(recent,waitingRead,[{...native,...incomplete}]).inline,/更新时间待核实/);
}
assert.match(updateView({...recent,attempted_at:null},waitingRead).inline,/更新时间待核实/);
assert.match(updateView(recent,waitingRead,[{...native,query_state:'failed',attempted_at:selectedRead}]).inline,/上次查询未完成/);
''')
        check("one notice for use after the displayed reading", notices + r'''
const stillWaiting=updateView(recent,waitingRead);
assert.equal(stillWaiting.source.split('有新使用，余量可能已变').length-1,1,'show 有新使用，余量可能已变 once');
''')
        check("use covered by a newer peer reading", notices + r'''
const coveredUse=updateView(recent,{updated_at:selectedRead,reading_from:'beta',machines:['alpha','beta']},[otherOwner]);
assert.match(coveredUse.source,/alpha .*账号读数已覆盖最近使用/);
assert.doesNotMatch(coveredUse.source,/有新使用，余量可能已变|待正常周期更新/);
for (const eligible of [true,false]) {
  const resolved=updateView({...recent,eligible,follow_used:false},freshPeer,[{...otherOwner,usage_error:'无法核实 beta'}]);
  assert.match(resolved.source,/alpha .*账号读数已覆盖最近使用/);
  assert.match(resolved.source,/无法核实 beta/);
  assert.doesNotMatch(resolved.source,/有新使用，余量可能已变|使用后的读数待更新|自动刷新设置中/);
}
assert.doesNotMatch(coveredUse.source,/同账号读数已覆盖/);
''')
        check("out-of-order readings and local check outcomes", notices + r'''
for (const [query_state,outcome] of [['failed','最近采集未取得新读数'],['pending','待后续采集接续']]) {
  const coveredAttempt=updateView({...recent,query_state,last_used_at:'2026-10-16T11:57:00Z',
    attempted_at:'2026-10-16T11:57:30Z'},freshPeer,[otherOwner]);
  assert(coveredAttempt.source.includes(outcome));
  assert.match(coveredAttempt.source,/beta 的同账号读数已覆盖/);
}
assert.match(updateView({...recent,last_used_at:'2026-10-16T11:58:00.000001Z'}, {updated_at:selectedRead}).source,/有新使用/);
assert.match(updateView({...recent,query_state:'failed',attempted_at:'2026-10-16T11:59:00Z'}, {updated_at:selectedRead}).source,/最近采集未取得新读数/);
''')
        check("same-machine profiles share the query interval", notices + r'''
const shared=updateView({}, {}, [{...dueOwner,...recent,profile:'other',eligible:false}]);
assert.equal(shared.inline,'');
assert.match(shared.detail,/同机查询间隔未到期/);
''')
        check("mixed sources with one overdue and one waiting", notices + r'''
const mixed=updateView({}, {machines:['alpha','beta']}, [{...dueOwner,...recent,machine:'beta'}]);
assert.equal(mixed.inline,'');
assert.match(mixed.detail,/alpha.*起可再次查询/);
assert.match(mixed.detail,/beta.*同机查询间隔未到期/);
''')
        check("failed or pending queries", notices + r'''
assert.match(updateView({...recent,query_state:'failed'}, {updated_at:'2026-10-16T11:48:00Z'}).inline,/上次查询未完成/);
assert.equal(updateView({...recent,query_state:'failed'}, {updated_at:selectedRead}).inline,'');
assert.match(updateView({query_state:'pending'}).inline,/本轮尚未查询/);
const coveredBatch=updateView({query_state:'pending'}, {updated_at:selectedRead,machines:['alpha','beta'],reading_from:'beta'});
assert.equal(coveredBatch.inline,'');
assert.match(coveredBatch.source,/待后续采集接续/);
assert.doesNotMatch(updateView({usage_pending:false,update_reason:'running',coding_tasks:1},
  {updated_at:selectedRead}).inline,/已到期|未到期/);
''')
        check("overdue reset and ineligible sources", notices + r'''
const reset=updateView({update_reason:'window_reset',last_used_at:'2026-10-16T10:00:00Z'},
  {five_hour_resets_at:pastReset});
assert.match(reset.source,/已到配额窗口重置时间/);
assert.match(reset.row,/重置后待更新/);
for (const change of [{attempted_at:null},{attempted_at:'bad'},{attempted_at:'2027-01-01T00:00:00Z'},
  {interval_seconds:null},{native:true,profile:null},{disabled:true},{eligible:false}]) {
  assert.doesNotMatch(updateView(change).inline,/已到期|未到期/);
}
assert.doesNotMatch(updateView({}, {operator_disabled:true}).inline,/已到期|未到期/);
assert.doesNotMatch(updateView({}, {presence:'remembered'}).inline,/已到期|未到期/);
''')
        skipped = notices + r'''
const previousSkip={query_state:'skipped',skip_checked_at:'2026-10-16T11:25:00Z',
  attempted_at:null,last_used_at:'2026-10-16T11:36:00Z',coding_tasks:0,fixed:false};
const newerPeer={...freshPeer,updated_at:'2026-10-16T11:28:00Z'};
'''
        check("waiting after a previous skip", skipped + r'''
assert.equal(updateView({...previousSkip,interval_seconds:3600},newerPeer).inline,'');
''')
        check("overdue after a previous skip", skipped + r'''
const missed=updateView(previousSkip,newerPeer);
assert.equal(missed.inline,'');
assert.match(missed.detail,/起可再次查询/);
assert.doesNotMatch(missed.inline,/跳过/);
''')
        check("current and periodic skips", notices + r'''
const stopped=updateView({query_state:'skipped',skip_checked_at:selectedRead,reason:'fixture 出口变化'});
assert.match(stopped.inline,/出口检查.*跳过/);
assert.doesNotMatch(stopped.inline,/已到期|未到期/);
assert.match(stopped.source,/fixture 出口变化/);
const staleSkip={coding_tasks:1, query_state:'skipped', last_used_at:'2026-10-16T09:00:00Z',
  usage_pending:false, skip_checked_at:selectedRead, reason:'fixture 出口变化'};
const periodicSkip=updateView(staleSkip);
assert.doesNotMatch(periodicSkip.inline,/读数已超过采集周期/);
assert.match(periodicSkip.inline,/跳过/);
assert.match(periodicSkip.source,/读数已超过采集周期/);
assert.match(periodicSkip.source,/同机查询间隔未到期/);
assert.doesNotMatch(updateView(staleSkip,{updated_at:selectedRead}).inline,/读数已超过采集周期/);
assert(stopped.source.includes(ui.formatDate(selectedRead)));
''')
        check("shared machine pause and peer coverage", notices + r'''
const sharedHold={machine:'alpha',active:null,observed_at:selectedRead,pause:{id:'shared',failure:{account_fingerprint:'bound'}},
  account:{account_id:'different',account_label:'different@example.test'}};
ui.updateQuotaMachineState('alpha',sharedHold);
const blocked=updateView();
assert.match(blocked.inline,/alpha.*暂停/);
assert.match(blocked.detail,/暂停记录关联其他账号/);
assert.doesNotMatch(blocked.inline,/查看恢复|未到期/);
const peer={machines:['alpha','beta'],reading_from:'beta',updated_at:selectedRead};
const fromPeer=updateView({query_state:'paused'},peer);
assert.match(fromPeer.inline,/其他机器.*覆盖.*alpha.*暂停/);
assert.doesNotMatch(fromPeer.inline,/未取得读数|查看恢复/);
assert.match(updateView({eligible:false,update_reason:'peer_covered',peer_coverage:coverage},peer).inline,/其他机器.*覆盖.*alpha.*暂停/);
for(const changes of [{five_hour_resets_at:pastReset},{seven_day_resets_at:null},{reading_from:'alpha'},
  {updated_at:originalRead},{quota_status:'historical'}]) {
  assert.doesNotMatch(updateView({query_state:'paused'},{...peer,...changes}).inline,/其他机器.*覆盖/);
}
ui.updateQuotaMachineState('alpha',{...sharedHold,pause:null});
const released=updateView({...recent,query_state:'paused'},peer);
assert.doesNotMatch(released.inline,/暂停/);
assert.match(released.source,/最近采集受暂停保护/);
assert.doesNotMatch(released.source,/再按恢复卡处理/);
''')
        check("legacy skip without a check time", notices + r'''
for (const last_used_at of [null,'2026-10-16T11:59:00Z']) {
  const undated=updateView({query_state:'skipped',skip_checked_at:null,attempted_at:null,last_used_at},freshPeer);
  assert.equal(undated.inline,'');
  assert.match(undated.source,/上次跳过/);
}
assert.doesNotMatch(updateView({query_state:'skipped',skip_checked_at:null},freshPeer).inline,/跳过/);
''')
        script += r'''
ui.resetQuotaReadings();
for (const [change, expected, absent] of [
  [{}, '', '均有余量'],
  [{quota_usage_denied:false},'', '允许'],
  [{quota_usage_denied:true},'使用受限','均有余量'],
  [{quota_usage_denied:true,seven_day_used_pct:100},'', '受限'],
  [{spend_control_reached:true,seven_day_used_pct:100},'使用受限','均有余量'],
  [{five_hour_used_pct:null}, '', '整体待核'],
  [{seven_day_used_pct:100,five_hour_used_pct:null},'','耗尽'],
  [{five_hour_used_pct:99.9,seven_day_used_pct:null},'','已用尽'],
  [{seven_day_resets_at:pastReset},'', '已用尽'],
  [{updated_at:'2026-10-15T10:00:00Z',quota_updates:[]},'', '均有余量'],
  [{quota_updates:[{...usageOwner,last_used_at:'2026-10-16T11:59:00Z'}]},'','使用后的余量待更新'],
  [{quota_updates:[{...usageOwner,coverage_required_after:'2026-10-16T11:59:00Z'}]},'','使用后的余量待更新'],
  [{quota_updates:[{...usageOwner,coding_tasks:1}]},'','余量可能已变化'],
  [{quota_updates:[{...usageOwner,usage_error:'fixture',last_used_at:null}]},'使用记录未核实','使用后的余量待更新'],
  [{account_label:null},'当前配额待核实','均有余量'],
  [{quota_observation:null},'当前配额待核实','均有余量'],
  [{updated_at:'2026-10-17T11:58:00Z'},'当前配额待核实','均有余量'],
]) {
  const row={...account('assessment'), reading_from:'fresh', updated_at:selectedRead,
    machines:['fresh','skipped'], five_hour_used_pct:20, seven_day_used_pct:35,
    quota_updates:[{...usageOwner,machine:'skipped',query_state:'skipped'}], ...change};
  if (row.quota_observation) row.quota_observation = {...row.quota_observation,observed_at:row.updated_at};
  ui.renderQuotaAccounts({codex:{accounts:[row]}});
  const rendered=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='assessment');
  const verdict=descendants(rendered.cells[0]).find(node=>node.className.includes('quota-assessment'))?.textContent || '';
  assert(verdict.includes(expected) && !verdict.includes(absent), verdict);
  if (change.quota_updates?.[0]?.last_used_at && !change.quota_updates[0].usage_error) {
    assert.equal(verdict,'');
    assert(field(rendered,'7 天余量').textContent.includes('65%'));
    assert.equal(field(rendered,'配额更新').children[0].children[0].textContent,'上次读数 '+ui.quotaObservationAge(selectedRead));
  }
  if (change.five_hour_used_pct===99.9) assert(field(rendered,'5 小时余量').textContent.includes('不足 1%'));
}
for (const [used,label,exact] of [
  [10.25,'89.75%','89.75%'], [99.9999,'不足 1%','0.0001%'],
  [1e-11,'超过 99%','99.99999999999%'], [63.1234,'约 37%','36.8766%'],
  [0,'100%','100%'], [100,'0%','0%'],
]) {
  const row={...account('precision'),five_hour_used_pct:used};
  ui.renderQuotaAccounts({codex:{accounts:[row]}});
  const rendered=table.tBodies.flatMap(b=>b.children).find(r=>r.dataset.accountId==='precision');
  assert.equal(field(rendered,'5 小时余量').children[0].textContent,label);
  const balance=field(rendered,'5 小时余量');
  assert(balance.children[1].textContent.includes('余量 '+exact+' · 已用 '+used+'%'));
  assert.equal(balance.children[2].attributes['aria-valuenow'],String(Number(exact.slice(0,-1))));
  assert.equal(balance.children[2].attributes['aria-label'],'余量');
}
'''
        check("one diagnostic link for the failed member", clock + r'''
// A failed read for the same member stays actionable even on an older snapshot
// with no scheduling record. A failure from another member must stay scoped.
for (const failedMember of ['missing','neighbour']) {
  const member={...account('missing'), five_hour_used_pct:null, seven_day_used_pct:null};
  ui.renderQuotaAccounts({codex:{accounts:[member],refresh_errors:[{machine:'alpha',account_id:'missing',
    account_label:failedMember+'@example.test',query_state:'failed',reason:'fixture read error'}]}});
  const memberRow=table.tBodies.flatMap(body=>body.children).find(row=>row.dataset.accountId==='missing');
  const cell=field(memberRow,'配额更新');
  const links=descendants(cell).filter(n=>n.tagName==='A' && n.href?.includes('#quota-source='));
  assert.equal(links.length,1,'one member diagnostic link across the row and its details');
  assert.equal(cell.children.includes(links[0]),failedMember==='missing');
}
''')
        script += r'''
Date.now=realNow;
const original=JSON.stringify(data);
const rows=()=>table.tBodies.flatMap(b=>b.children).filter(r=>r.dataset.accountId);
const count=()=>nodes['#quota-match-count'].textContent;
const search=(s)=>{nodes['#quota-search'].value=s;nodes['#quota-search'].listeners.input();};
// Identity stays concise while profile search and reading provenance remain available.
for (const [source, label] of [['codex_session','会话日志'], ['active_query','主动查询'], [null,'旧记录未注明']]) {
  const sample={...account('member'),account_profile:'work-profile',quota_observation:source==='codex_session' ? sessionEvidence('member') : {source}};
  const before=JSON.stringify(sample);
  ui.renderQuotaAccounts({codex:{accounts:[sample]}});
  assert.equal(descendants(rows()[0].cells[0]).find(n=>n.className==='quota-account-label').textContent,'member@example.test');
  assert(field(rows()[0],'配额更新').textContent.includes(source ? '读数来源：'+label : '旧记录未注明可核实的账号来源'));
  assert(!field(rows()[0],'配额更新').textContent.includes('配置名：work-profile'));
  search('work-profile');
  assert.equal(rows().length,1,'profile remains searchable independently of account label');
  search('absent-profile');
  assert.equal(rows().length,0);
  search('');
  assert.equal(JSON.stringify(sample),before);
}
// A completed Web action must replace an older reading for this member only.
const past=account('shared','known','remembered');
past.machines=[]; past.reading_from=null;
past.account_label='one@example.test'; past.seven_day_used_pct=91; past.seven_day_resets_at=1;
past.quota_observation={source:'codex_session',observed_at:past.updated_at,managed_account:{account_id:past.account_id,email:past.account_label,private_since:'2025-01-01T00:00:00Z'}};
const ownQuery={source:'active_query',observed_at:past.updated_at};
const other={...past,account_label:'two@example.test',quota_observation:ownQuery};
const otherWorkspace={...past,account_id:'other-workspace',quota_observation:ownQuery};
const projection={codex:{accounts:[past,other,otherWorkspace],refresh_errors:[{machine:'alpha',reason:'fixture collection failure'}]}};
const frozen=JSON.stringify(projection);
const observed=new Date().toISOString(), future=Math.floor(Date.now()/1000)+6*86400;
const action={account_id:'shared',email:'ONE@example.test',operation:{after:{observed_at:observed,seven_day_used_pct:3,seven_day_resets_at:future}}};
ui.renderQuotaAccounts(projection);
ui.updateCodexQuotaReadings?.([action]);
assert(field(rows()[0],'7 天重置').textContent.includes('6 天后重置'), 'fresh action reset must reach quota table');
assert(field(rows()[0],'7 天余量').textContent.includes('97%'));
const originalRow=rows()[0];
ui.updateCodexQuotaReadings([{...action,busy:true,operation:{...action.operation,stage:'login'}}]);
assert(rows().includes(originalRow),'unchanged readings must preserve table rows during progress polling');
assert(field(rows()[0],'配额更新').textContent.includes('读数来源：账号操作中的配额查询'));
assert(!rows()[0].cells[0].textContent.includes('本页查询'));
assert(!rows()[0].cells[0].textContent.includes('最后观测值，不代表当前状态'), 'fresh action reading must not be labelled as a machine-history reading');
assert(!field(rows()[0],'套餐').textContent.includes('机器记录'));
const observationDetails=descendants(field(rows()[0],'配额更新')).find(n=>n.tagName==='DETAILS');
assert(observationDetails.textContent.includes('读数来源：账号操作中的配额查询'));
assert(!observationDetails.textContent.includes('读数来源：会话日志'));
assert(!observationDetails.textContent.includes('套餐来源未记录'));
assert.equal(field(rows()[0],'机器').textContent,'—');
assert(observationDetails.textContent.includes('当前未在已纳入的机器上使用'));
assert(observationDetails.textContent.includes('独立保存的登录状态见账号操作'));
assert(!field(rows()[0],'配额更新').children.filter(n=>n.tagName!=='DETAILS').some(n=>n.textContent.includes('查询')),
  'query provenance stays in details, not a repeated row note');
assert(!field(rows()[0],'服务商').textContent.includes('历史'),'provider cell describes only provider');
assert(!field(rows()[0],'配额更新').textContent.includes('读数较旧'));
Date.now=()=>Date.parse(observed)+3*86400000;
ui.renderQuotaAccounts(projection);
assert(!field(rows()[0],'配额更新').textContent.includes('读数较旧'));
assert(descendants(field(rows()[0],'配额更新')).some(n=>n.tagName==='SUMMARY'&&n.textContent.includes('天前')), 'observation age remains visible');
Date.now=realNow;
ui.renderQuotaAccounts(projection);
assert.equal(rows()[0].dataset.observedAt,past.updated_at,'deletion CAS stays on machine observation');
assert(field(rows()[1],'7 天余量').textContent.includes('9%'),'same workspace different member stays separate');
assert(field(rows()[2],'7 天余量').textContent.includes('9%'),'same email different workspace stays separate');
assert(field(rows()[1],'7 天重置').textContent.includes('上次重置时间已过'));
assert.equal(JSON.stringify(projection),frozen,'projection must not mutate machine input');
assert(!table.textContent.includes('fixture collection failure'));
delete nodes['#quota-explorer'];
ui.renderQuotaAccounts(projection);
assert(table.textContent.includes('fixture collection failure'), 'historical diagnostics remain on Collection');
nodes['#quota-explorer']=explorer;
// A newer machine observation and an equal timestamp both beat Web observations.
for (const newer of [observed,'2099-01-01T00:00:00Z']) {
  ui.renderQuotaAccounts({codex:{accounts:[{...past,updated_at:newer,seven_day_used_pct:42}]}});
  assert(field(rows()[0],'7 天余量').textContent.includes('58%'));
  assert(!field(rows()[0],'配额更新').textContent.includes('读数来源：账号操作中的配额查询'));
  assert(!field(rows()[0],'配额更新').textContent.includes('历史读数，不代表当前状态'));
  assert(descendants(field(rows()[0],'配额更新')).some(n=>n.tagName==='DETAILS'&&n.textContent.includes('历史保存未保留来源机器')));
  assert(field(rows()[0],'配额更新').textContent.includes('当前未在已纳入的机器上使用'));
}
ui.renderQuotaAccounts(projection);
ui.updateCodexQuotaReadings([ {...action,operation:{after:{observed_at:'invalid',seven_day_used_pct:8}},batch_result:action.operation} ]);
assert(field(rows()[0],'7 天余量').textContent.includes('97%'),'retained batch observation survives an unreadable current observation');
ui.updateCodexQuotaReadings([{...action,last_quota:action.operation.after,operation:{stage:'failed',quota_status:'not_read'}}]);
assert(field(rows()[0],'7 天余量').textContent.includes('97%'),'failed refresh must retain successful post-send reading');
assert(field(rows()[0],'配额更新').textContent.includes('读数来源：账号操作中的配额查询'));
assert.equal(ui.latestCodexQuotaReading({last_quota:action.operation.after}),action.operation.after,'cards share retained quota selection');
const matchedRow=()=>rows().find(row=>row.dataset.accountId==='shared' && row.dataset.accountLabel===JSON.stringify('one@example.test'));
const before={observed_at:new Date(Date.parse(observed)+1000).toISOString(),seven_day_used_pct:100,seven_day_resets_at:null};
for (const source of ['operation','batch_result']) {
  const candidate={...action,last_quota:action.operation.after,[source]:{stage:'failed',before}};
  ui.updateCodexQuotaReadings([candidate]);
  assert.equal(ui.latestCodexQuotaReading(candidate),before,'cards select newer before observation');
  assert.equal(field(matchedRow(),'7 天余量').children[0].textContent,'0%','before reaches the selected member');
  assert(field(matchedRow(),'7 天重置').textContent.includes('重置时间未知'),'new null reset is preserved');
}
ui.updateCodexQuotaReadings([ {...action,operation:{after:{observed_at:observed,seven_day_used_pct:null,seven_day_resets_at:null}}} ]);
assert.equal(field(matchedRow(),'7 天余量').textContent,'未知');
assert.equal(field(matchedRow(),'7 天余量').children[0].attributes['aria-label'],'余量未知');
assert.equal(descendants(matchedRow()).filter(n=>n.className.includes('quota-account-observation')).length,0);
assert(field(matchedRow(),'配额更新').textContent.includes(ui.formatDate(observed)), 'exact observation time is available in update details');
assert(!field(matchedRow(),'7 天余量').textContent.includes('9%'),'unknown new reading never borrows old percentage');
ui.updateCodexQuotaReadings([]);
assert(field(matchedRow(),'7 天余量').textContent.includes('9%'),'page cleanup can clear observations');
descendants(table).find(n=>n.className.includes('quota-past-toggle')).click();
assert(!document.querySelector('#quota-past-accounts').hidden);
ui.updateCodexQuotaReadings([action]);
assert(!document.querySelector('#quota-past-accounts').hidden,'new action observation preserves historical disclosure');
descendants(table).find(n=>n.className.includes('quota-past-toggle')).click();
ui.updateCodexQuotaReadings([]);
ui.renderQuotaAccounts(data);
assert.equal(count(),'当前 2 个 · 历史 1 个');
assert(!table.tBodies.some(b=>b.className==='quota-unknown')); assert(nodes['#quota-machine-records'].textContent.includes('old-b'));
assert(table.tBodies.find(b=>b.className==='quota-history').hidden);
buttons[2].click();
assert.equal(rows().length,1); assert.equal(rows()[0].dataset.accountId,'bob');
assert(!table.textContent.includes('fixture failure')); assert(nodes['#quota-signed-out'].hidden, 'unrelated signed-out machines belong in diagnostics');
assert(!table.textContent.includes('账号操作')); assert(!table.textContent.includes('查询配额')); assert(table.textContent.includes('63%'));
ui.renderQuotaAccounts(data); assert.equal(rows().length,1); assert.equal(buttons[2].attributes['aria-pressed'],'true');
search('nobody'); assert(table.textContent.includes('没有匹配的账号')); assert(!table.textContent.includes('fixture failure'));
nodes['#quota-clear'].click(); assert.equal(nodes['#quota-search'].value,''); assert.equal(count(),'当前 2 个 · 历史 1 个');
search('PRO alice'); assert.equal(rows().length,1); assert.equal(rows()[0].dataset.accountId,'alice');
search('old-b'); assert.equal(count(),'当前 0 个 · 历史 0 个'); assert(nodes['#quota-machine-records'].textContent.includes('old-b'));
search('past'); assert.equal(count(),'当前 0 个 · 历史 1 个'); assert(table.textContent.includes('移除')); assert.strictEqual(ui.quotaSnapshot(),data);
// The delete request can finish after the user hides its row with a filter.
search('bob'); assert.equal(rows().length,1);
nodes['#quota-window'].value='seven_day'; nodes['#quota-window'].listeners.change();
nodes['#quota-sort'].value='remaining_desc'; nodes['#quota-sort'].listeners.change();
assert.equal(nodes['#quota-clear'].hidden,false);
ui.removeRenderedAccount('claude','past','2026-01-01T00:00:00Z');
nodes['#quota-clear'].click(); assert.equal(count(),'当前 2 个 · 历史 0 个'); assert(table.textContent.includes('bob@example.test')); assert(table.textContent.includes('alice@example.test'));
assert.equal(nodes['#quota-window'].value,'seven_day','reset restores the contracted default window');
assert.equal(nodes['#quota-sort'].value,'reset','reset restores the contracted default order');
assert.equal(nodes['#quota-clear'].hidden,true,'no active filter needs no reset action');
assert.equal(JSON.stringify(data),original);
// A client-side route return replaces controls while retaining module state.
search('bob');
nodes['#quota-explorer']=node();
const replacementButtons=['all','claude','codex'].map(p=>{const b=node('button');b.dataset.quotaProvider=p;return b;});
nodes['#quota-explorer'].children=replacementButtons;
nodes['#quota-search']=node(); nodes['#quota-clear']=node();
ui.renderQuotaAccounts(data);
assert.equal(nodes['#quota-search'].value,'bob');
assert.equal(rows().length,1);
replacementButtons[1].click(); assert.equal(rows().length,0);
nodes['#quota-clear'].click(); assert.equal(count(),'当前 2 个 · 历史 1 个');
ui.renderQuotaAccounts({claude:{accounts:[],unavailable_reason:'fixture unavailable'},codex:{accounts:[]}});
assert(table.textContent.includes('fixture unavailable')); assert(!table.textContent.includes('没有匹配'));
replacementButtons[2].click();
assert(table.textContent.includes('fixture unavailable'));
console.log('quota explorer: filters, counters, notices, polling, full snapshot removal, unavailable passed');

// Refresh binds workspace and email, independent of table filters; no management link.
ui.quotaFilter.search=''; ui.quotaFilter.provider='all';
ui.updateCodexQuotaReadings([
 {id:'profile-one',account_id:'one',email:'same@example.test',quota_query_allowed:true},
 {id:'profile-two',account_id:'two',email:'same@example.test',quota_query_allowed:true},
 {id:'profile-wrong-email',account_id:'three',email:'different@example.test',quota_query_allowed:true},
]);
ui.renderQuotaAccounts({codex:{accounts:['one','two','three'].map(id=>({...account(id),account_label:'same@example.test'}))}});
const actionButtons=descendants(table).filter(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额');
assert.equal(actionButtons.length,2,'no action for email mismatch');
assert(!table.textContent.includes('管理账号'));
assert(!table.textContent.includes('查询受限，请查看账号'));
// Pending clicks survive a table rerender and page teardown aborts the operation.
let finishRefresh, refreshCalls=[];
window.AgentMonitor.refreshCodexAccount=(profile,signal)=>{
 refreshCalls.push({profile,signal});
 return new Promise(resolve=>{finishRefresh=resolve;});
};
actionButtons[0].click(); actionButtons[0].click();
assert.equal(refreshCalls.length,1,'a stale button cannot submit twice');
assert.equal(refreshCalls[0].profile.id,'profile-one');
assert(descendants(table).filter(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额')[0].disabled);
const pendingSignal=refreshCalls[0].signal;
const preservedSnapshot=ui.quotaSnapshot();
ui.resetQuotaReadings();
assert(pendingSignal.aborted,'leaving the page cancels the action');
finishRefresh({submitted:false,snapshot:{accounts:[]}});
ui.renderQuotaAccounts(preservedSnapshot);
for (const [sort,hidden] of [['default',true],['remaining',false],['reset',false],['remaining_desc',false],['observed',true]]) {
 ui.quotaFilter.sort=sort;ui.renderQuotaAccounts(ui.quotaSnapshot());
 assert.equal(nodes['#quota-window-control'].hidden,hidden,sort);
}

(async () => {
  // A successful attempt can leave the original observation unchanged.
  Date.now=()=>fixedNow;
  for (const [after,expected] of [
    [null,/未确认新读数/],
    [{observed_at:selectedRead,additional_windows:[{minutes:43200,used_pct:0,resets_at:fixedNow/1000+120}]},/配额已更新/],
    [{observed_at:selectedRead,additional_windows:[{minutes:43200,used_pct:0,resets_at:pastReset}]},/未确认新读数/],
    [{observed_at:'2026-01-01T00:00:00Z',seven_day_used_pct:10},/未确认新读数/],
    [{observed_at:selectedRead,seven_day_used_pct:10,seven_day_resets_at:pastReset},/未确认新读数/],
    [{observed_at:selectedRead,seven_day_used_pct:10},/未确认新读数/],
    [{observed_at:selectedRead,seven_day_used_pct:10,seven_day_resets_at:fixedNow/1000+120,
      five_hour_used_pct:0,five_hour_resets_at:pastReset},/未确认新读数/],
    [{observed_at:selectedRead,seven_day_used_pct:10,seven_day_resets_at:fixedNow/1000+120},/配额已更新/],
  ]) {
    ui.resetQuotaReadings();
    const profile={id:'refresh',account_id:'refresh',email:'refresh@example.test',quota_query_allowed:true};
    ui.updateCodexQuotaReadings([profile]);
    ui.renderQuotaAccounts({codex:{accounts:[account('refresh')]}});
    window.AgentMonitor.refreshCodexAccount=async()=>({submitted:true,operationId:'next',snapshot:{accounts:[{...profile,
      operation:{id:'next',refresh_only:true,stage:'succeeded',after}}]}});
    await descendants(table).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').listeners.click();
    assert.match(table.textContent,expected);
    ui.updateCodexQuotaReadings([{...profile,operation:{id:'other',refresh_only:true,stage:'failed',detail:'other failure'}}]);
    ui.renderQuotaAccounts(ui.quotaSnapshot());
    assert.doesNotMatch(table.textContent,/other failure/);
    assert.match(table.textContent,expected);
    window.AgentMonitor.refreshCodexAccount=async()=>({submitted:true,operationId:'missed',snapshot:{accounts:[{...profile,
      operation:{id:'another',refresh_only:true,stage:'failed',detail:'another failure'}}]}});
    await descendants(table).find(n=>n.tagName==='BUTTON' && n.textContent==='刷新配额').listeners.click();
    assert.match(table.textContent,/未能核实本次结果/);
    assert.doesNotMatch(table.textContent,/another failure|等待读数更新/);
  }
  Date.now=realNow;
  // Two accounts share alpha. Sorting the displayed readings remains available while both local reads settle.
  ui.resetQuotaReadings();
  const first = {...account('first'), machines:['alpha','beta'], seven_day_used_pct:80};
  const second = {...account('second'), machines:['alpha'], seven_day_used_pct:25};
  const snapshot = {codex:{accounts:[first,second]}};
  const replies = new Map();
  global.fetch = (url, options) => {
    assert.equal(options.method, undefined);
    const target = new URL(url, 'http://fixture.test');
    assert.equal(target.pathname, '/api/quota-recovery');
    return new Promise(resolve => replies.set(target.searchParams.get('machine'), value =>
      resolve({ok:true,json:async()=>value})));
  };
  ui.renderQuotaAccounts(snapshot);
  const done = ui.refreshQuotaMachineStates(snapshot);
  assert.match(count(), /正在核对 2 台机器/);
  assert.doesNotMatch(table.textContent, /正在核对|等待核对/);
  headers.find(button => button.dataset.quotaSort === 'usage'
    && button.dataset.quotaWindow === 'seven_day').click();
  assert.deepEqual(rows().map(r => r.dataset.accountId), ['second','first']);
  search('second');
  assert.match(count(), /正在核对 1 台机器/);
  assert(rows()[0].textContent.includes('75%'));
  replies.get('alpha')({machine:'alpha',observed_at:first.updated_at,active:null,
    pause:{id:'still-held',failure:{account_fingerprint:'original'}},
    account:{account_id:'second',account_label:second.account_label}});
  await new Promise(resolve => setImmediate(resolve));
  assert(!count().includes('正在核对'));
  const recovery = r => descendants(r).some(n => n.tagName==='A' && n.href?.endsWith('machine-pause=still-held'));
  assert(recovery(rows()[0]));
  search('');
  assert.match(count(), /正在核对 1 台机器/);
  replies.get('beta')(null);
  await done;
  assert(!count().includes('正在核对'));
  assert.deepEqual(rows().map(r => r.dataset.accountId), ['second','first']);
  assert(recovery(rows()[0]) && !recovery(rows()[1]));
  assert(rows()[1].textContent.includes('beta 暂停状态未核实'));
})().catch(e => {console.error(e);process.exitCode=1;});
'''
        check("filters, source details, polling and removal", script)
