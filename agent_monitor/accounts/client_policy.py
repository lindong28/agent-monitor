"""Non-secret receipt fields and admission decisions for managed clients."""

from datetime import datetime, timezone
import hashlib
import json
import math
import re

from agent_monitor.accounts.codex_accounts import ActionError, now
from agent_monitor.accounts.client_store import pause
from agent_monitor.contracts.session import timestamp
from agent_monitor.paths import configuration_path


ACTIONS = ("login", "quota", "send", "launch", "auto", "observe")
SUBJECT = ("account_id", "service", "organization", "workspace", "region")
UNITS = ("percent", "credits", "count", "tokens", "usd")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def printable(value, length=160):
    return isinstance(value, str) and 0 < len(value) <= length and value.isprintable() and bool(value.strip())


def identity(value):
    if not isinstance(value, dict) or not printable(value.get("account_id")):
        return None
    result = {key: value[key] for key in (*SUBJECT, "email") if value.get(key) is not None}
    return result if all(printable(v, 256) for v in result.values()) else None


def subject(value):
    return tuple(value.get(key) for key in SUBJECT) if identity(value) else None


def bind(profile, value, profiles):
    """Changing a login directory's subject must not transfer its history or opt-ins."""
    verified = identity(value)
    if not verified:
        raise ActionError("尚未核实官方账号身份，请在原机核对登录结果。", 409)
    if ((profile["identity"] and subject(profile["identity"]) != subject(verified))
            or (profile.get("region") and verified.get("region") != profile["region"])):
        profile.update(conflict=True, automatic=False, bound=False)
        raise ActionError("登录身份或地区已改变。已暂停当前配置，请核对原账号，未转移历史。", 409)
    if any(p["id"] != profile["id"] and subject(p["identity"]) == subject(verified)
           for p in profiles.values()):
        profile.update(conflict=True, automatic=False, bound=False)
        raise ActionError("同一身份已登记，请使用原账号，避免重复查询或发送。", 409)
    if not profile.get("bound") and profile.get("quota"):
        profile["quota_historical"] = True
    profile.update(identity=verified, bound=True, conflict=False)


def numeric(v):
    return type(v) in (int, float) and 0 <= v < 1e30 and math.isfinite(v)


def windows(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 512:
        return None
    safe = []
    for raw in values:
        if not isinstance(raw, dict) or raw.get("unit") not in UNITS or not printable(raw.get("label")):
            return None
        row = {"label": raw["label"], "unit": raw["unit"], "remaining": None, "reset_at": None}
        for key in ("limit", "remaining"):
            value = raw.get(key)
            if value is not None:
                if not numeric(value) or (raw["unit"] == "percent" and value > 100):
                    return None
                row[key] = value
        if raw.get("model") is not None:
            if not printable(raw["model"]):
                return None
            row["model"] = raw["model"]
        if raw.get("reset_at") is not None:
            row["reset_at"] = timestamp(raw["reset_at"])
            if row["reset_at"] is None:
                return None
        if raw.get("applicable") is False:
            row["applicable"] = False
        safe.append(row)
    return safe


def native_receipt_identity(agent, profile):
    """Bind a single operation to a checked subject. Never turn it into a managed login."""
    from agent_monitor.accounts import agy_native, grok_observe
    if agent == "grok" and grok_observe.slot(profile):
        plan = grok_observe.reading(profile.get("native_plan"))
        if plan:
            return identity(plan["observed_identity"])
    if agent == "agy" and agy_native.slot(profile):
        quota = agy_native.reading(profile.get("quota"))
        if quota:
            email = quota["observed_email"].casefold()
            return identity(dict(account_id=email, email=email))


def native_confirmed(p):
    last = p.get("last", {})
    return (last.get("quota", {}).get("status") == "completed"
            or (last.get("login", {}).get("status") == "completed" and last["login"].get("identity")
                and not p.get("quota_historical")))


def exhausted(profile):
    for window in (profile.get("native_plan") or profile.get("quota") or {}).get("windows", ()):
        if window.get("applicable") is False or window.get("remaining") != 0:
            continue
        if window.get("model") and profile["model"] and window["model"] != profile["model"]:
            continue
        reset = timestamp(window.get("reset_at"))
        if not reset or datetime.fromisoformat(reset) > datetime.now(timezone.utc):
            return True
    return False


def mapping(agent, origins):
    """Require an operator-established rule for automatic queries, independent of Web consent."""
    try:
        path = configuration_path("client-egress")
        if not path.name.endswith(".local.json"):
            return None
        value = json.loads(path.read_text(encoding="utf-8"))[agent]
        result = {origin: value[origin] for origin in origins}
        if result and all(v in ("https://chatgpt.com", "https://auth.openai.com") for v in result.values()):
            return result
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def restrictions(state, p, runtime):
    if p["disabled"]:
        return dict.fromkeys(ACTIONS, "账号已停用，历史记录仍保留。")
    if state.get("pause") or p.get("hold"):
        return dict.fromkeys(ACTIONS, (state["pause"] or p["hold"])["reason"])
    if not runtime.installed:
        return dict.fromkeys(ACTIONS, "账号所属机未找到官方客户端。安装后再更新。")
    reasons = {}
    shared = getattr(runtime, "shared_quota", lambda p: False)(p)
    for action in ("login", "quota", "send", "launch"):
        problem = runtime.unavailable(action, p)
        if (not problem and action not in ("login", "launch") and not p.get("bound")
                and not (action in ("quota", "send") and shared)):
            problem = "请先核实已登录账号，再执行本次操作。"
        if not problem and action == "send" and exhausted(p):
            problem = "当前额度已用尽。恢复后请先刷新配额。"
        if not problem and action == "send" and p.get("last", {}).get("send", {}).get("status") == "unknown":
            problem = "上次发送结果未知，可能已消耗额度。请核实原回执，不要重发。"
        if not problem and p["conflict"] and action != "login":
            problem = "该配置的身份有冲突，请先恢复原身份。"
        if not problem and action == "launch" and p["managed"] and not p.get("bound"):
            problem = "请先在此账号完成登录和身份核实。"
        if problem:
            reasons[action] = problem
    if state.get("agent_id") == "grok" and p["id"] == "native":
        problem = runtime.unavailable("observe", p)
        if problem:
            reasons["observe"] = problem
    if "quota" in reasons:
        reasons["auto"] = reasons["quota"]
    elif shared and (not (p.get("quota") or p.get("native_plan")) or p.get("quota_historical")
                     or not native_confirmed(p)
                     or not runtime.shared_read_current(p)):
        reasons["auto"] = "请先手动刷新，核对共享登录与额度。"
    elif not runtime.representatives(p):
        reasons["auto"] = "原机尚未核实该服务与探测目标的出口关系，仍可单独确认后手动刷新。"
    return reasons


def result_fields(result):
    # Never copy client output, URLs, stderr or an arbitrary IdP payload to disk.
    fields = {}
    for key in ("session_id", "request_id"):
        value = result.get(key)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
            fields[key] = value
    attempts = result.get("attempts")
    if type(attempts) is int and attempts >= 0:
        fields["attempts"] = attempts
    if isinstance(result.get("usage"), dict):
        fields["usage"] = {k: v for k, v in result["usage"].items() if numeric(v) and k in (
            "input_tokens", "output_tokens", "total_tokens", "cache_read_tokens",
            "cache_read_input_tokens", "cache_creation_input_tokens", "thinking_tokens", "reasoning_tokens")}
    return fields


def finish(state, p, op, result, label):
    """Keep a previous good quota reading across transport/parse failures."""
    status = result.get("status")
    status = status if status in ("completed", "not_sent", "failed", "cancelled") else "unknown"
    reason = result.get("reason")
    reason = reason if printable(reason, 512) else ""
    scope = result.get("scope")
    action = op["action"]
    native = (p["id"] == "native" and action in ("quota", "send", "login") and (state["agent_id"] == "agy"
              or (state["agent_id"] == "grok" and not p.get("bound") and not p.get("identity"))))
    if native:
        from agent_monitor.accounts import agy_native, grok_observe
        reader = agy_native if state["agent_id"] == "agy" else grok_observe
        if result.get("revoke"):
            reader.revoke(p, reason)
        if result.get("reconnect"):
            # An independent query can discover a switch before the terminal.
            # Releasing the hold alone must not revalidate the old observation.
            p["native_reconnect_after"] = datetime.now(timezone.utc).isoformat()
        if (action == "quota" or (action == "login" and op["status"] == "running")) and (p.get("quota") or p.get("native_plan")):
            p["quota_historical"] = True
    if status == "completed":
        try:
            if native and action == "send":
                if (not op.get("identity") or op["identity"] != native_receipt_identity(state["agent_id"], p)
                        or op.get("phase") != "dispatch" or not result_fields(result).get("session_id")):
                    raise ActionError("试发回执与原账号或会话不符。请核对原操作，勿重发。")
            elif native:
                value = reader.reading(result.get("native_quota"))
                if (not value or not reader.slot(p) or result.get("identity") is not None
                        or not result.get("native_epoch")):
                    raise ActionError("未取得本次原生登录的额度。")
                if action == "login":
                    from agent_monitor.accounts import native_login
                    actual = (grok_observe.subject(value["observed_identity"]) if reader is grok_observe
                              else value["observed_email"].casefold())
                    if (not actual or actual != native_login.target(state["agent_id"], p)
                            or op.get("phase") != "dispatch"):
                        raise ActionError("未核实原账号。请核对原机登录，未转移额度或自动查询。")
                    p["automatic"] = False
                    p.pop("enrollment", None)
                # A manual refresh can beat the scheduler to a login
                # change. Never transfer an earlier opt-in to this epoch.
                if p.get("automatic") and p.get("native_epoch") != result["native_epoch"]:
                    reader.revoke(p, reader.MISMATCH)
                # Older versions can display the native Grok observation but
                # must never match a new allowance to another login on rollback.
                p["native_plan" if reader is grok_observe else "quota"] = value
                if action == "login":
                    op["identity"] = native_receipt_identity(state["agent_id"], p)
                p.update(quota_historical=False, native_epoch=result["native_epoch"])
                p.pop("native_reconnect_after", None)
                p.pop("automatic_notice", None)
            elif action == "login" or result.get("identity") is not None:
                bind(p, result.get("identity"), state["profiles"])
                op["identity"] = p["identity"]
                if state["agent_id"] == "kimi" and action in ("login", "quota") and result.get("verified_context"):
                    from agent_monitor.accounts import kimi_binding
                    kimi_binding.confirm(p, state["owner"], result["verified_context"], now())
            if action == "quota" and not native:
                rows = windows(result.get("windows"))
                if not rows:
                    raise ActionError("未取得可验证的额度窗口，保留上次读数。")
                p["quota"] = {"windows": rows, "observed_at": now(), "source": label}
                p["quota_historical"] = False
            scope = "none"
        except ActionError as exc:
            status, reason, scope = ("unknown" if action in ("send", "login") else "failed"), str(exc), "account"
    if status == "unknown":
        reason = reason or "终态不明，请先核对原操作，不要重复提交。"
        if scope != "account":
            scope = "shared"
    if status != "completed" and action == "login" and op["status"] == "running":
        p.update(bound=False, automatic=False)
        p.pop("verification", None)
    op.update(result_fields(result))
    op.update(status=status, updated_at=now(), reason=reason)
    if scope == "shared":
        state["pause"] = state["pause"] or pause(op)
    if scope == "account" or (status == "unknown" and action in {"login", "send"}):
        p["hold"] = p["hold"] or pause(op, p)
    return scope
