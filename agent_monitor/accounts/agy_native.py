"""Separately authorized operations on the current macOS agy login.

Each invocation gets a private terminal, callback channel and connection scope.
Quota reads have no prompt. A test requires a new, isolated conversation and
a matching status line before entering the single fixed message.
"""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
from uuid import UUID

from agent_monitor.accounts import agy_client, agy_terminal, client_process
from agent_monitor.accounts.codex_accounts import SEND_SECONDS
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
    # Reauthentication runs a fresh CLI check on the owner machine. An
    # older terminal observation may refer to the login we just replaced.
    login = p.get("last", {}).get("login", {})
    if (login.get("status") == "completed" and not notice and current(store, p)
            and (saved := reading(p.get("quota"))) and (email := registered_email(p))
            and saved["observed_email"].casefold() == email.casefold()
            and (login.get("identity") or {}).get("email") == email.casefold()
            and (not terminal or datetime.fromisoformat(terminal["observed_at"])
                 <= datetime.fromisoformat(saved["observed_at"]))):
        return email.casefold()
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
        if (observed and p.get("last", {}).get("login", {}).get("status") == "completed"
                and datetime.fromisoformat(observed["observed_at"]) < datetime.fromisoformat(saved["observed_at"])):
            return saved, notice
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
# The send callback only reports the login and the new session's identifiers.
_CALLBACK = """
import sys,json,os,socket
def unique(pairs):
    d=dict(pairs)
    if len(d)!=len(pairs): raise ValueError()
    return d
raw=sys.stdin.buffer.read(1048577)
try:
    if len(raw)>1048576: raise ValueError()
    data=json.loads(raw,object_pairs_hook=unique)
    if not isinstance(data,dict): raise ValueError()
except (ValueError,RecursionError):
    if len(sys.argv)<=2: sys.exit(1)
    data=None
if len(sys.argv)>2:
    report={}
    if data is not None:
        report={key:data.get(key) for key in ('email','session_id','conversation_id','transcript_path')}
        report['sid']=os.getsid(0)
else:
    q=data.get("quota")
    if isinstance(q,dict):
        q={name:{k:row[k] for k in ('disabled','remaining_fraction','remaining_amount','reset_time')
                 if k in row} if isinstance(row,dict) else None for name,row in q.items()}
    else:
        q=None
    report=dict(email=data.get('email'),quota=q)
with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as channel:
    channel.settimeout(.3)
    try:
        channel.sendto(json.dumps(report).encode(),sys.argv[1])
    except (OSError,ValueError,RecursionError):
        if len(sys.argv)<=2: raise
        channel.sendto(b'{}',sys.argv[1])
"""


def _metadata(path):
    return "(allow file-read-metadata " + " ".join(
        "(literal " + json.dumps(str(p)) + ")" for p in {path, *path.parents, path.resolve(), *path.resolve().parents}
    ) + ")"


class _FreshConversation:
    """Deny existing sessions to the client. Never use them as reply evidence."""

    def __init__(self, home):
        self.home = home
        self.root = home.resolve(strict=True)
        if (home != Path.home() / ".gemini/antigravity-cli" or home.is_symlink()
                or not self.root.is_relative_to(Path.home()) or self.root.stat().st_uid != os.getuid()):
            raise ValueError()
        self.directories = tuple(self.root / n for n in ("brain", "conversations", "annotations"))
        self.original = self._existing()
        self.started = time.time()

    def _existing(self):
        if self.home.resolve(strict=True) != self.root:
            raise ValueError()
        prior = set()
        for directory in self.directories:
            if directory.is_symlink():
                raise ValueError()
            if not directory.exists():
                continue
            for path in directory.iterdir():
                if path.is_symlink() or not path.name.isprintable():
                    raise ValueError()
                prior.add(path)
        return prior

    def check(self, session=None):
        if session is None:
            if self._existing() != self.original:
                raise ValueError()
            return
        # After dispatch another terminal may create its own session. Only
        # the SID reported by this process can contribute reply evidence.
        if (self.home.resolve(strict=True) != self.root or str(UUID(session)) != session
                or any(p.name.split(".")[0] == session for p in self.original)):
            raise ValueError()

    def rules(self):
        # Never grant the client access to old transcripts, annotations or
        # databases. An oversized policy must fail at launch, never fall back.
        def paths(kind, items):
            return " ".join("(" + kind + " " + json.dumps(str(p), ensure_ascii=False) + ")" for p in items)

        yield "(allow file-read* file-write* " + paths("subpath", self.directories) + ")"
        yield "(deny file-write-unlink " + paths("literal", self.directories) + ")"
        if self.original:
            yield "(deny file-read* file-write* " + paths("subpath", sorted(self.original)) + ")"


def _native_rules(home):
    """Scope login, query and test to the same native installation."""
    root = home.resolve(strict=True)
    q = client_process._quoted
    if (home != Path.home() / ".gemini/antigravity-cli" or home.is_symlink()
            or not root.is_relative_to(Path.home()) or root.name != "antigravity-cli"):
        raise ValueError()
    settings = root / "settings.json"
    if settings.is_symlink() or (settings.exists() and (not settings.is_file() or settings.stat().st_nlink != 1)):
        raise ValueError()
    if settings.exists():
        with settings.open("rb") as stream:
            config = agy_client._json(stream.read(agy_terminal.MAX_BYTES + 1))
        if config is None or set(config) - {"permissions", "model", "statusLine", "toolPermission",
                                            "trustedWorkspaces", "allowNonWorkspaceAccess"}:
            raise ValueError()
    extra = [_metadata(home),
             '(allow file-read* (literal ' + q(Path.home()) + ') (literal ' + q(root.parent) + '))',
             '(allow file-read* (literal ' + q(root) + '))',
             '(allow file-write-create (literal ' + q(root) + ') (literal ' + q(root.parent) + '))',
             '(deny mach-lookup (global-name "com.apple.SecurityAgent"))']
    for path in (Path.home() / "Library/Preferences", Path.home() / "Library/Keychains"):
        if path.resolve() != path:
            raise ValueError()
        extra.extend((_metadata(path), "(allow file-read* (subpath " + q(path) + "))"))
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
    return root, extra


def _command(binary, home, work, wd, endpoint, address, tty, *, history=None):
    # The empty workspace is trusted for this invocation only. Block hooks,
    # tools and service reuse. Only the native HOME can see the OS login.
    sending = history is not None
    exe, q = Path(sys.executable).resolve(), client_process._quoted
    root, extra = _native_rules(home)
    callback = shlex.join([str(exe), "-ISB", "-c", _CALLBACK, address] + (["send"] if sending else []))
    overrides = {"statusLine": {"type": "command", "enabled": True, "command": callback,
                                 "stack_with_default": True}, "trustedWorkspaces": [str(wd)]}
    if sending:
        overrides.update(toolPermission="request-review", allowNonWorkspaceAccess=False,
                         permissions={"allow": [], "ask": [], "deny": [
                             "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
                             "command(*)", "mcp(*)"]})
    args = ("--no-server", "--settings", json.dumps(overrides))
    cmd = list(client_process.guarded_command(binary, args, work, work, endpoint, listen=True))
    extra += [_metadata(exe),
             '(allow process-exec (literal "/usr/bin/security") (literal "/bin/sh") (literal "/bin/bash") '
             '(literal ' + q(exe) + '))',
             '(allow file-read* file-write* (literal "/dev/tty") (literal ' + q(tty) + '))',
             '(allow file-read* (subpath ' + q(sys.base_prefix) + '))',
             '(allow network-outbound (remote unix-socket (literal ' + json.dumps(address) + ')))']
    if sending:
        if history.root != root:
            raise ValueError()
        extra.extend(history.rules())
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


def _start(cmd, env, wd, slave, on_start=None):
    import fcntl
    import struct
    import termios

    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 44, 165, 0, 0))
    # Do not use a threaded preexec_fn. This helper becomes the one sandboxed
    # child after creating a fresh controlling terminal.
    helper = ("import os,sys,fcntl,termios;os.setsid();fcntl.ioctl(0,termios.TIOCSCTTY,0);"
              "os.execve(sys.argv[1],sys.argv[1:],os.environ)")
    if on_start:
        on_start()
    return subprocess.Popen([sys.executable, "-IBS", "-c", helper, *cmd],
                            cwd=wd, env=env, stdin=slave, stdout=slave, stderr=slave, close_fds=True)


def _answer_queries(master, block):
    queries = ((b"\x1b[6n", b"\x1b[1;1R"), (b"\x1b[?u", b"\x1b[?0u"), (b"\x1b[c", b"\x1b[?1;2c"),
               (b"\x1b]11;?", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
               (b"\x1b]10;?", b"\x1b]10;rgb:ffff/ffff/ffff\x1b\\"))
    for query, response in queries:
        if query in block:
            os.write(master, response)


def _run(cmd, env, wd, terminal, slave, channel, cancel, dispatch):
    emails, quota, ready = set(), None, None
    deadline = time.monotonic() + 22
    child = _start(cmd, env, wd, slave, dispatch)
    try:
        slave.close()
        master = terminal.fileno()
        while time.monotonic() < deadline and child.poll() is None and not cancel.is_set():
            if select.select([master], [], [], .15)[0]:
                block = os.read(master, 65536)
                if not block:
                    break
                _answer_queries(master, block)
            quota = _receive(channel, emails, quota)
            if quota and ready is None:
                ready = time.monotonic()
            if len(emails) > 1 or (ready is not None and time.monotonic() - ready > 2.8):
                break
    finally:
        _stop(child, terminal)
    return _receive(channel, emails, quota), emails, child.returncode


@contextmanager
def _terminal(binary, home, route, cancel, *, sending=False):
    with tempfile.TemporaryDirectory(prefix="am-") as folder, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        work = Path(folder).resolve()
        wd = work / "project"
        wd.mkdir(mode=0o700)
        user = Path.home()
        history = _FreshConversation(home) if sending else None
        address = str(work / "s")
        channel.bind(address)
        channel.setblocking(False)
        base = dict(HOME=str(user), TMPDIR=str(work), XDG_CACHE_HOME=str(work / "cache"),
                    PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                    LANG="en_US.UTF-8", SHELL="/bin/sh", BROWSER="/usr/bin/false", TERM="xterm-256color",
                    USER=os.environ.get("USER", ""), LOGNAME=os.environ.get("LOGNAME", ""))
        if not sending and hasattr(route, "environment"):
            env = route.environment(base)
        else:
            with network_policy.using_route(route.endpoint):
                env = network_policy.child_environment(base, scope=os.urandom(16).hex())
        endpoint = env[network_policy.INTERNAL]
        first, second = os.openpty()
        with os.fdopen(first, "r+b", buffering=0) as terminal, os.fdopen(second, "rb", buffering=0) as slave:
            cmd = _command(binary, home, work, wd, endpoint, address, os.ttyname(second), history=history)
            route.check_before_start()
            if cancel.is_set():
                raise InterruptedError()
            staged = cmd, env, wd, terminal, slave, channel
            yield (*staged, history) if sending else staged


def query(binary, home, expected_email, route, cancel, dispatch):
    """One invocation, no retries. All provider connections go through the pinned bridge."""
    if not expected_email or not supported(binary):
        return dict(status="not_sent", scope="none", revoke=True, reason="请核对原机 agy 的版本与登录账号。")
    with _terminal(binary, home, route, cancel) as (cmd, env, wd, terminal, slave, channel):
        endpoint = env[network_policy.INTERNAL]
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


_BRAIN = Path(".gemini/antigravity-cli/brain")


def _transcript(session):
    return _BRAIN / session / ".system_generated/logs/transcript.jsonl"


def status_session(value, user):
    """Accept the two official spellings only when all supplied keys agree."""
    for key in ("session_id", "conversation_id", "transcript_path"):
        if value.get(key) is not None and not isinstance(value[key], str):
            raise ValueError()
    session = value.get("session_id") or value.get("conversation_id")
    if not session:
        # At startup 1.6.7 emits the path template with an empty component.
        # It is not the path of an existing conversation.
        if value.get("transcript_path") and not (
                value.get("session_id") == value.get("conversation_id") == ""
                and value["transcript_path"] == str(user / _transcript(""))):
            raise ValueError()
        return None
    if (str(UUID(session)) != session
            or any(value.get(k) and value[k] != session for k in ("session_id", "conversation_id"))
            or (value.get("transcript_path") and value["transcript_path"] != str(user / _transcript(session)))):
        raise ValueError()
    return session


@contextmanager
def _private_dir(user, path):
    """Open the pinned native directory and each new component without following links."""
    with ExitStack() as files:
        parent = None
        for part in (user, *path.parts):
            parent = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
            files.callback(os.close, parent)
        yield parent


def _prompt_matches(content, message):
    """The CLI may wrap one user turn with its own workspace metadata."""
    if content == message:
        return True
    request = f"<USER_REQUEST>\n{message}\n</USER_REQUEST>"
    if not isinstance(content, str) or not content.startswith(request):
        return False
    rest = content[len(request):]
    if "<USER_REQUEST>" in rest or "</USER_REQUEST>" in rest:
        return False
    for tag in ("ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE"):
        start, end = f"\n<{tag}>\n", f"\n</{tag}>"
        if rest.startswith(start):
            _, close, rest = rest[len(start):].partition(end)
            if not close:
                return False
    return not rest


def _reply(history, session, message):
    """Only this CLI's new transcript can settle a turn. Never parse the screen."""
    history.check(session)
    path = _transcript(session).relative_to(_BRAIN.parent)
    with _private_dir(history.root, path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or getattr(info, "st_birthtime", info.st_ctime) < history.started
                    or info.st_size > agy_terminal.MAX_BYTES):
                raise ValueError()
            raw = stream.read(agy_terminal.MAX_BYTES + 1)
    rows = raw.splitlines()
    if len(raw) > agy_terminal.MAX_BYTES:
        raise ValueError()
    if len(rows) < 2:
        return None
    entries = [agy_client._json(row) for row in rows]
    if entries[-1] is None and not raw.endswith(b"\n"):
        return None  # A final row may still be in flight.
    for index, row in enumerate(entries):
        if (not row or type(row.get("step_index")) is not int or row["step_index"] != index
                or row.get("tool_calls")
                or any(row.get(key, session) != session for key in ("session_id", "conversation_id"))):
            raise ValueError()
    prompt, *middle, reply = entries
    if (prompt.get("type") != "USER_INPUT" or prompt.get("source", "USER_EXPLICIT") != "USER_EXPLICIT"
            or prompt.get("status", "DONE") != "DONE" or not _prompt_matches(prompt.get("content"), message)):
        raise ValueError()
    # Fresh agy sessions record SDK setup steps before the first model turn.
    # A second user turn, a tool step or a second response is never a receipt.
    if any(row.get("type") != "SYSTEM_MESSAGE" or row.get("source") != "SYSTEM_SDK"
           or row.get("status") != "DONE" for row in middle):
        raise ValueError()
    if reply.get("type") == "SYSTEM_MESSAGE" or reply.get("status") != "DONE":
        return None
    if (reply.get("type") != "PLANNER_RESPONSE" or reply.get("source", "MODEL") != "MODEL"
            or reply.get("content") != "OK"):
        raise ValueError()
    usage = {key: reply[key] for key in ("input_tokens", "output_tokens", "cache_read_tokens", "thinking_tokens")
             if type(reply.get(key)) is int and 0 <= reply[key] <= 2**53 - 1}
    return dict(status="completed", scope="none", session_id=session, usage=usage)


class _TestTurn:
    """One fresh PTY. A saved dispatch is followed by at most one write."""

    def __init__(self, expected, guard, cancel, message):
        self.expected, self.guard, self.cancel, self.message = expected, guard, cancel, message
        self.ready = self.changed = self.submitted = False
        self.session = None
        self.reply_session = None
        self.stage = "启动"
        self.scope = "none"
        self.deadline = time.monotonic() + SEND_SECONDS

    def check(self):
        if self.guard() is not True:
            self.changed = True
            raise ValueError()
        if self.cancel.is_set() or time.monotonic() >= self.deadline:
            raise InterruptedError()

    def receive(self, channel, pid, user):
        # Drain the queue again after any potentially slow route/journal work.
        # An incomplete or conflicting repaint must not revive an earlier match.
        for _ in range(64):
            try:
                raw = channel.recv(65535)
            except BlockingIOError:
                return
            value = agy_client._json(raw)
            if not value or type(value.get("sid")) is not int or value["sid"] != pid:
                raise ValueError()
            email = value.get("email")
            if self.ready or email not in (None, ""):
                if not agy_terminal._email(email) or email.casefold() != self.expected:
                    self.changed = True
                    raise ValueError()
                self.ready = True
            session = status_session(value, user)
            if not session:
                if self.session:
                    raise ValueError()
                continue
            if not self.submitted or (self.session and self.session != session):
                raise ValueError()
            self.session = session
        raise ValueError()

    def route_check(self, route, endpoint, *, starting=False):
        self.stage = "出口核验"
        self.scope = "shared"
        facts = route.failure_observations(endpoint, deadline=min(self.deadline, time.monotonic() + 2))
        if not proven(facts):
            # The first signed-in paint can precede the client's remaining
            # connections. Wait for evidence on THIS process, never retry it.
            if starting and not any(row.get("target") in REQUIRED and row.get("result") != "connected"
                                    for row in facts.get("events", [])):
                return False
            raise ValueError()
        route.check_before_start()
        self.scope = "none"
        return True

    def before_write(self, child, binary, user, channel, terminal, startup):
        import termios

        self.check()
        self.receive(channel, child.pid, user)
        if (not supported(binary) or child.poll() is not None or time.monotonic() >= startup
                or termios.tcgetattr(terminal)[3] & (termios.ICANON | termios.ECHO)):
            raise ValueError()
        self.history.check()

    def run(self, binary, route, dispatch, cmd, env, wd, terminal, slave, channel, history):
        self.history = history
        user, endpoint = Path(env["HOME"]), env[network_policy.INTERNAL]
        self.check()
        self.history.check()
        if not supported(binary):
            raise ValueError()
        child = _start(cmd, env, wd, slave)
        try:
            slave.close()
            startup = time.monotonic() + 22
            next_check = 0
            self.stage = "本次登录核验"
            while child.poll() is None:
                if self.cancel.is_set() or time.monotonic() >= (self.deadline if self.submitted else startup):
                    break
                if terminal in select.select([terminal, channel], [], [], .15)[0]:
                    block = terminal.read(65536)
                    if not block:
                        break
                    if not self.submitted:
                        _answer_queries(terminal.fileno(), block)
                self.receive(channel, child.pid, user)
                if self.ready and not self.submitted:
                    if time.monotonic() < next_check:
                        continue
                    if not self.route_check(route, endpoint, starting=True):
                        next_check = time.monotonic() + .5
                        continue
                    self.stage = "派发前核验"
                    self.before_write(child, binary, user, channel, terminal, startup)
                    dispatch()
                    self.before_write(child, binary, user, channel, terminal, startup)
                    message = (self.message + "\r").encode("ascii")
                    self.submitted = True
                    self.stage = "消息写入"
                    if terminal.write(message) != len(message):
                        raise OSError()
                    self.stage = "回复核验"
                if self.session:
                    try:
                        if _reply(self.history, self.session, self.message):
                            break
                    except FileNotFoundError:
                        pass  # The status line can precede creation of this transcript.
        finally:
            try:
                _stop(child, terminal)
            finally:
                self.receive(channel, child.pid, user)
                self.check()
        if not self.submitted or not self.session or child.returncode != 0:
            raise ValueError()
        receipt = _reply(self.history, self.session, self.message)
        if not receipt:
            raise ValueError()
        self.reply_session = receipt["session_id"]
        self.route_check(route, endpoint)
        self.check()
        return receipt

    def failure(self):
        result = dict(status="unknown" if self.submitted else "not_sent",
                      scope="shared" if self.submitted else self.scope)
        if self.reply_session and not self.changed:
            # Keep a way to find a validated turn even when egress cannot
            # be confirmed. Never settle or replay it on this basis.
            result["session_id"] = self.reply_session
        if self.changed:
            result.update(scope="account", revoke=True, reconnect=True)
            detail = "无法确认仍为原账号，请在原机重新接入终端。"
        elif self.cancel.is_set():
            detail = "本次操作已取消。"
        else:
            detail = f"agy {self.stage}未完成，请核对原机状态。"
        result["reason"] = detail + ("发送结果未知，请勿重发。" if self.submitted else "未发送测试消息。")
        return result


def send(binary, home, route, cancel, dispatch, *, expected, guard, message):
    """Do not assume that the shared OS account is the one in the preview."""
    if (not agy_terminal._email(expected) or not supported(binary)
            or not isinstance(message, str) or not message or not message.isascii() or not message.isprintable()):
        return dict(status="not_sent", scope="none", reason="请核对原机 agy 版本与账号，未发送测试消息。")
    turn = _TestTurn(expected.casefold(), guard, cancel, message)
    try:
        turn.check()
        with _terminal(binary, home, route, cancel, sending=True) as terminal:
            return turn.run(binary, route, dispatch, *terminal)
    except Exception:
        # Never include a callback, transcript, URL or private exception in the receipt.
        return turn.failure()
