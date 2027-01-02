"""Only the identity point of the Grok session requested by this invocation."""
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import math
import secrets
import socket
import threading
import time

from agent_monitor.accounts import client_policy, grok_client
from agent_monitor.contracts.session import timestamp


MAX_BYTES = 1_048_576
SOURCE = "Grok 终端"
LOGIN = "Grok 登录记录"
_RESOURCE = {"service.name": "grok-cli", "app.entrypoint": "tui", "grok_code.schema.version": "v1"}
_FIELDS = {"session.id", "user.id", "team.id", "user.email", "deployment.id", "organization.id"}


def identity_fields(value):
    """Only account and team identifiers and an optional display email."""
    if not isinstance(value, dict):
        return None
    uid = grok_client._safe_id(value.get("account_id"))
    team = grok_client._safe_id(value.get("workspace"))
    email = value.get("email")
    if not uid or not team:
        return None
    result = {"account_id": uid, "workspace": team}
    if email is not None:
        if (not client_policy.printable(email, 254) or any(c.isspace() or c in "<>" for c in email)
                or email.count("@") != 1 or not all(email.split("@"))):
            return None
        result["email"] = email
    return result


def display(value):
    """Re-project even owner-provided metadata. Never return a binding or session ID."""
    fields = identity_fields(value)
    if fields and value.get("source") in (SOURCE, LOGIN) and (at := timestamp(value.get("observed_at"))):
        return dict(fields, observed_at=at, source=value["source"])


def _attributes(items, keys):
    fields = {}
    for item in items:
        key = item.key
        if key in keys:
            if key in fields or item.value.WhichOneof("value") != "string_value":
                raise ValueError
            fields[key] = item.value.string_value
    return fields


class Observation:
    def __init__(self, session_id):
        from google.protobuf.message import DecodeError
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

        self.decode = ExportMetricsServiceRequest.FromString
        self.errors = (ValueError, TypeError, UnicodeError, DecodeError)
        self.session_id = session_id
        self.started = time.time_ns()
        self.value = None
        self.invalid = False
        self.work = False

    def receive(self, raw):
        if self.invalid:
            return False
        try:
            if not 0 < len(raw) <= MAX_BYTES:
                raise ValueError
            for resource in self.decode(raw).resource_metrics:
                if _attributes(resource.resource.attributes, _RESOURCE) != _RESOURCE:
                    raise ValueError
                for scope in resource.scope_metrics:
                    if scope.scope.name != "ai.xai.grok_code":
                        raise ValueError
                    for metric in scope.metrics:
                        if metric.name in ("grok_code.session.count", "grok_code.turn.count"):
                            if not metric.HasField("sum"):
                                raise ValueError
                            for point in metric.sum.data_points:
                                identified = self._observe(point)
                                if metric.name == "grok_code.turn.count":
                                    if not identified:
                                        raise ValueError
                                    self.work = True
        except self.errors:
            self.invalid = True
            return False
        return True

    def _observe(self, point):
        fields = _attributes(point.attributes, _FIELDS)
        if not any(k in fields for k in _FIELDS - {"session.id"}):
            return  # pre-authentication point
        number = getattr(point, point.WhichOneof("value") or "missing", None)
        if (fields.get("session.id") != self.session_id or point.flags
                or "deployment.id" in fields or "organization.id" in fields
                or not self.started <= point.time_unix_nano <= time.time_ns()
                or number is None or not math.isfinite(number) or number <= 0):
            raise ValueError
        candidate = display({"source": SOURCE, "observed_at": datetime.now(timezone.utc).isoformat(),
                             "account_id": fields.get("user.id"), "workspace": fields.get("team.id"),
                             "email": fields.get("user.email")})
        if not candidate:
            raise ValueError
        if self.value is None:
            self.value = candidate
        elif dict(candidate, observed_at=self.value["observed_at"]) != self.value:
            raise ValueError  # another account or team in this invocation
        return True

    def result(self):
        return None if self.invalid or not self.value else dict(self.value)


@contextmanager
def receiver(session_id):
    """Bind only loopback. The child's exit closes the receiver before committing."""
    observation = Observation(session_id)
    path = "/" + secrets.token_urlsafe(32)

    class Server(HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(1)
            return connection, address

        def process_request(self, connection, address):
            # Socket timeouts are per read. Bound even a slow stream of bytes
            # so a partial export cannot keep the terminal alive on shutdown.
            def interrupt():
                observation.invalid = True
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = threading.Timer(3, interrupt)
            timer.daemon = True
            timer.start()
            try:
                super().process_request(connection, address)
            finally:
                timer.cancel()
                timer.join()

        def handle_error(self, *args):
            observation.invalid = True  # no diagnostics containing request data

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != path:
                self.send_error(404)
                return
            headers = self.headers
            lengths = headers.get_all("Content-Length", [])
            if (headers.get_content_type() != "application/x-protobuf"
                    or "Content-Encoding" in headers or "Transfer-Encoding" in headers
                    or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                    or len(lengths[0]) > 7 or not 0 < int(lengths[0]) <= MAX_BYTES):
                observation.invalid = True
                self.send_error(400)
                return
            size = int(lengths[0])
            try:
                raw = self.rfile.read(size)
            except OSError:
                observation.invalid = True
                return
            if len(raw) != size or not observation.receive(raw):
                observation.invalid = True
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield observation, f"http://127.0.0.1:{server.server_port}{path}"
        finally:
            server.shutdown()
            thread.join()
