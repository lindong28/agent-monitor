"""One-shot client processes. No ambient provider settings, output logs or direct fallback."""

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from agent_monitor.accounts.codex_accounts import ActionError, INTERRUPT_SECONDS, private_dir
from agent_monitor.network import network_policy


MAC_SANDBOX = "/usr/bin/sandbox-exec"
OUTPUT_LIMIT = 2 * 1024 * 1024


def guard_available():
    return sys.platform == "darwin" and os.access(MAC_SANDBOX, os.X_OK)


def _quoted(path):
    value = str(Path(path).resolve())
    if not value.isprintable() or not value.startswith("/"):
        raise ValueError("unusable managed path")
    return json.dumps(value, ensure_ascii=False)


def guarded_command(binary, args, private, work, endpoint, *, listen=False):
    """Deny extra executables and Internet sockets, including direct proxy fallbacks."""
    if not guard_available():
        raise ActionError("原机没有可验证客户端网络和工具限制的隔离运行环境。", 409)
    if endpoint is not None:
        proxy = urlsplit(endpoint)
        if proxy.scheme != "http" or proxy.hostname != "127.0.0.1" or not proxy.port or not proxy.password:
            raise ActionError("无法确认设备代理桥。", 409)
    elif tuple(args) != ("--version",) or listen:
        raise ActionError("仅允许隔离的离线版本核验。", 409)
    # The executable and managed paths are local configuration, never browser input.
    paths = ' '.join('(subpath ' + _quoted(path) + ')' for path in (private, work))
    # libuv uses realpath on the explicitly selected skills and profile directories.
    # Permit lstat on the exact ancestors, without granting access to their contents.
    parents = {d for path in (binary, private, work) for d in Path(path).resolve().parents}
    policy = [
        "(version 1)", "(allow default)", "(deny network*)", "(deny process-fork)",
        "(deny process-exec)", "(allow process-exec (literal " + _quoted(binary) + ") (literal \"/usr/bin/false\"))",
        '(deny file-read* file-write* (subpath "/Users") (subpath "/Volumes") '
        '(subpath "/private/var/folders") (subpath "/private/tmp") '
        '(subpath "/private/var/tmp") (subpath "/private/var/root") '
        '(subpath ' + _quoted(Path.home()) + '))',
        "(deny file-write*)", '(allow file-write* (literal "/dev/null"))',
        "(allow file-read-metadata " + " ".join("(literal " + _quoted(d) + ")" for d in sorted(parents)) + ")",
        "(allow file-read* (literal " + _quoted(binary) + "))",
        "(allow file-read* file-write* " + paths + ")",
    ]
    if endpoint is not None:
        policy.append(f'(allow network-outbound (remote ip "localhost:{proxy.port}"))')
    if Path(binary).name == "kimi":
        policy.remove("(deny process-fork)")
    if listen:
        policy.append('(allow network-bind network-inbound (local ip "localhost:*"))')
    return (MAC_SANDBOX, "-p", "\n".join(policy), str(binary), *args)


def environment(home, work, settings, route):
    user = private_dir(home.parent / "user")
    env = {key: os.environ[key] for key in ("LANG", "LC_ALL", "TZ") if key in os.environ}
    env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(user), TMPDIR=str(work),
               XDG_CONFIG_HOME=str(user / "config"), XDG_DATA_HOME=str(user / "data"),
               XDG_CACHE_HOME=str(user / "cache"), XDG_STATE_HOME=str(user / "state"),
               NO_COLOR="1", SHELL="/usr/bin/false", TERM="dumb", **settings)
    if hasattr(route, "environment"):
        return route.environment(env)
    with network_policy.using_route(route.endpoint):
        return network_policy.child_environment(env, scope=os.urandom(16).hex())


class Child:
    """Bound aggregate output and wall time. Keep raw bytes only in this process."""
    def __init__(self, process, deadline, cancel):
        self.process, self.deadline, self.cancel = process, deadline, cancel
        self.stdout, self.stderr = bytearray(), bytearray()
        self.streams = selectors.DefaultSelector()
        for stream, target in ((process.stdout, self.stdout), (process.stderr, self.stderr)):
            self.streams.register(stream, selectors.EVENT_READ, target)

    def left(self):
        if self.cancel.is_set():
            raise InterruptedError()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        return remaining

    def pump(self):
        for event, _ in self.streams.select(min(.15, self.left())):
            chunk = os.read(event.fd, 65536)
            if not chunk:
                self.streams.unregister(event.fileobj)
                continue
            event.data.extend(chunk)
            if len(self.stdout) + len(self.stderr) > OUTPUT_LIMIT:
                raise ValueError("client_output_limit")

    def read(self, adapter, on_challenge=None):
        previous = None
        while self.streams.get_map() or self.process.poll() is None:
            self.pump()
            if on_challenge:
                # Only a newline actually emitted by the provider can finish
                # a challenge. Joining two pipes must not terminate a partial
                # URL or device code on stdout.
                stdout = self.stdout[-8192:]
                text = (stdout[:stdout.rfind(b"\n") + 1] + self.stderr[-8192:]).decode("utf-8", "replace")
                challenge = adapter.challenge(text)
                if challenge and challenge != previous:
                    on_challenge(challenge)
                    previous = challenge
        return (self.process.returncode, self.stdout.decode("utf-8", "replace"),
                self.stderr.decode("utf-8", "replace"))

    def service(self, adapter):
        start = 0
        while self.streams.get_map() and self.process.poll() is None:
            self.pump()
            while (end := self.stdout.find(b"\n", start)) >= 0:
                found = adapter.service_endpoint(self.stdout[start:end].decode("utf-8", "replace"))
                start = end + 1
                if found and self.process.poll() is None:
                    return found
        raise ValueError("client_service_unavailable")

    def local(self, adapter, address, action, region):
        method, path, body = adapter.local_request(action, region=region)
        if self.process.poll() is not None:
            raise ConnectionError("client_exited")
        port, headers = address
        # Never let the per-process bearer credential reach a proxy or redirect.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=min(20, self.left()))
        finished = threading.Event()
        monitor = None
        try:
            conn.connect()
            peer = conn.sock

            # A socket inactivity timeout does not bound a trickling response.
            # Interrupt a blocked read on cancellation or the operation deadline,
            # even if HTTPConnection has handed the socket to HTTPResponse.
            def interrupt():
                end = min(time.monotonic() + 20, self.deadline)
                while not finished.wait(.1):
                    if self.cancel.is_set() or time.monotonic() >= end or self.process.poll() is not None:
                        try:
                            peer.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        break

            monitor = threading.Thread(target=interrupt, daemon=True)
            monitor.start()
            conn.request(method, path, None if body is None else json.dumps(body).encode(),
                         {**headers, "Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read(OUTPUT_LIMIT + 1)
            self.left()
            if len(raw) > OUTPUT_LIMIT or 300 <= response.status < 400:
                raise ValueError("unexpected_client_response")
            return adapter.local_result(action, response.status, json.loads(raw), region=region)
        finally:
            finished.set()
            if monitor is not None:
                monitor.join(timeout=1)
            conn.close()


def child(binary, args, home, work, env, deadline, cancel, *, listen=False):
    command = guarded_command(binary, args, home.parent, work, env.get(network_policy.INTERNAL), listen=listen)
    return supervised(command, work, env, deadline, cancel)


@contextmanager
def supervised(command, work, env, deadline, cancel):
    """Run an already sandboxed command with the shared output and lifetime limits."""
    if cancel.is_set() or time.monotonic() >= deadline:
        raise InterruptedError()
    with subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as proc:
        session = Child(proc, deadline, cancel)
        try:
            yield session
        finally:
            session.streams.close()
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=INTERRUPT_SECONDS)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=INTERRUPT_SECONDS)
                except ProcessLookupError:
                    proc.wait(timeout=INTERRUPT_SECONDS)
            session.stdout.clear()
            session.stderr.clear()


def verified_version(binary, adapter, work, deadline, cancelled, *, action=None):
    """Run only the vendor version command with no network, no profile and no user settings."""
    empty = private_dir(work / "version")
    env = {"HOME": str(empty), "TMPDIR": str(empty), "PATH": "/usr/bin:/bin",
           "SHELL": "/usr/bin/false", "TERM": "dumb", "NO_COLOR": "1"}
    with child(binary, ("--version",), empty / "unused", empty, env,
               min(deadline, time.monotonic() + 10), cancelled) as peer:
        rc, value, _ = peer.read(adapter)
    versions = getattr(adapter, "ACTION_VERSIONS", {}).get(action, (adapter.VERSION_OUTPUT,))
    return rc == 0 and value.strip() in versions
