"""Grok Build 1.0.116 and 1.0.122 account adapter; the caller handles execution.

Evidence: bundled user-guide/02-authentication.md (device login),
14-headless-mode.md (JSON result and model retries), 17-sessions.md (usage),
26-config-reference.md (shared daemon), and ``grok usage/login --help``.
Monitor checks credential metadata only. Native login and ACP identity
checks are in native_login and grok_observe. Exit status alone proves neither.
The 1.0.122 guide bounds idle resubmission separately from max_retries.
Neither setting verifies total hosted attempts. Only a confirmed native test can send.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException
import json
import math
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit


PROBE_PREFIX = "am-grok-account-"
PROBE_DIRECTORY = ".monitor-read-account"


def account_probe(project: str | None) -> bool:
    if not project:
        return False
    wd = Path(project)
    return (wd.name == PROBE_DIRECTORY and wd.parent.parent == Path("/private/tmp")
            and wd.parent.name.startswith(PROBE_PREFIX) and len(wd.parent.name) > len(PROBE_PREFIX))


VERSION_OUTPUT = "grok 1.0.116 (d45bc0d81417)"
ORIGINS: dict[str, tuple[str, ...]] = {
    "login": ("https://auth.x.ai",),
    # The issuer is not evidence of the inference or quota service's origin.
    "quota": (),
    "send": (),
}

REGISTRATION_NOTICE = (
    "请在原机使用已有的 Grok 账号。独立登记的名称不能用于登录或试发。"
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
        return "请在原机终端用 grok 登录，再读取当前账号。"
    if action == "login":
        return REGISTRATION_NOTICE
    if action == "launch":
        return None
    return "Grok 不支持此账号操作。"


def command(action: str, home: Path, *, model: str, message: str,
            operation_id: str) -> tuple[str, ...]:
    """Build official CLI arguments without executing or changing state.

    The caller checks unavailable and origins before any execution. Quota argv
    is retained for offline checks. The daemon and origin remain unverified.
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
            if (url.scheme != "https" or not (url.hostname == "auth.x.ai"
                    or (url.hostname == "accounts.x.ai" and url.path == "/oauth2/device"))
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
        value = {"url": urlunsplit(("https", url.hostname, url.path, url.query, ""))}
        if code:
            value["code"] = code[0]
        return value
    return None


def device_challenge(output: str) -> dict | None:
    """Only expose a complete device prompt. OAuth errors can also contain the issuer URL."""
    # The signed CLI writes a separate user code on its own line in both flows.
    lines = [line.strip() for line in output[-8192:].split("\n")[:-1] if line.strip()]
    codes = {line for line in lines if line == line.upper() and _CODE_PATTERN.fullmatch(line)}
    if len(codes) != 1:
        return None
    code = codes.pop()
    prompts = []
    for line in lines:
        if not line.startswith("https://"):
            continue
        value = challenge(line)
        if not value or value["url"] != line or value.get("code", code) != code:
            return None
        url = urlsplit(line)
        if not ((url.hostname == "auth.x.ai" and url.path in ("/device", "/activate", "/device/activate"))
                or (url.hostname == "accounts.x.ai" and url.path == "/oauth2/device" and value.get("code"))):
            return None
        prompts.append(dict(value, code=code))
    return prompts[0] if len(prompts) == 1 else None


def _safe_id(value: object) -> str | None:
    return value if isinstance(value, str) and _ID_PATTERN.fullmatch(value) else None


def _numeric(value: object) -> bool:
    return (type(value) in (int, float) and value >= 0
            and (not isinstance(value, float) or math.isfinite(value)))


@dataclass(frozen=True)
class QuotaSubject:
    """Trusted owner observations, never fields from the usage JSON or a Web request.

    The owner must independently establish the effective team and the daemon
    instance that actually served this query. A chosen team, socket pathname,
    login directory or successful terminal command cannot establish them.
    """

    account_id: str
    team_id: str
    daemon_id: str


@dataclass(frozen=True)
class PlanUsage:
    """Unattributed plan facts, deliberately not an account operation receipt."""

    status: str
    period: str | None = None
    used_percent: Decimal | None = None
    reset_at: str | None = None
    partial_failure: bool = False


_NO_PLAN = {
    "managedByTeam": "额度由团队管理，请在团队中查看。",
    "apiKey": "API 密钥登录没有返回个人套餐额度。",
    "modelEndpoint": "当前模型端点没有返回个人套餐额度。",
    "selfMetered": "当前部署自行计量用量，没有返回个人套餐额度。",
    "noBillingData": "Grok 暂无可报告的套餐用量。",
}
_PERIODS = {"weekly": "每周套餐额度", "monthly": "每月套餐额度", None: "套餐额度（周期未知）"}
_PLAN_FIELDS = {"status", "plan", "period", "usedPercent", "resetsAt", "payAsYouGo", "partialFailure"}
_UTC_TIME = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]+))?(?:[Zz]|\+00:00)")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _invalid_constant(value: str) -> None:
    raise ValueError("not a JSON number")


def _plan_number(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value >= 0


def _valid_billing(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    mode = value.get("mode")
    if mode in ("disabled", "unknown"):
        return len(value) == 1
    if not _plan_number(value.get("usedCents")):
        return False
    if mode == "limited":
        return len(value) == 3 and _plan_number(value.get("limitCents"))
    return mode in ("unlimited", "noPersonalLimit") and len(value) == 2


def _reset_at(value: object) -> str | None:
    if value is None:
        return None
    match = _UTC_TIME.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("expected a UTC reset time")
    # Python 3.10 accepts only 3 or 6 fractional digits.
    micros = (match[2] or "")[:6].ljust(6, "0")
    return datetime.fromisoformat(f"{match[1]}.{micros}+00:00").isoformat()


def parse_plan_usage(returncode: int, stdout: str) -> PlanUsage | None:
    """Read the single plan object from the bundled 17-sessions.md usage contract.

    No free text, billing amounts, session totals or unverified identity fields
    are returned. A non-null partialFailure has no documented per-field mapping.
    """
    if type(returncode) is not int or returncode != 0 or not isinstance(stdout, str) or len(stdout) > 2_000_000:
        return None
    try:
        # Check the documented range and subtract before rounding. Otherwise a
        # value either side of 100 can be mistaken for an exhausted plan.
        payload = json.loads(stdout, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
                             parse_int=Decimal, parse_float=Decimal)
        if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
            return None
        status = payload["status"]
        if status != "ok":
            return PlanUsage(status) if status in _NO_PLAN and len(payload) == 1 else None
        if payload.keys() != _PLAN_FIELDS:
            return None
        plan, period, used = payload["plan"], payload["period"], payload["usedPercent"]
        if plan is not None and not (isinstance(plan, str) and plan.isprintable() and plan.strip()):
            return None
        if period not in ("weekly", "monthly", None):
            return None
        if used is not None and (not _plan_number(used) or used > 100):
            return None
        # Pay-as-you-go is separate from the plan. Never turn cents into a
        # request count, a second plan window or permission to spend.
        partial = payload["partialFailure"] is not None
        if not partial and not _valid_billing(payload["payAsYouGo"]):
            return None
        return PlanUsage(status, period, used, _reset_at(payload["resetsAt"]), partial)
    except (ValueError, DecimalException, RecursionError):
        return None


def _quota_result(returncode: int, stdout: str, expected: QuotaSubject | None,
                  observed: QuotaSubject | None) -> dict:
    unknown = {"status": "unknown", "scope": "shared", "windows": []}
    if (not isinstance(expected, QuotaSubject) or not isinstance(observed, QuotaSubject)
            or not all(_safe_id(v) for v in (expected.account_id, expected.team_id, expected.daemon_id))):
        return dict(unknown, reason=_QUOTA_LIMIT)
    if expected != observed:
        return dict(unknown, reason="本次查询的 Grok 账号、团队或后台服务与预期不符。请在对应终端用 /usage 核对。")
    usage = parse_plan_usage(returncode, stdout)
    if usage is None:
        return dict(unknown, reason="未取得可识别的 Grok 套餐结果。请在对应终端用 /usage 核对。")
    if usage.status != "ok":
        return {"status": "failed", "scope": "none", "reason": _NO_PLAN[usage.status], "windows": []}
    if usage.partial_failure:
        return dict(unknown, scope="account", reason="Grok 只返回了部分用量。请在对应终端用 /usage 核对。")
    if usage.used_percent is None:
        return dict(unknown, scope="account", reason="Grok 未提供套餐已用比例。请在对应终端用 /usage 核对。")
    remaining = float(100 - usage.used_percent)
    if remaining == 0 and usage.used_percent != 100:
        return dict(unknown, scope="account", reason="Grok 剩余额度过小，无法准确展示。请在对应终端用 /usage 核对。")
    # Carry the verified account and effective team to client_policy.finish:
    # the recipient must match even if two concurrent results are swapped.
    who = {"account_id": observed.account_id, "service": "grok", "workspace": observed.team_id}
    return {"status": "completed", "scope": "none", "identity": who, "windows": [{
        "label": _PERIODS[usage.period], "unit": "percent",
        "remaining": remaining, "reset_at": usage.reset_at,
    }]}


def result(action: str, returncode: int, stdout: str, stderr: str, *,
           expected: QuotaSubject | None = None, observed: QuotaSubject | None = None) -> dict:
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
        return _quota_result(returncode, stdout, expected, observed)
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
