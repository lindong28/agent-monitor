"""Short-lived Codex browser callback on the already paired Mac and Hub.

The readiness port is separate from the official callback. OpenSSH carries
the accepted browser socket directly to the SDK listener on the paired Hub. This process only parses its own readiness
request and never opens or decodes the browser's HTTP messages.
"""
import contextlib
import http.client
import hmac
import json
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from agent_monitor import hub_config
from agent_monitor.network import client_network
from agent_monitor.snapshots.machine_config import load_machine_config

GATE_PORT = 39003
CALLBACK_PORTS = (1455, 1457)
PROBE_SECONDS = 8
LIFETIME_SECONDS = 600
READY_PATH = "/agent-monitor/callback-ready"
ADMIT_PATH = "/agent-monitor/callback-admit"
SDK_PROBE_PATH = "/agent-monitor/callback-reachability"
CHALLENGE_HEADER = "X-Agent-Monitor-Callback-Challenge"
ERRORS = {
    "unavailable": "当前配对的设备无法建立到原 Hub 的浏览器回程。请核对该设备的 Hub 配置和 SSH 信任。",
    "busy": "本机授权回调端口正在使用。请结束占用该端口的登录后再从此账号重试。",
    "identity": "未能通过 SSH 核实本次登录的 Hub 回程。请检查已配对设备与 Hub 的连接。",
    "closed": "本次登录的设备回程已结束。",
}


def configured_ssh_target(server):
    """Only local, installed topology can choose the SSH host alias."""
    try:
        if sys.platform != "darwin" or not os.access("/usr/bin/ssh", os.X_OK):
            return None
        local = hub_config.local_machine()
        config = hub_config.configuration()
        if not local or local == config["hub"] or config["url"].rstrip("/") != server:
            return None
        machines = load_machine_config()
        peer = machines.by_name[config["hub"]]
        if machines.self_machine.name != local or peer.is_self:
            return None
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", peer.ssh_host):
            return peer.ssh_host
    except (KeyError, OSError, ValueError, StopIteration):
        pass
    return None


def _valid(command):
    try:
        operation = command["operation_id"]
        identity = uuid.UUID(operation)
        return (operation in (str(identity), identity.hex)
                and type(command["callback_port"]) is int and command["callback_port"] in CALLBACK_PORTS
                and type(command["gate_port"]) is int and command["gate_port"] == GATE_PORT
                and isinstance(command["gate_proof"], str)
                and re.fullmatch(r"[0-9a-f]{64}", command["gate_proof"]) is not None)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


class _Forward:
    def __init__(self, route, command):
        self.route = route
        self.command = command
        self.closed = False

    def close(self):
        if not self.closed:
            try:
                self.closed = self.route.callback_command(dict(self.command, action="close")) == "closed"
            except client_network.NetworkError:
                # The route's revocation stays available to a delayed poll;
                # another caller can also request confirmation again.
                pass
        return self.closed


def open_forward(route, *, callback_port, gate_port, operation_id, gate_proof):
    command = dict(callback_port=callback_port, gate_port=gate_port,
                   operation_id=operation_id, gate_proof=gate_proof)
    if not _valid(command) or client_network.BROWSER_CALLBACK_CAPABILITY not in route.capabilities:
        raise client_network.NetworkError(ERRORS["unavailable"])
    handle = _Forward(route, command)
    try:
        result = route.callback_command(dict(command, action="open"))
    except client_network.NetworkError:
        # The receipt may have been lost after the listener was opened.
        handle.close()
        raise
    if result != "ready":
        raise client_network.NetworkError(ERRORS.get(result, ERRORS["unavailable"]))
    return handle


def _ssh_command():
    return ["/usr/bin/ssh", "-T", "-a", "-x", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oUpdateHostKeys=no", "-oControlPath=none", "-oControlMaster=no", "-oPermitLocalCommand=no",
            "-oForkAfterAuthentication=no", "-oConnectionAttempts=1", "-oConnectTimeout=5",
            "-oServerAliveInterval=5", "-oServerAliveCountMax=1"]


def _ssh(alias, sock, port):
    return subprocess.Popen([*_ssh_command(), "-oClearAllForwardings=yes", "-W", f"127.0.0.1:{port}", "--", alias],
                            stdin=sock, stdout=sock, stderr=subprocess.DEVNULL)

def _stop(process):
    if process.poll() is None:
        process.kill()
    process.wait()


def control_mac(gate_proof, phase, operation_id, connection_id, challenge):
    """Bind the reply to this challenge; the shared key never goes on the wire."""
    payload = "\n".join((phase, operation_id, connection_id, challenge)).encode("ascii")
    return hmac.digest(bytes.fromhex(gate_proof), payload, "sha256").hex()


def _exchange(alias, port, request, read_limit):
    with contextlib.ExitStack() as stack:
        reader, writer = socket.socketpair()
        stack.enter_context(reader)
        stack.enter_context(writer)
        process = _ssh(alias, writer, port)
        stack.callback(_stop, process)
        writer.close()
        # A peer streaming one byte at a time must not extend cancellation
        # past the total startup budget.
        def expire():
            with contextlib.suppress(OSError):
                reader.shutdown(socket.SHUT_RDWR)
        timer = threading.Timer(PROBE_SECONDS, expire)
        timer.daemon = True
        timer.start()
        stack.callback(timer.cancel)
        reader.settimeout(PROBE_SECONDS)
        reader.sendall(request)
        with http.client.HTTPResponse(reader) as response:
            response.begin()
            return response.status, response.read(read_limit)


class HubForward:
    """All control and data sockets of an enrolled LAN pairing use this one trusted SSH session."""

    def __init__(self, alias, port):
        from agent_monitor.snapshots.sync_process import supervised_worker
        self.worker = contextlib.ExitStack()
        try:
            self.process = self.worker.enter_context(supervised_worker(module=__name__))
            self.process.stdin.write(json.dumps([_ssh_command(), alias, port]) + "\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + PROBE_SECONDS
            if select.select([self.process.stdout], [], [], PROBE_SECONDS)[0]:
                self.path = self.process.stdout.readline().strip()
                while self.path and self.process.poll() is None and time.monotonic() < deadline:
                    if os.path.exists(self.path):
                        return
                    time.sleep(.05)
            raise OSError("原设备到 Hub 的 SSH 通道未就绪。")
        except BaseException:
            self.close()
            raise

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(client_network.CONTROL_SECONDS)
            sock.connect(self.path)
            return sock
        except BaseException:
            sock.close()
            raise

    def request(self, action, data, headers):
        from agent_monitor.network.process_observer import UnixConnection
        timeout = PROBE_SECONDS if action == "close" else client_network.CONTROL_SECONDS
        connection = UnixConnection(self.path, timeout)
        try:
            connection.request("POST", "/api/client-network/" + action, json.dumps(data or {}),
                               {**headers, "Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status != 200:
                    error = client_network.NetworkError("原 Hub 拒绝了本次设备请求。", response.status)
                    error.failure = {"stage": action, "http_status": response.status}
                    raise error
                value = json.loads(response.read(128 * 1024))
            if not isinstance(value, dict):
                raise ValueError("原 Hub 返回无效的设备响应。")
            return value
        finally:
            connection.close()

    def close(self):
        if hasattr(self, "process"):
            self.process.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=2)
        self.worker.close()


def _forward_worker():
    # The pipe is private to this connector. EOF also closes the long-lived
    # SSH forward and removes its socket when the connector dies unexpectedly.
    command, alias, port = json.loads(sys.stdin.readline())
    with tempfile.TemporaryDirectory(prefix="am-hub-", dir="/tmp") as directory:
        path = os.path.join(directory, "socket")
        process = subprocess.Popen([*command, "-N", "-oExitOnForwardFailure=yes",
            "-L", f"{path}:127.0.0.1:{port}", "--", alias], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            print(path, flush=True)
            while process.poll() is None and not select.select([sys.stdin], [], [], .25)[0]:
                pass
        finally:
            _stop(process)


def _sdk_reachable(alias, port):
    # Codex responds to an unknown path without changing its login state.
    # Exercise SSH PermitOpen for the SDK port itself, using no auth fields.
    request = f"GET {SDK_PROBE_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
    return _exchange(alias, port, request.encode("ascii"), 10) == (404, b"Not Found")


def _control(alias, command, connection_id, *, admit=False):
    operation = command["operation_id"]
    key = command["gate_proof"]
    challenge = secrets.token_hex(32)
    if admit:
        proof = control_mac(key, "request", operation, connection_id, challenge)
        body = json.dumps({"operation_id": operation, "connection_id": connection_id,
                           "proof": proof, "challenge": challenge}, separators=(",", ":")).encode("ascii")
        header = (f"POST {ADMIT_PATH} HTTP/1.1\r\nContent-Type: application/json\r\n"
                  f"Content-Length: {len(body)}\r\n")
    else:
        body = b""
        header = f"GET {READY_PATH} HTTP/1.1\r\n{CHALLENGE_HEADER}: {challenge}\r\n"
    request = (header + "Host: localhost\r\nConnection: close\r\n\r\n").encode("ascii") + body
    status, wire = _exchange(alias, GATE_PORT, request, 513)
    if admit and status in (409, 410):
        return "wait" if status == 409 else "closed"
    if status == 200 and len(wire) <= 512:
        data = json.loads(wire)
        expected = control_mac(key, "admitted" if admit else "ready", operation, connection_id, challenge)
        if (isinstance(data, dict) and data.get("operation_id") == operation
                and data.get("connection_id") == connection_id and isinstance(data.get("proof"), str)
                and secrets.compare_digest(data["proof"], expected)):
            return "ready"
    return "identity"


class _Listener:
    def __init__(self, command, alias, connection_id):
        self.command, self.alias, self.connection_id = command, alias, connection_id
        self.sockets, self.children, self.waiting = [], set(), set()
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self.expires = time.monotonic() + LIFETIME_SECONDS
        self.receiver = threading.Thread(target=self.run, daemon=True)

    def bind(self):
        # Both the official redirect and its local success page use IPv4.
        sock = socket.socket(socket.AF_INET)
        self.sockets.append(sock)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.command["callback_port"]))
        sock.listen(8)
        sock.setblocking(False)

    def run(self):
        try:
            while not self.stopped.is_set() and time.monotonic() < self.expires:
                readable, _, _ = select.select(self.sockets, [], [], .5)
                with self.guard:
                    if self.stopped.is_set():
                        break
                    self.children = {p for p in self.children if p.poll() is None}
                    for listener in readable:
                        stream, _ = listener.accept()
                        if len(self.children) + len(self.waiting) >= 8:
                            stream.close()
                            continue
                        self.waiting.add(stream)
                        threading.Thread(target=self._admit, args=(stream,), daemon=True).start()
        except (ValueError, OSError):
            pass
        finally:
            self.close()

    def _admit(self, stream):
        # Read no bytes from the waiting browser. Consent and cancellation
        # travel on separate control connections; only the SDK receives HTTP.
        delay = 1
        try:
            from array import array
            import fcntl
            import termios
            while not self.stopped.is_set() and time.monotonic() < self.expires:
                try:
                    readable, _, _ = select.select([stream], [], [], .5)
                    if not readable:
                        continue
                    available = array("i", [0])
                    fcntl.ioctl(stream, termios.FIONREAD, available, True)
                    if available[0] == 0:
                        return
                    break
                except (ValueError, OSError):
                    return
            while not self.stopped.is_set() and time.monotonic() < self.expires:
                result = _control(self.alias, self.command, self.connection_id, admit=True)
                if result == "wait":
                    self.stopped.wait(delay)
                    delay = min(delay * 2, 5)
                    continue
                if result != "ready":
                    self.close()
                    return
                with self.guard:
                    if not self.stopped.is_set() and time.monotonic() < self.expires:
                        stream.setblocking(True)
                        self.children.add(_ssh(self.alias, stream, self.command["callback_port"]))
                return
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            self.close()
        finally:
            with self.guard:
                self.waiting.discard(stream)
                stream.close()

    def close(self):
        with self.guard:
            self.stopped.set()
            for sock in (*self.sockets, *self.waiting):
                sock.close()
            for process in self.children:
                _stop(process)
            self.children.clear()
        # select() on another thread may retain the listening socket after
        # close(fd). Revoke only once the receiver releases that reference.
        if self.receiver.ident is not None and self.receiver is not threading.current_thread():
            self.receiver.join()


class CallbackForwards:
    """One listener per paired connector; service/operation teardown owns it."""
    def __init__(self, server):
        self.server = server
        self.guard = threading.Lock()
        self.active = None
        self.closed = False
        self.latest = 0

    def command(self, command, connection_id):
        if (not isinstance(command, dict) or not _valid(command) or not isinstance(connection_id, str)
                or re.fullmatch(r"[0-9a-f]{32}", connection_id) is None):
            return "unavailable"
        sequence = command.get("sequence")
        if type(sequence) is not int or sequence < 1:
            return "unavailable"
        with self.guard:
            current = self.active
            same = current and all(current.command[key] == command[key] for key in
                                   ("operation_id", "gate_proof", "callback_port"))
            if command.get("action") == "close":
                self.latest = max(self.latest, sequence)
                if same:
                    current.close()
                    self.active = None
                return "closed"
            if command.get("action") != "open" or self.closed or sequence <= self.latest:
                return "closed"
            self.latest = sequence
            if current and not current.stopped.is_set():
                return "busy"
            alias = configured_ssh_target(self.server)
            if not alias:
                return "unavailable"
            listener = _Listener(command, alias, connection_id)
            try:
                try:
                    listener.bind()
                except OSError:
                    return "busy"
                if _control(alias, command, connection_id) != "ready":
                    return "identity"
                if not _sdk_reachable(alias, command["callback_port"]):
                    return "identity"
                listener.receiver.start()
                self.active = listener
                return "ready"
            except (OSError, ValueError, TypeError, http.client.HTTPException):
                return "identity"
            finally:
                if self.active is not listener:
                    listener.close()

    def close(self):
        with self.guard:
            self.closed = True
            if self.active:
                self.active.close()
                self.active = None


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    _forward_worker()
