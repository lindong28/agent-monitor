"""RPC diagnostic projection: synthetic input only, no provider discovery."""
import json
import unittest
from agent_monitor import diagnostics
from agent_monitor.quota import codex_quota
from agent_monitor.quota.codex_quota import rpc_failure


class RpcEvidenceTests(unittest.TestCase):
    def test_selected_windows_explain_missing_data_without_copying_response(self):
        state = {}

        def capture(at, shape):
            codex_quota.record_windows(state, at, shape)

        week = {"windowDurationMins": 10080, "usedPercent": 0}
        short = {"windowDurationMins": 300, "usedPercent": 100}
        response = {"accountId": "fixture-private",
                    "rateLimitsByLimitId": {"other": {"primary": short}}}
        with self.assertRaises(codex_quota.ReadingError):
            codex_quota.decode(response, "other", on_windows=capture)
        self.assertFalse(state)
        codex_quota.decode(response, "fixture-private", on_windows=capture)
        entries = lambda: state["recent_quota_windows"]
        self.assertEqual(entries()[-1]["bucket"], "missing")
        for slot, reason in ((None, "absent"), ({"windowDurationMins": 30}, "other_duration"),
                             ({"windowDurationMins": "300"}, "invalid_duration"),
                             ({}, "missing_duration"), ({"windowDurationMins": 300}, "5h_missing_usage"),
                             ({**short, "usedPercent": "fixture-private"}, "5h_invalid_usage"),
                             (short, "5h_reported")):
            response["rateLimitsByLimitId"]["codex"] = {"primary": week, "secondary": slot}
            reading = codex_quota.decode(response, "fixture-private", on_windows=capture)
            self.assertEqual(entries()[-1], {"at": reading["observed_at"], "primary": "7d_reported",
                                             "secondary": reason})
            self.assertEqual(reading["seven_day_used_pct"], 0)
            self.assertEqual(reading["five_hour_used_pct"], 100 if slot == short else None)
        capture("fixture-private", {"bucket": "missing"})
        capture(reading["observed_at"], {"primary": "fixture-private", "secondary": "absent"})
        self.assertNotIn("fixture-private", json.dumps(state))
        for _ in range(35):
            codex_quota.decode(response, "fixture-private", on_windows=capture)
        self.assertEqual(len(entries()), 32)

    def test_message_and_unknown_data_survive_failure_persistence(self):
        error = {"code": -32603,
                 "message": 'failed to fetch codex rate limits: GET https://example.test/usage failed; body={"status":503,"error":{"message":"upstream busy"}}',
                 "data": {"request_id": "fixture-request", "unknown_cause": {"region": "example"},
                          "access_token": "fixture-opaque", "escaped": "fixture-opaque"}}
        facts = rpc_failure(error, secrets=("fixture-opaque",))
        self.assertIn("GET https://example.test/usage failed", facts.get("rpc_message", ""))
        self.assertIn("fixture-request", facts.get("rpc_data", ""))
        self.assertIn("unknown_cause", facts["rpc_data"])
        self.assertNotIn("fixture-opaque", json.dumps(facts))
        self.assertFalse(facts["rpc_message_truncated"])
        self.assertFalse(facts["rpc_data_truncated"])
        restored = diagnostics.safe_failure(json.loads(json.dumps(facts)))
        self.assertEqual(restored, facts)
        self.assertIn("fixture-request", diagnostics.failure_summary(restored))

    def test_absent_null_and_truncation_are_distinguishable(self):
        absent = rpc_failure({"code": -32603, "message": "short"})
        null = rpc_failure({"code": -32603, "message": "x" * 3000, "data": None})
        self.assertNotIn("rpc_data", absent)
        self.assertEqual(null.get("rpc_data"), "null")
        self.assertTrue(null.get("rpc_message_truncated"))
        self.assertLessEqual(len(null["rpc_message"]), 2048)
        large = rpc_failure({"code": -32603, "data": {"body": "v" * 3000}})
        self.assertTrue(large.get("rpc_data_truncated"))
        self.assertLessEqual(len(large["rpc_data"]), 2048)

    def test_malformed_body_and_syntax_credentials_keep_context(self):
        facts = rpc_failure({"code": -32603, "message": "context body=broken", "data": {
            "Authorization": "Bearer secret-header", "url": "https://host.test/?access_token=secret-url",
            "unexpected": "retain me"}})
        encoded = json.dumps(facts)
        self.assertIn("body=broken", facts.get("rpc_message", ""))
        self.assertIn("retain me", facts.get("rpc_data", ""))
        self.assertNotIn("secret-header", encoded)
        self.assertNotIn("secret-url", encoded)

    def test_json_escaped_body_cannot_restore_known_credentials(self):
        secret = "SYNTHETIC_FIXTURE_TOKEN"
        for encoded in ("".join("\\u%04x" % ord(c) for c in secret),
                        secret[:5] + "".join("\\u%04x" % ord(c) for c in secret[5:])):
            body = json.dumps({"error": {"code": secret, "message": "failed " + secret}}).replace(secret, encoded)
            facts = rpc_failure({"code": -32603, "message": "request failed body=" + body}, secrets=(secret,))
            restored = json.loads(facts["rpc_message"].partition("body=")[2])
            self.assertNotIn(secret, json.dumps(restored))
            self.assertIn("failed", facts["rpc_message"])

    def test_json_body_preserves_fields_after_sensitive_headers(self):
        body = json.dumps({"headers": {"Authorization": "Bearer synthetic-secret"},
                           "request_id": "correlation-marker", "error": {"message": "cause-marker"}}, indent=2)
        facts = rpc_failure({"code": -32603, "message": "request failed body=" + body})
        self.assertNotIn("synthetic-secret", facts["rpc_message"])
        self.assertIn("correlation-marker", facts["rpc_message"])
        self.assertIn("cause-marker", facts["rpc_message"])
        self.assertFalse(facts["rpc_message_truncated"])


if __name__ == "__main__":
    unittest.main()
