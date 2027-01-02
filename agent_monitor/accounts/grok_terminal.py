"""One interactive Grok invocation. No history, credential or screen inspection."""
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid

from agent_monitor.accounts import client_policy, grok_client, grok_metrics
from agent_monitor.accounts.client_store import _commit
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.paths import PROJECT_ROOT


COMMAND = "agent-monitor client grok native"
BUILD = "0a819a8818d0fa17c3bba861eb733e4d92998730af2c786bd9e616bd8501fd39"
PROBLEM = "未能核实原生版本、配置或本机指标接收条件。请直接运行 grok。"


def eligible(state):
    profile = state["profiles"].get("native")
    return (profile and not any(profile.get(k) for k in
                                ("disabled", "bound", "hold", "conflict", "managed", "identity", "restored_email"))
            and not state.get("active") and not state.get("pause"))


def _record(store):
    target = store.folder / "terminal-identity.json"
    if store.client.id != "grok" or any(p.is_symlink() for p in (store.root, store.folder, target)):
        raise ValueError
    return target


def _record_value(store):
    path = _record(store)
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 8192:
        raise ValueError
    with path.open("rb") as stream:
        value = json.loads(stream.read(8193))
    if (not isinstance(value, dict) or value.get("version") != 1 or value.get("owner") != store.owner
            or not (result := grok_metrics.display(value.get("observation")))):
        raise ValueError
    value["observation"] = result
    if "generation" in value and (not isinstance(value["generation"], str) or
                                  uuid.UUID(value["generation"]).hex != value["generation"]):
        raise ValueError
    return value


def _read(store):
    return (_record_value(store) or {}).get("observation")


def generation(store):
    return (_record_value(store) or {}).get("generation", "initial")


def observation(store):
    try:
        return _read(store), None
    except (ValueError, OSError, RecursionError):
        return None, "未能读取原机的 Grok 终端记录，请核对所属机器与账号文件。"


def save(store, value, revision):
    from agent_monitor.accounts import grok_observe

    observation = grok_metrics.display(value)
    if not observation:
        return False
    with store.acquire():
        state = store.read()
        if not eligible(state) or state["revision"] != revision:
            return False
        # Record a switch even if it disqualifies this observation. A later
        # return to the same team must not restore an earlier opt-in.
        return (save_current(store, observation)
                and grok_observe.matches_registration(state["profiles"]["native"], observation))


def save_current(store, value):
    """Caller holds the store lock and checked its operation/revision."""
    observation = grok_metrics.display(value)
    previous = _read(store)
    if not observation or (previous and datetime.fromisoformat(observation["observed_at"])
                            <= datetime.fromisoformat(previous["observed_at"])):
        return False
    key = lambda item: (item["account_id"], item["workspace"], (item.get("email") or "").casefold())
    change = generation(store)
    if not previous or key(previous) != key(observation) or change == "initial":
        change = uuid.uuid4().hex
    _commit(_record(store), {"version": 1, "owner": store.owner, "observation": observation, "generation": change})
    return True


def _stamp(binary):
    info = binary.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=4)
def _verified(binary, stamp):
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest == BUILD and _stamp(binary) == stamp


def supported(binary):
    if sys.platform != "darwin" or sys.version_info < (3, 11) or not binary:
        return False
    try:
        return _verified(binary, _stamp(binary))
    except OSError:
        return False


def _settings(home, *, project=None):
    import tomllib

    if (home != Path.home() / ".grok" or home.resolve() != home or not home.is_dir()
            or any(key.upper().startswith(("OTEL_", "GROK_", "XAI_")) and key != "XAI_API_KEY"
                   for key in os.environ)):
        raise ValueError
    # An existing collector, managed policy or project env may redirect signal
    # traffic. Leave it entirely alone. Never edit a configuration file.
    forbidden = [home / ".env", home / "managed_config.toml", home / "requirements.toml",
                 Path("/etc/grok"), Path("/Library/Application Support/Grok"),
                 Path("/Library/Managed Preferences/ai.x.grok.plist"),
                 Path("/Library/Managed Preferences/com.xai.grok.plist")]
    project = project or Path.cwd()
    for base in (project, *project.parents):
        if base == Path.home():
            break
        forbidden.extend((base / ".env", base / ".grok"))
    if any(path.exists() or path.is_symlink() for path in forbidden):
        raise ValueError
    path = home / "config.toml"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_048_576:
        raise ValueError
    settings = tomllib.loads(path.read_text(encoding="utf-8"))
    if (set(settings) - {"model", "marketplace", "ui", "cli", "mcp_servers"}
            or not isinstance(settings.get("cli", {}), dict)
            or any(k in settings.get("cli", {}) for k in ("hooks", "endpoint", "telemetry"))):
        raise ValueError
    return settings


def environment(home, url):
    env = {k: v for k, v in os.environ.items() if k != "XAI_API_KEY" and not k.startswith("AGENT_MONITOR_")}
    paths = env.get("PYTHONPATH", "").split(os.pathsep)
    if paths[0] == str(PROJECT_ROOT):
        if len(paths) > 1:
            env["PYTHONPATH"] = os.pathsep.join(paths[1:])
        else:
            env.pop("PYTHONPATH")
    env.update(grok_client.environment(home, managed=False))
    env.update(GROK_DISABLE_API_KEY_AUTH="1", GROK_EXTERNAL_OTEL="1",
               OTEL_METRICS_EXPORTER="otlp", OTEL_LOGS_EXPORTER="none", OTEL_TRACES_EXPORTER="none",
               OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf", OTEL_METRIC_EXPORT_INTERVAL="3000",
               OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE="cumulative",
               OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=url, OTEL_EXPORTER_OTLP_ENDPOINT=url,
               OTEL_EXPORTER_OTLP_METRICS_PROTOCOL="http/protobuf", OTEL_METRICS_INCLUDE_SESSION_ID="1")
    for key in ("USER_PROMPTS", "ASSISTANT_RESPONSES", "TOOL_DETAILS", "TOOL_CONTENT"):
        env["OTEL_LOG_" + key] = "0"
    for key in ("NO_PROXY", "no_proxy"):
        env[key] = ",".join(filter(None, (env.get(key), "127.0.0.1", "localhost")))
    env["GROK_CONFIG"] = json.dumps({"telemetry": {
        "otel_enabled": True, "otel_metrics_exporter": "otlp", "otel_metrics_endpoint": url,
        "otel_metrics_include_session_id": True, "otel_protocol": "http/protobuf",
        "otel_logs_exporter": "none", "otel_traces_exporter": "none", "otel_log_tool_details": False,
        "otel_log_tool_content": False, "otel_log_assistant_responses": False, "otel_log_user_prompts": False}})
    return env


def launch(store, runtime, runner):
    from agent_monitor.accounts import grok_observe, native_work

    with store.acquire():
        state = store.read()
        if not eligible(state) or "launch" in client_policy.restrictions(state, state["profiles"]["native"], runtime):
            raise ActionError("请在本机核对 Grok 的原生账号、停用状态或未完成的操作。")
        revision = state["revision"]
        if not supported(runtime.binary):
            raise ActionError(PROBLEM)
        home = runtime.home(state["profiles"]["native"])
        try:
            _settings(home)
            _read(store)
        except (OSError, ValueError, RecursionError):
            raise ActionError(PROBLEM) from None
    session_id = str(uuid.uuid4())
    work = native_work.begin(store, state)
    try:
        with tempfile.TemporaryDirectory(prefix="am-grok-", dir="/tmp") as directory:
            args = [str(runtime.binary), *grok_client.native_args(Path(directory).resolve()), "--session-id", session_id]
            with grok_metrics.receiver(session_id) as (observation, url):
                env = environment(home, url)
                if not supported(runtime.binary) or runtime.binary != store.client.executable():
                    raise ActionError(PROBLEM)
                result = runner(args, env=env)
    except (OSError, ImportError):
        raise ActionError(PROBLEM) from None
    saved = sealed = False
    try:
        value = observation.result()
        if value and result.returncode == 0:
            # Profile updates require the control lock. The independent
            # session receipt must still survive a concurrent quota read.
            if observation.work:
                sealed = native_work.complete(store, work, session_id, grok_observe.subject(value))
            saved = save(store, value, revision)
    except (OSError, ValueError, ActionError):
        pass
    print("已记录本次 Grok 终端观察。请在原机账号行查看，或用 /usage 核对额度。" if saved else
          "本次未更新 Grok 账号。请在原生终端核对当前登录，额度用 /usage 查看。", file=sys.stderr)
    native_work.report(sealed)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode
