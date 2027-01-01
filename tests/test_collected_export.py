"""Scheduled export reuses the exact collection that supplied the rollup."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest import mock

from agent_monitor.accounting import rollup, usage_projection
from agent_monitor import collection
from agent_monitor.contracts.usage import UsageEntry, complete_usage_observation
from agent_monitor.ingestion.usage_archive import UsageArchive
from agent_monitor.snapshots import exporter, statistics_snapshot
from agent_monitor.snapshots.generation import AdmissionRecord
from agent_monitor.snapshots.machine_config import Machine
from parsers import codex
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
        self.errors = [{"stage": "parse", "error": "fixture incomplete"}]
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(exporter, "exporter_version", return_value="a" * 40).start()
        self.scheduled_scan = mock.patch.object(rollup.USAGE_LOADER, "load_rollup_entries",
                                                side_effect=self.collect).start()
        self.fresh_scan = mock.patch.object(rollup, "load_all_entries",
                                           side_effect=lambda: self.collect(True)).start()

    def collect(self, materialize=False):
        errors = list(self.errors)
        context = {"projects": {"source": "renamed"}, "blocked_paths": {"blocked"},
                   "metadata": {"blocked_sources": ["blocked"], "history_authoritative_projects": None}}
        prices = {"model": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}}
        loaded, authority = self.archive.collect(
            [self.root / "fixture"], lambda path: self.events, lambda path: str(self.version),
            errors, timezone.utc, now=self.at, session_metadata=[] if hasattr(self, "native_scan") else [self.session],
            native_scan=getattr(self, "native_scan", None),
            prepare=lambda conn: usage_projection.prepare_usage(
                conn, prices, context, errors, materialize=materialize))
        loaded.history_authoritative_from = authority
        loaded.session_metadata = self.archive.session_metadata
        loaded.retained_grok_probes = getattr(self.archive, "retained_grok_probes", ())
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

    def test_committed_snapshot_keeps_raw_archive_and_skips_only_proven_empty_checks(self):
        from agent_monitor.ingestion.native_sources import NativeScan
        project = "/private/tmp/am-grok-account-1234/.monitor-read-account"
        self.session.update(agent_id="grok", project=project, title=None)
        rollup.run(db_path=self.db, now=lambda: self.at)
        self.assertEqual(self.export("before", collection_max_age=120)["session_metadata"], [self.session])
        scan = NativeScan()
        scan.empty_grok.add(("session", project))
        self.native_scan = scan
        rollup.run(db_path=self.db, now=lambda: self.at)
        before = self.root / "before" / "snapshot.db"
        filtered = self.root / "filtered" / "snapshot.db"
        self.assertEqual(self.export("filtered", collection_max_age=120)["session_metadata"], [])
        statistics_snapshot.ensure_retained(before, filtered)
        self.assertEqual(statistics_snapshot.read_snapshot(filtered, retained=True)["session_metadata"], [self.session])
        from agent_monitor.snapshots.generation import CurrentGeneration

        def visible(path):
            current = CurrentGeneration("fixture", path, path.parent, {"generation_id": "fixture"},
                                        _lease=mock.Mock(closed=False))
            return statistics_snapshot.read_admitted_usage(current).session_metadata
        self.assertEqual(visible(before), [self.session])
        self.assertEqual(visible(filtered), [])
        self.assertFalse(self.archive.session_metadata)
        # A manual full-detail export must not shrink history either.
        fresh = self.collect(True)
        manual = self.root / "manual.db"
        statistics_snapshot.write_snapshot(manual, fresh, observed_at=self.at)
        statistics_snapshot.ensure_retained(filtered, manual)
        self.assertEqual(visible(manual), [])
        # Unknown or stale hints must not hide even these rows.
        with closing(sqlite3.connect(manual)) as conn, conn:
            conn.execute("UPDATE rollup_meta SET value=? WHERE key=?",
                         (json.dumps({"observed_at": "stale", "ids": ["session"]}), "empty_grok_probes_v1"))
            conn.commit()
            self.assertEqual(visible(manual), [self.session])
            conn.execute("UPDATE rollup_meta SET value='not-json' WHERE key=?", ("empty_grok_probes_v1",))
        self.assertEqual(visible(manual), [self.session])
        fresh.retained_grok_probes = []
        shrunk = self.root / "damaged.db"
        statistics_snapshot.write_snapshot(shrunk, fresh, observed_at=self.at)
        with self.assertRaisesRegex(statistics_snapshot.StatisticsSnapshotError, "session metadata shrank"):
            statistics_snapshot.ensure_retained(manual, shrunk)
        scan.empty_grok.clear()
        rollup.run(db_path=self.db, now=lambda: self.at)
        self.assertEqual(self.export("visible", collection_max_age=120)["session_metadata"], [self.session])
        self.assertEqual(visible(self.root / "visible" / "snapshot.db"), [self.session])

    def test_existing_empty_rollup_initializes_on_first_export(self):
        self.db.touch()
        result = self.export("empty-db", collection_max_age=120)
        self.assertEqual(len(result["usage_entries"]), 2)
        self.assertEqual(self.scheduled_scan.call_count, 1)

    def test_cost_diagnostics_compare_only_matching_days_models_and_attribution(self):
        from contextlib import nullcontext
        from agent_monitor.http_server import create_views
        from agent_monitor.snapshots import generation
        # In Shanghai these events fall on two different dates.
        stamp = datetime(2026, 10, 2, 15, 59, tzinfo=timezone.utc)
        self.events = [
            replace(self.entry, timestamp=stamp, message_id="one", cost_usd=5),
            replace(self.entry, timestamp=stamp, message_id="two", project="blocked", cost_usd=3),
            replace(self.entry, timestamp=stamp, message_id="three", project="blocked", model="other", cost_usd=None),
            replace(self.entry, timestamp=stamp + timedelta(minutes=1), message_id="four", cost_usd=7),
        ]
        self.at = stamp
        self.export("comparisons", rollup_now=lambda: self.at)
        path = self.root / "comparisons" / "snapshot.db"
        current = generation.CurrentGeneration("fixture", path, path.parent, {"generation_id": "one"},
                                               _lease=mock.Mock(closed=False))
        view = create_views().sessions
        with mock.patch.object(view.mode, "enabled", return_value=True), \
             mock.patch.object(view.generations, "generation_admission_snapshot",
                               side_effect=lambda: nullcontext(SimpleNamespace(admitted=[current]))):
            def result(day, **filters):
                query = {"range": ["custom"], "start": [day], "end": [day],
                         **{key: [value] for key, value in filters.items()}}
                return view.cost_diagnostics(query)

            blocked = result("2026-10-02", model="model", machine="fixture")["project_comparisons"][0]
            self.assertEqual((blocked["usage"]["entries"], blocked["projects"]["entries"]), (2, 1))
            self.assertEqual((blocked["usage"]["known_cost_usd"], blocked["projects"]["known_cost_usd"]), (8, 5))
            later = result("2026-10-03")["project_comparisons"][0]
            self.assertEqual(later["usage"], {"entries": 1, "unpriced_entries": 0, "known_cost_usd": 7})
            self.assertEqual(later["usage"], later["projects"])
            unknown = result("2026-10-02", model="other")["project_comparisons"][0]
            self.assertEqual(unknown["usage"], {"entries": 1, "unpriced_entries": 1, "known_cost_usd": None})
            self.assertEqual(unknown["projects"]["entries"], 0)
            self.assertNotIn("project_comparisons", result("2026-10-02", project="renamed"))
            self.assertNotIn("project_comparisons", result("2026-10-02", machine="other"))

    def test_fresh_and_scheduled_exports_only_report_counts_from_original_diagnostics(self):
        self.errors = []
        token = {"type": "event_msg", "ordinal": 2, "timestamp": self.at.isoformat(),
                 "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 40}}}}
        for i, header in enumerate((
            {"subagent_history_start_ordinal": 2},
            {"history_base": {"thread_id": "absent", "end_byte_offset": 10}},
            {"forked_from_id": "absent", "forked_from_ordinal_exclusive": 1},
            {"forked_from_id": "absent"},
        )):
            path = self.root / f"private-diagnostic-marker-{i}.jsonl"
            meta = {"type": "session_meta", "payload": {"id": f"child-{i}", **header}}
            path.write_text(json.dumps(meta) + "\n" + json.dumps(token) + "\n")
            codex.parse_file(path, source_errors=self.errors, history=codex.HistoryResolver([path]))
        earlier = replace(self.entry, agent_id="claude-code", input_tokens=2, output_tokens=9)
        later = replace(earlier, input_tokens=6, output_tokens=3)
        self.assertEqual(complete_usage_observation(earlier, later, self.errors), earlier)
        self.errors.extend([dict(self.errors[0], stage="private-diagnostic-marker"),
                            dict(self.errors[-1], error=self.errors[-1]["error"] + " private-diagnostic-marker")])
        self.errors.extend({"stage": "usage_coverage", "path": "private-diagnostic-marker", "error": detail}
                           for detail in ("Kimi cache reads were not reported", "Grok session has no persisted usage",
                                          "agy text transcript does not cover all response usage",
                                          "Kimi indexed session has no readable wire history"))
        self.errors.append({"stage": "account_attribution", "category": "inventory", "agent_id": "grok",
                            "error": "private-diagnostic-marker"})
        expected = {"child_counter_baseline": 1, "unresolved_ancestor": 2, "missing_fork_cutoff": 1,
                    "conflicting_usage": 1, "other": 2, "grok_usage": 1, "agy_usage": 1,
                    "kimi_cache": 1, "kimi_steps": 1, "grok_profile": 1}
        rollup.run(db_path=self.db)
        for name, kwargs in (("scheduled", {"collection_max_age": 120}), ("manual", {})):
            with self.subTest(name=name):
                detail = self.export(name, **kwargs)
                self.assertEqual(detail["source_error_count"], 12)
                self.assertEqual(detail["source_error_counts"], expected)
                self.assertEqual(detail["blocked_source_count"], 1)
                self.assertEqual([row.input_tokens for row in detail["usage_entries"]], [100, 100])
                path = self.root / name / "snapshot.db"
                self.assertEqual(statistics_snapshot.read_metadata(path)["source_error_counts"], expected)
                self.assertNotIn(b"private-diagnostic-marker", path.read_bytes())
        machine = Machine("fixture", "fixture", True)
        current = SimpleNamespace(host=machine.name, db_path=path, meta={"published_at": self.at.isoformat()})
        admission = SimpleNamespace(admitted=[current], records=[AdmissionRecord(machine, True, False, current=current)],
                                    config=SimpleNamespace(machines=[machine]))
        coordinator = collection.CollectionCoordinator(mock.Mock(), mock.Mock(), "fixture")
        for enabled in (False, True):
            with self.subTest(hub=enabled), mock.patch.object(collection.hub, "enabled", return_value=enabled):
                row = coordinator.status(admission=admission)["machines"][0]
                self.assertEqual(row["statistics"]["source_error_counts"], expected)
                self.assertFalse(row["statistics"]["scan_complete"])
        self.assertEqual(self.scheduled_scan.call_count, 1)
        self.assertEqual(self.fresh_scan.call_count, 1)

    def test_recent_old_collection_without_classification_waits_for_the_next_observation(self):
        rollup.run(db_path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            row = conn.execute("SELECT value FROM rollup_meta WHERE key='collected_statistics_v1'").fetchone()
            receipt = json.loads(row[0])
            del receipt["source_error_counts"]
            conn.execute("UPDATE rollup_meta SET value=? WHERE key='collected_statistics_v1'", (json.dumps(receipt),))
        result = self.export("legacy-receipt", collection_max_age=120)
        self.assertEqual(result["source_error_count"], 1)
        self.assertIsNone(result["source_error_counts"])
        self.assertEqual(self.scheduled_scan.call_count, 1)
        self.errors = []
        self.at += timedelta(seconds=1)
        rollup.run(db_path=self.db)
        current = self.export("new-receipt", collection_max_age=120)
        self.assertEqual(current["source_error_counts"], {})
        self.assertEqual(current["source_error_count"], 0)
        self.assertEqual(current["usage_entries"], result["usage_entries"])
        self.fresh_scan.assert_not_called()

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
