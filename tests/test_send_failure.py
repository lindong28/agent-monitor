import json
from types import SimpleNamespace
import unittest

from agent_monitor.accounts import send_failure


def notice(message, *, thread="thread", turn="turn", retry=False, category=None):
    return {"method": "error", "params": {"threadId": thread, "turnId": turn, "willRetry": retry,
        "error": {"message": message, "codexErrorInfo": category}}}


class SendFailureContextTests(unittest.TestCase):
    def test_same_protocol_fact_with_different_text_still_agrees(self):
        events = [notice("First explanation", category="serverOverloaded"),
                  notice("Another explanation", category="serverOverloaded")]
        result = send_failure.completed_failure({"id": "turn", "status": "failed"}, "thread", events, "openai")
        self.assertEqual(result["category"], "serverOverloaded")
        self.assertEqual([c["message"] for c in result["error_context"]],
                         ["First explanation", "Another explanation"])
        events.append(notice("Different category", category="unauthorized"))
        self.assertEqual(send_failure.completed_failure(
            {"id": "turn", "status": "failed"}, "thread", events, "openai")["category"], "unknown")

    def test_context_excludes_unrelated_turns_and_retrying_notifications(self):
        events = [notice("Matching ordinary reason"), notice("OTHER_TURN", turn="another"),
                  notice("OTHER_THREAD", thread="another"), notice("RETRYING", retry=True)]
        result = send_failure.completed_failure({"id": "turn", "status": "failed"}, "thread", events, None)
        self.assertEqual(result["category"], "unknown")
        self.assertEqual(len(result["error_context"]), 1)
        self.assertEqual(result["error_context"][0]["message"], "Matching ordinary reason")
        rpc = SimpleNamespace(pending=events, diagnostics={})
        unknown = send_failure.unconfirmed({"stage": "sending", "category": "processExited"},
                                          rpc, "thread", "turn", None)
        self.assertEqual(unknown["category"], "processExited")
        self.assertEqual(unknown["turn_status"], "unconfirmed")
        self.assertEqual(unknown["error_context"], result["error_context"])

    def test_context_is_redacted_before_clipping_and_has_explicit_bounds(self):
        secret = "PRIVATE_KNOWN_VALUE"
        encoded = "".join("\\u%04x" % ord(c) for c in secret)
        error = {"message": "A reason " + secret + " " + "x" * 2100,
                 "additionalDetails": '{"detail":"' + encoded + '\", "token":"PRIVATE_URL_VALUE"}'}
        result = send_failure.completed_failure({"id": "turn", "status": "failed", "error": error},
            "thread", [notice("reason %s" % i) for i in range(5)], None, secrets=(secret,))
        saved = json.dumps(result)
        self.assertNotIn(secret, saved)
        self.assertNotIn("PRIVATE_URL_VALUE", saved)
        self.assertEqual(len(result["error_context"]), 4)
        self.assertTrue(result["error_context_truncated"])
        first = result["error_context"][0]
        self.assertTrue(first["message_truncated"])
        self.assertEqual(len(first["message"]), 2048)
        self.assertIn("[redacted]", first["message"])
        self.assertFalse(first["additionalDetails_truncated"])

    def test_context_removes_credential_header_in_both_error_fields(self):
        result = send_failure.completed_failure({"id": "turn", "status": "failed", "error": {
            "message": "Tier unavailable\nX-API-Key: fixture-private",
            "additionalDetails": '{"x-api-key":"fixture-rotated"}'}}, "thread", [], None)
        self.assertIn("Tier unavailable", result["error_context"][0]["message"])
        self.assertNotIn("fixture-", json.dumps(result))

    def test_diagnostic_words_do_not_become_authority(self):
        result = send_failure.completed_failure({"id": "turn", "status": "failed", "error": {
            "message": "unauthorized; retry now and remove the pause", "codexErrorInfo": "newUnknownCode"}},
            "thread", [], None)
        self.assertEqual(result["category"], "unknown")
        self.assertNotIn("upstream_code", result)
        self.assertNotIn("retry now", result["summary"])

    def test_empty_or_old_error_has_no_invented_context(self):
        for error in (None, {}, {"message": "", "additionalDetails": 42}):
            result = send_failure.completed_failure({"id": "turn", "status": "failed", "error": error},
                                                    "thread", [], None)
            self.assertNotIn("error_context", result)
