"""Current pause reads use the product GET contract, without provider or account I/O."""
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class QuotaCurrentStateTests(unittest.TestCase):
    def test_current_pause_link_opens_one_read_only_machine_card_without_history(self):
        script = r"""
const assert=require('node:assert/strict');
(async()=>{
  function element(tag) {
    let text='';
    return {tag,children:[],dataset:{},listeners:{},style:{},hidden:false,
      set textContent(v){text=String(v);this.children=[];},
      get textContent(){return text+this.children.map(c=>c.textContent).join('');},
      append(...c){this.children.push(...c);},appendChild(c){c.parent=this;this.children.push(c);return c;},remove(){if(this.parent)this.parent.children=this.parent.children.filter(c=>c!==this);},
      replaceChildren(...c){text='';this.children=c;},setAttribute(){},
      addEventListener(k,f){this.listeners[k]=f;},scrollIntoView(){},focus(){}};
  }
  const flatten=n=>[n,...n.children.flatMap(flatten)];
  const table=element('table'),notice=element('div'),location=new URL('http://fixture/'),calls=[],cleanup=[];
  let issues, failRead=false;
  let hold=false, state={machine:'held machine',observed_at:'2026-11-18T00:00:00Z',pause:{id:'current'},active:null,account:{}};
  const account={account_state:'known',account_id:'a',account_label:'one@example.test',
    machines:['held machine','clear'],updated_at:'2026-11-18T00:00:00Z'};
  const ui=require('./web/quota.js')({qs:s=>s==='#quota-diagnostic-table'?table:s==='#quota-machine-notice'?notice:null,
    formatDate:String,fmtAbs:String,currentPageUrl:()=>location.href,collectionUrl:hash=>'/collection?return=%2F'+hash,
    platform:{document:{createElement:element,dispatchEvent(){table.updateQuotaIssues?.();}},
      window:{location,AgentMonitor:{onPageCleanup:f=>cleanup.push(f)}},fetch:async(url,options)=>{
        calls.push({url,options});
        if(failRead) throw Error('unavailable');
        if(hold)await new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(new Error('aborted')),{once:true}));
        return {ok:true,json:async()=>state};
      }}});
  ui.updateQuotaMachineState('held machine',{machine:'held machine',observed_at:account.updated_at,pause:{id:'current'},active:null});
  ui.updateQuotaMachineState('clear',{machine:'clear',observed_at:account.updated_at,pause:null,active:null});
  const cell=ui.quotaUpdatedCell({key:'codex'},account,ui.quotaRefreshNotice({key:'codex'},account));
  const links=flatten(cell).filter(n=>n.tag==='a');
  assert.equal(links.filter(n=>n.href.includes('quota-recovery')).length,0,'unknown machine incident must not offer recovery on an account row');
  assert.equal(links.filter(n=>n.href.includes('quota-source')).length,1);
  assert.match(ui.quotaRefreshNotice({key:'codex'},account),/触发账号未核实/);
  ui.renderQuotaDiagnostics({claude:{accounts:[],refresh_errors:[],
    historical_query_failures:[{machine:'fixture-claude',account_id:'confirmed',pause:{id:'historical'}}]}});
  assert.match(table.textContent,/fixture-claude.*用户已确认.*当前无需操作.*订阅恢复后/);
  assert(!flatten(table).some(n=>n.tag==='button'));
  assert.equal(calls.length,0);
  const data={codex:{accounts:[account,{...account,account_id:'other'}]}};
  ui.renderQuotaMachineNotice(data);
  const machineLinks=flatten(notice).filter(n=>n.tag==='a' && n.href.includes('quota-recovery'));
  assert.equal(machineLinks.length,1,'one machine entry for two accounts and two machines');
  const target=new URL(machineLinks[0].href,'http://fixture');
  assert.equal(target.pathname,'/collection');assert.equal(target.searchParams.get('return'),'/');
  location.hash=target.hash;
  ui.renderQuotaDiagnostics(data, rows=>{issues=rows;});
  await new Promise(r=>setImmediate(r));
  const panel=flatten(table).find(n=>n.className==='quota-recovery-panel');
  assert(panel,'current protection must be reachable without a historical failure row');
  panel.closest = () => table;
  assert.equal(issues.length,1);
  assert.equal(issues[0].reveal(),panel);
  assert.match(issues[0].impact,/暂停/);
  assert(!issues[0].automatic);
  assert.equal(calls.length,1);assert.equal(calls[0].options.method,undefined);
  assert.equal(new URL(calls[0].url,'http://fixture').searchParams.get('machine'),'held machine');
  ui.renderQuotaDiagnostics(data, rows=>{issues=rows;});
  assert.equal(flatten(table).find(n=>n.className==='quota-recovery-panel'),panel);
  assert.equal(calls.length,1,'snapshot refresh must not restart checks or discard the card');
  state={...state,account:{account_id:"a",account_label:account.account_label},
    transport_recheck:{grant:"enabled",state:"awaiting_cycle",due_at:1795100000}};
  await panel.refresh();
  assert.equal(issues[0].automatic,true);
  failRead=true; await panel.refresh();failRead=false;
  assert.equal(issues[0].automatic,false);
  assert.match(issues[0].impact,/未核实/);
  ui.updateQuotaMachineState('held machine',null);
  const unknownCell=ui.quotaUpdatedCell({key:'codex'},account,ui.quotaRefreshNotice({key:'codex'},account));
  const diagnostic=flatten(unknownCell).find(n=>n.tag==='a' && n.textContent.includes('查看状态与诊断'));
  assert(diagnostic,'failed machine read must leave an actionable link on the affected row');
  const query=new URLSearchParams(new URL(diagnostic.href,'http://fixture').hash.slice(1));
  assert.equal(query.get('quota-recovery'),'held machine');assert.equal(query.size,1);
  state={...state,pause:null};
  await panel.refresh();
  assert.deepEqual(issues,[]);
  assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),null);
  const event='7'.repeat(32);
  state={...state, pause:{id:event,probe_attempt:{id:'used'}},account:{account_id:'a',account_label:'one@example.test'},
    settled_account_quota:{shared_pause_id:event,observed_at:account.updated_at,seven_day_used_pct:68,five_hour_used_pct:null}};
  await panel.refresh();
  function visible(n){return n.hidden ? '' : n.children.length ? n.children.map(visible).join(' ') : n.textContent;}
  assert.match(visible(panel),/账号配额已复验，机器自动查询仍暂停/);
  assert.match(visible(panel),/5 小时未提供，7 天已用 68%/);
  state.settled_account_quota.seven_day_used_pct=null;
  state.settled_account_quota.additional_windows=[{minutes:43200,used_pct:0,resets_at:4102444800}];
  await panel.refresh();
  assert.match(visible(panel),/30 天已用 0%/);
  assert(visible(panel).includes('agent-monitor upstream-holds resume codex --pause-id '+event));
  function accountCell(row){
    return ui.quotaUpdatedCell({key:'codex'},row,ui.quotaRefreshNotice({key:'codex'},row));
  }
  const matched=accountCell(account), other=accountCell({...account,account_id:'other'});
  assert.match(matched.textContent,/此账号配额已复验/);
  assert.match(other.textContent,/其他账号/);assert.doesNotMatch(other.textContent,/one@example|此账号配额已复验/);
  assert(!flatten(other).some(n=>n.tag==='a' && n.href.includes('quota-recovery')),'other account must not link to this recovery');
  assert.equal(ui.quotaRefreshNotice({key:'codex'},{...account,account_id:'other'},true),null);
  const scopedState = {...state,settled_account_quota:null,pause:{id:event,failure:{account_fingerprint:'a'.repeat(64)}}};
  ui.updateQuotaMachineState('held machine',scopedState);
  assert.match(accountCell(account).textContent,/触发账号与此行一致/);
  assert.match(accountCell({...account,account_label:'different@example.test'}).textContent,/其他账号/);
  ui.updateQuotaMachineState('held machine',{...scopedState,pause:{id:event}});
  assert.match(accountCell(account).textContent,/触发账号未核实/,'current credentials alone do not identify the event');
  for(const change of [{active:{id:'ongoing'}},{pause:{id:'other',probe_attempt:{id:'used'}}},
                       {account:{...state.account,account_quota_pause:{id:'account-pause'}}}]){
    const previous=state;state={...previous,...change};await panel.refresh();
    assert.doesNotMatch(visible(panel),/账号配额已复验|resume-settled/);state=previous;
  }
  assert(calls.every(call=>!call.options.method));const beforePending=calls.length;
  hold=true;const pending=panel.refresh();await new Promise(r=>setImmediate(r));
  cleanup.forEach(f=>f());await pending;assert(calls[beforePending].options.signal.aborted);
  console.log('current machine link; no history required; one GET; card retained; page cancellation');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_read_only_refresh_races_failures_and_page_lifetime(self):
        script = r"""
const assert = require('assert');
(async () => {
  let clock = Date.now(), calls = [], mode = 'ok', inFlight = 0, peak = 0, release;
  Date.now = () => clock;
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const ui = require('./web/quota.js')({qs:()=>null, formatDate:s=>s, platform:{window:{}, document:{},
    fetch: async (url, options) => {
      assert.equal(options.method, undefined); assert(url.startsWith('/api/quota-recovery?'));
      assert.equal(options.headers['X-Agent-Monitor'],'action');
      const machine = new URL(url,'http://fixture.test').searchParams.get('machine');
      calls.push(machine); inFlight++; peak=Math.max(peak,inFlight);
      try {
        if(mode==='deferred') await new Promise((resolve,reject)=>{
          release=resolve; options.signal.addEventListener('abort',()=>reject(new Error('aborted')), {once:true});
        });
        await tick();
        if(mode==='failed') throw new Error('local status unavailable');
        return {ok:mode!=='http-error', json:async()=> mode==='incomplete' ? {machine} : {
          machine:mode==='wrong-machine'?'other':machine, observed_at:new Date(clock).toISOString(),
          pause:machine==='held'?{id:'pause-current'}:null,active:null}};
      } finally { inFlight--; }
    }}});
  const account={account_state:'known',account_id:'account-a',account_label:'a@example.test',machines:['held','clear']};
  const data={codex:{accounts:[account,{...account,machines:['clear']}]}};
  const firstRead=ui.refreshQuotaMachineStates(data);
  assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),null);
  await Promise.all([firstRead,ui.refreshQuotaMachineStates(data)]);
  assert.deepEqual(calls.sort(),['clear','held']);
  assert(ui.quotaRefreshNotice({key:'codex'},account).includes('held 自动查询已暂停'));
  assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),null);
  await ui.refreshQuotaMachineStates(data); assert.equal(calls.length,2);
  for(const nextMode of ['failed','http-error','wrong-machine','incomplete']) {
    mode=nextMode; clock+=30001; const retry=ui.refreshQuotaMachineStates(data);
    assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),null);
    await retry;
    assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),'held 暂停状态未核实；clear 暂停状态未核实',nextMode);
  }
  mode='ok'; clock+=30001; await ui.refreshQuotaMachineStates(data);
  // An account-scoped receipt cannot clear a machine-wide hold.
  ui.updateQuotaMachineState('held',{machine:'held',observed_at:new Date(clock).toISOString(),pause_scope:'account',pause:null,active:null});
  assert(ui.quotaRefreshNotice({key:'codex'},account).includes('held 自动查询已暂停'));
  mode='deferred'; clock+=30001;
  const single={codex:{accounts:[{...account,machines:['clear']}]}};
  const pending=ui.refreshQuotaMachineStates(single); await tick();
  ui.updateQuotaMachineState('clear',{machine:'clear',observed_at:new Date(clock).toISOString(),pause:{id:'newer'},active:null});
  mode='ok'; release(); await pending;
  assert(ui.quotaRefreshNotice({key:'codex'},account).includes('clear 自动查询已暂停'));
  mode='deferred'; clock+=30001;
  const cancelled=ui.refreshQuotaMachineStates(single); await tick();
  assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),null);
  ui.resetQuotaReadings(); await cancelled;
  assert.equal(inFlight,0); assert.equal(ui.quotaRefreshNotice({key:'codex'},account,true),null);
  mode='ok'; calls=[]; peak=0;
  await ui.refreshQuotaMachineStates({codex:{accounts:[{...account,machines:Array.from({length:11},(_,i)=>'m'+i)}]}});
  assert.equal(calls.length,11); assert.equal(new Set(calls).size,11); assert.equal(peak,8);
  function element(tag) {
    let text='';
    return {tag,children:[],listeners:{},set textContent(v){text=String(v);this.children=[];},
      get textContent(){return text+this.children.map(c=>c.textContent).join('');},
      append(...c){this.children.push(...c);},appendChild(c){this.children.push(c);return c;},
      replaceChildren(...c){this.children=c;},setAttribute(){},addEventListener(k,f){this.listeners[k]=f;}};
  }
  // Reverse completion order: an older card response/failure cannot replace a newer background state.
  for (const [oldPause,newPause,oldFails] of [[{id:'old'},null,false],[null,{id:'new'},false],[null,{id:'new'},true]]) {
    let call=0, releaseCard;
    const state=pause=>({machine:'alpha',observed_at:new Date(clock).toISOString(),pause,active:null,account:{}});
    const current=require('./web/quota.js')({qs:()=>null,formatDate:s=>s,platform:{
      document:{createElement:element,dispatchEvent(){}},window:{AgentMonitor:{onPageCleanup(){}}},
      fetch:async()=>{
        if(call++===0) {await new Promise(resolve=>releaseCard=resolve);if(oldFails)throw new Error('old failed');return {ok:true,json:async()=>state(oldPause)};}
        return {ok:true,json:async()=>state(newPause)};
      }}});
    const panel=current.createRecoveryPanel('alpha');
    await tick();
    const sample={...account,machines:['alpha']};
    await current.refreshQuotaMachineStates({codex:{accounts:[sample]}});
    const before=current.quotaRefreshNotice({key:'codex'},sample);
    releaseCard();await tick();await tick();
    assert.equal(current.quotaRefreshNotice({key:'codex'},sample),before);
    assert.equal(Boolean(before?.includes('自动查询已暂停')),Boolean(newPause));
    panel.dispose();current.resetQuotaReadings();
  }
  console.log('state reads: coalescing, 4 failure modes, both response orders, scope guards, abort and 8-worker bound');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
