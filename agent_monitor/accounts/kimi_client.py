"""Kimi Code 2.11.0 and 2.12.0 account adapter; no processes or network calls here.

Account operations use the official ``kimi web --json`` KAP REST interface,
whose schema is served at /openapi.json. Never submit /usage as a prompt:
2.11.0 print mode sends it to the model. Credentials stay inside Kimi.

The caller must pin the executable version, serialize native/managed access,
use a sterile OS HOME and working directory, constrain outbound origins, and
reap the temporary Web process. Its JSON startup token is memory-only and must
never enter logs, argv, persisted operation records, or browser links.

References: moonshotai.github.io/kimi-code/en/{configuration/data-locations.md,
configuration/env-vars.html,customization/agents.html,reference/kimi-command.html}.
The matching installed release additionally establishes the KAP envelopes,
OAuth routes, worktree recovery, and explicit/managed agent precedence.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


# Existing verification stamps include VERSION. Keep the binding format stable
# when accepting an additional executable for an independently tested action.
VERSION = "2.11.0"
VERSION_OUTPUT = VERSION
ACTION_VERSIONS = {
    "login": (VERSION, "2.12.0"),
    "quota": (VERSION, "2.12.0"),
    "send": (VERSION, "2.12.0"),
    "launch": (VERSION, "2.12.0"),
}
PROVIDER = "managed:kimi-code"
REGIONS = ("mainland-cn", "global")
_REGION_ORIGINS = {
    "mainland-cn": ("https://auth.kimi.com", "https://api.kimi.com"),
    "global": ("https://auth.kimi.ai", "https://api.kimi.ai"),
}
_PROVIDER_QUERY = "?provider=managed%3Akimi-code"
_AGENT_FILE = "agent-monitor-kimi.md"
_SKILLS_DIR = "agent-monitor-empty-skills"
_AGENT = """---
name: agent-monitor-connectivity-check
description: A single tool-free connectivity check.
tools: []
subagents: []
---
Reply briefly to the supplied connectivity check.
"""
_SAFE_ID = re.compile(r"[A-Za-z0-9_.:@/-]{1,256}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_MAX_METADATA_BYTES = 1024 * 1024
_MAX_INDEX_BYTES = 8 * 1024 * 1024
_MAX_SESSIONS = 20000


def _region(region: str) -> tuple[str, str]:
    if region not in _REGION_ORIGINS:
        raise ValueError("请选择 Kimi 账号地区：mainland-cn 或 global")
    return _REGION_ORIGINS[region]


def origins(action: str, home: Path | None = None, *, region: str) -> tuple[str, ...]:
    auth, api = _region(region)
    if action == "send":
        # A 401 can trigger a refresh and replay inside the CLI, before Monitor
        # can check the new identity. The confirmed proxy must deny that refresh.
        return (api,)
    if action in {"login", "identity", "quota"}:
        # Kimi may refresh its own OAuth credential for a signed-in request.
        return (auth, api)
    if action in {"login_poll", "login_cancel", "model", "launch"}:
        return ()
    raise ValueError("不支持的 Kimi 操作")


ORIGINS = {
    action: tuple(origin for region in REGIONS for origin in origins(action, region=region))
    for action in ("login", "identity", "quota", "model", "send")
}


def identity(home: Path) -> None:
    """There is no independent stable identity file; never inspect OAuth files."""
    return None


def native_environment(home: Path, *, region: str) -> dict[str, str]:
    auth, api = _region(region)
    return {
        "KIMI_CODE_HOME": str(home),
        "KIMI_CODE_OAUTH_HOST": auth,
        "KIMI_CODE_BASE_URL": api + "/coding/v1",
    }


def environment(home: Path, *, managed: bool, region: str) -> dict[str, str]:
    """Environment for account operations; normal launch uses native_environment."""
    env = native_environment(home, region=region)
    if managed:
        env.update({
            "KIMI_DISABLE_TELEMETRY": "1",
            "KIMI_CODE_NO_AUTO_UPDATE": "1",
            "KIMI_CODE_INFINITE_RETRY": "0",
            "KIMI_LOOP_MAX_ATTEMPTS_PER_STEP": "1",
            "KIMI_LOOP_MAX_STEPS_PER_TURN": "1",
            "KIMI_DISABLE_CRON": "1",
            "KIMI_CODE_BACKGROUND_KEEP_ALIVE_ON_EXIT": "0",
            "KIMI_CODE_BACKGROUND_PRINT_BACKGROUND_MODE": "exit",
            "KIMI_CODE_BACKGROUND_PRINT_MAX_TURNS": "1",
            "KIMI_CODE_EXPERIMENTAL_AUTO_REVIEW": "0",
            "KIMI_CODE_EXPERIMENTAL_PROMPT_PREDICTION": "0",
            "KIMI_CODE_EXPERIMENTAL_TOWER": "0",
            "KIMI_CODE_SWARM": "0",
            "KIMI_CODE_WATCH": "0",
            "KIMI_CODE_MODEL_CATALOG_REFRESH_ON_START": "0",
            "KIMI_CODE_MODEL_CATALOG_REFRESH_INTERVAL_MS": "0",
        })
    return env


def native_args(home: Path) -> tuple[str, ...]:
    return ()


def _read_metadata(path: Path, limit: int) -> str:
    """Read only an expected metadata file; never follow symlinks or FIFOs."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("safe metadata access unavailable")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("unverifiable metadata")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversized metadata")
    return raw.decode("utf-8")


def _directory(path: Path) -> bool:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("unverifiable directory")
    return True


def service_preflight(home: Path) -> str | None:
    """Check non-secret worktree metadata while caller holds the account lock.

    Web startup recovers running worktrees and can release held prompts. Inspect
    only state.json/custom.worktree, plus the official non-secret session index;
    never read wires, prompts, credential stores, or referenced work directories.
    Ordinary completed history is allowed. All values stay local and discarded.
    """
    try:
        if home.exists() or home.is_symlink():
            _directory(home)
        sessions = home / "sessions"
        session_dirs: set[Path] = set()
        if sessions.exists() or sessions.is_symlink():
            _directory(sessions)
            for project in sessions.iterdir():
                if not project.is_dir() and not project.is_symlink():
                    continue
                _directory(project)
                for session in project.iterdir():
                    if not session.is_dir() and not session.is_symlink():
                        continue
                    _directory(session)
                    session_dirs.add(session)
                    if len(session_dirs) > _MAX_SESSIONS:
                        raise ValueError("metadata inspection budget exceeded")
        index = home / "session_index.jsonl"
        if index.exists() or index.is_symlink():
            for line in _read_metadata(index, _MAX_INDEX_BYTES).splitlines():
                if not line.strip():
                    continue
                entry = json.loads(line)
                if not isinstance(entry, dict) or not isinstance(entry.get("sessionDir"), str):
                    raise ValueError("unrecognized session index")
                indexed = Path(entry["sessionDir"])
                if not indexed.is_absolute():
                    raise ValueError("unrecognized session path")
                relative = indexed.relative_to(sessions)
                if len(relative.parts) != 2 or ".." in relative.parts:
                    raise ValueError("external session index")
                if indexed.exists() and indexed not in session_dirs:
                    raise ValueError("uninspected session metadata")
        for session in session_dirs:
            metadata = session / "state.json"
            if not metadata.exists() and not metadata.is_symlink():
                legacy = session / "session-meta"
                if not legacy.exists() and not legacy.is_symlink():
                    continue
                _directory(legacy)
                metadata = legacy / "state.json"
                if not metadata.exists() and not metadata.is_symlink():
                    continue
            data = json.loads(_read_metadata(metadata, _MAX_METADATA_BYTES))
            if not isinstance(data, dict):
                raise ValueError("unrecognized session metadata")
            custom = data.get("custom", {})
            if not isinstance(custom, dict):
                raise ValueError("unrecognized custom metadata")
            worktree = custom.get("worktree")
            if worktree is None:
                continue
            if not isinstance(worktree, dict) or not isinstance(worktree.get("setup"), dict):
                raise ValueError("unrecognized worktree metadata")
            setup_status = worktree["setup"].get("status")
            if not isinstance(setup_status, str):
                raise ValueError("unrecognized worktree status")
            if setup_status == "running":
                return "Kimi 存在中断的工作树任务；请先在原生客户端处理，再刷新账号。"
            if setup_status not in {"ready", "local", "stopped", "failed"}:
                raise ValueError("unrecognized worktree status")
            held = worktree.get("held_prompt")
            if held is not None and (not isinstance(held, dict) or held.get("failure") is None):
                return "Kimi 存在挂起的工作树任务；请先在原生客户端处理，再刷新账号。"
    except (OSError, ValueError, UnicodeError, RecursionError):
        return "无法核实 Kimi 工作树元数据；请在原生客户端处理后再刷新，监控未启动任务。"
    return None


def managed_policy_root() -> Path:
    if sys.platform == "darwin":
        return Path("/Library/Application Support/Kimi/Code")
    if sys.platform == "win32":
        return Path(r"C:\Program Files\Kimi\Code")
    return Path("/etc/kimi/code")


def _has_managed_policy(root: Path) -> bool:
    if not root.exists() and not root.is_symlink():
        return False
    _directory(root)
    # Existence-only check, not a policy/credential read. An empty installation
    # directory alone is not an organization policy. Unknown contents are left
    # untouched; the caller must not override a real organization policy.
    for name in ("config.toml", "policy.toml", "mcp.json", "AGENTS.md"):
        path = root / name
        if path.exists() or path.is_symlink():
            return True
    for name in ("config.d", "rules", "plugins"):
        directory = root / name
        if not directory.exists() and not directory.is_symlink():
            continue
        _directory(directory)
        if next(directory.iterdir(), None) is not None:
            return True
    return False


def unavailable(action: str, home: Path, *, managed: bool) -> str | None:
    if action == "launch":
        return None
    if action not in {"login", "login_poll", "login_cancel", "identity", "quota", "model", "send"}:
        return "不支持的 Kimi 操作。"
    if not managed:
        return "请先添加受管 Kimi 账号；原生账号继续从自己的终端使用。"
    if action == "send":
        root = managed_policy_root()
        try:
            if _has_managed_policy(root):
                return "检测到 Kimi 组织策略入口，尚未核实无工具约束；请从原生客户端使用。"
        except (OSError, ValueError):
            return "无法核实 Kimi 组织策略；请从原生客户端使用。"
    if action in {"login", "identity", "quota", "model"}:
        return service_preflight(home)
    return None


def prepare(action: str, home: Path, workdir: Path) -> None:
    if action != "send":
        return
    # Caller owns this clean directory. Exclusive creation prevents overwriting
    # user content and following an existing symlink.
    with (workdir / _AGENT_FILE).open("x", encoding="utf-8") as stream:
        stream.write(_AGENT)
    (workdir / _SKILLS_DIR).mkdir(mode=0o700)


def command(action: str, home: Path, *, model: str, message: str,
            operation_id: str, region: str) -> tuple[str, ...]:
    _region(region)
    if action == "launch":
        return ()
    if action != "send":
        raise ValueError("Kimi 账号操作须使用本地 Web 接口，不能发送斜杠提示词")
    if not message.strip() or message.lstrip().startswith("/"):
        raise ValueError("Kimi 试发须为简短普通文本")
    if not model or not _SAFE_ID.fullmatch(model):
        raise ValueError("Kimi 试发必须先核实官方账号的模型别名")
    args = ("--agent-file", _AGENT_FILE, "--skills-dir", _SKILLS_DIR,
            "--output-format", "stream-json", "--prompt", message)
    return args + ("--model", model)


def service_command() -> tuple[str, ...]:
    return ("web", "--no-open", "--json", "--host", "127.0.0.1", "--port", "0")


def service_endpoint(line: str) -> tuple[int, dict[str, str]] | None:
    """Extract only the authenticated loopback address, never a remote URL."""
    try:
        if len(line) > 8192:
            return None
        data = json.loads(line)
        if not isinstance(data, dict) or data.get("kimi_agent_protocol_version") != "1.0.0":
            return None
        token = data.get("token")
        if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
            return None
        origin_text = data.get("origin")
        if not isinstance(origin_text, str):
            return None
        origin = urlsplit(origin_text)
        port = origin.port
        if (origin.scheme != "http" or origin.hostname != "127.0.0.1"
                or origin.username is not None or origin.password is not None
                or origin.path or origin.query or origin.fragment
                or port is None or not 1 <= port <= 65535):
            return None
        if data.get("ws_url") != f"ws://127.0.0.1:{port}/api/v1/ws":
            return None
        return port, {"Authorization": "Bearer " + token}
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def local_request(action: str, region: str) -> tuple[str, str, dict | None]:
    _region(region)
    if action == "login":
        return "POST", "/api/v1/oauth/login", {"provider": PROVIDER, "region": region}
    if action == "model":
        # List is explicitly non-secret. GET /providers/{id} may include api_key
        # and must never be used to obtain this metadata.
        return "GET", "/api/v1/providers", None
    routes = {
        "login_poll": ("GET", "login"),
        "login_cancel": ("DELETE", "login"),
        "identity": ("GET", "userinfo"),
        "quota": ("GET", "usage"),
    }
    if action not in routes:
        raise ValueError("不支持的 Kimi 本地操作")
    method, route = routes[action]
    return method, "/api/v1/oauth/" + route + _PROVIDER_QUERY, None


def _out(status: str, reason: str, *, scope: str = "none", **extra: object) -> dict:
    return {"status": status, "scope": scope, "reason": reason, **extra}


def _unknown() -> dict:
    return _out("unknown", "Kimi 未返回可核实的结果，请勿自动重试。", scope="shared")


def _safe_text(value: object, limit: int = 256) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    return value if all(ord(char) >= 32 and ord(char) != 127 for char in value) else None


def _iso(value: object) -> str | None:
    text = _safe_text(value, 64)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return text if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _device_challenge(data: dict) -> dict | None:
    url = _safe_text(data.get("verification_uri_complete"), 2048)
    code = _safe_text(data.get("user_code"), 128)
    if url is None or code is None:
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in {
            "auth.kimi.com", "auth.kimi.ai", "www.kimi.com", "www.kimi.ai",
        } or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 443} or parsed.fragment):
            return None
        if set(parse_qs(parsed.query)) - {"user_code", "code"}:
            return None
    except ValueError:
        return None
    return {"url": url, "code": code}


def challenge(line: str) -> dict | None:
    # CLI login opens the browser unconditionally. The managed runner exclusively
    # uses local_result(login/login_poll), never starts that CLI login command.
    return None


def _http_failure(code: object) -> dict:
    if code == 401:
        return _out("failed", "Kimi 账号需要重新登录。", scope="account", needs_login=True)
    if code == 403:
        return _out("failed", "Kimi 拒绝了请求，请核实账号与地区后再操作。", scope="shared")
    if code == 429:
        return _out("failed", "Kimi 暂时限制请求，请稍后手动重试。", scope="shared")
    return _out("failed", "Kimi 请求未完成，请核实服务与出口。", scope="shared")


def local_result(action: str, status_code: int, payload: object, *, region: str | None = None) -> dict:
    if not isinstance(payload, dict):
        return _unknown()
    if status_code != 200:
        return _http_failure(status_code)
    if type(payload.get("code")) is not int or payload["code"] != 0:
        return _unknown()
    data = payload.get("data")
    if not isinstance(data, dict):
        return _unknown()
    if action == "model":
        if data.get("kind") == "error":
            return _http_failure(data.get("status"))
        return _model_result(data, region)
    if action in {"login", "login_poll"}:
        if data.get("provider") != PROVIDER or _safe_text(data.get("flow_id")) is None:
            return _unknown()
        flow_status = data.get("status")
        if not isinstance(flow_status, str):
            return _unknown()
        if flow_status == "authenticated":
            return _out("completed", "Kimi 登录流程完成，等待核实账号身份。")
        if flow_status == "pending":
            device = _device_challenge(data)
            if device is None:
                return _unknown()
            return _out("pending", "请在 Kimi 官方授权页确认登录。", challenge=device)
        if flow_status in {"denied", "expired", "cancelled"}:
            return _out("failed", "Kimi 授权未完成；可由本人重新发起登录。", scope="account")
        return _unknown()
    if action == "login_cancel":
        if type(data.get("cancelled")) is bool and data.get("status") == "cancelled":
            return _out("completed", "Kimi 登录已取消。")
        return _unknown()
    if data.get("kind") == "error":
        return _http_failure(data.get("status"))
    if data.get("kind") != "ok":
        return _unknown()
    if action == "identity":
        info = data.get("userInfo")
        if not isinstance(info, dict):
            return _unknown()
        account_id = info.get("userId")
        if not isinstance(account_id, str) or not _SAFE_ID.fullmatch(account_id):
            return _unknown()
        account = {"account_id": account_id, "service": "kimi-code"}
        # userInfo.region is an arbitrary upstream profile string, not the
        # mainland-cn/global routing enum. Never equate those two meanings.
        if region in REGIONS:
            account["region"] = region
        email = _safe_text(info.get("email"))
        if email is not None:
            account["email"] = email
        return _out("completed", "已核实 Kimi 账号身份。", identity=account)
    if action == "quota":
        quota = data.get("quota")
        usages = quota.get("usages") if isinstance(quota, dict) else None
        if not isinstance(usages, dict):
            return _unknown()
        windows = []
        for key, label in (("limit5h", "五小时额度"), ("limit7d", "七日额度"),
                           ("monthTotal", "月总额度"), ("monthCode", "月编程额度")):
            window = usages.get(key)
            if not isinstance(window, dict):
                continue
            ratio = window.get("usedRatio")
            remaining = None
            if type(ratio) in {int, float} and 0 <= ratio <= 1 and math.isfinite(ratio):
                remaining = round((1 - ratio) * 100, 8)
            windows.append({"label": label, "unit": "percent", "remaining": remaining,
                            "reset_at": _iso(window.get("resetAt"))})
        if not windows:
            return _unknown()
        return _out("completed", "已读取 Kimi 官方额度；缺失值保持未知。", windows=windows)
    return _unknown()


def _model_result(data: dict, region: str | None) -> dict:
    if region not in REGIONS or not isinstance(data.get("items"), list):
        return _unknown()
    matches = [item for item in data["items"]
               if isinstance(item, dict) and item.get("id") == PROVIDER]
    if len(matches) != 1:
        return _unknown()
    provider = matches[0]
    model = provider.get("default_model")
    aliases = provider.get("models")
    if (provider.get("type") != "kimi"
            or provider.get("base_url") != _REGION_ORIGINS[region][1] + "/coding/v1"
            or provider.get("has_api_key") is not False
            or provider.get("status") != "connected"
            or provider.get("api_key_env") or provider.get("registry") is not None
            or not isinstance(model, str) or _SAFE_ID.fullmatch(model) is None
            or not isinstance(aliases, list) or model not in aliases):
        return _out("unknown", "尚未核实 Kimi OAuth 官方模型，请在原生客户端确认模型配置。", scope="shared")
    return _out("completed", "已核实 Kimi OAuth 官方模型。", model=model)


def result(action: str, returncode: int, stdout: str, stderr: str) -> dict:
    if action != "send":
        return _unknown()
    if returncode != 0:
        return _out("failed", "Kimi 试发未完成；请核实结果后再重试。", scope="shared")
    try:
        records = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    except (ValueError, RecursionError):
        return _unknown()
    if not records or any(not isinstance(record, dict) for record in records):
        return _unknown()
    last = records[-1]
    session_id = last.get("session_id")
    if (last.get("role") != "meta" or last.get("type") != "session.resume_hint"
            or not isinstance(session_id, str) or not _SAFE_ID.fullmatch(session_id)):
        return _unknown()
    assistant_seen = False
    for record in records[:-1]:
        if record.get("tool_calls") or record.get("role") == "tool":
            return _unknown()
        if record.get("role") == "assistant" and record.get("content"):
            assistant_seen = True
    if not assistant_seen:
        return _unknown()
    # Built-in credential/structure recovery can each perform one extra attempt.
    # The stream does not prove an exact request count: deliberately omit attempts.
    return _out("completed", "Kimi 试发已完成。", session_id=session_id)
