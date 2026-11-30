"""Account quota evidence and local operator permission to release a matching machine hold."""
import json
import math
import re
import threading
import uuid

from agent_monitor.accounts import account_holds
from agent_monitor.accounts.upstream_controls import Controls, Paused
from agent_monitor.quota import codex_quota, quota_applicability, quota_refresh


def account_quota(shared, local, record, account):
    """Project the committed account result belonging to this still-held machine incident."""
    profile = "monitor-" + record["id"]
    pause = shared.get("pause") or {}
    if (shared.get("active") or local.get("pause") or local.get("active")
            or pause.get("reason") != "operationFailed" or not (pause.get("probe_attempt") or {}).get("id")):
        return None
    previous = local.get("last_pause") or {}
    if (not re.fullmatch(r"[a-f0-9]{32}", pause.get("id") or "") or previous.get("shared_pause_id") != pause["id"]
            or not previous.get("id") or not (previous.get("probe_attempt") or {}).get("id")):
        return None
    op = record.get("operation") or {}
    recovery = op.get("recovery") or {}
    interrupted = (recovery.get("interrupted_login") or {}).get("id")
    expected_source = {"action": "login", "profile_id": record["id"], "operation_id": interrupted}
    if (not interrupted
            or pause.get("source") != expected_source or previous.get("source") != expected_source
            or op.get("stage") != "succeeded" or op.get("quota_status") != "observed"
            or op.get("recovery_pause_id") != previous["id"] or not op.get("id")):
        return None
    receipt = local.get("last_recovery") or {}
    request = receipt.get("request") or {}
    if (receipt.get("ok") is not True or (receipt.get("authentication_recovery") or {}).get("outcome") != "quota_confirmed"
            or request.get("pause_scope") != "account" or request.get("mode") != "reauthorize"
            or request.get("profile") != profile or recovery.get("operation_id") != op["id"]
            or recovery.get("pause_id") != previous["id"]
            or recovery.get("account_id") != account.account_id or recovery.get("account_label") != account.label.casefold()
            or request.get("pause_id") != previous["id"] or request.get("operation_id") != op["id"]
            or request.get("account_id") != record.get("account_id") or record.get("account_id") != account.account_id
            or str(request.get("account_label", "")).casefold() != account.label.casefold()
            or str(record.get("email", "")).casefold() != account.label.casefold()):
        return None
    reading = op.get("after") or {}
    login_id = op.get("reauthorization_operation_id")
    marker = (local.get("profile_commits") or {}).get(record["id"]) or {}
    observed = quota_applicability.timestamp(reading.get("observed_at"))
    if (not login_id or receipt.get("reauthorization_operation_id") != login_id or observed is None
            or not quota_applicability.current_window(reading, observed)
            or marker.get("id") != login_id or marker.get("operation_id") != op["id"]
            or marker.get("pause_id") != previous["id"] or marker.get("observed_at") != reading["observed_at"]):
        return None
    return {"shared_pause_id": pause["id"], **{key: reading.get(key) for key in (
        "observed_at", "five_hour_used_pct", "seven_day_used_pct")}}


def login_interruption(shared, local, record, account):
    """Only the evidenced pre-quota device polling interruption authorized by the operator."""
    interrupted = record["operation"]["recovery"]["interrupted_login"]
    facts = interrupted.get("diagnostics") or {}
    if (record.get("disabled") or record.get("restrictions")
            or interrupted.get("stage") != "failed" or interrupted.get("login_only") is not True
            or interrupted.get("refresh_only") is not False or interrupted.get("message_status") != "not_sent"
            or interrupted.get("quota_status") != "not_read" or interrupted.get("candidate_quota")
            or interrupted.get("failure") != {"stage": "login", "category": "unknown"}
            or facts.get("rpc_failure") or facts.get("rpc_error_reason")
            or codex_quota.device_poll_transport_evidence(interrupted) != "confirmed_generation_changed"):
        return False
    reading = record["operation"]["after"]
    saved = record.get("last_quota") or {}
    if any(saved.get(key) != reading.get(key) for key in (
            "observed_at", "five_hour_used_pct", "five_hour_resets_at", "seven_day_used_pct", "seven_day_resets_at")):
        return False
    observed = quota_applicability.timestamp(reading["observed_at"])
    for pause in (shared["pause"], local["last_pause"]):
        attempt_at = pause["probe_attempt"].get("at")
        if type(attempt_at) not in (float, int) or not math.isfinite(attempt_at) or not 0 < attempt_at <= observed:
            return False
        failure = pause.get("failure") or {}
        if (pause.get("reason") != "operationFailed" or failure.get("stage") != "device_login"
                or failure.get("kind") != "invalid_result" or failure.get("http_status") or failure.get("upstream_code")
                or failure.get("account_profile") != "monitor-" + record["id"]
                or failure.get("account_fingerprint") != quota_refresh.account_fingerprint("codex", account)):
            return False
    return True


def _binding(record, host):
    if not host or not record.get("id") or not record.get("account_id") or not record.get("email"):
        raise ValueError("无法核实本机和原账号身份。")
    return {"host_identity": host, "account_id": record["account_id"], "email": record["email"].casefold()}


def _settings(controls):
    return Controls(controls.root / "settled-resume")


def permitted(controls, record, host):
    state = _settings(controls).read("codex")
    grants = state.get("profiles")
    return isinstance(grants, dict) and not state.get("pause") and grants.get(record["id"]) == _binding(record, host)


def operator(controls, action, profile, pause_id):
    from agent_monitor.accounts import codex_accounts
    from agent_monitor.snapshots.generation import self_certified_host_identity
    if not profile or str(uuid.UUID(profile)) != profile:
        raise ValueError("请指定原账号卡片的 --profile-id。")
    if (action == "resume-settled") != bool(pause_id):
        raise ValueError("仅 resume-settled 需要指定 --pause-id。")
    authority = _settings(controls)
    cancelled = threading.Event()
    with authority._lock("codex", cancelled, 0):
        settings = authority.read("codex")
        grants = settings.setdefault("profiles", {})
        if settings.get("pause") or not isinstance(grants, dict):
            raise Paused("许可记录无法读取，请先修复本机许可文件。")
        if action == "revoke-settled-resume":
            grants.pop(profile, None)
            authority._save("codex", settings)
            return "已撤销此账号复验后解除机器暂停的许可。"
        directory = controls.root.parent / "codex-accounts" / profile
        if directory.is_symlink() or not (directory / "profile.json").is_file():
            raise ValueError("未找到原账号卡片。")
        with codex_accounts.lock_file(directory / ".lock"):
            record = json.loads((directory / "profile.json").read_text())
            if record.get("id") != profile:
                raise ValueError("原账号身份已变化。")
            binding = _binding(record, self_certified_host_identity())
            if action == "allow-settled-resume":
                grants[profile] = binding
                authority._save("codex", settings)
                return "已启用此账号复验后解除本机同类暂停的许可。"
            allowed = grants.get(profile) == binding
            if action == "settled-resume-status":
                return "已启用此账号复验后解除本机同类暂停的许可。" if allowed else "未启用此账号复验后解除本机同类暂停的许可。"
            if action != "resume-settled" or not allowed:
                raise Paused("本机与原账号没有相符的许可，暂停保留。")
            local = account_holds.controls(controls.root.parent, binding["account_id"], binding["email"])
            with controls._lock("codex", cancelled, 0), local._lock("codex", cancelled, 0):
                shared, account_state = controls.read("codex"), local.read("codex")
                if (shared.get("pause") or {}).get("id") != pause_id:
                    raise Paused("这笔机器暂停已经变化，未解除当前暂停。")
                path = directory / "codex/auth.json"
                account = codex_quota.check_identity(path, binding["account_id"], binding["email"])
                if (account_holds.blocked(controls.root.parent, binding["account_id"], binding["email"], auth_path=path)
                        or not account_quota(shared, account_state, record, account)
                        or not login_interruption(shared, account_state, record, account)):
                    raise Paused("未能核实原中断的复验结果或通道仍有风险，暂停保留。")
                controls.acknowledge_locked("codex", shared)
                return "已按此账号的许可解除同笔机器暂停；未发起上游请求。"
