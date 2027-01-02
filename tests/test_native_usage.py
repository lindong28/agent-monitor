"""Fabricated native histories only; no client process, credentials or upstream."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agent_monitor.ingestion import native_sources
from agent_monitor.ingestion.project_identity import ProjectIdentityStore
from agent_monitor.ingestion.usage_loader import UsageLoader
from parsers import agy, grok
from scripts import run_checks

AT = "2026-12-01T01:00:00+00:00"
LATER = "2026-12-01T02:00:00+00:00"
MILLIS = 1796086800000


class NativeUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.sources = []
        self.stack.enter_context(mock.patch.object(native_sources, "usage_sources", side_effect=lambda **kw: self.sources))
        self.stack.enter_context(mock.patch("parsers.claude._get_claude_dirs", return_value=[]))
        self.stack.enter_context(mock.patch("parsers.codex_profiles.sources", return_value=[]))
        from parsers.codex_profiles import SessionLinks
        self.stack.enter_context(mock.patch("parsers.codex_profiles.session_links", return_value=SessionLinks()))
        self.stack.enter_context(mock.patch.dict(os.environ, AGENT_MONITOR_EXTRA_JSONL=""))
        self.stack.enter_context(mock.patch("agent_monitor.accounting.pricing_fetcher.get_pricing", return_value={}))
        self.loader = UsageLoader(ProjectIdentityStore(self.root / "identity.sqlite3"))

    def test_installed_standalone_timer_publishes_only_self_without_a_quota_request(self):
        from agent_monitor import hub_config
        from agent_monitor.accounting import rollup
        from agent_monitor.accounts import client_accounts
        from agent_monitor.cli import rollup_run
        from agent_monitor.runtime import rollup_service
        from agent_monitor.snapshots import sync

        schedule = rollup_service.definition("rollup", 3600)
        self.assertEqual(schedule["ProgramArguments"][-1], "rollup")
        db = self.root / "rollup.db"
        saved = {"codex": {"updated_at": AT}}
        self.dump(self.root / "quota_snapshot.json", saved)
        result = {"buckets_written": 1, "usage_buckets_written": 1, "days_recomputed": 1,
                  "last_rollup_ts": LATER, "db_path": str(db)}
        local = SimpleNamespace(is_self=True, name="this-machine")
        remote = SimpleNamespace(is_self=False, name="other")
        config = SimpleNamespace(self_machine=local, machines=(local, remote))
        self.stack.enter_context(mock.patch.object(rollup, "run", return_value=result))
        self.stack.enter_context(mock.patch.object(sync, "load_machine_config", return_value=config))
        publish = self.stack.enter_context(mock.patch.object(sync, "sync_machine"))
        authorized = self.stack.enter_context(mock.patch.object(client_accounts, "refresh_scheduled"))
        hub = self.stack.enter_context(mock.patch.object(hub_config, "enabled", return_value=False))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        with mock.patch.dict(os.environ, {}, clear=True):
            rollup_run.main()
            publish.assert_not_called()
            authorized.assert_not_called()
            os.environ.update(schedule["EnvironmentVariables"])
            rollup_run.main()
            publish.assert_called_once()
            args, options = publish.call_args
            self.assertIs(args[0], local)
            self.assertFalse(options["quota_refresh"])
            self.assertEqual(options["export_kwargs"]["rate_limits"], saved)
            self.assertEqual(options["export_kwargs"]["generated_at"], LATER)
            self.assertGreater(options["collection_max_age"], 0)
            authorized.assert_called_once()
            publish.reset_mock()
            authorized.reset_mock()
            publish.side_effect = OSError("private-path")
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
                rollup_run.main()
            self.assertEqual(stopped.exception.code, 1)
            self.assertIn("Dashboard publication unverified", errors.getvalue())
            self.assertNotIn("private-path", errors.getvalue())
            publish.assert_called_once()
            authorized.assert_called_once()
            hub.return_value = True
            rollup_run.main()
            publish.assert_called_once()
            authorized.assert_called_once()

    def source(self, agent, profile="native", account=None):
        source = SimpleNamespace(agent_id=agent, profile_id=profile, home=self.root / (agent + "-" + profile), account=account)
        source.home.mkdir(exist_ok=True)
        self.sources.append(source)
        return source

    def dump(self, path, value, *, lines=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(row) for row in value) + "\n" if lines else json.dumps(value))
        return path

    def grok_turn(self, number=1, at=AT, model="grok-test", input_=100, output=30, cache=40):
        usage = dict(inputTokens=input_, outputTokens=output, cachedReadTokens=cache,
                     cacheCreationTokens=0, reasoningTokens=20, totalTokens=input_ + output,
                     modelCalls=2, costUsdTicks=100000000)
        return dict(turnNumber=number, endedAt=at, modelUsage={model: usage},
                    inputTokens=input_, outputTokens=output)

    def grok_session(self, source, session, turns, **summary):
        folder = source.home / "sessions" / session
        self.dump(folder / "summary.json", dict(info={"id": session, "cwd": "fixture-project"},
                  created_at=AT, generated_title="Synthetic title", **summary))
        return self.dump(folder / "usage.json", {"sessionId": session, "turns": turns,
                         "session": {"inputTokens": 999999}})

    def kimi_step(self, identity="step-a", *, input_=10, cache=20, agent="main", at=MILLIS):
        return {"type": "context.append_loop_event", "agentId": agent, "time": at,
                "event": {"type": "step.end", "uuid": identity, "requestId": "request-a", "model": "kimi-test",
                          "usage": {"inputOther": input_, "output": 3, "inputCacheRead": cache, "inputCacheCreation": 0}}}

    def kimi_session(self, source, session="one", *, agent="main", rows=None):
        folder = source.home / "sessions" / "workspace" / session
        path = folder / "agents" / agent / "wire.jsonl"
        self.dump(source.home / "session_index.jsonl", [{"sessionId": session, "sessionDir": str(folder),
                  "workDir": "fixture-project"}], lines=True)
        return self.dump(path, [{"type": "metadata", "created_at": MILLIS}] + (rows or [self.kimi_step()]), lines=True)

    def agy_rows(self, *, tokens=True, cache=50):
        rows = [{"step_index": 0, "type": "USER_INPUT", "created_at": AT, "content": "DO_NOT_ARCHIVE"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": LATER, "status": "DONE", "model": "agy-test"}]
        if tokens:
            rows[1].update(input_tokens=10, output_tokens=5, cache_read_tokens=cache, thinking="DO_NOT_ARCHIVE")
        return rows

    def agy_session(self, source, session="one", *, rows=None):
        return self.dump(source.home / "brain" / session / ".system_generated/logs/transcript.jsonl",
                         rows or self.agy_rows(), lines=True)

    def load(self, **options):
        return self.loader.load_all_entries(archive_path=self.root / "archive.sqlite3", **options)

    def native_root(self, agent, session="work", *, source=None):
        source = source or self.source(agent)
        project = str(self.root / "project")
        self.stack.enter_context(mock.patch.object(self.loader.identity_store, "resolve", return_value="alias"))
        if agent == "grok":
            path = self.grok_session(source, session, [self.grok_turn()])
            summary = path.with_name("summary.json")
            document = json.loads(summary.read_text())
            document["info"]["cwd"] = project
            self.dump(summary, document)
        else:
            path = self.agy_session(source, session)
            with contextlib.closing(sqlite3.connect(source.home / "conversation_summaries.db")) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS conversation_summaries "
                             "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT)")
                conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, NULL)",
                             (session, json.dumps([Path(project).as_uri()])))
        return agent, session, path, project

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_receipts_can_arrive_after_collection_without_recounting(self, receipt):
        from agent_monitor.ingestion import usage_archive

        roots = [self.native_root(agent) for agent in ("grok", "agy")]
        accounts = {root: {"name": root[0], "account_id": root[0] + "-user"} for root in roots}
        receipt.return_value = None
        before = self.load()
        self.assertEqual(len(before), 2)
        self.assertTrue(all(s["account"] is None for s in before.session_metadata))
        receipt.side_effect = lambda *args: accounts.get(args)
        for mode in ({"read_only": True}, {}, {}, {"force_reload": True}):
            result = self.load(**mode)
            self.assertEqual(list(result), list(before))
            self.assertEqual({row["agent_id"]: row["account"] for row in result.session_metadata},
                             {root[0]: account for root, account in accounts.items()})
        with mock.patch.object(grok, "parse_file", wraps=grok.parse_file) as grok_parse, \
                mock.patch.object(agy, "parse_file", wraps=agy.parse_file) as agy_parse, \
                mock.patch.object(usage_archive, "_decode", wraps=usage_archive._decode) as decode:
            result = self.load(for_rollup=True)
            self.assertTrue(all(s["account"] for s in result.session_metadata))
            grok_parse.assert_not_called()
            agy_parse.assert_not_called()
            decode.assert_not_called()
        # A resumed session has only one display account. Do not lend it to
        # either the earlier work or the new turn once the file changed.
        accounts.clear()
        self.dump(roots[0][2], {"sessionId": "work", "turns": [self.grok_turn(), self.grok_turn(2, LATER)]})
        rows = self.agy_rows()
        self.dump(roots[1][2], rows + [dict(rows[-1], step_index=2)], lines=True)
        for mode in ({"read_only": True}, {}, {}):
            result = self.load(**mode)
            self.assertEqual(len(result), 4)
            self.assertTrue(all(s["account"] is None for s in result.session_metadata))

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_needs_complete_history_even_after_file_cache_eviction(self, receipt):
        _, _, path, _ = self.native_root("grok")
        document = json.loads(path.read_text())
        self.dump(path, dict(document, turns=[self.grok_turn(2, LATER)]))
        receipt.return_value = None
        self.assertEqual(len(self.load()), 1)
        path.unlink()
        self.assertEqual(len(self.load()), 1)
        self.dump(path, document)
        receipt.return_value = {"name": "native", "account_id": "verified"}
        for mode in ({"read_only": True}, {}, {}, {"force_reload": True}):
            result = self.load(**mode)
            self.assertEqual(len(result), 2)
            self.assertIsNone(result.session_metadata[0]["account"])

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_rejects_partial_and_conflicting_observations(self, receipt):
        grok_path = self.native_root("grok")[2]
        self.dump(grok_path, {"sessionId": "work", "turns": [self.grok_turn(), {}]})
        agy_path = self.native_root("agy")[2]
        rows = self.agy_rows()
        self.dump(agy_path, rows + [dict(self.agy_rows(tokens=False)[-1], step_index=2)], lines=True)
        receipt.return_value = {"name": "native", "account_id": "verified"}
        for mode in ({"read_only": True}, {}, {}):
            result = self.load(**mode)
            self.assertEqual(len(result), 2)
            self.assertTrue(result.source_errors)
            self.assertTrue(all(s["account"] is None for s in result.session_metadata))
        self.dump(grok_path, {"sessionId": "work", "turns": [self.grok_turn(input_=300)]})
        self.dump(agy_path, self.agy_rows(cache=1), lines=True)
        for mode in ({"read_only": True}, {}, {}):
            result = self.load(**mode)
            self.assertEqual(len(result), 2)
            self.assertTrue(all(s["account"] is None for s in result.session_metadata))

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_rechecks_replacement_despite_matching_mtime_and_size(self, receipt):
        path = self.native_root("grok")[2]
        receipt.return_value = None
        before = self.load()
        original = path.stat()
        replacement = self.dump(path.with_suffix(".new"), dict(json.loads(path.read_text()),
                                turns=[self.grok_turn(input_=200)]))
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, path)
        self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns),
                         (original.st_size, original.st_mtime_ns))
        receipt.return_value = {"name": "new", "account_id": "new"}
        result = self.load()
        self.assertEqual(list(result), list(before))
        self.assertIsNone(result.session_metadata[0]["account"])
        self.assertTrue(any(e["stage"] == "usage_observation" for e in result.source_errors))

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_never_claims_uncovered_events_from_a_fork(self, receipt):
        self.native_root("grok")
        receipt.return_value = {"name": "native", "account_id": "verified"}
        self.assertEqual(self.load().session_metadata[0]["account"], receipt.return_value)
        self.grok_session(self.sources[0], "fork", [self.grok_turn(), self.grok_turn(2, LATER)],
                          parent_session_id="work", forked_at=LATER)
        for mode in ({"read_only": True}, {}, {}, {"force_reload": True}):
            result = self.load(**mode)
            self.assertEqual(len(result), 2)
            self.assertEqual({e.session_id for e in result}, {"work"})
            self.assertTrue(all(s["account"] is None for s in result.session_metadata))

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_checks_new_disputes_even_when_the_retained_fact_is_unchanged(self, receipt):
        self.native_root("grok")
        receipt.return_value = {"name": "native", "account_id": "verified"}
        child = self.grok_session(self.sources[0], "fork", [self.grok_turn()],
                                  parent_session_id="work", forked_at=LATER)
        result = self.load()
        self.assertEqual(next(s["account"] for s in result.session_metadata if s["session_id"] == "work"),
                         receipt.return_value)
        self.dump(child, {"sessionId": "fork", "turns": [self.grok_turn(), self.grok_turn(input_=200)]})
        for mode in ({"read_only": True}, {}, {}):
            result = self.load(**mode)
            self.assertEqual(len(result), 1)
            self.assertTrue(any(e["stage"] == "usage_observation" for e in result.source_errors))
            self.assertTrue(all(s["account"] is None for s in result.session_metadata))

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_requires_complete_discovery_and_does_not_cross_clients(self, receipt):
        self.native_root("grok")
        self.native_root("agy")
        receipt.return_value = {"name": "native", "account_id": "verified"}

        def inventory(source_errors):
            source_errors.append({"stage": "account_attribution", "agent_id": "grok", "error": "unavailable"})
            return self.sources

        with mock.patch.object(native_sources, "usage_sources", side_effect=inventory):
            for mode in ({"read_only": True}, {}, {}):
                result = self.load(**mode)
                self.assertEqual({s["agent_id"]: s["account"] for s in result.session_metadata},
                                 {"grok": None, "agy": receipt.return_value})
        self.assertTrue(all(s["account"] for s in self.load().session_metadata))
        receipt.side_effect = OSError("DO_NOT_REPORT")
        failed = self.load()
        self.assertEqual(len(failed), 2)
        self.assertTrue(all(s["account"] is None for s in failed.session_metadata))
        self.assertTrue(any(e["stage"] == "account_attribution" for e in failed.source_errors))
        self.assertNotIn("DO_NOT_REPORT", str(failed.source_errors))

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_can_complete_an_unindexed_agy_capture(self, receipt):
        source = self.source("agy")
        self.agy_session(source, "work")
        receipt.return_value = {"name": "native", "account_id": "verified"}
        self.assertIsNone(self.load().session_metadata[0]["account"])
        receipt.assert_not_called()
        with contextlib.closing(sqlite3.connect(source.home / "conversation_summaries.db")) as conn, conn:
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('work', ?)", (json.dumps([self.root.as_uri()]),))
        with mock.patch.object(self.loader.identity_store, "resolve", return_value="alias"):
            for mode in ({"read_only": True}, {}, {}):
                result = self.load(**mode)
                self.assertEqual(len(result), 1)
                self.assertEqual(result.session_metadata[0]["account"], receipt.return_value)

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_preserves_a_displaced_owner_without_using_it_as_proof(self, receipt):
        from agent_monitor.accounting.session_usage import account_key, daily_rows

        old = {"name": "first", "account_id": "old-user", "email": "old@example.invalid"}
        legacy = self.source("grok", "earlier", old)
        self.native_root("grok", source=legacy)
        self.assertEqual(self.load().session_metadata[0]["account"], old)
        self.sources.clear()
        self.native_root("grok")
        # A conflict clears the visible owner. A later collector must still
        # distinguish it from an in-flight session not yet carrying any owner.
        receipt.return_value = dict(old, account_id="other")
        for mode in ({"read_only": True}, {}, {}, {"force_reload": True}):
            result = self.load(**mode)
            self.assertEqual(len(result), 1)
            self.assertIsNone(result.session_metadata[0]["account"])
        receipt.return_value = None
        self.assertIsNone(self.load().session_metadata[0]["account"])
        renamed = dict(old, name="renamed")
        receipt.return_value = renamed
        for mode in ({"read_only": True}, {}, {}):
            result = self.load(**mode)
            self.assertEqual(result.session_metadata[0]["account"], renamed)
            row, = daily_rows(result, "fixture")
            self.assertEqual((row["account"], row["project"]), (account_key("grok", renamed), "alias"))
        receipt.return_value = old
        self.assertEqual(self.load().session_metadata[0]["account"], old)

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_rejects_a_file_changed_during_receipt_validation(self, receipt):
        self.native_root("grok")

        def race(agent, session, path, project):
            self.dump(path, {"sessionId": session, "turns": [self.grok_turn(), self.grok_turn(2, LATER)]})
            return {"name": "native", "account_id": "verified"}

        receipt.side_effect = race
        self.assertIsNone(self.load().session_metadata[0]["account"])
        receipt.side_effect = None
        receipt.return_value = None
        current = self.load()
        self.assertEqual(len(current), 2)
        self.assertIsNone(current.session_metadata[0]["account"])

    @mock.patch("agent_monitor.accounts.native_work.receipt")
    def test_native_work_is_not_lent_to_a_duplicate_or_managed_copy(self, receipt):
        account = {"name": "native", "account_id": "verified"}
        receipt.return_value = account
        self.native_root("grok")
        self.assertEqual(self.load().session_metadata[0]["account"], account)
        copy = self.source("grok", "copy", account)
        self.native_root("grok", source=copy)
        for mode in ({"read_only": True}, {}, {}):
            result = self.load(**mode)
            self.assertEqual(len(result), 1)
            self.assertIsNone(result.session_metadata[0]["account"])
        self.sources.remove(copy)
        self.assertEqual(self.load().session_metadata[0]["account"], account)

    def test_only_empty_account_checks_are_excluded_not_a_real_turn_or_unknown_project(self):
        source = self.source("grok")
        project = "/private/tmp/am-grok-account-abc_4hr5/.monitor-read-account"
        for name, path in [("empty", project), ("work", project), ("outside", "/tmp/other/.monitor-read-account")]:
            folder = source.home / "sessions" / name
            self.dump(folder / "summary.json", dict(info={"id": name, "cwd": path}, created_at=AT))
        for name, extra in (("known", {"turn_count": 1}), ("fork", {"forked_at": AT}), ("child", {"session_kind": "subagent"})):
            self.dump(source.home / "sessions" / name / "summary.json",
                      dict(info={"id": name, "cwd": project}, created_at=AT, **extra))
        self.dump(source.home / "sessions/work/usage.json", {"sessionId": "work", "turns": [self.grok_turn()]})
        errors = []
        scan = native_sources.discover(errors)
        self.assertEqual({r["session_id"] for r in scan.sessions}, {"work", "outside", "known", "fork", "child"})
        self.assertEqual(len(scan.files), 1)
        self.assertEqual(sum(r.get("stage") == "usage_coverage" for r in errors), 4)

    def test_old_probe_archive_is_filtered_only_while_empty_and_confirmed(self):
        source = self.source("grok")
        project = "/private/tmp/am-grok-account-test1234/.monitor-read-account"
        folder = source.home / "sessions/dated/probe"
        summary = folder / "summary.json"
        doc = dict(info={"id": "probe", "cwd": project}, created_at=AT)
        self.dump(summary, doc)
        # Reproduce the previous collector. The durable source must survive.
        with mock.patch("agent_monitor.accounts.grok_client.account_probe", return_value=False):
            self.assertEqual(len(self.load().session_metadata), 1)
        for mode in (dict(read_only=True), {}, dict(force_reload=True)):
            self.assertEqual(self.load(**mode).session_metadata, [])
        with contextlib.closing(sqlite3.connect(self.root / "archive.sqlite3")) as conn, conn:
            self.assertEqual(conn.execute("select count(*) from usage_sessions").fetchone()[0], 1)
        self.dump(summary, dict(doc, turn_count=1))
        self.assertEqual(len(self.load().session_metadata), 1)
        self.dump(summary, doc)
        self.dump(folder / "usage.json", {"sessionId": "probe", "turns": [self.grok_turn()]})
        rows = self.load()
        self.assertEqual((len(rows), len(rows.session_metadata)), (1, 1))
        (folder / "usage.json").unlink()
        self.assertEqual(len(self.load().session_metadata), 1)
        self.assertEqual(len(self.load(read_only=True).session_metadata), 1)

    def test_grok_turn_models_cache_reasoning_and_recorded_cost(self):
        source = self.source("grok")
        first = self.grok_turn()
        first["modelUsage"]["another-model"] = dict(first["modelUsage"]["grok-test"], inputTokens=25, cachedReadTokens=0)
        self.grok_session(source, "one", [first, self.grok_turn(2, LATER, input_=200, cache=0)])
        entries = self.load()
        self.assertEqual(len(entries), 3)
        self.assertEqual(sum(e.input_tokens + e.cache_read_tokens for e in entries), 325)
        self.assertEqual(sum(e.output_tokens for e in entries), 90)  # reasoning already included
        self.assertAlmostEqual(sum(e.cost_usd for e in entries), .03)
        self.assertEqual(entries.session_metadata[0]["created_at"], AT)
        self.assertEqual(entries.session_metadata[0]["title"], "Synthetic title")

    def test_grok_resume_fork_repeat_delete_and_new_events_conserve_usage(self):
        source = self.source("grok")
        turn = self.grok_turn()
        parent = self.grok_session(source, "parent", [turn])
        child = self.grok_session(source, "child", [turn, self.grok_turn(2, LATER)],
                                  parent_session_id="parent", forked_at="2026-12-01T01:30:00+00:00")
        first = self.load()
        self.assertEqual(len(first), 2)
        self.assertEqual({e.session_id for e in first}, {"parent", "child"})
        with mock.patch.object(grok, "parse_file", wraps=grok.parse_file) as parse:
            self.assertEqual(len(self.load()), 2)
            self.assertEqual(parse.call_count, 0)
        parent.unlink()
        self.assertEqual(len(self.load()), 2)
        saved = json.loads(child.read_text())
        saved["turns"].append(self.grok_turn(3, "2026-12-01T03:00:00+00:00"))
        self.dump(child, saved)
        self.assertEqual(len(self.load()), 3)
        self.assertEqual(len(self.load(read_only=True)), 3)

    def test_grok_conflicting_copies_do_not_invent_max_or_add_usage(self):
        source = self.source("grok")
        path = self.grok_session(source, "one", [self.grok_turn()])
        self.load()
        self.dump(path, {"sessionId": "one", "turns": [self.grok_turn(input_=200, output=10)]})
        entries = self.load()
        self.assertEqual((entries[0].input_tokens, entries[0].output_tokens), (60, 30))
        self.assertTrue(any(e["stage"] == "usage_observation" for e in entries.source_errors))
        self.assertTrue(any(e["stage"] == "usage_observation" for e in self.load().source_errors))
        self.assertEqual(self.load(read_only=True)[0].input_tokens, 60)

    def test_independent_grok_turns_with_equal_counters_are_not_duplicates(self):
        source = self.source("grok")
        for session in ("one", "two"):
            self.grok_session(source, session, [self.grok_turn()])
        self.assertEqual(len(self.load()), 2)

    def test_bad_grok_model_or_cost_does_not_discard_other_known_tokens(self):
        source = self.source("grok")
        turn = self.grok_turn()
        valid = turn["modelUsage"]["grok-test"]
        valid["costUsdTicks"] = -1
        turn["modelUsage"] = {"broken-model": {"inputTokens": None}, "grok-test": valid}
        self.grok_session(source, "one", [turn])
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].input_tokens, 60)
        self.assertIsNone(entries[0].cost_usd)
        self.assertTrue(entries.source_errors)

    def test_cyclic_grok_ancestry_is_a_gap_not_a_hang_or_zero_cost(self):
        source = self.source("grok")
        self.grok_session(source, "one", [self.grok_turn()], parent_session_id="two", forked_at=LATER)
        self.grok_session(source, "two", [self.grok_turn()], parent_session_id="one", forked_at=LATER)
        entries = self.load()
        self.assertEqual(list(entries), [])
        self.assertEqual(len(entries.session_metadata), 2)
        self.assertTrue(any("cyclic" in e["error"] for e in entries.source_errors))

    def test_kimi_steps_not_turn_totals_and_subagent_import_copies(self):
        source = self.source("kimi")
        step = self.kimi_step()
        rollup = {"type": "usage.record", "usageScope": "turn", "usage": step["event"]["usage"]}
        self.kimi_session(source, rows=[rollup, step, step])
        self.kimi_session(source, agent="child", rows=[self.kimi_step("step-b", agent="child", input_=4)])
        imported = self.source("kimi", "import")
        self.kimi_session(imported, "imported", rows=[step])
        entries = self.load()
        self.assertEqual(len(entries), 2)
        self.assertEqual(sum(e.input_tokens for e in entries), 14)
        self.assertTrue(all(e.cost_usd is None for e in entries))
        child = next(s for s in entries.session_metadata if s["session_id"] == "one:child")
        self.assertEqual(child["parent_session_id"], "one")
        self.assertIsNotNone(child["created_at"])
        self.assertEqual(len(self.load()), 2)

    def test_kimi_rollup_only_and_invalid_step_keep_session_not_zero_usage(self):
        source = self.source("kimi")
        self.kimi_session(source, rows=[{"type": "usage.record", "usageScope": "turn", "usage": {"output": 99}}])
        entries = self.load()
        self.assertEqual(list(entries), [])
        self.assertEqual(len(entries.session_metadata), 1)
        self.assertTrue(entries.source_errors)
        invalid = self.kimi_step()
        invalid["event"]["usage"]["inputOther"] = -1
        self.kimi_session(source, rows=[invalid, self.kimi_step("valid")])
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries.source_errors)

    def test_kimi_optional_cache_preserves_reported_prompt_only_once(self):
        source = self.source("kimi")
        step = self.kimi_step(input_=48)
        del step["event"]["usage"]["inputCacheRead"]
        summary = {"type": "usage.record", "usage": step["event"]["usage"]}
        self.kimi_session(source, rows=[summary, step, step])
        for entries in (self.load(), self.load()):
            self.assertEqual(len(entries), 1)
            self.assertEqual((entries[0].input_tokens, entries[0].output_tokens, entries[0].usage_quality),
                             (48, 3, "incomplete"))
            self.assertIsNone(entries[0].cost_usd)
            from agent_monitor.contracts.source_errors import source_error_counts
            self.assertEqual(source_error_counts(entries.source_errors), {"kimi_cache": 1})
        step["event"]["usage"]["inputCacheRead"] = 0
        self.kimi_session(source, rows=[summary, step])
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].usage_quality, "observed")

    def verify_kimi(self, store, profile, at="2026-11-30T00:00:00+00:00"):
        from agent_monitor import client_registry
        from agent_monitor.accounts import kimi_binding

        home = client_registry.profile_home(store.root, store.client, profile["id"])
        home.mkdir(exist_ok=True, parents=True)
        (home / "config.toml").touch()
        for name in ("oauth", "credentials"):
            (home / name).mkdir(exist_ok=True)
        kimi_binding.confirm(profile, store.owner, kimi_binding.context(home), at)

    def test_kimi_exit_distinguishes_project_trust_from_unchanged_binding(self):
        import io
        from agent_monitor.accounts import kimi_binding, kimi_work

        profile = dict(id="local", identity={"account_id": "one"}, bound=True, region="global")
        store = SimpleNamespace(owner="machine")
        home = self.root
        (home / "config.toml").touch()
        for name in ("oauth", "credentials"):
            (home / name).mkdir()
        for changed in (False, True):
            process = mock.MagicMock()
            process.__enter__.return_value.poll.return_value = 0
            process.__enter__.return_value.wait.return_value = 0

            def start(*args, **kwargs):
                if changed:
                    (home / "config.toml").write_bytes(b"first trust")
                return process

            kimi_binding.confirm(profile, store.owner, kimi_binding.context(home), AT)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                result = kimi_work.run(store, profile, home, ["kimi"], env={}, pass_fds=(), popen=start)
            self.assertEqual(result.returncode, 0)
            self.assertEqual("原账号行刷新额度" in err.getvalue(), changed)

    @unittest.skipUnless(hasattr(os.stat_result, "st_birthtime"), "Kimi monitoring requires file creation times")
    def test_kimi_owned_work_survives_later_renewal_without_backfilling_imports(self):
        from agent_monitor import client_registry
        from agent_monitor.accounts import client_accounts, client_policy, kimi_work
        from agent_monitor.accounts.client_store import Store
        from agent_monitor.ingestion.usage_archive import UsageArchive
        import time

        store = Store(self.root.resolve() / "profiles", client_registry.CLIENTS["kimi"], "origin")
        manager = client_accounts.Manager(store.root)
        self.addCleanup(manager.close)
        pid = manager.action("add", dict(agent_id="kimi", name="A", region="global"), store.owner)["profile_id"]
        who = {"account_id": "user-A", "region": "global", "service": "kimi-code"}
        with store.edit() as state:
            p = state["profiles"][pid]
            client_policy.bind(p, who, state["profiles"])
            self.verify_kimi(store, p)
        home = client_registry.profile_home(store.root, store.client, pid)
        source = client_registry.UsageSource("kimi", pid, home)
        project = Path.cwd().resolve()
        process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
        started = time.time() - 1
        index, wires = [], {}
        for n, name in enumerate(("in-flight", "actual", "import", "append", "sent", "replaced")):
            wires[name] = wire = self.kimi_session(source, name, rows=[self.kimi_step(name)])
            folder = wire.parents[2]
            index.append(dict(sessionId=name, sessionDir=str(folder), workDir=str(project)))
            self.dump(home / "session_index.jsonl", index, lines=True)
            if name == "sent":
                kimi_work.sent(store, p, home, project, started, name)
                continue
            lock = self.dump(home / "locks/sessions" / (name + ".lock"), {})
            target = process.pid + int(name == "import")
            self.dump(folder / "presence" / (str(target) + "-test"),
                      dict(version=1, pid=target, startedAt=int(time.time() * 1000)))
            proof = kimi_work._appeared(home, project, process, started)
            if name == "import":
                self.assertIsNone(proof)
            else:
                self.assertEqual(proof[0], name)
                self.assertIsNone(kimi_work._appeared(home, project, SimpleNamespace(pid=target, poll=lambda: 0), started))
                if name == "in-flight":
                    with mock.patch.object(client_registry.hub_config, "local_machine", return_value=store.owner):
                        self.sources[:] = [s for s in client_registry.usage_sources(root=store.root) if s.profile_id == pid]
                    first = self.load()
                    self.assertEqual(first.session_metadata[0]["account"], {"account_id": "user-A", "name": "A"})
                    with wire.open("a") as handle:
                        handle.write(json.dumps(self.kimi_step("continued", at=MILLIS + 5000)) + "\n")
                kimi_work._save(store, p, home, project, proof, started)
            lock.unlink()
        wires["append"].write_bytes(wires["append"].read_bytes() + b"\n")
        wire = wires["replaced"]
        other = wire.with_suffix(".replacement")
        other.write_bytes(wire.read_bytes())
        other.replace(wire)
        folder = home.parent / kimi_work.PENDING
        self.assertEqual(len(list(folder.iterdir())), 5)
        self.assertTrue(all(len(k.read_bytes()) == 64 for k in folder.iterdir()))
        (home / "oauth/new").touch()
        with store.edit() as state:
            self.verify_kimi(store, state["profiles"][pid], "2026-12-01T03:00:00+00:00")
        with mock.patch.object(client_registry.hub_config, "local_machine", return_value=store.owner):
            self.sources[:] = [s for s in client_registry.usage_sources(root=store.root) if s.profile_id == pid]
        expected = {name: {"account_id": "user-A", "name": "A"} if name in ("actual", "sent", "in-flight") else None
                    for name in wires}

        def check(**mode):
            rows = self.load(**mode)
            self.assertEqual(len(rows), len(expected) + 1)
            self.assertEqual({m["session_id"]: m["account"] for m in rows.session_metadata}, expected)

        check(read_only=True)
        with mock.patch.object(UsageArchive, "_retain_session_profiles", side_effect=RuntimeError), \
                self.assertRaises(RuntimeError):
            self.load()
        self.assertEqual(len(list(folder.iterdir())), 5)
        check()
        self.assertEqual(len(list(folder.iterdir())), 2)
        check(read_only=True)
        check()
        check(force_reload=True)
        # A later, mixed append cannot inherit the old receipt.
        tail = self.kimi_step("mixed")
        with wires["actual"].open("a") as h:
            h.write(json.dumps(tail) + "\n")
        rows = self.load()
        self.assertIsNone(next(m for m in rows.session_metadata if m["session_id"] == "actual")["account"])
        self.assertEqual(len(rows), len(expected) + 2)

    def test_kimi_preserves_verified_events_without_reassigning_gap_or_mixed_work(self):
        from agent_monitor import client_registry
        from agent_monitor.accounts import client_accounts, client_policy
        from agent_monitor.accounts.client_store import Store
        from agent_monitor.contracts.source_errors import source_error_counts

        store = Store(self.root / "profiles", client_registry.CLIENTS["kimi"], "origin")
        manager = client_accounts.Manager(store.root)
        self.addCleanup(manager.close)
        pid = manager.action("add", dict(agent_id="kimi", name="A", region="global"), store.owner)["profile_id"]
        who = {"account_id": "user-A", "region": "global", "service": "kimi-code"}
        known = {"account_id": "user-A", "name": "A"}

        def verify(at):
            with store.edit() as state:
                p = state["profiles"][pid]
                client_policy.bind(p, who, state["profiles"])
                self.verify_kimi(store, p, at)

        def sources():
            with mock.patch.object(client_registry.hub_config, "local_machine", return_value=store.owner):
                self.sources[:] = [s for s in client_registry.usage_sources(root=store.root) if s.profile_id == pid]
            return self.sources[0]

        def check(expected, *, stale=False):
            for mode in ({"read_only": True}, {}, {}, {"force_reload": True}):
                with self.subTest(expected=expected, mode=mode):
                    entries = self.load(**mode)
                    rows = {r["session_id"]: r["account"] for r in entries.session_metadata}
                    self.assertEqual(rows, expected)
                    self.assertEqual(source_error_counts(entries.source_errors), {"kimi_binding": 1} if stale else {})
                    self.assertEqual(len(entries), len(expected) + int("new" in expected and expected["one"] is None))

        verify("2026-11-30T00:00:00+00:00")
        source = sources()
        self.kimi_session(source)
        self.kimi_session(source, "stable", rows=[self.kimi_step("stable")])
        original = {"one": known, "stable": known}
        check(original)
        with store.edit() as state:
            state["profiles"][pid].pop("verification")
        self.assertIsNone(sources().account)
        check(original, stale=True)
        manager.action("set-name", dict(agent_id="kimi", profile_id=pid, name="corrected", expected="A"), store.owner)
        self.assertIsNone(sources().account)
        check(original, stale=True)
        manager.action("set-name", dict(agent_id="kimi", profile_id=pid, name="A", expected="corrected"), store.owner)
        with store.edit() as state:
            state["profiles"][pid].update(bound=False)
        self.assertIsNone(sources().account)
        check(original, stale=True)
        # A different login attempt blocks new work but cannot rewrite earlier evidence.
        with store.edit() as state:
            p = state["profiles"][pid]
            from agent_monitor.accounts.codex_accounts import ActionError
            with self.assertRaises(ActionError):
                client_policy.bind(p, dict(who, account_id="user-B"), state["profiles"])
            self.assertTrue(p["conflict"])
        self.assertIsNone(sources().account)
        check(original, stale=True)
        self.kimi_session(source, "gap", rows=[self.kimi_step("gap")])
        check({**original, "gap": None}, stale=True)
        # No scan between the activity and re-verification.
        self.kimi_session(source, "unseen", rows=[self.kimi_step("unseen")])
        verify(LATER)
        self.assertEqual(sources().account, known)
        after = {**original, "gap": None, "unseen": None}
        check(after)
        new = self.kimi_session(source, "new", rows=[self.kimi_step("new", at=MILLIS + 7200000)])
        header, step = [json.loads(line) for line in new.read_text().splitlines()]
        self.dump(new, [dict(header, created_at=MILLIS + 7200000), step], lines=True)
        check({**after, "new": known})
        # Simulate a change between discovery and commit. Only changed work loses attribution.
        (source.home / "config.toml").write_text("different")
        self.kimi_session(source, rows=[self.kimi_step(), self.kimi_step("mixed", at=MILLIS + 7800000)])
        mixed = {**after, "new": known, "one": None}
        check(mixed, stale=True)
        verify("2026-12-01T05:00:00+00:00")
        sources()
        check(mixed)

    def verified_kimi_source(self, source_id, since):
        from agent_monitor import client_registry
        from agent_monitor.accounts import kimi_binding

        home = self.root / source_id
        home.mkdir()
        (home / "config.toml").touch()
        for folder in ("oauth", "credentials"):
            (home / folder).mkdir()
        identity = {"name": "A", "account_id": "id-A"}
        return client_registry.UsageSource(
            "kimi", source_id, home, identity, "scope-" + source_id,
            historical_account=identity, verified_since=since,
            verified_context=kimi_binding.context(home))

    def test_kimi_copied_session_cannot_bypass_verification(self):
        for copied in (False, True):
            for stale in (False, True):
                with self.subTest(copied=copied, stale=stale):
                    source_id = f"case-{copied}-{stale}"
                    source = self.verified_kimi_source(source_id, AT if stale else LATER)
                    home = source.home
                    self.sources.append(source)
                    path = self.kimi_session(source, source_id, rows=[self.kimi_step(source_id)])
                    if copied:
                        copy = home / "sessions" / "copy" / source_id / "agents" / "main" / "wire.jsonl"
                        copy.parent.mkdir(parents=True)
                        copy.write_bytes(path.read_bytes())
                    if stale:
                        (home / "config.toml").write_text("changed")
                    for options in ({"read_only": True}, {}, {"force_reload": True}):
                        entries = self.load(**options)
                        rows = [r for r in entries.session_metadata if r["session_id"] == source_id]
                        self.assertEqual(len(rows), 1)
                        self.assertEqual(sum(e.session_id == source_id for e in entries), 1)
                        self.assertIsNone(rows[0]["account"])

    def test_another_client_inventory_cannot_break_verified_kimi_history(self):
        from dataclasses import replace
        from agent_monitor.accounts import kimi_binding

        source = self.verified_kimi_source("managed-kimi", AT)
        home, account = source.home, source.account
        self.kimi_session(source)

        def inventory(source_errors):
            source_errors.append({"stage": "account_attribution", "category": "inventory",
                                  "agent_id": "grok", "error": "profile inventory unavailable: WrongOwner"})
            return [source]

        with mock.patch.object(native_sources, "usage_sources", side_effect=inventory):
            first = self.load()
        self.assertEqual(first.session_metadata[0]["account"], account)
        (home / "config.toml").write_text("change")
        self.sources.append(replace(source, verified_since=LATER, verified_context=kimi_binding.context(home)))
        for mode in ({"read_only": True}, {}, {"force_reload": True}):
            with self.subTest(mode=mode):
                self.assertEqual(self.load(**mode).session_metadata[0]["account"], account)

    def test_managed_renames_apply_only_to_previously_attributed_direct_sessions(self):
        from agent_monitor import client_registry
        from agent_monitor.accounts import client_accounts
        from agent_monitor.accounts.client_store import Store
        from agent_monitor.accounts.client_policy import bind

        registry = self.root / "profiles"
        manager = client_accounts.Manager(registry)
        self.addCleanup(manager.close)
        owner = "machine"
        store = Store(registry, client_registry.CLIENTS["kimi"], owner)
        def change(action, **fields):
            return manager.action(action, dict(fields, agent_id="kimi"), owner)

        @mock.patch.object(client_registry.hub_config, "local_machine", lambda: owner)
        def reload_sources():
            self.sources[:] = [s for s in client_registry.usage_sources(root=registry)
                               if s.agent_id == "kimi" and s.profile_id == pid]

        pid = change("add", name="old", region="global")["profile_id"]
        with store.edit() as state:
            bind(state["profiles"][pid], {"account_id": "same", "region": "global",
                 "service": "kimi-code"}, state["profiles"])
            self.verify_kimi(store, state["profiles"][pid])
        reload_sources()
        self.kimi_session(self.sources[0])
        first = self.load()
        self.assertEqual(first.session_metadata[0]["account"]["name"], "old")
        for before, after in (("old", "second"), ("second", "third")):
            change("set-name", profile_id=pid, expected=before, name=after)
        reload_sources()
        # Neither another home nor a later unrecorded name or subject change
        # may use evidence of old -> second -> third to claim this history.
        duplicate = self.source("kimi", profile="copy", account={"name": "third", "account_id": "same"})
        self.kimi_session(duplicate)
        self.assertIsNone(self.load(read_only=True).session_metadata[0]["account"])
        self.sources.remove(duplicate)
        for field, value in (("name", "out of band"), ("region", "mainland-cn"),
                             ("identity", {**store.read()["profiles"][pid]["identity"], "organization": "other"})):
            with self.subTest(field=field):
                with store.edit() as state:
                    before = state["profiles"][pid][field]
                    state["profiles"][pid][field] = value
                try:
                    reload_sources()
                    self.assertIsNone(self.load(read_only=True).session_metadata[0]["account"])
                finally:
                    with store.edit() as state:
                        state["profiles"][pid][field] = before
                    reload_sources()
        for mode in ({"read_only": True}, {}, {"force_reload": True}):
            current = self.load(**mode)
            self.assertEqual(current.session_metadata[0]["account"], {"name": "third", "account_id": "same"})
            self.assertEqual(list(current), list(first))
        with store.edit() as state:
            state["profiles"][pid]["name"] = "unverified change"
        reload_sources()
        self.assertIsNone(self.load().session_metadata[0]["account"])
        change("set-name", profile_id=pid, expected="unverified change", name="fourth")
        reload_sources()
        self.assertIsNone(self.load().session_metadata[0]["account"])

    def test_rename_retains_archived_children_and_wholly_archived_sessions(self):
        from agent_monitor import client_registry
        from agent_monitor.accounts.client_accounts import Manager
        from agent_monitor.accounts.client_store import Store
        from agent_monitor.accounts.client_policy import bind
        from agent_monitor.contracts.session import SessionIndex
        from agent_monitor.accounting.session_usage import entry_account, account_key

        root = self.root / "profiles"
        manager = Manager(root)
        self.addCleanup(manager.close)
        store = Store(root, client_registry.CLIENTS["kimi"], "test")
        pid = manager.action("add", dict(agent_id="kimi", name="first", region="global"), "test")["profile_id"]
        with store.edit() as state:
            bind(state["profiles"][pid], {"account_id": "same", "region": "global",
                 "service": "kimi-code"}, state["profiles"])
            self.verify_kimi(store, state["profiles"][pid])

        @mock.patch.object(client_registry.hub_config, "local_machine", lambda: store.owner)
        def reload_sources():
            self.sources[:] = [s for s in client_registry.usage_sources(root=root)
                               if s.agent_id == "kimi" and s.profile_id == pid]
        reload_sources()
        home = self.sources[0]
        older = self.kimi_session(home, "older", rows=[self.kimi_step("older")])
        self.kimi_session(home)
        child = self.kimi_session(home, agent="child", rows=[self.kimi_step("sub", agent="child")])
        original = self.load()
        self.assertEqual(len(original), 3)
        child.unlink()
        older.unlink()
        before = self.load()
        self.assertEqual(list(original), list(before))
        self.assertEqual(SessionIndex(before.session_metadata).status(("kimi", "one:child")), "linked")
        manager.action("set-name", dict(agent_id="kimi", profile_id=pid, name="second", expected="first"), "test")
        reload_sources()
        for mode in ({"read_only": True}, {}, {"force_reload": True}):
            with self.subTest(mode=mode):
                current = self.load(**mode)
                index = SessionIndex(current.session_metadata)
                self.assertEqual(index.root(("kimi", "one:child")), ("kimi", "one"))
                self.assertEqual(index.status(("kimi", "one:child")), "linked")
                self.assertEqual(list(current), list(original))
                self.assertEqual({entry_account(row, index) for row in current},
                                 {account_key("kimi", self.sources[0].account)})

    def test_legacy_group_waits_for_missing_members_and_full_discovery(self):
        from dataclasses import replace
        from agent_monitor.client_registry import UsageSource, label_fingerprint
        from agent_monitor.contracts.session import SessionIndex
        from agent_monitor.ingestion.usage_archive import UsageArchive

        old = {"name": "old", "account_id": "same"}
        home = UsageSource("kimi", "primary", self.root / "kimi", old)
        self.sources.append(home)
        self.kimi_session(home)
        child = self.kimi_session(home, agent="child", rows=[self.kimi_step("sub", agent="child")])
        original = self.load()
        archive = UsageArchive(self.root / "archive.sqlite3")

        def bindings():
            archive.read()
            return archive.session_profiles

        def check(label, **mode):
            current = self.load(**mode)
            self.assertEqual(list(current), list(original))
            self.assertEqual([row["account"]["name"] for row in current.session_metadata], [label, label])
            self.assertEqual(SessionIndex(current.session_metadata).root(("kimi", "one:child")), ("kimi", "one"))

        self.assertFalse(bindings())
        child.unlink()
        self.sources[0] = replace(home, account=dict(old, name="new"), rename_scope="verified",
                                  rename_fingerprints=(label_fingerprint("verified", "old"),))
        check("old", read_only=True)
        self.assertFalse(bindings())
        for mode in ({}, {"force_reload": True}):
            check("old", **mode)
            self.assertEqual(bindings(), {("kimi", "one"): "verified"})

        self.kimi_session(home, agent="child", rows=[self.kimi_step("sub", agent="child")])
        unreadable = self.source("kimi", profile="incomplete")
        self.dump(unreadable.home / "sessions", "a file, not a directory")
        check("old")
        self.assertEqual(bindings(), {("kimi", "one"): "verified"})
        self.sources.remove(unreadable)
        check("new", read_only=True)
        self.assertEqual(bindings(), {("kimi", "one"): "verified"})
        check("new")
        self.assertEqual(bindings(), {("kimi", "one"): "verified", ("kimi", "one:child"): "verified"})

    def test_new_child_on_resumed_legacy_group_waits_then_moves_with_parent(self):
        from dataclasses import replace
        from agent_monitor.client_registry import UsageSource, label_fingerprint
        from agent_monitor.contracts.session import SessionIndex

        old = {"name": "old", "account_id": "same"}
        home = UsageSource("kimi", "primary", self.root / "kimi", old)
        self.sources.append(home)
        self.kimi_session(home)
        archived = self.kimi_session(home, agent="child", rows=[self.kimi_step("sub", agent="child")])
        self.load()
        archived.unlink()
        self.sources[0] = replace(home, account=dict(old, name="new"), rename_scope="verified",
                                  rename_fingerprints=(label_fingerprint("verified", "old"),))

        # An independent profile with the same visible name and ID is not a
        # continuation in the original scope, even when it names this parent.
        other = replace(self.sources[0], profile_id="other", home=self.root / "other",
                        rename_scope="other", rename_fingerprints=(label_fingerprint("other", "old"),))
        self.sources.append(other)
        self.kimi_session(other, agent="elsewhere", rows=[self.kimi_step("separate", agent="elsewhere")])
        (other.home / "session_index.jsonl").unlink()
        preview = self.load(read_only=True)
        other_index = SessionIndex(preview.session_metadata)
        self.assertEqual(other_index.status(("kimi", "one:elsewhere")), "conflict")
        self.assertEqual(other_index.metadata[("kimi", "one:elsewhere")]["account"]["name"], "new")
        self.sources.remove(other)

        new_child = self.kimi_session(home, agent="worker", rows=[self.kimi_step("later", agent="worker")])

        def check(label, **mode):
            current = self.load(**mode)
            index = SessionIndex(current.session_metadata)
            self.assertEqual(len(current), 3)
            self.assertEqual(index.members(("kimi", "one")),
                             {("kimi", "one"), ("kimi", "one:child"), ("kimi", "one:worker")})
            self.assertEqual({r["account"]["name"] for r in current.session_metadata}, {label})

        for mode in ({"read_only": True}, {}, {"force_reload": True}):
            check("old", **mode)
        new_child.unlink()
        self.kimi_session(home, agent="child", rows=[self.kimi_step("sub", agent="child")])
        for mode in ({"read_only": True}, {}, {"force_reload": True}):
            check("new", **mode)

    def test_same_public_fields_in_another_scope_cannot_replace_a_binding(self):
        from dataclasses import replace
        from agent_monitor.client_registry import UsageSource
        from agent_monitor.ingestion.usage_archive import UsageArchive

        source = UsageSource("kimi", "one", self.root / "managed", {"name": "old", "account_id": "same"}, "first")
        self.sources.append(source)
        self.kimi_session(source)
        self.assertEqual(self.load().session_metadata[0]["account"], source.account)
        self.sources[0] = replace(source, rename_scope="another")
        for mode in ({"read_only": True}, {}, {"force_reload": True}):
            self.assertIsNone(self.load(**mode).session_metadata[0]["account"])
        self.sources[0] = source
        self.assertIsNone(self.load().session_metadata[0]["account"])
        archive = UsageArchive(self.root / "archive.sqlite3")
        archive.read()
        self.assertEqual(archive.session_profiles, {("kimi", "one"): "first"})

    def test_kimi_imported_usage_does_not_relabel_the_original_account(self):
        account = {"name": "A", "account_id": "A", "email": "a@example.invalid"}
        source = self.source("kimi", "first", account)
        self.kimi_session(source)
        self.assertEqual(self.load().session_metadata[0]["account"], account)
        second = self.source("kimi", "copy", dict(account, name="B", account_id="B"))
        self.kimi_session(second, "imported")
        for read_only in (False, False, True):
            entries = self.load(read_only=read_only)
            self.assertEqual(len(entries), 1)
            self.assertTrue(all(s["account"] is None for s in entries.session_metadata))
            self.assertTrue(any(e["stage"] == "account_attribution" for e in entries.source_errors))
        self.kimi_session(second, "imported", rows=[self.kimi_step(input_=90)])
        entries = self.load()
        self.assertEqual(entries[0].input_tokens, 10)
        self.assertTrue(all(s["account"] is None for s in entries.session_metadata))
        self.assertTrue(any(e["stage"] == "usage_observation" for e in entries.source_errors))

    def test_agy_cached_uncached_tokens_missing_coverage_and_metadata(self):
        source = self.source("agy")
        self.agy_session(source)
        self.agy_session(source, "two", rows=self.agy_rows(cache=0))
        self.agy_session(source, "unmeasured", rows=self.agy_rows(tokens=False))
        with contextlib.closing(sqlite3.connect(source.home / "conversation_summaries.db")) as conn, conn:
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, title TEXT, parent_conversation_id TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                         ("one", json.dumps(["file:///fixture/project"]), "Native title", ""))
        with mock.patch.object(self.loader, "enrichment_context", return_value={"blocked_paths": {}, "projects": {}, "metadata": {}}):
            entries = self.load(read_only=True)
        self.assertEqual(len(entries), 2)
        self.assertEqual(sum(e.input_tokens for e in entries), 20)
        self.assertEqual(sum(e.cache_read_tokens for e in entries), 50)
        self.assertEqual(sum(e.output_tokens for e in entries), 10)
        self.assertEqual(len(entries.session_metadata), 3)
        row = next(s for s in entries.session_metadata if s["session_id"] == "one")
        self.assertEqual((row["project"], row["title"], row["created_at"]), ("/fixture/project", "Native title", AT))
        self.assertTrue(any(e["stage"] == "usage_coverage" for e in entries.source_errors))

    def test_source_failure_retains_archive_and_private_text_is_not_persisted(self):
        source = self.source("kimi")
        path = self.kimi_session(source, rows=[self.kimi_step(), {"type": "context.append_message", "message": {"content": "DO_NOT_ARCHIVE"}}])
        self.assertEqual(len(self.load()), 1)
        path.write_text('{"DO_NOT_ARCHIVE":')
        failed = self.load()
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed.source_errors)
        self.assertNotIn(b"DO_NOT_ARCHIVE", (self.root / "archive.sqlite3").read_bytes())
        self.assertNotIn("DO_NOT_ARCHIVE", json.dumps(failed.source_errors))
        self.sources.clear()
        self.assertEqual(len(self.load()), 1)

    def test_account_conflict_stays_unknown_and_invalid_metadata_does_not_abort(self):
        account = {"name": "first", "account_id": "first", "email": "first@example.invalid"}
        source = self.source("grok", account=account)
        self.grok_session(source, "one", [self.grok_turn()])
        other = self.source("grok", "copy", dict(account, name="second", account_id="second"))
        self.grok_session(other, "one", [self.grok_turn()])
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries.session_metadata[0]["account"])
        self.sources.append(SimpleNamespace(agent_id="grok", home=source.home, account=None))
        scan = native_sources.discover([])
        self.assertTrue(any(s["account"] is None for s in scan.sessions))

    def test_discovery_preserves_account_without_inventing_email(self):
        account = {"name": "profile", "account_id": "known-id"}
        source = self.source("grok", "managed", account)
        self.grok_session(source, "one", [self.grok_turn()])
        self.assertEqual(native_sources.discover([]).sessions[0]["account"], account)

    def test_grok_cross_home_nested_ancestry_and_missing_parent(self):
        source = self.source("grok")
        imported = self.source("grok", "import")
        turn = self.grok_turn()
        self.grok_session(source, "parent", [turn])
        self.grok_session(source, "child", [turn], parent_session_id="parent", forked_at=LATER)
        self.grok_session(imported, "grandchild", [turn], parent_session_id="child", forked_at=LATER)
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].session_id, "parent")
        self.grok_session(imported, "missing", [turn, self.grok_turn(2, "2026-12-02T01:00:00+00:00")],
                          parent_session_id="unavailable", forked_at=LATER)
        entries = self.load()
        self.assertEqual(len(entries), 2)
        self.assertTrue(any("parent metadata is unavailable" in e["error"] for e in entries.source_errors))

    def test_invalid_session_metadata_does_not_abort_other_sources(self):
        source = self.source("grok")
        self.grok_session(source, "invalid", [self.grok_turn()], parent_session_id=42)
        kimi_source = self.source("kimi")
        self.kimi_session(kimi_source)
        entries = self.load()
        self.assertEqual([e.agent_id for e in entries], ["kimi"])
        self.assertTrue(any(r["session_id"] == "invalid" for r in entries.session_metadata))
        self.assertTrue(entries.source_errors)

    def test_incomplete_agy_observation_completes_without_double_count(self):
        source = self.source("agy")
        rows = self.agy_rows()
        rows[1].update(status="RUNNING", output_tokens=1)
        path = self.agy_session(source, rows=rows)
        entries = self.load()
        self.assertEqual(entries[0].usage_quality, "incomplete")
        rows[1].update(status="DONE", output_tokens=5)
        self.dump(path, rows, lines=True)
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0].output_tokens, entries[0].usage_quality), (5, "observed"))

    def test_agy_terminal_step_resolves_earlier_partial_record(self):
        from agent_monitor.contracts.source_errors import source_error_counts

        source = self.source("agy")
        header, final = self.agy_rows()
        early = dict(final, status="RUNNING", output_tokens=1)
        early.pop("model")
        path = self.agy_session(source, rows=[header, early])
        first = self.load()
        self.assertEqual(first[0].usage_quality, "incomplete")
        self.assertEqual(source_error_counts(first.source_errors).get("agy_usage"), 1)
        self.dump(path, [header, final], lines=True)
        for values in (self.load(), self.load(force_reload=True)):
            self.assertEqual([(e.model, e.output_tokens, e.usage_quality) for e in values],
                             [("agy-test", 5, "observed")])
            self.assertNotIn("agy_usage", source_error_counts(values.source_errors))
            self.assertFalse(any(x["stage"] == "usage_observation" for x in values.source_errors))

    def test_agy_upgrade_replays_settled_observation_already_in_file_cache(self):
        source = self.source("agy")
        header, final = self.agy_rows()
        path = self.agy_session(source, rows=[header, dict(final, status="RUNNING", model=None, output_tokens=1)])
        # Reproduce the old reader's two collections. The file has already
        # settled, but the archive rejected the newly supplied model.
        with mock.patch.object(native_sources, "reader_signatures", return_value={"agy": "old"}):
            self.assertEqual(self.load()[0].output_tokens, 1)
            self.dump(path, [header, final], lines=True)
            with mock.patch("parsers.native_usage._completes", return_value=False):
                old = self.load()
            self.assertEqual(old[0].output_tokens, 1)
            self.assertTrue(any(x["stage"] == "usage_observation" for x in old.source_errors))
        with contextlib.closing(sqlite3.connect(self.root / "archive.sqlite3")) as db:
            cached, = db.execute("SELECT entry FROM file_observations_v2").fetchone()
            self.assertEqual(json.loads(cached)["output_tokens"], 5)
        for force in (False, False, True):
            values = self.load(force_reload=force)
            self.assertEqual([(x.model, x.output_tokens, x.usage_quality) for x in values],
                             [("agy-test", 5, "observed")])
            self.assertFalse(any(x["stage"] == "usage_observation" for x in values.source_errors))

    def test_agy_settlement_checks_all_running_observations(self):
        from itertools import permutations
        header, final = self.agy_rows()
        early = dict(final, status="RUNNING", output_tokens=1, model=None)
        for later, conflict in ((dict(early, output_tokens=3), False), (dict(early, output_tokens=9), True),
                                (dict(early, model="another"), True), (dict(early, input_tokens=20), True)):
            for rows in permutations([early, later, final]):
                with self.subTest(rows=rows):
                    path = self.dump(self.root / "input.jsonl", [header, *rows], lines=True)
                    errors = []
                    entry, = agy.parse_file(path, session_id="one", source_errors=errors)
                    if conflict:
                        self.assertEqual({e["stage"] for e in errors}, {"usage_observation", "usage_coverage"})
                        self.assertEqual(entry.output_tokens, rows[0]["output_tokens"])
                        self.assertEqual(entry.usage_quality, "observed" if rows[0] == final else "incomplete")
                    else:
                        self.assertEqual((entry.output_tokens, entry.usage_quality, errors), (5, "observed", []))

    def test_agy_step_completion_is_independent_of_archive_and_input_order(self):
        header, final = self.agy_rows()
        early = dict(final, status="RUNNING", output_tokens=1)
        unnamed = dict(early, model=None)
        partial = dict(early)
        del partial["cache_read_tokens"]
        for record in (unnamed, early, partial):
            for rows in ([record, final], [final, record]):
                with self.subTest(rows=rows):
                    errors = []
                    path = self.dump(self.root / "example.jsonl", [header, *rows], lines=True)
                    values = agy.parse_file(path, session_id="one", source_errors=errors)
                    self.assertEqual([(e.model, e.output_tokens, e.usage_quality) for e in values],
                                     [("agy-test", 5, "observed")])
                    self.assertEqual(errors, [])

    def test_agy_missing_field_does_not_conceal_a_conflict(self):
        header, final = self.agy_rows()
        partial = dict(final, status="RUNNING")
        del partial["cache_read_tokens"]
        for row in (dict(partial, model="other"), dict(partial, output_tokens=9),
                    dict(partial, output_tokens=True), dict(partial, status="DONE"),
                    dict(partial, step_index=99)):
            with self.subTest(row=row):
                errors = []
                path = self.dump(self.root / "example.jsonl", [header, row, partial, final], lines=True)
                values = agy.parse_file(path, session_id="one", source_errors=errors)
                self.assertEqual([e.output_tokens for e in values], [5])
                self.assertTrue(any(x["stage"] == "usage_coverage" for x in errors))

    def test_agy_bad_response_keeps_prior_usage_and_coverage_warning(self):
        from agent_monitor.contracts.source_errors import source_error_counts

        source = self.source("agy")
        first, step = self.agy_rows()
        for change in (dict(output_tokens=-1), dict(step_index=True), dict(created_at="invalid")):
            self.agy_session(source, rows=[first, step, dict(dict(step, step_index=2), **change)])
            with self.subTest(change=change):
                entries = self.load()
                self.assertEqual([e.output_tokens for e in entries], [5])
                self.assertTrue(any(x["stage"] == "parse" for x in entries.source_errors))
                self.assertEqual(source_error_counts(entries.source_errors).get("agy_usage"), 1)

    def test_agy_conflicting_model_or_smaller_terminal_count_cannot_replace_usage(self):
        header, final = self.agy_rows()
        for first in (dict(final, status="RUNNING", model="other"),
                      dict(final, status="RUNNING", model=None, output_tokens=9)):
            path = self.dump(self.root / "example.jsonl", [header, first, final], lines=True)
            errors = []
            entries = agy.parse_file(path, session_id="one", source_errors=errors)
            self.assertEqual([(e.output_tokens, e.usage_quality) for e in entries],
                             [(first["output_tokens"], "incomplete")])
            self.assertTrue(any(x["stage"] == "usage_observation" for x in errors))
            self.assertTrue(any(x["stage"] == "usage_coverage" for x in errors))

    def test_invalid_text_record_does_not_hide_neighboring_steps(self):
        header, step = self.agy_rows()
        for path in (self.agy_session(self.source("agy"), rows=[header, step, dict(step, step_index=2)]),
                     self.kimi_session(self.source("kimi"), rows=[self.kimi_step(), self.kimi_step("two")])):
            head, tail = path.read_bytes().rsplit(b"\n", 2)[:2]
            path.write_bytes(head + b'\n{"private":"\xffDoNotLog"}\n' + tail + b"\n")
        for entries in (self.load(), self.load()):
            self.assertEqual(sorted((e.agent_id, e.output_tokens) for e in entries),
                             [("agy", 5), ("agy", 5), ("kimi", 3), ("kimi", 3)])
            self.assertEqual(sum(x["stage"] == "parse" for x in entries.source_errors), 2)
            self.assertNotIn("DoNotLog", str(entries.source_errors))

    def test_native_discovery_does_not_read_auth(self):
        source = self.source("grok")
        self.grok_session(source, "one", [self.grok_turn()])
        self.dump(source.home / "auth.json", {"secret": "DO_NOT_READ"})
        original = Path.open
        def guard(path, *args, **kwargs):
            if path.name == "auth.json":
                raise AssertionError("authentication is not a usage source")
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "open", guard):
            self.assertEqual(len(self.load()), 1)

    def test_agy_coverage_gap_is_cached_then_rechecked_when_source_changes(self):
        source = self.source("agy")
        path = self.agy_session(source, rows=self.agy_rows(tokens=False))
        first = self.load()
        self.assertTrue(first.source_errors)
        with mock.patch.object(agy, "parse_file", wraps=agy.parse_file) as parse:
            second = self.load()
            self.assertEqual(second.source_errors, first.source_errors)
            self.assertEqual(parse.call_count, 0)
        self.dump(path, self.agy_rows(), lines=True)
        self.assertEqual(len(self.load()), 1)

    def test_agy_wal_metadata_is_read_without_touching_source_files(self):
        source = self.source("agy")
        self.agy_session(source)
        db = source.home / "conversation_summaries.db"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, title TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('one', '[]', 'WAL title')")
            conn.commit()
            paths = [db, Path(str(db) + "-wal"), Path(str(db) + "-shm")]
            before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
            scan = native_sources.discover([])
            self.assertEqual(scan.sessions[0]["title"], "WAL title")
            self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}, before)

    def test_bad_source_does_not_stop_other_clients(self):
        broken = self.source("grok")
        (broken.home / "sessions").write_text("not a directory")
        working = self.source("kimi")
        self.kimi_session(working)
        entries = self.load()
        self.assertEqual(len(entries), 1)
        self.assertTrue(any(e["stage"] == "scan" for e in entries.source_errors))

    def test_agy_unchanged_metadata_avoids_copy_and_wal_change_refreshes(self):
        source = self.source("agy")
        self.agy_session(source)
        db = source.home / "conversation_summaries.db"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, title TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('one', '[]', 'first')")
            conn.commit()
            self.load()
            with mock.patch.object(native_sources, "_metadata_connection", wraps=native_sources._metadata_connection) as snapshot:
                self.load()
                self.assertEqual(snapshot.call_count, 0)
                conn.execute("UPDATE conversation_summaries SET title='changed'")
                conn.commit()
                entries = self.load()
                self.assertEqual(snapshot.call_count, 1)
                self.assertEqual(entries.session_metadata[0]["title"], "changed")


class NativeSourceGuardTests(unittest.TestCase):
    def test_runner_rejects_native_roots_and_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "isolated"
            home.mkdir()
            custom = root / "custom-grok"
            with mock.patch.dict(os.environ, GROK_HOME=str(custom)):
                env = run_checks.test_environment(home)
            roots = json.loads(env["AGENT_MONITOR_TEST_PROTECTED"])
            self.assertIn(str(custom), roots)
            for name in (".grok", ".kimi-code", ".gemini/antigravity-cli"):
                self.assertTrue(any(p.endswith(name) for p in roots))
            program = '''import json, os, sys
from pathlib import Path
roots=json.loads(os.environ['AGENT_MONITOR_TEST_PROTECTED'])
for root in roots:
 for event in ('open', 'os.scandir', 'sqlite3.connect'):
  try: sys.audit(event, str(Path(root)/'statistics.json'))
  except RuntimeError as exc: assert 'SOURCE_GUARD:' in str(exc)
  else: raise AssertionError(event)
Path(os.environ['HOME']).joinpath('synthetic').write_text('allowed')
print('guard passed')
'''
            result = subprocess.run([sys.executable, "-c", program], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("guard passed", result.stdout)
