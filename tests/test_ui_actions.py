"""Task transitions with isolated DOM and deferred data; no provider access."""
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ActionTests(unittest.TestCase):
    def test_connect_shares_action_busy_state_and_recovers(self):
        script = r'''
const assert=require('assert');
let finish, renders=0, previews=0;
const notice={textContent:''};
const actions=require('./web/codex-accounts.js').createAccountActions({
 current:()=>true, render:()=>renders++, notice,
 requireDevice:()=>new Promise(resolve=>finish=resolve),
 previewEgress:async()=>previews++, controller:new AbortController(),
});
(async()=>{
 const connection=actions.connect();
 assert.equal(actions.busy,true);
 await actions.preview(); assert.equal(previews,0,'connecting excludes another action');
 finish(); await connection;
 assert.equal(actions.busy,false); assert.equal(renders,2);
 const failed=require('./web/codex-accounts.js').createAccountActions({
  current:()=>true, render(){}, notice, requireDevice:async()=>{throw Error('pairing unavailable');},
 });
 await failed.connect(); assert.equal(failed.busy,false);
 assert.equal(notice.textContent,'pairing unavailable');
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(['node', '-e', script], cwd=ROOT, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_standalone_preview_reports_module_load_failure(self):
        script = r'''
const fs=require('fs'),assert=require('assert');
let renders=0;
const current=()=>true, render=()=>renders++,request=()=>{},controller=new AbortController(),notice={textContent:''};
const requireDevice=async()=>({id:'fixture',capability:'fixture'});
const previewEgress=async()=>{throw Error('fixture module load failure');};
const actions=require('./web/codex-accounts.js').createAccountActions({current,render,request,controller,notice,requireDevice,previewEgress});
(async()=>{await actions.preview();assert(notice.textContent.includes('fixture module load failure'));assert.equal(actions.busy,false);assert.equal(renders,2);})()
.catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(['node', '-e', script], cwd=ROOT, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_only_same_successful_operation_collapses_batch_status(self):
        script = r'''
const fs=require('fs'),assert=require('assert');
const {sameSuccessfulBatchOperation}=require('./web/codex-accounts.js');
const op={id:'send-1',batch_id:'batch-1',stage:'succeeded',message_status:'succeeded',refresh_only:false};
assert.equal(sameSuccessfulBatchOperation(op,{...op}),true);
for(const changed of [{id:'query-2',refresh_only:true},{id:'send-2'},{batch_id:'older-batch'},
 {stage:'partial'},{message_status:'unknown'},{id:undefined}]) {
 assert.equal(sameSuccessfulBatchOperation({...op,...changed},op),false);
}
assert.equal(sameSuccessfulBatchOperation(op,null),false);
assert.equal(sameSuccessfulBatchOperation(null,op),false);
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_operation_details_keep_own_observation_apart_from_latest_quota(self):
        script = r'''
const fs=require('fs'),assert=require('assert');
global.document={readyState:'loading',addEventListener(){}};global.window={};
require("./web/app.js")();
const {operationReading}=require('./web/codex-accounts.js');
const before={observed_at:'2026-10-18T01:00:00Z',seven_day_used_pct:1};
const after={observed_at:'2026-10-18T02:00:00Z',seven_day_used_pct:2};
for(const last of [before,{observed_at:'2026-10-18T03:00:00Z',seven_day_used_pct:54}]) {
 const account={operation:{before,after},last_quota:last};
 assert.strictEqual(operationReading(account),after);
 assert.strictEqual(window.AgentMonitor.latestCodexQuotaReading(account),last===before?after:last);
 delete account.operation.after;
 assert.strictEqual(operationReading(account),before,'failed post-send query retains the successful before observation');
}
assert(fs.readFileSync('web/codex-accounts.js','utf8').includes('本次操作的最近观测'));
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_account_cards_match_overview_by_member_and_workspace(self):
        script = r"""
const assert = require("node:assert/strict");
const quota = require("./web/quota.js")({platform:{}});
const old = {observed_at:"2026-12-03T12:00:00Z", five_hour_used_pct:0, seven_day_used_pct:0};
const a = {id:"a", account_id:"w1", email:"User@example.test", operation:{after:old}};
const b = {...a, id:"b", account_id:"w2"};
const member = {...a, id:"c", email:"second@example.test"};
const first = {account_state:"known", account_id:"w1", account_label:"user@example.test",
  updated_at:"2026-12-08T13:00:00Z", five_hour_used_pct:null, seven_day_used_pct:60,
  quota_observation:{source:"active_query"}};
const second = {...first, account_id:"w2", seven_day_used_pct:69};
const third = {...first, account_label:member.email, seven_day_used_pct:91};
const rows = [third, second, first];
quota.updateCodexQuotaReadings([a,b,member]);
for (const [profile, row] of [[a,first],[b,second],[member,third]]) {
  const card = quota.accountCardQuota(profile, rows);
  assert.equal(card.reading.seven_day_used_pct, quota.quotaDisplayReading({key:"codex"},row).seven_day_used_pct);
  assert.equal(card.reading.five_hour_used_pct, null);
  assert.equal(card.reading.observed_at, first.updated_at);
  assert.equal(card.source, "主动查询");
}
assert.equal(quota.accountCardQuota({...a},rows).reading.seven_day_used_pct,60);
const unbound = {...first, updated_at:null, unverified_session:true, five_hour_used_pct:null,
  seven_day_used_pct:null, quota_observation:{source:"codex_session",observed_at:first.updated_at}};
assert.equal(quota.accountCardQuota(a,[unbound]).reading,old);
assert.match(quota.accountCardQuota(a,[unbound]).note,/归属未核实/);
const legacy = {...first, quota_observation:null};
assert.equal(quota.accountCardQuota(a,[legacy]).reading,old);
assert.equal(quota.quotaDisplayReading({key:"codex"},legacy).seven_day_used_pct,0);
assert.equal(quota.quotaDisplayReading({key:"codex"},unbound).seven_day_used_pct,0);
const tie = {...first,updated_at:old.observed_at,seven_day_used_pct:42};
assert.equal(quota.accountCardQuota(a,[tie]).reading.seven_day_used_pct,42);
for (const mismatch of [null, [], [second,third], [{...first,account_id:null}], [first,first]]) {
  const selected = quota.accountCardQuota(a,mismatch);
  assert.equal(selected.reading,old);
  assert(selected.note);
}
const duplicate = {...a,id:"duplicate",operation:{after:{...old,observed_at:"2026-12-12T12:00:00Z",seven_day_used_pct:88}}};
quota.updateCodexQuotaReadings([a,duplicate]);
assert.match(quota.accountCardQuota(a,rows).note,/唯一/);
assert.equal(quota.quotaDisplayReading({key:"codex"},first).seven_day_used_pct,60);
quota.updateCodexQuotaReadings([duplicate]);
assert.equal(quota.quotaDisplayReading({key:"codex"},first,[first,first]).seven_day_used_pct,60);
assert.equal(quota.accountCardQuota(duplicate,rows).reading.seven_day_used_pct,88);
assert.equal(quota.accountCardQuota(duplicate,rows).source,"账号操作中的配额查询");
const denied = {...duplicate,operation:{after:{...duplicate.operation.after, ordinary_usage_allowed:false,observed_at:new Date().toISOString()}}};
quota.updateCodexQuotaReadings([denied]);
const prior = {...first,updated_at:old.observed_at,quota_observation:{source:"active_query",observed_at:old.observed_at}};
assert.match(quota.accountCardQuota(denied,[prior]).assessment,/使用受限/);
const allowed = {...denied,operation:{after:{...denied.operation.after,ordinary_usage_allowed:true}}};
quota.updateCodexQuotaReadings([allowed]);
assert.doesNotMatch(quota.accountCardQuota(allowed,[{...prior,quota_usage_denied:true}]).assessment,/使用受限/);
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tied_readings_retain_only_matching_explicit_quota_denials(self):
        script = r"""
const assert=require("node:assert/strict"), quota=require("./web/quota.js")({platform:{}});
const at="2026-12-03T12:00:00.000001Z", future=4102444800;
const windows={five_hour_used_pct:10,seven_day_used_pct:20,five_hour_resets_at:future,seven_day_resets_at:future};
const action={...windows,observed_at:at,ordinary_usage_allowed:false};
const profile={id:"user",account_id:"workspace",email:"user@example.test",last_quota:action};
const row={...windows,account_id:"workspace",account_label:"User@example.test",account_state:"known",updated_at:at,
  quota_observation:{source:"active_query",observed_at:at},reading_from:"machine"};
const view=(account=profile, snapshot=row)=>{
  quota.updateCodexQuotaReadings([account]);
  return [quota.quotaDisplayReading({key:"codex"},snapshot,[snapshot]),quota.accountCardQuota(account,[snapshot])];
};
for (const presence of ["in_use","remembered"]) {
  const [display,card]=view(profile,{...row,presence});
  assert.equal(display.quota_usage_denied,true);
  assert.match(card.assessment,/使用受限/);
  if (presence==="in_use") assert.equal(card.machine,"machine");
}
const plain={...windows,observed_at:at};
assert.match(view({...profile,operation:{after:plain}})[1].assessment,/使用受限/);
assert.equal(view({...profile,last_quota:plain})[1].assessment,"");
const allowed={...profile,last_quota:{...action,ordinary_usage_allowed:true}};
assert.doesNotMatch(view(allowed)[1].assessment,/使用受限/);
assert.match(view(allowed,{...row,quota_usage_denied:true})[1].assessment,/使用受限/);
const weekly={...windows,five_hour_used_pct:null,five_hour_resets_at:null};
const permitted={...profile,last_quota:{...weekly,observed_at:at,codex_quota_available:true,ordinary_usage_allowed:true}};
const weeklyRow={...row,...weekly};
assert.equal(view(permitted,weeklyRow)[1].assessment,"");
assert.doesNotMatch(view(permitted,weeklyRow)[1].assessment,/整体待核/);
const unconfirmed={...profile,last_quota:{...weekly,observed_at:at}};
assert.match(view(unconfirmed,weeklyRow)[1].assessment,/整体待核/);
assert.equal(view(unconfirmed,{...weeklyRow,quota_usage_denied:false})[1].assessment,"");
for(const [reason,label] of [["workspace_member_credits_depleted","工作区成员额度已耗尽"],["rate_limit_reached","已达用量上限"]]){
  assert.match(view(permitted,{...weeklyRow,quota_usage_denied:true,rate_limit_reached_type:reason})[1].assessment,new RegExp(label));
}
const dualLimits={...weeklyRow,quota_usage_denied:true,rate_limit_reached_type:"rate_limit_reached"};
assert.match(view(permitted,{...dualLimits,spend_control_reached:true})[1].assessment,/已达用量上限.*已达到支出限制/);
assert.doesNotMatch(view(permitted,{...dualLimits,spend_control_reached:false})[1].assessment,/支出限制/);
const newer={...permitted,last_quota:{...permitted.last_quota,observed_at:"2026-12-03T12:05:00Z"}};
assert.doesNotMatch(view(newer,{...weeklyRow,quota_usage_denied:true,rate_limit_reached_type:"workspace_member_credits_depleted"})[1].assessment,/耗尽|受限/);
for(const change of [{seven_day_used_pct:19},{five_hour_resets_at:future-1},
                     {updated_at:"2026-12-03T12:00:00.000002Z"}, {account_id:"other"}, {account_label:"other@example.test"}]){
  const [display]=view(profile,{...row,...change,quota_observation:{source:"active_query",observed_at:change.updated_at||at}});
  assert(!display.quota_usage_denied,JSON.stringify(change));
}
assert.match(view(profile,{...row,updated_at:"2026-12-03T12:00:00.0000010+00:00"})[1].assessment,/使用受限/);
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_dates_invalidate_loaded_status_and_summary(self):
        script = r'''
const fs=require('fs'), assert=require('assert');
const nodes={};
for(const id of ['#date-error','#pivot-panel','#ranking-panel','#pivot-status','#query-summary']) nodes[id]={textContent:'old loaded result'};
nodes['#metric']={selectedOptions:[{textContent:'总 token'}]};
nodes['#start-date']={checkValidity:()=>!!dates.start,get value(){return dates.start;}};
nodes['#end-date']={checkValidity:()=>true,get value(){return dates.end;}};
let dates={start:'',end:'2026-10-16'}; const dateParams=()=>dates;
const AgentMonitor={getRange:()=> 'custom',qs:id=>nodes[id]};
const {validDates}=require('./web/pivot.js')(AgentMonitor);
assert.equal(validDates(),false);assert.equal(nodes['#pivot-status'].textContent,'');assert(nodes['#date-error'].hidden);
assert.equal(nodes['#query-summary'].textContent,'总 token · 请选择起始和终止日期。');
assert.equal(nodes['#ranking-panel'].hidden,true);
dates={start:'2026-10-17',end:'2026-10-16'};assert.equal(validDates(),false);
assert(nodes['#date-error'].textContent.includes('不能晚于'));assert(!nodes['#date-error'].hidden);
assert.equal(nodes['#query-summary'].textContent,'');
dates.start='2026-10-10';assert.equal(validDates(),true);assert.equal(nodes['#date-error'].hidden,true);
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_batch_confirmation_freezes_selection_and_preserves_failure(self):
        script = r'''
const fs=require('fs'), assert=require('assert');
let selectedIds=new Set(['a']), batch={id:'old'};
let accounts=[{id:'a',email:'a@example.test',account_id:'workspace-a'}, {id:'b',email:'b@example.test',account_id:'workspace-b'}];
const notice={textContent:''}, calls=[]; let accept=false, fail=false;
const current=()=>true, render=()=>{}, load=async()=>{notice.textContent='';};
const request=async(action,payload)=>{calls.push({action,payload}); if(fail)throw Error('selection expired');};
const controller=new AbortController();
const connection={id:'fixture',capability:'fixture'},requireDevice=async()=>connection;
const previewEgress=async(request,targets,signal)=>{assert.deepEqual(targets.map(a=>a.id),['a']);selectedIds=new Set(['b']);batch={id:'new'};return accept;};
const actions=require('./web/codex-accounts.js').createAccountActions({getAccounts:()=>accounts,getBatch:()=>batch,getSelectedIds:()=>selectedIds,current,render,load,request,controller,notice,requireDevice,previewEgress});
const {performBatch}=actions;
(async()=>{
 await performBatch('batch-start');assert.equal(calls.length,0,'cancel sends nothing');
 selectedIds=new Set(['a']);batch={id:'old'};accept=true;
 await performBatch('batch-start');
 assert.deepEqual(calls[0],{action:'batch-start',payload:{expected_batch_id:'old',profile_ids:['a'],approval_action:'batch-start',approval_expected:'old',connection,confirmation:true}});
 fail=true;selectedIds=new Set(['a']);
 await performBatch('batch-start');assert(notice.textContent.includes('selection expired'));assert.equal(actions.busy,false);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_navigation_resets_scroll_before_background_data_finishes(self):
        script = r'''
const fs=require('fs'), assert=require('assert');
let finish;
const waiting=new Promise(resolve=>finish=resolve), positions=[];
const main={replaceWith(){}};
global.document={readyState:'loading', addEventListener(){}, querySelector:s=>s==='main'?main:null, querySelectorAll:()=>[]};
global.DOMParser=class {parseFromString(){return {querySelector:()=>main,title:'next'};}};
global.window={location:new URL('http://fixture/'),history:{pushState(){}},scrollTo(options){positions.push(options.top);},AgentMonitorPivot:{init:()=>waiting}};
global.fetch=async()=>({ok:true,text:async()=>'<main>next page</main>'});
const {renderRoute}=require('./web/app.js')();
(async()=>{
 const navigation=renderRoute(new URL('http://fixture/explore'),{push:true});
 await new Promise(resolve=>setImmediate(resolve));
 assert.deepEqual(positions,[0],'new page reading starts at its heading while background data is pending');
 finish(); await navigation;
 assert.deepEqual(positions,[0],'late data must not move a reader who already started reading');
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
