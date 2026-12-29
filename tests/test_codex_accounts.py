import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_monitor.accounts import codex_accounts as ca


def seed_auth(manager, account):
    """Write a synthetic identity only; no real credential store is consulted."""
    directory = manager.directory(account["id"])
    ca.private_dir(directory / "codex")
    claims = {"email": account["email"], "https://api.openai.com/auth": {"chatgpt_account_id": account["account_id"]}}
    token = "fixture." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".fixture"
    ca.write_record(directory / "codex/auth.json", {"tokens": {"account_id": account["account_id"],
        "id_token": token, "access_token": "SECRET_FIXTURE_TOKEN"}})


class AccountActionsTests(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(ca, "START_INTERVAL_SECONDS", 0),
                      mock.patch.object(ca.network_policy, "endpoint", return_value="http://agent-monitor:synthetic-test-capability@127.0.0.1:9"),
                      mock.patch.object(ca.shutil, "which", return_value=sys.executable)):
            patch.start()
            self.addCleanup(patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.scenario = "success"
        self.spawned = []
        real_popen = subprocess.Popen
        self.real_popen = real_popen

        def spawn(command, **kwargs):
            self.spawned.append((command, dict(kwargs["env"])))
            directory = Path(kwargs["env"]["CODEX_HOME"]).parent
            record = self.manager.read(directory)
            kwargs["env"].update(FAKE_SCENARIO=self.scenario, FAKE_EMAIL=record["email"],
                                 FAKE_ACCOUNT=record.get("account_id") or "workspace-one")
            return real_popen([sys.executable, str(ROOT / "tests/fixtures/codex_account_server.py")], **kwargs)

        self.patch = mock.patch.object(ca.subprocess, "Popen", side_effect=spawn)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.manager = ca.Manager(self.root / "profiles")
        self.addCleanup(self.manager.close)

    def account(self, email="one@example.com", account_id="workspace-one", signed_in=True):
        account = self.manager.add(email, account_id)
        if signed_in:
            seed_auth(self.manager, account)
        return account

    def acknowledge(self, account):
        pause = self.manager.list().get("upstream_pause")
        return self.manager.resume(account["id"], account["operation"]["id"], pause["id"] if pause else None)

    def test_clearing_only_the_displayed_quota_hold_requires_a_new_permission(self):
        for index, (scenario, sends) in enumerate((("quota_allowed", 1), ("quota_denied", 0), ("success", 0))):
            with self.subTest(scenario=scenario):
                self.manager = ca.Manager(self.root / f"clear-{index}" / "profiles")
                self.addCleanup(self.manager.close)
                self.spawned = []
                account = self.account()
                directory = self.manager.directory(account["id"])
                record = self.manager.read(directory)
                denial = {"codex_quota_available": True, "ordinary_usage_allowed": False,
                          "observed_at": ca.now(), "rate_limit_reached_type": "workspace_member_credits_depleted"}
                self.manager.apply_quota_permission(record, denial)
                self.manager.save(directory, record)
                outdated = self.manager.view(directory)["quota_hold_revision"]
                # A later inconclusive read must neither clear the hold nor replace its original refusal.
                record["last_quota"] = {"codex_quota_available": False, "observed_at": ca.now()}
                record["restrictions"]["rate_limit"] = {"category": "rateLimitExceeded", "created_at": ca.now()}
                self.manager.save(directory, record)
                with self.assertRaises(ca.ActionError):
                    self.manager.clear_quota_hold(account["id"], outdated)
                revision = self.manager.view(directory)["quota_hold_revision"]
                result = self.manager.clear_quota_hold(account["id"], revision)
                self.assertEqual(result["quota_clearance"]["reading"], denial)
                self.assertEqual(set(result["restrictions"]), {"rate_limit"})
                self.assertTrue(result["quota_clearance"]["needs_recheck"])
                with self.assertRaises(ca.ActionError):
                    self.manager.clear_quota_hold(account["id"], revision)
                self.assertEqual(self.spawned, [])
                self.manager.release_rate_limit(account["id"])
                self.scenario = scenario
                self.manager.start(account["id"])
                result = self.wait(account["id"])
                calls = [item["method"] for item in self.calls(account)]
                self.assertIn("account/rateLimits/read", calls)
                self.assertEqual(calls.count("turn/start"), sends)
                self.assertEqual("quota" in result.get("restrictions", {}), scenario == "quota_denied")
                self.assertEqual(result["operation"]["message_status"], "succeeded" if sends else "not_sent")
                if sends:
                    self.assertFalse(result["quota_clearance"]["needs_recheck"])
                    self.scenario = "success"
                    next_batch = self.manager.start_batch(None, [account["id"]])
                    self.assertTrue(next_batch["batch"])
                    self.assertEqual(self.wait(account["id"])["operation"]["message_status"], "succeeded")

    def test_expired_quota_hold_rechecks_before_sending(self):
        for index, scenario in enumerate(("quota_allowed", "quota_denied", "prequota_failure", "success")):
            with self.subTest(scenario=scenario):
                self.manager = ca.Manager(self.root / f"expired-{index}" / "profiles")
                self.addCleanup(self.manager.close)
                self.spawned = []
                account = self.account()
                directory = self.manager.directory(account["id"])
                record = self.manager.read(directory)
                record["restrictions"] = {"quota": {"created_at": "2020-01-01T00:00:00Z"}}
                record["last_quota"] = {"observed_at": "2020-01-01T00:00:00Z",
                    "seven_day_resets_at": 1600000000, "seven_day_used_pct": 100,
                    "codex_quota_available": True, "ordinary_usage_allowed": False}
                self.manager.save(directory, record)
                self.scenario = scenario
                self.manager.start(account["id"])
                result = self.wait(account["id"])
                self.assertTrue(self.spawned, "expired history must reach the fresh quota preflight")
                methods = [c.get("method") for c in self.calls(account)]
                self.assertIn("account/rateLimits/read", methods)
                if scenario == "quota_allowed":
                    self.assertEqual(result["operation"]["message_status"], "succeeded")
                    self.assertNotIn("quota", result.get("restrictions", {}))
                    self.assertLess(methods.index("account/rateLimits/read"), methods.index("turn/start"))
                else:
                    self.assertNotIn("turn/start", methods)
                    self.assertEqual(result["operation"]["message_status"], "not_sent")
                    self.assertIn("quota", result["restrictions"])

    def test_expired_quota_admission_uses_only_exhausted_windows(self):
        record = {"restrictions": {"quota": {}}, "operation": {"refresh_only": False},
                  "last_quota": {"observed_at": "2020-01-01T00:00:00Z",
                    "five_hour_used_pct": 100, "five_hour_resets_at": 1600000000,
                    "seven_day_used_pct": 20, "seven_day_resets_at": 4102444800}}
        record["restrictions"]["quota"] = {"category": "usageLimitExceeded"}
        ca.Manager.check_restrictions(record)
        record["last_quota"]["seven_day_used_pct"] = 100
        with self.assertRaises(ca.ActionError):
            ca.Manager.check_restrictions(record)
        record["last_quota"]["seven_day_resets_at"] = 1600000000
        ca.Manager.check_restrictions(record)
        for restriction in ("authentication", "unknown", "rate_limit", "login_rate_limit"):
            record["restrictions"][restriction] = {"category": restriction}
            with self.assertRaises(ca.ActionError):
                ca.Manager.check_restrictions(record)
            record["restrictions"].pop(restriction)
        record["last_quota"]["observed_at"] = "2026-11-11T00:00:00Z"
        with self.assertRaises(ca.ActionError):
            ca.Manager.check_restrictions(record)

    def test_shutdown_refuses_new_account_work(self):
        account = self.account()
        self.manager.close()
        with self.assertRaises(ca.ActionError) as raised:
            self.manager.start(account["id"], refresh_only=True)
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(self.spawned, [])

    def test_device_loss_before_rpc_stops_batch_without_provider_pause(self):
        from agent_monitor.network import client_network
        route = client_network.Route('fixture device')
        self.addCleanup(route.close)
        accounts = [self.account(email=f'{i}@example.com', account_id=f'workspace-{i}') for i in range(2)]
        original = self.manager.open_rpc
        def disconnected(directory, job):
            route.close()
            return original(directory, job)
        with mock.patch.object(self.manager, 'open_rpc', side_effect=disconnected):
            self.manager.start_batch(None, [a['id'] for a in accounts], network_route=route)
            finished = [self.wait(a['id']) for a in accounts]
        self.assertEqual(self.spawned, [])
        self.assertEqual([a['operation']['failure']['category'] for a in finished],
                         ['clientNetworkDisconnected', 'locallyPaused'])
        self.assertIsNone(self.manager.list()['upstream_pause'])

    def test_device_error_after_rpc_start_still_pauses_provider(self):
        account = self.account()
        peer = mock.Mock(diagnostics={}, network_route=None)
        peer.initialize.side_effect = ca.ActionError('fixture disconnected', 409, 'clientNetworkDisconnected')
        peer.rejections.return_value = []
        self.manager.rpc_factory = mock.Mock(return_value=peer)
        self.manager.start(account['id'])
        self.wait(account['id'])
        self.assertIsNotNone(self.manager.list()['upstream_pause'])

    def test_shutdown_reaps_a_peer_that_blocks_protocol_writes(self):
        account = self.account()
        ready = threading.Event()
        peers = []
        real_popen = self.real_popen
        # The peer deliberately never reads stdin and ignores TERM. No provider
        # or real credentials are involved; the watchdog finally reaps it.
        def factory(directory, cancelled):
            with mock.patch.object(ca.shutil, "which", return_value=sys.executable),\
                 mock.patch.object(ca.subprocess, "Popen", side_effect=lambda *a, **kw: real_popen(
                     [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready',flush=True); time.sleep(30)"], **kw)):
                rpc = ca.Rpc(directory, cancelled)
            rpc.process.stdout.readline()
            peers.append(rpc.process)
            def blocked_initialize():
                ready.set()
                rpc.send({"payload": "x" * 1000000})
            rpc.initialize = blocked_initialize
            return rpc
        self.manager.rpc_factory = factory
        try:
            self.manager.start(account["id"], refresh_only=True)
            self.assertTrue(ready.wait(3))
            self.manager.close()
            self.assertFalse(self.manager.jobs)
            with self.assertRaises(ChildProcessError):
                os.waitpid(peers[0].pid, os.WNOHANG)
        finally:
            for peer in peers:
                if peer.poll() is None:
                    peer.kill()
                peer.wait(timeout=3)
            self.manager.close()

    def wait(self, profile_id, stage=None):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            account = next(a for a in self.manager.list()["accounts"] if a["id"] == profile_id)
            if (stage and account["operation"]["stage"] == stage) or (not stage and not account["busy"]):
                return account
            time.sleep(.015)
        self.fail("operation did not reach expected state")

    def calls(self, account):
        path = self.manager.directory(account["id"]) / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def run_case(self, scenario, *, login_only=False):
        # Independent cases have independent persisted provider controls. Tests
        # of restart and acknowledgement explicitly reuse this same manager root.
        self.manager.close()
        self.manager = ca.Manager(self.root / ("case-" + str(len(self.spawned))) / "profiles")
        self.addCleanup(self.manager.close)
        self.scenario = scenario
        account = self.account(signed_in=not login_only)
        self.manager.start(account["id"], login_only=login_only)
        return self.wait(account["id"])

    def test_login_send_and_reuse_are_separate_from_default_home(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "DONT_INHERIT", "CODEX_AUTH_TOKEN": "DONT_INHERIT"}):
            account = self.run_case("success", login_only=True)
            self.assertEqual(account["operation"]["message_status"], "not_sent")
            self.assertNotIn("account/rateLimits/read", [c.get("method") for c in self.calls(account)])
            self.manager.start(account["id"])
            account = self.wait(account["id"])
        self.assertEqual(account["operation"]["message_status"], "succeeded")
        self.assertEqual(account["operation"]["after"]["seven_day_resets_at"], 1900000002)
        self.assertEqual(account["operation"]["after"]["seven_day_used_pct"], 0)
        evidence = self.manager.controls.read("codex")["recent_quota_windows"]
        self.assertEqual([entry["at"] for entry in evidence],
                         [account["operation"][key]["observed_at"] for key in ("before", "after")])
        self.assertTrue(all(entry["secondary"] == "7d_reported" and entry["primary"] == "absent"
                            for entry in evidence))
        serialized = json.dumps(self.manager.list())
        self.assertNotIn("SECRET_FIXTURE_TOKEN", serialized)
        self.assertNotIn("TEST-CODE", serialized)
        command, env = self.spawned[0]
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_AUTH_TOKEN", env)
        self.assertTrue(env["HOME"].startswith(str(self.root)))
        self.assertIn('model_provider="agent-monitor-http"', command)
        self.assertIn('model_providers.agent-monitor-http.supports_websockets=false', command)
        self.assertIn('model_providers.agent-monitor-http.request_max_retries=0', command)
        self.assertIn('model_providers.agent-monitor-http.stream_max_retries=0', command)
        self.assertIn('features.shell_tool=false', command)
        self.assertIn('project_doc_max_bytes=0', command)
        path = self.manager.directory(account["id"])
        self.assertEqual((path / "codex/auth.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual((path / "profile.json").stat().st_mode & 0o777, 0o600)
        self.manager.start(account["id"])
        self.wait(account["id"])
        methods = [call.get("method") for call in self.calls(account)]
        self.assertEqual(methods.count("account/login/start"), 1)
        self.assertEqual(methods.count("turn/start"), 2)

    def test_message_pool_has_100_unique_short_messages(self):
        self.assertEqual(len(ca.MESSAGES), 100)
        self.assertEqual(len(set(ca.MESSAGES)), 100)
        for message in ca.MESSAGES:
            self.assertTrue(message.strip())
            self.assertNotIn("\n", message)
        for example in ("你好！", "现在几点了？", "今天天气如何？"):
            self.assertIn(example, ca.MESSAGES)

    def test_selected_message_is_saved_before_send_and_survives_outcomes(self):
        real_request = ca.Rpc.request
        seen = []

        def observe(rpc, method, params, deadline):
            if method == "turn/start":
                record = self.manager.read(directory)
                seen.append(record["operation"])
                self.assertEqual(record["operation"]["message_status"], "unknown")
                self.assertEqual(params["input"], [{"type": "text", "text": record["operation"]["message"]}])
            return real_request(rpc, method, params, deadline)

        for index, scenario in enumerate(("success", "disconnect")):
            with self.subTest(scenario=scenario):
                account = self.account(f"message{index}@example.com", f"message-workspace-{index}")
                directory = self.manager.directory(account["id"])
                self.scenario = scenario
                selected = ca.MESSAGES[index * 99]
                with mock.patch.object(ca.secrets, "choice", return_value=selected) as choose,\
                     mock.patch.object(ca.Rpc, "request", observe):
                    self.manager.start(account["id"])
                    result = self.wait(account["id"])
                choose.assert_called_once_with(ca.MESSAGES)
                self.assertEqual(result["operation"]["message"], selected)
                self.assertEqual(result["operation"]["message_status"], "succeeded" if scenario == "success" else "unknown")
                turns = [c for c in self.calls(account) if c.get("method") == "turn/start"]
                self.assertEqual(len(turns), 1)
                self.assertEqual(turns[0]["params"]["input"][0]["text"], selected)
                observer = ca.Manager(self.manager.root)
                try:
                    restored = observer.view(directory)
                    self.assertEqual(restored["operation"]["message"], selected)
                finally:
                    observer.close()
        self.assertEqual(len(seen), 2)

    def test_quota_and_login_only_do_not_draw_messages(self):
        account = self.account()
        with mock.patch.object(ca.secrets, "choice") as choose:
            for mode in ({"refresh_only": True}, {"login_only": True}):
                self.manager.start(account["id"], **mode)
                result = self.wait(account["id"])
                self.assertNotIn("message", result["operation"])
            choose.assert_not_called()
        self.assertFalse(any(c.get("method") == "turn/start" for c in self.calls(account)))

    def test_refresh_batch_reads_each_account_without_turn(self):
        accounts = [self.account(email=f"batch-{index}@example.com", account_id=f"batch-workspace-{index}")
                    for index in range(2)]
        result = self.manager.start_refresh_batch([account["id"] for account in accounts])
        self.assertEqual({account["id"] for account in result["accounts"]},
                         {account["id"] for account in accounts})
        for account in accounts:
            finished = self.wait(account["id"])
            self.assertEqual(finished["operation"]["quota_status"], "observed")
            methods = [call["method"] for call in self.calls(account)]
            self.assertEqual(methods.count("account/rateLimits/read"), 1)
            self.assertNotIn("turn/start", methods)

    def test_configuration_is_verified_before_any_turn(self):
        for scenario in ("unsafe_config", "unsafe_sandbox", "wrong_profile", "custom_profile"):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario)
                methods = [c.get("method") for c in self.calls(result)]
                expected = 1 if scenario == "custom_profile" else 0
                self.assertEqual(methods.count("turn/start"), expected)
                self.assertEqual(result["operation"]["message_status"], "succeeded" if expected else "not_sent")

    def test_wrong_email_and_workspace_never_send(self):
        for scenario in ("wrong_email", "wrong_workspace"):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario, login_only=True)
                account = result
                self.assertEqual(result["operation"]["message_status"], "not_sent")
                self.assertIn("不一致", result["operation"]["detail"])
                self.assertNotIn("turn/start", [c.get("method") for c in self.calls(account)])

    def test_login_rate_limits_are_visible_without_misdiagnosing_settings(self):
        for scenario in ("login_start_rate_limit", "login_poll_rate_limit", "login_unknown_failure"):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario, login_only=True)
                op = result["operation"]
                self.assertEqual(op["stage"], "failed")
                self.assertEqual(op["message_status"], "not_sent")
                if scenario != "login_unknown_failure":
                    self.assertIn("429", op["detail"])
                    self.assertIn("限流", op["detail"])
                self.assertNotIn("已启用设备码", op["detail"])
                self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(result))
                self.assertNotIn("user_code", op)
                self.assertNotIn("turn/start", [c.get("method") for c in self.calls(result)])

    def test_send_success_is_not_lost_on_quota_failure(self):
        result = self.run_case("quota_failure")
        self.assertEqual(result["operation"]["stage"], "partial")
        self.assertEqual(result["operation"]["message_status"], "succeeded")
        self.assertEqual(result["operation"]["quota_status"], "failed")
        self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(result))
        self.scenario = "success"
        self.acknowledge(result)
        self.manager.start(result["id"], refresh_only=True)
        refreshed = self.wait(result["id"])
        self.assertEqual(refreshed["operation"]["quota_status"], "observed")
        self.assertEqual([c.get("method") for c in self.calls(result)].count("turn/start"), 1)

    def test_missing_reset_is_unknown_not_locally_calculated(self):
        result = self.run_case("no_reset")
        self.assertEqual(result["operation"]["stage"], "partial")
        self.assertIsNone(result["operation"]["after"]["seven_day_resets_at"])

    def test_post_send_quota_survives_failed_refresh_and_restart(self):
        account = self.run_case("success")
        reading = account["operation"]["after"]
        methods = [call.get("method") for call in self.calls(account)]
        self.assertLess(methods.index("turn/start"), len(methods) - 1)
        self.assertEqual(methods[-1], "account/rateLimits/read")
        with mock.patch.object(self.manager, "rpc_factory", side_effect=ca.ActionError("fixture authorization failed")):
            self.manager.start(account["id"], refresh_only=True)
            failed = self.wait(account["id"])
        self.assertEqual(failed["operation"]["quota_status"], "not_read")
        self.assertEqual(failed.get("last_quota"), reading)
        restarted = ca.Manager(self.manager.root)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.list()["accounts"][0].get("last_quota"), reading)
        self.assertEqual([c.get("method") for c in self.calls(account)].count("turn/start"), 1)

    def test_legacy_reading_is_retained_before_replacing_operation(self):
        for source in ("operation", "batch_result"):
            with self.subTest(source=source):
                account = self.account(email=source + "@example.com")
                directory = self.manager.directory(account["id"])
                record = self.manager.read(directory)
                reading = {"observed_at": "2026-10-08T01:00:00+00:00",
                           "seven_day_used_pct": 8, "seven_day_resets_at": 1900000000}
                record[source] = {"stage": "succeeded", "after": reading}
                ca.write_record(directory / "profile.json", record)
                self.assertNotIn("last_quota", self.manager.read(directory))
                with mock.patch.object(self.manager, "rpc_factory", side_effect=ca.ActionError("fixture query failed")):
                    self.manager.start(account["id"], refresh_only=True)
                    failed = self.wait(account["id"])
                self.assertEqual(failed.get("last_quota"), reading)

    def test_new_successful_query_replaces_whole_retained_reading(self):
        account = self.run_case("success")
        previous = account["operation"]["after"]
        self.scenario = "no_reset"
        self.manager.start(account["id"], refresh_only=True)
        refreshed = self.wait(account["id"])
        reading = refreshed["operation"]["after"]
        self.assertGreater(reading["observed_at"], previous["observed_at"])
        self.assertEqual(refreshed.get("last_quota"), reading)
        self.assertIsNone(reading["seven_day_resets_at"])
        self.assertEqual([c.get("method") for c in self.calls(account)].count("turn/start"), 1)

    def test_disconnect_keeps_unknown_and_does_not_retry(self):
        result = self.run_case("disconnect")
        self.assertEqual(result["operation"]["message_status"], "unknown")
        self.assertEqual([c.get("method") for c in self.calls(result)].count("turn/start"), 1)

    def test_invalid_error_shapes_cannot_classify_as_account_only(self):
        for info in ({"unauthorized": {}}, {"usageLimitExceeded": {"httpStatusCode": 503}},
                     {"responseStreamDisconnected": None}, {"serverOverloaded": {}, "usageLimitExceeded": {}},
                     "responseStreamDisconnected", ["usageLimitExceeded"]):
            with self.subTest(info=info):
                self.assertEqual(ca.send_failure.turn_failure({"codexErrorInfo": info})["category"], "unknown")

    def test_failed_turn_is_not_success(self):
        result = self.run_case("failed_turn")
        self.assertEqual(result["operation"]["message_status"], "failed")

    def test_unclassified_send_reason_survives_restart_without_granting_authority(self):
        for scenario, reason in (("terminal_plain", "selected service tier"),
                                 ("terminal_plain_alt", "requested service tier")):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario)
                original = result["operation"]
                self.assertEqual(original["failure"]["category"], "unknown")
                self.assertEqual(original["message_status"], "failed")
                self.assertTrue(self.manager.controls.read("codex")["pause"])
                restarted = ca.Manager(self.manager.root)
                self.addCleanup(restarted.close)
                saved = restarted.list()["accounts"][0]
                context = saved["operation"]["failure"].get("error_context")
                self.assertIn(reason, json.dumps(context))
                self.assertEqual(saved["last_failure"]["failure"]["error_context"], context)
                persisted = (restarted.directory(saved["id"]) / "profile.json").read_text()
                for secret in ("SECRET_FIXTURE_TOKEN", "PRIVATE_HEADER", "PRIVATE_FIELD",
                               "PRIVATE_CONTAINER", "PRIVATE_INPUT", "PRIVATE_OUTPUT"):
                    self.assertNotIn(secret, json.dumps(saved))
                    self.assertNotIn(secret, persisted)
                if scenario == "terminal_plain":
                    self.assertIn("tier-marker", json.dumps(context))
                self.assertEqual(sum(c.get("method") == "turn/start" for c in self.calls(result)), 1)

    def test_old_context_is_protected_in_display_copies_only(self):
        card = self.run_case("terminal_plain_alt")
        directory = self.manager.directory(card["id"])
        path = directory / "profile.json"
        record = json.loads(path.read_bytes())
        damaged = 'historical cause {"access_token": [redacted] "PRIVATE_OLD" ] }'
        for key in ("operation", "last_failure"):
            failure = record[key]["failure"]
            failure["error_context"] = [{"source": "turn/completed", "message": damaged,
                                         "additionalDetails": '{"prompt": ["PRIVATE_INPUT"]}'}]
        record["batch_result"] = record["last_failure"]
        record["last_send_retry"] = record["last_failure"]
        record["operation"]["diagnostics"]["rpc_failure"] = {"rpc_message": damaged}
        ca.write_record(path, record)
        original = path.read_bytes()
        restarted = ca.Manager(self.manager.root)
        self.addCleanup(restarted.close)
        for view in (restarted.view(directory), restarted.list()):
            data = json.dumps(view)
            self.assertNotIn("PRIVATE_OLD", data)
            self.assertNotIn("PRIVATE_INPUT", data)
            self.assertIn("historical cause", data)
        self.assertEqual(path.read_bytes(), original)

    def test_send_provider_requires_matching_effective_route(self):
        key = "agent-monitor-http"
        spec = {"name": "OpenAI", "wire_api": "responses", "requires_openai_auth": True, "base_url": None}
        config = {"model_provider": key, "chatgpt_base_url": ca.codex_quota.OFFICIAL_BACKEND,
                  "model_providers": {key: spec}}

        def provider(actual=key, **changes):
            return ca.send_provider({"config": {**config, **changes}}, actual)

        self.assertEqual(provider(), "openai")
        self.assertEqual(provider("openai", model_provider="openai"), "openai")
        self.assertIsNone(provider("openai"))
        self.assertIsNone(provider("private", model_provider="private", model_providers={"private": spec}))
        self.assertIsNone(provider(chatgpt_base_url="https://example.test/"))
        self.assertIsNone(provider(openai_base_url="https://example.test/"))
        self.assertIsNone(provider(model_providers=None))
        for change in ({"base_url": "https://example.test/"}, {"requires_openai_auth": False},
                       {"name": "private"}, {"wire_api": "other"}, {"gateway_oauth": {}}):
            with self.subTest(change=change):
                self.assertIsNone(provider(model_providers={key: {**spec, **change}}))

    def test_missing_completion_keeps_safe_error_without_claiming_a_failed_turn(self):
        for scenario, evidence in (("notify_stream", "503"), ("disconnect", "进程"),
                                   ("notify_other_thread", "进程"), ("turn_start_error", "内部错误")):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario)
                op = result["operation"]
                self.assertEqual(op["message_status"], "unknown")
                self.assertIn("unknown", result["restrictions"])
                self.assertNotIn("authentication", result["restrictions"])
                self.assertIn(evidence, op["failure"]["summary"])
                if scenario in ("notify_stream", "turn_start_error"):
                    self.assertIn("OpenAI", op["failure"]["summary"])
                self.assertIn("未确认", op["failure"]["summary"])
                if scenario in ("notify_stream", "turn_start_error"):
                    context = op["failure"].get("error_context")
                    self.assertTrue(context)
                    self.assertEqual(context[0]["source"], "error" if scenario == "notify_stream" else "turn/start")
                else:
                    self.assertNotIn("error_context", op["failure"])
                self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(result))
                self.assertEqual(sum(c.get("method") == "turn/start" for c in self.calls(result)), 1)

    def test_terminal_send_evidence_stays_with_its_turn_and_out_of_credentials(self):
        for case, category, text in (("stream", "responseStreamDisconnected", "503"),
                                     ("model", "modelNotFound", "模型"),
                                     ("body", "unknown", "限流"),
                                     ("missing", "unknown", "原因")):
            with self.subTest(case=case):
                account = self.run_case("terminal_" + case)
                op = account["operation"]
                failure = op["failure"]
                pause = self.manager.controls.read("codex")["pause"]
                self.assertEqual(failure["category"], category)
                self.assertEqual(failure["turn_status"], "failed")
                self.assertIn(text, failure["summary"])
                self.assertEqual(pause["source"]["operation_id"], op["id"])
                self.assertEqual(pause["failure"]["detail"], failure["summary"])
                self.assertFalse(account.get("restrictions"))
                self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps([pause, account]))
                self.assertNotIn("rateLimitExceeded", json.dumps(op["diagnostics"]))
                if case == "stream":
                    self.assertIn("OpenAI", failure["summary"])
                    self.assertEqual(failure["source"], "error")
                    self.assertEqual(pause["failure"]["http_status"], 503)
                if case == "body":
                    self.assertEqual(failure["upstream_code"], "rate_limit_exceeded")

    def test_interrupted_or_inconsistent_terminal_is_not_a_confirmed_failure(self):
        for case in ("interrupt", "invalid"):
            with self.subTest(case=case):
                account = self.run_case("terminal_" + case)
                self.assertEqual(account["operation"]["message_status"], "unknown")
                self.assertIn("unknown", account["restrictions"])
                self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(account))
                self.assertEqual(sum(c.get("method") == "turn/start" for c in self.calls(account)), 1)

    def test_failed_send_retains_before_without_recovery_or_replay(self):
        for scenario, status in (("failed_turn", "failed"), ("disconnect", "unknown")):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario)
                op = result["operation"]
                self.assertEqual(op["message_status"], status)
                self.assertEqual(op["stage"], "failed")
                self.assertEqual(op["quota_status"], "not_read")
                self.assertNotIn("after", op)
                self.assertEqual(result["last_quota"], op["before"])
                methods = [c.get("method") for c in self.calls(result)]
                self.assertEqual(methods.count("turn/start"), 1)
                self.assertEqual(methods.count("account/rateLimits/read"), 1)
                self.assertEqual(methods.count("account/read"), 1)
                self.assertEqual(methods.count("account/login/start"), 0)

    def test_structured_failure_is_safe_and_survives_recovery_failure(self):
        for scenario, category in (("usage_limit", "usageLimitExceeded"),
                                   ("stream_error", "responseStreamDisconnected"),
                                   ("unsafe_error", "unknown"),
                                   ("recovery_failure", "responseStreamDisconnected")):
            with self.subTest(scenario=scenario):
                self.manager.root = self.root / scenario
                result = self.run_case(scenario)
                failure = result["operation"].get("failure", {})
                self.assertEqual(failure.get("category"), category)
                self.assertEqual(failure.get("stage"), "sending")
                self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(result))
                if scenario == "stream_error":
                    self.assertEqual(failure.get("http_status"), 503)
                if scenario == "recovery_failure":
                    self.assertEqual(result["operation"]["quota_status"], "not_read")
                    self.assertEqual(result["last_quota"], result["operation"]["before"])

    def test_failure_does_not_open_recovery_identity_or_quota_requests(self):
        result = self.run_case("recovery_identity")
        self.assertEqual(result["operation"]["quota_status"], "not_read")
        methods = [c.get("method") for c in self.calls(result)]
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertEqual(methods.count("account/login/start"), 0)
        self.assertEqual(methods.count("account/read"), 1)
        self.assertEqual(methods.count("account/rateLimits/read"), 1)
        self.assertEqual(result["last_quota"], result["operation"]["before"])

    def test_before_is_retained_across_replacement_and_restart(self):
        for source in ("operation", "batch_result"):
            account = self.account(email=source + "@example.com")
            directory = self.manager.directory(account["id"])
            record = self.manager.read(directory)
            old = {"observed_at": "2026-10-08T01:00:00+00:00", "seven_day_used_pct": 16}
            latest = {"observed_at": "2026-10-08T02:00:00+00:00", "seven_day_used_pct": 100, "seven_day_resets_at": None}
            record[source] = {"stage": "failed", "before": latest, "after": old}
            ca.write_record(directory / "profile.json", record)
            with mock.patch.object(self.manager, "rpc_factory", side_effect=ca.ActionError("fixture failure")):
                self.manager.start(account["id"], refresh_only=True)
                result = self.wait(account["id"])
            self.assertEqual(result["last_quota"], latest)
            restarted = ca.Manager(self.manager.root)
            self.addCleanup(restarted.close)
            self.assertEqual(restarted.view(directory)["last_quota"], latest)

    def test_tools_are_rejected(self):
        result = self.run_case("tool_request")
        self.assertEqual(result["operation"]["stage"], "failed")
        self.assertIn("工具", result["operation"]["detail"])

    def test_official_link_validation_and_redacted_error(self):
        for scenario in ("bad_url", "login_error"):
            with self.subTest(scenario=scenario):
                result = self.run_case(scenario, login_only=True)
                self.assertEqual(result["operation"]["message_status"], "not_sent")
                self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(result))
                self.assertNotIn("evil.example", json.dumps(result))

    def test_pending_login_polling_duplicate_lock_and_cancellation(self):
        self.scenario = "wait_login"
        account = self.account(signed_in=False)
        self.manager.start(account["id"], login_only=True)
        pending = self.wait(account["id"], "login")
        self.assertEqual(pending["operation"]["user_code"], "TEST-CODE")
        directory = self.manager.directory(account["id"])
        self.assertNotIn("TEST-CODE", (directory / "profile.json").read_text())
        second_manager = ca.Manager(self.manager.root)
        self.assertTrue(second_manager.list()["accounts"][0]["busy"])
        with self.assertRaises(ca.ActionError) as error:
            second_manager.start(account["id"])
        self.assertEqual(error.exception.status, 409)
        with self.assertRaises(ca.ActionError):
            self.manager.forget_login(account["id"])
        self.manager.cancel(account["id"])
        cancelled = self.wait(account["id"])
        self.assertEqual(cancelled["operation"]["stage"], "cancelled")
        self.assertNotIn("user_code", cancelled["operation"])

    def test_deadline_cleans_up_child_without_replaying_send(self):
        with mock.patch.object(ca, "SEND_SECONDS", .2):
            result = self.run_case("wait_turn")
        self.assertEqual(result["operation"]["stage"], "failed")
        self.assertEqual(result["operation"]["message_status"], "unknown")
        self.assertFalse(self.manager.jobs)
        self.assertEqual(result["operation"]["failure"]["category"], "timeout")
        self.assertEqual(result["operation"]["quota_status"], "not_read")
        self.assertEqual([c.get("method") for c in self.calls(result)].count("turn/start"), 1)

    def test_cancel_unknown_send_keeps_result_and_reaps_only_peer(self):
        self.scenario = "wait_completion"
        account = self.account()
        self.manager.start(account["id"])
        self.wait(account["id"], "sending")
        self.manager.cancel(account["id"])
        result = self.wait(account["id"])
        self.assertEqual(result["operation"]["message_status"], "unknown")
        self.assertEqual(result["operation"]["quota_status"], "not_read")
        self.assertEqual(result["operation"]["stage"], "cancelled")
        self.assertIn("unknown", result["restrictions"])
        self.assertEqual(len(self.spawned), 1)
        self.assertFalse(self.manager.jobs)
        self.assertEqual([c.get("method") for c in self.calls(result)].count("account/rateLimits/read"), 1)

    def test_missing_login_send_and_refresh_never_start_a_peer(self):
        account = self.account(signed_in=False)
        for refresh_only in (False, True):
            self.manager.start(account["id"], refresh_only=refresh_only)
            result = self.wait(account["id"])
            self.assertEqual(result["operation"]["failure"]["category"], "needsLogin")
            self.assertEqual(result["operation"]["message_status"], "not_sent")
            self.assertTrue(result["login_required"])
        self.assertEqual(self.spawned, [])

    def test_invalid_saved_login_is_marked_for_reauthentication(self):
        account = self.account()
        directory = self.manager.directory(account["id"])
        record = self.manager.read(directory)
        record["operation"] = {"id": "stale-login", "stage": "failed", "started_at": "2026-11-02T00:00:00Z",
                                "refresh_only": True, "message_status": "not_sent", "quota_status": "not_read",
                                "detail": "登录态不可用，请单独登录；本次未发送消息。",
                                "failure": {"stage": "checking", "category": "needsLogin"}}
        self.manager.save(directory, record)
        result = self.manager.view(directory)
        self.assertTrue(result["has_credentials"])
        self.assertEqual(result["operation"]["failure"]["category"], "needsLogin")
        self.assertTrue(result["login_required"])
        self.assertEqual(result["operation"]["message_status"], "not_sent")
        self.manager.start(account["id"], refresh_only=True)
        self.assertTrue(self.wait(account["id"])["login_required"])
        self.assertEqual(self.spawned, [], "known invalid credentials must be rejected locally")

    def test_restored_profile_must_sign_in_before_any_work_or_refresh(self):
        for mode in ("absent", "replaced", "unchanged"):
            account = self.account(account_id="office-" + mode, signed_in=mode != "absent")
            directory = self.manager.directory(account["id"])
            record = self.manager.read(directory)
            if mode == "replaced":
                auth = directory / "codex/auth.json"
                data = json.loads(auth.read_text())
                data["tokens"]["access_token"] = "synthetic-older-login"
                auth.write_text(json.dumps(data))
            record.update(login_required=True, restore_login=True)
            self.manager.save(directory, record)
            previous = len(self.spawned)
            for flags in ({}, {"refresh_only": True}):
                with self.assertRaises(ca.ActionError):
                    self.manager.start(account["id"], **flags)
                self.assertEqual(len(self.spawned), previous)
            self.manager.start(account["id"], login_only=True)
            result = self.wait(account["id"])
            methods = [call.get("method") for call in self.calls(result)]
            self.assertEqual(methods.count("account/login/start"), 1)
            self.assertNotIn("turn/start", methods)
            self.assertNotIn("account/rateLimits/read", methods)
            if mode == "unchanged":
                self.assertEqual(result["operation"]["stage"], "failed")
                self.assertTrue(result["login_required"])
                self.assertTrue(self.manager.read(directory)["restore_login"])
                continue
            self.assertEqual(result["operation"]["stage"], "succeeded", mode)
            self.assertFalse(result["login_required"])
            self.assertFalse(self.manager.read(directory).get("restore_login"))
            self.manager.start(account["id"], refresh_only=True)
            self.assertEqual(self.wait(account["id"])["operation"]["stage"], "succeeded")

    def test_relogin_clears_requirement_without_sending_or_querying(self):
        self.scenario = "expired_login"
        account = self.account()
        # Sending still checks the remote identity; quota-only reads do not.
        self.manager.start(account["id"])
        failed = self.wait(account["id"])
        self.assertTrue(failed["has_credentials"])
        self.assertTrue(failed["login_required"])
        self.manager.start(account["id"], login_only=True)
        finished = self.wait(account["id"])
        self.assertEqual(finished["operation"]["stage"], "succeeded")
        self.assertFalse(finished["login_required"])
        self.assertEqual(finished["last_failure"]["failure"]["category"], "needsLogin")
        methods = [c.get("method") for c in self.calls(finished)]
        self.assertEqual(methods.count("account/login/start"), 1)
        self.assertNotIn("account/rateLimits/read", methods)
        self.assertNotIn("turn/start", methods)
        self.scenario = "success"
        self.manager.start(account["id"], refresh_only=True)
        self.assertFalse(self.wait(account["id"])["login_required"])

    def test_cancelled_relogin_keeps_login_requirement_across_restart(self):
        account = self.account()
        directory = self.manager.directory(account["id"])
        record = self.manager.read(directory)
        record["operation"] = {"id": "old", "stage": "failed", "message_status": "not_sent",
                               "failure": {"category": "needsLogin"}}
        self.manager.save(directory, record)
        prepared = self.manager.prepare(account["id"], login_only=True)
        prepared[2]["cancelled"].set()
        self.manager.launch(prepared)
        result = self.wait(account["id"])
        self.assertEqual(result["operation"]["stage"], "cancelled")
        observer = ca.Manager(self.manager.root)
        self.addCleanup(observer.close)
        self.assertTrue(observer.view(directory)["login_required"])
        self.assertEqual(self.spawned, [])

    def test_restart_is_visible_without_new_work(self):
        account = self.account()
        path = self.manager.directory(account["id"])
        record = self.manager.read(path)
        record["operation"] = {"stage": "sending", "message_status": "unknown"}
        self.manager.save(path, record)
        recovered = ca.Manager(self.manager.root).list()["accounts"][0]
        self.assertEqual(recovered["operation"]["stage"], "interrupted")
        self.assertEqual(recovered["operation"]["message_status"], "unknown")
        self.assertFalse(self.spawned)

    def test_profile_identity_and_path_validation(self):
        first = self.account()
        self.assertEqual(self.account()["id"], first["id"])
        other = self.account("two@example.com")
        self.assertNotEqual(first["id"], other["id"])
        another_workspace = self.account(account_id="workspace-two")
        self.assertNotEqual(first["id"], another_workspace["id"])
        with self.assertRaises(ca.ActionError):
            self.manager.add("one@example.com")
        for bad in ("../../outside", None, "anything"):
            with self.assertRaises(ca.ActionError):
                self.manager.start(bad)
        for bad in ("invalid", " a@b.c", "a@b\nc"):
            with self.assertRaises(ca.ActionError):
                self.manager.add(bad)

    def test_email_only_form_reuses_profile_after_workspace_is_bound(self):
        account = self.manager.add("one@example.com")
        self.manager.start(account["id"], login_only=True)
        self.wait(account["id"])
        self.assertEqual(self.manager.add("ONE@example.com")["id"], account["id"])
        self.assertEqual(self.account()["id"], account["id"])


if __name__ == "__main__":
    unittest.main()
