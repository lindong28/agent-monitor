"""Ephemeral browser-device routes. Provider TLS is relayed, never terminated.

The hub remains a trusted personal-network service. Control capabilities belong
to the connector; browser capabilities can only select an existing route.
"""
import atexit
import base64
import contextlib
import copy
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import queue
import re
import secrets
import select
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

# Transport setup must not impose a shorter cutoff than the existing 120s
# account send phase. Original RPC/probe deadlines remain authoritative.
CONNECT_SECONDS = 120
APPROVAL_TTL_SECONDS = 120
POLL_SECONDS = 15
CONTROL_SECONDS = CONNECT_SECONDS + POLL_SECONDS
LEASE_SECONDS = CONTROL_SECONDS + 5
OBSERVATION_CAPABILITY = "confirmed-route-v1"
ORIGIN_CAPABILITY = "confirmed-origins-v1"
LOCAL_ACCOUNT_CAPABILITY = "local-account-owner-v1"
CONFIGURATION_CAPABILITY = "configuration-age-v1"
BROWSER_CALLBACK_CAPABILITY = "codex-browser-callback-v1"
RECOVERY_DEBUG_CAPABILITY = "manual-recovery-debug-v1"
RECOVERY_ACTIONS = frozenset(("quota-recovery", "quota-auth-recovery", "quota-login-recovery"))
PREVIEW_ORIGINS = ("https://chatgpt.com", "https://auth.openai.com")


class NetworkError(Exception):
    def __init__(self, message, status=409, *, reason=None, retry_after_seconds=0):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


class ConfirmationChanged(NetworkError):
    """The owning connector positively rejected an unused route confirmation."""


def admission_refusal(step, request, error, *, reason=None):
    """Use only before dispatch. Preview probes never start an account action."""
    reason = reason or getattr(error, "reason", None) or getattr(error, "category", None)
    if reason not in {"route_changed", "observation_unavailable", "device_disconnected", "probe_cooldown",
                      "confirmation_invalid", "task_changed", "operation_busy", "source_unavailable",
                      "request_invalid", "worker_not_started"}:
        reason = "admission_refused"
    wait = getattr(error, "retry_after_seconds", 0)
    if type(wait) is not int or wait < 0:
        wait = 0
    # Use the same event and operation digests as verify_quota_updates.
    # Never log raw requests, capabilities, account identifiers or exceptions.
    def ref(field):
        value = request.get(field) if isinstance(request, dict) else None
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:12] if isinstance(value, str) and value else "-"
    logging.getLogger("agent-monitor").warning(
        "Account admission step=%s not_started reason=%s retry_after_seconds=%s machine=%s pause=%s operation=%s",
        step, reason, wait, ref("machine"), ref("pause_id"), ref("operation_id"))
    return {"ok": False, "started": False, "reason": reason, "retry_after_seconds": wait, "error": str(error)}


def validated_origins(values):
    """Validate an adapter-owned exact target set, never a browser URL input.

    The account adapter owns the vendor allowlist. This transport rejects IPs,
    local names, credentials, ports and URL suffixes before any resolution.
    """
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 16:
        raise NetworkError("服务目标尚未核实。")
    for origin in values:
        if not isinstance(origin, str) or len(origin) > 253:
            raise NetworkError("服务目标尚未核实。")
        try:
            parsed = urlsplit(origin)
        except ValueError:
            raise NetworkError("服务目标必须是已核实的 HTTPS 公共域名。") from None
        host = parsed.hostname or ""
        if (origin != "https://" + host or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
                or "." not in host or not host.rsplit(".", 1)[1].isalpha()
                or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in host.split("."))
                or host.endswith((".localhost", ".local", ".internal", ".localdomain"))):
            raise NetworkError("服务目标必须是已核实的 HTTPS 公共域名。")
    if len(set(values)) != len(values):
        raise NetworkError("服务目标集合无效。")
    return tuple(values)


def confirmation(value):
    """Only route continuity goes into the transport capability; never account data."""
    if not isinstance(value, dict):
        raise NetworkError("设备出口尚未确认，请重新查看出口。")
    generation, routes = value.get("generation"), value.get("routes")
    if (type(generation) is not int or generation < 0 or not isinstance(routes, dict)
            or (value.get("strict_origins") is not True and set(routes) != set(PREVIEW_ORIGINS))
            or any(not isinstance(key, str) or not key or len(key) > 512 for key in routes.values())):
        raise NetworkError("无法核实设备当前出口，请更新连接端并重新查看出口。")
    result = {"generation": generation, "routes": dict(routes)}
    if "strict_origins" in value:
        if value["strict_origins"] is not True or "recovery_action" in value or "recovery_generation" in value:
            raise NetworkError("服务目标确认范围无效。")
        validated_origins(list(routes))
        result["strict_origins"] = True
    if "recovery_generation" in value:
        epoch = value["recovery_generation"]
        if type(epoch) is not int or not 0 <= epoch < 2**53:
            raise NetworkError("无法核实设备的恢复网络确认。")
        result["recovery_generation"] = epoch
    if "recovery_action" in value:
        if (not isinstance(value["recovery_action"], str) or value["recovery_action"] not in RECOVERY_ACTIONS
                or "recovery_generation" not in result):
            raise NetworkError("设备的恢复网络确认范围无效。")
        result["recovery_action"] = value["recovery_action"]
    return result


def confirmation_current(expected, observed):
    current = confirmation(observed)
    axis = "recovery_generation" if "recovery_action" in expected else "generation"
    return (current.get(axis) == expected[axis] and current["routes"] == expected["routes"]
            and current.get("strict_origins") == expected.get("strict_origins"))


def preview_wait(cache, observed, now):
    """Only invalid evidence still in cooldown blocks another preview.

    When the connector cannot be observed, an earlier valid route is
    unknown, not disproved. Unbound probe results still have to wait.
    """
    if not isinstance(cache, dict):
        return 0  # Some confirmed child routes have no dashboard probe cache.
    blocked_until = now
    for origin in PREVIEW_ORIGINS:
        entry = cache.get(origin.removeprefix("https://"))
        if not entry or entry[0] <= now:
            continue
        if (len(entry) != 4 or entry[2] is None
                or observed and (entry[2] != observed["generation"]
                    or origin in observed["routes"] and entry[3] != observed["routes"][origin])):
            blocked_until = max(blocked_until, entry[0])
    return math.ceil(blocked_until - now)


def observe_preview(route, **options):
    try:
        observed = route.observe(**options)
        return confirmation(observed), observed
    except NetworkError as exc:
        if exc.reason:
            raise
        raise NetworkError(str(exc), exc.status, reason="observation_unavailable",
                           retry_after_seconds=preview_wait(getattr(route, "egress_cache", None), None, time.monotonic())) from exc


class ConfirmedRoute:
    """An operation's immutable route confirmation, independent of child scopes."""

    def __init__(self, route, preview, *, action=None):
        self._route = route
        self.id, self.label = route.id, route.label
        self._confirmation = confirmation(preview)
        # The callback ticket binds its own operation/phase in Route.consume.
        # On the wire it continues that same user's manual login, preserving
        # only the connector's separately enabled manual-recovery policy.
        if action == "quota-browser-callback":
            action = "quota-login-recovery"
        self._confirmation.pop("recovery_action", None)
        if (action in RECOVERY_ACTIONS and RECOVERY_DEBUG_CAPABILITY in route.capabilities
                and "recovery_generation" in self._confirmation):
            self._confirmation["recovery_action"] = action
        else:
            self._confirmation.pop("recovery_generation", None)
        self.post_send_reread = preview.get("post_send_reread") is True
        self.approval_context = copy.deepcopy({key: preview[key] for key in
            ("generation", "routes", "strict_origins", "probe_routes", "targets", "checked_host", "observed_at") if key in preview})
        payload = base64.urlsafe_b64encode(json.dumps(self._confirmation, separators=(",", ":")).encode()).decode().rstrip("=")
        signature = hmac.new(route.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        self._password = "confirmed." + payload + "." + signature

    def require(self):
        self._route.require()

    def restricted(self, origins):
        """Issue a child capability with a subset of the original pinned routes."""
        selected = validated_origins(origins)
        routes = self._confirmation["routes"]
        if not self._confirmation.get("strict_origins") or not set(selected) <= routes.keys():
            raise NetworkError("本次操作超出已确认的服务目标。请重新查看出口。")
        return ConfirmedRoute(self._route, {**self._confirmation,
                              "routes": {key: routes[key] for key in selected}})

    def check_before_start(self):
        """Local admission only; callers run this before creating any RPC peer."""
        options = {"origins": tuple(self._confirmation["routes"])} if self._confirmation.get("strict_origins") else {}
        observed, _ = observe_preview(self._route, deadline=time.monotonic() + 2, **options)
        if not confirmation_current(self._confirmation, observed):
            raise ConfirmationChanged("设备网络已变化，出口确认已失效。本次未启动上游请求，请重新预览并确认。",
                                      reason="route_changed", retry_after_seconds=preview_wait(
                                          getattr(self._route, "egress_cache", None), observed, time.monotonic()))

    def _child_scope(self, child_route):
        address = urlsplit(child_route)
        if (address.hostname != "127.0.0.1" or address.port != self._route.server.server_port
                or not re.fullmatch(r"agent-monitor\.[a-f0-9]{32}", address.username or "")
                or not secrets.compare_digest(address.password or "", self._password)):
            raise NetworkError("无法核实原子进程使用的设备连接")
        return address.username.partition(".")[2]

    def failure_observations(self, child_route, *, deadline):
        from agent_monitor import diagnostics
        scope = self._child_scope(child_route)
        options = {"origins": tuple(self._confirmation["routes"])} if self._confirmation.get("strict_origins") else {}
        observed = self._route.observe(scope, deadline=deadline, **options)
        facts = diagnostics.safe_network({"coverage": "recent_connections_only", "events": observed["events"]})
        facts["generation"] = observed["generation"]
        for event in facts["events"]:
            event["scope"] = scope
        return facts

    def check_reread_route(self, child_route, deadline, cancelled):
        self._child_scope(child_route)
        options = {"origins": tuple(self._confirmation["routes"])} if self._confirmation.get("strict_origins") else {}
        observed = self._route.observe(deadline=deadline, cancelled=cancelled, **options)
        if not confirmation_current(self._confirmation, observed):
            raise NetworkError("设备网络配置或目标域名的代理路径已变化")

    @property
    def endpoint(self):
        self.require()
        return f"http://agent-monitor:{self._password}@127.0.0.1:{self._route.server.server_port}"


def _approval_selection(action, values):
    """Recovery binds an ordered target. Batch and settings selections are sets."""
    if action in RECOVERY_ACTIONS:
        if not isinstance(values, (list, tuple)):
            raise NetworkError("请重新核对原账号的恢复范围。", 400)
        return tuple(values)
    return frozenset(values)


class ApprovalStore:
    """Short-lived, single-use approvals for actions using the local bridge."""

    def __init__(self):
        self._lock = threading.RLock()
        self._receipts = {}

    def issue(self, action, scope, expected, *, context=None):
        if not isinstance(action, str) or not action or not isinstance(scope, (list, tuple, set)):
            raise NetworkError("出口确认范围无效。", 400)
        selected = _approval_selection(action, scope)
        if not selected or any(not isinstance(item, str) or not item or len(item) > 256 for item in selected):
            raise NetworkError("出口确认范围无效。", 400)
        with self._lock:
            now = time.monotonic()
            self._receipts = {key: value for key, value in self._receipts.items() if value[0] > now}
            if len(self._receipts) >= 64:
                raise NetworkError("待确认的预览过多，请关闭旧窗口后稍候再试。", 429)
            token = secrets.token_urlsafe(32)
            self._receipts[token] = (now + APPROVAL_TTL_SECONDS, action, selected, expected, context)
            return token

    def consume(self, token, action, scope, expected):
        with self._lock:
            receipt = self._receipts.pop(token, None) if isinstance(token, str) else None
            if not receipt or receipt[0] <= time.monotonic() or receipt[1:4] != (action, _approval_selection(action, scope), expected):
                raise NetworkError("出口确认已失效或与本次操作不符，请重新查看出口并确认。", reason="confirmation_invalid")
            return receipt[4]


def authority(value):
    """Validate CONNECT syntax, preserving the existing target/port range."""
    if not isinstance(value, str) or len(value) > 512 or re.search(r"[\s/@?#]", value):
        raise NetworkError("连接目标格式无效。", 400)
    try:
        parsed = urlsplit("//" + value)
        if not parsed.hostname or not parsed.port or parsed.username:
            raise ValueError()
        host = parsed.hostname.encode("idna").decode("ascii")
        if not re.fullmatch(r"[a-zA-Z0-9.:%_-]+", host):
            raise ValueError()
        return host, parsed.port
    except (ValueError, UnicodeError):
        raise NetworkError("连接目标格式无效。", 400) from None


def close_socket(sock):
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


def relay(left, right, stopped):
    """Bounded buffers/backpressure; EOF or route closure ends this tunnel."""
    sockets = (left, right)
    pending = {left: bytearray(), right: bytearray()}
    readers = set(sockets)
    half_closed = set()
    for sock in sockets:
        sock.setblocking(False)
    while not stopped.is_set() and (readers or any(pending.values())):
        for source, destination in ((left, right), (right, left)):
            if source not in readers and not pending[destination] and destination not in half_closed:
                with contextlib.suppress(OSError):
                    destination.shutdown(socket.SHUT_WR)
                half_closed.add(destination)
        eligible = [sock for sock in readers if len(pending[sockets[1 - sockets.index(sock)]]) < 65536]
        buffered = [sock for sock in eligible if isinstance(sock, ssl.SSLSocket) and sock.pending()]
        readable, writable, _ = select.select(
            eligible, [sock for sock in sockets if pending[sock]], [], 0 if buffered else .5)
        for sock in writable:
            try:
                sent = sock.send(pending[sock])
            except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                continue
            if not sent:
                return
            del pending[sock][:sent]
        for sock in set(readable + buffered):
            try:
                data = sock.recv(16384)
            except (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                continue
            if not data:
                readers.discard(sock)
                continue
            pending[sockets[1 - sockets.index(sock)]].extend(data)


class Pending:
    def __init__(self, target, scope, *, kind="connect", confirmed=None, origins=None):
        self.id = secrets.token_hex(16)
        self.target, self.scope = target, scope
        self.ready, self.done = threading.Event(), threading.Event()
        self.socket = None
        self.kind, self.confirmation = kind, confirmed
        self.origins = origins
        self.observation = None
        self.error = None


class Route:
    def __init__(self, label, capabilities=()):
        self.id = secrets.token_hex(16)
        self.label = label
        self.control, self.browser, self.secret = (secrets.token_urlsafe(32) for _ in range(3))
        self.stopped = threading.Event()
        self.guard = threading.RLock()
        self.last_seen = time.monotonic()
        self.pending = {}
        self.queue = queue.Queue(maxsize=16)
        self.callback_sequence = 0
        self.callback_revocations = {}
        self.sockets = set()
        self.receipts = {}
        self.egress_cache, self.egress_lock = {}, threading.Lock()
        self.capabilities = set(capabilities)
        self.preview_context = None
        self.account_owner_origin = None
        self.quota_machine = None
        self.quota_report = None
        self.facts = {"policy": "chromium-system", "coverage": "unavailable", "events": []}
        route = self

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def scope(self):
                try:
                    value = self.headers.get("Proxy-Authorization", "")
                    if not value.startswith("Basic "):
                        raise ValueError()
                    name, password = base64.b64decode(value[6:], validate=True).decode().split(":", 1)
                    if not re.fullmatch(r"agent-monitor(?:\.[a-f0-9]{32})?", name):
                        raise ValueError()
                    self.confirmation = route.authenticate(password)
                    return name.partition(".")[2] or None
                except (ValueError, UnicodeError):
                    raise NetworkError("代理连接未授权。", 407) from None

            def do_GET(self):
                try:
                    scope = self.scope()
                    if self.path != "/status":
                        raise NetworkError("未找到接口。", 404)
                    facts = dict(route.facts)
                    facts["events"] = [e for e in facts.get("events", []) if not scope or e.get("scope") == scope]
                    body = json.dumps(facts).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except NetworkError as exc:
                    self.send_error(exc.status)

            def do_CONNECT(self):
                item = None
                try:
                    scope = self.scope()
                    authority(self.path)
                    item = route.enqueue(self.path, scope, self.connection, confirmed=self.confirmation)
                    deadline = time.monotonic() + CONNECT_SECONDS
                    while not item.ready.wait(.2) and time.monotonic() < deadline:
                        route.require()
                        if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                            return
                    if not item.socket:
                        raise NetworkError(item.error or "浏览器设备未能建立连接。", 502)
                    route.require()
                    self.send_response(200, "Connection Established")
                    self.end_headers()
                    self.wfile.flush()
                    relay(self.connection, item.socket, route.stopped)
                except NetworkError as exc:
                    if item is None or not item.socket:
                        with contextlib.suppress(OSError):
                            self.send_error(exc.status)
                except (OSError, ValueError):
                    pass
                finally:
                    if item:
                        route.finish(item, self.connection)
                    self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def endpoint(self):
        self.require()
        return f"http://agent-monitor:{self.secret}@127.0.0.1:{self.server.server_port}"

    def require(self):
        if self.stopped.is_set() or time.monotonic() - self.last_seen > LEASE_SECONDS:
            raise NetworkError("浏览器所在设备的连接已断开。请在该设备运行连接命令并重新配对；不会改用服务器出口。",
                               reason="device_disconnected")

    def authenticate(self, password):
        if secrets.compare_digest(password, self.secret):
            return None
        try:
            prefix, payload, signature = password.split(".")
            expected = hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
            if prefix != "confirmed" or len(payload) > 4096 or not secrets.compare_digest(signature, expected):
                raise ValueError()
            return confirmation(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))
        except (ValueError, UnicodeError, NetworkError):
            raise ValueError("invalid proxy capability") from None

    def enqueue(self, target, scope, sock=None, *, kind="connect", confirmed=None, origins=None):
        with self.guard:
            self.require()
            if len(self.pending) >= 16:
                raise NetworkError("设备转发连接已满，请等待当前操作结束。", 503)
            item = Pending(target, scope, kind=kind, confirmed=confirmed, origins=origins)
            try:
                self.queue.put_nowait(item)
            except queue.Full:
                raise NetworkError("设备待连接请求已满，请稍候再试。", 503) from None
            self.pending[item.id] = item
            if sock:
                self.sockets.add(sock)
            return item

    def finish(self, item, sock):
        with self.guard:
            self.pending.pop(item.id, None)
            self.sockets.discard(sock)
            if item.socket:
                self.sockets.discard(item.socket)
                close_socket(item.socket)
            item.done.set()

    def observe(self, scope=None, *, deadline=None, cancelled=None, origins=None):
        """Ask the owning connector now; async report tails are not current evidence."""
        return self._observation("observe", scope, deadline, cancelled, origins=origins)

    def configuration(self):
        if CONFIGURATION_CAPABILITY not in self.capabilities:
            raise NetworkError("此连接端版本尚不支持读取网络配置记录。")
        return self._observation("configuration", None, time.monotonic() + 5, None)

    def _observation(self, kind, scope, deadline, cancelled, *, origins=None):
        self.require()
        if origins is not None:
            origins = validated_origins(origins)
            if ORIGIN_CAPABILITY not in self.capabilities:
                raise NetworkError("设备连接端尚不支持此服务的目标确认，请更新连接端。")
        if kind == "observe" and OBSERVATION_CAPABILITY not in self.capabilities:
            raise NetworkError("设备连接端版本不支持出口确认，请更新并重新连接；不会切换出口。")
        item = self.enqueue(None, scope, kind=kind, origins=origins)
        try:
            deadline = min(deadline if deadline is not None else float("inf"), time.monotonic() + CONNECT_SECONDS)
            while time.monotonic() < deadline:
                if cancelled is not None and cancelled.is_set():
                    raise NetworkError("操作已取消")
                if item.ready.wait(min(.2, max(0, deadline - time.monotonic()))):
                    break
                self.require()
            self.require()
            if not item.observation:
                raise NetworkError(item.error or "未能取得设备当前出口，请检查连接端后重新预览；不会切换出口。")
            return item.observation
        finally:
            self.finish(item, None)

    def callback_command(self, command):
        if BROWSER_CALLBACK_CAPABILITY not in self.capabilities:
            raise NetworkError("当前设备连接端不支持浏览器授权回程。")
        with self.guard:
            self.callback_sequence += 1
            message = dict(command, sequence=self.callback_sequence)
            if command["action"] == "close":
                # Revocation must survive saturation of the business queue and
                # loss of its first receipt. next() retries until acknowledged.
                self.require()
                item = next((pending for pending in self.callback_revocations.values()
                             if pending.confirmation["operation_id"] == command["operation_id"]
                             and pending.confirmation["gate_proof"] == command["gate_proof"]), None)
                if item is None:
                    item = Pending(None, None, kind="browser_callback", confirmed=message)
                    item.retry_after = 0
                    item.expires = time.monotonic() + 610
                    self.callback_revocations[item.id] = item
            else:
                item = self.enqueue(None, None, kind="browser_callback", confirmed=message)
        if command["action"] == "close":
            return "closed" if item.ready.wait(3) and item.observation == "closed" else "pending"
        try:
            if not item.ready.wait(20) or not item.observation:
                raise NetworkError("未能确认已配对设备的浏览器授权回程。")
            return item.observation
        finally:
            self.finish(item, None)

    def observed(self, channel, value):
        with self.guard:
            revoked = self.callback_revocations.get(channel)
            if revoked is not None:
                if value == "closed":
                    self.callback_revocations.pop(channel, None)
                    revoked.observation = "closed"
                    revoked.ready.set()
                return
            item = self.pending.get(channel)
            if item and item.kind == "quota-recovery-device-v1" and not item.done.is_set():
                if self.quota_machine and isinstance(value, dict):
                    item.observation = value
                item.ready.set()
                return
            if item and item.kind == "browser_callback" and not item.done.is_set():
                if isinstance(value, str) and value in {"ready", "busy", "unavailable", "identity", "closed"}:
                    item.observation = value
                item.ready.set()
                return
            if not item or item.kind not in {"observe", "configuration"} or item.done.is_set():
                raise NetworkError("设备观察请求已失效。", 410)
            if item.kind == "configuration":
                generation = value.get("generation") if isinstance(value, dict) else None
                if type(generation) is int and 0 <= generation <= 2**53 - 1:
                    age = value.get("generation_age_seconds")
                    item.observation = {"generation": generation, "generation_age_seconds":
                                        age if type(age) is int and 0 <= age <= 2**53 - 1 else None}
                else:
                    item.error = "未取得设备网络配置记录。"
                item.ready.set()
                return
            try:
                data = confirmation(value)
                origins = getattr(item, "origins", None)
                if origins is not None and (data.get("strict_origins") is not True or set(data["routes"]) != set(origins)):
                    raise NetworkError("设备未确认所选服务的完整目标集合。")
                if not isinstance(value.get("events"), list):
                    raise NetworkError("设备观察结果无效。")
                item.observation = dict(data, events=value["events"][-64:])
            except NetworkError:
                item.error = "无法核实设备当前出口，请更新连接端并重新预览；不会切换出口。"
            item.ready.set()

    def failed(self, channel):
        with self.guard:
            item = self.pending.get(channel)
            if item and not item.done.is_set():
                item.error = "设备未能使用已确认的网络建立连接，请重新查看出口；不会切换到其他出口。"
                item.ready.set()

    def next(self):
        self.require()
        self.last_seen = time.monotonic()
        deadline = time.monotonic() + POLL_SECONDS
        while not self.stopped.is_set() and time.monotonic() < deadline:
            with self.guard:
                now = time.monotonic()
                for channel, revoked in list(self.callback_revocations.items()):
                    if now >= revoked.expires:
                        self.callback_revocations.pop(channel)
                    elif now >= revoked.retry_after:
                        revoked.retry_after = now + 1
                        return {"type": revoked.kind, "channel": channel, "callback": revoked.confirmation}
            try:
                item = self.queue.get(timeout=.5)
            except queue.Empty:
                continue
            if not item.done.is_set():
                value = {"channel": item.id, "target": item.target, "scope": item.scope}
                if item.kind == "browser_callback":
                    return {"type": item.kind, "channel": item.id, "callback": item.confirmation}
                if item.kind == "quota-recovery-device-v1":
                    return {"type": item.kind, "channel": item.id, "quota": item.confirmation}
                if item.kind in {"observe", "configuration"}:
                    value["type"] = item.kind
                if getattr(item, "origins", None) is not None:
                    value["origins"] = item.origins
                if item.confirmation:
                    value["confirmation"] = item.confirmation
                return value
        return {}

    def attach(self, channel, handler):
        with self.guard:
            self.require()
            item = self.pending.get(channel)
            if not item or item.kind != "connect" or item.socket or item.done.is_set():
                raise NetworkError("连接请求已失效。", 410)
            handler.send_response(200, "Connection Established")
            handler.end_headers()
            handler.wfile.flush()
            item.socket = handler.connection
            self.sockets.add(item.socket)
            item.ready.set()
        while not item.done.wait(.5) and not self.stopped.is_set():
            pass
        handler.close_connection = True

    def issue(self, selected, expected, action="batch-start", preview=None):
        with self.guard:
            self.require()
            now = time.monotonic()
            self.receipts = {k: v for k, v in self.receipts.items() if v[0] > now}
            if len(self.receipts) >= 32:
                raise NetworkError("待确认的预览过多，请关闭旧窗口后稍候再试。", 429)
            token = secrets.token_urlsafe(32)
            preview = preview if preview is not None else self.preview_context
            if preview is not None:
                confirmation(preview)
            self.receipts[token] = (now + APPROVAL_TTL_SECONDS, action, _approval_selection(action, selected), expected, copy.deepcopy(preview))
            return token

    def consume(self, token, selected, expected, action="batch-start"):
        with self.guard:
            self.require()
            receipt = self.receipts.pop(token, None) if isinstance(token, str) else None
            if receipt and len(receipt) == 3:
                receipt = (receipt[0], "batch-start", receipt[1], receipt[2])
            if not receipt or receipt[0] <= time.monotonic() or receipt[1:4] != (action, _approval_selection(action, selected), expected):
                raise NetworkError("出口确认已失效或与本轮账号不符，请重新查看出口并确认。", reason="confirmation_invalid")
            preview = receipt[4] if len(receipt) > 4 else None
        if preview is None:
            return self
        confirmed = ConfirmedRoute(self, preview, action=action)
        options = {"origins": tuple(confirmed._confirmation["routes"])} if confirmed._confirmation.get("strict_origins") else {}
        observed, _ = observe_preview(self, **options)
        if not confirmation_current(confirmed._confirmation, observed):
            raise NetworkError("设备网络已变化，出口确认失效；请重新查看出口并确认。", reason="route_changed",
                               retry_after_seconds=preview_wait(self.egress_cache, observed, time.monotonic()))
        return confirmed

    def close(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        with self.guard:
            for sock in self.sockets:
                close_socket(sock)
            self.sockets.clear()
            for item in (*self.pending.values(), *self.callback_revocations.values()):
                item.ready.set()
                item.done.set()
            self.callback_revocations.clear()
            self.receipts.clear()
        self.server.shutdown()
        self.server.server_close()


class Hub:
    def __init__(self):
        self.routes = {}
        self.guard = threading.RLock()

    def register(self, label, capabilities=(), recovery_device_key=None):
        if not isinstance(label, str) or not label.strip() or len(label) > 80 or any(ord(c) < 32 for c in label):
            raise NetworkError("设备名称无效。", 400)
        if recovery_device_key is not None and (not isinstance(recovery_device_key, str)
                or not re.fullmatch("[a-f0-9]{64}", recovery_device_key)):
            raise NetworkError("设备登记标识无效。", 400)
        with self.guard:
            for key, route in list(self.routes.items()):
                if route.stopped.is_set() or time.monotonic() - route.last_seen > LEASE_SECONDS:
                    route.close()
                    del self.routes[key]
            if len(self.routes) >= 8:
                raise NetworkError("已连接设备过多，请先关闭不用的连接端。", 503)
            route = Route(label.strip(), capabilities)
            if recovery_device_key:
                route.recovery_device_fingerprint = hashlib.sha256(recovery_device_key.encode()).hexdigest()
            self.routes[route.id] = route
            # Ends when the route is closed or its heartbeat lease expires.
            threading.Thread(target=self._watch, args=(route,), daemon=True).start()
            return route

    def _watch(self, route):
        while not route.stopped.wait(1):
            if time.monotonic() - route.last_seen > LEASE_SECONDS:
                route.close()
                return

    def get(self, key, token, *, control=False):
        with self.guard:
            route = self.routes.get(key) if isinstance(key, str) else None
        secret = (route.control if control else route.browser) if route else ""
        if not secret or not isinstance(token, str) or not secrets.compare_digest(secret, token):
            raise NetworkError("尚未连接浏览器所在设备，请先连接本机网络。", 403)
        route.require()
        return route

    def browser_route(self, connection):
        route = self._browser_route(connection)
        if route.account_owner_origin is not None:
            raise NetworkError("此连接只允许本机账号操作，请重新连接所选服务。", 403)
        return route

    def local_browser_route(self, connection, origin):
        route = self._browser_route(connection)
        if not origin or route.account_owner_origin != origin:
            raise NetworkError("本机账号操作需要本机专属连接，请重新连接本机网络。", 403)
        return route

    def _browser_route(self, connection):
        if not isinstance(connection, dict):
            raise NetworkError("请先连接浏览器所在设备的网络。", 403)
        return self.get(connection.get("id"), connection.get("capability"))

    def close(self):
        for route in tuple(self.routes.values()):
            route.close()


hub = Hub()
atexit.register(hub.close)


def handle(handler):
    """Connector-only APIs. Never trust browser-originated control calls."""
    path = urlsplit(handler.path).path
    if not path.startswith("/api/client-network/"):
        return False
    handler.close_connection = True
    try:
        if handler.headers.get("Origin") or handler.headers.get("Sec-Fetch-Site"):
            raise NetworkError("此接口仅供本机连接端使用。", 403)
        if handler.command == "POST" and path == "/api/client-network/register":
            if handler.headers.get("X-Agent-Monitor") != "connector":
                raise NetworkError("连接端标识缺失。", 403)
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= 512 or handler.headers.get_content_type() != "application/json":
                raise NetworkError("连接请求无效。", 400)
            data = json.loads(handler.rfile.read(length))
            if not isinstance(data, dict):
                raise NetworkError("连接请求无效。", 400)
            capabilities = data.get("capabilities", [])
            if not isinstance(capabilities, list) or len(capabilities) > 8 or any(not isinstance(x, str) for x in capabilities):
                raise NetworkError("连接端能力标识无效。", 400)
            local_origin = None
            if "account_owner" in data or "owner_origin" in data or LOCAL_ACCOUNT_CAPABILITY in capabilities:
                local_origin = "http://127.0.0.1:" + str(handler.server.server_port)
                allowed = {OBSERVATION_CAPABILITY, CONFIGURATION_CAPABILITY, ORIGIN_CAPABILITY, LOCAL_ACCOUNT_CAPABILITY}
                if (data.get("account_owner") != "local" or data.get("owner_origin") != local_origin
                        or handler.client_address[0] != "127.0.0.1"
                        or handler.headers.get("Host") != local_origin[7:]
                        or set(capabilities) != allowed or data.get("recovery_device_key") or data.get("quota_machine")):
                    raise NetworkError("本机专属连接只能由同机连接端登记。", 403)
            route = hub.register(data.get("label"), capabilities, data.get("recovery_device_key"))
            route.account_owner_origin = local_origin
            if isinstance(data.get("quota_machine"), str) and data.get("recovery_device_key"):
                from agent_monitor.quota import device_recovery
                device_recovery.accept_registration(data["quota_machine"], route)
            handler._send_json({"id": route.id, "control": route.control,
                                **({"quota_machine": route.quota_machine} if route.quota_machine else {}),
                                **({"recovery_device_registered": True} if data.get("recovery_device_key") else {}),
                                "connection": {"id": route.id, "capability": route.browser, "label": route.label}})
            return True
        authorization = handler.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise NetworkError("连接端未授权。", 403)
        route = hub.get(handler.headers.get("X-Connection-ID"), authorization[7:], control=True)
        if handler.command == "POST" and path == "/api/client-network/next":
            handler._send_json(route.next())
        elif handler.command == "POST" and path == "/api/client-network/quota-status":
            from agent_monitor.quota import device_recovery
            length = int(handler.headers.get("Content-Length", "0"))
            if not route.quota_machine or not 0 < length <= 1024:
                raise NetworkError("设备未登记或上报内容无效。", 403)
            device_recovery.receive_report(route, json.loads(handler.rfile.read(length)))
            handler._send_json({"received": True})
        elif handler.command == "POST" and path in ("/api/client-network/observed", "/api/client-network/failed"):
            length = int(handler.headers.get("Content-Length", "0"))
            limit = 512 * 1024 if route.quota_machine and path.endswith("/observed") else 32768
            if not 0 < length <= limit:
                raise NetworkError("设备回执大小无效。", 400)
            data = json.loads(handler.rfile.read(length))
            if not isinstance(data, dict) or not isinstance(data.get("channel"), str):
                raise NetworkError("设备回执无效。", 400)
            if path.endswith("/observed"):
                route.observed(data["channel"], data.get("observation"))
            else:
                route.failed(data["channel"])
            handler._send_json({"received": True})
        elif handler.command == "POST" and path == "/api/client-network/report":
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= 32768:
                raise NetworkError("连接报告过大。", 400)
            data = json.loads(handler.rfile.read(length))
            if not isinstance(data, dict):
                raise NetworkError("连接报告无效。", 400)
            scope, facts = data.get("scope"), data.get("facts")
            if scope is not None and not re.fullmatch(r"[a-f0-9]{32}", scope):
                raise NetworkError("连接报告标识无效。", 400)
            if not isinstance(facts, dict) or not isinstance(facts.get("events"), list):
                raise NetworkError("连接报告无效。", 400)
            with route.guard:
                events = route.facts["events"] + [dict(event, scope=scope) for event in facts["events"][-16:] if isinstance(event, dict)]
                route.facts = {"policy": "chromium-system", "coverage": "recent_connections_only",
                               "generation": facts.get("generation"), "events": events[-64:]}
            handler._send_json({"received": True})
        elif handler.command == "CONNECT" and path == "/api/client-network/channel":
            route.attach(handler.headers.get("X-Channel-ID"), handler)
        elif handler.command == "POST" and path == "/api/client-network/close":
            route.close()
            handler._send_json({"closed": True})
        else:
            raise NetworkError("未找到连接端接口。", 404)
    except NetworkError as exc:
        handler._send_json({"error": str(exc)}, status=exc.status)
    except (ValueError, UnicodeError):
        handler._send_json({"error": "连接端请求无效。"}, status=400)
    return True
