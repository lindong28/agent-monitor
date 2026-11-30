"""One official browser login. The callback and its outbound transport share admission."""
import base64
import contextlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from agent_monitor.network import client_connector, client_network


GATE_PORT = 39003
ACTION = "quota-browser-callback"
CAPABILITY = client_network.BROWSER_CALLBACK_CAPABILITY
ISSUER = "https://auth.openai.com"
_ALLOWED = frozenset(urlsplit(origin).hostname + ":443" for origin in client_network.PREVIEW_ORIGINS)


def authorization(login):
    url = login.get("authUrl")
    parsed = urlsplit(url or "")
    if (not isinstance(url, str) or len(url) > 8192 or parsed.scheme + "://" + parsed.netloc != ISSUER
            or parsed.path != "/oauth/authorize" or parsed.fragment or not login.get("loginId")):
        raise ValueError("官方浏览器授权响应无效。")
    query = parse_qs(parsed.query, max_num_fields=48)
    redirects = query.get("redirect_uri", [])
    states = query.get("state", [])
    if (len(redirects) != 1 or len(states) != 1 or not re.fullmatch(r"[A-Za-z0-9_=-]{16,256}", states[0])
            or redirects[0] not in {f"http://127.0.0.1:{p}/auth/callback" for p in (1455, 1457)}):
        raise ValueError("无法核实官方回调地址。")
    return url, urlsplit(redirects[0]).port


def targets(route):
    return {entry.get("host"): (entry.get("ip"), entry.get("country_code"))
            for entry in route.approval_context.get("targets", []) if isinstance(entry, dict)}


def owns_listener(process, port):
    try:
        return _owns_listener(process, port)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _owns_listener(process, port):
    """Pin callback admission to the original app-server's live process group."""
    if process.poll() is not None:
        return False
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-i4TCP@127.0.0.1:" + str(port),
                                 "-sTCP:LISTEN", "-Fp"], capture_output=True, timeout=2, text=True)
        owners = [int(line[1:]) for line in result.stdout.splitlines() if line.startswith("p") and line[1:].isdigit()]
        return len(owners) == 1 and os.getpgid(owners[0]) == process.pid
    inodes = {line.split()[9] for line in Path("/proc/net/tcp").read_text().splitlines()[1:]
              if line.split()[1:4:2] == [f"0100007F:{port:04X}", "0A"]}
    if len(inodes) != 1:
        return False
    wanted = "socket:[" + inodes.pop() + "]"
    for member in Path("/proc").glob("[0-9]*"):
        try:
            if os.getpgid(int(member.name)) == process.pid and any(os.readlink(fd) == wanted for fd in (member / "fd").iterdir()):
                return True
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    return False


class LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, body, content="text/plain; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        for key, value in (("Content-Type", content), ("Content-Length", str(len(data))),
                           ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer")):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)


class BrowserLogin:
    def __init__(self, route, operation_id, cancelled):
        self.route = route
        self.operation_id = operation_id
        self.cancelled = cancelled
        self.guard = threading.Condition()
        self.ready = False
        self.callback_admitted = False
        self.want_egress = False
        self.allowed = None
        self.needs_confirmation = False
        self.received = False
        self.stopped = threading.Event()
        self.proof = secrets.token_hex(32)
        self.forward = self.callback = None
        self.process = None
        owner = self

        class Outbound(LocalHandler):
            def do_CONNECT(self):
                try:
                    auth = self.headers.get("Proxy-Authorization", "")
                    if not auth.startswith("Basic "):
                        raise ValueError()
                    name, password = base64.b64decode(auth[6:], validate=True).decode().split(":", 1)
                    if (not re.fullmatch(r"agent-monitor\.[0-9a-f]{32}", name)
                            or not hmac.compare_digest(password, owner.secret) or self.path not in _ALLOWED):
                        raise ValueError()
                    with owner.guard:
                        if owner.allowed is None and self.path == urlsplit(ISSUER).hostname + ":443" and owner.callback_admitted:
                            owner.want_egress = True
                            owner.guard.notify_all()
                            owner.guard.wait_for(lambda: owner.allowed or owner.stopped.is_set() or owner.cancelled.is_set(), timeout=120)
                        route = owner.allowed
                    if route is None or owner.cancelled.is_set() or owner.stopped.is_set():
                        raise ValueError()
                    with client_connector.connect_via(route.endpoint, self.path, scope=name.partition(".")[2]) as upstream:
                        self.send_response(200, "Connection Established")
                        self.end_headers()
                        client_network.relay(self.connection, upstream, owner.stopped)
                except (ValueError, UnicodeError, OSError, client_network.NetworkError):
                    with contextlib.suppress(OSError):
                        self.send_error(403)

        self.secret = secrets.token_hex(32)
        self.proxy = self.listen(Outbound, 0)
        self.endpoint = f"http://agent-monitor:{self.secret}@127.0.0.1:{self.proxy.server_port}"

    @staticmethod
    def listen(handler, port):
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .1}, daemon=True).start()
        return server

    def offer(self, login, process):
        from agent_monitor.network.browser_callback_transport import control_mac, open_forward
        url, self.port = authorization(login)
        self.process = process
        if not owns_listener(process, self.port):
            raise ValueError("无法核实正在监听回调的官方登录进程。")
        owner = self

        class CallbackControl(LocalHandler):
            def do_GET(self):
                if self.path != "/agent-monitor/callback-ready":
                    self.reply(404, "")
                    return
                challenge = self.headers.get("X-Agent-Monitor-Callback-Challenge", "")
                if not re.fullmatch(r"[0-9a-f]{64}", challenge):
                    self.reply(400, "")
                    return
                self.reply(200, json.dumps(identity("ready", challenge)), "application/json")

            def do_POST(self):
                if self.path != "/agent-monitor/callback-admit":
                    self.reply(404, "")
                    return
                try:
                    length = int(self.headers.get("Content-Length", ""))
                    if not 0 < length <= 512:
                        raise ValueError()
                    request = json.loads(self.rfile.read(length))
                    challenge = request.pop("challenge", None) if isinstance(request, dict) else None
                    if not isinstance(challenge, str) or not re.fullmatch(r"[0-9a-f]{64}", challenge):
                        raise ValueError()
                    expected = identity("request", challenge)
                    proof = request.get("proof")
                    if (not isinstance(proof, str) or not proof.isascii() or not hmac.compare_digest(proof, expected["proof"])
                            or request.keys() != expected.keys() or request["operation_id"] != owner.operation_id
                            or request["connection_id"] != owner.route.id):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    self.reply(403, "")
                    return
                with owner.guard:
                    if not owner.ready or owner.stopped.is_set() or owner.cancelled.is_set():
                        status = 410
                    else:
                        owner.received = True
                        owner.guard.notify_all()
                        owner.guard.wait_for(lambda: owner.callback_admitted or owner.stopped.is_set(), timeout=1)
                        status = 200 if owner.callback_admitted else 409
                if status == 200 and (owner.cancelled.is_set() or not owns_listener(process, owner.port)):
                    status = 410
                self.reply(status, json.dumps(identity("admitted", challenge)) if status == 200 else "", "application/json")

        def identity(phase, challenge):
            return dict(operation_id=self.operation_id, connection_id=self.route.id,
                        proof=control_mac(self.proof, phase, self.operation_id, self.route.id, challenge))

        self.callback = self.listen(CallbackControl, GATE_PORT)
        self.forward = open_forward(self.route._route, callback_port=self.port, gate_port=GATE_PORT,
            operation_id=self.operation_id, gate_proof=self.proof)
        with self.guard:
            self.ready = True
        return url

    def wait(self, predicate, deadline):
        with self.guard:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self.cancelled.is_set() or self.stopped.is_set() or self.process.poll() is not None:
                    raise ValueError("本次浏览器授权已结束，未提交回调；请从原卡片继续。")
                self.guard.wait(min(.25, remaining))

    def select_route(self, deadline):
        self.wait(lambda: self.received, deadline)
        with self.guard:
            try:
                self.route.check_before_start()
            except client_network.NetworkError:
                self.needs_confirmation = True
        self.wait(lambda: not self.needs_confirmation, deadline)
        return self.route

    def admit_callback(self):
        with self.guard:
            self.callback_admitted = True
            self.guard.notify_all()

    def confirm(self, fresh):
        with self.guard:
            previous, current = targets(self.route), targets(fresh)
            expected = {urlsplit(origin).hostname for origin in client_network.PREVIEW_ORIGINS}
            if (not self.needs_confirmation or fresh._route is not self.route._route or self.cancelled.is_set()
                    or self.stopped.is_set() or set(previous) != expected or previous != current
                    or any(not ip or not country for ip, country in current.values())
                    or self.route.approval_context.get("routes") != fresh.approval_context.get("routes")):
                raise client_network.NetworkError("当前出口、原设备或任务不匹配。请在原设备恢复原出口后重新确认。")
            fresh.check_before_start()
            self.route = fresh
            self.needs_confirmation = False
            self.guard.notify_all()

    def diagnostic_route(self, child_endpoint):
        child = urlsplit(child_endpoint)
        if (child.hostname != "127.0.0.1" or child.port != self.proxy.server_port
                or not re.fullmatch(r"agent-monitor\.[0-9a-f]{32}", child.username or "")
                or not hmac.compare_digest(child.password or "", self.secret)):
            raise client_network.NetworkError("本次浏览器授权的观察范围无法确认。")
        confirmed = urlsplit(self.route.endpoint)
        return f"http://{child.username}:{confirmed.password}@127.0.0.1:{confirmed.port}"

    def allow_outbound(self):
        with self.guard:
            if self.cancelled.is_set() or self.stopped.is_set() or not self.want_egress:
                raise ValueError("本次浏览器授权已结束。")
            self.allowed = self.route
            self.guard.notify_all()

    def close(self):
        self.stopped.set()
        with self.guard:
            self.allowed = None
            self.guard.notify_all()
        try:
            if self.forward:
                self.forward.close()
        finally:
            for server in (self.callback, self.proxy):
                if server:
                    server.shutdown()
                    server.server_close()
