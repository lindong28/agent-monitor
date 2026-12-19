// This script runs only in the release verifier's disposable browser. Compare
// the rendered identities with the responses the page used, never print them.
function installReleaseQuota(origin, expectedFactory) {
  if (location.origin !== origin) {
    // A redirect to another local port must not fall back to ordinary reads.
    window.fetch = async () => { throw new Error('Blocked unexpected origin'); };
    window.releaseQuota = () => ({error: 'unexpected quota page'});
    return;
  }
  const select = selector => document.querySelector(selector);
  const visible = el => !!el && el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0
    && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const digest = async text => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',
    new TextEncoder().encode(text))), b => b.toString(16).padStart(2, '0')).join('');
  const fail = reason => { sessionStorage.setItem('release-error', reason); };
  addEventListener('error', e => { if (e instanceof ErrorEvent) fail('page script error'); });
  addEventListener('unhandledrejection', () => fail('page request failed'));
  const api = new Set(['/api/overview', '/api/collection', '/api/codex-accounts']);
  const support = new Set(['/api/runtime-context', '/api/timezone', '/api/health',
    '/api/sync-status', '/api/cost-diagnostics', '/api/quota-settings', '/api/quota-recovery']);
  const pages = new Set(['/', '/collection', '/accounts']);
  const data = new Map();
  const send = window.fetch.bind(window);
  // The overview and account requests run concurrently. Observe the
  // directory actually consumed by this page, even when the response
  // arrives well before the renderer applies it.
  let directory, applied;
  const watched = new WeakSet();
  function observeDirectory(ui) {
    if (ui && !watched.has(ui)) {
      const update = ui.updateCodexQuotaReadings;
      ui.updateCodexQuotaReadings = function (accounts, ...args) {
        const result = update.call(this, accounts, ...args);
        applied = accounts;
        return result;
      };
      watched.add(ui);
    }
    directory = {};
    return directory;
  }
  const ready = () => Array.isArray(applied) && directory?.accounts === applied;
  let preflight = false;
  window.fetch = async (input, options) => {
    const request = new Request(input, options);
    const url = new URL(request.url);
    const path = url.pathname;
    if (request.method !== 'GET' || url.origin !== origin || url.searchParams.has('force')
        || (!api.has(path) && !support.has(path) && !pages.has(path) && !path.startsWith('/web/'))) {
      fail('page attempted a non-reader request');
      throw new Error('Blocked during quota verification');
    }
    if (preflight && path === '/web/quota.js') {
      preflight = false;
      return new Response(null, {status: 204});
    }
    const inspect = api.has(path);
    if (inspect) {
      url.pathname += '/observed';
      if (path === '/api/overview') url.searchParams.set('sync', '0');
    } else if (path === '/api/quota-recovery') {
      url.pathname += '/incident';
      url.searchParams.delete('summary');
    }
    const merge = path === '/api/codex-accounts' && location.pathname === '/' && !url.searchParams.has('scope')
      ? observeDirectory(window.AgentMonitor) : null;
    const response = await send(url, {method: 'GET', headers: request.headers,
      credentials: request.credentials, signal: request.signal, cache: 'no-store', redirect: 'error'});
    if (inspect && !url.searchParams.has('scope')) {
      if (!response.ok) fail('observed endpoint unavailable');
      else if (merge) {
        const read = response.json.bind(response);
        response.json = async () => {
          const value = await read();
          merge.accounts = value.accounts;
          return value;
        };
      } else data.set(path, await response.clone().json());
    }
    return response;
  };

  // Domain restrictions can wrap our fetch. Check passage through this
  // guard rather than relying on the identity of the outer function.
  window.releaseReadGuard = async () => {
    preflight = true;
    await window.fetch('/web/quota.js');
    return !preflight;
  };

  const key = (provider, a) => JSON.stringify([provider, a.account_id, a.account_label, 'known', null]);
  const known = (limits, name) => (limits?.[name]?.accounts || []).filter(a => a.account_state === 'known');
  const title = a => a.account_label || '账号 ' + a.account_id.slice(0, 8);
  const rows = () => [...document.querySelectorAll('#quota-accounts tr[data-account-label]')];
  const failure = error => ({error});
  function target(link, path, count) {
    if (!visible(link) || link.origin !== origin || link.pathname !== path || link.target
        || new URL(link.href).searchParams.has('force')) return failure('missing, hidden or misdirected link');
    document.querySelectorAll('[data-release-link]').forEach(el => el.removeAttribute('data-release-link'));
    link.setAttribute('data-release-link', '');
    return {count};
  }
  const providerName = provider => provider === 'codex' ? 'Codex' : 'Claude';
  const matches = (provider, a) => row => row.dataset.provider === provider
    && a.account_id === row.dataset.accountId && JSON.stringify(a.account_label ?? null) === row.dataset.accountLabel;
  function memberVisible(row, provider, account) {
    const label = row?.querySelector('.quota-account-label');
    const pill = row?.querySelector('.quota-provider-cell .pill');
    return visible(row) && visible(label) && label.innerText === title(account)
      && visible(pill) && pill.innerText === providerName(provider)
      && row.querySelector('.quota-observation-details')?.dataset.observationKey === key(provider, account);
  }
  const current = row => row && !row.closest('#quota-past-accounts') && row.dataset.disabled !== 'true'
    && row.dataset.presence !== 'remembered';
  const sourceName = a => a.quota_source === 'account_action' ? '账号操作中的配额查询'
    : ({codex_session: '会话日志', active_query: '主动查询', claude_statusline: '状态栏'})[a.quota_observation?.source]
      || '旧记录未注明';
  function bindSource(row, provider, account, expected, count) {
    const link = row?.querySelector('.quota-source-link');
    if (!current(row) || (provider === 'codex' && !ready()) || !memberVisible(row, provider, account)
        || row.querySelectorAll('.quota-source-link').length !== 1
        || new URLSearchParams(link.hash.slice(1)).get('quota-source') !== expected)
      return failure('overview member and detail link disagree');
    const details = link.closest('details');
    if (details && !details.open) {
      if (!visible(details.querySelector('summary'))) return failure('hidden member disclosure');
      details.querySelector('summary').click();
    }
    return target(link, '/collection', count);
  }
  function history(provider, members) {
    const group = select('#quota-past-accounts');
    const toggle = select('#quota-accounts button[aria-controls="quota-past-accounts"]');
    const bad = failure('saved account history does not match');
    if (!group || !visible(toggle) || toggle.disabled) return bad;
    if (group.hidden) toggle.click();
    if (!visible(group) || toggle.getAttribute('aria-expanded') !== 'true') return bad;
    const a = members[0];
    const found = rows().filter(matches(provider, a));
    const row = found[0];
    if (found.length !== 1 || members.filter(other => key(provider, other) === key(provider, a)).length !== 1
        || !group.contains(row) || row.dataset.presence !== 'remembered' || !memberVisible(row, provider, a)
        || row.querySelector('.quota-source-link')) return bad;
    const details = row.querySelector('.quota-observation-details');
    const summary = details.querySelector('summary');
    if (!visible(summary)) return bad;
    if (!details.open) summary.click();
    const notes = [...details.querySelectorAll(':scope > .quota-history-note')];
    if (!details.open || !visible(notes[0])
        || !notes.some(n => visible(n) && n.innerText.startsWith('当前未在已纳入的机器上使用'))) return bad;
    // A saved account can retain a machine attribution or show a later
    // account action. Neither turns it into a current machine detail.
    const display = window.AgentMonitor.quotaDisplayReading({key: provider}, a, members);
    const exact = notes[0].innerText;
    const action = display.quota_source === 'account_action';
    const missing = notes.some(n => visible(n) && n.innerText === '历史保存未保留来源机器');
    if (missing !== (!action && !a.reading_from)) return bad;
    if (action) {
      const profiles = applied?.filter(p => p.account_id === a.account_id
        && p.email?.toLowerCase() === a.account_label?.toLowerCase());
      if (provider !== 'codex' || profiles?.length !== 1 || !window.AgentMonitor.latestCodexQuotaReading(profiles[0])
          || !exact.endsWith('；读数来源：账号操作中的配额查询')) return bad;
    } else {
      const origin = a.reading_from ? '；来源机器：' + a.reading_from : '';
      if (display.unverified_session) {
        const status = a.quota_observation?.source === 'codex_session'
          ? '会话日志的账号归属未核实' : '旧记录未注明可核实的账号来源';
        if (!exact.startsWith(status) || (origin ? !exact.endsWith(origin) : exact.includes('；来源机器：'))) return bad;
      } else if (!exact.endsWith('；读数来源：' + sourceName(a) + origin)) return bad;
    }
    return {count: 0, history: true};
  }
  async function source(provider) {
    const limits = data.get('/api/overview')?.rate_limits;
    if (!limits || !rows().length || (provider === 'codex' && !ready())) return;
    const members = limits[provider]?.accounts;
    if (members?.length && members.every(a => a.account_state === 'known' && a.account_id?.trim()
        && Object.hasOwn(a, 'reading_from')
        && a.presence === 'remembered' && Array.isArray(a.machines) && !a.machines.length))
      return history(provider, members);
    const candidates = rows().filter(row => row.dataset.provider === provider && visible(row)
      && current(row) && row.querySelector('.quota-source-link'));
    const row = candidates.find(r => r.querySelector('.quota-source-link').innerText.includes('查看诊断')) || candidates[0];
    if (!row) return failure('no visible member with machine detail');
    const accounts = known(limits, provider).filter(a => (a.presence ?? 'in_use') === 'in_use'
      && matches(provider, a)(row));
    if (accounts.length !== 1) return failure('overview member and detail link disagree');
    const account = accounts[0];
    const expected = key(provider, account);
    sessionStorage.setItem('release-source', await digest(expected));
    // Late account or machine data can rebuild the tbody between the read
    // and the native click. Follow only the exact member already selected.
    const bind = () => {
      const found = rows().filter(matches(provider, account));
      return bindSource(found.length === 1 ? found[0] : null, provider, account, expected, candidates.length);
    };
    const watch = new MutationObserver(() => {
      if (select('[data-release-link]')) return;
      const result = bind();
      if (result.error) fail(result.error);
    });
    watch.observe(document.body, {childList: true, subtree: true});
    document.addEventListener('click', event => {
      if (!event.target.closest?.('[data-release-link]')) return;
      watch.disconnect();
      const result = bind();
      if (result.error || event.target.closest('[data-release-link]') !== select('[data-release-link]')) {
        event.preventDefault();
        fail('overview member and detail link disagree');
      }
    }, {capture: true});
    return bind();
  }
  async function detail(provider) {
    const panel = select('#quota-source-details');
    const limits = data.get('/api/collection')?.rate_limits;
    if (!limits || !panel?.textContent) return;
    const request = new URLSearchParams(location.hash.slice(1)).get('quota-source');
    const match = known(limits, provider).filter(a => key(provider, a) === request);
    if (match.length !== 1 || panel.dataset.request !== request || await digest(request) !== sessionStorage.getItem('release-source'))
      return failure('wrong machine detail');
    const a = match[0];
    const header = panel.querySelector('h3');
    const label = providerName(provider);
    const facts = [...panel.children].filter(el => el.tagName === 'P' && visible(el));
    const expected = sourceName(a);
    if (!visible(header) || header.innerText !== [label, title(a), '机器采集详情'].join(' · ')
        || !facts.some(el => el.innerText.includes(' · ' + expected) &&
          (!a.reading_from || el.innerText.endsWith(' · ' + a.reading_from))))
      return failure('hidden or inconsistent source facts');
    return target(select('#collection-return'), '/', 1);
  }
  function accounts() {
    const response = data.get('/api/codex-accounts');
    const list = select('#codex-account-list');
    if (!response || !list) return;
    const accounts = response.accounts;
    const cards = [...list.querySelectorAll(':scope > article.codex-account-card')];
    if (!accounts?.length || response.unavailable_accounts?.length) return failure('incomplete account directory');
    if (!cards.length) return;
    const byId = new Map(accounts.map(a => [a.id, a]));
    const total = accounts.filter(a => !a.disabled).length + ' / ' + accounts.length + ' 启用';
    const count = select('#codex-account-count');
    if (!visible(count) || count.innerText.trim() !== total || byId.size !== accounts.length
        || cards.length !== accounts.length) return failure('account count does not match');
    for (const card of cards) {
      const a = byId.get(card.dataset.id);
      const name = card.querySelector('.account-name');
      const input = card.querySelector('.codex-select-account input[type=checkbox]');
      // The heading appends status flags after the account's own text node.
      if (!a || !visible(name) || name.firstChild?.nodeValue !== a.email || !visible(input)
          || input.getAttribute('aria-label') !== '选择 ' + a.email + '（' + (a.account_id || '工作区未知') + '）')
        return failure('account card identity or visibility mismatch');
      byId.delete(a.id);
    }
    return {count: cards.length};
  }

  async function inspect(step, provider) {
    const path = {source: '/', back: '/', detail: '/collection', diagnostics: '/collection', accounts: '/accounts'}[step];
    if (!pages.has(location.pathname) || location.origin !== origin) return failure('unexpected quota page');
    if (document.hidden) return failure('hidden page');
    if (location.pathname !== path) return;
    if (typeof window.AgentMonitorModules?.quota !== 'function') return;
    if (await digest(Function.prototype.toString.call(window.AgentMonitorModules.quota)) !== expectedFactory)
      return failure('loaded quota renderer differs from release');
    if (step === 'source') return source(provider);
    if (step === 'detail') return detail(provider);
    if (step === 'back' && rows().some(visible)) {
      const link = select('a[data-collection-link][href*="#quota-diagnostics"]');
      return target(link, '/collection', rows().length);
    }
    if (step === 'diagnostics' && location.hash === '#quota-diagnostics' && data.has('/api/collection')) {
      const records = [...document.querySelectorAll('#quota-diagnostic-table tr')].filter(
        tr => visible(tr) && tr.querySelector('td') && tr.innerText.trim());
      const table = select('#quota-diagnostic-table');
      const limits = data.get('/api/collection').rate_limits;
      const clear = limits && ['claude','codex'].every(p => limits[p] && !limits[p].refresh_errors?.length)
        && table?.innerText.trim() === '没有已记录的配额更新异常。';
      if ((records.length || clear) && visible(table) && visible(select('#quota-diagnostics')))
        return target(select('a[data-nav][href="/accounts"]'), '/accounts', records.length);
    }
    if (step === 'accounts') return accounts();
  }
  window.releaseQuota = async (step, provider, timeout) => {
    const end = Date.now() + timeout;
    do {
      const result = await inspect(step, provider);
      const error = sessionStorage.getItem('release-error');
      if (error) return failure(error);
      if (result) return result;
      await new Promise(resolve => setTimeout(resolve, 120));
    } while (Date.now() < end);
    return failure('required content did not appear');
  };
}
