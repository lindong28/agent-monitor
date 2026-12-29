from agent_monitor.views import time_ranges
from agent_monitor.views import projections
from component_fixtures import reset_collection
import contextlib
import dataclasses
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor import http_server as server
from parsers import RateLimits, UsageEntry


_ACCOUNT_MEMORY_TEMP = None
_ACCOUNT_MEMORY_PATCHER = None


def setUpModule():
    global _ACCOUNT_MEMORY_TEMP, _ACCOUNT_MEMORY_PATCHER
    _ACCOUNT_MEMORY_TEMP = tempfile.TemporaryDirectory()
    memory_path = Path(_ACCOUNT_MEMORY_TEMP.name) / "agent_monitor.account_memory.json"
    _ACCOUNT_MEMORY_PATCHER = mock.patch("agent_monitor.http_server.ACCOUNT_MEMORY.path", memory_path)
    _ACCOUNT_MEMORY_PATCHER.start()


def tearDownModule():
    _ACCOUNT_MEMORY_PATCHER.stop()
    _ACCOUNT_MEMORY_TEMP.cleanup()


class OverviewApiShapeTests(unittest.TestCase):
    def setUp(self):
        server.ACCOUNT_MEMORY.path.unlink(missing_ok=True)
        self.real_rate_limits = server.QUOTA_VIEW.rate_limits
        self.sync_trigger_patcher = mock.patch("agent_monitor.http_server.COLLECTION.request")
        self.sync_trigger = self.sync_trigger_patcher.start()
        self.addCleanup(self.sync_trigger_patcher.stop)
        self.sync_status_patcher = mock.patch(
            "agent_monitor.http_server.COLLECTION.status",
            return_value={
                "coverage": {"admitted": 0, "declared": 0},
                "all_machines": [],
                "machines": [],
                "syncing": False,
                "terminal": True,
            },
        )
        self.sync_status_patcher.start()
        self.addCleanup(self.sync_status_patcher.stop)
        self.rate_limits_patcher = mock.patch(
            "agent_monitor.http_server.QUOTA_VIEW.rate_limits",
            return_value={
                "claude": {"accounts": [], "unavailable_reason": None},
                "codex": {"accounts": [], "unavailable_reason": None},
            },
        )
        self.rate_limits_patcher.start()
        self.addCleanup(self.rate_limits_patcher.stop)
        empty_admission = SimpleNamespace(
            admitted=(),
            records=(),
            config=SimpleNamespace(machines=()),
        )
        self.admission_patcher = mock.patch(
            "agent_monitor.http_server.generation.generation_admission_snapshot",
            return_value=contextlib.nullcontext(empty_admission),
        )
        self.admission_patcher.start()
        self.addCleanup(self.admission_patcher.stop)

    def test_observed_route_uses_the_admitted_snapshot_without_collection_or_memory_writes(self):
        views = server.create_views()
        with mock.patch.object(server.QUOTA_VIEW.memory, "upsert_epoch", side_effect=AssertionError), \
                mock.patch.object(server.QUOTA_VIEW, "remember", side_effect=AssertionError):
            result = server.create_routes(views)["/api/overview/observed"]({"sync": ["1"]})
        self.sync_trigger.assert_not_called()
        self.assertFalse(server.ACCOUNT_MEMORY.path.exists())
        self.assertIn("codex", result["rate_limits"])
        self.assertIn("claude", result["rate_limits"])
        self.assertIn("tokens_over_time", result)

    def test_quota_view_does_not_repeat_aggregation_or_schedule_a_refresh(self):
        routes = server.create_routes(server.create_views())
        with mock.patch.object(server.rollup, "query_pivot", side_effect=AssertionError("duplicate statistics")), \
                mock.patch.object(server.QUOTA_VIEW.memory, "upsert_epoch", side_effect=AssertionError):
            for path in ("/api/overview", "/api/overview/observed"):
                result = routes[path]({"scope": ["quota"], "sync": ["1"]})
                self.assertEqual(set(result), {"sync", "rate_limits"})
                self.assertIn("codex", result["rate_limits"])
        self.sync_trigger.assert_not_called()
        self.assertEqual(server.QUOTA_VIEW.rate_limits.call_count, 1)

    def test_rate_limits_are_grouped_by_account_under_each_provider(self):
        claude_limits = RateLimits(
            five_hour_pct=12.5,
            five_hour_resets_at=1779247200,
            seven_day_pct=34,
            seven_day_resets_at=1779580800,
            updated_at="2026-05-19T22:41:23+00:00",
        )
        codex_limits = RateLimits(
            five_hour_pct=0.0,
            five_hour_resets_at=1779248487,
            seven_day_pct=40.0,
            seven_day_resets_at=1779835287,
            updated_at="2026-05-19T22:42:00+00:00",
        )

        payload = self.overview_with(claude_limits, codex_limits, account="acct-1")

        # This fixture predates active refresh metadata; retain that visible
        # limitation while asserting the account grouping shape below.
        for provider in ("claude", "codex"):
            errors = payload["rate_limits"][provider].pop("refresh_errors")
            self.assertEqual([item["machine"] for item in errors], ["node-b"])
            self.assertIn("无法确认", errors[0]["reason"])

        for provider in ("claude", "codex"):
            block = payload["rate_limits"][provider]
            self.assertEqual(block["signed_out_machines"], [])
            self.assertIsNone(block["unavailable_reason"])
            self.assertEqual(len(block["accounts"]), 1)
            account = block["accounts"][0]
            self.assertEqual(account["account_id"], "acct-1")
            self.assertEqual(account["account_label"], "acct-1@example.com")
            self.assertEqual(account["machines"], ["node-b"])
            self.assertEqual(account["reading_from"], "node-b")
            self.assertEqual(account["presence"], "in_use")
            self.assertIsNone(account["quota_observation"])
        claude = payload["rate_limits"]["claude"]["accounts"][0]
        self.assertEqual(claude["quota_status"], "unverified")
        self.assertIsNone(claude["updated_at"])
        self.assertIsNone(claude["seven_day_used_pct"])
        self.assertEqual(claude["last_observation"]["seven_day_used_pct"], 34)
        codex = payload["rate_limits"]["codex"]["accounts"][0]
        self.assertIsNone(codex["seven_day_used_pct"])
        self.assertIsNone(codex["updated_at"])
        self.assertEqual(codex["last_observation"]["seven_day_used_pct"], 40)
        self.assertEqual(codex["last_observation"]["recorded_at"], "2026-05-19T22:42:00+00:00")

    def test_a_reading_with_no_account_is_not_adopted_by_a_named_one(self):
        """Unknown is a state to show, not a group to join. Here the exporter
        is current and signed out, which the row must say — rather than
        telling the reader to update a machine that is already current."""
        limits = RateLimits(1, 2, 3, 4, updated_at="2026-05-19T22:42:00Z")

        payload = self.overview_with(limits, limits, account=None)

        for provider in ("claude", "codex"):
            entry = payload["rate_limits"][provider]["accounts"][0]
            self.assertEqual(entry["account_state"], "signed_out")
            self.assertEqual(entry["presence"], "in_use")
            self.assertIsNone(entry["account_id"])
            self.assertIsNone(entry["account_label"])
            self.assertEqual(entry["machines"], ["node-b"])

    def test_a_block_from_an_older_exporter_has_no_credential_plan_to_compare(self):
        """Machines upgrade one at a time, so blocks without the field arrive.

        The entry must still carry the key, holding null — "nothing to compare
        against" is a state the page has to keep apart from "compared and
        equal", and a missing key would collapse it into whatever the reader's
        code treats as a default.
        """
        limits = RateLimits(1, 2, 3, 4, updated_at="2026-08-22T00:58:29Z")
        blocks = {
            "codex": dataclasses.asdict(limits)
            | {
                "account_id": "acct-1",
                "account_label": "a@b.c",
                "account_plan": "prolite",
            }
        }
        blocks["codex"].pop("plan", None)
        admission = SimpleNamespace(
            admitted=(SimpleNamespace(host="node-b", meta={"rate_limits": blocks}),),
        )

        with mock.patch(
            "agent_monitor.http_server.generation.generation_admission_snapshot",
            return_value=contextlib.nullcontext(admission),
        ):
            entry = self.real_rate_limits()["codex"]["accounts"][0]

        self.assertIn("reading_plan", entry)
        self.assertIn("credential_plan", entry)
        self.assertIsNone(entry["reading_plan"])
        self.assertIsNone(entry["credential_plan"])
        self.assertIsNone(entry["account_plan"])
        self.assertEqual(entry["last_observation"]["account_plan"], "prolite")

    def test_a_block_claiming_a_plan_neither_source_reported_does_not_survive(self):
        """The wire's derived plan is one writer's word, and not this one's.

        Every machine runs its own exporter at its own version and nothing
        between them checks that a published `account_plan` agrees with the two
        facts beside it. Taking it on trust would let a row display a plan
        neither source ever reported — and that value does not stop at the
        screen, it is what the account memory persists, from a file that cannot
        be rebuilt. Recomputing here makes the contradiction unrepresentable.
        """
        limits = RateLimits(1, 2, 3, 4, updated_at="2026-08-22T00:58:29Z")
        block = dataclasses.asdict(limits)
        block.pop("plan", None)
        block |= {
            "quota_observation": {"source": "active_query", "observed_at": limits.updated_at},
            "account_id": "acct-1",
            "account_label": "a@b.c",
            "account_plan": "team",  # agrees with neither source below
            "reading_plan": "pro",
            "credential_plan": "prolite",
        }
        admission = SimpleNamespace(
            admitted=(
                SimpleNamespace(host="node-b", meta={"rate_limits": {"codex": block}}),
            ),
        )

        with mock.patch(
            "agent_monitor.http_server.generation.generation_admission_snapshot",
            return_value=contextlib.nullcontext(admission),
        ):
            entry = self.real_rate_limits()["codex"]["accounts"][0]

        self.assertEqual(entry["account_plan"], "pro")
        self.assertEqual(entry["reading_plan"], "pro")
        self.assertEqual(entry["credential_plan"], "prolite")

    def test_a_current_block_that_read_no_plan_does_not_fall_back(self):
        """Both keys present and both null is not the same as neither key.

        A current exporter that could read no plan from either source says so
        by publishing two nulls. Falling back on falsiness would treat that as
        "old exporter" and hand the row the stale `account_plan` beside them —
        the exact value recomputation exists to distrust. The keys, not their
        contents, are what says which kind of producer wrote this.
        """
        limits = RateLimits(1, 2, 3, 4, updated_at="2026-08-22T00:58:29Z")
        block = dataclasses.asdict(limits)
        block.pop("plan", None)
        block |= {
            "account_id": "acct-1",
            "account_label": "a@b.c",
            "account_plan": "team",
            "reading_plan": None,
            "credential_plan": None,
        }
        admission = SimpleNamespace(
            admitted=(
                SimpleNamespace(host="node-b", meta={"rate_limits": {"codex": block}}),
            ),
        )

        with mock.patch(
            "agent_monitor.http_server.generation.generation_admission_snapshot",
            return_value=contextlib.nullcontext(admission),
        ):
            entry = self.real_rate_limits()["codex"]["accounts"][0]

        self.assertIsNone(entry["account_plan"])
        self.assertIsNone(entry["reading_plan"])
        self.assertIsNone(entry["credential_plan"])
        self.assertEqual(entry["plan_verification"], "unverified")

    def test_missing_rate_limits_are_null_not_zero(self):
        cases = [
            (None, None),
            (None, RateLimits(1, 2, 3, 4, updated_at="2026-05-19T22:42:00Z")),
            (RateLimits(5, 6, 7, 8, updated_at="2026-05-19T22:41:00Z"), None),
        ]

        for claude_limits, codex_limits in cases:
            with self.subTest(claude=claude_limits, codex=codex_limits):
                server.ACCOUNT_MEMORY.path.unlink(missing_ok=True)
                payload = self.overview_with(claude_limits, codex_limits)

                if claude_limits is None:
                    self.assert_missing_block(payload["rate_limits"]["claude"])
                else:
                    accounts = payload["rate_limits"]["claude"]["accounts"]
                    self.assertIsNone(accounts[0]["five_hour_used_pct"])
                    self.assertEqual(accounts[0]["last_observation"]["five_hour_used_pct"], 5)

                if codex_limits is None:
                    self.assert_missing_block(payload["rate_limits"]["codex"])
                else:
                    accounts = payload["rate_limits"]["codex"]["accounts"]
                    self.assertIsNone(accounts[0]["five_hour_used_pct"])
                    self.assertEqual(accounts[0]["last_observation"]["five_hour_used_pct"], 1)

    def test_pivot_endpoint_uses_rollup_not_live_entries(self):
        expected = {"columns": ["value"], "rows": [{"x": "2026-06", "values": {"value": 1.0}}]}
        with (
            mock.patch("agent_monitor.http_server.ingestion.load_all_entries", side_effect=AssertionError("pivot should not use live entries")),
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value=expected) as query_pivot,
        ):
            payload = server.pivot_endpoint({"range": ["2y"], "x": ["month"], "group": ["project"], "metric": ["cost"]})

        self.assertIs(payload, expected)
        query_pivot.assert_called_once()
        self.assertEqual(query_pivot.call_args.args[:3], ("month", "project", "cost"))

    def test_sessions_endpoint_still_uses_live_entries(self):
        entry = UsageEntry(
            timestamp=datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
            session_id="s1",
            message_id="m1",
            request_id="r1",
            model="gpt-5",
            input_tokens=10,
            output_tokens=2,
            cache_creation_tokens=0,
            cache_read_tokens=0,
            cost_usd=1.0,
            project="repo-a",
            agent_id="codex",
        )

        with (
            mock.patch("agent_monitor.http_server.ingestion.load_all_entries", return_value=[entry]) as load_all_entries,
            mock.patch("agent_monitor.http_server.rollup.query_pivot", side_effect=AssertionError("sessions must stay live")),
        ):
            payload = server.create_views().sessions.list({"range": ["all"]})

        load_all_entries.assert_called_once()
        self.assertEqual(payload[0]["session_id"], "s1")
        self.assertEqual(payload[0]["cost_usd"], 1.0)
        self.assertEqual(payload[0]["usage_events"], 1)
        self.assertNotIn("messages", payload[0])

    def test_session_json_names_usage_event_counts_at_the_schema_boundary(self):
        entry = UsageEntry(
            timestamp=datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
            session_id="s1",
            message_id="m1",
            request_id="r1",
            model="gpt-5",
            input_tokens=10,
            output_tokens=2,
            cache_creation_tokens=0,
            cache_read_tokens=0,
            cost_usd=1.0,
            project="repo-a",
            agent_id="codex",
        )

        payload = projections.entry_json(entry)

        self.assertEqual(payload["usage_event_count"], 1)
        self.assertNotIn("message_count", payload)

    def test_session_stats_marks_glm_5_estimated_costs(self):
        entry = UsageEntry(
            timestamp=datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc),
            session_id="s1",
            message_id="m1",
            request_id="r1",
            model="glm-5.2[1m]",
            input_tokens=10,
            output_tokens=2,
            cache_creation_tokens=0,
            cache_read_tokens=0,
            cost_usd=0.01,
            project="repo-a",
            agent_id="claude-code",
        )

        self.assertTrue(projections.session_stats([entry])["estimated"])

    def test_overview_today_and_week_kpis_use_rollup_not_live_entries(self):
        with (
            mock.patch(
                "agent_monitor.http_server.ingestion.load_all_entries",
                side_effect=AssertionError("overview must not use live entries"),
            ),
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value={"columns": [], "rows": []}) as query_pivot,
        ):
            payload = server.create_views().overview.read({})

        self.assertGreaterEqual(query_pivot.call_count, 8)
        self.assertIsNone(payload["today"]["cost_usd"])
        self.assertEqual(payload["today"]["tokens"], 0)
        self.assertIsNone(payload["week"]["cost_usd"])
        self.assertEqual(payload["week"]["tokens"], 0)

    def test_overview_week_includes_monday_window_metadata(self):
        before = datetime.now().astimezone()
        with (
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value={"columns": [], "rows": []}),
        ):
            payload = server.create_views().overview.read({})
        after = datetime.now().astimezone()

        start = datetime.fromisoformat(payload["week"]["window"]["start"])
        end = datetime.fromisoformat(payload["week"]["window"]["end"])
        self.assertEqual(start, time_ranges.start_of_week(before))
        self.assertGreaterEqual(end, before)
        self.assertLessEqual(end, after)

    def test_overview_force_query_routes_to_background_sync(self):
        with mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value={"columns": [], "rows": []}):
            server.create_views().overview.read({"force": ["1"]})

        self.sync_trigger.assert_called_once_with({"force": ["1"]})

    def test_pivot_endpoint_routes_sync_before_query(self):
        expected = {"columns": ["value"], "rows": []}
        with (
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value=expected) as query_pivot,
        ):
            payload = server.pivot_endpoint({"range": ["30d"]})

        self.assertIs(payload, expected)
        self.sync_trigger.assert_called_once_with({"range": ["30d"]})
        query_pivot.assert_called_once()

    def test_pivot_filters_endpoint_reads_rollup_options_for_selected_range(self):
        expected = {
            "agent": ["codex"],
            "project": ["repo-a"],
            "model": ["gpt-5"],
        }
        with (
            mock.patch("agent_monitor.http_server.rollup.filter_options", return_value=expected) as filter_options,
        ):
            payload = server.pivot_filters_endpoint({"range": ["2y"]})

        self.assertIs(payload, expected)
        filter_options.assert_called_once()
        self.assertIsNotNone(filter_options.call_args.kwargs["time_range"])

    def test_background_sync_spawns_daemon_thread(self):
        self.sync_trigger_patcher.stop()
        reset_collection()
        with mock.patch("agent_monitor.http_server.threading.Thread") as thread:
            created = thread.return_value
            server.COLLECTION.request({"force": ["1"]})

        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs["daemon"])
        created.start.assert_called_once()
        reset_collection()

    def test_overview_history_gap_is_not_a_viewer_local_claim(self):
        with (
            mock.patch("agent_monitor.http_server.rollup.history_gap", side_effect=AssertionError("must not read local history gap")),
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value={"columns": [], "rows": []}),
        ):
            payload = server.create_views().overview.read({})

        self.assertIsNone(payload["history_gap"])

    def test_range_window_accepts_long_history_presets(self):
        now = datetime(2026, 6, 13, 17, 30, tzinfo=timezone(timedelta(hours=-7)))

        for value, expected_days in (("6m", 180), ("1y", 365), ("2y", 730)):
            start, end = time_ranges.range_window(value, now)
            self.assertEqual(end, now)
            self.assertEqual(start.tzinfo, server.rollup.BUCKET_TIMEZONE)
            self.assertEqual(
                (now.astimezone(server.rollup.BUCKET_TIMEZONE).date() - start.date()).days + 1,
                expected_days,
            )
        self.assertIsNone(time_ranges.range_window("all", now))

    def test_raw_range_today_week_and_month_use_shanghai_calendar_boundaries(self):
        now = datetime(2026, 6, 13, 17, 30, tzinfo=timezone(timedelta(hours=-7)))

        range_start, range_end = time_ranges.range_window("7d", now)

        self.assertEqual(range_start.isoformat(), "2026-06-08T00:00:00+08:00")
        self.assertEqual(range_end, now)
        self.assertEqual(time_ranges.start_of_day(now).isoformat(), "2026-06-14T00:00:00+08:00")
        self.assertEqual(time_ranges.start_of_week(now).isoformat(), "2026-06-08T00:00:00+08:00")
        self.assertEqual(time_ranges.start_of_month(now).isoformat(), "2026-06-01T00:00:00+08:00")

    def test_daily_cost_uses_shanghai_buckets_and_exact_30_day_fill(self):
        now = datetime(2026, 6, 13, 17, 30, tzinfo=timezone(timedelta(hours=-7)))
        entry = UsageEntry(
            timestamp=datetime(2026, 6, 13, 9, 30, tzinfo=now.tzinfo),
            session_id="s1",
            message_id="m1",
            request_id="r1",
            model="gpt-5",
            input_tokens=1,
            output_tokens=0,
            cache_creation_tokens=0,
            cache_read_tokens=0,
            cost_usd=2.0,
            project="repo",
            agent_id="codex",
        )

        with self.system_timezone("America/Los_Angeles"):
            rows = projections.daily_cost([entry], now)

        self.assertEqual(len(rows), 30)
        self.assertEqual(rows[0]["date"], "2026-05-16")
        self.assertEqual(rows[-1], {"date": "2026-06-14", "claude_cost": None, "codex_cost": 2.0,
                                    "by_agent": {"claude-code": None, "codex": 2.0}})

    def test_rollup_coverage_uses_same_shanghai_calendar_window_as_query(self):
        now = datetime(2026, 6, 13, 17, 30, tzinfo=timezone(timedelta(hours=-7)))
        query_window = server.rollup.range_window("7d", now)

        with mock.patch("agent_monitor.http_server.rollup.earliest_rollup_date", return_value="2026-06-08"):
            coverage = server.create_views().overview.coverage(query_window)

        self.assertEqual(coverage["range_start"], "2026-06-08")
        self.assertFalse(coverage["partial_before_range"])

    def test_auto_time_dim_uses_day_week_month_thresholds(self):
        self.assertEqual(time_ranges.auto_time_dim("7d"), "day")
        self.assertEqual(time_ranges.auto_time_dim("90d"), "day")
        self.assertEqual(time_ranges.auto_time_dim("6m"), "week")
        self.assertEqual(time_ranges.auto_time_dim("1y"), "week")
        self.assertEqual(time_ranges.auto_time_dim("2y"), "month")
        self.assertEqual(time_ranges.auto_time_dim("all"), "month")

    def test_overview_cost_over_time_reads_rollup_with_auto_granularity(self):
        expected = {
            "columns": ["claude-code", "codex"],
            "rows": [{"x": "2026-06-01", "values": {"claude-code": 1.0, "codex": 2.0}}],
        }
        with (
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value=expected) as query_pivot,
        ):
            payload = server.create_views().overview.read({"range": ["1y"]})

        self.assertIs(payload["cost_over_time"], expected)
        self.assertIs(payload["tokens_over_time"], expected)
        self.assertIn(
            mock.call("week", "agent", "total", time_range=mock.ANY),
            query_pivot.call_args_list,
        )
        self.assertEqual(payload["cost_over_time_granularity"], "week")
        self.assertIn(
            mock.call("week", "agent", "cost", time_range=mock.ANY),
            query_pivot.call_args_list,
        )

    def test_token_trend_uses_all_token_categories_even_without_known_cost(self):
        rows = [dict(date="2026-11-18", agent_id=agent, project="fixture", model="fixture",
                     input_tokens=10, output_tokens=2, cache_read_tokens=3, cache_creation_tokens=1,
                     message_count=1, entry_count=1, cost_usd=0, cost_known_count=known,
                     _totals_source="project_independent_usage", _usage_schema=2)
                for agent, known in [("codex", 0), ("codex", 1), ("claude-code", 0)]]
        for range_value, granularity in [("7d", "day"), ("1y", "week"), ("all", "month")]:
            with self.subTest(range=range_value), mock.patch(
                "agent_monitor.accounting.rollup._daily_rows", return_value=rows
            ):
                payload = server.create_views().overview.read({"range": [range_value]})
            trend = payload["tokens_over_time"]
            totals = {agent: sum(row["values"][agent] for row in trend["rows"])
                      for agent in trend["columns"]}
            self.assertEqual(totals, {"codex": 32, "claude-code": 16})
            self.assertEqual(sum(totals.values()), payload["range"]["tokens"])
            self.assertEqual(payload["cost_over_time_granularity"], granularity)
            self.assertEqual([r["x"] for r in trend["rows"]],
                             [r["x"] for r in payload["cost_over_time"]["rows"]])
        with mock.patch("agent_monitor.accounting.rollup._daily_rows", return_value=[]):
            payload = server.create_views().overview.read({"range": ["7d"]})
        self.assertEqual(payload["tokens_over_time"]["rows"], [])

    def test_overview_includes_rollup_coverage_for_long_ranges(self):
        with (
            mock.patch("agent_monitor.http_server.rollup.earliest_rollup_date", return_value="2026-04-21"),
            mock.patch("agent_monitor.http_server.rollup.query_pivot", return_value={"columns": [], "rows": []}),
        ):
            long_payload = server.create_views().overview.read({"range": ["2y"]})
            short_payload = server.create_views().overview.read({"range": ["7d"]})

        self.assertEqual(long_payload["rollup_coverage"]["earliest_date"], "2026-04-21")
        self.assertTrue(long_payload["rollup_coverage"]["partial_before_range"])
        self.assertIsNotNone(long_payload["rollup_coverage"]["range_start"])
        self.assertFalse(short_payload["rollup_coverage"]["partial_before_range"])
        # The overview card treats a null earliest_date as "we don't know",
        # not as "fully covered" — it cannot tell that shape apart from an
        # empty rollup DB, which reports exactly the same two fields. So a
        # fully-covered window must still name the date. Drop it here as
        # redundant-when-partial-is-false and every card, including the short
        # ranges this payload stands for, silently reads "覆盖范围未知".
        self.assertEqual(short_payload["rollup_coverage"]["earliest_date"], "2026-04-21")

    def overview_with(self, claude_limits, codex_limits, account="acct-1"):
        blocks = {}
        for provider, limits in (("claude", claude_limits), ("codex", codex_limits)):
            if limits is not None:
                block = dataclasses.asdict(limits)
                # `plan` is the parser's carrier for the reading's own plan and
                # the exporter drops it; mirror that, or this fixture would pin
                # a wire shape no machine publishes.
                block.pop("plan", None)
                blocks[provider] = block | {
                    "account_id": account,
                    "account_label": f"{account}@example.com" if account else None,
                    "account_plan": f"plan-{account}" if account else None,
                    "reading_plan": None,
                    "credential_plan": f"plan-{account}" if account else None,
                }
        admission = SimpleNamespace(
            admitted=(SimpleNamespace(host="node-b", meta={"rate_limits": blocks}),),
        )
        with mock.patch(
            "agent_monitor.http_server.generation.generation_admission_snapshot",
            return_value=contextlib.nullcontext(admission),
        ):
            return {"rate_limits": self.real_rate_limits()}

    def assert_missing_block(self, block):
        """No reading at all: an empty account list plus a stated reason.

        The distinction this pins is that nothing is invented — not a zero, and
        not an account row with dashes in it.
        """
        self.assertEqual(block["accounts"], [])
        self.assertIsInstance(block["unavailable_reason"], str)

    @staticmethod
    @contextlib.contextmanager
    def system_timezone(name):
        previous = os.environ.get("TZ")
        try:
            os.environ["TZ"] = name
            time.tzset()
            yield
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()


class SignedOutMachinesAreNotFailuresTests(unittest.TestCase):
    """A machine not signed in to a provider is a configuration, not a fault.

    A fleet does not have to sign every machine into every provider. Before
    this, one that was not signed in published no quota block at all, and the
    server could only read the absence as "this exporter is too old to confirm
    quota refresh" — so a server that had never run Claude reported a fault,
    named a remedy that did not apply, and counted toward the failure list the
    refresh daemon reports.

    What replaces it keeps the fact and drops the alarm: the machine is named
    in `signed_out_machines`, and nothing calls it an error.
    """

    def limits_for(self, machines):
        """`machines` maps host -> {provider: block}; returns the rate_limits payload."""
        admission = SimpleNamespace(
            admitted=tuple(
                SimpleNamespace(host=host, meta={"rate_limits": blocks})
                for host, blocks in machines.items()
            ),
        )
        sync_status = {"machines": [], "syncing": False}
        with mock.patch(
            "agent_monitor.http_server.generation.generation_admission_snapshot",
            return_value=contextlib.nullcontext(admission),
        ):
            return server.QUOTA_VIEW.live_from_admission(admission, sync_status)

    @staticmethod
    def block(*, signed_out, account=None, updated_at="", refresh_error=None):
        return {
            "five_hour_pct": None if signed_out else 10.0,
            "five_hour_resets_at": None,
            "seven_day_pct": None if signed_out else 20.0,
            "seven_day_resets_at": None,
            "model": "",
            "updated_at": updated_at,
            "account_id": account,
            "account_label": f"{account}@example.com" if account else None,
            "account_plan": None,
            "reading_plan": None,
            "credential_plan": None,
            "refresh_error": refresh_error,
            "signed_out": signed_out,
        }

    def test_a_machine_with_no_sign_in_is_named_rather_than_reported_as_a_failure(self):
        limits = self.limits_for(
            {"server-01": {"claude": self.block(signed_out=True), "codex": self.block(signed_out=True)}}
        )

        for provider in ("claude", "codex"):
            self.assertEqual(limits[provider]["refresh_errors"], [])
            self.assertEqual(limits[provider]["signed_out_machines"], ["server-01"])

    def test_a_lapsed_sign_in_keeps_the_reading_it_already_had(self):
        """The row survives; only the error goes away.

        A machine whose sign-in lapsed usually still holds the reading it took
        before it did, and that reading's own age is the one remaining cue that
        it has stopped reporting. Dropping the row along with the error would
        remove the last observable difference between this and a machine that
        never used the provider at all.
        """
        limits = self.limits_for(
            {
                "node-d": {
                    "claude": self.block(
                        signed_out=True,
                        account="acct-lapsed",
                        updated_at="2026-05-19T22:41:23+00:00",
                    )
                }
            }
        )

        self.assertEqual(limits["claude"]["refresh_errors"], [])
        self.assertEqual(limits["claude"]["signed_out_machines"], ["node-d"])
        self.assertEqual(
            [entry["account_id"] for entry in limits["claude"]["accounts"]], ["acct-lapsed"]
        )

    def test_nobody_signed_in_anywhere_says_so_instead_of_asking_for_a_refresh(self):
        limits = self.limits_for({"server-01": {"claude": self.block(signed_out=True)}})

        reason = limits["claude"]["unavailable_reason"]
        self.assertIn("没有机器登录", reason)
        # The old wording sent the reader to retry a refresh that is already
        # succeeding, and to update an exporter that is already current.
        self.assertNotIn("需要一次成功的刷新", reason)
        self.assertNotIn("exporter", reason)

    def test_a_real_failure_elsewhere_still_reports_and_keeps_its_own_wording(self):
        """One machine being signed out must not mute another machine's fault."""
        limits = self.limits_for(
            {
                "server-01": {"claude": self.block(signed_out=True)},
                "node-c": {
                    "claude": self.block(
                        signed_out=False, refresh_error="Quota request timed out; retry Refresh."
                    )
                },
            }
        )

        self.assertEqual(
            limits["claude"]["refresh_errors"],
            [{"machine": "node-c", "reason": "Quota request timed out; retry Refresh."}],
        )
        self.assertEqual(limits["claude"]["signed_out_machines"], ["server-01"])
        # "No machine is signed in" would be false here — one machine is, and its
        # query failed. A signed-out machine elsewhere must not be able to
        # rewrite the reason into one that says there is nothing to fix.
        self.assertNotIn("没有机器登录", limits["claude"]["unavailable_reason"])

    def test_an_error_in_a_signed_out_block_is_reported_rather_than_swallowed(self):
        """The two are not supposed to coexist, and the consumer must survive it.

        A cached block from a lapsed sign-in gets this round's error stamped on
        to it, so one block can carry both. Reading the signed-out flag first
        dropped that error — and because the cache keeps republishing it, the
        failure stayed dropped on every sync round while `agent-monitor refresh` exited
        zero. An error present in the block wins.
        """
        limits = self.limits_for(
            {
                "node-c": {
                    "claude": self.block(
                        signed_out=True,
                        account="acct-lapsed",
                        refresh_error="Quota request timed out; retry Refresh.",
                    )
                }
            }
        )

        self.assertEqual(
            limits["claude"]["refresh_errors"],
            [{"machine": "node-c", "reason": "Quota request timed out; retry Refresh.",
              "account_id": "acct-lapsed", "account_label": "acct-lapsed@example.com", "account_profile": ""}],
        )
        self.assertEqual(limits["claude"]["signed_out_machines"], [])

    def test_a_block_from_an_older_exporter_is_still_read_the_way_it_always_was(self):
        """`signed_out` is absent from every block written before this change.

        Machines upgrade one at a time, so the old shape has to keep its old
        meaning — an absent key is not a claim that the machine is signed in.
        """
        older = self.block(signed_out=False, updated_at="2026-05-19T22:41:23+00:00")
        older.pop("signed_out")

        limits = self.limits_for({"node-b": {"claude": older}})

        self.assertEqual(limits["claude"]["signed_out_machines"], [])
        self.assertEqual(limits["claude"]["refresh_errors"], [])


if __name__ == "__main__":
    unittest.main()
