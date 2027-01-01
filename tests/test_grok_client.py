"""Synthetic Grok contracts; no CLI, account or network access.

The final-object fixture follows bundled 14-headless-mode.md, JSON Output.
Command expectations follow grok login/usage --help from version 1.0.116.
"""

import json
from pathlib import Path
import unittest
from unittest import mock

from agent_monitor.accounts import grok_client as client


def final_object(**changes):
    payload = {
        "type": "result", "subtype": "success", "is_error": False,
        "text": "Synthetic response", "stopReason": "end_turn",
        "sessionId": "01900000-0000-7000-8000-000000000001",
        "requestId": "req_synthetic", "num_turns": 7,
        "usage": {"input_tokens": 7210, "output_tokens": 1893,
                  "cache_read_input_tokens": 41000, "cache_creation_input_tokens": 0,
                  "reasoning_tokens": 412, "total_tokens": 50103},
        "total_cost_usd": 0.01268905,
    }
    payload.update(changes)
    return json.dumps(payload)


def plan_output(**changes):
    # Bundled user-guide/17-sessions.md, "Your plan's usage as JSON".
    payload = {
        "status": "ok", "plan": "Pro", "period": "weekly", "usedPercent": 42.5,
        "resetsAt": "2026-06-08T00:00:00Z", "payAsYouGo": {"mode": "disabled"},
        "partialFailure": None,
    }
    payload.update(changes)
    return json.dumps(payload)


class GrokPlanTests(unittest.TestCase):
    expected = client.QuotaSubject("account-a", "team-1", "instance-a")
    observed = client.QuotaSubject("account-a", "team-1", "instance-a")

    def receipt(self, raw, code=0):
        return client.result("quota", code, raw, "SECRET_STDERR",
                             expected=self.expected, observed=self.observed)

    def assert_unavailable(self, result):
        self.assertNotEqual(result["status"], "completed")
        self.assertEqual(result["windows"], [])
        self.assertNotIn("allowed", result)
        self.assertNotIn("identity", result)
        self.assertNotIn("SECRET", json.dumps(result))

    def test_plan_is_not_a_receipt_and_cannot_identify_the_user(self):
        raw = plan_output()
        usage = client.parse_plan_usage(0, raw)
        self.assertEqual(usage.status, "ok")
        self.assertEqual(usage.used_percent, 42.5)
        self.assertFalse(usage.partial_failure)
        self.assertFalse(hasattr(usage, "windows"))
        for evidence in ({}, {"expected": self.expected}, {"observed": self.observed}):
            with self.subTest(evidence=evidence):
                result = client.result("quota", 0, raw, "", **evidence)
                self.assert_unavailable(result)
                self.assertIn("/usage", result["reason"])
        self.assertEqual(self.receipt(raw)["identity"],
                         {"account_id": "account-a", "service": "grok", "workspace": "team-1"})
        self.assertNotIn(self.observed.daemon_id, json.dumps(self.receipt(raw)))
        self.assertEqual(self.receipt(raw)["windows"], [
            {"label": "每周套餐额度", "unit": "percent", "remaining": 57.5,
             "reset_at": "2026-06-08T00:00:00+00:00"}])

    def test_terminal_account_must_match_actual_account_team_and_daemon(self):
        raw = plan_output()
        for observed in (
            client.QuotaSubject("account-b", "team-1", "instance-a"),
            client.QuotaSubject("account-a", "team-2", "instance-a"),
            client.QuotaSubject("account-a", "team-1", "instance-b"),
            client.QuotaSubject("account-b", "team-1", "instance-b"),
        ):
            with self.subTest(observed=observed):
                result = client.result("quota", 0, raw, "", expected=self.expected, observed=observed)
                self.assert_unavailable(result)
                self.assertIn("不符", result["reason"])
        for missing in (None, "", False, " ", "bad\nid"):
            for index in range(3):
                parts = ["account-a", "team-1", "instance-a"]
                parts[index] = missing
                who = client.QuotaSubject(*parts)
                with self.subTest(field=index, missing=missing):
                    self.assert_unavailable(client.result("quota", 0, raw, "", expected=who, observed=who))

    def test_percent_is_used_not_remaining_fraction_or_request_count(self):
        for used, remaining in ((0, 100), (0.5, 99.5), (1, 99), (100, 0)):
            with self.subTest(used=used):
                result = self.receipt(plan_output(period="monthly", usedPercent=used))
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["windows"][0]["remaining"], remaining)
                self.assertEqual(result["windows"][0]["unit"], "percent")
                self.assertIn("月", result["windows"][0]["label"])
                self.assertNotIn("allowed", result)
        for value in (True, False, "30", {}, -0.1, 100.1, float("nan"), float("inf"), 10**500):
            with self.subTest(value=value):
                self.assert_unavailable(self.receipt(plan_output(usedPercent=value)))

    def test_decimal_boundaries_are_checked_before_float_rounding(self):
        for invalid in ("-1e-500", "100.00000000000000001", "1e99999999999999999999999"):
            with self.subTest(invalid=invalid):
                self.assert_unavailable(self.receipt(plan_output().replace("42.5", invalid)))
        remaining = self.receipt(plan_output().replace("42.5", "99.9999999999999999"))
        self.assertEqual(remaining["windows"][0]["remaining"], 1e-16)
        underflow = self.receipt(plan_output().replace("42.5", "99." + "9" * 400))
        self.assert_unavailable(underflow)
        self.assertEqual(self.receipt(plan_output(usedPercent=99.9))["windows"][0]["remaining"], 0.1)
        self.assertIsNone(client.parse_plan_usage(0, plan_output(partialFailure=float("nan"))))

    def test_nulls_stay_unknown_and_partial_data_does_not_replace_a_reading(self):
        raw = plan_output(plan=None, period=None, usedPercent=None, resetsAt=None)
        usage = client.parse_plan_usage(0, raw)
        self.assertIsNone(usage.used_percent)
        self.assert_unavailable(self.receipt(raw))
        window, = self.receipt(plan_output(plan=None, period=None, resetsAt=None))["windows"]
        self.assertIsNone(window["reset_at"])
        self.assertIn("周期未知", window["label"])
        self.assertEqual(window["remaining"], 57.5)
        for failure in ("SECRET_DETAIL", {"message": "SECRET_ERROR"}, False, ""):
            with self.subTest(failure=failure):
                raw = plan_output(partialFailure=failure)
                usage = client.parse_plan_usage(0, raw)
                self.assertTrue(usage.partial_failure)
                self.assertNotIn("SECRET", repr(usage))
                self.assert_unavailable(self.receipt(raw))
        incomplete = json.loads(plan_output())
        del incomplete["partialFailure"]
        self.assert_unavailable(self.receipt(json.dumps(incomplete)))

    def test_non_plan_statuses_do_not_imply_a_team_balance_or_zero(self):
        for status in ("managedByTeam", "apiKey", "modelEndpoint", "selfMetered", "noBillingData"):
            with self.subTest(status=status):
                raw = json.dumps({"status": status})
                self.assertEqual(client.parse_plan_usage(0, raw).status, status)
                result = self.receipt(raw)
                self.assert_unavailable(result)
                self.assertEqual(result["status"], "failed")
                self.assertIsNone(client.parse_plan_usage(0, plan_output(status=status)))
        self.assertIn("团队", self.receipt('{"status":"managedByTeam"}')["reason"])

    def test_billing_is_not_an_extra_quota_or_an_authorization(self):
        for billing in ({"mode": "limited", "usedCents": 250, "limitCents": 500},
                        {"mode": "unlimited", "usedCents": 20},
                        {"mode": "noPersonalLimit", "usedCents": 0}, {"mode": "unknown"}):
            with self.subTest(billing=billing):
                value = self.receipt(plan_output(plan="SECRET_PLAN", payAsYouGo=billing))
                self.assertEqual(value, self.receipt(plan_output()))
                self.assertNotIn("SECRET", json.dumps(value))
                self.assertNotIn("allowed", value)
                self.assert_unavailable(self.receipt(plan_output(payAsYouGo=billing, usedPercent=None)))

    def test_unrecognized_billing_shape_cannot_establish_a_complete_plan(self):
        for billing in (
            {"mode": "limited"}, {"mode": "limited", "usedCents": 5, "limitCents": None},
            {"mode": "unlimited", "usedCents": -1}, {"mode": "noPersonalLimit", "usedCents": True},
            {"mode": "disabled", "userId": "account-b"}, {"mode": []},
        ):
            with self.subTest(billing=billing):
                self.assert_unavailable(self.receipt(plan_output(payAsYouGo=billing)))

    def test_reset_is_rfc3339_utc_or_explicitly_unknown(self):
        for reset in ("2026-06-08T00:00:00.125Z", "2026-06-08T00:00:00.125000000+00:00"):
            window, = self.receipt(plan_output(resetsAt=reset))["windows"]
            self.assertEqual(window["reset_at"], "2026-06-08T00:00:00.125000+00:00")
        for reset in ("2026-06-08", "2026-06-08T00:00:00", "2026-06-08T00:00:00+05:00",
                      "2026-02-30T00:00:00Z", "2026-06-08X00:00:00Z", 0):
            with self.subTest(reset=reset):
                self.assert_unavailable(self.receipt(plan_output(resetsAt=reset)))

    def test_invalid_unrecognized_or_mixed_objects_are_not_plan_readings(self):
        for raw in (
            None, "", "[]", "null", "SECRET_TRACE", final_object(), plan_output() * 2,
            '{"sessionId":"synthetic","session":{},"turns":[]}', '{"status":"other"}',
            plan_output(status=[]), plan_output(usedPercent=10, remaining=5),
            plan_output(account_id="account-a", team_id="team-1", daemon_id="instance-a"),
            plan_output(period="daily"), plan_output(period={}), plan_output(plan=123),
            plan_output(payAsYouGo={"mode": "other"}), plan_output(payAsYouGo=None),
            plan_output().replace('"status":', '"status":"managedByTeam","status":'),
            plan_output().replace('"mode":', '"mode":"limited","mode":'),
            " " * 2_000_001 + plan_output(), "[" * 2000 + "]" * 2000,
        ):
            with self.subTest(raw=str(raw)[:64]):
                self.assertIsNone(client.parse_plan_usage(0, raw))
                self.assert_unavailable(self.receipt(raw))
        for code in (1, 143, False):
            self.assert_unavailable(self.receipt(plan_output(), code))

    def test_owner_keeps_last_good_reading_after_subject_conflict_or_incomplete_result(self):
        from agent_monitor.accounts import client_policy, client_store

        profile = client_store.new_profile("native", "synthetic")
        profile.update(bound=True, identity={"account_id": "account-a", "service": "grok", "workspace": "team-1"})
        state = {"profiles": {"native": profile}, "agent_id": "grok", "pause": None}

        def finish(result):
            op = client_store.operation("quota", status="running")
            op["profile_id"] = "native"
            client_policy.finish(state, profile, op, result, "synthetic")
            return op["status"]

        self.assertEqual(finish(self.receipt(plan_output())), "completed")
        previous = profile["quota"]
        self.assertEqual(previous["windows"][0]["remaining"], 57.5)
        for result in (
            self.receipt(plan_output(usedPercent=1, partialFailure="SECRET")),
            self.receipt(plan_output(usedPercent=None)),
            client.result("quota", 0, plan_output(usedPercent=99), "", expected=self.expected,
                          observed=client.QuotaSubject("account-b", "team-1", "instance-a")),
        ):
            self.assertNotEqual(finish(result), "completed")
            self.assertIs(profile["quota"], previous)

    def test_owner_refuses_a_valid_result_delivered_to_another_account_or_team(self):
        from agent_monitor.accounts import client_policy, client_store

        result = self.receipt(plan_output())
        self.assertEqual(result["status"], "completed")
        for account, team in (("account-b", "team-1"), ("account-a", "team-2")):
            with self.subTest(account=account, team=team):
                profile = client_store.new_profile("native", "synthetic")
                profile.update(bound=True, identity={"account_id": account, "service": "grok", "workspace": team})
                state = {"profiles": {"native": profile}, "agent_id": "grok", "pause": None}
                op = client_store.operation("quota", status="running")
                op["profile_id"] = "native"
                client_policy.finish(state, profile, op, result, "synthetic")
                self.assertIsNone(profile["quota"])
                self.assertEqual(op["status"], "failed")
                self.assertTrue(profile["conflict"])


class GrokClientTests(unittest.TestCase):
    def setUp(self):
        self.home = Path("/fixture/managed/grok-one")

    def args(self, action, **changes):
        arguments = {"model": "", "message": "Synthetic test",
                     "operation_id": "01900000-0000-7000-8000-000000000001"}
        arguments.update(changes)
        return client.command(action, self.home, **arguments)

    def test_identity_never_reads_credentials_or_uses_directory_name(self):
        with mock.patch("pathlib.Path.open", side_effect=AssertionError("File read forbidden")):
            for home in (self.home, Path("/fixture/native/.grok")):
                self.assertIsNone(client.identity(home))

    def test_environment_does_not_copy_secrets_or_claim_retry_control(self):
        with mock.patch.dict("os.environ", {"XAI_API_KEY": "SECRET_FIXTURE",
                                           "GROK_AUTH_PROVIDER_COMMAND": "private-helper"}):
            for managed in (False, True):
                env = client.environment(self.home, managed=managed)
                self.assertEqual(env["GROK_HOME"], str(self.home))
                self.assertEqual(env["GROK_SHARED_DAEMON"], "0")
                self.assertEqual(env["DISABLE_TELEMETRY"], "1")
                self.assertNotIn("SECRET_FIXTURE", json.dumps(env))
                self.assertNotIn("GROK_MAX_RETRIES", env)
                self.assertNotIn("HOME", env)

    def test_device_login_needs_stable_identity_even_with_private_leader_socket(self):
        self.assertEqual(client.unavailable("login", self.home, managed=True), client.REGISTRATION_NOTICE)
        self.assertEqual(self.args("login"), (
            "--no-leader", "--leader-socket", str(self.home / "leader.sock"),
            "login", "--device-auth"))
        self.assertIsNotNone(client.unavailable("login", self.home, managed=False))

    def test_independent_accounts_have_distinct_routes(self):
        one = client.native_args(self.home)
        two = client.native_args(Path("/fixture/managed/grok-two"))
        self.assertNotEqual(one[-1], two[-1])
        self.assertIn("--no-leader", one)
        self.assertIn("--no-leader", two)

    def test_native_launch_does_not_add_prompt_or_change_default_model(self):
        self.assertEqual(self.args("launch"), client.native_args(self.home))
        self.assertEqual(self.args("launch", model="grok-example")[-2:],
                         ("--model", "grok-example"))
        self.assertIsNone(client.unavailable("launch", self.home, managed=True))

    def test_quota_command_is_known_but_unknown_origin_prevents_execution(self):
        self.assertEqual(self.args("quota")[-2:], ("usage", "--json"))
        self.assertEqual(client.ORIGINS["quota"], ())
        for managed in (True, False):
            problem = client.unavailable("quota", self.home, managed=managed)
            self.assertIn("/usage", problem)
            self.assertIn("后台服务", problem)
            self.assertIn("无法同步", problem)
        self.assertEqual(client.ORIGINS["login"], ("https://auth.x.ai",))

    def test_automatic_send_is_not_unlocked_by_zero_retry_environment(self):
        with mock.patch.dict("os.environ", {"GROK_MAX_RETRIES": "0"}):
            for managed in (False, True):
                self.assertIsNotNone(client.unavailable("send", self.home, managed=managed))
            with self.assertRaises(ValueError):
                self.args("send")
        self.assertEqual(client.ORIGINS["send"], ())

    def test_unknown_action_fails_without_echoing_input(self):
        with self.assertRaises(ValueError) as error:
            self.args("SECRET_FIXTURE")
        self.assertNotIn("SECRET_FIXTURE", str(error.exception))

    def test_challenge_uses_only_official_https_url_and_device_code(self):
        text = "Synthetic login\nhttps://auth.x.ai/device?user_code=ABCD-EFGH\nprivate text"
        self.assertEqual(client.challenge(text), {
            "url": "https://auth.x.ai/device?user_code=ABCD-EFGH", "code": "ABCD-EFGH"})
        self.assertEqual(client.challenge("https://auth.x.ai/device"),
                         {"url": "https://auth.x.ai/device"})

    def test_challenge_rejects_lookalikes_credentials_callbacks_and_bad_queries(self):
        for url in (
            "http://auth.x.ai/device", "https://auth.x.ai.evil.example/device",
            "https://auth.x.ai@evil.example/device", "https://name:secret@auth.x.ai/device",
            "https://auth.x.ai:444/device", "https://auth.x.ai/device#secret",
            "https://auth.x.ai/device?access_token=SECRET_FIXTURE",
            "https://auth.x.ai/callback", "https://auth.x.ai/oauth/authorize",
            "https://auth.x.ai/device?user_code=ABCD&user_code=EFGH",
            "https://auth.x.ai/device?user_code=", "https://auth.x.ai:bad/device",
        ):
            with self.subTest(url=url):
                self.assertIsNone(client.challenge(url))

    def test_challenge_reads_only_recent_buffer(self):
        self.assertIsNone(client.challenge("https://auth.x.ai/device " + "x" * 8192))

    def test_login_exit_zero_does_not_establish_identity(self):
        for returncode in (0, 1, 143):
            value = client.result("login", returncode, "SECRET_FIXTURE", "SECRET_FIXTURE")
            self.assertNotEqual(value["status"], "completed")
            self.assertNotIn("identity", value)
            self.assertNotIn("SECRET_FIXTURE", json.dumps(value))

    def test_quota_fields_are_not_guessed_or_used_to_grant_send_permission(self):
        value = client.result("quota", 0, '{"remaining":100,"allowed":true}', "")
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(value["windows"], [])
        self.assertNotIn("allowed", value)

    def test_completed_send_requires_request_identity_final_reason_and_answer(self):
        value = client.result("send", 0, final_object(), "")
        self.assertEqual(value["status"], "completed")
        self.assertEqual(value["request_id"], "req_synthetic")
        self.assertEqual(value["usage"]["input_tokens"], 7210)
        self.assertNotIn("attempts", value)  # num_turns is not retry attempts.
        for change in ({"requestId": ""}, {"sessionId": ""}, {"text": ""},
                       {"stopReason": "new_reason"}, {"stopReason": []},
                       {"is_error": True}, {"subtype": "error"}, {"error": "secret"}):
            with self.subTest(change=change):
                self.assertNotEqual(client.result("send", 0, final_object(**change), "")["status"],
                                    "completed")

    def test_failures_and_interruption_are_not_automatically_replayable(self):
        for code, content in ((1, final_object()), (143, final_object(stopReason="cancelled")),
                              (0, ""), (0, "not JSON"), (0, "[]"), (0, '{"error":"private"}')):
            with self.subTest(code=code, content=content):
                value = client.result("send", code, content, "private traceback")
                self.assertEqual((value["status"], value["scope"]), ("unknown", "shared"))

    def test_refusal_and_token_limit_are_not_success_even_when_cli_returns_zero(self):
        for reason in ("refusal", "max_tokens"):
            value = client.result("send", 0, final_object(stopReason=reason), "")
            self.assertEqual(value["status"], "failed")

    def test_result_whitelists_usage_and_omits_private_output(self):
        content = final_object(text="SECRET_FIXTURE", thought="SECRET_THOUGHT",
                               usage={"input_tokens": 12, "output_tokens": -1,
                                      "reasoning_tokens": True, "total_tokens": float("inf"),
                                      "credential": "SECRET_FIXTURE"},
                               total_cost_usd=float("nan"))
        value = client.result("send", 0, content, "SECRET_ERROR")
        self.assertEqual(value["usage"], {"input_tokens": 12})
        self.assertNotIn("SECRET", json.dumps(value))

    def test_partial_cost_and_incomplete_usage_do_not_become_totals(self):
        partial = client.result("send", 0, final_object(cost_is_partial=True), "")
        self.assertNotIn("cost_usd", partial["usage"])
        incomplete = client.result("send", 0, final_object(usage_is_incomplete=True), "")
        self.assertEqual(incomplete["status"], "completed")
        self.assertNotIn("usage", incomplete)


if __name__ == "__main__":
    unittest.main()
