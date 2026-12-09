"""Independent response evidence for otherwise unmeasurable child baselines."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from parsers import codex
from tests.test_codex_forks import event, usage


def response_rows(version="0.174.0"):
    first = usage(100, 80, 10)
    rows = [
        {"type": "session_meta", "payload": {
            "id": "child", "history_mode": "paginated", "thread_source": "subagent",
            "cli_version": version, "subagent_history_start_ordinal": 2,
            "model": "checkpoint-model"}},
        {"type": "turn_context", "payload": {"model": "parent-model"}},
        {"type": "token_usage_record", "payload": {
            "thread_id": "child", "response_id": "response-one", "model": "response-model",
            "usage": first, "thread_token_usage": first, "turn_token_usage": first}},
        event(first, first), event(usage(150, 110, 15), usage(50, 30, 5)),
    ]
    return [dict(row, ordinal=i) for i, row in enumerate(rows)]


class CodexResponseUsageTests(unittest.TestCase):
    def parse(self, rows, malformed=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "child.jsonl"
            lines = [json.dumps(row) for row in rows]
            if malformed:
                lines.insert(1, "{broken")
            path.write_text("\n".join(lines) + "\n")
            errors = []
            entries = codex.parse_file(path, source_errors=errors)
            return entries, errors

    def test_independent_record_restores_first_response_and_preserves_later_delta(self):
        for version in ("0.164.0", "0.166.0", "0.167.0", "0.174.0", "99.0.0"):
            with self.subTest(version=version):
                entries, errors = self.parse(response_rows(version))
                self.assertEqual(errors, [])
                self.assertEqual([(e.input_tokens, e.cache_read_tokens, e.output_tokens) for e in entries],
                                 [(20, 80, 10), (20, 30, 5)])
                self.assertEqual([e.request_id for e in entries], ["token-count:4", "token-count:5"])
                self.assertEqual([e.model for e in entries], ["response-model", "checkpoint-model"])

    def test_absent_model_uses_checkpoint_but_explicit_invalid_model_stays_unknown(self):
        for value in (None, "", 42, "explicit-model"):
            rows = response_rows()
            rows[2]["payload"]["model"] = value
            entries, _ = self.parse(rows)
            self.assertEqual(entries[0].model, value if value == "explicit-model" else "unknown")
        rows = response_rows()
        del rows[2]["payload"]["model"]
        self.assertEqual(self.parse(rows)[0][0].model, "checkpoint-model")

    def test_missing_foreign_inherited_and_contradictory_records_stay_gaps(self):
        mutations = [
            lambda r: r[2].update(type="ignored"),
            lambda r: r[2]["payload"].update(thread_id="parent"),
            lambda r: r[2]["payload"].update(response_id=""),
            lambda r: r[2].update(ordinal=1),
            lambda r: r[2].pop("ordinal"),
            lambda r: r[0]["payload"].update(thread_source="user"),
            lambda r: r[2]["payload"].update(thread_token_usage=usage(200, 80, 10)),
            lambda r: r[3]["payload"]["info"].update(last_token_usage=usage(50, 30, 5)),
            lambda r: r[2]["payload"].update(usage=usage(-1, 0, 10)),
        ]
        for mutate in mutations:
            rows = copy.deepcopy(response_rows())
            mutate(rows)
            entries, errors = self.parse(rows)
            self.assertEqual([e.request_id for e in entries], ["token-count:5"])
            self.assertTrue(any("no measurable counter" in e["error"] for e in errors))
        entries, errors = self.parse(response_rows(), malformed=True)
        self.assertEqual(len(entries), 1)
        self.assertTrue(errors)

    def test_record_never_resets_an_observed_inherited_counter(self):
        rows = response_rows()
        rows[1] = dict(event(usage(90, 70, 9)), ordinal=1)
        entries, errors = self.parse(rows)
        self.assertEqual(errors, [])
        self.assertEqual([(e.input_tokens, e.cache_read_tokens, e.output_tokens) for e in entries],
                         [(0, 0, 0), (0, 10, 1), (20, 30, 5)])

    def test_every_evidence_vector_rejects_float_and_boolean_tokens(self):
        for invalid in (10.0, True):
            for selected in range(4):
                with self.subTest(invalid=repr(invalid), vector=selected):
                    rows = response_rows()
                    valid = usage(100, 80, 1 if invalid is True else 10)
                    vectors = [dict(valid) for _ in range(4)]
                    vectors[selected]["output_tokens"] = invalid
                    rows[2]["payload"]["usage"] = vectors[0]
                    rows[2]["payload"]["thread_token_usage"] = vectors[1]
                    rows[3]["payload"]["info"]["total_token_usage"] = vectors[2]
                    rows[3]["payload"]["info"]["last_token_usage"] = vectors[3]
                    entries, errors = self.parse(rows)
                    self.assertNotIn("token-count:4", [entry.request_id for entry in entries])
                    self.assertTrue(any("no measurable counter" in e["error"] for e in errors))
