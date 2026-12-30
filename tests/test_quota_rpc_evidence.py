"""RPC diagnostic projection: synthetic input only, no provider discovery."""
import json
import unittest
from agent_monitor import diagnostics
from agent_monitor.quota import codex_quota
from agent_monitor.quota.codex_quota import rpc_failure


class RpcEvidenceTests(unittest.TestCase):
    def test_mixed_windows_follow_duration_and_reset(self):
        from agent_monitor.quota import quota_applicability
        day = {"windowDurationMins": 1440, "usedPercent": 23, "resetsAt": 200}
        for minutes, key in ((300, "five_hour"), (10080, "seven_day")):
            standard = dict(day, windowDurationMins=minutes, usedPercent=0, resetsAt=100)
            for first, second in ((day, standard), (standard, day)):
                row = codex_quota.decode({"accountId": "a", "rateLimits": {
                    "primary": first, "secondary": second}}, "a")
                self.assertEqual(row[key + "_used_pct"], 0)
                self.assertEqual(row["additional_windows"], [dict(minutes=1440, used_pct=23, resets_at=200)])
                self.assertTrue(quota_applicability.current_window(row, 150))
                self.assertFalse(quota_applicability.current_window(row, 200))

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
                                             "secondary": reason,
                                             **({"secondary_minutes": 30, "secondary_valid_usage": False}
                                                if reason == "other_duration" else {})})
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

    def test_structured_errors_drop_entire_sensitive_values_before_serializing(self):
        for key in ("refresh_token", "accessToken", "X-API-Key", "Authorization", "cookie",
                    "prompt", "messages", "input", "output_text", "generatedText"):
            with self.subTest(key=key):
                record = {"error": {"message": "ordinary cause", key: [{"value": "PRIVATE_CONTAINER"}]},
                          "next": "correlation-marker", "count": 3}
                body = json.dumps(record).replace(key, "\\u%04x" % ord(key[0]) + key[1:])
                facts = rpc_failure({"message": "request failed body=" + body,
                                     "data": [record, {"wrapped": json.dumps(record)}]})
                self.assertNotIn("PRIVATE_CONTAINER", json.dumps(facts))
                for field in ("rpc_message", "rpc_data"):
                    self.assertIn("ordinary cause", facts[field])
                    self.assertIn("correlation-marker", facts[field])
                self.assertEqual(json.loads(facts["rpc_message"].partition("body=")[2])["count"], 3)
                self.assertEqual(diagnostics.safe_failure(facts), facts)

    def test_protect_keys_and_escaped_values_in_mixed_payloads(self):
        secret = "SENSITIVE_FIXTURE"
        encoded = json.dumps(secret).replace("S", "\\u0053", 1)
        for body in (json.dumps({"https://example.test/api?token=" + secret: "indexed cause"}),
                     json.dumps({"https://user:" + secret + "@example.test/": "indexed cause"}),
                     json.dumps({"Authorization: Basic " + secret: "indexed cause"}),
                     json.dumps({json.dumps({"prompt": secret}): "indexed cause"}),
                     json.dumps([400, json.dumps({"prompt": secret})]),
                     'password: "value ' + secret,
                     'Authorization: Basic ' + secret):
            with self.subTest(body=body):
                facts = rpc_failure({"message": "reason body=" + body, "data": {"detail": body}})
                self.assertIn("reason", facts["rpc_message"])
                self.assertNotIn(secret, json.dumps(facts))
                self.assertEqual(diagnostics.safe_failure(facts), facts)
        for body in (encoded, "[400, " + encoded + "]", "[null, " + encoded + "]"):
            with self.subTest(body=body):
                facts = rpc_failure({"message": "reason body=  " + body, "data": body}, secrets=(secret,))
                for field in ("rpc_message", "rpc_data"):
                    self.assertIn("[redacted]", facts[field])
                    self.assertNotIn("ENSITIVE_FIXTURE", facts[field])

    def test_projection_is_writable_even_when_the_embedded_escape_is_unpaired(self):
        facts = rpc_failure({"message": r'ordinary cause {"detail":"x\ud800","other":"\ud83d\udca1"}'})
        encoded = json.dumps(facts, ensure_ascii=False).encode("utf-8")
        self.assertIn("ordinary cause", encoded.decode("utf-8"))
        self.assertIn("\U0001f4a1", facts["rpc_message"])

    def test_different_causes_survive_identical_redacted_urls(self):
        for path in ("same", "other"):
            with self.subTest(path=path):
                payload = {"https://example.test/same?token=PRIVATE_FIRST": "first cause",
                           f"https://example.test/{path}?token=PRIVATE_LAST": "second cause"}
                facts = rpc_failure({"message": json.dumps(payload), "data": payload})
                self.assertNotIn("PRIVATE_", json.dumps(facts))
                for field in ("rpc_message", "rpc_data"):
                    self.assertCountEqual(json.loads(facts[field]).values(), ["first cause", "second cause"])
                    self.assertFalse(facts[field + "_truncated"])
                self.assertEqual(diagnostics.safe_failure(facts), facts)

    def test_message_structure_limit_marks_clipping(self):
        payload = "deep"
        for _ in range(36):
            payload = [payload]
        facts = rpc_failure({"message": "explanation " + json.dumps(payload)})
        self.assertIn("explanation", facts["rpc_message"])
        self.assertTrue(facts["rpc_message_truncated"])

    def test_rereading_clipped_json_preserves_the_leading_cause(self):
        record = {"cause": "early diagnosis", "detail": "x" * 3000}
        facts = rpc_failure({"message": "failure body=" + json.dumps(record), "data": record})
        for field in ("rpc_data", "rpc_message"):
            self.assertTrue(facts[field + "_truncated"])
            self.assertIn("early diagnosis", facts[field])
        self.assertEqual(diagnostics.safe_failure(facts), facts)

    def test_old_flattened_container_and_incomplete_json_are_not_returned(self):
        for suffix in ('{"refresh_token": [redacted] "PRIVATE_OLD" ] }',
                       '{"[credential header redacted] "value": "PRIVATE_OLD" } }',
                       'password: [ "PRIVATE_OLD" ]',
                       '{"prompt": ["PRIVATE_OLD",',
                       '{"output_text":"PRIVATE_OLD"}',
                       'Authorization: Bearer {"value":"PRIVATE_OLD"}',
                       'prompt: private PRIVATE_OLD',
                       'X-API-Key: {"value":"PRIVATE_OLD"}'):
            with self.subTest(suffix=suffix):
                failure = diagnostics.safe_failure({"rpc_message": "unusual cause " + suffix,
                                                     "detail": "other cause " + suffix})
                self.assertIn("unusual cause", failure["rpc_message"])
                self.assertIn("other cause", failure["detail"])
                self.assertNotIn("PRIVATE_OLD", json.dumps(failure))
                self.assertEqual(diagnostics.safe_failure(failure), failure)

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
