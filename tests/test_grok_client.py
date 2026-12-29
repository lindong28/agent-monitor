"""Synthetic Grok 1.0.116 contracts; no CLI, account or network access.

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
