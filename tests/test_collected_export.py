"""Scheduled export reuses the exact collection that supplied the rollup."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest
from unittest import mock

from agent_monitor.accounting import rollup, usage_projection
from agent_monitor.contracts.usage import UsageEntry
from agent_monitor.ingestion.usage_archive import UsageArchive
from agent_monitor.snapshots import exporter, statistics_snapshot
from tests.artifacts import ArtifactTestCase


class CollectedExportTests(ArtifactTestCase):
    def setUp(self):
        self.root = self.artifact_directory(prefix="collected-export-")
        self.archive = UsageArchive(self.root / "usage_archive.sqlite3")
        self.db = self.root / "rollup.db"
        self.at = datetime.now(timezone.utc) - timedelta(seconds=5)
        self.entry = UsageEntry(self.at, "session", "a", "r", "model", 100, 4, 0, 0,
                                None, "source", "codex")
        self.events = [self.entry, replace(self.entry, message_id="b", project="blocked")]
        self.session = {"agent_id": "codex", "session_id": "session", "relation": "root",
                        "parent_session_id": None, "title": "Test", "created_at": None, "project": "source"}
        self.version = 1
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(exporter, "exporter_version", return_value="a" * 40).start()
        self.scheduled_scan = mock.patch.object(rollup.USAGE_LOADER, "load_rollup_entries",
                                                side_effect=self.collect).start()
        self.fresh_scan = mock.patch.object(rollup, "load_all_entries",
                                           side_effect=lambda: self.collect(True)).start()

    def collect(self, materialize=False):
        errors = [{"stage": "parse", "error": "fixture incomplete"}]
        context = {"projects": {"source": "renamed"}, "blocked_paths": {"blocked"},
                   "metadata": {"blocked_sources": ["blocked"], "history_authoritative_projects": None}}
        prices = {"model": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}}
        loaded, authority = self.archive.collect(
            [self.root / "fixture"], lambda path: self.events, lambda path: str(self.version),
            errors, timezone.utc, now=self.at, session_metadata=[self.session],
            prepare=lambda conn: usage_projection.prepare_usage(
                conn, prices, context, errors, materialize=materialize))
        loaded.history_authoritative_from = authority
        loaded.session_metadata = self.archive.session_metadata
        return loaded

    def export(self, name, **kwargs):
        bundle = self.root / name
        exporter.export_bundle(self.db, bundle, source_host_identity="host-v1:" + "1" * 64,
                               rate_limits={}, **kwargs)
        return statistics_snapshot.read_snapshot(bundle / "snapshot.db")

    def test_scheduled_full_detail_uses_committed_collection_and_its_clock(self):
        expected = self.collect(True)
        rollup.run(db_path=self.db, now=lambda: self.at)
        with mock.patch.object(rollup, "rollup_lock", side_effect=AssertionError("contended collector lock")):
            result = self.export("auto", collection_max_age=120)
        self.assertEqual(result["usage_entries"], list(expected) + expected.unattributed_entries)
        self.assertEqual(result["session_metadata"], [self.session])
        self.assertEqual(result["history_authoritative_from"], expected.history_authoritative_from)
        self.assertEqual(datetime.fromisoformat(result["observed_at"]), self.at)
        self.assertFalse(result["scan_complete"])
        self.assertEqual((result["source_error_count"], result["blocked_source_count"]), (1, 1))
        self.assertEqual(self.scheduled_scan.call_count, 1)
        self.fresh_scan.assert_not_called()

    def test_existing_empty_rollup_initializes_on_first_export(self):
        self.db.touch()
        result = self.export("empty-db", collection_max_age=120)
        self.assertEqual(len(result["usage_entries"]), 2)
        self.assertEqual(self.scheduled_scan.call_count, 1)

    def test_busy_archive_retries_after_the_collector_releases_its_lock(self):
        rollup.run(db_path=self.db)
        with closing(sqlite3.connect(self.archive.path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            acquire = rollup.rollup_lock

            def collection_finished(path):
                writer.rollback()
                return acquire(path)

            with mock.patch.object(rollup, "rollup_lock", side_effect=collection_finished) as waited:
                result = self.export("concurrent-export", collection_max_age=120)
        waited.assert_called_once()
        self.assertEqual(len(result["usage_entries"]), 2)
        self.assertEqual(self.scheduled_scan.call_count, 1)

    def test_archive_commit_without_matching_rollup_recovers_and_manual_export_scans(self):
        rollup.run(db_path=self.db)
        self.events.append(replace(self.entry, message_id="c"))
        self.version += 1
        self.collect()  # Simulate failure before the rollup transaction committed.
        result = self.export("recovered", collection_max_age=120)
        self.assertEqual(len(result["usage_entries"]), 3)
        self.assertEqual(self.scheduled_scan.call_count, 2)
        self.fresh_scan.assert_not_called()
        manual = self.export("manual")
        self.fresh_scan.assert_called_once()
        reused = self.export("after-manual", collection_max_age=120)
        self.assertEqual(manual["observed_at"], reused["observed_at"])
        statistics_snapshot.ensure_retained(self.root / "manual/snapshot.db",
                                            self.root / "after-manual/snapshot.db")

    def test_recent_slow_collection_exports_without_changing_observation_time(self):
        self.at -= timedelta(minutes=5)
        rollup.run(db_path=self.db)
        with mock.patch.object(rollup, "rollup_lock", side_effect=AssertionError("duplicate collection")):
            result = self.export("recent-slow", collection_max_age=120)
        self.assertEqual(datetime.fromisoformat(result["observed_at"]), self.at)
        self.assertFalse(result["scan_complete"])
        self.assertEqual(self.scheduled_scan.call_count, 1)

    def test_expired_observation_recollects_and_writes_from_a_pinned_generation(self):
        self.at -= timedelta(minutes=5)
        rollup.run(db_path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            receipt = json.loads(conn.execute("SELECT value FROM rollup_meta WHERE key='collected_statistics_v1'").fetchone()[0])
            receipt["completed_at"] = self.at.isoformat()
            conn.execute("UPDATE rollup_meta SET value=? WHERE key='collected_statistics_v1'", (json.dumps(receipt),))
        self.at += timedelta(minutes=5)
        original_write = statistics_snapshot._write_encoded_content
        def update_sources(*args, **kwargs):
            self.events.append(replace(self.entry, message_id="later"))
            self.version += 1
            rollup.run(db_path=self.db)
            return original_write(*args, **kwargs)
        with mock.patch.object(statistics_snapshot, "_write_encoded_content", side_effect=update_sources):
            previous = self.export("pinned", collection_max_age=120)
        current = self.export("next", collection_max_age=120)
        self.assertEqual((len(previous["usage_entries"]), len(current["usage_entries"])), (2, 3))
        self.assertEqual(datetime.fromisoformat(previous["observed_at"]), self.at)
        self.assertEqual(self.scheduled_scan.call_count, 3)
        self.fresh_scan.assert_not_called()
