"""Synthetic public read paths for native clients, without provider discovery."""
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor.accounting import rollup
from agent_monitor.accounting.session_usage import account_key
from agent_monitor.contracts.usage import LoadedEntries, UsageEntry
from agent_monitor.snapshots import exporter, generation, sync
from agent_monitor.snapshots.machine_config import Machine
from agent_monitor.views.overview import OverviewView
from agent_monitor.views.sessions import SessionsView
from agent_monitor.views import projections

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def identity(agent, sid, *, account=None, created_at=None, title=None):
    return dict(agent_id=agent, session_id=sid, parent_session_id=None, relation="root",
                title=title or agent + " task", created_at=created_at or NOW.isoformat(),
                project="/Users/fixture/work", account=account)


class MultiClientViewsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.accounts = {agent: dict(name="work", account_id="same-id", email="fixture@example.test")
                         for agent in ("grok", "kimi", "agy")}
        metadata = [identity(agent, agent, account=self.accounts.get(agent))
                    for agent in ("grok", "kimi", "agy", "codex", "claude-code")]
        metadata += [identity("agy", "no-usage", account=self.accounts["agy"]),
                     identity("grok", "unknown-account")]
        base = UsageEntry(NOW, "grok", "m", "r", "fixture-unpriced-model", 10, 2, 0, 3,
                          None, "/Users/fixture/work", "grok", usage_quality="observed")
        self.entries = LoadedEntries([
            base, replace(base, message_id="zero", cost_usd=0.0),
            replace(base, message_id="priced", cost_usd=1.5),
            replace(base, session_id="kimi", agent_id="kimi", message_id="kimi", cost_usd=2.0),
            replace(base, session_id="agy", agent_id="agy", message_id="agy", cost_usd=None),
            replace(base, session_id="codex", agent_id="codex", message_id="codex", cost_usd=3.0),
            replace(base, session_id="claude-code", agent_id="claude-code", message_id="claude", cost_usd=4.0),
            replace(base, session_id="unknown-account", message_id="unknown", cost_usd=None),
        ], session_metadata=metadata)
        with mock.patch.object(exporter, "exporter_version", return_value="a" * 40):
            manifest = exporter.export_bundle(self.root / "rollup.db", self.root / "bundle",
                entries_loader=lambda: self.entries, rate_limits={},
                source_host_identity="host-v1:" + "1" * 64,
                generated_at=NOW.isoformat(), rollup_now=lambda: NOW)
        current = sync.install_export_bundle(Machine("fixture", "fixture", False), self.root / "bundle",
            expected_manifest=manifest, root=self.root / "generations", accept_first_use=True)
        current.close()
        self.current = generation.read_current_generation("fixture", root=self.root / "generations")
        self.addCleanup(self.current.close)
        @contextmanager
        def admission():
            yield SimpleNamespace(admitted=[self.current])
        self.view = SessionsView(SimpleNamespace(request=lambda query: None),
            SimpleNamespace(load_all_entries=lambda: self.entries),
            mode=SimpleNamespace(enabled=lambda: True),
            generations=SimpleNamespace(generation_admission_snapshot=admission),
            clock=lambda: NOW + timedelta(hours=1))

    def test_overview_keeps_five_agents_and_unknown_cost(self):
        with rollup.use_admitted_generations([self.current]):
            result = OverviewView(None, None, rollup).summary((date(2026,12,28), date(2026,12,28)))
            trend = rollup.query_pivot("day", "agent", "cost")
        self.assertEqual(result["cost_usd"], 10.5)
        self.assertEqual(result["tokens"], 120)
        self.assertEqual(result["by_agent"], {"grok": 1.5, "kimi": 2.0, "agy": None,
                                            "codex": 3.0, "claude-code": 4.0})
        self.assertEqual(result["cost_coverage"], {"known": 5, "unknown": 3})
        self.assertIsNone(trend["rows"][0]["values"]["agy"])
        direct = projections.daily_cost(self.entries, NOW)[-1]
        self.assertEqual(direct["claude_cost"], 4.0)
        self.assertEqual(direct["by_agent"]["grok"], 1.5)

    def test_explore_account_identity_and_drilldown_match(self):
        key = account_key("grok", self.accounts["grok"])
        self.assertNotEqual(key, account_key("kimi", self.accounts["kimi"]))
        with rollup.use_admitted_generations([self.current]):
            grouped = rollup.query_grouped(["machine", "agent", "account", "project"], "cost", accounts=[key])
            tokens = rollup.query_pivot("model", "account", "total", accounts=[key])
            options = rollup.filter_options()
        self.assertEqual(grouped["totals_provenance"]["basis"], "retained_session_usage")
        self.assertEqual(grouped["rows"], [{"key": ["fixture", "grok", key, "~/work"],
                        "value": 1.5, "cost_coverage": {"known": 2, "unknown": 1}}])
        self.assertEqual(tokens["rows"][0]["values"][key], 45)
        self.assertIn(key, options["account"])
        query = {"range": ["all"], "account": [key], "machine": ["fixture"], "agent": ["grok"], "project": ["~/work"]}
        rows = self.view.list(query)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["cost_usd"], rows[0]["tokens"]), (1.5, 45))
        detail = self.view.detail("grok", "fixture", {**query, "session_agent": ["grok"]})
        self.assertEqual(detail["meta"]["account"], self.accounts["grok"])
        self.assertEqual(len(detail["entries"]), 3)
        diagnostics = self.view.cost_diagnostics(query)
        self.assertEqual(sum(row["entries"] for row in diagnostics["groups"]), 1)
        self.assertEqual(diagnostics["groups"][0]["agent"], "grok")
        self.assertEqual({e["cost_usd"] for e in detail["entries"]}, {None, 0.0, 1.5})
        with rollup.use_admitted_generations([self.current]):
            unknown = rollup.query_grouped(["agent"], "cost", accounts=["unknown"])
            absent = rollup.query_grouped(["account"], "cost", accounts=["missing"])
        self.assertEqual({row["key"][0] for row in unknown["rows"]}, {"codex", "claude-code", "grok"})
        self.assertEqual(absent["rows"], [])
        self.assertEqual(absent["totals_provenance"]["basis"], "retained_session_usage")

    def test_account_aggregation_matches_full_decode_and_skips_other_machines(self):
        from agent_monitor.snapshots import statistics_snapshot as stats

        key = account_key("kimi", self.accounts["kimi"])
        selection = dict(agents=["kimi"], machines=["fixture"], accounts=[key])
        explicit = dict(db_path=self.current.db_path, source_machine="fixture")
        with rollup.use_admitted_generations([self.current]):
            for filters in ({}, selection, {"accounts": ["unknown"]}, {"agents": ["agy", "grok"]},
                            {"models": ["absent"]}, {"projects": ["~/work"]},
                            {"time_range": (NOW.date(), NOW.date())},
                            {"time_range": (NOW.date() + timedelta(days=1), NOW.date() + timedelta(days=1))}):
                for metric in ("cost", "total", "messages"):
                    with self.subTest(filters=filters, metric=metric):
                        def grouped(**source):
                            return rollup.query_grouped(["day", "account", "model"], metric, **filters, **source)

                        self.assertEqual(grouped(), grouped(**explicit))
            with mock.patch.object(stats, "_admitted_connection", side_effect=AssertionError("unselected host")):
                self.assertEqual(rollup.query_grouped(["account"], "total", machines=["another"])["rows"], [])
            with mock.patch.object(stats, "_usage_entry", side_effect=AssertionError("full event decode")):
                self.assertEqual(rollup.query_pivot("agent", "account", "total", **selection)["rows"],
                                 [{"x": "kimi", "values": {key: 15}}])
                self.assertEqual(rollup.query_grouped(["account"], "total", **selection)["rows"],
                                 [{"key": [key], "value": 15}])

    def test_metadata_only_session_is_visible_cached_and_drillable_without_zero(self):
        query = {"range": ["all"], "with_filters": ["1"], "agent": ["agy"]}
        first = self.view.list(query)
        self.assertEqual(first, self.view.list(query))
        row = next(row for row in first["sessions"] if row["session_id"] == "no-usage")
        self.assertEqual(row["account"], self.accounts["agy"])
        self.assertFalse(row["usage_available"])
        for field in ("tokens", "cost_usd", "usage_events", "duration_seconds", "model"):
            self.assertIsNone(row[field], field)
        detail = self.view.detail("no-usage", "fixture", {**query, "session_agent": ["agy"]})
        self.assertEqual(detail["entries"], [])
        self.assertEqual(detail["meta"]["title"], "agy task")
        self.assertIsNone(detail["meta"]["tokens"])
        self.assertNotIn("no-usage", [r["session_id"] for r in self.view.list({"range": ["all"], "model": ["fixture-unpriced-model"]})])
        self.assertNotIn("no-usage", [r["session_id"] for r in self.view.list({"range": ["all"], "cost_status": ["unknown"]})])
        self.assertEqual(self.view.list({"range": ["custom"], "start": ["2026-12-29"], "end": ["2026-12-29"]}), [])

    def test_standalone_uses_same_session_identity_and_no_email_is_required_for_key(self):
        self.assertEqual(account_key("grok", {"name": "work", "account_id": "id"}), '["grok","work","id"]')
        self.view.mode = SimpleNamespace(enabled=lambda: False)
        self.view.machines = SimpleNamespace(load_machine_config=lambda: SimpleNamespace(self_machine=SimpleNamespace(name="local-fixture")))
        rows = self.view.list({"range": ["all"], "agent": ["agy"]})
        self.assertEqual(len(rows), 2)
        detail = self.view.detail("no-usage", query={"range": ["all"], "session_agent": ["agy"]})
        self.assertEqual(detail["meta"]["machine"], "local-fixture")
        self.assertIsNone(detail["meta"]["tokens"])

    def test_frontend_factories(self):
        subprocess.run(["node", str(Path(__file__).with_suffix(".cjs"))], check=True, timeout=15)
