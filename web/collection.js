// Collection page, shared collection status and refresh observation.
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory;
  else (root.AgentMonitorModules ||= {}).collection = factory;
})(typeof window === "undefined" ? globalThis : window, function createCollection(dependencies) {
  const { excludedRollupText, platform, qs, qsa, params, getRange, api, bindShell, pageScope, watchPageData, GUIDE_ROUTES, integer, moneyPrecise, agentLabel, formatDate, escapeHtml, renderQuotaMachineRecords, renderQuotaSignedOut, onServerInstance } = dependencies;
  const { window, document } = platform;
  function sourceScanIncomplete(machine) {
    return machine.statistics?.scan_complete === false;
  }
  function renderSyncStatus(status, {overviewSnapshot = false} = {}) {
    renderQuotaRefreshStatus(status?.quota_refresh);
    if (!status) return;
    if (status.instance_id) onServerInstance(status.instance_id);
    const failures = syncFailures(status);
    const issues = machineIssues(status, failures).filter(issue => issue.key !== "sync");
    const attention = new Set(issues.filter(issue => !issue.automatic)
      .flatMap(issue => issue.machines || []));
    const automatic = issues.filter(issue => issue.automatic);
    const refreshStatus = qs("#refresh-status");
    if (refreshStatus?.dataset.pending === "true") {
      refreshStatus.textContent = status.polling_error ? "更新状态暂不可用，请查看采集与诊断"
        : status.syncing ? "已受理 · 后台更新中"
        : issues.some(issue => issue.key === "empty") ? "更新已结束，未取得机器记录"
        : attention.size ? "更新已结束，部分机器需关注"
        : automatic.length ? "更新已结束，统计可能不完整，等待自动复查" : "更新已结束";
      if (!status.syncing && !status.polling_error) {
        if (status.completed_at) refreshStatus.textContent = formatDate(status.completed_at) + " · " + refreshStatus.textContent;
        delete refreshStatus.dataset.pending;
      }
    }
    // A sync poll can already be on the next generation. Only the payload
    // behind the visible totals may change their coverage and observation time.
    if (overviewSnapshot || !qs("#overview-source-time")) renderSpendCoverage(status.machines || []);
    const coverageElement = qs("#sync-coverage");
    const summaryElement = qs("#sync-summary");
    const machineList = qs("#sync-machines");
    if (!summaryElement || !machineList) return;
    const coverage = status.coverage || { admitted: 0, declared: 0 };
    if (coverageElement) coverageElement.textContent = `机器快照可读：${coverage.admitted}/${coverage.declared} 台`;
    const partial = (status.machines || []).filter(machine => machine.admitted && sourceScanIncomplete(machine));
    const warningSummary = [
      attention.size ? `${attention.size} 台需要关注：${[...attention].join("、")}` : "",
      partial.length ? `${partial.length} 台源扫描不完整。已采集数据保留，统计可能不完整。` : "",
      ...automatic.filter(issue => issue.key !== "rescan").map(issue => issue.impact + "，" + issue.next),
      issues.find(issue => issue.key === "empty")?.impact,
      issues.find(issue => issue.key === "unknown")?.impact,
    ].filter(Boolean).join(" · ");
    summaryElement.textContent = status.polling_error
      ? `${status.polling_error} · 页面保留上次渲染的数据`
      : status.syncing
      ? (status.phase === "quota" ? "统计轮已结束 · 后台查询配额" : "后台更新统计与配额 · 新数据陆续显示") + (warningSummary ? ` · ${warningSummary}` : "")
      : warningSummary || "使用已采集数据 · 自动更新";
    const expandedMachines = new Set(qsa("#sync-machines details[open]").map(detail => detail.dataset.machine));
    const markup = (status.machines || []).map(machine =>
      renderMachineStatus(machine, expandedMachines.has(machine.name), failures.get(machine.name))).join("");
    if (machineList.innerHTML !== markup) {
      const focusedMachine = document.activeElement?.closest?.("details[data-machine]")?.dataset.machine;
      machineList.innerHTML = markup;
      if (focusedMachine) Array.from(machineList.querySelectorAll("details[data-machine]")).find(node => node.dataset.machine === focusedMachine)?.querySelector("summary")?.focus();
    }
  }

  function renderQuotaRefreshStatus(status) {
    const table = qs("#quota-accounts");
    if (!table || !status) return;
    let note = qs("#quota-refresh-status");
    if (!note) {
      note = document.createElement("p");
      note.id = "quota-refresh-status";
      note.className = "quota-scope";
      note.setAttribute("role", "status");
      table.parentElement.before(note);
    }
    const pending = status.pending_machines || [];
    const failed = Object.keys(status.errors || {});
    note.textContent = status.running
      ? `正在查询配额${pending.length ? "：" + pending.join("、") : ""} · 查询结果会直接显示`
      : status.cache_error || (failed.length
        ? `配额查询未全部完成：${failed.join("、")} · 保留上次读数，详情见采集说明`
        : status.completed ? "配额查询已完成 · 统计同步单独进行" : "");
    note.hidden = !note.textContent;
  }

  function projectAttributionEffect(basis) {
    switch (basis) {
      case "project_independent_usage":
        return "已采集的待归属用量计入独立计算的总量，按项目汇总时可能缺少对应记录。";
      case "usage_with_legacy_project_fallback":
        return "快照中部分总量来自历史项目汇总，使用这部分汇总的日期和模型可能漏计待归属用量。";
      case "legacy_project_derived":
        return "总量来自历史项目汇总，待归属用量可能同时影响总量和项目小计。";
      default:
        return "快照未说明总量的计算方式，无法核实待归属用量是否已计入总量。";
    }
  }

  function renderSpendCoverage(machines) {
    const note = qs("#spend-coverage");
    if (!note) return;
    const selected = ["/explore", "/collection"].includes(window.location.pathname) ? params().getAll("machine") : [];
    const admitted = machines.filter(machine => machine.admitted && (!selected.length || selected.includes(machine.name)));
    const sourceTimes = qs("#overview-source-time");
    if (sourceTimes) {
      const times = admitted.map(machine => {
        const observed = machine.statistics?.observed_at;
        return `${machine.name} ${observed ? formatDate(observed) : '采集时间未知'}`;
      });
      sourceTimes.textContent = times.length ? "本次计入的快照采集时间 · " + times.join(" · ") : "";
    }
    const behind = admitted.filter(machine => machine.stale || machine.availability === "unreachable"
      || machine.last_attempt_outcome === "collector_busy");
    const outdated = behind.map((machine) => {
      const observedAt = machine.statistics?.observed_at || machine.generated_at;
      return observedAt ? `${machine.name}（数据截至 ${formatDate(observedAt)}）` : machine.name;
    });
    const diagnosticPage = window.location.pathname === "/collection";
    const incomplete = diagnosticPage ? admitted.filter(sourceScanIncomplete).map(machine => machine.name) : [];
    const messages = [];
    const excluded = selected.length ? selected.filter(name => !admitted.some(machine => machine.name === name))
      : machines.filter(machine => !machine.admitted).map(machine => machine.name);
    if (excluded.length) messages.push(`${excluded.join("、")} 未计入合计。`);
    if (outdated.length) messages.push(`${outdated.join("、")}的较新记录可能尚未计入，当前金额小计可能不完整。`);
    if (incomplete.length) messages.push(`${incomplete.join("、")} 有用量记录无法核实。金额只含已采集且能计价的用量。现有诊断无法判断所选日期是否少计。`);
    const blocked = new Map();
    for (const machine of admitted.filter(item => item.statistics?.blocked_source_count > 0)) {
      const effect = projectAttributionEffect(machine.generation_totals_basis);
      if (!blocked.has(effect)) blocked.set(effect, []);
      blocked.get(effect).push(machine.name);
    }
    for (const [effect, names] of blocked) messages.push(`${names.join("、")} 有项目归属待确认。${effect}`);
    note.textContent = messages.join(" ");
    note.hidden = !messages.length;
  }

  const coverageReasons = {
    grok_usage: "Grok 会话缺少原生用量记录。未报告的消耗无法计入。",
    agy_usage: "agy 的记录未覆盖全部用量。已报告的计数仍保留，缺少的部分未知。",
    kimi_steps: "Kimi Code 缺少可核实的逐步用量。没有用整轮合计代替，以免重复。",
    kimi_cache: "Kimi Code 未报告缓存读取明细。已知输入和输出仍计入，缓存部分未知。",
  };
  const accountReasons = {
    grok_profile: "Grok 的受管配置无法核对。请在所属机检查账号登记及其归属。",
    agy_profile: "agy 的配置无法核对。请在所属机检查账号登记及其归属。",
    kimi_profile: "Kimi Code 的受管配置无法核对。请在所属机检查账号登记及其归属。",
    kimi_binding: "Kimi Code 的登录身份需要核实。请在所属机的原账号行刷新额度，未登录时先登录。无法核实的新用量不归到账号。",
  };

  function sourceNeedsInspection(statistics) {
    const counts = statistics?.source_error_counts;
    if (!counts || !statistics.source_error_count) return true;
    const known = ["child_counter_baseline", "unresolved_ancestor", "missing_fork_cutoff", "conflicting_usage",
      ...Object.keys(coverageReasons)];
    return counts.other > 0 || known.reduce((sum, key) => sum + (counts[key] || 0), 0) !== statistics.source_error_count;
  }

  function renderSourceDiagnostics(statistics) {
    const total = statistics.source_error_count;
    const summary = Number.isInteger(total) && total >= 0
      ? `本次快照报告 ${integer(total)} 条源错误`
      : "本次快照的源错误条数未提供";
    const descriptions = {
      child_counter_baseline: "Codex 子会话的起始用量无法核实。已能测量的后续增量继续计入。原机在子会话记录补齐或采集器支持其计数方式后复查。",
      unresolved_ancestor: "Codex 会话引用的历史记录缺失或有多个匹配。原机找到唯一匹配的原始记录后可重新核算受影响的用量。",
      missing_fork_cutoff: "旧 Codex 会话缺少从父会话复制到哪里的信息。原机需要带有复制截止位置的原始记录才能区分继承用量和新增用量。",
      conflicting_usage: "同一请求留下相互矛盾的用量记录。需要原机有可核实且一致的记录，才能确认这部分用量。",
      ...coverageReasons,
      ...accountReasons,
      other: "其他用量来源异常，需由该机维护者核对本机诊断。",
    };
    const counts = statistics.source_error_counts;
    const lines = Object.entries(descriptions)
      .filter(([key]) => Number.isSafeInteger(counts?.[key]) && counts[key] > 0)
      .map(([key, description]) => `<li><strong>${integer(counts[key])} 条</strong> · ${description}</li>`);
    const unknown = counts == null && total !== 0;
    const inspect = sourceNeedsInspection(statistics)
      ? "<p>如需逐条核对，可由该机维护者运行 <code>agent-monitor rollup --check</code>，这会重新扫描本机源文件。</p>"
      : "";
    return `<p>${summary}。这是源诊断条数，不是失败调用次数或缺失用量条数。</p>`
      + (lines.length ? `<ul>${lines.join("")}</ul><p>原始记录、父记录或采集器发生变化后，原机会在正常采集时自动复查，结果随新快照更新。</p>` : "")
      + (unknown ? "<p>本次快照尚未提供原因分类。下一份带分类的原机快照到达后会显示明细。</p>" : "")
      + inspect;
  }

  function waitingForSnapshot(machine) {
    return !machine.exclusion_reason && machine.availability !== "unreachable"
      && !["failure", "malformed_result", "cleanup_failed"].includes(machine.last_attempt_outcome)
      && (machine.statistics_syncing || machine.last_attempt_outcome === "collector_busy");
  }

  // Only the current attempt can identify a stage. A transport exit code alone
  // cannot distinguish authentication, remote setup and other SSH failures.
  function syncFailures(sync) {
    const machines = sync.machines || [];
    const owner = machines.find(m => m.this_machine)?.name;
    const collector = owner ? `采集端 ${owner}` : "采集端";
    const stages = new Map([
      ["remote_prepare", ["远程准备失败", `检查${collector} 到来源机的非交互 SSH 登录和远端临时目录`]],
      ["remote_export", ["远程导出失败", "检查来源机的导出命令和采集日志"]],
      ["transfer", ["快照传输失败", `检查${collector} 与来源机之间的 rsync 传输`]],
      ["local_export", ["本机导出失败", `检查${collector} 的本机采集日志`]],
      ["snapshot_admission", ["快照接纳失败", `在${collector} 核对来源身份、配置和快照校验结果`]],
      ["cleanup", ["远端清理失败", "检查来源机的导出临时目录和清理日志"]],
    ]);
    const failures = new Map();
    for (const machine of machines) {
      if (machine.availability !== "unreachable"
          && !["failure", "malformed_result"].includes(machine.last_attempt_outcome)) continue;
      const stage = machine.last_attempt_outcome === "failure" && stages.get(machine.failure_stage);
      const [impact, check] = stage || ["刷新失败", "请查看这台机器的采集详情"];
      const scope = machine.admitted ? "用的是上次的数据" : "该机数据未计入合计";
      const retry = sync.scheduled_sync === true ? "，系统将自动重试" : "";
      const key = "failed" + (stage ? "-" + machine.failure_stage : "") + (machine.admitted ? "" : "-excluded");
      failures.set(machine.name, {key, impact, next:`${scope}。${check}${retry}`});
    }
    return failures;
  }

  function renderMachineStatus(machine, expanded, failure) {
    const chips = [];
    if (!machine.admitted && !waitingForSnapshot(machine)) {
      chips.push(statusChip("bad", "未纳入"));
    } else if (machine.last_attempt_outcome === "collector_busy" && !machine.statistics_syncing) {
      chips.push(statusChip("info", machine.admitted ? "采集忙 · 显示上次快照" : "采集忙 · 等待首份快照"));
    } else if (machine.syncing) {
      chips.push(statusChip("info", machine.statistics_syncing === false ? "统计已更新 · 查询配额中" : (machine.statistics?.observed_at || machine.generated_at ? "刷新中 · 显示上次快照" : "刷新中 · 等待首份快照")));
    }
    if (failure) {
      chips.push(statusChip("warn", "刷新失败"));
    } else if (machine.availability === "unknown" && !waitingForSnapshot(machine)) {
      chips.push(statusChip("warn", "未检查"));
    }
    if (machine.stale) {
      chips.push(statusChip("warn", "数据过期"));
    }
    if (machine.last_attempt_outcome === "cleanup_failed") {
      chips.push(statusChip("warn", "清理失败"));
    }
    if (!chips.length) {
      chips.push(statusChip("ok", "快照可读"));
    }
    const incompleteScan = sourceScanIncomplete(machine);
    if (incompleteScan) chips.push(statusChip("warn", "源扫描不完整"));
    const blocked = machine.statistics?.blocked_source_count;
    const projectBlocked = Number.isSafeInteger(blocked) && blocked > 0;
    if (projectBlocked) chips.push(statusChip("warn", "项目归属待确认"));
    const facts = [];
    const observedAt = machine.statistics?.observed_at || machine.generated_at;
    facts.push(observedAt ? updatedText(observedAt) : "尚无数据");
    const history = machine.data_start_date ? `历史自 ${escapeHtml(machine.data_start_date)}` : "历史起点未记录";
    const quality = machine.statistics?.usage_quality_counts;
    const qualityDetail = quality == null ? "Claude 用量记录完整性未知" :
      `留存 Claude 记录：有结束标记 ${integer(quality.observed)} · 不完整 ${integer(quality.incomplete)} · 未知 ${integer(quality.unknown)}`;
    if (["unreachable", "unknown"].includes(machine.availability) && machine.last_successful_contact_ts) {
      facts.push(`最后联系 ${formatDate(machine.last_successful_contact_ts)}`);
    }
    const attemptFailed = ["failure", "cleanup_failed", "malformed_result"].includes(machine.last_attempt_outcome);
    if (machine.last_attempt_ts && (!machine.admitted || machine.availability === "unreachable" || attemptFailed)) {
      facts.push(`最后尝试 ${formatDate(machine.last_attempt_ts)}`);
    }
    let consequence = "";
    if (failure) {
      const exclusion = !machine.admitted ? exclusionText(machine) + "。" : "";
      consequence = `${failure.impact}。${exclusion}${failure.next}。`;
    } else if (!machine.admitted && waitingForSnapshot(machine)) {
      consequence = "等待首份快照，暂未计入合计。";
    } else if (!machine.admitted) {
      const exclusion = exclusionText(machine);
      consequence = `${exclusion}；该机数据未计入合计。检查这台机器的接入配置和采集状态。`;
    } else if (waitingForSnapshot(machine)) {
      consequence = machine.statistics_syncing ? "正在更新，暂用上次的快照。" : "上次快照继续计入统计，下一轮会重试。";
    } else if (machine.availability === "unknown") {
      consequence = machine.syncing ? "正在进行首次检查，暂用上次的数据；完成后会自动更新。" : "用的是上次的数据；本服务启动后还没检查过这台机器，可返回业务页更新统计与配额。";
    } else if (machine.stale) {
      consequence = "用的是较旧的数据。返回业务页更新统计与配额；若仍未更新，请检查这台机器的采集状态。";
    } else if (machine.last_attempt_outcome === "cleanup_failed") {
      consequence = "数据已更新，但刷新后的清理未完成；请查看采集详情和该机采集日志。";
    } else if (machine.reason && !machine.syncing) {
      consequence = "数据已更新，另有提示，见采集详情。";
    }
    const errors = machine.statistics?.source_error_count;
    const sourceCount = Number.isSafeInteger(errors) && errors > 0 ? `${integer(errors)} 条源诊断 · ` : "";
    const inspect = sourceNeedsInspection(machine.statistics);
    const detailTitle = !incompleteScan ? "采集详情" : sourceCount + (inspect ? "原机核对" : "来源变化后自动复查");
    const scanDetail = incompleteScan ? renderSourceDiagnostics(machine.statistics) : "";
    const blockedDetail = projectBlocked
      ? `<p>${integer(blocked)} 个来源的项目归属有待确认。${projectAttributionEffect(machine.generation_totals_basis)}该机维护者可用 <code>agent-monitor rollup blockers</code> 查看待确认的项目映射。</p>`
      : "";

    const consequenceElement = consequence
      ? `<div class="sync-machine-reason">${escapeHtml(consequence)}</div>`
      : "";
    return `<article class="sync-machine ${machine.admitted ? "included" : "excluded"}">
      <div class="sync-machine-title"><strong>${escapeHtml(machine.name)}</strong><span class="sync-machine-time">${facts.join(" · ")}</span><span class="sync-chips">${chips.join("")}</span></div>
      ${consequenceElement}
      <details class="note-disclosure" data-machine="${escapeHtml(machine.name)}" ${expanded ? "open" : ""}><summary>${detailTitle}</summary>
        <div class="disclosure-body"><p>${observedAt ? `数据更新于 ${formatDate(observedAt)} · ` : ""}${history}</p>${scanDetail}${blockedDetail}<p>${qualityDetail}。结束标记不保证最终用量完整。</p>${machine.reason ? `<p>${escapeHtml(machine.reason)}</p>` : ""}</div>
      </details>
    </article>`;
  }

  function exclusionText(machine) {
    if (machine.availability === "never") {
      return "尚未同步过数据";
    }
    const labels = {
      machine_config_fingerprint: "机器配置指纹不一致",
      bucket_timezone: "分桶时区不一致",
      generation_id: "数据版本标识不一致",
      digest: "数据版本摘要不一致",
      source_host_identity_collision: "来源机器身份冲突",
      invalid_generation: "数据版本校验失败",
      removed_from_config: "最近一次同步期间该机器被移出配置",
      no_longer_declared_after_latest_attempt: "最近一次同步已尝试该机器，但它已不在配置中",
    };
    return labels[machine.exclusion_reason] || machine.exclusion_reason || "数据版本未被采纳";
  }

  function statusChip(kind, text) {
    return `<span class="status-pill ${kind}">${escapeHtml(text)}</span>`;
  }

  async function waitForSyncTerminal(initialStatus, options) {
    const callerIsCurrent = options && typeof options.isCurrent === "function" ? options.isCurrent : () => true;
    // Its deadline is 12 minutes, and its caller's predicate tracks that page's
    // own load generation, which nothing advances on a tab change. Left at
    // that, leaving Overview mid-sync keeps a poller rewriting the sync panel
    // of whatever the reader opened next, twice a second, until the deadline.
    // The page generation is the part that knows the tab changed.
    const pageCurrent = pageScope();
    const isCurrent = () => pageCurrent() && callerIsCurrent();
    const renderIfCurrent = (status) => {
      if (isCurrent()) {
        renderSyncStatus(status);
      }
    };
    let status = initialStatus || await api("/api/sync-status");
    const instance = status.instance_id;
    const includeQuota = !options || options.includeQuota !== false;
    let fingerprint = snapshotFingerprint(status, includeQuota);
    const requested = status.refresh_request || status.refresh_requested || 0;
    const targeted = !(options && options.waitForIdle) && requested > 0;
    const deadline = Date.now() + 720000;
    renderIfCurrent(status);
    while (targeted ? (status.refresh_completed || 0) < requested : (status.syncing || status.queued_refresh)) {
      if (!isCurrent()) return status;
      if (Date.now() >= deadline) throw new Error("刷新仍在进行，已保存的数据仍可用。");
      await new Promise((resolve) => setTimeout(resolve, 2000));
      try {
        status = await api("/api/sync-status");
      } catch (error) {
        status = Object.assign({}, status, {
          syncing: false,
          terminal: false,
          polling_error: `同步状态不可用：${error && error.message ? error.message : error}`,
          machines: (status.machines || []).map((machine) => Object.assign({}, machine, { syncing: false })),
        });
        renderIfCurrent(status);
        return status;
      }
      if (!isCurrent()) return status;
      if (status.instance_id !== instance) throw new Error("刷新期间服务重启，请重试。");
      renderIfCurrent(status);
      const next = snapshotFingerprint(status, includeQuota);
      if (next !== fingerprint && options && options.onProgress) {
        await options.onProgress(status);
        fingerprint = next;
      }
    }
    return status;
  }

  function snapshotFingerprint(status, includeQuota = true) {
    return JSON.stringify([(status.machines || []).map((machine) =>
      [machine.name, machine.admitted, machine.generation_id]).sort(), includeQuota ? status.quota_refresh : null]);
  }

  async function refreshStatistics(options) {
    // Same reason as the poller above: Refresh is pressed on one tab and can
    // still be running when the reader is on another.
    const current = pageScope();
    const initial = await api("/api/refresh");
    if (initial === undefined) return null;
    if (!current() || (options?.isCurrent && !options.isCurrent())) return initial;
    // A cancelled preview must not invalidate a read already in flight.
    options?.onAccepted?.();
    const status = await waitForSyncTerminal(initial, options);
    if (status.polling_error) throw new Error(status.polling_error);
    return status;
  }

  function updatedText(iso) {
    if (!iso) {
      return "无数据";
    }
    const updatedAt = new Date(iso).getTime();
    if (Number.isNaN(updatedAt)) {
      return "无数据";
    }
    const diffMs = Date.now() - updatedAt;
    if (diffMs < 0) {
      return "更新时间超前";
    }
    const mins = Math.floor(diffMs / 60000);
    if (mins < 1) {
      return "刚刚";
    }
    if (mins < 60) {
      return `${mins} 分钟前更新`;
    }
    const hours = Math.floor(mins / 60);
    if (hours < 24) {
      return `${hours} 小时前更新`;
    }
    return `${Math.floor(hours / 24)} 天前更新`;
  }

  function costReasonText(reason) {
    return ({usage_incomplete: "用量记录不完整", unknown_model: "模型价格未知",
      missing_rates: "缺少适用费率", unsupported_service_context: "服务模式无法定价",
      conflicting_service_context: "服务模式记录冲突", invalid_recorded_cost: "源记录金额无效",
      unrecorded: "原因未记录"})[reason] || "原因未识别";
  }

  function costDiagnosticsQuery() {
    const query = new URLSearchParams({range: getRange()});
    for (const key of ["start", "end", "machine", "agent", "model", "project", "account"]) {
      for (const value of params().getAll(key)) query.append(key, value);
    }
    return query;
  }

  function renderProjectComparisons(readings, machines) {
    const comparison = qs("#cost-project-comparison");
    if (!comparison) return;
    const subtotal = group => `${integer(group.entries)} 条，已知金额 ${moneyPrecise(group.known_cost_usd)}` +
      (group.unpriced_entries ? `（${integer(group.unpriced_entries)} 条金额未知）` : "");
    const messages = [];
    for (const row of readings) {
      const machine = machines?.find(item => item.admitted && item.name === row.machine);
      if (!machines || machine?.generation_id === row.generation_id) {
        messages.push(`${row.machine} 在所选范围的用量总计为 ${subtotal(row.usage)}。按项目汇总为 ${subtotal(row.projects)}。`);
        if (row.excluded_rollup_dates?.length) messages.push(excludedRollupText(row.excluded_rollup_dates, row.usage.known_cost_usd == null));
      } else if (machine?.statistics?.blocked_source_count > 0) {
        messages.push(`${row.machine} 的快照已更新，可重新读取费用诊断核对项目汇总。`);
      }
    }
    comparison.textContent = messages.join(" ");
    comparison.hidden = !messages.length;
  }

  function renderCostDiagnostics(data, machines) {
    const groups = data.groups;
    renderProjectComparisons(data.project_comparisons || [], machines);
    qs("#cost-diagnostics-status").textContent = groups.length
      ? `已留存明细中 ${integer(groups.reduce((total, row) => total + row.entries, 0))} 条金额未知记录，未计入小计。`
      : "所选范围内，已留存明细中有 0 条金额未知记录。";
    const incomplete = groups.filter(row => row.reason === "usage_incomplete");
    const other = groups.filter(row => row.reason !== "usage_incomplete");
    const rows = items => items.map(row => {
      const query = costDiagnosticsQuery();
      for (const key of ["machine", "agent", "model"]) query.set(key, row[key]);
      query.set("cost_status", "unknown");
      const returnSection = row.reason === "usage_incomplete" ? "#incomplete-cost-records" : "#cost-diagnostics";
      query.set("return", window.location.pathname + window.location.search + returnSection);
      return `<tr><th scope="row">${escapeHtml(costReasonText(row.reason))}</th><td data-label="机器">${escapeHtml(row.machine)}</td><td data-label="Agent / 模型">${escapeHtml(agentLabel(row.agent))}<br>${escapeHtml(row.model)}</td><td data-label="记录数" class="numeric">${integer(row.entries)}</td><td data-label="明细"><a href="/sessions?${escapeHtml(query.toString())}">查看该模型未知记录</a></td></tr>`;
    }).join("");
    qs("#cost-diagnostics-body").innerHTML = rows(other);
    qs("#cost-diagnostics-table").hidden = !other.length;
    qs("#incomplete-cost-records").hidden = !incomplete.length;
    qs("#incomplete-cost-summary").textContent = `缺少完整用量的记录（${integer(incomplete.reduce((total, row) => total + row.entries, 0))}）`;
    qs("#incomplete-cost-body").innerHTML = rows(incomplete);
  }

  function machineIssues(sync, failures = syncFailures(sync)) {
    const issues = [];
    const machines = sync.machines || [];
    const admitted = machines.filter(machine => machine.admitted);
    function add(key, rows, who, impact, next, automatic = false) {
      if (!rows.length) return;
      issues.push({key, who, impact:`${rows.length} 台${impact}`, next, automatic,
        target:"sync-panel", machines:rows.map(machine => machine.name)});
    }
    const failed = m => failures.has(m.name);
    add("excluded", machines.filter(m => !m.admitted && !failed(m) && !waitingForSnapshot(m)), "用量与费用", "未计入合计",
      "请核对接入配置和采集状态");
    add("first", machines.filter(m => !m.admitted && waitingForSnapshot(m)), "用量与费用", "等待首份快照",
      "暂未计入合计，等采集完成后再看", true);
    const groups = new Map();
    for (const machine of machines) {
      const failure = failures.get(machine.name);
      if (!failure) continue;
      if (!groups.has(failure.key)) groups.set(failure.key, {...failure, rows:[]});
      groups.get(failure.key).rows.push(machine);
    }
    for (const {key, rows, impact, next} of groups.values()) add(key, rows, "用量与费用", impact, next);
    add("retry", admitted.filter(m => m.stale && waitingForSnapshot(m)), "用量与费用", "快照过期",
      "近期记录可能缺失，等待采集完成或下轮重试", true);
    add("stale", admitted.filter(m => !failed(m) && m.stale && !waitingForSnapshot(m)), "用量与费用", "快照过期",
      "近期记录可能缺失，请在总览更新统计");
    add("contact", admitted.filter(m => !failed(m) && !m.stale && m.availability === "unknown" && !waitingForSnapshot(m)),
      "机器连接", "尚未检查", "仅有上次快照，可在总览更新统计");
    add("cleanup", admitted.filter(m => m.last_attempt_outcome === "cleanup_failed"),
      "机器采集", "清理失败", "快照已保留，请核对原机采集日志");
    const partial = admitted.filter(sourceScanIncomplete);
    add("inspect", partial.filter(m => sourceNeedsInspection(m.statistics)), "用量与费用", "来源扫描不完整",
      "仅含已采集的记录，可能少计。请在原机核对来源");
    add("rescan", partial.filter(m => !sourceNeedsInspection(m.statistics)), "用量与费用", "来源扫描不完整",
      "只能核对已存明细，可能少计。来源变化后自动复查", true);
    add("unknown", admitted.filter(m => m.statistics && m.statistics.scan_complete == null), "用量与费用", "扫描范围未核实",
      "仅能核对已存记录，无法判断是否少计");
    const blocked = admitted.filter(m => m.statistics?.blocked_source_count > 0);
    const independent = m => m.generation_totals_basis === "project_independent_usage";
    add("projects", blocked.filter(independent), "项目统计", "项目归属待确认",
      "用量已计入总量，项目小计可能缺失。请在原机核对项目映射");
    add("totals", blocked.filter(m => !independent(m)), "项目统计", "项目归属待确认",
      "项目小计和总量都可能少计。请在原机核对项目映射");
    if (!machines.length) issues.push({key:"empty", who:"机器采集", impact:"未取得机器记录",
      next:"无法核实统计范围，请检查接入配置", target:"sync-panel"});
    if (sync.syncing) issues.push({key:"sync", who:"后台更新", impact:sync.phase === "quota" ? "配额查询中" : "统计采集中",
      next:"等新记录到达后再核对", automatic:true, target:"sync-panel"});
    return issues;
  }

  function showIssue(issue, check) {
    const destination = qs("#" + issue.target);
    qs("#all-records").open = true;
    destination.closest("details").open = true;
    let focus = destination.querySelector("h2");
    if (issue.reveal) focus = issue.reveal(check);
    if (issue.target === "sync-panel") {
      const machines = qsa("#sync-machines details[data-machine]");
      const match = machines.find(item => item.dataset.machine === issue.machines?.[0]);
      if (match && issue.machines.length === 1) match.open = true;
      focus = match?.querySelector("summary") || qs("#machine-records > summary");
    }
    if (!focus) return;
    if (focus.tagName === "SECTION") focus.tabIndex = -1;
    focus.focus({preventScroll:true});
    focus.scrollIntoView({block:"center"});
  }

  function renderImpact(issues, pending) {
    const area = qs("#collection-impact");
    const headline = qs("#collection-headline");
    const rows = issues.filter(issue => !issue.resolved).sort((a,b) => Number(!!a.automatic) - Number(!!b.automatic) || Number(!!b.canCheck) - Number(!!a.canCheck));
    const checks = rows.filter(issue => !issue.automatic).length;
    headline.textContent = checks ? `有 ${checks} 项待核对`
      : pending ? "正在核对采集记录…" : rows.length ? "可以等自动复查" : "本次记录未见待处理项";
    headline.dataset.tone = checks ? "warn" : pending || rows.length ? "pending" : "ok";
    const focused = area.contains(document.activeElement) ? document.activeElement : null;
    const buttons = rows.map(issue => {
      const row = document.createElement("div");
      row.className = "collection-issue-row";
      const label = [issue.who, issue.impact, issue.next];
      if (issue.count > 1) label[1] += ` ${issue.count} 条`;
      function button(check) {
        const action = document.createElement("button");
        action.type = "button";
        action.className = check ? "collection-recovery" : "collection-issue";
        action.dataset.target = issue.target;
        action.dataset.issue = issue.key;
        action.setAttribute("aria-controls", issue.target);
        action.setAttribute("aria-label", label.join("，") + (check ? "，查看当前状态与恢复" : "，查看记录"));
        action.addEventListener("click", () => showIssue(issue, check));
        if (check) action.textContent = "状态与恢复";
        else label.forEach((text, index) => {
          const item = document.createElement(index === 2 ? "span" : "strong");
          item.textContent = text;
          action.appendChild(item);
        });
        row.appendChild(action);
      }
      button(false);
      if (issue.canCheck) button(true);
      return row;
    });
    area.replaceChildren(...buttons);
    if (focused) {
      const replacement = qsa("#collection-impact button").find(button =>
        button.dataset.issue === focused.dataset.issue && button.className === focused.className);
      (replacement || headline).focus({preventScroll:true});
    }
  }

  async function initCollection() {
    const current = pageScope();
    const clientRecords = qs("#client-account-records");
    const clientController = new AbortController();
    window.AgentMonitor.onPageCleanup(() => clientController.abort());
    let clientModule;
    async function loadClientRecords(active) {
      if (!clientRecords) return;
      try {
        const version = document.querySelector('meta[name="asset-version"]')?.content;
        clientModule ||= import("/web/client-accounts.js" + (version ? `?v=${encodeURIComponent(version)}` : ""));
        const module = await clientModule;
        if (active()) await module.loadPassive(clientRecords, {fetcher: (...args) => platform.fetch(...args), signal: clientController.signal,
          current: active, diagnostics: true, returnTo: window.location.pathname + window.location.search + window.location.hash, document});
      } catch (_) {
        if (active()) clientRecords.textContent = "客户端账号记录未能加载，可重新读取机器与配额快照。";
        clientModule = null;
      }
    }
    const back = qs("#collection-return");
    const raw = params().get("return");
    if (raw) {
      let url;
      try { url = new URL(raw, window.location.origin); } catch (_) { url = new URL("/", window.location.origin); }
      if (url.origin === window.location.origin && (["/", "/explore", "/sessions", "/network", "/accounts"].includes(url.pathname) || GUIDE_ROUTES.has(url.pathname))) {
        back.hidden = false;
        back.href = url.pathname + url.search + url.hash;
        if (url.pathname === "/") {
          for (const id of ["#collection-quota-return", "#collection-known-accounts"]) {
            qs(id).href = url.pathname + url.search + "#quota-explorer";
          }
        }
        const source = {"/": "总览", "/explore": "透视", "/sessions": "会话", "/network": "网络", "/accounts": "账号管理"};
        back.textContent = "返回" + (source[url.pathname] || "使用与接入");
      }
    }
    const query = costDiagnosticsQuery();
    const dates = query.get("range") === "custom"
      ? `${query.get("start") || "未指定"} 至 ${query.get("end") || "未指定"}`
      : query.get("range") === "all" ? "全部历史" : `最近 ${query.get("range").replace("d", " 天")}`;
    const filters = ["machine", "agent", "model", "project"].flatMap(key => query.getAll(key));
    qs("#cost-diagnostics-scope").textContent = dates + (filters.length ? " · " + filters.join("、") : " · 全部来源");
    const scope = qs("#cost-diagnostics-scope").textContent;
    let restoreIncomplete = window.location.hash === "#incomplete-cost-records";
    function revealLink() {
      const hash = window.location.hash || "";
      const params = new URLSearchParams(hash.slice(1));
      if (["#cost-diagnostics", "#incomplete-cost-records"].includes(hash)) qs("#cost-records").open = true;
      if (["#sync-panel", "#sync-machines"].includes(hash)) qs("#machine-records").open = true;
      if (hash === "#quota-diagnostics" || params.has("quota-source") || params.has("quota-recovery")) qs("#quota-records").open = true;
      if (["#cost-records", "#machine-records", "#quota-records"].some(id => qs(id).open)) qs("#all-records").open = true;
      if (hash === "#quota-auto-settings") qs("#quota-auto-settings").open = true;
    }
    revealLink();
    window.addEventListener("hashchange", revealLink);
    const recoveryChanged = () => qs("#quota-diagnostic-table")?.updateQuotaIssues?.();
    document.addEventListener("agent-monitor:recovery-state", recoveryChanged);
    window.AgentMonitor.onPageCleanup(() => {
      window.removeEventListener("hashchange", revealLink);
      document.removeEventListener("agent-monitor:recovery-state", recoveryChanged);
      window.AgentMonitor.resetQuotaReadings();
    });
    let scans, costs, quota = [];
    let snapshotFailed = false;
    function updateImpact() {
      if (!current()) return;
      const scopedCosts = (costs || []).map(issue => ({...issue, who:`费用估算 · ${scope}`}));
      renderImpact([...(scans || []), ...scopedCosts, ...(snapshotFailed ? [] : quota)], !scans || !costs);
    }
    function quotaUpdated(issues) {
      quota = issues;
      updateImpact();
    }
    let costComparisons = [];
    let lastMachines, costScope;
    let costRequest = 0, snapshotRequest = 0;
    const selected = query.getAll("machine");
    const quotaNote = qs("#quota-snapshot-note");
    function snapshotStatus(message) {
      if (quotaNote) {
        quotaNote.hidden = !message;
        quotaNote.textContent = message;
      }
    }
    snapshotStatus("正在读取配额更新记录…");
    async function loadCosts() {
      const request = ++costRequest;
      const active = () => current() && request === costRequest;
      const button = qs("#reload-cost-diagnostics");
      button.disabled = true;
      qs("#cost-diagnostics-status").textContent = "读取中…";
      costs = null;
      costComparisons = [];
      for (const id of ["#cost-diagnostics-table", "#incomplete-cost-records", "#cost-project-comparison"]) qs(id).hidden = true;
      updateImpact();
      try {
        const data = await api("/api/cost-diagnostics", Object.fromEntries([...new Set(query.keys())].map(key => [key, query.getAll(key)])));
        if (active()) {
          renderCostDiagnostics(data, lastMachines);
          costComparisons = data.project_comparisons || [];
          const unpriced = data.groups.reduce((sum, row) => sum + row.entries, 0);
          costs = unpriced ? [{target:"cost-diagnostics", key:"unpriced", who:"费用估算",
            impact:`已存明细中 ${integer(unpriced)} 条金额未知`,
            next:"未计入小计，可查看记录"}] : [];
          updateImpact();
          const incomplete = qs("#incomplete-cost-records");
          if (restoreIncomplete && !incomplete.hidden) {
            incomplete.open = true;
            incomplete.scrollIntoView();
          }
          restoreIncomplete = false;
        }
      } catch (error) {
        if (!active()) return;
        qs("#cost-diagnostics-status").textContent = `费用诊断读取失败：${error.message}。可重新读取。`;
        costs = [{target:"cost-diagnostics", key:"cost-error", who:"费用估算",
          impact:"金额覆盖未核实", next:"请重新读取费用诊断"}];
        updateImpact();
      } finally { if (active()) button.disabled = false; }
    }
    qs("#reload-cost-diagnostics").addEventListener("click", loadCosts);
    async function load() {
      const request = ++snapshotRequest;
      const clientRead = loadClientRecords(() => current() && request === snapshotRequest);
      let changed = false;
      try {
        const data = await api("/api/collection");
        if (!current() || request !== snapshotRequest) return;
        snapshotStatus("");
        renderSyncStatus(data.sync);
        lastMachines = data.sync.machines;
        // Recheck only when the selected statistics generations change.
        // Quota progress and polling by themselves do not change cost data.
        const scope = snapshotFingerprint({machines:lastMachines.filter(machine =>
          !selected.length || selected.includes(machine.name))}, false);
        changed = scope !== costScope;
        costScope = scope;
        if (!changed) renderProjectComparisons(costComparisons, lastMachines);
        renderQuotaMachineRecords(data.rate_limits);
        scans = machineIssues(data.sync);
        snapshotFailed = false;
        window.AgentMonitor.renderQuotaDiagnostics(data.rate_limits, quotaUpdated, data.sync);
        renderQuotaSignedOut(data.rate_limits, true);
        qs("#collection-quota-empty").hidden = !qs("#quota-machine-records").hidden || !qs("#quota-signed-out").hidden;
        qs("#quota-unattributed-help").hidden = qs("#quota-machine-records").hidden;
        const observations = qs(".machine-quota-observations");
        if (observations) observations.hidden = !qs("#collection-quota-empty").hidden;
      } catch (error) {
        if (!current() || request !== snapshotRequest) return;
        snapshotFailed = true;
        const reason = lastMachines ? "显示上次快照" : "尚未取得快照";
        qs("#sync-coverage").textContent = "机器快照可读范围未核实";
        scans = [{target:"sync-panel", key:"snapshot-error", who:"机器与配额", impact:"快照读取失败",
          next:`${reason}，请重读机器与配额快照`}];
        updateImpact();
        qs("#sync-summary").textContent = `读取失败：${error.message}。${reason}，请重新读取。`;
        snapshotStatus(`配额记录读取失败。${reason}，请重读机器与配额快照。`);
        const coverage = qs("#spend-coverage");
        if (coverage) {
          coverage.hidden = false;
          coverage.textContent = "机器快照读取失败，暂不能核实用量覆盖范围。";
        }
      }
      if (changed || !costRequest) await loadCosts();
      await clientRead;
    }
    qs("#quota-event-link")?.addEventListener("click", () => {
      const heading = qs("#quota-diagnostics h2");
      for (const details of qsa("#quota-diagnostic-table .quota-failure-details")) details.open = true;
      heading.focus({preventScroll:true});
      heading.scrollIntoView({block:"start"});
    });
    bindShell(load);
    const networkLink = qs("#collection-network");
    const networkUrl = new URL(networkLink.href, window.location.origin);
    networkUrl.searchParams.set("return", window.location.pathname + window.location.search + window.location.hash);
    networkLink.href = networkUrl.pathname + networkUrl.search;
    watchPageData(load);
    await load();
  }

  return { initCollection, renderSyncStatus, renderSpendCoverage, renderQuotaRefreshStatus, waitForSyncTerminal, snapshotFingerprint, refreshStatistics, renderCostDiagnostics, costDiagnosticsQuery };
});
