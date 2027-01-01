"""Synthetic agy fixtures; never launch the executable or read provider state."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_monitor.accounts import agy_client as client


class AgyClientTests(unittest.TestCase):
    def setUp(self):
        self.home = Path("/synthetic/agy/.gemini/antigravity-cli")

    def quota(self, buckets, *, group="Gemini", **extra):
        body = {"groups": [{"name": group, "buckets": buckets}], **extra}
        return client.result("quota", 0, json.dumps(body), "private diagnostic")

    def send(self, **overrides):
        # The envelope shape is documented at /docs/cli/headless/.
        body = {"conversation_id": "055a398f-db14-4c5f-abbb-1bf03f8120a7",
                "status": "SUCCESS", "response": "synthetic response",
                "num_turns": 1, "usage": {"input_tokens": 120, "output_tokens": 4}}
        body.update(overrides)
        return client.result("send", 0, json.dumps(body), "private diagnostic")

    def test_managed_actions_do_not_claim_home_is_keyring_isolation(self):
        for action in ("login", "quota", "send", "launch"):
            with self.subTest(action=action):
                self.assertIn("共享钥匙串", client.unavailable(action, self.home, managed=True))
        self.assertIsNone(client.unavailable("launch", self.home, managed=False))
        self.assertIsNone(client.unavailable("quota", self.home, managed=False))
        for action in ("login", "send", "unknown"):
            self.assertIsNotNone(client.unavailable(action, self.home, managed=False))

    def test_identity_and_environment_never_read_private_state(self):
        with patch("pathlib.Path.open", side_effect=AssertionError("private read")):
            self.assertIsNone(client.identity(self.home))
            self.assertEqual(client.environment(self.home, managed=False), {})
            self.assertEqual(client.environment(self.home, managed=True), {})
            self.assertEqual(client.native_args(self.home), ())

    def test_commands_and_native_launch(self):
        args = {"model": "", "message": "hello", "operation_id": "synthetic"}
        self.assertEqual(client.command("quota", self.home, **args),
                         ("--no-server", "usage", "--json"))
        self.assertEqual(client.command("launch", self.home, **args), ())
        for action in ("send", "login", "logout", "unknown"):
            with self.assertRaises(ValueError):
                client.command(action, self.home, **args)

    def test_quota_envelope_requires_a_successful_zero_turn_usage_command(self):
        data = {"groups": [{"name": "One", "buckets": [{"name": "Weekly", "remaining_fraction": .25}]}]}
        command = {"name": "usage", "data": data}
        envelope = {"command": command, "status": "SUCCESS", "num_turns": 0, "response": "private",
                    "conversation_id": "private", "usage": {"total_tokens": 0}}
        good = client.result("quota", 0, json.dumps(envelope), "")
        self.assertEqual(good["status"], "completed")
        self.assertEqual(good["windows"][0]["remaining"], 25)
        self.assertNotIn("private", json.dumps(good))
        self.assertNotIn("identity", good)
        for delta in ({"status": "ERROR"}, {"num_turns": 1}, {"num_turns": False},
                      {"command": dict(command, name="other")}, {"command": None},
                      {"command": dict(command, data=None)}, {"groups": data["groups"]}):
            with self.subTest(delta=delta):
                result = client.result("quota", 0, json.dumps({**envelope, **delta}), "")
                self.assertNotEqual(result["status"], "completed")
                self.assertEqual(result["windows"], [])

    def test_model_groups_keep_each_quota_window(self):
        body = {"groups": [
            {"name": "Gemini", "buckets": [
                {"name": "Five hours", "remaining_fraction": 0.25,
                 "reset_time": "2026-12-29T10:30:00Z"},
                {"name": "Weekly", "remaining_fraction": 0,
                 "reset_time": "2027-01-01T12:00:00+08:00"}]},
            {"name": "Claude and GPT", "buckets": [
                {"name": "Weekly", "remaining_amount": 12}]}],
                "overage_enabled": True}
        actual = client.result("quota", 0, json.dumps(body), "")
        self.assertEqual(actual["status"], "completed")
        self.assertEqual([row["remaining"] for row in actual["windows"]], [25, 0, 12])
        self.assertEqual([row["unit"] for row in actual["windows"]],
                         ["percent", "percent", "count"])
        self.assertEqual(actual["windows"][2]["model"], "Claude and GPT")
        self.assertEqual(actual["windows"][0]["reset_at"], "2026-12-29T10:30:00+00:00")
        self.assertNotIn("allowed", actual)

    def test_missing_disabled_and_invalid_amounts_never_become_zero(self):
        for extra in ({"remaining_fraction": None}, {"remaining_fraction": 2},
                      {"remaining_fraction": True}, {"remaining_fraction": -1},
                      {"remaining_fraction": float("nan")},
                      {"remaining_amount": False}, {"remaining_amount": 3.5},
                      {"remaining_amount": -1},
                      {"remaining_fraction": 0.9, "disabled": True}):
            with self.subTest(extra=extra):
                row = self.quota([{"name": "Weekly", **extra}])["windows"][0]
                self.assertIsNone(row["remaining"])
        self.assertEqual(self.quota([{"name": "Weekly", "remaining_amount": 0}])
                         ["windows"][0]["remaining"], 0)

    def test_reset_requires_timezone_and_labels_are_bounded(self):
        for stamp in (None, "", "tomorrow", "2026-12-29T10:30:00", "secret"):
            self.assertIsNone(self.quota([{"name": "Weekly", "remaining_fraction": None,
                                          "reset_time": stamp}])
                              ["windows"][0]["reset_at"])
        row = self.quota([{"name": "Quota", "window": "5 hours",
                           "remaining_fraction": None}])["windows"][0]
        self.assertEqual(row["label"], "Gemini · Quota · 5 hours")
        for name in ("", "\nsecret", "x" * 161, 12):
            self.assertEqual(self.quota([{"name": name}])["status"], "unknown")

    def test_unknown_and_empty_schema_are_not_available_quota(self):
        for body in ({}, {"groups": []}, {"groups": None}, {"groups": [None]},
                     {"groups": [{"name": "Gemini", "buckets": {}}]},
                     {"quotas": {"groups": []}}):
            actual = client.result("quota", 0, json.dumps(body), "")
            self.assertEqual(actual["status"], "unknown")
            self.assertEqual(actual["windows"], [])

    def test_partial_schema_preserves_known_windows_and_reports_gap(self):
        actual = self.quota([{"name": "Known", "remaining_fraction": 0.5},
                             {"name": "Unknown"}, None])
        self.assertEqual(actual["status"], "unknown")
        self.assertEqual(len(actual["windows"]), 1)
        self.assertEqual(actual["windows"][0]["remaining"], 50)

    def test_valid_receipt_whitelists_metadata(self):
        actual = self.send(response="PRIVATE RESPONSE", token="SECRET",
                           usage={"input_tokens": 120, "output_tokens": 4,
                                  "thinking_tokens": True, "cache_read_tokens": -2,
                                  "total_tokens": "124", "secret": "SECRET"})
        self.assertEqual(actual, {"status": "completed", "scope": "none",
                                 "session_id": "055a398f-db14-4c5f-abbb-1bf03f8120a7",
                                 "usage": {"input_tokens": 120, "output_tokens": 4}})
        self.assertNotIn("attempts", actual)

    def test_exit_zero_and_partial_output_are_not_success(self):
        for status in ("CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING", "", None):
            self.assertEqual(self.send(status=status)["status"], "unknown")
        for override in ({"num_turns": 2}, {"num_turns": True}, {"num_turns": "1"},
                         {"response": ""}, {"conversation_id": "SECRET"},
                         {"conversation_id": 123}):
            self.assertEqual(self.send(**override)["status"], "unknown")
        self.assertEqual(client.result("send", 0, "success", "")["status"], "unknown")
        self.assertEqual(client.result("login", 0, "signed in", "")["status"], "unknown")

    def test_error_and_invalid_json_never_echo_diagnostics(self):
        self.assertEqual(self.send(status="ERROR", error="SECRET")["status"], "failed")
        for action in ("send", "quota", "login"):
            for raw in ("SECRET", "[]", '{"status":"SUCCESS","status":"ERROR"}',
                        "[" * 2000, "x" * 1_048_577):
                actual = client.result(action, 1, raw, "Bearer SECRET")
                self.assertNotIn("SECRET", json.dumps(actual))
                self.assertNotEqual(actual["status"], "completed")

    def test_unverified_oauth_client_never_becomes_login_challenge(self):
        good = "https://accounts.google.com/o/oauth2/v2/auth?client_id=synthetic&state=test"
        self.assertIsNone(client.challenge("Open:\n" + good))
        for bad in ("https://accounts.google.com.evil.invalid/o/oauth2/auth",
                    "https://evil@accounts.google.com/o/oauth2/auth",
                    "https://accounts.google.com:444/o/oauth2/auth",
                    "https://accounts.google.com/o/oauth2/auth#secret",
                    "https://accounts.google.com/unrelated",
                    "http://accounts.google.com/o/oauth2/auth", "SECRET"):
            self.assertIsNone(client.challenge(bad))


if __name__ == "__main__":
    unittest.main()
