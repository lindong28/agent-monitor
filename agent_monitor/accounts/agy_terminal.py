"""One optional agy status line. The report is a display fact, never an account binding."""

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import shlex
import sys

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_client, client_policy as policy
from agent_monitor.accounts.client_store import Store, _commit
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.contracts.session import timestamp
from agent_monitor.paths import PROJECT_ROOT


SOURCE = "agy 终端状态栏"
COMMAND = "agent-monitor client agy native"
MAX_BYTES = 1_048_576
logger = logging.getLogger(__name__)


def _eligible(state):
    p = state["profiles"].get("native")
    return (p and not p["managed"] and not p["disabled"] and not p.get("hold")
            and not p["conflict"] and not p["bound"] and not p.get("identity")
            and not state.get("pause") and not state.get("active"))


def _safe_settings(path):
    # Never merge or run someone else's command. This lookup runs only when
    # the user explicitly starts the optional session, never on a Web read.
    try:
        if path.is_symlink():
            return False
        try:
            path.stat()
        except FileNotFoundError:
            return True
        if not path.is_file():
            return False
        with path.open("rb") as stream:
            data = agy_client._json(stream.read(MAX_BYTES + 1))
        if not isinstance(data, dict):
            return False
        # 1.6.7 can persist an enabled built-in line without a custom command.
        lines = [k for k in data if k.casefold() == "statusline"]
        if not lines:
            return True
        line = data.get("statusLine")
        return (lines == ["statusLine"] and isinstance(line, dict) and line.get("enabled") is True
                and line == {"type": "", "command": "", "enabled": True})
    except (OSError, ValueError):
        return False


def launch(store, runtime, runner):
    with store.acquire():
        state = store.read()
        if not _eligible(state):
            raise ActionError("请在本机核对 agy 的原生账号、停用状态或未完成的操作。")
        problem = policy.restrictions(state, state["profiles"]["native"], runtime).get("launch")
        if problem:
            raise ActionError(problem)
        if not _safe_settings(store.client.native_home() / "settings.json"):
            raise ActionError("已有状态栏设置或无法核实设置。请直接运行 agy，保留原来的状态栏。")
    script = ("import sys,time; started=time.time(); sys.path.insert(0,sys.argv[1]); "
              "from agent_monitor.accounts.agy_terminal import receive; receive(started)")
    command = shlex.join([sys.executable, "-IB", "-c", script, str(PROJECT_ROOT)])
    settings = {"statusLine": {"type": "command", "command": command, "stack_with_default": True}}
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AGENT_MONITOR_")}
    # Remove only cli.sh's own path prefix. Native authentication and project
    # selection remain the user's. Do not pass Monitor's control lock to agy.
    paths = env.get("PYTHONPATH", "").split(os.pathsep)
    if paths[0] == str(PROJECT_ROOT):
        if len(paths) > 1:
            env["PYTHONPATH"] = os.pathsep.join(paths[1:])
        else:
            env.pop("PYTHONPATH")
    result = runner([str(runtime.binary), "--no-server", "--settings", json.dumps(settings)], env=env)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def _email(value):
    return policy.printable(value, 254) and bool(re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", value))


def _window(label, raw, at):
    if not isinstance(raw, dict) or not policy.printable(label) or type(raw.get("disabled", False)) is not bool:
        return None
    disabled = raw.get("disabled", False)
    if not disabled and "remaining_fraction" not in raw and "remaining_amount" not in raw:
        return None
    remaining, unit = None, "unknown"
    if raw.get("remaining_fraction") is not None:
        fraction = raw["remaining_fraction"]
        if not policy.numeric(fraction) or fraction > 1:
            return None
        remaining, unit = fraction * 100, "percent"
    elif raw.get("remaining_amount") is not None:
        remaining = raw["remaining_amount"]
        if not policy.numeric(remaining) or remaining > 2**53 - 1:
            return None
    reset = agy_client._reset(raw.get("reset_time"))
    if not reset and type(raw.get("reset_in_seconds")) is int and raw["reset_in_seconds"] >= 0:
        try:
            # A whole-second countdown gives no subsecond reset information.
            reset = (at.replace(microsecond=0) + timedelta(seconds=raw["reset_in_seconds"])).isoformat()
        except OverflowError:
            return None
    return {"label": label, "remaining": None if disabled else remaining, "unit": unit,
            "reset_at": timestamp(reset), "disabled": disabled}


def parse(raw, at):
    if len(raw) > MAX_BYTES:
        return None
    data = agy_client._json(raw)
    buckets = data and data.get("quota")
    if not isinstance(buckets, dict) or not 1 <= len(buckets) <= 512 or not _email(data.get("email")):
        return None
    windows = [_window(key, value, at) for key, value in buckets.items()]
    if not all(windows):
        return None
    return {"observed_email": data["email"], "observed_at": at.isoformat(), "source": SOURCE,
            "windows": windows}


def display(quota):
    """Reconstruct the same small allowlist for disk, dashboard and Hub."""
    if (not isinstance(quota, dict) or quota.get("source") != SOURCE
            or not _email(quota.get("observed_email"))):
        return None
    at = timestamp(quota.get("observed_at"))
    windows = quota.get("windows")
    if not at or not isinstance(windows, list) or not 1 <= len(windows) <= 512:
        return None
    rows = []
    for row in windows:
        if not isinstance(row, dict) or row.get("unit") not in ("percent", "unknown"):
            return None
        value = row.get("remaining")
        limit = 100 if row["unit"] == "percent" else 2**53 - 1
        if not policy.printable(row.get("label")) or type(row.get("disabled")) is not bool:
            return None
        if value is not None and (not policy.numeric(value) or value > limit or row["disabled"]):
            return None
        reset = timestamp(row.get("reset_at"))
        if row.get("reset_at") is not None and not reset:
            return None
        rows.append({"label": row["label"], "unit": row["unit"], "remaining": value,
                     "disabled": row["disabled"], "reset_at": reset})
    return {"observed_email": quota["observed_email"], "observed_at": at, "source": SOURCE, "windows": rows}


def _path(store):
    return store.folder / "terminal-quota.json"


class RecordError(ValueError):
    """A local explanation safe to show in the terminal and on the owner page."""


def _read(store):
    path = _path(store)
    if store.client.id != "agy" or any(p.is_symlink() for p in (store.root, store.folder, path)):
        raise RecordError("额度文件位置异常，请在原机核对路径。")
    try:
        if path.exists() and not path.is_file():
            raise RecordError("额度记录不是普通文件，请在原机核对路径。")
        with path.open("rb") as stream:
            data = agy_client._json(stream.read(MAX_BYTES + 1))
    except FileNotFoundError:
        return None
    if not data or type(data.get("version")) is not int:
        raise RecordError("无法识别额度记录，请先在原机保留原件并核对来源。")
    if data["version"] != 1:
        raise RecordError("额度记录版本不兼容，请核对原机的 Monitor 版本。")
    if data.get("owner") != store.owner:
        raise RecordError("额度记录的所属机器不符，请在原机核实。")
    value = display(data.get("quota"))
    if value is None:
        raise RecordError("本机额度记录损坏，请先保留原件，核实后移开旧记录再接入。")
    return value


def observation(store):
    try:
        return _read(store), None
    except (RecordError, OSError) as exc:
        logger.warning("agy terminal observation unavailable: %s", type(exc).__name__)
        reason = str(exc) if isinstance(exc, RecordError) else "请在原机检查额度文件的读取权限。"
        return None, "agy 的 terminal-quota.json 未更新。" + reason


def read(store):
    return observation(store)[0]


def save(store, quota):
    value = display(quota)
    if not value:
        return False
    with store.acquire():
        if not _eligible(store.read()):
            return False
        previous = _read(store)
        # Even unchanged balances advance the ordering guard. A slower callback
        # from a different session may still be waiting with an older sample.
        if previous and (datetime.fromisoformat(value["observed_at"])
                         <= datetime.fromisoformat(previous["observed_at"])):
            return False
        _commit(_path(store), {"version": 1, "owner": store.owner, "quota": value})
    return True


def receive(started):
    # Never include workspace data, stderr, or any callback fields in errors.
    try:
        at = datetime.fromtimestamp(started, timezone.utc)
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        quota = parse(raw, at)
        if quota:
            store = Store(registry.root_path(), registry.CLIENTS["agy"], hub_config.local_machine() or "self")
            if save(store, quota):
                return
    except RecordError as exc:
        print("Monitor 未更新 terminal-quota.json。" + str(exc))
        return
    except OSError:
        print("Monitor 未更新 terminal-quota.json。请检查本机文件权限和可用空间。")
        return
    except (ActionError, ValueError, KeyError, TypeError, OverflowError):
        pass
    print("Monitor 本次未更新额度，请查看终端登录状态和本机账号记录。")
