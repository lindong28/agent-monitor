"""Consumer-facing egress preview copy stays scoped to the requested action."""
import subprocess
import unittest
from pathlib import Path


class AccountEgressCopyTests(unittest.TestCase):
    def test_quota_recovery_error_names_route_bridge_and_no_account_message(self):
        script = r'''
import assert from "node:assert/strict";
import fs from "node:fs";
const source = fs.readFileSync("web/account-egress.js", "utf8");
const {previewEgress} = await import("data:text/javascript," + encodeURIComponent(source));
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.listeners={}; this.open=true; this.hidden=false; this.disabled=false; this.textContent=""; }
  setAttribute() {}
  replaceChildren(...nodes) { this.children=nodes; }
  append(...nodes) { this.children.push(...nodes); }
  addEventListener(name, fn) { this.listeners[name]=fn; }
  remove() { this.removals=(this.removals || 0)+1; }
  showModal() { this.open=true; }
  // A hidden Chrome tab can close the dialog while deferring its close event.
  close(value='') { this.open=false; this.returnValue=value; }
  get text() { return this.textContent + this.children.map(child => child.text || child.textContent || "").join("\n"); }
}
const body = {children:[], append(node){this.children.push(node);}};
globalThis.document = {createElement: tag => new Element(tag), body};
const signal = new AbortController().signal;
previewEgress(() => Promise.reject(new Error("请先连接浏览器所在设备的网络。")), [], signal, {
  approval_action: "quota-recovery", approval_scope: ["macstudio", "workspace"],
});
await new Promise(resolve => setImmediate(resolve));
const dialog = body.children[0];
const status = dialog.children.find(child => child.tag === "p");
assert.match(dialog.text, /凭据与执行主机：macstudio/);
assert.doesNotMatch(dialog.text, /无法取得完整出口时不会继续/);
assert.match(status.textContent, /目标机器的 Agent Monitor 路由桥出口预览未完成/);
assert.match(status.textContent, /尚未发送配额检查请求/);
assert.doesNotMatch(status.textContent, /尚未发送账号消息/);
assert.doesNotMatch(status.textContent, /网络。。|请求。。|。；/);
previewEgress(() => Promise.reject(new Error("所选设备已断开")), [], signal, {
  approval_action: "quota-auth-recovery", approval_scope: ["credential-host", "workspace"],
  connection: {id:"device"}, recovery_request: {profile:"monitor-fixture"},
});
await new Promise(resolve => setImmediate(resolve));
const deviceStatus = body.children[1].children.find(child => child.tag === "p");
assert.match(deviceStatus.textContent, /所选设备的 Agent Monitor 路由桥出口预览未完成/);
assert.doesNotMatch(deviceStatus.textContent, /目标机器的 Agent Monitor/);
assert.match(deviceStatus.textContent, /尚未刷新认证或查询配额/);
previewEgress(async () => ({confirmation:'fixture', checked_host:'Singapore', route_change:true,
  network_device:{id:'new-connection',label:'Singapore'},
  network_context:{device:{id:'old-connection',label:'US'},preview:{targets:[{host:'chatgpt.com',ip:'192.0.2.1',country_code:'US'}]}},
  targets:[{host:'chatgpt.com',ip:null,country_code:null}]}), [], signal,
  {approval_action:'quota-recovery',recovery_request:{operation_id:'fixture'}});
await new Promise(resolve => setImmediate(resolve));
const changed = body.children[2];
assert.match(changed.text,/原任务出站设备：US.*旧|原任务出站设备：US.*old-conn/);
assert.match(changed.text,/确认改用 Singapore/);
assert.match(changed.text,/原预览：192.0.2.1.*本次预览：IP 未知/);
assert.doesNotMatch(changed.text,/无法取得完整出口时不会继续/);

const tick=()=>new Promise(resolve=>setImmediate(resolve));
for (const [action,scope,wrong] of [
  ["batch-start", "之前已发送的所选账号也会再次发送", "只继续本批未发送"],
  ["batch-retry", "只继续本批未发送", "这是新一轮"],
]) {
  const control=new AbortController();
  const pending=previewEgress(async()=>({confirmation:"test",targets:[]}),
    [{email:"a@example.test",account_id:"work-a"}],control.signal,{approval_action:action});
  await tick();
  const dialog=body.children.at(-1);
  assert(dialog.text.includes(scope) && !dialog.text.includes(wrong));
  assert(dialog.text.includes("a@example.test（work-a）") && dialog.text.includes("发送会使用账号额度"));
  control.abort();
  assert.equal(await pending,null);
}
for (const action of ['confirm','cancel','escape','abort','late-preview','external-close','invalid-preview']) {
  const control=new AbortController(), replies=[];
  let preview;
  previewEgress(()=>new Promise(resolve=>{preview=resolve}),[],control.signal,{approval_action:'quota-recovery'})
    .then(value=>replies.push(value));
  const item=body.children.at(-1), [cancel,confirm]=item.children.at(-1).children;
  confirm.listeners.click();
  await tick();
  assert.equal(item.open,true,'a pending preview cannot be confirmed');
  assert.deepEqual(replies,[]);
  if(action!=='late-preview') {
    preview({targets:[{host:'test.invalid'}],confirmation:action==='invalid-preview'?null:'receipt'});
    await tick();
  }
  if(action==='confirm') {confirm.listeners.click();confirm.listeners.click();}
  else if(action==='escape') item.listeners.cancel({preventDefault(){}});
  else if(action==='abort') control.abort();
  else if(action==='external-close') {item.close('send');item.listeners.close();}
  else {
    if(action==='invalid-preview') {confirm.listeners.click();assert.equal(item.open,true);}
    cancel.listeners.click();
    if(action==='late-preview')preview({targets:[{host:'test.invalid'}],confirmation:'late'});
  }
  await tick();
  const expected=[action==='confirm'?'receipt':null];
  assert.deepEqual(replies,expected,action+' must settle before a deferred close event');
  item.listeners.close();control.abort();confirm.listeners.click();
  await tick();
  assert.deepEqual(replies,expected);assert.equal(item.removals,1);
}
// Background tabs may delay timers past the receipt's server lifetime.
let now = Date.now(), requests = 0;
const realNow = Date.now;
Date.now = () => now;
const answers = [];
previewEgress(async () => ({targets:[{host:'example.test'}], confirmation:'receipt-' + ++requests,
  confirmation_ttl_seconds:120}), [], signal, {approval_action:'quota-recovery'}).then(value=>answers.push(value));
await tick();
const expired=body.children.at(-1), actions=expired.children.at(-1).children;
now += 121000;
actions[1].listeners.click();
await tick();
assert.deepEqual(answers,[], 'an expired receipt must never be submitted');
assert.equal(requests,1, 'expiry alone does not request a new preview');
const retry = actions.find(b=>b.textContent==='重新预览出口');
assert(retry && !retry.hidden);
retry.listeners.click();
await tick();
assert.equal(requests,2);
assert.deepEqual(answers,[], 'fresh preview needs a separate explicit confirmation');
actions[1].listeners.click();
await tick();
assert.deepEqual(answers,['receipt-2']);
Date.now = realNow;
// An incomplete preview may be checked from the same dialog, without consuming
// the account approval or bypassing the longer anonymous target cooldown.
for (const payload of [{approval_action:'quota-recovery'}, {}]) {
  const control = new AbortController(), calls = [], results = [];
  let clock = realNow();
  let elapsed = 0;
  Date.now = () => clock;
  Object.defineProperty(performance, 'now', {configurable: true, value: () => elapsed});
  previewEgress(async (action, request) => {
    calls.push([action,request]);
    return {checked_host:'original', confirmation:'preview-'+calls.length, confirmation_ttl_seconds:120,
      targets:[{host:'chatgpt.com',ip:null,country_code:null,retry_after_seconds:60},
        {host:'auth.openai.com',ip:null,country_code:null,retry_after_seconds:180}]};
  }, [], control.signal, payload).then(v=>results.push(v));
  await tick();
  const item = body.children.at(-1), buttons = item.children.at(-1).children;
  const again = buttons.find(b=>b.textContent==='重新预览出口');
  assert(again && !again.hidden, 'incomplete preview should expose a recheck');
  assert(again.disabled);
  clock += 1800000;  // Wall clock jumps forward while only 121 seconds elapse.
  elapsed += 121000;
  if (payload.approval_action) buttons[1].listeners.click();
  again.listeners.click();
  assert.equal(calls.length,1);
  assert.deepEqual(results,[]);
  elapsed += 60000;
  again.listeners.click();
  await tick();
  assert.deepEqual(calls,[['egress-preview',payload],['egress-preview',payload]]);
  assert.deepEqual(results,[]);
  control.abort();
  await tick();
  assert.deepEqual(results,[null]);
  Date.now = realNow;
  delete performance.now;
}
for (const paired of [false, true]) {
  const control = new AbortController();
  let elapsed = 0, previews = 0;
  Object.defineProperty(performance, 'now', {configurable:true, value:() => elapsed});
  const payload = {approval_action:'quota-recovery', ...(paired ? {connection:{id:'original'}} : {})};
  const pending = previewEgress(async () => ({confirmation:'test-' + ++previews,
    targets:[{host:'chatgpt.com',ip:null,country_code:null,retry_after_seconds:60},
      {host:'auth.openai.com',ip:'1.1.1.1',country_code:'SG',retry_after_seconds:90}]}), [], control.signal, payload);
  await tick();
  const retry = body.children.at(-1).children.at(-1).children[2];
  elapsed = 61000;
  retry.listeners.click();
  await tick();
  assert.equal(previews, paired ? 2 : 1);
  control.abort();
  assert.equal(await pending, null);
  delete performance.now;
}
for (const closeFailed of [false, true]) {
  const control = new AbortController(), sent = [];
  let elapsed = 0;
  Object.defineProperty(performance, 'now', {configurable: true, value: () => elapsed});
  const payload = {approval_action:'quota-auth-recovery', recovery_request:{operation_id:'prepared'}};
  const pending = previewEgress(async (_, request) => {
    assert.equal(request,payload);
    sent.push(request);
    if (sent.length === 1) throw new Error("原设备路由改变", {cause:{
      started:false, reason:"probe_cooldown", retry_after_seconds:23}});
    return {confirmation:"new", targets:[{ip:'1.1.1.1',country_code:"SG",host:"chatgpt.com"}]};
  }, [], control.signal, payload, failure => { throw failure; });
  await tick();
  const item = body.children.at(-1), [close,approve,retry] = item.children.at(-1).children;
  assert.match(item.text,/原设备路由改变/);
  assert.match(item.text,/23 秒/);
  assert(!retry.hidden && retry.disabled && approve.disabled);
  retry.listeners.click();
  assert.equal(sent.length,1);
  if(closeFailed) {
    close.listeners.click();
    await assert.rejects(pending, e => e.cause.reason === "probe_cooldown" && e.retryAt === 23000);
  } else {
    elapsed=23000;
    retry.listeners.click();
    await tick();
    assert.equal(sent.length,2);
    assert(!approve.disabled && retry.hidden);
    approve.listeners.click();
    assert.equal(await pending,"new");
  }
  delete performance.now;
}
const aborted=new AbortController();aborted.abort();
assert.equal(await previewEgress(()=>assert.fail('aborted previews must not start'),[],aborted.signal,{}),null);

'''
        result = subprocess.run(['node', '--input-type=module', '-e', script], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
