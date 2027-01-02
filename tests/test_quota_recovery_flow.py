"""Quota failure evidence and recovery use fabricated accounts and isolated state."""
import json
import tempfile
import io
import http.client
import threading
import subprocess
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

from agent_monitor import diagnostics
from agent_monitor.snapshots import exporter
from agent_monitor.quota import quota_refresh
from agent_monitor.quota import quota_recovery
from agent_monitor.quota import quota_sync
from agent_monitor.runtime import hub
from agent_monitor import http_server as server
from parsers import RateLimits
from parsers import accounts, codex


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        from parsers.codex_profiles import SessionLinks
        for patch in (mock.patch('parsers.codex_profiles.session_links', return_value=SessionLinks()),
                      mock.patch('parsers.codex_profiles.discover', return_value=[]),
                      mock.patch('agent_monitor.quota.quota_service.managed_codex_rate_limits', return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)

    def test_private_diagnostic_context_survives_storage_and_readback(self):
        from agent_monitor.accounts.upstream_controls import Controls
        for detail in (
                'error sending request for url (https://chatgpt.com/backend-api/wham/usage)',
                'https://example.test/check?workspace=ordinary-workspace&request_id=' + 'a' * 48,
                'unfamiliar provider failure; correlation=' + 'b' * 48):
            with self.subTest(detail=detail), tempfile.TemporaryDirectory() as tmp:
                controls = Controls(Path(tmp))
                lease = controls.acquire('codex')
                lease.pause('fixture', failure={'stage': 'quota_read', 'detail': detail})
                lease.close()
                saved = Controls(Path(tmp)).read('codex')['pause']['failure']
                self.assertEqual(saved['detail'], detail)
                self.assertEqual(diagnostics.safe_failure(saved), saved)

    def test_dashboard_does_not_republish_stored_error_fragments(self):
        old = 'quota read interrupted {"refresh_token": [redacted] "PRIVATE_FRAGMENT" ] }'
        block = {"account_id": "a", "account_label": "a@example.test", "account_state": "known",
                 "refresh_error": old, "query_state": "error", "refresh_failure": {"rpc_data": old},
                 "refresh_pause": {"id": "fixture", "failure": {"detail": old}},
                 "quota_update": {"native": True, "eligible": True, "follow_used": False, "disabled": False}}
        source = SimpleNamespace(host="fixture", meta={"rate_limits": {"codex": block}})
        before = json.dumps(block)
        with mock.patch("agent_monitor.hub_config.enabled", return_value=False):
            result = server.QUOTA_VIEW.live_from_admission(SimpleNamespace(admitted=[source]))["codex"]
        row, = result["accounts"]
        failure, = result["refresh_errors"]
        for value in (row["refresh_error"], row["quota_updates"][0]["reason"], failure["reason"]):
            self.assertIn("quota read interrupted", value)
        self.assertEqual(failure["pause"]["id"], "fixture")
        self.assertNotIn("PRIVATE_FRAGMENT", json.dumps(result))
        self.assertEqual(json.dumps(block), before)

    def test_remote_egress_preview_runs_installed_target_bridge(self):
        machine = SimpleNamespace(name="macbook", ssh_host="macbook", is_self=False)
        payload = {"checked_host": "macbook", "targets": [{}, {}]}
        completed = subprocess.CompletedProcess(
            ["ssh"], 0, stdout=json.dumps(payload), stderr="",
        )
        with mock.patch.object(quota_recovery.subprocess, "run", return_value=completed) as run:
            self.assertEqual(quota_recovery.preview_egress(machine), payload)
        command = run.call_args.args[0]
        self.assertEqual(command[-2:], ["macbook", "~/.local/bin/agent-monitor quota-recover --egress-preview"])
        self.assertEqual(run.call_args.kwargs["timeout"], 25)

    def test_url_credentials_are_removed_without_losing_endpoint_context(self):
        for url, secrets in (
                ('https://fixture-user:fixture-pass@example.test/path?mode=quota', ['fixture-user', 'fixture-pass']),
                ('https://example.test/path?access%5Ftoken=fixture-token&mode=quota', ['fixture-token']),
                ('https://example.test/path?X-Amz-Signature=fixture-signature&mode=quota', ['fixture-signature']),
                ('https://example.test/path#access_token=fixture-fragment&mode=quota', ['fixture-fragment'])):
            with self.subTest(url=url):
                detail = diagnostics.safe_upstream_detail('request failed (' + url + ')')
                self.assertIn('example.test/path', detail)
                self.assertIn('mode=quota', detail)
                self.assertTrue(detail.endswith(')'))
                for secret in secrets:
                    self.assertNotIn(secret, detail)
                self.assertEqual(diagnostics.safe_upstream_detail(detail), detail)

    def test_credential_named_and_nested_url_parameters_are_removed(self):
        for detail, secret in (
                ('request failed (https://example.test/check?credential=SECRET_CRED)', 'SECRET_CRED'),
                ('request failed (https://example.test/check?jwt=SECRET_JWT)', 'SECRET_JWT'),
                ('https://example.test/cb?redirect=https%3A%2F%2Fupstream.test%2Fcb%3Fapi_key%3DFIXTURE_APIKEY', 'FIXTURE_APIKEY'),
                ('https://example.test/cb?redirect=https%3A%2F%2Ffixture-user%3Afixture-pass%40upstream.test%2Fcb', 'fixture-pass'),
                ('request failed (https://example.test/check?redirect=https%3A%2F%2Fupstream.test%2Fcb%3Faccess_token%3DSECRET_NESTED)', 'SECRET_NESTED')):
            with self.subTest(detail=detail):
                result = diagnostics.safe_upstream_detail(detail)
                self.assertNotIn(secret, result)

    def test_noncredential_parameter_names_keep_diagnostic_context(self):
        detail = ('https://example.test/usage?max_tokens=8192&token_count=123'
                  '&tokenizer=cl100k_base&credential_source=local&notsecret=ordinary')
        self.assertEqual(diagnostics.safe_upstream_detail(detail), detail)

    def test_header_schemes_and_multi_cookie_values_never_survive_projection(self):
        for message, secrets in (("Authorization: Basic dXNlcjpwYXNz", ["dXNlcjpwYXNz"]),
                ("Cookie: first=one; session=fixture-secret", ["one", "fixture-secret"]),
                ("X-API-Key: fixture-private", ["fixture-private"]),
                ('{"refreshToken":"fixture-token"}', ["fixture-token"]),
                ("Proxy-Authorization: Digest username=fixture-user, response=fixture-response", ["fixture-user", "fixture-response"])):
            with self.subTest(message=message):
                facts = diagnostics.safe_failure({"detail": "Request rejected. " + message})
                self.assertIn("Request rejected", facts["detail"])
                for secret in secrets:
                    self.assertNotIn(secret, json.dumps(facts))

    def test_gui_timeout_cleanup_cannot_drop_captured_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(hub, "ROOT", Path(tmp)),\
                mock.patch.object(hub.hub_config, "configuration", return_value={"quota_interval_seconds": 3600}):
            state = Path(tmp) / "state"
            state.mkdir()
            import time
            (state / "quota-collection-at").write_text(str(time.time()))
            request_path = state / "quota-refresh-request-v2.json"
            exclusions = {"codex": ["a" * 64]}
            hub._write_quota_message(request_path, {"nonce": "b" * 32, "blocked_accounts": exclusions})
            original = hub._pending_quota_request
            def capture_then_delete():
                request = original()
                request_path.unlink(missing_ok=True)
                return request
            done = threading.Event()
            def query(**kwargs):
                self.assertEqual(kwargs["blocked_accounts"], exclusions)
                done.set()
                return {"codex": {}, "claude": {}}
            with mock.patch.object(hub, "_pending_quota_request", side_effect=capture_then_delete),\
                    mock.patch("agent_monitor.quota.quota_service.rate_limits", side_effect=query) as read,\
                    mock.patch("agent_monitor.accounting.rollup.run", side_effect=lambda: done.wait(2)):
                hub.collect()
            read.assert_called_once()
            receipt = json.loads((state / "quota-refresh-receipt-v2.json").read_text())
            self.assertEqual(receipt["blocked_accounts"], exclusions)

    def test_passive_pause_without_reading_still_exposes_recovery_target(self):
        from agent_monitor.accounts.upstream_controls import Controls
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(exporter, "ROOT", Path(tmp)),\
                mock.patch("agent_monitor.hub_config.enabled", return_value=False),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=accounts.Account("a", "a@example.test")),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits") as query:
            controls = Controls(Path(tmp) / "state/upstream_controls")
            lease = controls.acquire("codex")
            lease.pause("fixture")
            lease.close()
            block = exporter._rate_limits(refresh=False)["codex"]
            self.assertEqual(block["account_id"], "a")
            self.assertEqual(block["query_state"], "paused")
            self.assertEqual(block["refresh_pause"]["id"], controls.read("codex")["pause"]["id"])
            query.assert_not_called()

    def test_recovery_preflight_binds_id_as_well_as_label_and_rejects_stale_window(self):
        from agent_monitor.accounts.upstream_controls import Controls
        account = accounts.Account("a", "fixture@example.test")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(exporter, "ROOT", Path(tmp)),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=account),\
                mock.patch.object(accounts, "CODEX_AUTH", Path(tmp) / "auth.json"),\
                mock.patch("parsers.codex_profiles.discover", return_value=[]),\
                mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", return_value=RateLimits(5, 1, None, None)) as query:
            accounts.CODEX_AUTH.write_text("{}")  # The test supplies the account and the reading.
            controls = Controls(Path(tmp) / "state/upstream_controls")
            lease = controls.acquire("codex")
            lease.pause("fixture")
            lease.close()
            pause_id = controls.read("codex")["pause"]["id"]
            with self.assertRaises(quota_refresh.RefreshError):
                exporter.recover_codex_quota(account.label, pause_id, expected_id="wrong")
            query.assert_not_called()
            with self.assertRaises(quota_refresh.RefreshError):
                exporter.recover_codex_quota(account.label, pause_id, expected_id="a")
            query.assert_called_once()
            self.assertIn("pause", controls.read("codex"))
            self.assertFalse((Path(tmp) / "state/quota_snapshot.json").exists())

    def test_round_unknown_dispatch_stops_later_provider_calls(self):
        machines = [{"name": n, "ssh_host": n, "self": False} for n in ("one", "two")]
        output = io.StringIO()
        # The remote may have called the provider before this timeout.
        with mock.patch("agent_monitor.quota.quota_sync.sys.stdin", io.StringIO(json.dumps(machines))),\
                mock.patch("agent_monitor.quota.quota_sync.sys.stdout", output),\
                mock.patch("agent_monitor.quota.quota_sync.sync_process.watch_parent"),\
                mock.patch("agent_monitor.quota.quota_sync.subprocess.run", side_effect=subprocess.TimeoutExpired("fixture", 1)) as remote:
            quota_sync._worker()
        self.assertEqual(remote.call_count, 1)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertIn("尚未尝试", rows[1]["error"])

    def test_exclusions_scope_known_unknown_and_local_failures(self):
        fingerprint = "a" * 64
        for state, evidence, expected in (("paused", fingerprint, {"codex": [fingerprint]}),
                ("failed", None, {"codex": ["*"]}), ("local_unavailable", None, {}),
                ("unknown", fingerprint, {"codex": ["*"]})):
            with self.subTest(state=state):
                blocked = {}
                quota_sync.accumulate_exclusions(blocked, {"error": None, "payload": {"rate_limits": {
                    "claude": {}, "codex": {"refresh_error": "fixture", "query_state": state,
                    "refresh_failure": {"account_fingerprint": evidence}}}}})
                self.assertEqual(blocked, expected)

    def test_restricted_gui_request_requires_matching_acknowledgement(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(hub, "ROOT", Path(tmp)),\
                mock.patch.object(hub, "QUOTA_POLL_INTERVAL", .001):
            state = Path(tmp) / "state"
            exclusions = {"codex": ["a" * 64]}
            def respond(_):
                request = json.loads((state / "quota-refresh-request-v2.json").read_text())
                self.assertFalse((state / "quota-refresh-request.json").exists())
                self.assertEqual(request["blocked_accounts"], exclusions)
                hub._write_quota_message(state / "quota-refresh-receipt-v2.json", {
                    **request, "rate_limits": {"codex": {}, "claude": {}}})
            with mock.patch.object(hub, "_kick_quota_collector", side_effect=respond):
                self.assertEqual(hub.request_quota_refresh(timeout=.1, blocked_accounts=exclusions), {"codex": {}, "claude": {}})

    def test_rpc_reason_survives_failure_projection_without_credentials(self):
        error = {"code": -32603, "message": 'request failed body=' + json.dumps({
            "status": 401, "error": {"code": "token_revoked", "message":
            "Session revoked. Authorization: Bearer secret-fixture-token https://host.test/?token=secret-fixture-url"}})}
        facts = diagnostics.safe_failure(quota_refresh._rpc_failure(error, 2))
        self.assertEqual(facts.get("upstream_code"), "token_revoked")
        self.assertIn("Session revoked", facts.get("detail", ""))
        self.assertNotIn("secret-fixture", json.dumps(facts))
        unknown = quota_refresh._rpc_failure({"code": -32603, "message": "connection closed before response"}, 2)
        self.assertIn("connection closed", unknown.get("detail", ""))

    def test_session_reading_identifies_its_source(self):
        stamp = "2026-10-26T06:00:00Z"
        value = codex._build_rate_limits({"secondary": {"used_percent": 2}}, stamp, "fixture", {})
        self.assertEqual(value.quota_observation, {
            "source": "codex_session", "observed_at": stamp, "session_id": "fixture"})

    def test_scoped_failure_does_not_query_same_account_or_block_independent_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = accounts.Account("fixture", "one@example.test")
            b = accounts.Account("other", "two@example.test")
            blocked = {"codex": [quota_refresh.account_fingerprint("codex", a)]}
            with mock.patch.object(exporter, "ROOT", Path(tmp)), mock.patch("agent_monitor.hub_config.enabled", return_value=False),\
                 mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=a),\
                 mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=b),\
                 mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                 mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                 mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=quota_refresh.NotSignedIn("fixture")) as query:
                result = exporter._rate_limits(refresh=True, blocked_accounts=blocked)
            self.assertEqual([c.args[0] for c in query.call_args_list], ["claude"])
            self.assertEqual(result["codex"]["query_state"], "blocked")


class RecoveryHttpTests(unittest.TestCase):
    def test_sync_refusal_reports_no_start_but_submitted_read_keeps_unknown(self):
        from contextlib import nullcontext
        from agent_monitor.snapshots import generation
        with tempfile.TemporaryDirectory() as tmp:
            manager = quota_sync.Manager(Path(tmp) / "receipts.json")
            machine = SimpleNamespace(name="fixture")
            origin = SimpleNamespace(host="fixture", meta={"source_host_identity": "host"})
            account = {"account_id": "fixture-account", "account_label": "owner@example.test"}
            request = {**account, "machine": machine.name, "pause_id": "a"*32}
            allowed = {"account": account, "pause": {"id": request["pause_id"]}}
            with mock.patch.object(generation, "generation_admission_snapshot",
                    side_effect=lambda: nullcontext(SimpleNamespace(admitted=[origin]))), \
                 mock.patch.object(manager, "merge", return_value={}), \
                 mock.patch.object(quota_recovery, "run", side_effect=TimeoutError) as submit:
                for current, expected_code in (({**allowed, "account": {**account, "blocked_reason":"shared pause"}}, 409),
                        ({**allowed, "account": {}}, 409), (ValueError("unavailable"), 503)):
                    with self.subTest(current=current), mock.patch.object(manager, "recovery_status", side_effect=[current]):
                        receipt, code = manager.recover(machine, request)
                    self.assertEqual(code, expected_code)
                    self.assertIs(receipt.get("ok"), False)
                    self.assertIs(receipt.get("started"), False)
                    self.assertEqual(receipt["reason"], "source_unavailable" if code == 503 else "task_changed")
                submit.assert_not_called()
                with mock.patch.object(manager, "recovery_status", return_value=allowed):
                    with self.assertRaises(TimeoutError):
                        manager.recover(machine, request)
                submit.assert_called_once()
                submit.side_effect = None
                submit.return_value = {"ok": False, "started": False, "reason": "task_changed",
                                       "retry_after_seconds": 60, "error": "missing remote receipt"}
                with mock.patch.object(manager, "recovery_status", return_value=allowed):
                    receipt, code = manager.recover(machine, request)
                self.assertEqual((code, receipt), (409, {"ok": False, "error": "missing remote receipt"}))

    def test_origin_identity_busy_and_success_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = quota_sync.Manager(Path(tmp) / "receipts.json")
            machine = SimpleNamespace(name="fixture", ssh_host="fixture", is_self=True)
            request = dict(machine="fixture", account_id="a", account_label="a@example.test", pause_id="a" * 32)
            block = {"account_id": "a", "account_label": "a@example.test", "refresh_error": "paused"}
            current = SimpleNamespace(host="fixture", meta={"source_host_identity": "host-fixture", "rate_limits": {"claude": None, "codex": block}})
            admitted = mock.MagicMock()
            admitted.__enter__.return_value = SimpleNamespace(admitted=[current])
            network = {"policy": "chromium-system", "coverage": "recent_connections_only", "events": []}
            auth_result = {"outcome": "quota_confirmed", "initial_failure": {"stage": "quota_read", "http_status": 401, "upstream_code": "token_revoked"}}
            receipt = {"ok": True, "block": {**block, "refresh_error": None}, "source_host_identity": "host-fixture", "exporter_commit": "a" * 40, "network": network, "authentication_recovery": auth_result}
            with mock.patch.object(server, "QUOTA_REFRESH", manager),\
                    mock.patch("agent_monitor.http_server.sync.load_machine_config", return_value=SimpleNamespace(by_name={"fixture": machine})),\
                    mock.patch("agent_monitor.http_server.generation.generation_admission_snapshot", return_value=admitted),\
                    mock.patch("agent_monitor.quota.quota_recovery.read_status", return_value={"source_host_identity":"host-fixture", "account":block, "pause":{"id":"a"*32}, "active":None}),\
                    mock.patch("agent_monitor.quota.quota_recovery.run", return_value=receipt) as run:
                request_finished = threading.Event()

                class Handler(server.Handler):
                    def _send_json(self, value, status=200, **kwargs):
                        if status in (200, 500):
                            if not manager.recovering:
                                raise AssertionError("recovery must remain occupied during response delivery")
                        return super()._send_json(value, status=status, **kwargs)

                    def finish(self):
                        try:
                            super().finish()
                        finally:
                            request_finished.set()

                httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                thread = threading.Thread(target=httpd.serve_forever)
                thread.start()
                def post(value=request, origin=None):
                    value = dict(value)
                    if origin is None and "confirmation" not in value and value.get("account_id") == request["account_id"]:
                        value["confirmation"] = server.UPSTREAM_APPROVALS.issue("quota-recovery", quota_recovery.approval_scope(value), value["pause_id"])
                    request_finished.clear()
                    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
                    try:
                        connection.request("POST", "/api/quota-recovery", json.dumps(value), {"Content-Type": "application/json", "X-Agent-Monitor": "action", "Origin": origin or f"http://127.0.0.1:{httpd.server_port}"})
                        response = connection.getresponse()
                        body = json.loads(response.read())
                        # A response can arrive before the handler's finally
                        # clears recovering; finish one scenario before the next.
                        self.assertTrue(request_finished.wait(3), "HTTP handler did not finish")
                        if response.status == 200:
                            self.assertEqual(body["network"], network)
                            self.assertEqual(body["authentication_recovery"], auth_result)
                        return response.status
                    finally:
                        connection.close()
                try:
                    self.assertEqual(post(origin="https://untrusted.test"), 403)
                    self.assertEqual(post({**request, "machine": "unknown"}), 400)
                    self.assertEqual(post({**request, "account_id": "other"}), 409)
                    manager.recovering = True
                    self.assertEqual(post(), 409)
                    manager.recovering = False
                    run.assert_not_called()
                    for alternate in (dict(profile="native"), dict(account_label="other@example.test"),
                                      dict(profile="", pause_scope="native")):
                        with self.subTest(alternate=alternate):
                            token = server.UPSTREAM_APPROVALS.issue(
                                "quota-recovery", quota_recovery.approval_scope(request), request["pause_id"])
                            self.assertEqual(post({**request, **alternate, "confirmation": token}), 409)
                    run.assert_not_called()
                    confirmation = server.UPSTREAM_APPROVALS.issue("quota-recovery", quota_recovery.approval_scope(request), request["pause_id"])
                    self.assertEqual(post({**request, "confirmation": confirmation}), 200)
                    run.assert_called_once()
                    stored = json.loads(manager.path.read_text())
                    self.assertIsNone(stored["machines"]["fixture"]["payload"]["rate_limits"]["codex"]["refresh_error"])
                    self.assertFalse(manager.recovering)
                    revision = manager.revision
                    with mock.patch("agent_monitor.quota.quota_sync.write_message", side_effect=OSError("fixture disk failure")):
                        self.assertEqual(post(), 500)
                    self.assertFalse(manager.recovering)
                    self.assertEqual(manager.revision, revision)
                    self.assertEqual(json.loads(manager.path.read_text()), stored)
                    with mock.patch("agent_monitor.quota.quota_recovery.run", return_value={**receipt, "source_host_identity": "wrong-host"}):
                        self.assertEqual(post(), 500)
                    self.assertFalse(manager.recovering)
                    self.assertEqual(manager.revision, revision)
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    thread.join(2)


if __name__ == "__main__":
    unittest.main()
