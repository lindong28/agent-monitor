"""A frozen cost cannot be repaired by subtracting individual session estimates."""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest import mock
import sqlite3

from agent_monitor.accounting import rollup
from agent_monitor.accounting.usage_projection import PreparedRollup
from agent_monitor.contracts.usage import LoadedEntries, UsageEntry
from agent_monitor.snapshots import exporter, generation
from agent_monitor.views.overview import OverviewView
from tests.artifacts import ArtifactTestCase


def entry(day, model, project, amount, agent="codex"):
    at = datetime.fromisoformat(day + "T12:00:00+08:00")
    return UsageEntry(at, "session", str(amount), str(amount), model, amount, 0, 0, 0,
                      float(amount), project, agent)


class FrozenUsageTests(ArtifactTestCase):
    def setUp(self):
        self.root = self.artifact_directory(prefix="frozen-buckets-")
        self.db = self.root / "rollup.db"
        self.entries = LoadedEntries([
            entry("2026-07-01", "alpha", "one", 100), entry("2026-07-01", "alpha", "two", 200),
            entry("2026-07-01", "beta", "one", 3), entry("2026-07-01", "gamma", "clean", 5),
            entry("2026-07-01", "alpha", "one", 7, "claude-code"),
            entry("2026-07-02", "alpha", "two", 11), entry("2026-07-03", "alpha", "one", 13),
        ])
        self.collect(self.entries, datetime(2026, 7, 3, tzinfo=timezone.utc))
        self.entries.history_authoritative_from = "2026-07-03"
        self.entries.copied_usage_buckets = {
            ("2026-07-01", "codex", "alpha"), ("2026-07-01", "codex", "beta"),
            ("2026-07-03", "codex", "alpha"), ("2026-05-01", "codex", "absent"),
        }
        self.collect(self.entries)

    def collect(self, entries, at=None):
        rollup.run(db_path=self.db, entries_loader=lambda: entries,
                   now=lambda: at or datetime(2026, 8, 4, tzinfo=timezone.utc))

    def export(self):
        bundle = self.root / "export"
        with mock.patch.object(exporter, "exporter_version", return_value="a" * 40):
            manifest = exporter.export_bundle(self.db, bundle, refresh=False, rate_limits={},
                                              source_host_identity="host-v1:" + "1" * 64)
        snapshot = bundle / "snapshot.db"
        exporter.validate_export_manifest(manifest, snapshot)
        self.assertEqual(manifest["metric_totals"]["cost"], 36)
        self.assertEqual(generation.snapshot_stats(snapshot)["metric_totals"]["messages"], 4)
        return snapshot

    def test_export_and_real_groupings_exclude_only_scoped_buckets(self):
        snapshot = self.export()
        for path, physical in ((self.db, 7), (snapshot, 4)):
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM daily_rollup").fetchone()[0], physical)
            result = rollup.query_grouped(["project"], "cost", db_path=path)
            self.assertEqual({r["key"][0]: r["value"] for r in result["rows"]},
                             {"one": 20, "two": 11, "clean": 5})
            self.assertEqual(result["excluded_rollup_dates"], ["2026-07-01"])
            self.assertEqual(result["cost_coverage"], {"known": 4, "unknown": 0})
            first = (date(2026, 7, 1),) * 2
            for filters in ({"projects": ["clean"]}, {"agents": ["claude-code"]}, {"models": ["gamma"]}):
                clean = rollup.query_pivot("day", "none", "cost", db_path=path,
                                           time_range=first, **filters)
                self.assertNotIn("excluded_rollup_dates", clean)
                self.assertTrue(clean["rows"])
            excluded = rollup.query_grouped(["project"], "cost", db_path=path, time_range=first,
                                            agents=["codex"], models=["alpha"])
            self.assertEqual(excluded["rows"], [])
            self.assertEqual(excluded["excluded_rollup_dates"], ["2026-07-01"])
            later = rollup.query_grouped([], "cost", time_range=(date(2026, 7, 2), date(2026, 7, 3)), db_path=path)
            self.assertNotIn("excluded_rollup_dates", later)
            self.assertEqual(later["rows"][0]["value"], 24)

        second = self.root / "healthy.db"
        rollup.run(db_path=second, entries_loader=lambda: [self.entries[0]],
                   now=lambda: datetime(2026, 7, 1, tzinfo=timezone.utc))
        with rollup.use_admitted_generations([SimpleNamespace(host="first", db_path=snapshot),
                                              SimpleNamespace(host="second", db_path=second)]):
            overview = OverviewView.summary(SimpleNamespace(rollups=rollup), None)
            self.assertEqual(overview["cost_usd"], 136)
            self.assertEqual(overview["excluded_rollup_dates"], ["2026-07-01"])
            self.assertEqual(rollup.period_summary(None)["known_cost_usd"], 136)
            kept = rollup.query_grouped(["machine"], "total", machines=["second"])
            self.assertEqual(kept["rows"], [{"key": ["second"], "value": 100}])
            self.assertNotIn("excluded_rollup_dates", kept)

    def test_entirely_excluded_day_has_no_amount_and_partial_day_keeps_other_models(self):
        source = self.root / "three-models.db"
        rows = LoadedEntries([entry("2026-07-14", "alpha", "shared", 100),
                              entry("2026-07-14", "beta", "shared", 3),
                              entry("2026-07-14", "gamma", "other", 5),
                              entry("2026-07-17", "alpha", "shared", 200)])
        rollup.run(db_path=source, entries_loader=lambda: rows,
                   now=lambda: datetime(2026, 7, 17, tzinfo=timezone.utc))
        rows.history_authoritative_from = "2026-09-10"
        rows.copied_usage_buckets = {(day, "codex", "alpha") for day in ("2026-07-14", "2026-07-17")}
        rollup.run(db_path=source, entries_loader=lambda: rows,
                   now=lambda: datetime(2026, 12, 9, tzinfo=timezone.utc))
        with rollup.use_admitted_generations([SimpleNamespace(host="mini", db_path=source)]):
            for day, amount, models in ((14, 8, {"beta": 3, "gamma": 5}), (17, None, {})):
                window = (date(2026, 7, day),) * 2
                info = OverviewView.summary(SimpleNamespace(rollups=rollup), window)
                self.assertEqual((info["cost_usd"], info["tokens"]), (amount, amount))
                self.assertEqual(info["excluded_rollup_dates"], [window[0].isoformat()])
                grouped = rollup.query_grouped(["model"], "cost", time_range=window)
                self.assertEqual({r["key"][0]: r["value"] for r in grouped["rows"]}, models)
                self.assertEqual(grouped["excluded_rollup_dates"], [window[0].isoformat()])

    def test_legacy_only_and_unattributed_buckets_use_the_same_exclusion(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM daily_usage_rollup WHERE date='2026-07-01' AND model='beta'")
            conn.execute("DELETE FROM daily_rollup WHERE date='2026-07-02'")
        self.entries.unattributed_entries = [self.entries.pop(5)]
        self.entries.copied_usage_buckets.add(("2026-07-02", "codex", "alpha"))
        self.collect(self.entries)
        result = rollup.query_grouped([], "cost", db_path=self.db)
        self.assertEqual(result["rows"][0]["value"], 25)
        self.assertEqual(result["excluded_rollup_dates"], ["2026-07-01", "2026-07-02"])
        project = rollup.query_grouped(["project"], "cost", projects=["two"], db_path=self.db)
        self.assertEqual(project["rows"], [])
        self.assertEqual(project["excluded_rollup_dates"], ["2026-07-01"])
        self.assertEqual(rollup.filter_options(db_path=self.db)["project"], ["clean", "one", "two"])

    def test_withdrawn_evidence_cannot_restore_the_frozen_values(self):
        original = LoadedEntries(self.entries, history_authoritative_from="2026-07-03")
        self.collect(original)
        self.entries.copied_usage_buckets.clear()
        self.collect(self.entries)
        snapshot = self.export()
        for path in (self.db, snapshot):
            trusted = rollup.query_grouped(["project"], "cost", db_path=path)
            self.assertEqual(trusted["excluded_rollup_dates"], ["2026-07-01"])
            self.assertEqual(sum(row["value"] for row in trusted["rows"]), 36)
        # A changed total alone cannot prove which physical child rows survived.
        self.entries.history_authoritative_from = "2026-07-01"
        self.entries[:3] = [entry("2026-07-01", "alpha", "one", 2)]
        self.collect(self.entries)
        rebuilt = rollup.query_grouped([], "cost", db_path=self.db)
        self.assertEqual(rebuilt["excluded_rollup_dates"], ["2026-07-01"])
        self.assertEqual(rebuilt["rows"][0]["value"], 36)

    def test_partial_and_full_project_rebuilds_preserve_the_marked_buckets(self):
        self.entries.copied_usage_buckets.clear()
        self.entries.history_authoritative_from = "2026-07-01"
        self.entries.blocked_sources = ["holding-source"]
        self.entries.history_authoritative_projects = {"one", "clean"}
        self.entries[:3] = [entry("2026-07-01", "alpha", "one", 2),
                            entry("2026-07-01", "beta", "one", 4)]
        self.collect(self.entries)
        partial = rollup.query_grouped([], "cost", db_path=self.db)
        self.assertEqual(partial["excluded_rollup_dates"], ["2026-07-01"])
        self.assertEqual(partial["rows"][0]["value"], 36)
        kept = rollup.query_grouped([], "cost", db_path=self.db, models=["gamma"])
        self.assertEqual(kept["rows"][0]["value"], 5)
        self.assertNotIn("excluded_rollup_dates", kept)
        self.entries.blocked_sources.clear()
        self.collect(self.entries)
        rebuilt = rollup.query_grouped([], "cost", db_path=self.db)
        self.assertEqual(rebuilt["excluded_rollup_dates"], ["2026-07-01"])
        self.assertEqual(rebuilt["rows"][0]["value"], 36)

    def test_archived_parent_and_copy_stay_out_through_authority_and_later_replay(self):
        day = "2026-07-20"
        key = (day, "codex", "alpha")
        parent = replace(entry(day, "alpha", "p", 1), session_id="parent", message_id="parent-line")
        child = replace(parent, session_id="child", message_id="child-line")
        clean = entry(day, "beta", "p", 3)
        source = self.root / "copied.db"

        def check(entries, floor, pairs, expected_raw, *, prepared=False):
            batch = LoadedEntries(entries, history_authoritative_from=floor)
            batch.session_usage_copies = pairs
            batch.copied_usage_buckets = {key} if pairs else set()
            if prepared:
                batch = PreparedRollup(rollup._bucket_entries(batch), rollup._bucket_usage_entries(batch),
                                       {"history_authoritative_from": floor,
                                        "copied_usage_buckets": batch.copied_usage_buckets})
            rollup.run(db_path=source, entries_loader=lambda: batch,
                       now=lambda: datetime(2026, 7, 20, tzinfo=timezone.utc))
            with closing(sqlite3.connect(source)) as conn:
                value = conn.execute("SELECT SUM(cost_usd) FROM daily_usage_rollup").fetchone()[0]
                self.assertEqual(value, expected_raw)
            result = rollup.query_grouped(["model"], "cost", db_path=source)
            self.assertEqual([(r["key"], r["value"]) for r in result["rows"]], [(["beta"], 3)])
            self.assertEqual(result["excluded_rollup_dates"], [day])

        pairs = {child.dedup_key: parent.dedup_key}
        check([parent, child, clean], "2026-09-10", pairs, 5)
        check([parent, child, clean], day, pairs, 5, prepared=True)
        check([parent, child, clean], day, {}, 5)
        check([parent, clean], day, {}, 4)
        check([clean], day, {}, 3, prepared=True)
        check([parent, child, clean], day, {}, 5, prepared=True)
