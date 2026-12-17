"""Finite quota-only reread policy; only owned synthetic credential files."""
import base64
from contextlib import closing
import json
import tempfile
import time
import unittest
from pathlib import Path
import os
import sys
from unittest import mock
from agent_monitor.quota import codex_quota as quota

TRANSPORT = {"code": -32603, "message": "failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/backend-api/wham/usage)"}
RESULT = {"accountId": "fixture-workspace", "rateLimits": {"secondary": {"usedPercent": 17, "windowDurationMins": 10080, "resetsAt": 4102444800}}}

class Failure(RuntimeError):
    def __init__(self, error):
        self.failure = quota.rpc_failure(error)
        self.quota_transport_failure = quota.quota_transport_failure(error, "account/rateLimits/read")

class TransportRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.auth = Path(self.temp.name) / "auth.json"
        self.seed()
        self.context = {"original_digest": quota.credential_digest(self.auth), "deadline": time.monotonic() + 20,
                        "client_info": {"userAgent": "agent_monitor/0.167.0 (fixture)"}}
        self.calls = []

    def seed(self, expiry=4102444800, suffix="fixture"):
        def jwt(payload):
            return "fixture." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + "." + suffix
        claims = {"email": "fixture@example.test", "https://api.openai.com/auth": {"chatgpt_account_id": "fixture-workspace"}}
        self.auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"account_id": "fixture-workspace",
            "id_token": jwt(claims), "access_token": jwt({"exp": expiry}) if expiry is not None else "opaque-fixture-token",
            "refresh_token": "fixture-refresh"}}))

    def read(self, failures=1, *, error=TRANSPORT, change=None, retry=True):
        def request(method, params):
            self.calls.append(method)
            if len(self.calls) <= failures:
                if change: change()
                raise Failure(error)
            return RESULT
        return quota.read_bound(request, self.auth, "fixture-workspace", "fixture@example.test",
                                **({"retry": self.context} if retry else {}))

    def test_one_transport_failure_then_success_preserves_first_failure(self):
        result = self.read()
        self.assertEqual(self.calls, ["account/rateLimits/read"] * 2)
        self.assertEqual(result["seven_day_used_pct"], 17)
        self.assertEqual(self.context["receipt"]["outcome"], "quota_confirmed")
        self.assertEqual(self.context["receipt"]["quota_rpc_budget_used"], 2)
        self.assertEqual(self.context["receipt"]["first_failure"]["rpc_code"], -32603)

    def test_identity_changes_while_connector_checks_route(self):
        def switch_identity():
            value = json.loads(self.auth.read_text())
            value["tokens"]["account_id"] = "other-workspace"
            self.auth.write_text(json.dumps(value))
        self.context["check_context"] = switch_identity
        with self.assertRaises(Failure) as caught:
            self.read()
        self.assertEqual(self.calls, ["account/rateLimits/read"])
        self.assertIn("身份", self.context["blocked"])
        self.assertEqual(caught.exception.failure["rpc_code"], -32603)

    def test_persistent_transport_stops_after_two_and_retains_both(self):
        with self.assertRaises(Failure) as raised: self.read(failures=100)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(raised.exception.failure["quota_retry"]["first_failure"]["rpc_code"], -32603)
        self.assertEqual(raised.exception.failure["quota_retry"]["outcome"], "quota_failed")
        with self.assertRaises(quota.ReadingError): self.read(failures=100)
        self.assertEqual(len(self.calls), 2)

    def test_identity_change_preserves_transport_evidence_without_reread(self):
        def change():
            value = json.loads(self.auth.read_text())
            value['tokens']['account_id'] = 'another-workspace'
            self.auth.write_text(json.dumps(value))
        with self.assertRaises(quota.ReadingError) as raised:
            self.read(change=change)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(raised.exception.failure['kind'], 'account_mismatch')
        self.assertEqual(raised.exception.failure['rpc_message'], TRANSPORT['message'])
        self.assertEqual(raised.exception.failure['rpc_code'], -32603)
        self.assertNotIn('receipt', self.context)

    def test_unknown_auth_status_or_data_does_not_get_another_call(self):
        for error in ({**TRANSPORT, "code": -32603.0},
                      {**TRANSPORT, "code": "-32603"},
                      {"code": -32603, "message": "internal error"},
                      {**TRANSPORT, "data": {"unknown": "retain evidence"}},
                      {"code": -32603, "message": "failed: 401 Unauthorized"},
                      {"code": -32603, "message": "failed: 429 Too Many Requests"},
                      {"code": -32603, "message": "failed: 500 Internal Server Error"}):
            with self.subTest(error=error):
                self.calls = []
                with self.assertRaises(Failure): self.read(error=error)
                self.assertEqual(len(self.calls), 1)

    def test_auth_refresh_risk_or_unknown_client_blocks_reread(self):
        for expiry in (None, time.time() + 60, time.time() + 310):
            with self.subTest(expiry=expiry):
                self.seed(expiry)
                self.context["original_digest"] = quota.credential_digest(self.auth)
                self.calls = []
                with self.assertRaises(Failure): self.read()
                self.assertEqual(len(self.calls), 1)
        self.seed()
        self.context.update(original_digest=quota.credential_digest(self.auth), client_info={"userAgent": "agent_monitor/0.168.0 (fixture)"})
        self.calls = []
        with self.assertRaises(Failure): self.read()
        self.assertEqual(len(self.calls), 1)

    def test_changed_generation_and_expired_deadline_block_reread(self):
        with self.assertRaises(Failure): self.read(change=lambda: self.seed(suffix="rotated"))
        self.assertEqual(len(self.calls), 1)
        self.context.update(original_digest=quota.credential_digest(self.auth), deadline=time.monotonic() - 1)
        self.calls = []
        with self.assertRaises(Failure): self.read()
        self.assertEqual(len(self.calls), 1)

    def test_non_sdk_jwt_expiry_representations_do_not_prove_refresh_safety(self):
        for expiry in (4102444800.5, 10 ** 30):
            with self.subTest(expiry=expiry):
                self.seed(expiry)
                self.context.update(original_digest=quota.credential_digest(self.auth), used=False)
                self.calls = []
                with self.assertRaises(Failure): self.read()
                self.assertEqual(len(self.calls), 1)

    def test_file_expiry_must_use_the_utf8_encoding_read_by_the_client(self):
        self.assertIsNone(quota.file_token_block_reason(
            self.auth, self.context["original_digest"], self.context["deadline"]))
        value = json.loads(self.auth.read_text())
        encoded = base64.urlsafe_b64encode('{"exp":4102444800}'.encode("utf-16")).decode().rstrip("=")
        value["tokens"]["access_token"] = "fixture." + encoded + ".fixture"
        self.auth.write_text(json.dumps(value))
        self.assertIsNotNone(quota.file_token_block_reason(
            self.auth, quota.credential_digest(self.auth), self.context["deadline"]))

    def test_scheduled_client_and_unmodified_rpc_response(self):
        home = self.auth.parent
        for version in ("0.166.0", "0.167.0", "0.174.0"):
            info = {"userAgent": "agent_monitor/" + version + " (fixture)", "codexHome": str(home)}
            self.assertTrue(quota.transport_client_ready(info, home))
            self.assertFalse(quota.transport_client_ready(info, home / "other"))
        self.assertFalse(quota.transport_client_ready(dict(info, userAgent="agent_monitor/0.175.0 (fixture)"), home))
        response = {"id": 2, "error": TRANSPORT}
        self.assertTrue(quota.strict_quota_transport(response, "account/rateLimits/read"))
        self.assertFalse(quota.strict_quota_transport(response, "account/read"))
        for conflict in [dict(response, result={}), dict(response, error=dict(TRANSPORT, status=401)),
                         dict(response, error=dict(TRANSPORT, data={"status": 429})),
                         dict(response, error=dict(TRANSPORT, message="failed: 503 Service Unavailable"))]:
            self.assertFalse(quota.strict_quota_transport(conflict, "account/rateLimits/read"))

    def test_effective_config_does_not_hide_changed_source_or_runtime_auth(self):
        official = quota.OFFICIAL_BACKEND
        layers = [{"name": {"type": "sessionFlags"}, "config": {"chatgpt_base_url": official}},
                  {"name": {"type": "user", "profile": None}, "config": {}}]
        response = {"config": {"chatgpt_base_url": official}, "layers": layers}
        self.assertTrue(quota.transport_config_ready(response, pinned=True))
        for altered in ("https://chatgpt.com/other", "https://example.test/backend-api/"):
            layers[1]["config"]["chatgpt_base_url"] = altered
            self.assertFalse(quota.transport_config_ready(response, pinned=True))
            self.assertFalse(quota.transport_config_ready({"config": {"chatgpt_base_url": altered}}, pinned=False))
        self.assertFalse(quota.transport_config_ready({"config": response["config"]}, pinned=True))
        feature = {"name": "runtime_agent_instances", "enabled": False, "defaultEnabled": False}
        self.assertTrue(quota.transport_feature_ready({"data": [feature], "nextCursor": None}))
        for rows, cursor in (([], None), ([dict(feature, enabled=True)], None), ([feature, feature], None),
                             ([dict(feature, enabled=None)], None), ([feature], "another-page")):
            self.assertFalse(quota.transport_feature_ready({"data": rows, "nextCursor": cursor}))

    def test_default_recovery_contract_is_still_one_call(self):
        with self.assertRaises(Failure): self.read(retry=False)
        self.assertEqual(len(self.calls), 1)


def seed_fresh(auth, *, expires=4102444800):
    value = json.loads(auth.read_text())
    body = base64.urlsafe_b64encode(json.dumps({"exp": expires}).encode()).decode().rstrip("=")
    value["tokens"].update(access_token="fixture." + body + ".fixture", refresh_token="fixture-refresh")
    auth.write_text(json.dumps(value))


from tests import test_codex_accounts as actions
from tests import test_quota_refresh as native
from agent_monitor.accounts import codex_accounts as ca
from agent_monitor.accounts.upstream_controls import Controls
from parsers.accounts import Account


class ManagedTransportTests(unittest.TestCase):
    setUp = actions.AccountActionsTests.setUp
    account = actions.AccountActionsTests.account
    wait = actions.AccountActionsTests.wait
    calls = actions.AccountActionsTests.calls

    def test_completed_send_decides_inside_original_batch(self):
        cases = [
            ("post_bounded_once", True, False, 2, "自动补读已取得配额"),
            ("post_bounded_persistent", True, False, 2, "自动补读一次后"),
            ("post_bounded_changed", True, False, 1, "开始时的凭据"),
            ("post_bounded_once", True, True, 1, "代理路径已变化"),
            ("post_bounded_once", False, False, 1, "原发送确认"),
            ("post_quota_diagnostic", True, False, 1, "此次错误不符合"),
        ]
        routes = {origin: "DIRECT" for origin in ca.client_network.PREVIEW_ORIGINS}
        for index, (scenario, approved, changed, reads, detail) in enumerate(cases):
            with self.subTest(scenario=scenario, approved=approved, changed=changed):
                self.manager.close()
                self.manager = ca.Manager(self.root / str(index) / "profiles")
                self.addCleanup(self.manager.close)
                self.scenario = scenario
                account = self.account()
                seed_fresh(self.manager.directory(account["id"]) / "codex/auth.json")
                bridge = mock.Mock(id="fixture-device", label="fixture", secret="fixture-secret")
                bridge.server.server_port = 9
                observed_after_send = []
                def observe(*args, **kwargs):
                    call_log = self.manager.directory(account["id"]) / "calls.jsonl"
                    sent = call_log.exists() and any(call["method"] == "turn/start" for call in self.calls(account))
                    observed_after_send.append(sent)
                    if args and changed and sent:
                        return {"generation": 1, "routes": routes, "events": [
                            dict(target="https://chatgpt.com/path?token=SECRET", route="DIRECT",
                                 result="confirmed_generation_changed", generation=1)]}
                    return {"generation": int(changed and sent), "routes": routes, "events": []}
                bridge.observe.side_effect = observe
                route = ca.client_network.ConfirmedRoute(bridge, {"generation": 0, "routes": routes,
                    "post_send_reread": approved})
                with mock.patch.object(ca.network_policy, "endpoint", return_value=route.endpoint):
                    self.manager.start_batch(None, [account["id"]], network_route=route)
                    result = self.wait(account["id"])
                operations = self.calls(account)
                methods = [call["method"] for call in operations]
                self.assertEqual(methods.count("turn/start"), 1)
                self.assertIs(observed_after_send[0], False, "startup must use the still-valid confirmation")
                if changed:
                    self.assertIn(True, observed_after_send, "route change must be observed after sending")
                self.assertEqual(methods[methods.index("turn/start")+1:].count("account/rateLimits/read"), reads)
                self.assertNotIn("account/login/start", methods)
                self.assertFalse(any(call.get("params", {}).get("refreshToken") for call in operations))
                restarted = ca.Manager(self.manager.root)
                try:
                    state = restarted.list()
                    op = state["batch"]["items"][0]["operation"]
                    self.assertEqual(op["id"], result["operation"]["id"])
                    self.assertEqual(op["message_status"], "succeeded")
                    self.assertIn(detail, op["detail"])
                    self.assertEqual(bool(state.get("upstream_pause")), index != 0)
                    if changed:
                        evidence = op["diagnostics"]["network_at_failure"]
                        self.assertEqual(evidence["events"][0]["result"], "confirmed_generation_changed")
                        self.assertNotIn("SECRET", str(evidence))
                    if reads == 2:
                        self.assertEqual(op["diagnostics"]["quota_retry"]["first_failure"]["rpc_code"], -32603)
                    if index == 0:
                        self.assertEqual(op["stage"], "succeeded")
                        self.assertEqual(op["after"]["seven_day_used_pct"], 0)
                    else:
                        self.assertTrue(ca.post_send_quota_pending(result, state["upstream_pause"]))
                    self.assertEqual(len(self.calls(account)), len(operations))
                finally:
                    restarted.close()

    def test_confirmation_changed_before_send_starts_no_rpc(self):
        account = self.account()
        bridge = mock.Mock(id="fixture-device", label="fixture", secret="fixture-secret")
        bridge.server.server_port = 9
        routes = {origin: "DIRECT" for origin in ca.client_network.PREVIEW_ORIGINS}
        bridge.observe.return_value = {"generation": 1, "routes": routes}
        route = ca.client_network.ConfirmedRoute(bridge, {"generation": 0, "routes": routes,
            "post_send_reread": True})
        self.manager.start_batch(None, [account["id"]], network_route=route)
        result = self.wait(account["id"])
        self.assertEqual(result["operation"]["failure"]["category"], "locallyPaused")
        self.assertEqual(result["operation"]["message_status"], "not_sent")
        self.assertEqual(self.spawned, [])
        self.assertFalse((self.manager.directory(account["id"]) / "calls.jsonl").exists())

    def start_case(self, scenario, *, expires=4102444800):
        self.scenario = scenario
        account = self.account()
        seed_fresh(self.manager.directory(account["id"]) / "codex/auth.json", expires=expires)
        self.manager.start(account["id"], refresh_only=True)
        return self.wait(account["id"])

    def test_normal_managed_entry_recovers_and_receipt_survives_new_manager(self):
        result = self.start_case("bounded_once")
        self.assertEqual(result["operation"]["stage"], "succeeded")
        self.assertEqual([c["method"] for c in self.calls(result)].count("account/rateLimits/read"), 2)
        self.assertNotIn("turn/start", [c["method"] for c in self.calls(result)])
        root = self.manager.root
        self.manager.close()
        self.manager = ca.Manager(root)
        self.addCleanup(self.manager.close)
        receipt = self.manager.controls.read("codex")["last_quota_retry"]
        self.assertEqual(receipt["outcome"], "quota_confirmed")
        self.assertEqual(receipt["first_failure"]["rpc_code"], -32603)
        self.assertIsNone(self.manager.controls.read("codex").get("pause"))

    def test_both_requests_keep_same_deadline_and_provider_lease(self):
        from agent_monitor.accounts.upstream_controls import Busy
        original = ca.Rpc.request
        deadlines = []
        owner = self
        def request(rpc, method, params, deadline):
            if method == "account/rateLimits/read":
                deadlines.append(deadline)
                with owner.assertRaises(Busy): owner.manager.controls.acquire("codex")
            return original(rpc, method, params, deadline)
        with mock.patch.object(ca.Rpc, "request", request):
            result = self.start_case("bounded_once")
        self.assertEqual(result["operation"]["stage"], "succeeded")
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])

    def test_cancellation_before_reread_sends_no_second_quota_rpc(self):
        original = ca.Rpc.request
        def request(rpc, method, params, deadline):
            try:
                return original(rpc, method, params, deadline)
            except ca.ActionError:
                if method == "account/rateLimits/read": rpc.cancelled.set()
                raise
        with mock.patch.object(ca.Rpc, "request", request):
            result = self.start_case("bounded_once")
        self.assertEqual(result["operation"]["stage"], "cancelled")
        self.assertEqual([c["method"] for c in self.calls(result)].count("account/rateLimits/read"), 1)
        self.assertIsNotNone(self.manager.controls.read("codex").get("pause"))

    def test_persistent_failure_stops_shared_lane_and_restart_does_not_replay(self):
        result = self.start_case("bounded_persistent")
        self.assertEqual(result["operation"]["stage"], "failed")
        pause = self.manager.controls.read("codex")["pause"]
        self.assertEqual(pause["failure"]["quota_retry"]["quota_rpc_budget_used"], 2)
        self.assertEqual([c["method"] for c in self.calls(result)].count("account/rateLimits/read"), 2)
        root = self.manager.root
        self.manager.close()
        self.manager = ca.Manager(root)
        self.addCleanup(self.manager.close)
        try:
            self.manager.start(result["id"], refresh_only=True)
        except ca.ActionError as exc:
            self.assertEqual(exc.category, "locallyPaused")
        else:
            stopped = self.wait(result["id"])
            self.assertEqual(stopped["operation"]["failure"]["category"], "locallyPaused")
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.manager.controls.read("codex")["pause"]["id"], pause["id"])

    def test_unknown_data_and_proactive_auth_window_keep_single_rpc(self):
        for scenario, expiry in (("bounded_unknown", 4102444800), ("bounded_expiring", int(time.time()) + 60)):
            with self.subTest(scenario=scenario):
                self.manager.close()
                self.manager = ca.Manager(self.root / scenario / "profiles")
                self.addCleanup(self.manager.close)
                result = self.start_case(scenario, expires=expiry)
                self.assertEqual(result["operation"]["stage"], "failed")
                self.assertEqual([c["method"] for c in self.calls(result)].count("account/rateLimits/read"), 1)
                facts = result["last_failure"]["diagnostics"]["rpc_failure"]
                if scenario == "bounded_unknown":
                    self.assertIn("fixture-data", facts["rpc_data"])
                    self.assertNotIn("quota_retry_blocked", facts)
                else:
                    reason = "凭据可能在本次查询期间进入刷新窗口"
                    self.assertEqual(facts.get("quota_retry_blocked"), reason)
                    pause = self.manager.controls.read("codex")["pause"]
                    self.assertEqual(pause["failure"].get("quota_retry_blocked"), reason)


class NativeTransportTests(unittest.TestCase):
    setUp = native.ProviderTests.setUp

    def install_peer(self, scenario):
        home = self.root
        auth = home / ".codex/auth.json"
        auth.parent.mkdir(parents=True, exist_ok=True)
        claims = {"email": "fixture@example.test", "https://api.openai.com/auth": {"chatgpt_account_id": "fixture-workspace"}}
        body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        auth.write_text(json.dumps({"tokens": {"account_id": "fixture-workspace", "id_token": "fixture." + body + ".fixture"}}))
        seed_fresh(auth)
        shim = home / ".local/libexec/agent-shims/codex"
        shim.parent.mkdir(parents=True, exist_ok=True)
        peer = Path(__file__).parent / "fixtures/codex_account_server.py"
        shim.write_text(f"""#!{sys.executable}
import json, os, pathlib, runpy, sys

launch = {{
    "file_store": 'cli_auth_credentials_store="file"' in sys.argv,
    "alternate_auth": "OPENAI_API_KEY" in os.environ,
    "automatic": os.environ.get("HTTPS_PROXY", "").startswith("http://agent-monitor.auto-"),
}}
pathlib.Path(os.environ["HOME"], "launch.json").write_text(json.dumps(launch))
os.environ.update(FAKE_SCENARIO={scenario!r}, FAKE_EMAIL="fixture@example.test", FAKE_ACCOUNT="fixture-workspace")
runpy.run_path({str(peer)!r}, run_name="__main__")
""")
        shim.chmod(0o700)

    def quota_reads(self):
        calls = (self.root / "calls.jsonl").read_text().splitlines()
        return sum(json.loads(line)["method"] == "account/rateLimits/read" for line in calls)

    def scheduled_collection(self):
        from agent_monitor.network import automatic_egress, network_policy
        from agent_monitor.quota import quota_service

        # Keep the Codex collection and subprocess path real. Supply synthetic
        # route evidence and skip the unrelated Claude reader.
        origin = "https://chatgpt.com"
        bridge = {"generation": 1, "coverage": "recent_connections_only",
                  "events": [{"target": origin, "route": "DIRECT", "result": "connected"}]}
        with mock.patch.object(automatic_egress, "_evidence", return_value=(1, {origin: "DIRECT"}, [], None)), \
             mock.patch.object(network_policy, "admit_automatic"), \
             mock.patch.object(network_policy, "observations", return_value=bridge), \
             mock.patch.object(quota_service.accounts, "claude_account", return_value=None), \
             mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=None), \
             mock.patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-alternate-auth"}):
            return quota_service.rate_limits(refresh=True, root=self.root, scheduled=True, automatic=True)["codex"]

    def test_scheduled_native_reread_persists_active_reading(self):
        self.install_peer("bounded_once")
        block = self.scheduled_collection()
        self.assertEqual(self.quota_reads(), 2)
        launch = json.loads((self.root / "launch.json").read_text())
        self.assertEqual(launch, {"file_store": True, "alternate_auth": False, "automatic": True})
        self.assertEqual(block["query_state"], "succeeded")
        stored = json.loads((self.root / "state/quota_snapshot.json").read_text())["codex"]
        self.assertEqual(stored["account_id"], "fixture-workspace")
        self.assertEqual(stored["account_label"], "fixture@example.test")
        self.assertEqual(stored["seven_day_pct"], 0)
        self.assertEqual(stored["query_state"], "succeeded")
        self.assertEqual(stored["quota_observation"]["source"], "active_query")
        from agent_monitor.quota import quota_recovery
        member = Account("fixture-workspace", "fixture@example.test", "pro")
        evidence = quota_recovery._saved_reading_evidence(self.root, member, None)
        self.assertEqual(evidence["scheduled_observed_at"], stored["quota_observation"]["observed_at"])
        from agent_monitor import hub_config
        saved_interval = stored["quota_update"]["interval_seconds"]
        for current_interval in (3600, 1200):
            with mock.patch.object(hub_config, "quota_interval", return_value=current_interval):
                owner = quota_recovery._saved_reading_evidence(self.root, member, None)
            self.assertEqual((owner["interval_seconds"], owner["current_interval_seconds"]),
                             (saved_interval, current_interval))
        with mock.patch.object(hub_config, "quota_interval", side_effect=ValueError("invalid config")):
            owner = quota_recovery._saved_reading_evidence(self.root, member, None)
        self.assertNotIn("current_interval_seconds", owner)
        self.assertEqual(owner["scheduled_observed_at"], evidence["scheduled_observed_at"])
        self.assertEqual(stored["quota_observation"]["quota_retry"]["outcome"], "quota_confirmed")
        state = Controls(self.root / "state/upstream_controls").read("codex")
        self.assertEqual(state["last_quota_retry"]["first_failure"]["rpc_code"], -32603)
        self.assertIsNone(state.get("pause"))

    def test_workspace_only_native_account_retains_ordinary_scheduled_read(self):
        from agent_monitor.network import automatic_egress
        from agent_monitor.quota import quota_unavailable
        self.install_peer("bounded_persistent")
        auth = self.root / ".codex/auth.json"
        record = json.loads(auth.read_text())
        del record["tokens"]["id_token"]
        auth.write_text(json.dumps(record))
        with mock.patch.object(quota_unavailable, "transport_enabled", return_value=True), \
             mock.patch.object(automatic_egress.Batch, "transport_environment") as scoped:
            block = self.scheduled_collection()
        self.assertIsNone(block["account_label"])
        self.assertEqual(block["query_state"], "paused")
        self.assertEqual(self.quota_reads(), 2)
        scoped.assert_not_called()
        failure = Controls(self.root / "state/upstream_controls").read("codex")["pause"]["failure"]
        self.assertEqual(failure["quota_retry"]["quota_rpc_budget_used"], 2)
        self.assertNotIn("official_quota_transport", failure)

    def test_scheduled_native_persistent_failure_and_next_cycle_keep_same_pause(self):
        self.install_peer("bounded_persistent")
        first = self.scheduled_collection()
        controls = Controls(self.root / "state/upstream_controls")
        pause = controls.read("codex")["pause"]
        self.assertEqual(pause["failure"]["quota_retry"]["quota_rpc_budget_used"], 2)
        network = pause["failure"]["network"]
        self.assertEqual(network.get("scope"), "automatic_batch")
        self.assertEqual(network["events"][0]["result"], "connected")
        self.assertEqual(first["refresh_pause"]["id"], pause["id"])
        self.assertEqual(self.quota_reads(), 2)
        second = self.scheduled_collection()
        self.assertEqual(second["query_state"], "paused")
        self.assertEqual(controls.read("codex")["pause"]["id"], pause["id"])
        self.assertEqual(self.quota_reads(), 2)

    def test_scheduled_skip_preserves_reason_without_retrying_or_releasing_pause(self):
        self.install_peer("bounded_expiring")
        seed_fresh(self.root / ".codex/auth.json", expires=int(time.time()) + 60)
        first = self.scheduled_collection()
        pause = Controls(self.root / "state/upstream_controls").read("codex")["pause"]
        self.assertEqual(first["refresh_pause"]["id"], pause["id"])
        self.assertEqual(pause["failure"].get("quota_retry_blocked"), "凭据可能在本次查询期间进入刷新窗口")
        self.assertEqual(self.scheduled_collection()["query_state"], "paused")
        self.assertEqual(self.quota_reads(), 1)

    def test_explicit_recovery_keeps_its_single_probe(self):
        from agent_monitor.quota import quota_refresh
        self.install_peer("bounded_once")
        controls = Controls(self.root / "state/upstream_controls")
        with closing(controls.acquire("codex")) as lease:
            lease.pause("quotaRefreshFailed")
            pause_id = lease.state["pause"]["id"]
        account = Account("fixture-workspace", "fixture@example.test")
        with self.assertRaises(quota_refresh.RefreshError):
            quota_refresh.load_rate_limits("codex", account, root=self.root, codex_home=self.root / ".codex",
                                          probe_pause_id=pause_id)
        self.assertEqual(self.quota_reads(), 1)
        self.assertIsNotNone(controls.read("codex").get("pause"))


if __name__ == "__main__": unittest.main()
