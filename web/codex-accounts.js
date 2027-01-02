import {createDeviceConnection} from "./device-connection.js";
async function previewEgress(...args) {
  const version = document.querySelector('meta[name="asset-version"]')?.content;
  const preview = await import("./account-egress.js" + (version ? `?v=${version}` : ""));
  return preview.previewEgress(...args);
}

// Both the overview and account page use the same single-account operation.
export async function refreshAccountQuota({account, request, requireDevice, signal, expected = null, onApproved = () => {}}) {
  const connection = await requireDevice();
  if (signal.aborted) return false;
  const approval = await previewEgress(request, [account], signal, {
    connection, profile_ids: [account.id], approval_action: "refresh", approval_expected: expected,
  });
  if (!approval || signal.aborted) return false;
  onApproved();
  const receipt = await request("refresh", {id: account.id, connection, confirmation: approval, approval_expected: expected});
  return {operationId: receipt?.id === account.id && receipt.operation?.refresh_only ? receipt.operation.id : null};
}

const STAGES = {
  queued: "排队中",
  checking: "检查登录", login_queued: "等待授权排队", login: "等待官方授权", sending: "正在发送", reading: "读取配额", saving: "保存配额结果",
  succeeded: "已完成", partial: "配额待确认", failed: "未完成",
  cancelled: "已取消", interrupted: "上次操作已中断",
};
const MESSAGE_STATUS = { not_sent: "未发送", unknown: "结果未知，可能已消耗额度", succeeded: "发送成功", failed: "发送失败，可能已消耗额度" };

export function sameSuccessfulBatchOperation(op, batchOp) {
  return Boolean(op?.id && op.batch_id && op.id === batchOp?.id
    && op.batch_id === batchOp.batch_id && !op.refresh_only
    && op.stage === "succeeded" && batchOp.stage === "succeeded"
    && op.message_status === "succeeded" && batchOp.message_status === "succeeded");
}

export function accountNeedsLogin(account) {
  return Boolean(account?.login_required || account?.has_credentials === false
    || account?.operation?.failure?.category === "needsLogin");
}

export function expiredQuotaHold(account) {
  const reading = account.last_quota;
  const resets = ["five_hour", "seven_day"].filter(prefix =>
    typeof reading?.[prefix + "_used_pct"] === "number" && reading[prefix + "_used_pct"] >= 100)
    .map(prefix => reading[prefix + "_resets_at"]);
  if (!resets.length) resets.push(reading?.seven_day_resets_at ?? reading?.five_hour_resets_at);
  const observed = Date.parse(reading?.observed_at);
  return Boolean(account.restrictions?.quota && resets.every(reset => typeof reset === "number"
    && Number.isFinite(reset) && observed < reset * 1000 && reset * 1000 <= Date.now()));
}

export function accountSendBlocked(account) {
  return Boolean(account.disabled || account.account_quota_pause || accountNeedsLogin(account)
    || Object.keys(account.restrictions || {}).some(key => key !== "quota" || !expiredQuotaHold(account)));
}

function usage(value) {
  const result = window.AgentMonitor.quotaUsage(value);
  return result.known ? (result.used === 100 && value < 100 ? ">99%" : `${result.used}%`) : "未知";
}

function usageSummary(reading) {
  const extras = (reading.additional_windows || []).map(w =>
    `${window.AgentMonitor.quotaDuration(w.minutes)} ${usage(w.used_pct)}（${new Date(w.resets_at * 1000).toLocaleString()} 重置）`);
  return [`5 小时 ${usage(reading.five_hour_used_pct)} · 7 天 ${usage(reading.seven_day_used_pct)}`, ...extras].join(" · ");
}

function expiredQuotaWindows(reading) {
  return [["5 小时", "five_hour"], ["7 天", "seven_day"]]
    .filter(([, prefix]) => window.AgentMonitor.quotaResetState(reading?.[prefix + "_resets_at"], Date.now()) === "passed")
    .map(([label]) => label)
    .concat((reading?.additional_windows || []).filter(w => window.AgentMonitor.quotaResetState(w.resets_at, Date.now()) === "passed")
      .map(w => window.AgentMonitor.quotaDuration(w.minutes)));
}

function sendResultLabel(op) {
  if (!op?.refresh_only && !op?.login_only && op?.message_status === "not_sent"
      && ["failed", "interrupted", "cancelled"].includes(op.stage)) return "未发送";
  return STAGES[op?.stage] || op?.stage || "";
}

function accountRefreshBlocked(account) {
  return account.disabled || Boolean(account.account_quota_pause) || account.quota_query_allowed === false || accountNeedsLogin(account) || ["authentication", "unknown", "rate_limit", "login_rate_limit"]
    .some(key => account.restrictions?.[key]);
}

function quotaHoldMessage(account, pause) {
  const reading = account.last_quota;
  const since = account.restrictions?.quota?.created_at;
  const reason = reading?.rate_limit_reached_type;
  const explanation = window.AgentMonitor.quotaLimitReason(reading) || "服务端限制了额度使用";
  const evidence = reading && (reading.ordinary_usage_allowed === false || reading.spend_control_reached === true || reason)
    ? `最近成功观测（${timestamp(reading.observed_at)}）：${explanation}。` : "";
  const sameDisplayedTime = evidence && Number.isFinite(new Date(since).getTime())
    && timestamp(since) === timestamp(reading.observed_at);
  const recorded = since && !sameDisplayedTime
    ? `（记录于 ${timestamp(since)}）` : "";
  const next = pause ? "请先查看本页的通道暂停与检查。"
    : accountRefreshBlocked(account) ? "请先处理此账号的其他限制。" : "";
  return expiredQuotaHold(account) ? `此前额度限制${recorded}的窗口已过。${evidence}发起发送时将先复查当前配额。${next}`
    : `发送仍因此前额度限制暂停${recorded}。${evidence}${next}`;
}

export function quotaFailureExplanation(account, sharedPause, accounts = []) {
  const op = account.operation;
  if (!op?.refresh_only || op.stage !== "failed") return "";
  if (op.failure?.category === "locallyPaused") {
    const source = accounts.find(a => a.id === sharedPause?.source?.profile_id);
    const history = "本账号上次未发出请求：当时被本地保护暂停。";
    if (sharedPause) return history + (source ? `当前 ${source.email} 的查询触发的共享暂停仍在生效。` : "当前共享暂停仍在生效。") + "请先处理共享暂停。";
    return history + "当前无共享暂停；" + (account.account_quota_pause ? "本账号仍有配额暂停，请恢复此账号的额度查询。"
      : accountRefreshBlocked(account) ? "请先处理此账号的其他限制。" : "可继续查询此未完成项。");
  }
  const failure = op.diagnostics?.rpc_failure;
  if (failure?.http_status === 401 && ["token_expired", "token_revoked"].includes(failure.upstream_code)) {
    const next = sharedPause ? "共享暂停仍在生效，请先处理共享暂停，再分别修复认证和继续未完成项。"
      : account.account_quota_pause ? "此账号的配额暂停仍保留，其他未受限账号可继续查询。"
      : "当前无共享暂停；请按此账号的当前限制和登录修复提示继续处理。";
    return `配额接口返回 401/${failure.upstream_code}，本次未取得配额；认证原因尚未核实。${next}`;
  }
  return "";
}

export function accountQuotaPauseGuidance(account) {
  return account.disabled
    ? "恢复此账号前，请先重新启用；启用后仍需处理配额暂停。"
    : "此账号已启用，配额暂停仍保留。恢复此账号的额度查询后，按面板当前提示完成恢复；仅打开面板不会发起上游请求。";
}

export function recoveryStatusKey(upstreamPause, account) {
  // A refused login restores the original operation and keeps both pause IDs.
  return JSON.stringify([upstreamPause?.id, account?.id, account?.account_quota_pause?.id,
    Boolean(account?.disabled), Boolean(account?.busy), account?.operation?.id,
    account?.last_recovery_refusal?.observed_at]);
}

export function accountToggleNotice(account) {
  if (account.disabled) return "已停用此账号；未发出上游请求，历史记录和其他限制保留。";
  return account.account_quota_pause
    ? "已重新启用此账号；配额暂停仍保留，请恢复此账号的额度查询继续处理。"
    : "已重新启用此账号；未自动查询、登录或发送，其他限制保留。";
}

function pendingSend(item, account) {
  return Boolean(item && account && account.eligible !== false && !account.disabled
    && (!item.operation || item.operation.message_status === "not_sent"));
}

function failedSendAccount(accounts, pause) {
  const source = pause?.source;
  return source?.action === "send" && accounts.find(account => account.id === source.profile_id
    && account.send_recovery?.action === "release-send-pause"
    && account.send_recovery.operation_id === source.operation_id && account.send_recovery.pause_id === pause.id);
}

function preflightRestored(operation) {
  return operation?.stage === "interrupted" && operation.message_status === "not_sent"
    && operation.quota_status === "observed" && operation.recovery_pause_id && operation.after?.observed_at;
}

function sendFollowUp(account, original, batchId) {
  if (!account || account.busy || !batchId || !original?.id || original.batch_id !== batchId
      || original.message_status !== "failed") return "";
  const test = account.send_retry_result;
  if (!test) {
    const action = account.send_recovery;
    return action?.action === "retry-send" && action.pause_id && action.id === account.id
      && action.batch_id === batchId && action.operation_id === original.id ? "已解除暂停，尚未重试" : "";
  }
  if (!test.id || test.id === original.id || test.retry_of?.operation_id !== original.id
      || test.retry_of.batch_id !== batchId) return "";
  if (test.message_status === "succeeded") {
    return test.quota_status !== "observed" ? "单号已发送，配额待补读"
      : test.stage === "partial" ? "单号已发送，重置时间未知" : "单号已发送";
  }
  if (test.message_status === "failed") return "单号重试失败";
  if (test.message_status === "not_sent") return "单号未发送";
  return "单号结果未知";
}

function sendGuidance(account, last, pause, unsent, original) {
  if (!last || account.busy || account.disabled) return "";
  const retry = account.send_retry_result;
  const action = account.send_recovery;
  const pending = unsent ? `另有 ${unsent} 个账号尚未发送。` : "";
  const wait = account.send_retry_waiting ? "共享通道正忙，空闲后可单独重试。" : "";
  if (retry?.message_status === "succeeded") {
    const message = retry.quota_status !== "observed" ? "单号消息已发送，配额待补读，请勿重发。"
      : retry.stage === "partial" ? "单号消息已发送，未取得重置时间。"
      : "最近单号测试成功。";
    return `${message}原批次仍保留这次失败记录。${pending}`;
  }
  if (last.message_status === "unknown") {
    return (last.failure?.summary || "Codex 未确认这次消息的结果。") + "可能已消耗额度，请先核对原始记录，不要重复发送。" + pending;
  }
  if (retry?.message_status === "not_sent") {
    const check = pause?.source?.operation_id === retry.id && retry.failure?.stage === "checking"
      ? "请先在通道暂停处检查配额，再回到此账号。" : "";
    const recovered = preflightRestored(retry) ? "已补查发送前配额。" : "";
    return "最近单号测试未发出消息。" + recovered + "原批次的失败记录保留。" + check + wait + pending;
  }
  if (last.message_status !== "failed") return "";
  const legacy = action?.unconfirmed_turn || (last.failure?.stage === "sending" && !last.failure.turn_status
    && last.diagnostics?.last_event === "turn/completed");
  const cause = (legacy ? "旧版只记录了回合结束，无法区分失败与中断。" : "")
    + (last.failure?.summary || (last.failure?.http_status
    ? `Codex 未完成这次消息（HTTP ${last.failure.http_status}）。`
    : legacy ? "原记录缺少具体错误原因。" : "Codex 未能完成这次消息。原记录缺少具体错误原因。"));
  const effect = action?.action === "release-send-pause" ? "解除共享暂停只恢复通道，不会重新发送消息。"
    : action?.action === "retry-send" && action.pause_id ? "已解除本次暂停。解除时没有发送消息，原失败记录保留。"
    : pause ? "通道仍有暂停，请核对当前保护状态。" : "";
  const failure = last.failure;
  const same = retry && failure?.category && failure.category !== "unknown"
    && failure.category === original?.failure?.category
    && failure.http_status === original.failure.http_status && failure.upstream_code === original.failure.upstream_code;
  const next = !failure?.upstream_code && (!failure?.category || failure.category === "unknown")
    ? "请核对「技术诊断」中的回合记录，原因未查明前不要反复测试。"
    : retry ? "请先确认服务已恢复或已处理上述问题，再单独测试。" : "";
  return (retry ? "最近单号测试失败。" : "") + (same ? "错误类型与原批次相同。" : "")
    + cause + "本次可能已消耗额度。" + next + effect + wait + pending;
}

function appendTurnDetails(section, op) {
  const failure = op?.failure;
  if (failure?.stage !== "sending") return;
  const info = [`发送操作 ${op.id}`, timestamp(op.started_at), failure.turn_status && `回合 ${failure.turn_status}`,
    failure.source, failure.upstream_code, failure.summary].filter(Boolean);
  section.append(element("p", info.join(" · "), "quota-scope"));
  for (const context of failure.error_context ?? []) {
    for (const field of ["message", "additionalDetails"]) {
      if (context[field]) section.append(element("p", `${context.source} ${field}（已脱敏${context[field + "_truncated"] ? "并截断" : ""}，仅供排查）：${context[field]}`, "quota-scope"));
    }
  }
  if (failure.error_context_truncated) section.append(element("p", "错误上下文过多，仅保留前四条。", "quota-scope"));
  const network = op.diagnostics?.network_at_failure ?? op.diagnostics?.network;
  if (network?.coverage === "recent_connections_only" && network.events?.length) {
    const results = [...new Set(network.events.map(event => event.result).filter(Boolean))];
    section.append(element("p", `路由桥近期连接记录 · ${results.join("、")}。连接建立不证明消息完成。`, "quota-scope"));
  }
}

function queryResult(item) {
  const op = item.operation;
  if (op?.stage === "succeeded") return "succeeded";
  if (["accountDisabled", "needsLogin"].includes(op?.failure?.category)) return "skipped";
  if (!op || op.failure?.category === "locallyPaused") return "unattempted";
  if (["failed", "interrupted", "cancelled"].includes(op.stage)) return "failed";
  return "active";
}

export function quotaBatchSummary(batch) {
  if (!batch) return "";
  const counts = { succeeded: 0, failed: 0, unattempted: 0, skipped: 0, active: 0 };
  for (const item of batch.items) counts[queryResult(item)]++;
  return `配额查询 ${counts.succeeded}/${batch.items.length} 已完成 · 失败 ${counts.failed} · 未查询 ${counts.unattempted} · 已跳过 ${counts.skipped}`
    + (counts.active ? ` · 处理中 ${counts.active}` : "");
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function quotaRouteNote(diag) {
  if (diag?.last_request !== "account/rateLimits/read" || diag.rpc_failure?.stage !== "quota_read") return "";
  const network = diag.network_at_failure ?? diag.network;
  const events = network?.events;
  if (network?.coverage !== "recent_connections_only" || network.scope === "automatic_batch" || !Array.isArray(events)) return "";
  const scope = events[0]?.scope;
  if (!/^[a-f0-9]{32}$/.test(scope) || !events.every(event => event?.scope === scope)) return "";
  const requestedAt = Date.parse(diag.last_request_at);
  const changed = events.some(event => event.target === "https://chatgpt.com"
    && event.result === "confirmed_generation_changed" && Date.parse(event.at) >= requestedAt);
  return changed ? "配额读取发出后，本次操作的路由桥记录到 ChatGPT 业务连接的出口确认已失效。可在通道恢复面板重新核对原设备的出口。" : "";
}

function appendRpcFailure(section, diag, label = "请求错误") {
  const rpc = diag?.rpc_failure;
  const retry = diag?.quota_retry;
  const note = quotaRouteNote(diag);
  if (note) section.append(element("p", note, "quota-scope"));
  if (rpc?.quota_retry_blocked) section.append(element("p", `本次未自动补读配额：${rpc.quota_retry_blocked}。`, "quota-scope"));
  if (retry) section.append(element("p", retry.outcome === "quota_confirmed"
    ? "本次已通过一次有限复读取得配额；首次错误仍保留供维护者调查。"
    : "本次有限复查机会已使用，仍未取得配额；请由维护者按当前保护状态排查。", "quota-scope"));
  if (retry?.first_failure) appendRpcFailure(section, {rpc_failure: retry.first_failure}, "补读前的配额错误");
  if (rpc || diag?.rpc_error_code != null) section.append(element("p", `${label}：RPC ${rpc?.rpc_code ?? diag?.rpc_error_code ?? "未返回"}${rpc?.http_status ? " · 上游 HTTP " + rpc.http_status : ""}${rpc?.upstream_code ? " · 上游代码 " + rpc.upstream_code : ""}`, "quota-scope"));
  if (rpc?.detail) section.append(element("p", `${label}摘要（已脱敏）：${rpc.detail}`, "quota-scope"));
  if (rpc?.rpc_message && rpc.rpc_message !== rpc.detail) section.append(element("p", `RPC message（已脱敏${rpc.rpc_message_truncated ? "并截断" : ""}）：${rpc.rpc_message}`, "quota-scope"));
  if (rpc?.rpc_data !== undefined) section.append(element("p", `RPC error.data（脱敏文本投影${rpc.rpc_data_truncated ? "，已截断" : ""}）：${rpc.rpc_data}`, "quota-scope"));
}

export function timestamp(value, seconds = false) {
  if (value === null || value === undefined) return "服务端未返回";
  const date = new Date(seconds ? value * 1000 : value);
  return Number.isFinite(date.getTime()) ? window.AgentMonitor.formatDate(date.toISOString()) : "时间不可用";
}

export function init({ autoLoad = true } = {}) {
  const root = document.querySelector("#codex-account-actions");
  if (!root || root.dataset.initialized) return;
  root.dataset.initialized = "true";
  const current = window.AgentMonitor.pageScope();
  const list = root.querySelector("#codex-account-list");
  const notice = root.querySelector("#codex-account-notice");
  const batchStart = root.querySelector("#codex-batch-start");
  const batchNext = root.querySelector("#codex-batch-next");
  const batchRetry = root.querySelector("#codex-batch-retry");
  const batchStatus = root.querySelector("#codex-batch-status");
  const batchHelp = root.querySelector("#codex-batch-help");
  const refreshSelected = root.querySelector("#codex-refresh-selected");
  const quotaRetry = root.querySelector("#codex-quota-retry");
  const quotaStatus = root.querySelector("#codex-quota-batch-status");
  const quotaProgress = root.querySelector("#codex-quota-progress");
  const operationHistory = root.querySelector("#codex-operation-history");
  const egressPreview = root.querySelector("#codex-egress-preview");
  const blockedReason = root.querySelector("#codex-batch-blocked");
  const pauseControls = {
    pausePanel: root.querySelector("#codex-upstream-pause"),
    pauseSummary: root.querySelector("#codex-pause-summary"),
    pauseDetail: root.querySelector("#codex-pause-detail"),
    pauseRecovery: root.querySelector("#codex-pause-recovery"),
  };
  let timer;
  let loading = null;
  let reloadPending = false;
  let accounts = [];
  let workspaces = new Map();
  let managementMachine = "";
  let overviewQuotaRows = null;
  let overviewReadFailed = false;
  let overviewPending = null;
  let batch = null;
  let quotaBatch = null;
  let upstreamPause = null;
  let sharedStatus = null;
  let sharedRead = null;
  let unavailable = [];
  let selectedIds = new Set();
  const openBatchQuery = window.location?.hash === "#account-query";
  let openChannelStatus = window.location?.hash === "#codex-recovery-history";
  const searchInput = root.querySelector("#codex-account-search");
  const stateFilter = root.querySelector("#codex-account-filter");
  const selectAll = root.querySelector("#codex-select-all");
  const selectNone = root.querySelector("#codex-select-none");
  const selectOnly = root.querySelector("#codex-select-only");
  const draftNotice = root.querySelector("#codex-account-draft-status");
  const draftKey = "agent-monitor:account-draft:v1";
  let draft = null;
  let selectedBindings = new Map();
  const identity = account => JSON.stringify([account.id, account.account_id, account.email]);
  const completeIdentity = account => account && [account.id, account.account_id, account.email]
    .every(value => typeof value === "string" && value.length > 0);
  function draftFeedback(failed, stale = false) {
    if (draftNotice) {
      draftNotice.hidden = !failed;
      draftNotice.textContent = failed ? (stale
        ? "浏览器无法保留当前筛选和选择，也无法清除旧草稿；刷新后旧草稿仍可能恢复，请重新核对已选账号。"
        : "浏览器无法保留当前筛选和选择；离开或刷新页面后需重新选择。") : "";
    }
  }
  try {
    const value = JSON.parse(window.sessionStorage?.getItem(draftKey) || "null");
    if (value && typeof value.search === "string" && ["all", "enabled", "picked", "login", "restricted", "busy", "disabled"].includes(value.filter)
        && typeof value.batchMode === "boolean" && Array.isArray(value.selected) && value.selected.every(completeIdentity)) {
      draft = value;
    }
  } catch (_) { draftFeedback(true); }
  function saveDraft() {
    draft = null; // A new explicit choice supersedes any not-yet-restored draft.
    const selected = accounts.filter(a => selectedIds.has(a.id) && completeIdentity(a))
      .map(({id, account_id, email}) => ({id, account_id, email}));
    selectedBindings = new Map(selected.map(a => [a.id, identity(a)]));
    try {
      if (!window.sessionStorage) throw new Error("Browser storage unavailable");
      window.sessionStorage.setItem(draftKey, JSON.stringify({search: searchInput?.value || "",
        filter: stateFilter?.value || "all", batchMode: selected.length > 0, selected}));
      draftFeedback(false);
    } catch (_) {
      // A failed replacement must not silently revive a previously cancelled choice.
      let stale = false;
      try { window.sessionStorage?.removeItem(draftKey); } catch (_) { stale = true; }
      draftFeedback(true, stale);
    }
  }
  let lastBatchStatus = "";
  let hasSnapshot = false;
  const targetParams = new URLSearchParams(window.location?.search || "");
  let locatePending = !targetParams.has("agent") || targetParams.get("agent") === "codex" ? targetParams.get("profile") : null;
  let refreshingAll = false;
  const controller = new AbortController();
  const deviceStatus = root.querySelector("#codex-device-status");
  const deviceConnect = root.querySelector("#codex-device-connect");
  const deviceCancel = root.querySelector("#codex-device-cancel");
  const deviceHelp = root.querySelector("#codex-device-help");
  const deviceCommand = root.querySelector("#codex-device-command");
  if (deviceCommand) deviceCommand.textContent = `agent-monitor connect install --server '${window.AgentMonitor.hubUrl?.() || location.origin}'`;
  function deviceFeedback(message, failed = false) {
    if (!current()) return;
    if (deviceStatus) {
      deviceStatus.textContent = message;
      deviceStatus.hidden = !message;
    }
    if (failed && deviceHelp) deviceHelp.open = true;
  }
  deviceConnect?.addEventListener("click", () => actions.connect());

  const requireDevice = createDeviceConnection({request, controller, current, deviceFeedback, deviceConnect, deviceCancel,
    onConnected: () => { if (current()) notice.textContent = ""; }});

  let cancelledSend;
  function clearCancelledSend() { cancelledSend?.remove(); }
  root.addEventListener("click", clearCancelledSend, true);
  root.addEventListener("input", clearCancelledSend, true);
  function showCancelledSend(action, ids) {
    cancelledSend = element("span", "已取消，本次未发送。", "quota-scope");
    cancelledSend.setAttribute("role", "status");
    const trigger = ids ? Array.from(list.querySelectorAll("[data-reader-state]"))
      .find(item => item.dataset.readerState === `codex-account:${ids[0]}:send`)
      : action === "batch-retry" ? batchRetry : batch ? batchNext : batchStart;
    if (trigger && !trigger.hidden) {
      trigger.after(cancelledSend);
      trigger.focus({preventScroll:true});
      cancelledSend.scrollIntoView({block:"nearest"});
    } else if (!notice.textContent) notice.textContent = cancelledSend.textContent;
  }
  const actions = createAccountActions({
    showCancelledSend,
    getAccounts: () => accounts, getBatch: () => batch, getSelectedIds: () => selectedIds,
    current, render, load, requireDevice, request, controller, notice, previewEgress,
  });

  async function request(action, payload) {
    const response = await fetch("/api/codex-accounts" + (action ? "/" + action : ""), {
      method: action ? "POST" : "GET",
      headers: { "X-Agent-Monitor": "codex-accounts", ...(action ? { "Content-Type": "application/json" } : {}) },
      body: action ? JSON.stringify(payload) : undefined,
      signal: controller.signal,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "账号操作请求失败。", {cause:data});
    return data;
  }

  function schedule() {
    clearTimeout(timer);
    if (current() && accounts.some(account => account.busy || account.send_retry_waiting)) {
      timer = setTimeout(() => load(false), 1000);
    }
  }

  function update(data) {
      accounts = data.accounts;
      workspaces = workspaceLabels();
      managementMachine = typeof data.management_machine === "string" ? data.management_machine.trim() : "";
      const heading = root.querySelector("#codex-accounts-heading");
      if (heading) heading.textContent = managementMachine ? `Codex 账号 · 由 ${managementMachine} 管理` : "Codex 账号";
      if (draft) {
        if (searchInput) searchInput.value = draft.search;
        if (stateFilter) stateFilter.value = draft.filter;
        selectedBindings = new Map(draft.selected.map(a => [a.id, identity(a)]));
        selectedIds = new Set(draft.batchMode ? selectedBindings.keys() : []);
        draft = null;
      }
      selectedIds = new Set([...selectedIds].filter(id => accounts.some(a => a.id === id
        && a.eligible !== false && !a.disabled && (!selectedBindings.has(id) || selectedBindings.get(id) === identity(a)))));
      batch = data.batch;
      quotaBatch = data.quota_batch || null;
      upstreamPause = data.upstream_pause || null;
      unavailable = data.unavailable_accounts || [];
      window.AgentMonitor.updateCodexQuotaReadings?.(accounts, upstreamPause, data.operator_checked_at);
      notice.textContent = "";
      render();
      renderReceipts();
      lastBatchStatus = batchStatus.textContent;
      hasSnapshot = true;
      if (locatePending) {
        const id = locatePending; locatePending = null;
        if (!openAccount(id)) notice.textContent = '该账号已不在当前托管列表中；未执行任何操作。';
        else if (new URLSearchParams(window.location?.search || "").get('task') === 'quota-recovery') {
          const account = accounts.find(item => item.id === id);
          if (account?.account_quota_pause) openRecovery(true, account);
          else notice.textContent = '此账号当前没有配额暂停，请查看账号的最新状态。';
        } else if (new URLSearchParams(window.location?.search || "").get('task') === 'refresh') {
          const card = Array.from(list.children).find(node => node.dataset.id === id);
          const refresh = card?.querySelector('[data-reader-state$=":refresh"]');
          if (refresh && !refresh.disabled) refresh.focus();
        }
      }
      if (openChannelStatus) {
        openChannelStatus = false;
        openRecovery(true, null, {listLink: back});
        recoveryHistory?.querySelector("summary")?.focus({preventScroll: true});
      }
      if (window.location?.pathname === '/accounts') window.AgentMonitor.restoreReaderState?.();
      saveDraft();
  }

  // Shorten opaque workspace UUIDs only when the label remains unambiguous
  // across the full roster, including filtered and disabled profiles.
  function workspaceLabels() {
    const labels = new Map();
    const seen = new Map();
    for (const {account_id: id} of accounts) {
      if (!id) continue;
      const label = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id)
        ? id.slice(0, 8) + "…" + id.slice(-4) : id;
      const key = label.toLowerCase();
      if (seen.has(key) && seen.get(key) !== id) {
        labels.set(seen.get(key), seen.get(key));
        labels.set(id, id);
      } else if (!labels.has(id)) {
        seen.set(key, id);
        labels.set(id, label);
      }
    }
    return labels;
  }

  function rosterName(account) {
    return accounts.some(other => other.id !== account.id && other.email.toLowerCase() === account.email.toLowerCase())
      ? `${account.email} · 工作区 ${account.account_id}` : account.email;
  }

  function nextAccountStep(account, kind) {
    if (!account || account.eligible === false) return "";
    if (account.disabled) return "已停用";
    if (upstreamPause) return "先查看通道暂停";
    if (account.account_quota_pause) return "先恢复此账号的额度查询";
    if (accountNeedsLogin(account)) return "需先核对登录状态";
    if (accountRefreshBlocked(account)) return "配额查询受限";
    if (kind === "send" && account.restrictions?.quota && !expiredQuotaHold(account)) return "先刷新配额核对限制";
    return "";
  }

  function renderReceipts() {
    const summary = root.querySelector("#codex-receipt-summary");
    if (!summary) return;
    const byId = new Map(accounts.map(account => [account.id, account]));
    const totals = [];
    for (const [kind, receipt, label] of [["send", batch, "发送成功"], ["query", quotaBatch, "配额查询完成"]]) {
      const section = root.querySelector(`#codex-${kind}-results`);
      section.hidden = !receipt;
      const rows = root.querySelector(`#codex-${kind}-items`);
      let completed = 0;
      const counts = new Map();
      const items = (receipt?.items || []).map(item => {
        const account = byId.get(item.profile_id);
        const row = element("li");
        const name = account ? rosterName(account) : `已不在列表 · ${item.profile_id}`;
        const op = item.operation;
        const status = kind === "query" ? queryResult(item) : op ? op.message_status || "unknown" : "not_sent";
        const running = kind === "send" && account?.busy && account.operation?.batch_id === receipt.id;
        let outcome = kind === "query" ? ({
          succeeded:"已完成", skipped:"已跳过", unattempted:"未查询", failed:"失败", active:"处理中"
        })[status] : running && status !== "succeeded" ? STAGES[op?.stage] || "处理中" : MESSAGE_STATUS[status] || "结果未知";
        const latest = kind === "send" && sendFollowUp(account, op, receipt.id);
        if (latest) outcome += " · " + latest;
        if (kind === "send" && !running && status === "succeeded" && op.quota_status === "failed") {
          outcome += "，发送后配额待补读";
        }
        if (kind === "send" && status === "not_sent" && account?.restrictions?.quota && !expiredQuotaHold(account)) {
          outcome = "额度受限，未发送";
        }
        if (kind === "send" && status === "not_sent" && !running && !pendingSend(item, account)) {
          outcome = account?.disabled ? "已停用，未发送" : "已移出登录记录，未发送";
        }
        if (kind === "query" && status !== "succeeded") counts.set(outcome, (counts.get(outcome) || 0) + 1);
        if (account && !running && !account.busy && (kind === "send" ? pendingSend(item, account)
          : status !== "succeeded" && status !== "active")) {
          const step = nextAccountStep(account, kind);
          if (step) outcome += " · " + step;
        }
        if (status === "succeeded") completed++;
        const target = element(account ? "button" : "span", name, "account-result-target");
        if (account) {
          target.type = "button";
          target.dataset.profile = account.id;
          target.setAttribute("aria-label", `定位账号 ${name}`);
          target.addEventListener("click", () => { if (openAccount(account.id, true)) saveDraft(); });
        }
        row.append(target, element("span", outcome, status === "succeeded" ? "quota-scope" : "account-check"));
        return row;
      });
      updateRoster(rows, items);
      if (receipt) {
        totals.push(`${label} ${completed}/${items.length}`);
        for (const [state, count] of counts) totals.push(`${state} ${count}`);
      }
    }
    summary.textContent = totals.join(" · ");
    summary.hidden = !accounts.some(a => a.busy) && !quotaBatch?.items?.some(i => queryResult(i) !== "succeeded");
  }

  function updateRefreshAllButton() {
    const targets = accounts.filter(account => account.eligible !== false);
    const available = targets.filter(account => selectedIds?.has(account.id) && !accountRefreshBlocked(account));
    if (refreshSelected) {
      refreshSelected.disabled = refreshingAll || actions.busy || !available.length || Boolean(upstreamPause) || accounts.some(account => account.busy);
      refreshSelected.textContent = refreshingAll ? "正在提交配额查询…"
        : selectedIds.size ? `刷新配额（${available.length}）` : "刷新配额";
    }
    const exclusions = root.querySelector("#codex-refresh-exclusions");
    if (exclusions) {
      const skipped = selectedIds.size - available.length;
      exclusions.hidden = !skipped || Boolean(upstreamPause);
      exclusions.textContent = skipped ? `所选中有 ${skipped} 个账号不参与刷新，可在“核对已选账号”中查看。` : "";
    }
    const pending = pendingQuotaAccounts();
    if (quotaRetry) {
      quotaRetry.hidden = !quotaBatch || !pending.length;
      quotaRetry.disabled = refreshingAll || actions.busy || Boolean(upstreamPause) || accounts.some(a => a.busy);
      quotaRetry.textContent = `继续上批未完成的 ${pending.length} 个配额查询`;
    }
    if (quotaStatus) {
      quotaStatus.hidden = !quotaBatch;
      quotaStatus.textContent = quotaBatch ? `${quotaBatchSummary(quotaBatch)} · 开始于 ${timestamp(quotaBatch.created_at)}。查询不会发送消息。` : "";
    }
    if (operationHistory) operationHistory.hidden = !quotaBatch && !batch;
    if (quotaProgress) {
      const active = accounts.filter(account => account.busy && account.operation?.refresh_only);
      const inBatch = quotaBatch?.id && active.some(a => a.operation.quota_batch_id === quotaBatch.id);
      quotaProgress.hidden = !refreshingAll && !active.length;
      quotaProgress.textContent = refreshingAll ? "正在连接、确认或提交所选配额查询…"
        : inBatch ? quotaBatchSummary(quotaBatch)
        : active.length ? "正在查询配额 · " + active.map(rosterName).join("、") : "";
    }
  }

  function pendingQuotaAccounts() {
    return accounts.filter(a => a.eligible !== false && !accountRefreshBlocked(a)
      && quotaBatch?.items.some(item => item.profile_id === a.id && item.operation?.stage !== "succeeded"));
  }

  function readOverviewQuota() {
    if (overviewPending) return;
    overviewPending = fetch("/api/collection?scope=codex-accounts", {method:"GET", signal:controller.signal})
      .then(async response => {
        if (!response.ok) throw new Error("配额快照不可用");
        const {accounts: rows} = await response.json();
        if (!Array.isArray(rows)) throw new Error("配额快照无效");
        overviewQuotaRows = rows;
        overviewReadFailed = false;
      })
      .catch(() => { overviewReadFailed = true; })
      .finally(() => {
        overviewPending = null;
        if (current() && accounts.length) render();
      });
  }

  async function load(readOverview = true) {
    if (!current()) return;
    if (loading) { reloadPending = true; return loading; }
    if (document.hidden) { schedule(); return false; }
    // Reuse the saved overview during one-second operation polls. Its optional
    // read must never delay local account status, actions or their confirmations.
    if (readOverview !== false) readOverviewQuota();
    loading = readSnapshot(readOverview !== false).then(ok => {
      loading = null;
      if (reloadPending) { reloadPending = false; return load(); }
      schedule();
      return ok;
    });
    return loading;
  }

  async function readSharedStatus() {
    sharedRead?.abort();
    sharedStatus = null;
    if (!upstreamPause?.id || upstreamPause.id === "unreadable" || !managementMachine) return;
    const attempt = sharedRead = new AbortController();
    const timer = setTimeout(() => attempt.abort(), 20000);
    try {
      const response = await fetch("/api/quota-recovery?machine=self&summary=1", {
        method: "GET", headers: {"X-Agent-Monitor":"action"}, signal: attempt.signal,
      });
      const value = response.ok ? await response.json() : null;
      if (!attempt.signal.aborted && current()) sharedStatus = value;
    } catch (_) {
      // The local pause remains in force even if the next check can't be read.
    } finally {
      clearTimeout(timer);
      if (current() && sharedRead === attempt) renderPause();
    }
  }

  async function readSnapshot(readStatus) {
    try {
      const [data] = await Promise.all([request(), window.AgentMonitor.ensureTimezone()]);
      if (!current()) return;
      const changed = data.upstream_pause?.id !== upstreamPause?.id;
      if (changed || readStatus) sharedStatus = null;
      update(data);
      if (changed || readStatus) readSharedStatus();
      return true;
    } catch (error) {
      if (current() && error.name !== "AbortError") {
        sharedRead?.abort();
        sharedStatus = null;
        renderPause();
        recoveryBody?.querySelector(".quota-recovery-panel")?.setRecoveryAccount?.(null);
        const count = root.querySelector("#codex-account-count");
        if (count) count.textContent = hasSnapshot ? "更新失败，显示上次记录" : "账号读取失败";
        notice.textContent = error.message + " 可点击“更新账号状态”重试。";
        batchStatus.textContent = hasSnapshot
          ? (lastBatchStatus ? lastBatchStatus + " · " : "") + "刷新失败，当前展示为上次记录；点击“更新账号状态”可重试。"
          : "账号读取失败；点击“更新账号状态”可重试。";
      }
      return false;
    }
  }

  async function refreshAllQuotas(action = "refresh-selected") {
    if (refreshingAll || actions.busy) return;
    const eligible = accounts.filter(account => account.eligible !== false);
    const targets = action === "refresh-retry" ? pendingQuotaAccounts()
      : eligible.filter(account => !accountRefreshBlocked(account) && (action !== "refresh-selected" || selectedIds.has(account.id)));
    if (!targets.length || upstreamPause || accounts.some(account => account.busy)) return;
    refreshingAll = true;
    updateRefreshAllButton();
    try {
      const expected = quotaBatch?.revision ?? null;
      const connection = await actions.requireDevice();
      const approval = await previewEgress(request, targets, controller.signal, {
        connection, profile_ids: targets.map(account => account.id), approval_action: action,
        approval_expected: expected,
      });
      if (!approval) return;
      notice.textContent = "正在提交所选账号配额查询…";
      await request(action, {
        profile_ids: targets.map(account => account.id), connection, confirmation: approval,
        approval_expected: expected,
      });
      await load();
      if (current()) notice.textContent = `已提交 ${targets.length} 个账号的配额查询；账号会逐个显示结果。`
        + (targets.length < eligible.length ? `其余 ${eligible.length - targets.length} 个账号未纳入本次查询。` : "");
    } catch (error) {
      if (current() && error.name !== "AbortError") notice.textContent = error.message;
    } finally {
      refreshingAll = false;
      updateRefreshAllButton();
    }
  }

  async function perform(action, id, button) {
    const account = accounts.find(value => value.id === id);
    if (action === "repair-login") { openRecovery(true, account); return; }
    if (action === "set-disabled" && !window.confirm(account?.disabled
      ? `重新启用 ${rosterName(account)}？仅改变此账号在 ${managementMachine || "账号管理服务"} 的停用状态。其他限制保留，不会自动查询、登录或发送。`
      : `停用 ${rosterName(account)}？此账号将从 ${managementMachine || "账号管理服务"} 的查询、登录和发送中排除，已有身份、登录态与配额记录保留。`)) return;
    if (action === "attribute-account-pause" && !window.confirm(`我已确认本次暂停仅属于 ${account.email} 的账号问题。\n暂停：${upstreamPause?.id}\n失败操作：${account?.operation?.id}\n\n将本次共享暂停归属到此账号，保留此账号的保护及其他限制，允许其他账号另行查询。这不证明认证、网络或服务已恢复，不发起任何请求。`)) return;
    if (action === "resume" && !window.confirm("我已核对此账号已记录的失败信息、账号状态及服务端要求，确认解除此账号的本地限制。\n\n这不证明上游已恢复；不会自动登录、查询或发送。额度限制和账号管理通道暂停仍保留。")) return;
    if (action === "release-rate-limit" && !window.confirm("仅解除此账号在本页的限流暂停，不会发送消息或查询配额。\n\n这不证明服务端限流已解除；请按服务端指引等待后再尝试。认证和额度限制仍会保留。")) return;
    if (action === "clear-quota-hold" && !window.confirm(`清除 ${rosterName(account)} 的本地额度限制标记？原拒绝记录会保留，当前额度仍未知。此操作不会查询配额或发送消息。`)) return;
    const release = action === "release-send-pause";
    const review = account?.send_recovery?.unconfirmed_turn === true;
    const warning = review ? "旧版无法区分失败与中断。请先核对原消息，确认已了解再次测试可能重复消耗额度。\n\n" : "";
    if (release && (account?.send_recovery?.action !== action
      || !window.confirm(`解除 ${rosterName(account)} 这次发送引起的共享暂停？\n\n${warning}${managementMachine || "账号管理服务"} 上其他账号的正常操作和符合条件的自动查询也可能恢复。\n\n本次操作不会发送消息、查询配额或续发批次。原失败记录、登录态和其他限制保留。重试需另行确认。`))) return;
    const upstream = ["refresh", "login"].includes(action);
    let approval = null;
    if (upstream) {
      try {
        if (action === "refresh") {
          const submitted = await refreshAccountQuota({account, request, requireDevice: actions.requireDevice,
            signal: controller.signal, expected: batch?.id ?? null, onApproved: () => {
              button.disabled = true;
              notice.textContent = "正在提交配额查询…";
            }});
          if (submitted && current()) await load();
          return;
        }
        const connection = await actions.requireDevice();
        const expected = batch?.id ?? null;
        approval = await previewEgress(request, account ? [account] : [], controller.signal, {
          connection, profile_ids: [id], approval_action: action, approval_expected: expected,
        });
        if (!approval) return;
        button.disabled = true;
        notice.textContent = action === "refresh" ? "正在提交配额查询…" : "正在提交登录操作…";
        await request(action, { id, connection, confirmation: approval, approval_expected: expected });
      } catch (error) {
        if (current() && error.name !== "AbortError") notice.textContent = error.message;
        return;
      }
      if (current()) await load();
      return;
    }
    button.disabled = true;
    notice.textContent = action === "forget-login" ? "正在清除本页保存的登录态…" : "正在提交操作…";
    try {
      const receipt = await request(action, { id, ...(["resume", "set-disabled", "attribute-account-pause"].includes(action) ? {operation_id: account?.operation?.id} : {}),
        ...(action === "set-disabled" ? {disabled: !account?.disabled} : {}),
        ...(action === "clear-quota-hold" ? {revision: account.quota_hold_revision} : {}),
        ...(release ? {binding: account.send_recovery, reviewed_unconfirmed: review} : {}),
        ...(action === "attribute-account-pause" ? {pause_id: upstreamPause?.id} : {}) });
      if (!current()) return;
      notice.textContent = action === "cancel" ? "正在取消；已发出的消息无法撤回。" : "";
      const reloaded = await load();
      if (!current()) return;
      if (!reloaded) {
        // The switch writes one profile. A failed list read must not turn
        // a valid acknowledgement into a success notice for the old value.
        if (action === "set-disabled" && receipt && identity(receipt) === identity(account)
            && Boolean(receipt.disabled) !== Boolean(account.disabled)
            && accounts.some(value => identity(value) === identity(receipt))) {
          const problem = notice.textContent || "列表未更新，请更新账号状态。";
          // Eligibility comes from the login roster, never from the toggle.
          accounts = accounts.map(value => identity(value) === identity(receipt)
            ? {...receipt, eligible:value.eligible} : value);
          if (receipt.disabled) selectedIds.delete(id);
          render();
          saveDraft();
          notice.textContent = accountToggleNotice(receipt) + " " + problem;
        }
        return;
      }
      if (action === "clear-quota-hold") notice.textContent = "已清除本地额度标记。原拒绝记录已保留，当前额度未知。需要时请另行刷新配额或确认发送。";
      if (release) {
        const updated = accounts.find(value => identity(value) === identity(account));
        notice.textContent = receipt?.released && !upstreamPause && updated?.send_recovery?.action === "retry-send"
          && updated.send_recovery.pause_id === account.send_recovery.pause_id
          ? "已解除本次暂停，原失败记录保留。尚未重试。"
          : "状态已更新，请核对当前账号限制和通道状态。";
        openAccount(id, true);
      }
      if (action === "resume") notice.textContent = "此账号的本地限制已解除，未发出上游请求。账号管理通道暂停和已记录的失败信息保留；后续操作需重新点击。";
      if (action === "set-disabled") {
        const updated = accounts.find(value => identity(value) === identity(account));
        notice.textContent = updated && Boolean(updated.disabled) !== Boolean(account.disabled)
          ? accountToggleNotice(updated) : "账号或启停状态已变化，请核对当前列表。";
      }
    } catch (error) {
      if (current() && release) await load();
      if (current() && error.name !== "AbortError") notice.textContent = error.message;
    } finally {
      if (current()) button.disabled = false;
    }
  }

  function button(label, action, account) {
    const variant = action === "start" ? " btn-primary" : action === "forget-login" ? " btn-danger" : "";
    const node = element("button", label, "btn" + variant);
    node.type = "button";
    node.dataset.readerState = `codex-account:${account.id}:${action}`;
    node.disabled = account.busy && action !== "cancel";
    node.addEventListener("click", () => perform(action, account.id, node));
    return node;
  }

  function appendLoginControls(container, account, primary = false) {
    const op = account.operation;
    const actionClass = primary ? "btn btn-primary" : "btn";
    if (op.browser_authorization_url) {
      const link = element("a", "打开 OpenAI 官方授权页", actionClass);
      link.href = op.browser_authorization_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      container.append(link, element("p", `请在原配对设备上用 ${account.email} 和原工作区完成登录。若浏览器仍在等待，请返回此账号核对当前出口。`, "quota-scope"));
    }
    if (op.browser_confirmation_required) {
      const confirm = element("button", "确认原设备出口并继续", actionClass);
      confirm.type = "button";
      confirm.addEventListener("click", async () => {
        confirm.disabled = true;
        try {
          const connection = await actions.requireDevice();
          const payload = {connection, profile_ids: [account.id], approval_action: "quota-browser-callback", approval_expected: op.id};
          const approval = await previewEgress(request, [account], controller.signal, payload);
          if (approval) {
            await request("confirm-browser-callback", {connection, id: account.id, approval_expected: op.id, confirmation: approval});
            await load();
          }
        } catch (error) {
          notice.textContent = error.message;
        } finally {
          confirm.disabled = false;
        }
      });
      container.append(element("p", "配对设备正在连接本次登录的官方回调。原出口确认已失效或暂时无法核实，请核对原设备的当前出口后继续。", "quota-scope"), confirm);
    }
    if (op.verification_url && op.user_code) {
      const box = element("div", undefined, "codex-authorization");
      const link = element("a", "打开 OpenAI 官方授权页", actionClass);
      link.href = op.verification_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      box.append(link, element("span", "设备码（不是邮箱验证码）："), element("code", op.user_code));
      container.append(box, element("p", op.recovery
        ? `请确认官方页面登录的是 ${account.email} 及原工作区。官方授权成功且新凭据身份核验通过后，将复验一次配额；有效读数保存并发布后才结清原任务和暂停。不发送消息。设备确认最多等待 10 分钟，另有有界的身份、配额与保存阶段；期间占用账号管理通道。`
        : `请确认官方页面登录的是 ${account.email}。授权成功后仅保存登录态，不自动发送或查询；最多等待 10 分钟。`, "quota-scope"));
      if (op.recovery) container.append(element("p", "后台认证与配额检查使用本次确认的出站设备；官方授权网页使用浏览器自己的网络。需要网页同出口时，请先核实浏览器路由。", "quota-scope"));
    }
  }

  function renderBatch() {
    renderAccountBatch({ accounts, batch, selectedIds, unavailable, busy: actions.busy, upstreamPause },
      { root, batchStart, batchNext, batchRetry, batchStatus, batchHelp, egressPreview, deviceConnect, blockedReason });
    renderPause();
  }

  function renderPause() {
    if (!current()) return;
    renderAccountPause(upstreamPause, sharedStatus, pauseControls, managementMachine, accounts);
    const panel = recoveryBody?.querySelector(".quota-recovery-panel");
    if (panel) {
      const selected = accounts.find(account => account.id === recoveryAccountId);
      panel.setRecoveryAccount?.(selected);
      const pauseKey = recoveryStatusKey(upstreamPause, selected);
      if (recoveryPauseId !== pauseKey) {
        recoveryPauseId = pauseKey;
        panel.refresh?.();
      }
    }
    const summary = recoveryHistory?.querySelector("summary");
    if (summary) summary.textContent = recoveryAccountId ? "查看此账号的登录修复" : upstreamPause ? "查看通道暂停与检查" : "查看最近恢复记录";
  }
  const recoveryHistory = root.querySelector("#codex-recovery-history");
  const recoveryBody = root.querySelector("#codex-recovery-body");
  let recoveryPauseId, recoveryAccountId = null;
  let recoveryOrigin = null;
  let recoveryBatchId = null;
  let recoverySend = null;
  function openRecovery(scroll = true, account = null, origin = null) {
    if (!recoveryBody) return;
    const listLink = origin?.listLink;
    const destinationChanged = recoveryOrigin?.listLink !== listLink;
    recoveryOrigin = origin;
    recoveryBatchId = quotaBatch?.id ?? null;
    const source = upstreamPause?.source;
    recoverySend = !account && source?.action === "send"
      ? {batchId: batch?.id, profile: source.profile_id, operation: source.operation_id} : null;
    let panel = recoveryBody.querySelector(".quota-recovery-panel");
    const selectedId = account?.id || null;
    if (panel && (selectedId !== recoveryAccountId || destinationChanged)) {
      panel.dispose?.();
      panel.remove();
      panel = null;
    }
    recoveryAccountId = selectedId;
    const pauseKey = recoveryStatusKey(upstreamPause, account);
    if (!panel) {
      panel = window.AgentMonitor.createRecoveryPanel?.("self", {
        returnToQuotaList: Boolean(listLink),
        ...(selectedId ? {profile: `monitor-${selectedId}`, pauseScope: "account", appendLoginControls} : {}),
        getConnection: () => actions.requireDevice(),
        quotaPauseRouteNote: pause => {
          const source = pause?.source;
          if (!source?.profile_id || !source.operation_id) return "";
          const account = accounts.find(item => item.id === source.profile_id);
          const op = [account?.last_failure, account?.operation].find(item => item?.id === source.operation_id);
          return quotaRouteNote(op?.diagnostics);
        },
        onSaved: () => load(), onContinue: async () => {
        if (listLink) {
          listLink.click();
          return;
        }
        const origin = recoveryOrigin;
        const batchId = recoveryBatchId;
        const send = recoverySend;
        const refreshed = await load();
        if (!current() || origin !== recoveryOrigin) return;
        if (!refreshed) return notice.textContent || "请先更新账号状态，再返回账号操作。";
        if (origin?.account) {
          const original = accounts.find(item => completeIdentity(item) && identity(item) === identity(origin.account));
          if (original && original.eligible !== false && openAccount(original.id, true)) return;
          return "原账号已移除或身份已变化，请在账号列表核对当前账号。";
        }
        if (send) {
          const item = batch?.items.find(row => row.profile_id === send.profile);
          const account = accounts.find(row => row.id === send.profile);
          const single = account?.send_retry_result;
          if (send.batchId && batch?.id === send.batchId && send.operation && single?.id === send.operation
              && single.retry_of?.operation_id === item?.operation?.id && single.retry_of?.batch_id === send.batchId) {
            if (single.quota_status !== "observed" || !["succeeded", "not_sent"].includes(single.message_status)) {
              return "单号测试的配额还未核实，请查看这个账号的详情。";
            }
            if (openAccount(account.id, true)) return;
            return "请在账号列表核对原单号测试记录。";
          }
          if (!send.batchId || batch?.id !== send.batchId || !send.operation || item?.operation?.id !== send.operation) {
            return "请在账号详情核对原发送结果，当前批次不能确认这次操作。";
          }
          if (!["succeeded", "not_sent"].includes(item.operation.message_status) || item.operation.quota_status !== "observed") {
            return "原发送记录尚未核实完成，请查看批次记录，勿重发。";
          }
          if (!batchRetry.hidden && !batchRetry.disabled) {
            batchRetry.scrollIntoView({block:"center"});
            batchRetry.focus({preventScroll:true});
          } else {
            operationHistory.open = true;
            root.querySelector("#codex-send-receipt")?.scrollIntoView({block:"center"});
          }
          return;
        }
        if ((quotaBatch?.id ?? null) !== batchId) return "配额查询批次已变化，请在「批次记录」中查看当前批次。";
        if (quotaBatch && (quotaRetry.hidden || quotaRetry.disabled)) {
          operationHistory.open = true;
          quotaStatus.scrollIntoView({block: "center"});
          quotaStatus.focus({preventScroll: true});
          return;
        }
        const next = quotaBatch ? quotaRetry
          : !batchRetry.hidden && !batchRetry.disabled ? batchRetry : batch ? batchNext : batchStart;
        next.scrollIntoView({block: "center"});
        if (!next.disabled) next.focus({preventScroll: true});
      }});
      if (panel) recoveryBody.appendChild(panel);
      recoveryPauseId = pauseKey;
    } else {
      recoveryPauseId = pauseKey;
      panel.refresh?.();
    }
    panel?.setRecoveryAccount?.(account);
    if (recoveryHistory) recoveryHistory.open = true;
    const summary = recoveryHistory?.querySelector("summary");
    if (summary) summary.textContent = selectedId ? "查看此账号的登录修复" : upstreamPause ? "查看通道暂停与检查" : "查看最近恢复记录";
    if (scroll) panel?.scrollIntoView({block: "nearest"});
  }
  pauseControls.pauseRecovery?.addEventListener("click", () => {
    const failed = failedSendAccount(accounts, upstreamPause);
    if (failed && openAccount(failed.id, true)) { saveDraft(); return; }
    // A shared check can involve another profile. Remember where to return,
    // without changing the target the server resolves for the shared pause.
    const open = Array.from(list.children).filter(card => !card.hidden && card.querySelector("details")?.open);
    const account = open.length === 1 && accounts.find(a => a.id === open[0].dataset.id);
    const source = upstreamPause?.source;
    const unsentBatch = source?.action === "send" && batch?.items.some(item =>
      item.profile_id === source.profile_id && item.operation?.id === source.operation_id
      && item.operation.message_status === "not_sent");
    openRecovery(true, null, account && !unsentBatch ? {account} : null);
  });
  recoveryHistory?.addEventListener("toggle", () => {
    if (recoveryHistory.open && recoveryBody && !recoveryBody.querySelector(".quota-recovery-panel")) openRecovery();
  });
  document.addEventListener("agent-monitor:recovery-state", load);
  document.addEventListener("agent-monitor:quota-rendered", renderPause);

  batchStart.addEventListener("click", () => actions.performBatch("batch-start"));
  batchNext.addEventListener("click", () => actions.performBatch("batch-start"));
  batchRetry.addEventListener("click", () => actions.performBatch("batch-retry"));
  egressPreview?.addEventListener("click", actions.preview);
  function selectable(account) { return account.eligible !== false && !account.disabled; }
  selectAll.addEventListener("change", () => {
    for (const account of accounts.filter(a => selectable(a) && matchesAccount(a))) {
      if (selectAll.checked) selectedIds.add(account.id); else selectedIds.delete(account.id);
    }
    render();
    saveDraft();
  });
  selectOnly?.addEventListener("click", () => {
    selectedIds = new Set(accounts.filter(a => selectable(a) && matchesAccount(a)).map(a => a.id));
    render();
    saveDraft();
  });
  selectNone.addEventListener("click", () => {
    selectedIds.clear();
    render();
    saveDraft();
  });
  refreshSelected?.addEventListener("click", () => refreshAllQuotas("refresh-selected"));
  quotaRetry?.addEventListener("click", () => refreshAllQuotas("refresh-retry"));

  function matchesAccount(account) {
    const query = (searchInput?.value || "").trim().toLowerCase();
    const state = stateFilter?.value || "all";
    const matchesState = state === "all" || state === "login" && accountNeedsLogin(account)
      || state === "enabled" && selectable(account) || state === "picked" && selectedIds.has(account.id)
      || state === "restricted" && (Boolean(account.account_quota_pause) || Object.keys(account.restrictions || {}).length > 0)
      || state === "busy" && account.busy || state === "disabled" && account.disabled;
    return matchesState && (`${account.email} ${account.account_id || ""}`.toLowerCase().includes(query)
      || (workspaces.get(account.account_id) || "").toLowerCase().includes(query));
  }
  function updateRoster(rows, items) {
    // Leave focused controls in place when polling the same selection or receipt.
    const key = JSON.stringify(items.map(item => [item.querySelector("button")?.dataset.profile,
      ...Array.from(item.children, child => child.textContent)]));
    if (rows.rosterKey === key) return;
    const focused = rows.contains?.(document.activeElement) && document.activeElement.dataset.profile;
    rows.replaceChildren(...items);
    rows.rosterKey = key;
    if (focused) Array.from(rows.querySelectorAll("button")).find(n => n.dataset.profile === focused)?.focus({preventScroll:true});
  }
  const returnSelection = root.querySelector("#codex-return-selection");
  let selectionAbove = false;
  const selectionObserver = returnSelection && window.IntersectionObserver && new window.IntersectionObserver(([entry]) => {
    selectionAbove = entry.boundingClientRect.bottom < 0;
    returnSelection.hidden = !selectionAbove || !selectedIds.size;
  });
  selectionObserver?.observe(root.querySelector("#account-query"));
  returnSelection?.addEventListener("click", () => {
    const review = root.querySelector("#codex-selection-review");
    review.open = true;
    review.querySelector("summary").focus({preventScroll:true});
    root.querySelector("#account-query").scrollIntoView({block:"start"});
  });
  function renderSelection() {
    const review = root.querySelector("#codex-selection-review");
    if (!review) return;
    review.hidden = !selectedIds.size;
    const roster = root.querySelector("#codex-selection-list");
    const items = accounts.filter(account => selectedIds.has(account.id)).map(account => {
      const name = rosterName(account);
      const notes = [];
      if (!matchesAccount(account)) notes.push("筛选外");
      if (accountSendBlocked(account)) notes.push("发送受限");
      if (accountRefreshBlocked(account)) notes.push("不参与配额查询");
      const row = element("li");
      const remove = element("button", "移出选择", "btn");
      remove.type = "button";
      remove.dataset.profile = account.id;
      remove.setAttribute("aria-label", `移出选择 ${name}`);
      remove.addEventListener("click", () => {
        const position = Array.from(roster.children).indexOf(row);
        selectedIds.delete(account.id);
        render();
        saveDraft();
        const next = roster.children[position] || roster.children[position - 1];
        (next?.querySelector("button") || (selectAll.disabled ? searchInput : selectAll)).focus();
      });
      row.append(element("span", name));
      if (notes.length) row.append(element("span", notes.join(" · "), "account-check"));
      row.append(remove);
      return row;
    });
    updateRoster(roster, items);
  }

  function filterAccounts() {
    let visible = 0, selectedOutside = 0;
    let selectableCount = 0;
    const byId = new Map(accounts.map(account => [account.id, account]));
    for (const card of list.children) {
      const account = byId.get(card.dataset.id);
      if (!account) continue;
      card.hidden = !matchesAccount(account);
      if (card.hidden && selectedIds.has(account.id)) selectedOutside++;
      if (!card.hidden) visible++;
      if (!card.hidden && selectable(account)) selectableCount++;
    }
    const eligible = accounts.filter(selectable);
    const selectedHere = selectedIds.size - selectedOutside;
    selectAll.disabled = !selectableCount;
    selectAll.checked = selectableCount > 0 && selectedHere === selectableCount;
    selectAll.indeterminate = selectedHere > 0 && !selectAll.checked;
    selectNone.hidden = !selectedIds.size;
    if (selectOnly) selectOnly.hidden = !selectedOutside || !selectableCount;
    const columns = root.querySelector("#codex-account-columns");
    if (columns) columns.hidden = !visible;
    const selectableLabel = root.querySelector("#codex-selectable");
    if (selectableLabel) selectableLabel.textContent = `账号 · 可选 ${selectableCount}`;
    const selection = root.querySelector("#codex-selection-count");
    if (selection) selection.textContent = selectedIds.size
      ? `已选 ${selectedIds.size} / ${eligible.length}${selectedOutside ? `（筛选外 ${selectedOutside} 个）` : ""}` : "未选账号";
    if (returnSelection) {
      returnSelection.textContent = `核对并操作已选 ${selectedIds.size} 个账号${selectedOutside ? "（筛选外 " + selectedOutside + " 个）" : ""} ↑`;
      returnSelection.hidden = !selectionAbove || !selectedIds.size;
    }
    renderSelection();
    const count = root.querySelector("#codex-account-count");
    if (count) count.textContent = visible === accounts.length
      ? `${accounts.filter(a => !a.disabled).length} / ${accounts.length} 启用` : `匹配 ${visible} / ${accounts.length} 个账号`;
    const clear = root.querySelector("#codex-clear-filters");
    if (clear) clear.hidden = !searchInput?.value && (!stateFilter || stateFilter.value === "all");
    const empty = root.querySelector("#codex-account-empty");
    if (empty) empty.hidden = visible > 0 || !accounts.length;
  }
  root.querySelector("#codex-clear-filters")?.addEventListener("click", () => {
    searchInput.value = "";
    stateFilter.value = "all";
    filterAccounts();
    saveDraft();
    searchInput.focus();
  });
  searchInput?.addEventListener("input", () => { filterAccounts(); saveDraft(); });
  stateFilter?.addEventListener("change", () => { filterAccounts(); saveDraft(); });
  if (openBatchQuery) {
    root.querySelector("#account-query")?.scrollIntoView({block: "nearest"});
  }

  function render() {
    root.updateDirectory?.(accounts.map(a => ({id:"codex",label:"Codex",machine:managementMachine,
      name:rosterName(a) || a.id,profile:a.id,search:a.account_id})));
    renderBatch();
    updateRefreshAllButton();
    const quotaHelp = root.querySelector("#codex-quota-help");
    if (quotaHelp) quotaHelp.hidden = !accounts.some(account => account.restrictions?.quota);
    const warnings = root.querySelector("#codex-account-unavailable");
    if (warnings) {
      warnings.replaceChildren(...unavailable.map((account) => element("p", `未纳入发送：${account.account_id}。${account.detail}`)));
    }
    // Keep existing cards and authorization links in place while polling:
    // rebuilding a focused link every second interrupts keyboard/copy use.
    const existing = new Map(Array.from(list.children).map((node) => [node.dataset.id, node]));
    if (!accounts.length) {
      list.replaceChildren(element("p", "尚无可操作账号；来源机器登录 Codex 并同步账号记录后会自动出现。", "quota-scope"));
      filterAccounts();
      return;
    }
    const priority = (account) => account.operation?.stage === "login" ? 0 : account.busy ? 1 : 2;
    const ordered = [...accounts].sort((a, b) => priority(a) - priority(b));
    const unsent = batch?.items.filter(item => !item.operation || item.operation.message_status === "not_sent").length || 0;
    for (const [index, account] of ordered.entries()) {
      const workspaceLabel = workspaces.get(account.account_id) || "工作区未知";
      const batchItem = batch?.items.find((item) => item.profile_id === account.id);
      const ownReading = operationReading(account);
      const display = window.AgentMonitor.accountCardQuota(account, overviewQuotaRows);
      if (overviewReadFailed) display.note = overviewQuotaRows
        ? [display.note, "本次未能更新总览记录"].filter(Boolean).join(" · ")
        : "总览读取失败，可更新账号状态重试";
      const latestReading = display.reading;
      const resetLabel = window.AgentMonitor.formatQuotaReset?.(latestReading?.seven_day_resets_at);
      const fiveHourReset = window.AgentMonitor.formatQuotaReset?.(latestReading?.five_hour_resets_at);
      const expired = expiredQuotaWindows(latestReading);
      const currentWindow = [latestReading?.five_hour_resets_at, latestReading?.seven_day_resets_at,
        ...(latestReading?.additional_windows || []).map(w => w.resets_at)]
        .some(reset => window.AgentMonitor.quotaResetState(reset, Date.now()) === "future");
      const signature = JSON.stringify([account, workspaceLabel, batch?.id, batchItem, display, resetLabel, fiveHourReset, expired,
        expiredQuotaHold(account), actions.busy, upstreamPause, accounts.some(a => a.busy),
        batchItem?.operation?.message_status === "failed" || batchItem?.operation?.message_status === "unknown" ? unsent : null]);
      const old = existing.get(account.id);
      existing.delete(account.id);
      if (old?.dataset.signature === signature) {
        const checkbox = old.querySelector("input");
        if (checkbox) checkbox.checked = selectedIds.has(account.id);
        if (list.children[index] !== old) list.insertBefore(old, list.children[index] || null);
        continue;
      }
      const card = element("article", undefined, "codex-account-card");
      card.dataset.id = account.id;
      card.dataset.signature = signature;
      const op = account.operation;
      const loginRequired = accountNeedsLogin(account);
      const label = element("label", undefined, "codex-select-account");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.disabled = !selectable(account);
      checkbox.checked = selectedIds.has(account.id);
      checkbox.dataset.readerState = `codex-account:${account.id}:select`;
      checkbox.setAttribute("aria-label", `选择 ${account.email}（${account.account_id || "工作区未知"}）`);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) selectedIds.add(account.id); else selectedIds.delete(account.id);
        renderBatch();
        updateRefreshAllButton();
        filterAccounts();
        saveDraft();
      });
      label.append(checkbox);
      card.append(label);

      const details = element("details", undefined, "note-disclosure");
      details.id = `codex-profile-${account.id}`;
      const heading = element("summary", undefined, "codex-account-heading");
      const name = element("span", account.email, "account-name");
      const workspace = element("span", workspaceLabel, "codex-workspace");
      const result = element("span", undefined, "account-last-result");
      const flags = element("span", undefined, "account-flags");
      heading.append(name, workspace, result);
      details.append(heading);
      const detailBody = element("div", undefined, "disclosure-body");
      const currentDetail = element("section", undefined, "account-detail-section");
      const quotaDetail = element("section", undefined, "account-detail-section");
      const historyDetail = element("section", undefined, "account-detail-section");
      const technicalDetail = element("section", undefined, "account-detail-section");
      const managementDetail = element("section", undefined, "account-detail-section");

      if ((!targetParams.has("agent") || targetParams.get("agent") === "codex") && targetParams.get("profile") === account.id) {
        card.dataset.located = "true";
        flags.append(element("span", "当前账号", "status-pill info"));
      }
      if (account.eligible === false) flags.append(element("span", "已移出登录记录", "status-pill warn"));
      if (account.disabled) {
        flags.append(element("span", "已停用", "status-pill bad"));
        currentDetail.append(element("p", "已跳过查询、登录和发送，历史记录保留。", "quota-scope"));
      }
      if (account.busy) {
        flags.append(element("span", STAGES[op?.stage] || "操作中", "status-pill info"));
      } else if (op?.refresh_only && op.stage === "failed") {
        const message = op.failure?.category === "locallyPaused" ? "配额查询未执行" : "配额查询失败";
        flags.append(element("span", message, "status-pill bad"));
      } else if (op?.refresh_only && ["cancelled", "interrupted"].includes(op.stage)) {
        flags.append(element("span", "配额查询未完成", "status-pill warn"));
      } else if (op?.stage === "partial") {
        flags.append(element("span", "配额待确认", "status-pill warn"));
      } else if (op?.login_only && op.stage === "failed") {
        flags.append(element("span", "登录失败", "status-pill bad"));
      }
      const restrictionDetails = account.restriction_messages
        ? Object.entries(account.restriction_messages).map(([key, detail]) => key === "quota" ? quotaHoldMessage(account, upstreamPause) : detail)
        : account.restriction_details || [];
      for (const detail of restrictionDetails) currentDetail.append(element("p", detail, "quota-scope"));
      if (loginRequired && !account.has_credentials) currentDetail.append(element("p", "登录态：需要官方授权", "quota-scope"));
      if (account.account_quota_pause) {
        flags.append(element("span", "此账号配额查询已暂停", "status-pill warn"));
      } else if (!account.busy && loginRequired) {
        flags.append(element("span", account.has_credentials ? "需要重新登录" : "需要登录", "status-pill warn"));
      } else if (account.restrictions?.authentication || op?.failure?.category === "needsReauth") {
        flags.append(element("span", op?.failure?.stage === "sending" ? "发送认证被拒绝" : "配额认证被拒绝", "status-pill warn"));
      } else if ((account.quota_query_allowed === false && !account.disabled) || Object.keys(account.restrictions || {}).some(k => k !== "quota")) {
        flags.append(element("span", "账号有限制", "status-pill warn"));
      }
      if (account.restrictions?.quota) {
        const hold = expiredQuotaHold(account) ? "发送前复查" : "发送受限";
        flags.append(element("span", hold, "status-pill warn"));
        const next = upstreamPause ? "请先查看本页的通道暂停与检查。"
          : accountRefreshBlocked(account) ? "请先处理此账号的其他限制，再刷新配额。"
          : "请点击「刷新配额」检查是否恢复，确认可用后再发送。";
        currentDetail.append(element("p", expiredQuotaHold(account) && !upstreamPause && !accountRefreshBlocked(account)
          ? "上次配额窗口已过，可发起发送。发送前将查询当前配额，确认可用后发送。"
          : `${expired.length && !currentWindow ? "上次配额窗口已过，当前额度待复查。" : "此前额度受限，发送已暂停。"}${next}`, "quota-scope account-send-guidance"));
      }
      const clearance = account.quota_clearance;
      const permissionUnknown = clearance?.needs_recheck && !account.restrictions?.quota;
      if (clearance) {
        const evidence = clearance.reading;
        const reason = evidence && window.AgentMonitor.quotaLimitReason(evidence);
        historyDetail.append(element("p", `已于 ${timestamp(clearance.at)} 清除本地额度标记。原限制：${reason || clearance.hold?.category || "额度受限"} · ${timestamp(clearance.hold?.created_at)}。`, "quota-scope"));
      }
      if (permissionUnknown) {
        flags.append(element("span", "当前额度未知", "status-pill warn"));
        currentDetail.append(element("p", "本地标记已清除。可单独刷新配额；如选择发送，将先检查当前额度，得到明确许可后才发送。", "quota-scope"));
      }
      if (flags.children.length) name.append(flags);
      if (op?.failure?.category === "locallyPaused" && op.failure.stage === "queued" && !op.refresh_only && !op.login_only && op.message_status === "not_sent") {
        currentDetail.append(element("p", "本次未发送，被已有的本地限制拦截，未查询新配额。", "quota-scope"));
      }
      // A quota read can replace the current operation. Only the latest send
      // manifest identifies members that can continue from this batch.
      const retry = account.send_retry_result;
      const last = retry || (batchItem ? batchItem.operation : op && !op.refresh_only && !op.login_only ? op : account.batch_result);
      const guidance = (!batch || batchItem) && sendGuidance(account, last, upstreamPause, unsent, batchItem?.operation);
      if (guidance) currentDetail.prepend(element("p", guidance, "account-send-guidance"));
      const sending = account.busy && op && !op.refresh_only && !op.login_only;
      if (batchItem || last) {
        const status = last ? last.message_status || "unknown" : "not_sent";
        const outcome = sending && status !== "succeeded" ? ""
          : status === "succeeded" ? "已发送" : status === "failed" ? "发送失败"
          : status !== "not_sent" ? "结果未知" : pendingSend(batchItem, account) ? "未发送 · 待续" : "未发送";
        const historical = batch && !batchItem;
        if (outcome && !(account.disabled && status === "not_sent")) {
          const earlier = status === "succeeded" ? "此前已发" : `此前 · ${outcome}`;
          const currentLabel = retry && status === "succeeded" && retry.stage === "succeeded" ? "重试成功"
            : retry && status === "failed" ? "重试失败" : outcome;
          result.append(element("span", historical ? earlier : currentLabel, "account-outcome"));
        }
        result.dataset.outcome = historical && status === "succeeded" ? "earlier" : status;
        if (last) {
          const title = retry ? "最近单号测试" : batchItem ? "上批发送" : "最近发送";
          const label = status === "failed" ? "发送失败" : status === "unknown" ? "结果未知" : MESSAGE_STATUS[status];
          historyDetail.append(element("p", `${title} · ${label || "结果未知"} · 开始于 ${timestamp(last.started_at)}`, "quota-scope"));
          if (retry && batchItem?.operation) {
            historyDetail.append(element("p", `原批次 · 发送失败 · 开始于 ${timestamp(batchItem.operation.started_at)}`, "quota-scope"));
            appendTurnDetails(historyDetail, batchItem.operation);
          }
          if (last.id !== op?.id) appendTurnDetails(technicalDetail, last);
        }
      }
      if ((op?.refresh_only || op?.login_only) && op.stage === "succeeded") {
        historyDetail.append(element("p", `最近${op.login_only ? "登录" : "配额查询"}：已完成 · 开始于 ${timestamp(op.started_at)}`, "quota-scope"));
      }
      const retained = account.batch_result;
      if (retained && retained !== last && retained.batch_id !== batch?.id) {
        const result = preflightRestored(retained)
          ? `${timestamp(retained.after.observed_at)} 已补查发送前配额，当时没有发送消息`
          : MESSAGE_STATUS[retained.message_status] || "状态未知";
        historyDetail.append(element("p", `保留的批次结果：${result} · 开始于 ${timestamp(retained.started_at)}`, "quota-scope"));
      }
      const shownMessageIds = new Set([op?.id]);
      for (const batchMessage of [retained, batchItem?.operation]) {
        if (batchMessage?.message && !shownMessageIds.has(batchMessage.id)) {
          historyDetail.append(element("p", `保留的批次消息：${batchMessage.message}`, "quota-scope"));
          shownMessageIds.add(batchMessage.id);
        }
      }
      if (op) {
        const operationDetail = op.stage === "succeeded" ? historyDetail : currentDetail;
        if (op.stage === "succeeded" && !op.refresh_only && op.detail) historyDetail.append(element("p", op.detail, "quota-scope"));
        const explained = guidance && last?.id === op.id && ["failed", "unknown"].includes(op.message_status);
        if (!explained && op.stage !== "succeeded" && !(account.restriction_details || []).includes(op.detail)) currentDetail.append(element("p", `最近${op.login_only ? "登录" : op.refresh_only ? "配额查询" : "发送操作"} · 开始于 ${timestamp(op.started_at)} · ${op.detail || sendResultLabel(op)}`));
        if (!explained && !op.refresh_only && !op.login_only && !sending && op.stage !== "succeeded") operationDetail.append(element("p", `消息结果：${MESSAGE_STATUS[op.message_status] || "结果未知"}`, "quota-scope"));
        if (op.message) (explained ? historyDetail : operationDetail).append(element("p", `本次抽取的消息：${op.message}`, "quota-scope"));
        appendTurnDetails(technicalDetail, op);
        if (op.failure) technicalDetail.append(element("p", `停止阶段：${STAGES[op.failure.stage] || op.failure.stage} · 错误类别：${op.failure.category}${op.failure.http_status ? " · HTTP " + op.failure.http_status : ""}`, "quota-scope"));
        const diag = op.recovery_pause_id && op.stage === "succeeded" ? null : op.diagnostics;
        appendRpcFailure(technicalDetail, diag);
        if (diag?.login_completion) technicalDetail.append(element("p", `官方授权完成回执未成功：${diag.login_completion.detail || "未提供详细原因"}。回执失败可能已保存凭据；本次未继续查询配额，不自动重新申请设备码。`, "quota-scope"));
        if (diag?.local_commit) technicalDetail.append(element("p", `本地配额保存或发布未完成：${diag.local_commit.error_type || "原因未确认"}。保留暂停及已有候选结果，不要重复授权。`, "quota-scope"));
        if (op.candidate_quota && op.stage !== "succeeded") technicalDetail.append(element("p", `配额复验候选观测：${timestamp(op.candidate_quota.observed_at)}；尚未完成有效窗口核验、保存和结清，不作为恢复成功。`, "quota-scope"));
        if (diag?.last_request) technicalDetail.append(element("p", `最后请求：${diag.last_request} · ${timestamp(diag.last_request_at)}`, "quota-scope"));
        if (diag?.last_event) technicalDetail.append(element("p", `最后进度：${diag.last_event} · ${timestamp(diag.last_event_at)}`, "quota-scope"));
        if (diag?.thread_id) technicalDetail.append(element("p", `Thread：${diag.thread_id}${diag.turn_id ? " · Turn：" + diag.turn_id : ""}`, "quota-scope"));
        if (diag?.interrupt) technicalDetail.append(element("p", `超时中止：${diag.interrupt === "acknowledged" ? "CLI 已确认" : "未取得确认"}；不代表消息未消耗额度。`, "quota-scope"));
        if (op.stage === "login") appendLoginControls(card, account);
        if (ownReading && (!latestReading || ["observed_at", "five_hour_used_pct", "seven_day_used_pct",
            "five_hour_resets_at", "seven_day_resets_at"].some(key => ownReading[key] !== latestReading[key]))) {
          historyDetail.append(element("p", `本次操作的最近观测：${timestamp(ownReading.observed_at)} · 已用 ${usageSummary(ownReading)}`, "quota-scope"));
        }
        if (op.before?.seven_day_resets_at != null) historyDetail.append(element("p", `${op.refresh_only ? "查询前" : "发送前"}的重置时间：${timestamp(op.before.seven_day_resets_at, true)}`, "quota-scope"));
      }
      const failureExplanation = quotaFailureExplanation(account, upstreamPause, accounts);
      if (failureExplanation) currentDetail.append(element("p", failureExplanation, "quota-scope"));
      const quota = element("div", undefined, "account-balance");
      const summary = element("p", undefined, "quota-scope account-quota-summary");
      const balance = used => window.AgentMonitor.quotaUsage(used).known ? window.AgentMonitor.quotaHeadroom(used).label : "未知";
      if (latestReading) {
        summary.append(element("span", permissionUnknown || (expired.length && !currentWindow) ? "上次余量" : "余量"),
          element("span", " · 5 小时 " + balance(latestReading.five_hour_used_pct), "account-five-hour"),
          element("span", " · 7 天 " + balance(latestReading.seven_day_used_pct)));
        for (const w of latestReading.additional_windows || []) {
          summary.append(element("span", " · " + window.AgentMonitor.quotaDuration(w.minutes) + " " + balance(w.used_pct)));
        }
      } else summary.textContent = "配额未知：尚无观测";
      quota.append(summary);
      if (!account.disabled && !permissionUnknown && display.assessment && latestReading) quota.append(element("p", display.assessment, "quota-scope quota-assessment"));
      if (latestReading) {
        quota.append(element("p", [`观测于 ${timestamp(latestReading.observed_at)}`, display.source, display.machine, display.note,
          expired.length ? expired.join("、") + "窗口已过期，读数待更新" : ""].filter(Boolean).join(" · "), "quota-scope"));
        const reading = element("dl", undefined, "codex-account-reading");
        for (const [label, reset, relative] of [
          ["5 小时", latestReading.five_hour_resets_at, fiveHourReset],
          ["7 天", latestReading.seven_day_resets_at, resetLabel],
          ...(latestReading.additional_windows || []).map(w =>
            [window.AgentMonitor.quotaDuration(w.minutes), w.resets_at, window.AgentMonitor.formatQuotaReset?.(w.resets_at)]),
        ]) {
          const exact = reset == null ? "重置时间未知" : timestamp(reset, true);
          reading.append(element("dt", label), element("dd", reset != null && relative ? `${relative} · ${exact}` : exact));
        }
        quotaDetail.append(reading);
        if (latestReading.seven_day_resets_at != null && latestReading.seven_day_resets_at * 1000 <= Date.now()) quotaDetail.append(element("p", `这份重置时间已过去，不代表额度已恢复。${upstreamPause ? "请先查看本页的通道暂停与检查。" : accountRefreshBlocked(account) ? "请先处理此账号的其他限制。" : "请刷新配额获取当前读数。"}`, "quota-scope"));
      } else if (display.note) {
        quota.append(element("p", display.note, "quota-scope"));
      }
      quotaDetail.prepend(quota);
      const controls = element("div", undefined, "codex-account-controls");
      if (account.account_quota_pause) {
        currentDetail.append(element("p", accountQuotaPauseGuidance(account), "quota-scope account-quota-pause-guidance"));
        const repair = button("恢复此账号的额度查询", "repair-login", account);
        repair.disabled = false;
        controls.append(repair);
      }
      if (account.send_recovery?.action === "release-send-pause") {
        controls.append(button("解除本次暂停", "release-send-pause", account));
      } else if (account.eligible !== false) {
        // A temporary check or independent restriction must never turn a
        // retry into the ordinary single-card action that replaces the batch.
        const retryReady = account.send_recovery?.action === "retry-send";
        const retryOne = retryReady || (batchItem?.operation?.message_status === "failed"
          && retry?.message_status !== "succeeded");
        const send = element("button", retryOne ? "仅重试此账号" : "发送一条消息", "btn");
        send.type = "button";
        send.dataset.readerState = `codex-account:${account.id}:send`;
        send.disabled = (retryOne && !retryReady) || actions.busy || accounts.some(a => a.busy)
          || Boolean(upstreamPause) || accountSendBlocked(account);
        send.addEventListener("click", () => actions.performBatch(retryOne ? "retry-send" : "batch-start", [account.id]));
        controls.append(send);
      }
      const refresh = button("刷新配额", "refresh", account);
      const restrictions = account.restrictions || {};
      refresh.disabled ||= accountRefreshBlocked(account) || Boolean(upstreamPause) || Boolean(account.account_quota_pause);
      controls.append(refresh);
      if (restrictions.quota && account.quota_hold_revision) {
        controls.append(button("清除本地额度标记", "clear-quota-hold", account));
      }
      if (loginRequired && !account.disabled) {
        const login = button("单独登录", "login", account);
        login.disabled ||= Boolean(upstreamPause || account.account_quota_pause || restrictions.authentication || restrictions.unknown || restrictions.rate_limit || restrictions.login_rate_limit);
        controls.append(login);
      }
      if (restrictions.authentication || restrictions.unknown || restrictions.rate_limit || restrictions.login_rate_limit) controls.append(button("核对后解除此账号限制", "resume", account));
      if (account.last_failure && (account.last_failure.id !== op?.id || op?.recovery_pause_id)) {
        historyDetail.append(element("p", `历史失败摘要（非当前状态，${timestamp(account.last_failure.started_at)}）：${account.last_failure.detail}`, "quota-scope"));
        // A successful retry replaces the previous retry slot. Its failed
        // predecessor can now be available only in the history record.
        if (![op, last, batchItem?.operation].some(shown => shown?.id === account.last_failure.id)) {
          appendTurnDetails(historyDetail, account.last_failure);
        }
        appendRpcFailure(historyDetail, account.last_failure.diagnostics, "历史请求错误");
        if (account.last_failure.diagnostics?.login_completion) historyDetail.append(element("p", `历史官方授权完成回执：${account.last_failure.diagnostics.login_completion.detail || "未提供详细原因"}。回执失败不证明未保存凭据。`, "quota-scope"));
      }
      if (account.busy) controls.append(button("取消操作", "cancel", account));
      else if (account.has_credentials || restrictions.authentication) {
        const maintenance = element("div", undefined, "codex-account-controls");
        const forget = button("清除本页登录态", "forget-login", account);
        if (account.account_quota_pause) {
          forget.disabled = true;
          maintenance.append(element("p", "此账号的配额暂停尚未结清；先恢复此账号的额度查询并完成复验，再清除登录态。", "quota-scope"));
        }
        maintenance.append(forget);
        managementDetail.append(maintenance);
      }
      if (canAttributePause(account, upstreamPause)) {
        controls.append(button("确认仅此账号异常，解除本次通道暂停", "attribute-account-pause", account));
      }
      if (account.account_id && workspaceLabel !== account.account_id) {
        workspace.title = account.account_id;
        detailBody.append(element("p", "工作区 " + account.account_id, "quota-scope"));
      }
      detailBody.append(controls);
      for (const [section, label, disclosure] of [
        [currentDetail, "当前状态与操作"], [quotaDetail, "配额重置时间与观测依据"], [managementDetail, "账号维护"],
        [historyDetail, "历史记录", "history"], [technicalDetail, "技术诊断", "diagnostics"],
      ]) {
        if (!section.children.length) continue;
        if (disclosure) {
          const group = element("details", undefined, "note-disclosure");
          group.dataset.section = disclosure;
          group.id = `${details.id}-${disclosure}`;
          group.open = Boolean(old?.querySelector(`details[data-section="${disclosure}"]`)?.open);
          group.append(element("summary", label), section);
          detailBody.append(group);
        } else {
          section.prepend(element("h4", label));
          detailBody.append(section);
        }
      }
      details.open = Boolean(old?.querySelector("details")?.open);
      const footer = element("div", undefined, "codex-account-footer");
      const toggle = button("", "set-disabled", account);
      toggle.setAttribute("role", "switch");
      toggle.setAttribute("aria-checked", String(!account.disabled));
      toggle.setAttribute("aria-label", `启用 ${account.email}（${account.account_id || "工作区未知"}）`);
      footer.append(toggle);
      details.append(detailBody);
      card.append(details, footer);
      const focused = old?.contains?.(document.activeElement) ? document.activeElement : null;
      if (old) old.replaceWith(card); else list.append(card);
      if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null);
      if (focused) {
        const key = focused.dataset.readerState;
        const target = key && Array.from(card.querySelectorAll("[data-reader-state]")).find(node => node.dataset.readerState === key);
        (target && !target.disabled ? target : heading).focus({preventScroll:true});
      }
    }
    for (const node of existing.values()) node.remove();
    filterAccounts();
  }

  function openAccount(id, preserveVisibleFilters = false) {
    const card = Array.from(list.children).find(node => node.dataset.id === id);
    if (!current() || !card) return false;
    if (!preserveVisibleFilters || card.hidden) {
      if (searchInput) searchInput.value = "";
      if (stateFilter) stateFilter.value = "all";
      filterAccounts();
    }
    root.open = true;
    const details = card.querySelector("details");
    if (details) details.open = true;
    card.tabIndex = -1;
    card.scrollIntoView({ block: "start" });
    card.focus({ preventScroll: true });
    return true;
  }
  document.querySelector('#accounts-reload')?.addEventListener('click', load);
  const back = document.querySelector('#accounts-return');
  const rawBack = new URLSearchParams(window.location?.search || "").get('return');
  if (back && rawBack) {
    try {
      const url = new URL(rawBack, location.origin);
      const names = {'/': '配额列表', '/explore': '透视', '/sessions': '会话', '/collection': '采集与诊断'};
      if (url.origin === location.origin && names[url.pathname]) {
        back.href = url.pathname + url.search + url.hash;
        back.textContent = `返回${names[url.pathname]}`;
      }
    } catch (_) {}
  }
  if (window.location?.pathname !== '/accounts') window.AgentMonitor.openCodexAccount = openAccount;
  function visibility() { if (!document.hidden) load(); }
  document.addEventListener("visibilitychange", visibility);
  root.addEventListener("toggle", () => { if (root.open) load(); });
  window.AgentMonitor.onPageCleanup(() => {
    clearTimeout(timer);
    selectionObserver?.disconnect();
    sharedRead?.abort();
    controller.abort();
    if (window.AgentMonitor.openCodexAccount === openAccount) delete window.AgentMonitor.openCodexAccount;
    document.removeEventListener("visibilitychange", visibility);
    document.removeEventListener("agent-monitor:quota-rendered", renderPause);
    document.removeEventListener("agent-monitor:recovery-state", load);
  });
  if (autoLoad) {
    load();
    window.AgentMonitor.pageInterval(load, 30000);
  }
  return { load, update };
}

// Actions capture their submission snapshot before awaiting device/egress confirmation.
export function createAccountActions(dependencies) {
  const { getAccounts, getBatch, getSelectedIds, current, render, load,
    requireDevice, request, controller, notice, previewEgress, showCancelledSend } = dependencies;
  let submittingBatch = false;
  async function performBatch(action, ids) {
    if (submittingBatch) return;
    // Confirmation and submission must refer to the same members and CAS.
    const retryOne = action === "retry-send";
    const single = retryOne && ids?.length === 1 && getAccounts().find(account => account.id === ids[0]);
    if (retryOne && single?.send_recovery?.action !== action) {
      notice.textContent = "账号状态已变化，请更新后重新核对失败记录。";
      return;
    }
    const expected = getBatch()?.id ?? null;
    const payload = retryOne
      ? { id: single.id, approval_action: action, approval_expected: single.send_recovery }
      : action === "batch-start"
      ? { expected_batch_id: expected, profile_ids: ids || [...getSelectedIds()], approval_action: action, approval_expected: expected }
      : { batch_id: expected, approval_action: action, approval_expected: expected };
    const targets = retryOne ? [single] : action === "batch-start"
      ? getAccounts().filter(a => payload.profile_ids.includes(a.id))
      : getAccounts().filter(a => {
        const item = getBatch()?.items?.find(row => row.profile_id === a.id);
        return pendingSend(item, a);
      });
    if (!targets.length) {
      notice.textContent = action === "batch-retry" ? "当前没有可继续发送的账号。" : "请先选择要发送的账号。";
      return;
    }
    submittingBatch = true;
    render();
    let failure = "";
    let submitted = false;
    let cancelled = false;
    try {
      payload.connection = await requireDevice();
      if (action === "batch-start" || action === "batch-retry" || retryOne) {
        payload.profile_ids = targets.map(account => account.id);
        payload.confirmation = await previewEgress(request, targets, controller.signal, payload);
        if (!payload.confirmation) {
          cancelled = !controller.signal.aborted;
          return;
        }
      }
      if (!current()) return;
      notice.textContent = retryOne ? "正在提交单号重试…" : "正在提交批次…";
      submitted = true;
      await request(action, payload);
      if (current()) notice.textContent = "";
    } catch (error) {
      if (current() && error.name !== "AbortError") failure = error.message + (submitted
        ? retryOne ? " 请核对该账号最近一次测试结果，不要重复提交。" : " 刷新会保留已接收的批次，请先查看结果。"
        : "");
    } finally {
      submittingBatch = false;
      if (current()) await load();
      if (current() && failure) notice.textContent = failure;
      if (current() && cancelled) showCancelledSend?.(action, ids);
    }
  }

  async function connect() {
    if (submittingBatch) return;
    submittingBatch = true;
    render();
    try { await requireDevice(); }
    catch (error) { if (current() && error.name !== "AbortError") notice.textContent = error.message; }
    finally { submittingBatch = false; if (current()) render(); }
  }

  async function preview() {
    if (submittingBatch) return;
    submittingBatch = true;
    render();
    try {
      const connection = await requireDevice();
      await previewEgress(request, null, controller.signal, { connection });
    }
    catch (error) {
      if (current() && error.name !== "AbortError") notice.textContent = error.message;
    }
    finally { submittingBatch = false; if (current()) render(); }
  }
  return { performBatch, preview, connect, requireDevice, get busy() { return submittingBatch; } };
}

export function operationReading(account) {
  return window.AgentMonitor.latestCodexQuotaReading?.({operation: account.operation}) || account.operation?.after;
}

function canAttributePause(account, upstreamPause) {
  const op = account.operation;
  return (account.disabled || ["token_expired", "token_revoked"].includes(op?.diagnostics?.rpc_failure?.upstream_code)
    && op.diagnostics.rpc_failure.http_status === 401 && op.diagnostics.rpc_failure.stage === "quota_read"
    && op.diagnostics.rpc_failure.kind === "rpc_error") && upstreamPause?.reason === "operationFailed" && op?.refresh_only
    && op.stage === "failed" && op.message_status === "not_sent" && op.diagnostics?.last_request
    && (!upstreamPause.source || upstreamPause.source.profile_id === account.id && upstreamPause.source.operation_id === op.id);
}

export function renderAccountPause(pause, target, controls, machine, accounts = []) {
  const { pausePanel, pauseSummary, pauseDetail, pauseRecovery } = controls;
  if (!pausePanel) return;
  pausePanel.hidden = !pause;
  if (!pause) return;
  const failed = failedSendAccount(accounts, pause);
  if (failed) {
    pauseSummary.textContent = "Codex 查询与发送已暂停";
    const stopped = failed.send_retry_result ? "单号重试再次失败" : "发送失败";
    pauseDetail.textContent = `${failed.email} ${stopped}。请先核对失败详情。解除共享暂停不会重新发送消息。`;
    pauseRecovery.disabled = false;
    pauseRecovery.textContent = "查看失败账号";
    return;
  }
  const matches = machine && target?.machine === machine && pause.id && pause.id !== "unreadable"
    && target.pause?.id === pause.id && !target.pause_scope;
  const owner = matches && target.account;
  const original = accounts.find(a => a.id === pause.source?.profile_id || (owner && a.account_id === owner.account_id
    && a.email.toLowerCase() === owner.account_label?.toLowerCase()));
  const guidance = matches && window.AgentMonitor.quotaRecheckSummary?.(target);
  const disabled = original?.disabled && (`原账号 ${original.email}（${original.account_id}）已停用，`
    + (canAttributePause(original, pause) ? "可保持停用，点账号名核对是否仅此账号异常。" : "需先启用再检查。"));
  const next = disabled || guidance?.next;
  pauseSummary.textContent = next ? "Codex 查询与发送已暂停" : "Codex 查询与发送已暂停，请核对原因后继续。";
  const time = pause.at ? timestamp(pause.at, true) : "未记录";
  pauseDetail.textContent = next || `暂停记录：${time} · 已有结果保留`;
  pauseRecovery.disabled = false;
  pauseRecovery.textContent = "查看恢复操作";
}

export function renderAccountBatch(state, controls) {
  const { accounts, batch, selectedIds, unavailable, busy: submittingBatch, upstreamPause } = state;
  const { root, batchStart, batchNext, batchRetry, batchStatus, batchHelp, egressPreview, deviceConnect, blockedReason } = controls;
    const observation = root.querySelector("#codex-batch-observation");
    const receipt = root.querySelector("#codex-send-receipt");
    if (receipt) { receipt.textContent = ""; receipt.hidden = !batch; }
    if (observation) { observation.textContent = ""; observation.hidden = !batch; }
    const busy = accounts.some((account) => account.busy);
    const eligible = accounts.filter((account) => account.eligible !== false && !account.disabled);
    const count = eligible.filter(account => selectedIds?.has(account.id)).length;
    const selectedLoginRequired = eligible.filter(account => selectedIds?.has(account.id) && accountNeedsLogin(account)).length;
    const selectedBlocked = eligible.filter(account => selectedIds?.has(account.id) && accountSendBlocked(account)).length;
    const selectedPaused = eligible.filter(account => selectedIds?.has(account.id) && account.account_quota_pause).length;
    const continuationPanel = root.querySelector("#codex-batch-continuation");
    if (continuationPanel) continuationPanel.hidden = !batch;
    batchStart.hidden = Boolean(batch);
    batchStart.textContent = count ? `发测试消息（${count}）` : "发测试消息";
    batchStart.disabled = submittingBatch || busy || !count || selectedBlocked > 0 || Boolean(upstreamPause);
    batchNext.hidden = !batch;
    batchNext.textContent = batchStart.textContent;
    batchNext.disabled = submittingBatch || busy || !count || selectedBlocked > 0 || Boolean(upstreamPause);
    if (blockedReason) {
      blockedReason.textContent = upstreamPause ? (count ? "已保留选择，请先查看通道恢复操作。" : "")
        : submittingBatch ? "正在连接、确认或提交本次操作，请等待完成。"
        : busy ? "有账号操作正在进行，完成或取消后才能开始新一轮。"
        : selectedPaused ? `所选账号中有 ${selectedPaused} 个配额查询已暂停，请先「恢复此账号的额度查询」，或取消选择这些账号后发送。`
        : selectedLoginRequired ? `所选账号中有 ${selectedLoginRequired} 个需要登录，请先「单独登录」，或取消勾选这些账号后发送。`
        : selectedBlocked ? `所选中有 ${selectedBlocked} 个发送受限，请点账号名刷新配额或处理其他限制，也可取消勾选。`
        : "";
      blockedReason.hidden = !blockedReason.textContent;
    }
    if (egressPreview) egressPreview.disabled = submittingBatch;
    if (deviceConnect) deviceConnect.disabled = submittingBatch;
    if (!batch) {
      batchRetry.hidden = true;
      const continuation = root.querySelector("#codex-batch-continuation-blocked");
      if (continuation) { continuation.hidden = true; continuation.textContent = ""; }
      batchStatus.textContent = busy ? "账号操作进行中" : eligible.length ? "" : "尚未发现可操作的 Codex 账号。";
      batchHelp.replaceChildren(
        element("p", "账号来自当前及历史登录记录，无需手动添加。"),
        element("p", "发送时为每个账号从 100 条预设消息中随机抽取一条；发送前会检查登录与账号限制。"),
        element("p", "按邮箱顺序逐个完成账号操作，前一个结束并清理后才处理下一个。登录态不可用的账号会明确要求单独登录，完成后再发起操作。"),
        element("p", upstreamPause ? "账号管理通道已暂停；请从按钮旁的恢复入口查看原因、当前可做的操作与检查后的接续。检查配额需要单独确认。" : "仅刷新配额不会发送消息；已确认的单账号凭据撤销会隔离该账号，其他独立账号继续。共享或原因未明的故障仍会停止后续查询。发送会实际使用额度，不保证固定或重置窗口。")
      );
      return;
    }
    const statuses = { succeeded: 0, excluded: 0, unknown: 0, failed: 0, waiting: 0, queued: 0, running: 0, unsent: 0 };
    const followUps = new Map();
    let resetRead = 0;
    for (const item of batch.items) {
      const account = accounts.find((value) => value.id === item.profile_id);
      const op = item.operation;
      if (op?.message_status === "succeeded") statuses.succeeded++;
      const active = account?.busy && account.operation?.batch_id === batch.id;
      if (active && op?.stage === "login") statuses.waiting++;
      else if (active && op?.stage === "login_queued") statuses.queued++;
      else if (active) statuses.running++;
      else if (op?.message_status === "unknown") statuses.unknown++;
      else if (op?.message_status === "failed") {
        statuses.failed++;
        const latest = sendFollowUp(account, op, batch.id);
        if (latest) followUps.set(latest, (followUps.get(latest) || 0) + 1);
      } else if (pendingSend(item, account)) statuses.unsent++;
      else if (!op || op.message_status === "not_sent") statuses.excluded++;
      const refresh = account?.operation;
      const applicable = refresh?.refresh_only && Date.parse(refresh.started_at) >= Date.parse(batch.created_at) ? refresh : null;
      const reading = window.AgentMonitor.latestCodexQuotaReading({operation: applicable, batch_result: item.operation});
      if (typeof reading?.seven_day_resets_at === "number" && reading.seven_day_resets_at * 1000 > Date.now()) resetRead++;
    }
    const parts = [`本轮发送成功 ${statuses.succeeded}/${batch.items.length}`];
    for (const [key, label] of Object.entries({ waiting: "等待授权", queued: "授权排队", running: "处理中", unsent: "待续发", excluded: "未发且不可续", unknown: "结果未知", failed: "发送失败" })) {
      if (statuses[key]) parts.push(`${label} ${statuses[key]}`);
    }
    if (statuses.unknown || statuses.failed) parts.push("结果未知或发送失败的请求可能已消耗额度，不会自动重试");
    if (receipt) receipt.textContent = `${parts.join(" · ")} · 开始于 ${timestamp(batch.created_at)}`;
    const currentParts = [];
    const missingReads = batch.items.filter(({operation}) =>
      operation?.message_status === "succeeded" && operation.quota_status === "failed").length;
    if (missingReads) currentParts.push(`已发送中有 ${missingReads} 个待补读配额，无需重发`);
    for (const [key, label] of Object.entries({ waiting: "等待授权", queued: "授权排队", running: "处理中", unknown: "结果未知", failed: "发送失败" })) {
      if (statuses[key]) currentParts.push(`${label} ${statuses[key]}`);
    }
    for (const [label, count] of followUps) currentParts.push(`${label} ${count}`);
    batchStatus.textContent = currentParts.length ? `上批发送 · ${currentParts.join(" · ")}` : "";
    batchRetry.hidden = statuses.unsent === 0;
    batchRetry.disabled = submittingBatch || busy || Boolean(upstreamPause);
    batchRetry.textContent = `继续上批未发的 ${statuses.unsent} 个`;
    if (observation) observation.textContent = `7 天窗口重置时间已知 ${resetRead}/${batch.items.length}；配额读数不代表发送结果。`;
    const continuationReason = root.querySelector("#codex-batch-continuation-blocked");
    if (continuationReason) { continuationReason.textContent = ""; continuationReason.hidden = true; }
    const pending = accounts.filter(a => pendingSend(batch.items.find(item => item.profile_id === a.id), a));
    const quotaUnsent = pending.filter(a => a.restrictions?.quota && !expiredQuotaHold(a));
    const loginUnsent = pending.filter(accountNeedsLogin);
    const pausedUnsent = pending.filter(a => a.account_quota_pause);
    const blockedUnsent = pending.filter(accountSendBlocked);
    if (blockedUnsent.length) batchRetry.disabled = true;
    if (continuationReason && blockedUnsent.length && !submittingBatch && !busy && !upstreamPause) {
      continuationReason.textContent = "上批未发送的账号仍有限制，请点账号名处理后继续。";
      continuationReason.hidden = false;
    }
    if (loginUnsent.length) batchRetry.disabled = true;
    if (continuationReason && loginUnsent.length && !submittingBatch && !busy && !upstreamPause) {
      continuationReason.textContent = `未发送账号中有 ${loginUnsent.length} 个登录态不可用，请先单独登录后再继续未发送账号。`;
      continuationReason.hidden = false;
    }
    if (pausedUnsent.length) batchRetry.disabled = true;
    if (continuationReason && pausedUnsent.length && !submittingBatch && !busy && !upstreamPause) {
      continuationReason.textContent = `未发送账号中有 ${pausedUnsent.length} 个配额查询已暂停，请先「恢复此账号的额度查询」，再继续发送。`;
      continuationReason.hidden = false;
    }
    if (continuationReason && quotaUnsent.length && !submittingBatch && !busy && !upstreamPause) {
      const prerequisites = quotaUnsent.filter(account => accountRefreshBlocked(account)).length;
      const nextStep = prerequisites
        ? `其中 ${prerequisites} 个需先完成登录或处理其他限制，再「刷新配额」。${prerequisites < quotaUnsent.length ? "其余可在对应账号「刷新配额」。" : ""}`
        : "请先在对应账号「刷新配额」。";
      continuationReason.textContent += `未发送账号中有 ${quotaUnsent.length} 个受额度限制。${nextStep}解除后再继续发送。`;
      continuationReason.hidden = false;
    }
    const help = [
      "发送时为每个账号从 100 条预设消息中随机抽取一条；发送前会检查登录与账号限制。",
      "顺序：按邮箱逐个完成账号操作，包含子进程清理；不会同时发送。登录态不可用时会要求单独登录，完成后需重新发起操作。",
      statuses.unsent
        ? `继续发送：先处理缺登录或暂停原因，再点击「${batchRetry.textContent}」。系统只处理仍在登录记录中且确定未发送的账号。`
        : "继续发送：本轮没有可以继续发送的账号。",
      "刷新：刷新页面或仅查询配额不会重发消息。发送前查询失败或服务端明确拒绝额度使用时，本次不发送。",
      ...(statuses.unknown || statuses.failed ? ["结果未知或发送失败的账号可能已消耗额度，系统不会自动重试。"] : []),
      ...(upstreamPause ? ["账号管理通道已暂停，机器配额读取也受此保护。请从按钮旁的恢复入口查看当前可做的操作；检查配额需要单独确认，恢复不会自动发送消息。"] : []),
      `再次发送：选择账号后，点击「${batchNext.textContent}」。这会实际使用额度，不保证固定或重置窗口；暂停中的账号仍不会发送。`,
    ];
    batchHelp.replaceChildren(...help.map(text => element("p", text)));
  }
