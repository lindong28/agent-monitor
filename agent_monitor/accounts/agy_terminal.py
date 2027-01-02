"""One optional agy status line. The report is a display fact, never an account binding."""

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid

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


def _owned(path):
    info = path.stat()
    return info.st_uid == os.getuid() and not (info.st_mode & 0o022)


def _renderer(path):
    """Accept only an owner's isolated Python renderer, never arbitrary shell."""
    try:
        if path.is_symlink():
            return None
        try:
            path.stat()
        except FileNotFoundError:
            return ()
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            data = agy_client._json(stream.read(MAX_BYTES + 1))
        if not isinstance(data, dict):
            return None
        # 1.6.7 can persist an enabled built-in line without a custom command.
        lines = [k for k in data if k.casefold() == "statusline"]
        if not lines:
            return ()
        line = data.get("statusLine")
        if lines != ["statusLine"] or not isinstance(line, dict) or line.get("enabled") is not True:
            return None
        if line == {"type": "", "command": "", "enabled": True}:
            return ()
        if set(line) != {"type", "command", "enabled"} or line["type"] != "command" or not _owned(path):
            return None
        match = re.fullmatch(r'python3 -ISB "\$HOME/([.\w/-]+\.py)"', line["command"])
        if not match or any(p in ("", ".", "..") for p in match[1].split("/")):
            return None
        home = Path.home().resolve()
        script = home / match[1]
        target = script.resolve(strict=True)
        if (not target.is_relative_to(home) or script.is_symlink() or not target.is_file()
                or any(not _owned(p) for p in (target, *target.parents) if p.is_relative_to(home))):
            return None
        python = shutil.which("python3")
        if not python or not Path(python).is_absolute():
            return None
        return python, "-ISB", str(script)
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


def launch(store, runtime, runner):
    from agent_monitor.accounts import agy_native, native_work

    with store.acquire():
        state = store.read()
        if not _eligible(state):
            raise ActionError("请在本机核对 agy 的原生账号、停用状态或未完成的操作。")
        problem = policy.restrictions(state, state["profiles"]["native"], runtime).get("launch")
        if problem:
            raise ActionError(problem)
        renderer = _renderer(store.client.native_home() / "settings.json")
        if renderer is None:
            raise ActionError("已有状态栏设置或无法核实设置。请直接运行 agy，保留原来的状态栏。")
    work = native_work.begin(store, state)
    if work and not agy_native.supported(runtime.binary):
        work = None
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AGENT_MONITOR_")}
    # Remove only cli.sh's own path prefix. Native authentication and project
    # selection remain the user's. Do not pass Monitor's control lock to agy.
    paths = env.get("PYTHONPATH", "").split(os.pathsep)
    if paths[0] == str(PROJECT_ROOT):
        if len(paths) > 1:
            env["PYTHONPATH"] = os.pathsep.join(paths[1:])
        else:
            env.pop("PYTHONPATH")
    script = ("import sys,time; started=time.time(); sys.path.insert(0,sys.argv[1]); "
              "from agent_monitor.accounts.agy_terminal import receive; receive(started,sys.argv[3:],sys.argv[2])")
    with tempfile.TemporaryDirectory(prefix="am-agy-") as folder:
        command = shlex.join([sys.executable, "-IB", "-c", script, str(PROJECT_ROOT),
                              folder if work else "", *renderer])
        settings = {"statusLine": {"type": "command", "command": command, "stack_with_default": not bool(renderer)}}
        result = runner([str(runtime.binary), "--no-server", "--settings", json.dumps(settings)], env=env)
        native_work.report(result.returncode == 0 and native_work.finish_agy(store, work, folder))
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
    provenance = {}
    if not reset and type(raw.get("reset_in_seconds")) is int and raw["reset_in_seconds"] >= 0:
        try:
            # A whole-second countdown gives no subsecond reset information.
            reset = (at.replace(microsecond=0) + timedelta(seconds=raw["reset_in_seconds"])).isoformat()
            provenance["reset_in_seconds"] = raw["reset_in_seconds"]
        except OverflowError:
            return None
    return {"label": label, "remaining": None if disabled else remaining, "unit": unit,
            "reset_at": timestamp(reset), "disabled": disabled, **provenance}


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


def _read(store, *, local=False):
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
    if local:
        for row, saved in zip(value["windows"], data["quota"]["windows"]):
            delay = saved.get("reset_in_seconds")
            if type(delay) is int and delay >= 0:
                row["reset_in_seconds"] = delay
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


def change(store):
    """Opaque invalidation token. Never includes the other person's email."""
    path = store.folder / "terminal-change.json"
    if any(p.is_symlink() for p in (store.root, store.folder, path)):
        raise RecordError("账号变化记录位置异常，请在原机核对。")
    try:
        if path.exists() and not path.is_file():
            raise RecordError("账号变化记录不是普通文件。")
        with path.open("rb") as stream:
            raw = agy_client._json(stream.read(1025))
    except FileNotFoundError:
        return "initial", None
    if (not raw or raw.get("owner") != store.owner or type(raw.get("version")) is not int or raw["version"] != 1
            or not registry.valid_id(raw.get("id")) or not timestamp(raw.get("observed_at"))):
        raise RecordError("请先核对原机的账号变化记录。")
    return raw["id"], timestamp(raw["observed_at"])


def _switch(store, email, at):
    # Queries hold the owner lock across a network request. A warning must
    # outlive a failed lock acquisition, even for an identity-only callback.
    from agent_monitor.accounts import agy_native
    state = store.read()
    profile = state["profiles"].get("native")
    # A long-running terminal can outlive a pause or hold. Neither state
    # allows new quota writes, but it cannot erase a change of subject.
    if not profile or not agy_native.slot(profile):
        return
    previous = _read(store)
    if previous and datetime.fromisoformat(at) <= datetime.fromisoformat(previous["observed_at"]):
        return
    pinned = agy_native.registered_email(profile) or (previous or {}).get("observed_email")
    if pinned and pinned.casefold() != email.casefold():
        stamp, changed = change(store)  # protect a foreign or damaged record
        if changed and (datetime.fromisoformat(changed) >= datetime.fromisoformat(at)
                        or (stamp != profile.get("native_epoch", "initial") and previous
                            and previous["observed_email"].casefold() == email.casefold())):
            return True
        _commit(store.folder / "terminal-change.json",
                dict(version=1, owner=store.owner, id=uuid.uuid4().hex, observed_at=at))
        return True


def report(store, raw, at):
    quota = parse(raw, at)
    if quota:
        return save(store, quota)
    value = agy_client._json(raw) if len(raw) <= MAX_BYTES else None
    if value and _email(value.get("email")):
        _switch(store, value["email"], at.isoformat())
    return False


def _preserve_countdowns(value, raw, previous):
    """Keep provenance only in the last local record. A redraw isn't a new reset."""
    same = previous and previous["observed_email"].casefold() == value["observed_email"].casefold()
    prior = {w["label"]: w for w in previous["windows"]} if same else {}
    now = datetime.fromisoformat(value["observed_at"])
    for row, original in zip(value["windows"], raw["windows"]):
        delay = original.get("reset_in_seconds")
        if type(delay) is not int or delay < 0:
            continue
        row["reset_in_seconds"] = delay
        before = prior.get(row["label"])
        if not before:
            continue
        old = before["reset_at"]
        last = before.get("reset_in_seconds")
        if last is None and old:
            # Records written before the provenance field can still reveal
            # the same inferred offset. Do not slide it during an upgrade.
            observed = datetime.fromisoformat(previous["observed_at"]).replace(microsecond=0)
            last = (datetime.fromisoformat(old) - observed).total_seconds()
        if delay == last:
            row["reset_at"] = old if old and datetime.fromisoformat(old) > now else None


def save(store, quota):
    value = display(quota)
    if not value:
        return False
    switched = _switch(store, value["observed_email"], value["observed_at"])
    try:
        lease = store.acquire()
    except ActionError as exc:
        if switched and exc.status == 409:
            return False
        raise
    with lease:
        state = store.read()
        if not _eligible(state):
            return False
        previous = _read(store, local=True)
        # Even unchanged balances advance the ordering guard. A slower callback
        # from a different session may still be waiting with an older sample.
        if previous and (datetime.fromisoformat(value["observed_at"])
                         <= datetime.fromisoformat(previous["observed_at"])):
            return False
        _preserve_countdowns(value, quota, previous)
        # The next scheduler tick might not see a short-lived A -> B -> A
        # transition. Drop A's opt-in before publishing evidence for B.
        profile = state["profiles"]["native"]
        if profile.get("automatic") or profile.get("quota"):
            from agent_monitor.accounts import agy_native
            if (not agy_native.current(store, profile)
                    and (profile.get("automatic") or not profile.get("quota_historical"))):
                agy_native.revoke(profile, agy_native.MISMATCH)
                store.save(state)
        _commit(_path(store), {"version": 1, "owner": store.owner, "quota": value})
    return True


def receive(started, renderer=(), folder=None):
    # Never include workspace data, stderr, or any callback fields in errors.
    try:
        at = datetime.fromtimestamp(started, timezone.utc)
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        try:
            if folder:
                from agent_monitor.accounts import native_work
                native_work.callback(folder, raw)
            store = Store(registry.root_path(), registry.CLIENTS["agy"], hub_config.local_machine() or "self")
            if report(store, raw, at):
                return
        finally:
            if renderer:
                # A failed renderer must never suppress a change of subject.
                # Preserve its input even if recording failed or was refused.
                try:
                    with subprocess.Popen(renderer, stdin=subprocess.PIPE) as child:
                        child.stdin.write(raw)
                        if len(raw) > MAX_BYTES:
                            shutil.copyfileobj(sys.stdin.buffer, child.stdin)
                        child.stdin.close()
                        child.wait()
                except OSError:
                    print("原状态栏未能显示，请检查本机状态栏脚本。")
    except RecordError as exc:
        print("Monitor 未更新 terminal-quota.json。" + str(exc))
        return
    except OSError:
        print("Monitor 未更新 terminal-quota.json。请检查本机文件权限和可用空间。")
        return
    except (ActionError, ValueError, KeyError, TypeError, OverflowError):
        pass
    if not renderer:
        print("Monitor 本次未更新额度，请查看终端登录状态和本机账号记录。")
