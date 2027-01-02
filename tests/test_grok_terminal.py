"""The real receiver and synthetic points. No provider, screen or credential access."""
import http.client
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import grok_metrics as metrics, grok_terminal as terminal
from agent_monitor.accounts.client_accounts import Manager
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.cli.client import launch
from agent_monitor.snapshots import client_quota


A = ("test-session", "account-A", "team-A", "alice@example.org")
B = ("other-session", "account-B", "team-B", None)


def packet(*points, kind="grok_code.session.count", service="grok-cli", scope="ai.xai.grok_code", at=None):
    value = ExportMetricsServiceRequest()
    resource = value.resource_metrics.add()

    def put(attrs, items):
        for key, text in items:
            if text is not None:
                attr = attrs.add()
                attr.key = key
                attr.value.string_value = text

    put(resource.resource.attributes, [("service.name", service), ("user.id", "wrong"),
                                       ("app.entrypoint", "tui"), ("grok_code.schema.version", "v1")])
    source = resource.scope_metrics.add()
    source.scope.name = scope
    metric = source.metrics.add()
    metric.name = kind
    for item in points:
        point = metric.sum.data_points.add()
        point.time_unix_nano = time.time_ns() if at is None else at
        point.as_int = 1
        put(point.attributes, zip(("session.id", "user.id", "team.id", "user.email", "organization.id"), item))
        put(point.attributes, [("irrelevant", "never-persist")])
    return value.SerializeToString()


def send(endpoint, body, path=None):
    url = urlsplit(endpoint)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=2)
    try:
        conn.request("POST", path or url.path, body, {"Content-Type": "application/x-protobuf"})
        return conn.getresponse().status
    finally:
        conn.close()


class MetricsTests(unittest.TestCase):
    def test_every_attribute_must_belong_to_the_same_authenticated_session(self):
        for points, attrs in [
            ([A], {"kind": "grok_code.startup.total"}), ([B], {}), ([A, B], {}),
            ([A, (A[0], A[1], "other")], {}), ([A, (A[0], "other", A[2], A[3])], {}),
            ([(A[0], A[1]), (A[0], None, A[2])], {}), ([A + ("another-scope",)], {}),
            ([A], {"at": 1}), ([A], {"at": time.time_ns() + 10**12}),
            ([A], {"service": "other"}), ([A], {"scope": "other"}),
            ([(A[0], "bad id", A[2])], {}), ([(*A[:3], "bad")], {})]:
            with self.subTest(points=points, attrs=attrs):
                observed = metrics.Observation(A[0])
                observed.receive(packet(*points, **attrs))
                self.assertIsNone(observed.result())
        no_mail = metrics.Observation(B[0])
        self.assertTrue(no_mail.receive(packet(B)))
        self.assertNotIn("email", no_mail.result())
        self.assertEqual(no_mail.result()["account_id"], B[1])

    def test_first_observation_survives_repeated_export_but_not_a_conflict(self):
        with metrics.receiver(A[0]) as (capture, url):
            for path in ("/v1/logs", "/v1/traces", "/v1/metrics"):
                self.assertEqual(send(url, packet(B), path), 404)
            self.assertEqual(send(url, packet(A)), 200)
            first = capture.result()
            self.assertEqual(first["email"], A[3])
            self.assertEqual(send(url, packet(A, A)), 200)
            self.assertEqual(capture.result(), first)
            self.assertEqual(send(url, packet(B)), 400)
        self.assertIsNone(capture.result())
        with self.assertRaises(OSError):
            send(url, b"")
        for bad in (b"", b"\x00", bytes(metrics.MAX_BYTES + 1)):
            self.assertFalse(metrics.Observation(A[0]).receive(bad))

    def test_incomplete_last_export_invalidates_earlier_point(self):
        with metrics.receiver(A[0]) as (capture, url):
            self.assertEqual(send(url, packet(A)), 200)
            target = urlsplit(url)
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=4)
            try:
                conn.request("POST", target.path, b"x", {"Content-Type": "application/x-protobuf",
                                                         "Content-Length": "2"})
                with self.assertRaises(http.client.RemoteDisconnected):
                    conn.getresponse()
            finally:
                conn.close()
        self.assertIsNone(capture.result())


class TerminalTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.home = self.root / ".grok"
        self.home.mkdir()
        (self.home / "config.toml").write_text("[ui]\n")
        self.store = Store(self.root / "clients", registry.CLIENTS["grok"], "worker")
        for item in (patch.object(registry.Client, "executable", return_value=Path("/fake/grok")),
                     patch.object(hub_config, "local_machine", return_value="worker"),
                     patch.object(terminal, "supported", return_value=True),
                     patch.dict(os.environ, {"HOME": str(self.root), "XAI_API_KEY": "never-persist"}, clear=True)):
            item.start()
            self.addCleanup(item.stop)

    def view(self, **kwargs):
        groups = Manager(self.store.root).view("worker", **kwargs)["providers"]
        return next(row for row in groups if row["id"] == "grok")["accounts"][0]

    def runner(self, command, *, env, exit_code=0):
        self.assertIn("--no-leader", command)
        self.assertNotIn("XAI_API_KEY", env)
        self.assertEqual(env["GROK_SHARED_DAEMON"], "0")
        self.assertEqual(env["OTEL_LOGS_EXPORTER"], "none")
        self.assertEqual(env["OTEL_TRACES_EXPORTER"], "none")
        self.assertEqual(env["GROK_HOME"], str(self.home))
        session_id = command[command.index("--session-id") + 1]
        path = env["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"]
        self.assertEqual(urlsplit(path).hostname, "127.0.0.1")
        self.assertEqual(send(path, packet((session_id, *A[1:]))), 200)
        return SimpleNamespace(returncode=exit_code)

    @patch.object(terminal, "_settings", return_value=None)
    def test_control_lock_cannot_suppress_the_work_receipt(self, _):
        def runner(command, env):
            sid = command[command.index("--session-id") + 1]
            self.assertEqual(send(env["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"],
                                  packet((sid, *A[1:]), kind="grok_code.turn.count")), 200)
            return SimpleNamespace(returncode=0)

        with patch.object(terminal, "save", side_effect=ActionError("concurrent read", 409)) as save, \
                patch("agent_monitor.accounts.native_work.complete", return_value=True) as complete:
            self.assertEqual(launch(self.store, "native", runner=runner), 0)
            save.assert_called_once()
            complete.assert_called_once()
            self.assertEqual(complete.call_args.args[-1], A[1:])

    @patch.object(terminal, "_settings", return_value=None)
    def test_unregistered_to_observation_to_passive_hub_without_account_authority(self, _):
        self.assertTrue(self.view()["setup_only"])
        self.assertEqual(launch(self.store, "native", runner=self.runner), 0)
        for row in (self.view(), self.view(receipts=True), self.view(observed=True)):
            self.assertNotIn("setup_only", row)
            self.assertEqual(row["observe_launch"], terminal.COMMAND)
            self.assertEqual(row["observed_identity"]["account_id"], A[1])
            self.assertIsNone(row["identity"])
            self.assertFalse(row["bound"])
            self.assertTrue({"login", "send", "quota", "auto"} <= row["unavailable"].keys())
        outgoing = client_quota.attach({}, self.store.root)
        self.assertNotIn("never-persist", json.dumps(outgoing))
        fact = outgoing[client_quota.BLOCK]["providers"]["grok"][0]
        fact.update(automatic=True, launch="never-persist")
        fact["observed_identity"].update(session_id="never-persist")
        meta = {"published_at": "2027-01-01T01:02:03Z", "rate_limits": outgoing}
        remote = SimpleNamespace(admitted=[SimpleNamespace(host="worker", meta=meta)], config=SimpleNamespace())
        rows = client_quota.observations(remote, "hub")
        passive = rows[0]["accounts"][0]
        self.assertNotIn("never-persist", json.dumps(passive))
        self.assertFalse(passive["automatic"])
        self.assertIsNone(passive["identity"])
        self.assertEqual(passive["observed_identity"], row["observed_identity"])
        self.assertTrue(passive["snapshot_published_at"].startswith("2027-01-01"))
        self.assertFalse(client_quota.observations(remote, "worker"))
        for key, value in (("quota", {}), ("identity", {"account_id": "fake"}), ("id", "a"*32)):
            with patch.dict(fact, {key: value}):
                self.assertFalse(client_quota.observations(remote, "hub"))

    @patch.object(terminal, "_settings", return_value=None)
    def test_late_exit_wrong_owner_nonzero_and_disabled(self, _):
        failed = lambda *a, **kw: self.runner(*a, **kw, exit_code=1)
        self.assertEqual(launch(self.store, "native", runner=failed), 1)
        self.assertTrue(self.view()["setup_only"])
        self.assertEqual(launch(self.store, "native", runner=self.runner), 0)
        value, problem = terminal.observation(self.store)
        self.assertIsNone(problem)
        older = dict(value, account_id=B[1], observed_at="2000-01-01T01:02:03Z")
        self.assertFalse(terminal.save(self.store, older, "initial"))
        self.assertFalse(terminal.save(self.store, value, "other"))
        wrong = Store(self.store.root, self.store.client, "other")
        self.assertIsNone(terminal.observation(wrong)[0])
        with self.store.edit() as state:
            state["profiles"]["native"]["disabled"] = True
        with self.assertRaises(ActionError):
            launch(self.store, "native", runner=self.runner)
        self.assertEqual(terminal.observation(self.store)[0], value)

    @unittest.skipUnless(hasattr(__import__("hashlib"), "file_digest"), "Python 3.11+ for this native entry")
    def test_existing_telemetry_project_and_environment_are_left_alone(self):
        with patch.object(Path, "cwd", return_value=self.root / "project"):
            with patch.dict(os.environ, OTEL_EXPORTER_OTLP_ENDPOINT="third-party"):
                with self.assertRaises(ActionError):
                    launch(self.store, "native", runner=self.runner)
            (self.home / "config.toml").write_text("[telemetry]\notel_enabled = true\n")
            with self.assertRaises(ActionError):
                launch(self.store, "native", runner=self.runner)
            self.assertIn("true", (self.home / "config.toml").read_text())
