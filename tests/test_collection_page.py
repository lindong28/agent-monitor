from agent_monitor.snapshots import statistics_snapshot
from types import SimpleNamespace
"""Collection navigation and read-only projection use synthetic observations."""
import io
import json
import subprocess
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from agent_monitor import http_server as server

ROOT = Path(__file__).resolve().parents[1]


class CollectionPageTests(unittest.TestCase):
    def test_projection_reuses_admission_without_refresh_or_cost_queries(self):
        admitted = object()
        status = {"coverage": {"admitted": 1, "declared": 2}}
        readings = {"codex": {"accounts": [{"account_state": "unstamped", "five_hour_used_pct": 0}]}}
        with mock.patch.object(server.COLLECTION, "admission", return_value=nullcontext(admitted)),\
             mock.patch.object(server.COLLECTION, "status", return_value=status) as sync,\
             mock.patch.object(server.QUOTA_VIEW, "live_from_admission", return_value=readings) as quota,\
             mock.patch.object(server.COLLECTION, "request", side_effect=AssertionError("refresh")),\
             mock.patch.object(server.rollup, "query_pivot", side_effect=AssertionError("cost query")):
            self.assertEqual(server.ROUTES["/api/collection"]({}), {"sync": status, "rate_limits": readings})
            sync.assert_called_once_with(admission=admitted)
            quota.assert_called_once_with(admitted, sync_status=status)

    def test_account_quota_scope_reads_shared_snapshots_and_memory_without_refresh(self):
        admitted = object()
        codex = {"accounts": [{"account_id":"workspace", "seven_day_used_pct":60}]}
        with mock.patch.object(server.COLLECTION, "admission", return_value=nullcontext(admitted)), \
             mock.patch.object(server.QUOTA_VIEW, "live_from_admission", return_value={"codex":codex}) as quota, \
             mock.patch.object(server.QUOTA_VIEW, "merge_remembered") as memory, \
             mock.patch.object(server.COLLECTION, "status", side_effect=AssertionError("unrelated sync status")), \
             mock.patch.object(server.COLLECTION, "request", side_effect=AssertionError("refresh")), \
             mock.patch.object(server.QUOTA_VIEW, "remember", side_effect=AssertionError("write")):
            result = server.ROUTES["/api/collection"]({"scope":["codex-accounts"]})
        quota.assert_called_once_with(admitted)
        memory.assert_called_once_with({"codex":codex})
        self.assertEqual(result, {"accounts":codex["accounts"]})

    def test_cost_diagnostics_counts_records_and_respects_scope(self):
        from datetime import datetime, timezone
        from dataclasses import replace
        from types import SimpleNamespace
        from parsers import UsageEntry
        base = UsageEntry(datetime(2026, 10, 2, 0, tzinfo=timezone.utc), "s", "m", "r",
                          "model", 10, 2, 0, 0, None, "project", "claude-code")
        entries = [base, replace(base, message_id="second", message_count=8),
                   replace(base, message_id="zero", cost_usd=0),
                   replace(base, message_id="out", timestamp=datetime(2026, 10, 3, tzinfo=timezone.utc)),
                   replace(base, message_id="other", model="other")]
        query = {"range": ["custom"], "start": ["2026-10-02"], "end": ["2026-10-02"],
                 "model": ["model"], "project": ["project"], "machine": ["m1"]}
        expected = {"groups": [{"machine": "m1", "agent": "claude-code", "model": "model",
                               "reason": "unrecorded", "entries": 2}]}
        hosts = [SimpleNamespace(host="m1", meta={}), SimpleNamespace(host="m2", meta={})]
        with mock.patch.object(server.hub, "enabled", return_value=True),\
             mock.patch.object(server.generation, "generation_admission_snapshot", return_value=nullcontext(SimpleNamespace(admitted=hosts))),\
             mock.patch.object(statistics_snapshot, "read_admitted_usage", return_value=entries) as read,\
             mock.patch.object(server.COLLECTION, "request", side_effect=AssertionError("refresh")):
            self.assertEqual(server.create_views().sessions.cost_diagnostics(query), expected)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.kwargs["query"]["cost_status"], ["unknown"])
        with mock.patch.object(server.hub, "enabled", return_value=False),\
             mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(self_machine=SimpleNamespace(name="m1"))),\
             mock.patch.object(server.ingestion, "load_all_entries", return_value=entries) as read:
            self.assertEqual(server.create_views().sessions.cost_diagnostics(query), expected)
            read.assert_called_once_with(read_only=True, diagnostic=True)
            self.assertEqual(server.create_views().sessions.cost_diagnostics({**query, "model": ["absent"]}), {"groups": []})

    def test_cost_diagnostic_links_preserve_filters_and_escape_source_values(self):
        script = r'''
const fs=require('fs'),assert=require('assert');
const nodes=Object.fromEntries(['#cost-diagnostics-status','#cost-diagnostics-body','#cost-diagnostics-table','#cost-project-comparison',
 '#incomplete-cost-records','#incomplete-cost-summary','#incomplete-cost-body'].map(id=>[id,{}]));
global.document={readyState:'loading',addEventListener(){},querySelector:s=>nodes[s]||null,querySelectorAll:()=>[]};
global.window={location:{origin:'http://example.test',pathname:'/collection',search:'?range=custom&start=2026-10-01&end=2026-10-02&project=a%26b&project=c',hash:''}};
require("./web/app.js")();
const am=window.AgentMonitor;
assert.deepEqual(am.costDiagnosticsQuery().getAll('project'),['a&b','c']);
am.renderCostDiagnostics({groups:[{machine:'mac',agent:'codex',model:'<model>',reason:'unknown_model',entries:1}]});
assert(nodes['#cost-diagnostics-status'].textContent.includes('1 条'));
assert(!nodes['#cost-diagnostics-body'].innerHTML.includes('<model>'));
const href=nodes['#cost-diagnostics-body'].innerHTML.match(/href="([^"]+)"/)[1].replaceAll('&amp;','&');
const link=new URL(href,window.location.origin);
assert.equal(link.searchParams.get('cost_status'),'unknown');
assert.deepEqual(link.searchParams.getAll('project'),['a&b','c']);
assert.equal(link.searchParams.get('return'),'/collection'+window.location.search+'#cost-diagnostics');
assert(am.costReading(null,{known:0,unknown:1}).includes('无已知金额'));
assert(am.costReading(null,{known:0,unknown:0}).includes('无记录'));
assert(am.costReading(0,{known:1,unknown:0}).includes('$0'));
assert(!am.costReading(1,{known:1,unknown:3}).includes('金额记录'));
const missing={machine:'mac',agent:'claude-code',model:'missing',reason:'usage_incomplete',entries:4};
const price={machine:'mac',agent:'codex',model:'unpriced',reason:'unknown_model',entries:1};
am.renderCostDiagnostics({groups:[missing,price]});
assert.match(nodes['#cost-diagnostics-status'].textContent,/5 条金额未知记录，未计入小计/);
assert(nodes['#cost-diagnostics-body'].innerHTML.includes('unpriced'));
assert(!nodes['#cost-diagnostics-body'].innerHTML.includes('missing'));
assert(nodes['#incomplete-cost-body'].innerHTML.includes('missing'));
const missingUrl=nodes['#incomplete-cost-body'].innerHTML.match(/href="([^"]+)"/)[1].replaceAll('&amp;','&');
assert.equal(new URL(missingUrl,window.location.origin).searchParams.get('return'),'/collection'+window.location.search+'#incomplete-cost-records');
assert(nodes['#incomplete-cost-summary'].textContent.includes('4'));
assert.equal(nodes['#incomplete-cost-records'].hidden,false);
nodes['#incomplete-cost-records'].open=true;
am.renderCostDiagnostics({groups:[missing]});
assert.equal(nodes['#cost-diagnostics-table'].hidden,true);
assert.equal(nodes['#incomplete-cost-records'].open,true);
am.renderCostDiagnostics({groups:[price]});
assert.equal(nodes['#incomplete-cost-records'].hidden,true);
assert.equal(nodes['#cost-diagnostics-table'].hidden,false);
am.renderCostDiagnostics({groups:[]});
assert.equal(nodes['#cost-diagnostics-status'].textContent,'所选范围内，已留存明细中有 0 条金额未知记录。');
const comparison = {machine:'m1',generation_id:'A',usage:{entries:2,known_cost_usd:8,unpriced_entries:0},
                    projects:{entries:1,known_cost_usd:5,unpriced_entries:0}};
const card = nodes['#cost-project-comparison'];
const scope = {name:'m1',admitted:true,generation_id:'A',statistics:{blocked_source_count:1}};
am.renderCostDiagnostics({groups:[],project_comparisons:[comparison]},[scope]);
assert.match(card.textContent,/用量总计为 2 条，已知金额 \$8\.0000。按项目汇总为 1 条，已知金额 \$5\.0000/);
am.renderCostDiagnostics({groups:[],project_comparisons:[comparison]},[{...scope,generation_id:'B'}]);
assert.match(card.textContent,/快照已更新/);
am.renderCostDiagnostics({groups:[],project_comparisons:[comparison]},[{...scope,generation_id:'B',statistics:{blocked_source_count:0}}]);
assert(card.hidden);
assert.equal(nodes['#cost-diagnostics-table'].hidden,true);
assert.equal(nodes['#incomplete-cost-records'].hidden,true);
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_return_to_cost_diagnostics_preserves_original_source_on_click(self):
        script = r'''
const fs=require('fs'),assert=require('assert'),listeners={};
global.document={readyState:'loading',documentElement:{dataset:{}},querySelector:()=>null,
 querySelectorAll:()=>[],addEventListener:(kind,handler)=>{listeners[kind]=handler;}};
const source='/explore?range=all&model=M';
const collection='/collection?range=all&return='+encodeURIComponent(source)+'#cost-diagnostics';
global.window={location:{origin:'http://example.test',pathname:'/sessions',
 search:'?range=all&model=M&return='+encodeURIComponent(collection),hash:''},addEventListener(){}};
require("./web/app.js")();
window.AgentMonitor.initClientNavigation();
for(const modified of [true,false]) {
 const link={id:'sessions-diagnostics-return',href:collection,hasAttribute:()=>false};
 listeners.click({button:0,ctrlKey:modified,target:{closest:s=>s==='a[href]'?link:null},preventDefault(){}});
 assert.equal(new URL(link.href,window.location.origin).searchParams.get('return'),source);
}
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_independent_collection_issues_and_cost_reload(self):
        script = r'''
const fs = require("node:fs"), assert = require("node:assert/strict");
function node() {
  return {
    children:[], dataset:{}, contains:()=>false, setAttribute(){}, open:false,
    addEventListener(event,fn){this[event]=fn;},
    replaceChildren(...children){this.children=children;},
    appendChild(child){this.children.push(child);},
  };
}
const ids = fs.readFileSync("web/collection.html","utf8").matchAll(/\bid="([^"]+)"/g);
const nodes = Object.fromEntries(Array.from(ids, ([,id])=>["#"+id,node()]));
const platform = {
  document:{createElement:node, addEventListener(){}},
  window:{location:{origin:"http://example.test",pathname:"/collection",search:"",hash:"#cost-diagnostics"},
    addEventListener(){}, AgentMonitor:{onPageCleanup(){}, renderQuotaDiagnostics(data,results){results([]);}}}
};
const machine = (name,statistics) => ({name,admitted:true,availability:"available",statistics,
  generation_totals_basis:"project_independent_usage"});
const sync = {machines:[
  machine("m1",{scan_complete:false,source_error_count:1,source_error_counts:{other:1},blocked_source_count:1}),
  machine("m2",{scan_complete:false,source_error_count:1,source_error_counts:{child_counter_baseline:1}}),
  machine("m3",{}),
]};
let groups=[], reload, hold, costReads=0, fail=false;
const page = require("./web/collection.js")({
  platform,qs:id=>nodes[id],qsa:()=>[],getRange:()=>"30d",params:()=>new URLSearchParams(),
  api:async path=>{
    if (path==="/api/collection") return {sync,rate_limits:{}};
    ++costReads;
    if (fail) throw Error("read failure");
    if (hold) return new Promise(resolve=>{hold=resolve;});
    return {groups};
  },
  bindShell(fn){reload=fn;},pageScope:()=>()=>true,watchPageData(){},
  renderQuotaMachineRecords(){},renderQuotaSignedOut(){},
  integer:String,escapeHtml:String,agentLabel:String,formatDate:String,
});
const keys = ()=>nodes["#collection-impact"].children.map(row=>row.children[0].dataset.issue);
(async()=>{
  await page.initCollection();
  assert(nodes["#cost-records"].open && !nodes["#machine-records"].open);
  assert.match(nodes["#cost-diagnostics-status"].textContent,/0 条金额未知/);
  assert.deepEqual(keys().sort(),["inspect","projects","rescan","unknown"]);
  assert.equal(keys().at(-1),"rescan","only recognized source issues can wait for a rescan");
  groups = [{machine:"m1",agent:"codex",model:"fixture",reason:"unknown_model",entries:2}];
  await nodes["#reload-cost-diagnostics"].click();
  assert(keys().includes("unpriced"));
  sync.machines = [machine("m1",{scan_complete:true})];
  await reload();
  assert.deepEqual(keys(),["unpriced"]);
  groups = [];
  await nodes["#reload-cost-diagnostics"].click();
  assert.deepEqual(keys(),[]);
  const prior=costReads;
  await reload();
  assert.equal(costReads,prior);
  const source=sync.machines[0];
  source.generation_id="G2";
  groups=[{machine:"m1",agent:"codex",model:"fixture",reason:"unknown_model",entries:1}];
  await reload();
  assert.deepEqual(keys(),["unpriced"]);
  hold=true;
  const earlier=nodes["#reload-cost-diagnostics"].click();
  const finish=hold;
  hold=false;
  source.generation_id="G3";
  groups=[];
  await reload();
  finish({groups:[{entries:1}]});
  await earlier;
  assert.deepEqual(keys(),[]);
  source.generation_id="G4";
  fail=true;
  await reload();
  assert.deepEqual(keys(),["cost-error"]);
  assert(nodes["#cost-diagnostics-table"].hidden);
  fail=false;
  await nodes["#reload-cost-diagnostics"].click();
  assert.deepEqual(keys(),[]);
  source.last_attempt_outcome="collector_busy";
  source.stale=true;
  await reload();
  assert.equal(nodes["#collection-headline"].dataset.tone,"pending");
  assert.match(nodes["#collection-headline"].textContent,/等自动复查/);
  source.availability="unreachable";
  await reload();
  assert.equal(nodes["#collection-headline"].dataset.tone,"warn");
  assert(keys().includes("failed"));
  const issues = () => nodes["#collection-impact"].children.map(row =>
    row.children[0].children.map(item => item.textContent).join(" "));
  const detail = () => nodes["#sync-machines"].innerHTML;
  const failed = (name,stage) => ({...machine(name,{scan_complete:true}), failure_stage:stage,
    availability:"unreachable", last_attempt_outcome:"failure", reason:"exit 255"});
  const hub = {...machine("central-2",{scan_complete:true}),this_machine:true};
  sync.scheduled_sync=true;
  sync.machines=[failed("alpha","remote_prepare"), hub, failed("gamma","transfer"),
    failed("beta","remote_prepare")];
  await reload();
  assert(issues().some(line => /2 台.*远程准备.*central-2.*SSH/.test(line)));
  assert(issues().some(line => /1 台.*传输.*rsync/.test(line)));
  assert.match(detail(),/上次.*非交互.*SSH.*自动重试/);
  assert.doesNotMatch(detail(),/更新统计与配额|密钥丢失|钥匙串/);
  sync.machines.reverse();
  Object.assign(sync.machines[0],{availability:"reachable",last_attempt_outcome:"success",
    statistics:{scan_complete:false,source_error_count:1,source_error_counts:{unresolved_ancestor:1}}});
  await reload();
  assert(issues().some(line => /1 台.*远程准备/.test(line)));
  assert(keys().includes("rescan"));
  assert.equal((detail().match(/非交互/g)||[]).length,1);
  sync.machines=[hub,failed("new","remote_export"),failed("saved","snapshot_admission")];
  sync.machines[1].admitted=false;
  sync.machines[1].availability="never";
  await reload();
  assert(issues().some(line => line.includes("导出") && line.includes("未计入")));
  assert(issues().some(line => line.includes("接纳") && line.includes("上次")));
  assert.doesNotMatch(detail(),/非交互/);
  delete sync.scheduled_sync;
  sync.machines=[failed("unknown","future-phase"),{...failed("local","local_export"),this_machine:true}];
  await reload();
  assert.match(detail(),/本机.*导出/);
  assert.doesNotMatch(detail(),/自动重试|SSH|future-phase/);
  sync.machines=[hub];
  await reload();
  assert.deepEqual(keys(),[]);
  assert.doesNotMatch(detail(),/刷新失败|自动重试/);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_transport_summary_requires_authorization_and_matching_evidence(self):
        script = r'''
const assert = require("node:assert/strict");
const {quotaRecheckSummary:summary} = require("./web/quota.js")({platform:{window:{},document:{}},formatDate:String});
const policy = {grant:"enabled",state:"awaiting_cycle",due_at:1800000000};
const account = {account_id:"a",account_label:"a@example.test"};
const value = {observed_at:"2026-12-12T00:00:00Z",machine:"fixture",pause:{id:"p1"},active:null,account,transport_recheck:policy};
assert(summary(value).automatic);
assert(summary(value).next.includes(new Date(policy.due_at*1000).toISOString()));
const follow = summary({...value,transport_recheck:{...policy,state:"follow_running"}});
assert(follow.automatic && follow.next.includes("运行"));
const standby = {...value,transport_recheck:{...policy,state:"native_after_use"}};
assert.match(summary(standby).next,/原机有新的使用记录且缺少对应读数/);
assert.match(summary(standby).next,/最早/);
assert(!summary({...standby,transport_recheck:{...standby.transport_recheck,due_at:null}}).automatic);
assert.doesNotMatch(summary({...standby,transport_recheck:{...standby.transport_recheck,due_at:1}}).next,/下个采集周期/);
assert(!summary({...standby,active:{}}).automatic);
for (const change of [{grant:"disabled"},{grant:"unknown"},{state:"conditions_changed"},{state:"spent"},{due_at:null}]) {
  assert(!summary({...value,transport_recheck:{...policy,...change}}).automatic);
}
for (const change of [{pause:{id:"unreadable"}},{active:{}},{observed_at:null},{pause_scope:"account"},
  {account:{...account,resolution_reason:"conflict"}},{account:{...account,account_quota_pause:{id:"p2"}}},
  {account:{...account,local_commit:{pause_id:"p1"}}},{account:{...account,replacement_credential_available:true}}]) {
  assert(!summary({...value,...change}).automatic,JSON.stringify(change));
}
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_collection_static_route_and_initializer(self):
        handler = object.__new__(server.Handler)
        handler.client_address = ("192.0.2.1", 12345)
        handler.server = SimpleNamespace(views=server.create_views(), routes={})
        handler.path = "/collection?return=%2Fsessions%3Fsession%3Dfixture"
        handler.headers = {}
        handler.wfile = io.BytesIO()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler._handle_request()
        html = handler.wfile.getvalue().decode()
        handler.send_response.assert_called_with(200)
        self.assertIn("AgentMonitor.initCollection()", html)
        self.assertIn('id="quota-machine-records"', html)
        self.assertNotIn('id="quota-accounts"', html)
        for page in ("index", "explore", "sessions", "guide", "network"):
            self.assertIn('data-nav href="/collection"', (ROOT / "web" / (page + ".html")).read_text())

    def test_source_context_preserves_dates_filters_detail_and_quota_state(self):
        script = r'''
const fs=require('fs'),assert=require('assert');
const nodes={'#quota-past-accounts':{hidden:false},'#codex-account-actions':{open:true}};
const nav={href:'/collection'};
global.document={readyState:'loading',addEventListener(){},querySelector:s=>nodes[s]||null,
 querySelectorAll:s=>s==='.quota-observation-details[open]'?[{dataset:{observationKey:'fixture-account'}}]:s.includes('a[data-nav]')?[nav]:[]};
global.window={location:{origin:'http://example.test',pathname:'/sessions',search:'?range=custom&start=2026-10-01&end=2026-10-12&model=a%2Fb&session=fixture&usage_page=2',hash:'#detail'}};
require("./web/app.js")();
const source=window.location.pathname+window.location.search+window.location.hash;
let target=new URL(window.AgentMonitor.collectionUrl(),window.location.origin);
assert.equal(target.pathname,'/collection');assert.equal(target.searchParams.get('return'),source);
assert.equal(target.searchParams.get('model'),'a/b');
Object.assign(window.location,{pathname:'/collection',search:target.search,hash:''});
assert.equal(window.AgentMonitor.collectionUrl('#quota-diagnostics'),'/collection'+target.search+'#quota-diagnostics');
Object.assign(window.location,{pathname:'/',search:'?range=7d',hash:''});
Object.assign(window.AgentMonitor.quotaFilter,{provider:'codex',search:'fixture@example.test',window:'seven_day',sort:'remaining'});
target=new URL(window.AgentMonitor.collectionUrl(),window.location.origin);
const back=new URL(target.searchParams.get('return'),window.location.origin);
assert.equal(back.searchParams.get('quota_search'),'fixture@example.test');
assert.equal(back.searchParams.get('quota_history'),'true');
assert.equal(back.searchParams.get('account_actions'),'true');
assert.deepEqual(back.searchParams.getAll('quota_observation'),['fixture-account']);
window.AgentMonitor.updateSyncOverviewLink();
assert.equal(nav.href,target.pathname+target.search,'native link includes current search and expanded state');
nodes['#quota-past-accounts'].hidden=true;
nodes['#codex-account-actions'].open=false;
window.AgentMonitor.quotaFilter.search='another-account';
window.AgentMonitor.updateSyncOverviewLink();
const updated=new URL(new URL(nav.href,window.location.origin).searchParams.get('return'),window.location.origin);
assert.equal(updated.searchParams.get('quota_search'),'another-account');
assert.equal(updated.searchParams.get('quota_history'),'false');
assert.equal(updated.searchParams.get('account_actions'),'false');
'''
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
