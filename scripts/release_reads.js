// Both release checks run on the same dashboard. Ordinary GETs can discover
// profiles or settle interrupted operations, including when reading receipts.
function installReleaseReads(origin, pages, fail) {
  const views = new Set(['/api/overview', '/api/codex-accounts']);
  const support = new Set(['/api/runtime-context', '/api/timezone', '/api/health',
    '/api/sync-status', '/api/quota-settings', '/api/quota-recovery']);
  if (pages.has('/collection')) {
    views.add('/api/collection');
    support.add('/api/cost-diagnostics');
  }
  const clients = new Map();
  for (const base of ['/api/client-accounts', '/api/local-client-accounts']) {
    clients.set(base, base + '/observed');
    clients.set(base + '/receipts', base + '/observed');
  }
  const send = window.fetch.bind(window);
  let preflight = false, pending = 0;
  // Check passage through the guard on a static document before loading
  // a dashboard. The browser can wrap fetch with its own domain checks.
  window.releaseReadGuard = async () => {
    preflight = true;
    await window.fetch('/web/quota.js');
    return !preflight;
  };
  async function fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname, client = clients.get(path);
    if (preflight && location.pathname === '/web/quota.js' && path === location.pathname
        && request.method === 'GET' && location.origin === origin && url.origin === origin) {
      preflight = false;
      return new Response(null, {status: 204});
    }
    const allowed = client ? !url.search
      : views.has(path) || support.has(path) || pages.has(path) || path.startsWith('/web/');
    if (!allowed || location.origin !== origin || !pages.has(location.pathname) || url.origin !== origin
        || request.method !== 'GET' || url.searchParams.has('force')) {
      fail('page attempted a non-reader request');
      throw new Error('Blocked during dashboard verification');
    }
    if (client) {
      url.pathname = client;
    } else if (views.has(path)) {
      url.pathname += '/observed';
      if (path === '/api/overview') url.searchParams.set('sync', '0');
    } else if (path === '/api/quota-recovery') {
      url.pathname += '/incident';
      url.searchParams.delete('summary');
    }
    // Optional clients can silently tolerate an old server. A verifier
    // must wait for these reads and may never retry on the ordinary route.
    if (client) pending++;
    try {
      const response = await send(url, {method: 'GET', headers: request.headers,
        credentials: request.credentials, signal: request.signal, cache: 'no-store', redirect: 'error'});
      if (views.has(path) && !response.ok && (path === '/api/overview' || !url.searchParams.has('scope'))) {
        fail('observed endpoint unavailable');
      }
      if (client) {
        const data = response.ok && await response.clone().json();
        if (!data?.management_machine || !Array.isArray(data.providers) || !data.providers.length
            || data.observation_error) throw new Error('Invalid observed account response');
      }
      return response;
    } catch (error) {
      if (client && !request.signal.aborted) fail('observed endpoint unavailable');
      throw error;
    } finally {
      if (client) pending--;
    }
  }
  // The verifier opens the unfiltered overview. Match each observed client
  // to its rendered rows, including disabled accounts, or its empty state.
  function renderedClients(groups) {
    if (!Array.isArray(groups) || !groups.length) return false;
    const rows = [...document.querySelectorAll('#quota-accounts tr[data-provider]:not([data-account-label])')];
    const empty = [...document.querySelectorAll('#quota-unregistered > *')];
    for (const group of groups) {
      if (!group.accounts.length) {
        const index = empty.findIndex(el => el.textContent.startsWith(group.name + ' · ' + group.machine + ' '));
        if (index < 0) return false;
        empty.splice(index, 1);
      }
      for (const account of group.accounts) {
        const index = rows.findIndex(row => row.dataset.provider === group.id
          && row.cells[2]?.textContent === (group.machine || '未知')
          && row.querySelector('.quota-account-label')?.title === account.identityText
          && !!row.closest('#quota-past-accounts') === !!account.disabled);
        if (index < 0) return false;
        rows.splice(index, 1);
      }
    }
    return !rows.length && !empty.length;
  }
  function ready() {
    if (document.querySelector('[data-client-read-error]')) fail('observed endpoint unavailable');
    const overview = document.querySelector('#client-quota-accounts');
    if (overview && !renderedClients(overview.groups)) return false;
    const passive = document.querySelector('#client-account-records');
    const directory = document.querySelector('#client-account-groups');
    return !pending && (!passive || passive.querySelector('.client-passive-group'))
      && (!directory || directory.querySelector('.client-account-provider'));
  }
  return {fetch, ready, views};
}
