"""Original-host collection and session publication of a retained legacy copy."""
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from uuid import UUID

from agent_monitor.accounting import rollup
from agent_monitor.contracts.usage import UsageEntry
from agent_monitor.ingestion import fork_usage
from agent_monitor.ingestion.usage_archive import UsageArchive
from agent_monitor.snapshots import collected, statistics_snapshot
from agent_monitor.views.sessions import SessionsView
from parsers import codex_fork_evidence
from tests import test_managed_codex_profiles as managed
from tests import test_statistics_snapshot as snapshot_tests

PARENT, CHILD, TURN, OWN = [str(UUID(int=n)) for n in range(1, 5)]
AT = datetime(2026, 7, 20, tzinfo=timezone.utc)
BUCKET = ("2026-07-20", "codex", "test-model")


class ForkSessionUsageTests(unittest.TestCase):
    def setUp(self):
        managed.ManagedCodexTests.setUp(self)
        self.folder = self.default / "sessions"
        self.folder.mkdir(parents=True)
        self.archive = self.root / "usage_archive.sqlite3"
        prices = {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002}
        self.stack.enter_context(patch("agent_monitor.accounting.pricing_fetcher.get_pricing",
                                       return_value={"test-model": prices, "different-model": prices}))
        self.parent = self.rollout(PARENT)
        self.child = self.rollout(CHILD)
        self.original = f"codex:{self.parent.stem}:token-count:3"
        self.copy = f"codex:{self.child.stem}:token-count:3"

    def rollout(self, owner):
        parent = "cli" if owner == PARENT else {"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}}
        header = {"id": owner, "cwd": "project", "source": parent}
        if owner == CHILD:
            header.update(cli_version="0.147.0", history_mode="legacy", thread_source="subagent",
                          parent_thread_id=PARENT, forked_from_id=PARENT)
        def counter(n):
            tokens = {"input_tokens": n, "output_tokens": 1}
            return ("event_msg", {"type": "token_count", "info": {"total_token_usage": tokens, "last_token_usage": tokens}})
        def context(turn):
            return ("turn_context", {"turn_id": turn, "model": "test-model"})
        rows = [("session_meta", header), context(TURN), counter(9)]
        if owner == CHILD:
            rows.extend([context(OWN), ("inter_agent_communication_metadata", {}), counter(15)])
        path = self.folder / f"rollout-test-{owner}.jsonl"
        path.write_text("".join(json.dumps({"timestamp": AT.isoformat(), "type": kind, "payload": payload}) + "\n"
                                for kind, payload in rows))
        return path

    def seed(self, model="test-model"):
        # An older parser charged the inherited physical line to the child.
        retained = UsageEntry(AT, CHILD, self.child.stem, "token-count:3", model, 9, 1, 0, 0, None, "project", "codex")
        UsageArchive(self.archive).collect([self.child], lambda _: [retained], lambda _: "old", [], timezone.utc)

    def test_existing_archive_scheduled_and_manual_exports_and_session_selection(self):
        self.seed()
        loaded = self.loader.load_all_entries()
        self.assertEqual(loaded.session_usage_copies, {self.copy: self.original})
        self.assertEqual(loaded.copied_usage_buckets, {BUCKET})
        original_count = len(loaded)
        self.assertGreaterEqual(original_count, 2)
        derived = fork_usage.session_entries(loaded)
        self.assertEqual(len(derived), original_count - 1)
        self.assertIn(self.original, {e.dedup_key for e in derived})
        old = self.root / "before.db"
        statistics_snapshot.write_snapshot(old, list(loaded), observed_at=AT)
        with patch.object(codex_fork_evidence.CopiedUsageResolver, "pairs", side_effect=AssertionError("warm raw read")):
            compact = self.loader.load_rollup_entries()
            self.assertEqual(compact.copied_usage_buckets, {BUCKET})
            db, scheduled = self.root / "rollup.db", self.root / "scheduled.db"
            rollup.run(db_path=db, entries_loader=lambda: compact)
            collected.write_snapshot(db, scheduled, 120)
            result = statistics_snapshot.read_snapshot(scheduled)
        manual = self.root / "manual.db"
        material = statistics_snapshot.write_snapshot(manual, loaded)
        self.assertEqual(result["usage_entries"], material["usage_entries"])
        self.assertEqual({e.dedup_key for e in material["usage_entries"]}, {e.dedup_key for e in derived})
        statistics_snapshot.ensure_retained(old, scheduled)
        self.assertEqual(len(statistics_snapshot.read_snapshot(scheduled, retained=True)["usage_entries"]), original_count)
        standalone = SessionsView(None, self.loader, mode=Mock(enabled=lambda: False))
        session = standalone.list({"range": ["all"]})[0]
        self.assertAlmostEqual(session["cost_usd"], sum(e.cost_usd for e in derived))
        self.assertEqual(len(standalone.detail(PARENT)["entries"]), len(derived))
        current = snapshot_tests.StatisticsSnapshotTests.imported(self, loaded)
        admitted = statistics_snapshot.read_admitted_usage(current, session_id=PARENT, session_agent="codex")
        self.assertEqual({e.dedup_key for e in admitted}, {e.dedup_key for e in derived})

    def test_cross_model_keeps_detail_and_marks_only_child_bucket(self):
        self.seed("different-model")
        loaded = self.loader.load_all_entries()
        self.assertEqual(loaded.session_usage_copies, {})
        self.assertEqual(loaded.copied_usage_buckets, {(BUCKET[0], BUCKET[1], "different-model")})
        self.assertIn(self.copy, {e.dedup_key for e in fork_usage.session_entries(loaded)})

    def test_incomplete_discovery_rotation_and_contradictory_replacement(self):
        self.seed()
        selected = {self.copy: self.original}
        self.assertEqual(self.loader.load_all_entries().session_usage_copies, selected)
        broken = self.folder / "unrelated.jsonl"
        broken.write_text("broken\n")
        for _ in range(2):
            loaded = self.loader.load_all_entries()
            self.assertEqual(loaded.copied_usage_buckets, {BUCKET})
            self.assertEqual(loaded.session_usage_copies, selected)
        broken.unlink()
        self.assertEqual(self.loader.load_all_entries().copied_usage_buckets, {BUCKET})
        self.parent.unlink()
        self.assertEqual(self.loader.load_all_entries().session_usage_copies, selected)
        replacement = self.rollout(PARENT)
        replacement.write_text(replacement.read_text().replace(TURN, OWN))
        corrected = self.loader.load_all_entries()
        self.assertEqual(corrected.session_usage_copies, {})
        self.assertFalse(corrected.copied_usage_buckets)

    def test_unrelated_bad_header_on_first_collection_and_ambiguous_or_cross_account_owner(self):
        self.seed()
        (self.folder / "unrelated.jsonl").write_text("invalid\n")
        loaded = self.loader.load_all_entries()
        self.assertEqual(loaded.session_usage_copies, {self.copy: self.original})
        with closing(sqlite3.connect(self.archive)) as conn:
            different_owner = {"name": "other", "account_id": "different", "email": "account@example.test"}
            rows = [dict(r, account=different_owner) if r["session_id"] == PARENT else r
                    for r in loaded.session_metadata]
            self.assertEqual(fork_usage.projected(conn, rows), ({}, set()))
        (self.folder / "unrelated.jsonl").unlink()
        second_parent = self.folder / ("duplicate-" + self.parent.name)
        second_parent.write_bytes(self.parent.read_bytes())
        ambiguous = self.loader.load_all_entries()
        self.assertFalse(ambiguous.session_usage_copies)
        self.assertFalse(ambiguous.copied_usage_buckets)

    def test_snapshot_rejects_dangling_or_self_link(self):
        self.seed()
        loaded = self.loader.load_all_entries()
        snap = self.root / "invalid.db"
        for assignment in ("position", "999"):
            statistics_snapshot.write_snapshot(snap, loaded)
            with closing(sqlite3.connect(snap)) as conn, conn:
                conn.execute(f"UPDATE session_usage_copies SET original={assignment}")
            with self.assertRaises(statistics_snapshot.StatisticsSnapshotError):
                statistics_snapshot.read_snapshot(snap, validate_only=True)

    def test_unfinished_parent_append_and_change_during_read_keep_previous_proof(self):
        self.seed()
        selected = {self.copy: self.original}
        def check():
            loaded = self.loader.load_all_entries()
            self.assertEqual(loaded.session_usage_copies, selected)
            self.assertEqual(loaded.copied_usage_buckets, {BUCKET})

        check()
        original = self.parent.read_bytes()
        with self.parent.open("ab") as handle:
            handle.write(b'{"timestamp":')
        check()  # persisted copy still has both of its original charged rows
        self.parent.write_bytes(original)
        resolve = codex_fork_evidence.CopiedUsageResolver.pairs
        def append_after_match(resolver, path, parents):
            result = resolve(resolver, path, parents)
            with self.parent.open("ab") as handle:
                handle.write(b'{"type":"event_msg","payload":{"type":"idle"}}\n')
            return result
        with patch.object(codex_fork_evidence.CopiedUsageResolver, "pairs", new=append_after_match):
            check()
        check()

    def test_explicit_account_conflict_overrides_partial_metadata(self):
        self.seed()
        self.assertEqual(self.loader.load_all_entries().session_usage_copies, {self.copy: self.original})
        registry = self.registry / "session-links"
        registry.mkdir(parents=True)
        link = {"schema_version": 1, "account_names": ["alpha", "beta"],
                "storage_account": "alpha", "last_selected_account": "beta"}
        for owner in (CHILD, PARENT):
            (registry / (owner + ".json")).write_text(json.dumps(link))
        state = self.default / "state_5.sqlite"
        state.write_bytes(b"unreadable SQLite metadata")
        loaded = self.loader.load_all_entries()
        self.assertTrue(loaded.source_errors)
        self.assertFalse(loaded.session_usage_copies)
        self.assertIn(self.copy, {e.dedup_key for e in fork_usage.session_entries(loaded)})
        self.assertEqual(loaded.copied_usage_buckets, {BUCKET})
