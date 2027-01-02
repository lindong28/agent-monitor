from pathlib import Path as _LogPath
from agent_monitor.runtime import service_logs
service_logs.initialize(_LogPath(__file__).resolve().parents[1])

import argparse
import ipaddress
import socket
import hashlib
import json
import logging
import mimetypes
import os
import posixpath
import re
import signal
import sys
import threading
import time
import uuid
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _ThreadingHTTPServer
from socketserver import TCPServer
from agent_monitor.accounts import client_accounts, codex_accounts
from agent_monitor.network import account_egress
from agent_monitor.network import client_network
from agent_monitor.quota import device_recovery
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

from agent_monitor.accounting import rollup
from agent_monitor.snapshots import generation
from agent_monitor import hub_config as hub
from agent_monitor.snapshots import sync
from agent_monitor.runtime import process_identity
import agent_monitor.views.query_view as query_view
from agent_monitor.quota import quota_sync
from agent_monitor import diagnostics
import agent_monitor.asset_delivery as asset_delivery
from agent_monitor.paths import PROJECT_ROOT
from agent_monitor import source_inventory
from agent_monitor.quota.account_memory import AccountMemory; from agent_monitor.quota.account_memory import UNSPECIFIED_ACCOUNT_LABEL; from agent_monitor.quota.account_memory import parse_observed_at
from agent_monitor.collection import CollectionCoordinator
from agent_monitor.quota.quota_view import QuotaView
from agent_monitor import ingestion
from agent_monitor.views import ViewServices
from agent_monitor.views.overview import OverviewView
from agent_monitor.views.sessions import SessionsView
from agent_monitor.views.network import NetworkReport
from agent_monitor.views import hub_reads, hub_actions
from agent_monitor.network.local_network import LocalNetwork
from functools import partial


ROOT = PROJECT_ROOT
WEB_ROOT = ROOT / "web"
GUIDE_PAGES = {
    "/guide/sources": "guide.html",
    "/guide/collection": "guide-collection.html",
    "/guide/setup": "guide-setup.html",
    "/guide/questions": "guide-questions.html",
}
logger = logging.getLogger("agent-monitor")
SERVER_INSTANCE_ID = uuid.uuid4().hex
ACCOUNT_MEMORY = AccountMemory(ROOT / "state" / "account_memory.json")
QUOTA_REFRESH = quota_sync.Manager(ROOT / "state" / "machine_quota.json")
QUOTA_VIEW = QuotaView(ACCOUNT_MEMORY, QUOTA_REFRESH)
QUOTA_REFRESH.on_complete = QUOTA_VIEW.remember_published
COLLECTION = CollectionCoordinator(QUOTA_REFRESH, QUOTA_VIEW.remember_published, SERVER_INSTANCE_ID)
UPSTREAM_APPROVALS = client_network.ApprovalStore()


# Host/port this process is serving on, stashed by main() so /api/restart can
# re-exec with identical arguments.
_BIND_HOST = "127.0.0.1"
_BIND_PORT = 39001


def _web_files():
    return sorted(asset_delivery.files(WEB_ROOT))


def _source_signature():
    return source_inventory.source_signature(ROOT)


def _web_signature():
    return asset_delivery.signature(WEB_ROOT)


# Signature of the code this process actually loaded. health() compares it to a
# fresh signature each call, so the server self-reports when its on-disk source
# has changed since boot (the symptom: a long-lived daemon serving old code).
BOOT_SIGNATURE = _source_signature()
from agent_monitor.runtime import service_runtime
from agent_monitor.runtime import deployment_guard
BOOT_DEPLOYMENT_SIGNATURE = service_runtime.signature(ROOT)


def diagnostics_endpoint(_query):
    return diagnostics.monitor.snapshot()


def overview(query, *, views, observed=False):
    return views.overview.read(query, observed=observed)


def _pivot_window(query):
    if _first(query, "range", "30d") != "custom":
        return rollup.range_window(_first(query, "range", "30d"))
    try:
        start = date.fromisoformat(_first(query, "start", ""))
        end = date.fromisoformat(_first(query, "end", ""))
    except ValueError as exc:
        raise ValueError("请选择有效的起始和终止日期") from exc
    if start > end:
        raise ValueError("起始日期不能晚于终止日期")
    return start, end


def pivot_endpoint(query):
    window = _pivot_window(query)
    COLLECTION.request(query)
    if COLLECTION.query_view is None:
        return _pivot_from_view(query, window)
    with COLLECTION.admission() as admission:
        with rollup.use_admitted_generations(admission.admitted):
            return _pivot_from_view(query, window)


def _pivot_from_view(query, window):
    if "group_by" in query:
        group_by = _first(query, "group_by", "none")
        return rollup.query_grouped(
            [] if group_by == "none" else group_by.split(","),
            _first(query, "metric", "cost"),
            agents=set(query.get("agent", [])) or None,
            projects=set(query.get("project", [])) or None,
            models=set(query.get("model", [])) or None,
            machines=set(query.get("machine", [])) or None,
            accounts=query.get("account"),
            time_range=window,
        )
    return rollup.query_pivot(
        _first(query, "x", "day"),
        _first(query, "group", "none"),
        _first(query, "metric", "cost"),
        agents=set(query.get("agent", [])) or None,
        projects=set(query.get("project", [])) or None,
        models=set(query.get("model", [])) or None,
        machines=set(query.get("machine", [])) or None,
        accounts=query.get("account"),
        time_range=window,
    )


def pivot_filters_endpoint(query):
    window = _pivot_window(query)
    COLLECTION.request(query)
    if COLLECTION.query_view is None:
        return rollup.filter_options(time_range=window)
    with COLLECTION.admission() as admission:
        with rollup.use_admitted_generations(admission.admitted):
            return rollup.filter_options(time_range=window)


def sync_status_endpoint(_query):
    return COLLECTION.status()


def collection_endpoint(query, *, observed=False):
    """Read existing collection and quota observations without usage aggregation."""
    with COLLECTION.admission() as admission:
        if _first(query, "scope", "") == "codex-accounts":
            limits = QUOTA_VIEW.live_from_admission(admission)
            codex = {"codex": limits["codex"]}
            QUOTA_VIEW.merge_remembered(codex)
            return {"accounts": codex["codex"]["accounts"]}
        status = COLLECTION.status(admission=admission)
        limits = QUOTA_VIEW.live_from_admission(admission, sync_status=status)
        QUOTA_VIEW.apply_applicability(limits, persist=not observed)
        return {"sync": status, "rate_limits": limits}


def cost_diagnostics_endpoint(query, *, views):
    return views.sessions.cost_diagnostics(query)


def refresh_endpoint(query, *, require_approval=False):
    receipt = {}
    if require_approval:
        if _first(query, "ack", "0") != "1":
            raise client_network.NetworkError("显式刷新需要出口确认。", 409)
        UPSTREAM_APPROVALS.consume(_first(query, "approval", ""), "refresh", ["statistics"], None)
    COLLECTION.request({"force": ["1"]}, request_receipt=receipt)
    if _first(query, "ack", "0") == "1":
        runtime = COLLECTION.snapshot()
        return dict(receipt, instance_id=SERVER_INSTANCE_ID,
                    syncing=runtime["syncing"], queued_refresh=runtime["queued_refresh"],
                    refresh_requested=runtime["refresh_requested"],
                    refresh_completed=runtime["refresh_completed"])
    return dict(COLLECTION.status(), **receipt)


def sessions_endpoint(query, *, views):
    return views.sessions.list(query)


def session_detail(session_id, machine=None, query=None, *, views):
    return views.sessions.detail(session_id, machine, query)


def health(query):
    return {
        "ok": True,
        "instance_id": SERVER_INSTANCE_ID,
        "signature": BOOT_SIGNATURE,
        "source_root": str(ROOT),
        "pid": os.getpid(),
        "deployment_signature": BOOT_DEPLOYMENT_SIGNATURE,
        "web_signature": _web_signature(),
        "stale": _source_signature() != BOOT_SIGNATURE or _first(query, "asset_watch", "") != "1",
    }


def _compile_check():
    """py_compile every source file; return a list of error strings (empty when
    all compile). Guards /api/restart from re-exec'ing into broken code — without
    an external supervisor, a crash on boot would take the dashboard down."""
    import py_compile

    errors = []
    for path in source_inventory.python_sources(ROOT):
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(str(exc))
    return errors


def _schedule_reexec(guard):
    def _reexec():
        # Keep observation alive if cleanup/exec fails; successful exec replaces
        # all threads and the observer's non-inheritable file descriptors.
        try:
            codex_accounts.manager.close()
            client_network.hub.close()
            COLLECTION.close()
            previous_path = os.environ.get("PYTHONPATH")
            previous_directory = os.open(".", os.O_RDONLY)
            os.environ["PYTHONPATH"] = str(ROOT) + (os.pathsep + previous_path if previous_path else "")
            try:
                os.chdir(ROOT)
                os.execv(
                    sys.executable,
                    [sys.executable, "-m", "agent_monitor.http_server", "--host", _BIND_HOST, "--port", str(_BIND_PORT)],
                )
            finally:
                os.fchdir(previous_directory)
                os.close(previous_directory)
                if previous_path is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = previous_path
        finally:
            # On successful exec the non-inheritable FD closes atomically;
            # on cleanup/exec failure release it here so recovery can proceed.
            guard.__exit__(None, None, None)

    threading.Timer(0.4, _reexec).start()


def _valid_zone(name):
    if not name:
        return None
    try:
        ZoneInfo(name)
    except Exception:
        return None
    return name


def local_timezone():
    """IANA name of the machine's current timezone, resolved live so it can't
    drift from the system configuration. Prefers /etc/localtime (the OS-level
    setting the system clock uses, re-read on every call and updated whenever the
    user changes timezone) over the TZ env var, which is frozen per-process at
    launch and would otherwise pin a stale zone. Returns None when unresolved."""
    try:
        link = os.readlink("/etc/localtime")
    except OSError:
        link = ""
    marker = "zoneinfo/"
    idx = link.rfind(marker)
    zone = _valid_zone(link[idx + len(marker):]) if idx != -1 else None
    return zone or _valid_zone(os.environ.get("TZ"))


def timezone_endpoint(_query):
    return {"timezone": local_timezone()}


def network(query, *, views):
    return views.network.read()


ROUTES = {
    "/api/health": health,
    "/api/timezone": timezone_endpoint,
    "/api/overview": overview,
    "/api/overview/observed": partial(overview, observed=True),
    "/api/pivot": pivot_endpoint,
    "/api/pivot-filters": pivot_filters_endpoint,
    "/api/sync-status": sync_status_endpoint,
    "/api/collection": collection_endpoint,
    "/api/collection/observed": partial(collection_endpoint, observed=True),
    "/api/cost-diagnostics": cost_diagnostics_endpoint,
    "/api/sessions": sessions_endpoint,
    "/api/diagnostics": diagnostics_endpoint,
    "/api/network": network,
}


def create_views(*, usage_source=None, network=None):
    """Build fresh view/cache owners without replacing process-wide services."""
    return ViewServices(OverviewView(COLLECTION, QUOTA_VIEW, rollup),
                        SessionsView(COLLECTION, ingestion if usage_source is None else usage_source),
                        NetworkReport() if network is None else network)


def create_routes(views):
    routes = dict(ROUTES)
    for path in ("/api/overview", "/api/overview/observed", "/api/sessions", "/api/cost-diagnostics", "/api/network"):
        routes[path] = partial(routes[path], views=views)
    return routes


class ThreadingHTTPServer(_ThreadingHTTPServer):
    def __init__(self, *args, views=None, **kwargs):
        self.views = views if views is not None else create_views(
            network=NetworkReport(state_path=ROOT / 'state' / 'network_report.json'))
        self.routes = create_routes(self.views)
        self.local_network = LocalNetwork()
        self.worker = threading.local()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # ThreadingMixIn passes its second argument straight to the new
        # worker. Restore the real address before any handler sees it.
        super().process_request(request, (client_address, time.monotonic()))

    def process_request_thread(self, request, dispatch):
        client_address, started = dispatch
        self.worker.dispatch_seconds = time.monotonic() - started
        super().process_request_thread(request, client_address)

    def service_actions(self):
        service_logs.maintain()
        super().service_actions()

    def server_bind(self):
        # No CGI consumer needs a reverse-resolved server_name. Bind/listen
        # must still work when the host's reverse DNS service is unavailable.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def handle_one_request(self):
        self._request_started = None
        self._diagnostic_token = None
        self._response_status = None
        self._response_complete = False
        try:
            return super().handle_one_request()
        except ConnectionResetError:
            # A departed reader can reset a keep-alive socket before there
            # is a next request. Don't hide a reset inside a business call.
            if self._request_started is not None:
                raise
            self.close_connection = True
        finally:
            if self._diagnostic_token is not None:
                status = self._response_status
                diagnostics.monitor.finish(self._diagnostic_token,
                    "http_error" if status is not None and status >= 400 else
                    "success" if self._response_complete else "incomplete")
                diagnostics.monitor.local.token = None

    def parse_request(self):
        accepted = super().parse_request()
        self._request_started = time.monotonic()
        worker = getattr(self.server, "worker", None)
        dispatch = vars(worker).pop("dispatch_seconds", None) if worker is not None else None
        if accepted:
            path = urlparse(self.path).path
            if path.startswith("/api/"):
                label = path if path in ROUTES else "/api/session/:id" if path.startswith("/api/session/") else "/api/other"
                self._diagnostic_token = diagnostics.monitor.begin(self.command + " " + label, dispatch_seconds=dispatch)
                diagnostics.monitor.local.token = self._diagnostic_token
        return accepted

    def send_response(self, code, message=None):
        self._response_status = code
        return super().send_response(code, message)

    def end_headers(self):
        started = getattr(self, "_request_started", None)
        if started is not None:
            self.send_header("Server-Timing", "app;dur=%.2f" % ((time.monotonic() - started) * 1000))
        if self.close_connection and not any(header.lower().startswith(b"connection:")
                                             for header in getattr(self, "_headers_buffer", ())):
            self.send_header("Connection", "close")
        super().end_headers()

    def do_HEAD(self):
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        self._handle_request(send_body=False)

    def do_GET(self):
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        self._handle_request(send_body=True)

    def do_POST(self):
        # Some actions have no body; never reuse their unread input as a request.
        self.close_connection = True
        parsed = urlparse(self.path)
        if parsed.path == '/api/local-network/probe':
            if not self._check_local_network_boundary(post=True):
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2048 or self.headers.get_content_type() != 'application/json':
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                pid, instance, kind = payload.get('pid'), payload.get('instance'), payload.get('probe_kind')
                if (type(pid) is not int or not 0 < pid < 2**31 or not isinstance(instance, str)
                        or not re.fullmatch(r'[0-9]+:[0-9.]{1,60}', instance)
                        or kind not in ('provider', 'third_party')):
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                self._send_json({'error': '诊断参数无效；请重新读取本机。'}, status=400)
                return
            self._send_json(self.server.local_network.probe(pid, instance, kind))
            return
        if self._hub_action_path(parsed.path) and hub_reads.origin():
            self._forward_hub_action(parsed, post=True)
            return
        if client_network.handle(self):
            return
        if parsed.path.startswith(("/api/client-accounts/", "/api/local-client-accounts/")):
            self._handle_client_accounts(parsed, post=True)
            return
        if (parsed.path.startswith("/api/codex-accounts/") or parsed.path in
                ("/api/account-memory/remove", "/api/restart", "/api/refresh", "/api/network", "/api/quota-recovery", "/api/quota-settings")):
            header = "codex-accounts" if parsed.path.startswith("/api/codex-accounts/") else "action"
            if not self._check_browser_boundary(header, require_origin=True):
                return
        if parsed.path.startswith("/api/codex-accounts/"):
            self._handle_codex_accounts(parsed.path, post=True)
            return
        if parsed.path == "/api/account-memory/remove":
            self._handle_account_memory_remove()
            return
        if parsed.path == "/api/quota-settings":
            self._handle_quota_settings(parsed, post=True)
            return
        if parsed.path == "/api/quota-recovery":
            self._handle_quota_recovery()
            return
        if parsed.path == "/api/restart":
            self._handle_restart()
            return
        if parsed.path in ("/api/refresh", "/api/network"):
            try:
                query = parse_qs(parsed.query)
                if parsed.path == "/api/refresh":
                    if _first(query, "ack", "0") != "1":
                        raise client_network.NetworkError("显式刷新需要出口确认。", 409)
                    UPSTREAM_APPROVALS.consume(_first(query, "approval", ""), "refresh", ["statistics"], None)
                    action = refresh_endpoint
                else:
                    action = self.server.routes["/api/network"]
                self._send_json(action(query))
            except client_network.NetworkError as exc:
                self._send_json({"error": str(exc)}, status=exc.status)
            except Exception:
                logger.exception("refresh action failed")
                self._send_json({"error": "刷新失败，请检查服务状态。"}, status=500)
            return
        self.send_error(404)

    def do_CONNECT(self):
        if not client_network.handle(self):
            self.send_error(404)

    @staticmethod
    def _hub_action_path(path):
        return path.startswith(('/api/codex-accounts', '/api/client-accounts')) or path in (
            '/api/account-memory/remove', '/api/quota-recovery', '/api/quota-recovery/incident',
            '/api/quota-settings', '/api/refresh')

    def _forward_hub_action(self, parsed, *, post=False, send_body=True):
        method = 'POST' if post else self.command
        if not hub_actions.supports(method, parsed.path):
            self._send_json({'error': '未找到此操作或请求方法不支持。'}, status=405, send_body=send_body)
            return
        header = 'codex-accounts' if parsed.path.startswith('/api/codex-accounts') else 'action'
        if not self._check_browser_boundary(header, require_origin=post, send_body=send_body):
            return
        if self.headers.get(hub_actions.HOP_HEADER):
            self._send_json({'error': '服务配置形成循环；操作未继续，请检查服务配置。'}, status=502, send_body=send_body)
            return
        payload = None
        if post:
            try:
                length = int(self.headers.get('Content-Length', '0'))
                limit = 16384 if parsed.path in ('/api/quota-settings', '/api/codex-accounts/egress-preview',
                                                 '/api/client-accounts/egress-preview', '/api/client-accounts/start') else 4096
                if self.headers.get('Transfer-Encoding') or not 0 <= length <= limit:
                    raise ValueError()
                if parsed.path == '/api/refresh' and length == 0:
                    payload = {}
                else:
                    if not length or self.headers.get_content_type() != 'application/json':
                        raise ValueError()
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError()
            except (ValueError, UnicodeDecodeError):
                self._send_json({'error': '请求内容无效或超过大小限制；未发出操作。'}, status=400)
                return
        status, value = hub_actions.forward(method, parsed.path, parse_qs(parsed.query), payload, target=hub_reads.origin())
        self._send_json(value, status=status, send_body=send_body)

    def _local_network_address(self):
        try:
            address = urlparse('http://' + self.headers.get('Host', ''))
            return (ipaddress.ip_address(self.client_address[0]).is_loopback
                    and address.hostname in ('127.0.0.1', 'localhost', '::1')
                    and (address.port or 80) == self.server.server_port
                    and not address.username and not address.password)
        except ValueError:
            return False

    def _check_local_network_boundary(self, *, post=False, send_body=True):
        if not self._local_network_address():
            self._send_json({'error': '本机网络仅能从本机回环网址读取。请在这台电脑运行 agent-monitor open。'},
                            status=403, send_body=send_body)
            return False
        return self._check_browser_boundary('local-network', require_origin=post, send_body=send_body)

    def _check_browser_boundary(self, header, *, require_origin=False, send_body=True):
        # This remains a trusted personal-network service. These checks stop
        # browser cross-site requests; they do not authenticate LAN clients.
        host = self.headers.get("Host", "")
        try:
            hostname = urlparse("//" + host).hostname
        except ValueError:
            hostname = None
        try:
            ipaddress.ip_address(hostname or "")
            valid_host = True
        except ValueError:
            allowed = {"localhost", socket.gethostname().lower()}
            allowed.update(name.split(".")[0] for name in tuple(allowed))
            valid_host = (hostname or "").lower() in allowed
            if not valid_host:
                fqdn = socket.getfqdn().lower()
                valid_host = (hostname or "").lower() in {fqdn, fqdn.split(".")[0]}
        origin = self.headers.get("Origin")
        if (not valid_host or self.headers.get("X-Agent-Monitor") != header
                or self.headers.get("Sec-Fetch-Site") == "cross-site"
                or (origin is not None and origin not in ("http://" + host, "https://" + host))
                or (require_origin and origin is None)):
            self._send_json({"error": "请从本机地址或服务主机名打开页面执行操作。"}, status=403, send_body=send_body)
            return False
        return True

    def _handle_client_accounts(self, parsed, post=False, send_body=True):
        if not self._check_browser_boundary("action", require_origin=post, send_body=send_body):
            return
        local = parsed.path.startswith("/api/local-client-accounts")
        origin = None
        path = parsed.path
        if local:
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if (not self._local_network_address() or self.headers.get("Host") != origin[7:]
                    or not hub_reads.origin() or (post and self.headers.get("Origin") != origin)):
                self._send_json({"error": "本机账号只能从原机页面管理。"}, status=403, send_body=send_body)
                return
            path = path.replace("/api/local-client-accounts", "/api/client-accounts", 1)
        if parsed.query or not (hub_actions.supports(self.command, path)
                                or local and post and path == "/api/client-accounts/network-status"):
            self._send_json({"error": "操作地址或方法不支持。"}, status=405, send_body=send_body)
            return
        try:
            owner = hub.local_machine() or "self"
            extra = {}
            if post:
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if (self.headers.get("Transfer-Encoding") or not 0 < size <= 16384
                            or self.headers.get_content_type() != "application/json"):
                        raise ValueError()
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        raise ValueError()
                except (ValueError, UnicodeDecodeError):
                    raise codex_accounts.ActionError("请求内容无效或超出大小限制。") from None
                endpoint = parsed.path.rsplit("/", 1)[1]
                extra = client_accounts.manager.action(endpoint, payload, owner, local_origin=origin)
                if endpoint in ("egress-preview", "challenge", "network-status", "batch-history"):
                    self._send_json(extra)
                    return
            if path == "/api/client-accounts/observed":
                result = client_accounts.manager.view(owner, observed=True)
            else:
                result = client_accounts.manager.view(owner, receipts=parsed.path.endswith("/receipts"))
            if not local and not post:
                from agent_monitor.snapshots import client_quota
                try:
                    with COLLECTION.admission() as admission:
                        result["observed"] = client_quota.observations(admission, owner)
                except Exception as exc:
                    logger.warning("Client snapshot read failed: %s", type(exc).__name__)
                    result["observation_error"] = "暂未读到其他机器的额度。"
            self._send_json({**result, **extra}, send_body=send_body)
        except (codex_accounts.ActionError, client_network.NetworkError) as exc:
            failure = (client_network.admission_refusal("client_preview", None, exc) if path.endswith("/egress-preview")
                       else {"error": str(exc)})
            self._send_json(failure, status=getattr(exc, "status", 409), send_body=send_body)
        except Exception as exc:
            logger.error("Client account operation unavailable: %s", type(exc).__name__)
            self._send_json({"error": "账号回执暂不可用。先核对原机记录，再决定是否继续。"},
                            status=503, send_body=send_body)

    def _handle_codex_accounts(self, path, post=False, send_body=True):
        if not post and not self._check_browser_boundary("codex-accounts", send_body=send_body):
            return
        recovery_request = None
        try:
            manager = codex_accounts.manager
            if not post and path == "/api/codex-accounts/receipts":
                owner = hub.local_machine() or "self"
                self._send_json({**manager.stored_receipts(owner), "management_machine": owner},
                                send_body=send_body)
                return
            if not post and path == "/api/codex-accounts/observed":
                self._send_json({**manager.observed(QUOTA_VIEW.action_catalog()),
                                 "management_machine": hub.local_machine()}, send_body=send_body)
                return
            if not post and path == "/api/codex-accounts":
                ids, unavailable = manager.discover(QUOTA_VIEW.action_catalog())
                # In a client facade, only the action owner knows which machine "self" denotes.
                self._send_json({**manager.list(ids), "unavailable_accounts": unavailable,
                                 "management_machine": hub.local_machine()}, send_body=send_body)
                return
            if not post:
                raise codex_accounts.ActionError("未找到此接口。", 404)
            if self.headers.get_content_type() != "application/json":
                raise codex_accounts.ActionError("请求必须使用 JSON。")
            try:
                length = int(self.headers.get("Content-Length", ""))
                limit = 16384 if path == "/api/codex-accounts/egress-preview" else 4096
                if not 0 < length <= limit:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or (length > 4096 and payload.get("approval_action") != "quota-settings"):
                    raise ValueError()
            except (ValueError, UnicodeDecodeError):
                raise codex_accounts.ActionError("请求内容无效或超过大小限制。")
            if path == "/api/codex-accounts/egress-preview":
                approval_action = payload.get("approval_action") or ""
                recovery_actions = client_network.RECOVERY_ACTIONS
                local_actions = recovery_actions | {"quota-settings", "refresh"}
                recovery_request = payload.get("recovery_request")
                if approval_action in recovery_actions and (payload.get("connection") or recovery_request):
                    from agent_monitor.quota import quota_recovery
                    if not isinstance(recovery_request, dict):
                        raise codex_accounts.ActionError("请更新恢复状态，并确认原任务的设备网络。", 409)
                    value = quota_recovery.validate_request({k: recovery_request[k] for k in
                        ("machine", "account_id", "account_label", "pause_id", "profile", "mode", "operation_id", "pause_scope", "source_digest", "credential_digest")
                        if k in recovery_request})
                    machine = sync.load_machine_config().by_name.get(value["machine"])
                    if not machine or not machine.is_self or not hub.is_hub():
                        raise codex_accounts.ActionError("配对设备恢复只支持账号所在 Hub 本机。", 409)
                    scope = quota_recovery.approval_scope(value)
                    if (approval_action != quota_recovery.approval_action(value) or payload.get("approval_scope") != scope
                            or payload.get("approval_expected") != value["pause_id"]):
                        raise codex_accounts.ActionError("恢复预览与原任务不一致，请更新状态。", 409, "task_changed")
                    context = quota_recovery.managed_network_context(value, recovery_request.get("network_context"))
                    route = client_network.hub.browser_route(payload.get("connection"))
                    result = account_egress.preview(route)
                    result["confirmation"] = route.issue(scope, {"pause_id": value["pause_id"], "network_context": context},
                        approval_action, preview=result)
                    result.update(approval_action=approval_action, approval_scope=scope, network_context=context,
                        network_device={"id": route.id, "label": route.label},
                        route_change=(context.get("device") or {}).get("id") != route.id)
                elif approval_action in local_actions and not payload.get("connection"):
                    scope = payload.get("approval_scope")
                    expected = payload.get("approval_expected")
                    device_ticket = None
                    if (not isinstance(scope, list) or not scope or
                            any(not isinstance(item, str) or not item for item in scope)):
                        raise codex_accounts.ActionError("预览确认范围无效。")
                    if approval_action in {"quota-recovery", "quota-auth-recovery", "quota-login-recovery", "quota-settings"}:
                        approval_machine = payload.get("approval_machine")
                        if (not isinstance(approval_machine, str) or
                                approval_machine != scope[0]):
                            raise codex_accounts.ActionError("预览目标机器无效。")
                        machine = sync.load_machine_config().by_name.get(approval_machine)
                        if machine is None:
                            raise codex_accounts.ActionError("预览目标机器未配置。")
                        from agent_monitor.quota import quota_recovery
                        if approval_action in recovery_actions:
                            try:
                                profile = quota_recovery.preview_source(scope)
                            except ValueError as exc:
                                raise codex_accounts.ActionError(str(exc), 409) from exc
                            if profile.startswith("monitor-") and "profile" not in scope[4:]:
                                raise codex_accounts.ActionError("Monitor 账号恢复需要确认原任务的设备网络，请更新页面。", 409)
                        if approval_action in recovery_actions and getattr(machine, "quota_device_fingerprint", None) and not machine.is_self:
                            route, identity, _ = device_recovery.connected(machine)
                            result = device_recovery.exchange(route, identity, "preview", {
                                "action": approval_action, "scope": scope, "pause": expected}, 25)
                            device_ticket = result.pop("device_confirmation")
                            expected = [expected, scope, route.id, device_ticket]
                        else:
                            try:
                                result = quota_recovery.preview_egress(machine)
                            except quota_recovery.EgressPreviewError as exc:
                                raise codex_accounts.ActionError(str(exc), 503) from exc
                    else:
                        result = account_egress.preview()
                    result["confirmation"] = UPSTREAM_APPROVALS.issue(approval_action, scope, expected)
                    if device_ticket:
                        result["confirmation"] += "." + device_ticket
                    result["approval_action"] = approval_action
                    result["approval_scope"] = scope
                else:
                    route = client_network.hub.browser_route(payload.get("connection"))
                    selected = payload.get("profile_ids", [])
                    if (not isinstance(selected, list) or len(selected) > 200
                            or any(not isinstance(pid, str) or len(pid) > 128 for pid in selected)):
                        raise codex_accounts.ActionError("预览账号选择无效。")
                    if approval_action == "quota-browser-callback":
                        if len(selected) != 1:
                            raise codex_accounts.ActionError("请选择原浏览器授权的账号。", 409)
                        manager.browser_confirmation(selected[0], payload.get("approval_expected"), route)
                    if approval_action == "retry-send":
                        if len(selected) != 1:
                            raise codex_accounts.ActionError("单号重试只允许选择原失败账号。", 409)
                        manager.preview_send_retry(selected[0], payload.get("approval_expected"),
                                                   QUOTA_VIEW.action_catalog(), route)
                    result = account_egress.preview(route)
                    if approval_action:
                        if approval_action not in {"batch-start", "batch-retry", "retry-send", "refresh", "refresh-all", "refresh-selected", "refresh-retry", "login", "quota-browser-callback"}:
                            raise codex_accounts.ActionError("预览操作类型无效。")
                        preview = dict(result)
                        if approval_action in {"batch-start", "batch-retry", "retry-send"}:
                            preview["post_send_reread"] = payload.get("post_send_reread") is True
                        result["confirmation"] = route.issue(selected, payload.get("approval_expected"), approval_action, preview=preview)
                        result["approval_action"] = approval_action
                    elif selected:
                        result["confirmation"] = route.issue(selected, payload.get("expected_batch_id"), preview=result)
                if result.get("confirmation"):
                    result["confirmation_ttl_seconds"] = client_network.APPROVAL_TTL_SECONDS
            elif path == "/api/codex-accounts/confirm-browser-callback":
                route = client_network.hub.browser_route(payload.get("connection"))
                pid, operation = payload.get("id"), payload.get("approval_expected")
                browser = manager.browser_confirmation(pid, operation, route)
                fresh = route.consume(payload.get("confirmation"), [pid], operation, "quota-browser-callback")
                browser.confirm(fresh)
                result = {"ok": True}
            elif path == "/api/codex-accounts/network-status":
                route = client_network.hub.browser_route(payload.get("connection"))
                result = {"label": route.label, "connected": True}
                if payload.get("observe_configuration") is True:
                    result["browser_callback_supported"] = codex_accounts.browser_recovery.CAPABILITY in route.capabilities
                    observed = route.configuration()
                    result.update(generation=observed["generation"], observed_at=time.time(),
                                  generation_age_seconds=observed.get("generation_age_seconds"))
            elif path == "/api/codex-accounts/add":
                result = manager.add(payload.get("email"), payload.get("account_id"))
            elif path == "/api/codex-accounts/batch-start":
                if "expected_batch_id" not in payload:
                    raise codex_accounts.ActionError("请先读取当前批次再操作。")
                ids, unavailable = manager.discover(QUOTA_VIEW.action_catalog())
                selected = ids
                if "profile_ids" in payload:
                    requested = payload["profile_ids"]
                    if (not isinstance(requested, list) or not requested
                            or any(not isinstance(pid, str) or not pid for pid in requested)
                            or len(set(requested)) != len(requested)):
                        raise codex_accounts.ActionError("请选择一个或多个不同的账号。")
                    if not set(requested).issubset(ids):
                        raise codex_accounts.ActionError("所选账号已不在当前登录记录中，请刷新后重新选择。", 409)
                    selected = set(requested)
                if not selected:
                    raise codex_accounts.ActionError("尚未发现可发送的 Codex 登录账号。")
                route = client_network.hub.browser_route(payload.get("connection"))
                route = route.consume(payload.get("confirmation"), selected, payload["expected_batch_id"], "batch-start")
                manager.start_batch(payload["expected_batch_id"], selected, network_route=route)
                result = {**manager.list(ids), "unavailable_accounts": unavailable}
            elif path == "/api/codex-accounts/batch-retry":
                batch = manager.read_batch()
                route = client_network.hub.browser_route(payload.get("connection"))
                if not batch or not codex_accounts.same_send_device(manager.send_batch_device(batch), route):
                    raise codex_accounts.ActionError("请在原批次的设备上重新连接并确认当前出口。", 409)
                ids, unavailable = manager.discover(QUOTA_VIEW.action_catalog())
                pending = manager.retry_targets(manager.list(ids))
                if not pending:
                    raise codex_accounts.ActionError("已没有可继续的未发送账号，请刷新后核对本轮结果。", 409)
                route = route.consume(payload.get("confirmation"), pending, payload.get("batch_id"), "batch-retry")
                # A device check can take time. Recheck membership before preparing any sends.
                ids, unavailable = manager.discover(QUOTA_VIEW.action_catalog())
                manager.retry_batch(payload.get("batch_id"), ids, network_route=route, confirmed_ids=pending)
                result = {**manager.list(ids), "unavailable_accounts": unavailable}
            elif path == "/api/codex-accounts/release-send-pause":
                result = manager.release_send_pause(payload.get("id"), payload.get("binding"), QUOTA_VIEW.action_catalog(),
                                                    reviewed_unconfirmed=payload.get("reviewed_unconfirmed"))
            elif path == "/api/codex-accounts/retry-send":
                pid, binding = payload.get("id"), payload.get("approval_expected")
                if not isinstance(pid, str) or payload.get("profile_ids", [pid]) != [pid]:
                    raise codex_accounts.ActionError("单号重试只允许选择原失败账号。", 409)
                route = client_network.hub.browser_route(payload.get("connection"))
                route = route.consume(payload.get("confirmation"), [pid], binding, "retry-send")
                result = manager.retry_send(pid, binding, QUOTA_VIEW.action_catalog(), network_route=route)
            elif path == "/api/codex-accounts/start":
                manager.directory(payload.get("id"))
                raise codex_accounts.ActionError("请通过开始新一轮查看设备出口并确认后发送。", 409)
            elif path == "/api/codex-accounts/refresh":
                account_id = payload.get("id")
                route = client_network.hub.browser_route(payload.get("connection"))
                batch_id = (manager.read_batch() or {}).get("id")
                if payload.get("approval_expected") != batch_id:
                    raise codex_accounts.ActionError("账号列表已变化，请重新查看出口并确认。", 409)
                route = route.consume(payload.get("confirmation"), [account_id], batch_id, "refresh")
                result = manager.start(account_id, refresh_only=True, network_route=route)
            elif path in {"/api/codex-accounts/refresh-all", "/api/codex-accounts/refresh-selected", "/api/codex-accounts/refresh-retry"}:
                action = path.rsplit("/", 1)[1]
                ids, unavailable = manager.discover(QUOTA_VIEW.action_catalog())
                ids = {account["id"] for account in manager.list(ids)["accounts"]
                       if account["id"] in ids and account["quota_query_allowed"]}
                revision = (manager.read_quota_batch() or {}).get("revision")
                if payload.get("approval_expected") != revision:
                    raise codex_accounts.ActionError("配额批次已变化，请重新查看出口并确认。", 409)
                if action == "refresh-retry":
                    if revision is None:
                        raise codex_accounts.ActionError("没有可继续的配额批次。", 409)
                    ids = set(manager.quota_pending(ids))
                requested = payload.get("profile_ids")
                if (not isinstance(requested, list) or not requested
                        or any(not isinstance(pid, str) or not pid for pid in requested)
                        or len(set(requested)) != len(requested)):
                    raise codex_accounts.ActionError("请选择一个或多个不同的账号。")
                if (not set(requested).issubset(ids) or action != "refresh-selected" and set(requested) != ids):
                    raise codex_accounts.ActionError("账号列表已变化，请重新查看出口并确认。", 409)
                ids = set(requested)
                route = client_network.hub.browser_route(payload.get("connection"))
                route = route.consume(payload.get("confirmation"), ids, revision, action)
                # Device approval can outlive the discovery snapshot, including
                # a previously missing member of a partially completed batch.
                current_ids, unavailable = manager.discover(QUOTA_VIEW.action_catalog())
                if not ids.issubset(current_ids):
                    raise codex_accounts.ActionError("账号列表已变化，请重新查看出口并确认。", 409)
                result = manager.start_refresh_batch(sorted(ids), network_route=route, eligible_ids=current_ids,
                    retry_revision=revision if action == "refresh-retry" else None, expected_revision=revision)
                result["unavailable_accounts"] = unavailable
            elif path == "/api/codex-accounts/login":
                account_id = payload.get("id")
                route = client_network.hub.browser_route(payload.get("connection"))
                batch_id = (manager.read_batch() or {}).get("id")
                if payload.get("approval_expected") != batch_id:
                    raise codex_accounts.ActionError("账号列表已变化，请重新查看出口并确认。", 409)
                route = route.consume(payload.get("confirmation"), [account_id], batch_id, "login")
                result = manager.start(account_id, login_only=True, network_route=route)
            elif path == "/api/codex-accounts/commit-recovery":
                from agent_monitor.quota import quota_recovery
                if not hub.is_hub():
                    raise codex_accounts.ActionError("请通过账号所在 Hub 保存已有结果。", 409)
                config = sync.load_machine_config()
                machine = config.by_name.get(payload.get("machine"))
                if machine is None or not machine.is_self:
                    raise codex_accounts.ActionError("保存目标与账号所在机器不一致。", 409)
                with QUOTA_REFRESH.recovery_scope() as available:
                    if not available:
                        raise codex_accounts.ActionError("已有配额操作，请等待结束。", 409)
                    options = {}
                    if "pause_scope" in payload:
                        if payload["pause_scope"] != "account":
                            raise ValueError("Monitor 账号恢复范围无效。")
                        quota_recovery.validate_selection("monitor-" + str(payload.get("id")), payload["pause_scope"])
                        options = {"profile": "monitor-" + payload["id"], "pause_scope": "account"}
                    current = QUOTA_REFRESH.recovery_status(machine, **options)
                    binding = (current.get("account") or {}).get("local_commit")
                    if (not binding or binding["pause_id"] != payload.get("pause_id")
                            or binding["operation_id"] != payload.get("operation_id")
                            or (current.get("account") or {}).get("quota_profile") != "monitor-" + str(payload.get("id"))):
                        raise codex_accounts.ActionError("已有结果或暂停已变化，请更新状态。", 409)
                    def publication(block):
                        return QUOTA_REFRESH.managed_recovery_publication(machine, "monitor-" + payload["id"], block,
                            expected_source=current["source_host_identity"])
                    result = manager.commit_saved_recovery(payload["id"], binding["operation_id"], binding["pause_id"],
                        publication=publication, **({"pause_scope": "account"} if options else {}))
            elif path == "/api/codex-accounts/review-shared-pause":
                result = manager.review_shared_pause(payload.get("id"), payload.get("operation_id"),
                    payload.get("pause_id"), payload.get("shared_pause_id"))
            elif path == "/api/codex-accounts/resume":
                result = manager.resume(payload.get("id"), payload.get("operation_id"), payload.get("pause_id"))

            elif path == "/api/codex-accounts/cancel":
                result = manager.cancel(payload.get("id"))
            elif path == "/api/codex-accounts/forget-login":
                result = manager.forget_login(payload.get("id"))
            elif path == "/api/codex-accounts/clear-quota-hold":
                result = manager.clear_quota_hold(payload.get("id"), payload.get("revision"))
            elif path == "/api/codex-accounts/release-rate-limit":
                result = manager.release_rate_limit(payload.get("id"))
            elif path == "/api/codex-accounts/set-disabled":
                result = manager.set_disabled(payload.get("id"), payload.get("disabled"), payload.get("operation_id"))
            elif path == "/api/codex-accounts/attribute-account-pause":
                result = manager.attribute_account_pause(payload.get("id"), payload.get("operation_id"), payload.get("pause_id"))
            else:
                raise codex_accounts.ActionError("未找到此接口。", 404)
            self._send_json(result)
        except (codex_accounts.ActionError, client_network.NetworkError) as exc:
            failure = (client_network.admission_refusal("preview", recovery_request, exc) if path.endswith("/egress-preview")
                       else {"error": str(exc)})
            self._send_json(failure, status=exc.status, send_body=send_body)
        except Exception as exc:
            failure_id = diagnostics.monitor.record_failure("account_api", exc)
            self._send_json({"error": "账号操作失败，请检查服务主机的诊断事件；诊断标识：" + failure_id},
                            status=500, send_body=send_body)

    def _handle_quota_settings(self, parsed, post=False, send_body=True):
        from agent_monitor.quota import quota_settings
        if not post and not self._check_browser_boundary("action", send_body=send_body):
            return
        try:
            raw = {}
            if post:
                length = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 16384:
                    raise ValueError("请求格式无效。")
                raw = json.loads(self.rfile.read(length))
                if not isinstance(raw, dict):
                    raise ValueError("请求格式无效。")
            name = raw.get("machine") if post else _first(parse_qs(parsed.query), "machine", "")
            machine = sync.load_machine_config().by_name.get(name)
            if machine is None:
                raise ValueError("请选择已配置的机器。")
            current = quota_settings.on_machine(machine)
            if post:
                selected, follow, renewals, replacements = quota_settings.settings_selection(raw, current)
                follow_used = raw.get("follow_used", current.get("follow_used", False))
                previous = {row["key"] for row in current["accounts"] if row["enabled"]}
                previous_renewals = {row["renewal_key"] for row in quota_settings.renewal_sources(current) if row.get("renewal_enabled")}
                previous_checks = {row['renewal_key'] for row in current['accounts'] if row.get('replacement_enabled')}
                if (set(selected) - previous or (follow and not current.get('follow_running'))
                        or (follow_used and not current.get('follow_used'))
                        or set(renewals) - previous_renewals or set(replacements) - previous_checks):
                    scope = [name, *selected, *(["follow-running"] if follow else []), *(["follow-used"] if follow_used else []), *["renew:" + key for key in renewals],
                             *["replace:" + key for key in replacements]]
                    UPSTREAM_APPROVALS.consume(raw.get("confirmation"), "quota-settings", scope, current["revision"])
                current = quota_settings.on_machine(machine, {"revision": current["revision"], "selected": selected,
                                                            "follow_running": follow, "follow_used": follow_used, "renewals": renewals, "replacements": replacements})
            self._send_json({**current, "machine": machine.name}, send_body=send_body)
        except (ValueError, UnicodeDecodeError) as exc:
            self._send_json({"error": str(exc)}, status=400, send_body=send_body)
        except client_network.NetworkError as exc:
            self._send_json({"error": str(exc)}, status=exc.status, send_body=send_body)
        except Exception:
            self._send_json({"error": "设置回执未取得；请更新状态核对，勿重复提交。"}, status=503, send_body=send_body)

    def _handle_quota_recovery(self):
        from agent_monitor.quota import quota_recovery, quota_refresh
        value = None

        def refuse(error, status=409, reason=None):
            self._send_json(client_network.admission_refusal("recovery", value, error, reason=reason), status=status)

        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= 4096 or self.headers.get_content_type() != "application/json":
                raise ValueError()
            raw = json.loads(self.rfile.read(length))
            if not isinstance(raw, dict):
                raise ValueError()
            value = quota_recovery.validate_request({k: raw[k] for k in ("machine", "account_id", "account_label", "pause_id", "profile", "mode", "operation_id", "pause_scope", "source_digest", "credential_digest") if k in raw})
            request_id = raw.get("request_id")
            if request_id is not None and (value.get("mode") not in {"reauthorize", "verify_login"}
                    or not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)):
                raise ValueError()
            machine = sync.load_machine_config().by_name.get(value["machine"])
            if machine is None:
                raise ValueError()
            scope = quota_recovery.approval_scope(value)
            route = None
            context = None
            device_confirmation = None
            if quota_recovery.is_monitor_recovery(value.get("profile"), value.get("pause_scope")):
                if not machine.is_self or not hub.is_hub():
                    raise ValueError("配对设备恢复只支持账号所在 Hub。")
                context = quota_recovery.managed_network_context(value, raw.get("network_context"))
                route = client_network.hub.browser_route(raw.get("connection"))
                route = route.consume(raw.get("confirmation"), scope,
                    {"pause_id": value["pause_id"], "network_context": context}, quota_recovery.approval_action(value))
            else:
                if raw.get("connection"):
                    raise ValueError("此来源的恢复须使用账号所在机器的网络。")
                token = raw.get("confirmation")
                expected = value["pause_id"]
                if getattr(machine, "quota_device_fingerprint", None) and not machine.is_self:
                    device, _, _ = device_recovery.connected(machine)
                    if not isinstance(token, str) or token.count(".") != 1:
                        raise client_network.NetworkError("请先预览并确认该设备的出口。", 409)
                    token, ticket = token.split(".")
                    expected = [expected, scope, device.id, ticket]
                    device_confirmation = (device, ticket)
                UPSTREAM_APPROVALS.consume(token, quota_recovery.approval_action(value), scope, expected)
        except (codex_accounts.ActionError, client_network.NetworkError) as exc:
            refuse(exc, exc.status)
            return
        except (ValueError, UnicodeDecodeError):
            refuse("恢复目标或请求格式无效。", 400, "request_invalid")
            return
        with QUOTA_REFRESH.recovery_scope() as available:
            if not available:
                refuse("已有配额操作，请等待结束后再核对暂停状态。", reason="operation_busy")
                return
            submitted = False
            try:
                if route:
                    codex_accounts.manager.bind_recovery_network(value["profile"][8:], value["operation_id"], value["pause_id"],
                        context, route, pause_scope=value.get("pause_scope"), mode=value.get("mode"))
                if value.get("mode") in {"reauthorize", "verify_login"}:
                    verify_saved = value["mode"] == "verify_login"
                    if not machine.is_self or not hub.is_hub():
                        refuse("此异步重新授权入口只支持账号所在 Hub 本机。", reason="source_unavailable")
                        return
                    current = QUOTA_REFRESH.recovery_status(machine, **({"profile": value["profile"], "pause_scope": "account"}
                        if value.get("pause_scope") == "account" else {}))
                    binding = {k: value[k] for k in ("pause_id", "operation_id", "account_id", "account_label")}
                    if verify_saved:
                        binding.update({k: value[k] for k in ("source_digest", "credential_digest")})
                    binding["account_label"] = binding["account_label"].casefold()
                    if value.get("pause_scope") == "account":
                        binding["pause_scope"] = "account"
                    if ((current.get("account") or {}).get("credential_recovery" if verify_saved else "login_recovery") != binding
                            or (current.get("account") or {}).get("quota_profile") != value["profile"]):
                        raise codex_accounts.ActionError("重新授权的当前来源或账号绑定已变化。", 409, "task_changed")
                    def publication(block):
                        return QUOTA_REFRESH.managed_recovery_publication(machine, value["profile"], block,
                            expected_source=current["source_host_identity"])
                    submitted = True
                    account = codex_accounts.manager.start_reauthorization(value["profile"][len("monitor-"):],
                        binding, publication=publication, **({"network_route": route} if route else {}),
                        **({"verify_saved": True} if verify_saved else {}), **({"request_id": request_id} if request_id else {}))
                    self._send_json({"ok": True, "login_pending": True, "account": account}, status=202)
                    return
                submitted = True
                receipt, status = QUOTA_REFRESH.recover(machine, value, **({"network_route": route} if route else {}),
                                                        **({"device_confirmation": device_confirmation} if device_confirmation else {}))
                if receipt.get("started") is False:
                    refuse(receipt["error"], status, receipt["reason"])
                    return
                self._send_json(receipt, status=status)
            except quota_refresh.AdmissionRefused as exc:
                refuse(exc, exc.status)
            except (codex_accounts.ActionError, client_network.NetworkError, ValueError) as exc:
                if not submitted or isinstance(exc, codex_accounts.RecoveryNotStarted):
                    refuse(exc, getattr(exc, "status", 409), "worker_not_started" if submitted else None)
                elif isinstance(exc, codex_accounts.ActionError):
                    self._send_json({"error": str(exc)}, status=exc.status)
                else:
                    self._send_json({"error": "恢复回执未能确认或保存，请核对目标机器状态；不要重复探测。"}, status=500)
            except Exception:
                if submitted:
                    self._send_json({"error": "恢复回执未能确认或保存，请核对目标机器状态；不要重复探测。"}, status=500)
                else:
                    refuse("本机未能完成恢复准备，未启动上游请求。", 500)


    def _handle_account_memory_remove(self):
        # Browser admission is shared by every mutation in do_POST.
        if self.headers.get_content_type() != "application/json":
            self._send_json(
                {"error": "Content-Type 必须是 application/json"}, status=400
            )
            return
        try:
            content_length = int(self.headers.get("Content-Length", ""))
            if content_length < 0:
                raise ValueError("negative Content-Length")
            payload = json.loads(self.rfile.read(content_length))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "请求体必须是合法的 JSON"}, status=400)
            return
        provider = payload.get("provider") if isinstance(payload, dict) else None
        account_id = payload.get("account_id") if isinstance(payload, dict) else None
        observed_at = payload.get("observed_at") if isinstance(payload, dict) else None
        account_label = payload.get("account_label", UNSPECIFIED_ACCOUNT_LABEL) if isinstance(payload, dict) else UNSPECIFIED_ACCOUNT_LABEL
        if account_label is not UNSPECIFIED_ACCOUNT_LABEL and account_label is not None and (
            not isinstance(account_label, str) or not account_label
        ):
            self._send_json({"error": "account_label must be null or a non-empty string"}, status=400)
            return
        if provider not in ("claude", "codex") or not isinstance(
            account_id, str
        ) or not account_id or not isinstance(observed_at, str) or not observed_at or (
            parse_observed_at(observed_at) is None
        ):
            self._send_json(
                {
                    "error": (
                        "provider must be claude or codex and account_id must be "
                        "a non-empty string; observed_at must be a non-empty "
                        "ISO-8601 string"
                    )
                },
                status=400,
            )
            return
        try:
            with generation.generation_admission_snapshot() as admission:
                live_rate_limits = QUOTA_VIEW.live_from_admission(admission)
            status, receipt = ACCOUNT_MEMORY.remove(
                provider, account_id, observed_at, live_rate_limits, account_label=account_label
            )
        except Exception as exc:
            logger.exception(
                "account memory removal failed: %s: %s",
                type(exc).__name__,
                exc,
            )
            self._send_json(
                {"error": "账号记录的移除没有写入成功"},
                status=500,
            )
            return
        self._send_json(receipt, status=status)

    def _handle_restart(self):
        # HTTP threads must open independent locks rather than sharing the
        # command-line parent's inherited descriptor through process env.
        guard = deployment_guard.deployment_lock(ROOT, inherit=False)
        try:
            guard.__enter__()
        except (OSError, ValueError):
            self._send_json({"restarting": False, "error": "Installation or service change is busy or its lock is unavailable; retry after it finishes."}, status=409)
            return
        scheduled = False
        try:
            errors = _compile_check()
            if errors:
                self._send_json({"restarting": False, "error": errors[0]})
                return
            self._send_json({"restarting": True})
            try:
                self.wfile.flush()
            except OSError:
                pass
            logger.info("restart requested via /api/restart; re-executing")
            _schedule_reexec(guard)
            scheduled = True
        finally:
            if not scheduled:
                guard.__exit__(None, None, None)

    def _handle_request(self, send_body=True):
        parsed = urlparse(self.path)
        if parsed.path == '/api/runtime-context':
            target = hub_reads.origin()
            local_owner = (hub.local_machine() if target and self._local_network_address()
                           and self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}" else None)
            self._send_json({'host': socket.gethostname(), 'subject_id': self.server.local_network.subject_id,
                             'local_network': self._local_network_address(), 'hub_url': target,
                             'local_account_machine': local_owner,
                             'statistics_source': 'hub' if target else 'local'}, send_body=send_body)
            return
        if parsed.path == '/api/local-network':
            if self._check_local_network_boundary(send_body=send_body):
                try:
                    self._send_json(self.server.local_network.read(), send_body=send_body)
                except Exception as exc:
                    logger.warning('Local network read failed: %s', type(exc).__name__)
                    self._send_json({'error': '本机读取未完成；上次快照仍可查看，请稍后更新本机。'}, status=503, send_body=send_body)
            return
        if parsed.path == '/api/local-network/probe':
            self._send_json({'error': '主动诊断必须明确点击并使用 POST。'}, status=405, send_body=send_body)
            return
        if parsed.path == '/api/network/cache':
            self._send_json(self.server.views.network.cached(), send_body=send_body)
            return
        target = hub_reads.origin()
        if target and parsed.path.startswith('/api/session/') and not hub_reads.supports(parsed.path):
            self._send_json({'error': '会话标识无效；未读取本机统计。'}, status=400, send_body=send_body)
            return
        if target and self._hub_action_path(parsed.path):
            self._forward_hub_action(parsed, send_body=send_body)
            return
        if parsed.path.startswith(("/api/client-accounts", "/api/local-client-accounts")):
            self._handle_client_accounts(parsed, send_body=send_body)
            return
        if target and hub_reads.supports(parsed.path):
            if self.headers.get('X-Agent-Monitor-Read-Hop'):
                self._send_json({'error': 'Hub 配置形成循环；请核对机器角色与 Hub 地址。'}, status=502, send_body=send_body)
                return
            try:
                with diagnostics.monitor.stage("hub_read"):
                    result = hub_reads.read(parsed.path, parse_qs(parsed.query), target=target)
                self._send_json(result, send_body=send_body, compress=True)
            except Exception as exc:
                logger.warning('Hub read failed: %s', type(exc).__name__)
                message = (str(exc) if isinstance(exc, hub_reads.HubConnectTimeout) else
                           '统计服务暂不可用；请稍后重试。网络诊断仍可使用。')
                self._send_json({'error': message, 'failure_type': type(exc).__name__},
                                status=502, send_body=send_body)
            return
        if parsed.path == "/api/quota-settings":
            self._handle_quota_settings(parsed, send_body=send_body)
            return
        if parsed.path in ("/api/quota-recovery", "/api/quota-recovery/incident"):
            incident = parsed.path == "/api/quota-recovery/incident"
            if incident and not self._check_browser_boundary("action", send_body=send_body):
                return
            query = parse_qs(parsed.query)
            config = sync.load_machine_config()
            name = _first(query, "machine", "")
            machine = next((m for m in config.by_name.values() if m.is_self), None) if name == "self" else config.by_name.get(name)
            if machine is None:
                self._send_json({"error": "请选择已配置的机器。"}, status=400, send_body=send_body)
                return
            try:
                options = {}
                if "pause_scope" in query:
                    from agent_monitor.quota import quota_recovery
                    profile, pause_scope = _first(query, "profile", ""), _first(query, "pause_scope", "")
                    quota_recovery.validate_selection(profile, pause_scope)
                    options = {"profile": profile, "pause_scope": pause_scope}
                if incident:
                    options["incident"] = True
                if not options and getattr(machine, "quota_device_fingerprint", None) and not machine.is_self and _first(query, "summary", "") == "1":
                    _, identity, report = device_recovery.connected(machine)
                    if report["clear"]:
                        self._send_json({"machine": machine.name, "source_host_identity": identity,
                                         "observed_at": report["observed_at"], "pause": None, "active": None}, send_body=send_body)
                        return
                self._send_json(QUOTA_REFRESH.recovery_status(machine, **options), send_body=send_body)
            except device_recovery.DeviceUnavailable as exc:
                diagnostics.monitor.record_failure("admission", exc)
                self._send_json({"error": str(exc)}, status=503, send_body=send_body)
            except Exception as exc:
                diagnostics.monitor.record_failure("admission", exc)
                self._send_json({"error": f"未取得 {machine.name} 可核验的当前状态。请维护者检查该设备的连接和采集身份，再更新状态。此次读取未发出上游请求。"}, status=503, send_body=send_body)
            return
        if parsed.path in ("/api/codex-accounts", "/api/codex-accounts/receipts", "/api/codex-accounts/observed"):
            self._handle_codex_accounts(parsed.path, send_body=send_body)
            return
        query = parse_qs(parsed.query)
        if parsed.path == "/api/refresh" or (
                parsed.path.startswith("/api/") and "1" in query.get("force", ())):
            self._send_json({"error": "显式刷新请使用 POST。"}, status=405, send_body=send_body)
            return
        if self._local_network_address() and hub_reads.supports(parsed.path):
            # Opening a local dashboard is a read, including standalone installs.
            # Collection/quota updates remain behind the explicit POST refresh.
            query['sync'] = ['0']
        try:
            if parsed.path.startswith("/api/session/"):
                session_id = unquote(parsed.path[len("/api/session/") :])
                self._send_json(session_detail(session_id, _first(query, "machine", ""), query, views=self.server.views), send_body=send_body, compress=True)
                return
            route = self.server.routes.get(parsed.path)
            if route:
                self._send_json(route(query), send_body=send_body, compress=True)
                return
            if parsed.path in ("/", "/explore", "/sessions", "/network", "/guide", "/collection", "/accounts", "/ip-check-docs") or parsed.path in GUIDE_PAGES or parsed.path.startswith("/web/"):
                self._serve_static(parsed.path, send_body=send_body)
                return
            self.send_error(404)
        except query_view.ViewUnavailable as exc:
            self._send_json({"error": str(exc)}, status=503, send_body=send_body)
        except Exception as exc:
            logger.exception("Request failed: %s", exc)
            self.send_error(500, str(exc))

    def log_message(self, fmt, *args):
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, payload, status=200, send_body=True, compress=False):
        with diagnostics.monitor.stage("json_encode"):
            data = json.dumps(payload, default=_json_default).encode("utf-8")
        self._send_json_bytes(data, status=status, send_body=send_body, compress=compress)

    def _send_json_bytes(self, data, status=200, send_body=True, compress=False):
        encoded = False
        if compress:
            with diagnostics.monitor.stage("response_compression"):
                data, encoded = asset_delivery.encode(data, self.headers)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if compress:
            self.send_header("Vary", "Accept-Encoding")
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            if send_body:
                with diagnostics.monitor.stage("response_body_write"):
                    self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # Preserve the incomplete diagnostic. A second response would
            # both misreport a handler failure and write to the same peer.
            self.close_connection = True
            return
        self._response_complete = True

    def _serve_static(self, path, send_body=True):
        if path == "/":
            file_path = WEB_ROOT / "index.html"
        elif path == "/explore":
            file_path = WEB_ROOT / "explore.html"
        elif path == "/sessions":
            file_path = WEB_ROOT / "sessions.html"
        elif path == "/network":
            file_path = WEB_ROOT / "network.html"
        elif path == "/collection":
            file_path = WEB_ROOT / "collection.html"
        elif path == "/accounts":
            file_path = WEB_ROOT / "accounts.html"
        elif path == "/guide":
            file_path = WEB_ROOT / "guide.html"
        elif path in GUIDE_PAGES:
            file_path = WEB_ROOT / GUIDE_PAGES[path]
        elif path == "/ip-check-docs":
            file_path = ROOT / "ip_check" / "README.md"
        elif path.startswith("/web/"):
            # Containment is judged on the requested path, not on where it
            # resolves: hub deployments symlink web/vendor to the checkout that
            # ran install.sh, and judging the resolved target sent every asset
            # behind that link to 404 — three blank charts and system fonts,
            # with no message. Traversal is a property of the request itself.
            normalized = posixpath.normpath(path)
            if not normalized.startswith("/web/"):
                self.send_error(404)
                return
            file_path = WEB_ROOT / normalized[len("/web/"):]
        else:
            self.send_error(404)
            return

        try:
            resolved = file_path.resolve()
            if not resolved.is_file():
                self.send_error(404)
                return
            version, assets = asset_delivery.snapshot(WEB_ROOT)
            if file_path.is_relative_to(WEB_ROOT):
                data = assets[file_path.relative_to(WEB_ROOT).as_posix()]
            else:
                data = asset_delivery.read(resolved)
        except (OSError, KeyError):
            self.send_error(404)
            return

        content_type = mimetypes.guess_type(str(resolved))[0]
        if content_type is None and resolved.suffix == ".md":
            content_type = "text/markdown"
        if content_type is None:
            content_type = "application/octet-stream"
        cacheable = path.startswith("/web/") and resolved.suffix != ".html"
        if resolved.suffix == ".html":
            data = asset_delivery.html(data, version)
        request_version = parse_qs(urlparse(getattr(self, "path", "")).query).get("v", [])
        cache_control = ("private, max-age=31536000, immutable"
                         if cacheable and request_version == [version]
                         else "no-cache" if cacheable else "no-store")
        headers = getattr(self, "headers", {})
        compressible = resolved.suffix in {".html", ".css", ".js", ".svg", ".md"}
        encoded = False
        if compressible:
            data, encoded = asset_delivery.encode(data, headers)
        etag = '"%s"' % hashlib.sha256(data).hexdigest()
        if cacheable and etag in [part.strip().removeprefix("W/") for part in
                                 getattr(self, "headers", {}).get("If-None-Match", "").split(",")]:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        if cacheable:
            self.send_header("ETag", etag)
        self.end_headers()
        if send_body:
            self.wfile.write(data)


def _first(query, key, default):
    values = query.get(key)
    return values[0] if values else default


def _json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError("Unsupported JSON value: %r" % (value,))


def main():
    global _BIND_HOST, _BIND_PORT
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=39001)
    args = parser.parse_args()
    _BIND_HOST, _BIND_PORT = args.host, args.port

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    diagnostics.monitor.start(ROOT / "state" / "diagnostics")
    COLLECTION.start()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    logger.info("agent-monitor listening on http://%s:%s", args.host, args.port)
    def terminate(signum, frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    if hub.is_hub():
        state = ROOT / "state"
        state.mkdir(parents=True, exist_ok=True)
        # launchd bypasses the standalone launcher; register this exact instance.
        process_identity.record(state, ROOT, os.getpid())
        (state / "port").write_text(str(args.port))
        (state / "pid").write_text(str(os.getpid()))

    COLLECTION.start_schedule()
    try:
        server.serve_forever()
    finally:
        COLLECTION.stop()
        diagnostics.monitor.close()
        try:
            client_accounts.manager.close()
            codex_accounts.manager.close()
        finally:
            client_network.hub.close()
            COLLECTION.close()
            server.server_close()


if __name__ == "__main__":
    main()
