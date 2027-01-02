// Full-page browser acceptance. The CLI launcher and fixture lifetime belong
// to accept_device_connection.mjs. No test-only controls ship in the Web UI.
import assert from 'node:assert/strict';

export async function verifyNativeClients({url, stats, read, bt, click, until}) {
  const state = await stats();
  const ids = state.ids;
  const visible = selector => '!!document.querySelector(' + JSON.stringify(selector) + ')?.checkVisibility()';
  const exists = selector => '!!document.querySelector(' + JSON.stringify(selector) + ')';
  const selector = '#client-account-owner';
  const dialog = 'dialog[open] button.btn-primary:not([hidden]):not(:disabled)';
  const title = owner => 'document.querySelector("#client-accounts-grok h2")?.innerText.includes("由 ' + owner + ' 管理")';
  const probe = async () => {
    // Simulate only the local browser popup. Validate the actual nonce, owner
    // and page origin, then let the regular device validation run over HTTP.
    assert.equal(await read('(' + function() {
      window.confirm = message => {
        window.fixtureConfirmation = message;
        return message.includes('不会重发') || message.includes('已发送的请求无法撤回');
      };
      window.open = address => {
        const u = new URL(address);
        if (u.origin !== 'http://127.0.0.1:39002' || u.pathname !== '/pair' ||
            u.searchParams.get('origin') !== window.location.origin) throw Error('wrong pairing origin');
        const nonce = u.searchParams.get('nonce');
        const owner = u.searchParams.get('account_owner') || 'hub';
        const frame = document.createElement('iframe');
        frame.hidden = true;
        document.body.append(frame);
        const popup = frame.contentWindow;
        fetch('/fixture/'+owner).then(r=>r.json()).then(connection=>window.dispatchEvent(new MessageEvent('message',{
          origin:u.origin,source:popup,data:{type:'agent-monitor-network',nonce,connection}
        })));
        return popup;
      };
      return true;
    }.toString() + ')()'), true);
  };
  async function selectOwner(owner) {
    await bt('select', selector, owner);
    await until(owner+' selected', () => read(title(owner)));
    assert.equal(await read('new URL(location.href).searchParams.get("account_owner")'),owner === 'local' ? 'local' : null);
  }
  async function verifyGrok(owner) {
    const card = '#client-accounts-grok article[data-id="native"]';
    const before = (await stats()).calls;
    if (!(await read(visible(card+' code')))) await click(card+' > details > summary',visible(card+' code'));
    const facts = await read('(' + function(selector) {
      const row = document.querySelector(selector);
      return {text:row.innerText, codes:Array.from(row.querySelectorAll("code"),e=>e.innerText),
        blocked:["quota","send"].every(k=>row.querySelector('[data-client-action="'+k+'"]').disabled),
        observed:document.querySelector("#client-account-observed").innerText};
    }.toString()+')('+JSON.stringify(card)+')');
    assert.deepEqual(facts.codes, ['grok','agent-monitor client grok native']);
    assert(facts.blocked && facts.text.includes(owner+'@grok.invalid') && facts.text.includes('/usage'));
    for (const [value, expected] of [['missing-account@example.invalid',false],[owner+'@grok.invalid',true],['',true]]) {
      await read(`(() => { const input = document.querySelector('#client-accounts-grok input[type="search"]');
        input.value = ${JSON.stringify(value)}; input.dispatchEvent(new Event('input',{bubbles:true})); return true; })()`);
      const result = await read(`(() => { const row = document.querySelector(${JSON.stringify(card)});
        return {hidden:row.hidden, visible:row.checkVisibility()}; })()`);
      assert.deepEqual(result,{hidden:!expected,visible:expected},'Grok search '+JSON.stringify(result));
    }
    if (owner === "hub") assert(facts.observed.includes("local@grok.invalid") && facts.observed.includes("快照发布"));
    assert.deepEqual((await stats()).calls,before);
  }
  async function verifyTerminal(owner, changeReading = false) {
    const card = '#client-accounts-agy article[data-id="native"]';
    const before = (await stats()).calls;
    if (!(await read(visible(card+' code')))) await click(card+' > details > summary',visible(card+' code'));
    if (owner==='hub' && !(await read(visible('#client-account-observed')))) {
      await click('details:has(> #client-account-observed) > summary', visible('#client-account-observed'));
    }
    const facts = await read('(' + function(selector) {
      const element = document.querySelector(selector);
      return {
        text:element.innerText, codes:[...element.querySelectorAll('code')].map(e=>e.innerText),
        sendDisabled:element.querySelector('[data-client-action="send"]').disabled,
        observed:document.querySelector('#client-account-observed').innerText
      };
    }.toString()+')('+JSON.stringify(card)+')');
    assert.deepEqual(facts.codes,['agy','agent-monitor client agy native']);
    assert(facts.text.includes(owner+'@fixture.invalid') && facts.text.includes('登录身份未核实') && facts.sendDisabled);
    assert(facts.text.includes(owner==='local'?'26%':'75%') && facts.text.includes('12（单位未说明）'));
    assert(facts.text.includes('上次预计重置时间已过') && facts.text.includes('配置 Hub 后'));
    const expired = 'document.querySelectorAll(' + JSON.stringify(card+' [data-client-reset].is-stale') + ').length';
    assert.equal(await read(expired),1);
    await read('window.fixtureClock = Date.now; Date.now = () => Date.parse("2099-01-02T00:00:00Z"); true');
    const showExpiry = async count => {
      // A periodic passive receipt refresh may already have caught up with the clock.
      await bt('click','#client-accounts-reload');
      await until('reset labels after clock change',()=>read(expired+' === '+count+' && '+visible(card+' code')));
    };
    try {
      await showExpiry(2);
    } finally {
      await read('Date.now = window.fixtureClock; delete window.fixtureClock; true');
    }
    await showExpiry(1);
    if (owner==='hub') assert(facts.observed.includes('local@fixture.invalid') && facts.observed.includes('26%'),facts.observed.slice(0,260));
    await read('window.fixtureCopy=null;Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async s=>{window.fixtureCopy=s;}}}); true');
    await click(card+' .account-detail-section:last-child button:last-child','window.fixtureCopy === "agent-monitor client agy native"');
    if (changeReading) {
      const edit = card+' .client-name-edit input';
      await click(card+' details:has(> .client-name-edit) > summary', visible(edit));
      await bt('fill', edit, 'Unsaved name');
      assert.equal(await read('fetch("/fixture/reading/'+owner+'",{method:"POST"}).then(r=>r.json()).then(v=>v.accepted)'),true);
      await click('#client-accounts-reload', 'document.querySelector('+JSON.stringify(card)+').innerText.includes("剩余 52%")');
      assert.equal(await read('document.querySelector('+JSON.stringify(edit)+').value'),'Unsaved name');
      console.log('Verified '+owner+' quota update with an unsaved name.');
    }
    assert.deepEqual((await stats()).calls,before);
    console.log('Verified '+owner+' optional agy command, separate email, units, expiry and no provider action.');
  }
  async function verifySharedQuota(owner) {
    const card = '#client-accounts-agy article[data-id="native"]';
    const action = name => card+' button[data-client-action="'+name+'"]';
    const before = (await stats()).calls[owner].agy;
    assert(await read(exists(action('auto')+':disabled')));
    for (const step of ['quota','auto']) {
      await until('shared '+step+' available',()=>read(exists(action(step)+':enabled')));
      await click(action(step),visible(dialog));
      const confirmation = await read('document.querySelector("dialog[open]").innerText');
      assert(confirmation.includes('共享登录') && confirmation.includes(owner+'@fixture.invalid')
        && confirmation.includes('Fixture '+owner),confirmation);
      assert.equal(confirmation.includes("自动查询最短间隔一小时"),step==="auto");
      await click(dialog,'!document.querySelector("dialog[open]")');
      await until('shared '+step+' receipt', async()=>{
        const row = (await stats()).agy[owner];
        return step==='quota' ? row.quota?.source==='agy 原生查询' : row.automatic;
      });
    }
    await bt('reload');
    await until('shared observation on reload',()=>read(title(owner)+' && '+exists(action('send')+':disabled')));
    const stored = await stats();
    const p = stored.agy[owner];
    assert.equal(p.bound,false);
    assert.equal(p.quota.observed_email,owner+'@fixture.invalid');
    assert.equal(p.quota.windows[0].remaining,43);
    assert.deepEqual(stored.calls[owner].agy,[...before,['quota','native']]);
    console.log('Verified '+owner+' shared login preview, manual quota, separate enrollment and no send.');
  }
  async function verifyExisting(owner) {
    const before = await stats();
    const post = async path => assert.equal((await fetch(url+'/fixture/'+path+'/'+owner,{method:'POST'})).ok,true);
    await post("registered");
    await bt("reload");
    await until("registered owner "+owner,()=>read(title(owner)));
    await probe();
    for (const aid of ['agy','grok']) {
      const card = '#client-accounts-'+aid+' article[data-id="native"]';
      const action = name => card+' button[data-client-action="'+name+'"]';
      if (!(await read(visible(card+' code')))) await click(card+' > details > summary',visible(card+' code'));
      const launch = card+' .account-detail-section:last-child';
      await read('window.fixtureCopy=null;Object.defineProperty(navigator,"clipboard",{configurable:true,value:{writeText:async s=>{window.fixtureCopy=s;}}}); true');
      const entries = await read('Array.from(document.querySelectorAll('+JSON.stringify(launch+' button')+'),b=>b.innerText)');
      assert.deepEqual(entries,['复制原命令','复制按账号统计的命令']);
      await click(launch+' button:first-of-type','window.fixtureCopy === '+JSON.stringify(aid));
      await click(launch+' button:last-child','window.fixtureCopy === '+JSON.stringify('agent-monitor client '+aid+' native'));
      for (const step of ['login','send']) {
        await until(owner+' '+aid+' '+step+' ready',()=>read(exists(action(step)+':enabled')));
        await click(action(step),visible(dialog));
        const message=await read('document.querySelector("dialog[open]").innerText');
        assert(message.includes(owner+'@') && message.includes(step==='send'?'Reply with OK.':'暂停自动查询'),message);
        if (aid==='grok') assert(message.includes('team-A'),message);
        await click(dialog,'!document.querySelector("dialog[open]")');
        if (step==='login') {
          await until('original page received challenge',()=>read('document.querySelector('+JSON.stringify(card)+').innerText.includes("SYNTHETIC")'));
          await post("reauth");
        }
        await until(step+' at '+owner,async()=> (await stats())[aid][owner].last[step]?.status==='completed');
        if (step==='login' && aid==='agy') {
          const contents='document.querySelector('+JSON.stringify(card)+').innerText';
          await until('current account reading',()=>read(contents+'.includes("查额时已核实") && !'+contents+'.includes("登录身份未核实")'));
        }
      }
      const after=await stats(), p=after[aid][owner];
      assert.equal(p.automatic,false);
      assert.equal(p.bound,false);
      assert.deepEqual(p.last.login.identity,p.last.send.identity);
      assert.equal(JSON.stringify(p).includes('SYNTHETIC'),false);
      assert.deepEqual(after.calls[owner][aid],[...before.calls[owner][aid],['login','native'],['send','native']]);
    }
    const route='POST /api/client-accounts/start';
    assert.equal((await stats()).forwarded[route]-before.forwarded[route],owner==='hub'?4:0);
    console.log('Verified '+owner+' reauthentication, original account, separate test and one receipt for both clients.');
  }
  async function verify(agent, owner) {
    const section = '#client-accounts-'+agent;
    const [a,b,c] = ids[owner][agent];
    const checkbox = id => section+' article[data-id="'+id+'"] input[data-client-select]';
    const send = section+' .account-list-toolbar button.btn-primary';
    const resume = section+' [data-client-resume="send"]';
    const release = section+' > .quota-scope > button';
    for (const id of [a,b,c]) {
      await click(checkbox(id), exists(checkbox(id)+':checked'));
    }
    await click(send,visible(dialog));
    const confirmation = await read('document.querySelector("dialog[open]").innerText');
    assert(confirmation.includes('provider.invalid') && confirmation.includes('Fixture '+owner),confirmation);
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until(agent+' interruption on the account page',()=>read(visible(release)));
    const interrupted = (await stats()).batches[owner][agent];
    assert.deepEqual(interrupted.items.map(item=>item.operation.status),['completed','unknown','not_sent']);
    assert.deepEqual(interrupted.remaining, [c]);
    assert.equal(await read(exists(resume+':disabled')),true);
    await bt('reload');
    await until('persisted interruption',()=>read(title(owner)+' && '+visible(release)));
    await probe();
    await click(release,exists(resume+':enabled'));
    assert.equal(await read(exists(section+' article[data-id="'+c+'"] [data-client-action="send"]:disabled')),true);
    assert.equal(await read(exists(section+' [data-client-close="send"]:enabled')),true);
    const continuation = await read('document.querySelector("'+section+' .client-account-receipts").innerText');
    assert(continuation.includes('本次继续：C'),continuation);
    await click(resume,visible(dialog));
    const accounts = await read('document.querySelector("dialog[open]").innerText');
    assert(!accounts.includes(owner+'-A') && !accounts.includes(owner+'-B') && accounts.includes(owner+'-C'),accounts);
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until('original batch exhausted',()=>read('!'+exists(resume)));
    const after = await stats();
    const final = after.batches[owner][agent];
    assert.equal(final.id,interrupted.id);
    assert.deepEqual(final.items.map(item=>item.operation.status),['completed','unknown','completed']);
    assert.deepEqual(final.items.slice(0,2).map(i=>i.operation.id),interrupted.items.slice(0,2).map(i=>i.operation.id));
    assert.equal(final.items[2].operation.continues,interrupted.items[2].operation.id);
    assert.deepEqual(after.calls[owner][agent].filter(([action])=>action==='send').map(([,name])=>name),['A','B','C']);
    await bt('reload');
    const receipt = section+' .client-account-receipts details[id^="client-batch-"]';
    await until('reopen original receipts',()=>read(title(owner)+' && '+exists(receipt)));
    if (!(await read(exists(receipt+'[open]')))) await click(receipt+' > summary',exists(receipt+'[open]'));
    const text = await read('document.querySelector('+JSON.stringify(receipt)+').innerText');
    assert(text.includes('客户端暂停已于') && text.includes('解除') && text.includes('账号暂停仍生效'),text.slice(0,480));
    const observed = await read('(' + async function(owner, agent) {
      const base = owner === 'local' ? '/api/local-client-accounts' : '/api/client-accounts';
      const r = await fetch(base + '/observed', {headers: {'X-Agent-Monitor':'action'}});
      if (!r.ok) return {status:r.status};
      const data = await r.json();
      const batch = data.providers.find(p=>p.id===agent).batches.send;
      return {owner:data.management_machine, id:batch.id, states:batch.items.map(i=>i.operation.status),
        events:Object.values(batch.restriction_receipts).map(e=>e.state).sort()};
    }.toString() + ')(' + JSON.stringify(owner) + ',' + JSON.stringify(agent) + ')');
    assert.deepEqual(observed,{owner,id:final.id,states:['completed','unknown','completed'],events:['active','released']});
    assert.deepEqual((await stats()).calls[owner][agent],after.calls[owner][agent]);
    await probe();
    console.log('Verified '+owner+'/'+agent+': persisted A completed, B unknown, C resumed once, same original batch. Released and active holds still visible.');
  }
  const missingFollowup = [];
  async function verifyInterruptedQuota(owner, boundary) {
    const [a,,c] = ids[owner].kimi;
    const section = '#client-accounts-kimi';
    const card = id => section+' article[data-id="'+id+'"]';
    const toolbar = section+' .account-list-toolbar button';
    const resume = section+' [data-client-resume="send"]';
    const release = section+' > .quota-scope > button';
    const receipt = '#client-batch-kimi-send';
    const before = await stats();
    const previous = before.calls[owner].kimi.length;
    await probe();
    assert(await read('fetch("/fixture/interrupt/'+owner+'/'+boundary+'",{method:"POST"}).then(r=>r.json()).then(v=>v.accepted)'));
    const selected = exists(section+' [data-client-select]:checked');
    if (await read(selected)) await click(toolbar+':first-of-type','!'+selected);
    for (const id of [a,c]) {
      const checkbox = card(id)+' input[data-client-select]';
      // An expanded batch or receipt can put the next row behind the sticky
      // toolbar. Verify the hit target before the single physical click.
      await until('unobscured member', () => read('(' + function(q) {
        const input = document.querySelector(q);
        if (!input || input.disabled) return false;
        input.scrollIntoView({block:'center',behavior:'instant'});
        const r = input.getBoundingClientRect();
        return document.elementFromPoint(r.left+r.width/2,r.top+r.height/2)===input;
      }.toString() + ')('+JSON.stringify(checkbox)+')'));
      await click(checkbox,exists(checkbox+':checked'));
    }
    await until('quota batch ready after selecting targets',()=>read(visible(toolbar+'.btn-primary:not(:disabled)')));
    await click(toolbar+'.btn-primary',visible(dialog));
    await click(dialog,'!document.querySelector("dialog[open]")');
    const cancelled = boundary === 'cancel';
    if (cancelled) {
      const cancel = card(a)+' [data-client-cancel="quota"]';
      await until('owner saved a running quota follow-up',()=>read(exists(cancel)));
      if (!(await read(visible(cancel)))) await click(card(a)+' > details > summary',visible(cancel));
      await read('window.fixtureConfirmation=null;true');
      await click(cancel,'window.fixtureConfirmation?.includes("本批次")');
      await until('cancelled read, batch stopped',async()=> {
        const saved = await stats();
        return saved.kimi[owner][a].last.quota.status==='cancelled' &&
          saved.batches[owner].kimi.items[1].operation.status==='not_sent';
      });
      assert.deepEqual((await stats()).calls[owner].kimi.slice(previous),[['send','A'],['quota','A']]);
    }
    await until('stopped before next member',()=>read(visible(resume)));
    await bt('reload');
    await until('owner reopened after quota interruption',()=>read(title(owner)+' && '+visible(resume)));
    await probe();
    if (!(await read(exists(receipt+'[open]')))) await click(receipt+' > summary',visible(receipt+' section'));
    const query = card(a)+' [data-client-action="quota"]';
    if (!(await read(visible(query)))) await click(card(a)+' > details > summary',visible(query));
    const text = selector => read('document.querySelector('+JSON.stringify(selector)+').innerText');
    const summary = await text(receipt), account = await text(card(a));
    const dispatched = boundary==='during';
    const note = cancelled ? '补查额度已取消' : dispatched ? '补查额度的结果未知' : '未补查额度';
    const paused = await stats();
    const batch = paused.batches[owner].kimi;
    assert.deepEqual(batch.remaining,[c]);
    assert.equal(batch.items[0].operation.status,'completed');
    assert.deepEqual(paused.kimi[owner][a].quota,before.kimi[owner][a].quota);
    console.log('Interrupted '+owner+' '+boundary+' quota: batch note='+summary.includes(note)+
      ', account note='+account.includes(note)+', possible send warning='+account.includes('可能已发送'));
    if (!summary.includes(note) || !account.includes(note) || !summary.includes('单独刷新') ||
        account.includes('可能已发送') || account.includes('结果未知，勿重发')) missingFollowup.push(owner);
    if (dispatched) {
      assert(await read(exists(resume+':disabled')));
      await click(release,exists(resume+':enabled'));
    }
    await click(query,visible(dialog));
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until('only quota refreshed',async()=> (await stats()).kimi[owner][a].last.quota.status==='completed'
      && (await read(exists(resume+':enabled'))));
    await click(resume,visible(dialog));
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until('continued the unsent member',()=>read('!'+exists(resume)));
    const after = await stats();
    const calls = after.calls[owner].kimi.slice(previous);
    assert.deepEqual(calls,[['send','A'],...(dispatched || cancelled ? [['quota','A']] : []),['quota','A'],['send','C'],['quota','C']]);
    assert.equal(after.batches[owner].kimi.id,batch.id);
    assert.deepEqual(after.batches[owner].kimi.items[0].operation,batch.items[0].operation);
    console.log('Verified '+owner+' post-send quota interruption, independent refresh and continuation of C only.');
  }
  async function verifyRestored(owner) {
    const initial = await stats();
    const profile = Object.values(initial.kimi[owner]).find(p => p.name === 'Lost');
    assert(profile && !profile.bound && !profile.automatic && !Object.keys(profile.last).length);
    const card = '#client-accounts-kimi article[data-id="'+profile.id+'"]';
    const login = card+' [data-client-action="login"]';
    await click(card+' > details > summary',visible(login));
    const visibleText = await read('document.querySelector('+JSON.stringify(card)+').innerText');
    assert(visibleText.includes(owner+'-previous') && visibleText.includes('登录身份未核实'), visibleText);
    assert(!await read(exists(login+':disabled')));
    for (const action of ['quota','send']) {
      assert(!await read(exists(card+' [data-client-action="'+action+'"]:not(:disabled)')));
    }
    assert(!visibleText.includes('agent-monitor client kimi'));
    await click(card+' > details > summary','!'+visible(login));
    assert.deepEqual((await stats()).calls, initial.calls);
    console.log('Verified '+owner+' single-row recovery shows the expected identity and requires login.');
  }
  async function enroll(owner) {
    const parent = '#client-accounts-kimi';
    const form = parent+' .client-account-add';
    const name = form+' input[name="name"]';
    const region = form+' select[name="region"]';
    const submit = form+' button[type="submit"]';
    await click(parent+' details:has(> .client-account-add) > summary',visible(name));
    await bt('fill',name,'D');
    await bt('fill',form+' input[name="model"]','incorrect-alias');
    await bt('select',region,'mainland-cn');
    await click(submit,exists(parent+' [aria-label="启用 D"]'));
    const find = async () => Object.values((await stats()).kimi[owner]).find(p=>p.name==='D');
    const p = await find();
    assert(p && !p.bound && !p.automatic && p.region==='mainland-cn');
    const card = parent+' article[data-id="'+p.id+'"]';
    const login = card+' button[data-client-action="login"]';
    const quota = card+' button[data-client-action="quota"]';
    const toggle = card+' [data-client-toggle]';
    await click(card+' > details > summary',visible(login));
    await click(login,visible(dialog));
    assert((await read('document.querySelector("dialog[open]").innerText')).includes('Fixture '+owner));
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until('official device code in initiating page',()=>read(visible(card+' a[href^="https://auth.kimi.com/activate"]')));
    assert(!JSON.stringify(await stats()).includes('FIXTURE'));
    assert.equal((await fetch(url+'/fixture/complete/'+owner,{method:'POST'})).status,200);
    await until('confirmed identity and launch command',()=>read(visible(card+' code')+' && '+exists(quota+':enabled')));
    const command = 'agent-monitor client kimi '+p.id;
    assert.equal(await read('document.querySelector(\''+card+' code\').innerText'),command);
    assert.equal((await find()).identity.account_id,'verified-'+owner);
    const editor = card+' .client-model-edit';
    await click(card+' details:has(> .client-model-edit) > summary',visible(editor+' input'));
    assert.equal(await read('document.querySelector('+JSON.stringify(editor+' input')+').value'),'incorrect-alias');
    await bt('fill',editor+' input','');
    await click(editor+' button','!document.querySelector('+JSON.stringify(card)+').textContent.includes("incorrect-alias")');
    assert.equal((await find()).model,'');
    assert.equal((await find()).identity.account_id,'verified-'+owner);
    assert.equal((await find()).quota,null);
    const recheck = card+' input[data-client-recheck]';
    await until('single quota choice available',()=>read(visible(recheck)));
    assert(await read(exists(recheck+':not(:checked)')));
    await click(recheck,exists(recheck+':checked'));
    await click(quota,visible(dialog));
    assert((await read('document.querySelector("dialog[open]").innerText')).includes('最多查询 1 次额度'));
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until('quota received',async()=>!!(await find()).quota);
    await until('next single quota does not inherit permission',()=>read(exists(recheck+':not(:checked)')+' && '+exists(quota+':enabled')));
    const automatic = card+' button[data-client-action="auto"]';
    await until('automatic settings available',()=>read(exists(automatic+':enabled')));
    await click(automatic,visible(dialog));
    await click(dialog,'!document.querySelector("dialog[open]")');
    await until('separate quota enrollment',async()=>(await find()).automatic);
    await read('window.confirm = msg => msg.includes("停用") || msg.includes("启用");true');
    await click(toggle,exists(toggle+'[aria-checked="false"]'));
    assert.equal((await find()).automatic,false);
    await bt('reload');
    await until('disabled after reload',()=>read(exists(toggle+'[aria-checked="false"]')));
    await read('window.confirm = msg => msg.includes("启用");true');
    await click(toggle,exists(toggle+'[aria-checked="true"]'));
    const restored = await find();
    assert(restored.bound && !restored.disabled && !restored.automatic && restored.quota.windows[0].remaining===23);
    assert.deepEqual((await stats()).calls[owner].kimi.filter(([,n])=>n==='D'),[['login','D'],['quota','D']]);
    await probe();
    console.log('Verified '+owner+' registration, login challenge, launch command, quota enrollment, disable and re-enable without sending.');
  }
  async function previousBatch(owner) {
    const parent = '#client-accounts-kimi';
    const toolbar = parent+' .account-list-toolbar button';
    const check = parent+' article:has([aria-label="启用 D"]) input[data-client-select]';
    const refresh = toolbar+':nth-of-type(2)';
    let first;
    for (let i=0; i<2; ++i) {
      await click(toolbar+':first-of-type','!'+exists(parent+' [data-client-select]:checked'));
      await click(check,exists(refresh+':enabled'));
      await click(refresh,visible(dialog));
      await click(dialog,'!document.querySelector("dialog[open]")');
      await until('saved quota batch '+i,()=>read(exists('#client-batch-kimi-quota')+' && '+exists(refresh+':enabled')));
      if (i===0) first = await read('document.querySelector("#client-batch-kimi-quota").textContent');
    }
    await bt('reload');
    await until('retained history link',()=>read(title(owner)+' && '+exists(parent+' [data-client-history="quota"]')));
    await click(parent+' [data-client-history="quota"]',visible(parent+' [id^="client-history-"]'));
    const previous = await read('document.querySelector("#client-accounts-kimi [id^=client-history-]").textContent');
    assert(previous.includes(first.match(/批次 ([0-9a-f]{32})/)[1]));
    assert(previous.includes('D') && previous.includes('已完成'));
    await probe();
    console.log('Verified '+owner+' older quota batch read after reload.');
  }
  async function rename(owner) {
    const before = await stats();
    const previous = Object.values(before.kimi[owner]).find(p=>p.name==='D');
    const card = '#client-accounts-kimi article[data-id="'+previous.id+'"]';
    const edit = card+' .client-name-edit';
    const alias = 'Renamed '+owner;
    if (!(await read(visible(card+' code')))) await click(card+' > details > summary', visible(card+' code'));
    await click(card+' details:has(> .client-name-edit) > summary',visible(edit+' input'));
    assert.equal(await read('document.querySelector('+JSON.stringify(edit+' input')+').value'),'D');
    await bt('fill',edit+' input',alias);
    const changed = exists(card+' [aria-label="启用 '+alias+'"]');
    await click(edit+' button',changed);
    await bt('reload');
    await until('renamed account after reload',()=>read(title(owner)+' && '+changed));
    assert.equal(await read('document.querySelector('+JSON.stringify(card+' .account-name')+').textContent'),alias);
    assert(await read('document.querySelector('+JSON.stringify(card)+').textContent.includes("verified-'+owner+'")'));
    const after = await stats();
    const current = Object.values(after.kimi[owner]).find(p=>p.id===previous.id);
    assert.equal(current.name,alias);
    assert.deepEqual(current.identity,previous.identity);
    assert.deepEqual(current.last,previous.last);
    assert.deepEqual(current.quota,previous.quota);
    assert.deepEqual(after.calls,before.calls);
    assert.equal(after.forwarded['POST /api/client-accounts/set-name'] || 0,owner==='hub'?1:0);
    await probe();
    console.log('Verified '+owner+' rename after reload, original identity, receipts and no provider action.');
  }
  try {
    await bt('open',url+'/accounts');
    await until('managed directory has Grok',()=>read("document.querySelector('#managed-index tbody')?.innerText.includes('Grok')"));
    await click('#managed-index button', "document.querySelector('#managed-index').classList.contains('show-tools')");
    await until('both account owners',()=>read(title('hub')+' && '+visible(selector)));
    await probe();
    await verifyRestored('hub');
    await verifyTerminal('hub');
    await verifyGrok('hub');
    for (const agent of ['grok','kimi','agy']) await verify(agent,'hub');
    const hubState = await stats();
    assert.equal(hubState.forwarded['POST /api/client-accounts/start'],6);
    await selectOwner('local');
    await verifyRestored('local');
    await verifyTerminal('local',true);
    await verifyGrok('local');
    await verify('kimi','local');
    const localState = await stats();
    assert.equal(localState.forwarded['POST /api/client-accounts/start'],6);
    assert.deepEqual(hubState.batches.hub,localState.batches.hub);
    await verifySharedQuota('local');
    // Start from the filtered overview, without a preselected owner or a prepared return URL.
    await bt('open',url+'/#quota-explorer');
    const entry = '#quota-accounts tr[data-provider="kimi"][data-profile="'+ids.local.kimi[0]+'"] a';
    await until('local Kimi overview link',()=>read(visible(entry)));
    await bt('fill','#quota-search','local-grok-subject');
    const observed = '#quota-accounts tr[data-provider="grok"][data-profile="native"]';
    await until('Grok is searchable by its non-displayed native subject',()=>read(visible(observed)));
    const facts = await read('Array.from(document.querySelectorAll('+JSON.stringify(observed)+'),e=>e.innerText)');
    assert.equal(facts.length,1);
    assert(facts[0].includes('local@grok.invalid') && facts[0].includes('终端观察')
      && !facts[0].includes('local-grok-subject') && !facts[0].includes('登录身份未核实'));
    await bt('fill','#quota-search','kimi');
    await until('only Kimi remains',()=>read(visible(entry)+' && !'+exists('#quota-accounts tr[data-provider="agy"]')));
    await click(entry,title('local'));
    await probe();
    await enroll('local');
    await previousBatch('local');
    await rename('local');
    await verifyInterruptedQuota('local','before');
    await verifyInterruptedQuota('local','cancel');
    await bt('back');
    await until('returned to original quota search',()=>read('document.querySelector("#quota-search")?.value==="kimi" && '+visible(entry)));
    console.log('Verified local Kimi from filtered overview through login, interruption, receipts, continuation and return.');
    await bt('open',url+'/accounts?agent=kimi');
    await until('Hub selected after return',()=>read(title('hub')+' && '+visible(selector)));
    await probe();
    await enroll('hub');
    await previousBatch('hub');
    await rename('hub');
    await verifyInterruptedQuota('hub','during');
    await verifyInterruptedQuota('hub','cancel');
    assert.deepEqual(missingFollowup,[]);
    await verifyTerminal('hub',true);
    await verifySharedQuota('hub');
    await verifyExisting('hub');
    await selectOwner('local');
    await verifyExisting('local');
    for (const width of [390,1366]) {
      await bt('set','viewport',String(width),'844');
      await until('account layout at '+width,()=>read('innerWidth === '+width));
      const result = await read('Array.from(document.querySelectorAll(".client-account-provider")).map(e=>[e.clientWidth,e.scrollWidth])');
      assert.equal(result.length,3);
      assert(result.every(([w,s])=>w && s<=w+1), JSON.stringify(result));
    }
    console.log('Verified separate local selection, Hub forwarding counts and narrow/desktop layouts.');
  } catch (error) {
    const data = await read('({page:location.pathname,heading:document.querySelector("#client-accounts-grok h2")?.innerText,notice:document.querySelector("#client-account-notice")?.textContent,connection:document.querySelector("#client-device-status")?.textContent,dialog:document.querySelector("dialog[open]")?.innerText?.slice(0,500)})').catch(()=>null);
    console.error('Synthetic account UI state',data);
    throw error;
  }
}
