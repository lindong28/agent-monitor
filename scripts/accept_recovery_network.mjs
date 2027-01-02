import assert from 'node:assert/strict';

// The fixture substitutes anonymous probe results and provider I/O only.
// Use the page's own confirmation, forwarding and owner admission paths.
export async function verifyRecoveryNetwork({url, ownerOrigin, stats, configure, read, bt, click, until, openAccount}) {
  const runtime = await (await fetch(url+'/api/runtime-context')).json();
  assert.equal(runtime.statistics_source,'hub');
  assert.equal(runtime.hub_url,ownerOrigin);
  assert.notEqual(url,ownerOrigin);
  const original = await stats();
  const panel = '#codex-recovery-body .quota-recovery-panel';
  const dialog = 'dialog.account-egress-dialog[open]';
  const probe = panel+' [data-recovery-action="probe"]';
  const update = panel+' [data-recovery-action="read"]';
  const repair = `[data-reader-state="codex-account:${original.profile}:repair-login"]`;
  const visible = selector => `!!document.querySelector('${selector}')?.checkVisibility()`;
  const text = selector => `(document.querySelector('${selector}')?.innerText || "")`;
  const ready = `${visible(probe+':enabled')} && !document.querySelector('dialog[open]')`;
  const approved = dialog+' button.btn-primary:not([hidden]):enabled';
  async function open() {
    await bt('open',url+'/accounts');
    const manage = `#managed-index a[href*="${original.profile}"]`;
    await until('account directory',()=>read(visible(manage)));
    await click(manage,visible(repair));
    const opened = await read(`(() => {
      const button=document.querySelector('${repair}');
      return {shown:button.checkVisibility(),closed:button.closest('details:not([open])')?.id,
        blocked:button.closest('[hidden]')?.id,notice:document.querySelector('#codex-account-notice')?.textContent,
        errors:window.fixtureErrors, rect:button.getBoundingClientRect().toJSON()};
    })()`);
    assert.ok(opened.shown,JSON.stringify(opened));
    await openAccount(original.profile);
    await click(repair,ready);
    assert.match(await read(text(panel)),/刷新认证并检查配额/);
  }
  async function preview() {
    await click(probe,visible(approved));
    const description = await read(text(dialog));
    for(const expected of ['recover@example.test','workspace-recover','original-device','chatgpt.com','auth.openai.com']) {
      assert(description.includes(expected),expected+' on the selected device');
    }
  }
  const post = '/api/quota-recovery';
  const last = async (reason, path=post) => {
    const current = await stats();
    assert.deepEqual(current.forwarded.at(-1),{path,status:409,reason,started:false});
    assert.equal(current.provider_reads,0);
    assert.equal(current.paused,true);
  };
  for (const condition of ['operation','pause','unavailable']) {
    await open();
    await preview();
    await configure({condition});
    await click(approved,`!document.querySelector('dialog[open]') && document.querySelector('${panel}')?.getAttribute('aria-busy')==='false'`);
    await last(condition==='unavailable'?'observation_unavailable':'task_changed');
    if (condition !== 'unavailable') {
      assert.match(await read(text(panel)),/未启动.*变化/);
      await bt('click',update);
      await until('original refusal retained',()=>read(`document.querySelector('${panel}').getAttribute('aria-busy')==='false' && ${text(panel)}.includes('任务已变化')`));
      if (condition === 'operation') {
        // Keep the changed operation in place. A new preview for B still cannot own A's pause.
        await click(probe,`${visible(dialog)} && ${text(dialog)}.includes('已变化')`);
        await last('task_changed','/api/codex-accounts/egress-preview');
        await click(dialog+' button:not(.btn-primary)',`!document.querySelector('dialog[open]')`);
      }
    }
    await configure({condition:'original'});
  }
  await open();
  await preview();
  await configure({condition:'before_start'});
  await click(approved,`${text(panel)}.includes('设备网络已变化') && ${text(panel)}.includes('秒才能重新预览')`);
  await last('route_changed');
  const oldReading = await read(text(panel+' .recovery-technical-body'));
  await bt('click',update);
  await until('read-back after refusal',()=>read(`document.querySelector('${panel}')?.getAttribute('aria-busy')==='false' && ${text(panel)}.includes('检查未启动')`));
  assert.equal(await read(`document.querySelector('${probe}').disabled`),true);
  assert(!oldReading.includes('Bearer '));
  // A second tab or reload has no countdown. Owner admission still applies.
  await open();
  const wait = `${text(dialog)}.includes('秒才能重新预览')`;
  await click(probe,wait);
  await last('probe_cooldown','/api/codex-accounts/egress-preview');
  await click(dialog+' button:not(.btn-primary)',`${text(panel)}.includes('秒才能重新预览') && !document.querySelector('dialog[open]')`);
  assert.doesNotMatch(await read(text(panel)),/已取消检查/);
  await open();
  await click(probe,wait);
  const again = dialog+' button.btn-primary:not([hidden])';
  assert.equal(await read(`document.querySelector('${again}').disabled`),true);
  const before = await stats();
  assert.deepEqual(before.probes.toSorted(),['auth.openai.com','chatgpt.com']);
  console.log('Stale operation, pause, missing observation and changed route all stopped. Waiting for the original probe cooldown.');
  await until('re-preview enabled without dispatch',()=>read(visible(again+':enabled')),70000);
  assert.deepEqual((await stats()).forwarded,before.forwarded);
  await click(again,`${text(dialog)}.includes('缓存结果') && ${visible(approved)}`);
  assert.equal((await stats()).provider_reads,0,'preview alone must not dispatch');
  await click(approved,`!document.querySelector('dialog[open]') && ${text(panel)}.includes('已复验并保存')`);
  const completed = await stats();
  assert.deepEqual(completed.probes.slice(2),['chatgpt.com']);
  assert.equal(completed.provider_reads,1);
  assert.equal(completed.route_checks,1);
  assert(!completed.paused && completed.published);
  assert.equal(completed.forwarded.filter(f=>f.path===post && f.status===200).length,1);
  assert.equal(completed.last_recovery.request.pause_id,original.pause);
  assert.equal(completed.last_recovery.request.operation_id,original.operation);
  const owner = await (await fetch(ownerOrigin+'/api/codex-accounts/observed',{headers:{'X-Agent-Monitor':'codex-accounts'}})).json();
  const account = owner.accounts.find(a=>a.id===original.profile);
  assert.equal(account.operation.id,original.operation);
  assert.equal(account.operation.quota_status,'observed');
  assert.equal(account.operation.message_status,'not_sent');
  assert.equal(account.last_quota.observed_at,completed.last_recovery.reading_observed_at);
  await bt('reload');
  await until('original card after reload',()=>read(`!!document.querySelector('article[data-id="${original.profile}"]')`));
  assert.equal(await read(`!!document.querySelector('${repair}')`),false);
  assert.equal((await stats()).provider_reads,1);
  console.log('One fresh confirmation, one owner save, no sends or repeated recovery. Original member and task verified.');
  await configure({condition:'fresh_pause'});
  await open();
  await preview();
  await configure({condition:'replaced'});
  await click(approved,`!${visible(dialog)} && ${text(panel)}.includes('已检测到此账号的新凭据')`);
  const changed = await stats();
  assert.equal(changed.provider_reads,1,'an obsolete renewal may not start');
  assert.deepEqual(changed.forwarded.at(-1),{path:post,status:409,reason:'task_changed',started:false});
  assert.doesNotMatch(await read(text(panel)),/刷新认证并检查配额/);
  await preview();
  await click(approved,`!${visible(dialog)} && ${text(panel)}.includes('已复验并保存')`);
  const fresh = await stats();
  assert.equal(fresh.provider_reads,2);
  assert.equal(fresh.route_checks,2);
  assert.equal(fresh.paused,false);
  assert.equal(fresh.last_recovery.request.mode,undefined);
  assert.notEqual(fresh.last_recovery.request.pause_id,original.pause);
  assert.notEqual(fresh.last_recovery.request.operation_id,original.operation);
  assert.deepEqual(fresh.probes,completed.probes);
  console.log('A replacement login used one quota read and no renewal. Valid observations reused.');
}
