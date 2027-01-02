// Shared presentation and actions for native clients. Provider permissions and
// operation outcomes are supplied by the account owner, never inferred by name.
const LABELS = {grok: "Grok", kimi: "Kimi Code", agy: "Antigravity CLI（agy）"};
const ACTIONS = {observe: "读取当前账号", login: "登录", send: "发测试消息", quota: "刷新额度", auto: "启用自动查询"};
const STATUSES = {pending: "等待执行", running: "执行中", completed: "已完成", not_sent: "未发送", unknown: "结果未知，勿重发", failed: "失败", cancelled: "已取消"};
const ACTIVE = new Set(["pending", "running"]);
const DRAFT_KEY = "agent-monitor:client-account-draft:v1";
const label = provider => provider.label || LABELS[provider.id] || provider.id;
const number = value => Number.isFinite(value) ? value.toLocaleString("zh-CN", {maximumFractionDigits: 3}) : "未知";
const time = value => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString("zh-CN") : "时间未知";

function node(document, tag, text, className) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}
function identityText(account) {
  const identity = account.identity;
  const seen = account.observed_identity;
  if (seen) return [...new Set([account.name, seen.email, seen.account_id, seen.workspace].filter(Boolean))].join(" · ");
  const email = account.quota?.observed_email;
  if (email && account.native_query_at && !account.quota_historical && !account.quota_notice
      && account.login_target?.email?.toLowerCase() === email.toLowerCase()) {
    return [...new Set([account.name, email, "查额时已核实"].filter(Boolean))].join(" · ");
  }
  return identity?.account_id ? [...new Set([account.name, identity.email, identity.account_id].filter(Boolean))].join(" · ")
    : [account.name || account.id, account.expected_identity, "登录身份未核实"].filter(Boolean).join(" · ");
}
export function accountBinding(machine, agent, account) {
  const identity = account.identity;
  return JSON.stringify([machine, agent, account.id, account.name, identity?.account_id || null,
    identity?.email || null, identity?.organization || null, identity?.workspace || null, identity?.service || null,
    account.region || identity?.region || null, account.model || null, account.quota?.observed_email || null,
    account.observed_identity?.account_id || null, account.observed_identity?.workspace || null,
    account.observed_identity?.email || null, account.login_target || null]);
}
function heldKimiQuery(provider, account) {
  return !provider.pause && provider.id === "kimi" && account.managed && account.identity?.account_id
    && account.hold?.action === "quota" && account.hold.operation_id
    && account.hold.operation_id === account.last?.quota?.id;
}

export function actionBlocked(provider, account, action, queuedOperation = null, resuming = false) {
  if (!provider.installed) return "此机器尚未安装客户端，请安装后更新账号状态。";
  if (account.disabled) return "账号已停用，请先启用。";
  if (provider.busy || Object.entries(account.last || {}).some(([kind, op]) => ACTIVE.has(op?.status)
      && !(kind === action && op.status === "pending" && op.id === queuedOperation))) return "此客户端有操作进行中，请等待回执。";
  if (heldKimiQuery(provider, account)) {
    return "请先核对原账号和暂停事件。确认可继续后，点「解除此账号暂停」，再刷新额度。需要时可勾选再核实一次身份。";
  }
  if (provider.pause || account.hold) return (account.hold || provider.pause).reason || "操作已暂停，请先查看原因。";
  if (account.unavailable?.[action]) return account.unavailable[action];
  const sharedOperation = account.id === "native" && (action === "quota" || action === "auto"
    || (action === "send" && account.native_query_at && !account.quota_historical
        && (account.last?.quota?.status === "completed"
          || (account.last?.login?.status === "completed" && account.last.login.identity)))) &&
    ((provider.id === "agy" && account.quota?.observed_email)
      || (provider.id === "grok" && account.observed_identity?.email && account.observed_identity.account_id
          && account.observed_identity.workspace));
  if (action === "observe") return provider.id === "grok" && account.id === "native" && account.can_observe
    ? "" : "请先在原机核实 Grok 账号。";
  if (action !== "login" && !account.identity?.account_id && !sharedOperation) return "登录身份未核实，请先完成官方登录。";
  if (action === "send" && account.last?.send?.status === "unknown") return "上次发送结果未知，可能已消耗额度；请核实原回执，不要重发。";
  if (!resuming && action === "send" && provider.batches?.send?.remaining?.includes(account.id)) {
    return "此账号在原批次中尚未发送。请先从原批次继续，或结束余下操作。";
  }
  return "";
}
export function continuationTargets(provider, batch) {
  if (!batch || !["send", "quota"].includes(batch.action)) return [];
  const eligible = Array.isArray(batch.eligible) ? new Set(batch.eligible) : null;
  return (batch.remaining || []).filter(id => {
    const operation = batch.items?.find(item => item.profile_id === id)?.operation;
    const account = provider.accounts.find(item => item.id === id);
    const unsent = eligible ? eligible.has(id) && !["completed", "unknown", "running"].includes(operation?.status)
      : !operation || operation.status === "not_sent";
    return account && unsent && !actionBlocked(provider, account, batch.action, eligible && operation?.status === "pending" ? operation.id : null, true);
  });
}
export function quotaWindowText(window, now = Date.now()) {
  const units = {percent: "%", count: "次", credits: "积分", tokens: " tokens", usd: " USD", unknown: "（单位未说明）"};
  const value = Number.isFinite(window.remaining) ? `${number(window.remaining)}${units[window.unit] || ` ${window.unit || ""}`}` : "未知";
  const limit = Number.isFinite(window.limit) ? ` / ${number(window.limit)}${units[window.unit] || ""}` : "";
  const reset = window.reset_at && Number.isFinite(Date.parse(window.reset_at));
  return {value: window.disabled ? "此额度已停用" : `剩余 ${value}${limit}`, reset: reset
    ? `${Date.parse(window.reset_at) <= now ? "上次预计重置时间已过" : "预计重置"}：${time(window.reset_at)}` : "重置时间未知",
    expired: Boolean(reset && Date.parse(window.reset_at) <= now)};
}
function interruptedReading(account) {
  return (account.quota_historical ?? (!account.automatic && !!account.automatic_notice))
    || (account.managed === true && account.bound === false);
}

export function appendQuota(document, parent, account) {
  const quota = account.quota;
  const clocks = [["终端上报", account.terminal_observed_at], ["原生查询", account.native_query_at],
    ["快照发布", account.snapshot_published_at]].filter(([, at]) => at);
  if (clocks.length) parent.append(node(document, "p", clocks.map(([what, at]) => what + " " + time(at)).join(" · "), "quota-scope"));
  if (account.observed_identity && !quota) {
    const source = account.observed_identity.source === "Grok 登录记录" ? "读取登录记录于 " : "终端观察于 ";
    parent.append(node(document, "p", source + time(account.observed_identity.observed_at)
      + (account.observed_identity.email && !account.unavailable?.quota
        ? "。当前登录可能已变化。可在原机刷新额度，或在 Grok 用 /usage 核对。"
        : "。当前登录可能已变化，可在 Grok 用 /usage 核对。"), "quota-scope"));
    if (account.quota_notice) parent.append(node(document, "p", account.quota_notice, "quota-scope"));
    return;
  }
  if (!quota && account.identity_observed_at) {
    parent.append(node(document, "p", "原机核实身份于 " + time(account.identity_observed_at) + "，尚无额度读数。", "quota-scope"));
    return;
  }
  if (!quota?.windows?.length) { parent.append(node(document, "p", account.quota_notice || "尚无已核实的额度读数。", "quota-scope")); return; }
  if (interruptedReading(account)) {
    parent.append(node(document, "p", account.managed && account.bound === false ? "历史值。请重新登录后刷新额度。" : "历史值。刷新额度后查看新读数。", "quota-scope"));
  }
  if (account.quota_notice) parent.append(node(document, "p", account.quota_notice, "quota-scope"));
  if (quota.observed_email) {
    const who = quota.source === "agy 原生查询" ? `查询时的共享登录为 ${quota.observed_email}。试发前会重新核实账号。`
      : `终端上次上报的账号为 ${quota.observed_email}。读数仅供参考，不核实当前登录身份。`;
    parent.append(node(document, "p", who, "quota-scope"));
  }
  const list = node(document, "dl", undefined, "client-quota-windows");
  for (const window of quota.windows) {
    const reading = quotaWindowText(window);
    list.append(node(document, "dt", [window.label, window.model].filter(Boolean).join(" · ")));
    const value = node(document, "dd");
    value.append(node(document, "span", reading.value));
    // Only values with a declared denominator can share a balance bar. No
    // invented percentages for currencies, tokens, or an unknown limit.
    const denominator = window.unit === "percent" ? 100 : window.limit;
    if (Number.isFinite(window.remaining) && Number.isFinite(denominator) && denominator > 0) {
      const meter = node(document, "span", undefined, "quota-meter");
      const fill = node(document, "span", undefined, "quota-meter-fill");
      fill.style.setProperty("--quota-fill", String(Math.max(0, Math.min(1, window.remaining / denominator))));
      meter.setAttribute("aria-hidden", "true"); meter.append(fill); value.append(meter);
    }
    const reset = node(document, "span", reading.reset, reading.expired ? "quota-scope is-stale" : "quota-scope");
    reset.dataset.clientReset = "true";
    value.append(reset);
    list.append(value);
  }
  parent.append(list, node(document, "p", `观测于 ${time(quota.observed_at)} · 来源：${quota.source || "未知"}`, "quota-scope"));
}
export function accountUrl(agent, profile, returnTo = "/#quota-explorer", owner = "hub") {
  return "/accounts?" + new URLSearchParams({agent, profile, return: returnTo, ...(owner === "local" ? {account_owner: "local"} : {})});
}

export function hasLocalAccountOwner(runtime, location) {
  try {
    const url = new URL(location?.href || location?.origin || String(location));
    return url.protocol === "http:" && url.hostname === "127.0.0.1" && runtime?.local_network === true
      && runtime.statistics_source === "hub" && typeof runtime.local_account_machine === "string" && Boolean(runtime.local_account_machine.trim());
  } catch (_) { return false; }
}

export function mergeReceiptSources(hub, local) {
  const providers = [], observed = [], seen = new Set();
  // A local owner reading has precedence over a forwarded or observed copy of
  // the same machine/provider. Identity is not inferred from account names.
  for (const [snapshot, owner] of [[local, "local"], [hub, "hub"]]) {
    for (const provider of snapshot?.providers || []) {
      const machine = snapshot.management_machine, key = JSON.stringify([machine, provider.id]);
      if (seen.has(key)) continue;
      seen.add(key); providers.push({...provider, machine, account_owner: owner});
    }
  }
  for (const snapshot of [local, hub]) for (const provider of snapshot?.observed || []) {
    const key = JSON.stringify([provider.machine, provider.agent_id]);
    if (!seen.has(key)) {seen.add(key); observed.push(provider);}
  }
  return {providers, observed};
}

// Passive consumers use receipts, not account discovery and not quota queries.
export async function readReceipts(fetcher, signal, apiBase = "/api/client-accounts") {
  const response = await fetcher(apiBase + "/receipts", {headers: {"X-Agent-Monitor": "action"}, signal});
  if (!response.ok) throw new Error(response.status === 404 ? "此服务尚未提供新增客户端账号记录；现有账号功能仍可使用。" : "未能读取客户端操作记录，请重试。");
  return response.json();
}
export function renderPassive(container, snapshot, {document = globalThis.document, diagnostics = false, returnTo = "/#quota-explorer"} = {}) {
  if (!container) return;
  const opened = new Set(Array.from(container.querySelectorAll("details[open]")).map(item => item.id));
  container.replaceChildren();
  const groups = [...(snapshot.providers || []).map(provider => ({...provider, machine: provider.machine || snapshot.management_machine, managed: true})),
    ...(snapshot.observed || []).map(provider => ({...provider, id: provider.agent_id, managed: false}))];
  for (const provider of groups) {
    const section = node(document, "section", undefined, "client-passive-group");
    section.append(node(document, "h3", `${label(provider)} · ${provider.machine || "机器未知"}`));
    if (!provider.managed) section.append(node(document, "p", "这是其他机器保存的观测；请在该机器管理账号。", "quota-scope"));
    if (!provider.accounts?.length) section.append(node(document, "p", provider.installed === false
      ? "此机器尚未安装客户端；安装后从账号管理登记账号。" : "尚无账号记录，可从账号管理登记或更新。", "quota-scope"));
    if (provider.pause) section.append(node(document, "p", `查询与操作已暂停：${provider.pause.reason}`, "quota-scope"));
    for (const account of provider.accounts || []) {
      const row = node(document, "article", undefined, "client-passive-account");
      row.id = `client-record-${encodeURIComponent(provider.machine || "")}-${encodeURIComponent(provider.id)}-${encodeURIComponent(account.id)}`;
      row.append(node(document, "h4", identityText(account)));
      if (account.disabled) row.append(node(document, "span", "已停用", "status-pill bad"));
      const heldQuery = heldKimiQuery(provider, account);
      if (heldQuery) {
        const where = provider.managed ? "" : "返回原机，";
        row.append(node(document, "p", `查询已暂停。请${where}在账号管理中核对原账号和暂停事件。`, "quota-scope"));
      } else if (account.hold) row.append(node(document, "p", `账号暂停：${account.hold.reason}`, "quota-scope"));
      appendQuota(document, row, account);
      if (diagnostics) {
        row.append(node(document, "p", `自动查询：${account.automatic ? "已启用" : "未启用"}`, "quota-scope"));
        for (const [action, operation] of Object.entries(account.last || {})) appendOperation(document, row, action, operation, row.id, account.restriction_receipts, heldQuery);
      }
      if (provider.managed) {
        const link = node(document, "a", diagnostics ? "管理账号、自动查询与恢复" : "管理账号与刷新额度");
        link.href = accountUrl(provider.id, account.id, returnTo, provider.account_owner); row.append(link);
      }
      section.append(row);
    }
    if (provider.managed && !provider.accounts?.length) {
      const link = node(document, "a", "登记或查看账号");
      link.href = "/accounts?" + new URLSearchParams({agent: provider.id, return: returnTo, ...(provider.account_owner === "local" ? {account_owner: "local"} : {})}); section.append(link);
    }
    container.append(section);
  }
  if (!groups.length) container.append(node(document, "p", "尚无新增客户端账号记录。", "quota-scope"));
  for (const details of container.querySelectorAll("details")) details.open = opened.has(details.id);
}
const passiveSources = new WeakMap();
export async function loadPassive(container, options = {}) {
  if (!container) return;
  const {fetcher = globalThis.fetch, current = () => true, signal, runtime: suppliedRuntime, location = globalThis.window?.location, ...renderOptions} = options;
  try {
    const runtime = suppliedRuntime || await globalThis.window?.AgentMonitor?.runtimeContext?.();
    const local = hasLocalAccountOwner(runtime, location);
    const sources = [{key: "hub", name: "原管理机器", base: "/api/client-accounts"},
      ...(local ? [{key: "local", name: runtime.local_account_machine, base: "/api/local-client-accounts"}] : [])];
    const results = await Promise.allSettled(sources.map(source => readReceipts(fetcher, signal, source.base)));
    if (!current()) return null;
    const saved = {...(passiveSources.get(container) || {})}, errors = [], fresh = new Set();
    if (!local) delete saved.local;
    results.forEach((result, index) => {
      const source = sources[index];
      if (result.status === "fulfilled" && source.key === "local" && result.value.management_machine !== runtime.local_account_machine) {
        errors.push(`${source.name}：返回的管理机器不匹配，未采用该记录。${saved.local ? " 仍显示该机器上次记录。" : ""}`);
      } else if (result.status === "fulfilled") {
        saved[source.key] = result.value;
        fresh.add(source.key);
      }
      else if (result.reason?.name !== "AbortError") errors.push(`${source.name}：${result.reason?.message || "记录读取失败"}${saved[source.key] ? " 仍显示该机器上次记录。" : ""}`);
    });
    passiveSources.set(container, saved);
    const snapshot = mergeReceiptSources(saved.hub, saved.local);
    // With no successful read, preserve an existing rendered record as evidence.
    if (saved.hub || saved.local) {
      if (renderOptions.onGroups) {
        const groups = [...(snapshot.providers || []).map(p => ({...p, machine:p.machine || snapshot.management_machine, managed:true})),
          ...(snapshot.observed || []).map(p => ({...p, id:p.agent_id, managed:false}))];
        renderOptions.onGroups(groups.map(p => ({
          ...p, name:label(p), reading:quotaWindowText,
          register:p.managed ? "/accounts?" + new URLSearchParams({agent:p.id,return:renderOptions.returnTo,
            ...(p.account_owner === "local" ? {account_owner:"local"} : {})}) : null,
          accounts:(p.accounts || []).map(a => ({...a, identityText:identityText(a), interruptedReading:!fresh.has(p.account_owner) || interruptedReading(a),
            href:p.managed ? accountUrl(p.id,a.id,renderOptions.returnTo,p.account_owner) : null})),
        })));
      } else renderPassive(container, snapshot, renderOptions);
    }
    const doc = renderOptions.document || globalThis.document;
    container.querySelector("[data-client-read-error]")?.remove();
    if (errors.length) {const notice = node(doc, "p", errors.join("；"), "quota-scope"); notice.dataset.clientReadError = "true"; container.prepend(notice);}
    return snapshot;
  } catch (error) {
    if (current() && error.name !== "AbortError") {
      let notice = container.querySelector("[data-client-read-error]");
      if (!notice) { notice = node(renderOptions.document || globalThis.document, "p", undefined, "quota-scope"); notice.dataset.clientReadError = "true"; container.prepend(notice); }
      notice.textContent = `${error.message}${container.querySelector("article") ? " 仍显示上次记录。" : ""}`;
    }
    return null;
  }
}

function operationStatus(action, status) {
  if (action !== "send" && status === "unknown") return "结果未知";
  if (action !== "send" && status === "not_sent") return "未执行";
  return STATUSES[status];
}

function appendOperation(document, parent, action, operation, scope, receipts, heldQuery = false) {
  if (!operation) return;
  const detail = node(document, "section", undefined, "account-detail-section");
  detail.append(node(document, "h4", `${ACTIONS[action] || action} · ${operationStatus(action, operation.status) || "状态未知"}`));
  if (operation.reason) detail.append(node(document, "p", heldQuery && action === "quota"
    ? `当时提示「${operation.reason}」` : operation.reason));
  if (action === "quota" && operation.identity_recheck) {
    detail.append(node(document, "p", operation.status === "completed"
      ? "已再次核实为原账号，本次查询了 1 次额度。" : "本次已进入再次核实身份的步骤。", "quota-scope"));
  }
  if (operation.status === "unknown") {
    const warning = action === "send" ? "可能已发送并消耗额度。保留原回执，核实前不要重发。"
      : action === "quota" ? "请核对原回执和额度更新时间，需要时单独刷新额度。"
      : "请先核实原操作和登录身份。";
    detail.append(node(document, "p", warning, "quota-scope"));
  }
  if (operation.followup) detail.append(node(document, "p", operation.followup, "quota-scope"));
  else if (action === "send" && operation.agent_id === "kimi" && operation.status === "completed") {
    detail.append(node(document, "p", "没有完整的额度补查记录。请核对额度更新时间，需要时单独刷新额度。", "quota-scope"));
  }
  detail.append(node(document, "p", time(operation.updated_at), "quota-scope"));
  for (const event of operation.restriction_events || []) {
    const result = receipts?.[event.id];
    const target = event.scope === "shared" ? "客户端暂停" : "账号暂停";
    const origin = event.action === "quota" && action === "send" ? "发送后查询额度" : ACTIONS[event.action];
    const state = result?.state === "released" ? `已于 ${time(result.released_at)} 解除`
      : result?.state === "active" ? "仍生效" : "解除情况未核实";
    detail.append(node(document, "p", `${origin} · ${time(event.created_at)} 的${target}${state}。`, "quota-scope"));
  }
  const evidence = node(document, "details", undefined, "note-disclosure");
  evidence.id = `${scope}-operation-${action}-${encodeURIComponent(operation.id || "unknown")}`;
  const evidenceToggle = node(document, "summary", "查看操作回执"); evidenceToggle.dataset.readerState = `${evidence.id}:toggle`; evidence.append(evidenceToggle);
  const facts = [operation.id && `操作：${operation.id}`, operation.request_id && `请求：${operation.request_id}`,
    operation.session_id && `会话：${operation.session_id}`, Number.isFinite(operation.attempts) && `尝试次数：${operation.attempts}`].filter(Boolean);
  const body = node(document, "div", undefined, "disclosure-body");
  for (const fact of facts) body.append(node(document, "p", fact));
  for (const event of operation.restriction_events || []) {
    body.append(node(document, "p", `暂停事件：${event.id} · 原操作：${event.operation_id}`));
  }
  if (operation.usage && typeof operation.usage === "object") {
    for (const key of ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens", "cost_usd"]) {
      if (Number.isFinite(operation.usage[key])) body.append(node(document, "p", `${key}：${number(operation.usage[key])}`));
    }
  }
  evidence.append(body); detail.append(evidence); parent.append(detail);
}

export function createAccountController({root, document, window, fetcher, current = () => true, onCleanup = () => {}, requireDevice, previewEgress, signal: outerSignal,
  apiBase = "/api/client-accounts", ownerKey = "hub"} = {}) {
  const controller = new AbortController();
  const notice = root.querySelector("#client-account-notice");
  const groups = root.querySelector("#client-account-groups");
  const reload = root.querySelector("#client-accounts-reload");
  const views = new Map(), drafts = new Map(), challenges = new Map();
  let snapshot = null, reading = null, timer = null, actionBusy = false, readVersion = 0;
  let draftWarning = "", actionFailure = "";
  const draftKey = `${DRAFT_KEY}:${ownerKey}`;
  const alive = () => current() && !controller.signal.aborted;
  const notify = message => { if (alive()) notice.textContent = message; };
  const setTimer = window.setTimeout?.bind(window) || setTimeout;
  const clearTimer = window.clearTimeout?.bind(window) || clearTimeout;
  try {
    const stored = JSON.parse(window.sessionStorage?.getItem(draftKey) || "null");
    if (stored && typeof stored === "object") for (const [agent, draft] of Object.entries(stored)) {
      if (typeof draft?.search === "string" && ["all", "enabled", "disabled", "picked", "login", "restricted", "busy"].includes(draft.filter)
          && Array.isArray(draft.selected)) drafts.set(agent, draft);
    }
  } catch (_) { draftWarning = "无法恢复浏览器中的选择，请重新核对账号。"; }
  function saveDraft() {
    const value = Object.fromEntries([...views].map(([agent, view]) => [agent, {search: view.search.value, filter: view.filter.value,
      selected: [...view.selected].map(([id, binding]) => ({id, binding})), open: [...view.cards].filter(([, card]) => card.querySelector("details")?.open).map(([id]) => id)}]));
    try { if (!window.sessionStorage) throw Error(); window.sessionStorage.setItem(draftKey, JSON.stringify(value)); }
    catch (_) {
      try { window.sessionStorage?.removeItem(draftKey); } catch (_) { /* Selection must be rechecked on the next visit. */ }
      draftWarning = "浏览器无法保存筛选和选择；刷新或返回后请重新核对账号。";
      notify(draftWarning);
    }
  }
  async function request(action = "", payload, {passive = false} = {}) {
    const response = await fetcher(apiBase + (passive ? "/receipts" : action ? "/" + action : ""), {
      method: action ? "POST" : "GET", headers: {"X-Agent-Monitor": "action", ...(action ? {"Content-Type": "application/json"} : {})},
      body: action ? JSON.stringify(payload) : undefined, signal: controller.signal,
    });
    if (!response.ok) {
      let detail;
      try { detail = await response.json(); } catch (_) { /* Old services may return HTML 404s. */ }
      throw new Error(detail?.error || (response.status === 404 ? "此服务尚未提供新增客户端账号管理；现有账号功能仍可使用。" : "账号操作请求失败。"), {cause:detail});
    }
    return response.json();
  }
  function schedule() {
    clearTimer(timer);
    if (alive() && snapshot?.providers?.some(provider => provider.busy || provider.accounts.some(account =>
      Object.values(account.last || {}).some(operation => operation?.status === "running")))) timer = setTimer(() => load(true), 1000);
  }
  async function load(passive = false) {
    if (!alive()) return;
    if (actionBusy) return;
    if (reading) return reading;
    const version = ++readVersion;
    reading = (async () => {
      try {
        const data = await request("", undefined, {passive});
        if (alive() && version === readVersion) {
          update(data);
          // A rejected start has no receipt. Background reads must not erase
          // the only explanation the owner can see.
          if (!passive) actionFailure = "";
          if (!actionBusy) notify([actionFailure, draftWarning].filter(Boolean).join(" "));
        }
      } catch (error) {
        if (error.name !== "AbortError" && version === readVersion) {
          const message = error.message + (snapshot ? " 仍显示上次记录；操作前将重新核对。" : "");
          notify([actionFailure, message].filter(Boolean).join(" "));
        }
      }
      finally { reading = null; if (alive()) { reload.disabled = false; schedule(); } }
    })();
    return reading;
  }
  function button(text, handler, className = "btn") {
    const value = node(document, "button", text, className); value.type = "button";
    value.dataset.clientIdle = "true";
    value.addEventListener("click", handler); return value;
  }
  function run(work) {
    if (actionBusy || !alive()) return Promise.resolve();
    actionBusy = true;
    if (actionFailure) { actionFailure = ""; notify(draftWarning); }
    // Invoke work synchronously, preserving the click's popup gesture.
    let promise;
    try { promise = work(); } catch (error) { promise = Promise.reject(error); }
    refreshControls();
    return Promise.resolve(promise).catch(error => {
      if (error.name !== "AbortError") {
        actionFailure = error.message;
        notify(actionFailure);
      }
    }).finally(() => { actionBusy = false; if (alive()) { refreshControls(); schedule(); } });
  }
  function updateAction(data) {
    // POST returns the owner only. A GET (including /receipts) is authoritative
    // for remote observations, including an empty list or an unavailable source.
    if (data.management_machine && data.management_machine === snapshot?.management_machine &&
        !data.observed?.length && !data.observation_error) {
      data = {...data, observed: snapshot.observed, observation_error: snapshot.observation_error};
    }
    update(data);
  }
  async function local(action, payload, question) {
    if (question && !window.confirm(question)) return;
    return run(async () => {
      ++readVersion;
      const data = await request(action, payload);
      if (alive()) {
        updateAction(data);
        notify(action === "cancel" ? "已请求停止。请查看原操作的最终回执。" : "本地状态已更新；未发送消息或查询额度。");
      }
    });
  }
  async function start(agent, action, ids, {batch = false, resumeId, recheckIdentity = false} = {}) {
    if (!ids.length) return;
    return run(async () => {
      const before = snapshot;
      const connectionPromise = requireDevice(controller.signal);
      const connection = await connectionPromise;
      if (!alive()) return;
      // Read before constructing the exact preview scope. A stale checkbox or
      // resumed browser draft cannot silently target a replaced identity.
      ++readVersion;
      const fresh = await request("", undefined, {passive: true});
      if (!alive()) return;
      update(fresh);
      const provider = snapshot.providers.find(item => item.id === agent);
      if (!provider) throw Error("此客户端已不在当前管理列表，请更新账号状态。");
      let targets = ids.map(id => provider.accounts.find(account => account.id === id));
      if (targets.some(account => !account)) throw Error("所选账号已变化，请重新选择。");
      const originalProvider = before?.providers.find(item => item.id === agent);
      if (targets.some(account => accountBinding(snapshot.management_machine, agent, account) !==
        accountBinding(before?.management_machine, agent, originalProvider?.accounts.find(item => item.id === account.id) || {}))) {
        throw Error("账号身份或管理机器已变化；本次未继续，请核对后重新选择。");
      }
      if (resumeId) {
        const original = provider.batches?.[action];
        if (original?.id !== resumeId) throw Error("原批次已变化，请查看最新回执。");
        const remaining = continuationTargets(provider, original);
        if (JSON.stringify(remaining) !== JSON.stringify(ids)) throw Error("原批次可续办成员已变化，请核对后继续。");
      }
      const blocked = targets.map(account => {
        const original = resumeId ? provider.batches?.[action] : null;
        const operation = original?.items?.find(item => item.profile_id === account.id)?.operation;
        const queued = original?.eligible?.includes(account.id) && operation?.status === "pending" ? operation.id : null;
        return [account, actionBlocked(provider, account, action, queued, Boolean(resumeId))];
      }).filter(([, reason]) => reason);
      if (blocked.length) throw Error(blocked.map(([account, reason]) => `${account.name}：${reason}`).join("；"));
      const payload = {agent_id: agent, action, profile_ids: ids, connection, batch, ...(resumeId ? {resume_id: resumeId} : {})};
      if (["agy", "grok"].includes(agent) && (action === "quota" || action === "auto") && ids.includes("native")) {
        payload.allow_shared_read = true;
      }
      if (["agy", "grok"].includes(agent) && action === "send" && ids.includes("native")) {
        if (ids.length !== 1 || resumeId) throw Error("请在原账号行单独确认试发。");
        payload.batch = false;
        payload.allow_shared_send = true;
      }
      if (["agy", "grok"].includes(agent) && action === "login" && ids.includes("native")) {
        if (ids.length !== 1 || !targets[0].login_target?.email) throw Error("请先在原机核实当前账号。");
        payload.allow_shared_login = true;
      }
      if (recheckIdentity && agent === "kimi" && (action === "quota" || action === "auto") && !batch && targets.length === 1
          && targets[0].managed && targets[0].identity?.account_id) payload.recheck_identity = true;
      const approvalAction = action === "send" ? (resumeId ? "batch-retry" : "batch-start")
        : action === "quota" ? (resumeId ? "refresh-retry" : "refresh-selected") : action === "auto" ? "quota-settings" : action === "observe" ? "observe" : "login";
      const previewRequest = (endpoint) => request(endpoint, payload);
      // A fresh login read can find someone else. Never label its target
      // with the email and team saved by an earlier observation.
      const confirmation = await previewEgress(previewRequest, targets.map(account => action === "observe"
        ? {email: label(provider), account_id: "当前原生登录"}
        : payload.allow_shared_login ? {...account.login_target, observed_identity: account.login_target}
        : ({...account,
        email: account.identity?.email || account.observed_identity?.email || account.name,
        account_id: account.identity?.account_id || ((payload.allow_shared_read || payload.allow_shared_send) && (account.observed_identity?.account_id || account.quota?.observed_email)) || "身份待核实"})), controller.signal,
      {...payload, approval_action: approvalAction, provider_label: label(provider), management_machine: snapshot.management_machine});
      if (!confirmation || !alive()) { notify("已取消，本次操作未提交。"); return; }
      let data;
      try { data = await request("start", {...payload, confirmation}); }
      catch (error) {
        ++readVersion;
        try { const saved = await request("", undefined, {passive: true}); if (alive()) update(saved); } catch (_) { /* Keep the last known receipt; do not replay. */ }
        throw Error(`提交结果未核实：${error.message} 请先查看最新回执，不要重复发送。`);
      }
      if (!alive()) return;
      updateAction(data);
      notify(action === "login" ? "登录已发起。请保留此页面，在账号详情中打开官方授权页。完成后会核实登录身份。"
        : "操作已提交，可离开页面。返回后从保存的回执查看结果。");
      if (action === "login" && data.challenge_token && data.operation_id) {
        challenges.set(`${agent}:${ids[0]}`, {token: data.challenge_token, operationId: data.operation_id, pending: true});
        await readChallenge(agent, ids[0]);
      }
    });
  }
  async function readChallenge(agent, id) {
    const key = `${agent}:${id}`, entry = challenges.get(key);
    if (!entry || !alive()) return;
    try {
      const data = await request("challenge", {challenge_token: entry.token, operation_id: entry.operationId});
      if (!alive() || challenges.get(key) !== entry) return;
      entry.pending = data.pending;
      if (data.challenge) {
        let url;
        try { url = new URL(data.challenge.url); } catch (_) { throw Error("官方登录地址无效，请查看原登录回执。"); }
        if (url.protocol !== "https:" || url.username || url.password) throw Error("官方登录地址未通过检查，请查看原登录回执。");
        entry.challenge = {url: url.href, code: data.challenge.code};
      }
      views.get(agent)?.cards.get(id)?.removeAttribute("data-signature");
      if (snapshot) update(snapshot);
      if (entry.pending && alive()) entry.timer = setTimer(() => readChallenge(agent, id), 1000);
    } catch (error) { if (error.name !== "AbortError") notify(`登录指引读取失败：${error.message}。可在该账号详情重新读取。`); }
  }
  function matches(view, account) {
    const term = view.search.value.trim().toLowerCase();
    if (term && ![account.name, account.id, account.expected_identity, ...Object.values(account.identity || {}),
        account.observed_identity?.email, account.observed_identity?.account_id, account.observed_identity?.workspace,
        account.quota?.observed_email].join(" ").toLowerCase().includes(term)) return false;
    const filters = {all: true, enabled: !account.disabled, disabled: account.disabled, picked: view.selected.has(account.id),
      login: !account.identity?.account_id && !account.observed_identity && !account.quota?.observed_email,
      restricted: Boolean(account.hold || view.provider.pause || Object.keys(account.unavailable || {}).length),
      busy: Object.values(account.last || {}).some(operation => ACTIVE.has(operation?.status))};
    return Boolean(filters[view.filter.value]);
  }
  function refreshControls() {
    reload.disabled = actionBusy || Boolean(reading);
    for (const view of views.values()) {
      const accounts = view.provider.accounts;
      for (const control of view.section.querySelectorAll("button[data-client-idle]")) control.disabled = actionBusy;
      const visible = accounts.filter(account => matches(view, account));
      for (const account of accounts) {
        const card = view.cards.get(account.id); if (card) card.hidden = !matches(view, account);
        const check = card?.querySelector("input[data-client-select]");
        if (check) { check.checked = view.selected.has(account.id); check.disabled = actionBusy || account.disabled; }
        const toggle = card?.querySelector("button[data-client-toggle]"); if (toggle) toggle.disabled = actionBusy;
      }
      const hidden = [...view.selected.keys()].filter(id => !visible.some(account => account.id === id)).length;
      view.count.textContent = `${visible.length} / ${accounts.length} 个账号 · 已选 ${view.selected.size}${hidden ? `（筛选外 ${hidden}）` : ""}`;
      view.selection.textContent = [...view.selected.keys()].map(id => identityText(accounts.find(account => account.id === id))).join("；");
      view.review.hidden = !view.selected.size;
      view.empty.hidden = visible.length > 0;
      const selectable = visible.filter(account => !account.disabled);
      view.all.checked = selectable.length > 0 && selectable.every(account => view.selected.has(account.id));
      view.all.indeterminate = !view.all.checked && selectable.some(account => view.selected.has(account.id));
      view.all.disabled = actionBusy || !selectable.length;
      for (const [action, control] of Object.entries(view.actions)) {
        const selected = accounts.filter(account => view.selected.has(account.id));
        control.disabled = actionBusy || !selected.length || Boolean(view.provider.batches?.[action]?.remaining?.length)
          || selected.some(account => actionBlocked(view.provider, account, action));
      }
      const reasons = [...new Set(accounts.filter(account => view.selected.has(account.id)).flatMap(account => ["send", "quota"].map(action => {
        const reason = actionBlocked(view.provider, account, action); return reason ? `${account.name} · ${ACTIONS[action]}：${reason}` : "";
      })).filter(Boolean))];
      for (const action of Object.keys(view.actions)) if (view.selected.size && view.provider.batches?.[action]?.remaining?.length)
        reasons.push(`新${ACTIONS[action]}批次需先继续原批次或结束余下操作。`);
      view.blocked.textContent = reasons.join("；"); view.blocked.hidden = !reasons.length;
      for (const control of view.section.querySelectorAll("button[data-client-action]")) {
        const account = accounts.find(item => item.id === control.dataset.profile);
        control.disabled = actionBusy || Boolean(account && actionBlocked(view.provider, account, control.dataset.clientAction));
      }
      view.add.disabled = actionBusy || !view.provider.installed;
      for (const control of view.receipts.querySelectorAll("button[data-client-resume]")) control.disabled = actionBusy
        || !continuationTargets(view.provider, view.provider.batches?.[control.dataset.clientResume]).length;
    }
  }
  function createView(provider) {
    const section = node(document, "section", undefined, "codex-account-actions client-account-provider");
    section.id = `client-accounts-${provider.id}`;
    const heading = node(document, "h2"), count = node(document, "span", undefined, "quota-scope"); count.setAttribute("role", "status");
    const head = node(document, "div", undefined, "panel-head"); head.append(heading, count);
    const pause = node(document, "div", undefined, "quota-scope");
    const receipts = node(document, "div", undefined, "client-account-receipts");
    const toolbar = node(document, "div", undefined, "account-list-toolbar");
    const filters = node(document, "div", undefined, "account-filters");
    const search = node(document, "input"); search.type = "search"; search.placeholder = "搜索账号或工作区"; search.setAttribute("aria-label", `${label(provider)} 账号搜索`);
    const filter = node(document, "select"); filter.setAttribute("aria-label", `${label(provider)} 账号范围`);
    for (const [value, text] of Object.entries({all: "全部账号", enabled: "已启用", disabled: "已停用", picked: "已选", login: "需要登录", restricted: "有限制", busy: "操作中"})) {
      const option = node(document, "option", text); option.value = value; filter.append(option);
    }
    filter.value = "all"; filters.append(search, filter);
    const controls = node(document, "div", undefined, "codex-account-controls");
    const clear = button("清空选择", () => { view.selected.clear(); refreshControls(); saveDraft(); });
    const actions = Object.fromEntries(["quota", "send"].map(action => [action, button(ACTIONS[action], () => start(provider.id, action, [...view.selected.keys()], {batch: true}), action === "send" ? "btn btn-primary" : "btn")]));
    controls.append(clear, actions.quota, actions.send); toolbar.append(filters, controls);
    const review = node(document, "details", undefined, "note-disclosure"); review.append(node(document, "summary", "核对已选账号"));
    const selection = node(document, "p", undefined, "disclosure-body"); review.append(selection);
    const blocked = node(document, "p", undefined, "quota-scope"); blocked.setAttribute("role", "status");
    const columns = node(document, "div", undefined, "account-column-headings");
    const allLabel = node(document, "label", undefined, "codex-select-account"), all = node(document, "input"); all.type = "checkbox";
    all.setAttribute("aria-label", `${label(provider)} 全选当前结果中的启用账号`); allLabel.append(all);
    const columnNames = node(document, "div", undefined, "codex-account-heading");
    columnNames.append(node(document, "span", "账号"), node(document, "span", "工作区", "codex-workspace"), node(document, "span", "上次发送"));
    columns.append(allLabel, columnNames, node(document, "span", "启用"));
    const list = node(document, "div"), empty = node(document, "p", "没有匹配的账号。", "quota-scope");
    const registration = node(document, "details", undefined, "note-disclosure"); registration.append(node(document, "summary", "登记受管账号"));
    const form = node(document, "form", undefined, "disclosure-body codex-account-form client-account-add");
    const nameLabel = node(document, "label", "账号名称"), name = node(document, "input"); name.name = "name"; name.required = true; name.maxLength = 64; nameLabel.append(name);
    const modelLabel = node(document, "label", "测试模型（可选）"), model = node(document, "input"); model.name = "model"; model.maxLength = 96; modelLabel.append(model);
    let region;
    form.append(nameLabel, modelLabel);
    if (provider.id === "kimi") {
      const regionLabel = node(document, "label", "Kimi Code 服务地区"); region = node(document, "select"); region.required = true; region.name = "region";
      for (const [value, text] of [["", "请选择账号所属地区"], ["mainland-cn", "中国大陆"], ["global", "国际"]]) {
        const option = node(document, "option", text); option.value = value; region.append(option);
      }
      region.value = ""; regionLabel.append(region); form.append(regionLabel);
      form.append(node(document, "p", "两个地区使用不同的官方服务与登录目标，请选择该账号实际所属地区。", "quota-scope"));
    }
    const add = node(document, "button", "登记账号", "btn"); add.type = "submit";
    const registrationNote = node(document, "p", "", "quota-scope");
    form.append(add, registrationNote); registration.append(form);
    const unavailable = node(document, "p", undefined, "quota-scope");
    const rules = node(document, "details", undefined, "note-disclosure"); rules.append(node(document, "summary", "发送规则与额度消耗"));
    const ruleBody = node(document, "div", undefined, "disclosure-body supplementary-body");
    ruleBody.append(node(document, "p", "每个所选账号发送 1 条简短测试消息，可能消耗上游额度。结果未知时不自动重发；继续原批次只处理服务端允许的未派发成员。"));
    if (provider.id === "kimi") ruleBody.append(node(document, "p", "Kimi Code 试发可能消耗额度。2.11.0 内部恢复时最多发起 3 次模型请求，2.12.0 限制为单步、单次尝试。以服务端实际计费为准。"));
    const afterLogin = provider.id === "kimi" ? "登录完成后只核实身份。" : "原账号重新登录后会核实身份并查询一次额度。";
    ruleBody.append(node(document, "p", afterLogin + "自动查询使用账号所属机器的独立授权和原查询间隔，不发送消息。")); rules.append(ruleBody);
    section.append(head, unavailable, pause, receipts, toolbar, review, blocked, columns, list, empty, registration, rules);
    const view = {section, heading, count, pause, receipts, search, filter, actions, review, selection, blocked, all, list, empty, add, unavailable, registrationNote,
      selected: new Map(), cards: new Map(), provider};
    const draft = drafts.get(provider.id);
    if (draft) { search.value = draft.search; filter.value = draft.filter; view.selected = new Map(draft.selected.map(item => [item.id, item.binding])); view.open = new Set(draft.open || []); drafts.delete(provider.id); }
    search.addEventListener("input", () => { refreshControls(); saveDraft(); }); filter.addEventListener("change", () => { refreshControls(); saveDraft(); });
    all.addEventListener("change", () => { for (const account of view.provider.accounts.filter(account => !account.disabled && matches(view, account))) {
      if (all.checked) view.selected.set(account.id, accountBinding(snapshot.management_machine, provider.id, account)); else view.selected.delete(account.id);
    } refreshControls(); saveDraft(); });
    form.addEventListener("submit", event => { event.preventDefault(); if (!name.value.trim() || (region && !region.value)) return;
      local("add", {agent_id: provider.id, name: name.value.trim(), ...(model.value.trim() ? {model: model.value.trim()} : {}), ...(region ? {region: region.value} : {})});
    });
    groups.append(section); return view;
  }
  function batchDetails(view, batch, id, title) {
    const details = node(document, "details", undefined, "note-disclosure"); details.id = id;
    details.append(node(document, "summary", title));
    const body = node(document, "div", undefined, "disclosure-body supplementary-body");
    body.append(node(document, "p", `批次 ${batch.id} · 开始于 ${time(batch.created_at)}`, "quota-scope"));
    if (batch.closed_at) body.append(node(document, "p", `已于 ${time(batch.closed_at)} 结束余下操作，未发送成员仍保留原回执。`, "quota-scope"));
    for (const item of batch.items || []) {
      const result = node(document, "section", undefined, "account-detail-section");
      const link = button(item.name || item.profile_id, () => openAccount(view.provider.id, item.profile_id));
      result.append(link); appendOperation(document, result, batch.action, item.operation, `${id}-${encodeURIComponent(item.profile_id)}`, batch.restriction_receipts); body.append(result);
    }
    details.append(body);
    return details;
  }
  function showHistory(view, batch, target) {
    const previous = batch.previous_batch_id;
    if (!previous) return;
    const link = button(`查看更早的${ACTIONS[batch.action]}批次`, () => run(async () => {
      const {batch: past} = await request("batch-history", {agent_id: view.provider.id, batch_id: previous});
      if (!alive() || !target.contains(link)) return;
      if (past?.id !== previous || past.action !== batch.action || past.owner !== snapshot.management_machine) throw Error("历史批次或所属机器已变化，请重新读取。");
      const details = batchDetails(view, past, `client-history-${past.id}`, `${ACTIONS[past.action]} · ${time(past.updated_at)}`);
      details.open = true;
      link.replaceWith(details);
      showHistory(view, past, target);
    }));
    link.dataset.clientHistory = batch.action;
    target.append(link);
  }
  function renderReceipts(view) {
    const provider = view.provider;
    const signature = JSON.stringify([provider.batches, provider.pause, provider.accounts.map(account => [account.id, account.disabled, account.unavailable, account.hold, account.last]), provider.busy]);
    if (view.receipts.dataset.signature === signature) return;
    const open = new Set(Array.from(view.receipts.querySelectorAll("details[open]")).map(item => item.id));
    view.receipts.replaceChildren(); view.receipts.dataset.signature = signature;
    for (const action of ["send", "quota"]) {
      const batch = provider.batches?.[action]; if (!batch) continue;
      const remaining = continuationTargets(provider, batch);
      const pending = batch.remaining || [];
      const status = batch.closed_at ? "已结束余下操作" : `${pending.length} 个成员待续办`;
      const summary = node(document, "p", `上次${ACTIONS[action]}批次 · ${time(batch.updated_at)} · ${status}`, "quota-scope");
      view.receipts.append(summary);
      if (pending.length) {
        const continuation = button(action === "send" ? "继续未发送账号" : "继续未完成的额度查询", () => start(provider.id, action, remaining, {batch: true, resumeId: batch.id}));
        continuation.dataset.clientResume = action;
        continuation.disabled = actionBusy || !remaining.length;
        view.receipts.append(continuation, node(document, "p", remaining.length
          ? `本次继续：${remaining.map(id => provider.accounts.find(account => account.id === id).name).join("、")}。已完成或结果未知的成员不会重发。`
          : "当前没有可安全继续的成员；请查看原回执和账号限制。", "quota-scope"));
        for (const id of pending.filter(id => !remaining.includes(id))) {
          const account = provider.accounts.find(account => account.id === id);
          const item = batch.items?.find(item => item.profile_id === id);
          const reason = account ? actionBlocked(provider, account, action, null, true) || (Array.isArray(batch.eligible) && !batch.eligible.includes(id)
            ? "服务端尚未允许续办，请查看该账号的最新限制与回执。" : "") : "账号不在当前管理列表，请核实原账号。";
          view.receipts.append(node(document, "p", `${item?.name || account?.name || id} 暂不续办：${reason || operationStatus(action, item?.operation?.status) || "尚未核实为未发送，请查看原回执。"}`, "quota-scope"));
        }
        if (batch.close_token && !provider.busy) {
          const names = batch.items.filter(item => pending.includes(item.profile_id)).map(item => item.name);
          const close = button("结束余下操作", () => local("close-batch", {agent_id:provider.id, action, batch_id:batch.id, expected:batch.close_token},
            `结束本批次中 ${names.join("、")} 的${ACTIONS[action]}操作？不会发送请求。保留原回执，此后不能继续该批次。`));
          close.dataset.clientClose = action;
          view.receipts.append(close);
        }
      }
      const details = batchDetails(view, batch, `client-batch-${provider.id}-${action}`, "查看批次逐项结果");
      view.receipts.append(details);
      const history = node(document, "div");
      showHistory(view, batch, history);
      view.receipts.append(history);
    }
    for (const details of view.receipts.querySelectorAll("details")) details.open = open.has(details.id);
  }
  function updateQuotaSection(section, account) {
    const {quota, quota_notice} = account;
    // A new observation or the passage of time can change this section alone.
    // Keep the editor and its focus intact while the account is unchanged.
    const now = Date.now();
    const expired = quota?.windows?.map(item => quotaWindowText(item, now).expired);
    const signature = JSON.stringify([quota, quota_notice, expired, interruptedReading(account), account.terminal_observed_at,
      account.native_query_at, account.snapshot_published_at, account.observed_identity?.observed_at]);
    if (section.dataset.signature === signature) return;
    section.replaceChildren(node(document, "h4", "额度读数"));
    appendQuota(document, section, account);
    section.dataset.signature = signature;
  }
  function renderAccount(view, account) {
    const key = `${view.provider.id}:${account.id}`, challenge = challenges.get(key);
    if (challenge && !ACTIVE.has(account.last?.login?.status)) { clearTimer(challenge.timer); challenges.delete(key); }
    const {quota, quota_notice, terminal_observed_at, native_query_at, snapshot_published_at, ...cardState} = account;
    if (cardState.observed_identity) cardState.observed_identity = {...cardState.observed_identity, observed_at:undefined};
    const signature = JSON.stringify([snapshot.management_machine, cardState, view.provider.pause, view.provider.busy,
      view.provider.batches?.send?.remaining?.includes(account.id), challenges.get(key)?.challenge]);
    const old = view.cards.get(account.id);
    if (old?.dataset.signature === signature) {
      updateQuotaSection(old.querySelector("[data-client-quota]"), account);
      return;
    }
    const open = old?.querySelector("details")?.open || view.open?.has(account.id);
    const nestedOpen = new Set(Array.from(old?.querySelectorAll("details[open]") || []).map(item => item.id));
    const activeKey = old?.contains(document.activeElement) ? document.activeElement.dataset.readerState : null;
    const card = node(document, "article", undefined, "codex-account-card"); card.dataset.signature = signature; card.dataset.id = account.id;
    const selectLabel = node(document, "label", undefined, "codex-select-account"), select = node(document, "input"); select.type = "checkbox"; select.dataset.clientSelect = "true";
    select.dataset.readerState = `client:${key}:select`; select.setAttribute("aria-label", `选择 ${identityText(account)}`);
    select.addEventListener("change", () => { if (select.checked) view.selected.set(account.id, accountBinding(snapshot.management_machine, view.provider.id, account)); else view.selected.delete(account.id); refreshControls(); saveDraft(); });
    selectLabel.append(select); card.append(selectLabel);
    const details = node(document, "details", undefined, "note-disclosure"); details.id = `client-profile-${view.provider.id}-${encodeURIComponent(account.id)}`; details.open = Boolean(open);
    details.addEventListener("toggle", saveDraft);
    const heading = node(document, "summary", undefined, "codex-account-heading");
    heading.append(node(document, "span", account.observed_identity?.email || account.name, "account-name"),
      node(document, "span", account.observed_identity ? (account.observed_identity.source === "Grok 登录记录" ? "原生登录" : "终端观察") : account.identity?.workspace || account.identity?.organization || "工作区未知", "codex-workspace"),
      node(document, "span", account.last?.send ? `${STATUSES[account.last.send.status] || "状态未知"} · ${time(account.last.send.updated_at)}` : "尚无发送记录", "account-last-result"));
    const body = node(document, "div", undefined, "disclosure-body");
    body.append(node(document, "p", identityText(account), "quota-scope"));
    if (account.region || account.identity?.region) body.append(node(document, "p", `服务地区：${({"mainland-cn": "中国大陆", global: "国际"})[account.region || account.identity.region] || account.region || account.identity.region}`, "quota-scope"));
    const context = [account.identity?.service && `服务：${account.identity.service}`, account.identity?.organization && `组织：${account.identity.organization}`,
      account.model && `模型：${account.model}`].filter(Boolean);
    if (context.length) body.append(node(document, "p", context.join(" · "), "quota-scope"));
    function editField(field, title, maxLength, caption = title) {
      const editor = node(document, "details", undefined, "note-disclosure");
      editor.id = details.id + "-" + field;
      const form = node(document, "form", undefined, "disclosure-body codex-account-form client-" + field + "-edit");
      const label = node(document, "label", caption);
      const input = node(document, "input"); input.name = field; input.maxLength = maxLength;
      input.value = account[field] || ""; input.required = field === "name";
      const save = node(document, "button", "保存" + title, "btn"); save.type = "submit"; save.dataset.clientIdle = "true";
      label.append(input); form.append(label, save);
      form.addEventListener("submit", event => {
        event.preventDefault();
        local("set-" + field, {agent_id: view.provider.id, profile_id: account.id,
          expected: account[field] || "", [field]: input.value.trim()});
      });
      editor.append(node(document, "summary", "修改" + title), form);
      body.append(editor);
    }
    editField("name", "账号名称", 64);
    if (account.managed) editField("model", "测试模型", 96, "测试模型（留空使用官方默认值）");
    const flags = node(document, "div", undefined, "account-flags");
    if (account.disabled) flags.append(node(document, "span", "已停用", "status-pill bad"));
    if (!account.identity?.account_id && !account.observed_identity && !account.quota?.observed_email) flags.append(node(document, "span", "登录身份未核实", "status-pill warn"));
    if (account.hold) flags.append(node(document, "span", "账号已暂停", "status-pill warn"));
    body.append(flags);
    const controls = node(document, "div", undefined, "codex-account-controls");
    let recheck;
    if (view.provider.id === "kimi" && account.managed && account.identity?.account_id
        && !actionBlocked(view.provider, account, "quota")) {
      const option = node(document, "label", undefined, "quota-scope");
      recheck = node(document, "input");
      recheck.type = "checkbox";
      recheck.dataset.clientRecheck = account.id;
      option.append(recheck, node(document, "span", " 本次刷新额度时，若登录状态更新，允许再核实一次身份"));
      body.append(option);
    }
    const actions = ["login", "quota", "send"];
    if (view.provider.id === "grok" && account.id === "native" && account.can_observe) actions.unshift("observe");
    for (const action of actions) {
      const control = button(ACTIONS[action], () => {
        const recheckIdentity = action === "quota" && Boolean(recheck?.checked);
        if (recheck) recheck.checked = false;
        return start(view.provider.id, action, [account.id], {recheckIdentity});
      });
      control.dataset.clientAction = action; control.dataset.profile = account.id; control.dataset.readerState = `client:${key}:${action}`;
      const reason = actionBlocked(view.provider, account, action); if (reason) control.title = reason; controls.append(control);
    }
    body.append(controls);
    const blocked = actions.filter(action => action !== "login" || !account.observed_identity);
    for (const reason of new Set(blocked.map(action => actionBlocked(view.provider, account, action)).filter(Boolean))) {
      if (reason !== account.quota_notice) body.append(node(document, "p", reason, "quota-scope"));
    }
    if (account.hold) body.append(button("解除此账号暂停", () => local("release", {agent_id: view.provider.id, profile_id: account.id, pause_id: account.hold.id},
      `解除 ${account.name} 的本地暂停？这不会重发消息或继续原批次。`)));
    const entry = challenges.get(key);
    if (entry) {
      const login = node(document, "section", undefined, "account-detail-section"); login.append(node(document, "h4", "完成官方登录"));
      if (entry.challenge) {
        const link = node(document, "a", "打开官方授权页"); link.href = entry.challenge.url; link.target = "_blank"; link.rel = "noopener noreferrer"; link.referrerPolicy = "no-referrer";
        login.append(link);
        if (entry.challenge.code) login.append(node(document, "p", `设备码：${entry.challenge.code}`));
        login.append(node(document, "p", "请在官方页面核对账号。授权页使用浏览器自己的网络；登录完成后不会自动发送测试消息。", "quota-scope"));
      } else login.append(node(document, "p", "正在等待官方登录指引。", "quota-scope"));
      login.append(button("重新读取登录指引", () => readChallenge(view.provider.id, account.id))); body.append(login);
    } else if (ACTIVE.has(account.last?.login?.status)) body.append(node(document, "p", "登录仍在进行。授权指引只显示在最初发起的页面；请返回该页面完成授权，或取消原登录后再发起。", "quota-scope"));
    const reading = node(document, "section", undefined, "account-detail-section");
    reading.dataset.clientQuota = "true";
    updateQuotaSection(reading, account);
    body.append(reading);
    const automation = node(document, "section", undefined, "account-detail-section"); automation.append(node(document, "h4", "自动查询"), node(document, "p", account.automatic ? `已启用；由 ${snapshot.management_machine || "账号所属机器"} 按独立授权和原查询间隔更新额度，不发送测试消息。` : account.automatic_notice || "未启用。"));
    let autoRecheck;
    if (view.provider.id === "kimi" && account.managed && account.identity?.account_id) {
      if (account.automatic && account.automatic_recheck) {
        automation.append(node(document, "p", "已允许每次自动查询时补核一次身份。关闭自动查询同时撤销此授权。", "quota-scope"));
      } else if (!account.automatic && !account.unavailable?.auto) {
        const option = node(document, "label", undefined, "quota-scope");
        autoRecheck = node(document, "input");
        autoRecheck.type = "checkbox";
        autoRecheck.dataset.clientAutoRecheck = account.id;
        option.append(autoRecheck, node(document, "span", " 每次自动查询时，若登录状态更新，允许再核实一次身份"));
        automation.append(option);
      }
    }
    const automatic = button(account.automatic ? "关闭自动查询" : "启用自动查询", () => account.automatic
      ? local("automatic-off", {agent_id: view.provider.id, profile_id: account.id}) : start(view.provider.id, "auto", [account.id], {recheckIdentity: Boolean(autoRecheck?.checked)}));
    if (!account.automatic) { automatic.dataset.clientAction = "auto"; automatic.dataset.profile = account.id; }
    automation.append(automatic);
    const heldQuery = heldKimiQuery(view.provider, account);
    if (!heldQuery && account.unavailable?.auto && account.unavailable.auto !== account.quota_notice) automation.append(node(document, "p", account.unavailable.auto, "quota-scope"));
    body.append(automation);
    for (const [action, operation] of Object.entries(account.last || {})) {
      appendOperation(document, body, action, operation, details.id, account.restriction_receipts, heldQuery);
      if (ACTIVE.has(operation?.status)) {
        const batch = operation.batch_id || (operation.follows && operation.follows === account.last.send?.id && account.last.send.batch_id);
        const question = batch ? "停止本批次尚未完成的操作？其余成员将不再派发。" : "取消尚未完成的操作？";
        const cancel = button(`取消${ACTIONS[action] || "操作"}`, () => local("cancel",
          {agent_id: view.provider.id, operation_id: operation.id},
          question + "已发送的请求无法撤回，结果仍以保存的回执为准。"));
        cancel.dataset.clientCancel = action;
        body.append(cancel);
      }
    }
    const launch = node(document, "section", undefined, "account-detail-section"); launch.append(node(document, "h4", "在原生客户端使用此账号"));
    if (account.launch && !account.unavailable?.launch) {
      const addCommand = (command, title, description) => {
        launch.append(node(document, "p", description, "quota-scope"), node(document, "code", command));
        launch.append(button(title, async () => {
          try { await window.navigator.clipboard.writeText(command); notify("已复制启动命令；请在账号所属机器的终端使用。"); }
          catch (_) { notify("复制失败，可手动选择上方启动命令。"); }
        }));
      };
      const machine = snapshot.management_machine || "账号所属机器";
      if (account.id === "native" && ["agy", "grok"].includes(view.provider.id)) {
        addCommand(account.launch, "复制原命令", `在 ${machine} 照常使用，不按账号分配本次用量。`);
        const observation = view.provider.id === "grok"
          ? "只用原生登录，同步账号和团队。" : "本次还会同步终端上报的邮箱和额度。";
        if (!account.observe_launch || view.provider.busy) {
          launch.append(node(document, "p", view.provider.busy
            ? "需要按账号统计时，请等当前操作结束后再复制接入命令。"
            : "按账号统计暂不可用，请核对客户端版本和原账号状态。", "quota-scope"));
        } else {
          const ready = account.work_ready === true;
          const how = ready
            ? "在项目中开启新会话，正常退出后到 Monitor 按账号查看用量。"
            : "当前仅同步终端读数。按账号统计前请核对客户端版本、原账号并刷新额度。";
          addCommand(account.observe_launch, ready ? "复制按账号统计的命令" : "复制仅同步读数的命令",
            how + observation + "配置 Hub 后，读数随统计同步。");
        }
      } else {
        const trust = view.provider.id === "kimi" && account.managed
          ? "首次信任项目后，先退出 Kimi，在此刷新额度核实账号，再用原命令开始工作。" : "";
        addCommand(account.launch, "复制启动命令", `在 ${machine} 的项目目录执行。${trust}`);
      }
    } else launch.append(node(document, "p", heldQuery ? "已暂停启动。" : (account.unavailable?.launch || "尚无已核实的账号启动方式。"), "quota-scope"));
    body.append(launch);
    details.append(heading, body); card.append(details);
    for (const nested of body.querySelectorAll("details")) nested.open = nestedOpen.has(nested.id);
    const footer = node(document, "div", undefined, "codex-account-footer"), enabled = button("", () => local("set-disabled", {agent_id: view.provider.id, profile_id: account.id, disabled: !account.disabled},
      account.disabled ? `启用 ${account.name}？启用本身不会发送上游请求。` : `停用 ${account.name}？将停止该账号的主动操作，历史记录保留。`));
    enabled.setAttribute("role", "switch"); enabled.setAttribute("aria-checked", String(!account.disabled));
    enabled.dataset.clientToggle = "true";
    enabled.setAttribute("aria-label", `启用 ${account.name}`); enabled.dataset.readerState = `client:${key}:enabled`;
    footer.append(enabled); card.append(footer);
    if (old) old.replaceWith(card); else view.list.append(card);
    view.cards.set(account.id, card);
    if (activeKey) Array.from(card.querySelectorAll("[data-reader-state]")).find(item => item.dataset.readerState === activeKey)?.focus({preventScroll: true});
  }
  function update(data) {
    if (!alive() || !Array.isArray(data.providers)) return;
    snapshot = {...data};
    root.updateDirectory?.(data.providers.flatMap(p => p.accounts.map(a => ({
      id:p.id, label:label(p), machine:data.management_machine, profile:a.id, search:identityText(a),
      name:identityText(a) || a.id,
    }))));
    delete snapshot.challenge_token; delete snapshot.operation_id;
    for (const provider of data.providers) {
      const view = views.get(provider.id) || createView(provider); views.set(provider.id, view); view.provider = provider;
      view.heading.textContent = `${label(provider)} 账号${data.management_machine ? ` · 由 ${data.management_machine} 管理` : ""}`;
      view.registrationNote.textContent = provider.registration_notice || "登记后从该账号完成官方登录。测试模型留空时核对官方默认模型，不会改变原生默认账号。";
      view.unavailable.textContent = provider.notice || (provider.installed ? provider.registration_notice || "" : "此机器尚未找到官方客户端。安装后请更新账号状态，查看可用操作。"); view.unavailable.hidden = !view.unavailable.textContent;
      for (const [id, binding] of view.selected) {
        const account = provider.accounts.find(item => item.id === id);
        if (!account || account.disabled || binding !== accountBinding(data.management_machine, provider.id, account)) view.selected.delete(id);
      }
      view.pause.replaceChildren();
      if (provider.pause) view.pause.append(node(document, "p", `此客户端操作已暂停：${provider.pause.reason}`),
        button("解除此客户端暂停", () => local("release", {agent_id: provider.id, pause_id: provider.pause.id},
          `解除 ${label(provider)} 的本地暂停？这不会重发消息或继续原批次；账号自身的限制仍然保留。`)));
      for (const account of provider.accounts) renderAccount(view, account);
      for (const [id, card] of view.cards) if (!provider.accounts.some(account => account.id === id)) { card.remove(); view.cards.delete(id); }
      renderReceipts(view);
    }
    for (const [id, view] of views) if (!data.providers.some(provider => provider.id === id)) { view.section.remove(); views.delete(id); }
    refreshControls(); saveDraft();
    const remote = root.querySelector("#client-account-observed");
    if (remote && data.observation_error) remote.replaceChildren(node(document, "p", data.observation_error, "quota-scope"));
    else if (remote) renderPassive(remote, {observed: data.observed}, {document, diagnostics: true, returnTo: "/accounts"});
  }
  function openAccount(agent, id) {
    const view = views.get(agent), card = view?.cards.get(id); if (!card) return false;
    view.search.value = ""; view.filter.value = "all"; refreshControls();
    const details = card.querySelector("details"); details.open = true;
    details.querySelector("summary").focus({preventScroll: true}); card.scrollIntoView({block: "nearest"}); saveDraft(); return true;
  }
  function dispose() {
    controller.abort(); clearTimer(timer); for (const entry of challenges.values()) clearTimer(entry.timer); challenges.clear();
    reload.removeEventListener("click", reloadPage);
    document.removeEventListener("visibilitychange", visibility);
  }
  outerSignal?.addEventListener("abort", dispose, {once: true});
  onCleanup(dispose);
  const reloadPage = () => { reload.disabled = true; load(); };
  reload.addEventListener("click", reloadPage);
  const visibility = () => { if (!document.hidden) load(true); };
  document.addEventListener("visibilitychange", visibility);
  onCleanup(() => document.removeEventListener("visibilitychange", visibility));
  return {load, update, start, local, request, openAccount, dispose, snapshot: () => snapshot};
}

export async function init() {
  const root = document.querySelector("#client-account-actions");
  if (!root || root.dataset.initialized) return;
  root.dataset.initialized = "true";
  const monitor = window.AgentMonitor, current = monitor.pageScope();
  const version = document.querySelector('meta[name="asset-version"]')?.content;
  const suffix = version ? `?v=${encodeURIComponent(version)}` : "";
  const [device, egress] = await Promise.all([import("./device-connection.js" + suffix), import("./account-egress.js" + suffix)]);
  if (!current()) return;
  const runtime = await monitor.runtimeContext();
  if (current()) return createAccountPage({root, document, window, fetcher: (...args) => fetch(...args), monitor, runtime,
    createDeviceConnection: device.createDeviceConnection, previewEgress: egress.previewEgress});
}

export async function createAccountPage({root, document, window, fetcher, monitor, runtime, createDeviceConnection, previewEgress}) {
  const currentPage = monitor.pageScope(), pageController = new AbortController();
  const selector = root.querySelector("#client-account-owner"), ownerControl = root.querySelector("#client-account-owner-control");
  const ownerNote = root.querySelector("#client-account-owner-note"), notice = root.querySelector("#client-account-notice");
  const connectionStatus = root.querySelector("#client-device-status"), deviceCancel = root.querySelector("#client-device-cancel");
  const reloadAll = document.querySelector("#accounts-reload");
  let generation = 0, ui = null, ownerLifetime = null, ownerCleanups = [], owner = null, localReady = false;
  const current = () => currentPage() && !pageController.signal.aborted;
  function stopOwner() {
    ++generation; ownerLifetime?.abort();
    for (const cleanup of ownerCleanups) cleanup(); ownerCleanups = []; ui = null;
  }
  function resetOwnerSurface() {
    root.updateDirectory?.(null);
    root.querySelector("#client-account-groups").replaceChildren(); root.querySelector("#client-account-observed").replaceChildren();
    notice.textContent = ""; connectionStatus.textContent = ""; deviceCancel.hidden = true;
    root.querySelector("#client-accounts-reload").disabled = false;
  }
  async function switchOwner(next, {updateUrl = true} = {}) {
    if (!current()) return;
    if (!["hub", "local"].includes(next) || (next === "local" && !localReady)) throw Error("本机账号管理尚未核实可用；未切换到其他机器。");
    stopOwner(); resetOwnerSurface(); owner = next; selector.value = next;
    const ownGeneration = generation, lifetime = new AbortController(); ownerLifetime = lifetime;
    const active = () => current() && ownGeneration === generation && !lifetime.signal.aborted;
    const apiBase = next === "local" ? "/api/local-client-accounts" : "/api/client-accounts";
    if (updateUrl) {
      const url = new URL(window.location.href || window.location.origin + window.location.pathname + window.location.search);
      if (next === "local") url.searchParams.set("account_owner", "local"); else url.searchParams.delete("account_owner");
      url.searchParams.delete("profile"); url.searchParams.delete("task");
      if (monitor.replaceCurrentUrl) monitor.replaceCurrentUrl(url); else window.history?.replaceState(null, "", url);
    }
    ownerNote.hidden = false;
    ownerNote.textContent = next === "local" ? `当前管理本机 ${runtime.local_account_machine} 的账号。启动命令也须在这台机器执行；Hub 记录保持独立。`
      : "当前管理原 Hub 的账号。操作与启动命令归该管理机器；不会自动改用本机。";
    const requireDevice = createDeviceConnection({controller: lifetime, current: active, accountOwner: next, deviceCancel,
      deviceFeedback: message => {if (active()) connectionStatus.textContent = message;},
      request: async (action, payload) => {
        const response = await fetcher(`${next === "local" ? apiBase : "/api/codex-accounts"}/${action}`, {method: "POST",
          headers: {"X-Agent-Monitor": next === "local" ? "action" : "codex-accounts", "Content-Type": "application/json"},
          body: JSON.stringify(payload), signal: lifetime.signal});
        const data = await response.json(); if (!response.ok) throw Error(data.error || "设备连接校验失败。"); return data;
      }});
    const instance = createAccountController({root, document, window, fetcher, current: active, onCleanup: callback => ownerCleanups.push(callback),
      requireDevice, previewEgress, signal: lifetime.signal, apiBase, ownerKey: next});
    ui = instance;
    await instance.load();
    if (!active()) return;
    const machine = instance.snapshot()?.management_machine;
    const option = Array.from(selector.children).find(option => option.value === next);
    if (option && machine) option.textContent = next === "local" ? `本机 · ${machine}` : `Hub · ${machine}`;
    const params = new URLSearchParams(window.location.search);
    if (params.has("agent") && params.has("profile") && !instance.openAccount(params.get("agent"), params.get("profile"))) notice.textContent = "该账号不在当前管理机器；未执行任何操作。";
    else if (params.has("agent")) Array.from(root.querySelectorAll(".client-account-provider")).find(section => section.id === `client-accounts-${params.get("agent")}`)?.scrollIntoView({block: "nearest"});
    monitor.restoreReaderState?.();
  }
  const onSwitch = () => switchOwner(selector.value).catch(error => {if (current()) notice.textContent = error.message;});
  const reloadClients = () => ui?.load();
  selector.addEventListener("change", onSwitch); reloadAll?.addEventListener("click", reloadClients);
  const disposePage = () => {
    pageController.abort(); stopOwner(); selector.removeEventListener("change", onSwitch); reloadAll?.removeEventListener("click", reloadClients);
  };
  monitor.onPageCleanup(disposePage);
  monitor.pageInterval(() => ui?.load(true), 30000);
  ownerControl.hidden = true;
  const requested = new URLSearchParams(window.location.search).get("account_owner") || "hub";
  // Discover the optional local owner without delaying the existing Hub view.
  // An explicit local link must still wait for its own availability check.
  const initialHub = requested === "hub" ? switchOwner("hub", {updateUrl: false}) : null;
  if (hasLocalAccountOwner(runtime, window.location)) {
    try {
      const local = await readReceipts(fetcher, pageController.signal, "/api/local-client-accounts");
      localReady = Array.isArray(local.providers) && local.management_machine === runtime.local_account_machine;
    } catch (_) { /* An unavailable local owner must never replace the default Hub. */ }
  }
  if (!current()) return;
  ownerControl.hidden = !localReady;
  if (localReady) {const option = node(document, "option", `本机 · ${runtime.local_account_machine}`); option.value = "local"; selector.append(option);}
  if (requested !== "hub" && (requested !== "local" || !localReady)) {
    resetOwnerSurface(); notice.textContent = "所选本机账号管理尚未核实可用，未读取或操作其他机器。请重开本机页面核实服务，或主动返回默认 Hub 账号管理。";
    ownerNote.hidden = false; ownerNote.replaceChildren();
    const back = node(document, "a", "返回默认 Hub 账号管理"); back.href = "/accounts"; ownerNote.append(back);
  } else if (initialHub) await initialHub;
  else await switchOwner(requested, {updateUrl: false});
  return {switchOwner, controller: () => ui, owner: () => owner, dispose: disposePage};
}
