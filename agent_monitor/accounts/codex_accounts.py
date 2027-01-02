"""Explicit, private Codex account actions, separate from machine collection."""

import atexit
import copy
from contextlib import ExitStack, nullcontext
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import secrets
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

from parsers.accounts import codex_account
from parsers.codex import select_codex_rate_limit
from agent_monitor.accounts.upstream_controls import Controls; from agent_monitor.accounts.upstream_controls import Paused; from agent_monitor.accounts.upstream_controls import Busy
from agent_monitor.accounts.codex_messages import MESSAGES
from agent_monitor.accounts import send_failure, send_recovery
from agent_monitor.accounts.send_recovery import digest as receipt_digest
from agent_monitor.network import network_policy
from agent_monitor.network import client_network
from agent_monitor.quota import codex_quota
from agent_monitor.accounts import account_holds, browser_permit, browser_recovery
from agent_monitor import diagnostics as diagnostic_evidence


MESSAGE = f"从 {len(MESSAGES)} 条日常短消息中独立随机抽取一条，可能重复。"
ACTIVE = {"queued", "checking", "login_queued", "login", "sending", "reading", "saving"}
LOGIN_SECONDS = 600
SEND_SECONDS = 120
# Local startup pacing, not a provider rate limit or an anti-abuse guarantee.
START_INTERVAL_SECONDS = 2
INTERRUPT_SECONDS = 2


class ActionError(Exception):
    def __init__(self, message, status=400, category="unknown"):
        super().__init__(message)
        self.status = status
        self.category = category


class RecoveryNotStarted(ActionError):
    """A local refusal before the asynchronous worker has started."""


class Cancelled(ActionError):
    pass


class LoginRateLimited(ActionError):
    def __init__(self):
        super().__init__("OpenAI 登录服务限流（429），本次授权已停止，设备码不可再用于此操作。请按服务端指引等待，再解除本地限流暂停；本次未发送消息。", 429, "loginRateLimited")


# Exact, data-free WorkspaceRoutingError strings from Codex 0.162.1,
# 092d3acd6bec3e3a14bdc7e7a2810ab628ab759d. See
# docs/references/metrics.md#account-read-diagnostics.
# These explain a failure; they never decide admission, retry or recovery.
ACCOUNT_READ_ERRORS = {
    "failed to load workspace requirements": ("requirementsLoad", "无法加载工作区配置要求，请检查服务主机的 Codex 配置。"),
    "workspace routing requires a ChatGPT account id": ("missingAccountId", "登录态缺少 ChatGPT 工作区标识，请核对所选账号的登录状态。"),
    "workspace routing discovery cancelled": ("discoveryCancelled", "工作区路由查询已取消。"),
    "account changed during workspace routing discovery": ("accountChanged", "查询期间登录账号发生变化，请先核对当前账号。"),
    "workspace routing discovery unauthorized (401)": ("discoveryUnauthorized", "工作区路由查询的认证被拒绝（401），请核对账号登录状态；此错误不能证明账号被封禁。"),
    "workspace routing discovery failed": ("discoveryFailed", "工作区路由查询失败，上游未提供更具体原因；请检查服务主机到 OpenAI 的连接及账号状态。"),
    "selected workspace missing from routing discovery": ("missingWorkspace", "返回的工作区列表中没有所选工作区，请核对登录账号与工作区访问权限。"),
    "duplicate workspace in routing discovery": ("duplicateWorkspace", "上游返回了重复的工作区，无法安全确定账号路由。"),
    "failed to reload workspace requirements": ("requirementsReload", "无法重新加载工作区配置要求，请检查服务主机的 Codex 配置。"),
    "configuration changed during workspace routing discovery; retry account/read": ("configurationChanged", "查询期间 Codex 配置发生变化，请先确认配置稳定；本次未自动重试。"),
    "invalid model provider URL": ("invalidProviderUrl", "模型服务地址无效，请检查服务主机的 Codex 配置。"),
    "invalid ChatGPT backend URL": ("invalidBootstrapUrl", "ChatGPT 服务地址无效，请检查服务主机的 Codex 配置。"),
    "invalid session ChatGPT backend URL": ("invalidSessionBootstrapUrl", "会话的 ChatGPT 服务地址无效，请检查服务主机的 Codex 配置。"),
    "ChatGPT backend changed; start a new thread before sending more content": ("sessionBackendChanged", "ChatGPT 服务地址已变化，原会话不能继续发送；本次未自动创建会话。"),
    "workspace routing discovery cancelled during shutdown": ("shutdown", "Codex 正在关闭，工作区路由查询已取消。"),
    "workspace routing discovery timed out": ("discoveryTimeout", "工作区路由查询超时，请检查服务主机到 OpenAI 的连接；超时不能证明账号状态异常。"),
    "workspace routing discovery missing backend origin": ("missingBackendOrigin", "工作区路由响应缺少服务地址，无法安全继续。"),
    "workspace routing discovery has invalid account routing override": ("invalidRoutingOverride", "工作区路由响应中的路由设置无效，无法安全继续。"),
    "workspace routing discovery must return an origin": ("backendIsNotOrigin", "工作区路由响应中的服务地址格式不符合要求，无法安全继续。"),
    "required ChatGPT backend conflicts with workspace routing": ("backendConflict", "配置要求的 ChatGPT 服务地址与工作区路由冲突，请核对服务主机配置。"),
    "invalid workspace backend URL": ("invalidBackendUrl", "工作区返回的服务地址无效，无法安全继续。"),
    "workspace backend must use an HTTPS origin without credentials": ("invalidBackendOrigin", "工作区服务地址不符合 HTTPS 安全要求，无法安全继续。"),
}


RESTRICTION_DETAILS = {
    "authentication": "认证被拒绝，已暂停此账号操作。请先核对账号状态；清除登录态不会解除暂停。",
    "unknown": "上次操作结果未能安全确认，已暂停此账号。请核对原始结果后明确解除本地暂停；不会自动重发。",
    "quota": "服务端明确限制了额度使用，已暂停发送。可仅刷新配额；旧读数的重置时间已过时可发起发送并复查配额；仅在服务端明确允许后发送，0% 或时间经过不代表恢复。",
    "rate_limit": "消息请求遇到限流，已暂停此账号操作。请按服务端指引等待，再解除本地限流暂停。",
    "login_rate_limit": "登录服务遇到限流，已暂停此账号操作。请按服务端指引等待，再解除本地限流暂停。",
}


def restriction_key(failure):
    category, status = failure.get("category"), failure.get("http_status")
    if category == "unauthorized" or status in (401, 403):
        return "authentication"
    if category == "loginRateLimited":
        return "login_rate_limit"
    if category == "rateLimitExceeded" or status == 429:
        return "rate_limit"
    if category == "usageLimitExceeded":
        return "quota"
    return None


def quota_denied(reading):
    return (reading.get("ordinary_usage_allowed") is False or reading.get("spend_control_reached") is True
            or reading.get("rate_limit_reached_type") is not None)


def expired_quota_hold(record):
    """An old denial can require a fresh preflight without denying admission."""
    reading = record.get("last_quota") or {}
    if "quota" not in record.get("restrictions", {}):
        return False
    resets = [reading.get(prefix + "_resets_at") for prefix in ("five_hour", "seven_day")
              if type(reading.get(prefix + "_used_pct")) in (int, float)
              and reading[prefix + "_used_pct"] >= 100]
    if not resets:
        reset = reading.get("seven_day_resets_at")
        resets = [reset if reset is not None else reading.get("five_hour_resets_at")]
    try:
        observed = datetime.fromisoformat(reading["observed_at"].replace("Z", "+00:00")).timestamp()
        return all(type(reset) in (int, float) and math.isfinite(reset)
                   and observed < reset <= time.time() for reset in resets)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


def quota_hold_revision(record):
    hold = (record.get("restrictions") or {}).get("quota")
    if not hold:
        return None
    evidence = [record["id"], record["email"], record.get("account_id"), hold,
                (record.get("operation") or {}).get("id"), record.get("last_quota")]
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def same_send_device(device, route):
    if not device or not route:
        return False
    if device.get("id") == route.id:
        return True
    fingerprint = device.get("recovery_device_fingerprint")
    current = getattr(getattr(route, "_route", route), "recovery_device_fingerprint", None)
    return bool(isinstance(fingerprint, str) and re.fullmatch("[a-f0-9]{64}", fingerprint)
                and fingerprint == current)


def safe_protocol_id(value):
    # IDs have a protocol-defined shape. Never persist arbitrary upstream strings.
    if not isinstance(value, str):
        return None
    if value.isascii() and value.isdecimal() and len(value) <= 20:
        return value
    try:
        return str(uuid.UUID(value)) if str(uuid.UUID(value)) == value else None
    except ValueError:
        return None


# Codex rust-v0.162.1 temporary_structured_request.rs plus the independent
# sleep/environment-advertisement flags. Model-catalog internal tools can remain;
# this is not a universal "zero tools" switch.
RESTRICTED_FEATURES = (
    "apps", "code_mode", "code_mode_only", "code_mode_host", "context_management",
    "current_time_reminder", "deferred_executor", "enable_fanout", "goals", "hooks",
    "image_generation", "memories", "multi_agent", "multi_agent_v2", "plugins",
    "request_permissions_tool", "shell_snapshot", "shell_tool", "standalone_web_search",
    "token_budget", "tool_suggest", "unified_exec", "view_image", "sleep_tool",
    "stable_environment_tools", "send_message_to_user_async",
)
RESTRICTED_CONFIG = {"features." + name: False for name in RESTRICTED_FEATURES}
RESTRICTED_CONFIG.update({"cloud.skills.enabled": False, "skills.include_instructions": False,
                         "tools.experimental_request_user_input.enabled": False,
                         "tools.update_plan.enabled": False, "web_search": "disabled"})


def restricted_thread_options(response):
    """Verify visible constraints and construct the producer's scoped overlay.

    HOME does not remove system/managed layers. Unverifiable or conflicting
    constraints stop the action; they are never silently overridden here.
    """
    failure = "无法核验 Codex 受限配置，或系统策略与本次操作约束冲突；未发送消息。"
    config, layers = response.get("config"), response.get("layers")
    if not isinstance(config, dict) or not isinstance(layers, list) or not layers:
        raise ActionError(failure, 409)
    features = config.get("features")
    def disabled(value):
        return value is False or isinstance(value, dict) and value.get("enabled") is False
    if (not isinstance(features, dict) or any(not disabled(features.get(name)) for name in RESTRICTED_FEATURES)
            or config.get("web_search") != "disabled"):
        raise ActionError(failure, 409)
    active_layers = []
    for layer in layers:
        if not isinstance(layer, dict) or not isinstance(layer.get("config"), dict):
            raise ActionError(failure, 409)
        if not layer.get("disabledReason"):
            active_layers.append(layer)
    # ConfigReadResponse.ToolsV2 omits these keys. Its absence is not false;
    # inspect the high-to-low raw layers supplied by the fixed producer.
    for tool in ("update_plan", "experimental_request_user_input"):
        observed = None
        for layer in active_layers:
            tools = layer["config"].get("tools", {})
            if isinstance(tools, dict) and isinstance(tools.get(tool), dict) and "enabled" in tools[tool]:
                observed = tools[tool]["enabled"]
                break
        if observed is not False:
            raise ActionError(failure, 409)
    servers = config.get("mcp_servers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict) or any(not isinstance(value, dict) for value in servers.values()):
        raise ActionError(failure, 409)
    managed = {"mdm", "legacyManagedConfigTomlFromFile", "legacyManagedConfigTomlFromMdm", "enterpriseManaged"}
    for layer in active_layers:
        if (layer.get("name") or {}).get("type") in managed:
            declared = layer["config"].get("mcp_servers", {})
            if not isinstance(declared, dict):
                raise ActionError(failure, 409)
            if any(isinstance(value, dict) and value.get("enabled") is True for value in declared.values()):
                raise ActionError(failure, 409)
    profile = config.get("default_permissions")
    if profile is not None and (not isinstance(profile, str) or not profile):
        raise ActionError(failure, 409)
    profile = profile if profile and not profile.startswith(":") else None
    overlay = dict(RESTRICTED_CONFIG)
    overlay["mcp_servers"] = {name: {"enabled": False} for name in servers}
    options = {"config": overlay, "environments": [], "dynamicTools": [],
               "selectedCapabilityRoots": [], "runtimeWorkspaceRoots": []}
    if profile:
        options["permissions"] = profile
    else:
        overlay["default_permissions"] = ":read-only"
        options["sandbox"] = "read-only"
    return options, profile


ACCOUNT_PROVIDER = "agent-monitor-http"


def send_provider(configuration, selected):
    """Identify the configured service for diagnostics, never for dispatch."""
    if not codex_quota.transport_config_ready(configuration, pinned=False):
        return None
    config = configuration["config"]
    if config.get("model_provider") != selected or config.get("openai_base_url") is not None:
        return None
    if selected == "openai":
        return "openai"
    providers = config.get("model_providers")
    if selected != ACCOUNT_PROVIDER or not isinstance(providers, dict):
        return None
    entry = providers.get(ACCOUNT_PROVIDER)
    if (isinstance(entry, dict) and entry.get("name") == "OpenAI" and entry.get("wire_api") == "responses"
            and entry.get("requires_openai_auth") is True
            and all(entry.get(k) is None for k in ("base_url", "gateway_oauth", "aws", "auth"))):
        return "openai"
    return None


def verify_restricted_thread(response, profile):
    if (not isinstance(response.get("sandbox"), dict) or response["sandbox"].get("type") != "readOnly"
            or profile and (response.get("activePermissionProfile") or {}).get("id") != profile):
        raise ActionError("Codex 未保留所需权限配置与只读限制，未发送消息。", 409)


def now():
    return datetime.now(timezone.utc).isoformat()


def private_dir(path):
    if path.is_symlink():
        raise ActionError("账号目录不可使用符号链接。", 500)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def write_record(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def lock_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    handle = os.fdopen(fd, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise ActionError("这个账号已有操作正在进行，请等待或取消。", 409)
    return handle


def child_environment(home, scope=None):
    # Inherit network transport settings, not API keys, alternate auth or a
    # parent's Codex session/configuration. Resolve executables before HOME changes.
    names = codex_quota.FILE_AUTH_ENV_KEYS
    env = {key: os.environ[key] for key in names if key in os.environ}
    env["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin",
                                  "/usr/local/bin", env.get("PATH", "/usr/bin:/bin")])
    env.update(HOME=str(home / "home"), CODEX_HOME=str(home / "codex"))
    return network_policy.child_environment(env, scope=scope)


class Rpc:
    """One owned app-server; private user directories, system policy retained."""

    def __init__(self, home, cancelled):
        self.cancelled = cancelled
        self.sequence = 0
        self.pending = []
        self.diagnostics = {}
        self.buffer = b""
        self.process_guard = threading.Lock()
        for name in ("home", "codex", "work"):
            private_dir(home / name)
        self.auth_path = home / "codex/auth.json"
        self.redaction_values = codex_quota.credential_secrets(self.auth_path)
        try:
            env = child_environment(home, scope=uuid.uuid4().hex)
        except network_policy.NetworkPolicyError as exc:
            raise ActionError(str(exc), 503, "networkPolicyUnavailable") from None
        self.network_route = env[network_policy.INTERNAL]
        shim = Path.home() / ".local/libexec/agent-shims/codex"
        executable = str(shim) if shim.is_file() else shutil.which("codex", path=env["PATH"])
        if not executable:
            raise ActionError("服务所在机器未找到 Codex CLI，请安装后重试。", 503, "missingCli")
        transport = f"model_providers.{ACCOUNT_PROVIDER}."
        config = {
            "cli_auth_credentials_store": '"file"', "forced_login_method": '"chatgpt"',
            "model_provider": json.dumps(ACCOUNT_PROVIDER), "web_search": '"disabled"',
            # Built-in provider IDs cannot be overridden. The OpenAI name and
            # first-party auth retain ChatGPT routing; only this child uses HTTP.
            transport + "name": '"OpenAI"',
            transport + "wire_api": '"responses"',
            transport + "requires_openai_auth": "true",
            transport + "supports_websockets": "false",
            transport + "request_max_retries": "0",
            transport + "stream_max_retries": "0",
            "features.shell_tool": "false", "features.code_mode": "false",
            "features.respect_system_proxy": "false",
            "features.code_mode_host": "false", "features.multi_agent": "false",
            "features.hooks": "false", "features.apps": "false", "features.plugins": "false",
            "project_doc_max_bytes": "0",
        }
        config.update({key: json.dumps(value) for key, value in RESTRICTED_CONFIG.items()})
        command = [executable, "app-server", "--listen", "stdio://"]
        for key, value in config.items():
            command.extend(["-c", key + "=" + value])
        self.process = subprocess.Popen(command, cwd=home / "work", env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, start_new_session=True, umask=0o077)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.home = home

    def send(self, value):
        if self.cancelled.is_set():
            raise Cancelled("操作已取消。")
        try:
            self.process.stdin.write((json.dumps(value) + "\n").encode())
            self.process.stdin.flush()
        except (BrokenPipeError, OSError):
            raise ActionError("Codex 进程已退出，请检查 CLI 与网络。", 502, "processExited")

    def receive(self, deadline):
        while True:
            if self.cancelled.is_set():
                raise Cancelled("操作已取消。")
            if time.monotonic() >= deadline:
                raise ActionError("等待 Codex 超时；请检查登录状态或网络。", 504, "timeout")
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    raise ActionError("Codex 返回了无法解析的协议数据，请检查 CLI 版本。", 502)
                if not isinstance(value, dict):
                    raise ActionError("Codex 返回了不兼容的协议数据。", 502)
                if "method" in value and "id" in value:
                    self.send({"id": value["id"], "error": {"code": -32601, "message": "Tools are disabled"}})
                    raise ActionError("Codex 请求了额外权限或工具，已停止本次操作。", 502)
                method = value.get("method")
                if method in {"turn/started", "turn/completed", "item/started", "item/completed",
                              "item/agentMessage/delta", "error"}:
                    self.diagnostics.update(last_event=method, last_event_at=now())
                return value
            if len(self.buffer) > 4 * 1024 * 1024:
                raise ActionError("Codex 响应超过限制，操作已停止。", 502)
            if not self.selector.select(min(.25, max(0, deadline - time.monotonic()))):
                continue
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise ActionError("Codex 进程提前退出，请检查 CLI 与网络。", 502, "processExited")
            self.buffer += chunk

    def request(self, method, params, deadline):
        if time.monotonic() >= deadline:
            raise ActionError("本次检查已达到总时限，未发出下一阶段请求。", 504, "timeout")
        redactions = self.redaction_values + codex_quota.credential_secrets(self.auth_path)
        if method != "turn/interrupt":
            self.diagnostics.update(last_request=method, last_request_at=now())
        self.sequence += 1
        request_id = self.sequence
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            value = self.receive(deadline)
            if value.get("id") == request_id:
                if "error" in value:
                    error = value["error"]
                    if method in ("account/read", "account/rateLimits/read"):
                        self.diagnostics["rpc_failure"] = codex_quota.rpc_failure(
                            error, stage="account_check" if method == "account/read" else "quota_read",
                            secrets=redactions + codex_quota.credential_secrets(self.auth_path))
                    if method == "account/read":
                        code = error.get("code") if isinstance(error, dict) else None
                        message = error.get("message") if isinstance(error, dict) else None
                        if type(code) is int:
                            self.diagnostics["rpc_error_code"] = code
                        reason, detail = "unrecognized", "具体原因未识别；请查看技术详情中的脱敏错误摘要。"
                        if type(code) is int and code == -32603 and isinstance(message, str):
                            reason, detail = ACCOUNT_READ_ERRORS.get(message, (reason, detail))
                        self.diagnostics["rpc_error_reason"] = reason
                        suffix = "（错误码 %s）" % code if type(code) is int else "（错误码未知）"
                        raise ActionError("Codex 身份读取失败（account/read）%s：%s" % (suffix, detail), 502)
                    code = error.get("code") if isinstance(error, dict) else None
                    if type(code) is int:
                        self.diagnostics["rpc_error_code"] = code
                    if method == "turn/start":
                        self.diagnostics["turn_start_error"] = send_failure.turn_failure(error)
                        context = send_failure.error_context(error, "turn/start",
                            secrets=redactions + codex_quota.credential_secrets(self.auth_path))
                        if context:
                            self.diagnostics["turn_start_error_context"] = context
                    if method == "account/rateLimits/read":
                        detail = ("当前 Codex 不支持配额查询接口，请核对 CLI 版本。" if code == -32601 else
                                  "Codex 配额查询失败，本次未取得新读数；请查看技术详情中的错误摘要。")
                        failure = ActionError(detail, 502)
                        failure.failure = self.diagnostics["rpc_failure"]
                        failure.quota_transport_failure = codex_quota.quota_transport_failure(error, method)
                        failure.authentication_quota_transport = codex_quota.authentication_quota_transport(error, method)
                        if failure.authentication_quota_transport:
                            self.diagnostics["rpc_failure"].update(http_status=401)
                        raise failure
                    # Upstream messages can contain tokens, URLs or configuration.
                    if (method == "account/login/start" and value["error"].get("message") ==
                            "failed to request device code: device code request failed with status 429 Too Many Requests"):
                        raise LoginRateLimited()
                    raise ActionError("Codex 拒绝了操作（%s），请检查账号设置和 CLI 版本。" % method, 502)
                result = value.get("result")
                if not isinstance(result, dict):
                    raise ActionError("Codex 返回了不兼容的结果。", 502)
                return result
            self.pending.append(value)
            if len(self.pending) > 2000:
                raise ActionError("Codex 返回过多事件，操作已停止。", 502)

    def event(self, method, predicate, deadline):
        while True:
            for index, value in enumerate(self.pending):
                if value.get("method") == method and predicate(value.get("params", {})):
                    return self.pending.pop(index)["params"]
            value = self.receive(deadline)
            if value.get("method") == method and predicate(value.get("params", {})):
                return value["params"]
            self.pending.append(value)
            if len(self.pending) > 2000:
                raise ActionError("Codex 返回过多事件，操作已停止。", 502)

    def initialize(self):
        self.client_info = self.request("initialize", {"clientInfo": {"name": "agent_monitor_accounts", "version": "1"},
                                   "capabilities": {"experimentalApi": True}}, time.monotonic() + 20)
        self.send({"method": "initialized"})

    def rejections(self, thread_id, turn_id):
        """Keep terminal refusal evidence even when turn/completed never arrives."""
        failures = {}
        for failure in send_failure.terminal_errors(self.pending, thread_id, turn_id):
            key = restriction_key(failure)
            if key:
                failures[key] = failure
        return list(failures.values())

    def interrupt(self, force=False):
        # The worker retains pipe/selector ownership. Only signal its child here
        # so a blocked protocol write can return and reach that worker's finally.
        with self.process_guard:
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL if force else signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def close(self):
        self.selector.close()
        with self.process_guard:
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self.process.wait(timeout=2)
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass  # the peer may have died with an unfinished buffered write


def quota_reading(result, account_id, *, on_windows=None):
    from agent_monitor.quota.codex_quota import decode
    try:
        return decode(result, account_id, on_windows=on_windows)
    except ValueError as exc:
        raise ActionError(str(exc), 502) from None


def retain_quota(record):
    readings = [(record.get(key) or {}).get(phase)
                for key in ("operation", "batch_result") for phase in ("after", "before")]
    readings.append(record.get("last_quota"))
    readings = [reading for reading in readings if reading is not None]
    if readings:
        record["last_quota"] = max(readings, key=lambda reading: datetime.fromisoformat(reading["observed_at"].replace("Z", "+00:00")))


def post_send_quota_pending(record, pause):
    """Only the quota read following this confirmed, completed message is missing."""
    op = record.get("operation") or {}
    source = (pause or {}).get("source") or {}
    return bool(op.get("id") and source.get("operation_id") == op["id"]
                and source.get("profile_id") == record["id"] and source.get("action") == "send"
                and pause.get("reason") in {"quotaReadFailed", "quotaRefreshFailed"} and op.get("stage") == "partial"
                and op.get("refresh_only") is False and not op.get("login_only")
                and op.get("message_status") == "succeeded" and op.get("quota_status") == "failed")


def pre_send_quota_pending(record, pause):
    """Bind a definitely unsent message to its original failed quota RPC."""
    op = record.get("operation") or {}
    source = (pause or {}).get("source") or {}
    diag = op.get("diagnostics") or {}
    in_scope = op.get("batch_id") or (op.get("retry_of") and send_recovery.latest(record, record.get("batch_result")) is op)
    return bool(op.get("id") and in_scope and op.get("refresh_only") is False
                and not op.get("login_only") and op.get("stage") == "failed"
                and op.get("message_status") == "not_sent" and op.get("quota_status") == "not_read"
                and (op.get("failure") or {}).get("stage") == "checking"
                and diag.get("last_request") == "account/rateLimits/read"
                and (diag.get("rpc_failure") or {}).get("stage") == "quota_read"
                and pause and pause.get("reason") in {"operationFailed", "sendPreflightQuotaFailed"}
                and source == {"action": "send", "profile_id": record.get("id"), "operation_id": op["id"]})


def send_quota_pending(record, pause):
    return pre_send_quota_pending(record, pause) or post_send_quota_pending(record, pause)


def recoverable_quota_operation(record, state, *, allow_post_send):
    return (codex_quota.matches_quota_operation(record, state)
            or (allow_post_send and send_quota_pending(record, state.get("pause"))))


def quota_admission(record):
    op = record.get("operation") or {}
    proof = op.get("recovery_admission") or {}
    recovery = op.get("recovery") or {}
    reading = op.get("candidate_quota") or {}
    if (op.get("login_only") and op.get("stage") in {"saving", "interrupted"}
            and op.get("id") and proof.get("operation_id") == op["id"]
            and proof.get("pause_id") == recovery.get("pause_id") and proof.get("active_id") and proof.get("probe_id")
            and reading.get("observed_at") and proof.get("observed_at") == reading["observed_at"]
            and recovery.get("account_id") == record.get("account_id")
            and recovery.get("account_label", "").casefold() == record["email"].casefold()
            and recovery.get("operation_id") == (recovery.get("original_operation") or {}).get("id")):
        return proof
    return None


def peer_finished(proof):
    if proof.get("peer_closed") is True:
        return True
    # A PID that is still live or has been reused cannot prove cleanup.
    pid = proof.get("peer_pid")
    if type(pid) is int and pid > 1:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (PermissionError, OverflowError):
            pass
    return False


def local_commit_state(record, state):
    """Project only an interrupted, positively completed upstream lease as local work."""
    proof = quota_admission(record)
    pause = state.get("pause") or {}
    if (not proof or record["operation"]["stage"] != "interrupted" or not peer_finished(proof)
            or (state.get("active") or {}).get("id") != proof["active_id"]
            or pause.get("id") != proof["pause_id"] or (pause.get("probe_attempt") or {}).get("id") != proof["probe_id"]):
        return state
    checkpoint = {"profile_id": record["id"], "operation_id": proof["operation_id"],
                  "observed_at": proof["observed_at"], "probe_id": proof["probe_id"]}
    projected = {**state, "pause": {**pause, "local_commit": checkpoint}}
    projected.pop("active")
    return projected


def shared_request_phase(controls, state):
    """Distinguish a known read awaiting cleanup from an unconfirmed upstream result."""
    active = state.get("active") or {}
    owner = active.get("recovery_profile")
    try:
        if str(uuid.UUID(owner)) != owner:
            return None
        directory = controls.root.parent / "codex-accounts" / owner
        if directory.is_symlink():
            return None
        record = json.loads((directory / "profile.json").read_text())
        proof = quota_admission(record)
        if record["id"] == owner and proof and proof.get("shared_active_id") == active["id"]:
            return "finished" if peer_finished(proof) else "cleanup"
        return None
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None


class Manager:
    def __init__(self, root, rpc_factory=Rpc):
        self.root = Path(root)
        self.rpc_factory = rpc_factory
        self.guard = threading.RLock()
        self.jobs = {}
        self.stopping = False
        self.slots = threading.BoundedSemaphore(1)
        self.controls = Controls(self.root.parent / "upstream_controls")
        self.login_slot = threading.BoundedSemaphore(1)
        self.browser_slot = threading.BoundedSemaphore(1)
        self.login_generation = 0
        self.start_interval = START_INTERVAL_SECONDS
        self.next_start = 0
        self.start_guard = threading.Lock()
        self.batch_routes = {}

    def open_rpc(self, directory, job):
        # All initial and recovery peers share this lane. Do not hold the state
        # guard while waiting, so cancel/status/release remain responsive.
        while not job["cancelled"].is_set():
            if self.start_guard.acquire(timeout=.1):
                try:
                    delay = max(0, self.next_start - time.monotonic())
                    if job["cancelled"].wait(delay):
                        raise Cancelled("操作已取消。")
                    with self.guard:
                        if job["cancelled"].is_set():
                            raise Cancelled("操作已取消。")
                        self.next_start = time.monotonic() + self.start_interval
                        route = job.get("network_route")
                        try:
                            with network_policy.using_route((job.get("browser") or route).endpoint if route else None):
                                rpc = self.rpc_factory(directory, job["cancelled"])
                        except client_network.NetworkError as exc:
                            raise ActionError(str(exc), exc.status, "clientNetworkDisconnected") from None
                        job["rpc"] = rpc
                        return rpc
                finally:
                    self.start_guard.release()
        raise Cancelled("操作已取消。")

    def restrict(self, directory, record, failure):
        key = restriction_key(failure)
        if key:
            record.setdefault("restrictions", {}).setdefault(key, {
                "category": failure["category"], "created_at": now()})
            self.save(directory, record)

    @staticmethod
    def apply_quota_permission(record, reading, *, explicit=False, observed_at=None):
        if quota_denied(reading):
            hold = record.setdefault("restrictions", {}).setdefault("quota", {
                "category": "usageLimitExceeded", "created_at": observed_at or now()})
            hold.setdefault("reading", copy.deepcopy(reading))
        elif explicit and reading.get("codex_quota_available") and reading.get("ordinary_usage_allowed") is True:
            record.get("restrictions", {}).pop("quota", None)
            if record.get("quota_clearance"):
                record["quota_clearance"]["needs_recheck"] = False
        else:
            return False
        return True

    def observe_permission(self, directory, record, reading, *, explicit=False):
        if self.apply_quota_permission(record, reading, explicit=explicit):
            self.save(directory, record)

    @staticmethod
    def check_restrictions(record):
        if record.get("disabled"):
            raise ActionError("此账号已由用户停用，未发出上游请求。", 409, "accountDisabled")
        restrictions = record.get("restrictions", {})
        for key in RESTRICTION_DETAILS:
            if key in restrictions and not (key == "quota" and (record["operation"]["refresh_only"] or record["operation"].get("login_only") or expired_quota_hold(record))):
                raise ActionError(RESTRICTION_DETAILS[key], 409, "locallyPaused")

    def directory(self, profile_id):
        try:
            if str(uuid.UUID(profile_id)) != profile_id:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ActionError("账号标识无效。")
        directory = self.root / profile_id
        if directory.is_symlink() or not (directory / "profile.json").is_file():
            raise ActionError("未找到这个账号。", 404)
        return directory

    @staticmethod
    def _stored_record(directory):
        try:
            record = json.loads((directory / "profile.json").read_text())
        except (OSError, ValueError):
            raise ActionError("账号记录无法读取，请检查服务主机的状态目录。", 500)

        return record

    def read(self, directory, *, profile_locked=False):
        record = self._stored_record(directory)
        # The controls receipt commits publication. If the process stopped before
        # the profile rename, reconstruct that projection from its saved candidate.
        op = record.get("operation") or {}
        recovery = op.get("recovery") or {}
        if op.get("login_only") and op.get("candidate_quota") and recovery.get("original_operation"):
            controls = (account_holds.controls(self.root.parent, record.get("account_id"), record["email"])
                        if recovery.get("pause_scope") == "account" else self.controls)
            marker = (controls.read("codex").get("profile_commits") or {}).get(record["id"]) or {}
            if (marker.get("id") == op["id"] and marker.get("operation_id") == recovery["original_operation"]["id"]
                    and marker.get("observed_at") == op["candidate_quota"].get("observed_at") and marker.get("pause_id")
                    and recovery.get("account_id") == record.get("account_id")
                    and recovery.get("account_label", "").casefold() == record["email"].casefold()):
                candidate = self.completed_reauthorization(record, {**recovery, "pause_id": marker["pause_id"]},
                                                           op["candidate_quota"])
                try:
                    with nullcontext() if profile_locked else lock_file(directory / ".lock"):
                        latest = json.loads((directory / "profile.json").read_text())
                        if latest != record:
                            return latest
                        write_record(directory / "profile.json", candidate)
                except ActionError as exc:
                    if exc.status != 409:
                        raise
                except OSError as exc:
                    diagnostic_evidence.monitor.record_failure("recovery_commit", exc)
                return candidate
        return record

    @staticmethod
    def prepare_saved_record(record):
        retain_quota(record)
        operation = record.get("operation")
        if operation and operation.get("quota_batch_id"):
            record["quota_batch_result"] = copy.deepcopy(operation)

    def save(self, directory, record):
        self.prepare_saved_record(record)
        write_record(directory / "profile.json", record)

    @staticmethod
    def _validate_identity(email, account_id):
        if not isinstance(email, str) or len(email) > 254 or email != email.strip() or "@" not in email or any(c.isspace() for c in email):
            raise ActionError("请输入有效的账号邮箱。")
        if account_id is not None and (not isinstance(account_id, str) or not account_id or len(account_id) > 256):
            raise ActionError("工作区标识无效。")

    def add(self, email, account_id=None):
        self._validate_identity(email, account_id)
        with self.guard:
            private_dir(self.root)
            with lock_file(self.root / ".catalog.lock"):
                matches = []
                for path in self.root.glob("*/profile.json"):
                    record = self.read(path.parent)
                    if record["email"].casefold() == email.casefold() and (account_id is None or record.get("account_id") in (None, account_id)):
                        matches.append((path.parent, record))
                if len(matches) > 1:
                    raise ActionError("这个邮箱有多个工作区，请在下方对应账号卡片上操作。", 409)
                if matches:
                    directory, record = matches[0]
                    if account_id is not None and record.get("account_id") is None:
                        with lock_file(directory / ".lock"):
                            record["account_id"] = account_id
                            self.save(directory, record)
                    return self.view(directory)
                profile_id = str(uuid.uuid4())
                directory = private_dir(self.root / profile_id)
                self.save(directory, {"id": profile_id, "email": email, "account_id": account_id, "operation": None})
                return self.view(directory)

    def current_record(self, directory):
        record = self.read(directory)
        operation = record.get("operation")
        job = self.jobs.get(record["id"])
        if operation and operation["stage"] in ACTIVE and not job:
            try:
                with lock_file(directory / ".lock"):
                    # The worker may have completed between the first read and lock acquisition.
                    record = self.read(directory)
                    operation = record.get("operation")
                    if operation and operation["stage"] in ACTIVE:
                        operation.update(stage="interrupted", detail="上次操作已中断；不会自动重发，请查看消息结果。")
                        self.save(directory, record)
            except ActionError as exc:
                if exc.status != 409:
                    raise
        return record

    def view(self, directory):
        return diagnostic_evidence.protect_saved_errors(self._current_view(directory))

    def _current_view(self, directory):
        record = self.current_record(directory)
        return self._account_view(directory, record, self.jobs.get(record["id"]))

    def _account_view(self, directory, record, job):
        if job and job.get("staged_record"):
            record = job["staged_record"]
        operation = record.get("operation")
        result = copy.deepcopy(record)
        # Upgrade the display only. Do not rewrite a historical operation or
        # infer a provider from a legacy category or HTTP status.
        for key in ("operation", "batch_result", "last_send_retry"):
            saved = result.get(key) or {}
            failure = saved.get("failure") or {}
            category = failure.get("category")
            if (saved.get("message_status") == "failed" and failure.get("stage") == "sending"
                    and not failure.get("summary") and isinstance(category, str)
                    and category in send_failure.TURN_FAILURES):
                failure["summary"] = send_failure.describe(failure)
        result["restriction_messages"] = {key: text for key, text in RESTRICTION_DETAILS.items()
                                          if key in record.get("restrictions", {})}
        result["restriction_details"] = list(result["restriction_messages"].values())
        result["quota_hold_revision"] = quota_hold_revision(record)
        result["has_credentials"] = (directory / "codex/auth.json").is_file()
        local = account_holds.controls(self.root.parent, record.get("account_id"), record["email"]).read("codex")
        result["account_quota_pause"] = local.get("pause")
        stale_credential = account_holds.rejected_credential(self.root.parent, directory / "codex/auth.json")
        unavailable_hold = account_holds.unreadable_credential_holds(self.root.parent)
        if unavailable_hold:
            message = "账号凭据保护记录无法核实，请先修复本机保护状态。"
            result["restriction_messages"]["credential_protection"] = message
            result["restriction_details"].append(message)
        result["login_required"] = bool(
            not result["has_credentials"] or (stale_credential and not local.get("pause"))
            or record.get("login_required")
            or (operation and (operation.get("failure") or {}).get("category") == "needsLogin")
        )
        result["busy"] = bool(job) or bool(operation and operation["stage"] in ACTIVE)
        result["quota_query_allowed"] = not (result["login_required"] or result.get("disabled") or local.get("pause") or stale_credential or unavailable_hold
            or any(key in record.get("restrictions", {})
                   for key in ("authentication", "unknown", "rate_limit", "login_rate_limit")))
        if job and operation and operation["stage"] == "login":
            result["operation"].update(job.get("authorization", {}))
            browser = job.get("browser")
            if browser and browser.received:
                if browser.want_egress:
                    result["operation"].pop("browser_authorization_url", None)
                result["operation"]["browser_confirmation_required"] = browser.needs_confirmation
        return result

    def discover(self, entries):
        """Materialize private profiles from metadata, without authorizing or sending."""
        return self._eligible(entries, self.add)

    @staticmethod
    def _eligible(entries, resolve):
        ids, unavailable = set(), []
        for entry in entries:
            if entry.get("account_state") != "known":
                continue
            email, account_id = entry.get("account_label"), entry.get("account_id")
            if not account_id:
                continue
            try:
                account = resolve(email, account_id)
            except ActionError as exc:
                if exc.status != 400:
                    raise
                unavailable.append({"account_id": account_id,
                                    "detail": "登录记录缺少有效邮箱或工作区标识，请在来源机器登录并刷新账号记录。"})
                continue
            ids.add(account["id"])
        return ids, unavailable

    def observed(self, entries):
        """Return cards only when the normal directory needs no repair, discovery or settlement."""
        with self.guard:
            state = self.controls.read("codex")
            if state.get("active") or self.controls._can_reassess("codex", state):
                raise ActionError("账号操作尚未结算，未更改控制记录。", 409)
            cards = []
            for path in sorted(self.root.glob("*/profile.json")):
                if path.is_symlink() or path.parent.is_symlink():
                    raise ActionError("无法核对原账号。", 409)
                record = self._stored_record(path.parent)
                op = record.get("operation") or {}
                if (self.directory(record["id"]) != path.parent or self.jobs.get(record["id"])
                        or op.get("stage") in ACTIVE or op.get("candidate_quota")):
                    raise ActionError("账号档案或操作状态尚未核实，未更改记录。", 409)
                cards.append(self._account_view(path.parent, record, None))

            def existing(email, account_id):
                self._validate_identity(email, account_id)
                matches = [a for a in cards if a["email"].casefold() == email.casefold()
                           and a.get("account_id") in (None, account_id)]
                if len(matches) != 1 or matches[0].get("account_id") != account_id:
                    raise ActionError("登录目录与现有档案不能一一对应，未创建或修改账号。", 409)
                return matches[0]

            ids, unavailable = self._eligible(entries, existing)
            return {**self._cards(cards, ids, time.time(), observed_state=state),
                    "unavailable_accounts": unavailable}

    def list(self, eligible_ids=None):
        with self.guard:
            operator_checked_at = time.time()
            accounts = [self._current_view(path.parent) for path in sorted(self.root.glob("*/profile.json"))]
            return self._cards(accounts, eligible_ids, operator_checked_at)

    def _cards(self, accounts, eligible_ids, operator_checked_at, *, observed_state=None):
        saved = {account["id"]: account for account in accounts} if observed_state is not None else None
        shared = observed_state if saved is not None else self.controls.current("codex")
        batch = self.read_batch()
        if batch:
            by_id = {account["id"]: account for account in accounts}
            batch["items"] = [{"profile_id": pid, "operation": self.batch_operation(by_id[pid], batch["id"])}
                              for pid in batch.pop("profile_ids")]
        if eligible_ids is not None:
            retained = {item["profile_id"] for item in batch["items"]} if batch else set()
            accounts = [account for account in accounts
                        if account["id"] in eligible_ids | retained or account["busy"]]
            for account in accounts:
                account["eligible"] = account["id"] in eligible_ids
        for item in (batch or {}).get("items", []):
            account, original = by_id[item["profile_id"]], item["operation"]
            retry = send_recovery.latest(account, original)
            if retry:
                account["send_retry_result"] = retry
            binding = self._send_action(account, batch, original, shared)
            if binding:
                account["send_recovery"] = binding
            elif shared.get("active") and not shared.get("pause") and send_recovery.reviewable(original):
                # An automatic query can briefly own the shared channel.
                # Withhold authority until a fresh read observes an idle owner.
                if self._send_action(account, batch, original, {**shared, "active": None}):
                    account["send_retry_waiting"] = True
        # Bind confirmation to the actual stored failure above. Two legacy
        # values can have the same safe display and still require a new review.
        return diagnostic_evidence.protect_saved_errors({
            "accounts": accounts, "operator_checked_at": operator_checked_at, "message": MESSAGE, "batch": batch,
            "quota_batch": self.quota_batch_view(saved), "upstream_pause": shared.get("pause")})

    @staticmethod
    def _send_action(card, batch, original, shared):
        blocked = "quota" in (card.get("restrictions") or {}) and not expired_quota_hold(card)
        return send_recovery.action(card, batch, original, shared, quota_blocked=blocked)

    def read_quota_batch(self):
        try:
            return json.loads((self.root / "quota-batch.json").read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise ActionError("配额批次记录无法读取，请检查服务主机状态。", 500) from None

    def quota_batch_view(self, saved=None):
        batch = self.read_quota_batch()
        if batch is None:
            return None
        items = []
        for pid in batch.pop("profile_ids"):
            account = self.view(self.directory(pid)) if saved is None else saved[pid]
            op = account.get("quota_batch_result")
            if not op or op.get("quota_batch_id") != batch["id"]:
                op = None
            items.append({"profile_id": pid, "operation": op,
                          "query_allowed": account["quota_query_allowed"],
                          "disabled": bool(account.get("disabled"))})
        batch["items"] = items
        return batch

    def recovery_network_context(self, profile_id):
        """Safe selected-network snapshot, anchored to the original quota task."""
        record = self.read(self.directory(profile_id))
        operation = record.get("operation") or {}
        operation = (operation.get("recovery") or {}).get("original_operation") or operation
        context = copy.deepcopy(operation.get("network_context") or {})
        device = context.get("device")
        if not device and operation.get("quota_batch_id"):
            batch = self.read_quota_batch() or {}
            if batch.get("id") == operation["quota_batch_id"] and profile_id in batch.get("profile_ids", []):
                device = copy.deepcopy(batch.get("network_device"))
        if not device and operation.get("batch_id") and not operation.get("refresh_only"):
            batch = self.read_batch() or {}
            if batch.get("id") == operation["batch_id"] and profile_id in batch.get("profile_ids", []):
                device = copy.deepcopy(batch.get("network_device"))
        return {"operation_id": operation.get("id"), "quota_batch_id": operation.get("quota_batch_id"),
                "device": device, "preview": context.get("preview")}

    @staticmethod
    def selected_network(route, operation):
        preview = getattr(route, "approval_context", None)
        device = {"id": route.id, "label": route.label}
        fingerprint = getattr(getattr(route, "_route", None), "recovery_device_fingerprint", None)
        if isinstance(fingerprint, str):
            device["recovery_device_fingerprint"] = fingerprint
        return {"operation_id": operation.get("id"), "quota_batch_id": operation.get("quota_batch_id"),
                "device": device,
                "preview": copy.deepcopy(preview) if isinstance(preview, dict) else None}

    def reauthorization_binding(self, record, state, *, pause_scope=None, verify_saved=False):
        if verify_saved:
            return (codex_quota.saved_login_binding(record, state, self.controls.current("codex"),
                self.directory(record["id"]) / "codex/auth.json") if pause_scope == "account" else None)
        binding = codex_quota.reauthorization_context(record, state)
        if binding and pause_scope == "account" and codex_quota.managed_quota_replacement(
                record, state, self.directory(record["id"]) / "codex/auth.json"):
            return None
        if not binding and pause_scope == "account" and (record.get("operation") or {}).get("login_only"):
            shared = self.controls.current("codex")
            path = self.directory(record["id"]) / "codex/auth.json"
            permit = browser_permit.eligible(record, state, shared, path, self.controls)
            binding = permit["binding"] if permit else codex_quota.interrupted_login_binding(record, state, shared, path)
        return binding

    def matches_recovery_task(self, record, state, operation_id, *, mode=None, pause_scope=None):
        if pause_scope == "account" and mode in {"renew_auth", "reauthorize"} and codex_quota.managed_quota_replacement(
                record, state, self.directory(record["id"]) / "codex/auth.json"):
            return False
        if mode in {"reauthorize", "verify_login"} and (record.get("operation") or {}).get("login_only"):
            binding = self.reauthorization_binding(record, state, pause_scope=pause_scope, verify_saved=mode == "verify_login")
            return bool(binding and binding["operation_id"] == operation_id)
        return ((record.get("operation") or {}).get("id") == operation_id
                and recoverable_quota_operation(record, state, allow_post_send=not mode and not pause_scope))

    def bind_recovery_network(self, profile_id, operation_id, pause_id, expected, route, *, pause_scope=None, mode=None):
        """CAS the previewed task context; no credentials or capability is stored."""
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                operation = record.get("operation") or {}
                current = self.recovery_network_context(profile_id)
                controls = (account_holds.controls(self.root.parent, record.get("account_id"), record["email"])
                            if pause_scope == "account" else self.controls)
                state = controls.read("codex")
                if state.get("active") or (state.get("pause") or {}).get("probe_attempt"):
                    raise ActionError("已有操作占用，请更新状态核对。", 409, "operation_busy")
                if (current != expected or not self.matches_recovery_task(record, state, operation_id,
                        mode=mode, pause_scope=pause_scope)
                        or (state.get("pause") or {}).get("id") != pause_id):
                    raise ActionError("原配额任务、暂停或网络选择已变化，请更新状态后重新确认。", 409, "task_changed")
                route.require()
                if pre_send_quota_pending(record, state.get("pause")) and not same_send_device(current.get("device"), route):
                    raise ActionError("请连接原批次的出站设备并重新确认出口。", 409)
                if operation.get("login_only") or send_quota_pending(record, state.get("pause")):
                    # Retain the completed send or interrupted login and its route
                    # evidence. The new operation owns the fresh confirmation.
                    return self.selected_network(route, operation)
                operation["previous_network_context"] = current
                operation["network_context"] = self.selected_network(route, operation)
                self.save(directory, record)
                return copy.deepcopy(operation["network_context"])

    def quota_pending(self, eligible_ids):
        batch = self.quota_batch_view()
        return [item["profile_id"] for item in (batch or {}).get("items", [])
                if item["profile_id"] in eligible_ids and item["query_allowed"]
                and (item.get("operation") or {}).get("stage") != "succeeded"]

    @staticmethod
    def receipt_result(rec, op):
        op = op or {}
        reading = op.get("after") or {}
        return dict(member=send_recovery.member(rec), operation=receipt_digest(op.get("id")),
                    message=op.get("message_status"), quota=op.get("quota_status"),
                    stage=op.get("stage"), recovered=receipt_digest(op.get("recovery_pause_id")),
                    observed_at=reading.get("observed_at"),
                    quota_limited=("quota" in (rec.get("restrictions") or {}) and not expired_quota_hold(rec)))

    def stored_receipts(self, management_machine=None):
        """A passive audit must not discover accounts, finalize jobs or settle a pause."""

        with self.guard:
            state = self.controls.read("codex")
            pause = state.get("pause") or {}
            source = pause.get("source") or {}
            batch = self.read_batch() or {}
            profiles = batch.get("profile_ids", [])
            if len(set(profiles)) != len(profiles) or (batch and not (batch.get("id") and profiles)):
                raise ActionError("发送批次无法核实。", 409)
            last = state.get("last_recovery") or {}
            request = last.get("request") or {}
            records = {}
            for pid in dict.fromkeys([*profiles, source.get("profile_id")]):
                if pid is None:
                    continue
                directory = self.directory(pid)
                if (directory / "profile.json").is_symlink():
                    raise ActionError("无法核对原账号。", 409)
                record = self._stored_record(directory)
                if record.get("id") != pid:
                    raise ActionError("原账号已变化。", 409)
                records[pid] = record

            result = self.receipt_result
            items = [result(records[pid], self.batch_operation(records[pid], batch["id"])) for pid in profiles]
            for pid, item in zip(profiles, items):
                rec = records[pid]
                original = self.batch_operation(rec, batch["id"])
                if not send_recovery.reviewable(original):
                    continue
                retry = send_recovery.latest(rec, original)
                link = (retry or {}).get("retry_of") or {}
                released = link.get("original_pause_id") or send_recovery.acknowledged(rec, original, state)
                conflict = send_recovery.conflicting_retry(rec, original, retry)
                if send_recovery.account_only_failure(original):
                    item["account_only_failure"] = True
                if released or retry or conflict:
                    proof = dict(member=item["member"], operation=item["operation"], batch=receipt_digest(batch["id"]),
                                 pause=receipt_digest(released))
                    if conflict:
                        proof["retry_conflict"] = True
                    elif retry:
                        proof.update(retry=result(rec, retry), attempts=link.get("attempt"),
                                     target_operation=receipt_digest(link.get("failed_id")),
                                     target_pause=receipt_digest(link.get("pause_id")))
                        if link.get("account_only") is True:
                            proof["target_account_only"] = True
                        if send_recovery.account_only_failure(retry):
                            proof["retry"]["account_only_failure"] = True
                        if send_recovery.reviewable(retry):
                            acknowledged = send_recovery.acknowledged(rec, retry, state)
                            if acknowledged:
                                proof["released_pause"] = receipt_digest(acknowledged)
                    item["send_recovery"] = proof
            origin = None
            pid = source.get("profile_id")
            if pid and source.get("operation_id"):
                operation = records[pid].get("operation") or {}
                if operation.get("id") == source["operation_id"]:
                    origin = result(records[pid], operation)
                    if pre_send_quota_pending(records[pid], pause):
                        origin["pre_send_quota"] = True
            # An older recovery is not evidence that the current pause has cleared.
            recovery = None
            if (last.get("ok") is True and request.get("pause_id")
                    and (last.get("original_pause") or {}).get("id") == request["pause_id"]):
                from agent_monitor.accounts.upstream_controls import recovery_machine
                machine = recovery_machine(last, management_machine)
                recovery = dict(pause=receipt_digest(request["pause_id"]), operation=receipt_digest(request.get("operation_id")),
                                machine=machine, observed_at=last.get("observed_at"))
                pid = (request.get("profile") or "").removeprefix("monitor-")
                if request.get("operation_id") and pid:
                    try:
                        directory = self.directory(pid)
                        if not (directory / "profile.json").is_symlink():
                            rec = records.get(pid) or self._stored_record(directory)
                            op = rec.get("operation") or {}
                            if rec.get("id") == pid:
                                saved = rec.get("last_send_preflight_receipt") or {}
                                if (saved.get("operation") == recovery["operation"]
                                        and saved.get("recovered") == recovery["pause"]):
                                    recovery["result"] = saved
                                elif op.get("id") == request["operation_id"]:
                                    recovery["result"] = result(rec, op)
                    except ActionError:
                        pass  # A forgotten profile cannot substantiate the recovery.
            if self.read_batch() != (batch or None) or self.controls.read("codex") != state:
                raise ActionError("核对期间状态发生变化，请重新读取。", 409)
            return dict(pause=receipt_digest(pause.get("id")), action=source.get("action"), origin=origin,
                        operation=receipt_digest(source.get("operation_id")), active=bool(state.get("active")),
                        batch=receipt_digest(batch.get("id")), items=items, recovery=recovery)

    def read_batch(self):
        path = self.root / "batch.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            raise ActionError("批次记录无法读取，请检查服务主机的状态目录。", 500)

    @staticmethod
    def batch_operation(record, batch_id):
        for key in ("operation", "batch_result"):
            operation = record.get(key)
            if operation and operation.get("batch_id") == batch_id:
                return operation
        return None

    def prepare(self, profile_id, *, published_id=None, batch_id=None, refresh_only=False, login_only=False, login_recovery=None, verify_saved=False, defer_recovery=False):
        if self.stopping:
            raise ActionError("服务正在停止，请稍后重试；本次未启动账号操作。", 503)
        directory = self.directory(profile_id)
        if profile_id in self.jobs:
            raise ActionError("这个账号已有操作正在进行。", 409)
        lock = lock_file(directory / ".lock")
        try:
            record = self.read(directory)
            if record.get("restore_login") and (not login_only or verify_saved):
                raise ActionError("找回的账号需要重新登录。请先在原账号行完成官方授权。", 409, "needsLogin")
            original_record = copy.deepcopy(record)
            record.pop("last_recovery_refusal", None)
            recovery = None
            local = account_holds.controls(self.root.parent, record.get("account_id"), record["email"]).read("codex")
            local_pause = local.get("pause")
            selected_recovery = (login_recovery and login_recovery.get("pause_scope") == "account"
                                 and local_pause and login_recovery.get("pause_id") == local_pause.get("id"))
            if local.get("active") or (local_pause and not selected_recovery):
                raise ActionError("此账号仍有配额暂停，请通过“修复登录”继续；原失败操作保留。", 409, "locallyPaused")
            if login_recovery is not None:
                selected_controls = (account_holds.controls(self.root.parent, record.get("account_id"), record["email"])
                                     if login_recovery.get("pause_scope") == "account" else self.controls)
                state = selected_controls.read("codex")
                binding = self.reauthorization_binding(record, state, pause_scope=login_recovery.get("pause_scope"), verify_saved=verify_saved)
                if binding and login_recovery.get("pause_scope") == "account":
                    binding["pause_scope"] = "account"
                if (not login_only or not binding or binding != login_recovery
                        or state.get("active") or (state.get("pause") or {}).get("probe_attempt")):
                    raise ActionError("重新授权的账号、原配额任务或暂停已变化，未发出请求。", 409)
                codex_quota.check_identity(directory / "codex/auth.json", record["account_id"], record["email"])
                previous_op = record["operation"]
                interrupted = previous_op.get("login_only")
                original = previous_op["recovery"]["original_operation"] if interrupted else previous_op
                recovery = {**binding, "original_operation": copy.deepcopy(original),
                            "previous_recovery": copy.deepcopy(state["last_recovery"])}
                if verify_saved:
                    recovery["mode"] = "verify_login"
                if interrupted:
                    recovery["interrupted_login"] = {k: copy.deepcopy(v) for k, v in previous_op.items() if k != "recovery"}
                before_access = json.loads((directory / "codex/auth.json").read_text()).get("tokens", {}).get("access_token")
                before_access = before_access if isinstance(before_access, str) else None
            retain_quota(record)
            previous = record.get("operation")
            if previous and (previous.get("failure") or {}).get("category") == "needsLogin":
                record["login_required"] = True
            if previous and previous.get("failure") and previous["failure"].get("category") != "locallyPaused":
                record.setdefault("last_failure", copy.deepcopy(previous))
            if (previous and previous.get("message_status") == "unknown"
                    and record.get("reviewed_operation_id") != previous.get("id")):
                record.setdefault("restrictions", {}).setdefault("unknown", {
                    "category": "unknown", "created_at": now()})
                record.setdefault("last_failure", copy.deepcopy(previous))
            if previous and published_id and previous.get("batch_id") == published_id:
                record["batch_result"] = previous
            if previous and previous.get("retry_of"):
                record["last_send_retry"] = previous
            record["operation"] = {"id": str(uuid.uuid4()), "stage": "queued", "started_at": now(),
                                   "refresh_only": refresh_only, "login_only": login_only, "message_status": "not_sent",
                                   "quota_status": "not_read", "detail": "已排队，等待处理。"}
            if recovery:
                record["operation"]["recovery"] = recovery
            if batch_id:
                record["operation"]["batch_id"] = batch_id
                # A retry replaces the result of that same batch; keep one authority.
                if (record.get("batch_result") or {}).get("batch_id") == batch_id:
                    record.pop("batch_result")
            if not defer_recovery:
                self.save(directory, record)
            return directory, record, {"cancelled": threading.Event(), "done": threading.Event(), "authorization": {},
                                       "original_record": original_record,
                                       "login_generation": self.login_generation, "login_recovery": recovery,
                                       "verify_saved": verify_saved,
                                       "login_access_before": before_access if recovery else None}, lock
        except Exception:
            lock.close()
            raise

    @staticmethod
    def rollback_prepared(prepared):
        """Restore unlaunched records while their preparation locks remain held."""
        try:
            for directory, _, job, _ in prepared:
                write_record(directory / "profile.json", job["original_record"])
        finally:
            for *_, lock in prepared:
                lock.close()

    def launch(self, prepared):
        directory, record, job, lock = prepared
        profile_id = record["id"]
        self.jobs[profile_id] = job
        thread = threading.Thread(target=self.run, args=prepared, daemon=True, name="codex-account-" + profile_id)
        job["thread"] = thread
        try:
            thread.start()
        except Exception:
            self.jobs.pop(profile_id, None)
            try:
                if job.get("login_recovery"):
                    write_record(directory / "profile.json", job["original_record"])
                    raise RecoveryNotStarted("本机恢复任务未能启动，原任务和暂停已保留。", 503)
                self.update(directory, record, stage="failed", detail="未能启动操作；消息未发送，可重试。")
            finally:
                lock.close()
                job["done"].set()

    def start(self, profile_id, *, refresh_only=False, login_only=False, network_route=None):
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(self.root / ".catalog.lock"):
                batch = self.read_batch()
                if not refresh_only and not login_only and batch and profile_id in batch["profile_ids"]:
                    raise ActionError("这个账号已纳入当前批次。请使用「继续未发送账号」或明确开始新一轮，避免重复发送。", 409)
                if network_route:
                    network_route.require()
                prepared = self.prepare(profile_id, refresh_only=refresh_only, login_only=login_only,
                                        published_id=batch["id"] if batch else None)
                if network_route:
                    prepared[2]["network_route"] = network_route
                    prepared[1]["operation"]["network_context"] = self.selected_network(network_route, prepared[1]["operation"])
                    self.save(directory, prepared[1])
                self.launch(prepared)
                return self.view(directory)

    def start_reauthorization(self, profile_id, binding, *, publication, network_route=None, verify_saved=False, request_id=None):
        """Explicit same-task recovery using the confirmed device when selected."""
        if not callable(publication):
            raise RecoveryNotStarted("缺少正常配额页面的发布通道，未开始重新授权。", 409)
        with self.guard, ExitStack() as locks:
            prepared = None
            try:
                locks.enter_context(lock_file(self.root / ".catalog.lock"))
                if network_route is None and (self.read(self.directory(profile_id)).get("operation") or {}).get("login_only"):
                    raise ActionError("继续设备授权前须重新确认出站设备和路由。", 409)
                if network_route:
                    network_route.require()
                if verify_saved and not isinstance(network_route, client_network.ConfirmedRoute):
                    raise ActionError("复验已保存凭据需要本次确认的设备出口。", 409)
                paired = isinstance(network_route, client_network.ConfirmedRoute)
                browser = paired and not verify_saved and browser_recovery.CAPABILITY in (network_route._route.capabilities or ())
                if paired and not verify_saved and not browser and (self.read(self.directory(profile_id)).get("operation") or {}).get("login_only"):
                    raise ActionError("原设备当前不支持浏览器授权回调。请核对配对 Mac 的连接端版本及其返回 Hub 的 SSH 配置，再从此卡继续。", 409)
                # The persisted operation remains the resumable authority until the
                # scoped probe passes its local handoff. Waiting jobs are visible in memory.
                deferred = browser or binding.get("pause_scope") == "account"
                prepared = self.prepare(profile_id, login_only=True, login_recovery=binding, verify_saved=verify_saved,
                                        defer_recovery=deferred)
                directory, record, job, _ = prepared
                shared = self.controls.current("codex")
                if (shared.get("pause") and binding.get("pause_scope") == "account"
                        and job["original_record"]["operation"].get("login_only")):
                    source = job["original_record"]
                    local = account_holds.controls(self.root.parent, source["account_id"], source["email"]).read("codex")
                    permit = browser_permit.eligible(source, local, shared, directory / "codex/auth.json", self.controls)
                    if not browser or not permit:
                        raise ActionError("共享暂停仍在，此操作未获有限浏览器恢复许可。", 409)
                    browser_permit.require_route(permit, source, network_route)
                    job["browser_permit"] = permit
                job["quota_publication"] = publication
                if request_id:
                    job["login_recovery"]["request_id"] = request_id
                if network_route:
                    job["network_route"] = network_route
                    record["operation"]["network_context"] = self.selected_network(network_route, record["operation"])
                if deferred:
                    job["staged_record"] = record
                if browser:
                    record["operation"]["login_method"] = "browser"
                    job.update(browser_staging=True,
                               browser_original_digest=codex_quota.credential_digest(directory / "codex/auth.json"))
                elif not deferred and (request_id or network_route):
                    self.save(directory, record)
            except (ActionError, Paused, client_network.NetworkError, ValueError, OSError) as exc:
                if prepared:
                    self.rollback_prepared([prepared])
                detail = "本机未能准备恢复操作，请检查本机状态。" if isinstance(exc, OSError) else str(exc)
                raise RecoveryNotStarted(detail, getattr(exc, "status", 409)) from exc
            self.launch(prepared)
            return self.view(directory)

    def browser_confirmation(self, profile_id, operation_id, route):
        with self.guard:
            job = self.jobs.get(profile_id)
            browser = job and job.get("browser")
            if (not browser or browser.operation_id != operation_id or not browser.needs_confirmation
                    or browser.route._route is not route or job["cancelled"].is_set()):
                raise ActionError("此浏览器授权未在等待本设备确认，请更新原账号卡片。", 409)
            return browser

    def completed_reauthorization(self, record, recovery, reading):
        verify_saved = recovery.get("mode") == "verify_login"
        login_operation_id = record["operation"]["id"]
        candidate = copy.deepcopy(record)
        candidate["last_failure"] = copy.deepcopy(recovery["original_operation"])
        candidate["operation"] = copy.deepcopy(recovery["original_operation"])
        candidate["operation"].update(stage="succeeded", after=reading, quota_status="observed",
            recovery_pause_id=recovery["pause_id"], reauthorization_operation_id=login_operation_id,
            recovery=copy.deepcopy(recovery),
            detail=("已使用保存的同账号凭据复验并保存配额，本次未重新授权或发送消息。" if verify_saved
                    else "官方重新授权后已取得新配额，本次未发送消息。"))
        candidate["operation"].pop("failure", None)
        candidate["operation"].pop("diagnostics", None)
        self.apply_quota_permission(candidate, reading, explicit=True, observed_at=reading["observed_at"])
        self.prepare_saved_record(candidate)
        return candidate

    def finish_reauthorization(self, directory, record, job, controls, locked_state, reading):
        # Caller owns the profile and provider locks through publication.
        recovery = job["login_recovery"]
        verify_saved = recovery.get("mode") == "verify_login"
        state = controls.read("codex")
        if job["cancelled"].is_set():
            raise Cancelled("操作已取消，暂停保留。")
        if ((state.get("pause") or {}).get("id") != recovery["pause_id"]
                or state.get("active") != locked_state.get("active")
                or (state.get("pause") or {}).get("probe_attempt") != locked_state["pause"].get("probe_attempt")):
            raise ActionError("恢复状态已变化，配额结果未结清暂停。", 409)
        self.check_restrictions(record)
        from agent_monitor.quota import quota_service, quota_applicability
        if not quota_applicability.current_window(reading):
            raise ActionError("复验未返回当前有效配额窗口，暂停保留。", 502)
        from parsers.accounts import Account
        cache_path = self.root.parent / "quota_snapshot.json"
        quota_service.record_codex_reading(cache_path,
            Account(record["account_id"], record["email"], None), reading,
            account_profile="monitor-" + record["id"], profile_root=self.root)
        rows = (quota_service.read_cache(cache_path).get("codex") or {}).get("managed_accounts", [])
        fresh = next((row for row in rows if row.get("account_profile") == "monitor-" + record["id"]
                   and row.get("account_id") == record["account_id"]
                   and row.get("account_label") == record["email"]
                   and (row.get("quota_observation") or {}).get("observed_at") == reading["observed_at"]
                   ), None)
        if fresh is None:
            raise ActionError("新配额尚未保存到本账号的已登记读数，暂停保留。", 502)
        login_operation_id = record["operation"]["id"]
        candidate = self.completed_reauthorization(record, recovery, reading)
        previous = recovery["previous_recovery"]
        committed = copy.deepcopy(locked_state)
        committed["last_recovery"] = {"ok": True, "observed_at": now(), "reading_observed_at": reading["observed_at"],
            "request": {**previous["request"], "pause_id": recovery["pause_id"], "mode": "verify_login" if verify_saved else "reauthorize",
                        "operation_id": recovery["operation_id"],
                        **({"request_id": recovery["request_id"]} if recovery.get("request_id") else {}),
                        **({k: recovery[k] for k in ("source_digest", "credential_digest")} if verify_saved else {})},
            "reauthorization_operation_id": login_operation_id,
            "network": copy.deepcopy((record["operation"].get("diagnostics") or {}).get("network")
                                     or {"coverage": "unavailable", "events": []}),
            "previous_recovery": previous,
            **({"network_context": copy.deepcopy(record["operation"]["network_context"])}
               if record["operation"].get("network_context") else {}),
            "authentication_recovery": {"outcome": "quota_confirmed",
                "initial_failure": previous["authentication_recovery"]["initial_failure"]}}
        committed["last_pause"] = committed.pop("pause")
        # last_recovery can be replaced by a different account before this one
        # is read again. Keep only the latest completion identity per profile.
        committed.setdefault("profile_commits", {})[record["id"]] = {
            "id": login_operation_id, "operation_id": recovery["operation_id"],
            "pause_id": recovery["pause_id"], "observed_at": reading["observed_at"]}
        committed.pop("active", None)
        committed["released_at"] = time.time()
        with job["quota_publication"](fresh), self.guard:
            if job["cancelled"].is_set():
                raise Cancelled("操作已取消，暂停保留。")
            controls._save("codex", committed)
            try:
                write_record(directory / "profile.json", candidate)
            except OSError as exc:
                # Both publication and settlement are durable. The marker
                # and candidate still serve this profile through read().
                diagnostic_evidence.monitor.record_failure("recovery_commit", exc)
            record.clear()
            record.update(candidate)
            locked_state.clear()
            locked_state.update(committed)
            job["recovery_committed"] = True

    def commit_saved_recovery(self, profile_id, operation_id, pause_id, *, publication, pause_scope=None):
        """Complete retained local work; never create an RPC or provider job."""
        if not callable(publication):
            raise ActionError("本地配额发布入口不可用，暂停保留。", 503)
        with self.guard:
            if self.stopping or profile_id in self.jobs:
                raise ActionError("账号服务仍有操作，请等待结束。", 409)
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"), ExitStack() as locks:
                record = self.read(directory)
                selected_controls = (account_holds.controls(self.root.parent, record.get("account_id"), record["email"])
                                     if pause_scope == "account" else self.controls)
                # This is a local commit, so serialize with the same admission
                # locks without recording an upstream attempt that could outlive us.
                try:
                    locks.enter_context(self.controls._lock("codex", threading.Event(), 0))
                    if pause_scope == "account":
                        shared_state = self.controls.read("codex")
                        if ((shared_state.get("active") or {}).get("recovery_profile") == profile_id
                                and shared_request_phase(self.controls, shared_state) == "finished"):
                            shared_state.pop("active")
                            self.controls._save("codex", shared_state)
                        if shared_state.get("active"):
                            raise ActionError("本机共享通道仍有未闭合操作，未提交已有结果。", 409)
                        locks.enter_context(selected_controls._lock("codex", threading.Event(), 0))
                except Busy as exc:
                    raise ActionError(str(exc), 409) from None
                state = selected_controls.read("codex")
                binding = codex_quota.local_commit_context(record, local_commit_state(record, state))
                if not binding or binding["operation_id"] != operation_id or binding["pause_id"] != pause_id:
                    raise ActionError("已有结果、账号或暂停已变化，请更新状态。", 409)
                self.check_restrictions(record)
                codex_quota.check_identity(directory / "codex/auth.json", record["account_id"], record["email"])
                recovery = copy.deepcopy(record["operation"]["recovery"])
                recovery["pause_id"] = pause_id
                job = {"cancelled": threading.Event(), "login_recovery": recovery,
                       "quota_publication": publication}
                previous_stage = record["operation"]["stage"]
                try:
                    self.update(directory, record, stage="saving", detail="正在保存已有读数并结清原配额任务。")
                    self.finish_reauthorization(directory, record, job, selected_controls, state, record["operation"]["candidate_quota"])
                except Exception as exc:
                    record["operation"]["stage"] = previous_stage
                    record["operation"].setdefault("diagnostics", {})["local_commit"] = diagnostic_evidence.failure_details(
                        exc, stage="recovery_commit", detail="本地保存未完成，已有配额结果与暂停保留。")
                    record["operation"]["detail"] = "本地保存未完成；保留已有配额结果，不需要重新授权或查询。"
                    self.save(directory, record)
                    raise ActionError(record["operation"]["detail"], 503) from None
                return self.view(directory)

    def start_refresh_batch(self, profile_ids, *, network_route=None, retry_revision=None,
                            expected_revision=..., eligible_ids=None):
        """Queue one quota-only operation for every current account serially."""
        if not isinstance(profile_ids, (list, tuple, set)):
            raise ActionError("账号选择无效。")
        selected = list(dict.fromkeys(profile_ids))
        if not selected or any(not isinstance(profile_id, str) or not profile_id for profile_id in selected):
            raise ActionError("尚未发现可刷新的 Codex 登录账号。")
        with self.guard:
            private_dir(self.root)
            with lock_file(self.root / ".catalog.lock"):
                previous = self.read_quota_batch()
                if expected_revision is not ... and (previous or {}).get("revision") != expected_revision:
                    raise ActionError("配额批次已变化，请重新查看出口并确认。", 409)
                if any(self.view(path.parent)["busy"] for path in self.root.glob("*/profile.json")):
                    raise ActionError("还有账号正在操作，请等待完成后再查询配额。", 409)
                if retry_revision is not None and (previous or {}).get("revision") != retry_revision:
                    raise ActionError("配额批次已变化，请重新查看出口并确认。", 409)
                if network_route:
                    network_route.require()
                if retry_revision is not None and network_route and previous.get("network_device", {}).get("id") != network_route.id:
                    raise ActionError("请连接此配额批次的原设备；未开始新的请求。", 409)
                if retry_revision is not None:
                    scope = eligible_ids if eligible_ids is not None else set(selected)
                    if set(self.quota_pending(scope)) != set(selected):
                        raise ActionError("待查询账号已变化，请重新确认。", 409)
                quota_batch = copy.deepcopy(previous) if retry_revision else {
                    "id": str(uuid.uuid4()), "created_at": now(), "profile_ids": selected}
                quota_batch["revision"] = str(uuid.uuid4())
                if network_route:
                    quota_batch["network_device"] = {"id": network_route.id, "label": network_route.label}
                accounts = []
                for profile_id in selected:
                    directory = self.directory(profile_id)
                    account = self.view(directory)
                    if account["busy"]:
                        raise ActionError("还有账号正在操作，请等待完成后再刷新全部配额。", 409)
                    if account.get("account_quota_pause"):
                        continue  # Keep the original operation bound to its recovery pause.
                    accounts.append((directory, account))
                prepared = []
                sending = self.read_batch()
                try:
                    for directory, _ in accounts:
                        item = self.prepare(directory.name, refresh_only=True,
                                            published_id=sending["id"] if sending else None)
                        prepared.append(item)
                        item[1]["operation"]["quota_batch_id"] = quota_batch["id"]
                        if network_route:
                            item[1]["operation"]["network_context"] = self.selected_network(network_route, item[1]["operation"])
                        self.save(directory, item[1])
                        if network_route:
                            item[2]["network_route"] = network_route
                    write_record(self.root / "quota-batch.json", quota_batch)
                except Exception:
                    self.rollback_prepared(prepared)
                    raise
                self.launch_sequence(prepared)
                return self.list(set(selected))

    def start_batch(self, expected_batch_id, eligible_ids=None, *, network_route=None):
        if expected_batch_id is not None and not isinstance(expected_batch_id, str):
            raise ActionError("批次标识无效。")
        with self.guard:
            private_dir(self.root)
            with lock_file(self.root / ".catalog.lock"):
                current = self.read_batch()
                published_id = current["id"] if current else None
                if expected_batch_id != published_id:
                    return self.list()
                accounts = sorted(self.list()["accounts"], key=lambda a: (a["email"].casefold(), a["id"]))
                if any(account["busy"] for account in accounts):
                    raise ActionError("还有账号正在操作，请等待完成或取消后再开始新一轮。", 409)
                if eligible_ids is not None:
                    accounts = [account for account in accounts if account["id"] in eligible_ids]
                if not accounts:
                    raise ActionError("尚未发现可发送的 Codex 登录账号，请刷新来源机器的账号记录。")
                if any(account.get("account_quota_pause") for account in accounts):
                    raise ActionError("所选账号仍有配额暂停，请先修复登录或取消选择；原失败操作保留。", 409, "locallyPaused")
                batch = {"id": str(uuid.uuid4()), "created_at": now(), "profile_ids": [a["id"] for a in accounts]}
                if network_route:
                    network_route.require()
                    batch["network_device"] = self.selected_network(network_route, {})["device"]
                prepared = []
                try:
                    # A subset round can leave a former member outside the new
                    # manifest. Preserve its published result before quota-only
                    # refresh later replaces that member's active operation.
                    if current:
                        for pid in set(current["profile_ids"]) - set(batch["profile_ids"]):
                            directory = self.directory(pid)
                            with lock_file(directory / ".lock"):
                                record = self.read(directory)
                                previous = record.get("operation")
                                if previous and previous.get("batch_id") == published_id:
                                    record["batch_result"] = previous
                                    self.save(directory, record)
                    for pid in batch["profile_ids"]:
                        prepared.append(self.prepare(pid, published_id=published_id, batch_id=batch["id"]))
                        if network_route:
                            prepared[-1][2]["network_route"] = network_route
                            directory, record = prepared[-1][:2]
                            record["operation"]["network_context"] = self.selected_network(network_route, record["operation"])
                            self.save(directory, record)
                    write_record(self.root / "batch.json", batch)
                except Exception:
                    self.rollback_prepared(prepared)
                    raise
                self.batch_routes = {batch["id"]: network_route} if network_route else {}
                self.launch_sequence(prepared)
                return self.list()

    @staticmethod
    def retry_targets(view):
        eligible = {a["id"] for a in view["accounts"] if a.get("eligible", True) and not a.get("disabled")}
        return {item["profile_id"] for item in (view.get("batch") or {}).get("items", [])
                if item["profile_id"] in eligible
                and (not item.get("operation") or item["operation"].get("message_status") == "not_sent")}

    def send_batch_device(self, batch):
        device = (batch or {}).get("network_device") or {}
        if device.get("recovery_device_fingerprint") or not device.get("id"):
            return device
        # Older manifests have only the pairing ID. Use only evidence from
        # members of that exact batch and pairing, never a matching label.
        fingerprints = set()
        for pid in batch["profile_ids"]:
            op = self.batch_operation(self._stored_record(self.directory(pid)), batch["id"]) or {}
            context = op.get("network_context") or {}
            original = context.get("device") or {}
            fingerprint = original.get("recovery_device_fingerprint")
            if (context.get("operation_id") == op.get("id") and original.get("id") == device["id"]
                    and isinstance(fingerprint, str) and re.fullmatch("[a-f0-9]{64}", fingerprint)):
                fingerprints.add(fingerprint)
        return {**device, "recovery_device_fingerprint": fingerprints.pop()} if len(fingerprints) == 1 else device

    def retry_batch(self, batch_id, eligible_ids=None, *, network_route=None, confirmed_ids=None):
        with self.guard:
            private_dir(self.root)
            with lock_file(self.root / ".catalog.lock"):
                batch = self.read_batch()
                if not batch or batch["id"] != batch_id:
                    raise ActionError("批次已变化，请刷新后查看。", 409)
                network_route = network_route or self.batch_routes.get(batch_id)
                original_device = self.send_batch_device(batch)
                if batch.get("network_device"):
                    if not same_send_device(original_device, network_route):
                        raise ActionError("请在原批次的设备重新连接并确认当前出口。", 409)
                    network_route.require()
                current = self.list()
                if any(account["busy"] for account in current["accounts"]):
                    raise ActionError("还有账号正在操作，请等待本轮结束再继续。", 409)
                pending = self.retry_targets(current)
                if eligible_ids is not None:
                    pending.intersection_update(eligible_ids)
                if confirmed_ids is not None and pending != confirmed_ids:
                    raise ActionError("可继续的账号已变化，请刷新后重新确认。", 409)
                prepared = []
                try:
                    for pid in batch["profile_ids"]:
                        if pid not in pending:
                            continue
                        prepared.append(self.prepare(pid, published_id=batch_id, batch_id=batch_id))
                        if confirmed_ids is not None:
                            prepared[-1][2]["require_explicit_quota"] = True
                        if network_route:
                            prepared[-1][2]["network_route"] = network_route
                            directory, record = prepared[-1][:2]
                            record["operation"]["network_context"] = self.selected_network(network_route, record["operation"])
                            self.save(directory, record)
                    # Retried operations replace the old pairing's member evidence.
                    # Preserve its stable binding for the next reconnection.
                    if batch.get("network_device") and original_device != batch["network_device"]:
                        write_record(self.root / "batch.json", {**batch, "network_device": original_device})
                except Exception:
                    self.rollback_prepared(prepared)
                    raise
                self.launch_sequence(prepared)
                return self.list()

    def launch_sequence(self, prepared):
        predecessor = None
        stopped = threading.Event()
        for item in prepared:
            job = item[2]
            job["predecessor"] = predecessor
            job["batch_stopped"] = stopped
            predecessor = job["done"]
            self.launch(item)

    def cancel(self, profile_id):
        with self.guard:
            self.directory(profile_id)
            job = self.jobs.get(profile_id)
            if not job:
                raise ActionError("本进程没有正在运行的这项操作；请刷新查看结果。", 409)
            if job.get("recovery_committed"):
                raise ActionError("本次恢复结果已保存，不能再取消；请更新状态。", 409)
            job["cancelled"].set()
            return {"cancelling": True}

    def forget_login(self, profile_id):
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                local = account_holds.controls(self.root.parent, record.get("account_id"), record["email"]).read("codex")
                if local.get("pause") or local.get("active"):
                    raise ActionError("此账号的配额认证仍暂停，请先使用修复登录结清；为保留恢复入口，未清除登录态。", 409)
                (directory / "codex/auth.json").unlink(missing_ok=True)
                record = self.read(directory)
                self.save(directory, record)
                return self.view(directory)

    def resume(self, profile_id, operation_id, pause_id=None):
        """An explicit acknowledgement; never schedules a provider operation."""
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                if (record.get("operation") or {}).get("id") != operation_id:
                    raise ActionError("账号结果已变化，请刷新并重新核对。", 409)
                try:
                    if pause_id is not None:
                        with self.controls._lock("codex", threading.Event(), 0):
                            state = self.controls.read("codex")
                            pause = state.get("pause") or {}
                            source = pause.get("source") or {}
                            operation = record.get("operation") or {}
                            if (not pause_id or pause_id == "unreadable" or pause.get("id") != pause_id
                                    or state.get("active") or pause.get("probe_attempt")
                                    or (source and (source.get("profile_id") != profile_id
                                        or source.get("operation_id") != operation_id))
                                    or (source.get("action") == "send" and operation.get("message_status") == "failed"
                                        and (operation.get("batch_id") or operation.get("retry_of")))):
                                raise Paused("请更新账号状态，从对应的失败记录核对并解除本次暂停。")
                            self.controls.acknowledge_locked("codex", state)
                except (Paused, Busy) as exc:
                    raise ActionError(str(exc), 409, "locallyPaused") from None
                for key in ("authentication", "unknown", "rate_limit", "login_rate_limit"):
                    record.get("restrictions", {}).pop(key, None)
                # Retain the failed operation, and remember explicit acknowledgement
                # so prepare does not recreate an already reviewed unknown hold.
                record["reviewed_operation_id"] = operation_id
                self.save(directory, record)
                return self.view(directory)

    def _check_send_action(self, directory, record, batch, state, binding, catalog, *, route=None):
        """Validate owner evidence again at commit. The browser supplies no authority."""
        pid = directory.name
        if (not batch or batch.get("profile_ids", []).count(pid) != 1 or record.get("id") != pid
                or (directory / "profile.json").is_symlink() or pid in self.jobs
                or not any(row.get("account_state") == "known" and row.get("account_id") == record.get("account_id")
                           and (row.get("account_label") or "").casefold() == record["email"].casefold()
                           for row in catalog)):
            raise ActionError("原批次或账号已变化，请更新账号状态后重新核对。", 409)
        card = self._account_view(directory, record, None)
        original = self.batch_operation(record, batch["id"])
        expected = self._send_action(card, batch, original, state)
        name = "retry-send" if route is not None else "release-send-pause"
        if (not expected or expected["action"] != name or expected != binding
                or expected.get("unconfirmed_turn") is not binding.get("unconfirmed_turn")):
            raise ActionError("发送记录、暂停或账号限制已变化，请更新账号状态后重新核对。", 409)
        if route is not None:
            if not same_send_device(self.send_batch_device(batch), route):
                raise ActionError("请在原批次的设备重新连接并确认当前出口。", 409)
            route.require()
            try:
                codex_quota.check_identity(directory / "codex/auth.json", record["account_id"], record["email"])
            except ValueError:
                raise ActionError("已保存的登录身份与原账号不符，请先核对工作区。", 409) from None
        return original, expected

    def release_send_pause(self, profile_id, binding, catalog, *, reviewed_unconfirmed=False):
        """Release just this shared pause. Do not edit the profile or launch work."""
        with self.guard:
            directory = self.directory(profile_id)
            try:
                with (lock_file(self.root / ".catalog.lock"), lock_file(directory / ".lock"),
                      self.controls._lock("codex", threading.Event(), 0)):
                    state = self.controls.read("codex")
                    _, expected = self._check_send_action(directory, self._stored_record(directory), self.read_batch(),
                                                          state, binding, catalog)
                    uncertain = expected.get("unconfirmed_turn") is True
                    if uncertain and reviewed_unconfirmed is not True:
                        raise ActionError("旧记录无法区分失败与中断，请先核对这次消息和重复消耗风险。", 409)
                    self.controls.acknowledge_locked("codex", state, reviewed_unconfirmed=uncertain)
            except Busy as exc:
                raise ActionError(str(exc), 409) from None
        return {"released": True}

    def preview_send_retry(self, profile_id, binding, catalog, route):
        with self.guard:
            directory = self.directory(profile_id)
            self._check_send_action(directory, self._stored_record(directory), self.read_batch(),
                                    self.controls.read("codex"), binding, catalog, route=route)

    def retry_send(self, profile_id, binding, catalog, *, network_route):
        """Queue a new, confirmed single test. Never publish or advance a batch."""
        if not isinstance(network_route, client_network.ConfirmedRoute):
            raise ActionError("请在原设备重新查看出口并确认单号重试。", 409)
        with self.guard, lock_file(self.root / ".catalog.lock"):
            batch = self.read_batch()
            if not batch:
                raise ActionError("原批次已变化，请更新账号状态。", 409)
            prepared = self.prepare(profile_id, published_id=batch["id"], defer_recovery=True)
            directory, record, job, lock = prepared
            try:
                with self.controls._lock("codex", threading.Event(), 0):
                    state = self.controls.read("codex")
                    old = job["original_record"]
                    original, expected = self._check_send_action(directory, old, batch, state, binding, catalog,
                                                                 route=network_route)
                    job.update(network_route=network_route, require_explicit_quota=True,
                               retry_last_pause=(state.get("last_pause") or {}).get("id"))
                    op = record["operation"]
                    op["retry_of"] = send_recovery.link(old, original, expected)
                    record.pop("last_send_retry", None)
                    op["network_context"] = self.selected_network(network_route, op)
                    self.save(directory, record)
            except Busy as exc:
                lock.close()
                raise ActionError(str(exc), 409) from None
            except BaseException:
                lock.close()
                raise
            self.launch(prepared)
            return {"operation_id": op["id"]}

    def review_shared_pause(self, profile_id, operation_id, pause_id, shared_pause_id):
        """Acknowledge only the named historical shared risk. Never start provider work."""
        with self.guard:
            directory = self.directory(profile_id)
            try:
                with lock_file(directory / ".lock"), self.controls._lock("codex", threading.Event(), 0):
                    record = self.read(directory)
                    shared = self.controls.read("codex")
                    local = account_holds.controls(self.root.parent, record.get("account_id"), record["email"])
                    with local._lock("codex", threading.Event(), 0):
                        expected = account_holds.login_pause_review(record, local.read("codex"), shared)
                        supplied = {"id": profile_id, "operation_id": operation_id, "pause_id": pause_id,
                                    "shared_pause_id": shared_pause_id}
                        if supplied != expected:
                            raise ActionError("原操作或暂停已变化，请更新状态后重新核对。", 409)
                        self.controls.acknowledge_locked("codex", shared)
            except Busy as exc:
                raise ActionError(str(exc), 409) from None
        return {"reviewed": True}

    def clear_quota_hold(self, profile_id, revision):
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                if not revision or quota_hold_revision(record) != revision:
                    raise ActionError("额度限制或账号已变化，请更新账号状态后重新核对。", 409)
                hold = record["restrictions"].pop("quota")
                reading = hold.get("reading") or record.get("last_quota") or {}
                record["quota_clearance"] = {
                    "hold": hold, "at": now(), "needs_recheck": True,
                    "operation_id": (record.get("operation") or {}).get("id"),
                    "reading": copy.deepcopy(reading) if quota_denied(reading) else None,
                }
                self.save(directory, record)
                return self.view(directory)

    def release_rate_limit(self, profile_id):
        """Explicit local acknowledgement only; no provider call or send."""
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                for key in ("rate_limit", "login_rate_limit"):
                    record.get("restrictions", {}).pop(key, None)
                self.save(directory, record)
                return self.view(directory)


    def set_disabled(self, profile_id, disabled, operation_id):
        """Local operator decision, serialized against all provider admission."""
        if type(disabled) is not bool:
            raise ActionError("账号停用状态无效。")
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                if (record.get("operation") or {}).get("id") != operation_id:
                    raise ActionError("账号结果已变化，请刷新后重新核对。", 409)
                try:
                    handle = self.controls._lock("codex", threading.Event(), 0)
                except Busy as exc:
                    raise ActionError(str(exc), 409) from None
                with handle:
                    if self.controls.read("codex").get("active"):
                        raise ActionError("仍有未结束的 Codex 操作，请先核对。", 409)
                    if disabled:
                        record["disabled"] = {"at": now(), "reason": "operatorConfirmedUnavailable"}
                    elif record.get("disabled"):
                        record["last_disabled"] = record.pop("disabled")
                    self.save(directory, record)
                return self.view(directory)

    def attribute_account_pause(self, profile_id, operation_id, pause_id):
        """Explicit scope attribution, never a provider recovery or a retry."""
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                op = record.get("operation") or {}
                known_refusal = codex_quota.authentication_quota_failure((op.get("diagnostics") or {}).get("rpc_failure"))
                if (not (record.get("disabled") or known_refusal) or op.get("id") != operation_id
                        or not op.get("refresh_only") or op.get("login_only")
                        or op.get("stage") != "failed" or op.get("message_status") != "not_sent"
                        or (op.get("failure") or {}).get("category") in ("locallyPaused", "loginRateLimited", "rateLimitExceeded", "clientNetworkDisconnected", "networkPolicyUnavailable", "missingCli")
                        or (op.get("diagnostics") or {}).get("last_request") not in ("account/read", "account/rateLimits/read")
                        or any(k in record.get("restrictions", {}) for k in ("unknown", "rate_limit", "login_rate_limit"))):
                    raise ActionError("只支持已停用账号或已记录的配额认证拒绝；未解除暂停。", 409)
                try:
                    handle = self.controls._lock("codex", threading.Event(), 0)
                except Busy as exc:
                    raise ActionError(str(exc), 409) from None
                with handle:
                    state = self.controls.read("codex")
                    pause = state.get("pause") or {}
                    source = pause.get("source")
                    expected = {"profile_id": profile_id, "operation_id": operation_id, "action": "quota"}
                    if (pause.get("id") != pause_id or pause.get("reason") != "operationFailed"
                            or state.get("active") or pause.get("probe_attempt")
                            or source is not None and source != expected):
                        raise ActionError("暂停已变化、存在其他来源或恢复操作；未解除暂停。", 409)
                    if not record.get("disabled"):
                        from parsers.accounts import Account
                        from agent_monitor.quota.quota_refresh import account_fingerprint
                        facts = pause.get("failure") or {}
                        if (source != expected or not codex_quota.authentication_quota_failure(facts)
                                or facts.get("account_profile") != "monitor-" + profile_id
                                or facts.get("account_fingerprint") != account_fingerprint("codex", Account(record["account_id"], record["email"]))):
                            raise ActionError("原认证拒绝与暂停来源不匹配；未解除暂停。", 409)
                        local_controls = account_holds.controls(self.root.parent, record["account_id"], record["email"])
                        try:
                            local = local_controls.acquire("codex")
                        except (Paused, Busy) as exc:
                            raise ActionError("此账号已有保护或在办操作；未解除共享暂停。", 409) from exc
                        try:
                            # This is operator attribution, not retrospective
                            # proof that today's credential was rejected.
                            local.state["account_attribution"] = {"pause_id": pause_id, **expected,
                                "at": now(), "basis": "operatorConfirmedAccountScope"}
                            local.pause("quotaAuthenticationFailed", failure=facts, source=expected)
                        finally:
                            local.close()
                    state["last_pause"] = pause
                    state["account_attribution"] = {"pause_id": pause_id, **expected,
                        "at": now(), "basis": "operatorConfirmedAccountScope"}
                    state.pop("pause")
                    self.controls._save("codex", state)
                return self.view(directory)

    def record_quota_recovery(self, profile_id, operation_id, pause_id, reading, *, pause_scope=None):
        """Attach a successful recovery observation to its exact failed query."""
        with self.guard:
            directory = self.directory(profile_id)
            with lock_file(directory / ".lock"):
                record = self.read(directory)
                operation = record.get("operation") or {}
                if operation.get("id") != operation_id:
                    raise ActionError("恢复目标操作已变化；暂停保留，请重新核对。", 409)
                selected_controls = (account_holds.controls(self.root.parent, record.get("account_id"), record["email"])
                                     if pause_scope == "account" else self.controls)
                with selected_controls._lock("codex", threading.Event(), 0):
                    state = selected_controls.read("codex")
                    if (state.get("pause") or {}).get("id") != pause_id or state.get("active"):
                        raise ActionError("恢复暂停已变化；未更新原操作。", 409)
                    if not recoverable_quota_operation(record, state, allow_post_send=pause_scope is None):
                        raise ActionError("恢复目标操作已变化；暂停保留，请重新核对。", 409)
                    post_send = post_send_quota_pending(record, state["pause"])
                    if not post_send or (record.get("last_failure") or {}).get("id") != operation_id:
                        record["last_failure"] = copy.deepcopy(operation)
                    stage, detail = "succeeded", "恢复检查已取得配额，本次未发送消息。"
                    pre_send = pre_send_quota_pending(record, state["pause"])
                    if pre_send:
                        stage, detail = "interrupted", "已补查发送前配额；原消息未发送，可从原批次重新确认后续发。"
                        if operation.get("retry_of"):
                            detail = "已补查发送前配额。单号消息未发送，可回到「仅重试此账号」另行确认。"
                    elif post_send:
                        stage = "succeeded" if reading.get("seven_day_resets_at") is not None else "partial"
                        detail = ("消息已完成，恢复检查已补齐发送后的配额和七天重置时间。" if stage == "succeeded"
                                  else "消息已完成，已补读配额，但服务端未返回七天窗口重置时间。")
                        operation["diagnostics"] = {key: val for key, val in operation.get("diagnostics", {}).items()
                                                    if key in {"thread_id", "turn_id"}}
                    else:
                        operation.pop("diagnostics", None)
                    operation.update(stage=stage, quota_status="observed", after=reading,
                                     recovery_pause_id=pause_id, detail=detail)
                    operation.pop("failure", None)
                    self.apply_quota_permission(record, reading, explicit=True)
                    if pre_send:
                        # Continuation replaces the original operation in this same batch.
                        record["last_send_preflight_receipt"] = {
                            **self.receipt_result(record, operation), "pre_send_quota": True}
                    self.save(directory, record)

    def update(self, directory, record, **fields):
        with self.guard:
            record["operation"].update(fields)
            self.save(directory, record)
            reading = fields.get("after") or fields.get("before")
            if reading:
                from agent_monitor.quota import quota_service
                from parsers.accounts import Account
                quota_service.record_codex_reading(self.root.parent / "quota_snapshot.json",
                    Account(record["account_id"], record["email"], None), reading,
                    account_profile="monitor-" + record["id"], profile_root=self.root)

    def identity(self, rpc, directory, record):
        account = rpc.request("account/read", {"refreshToken": False}, time.monotonic() + 20).get("account")
        if account is None:
            record["login_required"] = True
            return False
        if not isinstance(account, dict) or account.get("type") != "chatgpt" or not isinstance(account.get("email"), str):
            raise ActionError("官方身份响应无法核实，未继续操作。", 502)
        try:
            credential = codex_account(directory / "codex/auth.json")
            if (not credential or account["email"].casefold() != record["email"].casefold()
                    or str(credential.label).casefold() != record["email"].casefold()
                    or (record.get("account_id") and record["account_id"] != credential.account_id)):
                raise ActionError("已保存的登录身份与目标邮箱或工作区不一致。请核对原账号登录态。", 409, "loginIdentityUnverified")
            (directory / "codex/auth.json").chmod(0o600)
        except OSError:
            raise ActionError("无法读取或保护此账号的登录文件，请核对本机文件权限。", 409, "loginIdentityUnverified") from None
        record["account_id"] = credential.account_id
        record.pop("login_required", None)
        record.pop("restore_login", None)
        self.save(directory, record)
        return True

    def pause_operation(self, lease, record, rpc, reason):
        from parsers.accounts import Account
        from agent_monitor.quota.quota_refresh import account_fingerprint
        op = record["operation"]
        facts = getattr(rpc, "diagnostics", {})
        local_commit = (op.get("diagnostics") or {}).get("local_commit")
        if local_commit:
            lease.pause("localRecoveryCommitFailed", failure={**local_commit,
                "account_profile": "monitor-" + record["id"],
                "account_fingerprint": account_fingerprint("codex", Account(record["account_id"], record["email"], None))},
                source={"profile_id": record["id"], "operation_id": op["id"], "action": "quota"})
            return
        failure = {"stage": "account_check" if op["stage"] == "checking" else "quota_read",
            "rpc_code": facts.get("rpc_error_code"), "upstream_code": facts.get("rpc_error_reason"),
            "kind": "rpc_error", **facts.get("rpc_failure", {})}
        if op["stage"] == "sending":
            failure["stage"] = "sending"
            evidence = op.get("failure") or {}
            if evidence.get("turn_status"):
                failure.update(kind="turn_result", detail=evidence["summary"],
                               upstream_code=evidence.get("upstream_code") or evidence["category"],
                               http_status=evidence.get("http_status"))
        if op["stage"] == "login" and (facts.get("login_completion") or {}).get("success") is False:
            failure = {"stage": "browser_login" if op.get("login_method") == "browser" else "device_login", "kind": "invalid_result"}
        lease.pause(reason, failure={**failure,
            "account_profile": "monitor-" + record["id"],
            "account_fingerprint": account_fingerprint("codex", Account(record["account_id"], record["email"], None))},
            source={"profile_id": record["id"], "operation_id": op["id"],
                    "action": "quota" if op["refresh_only"] else "login" if op.get("login_only") else "send"})

    def run(self, directory, record, job, lock):
        rpc = None
        lease = None
        pending_windows = []

        def record_windows(at, shape):
            pending_windows.append((at, shape))

        def save_windows():
            # finish_request checks the unchanged lock state before releasing admission.
            for at, shape in pending_windows:
                codex_quota.record_windows(lease.state, at, shape)
            pending_windows.clear()

        thread_id = turn_id = None
        provider = None
        slot = False
        login_slot = browser_slot = False
        def acquire_slot():
            while not job["cancelled"].is_set():
                if self.slots.acquire(timeout=.25):
                    return
            raise Cancelled("操作已取消。")
        def check_login_queue():
            if job["cancelled"].is_set():
                raise Cancelled("操作已取消。")
            with self.guard:
                if job["login_generation"] != self.login_generation:
                    raise ActionError("OpenAI 登录服务刚刚限流，本账号尚未申请设备码。请稍后点击继续未发送账号，或重试单账号操作。", 429)
        try:
            predecessor = job.get("predecessor")
            while predecessor and not predecessor.wait(.1):
                if job["cancelled"].is_set():
                    raise Cancelled("操作已取消。")
            if job.get("batch_stopped") and job["batch_stopped"].is_set():
                raise ActionError("本轮前序账号出现异常，已停止后续账号；本账号未发出请求。", 409, "locallyPaused")
            if any(key in record.get("restrictions", {}) for key in ("unknown", "rate_limit", "login_rate_limit")):
                # Migrate pre-control account holds without any provider call.
                try:
                    migration = self.controls.acquire("codex")
                except (Paused, Busy):
                    pass
                else:
                    try:
                        migration.pause("previousAccountFailure")
                    finally:
                        migration.close()
            recheck_quota = (expired_quota_hold(record) or (record.get("quota_clearance") or {}).get("needs_recheck")
                             or job.get("require_explicit_quota"))
            self.check_restrictions(record)
            recovery = job.get("login_recovery") or {}
            def check_account_hold():
                reason = account_holds.blocked(self.root.parent, record.get("account_id"), record["email"],
                    auth_path=directory / "codex/auth.json",
                    probe_pause_id=recovery.get("pause_id") if recovery.get("pause_scope") == "account" else None,
                    allow_rejected_login=bool(record["operation"].get("login_only") and not recovery))
                if reason:
                    raise ActionError(reason, 409, "locallyPaused")
            permit = job.get("browser_permit")
            def permit_dispatch(action):
                try:
                    with browser_permit.dispatch(self.controls, permit):
                        return action()
                except (Paused, Busy) as exc:
                    raise ActionError(str(exc), 409, "locallyPaused") from None
            def check_shared_probe(shared):
                source = job["original_record"]
                local = account_holds.controls(self.root.parent, source["account_id"], source["email"]).read("codex")
                current = browser_permit.eligible(source, local, shared, directory / "codex/auth.json", self.controls)
                if current != permit:
                    raise Paused("原共享暂停或有限恢复许可已变化。")
                browser_permit.require_route(permit, source, job.get("network_route"))
            def check_interrupted_login(state):
                check_account_hold()
                if job.get("verify_saved"):
                    check_saved_login()
                    return
                before = job["login_access_before"]
                if not before or not codex_quota.matches_rejected_login(directory / "codex/auth.json",
                        record["account_id"], record["email"], state, previous_access=before):
                    raise ActionError("登录身份或凭据已变化，请先核对已保存的登录结果。", 409, "locallyPaused")
            def check_saved_login():
                auth_path = directory / "codex/auth.json"
                try:
                    if (codex_quota.identity_credential_digest(auth_path, record["account_id"], record["email"]) != recovery.get("credential_digest")
                            or codex_quota.recovery_source_digest(auth_path) != recovery.get("source_digest")):
                        raise ValueError()
                except (OSError, ValueError):
                    raise ActionError("已确认的登录身份、来源或凭据已变化；未继续复验。", 409, "locallyPaused") from None
            check_account_hold()
            force_login = bool(record["operation"].get("login_only") and (record.get("restore_login")
                or account_holds.rejected_credential(self.root.parent, directory / "codex/auth.json")))
            login_digest = codex_quota.credential_digest(directory / "codex/auth.json") if force_login else None
            if not record["operation"].get("login_only") and not (directory / "codex/auth.json").is_file():
                raise ActionError("本页尚未保存登录态。请单独登录；授权完成后需重新点击发送或刷新。", 409, "needsLogin")
            if not record["operation"].get("login_only") and record.get("login_required"):
                raise ActionError("最近检查未取得可用登录态，请单独登录后再操作；本次未发出上游请求。", 409, "needsLogin")
            if record["operation"]["refresh_only"]:
                credential = codex_account(directory / "codex/auth.json")
                account_id = record.get("account_id") or (credential.account_id if credential else None)
                try:
                    codex_quota.check_identity(directory / "codex/auth.json", account_id, record["email"])
                except ValueError as exc:
                    raise ActionError(str(exc), 409) from None
                record["account_id"] = account_id
                (directory / "codex/auth.json").chmod(0o600)
                self.save(directory, record)
            browser = None
            if job.get("browser_staging"):
                try:
                    while not browser_slot:
                        check_login_queue()
                        browser_slot = self.browser_slot.acquire(timeout=.25)
                    job["network_route"].check_before_start()
                    browser = browser_recovery.BrowserLogin(job["network_route"], record["operation"]["id"], job["cancelled"])
                    job["browser"] = browser
                    rpc = self.open_rpc(directory, job)
                    rpc.initialize()
                    login = rpc.request("account/login/start", {"type": "chatgpt"}, time.monotonic() + 30)
                    url = permit_dispatch(lambda: browser.offer(login, rpc.process))
                    job["authorization"] = {"browser_authorization_url": url}
                    record["operation"].update(stage="login", detail="请在原配对设备的浏览器完成官方授权，然后返回此卡片。")
                    browser_deadline = time.monotonic() + LOGIN_SECONDS
                    selected = browser.select_route(browser_deadline)
                    acquire_slot()
                    slot = True
                    selected = browser.select_route(browser_deadline)
                    browser.admit_callback()
                    # The native SDK owns the callback and validates OAuth state.
                    # A browser preconnect, malformed callback or local GET alone
                    # must not consume the original quota task's one-time probe.
                    while not browser.want_egress:
                        try:
                            rpc.event("account/login/completed", lambda p: p.get("loginId") == login["loginId"],
                                                min(browser_deadline, time.monotonic() + .25))
                        except ActionError as exc:
                            if exc.category != "timeout" or time.monotonic() >= browser_deadline:
                                raise
                        else:
                            raise ValueError("官方授权已在交换凭据之前结束。")
                    job["network_route"] = selected
                    record["operation"]["network_context"] = self.selected_network(selected, record["operation"])
                except Exception:
                    raise ActionError("本次浏览器授权未提交。原任务与暂停已保留；请核对设备连接及 SSH 回调后从此卡片继续。", 409, "locallyPaused") from None
            if not slot:
                acquire_slot()
                slot = True
            try:
                options = {"probe_pause_id": job["login_recovery"]["pause_id"]} if job.get("login_recovery") else {}
                if "retry_last_pause" in job:
                    def verify_send_release(state):
                        if (state.get("last_pause") or {}).get("id") != job["retry_last_pause"]:
                            raise Paused("共享暂停已变化，请更新状态并重新确认单号重试。")
                    options["before_ordinary"] = verify_send_release
                selected = job.get("network_route")
                def check_route_before_start():
                    if browser and codex_quota.credential_digest(directory / "codex/auth.json") != job["browser_original_digest"]:
                        raise ActionError("等待期间本账号凭据已变化，请从原卡片复验已保存的凭据。", 409, "locallyPaused")
                    if not isinstance(selected, client_network.ConfirmedRoute):
                        return
                    if record["operation"].get("network_context") != self.selected_network(selected, record["operation"]):
                        raise client_network.NetworkError("本次操作的出口确认绑定已变化，未启动上游请求。")
                    selected.check_before_start()
                while True:
                    try:
                        if recovery.get("pause_scope") == "account":
                            lease = account_holds.acquire(self.root.parent, record["account_id"], record["email"],
                                pause_id=recovery["pause_id"], cancelled=job["cancelled"], timeout=0, interval=self.start_interval,
                                recovery_profile=record["id"],
                                shared_pause_id=permit["review"]["shared_pause_id"] if permit else None,
                                before_shared_probe=check_shared_probe if permit else None,
                                before_probe=check_interrupted_login if recovery.get("interrupted_login") else None,
                                before_start=check_route_before_start)
                        else:
                            lease = self.controls.acquire("codex", cancelled=job["cancelled"], timeout=0,
                                                          interval=self.start_interval, before_start=check_route_before_start, **options)
                        break
                    except client_network.NetworkError:
                        if not browser:
                            raise
                        selected = browser.select_route(browser_deadline)
                        job["network_route"] = selected
                        record["operation"]["network_context"] = self.selected_network(selected, record["operation"])
            except (Paused, Busy, client_network.NetworkError) as exc:
                if job["cancelled"].is_set():
                    raise Cancelled("操作已取消。") from None
                if job.get("login_recovery") and lease is None:
                    prior = (recovery.get("previous_recovery") or {}).get("request") or {}
                    refused = client_network.admission_refusal("login_admission",
                        {"machine": prior.get("machine"), "operation_id": recovery.get("operation_id"),
                         "pause_id": recovery.get("pause_id")}, exc,
                        reason="operation_busy" if isinstance(exc, Busy) else None)
                    job["admission_refusal"] = {key: refused[key] for key in ("reason", "retry_after_seconds")}
                raise ActionError(str(exc), 409, "locallyPaused") from None
            job.pop("staged_record", None)
            job.pop("browser_staging", None)
            if not recovery.get("interrupted_login"):
                check_account_hold()
            self.update(directory, record, stage="checking", detail="正在检查登录状态。")
            original_digest = codex_quota.credential_digest(directory / "codex/auth.json")
            if rpc is None:
                rpc = self.open_rpc(directory, job)
                rpc.initialize()
            if job.get("verify_saved"):
                check_saved_login()
            if record["operation"]["refresh_only"]:
                self.update(directory, record, stage="reading", detail="正在查询配额，本次不发送消息。")
                quota_deadline = time.monotonic() + 20
                retry = {"original_digest": original_digest, "deadline": quota_deadline,
                         "client_info": getattr(rpc, "client_info", {})}
                try:
                    after = codex_quota.read_bound(
                        lambda method, params: rpc.request(method, params, quota_deadline),
                        directory / "codex/auth.json", record["account_id"], record["email"],
                        on_windows=record_windows, retry=retry if not (job.get("login_recovery") or recovery) else None)
                except ValueError as exc:
                    rpc.diagnostics["rpc_failure"] = getattr(exc, "failure", {})
                    raise ActionError(str(exc), 502) from None
                finally:
                    if retry.get("receipt"):
                        receipt = diagnostic_evidence.safe_failure({"quota_retry": retry["receipt"]})["quota_retry"]
                        rpc.diagnostics["quota_retry"] = receipt
                        lease.state["last_quota_retry"] = {"account_id": record["account_id"], "account_label": record["email"],
                            "operation_id": record["operation"]["id"], "at": now(), **receipt}
                        if rpc.diagnostics.get("rpc_failure"):
                            rpc.diagnostics["rpc_failure"]["quota_retry"] = receipt
                    elif retry.get("blocked"):
                        rpc.diagnostics.setdefault("rpc_failure", {})["quota_retry_blocked"] = retry["blocked"]
                self.observe_permission(directory, record, after, explicit=True)
                self.update(directory, record, stage="succeeded", quota_status="observed", after=after,
                            detail="已读取服务端配额，本次未发送消息。")
                return
            if not job.get("verify_saved") and (job.get("login_recovery") or force_login or not self.identity(rpc, directory, record)):
                if not record["operation"].get("login_only"):
                    raise ActionError("登录态不可用，请单独登录；本次未发送消息。", 409, "needsLogin")
                if browser:
                    self.update(directory, record, stage="login", browser_quota_dispatched=False, detail="正在通过已确认的原设备出口提交官方授权。")
                    permit_dispatch(browser.allow_outbound)
                else:
                    self.update(directory, record, stage="login_queued", detail="等待逐个授权；轮到此账号后显示设备码，已有登录态的账号会继续处理。")
                    while not login_slot:
                        check_login_queue()
                        login_slot = self.login_slot.acquire(timeout=.25)
                    # A preceding login may have hit its rate limit while we waited.
                    check_login_queue()
                    login = rpc.request("account/login/start", {"type": "chatgptDeviceCode"}, time.monotonic() + 30)
                    url = login.get("verificationUrl", "")
                    parsed = urlparse(url)
                    if parsed.scheme != "https" or parsed.netloc != "auth.openai.com" or not login.get("userCode") or not login.get("loginId"):
                        raise ActionError("Codex 未返回有效的官方设备授权信息。请更新 CLI。", 502)
                    job["authorization"] = {"verification_url": url, "user_code": login["userCode"]}
                    self.update(directory, record, stage="login", detail="请在 OpenAI 官方页面登录所选邮箱，再输入下方设备码。邮箱验证码也在官方页面填写。")
                completed = rpc.event("account/login/completed", lambda p: p.get("loginId") == login["loginId"], time.monotonic() + LOGIN_SECONDS)
                job["authorization"] = {}
                if not completed.get("success"):
                    detail = completed.get("error")
                    # Ordinary login may not have a credential file with which
                    # to redact arbitrary client text. Retain only this exact
                    # transport envelope; recovery has its saved secret set.
                    if not job.get("login_recovery") and detail != "error sending request for url (https://auth.openai.com/api/accounts/deviceauth/token)":
                        detail = None
                    if browser:
                        detail = None  # OAuth callback errors can contain ephemeral secrets.
                    if isinstance(detail, str):
                        known = [*codex_quota.credential_secrets(directory / "codex/auth.json"), job.get("login_access_before"), login.get("userCode")]
                        for secret in sorted({s for s in known if isinstance(s, str) and s}, key=len, reverse=True):
                            detail = detail.replace(secret, "[redacted]")
                    rpc.diagnostics["login_completion"] = {"success": False,
                        "detail": diagnostic_evidence.safe_upstream_detail(detail)}
                    if completed.get("error") == "device auth failed with status 429 Too Many Requests":
                        raise LoginRateLimited()
                    if browser:
                        raise ActionError("官方浏览器授权未完成。请在原卡核对已保存的登录结果与暂停状态。", 502)
                    raise ActionError("官方授权未完成，本次设备码已停止使用。请重新发起操作获取新码；本次未发送消息。", 502)
                if login_slot:
                    self.login_slot.release()
                    login_slot = False
                rpc.diagnostics["login_completion"] = {"success": True}
                if record.get("restore_login") and login_digest == codex_quota.credential_digest(directory / "codex/auth.json"):
                    raise ActionError("未确认新的登录凭据，仍须重新登录。", 409, "loginIdentityUnverified")
                if not permit_dispatch(lambda: self.identity(rpc, directory, record)):
                    raise ActionError("授权已完成，官方客户端仍未返回此账号的登录态。", 502, "loginIdentityUnverified")
                if force_login and login_digest == codex_quota.credential_digest(directory / "codex/auth.json"):
                    raise ActionError("授权未确认保存新凭据，旧凭据限制保留；请重新登录。", 409, "loginIdentityUnverified")
            if job.get("login_recovery"):
                try:
                    after_access = json.loads((directory / "codex/auth.json").read_text()).get("tokens", {}).get("access_token")
                except (OSError, ValueError, AttributeError):
                    raise ActionError("无法核对本次登录保存的凭据。", 409, "loginIdentityUnverified") from None
                if not job.get("verify_saved") and (not isinstance(after_access, str) or not after_access or after_access == job["login_access_before"]):
                    raise ActionError("官方授权未确认保存新凭据，未复查配额；暂停保留。", 502, "loginIdentityUnverified")
                def read_login_quota():
                    self.update(directory, record, stage="reading", **({"browser_quota_dispatched": True} if browser else {}),
                        detail=("正在使用已保存凭据复验配额；不重新授权或发送消息。" if job.get("verify_saved")
                                else "官方授权已完成，正在复验本账号配额；本次不发送消息。"))
                    return codex_quota.read_bound(
                        lambda method, params: rpc.request(method, params, time.monotonic() + 20),
                        directory / "codex/auth.json", record["account_id"], record["email"], on_windows=record_windows)
                after = permit_dispatch(read_login_quota)
                if job.get("verify_saved"):
                    check_saved_login()
                from agent_monitor.quota import quota_applicability
                if not quota_applicability.current_window(after):
                    rpc.diagnostics["rpc_failure"] = {"stage": "quota_parse", "kind": "invalid_result",
                        "detail": "复验未返回当前有效配额窗口，暂停保留。"}
                    raise ActionError("复验未返回当前有效配额窗口，暂停保留。", 502)
                try:
                    observed_route = browser.diagnostic_route(rpc.network_route) if browser else rpc.network_route
                    rpc.diagnostics["network"] = network_policy.observations(observed_route)
                except client_network.NetworkError:
                    rpc.diagnostics["network"] = {"coverage": "unavailable", "events": []}
                proof = {"operation_id": record["operation"]["id"], "pause_id": recovery["pause_id"],
                    "active_id": lease.state["active"]["id"], "probe_id": lease.state["pause"]["probe_attempt"]["id"],
                    "observed_at": after["observed_at"], "peer_pid": getattr(getattr(rpc, "process", None), "pid", None)}
                if isinstance(lease, account_holds.ScopedLease):
                    proof["shared_active_id"] = lease.shared.state["active"]["id"]
                self.update(directory, record, stage="saving", candidate_quota=after, recovery_admission=proof,
                            diagnostics=copy.deepcopy(rpc.diagnostics),
                            detail="已取得配额，正在核验有效窗口并保存、发布与结清原任务。")
                rpc.close()
                rpc = None
                try:
                    # This peer is closed and its verified reading is already on
                    # disk. Release only its admission markers, retaining locks
                    # through publication. A spent probe cannot reach upstream again.
                    local_lease = lease
                    self.update(directory, record, recovery_admission={**proof, "peer_closed": True})
                    if isinstance(lease, account_holds.ScopedLease):
                        lease.shared.finish_request()
                        local_lease = lease.local
                    local_lease.finish_request(local_commit={"profile_id": record["id"],
                        "operation_id": record["operation"]["id"], "observed_at": after["observed_at"]})
                    save_windows()
                    self.finish_reauthorization(directory, record, job, lease.controls, lease.state, after)
                except Cancelled:
                    raise
                except Exception as exc:
                    record["operation"].setdefault("diagnostics", {})["local_commit"] = diagnostic_evidence.failure_details(exc, stage="recovery_commit",
                        detail="本地配额保存或发布未完成，已有候选结果与暂停保留。")
                    raise ActionError("配额复验已有结果，但本地保存或发布未完成；暂停保留。请先核对已有结果，不要重新授权。", 502) from None
                return
            if record["operation"].get("login_only"):
                self.update(directory, record, stage="succeeded", detail="已完成登录，本次未发送消息或查询配额。请重新选择后续操作。")
                return
            deadline = time.monotonic() + SEND_SECONDS
            if isinstance(selected, client_network.ConfirmedRoute):
                try:
                    selected.check_before_start()
                except client_network.ConfirmationChanged as exc:
                    # Identity was checked, but the quota RPC and send have not
                    # started. Keep this batch pending for a fresh confirmation.
                    if job.get("batch_stopped") is not None:
                        job["batch_stopped"].set()
                    raise ActionError("原出口确认已失效，未查询配额或发送消息。网络稳定后请从原批次重新确认。", 409, "locallyPaused") from exc
            before = quota_reading(rpc.request("account/rateLimits/read", {}, min(deadline, time.monotonic() + 15)),
                                   record["account_id"], on_windows=record_windows)
            self.update(directory, record, before=before)
            self.observe_permission(directory, record, before, explicit=recheck_quota)
            if not before["codex_quota_available"]:
                raise ActionError("发送前未取得目标 Codex 配额，未发送消息。可仅刷新配额重查。", 502)
            if quota_denied(before):
                raise ActionError("发送前服务端明确限制了额度使用；本次未发送消息，可仅刷新配额查看。", 409, "usageLimitExceeded")
            if recheck_quota and before.get("ordinary_usage_allowed") is not True:
                raise ActionError("本次配额查询未明确允许使用，未发送消息。请在取得明确许可后继续。", 502, "quotaPermissionUnknown")
            from agent_monitor.quota import quota_applicability
            if (any(before.get(key) is not None and before[key] >= 100 for key in ("five_hour_used_pct", "seven_day_used_pct"))
                    or any(w["used_pct"] >= 100 for w in quota_applicability.additional_windows(before))):
                raise ActionError("发送前目标窗口已显示 100%，本次保守跳过发送；这不是服务端明确拒绝。可稍后仅刷新配额。", 409, "quotaAtCapacity")
            configuration = rpc.request("config/read", {"includeLayers": True, "cwd": str(directory / "work")},
                                        min(deadline, time.monotonic() + 20))
            options, profile = restricted_thread_options(configuration)
            thread = rpc.request("thread/start", {**options, "ephemeral": True, "cwd": str(directory / "work"),
                                 "approvalPolicy": "never",
                                 "baseInstructions": "Respond briefly to the user's message.",
                                 "developerInstructions": "This is a connectivity check. Reply with OK."}, deadline)
            verify_restricted_thread(thread, profile)
            provider = send_provider(configuration, thread.get("modelProvider"))
            thread_id = thread["thread"]["id"]
            identifiers = {"thread_id": safe_protocol_id(thread_id)} if safe_protocol_id(thread_id) else {}
            # The pre-send quota check and thread setup can outlive the
            # confirmed route. A local refusal here still proves no turn ran.
            if isinstance(selected, client_network.ConfirmedRoute):
                try:
                    check_route_before_start()
                except client_network.NetworkError as exc:
                    if job.get("batch_stopped") is not None:
                        job["batch_stopped"].set()
                    raise ActionError("无法确认设备仍使用原出口。已查询配额，未发送消息。请检查设备连接并重新确认出口。", 409, "locallyPaused") from exc
            # Commit unknown before transmission: lost acknowledgement is not proof of no usage.
            self.update(directory, record, stage="sending", message_status="unknown", diagnostics=identifiers,
                        message=secrets.choice(MESSAGES),
                        detail="正在发送一条短消息；中断后不会自动重发。")
            turn = rpc.request("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": record["operation"]["message"]}],
                                              "environments": []}, deadline)
            turn_id = turn["turn"]["id"]
            if safe_protocol_id(turn_id):
                identifiers["turn_id"] = safe_protocol_id(turn_id)
                self.update(directory, record, diagnostics=dict(identifiers))
            completed = rpc.event("turn/completed", lambda p: p.get("threadId") == thread_id and p.get("turn", {}).get("id") == turn_id, deadline)
            if completed["turn"].get("status") != "completed":
                failure = send_failure.completed_failure(completed["turn"], thread_id, getattr(rpc, "pending", ()), provider,
                    secrets=(*getattr(rpc, "redaction_values", ()), *codex_quota.credential_secrets(directory / "codex/auth.json")))
                status = "failed" if failure["turn_status"] == "failed" else "unknown"
                self.update(directory, record, message_status=status, failure=failure)
                raise ActionError(failure["summary"], 502)
            self.update(directory, record, stage="reading", message_status="succeeded", detail="消息已完成，正在查询服务端配额。")
            quota_deadline = time.monotonic() + 20
            def check_reread_context():
                route = job.get("network_route")
                if not isinstance(route, client_network.ConfirmedRoute) or not route.post_send_reread:
                    return "原发送确认未包含本次补读"
                try:
                    route.check_reread_route(rpc.network_route, quota_deadline, job["cancelled"])
                except client_network.NetworkError as exc:
                    return str(exc)
                if job["cancelled"].is_set():
                    return "操作已取消"
                try:
                    check_account_hold()
                except ActionError as exc:
                    return str(exc)
                return None

            retry = {"original_digest": original_digest, "deadline": quota_deadline,
                     "client_info": getattr(rpc, "client_info", {}), "check_context": check_reread_context}
            try:
                after = codex_quota.read_bound(lambda method, params: rpc.request(method, params, quota_deadline),
                    directory / "codex/auth.json", record["account_id"], record["email"],
                    retry=retry, allow_empty_first_read=True, on_windows=record_windows)
                self.observe_permission(directory, record, after)
                has_reset = after["seven_day_resets_at"] is not None
                details = "消息已完成，" + ("自动补读已取得配额。" if retry.get("receipt") else "")
                details += "已读取服务端重置时间；这不保证窗口已固定或重置。" if has_reset else "服务端未返回七天窗口重置时间。"
                identifiers.update({"quota_retry": retry["receipt"]} if retry.get("receipt") else {})
                self.update(directory, record, stage="succeeded" if has_reset else "partial", quota_status="observed",
                            after=after, diagnostics=identifiers, detail=details)
            except (ActionError, codex_quota.ReadingError) as exc:
                if retry.get("receipt"):
                    rpc.diagnostics["quota_retry"] = retry["receipt"]
                    decision = "自动补读一次后仍未取得可用配额。"
                else:
                    reason = retry.get("blocked") or (str(exc) if isinstance(exc, (codex_quota.ReadingError, Cancelled))
                        else "此次错误不符合自动补读条件")
                    decision = "已跳过自动补读：" + reason + "。"
                if getattr(exc, "failure", None):
                    rpc.diagnostics["rpc_failure"] = diagnostic_evidence.safe_failure(exc.failure)
                rpc.diagnostics.setdefault("rpc_failure", {})["network"] = diagnostic_evidence.safe_network(
                    network_policy.observations(rpc.network_route))
                # Inspect only the existing child tunnel, before its scope is released.
                # This diagnostic must never spend a new quota request or extend the read deadline.
                selected = job.get("network_route")
                if (isinstance(selected, client_network.ConfirmedRoute) and isinstance(rpc.network_route, str)
                        and not job["cancelled"].is_set() and time.monotonic() < quota_deadline):
                    try:
                        rpc.diagnostics["network_at_failure"] = selected.failure_observations(
                            rpc.network_route, deadline=min(quota_deadline, time.monotonic() + 2))
                    except (client_network.NetworkError, OSError, ValueError, KeyError, TypeError):
                        rpc.diagnostics["network_at_failure"] = {"coverage": "unavailable", "events": []}
                failure = {"category": getattr(exc, "category", "unknown"), "stage": "reading"}
                self.restrict(directory, record, failure)
                if lease:
                    self.pause_operation(lease, record, rpc, "quotaReadFailed")
                if job.get("batch_stopped") is not None:
                    job["batch_stopped"].set()
                self.update(directory, record, stage="partial", quota_status="failed", failure=failure,
                            diagnostics={**record["operation"].get("diagnostics", {}), **copy.deepcopy(rpc.diagnostics)},
                            detail="消息已完成。" + decision + "后续请求已暂停，可从原机器的恢复卡继续查询配额。")
                record["last_failure"] = copy.deepcopy(record["operation"])
                self.save(directory, record)
        except Cancelled:
            if job.get("staged_record") and lease is None:
                return  # Durable profile still holds the exact original task.
            if rpc:
                record.setdefault("restrictions", {})["unknown"] = {"category": "cancelled", "created_at": now()}
                if lease:
                    lease.pause("cancelled")
                if job.get("batch_stopped") is not None:
                    job["batch_stopped"].set()
            self.update(directory, record, stage="cancelled", detail="操作已取消。若消息已发出，额度消耗不会撤回；发送结果见下方。")
            if rpc:
                record["last_failure"] = copy.deepcopy(record["operation"])
                self.save(directory, record)
        except Exception as exc:
            if (job.get("login_recovery") and lease is None
                    and isinstance(exc, ActionError) and exc.category == "locallyPaused"):
                # Restore the resumable task and its failure atomically with
                # the outcome of this later, locally refused attempt.
                original = job["original_record"]
                refusal = {"operation_id": original["operation"]["id"],
                           "pause_id": job["login_recovery"]["pause_id"], "observed_at": now(),
                           **job.get("admission_refusal", {}),
                           "detail": diagnostic_evidence.safe_upstream_detail(str(exc)),
                           **({"request_id": job["login_recovery"]["request_id"]} if job["login_recovery"].get("request_id") else {})}
                write_record(directory / "profile.json", {**original, "last_recovery_refusal": refusal})
                return
            if isinstance(exc, LoginRateLimited):
                with self.guard:
                    self.login_generation += 1
            detail = str(exc) if isinstance(exc, ActionError) else "操作未完成，请检查 Codex CLI 或服务状态目录。"
            if record["operation"]["message_status"] == "unknown":
                detail += " 发送结果未知，可能已消耗额度，已暂停后续请求；请先核对原始结果。"
            failure = record["operation"].get("failure") or {
                "stage": record["operation"]["stage"],
                "category": exc.category if isinstance(exc, ActionError) else "unknown",
            }
            # Preserve the exact structured upstream fact as an actionable
            # account state; generic 401s remain unclassified.
            if (record["operation"]["message_status"] == "unknown" and failure["stage"] == "sending"
                    and not failure.get("turn_status")):
                failure = send_failure.unconfirmed(failure, rpc, thread_id, turn_id, provider,
                    secrets=(*getattr(rpc, "redaction_values", ()), *codex_quota.credential_secrets(directory / "codex/auth.json")))
                record["operation"]["failure"] = failure
            rpc_failure = (getattr(rpc, "diagnostics", {}) or {}).get("rpc_failure")
            if codex_quota.authentication_quota_failure(rpc_failure):
                failure["category"] = "needsReauth"
            digest = getattr(exc, "account_quota_rejection", None)
            scoped_recovery = (isinstance(lease, account_holds.ScopedLease) and job.get("login_recovery")
                and record["operation"].get("login_only") and record["operation"]["message_status"] == "not_sent")
            recovery_scope = None
            if scoped_recovery and digest and record["operation"]["stage"] == "reading":
                recovery_scope = "recoveryCredentialRejected"
            elif (scoped_recovery and failure["category"] == "loginIdentityUnverified"
                    and (getattr(rpc, "diagnostics", {}).get("login_completion") or {}).get("success") is True
                    and record["operation"]["stage"] == "login"):
                recovery_scope = "loginIdentityUnverified"
            if recovery_scope:
                try:
                    if digest:
                        lease.local.state.setdefault("rejected_credentials", {}).setdefault(digest, now())
                    self.pause_operation(lease.local, record, rpc, recovery_scope)
                except (OSError, RuntimeError):
                    recovery_scope = None  # Without the narrower durable protection, retain the shared lane.
            scoped_rejection = bool(digest and lease and record["operation"].get("refresh_only")
                and not record["operation"].get("login_only") and record["operation"]["message_status"] == "not_sent")
            if scoped_rejection:
                try:
                    local = account_holds.controls(self.root.parent, record["account_id"], record["email"]).acquire("codex")
                    try:
                        local.state.setdefault("rejected_credentials", {}).setdefault(digest, now())
                        self.pause_operation(local, record, rpc, "quotaAuthenticationFailed")
                    finally:
                        local.close()
                except (OSError, RuntimeError):
                    scoped_rejection = False  # Unrecorded scope cannot authorize continuation.
            self.restrict(directory, record, failure)
            if record["operation"]["message_status"] == "unknown":
                record.setdefault("restrictions", {})["unknown"] = {"category": failure["category"], "created_at": now()}
            benign = recovery_scope or scoped_rejection or failure["category"] in ("needsLogin", "accountDisabled", "unauthorized", "missingCli", "networkPolicyUnavailable", "usageLimitExceeded", "quotaAtCapacity", "quotaPermissionUnknown", "locallyPaused")
            if record["operation"]["message_status"] == "unknown":
                benign = False
            if failure["category"] == "clientNetworkDisconnected" and rpc is None:
                # A missing device before RPC creation is a local prerequisite,
                # not evidence of an upstream failure. Stop only this batch.
                benign = True
                if job.get("batch_stopped") is not None:
                    job["batch_stopped"].set()
            diagnostics = {**record["operation"].get("diagnostics", {}), **copy.deepcopy(getattr(rpc, "diagnostics", {}))}
            route = getattr(rpc, "network_route", None)
            if isinstance(route, str) and job.get("browser"):
                try:
                    route = job["browser"].diagnostic_route(route)
                except client_network.NetworkError:
                    route = None
            if isinstance(route, str):
                diagnostics["network"] = network_policy.observations(route)
                selected = job.get("network_route")
                if (record["operation"]["stage"] == "login"
                        and (diagnostics.get("login_completion") or {}).get("success") is False
                        and isinstance(selected, client_network.ConfirmedRoute)):
                    # The relay's last asynchronous report can predate the closure of an active tunnel.
                    try:
                        diagnostics["network_at_failure"] = selected.failure_observations(route, deadline=time.monotonic() + 2)
                    except client_network.NetworkError:
                        diagnostics["network_at_failure"] = {"coverage": "unavailable", "events": []}
            if not benign:
                if lease:
                    self.pause_operation(lease, record, rpc, "operationFailed")
                if job.get("batch_stopped") is not None:
                    job["batch_stopped"].set()
            rejections = rpc.rejections(thread_id, turn_id) if rpc else []
            for rejection in rejections:
                self.restrict(directory, record, rejection)
                if restriction_key(rejection) != "quota" and rejection.get("category") != "unauthorized":
                    if lease and not lease.state.get("pause"):
                        self.pause_operation(lease, record, rpc, "upstreamRejected")
                    if job.get("batch_stopped") is not None:
                        job["batch_stopped"].set()
            if rejections:
                diagnostics["rejections"] = rejections
            for name, value in (("thread_id", thread_id), ("turn_id", turn_id)):
                if safe_protocol_id(value) is not None:
                    diagnostics[name] = safe_protocol_id(value)
            if failure["category"] == "timeout" and thread_id and turn_id and not job["cancelled"].is_set():
                try:
                    rpc.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, time.monotonic() + INTERRUPT_SECONDS)
                    diagnostics["interrupt"] = "acknowledged"
                except Exception:
                    diagnostics["interrupt"] = "unconfirmed"
            self.update(directory, record, diagnostics=diagnostics)
            self.update(directory, record, stage="failed", detail=detail, failure=failure)
            if failure["category"] != "locallyPaused":
                record["last_failure"] = copy.deepcopy(record["operation"])
                self.save(directory, record)
        finally:
            try:
                try:
                    if rpc:
                        rpc.close()
                finally:
                    if job.get("browser"):
                        job["browser"].close()
            except Exception as exc:
                job["cleanup_error"] = exc
                raise
            finally:
                try:
                    if lease:
                        save_windows()
                        lease.close(completed="cleanup_error" not in job and not job.get("recovery_committed"))
                except Exception as exc:
                    job["cleanup_error"] = exc
                    raise
                finally:
                    if browser_slot:
                        self.browser_slot.release()
                    if login_slot:
                        self.login_slot.release()
                    if slot:
                        self.slots.release()
                    with self.guard:
                        job["authorization"] = {}
                        if "cleanup_error" not in job:
                            self.jobs.pop(record["id"], None)
                        elif job.get("batch_stopped") is not None:
                            job["batch_stopped"].set()
                        lock.close()
                        job["done"].set()

    def close(self):
        with self.guard:
            self.stopping = True
            jobs = list(self.jobs.values())
            for job in jobs:
                job["cancelled"].set()
        # One shared deadline per phase, not three seconds per queued account.
        for force in (False, True):
            for job in jobs:
                if job["thread"].is_alive() and job.get("rpc"):
                    job["rpc"].interrupt(force=force)
            deadline = time.monotonic() + 3
            for job in jobs:
                job["thread"].join(timeout=max(0, deadline - time.monotonic()))
            if not any(job["thread"].is_alive() for job in jobs):
                if any("cleanup_error" in job for job in jobs):
                    raise RuntimeError("账号子进程回收失败，已拒绝重启；请检查服务日志。")
                return
        raise RuntimeError("账号子进程清理未完成，已拒绝重启；请检查服务日志。")


from agent_monitor.paths import state_path

manager = Manager(state_path("codex-accounts"))
atexit.register(manager.close)
