"""An opt-in, read-only quota observation of the current macOS agy login.

A fresh CLI on a private terminal has no project, prompt or user keystrokes.
The callback and the connection observations are scoped to this process.
Nothing here can select a different keychain, send or attribute past work.
"""
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import time

from agent_monitor.accounts import agy_client, agy_terminal, client_process
from agent_monitor.contracts.session import timestamp
from agent_monitor.network import network_policy


SOURCE = "agy 原生查询"
USERINFO = "https://www.googleapis.com"
ORIGINS = agy_client.ORIGINS["quota"] + (USERINFO,)
REQUIRED = frozenset((USERINFO, "https://daily-cloudcode-pa.googleapis.com", "https://aicode.googleapis.com"))
SCOPE = "agy-macos-shared-read-v1"
MIN_INTERVAL = 3600
# Only the signed build tested for no-server behavior, settings and callbacks.
BUILD = "dc6d00ab3927a299eb2acaab8495966a5546b2b03301f11f4ef174e44ce16aa5"
MISMATCH = "共享登录已变化，未更新额度。请用原账号接入终端，再核实后手动刷新。"
VERIFY = "请先用 agent-monitor client agy native 核实本机原账号。"


def slot(p):
    return p["id"] == "native" and not p["managed"] and not p.get("bound") and not p.get("identity")


def reading(value):
    if not isinstance(value, dict) or value.get("source") != SOURCE:
        return None
    checked = agy_terminal.display(dict(value, source=agy_terminal.SOURCE))
    if checked:
        checked["source"] = SOURCE
    return checked


def registered_email(p):
    """Terminal observations may never replace a restored or confirmed person."""
    return p.get("restored_email") or (reading(p.get("quota")) or {}).get("observed_email")


def epoch(store):
    try:
        return agy_terminal.change(store)[0]
    except (agy_terminal.RecordError, OSError):
        return None


def current(store, p):
    stamp = epoch(store)
    return bool(stamp and stamp == p.get("native_epoch", "initial") and "native_reconnect_after" not in p)


def expected(store, p):
    if not slot(p):
        return None
    terminal, notice = agy_terminal.observation(store)
    if notice or not terminal:
        return None
    if "native_reconnect_after" in p:
        after = timestamp(p["native_reconnect_after"])
        if not after or datetime.fromisoformat(terminal["observed_at"]) <= datetime.fromisoformat(after):
            return None
    try:
        _, changed = agy_terminal.change(store)
    except (agy_terminal.RecordError, OSError):
        return None
    if changed and datetime.fromisoformat(terminal["observed_at"]) < datetime.fromisoformat(changed):
        return None
    email = terminal["observed_email"].casefold()
    saved = reading(p.get("quota"))
    if p.get("quota") and not saved:
        return None
    for pinned in (p.get("restored_email"), (saved or {}).get("observed_email")):
        if pinned is not None and (not isinstance(pinned, str) or pinned.casefold() != email):
            return None
    return email


def presentation(store, p):
    """Keep the last confirmed subject even across a shared keychain change."""
    row, notice = facts(store, p)
    return row["quota"], notice


def facts(store, p):
    observed, notice = agy_terminal.observation(store)
    saved = reading(p.get("quota"))
    latest, problem = _select(p, observed, notice, saved)
    row = {"quota": latest}
    if saved and not current(store, p):
        row.update(automatic=False, quota_historical=True)
        problem = MISMATCH
    for key, value in (("terminal_observed_at", observed), ("native_query_at", saved)):
        if latest and value and value["observed_email"].casefold() == latest["observed_email"].casefold():
            row[key] = value["observed_at"]
    return row, problem


def _select(p, observed, notice, saved):
    if saved:
        if observed and observed["observed_email"].casefold() != saved["observed_email"].casefold():
            return saved, MISMATCH
        if observed and datetime.fromisoformat(observed["observed_at"]) > datetime.fromisoformat(saved["observed_at"]):
            if not complete(observed):
                return saved, "终端本次额度不完整，保留上次结果。"
            return observed, notice
        return saved, notice
    if observed and p.get("restored_email") and observed["observed_email"].casefold() != p["restored_email"].casefold():
        return None, MISMATCH
    return observed, notice


def revoke(p, reason):
    p.update(automatic=False, automatic_notice=reason)
    p.pop("enrollment", None)
    if p.get("quota"):
        p["quota_historical"] = True


def complete_profile(p):
    return complete(reading(p.get("quota")))


def complete(value):
    return value and all(w["disabled"] or w["remaining"] is not None for w in value["windows"])


def result(email, quota, emails, connected):
    if any(x.casefold() != email for x in emails) or (quota and quota["observed_email"].casefold() != email):
        return dict(status="failed", scope="account", revoke=True, reconnect=True, reason=MISMATCH)
    if not connected or not quota or not emails:
        return dict(status="failed", scope="none", reason="未收到本次登录与额度的完整读数，保留上次结果。")
    value = reading(dict(quota, source=SOURCE))
    if not complete(value):
        return dict(status="failed", scope="none", reason="本次额度不可用，保留上次结果。")
    return dict(status="completed", native_quota=value)


def supported(binary):
    if sys.version_info < (3, 11) or not binary or not client_process.guard_available():
        return False
    try:
        return _verified(binary, _stamp(binary))
    except OSError:
        return False


def _stamp(binary):
    info = binary.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@lru_cache(maxsize=4)
def _verified(binary, stamp):
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest == BUILD and _stamp(binary) == stamp


def proven(facts):
    events = facts.get("events", [])
    connected = {row.get("target") for row in events if row.get("result") == "connected"}
    return REQUIRED <= connected and not any(
        row.get("target") in REQUIRED and row.get("result") != "connected" for row in events)


# The status command has a fixed isolated interpreter and a private socket.
# Do not transport prompts, paths, model contexts, usage or session history.
_CALLBACK = """
import sys,json,socket
def unique(pairs):
    d=dict(pairs)
    if len(d)!=len(pairs): raise ValueError()
    return d
raw=sys.stdin.buffer.read(1048577)
if len(raw)>1048576: sys.exit(1)
data=json.loads(raw,object_pairs_hook=unique)
q=data.get("quota")
if isinstance(q,dict):
    q={name:{k:row[k] for k in ('disabled','remaining_fraction','remaining_amount','reset_time')
             if k in row} if isinstance(row,dict) else None for name,row in q.items()}
else:
    q=None
with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as channel:
    channel.settimeout(.3)
    channel.sendto(json.dumps(dict(email=data.get('email'),quota=q)).encode(),sys.argv[1])
"""


def _metadata(path):
    return "(allow file-read-metadata " + " ".join(
        "(literal " + json.dumps(str(p)) + ")" for p in {path, *path.parents, path.resolve(), *path.resolve().parents}
    ) + ")"


def _command(binary, home, work, wd, endpoint, address, tty):
    # The empty workspace is trusted for this one invocation only. Ignore all
    # project and ambient auth settings. Block hooks, tools and service reuse.
    exe, root = Path(sys.executable).resolve(), home.resolve(strict=True)
    q = client_process._quoted
    if not root.is_relative_to(Path.home()) or not root.name == "antigravity-cli":
        raise ValueError()
    settings = root / "settings.json"
    if settings.is_symlink():
        raise ValueError()
    if settings.exists():
        with settings.open("rb") as stream:
            config = agy_client._json(stream.read(agy_terminal.MAX_BYTES + 1))
        if config is None or set(config) - {"permissions", "model", "statusLine", "toolPermission",
                                            "trustedWorkspaces", "allowNonWorkspaceAccess"}:
            raise ValueError()
    callback = shlex.join([str(exe), "-ISB", "-c", _CALLBACK, address])
    overrides = {"statusLine": {"type": "command", "enabled": True, "command": callback,
                                 "stack_with_default": True}, "trustedWorkspaces": [str(wd)]}
    args = ("--no-server", "--settings", json.dumps(overrides))
    cmd = list(client_process.guarded_command(binary, args, work, work, endpoint, listen=True))
    extra = [_metadata(home), _metadata(exe),
             '(allow process-exec (literal "/usr/bin/security") (literal "/bin/sh") (literal "/bin/bash") '
             '(literal ' + q(exe) + '))',
             '(allow file-read* file-write* (literal "/dev/tty") (literal ' + q(tty) + '))',
             '(allow file-read* (subpath ' + q(sys.base_prefix) + '))',
             '(allow file-read* (literal ' + q(Path.home()) + ') (literal ' + q(root.parent) + '))',
             '(allow network-outbound (remote unix-socket (literal ' + json.dumps(address) + ')))',
             '(deny mach-lookup (global-name "com.apple.SecurityAgent"))']
    for path in (Path.home() / "Library/Preferences", Path.home() / "Library/Keychains"):
        if path.resolve() != path:
            raise ValueError()
        extra.extend((_metadata(path), "(allow file-read* (subpath " + q(path) + "))"))
    # Do not follow user-controlled symlinks outside the native root.
    extra += ["(allow file-read* (literal " + q(root) + "))",
              "(allow file-write-create (literal " + q(root) + ") (literal " + q(root.parent) + "))"]
    # Do not import prior account or quota state from desktop or CLI caches.
    for name in ("settings.json", "installation_id", "last_check.timestamp"):
        path = root / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError()
        extra.append("(allow file-read* (literal " + q(path) + "))")
    for name in ("log", "cache", "crashes", "daemon"):
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError()
        extra.append("(allow file-read-metadata file-write* (subpath " + q(path) + "))")
    cmd[2] = cmd[2].replace("(deny process-fork)", "") + "\n" + "\n".join(extra)
    return cmd


def _receive(channel, emails, quota):
    for _ in range(64):
        try:
            raw = channel.recv(65535)
        except BlockingIOError:
            break
        value = agy_client._json(raw)
        email = (value or {}).get("email")
        if agy_terminal._email(email):
            emails.add(email)
        # A newer incomplete response supersedes an earlier paint. Never use
        # the first valid report as proof after a later update failed.
        quota = agy_terminal.parse(raw, datetime.now(timezone.utc))
    return quota


def _stop(child, terminal):
    """Drain final screen repaints before asking a TTY writer to exit."""
    try:
        for _ in range(2):
            if child.poll() is not None:
                return
            try:
                terminal.write(b"\x03")
                end = time.monotonic() + 1.5
                while child.poll() is None and time.monotonic() < end:
                    if select.select([terminal], [], [], .08)[0] and not terminal.read(65536):
                        break
            except OSError:
                break
    finally:
        terminal.close()
        if child.poll() is None:
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def _run(cmd, env, wd, terminal, slave, channel, cancel, dispatch):
    import fcntl
    import struct
    import termios

    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 44, 165, 0, 0))
    # Do not use a threaded preexec_fn. This helper becomes the one sandboxed
    # child after creating a fresh controlling terminal.
    helper = ("import os,sys,fcntl,termios;os.setsid();fcntl.ioctl(0,termios.TIOCSCTTY,0);"
              "os.execve(sys.argv[1],sys.argv[1:],os.environ)")
    emails, quota, ready = set(), None, None
    deadline = time.monotonic() + 22
    dispatch()
    child = subprocess.Popen([sys.executable, "-IBS", "-c", helper, *cmd],
                             cwd=wd, env=env, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
    queries = ((b"\x1b[6n", b"\x1b[1;1R"), (b"\x1b[?u", b"\x1b[?0u"), (b"\x1b[c", b"\x1b[?1;2c"),
               (b"\x1b]11;?", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
               (b"\x1b]10;?", b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\"))
    try:
        slave.close()
        master = terminal.fileno()
        while time.monotonic() < deadline and child.poll() is None and not cancel.is_set():
            if select.select([master], [], [], .15)[0]:
                block = os.read(master, 65536)
                if not block:
                    break
                for query, response in queries:
                    if query in block:
                        os.write(master, response)
            quota = _receive(channel, emails, quota)
            if quota and ready is None:
                ready = time.monotonic()
            if len(emails) > 1 or (ready is not None and time.monotonic() - ready > 2.8):
                break
    finally:
        _stop(child, terminal)
    return _receive(channel, emails, quota), emails, child.returncode


def query(binary, home, expected_email, route, cancel, dispatch):
    """One invocation, no retries. All provider connections go through the pinned bridge."""
    if not expected_email or not supported(binary):
        return dict(status="not_sent", scope="none", revoke=True, reason="请核对原机 agy 的版本与登录账号。")
    with tempfile.TemporaryDirectory(prefix="am-") as folder, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        work = Path(folder).resolve()
        wd = work / "project"
        wd.mkdir(mode=0o700)
        address = str(work / "s")
        channel.bind(address)
        channel.setblocking(False)
        base = dict(HOME=str(Path.home()), TMPDIR=str(work), XDG_CACHE_HOME=str(work / "cache"),
                    PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                    LANG="en_US.UTF-8", SHELL="/bin/sh", BROWSER="/usr/bin/false", TERM="xterm-256color",
                    USER=os.environ.get("USER", ""), LOGNAME=os.environ.get("LOGNAME", ""))
        if hasattr(route, "environment"):
            env = route.environment(base)
        else:
            with network_policy.using_route(route.endpoint):
                env = network_policy.child_environment(base, scope=os.urandom(16).hex())
        endpoint = env[network_policy.INTERNAL]
        first, second = os.openpty()
        with os.fdopen(first, "r+b", buffering=0) as terminal, os.fdopen(second, "rb", buffering=0) as slave:
            cmd = _command(binary, home, work, wd, endpoint, address, os.ttyname(second))
            route.check_before_start()
            if cancel.is_set():
                raise InterruptedError()
            quota, emails, code = _run(cmd, env, wd, terminal, slave, channel, cancel, dispatch)
        # Losing the network or cancelling cannot erase evidence of a switch.
        provisional = result(expected_email, quota, emails, False)
        if provisional.get("revoke"):
            return provisional
        if cancel.is_set():
            return dict(status="cancelled", scope="none", reason="已停止本次原生查询。")
        facts = (route.failure_observations(endpoint, deadline=time.monotonic() + 2)
                 if hasattr(route, "failure_observations") else network_policy.observations(endpoint))
        route.check_before_start()
        return result(expected_email, quota, emails, code == 0 and proven(facts))
