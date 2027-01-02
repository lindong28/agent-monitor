#!/usr/bin/env node
// Explicit development acceptance; the product has no browser-harness dependency.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import {fileURLToPath} from 'node:url';
import {spawn, execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {parseArgs} from 'node:util';
const {values:args} = parseArgs({options:{
  'agent-browser':{type:'string'}, browser:{type:'string'}, python:{type:'string'},
  'quota-comparison-only':{type:'boolean'}, 'quota-settings-only':{type:'boolean'}, 'dashboard-only':{type:'boolean'}, vendor:{type:'string'}, facade:{type:'boolean'}, 'disclosures-only':{type:'boolean'}, 'network-only':{type:'boolean'}, launchd:{type:'boolean'}, help:{type:'boolean'},
  'account-scopes-only':{type:'boolean'}, 'automatic-egress-only':{type:'boolean'},
  'native-clients-only':{type:'boolean'},
  'quota-actions-only':{type:'boolean'}, 'profile-recovery-only':{type:'boolean'},
  'recovery-network-only':{type:'boolean'},
  'failed-send-only':{type:'string'}, 'send-recovery-only':{type:'boolean'}, 'post-send-only':{type:'boolean'}, 'peer-coverage-only':{type:'boolean'},
}});
if (args.help) {
  console.log('--recovery-network-only exercises one managed recovery through a local facade and owner, including a real probe cooldown with synthetic targets.');
  console.log('--native-clients-only exercises synthetic Grok, Kimi Code and agy batches on the full dashboard through a real local facade and owner.');
  console.log('--failed-send-only disconnect --facade checks A complete, B uncertain and C unsent on the Codex owner, then continues C.');
  console.log('--failed-send-only legacy|stream|preflight|again|plain|plain-alt checks single retry, quota recovery or a second failure without replacing the batch.');
  console.log('--send-recovery-only exercises a held account and continuation of its independent original send batch.');
  console.log('--post-send-only exercises completed sends with a stable or changed device route and a synthetic Codex peer.');
  console.log('Usage: npm ci && node scripts/accept_device_connection.mjs --browser /absolute/path/to/Chrome [--python /path/to/python] [--launchd] [--disclosures-only] [--network-only] [--facade] [--dashboard-only] [--quota-settings-only] [--quota-comparison-only] [--peer-coverage-only] [--automatic-egress-only] [--quota-actions-only] [--vendor /path/to/web/vendor]\nRuns six synthetic accounts using the pinned public agent-browser CLI and an isolated headless Chrome. --network-only checks automatic system diagnostics, cache reuse, restart restoration and failure recovery using synthetic probes. --facade runs account actions through the local facade. --dashboard-only checks full overview removal and refresh with persisted synthetic state. --automatic-egress-only checks automatic-region skips and retained readings without provider requests. --quota-settings-only checks account enrollment, cancellation, persistence and disabling on the full dashboard. --agent-browser can select an alternate CLI executable. --launchd additionally creates and removes an isolated macOS test job. No provider account requests.');
  process.exit(0);
}
const repo = path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
function installedBrowserTool() {
  const shim = path.join(repo,'node_modules/.bin/agent-browser');
  // On macOS the pinned npm launcher starts Node for each of hundreds of
  // commands, then runs this same binary. Keep custom launchers intact.
  if (process.platform !== 'darwin') return shim;
  const bin = path.join(repo,'node_modules/agent-browser/bin');
  const native = path.join(bin,`agent-browser-darwin-${process.arch}`);
  try {
    if (fs.realpathSync(shim) !== path.join(bin,'agent-browser.js') ||
        fs.realpathSync(native) !== native || !fs.statSync(native).isFile()) return shim;
    fs.accessSync(native,fs.constants.X_OK);
    return native;
  } catch {
    return shim;
  }
}
const tool = args['agent-browser'] || installedBrowserTool();
assert.ok(path.isAbsolute(tool) && fs.existsSync(tool), 'Run npm ci first, or supply --agent-browser /absolute/path/to/agent-browser');
assert.ok(args.browser && path.isAbsolute(args.browser) && fs.existsSync(args.browser), 'Supply --browser /absolute/path/to/Chrome (see CONTRIBUTING.md)');
const python = args.python || path.join(repo,'.venv/bin/python');
const evidence = process.env.AGENT_MONITOR_TEST_ARTIFACTS || path.join(os.homedir(),'task-artifacts','agent-monitor','device-acceptance');
fs.mkdirSync(evidence,{recursive:true});
const root = fs.mkdtempSync(path.join(evidence,'monitor-accept-'));
// Unix-domain socket paths have a small OS limit; evidence stays in the durable root.
const sockets = fs.mkdtempSync(path.join(os.tmpdir(),'am-sock-'));
// A fresh HOME alone does not override CLI/provider/profile environment variables.
const env = {PATH:process.env.PATH || '/usr/bin:/bin', LANG:process.env.LANG || 'en_US.UTF-8',
  HOME:root, TMPDIR:root, XDG_CONFIG_HOME:path.join(root,'config'), XDG_CACHE_HOME:path.join(root,'cache'),
  CLAUDE_CONFIG_DIR:path.join(root,'.claude'), CODEX_HOME:path.join(root,'.codex'),
  AGENT_BROWSER_SOCKET_DIR:sockets, AGENT_BROWSER_IDLE_TIMEOUT_MS:'30000', AGENT_BROWSER_DEFAULT_TIMEOUT:'3000',
  AGENT_BROWSER_ARGS:'--mute-audio,--use-mock-keychain,--password-store=basic,--disable-background-networking,--disable-component-update,--disable-sync,--no-proxy-server'};
const config=path.join(root,'browser-config.json'), launcher=path.join(root,'chrome');
fs.writeFileSync(config,'{}');
// Preserve Chrome's sandbox even when the upstream CLI adds container defaults.
const quote=value=>"'"+value.replaceAll("'","'\\''")+"'";
fs.writeFileSync(launcher,`#!/bin/sh\nfor arg do\n  case "$arg" in --no-sandbox|--no-sandbox=*|--disable-setuid-sandbox|--disable-setuid-sandbox=*) echo 'Refusing sandbox-disabled browser acceptance' >&2; exit 1;; esac\ndone\nexec ${quote(args.browser)} "$@"\n`,{mode:0o700});
const execute = promisify(execFile), children = [];
const sleep = ms=>new Promise(r=>setTimeout(r,ms));
const budget = new AbortController();
let fixture, url, ownerOrigin, lifecycle, browserAttempted=false, daemonPid;
const pidFile=path.join(env.AGENT_BROWSER_SOCKET_DIR,'accept.pid');
const interrupt = signal => {
  failure ||= new Error('Acceptance interrupted by '+signal);
  budget.abort(failure);
  if (lifecycle) lifecycle.kill('SIGTERM');
};
const onInterrupt=()=>interrupt('SIGINT'), onTerminate=()=>interrupt('SIGTERM');
process.on('SIGINT', onInterrupt);
process.on('SIGTERM', onTerminate);
async function until(name, predicate, budget=10000) {
  const end=Date.now()+budget;
  do { if (await predicate()) return; await sleep(100); } while(Date.now()<end);
  throw new Error(name+' did not complete within the test observation budget');
}
async function browserCommand(argv, cleanup=false, pin=true) {
  if (!cleanup) budget.signal.throwIfAborted();
  let result;
  const started=Date.now();
  const command=argv[0]+(argv[1] && argv[0]!=='eval' ? " "+argv[1] : "");
  fs.appendFileSync(path.join(root,'commands.jsonl'),JSON.stringify({event:"start",command,at:new Date().toISOString()})+"\n");
  try {
    result=await new Promise((resolve,reject) => {
      // npm's launcher spawns a native child. Killing only the launcher leaves
      // that child holding the request socket and inherited output pipes.
      const child=spawn(tool,['--session','accept','--config',config,'--executable-path',launcher,pin?'--pin-tab':'--no-pin-tab','--json',...argv],
        {env,cwd:root,detached:true,stdio:['ignore','pipe','pipe']});
      let stdout='',stderr='',termination,killTimer;
      const signalGroup = signal => {
        if (!child.pid) return;
        try {process.kill(-child.pid,signal);} catch(error) {if(error.code!=='ESRCH') termination ||= error;}
      };
      const terminate = reason => {
        if (termination) return;
        termination=reason;
        signalGroup('SIGTERM');
        killTimer=setTimeout(()=>signalGroup('SIGKILL'),1000);
      };
      const abort=()=>terminate(budget.signal.reason || new Error('Acceptance cancelled'));
      const commandTimer=setTimeout(()=>terminate(new Error('Command exceeded its observation budget')),cleanup?10000:argv[0]==='click'?5000:35000);
      if (!cleanup) budget.signal.addEventListener('abort',abort,{once:true});
      const dispose=()=>{clearTimeout(commandTimer);clearTimeout(killTimer);budget.signal.removeEventListener('abort',abort);};
      const capture=key=>chunk=>{
        if(key==='stdout') stdout+=chunk; else stderr+=chunk;
        if(Buffer.byteLength(stdout)+Buffer.byteLength(stderr)>1024*1024) terminate(new Error('Command output exceeded its limit'));
      };
      child.stdout.on('data',capture('stdout'));child.stderr.on('data',capture('stderr'));
      child.once('error',error=>{dispose();reject(error);});
      child.once('close',(code,signal)=>{
        dispose();
        fs.appendFileSync(path.join(root,'commands.jsonl'),JSON.stringify({event:'process_closed',command,pid:child.pid,code,signal})+'\n');
        if(termination || code!==0) reject(Object.assign(termination || new Error(`Command exited ${code}`),{stdout,stderr,code,killed:!!termination}));
        else resolve({stdout,stderr});
      });
      if (!cleanup && budget.signal.aborted) abort();
    });
  } catch(error) {
    fs.appendFileSync(path.join(root,'commands.jsonl'),JSON.stringify({event:"error",command,ms:Date.now()-started,code:error.code,killed:error.killed})+"\n");
    let reason;
    try {reason=JSON.parse(error.stdout).error;} catch {}
    throw Object.assign(new Error('agent-browser '+argv[0]+': '+(reason || error.stderr?.trim() || error.message),{cause:error}),{code:error.code,killed:error.killed});
  }
  fs.appendFileSync(path.join(root,'commands.jsonl'),JSON.stringify({event:"end",command,ms:Date.now()-started})+"\n");
  const resultJSON=JSON.parse(result.stdout);
  assert.equal(resultJSON.success,true,resultJSON.error || 'agent-browser command failed');
  return resultJSON;
}
const bt=(...argv)=>browserCommand(argv);
async function read(expression) { return (await bt('eval',expression)).data.result; }
async function openEvidence(selector) {
  if (await read(`document.querySelector('${selector}').hidden`)) {
    await click('#quota-show-diagnostics',`document.querySelector('${selector} > summary').checkVisibility()`);
  }
  await click(selector+' > summary',`document.querySelector('${selector}').open`);
}
// Scrolling past the list can reveal the sticky selection shortcut and
// move the controls below it. Check the native click target after layout.
async function revealAccountControl(selector) {
  const button = `document.querySelector(${JSON.stringify(selector)})`;
  let previous;
  await until('account control reachable: '+selector,async()=>{
    const point=await read(`(() => {
      const target=${button};
      if (!target?.checkVisibility() || target.disabled) return null;
      // Scrolling can add a sticky shortcut and move the target outside
      // the viewport. Reposition before measuring, never repeat the click.
      target.scrollIntoView({block:'center',behavior:'instant'});
      const rect=target.getBoundingClientRect();
      const x=rect.x+rect.width/2, y=rect.y+rect.height/2;
      return target.contains(document.elementFromPoint(x,y)) ? JSON.stringify([x,y]) : null;
    })()`);
    const steady = point && previous === point;
    previous = point;
    return steady;
  });
}
async function click(selector, expect) {
  // Reconcile the native session with a read before dispatching the next write.
  // A verified popup effect does not imply that its CLI daemon is already idle.
  const started=Date.now();
  assert.equal(await read(`(() => {const e=document.querySelector(${JSON.stringify(selector)});return !!e && !e.disabled && !e.hidden})()`),true,'control ready: '+selector);
  console.log('Native readiness read: '+selector+' ('+(Date.now()-started)+' ms).');
  assert.notEqual(await read(expect),true,'click result must not already hold: '+selector);
  if (selector.startsWith('#codex-recovery-body ') || selector.startsWith('#quota-accounts ')
      || selector === '#codex-device-cancel') await revealAccountControl(selector);
  else await bt('scrollintoview',selector);
  let receiptError;
  try {await bt('click',selector);} catch(error) {receiptError=error;}
  // A popup can close before the CLI acknowledges the click. Never resend it:
  // the pinned original page and fixture counters establish the actual effect.
  await until('click result: '+selector,()=>read(expect));
  if(receiptError) console.log('Click receipt unavailable ('+(receiptError.killed?'timeout':receiptError.code || 'error')+'); verified its result on the pinned page without repeating the click.');
}
async function cancelSend(trigger) {
  // Closing the dialog starts a reload. Its cancellation receipt can move the next target.
  const feedback = JSON.stringify(trigger + ' + [role="status"]');
  await click('dialog[open] button:not(.btn-primary)',
    `!document.querySelector('dialog[open]') && document.querySelector(${feedback})?.textContent === '已取消，本次未发送。'`);
}
async function originalSend() {
  await bt('open', url + '/accounts?tools=1&return='+encodeURIComponent('/?quota_provider=all&quota_search=&quota_window=seven_day&quota_sort=reset&quota_credits=1&quota_history=false&account_actions=false#quota-explorer'));
  const currentBatch = async () => (await (await fetch(url+'/api/codex-accounts',
    {headers:{'X-Agent-Monitor':'codex-accounts'}})).json()).batch;
  const original = await currentBatch();
  const baselineFile = path.join(root, 'original-incident.json');
  async function incident(baseline) {
    const cmd = [path.join(repo,'scripts/verify_quota_updates.py'),'--incident','--json','--port',new URL(url).port];
    if (baseline) cmd.push('--baseline',baseline);
    try { return {code:0,report:JSON.parse((await execute(python,cmd,{env})).stdout)}; }
    catch (error) {
      if (error.code !== 1) throw error;
      return {code:1,report:JSON.parse(error.stdout)};
    }
  }
  const firstIncident = await incident();
  assert.equal(firstIncident.code,1);
  fs.writeFileSync(baselineFile,JSON.stringify(firstIncident.report));
  if (args.facade) {
    const context = await (await fetch(url+'/api/runtime-context')).json();
    assert.equal(context.statistics_source,'hub');
    assert.equal(context.hub_url,ownerOrigin);
    assert.notEqual(context.hub_url,url);
  }
  return {original, currentBatch, firstIncident, baselineFile, incident};
}

async function verifyFailedSend() {
  const preflight = args['failed-send-only']==='preflight';
  const legacy = args['failed-send-only']==='legacy';
  const plain = ['plain','plain-alt'].includes(args['failed-send-only']);
  const again = args['failed-send-only']==='again';
  let laterFile, laterFailure;
  const {original,currentBatch,firstIncident,baselineFile,incident} = await originalSend();
  const before = await stats();
  const id = before.profiles.member2;
  const ownerRead = async () => (await (await fetch(ownerOrigin+'/api/codex-accounts/observed',
    {headers:{'X-Agent-Monitor':'codex-accounts'}})).json());
  const ownerBefore = await ownerRead();
  if (args['failed-send-only'] === 'disconnect') {
    const stateOf = batch => batch.items.map(i=>i.operation.message_status);
    const counts = snapshot => [0,1,2].map(i=>snapshot.counts['member'+i+'@example.test']['turn/start']);
    assert.deepEqual(stateOf(original), ['succeeded','unknown','not_sent']);
    assert.deepEqual(counts(before),[1,1,0]);
    assert.equal(ownerBefore.upstream_pause.source.profile_id,before.profiles.member1);
    const unknown = 'article[data-id="' + before.profiles.member1 + '"]';
    await bt('reload');
    await until('uncertain result visible on return',()=>read("document.querySelector('"+unknown+"')?.innerText.includes('未知')"));
    assert.deepEqual((await currentBatch()).items, original.items);
    const response = await fetch(ownerOrigin+'/fixture/release/'+ownerBefore.upstream_pause.id,{method:'POST'});
    assert.equal(response.status,200);
    await bt('reload');
    await until('C eligible after operator release',()=>read("!!document.querySelector('#codex-batch-retry:not(:disabled)')"));
    assert.deepEqual(counts(await stats()),[1,1,0]);
    await click('#codex-batch-retry',"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
    assert.deepEqual(await read("[...document.querySelectorAll('dialog[open] .account-egress-identities li')].map(li=>li.textContent.split('（')[0])"),['member2@example.test']);
    await click('dialog[open] .btn-primary',"!document.querySelector('dialog[open]')");
    await until('only C continued',async()=>stateOf(await currentBatch())[2]==='succeeded');
    await bt('reload');
    await until('receipt retained after browser reload',()=>read("document.querySelector('#codex-send-receipt')?.textContent.includes('2/3')"));
    const persisted = await ownerRead(), after = await stats(), batch = await currentBatch();
    assert.deepEqual(stateOf(batch), ['succeeded','unknown','succeeded']);
    assert.equal(batch.id,original.id);
    assert.deepEqual(batch.items.slice(0,2),original.items.slice(0,2));
    assert.deepEqual(counts(after),[1,1,1]);
    assert.equal(persisted.accounts.find(a=>a.id===before.profiles.member1).operation.message_status,'unknown');
    assert.equal(persisted.accounts.find(a=>a.id===before.profiles.member2).operation.message_status,'succeeded');
    if (args.facade) assert.equal(after.forwarded['POST /api/codex-accounts/batch-retry'],1);
    console.log('Codex owner kept A complete and B unknown after disconnect. Only C sent after explicit release and confirmation.');
    return;
  }
  assert.equal(ownerBefore.accounts.length,10);
  assert.equal(ownerBefore.accounts.filter(a=>a.disabled).length,1);
  assert.equal(ownerBefore.upstream_pause.source.profile_id,id);
  assert.deepEqual(original.items.map(i=>i.operation.message_status),
    ['succeeded','succeeded','failed',...Array(6).fill('not_sent')]);
  assert.equal(original.items[2].profile_id,id);
  assert(firstIncident.report.incident_findings.some(f=>f.reason==='owner_paused'));
  const card = `article[data-id="${id}"]`;
  const release = `[data-reader-state="codex-account:${id}:release-send-pause"]`;
  const retry = `[data-reader-state="codex-account:${id}:send"]`;
  const expanded = `document.querySelector('${card} > details')?.open`;
  const visible = selector => read(`document.querySelector('${selector}')?.innerText`);
  const dialog = "!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')";
  const identities = () => read(`[...document.querySelectorAll('dialog[open] .account-egress-identities li')].map(li=>li.textContent.split('（')[0])`);
  await until('release control',()=>read(`!!document.querySelector('${release}')`));
  await click('#codex-pause-recovery',expanded);
  const guidance = await visible(card);
  assert.match(guidance,/另有 6 个账号尚未发送/);
  assert.equal(guidance.split('可能已消耗额度').length,2);
  assert.match(guidance,legacy ? /无法区分失败与中断.*原记录缺少具体错误原因/ : plain ? /未取得可安全识别的错误原因/ : /OpenAI.*503/);
  if (legacy) assert.doesNotMatch(guidance,/503/);
  assert.doesNotMatch(guidance,/SECRET_FIXTURE_TOKEN|发送操作 [0-9a-f-]+/);
  const technical = card+' details[data-section="diagnostics"]';
  await click(technical+' > summary',`document.querySelector('${technical}').open`);
  assert((await visible(technical)).includes(original.items[2].operation.id));
  assert.doesNotMatch(await visible(technical),/SECRET_FIXTURE_TOKEN/);  if (plain) {
    const reason = args['failed-send-only']==='plain' ? 'selected service tier' : 'requested service tier';
    const text = await visible(technical);
    assert(text.includes(reason));
    assert(text.includes('仅供排查'));
    for (const value of [text, JSON.stringify(ownerBefore)]) {
      assert.doesNotMatch(value,/SECRET_FIXTURE_TOKEN|PRIVATE_HEADER|PRIVATE_FIELD|PRIVATE_CONTAINER|PRIVATE_INPUT|PRIVATE_OUTPUT/);
      if (args['failed-send-only']==='plain') assert(value.includes('tier-marker'));
    }
    assert.equal(await read(`!!document.querySelector('${technical} img') || !!window.contextExecuted`),false);
    assert(JSON.stringify(ownerBefore.accounts.find(a=>a.id===id).operation.failure.error_context).includes(reason));
    for (const width of [1440,390]) {
      await bt('set','viewport',String(width),'900');
      assert.equal(await read('document.documentElement.scrollWidth<=innerWidth'),true);
      await bt('scrollintoview',technical);
      await bt('screenshot',path.join(root,`send-error-${width}.png`));
    }
    await bt('set','viewport','1440','1000');
    await fetch(url+'/fixture/change-send-context',{method:'POST'});
    const stale = {id,binding:ownerBefore.accounts.find(a=>a.id===id).send_recovery};
    const status = await read(`(async()=>{const r=await fetch('/api/codex-accounts/release-send-pause',{method:'POST',headers:{'Content-Type':'application/json','X-Agent-Monitor':'codex-accounts'},body:${JSON.stringify(JSON.stringify(stale))}});return r.status})()`);
    assert.equal(status,409,'changed context rejects the old confirmation through the same client API');
    assert.equal((await ownerRead()).upstream_pause.id,ownerBefore.upstream_pause.id);
    assert.deepEqual((await stats()).counts,before.counts);
    await fetch(url+'/fixture/restore-send-context',{method:'POST'});
  }
  await click(card+' > details > summary','!'+expanded);
  await click('#codex-operation-history > summary',"document.querySelector('#codex-operation-history').open");
  await click(`#codex-send-items [data-profile="${id}"]`,expanded);
  await read('window.confirm = m=>{window.confirmText=m;return false};true');
  await click(release,"!!window.confirmText");
  assert.match(await read("window.confirmText"),/共享暂停[\s\S]*自动查询[\s\S]*不会发送/);
  assert.equal((await read("window.confirmText")).includes('无法区分失败与中断'),legacy);
  assert.equal((await ownerRead()).upstream_pause.id,ownerBefore.upstream_pause.id);
  await read('window.confirm=()=>true;true');
  await click(release,`document.querySelector('${retry}')?.innerText==='仅重试此账号'`);
  assert.equal((await ownerRead()).upstream_pause,null);
  assert.deepEqual((await stats()).counts,before.counts);
  assert.equal(await visible('#codex-batch-status'),'上批发送 · 发送失败 1 · 已解除暂停，尚未重试 1');
  const interim = await incident(baselineFile);
  assert.equal(interim.report.send_recovery?.state,'released');
  await bt('reload');
  await until('release persisted',()=>read(`document.querySelector('${retry}')?.textContent==='仅重试此账号'`));
  await openAccount(id);
  await click(retry,dialog);
  assert.deepEqual(await identities(),['member2@example.test']);
  const detail = await visible('dialog[open]');
  for (const required of ['单号重试','原批次','fixture-device','192.0.2.1']) assert(detail.includes(required),required);
  assert.equal(detail.includes('原回合未确认成功'),legacy);
  await cancelSend(retry);
  assert.deepEqual((await stats()).counts,before.counts);
  if (again) {
    await click(retry,dialog);
    await click('dialog[open] .btn-primary',`!!document.querySelector('${release}') && document.querySelector('${card}').innerText.includes('重试失败')`);
    await bt('reload');
    await until('new pause persisted',()=>read(`!!document.querySelector('${release}')`));
    await click('#codex-pause-recovery',expanded);
    const second = await ownerRead();
    laterFailure = second.accounts.find(a=>a.id===id).send_retry_result;
    assert.equal(laterFailure.retry_of.failed_id,original.items[2].operation.id);
    assert.equal(laterFailure.message_status,'failed');
    assert.equal(await visible('#codex-batch-status'),'上批发送 · 发送失败 1 · 单号重试失败 1');
    assert.notEqual(second.upstream_pause.id,ownerBefore.upstream_pause.id);
    assert.equal(second.upstream_pause.source.operation_id,laterFailure.id);
    assert.deepEqual(second.batch,ownerBefore.batch);
    assert.match(await visible('#codex-pause-detail'),/单号重试再次失败/);
    assert.match(await visible(card),/错误类型与原批次相同.*503.*再单独测试/);
    assert.match(await read("document.querySelector('#codex-send-items').textContent"),/单号重试失败/);
    assert.equal((await stats()).counts['member2@example.test']['turn/start'],2);
    // Read only this isolated page's handoff, never the host clipboard.
    await read("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async t=>{window.failureCopy=t}}});true");
    const panel = '#codex-recovery-history', detail = '#codex-recovery-body .recovery-technical';
    await click(panel+' > summary', "document.querySelector('#codex-recovery-history')?.open");
    await until('send failure diagnostics',()=>read("document.querySelector('#codex-recovery-body .quota-recovery-panel')?.getAttribute('aria-busy')!=='true' && !!document.querySelector('#codex-recovery-body .recovery-technical')"));
    await click(detail+' > summary',"document.querySelector('#codex-recovery-body .recovery-technical')?.open");
    await click(detail+' [data-recovery-action=copy]',"!!window.failureCopy");
    const handoff = await read('window.failureCopy');
    await read("delete navigator.clipboard;delete window.failureCopy;true");
    assert(handoff.includes('停止阶段：发送消息'));
    assert(!handoff.includes('本次配额读取未完成'));
    assert(handoff.includes('发送阶段出现异常'));
    assert.doesNotMatch(handoff,/SECRET_FIXTURE_TOKEN|retry stream closed/);
    await click(panel+' > summary', "!document.querySelector('#codex-recovery-history')?.open");
    // Another maintainer arrives without the original incident file.
    laterFile = path.join(root,'retry-incident.json');
    fs.writeFileSync(laterFile,JSON.stringify((await incident()).report));
    await read('window.confirm=()=>true;true');
    await click(release,`document.querySelector('${retry}')?.innerText==='仅重试此账号'`);
    assert.match(await visible(card),/解除时没有发送消息/);
    assert.equal((await incident(laterFile)).report.send_recovery?.state,'released');
    assert.equal((await stats()).counts['member2@example.test']['turn/start'],2);
  }
  if (preflight) {
    await click(retry,dialog);
    await click('dialog[open] .btn-primary',`document.querySelector('${card}').innerText.includes('最近单号测试未发出消息')`);
    assert.equal((await stats()).counts['member2@example.test']['turn/start'],1);
    assert.equal((await incident(baselineFile)).report.send_recovery?.state,'not_sent');
    laterFile = path.join(root,'preflight-incident.json');
    fs.writeFileSync(laterFile,JSON.stringify((await incident()).report));
    await click('#codex-pause-recovery',"document.querySelector('#codex-recovery-body h3')?.textContent.includes('单号重试未发送')");
    await click('#codex-recovery-body [data-recovery-action="probe"]',dialog);
    await click('dialog[open] .btn-primary',"document.querySelector('#codex-recovery-body h3')?.textContent==='当前没有通道暂停'");
    const checked = await ownerRead();
    assert.equal((await stats()).recovery_reads,1);
    assert.deepEqual(checked.batch,ownerBefore.batch);
    assert.equal(checked.accounts.find(a=>a.id===id).send_retry_result.message_status,'not_sent');
    const late = await incident(laterFile);
    assert.equal(late.report.send_recovery?.state,'not_sent');
    assert(!late.report.incident_findings.some(f=>f.reason==='original_recovery_unverified'));
    assert.equal(await visible('#codex-batch-status'),'上批发送 · 发送失败 1 · 单号未发送 1');
    assert.equal((await incident(baselineFile)).report.send_recovery?.state,'not_sent');
    if (await read(expanded)) await click(card+' > details > summary','!'+expanded);
    await click('#codex-recovery-body [data-recovery-action="continue"]',expanded);
    assert.equal(await visible(retry),'仅重试此账号');
    assert.equal((await stats()).counts['member2@example.test']['turn/start'],1);
  }
  await click(retry,dialog);
  await click('dialog[open] .btn-primary',`document.querySelector('${card}').innerText.includes('重试成功')`);
  await bt('reload');
  await until('retry persisted',()=>read(`document.querySelector('${card}')?.textContent.includes('最近单号测试成功')`));
  await openAccount(id);
  assert.match(await visible(card),/原批次仍保留/);
  assert.equal(await visible('#codex-batch-status'),'上批发送 · 发送失败 1 · 单号已发送 1');
  const refreshed = await ownerRead();
  const result = refreshed.accounts.find(a=>a.id===id).send_retry_result;
  assert.equal(result.retry_of.operation_id,original.items[2].operation.id);
  assert.equal(result.message_status,'succeeded');
  assert.equal(result.quota_status,'observed');
  assert.deepEqual(refreshed.batch,ownerBefore.batch);
  assert.deepEqual(await currentBatch(),original);
  const final = await incident(baselineFile);
  assert.equal(final.code,1);
  assert.equal(final.report.send_recovery?.state,'succeeded');
  assert.equal(final.report.send_recovery.attempts,preflight || again ? 2 : 1);
  if (preflight) {
    const late = await incident(laterFile);
    assert.equal(late.report.send_recovery?.state,'succeeded');
    assert.equal(late.report.send_recovery.retry,final.report.send_recovery.retry);
    assert.equal(late.report.incident.recovery.result.message,'not_sent');
    assert.deepEqual(late.report.incident_findings,final.report.incident_findings);
  }
  if (again) {
    const later = await incident(laterFile);
    const savedFailure = refreshed.accounts.find(a=>a.id===id).last_failure;
    assert.equal(savedFailure.id,laterFailure.id);
    assert(JSON.stringify(savedFailure.failure.error_context).includes('retry stream closed'));
    const history = card+' details[data-section="history"]';
    if (!(await read(`document.querySelector('${history}').open`))) {
      await click(history+' > summary', `document.querySelector('${history}').open`);
    }
    const previous = await visible(history);
    assert(previous.includes('initial stream closed'));
    assert(previous.includes(laterFailure.id));
    assert.equal(previous.split('retry stream closed').length,2);
    assert.doesNotMatch(previous,/SECRET_FIXTURE_TOKEN/);
    assert.equal(result.retry_of.failed_id,laterFailure.id);
    assert.equal(later.report.send_recovery?.state,'succeeded');
    assert.notEqual(later.report.send_recovery.operation,final.report.send_recovery.operation);
    assert.equal(later.report.send_recovery.retry,final.report.send_recovery.retry);
    assert.deepEqual(later.report.incident_findings,final.report.incident_findings);
    assert.match(await read("document.querySelector('#codex-send-items').textContent"),/单号已发送/);
  }
  assert.deepEqual(final.report.incident_findings.map(f=>f.reason).sort(),[...Array(6).fill('not_sent'),'send_not_confirmed']);
  await click('#codex-batch-retry',dialog);
  assert.deepEqual((await identities()).sort(),[3,4,5,6,7,8].map(i=>'member'+i+'@example.test'));
  await cancelSend('#codex-batch-retry');
  const after = await stats();
  for (const [email,calls] of Object.entries(after.counts)) {
    if (email!=='member2@example.test') assert.deepEqual(calls,before.counts[email]);
    else {
      assert.equal(calls['turn/start'],again ? 3 : 2);
      assert.equal(calls['account/rateLimits/read'],before.counts[email]['account/rateLimits/read']+(preflight || again ? 3 : 2));
    }
  }
  if (args.facade) {
    assert.equal(after.forwarded['POST /api/codex-accounts/release-send-pause'],again || plain ? 2 : 1);
    assert.equal(after.forwarded['POST /api/codex-accounts/retry-send'],preflight || again ? 2 : 1);
    if (preflight) assert.equal(after.forwarded['POST /api/quota-recovery'],1);
    assert(after.forwarded['GET /api/codex-accounts/receipts']>0);
  }
  console.log('Single retry, cancellation, owner receipt, original 2/1/6 and six continuation targets verified.');
  if (again) {
    // Exercise the confirmed continuation on the isolated peer after recovery.
    const pending = [3,4,5,6,7,8].map(i=>'member'+i+'@example.test');
    await click('#codex-batch-retry',dialog);
    assert.deepEqual((await identities()).sort(),pending);
    await click('dialog[open] .btn-primary',"!document.querySelector('dialog[open]')");
    await until('remaining members finish',async()=>{
      const batch = await currentBatch();
      return batch.items.slice(3).every(i=>i.operation?.message_status==='succeeded');
    });
    await bt('reload');
    await until('continued receipt loaded',()=>read("document.querySelector('#codex-send-receipt')?.textContent.includes('8/9')"));
    const continued = await currentBatch();
    assert.equal(continued.id,original.id);
    assert.deepEqual(continued.items.map(i=>i.profile_id),original.items.map(i=>i.profile_id));
    assert.deepEqual(continued.items.slice(0,3),original.items.slice(0,3));
    const ownerAfter = await ownerRead();
    assert.equal(ownerAfter.upstream_pause,null);
    assert.equal(ownerAfter.accounts.find(a=>a.id===id).send_retry_result.id,result.id);
    const counted = await stats();
    for (const email of pending) assert.equal(counted.counts[email]['turn/start'],1);
    for (const [email,calls] of Object.entries(counted.counts)) {
      if (!pending.includes(email)) assert.deepEqual(calls,after.counts[email]);
    }
    for (const baseline of [baselineFile,laterFile]) {
      const closed = await incident(baseline);
      assert.deepEqual(closed.report.incident_findings.map(f=>f.reason),['send_not_confirmed']);
      assert.equal(closed.report.send_recovery?.state,'succeeded');
      assert.equal(closed.report.send_recovery.retry,final.report.send_recovery.retry);
    }
    assert.equal(await visible('#codex-batch-status'),'上批发送 · 发送失败 1 · 单号已发送 1');
    console.log('Confirmed continuation sent only the six pending messages. Both recovery baselines still match.');
  }
}

async function openAccount(id) {
  const detail = `article[data-id="${id}"] > details`;
  const expanded = `document.querySelector('${detail}')?.open`;
  if (!(await read(expanded))) await click(detail+' > summary', expanded);
}
async function clearSelection() {
  await click('#codex-select-none',"document.querySelector('#codex-select-none').hidden && !document.querySelector('.codex-account-card input:checked')");
}
async function inView(selector) {
  return read(`(() => {
    const e=document.querySelector(${JSON.stringify(selector)});
    if (!e?.checkVisibility()) return false;
    const r=e.getBoundingClientRect();
    return r.top>=0 && r.bottom<=innerHeight && e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
  })()`);
}
async function stats() { return (await fetch(url+'/fixture/stats',{signal:AbortSignal.timeout(3000)})).json(); }
async function configure(value) { const r=await fetch(url+'/fixture/config',{method:'POST',body:JSON.stringify(value),signal:AbortSignal.timeout(3000)}); assert.equal(r.status,200); }
async function startFixture() {
  const command = args['native-clients-only'] ? [path.join(repo,'tests/fixtures/client_accounts_ui.py'),'--artifacts',root,'--vendor',args.vendor || path.join(repo,'web/vendor')] :
    args['recovery-network-only'] ? [path.join(repo,'tests/fixtures/recovery_network_ui.py'),path.join(root,'recovery'),args.vendor || path.join(repo,'web/vendor')] :
    args['failed-send-only'] ? [path.join(repo,'tests/fixtures/codex_accounts_ui.py'),'--failed-send',args['failed-send-only'],...(args.facade?['--facade']:[])] :
    args['send-recovery-only'] ? [path.join(repo,'tests/fixtures/codex_accounts_ui.py'),'--send-recovery',...(args.facade?['--facade']:[])] :
    args['post-send-only'] ? [path.join(repo,'tests/fixtures/codex_accounts_ui.py'),'--post-send'] :
    args['network-only'] ? [path.join(repo,'tests/fixtures/network_cache_ui.py'),'--artifacts',root] : (args['quota-comparison-only'] || args['quota-settings-only'] || args['automatic-egress-only'] || args['peer-coverage-only']) ? [path.join(repo,'tests/fixtures/quota_settings_ui.py'),'--artifacts',root,'--vendor',args.vendor || path.join(repo,'web/vendor'), ...(args['quota-comparison-only'] ? ['--comparison'] : args['automatic-egress-only'] ? ['--automatic-egress'] : args['peer-coverage-only'] ? ['--peer-coverage'] : ['--periodic-use'])] : args['dashboard-only'] ? [path.join(repo,'tests/fixtures/local_network_ui.py'),'--artifacts',root,'--vendor',args.vendor || path.join(repo,'web/vendor')] : [path.join(repo,'tests/fixtures/account_egress_ui.py'),'--loopback',...(args.facade?['--facade']:[])];
  if (args['quota-settings-only'] && args.facade) command.push('--facade');
  if (args['profile-recovery-only']) command.push('--profile-recovery');
  if (args['quota-actions-only'] || args['profile-recovery-only']) command.push('--overview','--vendor',args.vendor || path.join(repo,'web/vendor'));
  fixture=spawn(python,command,{env,cwd:repo,stdio:['ignore','pipe','pipe']});
  children.push(fixture);
  let line='',error='';
  fixture.on('error',e=>{failure=e;});
  fixture.stdout.on('data',b=>line+=b);
  fixture.stderr.on('data',b=>error+=b);
  await until('fixture startup',()=>{if(failure)throw failure;if(fixture.exitCode!==null)throw new Error('Fixture failed: '+error);return line.includes('\n');});
  const started=JSON.parse(line.split('\n')[0]);
  url=started.url || started.local_origin;
  ownerOrigin=started.hub_origin;
  if (args['failed-send-only']) assert.equal(new URL(ownerOrigin).hostname,'127.0.0.1');
  assert.equal(new URL(url).hostname,'127.0.0.1');
}
async function stopChildren() {
  if(url && fixture?.exitCode===null) {
    try { await fetch(url+'/fixture/stop',{method:'POST',body:'{}',signal:AbortSignal.timeout(2000)}); } catch {}
  }
  for(const p of children) {
    if(p.exitCode===null && p.signalCode===null) p.kill('SIGTERM');
    await until('owned child exit',()=>p.exitCode!==null || p.signalCode!==null,2000).catch(async()=>{
      p.kill('SIGKILL'); await until('owned child kill',()=>p.exitCode!==null || p.signalCode!==null,2000);
    });
  }
  if(daemonPid) {
    await until('owned browser daemon exit',()=>{
      try{process.kill(daemonPid,0);return false;}catch(e){if(e.code==='ESRCH')return true;throw e;}
    },10000);
  }
}
const acceptanceBudgetMs=args['network-only'] ? 60000 : 240000;
const timer=setTimeout(()=>{
  budget.abort(new Error(`Browser acceptance exceeded its ${acceptanceBudgetMs/1000} second test budget`));
  failure ||= budget.signal.reason;
},acceptanceBudgetMs);
let failure;
try {
  if (args['native-clients-only']) console.log('Checking native client accounts with synthetic provider responses on an isolated owner and a local dashboard.');
  else if (args['recovery-network-only']) console.log('Checking the owner receipt, route change and cooldown through the local dashboard.');
  else if (args['quota-comparison-only']) console.log('Comparing nine accounts on the dashboard at three viewport widths.');
  else if (args['peer-coverage-only']) console.log('Checking current and expired peer coverage on the overview and settings pages.');
  else if (args['failed-send-only']) console.log('Checking failed turn recovery on isolated synthetic profiles.');
  else if (args['post-send-only']) console.log('Checking completed sends and bounded quota reads in the isolated account UI.');
  else console.log(args['automatic-egress-only'] ? 'Checking automatic-region skips on the full dashboard; provider execution is disabled.' : args['quota-settings-only'] ? 'Checking full dashboard quota settings with isolated accounts and provider execution disabled.' : args['dashboard-only'] ? 'Checking the full dashboard with isolated persisted account records; provider calls are disabled.' : args['network-only'] ? 'Checking synthetic system diagnostics in an isolated browser; provider calls are disabled by the fixture.' : 'Checking six synthetic accounts in an isolated browser; provider calls are disabled by the fixture.');
  await startFixture();
  assert.equal((await fetch(url,{signal:AbortSignal.timeout(3000)})).status,200,'fixture page reachable');
  browserAttempted=true;
  await bt('open',url);
  daemonPid=Number(fs.readFileSync(pidFile,'utf8'));
  assert.ok(Number.isInteger(daemonPid) && daemonPid>1,'owned daemon identity');
  // In agent-browser 0.39.4 a local launch does not apply the initial pin to
  // BrowserManager. Toggle it before any popup exists to bind the original tab.
  await browserCommand(['get','url'],false,false);
  assert.equal((await bt('get','url')).data.url,new URL(url).href,'pinned fixture origin');
  console.log('Isolated browser opened the local fixture.');
  if (args['native-clients-only']) {
    const {verifyNativeClients} = await import('./accept_native_clients.mjs');
    await verifyNativeClients({url, stats, read, bt, click, until});
  } else if (args['recovery-network-only']) {
    const {verifyRecoveryNetwork} = await import('./accept_recovery_network.mjs');
    await verifyRecoveryNetwork({url, ownerOrigin, stats, configure, read, bt, click, until, openAccount});
  } else if (args['failed-send-only']) {
    await verifyFailedSend();
  } else if (args['send-recovery-only']) {
    const {original,currentBatch,firstIncident,baselineFile,incident} = await originalSend();
    assert(firstIncident.report.incident_findings.some(f=>f.reason==='pre_send_read_pending'));
    const accounts = (await (await fetch(url+'/api/codex-accounts',
      {headers:{'X-Agent-Monitor':'codex-accounts'}})).json()).accounts;
    const held = accounts.find(a=>a.email==='quota@example.test');
    assert.equal(original.items.length,8);
    assert(original.items.every(i=>i.operation.message_status==='not_sent' && i.profile_id!==held.id));
    const card = `article[data-id="${held.id}"]`;
    await openAccount(held.id);
    const clear = `[data-reader-state="codex-account:${held.id}:clear-quota-hold"]`;
    const before = (await stats()).counts;
    await read('window.confirm = message => {window.fixturePrompt = message; return false}; true');
    await click(clear,"!!window.fixturePrompt");
    assert(await read(`!!document.querySelector('${clear}')`));
    assert.deepEqual((await stats()).counts,before);
    await read('window.confirm = message => {window.fixturePrompt = message; return true}; true');
    await click(clear,`document.querySelector('${card}').innerText.includes('当前额度未知')`);
    assert(await read("window.fixturePrompt.includes('quota@example.test')"));
    assert.deepEqual((await stats()).counts,before);
    if (args.facade) assert.equal((await stats()).forwarded['POST /api/codex-accounts/clear-quota-hold'],1);
    await bt('reload');
    await until('cleared account persisted',()=>read(`document.querySelector('${card}')?.innerText.includes('当前额度未知')`));
    await openAccount(held.id);
    const history = card+' details[data-section="history"]';
    if (!(await read(`document.querySelector('${history}').open`))) {
      await click(history+' > summary', `document.querySelector('${history}').open`);
    }
    assert(await read(`document.querySelector('${history}').innerText.includes('工作区成员额度已耗尽')`));
    const probe = '#codex-recovery-body [data-recovery-action="probe"]';
    await click('#codex-pause-recovery',"document.querySelector('#codex-recovery-body h3')?.textContent.includes('发送前配额检查失败')");
    const dialogReady = "!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')";
    await click(probe,dialogReady);
    await click('dialog[open] .btn-primary',"document.querySelector('#codex-recovery-body [role=status]:last-of-type')?.textContent.includes('失效') || [...document.querySelectorAll('#codex-recovery-body [role=status]')].some(e=>e.textContent.includes('失效'))");
    assert.equal((await stats()).recovery_reads,0);
    assert.deepEqual((await currentBatch()).items, original.items);
    assert.equal((await fetch(url+'/fixture/stabilize',{method:'POST'})).status,200);
    await click(probe,dialogReady);
    await click('dialog[open] .btn-primary',"document.querySelector('#codex-recovery-body h3')?.textContent==='当前没有通道暂停'");
    assert.equal((await stats()).recovery_reads,1);
    const interim = await incident(baselineFile);
    fs.writeFileSync(path.join(root,'recovered-incident.json'),JSON.stringify(interim.report));
    assert.equal(interim.code,1);
    assert.deepEqual(interim.report.incident_findings.map(f=>f.reason),Array(8).fill('not_sent'));
    const checked = await currentBatch();
    assert.equal(checked.id,original.id);
    assert.equal(checked.items[0].operation.id, original.items[0].operation.id);
    assert(checked.items.every(i=>i.operation.message_status==='not_sent'));
    await click('#codex-recovery-body [data-recovery-action="continue"]',"document.activeElement?.id==='codex-batch-retry'");
    await click('#codex-batch-retry',dialogReady);
    assert.equal(await read("document.querySelectorAll('dialog[open] .account-egress-identities li').length"),8);
    await cancelSend('#codex-batch-retry');
    assert.deepEqual((await stats()).counts,before);
    await click('#codex-batch-retry',dialogReady);
    await click('dialog[open] .btn-primary',"!document.querySelector('dialog[open]')");
    await until('original eight members completed',async()=>(await currentBatch()).items.every(i=>i.operation.message_status==='succeeded'));
    await bt('reload');
    await until('completed receipt after reload',()=>read("document.querySelector('#codex-send-receipt')?.textContent.includes('8/8')"));
    const finished=await currentBatch();
    assert.equal(finished.id,original.id);
    assert.deepEqual(finished.items.map(i=>i.profile_id),original.items.map(i=>i.profile_id));
    const finalIncident = await incident(baselineFile);
    fs.writeFileSync(path.join(root,'completed-incident.json'),JSON.stringify(finalIncident.report));
    assert.equal(finalIncident.code,0,JSON.stringify(finalIncident.report.incident_findings));
    assert.deepEqual(finalIncident.report.incident_findings,[]);
    const wrongPause = path.join(root,'different-incident.json');
    const wrong = structuredClone(firstIncident.report);
    wrong.incident.pause = 'unrelated-pause';
    fs.writeFileSync(wrongPause,JSON.stringify(wrong));
    const other = await incident(wrongPause);
    assert.equal(other.code,1);
    assert(other.report.incident_findings.some(f=>f.reason==='original_recovery_unverified'));
    const counted = await stats();
    if (args.facade) {
      for (const action of ['GET /api/codex-accounts/receipts','POST /api/quota-recovery','POST /api/codex-accounts/batch-retry']) {
        assert(counted.forwarded[action] > 0, action);
      }
    }
    const counts=counted.counts;
    for (const [email,calls] of Object.entries(counts)) assert.equal(calls['turn/start'],email.startsWith('member')?1:0,email);
    console.log('Retained quota refusal and original eight members checked through pause, reconnection, recovery and separate send confirmation.');
  } else if (args['post-send-only']) {
    const {profiles} = await stats();
    for (const name of ['stable','changed']) {
      const card = `article[data-id="${profiles[name]}"]`;
      const send = `[data-reader-state="codex-account:${profiles[name]}:send"]`;
      await until('selected fixture account',()=>read(`!!document.querySelector('${send}')`));
      await openAccount(profiles[name]);
      await click(send,"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
      assert(await read("document.querySelector('dialog[open]').innerText.includes('自动补读一次')"));
      await click('dialog[open] .btn-primary',"!document.querySelector('dialog[open]')");
      const outcome = name === 'stable' ? '自动补读已取得配额' : '代理路径已变化';
      const finished = `document.querySelector('${card} .account-last-result')?.innerText.includes('已发送') && !document.querySelector('${card} [data-reader-state$=":send"]')?.closest('[aria-busy=true]')`;
      await until('original account result',()=>read(finished));
      await bt('reload');
      await until('saved result after reload',()=>read(finished));
      await openAccount(profiles[name]);
      for (const group of ['history','diagnostics']) {
        const block = card + ' details[data-section="' + group + '"]';
        if (await read(`document.querySelector('${block}')?.open === false`)) {
          await click(block+' > summary', `document.querySelector('${block}').open`);
        }
      }
      const details = await read(`document.querySelector('${card} details').innerText`);
      assert(details.includes(outcome), `${name}: expected '${outcome}' in the saved account result`);
      assert.match(details, /上批发送 · 发送成功 · 开始于/);
      assert(details.includes('RPC -32603'), 'the original error is visible on the affected account');
      if (name === 'stable') {
        const resetTime = await read('window.AgentMonitor.formatDate(new Date(1900000003 * 1000).toISOString())');
        assert(details.includes(resetTime), 'the card shows the post-send reset time');
      } else {
        await click('#codex-pause-recovery',"document.querySelector('#codex-recovery-body').innerText.includes('只补读该账号的配额')");
        assert(await read("document.querySelector('#codex-recovery-body').innerText.includes('changed@example.test')"));
        assert(await read("[...document.querySelectorAll('#codex-recovery-body button')].some(b=>b.checkVisibility() && !b.disabled && b.textContent==='确认出口并检查配额')"));
      }
    }
    const {methods} = await stats();
    for (const name of ['stable','changed']) {
      const calls = methods[name];
      const turn = calls.indexOf('turn/start');
      assert.equal(calls.filter(m=>m==='turn/start').length,1);
      assert.equal(calls.slice(0,turn).filter(m=>m==='account/rateLimits/read').length,1);
      assert.deepEqual(calls.slice(turn+1),Array(name==='stable'?2:1).fill('account/rateLimits/read'));
      console.log(`${name}: one turn, ${calls.length-turn-1} post-send quota RPC(s); account result verified.`);
    }
  } else if (args['profile-recovery-only']) {
    const sourceRow = id => 'tr[data-account-id="workspace-' + id + '"]';
    const sourceLink = id => sourceRow(id) + ' a[href*="pause="]';
    const panel = '#quota-diagnostic-table .quota-recovery-panel';
    const button = name => panel + ' [data-recovery-action="' + name + '"]';
    await until('overview shows each affected account',()=>read(`!!document.querySelector('${sourceLink(1)}')`));
    assert.match(await read(`document.querySelector('${sourceLink(0)}').innerText`), /monitor-00000000-0000-4000-8000-000000000000/);
    assert.match(await read(`document.querySelector('${sourceLink(1)}').innerText`), /monitor-team/);
    assert.equal(await read(`!!document.querySelector('${sourceLink(2)}')`), false);
    await click(sourceLink(1),`document.querySelector('${panel} h3')?.innerText==='认证刷新未取得新凭据'`);
    assert.match(await read(`document.querySelector('${panel}').innerText`), /fixture-hub.*monitor-team.*fixture1@example.test/);
    assert.equal(await read(`document.querySelector('${button('probe')}').checkVisibility()`), false);
    assert.deepEqual((await stats()).scoped_reads,['monitor-team']);
    const oldLink=(await bt('get','url')).data.url;
    await configure({wrong_identity:true});
    await click(button('read'),`document.querySelector('${panel}').textContent.includes('目标机器或账号来源已变化')`);
    assert.equal(await read(`document.querySelector('${button('probe')}').checkVisibility()`), false);
    await configure({wrong_identity:false,replacement:'monitor-team'});
    await click(button('read'),`document.querySelector('${panel} h3').innerText==='已检测到此账号的新凭据'`);
    assert.deepEqual((await stats()).recoveries,[]);
    await click(button('probe'),"!!document.querySelector('dialog.account-egress-dialog[open] .btn-primary:not(:disabled)')");
    // Cancelling closes the dialog before the original panel finishes its status read.
    await click('dialog.account-egress-dialog button:not(.btn-primary)',
      `!document.querySelector('dialog[open]') &&
       document.querySelector('${panel}')?.getAttribute('aria-busy')==='false' &&
       document.querySelector('${panel}').innerText.includes('已取消检查') &&
       document.querySelector('${button('probe')}:enabled')?.checkVisibility()`);
    assert.equal(await read(`document.querySelector('${panel} .recovery-target').innerText`),
      '检查对象：fixture-hub · fixture1@example.test');
    const cancelled = await stats();
    assert.equal(cancelled.scoped_reads.at(-1),'monitor-team');
    assert.deepEqual(cancelled.recoveries,[]);
    await click(button('probe'),"!!document.querySelector('dialog.account-egress-dialog[open] .btn-primary:not(:disabled)')");
    assert.match(await read("document.querySelector('dialog.account-egress-dialog[open] .account-egress-identities').innerText"), /fixture1@example\.test.*配置 monitor-team/);
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${panel} h3')?.innerText==='此账号当前没有配额暂停'`);
    const recorded=(await stats()).recoveries;
    assert.equal(recorded.length,1);
    assert.deepEqual([recorded[0].profile,recorded[0].account_label,recorded[0].mode,recorded[0].pause_scope],
      ['monitor-team','fixture1@example.test',undefined,'profile']);
    await bt('open',url);
    await until('restored overview',()=>read(`!!document.querySelector('${sourceLink(0)}')`));
    assert.equal(await read(`!!document.querySelector('${sourceLink(1)}')`), false);
    await click(sourceLink(0),`document.querySelector('${panel} h3')?.innerText==='认证刷新未取得新凭据'`);
    assert.match(await read(`document.querySelector('${panel}').innerText`), /monitor-00000000-0000-4000-8000-000000000000.*fixture0@example.test/);
    const entry = '#quota-diagnostic-table [data-codex-pause-id="'+'1'.repeat(32)+'"]';
    assert(await read("document.querySelector('#quota-diagnostic-table .quota-failure-details').open"));
    await click(entry+' > button',`document.querySelector('${entry} .quota-recovery-panel h3')?.innerText==='认证刷新未取得新凭据'`);
    assert.match(await read(`document.querySelector('${entry} .quota-recovery-panel').innerText`), /monitor-00000000-0000-4000-8000-000000000000.*fixture0@example.test/);
    await bt('open',oldLink);
    await until('closed historical link',()=>read("document.querySelector('#quota-diagnostic-table')?.textContent.includes('暂停记录已更新。请在概览中查看该账号的最新配额与恢复入口')"));
    assert.equal(await read(`!!document.querySelector('[data-quota-recovery-target]')`),false,'stale scoped link never opens a shared or different account target');
    assert.equal((await stats()).recoveries.length,1);
    await bt('open',url);
    await until('native login has a distinct target',()=>read(`!!document.querySelector('${sourceLink(3)}')`));
    assert.match(await read(`document.querySelector('${sourceLink(3)}').innerText`), /原生 Codex/);
    await click(sourceLink(3),`document.querySelector('${panel} h3')?.innerText==='认证刷新未取得新凭据'`);
    assert.match(await read(`document.querySelector('${panel}').innerText`), /fixture-hub.*原生 Codex.*fixture3@example.test/);
    await configure({changed_event:true});
    await click(button('read'),`document.querySelector('${panel} h3').innerText==='原暂停记录已更新'`);
    assert.equal(await read(`document.querySelector('${button('probe')}').checkVisibility()`), false);
    await configure({changed_event:false,replacement:''});
    await click(button('read'),`document.querySelector('${panel} h3').innerText==='已检测到此账号的新凭据'`);
    await click(button('probe'),"!!document.querySelector('dialog.account-egress-dialog[open] .btn-primary:not(:disabled)')");
    assert.match(await read("document.querySelector('dialog.account-egress-dialog[open] .account-egress-identities').innerText"), /fixture3@example\.test.*原生 Codex/);
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${panel} h3')?.innerText==='此账号当前没有配额暂停'`);
    const receipt = await stats();
    assert.equal(receipt.recoveries.length,2);
    assert.deepEqual([receipt.recoveries[1].pause_scope, receipt.recoveries[1].profile,
      receipt.recoveries[1].account_label, receipt.recoveries[1].pause_id], ['native','','fixture3@example.test','4'.repeat(32)]);
    assert.deepEqual(receipt.cleared_scopes,['1','3']);
    if (args.facade) {
      assert.equal(receipt.forwarded['POST /api/quota-recovery'],2);
      assert.ok(receipt.forwarded['GET /api/quota-recovery']>=2);
    }
    await bt('open',url);
    await until('remaining named source',()=>read(`!!document.querySelector('${sourceLink(0)}')`));
    assert.equal(await read(`!!document.querySelector('${sourceLink(3)}')`), false);
    console.log('PASS: named and native holds have distinct links. Changed identity and event blocked. Replacement checks were confirmed and saved for two exact sources. An unrelated hold survived reload.');
  } else if (args['quota-actions-only']) {
    const row='tr[data-account-id="workspace-0"]', refresh=row+' .quota-account-links button';
    await until('overview quota actions',()=>read(`!!document.querySelector('${refresh}') && !document.querySelector('${refresh}').disabled`));
    await until('overview retains tied account denial',()=>read(`document.querySelector('tr[data-account-id="workspace-2"] .quota-assessment')?.innerText.includes('使用受限')`));
    assert(!await read("document.querySelector('#quota-accounts').innerText.includes('管理账号')"));
    assert(!await read("document.querySelector('#quota-accounts').innerText.includes('查询受限，请查看账号')"));
    assert(await read("document.querySelector('tr[data-account-id=\"workspace-5\"] .quota-account-links button').disabled"));
    const hold = '#quota-channel-pause';
    assert(!await read(`document.querySelector('${hold}')?.checkVisibility()`));
    await configure({paused:true});
    await bt('open',url);
    await until('shared hold without a verified schedule',()=>read(`document.querySelector('${hold}')?.checkVisibility()`));
    assert(!await read(`document.querySelector('${hold}').innerText.includes('可等待')`));
    await configure({paused:true,recovery_state:'not_selected'});
    await bt('open',url);
    await until('unselected registered login',()=>read(`document.querySelector('${hold}')?.checkVisibility()`));
    assert.doesNotMatch(await read(`document.querySelector('${hold}').innerText`),/可等待/);
    await click(hold+' a', "document.querySelector('#codex-recovery-history[open]')?.innerText.includes('登记账号未选中，本次暂停不会自动复查')");
    assert.match(await read("document.querySelector('#codex-recovery-history').innerText"),/自动刷新.*选择登记名为“portable”的账号并保存.*手动检查配额/);
    assert(await read(`document.querySelector('#codex-recovery-body [data-recovery-action="probe"]')?.checkVisibility()`));
    await configure({paused:true,recovery_state:'after_use'});
    await bt('open',url);
    await until('usage-dependent check',()=>read(`document.querySelector('${hold}')?.innerText.includes('缺少对应读数')`));
    assert.doesNotMatch(await read(`document.querySelector('${hold}').innerText`),/可等待/);
    const standby = await stats();
    await click(hold+' a', "document.querySelector('#codex-recovery-history[open]')?.innerText.includes('按使用情况复查')");
    const guidance = await read("document.querySelector('#codex-recovery-history').innerText");
    assert.match(guidance,/最早复查时间.*原机有新的使用记录.*缺少对应读数.*过期也不会触发复查.*确认出口后手动检查/s);
    assert.doesNotMatch(guidance,/等待下一次正常采集周期/);
    const viewed = await stats();
    for (const field of ['previews','recoveries','resumes','refreshes','starts']) assert.deepEqual(viewed[field],standby[field],field);
    await configure({paused:true,recovery_state:'scheduled'});
    await bt('open',url+'/?quota_provider=codex&quota_search=fixture&quota_sort=remaining_desc');
    await until('managed quota channel hold',()=>read(`document.querySelector('${hold}')?.innerText.includes('可等待')`));
    assert.match(await read(`document.querySelector('${hold}').innerText`),/fixture-hub.*通道已暂停.*暂不能手动刷新/);
    assert.equal(await read(`[...document.querySelectorAll('.quota-row')].filter(r=>r.innerText.includes('使用后的余量待更新')).length`),0);
    assert.equal(await read(`[...document.querySelectorAll('.quota-row button')].filter(b=>b.checkVisibility() && b.textContent==='刷新配额').length`),0);
    const previous = await stats();
    await click(hold+' a', "document.querySelector('#codex-recovery-history[open]')?.innerText.includes('等待下一次正常采集周期')");
    assert.match(await read("document.querySelector('#codex-recovery-history').innerText"),/最早复查时间.*符合条件才查一次。配额保存后恢复，复查失败则继续暂停/);
    assert.equal(new URL((await bt('get','url')).data.url).pathname,'/accounts');
    const after = await stats();
    for (const field of ['previews','recoveries','resumes','refreshes','starts']) assert.deepEqual(after[field],previous[field],field);
    await configure({paused:false,recovery_state:'ready'});
    const resume = '#codex-recovery-body [data-recovery-action="continue"]';
    await click('#codex-recovery-body [data-recovery-action="read"]',`document.querySelector('${resume}')?.checkVisibility()`);
    assert.equal(await read(`document.querySelector('${resume}').textContent`),'返回配额列表');
    await click(resume,`!!document.querySelector('${refresh}') && !document.querySelector('${refresh}').disabled`);
    assert.equal(await read("document.querySelector('#quota-search').value"),'fixture');
    assert.equal(await read("document.querySelector('#quota-sort').value"),'remaining_desc');
    assert(!await read(`document.querySelector('${hold}').checkVisibility()`));
    const balance=selector=>read(`document.querySelector('${selector} [data-label="7 天余量"] .quota-window-value')?.innerText`);
    const peer='tr[data-account-id="workspace-1"]';
    async function checkRefreshTarget(id) {
      const target=await read("document.querySelector('dialog[open] .account-egress-identities')?.innerText");
      assert.equal(target,`本次刷新：fixture${id}@example.test（workspace-${id}）`);
      assert.equal(await read("document.querySelector('dialog[open] button:not(.btn-primary)').innerText"),'取消');
    }
    await until('verified quota before new use',async()=>await balance(row)==='77%' && await balance(peer)==='95%');
    const toggleCredits=async()=>{
      await read("document.querySelector('#quota-compare-credits').scrollIntoView({block:'center'})");
      const checked=await read("document.querySelector('#quota-compare-credits').checked");
      await click('#quota-compare-credits', `document.querySelector('#quota-compare-credits').checked!==${checked}`);
    };
    const creditValues=()=>read(`['workspace-0','workspace-1','workspace-3','workspace-4'].map(id=>document.querySelector('tr[data-account-id="'+id+'"] [data-label="额外重置次数"] button')?.innerText)`);
    const decisions=await stats();
    const focusAcrossSnapshots = await read(`(() => {
      const ui = window.AgentMonitor;
      const original = ui.quotaSnapshot();
      const button = () => document.querySelector('${refresh}');
      button().focus();
      const before = document.activeElement;
      ui.renderQuotaAccounts(original);
      const keptAction = document.activeElement !== before && document.activeElement === button();

      const fresh = structuredClone(original);
      const account = fresh.codex.accounts.find(account => account.account_id === 'workspace-0');
      account.updated_at = new Date().toISOString();
      account.quota_observation.observed_at = account.updated_at;
      ui.renderQuotaAccounts(fresh);
      const keptRow = button().checkVisibility() && document.activeElement === button();

      const search = document.querySelector('#quota-search');
      search.focus();
      ui.renderQuotaAccounts(original);
      return [keptAction, keptRow, document.activeElement === search];
    })()`);
    assert.deepEqual(focusAcrossSnapshots,[true,true,true],'redraw retains the visible action, its row when covered, and external focus');
    for (const width of [1440,1280,390]) {
      await bt('set','viewport',String(width),'900');
      assert.doesNotMatch(await read(`document.querySelector('${row}').innerText`),/使用后的余量待更新/);
      const visible=await read(`[...document.querySelector('${row}').querySelectorAll('button')].filter(b=>b.checkVisibility() && b.innerText.trim()==='刷新配额').length`);
      assert.equal(visible,1,'the row needing a new reading names one available action with its details closed');
      assert(!await read(`document.querySelector('${row} .quota-observation-details').open`));
      assert(!await read(`document.querySelector('${row} [data-label="7 天余量"]').innerText.includes('已用')`));
      assert.equal(await read(`document.querySelector('${row} [data-label="7 天余量"] [role=meter]').getAttribute('aria-valuenow')`),'77');
      const compare = await read(`['workspace-3','workspace-4'].map(id=>{
        const item = document.querySelector('tr[data-account-id="'+id+'"]');
        const value = name => item.querySelector('[data-label="'+name+'"]').innerText;
        const button = item.querySelector('.quota-account-links button');
        return [value('套餐'),value('机器'),value('7 天余量'),button.checkVisibility() && !button.disabled];
      })`);
      assert.deepEqual(compare.map(x=>[x[0],x[1],x[3]]),[['Pro (Max)','desk · secondary',true],['Pro (More)','desk',true]]);
      assert.match(compare[0][2],/重置后待更新/);
      assert.match(compare[1][2],/未知/);
      assert(await read(`document.querySelector('${row} [data-label="额外重置次数"]').checkVisibility()`));
      assert.deepEqual(await creditValues(),['2 次','0 次','未知','上次 1 次 · 到期后待更新']);
      assert(await read(`document.querySelector('${row} [data-label="额外重置次数"]').getBoundingClientRect().right<=document.documentElement.clientWidth`));
      assert(!await read(`document.querySelector('${row} .quota-observation-details').open`));
      if (width >= 1280) {
        const layout=await read(`(() => {
          const table = document.querySelector('#quota-accounts');
          const heading = table.querySelector('#quota-credits-heading');
          const text = document.createRange();
          text.selectNodeContents(heading);
          return [table.offsetWidth <= table.parentElement.clientWidth, text.getClientRects().length];
        })()`);
        assert.deepEqual(layout,[true,1],'compare all columns with an unbroken credits heading');
        const summary=row+' .quota-observation-details > summary';
        await openEvidence(row+' .quota-observation-details');
        await until('opened details readable beside the account',()=>read(`(() => {
          const info=document.querySelector('${row} .quota-observation-details');
          const region=info.closest('.quota-table-wrap');
          return info.getBoundingClientRect().right <= region.getBoundingClientRect().right + 1;
        })()`));
        const detailText=await read(`document.querySelector('${row} .quota-observation-details').innerText`);
        assert.match(detailText,/观测时间/);
        assert.doesNotMatch(detailText,/有新使用，余量可能已变/);
        assert.doesNotMatch(detailText,/读数已覆盖最近使用/);
        await click(summary,`!document.querySelector('${row} details').open`);
      }
      await bt('scrollintoview',row);
      await bt('screenshot',path.join(root,'quota-action-credits-'+width+'.png'));
      await toggleCredits();
      assert(!await read(`document.querySelector('${row} [data-label="额外重置次数"]')?.checkVisibility()`));
      await toggleCredits();
    }
    assert.deepEqual((await stats()).refreshes,decisions.refreshes,'comparison does not refresh any account');
    assert.equal((await stats()).previews,decisions.previews,'comparison requires no provider preview');
    await click(refresh,"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
    await checkRefreshTarget('0');
    assert.equal(new URL((await bt('get','url')).data.url).pathname,'/');
    await click('dialog[open] button:not(.btn-primary)',"!document.querySelector('dialog[open]')");
    assert.deepEqual((await stats()).refreshes,[],'cancel never submits');
    assert.equal(await balance(row),'77%');
    assert.equal(await balance(peer),'95%');
    await click(refresh,"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
    await checkRefreshTarget('0');
    await click('dialog[open] .btn-primary',`document.querySelector('${row}').innerText.includes('配额已更新')`);
    assert.deepEqual((await stats()).refreshes,['0']);
    await until('same row consumed its new reading',async()=>await balance(row)==='83%');
    assert.equal(await balance(peer),'95%');
    assert(!await read(`document.querySelector('${row}').innerText.includes('使用后的余量待更新')`));
    assert(await read(`document.querySelector('${row} [data-label="5 小时余量"]').innerText.includes('93%')`));
    assert.equal(new URL((await bt('get','url')).data.url).pathname,'/');
    const visibleQuota = await read(`(() => {
      const cells = [...document.querySelector('${row}').cells];
      const field = label => document.querySelector('${row} [data-label="'+label+'"]');
      return {
        provider: field('客户端').innerText.trim(),
        columns: cells.reduce((total,cell)=>total+cell.colSpan,0),
        remaining: field('7 天余量').querySelector('.quota-window-value').innerText,
        reset: field('7 天重置').querySelector('button').checkVisibility(),
      };
    })()`);
    assert.deepEqual(visibleQuota, {provider:'Codex', columns:9, remaining:'83%', reset:true});
    assert.deepEqual(await creditValues(),['3 次','0 次','未知','上次 1 次 · 到期后待更新'],'compare the fresh response on the same account');
    await bt('screenshot',path.join(root,'quota-refresh-overview.png'));
    await bt('open',url+'/accounts');
    await click('#managed-index button', "document.querySelector('#managed-index').classList.contains('show-tools')");
    await until('account page',()=>read("!!document.querySelector('[data-reader-state=\"codex-account:1:refresh\"]')"));
    assert(!await read("document.querySelector('article[data-id=\"0\"] .account-quota-summary').checkVisibility()"));
    await openAccount('2');
    await until('account card retains tied account denial',()=>read(`document.querySelector('[data-id="2"] .quota-assessment')?.innerText.includes('使用受限')`));
    assert.match(await read("document.querySelector('[data-id=\"2\"] .account-quota-summary').innerText"),/7 天 77%.*30 天 93%/);
    assert.match(await read("document.querySelector('[data-id=\"2\"] .codex-account-reading').innerText"),/30 天/);
    await openAccount('1');
    assert.equal(await read("document.querySelector('[data-reader-state=\"codex-account:1:refresh\"]').textContent"),'刷新配额');
    await click('[data-reader-state="codex-account:1:refresh"]',"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
    await checkRefreshTarget(1);
    await click('dialog[open] .btn-primary',"!document.querySelector('dialog[open]')");
    await until('account refresh receipt',async()=> (await stats()).refreshes.length===2);
    assert.deepEqual((await stats()).refreshes,['0','1']);
    const payloads=(await stats()).preview_payloads;
    assert(payloads.every(p=>p.approval_action==='refresh' && p.approval_expected==='fixture-old'));
    assert.deepEqual(payloads.map(p=>p.profile_ids),[['0'],['0'],['1']]);
    assert(await read("document.querySelector('#codex-batch-panel').checkVisibility()"),'selection is available on entry');
    await click('#codex-select-all',"document.querySelector('#codex-selection-count').textContent.includes('已选 6 / 6')");
    assert(await read("document.querySelector('#codex-batch-next').checkVisibility()"), 'batch sending needs no second disclosure');
    assert(await read("document.querySelector('#codex-batch-next').textContent.includes('6')"));
    await bt('screenshot',path.join(root,'account-message-entry.png'));
    await clearSelection();
    await openAccount('0');
    assert(await read("document.querySelector('[data-id=\"0\"] .account-quota-summary').innerText.includes('5 小时 93%')"));
    assert.match(await read("document.querySelector('[data-id=\"0\"] .account-quota-summary').innerText"),/余量.*7 天 83%/);
    assert.equal(await read("document.querySelector('[data-id=\"0\"] .quota-assessment')?.innerText || ''"),'','both refreshed windows have future reset times');
    await openAccount('1');
    assert.match(await read("document.querySelector('[data-id=\"1\"] .quota-assessment').innerText"),/整体待核/,'primary reset time was omitted');
    const send = '[data-reader-state="codex-account:1:send"]';
    await click(send,"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
    await cancelSend(send);
    assert.deepEqual((await stats()).starts,[],'cancelling single send never submits');
    await bt('set','viewport','390','844');
    await bt('fill','#codex-account-search','no-such-account');
    assert(await inView('#codex-account-empty'),'zero matches visible beside search');
    await bt('fill','#codex-account-search','fixture1');
    assert(await read("document.querySelector('#codex-batch-panel').checkVisibility()"),'selection is available on entry');
    await click('#codex-select-all',"document.querySelector('#codex-selection-count').textContent.includes('已选 1')");
    await bt('fill','#codex-account-search','fixture0');
    assert(await read("document.querySelector('#codex-selection-count').textContent.includes('筛选外 1')"));
    await bt('screenshot',path.join(root,'accounts-narrow.png'));
    await clearSelection();
    await bt('fill','#codex-account-search','');
    assert(await read("![...document.querySelectorAll('.codex-select-account input')].some(x=>x.checked)"));
    assert(await read("document.documentElement.scrollWidth<=innerWidth"));
    await bt('screenshot',path.join(root,'accounts-narrow-list.png'));
    assert.deepEqual((await stats()).starts,[],'message entry inspected without sending');
    await bt('open',url);
    await until('account readings after both refreshes',async()=>await balance(row)==='83%' && await balance(peer)==='83%');
    assert.deepEqual(await creditValues(),['3 次','未知','未知','上次 1 次 · 到期后待更新'],'missing credit summary on a newer response does not borrow a previous zero');
    for (const id of ['3','4']) {
      const target = 'tr[data-account-id="workspace-' + id + '"]';
      const action = target + ' .quota-account-links button';
      await click(action,"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
      await checkRefreshTarget(id);
      await click('dialog[open] .btn-primary', "document.querySelector('" + target + "').innerText.includes('配额已更新')");
      await until('new weekly balance for ' + id,async()=>await balance(target)==='83%');
      assert.equal((await stats()).refreshes.at(-1),id);
      assert(!await read("document.querySelector('" + target + " [data-label=\"7 天余量\"]').innerText.includes('重置后待更新')"));
    }
    assert.deepEqual((await stats()).refreshes,['0','1','3','4']);
    assert.deepEqual((await stats()).starts,[]);
    console.log('Quota actions: 77% → 83% on the selected account, neighbour unchanged at 95%; comparing reads 3 / 0 / unknown after refresh, then 3 / unknown after the second account returned no count.');
  } else if (args['account-scopes-only']) {
    await configure({account_scopes:true});
    await bt('open',url);
    const panel='#codex-recovery-body .quota-recovery-panel';
    await until('account repair buttons',()=>read("document.querySelectorAll('[data-reader-state$=\":repair-login\"]').length===2"));
    assert.equal((await stats()).recoveries.length,0,'passive entry sends no recovery');
    assert(await read("document.querySelector('#codex-batch-panel').checkVisibility()"),'selection is available on entry');
    await click('[data-id="0"] input[type=checkbox]',"document.querySelector('[data-id=\"0\"] input[type=checkbox]').checked");
    assert.equal(await read("document.querySelector('#codex-batch-next').disabled"),true,'paused member cannot overwrite its recovery task through batch send');
    assert.match(await read("document.querySelector('#codex-batch-blocked').textContent"),/恢复此账号的额度查询/);
    await clearSelection();
    const repair=id=>`[data-reader-state="codex-account:${id}:repair-login"]`;
    await openAccount('0');
    await click(repair('0'),`document.querySelector('${panel} .recovery-target')?.textContent.includes('fixture0@example.test')`);
    assert.equal(await read(`document.querySelector('${panel} [data-recovery-action=probe]').textContent`),'刷新认证并检查配额','expired refusal offers explicit auth recovery');
    await openAccount('1');
    await click(repair('1'),`document.querySelector('${panel} .recovery-target')?.textContent.includes('fixture1@example.test')`);
    await openAccount('0');
    await click(repair('0'),`document.querySelector('${panel} .recovery-target')?.textContent.includes('fixture0@example.test')`);
    assert.deepEqual((await stats()).scoped_reads,['monitor-0','monitor-1','monitor-0']);
    const probe=panel+' [data-recovery-action=probe]';
    await click(probe,"!!document.querySelector('dialog.account-egress-dialog[open]')");
    assert.match(await read("document.querySelector('dialog[open] .account-egress-identities').textContent"),/fixture0@example\.test/);
    await click('dialog[open] button:not(.btn-primary)',`document.querySelector('${panel} [role=status]').textContent.includes('已取消检查')`);
    assert.equal((await stats()).recoveries.length,0,'cancelled preview does not initiate recovery');
    await click(probe,"!!document.querySelector('dialog.account-egress-dialog[open]')");
    await until('scoped preview ready',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${panel} h3')?.textContent==='此账号当前没有配额暂停'`);
    const observed=await stats();
    assert.equal(observed.recoveries.length,1);
    assert.equal(observed.recoveries[0].profile,'monitor-0');
    assert.equal(observed.recoveries[0].pause_scope,'account');
    assert.equal(observed.recoveries[0].mode,'renew_auth');
    assert.deepEqual(observed.cleared_scopes,['0']);
    await until('saved recovery refreshes account card',()=>read("document.querySelectorAll('[data-reader-state$=\":repair-login\"]').length===1"));
    await bt('open',url);
    await until('only B still paused',()=>read("document.querySelectorAll('[data-reader-state$=\":repair-login\"]').length===1"));
    assert.equal(await read(`!!document.querySelector('${repair('1')}')`),true);
    assert.equal(await read("document.querySelector('[data-reader-state=\"codex-account:2:refresh\"]').disabled"),false,'independent account remains queryable');
    await configure({paused:true});
    await bt('open',url);
    await until('remaining account with shared pause',()=>read(`!!document.querySelector('${repair('1')}')`));
    await openAccount('1');
    await click(repair('1'),`document.querySelector('${panel} h3')?.textContent==='账号与共享通道均已暂停'`);
    assert.match(await read(`document.querySelector('${panel}').innerText`), /设备授权轮询中断。路由桥已记录认证连接使用的出口确认已失效/);
    assert.equal(await read(`document.querySelector('${panel} [data-recovery-action=reauthorize]').hidden`), true);
    const previewsBeforeNetworkCheck = (await stats()).previews;
    await click(panel+' [data-recovery-action=network]',`document.querySelector('${panel}').innerText.includes('已过 12 秒')`);
    await configure({status_mode:'changed'});
    await click(panel+' [data-recovery-action=network]',`document.querySelector('${panel}').innerText.includes('配置代次已变化')`);
    await configure({status_mode:'legacy'});
    await click(panel+' [data-recovery-action=network]',`document.querySelector('${panel}').innerText.includes('未提供距上次变化的时长')`);
    await configure({status_mode:'ready'});
    assert.equal((await stats()).previews,previewsBeforeNetworkCheck,'reading the device history issues no public probes');
    assert.equal(await read(`document.querySelector('${probe}').disabled`),true);
    await click(panel+' [data-recovery-action=help]',`!document.querySelector('${panel} .recovery-steps').hidden`);
    assert((await read(`document.querySelector('${panel} .recovery-steps').textContent`)).includes('agent-monitor upstream-holds resume codex --pause-id '+'f'.repeat(32)));
    assert.equal((await stats()).recoveries.length,1,'layered guidance issues no automatic request or acknowledgement');
    await bt('screenshot',path.join(root,'account-scopes.png'));
    console.log('PASS: two account targets switch safely; one confirmed recovery clears only its target; reload retains the other hold; independent account remains usable. Synthetic API fixture only.');
    await configure({paused:false,saved_login:true});
    await bt('open',url);
    await until('saved login recovery target',()=>read(`!!document.querySelector('${repair('1')}')`));
    await openAccount('1');
    await click(repair('1'),`document.querySelector('${panel} h3')?.textContent==='已检测到此账号的新凭据'`);
    assert.equal(await read(`document.querySelector('${panel} [data-recovery-action=reauthorize]').hidden`),true);
    await click(probe,"!!document.querySelector('dialog.account-egress-dialog[open]')");
    await click('dialog[open] button:not(.btn-primary)',`document.querySelector('${panel} [role=status]').textContent.includes('已取消检查')`);
    assert.equal((await stats()).recoveries.length,1);
    await click(probe,"!!document.querySelector('dialog.account-egress-dialog[open]')");
    await until('saved credential preview ready',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${panel} h3')?.textContent==='此账号当前没有配额暂停'`);
    const verified=(await stats()).recoveries;
    assert.equal(verified.length,2);
    assert.equal(verified[1].mode,'verify_login');
    assert.equal(verified[1].operation_id,'retained-quota-operation');
    assert.equal(verified[1].credential_digest,'b'.repeat(64));
    assert.equal(verified[1].source_digest,'a'.repeat(64));
    await bt('open',url);
    await until('both account holds cleared after explicit actions',()=>read("document.querySelectorAll('[data-reader-state$=\":repair-login\"]').length===0"));
    assert.equal((await stats()).recoveries.length,2,'reload never repeats the verification');
    console.log('PASS: saved-login action preserves original operation and credential binding; preview cancellation sends nothing; one confirmed verification and reload retain the result. Synthetic API fixture only.');
  } else if (args['quota-comparison-only']) {
    const table='#quota-accounts', rows=table+' tr[data-account-label]';
    const rowFor=name=>rows+'[data-account-label*="'+name+'@"]';
    const labels=()=>read(`[...document.querySelectorAll('${rows}')].map(row=>JSON.parse(row.dataset.accountLabel))`);
    for (const width of [1440,1280,390]) {
      await bt('set','viewport',String(width),'900');
      await bt('open',url);
      await until('nine comparable accounts',async()=>(await labels()).length===9);
      const near=rowFor('near'), candidate=rowFor('candidate'), restricted=rowFor('restricted');
      assert.equal((await labels())[0], 'near@example.test', 'first enter chooses earliest weekly reset');
      assert.match(await read(`document.querySelector('${near}').innerText`), /89\.75%/);
      assert.match(await read(`document.querySelector('${near}').innerText`), /Claude/);
      assert.match(await read(`document.querySelector('${near} [data-label="7 天重置"]').innerText`), /6 天后重置/);
      assert(await read(`document.querySelector('${near} [data-label="5 小时重置"]').checkVisibility()`));
      assert.equal(await read(`document.querySelector('${near} [data-window="seven_day"] .quota-meter-fill').style.getPropertyValue('--quota-fill')`),'0.8975');
      assert.match(await read(`document.querySelector('${restricted}').innerText`), /受限/);
      assert.doesNotMatch(await read(`document.querySelector('${near}').innerText`), /任务运行/);
      await bt('scrollintoview','#quota-window-guide');
      await bt('screenshot',path.join(root,'quota-comparison-'+width+'.png'));
      await click('#quota-most-weekly', "document.querySelector('#quota-sort').value==='remaining_desc'");
      assert.deepEqual((await labels()).slice(0,3),['restricted@example.test','candidate@example.test','near@example.test'],
        'ties keep input order, including restricted records');
      assert.match(await read(`document.querySelector('${restricted}').innerText`), /使用受限/);
      assert.doesNotMatch(await read(`document.querySelector('${near}').innerText`), /已用/);
      const balance=near+' [data-window="seven_day"] .quota-window-value';
      await bt('focus',balance);
      const detail=`document.getElementById(document.querySelector('${balance}').getAttribute('aria-describedby'))`;
      assert.match(await read(`${detail}.checkVisibility() && ${detail}.innerText`), /余量 89\.75% · 已用 10\.25%/);
      await bt('press','Escape');
      await until('Escape dismisses only the quota detail',()=>read(`!document.hidden &&
        document.activeElement === document.querySelector('${balance}') &&
        document.activeElement.getAttribute('aria-expanded') === 'false' && !${detail}.checkVisibility()`));
      assert.match(await read(`document.querySelector('${candidate}').innerText`), /100%/);
      assert.match(await read(`document.querySelector('${candidate}').innerText`), /Codex/);
      assert(!await read(`document.querySelector('${candidate} details').open`));
      if (width>=1280) {
        await click('button[data-quota-window="seven_day"][data-quota-sort="reset"]', "document.querySelector('#quota-window').value==='seven_day' && document.querySelector('#quota-sort').value==='reset'");
        assert.equal((await labels())[0], 'near@example.test');
        await click('button[data-quota-window="five_hour"][data-quota-sort="reset"]', "document.querySelector('#quota-window').value==='five_hour' && document.querySelector('#quota-sort').value==='reset'");
      } else {
        await bt('select','#quota-sort','reset');
        assert.equal((await labels())[0], 'near@example.test');
        await bt('select','#quota-window','five_hour');
      }
      assert.equal((await labels())[0],'candidate@example.test','short-window reset compares independently');
      await bt('fill','#quota-search','member-');
      await until('six unknown short balances',async()=>(await labels()).length===6);
      assert.match(await read("document.querySelector('#quota-window-status').innerText"),/5 小时余量暂无读数/);
      assert(await read("document.querySelector('#quota-window option[value=five_hour]').disabled"));
      assert.equal(await read("document.querySelector('#quota-window').value"),'seven_day');
      assert(await read(`[...document.querySelectorAll('${rows} [data-window=five_hour]')].every(cell=>!cell.checkVisibility())`));
      assert(await read(`[...document.querySelectorAll('${rows}')].every(row=>row.getBoundingClientRect().right<=document.documentElement.clientWidth+1)`));
      if (width===390) {
        await bt('scrollintoview','#quota-window-guide');
        await bt('screenshot',path.join(root,'quota-no-short-'+width+'.png'));
        const aligned=await read(`[...document.querySelectorAll('${rows}')].every(row=>{
          const cells=[...row.querySelectorAll('.period-heading')];
          const fields=[...row.querySelectorAll('.quota-periods > div')].filter(element=>element.checkVisibility());
          return cells.map(c=>c.innerText).join('/')==='周期/剩余额度/重置时间' && fields.length===3
            && fields[0].textContent==='7 天' && fields.every((field,i)=>cells[i].checkVisibility()
            && Math.abs(field.getBoundingClientRect().top-fields[0].getBoundingClientRect().top)<2);
        })`);
        assert(aligned,'weekly values and reset share a line with the visible period and column labels');
      }
      await bt('fill','#quota-search','restricted');
      const details=restricted+' .quota-observation-details';
      await click(details+' > summary',`document.querySelector('${details}').open`);
      assert.match(await read(`document.querySelector('${details}').innerText`),/工作区成员额度已耗尽/);
    }
    assert.equal((await stats()).provider_requests,0);
  } else if (args['peer-coverage-only']) {
    const home = "#quota-accounts";
    await until('two account readings', () => read(`document.querySelectorAll('${home} tr[data-account-label]').length === 2`));
    assert(await read(`[...document.querySelectorAll('#quota-accounts [data-routine]')].every(node=>!node.checkVisibility())`));
    const reading = name => home + ' tr[data-account-label*="'+name+'@"] .quota-observation-details';
    assert.doesNotMatch(await read(`document.querySelector('${home}').innerText`), /本轮共用其他机器|新使用后再查|历史出口握手失败/);
    for (const name of ['alpha','beta']) {
      await openEvidence(reading(name));
      assert.doesNotMatch(await read(`document.querySelector('${reading(name)}').innerText`), /本轮共用其他机器|新使用后再查|历史出口握手失败/);
      await click(reading(name)+' .quota-source-link', "document.querySelector('#quota-source-details')?.innerText.includes('采集详情')");
      const evidence=await read("document.querySelector('#quota-source-details').innerText");
      assert.match(evidence,new RegExp(name+'@'));
      await click('#collection-return',`document.querySelector('${reading(name)}')?.open`);
      if (name === 'alpha') {
        assert.match(evidence, /本轮共用其他机器/);
        assert.match(evidence, /新使用后再查/);
        assert.match(evidence, /历史出口握手失败/);
      } else assert.match(evidence, /读数覆盖待复核/);
    }
    await bt('open', new URL('/collection', url).href);
    const section = '#quota-auto-settings';
    const group = section + ' [data-quota-settings-machine="fixture-machine"]';
    await until('machine settings', () => read(`!!document.querySelector('${group}')`));
    await click(section + ' > summary', `document.querySelector('${section}').open`);
    await click(group + ' > summary', `document.querySelector('${group}').open`);
    await until('settings read', () => read(`document.querySelectorAll('${group} [data-quota-profile]').length === 2`));
    const panel = await read(`document.querySelector('${group}').innerText`);
    assert.match(panel, /本机暂无待更新的使用/);
    assert.match(panel, /原生 Codex 有新使用且缺少对应读数时，才按周期查询/);
    assert.match(panel, /固定勾选后，空闲时也按周期查询.*原生登录.*正在跟随.*已授权的暂停/);
    assert.match(panel, /alpha@example.test[^\n]*同账号在其他机器取得的读数可用至/);
    assert.match(panel, /beta@example.test[^\n]*使用后的读数待更新/);
    assert.equal((await stats()).provider_requests, 0);
  } else if (args['automatic-egress-only']) {
    await until('retained quota and local statistics',()=>read("document.querySelector('#today-cost').textContent.includes('12') && document.body.innerText.includes('alpha@example.test')"));
    const row = name => 'tr[data-account-label*="'+name+'@"]';
    const visible = name => read(`document.querySelector('${row(name)}').innerText`);
    const order=await read("[...document.querySelectorAll('#quota-accounts tr[data-account-label]')].map(row=>JSON.parse(row.dataset.accountLabel))");
    assert(order.indexOf('alpha@example.test') < order.indexOf('restricted@example.test'));
    assert(order.indexOf('alpha@example.test') < order.indexOf('beta@example.test'));
    assert.match(await visible('alpha'), /未知/);
    assert.match(await visible('beta'), /上次 88%/);
    const alpha=await visible('alpha');
    assert.match(alpha, /65%/);
    assert.match(alpha, /fixture-machine/);
    assert.doesNotMatch(alpha, /读数来自|fixture-machine \/ alpha|允许普通使用/);
    assert.match(await visible('beta'), /重置后待更新/);
    assert.match(await visible('exhausted'), /0%/);
    assert.doesNotMatch(await visible('exhausted'), /配额已用尽/);
    assert.match(await visible('restricted'), /使用受限/);
    assert.match(await visible('idle'), /65%/);
    assert.doesNotMatch(await visible('later'), /使用后的余量待更新|上次查询已跳过/);
    for (const name of ['used','shared']) {
      const balance=await visible(name);
      assert.match(balance,/65%/);
      assert.match(balance,/分钟(之)?前/);
      assert.doesNotMatch(balance,/使用后的余量待更新|有新使用/);
      assert.doesNotMatch(balance,/未到期|查看诊断/);
    }
    const cycle = row('cycle');
    for (const state of ['due', 'pending', 'published']) {
      if (state !== 'due') await configure({cycle:state});
      await bt('open',url);
      await until('cycle balance',()=>read(`document.querySelector('${cycle}')?.innerText.includes('${state === 'published' ? 85 : 86}%')`));
      const text = await visible('cycle');
      if (state === 'pending') {
        assert.match(text,/本轮尚未查询.*查看诊断/);
      } else {
        assert.doesNotMatch(text,/已到期，未更新|查看诊断|超过采集周期/);
        await openEvidence(cycle+' .quota-observation-details');
      }
      await click(cycle+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('cycle@example.test')");
      const details = await read("document.querySelector('#quota-source-details').innerText");
      if (state === 'due') assert.match(details,/起可再次查询.*当前记录尚未显示到点后的查询结果/s);
      if (state === 'pending') assert.match(details,/本轮查询时间已用完，待后续采集接续/);
      if (state === 'published') {
        assert.match(details,/上次查询成功/);
        assert.doesNotMatch(details,/当前记录尚未显示到点后的查询结果|本轮查询时间已用完/);
      }
    }
    await bt('open',url);
    await until('mixed sources',()=>read(`!!document.querySelector('${row("mixed")} .quota-source-link')`));
    const mixed=await visible('mixed');
    assert.match(mixed,/fixture-machine 出口检查后已跳过.*查看诊断/);
    assert.doesNotMatch(mixed,/未到期/);
    assert.equal(await read(`document.querySelectorAll('${row("mixed")} a[href*="quota-source"]').length`),1);
    const time=row('shared')+' .quota-observation-details';
    await openEvidence(time);
    assert.match(await visible('shared'),/同机查询间隔未到期/);
    assert.equal((await visible('shared')).split('最近查询尝试').length,2);
    await click(time+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('shared@example.test')");
    assert.match(await read("document.querySelector('#quota-source-details').innerText"),/同机查询间隔未到期/);
    await bt('open',url);
    await until('return to overview',()=>read("document.body.innerText.includes('waiting@example.test')"));
    const beforeCancel=await visible('shared');
    await click('#refresh',"document.querySelector('dialog[open] button:not(.btn-primary)')");
    await click('dialog[open] button:not(.btn-primary)',"!document.querySelector('dialog[open]') && !document.querySelector('#refresh').disabled");
    assert.equal(await read("!!document.querySelector('#overview-load-error')"),false,'cancellation is not a failure');
    assert.equal(await visible('shared'),beforeCancel);
    assert.equal((await stats()).refreshes,0);
    const waiting=await visible('waiting');
    assert.doesNotMatch(waiting,/读数已超过采集周期/);
    assert.match(waiting,/网络配置变更，待自动复查.*查看诊断/);
    assert.doesNotMatch(alpha,/读数已超过采集周期/);
    await click(row('waiting')+' td > a.quota-history-note[href*="quota-source"]', "document.querySelector('#quota-source-details')?.innerText.includes('本机收到网络配置变更通知')");
    const waitingDetails=await read("document.querySelector('#quota-source-details').innerText");
    assert.match(waitingDetails,/有效读数已超过采集周期/);
    assert.match(waitingDetails,/同机查询间隔未到期/);
    assert.match(waitingDetails,/DNS.*公网出口是否改变尚未核实/);
    assert.match(waitingDetails,/未发出额度查询.*自动复查一次出口.*无需操作/);
    await bt('open',url);
    await until('native reading',()=>read("document.body.innerText.includes('native@example.test')"));
    const native=row('native')+' .quota-observation-details';
    await openEvidence(native);
    await click(native+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('native@example.test')");
    const nativeDetails=await read("document.querySelector('#quota-source-details').innerText");
    assert.match(nativeDetails,/Claude.*DNS.*未发出额度查询.*自动复查一次出口/s);
    assert.doesNotMatch(nativeDetails,/未核实提前复查的结果/);
    await bt('open',url);
    await until('unknown dispatch row',()=>read("document.body.innerText.includes('uncertain@example.test')"));
    assert.match(await visible('uncertain'),/网络配置变更，本轮未更新/);
    await click(row('uncertain')+' td > a.quota-history-note[href*="quota-source"]',
      "document.querySelector('#quota-source-details')?.innerText.includes('无法确认该账号是否已发出查询，不提前重发')");
    const uncertainDetails=await read("document.querySelector('#quota-source-details').innerText");
    assert.doesNotMatch(uncertainDetails,/待自动复查/);
    assert.match(uncertainDetails,/查询进程启动后.*不提前重发.*正常采集间隔.*历史复查.*代理设置.*出口复查通过/s);
    await bt('open',url);
    await until('recovered reading',()=>read("document.body.innerText.includes('recovered@example.test')"));
    assert.doesNotMatch(await visible('recovered'),/待自动复查|查看诊断|超过采集周期/);
    const recovered=row('recovered')+' .quota-observation-details';
    await openEvidence(recovered);
    await click(recovered+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('recovered@example.test')");
    assert.match(await read("document.querySelector('#quota-source-details').innerText"),/代理设置.*出口复查通过.*已取得新额度读数/s);
    await bt('open',url);
    await until('original overview row',()=>read("document.body.innerText.includes('alpha@example.test')"));
    const sourceDetails=row('alpha')+' .quota-observation-details';
    await openEvidence(sourceDetails);
    const source=await visible('alpha');
    assert.match(source,/来源机器：reader/);
    assert.doesNotMatch(source,/fixture-machine.*跳过/);
    await click(sourceDetails+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('采集详情')");
    assert.match(await read("document.querySelector('#quota-source-details').innerText"),/fixture-machine.*跳过/);
    const skippedGroup='#quota-diagnostic-table .quota-auto-followup:not(:has(> div:nth-of-type(3)))';
    const earlyGroup='#quota-diagnostic-table .quota-auto-followup:has(> div:nth-of-type(4))';
    await click('#quota-source-details .quota-source-actions button',
      `document.querySelector('${skippedGroup}')?.open && document.activeElement?.classList.contains('quota-event')`);
    assert.match(await read('document.activeElement.innerText'),/alpha@example.test/);
    await click('#collection-return',`document.querySelector('${sourceDetails}')?.open`);
    // Follow the visible disclosure into the two account outcomes, without a recovery action.
    assert.match(await read("document.querySelector('#today-cost').textContent"), /12/);
    await click('a[data-collection-link][href*="#quota-diagnostics"]',"!!document.querySelector('#quota-diagnostic-table')");
    await until('automatic skip disclosure',()=>read("document.querySelector('#quota-diagnostic-table')?.textContent.includes('检测到中国出口')"));
    await bt('snapshot','-i');
    assert(await read("document.querySelector('#quota-diagnostic-table .quota-failure-details').open"));
    assert.equal(await read(`document.querySelector('${skippedGroup}').open`),false);
    const compact=await read("Array.from(document.querySelectorAll('#quota-diagnostic-table .quota-auto-followup'),g=>g.innerText).join('\\n')");
    assert.match(compact,/fixture-machine.*2 条.*自动复查出口/);
    assert.match(compact,/fixture-machine.*4 条.*按需提前自动复查出口一次/);
    assert.doesNotMatch(compact,/@example.test/);
    await click(skippedGroup+' > summary',`document.querySelector('${skippedGroup}').open`);
    for (let index=0; index<2; index++) {
      const selector=`${skippedGroup} > div:nth-of-type(${index+1}) .recovery-source > summary`;
      await click(selector,`document.querySelector('${selector}').parentElement.open`);
    }
    let text=await read("document.querySelector('#quota-diagnostic-table').innerText");
    assert.match(text,/出口地区为中国/); assert.match(text,/无法确认模型服务出口地区/);
    assert.match(text,/出口检查时间/); assert.match(text,/不是额度观测时间/);
    assert.match(text,/下一个正常采集周期/); assert.doesNotMatch(text,/先处理前序机器/);

    assert.equal((await stats()).provider_requests,0);
    assert.deepEqual(await read("[...document.querySelectorAll('#quota-diagnostic-table button')].filter(b=>b.checkVisibility()).map(b=>b.innerText)"),['复制采集诊断','复制采集诊断'],'automatic skips allow copying diagnostics without a recovery action');
    await click(earlyGroup+' > summary',`document.querySelector('${earlyGroup}').open`);
    const entry=earlyGroup+' > div:nth-of-type(1) .recovery-source';
    await click(entry+' > summary',`document.querySelector('${entry}').open`);
    text=await read("document.querySelector('#quota-diagnostic-table').innerText");
    assert.match(text,/本机收到网络配置变更通知（DNS）.*未发出额度查询.*提前自动复查一次出口/);
    // Exercise the real handoff even in headless environments without clipboard access.
    await bt('eval',"Object.defineProperty(navigator,'clipboard',{configurable:true,value:undefined})");
    await click(entry+' > button',`document.activeElement === document.querySelector('${entry} textarea')`);
    const selected=await read("document.activeElement.value.substring(document.activeElement.selectionStart,document.activeElement.selectionEnd)");
    assert.match(selected,/fixture-machine.*采集诊断.*@example.test.*出口检查时间.*DNS.*准备查询进程时.*未发出额度查询.*暂无复查结果/s);
    assert.doesNotMatch(selected,/已取得新额度读数|检测到中国出口/);
    assert.equal(await read("document.querySelector('#quota-diagnostic-table').getBoundingClientRect().left >= document.querySelector('main').getBoundingClientRect().left"),true,'diagnostic prose remains within content');
    await bt('screenshot',path.join(root,'automatic-egress.png'));
    await bt('set','viewport','390','844');
    if (!await read("document.querySelector('#all-records').open")) {
      await click('#all-records > summary',"document.querySelector('#all-records').open");
    }
    if (!await read("document.querySelector('#quota-records').open")) {
      await click('#quota-records > summary',"document.querySelector('#quota-records').open");
    }
    const shortcut=await read("document.querySelector('#quota-event-link').innerText");
    assert.match(shortcut,/展开全部记录.*自动复查 7 条/);
    assert.doesNotMatch(shortcut,/全部异常/);
    await click('#quota-event-link',"document.activeElement === document.querySelector('#quota-diagnostics h2')");
    await until('quota heading clear of sticky navigation',()=>read(`(() => {
      const title=document.querySelector('#quota-diagnostics h2'), rect=title.getBoundingClientRect();
      return title.contains(document.elementFromPoint(rect.left+8,rect.top+2)) && rect.bottom<=innerHeight;
    })()`));
    await bt('set','viewport','1440','1000');
    for (const [page, selector, ready] of [
      ['/sessions?range=30d&q=fixture', '#sessions-body', "document.querySelector('.session-row') && !document.querySelector('#session-search').disabled"],
      ['/explore?range=7d', '#pivot-status', "document.querySelector('#pivot-status')?.textContent.includes('无记录')"],
    ]) {
      await bt('open',new URL(page,url).href);
      await until('loaded before cancellation',()=>read(ready));
      const currentView=()=>read(`[location.search,document.querySelector('${selector}').innerText]`);
      const initial=await currentView();
      await click('#refresh',"document.querySelector('dialog[open] button:not(.btn-primary)')");
      await click('dialog[open] button:not(.btn-primary)',"!document.querySelector('dialog[open]') && !document.querySelector('#refresh').disabled");
      assert(await read("Boolean("+ready+")"));
      assert.deepEqual(await currentView(),initial);
      assert.equal((await stats()).refreshes,0);
    }
    fs.writeFileSync(path.join(root,'automatic-egress.txt'),text);
    console.log('PASS: CN/unknown skips, four pending, uncertain dispatch, confirmed reading and diagnostic handoff with retained statistics. No provider execution.');
  } else if (args['quota-settings-only']) {
    const alphaRow='#quota-accounts tr[data-account-label*="alpha@example.test"]';
    const alphaDetails=alphaRow+' .quota-observation-details';
    await until('affected account',()=>read(`!!document.querySelector('${alphaDetails}')`));
    await openEvidence(alphaDetails);
    assert.doesNotMatch(await read(`document.querySelector('${alphaDetails}').innerText`),/legacy-machine \/ alpha|正常采集间隔/);
    const targets = await read(`[...document.querySelectorAll('${alphaDetails} a')].filter(a=>a.checkVisibility() && a.hash.startsWith('#quota-recovery=')).map(a=>[a.innerText,new URLSearchParams(a.hash.slice(1)).get('quota-recovery')])`);
    for (const machine of ['fixture-machine','other-machine','legacy-machine']) {
      assert(targets.some(([label,target])=>target===machine && label.includes(machine)),machine);
    }
    await click(alphaRow+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('fixture-machine / alpha · 有新使用，余量可能已变')");
    const facts=await read("document.querySelector('#quota-source-details').innerText");
    assert.match(facts,/other-machine \/ alpha · 读数已覆盖最近使用/);
    assert.match(facts,/legacy-machine \/ alpha · 旧版启动器登记的任务已退出，尚缺退出后的配额读数，待正常周期更新/);
    await click('#collection-return',`document.querySelector('${alphaDetails}')?.open`);
    const pausedRow = '#quota-accounts tr[data-account-label*="beta@example.test"]';
    await openEvidence(pausedRow+' .quota-observation-details');
    await click(pausedRow+' .quota-source-link',"document.querySelector('#quota-source-details')?.innerText.includes('已到配额窗口重置时间')");
    const diagnostic = '#quota-source-details details.note-disclosure';
    assert.match(await read(`document.querySelector('${diagnostic} > summary').innerText`),/beta · 查看采集诊断原文/);
    await click(diagnostic+' > summary',`document.querySelector('${diagnostic}').open`);
    assert.match(await read("document.querySelector('#quota-source-details').innerText"),/fixture 暂停/);
    await until('quota settings entry',()=>read("!!document.querySelector('[data-quota-settings-machine]')"));
    await click('#quota-auto-settings > summary',"document.querySelector('#quota-auto-settings').open");
    const group='[data-quota-settings-machine="fixture-machine"]';
    await click(group+' > summary',`document.querySelector('${group}').open`);
    await until('profile settings',()=>read(`document.querySelectorAll('${group} input[data-quota-profile]').length===2`));
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-profile]:checked').length`),0);
    const save=group+' section > button:first-of-type';
    await click(group+' input[data-quota-profile]',`document.querySelector('${group} input[data-quota-profile]').checked`);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('target bridge preview',()=>read("document.querySelector('dialog.account-egress-dialog').innerText.includes('fixture-machine') && !document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    assert.match(await read("document.querySelector('dialog.account-egress-dialog').innerText"),/持续.*1 个账号/);
    await click('dialog.account-egress-dialog button:not(.btn-primary)',"!document.querySelector('dialog.account-egress-dialog')");
    assert.equal((await stats()).writes,0,'cancel never writes enrollment');
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('second preview',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    const stored=JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8'));
    assert.equal(stored.selected.length,1,'owning machine persisted exact selection');
    assert.equal((await stats()).writes,1);
    assert.deepEqual(stored.renewals, [], 'fixed enrollment does not grant permission to renew credentials');
    assert.deepEqual(stored.replacements, [], 'ordinary enrollment does not authorize recovery');
    const check = group+' input[data-quota-replacement]:not(:disabled)';
    const renewal = group+' input[data-quota-renewal]:not([data-native-renewal]):not(:disabled)';
    const target = await read(`document.querySelector('${renewal}').closest('label').textContent`);
    await click(renewal,`document.querySelector('${renewal}').checked`);
    await click(check,`document.querySelector('${check}').checked`);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('renewal scope',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    const preview = await read("document.querySelector('dialog.account-egress-dialog').innerText");
    assert.match(preview,/token_expired/);
    assert.match(preview,/401 token_revoked/);
    const profile = target.includes('alpha') ? 'alpha' : 'beta';
    assert.ok(preview.includes(profile+' · '+profile+'@example.test（workspace）'), 'receipt names the exact profile and account');
    await click('dialog.account-egress-dialog button:not(.btn-primary)',"!document.querySelector('dialog.account-egress-dialog')");
    assert.equal((await stats()).writes,1,'cancel leaves read-only enrollment unchanged');
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('renewal confirmation',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8')).renewals, [await read(`document.querySelector('${renewal}').value`)]);
    await configure({add:'gamma'});
    await click(group+' section > button:nth-of-type(2)',`document.querySelectorAll('${group} input[data-quota-profile]').length===3`);
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-profile]:checked').length`),1,'new profile not enrolled');
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-renewal]:checked').length`),1,'grant survives reload without widening to a new profile');
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-replacement]:checked').length`),1);
    await click(check,`!document.querySelector('${check}').checked`);
    await click(group+' input[data-quota-renewal]:checked',`!document.querySelector('${renewal}').checked`);
    await click(save,`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    const revoked=JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8'));
    assert.deepEqual(revoked.replacements, []);
    assert.deepEqual(revoked.renewals,[]);
    assert.deepEqual(revoked.selected,stored.selected,'revocation keeps the original query running');
    assert.equal((await stats()).previews,4,'revocation is local');
    await bt('eval',"window.AgentMonitor.renderQuotaAccounts(window.AgentMonitor.quotaSnapshot())");
    assert.equal(await read(`document.querySelector('${group}').open && document.querySelectorAll('${group} input[data-quota-profile]:checked').length===1`),true,'polling preserves the open settings and selection');
    await click(group+' input[data-quota-profile]:checked',`document.querySelectorAll('${group} input[data-quota-profile]:checked').length===0`);
    await click(save,`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.equal((await stats()).previews,4,'disable does not contact egress preview');
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8')).selected,[]);
    await bt('open',url+'/collection');
    await until('reload settings',()=>read("!!document.querySelector('[data-quota-settings-machine]')"));
    await click('#quota-auto-settings > summary',"document.querySelector('#quota-auto-settings').open");
    await click(group+' > summary',`document.querySelector('${group}').open`);
    await until('read persisted disable',()=>read(`document.querySelectorAll('${group} input[data-quota-profile]').length===3`));
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-profile]:checked').length`),0);
    assert.equal((await stats()).provider_requests,0);
    await configure({running:'alpha'});
    await click(group+' section > button:nth-of-type(2)',`document.querySelector('${group}').innerText.includes('1 个任务运行中')`);
    await click(group+' [data-follow-running]',`document.querySelector('${group} [data-follow-running]').checked`);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('follow preview',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    assert.match(await read("document.querySelector('dialog.account-egress-dialog').innerText"),/现在及以后注册/);
    await click('dialog.account-egress-dialog button:not(.btn-primary)',"!document.querySelector('dialog.account-egress-dialog')");
    assert.equal(JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8')).follow_running,false);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('follow confirmation',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.equal(JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8')).follow_running,true);
    assert.match(await read(`document.querySelector('${group}').innerText`),/自动跟随中/);
    await configure({stopped:'alpha'});
    await click(group+' section > button:nth-of-type(2)',`!document.querySelector('${group}').innerText.includes('自动跟随中')`);
    await click(group+' [data-follow-running]',`!document.querySelector('${group} [data-follow-running]').checked`);
    await click(save,`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.equal((await stats()).previews,6,'turning follow off does not probe egress');
    assert.equal(JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8')).follow_running,false);
    await click(group+' input[data-quota-profile]',`document.querySelector('${group} input[data-quota-profile]').checked`);
    await click(renewal,`document.querySelector('${renewal}').checked`);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('grant after disabling',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    const grantedProfile = await read(`document.querySelector('${renewal}').closest('label').textContent.trim().split(' ')[1]`);
    await configure({move_source: grantedProfile});
    await click(group+' section > button:nth-of-type(2)',`document.querySelector('${group}').innerText.includes('当前无法匹配')`);
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-renewal]:checked').length`),0);
    await click(save,`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    await configure({restore_source: grantedProfile});
    await click(group+' section > button:nth-of-type(2)',`document.querySelector('${group} [role="status"]').textContent===''`);
    assert.equal(await read(`document.querySelectorAll('${group} input[data-quota-renewal]:checked').length`),0, 'orphaned grant stays revoked after source returns');
    assert.equal((await stats()).previews,7,'clearing an unavailable source is local');
    const native = group+' input[data-native-renewal]';
    const persisted = () => JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8'));
    const original = persisted();
    assert.equal(await read(`document.querySelector('${native}').checked`), false);
    const nativeKey = await read(`document.querySelector('${native}').value`);
    assert.notEqual(nativeKey,await read(`document.querySelector('${renewal}').value`));
    await click(native,`document.querySelector('${native}').checked`);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('native grant',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    const nativePreview = await read("document.querySelector('dialog.account-egress-dialog').innerText");
    assert.match(nativePreview,/原生 Codex 默认目录 · alpha@example.test（workspace）/);
    assert.match(nativePreview,/token_expired/);
    assert(!nativePreview.includes('0 个账号'));
    await click('dialog.account-egress-dialog button:not(.btn-primary)',"!document.querySelector('dialog.account-egress-dialog')");
    assert.deepEqual(persisted(), original);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('native re-confirmation',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.deepEqual(persisted().renewals,[nativeKey]);
    assert.deepEqual(persisted().selected,original.selected);
    assert.deepEqual(persisted().replacements,original.replacements);
    await click(group+' section > button:nth-of-type(2)',`document.querySelector('${group} [role="status"]').textContent===''`);
    assert.equal(await read(`document.querySelector('${native}').checked && !document.querySelector('${renewal}').checked`),true);
    await click(native,`!document.querySelector('${native}').checked`);
    await click(save,`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.deepEqual(persisted().renewals,[]);
    assert.deepEqual(persisted().selected,original.selected);
    assert.equal((await stats()).previews,9,'native revocation is local');
    assert.equal((await stats()).provider_requests,0);
    await bt('screenshot',path.join(root,'quota-settings.png'));
    assert.equal(await read(`document.querySelector('${save}').checkVisibility()`),true,'populated settings allow saving');
    await configure({empty:true});
    await click(group+' section > button:nth-of-type(2)',`document.querySelectorAll('${group} input[data-quota-profile]').length===0`);
    assert.equal(await read(`document.querySelector('${save}').checkVisibility()`),true,'empty catalog still allows opting into future running accounts');
    assert.equal(await read(`document.querySelector('${group} [data-follow-running]').checkVisibility()`),true);
    await bt('screenshot',path.join(root,'quota-settings-empty.png'));

    const used = group+' [data-follow-used]';
    const savedSettings = () => JSON.parse(fs.readFileSync(path.join(root,'state/quota-settings.json'),'utf8'));
    assert.equal(await read(`document.querySelector('${used}').checked`),false);
    await click(used,`document.querySelector('${used}').checked`);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('use scope preview',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    const consent = await read("document.querySelector('dialog.account-egress-dialog').innerText");
    for (const scope of ['短任务退出后','已知配额窗口重置','已有暂停']) assert.ok(consent.includes(scope));
    await click('dialog.account-egress-dialog button:not(.btn-primary)',"!document.querySelector('dialog.account-egress-dialog')");
    assert.equal(savedSettings().follow_used,false);
    await click(save,"!!document.querySelector('dialog[open]')");
    await until('use scope confirmation',()=>read("!document.querySelector('dialog.account-egress-dialog .btn-primary').disabled"));
    await click('dialog.account-egress-dialog .btn-primary',`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.equal(savedSettings().follow_used,true);
    assert.equal(savedSettings().follow_running,false);
    const beforeRevoke = await stats();
    await click(used,`!document.querySelector('${used}').checked`);
    await click(save,`document.querySelector('${group} [role="status"]').textContent.includes('设置已保存')`);
    assert.equal(savedSettings().follow_used,false);
    assert.equal((await stats()).previews,beforeRevoke.previews);
    assert.equal((await stats()).provider_requests,0);
    if (args.facade) {
      const context = await (await fetch(url+'/api/runtime-context')).json();
      assert.equal(context.statistics_source,'hub');
      assert.notEqual(new URL(context.hub_url).origin,new URL(url).origin);
      const counted = await stats();
      assert.equal(counted.forwarded_writes,counted.writes);
      assert(counted.forwarded_reads > 0);
    }
    let savedTimes;
    for (const minutes of [20,60]) {
      await configure({interval:minutes*60});
      const overdue = minutes===20;
      const result = await execute(python, ['-B','scripts/verify_quota_updates.py','--port',new URL(url).port,'--json'],
        {env,cwd:repo,timeout:15000}).then(r=>({...r,code:0}),err=>err);
      assert.equal(result.code,overdue?1:0, result.stderr || result.stdout);
      const members = Object.values(JSON.parse(result.stdout).accounts);
      assert.equal(members.length,2);
      const readingTimes = members.map(m=>m.observed_at);
      if (savedTimes) assert.deepEqual(readingTimes,savedTimes);
      savedTimes=readingTimes;
      for (const member of members) {
        assert.equal(member.unknown,false);
        assert.equal(member.pending,overdue?'periodic':null);
      }
      for (const row of [alphaRow,pausedRow]) {
        await bt('open',url);
        await until('periodic row visible',()=>read(`!!document.querySelector('${row} .quota-source-link')`));
        const link = row+' .quota-source-link';
        assert.equal(await read(`document.querySelector('${link}').textContent`),'查看机器采集详情');
        await click(row+' .quota-observation-details > summary',`document.querySelector('${row} details').open`);
        await click(link,`document.querySelector('#quota-source-details')?.innerText.includes('正常采集间隔 ${minutes} 分钟')`);
        assert.equal(await read("document.querySelector('#quota-source-details').innerText.includes('超过采集周期')"),overdue);
      }
    }
    console.log('PASS: one Hub interval changed from 20 to 60 minutes. The same two 30-minute-old native and fixed readings kept their observation ages on Overview and changed from overdue to current in diagnostics and in the CLI.');
    console.log('PASS: per-source usage and window status, usage opt-in with preview and local revoke, full dashboard settings, separate per-source renewal grant, cancellation and local revocation, exact enrollment persistence, new profile exclusion, polling preservation, disable/reload; no provider execution.');
  } else if (args['dashboard-only']) {
    await until('overview data',()=>read("document.querySelector('#today-cost').textContent.includes('12')"));
    assert.doesNotMatch(await read('document.body.innerText'),/前往 Hub|到 Hub|统计来自 Hub/);
    const control = mode => {
      const target = path.join(root, 'control.json');
      fs.writeFileSync(target + '.tmp', JSON.stringify({mode}));
      fs.renameSync(target + '.tmp', target);
    };
    control('delayed_overview');
    try {
      await bt('open', url);
      await until('independent overview', async () => {
        const state = await stats();
        return state.timezone_wait && state.context_wait && state.quota_wait && await read(`
          document.querySelector('#range-cost').innerText.includes('56') &&
          document.querySelectorAll('#daily-cost-data tbody tr').length === 2 &&
          document.querySelector('#overview-quota-status').innerText.includes('正在读取')`);
      });
    } finally { control('ready'); }
    await until('local dependency errors', () => read(`
      document.querySelector('#overview-context-status').innerText.includes('时区') &&
      document.querySelector('#overview-quota-status').innerText.includes('失败') &&
      !document.querySelector('#overview-load-error')`));
    await read("window.dispatchEvent(new Event('focus'))");
    await until('automatic overview recovery', () => read(`
      document.querySelector('#overview-context-status').hidden &&
      document.querySelector('#overview-quota-status').hidden &&
      !!document.querySelector('.quota-past-toggle')`));
    control('range_error');
    try {
      await bt('select', '#range', '7d');
      await until('selected range unavailable', () => read(`
        document.querySelector('.overview-cost #overview-load-error')?.checkVisibility() &&
        document.querySelector('#range-cost').innerText === '—' &&
        !document.querySelector('#daily-cost-plot').checkVisibility() &&
        !document.querySelector('#daily-cost-data').checkVisibility()`));
    } finally { control('ready'); }
    await read("window.dispatchEvent(new Event('focus'))");
    await until('same range recovers', () => read(`
      !document.querySelector('#overview-load-error') && document.querySelector('#range').value === '7d' &&
      document.querySelector('#range-cost').innerText === '$7.00' &&
      document.querySelector('#daily-cost-plot').checkVisibility()`));
    assert.equal((await stats()).refresh, 0, 'background recovery cannot submit a refresh action');
    console.log('PASS: costs and trend available during dependency waits. Focus restored support reads and the selected range without an action.');
    control('source_notice');
    const warningVisible = () => read(`
      document.querySelector('#quota-machine-notice').checkVisibility() &&
      document.querySelector('#quota-machine-notice').innerText.includes('96%')`);
    let staleWarning;
    try {
      await read("window.dispatchEvent(new Event('focus'))");
      await until('machine reading on original source', warningVisible);
      control('changed_source');
      await read("window.dispatchEvent(new Event('focus'))");
      await until('changed source with mismatched quota', () => read(
        "document.querySelector('#overview-quota-status').innerText.includes('未对齐')"));
      staleWarning = await warningVisible();
    } finally { control('ready'); }
    await bt('open', url);
    await until('matching quota after source change', () => read("!!document.querySelector('.quota-past-toggle')"));
    await click('a[data-nav][href^="/accounts"]',"!!document.querySelector('#codex-account-actions')");
    await click('#managed-index button', "document.querySelector('#managed-index').classList.contains('show-tools')");
    await until('account controls',()=>read("!!document.querySelector('#codex-account-list') && document.querySelector('#codex-account-list').innerText.includes('尚无可操作账号')"));
    await click('#accounts-return',"!!document.querySelector('.quota-past-toggle')");
    await click('.quota-past-toggle',"!document.querySelector('#quota-past-accounts').hidden");
    assert.match(await read("document.querySelector('#quota-past-accounts').innerText"),/fixture-history@example.test/);
    await click('#quota-past-accounts .quota-observation-details > summary',"document.querySelector('#quota-past-accounts .quota-observation-details').open");
    control('restore_reader');
    const summary = "document.querySelector('#quota-past-accounts .quota-observation-details > summary')";
    let beforeReload;
    try {
      beforeReload = await read(`(() => {
        const node = ${summary};
        node.focus({preventScroll:true});
        node.scrollIntoView({block:'center',behavior:'instant'});
        setTimeout(() => window.AgentMonitor.reloadPreservingReaderState(), 100);
        return window.scrollY;
      })()`);
      await until('statistics ready before restored quota', async () => (await stats()).restore_wait &&
        await read("document.querySelector('#today-cost')?.innerText.includes('12') && !document.querySelector('.quota-past-toggle')"));
    } finally { control('ready'); }
    await until('delayed history returned', () => read(`!!${summary}`));
    const reading = await read(`({
      expanded: !document.querySelector('#quota-past-accounts').hidden,
      open: ${summary}.parentElement.open, focused: document.activeElement === ${summary},
      scroll: Math.abs(window.scrollY - ${beforeReload}) <= 1
    })`);
    assert.deepEqual({...reading, staleWarning}, {expanded:true, open:true, focused:true, scroll:true, staleWarning:false});
    console.log('PASS: warning follows its quota snapshot and late history restores disclosure, focus and scroll.');
    await bt('scrollintoview','.quota-account-remove');
    await bt('click','.quota-account-remove');
    assert.match(JSON.stringify(await bt('dialog','status')),/fixture-history@example.test/);
    await bt('dialog','dismiss');
    assert.equal((await stats()).remove,0,'cancel keeps history');
    // Hold a real, already delivered balance response across the owner's deletion.
    await read(`(() => {
      const original = window.fetch;
      window.fetch = async (input, options) => {
        const route = new URL(input.url || input, location.href);
        if (route.pathname !== '/api/overview' || route.searchParams.get('scope') !== 'quota')
          return original(input, options);
        window.fetch = original;
        const response = await original(input, options);
        const snapshot = await response.json();
        response.json = () => new Promise(resolve => {
          window.heldHistory = snapshot.rate_limits.codex.accounts.some(a => a.presence === 'remembered');
          window.resumeQuota = () => resolve(snapshot);
        });
        return response;
      };
      window.dispatchEvent(new Event('focus'));
    })()`);
    await until('history present in the pending read', () => read('window.heldHistory === true'));
    await bt('click','.quota-account-remove');
    await bt('dialog','accept');
    await until('record removed',()=>read("!document.querySelector('.quota-account-remove')"));
    assert.equal((await stats()).remove,1);
    const memory=JSON.parse(fs.readFileSync(path.join(root,'account-memory.json'),'utf8'));
    assert.deepEqual(memory.accounts,{},'real owner store no longer has record');
    await read("window.resumeQuota(); new Promise(done => setTimeout(() => done(true), 0))");
    assert.equal(await read("window.AgentMonitor.quotaSnapshot().codex.accounts.some(a => a.presence === 'remembered')"),
      false, 'a late balance read cannot restore removed history');
    assert.equal(await read("document.querySelector('.quota-account-remove')"), null);
    await bt('open',url);
    await until('overview reload',()=>read("document.querySelector('#today-cost').textContent.includes('12')"));
    await until('quota on reopened overview', () =>
      read("Array.isArray(window.AgentMonitor?.quotaSnapshot()?.codex?.accounts)"));
    assert.equal(await read("window.AgentMonitor.quotaSnapshot().codex.accounts.some(a => a.presence === 'remembered')"),
      false, 'removed history is absent from the reloaded quota');
    assert.equal(await read("document.querySelector('.quota-past-toggle')"),null,'removal survives reload');
    await click('#refresh',"!!document.querySelector('dialog[open] .btn-primary:not(:disabled)')");
    assert.equal((await stats()).refresh,0);
    await click('dialog[open] .btn-primary',"document.querySelector('#today-cost').textContent.includes('13')");
    assert.equal((await stats()).refresh,1,'one explicit refresh at owner');
    assert.equal(new URL((await bt('get','url')).data.url).origin,url);
    await bt('screenshot',path.join(root,'dashboard.png'));
    console.log('PASS: full overview keeps local origin, renders account controls, cancels/removes history with persisted readback, and refreshes owner data.');
  } else if (args['network-only']) {
    await bt('open',url+'/network');
    await until('automatic network result',()=>read("document.querySelector('#network-checked-host').textContent.includes('fixture-server-device')"));
    assert.equal((await stats()).server_reads,1,'first entry probes once');
    assert.equal(await read("document.querySelector('#process-network')"),null);
    assert.match(await read("document.querySelector('#network-verdict').textContent"),/未发现已知高风险信号/);
    await bt('click','#refresh');
    await until('cached detection receipt',()=>read("document.querySelector('#network-refresh-status').textContent.includes('复用')"));
    assert.equal((await stats()).server_reads,1,'manual click respects cache');
    assert.equal((await stats()).process_reads,0,'network page does not collect processes');
    assert.equal((await stats()).pair_requests,0,'network page does not open connector');
    await bt('screenshot',path.join(root,'system-network.png'));
    await bt('set','viewport','390','844');
    assert.equal(await read('document.documentElement.scrollWidth<=innerWidth'),true,'system report fits narrow viewport');
    await bt('screenshot',path.join(root,'system-network-390.png'));
    await bt('open',url+'/network');
    await until('cached reentry',()=>read("document.querySelector('#network-refresh-status').textContent.includes('复用')"));
    assert.equal((await stats()).server_reads,1,'fresh reentry does not probe');
    await configure({restart:true});
    await bt('open',url+'/network');
    await until('restored result',()=>read("document.querySelector('#network-refresh-status').textContent.includes('复用')"));
    assert.equal((await stats()).server_reads,1,'recreated view restores persisted cooldown');
    await configure({advance:61,failure:true});
    await bt('open',url+'/network');
    await until('retained result after failure',()=>read("document.querySelector('#network-error').textContent.includes('保留上次结果')"));
    assert.match(await read("document.querySelector('#network-verdict').textContent"),/历史结果/);
    assert.equal((await stats()).server_reads,2,'expired entry tries once');
    await configure({restart:true});
    await bt('open',url+'/network');
    await until('restored failure',()=>read("document.querySelector('#network-error').textContent.includes('保留上次结果')"));
    assert.equal((await stats()).server_reads,2,'failure cooldown survives recreated view');
    await configure({advance:61,failure:false});
    await bt('open',url+'/network');
    await until('recovery',()=>read("document.querySelector('#network-error').hidden && !document.querySelector('#network-verdict').textContent.includes('历史结果')"));
    assert.equal((await stats()).server_reads,3,'next eligible entry recovers');
    fs.writeFileSync(path.join(root,'network-evidence.json'),JSON.stringify(await stats(),null,2));
    console.log('PASS: automatic entry, cache reuse, persisted result/cooldown, failure retention, recovery, zero process scans/popups, narrow layout (synthetic probes).');
  } else {
  assert.doesNotMatch(await read('document.body.innerText'),/前往 Hub|到 Hub/);
  const primary='#codex-batch-panel .btn-primary:not([hidden])', dialog='dialog.account-egress-dialog';
  const selectedReady=count=>`!document.hidden && !!document.querySelector('${primary}') && !document.querySelector('${primary}').disabled && document.querySelector('${primary}').textContent.includes('（${count}）')`;
  const ready=selectedReady(6);
  const preview=`!!document.querySelector('${dialog} .account-egress-address')`;
  const closed=`!document.querySelector('${dialog}')`;
  await until('account list',()=>read("!document.hidden && document.querySelectorAll('.codex-account-card').length===6"));
  assert(await read("document.querySelector('#codex-batch-panel').checkVisibility()"),'selection is available on entry');
  await click('#codex-select-all',ready);
  await until('selected accounts ready',()=>read(ready));
  assert.match(await read(`document.querySelector('${primary}').textContent`),/6/);
  // Exercise the complete disclosure unit before any synthetic send action.
  await configure({disclosure:true});
  await bt('open',url);
  await until('disclosure scenario',()=>read("document.querySelector('#codex-send-receipt').textContent.includes('待续发 2')"));
  await bt('set','viewport','1440','1000');
  const card='#codex-account-list > :first-child', detail=card+' details';
  assert.equal(await read(`document.querySelector('${card} .codex-workspace').innerText`),'workspace-0');
  assert.doesNotMatch(await read(`document.querySelector('${card}').innerText`), /观测于|开始于|7 天|详情与维护/);
  const firstSummary=await read(`document.querySelector('${detail} > summary').getBoundingClientRect().toJSON()`);
  const firstActions=await read("(() => {const r=document.querySelector('#codex-account-list > :first-child .codex-account-footer').getBoundingClientRect();return {...r.toJSON(),y:r.y+scrollY}})()");
  await click(detail+' > summary',`document.querySelector('${detail}').open`);
  await bt('screenshot',path.join(root,'disclosure-account-expanded.png'));
  const expandedSummary=await read(`document.querySelector('${detail} > summary').getBoundingClientRect().toJSON()`);
  assert(Math.abs(firstSummary.x-expandedSummary.x)<2,'account disclosure trigger retains its horizontal position');
  const expandedActions=await read("(() => {const r=document.querySelector('#codex-account-list > :first-child .codex-account-footer').getBoundingClientRect();return {...r.toJSON(),y:r.y+scrollY}})()");
  fs.writeFileSync(path.join(root,'disclosure-geometry.json'),JSON.stringify({firstSummary,expandedSummary,firstActions,expandedActions},null,2));
  assert(Math.abs(firstActions.x-expandedActions.x)<2 && Math.abs(firstActions.y-expandedActions.y)<2,'adjacent account actions retain their position in document coordinates');
  assert.equal(await read(`(() => {const d=document.querySelector('${detail}');const body=d.querySelector('.disclosure-body');return !!body && body.checkVisibility() && body.getBoundingClientRect().width > 300})()`),true,'account detail has a readable owned body');
  async function readEvidence(selector) {
    for (const group of ['history','diagnostics']) {
      const part = selector + ' details[data-section="' + group + '"]';
      if (await read(`document.querySelector('${part}')?.open === false`)) {
        await click(part+' > summary', `document.querySelector('${part}').open`);
      }
    }
    return read(`document.querySelector('${selector} .disclosure-body').innerText`);
  }
  assert.match(await read(`document.querySelector('${card} .account-quota-summary').innerText`),/7 天 79%/);
  const detailText=await readEvidence(card);
  const grouped=await read(`Object.fromEntries([...document.querySelectorAll('${detail} .account-detail-section')].map(s=>[s.querySelector('h4')?.innerText || s.parentElement.querySelector('summary').innerText,s.innerText]))`);
  for (const [group,fields] of Object.entries({
    '历史记录':['发送成功','请描述今天的天气','历史批次消息','历史连接失败'],
    '配额重置时间与观测依据':['观测于','7 天'],
    '技术诊断':['turn/start','turn/completed','fixture-thread-0','fixture-turn-0','CLI 已确认'],
    '账号维护':['清除本页登录态']
  })) for (const field of fields) assert(grouped[group]?.includes(field),'missing '+field+' in '+group);
  fs.writeFileSync(path.join(root,'account-detail-text.txt'),detailText);
  fs.writeFileSync(path.join(root,'account-detail-groups.json'),JSON.stringify(grouped,null,2));
  await bt('scrollintoview',detail+' .disclosure-body');
  await bt('screenshot',path.join(root,'account-detail-groups-1440.png'));
  await bt('scrollintoview',detail+' .disclosure-body button');
  await bt('screenshot',path.join(root,'account-detail-end-1440.png'));
  const pausedCard='#codex-account-list > :nth-child(2)';
  assert.match(await read(`document.querySelector('${pausedCard}').innerText`),/发送受限/);
  assert.match(await read("document.querySelector('#codex-batch-blocked').innerText"),/2.*发送受限/);
  assert.match(await read("document.querySelector('#codex-batch-continuation-blocked').innerText"),/2.*额度.*刷新配额/);
  assert.equal(await read("document.querySelector('#codex-batch-retry').disabled"),true,'restricted members prevent continuing this batch');
  await click('#codex-device-help > summary',"document.querySelector('#codex-device-help').open");
  assert.equal(await read("(() => {const d=document.querySelector('#codex-device-help');return d.querySelector('button').getBoundingClientRect().top>d.querySelector('summary').getBoundingClientRect().bottom})()"),true,'first help action is separated from its summary');
  await click('#codex-sending-help > summary',"document.querySelector('#codex-batch-help').closest('details').open");
  assert.equal(await read("(() => {const d=document.querySelector('#codex-batch-help').closest('details');const b=d.querySelector('.disclosure-body');return b.checkVisibility() && b.getBoundingClientRect().top > d.querySelector('summary').getBoundingClientRect().bottom})()"),true,'sending rules have body spacing');
  assert.doesNotMatch(await read("document.querySelector('#codex-batch-help').innerText"),/本轮开始于|重置时间已知|需要授权/);
  await bt('screenshot',path.join(root,'disclosure-help-expanded.png'));
  await click(detail+' > summary',`!document.querySelector('${detail}').open`);
  assert.equal(await read(`document.querySelector('${detail} .disclosure-body').checkVisibility()`),false,'collapsed detail body is not painted');
  await bt('set','viewport','390','844');
  await click(pausedCard+' details > summary',`document.querySelector('${pausedCard} details').open`);
  assert.equal(await read(`(() => {const e=document.querySelector('${pausedCard} .disclosure-body'); const r=e.getBoundingClientRect(); return e.checkVisibility() && r.width>0 && r.right<=innerWidth})()`),true,'narrow paused detail remains within viewport');
  assert.match(await read(`document.querySelector('${pausedCard}').innerText`),/此前额度受限.*刷新配额/);
  await bt('screenshot',path.join(root,'disclosure-paused-390.png'));
  await bt('scrollintoview',pausedCard+' .disclosure-body button');
  await bt('screenshot',path.join(root,'disclosure-paused-end-390.png'));
  assert.deepEqual(await read(`Array.from(document.querySelectorAll('${pausedCard} .account-detail-section > h4'), e=>e.innerText)`),['当前状态与操作','配额重置时间与观测依据','账号维护']);
  assert.match(await readEvidence(pausedCard),/quota_exhausted.*HTTP 429/);
  assert.equal(await read(`[...document.querySelectorAll('${pausedCard} .account-detail-section')].every(s=>s.checkVisibility() && s.getBoundingClientRect().right<=innerWidth)`),true,'opened disclosure groups remain in view');
  await click('#codex-operation-history > summary',"document.querySelector('#codex-operation-history').open");
  await bt('scrollintoview','#codex-account-search');
  await bt('fill','#codex-account-search','no-such-account');
  assert(await inView('#codex-account-empty'),'an open receipt must not hide zero matches under the navigation or below the fold');
  await bt('screenshot',path.join(root,'no-matches-with-history.png'));
  await click('#codex-clear-filters',"!document.querySelector('#codex-account-search').value && document.querySelector('#codex-account-empty').hidden");
  await bt('set','viewport','1440','1000');
  await configure({disclosure:false,quota_failure:true,paused:true});
  await bt('open',url);
  await until('failed quota account',()=>read("document.querySelector('#codex-account-list > :first-child')?.innerText.includes('配额查询失败')"));
  const failedCard='#codex-account-list > :first-child';
  await openAccount('0');
  const failureText=await read(`document.querySelector('${failedCard}').innerText`);
  assert(await read("document.querySelector('#codex-pause-recovery').checkVisibility()"));
  for (const field of ['配额查询失败','发送受限','工作区成员额度已耗尽','本次未取得配额','上次余量','7 天 0%']) assert(failureText.includes(field),'quota failure explanation: '+field);
  assert(!failureText.includes('可仅刷新配额'),'do not recommend disabled refresh');
  const quotaFailureDetails=await readEvidence(failedCard);
  for (const field of ['本次未取得新读数','上次重置时间已过','RPC -32603','上游 HTTP 401','token_revoked','session expired']) assert(quotaFailureDetails.includes(field),'quota failure evidence: '+field);
  assert.equal(await read(`document.querySelector('${failedCard} [data-reader-state="codex-account:0:refresh"]').disabled`),true);
  await bt('screenshot',path.join(root,'quota-failure-1440.png'));
  await bt('set','viewport','390','844');
  await bt('scrollintoview',failedCard+' .disclosure-body');
  assert.equal(await read(`document.querySelector('${failedCard} .disclosure-body').getBoundingClientRect().right<=innerWidth`),true);
  await bt('screenshot',path.join(root,'quota-failure-390.png'));
  await bt('set','viewport','1440','1000');
  await configure({quota_failure:false,paused:false});
  await configure({disclosure:false});
  await bt('open',url);
  await until('ordinary account list',()=>read(ready));
  await click('#codex-account-list > :first-child details > summary',"document.querySelector('#codex-account-list > :first-child details').open");
  assert.deepEqual(await read("Array.from(document.querySelectorAll('#codex-account-list > :first-child .account-detail-section > h4'),e=>e.innerText)"),['配额重置时间与观测依据','账号维护'],'unobserved quota stays explicit, empty operation, history and technical groups are omitted');
  await click('#codex-account-list > :first-child details > summary',"!document.querySelector('#codex-account-list > :first-child details').open");
  console.log('PASS: account/help disclosures keep their body, action position, warning and retry guidance.');

  if (!args['disclosures-only']) {
  await click(primary,preview);
  let counts=await stats();
  assert.deepEqual([counts.pair_requests,counts.status_requests,counts.previews,counts.starts.length],[1,1,1,0]);
  assert.equal(await read(`getComputedStyle(document.querySelector('${dialog} .account-egress-address.is-china')).color`),'rgb(196, 43, 43)');
  assert.equal(await read(`getComputedStyle([...document.querySelectorAll('${dialog} p')].find(e=>e.textContent.includes('出口地区为中国'))).color`),'rgb(196, 43, 43)');
  await click(`${dialog} button:not(.btn-primary)`,closed);
  assert.equal((await stats()).starts.length,0);
  assert.equal(new URL((await bt('get','url')).data.url).origin,url,'account action keeps original origin');
  console.log('PASS: primary action connects and previews; China warning is red; cancel sends zero batches.');
  await bt('open',url);
  await until('refreshed account list',()=>read(ready));
  await click(primary,preview);
  assert.equal((await stats()).starts.length,0);
  await click(`${dialog} .btn-primary`,closed);
  await until('confirmed batch receipt',async()=>(await stats()).starts.length===1);
  counts=await stats();
  assert.deepEqual([counts.pair_requests,counts.status_requests,counts.previews,counts.starts.length],[2,2,2,1]);
  assert.equal(counts.starts[0].profile_ids.length,6);
  console.log('PASS: refresh reconnects; explicit confirmation produces exactly one six-account batch.');
  await configure({pair_mode:'error'});
  await click(primary,"document.querySelector('#codex-device-status').textContent.includes('未能完成配对')");
  assert.deepEqual([(await stats()).previews,(await stats()).starts.length],[2,1]);
  await configure({pair_mode:'silent'});
  await click(primary,"!document.querySelector('#codex-device-cancel').hidden");
  await click('#codex-device-cancel',"document.querySelector('#codex-device-cancel').hidden");
  assert.deepEqual([(await stats()).previews,(await stats()).starts.length],[2,1]);
  console.log('PASS: pairing failure and cancellation do not preview or send another batch.');
  const panel='#codex-recovery-body .quota-recovery-panel';
  const probe=panel+' [data-recovery-action="probe"]', refresh=panel+' [data-recovery-action="read"]';
  const paused=`document.querySelector('${primary}').disabled && document.querySelector('${panel}')?.checkVisibility()`;
  const focused=`!!document.querySelector('${panel}') && document.querySelector('${panel}').textContent.includes('执行机器：fixture-hub')`;
  await configure({paused:true});
  await bt('open',url);
  async function viewPause() {
    await until('pause impact',()=>read(`document.querySelector('${primary}').disabled && document.querySelector('#codex-pause-recovery')?.checkVisibility()`));
    if (!(await read(paused))) await click('#codex-pause-recovery',paused);
  }
  await viewPause();
  await until('visible recovery card',()=>read(focused));
  assert.equal((await stats()).recoveries.length,0,'reading status makes no recovery request');
  assert.equal((await stats()).starts.length,1,'reading status never sends a batch');
  assert.match(await read(`document.querySelector('${panel}').textContent`),/默认 Codex 目录/);
  for(const pause_record of ['stale','incomplete','duplicate']) {
    await configure({pause_record});
    await bt('open',url);
    await viewPause();
    await until('visible recovery card',()=>read(focused));
    assert.equal(await read(`document.querySelector('${probe}').disabled`),false,'fresh source status replaces stale overview');
  }
  await configure({pause_record:'matched',probe_used:true});
  await bt('open',url);
  await viewPause();
  await until('visible recovery card',()=>read(focused));
  assert.equal(await read(`document.querySelector('${probe}').disabled`),true);
  assert.match(await read(`document.querySelector('${panel}').innerText`),/检查机会已使用/);
  for(const [recovery_state, explanation] of [['active','已有操作正在进行'],['identity','查询账号身份需要确认'],['unreadable','暂停记录无法读取'],['unavailable','暂时无法确认恢复状态']]) {
    await configure({recovery_state,probe_used:false});
    await bt('open',url);
    await viewPause();
    await until(explanation,()=>read(`document.querySelector('${panel}')?.innerText.includes('${explanation}')`));
    assert.equal(await read(`document.querySelector('${probe}').disabled`),true,explanation);
  }
  await configure({recovery_state:'ready'});
  await bt('open',url);
  await viewPause();
  await until('visible recovery card',()=>read(focused));
  assert.match(await read(`document.querySelector('${panel}').innerText`),/配额读取失败，需要一次受控检查[\s\S]*确认出口并检查配额/);
  assert.equal(await read(`document.querySelector('${panel} .recovery-technical').open`),false);
  assert.doesNotMatch(await read(`document.querySelector('${panel}').innerText`),/workspace-0|凭据位置|RPC/);
  await bt('screenshot',path.join(root,'recovery-paused.png'));
  await bt('click',panel+' .recovery-technical > summary');
  // HTTP deployments may not expose the Clipboard API; the manual path must work.
  await bt('eval',"Object.defineProperty(navigator,'clipboard',{configurable:true,value:undefined})");
  const readCount=(await stats()).recovery_reads;
  await click(panel+' [data-recovery-action="copy"]',`!document.querySelector('${panel} textarea').hidden`);
  const copied=await read(`document.querySelector('${panel} textarea').value`);
  assert.match(copied,/fixture-hub/); assert.match(copied,/不会发送或重发消息/);
  assert.equal((await stats()).recovery_reads,readCount,'copy uses displayed diagnostics only');
  assert.equal((await stats()).recoveries.length,0,'disabled reasons and copy do not probe');
  assert.equal(await read(`document.querySelector('${panel} textarea').clientWidth > 400`),true,'manual copy has readable width');
  await bt('screenshot',path.join(root,'recovery-guidance.png'));
  console.log('PASS: local status stays readable with stale/incomplete/ambiguous snapshots; used probe stays disabled; no provider request.');
  // Recovery uses the shared egress confirmation, naming the execution machine.
  async function confirmControl(selector, accept=true) {
    await revealAccountControl(selector);
    await bt('click',selector);
    await until('recovery egress preview',()=>read(`document.querySelector('${dialog}')?.innerText.includes('fixture-hub') && !document.querySelector('${dialog} .btn-primary').disabled`));
    await click(dialog+(accept?' .btn-primary':' button:not(.btn-primary)'),`!document.querySelector('${dialog}')`);
    await until('recovery control ready',()=>read(`!document.querySelector('${panel}').hasAttribute('aria-busy') || document.querySelector('${panel}').getAttribute('aria-busy')==='false'`));
  }
  await configure({probe_used:false,restricted:true});
  await bt('open',url);
  await until('restricted account',()=>read("[...document.querySelectorAll('#codex-account-list button')].some(b=>b.textContent==='核对后解除此账号限制')"));
  // Resume's confirmation describes scope, rather than echoing account identity.
  await openAccount('0');
  const resume='[data-reader-state="codex-account:0:resume"]';
  assert.equal(await read(`document.querySelector('${resume}').textContent`),'核对后解除此账号限制');
  await bt('scrollintoview',resume); await bt('click',resume);
  assert.ok(JSON.stringify(await bt('dialog','status')).includes('暂停仍保留'));
  await bt('dialog','accept');
  await until('account restriction cleared',async()=>(await stats()).resumes.length===1);
  assert.equal('pause_id' in (await stats()).resumes[0],false);
  assert.equal((await stats()).paused,true);
  for(const recovery_mode of ['failure','unknown','success']) {
    await configure({recovery_mode});
    await bt('open',url);
    await viewPause();
    await until('visible recovery card',()=>read(focused));
    await click('article[data-id="0"] input[type="checkbox"]', "document.querySelector('#codex-selection-count').textContent.includes('已选 5 / 6')");
    const before=(await stats()).recoveries.length;
    const pauseId=(await stats()).pause_id;
    await confirmControl(probe,false);
    assert.equal((await stats()).recoveries.length,before);
    await confirmControl(probe);
    await until('recovery receipt',async()=>(await stats()).recoveries.length===before+1);
    const {confirmation, ...request}=(await stats()).recoveries.at(-1);
    assert.ok(confirmation,'recovery submits the preview receipt');
    assert.deepEqual(request,{machine:'fixture-hub',account_id:'workspace-0',account_label:'fixture0@example.test',pause_id:pauseId,profile:''});
    await until('selection preserved after recovery',()=>read("document.querySelector('#codex-selection-count').textContent.includes('已选 5 / 6')"));
    if(recovery_mode==='success') {
      await until('unpaused readback',()=>read(`!document.hidden && !document.querySelector('${primary}').disabled && document.querySelector('${primary}').textContent.includes('（5）')`));
      assert.equal(await read(`document.querySelector('${panel}').checkVisibility()`),true,'success stays visible after pause banner hides');
      assert.match(await read(`document.querySelector('${panel}').innerText`),/当前没有通道暂停[\s\S]*已有结果和选择保留/);
      await bt('click',panel+' [data-recovery-action="continue"]');
      await until('focus returns to send',()=>read(`document.activeElement === document.querySelector('${primary}')`));
      await bt('open',url);
      await until('unpaused page reload keeps five',()=>read(selectedReady(5)));
      await click('article[data-id="0"] input[type="checkbox"]', ready);
      await click('#codex-recovery-history > summary',focused);
      await click(panel+' .recovery-technical > summary',`document.querySelector('${panel} .recovery-technical').open`);
      assert.match(await read(`document.querySelector('${panel}').innerText`),/本次配额读取成功/);
      assert.equal(await read(`(() => {const outer=document.querySelector('${panel} .recovery-technical-body');const inner=outer.querySelector('.recovery-diagnostic .disclosure-body');const r=inner.getBoundingClientRect(),o=outer.getBoundingClientRect();return inner.checkVisibility() && r.left>o.left && r.bottom<o.bottom})()`),true,'nested diagnostic has a visible inset and an end before parent actions');
      await click(panel+' .recovery-diagnostic > summary',`!document.querySelector('${panel} .recovery-diagnostic').open`);
      assert.equal(await read(`document.querySelector('${panel} .recovery-diagnostic .disclosure-body').checkVisibility()`),false,'nested diagnostic collapses its painted content');
      await click(panel+' .recovery-diagnostic > summary',`document.querySelector('${panel} .recovery-diagnostic').open`);
      await bt('screenshot',path.join(root,'recovery-success.png'));
    }
    else {
      await until('new pause readback',()=>read(`document.querySelector('${panel}').textContent.includes('pause-after-${before+1}')`));
      assert.equal(await read(paused),true);
      await until('failed check guidance',()=>read(`document.querySelector('${panel} h3').innerText==='配额检查未成功，发送仍暂停'`));
      await click(panel+' [data-recovery-action="help"]',`!document.querySelector('${panel} .recovery-steps').hidden`);
      assert.match(await read(`document.querySelector('${panel} .recovery-steps').innerText`),/不要直接重复检查[\s\S]*fixture-hub[\s\S]*处理后再次检查配额/);
      if(recovery_mode==='failure') await bt('screenshot',path.join(root,'recovery-failed.png'));
      assert.match(await read(`document.querySelector('${panel}').textContent`),/-32603/,'automatic readback retains stored diagnostics even for a JSON unknown receipt');
      await bt('open',url);
      await viewPause();
      await until('visible recovery card',()=>read(focused));
      await click(panel+' .recovery-technical > summary',`document.querySelector('${panel} .recovery-technical').open && document.querySelector('${panel}').innerText.includes('-32603')`);
      const text=await read(`document.querySelector('${panel}').innerText`);
      assert.match(text,/-32603/); assert.match(text,/上游 HTTP：未取得/);
      assert.match(text,/公网出口 IP／地区：未核实/); assert.match(text,/127.0.0.1:59527/);
      const reads=(await stats()).recovery_reads;
      await bt('click',refresh);
      await until('explicit state refresh',async()=>(await stats()).recovery_reads>reads);
      assert((await stats()).recovery_reads>reads);
      assert.equal((await stats()).recoveries.length,before+1,'readback never retries');
      assert(await read("document.querySelector('#codex-selection-count').textContent.includes('已选 5 / 6')"));
      await click('article[data-id="0"] input[type="checkbox"]', "document.querySelector('#codex-selection-count').textContent.includes('已选 6 / 6')");
    }
    assert.equal((await stats()).starts.length,1,'recovery never automatically sends');
  }
  console.log('PASS: account resume omits shared pause ID; cancel queries zero times; failed/unknown probes retain pause; success enables explicit sending without replay.');
  await configure({paused:true});
  await bt('open',url);
  await viewPause();
  await until('visible account recovery before external update',()=>read(focused));
  const pauseSelector=`[data-codex-pause-id=${JSON.stringify((await stats()).pause_id)}]`;
  const quotaEntry='#quota-accounts '+pauseSelector;
  const quotaGroup=`#quota-accounts .quota-failure-details:has(${pauseSelector})`;
  await until('quota diagnostics entry',()=>read(`document.querySelectorAll('${quotaEntry}').length===1`));
  await click(quotaGroup+' > summary',`document.querySelector('${quotaGroup}').open && document.querySelector('${quotaEntry}').checkVisibility()`);
  const quotaPanel=quotaEntry+' .quota-recovery-panel';
  const beforeQuota=(await stats()).recoveries.length;
  const sourceRecord=quotaEntry+' .recovery-source';
  assert.equal(await read(`document.querySelector('${sourceRecord}').open`),false,'raw collection error is collapsed');
  await click(sourceRecord+' > summary',`document.querySelector('${sourceRecord}').open`);
  assert(await read(`document.querySelector('${sourceRecord} p').innerText.length>0`),'raw collection record remains readable');
  await click(sourceRecord+' > summary',`!document.querySelector('${sourceRecord}').open`);
  const hiddenRecoveryControlsHaveNoLayout = expression => read(`(() => {
    const card=${expression};
    return !!card && [...card.querySelectorAll('[hidden]')].every(e => getComputedStyle(e).display==='none' && e.getClientRects().length===0);
  })()`);
  await click(quotaEntry+' > button',`document.querySelector('${quotaPanel}')?.innerText.includes('确认出口并检查配额')`);
  assert.match(await read(`document.querySelector('${quotaPanel}').innerText`),/配额读取失败，需要一次受控检查[\s\S]*不会发送消息/);
  assert.equal((await stats()).recoveries.length,beforeQuota,'quota consumer reads without probing');
  assert.equal(await hiddenRecoveryControlsHaveNoLayout(`document.querySelector('${quotaPanel}')`),true,'paused quota card hides unavailable actions in actual layout');
  assert.equal((await stats()).starts.length,1);
  const technicalSummary=quotaPanel+' .recovery-technical > summary';
  await bt('focus',technicalSummary);
  await bt('press','Enter');
  await until('technical details expanded by keyboard',()=>read(`document.querySelector('${quotaPanel} .recovery-technical').open`));
  assert.equal(await read(`(() => {const d=document.querySelector('${quotaPanel} .recovery-technical');const b=d.querySelector('.disclosure-body');return b.checkVisibility() && b.firstElementChild.getBoundingClientRect().left>d.getBoundingClientRect().left && b.getBoundingClientRect().top>d.querySelector('summary').getBoundingClientRect().bottom})()`),true,'shared quota consumer has a visible owned technical body');
  await bt('scrollintoview',quotaPanel+' .recovery-technical');
  await bt('screenshot',path.join(root,'quota-recovery-guidance.png'));
  console.log('PASS: quota diagnostics also expose the shared guidance without a recovery request or send.');
  const beforeRedraw=(await stats()).recovery_reads;
  await bt('eval',`window.acceptRecoveryCard=document.querySelector('${quotaPanel}'); window.AgentMonitor.renderQuotaAccounts(window.AgentMonitor.quotaSnapshot());`);
  assert.equal(await read(`window.acceptRecoveryCard===document.querySelector('${quotaPanel}') && window.acceptRecoveryCard.closest('details.note-disclosure').open`),true,'snapshot redraw preserves the open live card');
  assert.equal((await stats()).recovery_reads,beforeRedraw,'identical snapshot redraw does not issue another status request');
  // Another tab's successful recovery must reconcile the already-open account card.
  await configure({paused:false});
  await bt('eval',"document.dispatchEvent(new Event('agent-monitor:recovery-state'))");
  await until('external recovery updates existing card',()=>read(`!document.querySelector('${primary}').disabled && document.querySelector('${panel} h3').innerText==='当前没有通道暂停'`));
  assert.equal((await stats()).recoveries.length,beforeQuota);
  assert.equal((await stats()).starts.length,1);
  console.log('PASS: another consumer can remove the pause without leaving the account card stale.');
  await bt('eval',"fetch('/fixture/quota').then(r=>r.json()).then(q=>window.AgentMonitor.renderQuotaAccounts(q))");
  await until('recovery history survives snapshot clearing',()=>read("window.acceptRecoveryCard.isConnected && window.acceptRecoveryCard.closest('details.note-disclosure').open && window.acceptRecoveryCard.querySelector('h3').innerText==='当前没有通道暂停'"));
  assert.equal((await stats()).recoveries.length,beforeQuota);

  assert.equal(await hiddenRecoveryControlsHaveNoLayout('window.acceptRecoveryCard'),true,'recovered quota card hides unavailable actions in actual layout');
  console.log('PASS: snapshots preserve open recovery history and never replay a provider check.');

  }

  }
} catch(error) {
  failure=error;
  if (browserAttempted && fs.existsSync(pidFile)) {
    try {
      const observed=await read(`({url:location.href,hidden:document.hidden,resources:performance.getEntriesByType("resource").filter(e=>/runtime-context|timezone/.test(e.name)).map(e=>[e.responseStatus,e.duration]),overview:["overview-context-status","overview-quota-status","quota-match-count","client-quota-status"].map(id=>document.getElementById(id)?.innerText),recovery:document.querySelector('#codex-recovery-body .quota-recovery-panel')?.innerText,quota:document.querySelector('tr[data-account-id="workspace-0"]')?.innerText,cards:document.querySelectorAll('.codex-account-card').length,selection:document.querySelector('#codex-selection-count')?.textContent,batchPanelHidden:document.querySelector('#codex-batch-panel')?.hidden,batchNext:{text:document.querySelector('#codex-batch-next')?.textContent,disabled:document.querySelector('#codex-batch-next')?.disabled},pause:document.querySelector('[data-codex-pause-id="fixture-pause"]')?.textContent,dialog:document.querySelector('dialog[open]')?.textContent,buttons:[...document.querySelectorAll('dialog button')].map(e=>({text:e.textContent,disabled:e.disabled,rect:e.getBoundingClientRect().toJSON()}))})`);
      console.error('Fixture failure evidence: '+JSON.stringify({counts:((s)=>({pairs:s.pair_requests,status:s.status_requests,previews:s.previews,starts:s.starts?.length,recoveries:s.recoveries?.length,resumes:s.resumes?.length,writes:s.writes}))(await stats()),page:observed}));
    } catch { console.error('Fixture page failure evidence unavailable; original error retained.'); }
  }
}
finally {
  clearTimeout(timer);
  try {
    if(browserAttempted) {
      if(!daemonPid && fs.existsSync(pidFile)) daemonPid=Number(fs.readFileSync(pidFile,'utf8'));
      await browserCommand(['close'],true);
    }
  } catch(error) {
    failure ||= error;console.error('Test Chrome cleanup failed: '+error.message);
    if(Number.isInteger(daemonPid) && daemonPid>1) {
      try {process.kill(daemonPid,'SIGTERM');} catch(e) {if(e.code!=='ESRCH')console.error('Daemon termination failed: '+e.message);}
    }
  }
  // A browser cleanup error must not skip the fixture and native daemon cleanup.
  try { await stopChildren();fs.rmSync(sockets,{recursive:true,force:true});console.log('Isolated evidence retained at '+root); }
  catch(error) { failure ||= error;console.error('Cleanup incomplete; isolated evidence retained at '+root); }
}
if(failure) { console.error('FAIL: '+failure.message);process.exitCode=1; }
else if(args.launchd) {
  try {
    const pending=execute(python,[path.join(repo,'scripts/accept_connector_lifecycle.py')],{cwd:repo,timeout:360000});
    lifecycle=pending.child;
    const result=await pending;
    process.stdout.write(result.stdout);
  } catch(error) { console.error(error.stdout || '');console.error(error.stderr || 'Lifecycle acceptance failed');process.exitCode=1; }
} else console.log('PASS: browser acceptance complete and owned processes closed. LaunchAgent lifecycle not requested (--launchd).');

process.removeListener('SIGINT', onInterrupt);
process.removeListener('SIGTERM', onTerminate);
