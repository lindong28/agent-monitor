"""Conditional rechecks through the file discovery and archive used by scheduled rollups."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
import unittest
from unittest.mock import patch

from agent_monitor.ingestion.usage_archive import UsageArchive
from agent_monitor.ingestion import usage_gap_cache
from parsers import codex
from tests import test_managed_codex_profiles as fixtures
from tests.test_metric_accounting import meta, count
from tests.test_codex_response_usage import response_rows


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

    def test_old_counter_gap_encodings_recheck_once_without_rescanning_other_sources(self):
        from agent_monitor.ingestion.usage_archive import _file_identity
        good = self.sessions / "good.jsonl"
        good.write_text(self.data([meta("good"), count(20)]))
        pending = self.sessions / "pending.jsonl"
        pending.write_text(self.data([meta("pending", {"thread_id": "missing", "end_byte_offset": 1}), count(20)]))
        paths = []
        for name, recoverable in (("partial", True), ("input", True), ("mixed", False)):
            path = self.sessions / (name + ".jsonl")
            rows = response_rows()
            if not recoverable:
                rows[2]["type"] = "ignored"
            path.write_text(self.data(rows))
            paths.append(path)
        old_parse = codex.parse_file
        def old_reader(path, *args, **kwargs):
            entries = old_parse(path, *args, **kwargs)
            if path in paths and path.stem != "mixed":
                kwargs["source_errors"].append({"path": str(path), "stage": "parse", "error":
                    "line 4: ValueError: inherited subagent history has no measurable counter"})
                entries = [entry for entry in entries if entry.request_id != "token-count:4"]
            return entries
        with patch.object(codex, "parse_file", side_effect=old_reader):
            _, _, before_entries = self.collect()
        before = {entry.dedup_key: entry for entry in before_entries}
        # Simulate the two persisted release formats, with the literal old
        # namespace. No fixture-derived new fingerprint can hide a bad mapping.
        with closing(sqlite3.connect(self.archive)) as conn, conn:
            for path in paths:
                cached, = conn.execute("SELECT signature FROM parsed_files WHERE path=?", (str(path),)).fetchone()
                signature = (json.loads(cached.split(":", 1)[1])[0] if "gaps" in cached
                             else cached.removeprefix("observations-v2:"))
                self.assertEqual(json.loads(signature)[2],
                                 "b48e02001822f2d7a0657dfbbca0596130a821f256d0986c1ad9eaea966491d0")
                errors = [{"path": str(path), "stage": "parse", "error":
                           "line 4: ValueError: inherited subagent history has no measurable counter"}]
                if path.stem == "partial":
                    old = "observations-counter-gap-v1:4:" + json.dumps([signature, _file_identity(path)])
                else:
                    if path.stem == "mixed":
                        errors.append({"path": str(path), "stage": "parse", "error":
                                       "line 1: ValueError: copied fork prefix has no explicit inherited boundary"})
                    old = "observations-input-gaps-v1:" + json.dumps([signature, _file_identity(path), errors])
                conn.execute("UPDATE parsed_files SET signature=? WHERE path=?", (old, str(path)))
        parsed, errors, entries = self.collect()
        self.assertEqual(parsed, ["input.jsonl", "mixed.jsonl", "partial.jsonl"])
        after = {entry.dedup_key: entry for entry in entries}
        self.assertEqual({key: after[key] for key in before}, before)
        added = [entry for key, entry in after.items() if key not in before]
        self.assertEqual(len(added), 2)
        self.assertEqual(sum(e.input_tokens + e.cache_read_tokens + e.output_tokens for e in added), 220)
        self.assertEqual(sum("no measurable counter" in e["error"] for e in errors), 1)
        self.assertEqual(self.collect(), ([], errors, entries))
        paths[2].write_text(self.data(response_rows()))
        parsed, errors, _ = self.collect()
        self.assertEqual(parsed, ["mixed.jsonl"])
        self.assertFalse(any("no measurable counter" in e["error"] for e in errors))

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

    def test_parent_cache_uses_completeness_of_its_own_home(self):
        other = self.root / "other"
        other_sessions = other / "sessions"
        other_archive = other / "archived_sessions"
        other_db = other / "state_5.sqlite"
        own_archive = self.default / "archived_sessions"
        claude_root = self.root / "claude-source"
        other_sessions.mkdir(parents=True)
        other_archive.mkdir()
        own_archive.mkdir()
        claude_root.mkdir()
        (other_sessions / "other.jsonl").write_text(self.data([meta("other"), count(30)]))
        (self.sessions / "child.jsonl").write_text(self.data([
            meta("child", {"thread_id": "missing", "end_byte_offset": 1}), count(1200)]))
        roots = [(self.sessions, self.default / "state_5.sqlite", None),
                 (own_archive, self.default / "state_5.sqlite", None),
                 (other_sessions, other_db, None), (other_archive, other_db, None)]
        with patch("parsers.codex_profiles.sources", return_value=roots), patch(
                "parsers.claude._get_claude_dirs", return_value=[claude_root]):
            self.collect()
            self.assertEqual(self.collect()[0], [])
            walk = os.walk
            for damaged, should_reparse in ((claude_root, False), (other_archive, False), (own_archive, True)):
                def deny_root(path, *, onerror, followlinks):
                    if path == damaged:
                        onerror(PermissionError(13, "fixture root denied", str(path)))
                        return iter(())
                    return walk(path, onerror=onerror, followlinks=followlinks)
                with self.subTest(damaged=damaged), patch("os.walk", side_effect=deny_root):
                    for _ in range(2):
                        parsed, errors, _ = self.collect()
                        self.assertEqual("child.jsonl" in parsed, should_reparse)
                        self.assertTrue(any(e["stage"] == "scan" and e["path"] == str(damaged) for e in errors))
                self.collect()
                self.assertEqual(self.collect()[0], [])
            other_db.write_text("invalid SQLite fixture")
            parsed, errors, _ = self.collect()
            self.assertNotIn("child.jsonl", parsed)
            self.assertTrue(any(e["stage"] == "metadata" and e["path"] == str(other_db) for e in errors))
            other_db.unlink()
            # The other direction also matters: a child in archived_sessions
            # cannot exclude a parent from its own unreadable sessions root.
            (self.sessions / "child.jsonl").rename(own_archive / "child.jsonl")
            self.collect()
            self.sessions.rmdir()
            self.sessions.write_text("invalid root")
            for _ in range(2):
                self.assertIn("child.jsonl", self.collect()[0])
            self.sessions.unlink()
            self.sessions.mkdir()
            (own_archive / "child.jsonl").rename(self.sessions / "child.jsonl")
            self.collect()
            self.assertEqual(self.collect()[0], [])
            def unreliable_registry(errors):
                errors.append({"stage": "account_profile", "path": "unknown", "error": "registry unavailable"})
                return roots
            with patch("parsers.codex_profiles.sources", side_effect=unreliable_registry):
                self.assertIn("child.jsonl", self.collect()[0])
            # An injected scan with no completeness receipt cannot prove the parent absent.
            with patch.object(self.loader, "usage_paths", return_value=[self.sessions / "child.jsonl"]):
                self.assertIn("child.jsonl", self.collect()[0])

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
