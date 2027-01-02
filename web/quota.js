// Quota view responsibilities. The shell supplies navigation and page lifetime.
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory;
  else (root.AgentMonitorModules ||= {}).quota = factory;
})(typeof window === "undefined" ? globalThis : window, function createQuota(dependencies) {
  const { platform, fmtAbs, qs, api, currentPageUrl, collectionUrl, updateSyncOverviewLink, formatDate } = dependencies;
  const { window, document } = platform;
  const fetch = (...args) => platform.fetch(...args);
  function resetText(epoch, nowMs = Date.now()) {
    if (!epoch) {
      return "—";
    }
    const resetAt = new Date(epoch * 1000);
    if (resetAt.getTime() <= nowMs) {
      return "上次预计重置时间 " + fmtAbs(resetAt) + " 已过；尚未确认重置后的额度";
    }
    return "预计于 " + fmtAbs(resetAt) + " 重置";
  }

  // Provider identity reuses the neutral .pill treatment from session tables.
  // Fixed columns keep the same quota windows aligned across providers.
  const QUOTA_WINDOW_7D = { key: "7d", used: "seven_day_used_pct", reset: "seven_day_resets_at" };
  const QUOTA_WINDOW_5H = { key: "5h", used: "five_hour_used_pct", reset: "five_hour_resets_at" };
  // Order here IS the column order on the page and must match the header row in
  // index.html. The shorter window comes first: the 5h figure is the one that
  // decides whether work can continue in the next few minutes, so it is read
  // first and belongs closest to the account it belongs to.
  const QUOTA_COLUMNS = [QUOTA_WINDOW_5H, QUOTA_WINDOW_7D];
  const QUOTA_PROVIDERS = [
    {
      key: "claude",
      label: "Claude",
      pill: "agent-claude-code",
      // Same order as QUOTA_COLUMNS. Placement does not read this list — the
      // column a value lands in comes from its own spec — but the collapsed
      // group's "worst usage" pill breaks an exact tie by taking the first
      // window here, and that tie should break the way the columns read.
      windows: [QUOTA_WINDOW_5H, QUOTA_WINDOW_7D],
    },
    { key: "codex", label: "Codex", pill: "agent-codex", windows: [QUOTA_WINDOW_5H, QUOTA_WINDOW_7D] },
  ];
  let renderedQuotaRateLimits = null;
  let removalRevision = 0;
  let quotaSourceSync = new Map();
  let codexQuotaReadings = [];
  let codexProfileStateKnown = false;
  let codexOperatorCheckedAt = null;
  let codexSharedPause = null;
  let quotaMachineStates = new Map();
  let quotaMachineReads = new Map();
  let quotaMachinePending = new Set();
  let quotaStateController = new AbortController();
  let quotaStatePending = null;
  let quotaStateReadAt = 0;
  let quotaStateTargets = "";
  let initialQuotaHistoryExpanded = false;
  let accountRefreshes = new Map();
  const defaultQuotaFilter = { provider: "all", machine: "", search: "", window: "seven_day", sort: "reset" };
  let creditsChosen = false;
  const quotaFilter = { ...defaultQuotaFilter, credits: true };

  function restoreQuotaFilter(params) {
    if (!params.has("quota_provider")) {
      creditsChosen = false;
      return;
    }
    const provider = params.get("quota_provider");
    const window = params.get("quota_window");
    const sort = params.get("quota_sort");
    quotaFilter.provider = ["all", "claude", "codex", "grok", "kimi", "agy"].includes(provider) ? provider : defaultQuotaFilter.provider;
    quotaFilter.machine = params.get("quota_machine") || "";
    quotaFilter.search = params.get("quota_search") || "";
    creditsChosen = params.has("quota_credits");
    quotaFilter.credits = params.get("quota_credits") !== "0";
    quotaFilter.window = ["five_hour", "seven_day"].includes(window) ? window : defaultQuotaFilter.window;
    quotaFilter.sort = ["default", "remaining", "remaining_desc", "reset", "reset_desc", "observed", "observed_asc"].includes(sort) ? sort : defaultQuotaFilter.sort;
  }
  let boundQuotaExplorer = null;

  function compareQuotaTimes(left, right) {
    const millis = Date.parse(left) - Date.parse(right);
    if (millis !== 0 || left === right) return millis;
    // Date.parse truncates the collector's ISO timestamps to milliseconds.
    const fraction = stamp => typeof stamp === "string" && stamp.match(/T\d{2}:\d{2}:\d{2}\.\d{3}(\d+)/)?.[1]?.replace(/0+$/, "") || "";
    const a = fraction(left), b = fraction(right);
    return a < b ? -1 : a > b ? 1 : 0;
  }

  function quotaDuration(minutes) {
    return minutes % 1440 === 0 ? minutes / 1440 + " 天" :
      minutes % 60 === 0 ? minutes / 60 + " 小时" : minutes + " 分钟";
  }

  function extraWindows(reading) {
    return Array.isArray(reading?.additional_windows) ? reading.additional_windows : [];
  }

  function sameQuotaWindows(left, right) {
    const values = r => extraWindows(r).map(w => [w.minutes, w.used_pct, w.resets_at]).sort();
    return JSON.stringify(values(left)) === JSON.stringify(values(right))
      && QUOTA_COLUMNS.every(spec => (left[spec.used] ?? null) === (right[spec.used] ?? null)
      && (left[spec.reset] ?? null) === (right[spec.reset] ?? null));
  }

  function latestCodexQuotaReading(account) {
    const readings = [account.operation?.after, account.operation?.before, account.batch_result?.after, account.batch_result?.before, account.last_quota]
      .filter(reading => Number.isFinite(Date.parse(reading?.observed_at)))
      .sort((a, b) => compareQuotaTimes(b.observed_at, a.observed_at));
    const latest = readings[0];
    if (!latest) return latest;
    const copies = readings.filter(reading => compareQuotaTimes(reading.observed_at, latest.observed_at) === 0
      && sameQuotaWindows(reading, latest));
    const fields = quotaDecisionFields(copies);
    if (fields.quota_usage_denied === quotaDenial(latest)
        && fields.spend_control_reached === (latest.spend_control_reached === true)
        && fields.rate_limit_reached_type === (latest.rate_limit_reached_type ?? null)) return latest;
    return {...latest, ...fields};
  }

  const UNCONFIRMED_REFRESH = '已提交配额查询，未能核实本次结果。请在账号管理查看。';

  function updateCodexQuotaReadings(accounts, sharedPause = null, operatorCheckedAt = null) {
    const known = Array.isArray(accounts);
    // A newer read of the same profiles only changes the table if it resolves
    // a disagreement with an intervening quota snapshot.
    const resolvedScope = known && renderedQuotaRateLimits?.codex?.accounts?.some(row =>
      row.operator_checked_at > (codexOperatorCheckedAt || 0) && row.operator_checked_at <= operatorCheckedAt
      && accounts.some(profile => matchesCodexProfile(row, profile) && Boolean(profile.disabled) !== row.operator_disabled));
    const stateChanged = known !== codexProfileStateKnown || resolvedScope
      || JSON.stringify(sharedPause) !== JSON.stringify(codexSharedPause);
    if (known) codexOperatorCheckedAt = operatorCheckedAt;
    codexProfileStateKnown = known;
    codexSharedPause = sharedPause;
    accounts = known ? accounts : codexQuotaReadings;
    let activityChanged = false;
    for (const profile of accounts) {
      const activity = accountRefreshes.get(profile.id), op = profile.operation;
      if (!activity?.operationId) continue;
      if (!op?.refresh_only || op.id !== activity.operationId) {
        // A newer operation can replace our receipt between submission and the next snapshot.
        activityChanged ||= activity.message !== UNCONFIRMED_REFRESH;
        activity.message = UNCONFIRMED_REFRESH;
        continue;
      }
      const after = op.after?.observed_at;
      const now = Date.now(), known = QUOTA_COLUMNS.filter(spec => quotaUsage(op.after?.[spec.used]).known);
      const extra = extraWindows(op.after);
      const advanced = Date.parse(after) <= now && known.length + extra.length > 0
        && extra.every(w => quotaUsage(w.used_pct).known && quotaResetState(w.resets_at, now) === "future")
        && known.every(spec => quotaResetState(op.after[spec.reset], now) === "future")
        && (!activity.previousReading || compareQuotaTimes(after, activity.previousReading) > 0);
      const message = profile.busy ? '正在刷新配额…'
        : op.stage !== 'succeeded' ? op.detail || '配额查询未完成，请在账号管理查看详情。'
        : advanced ? '配额已更新。' : '查询已完成，未确认新读数。';
      activityChanged ||= activity.message !== message;
      activity.message = message;
      if (!profile.busy) activity.operationId = null;
    }
    const signature = (profiles) => JSON.stringify(profiles.map((account) => [
      account.id, account.account_id, account.email.toLowerCase(), Boolean(account.disabled), account.quota_query_allowed, account.account_quota_pause?.id, typeof account.quota_query_allowed === "boolean" ? Boolean(account.busy) : null, account.restrictions, latestCodexQuotaReading(account),
    ]).sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b))));
    const changed = signature(accounts) !== signature(codexQuotaReadings);
    codexQuotaReadings = accounts;
    if ((changed || stateChanged || activityChanged) && renderedQuotaRateLimits) renderQuotaAccounts(renderedQuotaRateLimits);
  }

  function beginQuotaMachineRead(machine) {
    const read = Symbol(machine);
    quotaMachineReads.set(machine, read);
    quotaMachinePending.add(machine);
    return read;
  }

  function updateQuotaMachineState(machine, value, read) {
    // This map is machine-scoped. Account recovery replies must never clear it.
    if (value?.pause_scope === "account") return;
    if (read && quotaMachineReads.get(machine) !== read) return;
    if (!read) beginQuotaMachineRead(machine);
    quotaMachinePending.delete(machine);
    const valid = value && value.machine === machine && Number.isFinite(Date.parse(value.observed_at))
      && Object.hasOwn(value, "active") && (value.pause === null
        || (typeof value.pause?.id === "string" && value.pause.id && value.pause.id !== "unreadable"));
    quotaMachineStates.set(machine, valid ? value : null);
    if (renderedQuotaRateLimits) renderQuotaAccounts(renderedQuotaRateLimits);
  }

  async function refreshQuotaMachineStates(rateLimits) {
    const machines = [...new Set((rateLimits?.codex?.accounts || [])
      .filter(account => quotaPresence(account) === "in_use").flatMap(account => account.machines || []))].sort();
    return readQuotaMachineStates(machines);
  }

  async function readQuotaMachineStates(machines) {
    const targets = JSON.stringify(machines);
    if (quotaStatePending) return quotaStatePending;
    if (targets === quotaStateTargets && Date.now() - quotaStateReadAt < 30000) return;
    quotaStateTargets = targets;
    quotaStateReadAt = Date.now();
    const controller = quotaStateController;
    const reads = new Map(machines.map(machine => [machine, beginQuotaMachineRead(machine)]));
    if (renderedQuotaRateLimits) renderQuotaAccounts(renderedQuotaRateLimits);
    const pending = (async () => {
      let next = 0;
      await Promise.all(machines.slice(0, 8).map(async () => {
        while (next < machines.length && !controller.signal.aborted) {
          const machine = machines[next++];
          const attempt = new AbortController();
          const abort = () => attempt.abort();
          controller.signal.addEventListener("abort", abort, {once:true});
          const timer = setTimeout(abort, 20000);
          const read = reads.get(machine);
          try {
            const response = await fetch(`/api/quota-recovery?${new URLSearchParams({machine, summary:"1"})}`,
              {headers:{"X-Agent-Monitor":"action"}, signal:attempt.signal});
            if (!response.ok) throw new Error("状态读取失败");
            const value = await response.json();
            if (!controller.signal.aborted) updateQuotaMachineState(machine, value, read);
          } catch (error) {
            if (!controller.signal.aborted) updateQuotaMachineState(machine, null, read);
          } finally {
            clearTimeout(timer);
            controller.signal.removeEventListener("abort", abort);
          }
        }
      }));
    })();
    quotaStatePending = pending;
    try { await pending; } finally { if (quotaStatePending === pending) quotaStatePending = null; }
  }

  function matchesCodexProfile(row, profile) {
    return row.account_state === "known" && typeof row.account_id === "string" && row.account_id.trim() !== ""
      && typeof row.account_label === "string" && row.account_label.trim() !== ""
      && row.account_id === profile.account_id && row.account_label.toLowerCase() === profile.email?.toLowerCase();
  }

  function codexProfile(row) {
    const matches = codexQuotaReadings.filter(profile => matchesCodexProfile(row, profile));
    return matches.length === 1 ? matches[0] : null;
  }

  function codexQueryPermission(profile) {
    if (!codexProfileStateKnown || typeof profile?.quota_query_allowed !== "boolean") return null;
    return profile.quota_query_allowed && !codexSharedPause && !profile.busy;
  }

  function namedCodexObservation(row) {
    const evidence = row.quota_observation;
    if (evidence?.source === "active_query") return true;
    const bound = evidence?.managed_account;
    return evidence?.source === "codex_session" && Date.parse(bound?.private_since) <= Date.parse(evidence.observed_at)
      && bound?.account_id === row.account_id
      && typeof bound?.email === "string" && bound.email.toLowerCase() === row.account_label?.toLowerCase();
  }

  function quotaDisplayReading(provider, account, rows = renderedQuotaRateLimits?.codex?.accounts) {
    if (provider.key !== "codex" || account.account_state !== "known") return account;
    const profile = codexProfile(account);
    const unique = profile && !(rows?.filter(row => matchesCodexProfile(row, profile)).length > 1);
    const reading = unique && latestCodexQuotaReading(profile);
    const named = namedCodexObservation(account);
    if (!reading && !named && !account.unverified_session) {
      // Older Hub responses can still carry unverified numbers in the primary fields.
      const display = {...account, updated_at:null, additional_windows:[], reset_credits:null, reading_plan:null,
        account_plan:account.credential_plan ?? null, unverified_session:true};
      if (account.updated_at) display.last_observation = {...account, recorded_at:account.updated_at, observed_at:account.updated_at};
      for (const spec of QUOTA_COLUMNS) {
        display[spec.used] = null;
        display[spec.reset] = null;
      }
      return display;
    }
    if (!reading) return account;
    const order = compareQuotaTimes(reading.observed_at, account.updated_at);
    if (named && order <= 0) {
      if (order === 0 && sameQuotaWindows(reading, account)) {
        // Keep the selected machine reading. Older snapshots can omit its usage decision.
        const remembered = quotaPresence(account) === "remembered";
        const sameObservation = compareQuotaTimes(reading.observed_at, account.quota_observation?.observed_at) === 0;
        if (remembered || sameObservation) return {...account, ...(remembered && {quota_source: "account_action"}),
          ...(sameObservation && quotaDecisionFields([account, reading]))};
      }
      return account;
    }
    const display = { ...account, updated_at: reading.observed_at, quota_source: "account_action", unverified_session:false,
      additional_windows: extraWindows(reading), reset_credits: reading.reset_credits ?? null,
      quota_observation: {source: "active_query", observed_at: reading.observed_at,
        ...(reading.quota_retry ? {quota_retry: reading.quota_retry} : {})} };
    if (account.unverified_session) delete display.last_observation;
    for (const spec of QUOTA_COLUMNS) {
      for (const key of [spec.used, spec.reset]) {
        display[key] = typeof reading[key] === "number" && Number.isFinite(reading[key]) ? reading[key] : null;
      }
    }
    Object.assign(display, quotaDecisionFields([reading]));
    display.reading_plan = typeof reading.plan === "string" && reading.plan ? reading.plan : null;
    display.account_plan = display.reading_plan || display.credential_plan || null;
    display.plan_verification = display.account_plan ? null : "unverified";
    return display;
  }

  function quotaReadingSource(row) {
    return row.quota_source === "account_action" ? "账号操作中的配额查询"
      : {codex_session: "会话日志", active_query: "主动查询", claude_statusline: "状态栏"}[row.quota_observation?.source] || "旧记录未注明";
  }

  function quotaDenial(reading) {
    if (reading?.quota_usage_denied === true || reading?.ordinary_usage_allowed === false
        || reading?.spend_control_reached === true || reading?.rate_limit_reached_type) return true;
    if (reading?.quota_usage_denied === false || (reading?.codex_quota_available === true
        && reading?.ordinary_usage_allowed === true)) return false;
    return null;
  }

  function quotaDecisionFields(copies) {
    const decisions = copies.map(quotaDenial);
    return {
      quota_usage_denied: decisions.includes(true) ? true : decisions.includes(false) ? false : null,
      spend_control_reached: copies.some(reading => reading.spend_control_reached === true),
      rate_limit_reached_type: copies.find(reading => reading.rate_limit_reached_type)?.rate_limit_reached_type ?? null,
    };
  }

  function quotaLimitReason(reading) {
    const reasons = {
      workspace_member_credits_depleted: "工作区成员额度已耗尽",
      workspace_owner_credits_depleted: "工作区所有者额度已耗尽",
      workspace_member_usage_limit_reached: "已达工作区成员用量上限",
      workspace_owner_usage_limit_reached: "已达工作区所有者用量上限",
      rate_limit_reached: "已达用量上限",
    };
    const type = reading?.rate_limit_reached_type;
    const limit = Object.hasOwn(reasons, type) ? reasons[type] : "";
    return [limit, reading?.spend_control_reached === true && "已达到支出限制"].filter(Boolean).join("，");
  }

  function quotaAssessment(reading, observedAt, updates = [], now = Date.now()) {
    const observed = Date.parse(observedAt);
    if (!Number.isFinite(observed) || observed > now) return "当前配额待核实";
    const denied = quotaDenial(reading);
    if (denied === true) {
      const reason = quotaLimitReason(reading);
      return reason ? "使用受限：" + reason : "上次使用受限，当前状态待复查";
    }
    const usage = usageSinceObservation(updates, observedAt);
    if (usage) return usage;
    if (QUOTA_COLUMNS.some(spec => reading[spec.reset] && quotaResetState(reading[spec.reset], now) === "passed")) return "";
    if (denied !== false && !QUOTA_COLUMNS.every(spec => quotaUsage(reading[spec.used]).known
        && quotaResetState(reading[spec.reset], now) === "future")) return "整体待核";
    return "";
  }

  const COVERED_USE_STATUS = "账号读数已覆盖最近使用";
  const AFTER_USE_NOTE = "有新使用，余量可能已变";
  function usageSinceObservation(updates, observedAt) {
    if (!observedAt) return "";
    const pending = updates.find(update => usageAfterReading(update, observedAt));
    if (pending) return pendingActivity(pending, observedAt);
    if (updates.some(update => update.coding_tasks > 0)) return "任务仍在运行，余量可能变化";
    return "";
  }

  function accountQuotaObservedAt(provider, row) {
    const identified = provider.key === "codex" ? typeof row.account_label === "string" && row.account_label.trim() && namedCodexObservation(row)
      : row.quota_observation?.source === "active_query" || row.quota_observation?.source === "claude_statusline";
    const observedAt = row.quota_observation?.observed_at;
    const dated = compareQuotaTimes(observedAt, row.updated_at) === 0;
    return identified && dated && Date.parse(observedAt) <= Date.now() ? observedAt : null;
  }

  function accountQuotaAssessment(provider, row) {
    const disabled = quotaAccountDisabled(provider, row);
    if (disabled === true) return "";
    if (disabled === null) return "停用状态待核实";
    if (row.account_state !== "known" || (quotaPresence(row) !== "in_use" && row.quota_source !== "account_action")
        || (row.quota_status && row.quota_status !== "current")) return "";
    return quotaAssessment(row, accountQuotaObservedAt(provider, row), row.quota_updates || []);
  }

  function pendingActivity(update, observedAt) {
    const exit = update.coverage_required_after;
    return Date.parse(exit) <= Date.now() && compareQuotaTimes(exit, observedAt) > 0
      ? pendingReason("legacy_task_exit") : AFTER_USE_NOTE;
  }

  function usageAfterReading(update, observedAt) {
    return [update.last_used_at, update.coverage_required_after].some(stamp =>
      Date.parse(stamp) <= Date.now() && (!observedAt || compareQuotaTimes(stamp, observedAt) > 0));
  }

  function reportRestriction(row) {
    if (quotaDenial(row) !== true) return false;
    // Spend limits and owner-level restrictions have independent remedies.
    if (row.spend_control_reached === true || ["workspace_owner_credits_depleted",
        "workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached", "unrecognized"]
        .includes(row.rate_limit_reached_type)) return true;
    return !extraWindows(row).some(w => w.used_pct === 100 && quotaResetState(w.resets_at, Date.now()) === "future")
      && !QUOTA_COLUMNS.some(spec => row[spec.used] === 100 && windowRecency(row, spec, Date.now()) === "future");
  }

  function comparisonException(provider, row) {
    const disabled = quotaAccountDisabled(provider, row);
    const notes = disabled === null ? ["停用状态待核实"] : [];
    if (!disabled && quotaPresence(row) !== "remembered" && (!row.quota_status || row.quota_status === "current")) {
      if (!accountQuotaObservedAt(provider, row)) notes.push("当前配额待核实");
      else {
        if (reportRestriction(row)) notes.push("使用受限");
        if (row.quota_updates?.some(update => update.usage_error && update.disabled !== true)) notes.push("使用记录未核实");
      }
    }
    return notes.join(" · ");
  }

  function accountCardQuota(profile, rows) {
    const local = latestCodexQuotaReading(profile);
    const accountAction = {reading: local, source: "账号操作记录", assessment: quotaAssessment(local, local?.observed_at)};
    const matches = (rows || []).filter(row => matchesCodexProfile(row, profile));
    let note = rows ? "总览未找到匹配的账号与工作区" : "总览配额尚未取得";
    if (matches.length) {
      if (matches.length !== 1 || !profile.id || codexProfile(matches[0])?.id !== profile.id) {
        note = "无法唯一匹配总览账号与工作区";
      } else {
        if (!namedCodexObservation(matches[0])) {
          const note = matches[0].quota_observation?.source === "codex_session"
            ? "总览会话日志的账号归属未核实" : "总览旧记录未注明可核实的账号来源";
          return {...accountAction, note, assessment: quotaAssessment(local, local?.observed_at, matches[0].quota_updates || [])};
        }
        const row = quotaDisplayReading({key:"codex"}, matches[0], rows);
        if (Number.isFinite(Date.parse(row.updated_at))) {
          const reading = {observed_at: row.updated_at, additional_windows:extraWindows(row)};
          for (const spec of QUOTA_COLUMNS) {
            reading[spec.used] = row[spec.used];
            reading[spec.reset] = row[spec.reset];
          }
          return {reading, source:quotaReadingSource(row), assessment: accountQuotaAssessment({key:"codex"}, row),
            machine: row.quota_source === "account_action" ? null : row.reading_from,
            note: row.quota_source !== "account_action" && row.presence === "remembered" ? "总览历史记录" : ""};
        }
        note = "总览未取得有效观测时间";
      }
    }
    return {...accountAction, note};
  }

  function quotaAccountDisabled(provider, account) {
    if (provider.key !== "codex" || account.account_state !== "known") return false;
    const matches = codexQuotaReadings.filter(profile => matchesCodexProfile(account, profile));
    if ((codexProfileStateKnown || Number.isFinite(codexOperatorCheckedAt)) && matches.length && (account.operator_disabled === undefined
        || !Number.isFinite(account.operator_checked_at) || codexOperatorCheckedAt >= account.operator_checked_at)) {
      return matches.some(profile => Boolean(profile.disabled));
    }
    if (typeof account.operator_disabled === "boolean") return account.operator_disabled;
    if (account.operator_disabled === null) return null;
    // Old quota payloads lack operator state. A Monitor-managed source cannot
    // be recommended until its matching profile arrives.
    if (typeof account.account_profile === "string" && account.account_profile.startsWith("monitor-")
        && (!codexProfileStateKnown || !matches.length)) return null;
    return matches.some(profile => Boolean(profile.disabled));
  }

  function windowRecency(account, spec, nowMs) {
    if (["historical", "access_denied", "unverified"].includes(account.quota_status)
        || (quotaPresence(account) === "remembered" && account.quota_source !== "account_action")) return "passed";
    return quotaResetState(account[spec.reset], nowMs);
  }

  function sortQuotaEntries(entries, now = Date.now() / 1000, order = quotaFilter) {
    if (order.sort === "default") return entries.slice();
    const readingValue = ({ provider, account }) => {
      const reading = quotaDisplayReading(provider, account);
      if (["observed", "observed_asc"].includes(order.sort)) {
        const observed = Date.parse(reading.updated_at);
        return Number.isFinite(observed) ? [order.sort === "observed" ? -observed : observed] : null;
      }
      const remaining = ["remaining", "remaining_desc"].includes(order.sort);
      const key = order.window + (remaining ? "_used_pct" : "_resets_at");
      const value = reading[key];
      if (typeof value !== "number" || !Number.isFinite(value)) return null;
      if (remaining) {
        if (!quotaUsage(value).known || reading.quota_status === "no_subscription") return null;
        const spec = order.window === "five_hour" ? QUOTA_WINDOW_5H : QUOTA_WINDOW_7D;
        const recency = windowRecency(reading, spec, now * 1000);
        // Restrictions qualify the row. They do not change the selected metric.
        return [{future: 0, unknown: 1, passed: 2}[recency], order.sort === "remaining_desc" ? value : -value];
      }
      return value > now ? [order.sort === "reset_desc" ? -value : value] : null;
    };
    return entries.map((entry, index) => ({ entry, index, value: readingValue(entry) }))
      .sort((a,b) => a.value === null ? (b.value === null ? a.index-b.index : 1)
        : b.value === null ? -1 : a.value[0]-b.value[0] || (a.value[1] || 0)-(b.value[1] || 0) || a.index-b.index)
      .map(item => item.entry);
  }

  function sortQuotaAccounts(provider, accounts, now = Date.now() / 1000) {
    return sortQuotaEntries(accounts.map(account => ({provider, account})), now).map(entry => entry.account);
  }

  function quotaMatches(provider, account) {
    if (quotaFilter.machine && !(account.machines || []).includes(quotaFilter.machine)) return false;
    if (quotaFilter.provider !== "all" && quotaFilter.provider !== provider.key) return false;
    const terms = quotaFilter.search.trim().toLowerCase().split(/\s+/).filter(Boolean);
    account = quotaDisplayReading(provider, account);
    const text = [account.account_label, account.account_id, account.account_profile, quotaAccountName(account),
      account.account_plan, quotaPlanLabel(account.account_plan, provider),
      ...(account.machines || [])]
      .filter(Boolean).join(" ").toLowerCase();
    return terms.every((term) => text.includes(term));
  }

  const QUOTA_SORT_DIRECTIONS = {
    usage: ["remaining_desc", "remaining"],
    reset: ["reset", "reset_desc"],
    observed: ["observed_asc", "observed"],
  };

  function quotaSortButtons() {
    return qs("#quota-accounts")?.querySelectorAll?.("button[data-quota-sort]") || [];
  }

  function syncQuotaSort(readings) {
    // The machine snapshot and account operations arrive independently.
    // A temporary fallback must not overwrite the requested comparison.
    const order = {...quotaFilter};
    const now = Date.now() / 1000;
    const available = (key, remaining) => !readings.length || readings.some(({provider, account}) =>
      account.quota_status !== "no_subscription" && provider.windows.some(spec =>
        spec.used === key + "_used_pct" && (remaining ? quotaUsage(account[spec.used]).known
          : Number.isFinite(account[spec.reset]) && account[spec.reset] > now)));
    const isBalance = key => QUOTA_SORT_DIRECTIONS.usage.includes(key);
    const byWindow = key => isBalance(key) || QUOTA_SORT_DIRECTIONS.reset.includes(key);
    const absent = key => byWindow(key) && !available(order.window, isBalance(key));
    if (absent(order.sort)) {
      const alternate = order.window === "five_hour" ? "seven_day" : "five_hour";
      if (available(alternate, isBalance(order.sort))) order.window = alternate;
      else order.sort = "default";
    }
    // Either metric may have data without its partner. Let a change of
    // metric reach a usable window even when the current one has no values.
    for (const option of qs("#quota-window")?.options || []) {
      option.disabled = byWindow(order.sort) && !available(option.value, isBalance(order.sort));
    }
    for (const option of qs("#quota-sort")?.options || []) {
      option.disabled = byWindow(option.value) && !["five_hour", "seven_day"].some(key => available(key, isBalance(option.value)));
    }
    if (qs("#quota-window-control")) qs("#quota-window-control").hidden = !byWindow(order.sort);
    const clear = qs("#quota-clear");
    if (clear) clear.hidden = Object.entries(defaultQuotaFilter).every(([key, value]) => quotaFilter[key] === value);
    const weekly = qs("#quota-most-weekly");
    if (weekly) weekly.hidden = !available("seven_day", true) || order.window === "seven_day" && order.sort === "remaining_desc";
    ["window", "sort"].forEach(key => {
      const select = qs("#quota-" + key);
      if (select) select.value = order[key];
    });
    quotaSortButtons().forEach(button => {
      const directions = QUOTA_SORT_DIRECTIONS[button.dataset.quotaSort];
      button.disabled = Boolean(button.dataset.quotaWindow && !available(button.dataset.quotaWindow, button.dataset.quotaSort === "usage"));
      const active = directions.includes(order.sort)
        && (!button.dataset.quotaWindow || button.dataset.quotaWindow === order.window);
      const ascending = ["remaining", "observed_asc", "reset"].includes(order.sort);
      const heading = button.closest?.("th") || button.parentNode;
      if (active || !button.previousElementSibling) heading.setAttribute("aria-sort", active ? (ascending ? "ascending" : "descending") : "none");
      button.querySelector(".quota-sort-icon").textContent = active ? (ascending ? "↑" : "↓") : button.disabled ? "" : "↕";
    });
    return order;
  }

  function comparingResetCredits() {
    return quotaFilter.credits && ["all","codex"].includes(quotaFilter.provider);
  }

  function quotaColumnCount() {
    if (qs("#quota-machine")) return comparingResetCredits() ? 9 : 8;
    return comparingResetCredits() ? 10 : 9;
  }

  function bindQuotaExplorer() {
    const explorer = qs("#quota-explorer");
    if (!explorer || boundQuotaExplorer === explorer) return;
    boundQuotaExplorer = explorer;
    const diagnostics = qs("#quota-show-diagnostics");
    diagnostics?.addEventListener("change", () => {
      for (const details of qs("#quota-accounts").querySelectorAll("[data-routine]")) {
        if (!diagnostics.checked) details.open = false;
        details.hidden = !diagnostics.checked;
      }
    });
    const compare = qs("#quota-compare-credits");
    compare?.addEventListener("change", () => {
      creditsChosen = true;
      quotaFilter.credits = compare.checked;
      renderQuotaAccounts(renderedQuotaRateLimits);
    });
    qs("#quota-most-weekly")?.addEventListener("click", () => {
      quotaFilter.window = "seven_day";
      quotaFilter.sort = "remaining_desc";
      renderQuotaAccounts(renderedQuotaRateLimits);
    });
    quotaSortButtons().forEach(button => button.addEventListener("click", () => {
      const directions = QUOTA_SORT_DIRECTIONS[button.dataset.quotaSort];
      const shown = qs("#quota-sort")?.value;
      const sameWindow = !button.dataset.quotaWindow || button.dataset.quotaWindow === qs("#quota-window")?.value;
      const initial = button.dataset.quotaSort === "observed" ? directions[1] : directions[0];
      quotaFilter.sort = sameWindow && directions.includes(shown)
        ? directions[1 - directions.indexOf(shown)] : initial;
      if (button.dataset.quotaWindow) quotaFilter.window = button.dataset.quotaWindow;
      renderQuotaAccounts(renderedQuotaRateLimits);
    }));
    const search = qs("#quota-search");
    const buttons = explorer.querySelectorAll("[data-quota-provider]");
    const machine = qs("#quota-machine");
    machine?.addEventListener("change", () => { quotaFilter.machine = machine.value; refresh(); });
    qs("#client-quota-accounts")?.addEventListener?.("accounts-loaded", () => renderQuotaAccounts(renderedQuotaRateLimits));
    search.value = quotaFilter.search;
    ["window", "sort"].forEach((key) => {
      const select = qs("#quota-" + key);
      if (!select) return;
      select.value = quotaFilter[key];
      select.addEventListener("change", () => {
        // An explicit change adopts the other control as currently displayed.
        quotaFilter.window = qs("#quota-window").value;
        quotaFilter.sort = qs("#quota-sort").value;
        renderQuotaAccounts(renderedQuotaRateLimits);
      });
    });
    buttons.forEach((button) => button.setAttribute("aria-pressed",
      String(button.dataset.quotaProvider === quotaFilter.provider)));
    const refresh = () => {
      buttons.forEach((button) => button.setAttribute("aria-pressed",
        String(button.dataset.quotaProvider === quotaFilter.provider)));
      renderQuotaAccounts(renderedQuotaRateLimits);
    };
    buttons.forEach((button) => button.addEventListener("click", () => {
      quotaFilter.provider = button.dataset.quotaProvider;
      refresh();
    }));
    search.addEventListener("input", () => {
      quotaFilter.search = search.value;
      refresh();
    });
    qs("#quota-clear").addEventListener("click", () => {
      Object.assign(quotaFilter, defaultQuotaFilter);
      search.value = "";
      refresh();
    });
  }

  function quotaPresence(account) {
    // Older API payloads have no presence field and contain only live data, so
    // retain the prior rendering instead of matching nothing and emptying the
    // table.
    return account.presence === undefined ? "in_use" : account.presence;
  }

  function quotaFailureMatchesAccount(failure, account, accounts = []) {
    if (!failure || !account || !failure.machine || !(account.machines || []).includes(failure.machine)) {
      return false;
    }
    const failureId = typeof failure.account_id === "string" && failure.account_id ? failure.account_id : null;
    const failureLabel = typeof failure.account_label === "string" && failure.account_label
      ? failure.account_label.toLowerCase() : null;
    // A machine-only failure can be kept compatible for a machine with one
    // live account, but cannot be projected onto one of several account rows.
    if (!failureId && !failureLabel) {
      const candidates = accounts.filter((candidate) => quotaPresence(candidate) === "in_use"
        && (candidate.machines || []).includes(failure.machine));
      return candidates.length === 1 && candidates[0] === account;
    }
    const accountId = typeof account.account_id === "string" && account.account_id ? account.account_id : null;
    const accountLabel = typeof account.account_label === "string" && account.account_label
      ? account.account_label.toLowerCase() : null;
    return (!failureId || failureId === accountId) && (!failureLabel || failureLabel === accountLabel);
  }

  function codexSessionAccountLabel(account) {
    return account ? `账号：${account.name} · ${account.email}` : "账号归属未记录或冲突";
  }

  function renderQuotaSettings(rateLimits) {
    const settings = qs("#quota-auto-settings");
    if (!settings) return;
    const accounts = rateLimits?.codex?.accounts || [];
    const machines = [...new Set(accounts.flatMap(row => row.machines || []))].sort();
    for (const machine of machines) {
      let group = Array.from(settings.querySelectorAll("[data-quota-settings-machine]")).find(node => node.dataset.quotaSettingsMachine === machine);
      if (!group) {
        group = document.createElement("details");
        group.dataset.quotaSettingsMachine = machine;
        const title = document.createElement("summary");
        title.textContent = machine;
        const status = document.createElement("p");
        status.dataset.nativeQuotaStatus = "";
        const content = document.createElement("div");
        group.append(title, status, content);
        settings.appendChild(group);
        group.addEventListener("toggle", () => {
          if (group.open && !content.childNodes.length) content.appendChild(createQuotaSettingsPanel(machine));
        });
      }
      const status = group.querySelector("[data-native-quota-status]");
      const native = accounts.flatMap(row => {
        const observedAt = !row.quota_status || row.quota_status === "current"
          ? accountQuotaObservedAt({key: "codex"}, row) : null;
        return quotaUpdateCycles(row, observedAt)
          .filter(({update}) => update.machine === machine && update.native)
          .map(cycle => quotaCycleStatus(cycle, observedAt));
      });
      status.hidden = !native.length;
      status.textContent = native.length ? "原生 Codex 最近一次调度 · " + native.join("；") : "";
    }
  }

  function createQuotaSettingsPanel(machine) {
    const panel = document.createElement("section");
    const intro = document.createElement("p");
    const form = document.createElement("div");
    const notice = document.createElement("p");
    notice.setAttribute("role", "status");
    const read = document.createElement("button"), save = document.createElement("button");
    read.type = save.type = "button";
    read.className = save.className = "btn";
    read.textContent = "更新设置状态"; save.textContent = "保存自动查询设置";
    panel.append(intro, form, save, read, notice);
    let state = null, busy = false;
    async function request(options) {
      const response = await fetch(`/api/quota-settings${options ? "" : "?machine=" + encodeURIComponent(machine)}`, {
        headers: {"Content-Type": "application/json", "X-Agent-Monitor": "action"},
        signal: AbortSignal.timeout(30000), ...options,
      });
      const value = await response.json();
      if (!response.ok) {
        const error = new Error(value.error || "设置未能确认");
        error.rejected = response.status >= 400 && response.status < 500;
        throw error;
      }
      return value;
    }
    const nativeLabel = row => row.source === "default" ? "原生 Codex 默认目录" : "原生 Codex 服务指定目录";
    function render(value) {
      state = value; form.textContent = "";
      intro.hidden = false;
      const nativePolicy = value.native_codex_quota_after_use_since
        ? "原生 Codex 有新使用且缺少对应读数时，才按周期查询。"
        : "原生 Codex 按固定周期查询。";
      intro.textContent = nativePolicy + `下列账号每 ${Math.round(value.interval_seconds / 60)} 分钟可查询一次配额，使用 ${machine} 的 Agent Monitor 路由桥，不发送消息。`;
      const followLabel = document.createElement("label"), follow = document.createElement("input");
      follow.type = "checkbox"; follow.dataset.followRunning = ""; follow.checked = Boolean(value.follow_running);
      followLabel.append(follow, document.createTextNode(" 自动跟随运行中的 codex-account 账号（含以后新增的账号）"));
      const followLine = document.createElement("p"); followLine.append(followLabel); form.append(followLine);
      const explanation = document.createElement("p");
      explanation.textContent = "只跟随新版启动器登记的任务，最后一个任务退出后停止跟随。固定勾选后，空闲时也按周期查询。原生登录也登记在下方时，固定勾选或正在跟随的任务可让已授权的暂停按周期复查。";
      form.append(explanation);
      if (typeof value.follow_used === "boolean") {
        const used = document.createElement("input"), label = document.createElement("label"), line = document.createElement("p");
        used.type = "checkbox"; used.dataset.followUsed = ""; used.checked = value.follow_used;
        label.append(used, document.createTextNode(" 按使用和窗口变化更新配额"));
        line.appendChild(label); form.appendChild(line);
        const scope = document.createElement("p");
        scope.textContent = "这台机器上现在和以后注册的账号有使用记录时生效。持续使用按正常周期更新，短任务退出后仍会补齐读数，已知配额窗口重置后再取新值。其余时间保留上次可信读数。停用的账号跳过，已暂停的查询按原规则恢复。";
        form.appendChild(scope);
      }
      const renewalHelp = document.createElement("p");
      renewalHelp.textContent = "可为指定账号授权自动续期。该账号自动查询遇到 token_expired 时，系统可用同一凭据来源和已核实的出口刷新一次认证，保存同身份凭据后复验一次配额。失败时保留暂停，可在此撤销授权。";
      if (value.unavailable_renewals) {
        const unavailable = document.createElement("p");
        unavailable.textContent = `有 ${value.unavailable_renewals} 个已授权的账号或凭据来源当前无法匹配。保存自动查询设置即可撤销这些授权，原来源恢复后也需重新授权。`;
        form.append(unavailable);
      }
      if (value.native_renewal || value.accounts.some(row => row.renewal_key)) form.append(renewalHelp);
      if (value.native_renewal) {
        const row = value.native_renewal;
        const line = document.createElement("p"), label = document.createElement("label"), renewal = document.createElement("input");
        renewal.type = "checkbox"; renewal.dataset.quotaRenewal = ""; renewal.dataset.nativeRenewal = "";
        renewal.value = row.renewal_key; renewal.checked = row.renewal_enabled;
        label.append(renewal, document.createTextNode(` 允许 ${nativeLabel(row)} 的 ${row.account_label}（${row.account_id}）在认证过期时自动续期`));
        line.append(label, document.createElement("br"), document.createTextNode("沿用原生查询周期。只更新此登录文件，不增加查询账号。"));
        form.append(line);
      }
      if (value.unavailable_replacements) {
        form.append(document.createTextNode(`有 ${value.unavailable_replacements} 项替换凭据复验授权已无法匹配来源，保存后将撤销。`));
      }
      for (const row of value.accounts) {
        const label = document.createElement("label"), checkbox = document.createElement("input");
        checkbox.type = "checkbox"; checkbox.dataset.quotaProfile = ""; checkbox.value = row.key; checkbox.checked = row.enabled;
        label.appendChild(checkbox);
        const running = Number(row.running_tasks || 0);
        const activity = running ? `${running} 个任务运行中` : "未检测到运行任务";
        const following = row.eligibility_error ? " · " + row.eligibility_error
          : row.disabled === null ? " · 停用状态未核实，跳过" : row.disabled ? " · 已停用，跳过"
          : currentPeerCoverage(row) ? " · 同账号在其他机器取得的读数可用至 " + coverageExpiry(row)
          : value.follow_running && running ? " · 自动跟随中"
          : row.usage_pending ? " · " + (pendingReason(row.usage_pending_reason) || "使用后的读数待更新") : "";
        label.appendChild(document.createTextNode(` ${row.account_label} · ${row.profile} — ${activity}${following}`));
        if (row.activity_checked_at) {
          const observed = document.createElement("small");
          observed.textContent = `（检测于 ${new Date(row.activity_checked_at).toLocaleTimeString()}）`;
          label.append(observed);
        }
        if (row.activity_error) label.append(document.createTextNode(` · ${row.activity_error}`));
        const line = document.createElement("p"); line.appendChild(label); form.appendChild(line);
        if (row.renewal_key) {
          const renewalLabel = document.createElement("label"), renewal = document.createElement("input");
          renewal.type = "checkbox"; renewal.dataset.quotaRenewal = ""; renewal.value = row.renewal_key;
          renewal.checked = row.renewal_enabled;
          const updateEligibility = () => {
            renewal.disabled = !checkbox.checked && !follow.checked;
            replacement.disabled = renewal.disabled;
            if (renewal.disabled) { renewal.checked = false; replacement.checked = false; }
          };
          const replacement = document.createElement("input");
          if ("replacement_enabled" in row) {
            replacement.type = "checkbox"; replacement.dataset.quotaReplacement = ""; replacement.value = row.renewal_key;
            replacement.checked = row.replacement_enabled;
            const permission = document.createElement("label");
            permission.append(replacement, document.createTextNode(` 允许 ${row.profile} 在凭据被拒并更换后自动复验一次配额`));
            line.append(document.createElement("br"), permission);
          }
          updateEligibility();
          checkbox.addEventListener("change", updateEligibility);
          follow.addEventListener("change", updateEligibility);
          renewalLabel.append(renewal, document.createTextNode(` 允许 ${row.profile} 在认证过期时自动续期`));
          line.append(document.createElement("br"), renewalLabel);
        }
      }
      if (!value.accounts.length) {
        const empty = document.createElement("p"); empty.textContent = "这台机器尚未发现额外登录账号。上方选项同样适用于以后注册的账号。"; form.append(empty);
      }
      save.hidden = false;
    }
    async function refresh() {
      if (busy) return;
      busy = true; read.disabled = save.disabled = true;
      notice.textContent = "正在读取设置…";
      try { render(await request()); notice.textContent = ""; }
      catch (error) { state = null; notice.textContent = error.message; }
      finally { busy = false; read.disabled = false; save.disabled = !state; }
    }
    form.addEventListener("change", () => { notice.textContent = "有未保存的设置。"; });
    read.addEventListener("click", refresh);
    save.addEventListener("click", async () => {
      if (busy || !state) return;
      const selected = Array.from(form.querySelectorAll("input[data-quota-profile]:checked")).map(node => node.value).sort();
      const previous = state.accounts.filter(row => row.enabled).map(row => row.key).sort();
      const follow_running = form.querySelector("[data-follow-running]").checked;
      const usedControl = form.querySelector("[data-follow-used]");
      const follow_used = usedControl?.checked;
      const renewals = Array.from(form.querySelectorAll("[data-quota-renewal]:checked"), node => node.value).sort();
      const sources = state.native_renewal
        ? [...state.accounts, {...state.native_renewal, profile:nativeLabel(state.native_renewal)}] : state.accounts;
      const previousRenewals = sources.filter(row => row.renewal_enabled).map(row => row.renewal_key).sort();
      const replacements = Array.from(form.querySelectorAll("[data-quota-replacement]:checked"), node => node.value).sort();
      const previousChecks = state.accounts.filter(row => row.replacement_enabled).map(row => row.renewal_key).sort();
      if (!state.unavailable_replacements && JSON.stringify(replacements) === JSON.stringify(previousChecks)
          && !state.unavailable_renewals && follow_running === Boolean(state.follow_running) && follow_used === state.follow_used && JSON.stringify(selected) === JSON.stringify(previous)
          && JSON.stringify(renewals) === JSON.stringify(previousRenewals)) { notice.textContent = "设置未变化。"; return; }
      busy = true; read.disabled = save.disabled = true;
      let submitted = false;
      try {
        let confirmation;
        if (selected.some(key => !previous.includes(key)) || (follow_running && !state.follow_running) || (follow_used && !state.follow_used)
            || renewals.some(key => !previousRenewals.includes(key)) || replacements.some(key => !previousChecks.includes(key))) {
          const rows = sources.filter(row => selected.includes(row.key) || renewals.includes(row.renewal_key) || replacements.includes(row.renewal_key));
          confirmation = await window.AgentMonitor.previewUpstream?.(
            rows.map(row => ({email: row.account_label, account_id: row.account_id, profile: row.profile,
              fixed: selected.includes(row.key), renewal: renewals.includes(row.renewal_key), replacement: replacements.includes(row.renewal_key)})),
            {approval_action: "quota-settings", approval_scope: [machine, ...selected, ...(follow_running ? ["follow-running"] : []), ...(follow_used ? ["follow-used"] : []), ...renewals.map(key => "renew:" + key), ...replacements.map(key => "replace:" + key)], approval_expected: state.revision, approval_machine: machine});
          if (!confirmation) { notice.textContent = "已取消，设置未改变。"; return; }
        }
        submitted = true;
        render(await request({method: "POST", body: JSON.stringify({machine, revision: state.revision, selected, follow_running, follow_used, renewals, replacements, confirmation})}));
        notice.textContent = `设置已保存。${renewals.length} 个凭据来源已授权自动续期，${replacements.length} 个账号已授权替换凭据复验。关闭查询或撤销续期后，已发出的请求会完成。`;
      } catch (error) {
        notice.textContent = submitted && !error.rejected ? "保存结果未确认；请先更新设置状态，勿重复提交。" : error.message;
        if (submitted) state = null;
      } finally { busy = false; read.disabled = false; save.disabled = !state; }
    });
    refresh();
    return panel;
  }

  function renderQuotaAccounts(rateLimits, options = {}) {
    const table = qs("#quota-accounts");
    const credits = qs("#quota-compare-credits");
    if (credits) {
      if (qs("#quota-machine") && !creditsChosen) {
        const codex = QUOTA_PROVIDERS.find(p => p.key === "codex");
        quotaFilter.credits = (rateLimits?.codex?.accounts || []).some(a =>
          Number.isInteger(quotaDisplayReading(codex,a).reset_credits?.available_count));
      }
      credits.checked = quotaFilter.credits;
      qs("#quota-credits-control").hidden = !["all","codex"].includes(quotaFilter.provider);
      qs("#quota-credits-heading").hidden = !comparingResetCredits();
    }
    if (!table) {
      return;
    }
    const viewport = {
      left: Number.isFinite(window.scrollX) ? window.scrollX : 0,
      top: Number.isFinite(window.scrollY) ? window.scrollY : 0,
    };
    if ("sync" in options) {
      quotaSourceSync = new Map((options.sync?.machines || []).map(item => [item.name, item]));
    }
    renderedQuotaRateLimits = rateLimits;
    bindQuotaExplorer();
    const history = qs("#quota-past-accounts");
    const rememberedExpanded = options.rememberedExpanded ?? (history ? !history.hidden : initialQuotaHistoryExpanded);
    const active = document.activeElement;
    const focusedAction = active?.closest?.(".quota-account-links button[data-reader-state]");
    const observation = active?.closest?.(".quota-observation-details")
      || focusedAction?.closest("tr")?.querySelector(".quota-observation-details");
    const focusedObservation = observation?.dataset.observationKey;
    const focusedTooltip = document.activeElement?.dataset?.quotaTooltipKey;
    const openTooltip = table.querySelector?.('[data-quota-tooltip-key][aria-expanded="true"]')?.dataset.quotaTooltipKey;
    const openObservations = new Set(Array.from(table.querySelectorAll?.(".quota-observation-details[open]") || [])
      .filter((node) => node.tagName === "DETAILS").map((node) => node.dataset.observationKey));
    // Keep recovery cards alive across snapshot redraws, including an in-flight check.
    const previousDiagnostics = new Map(Array.from(table.tBodies)
      .filter(body => body.quotaDiagnostics).map(body => [body.quotaDiagnostics.provider, body]));
    const focusedRecovery = document.activeElement?.closest?.(".quota-failure-details") ? document.activeElement : null;
    // Only the bodies are ours; the header row is in the markup.
    Array.from(table.tBodies).forEach((body) => body.remove());

    const remembered = [];
    const currentEntries = [];
    let pendingStatus = 0;
    const unavailable = [];
    const count = qs("#quota-match-count");
    const nativeEntries = qs("#quota-machine") ? clientQuotaEntries(qs("#client-quota-accounts"), rateLimits) : [];
    const clients = nativeEntries.filter(entry => !entry.account.disabled);
    const disabledClients = nativeEntries.filter(entry => entry.account.disabled);
    QUOTA_PROVIDERS.forEach((provider) => {
      const block = rateLimits?.[provider.key];
      const sourceAccounts = block?.accounts || [];
      if (!sourceAccounts.length) {
        unavailable.push(quotaUnavailableBody(provider, block?.refresh_errors?.length
          ? "暂未取得配额读数，可点击刷新重试；原因见采集详情。" : block?.unavailable_reason));
        return;
      }
      if (quotaFilter.provider !== "all" && quotaFilter.provider !== provider.key) return;
      if (!sourceAccounts.some((account) => account.account_state === "known")) {
        unavailable.push(quotaUnavailableBody(provider,
          "机器观测见“采集与诊断”，不能据此选择可用账号。", "无已识别账号"));
        return;
      }
      sourceAccounts.filter((account) => account.account_state === "known" && quotaMatches(provider, account))
        .forEach((account) => {
          const disabled = quotaAccountDisabled(provider, account);
          if (quotaPresence(account) === "remembered" || disabled) remembered.push({provider, account});
          else if (quotaPresence(account) === "in_use") {
            if (disabled === null) pendingStatus++;
            currentEntries.push({provider, account});
          }
        });
    });

    // History has its own readings. Expanding it must not reconfigure the
    // active comparison or make an unavailable sort look meaningful.
    const group = currentEntries.length || clients.length ? currentEntries : remembered;
    const readings = group.map(({provider, account}) => ({
      provider, account:quotaDisplayReading(provider, account)
    }));
    const applicable = readings.filter(({provider, account}) => account.quota_status !== "no_subscription"
      && provider.windows.some(spec => spec.key === "5h"));
    const missing = applicable.length > 0 && applicable.length === readings.length
      && applicable.every(({account}) => !quotaUsage(account.five_hour_used_pct).known);
    const missingReset = missing && applicable.every(({account}) =>
      quotaResetState(account.five_hour_resets_at, Date.now()) === "unknown");
    table.dataset.shortUnknown = String(missing && (!qs("#quota-machine") || missingReset));
    table.dataset.shortResetUnknown = String(missingReset);
    const status = qs("#quota-window-status");
    if (status) {
      status.hidden = !missing;
      status.textContent = missing ? (currentEntries.length ? "当前账号" : "历史账号")
        + " · 5 小时余量暂无读数" + (missingReset ? "，重置时间未知" : "") : "";
    }
    const order = syncQuotaSort(readings);
    // The two period shortcuts describe the standard windows only.
    const historyOnly = !currentEntries.length && !clients.length && !remembered.length && disabledClients.length > 0;
    const clientOnly = historyOnly || (!currentEntries.length && clients.length > 0);
    const sortControl = qs("#quota-sort")?.closest?.("label");
    if (sortControl) sortControl.hidden = historyOnly;
    if (clientOnly) {
      qs("#quota-window-control").hidden = true;
      qs("#quota-most-weekly").hidden = true;
    }
    for (const button of quotaSortButtons()) {
      button.hidden = historyOnly || (clientOnly && Boolean(button.dataset.quotaWindow));
      if (button.hidden) button.closest?.("th")?.removeAttribute("aria-sort");
    }
    const updateWindowGuide = expanded => {
      const entries = expanded ? currentEntries.concat(remembered) : currentEntries;
      const channelNotice = qs("#quota-channel-pause");
      if (channelNotice) {
        channelNotice.hidden = !codexSharedPause || !entries.some(({provider, account}) =>
          provider.key === "codex" && codexProfile(account)?.id && quotaAccountDisabled(provider, account) === false);
        if (!channelNotice.hidden) {
          const matches = [...quotaMachineStates.values()].filter(state => state?.pause?.id
            && state.pause.id !== "unreadable" && state.pause.id === codexSharedPause.id);
          const status = matches.length === 1 && !matches[0].active && matches[0].transport_recheck;
          const waiting = status?.grant === "enabled" && status.state === "awaiting_cycle";
          const afterUse = status?.state === "native_after_use" && quotaRecheckSummary(matches[0]).automatic;
          const machine = matches.length === 1 ? matches[0].machine : "账号管理所在机器";
          channelNotice.querySelector("span").textContent = `${machine} 的 Codex 查询通道已暂停，托管账号暂不能手动刷新。`
            + (isPostSendPause(codexSharedPause) ? "原消息已发送，请从恢复卡补读配额。"
              : waiting ? "可等待原账号在正常采集时复查。"
              : afterUse ? "原机有新的使用记录且缺少对应读数时，才会按周期复查。"
              : status?.state === "unsupported_client" ? "客户端兼容性未核验，本次不会定时复查。" : "");
        }
      }
    };
    updateWindowGuide(rememberedExpanded);
    if (count) {
      const historical = disabledClients.length || remembered.some(({ provider, account }) => quotaAccountDisabled(provider, account))
        ? "已停用与历史" : "历史";
      const checking = new Set(currentEntries.filter(({ provider }) => provider.key === "codex")
        .flatMap(({ account }) => account.machines || []).filter(machine => quotaMachinePending.has(machine)));
      let summary = `当前 ${currentEntries.length + clients.length - pendingStatus} 个 · ${historical} ${remembered.length + disabledClients.length} 个`;
      if (pendingStatus) summary += ` · 停用状态待核 ${pendingStatus} 个`;
      if (checking.size) summary += ` · 正在核对 ${checking.size} 台机器的自动查询暂停状态，可继续筛选和排序。`;
      if (count.textContent !== summary) count.textContent = summary;
    }
    if (currentEntries.length || clients.length) {
      const body = document.createElement("tbody");
      const entries = sortQuotaEntries(currentEntries, undefined, order);
      const rows = clients.length ? sortCombined(entries, clients, order) : entries;
      for (const entry of rows) body.appendChild(entry.client ? clientQuotaRow(entry) : quotaAccountRow(entry.provider,entry.account));
      table.appendChild(body);
    }
    unavailable.forEach(body => table.appendChild(body));
    renderQuotaMachineRecords(rateLimits);
    appendRememberedAccounts(table, sortQuotaEntries(remembered, undefined, order).concat(disabledClients), rememberedExpanded, updateWindowGuide);
    if (remembered.length || disabledClients.length) initialQuotaHistoryExpanded = false;
    if (!nativeEntries.length && !currentEntries.length && !remembered.length && (quotaFilter.machine || quotaFilter.provider !== "all" || quotaFilter.search.trim())) {
      const body = document.createElement("tbody");
      body.className = "quota-filter-empty";
      const cell = document.createElement("td");
      cell.colSpan = quotaColumnCount();
      cell.textContent = "没有匹配的账号，可清空筛选。";
      const row = document.createElement("tr");
      row.appendChild(cell);
      body.appendChild(row);
      table.appendChild(body);
    }
    const diagnosticsControl = qs("#quota-diagnostics-control");
    if (diagnosticsControl) diagnosticsControl.hidden = !table.querySelector("[data-routine]");
    const isOverview = Boolean(qs('#quota-explorer'));
    QUOTA_PROVIDERS.forEach((provider) => {
      if (isOverview) return;
      const failures = rateLimits?.[provider.key]?.refresh_errors || [];
      const previous = previousDiagnostics.get(provider.key);
      if (failures.length || previous?.quotaDiagnostics.entries.some(record => record.panel)) {
        table.appendChild(quotaFailureDetails(provider, failures, previous, rateLimits?.codex?.accounts));
      }
    });
    Array.from(table.querySelectorAll?.(".quota-observation-details") || []).forEach((node) => {
      if (node.tagName === "DETAILS") {
        node.open = openObservations.has(node.dataset.observationKey);
        if (node.open) node.hidden = false;
      }
      if (focusedObservation && node.dataset.observationKey === focusedObservation) {
        const action = focusedAction && Array.from(node.closest("tr").querySelectorAll("[data-reader-state]"))
          .find(button => button.dataset.readerState === focusedAction.dataset.readerState);
        const target = action && !action.disabled && (node.open || !node.contains(action))
          ? action : node.querySelector("summary");
        target?.focus({ preventScroll: true });
      }
    });
    if (focusedRecovery && table.contains?.(focusedRecovery)) focusedRecovery.focus?.({preventScroll:true});
    if (focusedTooltip || openTooltip) {
      Array.from(table.querySelectorAll?.("[data-quota-tooltip-key]") || []).forEach((button) => {
        if (button.dataset.quotaTooltipKey === focusedTooltip) button.restoreQuotaTooltipFocus?.();
        if (button.dataset.quotaTooltipKey === openTooltip) button.openQuotaTooltip?.();
      });
    }
    renderQuotaSignedOut(rateLimits);
    updateSyncOverviewLink();
    document.dispatchEvent?.(new Event("agent-monitor:quota-rendered"));
    window.scrollTo?.({ left: viewport.left, top: viewport.top, behavior: "auto" });
  }

  function codexPauseTarget(pauseId) {
    if (!pauseId || pauseId === "unreadable") return null;
    const matches = (renderedQuotaRateLimits?.codex?.refresh_errors || [])
      .filter((failure) => failure.pause?.id === pauseId);
    const machines = new Set(matches.map(failure => failure.machine));
    if (!matches.length || machines.size !== 1 || !matches[0].machine) return null;
    // The destination is the machine-wide pause card. Its read-only status
    // resolves the recovery account; affected accounts are not probe targets.
    return matches[0];
  }

  function showCodexPauseRecovery(pauseId) {
    if (!codexPauseTarget(pauseId)) return false;
    const entries = Array.from(document.querySelectorAll("[data-codex-pause-id]"))
      .filter((entry) => entry.dataset.codexPauseId === pauseId);
    if (entries.length !== 1) return false;
    const entry = entries[0];
    for (let parent = entry.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === "DETAILS") parent.open = true;
    }
    entry.scrollIntoView({block: "center"});
    entry.focus({preventScroll: true});
    return true;
  }

  function quotaFailureKind(reason, queryState) {
    // Only called for entries in refresh_errors. A later snapshot can retain
    // an error alongside the previous successful attempt's state.
    if (queryState === "succeeded") return "conflict";
    if (queryState === "pending") return "pending";
    if (queryState === "paused") return "paused";
    if (queryState === "blocked" || queryState === "skipped") return "skipped";
    const text = String(reason || "");
    if (text.startsWith("本轮前序机器查询异常；本机尚未尝试")) return "skipped";
    if (text.startsWith("本轮同服务账号已有失败")) return "skipped";
    if (text.startsWith("本机已暂停该服务的自动请求")) return "paused";
    if (text.startsWith("同一服务已有操作，本次未发出请求。")) return "busy";
    return "error";
  }

  function pendingEgressCheck(item) {
    const check = item.egress_recheck;
    const skip = item.refresh_skip;
    return check?.outcome === "pending" && Date.parse(check.expires_at) > Date.now()
      && item.query_state === "skipped" && skip?.dispatch === "not_started"
      && skip.guard_reason === "automatic_route_changed"
      && check.triggered_at === (item.skip_checked_at || skip.checked_at);
  }

  function egressNotice(item) {
    const skip = item.refresh_skip;
    if (pendingEgressCheck(item)) return "网络配置变更，待自动复查";
    if (skip?.reason === "china") return "检测到中国出口，本轮未更新";
    if (skip?.reason === "unknown") return "未确认出口地区，本轮未更新";
    if (skip?.guard_reason === "automatic_route_changed") {
      return item.egress_recheck?.outcome === "route_changed"
        && item.egress_recheck.checked_at === (item.skip_checked_at || skip.checked_at)
        ? "复查时网络配置再次变更，等正常周期" : "网络配置变更，本轮未更新";
    }
    if (skip?.guard_reason === "automatic_admission_expired") return "出口检查已过期，本轮未更新";
    if (skip?.guard_reason === "automatic_route_unobserved") return "未核实当前线路，本轮未更新";
    if (skip?.guard_reason === "automatic_admission_missing") return "未找到出口检查记录，本轮未更新";
    return "出口检查后已跳过";
  }

  function egressFacts(item) {
    const skip = item.refresh_skip, check = item.egress_recheck;
    const categories = {dns:"DNS", proxy:"代理设置", address:"网络地址", link:"网络连接",
      mdns_debug:"mDNSResponder 调试状态", settings:"系统网络设置", routing:"路由或网卡", mixed:"多类网络设置", other:"其他网络设置"};
    const current = [], history = [];
    const change = category => Object.hasOwn(categories, category) ? categories[category] : "类别未记录";
    if (skip?.guard_reason === "automatic_route_changed") {
      current.push("本机收到网络配置变更通知（" + change(skip.network_change) + "），上次出口检查已失效。公网出口是否改变尚未核实。");
    }
    if (skip && item.query_state === "skipped") {
      if (skip.dispatch === "not_started") {
        const stage = skip.reader_stage === "preparation" ? "准备查询进程时停止，"
          : skip.reader_stage === "initial_check" ? "首次检查出口时停止，" : "";
        current.push(stage + "该账号本次未发出额度查询。");
      } else {
        const stage = skip.reader_stage === "after_start" ? "查询进程启动后才发现出口检查失效。" : "";
        current.push(stage + "无法确认该账号是否已发出查询，不提前重发。");
      }
    }
    if (check?.triggered_at) {
      const skippedAt = item.skip_checked_at || skip?.checked_at;
      // A recheck that was itself interrupted belongs to the current skip.
      const separate = skip && (!skippedAt || (check.triggered_at !== skippedAt && check.checked_at !== skippedAt));
      const facts = separate ? history : current;
      const when = check.checked_at ? formatDate(check.checked_at) + " " : "";
      if (check.triggered_at !== skippedAt) {
        facts.push(formatDate(check.triggered_at) + " 本机收到网络配置变更通知（" + change(check.network_change) + "）。");
      }
      if (pendingEgressCheck(item)) {
        const start = check.eligible_at ? formatDate(check.eligible_at) + " 起，" : "";
        facts.push(start + "若仍需更新，后续采集可提前自动复查一次出口。暂无复查结果，无需操作。");
      } else if (check.outcome === "unconfirmed" || check.outcome === "pending") {
        facts.push("未核实提前复查的结果，后续按正常采集规则判断。");
      } else if (check.outcome === "admitted") {
        facts.push(when + "出口复查通过。" + (check.observed_at
          ? formatDate(check.observed_at) + " 已取得新额度读数。" : "未核实本次是否取得新额度读数。"));
      } else if (check.outcome === "not_run") {
        facts.push(when + "本次未对该账号提前查询，后续按正常采集规则判断。");
      } else if (["china", "unknown", "route_changed"].includes(check.outcome)) {
        const reason = {china:"检测到中国出口", unknown:"未确认出口地区", route_changed:"出口检查失效"}[check.outcome];
        facts.push(when + "提前复查时" + reason + "，不再提前重试，等待正常采集周期。");
      }
    }
    return {current, history:history.length ? "历史复查 · " + history.join(" ") : ""};
  }

  function quotaFailureGuidance(failure) {
    if (failure?.failure?.kind === "unsupported_window") {
      return {key:"read_error", label:"暂不支持此配额周期", summary:"已收到配额，但当前版本无法表示此周期",
        action:"请更新 Agent Monitor 后复查。已保留上次读数。"};
    }
    if (failure?.query_state === "succeeded") {
      return {key:"conflict", label:"记录待核对", summary:"查询标记成功，同时留有错误记录",
        action:"请到总览核对观测时间和来源，再判断余量是否可用。"};
    }
    if (failure?.query_state === "pending") {
      return {key:"pending", label:"尚未查询", summary:"本轮未查询", action:"后续采集自动继续，暂不需要处理。"};
    }
    if (failure?.query_state === "skipped") {
      const pending = pendingEgressCheck(failure);
      return {
        key: "egress_skipped", label: "自动查询已跳过", summary: egressNotice(failure),
        action: pending ? "保留上次读数。若仍需更新，系统会尝试提前复查一次出口，无需操作。"
          : "保留上次额度读数，下一个正常采集周期按需检查出口。这次跳过无需解停。本地统计与 GitHub 更新继续。",
      };
    }
    const detail = failure?.failure || {};
    const reason = String(failure?.reason || "");
    if (detail.stage === "sending") {
      return {key: "sending", label: "消息发送阶段失败", summary: "发送后的配额未读取",
        action: "请在账号页打开原账号核对结果。若有「解除本次暂停」，可在那里处理。发送结果未知时请勿重发。"};
    }
    if (detail.kind === "account_mismatch" || reason.includes("登录账号已变化")) {
      return {
        key: "identity",
        label: "身份变化",
        summary: "账号身份变化",
        action: "先打开“查看当前状态与恢复”，核对暂停原账号及这台机器的可用凭据来源。可以使用原账号的独立配置，无需切换默认登录；来源缺失时按卡片提示恢复。",
      };
    }
    const tokenCode = ["token_revoked", "token_expired"].find(code => detail.upstream_code === code || reason.includes(`upstream_code=${code}`));
    const hasTokenCode = Boolean(tokenCode);
    const hasHttp401 = detail.http_status === 401 || reason.includes("http_status=401");
    const hasAuthHint = reason.includes("invalidated oauth token");
    if (hasTokenCode || hasHttp401 || hasAuthHint) {
      const signal = hasTokenCode && hasHttp401 ? `401/${tokenCode}`
        : hasHttp401 ? "HTTP 401" : hasTokenCode ? tokenCode : "认证错误摘要";
      return {
        key: "upstream_auth",
        label: "上游认证响应",
        summary: `上游返回 ${signal}，原因未核实`,
        action: "先打开“查看当前状态与恢复”，通过本次确认的出站路径只检查一次；若仍失败，需由 Agent Monitor 管理员核对该机器的账号、部署与上游认证。",
      };
    }
    if (detail.official_quota_transport === true) {
      return {key: "read_error", label: "配额读取失败", summary: "官方客户端读取配额时报告传输错误，原因未核实",
        action: "打开“查看当前状态与恢复”，查看原机器的定时复查条件、检查结果或人工处理入口。"};
    }
    if (detail.kind === "rpc_error" || detail.stage === "quota_read"
        || reason.includes("kind=rpc_error") || reason.includes("stage=quota_read")) {
      return {
        key: "read_error",
        label: "读取失败",
        summary: "配额读取失败，原因未核实",
        action: "先打开“查看当前状态与恢复”；检查会沿本次确认的出站路径进行，仍失败时复制诊断交由管理员排查。",
      };
    }
    if (quotaFailureKind(failure.reason, failure.query_state) === "paused") {
      return {
        key: "paused",
        label: "本地暂停",
        summary: "本地保护暂停",
        action: "先查看恢复状态，原因未核实前不要重试。",
      };
    }
    if (quotaFailureKind(failure.reason, failure.query_state) === "skipped") {
      return {
        key: "skipped",
        label: "未执行",
        summary: "本轮未执行",
        action: "先处理前序机器的失败，再决定是否检查配额。",
      };
    }
    if (quotaFailureKind(failure.reason, failure.query_state) === "busy") {
      return {
        key: "busy",
        label: "通道占用",
        summary: "配额通道占用",
        action: "等待当前操作结束后再检查，不要并发重试。",
      };
    }
    return {
      key: "unknown",
      label: "原因未核实",
      summary: "配额读取未完成，原因未核实",
      action: "先查看采集记录与错误详情，不要直接重试。",
    };
  }

  function describeDiagnosticSummary(add, detail) {
    add("错误摘要经过凭据脱敏、空白整理，最多保留 512 个字符；不是完整原始响应。");
    if (["[url redacted]", "[opaque value redacted]"].some(marker => detail?.includes(marker))) {
      add("这条摘要含有脱敏占位符，仅凭这条摘要无法还原被隐藏的地址或标识；其他日志或历史记录是否保留原文，尚未核实。占位符本身不证明地址有风险，也不能据此确认是哪一版规则处理的。新发生的失败会按当前规则记录，不会为补全缺失信息自动重试。");
    }
  }

  function recoveryDiagnostics(receipt, httpStatus, title = "查看本次诊断") {
    const box = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = title;
    box.className = "recovery-diagnostic";
    box.appendChild(summary);
    const body = document.createElement("div");
    body.className = "disclosure-body";
    box.appendChild(body);
    const add = text => { const p = document.createElement("p"); p.textContent = text; body.appendChild(p); };
    const f = receipt.failure || {};
    add(receipt.ok ? "本次配额读取成功；当前暂停状态以重新读取的结果为准。"
      : f.stage === "sending" ? "发送阶段出现异常。请从账号页核对这次消息的结果和技术诊断。配额读数无法确认这条消息是否已发出。"
      : f.stage === "recovery_commit" ? "配额复验已有候选结果，本地保存或发布未完成；请先核对已有结果，不要重复授权或查询。"
      : "本次配额读取未完成；原因尚未确认，错误码本身不能证明网络故障或登录失效。");
    if (receipt.observed_at) add(`记录时间：${receipt.observed_at}`);
    if (receipt.request) add(`本次对象：${receipt.request.machine} · ${receipt.request.account_label} · 工作区 ${receipt.request.account_id}；原暂停 ${receipt.request.pause_id}`);
    if (receipt.previous_recovery?.authentication_recovery?.outcome === "no_new_credentials") add(receipt.request?.mode === "verify_login"
      ? "此前官方刷新未确认取得新凭据；本次使用已保存的同账号凭据复验，没有重新申请授权。此前恢复记录仍保留。"
      : "此前官方刷新未确认取得新凭据，之后才执行本次重新授权；此前恢复记录仍保留。");
    if (httpStatus) add(`Monitor HTTP：${httpStatus}（本地接口结果，不是供应商 HTTP 状态）`);
    add(`停止阶段：${f.stage === "quota_read" ? "读取配额" : f.stage === "sending" ? "发送消息" : f.stage === "device_login" ? "设备授权" : f.stage === "recovery_commit" ? "本地保存与发布" : f.stage || "未记录"}；Codex RPC：${f.rpc_code ?? "未取得"}；上游 HTTP：${f.http_status ?? "未取得"}`);
    if (f.error_type) add(`错误类别：${f.error_type}${f.errno != null ? ` · errno ${f.errno}` : ""}`);
    if (f.detail) add(`已记录的错误摘要：${f.detail}`);
    if (f.quota_retry_blocked) add(`本次未自动补读配额：${f.quota_retry_blocked}。`);
    if (f.rpc_message && f.rpc_message !== f.detail) add(`RPC message（已脱敏${f.rpc_message_truncated ? "并截断" : ""}）：${f.rpc_message}`);
    if (f.rpc_data !== undefined) add(`RPC error.data（脱敏文本投影${f.rpc_data_truncated ? "，已截断" : ""}）：${f.rpc_data}`);
    if (f.client_version) add(`当时的 Codex 客户端：${f.client_version}`);
    if (f.client_diagnostics) add(`客户端日志摘录（已脱敏${f.client_diagnostics_truncated ? "并截断" : ""}，最多 512 字符）：${f.client_diagnostics}。日志不单独作为上游错误分类或恢复依据。`);
    if (f.quota_retry) {
      add(`当次有限重读已使用 ${f.quota_retry.quota_rpc_budget_used} 次配额 RPC 机会；${f.quota_retry.outcome === "quota_confirmed" ? "已取得配额" : "仍未取得配额，已停止自动请求"}。RPC 次数不代表客户端内部 HTTP 请求次数。`);
      const first = f.quota_retry.first_failure || {};
      if (first.rpc_message || first.detail) add(`重读前首次错误：${first.rpc_message || first.detail}`);
    }
    const auth = receipt.authentication_recovery;
    if (auth) {
      const outcomes = {quota_confirmed: "已取得新配额", quota_failed: "新凭据后的配额查询仍失败", no_new_credentials: "未确认取得新凭据，未查询配额", new_credentials: "已保存新候选凭据，配额未确认", identity_changed: "身份发生变化，已停止", refresh_failed: "认证修复未完成"};
      add(`认证修复：${outcomes[auth.outcome] || "结果未确认"}。`);
      if (auth.initial_failure) add(`修复前：上游 HTTP ${auth.initial_failure.http_status ?? "未取得"} · ${auth.initial_failure.upstream_code || "未取得错误代码"}`);
      if (auth.refresh_failure) add(`官方认证 RPC 摘要：${auth.refresh_failure.detail || "未返回详细原因"}；RPC ${auth.refresh_failure.rpc_code ?? "未取得"}。此 RPC 结果不能单独证明凭据刷新成败。`);
      if (auth.client_diagnostics) add(`客户端诊断摘录：${auth.client_diagnostics}。已脱敏并截断至最多 512 字符；仅为客户端日志，不作为上游错误分类或刷新成败依据。`);
    }
    describeDiagnosticSummary(add, f.detail);
    if (f.returncode != null) add(`CLI 退出码：${f.returncode}`);
    if (receipt.record_error) add(receipt.record_error);
    const network = receipt.network || f.network;
    const selected = receipt.network_context;
    if (selected?.device) add(`本次选择的出站设备：${selected.device.label}（临时连接 ${String(selected.device.id).slice(0, 8)}）；执行与凭据主机：${receipt.request?.machine || "见本次对象"}。`);
    add(`出站策略：${network?.policy === "chromium-system" ? "所选出站设备的系统代理" : "未记录"}；实际配额请求的公网出口 IP／地区：未核实。`);
    for (const target of selected?.preview?.targets || []) add(`确认时的匿名预览：${target.host} · ${target.ip || "IP 未知"} · ${target.country_code || "地区未知"} · ${target.observed_at ? new Date(target.observed_at * 1000).toLocaleString("zh-CN") : "时间未记录"}${target.cached ? " · 缓存结果" : ""}。`);
    add(network?.scope === "automatic_batch"
      ? "以下是本自动查询批次最近至多 64 条连接观测，可能包含其他账号，不能归因到本账号或本次 RPC。connected 只表示记录中的连接已建立，不证明配额成功或最终公网出口；缺少记录不证明未连接。"
      : "以下仅为本次连接观测；connected 表示代理桥建立了连接，不证明配额请求成功，也不能证明最终公网出口。其他设备的出口预览不能代替此读数。");
    if (!network?.events?.length) add("未保存可用的连接观测；不能据此断定没有发出请求。");
    for (const e of network?.events || []) add(`${e.at || "时间未记录"} · ${e.target} → ${e.route} · ${e.result}`);
    if (receipt.original_pause) {
      const original = receipt.original_pause;
      add(`本次恢复对应的原暂停：${original.id}。以下记录与恢复结果分开保留。`);
      const earlier = recoveryDiagnostics({ok:false, failure:original.failure,
        observed_at:Number.isFinite(original.at) ? new Date(original.at * 1000).toISOString() : null}, null, "恢复前的原始失败");
      earlier.open = true;
      body.appendChild(earlier);
    } else if (receipt.request) add("未保留可匹配的原暂停详细诊断，不能从本次恢复结果倒推原故障原因。");
    return box;
  }

  function settledAccountQuota(state) {
    const result = state?.settled_account_quota;
    return result && state.pause?.id === result.shared_pause_id && !state.pause_scope && !state.active
      && !state.account?.account_quota_pause ? result : null;
  }

  const originalRecheckBlocks = new Map(Object.entries({
    grant_unverified: "未能读取原机的定时复查授权",
    grant_inactive: "当时的定时复查授权未生效",
    identity_unverified: "未能核实原账号身份和文件凭据",
    file_unverified: "未能确认本次查询使用同一份凭据文件",
    source_mismatch: "凭据来源与查询开始时不同",
    credential_mismatch: "未能确认仍在使用查询开始时的凭据",
    deadline: "核对凭据时原查询已到截止时间",
    expiry_unknown: "无法核实原凭据的有效期",
    expiry_window: "凭据可能在原查询期间进入刷新窗口",
    file_auth_unknown: "无法核实文件凭据来源或有效期",
    reader_scope: "未能为发出查询的进程单独记录连接",
    client_binding: "未能核实客户端版本或它实际使用的账号目录",
    client_config: "未能确认客户端配置使用官方配额服务",
    runtime_config: "未能确认客户端已关闭运行时代理实例功能",
    rpc_evidence: "原查询的响应未满足传输故障复查所需的格式或顺序",
    installation: "未能核实原机的 Monitor 安装身份",
    egress_binding: "未能核实原查询已获准的出口",
    reader_connection: "未能把原出口的连接核实到发出查询的进程",
    authentication_recovery: "原查询包含认证恢复操作",
  }));

  function transportRecheckCopy(policy, failed, when, canProbe = false) {
    const handoff = "请展开“技术详情与复制诊断”，将“复制诊断信息”的内容交给原机器的维护者核对账号、客户端和既定出口。";
    if (policy.state === "spent") return failed
      ? ["本次定时复查未完成", "暂停保留，本次机会已用完。" + handoff]
      : ["本次暂停的复查机会已使用", "请更新状态核对结果。若仍暂停，" + handoff];
    if (policy.state === "unsupported_client") {
      const version = policy.client_version ? " " + policy.client_version : "";
      return [`客户端${version} 尚未核验兼容性`, "本次暂停不会定时复查，重启或升级也不会解除暂停。维护者完成无凭据兼容性核验并核准该版本后，只有符合条件的新暂停才可定时复查。" + handoff];
    }
    if (policy.grant === "unknown") return ["定时复查授权状态未核实", "请在原机器查看授权记录，再更新状态。"];
    if (policy.state === "insufficient_evidence") return ["原暂停的复查证据不足", "保持暂停。只有能核对原自动查询、账号、凭据及出口的记录才能定时复查。" + handoff];
    const entry = policy.selection_profile ? `登记名为“${policy.selection_profile}”的账号` : "此账号";
    if (policy.state === "not_selected") {
      return ["登记账号未选中，本次暂停不会自动复查", `如需定时复查，请在“采集与诊断 → 自动刷新”展开原机器，选择${entry}并保存。` + (canProbe ? "也可在此卡确认出口后手动检查配额。" : "")];
    }
    const due = Number.isFinite(policy.due_at) ? `最早复查时间为 ${when(policy.due_at * 1000)}。` : "";
    if (policy.grant === "enabled" && policy.state === "native_after_use") {
      return ["原生 Codex 按使用情况复查", due + "原机有新的使用记录且缺少对应读数时，才会在采集周期核对复查条件。其他机器已覆盖这次使用时，读数过期也不会触发复查。"
        + (canProbe ? "要立即检查配额，可在此卡确认出口后手动检查。" : "")];
    }
    if (policy.state === "used_recovery_not_authorized") return ["新使用的配额查询受暂停保护", "按使用更新配额的设置只允许正常查询。本次暂停需另行处理，请核对原机器、账号和出口，再从恢复卡继续。"];
    if (policy.state === "follow_running") return ["复查随账号的运行状态安排", due + `原机器已启用跟随运行。只有${entry}运行任务且轮到下一次正常采集时才会核对条件。可在“采集与诊断 → 自动刷新”查看原机器的账号选择。`];
    if (policy.state === "conditions_changed") return ["定时复查条件已变化", "当前条件与原暂停不匹配，保留暂停。" + handoff];
    if (policy.grant === "disabled") return ["未授权定时复查", "可由原机器的维护者查看并启用授权"
      + (canProbe ? "，或从此卡确认出口后手动检查配额。" : "。")];
    if (policy.grant === "enabled" && policy.state === "awaiting_cycle") {
      return ["定时复查已授权，等待下一次正常采集周期", due + "轮到原账号时，系统会核对原凭据和出口，符合条件才查一次。配额保存后恢复，复查失败则继续暂停。"];
    }
    return ["定时复查条件未核实", "请在原机器查看授权并更新状态，保留本次暂停。"];
  }

  function recheckHistory(value, accounts) {
    const policy = value?.transport_recheck, pause = value?.pause, account = value?.account;
    if (policy?.grant !== "enabled" || !["awaiting_cycle", "native_after_use"].includes(policy.state) || value.active
        || !Number.isFinite(pause?.at) || account?.source !== "default" || !account.account_id
        || !account.account_label || value.pause_scope === "account") return "";
    const matches = accounts.filter(row => row.account_id === account.account_id && row.account_label === account.account_label)
      .flatMap(row => row.quota_updates || []).filter(u => u.machine === value.machine && u.native === true);
    if (matches.length !== 1 || matches[0].query_state !== "paused") return "";
    const update = matches[0], skipped = Date.parse(update.skip_checked_at);
    const facts = [];
    if (skipped >= pause.at * 1000 && skipped <= Date.now()) {
      facts.push(formatDate(update.skip_checked_at) + " 出口检查后跳过了查询。");
    }
    const attempted = Date.parse(update.attempted_at);
    if (Number.isFinite(policy.due_at) && attempted >= Math.max(pause.at, policy.due_at) * 1000
        && attempted <= Date.now() && !(skipped >= attempted) && update.reason) {
      const note = update.reason.length <= 140 ? update.reason : "请在此账号的机器采集详情中查看采集诊断原文。";
      facts.push(formatDate(update.attempted_at) + " 采集记录 · " + note);
    }
    const peer = update.peer_coverage;
    if (update.update_reason === "peer_covered" && update.eligible === false && currentPeerCoverage(update)
        && peer.observed_at >= pause.at) {
      facts.push("最近采集沿用其他机器的同账号读数，覆盖至 " + coverageExpiry(update)
        + (policy.state === "native_after_use" ? "。"
          : "。本轮省去普通查询，定时复查仍需等原机器核对条件。"));
    }
    return facts.join("");
  }

  function createRecoveryPanel(machine = "self", {onContinue, onSaved, getConnection, appendLoginControls, quotaPauseRouteNote, returnToQuotaList = false, sourceFailure = null, ambiguousAccount = null, machinePauseId = null, profile = "", pauseScope = ""} = {}) {
    const nativeSource = pauseScope === "native";
    const externalSource = nativeSource || pauseScope === "profile";
    const loginSource = nativeSource ? "原生 Codex" : profile;
    const authorizationLocation = appendLoginControls ? "当前恢复面板" : "原账号的账号卡";
    const scoped = externalSource || pauseScope === "account";
    function canRenewAuth(value) {
      // Recovery eligibility belongs to the server; do not duplicate its code list.
      return value?.account?.auth_recovery_available === true && !value.account.replacement_credential_available;
    }
    const make = (tag, text, className) => {
      const node = document.createElement(tag);
      if (text) node.textContent = text;
      if (className) node.className = className;
      return node;
    };
    const panel = make("section", "", "quota-recovery-panel");
    const title = make("h3", "正在读取恢复状态…");
    title.setAttribute("aria-live", "polite");
    const guidance = make("p");
    const history = make("p");
    history.hidden = true;
    let collectedAccounts = [];
    function showHistory(value) {
      history.textContent = recheckHistory(value, collectedAccounts);
      history.hidden = !history.textContent;
    }
    const target = make("p", "", "recovery-target");
    const result = make("p", "", "recovery-result");
    const policyStatus = make("p");
    const policyHelp = make("details");
    policyHelp.hidden = policyStatus.hidden = true;
    const policyCommand = make("p");
    const policySummary = make("summary");
    policyHelp.append(policySummary, policyCommand);
    const actions = make("div", "", "codex-account-controls");
    const loginControls = make("div", "", "recovery-login-controls");
    loginControls.hidden = true;
    let currentAccount = null, controlsKey = "";
    const effect = make("p", "", "recovery-effect");
    const notice = make("p");
    notice.setAttribute("role", "status");
    const technical = make("details", "", "recovery-technical");
    technical.appendChild(make("summary", "技术详情与复制诊断"));
    const context = make("div");
    const details = make("div");
    const steps = make("div", "", "recovery-steps");
    steps.hidden = true;
    const read = make("button", "更新状态");
    const probe = make("button", "重新检查配额");
    const relogin = make("button", "重新授权并复验配额");
    relogin.hidden = true;
    const checkNetwork = make("button", "检查设备网络（不领码）");
    checkNetwork.hidden = true;
    const networkReading = make("p", "", "quota-scope");
    networkReading.hidden = true;
    networkReading.setAttribute("role", "status");
    const commit = make("button", "保存已有配额结果");
    commit.hidden = true;
    const reviewPause = make("button", "核对本次共享暂停");
    reviewPause.hidden = true;
    const confirmReview = make("button", "确认并解除本次共享暂停");
    confirmReview.type = "button";
    confirmReview.className = "btn";
    const help = make("button", "查看排查步骤");
    const resume = make("button", returnToQuotaList ? "返回配额列表" : !externalSource && profile.startsWith("monitor-") ? "返回配额查询" : "返回账号操作");
    const copy = make("button", "复制诊断信息", "btn");
    for (const [button, action] of [[read,"read"],[probe,"probe"],[relogin,"reauthorize"],[checkNetwork,"network"],[commit,"commit"],[reviewPause,"review-shared"],[help,"help"],[resume,"continue"],[copy,"copy"]]) {
      button.type = "button";
      button.className = "btn";
      button.setAttribute("data-recovery-action", action);
    }
    const report = make("textarea");
    report.hidden = true; report.readOnly = true; report.rows = 10;
    report.setAttribute("aria-label", "诊断信息，可选择后复制");
    const copyNotice = make("p");
    copyNotice.setAttribute("role", "status");
    actions.append(checkNetwork, probe, relogin, commit, reviewPause, help, resume, read);
    const technicalBody = make("div", "", "disclosure-body recovery-technical-body");
    technicalBody.append(context, details, copy, copyNotice, report);
    technical.appendChild(technicalBody);
    panel.append(title, guidance, target, result, history, policyStatus, loginControls, actions, effect, notice, networkReading, steps, policyHelp, technical);
    let state = null, busy = false, pendingRequest = null, unrecordedRequest = null, refreshPending = false;
    let refusal = null, retryTimer;
    let reviewingPause = null;
    let readingForPause = null, checkingNetwork = false, lastNetworkCheck = null;
    const controller = new AbortController();
    controller.signal.addEventListener("abort", () => clearTimeout(retryTimer), {once:true});
    panel.dispose = () => controller.abort();
    window.AgentMonitor?.onPageCleanup?.(panel.dispose);
    const when = value => value ? formatDate(value) : "时间未记录";
    async function requestJSON(url, options = {}, timeout = 20000) {
      const attempt = new AbortController();
      const abort = () => attempt.abort();
      controller.signal.addEventListener("abort", abort, {once:true});
      const timer = setTimeout(abort, timeout);
      try {
        if (controller.signal.aborted) abort();
        const response = await fetch(url, {...options, headers:{'X-Agent-Monitor':'action', ...options.headers}, signal:attempt.signal});
        return {response, value:await response.json()};
      } finally {
        clearTimeout(timer);
        controller.signal.removeEventListener("abort", abort);
      }
    }
    function ongoingRecovery(value) {
      const op = currentAccount?.operation, pauseId = value?.pause?.id;
      return pauseId && currentAccount?.busy && op?.recovery?.pause_id === pauseId
        && currentAccount.account_quota_pause?.id === pauseId ? op : null;
    }
    function renderLoginProgress(value) {
      const op = ongoingRecovery(value);
      const login = op?.stage === "login";
      const confirm = login && op.browser_confirmation_required;
      const official = login && (op.browser_authorization_url || (op.verification_url && op.user_code));
      const key = confirm || official
        ? JSON.stringify([op.id, op.browser_authorization_url, op.verification_url, op.user_code, Boolean(confirm)])
        : "";
      if (controlsKey !== key) {
        controlsKey = key;
        loginControls.replaceChildren();
        loginControls.hidden = !key;
        if (key) {
          appendLoginControls(loginControls, currentAccount, true);
          window.requestAnimationFrame?.(() => {
            if (controlsKey !== key || document.hidden) return;
            const bounds = panel.getBoundingClientRect();
            if (bounds.bottom <= 0 || bounds.top >= window.innerHeight) return;
            loginControls.querySelector(confirm ? "button" : "a")?.scrollIntoView({block: "nearest"});
          });
        }
      }
      if (key) read.className = "btn";
      if (confirm) {
        title.textContent = "需要你确认原设备出口";
        guidance.textContent = "在这里确认后，本次授权会继续。";
      } else if (official) {
        title.textContent = "需要你完成 OpenAI 授权";
        guidance.textContent = "打开下方官方授权页，完成登录后回到这里查看复验结果。";
      } else if (value?.browser_authorizing && (!op || login || op.stage === "queued")) {
        title.textContent = "正在更新本次授权进度";
        guidance.textContent = appendLoginControls ? "需要你操作时，入口会显示在这里。" : `请在 ${value.machine} 的账号管理中，打开 ${value.account?.account_label || "原账号"} 的账号卡继续授权。`;
      } else if (op && ["checking", "reading", "saving"].includes(op.stage)) {
        title.textContent = {checking: "正在核对授权身份", reading: "正在复验此账号的配额", saving: "正在保存配额结果"}[op.stage];
        guidance.textContent = "复验结果会显示在这里。";
      }
    }
    function recoveryTarget(value) {
      const account = value?.account;
      return JSON.stringify([value?.machine, value?.source_host_identity, value?.pause?.id, value?.pause_scope,
        account?.account_id, account?.account_label?.toLowerCase(), account?.quota_profile, account?.source_digest,
        value?.network_context?.operation_id, value?.pause?.source?.operation_id,
        account?.login_recovery?.operation_id, account?.credential_recovery?.operation_id]);
    }
    function requestIdentity(request) {
      return {machine:request.machine, account:request.account_id, label:request.account_label?.toLowerCase(),
        profile:request.profile || "", scope:request.pause_scope, pause:request.pause_id,
        operation:request.operation_id, mode:request.mode, source:request.source_digest,
        credential:request.credential_digest};
    }
    function matchesRecovery(submitted, last, ended) {
      if (typeof last?.ok !== "boolean" || !last.request || last.request.pause_id !== submitted.key.pause) return false;
      if (submitted.previous && !(Date.parse(last.observed_at) > Date.parse(submitted.previous))) return false;
      const key = submitted.key, recorded = requestIdentity(last.request);
      if (submitted.commit) {
        return last.ok && ended && last.reauthorization_operation_id === submitted.commit
          && Number.isFinite(Date.parse(last.observed_at)) && !!recorded.operation
          && !!submitted.reading && last.reading_observed_at === submitted.reading
          && ["machine","account","label","profile","scope","pause","operation","mode"].every(k => recorded[k] === key[k]);
      }
      // A released shared pause can carry a historical receipt with just
      // the event ID. It never unlocks an outstanding or scoped action.
      const historical = ended && !key.scope && !key.operation && !key.mode && !key.profile && !submitted.previous;
      return Object.keys(key).every(k => recorded[k] === key[k] || (historical && recorded[k] === undefined))
        && (historical || Number.isFinite(Date.parse(last.observed_at)));
    }
    function showRefusal(value) {
      clearTimeout(retryTimer);
      if (!refusal || !value || busy || controller.signal.aborted) return;
      if (!value.pause || value.active || value.pause.probe_attempt) {
        notice.textContent = "";
        refusal = null;
        return;
      }
      if (recoveryTarget(value) !== refusal.target) {
        notice.textContent = "原检查未启动，当前任务已变化。请核对账号和最新操作。";
        return;
      }
      notice.textContent = refusal.message;
      const button = refusal.reauthorize ? relogin : probe;
      if (!refusal.retryAt || button.hidden) return;
      const remaining = refusal.retryAt - performance.now();
      button.disabled = remaining > 0;
      notice.textContent += remaining > 0
        ? ` 还需等待 ${Math.ceil(remaining / 1000)} 秒才能重新预览出口。不会自动提交。`
        : ` 可点「${button.textContent}」重新预览出口，核对并确认后继续。`;
      if (remaining > 0) retryTimer = setTimeout(() => showRefusal(value), Math.min(remaining, 1000));
    }
    function render(value) {
      const a = value?.account || {}, pause = value?.pause;
      showHistory(value);
      let last = value?.last_recovery;
      const scheduledResult = last?.request?.mode === "temporary_quota_transport";
      if (scheduledResult && !last.request.machine) {
        // Scheduled receipts are recorded locally on the status owner.
        last = {...last, request:{...last.request, machine:value.machine}};
      }
      const sharedPause = value?.shared_pause || (value?.pause_scope !== "account" && a.account_quota_pause ? pause : null);
      const layeredPause = Boolean(sharedPause && (value?.pause_scope === "account" ? pause : a.account_quota_pause));
      const settled = settledAccountQuota(value);
      const heldId = layeredPause ? sharedPause.id : settled?.shared_pause_id;
      const sharedResumeCommand = /^[a-f0-9]{32}$/.test(heldId)
        ? `agent-monitor upstream-holds resume codex --pause-id ${heldId}` : null;
      const lastRequest = last?.request;
      const lastMatchesPause = last?.ok === false && pause?.id && lastRequest
        && (lastRequest.pause_id === pause.id || last.pause_id === pause.id)
        && lastRequest.machine === value.machine && lastRequest.account_id === a.account_id
        && String(lastRequest.account_label || "").toLowerCase() === String(a.account_label || "").toLowerCase()
        && (lastRequest.profile || "") === (a.quota_profile || "");
      const failure = pause?.failure || (lastMatchesPause ? last.failure : null);
      const unchangedAfterRenewal = failure?.authentication_recovery?.outcome === "no_new_credentials"
        || (lastMatchesPause && lastRequest.mode === "renew_auth" && last.authentication_recovery?.outcome === "no_new_credentials");
      const replacementAvailable = a.replacement_credential_available === true;
      const externalLogin = externalSource && value?.pause_scope === "account";
      const hasFailure = failure && typeof failure === "object" && Object.keys(failure).length > 0;
      const failureGuidance = hasFailure ? quotaFailureGuidance({
        reason: failure.detail || "", failure, query_state: "paused",
      }) : null;
      const sourceGuidance = sourceFailure ? quotaFailureGuidance(sourceFailure) : null;
      const sourceMismatch = sourceGuidance && failureGuidance
        && ["identity", "upstream_auth", "read_error"].includes(sourceGuidance.key)
        && ["identity", "upstream_auth", "read_error"].includes(failureGuidance.key)
        && sourceGuidance.key !== failureGuidance.key;
      const authEvidence = failureGuidance?.key === "upstream_auth"
        ? failureGuidance.summary : "上游认证响应，原因未核实";
      const mismatchEvidence = sourceMismatch
        ? `页面汇总显示“${sourceGuidance.summary}”，目标机器状态显示“${failureGuidance.summary}”`
        : "";
      const mode = !value ? "unknown" : value.active || a.saving_quota || value.browser_authorizing || ongoingRecovery(value) ? "active"
        : pendingRequest ? "unknown-outcome" : externalLogin && a.resolution_reason ? "identity" : !pause ? "ready"
        : pause.id === "unreadable" ? "unreadable"
        : a.local_commit?.pause_id && a.local_commit.pause_id === pause.id ? "local-commit"
        : settled ? "account-settled"
        : pause.probe_attempt ? "used"
        : a.blocked_reason || (value.shared_pause && !a.limited_browser_recovery) ? "account-blocked"
        : !a.account_id || !a.account_label ? "identity"
        : failure?.stage === "recovery_commit" ? "local-commit"
        : a.login_recovery?.pause_id === pause.id && pause.source?.action === "login" ? "interrupted-login"
        : replacementAvailable ? "replacement"
        : unchangedAfterRenewal ? "auth-unresolved"
        : lastMatchesPause ? "failed"
        : sourceMismatch ? "source-mismatch"
        : failure?.stage === "sending" && pause.source?.action === "send" ? "send-failed"
        : failureGuidance?.key === "identity" ? "identity"
        : failureGuidance?.key === "upstream_auth" ? "upstream-auth"
        : failureGuidance?.key === "read_error" ? "read-error"
        : "paused";
      checkNetwork.hidden = !(profile.startsWith("monitor-") && pause?.id && !value.active
        && (mode === "interrupted-login" || (a.login_transport_evidence && layeredPause)));
      checkNetwork.disabled = checkingNetwork || busy;
      networkReading.hidden = checkNetwork.hidden || readingForPause !== pause?.id;
      if (lastNetworkCheck?.pauseId !== pause?.id || checkNetwork.hidden) lastNetworkCheck = null;
      const loginEvidence = ({
        confirmed_generation_changed: "路由桥已记录认证连接使用的出口确认已失效。请先核对原出站设备的网络是否稳定。即使前后预览的公网 IP 相同，网络配置变化也可能中断授权。",
        prior_connections_only: "路由桥仅记录到此前的连接，轮询中断原因尚未确认。由维护者核对原出站设备和 Hub 的连接记录；需要重新授权时，由账号本人完成官方授权。",
      })[a.login_transport_evidence] || "";
      const copyText = {
        unknown: ["暂时无法确认恢复状态", `点击“更新状态”只重新读取 ${machine} 的本地记录。若仍失败，可在“技术详情与复制诊断”中把机器和失败阶段交给维护者。连接恢复后在这里更新，即可查看是否有需要处理的暂停。`],
        "unknown-outcome": ["本次检查结果尚未确认", "先更新状态核对本次检查的结果，暂不再次提交，避免重复检查。"],
        active: ["已有操作正在进行", "等待当前操作结束后更新状态。已有发送结果和账号选择保留，请勿重复提交。"],
        ready: ["当前没有通道暂停", returnToQuotaList ? "回到配额列表核对原账号的读数，需要时可再刷新。" : onContinue ? "可以返回账号操作，核对待完成的查询或发送。已有结果和选择保留，不会自动发起请求。" : "该机器的通道暂停已解除或当前不存在；其他机器和账号的可用性需分别查看。不会自动发送消息。"],
        "send-failed": ["消息发送阶段异常，通道已暂停", "请在账号页核对原账号的发送结果。若有「解除本次暂停」，可在那里处理。发送结果未知时请勿重发。"],
        "account-blocked": ["此账号有本地限制，不执行恢复查询", a.blocked_reason || "请在账号卡片核对状态；已停用账号不应作为其他账号继续查询的前置条件。"],
        unreadable: ["暂停记录无法读取", "发送仍暂停。先按排查步骤修复状态记录，再更新状态；不能直接清除暂停。"],
        "account-settled": ["账号配额已复验，机器自动查询仍暂停", `${a.account_label} 的原配额任务已完成。其他账号的自动查询和批量任务仍受 ${value?.machine} 的共享暂停保护。`],
        used: ["本次暂停的检查机会已使用", "先更新状态查看已有结果。若仍未结束，按下方排查步骤处理；此处不能重复检查或重置机会。"],
        identity: ["查询账号身份需要确认", "暂停保留。先核对目标机器上的原账号凭据来源；可恢复原账号的独立配置，无需切换默认登录。确认后更新状态。"],
        "source-mismatch": ["恢复状态来源不一致，需要核对", `${mismatchEvidence}；两份记录不一致，页面不能据此判断根因。先通过本次确认的出站路径只检查一次；若仍失败，页面不能替你修复该机器的账号或部署。`],
        "upstream-auth": ["上游认证响应需要核对", `已记录${authEvidence}；这条读数不能区分凭据、权限或服务端原因。先通过本次确认的出站路径只检查一次；若仍失败，页面不能替你修复该机器的账号或部署。`],
        "read-error": ["配额读取失败，需要一次受控检查", "已记录读取阶段失败，但原因未核实。先通过本次确认的出站路径只检查一次；仍失败时复制诊断交由管理员排查。"],
        failed: ["配额检查未成功，发送仍暂停", "具体原因尚未确认。先查看排查步骤，处理后可再次检查；已有发送结果和账号选择保留。"],
        replacement: ["已检测到此账号的新凭据", "可以使用原来源的新凭据检查一次配额。取得并保存有效读数后，此账号的配额暂停会解除。"],
        "auth-unresolved": ["认证刷新未取得新凭据", "本次没有继续查询配额，暂停保留。官方接口未提供明确失败原因；先查看诊断，不要重复查询同一份凭据。"],
        "interrupted-login": ["设备授权轮询中断",
          loginEvidence + "原设备码已结束。在原卡确认设备出口并完成官方浏览器授权后，可继续这次配额查询。"],
        "local-commit": ["配额已有候选结果，本地结清未完成", "暂停保留。先查看已有结果和本地发布状态；不要重新授权或再次查询配额。"],
        paused: ["Codex 请求已暂停", "此前请求异常触发了该机器的通道保护，不表示所有账号不可用。已确认仅某账号异常时，可在账号卡片停用该账号并核对暂停归属；其他情况先检查下面的目标与诊断。"],
      };
      [title.textContent, guidance.textContent] = copyText[mode];
      if (mode === "interrupted-login" && a.limited_browser_recovery) {
        title.textContent = "可从原设备重新授权并复验配额";
        guidance.textContent = "原设备码轮询已结束，消息未发送，配额未读取。你已允许此账号在原 Mac 确认原出口后完成一次新的官方浏览器授权和一次配额读取。其余任务仍受共享暂停保护。";
      }
      if (mode === "interrupted-login" && ["loginIdentityUnverified", "recoveryCredentialRejected"].includes(pause?.reason)) {
        title.textContent = "此账号需要重新核对登录凭据";
        guidance.textContent = "本账号已保存的凭据未通过复验。可以从原设备重新授权，取得同身份的新凭据后恢复原配额查询。";
      }
      const preSend = value?.send_preflight_pending === true;
      const postSend = isPostSendPause(pause) && !preSend;
      if (preSend && ["read-error", "failed", "paused"].includes(mode)) {
        const device = value.network_context?.device?.label;
        title.textContent = value.single_retry_pending ? "单号重试未发送，发送前配额检查失败" : "原批次未发送，发送前配额检查失败";
        guidance.textContent = (device ? `请在原出站设备 ${device} 上重新确认出口。` : "请核对原设备出口。")
          + (quotaPauseRouteNote?.(pause) || "")
          + "检查只读取这个账号的配额。"
          + (value.single_retry_pending ? "完成后返回账号卡片，另行确认「仅重试此账号」。" : "完成后返回原批次，另行确认发送。");
      }
      if (postSend && ["read-error", "failed", "paused"].includes(mode)) {
        const context = value.network_context;
        const device = context?.operation_id && context.operation_id === pause.source.operation_id
          && context.device?.label;
        title.textContent = mode === "failed" ? "消息已完成，补读配额未成功" : "消息已完成，发送后的配额读取失败";
        guidance.textContent = (device ? `原出站设备为 ${device}。` : "请先核对原发送使用的设备。")
          + "定时复查不接续这笔发送。确认原设备出口后，只补读该账号的配额，成功后保存到原发送记录。"
          + "无需重新发送消息。到「账号管理」核对上批未发的账号，自动查询另看下一次正常采集。";
      }
      if (mode === "identity" && value?.pause_scope !== "account" && a.resolution_reason) {
        const resolutionCopy = {
          missing: ["未找到暂停原账号的凭据", "在目标机器恢复原账号的独立配置后更新状态；无需切换默认登录。"],
          identity_changed: ["当前登录与暂停原账号不同", "同机未找到可匹配的原账号配置。请恢复原账号的独立配置后更新状态，不要用当前账号替代原事故目标。"],
          ambiguous: ["找到多个原账号凭据来源", "请在目标机器核对重复配置，保留明确的恢复来源后更新状态；页面不会代选凭据。"],
          source_changed: ["暂停原账号的凭据位置已变化", "在目标机器核对并恢复原配置位置后更新状态。"],
          source_inconsistent: ["原账号配置与凭据身份不一致", "请先在目标机器修复独立配置的身份记录，再更新状态；不能将读数保存到另一个账号名下。"],
        };
        const resolved = resolutionCopy[a.resolution_reason];
        if (resolved) {
          title.textContent = resolved[0];
          guidance.textContent = resolved[1] + " 仍可查看已有用量与历史配额；该机器的共享查询暂停保留，其他机器分别核对。原账号不再使用时，请维护者核对本次通道故障和暂停处置。";
        }
      }
      if (mode === "account-blocked" && layeredPause) {
        title.textContent = "账号与共享通道均已暂停";
        guidance.textContent = "先由维护者核对并处理通道故障，再明确解除通道暂停；此账号的暂停继续保留。查看下方排查步骤。";
      }
      if (value?.pause_scope === "account") {
        if (mode === "ready") {
          title.textContent = "此账号当前没有配额暂停";
          guidance.textContent = externalLogin ? "后续配额查询按此账号原有的自动查询设置执行。" : "可以返回账号操作。不会自动查询、登录或发送；其他账号及通道限制分别保留。";
        } else if (mode === "paused") {
          title.textContent = "此账号的配额查询已暂停";
          guidance.textContent = "本次失败已隔离，其他独立账号可继续刷新。处理此账号后才恢复它的查询。";
        } else if (mode === "account-blocked" && value.shared_pause) {
          title.textContent = "账号与共享通道均已暂停";
          guidance.textContent = loginEvidence
            ? `设备授权轮询中断。${loginEvidence}请维护者核对原出站设备和当前路由，再决定是否解除这笔共享暂停。`
            : "先由维护者核对并处理通道故障，再明确解除通道暂停；此账号的暂停继续保留。查看下方排查步骤。";
        } else if (mode === "auth-unresolved" && externalLogin) {
          guidance.textContent = `请在 ${value.machine} 沿原有出口，用账号来源 ${loginSource} 登录 ${a.account_label}，然后点击“更新状态”。检测到同一账号的新凭据后，这里会提供配额检查。`;
        } else if (mode === "failed") {
          title.textContent = "此账号的配额检查未成功";
          guidance.textContent = "此账号暂停保留。先查看本次诊断；其他账号的结果与限制分别保留。";
        } else if (mode === "identity") {
          title.textContent = "此账号的登录身份需要确认";
          guidance.textContent = "此账号暂停保留。先核对目标账号与工作区，不能用其他身份的凭据继续恢复。";
        } else if (mode === "unreadable") {
          guidance.textContent = "此账号的暂停记录无法读取。先修复状态记录，再更新状态；不能直接清除暂停。";
        }
      }
      const policy = pause && !preSend && !postSend && !scoped && value?.pause_scope !== "account" ? value?.transport_recheck : null;
      const policyPrimary = policy && ["used", "failed", "read-error", "paused"].includes(mode);
      policyHelp.hidden = preSend || postSend || (!policy && !scheduledResult);
      policyStatus.hidden = true;
      policyStatus.textContent = "";
      policyCommand.textContent = "";
      if (!policyHelp.hidden) {
        const grant = ({enabled:"已授权", disabled:"未授权", unknown:"状态未核实"})[policy?.grant];
        policySummary.textContent = `管理 ${value.machine} 的定时复查授权`;
        policyCommand.textContent = (grant ? `定时复查${grant}。` : "")
          + `在 ${value.machine} 运行 agent-monitor quota-transport-policy status 查看当前授权。`
          + (policy?.grant === "disabled" ? "在已配置的成员机上，可运行 agent-monitor quota-transport-policy enable，允许以后每次符合条件的暂停复查一次。若此机仅导出数据，请交给管理它的 Hub 维护者办理。" : "")
          + "要撤销后续定时复查，运行 agent-monitor quota-transport-policy revoke。";
      }
      probe.hidden = !["replacement", "paused", "failed", "source-mismatch", "upstream-auth", "read-error"].includes(mode);
      probe.disabled = busy || probe.hidden;
      if (policy) {
        const failed = scheduledResult && last?.ok === false && lastRequest.machine === value.machine && lastRequest.pause_id === pause.id;
        const copy = transportRecheckCopy(policy, failed, when, !probe.disabled);
        const originalBlock = originalRecheckBlocks.get(policy.original_block);
        if (originalBlock) copy[1] = "原查询记录显示，" + originalBlock + "。" + copy[1];
        if (policyPrimary && !postSend) [title.textContent, guidance.textContent] = copy;
        else {
          policyStatus.hidden = false;
          policyStatus.textContent = copy.join("。");
        }
      }
      if (policyPrimary || !["local-commit","auth-unresolved","failed","unreadable","identity","source-mismatch","upstream-auth","read-error","used"].includes(mode)) {
        steps.hidden = true; help.textContent = "查看排查步骤";
      }
      target.textContent = value && mode !== "ready" ? `检查对象：${value.machine} · ${a.account_label || "账号未识别"}${a.account_id && ambiguousAccount?.(a) ? " · 工作区 " + a.account_id : ""}` : "";
      const checkedTarget = lastRequest?.machine && lastRequest?.account_label
        ? `${lastRequest.machine} · ${lastRequest.account_label}` : "检查对象未记录";
      result.textContent = value ? (last
        ? `最近检查：${when(last.observed_at)} · ${checkedTarget} · ${last.ok ? "当次成功" : "未成功"}。当前状态以本卡片为准。`
        : `暂停记录：${when(pause?.at ? pause.at * 1000 : null)}。`) : "";
      if (scheduledResult && last.ok) result.textContent += " 该次定时复查已保存配额。";
      if (last?.ok && last.authentication_recovery?.outcome === "quota_confirmed") {
        result.textContent += last.request?.mode === "verify_login"
          ? " 已使用保存的同账号凭据复验并保存配额，本次没有重新申请授权。"
          : " 该次认证刷新已取得同账号的新凭据，配额读数已保存。";
      }
      if (last && pause?.at && Date.parse(last.observed_at) < pause.at * 1000) result.textContent += " 该检查早于本次暂停，不能证明本次故障已恢复。";
      if (mode === "send-failed" && last && !lastMatchesPause) {
        result.textContent = `本次暂停：${when(pause.at ? pause.at * 1000 : null)}。`;
      }
      if (value && !pause && !last) result.textContent = `状态更新：${when(value.observed_at)}。`;
      if (pendingRequest && last) result.textContent = "已有检查记录与本次提交尚未匹配。请更新状态核对。";
      if (value && unrecordedRequest) result.textContent = unrecordedRequest.commit
        ? "本次本地保存结果未核实。请更新状态核对原任务，不要重新授权或查询。"
        : "最近检查：未取得该次结果记录。当前是否暂停以上方状态为准。";
      if (value?.last_recovery_refusal) {
        const refusal = value.last_recovery_refusal;
        const label = pendingRequest ? "已记录一笔未启动的恢复，当前提交仍待核对" : "最近一次恢复未启动";
        result.textContent += ` ${label}（${when(refusal.observed_at)}），未查询上游。${refusal.detail || ""}`;
      }
      probe.textContent = mode === "failed" ? "处理后再次检查配额" : "确认出口并检查配额";
      effect.textContent = probe.hidden ? "更新状态只读取已有记录，不查询上游。" : "检查只查询一次配额，使用本次确认的出站路径；不会发送消息。";
      if (mode === "account-settled") {
        const window = (label, pct) => {
          const usage = quotaUsage(pct);
          return usage.known ? `${label}已用 ${usage.used}%` : `${label}未提供`;
        };
        result.textContent = `本次复验（${when(settled.observed_at)}）：${window("5 小时", settled.five_hour_used_pct)}，${window("7 天", settled.seven_day_used_pct)}${extraWindows(settled).map(w => "，" + window(quotaDuration(w.minutes), w.used_pct)).join("")}。`;
        if (["managed_accounts", "single_account"].includes(value.settled_auto_scope)) {
          const scope = value.settled_auto_scope === "managed_accounts" ? "此管理端当前及今后的全部受管账号" : "此账号";
          effect.textContent = `已允许为${scope}自动解除此类暂停。${value.machine} 的下一次采集会核实本笔复验结果与通道风险，符合条件时恢复该机器的自动查询。撤销请运行 agent-monitor upstream-holds revoke-auto-settled-resume codex。`;
        } else effect.textContent = value.settled_resume_permitted
          ? `已获准由维护者在 ${value.machine} 运行 agent-monitor upstream-holds resume-settled codex --profile-id ${a.quota_profile.slice(8)} --pause-id ${pause.id}。命令会重新核验这笔暂停和账号复验结果，通过后恢复机器自动查询。可用 agent-monitor upstream-holds revoke-settled-resume codex --profile-id ${a.quota_profile.slice(8)} 撤销这项许可。`
          : `若需恢复机器自动查询，请维护者核对原设备出口和同通道故障记录。确认可以恢复后，在 ${value.machine} 运行 ${sharedResumeCommand}。该命令只解除这笔共享暂停。`;
      }
      const renewAuth = canRenewAuth(value) && !probe.hidden;
      relogin.hidden = externalSource || !["auth-unresolved", "interrupted-login"].includes(mode) || !a.login_recovery
        || a.login_recovery.pause_id !== pause?.id;
      relogin.disabled = busy || relogin.hidden;
      commit.hidden = externalSource || mode !== "local-commit" || !a.local_commit || a.local_commit.pause_id !== pause?.id;
      commit.disabled = busy || commit.hidden;
      if (!commit.hidden) effect.textContent = "只保存并发布已取得的结果，不登录、不查询上游，也不发送消息。";
      if (!relogin.hidden) effect.textContent = "请在原配对设备上打开官方授权页。授权会话最多等待 10 分钟；取得同身份新凭据后查询一次配额。";
      if (renewAuth) {
        probe.textContent = "刷新认证并检查配额";
        guidance.textContent = "配额接口拒绝了当前认证。可通过官方接口尝试刷新本账号登录态；只有取得同身份的新凭据才检查配额，未恢复时保留暂停与诊断。";
        effect.textContent = "最多一次认证刷新 RPC 和一次配额 RPC，共用原总时限与本次确认的出站路径；官方内部可能产生多次请求，不发送消息。";
      }
      const reviewBinding = a.shared_pause_review;
      reviewPause.hidden = externalSource || mode !== "account-blocked" || !reviewBinding
        || reviewBinding.shared_pause_id !== sharedPause?.id || reviewBinding.pause_id !== pause?.id;
      reviewPause.disabled = busy || reviewPause.hidden;
      if (reviewPause.hidden || reviewBinding.shared_pause_id !== reviewingPause) reviewingPause = null;
      if (!reviewPause.hidden) {
        guidance.textContent = "原设备码轮询已经结束，原消息未发送，配额未读取。现有记录无法排除认证服务的共同故障。可先检查原设备出口，再核对这一笔共享暂停。";
      }
      help.hidden = policyPrimary || !reviewPause.hidden || !(mode === "account-blocked" && layeredPause) && !["send-failed", "local-commit", "auth-unresolved", "failed", "unreadable", "identity", "source-mismatch", "upstream-auth", "read-error", "used"].includes(mode);
      resume.hidden = mode !== "ready" || !onContinue;
      read.disabled = busy;
      read.textContent = mode === "active" ? "更新进度" : "更新状态";
      const primary = policyPrimary ? read : !reviewPause.hidden ? reviewPause : !commit.hidden ? commit : !relogin.hidden ? relogin : mode === "account-blocked" && layeredPause ? help : renewAuth || ["replacement", "paused", "source-mismatch", "upstream-auth", "read-error"].includes(mode) ? probe : ["send-failed","local-commit","auth-unresolved","failed","unreadable","identity"].includes(mode) ? help : !resume.hidden ? resume : read;
      for (const button of [read,probe,relogin,commit,reviewPause,help,resume]) button.className = "btn" + (button === primary ? " btn-primary" : "");
      steps.replaceChildren();
      const list = make("ol");
      const host = value?.machine || "执行机器";
      steps.hidden = reviewingPause ? false : steps.hidden;
      const instructions = !reviewPause.hidden ? [
        `原账号 ${a.account_label}；失败操作 ${reviewBinding.operation_id}；账号暂停 ${reviewBinding.pause_id}；共享暂停 ${reviewBinding.shared_pause_id}。`,
        `请先核对原设备的出口，以及其他账号在同一通道的失败记录。如有服务端限流、多个账号同类失败或出口无法确认，保留暂停。确认解除代表你已核查并接受恢复 ${host} 上其他请求的风险。`,
        `确认后，${host} 的共享通道恢复原先的准入规则，已启用的其他查询可按原设置执行。此账号仍暂停，原查询须从此卡另行确认出口。`
      ] : mode === "account-blocked" && layeredPause ? [
        loginEvidence
          ? `在原出站设备核对认证和配额两个目标的当前出口，与 ${host} 原操作的设备及出口记录逐项比较。`
          : `先由维护者检查 ${host} 的本次通道失败记录，修复共享网络或服务故障。不要为了继续查询而直接清除保护。`,
        sharedResumeCommand
          ? `确认通道故障已处理后，在 ${host} 本机运行：${sharedResumeCommand}。这是既有的人工确认命令，只解除该通道暂停，不查询上游、不解除账号暂停，也不证明上游已恢复。`
          : "通道暂停标识无法核实，先修复状态记录；不能直接解除保护。",
        "处理后点击“更新状态”，按此卡片显示的下一步继续原配额查询。需要重新登录时，使用卡片提供的官方授权入口。"
      ] : mode === "send-failed" ? [
        "核对原账号、工作区和本次发送结果。只有已确认失败并匹配暂停的账号才能在账号页解除本次暂停。",
        "解除暂停不会重发。需要时另点「仅重试此账号」，确认设备和出口。没有对应入口时，可复制诊断给维护者核对。",
        sharedResumeCommand ? `维护者确认通道可以恢复后，在 ${host} 运行 ${sharedResumeCommand}，再点“更新状态”查看结果。` : "维护者核实暂停标识后，再决定是否恢复该通道。"
      ] : mode === "local-commit" ? [
        "本次配额复验已有候选结果，但本地核验、保存或正常配额页发布尚未结清，暂停仍保留。",
        !commit.hidden ? "点击“保存已有配额结果”只继续本地保存。若仍失败，保留诊断交由维护者修复，不先重复授权或查询。" : `由维护者核对 ${host} 上本次本地保存/发布错误与原任务的候选观测，修复后利用已有结果处理，不先重复授权或查询。`,
        "保留原任务和恢复链；不要删除暂停记录。技术详情列出已取得的本地错误类别。"
      ] : mode === "auth-unresolved" ? [
        "本次官方认证刷新没有确认写入新凭据，程序未查询配额，原错误和暂停仍保留。",
        "展开技术详情查看认证修复结果及已保存的客户端诊断；没有明确上游原因时，不据此认定必须重新登录。",
        externalLogin ? `在 ${host} 按原配置 ${loginSource} 的登录流程完成授权，返回此卡片更新状态；系统会核对同一来源、账号与工作区。请保留本次暂停记录。` : !relogin.hidden ? `若决定重新授权，点击“重新授权并复验配额”。${authorizationLocation}会显示本次官方授权入口。在配对设备的官方页面确认本账号身份，取得并验证配额后才结清原任务。` : `由维护者核对 ${host} 上本账号的后续认证恢复路径。普通登录可能仍受当前暂停约束；不要清除暂停、切换出口或重复检查。`
      ] : mode === "unreadable" ? [
        `在 ${host} 的终端运行 agent-monitor status，核对服务状态及显示的日志位置。`,
        "查看日志中的状态文件读取错误，修复对应文件的权限或格式；不要删除暂停记录来恢复发送。",
        "修复后点击“更新状态”。需要协助时，展开技术详情并复制诊断。"
      ] : mode === "identity" ? [
        "展开技术详情，确认页面读取到的账号来源、工作区和机器是否与目标账号一致。",
        `请在 ${host} 核对原账号的独立配置及凭据，不必切换默认登录；不要复制其他身份的凭据或换出口绕过。`,
        "恢复明确的原账号来源后点击“更新状态”。原来源无法恢复时，将本次暂停诊断交给维护者核对处置；本地留存用量仍可查看，共享暂停不因此自动清除。"
      ] : mode === "source-mismatch" ? [
        "保留两份记录，不要删除暂停或自行切换出口。",
        `下一次检查将在 ${host} 执行，并使用本次确认的出站路径；预览失败时不会发送配额检查请求。`,
        `若一次检查仍失败，页面不能替 ${host} 修复账号或部署；复制技术详情，交由 Agent Monitor 管理员核对汇总与机器记录。`
      ] : mode === "upstream-auth" ? [
        `核对上方检查对象。下一次检查将在 ${host} 执行，并先展示所选出站设备的出口预览。`,
        `已记录${authEvidence}；这条记录不能单独证明是凭据、权限还是服务端原因。不要直接换出口、重复登录或连续重试。`,
        `若一次检查仍失败，页面不能替 ${host} 修复账号或部署；复制技术详情，交由 Agent Monitor 管理员继续核对。`
      ] : mode === "read-error" ? [
        `核对上方检查对象。检查将在 ${host} 执行，并使用本次确认的出站路径，不会自动改走其他设备。`,
        "点击“确认出口并检查配额”前先核对所选网络路径；IP 或地区未知时会明确显示；预览失败时不会发送配额检查请求。",
        "若仍失败，保留暂停状态并复制技术详情交由管理员排查，不要重复盲试。"
      ] : mode === "failed" ? [
        "本次检查已经失败。保留暂停和诊断，先展开技术详情并复制诊断信息，不要直接重复检查。",
        `由 Agent Monitor 维护者核对 ${host} 上本次失败的阶段、错误码、账号与路由记录，按已核实原因处理；错误码本身不能证明需要换出口或重新登录。`,
        "完成处理后先更新状态；仍需验证配额时，再点击“处理后再次检查配额”并确认原路由出口。已有发送结果不会重放。"
      ] : [
        `核对上方检查对象。检查发生在 ${host}，不是自动使用打开网页这台设备的网络。`,
        `检查会通过 ${host} 的 Agent Monitor 路由桥执行；保持该机器原有出口，不切换节点。错误码本身不能确认是代理或登录故障。`,
        mode === "used" ? "点击“更新状态”查看是否已有检查结果。若检查机会一直占用，复制诊断排查服务日志；不要删除暂停或重复提交。" : "确认出口后点击“确认出口并检查配额”，只检查一次。若仍失败，保留结果并复制诊断继续定位，不反复盲试。"
      ];
      for (const text of instructions) list.appendChild(make("li", text));
      steps.append(make("strong", "排查步骤"), list);
      if (!reviewPause.hidden) {
        steps.hidden = !reviewingPause;
        if (reviewingPause) steps.appendChild(confirmReview);
      }
      const completed = currentAccount?.operation;
      if (mode === "ready" && !unrecordedRequest && !pendingRequest && last?.ok
          && completed?.stage === "succeeded" && completed.id === last.request?.operation_id
          && completed.quota_status === "observed" && completed.after && completed.after.observed_at === currentAccount.last_quota?.observed_at
          && (!last.reading_observed_at || last.reading_observed_at === completed.after.observed_at)) {
        const windows = [["5 小时", completed.after.five_hour_used_pct], ["7 天", completed.after.seven_day_used_pct],
          ...extraWindows(completed.after).map(w => [quotaDuration(w.minutes), w.used_pct])]
          .filter(([, used]) => typeof used === "number").map(([name, used]) => `${name}已用 ${used}%`);
        if (windows.length) {
          title.textContent = "已复验并保存此账号的配额";
          guidance.textContent = windows.join(" · ");
        }
      }
      renderLoginProgress(value);
      showRefusal(value);
      if (!value) return;
      context.replaceChildren();
      const add = text => context.appendChild(make("p", text));
      if (state?.last_quota_retry) {
        const retry = state.last_quota_retry;
        const first = retry.first_failure || {};
        add(`最近有限复读：${retry.account_label || "账号未记录"} · ${when(retry.at)}；${retry.outcome === "quota_confirmed" ? "当次已取得配额" : "当次未完成配额读取"}。这是历史处置记录，当前保护状态另行显示。`);
        if (first.rpc_message || first.detail) add(`首次错误（已脱敏${first.rpc_message_truncated ? "并截断" : ""}）：${first.rpc_message || first.detail}`);
        if (first.rpc_data !== undefined) add(`首次 RPC error.data（脱敏投影${first.rpc_data_truncated ? "，已截断" : ""}）：${first.rpc_data}`);
      }
      add(`执行机器：${value.machine}；状态读取于 ${when(value.observed_at)}。`);
      add(`查询账号：${a.account_label || "未取得"}；工作区：${a.account_id || "未取得"}。`);
      add(`账号来源：${({default:"默认 Codex 目录",managed:"托管账号 " + (a.profile || ""),configured:"服务配置指定目录"})[a.source] || "未知"}；凭据位置：${a.credential_path || "未取得"}。`);
      add("本地身份记录不证明上游登录有效。状态更新只读本地记录，不查询上游。检查配额使用本次确认的出站路径，不会发送或重发消息。");
      if (pause) {
        add(`当前暂停：${pause.id}；已记录的错误摘要：${pause.failure?.detail || "未记录，原因未核实"}`);
        const routeNote = quotaPauseRouteNote?.(pause);
        if (routeNote) add(routeNote);
        describeDiagnosticSummary(add, pause.failure?.detail);
      }
      add("诊断包含账号、机器、路径和地址。对外分享前请核对接收者及内容，不要直接公开发布。");
      details.replaceChildren();
      if (pause?.failure) {
        const diagnostic = recoveryDiagnostics({ok:false, failure:pause.failure}, null, "当前暂停的诊断");
        diagnostic.open = true;
        details.appendChild(diagnostic);
      }
      if (last) {
        const past = pause && !lastMatchesPause;
        const diagnostic = recoveryDiagnostics(last, null, past ? "历史恢复检查（与本次暂停分开）" : "最近一次恢复检查的诊断");
        diagnostic.open = !past;
        details.appendChild(diagnostic);
      }
      if (!last && !pause?.failure) details.appendChild(make("p", "尚无已保存的检查诊断。"));
    }
    async function refresh() {
      if (controller.signal.aborted) return;
      if (busy) { refreshPending = true; return; }
      refreshPending = false;
      clearTimeout(retryTimer);
      busy = true; read.disabled = probe.disabled = true;
      panel.setAttribute("aria-busy", "true");
      notice.textContent = "正在读取状态，不查询上游…";
      const readVersion = !scoped ? beginQuotaMachineRead(machine) : null;
      let savedLocally = false;
      if (!scoped && renderedQuotaRateLimits) renderQuotaAccounts(renderedQuotaRateLimits);
      try {
        const query = new URLSearchParams({machine});
        if (scoped) {
          if (profile) query.set("profile", profile);
          query.set("pause_scope", pauseScope);
        }
        const {response, value} = await requestJSON(`/api/quota-recovery?${query}`);
        if (!response.ok || !value.machine || !value.observed_at || !Object.hasOwn(value, "pause") || !Object.hasOwn(value, "active")) throw new Error(value.error || "状态回执不完整");
        if (scoped && (value.pause_scope !== "account" || value.account?.quota_profile !== profile
            || nativeSource !== (value.native_source === true))) throw new Error("账号恢复状态与所选对象不一致");
        if (scoped && sourceFailure && (value.machine !== machine ||
            (value.account.account_id && value.account.account_id !== sourceFailure.account_id)
            || (value.account.account_label && value.account.account_label.toLowerCase() !== sourceFailure.account_label.toLowerCase()))) {
          throw new Error("目标机器或账号来源已变化，请在原机器核对账号后更新状态。");
        }
        if (controller.signal.aborted) return;
        if (machinePauseId && value.machine !== machine) throw new Error("返回状态的机器与原暂停不符。");
        if (!scoped) updateQuotaMachineState(machine, value, readVersion);
        const originalPauseId = machinePauseId || (scoped && value.pause && sourceFailure?.pause?.id);
        const originalPauseEnded = originalPauseId && value.pause?.id !== originalPauseId;
        state = originalPauseEnded ? null : value;
        const submitted = pendingRequest || unrecordedRequest;
        if (submitted) {
          const last = value.last_recovery;
          const matched = submitted.id
            ? [value.last_recovery_refusal?.request_id, last?.request?.request_id,
                originalPauseEnded ? null : value.finished_recovery_request_id].includes(submitted.id)
            : value.machine === submitted.key.machine && (!submitted.host || submitted.host === value.source_host_identity)
              && matchesRecovery(submitted, last, value.pause?.id !== submitted.key.pause);
          if (matched) {
            savedLocally = Boolean(submitted.commit);
            pendingRequest = unrecordedRequest = null;
          } else if (originalPauseEnded || (!value.active && !value.pause)) {
            unrecordedRequest = submitted;
            pendingRequest = null;
          }
        }
        // A queued login can lose its confirmation after the POST returns.
        // The owner records this on the restored task. Compare two owner
        // times so reopening the card cannot restart the countdown.
        const queued = value.last_recovery_refusal;
        if (refusal?.queued) refusal = null;
        if (!refusal && !pendingRequest && queued && queued.pause_id === value.pause?.id
            && Number.isSafeInteger(queued.retry_after_seconds) && queued.retry_after_seconds > 0) {
          const elapsed = Date.parse(value.observed_at) - Date.parse(queued.observed_at);
          if (Number.isFinite(elapsed)) refusal = {queued:true, target:recoveryTarget(value),
            reauthorize:Boolean(value.account?.login_recovery), message:queued.detail,
            retryAt:performance.now() + queued.retry_after_seconds * 1000 - Math.max(0,elapsed)};
        }
        busy = false;
        notice.textContent = "";
        if (originalPauseEnded) {
          const last = value.last_recovery;
          const refusal = value.last_recovery_refusal;
          const originalResult = (last?.request?.pause_id || last?.pause_id) === originalPauseId ? last : null;
          render({machine, observed_at:value.observed_at, pause:null, active:null, last_recovery:originalResult,
            last_recovery_refusal:refusal?.pause_id === originalPauseId ? refusal : null});
          title.textContent = value.pause ? "原暂停记录已更新" : "原暂停已结束";
          guidance.textContent = value.pause ? "请返回总览核对最新暂停对应的账号，再从该账号行查看恢复。" : "这条记录无需继续恢复。";
        } else render(value);
        panel.currentReading = value;
        document.dispatchEvent?.(new Event("agent-monitor:recovery-state"));
      } catch (error) {
        state = null; busy = false; render(null);
        if (controller.signal.aborted) return;
        panel.currentReading = null;
        if (!scoped) updateQuotaMachineState(machine, null, readVersion);
        notice.textContent = `状态读取失败：${error.message}`;
        // A failed read invalidates any previous advice to wait. Only notify
        // this view, not listeners that request another account refresh.
        panel.closest?.("#quota-diagnostic-table")?.updateQuotaIssues?.();
      } finally {
        busy = false; read.disabled = false; panel.setAttribute("aria-busy", "false");
        if (refreshPending && !controller.signal.aborted) refresh();
      }
      if (savedLocally && !controller.signal.aborted) await onSaved?.();
    }
    panel.refresh = refresh;
    let lastAccountView;
    panel.setRecoveryAccount = account => {
      if (!appendLoginControls) return;
      const selected = account && profile === "monitor-" + account.id ? account : null;
      if (!selected && !currentAccount) return;
      const op = selected?.operation;
      const view = JSON.stringify([selected?.busy, selected?.account_quota_pause?.id, op?.id, op?.stage, op?.recovery?.pause_id,
        op?.browser_authorization_url, op?.browser_confirmation_required, op?.verification_url, op?.user_code,
        op?.after?.observed_at, selected?.last_quota?.observed_at]);
      currentAccount = selected;
      if (view === lastAccountView) return;
      lastAccountView = view;
      if (state && !busy) render(state);
    };
    panel.updateCollectionAccounts = accounts => {
      collectedAccounts = accounts;
      showHistory(state);
    };
    panel.updateSourceFailure = failure => { sourceFailure = failure; if (state) render(state); };
    read.addEventListener("click", refresh);
    reviewPause.addEventListener("click", () => {
      reviewingPause = state?.account?.shared_pause_review?.shared_pause_id || null;
      render(state);
    });
    confirmReview.addEventListener("click", async () => {
      const binding = state?.account?.shared_pause_review;
      if (!binding || !reviewingPause || binding.shared_pause_id !== reviewingPause || busy) return;
      busy = true; render(state);
      let message;
      try {
        const {response, value} = await requestJSON("/api/codex-accounts/review-shared-pause", {
          method:"POST", headers:{"Content-Type":"application/json", "X-Agent-Monitor":"codex-accounts"},
          body:JSON.stringify(binding),
        });
        message = response.ok ? "已记录本次处置。此账号的保护与原查询仍保留。" : value.error || "未能处置这笔暂停。";
      } catch {
        message = "未取得处置回执，请更新状态核对。";
      }
      reviewingPause = null;
      busy = false;
      await refresh();
      notice.textContent = message;
    });
    help.addEventListener("click", () => { steps.hidden = !steps.hidden; help.textContent = steps.hidden ? "查看排查步骤" : "收起排查步骤"; });
    resume.addEventListener("click", async () => {
      const message = await onContinue?.();
      if (typeof message === "string" && !controller.signal.aborted) notice.textContent = message;
    });
    copy.addEventListener("click", async () => {
      const text = ["Agent Monitor 恢复诊断", state ? "当前状态读取于 " + state.observed_at : "当前状态未核实；以下可能含历史记录", title.textContent, guidance.textContent, policyStatus.textContent, target.textContent, result.textContent, policyCommand.textContent, notice.textContent, context.textContent, details.textContent].join("\n\n");
      report.value = text; report.hidden = true;
      try {
        if (!window.navigator?.clipboard?.writeText) throw new Error("clipboard unavailable");
        await window.navigator.clipboard.writeText(text);
        copyNotice.textContent = "诊断信息已复制。";
      } catch (_) {
        report.hidden = false; report.focus(); report.select();
        copyNotice.textContent = "浏览器未允许自动复制；已选中下方信息，请手动复制。";
      }
    });
    checkNetwork.addEventListener("click", async () => {
      const pauseId = state?.pause?.id;
      if (!pauseId || checkNetwork.hidden || checkingNetwork || busy) return;
      checkingNetwork = true;
      checkNetwork.disabled = true;
      readingForPause = pauseId;
      networkReading.hidden = false;
      networkReading.textContent = "正在读取当前设备的网络配置记录…";
      try {
        const connection = await (getConnection ? getConnection() : window.AgentMonitor.requireRecoveryDevice?.(controller.signal));
        const {response, value} = await requestJSON("/api/codex-accounts/network-status", {
          method: "POST", headers: {"Content-Type":"application/json", "X-Agent-Monitor":"codex-accounts"},
          body: JSON.stringify({connection, observe_configuration:true}),
        });
        if (!response.ok || !value.connected || !Number.isSafeInteger(value.generation)
            || !Number.isFinite(value.observed_at)) throw new Error(value.error || "设备未提供当前配置记录。");
        if (controller.signal.aborted || state?.pause?.id !== pauseId) return;
        const previous = state.network_context?.device;
        const identity = previous?.id === connection.id ? "与原配额查询使用同一临时连接。"
          : previous ? `原配额查询记录为 ${previous.label || "未知设备"}，本次临时连接已更换。` : "原配额查询未记录连接身份。";
        let comparison = "";
        if (lastNetworkCheck?.pauseId === pauseId) {
          if (lastNetworkCheck.id !== connection.id) comparison = "与上次检查的临时连接不同，两次代次无法比较。";
          else if (lastNetworkCheck.generation === value.generation) comparison = "与上次检查为同一连接，配置代次保持不变。";
          else comparison = "与上次检查为同一连接，配置代次已变化。";
        }
        lastNetworkCheck = {pauseId, id:connection.id, generation:value.generation};
        const age = value.generation_age_seconds;
        const duration = Number.isSafeInteger(age) && age >= 0
          ? `自连接端启动或最近一次配置变化已过 ${age} 秒。` : "此连接端未提供距上次变化的时长。";
        const capability = value.browser_callback_supported === true ? "连接端支持浏览器授权回调。" : "此连接端尚未报告浏览器授权回调能力。";
        networkReading.textContent = `${capability}${when(value.observed_at * 1000)} · ${value.label} · 配置代次 ${value.generation}。${identity}${duration}${comparison}授权会话最多等待 10 分钟。`;
      } catch (error) {
        if (!controller.signal.aborted && state?.pause?.id === pauseId)
          networkReading.textContent = `设备网络状态未知。${error.message || "未取得当前读数。"} 本次未开始授权或查询配额。`;
      } finally {
        checkingNetwork = false;
        checkNetwork.disabled = busy;
      }
    });
    async function requestRecovery(reauthorize = false) {
      if (busy || (reauthorize ? relogin.disabled : probe.disabled) || !state) return;
      const target = recoveryTarget(state);
      const previous = state.last_recovery?.request?.pause_id === state.pause.id
        ? state.last_recovery.observed_at : null;
      clearTimeout(retryTimer);
      refusal = null;
      const request = {machine:state.machine,account_id:state.account.account_id,account_label:state.account.account_label,pause_id:state.pause.id,profile:state.account.quota_profile || ""};
      if (state.pause_scope === "account") request.pause_scope = pauseScope;
      if (canRenewAuth(state)) request.mode = "renew_auth";
      if (request.mode === "renew_auth" && state.account.source_digest) request.source_digest = state.account.source_digest;
      if (!reauthorize && state.account.credential_recovery) {
        const saved = state.account.credential_recovery;
        Object.assign(request, {mode: "verify_login", operation_id: saved.operation_id,
          source_digest: saved.source_digest, credential_digest: saved.credential_digest});
      }
      if (reauthorize) {
        request.mode = "reauthorize";
        delete request.source_digest;
        request.operation_id = state.account.login_recovery.operation_id;
      }
      unrecordedRequest = null;
      busy = true; read.disabled = probe.disabled = relogin.disabled = true;
      panel.setAttribute("aria-busy", "true");
      title.textContent = "正在准备出口确认";
      guidance.textContent = "请先核对这次操作使用的出站设备。确认前不会提交请求。";
      notice.textContent = "";
      let receipt, code, previewError, attempted = false, cancelled = false;
      try {
        if (!externalSource && request.profile.startsWith("monitor-")) {
          request.network_context = state.network_context;
          request.operation_id ||= state.network_context?.operation_id;
          request.connection = await (getConnection ? getConnection() : window.AgentMonitor.requireRecoveryDevice?.(controller.signal));
          if (!request.connection) throw new Error("请先连接本次恢复要使用的网络设备；未发出上游请求。");
        }
        const approval = await window.AgentMonitor.previewUpstream?.(
          [{email: request.account_label, account_id: request.account_id}],
          {...(request.connection ? {connection: request.connection, recovery_request: request} : {}), approval_action: request.mode === "reauthorize" ? "quota-login-recovery" : request.mode === "renew_auth" ? "quota-auth-recovery" : "quota-recovery", approval_scope: [request.machine, request.account_id, request.account_label, request.profile ? "profile:" + request.profile : "source:native", ...(request.mode ? [request.mode] : []), ...(request.operation_id ? [request.operation_id] : []), ...(request.pause_scope ? [request.pause_scope] : []), ...(request.source_digest ? [request.source_digest] : []), ...(request.credential_digest ? [request.credential_digest] : [])], approval_expected: request.pause_id, approval_machine: request.machine},
          controller.signal);
        if (!approval) {
          cancelled = true;
          throw new Error("已取消检查；未发出上游请求。");
        }
        // Correlate a lost POST reply with this attempt's local outcome. The
        // one-use egress confirmation independently authorizes the operation.
        if (["reauthorize", "verify_login"].includes(request.mode) && globalThis.crypto?.getRandomValues) {
          request.request_id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
        }
        attempted = true;
        title.textContent = reauthorize ? "正在准备官方授权页" : "正在检查配额…";
        guidance.textContent = reauthorize ? `本次官方授权入口就绪后会显示在${authorizationLocation}。` : "检查结束后会显示结果。";
        const {response, value} = await requestJSON("/api/quota-recovery", {method:"POST",headers:{"Content-Type":"application/json","X-Agent-Monitor":"action"},body:JSON.stringify({...request, confirmation: approval})},90000);
        code = response.status; receipt = value;
      } catch (error) {
        if (!attempted) {
          previewError = error?.message || "出口确认未完成，未发出检查请求。";
          if (!cancelled) refusal = {target, reauthorize, message:previewError, retryAt:error?.retryAt};
        }
      }
      if (attempted && receipt?.started === false && receipt.ok === false) {
        const wait = receipt.retry_after_seconds;
        refusal = {target, reauthorize, message:`本次检查未启动（Monitor HTTP ${code}）。${receipt.error || "请更新状态核对。"}`,
          retryAt:Number.isSafeInteger(wait) && wait > 0 ? performance.now() + wait * 1000 : null};
      }
      pendingRequest = attempted && !refusal && receipt?.ok !== true && !receipt?.failure
        ? {key:requestIdentity(request), id:request.request_id, previous} : null;
      busy = false;
      await refresh();
      if (cancelled || (!state && refusal)) notice.textContent = [refusal?.message || previewError, notice.textContent].filter(Boolean).join(" ");
      const storedRefusal = state?.last_recovery_refusal;
      if (receipt?.login_pending && !appendLoginControls && state?.pause?.id === request.pause_id
          && (state.active || state.browser_authorizing) && !(storedRefusal && storedRefusal.request_id === request.request_id)) {
        notice.textContent = `请在 ${request.machine} 的账号管理中，打开 ${request.account_label} 的账号卡，继续这次官方授权。`;
      }
      if (receipt?.ok && !receipt.login_pending) await onSaved?.();
      if (!receipt?.login_pending && (receipt?.ok || receipt?.failure)) {
        const diagnostic = recoveryDiagnostics({...receipt,request}, code);
        diagnostic.open = true; details.replaceChildren(diagnostic);
      }
      if (code && pendingRequest) {
        notice.textContent = `检查结果未核实（Monitor HTTP ${code}）。${receipt?.error || "请先更新状态，核对此次操作的结果。"}`;
      }
    }
    probe.addEventListener("click", () => requestRecovery());
    relogin.addEventListener("click", () => requestRecovery(true));
    commit.addEventListener("click", async () => {
      const binding = state?.account?.local_commit;
      const profile = state?.account?.quota_profile;
      if (busy || commit.disabled || externalSource || !binding || !profile?.startsWith("monitor-")) return;
      const submitted = {commit:binding.operation_id, host:state.source_host_identity,
        reading:binding.reading_observed_at,
        key:requestIdentity({machine:state.machine, profile, pause_scope:state.pause_scope || undefined,
          account_id:state.account.account_id, account_label:state.account.account_label,
          pause_id:binding.pause_id, operation_id:binding.quota_operation_id, mode:binding.mode})};
      busy = true; render(state);
      notice.textContent = "正在保存已有结果，不查询上游…";
      let success = false, message = "";
      try {
        const {response, value} = await requestJSON("/api/codex-accounts/commit-recovery", {
          method:"POST", headers:{"Content-Type":"application/json", "X-Agent-Monitor":"codex-accounts"},
          body:JSON.stringify({id:profile.slice("monitor-".length), machine:state.machine,
            operation_id:binding.operation_id, pause_id:binding.pause_id,
            ...(state.pause_scope === "account" ? {pause_scope:"account"} : {})}),
        });
        success = response.ok;
        message = success ? "已有配额结果已保存，原查询任务已结清；未发出上游请求。" : value.error || "本地保存未完成；先更新状态，不要重新授权。";
      } catch { /* Reconcile the saved event before interpreting a lost response. */ }
      unrecordedRequest = success ? null : submitted;
      busy = false;
      await refresh();
      if (success) await onSaved?.();
      if (success || (message && unrecordedRequest === submitted)) notice.textContent = message;
    });
    refresh();
    return panel;
  }

  function failureAccountKey(provider, failure) {
    if (typeof failure.account_id !== "string" || !failure.account_id.trim()) return null;
    if (provider.key !== "codex") return failure.account_id;
    if (typeof failure.account_label !== "string" || !failure.account_label.trim()) return null;
    return JSON.stringify([failure.account_id, failure.account_label.trim().toLowerCase()]);
  }

  function accountPauseProfile(failure) {
    if (failure?.pause?.scope !== "account" || !failure.pause.id || !failureAccountKey({key:"codex"}, failure)) return null;
    if (failure.pause.native === true && !failure.pause.profile) return "原生 Codex";
    const profile = failure.pause.profile;
    return typeof profile === "string" && profile && (!failure.account_profile || profile === failure.account_profile) ? profile : null;
  }

  function accountPauseSelection(failure) {
    return failure.pause.native === true ? {profile:"", pauseScope:"native"}
      : {profile:accountPauseProfile(failure), pauseScope:"profile"};
  }

  function quotaFailureGroups(provider, failures) {
    const groups = new Map();
    failures.forEach((failure, index) => {
      const kind = failure.pause?.id ? "paused" : quotaFailureKind(failure.reason, failure.query_state);
      const scope = failure.pause?.scope === "account"
        ? JSON.stringify(["account", failure.pause.profile, failureAccountKey(provider, failure)]) : "machine";
      const key = JSON.stringify([failure.machine, scope, kind, kind === "paused"
        ? failure.pause?.id || null
        : failureAccountKey(provider, failure) || failure.account_profile || index]);
      if (!groups.has(key)) groups.set(key, {key, machine:failure.machine, scope, kind, failures:[]});
      groups.get(key).failures.push(failure);
    });
    return [...groups.values()];
  }

  // Callers match the machine and pause ID before using the owner's policy.
  function isPostSendPause(pause) {
    return pause?.source?.action === "send" && ["quotaReadFailed", "quotaRefreshFailed"].includes(pause.reason);
  }

  function quotaRecheckSummary(value) {
    const manual = next => ({automatic:false, next});
    const account = value?.account, policy = value?.transport_recheck;
    if (!value?.pause?.id || value.pause.id === "unreadable" || value.pause_scope === "account"
        || !Number.isFinite(Date.parse(value.observed_at)) || !Object.hasOwn(value, "active")) {
      return manual("请核对当前状态和复查条件");
    }
    if (value.active || account?.saving_quota || value.browser_authorizing) return manual("已有操作在进行，请等结果再核对状态");
    if (account?.blocked_reason) return manual(account.blocked_reason);
    if (account?.resolution_reason || !account?.account_label || !account.account_id) return manual("请先在原机核对暂停账号");
    if (account.account_quota_pause) return manual("账号另有暂停，请分别核对账号和机器限制");
    if (account.local_commit?.pause_id === value.pause.id || value.pause.failure?.stage === "recovery_commit") {
      return manual("请先核对原机的配额保存结果");
    }
    if (account.replacement_credential_available || account.credential_recovery) return manual("请核对原账号的新凭据和恢复选项");
    if (value.pause.probe_attempt) return manual("本次复查机会已使用，请核对结果");
    if (value.send_preflight_pending) return manual("发送前配额检查失败，请在原设备确认出口后检查，"
      + (value.single_retry_pending ? "再返回卡片仅重试此账号" : "再返回原批次续发"));
    if (isPostSendPause(value.pause)) return manual("消息已发送，请确认原设备出口后补读配额，定时复查不接续这笔发送");
    if (!policy) return manual("请核对当前状态和复查条件");
    if (!["enabled", "disabled"].includes(policy.grant)) return manual("定时复查授权未核实，请在原机核对");
    if (policy.grant === "enabled" && ["awaiting_cycle", "follow_running", "native_after_use"].includes(policy.state)) {
      const due = new Date(policy.due_at * 1000);
      if (!Number.isFinite(policy.due_at) || !Number.isFinite(due.getTime())) return manual("最早复查时间未核实，请查看当前状态");
      if (policy.state === "native_after_use") {
        const earliest = due.getTime() <= Date.parse(value.observed_at) ? "" : `最早 ${formatDate(due.toISOString())} 后，`;
        return {automatic:true, next:`${earliest}原机有新的使用记录且缺少对应读数时，才会按周期复查。也可查看恢复操作`};
      }
      const condition = policy.state === "follow_running" ? "，仅当原账号运行任务时" : "";
      const when = due.getTime() <= Date.parse(value.observed_at) ? "下个采集周期" : `最早 ${formatDate(due.toISOString())} 后`;
      return {automatic:true, next:`${when}${condition}，符合条件时自动复查`};
    }
    if (policy.grant === "disabled") return manual("未授权定时复查，请查看恢复选项");
    return manual(transportRecheckCopy(policy, false, formatDate)[0] + "，请核对恢复条件");
  }

  // Follow the same grouping as the records below. A saved pause by itself
  // never authorizes automatic recovery.
  function collectionQuotaIssues(provider, {details, entries}) {
    const issues = [];
    const batches = new Map();
    for (const record of entries) {
      if (!record.identities) continue;
      const {failure, machine, kind, automatic, followup} = record;
      if (followup && batches.has(followup)) {
        batches.get(followup).count++;
        continue;
      }
      const profile = accountPauseProfile(failure);
      const who = [machine, profile || (record.scope !== "machine" ? failure.account_label : "")].filter(Boolean).join(" · ");
      const canCheck = Boolean(record.open?.parentNode);
      const impact = {
        paused: record.scope === "machine" ? "上次配额查询暂停" : "账号配额未更新",
        conflict: "成功标记与错误记录并存",
        busy: "上次通道占用",
        skipped: "配额未更新",
        pending: "待自动续查",
        error: "上次未取得新读数",
      }[kind];
      const next = automatic?.nextStep || (kind === "conflict" ? "请到总览核对观测时间和来源"
        : kind === "paused" && canCheck ? "先核对当前状态和复查条件"
        : "请核对原机和账号的采集记录");
      const issue = {
        target:"quota-diagnostics", key:provider.key + record.key, who:who || "机器未知",
        impact:`${provider.label} · ${impact}`, count:1, next, automatic:Boolean(automatic), canCheck,
        reveal(check) {
          details.open = true;
          if (followup) followup.open = true;
          if (check) record.open.click();
          else if (!followup) record.technical.open = true;
          return check && record.panel ? record.panel : followup?.querySelector("summary") || record.entry;
        },
      };
      if (provider.key === "codex" && kind === "paused" && machine && failure.pause?.id) {
        if (record.scope === "machine") {
          issue.machine = machine;
          issue.pauseId = failure.pause.id;
        } else if (profile) {
          issue.source = failure;
          issue.panel = () => record.panel;
        }
      }
      if (followup) batches.set(followup, issue);
      issues.push(issue);
    }
    return issues;
  }

  function renderQuotaDiagnostics(rateLimits, onIssues, sync) {
    const table = qs('#quota-diagnostic-table');
    if (!table) return;
    table.quotaDiagnosticSnapshot = rateLimits;
    table.quotaSyncSnapshot = sync;
    if (!table.quotaHashListener && window.addEventListener) {
      table.quotaHashListener = () => renderQuotaDiagnostics(table.quotaDiagnosticSnapshot, onIssues, table.quotaSyncSnapshot);
      window.addEventListener("hashchange", table.quotaHashListener);
      window.AgentMonitor?.onPageCleanup?.(() => {
        window.removeEventListener("hashchange", table.quotaHashListener);
        delete table.quotaHashListener;
      });
    }
    if (!table.children.length) table.textContent = '';
    const params = new URLSearchParams(window.location?.hash?.slice(1) || '');
    const selected = renderQuotaSourceDetails(rateLimits, params.get("quota-source"), table.quotaSyncSnapshot);
    const requestedMachine = params.get('quota-recovery'), pauseId = params.get('pause');
    const machinePauseId = params.get('machine-pause');
    const sourceFailure = pauseId && (rateLimits?.codex?.refresh_errors || []).find(f =>
      f.machine === requestedMachine && f.pause?.id === pauseId && accountPauseProfile(f));
    const knownMachine = requestedMachine && (
      (rateLimits?.codex?.accounts || []).some(account => account.machines?.includes(requestedMachine)) ||
      (rateLimits?.codex?.refresh_errors || []).some(failure => failure.machine === requestedMachine));
    for (const body of Array.from(table.children)) {
      if (!body.quotaRecoveryMachine) continue;
      if (body.quotaRecoveryMachine !== requestedMachine || body.quotaRecoveryPause !== pauseId || (body.machinePauseId || null) !== machinePauseId ||
          (body.staleQuotaRecoveryNotice && (sourceFailure || (machinePauseId && knownMachine)))) {
        body.quotaRecoveryPanel?.dispose();
        body.remove();
      }
    }
    const priorSubscriptions = Array.from(table.children).find(body => body.claudeSubscriptionHistory);
    priorSubscriptions?.remove();
    const historicalClaude = rateLimits?.claude?.historical_query_failures || [];
    if (knownMachine && (!pauseId || sourceFailure) && !Array.from(table.children).some(body =>
        body.quotaRecoveryMachine === requestedMachine && body.quotaRecoveryPause === pauseId && body.machinePauseId === machinePauseId)) {
      const body = document.createElement('tbody'), row = document.createElement('tr'), cell = document.createElement('td');
      body.quotaRecoveryMachine = requestedMachine;
      body.quotaRecoveryPause = pauseId;
      body.machinePauseId = machinePauseId;
      cell.colSpan = 10;
      const heading = document.createElement('h3');
      heading.textContent = sourceFailure ? `${requestedMachine} · ${sourceFailure.account_label} 的配额恢复` : `${requestedMachine} 当前查询状态与恢复`;
      const panel = createRecoveryPanel(requestedMachine, sourceFailure
        ? {sourceFailure, ...accountPauseSelection(sourceFailure)} : {machinePauseId});
      body.quotaRecoveryPanel = panel;
      body.dataset.quotaRecoveryTarget = requestedMachine;
      cell.append(heading, panel); row.appendChild(cell); body.appendChild(row); table.appendChild(body);
      panel.scrollIntoView?.({block: 'center'});
    }
    for (const body of Array.from(table.children)) {
      body.quotaRecoveryPanel?.updateCollectionAccounts(rateLimits?.codex?.accounts || []);
    }
    const issues = [];
    const eventCounts = {paused:0, error:0, skipped:0, conflict:0, busy:0, automatic:0, pending:0};
    QUOTA_PROVIDERS.forEach(provider => {
      const old = Array.from(table.children).find(body => body.quotaDiagnostics?.provider === provider.key);
      const failures = rateLimits?.[provider.key]?.refresh_errors || [];
      if (!failures.length && !old) return;
      const body = quotaFailureDetails(provider, failures, old, rateLimits?.codex?.accounts);
      const {details, entries} = body.quotaDiagnostics;
      if (!old) details.open = true;
      table.appendChild(body);
      issues.push(...collectionQuotaIssues(provider, body.quotaDiagnostics));
      for (const record of entries) {
        if (!record.identities) continue;
        const kind = record.kind === "skipped" && record.automatic ? "automatic" : record.kind;
        eventCounts[kind]++;
      }
      if (selected?.provider.key !== provider.key) return;
      const identity = failureAccountKey(provider, selected.account);
      if (!identity) return;
      for (const record of entries) {
        if (!record.identities?.has(identity)) continue;
        const jump = document.createElement("button");
        jump.type = "button";
        jump.className = "btn";
        jump.textContent = `查看 ${record.machine} 的${{paused:"暂停", skipped:"跳过", pending:"待查", conflict:"待核对", busy:"占用", error:"异常"}[record.kind]}记录`;
        jump.addEventListener("click", () => {
          details.open = true;
          if (record.followup) record.followup.open = true;
          record.entry.focus();
          record.entry.scrollIntoView({block:"center"});
        });
        selected.actions.appendChild(jump);
      }
    });
    const shortcut = qs("#quota-event-link");
    if (shortcut) {
      const labels = {paused:"暂停", error:"查询异常", skipped:"跳过或未执行", automatic:"待自动复查", pending:"待自动续查", conflict:"记录待核对", busy:"通道占用"};
      const stats = Object.entries(eventCounts).filter(([,count]) => count).map(([kind,count]) => `${labels[kind]} ${count} 条`);
      shortcut.hidden = !stats.length;
      shortcut.textContent = stats.length ? `展开全部记录 · ${stats.join(" · ")}` : "";
    }
    if (historicalClaude.length) {
      const history = document.createElement("tbody");
      history.claudeSubscriptionHistory = true;
      for (const failure of historicalClaude) {
        const row = document.createElement("tr"), cell = document.createElement("td");
        cell.colSpan = 10;
        const details = document.createElement("details"), summary = document.createElement("summary");
        summary.textContent = `${failure.machine} · Claude 用户已确认，当前无需操作`;
        details.className = "note-disclosure";
        const info = document.createElement("p");
        info.textContent = "原账号无有效订阅。上次采集时自动查询仍暂停，历史 403 已留存。订阅恢复后，再由维护者在原设备核验该账号的配额。";
        details.append(summary, info);
        cell.appendChild(details);
        row.appendChild(cell); history.appendChild(row);
      }
      table.appendChild(history);
    }
    if (requestedMachine && ((pauseId && !sourceFailure) || (machinePauseId && !knownMachine)) &&
        !Array.from(table.children).some(body => body.quotaRecoveryMachine === requestedMachine &&
          body.quotaRecoveryPause === pauseId && (body.machinePauseId || null) === machinePauseId)) {
      const body = document.createElement("tbody"), row = document.createElement("tr"), cell = document.createElement("td");
      body.quotaRecoveryPause = pauseId;
      body.quotaRecoveryMachine = requestedMachine;
      body.machinePauseId = machinePauseId;
      body.staleQuotaRecoveryNotice = true;
      cell.colSpan = 10;
      cell.textContent = "这条暂停记录已更新。请在概览中查看该账号的最新配额与恢复入口。";
      row.appendChild(cell); body.appendChild(row); table.prepend(body);
    }
    if (!table.children.length) table.textContent = '没有已记录的配额更新异常。';
    if (!onIssues) return;
    const linked = Array.from(table.children).find(body => body.quotaRecoveryMachine === requestedMachine)?.quotaRecoveryPanel;
    const linkedMachine = linked && !pauseId ? requestedMachine : null;
    const machines = [...new Set(issues.map(issue => issue.machine).filter(m => m && m !== linkedMachine))];
    const unknown = {impact:"当前配额状态未核实", next:"请查看恢复状态，确认是否仍暂停", automatic:false};
    const update = () => {
      if (table.quotaDiagnosticSnapshot !== rateLimits) return;
      const current = [];
      const seen = new Set();
      for (const issue of issues) {
        if (issue.source) {
          const panel = issue.source === sourceFailure ? linked : issue.panel();
          const state = panel?.currentReading;
          if (state?.pause === null) continue;
          const row = state === null ? {...issue, ...unknown} : {...issue};
          if (panel && panel === linked) row.reveal = check => check ? panel : issue.reveal(false);
          current.push(row);
          continue;
        }
        if (!issue.machine) { current.push(issue); continue; }
        const machine = issue.machine;
        const state = quotaMachineStates.get(machine);
        if (quotaMachinePending.has(machine)) { current.push(issue); continue; }
        if (state?.pause === null) continue;
        if (state && state.pause.id !== issue.pauseId && machine !== linkedMachine) {
          current.push({...issue, impact:"原暂停已变更", next:"请核对这台机器的最新状态"});
          continue;
        }
        if (seen.has(machine)) continue;
        seen.add(machine);
        const row = state ? {...issue, impact:"Codex 发送和配额刷新暂停", ...quotaRecheckSummary(state)}
          : {...issue, ...unknown};
        if (machine === linkedMachine) row.reveal = check => check ? linked : issue.reveal(false);
        current.push(row);
      }
      // An Overview link can open a current machine hold even when no
      // collection attempt for it has made it into the snapshot yet.
      if (linkedMachine && !seen.has(linkedMachine) && !issues.some(i => i.machine === linkedMachine)) {
        const state = quotaMachinePending.has(linkedMachine) ? null : quotaMachineStates.get(linkedMachine);
        if (state?.pause !== null) current.push({
          target:"quota-diagnostics", key:"live:"+linkedMachine, who:linkedMachine,
          ...(state ? {impact:"Codex 发送和配额刷新暂停", ...quotaRecheckSummary(state)} : unknown),
          reveal:() => linked,
        });
      }
      onIssues(current);
    };
    table.updateQuotaIssues = update;
    if (machines.length) readQuotaMachineStates(machines.sort()).then(update);
    update();
  }

  function quotaFailureDetails(provider, failures, previous, accounts = []) {
    const body = previous || document.createElement("tbody");
    if (!body.quotaDiagnostics) {
      const row = document.createElement("tr"), cell = document.createElement("td");
      cell.colSpan = 10;
      const details = document.createElement("details");
      details.className = "note-disclosure quota-failure-details";
      const summary = document.createElement("summary");
      details.appendChild(summary); cell.appendChild(details); row.appendChild(cell); body.appendChild(row);
      body.quotaDiagnostics = {provider:provider.key, details, summary, entries:[]};
    }
    const saved = body.quotaDiagnostics;
    const groups = quotaFailureGroups(provider, failures);
    const counts = {paused:new Set(), skipped:new Set(), pending:new Set(), conflict:new Set(), busy:new Set(), error:new Set()};
    const accountPauses = groups.filter(group => group.kind === "paused" && group.scope !== "machine").length;
    groups.forEach(group => { if (group.machine && group.scope === "machine") counts[group.kind].add(group.machine); });
    const labels = [["paused","暂停"],["skipped",failures.some(f => f.query_state === "skipped") ? "本轮跳过或停止" : "本轮未尝试"],["pending","待自动续查"],["conflict","记录待核对"],["busy","通道占用未查询"],["error","查询异常"]];
    const statuses = labels.filter(([key]) => counts[key].size).map(([key,label]) => `${counts[key].size} 台${label}`);
    if (accountPauses) statuses.push(`${accountPauses} 条账号暂停`);
    const status = statuses.join("，");
    const identities = new Set(failures.map(f => failureAccountKey(provider, f)).filter(Boolean));
    const unknown = failures.some(failure => !failureAccountKey(provider, failure));
    const accountsText = identities.size ? `；涉及 ${identities.size} 个账号${unknown ? "，另有账号身份未确认" : ""}` : "；账号身份未确认";
    saved.summary.textContent = failures.length ? `${provider.label} 采集详情（上次采集记录：${status || "机器未确认"}${accountsText}）` : `${provider.label} 最近恢复记录`;
    const remaining = [...saved.entries], next = [];
    const currentKeys = new Set(groups.map(group => group.key));
    for (const group of groups) {
      // Keep recorded failure context without counting affected observations
      // as attempts or inferring which account triggered the shared pause.
      const failure = group.failures.find(f => f.failure && Object.keys(f.failure).length) || group.failures[0];
      let index = remaining.findIndex(record => record.key === group.key);
      if (index < 0 && group.kind === "paused") index = remaining.findIndex(record =>
        record.machine === group.machine && record.scope === group.scope && record.kind === "paused" && !currentKeys.has(record.key));
      let record = index < 0 ? null : remaining.splice(index,1)[0];
      if (!record) {
        const entry = document.createElement("div"), note = document.createElement("p");
        entry.className = "quota-event";
        entry.tabIndex = -1;
        const effect = document.createElement("strong");
        effect.className = "quota-event-effect";
        entry.appendChild(effect);
        record = {effect, machine:failure.machine, scope:group.scope, entry, note, panel:null, pauseId:failure.pause?.id};
        record.accounts = document.createElement("ul");
        const roster = document.createElement("details");
        record.rosterSummary = document.createElement("summary");
        roster.append(record.rosterSummary, record.accounts);
        entry.appendChild(roster);
        if (failure.machine && (provider.key === "codex" || failure.query_state === "skipped")) {
          const open = document.createElement("button");
          open.type = "button"; open.textContent = "查看当前状态与恢复";
          open.addEventListener("click", () => {
            if (record.panel) return;
            open.disabled = true;
            const sourceFailure = record.failure;
            const options = {sourceFailure, ambiguousAccount: a => record.members.some(item =>
              item.account_label === a.account_label && item.account_id && item.account_id !== a.account_id)};
            if (sourceFailure.pause?.scope === "account") {
              if (!accountPauseProfile(sourceFailure)) return;
              Object.assign(options, accountPauseSelection(sourceFailure));
            }
            record.panel = createRecoveryPanel(record.machine, options);
            record.panel.updateCollectionAccounts(record.collectedAccounts);
            entry.appendChild(record.panel);
          });
          entry.appendChild(open); record.open = open;
          const sourceDetails = document.createElement("details"), sourceSummary = document.createElement("summary");
          sourceDetails.className = "recovery-source";
          sourceSummary.textContent = "采集记录与错误详情";
          record.sourceText = document.createElement("p");
          record.technical = sourceDetails;
          sourceDetails.append(sourceSummary, note, record.sourceText);
          entry.appendChild(sourceDetails);
        }
        if (!record.sourceText) {
          const details = document.createElement("details"), summary = document.createElement("summary");
          summary.textContent = "采集记录与错误详情";
          record.rawText = document.createElement("p");
          details.appendChild(summary);
          details.appendChild(note);
          record.technical = details;
          details.appendChild(record.rawText);
          entry.appendChild(details);
        }
        const copy = document.createElement("button"), copied = document.createElement("p"), report = document.createElement("textarea");
        copy.type = "button"; copy.textContent = "复制采集诊断";
        copied.setAttribute("role", "status");
        report.hidden = true; report.readOnly = true;
        report.setAttribute("aria-label", "采集诊断信息");
        copy.addEventListener("click", async () => {
          const text = [`${record.machine} · ${provider.label} 采集诊断`,
            "以下为上次采集记录，不是当前暂停状态；错误摘要可能已脱敏或截断。",
            record.note.textContent, Array.from(record.accounts.children, row => row.textContent).join("\n"),
            record.failure.pause?.id ? `暂停标识：${record.failure.pause.id}` : "未记录暂停标识",
            (record.sourceText || record.rawText).textContent].join("\n\n");
          report.value = text; report.hidden = true;
          try {
            if (!window.navigator?.clipboard?.writeText) throw new Error("clipboard unavailable");
            await window.navigator.clipboard.writeText(text);
            copied.textContent = "采集诊断已复制。";
          } catch (_) {
            report.hidden = false; report.focus(); report.select();
            copied.textContent = "浏览器未允许自动复制；已选中下方信息，请手动复制。";
          }
        });
        record.technical.append(copy, copied, report);
      }
      record.key = group.key; record.kind = group.kind; record.failure = failure;
      record.members = failures.filter(item => item.machine === failure.machine);
      if (record.open) {
        if (["skipped", "pending"].includes(failure.query_state) || group.kind === "conflict" || (failure.pause?.scope === "account" && !accountPauseProfile(failure))) record.open.remove();
        else if (!record.open.parentNode) record.entry.insertBefore(record.open, record.sourceText.parentElement);
      }
      record.accounts.textContent = "";
      const accountGroups = new Map();
      group.failures.forEach((item, index) => {
        const key = failureAccountKey(provider, item) || JSON.stringify([item.account_profile, index]);
        if (!accountGroups.has(key)) accountGroups.set(key, []);
        accountGroups.get(key).push(item);
      });
      record.identities = new Set(group.failures.map(item => failureAccountKey(provider, item)).filter(Boolean));
      const sourceName = f => accountPauseProfile(f) ? `恢复来源 ${accountPauseProfile(f)}`
        : f.account_profile ? `托管账号 ${f.account_profile}` : f.account_profile === "" ? "默认来源" : "来源未记录";
      const ambiguous = accountGroups.size === 1 && failure.account_label && failures.some(other =>
        other.machine === failure.machine && other.account_label === failure.account_label && !group.failures.includes(other));
      const sourceHint = ambiguous ? [...new Set(group.failures.map(sourceName))].join("、") : "";
      record.rosterSummary.textContent = accountGroups.size === 1 && failure.account_label
        ? `${failure.account_label} · 账号与来源` : `账号与来源（${accountGroups.size} 项）`;
      for (const items of accountGroups.values()) {
        const item = items[0], row = document.createElement("li");
        const sources = [...new Set(items.map(sourceName))];
        const label = typeof item.account_label === "string" && item.account_label.trim()
          ? item.account_label : failureAccountKey(provider, item) ? item.account_id : "账号身份未确认";
        const states = [...new Set(items.map(f => ({paused:"受暂停影响", pending:"待自动续查", conflict:"记录待核对", skipped:f.query_state === "skipped" ? "已跳过或停止" : "未执行", busy:"通道占用", error:"查询未完成"})[quotaFailureKind(f.reason, f.query_state)]))];
        row.textContent = `${label}${provider.key === "codex" && typeof item.account_id === "string" ? " · 工作区 " + item.account_id : ""} · ${sources.join("、")} · ${states.join("、")}`;
        record.accounts.appendChild(row);
      }
      record.panel?.updateSourceFailure(failure);
      const impact = group.kind === "paused" ? (group.scope === "machine" ? "上次机器查询暂停" : "上次账号查询暂停")
        : group.kind === "conflict" ? "成功标记与错误记录并存"
        : group.kind === "busy" ? "上次通道占用" : group.kind === "pending" ? "本轮尚未查询"
        : group.kind === "skipped" ? (failure.query_state === "skipped" ? "本轮跳过或停止" : "上次未查询")
        : "上次未取得新读数";
      let nextStep = "核对当前状态";
      if (group.kind === "conflict") nextStep = "到总览核对观测时间和来源";
      else if (group.kind === "pending") nextStep = "后续采集自动继续";
      else if (failure.query_state === "skipped") nextStep = pendingEgressCheck(failure)
        ? "按需提前自动复查出口一次" : "下个正常采集周期按需自动复查出口";
      else if (failure.pause?.scope === "account" && !accountPauseProfile(failure)) nextStep = "先核对账号来源";
      else if (!record.sourceText) nextStep = "展开错误详情，交原机维护者核对";
      else if (group.kind === "error") nextStep = "先核对错误详情，勿直接重试";
      record.effect.textContent = `${group.machine || provider.label}${sourceHint ? " · " + sourceHint : ""} · ${impact}，${nextStep}`;
      record.automatic = group.machine && !record.panel && group.scope === "machine" &&
        (group.kind === "pending" || (group.kind === "skipped" && group.failures.every(item => item.query_state === "skipped")))
        ? {impact, nextStep, sourceHint} : null;
      if (record.sourceText) {
        const statusText = {paused:"已暂停", pending:"待自动续查", conflict:"记录待核对", skipped:failure.query_state === "skipped" ? "已跳过或停止" : "未执行", busy:"通道占用", error:"未完成"}[group.kind];
        record.sourceText.textContent = group.failures.length === 1 ? failure.reason || "未记录错误详情"
          : group.failures.map(f => `${f.account_label || "账号身份未确认"}${f.account_profile ? " · " + f.account_profile : ""}：${f.reason || "未记录错误详情"}`).join("\n\n");
        if (failure.refresh_skip?.checked_at) {
          record.sourceText.textContent += `\n出口检查时间：${failure.refresh_skip.checked_at}（不是额度观测时间）。`;
        }
        for (const item of group.failures) {
          const {current, history} = egressFacts(item);
          const prefix = group.failures.length > 1 ? sourceName(item) + " · " : "";
          if (current.length) record.sourceText.textContent += "\n" + prefix + current.join(" ");
          if (history) record.sourceText.textContent += "\n" + prefix + history;
        }
        for (const target of failure.refresh_skip?.targets || []) {
          const country = target.country_code || "地区未知";
          const date = typeof target.observed_at === "number" ? new Date(target.observed_at * 1000) : null;
          const observed = date && Number.isFinite(date.getTime())
            ? ` · 观测于 ${formatDate(date.toISOString())}` : "";
          record.sourceText.textContent += `\n${target.host || "目标未记录"}：${country}${target.error ? " · " + target.error : ""}${observed}`;
        }
        const guidance = quotaFailureGuidance(failure);
        record.note.dataset.failureCategory = guidance.key;
        record.note.textContent = failure.machine + "：上次配额采集" + statusText + "；"
          + (group.scope !== "machine" ? "账号级暂停 · " : group.kind === "paused" ? "机器暂停 · " : "") + guidance.summary + "。" + guidance.action;
      } else {
        if (group.kind === "conflict" || group.kind === "pending") {
          const guidance = quotaFailureGuidance(failure);
          record.note.textContent = `${failure.machine} · ${guidance.summary}。${guidance.action}`;
        } else {
          record.note.textContent = `${failure.machine}：上次配额采集记录；当前暂停状态需另行核对。`
            + (provider.key === "claude" && failure.machine
              ? (group.kind === "paused" ? "暂停影响这台机器的 Claude 自动配额查询；" : "本次未取得新的 Claude 配额；")
                + "已留存用量仍可查看。请由该机器的维护者在原设备运行 agent-monitor upstream-holds status claude，只读取本地保护记录。若仍暂停，将下方诊断交给维护者核对原账号、访问权限与既定出口；不要仅凭旧错误重新登录或解除保护。恢复后从总览更新统计与配额，核对新的额度观测时间。"
              : "");
        }
        record.rawText.textContent = [...new Set(group.failures.map(f => f.reason))].join("；");
      }
      if (provider.key === "codex" && failure.pause?.id) {
        record.entry.dataset.codexPauseId = failure.pause.id; record.entry.tabIndex = -1;
      } else delete record.entry.dataset.codexPauseId;
      if (record.pauseId !== failure.pause?.id) record.panel?.refresh();
      record.pauseId = failure.pause?.id;
      next.push(record);
    }
    for (const record of remaining) {
      if (record.panel) {
        record.identities = null;
        record.effect.textContent = `${record.machine} · 最近恢复记录`;
        record.note.textContent = `${record.machine} · 最近恢复记录；当前状态见下方卡片。`;
        delete record.entry.dataset.codexPauseId;
        if (record.pauseId !== null) record.panel.refresh();
        record.pauseId = null;
        next.push(record);
      } else record.entry.remove();
    }
    appendQuotaEvents(saved, next);
    for (const record of next) {
      record.collectedAccounts = provider.key === "codex" ? accounts : [];
      record.panel?.updateCollectionAccounts(record.collectedAccounts);
    }
    saved.entries = next;
    return body;
  }

  // Share the next step while keeping each account’s diagnostics and links intact.
  function appendQuotaEvents(saved, entries) {
    const batches = new Map();
    for (const record of entries) {
      record.followup = null;
      if (!record.automatic) {
        saved.details.appendChild(record.entry);
        continue;
      }
      const key = JSON.stringify([record.machine, record.kind, record.automatic.nextStep]);
      if (!batches.has(key)) batches.set(key, []);
      batches.get(key).push(record);
    }
    const expanded = new Set();
    saved.followups?.forEach((node, key) => {
      if (node.open) expanded.add(key);
      node.remove();
    });
    saved.followups = new Map();
    for (const [key, batch] of batches) {
      const [first] = batch;
      if (batch.length === 1) {
        saved.details.appendChild(first.entry);
        continue;
      }
      const group = document.createElement("details"), summary = document.createElement("summary");
      group.className = "note-disclosure quota-auto-followup";
      group.open = expanded.has(key);
      const {impact, nextStep} = first.automatic;
      summary.textContent = `${first.machine} · ${impact} ${batch.length} 条，${nextStep}`;
      group.appendChild(summary);
      for (const record of batch) {
        record.followup = group;
        record.effect.textContent = record.automatic.sourceHint;
        group.appendChild(record.entry);
      }
      saved.details.appendChild(group);
      saved.followups.set(key, group);
    }
  }

  function codexMachineNotes(provider, account, concise) {
    const notes = [];
    for (const machine of account.machines || []) {
      const state = quotaMachineStates.get(machine);
      if (state?.pause) {
        const settled = settledAccountQuota(state);
        // Without event identity the recovery GET can return today's native login.
        const original = settled || (state.pause.failure?.account_fingerprint && !state.account?.resolution_reason);
        const source = original && failureAccountKey(provider, state.account || {});
        const row = failureAccountKey(provider, account);
        if (source && row && source === row) {
          notes.push({machine, pauseId:state.pause.id, text: settled ? `此账号配额已复验；${machine} 自动查询仍暂停`
            : isPostSendPause(state.pause) ? `${machine} 自动查询已暂停，本账号消息已发送，配额待补读`
            : `${machine} 自动查询已暂停，触发账号与此行一致`});
        } else if (!concise) {
          notes.push({text: `${machine} 自动查询已暂停，${source && row ? "暂停记录关联其他账号" : "触发账号未核实"}；通过这台机器自动查询此账号会受限`});
        }
      } else if (!state && !quotaMachinePending.has(machine) && quotaMachineStates.has(machine)) {
        notes.push({machine, text: `${machine} 暂停状态未核实`});
      }
    }
    return notes;
  }

  function quotaAccountFailures(provider, account) {
    const block = renderedQuotaRateLimits?.[provider.key];
    return (block?.refresh_errors || []).filter(failure => quotaFailureMatchesAccount(failure, account, block?.accounts || []));
  }

  function quotaRefreshNotice(provider, account, concise = false) {
    if (account.quota_status_reason) return account.quota_status_reason;
    const block = renderedQuotaRateLimits?.[provider.key];
    const failures = quotaAccountFailures(provider, account);
    if (quotaPresence(account) !== "in_use") return null;
    if (provider.key === "codex") {
      const notes = codexMachineNotes(provider, account, concise).map(item => item.text);
      if (concise) return notes.join("；") || null;
      const times = (account.machines || []).flatMap(machine => {
        const state = quotaMachineStates.get(machine);
        return state ? [`${machine}：${formatDate(state.observed_at)}`] : [];
      });
      if (times.length) notes.push(`暂停状态核对时间：${times.join("；")}`);
      if (failures.length) notes.push(`历史采集：${[...new Set(failures.map(failure => failure.machine))].join("、")} 曾有查询异常；原始记录见“采集与诊断”，不代表当前仍暂停`);
      return notes.join("。") || null;
    }
    if (!failures.length) return null;
    const failed = new Set(failures.map((failure) => failure.machine));
    const hasValue = provider.windows.some((spec) => quotaUsage(account[spec.used]).known);
    const sourceHealthy = account.reading_from && !failed.has(account.reading_from)
      && !(block?.signed_out_machines || []).includes(account.reading_from);
    const fresh = Number.isFinite(Date.parse(account.updated_at)) && !quotaIsStale(account.updated_at);
    if (sourceHealthy && fresh && hasValue) return null;
    if (failures.every(item => item.query_state === "skipped" && item.refresh_skip && !item.pause)) {
      return [...new Set(failures.map(item => (concise ? "" : item.machine + " ") + egressNotice(item)))].join(" · ");
    }
    const kinds = new Set(failures.map(({ reason, query_state }) => quotaFailureKind(reason, query_state)));
    const state = kinds.has("paused") ? "查询已暂停" : kinds.has("skipped") ? (failures.some(f => f.query_state === "skipped") ? "查询已跳过或停止" : "上次查询未执行")
      : kinds.has("conflict") ? "记录待核对" : kinds.has("busy") ? "查询通道占用" : kinds.has("pending") && !kinds.has("error") ? "待自动续查" : null;
    if (state) {
      if (concise) return `主动${state}`;
      const reading = hasValue ? (fresh ? (account.quota_observation?.source === "codex_session" ? "当前读数来自会话日志" : "当前读数仍在更新时限内") : "读数已过期，保留上次读数") : "暂无读数";
      const machines = [...new Set(failures.map((failure) => failure.machine).filter(Boolean))].join("、");
      return `${reading}；${machines} 的主动${state}，请在“采集与诊断”查看原因`;
    }
    if (concise) return hasValue ? "更新延迟" : "查询失败，暂无读数";
    return hasValue ? "更新延迟，保留上次读数；可点击刷新重试" : "暂不可用，可点击刷新重试";
  }

  // Stated, not warned about. A machine that is not signed in to a provider has
  // nothing to fix, but its absence from the figures above is still a fact the
  // reader needs — without this line, "node-c is not in the Claude row" and
  // "node-c's Claude number failed to arrive" look identical.
  //
  // It lives outside the table on purpose: a row would put a machine with no
  // account in the same visual class as accounts that have quota, and the
  // columns it would have to leave empty are the reason to read the table.
  function renderQuotaSignedOut(rateLimits, includeAbsent = false) {
    const note = qs("#quota-signed-out");
    if (!note) {
      return;
    }
    // Two different facts, and one sentence cannot carry both. A machine that
    // never signed in contributes nothing, so "not counted above" is true of
    // it. A machine whose sign-in lapsed usually still has a row up there,
    // holding the last reading it managed to take — saying that one is "not
    // counted above" contradicts the table directly above the sentence.
    //
    // The discriminator is `reading_from`, not membership of `machines`. One
    // account is commonly signed in on several machines and its row shows the
    // freshest of them, so a lapsed machine that is merely *listed* on a row
    // whose figure came from a different, still-working machine is not frozen
    // at all — the number beside the sentence is 20 minutes old and advancing.
    // Anything with no row of its own contributes nothing and reads as absent.
    const absent = [];
    const frozen = [];
    QUOTA_PROVIDERS.forEach((provider) => {
      const block = rateLimits?.[provider.key];
      const showing = new Set(
        (block?.accounts || []).filter((account) => account.account_state === "known")
          .map((account) => account.reading_from).filter(Boolean),
      );
      (block?.signed_out_machines || []).forEach((machine) => {
        (showing.has(machine) ? frozen : absent).push(`${machine} 的 ${provider.label}`);
      });
    });

    const sentences = [];
    if (includeAbsent && absent.length) {
      sentences.push(`未登录，未提供账号配额 —— ${absent.join("、")}。`);
    }
    if (frozen.length) {
      sentences.push(
        `来源机器未登录：${frozen.join("、")}。`,
      );
    }
    note.dataset.tone = frozen.length ? "warning" : "neutral";
    note.textContent = sentences.join(" ");
    note.hidden = !sentences.length;
  }

  function appendRememberedAccounts(table, entries, expanded, onToggle) {
    if (!entries.length) {
      return;
    }
    const summaryBody = document.createElement("tbody");
    summaryBody.className = "quota-past-summary";
    const summaryRow = document.createElement("tr");
    summaryRow.className = "quota-row quota-summary";
    const summaryCell = document.createElement("td");
    summaryCell.colSpan = quotaColumnCount();
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "quota-toggle quota-past-toggle";
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.setAttribute("aria-controls", "quota-past-accounts");
    toggle.textContent = `${entries.some(({client, provider, account}) => client ? account.disabled : quotaAccountDisabled(provider, account)) ? "已停用与历史账号" : "历史账号"}（${entries.length}）`;
    summaryCell.appendChild(toggle);
    summaryRow.appendChild(summaryCell);
    summaryBody.appendChild(summaryRow);

    const historyBody = document.createElement("tbody");
    historyBody.id = "quota-past-accounts";
    historyBody.className = "quota-history";
    historyBody.hidden = !expanded;
    entries.forEach(({ client, provider, account }) => {
      if (client) {
        historyBody.appendChild(clientQuotaRow({client,account}));
        return;
      }
      const row = quotaAccountRow(provider, account);
      // Historical values can be present even when that column is absent
      // from the current group. Keep them directly readable in the history row.
      if (table.dataset.shortUnknown === "true") {
        const display = quotaDisplayReading(provider, account);
        const parts = [];
        if (display.quota_status === "no_subscription" || !provider.windows.some(spec => spec.key === "5h")) {
          parts.push("不适用");
        } else {
          const used = display.five_hour_used_pct;
          parts.push(quotaUsage(used).known ? "上次余量 " + quotaHeadroom(used).exact : "余量未知");
          if (table.dataset.shortResetUnknown === "true" && display.five_hour_resets_at) {
            parts.push(formatQuotaReset(display.five_hour_resets_at));
          }
        }
        const note = document.createElement("span");
        note.className = "quota-history-window";
        note.textContent = "5 小时 · " + parts.join(" · ");
        row.children[0].appendChild(note);
      }
      historyBody.appendChild(row);
    });
    toggle.addEventListener("click", () => {
      const open = historyBody.hidden;
      historyBody.hidden = !open;
      onToggle?.(open);
      toggle.setAttribute("aria-expanded", String(open));
      updateSyncOverviewLink();
    });
    table.appendChild(summaryBody);
    table.appendChild(historyBody);
  }

  function quotaBody(provider, accounts) {
    const body = document.createElement("tbody");
    accounts.forEach((account) => body.appendChild(quotaAccountRow(provider, account)));
    return body;
  }

  // Each provider keeps its own measurement units, owner and authorization.
  // Only the presentation and the account filters are shared.
  function quotaPart(tag, text, cls) {
    const part = document.createElement(tag);
    if (text != null) part.textContent = text;
    if (cls) part.className = cls;
    return part;
  }

  function clientQuotaEntries(container, rateLimits) {
    if (!container) return [];
    const groups = container.groups || [];
    const machine = qs("#quota-machine");
    const names = new Set(groups.map(p => p.machine));
    for (const provider of QUOTA_PROVIDERS) {
      for (const account of rateLimits?.[provider.key]?.accounts || []) {
        for (const host of account.machines || []) names.add(host);
      }
    }
    if (quotaFilter.machine) names.add(quotaFilter.machine);
    const machines = [...names].filter(Boolean).sort();
    if (machine.dataset.names !== JSON.stringify(machines)) {
      const option = name => {
        const item = quotaPart("option",name || "全部机器");
        item.value = name;
        return item;
      };
      machine.replaceChildren(option(""), ...machines.map(option));
      machine.dataset.names = JSON.stringify(machines);
    }
    machine.value = quotaFilter.machine;
    const terms = quotaFilter.search.toLowerCase().trim().split(/\s+/);
    const rows = [];
    const empty = qs("#quota-unregistered");
    const expanded = empty.querySelector("details")?.open;
    empty.replaceChildren();
    const missing = [];
    for (const p of groups) {
      if (quotaFilter.provider !== "all" && quotaFilter.provider !== p.id) continue;
      if (quotaFilter.machine && p.machine !== quotaFilter.machine) continue;
      const matches = text => terms.every(t => [p.name,p.id,p.machine,text].join(" ").toLowerCase().includes(t));
      const accounts = p.accounts.filter(a => !a.setup_only);
      if (!accounts.length && matches("")) {
        const link = quotaPart(p.register ? "a" : "span", p.name + " · " + p.machine +
          (p.pause ? " 暂停：" + p.pause.reason : p.installed === false ? " 未检测到客户端" :
            p.installed && p.register ? (p.id === "grok" ? " 已安装 · 查看接入方式" : " 已安装 · 接入账号") : p.register ? " 登记" : " 暂无账号"));
        if (p.register) {
          link.href = p.register;
          link.addEventListener("click", () => {
            const url = new URL(link.href);
            url.searchParams.set("return", dependencies.quotaReturnUrl(true));
            link.href = url.href;
          });
        }
        link.dataset.provider = p.id;
        link.dataset.machine = p.machine;
        if (p.installed === false && !p.pause) missing.push(link);
        else empty.append(link);
      }
      for (const a of accounts) {
        if (matches([a.identityText,a.quota?.observed_email,a.id,a.plan].join(" "))) rows.push({client:p,account:a});
      }
    }
    if (missing.length) {
      const details = quotaPart("details");
      details.open = Boolean(expanded);
      details.append(quotaPart("summary","未安装（" + missing.length + "）"));
      for (const item of missing) details.append(item, quotaPart("br"));
      empty.append(details);
    }
    empty.hidden = !empty.childElementCount;
    return rows;
  }

  function sortCombined(entries, clients, order) {
    const rows = entries.concat(clients);
    const first = clients[0]?.account.quota?.windows?.[0];
    const comparable = !entries.length && first && first.unit !== "unknown" && clients.every(({client,account}) => {
      const windows = account.quota?.windows;
      return client.id === clients[0].client.id && windows?.length === 1 && windows[0].unit === first.unit
        && windows[0].label === first.label && windows[0].model === first.model;
    });
    const observed = order.sort.startsWith("observed");
    const reset = order.sort.startsWith("reset");
    const windowKey = order.window;
    if (clients.length && !entries.length) {
      for (const option of qs("#quota-sort").options) {
        option.disabled = !comparable && !["default", "observed", "observed_asc"].includes(option.value);
      }
      if (!observed && !comparable) qs("#quota-sort").value = "default";
    }
    if (!entries.length && !clients.length) return rows;
    const status = qs("#quota-window-status");
    if (!observed && order.sort !== "default" && clients.length && (entries.length || comparable)) {
      const note = comparable ? first.label : (windowKey === "seven_day" ? "7 天" : "5 小时") + "，其他周期列在后面";
      status.textContent = (status.hidden ? "" : status.textContent + " · ") + "排序窗口：" + note;
      status.hidden = false;
    }
    if (order.sort === "default" || (!observed && !comparable)) return rows;
    const now = Date.now();
    function key({client, provider, account}) {
      if (!client) return Date.parse(quotaDisplayReading(provider, account).updated_at);
      if (observed) return Date.parse(account.quota?.observed_at ?? account.observed_identity?.observed_at ?? account.identity_observed_at);
      const w = account.quota.windows[0];
      const time = Date.parse(w.reset_at);
      if (w.disabled || time <= now || clientHistorical(client, account)) return NaN;
      return reset ? time : w.remaining;
    }
    const sign = ["observed", "remaining_desc", "reset_desc"].includes(order.sort) ? -1 : 1;
    return rows.sort((a,b) => {
      const x = key(a), y = key(b);
      return Number.isFinite(x) && Number.isFinite(y) ? sign*(x-y) : Number.isFinite(y)-Number.isFinite(x);
    });
  }

  function quotaRowCells(row, {identity, agent, machine, windows, credits, updated, actions}) {
    const columns = ["账号", "客户端", "机器", "配额", "更新", "操作"];
    const periods = quotaPart("td");
    periods.colSpan = 3;
    const grid = quotaPart("div",null,"quota-periods");
    for (const label of ["周期","剩余额度","重置时间"]) grid.append(quotaPart("span",label,"period-heading"));
    for (const fields of windows) grid.append(...fields);
    if (!windows.length) grid.append(quotaPart("div","—"));
    periods.append(grid);
    const cells = [identity, agent, machine, periods, updated, actions];
    if (comparingResetCredits()) {
      columns.splice(4,0,"额外重置次数");
      cells.splice(4,0,credits || quotaPart("td","—"));
    }
    cells.forEach((cell, i) => {cell.dataset.label = columns[i]; row.append(cell);});
    return row;
  }

  function clientHistorical(client, account) {
    const at = account.quota?.observed_at;
    const last = account.last?.quota;
    // A passive snapshot does not carry the owner's interruption or failure state.
    return !client.managed || account.interruptedReading || quotaIsStale(at) || !Number.isFinite(Date.parse(at))
      || Date.parse(at) > Date.now() || client.pause || account.hold || account.conflict || account.disabled
      || (last && last.status !== "completed" && Date.parse(last.updated_at) >= Date.parse(at));
  }

  function clientQuotaRow({client, account}) {
    const row = quotaPart("tr", null, "quota-row");
    row.dataset.provider = client.id;
    const identity = quotaPart("td", null, "quota-identity");
    row.dataset.profile = account.id;
    const quota = account.quota;
    const label = a => a.observed_identity?.email || (a.observed_identity && a.name === "原生默认" ? "Grok 原生账号" : a.name)
      || a.identity?.email || a.quota?.observed_email || a.id;
    const same = client.accounts.filter(a => label(a) === label(account));
    const suffix = account.identity?.workspace;
    const unique = suffix && same.filter(a => a.identity?.workspace === suffix).length === 1;
    const title = same.length > 1 ? label(account) + " · " + (unique ? suffix : account.id.slice(-6)) : label(account);
    const name = quotaPart("strong", title, "quota-account-label");
    name.title = title;
    identity.append(name);
    const pause = account.hold || client.pause;
    const action = {quota:"恢复查询", send:"核对发送", login:"核对登录"}[pause?.action] || "查看暂停";
    const affected = pause?.profile_id === account.id;
    const stale = clientHistorical(client, account);
    const actions = quotaPart("td");
    for (const message of [account.disabled && "已停用", account.conflict && "账号已变更，需核对",
      pause?.action === "send" && "请勿重复发送", account.quota_notice,
      !quota?.windows?.length && !account.quota_notice && !pause && "暂无额度",
      quota?.observed_email && !title.includes(quota.observed_email)
        && (quota.source === "agy 原生查询" ? "上次查询 " : "上次上报 ") + quota.observed_email]) {
      if (message) actions.append(quotaPart("small",message,"quota-history-note"));
    }
    if (account.href) {
      const manage = quotaPart("a",pause ? (affected ? action : "查看暂停") : "管理");
      const update = () => {
        const url = new URL(account.href, window.location.origin);
        url.searchParams.set("return", dependencies.quotaReturnUrl(true));
        manage.href = url.pathname + url.search;
      };
      update();
      for (const event of ["focus","pointerdown","click","contextmenu"]) manage.addEventListener(event, update);
      actions.append(manage);
    } else actions.append(quotaPart("span","只读"));
    const windows = (quota?.windows || []).map(w => {
      const reading = client.reading(w);
      const reset = Date.parse(w.reset_at);
      const value = quotaPart("div", (reading.expired && !stale ? "上次 " : "") + reading.value.replace(/^剩余 /, ""), reading.expired || stale ? "expired-value" : "");
      const time = quotaPart("div", reading.expired ? "重置时间已过" : Number.isFinite(reset) ? formatQuotaReset(reset/1000) : "未知");
      time.title = reading.reset;
      return [quotaPart("div",[w.label,w.model].filter(Boolean).join(" · ")),value,time];
    });
    const identityAt = account.observed_identity?.observed_at || account.identity_observed_at;
    const updated = quotaPart("td",quota?.observed_at ? quotaObservationAge(quota.observed_at) : "—");
    if (!quota && identityAt) {
      updated.textContent = quotaObservationAge(identityAt);
      updated.append(quotaPart("small",account.observed_identity?.source === "Grok 登录记录" ? "登录记录" : account.observed_identity ? "终端观察" : "核实身份","quota-history-note"));
      updated.title = formatDate(identityAt);
    }
    if (quota?.observed_at) {
      const source = !client.managed ? "原机快照" : ["agy 原生查询","Grok 原生查询"].includes(quota.source) ? "原生查询" : quota.observed_email ? "终端上报" : "";
      const note = [source, stale && "历史值"].filter(Boolean).join(" · ");
      if (note) updated.append(quotaPart("small", note, "quota-history-note"));
      updated.title = [formatDate(quota.observed_at),quota.source,
        client.managed && (account.automatic ? "自动查询已启用" : account.automatic_notice || "未启用自动查询")].filter(Boolean).join(" · ");
    }
    return quotaRowCells(row,{identity,agent:quotaPart("td",client.name),machine:quotaPart("td",client.machine || "未知"),windows,updated,actions});
  }

  function comparisonRow(row, provider, account, display, updated, details) {
    const identity = quotaAccountCell(provider, account, comparisonException(provider,display));
    const plan = quotaPlanCell(display,provider);
    const tier = quotaPart("div",null,"account-tier");
    tier.dataset.label = "套餐";
    if (plan.textContent !== "—") {
      if (plan.querySelector(".unknown-origin")) tier.textContent = quotaPlanLabel(display.account_plan,provider) + "（待核实）";
      else tier.append(...plan.childNodes);
      identity.append(tier);
    }
    const actions = quotaPart("td");
    const controls = identity.querySelector(".quota-account-links");
    const profile = provider.key === "codex" && codexProfile(account);
    if (profile?.id) {
      const manage = quotaPart("button","管理","btn");
      manage.type = "button";
      manage.onclick = () => window.AgentMonitor.openCodexAccount(profile.id);
      actions.append(manage);
    }
    if (controls) actions.append(controls);
    if (!actions.textContent) actions.textContent = "只读";
    function field(cell,label) {
      cell.dataset.label = label;
      return cell;
    }
    const windows = QUOTA_COLUMNS.map(spec=>{
      const label = spec.key === "5h" ? "5 小时" : "7 天";
      const period = quotaPart("div",label);
      period.dataset.window = spec.key === "5h" ? "five_hour" : "seven_day";
      return [period,field(quotaWindowCell(provider,spec,display,"div"),label+"余量"),
        field(quotaResetCell(provider,spec,display,"div"),label+"重置")];
    });
    for (const w of extraWindows(display)) {
      const label = quotaDuration(w.minutes);
      const expired = quotaResetState(w.resets_at, Date.now()) === "passed";
      windows.push([quotaPart("div",label),quotaPart("div", Number.isFinite(w.used_pct) ? +(100-w.used_pct).toFixed(2)+"%" : "未知", expired ? "expired-value" : ""),
        quotaPart("div",expired ? "重置时间已过" : formatQuotaReset(w.resets_at))]);
    }
    const history = quotaPresence(account) === "remembered" || row.dataset.disabled === "true" || display.quota_status && display.quota_status !== "current";
    if (!comparingResetCredits() && provider.key === "codex" && display.reset_credits) {
      const extra = quotaResetCreditsCell(provider,display,"div");
      extra.dataset.quotaField = "额外重置次数";
      extra.prepend(quotaPart("span","额外重置次数 "));
      details.append(extra);
    }
    if (!history) {
      const age = quotaPart("span",quotaObservationAge(display.updated_at),"reading-time");
      if (display.updated_at) age.title = [formatDate(display.updated_at),quotaReadingSource(display)].join(" · ");
      updated.prepend(age);
      const summary = details.querySelector("summary");
      summary.textContent = "诊断";
      summary.setAttribute("aria-label","查看 " + quotaAccountName(account) + " 的诊断");
      // Routine evidence stays available on request. A restriction, recovery
      // action or unresolved notice keeps its own direct path.
      if (!display.unverified_session && !updated.querySelector("a:not(.quota-source-link),button:not(.quota-reset-credit-count)")
          && updated.children.length === 2 && !identity.querySelector(".quota-assessment")) {
        details.dataset.routine = "true";
        details.hidden = !qs("#quota-show-diagnostics")?.checked;
      }
    }
    const credits = comparingResetCredits() ? quotaResetCreditsCell(provider,display,"td") : null;
    return quotaRowCells(row,{identity,agent:quotaProviderCell(provider),machine:quotaMachinesCell(account),windows,credits,updated,actions});
  }


  function quotaAccountRow(provider, account) {
    const row = document.createElement("tr");
    row.className = "quota-row";
    row.dataset.disabled = String(quotaAccountDisabled(provider, account));
    row.dataset.presence = quotaPresence(account);
    if (quotaPresence(account) === "remembered") {
      row.classList.add("remembered");
    }
    if (account.account_state === "known" && typeof account.account_id === "string" && account.account_id) {
      row.dataset.provider = provider.key;
      row.dataset.accountId = account.account_id;
      row.dataset.accountLabel = JSON.stringify(account.account_label ?? null);
      const recordTime = account.last_observation?.recorded_at || account.recorded_at || account.updated_at;
      if (typeof recordTime === "string" && recordTime) {
        row.dataset.observedAt = recordTime;
      }
    }
    if (account.account_state !== "known") {
      row.classList.add("unattributed");
    }
    const display = quotaDisplayReading(provider, account);
    const stale = quotaIsStale(display.updated_at);
    if (stale) {
      // Keep the machine-readable age state; observation age is visible in
      // the update cell without repeating a stale warning on each row.
      row.classList.add("stale");
    }

    const updated = quotaUpdatedCell(provider, display, quotaRefreshNotice(provider, account));
    const details = updated.children[0];
    if (qs?.("#quota-machine")) return comparisonRow(row,provider,account,display,updated,details);
    row.appendChild(quotaAccountCell(provider, account, comparisonException(provider, display)));
    row.appendChild(quotaProviderCell(provider));
    QUOTA_COLUMNS.forEach(spec => {
      row.appendChild(quotaWindowCell(provider, spec, display));
      row.appendChild(quotaResetCell(provider, spec, display));
    });
    const labels = ["账号", "服务商", "5 小时余量", "5 小时重置", "7 天余量", "7 天重置"];
    if (comparingResetCredits()) {
      row.appendChild(quotaResetCreditsCell(provider, display, "td"));
      labels.push("额外重置次数");
    }
    row.appendChild(quotaPlanCell(display, provider));
    row.appendChild(quotaMachinesCell(account));
    row.appendChild(updated);
    labels.push("套餐", "机器", "配额更新");
    if (!comparingResetCredits() && provider.key === "codex") {
      const fields = document.createElement("dl");
      fields.className = "quota-reading-fields";
      const term = document.createElement("dt");
      term.textContent = "额外重置次数";
      const value = quotaResetCreditsCell(provider, display);
      value.dataset.quotaField = term.textContent;
      fields.appendChild(term);
      fields.appendChild(value);
      details.appendChild(fields);
    }
    Array.from(row.children).forEach((cell, index) => { cell.dataset.label = labels[index]; });
    return row;
  }

  let quotaTooltipId = 0;

  function quotaResetCreditsCell(provider, account, tag = "dd") {
    const cell = document.createElement(tag);
    cell.className = "numeric quota-reset-credits-cell";
    if (provider.key !== "codex") {
      cell.textContent = "不适用";
      return cell;
    }
    const value = account.reset_credits;
    const count = value?.available_count;
    const known = Number.isInteger(count) && count >= 0;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "quota-reset-credit-count";
    button.dataset.quotaTooltipKey = JSON.stringify([provider.key, account.account_id, account.account_label, "credits"]);
    const expired = known && count > 0 && Array.isArray(value.credits)
      && value.credits.some(credit => Number.isFinite(credit?.expires_at) && credit.expires_at * 1000 <= Date.now());
    button.textContent = expired ? `上次 ${count} 次 · 到期后待更新` : known ? `${count} 次` : "未知";
    button.setAttribute("aria-label", `额外重置次数：${button.textContent}，查看到期时间`);
    const detail = document.createElement("div");
    detail.className = "quota-tooltip-details";
    const line = (text) => {
      const node = document.createElement("p");
      node.textContent = text;
      detail.appendChild(node);
    };
    line(known ? `额外重置次数：${count} 次` : "尚未取得额外重置次数");
    if (known) {
      const rows = Array.isArray(value.credits) ? value.credits : null;
      if (rows === null || (count > 0 && !rows.length)) {
        line("服务端未返回到期明细。");
      } else {
        rows.forEach((row, index) => {
          let expiry = "到期时间未知";
          if (row && Object.hasOwn(row, "expires_at")) {
            if (row.expires_at === null) expiry = "不过期";
            else if (typeof row.expires_at === "number" && Number.isFinite(row.expires_at)) {
              const date = new Date(row.expires_at * 1000);
              if (Number.isFinite(date.getTime())) expiry = `${formatDate(date.toISOString())} 到期`
                + (date.getTime() <= Date.now() ? "（时间已过，次数待刷新确认）" : "");
            }
          }
          line(`第 ${index + 1} 次：${expiry}`);
        });
        if (rows.length < count) line(`服务端仅返回 ${rows.length} / ${count} 笔明细。`);
        if (rows.length > count) line("次数与明细不一致，请刷新配额确认。");
      }
    } else {
      line("可通过现有配额查询获取；未取得记录不代表 0 次。");
    }
    if (known && account.updated_at) line(`观测时间：${formatDate(account.updated_at)}`);
    return bindQuotaTooltip(cell, button, detail);
  }

  function bindQuotaTooltip(cell, button, detail) {
    detail.id = `quota-tooltip-${++quotaTooltipId}`;
    detail.setAttribute("role", "tooltip");
    button.setAttribute("aria-describedby", detail.id);
    button.setAttribute("aria-expanded", "false");
    const popover = typeof detail.showPopover === "function";
    if (popover) detail.setAttribute("popover", "auto");
    else detail.hidden = true;
    const isOpen = () => popover ? detail.matches(":popover-open") : !detail.hidden;
    if (popover) detail.addEventListener("toggle", () => {
      button.setAttribute("aria-expanded", String(isOpen()));
    });
    const hide = () => {
      if (!isOpen()) return;
      if (popover) detail.hidePopover();
      else detail.hidden = true;
      button.setAttribute("aria-expanded", "false");
    };
    const show = () => {
      if (isOpen()) return;
      if (popover) {
        detail.showPopover();
        const anchor = button.getBoundingClientRect();
        const box = detail.getBoundingClientRect();
        detail.style.left = `${Math.max(8, Math.min(anchor.left, window.innerWidth - box.width - 8))}px`;
        detail.style.top = `${Math.max(8, Math.min(anchor.bottom, window.innerHeight - box.height - 8))}px`;
      } else detail.hidden = false;
      button.setAttribute("aria-expanded", "true");
    };
    cell.addEventListener("mouseenter", show);
    cell.addEventListener("mouseleave", () => { if (!cell.contains(document.activeElement)) hide(); });
    let restoringFocus = false;
    cell.addEventListener("focusin", () => { if (!restoringFocus) show(); });
    cell.addEventListener("focusout", (event) => { if (!cell.contains(event.relatedTarget)) hide(); });
    button.addEventListener("click", show);
    button.openQuotaTooltip = show;
    button.restoreQuotaTooltipFocus = () => {
      restoringFocus = true;
      try { button.focus?.({preventScroll:true}); }
      finally { restoringFocus = false; }
    };
    cell.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !isOpen()) return;
      // One Escape dismisses the detail. Leave the next one to the browser.
      event.preventDefault();
      hide();
    });
    cell.appendChild(button);
    cell.appendChild(detail);
    return cell;
  }

  function quotaProviderCell(provider) {
    const cell = document.createElement("td");
    const wrap = document.createElement("div");
    wrap.className = "quota-provider-cell";
    wrap.appendChild(quotaProviderPill(provider));
    cell.appendChild(wrap);
    return cell;
  }

  function quotaPlanCell(account, provider = {}) {
    const cell = document.createElement("td");
    if (account.quota_status === "no_subscription") {
      cell.className = "quota-plan-status";
      cell.textContent = "无有效订阅";
      return cell;
    }
    if (account.plan_verification === "unverified") {
      cell.className = "quota-plan-status";
      cell.textContent = "套餐未核实";
      return cell;
    }
    if (!account.account_plan) {
      cell.textContent = "—";
      return cell;
    }
    const plan = document.createElement("span");
    plan.className = "status-pill identity";
    plan.textContent = quotaPlanLabel(account.account_plan, provider);
    cell.appendChild(plan);
    if (account.account_state === "known") {
      const source = document.createElement("span");
      source.className = "quota-history-note";
      source.textContent = (quotaPresence(account) === "remembered" && account.quota_source !== "account_action")
        || (account.quota_status && account.quota_status !== "current") ? "历史记录"
        : typeof account.reading_plan === "string" && account.reading_plan ? ""
        : typeof account.credential_plan === "string" && account.credential_plan ? ""
        : "来源未记录";
      if (source.textContent === "来源未记录") source.className += " unknown-origin";
      if (source.textContent) cell.appendChild(source);
    }
    return cell;
  }

  function appendQuotaPlanSources(details, account, provider) {
    if (account.account_state !== "known"
        || (quotaPresence(account) === "remembered" && account.quota_source !== "account_action")
        || !account.account_plan || account.quota_status === "no_subscription"
        || account.plan_verification === "unverified"
        || provider.key !== "codex") return;
    const note = (text) => {
      const item = document.createElement("span");
      item.className = "quota-history-note";
      item.textContent = text;
      details.appendChild(item);
    };
    const rawPlan = (value) => typeof value === "string" && value ? value : null;
    const reading = rawPlan(account.reading_plan), credential = rawPlan(account.credential_plan);
    const describe = (value) => `${quotaPlanLabel(value, provider)}（原始值：${value}）`;
    if (reading) note(`配额记录中的套餐：${describe(reading)}。`);
    else if (credential) note(`本地登录信息中的套餐：${describe(credential)}；更新时间未知。`);
    else note("保存的套餐来源未记录，不代表当前订阅。");
  }

  function quotaAccountCell(provider, account, assessment) {
    const cell = document.createElement("td");
    cell.className = "quota-identity";
    const wrap = document.createElement("div");
    wrap.className = "quota-account-cell";

    const name = document.createElement("span");
    name.className = "quota-account-label";
    name.textContent = account.account_state === "known" ? quotaAccountName(account)
      : account.account_state === "signed_out" ? "未登录" : "账号未知";
    wrap.appendChild(name);
    if (quotaAccountDisabled(provider, account)) {
      const status = document.createElement("span");
      status.className = "status-pill bad";
      status.textContent = "已停用";
      wrap.appendChild(status);
    }
    if (assessment) {
      const judgment = document.createElement("span");
      judgment.className = "quota-history-note quota-assessment";
      judgment.textContent = assessment;
      wrap.appendChild(judgment);
    }
    if (account.account_state !== "known" && account.account_state !== "signed_out") {
      const note = document.createElement("span");
      note.className = "quota-history-note";
      note.textContent = "请更新对应机器上的 agent-monitor";
      wrap.appendChild(note);
    }
    const actions = document.createElement("div");
    actions.className = "quota-account-links";
    const profile = provider.key === "codex" ? codexProfile(account) : null;
    if (typeof profile?.id === "string" && profile.id) {
      const refresh = document.createElement('button');
      refresh.type = 'button'; refresh.className = 'btn'; refresh.textContent = '刷新配额';
      refresh.dataset.readerState = `quota-refresh:${profile.id}`;
      const permission = codexQueryPermission(profile);
      const activity = accountRefreshes.get(profile.id);
      refresh.disabled = permission !== true || Boolean(activity?.pending);
      refresh.setAttribute('aria-label', `刷新配额：${quotaAccountName(account)}（${account.account_id}）`);
      refresh.addEventListener('click', () => refreshQuotaAccount(profile, quotaDisplayReading(provider, account).updated_at));
      const held = permission === false && Boolean(profile.account_quota_pause);
      if (!profile.disabled && quotaAccountDisabled(provider, account) === false) {
        if (!codexSharedPause || !qs("#quota-channel-pause")) actions.appendChild(refresh);
        if (held) {
          const recover = document.createElement("button");
          recover.type = "button";
          recover.className = "btn";
          recover.textContent = "恢复此账号的额度查询";
          recover.dataset.readerState = `quota-recovery:${profile.id}`;
          recover.addEventListener("click", () => window.AgentMonitor.openCodexAccount(profile.id, "quota-recovery"));
          actions.appendChild(recover);
        }
      }
      const status = document.createElement("span");
      status.className = "quota-scope";
      status.setAttribute('role', 'status');
      status.textContent = permission === null ? "查询权限未核实"
        : held ? "此账号配额查询已暂停。" : activity?.message || "";
      if (status.textContent) wrap.appendChild(status);
    }

    if (quotaPresence(account) === "remembered") {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "quota-account-remove";
      remove.textContent = "移除";
      remove.setAttribute("aria-label", `移除 ${quotaAccountName(account)} 的记录`);
      remove.addEventListener("click", () => removeRememberedAccount(remove, provider, account));
      actions.appendChild(remove);
    }
    if (actions.children.length) wrap.appendChild(actions);
    cell.appendChild(wrap);
    return cell;
  }

  async function refreshQuotaAccount(profile, previousReading) {
    if (codexQueryPermission(profile) !== true || accountRefreshes.get(profile.id)?.pending) return;
    const signal = quotaStateController.signal;
    const activity = {pending: true, message: '正在准备配额查询…', previousReading};
    accountRefreshes.set(profile.id, activity);
    const render = () => { if (!signal.aborted && renderedQuotaRateLimits) renderQuotaAccounts(renderedQuotaRateLimits); };
    render();
    try {
      const {submitted, operationId, snapshot} = await window.AgentMonitor.refreshCodexAccount(profile, signal);
      activity.operationId = submitted && operationId;
      activity.message = !submitted ? '' : operationId ? '已提交配额查询，等待读数更新。'
        : UNCONFIRMED_REFRESH;
      if (!signal.aborted) updateCodexQuotaReadings(snapshot.accounts, snapshot.upstream_pause || null);
    } catch (error) {
      if (error.name !== 'AbortError') activity.message = error.message;
    } finally {
      activity.pending = false;
      render();
    }
  }

  function quotaRemovalReading(account) {
    account = account.last_observation || account;
    const sevenDay = quotaUsage(account.seven_day_used_pct);
    if (sevenDay.known) {
      return `7 天已用 ${sevenDay.used}%`;
    }
    const fiveHour = quotaUsage(account.five_hour_used_pct);
    if (fiveHour.known) {
      return `5 小时已用 ${fiveHour.used}%`;
    }
    return "最后读数不可用";
  }

  function removeRenderedAccount(providerKey, accountId, observedAt, accountLabel = null) {
    // A confirmed removal invalidates reads already in flight, even for a filtered row.
    removalRevision++;
    const table = qs("#quota-accounts");
    if (!table) {
      return;
    }
    const matchingRows = [];
    Array.from(table.children).forEach((section) => {
      Array.from(section.children).forEach((row) => {
        if (
          row.dataset.provider === providerKey &&
          row.dataset.accountId === accountId &&
          (providerKey !== "codex" || row.dataset.accountLabel === JSON.stringify(accountLabel)) &&
          row.dataset.presence === "remembered" &&
          row.dataset.observedAt === observedAt
        ) {
          matchingRows.push(row);
        }
      });
    });
    const providerBlock = renderedQuotaRateLimits?.[providerKey];
    const accounts = providerBlock?.accounts;
    if (Array.isArray(accounts)) {
      const remaining = accounts.filter(
        (account) => !(
          quotaPresence(account) === "remembered" &&
          account.account_id === accountId &&
          (providerKey !== "codex" || (account.account_label ?? null) === accountLabel) &&
          (account.last_observation?.recorded_at || account.recorded_at || account.updated_at) === observedAt
        ),
      );
      if (remaining.length !== accounts.length) {
        const historyBody = Array.from(table.tBodies).find(
          (body) => body.className === "quota-history",
        );
        renderQuotaAccounts({
          ...renderedQuotaRateLimits,
          [providerKey]: { ...providerBlock, accounts: remaining },
        }, { rememberedExpanded: Boolean(historyBody && !historyBody.hidden) });
        return;
      }
    }
    if (!matchingRows.length) return;
    matchingRows.forEach((row) => row.remove());
    refreshRememberedAccountSummary(table);
  }

  function refreshRememberedAccountSummary(table) {
    const bodies = Array.from(table.tBodies);
    const historyBody = bodies.find((body) => body.className === "quota-history");
    const summaryBody = bodies.find((body) => body.className === "quota-past-summary");
    if (!historyBody || !summaryBody) {
      return;
    }
    const rows = Array.from(historyBody.children);
    const count = rows.length;
    if (!count) {
      historyBody.remove();
      summaryBody.remove();
      return;
    }
    const row = summaryBody.children[0];
    const cell = row && row.children[0];
    const toggle = cell && cell.children[0];
    if (toggle) {
      toggle.textContent = `${rows.some(row => row.dataset.disabled === "true") ? "已停用与历史账号" : "历史账号"}（${count}）`;
    }
  }

  async function removeRememberedAccount(button, provider, account) {
    const accountName = quotaAccountName(account);
    const recordTime = account.last_observation?.recorded_at || account.recorded_at || account.updated_at;
    const observedAt = formatDate(recordTime);
    const confirmed = window.confirm(
      `移除 ${accountName} 的记录？\n` +
        `保存的记录时间 ${observedAt}，${quotaRemovalReading(account)}。\n` +
        "此操作不可恢复。"
    );
    if (!confirmed) {
      return;
    }
    button.disabled = true;
    try {
      const response = await fetch(new URL("/api/account-memory/remove", window.location.origin), {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Agent-Monitor": "action" },
        body: JSON.stringify({
          provider: provider.key,
          account_id: account.account_id,
          account_label: account.account_label ?? null,
          observed_at: recordTime,
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        window.alert(payload.error || `移除失败（HTTP ${response.status}）`);
        button.disabled = false;
        return;
      }
      removeRenderedAccount(provider.key, account.account_id, recordTime, account.account_label ?? null);
    } catch (error) {
      window.alert(`移除失败：${error && error.message ? error.message : error}`);
      button.disabled = false;
    }
  }

  // Usage bands. High usage means little headroom, so these decide when the page
  // stops being neutral about the number under it. Colour never carries this
  // alone — a low-quota row also says so in words, for readers who cannot see
  // the difference.
  const QUOTA_BAND_LOW = 25;
  const QUOTA_BAND_CRITICAL = 10;

  // One definition, used by the row and by the collapsed group's summary. Two
  // copies would let a machine be styled critical in one place and unflagged in
  // the other, which is exactly the case the collapse creates.
  function quotaUsage(usedPct) {
    // Out of range is unknown, not clamped. These come from another machine's
    // block, which the schema only checks is an object — clamping 105 would
    // render "0%" under an "almost out" pill and raise an alarm out of a bad
    // value.
    const known =
      typeof usedPct === "number" && Number.isFinite(usedPct) && usedPct >= 0 && usedPct <= 100;
    if (!known) {
      return { known: false, used: null, band: "" };
    }
    // Banded on the number the reader sees, not the one behind it: values that
    // both print "90%" must not carry different words.
    const used = Math.round(usedPct);
    const band = used > 100 - QUOTA_BAND_CRITICAL ? "critical" : used > 100 - QUOTA_BAND_LOW ? "low" : "";
    return { known: true, used, band };
  }

  function quotaBandPill(band, text) {
    const pill = document.createElement("span");
    pill.className = `status-pill ${band === "critical" ? "bad" : "warn"}`;
    pill.textContent = text;
    return pill;
  }

  function quotaHeadroom(used) {
    if (Number.isInteger(used)) {
      const exact = (100 - used) + "%";
      return { label: exact, exact };
    }
    // Use the decimal precision of the reported percentage for the detailed
    // balance. Binary subtraction can erase small usage or invent extra digits.
    const [mantissa, exponent = "0"] = String(used).split("e");
    const [whole, fraction = ""] = mantissa.split(".");
    const places = fraction.length - Number(exponent);
    const scale = 10n ** BigInt(places);
    const digits = String(100n * scale - BigInt(whole + fraction)).padStart(places + 1, "0");
    const exact = digits.slice(0, -places) + "." + digits.slice(-places) + "%";
    let label = exact;
    if (used > 99) label = "不足 1%";
    else if (places > 2) label = used < 1 ? "超过 99%" : "约 " + Math.round(100 - used) + "%";
    return { label, exact };
  }

  function quotaWindowCell(provider, spec, account, tag = "td") {
    const cell = document.createElement(tag);
    cell.className = "numeric quota-window-cell";
    cell.dataset.window = spec.key === "5h" ? "five_hour" : "seven_day";
    if (account.quota_status === "no_subscription") {
      cell.textContent = "不适用";
      return cell;
    }

    // Matched by key, not object identity: identity holds only while every
    // provider's `windows` points at these same literals, and the day one is
    // built from copies this branch would stamp "reports no 5h window" over a
    // perfectly good reading — it fails toward a confident false statement.
    if (!provider.windows.some((window) => window.key === spec.key)) {
      // "n/a", not the em dash used for a missing reading. This provider has no
      // such window at all, which is a different fact from "we have no number",
      // and one glyph in two weights does not carry that difference — not for a
      // screen reader, and not for anyone who cannot hover a tooltip.
      cell.classList.add("not-applicable");
      cell.textContent = "不适用";
      const reason = document.createElement("span");
      reason.className = "quota-window-reason";
      reason.textContent = `${provider.label} 没有 ${spec.key} 窗口`;
      cell.appendChild(reason);
      return cell;
    }

    const { known, band } = quotaUsage(account[spec.used]);
    if (!known) {
      const missing = document.createElement("span");
      missing.className = "quota-window-reason";
      missing.textContent = "未知";
      missing.setAttribute("aria-label", "余量未知");
      cell.appendChild(missing);
      return cell;
    }
    if (band) {
      cell.classList.add(band);
    }

    const amount = document.createElement("button");
    amount.type = "button";
    amount.className = "quota-window-value";
    amount.dataset.quotaTooltipKey = JSON.stringify([provider.key, account.account_id, account.account_label, spec.key, "balance"]);
    const used = account[spec.used];
    const { label, exact } = quotaHeadroom(used);
    const recency = windowRecency(account, spec, Date.now());
    amount.textContent = (recency === "passed" ? "上次 " : "") + label;
    amount.dataset.recency = recency;
    const precise = document.createElement("div");
    precise.className = "quota-tooltip-details";
    precise.textContent = (recency === "passed" ? "上次" : "") + "余量 " + exact + " · 已用 " + used + "%";
    if (spec.key === "7d" && qs("#quota-accounts")?.dataset.shortUnknown === "true"
        && !quotaUsage(account.five_hour_used_pct).known && provider.windows.some(window => window.key === "5h")) {
      precise.textContent += " · 5 小时余量未知";
    }
    bindQuotaTooltip(cell, amount, precise);
    const meter = document.createElement("span");
    meter.className = "quota-meter";
    const remaining = Number(exact.slice(0, -1));
    meter.setAttribute("role", "meter");
    meter.setAttribute("aria-label", (recency === "passed" ? "上次" : "") + "余量");
    meter.setAttribute("aria-valuenow", String(remaining));
    meter.setAttribute("aria-valuemin", "0");
    meter.setAttribute("aria-valuemax", "100");
    meter.classList.add("quota-balance-line");
    const fill = document.createElement("span");
    fill.className = "quota-meter-fill";
    fill.style.setProperty("--quota-fill", String(remaining / 100));
    meter.appendChild(fill);
    cell.appendChild(meter);
    const reset = document.createElement("span");
    reset.className = "quota-history-note";
    if (recency === "passed") reset.textContent = quotaResetState(account[spec.reset], Date.now()) === "passed" ? "重置后待更新" : "历史读数";
    if (reset.textContent) cell.appendChild(reset);
    return cell;
  }

  function quotaResetCell(provider, spec, account, tag = "td") {
    const cell = document.createElement(tag);
    cell.dataset.window = spec.key === "5h" ? "five_hour" : "seven_day";
    cell.dataset.metric = "reset";
    cell.className = "quota-reset-cell";
    if (account.quota_status === "no_subscription" || !provider.windows.some(window => window.key === spec.key)) {
      cell.textContent = "不适用";
      return cell;
    }
    const renderedAtMs = Date.now();
    const resetEpoch = account[spec.reset];
    const resetState = quotaResetState(resetEpoch, renderedAtMs);
    const tooltip = resetState !== "unknown";
    const reset = document.createElement(tooltip ? "button" : "div");
    reset.className = "quota-window-reset" + (tooltip ? " quota-reset-time-trigger" : "");
    reset.textContent = quotaPresence(account) === "remembered" && resetState === "unknown"
      ? "重置时间未知"
      : quotaResetText(resetEpoch, resetState, renderedAtMs);
    if (tooltip) {
      reset.type = "button";
      reset.dataset.quotaTooltipKey = JSON.stringify([provider.key, account.account_id, account.account_label, spec.key]);
      const detail = document.createElement("div");
      detail.className = "quota-tooltip-details";
      detail.textContent = resetText(resetEpoch, renderedAtMs);
      return bindQuotaTooltip(cell, reset, detail);
    }
    cell.appendChild(reset);
    return cell;
  }

  function quotaResetText(epoch, resetState, nowMs) {
    if (resetState === "unknown") {
      return "重置时间未知";
    }
    if (resetState === "passed") {
      return "上次重置时间已过";
    }
    const deltaMs = epoch * 1000 - nowMs;
    // Each unit is chosen from the value it will actually print, so rounding
    // cannot carry a figure past its own unit — 59.6 minutes says "1h", not
    // "60m". Never "in 0m": the state closest to relief must not read empty.
    const minutes = Math.max(1, Math.round(deltaMs / 60000));
    if (minutes < 60) {
      return `${minutes} 分钟后重置`;
    }
    const hours = Math.round(minutes / 60);
    if (hours < 48) {
      return `${hours} 小时后重置`;
    }
    return `${Math.round(hours / 24)} 天后重置`;
  }

  function quotaResetState(epoch, nowMs) {
    if (typeof epoch !== "number" || !Number.isFinite(epoch)) {
      return "unknown";
    }
    return epoch * 1000 <= nowMs ? "passed" : "future";
  }

  function formatQuotaReset(epoch, nowMs = Date.now()) {
    return quotaResetText(epoch, quotaResetState(epoch, nowMs), nowMs);
  }

  function quotaMachinesCell(account) {
    const cell = document.createElement("td");
    cell.className = "quota-machines-cell";
    const names = [...new Set(account.machines || [])];
    const remembered = quotaPresence(account) === "remembered";
    if (!names.length) cell.textContent = "—";
    else if (remembered) cell.appendChild(document.createTextNode("历史关联："));
    names.forEach((name, index) => {
      if (index) cell.appendChild(document.createTextNode(" · "));
      const node = document.createElement("span");
      node.textContent = name;
      cell.appendChild(node);
    });
    return cell;
  }

  function sourceSyncDelayed(source) {
    return source && (source.stale || source.admitted === false || source.availability === "unreachable"
      || ["failure", "malformed_result"].includes(source.last_attempt_outcome));
  }

  function quotaObservationAge(iso, nowMs = Date.now()) {
    const observed = typeof iso === "string" && iso ? Date.parse(iso) : NaN;
    if (!Number.isFinite(observed)) return "时间未知";
    const elapsed = nowMs - observed;
    if (elapsed < 0) return "时间超前";
    if (elapsed < 60000) return "刚刚";
    if (elapsed < 3600000) return `${Math.floor(elapsed / 60000)} 分钟前`;
    if (elapsed < 86400000) return `${Math.floor(elapsed / 3600000)} 小时前`;
    return `${Math.floor(elapsed / 86400000)} 天前`;
  }

  function pendingReason(reason) {
    return {
      after_use: AFTER_USE_NOTE,
      legacy_task_exit: "旧版启动器登记的任务已退出，尚缺退出后的配额读数",
      window_reset: "已到配额窗口重置时间",
      missing_reading: "使用后尚无有效读数",
    }[reason];
  }

  function currentPeerCoverage(row) {
    const pair = row.peer_coverage;
    if (!pair || !Number.isFinite(pair.observed_at) || !Number.isFinite(pair.valid_until)) return false;
    const now = Date.now() / 1000;
    if (!(0 < pair.observed_at && pair.observed_at <= now && now < pair.valid_until)
        || !Number.isFinite(new Date(pair.valid_until * 1000).getTime())) return false;
    return [row.last_used_at, row.coverage_required_after].every(stamp => {
      if (stamp == null) return true;
      if (typeof stamp !== "string" || !/(?:Z|[+-]\d{2}:\d{2})$/.test(stamp)) return false;
      // Exported use times retain microseconds. Date.parse alone drops a newer use in the same millisecond.
      const extra = stamp.match(/T\d{2}:\d{2}:\d{2}\.\d{3}(\d+)/)?.[1];
      const use = Date.parse(stamp) / 1000 + Number("0." + (extra || 0)) / 1000;
      return use <= pair.observed_at;
    });
  }

  function coverageExpiry(row) {
    return formatDate(new Date(row.peer_coverage.valid_until * 1000).toISOString());
  }

  // The scheduler shares one attempt/check clock across profiles of the same
  // member on one machine. Native quota uses a separate, unpublished clock.
  function quotaUpdateCycles(account, observedAt) {
    const updates = account.quota_updates || [], now = Date.now();
    const checkTime = stamp => typeof stamp === "string" && /(?:Z|[+-]\d{2}:\d{2})$/.test(stamp) ? Date.parse(stamp) : NaN;
    const checks = new Map();
    for (const {machine, attempted_at, skip_checked_at} of updates) {
      const times = [attempted_at, skip_checked_at].filter(stamp => stamp != null)
        .map(checkTime);
      checks.set(machine, Math.max(checks.get(machine) ?? 0, ...times));
    }
    const windows = QUOTA_COLUMNS.filter(spec => quotaUsage(account[spec.used]).known);
    const states = windows.map(spec => windowRecency(account, spec, now));
    for (const w of extraWindows(account)) states.push(windowRecency({...account, reset:w.resets_at}, {reset:"reset"}, now));
    const reset = states.includes("passed");
    const current = observedAt && states.length && states.every(state => state === "future");
    const usageKnown = item => !item.usage_error && [item.last_used_at, item.coverage_required_after]
      .every(stamp => stamp == null || checkTime(stamp) <= now);
    const usesKnown = updates.every(usageKnown);
    const used = updates.some(item => usageAfterReading(item, observedAt));
    return updates.map(update => {
      const {machine, query_state:state, interval_seconds:interval} = update;
      const owner = [machine, update.native ? "原生 Codex" : update.profile].filter(Boolean).join(" / ");
      if (update.disabled !== false || update.eligibility_error) return {update, owner};
      const coversUse = current && usageKnown(update) && (update.last_used_at || update.coverage_required_after)
        && !usageAfterReading(update, observedAt);
      const pause = quotaMachineStates.get(machine)?.pause;
      if (!update.eligible) {
        const peer = update.update_reason === "peer_covered" && current && !used && usesKnown && currentPeerCoverage(update);
        const notice = peer && pause ? `其他机器读数已覆盖，${machine} 仍暂停` : "";
        return {update, owner, notice, coversUse};
      }
      const lastCheck = checks.get(machine);
      const span = Number.isSafeInteger(interval) && interval > 0 ? interval * 1000 : NaN;
      const due = !update.native && update.profile && machine && lastCheck > 0 && lastCheck <= now
        ? lastCheck + span : NaN;
      const dated = Number.isFinite(new Date(due).getTime());
      const passed = dated && due <= now;
      // New activity neither dates an undated skip nor reopens an old pause.
      const recentReading = current && Date.parse(observedAt) + span > now;
      const fresh = recentReading && !used && usesKnown;
      const peer = fresh && account.quota_source !== "account_action" && account.reading_from
        && account.reading_from !== machine && account.machines?.includes(account.reading_from)
        && (!update.observed_at || compareQuotaTimes(observedAt, update.observed_at) > 0);
      const recurring = update.fixed || (update.follow_running && update.running_tasks > 0)
        || (update.follow_used && update.coding_tasks > 0) || !update.follow_used;
      const periodic = update.native ? update.follow_used === false : update.profile && recurring;
      const overdueReading = periodic && observedAt
        && Number.isFinite(span) && Date.parse(observedAt) + span <= now;
      const pending = !fresh && (overdueReading || used || reset || update.usage_pending || !observedAt || passed || update.coding_tasks > 0);
      // A later use can make the balance provisional. An overdue periodic
      // reading is reported separately from a missing clock.
      const nativeTimeKnown = update.native && state === "succeeded" && current && usesKnown
        && [update.attempted_at, update.observed_at].every(stamp => {
          const time = checkTime(stamp);
          return time <= now && (overdueReading || time + span > now);
        });
      const schedule = dated ? (passed ? `${formatDate(due)} 起可再次查询` : `同机查询间隔未到期（${formatDate(due)}）`)
        : nativeTimeKnown ? "" : "本机下次查询时间未核实";
      let notice = "";
      if (pause) notice = "仍暂停";
      else if (state === "paused" && quotaMachineStates.get(machine)?.pause !== null) notice = "上次采集受暂停影响";
      // Once covered by a newer reading, the skip no longer decides whether an update is due.
      else if (state === "skipped" && !update.skip_checked_at) {
        if (!recentReading) notice = "上次查询已跳过";
      } else if (state === "skipped" && !(compareQuotaTimes(observedAt, update.skip_checked_at) > 0)) {
        notice = egressNotice(update);
      } else if (["failed", "blocked", "busy", "local_unavailable", "unknown"].includes(state)
          && !(compareQuotaTimes(observedAt, update.attempted_at) > 0)) notice = "上次查询未完成";
      // Ordinary scheduling belongs in the disclosure. Report actual delays separately.
      else if (state === "pending" && !fresh) notice = "本轮尚未查询";
      else if (pending && !dated && !nativeTimeKnown) notice = "更新时间待核实";
      if (notice && machine && (pause || state === "paused" || checks.size > 1)) notice = machine + " " + notice;
      if (notice && peer) notice = "其他机器读数已覆盖，" + notice;
      return {update, owner, schedule, notice, peer, overdueReading, coversUse, awaitingResult: passed && pending};
    });
  }

  function quotaCycleStatus({update, overdueReading, coversUse}, accountObservedAt) {
    if (update.disabled === null || update.eligibility_error) return "采集资格未核实，跳过";
    if (update.disabled) return "已停用，跳过";
    if (update.query_state === "paused") return update.eligible ? "在查询范围内，最近采集受暂停保护" : "本机采集受暂停保护";
    if (!update.eligible && update.update_reason === "peer_covered") {
      return currentPeerCoverage(update) ? "本轮共用其他机器的同账号读数，" + coverageExpiry(update) + " 到期复核" : "其他机器的读数覆盖待复核，等待本机调度";
    }
    if (!update.eligible && update.native && update.follow_used) {
      if (update.usage_error || update.update_reason === "native_unverified") return "本机使用记录未核实";
      if (update.update_reason === "native_idle") return "本机暂无待更新的使用，新使用后再查";
    }
    if (update.eligible) {
      if (update.query_state === "skipped") {
        const laterReading = compareQuotaTimes(accountObservedAt, update.skip_checked_at) > 0;
        const outcome = laterReading ? "账号此后已有新读数"
          : pendingEgressCheck(update) ? "待自动复查一次出口" : "等待本来源下轮复查";
        return `上次跳过，${outcome} · ${update.reason || "原因未记录"}`;
      }
      if (["failed", "blocked", "busy", "local_unavailable", "unknown"].includes(update.query_state)) return "在查询范围内，最近采集未取得新读数";
      if (update.query_state === "pending") return "本轮查询时间已用完，待后续采集接续";
      if (update.native && overdueReading) return "读数已超过采集周期";
      if (coversUse && (update.usage_pending || pendingReason(update.update_reason))) return COVERED_USE_STATUS;
      if (update.native && !pendingReason(update.update_reason)) return "原生 Codex 按正常周期更新";
      if (update.fixed) return "按固定设置周期更新";
      if (update.update_reason === "running") return "任务运行中，按周期更新";
      const why = pendingReason(update.update_reason);
      if (why) return why + "，待正常周期更新";
      if (update.usage_pending) return "使用后的读数待更新";
      return "已纳入正常周期更新";
    }
    if (coversUse && update.usage_pending) return COVERED_USE_STATUS;
    if (update.usage_pending) return update.follow_used ? "使用后的读数待更新，本次未纳入" : "使用后的读数待更新，未开启按使用更新";
    if (update.usage_error) return "使用记录未核实";
    if (update.last_used_at || update.coverage_required_after) {
      if ([update.last_used_at, update.coverage_required_after].some(stamp =>
        stamp != null && !(Date.parse(stamp) <= Date.now()))) return "使用记录未核实";
      const sourceTime = Date.parse(update.observed_at) <= Date.now() ? update.observed_at : null;
      if (sourceTime && !usageAfterReading(update, sourceTime)) return "读数已覆盖最近使用";
      if (accountObservedAt && !usageAfterReading(update, accountObservedAt)) return COVERED_USE_STATUS;
      return pendingActivity(update, accountObservedAt || sourceTime);
    }
    return update.follow_used ? "未记录需要更新的新使用" : "未纳入本轮更新";
  }

  function observationKey(provider, account) {
    return JSON.stringify([provider.key, account.account_id, account.account_label,
      account.account_state, account.account_state === "known" ? null : [...(account.machines || [])].sort()]);
  }

  function renderQuotaSourceDetails(rateLimits, key, sync) {
    const panel = qs("#quota-source-details");
    if (!panel) return;
    panel.hidden = !key;
    if (!key) return;
    const matches = QUOTA_PROVIDERS.flatMap(provider => (rateLimits?.[provider.key]?.accounts || [])
      .filter(account => account.account_state === "known" && observationKey(provider, account) === key)
      .map(account => ({provider, account})));
    const actions = document.createElement("div");
    actions.className = "quota-source-actions";
    panel.textContent = "";
    if (matches.length !== 1) {
      panel.textContent = "未找到唯一匹配的账号采集记录。请返回总览重新选择。";
    } else {
      const {provider, account} = matches[0];
      const title = document.createElement("h3");
      title.textContent = provider.label + " · " + quotaAccountName(account) + " · 机器采集详情";
      panel.appendChild(title);
      if (provider.key === "codex") {
        const scope = document.createElement("p");
        scope.textContent = "这里只列机器采集记录。账号操作可能有更新的读数，请回总览核对。";
        panel.appendChild(scope);
      }
      panel.appendChild(actions);
      appendQuotaSourceFacts(panel, provider, account, sync);
    }
    if (panel.dataset.request !== key) panel.scrollIntoView?.({block:"start"});
    panel.dataset.request = key;
    if (matches.length === 1) return {...matches[0], actions};
  }

  function appendQuotaSourceFacts(details, provider, account, sync) {
    const observedAt = !account.quota_status || account.quota_status === "current" ? accountQuotaObservedAt(provider, account) : null;
    const when = document.createElement("p");
    when.textContent = (observedAt ? formatDate(observedAt) : "未核实读数时间") + " · " + quotaReadingSource(account)
      + (account.reading_from ? " · " + account.reading_from : "");
    details.appendChild(when);
    for (const check of account.egress_rechecks || []) {
      const {current, history} = egressFacts(check);
      const checked = check.skip_checked_at ? ["上次跳过的出口检查 " + formatDate(check.skip_checked_at)] : [];
      for (const text of [[...checked, ...current].join(" · "), history]) {
        if (!text) continue;
        const line = document.createElement("span");
        line.className = "quota-history-note";
        line.textContent = check.machine + " · " + text;
        details.appendChild(line);
      }
    }
    const retry = account.quota_observation?.quota_retry;
    if (retry) {
      const note = document.createElement("span");
      note.className = "quota-history-note";
      const first = retry.first_failure || {};
      note.textContent = `本次读数通过一次有限复读取得；首次错误（已脱敏${first.rpc_message_truncated ? "并截断" : ""}）：${first.rpc_message || first.detail || "未保留详细原因"}`
        + (first.rpc_data !== undefined ? `；RPC error.data（脱敏投影${first.rpc_data_truncated ? "，已截断" : ""}）：${first.rpc_data}` : "");
      details.appendChild(note);
    }
    if (quotaDenial(account) !== null) {
      const decision = document.createElement("span");
      decision.className = "quota-history-note";
      decision.textContent = quotaDenial(account) === true ? "该次采集报告使用受限" + (quotaLimitReason(account) ? " · " + quotaLimitReason(account) : "") : "该次采集报告允许普通使用";
      details.appendChild(decision);
    }
    appendQuotaPlanSources(details, account, provider);
    if (account.account_profile) {
      const profile = document.createElement("span");
      profile.className = "quota-history-note";
      profile.textContent = `配置名：${account.account_profile}`;
      details.appendChild(profile);
    }
    if (provider.key === "codex") {
      const updates = account.quota_updates || [];
      const addDetail = text => {
        const item = document.createElement("span");
        item.className = "quota-history-note"; item.textContent = text;
        details.appendChild(item);
      };
      for (const cycle of quotaUpdateCycles(account, observedAt)) {
        const {update, owner, schedule, peer, overdueReading, awaitingResult} = cycle;
        const status = quotaCycleStatus(cycle, observedAt);
        addDetail(owner + " · " + status);
        const facts = [owner];
        if (overdueReading && !update.native) facts.push("账号有效读数已超过采集周期");
        if (update.last_used_at) facts.push("最近使用 " + formatDate(update.last_used_at));
        if (update.coverage_required_after) facts.push("在此时间确认旧任务已退出 " + formatDate(update.coverage_required_after));
        if (update.observed_at) {
          facts.push("该来源上次有效读数 " + formatDate(update.observed_at));
          if (update.query_state === "succeeded") facts.push("上次查询成功");
        }
        else facts.push("该来源没有已核实的读数时间");
        if (update.attempted_at) facts.push("最近查询尝试 " + formatDate(update.attempted_at));
        if (update.skip_checked_at) facts.push("上次跳过的出口检查 " + formatDate(update.skip_checked_at));
        const {current, history} = egressFacts(update);
        facts.push(...current);
        if (peer && status !== COVERED_USE_STATUS) facts.push(`${account.reading_from} 的同账号读数已覆盖，本来源的查询状态单独核对`);
        if (schedule) facts.push(schedule);
        const source = sync?.machines?.find(item => item.name === update.machine);
        if (sourceSyncDelayed(source)) {
          facts.push("来源机器同步待核实，请在本页查看该机器的上报状态");
        } else if (awaitingResult && !cycle.notice) {
          const report = Date.parse(source?.generated_at);
          facts.push(Number.isFinite(report) && report <= Date.now()
            ? "机器最近一次上报于 " + formatDate(source.generated_at)
            : "机器最近上报时间未核实");
          facts.push("当前记录尚未显示到点后的查询结果。等下一轮采集；若机器持续上报而此账号仍无新尝试，请核对原机的账号选择和采集记录。");
        }
        if (update.interval_seconds > 0) facts.push("正常采集间隔 " + (update.interval_seconds % 60
          ? update.interval_seconds + " 秒" : update.interval_seconds / 60 + " 分钟"));
        if (update.eligibility_error) facts.push(update.eligibility_error);
        if (update.usage_error) facts.push(update.usage_error);
        const diagnostic = update.reason && update.query_state !== "skipped";
        if (update.reason && !diagnostic && !update.eligible) facts.push("已记录的采集情况：" + update.reason);
        if (update.disabled === null || update.eligibility_error) facts.push("请在原机器核对账号状态后等候正常采集");
        else if (update.disabled) facts.push("重新启用后才会恢复此账号查询");
        else if (update.query_state === "paused") {
          const reason = pendingReason(update.update_reason);
          if (reason && !cycle.coversUse) facts.push("当时的查询原因：" + reason);
          if (quotaMachineStates.get(update.machine)?.pause !== null) facts.push("在采集与诊断查看原机器当前暂停，再按恢复卡处理");
        } else if (update.eligible) facts.push("轮到本账号时还需核对账号和出口");
        else if (!cycle.coversUse && update.usage_pending && !update.follow_used) facts.push("可在采集与诊断的自动刷新设置中，为该机器开启按使用更新");
        addDetail(facts.join("；") + "。");
        if (history) addDetail(owner + " · " + history);
        if (diagnostic) {
          const box = document.createElement("details");
          box.className = "note-disclosure";
          const title = document.createElement("summary");
          title.textContent = owner + " · 查看采集诊断原文";
          const body = document.createElement("p");
          body.textContent = update.reason;
          box.append(title, body);
          details.appendChild(box);
        }
      }
      const coveredMachines = new Set(updates.map(update => update.machine));
      const missing = (account.machines || []).filter(machine => !coveredMachines.has(machine));
      if (missing.length) addDetail(missing.join("、") + " 未提供本轮按使用更新的范围。");
    }
  }

  function quotaUpdatedCell(provider, account, refreshNotice) {
    const cell = document.createElement("td");
    cell.className = "quota-updated-cell";
    const details = document.createElement("details");
    details.className = "quota-observation-details";
    details.dataset.observationKey = observationKey(provider, account);
    const summary = document.createElement("summary");
    const historicalOnly = account.quota_status && account.quota_status !== "current";
    const observation = accountQuotaObservedAt(provider, account);
    const age = quotaObservationAge(account.updated_at);
    summary.textContent = historicalOnly ? "历史配额与状态" : observation ? "上次读数 " + age : age;
    const extra = Array.isArray(account.additional_windows) ? account.additional_windows : [];
    for (const w of extra) {
      const duration = quotaDuration(w.minutes);
      const expired = w.resets_at * 1000 <= Date.now();
      summary.textContent += ` · ${duration} 已用 ${w.used_pct}%${expired ? "（已过重置时间）" : ""}`;
    }
    summary.setAttribute("aria-label", `配额更新：${summary.textContent}，查看时间和来源`);
    // Opening this last column can widen the table. Only follow the reader's
    // own activation, never a polling redraw that restores an open disclosure.
    summary.addEventListener("click", () => {
      requestAnimationFrame(() => {
        const viewport = details.closest(".quota-table-wrap");
        if (details.open && viewport) viewport.scrollLeft = viewport.scrollWidth - viewport.clientWidth;
      });
    });
    details.appendChild(summary);
    const exact = document.createElement("span");
    exact.className = "quota-history-note";
    const observationTime = account.updated_at || account.last_observation?.observed_at;
    const knownTime = typeof observationTime === "string" && observationTime && Number.isFinite(Date.parse(observationTime));
    exact.textContent = knownTime ? `${historicalOnly ? "历史观测" : "观测时间"}：${formatDate(observationTime)}` : "未取得观测时间";
    if (account.unverified_session) {
      const logged = account.quota_observation?.observed_at;
      exact.textContent = account.quota_observation?.source === "codex_session"
        ? "会话日志的账号归属未核实" + (logged ? "；日志时间：" + formatDate(logged) : "")
        : "旧记录未注明可核实的账号来源";
    } else {
      exact.textContent += `；读数来源：${quotaReadingSource(account)}`;
    }
    if (account.reading_from && account.quota_source !== "account_action") exact.textContent += `；来源机器：${account.reading_from}`;
    details.appendChild(exact);
    const updates = account.quota_updates || [];
    const more = text => {
      const item = document.createElement("span");
      item.className = "quota-history-note";
      item.textContent = text;
      details.appendChild(item);
    };
    for (const w of extra) more(`${w.minutes} 分钟窗口重置时间 ${formatDate(new Date(w.resets_at * 1000).toISOString())}`);
    const delayed = new Set();
    if (provider.key === "codex" && !historicalOnly && quotaPresence(account) === "in_use") {
      const used = updates.filter(item => !item.usage_error && item.disabled !== true
        && Date.parse(item.last_used_at) <= Date.now()).map(item => item.last_used_at)
        .sort(compareQuotaTimes).pop();
      if (used) more("最近记录的使用时间 " + formatDate(used) + "（" + quotaObservationAge(used) + "）");
      const sources = new Set([...(account.machines || []), account.reading_from, ...updates.map(item => item.machine)]);
      for (const name of sources) {
        const source = quotaSourceSync.get(name);
        if (!source) continue;
        if (sourceSyncDelayed(source)) delayed.add(name);
        if (Date.parse(source.generated_at) <= Date.now())
          more(name + " 采集时间 " + formatDate(source.generated_at) + "，此后的使用可能还未同步。");
      }
    }
    if (observation && !historicalOnly && quotaPresence(account) === "in_use") {
      if (reportRestriction(account) && quotaLimitReason(account)) {
        more(quotaLimitReason(account));
      }
    }
    if (account.last_observation) {
      const history = account.last_observation;
      const retained = document.createElement("span");
      retained.className = "quota-history-note";
      const percent = (value) => quotaUsage(value).known ? `${value}%` : "未知";
      retained.textContent = `${account.unverified_session ? "归属未核实的历史记录" : "历史配额"}：5 小时已用 ${percent(history.five_hour_used_pct)}；7 天已用 ${percent(history.seven_day_used_pct)}。`
        + (history.observed_at ? `原始观测：${formatDate(history.observed_at)}。` : "原始观测时间未核实。")
        + (history.reading_from ? `来源机器：${history.reading_from}。` : "来源机器未记录。")
        + (history.account_plan ? `保存的套餐信息：${quotaPlanLabel(history.account_plan, provider)}（不代表当前订阅）。` : "");
      details.appendChild(retained);
      if (account.subscription_confirmation && !account.subscription_confirmation.restored_at) {
        const confirmation = document.createElement("span");
        confirmation.className = "quota-history-note";
        confirmation.textContent = `用户确认无订阅：${formatDate(account.subscription_confirmation.confirmed_at)}。续订后需明确检查新的有效配额；各机器的本地暂停需分别核对，旧缓存不会恢复当前额度。`;
        details.appendChild(confirmation);
      }
    }
    for (const failure of account.historical_query_failures || []) {
      const diagnostic = document.createElement("span");
      diagnostic.className = "quota-history-note";
      diagnostic.textContent = `历史查询诊断（无订阅时的预期拒绝）：${failure.machine}：${failure.reason}`;
      details.appendChild(diagnostic);
    }
    if (quotaPresence(account) === "remembered") {
      const membership = document.createElement("span");
      membership.className = "quota-history-note";
      membership.textContent = "当前未在已纳入的机器上使用"
        + (provider.key === "codex" ? "；独立保存的登录状态见账号操作" : "");
      details.appendChild(membership);
    }
    cell.appendChild(details);
    let sourceNotice = "";
    const note = (text) => {
      const node = document.createElement("span");
      node.className = "quota-history-note";
      node.textContent = text;
      cell.appendChild(node);
    };
    if (provider.key === "codex" && quotaPresence(account) === "in_use" && quotaAccountDisabled(provider, account) === false) {
      const observedAt = account.account_state === "known" && !historicalOnly ? observation : null;
      const currentWindow = observedAt && (extra.some(w => w.resets_at * 1000 > Date.now()) || QUOTA_COLUMNS.some(spec => quotaUsage(account[spec.used]).known
        && windowRecency(account, spec, Date.now()) === "future"));
      const notices = new Set();
      if (delayed.size) notices.add([...delayed].join("、") + " 同步待核实，余量可能已变");
      if (!historicalOnly && account.account_state === "known") {
        const seen = new Set();
        for (const {update, schedule, notice} of quotaUpdateCycles(account, observedAt)) {
          if (notice) notices.add(notice);
          if (schedule == null) continue;
          const facts = [];
          const add = (name, stamp, label) => {
            if (!stamp) return;
            const key = JSON.stringify([update.machine, name, stamp]);
            if (seen.has(key)) return;
            seen.add(key);
            facts.push(label ? label + formatDate(stamp) : stamp);
          };
          add("attempt", update.attempted_at, "最近查询尝试 ");
          add("skip", update.skip_checked_at, "出口检查 ");
          add("schedule", schedule);
          if (facts.length) more([update.machine, ...facts].join(" · "));
        }
      }
      if (notices.size || (!currentWindow && quotaAccountFailures(provider, account).length)) {
        sourceNotice = (notices.size ? [...notices].join(" · ") : "更新未取得读数") + " · 查看诊断";
      }
    }
    const sourceUnavailable = (renderedQuotaRateLimits?.[provider.key]?.signed_out_machines || [])
      .includes(account.reading_from);
    if (account.quota_source === "account_action") {
      appendQuotaPlanSources(details, account, provider);
    } else if (!account.reading_from) {
      const source = document.createElement("span");
      source.className = "quota-history-note";
      source.textContent = quotaPresence(account) === "remembered"
        ? "历史保存未保留来源机器" : "未取得读数来源机器";
      details.appendChild(source);
    }
    if (quotaPresence(account) !== "remembered") {
      if (sourceUnavailable && account.quota_source !== "account_action") {
        note("来源机器未登录");
        const recovery = document.createElement("span");
        recovery.className = "quota-history-note";
        recovery.textContent = `当前显示来自 ${account.reading_from} 的最后一次配额读数。该机器未登录 ${provider.label}；如需继续从此机器更新，请在该机器登录此账号，再点击“更新统计与配额”。`;
        details.appendChild(recovery);
      }
      if (provider.key === "codex") {
        const failures = renderedQuotaRateLimits?.codex?.refresh_errors || [];
        const seen = new Set();
        for (const failure of failures) {
          const profile = accountPauseProfile(failure);
          if (!profile || !quotaFailureMatchesAccount(failure, account) || seen.has(failure.pause.id)) continue;
          seen.add(failure.pause.id);
          const link = document.createElement("a");
          link.className = "quota-history-note";
          link.textContent = `${failure.machine} · ${profile} 有账号暂停记录：查看当前状态与恢复`;
          link.href = collectionUrl("#" + new URLSearchParams({"quota-recovery":failure.machine, pause:failure.pause.id}));
          cell.appendChild(link);
        }
      }
      if (refreshNotice) {
        if (provider.key === "codex" && !account.quota_status_reason) {
          const machineNotes = codexMachineNotes(provider, account, false);
          const unchecked = machineNotes.filter(item => item.machine && !item.pauseId);
          let targets;
          if (unchecked.length > 1) {
            targets = document.createElement("span");
            targets.className = "quota-history-note";
            targets.textContent = "暂停状态未核实，查看诊断：";
            details.appendChild(targets);
          }
          for (const item of machineNotes) {
            if (item.machine) {
              const link = document.createElement("a");
              const grouped = targets && !item.pauseId;
              if (grouped) {
                if (targets.children.length) {
                  const separator = document.createElement("span");
                  separator.textContent = "、";
                  targets.appendChild(separator);
                }
                link.textContent = item.machine;
                link.setAttribute("aria-label", item.machine + " · 查看状态与诊断");
              } else {
                link.className = "quota-history-note";
                link.textContent = item.text + (item.pauseId ? " · 查看恢复" : " · 查看状态与诊断");
              }
              const target = new URLSearchParams({"quota-recovery":item.machine});
              if (item.pauseId) target.set("machine-pause", item.pauseId);
              link.href = collectionUrl("#" + target);
              (item.pauseId ? cell : targets || details).appendChild(link);
            } else more(item.text);
          }
        } else {
          note(refreshNotice);
        }
      }
      if (account.account_state === "known") {
        const link = document.createElement("a");
        link.className = "quota-history-note quota-source-link";
        link.textContent = sourceNotice || "查看机器采集详情";
        const target = "#" + new URLSearchParams({"quota-source":details.dataset.observationKey});
        const updateLink = () => { link.href = collectionUrl(target, true); };
        updateLink();
        for (const event of ["focus", "pointerdown", "click", "contextmenu"]) link.addEventListener(event, updateLink);
        (sourceNotice ? cell : details).appendChild(link);
      }
    }

    return cell;
  }

  // Plan tiers arrive as the provider's own identifiers. Known ones use display
  // names; anything unrecognised is shown as it came,
  // because inventing a label for a tier we do not know is worse than a raw one.
  const QUOTA_PLAN_LABELS = {
    default_claude_max_20x: "Max 20×",
    default_claude_max_5x: "Max 5×",
    default_claude_pro: "Pro",
    prolite: "Pro Lite",
    self_serve_business_prolite: "Business Pro Lite",
    pro: "Pro",
    plus: "Plus",
    team: "Team",
    enterprise: "Enterprise",
  };

  // Codex auth.rs e7f32cf1928a35a9232a633a51c2a03b5a7e2c72;
  // these are distinct plan identifiers, not price or entitlement guarantees.
  const CODEX_PLAN_LABELS = {pro: "Pro (More)", prolite: "Pro", promax: "Pro (Max)"};

  function quotaPlanLabel(plan, provider = {}) {
    const labels = provider.key === "codex" && Object.hasOwn(CODEX_PLAN_LABELS, plan)
      ? CODEX_PLAN_LABELS : QUOTA_PLAN_LABELS;
    return Object.hasOwn(labels, plan) ? labels[plan] : plan;
  }

  function quotaAccountName(account) {
    if (typeof account.account_label === "string" && account.account_label) {
      return account.account_label;
    }
    if (typeof account.account_id === "string" && account.account_id) {
      return `账号 ${account.account_id.slice(0, 8)}`;
    }
    const machines = (account.machines || []).join(" · ");
    // Two ways to have no account, with different remedies. Telling someone to
    // update a machine that is already current sends them after the wrong thing.
    if (account.account_state === "signed_out") {
      return machines ? `${machines} 未登录` : "未登录";
    }
    return machines ? `账号未知 —— 请更新 ${machines} 上的 agent-monitor` : "账号未知";
  }

  // Old enough that the reading may predate whatever the machine is signed into
  // now. Attribution assumes the latest reading belongs to the current account,
  // so age is the reader's only cue that the assumption is stretched.
  const QUOTA_STALE_MS = 6 * 60 * 60 * 1000;

  function quotaIsStale(updatedAt) {
    const observed = Date.parse(updatedAt);
    return Number.isFinite(observed) && Date.now() - observed > QUOTA_STALE_MS;
  }

  function quotaProviderPill(provider) {
    const pill = document.createElement("span");
    pill.className = `pill ${provider.pill}`;
    pill.textContent = provider.label;
    return pill;
  }

  function renderQuotaMachineRecords(rateLimits) {
    renderQuotaSettings(rateLimits);
    renderQuotaMachineNotice(rateLimits);
    const details = qs("#quota-machine-records");
    if (!details) return;
    const entries = QUOTA_PROVIDERS.flatMap((provider) =>
      (rateLimits?.[provider.key]?.accounts || []).filter((account) => account.account_state !== "known")
        .map((account) => ({ provider, account })));
    details.hidden = !entries.length;
    const signature = JSON.stringify(entries);
    if (details.dataset.readings === signature) return;
    details.dataset.readings = signature;
    const hadFocus = details.contains?.(document.activeElement);
    // Preserve the disclosure node and its open state across polling.
    details.textContent = "";
    if (!entries.length) return;
    const summary = document.createElement("summary");
    summary.textContent = `未归属账号的机器读数（${entries.length}）：${entries.map(({ provider, account }) => `${(account.machines || []).join("、") || account.reading_from || "机器未知"} · ${provider.label}（${account.account_state === "signed_out" ? "未登录" : "需更新 agent-monitor"}）`).join("；")}`;
    QUOTA_PROVIDERS.forEach((provider) => {
      const worst = quotaWorstUsage(provider, entries.filter((entry) => entry.provider === provider).map((entry) => entry.account));
      if (!worst) return;
      const band = worst.band === "critical" ? "即将用尽" : "余量偏低";
      summary.appendChild(quotaBandPill(worst.band,
        ` · ${provider.label} ${worst.machine} 观测：${worst.spec.key} 已用 ${worst.used}%（${band}；${worst.updatedAt ? formatDate(worst.updatedAt) : "观测时间未知"}）`));
    });
    details.appendChild(summary);
    const context = document.createElement("p");
    context.textContent = "以下为采集时读数，不计入账号比较和筛选。";
    details.appendChild(context);
    entries.forEach(({ provider, account }) => {
      const record = document.createElement("div");
      record.className = "quota-machine-record";
      const heading = document.createElement("strong");
      const machines = (account.machines || []).join("、") || account.reading_from || "机器未知";
      heading.textContent = `${machines} · ${provider.label} · ${account.account_state === "signed_out" ? "未登录" : "账号未识别"}`;
      record.appendChild(heading);
      const historical = account.last_observation || account;
      const observedAt = account.last_observation ? historical.observed_at : account.updated_at;
      const values = [observedAt ? `观测于 ${formatDate(observedAt)}` : "观测时间未知"];
      if (account.account_plan) values.push(`采集时套餐：${quotaPlanLabel(account.account_plan, provider)}`);
      provider.windows.forEach((spec) => {
        const reading = quotaUsage(historical[spec.used]);
        const reset = historical[spec.reset];
        const resetDate = typeof reset === "number" && Number.isFinite(reset) && reset > 0
          ? new Date(reset * 1000) : null;
        const resetText = !resetDate ? "重置时间未知" : Number.isFinite(resetDate.getTime())
          ? `记录的重置时间 ${formatDate(resetDate.toISOString())}` : `重置时间无效（原值 ${reset}）`;
        values.push(`${spec.key}：${reading.known ? `已用 ${reading.used}%` : "用量未知"}；${resetText}`);
      });
      values.forEach((value) => {
        const fact = document.createElement("p");
        fact.textContent = value;
        record.appendChild(fact);
      });
      if (account.account_state === "unstamped") {
        const remedy = document.createElement("p");
        remedy.textContent = `请更新 ${machines} 上的 agent-monitor，以采集账号标记。`;
        record.appendChild(remedy);
      }
      details.appendChild(record);
    });
    if (hadFocus) summary.focus({ preventScroll: true });
  }

  function renderQuotaMachineNotice(rateLimits) {
    const notice = qs("#quota-machine-notice");
    if (!notice) return;
    const entries = QUOTA_PROVIDERS.flatMap(provider => (rateLimits?.[provider.key]?.accounts || [])
      .filter(account => account.account_state !== "known").map(account => ({provider, account})));
    const warnings = QUOTA_PROVIDERS.map(provider => ({provider, worst: quotaWorstUsage(provider, entries.filter(entry => entry.provider === provider).map(entry => entry.account))})).filter(entry => entry.worst);
    const machines = new Set((rateLimits?.codex?.accounts || []).filter(account => quotaPresence(account) === "in_use")
      .flatMap(account => account.machines || []));
    const paused = [...machines].filter(machine => quotaMachineStates.get(machine)?.pause);
    notice.hidden = !warnings.length && !paused.length;
    const observed = warnings.map(({worst}) => worst.updatedAt ? formatDate(worst.updatedAt) : "时间未知");
    const signature = JSON.stringify([entries, paused, observed]) + currentPageUrl();
    if (notice.dataset.readings === signature) return;
    notice.dataset.readings = signature;
    notice.textContent = "";
    warnings.forEach(({provider, worst}, index) => {
      if (worst) notice.appendChild(quotaBandPill(worst.band,
        `${provider.label} · ${worst.machine} · ${worst.spec.key} 已用 ${worst.used}%（${worst.band === "critical" ? "即将用尽" : "余量偏低"}；机器观测 ${observed[index]}，不代表当前可用账号）`));
    });
    if (warnings.length) {
      const link = document.createElement("a");
      link.textContent = "查看采集与诊断";
      link.href = collectionUrl();
      notice.appendChild(link);
    }
    for (const machine of paused) {
      const link = document.createElement("a");
      link.textContent = `${machine} 的 Codex 自动查询已暂停，查看机器状态与恢复`;
      link.href = collectionUrl(`#quota-recovery=${encodeURIComponent(machine)}`);
      notice.appendChild(link);
    }
  }

  function quotaWorstUsage(provider, accounts) {
    let worst = null;
    accounts.forEach((account) => {
      provider.windows.forEach((spec) => {
        const { known, used, band } = quotaUsage(account[spec.used]);
        if (!known || !band) {
          return;
        }
        if (!worst || used > worst.used) {
          // `spec` travels with the value: the caller places the pill in that
          // window's own column, and a figure under the wrong header is a
          // wrong figure.
          worst = { spec, used, band, updatedAt: account.updated_at, machine: (account.machines || []).join("、") || "未知" };
        }
      });
    });
    return worst;
  }

  function quotaUnavailableBody(provider, reason, statusLabel = "不可用") {
    const body = document.createElement("tbody");
    const row = document.createElement("tr");
    row.className = "quota-row unattributed";

    const head = document.createElement("td");
    const wrap = document.createElement("div");
    wrap.className = "quota-account-cell";
    wrap.appendChild(quotaProviderPill(provider));
    const label = document.createElement("span");
    label.className = "quota-account-label";
    label.textContent = statusLabel;
    wrap.appendChild(label);
    head.appendChild(wrap);
    row.appendChild(head);

    const detail = document.createElement("td");
    detail.colSpan = quotaColumnCount() - 1;
    detail.className = "quota-updated-cell";
    detail.textContent = reason || "无已纳入的数据源";
    row.appendChild(detail);

    body.appendChild(row);
    return body;
  }

  function resetQuotaReadings(options = {}) {
    quotaStateController.abort();
    quotaStateController = new AbortController();
    quotaMachineStates = new Map();
    quotaSourceSync = new Map();
    quotaMachineReads = new Map();
    quotaMachinePending = new Set();
    quotaStatePending = null;
    quotaStateReadAt = 0;
    quotaStateTargets = "";
    codexProfileStateKnown = false;
    codexSharedPause = null;
    codexQuotaReadings = [];
    codexOperatorCheckedAt = null;
    accountRefreshes = new Map();
    renderedQuotaRateLimits = null;
    initialQuotaHistoryExpanded = Boolean(options.rememberedExpanded);
  }
  function quotaSnapshot() { return renderedQuotaRateLimits; }
  return { quotaDuration, quotaRemovalRevision: () => removalRevision, quotaRecheckSummary, updateQuotaMachineState, refreshQuotaMachineStates, renderQuotaDiagnostics, createQuotaSettingsPanel, renderQuotaSettings, createRecoveryPanel, recoveryDiagnostics, codexPauseTarget, showCodexPauseRecovery, quotaSnapshot, QUOTA_PROVIDERS, QUOTA_WINDOW_5H, resetText, latestCodexQuotaReading, updateCodexQuotaReadings, quotaDisplayReading, accountCardQuota, quotaLimitReason, sortQuotaAccounts, quotaMatches, bindQuotaExplorer, quotaPresence, codexSessionAccountLabel, renderQuotaAccounts, quotaFailureKind, quotaFailureDetails, quotaRefreshNotice, renderQuotaSignedOut, appendRememberedAccounts, quotaBody, quotaAccountRow, quotaProviderCell, quotaPlanCell, quotaAccountCell, quotaRemovalReading, removeRenderedAccount, refreshRememberedAccountSummary, removeRememberedAccount, quotaUsage, quotaBandPill, quotaWindowCell, quotaResetCell, quotaResetText, quotaResetState, formatQuotaReset, quotaMachinesCell, quotaObservationAge, quotaUpdatedCell, appendQuotaSourceFacts, quotaHeadroom, quotaPlanLabel, quotaAccountName, quotaIsStale, quotaProviderPill, renderQuotaMachineRecords, renderQuotaMachineNotice, quotaWorstUsage, quotaUnavailableBody, quotaFilter, restoreQuotaFilter, resetQuotaReadings };
});
