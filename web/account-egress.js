function node(tag, text, className) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}

export function countryName(code) {
  if (!code) return "地区未知";
  if (code === "CN") return "中国（CN）";
  try { return `${new Intl.DisplayNames(["zh-CN"], { type: "region" }).of(code)}（${code}）`; }
  catch { return code; }
}

export async function previewUpstream(targets, payload, signal) {
  return previewEgress(async (action, body) => {
    const response = await fetch(new URL("/api/codex-accounts/" + action, window.location.origin), {
      method: "POST", headers: {"X-Agent-Monitor": "codex-accounts", "Content-Type": "application/json"},
      body: JSON.stringify(body), signal,
    });
    const value = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(value.error || `出口预览失败（HTTP ${response.status}）`, {cause:value});
    return value;
  }, targets, signal, payload, failure => { throw failure; });
}

export async function previewEgress(request, targets, signal, payload = {}, onFailure) {
  if (signal.aborted) return null;
  const nativeClient = Boolean(payload.agent_id);
  const sending = Array.isArray(targets) && ["batch-start", "batch-retry", "retry-send"].includes(payload.approval_action);
  const needsApproval = Boolean(payload.approval_action);
  const hasRenewals = payload.approval_action === "quota-settings" && targets?.some(account => account.renewal);
  const followUsed = payload.approval_action === "quota-settings" && payload.approval_scope?.includes("follow-used");
  const followRunning = payload.approval_action === "quota-settings" && payload.approval_scope?.includes("follow-running");
  const actionLabel = ({observe:"读取当前账号","batch-start":"发送消息","batch-retry":"继续发送未发送账号","retry-send":"单号重试","refresh":"刷新配额","refresh-all":"刷新全部账号配额","refresh-selected":"查询所选账号配额","refresh-retry":"继续未完成的配额查询","login":"单独登录","quota-recovery":"检查并恢复配额","quota-auth-recovery":"刷新认证并检查配额","quota-login-recovery":"重新授权并复验配额","quota-browser-callback":"提交已完成的授权并复验原配额","quota-settings":targets?.some(account => account.replacement) ? "保存自动查询与凭据授权" : hasRenewals ? "授权自动查询和认证续期" : followUsed || followRunning ? "保存自动查询设置" : "启用所选账号的自动查询"})[payload.approval_action] || "发起上游操作";
  const operationPending = ({observe:"尚未读取 Grok 账号","quota-settings":"自动查询设置尚未改变","quota-recovery":"尚未发送配额检查请求","quota-auth-recovery":"尚未刷新认证或查询配额","quota-login-recovery":"尚未开始授权或查询配额","quota-browser-callback":"配对设备正在等待回调连接许可，尚未交换凭据或查询配额", refresh:"尚未发送配额刷新请求", "refresh-all":"尚未发送配额刷新请求", "refresh-selected":"尚未发送配额刷新请求", "refresh-retry":"尚未发送配额刷新请求", login:"尚未发送登录请求"})[payload.approval_action] || "尚未发送账号消息";
  let receipt = null, deadline = null, expiryTimer, retryTimer;
  let retryAt = 0;
  let previewFailure = null;
  const recovering = ["quota-recovery", "quota-auth-recovery", "quota-login-recovery"].includes(payload.approval_action);
  const dialog = node("dialog", undefined, "account-egress-dialog");
  dialog.setAttribute("aria-labelledby", "account-egress-title");
  const title = node("h2", needsApproval ? `${actionLabel}前确认出口` : "查看账号请求出口");
  title.id = "account-egress-title";
  const status = node("p", `正在探测出口，${operationPending}…`, "quota-scope");
  status.setAttribute("role", "status");
  const results = node("div", undefined, "account-egress-results");
  const retryStatus = node("p", "", "quota-scope");
  retryStatus.hidden = true;
  const controls = node("div", undefined, "codex-account-controls");
  const refreshTarget = payload.approval_action === "refresh" && targets?.length === 1 ? targets[0] : null;
  const cancel = node("button", sending || refreshTarget ? "取消" : "关闭", "btn");
  cancel.type = "button";
  controls.append(cancel);
  const confirm = node("button", needsApproval ? `确认${actionLabel}` : "确认发送", "btn btn-primary");
  confirm.type = "button";
  confirm.disabled = true;
  if (needsApproval) controls.append(confirm);
  const repreview = node("button", "重新预览出口", "btn btn-primary");
  repreview.type = "button";
  repreview.hidden = true;
  controls.append(repreview);
  dialog.append(title);
  if (refreshTarget) {
    dialog.append(node("p", `本次刷新：${refreshTarget.email}（${refreshTarget.account_id}）`, "account-egress-identities"));
  }
  dialog.append(status, results, retryStatus,
    node("p", nativeClient
      ? "以下为路由桥对所列探测域名的匿名观测，不携带账号凭据；这些 IP 与地区不能证明其他客户端业务域名使用同一出口。实际业务目标另列，后续连接或代理切换仍可能改变出口。"
      : "分别探测 ChatGPT 业务与认证域名，不携带账号凭据。以下是探测时的出口；后续连接、其他目标或代理切换仍可能改变出口。", "quota-scope"));
  if (nativeClient) {
    dialog.append(node("p", `${payload.provider_label || payload.agent_id} · 账号管理与执行机器：${payload.management_machine || "未核实"}`, "account-egress-identities"));
    const identities = node("ul", undefined, "account-egress-identities");
    for (const account of targets || []) identities.append(node("li", `${account.email}（${account.account_id}）${account.observed_identity?.workspace ? ` · 团队 ${account.observed_identity.workspace}` : ""}${account.region ? ` · ${account.region}` : ""}`));
    dialog.append(identities);
    const scope = payload.action === "observe"
      ? "读取原机当前的 Grok 登录，可能联网续期。登录记录可能已过期或已换号。核对一致后，当前账号、团队和读取时间会随统计同步到已配置的 Hub。不新建会话，不发送消息，不查询额度。"
      : payload.action === "auto"
      ? `将授权 ${payload.management_machine || "账号所属机器"} 按原查询间隔持续查询此账号的额度，直到在账号详情关闭。这是独立的自动查询授权，不会发送测试消息；已有暂停和账号限制仍然生效。`
      : payload.action === "login"
        ? "将开始所选账号的官方登录。请在官方页面核对最终账号、组织和地区；授权网页使用浏览器自己的网络。登录完成后不会自动发送测试消息。"
        : payload.action === "send"
          ? `${payload.resume_id ? "只继续原批次中明确未发送且当前允许操作的成员；已完成或结果未知的成员不会重发。" : "这是新一次测试，之前已发送的所选账号也会再次发送。"}每个账号发送 1 条简短测试消息，可能消耗上游额度。发送结果未知时保留原回执，不自动重发。`
          : payload.allow_shared_read ? `本次只读取 ${payload.agent_id === "grok" ? "Grok" : "agy"} 额度，不发送测试消息。` : "只查询所列账号的额度，不发送测试消息。";
    dialog.append(node("p", scope, "quota-scope"));
    if (payload.allow_shared_login) dialog.append(node("p",
      (payload.agent_id === "agy" ? "请在账号所在的 Mac 上打开 Google 登录页，完成后浏览器将返回本机。" : "请在 Grok 官方页确认设备码和原团队。")
      + "这会更新终端共用的登录。请先结束使用该登录的工作。开始后暂停自动查询，确认后核对一次账号和额度，需要时请重新启用自动查询。", "quota-scope"));
    if (payload.allow_shared_send) dialog.append(node("p",
      "使用原机当前登录，可能续期。核实原账号后提交一次“Reply with OK.”。官方客户端可能自行重试。"
      + (payload.agent_id === "agy" ? "这次测试会在 agy 历史中留下一个新会话。" : ""), "quota-scope"));
    if (payload.allow_shared_read) dialog.append(node("p",
       (payload.agent_id === "grok" ? "Grok 使用原机登录，可能联网续期。只核对此账号与团队的套餐，随统计同步至已配置的 Hub。登录或设置有变时丢弃本次读数并停查。" : "agy 使用本机共享登录，查询可能续期。如果已经换号，官方程序可能先查询新账号。Monitor 发现不符会丢弃本次结果并关闭自动查询。") + (payload.action === "auto" ? "自动查询最短间隔一小时。" : ""), "quota-scope"));
    if (payload.recheck_identity) dialog.append(node("p", (payload.action === "auto" ? "已允许每次自动查询时补核一次身份，关闭自动查询即撤销。" : "已选择再次核实身份。") + "首次核实为原账号且只有认证目录发生更新时，将在原时限内重新启动官方客户端，再核实一次身份。若已经换号，可能读到新账号身份。身份不符或状态再变就停止，最多查询 1 次额度。", "quota-scope"));
    if (payload.action === "send" && payload.agent_id === "kimi") dialog.append(node("p", "Kimi Code 2.11.0 内部恢复时最多发起 3 次模型请求。2.12.0 限制为单步、单次尝试。服务端实际计费次数无法确认。发送前核实身份、模型及额度，发送后补查额度。", "quota-scope"));
  }
  if (!nativeClient && ["refresh", "refresh-all", "refresh-selected", "refresh-retry", "quota-settings"].includes(payload.approval_action)) {
    dialog.append(node("p", "普通配额读取仅在身份、认证有效期和原出口条件已核实时，允许同次操作内最多一次诊断复读；总时限不延长，已有暂停不会自动解除。", "quota-scope"));
  }
  if (sending && !nativeClient) {
    dialog.append(node("p", "消息完成后会读取配额。如果遇到可识别的连接错误，且账号、凭据有效期和已确认的设备路由仍符合条件，将在原时限内自动补读一次配额。消息只发送一次。", "quota-scope"));
    dialog.append(node("p", `将为以下 ${targets.length} 个账号各随机抽取并发送一条日常短消息（可能重复）：`));
    const identities = node("ul", undefined, "account-egress-identities");
    for (const account of targets) identities.append(node("li", `${account.email}（${account.account_id}）`));
    const scope = payload.approval_action === "retry-send"
      ? (payload.approval_expected?.unconfirmed_turn ? "原回合未确认成功，可能已消耗额度。" : "")
        + "仅对这个账号重新检查配额，明确允许后再发一条新消息。原批次仍保留失败记录，不会续发其他账号。"
      : payload.approval_action === "batch-retry"
      ? "只继续本批未发送的账号；已发送、结果未知或发送失败的账号不会重发。"
      : "这是新一轮，之前已发送的所选账号也会再次发送。";
    dialog.append(identities, node("p", `${scope}发送会使用账号额度，暂停中的账号不会发送；发送不保证固定或重置额度窗口。`, "quota-scope"));
  } else if (needsApproval && !nativeClient) {
    dialog.append(node("p", `确认后将${actionLabel}。取消或无法确认所需网络路径时不会继续。未取得的 IP 或地区会标为未知。`, "quota-scope"));
    if (["refresh-all", "refresh-selected", "refresh-retry", "quota-settings"].includes(payload.approval_action)) {
      const settings = payload.approval_action === "quota-settings";
      const fixed = settings ? targets.filter(account => account.fixed) : targets;
      if (followUsed) {
        dialog.append(node("p", "将启用「按使用和窗口变化更新配额」。这台机器上现在和以后注册的账号有使用记录时，持续使用按正常周期查询，短任务退出后仍会补齐读数，已知配额窗口重置后再取新值。停用的账号跳过，已有暂停仍受保护。可在自动刷新设置中关闭。"));
      }
      if (followRunning) {
        dialog.append(node("p", "将按页面所示周期自动查询这台机器上现在及以后注册的、正在运行 codex-account 任务的账号。最后一个任务退出后停止按运行状态跟随。"));
      }
      if (!settings || fixed.length || !(followUsed || followRunning || hasRenewals)) dialog.append(node("p", settings
        ? `将持续为以下 ${fixed.length} 个账号按固定设置的周期查询配额，直到取消勾选。不会发送消息。`
        : `本次将逐个查询以下 ${targets.length} 个账号的配额，不发送消息：`));
      const identities = node("ul", undefined, "account-egress-identities");
      for (const account of fixed) identities.append(node("li", `${account.email}（${account.account_id}）`));
      if (fixed.length) dialog.append(identities);
      const replacements = settings ? targets.filter(account => account.replacement) : [];
      if (replacements.length) {
        dialog.append(node("p", "以下账号定时查询遇到 401 token_revoked 后，如原位置已有同账号的新凭据，允许沿已核实的配额出口检查一次。有效读数保存后解除账号暂停。可在自动刷新中撤销。"));
        const list = node("ul", undefined, "account-egress-identities");
        for (const account of replacements) list.append(node("li", `${account.profile} · ${account.email}（${account.account_id}）`));
        dialog.append(list);
      }
      const renewals = settings ? targets.filter(account => account.renewal) : [];
      if (renewals.length) {
        dialog.append(node("p", "以下账号自动查询遇到 token_expired 时，允许在原时限内按已核实的路由调用一次官方认证刷新，同身份新凭据保存后复验一次配额。官方刷新可能包含多次网络请求。授权仅限此机器上列出的账号及其当前凭据来源，可在自动查询设置中撤销。"));
        const list = node("ul", undefined, "account-egress-identities");
        for (const account of renewals) list.append(node("li", `${account.profile} · ${account.email}（${account.account_id}）`));
        dialog.append(list);
      }
    }
    const machine = Array.isArray(payload.approval_scope) ? payload.approval_scope[0] : null;
    if (["quota-recovery", "quota-auth-recovery", "quota-login-recovery", "quota-settings"].includes(payload.approval_action) && machine) {
      dialog.append(node("p", `凭据与执行主机：${machine}；出站设备以本次预览结果为准。`, "quota-scope"));
    }
    if (["quota-recovery", "quota-auth-recovery", "quota-login-recovery"].includes(payload.approval_action)
        && payload.approval_scope?.[1] && payload.approval_scope[2]) {
      const [, accountId, label, source] = payload.approval_scope;
      const profile = source?.startsWith("profile:") ? source.slice("profile:".length) : "";
      const origin = source === "source:native" ? "原生 Codex"
        : payload.connection && profile.startsWith("monitor-") ? "Monitor 账号"
        : profile ? `配置 ${profile}` : "来源未核实";
      dialog.append(node("p", `本次恢复账号：${label}（${accountId}） · ${origin}`, "account-egress-identities"));
    }
    if (payload.approval_action === "quota-auth-recovery") {
      dialog.append(node("p", "将为所选账号调用一次官方认证刷新 RPC；仅同身份的新凭据已保存时，再查询一次配额。共用原总时限，失败即停。官方内部可能有多次 HTTP/OAuth 请求；不发送消息，也不保证恢复。", "quota-scope"));
    }
    if (payload.approval_action === "quota-login-recovery") {
      dialog.append(node("p", "请本人在官方页面确认原账号和工作区。支持浏览器回调的原设备会使用一次官方浏览器授权；如期间出口变化，可返回原账号卡片确认。取得同身份新凭据后只复验一次配额。", "quota-scope"));
      dialog.append(node("p", "后台认证及配额检查使用本次确认的出站设备路由。你打开官方授权页时使用浏览器自己的网络，不会自动接入此路由桥；如也要求授权网页使用相同出口，请先核实浏览器路由再授权。", "quota-scope"));
    }
  }
  dialog.append(controls);
  document.body.append(dialog);
  const closed = new Promise(resolve => {
    let settled = false;
    function finish(value) {
      if (settled) return;
      settled = true;
      clearTimeout(expiryTimer);
      clearTimeout(retryTimer);
      signal.removeEventListener("abort", abort);
      if (dialog.open) dialog.close(value ? "send" : "");
      dialog.remove();
      resolve(value);
    }
    const abort = () => finish(null);
    signal.addEventListener("abort", abort, { once: true });
    cancel.addEventListener("click", abort);
    dialog.addEventListener("cancel", event => {
      event.preventDefault();
      abort();
    });
    // Chrome may defer the native close event until a background tab is visible.
    // Only the enabled confirmation button can hand the preview receipt to the caller.
    confirm.addEventListener("click", () => {
      if (deadline !== null && Date.now() >= deadline) { expire(); return; }
      if (dialog.open && needsApproval && !confirm.disabled && receipt && !signal.aborted) finish(receipt);
    });
    dialog.addEventListener("close", abort, { once: true });
    dialog.showModal();
    if (signal.aborted) abort();
  });
  if (!dialog.open) return closed;
  function updateRepreview() {
    clearTimeout(retryTimer);
    const remaining = retryAt - performance.now();
    repreview.disabled = remaining > 0;
    retryStatus.hidden = !previewFailure;
    retryStatus.textContent = !previewFailure ? "" : remaining > 0
      ? `还需等待 ${Math.ceil(remaining / 1000)} 秒才能重新预览出口。不会自动提交。`
      : "可以重新预览出口。核对后再次确认才会继续。";
    if (remaining > 0) {
      retryTimer = setTimeout(updateRepreview, Math.min(remaining, previewFailure ? 1000 : 2147483647));
    }
  }
  // Do not await the probe before returning the close promise: Cancel/Escape
  // must remain immediate, and late results must not reopen a dismissed dialog.
  function expire() {
    if (!dialog.open) return;
    clearTimeout(expiryTimer);
    receipt = null;
    confirm.disabled = true;
    confirm.hidden = true;
    repreview.hidden = false;
    updateRepreview();
    status.textContent = `出口确认已到期，${operationPending}。请重新预览出口后确认。`;
  }
  function loadPreview() {
    clearTimeout(expiryTimer);
    clearTimeout(retryTimer);
    receipt = null;
    deadline = null;
    retryAt = 0;
    confirm.disabled = true;
    confirm.hidden = false;
    repreview.hidden = true;
    retryStatus.hidden = true;
    retryStatus.textContent = "";
    results.replaceChildren();
    status.textContent = `正在探测出口，${operationPending}…`;
    const started = Date.now();
    request("egress-preview", sending ? {...payload, post_send_reread: true} : payload).then(data => {
      if (!dialog.open) return;
      if (!Array.isArray(data.targets) || !data.targets.length) throw new Error("未取得出口信息");
      if (needsApproval && !data.confirmation) throw new Error("服务未返回本轮出口确认，请重新预览");
      previewFailure = null;
      receipt = data.confirmation || null;
      status.textContent = `出站设备：${data.checked_host} · 探测不会登录、发送消息或读取额度。`;
      if (nativeClient) {
        if (payload.allow_shared_read || payload.allow_shared_send || payload.allow_shared_login) {
          const who = targets[0]?.observed_identity;
          const matches = payload.agent_id === "grok"
            ? who?.email && who.account_id && who.workspace && Array.isArray(data.shared_login)
              && JSON.stringify(data.shared_login) === JSON.stringify([who.account_id, who.workspace, who.email.toLowerCase()])
            : data.shared_login && data.shared_login === targets[0]?.account_id?.toLowerCase();
          if (targets.length !== 1 || !matches) throw new Error("共享登录信息已变化，请更新原机账号状态并重新确认。");
        }
        if (Boolean(payload.recheck_identity) !== (data.recheck_identity === true)) {
          throw new Error("账号所属机器未确认本次核实范围。请更新账号状态，或取消勾选后按原方式刷新。");
        }
        const origins = (Array.isArray(data.origins) ? data.origins : []).filter(value => {
          try { const url = new URL(value); return url.protocol === "https:" && !url.username && !url.password && url.origin === value; }
          catch (_) { return false; }
        });
        if (!origins.length) throw new Error("服务未返回有效的客户端业务目标，请更新账号状态后重新预览");
        results.append(node("p", `本次实际业务目标：${origins.join("、")}`, "account-egress-identities"));
      }
      const oldDevice = data.network_context?.device;
      const currentDevice = data.network_device;
      const deviceLabel = device => device ? `${device.label || "未命名设备"}（临时连接 ${String(device.id).slice(0, 8)}）` : "未知";
      if (payload.recovery_request) {
        results.append(node("p", oldDevice
          ? `原任务出站设备：${deviceLabel(oldDevice)} → 本次：${deviceLabel(currentDevice)}`
          : `原任务未记录网络设备，本次将使用 ${deviceLabel(currentDevice)}。`, "quota-scope"));
        results.append(node("p", "连接 ID 标识临时网络连接，不是物理机器身份；以下旧值与新值均为预览观测。", "quota-scope"));
      }
      for (const target of data.targets) {
        const row = node("section", undefined, "account-egress-target");
        row.append(node("h3", nativeClient ? `探测域名 · ${target.host || "未知"}`
          : target.host === "chatgpt.com" ? "ChatGPT 业务 · chatgpt.com" : "认证 · auth.openai.com"));
        row.append(node("p", `${target.ip || "IP 未知"} · ${countryName(target.country_code)}`,
          target.country_code === "CN" ? "account-egress-address is-china" : "account-egress-address"));
        const previous = data.network_context?.preview?.targets?.find(item => item.host === target.host);
        if (payload.recovery_request) row.append(node("p", `原预览：${previous?.ip || "IP 未知"} · ${countryName(previous?.country_code)} → 本次预览：${target.ip || "IP 未知"} · ${countryName(target.country_code)}`, "quota-scope"));
        if (target.country_code === "CN") row.append(node("p", sending ? "出口地区为中国，请确认后再发送。" : "出口地区为中国，请核对后再继续。", "is-china"));
        if (target.error) row.append(node("p", target.error, "quota-scope"));
        const observed = new Date(target.observed_at * 1000);
        row.append(node("p", `观测于 ${Number.isFinite(observed.getTime()) ? observed.toLocaleString("zh-CN") : "未知时间"}${target.cached ? " · 缓存结果" : ""}；${target.retry_after_seconds} 秒后可重新探测。`, "quota-scope"));
        results.append(row);
      }
      const incomplete = data.targets.some(target => !target.ip || !target.country_code);
      if (incomplete) {
        // A remote one-shot preview cannot reuse other targets. The paired
        // device service retains valid targets across calls.
        const cooldown = Math.max(0, ...data.targets.filter(target => !payload.connection || !target.ip || !target.country_code)
          .map(target => Number(target.retry_after_seconds) || 0));
        retryAt = performance.now() + cooldown * 1000;
        repreview.hidden = false;
        updateRepreview();
        results.append(node("p", "若连接失败或未收到响应头，请出站设备维护者按域名和时间检查原网络或代理。若已收到响应，请先核对上方 HTTP 状态或缺失的出口信息。处理后可在此重新进行匿名探测。", "quota-scope"));
      }
      confirm.textContent = incomplete ? `出口信息不完整，仍然${actionLabel}` : `确认${actionLabel}`;
      if (data.route_change) confirm.textContent = `确认改用 ${deviceLabel(currentDevice)} 并${actionLabel}`;
      confirm.disabled = false;
      if (needsApproval && Number.isFinite(data.confirmation_ttl_seconds)) {
        // Starting at dispatch also covers time spent returning the receipt to the browser.
        deadline = started + data.confirmation_ttl_seconds * 1000;
        const remaining = deadline - Date.now();
        if (remaining <= 0) expire();
        else expiryTimer = setTimeout(expire, remaining);
      }
    }).catch(error => {
      if (!dialog.open) return;
      const detail = String(error?.message || "出口预览失败").replace(/[。！？；：]+$/u, "");
      const prefix = payload.recovery_request ? "所选设备的 Agent Monitor 路由桥出口预览未完成"
        : ["quota-recovery", "quota-auth-recovery", "quota-login-recovery", "quota-settings"].includes(payload.approval_action)
          ? "目标机器的 Agent Monitor 路由桥出口预览未完成" : "出口 IP 和地区未知";
      status.textContent = `${prefix}：${detail}；${operationPending}。`;
      receipt = null;
      confirm.textContent = "未能确认设备出口，请关闭后重试";
      confirm.disabled = true;
      const refusal = error?.cause;
      previewFailure = new Error(status.textContent, {cause:refusal});
      if (refusal?.started === false && ["probe_cooldown", "observation_unavailable", "route_changed", "confirmation_invalid"].includes(refusal.reason)) {
        const wait = Number.isSafeInteger(refusal.retry_after_seconds) ? Math.max(0, refusal.retry_after_seconds) : 0;
        previewFailure.retryAt = retryAt = performance.now() + wait * 1000;
        confirm.hidden = true;
        repreview.hidden = false;
        updateRepreview();
      }
    });
  }
  repreview.addEventListener("click", () => {
    if (dialog.open && !repreview.hidden && performance.now() >= retryAt) loadPreview();
  });
  loadPreview();
  const answer = await closed;
  // Dismissing a failed preview is not evidence of voluntary cancellation.
  if (!answer && recovering && previewFailure && !signal.aborted) onFailure?.(previewFailure);
  return answer;
}
