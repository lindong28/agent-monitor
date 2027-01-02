"""Read the current native Grok login and allowance from a private ACP process.

No prompts, terminal input, leader socket, sessions or metrics. A login record
may be expired. The official billing extension authenticates its own request.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import tempfile
import time

from agent_monitor.accounts import client_policy, client_process, grok_client, grok_metrics, grok_terminal
from agent_monitor.contracts.session import timestamp
from agent_monitor.network import network_policy


CHAT = "https://cli-chat-proxy.grok.com"
ORIGINS = ("https://auth.x.ai", "https://accounts.x.ai", "https://api.x.ai", CHAT,
           "https://grok.com", "https://code.grok.com", "https://console.x.ai")
SCOPE = "grok-native-acp-allowance-v1"
BUILD = grok_terminal.BUILD
MIN_INTERVAL = 3600
SOURCE = "Grok 原生查询"
UNAVAILABLE = "请在原机用 grok 核对登录、客户端版本及设置。"
VERIFY = "请先在原机读取当前 Grok 账号，再刷新额度。"
MISMATCH = "Grok 登录或设置有变化，未更新额度。请在原机核对原账号和团队，重新读取后手动刷新。"
MISSING = "未取得可核对的个人套餐，保留上次读数。可在原机用 Grok 的 /usage 核对。"
PERIODS = {"USAGE_PERIOD_TYPE_WEEKLY": "每周套餐额度", "USAGE_PERIOD_TYPE_MONTHLY": "每月套餐额度"}


def slot(p):
    return (p["id"] == "native" and not p["managed"] and not p.get("identity") and not p.get("bound")
            and not p.get("conflict") and not p.get("restored_email"))


def subject(value):
    return _key(grok_metrics.display(value))


def _key(seen):
    if seen and seen.get("email"):
        return seen["account_id"], seen["workspace"], seen["email"].casefold()


def files(home):
    """Grok hot-reloads the login. Inspect metadata only, including on A/B/A."""
    try:
        if not home.is_dir() or home.resolve() != home:
            return None
        stamps = []
        for name in ("auth.json", "config.toml", "auth-xai-subscription-token.json"):
            path = home / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                if name != "auth-xai-subscription-token.json":
                    return None
                stamps.append(None)
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or info.st_mode & (0o022 if name == "config.toml" else 0o077)):
                return None
            stamps.append((info.st_dev, info.st_ino, getattr(info, "st_birthtime", None),
                           info.st_ctime_ns, info.st_mtime_ns, info.st_size))
        return client_policy.digest(stamps)
    except (OSError, RuntimeError):
        return None


def epoch(store):
    stamp = files(store.client.native_home())
    try:
        change = grok_terminal.generation(store)
    except (OSError, ValueError, RecursionError):
        return None
    return client_policy.digest((stamp, change)) if stamp and change else None


def reading(value):
    if not isinstance(value, dict) or value.get("source") != SOURCE:
        return None
    seen = grok_metrics.display(value.get("observed_identity"))
    observed = timestamp(value.get("observed_at"))
    rows = client_policy.windows(value.get("windows"))
    if (not subject(seen) or not observed or seen["observed_at"] != observed
            or seen["source"] != grok_metrics.LOGIN or not rows or len(rows) != 1):
        return None
    row = rows[0]
    if (row["label"] not in PERIODS.values() or row["unit"] != "percent" or row["remaining"] is None
            or not row["reset_at"] or datetime.fromisoformat(row["reset_at"]) <= datetime.fromisoformat(observed)
            or set(row) != {"label", "unit", "remaining", "reset_at"}):
        return None
    return dict(source=SOURCE, observed_identity=seen, observed_at=observed, windows=rows)


def registered_identity(p):
    """An accepted plan or its restored directory entry. Never infer this from a live terminal."""
    registered = None
    if "restored_grok" in p:
        registered = grok_metrics.identity_fields(p["restored_grok"])
        if not _key(registered) or registered != p["restored_grok"]:
            raise ValueError
    # A successful native check writes the plan and its epoch together.
    # Never let a lost plan replace the last identifiable backup with a name.
    if "native_plan" in p or ("native_epoch" in p and not registered):
        saved = reading(p.get("native_plan"))
        if not saved or (registered and subject(saved["observed_identity"]) != _key(registered)):
            raise ValueError
        return grok_metrics.identity_fields(saved["observed_identity"])
    return registered


def require_new_observation(p, previous=None):
    """A later failed read must not lower the cutoff for surviving records."""
    after = datetime.now(timezone.utc)
    for value in (p.get("native_reconnect_after"), (previous or {}).get("observed_at")):
        if normalized := timestamp(value):
            after = max(after, datetime.fromisoformat(normalized))
    p["native_reconnect_after"] = after.isoformat()


def matches_registration(p, value):
    seen = grok_metrics.display(value)
    if not seen:
        return False
    if "native_reconnect_after" in p:
        after = timestamp(p["native_reconnect_after"])
        if not after or datetime.fromisoformat(seen["observed_at"]) <= datetime.fromisoformat(after):
            return False
    try:
        registered = registered_identity(p)
    except ValueError:
        return False
    return not registered or _key(registered) == _key(seen)


def expected(store, p):
    if not slot(p):
        return None
    value, error = grok_terminal.observation(store)
    if not error and matches_registration(p, value):
        return subject(value)


def complete_profile(p):
    return bool(reading(p.get("native_plan")))


def current(store, p):
    return bool(p.get("native_epoch") and p["native_epoch"] == epoch(store) and expected(store, p))


def revoke(p, reason):
    p.update(automatic=False, automatic_notice=reason)
    p.pop("enrollment", None)
    if p.get("native_plan"):
        p["quota_historical"] = True


def commit_check(store, p, runtime, action, result):
    """Do not let network loss, cancellation or a late reply hide a switch."""
    stamp = getattr(runtime, "shared_epoch", None)
    if not stamp or stamp != epoch(store) or result.get("revoke"):
        return mismatch()
    if result.get("status") == "completed":
        if action == "quota":
            incoming = reading(result.get("native_quota"))
            if (not incoming or result.get("native_epoch") != stamp or not runtime.shared_login
                    or runtime.shared_login != expected(store, p)
                    or subject(incoming["observed_identity"]) != runtime.shared_login):
                return mismatch()
        elif not slot(p) or not matches_registration(p, result.get("observation")):
            return mismatch()
    return result


def facts(store, p):
    """Pair the old balance only with its original subject, even on rollback."""
    seen, notice = grok_terminal.observation(store)
    try:
        registered_identity(p)
    except ValueError:
        return {}, MISMATCH
    saved = reading(p.get("native_plan"))
    if not saved:
        if seen and not matches_registration(p, seen):
            return {}, MISMATCH
        return ({"observed_identity": seen} if seen else {}), notice
    row = dict(observed_identity=saved["observed_identity"], quota=saved, native_query_at=saved["observed_at"])
    if not current(store, p):
        row.update(automatic=False, quota_historical=True)
        notice = MISMATCH
    if seen and subject(seen) == subject(saved["observed_identity"]) and seen["source"] == grok_metrics.SOURCE:
        row["terminal_observed_at"] = seen["observed_at"]
    return row, notice


def plan_window(value, now):
    # xai-org/grok-build, xai-grok-shell/src/extensions/billing.rs:
    # creditUsagePercent is *used*. Never interpret on-demand money as credits.
    if not isinstance(value, dict) or value.get("error") or value.get("partialFailure"):
        return None
    config = value.get("config")
    if (not isinstance(config, dict) or config.get("isUnifiedBillingUser") is not True
            or config.get("managedByTeam") or config.get("partialFailure")):
        return None
    used, period = config.get("creditUsagePercent"), config.get("currentPeriod")
    if not client_policy.numeric(used) or used > 100 or not isinstance(period, dict):
        return None
    kind = period.get("type")
    if not isinstance(kind, str) or kind not in PERIODS:
        return None
    try:
        start, end = (datetime.fromisoformat(grok_client._reset_at(period[k])) for k in ("start", "end"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    days = (end - start) / timedelta(days=1)
    if not start <= now < end or not (days == 7 if kind.endswith("WEEKLY") else 28 <= days <= 31):
        return None
    return dict(label=PERIODS[kind], remaining=100 - used, unit="percent", reset_at=end.isoformat())


class LoginChanged(ValueError):
    pass


def _settings(home, wd):
    settings = grok_terminal._settings(home, project=wd)
    servers, models = settings.get("mcp_servers", {}), settings.get("model", {})
    if (not isinstance(servers, dict) or not isinstance(models, dict)
            or any(not isinstance(v, dict) or set(v) - {"rate_limit_retry_threshold"} for v in models.values())
            or set(settings.get("cli", {})) - {"auto_update", "installer"}):
        raise ValueError
    return {key: {"enabled": False} for key in servers}


def _environment(work, home, servers, route):
    env = dict(HOME=str(Path.home()), TMPDIR=str(work), PATH="/usr/bin:/bin:/usr/sbin:/sbin",
               LANG="en_US.UTF-8", SHELL="/bin/sh", BROWSER="/usr/bin/false", TERM="dumb",
               USER=os.environ.get("USER", ""), LOGNAME=os.environ.get("LOGNAME", ""),
               NO_COLOR="1",
               AGENT_MSG_DISABLE="1", GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0")
    env.update(grok_client.environment(home, managed=True))
    settings = {"mcp_servers": servers, "features": {"writeback": False},
                "telemetry": {"otel_enabled": False, "otel_logs_exporter": "none", "otel_traces_exporter": "none"}}
    env.update(GROK_CONFIG=json.dumps(settings), GROK_DISABLE_API_KEY_AUTH="1",
               GROK_CLAUDE_MCPS_ENABLED="0", GROK_CURSOR_MCPS_ENABLED="0",
               GROK_MANAGED_MCPS_ENABLED="0", GROK_DISABLE_EXPERIMENTS="1")
    if hasattr(route, "environment"):
        env = route.environment(env)
    else:
        with network_policy.using_route(route.endpoint):
            env = network_policy.child_environment(env, scope=os.urandom(16).hex())
    return env


def _command(binary, work, home, wd, endpoint):
    q = client_process._quoted
    args = ("agent", "--no-leader", "stdio")
    cmd = list(client_process.guarded_command(binary, args, work, work, endpoint))
    # No listener, leader, project, browser or external tools.
    rules = cmd[2].splitlines()
    rules.remove("(deny process-fork)")
    dirs = {d for path in (home, wd) for d in (path, *path.parents)}
    rules.extend([
        "(allow file-read-metadata " + " ".join("(literal " + q(p) + ")" for p in dirs) + ")",
        "(allow file-read* (literal " + q(wd) + ") (literal " + q(Path.home()) + "))",
        "(allow file-read* (subpath " + q(home) + "))",
        "(allow file-write* (literal " + q(home / "auth.json") + "))",
        "(allow network-bind network-inbound network-outbound (local unix-socket (subpath "
        + q(work) + ")) (remote unix-socket (subpath " + q(work) + ")))",
        '(deny mach-lookup (global-name "com.apple.SecurityAgent"))',
    ])
    for name in ("hooks", "sessions", "installed-plugins", "rules", "history", "history.jsonl"):
        rules.append("(deny file-read* file-write* (subpath " + q(home / name) + "))")
    cmd[2] = "\n".join(rules)
    return cmd


class Protocol:
    """Use only the private, directly owned child's standard I/O."""

    def __init__(self, child, cancel, unchanged):
        self.child, self.cancel, self.unchanged = child, cancel, unchanged
        self.deadline = time.monotonic() + 53
        self.remaining = client_process.OUTPUT_LIMIT
        self.buffer = b""
        self.index = 0

    def _request(self, method):
        if not self.unchanged():
            raise LoginChanged
        if self.cancel.is_set() or time.monotonic() >= self.deadline:
            raise InterruptedError
        self.index += 1
        index = self.index
        params = {"protocolVersion": 1, "clientCapabilities": {}} if method == "initialize" else {}
        data = dict(jsonrpc="2.0", id=index, method=method, params=params)
        self.child.stdin.write(json.dumps(data).encode() + b"\n")
        self.child.stdin.flush()
        deadline = min(self.deadline, time.monotonic() + (17 if method == "_x.ai/billing" else 10))
        while time.monotonic() < deadline and not self.cancel.is_set():
            if b"\n" not in self.buffer:
                if not select.select([self.child.stdout], [], [], .2)[0]:
                    continue
                raw = os.read(self.child.stdout.fileno(), 16384)
                self.remaining -= len(raw)
                if not raw or self.remaining < 0:
                    raise ValueError
                self.buffer += raw
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            msg = json.loads(line, object_pairs_hook=grok_client._unique_object,
                             parse_constant=grok_client._invalid_constant)
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise ValueError
            if "id" not in msg and isinstance(msg.get("method"), str):
                continue
            if (type(msg.get("id")) is not int or msg["id"] != index or "error" in msg or "method" in msg
                    or not isinstance(msg.get("result"), dict)):
                raise ValueError
            return msg["result"]
        raise TimeoutError

    def _account(self):
        reply = self._request("_x.ai/auth/info")
        reading = grok_metrics.display(dict(source=grok_metrics.LOGIN, observed_at=datetime.now(timezone.utc).isoformat(),
                                            account_id=reply.get("principalId"), workspace=reply.get("teamId"),
                                            email=reply.get("email")))
        if (not subject(reading) or not client_policy.printable(reply.get("methodId"))
                or not client_policy.printable(reply.get("principalType")) or reply.get("organizationId")
                or reply.get("userBlockedReason") or reply.get("teamBlockedReasons") != []):
            raise LoginChanged
        return reading, (reply["methodId"], reply["principalType"])

    def read(self, expected):
        version = self._request("initialize").get("protocolVersion")
        if type(version) is not int or version != 1:
            raise ValueError
        first, mode = self._account()
        if expected is not None and subject(first) != expected:
            raise LoginChanged
        if expected is not None:
            data = self._request("_x.ai/billing")
        again, after = self._account()
        if subject(first) != subject(again) or mode != after or not self.unchanged():
            raise LoginChanged
        result = dict(observation=again)
        if expected is not None:
            window = plan_window(data, datetime.fromisoformat(again["observed_at"]))
            if not window:
                raise ValueError
            result["native_quota"] = dict(source=SOURCE, observed_identity=again, windows=[window],
                                          observed_at=again["observed_at"])
        return result


def _run(cmd, wd, env, cancel, dispatch, expected, unchanged):
    if not unchanged():
        raise LoginChanged
    if cancel.is_set():
        raise InterruptedError
    dispatch()
    if not unchanged():
        raise LoginChanged
    with subprocess.Popen(cmd, cwd=wd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            result = Protocol(child, cancel, unchanged).read(expected)
            child.stdin.close()
            return child.wait(timeout=4), result
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=3)


def mismatch():
    return dict(status="failed", scope="none", revoke=True, reconnect=True, reason=MISMATCH)


def query(binary, home, route, cancel, dispatch, *, expected=None):
    if not grok_terminal.supported(binary):
        return dict(status="not_sent", scope="none", reason=UNAVAILABLE)
    original = files(home)
    if not original:
        return mismatch()

    def unchanged():
        return files(home) == original and grok_terminal.supported(binary)

    try:
        with tempfile.TemporaryDirectory(prefix=grok_client.PROBE_PREFIX, dir="/tmp") as directory:
            work = Path(directory).resolve()
            wd = work / grok_client.PROBE_DIRECTORY
            wd.mkdir(mode=0o700)
            servers = _settings(home, wd)
            env = _environment(work, home, servers, route)
            endpoint = env[network_policy.INTERNAL]
            cmd = _command(binary, work, home, wd, endpoint)
            route.check_before_start()
            code, value = _run(cmd, wd, env, cancel, dispatch, expected, unchanged)
            if not unchanged():
                return mismatch()
            facts = (route.failure_observations(endpoint, deadline=time.monotonic() + 2)
                     if hasattr(route, "failure_observations") else network_policy.observations(endpoint))
            route.check_before_start()
            events = [row["result"] for row in facts.get("events", []) if row.get("target") == CHAT]
            if (not cancel.is_set() and value and code == 0 and set(events) == {"connected"}
                    and not facts.get("automatic_rejection") and unchanged()):
                return dict(status="completed", scope="none", **value,
                            reason="已读取 Grok 登录记录。" if expected is None else "已核对本次 Grok 套餐。")
    except LoginChanged:
        return mismatch()
    except (ValueError, RecursionError, OSError, ImportError, subprocess.TimeoutExpired):
        pass
    if not unchanged():
        return mismatch()
    if cancel.is_set():
        return dict(status="cancelled", scope="none", reason="已停止读取 Grok 账号。")
    return dict(status="failed", scope="none", reason=UNAVAILABLE if expected is None else MISSING)
