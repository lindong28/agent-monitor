"""Exercise real HTTP admission; no provider or credential-store access."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from agent_monitor.accounts import codex_accounts
from agent_monitor import http_server as server
from agent_monitor import diagnostics
from agent_monitor.network import client_network
from tests.test_codex_accounts import seed_auth


class AccountHttpTests(unittest.TestCase):
    def setUp(self):
        dns = mock.patch.object(server.socket, "getfqdn", return_value="fixture.example")
        dns.start()
        self.addCleanup(dns.stop)
        patch = mock.patch.object(codex_accounts, "START_INTERVAL_SECONDS", 0)
        patch.start()
        self.addCleanup(patch.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manager = codex_accounts.Manager(Path(temporary.name) / "profiles")
        self.real_catalog = server.QUOTA_VIEW.action_catalog
        catalog = mock.patch.object(server.QUOTA_VIEW, "action_catalog", side_effect=lambda: [
            {"account_state": "known", "account_id": a["account_id"], "account_label": a["email"]}
            for a in self.manager.list()["accounts"]])
        catalog.start()
        self.addCleanup(catalog.stop)
        patch = mock.patch.object(codex_accounts, "manager", self.manager)
        patch.start()
        self.addCleanup(patch.stop)
        self.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        thread.start()
        def close():
            self.http.shutdown()
            self.http.server_close()
            thread.join(2)
            self.manager.close()
        self.addCleanup(close)
        self.host = "127.0.0.1:%s" % self.http.server_port
        self.route = client_network.hub.register("fixture-browser-device")
        self.addCleanup(self.route.close)
        self.connection = {"id": self.route.id, "capability": self.route.browser}

    def request(self, path="", body=None, headers=None, method=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=3)
        try:
            default = {"X-Agent-Monitor": "codex-accounts", "Origin": "http://" + self.host, "Content-Type": "application/json"}
            default.update(headers or {})
            default = {k: v for k, v in default.items() if v is not None}
            connection.request(method or ("POST" if body is not None else "GET"), "/api/codex-accounts" + path,
                               body=json.dumps(body) if body is not None else None, headers=default)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_observed_cards_use_current_membership_without_materializing_or_reconciling(self):
        manager = self.manager
        wanted = manager.add("a@example.test", "alpha")
        removed = manager.add("b@example.test", "beta")
        retained = manager.add("c@example.test", "gamma")
        row = dict(account_state="known", account_id="alpha", account_label="A@example.test")
        (manager.root / "batch.json").write_text(json.dumps({"id": "batch", "profile_ids": [retained["id"]]}))
        (manager.root / "quota-batch.json").write_text(json.dumps({"id": "q", "profile_ids": [wanted["id"]]}))
        def files():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in manager.root.parent.rglob("*") if p.is_file()}
        with mock.patch.object(server.QUOTA_VIEW, "action_catalog", return_value=[row]) as catalog, \
                mock.patch.object(server.hub_reads, "origin", return_value=None), \
                mock.patch.object(manager, "add", side_effect=AssertionError), \
                mock.patch.object(manager, "read", side_effect=AssertionError), \
                mock.patch.object(manager.controls, "current", side_effect=AssertionError):
            start = files()
            self.assertEqual(self.request("/observed", headers={"X-Agent-Monitor": None})[0], 403)
            status, data = self.request("/observed")
            self.assertEqual(status, 200)
            self.assertEqual({a["id"]: a["eligible"] for a in data["accounts"]},
                             {wanted["id"]: True, retained["id"]: False})
            self.assertNotIn(removed["id"], json.dumps(data))
            self.assertEqual(data["quota_batch"]["items"][0]["profile_id"], wanted["id"])
            for change in (dict(account_id="other"), dict(account_label="another@example.test")):
                catalog.return_value = [{**row, **change}]
                self.assertEqual(self.request("/observed")[0], 409)
            self.assertEqual(files(), start)

            catalog.return_value = [row]
            directory = manager.directory(wanted["id"])
            record = manager._stored_record(directory)
            record["operation"] = {"id": "incomplete", "stage": "sending"}
            manager.save(directory, record)
            start = files()
            self.assertEqual(self.request("/observed")[0], 409)
            self.assertEqual(files(), start)


    def test_account_list_identifies_the_installed_management_machine(self):
        for owner in ("mon-hub", None):
            with self.subTest(owner=owner), mock.patch.object(server.hub, "local_machine", return_value=owner), \
                    mock.patch.object(server.hub_reads, "origin", return_value=None):
                status, data = self.request()
                self.assertEqual(status, 200)
                self.assertEqual(data["management_machine"], owner)

    def test_stored_receipts_skip_discovery_and_reconciliation(self):
        manager = self.manager
        account = manager.add("original@example.test", "private-workspace")
        pid = account["id"]
        directory = manager.directory(pid)
        operation = dict(id="private-operation", batch_id="private-batch", stage="partial",
                         message_status="succeeded", quota_status="failed",
                         diagnostics={"detail": "SECRET_RECEIPT"})
        record = manager.read(directory)
        record.update(operation=operation)
        manager.save(directory, record)
        (manager.root / "batch.json").write_text(json.dumps({"id": operation["batch_id"], "profile_ids": [pid]}))
        controls = manager.controls
        pause = dict(id="private-event", reason="quotaReadFailed",
                     source=dict(action="send", operation_id=operation["id"], profile_id=pid))
        controls.root.mkdir(exist_ok=True)
        controls._save("codex", {"version": 1, "pause": pause})
        def snapshot():
            return {p: p.read_bytes() for p in manager.root.parent.rglob("*") if p.is_file()}
        before = snapshot()
        with mock.patch.object(manager, "discover", side_effect=AssertionError), \
                mock.patch.object(manager, "read", side_effect=AssertionError), \
                mock.patch.object(controls, "current", side_effect=AssertionError), \
                mock.patch.object(server.hub, "local_machine", return_value="owner"), \
                mock.patch.object(server.hub_reads, "origin", return_value=None):
            self.assertEqual(self.request("/receipts", headers={"X-Agent-Monitor": "action"})[0], 403)
            code, receipt = self.request("/receipts")
            self.assertEqual(code, 200)
            self.assertEqual(receipt["management_machine"], "owner")
            self.assertEqual(receipt["origin"], receipt["items"][0])
            self.assertEqual(receipt["origin"]["operation"], receipt["operation"])
            self.assertEqual(receipt["origin"]["quota"], "failed")
            self.assertEqual(snapshot(), before)
            for secret in ("SECRET_RECEIPT", "private-", "original@", pid):
                self.assertNotIn(secret, json.dumps(receipt))
            record.update(operation=dict(operation, id="other", batch_id=None), batch_result=operation)
            manager.save(directory, record)
            _, changed = self.request("/receipts")
            self.assertIsNone(changed["origin"])
            self.assertEqual(changed["items"], receipt["items"])
            record.update(restrictions={"quota": {"category": "usageLimitExceeded"}},
                          last_quota={"observed_at": "2025-01-01T00:00:00Z", "seven_day_resets_at": 4102444800})
            manager.save(directory, record)
            self.assertTrue(self.request("/receipts")[1]["items"][0]["quota_limited"])
            record["last_quota"]["seven_day_resets_at"] = 1735776000
            manager.save(directory, record)
            self.assertFalse(self.request("/receipts")[1]["items"][0]["quota_limited"])
            for automatic, mode, supplied, owner in [
                    (True, "temporary_quota_transport", {}, "owner"), (True, "temporary_quota_503", {}, "owner"),
                    (False, "temporary_quota_transport", {}, None), (True, "other", {}, None),
                    (True, "temporary_quota_503", {"machine": "peer"}, "peer")]:
                controls._save("codex", {"version": 1, "last_recovery": {"ok": True, "automatic": automatic,
                    "original_pause": pause, "request": dict(supplied, mode=mode, pause_id=pause["id"])}})
                self.assertEqual(self.request("/receipts")[1]["recovery"]["machine"], owner)

    def test_add_list_and_forget_use_private_store(self):
        status, account = self.request("/add", {"email": "one@example.com", "account_id": "workspace-one"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request()[1]["accounts"][0]["id"], account["id"])
        self.assertEqual(self.request("/forget-login", {"id": account["id"]})[0], 200)
        self.assertEqual(self.request("/start", {"id": "../../outside"})[0], 400)

    def test_egress_preview_admission_never_discovers_or_runs_accounts(self):
        with mock.patch.object(server.account_egress, 'preview', return_value={'targets': []}) as preview,\
                mock.patch.object(self.manager, 'discover') as discover,\
                mock.patch.object(self.manager, 'start') as start:
            self.assertEqual(self.request('/egress-preview', {}, {'Origin': 'https://other.example'})[0], 403)
            preview.assert_not_called()
            self.assertEqual(self.request('/egress-preview', {})[0], 403)
            self.assertEqual(self.request('/egress-preview', {'connection': self.connection})[0], 200)
            connection = http.client.HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
            try:
                connection.request('GET', '/api/codex-accounts/egress-preview')
                response = connection.getresponse()
                self.assertEqual(response.status, 404)
                response.read()
            finally:
                connection.close()
            preview.assert_called_once()
            discover.assert_not_called(); start.assert_not_called()

    def test_local_upstream_preview_issues_single_use_approval_without_device_route(self):
        machine = SimpleNamespace(name='fixture', ssh_host='fixture', is_self=True)
        config = SimpleNamespace(by_name={'fixture': machine})
        with mock.patch.object(server.sync, 'load_machine_config', return_value=config), \
                mock.patch('agent_monitor.quota.quota_recovery.preview_egress', return_value={'targets': [], 'checked_host': 'fixture'}) as preview:
            status, value = self.request('/egress-preview', {
                'approval_action': 'quota-recovery', 'approval_scope': ['fixture', 'account', 'a@example.test', 'source:native'],
                'approval_expected': 'pause-id', 'approval_machine': 'fixture'})
            self.assertEqual(status, 200)
            self.assertTrue(value['confirmation'])
            self.assertEqual(value['confirmation_ttl_seconds'], server.client_network.APPROVAL_TTL_SECONDS)
            preview.assert_called_once_with(machine)

    def test_stale_or_ambiguous_recovery_preview_refused_before_network(self):
        machine = SimpleNamespace(name="fixture", is_self=True)
        with mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(by_name={"fixture": machine})), \
                mock.patch('agent_monitor.quota.quota_recovery.preview_egress') as preview:
            for suffix in ([], ["a@example.test", "native"], ["a@example.test", "profile:"],
                           ["a@example.test", "profile:monitor-abc", "account"]):
                with self.subTest(suffix=suffix):
                    status, result = self.request("/egress-preview", {"approval_action": "quota-recovery",
                        "approval_scope": ["fixture", "account", *suffix], "approval_expected": "pause-id",
                        "approval_machine": "fixture"})
                    self.assertEqual(status, 409)
                    self.assertNotIn("confirmation", result)
                    self.assertIn("页面", result["error"])
            preview.assert_not_called()

    def test_unavailable_legacy_preview_cannot_issue_approval(self):
        from agent_monitor.quota import quota_recovery
        machine = SimpleNamespace(name="fixture", is_self=False)
        with mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(by_name={"fixture": machine})), \
                mock.patch.object(quota_recovery, "preview_egress", side_effect=quota_recovery.EgressPreviewError("fixture unavailable")):
            status, result = self.request("/egress-preview", {"approval_action": "quota-recovery",
                "approval_scope": ["fixture", "account", "a@example.test", "source:native"], "approval_expected": "pause-id", "approval_machine": "fixture"})
            self.assertEqual(status, 503)
            self.assertNotIn("confirmation", result)

    def test_remote_quota_preview_uses_owning_machine_bridge(self):
        machine = SimpleNamespace(name='macbook', ssh_host='macbook', is_self=False)
        config = SimpleNamespace(by_name={'macbook': machine})
        target_preview = {'targets': [{}, {}], 'checked_host': 'macbook'}
        with mock.patch.object(server.sync, 'load_machine_config', return_value=config), \
                mock.patch('agent_monitor.quota.quota_recovery.preview_egress', return_value=target_preview) as preview, \
                mock.patch.object(server.account_egress, 'preview', side_effect=AssertionError('Hub egress must not be used')):
            status, value = self.request('/egress-preview', {
                'approval_action': 'quota-recovery', 'approval_scope': ['macbook', 'account', 'a@example.test', 'profile:work'],
                'approval_expected': 'pause-id', 'approval_machine': 'macbook'})
        self.assertEqual(status, 200)
        self.assertTrue(value['confirmation'])
        preview.assert_called_once_with(machine)

    def test_unexpected_failure_can_be_found_by_http_diagnostic_id(self):
        with tempfile.TemporaryDirectory() as directory:
            monitor = diagnostics.Monitor()
            monitor.path = Path(directory)
            self.addCleanup(monitor.close)
            with mock.patch.object(diagnostics, "monitor", monitor),\
                    mock.patch.object(self.manager, "discover", side_effect=PermissionError(13, "secret-fixture")):
                with self.assertLogs("diagnostics", level="ERROR"):
                    status, body = self.request()
            self.assertEqual(status, 500)
            failure_id = body["error"].split("诊断标识：")[1]
            monitor.tick()
            events = (monitor.path / "events.jsonl").read_text()
            event = next(json.loads(line) for line in events.splitlines()
                         if json.loads(line).get("failure_id") == failure_id)
            self.assertEqual(event["failure"]["errno"], 13)
            self.assertIn("http_server.py", str(event["failure"]["frames"]))
            self.assertNotIn("secret-fixture", events + json.dumps(body))
            self.assertEqual(self.request()[0], 200)

    def test_cross_origin_missing_header_and_rebinding_are_refused(self):
        for headers in ({"Origin": "https://other.example"}, {"Origin": None},
                        {"X-Agent-Monitor": None}, {"Sec-Fetch-Site": "cross-site"},
                        {"Host": "attacker.example", "Origin": "http://attacker.example"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/add", {"email": "one@example.com"}, headers)[0], 403)
        self.assertEqual(self.request(headers={"X-Agent-Monitor": None})[0], 403)
        self.assertEqual(self.manager.list()["accounts"], [])

    def test_local_quota_clear_rejects_stale_actions_and_preserves_a_shared_pause(self):
        account = self.manager.add("local@example.com", "workspace-local")
        directory = self.manager.directory(account["id"])
        record = self.manager.read(directory)
        record["restrictions"] = {"quota": {"category": "usageLimitExceeded", "created_at": codex_accounts.now()}}
        self.manager.save(directory, record)
        lease = self.manager.controls.acquire("codex")
        lease.pause("operationFailed")
        lease.close()
        pause = self.manager.list()["upstream_pause"]
        revision = self.request()[1]["accounts"][0]["quota_hold_revision"]
        payload = {"id": account["id"], "revision": revision}
        with mock.patch.object(self.manager, "rpc_factory", side_effect=AssertionError("must not launch")) as factory:
            self.assertEqual(self.request("/clear-quota-hold", payload, {"Origin": "https://other.example"})[0], 403)
            self.assertEqual(self.request("/clear-quota-hold", {**payload, "revision": "stale"})[0], 409)
            status, result = self.request("/clear-quota-hold", payload)
            self.assertEqual(status, 200)
            self.assertNotIn("quota", result.get("restrictions", {}))
            self.assertTrue(result["quota_clearance"]["needs_recheck"])
            self.assertEqual(self.request("/clear-quota-hold", payload)[0], 409)
            self.assertEqual(self.manager.list()["upstream_pause"], pause)
            factory.assert_not_called()

    def test_reviewed_resume_checks_origin_and_revision_without_launch(self):
        account = self.manager.add("local@example.com", "workspace-local")
        directory = self.manager.directory(account["id"])
        record = self.manager.read(directory)
        record["operation"] = {"id": "original-operation", "stage": "failed", "message_status": "unknown"}
        record["restrictions"] = {"rate_limit": {"category": "rateLimitExceeded", "created_at": codex_accounts.now()},
                                  "quota": {"category": "usageLimitExceeded", "created_at": codex_accounts.now()}}
        self.manager.save(directory, record)
        lease = self.manager.controls.acquire("codex")
        lease.pause("operationFailed")
        lease.close()
        pause = self.manager.list()["upstream_pause"]
        payload = {"id": account["id"], "operation_id": "original-operation", "pause_id": pause["id"]}
        with mock.patch.object(self.manager, "rpc_factory", side_effect=AssertionError("must not launch")) as factory:
            self.assertEqual(self.request("/resume", payload, {"Origin": "https://other.example"})[0], 403)
            self.assertEqual(self.request("/resume", {**payload, "operation_id": "stale"})[0], 409)
            self.assertEqual(self.request("/resume", {**payload, "pause_id": "stale"})[0], 409)
            self.assertIn("rate_limit", self.manager.view(directory)["restrictions"])
            status, data = self.request("/resume", payload)
            self.assertEqual(status, 200)
            self.assertEqual(set(data["restrictions"]), {"quota"})
            self.assertEqual(data["operation"], record["operation"])
            self.assertIsNone(self.manager.list()["upstream_pause"])
            factory.assert_not_called()

    def test_login_route_is_explicit_and_has_same_origin_admission(self):
        account = self.manager.add("login@example.com", "workspace-login")
        with mock.patch.object(self.manager, "start", return_value={"accepted": True}) as start:
            self.assertEqual(self.request("/login", {"id": account["id"]}, {"Origin": "https://other.example"})[0], 403)
            start.assert_not_called()
            payload = {"id": account["id"], "connection": self.connection,
                       "approval_expected": None,
                       "confirmation": self.route.issue([account["id"]], None, "login")}
            self.assertEqual(self.request("/login", payload)[0], 200)
            start.assert_called_once_with(account["id"], login_only=True, network_route=self.route)

    def test_single_account_upstream_actions_require_action_bound_confirmation(self):
        account = self.manager.add("refresh@example.com", "workspace-refresh")
        with mock.patch.object(self.manager, "start", return_value={"accepted": True}) as start:
            base = {"id": account["id"], "connection": self.connection, "approval_expected": None}
            self.assertEqual(self.request("/refresh", base)[0], 409)
            self.assertEqual(self.request("/login", {**base, "confirmation": self.route.issue([account["id"]], None, "refresh")})[0], 409)
            start.assert_not_called()
            token = self.route.issue([account["id"]], None, "refresh")
            self.assertEqual(self.request("/refresh", {**base, "confirmation": token})[0], 200)
            self.assertEqual(start.call_args.kwargs["network_route"], self.route)

    def test_single_account_route_failure_does_not_queue_operation(self):
        account = self.manager.add("route-failure@example.com", "workspace-route-failure")
        self.route.close()
        with self.assertRaises(client_network.NetworkError):
            self.manager.start(account["id"], refresh_only=True, network_route=self.route)
        self.assertIsNone(self.manager.view(self.manager.directory(account["id"]))["operation"])

    def test_invalid_payloads_do_not_create_profiles_or_leak_errors(self):
        for body in ([], {"email": "invalid"}, {"email": "x" * 4097}):
            self.assertEqual(self.request("/add", body)[0], 400)
        self.assertEqual(self.request("/add", {}, {"Content-Type": "text/plain"})[0], 400)
        with mock.patch.object(self.manager, "list", side_effect=ValueError("SECRET_FIXTURE_TOKEN")):
            status, value = self.request()
        self.assertEqual(status, 500)
        self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(value))

    def test_batch_routes_require_current_id_and_preserve_duplicate_requests(self):
        self.assertEqual(self.request("/batch-start", {})[0], 400)
        self.assertEqual(self.request("/batch-start", {"expected_batch_id": None})[0], 400)
        for email in ("one@example.com", "two@example.com"):
            self.request("/add", {"email": email, "account_id": "workspace-" + email})
        ids = [a["id"] for a in self.manager.list()["accounts"]]
        def start_payload():
            return {"expected_batch_id": None, "profile_ids": ids, "connection": self.connection,
                    "confirmation": self.route.issue(ids, None)}
        with mock.patch.object(self.manager, "rpc_factory", side_effect=codex_accounts.ActionError("fixture: not signed in")):
            status, data = self.request("/batch-start", start_payload())
            self.assertEqual(status, 200)
            batch_id = data["batch"]["id"]
            with self.manager.guard:
                jobs = list(self.manager.jobs.values())
            for job in jobs:
                job["thread"].join(3)
                self.assertFalse(job["thread"].is_alive())
            status, duplicate = self.request("/batch-start", start_payload())
            self.assertEqual(status, 200)
            self.assertEqual(duplicate["batch"]["id"], batch_id)
            self.assertEqual(len(duplicate["batch"]["items"]), 2)
            self.assertEqual(self.request("/batch-retry", {"batch_id": "old", "connection": self.connection})[0], 409)
            self.assertEqual(self.request("/batch-retry", {"batch_id": batch_id, "connection": self.connection,
                                                             "confirmation": self.route.issue(ids, batch_id, "batch-retry")})[0], 200)
            self.manager.close()
        self.assertEqual(self.request("/batch-start", {"expected_batch_id": batch_id}, {"Origin": "https://other.example"})[0], 403)

    def test_release_and_retry_use_the_owners_exact_failed_turn_and_one_confirmation(self):
        m = self.manager
        account = m.add("member@example.com", "workspace")
        pid = account["id"]
        seed_auth(m, account)
        account = m.read(m.directory(pid))
        account["operation"] = {"id": "ef1ee550-3daa-438b-92c3-f3418335258c", "stage": "failed",
            "batch_id": "original", "refresh_only": False, "message_status": "failed", "quota_status": "not_read",
            "failure": {"stage": "sending", "category": "unknown", "turn_status": "failed"}}
        directory = m.directory(pid)
        m.save(directory, account)
        codex_accounts.write_record(m.root / "batch.json", {"id": "original", "profile_ids": [pid],
                                    "network_device": {"id": self.route.id}})
        lease = m.controls.acquire("codex")
        lease.pause("operationFailed", failure={"stage": "sending", "account_profile": "monitor-" + pid,
                    "account_fingerprint": m.receipt_result(account, None)["member"]},
                    source={"profile_id": pid, "operation_id": account["operation"]["id"], "action": "send"})
        lease.close()
        release = self.request()[1]["accounts"][0]["send_recovery"]
        body = {"id": pid, "binding": release}
        with mock.patch.object(m, "open_rpc") as rpc:
            self.assertEqual(self.request("/release-send-pause", body, {"Origin": "https://other.example"})[0], 403)
            self.assertEqual(self.request("/release-send-pause", body)[0], 200)
            self.assertEqual(self.request("/release-send-pause", body)[0], 409)
            rpc.assert_not_called()
        binding = self.request()[1]["accounts"][0]["send_recovery"]
        self.assertEqual(binding["action"], "retry-send")
        payload = {"id": pid, "connection": self.connection, "approval_expected": binding}
        preview = {"profile_ids": [pid], "connection": self.connection, "approval_expected": binding,
                   "approval_action": "retry-send"}
        facts = {"generation": 1, "routes": {host: "DIRECT" for host in client_network.PREVIEW_ORIGINS}}
        with mock.patch.object(server.account_egress, "preview", return_value=facts) as observe, \
                mock.patch.object(self.route, "observe", return_value=facts), \
                mock.patch.object(m, "launch", side_effect=lambda item: item[-1].close()) as launch:
            self.assertEqual(self.request("/egress-preview", {**preview, "profile_ids": [pid, pid]})[0], 409)
            self.assertEqual(self.request("/egress-preview", {**preview, "approval_expected": release})[0], 409)
            observe.assert_not_called()
            self.assertEqual(self.request("/retry-send", payload)[0], 409)
            token = self.route.issue([pid], binding, "batch-start", preview=facts)
            self.assertEqual(self.request("/retry-send", {**payload, "confirmation": token})[0], 409)
            def confirmed():
                status, value = self.request("/egress-preview", preview)
                self.assertEqual(status, 200, value)
                return {**payload, "confirmation": value["confirmation"]}
            expired = confirmed()
            with mock.patch.object(client_network, "APPROVAL_TTL_SECONDS", -1):
                self.assertEqual(self.request("/retry-send", confirmed())[0], 409)
            self.assertEqual(self.request("/retry-send", {**expired, "approval_expected": release})[0], 409)
            self.assertEqual(self.request("/retry-send", expired)[0], 409)
            # Two open dialogs for the same failure still permit only one launch.
            first, second = confirmed(), confirmed()
            self.assertEqual(self.request("/retry-send", {**confirmed(), "id": "other"})[0], 409)
            self.assertEqual(self.request("/retry-send", {**confirmed(), "profile_ids": [pid, "other"]})[0], 409)
            launch.assert_not_called()
            self.assertEqual(self.request("/retry-send", first)[0], 200)
            self.assertEqual(self.request("/retry-send", first)[0], 409)
            self.assertEqual(self.request("/retry-send", second)[0], 409)
            launch.assert_called_once()
            stored = m.read(directory)
            self.assertEqual(stored["batch_result"], account["operation"])
            self.assertEqual(stored["operation"]["retry_of"]["operation_id"], release["operation_id"])

    def test_confirmation_is_required_bound_and_single_use(self):
        account = self.request("/add", {"email": "one@example.test", "account_id": "workspace-one"})[1]
        ids = [account["id"]]
        payload = {"expected_batch_id": None, "profile_ids": ids, "connection": self.connection}
        with mock.patch.object(self.manager, "start_batch") as start:
            self.assertEqual(self.request("/batch-start", payload)[0], 409)
            payload["confirmation"] = self.route.issue(["different"], None)
            self.assertEqual(self.request("/batch-start", payload)[0], 409)
            start.assert_not_called()
            payload["confirmation"] = self.route.issue(ids, None)
            self.assertEqual(self.request("/batch-start", payload)[0], 200)
            self.assertEqual(self.request("/batch-start", payload)[0], 409)
            start.assert_called_once()
            self.assertIs(start.call_args.kwargs["network_route"], self.route)
        self.assertEqual(self.request("/start", {"id": account["id"]})[0], 409)
