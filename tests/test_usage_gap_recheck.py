"""Conditional rechecks through the file discovery and archive used by scheduled rollups."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from agent_monitor.ingestion.usage_archive import UsageArchive
from agent_monitor.ingestion import usage_gap_cache
from parsers import codex
from tests import test_managed_codex_profiles as fixtures
from tests.test_metric_accounting import meta, count


class UsageGapRecheckTests(unittest.TestCase):
    def setUp(self):
        fixtures.ManagedCodexTests.setUp(self)  # Includes an exercised guard against real provider roots.
        self.sessions = self.default / "sessions"
        self.sessions.mkdir(parents=True)
        self.archive = self.root / "archive.sqlite3"

    @staticmethod
    def data(rows):
        return "".join(json.dumps(row) + "\n" for row in rows)

    def collect(self):
        errors = []
        with patch.object(self.loader, "parse_usage_file", wraps=self.loader.parse_usage_file) as parse:
            entries, _ = self.loader.load_archived_entries(UsageArchive(self.archive), errors, False, False)
        return sorted(call.args[0].name for call in parse.call_args_list), errors, entries

    def test_missing_ambiguous_replaced_and_unique_parent_then_warm(self):
        archive_dir = self.default / "archived_sessions"
        archive_dir.mkdir()
        parent = self.sessions / "original.jsonl"
        copy = archive_dir / "copy.jsonl"
        parent_data = self.data([meta("parent"), count(1000)])
        child = self.sessions / "child.jsonl"
        child.write_text(self.data([meta("child", {"thread_id": "parent", "end_byte_offset": len(parent_data)}),
                                    count(1200), count(1500)]))
        self.assertEqual(self.collect()[0], ["child.jsonl"])
        parsed, missing, snapshots = self.collect()
        self.assertEqual(parsed, [])
        self.assertEqual([e.input_tokens for e in snapshots], [150])
        self.assertIn("parent missing or ambiguous", missing[0]["error"])
        parent.write_text(parent_data)
        copy.write_text(parent_data)
        self.assertIn("child.jsonl", self.collect()[0])
        self.assertEqual(self.collect()[:2], ([], missing))
        replacement = archive_dir / "replacement"
        replacement.write_text(parent_data)
        os.replace(replacement, copy)
        self.assertIn("child.jsonl", self.collect()[0])
        self.assertEqual(self.collect()[:2], ([], missing))
        copy.unlink()
        parsed, errors, snapshots = self.collect()
        self.assertEqual((parsed, errors), (["child.jsonl"], []))
        self.assertEqual(sorted(e.input_tokens for e in snapshots if e.session_id == "child"), [100, 150])
        self.assertEqual(self.collect()[:2], ([], []))

    def test_transient_unreadable_candidate_does_not_silence_child(self):
        parent = self.sessions / "parent.jsonl"
        child = self.sessions / "child.jsonl"
        data = self.data([meta("p"), count(1000)])
        child.write_text(self.data([meta("c", {"thread_id": "p", "end_byte_offset": len(data)}), count(1200)]))
        self.collect()
        self.assertEqual(self.collect()[0], [])
        parent.write_text(data)
        original = Path.open
        def fail_one(path, *args, **kwargs):
            if path == parent:
                raise PermissionError("inaccessible fixture source")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", fail_one):
            for _ in range(2):
                self.assertIn("child.jsonl", self.collect()[0])
        self.assertIn("child.jsonl", self.collect()[0])
        self.assertEqual(self.collect()[:2], ([], []))

    def test_stable_local_fork_and_claude_conflicts_preserve_evidence(self):
        source = self.sessions / "copied.jsonl"
        header = meta("child")
        header["payload"]["forked_from_id"] = "parent"
        source.write_text(self.data([header, count(100), count(200)]))
        claude_dir = self.root / "claude-projects"
        claude_dir.mkdir()
        transcript = claude_dir / "claude.jsonl"
        row = {"type": "assistant", "timestamp": "2026-10-09T12:00:00Z", "sessionId": "s", "requestId": "r",
               "message": {"id": "m", "model": "claude", "usage": {"input_tokens": 2, "output_tokens": 10}}}
        conflicting = json.loads(json.dumps(row))
        conflicting["message"]["usage"] = {"input_tokens": 12, "output_tokens": 1}
        transcript.write_text(self.data([row, conflicting]))
        with patch("parsers.claude._get_claude_dirs", return_value=[claude_dir]):
            paths, errors, rows = self.collect()
            self.assertEqual(paths, ["claude.jsonl", "copied.jsonl"])
            self.assertEqual(len(errors), 2)
            self.assertEqual(self.collect(), ([], errors, rows))
            transcript.write_text(self.data([row]))
            source.write_text(self.data([meta("child"), count(100), count(200)]))
            paths, resolved, current = self.collect()
            self.assertEqual(paths, ["claude.jsonl", "copied.jsonl"])
            self.assertEqual(resolved, [])
            self.assertEqual([e for e in current if e.agent_id == "claude-code"], rows)
            self.assertEqual(self.collect(), ([], [], current))

    def test_future_reader_byte_change_is_not_compatible(self):
        unchanged = self.loader.parser_fingerprint()
        reader = self.root / "codex.py"
        original = Path(codex.__file__).read_bytes()
        reader.write_bytes(original + b"\n")
        with patch.object(codex, "__file__", str(reader)):
            changed = self.loader.parser_fingerprint()
        self.assertNotEqual(changed, unchanged)
        self.assertEqual(usage_gap_cache.compatible_fingerprint(changed), changed)
        self.assertNotEqual(usage_gap_cache.compatible_fingerprint(unchanged), changed)
