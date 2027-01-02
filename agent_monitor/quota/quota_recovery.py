"""Explicit, account-bound Codex recovery. No retries or model turns."""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from agent_monitor import diagnostics
from agent_monitor.accounts import upstream_controls
from agent_monitor.network import network_policy


_PROFILE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def validate_exclusions(value):
    if (not isinstance(value, dict) or set(value) - {"claude", "codex"}
            or any(not isinstance(items, list) or len(items) > 256
                   or any(not isinstance(item, str) or not re.fullmatch(r"\*|[0-9a-f]{64}", item)
                          for item in items) for items in value.values())):
        raise ValueError("无效的本轮账号暂停范围")


def validate_request(value):
    fields = {"machine", "account_id", "account_label", "pause_id"}
    if (not isinstance(value, dict) or set(value) - {"profile", "mode", "operation_id", "pause_scope", "source_digest", "credential_digest"} != fields
            or any(not isinstance(value[k], str) or not value[k] or len(value[k]) > 256 for k in fields)
            or not re.fullmatch(r"[0-9a-f]{32}", value["pause_id"])):
        raise ValueError("请指定机器、完整账号身份和当前暂停标识。")
    if "profile" in value and (not isinstance(value["profile"], str) or (value["profile"] and not _PROFILE.fullmatch(value["profile"]))):
        raise ValueError("账号来源无效。")
    if "mode" in value and (not isinstance(value["mode"], str) or value["mode"] not in {"renew_auth", "reauthorize", "verify_login"}
            or value["mode"] in {"reauthorize", "verify_login"} and not is_monitor_recovery(value.get("profile"), value.get("pause_scope"))):
        raise ValueError("认证修复模式或账号来源无效。")
    if "source_digest" in value and (value.get("mode") not in {"renew_auth", "verify_login"} or not isinstance(value["source_digest"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", value["source_digest"])):
        raise ValueError("认证来源标识无效。")
    if ("credential_digest" in value and value.get("mode") != "verify_login"
            or value.get("mode") == "verify_login" and (value.get("pause_scope") != "account"
                or not value.get("source_digest") or not isinstance(value.get("credential_digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", value["credential_digest"]))):
        raise ValueError("复验必须绑定已保存凭据的来源与代次。")
    if value.get("mode") == "renew_auth" and not is_monitor_recovery(value.get("profile"), value.get("pause_scope")) and not value.get("source_digest"):
        raise ValueError("认证修复必须绑定原凭据来源，请更新状态。")
    if value.get("mode") in {"reauthorize", "verify_login"} or "operation_id" in value and is_monitor_recovery(value.get("profile"), value.get("pause_scope")):
        try:
            if str(uuid.UUID(value["operation_id"])) != value["operation_id"]:
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            raise ValueError("重新授权必须绑定原配额任务。") from None
    elif "operation_id" in value:
        raise ValueError("原配额任务只适用于 Monitor 账号恢复。")
    if "pause_scope" in value:
        validate_selection(value.get("profile"), value["pause_scope"])
    return value


def is_monitor_recovery(profile, pause_scope):
    return pause_scope != "profile" and bool(profile and profile.startswith("monitor-"))


def validate_selection(profile, pause_scope):
    if pause_scope == "native" and profile == "":
        return
    if pause_scope not in ("account", "profile") or not isinstance(profile, str) or not _PROFILE.fullmatch(profile):
        raise ValueError("账号恢复范围无效。")
    if not is_monitor_recovery(profile, pause_scope):
        return
    try:
        if str(uuid.UUID(profile[8:])) != profile[8:]:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("账号来源无效。") from None


def approval_scope(value):
    profile = value.get("profile")
    source = "profile:" + profile if profile else "source:native"
    scope = [value["machine"], value["account_id"], value["account_label"], source]
    scope = scope + [value["mode"]] if "mode" in value else scope
    scope = scope + [value["operation_id"]] if "operation_id" in value else scope
    scope = scope + [value["pause_scope"]] if value.get("pause_scope") else scope
    scope = scope + [value["source_digest"]] if "source_digest" in value else scope
    return scope + [value["credential_digest"]] if "credential_digest" in value else scope


def preview_source(scope):
    """Reject stale or incomplete recovery targets before an egress preview."""
    source = scope[3] if len(scope) >= 4 else None
    if source == "source:native":
        return ""
    if isinstance(source, str) and source.startswith("profile:"):
        profile = source.removeprefix("profile:")
        if _PROFILE.fullmatch(profile):
            return profile
    raise ValueError("恢复账号或凭据来源不完整，请刷新页面后重新预览。")


def managed_network_context(value, supplied):
    """Validate the failed task and safe prior context before selecting a route."""
    from agent_monitor.accounts import codex_accounts, account_holds
    manager = codex_accounts.manager
    profile = value.get("profile", "")
    if not is_monitor_recovery(profile, value.get("pause_scope")):
        raise ValueError("此网络选择只适用于 Monitor 账号。")
    profile_id = profile[8:]
    record = manager.read(manager.directory(profile_id))
    context = manager.recovery_network_context(profile_id)
    controls = (account_holds.controls(manager.root.parent, record.get("account_id"), record["email"])
                if value.get("pause_scope") == "account" else manager.controls)
    state = controls.read("codex")
    if value.get("mode") == "verify_login":
        binding = manager.reauthorization_binding(record, state, pause_scope=value.get("pause_scope"), verify_saved=True)
        if not binding or any(binding.get(key) != value.get(key) for key in ("source_digest", "credential_digest")):
            raise codex_accounts.ActionError("已保存凭据的来源或代次已变化，请更新状态后重新确认。", 409, "task_changed")
    if state.get("active") or (state.get("pause") or {}).get("probe_attempt"):
        raise codex_accounts.ActionError("已有操作占用，请更新状态核对。", 409, "operation_busy")
    if (record.get("account_id") != value["account_id"] or record.get("email", "").casefold() != value["account_label"].casefold()
            or supplied != context or not manager.matches_recovery_task(record, state, value.get("operation_id"),
                mode=value.get("mode"), pause_scope=value.get("pause_scope"))
            or (state.get("pause") or {}).get("id") != value["pause_id"]):
        raise codex_accounts.ActionError("原配额任务、暂停或网络上下文已变化，请更新状态后重新确认。", 409, "task_changed")
    return context


def approval_action(value):
    return {"renew_auth": "quota-auth-recovery", "reauthorize": "quota-login-recovery"}.get(value.get("mode"), "quota-recovery")


def _native_pause_state(root):
    """One active native login. A changed login cannot take over the old event."""
    from parsers import accounts
    from agent_monitor.accounts import account_holds
    from agent_monitor.accounts.upstream_controls import Controls
    account = accounts.codex_account()
    current = None
    if account and account.label:
        current = account_holds.controls(root / "state", account.account_id, account.label).read("codex")
        if ((current.get("pause") or {}).get("failure") or {}).get("native_source") is True:
            return current
        if ((current.get("last_recovery") or {}).get("request") or {}).get("pause_scope") == "native":
            return current
    # Keep an unresolved hold visible after sign-out, without borrowing an
    # unrelated member's successful action or falling back to a named profile.
    matches = []
    for path in (root / "state/upstream_controls/accounts").glob("*/codex.json"):
        state = Controls(path.parent).read("codex")
        if ((state.get("pause") or {}).get("failure") or {}).get("native_source") is True:
            matches.append(state)
    if len(matches) == 1:
        return matches[0]
    if matches or current is None:
        raise ValueError("无法确定原生登录的暂停记录，请在原机器核对登录身份。")
    return current


def _profile_pause_state(profile, root):
    """Keep the original incident visible even if its local credentials moved."""
    from agent_monitor.accounts import account_holds
    from agent_monitor.accounts.upstream_controls import Controls
    from agent_monitor.quota import quota_service
    states = []
    for path in (root / "state/upstream_controls/accounts").glob("*/codex.json"):
        state = Controls(path.parent).read("codex")
        if ((state.get("pause") or {}).get("failure") or {}).get("account_profile") == profile:
            states.append(state)
    if len(states) > 1:
        raise ValueError("此账号目录有多个待核对的暂停记录，请先核对原账号。")
    if states:
        return states[0]
    _, _, account, _ = quota_service.resolve_recovery_source({"account_profile": profile}, root, discovered=True)
    if account is None:
        raise ValueError("账号目录或登录身份已变化，请核对原凭据来源。")
    return account_holds.controls(root / "state", account.account_id, account.label).read("codex")


def _saved_reading_evidence(root, account, profile, *, include_schedule=True):
    """The owner's saved quota for this member and source, independent of the fleet winner."""
    from agent_monitor.quota import quota_applicability, quota_service
    if not account or not account.label:
        return {}
    try:
        cache = quota_service.read_cache(root / "state/quota_snapshot.json").get("codex") or {}
        rows = cache.get("managed_accounts", []) if profile else [cache]
        matches = [row for row in rows if row.get("account_id") == account.account_id
                   and row.get("account_label") == account.label and (row.get("account_profile") or "") == (profile or "")]
        if len(matches) != 1:
            return {}
        row = matches[0]
        policy = row.get("quota_update")
        policy = policy if isinstance(policy, dict) else {}
        interval = policy.get("interval_seconds")
        recurring = policy.get("update_reason") in ("native_schedule", "fixed", "running")
        details = {}
        if include_schedule:
            from agent_monitor import hub_config
            try:
                details["current_interval_seconds"] = hub_config.quota_interval()
            except (OSError, TypeError, ValueError):
                pass  # Current configuration and historical quota can fail independently.
        if (include_schedule and recurring and policy.get("eligible") is True
                and policy.get("disabled") is False and not policy.get("eligibility_error")
                and type(interval) is int and interval > 0):
            from agent_monitor.runtime import hub
            from parsers.accounts import quota_identity
            if profile:
                member = quota_identity("codex", account.account_id, account.label)
                clock = max((quota_service.check_timestamp(item) for item in [cache, *rows]
                             if quota_identity("codex", item.get("account_id"), item.get("account_label")) == member), default=0)
            else:
                from agent_monitor.quota import egress_recheck
                try:
                    clock = egress_recheck.native_check_time(
                        root, "codex", account, row, hub.native_quota_last_check(root=root),
                        details.get("current_interval_seconds", interval))
                except (OSError, AttributeError, TypeError, ValueError):
                    clock = 0  # The scheduling clock cannot hide an independently saved quota reading.
            details["interval_seconds"] = interval
            if 0 < clock <= datetime.now(timezone.utc).timestamp():
                details["schedule_checked_at"] = clock
                if not profile:
                    details["schedule_clock_scope"] = "native_login"
        observation = quota_applicability.observation(row.get("quota_observation")) or {}
        observed = quota_applicability.timestamp(observation.get("observed_at"))
        if (observation.get("source") == "active_query" and observed and row.get("query_state") == "succeeded"
                and not row.get("refresh_error") and not row.get("refresh_pause") and not row.get("signed_out")
                and quota_applicability.current_window(row, now=observed)):
            details["saved_active_observed_at"] = observation["observed_at"]
            if observation.get("scheduled_source") == quota_applicability.scheduled_source_id(profile):
                details["scheduled_observed_at"] = observation["observed_at"]
        return details
    except (OSError, AttributeError, TypeError, ValueError):
        pass  # A missing or damaged quota cache does not hide the actual hold.
    return {}


def _incident_source_conflict(request, original, released):
    """Check explicit evidence before omitting private request fields from the response."""
    failure = original.get("failure") or {}
    profile = request.get("profile")
    if (failure.get("account_profile") and failure["account_profile"] != profile
            or failure.get("native_source") and profile):
        return True
    if ("source_digest" in request and failure.get("source_digest")
            and request["source_digest"] != failure["source_digest"]):
        return True
    # The compatibility slot may already belong to another account or event.
    if released.get("id") and released["id"] == original.get("id"):
        earlier = released.get("failure") or {}
        return any(earlier.get(key) and earlier[key] != failure.get(key)
                   for key in ("source_digest", "account_profile", "native_source"))
    return False


def _incident_quota_binding(record, state):
    """Identify the original quota operation, including an interrupted login child."""
    from agent_monitor.accounts import codex_accounts
    from agent_monitor.quota import codex_quota
    pause = state.get("pause") or {}
    source = pause.get("source") or {}
    last = state.get("last_recovery") or {}
    op = record.get("operation") or {}
    if op.get("candidate_quota") and op.get("login_only"):
        recovery = op.get("recovery") or {}
        original = recovery.get("original_operation") or {}
        request = last.get("request") or {}
        # The provider read already finished. Only a matching local save may
        # complete this event, possibly a replacement local-commit hold.
        if (codex_quota.local_commit_context(record, codex_accounts.local_commit_state(record, state))
                and recovery.get("pause_scope") == "account" and recovery.get("previous_recovery") == last
                and request.get("operation_id") == original.get("id")
                and request.get("profile") == "monitor-" + record["id"]
                and request.get("account_id") == record.get("account_id")
                and str(request.get("account_label", "")).casefold() == record["email"].casefold()
                and codex_quota.matches_quota_operation({**record, "operation": original}, {})):
            return {"quota_operation_id": original["id"], "pending_login_operation_id": op["id"],
                    "pending_reading_at": op["candidate_quota"].get("observed_at")}
        return {"quota_operation_id": None}
    if source.get("action") == "login":
        parent = codex_quota.interrupted_login_parent(record, state) or {}
        return {"quota_operation_id": parent.get("operation_id")}
    if not codex_quota.matches_quota_operation(record, state):
        return {"quota_operation_id": None}
    if source.get("action") == "quota":
        return {"quota_operation_id": source["operation_id"]}
    # Older failed renewals emitted a replacement hold with no source.
    # The previous request must explicitly identify this quota operation.
    if (last.get("request") or {}).get("operation_id") and last.get("pause_id") == pause.get("id"):
        parent = codex_quota.reauthorization_context(record, state) or {}
        return {"quota_operation_id": parent.get("operation_id")}
    return {"quota_operation_id": None}


def _incident_status(root, shared, state, account, auth, profile, selection, pause_scope, resolution_reason):
    """Observe saved controls directly. The interactive card may reconcile pending work."""
    from agent_monitor.accounts import account_holds
    from agent_monitor.snapshots import generation

    pause = state.get("pause") or {}
    blocked = shared.get("active") if pause_scope else None
    if account and not blocked:
        blocked = account_holds.blocked(root / "state", account.account_id, account.label,
            auth_path=auth, probe_pause_id=pause.get("id") if pause_scope else None)
    last = upstream_controls.recovery_receipt(state) or {}
    request = last.get("request") or {}
    original = last.get("original_pause") or {}
    failure = original.get("failure") or {}
    # Return only evidence used by the incident reader. Keep private paths, network
    # details, login bindings and pending account operations off this route.
    receipt = {key: last[key] for key in ("ok", "automatic", "observed_at", "reading_observed_at",
                                        "reauthorization_operation_id") if key in last}
    if _incident_source_conflict(request, original, state.get("last_pause") or {}):
        receipt["source_conflict"] = True
    receipt["request"] = {key: request[key] for key in ("machine", "profile", "account_id", "account_label",
                         "pause_id", "operation_id", "mode", "pause_scope") if key in request}
    receipt["original_pause"] = {"id": original.get("id"), "failure": {
        key: failure[key] for key in ("account_fingerprint", "account_profile", "source_digest", "upstream_code")
        if key in failure}}
    return {"source_host_identity": generation.self_certified_host_identity(),
            "pause_scope": "account" if pause_scope else None, "native_source": pause_scope == "native",
            "shared_pause": bool(pause_scope and shared.get("pause")), "active": bool(state.get("active")),
            "pause": {"id": pause.get("id"), "source": {"operation_id": (pause.get("source") or {}).get("operation_id")},
                      "location_binding": upstream_controls.incident_location(pause),
                      "failure": {"account_fingerprint": (pause.get("failure") or {}).get("account_fingerprint")}} if pause else None,
            "account": {"account_id": account.account_id if account else None,
                        "account_label": account.label if account else None,
                        "quota_profile": profile or "", "source_kind": selection,
                        "blocked_reason": bool(blocked), "resolution_reason": bool(resolution_reason)},
            "last_recovery": receipt if last else None,
            "saved_active_observed_at": None, **_saved_reading_evidence(root, account, profile),
            "observed_at": datetime.now(timezone.utc).isoformat()}


def local_status(*, profile=None, pause_scope=None, incident=False):
    """Read local files and machine identity, without initializing a provider."""
    from agent_monitor.snapshots import exporter, generation
    from agent_monitor.accounts.upstream_controls import Controls
    from parsers import accounts
    controls = Controls(exporter.ROOT / "state/upstream_controls")
    shared = controls.read("codex") if incident else controls.current("codex")
    state = shared
    record = None
    from agent_monitor.quota import quota_service, quota_refresh
    from agent_monitor.accounts import account_holds
    if pause_scope is not None:
        validate_selection(profile, pause_scope)
        from agent_monitor import hub_config
        if is_monitor_recovery(profile, pause_scope):
            if not hub_config.is_hub():
                raise ValueError("账号恢复只支持账号所在 Hub。")
            home = quota_service.recovery_home(profile, exporter.ROOT)
            record = json.loads((home.parent / "profile.json").read_text())
            if record.get("id") != profile[8:] or not record.get("account_id"):
                raise ValueError("账号来源已变化。")
            state = account_holds.controls(exporter.ROOT / "state", record["account_id"], record["email"]).read("codex")
        elif pause_scope == "native":
            state = _native_pause_state(exporter.ROOT)
        else:
            state = _profile_pause_state(profile, exporter.ROOT)
    failure = (state.get("pause") or {}).get("failure") or {}
    scoped_file = bool(pause_scope and not is_monitor_recovery(profile, pause_scope))
    profile, auth, account, resolution_reason = quota_service.resolve_recovery_source(
        {**failure, **({"account_profile": profile} if profile and pause_scope else {})}, exporter.ROOT,
        **({"discovered": True} if scoped_file else {}))
    from agent_monitor.quota import codex_quota
    replacement_available = False
    if (not pause_scope and account and failure.get("source_digest")
            and failure["source_digest"] != codex_quota.recovery_source_digest(auth)):
        account, resolution_reason = None, "source_changed"
    if scoped_file and state.get("pause"):
        if (not auth or failure.get("account_profile") != (profile or None)
                or (pause_scope == "native") != (failure.get("native_source") is True)
                or failure.get("source_digest") != codex_quota.recovery_source_digest(auth)):
            account, resolution_reason = None, "source_inconsistent"
        if account and not resolution_reason:
            rejected = state.get("rejected_credentials") or {}
            current = codex_quota.credential_digest(auth)
            replacement_available = bool(rejected and current and current not in rejected)
            if pause_scope == "native" and not (current and (rejected or (
                    failure.get("kind") == "unsupported_window" and failure.get("stage") == "quota_parse"
                    and failure.get("account_fingerprint") == quota_refresh.account_fingerprint("codex", account)))):
                account, resolution_reason = None, "source_inconsistent"
    auth = auth or accounts.CODEX_AUTH
    home = auth.parent
    source = "default" if home == Path.home() / ".codex" else "configured"
    if (home.parent / "profile.json").is_file() and home.name == "codex":
        source = "managed"
    managed_monitor = (source == "managed" and is_monitor_recovery(profile, pause_scope)
                       and home.parent == exporter.ROOT / "state/codex-accounts" / profile[8:])
    selection = "account" if managed_monitor else "profile" if profile else "native"
    if incident:
        if pause_scope and selection != pause_scope:
            raise ValueError("原账号来源无法核实。")
        observed = _incident_status(exporter.ROOT, shared, state, account, auth, profile, selection,
                                    pause_scope, resolution_reason)
        if pause_scope == "account" and observed["pause"]:
            observed["pause"].update(_incident_quota_binding(record, state))
        return observed
    if managed_monitor:
        from agent_monitor.accounts import codex_accounts
        reader = codex_accounts.manager if codex_accounts.manager.root == home.parent.parent else codex_accounts.Manager(home.parent.parent)
        try:
            record = reader.current_record(home.parent)
            # Older releases tagged a failed message as a quota read. Bind the
            # retained sending failure to this pause before projecting its stage.
            pause = state.get("pause") or {}
            source_event = pause.get("source") or {}
            operation = record.get("operation") or {}
            if (pause.get("reason") == "operationFailed" and failure.get("stage") == "quota_read"
                    and source_event.get("action") == "send" and source_event.get("profile_id") == record["id"]
                    and operation.get("id") and source_event.get("operation_id") == operation["id"]
                    and (operation.get("failure") or {}).get("stage") == "sending"
                    and operation.get("message_status") == "failed" and operation.get("quota_status") == "not_read"):
                failure = {**failure, "stage": "sending"}
                state = {**state, "pause": {**pause, "failure": failure}}
            if (record.get("operation") or {}).get("stage") == "interrupted":
                state = codex_accounts.local_commit_state(record, state)
                if (pause_scope and (shared.get("active") or {}).get("recovery_profile") == record["id"]
                        and codex_accounts.shared_request_phase(reader.controls, shared) == "finished"):
                    shared = {k: v for k, v in shared.items() if k != "active"}
        except (OSError, ValueError, codex_accounts.ActionError):
            pass
    from agent_monitor.accounts import account_holds
    blocked_reason = account_holds.blocked(exporter.ROOT / "state", account.account_id, account.label, auth_path=auth,
        probe_pause_id=(state.get("pause") or {}).get("id") if pause_scope else None) if account else None
    if managed_monitor and record is None:
        blocked_reason = "未能核验原账号的操作记录，请由维护者检查并恢复本机状态目录。"
    # This transaction publishes a previously bound, current observation and calls no provider.
    local_commit = (codex_quota.local_commit_context(record, state) if record and not blocked_reason
                    and (not pause_scope or not shared.get("active")) else None)
    review = account_holds.login_pause_review(record, state, shared) if record and pause_scope == "account" else None
    permit = None
    if review and account and not blocked_reason:
        from agent_monitor.accounts import browser_permit
        permit = browser_permit.eligible(record, state, shared, auth, reader.controls)
    if pause_scope and (shared.get("pause") or shared.get("active")) and not permit:
        blocked_reason = "本机共享通道仍有暂停或在办操作，请先核对共享保护。"
    auth_recovery_available = False
    source_digest = None
    login_recovery = None
    credential_recovery = None
    login_transport_evidence = None
    last_refusal = None
    finished_request = None
    if local_commit:
        op = record["operation"]
        local_commit["quota_operation_id"] = op["recovery"]["operation_id"]
        local_commit["reading_observed_at"] = op["candidate_quota"]["observed_at"]
        local_commit["mode"] = "verify_login" if op["recovery"].get("mode") == "verify_login" else "reauthorize"
        if pause_scope == "account":
            local_commit["pause_scope"] = "account"
    from agent_monitor.quota import codex_quota
    if record:
        from agent_monitor.quota.codex_quota import authentication_quota_failure
        try:
            from agent_monitor import hub_config
            if account and not blocked_reason and hub_config.is_hub():
                login_recovery = codex_quota.reauthorization_context(record, state)
                if pause_scope == "account" and codex_quota.managed_quota_replacement(record, state, auth):
                    replacement_available = True
                    login_recovery = None
                if not login_recovery and pause_scope == "account" and (record.get("operation") or {}).get("login_only"):
                    login_recovery = (dict(permit["binding"]) if permit else
                        codex_quota.interrupted_login_binding(record, state, shared, auth))
                    if login_recovery:
                        login_transport_evidence = codex_quota.device_poll_transport_evidence(record["operation"])
                    else:
                        credential_recovery = codex_quota.saved_login_binding(record, state, shared, auth)
                        replacement_available = bool(credential_recovery)
                if pause_scope == "account":
                    for binding in (login_recovery, credential_recovery, local_commit):
                        if binding:
                            binding["pause_scope"] = "account"
            operation = record.get("operation") or {}
            if operation.get("stage") in {"failed", "interrupted", "cancelled", "succeeded"}:
                finished_request = (operation.get("recovery") or {}).get("request_id")
            refusal = record.get("last_recovery_refusal")
            if (isinstance(refusal, dict) and operation.get("id") and (state.get("pause") or {}).get("id")
                    and refusal.get("operation_id") == operation["id"] and refusal.get("pause_id") == state["pause"]["id"]):
                last_refusal = refusal
            if pause_scope == "account" and account and shared.get("pause") and operation.get("login_only") and operation.get("id"):
                login_source = {"action": "login", "profile_id": profile[8:], "operation_id": operation["id"]}
                account_pause = state.get("pause") or {}
                if (account_pause.get("source") == shared["pause"].get("source") == login_source
                        and account_pause.get("reason") == shared["pause"].get("reason") == "operationFailed"
                        and operation.get("stage") == "failed"):
                    login_transport_evidence = codex_quota.device_poll_transport_evidence(operation)
            auth_recovery_available = bool(account and not blocked_reason and authentication_quota_failure(failure)
                and record.get("account_id") == account.account_id
                and record.get("email", "").casefold() == (account.label or "").casefold()
                and operation.get("stage") in {"failed", "interrupted"} and operation.get("refresh_only")
                and not operation.get("login_only") and operation.get("message_status") == "not_sent")
        except (OSError, ValueError, AttributeError):
            pass  # A capability cannot be granted from unreadable local state.
    elif (not managed_monitor and account and not blocked_reason and not resolution_reason
            and codex_quota.authentication_quota_failure(failure)
            and failure.get("account_fingerprint") == quota_refresh.account_fingerprint("codex", account)):
        try:
            codex_quota.file_auth_recovery_preflight(auth)
            source_digest = codex_quota.recovery_source_digest(auth)
            auth_recovery_available = True
        except codex_quota.ReadingError:
            pass
    host_identity = generation.self_certified_host_identity()
    context = {}
    if not pause_scope and state.get("pause"):
        from agent_monitor.quota import quota_unavailable
        status = quota_unavailable.transport_status(exporter.ROOT, state["pause"], account, profile, auth)
        if status:
            context["transport_recheck"] = status
    account_state = (account_holds.controls(exporter.ROOT / "state", account.account_id, account.label).read("codex")
                     if account else {})
    if not pause_scope and record and account and not blocked_reason and not resolution_reason:
        try:
            from agent_monitor.accounts import settled_resume
            result = settled_resume.account_quota(shared, account_state, record, account)
            if result:
                context["settled_account_quota"] = result
                if settled_resume.login_interruption(shared, account_state, record, account):
                    if settled_resume.permitted(reader.controls, record, host_identity):
                        context["settled_resume_permitted"] = True
                    automatic = settled_resume.auto_scope(reader.controls, record, host_identity, shared, account_state)
                    if automatic:
                        context["settled_auto_scope"] = automatic
        except (AttributeError, KeyError, TypeError):
            pass  # Incomplete local history cannot identify a completed account check.
    if managed_monitor:
        from agent_monitor.accounts import codex_accounts
        try:
            manager = codex_accounts.manager
            context["network_context"] = manager.recovery_network_context(profile[8:])
            if record and codex_accounts.pre_send_quota_pending(record, state.get("pause")):
                context["send_preflight_pending"] = True
                if record["operation"].get("retry_of"):
                    context["single_retry_pending"] = True
            with manager.guard:
                job = manager.jobs.get(profile[8:]) if manager.root == home.parent.parent else None
                if (job and job.get("browser_staging") and job["login_recovery"]["pause_id"] == (state.get("pause") or {}).get("id")):
                    context["browser_authorizing"] = True
        except (codex_accounts.ActionError, OSError, ValueError):
            context["network_context"] = None
    return diagnostics.protect_saved_errors({**context, **({"finished_recovery_request_id": finished_request} if finished_request else {}),
            **({"last_recovery_refusal": last_refusal} if last_refusal else {}),
            **({"pause_scope": "account", "shared_pause": shared.get("pause")} if pause_scope else {}),
            **({"native_source": True} if pause_scope == "native" else {}),
            "source_host_identity": host_identity,
            "saved_active_observed_at": _saved_reading_evidence(exporter.ROOT, account, profile, include_schedule=False).get("saved_active_observed_at"),
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "pause": state.get("pause"), "active": state.get("active"),
            "account": {"account_id": account.account_id if account else None,
                        "account_label": account.label if account else None,
                        "source": source, "profile": home.parent.name if source == "managed" else None,
                        "auth_recovery_available": auth_recovery_available and not replacement_available,
                        "replacement_credential_available": replacement_available and not blocked_reason,
                        "source_digest": source_digest,
                        "login_recovery": login_recovery,
                        **({"limited_browser_recovery": True} if permit and login_recovery else {}),
                        "credential_recovery": credential_recovery,
                        **({"saving_quota": True} if record and (record.get("operation") or {}).get("stage") == "saving"
                           and record["operation"].get("login_only") and record["operation"].get("candidate_quota") else {}),
                        **({"login_transport_evidence": login_transport_evidence} if login_transport_evidence else {}),
                        "local_commit": local_commit,
                        **({"shared_pause_review": review} if review else {}),
                        "account_quota_pause": account_state.get("pause"),
                        "blocked_reason": blocked_reason,
                        "resolution_reason": resolution_reason,
                        "credential_path": str(auth), "quota_profile": profile or ""},
            "last_quota_retry": state.get("last_quota_retry"),
            "last_recovery": upstream_controls.recovery_receipt(state)})


def read_status(machine, *, profile=None, pause_scope=None, incident=False):
    options = {"profile": profile, "pause_scope": pause_scope} if pause_scope is not None else {}
    if machine.is_self:
        return local_status(**options, **({"incident": True} if incident else {}))
    if getattr(machine, "quota_device_fingerprint", None):
        from agent_monitor.quota import device_recovery
        route, identity, _ = device_recovery.connected(machine)
        if pause_scope is not None:
            validate_selection(profile, pause_scope)
        return diagnostics.protect_saved_errors(
            device_recovery.exchange(route, identity, "incident" if incident else "status", options, 15))
    command = "~/.local/bin/agent-monitor quota-recover --status"
    if incident:
        command += " --incident"
    if pause_scope is not None:
        validate_selection(profile, pause_scope)
        if is_monitor_recovery(profile, pause_scope):
            raise ValueError("Monitor 账号恢复只支持账号所在 Hub 本机。")
        command += " --pause-scope " + pause_scope
        if profile:
            command += " --profile " + shlex.quote(profile)
    from agent_monitor.snapshots import sync
    result = subprocess.run([*sync._SSH_PREFIX, machine.ssh_host, command],
                            capture_output=True, text=True, timeout=15, check=True)
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or not value.get("source_host_identity"):
        raise ValueError("目标机器未返回可核验的状态。")
    return diagnostics.protect_saved_errors(value)


class EgressPreviewError(ValueError):
    """A target machine did not return a bounded route-bridge preview."""


def preview_egress(machine):
    """Preview the provider egress on the machine that owns the account."""
    from agent_monitor.network import account_egress
    if machine.is_self:
        return account_egress.preview()
    from agent_monitor.snapshots import sync
    try:
        result = subprocess.run(
            [*sync._SSH_PREFIX, machine.ssh_host,
             "~/.local/bin/agent-monitor quota-recover --egress-preview"],
            capture_output=True, text=True, timeout=25, check=True,
        )
        value = json.loads(result.stdout)
    except (subprocess.SubprocessError, OSError, ValueError, TypeError) as exc:
        raise EgressPreviewError("目标机器未返回可核验的路由桥出口预览。") from exc
    if (not isinstance(value, dict) or not isinstance(value.get("checked_host"), str)
            or not value["checked_host"] or not isinstance(value.get("targets"), list)
            or len(value["targets"]) != len(account_egress.TARGETS)):
        raise EgressPreviewError("目标机器未返回可核验的路由桥出口预览。")
    return value



def local_recovery(value, *, network_route=None, pinned_endpoint=None):
    from agent_monitor.snapshots import exporter
    from agent_monitor.quota import quota_service
    from agent_monitor.snapshots import generation
    from agent_monitor.quota import quota_refresh
    from agent_monitor.accounts.upstream_controls import Controls
    validate_request(value)
    if value.get("mode") in {"reauthorize", "verify_login"}:
        raise ValueError("重新授权需要账号主机的异步 Web 入口；未发出请求。")
    # Establish the implementation identity before the irreversible provider read.
    commit = exporter.exporter_version()
    route = None
    admitted_probe = {}
    selected_controls = Controls(exporter.ROOT / "state/upstream_controls")
    if value.get("pause_scope"):
        from agent_monitor.accounts import account_holds
        from agent_monitor import hub_config
        if is_monitor_recovery(value["profile"], value.get("pause_scope")) and not hub_config.is_hub():
            raise ValueError("Monitor 账号恢复只支持账号所在 Hub。")
        selected_controls = account_holds.controls(exporter.ROOT / "state", value["account_id"], value["account_label"])
    try:
        # Scope observations without choosing a different endpoint or proxy policy.
        if pinned_endpoint:
            route = pinned_endpoint
        elif network_route:
            from agent_monitor.network import client_network
            try:
                network_route.require()
            except client_network.NetworkError as exc:
                raise quota_refresh.AdmissionRefused(str(exc), exc.reason or "device_disconnected",
                    status=exc.status, retry_after_seconds=exc.retry_after_seconds) from exc
            with network_policy.using_route(network_route.endpoint):
                route = network_policy.child_environment(os.environ, scope=uuid.uuid4().hex)[network_policy.INTERNAL]
        else:
            route = network_policy.child_environment(os.environ, scope=uuid.uuid4().hex)[network_policy.INTERNAL]
        with network_policy.using_route(route):
            options = {"renew_auth": True} if value.get("mode") == "renew_auth" else {}
            if network_route:
                options["network_route"] = network_route
            if network_route and value.get("operation_id"):
                options["confirmed_operation_id"] = value["operation_id"]
            if "source_digest" in value:
                options["source_digest"] = value["source_digest"]
            if value.get("pause_scope"):
                options["pause_scope"] = value["pause_scope"]
            block = quota_service.recover_codex_quota(value["account_label"], value["pause_id"], expected_id=value["account_id"], root=exporter.ROOT, admitted_probe=admitted_probe, profile=value.get("profile"), **options)
    except quota_refresh.AdmissionRefused:
        raise  # Preserve the in-process owner's refusal. Worker JSON cannot create one.
    except (quota_refresh.RefreshError, OSError, RuntimeError) as exc:
        pause = selected_controls.read("codex").get("pause")
        receipt = {"ok": False, "error": "恢复未完成，暂停保留；请查看诊断后再决定下一步。",
                "failure": diagnostics.failure_details(exc), "pause_id": (pause or {}).get("id")}
    else:
        receipt = {"ok": True, "block": block, "source_host_identity": generation.self_certified_host_identity(),
                   "exporter_commit": commit}
    # Loopback bridge evidence only; unavailable observations do not replay or
    # change the provider outcome. Empty events do not establish no request.
    receipt["network"] = diagnostics.safe_network(network_policy.observations(route))
    from agent_monitor.quota.codex_quota import safe_auth_recovery
    auth_recovery = safe_auth_recovery(admitted_probe.get("authentication_recovery"))
    if auth_recovery:
        receipt["authentication_recovery"] = auth_recovery
    historical = {"ok": receipt["ok"], "request": dict(value),
                  "observed_at": datetime.now(timezone.utc).isoformat(),
                  "pause_id": receipt.get("pause_id"),
                  "failure": diagnostics.safe_failure(receipt.get("failure")), "network": receipt["network"]}
    if network_route:
        context = {"device": {"id": network_route.id, "label": network_route.label},
                   "preview": network_route.approval_context}
        receipt["network_context"] = context
        historical["network_context"] = context
    if auth_recovery:
        historical["authentication_recovery"] = auth_recovery
    if admitted_probe.get("id"):
        try:
            selected_controls.record_recovery(historical, attempt_id=admitted_probe["id"], block=receipt.get("block"))
        except (OSError, RuntimeError):
            receipt["record_error"] = "本次诊断记录未保存；请保留当前回执，重新读取状态核对，勿重复探测。"
    return receipt


def run(machine, value, *, network_route=None, device_confirmation=None):
    """Configured machine only; uncertain remote outcomes are never retried."""
    from agent_monitor.snapshots import sync
    validate_request(value)
    if machine.name != value["machine"]:
        raise ValueError("目标机器不一致")
    if getattr(machine, "quota_device_fingerprint", None) and not machine.is_self:
        from agent_monitor.quota import device_recovery
        route, identity, _ = device_recovery.connected(machine)
        if not device_confirmation or route is not device_confirmation[0]:
            raise device_recovery.DeviceUnavailable("设备连接已变化，请重新预览出口并确认。")
        return device_recovery.exchange(route, identity, "recover", {"request": value, "ticket": device_confirmation[1]}, 70)
    if device_confirmation:
        raise ValueError("设备登记已变化，请重新确认。")
    if machine.is_self:
        return local_recovery(value, **({"network_route": network_route} if network_route else {}))
    if network_route:
        raise ValueError("配对设备恢复只支持账号所在 Hub 本机。")
    if value.get("pause_scope") == "account" and value["profile"].startswith("monitor-"):
        raise ValueError("Monitor 账号恢复只支持账号所在 Hub 本机。")
    command = "~/.local/bin/agent-monitor quota-recover --request " + shlex.quote(json.dumps(value))
    try:
        result = subprocess.run([*sync._SSH_PREFIX, machine.ssh_host, command],
                                capture_output=True, text=True, timeout=70, check=True)
        receipt = json.loads(result.stdout)
        if not isinstance(receipt, dict) or type(receipt.get("ok")) is not bool:
            raise ValueError("invalid receipt")
        return receipt
    except (subprocess.SubprocessError, OSError, ValueError):
        return {"ok": False, "error": "恢复回执未取得，执行结果未知；请先核对目标机器的暂停记录，勿重复探测。"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--request", help="JSON: machine, account_id, account_label, pause_id; authorizes one probe")
    mode.add_argument("--status", action="store_true", help="Read local state without querying a provider")
    mode.add_argument("--egress-preview", action="store_true", help="Preview this machine's configured route bridge")
    parser.add_argument("--incident", action="store_true", help="With --status read saved incident evidence without reconciliation")
    parser.add_argument("--pause-scope", choices=["account", "profile", "native"], help="Read a managed, discovered or native account pause")
    parser.add_argument("--profile", help="Existing profile name for scoped status")
    args = parser.parse_args()
    if args.incident and not args.status:
        parser.error("--incident requires --status")
    if args.pause_scope == "native":
        if not args.status or args.profile is not None:
            parser.error("native status requires --status without --profile")
        args.profile = ""
    elif (args.profile is not None or args.pause_scope is not None) and not (args.status and args.profile and args.pause_scope):
        parser.error("--profile and --pause-scope require --status and each other")
    try:
        if args.egress_preview:
            from agent_monitor.network import account_egress
            result = account_egress.preview()
        else:
            result = (local_status(profile=args.profile, pause_scope=args.pause_scope, incident=args.incident)
                      if args.status else local_recovery(json.loads(args.request)))
    except (ValueError, RuntimeError, OSError) as exc:
        result = {"ok": False, "error": "恢复未开始或未完成，请核对请求与本机部署。", "failure": diagnostics.failure_details(exc)}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
