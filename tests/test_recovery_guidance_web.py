"""User decisions on the production recovery panel; synthetic state, no provider I/O."""
import subprocess
import unittest
from pathlib import Path


class RecoveryGuidanceTests(unittest.TestCase):
    def test_state_explanations_and_read_only_handoff(self):
        script = r'''
const assert = require('node:assert/strict');
function node(tag) {
  let text = '';
  return {tag, dataset: {}, children: [], listeners: {}, disabled: false, hidden: false,
    set textContent(v) { text=String(v); this.children=[]; },
    get textContent() { return text+this.children.map(n=>n.textContent).join('\n'); },
    attrs: {}, setAttribute(k,v) {this.attrs[k]=v;}, append(...nodes) {nodes.forEach(n=>this.appendChild(n));},
    appendChild(n) {n.remove?.(); n.parentNode=this; this.children.push(n);return n;},
    remove() {if(this.parentNode) this.parentNode.children=this.parentNode.children.filter(n=>n!==this); this.parentNode=null;},
    replaceChildren(...nodes) {text='';this.children=nodes;},
    addEventListener(k, f) {this.listeners[k]=f;},
    click() {return this.listeners.click?.();}, focus() {}, select() {this.selected=true;}
  };
}
const all = n => [n, ...n.children.flatMap(all)];
const base = {machine:'fixture-host',observed_at:'2026-10-28T00:00:00Z',active:null,
  account:{account_id:'fixture-id',account_label:'fixture@example.test',source:'default'},
  pause:{id:'fixture-pause',failure:{stage:'quota_read',rpc_code:-32603,detail:'fixture error'}}};
let value, fail=false, calls=[], confirmationRequests=0;
const ui = require('./web/quota.js')({platform:{document:{createElement:node,dispatchEvent() {}},
  window:{AgentMonitor:{onPageCleanup() {},previewUpstream(){confirmationRequests++;return null;}},
    confirm(){confirmationRequests++;return false;},navigator:{}},fetch:async(url,opts)=>{
    calls.push([url,opts?.method || 'GET']);
    if(fail) throw Error('fixture state unavailable');
    return {ok:true,json:async()=>value};
  }},formatDate:String});
async function render(changes={}, error=false) {
  value={...base,...changes};fail=error;
  const p=ui.createRecoveryPanel("self", {quotaPauseRouteNote:pause=>pause.id==="fixture-pause" ? "本次操作的路由桥记录：出口确认已失效。" : ""});
  await new Promise(r=>setImmediate(r));
  return p;
}
(async()=>{
  for (const [change, expected] of [
    [{pause:{...base.pause,probe_attempt:{id:'used'}}},/本次.*已使用/],
    [{active:{id:'running'}},/正在|未结束|未闭合/],
    [{account:{account_label:'fixture@example.test'}},/身份.*确认|身份.*缺失/],
    [{pause:{id:'unreadable'}},/记录.*无法读取|记录.*不可读/]
  ]) {
    const p=await render(change);
    assert.match(p.textContent,expected);
    assert.match(p.textContent,/更新状态|更新进度/);
    assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').disabled,true);
  }
  let p=await render();
  const technical=all(p).find(n=>n.tag==='details' && n.className==='recovery-technical');
  assert(technical && !technical.open, 'technical evidence must be secondary by default');
  const visibleText=n => n.hidden ? '' : n.tag==='details' && !n.open ? n.children[0]?.textContent || '' : n.children.length ? n.children.map(visibleText).join('\n') : n.textContent;
  assert(!visibleText(p).includes('fixture-id'), 'workspace identifiers must not dominate the recovery task');
  assert.equal(all(p).filter(n=>n.tag==='button' && n.className.includes('btn-primary') && !n.hidden).length,1,'one recommended action');

  assert.match(visibleText(p),/配额读取失败，需要一次受控检查/);
  const policy = (grant, state, extra={}) => ({transport_recheck:{grant,state,...extra}});
  const transportPause = {...base.pause,failure:{...base.pause.failure,official_quota_transport:true,
    transport_credential_sha256:'private-credential-digest',quota_egress_sha256:'private-egress-digest'}};
  assert.doesNotMatch(visibleText(await render({pause:transportPause})),/定时复查已授权|等待.*正常采集周期/);
  const callsBeforePolicy = calls.length;
  const approvalsBeforePolicy = confirmationRequests;
  for (const [original_block, expected] of [
    ['reader_connection', /原查询记录显示，未能把原出口的连接核实到发出查询的进程/],
    ['runtime_config', /原查询记录显示，未能确认客户端已关闭运行时代理实例功能/],
  ]) {
    const panel = await render({pause:transportPause,...policy('enabled','insufficient_evidence',{original_block})});
    assert.match(visibleText(panel), expected);
    assert.match(visibleText(panel), /保持暂停/);
  }
  for (const original_block of [undefined, 'private-value', '__proto__']) {
    const panel = await render({pause:transportPause,...policy('enabled','insufficient_evidence',{original_block})});
    assert.match(visibleText(panel), /原暂停的复查证据不足/);
    assert.doesNotMatch(visibleText(panel), /原查询记录显示|private-value|__proto__/);
  }
  for (const [grant,state,status] of [
    ['enabled','awaiting_cycle',/等待.*正常采集周期/],
    ['enabled','native_after_use',/按使用情况复查/],
    ['disabled','disabled',/未授权定时复查/],
    ['enabled','insufficient_evidence',/原暂停.*证据不足/],
    ['enabled','unsupported_client',/客户端.*未.*核验/],
    ['enabled','conditions_changed',/复查条件.*变化/],
    ['enabled','not_selected',/未选中.*不会自动复查/],
    ['enabled','used_recovery_not_authorized',/受暂停保护/],
    ['enabled','follow_running',/随账号的运行状态安排/],
    ['enabled','spent',/复查机会已使用/],
    ['unknown','conditions_changed',/授权状态未核实/],
  ]) {
    const panel = await render({pause:transportPause,...policy(grant,state,{due_at:1797000000,client_version:'0.178.0'})});
    assert.match(visibleText(panel), status);
    if (state==='unsupported_client') {
      assert.match(visibleText(panel),/0\.178\.0.*维护者.*无凭据.*新暂停/s);
      assert.doesNotMatch(visibleText(panel),/等待.*正常采集周期/);
    }
    if (state==="follow_running") assert.match(visibleText(panel),/最早复查时间.*运行任务/);
    assert.match(panel.textContent,/管理 fixture-host 的定时复查授权/);
    assert.doesNotMatch(visibleText(panel),/本机未授权定时复查/);
    assert.match(panel.textContent,/fixture-host.*agent-monitor quota-transport-policy status/);
    assert.match(panel.textContent,/agent-monitor quota-transport-policy revoke/);
    assert.doesNotMatch(panel.textContent,/private-credential-digest|private-egress-digest/);
    if (state==='awaiting_cycle' || state==='native_after_use') {
      assert.match(visibleText(panel),/最早/);
      const now = Date.now()/1000, earlier = new Date((now-30)*1000).toISOString();
      const peer = {machine:base.machine, native:true, eligible:false, update_reason:'peer_covered',
        query_state:'paused',skip_checked_at:earlier,peer_coverage:{observed_at:now-20,valid_until:now+300}};
      const member = {...base.account, quota_updates:[peer]};
      const recovery = await render({pause:{...transportPause,at:now-60},...policy(grant,state)});
      recovery.updateCollectionAccounts([member]);
      if (state==='native_after_use') {
        assert.match(visibleText(panel),/原机.*使用.*读数.*确认出口.*手动检查/s);
        assert.match(visibleText(recovery),/出口检查后跳过.*沿用其他机器/s);
        assert.match(visibleText(recovery),/过期.*不会.*复查/s);
        assert.doesNotMatch(visibleText(recovery),/等待下一次正常采集周期/);
      } else {
        assert.match(visibleText(recovery),/出口检查后跳过.*沿用其他机器.*普通查询.*定时复查.*原机器/s);
      }
      for (const other of [{account_label:"other"},{account_id:"other"},
        {quota_updates:[{...peer,machine:"other"}]},{quota_updates:[{...peer,native:false}]},
        {quota_updates:[peer,peer]}, {quota_updates:[{...peer,query_state:"succeeded"}]}]) {
        recovery.updateCollectionAccounts([{...member,...other}]);
        assert.doesNotMatch(visibleText(recovery),/出口检查后跳过|沿用其他机器/);
      }
      const mismatch = {...peer, eligible:true, update_reason:"native_schedule",peer_coverage:null,
        attempted_at:earlier, skip_checked_at:null,reason:"当前出口与原配额事件不一致，保留暂停。"};
      const checked = await render({pause:{...transportPause,at:now-90},...policy(grant,state,{due_at:now-50})});
      const show = (change={},who={}) => {
        checked.updateCollectionAccounts([{...member,...who,quota_updates:[{...mismatch,...change}]}]);
        return visibleText(checked);
      };
      assert.match(show(), /采集记录.*当前出口与原配额事件不一致，保留暂停。/);
      assert.doesNotMatch(show({}, {account_label:"other"}), /当前出口/);
      for (const change of [{machine:'other'}, {native:false}, {query_state:'succeeded'},
          {attempted_at:new Date((now-55)*1000).toISOString()}, {attempted_at:null},
          {attempted_at:new Date((now+60)*1000).toISOString()}]) {
        assert.doesNotMatch(show(change), /当前出口/);
      }
      const lengthy = show({reason:'verbose'.repeat(500)});
      assert.doesNotMatch(lengthy,/verbose/);
      assert.match(lengthy,/采集诊断原文/);
      const newer = await render({pause:{...transportPause,at:now-10},...policy(grant,state)});
      newer.updateCollectionAccounts([member]);
      assert.doesNotMatch(visibleText(newer),/出口检查后跳过|沿用其他机器/);
      assert.equal(all(panel).find(n=>n.className?.includes('btn-primary') && !n.hidden)?.attrs['data-recovery-action'],'read');
    }
    if (state==='spent') assert.doesNotMatch(visibleText(panel),/定时复查未完成/);
    await all(panel).find(n=>n.textContent==='复制诊断信息' && n.tag==='button').click();
    assert.match(all(panel).find(n=>n.tag==='textarea').value,status);
  }
  const receipt={request:{mode:'temporary_quota_transport',pause_id:base.pause.id,
    account_id:base.account.account_id,account_label:base.account.account_label},ok:false};
  const used=await render({pause:{...transportPause,probe_attempt:{id:'used'}},
    ...policy('enabled','spent'),last_recovery:receipt});
  assert.match(visibleText(used),/定时复查未完成/);
  assert.match(visibleText(used),/复制诊断信息.*维护者/);
  assert.match(visibleText(used),/fixture-host · fixture@example.test · 未成功/);
  const unrelated = await render({pause:transportPause,...policy('enabled','spent'),
    last_recovery:{...receipt,pause_id:base.pause.id,request:{...receipt.request,pause_id:'other-pause'}}});
  assert.doesNotMatch(visibleText(unrelated),/本次定时复查未完成/);
  const recovered=await render({pause:null,last_recovery:{...receipt,ok:true}});
  assert.match(visibleText(recovered),/定时复查.*已保存配额/);
  assert.doesNotMatch(visibleText(recovered),/定时复查已授权/);
  assert(calls.slice(callsBeforePolicy).every(([,method])=>method==='GET'));
  assert.equal(confirmationRequests,approvalsBeforePolicy);
  const sent = await render({pause:{...base.pause, reason:"quotaReadFailed", source:{action:"send"}}});
  assert.match(visibleText(sent),/消息已完成，发送后的配额读取失败/);
  assert.match(visibleText(sent),/只补读该账号的配额/);
  const sentWithPolicy = await render({pause:{...transportPause,reason:"quotaReadFailed",source:{action:"send"}},...policy("disabled","disabled")});
  assert.match(visibleText(sentWithPolicy),/消息已完成，发送后的配额读取失败/);
  assert.match(visibleText(sentWithPolicy),/只补读该账号的配额/);
  assert.doesNotMatch(visibleText(sentWithPolicy),/未授权定时复查|原暂停的复查证据不足|管理.*定时复查授权/);
  for (const reason of ["quotaReadFailed","quotaRefreshFailed"]) {
    for (const operation_id of ["match","stale"]) {
      const trigger = await render({pause:{...transportPause,reason,source:{action:"send",operation_id:"match"}},
        network_context:{operation_id,device:{label:"travel-mac"}}, ...policy("enabled","insufficient_evidence")});
      const text=visibleText(trigger);
      assert.match(text,/定时复查不接续这笔发送.*只补读.*无需重新发送.*下一次正常采集/);
      assert.doesNotMatch(text,/复查证据不足|管理.*定时复查授权/);
      assert.equal(text.includes("原出站设备为 travel-mac"),operation_id==="match");
      assert.equal(all(trigger).find(n=>n.className?.includes("btn-primary") && !n.hidden)?.attrs["data-recovery-action"],"probe");
    }
  }
  assert.equal(all(sentWithPolicy).find(n=>n.className?.includes("btn-primary") && !n.hidden)?.attrs["data-recovery-action"],"probe");
  p=await render({pause:{...base.pause, failure:{...base.pause.failure, quota_retry_blocked:"原配额查询已到截止时间"}}});
  assert.match(visibleText(p),/检查只查询一次配额/);
  assert.match(p.textContent,/不会.*发送|不.*重发/);
  const copy=all(p).find(n=>n.tag==='button' && n.textContent==='复制诊断信息');
  assert(copy);
  const before=calls.length;
  await copy.click();
  assert.equal(calls.length,before,'handoff must only use already-read information');
  const report=all(p).find(n=>n.tag==='textarea');
  assert(report && !report.hidden && report.selected,'clipboard-unavailable fallback is selectable');
  assert.match(report.value,/fixture-host/);
  assert.match(report.value,/-32603/);
  assert.match(report.value,/本次未自动补读配额：原配额查询已到截止时间/);
  assert.match(report.value,/出口确认已失效/);
  assert.doesNotMatch(report.value,/原始原因|原始失败/);
  assert.match(report.value,/512/);
  assert.match(report.value,/公开/);
  p=await render({pause:{...base.pause,failure:{detail:'request failed ([url redacted])'}}});
  assert.match(p.textContent,/占位符|隐藏/);
  assert.match(p.textContent,/无法.*还原|不能.*还原/);
  assert.match(p.textContent,/不会.*重试|不.*重试/);
  p=await render({pause:{...base.pause,failure:{detail:'current pause ([url redacted])'}},
    last_recovery:{ok:false,failure:{detail:'different recovery record'}}});
  assert.match(p.textContent,/无法.*还原|不能.*还原/);
  await all(p).find(n=>n.tag==='button' && /复制诊断/.test(n.textContent)).click();
  assert.match(all(p).find(n=>n.tag==='textarea').value,/无法.*还原|不能.*还原/);
  p=await render({pause:{...base.pause,failure:{detail:'request failed (https://example.test/usage?workspace=ordinary)'}}});
  assert.match(p.textContent,/https:\/\/example.test\/usage\?workspace=ordinary/);
  p=await render({},true);
  assert.match(p.textContent,/无法确认恢复状态/);
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').disabled,true);
  p=await render({pause:null});
  assert.match(p.textContent,/当前没有通道暂停/);
  assert(all(p).find(n=>n.attrs?.['data-recovery-action']==='continue').hidden, 'remote consumer cannot resume local sending');
  assert.match(p.textContent,/发送/);
  assert(calls.every(([,method])=>method==='GET'),'viewing instructions never probes or sends');

  value={...base};fail=false;
  const provider={key:'codex',label:'Codex'}, failure={machine:base.machine,reason:'fixture pause',query_state:'paused',pause:base.pause};
  const body=ui.quotaFailureDetails(provider,[failure]);
  const source=body.quotaDiagnostics.entries[0];
  assert.match(source.note.textContent,/上次配额采集已暂停/);
  assert(!source.note.textContent.includes(failure.reason));
  assert.equal(source.sourceText.textContent,failure.reason);
  assert(!source.sourceText.parentNode.open,'raw collection error is closed by default');
  const stamp = Date.now()/1000;
  value={...base,pause:{...transportPause,at:stamp-120},...policy('enabled','awaiting_cycle')};
  const peerRow = {...base.account, quota_updates:[{native:true,machine:base.machine,eligible:false,
    update_reason:'peer_covered',query_state:'paused',skip_checked_at:new Date((stamp-90)*1000).toISOString(),
    peer_coverage:{observed_at:stamp-60,valid_until:stamp+100}}]};
  ui.quotaFailureDetails(provider,[failure],body,[peerRow]);
  await source.open.click(); await new Promise(r=>setImmediate(r));
  assert.match(visibleText(source.panel),/出口检查后跳过.*沿用其他机器/s);
  ui.quotaFailureDetails(provider,[failure],body,[]);
  assert.doesNotMatch(visibleText(source.panel),/出口检查后跳过|沿用其他机器/);
  ui.quotaFailureDetails(provider,[failure],body,[peerRow]);
  assert.match(visibleText(source.panel),/沿用其他机器/);
  value={...base};
  // Several observations share one machine-wide pause, not independent failures.
  const own = {machine:'alpha',account_id:'workspace-a',account_label:'a@example.test',
    query_state:'paused',pause:{id:'pause-a'},reason:'stage=quota_read; kind=rpc_error',
    failure:{stage:'quota_read',kind:'rpc_error'}};
  const affected = {...own,account_id:'workspace-b',account_label:'b@example.test',
    account_profile:'profile-b',failure:null};
  const second = {...own,machine:'beta',pause:{id:'pause-b'}};
  const grouped = ui.quotaFailureDetails(provider,[own,{...own,account_profile:'profile-a'},affected,second]);
  assert.match(grouped.quotaDiagnostics.summary.textContent,/2 台暂停/);
  assert.match(grouped.quotaDiagnostics.summary.textContent,/上次采集记录/);
  assert.match(grouped.quotaDiagnostics.summary.textContent,/涉及 2 个账号/);
  assert.doesNotMatch(grouped.quotaDiagnostics.summary.textContent,/读取失败 [234]/);
  assert.equal(grouped.quotaDiagnostics.entries.length,2,'one card per machine pause');
  assert.equal(all(grouped).filter(n=>n.tag==='button' && n.textContent==='查看当前状态与恢复').length,2);
  const alpha = grouped.quotaDiagnostics.entries.find(e=>e.machine==='alpha');
  assert.match(alpha.entry.textContent,/a@example.test/);
  assert.match(alpha.entry.textContent,/b@example.test/);
  assert.match(alpha.entry.textContent,/受.*暂停影响/);
  assert.match(alpha.entry.textContent,/profile-a/);
  assert.match(alpha.entry.textContent,/profile-b/);
  assert.equal(alpha.accounts.children.length,2,'native and managed observations of the same identity are one account');
  assert(!alpha.accounts.parentNode.open);
  assert.match(alpha.rosterSummary.textContent,/2 项/);
  const beforeCodexCopy = calls.length;
  await all(alpha.entry).find(n=>n.tag==="button" && n.textContent==="复制采集诊断").click();
  const codexCopy = all(alpha.entry).find(n=>n.tag==="textarea").value;
  assert.match(codexCopy,/alpha · Codex 采集诊断/);
  assert.match(codexCopy,/a@example.test.*workspace-a.*profile-a.*\nb@example.test.*workspace-b.*profile-b/);
  assert.match(codexCopy,/暂停标识：pause-a/);
  assert.equal(calls.length,beforeCodexCopy);
  value={...base,machine:'alpha',pause:{id:'pause-a',failure:own.failure}};
  await all(alpha.entry).find(n=>n.tag==='button').click(); await new Promise(r=>setImmediate(r));
  const alphaPanel=alpha.panel, readCount=calls.length;
  ui.quotaFailureDetails(provider,[second,affected,own],grouped);
  assert.strictEqual(grouped.quotaDiagnostics.entries.find(e=>e.machine==='alpha').panel,alphaPanel);
  assert.equal(calls.length,readCount,'reordering and source aliases do not cause remote polling');
  const changed={...affected,account_id:'workspace-c',account_label:'c@example.test'};
  ui.quotaFailureDetails(provider,[second,changed],grouped);
  assert.doesNotMatch(alpha.accounts.textContent,/a@example.test|b@example.test/);
  assert.match(alpha.accounts.textContent,/c@example.test/);
  const partial=ui.quotaFailureDetails(provider,[{...own,account_id:null,account_label:null},second]);
  assert.match(partial.quotaDiagnostics.summary.textContent,/另有账号身份未确认/);
  for (const label of [42,{email:'invalid'},null]) {
    const malformed=ui.quotaFailureDetails(provider,[{...own,account_label:label}]);
    assert.match(malformed.quotaDiagnostics.summary.textContent,/账号身份未确认/);
  }
  const shared=ui.quotaFailureDetails(provider,[{...own,query_state:'failed'},affected]);
  assert.equal(shared.quotaDiagnostics.entries.length,1,'failed trigger and affected accounts share one pause card');
  assert.match(shared.quotaDiagnostics.summary.textContent,/1 台暂停/);
  assert.match(shared.quotaDiagnostics.entries[0].accounts.textContent,/查询未完成/);
  assert.match(shared.quotaDiagnostics.entries[0].accounts.textContent,/受暂停影响/);
  for (const labels of [['old@example.test','new@example.test'],[null,null]]) {
    const claude=ui.quotaFailureDetails({key:'claude',label:'Claude'},[
      {...own,account_label:labels[0]}, {...second,account_label:labels[1]}]);
    assert.match(claude.quotaDiagnostics.summary.textContent,/涉及 1 个账号/);
    assert.match(claude.quotaDiagnostics.summary.textContent,/上次采集记录/);
    assert.match(claude.quotaDiagnostics.entries[0].note.textContent,/当前暂停状态需另行核对/);
    assert.match(claude.quotaDiagnostics.entries[0].note.textContent,/agent-monitor upstream-holds status claude/);
    assert.doesNotMatch(claude.quotaDiagnostics.summary.textContent,/身份未确认/);
  }
  const claudeProvider = {key:'claude',label:'Claude'};
  const pausedClaude = [{machine:'fixture-claude',query_state:'paused',reason:'HTTPError http_status=403',pause:{id:'claude-pause'}}];
  const beforeClaude = calls.length;
  const beforeConfirmations = confirmationRequests;
  const historicalClaude = ui.quotaFailureDetails(claudeProvider, pausedClaude);
  const repeatedClaude = ui.quotaFailureDetails(claudeProvider, pausedClaude, historicalClaude);
  assert.equal(repeatedClaude.quotaDiagnostics.entries.length,1);
  assert.equal(confirmationRequests,beforeConfirmations,'opening or refreshing the recorded hold must not ask for approval');
  assert(calls.slice(beforeClaude).every(([,method]) => method === 'GET'),'reading the same hold must not submit an action');
  const claudeEntry = historicalClaude.quotaDiagnostics.entries[0];
  assert.match(claudeEntry.note.textContent,/自动配额查询.*已留存用量/);
  assert.match(claudeEntry.note.textContent,/维护者.*原账号.*出口/);
  const handoff = all(claudeEntry.entry).find(n=>n.tag==='button' && n.textContent==='复制采集诊断');
  assert(handoff, 'provider without web recovery still needs a local diagnostic handoff');
  const beforeHandoff = calls.length;
  await handoff.click();
  assert.equal(calls.length,beforeHandoff,'copying collection evidence never queries a provider');
  const handoffText = all(claudeEntry.entry).find(n=>n.tag==='textarea');
  assert(!handoffText.hidden && handoffText.selected);
  assert.match(handoffText.value,/fixture-claude.*Claude/);
  assert.match(handoffText.value,/403/);
  assert.match(handoffText.value,/暂停标识：claude-pause/);
  const unpausedClaude = ui.quotaFailureDetails({key:'claude',label:'Claude'},[{machine:'fixture-claude',query_state:'failed',reason:'local read unavailable'}]);
  assert.match(unpausedClaude.quotaDiagnostics.entries[0].note.textContent,/本次未取得新的 Claude 配额/);
  assert.doesNotMatch(unpausedClaude.quotaDiagnostics.entries[0].note.textContent,/暂停影响/);
  assert.match(handoffText.value,/上次采集记录.*不是当前暂停状态/);
  const skipped = ui.quotaFailureDetails(provider,[{machine:'fixture-egress',query_state:'skipped',
    reason:'无法确认模型服务出口地区',refresh_skip:{reason:'unknown',checked_at:'2026-12-07T08:00:00Z',targets:[
      {host:'chatgpt.com',country_code:null,error:'无法连接探测目标，未重试'},
      {host:'auth.openai.com',country_code:'SG',observed_at:1796630000}
    ]}}]);
  const skipEntry = skipped.quotaDiagnostics.entries[0];
  assert.match(skipEntry.effect.textContent,/跳过或停止/);
  const automatic = (i, machine='waiting', query_state='skipped') => ({
    machine, query_state, account_label:'person'+i+'@example.test', account_id:'id'+i,
    reason:'individual reason '+i
  });
  const delays = Array.from({length:6},(_,i)=>automatic(i));
  const mixed = ui.quotaFailureDetails(provider,[...delays,automatic(6,'other'),automatic(7,'waiting','failed'),
    automatic(8,'waiting','pending'),automatic(9,'waiting','pending'),own]);
  const log = mixed.quotaDiagnostics;
  const rollups = () => log.details.children.filter(n=>n.tag==='details');
  assert.equal(rollups().length,2,'one automatic follow-up per machine and next step');
  const [skips, pendingGroup] = rollups();
  assert.match(skips.children[0].textContent,/waiting.*6 条.*自动复查出口/);
  assert.match(pendingGroup.children[0].textContent,/2 条.*自动继续/);
  assert.equal(skips.children.length,7);
  assert(!skips.open);
  assert.equal(log.entries[6].entry.parentNode,log.details);
  assert.equal(log.entries[7].entry.parentNode,log.details);
  assert.equal(log.entries[10].entry.parentNode,log.details);
  assert.equal(log.entries[10].kind,'paused');
  assert(log.details.children.indexOf(log.entries[7].entry)<log.details.children.indexOf(skips));
  assert.match(log.entries[4].sourceText.textContent,/individual reason 4/);
  skips.open=true;
  ui.quotaFailureDetails(provider,delays.slice(2),mixed);
  assert.equal(rollups().length,1);
  assert(rollups()[0].open);
  assert.match(rollups()[0].children[0].textContent,/4 条/);
  assert.doesNotMatch(rollups()[0].textContent,/person0/);
  ui.quotaFailureDetails(provider,[delays[2]],mixed);
  assert.equal(rollups().length,0);
  assert.equal(log.entries[0].entry.parentNode,log.details);
  assert.match(log.entries[0].effect.textContent,/自动复查出口/);
  const due = ui.quotaFailureDetails(provider,[
    {machine:'same',account_label:'same@example.org',account_profile:'',query_state:'pending'},
    {machine:'same',account_label:'same@example.org',account_profile:'work',query_state:'failed'},
  ]).quotaDiagnostics.entries;
  assert.equal(due[0].kind,'pending');
  assert.match(due[0].effect.textContent,/默认来源.*后续采集自动继续/);
  assert(!all(due[0].entry).some(n=>n.tag==='button' && n.textContent==='查看当前状态与恢复'));
  assert.equal(due[1].kind,'error');
  assert.match(due[1].effect.textContent,/托管账号 work.*先核对错误/);
  assert.match(skipEntry.sourceText.textContent,/chatgpt.com.*地区未知.*无法连接探测目标/);
  assert.match(skipEntry.sourceText.textContent,/auth.openai.com.*SG/);
  assert(!all(skipEntry.entry).some(n=>n.tag==='button' && n.textContent==='查看当前状态与恢复'));
  assert.match(skipEntry.note.textContent,/下一个正常采集周期/);
  const ambiguous = ui.quotaFailureDetails(provider, [{
    machine:'both',query_state:'succeeded',reason:'a diagnostic was recorded',account_label:'user@example.test',
  }]);
  assert.match(ambiguous.quotaDiagnostics.summary.textContent,/记录待核对/);
  const uncertain = ambiguous.quotaDiagnostics.entries[0];
  assert.match(uncertain.note.textContent,/标记成功.*错误.*观测时间/);
  assert.doesNotMatch(uncertain.entry.textContent,/查询未完成|查询失败/);
  assert.match(uncertain.effect.textContent,/核对.*观测时间/);
  const ambiguousClaude = ui.quotaFailureDetails({key:'claude',label:'Claude'}, [
    {machine:'both',query_state:'succeeded',reason:'diagnostic sample',account_label:'user@example.test'},
  ]).quotaDiagnostics.entries[0];
  await all(ambiguousClaude.entry).find(n=>n.tag==='button' && n.textContent==='复制采集诊断').click();
  const conflictReport = all(ambiguousClaude.entry).find(n=>n.tag==='textarea').value;
  assert.match(conflictReport,/标记成功.*错误.*观测时间/);
  assert.match(conflictReport,/diagnostic sample/);
  assert.doesNotMatch(conflictReport,/未取得新的 Claude 配额|upstream-holds/);
  const classified = ui.quotaFailureDetails(provider, [
    {machine:'macbook',reason:'登录账号已变化，等待统计同步确认',query_state:'paused'},
    {machine:'macmini',reason:'配额读取失败，stage=quota_read，kind=rpc_error',query_state:'paused',
      failure:{stage:'quota_read',kind:'rpc_error'}},
    {machine:'macstudio',reason:'凭据失败，upstream_code=token_revoked，http_status=401',query_state:'paused',
      failure:{upstream_code:'token_revoked',http_status:401}},
  ]);
  assert.match(classified.quotaDiagnostics.summary.textContent,/3 台暂停；账号身份未确认/);
  assert.doesNotMatch(classified.quotaDiagnostics.summary.textContent,/读取失败 \d/);
  assert.match(classified.quotaDiagnostics.entries[0].note.textContent,/账号身份变化.*核对暂停原账号.*独立配置.*无需切换默认登录/);
  assert.match(classified.quotaDiagnostics.entries[1].note.textContent,/配额读取失败，原因未核实.*本次确认的出站路径/);
  assert.match(classified.quotaDiagnostics.entries[2].note.textContent,/上游返回 401\/token_revoked，原因未核实.*本次确认的出站路径/);
  p=await render({pause:{...base.pause,failure:{stage:'quota_read',upstream_code:'token_revoked',http_status:401,detail:'invalidated oauth token'}}});
  assert.match(visibleText(p),/上游认证响应需要核对/);
  assert.match(visibleText(p),/不能区分凭据、权限或服务端原因/);
  assert.match(visibleText(p),/通过本次确认的出站路径只检查一次/);
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').hidden,false);
  assert.match(p.textContent,/页面不能替你修复该机器的账号或部署/);
  p=await render({pause_scope:'account', account:{...base.account,source:'managed',quota_profile:'monitor-managed-fixture',auth_recovery_available:true}, pause:{...base.pause,failure:{stage:'quota_read',kind:'rpc_error',upstream_code:'token_revoked',http_status:401,detail:'invalidated oauth token'}}});
  assert.match(visibleText(p),/配额接口拒绝了当前认证/);
  const renew = all(p).find(n=>n.attrs?.['data-recovery-action']==='probe');
  assert.equal(renew.textContent,'刷新认证并检查配额');
  assert.equal(renew.hidden,false);
  assert.equal(renew.disabled,false);
  p=await render({pause_scope:'account', account:{...base.account,source:'managed',quota_profile:'monitor-managed-fixture',auth_recovery_available:true}, pause:{...base.pause,failure:{stage:'quota_read',kind:'rpc_error',upstream_code:'token_expired',http_status:401}}});
  assert.match(visibleText(p),/配额接口拒绝了当前认证/);
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').textContent,'刷新认证并检查配额');
  assert.doesNotMatch(visibleText(p),/认证已过期|token_revoked/);
  p=await render({pause:{...base.pause,failure:{stage:'quota_read',http_status:401,detail:'upstream refused'}}});
  assert.match(visibleText(p),/上游返回 HTTP 401，原因未核实/);
  assert.doesNotMatch(visibleText(p),/token_revoked/);
  p=await render({pause:{...base.pause,failure:{stage:'quota_read',upstream_code:'token_revoked',detail:'upstream refused'}}});
  assert.match(visibleText(p),/上游返回 token_revoked，原因未核实/);
  assert.doesNotMatch(visibleText(p),/HTTP 401/);
  p=await render({pause:{id:'new-pause'},last_recovery:{ok:false,request:{pause_id:'old-pause',machine:'fixture-host',account_id:'fixture-id'},failure:{upstream_code:'token_revoked',http_status:401}}});
  assert.doesNotMatch(visibleText(p),/上游认证响应需要核对/);
  assert.match(visibleText(p),/Codex 请求已暂停/);
  p=await render({pause:{...base.pause,source:{action:'send'},failure:{stage:'sending',kind:'rpc_error'}},
    last_recovery:{ok:true,observed_at:'2025-01-01T00:00:00Z',request:{pause_id:'old-pause',machine:'previous',account_label:'old'}}});
  assert.match(visibleText(p),/消息发送阶段异常/);
  assert.match(visibleText(p),/解除本次暂停/);
  assert.doesNotMatch(visibleText(p),/当次成功|previous|最近检查/);
  assert.ok(all(p).some(n=>n.tag==='details' && !n.open && n.children[0]?.textContent.includes('历史恢复检查')));
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').hidden,true);
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='help').hidden,false);
  const failedRecovery = {ok:false,pause_id:'result-pause',
    request:{pause_id:'original-pause',machine:base.machine,account_id:base.account.account_id,account_label:base.account.account_label,profile:'monitor-managed-fixture'},
    failure:{stage:'quota_read',upstream_code:'token_revoked',http_status:401}};
  const resultingPause = {id:'result-pause',failure:failedRecovery.failure};
  const managedAccount={...base.account,profile:'managed-fixture',quota_profile:'monitor-managed-fixture'};
  p=await render({account:managedAccount,pause:resultingPause,last_recovery:failedRecovery});
  assert.match(visibleText(p),/配额检查未成功，发送仍暂停/);
  assert.doesNotMatch(visibleText(p),/先通过目标机器.*只检查一次/);
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').textContent,'处理后再次检查配额');
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='help').className.includes('btn-primary'),true);
  await all(p).find(n=>n.attrs?.['data-recovery-action']==='help').click();
  assert.match(visibleText(p),/本次检查已经失败/);
  assert.doesNotMatch(visibleText(p),/确认出口后点击“通过目标机器路由桥检查配额”/);
  for(const mismatch of [{machine:'another-host'},{account_id:'another-account'},{account_label:'another@example.test'},{profile:'another-profile'}]) {
    p=await render({account:managedAccount,pause:resultingPause,
      last_recovery:{...failedRecovery,request:{...failedRecovery.request,...mismatch}}});
    assert.doesNotMatch(visibleText(p),/配额检查未成功，发送仍暂停/);
    assert.match(visibleText(p),/上游认证响应需要核对/);
  }
  p=await render({pause:resultingPause,last_recovery:{...failedRecovery,request:{...failedRecovery.request,profile:''}}});
  assert.match(visibleText(p),/配额检查未成功，发送仍暂停/);
  const only401=ui.quotaFailureDetails(provider,[{machine:'only-401',reason:'上游拒绝，http_status=401',query_state:'paused',failure:{http_status:401}}]);
  assert.match(only401.quotaDiagnostics.entries[0].note.textContent,/上游返回 HTTP 401，原因未核实/);
  assert.doesNotMatch(only401.quotaDiagnostics.entries[0].note.textContent,/token_revoked/);
  const onlyToken=ui.quotaFailureDetails(provider,[{machine:'only-token',reason:'上游拒绝，upstream_code=token_revoked',query_state:'paused',failure:{upstream_code:'token_revoked'}}]);
  assert.match(onlyToken.quotaDiagnostics.entries[0].note.textContent,/上游返回 token_revoked，原因未核实/);
  assert.doesNotMatch(onlyToken.quotaDiagnostics.entries[0].note.textContent,/HTTP 401/);
  value={...base,pause:{...base.pause,failure:{stage:'quota_read',kind:'rpc_error',detail:'target read failed'}}};
  p=ui.createRecoveryPanel('fixture-host',{sourceFailure:{machine:'fixture-host',reason:'登录账号已变化，等待统计同步确认',query_state:'paused',failure:{}}});
  await new Promise(r=>setImmediate(r));
  assert.match(visibleText(p),/恢复状态来源不一致，需要核对/);
  assert.match(visibleText(p),/页面汇总显示“账号身份变化”，目标机器状态显示“配额读取失败，原因未核实”/);
  assert.match(visibleText(p),/本次确认的出站路径只检查一次/);
  assert.equal(all(p).find(n=>n.attrs?.['data-recovery-action']==='probe').hidden,false);
  body.quotaDiagnostics.details.open=true;
  await all(body).find(n=>n.tag==='button' && n.textContent==='查看当前状态与恢复').click();
  await new Promise(r=>setImmediate(r));
  const originalPanel=body.quotaDiagnostics.entries[0].panel, readsBefore=calls.length;
  assert.strictEqual(ui.quotaFailureDetails(provider,[failure],body),body);
  assert.strictEqual(body.quotaDiagnostics.entries[0].panel,originalPanel);
  assert(body.quotaDiagnostics.details.open,'snapshot refresh preserves the open disclosure');
  assert.equal(calls.length,readsBefore,'unchanged snapshots must not poll status again');
  ui.quotaFailureDetails(provider,[{...failure,pause:{...base.pause,id:'new'}}],body);
  await new Promise(r=>setImmediate(r));
  assert.equal(calls.length,readsBefore+1,'changed pause refreshes the existing card');
  value={...base,pause:null};
  ui.quotaFailureDetails(provider,[],body); await new Promise(r=>setImmediate(r));
  assert.strictEqual(body.quotaDiagnostics.entries[0].panel,originalPanel,'removing a failure retains the result being read');
  assert.match(body.quotaDiagnostics.summary.textContent,/最近恢复记录/);
  assert.match(originalPanel.textContent,/当前没有通道暂停/);
  assert(!body.quotaDiagnostics.entries[0].entry.dataset.codexPauseId);
  ui.quotaFailureDetails(provider,[],body);
  assert.equal(calls.length,readsBefore+2,'retained history must not create recurring remote reads');
  const action=(p,key)=>all(p).find(n=>n.attrs?.['data-recovery-action']===key);
  const settle=()=>new Promise(r=>setImmediate(r));
  {
    let current={...base,network_context:{operation_id:'fixture-operation',device:{id:'old-connection',label:'US'}},account:{...base.account,source:'managed',auth_recovery_available:true,quota_profile:'monitor-fixture'},
      pause:{id:'b'.repeat(32),failure:{stage:'quota_read',kind:'rpc_error',http_status:401,upstream_code:'token_revoked'}}};
    let preview, submitted, refuseBeforeRead = false;
    const repair=require('./web/quota.js')({platform:{document:{createElement:node,dispatchEvent(){}},
      window:{AgentMonitor:{onPageCleanup(){},previewUpstream:async(accounts,payload)=>{preview=payload;return 'auth-confirmation';}}},
      fetch:async(url,options)=>{
        if(options?.method==='POST') {
          submitted=JSON.parse(options.body);
          if(submitted.mode==='reauthorize'||submitted.mode==='verify_login') {
            current=refuseBeforeRead
              ? {...current,active:null,last_recovery_refusal:{request_id:submitted.request_id,detail:'fixture early refusal'}}
              : {...current,active:{id:'pending-login'}};
            return {ok:true,status:202,json:async()=>({ok:true,login_pending:true})};
          }
          const receipt={ok:true,authentication_recovery:{outcome:'quota_confirmed'},request:submitted};
          current={...current,pause:null,last_recovery:receipt};
          return {ok:true,status:200,json:async()=>receipt};
        }
        return {ok:true,status:200,json:async()=>current};
      }},formatDate:String});
    p=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.equal(action(p,'probe').textContent,'刷新认证并检查配额');
    assert(action(p,'probe').className.includes('btn-primary'));
    assert.match(visibleText(p),/同身份的新凭据/);
    await action(p,'probe').click();
    assert.equal(preview.approval_action,'quota-auth-recovery');
    assert.equal(preview.approval_machine,'fixture-host');
    assert.deepEqual(preview.approval_scope,['fixture-host','fixture-id','fixture@example.test','profile:monitor-fixture','renew_auth','fixture-operation']);
    assert.equal(submitted.mode,'renew_auth');
    assert.equal(submitted.connection,'fixture-connection');
    assert.equal(submitted.operation_id,'fixture-operation');
    assert.deepEqual(submitted.network_context,current.network_context);
    assert.equal(preview.connection,submitted.connection);
    assert.equal(preview.recovery_request.account_id,submitted.account_id);
    assert.equal(submitted.confirmation,'auth-confirmation');
    assert.match(p.textContent,/已取得新配额/);
    const reloaded=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.match(reloaded.textContent,/已取得新配额/,'saved authentication result survives a new panel');
    assert.equal(action(reloaded,'probe').hidden,true,'success does not automatically repeat the provider operation');
    current={...current,pause:{id:'c'.repeat(32),failure:{stage:'credentials',kind:'invalid_result'}},
      last_recovery:{ok:false,pause_id:'c'.repeat(32),request:submitted,authentication_recovery:{outcome:'no_new_credentials',client_diagnostics:'fixture refresh detail'}}};
    const unresolved=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.match(visibleText(unresolved),/认证刷新未取得新凭据/);
    assert.match(visibleText(unresolved),/本次没有继续查询配额/);
    assert.equal(action(unresolved,'probe').hidden,true,'unchanged rejected credentials must not offer ordinary quota retry');
    assert.match(unresolved.textContent,/客户端诊断摘录：fixture refresh detail/);
    assert.match(unresolved.textContent,/不作为上游错误分类/);
    current.account.login_recovery={pause_id:current.pause.id,operation_id:'original-operation',account_id:'fixture-id',account_label:'fixture@example.test'};
    const canLogin=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.equal(action(canLogin,'reauthorize').hidden,false);
    assert(action(canLogin,'reauthorize').className.includes('btn-primary'));
    assert.match(visibleText(canLogin),/原配对设备.*官方授权页/);
    assert.match(visibleText(canLogin),/取得同身份新凭据后查询一次配额/);
    await action(canLogin,'reauthorize').click();
    assert.equal(preview.approval_action,'quota-login-recovery');
    assert.equal(submitted.mode,'reauthorize');
    assert.equal(submitted.operation_id,'original-operation');
    assert.deepEqual(preview.approval_scope.slice(-2),['reauthorize','original-operation']);
    assert.doesNotMatch(canLogin.textContent,/本次配额读取成功/,'queued login is not a successful quota observation');
    assert.match(visibleText(canLogin), /账号管理中，打开 .* 的账号卡，继续这次官方授权/);
    refuseBeforeRead=true;
    current={...current,active:null};
    const earlyRefusal=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'});await settle();
    await action(earlyRefusal,'reauthorize').click();
    assert.match(visibleText(earlyRefusal), /fixture early refusal/);
    assert.doesNotMatch(visibleText(earlyRefusal), /的账号卡，继续这次官方授权/);
    refuseBeforeRead=false;
    delete current.last_recovery_refusal;
    current={...current,active:null,pause:{id:'route-interrupted',source:{action:'login'}},
      account:{...current.account,login_recovery:{...current.account.login_recovery,pause_id:'route-interrupted'}}};
    const interrupted=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.match(visibleText(interrupted),/设备授权轮询中断/);
    assert.doesNotMatch(visibleText(interrupted),/出口确认已失效/);
    current.account.login_transport_evidence='prior_connections_only';
    const priorConnections=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.match(visibleText(priorConnections),/仅记录到此前的连接.*中断原因尚未确认/);
    assert.match(visibleText(priorConnections),/维护者核对原出站设备和 Hub 的连接记录.*账号本人完成官方授权/);
    assert.doesNotMatch(visibleText(priorConnections),/出口确认已失效/);
    assert.equal(action(priorConnections,'reauthorize').hidden,false);
    current.account.login_transport_evidence='confirmed_generation_changed';
    const confirmedChange=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.match(visibleText(confirmedChange),/认证连接.*出口确认已失效/);
    assert.doesNotMatch(visibleText(confirmedChange),/轮询中断原因尚未确认/);
    assert.equal(action(interrupted,'probe').hidden,true);
    assert.equal(action(interrupted,'reauthorize').hidden,false);
    current={...current,account:{...current.account,login_recovery:null,replacement_credential_available:true,
      credential_recovery:{pause_id:current.pause.id,operation_id:'original-operation',source_digest:'a'.repeat(64),credential_digest:'b'.repeat(64)}}};
    const savedLogin=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'}); await settle();
    assert.equal(action(savedLogin,'reauthorize').hidden,true);
    assert.equal(action(savedLogin,'probe').hidden,false);
    await action(savedLogin,'probe').click();
    assert.equal(preview.approval_action,'quota-recovery');
    assert.equal(submitted.mode,'verify_login');
    assert.equal(submitted.operation_id,'original-operation');
    assert.equal(submitted.credential_digest,'b'.repeat(64));
    assert.deepEqual(preview.approval_scope.slice(-2),['a'.repeat(64),'b'.repeat(64)]);
    assert.doesNotMatch(savedLogin.textContent,/本次配额读取成功/);
    current={...current,active:null,account:{...current.account,credential_recovery:null,replacement_credential_available:false}};
    current={...current,active:null,pause:{id:'local-commit-pause',failure:{stage:'recovery_commit',kind:'exception',error_type:'OSError'}}};
    const localCommit=repair.createRecoveryPanel('fixture-host',{getConnection:async()=> 'fixture-connection'});await settle();
    assert.match(visibleText(localCommit),/本地结清未完成/);
    assert.equal(action(localCommit,'probe').hidden,true);
    assert.equal(action(localCommit,'reauthorize').hidden,true);
    assert.match(localCommit.textContent,/错误类别：OSError/);
    current={...current,pause:{...current.pause,probe_attempt:{id:'completed-upstream-attempt'}},
      account:{...current.account,local_commit:{pause_id:current.pause.id,operation_id:'failed-local-operation'}}};
    current.account.saving_quota=true;
    const saving=repair.createRecoveryPanel('fixture-host',{});await settle();
    assert.match(visibleText(saving),/已有操作正在进行/);
    assert.equal(action(saving,'commit').hidden,true);
    const priorState = current;
    current = {...current, pause_scope:'account', account:{...current.account, quota_profile:'monitor-A'}};
    const recovery = repair.createRecoveryPanel('self', {profile:'monitor-A', pauseScope:'account',
      appendLoginControls(box, account) {
        const link = node('a'); link.textContent = '官方授权测试入口'; link.href = account.operation.browser_authorization_url;
        box.append(link);
      }});
    await settle();
    const acct = {id:'A', busy:true, account_quota_pause:current.pause,
      operation:{id:'login-1',stage:'login',recovery:{pause_id:current.pause.id},browser_authorization_url:'https://example.test/login'}};
    recovery.setRecoveryAccount(acct);
    assert.match(visibleText(recovery), /需要你完成 OpenAI 授权/);
    const link = all(recovery).find(n=>n.tag==='a' && n.textContent==='官方授权测试入口');
    assert.equal(link.href, acct.operation.browser_authorization_url);
    recovery.setRecoveryAccount({...acct});
    assert(all(recovery).includes(link), 'polling keeps the existing interactive control');
    recovery.setRecoveryAccount({...acct,operation:{...acct.operation,browser_confirmation_required:true}});
    assert.match(visibleText(recovery), /需要你确认原设备出口/);
    recovery.setRecoveryAccount({...acct,operation:{...acct.operation,stage:'reading'}});
    assert.doesNotMatch(visibleText(recovery), /官方授权测试入口/);
    assert.match(visibleText(recovery), /正在复验此账号的配额/);
    for (const other of [{...acct,id:'B'}, {...acct,operation:{...acct.operation,recovery:{pause_id:'older'}}}, null]) {
      recovery.setRecoveryAccount(other);
      assert.doesNotMatch(visibleText(recovery), /官方授权测试入口/);
    }
    current = priorState;
    delete current.account.saving_quota;
    let saved=0;
    const resumable=repair.createRecoveryPanel('fixture-host',{onSaved:()=>saved++});await settle();
    assert.equal(action(resumable,'commit').hidden,false);
    assert(action(resumable,'commit').className.includes('btn-primary'));
    preview=null;
    await action(resumable,'commit').click();
    assert.equal(preview,null,'a local commit never previews egress or asks for an upstream confirmation');
    assert.equal(submitted.operation_id,'failed-local-operation');
    assert.equal(submitted.pause_id,'local-commit-pause');
    assert.equal(submitted.id,'fixture');
    assert.equal(submitted.mode,undefined);
    assert.equal(saved,1);
    assert.match(visibleText(resumable),/未发出上游请求/);
  }
  for (const [scenario, pinned, recheck] of [['matched',false],['missing',false],['still-paused',false],
      ['matched',true],['missing',true],['still-paused',true],['replaced',true],
      ['still-paused',false,policy('disabled','disabled')],
      ['still-paused',true,policy('enabled','native_after_use')]]) {
    const original = recheck ? {...base,pause:transportPause,...recheck} : base;
    let current={...original}, posts=0, continued=0;
    const recovery=require('./web/quota.js')({platform:{document:{createElement:node,dispatchEvent(){}},
      window:{AgentMonitor:{onPageCleanup(){},previewUpstream:async()=>"fixture-confirmation"},confirm:()=>true},fetch:async(url,options)=>{
        if(options?.method==='POST') {
          posts++;
          current={...original,pause:scenario==='still-paused'?original.pause:scenario==='replaced'?{id:'other-pause'}:null,
            active:scenario==='replaced'?{id:'other-active'}:null,
            last_recovery:scenario==='matched'?{ok:true,request:{pause_id:base.pause.id}}:null};
          throw Error('lost response');
        }
        return {ok:true,json:async()=>current};
      }},formatDate:String});
    p=recovery.createRecoveryPanel(pinned ? base.machine : 'self', {onContinue:()=>continued++,
      ...(pinned ? {machinePauseId:base.pause.id} : {})}); await settle();
    if(recheck) {
      assert(!action(p,'probe').disabled);
      assert.match(visibleText(p),/确认出口后手动检查/);
    }
    await action(p,'probe').click();
    await action(p,'read').click();
    if(scenario==='still-paused') {
      assert.match(p.textContent,/本次检查结果尚未确认/);
      assert.match(visibleText(p),/暂不再次提交/);
      assert.doesNotMatch(visibleText(p),/确认出口后手动检查/);
      assert(action(p,'continue').hidden); assert(action(p,'probe').disabled);
    } else {
      assert.match(p.textContent, pinned ? (scenario==='replaced' ? /原暂停记录已更新/ : /原暂停已结束/) : /当前没有通道暂停/);
      assert(!action(p,'continue').hidden); await action(p,'continue').click(); assert.equal(continued,1);
      if(scenario==='missing' || scenario==='replaced') assert.match(p.textContent,/未取得该次结果记录/);
      if(scenario==='matched') assert.match(p.textContent,/当次成功/);
      if(pinned && ['missing','replaced'].includes(scenario)) {
        current.last_recovery = {ok:true, request:{pause_id:'unrelated'}};
        await action(p,'read').click();
        assert.match(p.textContent,/未取得该次结果记录/);
        current.last_recovery = {ok:true, request:{pause_id:base.pause.id}};
        await action(p,'read').click();
        assert.match(p.textContent,/当次成功/);
        assert.doesNotMatch(p.textContent,/未取得该次结果记录/);
      }
    }
    assert.equal(posts,1,'neither state reconciliation nor continuation repeats a probe');
  }
  let reads=0, finish;
  const delayed=require('./web/quota.js')({platform:{document:{createElement:node,dispatchEvent(){}},
    window:{AgentMonitor:{onPageCleanup(){}}},fetch:async()=>{
      reads++;
      if(reads===1) await new Promise(resolve=>finish=resolve);
      return {ok:true,json:async()=>({...base,pause:reads===1?base.pause:null})};
    }},formatDate:String});
  p=delayed.createRecoveryPanel('self',{onContinue(){}});
  p.refresh(); finish(); await settle(); await settle();
  assert.equal(reads,2,'a state transition during a read must schedule one follow-up read');
  assert.match(p.textContent,/当前没有通道暂停/);

})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run(['node', '-e', script], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
