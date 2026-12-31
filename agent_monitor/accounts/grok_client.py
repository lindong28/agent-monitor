"""Grok Build 1.0.116 account adapter; execution belongs to the caller.

Evidence: bundled user-guide/02-authentication.md (device login),
14-headless-mode.md (JSON result and model retries), 17-sessions.md (usage),
26-config-reference.md (shared daemon), and ``grok usage/login --help``.
No credential file is read. An exit status does not establish account identity.
The 1.0.122 guide bounds idle resubmission separately from max_retries.
Neither setting verifies total hosted attempts, so test sends stay disabled.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit


VERSION_OUTPUT = "grok 1.0.116 (d45bc0d81417)"
ORIGINS: dict[str, tuple[str, ...]] = {
    "login": ("https://auth.x.ai",),
    # The issuer is not evidence of the inference or quota service's origin.
    "quota": (),
    "send": (),
}

REGISTRATION_NOTICE = (
    "可以登记账号名称。Monitor 尚不能核实 Grok 当前使用的账号和服务，"
    "暂不启动受管登录、额度查询或试发。请在 Grok 交互终端输入 /session-info 核对登录方式和团队，输入 /usage 查看套餐用量。"
)
_SEND_LIMIT = (
    "Grok 等待响应超时后可能重新提交请求。Monitor 尚不能核实服务端总尝试次数，"
    "暂不自动试发。请在该账号的 Grok 终端继续工作。"
)
_QUOTA_LIMIT = (
    "请在 Grok 交互终端输入 /usage 查看套餐用量。独立命令 grok usage 需要支持额度查询的后台服务。"
    "Monitor 尚未核实账号和服务出口，无法同步该读数。"
)
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_CODE_PATTERN = re.compile(r"[A-Za-z0-9]{4,16}(?:-[A-Za-z0-9]{4,16})?\Z")
_URL_PATTERN = re.compile(r"https://[^\s<>\"']+")
_TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "reasoning_tokens", "total_tokens",
)


def identity(home: Path) -> dict | None:
    """No documented non-secret local account-identity record is available.

    In particular, auth.json and the subscription token store are not identity
    metadata APIs. Never decode their tokens or infer identity from the folder.
    """
    return None


def environment(home: Path, *, managed: bool) -> dict[str, str]:
    """Overrides for the caller's clean environment, never a credential copy.

    The caller must remove inherited XAI_API_KEY, GROK_CONFIG, endpoint/auth
    overrides and OTEL settings, and resolve the real executable before changing
    HOME. Native interactive handoff should use GROK_HOME and native_args only,
    retaining the user's normal telemetry/update/retry preferences.
    """
    return {
        "GROK_HOME": str(home),
        "GROK_SHARED_DAEMON": "0",
        "GROK_DISABLE_AUTOUPDATER": "1",
        "GROK_TELEMETRY_ENABLED": "false",
        "GROK_TELEMETRY_TRACE_UPLOAD": "false",
        "GROK_EXTERNAL_OTEL": "0",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "NO_OPEN_BROWSER": "1",
    }


def native_args(home: Path) -> tuple[str, ...]:
    """Keep this account away from another account's shared daemon.

    CLI help documents the daemon socket as PATH.daemon. The owner must choose
    a home short enough for the host's Unix socket path limit.
    """
    return ("--no-leader", "--leader-socket", str(home / "leader.sock"))


def unavailable(action: str, home: Path, *, managed: bool) -> str | None:
    if action == "send":
        return _SEND_LIMIT
    if action == "quota":
        return _QUOTA_LIMIT
    if action == "identity":
        return "Grok 尚无已核实的非秘密账号身份接口；登录后仍需核实实际账号与服务。"
    if action == "login" and not managed:
        return "请从原生 Grok 终端登录。Monitor 目前无法核实当前登录身份。"
    if action == "login":
        return REGISTRATION_NOTICE
    if action == "launch":
        return None
    return "Grok 不支持此账号操作。"


def command(action: str, home: Path, *, model: str, message: str,
            operation_id: str) -> tuple[str, ...]:
    """Build official CLI arguments without executing or changing state.

    The caller checks unavailable and origins before any execution. Quota argv
    is retained for contract completion once its endpoint/schema are verified.
    """
    route = native_args(home)
    if action == "login":
        return (*route, "login", "--device-auth")
    if action == "quota":
        return (*route, "usage", "--json")
    if action == "launch":
        return (*route, *(("--model", model) if model else ()))
    if action == "send":
        raise ValueError(_SEND_LIMIT)
    raise ValueError("Grok 不支持此账号操作。")


def challenge(line: str) -> dict | None:
    """Expose only an official HTTPS device verification link/code.

    This accepts a rolling output buffer. It never returns the rest of a line,
    an OAuth callback, arbitrary query parameters, or another service's URL.
    """
    if not isinstance(line, str):
        return None
    for match in _URL_PATTERN.finditer(line[-8192:]):
        raw = match.group().rstrip(".,);]")
        if len(raw) > 2048 or any(ord(char) < 32 for char in raw):
            continue
        try:
            url = urlsplit(raw)
            if (url.scheme != "https" or url.hostname != "auth.x.ai"
                    or url.username is not None or url.password is not None
                    or url.port not in (None, 443) or url.fragment):
                continue
            # Older Python releases reject an empty string in strict mode.
            query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True) if url.query else {}
        except ValueError:
            continue
        if set(query) - {"user_code"}:
            continue
        code = query.get("user_code", [])
        if code and (len(code) != 1 or not _CODE_PATTERN.fullmatch(code[0])):
            continue
        # Do not turn authorization/callback links into a device challenge.
        if any(part in {"callback", "authorize", "token"}
               for part in url.path.lower().split("/")):
            continue
        value = {"url": urlunsplit(("https", "auth.x.ai", url.path, url.query, ""))}
        if code:
            value["code"] = code[0]
        return value
    return None


def _safe_id(value: object) -> str | None:
    return value if isinstance(value, str) and _ID_PATTERN.fullmatch(value) else None


def _numeric(value: object) -> bool:
    return (type(value) in (int, float) and value >= 0
            and (not isinstance(value, float) or math.isfinite(value)))


def result(action: str, returncode: int, stdout: str, stderr: str) -> dict:
    """Normalize a documented final JSON object, excluding text/thought/errors.

    num_turns is not an attempt count. Provider errors and malformed output do
    not prove that a request was never sent, even with a nonzero exit status.
    Quota success never implies send permission without a supported contract.
    """
    if action == "login":
        return {
            "status": "unknown" if returncode == 0 else "failed",
            "scope": "none" if returncode == 0 else "shared",
            "reason": ("登录命令已结束，实际账号身份仍待核实。" if returncode == 0
                       else "登录命令未正常完成；保留本次操作并核对登录状态后接续。"),
        }
    if action == "quota":
        return {"status": "unknown", "scope": "shared", "reason": _QUOTA_LIMIT,
                "windows": []}
    unknown = {"status": "unknown", "scope": "shared",
               "reason": "未取得可核实的 Grok 发送终态；核对原操作回执，勿自动重发。"}
    if action != "send" or not isinstance(stdout, str) or len(stdout) > 2_000_000:
        return unknown
    try:
        payload = json.loads(stdout)
    except (ValueError, RecursionError):
        return unknown
    if not isinstance(payload, dict):
        return unknown
    request_id = _safe_id(payload.get("requestId"))
    session_id = _safe_id(payload.get("sessionId"))
    if not request_id or not session_id:
        return unknown
    receipt = {**unknown, "request_id": request_id, "session_id": session_id}
    stop = payload.get("stopReason")
    if (returncode == 0 and stop == "end_turn" and not payload.get("error")
            and payload.get("is_error", False) is False
            and payload.get("subtype", "success") == "success"
            and isinstance(payload.get("text"), str) and payload["text"].strip()):
        receipt.update(status="completed", scope="none")
        receipt.pop("reason")
    elif returncode == 0 and isinstance(stop, str) and stop in {"refusal", "max_tokens"}:
        receipt.update(status="failed", scope="account",
                       reason="Grok 已返回拒绝或达到输出上限，测试消息未正常完成。")
    if payload.get("usage_is_incomplete"):
        return receipt
    raw_usage = payload.get("usage")
    if isinstance(raw_usage, dict):
        usage = {key: raw_usage[key] for key in _TOKEN_FIELDS
                 if key in raw_usage and type(raw_usage[key]) is int and raw_usage[key] >= 0}
        if (not payload.get("cost_is_partial") and _numeric(payload.get("total_cost_usd"))):
            usage["cost_usd"] = payload["total_cost_usd"]
        if usage:
            receipt["usage"] = usage
    return receipt
