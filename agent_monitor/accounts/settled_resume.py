"""Local evidence, permissions and settlement of one proven machine hold."""
import json
import math
import re
import subprocess
import threading
import time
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
    extra = quota_applicability.additional_windows(reading)
    return {"shared_pause_id": pause["id"], **({"additional_windows": extra} if extra else {}),
            **{key: reading.get(key) for key in (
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
            "observed_at", "five_hour_used_pct", "five_hour_resets_at", "seven_day_used_pct", "seven_day_resets_at", "additional_windows")):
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


def _directory(controls, profile):
    if not isinstance(profile, str) or str(uuid.UUID(profile)) != profile:
        raise ValueError("请指定原账号卡片的 --profile-id。")
    registry = controls.root.parent / "codex-accounts"
    directory = registry / profile
    path = directory / "profile.json"
    if registry.is_symlink() or directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("未找到本机的原账号卡片。")
    return directory


def _record(directory):
    record = json.loads((directory / "profile.json").read_text())
    if record.get("id") != directory.name:
        raise ValueError("原账号身份已变化。")
    return record


def _release(controls, directory, record, pause_id, *, automatic_scope=None, hub_name=None):
    """Caller holds permission and profile locks. Serialize the final decision with admission."""
    local = account_holds.controls(controls.root.parent, record["account_id"], record["email"])
    cancelled = threading.Event()
    with controls._lock("codex", cancelled, 0), local._lock("codex", cancelled, 0):
        shared, account_state = controls.read("codex"), local.read("codex")
        if (shared.get("pause") or {}).get("id") != pause_id:
            raise Paused("这笔机器暂停已经变化，未解除当前暂停。")
        path = directory / "codex/auth.json"
        if path.parent.is_symlink() or path.is_symlink():
            raise Paused("本机账号凭据的归属无法核实，暂停保留。")
        account = codex_quota.check_identity(path, record["account_id"], record["email"])
        if (account_holds.blocked(controls.root.parent, record["account_id"], record["email"], auth_path=path)
                or not account_quota(shared, account_state, record, account)
                or not login_interruption(shared, account_state, record, account)):
            raise Paused("未能核实原中断的复验结果或通道仍有风险，暂停保留。")
        if automatic_scope:
            codex_quota.identity_credential_digest(path, record["account_id"], record["email"])
            if not _auto_incident(shared, account_state, record, hub_name):
                raise Paused("本笔共享通道的设备、出口或其他检查记录未能核实，暂停保留。")
            shared["last_auto_settlement"] = {"pause_id": pause_id, "profile_id": record["id"],
                "operation_id": record["operation"]["id"], "scope": automatic_scope, "at": time.time()}
        controls.acknowledge_locked("codex", shared)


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
        directory = _directory(controls, profile)
        with codex_accounts.lock_file(directory / ".lock"):
            record = _record(directory)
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
            _release(controls, directory, record, pause_id)
            return "已按此账号的许可解除同笔机器暂停；未发起上游请求。"


def _auto_incident(shared, local, record, hub_name):
    from agent_monitor.accounts.browser_permit import egress
    pause = shared["pause"]
    last = shared.get("last_recovery") or {}
    if (pause.get("replacement_attempt") or pause["id"] in (
            last.get("pause_id"), (last.get("request") or {}).get("pause_id"), (last.get("original_pause") or {}).get("id"))):
        return False
    operation = record["operation"]
    original = operation["recovery"]["original_operation"]
    failed = operation["recovery"]["interrupted_login"]
    success = local["last_recovery"]
    if (success["request"].get("machine") != hub_name or original.get("id") != operation["id"]
            or original.get("refresh_only") is not True or original.get("login_only") is not False
            or original.get("message_status") != "not_sent"):
        return False
    contexts = []
    for source, operation_id in ((original, operation["id"]), (failed, failed["id"]),
                                 (success, operation["reauthorization_operation_id"])):
        context = source.get("network_context") or {}
        if context.get("operation_id") != operation_id or not (context.get("device") or {}).get("id"):
            return False
        contexts.append(context)
    observed = egress(contexts[-1].get("preview"))
    device = contexts[-1]["device"]
    fingerprint = device.get("recovery_device_fingerprint")
    if not observed or not device.get("label") or not re.fullmatch("[a-f0-9]{64}", fingerprint or ""):
        return False
    # Under this same still-active hold the account probe accepted only the registered
    # device. Earlier pairing IDs can rotate; older previews predate fingerprints.
    return all(egress(context.get("preview")) == observed
               and context["device"].get("label") == device["label"]
               and context["device"].get("recovery_device_fingerprint", fingerprint) == fingerprint
               for context in contexts[:-1])


def _hub(controls, host=None):
    from agent_monitor import hub_config
    from agent_monitor.snapshots.generation import self_certified_host_identity
    state = controls.root.parent.resolve(strict=True)
    name = hub_config.local_machine()
    if (not name or name != hub_config.configuration()["hub"] or controls.root.name != "upstream_controls"
            or controls.root.is_symlink() or state != hub_config.MACHINE_PATH.parent.resolve(strict=True)):
        raise ValueError("只有管理这些账号的本地 Hub 可以设置或使用自动许可。")
    physical = host or self_certified_host_identity()
    if not physical:
        raise ValueError("本机身份无法核实。")
    info = state.stat()
    return {"name": name, "host": physical,
            "state": str(state), "device": info.st_dev, "inode": info.st_ino}


def _scope(grant, hub, record):
    if not isinstance(grant, dict) or grant.get("hub") != hub:
        return None
    if grant == {"hub": hub, "scope": "managed_accounts"}:
        return "managed_accounts"
    if grant == {"hub": hub, "scope": "single_account", "profile_id": record["id"],
                 "account": _binding(record, hub["host"])}:
        return "single_account"
    return None


def auto_operator(controls, action, profile, managed):
    from agent_monitor.accounts import codex_accounts
    allow = action == "allow-auto-settled-resume"
    if (allow and bool(profile) == managed) or (not allow and (profile or managed)):
        raise ValueError("启用时请选择 --managed-accounts 或 --profile-id UUID。查询和撤销针对本管理端的当前许可。")
    authority = _settings(controls)
    hub = _hub(controls)
    with authority._lock("codex", threading.Event(), 0):
        settings = authority.read("codex")
        if settings.get("pause"):
            raise Paused("许可记录无法读取，请先修复本机许可文件。")
        if action == "revoke-auto-settled-resume":
            settings.pop("automatic", None)
            authority._save("codex", settings)
            return "已关闭本管理端的自动解除许可。"
        if allow:
            grant = {"hub": hub, "scope": "managed_accounts"}
            if profile:
                directory = _directory(controls, profile)
                with codex_accounts.lock_file(directory / ".lock"):
                    grant.update(scope="single_account", profile_id=profile,
                                 account=_binding(_record(directory), hub["host"]))
            settings["automatic"] = grant
            authority._save("codex", settings)
        grant = settings.get("automatic") or {}
        if isinstance(grant, dict) and grant.get("hub") == hub:
            if grant == {"hub": hub, "scope": "managed_accounts"}:
                return "已启用自动解除，范围为此管理端当前及今后新增的全部受管 Codex 账号。每笔由采集任务核实后在本机解除。"
            if grant.get("scope") == "single_account":
                directory = _directory(controls, grant.get("profile_id"))
                if _scope(grant, hub, _record(directory)):
                    return f"已启用自动解除，仅限此管理端的账号 {directory.name}。每笔由采集任务核实后在本机解除。"
        return "本管理端没有生效的自动解除许可。"


def auto_scope(controls, record, host, shared, local):
    """Read-only status for the source account's card."""
    settings = _settings(controls).read("codex")
    if settings.get("automatic") and not settings.get("pause"):
        try:
            directory = _directory(controls, record["id"])
            hub = _hub(controls, host)
            if _auto_incident(shared, local, record, hub["name"]):
                return _scope(settings["automatic"], hub, _record(directory))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError):
            return None
    return None


def settle_scheduled(controls):
    """Check one retained event before the normal collector decides which queries are due."""
    authority = _settings(controls)
    initial = authority.read("codex")
    if not initial.get("automatic") or initial.get("pause"):
        return False
    from agent_monitor.accounts import codex_accounts
    try:
        held = controls.read("codex")
        pause = held.get("pause") or {}
        if held.get("active") or pause.get("reason") != "operationFailed" or not pause.get("probe_attempt"):
            return False
        profile = (pause.get("source") or {}).get("profile_id")
        with authority._lock("codex", threading.Event(), 0):
            settings = authority.read("codex")
            if settings.get("pause") or not settings.get("automatic"):
                return False
            hub = _hub(controls)
            directory = _directory(controls, profile)
            with codex_accounts.lock_file(directory / ".lock"):
                record = _record(directory)
                scope = _scope(settings["automatic"], hub, record)
                if not scope:
                    return False
                if (record.get("operation") or {}).get("candidate_quota"):
                    # Publication can commit before the final profile rename. Use the same
                    # matching durable commit marker as the account card, under its lock.
                    record = codex_accounts.Manager(directory.parent).read(directory, profile_locked=True)
                _release(controls, directory, record, pause["id"], automatic_scope=scope, hub_name=hub["name"])
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError, codex_accounts.ActionError):
        # Unverifiable evidence and busy locks leave the hold for the next collection.
        return False
