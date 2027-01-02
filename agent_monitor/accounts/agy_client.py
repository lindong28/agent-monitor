"""Official agy CLI adapter; execution/account ownership belong to the caller.

Sources: antigravity.google/docs/install/, cli/headless/, cli/commands/usage/,
cli/reference/, business/networking/. Quota field names were checked against
agy 1.6.4 printmode.quotaJSON/groupJSON/bucketJSON static type metadata.
HOME and --no-server do not isolate the shared OS keyring.
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from uuid import UUID

# Personal-account endpoints from the official networking guide. Enterprise,
# ADC and custom backends require their own verified route identity.
VERSION_OUTPUT = "1.6.4"
_AUTH_ORIGINS = ("https://accounts.google.com", "https://oauth2.googleapis.com",
                 "https://antigravity.google")
_ACCOUNT_ORIGINS = ("https://cloudcode-pa.googleapis.com",
                    "https://daily-cloudcode-pa.googleapis.com",
                    "https://aicode.googleapis.com")
ORIGINS: dict[str, tuple[str, ...]] = {
    "login": _AUTH_ORIGINS + _ACCOUNT_ORIGINS,
    "quota": ("https://oauth2.googleapis.com",) + _ACCOUNT_ORIGINS,
    "send": ("https://oauth2.googleapis.com",) + _ACCOUNT_ORIGINS,
}
_SHARED_AUTH = (
    "agy 使用本机共享钥匙串，独立 HOME 和 --no-server 不能隔离账号；"
    "暂不能操作受管账号。请继续使用原机原生账号，待官方隔离方式核实后接续。"
)
REGISTRATION_NOTICE = "请在原机使用已有的 agy 账号。独立登记的名称不能用于共享登录。"
_USAGE_KEYS = ("input_tokens", "output_tokens", "thinking_tokens",
               "cache_read_tokens", "total_tokens")


def identity(home: Path) -> dict | None:
    """Never infer identity from a directory or a signed-in boolean."""
    return None


def environment(home: Path, *, managed: bool) -> dict[str, str]:
    """The caller owns HOME; no verified per-account auth override is known."""
    return {}


def native_args(home: Path) -> tuple[str, ...]:
    """Preserve normal native launch preferences."""
    return ()


def unavailable(action: str, home: Path, *, managed: bool) -> str | None:
    if action not in {"login", "quota", "send", "launch"}:
        return "agy 不支持此账号操作。"
    if managed:
        return _SHARED_AUTH
    if action == "login":
        return ("agy 登录会改动本机共享认证，当前无法核对最终账号身份；"
                "请在原机原生 agy 中完成官方登录，保留原有账号。")
    if action == "send":
        return ("agy 的禁工具、内部重试上限和账号身份尚未核实，暂不能自动发送测试消息；"
                "需先核实这些控制，再从原操作接续。")
    return None


def command(action: str, home: Path, *, model: str, message: str,
            operation_id: str) -> tuple[str, ...]:
    """Build documented commands; the caller must enforce unavailable()."""
    if action == "quota":
        return ("--no-server", "usage", "--json")
    if action == "launch":
        return native_args(home)
    # Never log out or replace a shared keyring profile implicitly.
    raise ValueError("该 agy 操作尚不具备自动执行条件")


def challenge(line: str) -> dict | None:
    """Login is a native handoff; no verified CLI challenge schema is known.

    An accounts.google.com URL alone does not identify Antigravity's OAuth
    client. Do not turn arbitrary process text into a trusted login challenge.
    """
    return None


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json(raw: str) -> dict | None:
    if len(raw) > 1_048_576:
        return None
    try:
        value = json.loads(raw, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _label(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        return None
    return value.strip() if all(c.isprintable() for c in value) else None


def _reset(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.isoformat() if parsed.tzinfo is not None else None


def _quota(payload: dict) -> dict:
    # 1.6.7 wraps a built-in command in the same envelope as a model
    # turn. The envelope's usage totals are not the plan allowance.
    if "command" in payload:
        command = payload.get("command")
        valid = (payload.get("status") == "SUCCESS" and type(payload.get("num_turns")) is int
                 and payload["num_turns"] == 0 and "groups" not in payload
                 and isinstance(command, dict) and command.get("name") == "usage"
                 and isinstance(command.get("data"), dict))
        groups = command["data"].get("groups") if valid else None
    else:
        groups = payload.get("groups") if "status" not in payload else None
    if not isinstance(groups, list):
        return {"status": "unknown", "scope": "shared", "windows": [],
                "reason": "agy 额度输出结构未识别，需核实对应版本的输出后接续。"}
    windows = []
    incomplete = False
    for group in groups:
        if not isinstance(group, dict):
            incomplete = True
            continue
        group_name, buckets = _label(group.get("name")), group.get("buckets")
        if not group_name or not isinstance(buckets, list):
            incomplete = True
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                incomplete = True
                continue
            name = _label(bucket.get("name"))
            if not name:
                incomplete = True
                continue
            if not {"remaining_fraction", "remaining_amount"}.intersection(bucket):
                # Neither value nor unit is known. Do not invent a percent bar.
                incomplete = True
                continue
            fraction = _number(bucket.get("remaining_fraction"))
            amount = _number(bucket.get("remaining_amount"))
            remaining = None
            unit = "count" if "remaining_amount" in bucket else "percent"
            if bucket.get("disabled") is not True:
                if fraction is not None and fraction <= 1:
                    remaining, unit = fraction * 100, "percent"
                elif isinstance(amount, int):
                    remaining, unit = amount, "count"
            label = f"{group_name} · {name}"
            window = _label(bucket.get("window"))
            if window and window != name:
                label += f" · {window}"
            windows.append({"label": label, "unit": unit, "remaining": remaining,
                            "reset_at": _reset(bucket.get("reset_time")),
                            "model": group_name})
    if not windows:
        return {"status": "unknown", "scope": "none", "windows": [],
                "reason": "agy 未返回可展示的模型组额度；额度未知不表示用尽。"}
    if incomplete:
        return {"status": "unknown", "scope": "none", "windows": windows,
                "reason": "已保留可识别的额度窗口；部分窗口结构或单位未知，需核实原机输出。"}
    # Group quota/overage is not permission to send or spend paid credits.
    return {"status": "completed", "scope": "none", "windows": windows}


def result(action: str, returncode: int, stdout: str, stderr: str) -> dict:
    """Return whitelisted evidence, never raw diagnostics or model responses."""
    payload = _json(stdout)
    unknown = {"status": "unknown", "scope": "shared",
               "reason": "未取得可信的 agy 完成回执；请保留原操作并核实，勿自动重发。"}
    if action == "quota":
        if returncode != 0 or payload is None:
            return {"status": "failed", "scope": "shared", "windows": [],
                    "reason": "agy 额度查询未完成；身份与出口核实后可重新查询。"}
        return _quota(payload)
    if action != "send" or payload is None:
        return unknown
    status = payload.get("status")
    if status == "ERROR":
        return {"status": "failed", "scope": "shared",
                "reason": "agy 报告执行失败；原始失败需在原机核实，不自动重发。"}
    if (returncode != 0 or status != "SUCCESS"
            or type(payload.get("num_turns")) is not int
            or payload["num_turns"] != 1
            or not isinstance(payload.get("response"), str)
            or not payload["response"].strip()):
        return unknown
    try:
        session_id = str(UUID(payload["conversation_id"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return unknown
    receipt: dict = {"status": "completed", "scope": "none", "session_id": session_id}
    usage = payload.get("usage")
    if isinstance(usage, dict):
        receipt["usage"] = {key: value for key in _USAGE_KEYS
                            if isinstance(value := _number(usage.get(key)), int)}
    # num_turns does not count provider attempts; never synthesize attempts=1.
    return receipt
