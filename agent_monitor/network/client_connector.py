"""Browser-device network connector, with optional owner-enrolled quota recovery."""
import argparse
import base64
import contextlib
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import queue
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import os
from pathlib import Path
import time
import uuid
from urllib.parse import parse_qs, urlsplit
import urllib.request

from agent_monitor.network import browser_callback_transport, client_network
from agent_monitor.network import network_policy
from agent_monitor.runtime import service_runtime
from agent_monitor.runtime.connector_service import RECOVERY_DEBUG_OPTION, connector_signature, recovery_device_key
from agent_monitor.paths import PROJECT_ROOT

RECOVERY_RETRY_SECONDS = 30
MAX_RECOVERY_RETRY_SECONDS = 300

BOOT_DEPLOYMENT_SIGNATURE = service_runtime.signature(PROJECT_ROOT)


def response_header(sock):
    data = bytearray()
    while not data.endswith(b"\r\n\r\n") and len(data) <= 16384:
        chunk = sock.recv(1)
        if not chunk:
            raise client_network.NetworkError("连接在握手完成前关闭。")
        data.extend(chunk)
    if len(data) > 16384 or data.split(b" ", 2)[1] != b"200":
        raise client_network.NetworkError("连接握手被拒绝；请检查设备代理和服务地址。")


def connect_via(route, target, *, scheme="https", scope=None, confirmation=None):
    client_network.authority(target)
    parsed = urlsplit(route)
    name = "agent-monitor" + ("." + scope if scope else "")
    auth = base64.b64encode((name + ":" + parsed.password).encode()).decode()
    constraint = ""
    if confirmation is not None:
        value = client_network.confirmation(confirmation)
        encoded = base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")
        constraint = f"X-Agent-Monitor-Confirmation: {encoded}\r\n"
    sock = socket.create_connection((parsed.hostname, parsed.port), timeout=8)
    try:
        sock.settimeout(client_network.CONNECT_SECONDS)
        sock.sendall((f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
                      f"Proxy-Authorization: Basic {auth}\r\nX-Agent-Monitor-Target-Scheme: {scheme}\r\n{constraint}\r\n").encode())
        response_header(sock)
        return sock
    except Exception:
        sock.close()
        raise


class ConnectorRoute:
    def __init__(self, server, label, local_route, *, recovery_debug=False):
        parsed = urlsplit(server)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise client_network.NetworkError("--server 必须是服务的 http(s) 根地址。", 400)
        self.server = server.rstrip("/")
        self.address = parsed
        self.local_route = local_route
        self.label = label
        self.recovery_debug = recovery_debug
        self.last_contact = 0
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self.closing = False
        self.sockets, self.workers = set(), set()
        self.reports = queue.Queue(maxsize=16)
        self.registration = None
        self.quota_report_state = None
        self.quota_machine = None
        self.quota_fingerprint = None
        self.quota_approvals = client_network.ApprovalStore()
        self.egress_cache, self.egress_lock = {}, threading.Lock()
        self.hub_forward = None
        self.owner_check = None
        self.browser_callbacks = browser_callback_transport.CallbackForwards(self.server)

    @property
    def endpoint(self):
        return self.local_route

    def require(self):
        if self.stopped.is_set() or not self.quota_machine:
            raise client_network.NetworkError("设备配额连接已关闭。")

    def headers(self):
        if not self.registration:
            return {"X-Agent-Monitor": "connector"}
        return {"X-Connection-ID": self.registration["id"],
                "Authorization": "Bearer " + self.registration["control"]}

    def request(self, action, data=None):
        import requests
        try:
            if self.hub_forward:
                value = self.hub_forward.request(action, data, self.headers())
                self.last_contact = time.monotonic()
                return value
            with network_policy.using_route(self.local_route), network_policy.session() as session:
                response = session.post(self.server + "/api/client-network/" + action,
                                        json=data or {}, headers=self.headers(),
                                        timeout=(client_network.CONNECT_SECONDS, client_network.CONTROL_SECONDS), allow_redirects=False)
                if response.status_code != 200:
                    error = client_network.NetworkError("服务拒绝了设备连接，请检查服务版本与连接状态。")
                    error.failure = {"stage": action, "http_status": response.status_code}
                    raise error
                value = response.json()
                if not isinstance(value, dict):
                    raise ValueError()
                self.last_contact = time.monotonic()
                return value
        except (OSError, http.client.HTTPException, requests.RequestException, ValueError) as exc:
            error = client_network.NetworkError("无法连接服务；设备转发已停止，请检查网络后重新运行连接命令。")
            error.failure = {"stage": action, "error_type": type(exc).__name__}
            raise error from None

    def observe(self, scope=None, *, origins=None):
        """Resolve the exact requested origins locally, then read scoped facts."""
        targets = client_network.PREVIEW_ORIGINS if origins is None else client_network.validated_origins(origins)
        before = network_policy.observations(self.local_route)
        parsed = urlsplit(self.local_route)
        auth = base64.b64encode((parsed.username + ":" + parsed.password).encode()).decode()
        request = urllib.request.Request(f"http://127.0.0.1:{parsed.port}/resolve",
            data=json.dumps({"targets": targets, **({"strict_origins": True} if origins is not None else {})}).encode(),
            headers={"Proxy-Authorization": "Basic " + auth, "Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=client_network.CONNECT_SECONDS) as response:
                resolution = json.loads(response.read(8192))
        except (OSError, ValueError):
            raise client_network.NetworkError("设备代理无法提供当前路由，请更新连接端并重试。") from None
        scoped = self.local_route if not scope else f"http://agent-monitor.{scope}:{parsed.password}@127.0.0.1:{parsed.port}"
        after = network_policy.observations(scoped)
        result = client_network.confirmation(resolution)
        if origins is not None and (result.get("strict_origins") is not True or set(result["routes"]) != set(targets)):
            raise client_network.NetworkError("设备代理未确认所选服务的完整目标集合。")
        if before.get("generation") != result["generation"] or after.get("generation") != result["generation"]:
            raise client_network.NetworkError("观察期间设备网络已变化，请重新查看出口。")
        if self.recovery_debug and "recovery_generation" in result:
            if any(point.get("recovery_generation") != result["recovery_generation"] for point in (before, after)):
                raise client_network.NetworkError("观察期间无法核实设备的恢复网络确认。")
        else:
            result.pop("recovery_generation", None)
        return dict(result, events=after.get("events", []))

    def forward(self, task):
        upstream = tunnel = None
        try:
            if self.owner_check is not None:
                self.owner_check()
            if task.get("type") == "quota-recovery-device-v1":
                from agent_monitor.quota import device_recovery
                try:
                    answer = {"value": device_recovery.execute(self, task.get("quota"))}
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError, client_network.NetworkError):
                    answer = {"refused": True}
                self.request("observed", {"channel": task["channel"], "observation": answer})
                return
            if task.get("type") == "browser_callback":
                result = self.browser_callbacks.command(task.get("callback"), self.registration["id"])
                self.request("observed", {"channel": task["channel"], "observation": result})
                return
            if task.get("type") == "configuration":
                facts = network_policy.observations(self.local_route)
                reading = {key: facts.get(key) for key in ("generation", "generation_age_seconds")}
                self.request("observed", {"channel": task["channel"], "observation": reading})
                return
            if task.get("type") == "observe":
                scope = task.get("scope")
                if scope is not None and not re.fullmatch(r"[a-f0-9]{32}", scope):
                    raise ValueError()
                try:
                    options = {"origins": task["origins"]} if "origins" in task else {}
                    observation = self.observe(scope, **options)
                except client_network.NetworkError:
                    observation = None
                self.request("observed", {"channel": task["channel"], "observation": observation})
                return
            target, scope = task["target"], task.get("scope")
            client_network.authority(target)
            if not isinstance(task.get("channel"), str) or not re.fullmatch(r"[a-f0-9]{32}", task["channel"]):
                raise ValueError()
            if scope is not None and not re.fullmatch(r"[a-f0-9]{32}", scope):
                raise ValueError()
            try:
                upstream = connect_via(self.local_route, target, scope=scope, confirmation=task.get("confirmation"))
            finally:
                parsed = urlsplit(self.local_route)
                scoped = self.local_route if not scope else f"http://agent-monitor.{scope}:{parsed.password}@127.0.0.1:{parsed.port}"
                report = {"scope": scope, "facts": network_policy.observations(scoped)}
                # Diagnostics are a bounded recent tail, never a prerequisite
                # for the TLS channel. A slow report cannot delay its bytes.
                with self.guard:
                    if self.reports.full():
                        with contextlib.suppress(queue.Empty):
                            self.reports.get_nowait()
                    self.reports.put_nowait(report)
            host = self.address.hostname
            port = self.address.port or (443 if self.address.scheme == "https" else 80)
            target_hub = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            tunnel = (self.hub_forward.connect() if self.hub_forward else
                      connect_via(self.local_route, target_hub, scheme=self.address.scheme))
            if self.address.scheme == "https":
                tunnel = ssl.create_default_context().wrap_socket(tunnel, server_hostname=host)
            headers = {"Host": self.address.netloc, **self.headers(), "X-Channel-ID": task["channel"]}
            wire = "CONNECT /api/client-network/channel HTTP/1.1\r\n"
            wire += "".join(f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n"
            tunnel.sendall(wire.encode())
            response_header(tunnel)
            with self.guard:
                self.sockets.update((upstream, tunnel))
            client_network.relay(upstream, tunnel, self.stopped)
        except (OSError, ValueError, KeyError, client_network.NetworkError):
            # No business replay; the originating client sees a closed tunnel.
            with contextlib.suppress(client_network.NetworkError):
                self.request("failed", {"channel": task.get("channel")})
        finally:
            with self.guard:
                for sock in (upstream, tunnel):
                    if sock:
                        self.sockets.discard(sock)
                        client_network.close_socket(sock)
                self.workers.discard(threading.current_thread())

    def report_loop(self):
        while not self.stopped.is_set():
            try:
                report = self.reports.get(timeout=.5)
            except queue.Empty:
                continue
            with contextlib.suppress(client_network.NetworkError):
                self.request("report", report)

    def poll(self):
        threading.Thread(target=self.report_loop, daemon=True).start()
        next_report = 0
        while not self.stopped.is_set():
            if self.quota_machine and time.monotonic() >= next_report:
                from agent_monitor.quota import device_recovery
                next_report = time.monotonic() + device_recovery.REPORT_INTERVAL
                if device_recovery.enrolled_local(self.quota_fingerprint) == self.quota_machine:
                    try:
                        stage = "report_read_failed"
                        report = device_recovery.local_report()
                        stage = "report_send_failed"
                        self.request("quota-status", report)
                        self.quota_report_state = "reported"
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, client_network.NetworkError):
                        # Existing pairing work continues; stale quota reports expire at the Hub.
                        self.quota_report_state = stage
                else:
                    self.quota_report_state = "local_enrollment_changed"
            task = self.request("next")
            if self.stopped.is_set():
                return
            if not task:
                continue
            with self.guard:
                if len(self.workers) >= 16:
                    raise client_network.NetworkError("设备转发连接已满，已停止接收；请等待操作结束后重新连接。")
                thread = threading.Thread(target=self.forward, args=(task,), daemon=True)
                self.workers.add(thread)
                thread.start()

    def revoke(self):
        self.stopped.set()
        self.browser_callbacks.close()
        with self.guard:
            for sock in self.sockets:
                client_network.close_socket(sock)

    def close(self):
        self.revoke()
        self.close_transport()

    def close_transport(self):
        with self.guard:
            if self.closing:
                return
            self.closing = True
        with contextlib.suppress(Exception):
            if self.registration:
                self.request("close")
        if self.hub_forward:
            self.hub_forward.close()


class _LocalAccountTransport:
    """Control/channel traffic only to the verified dashboard's literal loopback.

    Provider sockets still belong to ConnectorRoute and the product bridge.
    This transport never delegates loopback control traffic to a system proxy.
    """
    def __init__(self, port, validate):
        self.port, self.validate = port, validate
        self.guard = threading.Lock()
        self.sockets = set()
        self.closed = False

    def connect(self):
        self.validate()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=8)
        with self.guard:
            if self.closed:
                sock.close()
                raise client_network.NetworkError("本机账号连接已结束。")
            self.sockets = {item for item in self.sockets if item.fileno() >= 0}
            self.sockets.add(sock)
        return sock

    def request(self, action, data, headers):
        self.validate(closing=action == "close")
        connection = http.client.HTTPConnection("127.0.0.1", self.port,
            timeout=client_network.POLL_SECONDS + 5)
        sock = None
        try:
            connection.connect()
            sock = connection.sock
            with self.guard:
                if self.closed:
                    raise client_network.NetworkError("本机账号连接已结束。")
                self.sockets = {item for item in self.sockets if item.fileno() >= 0}
                self.sockets.add(sock)
            connection.request("POST", "/api/client-network/" + action,
                               json.dumps(data or {}), {**headers, "Content-Type": "application/json"})
            response = connection.getresponse()
            body = response.read(65537)
            if response.status != 200 or len(body) > 65536:
                raise client_network.NetworkError("本机账号服务拒绝了连接，请重新连接。")
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError("invalid local account reply")
            if action not in ("close", "register"):
                self.validate()
            return value
        finally:
            with self.guard:
                self.sockets.discard(sock)
            connection.close()

    def close(self):
        with self.guard:
            self.closed = True
            for sock in self.sockets:
                client_network.close_socket(sock)
            self.sockets.clear()


class Connector(ConnectorRoute):
    # Kept separate from the ordinary route: its previously issued browser and
    # control capabilities must never gain authenticated device privileges.
    protected_peer = None

    def __init__(self, server, label, local_route, pair_port=39002, state_file=None, *, recovery_debug=False,
                 recovery_debug_configured=False):
        super().__init__(server, label, local_route, recovery_debug=recovery_debug)
        self.state_file = state_file
        self.deployment_signature = connector_signature(
            BOOT_DEPLOYMENT_SIGNATURE, self.server, state_file, recovery_debug_configured)
        self.instance_id = uuid.uuid4().hex
        self.process_report_lock = threading.Lock()
        from agent_monitor.network.process_probe import ProbeCache
        self.process_probe_cache = ProbeCache()
        self.process_probe_tickets = {}
        self.recovery_stage = "not_enrolled"
        self.recovery_failure = None
        self.recovery_thread = None
        self.retry_peer = None
        self.local_account_lock = threading.Lock()
        self.local_account_peer = None
        self.local_account_thread = None
        try:
            self.pair_server = ThreadingHTTPServer(("127.0.0.1", pair_port), self.pair_handler())
        except OSError as exc:
            exc.failure = {"stage": "pair_listen", "error_type": type(exc).__name__, "errno": exc.errno}
            raise
        try:
            target = browser_callback_transport.configured_ssh_target(self.server)
            if not self.register_device(self, target):
                self.registration = self.request("register", self.registration_data(target))
        except BaseException:
            if self.hub_forward:
                self.hub_forward.close()
            self.pair_server.server_close()
            raise

    def registration_data(self, ssh_target):
        return {"label": self.label, "capabilities": [
            client_network.OBSERVATION_CAPABILITY, client_network.CONFIGURATION_CAPABILITY,
            client_network.ORIGIN_CAPABILITY,
            *([client_network.BROWSER_CALLBACK_CAPABILITY] if ssh_target else []),
            *([client_network.RECOVERY_DEBUG_CAPABILITY] if self.recovery_debug else [])]}

    def register_device(self, peer, ssh_target):
        from agent_monitor.quota import device_recovery
        direct_secure = self.address.scheme == "https" or self.address.hostname in ("localhost", "127.0.0.1", "::1")
        try:
            device_key = recovery_device_key(self.server, self.state_file)
        except OSError as exc:
            if direct_secure:
                raise
            self.recovery_failed("device_key_unavailable", exc)
            return False
        if not device_key:
            self.recovery_stage = "not_enrolled"
            return False
        if not direct_secure and not ssh_target:
            self.recovery_stage = "ssh_not_configured"
            return False
        fingerprint = hashlib.sha256(device_key.encode()).hexdigest()
        machine = device_recovery.enrolled_local(fingerprint)
        data = self.registration_data(ssh_target)
        data["recovery_device_key"] = device_key
        if machine:
            data.update(quota_machine=machine, capabilities=[*data["capabilities"], device_recovery.CAPABILITY])
        stage = "ssh_unavailable"
        try:
            if not direct_secure:
                forward = browser_callback_transport.HubForward(ssh_target, self.address.port or 80)
                with peer.guard:
                    if peer.stopped.is_set():
                        forward.close()
                        return False
                    peer.hub_forward = forward
            stage = "registration_failed"
            peer.registration = peer.request("register", data)
        except (OSError, client_network.NetworkError) as exc:
            if direct_secure:
                raise
            if peer is self and peer.hub_forward:
                peer.hub_forward.close()
                peer.hub_forward = None
            self.recovery_failed(stage, exc)
            return False
        if machine and peer.registration.get("quota_machine") == machine:
            peer.quota_machine, peer.quota_fingerprint = machine, fingerprint
            peer.quota_report_state = self.recovery_stage = "awaiting_report"
        else:
            self.recovery_stage = "hub_enrollment_unconfirmed" if machine else "local_enrollment_unconfirmed"
        return True

    def recovery_failed(self, stage, exc):
        if self.stopped.is_set():
            return
        self.recovery_stage = stage
        failure = {"stage": stage}
        for key in ("http_status", "error_type"):
            if key in getattr(exc, "failure", {}):
                failure[key] = exc.failure[key]
        if isinstance(exc, OSError):
            failure["error_type"] = type(exc).__name__
            if exc.errno is not None:
                failure["errno"] = exc.errno
        if not self.recovery_failure or failure != self.recovery_failure["detail"]:
            self.recovery_failure = {"detail": failure, "observed_at": time.time()}
            if self.registration:
                self.record_connection()

    def record_connection(self):
        from agent_monitor.runtime.connector_service import record
        record(self.state_file, "connected", server=self.server, instance_id=self.instance_id,
               recovery_failure=self.recovery_failure)

    def pairing_route(self):
        peer = self.protected_peer
        return peer if peer and not peer.stopped.is_set() else self

    def recovery_status(self):
        return {"state": self.pairing_route().quota_report_state or self.recovery_stage,
                "last_failure": self.recovery_failure}

    def retry_protected_route(self):
        delay = RECOVERY_RETRY_SECONDS
        while not self.stopped.wait(delay):
            peer = ConnectorRoute(self.server, self.label, self.local_route, recovery_debug=self.recovery_debug)
            self.retry_peer = peer
            try:
                if self.stopped.is_set():
                    return
                target = browser_callback_transport.configured_ssh_target(self.server)
                if self.register_device(peer, target):
                    self.protected_peer = peer
                    if self.stopped.is_set():
                        return
                    delay = RECOVERY_RETRY_SECONDS
                    peer.poll()
                elif self.recovery_stage == "not_enrolled":
                    return
                else:
                    delay = min(2 * delay, MAX_RECOVERY_RETRY_SECONDS)
            except (OSError, client_network.NetworkError) as exc:
                self.recovery_failed("control_lost", exc)
            finally:
                self.protected_peer = None
                peer.close()
                self.retry_peer = None

    def run(self):
        threading.Thread(target=self.pair_server.serve_forever, daemon=True).start()
        self.record_connection()
        if self.recovery_stage in ("ssh_unavailable", "registration_failed", "ssh_not_configured", "device_key_unavailable"):
            self.recovery_thread = threading.Thread(target=self.retry_protected_route, daemon=True)
            self.recovery_thread.start()
        print(f"设备网络已连接到 {self.server}。可回到账号页面点击「开始新一轮」，页面会自动准备连接。", flush=True)
        print("批次发送及其出口预览使用本机网络。前台模式需保持命令运行。", flush=True)
        try:
            self.poll()
        finally:
            self.close()

    def close(self):
        self.revoke()
        with self.local_account_lock:
            local_peer, local_thread = self.local_account_peer, self.local_account_thread
            self.local_account_peer = self.local_account_thread = None
        if local_peer:
            local_peer.close()
        if local_thread and local_thread is not threading.current_thread():
            local_thread.join(client_network.POLL_SECONDS + 6)
        peer = self.retry_peer
        if peer:
            peer.close()
        self.close_transport()
        self.pair_server.shutdown()
        self.pair_server.server_close()
        if self.recovery_thread:
            self.recovery_thread.join()

    def pair_handler(self):
        connector = self

        class Pair(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                expected = 'http://127.0.0.1:' + str(self.server.server_port)
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if (self.path != '/process-network-probe' or self.headers.get('Host') != expected[7:]
                            or self.headers.get('Origin') != expected or self.headers.get('Content-Type') != 'application/json'
                            or not 0 < length <= 1024 or connector.stopped.is_set() or not connector.registration):
                        raise ValueError()
                    data = json.loads(self.rfile.read(length))
                    with connector.guard:
                        ticket = connector.process_probe_tickets.pop(data.get('ticket'), None)
                    if not ticket or time.monotonic() > ticket[0]: raise ValueError()
                except (ValueError, TypeError, AttributeError):
                    self.send_error(403); return
                if not connector.process_report_lock.acquire(blocking=False):
                    result = {'error': '本机已有采集正在执行，请稍候重试。'}
                else:
                    try:
                        result = {'probe': connector.process_probe_cache.read(ticket[1], ticket[2], ticket[3])}
                    finally:
                        connector.process_report_lock.release()
                body = json.dumps(result).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers(); self.wfile.write(body)

            def do_GET(self):
                expected_host = "127.0.0.1:" + str(self.server.server_port)
                if self.path == "/health" and self.headers.get("Host") == expected_host:
                    body = json.dumps({"service": "com.agent-monitor.connector",
                        "source_root": str(PROJECT_ROOT), "pid": os.getpid(),
                        "deployment_signature": connector.deployment_signature,
                        "recovery_debug": connector.recovery_debug,
                        "browser_recovery_device_registered": bool(connector.pairing_route().registration.get("recovery_device_registered")),
                        "quota_recovery": connector.recovery_status(),
                        "server": connector.server, "label": connector.label,
                        "instance_id": connector.instance_id,
                        "connected": bool(connector.registration and not connector.stopped.is_set()
                            and time.monotonic() - connector.last_contact < client_network.LEASE_SECONDS)}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                query = parse_qs(urlsplit(self.path).query)
                origin, nonce = query.get("origin", [""])[0], query.get("nonce", [""])[0]
                action = urlsplit(self.path).path
                account_owner = query.get("account_owner", [""])
                if (action not in ("/pair", "/process-network", "/process-network-probe") or self.headers.get("Host") != expected_host
                        or not re.fullmatch(r"[a-f0-9]{32}", nonce)
                        or len(query.get("origin", [])) != 1 or len(query.get("nonce", [])) != 1
                        or account_owner not in ([""], ["local"])
                        or (account_owner == ["local"] and action != "/pair")
                        or connector.stopped.is_set() or not connector.registration):
                    self.send_error(403)
                    return
                if origin != connector.server and (action != '/pair' or not connector.local_pair_origin(origin)):
                    self.send_error(403)
                    return
                # Exact configured origin; a hostile website cannot redirect the
                # capability to itself. Credentials never enter query parameters.
                if action == '/process-network-probe':
                    pid, instance = query.get('pid', [''])[0], query.get('instance', [''])[0]
                    kind = query.get('kind', ['provider'])[0]
                    if kind not in ('provider', 'third_party'):
                        self.send_error(400); return
                    if not pid.isascii() or not pid.isdecimal() or len(pid) > 10 or not re.fullmatch(r'[0-9]+:[0-9.]+', instance) or len(instance) > 80:
                        self.send_error(400); return
                    ticket = uuid.uuid4().hex
                    with connector.guard:
                        connector.process_probe_tickets = {key: value for key, value in connector.process_probe_tickets.items() if value[0] > time.monotonic()}
                        if len(connector.process_probe_tickets) >= 32:
                            self.send_error(429); return
                        connector.process_probe_tickets[ticket] = (time.monotonic() + 30, int(pid), instance, kind)
                    # GET cannot trigger an upstream request. The configured Hub
                    # opener must acknowledge this exact popup before same-origin
                    # POST can redeem its one-use ticket. A query-string origin
                    # alone is not authorization to perform an external probe.
                    config = json.dumps({'origin': connector.server, 'nonce': nonce, 'ticket': ticket}).replace('<', '\\u003c')
                    body = ('''<!doctype html><meta charset=utf-8><title>本机代理诊断</title><p>等待发起页面确认；仅探测固定目标，不发送账号认证。</p><script>
const c=''' + config + ''';
window.addEventListener('message',async function ack(e){
 if(e.source!==window.opener||e.origin!==c.origin||e.data?.type!=='agent-monitor-probe-ack'||e.data?.nonce!==c.nonce)return;
 window.removeEventListener('message',ack);
 let result;try{const r=await fetch('/process-network-probe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket:c.ticket})});if(!r.ok)throw Error();result=await r.json()}catch{result={error:'本机探测未完成，请重新读取进程后重试。'}}
 window.opener.postMessage({type:'agent-monitor-process-network-probe',nonce:c.nonce,...result},c.origin);window.close();
});
window.opener?.postMessage({type:'agent-monitor-probe-ready',nonce:c.nonce},c.origin);
</script>''').encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Referrer-Policy', 'no-referrer')
                    self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
                    self.end_headers(); self.wfile.write(body); return
                message = {"type": "agent-monitor-network", "nonce": nonce,
                           "connection": connector.pairing_route().registration["connection"]}
                if account_owner == ["local"]:
                    try:
                        message["connection"] = connector.local_account_connection(origin)
                    except (client_network.NetworkError, OSError, ValueError, http.client.HTTPException):
                        self.send_error(403)
                        return
                if action == "/process-network":
                    message = {"type": "agent-monitor-process-network", "nonce": nonce}
                    if not connector.process_report_lock.acquire(blocking=False):
                        message['error'] = '本机已有采集正在执行，请稍候重新检测。'
                    else:
                        try:
                            from agent_monitor.network.process_network import read_report
                            message['report'] = read_report()
                        finally:
                            connector.process_report_lock.release()
                payload = json.dumps(message).replace("<", "\\u003c")
                target = json.dumps(origin).replace("<", "\\u003c")
                body = ("<!doctype html><meta charset=utf-8><title>连接本机网络</title>"
                        "<p>正在将本机网络信息交回发起页面。完成后可关闭此窗口。</p>"
                        f"<script>if(window.opener){{window.opener.postMessage({payload},{target});window.close();}}</script>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)
        return Pair

    def local_account_connection(self, origin):
        """Create a separate, revocable route for the verified local owner only."""
        owner = self.local_pair_identity(origin)
        generation = network_policy.observations(self.local_route).get("generation")
        if owner is None or type(generation) is not int or self.stopped.is_set():
            raise client_network.NetworkError("未能核实本机账号服务或网络代际。")

        def validate(*, closing=False):
            if self.local_pair_identity(origin) != owner:
                raise client_network.NetworkError("本机账号服务已改变，请重新连接。")
            if not closing and (self.stopped.is_set()
                    or network_policy.observations(self.local_route).get("generation") != generation):
                raise client_network.NetworkError("本机网络已改变，请重新连接。")

        with self.local_account_lock:
            previous, previous_thread = self.local_account_peer, self.local_account_thread
            binding = (origin, owner, generation)
            if (previous and not previous.stopped.is_set() and previous_thread and previous_thread.is_alive()
                    and getattr(previous, "local_owner_binding", None) == binding):
                validate()
                return dict(previous.registration["connection"])
            if previous:
                previous.close()
            if previous_thread:
                previous_thread.join(client_network.POLL_SECONDS + 6)
                if previous_thread.is_alive():
                    raise client_network.NetworkError("原本机连接尚未退出，请稍候重新连接。")
            peer = ConnectorRoute(origin, self.label, self.local_route)
            peer.local_owner_binding = binding
            peer.owner_check = validate
            peer.hub_forward = _LocalAccountTransport(urlsplit(origin).port, validate)
            try:
                peer.registration = peer.request("register", {"label": self.label, "account_owner": "local",
                    "owner_origin": origin, "capabilities": [client_network.OBSERVATION_CAPABILITY,
                        client_network.CONFIGURATION_CAPABILITY, client_network.ORIGIN_CAPABILITY,
                        client_network.LOCAL_ACCOUNT_CAPABILITY]})
                validate()
            except BaseException:
                peer.close()
                raise

            def poll():
                try:
                    peer.poll()
                except (client_network.NetworkError, OSError, ValueError, http.client.HTTPException):
                    pass
                finally:
                    peer.close()

            worker = threading.Thread(target=poll, daemon=True)
            self.local_account_peer, self.local_account_thread = peer, worker
            worker.start()
            return dict(peer.registration["connection"])

    def local_pair_origin(self, origin):
        return self.local_pair_identity(origin) is not None

    def local_pair_identity(self, origin):
        """Only the live dashboard recorded by this installation is an alias.

        A caller-controlled loopback server's runtime JSON is not an identity
        proof. First bind to our saved port and owned process, then verify the
        dashboard still routes accounts to this connector's configured server.
        """
        from agent_monitor.runtime import process_identity
        state = PROJECT_ROOT / 'state'
        try:
            port = int((state / 'port').read_text().strip())
            if not 0 < port < 65536 or origin != f'http://127.0.0.1:{port}':
                return None
            owned = process_identity.read_owned(state, PROJECT_ROOT)
            if owned is None:
                return None

            def read(path):
                # Fixed literal loopback only; no environment proxy or redirects.
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                try:
                    connection.request('GET', path)
                    response = connection.getresponse()
                    data = response.read(16385)
                    if response.status != 200 or len(data) > 16384:
                        raise ValueError('local_dashboard_unavailable')
                    value = json.loads(data)
                    if not isinstance(value, dict):
                        raise ValueError('local_dashboard_invalid')
                    return value
                finally:
                    connection.close()

            health = read('/api/health?asset_watch=1')
            context = read('/api/runtime-context')
            valid = (health.get('pid') == owned[0] and health.get('source_root') == str(PROJECT_ROOT)
                    and context.get('local_network') is True
                    and context.get('statistics_source') == 'hub'
                    and context.get('hub_url') == self.server
                    and process_identity.read_owned(state, PROJECT_ROOT) == owned)
            return owned if valid else None
        except (OSError, ValueError, http.client.HTTPException, process_identity.IdentityUnknown):
            return None


def main():
    if len(sys.argv) > 1 and sys.argv[1] in {"install", "status", "stop", "restart", "browser-recovery-device"}:
        from agent_monitor.runtime.connector_service import main as service_main
        return service_main(sys.argv[1:])
    parser = argparse.ArgumentParser(description="连接本机与账号服务，为账号批次提供本机系统代理。")
    parser.add_argument("--server", required=True, help="账号面板连接帮助中的服务地址，例如 http://monitor.local:39001")
    parser.add_argument("--state-file", help=argparse.SUPPRESS)
    parser.add_argument(RECOVERY_DEBUG_OPTION, action="store_true", help="本机手动恢复可保留经核实的日志状态通知。")
    args = parser.parse_args()
    from agent_monitor.runtime.connector_service import origin; from agent_monitor.runtime.connector_service import record
    try:
        args.server = origin(args.server)
    except ValueError:
        parser.error("--server 必须是服务的 http(s) 根地址，不含凭据、路径或查询参数")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    stage = "runtime_start"
    try:
        # This foreground process owns a local system resolver; never inherit a
        # server-side route accidentally from an invoking process.
        record(args.state_file, "starting", server=args.server)
        runtime = network_policy._Runtime(recovery_debug=args.allow_recovery_debug_notifications)
        try:
            stage = "register"
            connector = Connector(args.server, socket.gethostname(), runtime.endpoint, state_file=args.state_file,
                                  recovery_debug=runtime.recovery_debug,
                                  recovery_debug_configured=args.allow_recovery_debug_notifications)
            stage = "control_poll"
            connector.run()
        finally:
            runtime.close()
    except KeyboardInterrupt:
        record(args.state_file, "stopped", server=args.server)
        print("设备连接已关闭；后续批次不会切换到服务器出口。")
        return 0
    except (OSError, network_policy.NetworkPolicyError, client_network.NetworkError) as exc:
        failure = {"stage": stage, "error_type": type(exc).__name__}
        if isinstance(exc, OSError):
            failure["errno"] = exc.errno
        if isinstance(exc, network_policy.NetworkPolicyError):
            failure["kind"] = exc.kind
        failure.update(getattr(exc, "failure", {}))
        record(args.state_file, "failed", server=args.server, failure=failure)
        print("设备连接未能保持。请检查服务地址、系统代理及本机 39002 端口，再重新运行连接命令。账号请求不会自动重试。", file=sys.stderr)
        print("诊断：" + json.dumps(failure, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
