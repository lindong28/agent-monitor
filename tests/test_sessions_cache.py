from agent_monitor.snapshots import statistics_snapshot
import tempfile
import unittest
import json
import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor.contracts.usage import LoadedEntries
from agent_monitor.snapshots import exporter
from agent_monitor.snapshots import generation
from agent_monitor.snapshots.machine_config import Machine
from parsers import UsageEntry
from agent_monitor.views.session_cache import SessionCache
from agent_monitor.views.conversation_cache import ConversationCache
from agent_monitor.contracts.session import codex_metadata
from agent_monitor import http_server as server
from agent_monitor.snapshots import sync


NOW = datetime(2026, 10, 19, 7, tzinfo=timezone.utc)


class Clock(datetime):
    value = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.value.astimezone(tz)


class SessionsCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.serial = 0
        self.base = UsageEntry(NOW - timedelta(hours=1), "session", "message", "request", "A",
                               10, 2, 0, 0, None, "repo", "codex")
        self.entries = LoadedEntries([self.base, replace(self.base, session_id="second", model="B",
                                                        message_id="second", cost_usd=0)])
        self.currents = [self.publish("one", self.entries), self.publish("two", self.entries)]
        Clock.value = NOW
        self.view = server.create_views().sessions
        self.view.clock = lambda: Clock.now().astimezone()
        for patcher in (mock.patch.object(server, "datetime", Clock),
                        mock.patch.object(server.hub, "enabled", return_value=True),
                        mock.patch.object(server.hub, "is_hub", return_value=True),
                        mock.patch.object(server.COLLECTION, "request"),
                        mock.patch.object(server.generation, "generation_admission_snapshot")):
            value = patcher.start()
            self.addCleanup(patcher.stop)
        value.return_value.__enter__.side_effect = lambda: SimpleNamespace(admitted=self.currents)
        self.query = {"range": ["30d"], "with_filters": ["1"], "sync": ["0"]}

    def publish(self, host, entries):
        self.serial += 1
        bundle = self.root / str(self.serial)
        with mock.patch.object(exporter, "exporter_version", return_value="a" * 40):
            manifest = exporter.export_bundle(self.root / (host + ".db"), bundle,
                entries_loader=lambda: entries, rate_limits={},
                source_host_identity="host-v1:" + "1" * 64,
                generated_at=(NOW + timedelta(seconds=self.serial)).isoformat(), rollup_now=lambda: NOW)
        current = sync.install_export_bundle(Machine(host, host, False), bundle,
            expected_manifest=manifest, root=self.root / "generations", accept_first_use=True)
        current.close()
        current = generation.read_current_generation(host, root=self.root / "generations")
        self.addCleanup(current.close)
        return current

    def assert_uncached_equal(self, query, actual):
        with mock.patch.object(self.view, "session_cache", SessionCache(max_entries=0)),\
             mock.patch.object(self.view.conversation_cache, "read", return_value=None):
            self.assertEqual(actual, self.view.list(query))

    def test_two_http_servers_own_session_and_network_caches(self):
        import http.client
        import threading
        from agent_monitor.views.network import NetworkReport

        services = [server.create_views(), server.create_views()]
        for label, views in zip(("first", "second"), services):
            views.sessions.clock = lambda: Clock.now().astimezone()
            views.network = NetworkReport(
                runner=mock.Mock(return_value=SimpleNamespace(
                    returncode=0, stdout=json.dumps({"verdict": label}))),
                child_environment=lambda env: {}, hostname=lambda: "fixture-host")
        servers = [server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler, views=views)
                   for views in services]
        threads = [threading.Thread(target=httpd.serve_forever, daemon=True) for httpd in servers]

        def request(index, path, method="GET"):
            httpd = servers[index]
            conn = http.client.HTTPConnection(*httpd.server_address, timeout=3)
            try:
                host = "%s:%s" % httpd.server_address
                headers = {"Origin": "http://" + host, "X-Agent-Monitor": "action"}
                conn.request(method, path, headers=headers)
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())
            finally:
                conn.close()

        for thread in threads:
            thread.start()
        try:
            with mock.patch.object(statistics_snapshot, "admitted_usage_rows",
                                   wraps=statistics_snapshot.admitted_usage_rows) as read:
                path = "/api/sessions?range=30d&with_filters=1&sync=0"
                first = request(0, path)
                self.assertEqual(read.call_count, 2)
                self.assertEqual(request(0, path), first)
                self.assertEqual(read.call_count, 2)
                self.assertEqual(request(1, path), first)
                self.assertEqual(read.call_count, 4)
                # Disable only the response caches. Each service retains its
                # own grouped conversations; validation still reads raw rows,
                # while payload decoding and grouping remain reusable.
                for views in services:
                    views.sessions.session_cache = SessionCache(max_entries=0)
                with mock.patch.object(statistics_snapshot, "decode_usage_payloads",
                                       wraps=statistics_snapshot.decode_usage_payloads) as decode:
                    for index in range(2):
                        self.assertEqual(request(index, path), first)
                    decode.assert_not_called()
                self.assertEqual(read.call_count, 8)
            for index, label in enumerate(("first", "second")):
                self.assertEqual(request(index, "/api/network")["verdict"], label)
                self.assertEqual(request(index, "/api/network?force=1", "POST")["verdict"], label)
                services[index].network.runner.assert_called_once()
            self.assertIsNot(services[0].sessions.conversation_cache, services[1].sessions.conversation_cache)
        finally:
            for httpd in servers:
                httpd.shutdown()
                httpd.server_close()
            for thread in threads:
                thread.join(2)
                self.assertFalse(thread.is_alive())

    def test_reuse_keeps_responses_independent_and_only_changed_source_rebuilds(self):
        with mock.patch.object(statistics_snapshot, "admitted_usage_rows", wraps=statistics_snapshot.admitted_usage_rows) as read:
            first = self.view.list(self.query)
            first["sessions"][0]["model"] = "mutation"
            first["filters"]["model"].append("mutation")
            second = self.view.list(self.query)
            self.assertNotEqual("mutation", second["sessions"][0]["model"])
            self.assertNotIn("mutation", second["filters"]["model"])
            self.assertEqual(read.call_count, 2)
            Clock.value += timedelta(minutes=1)
            self.assertEqual(second, self.view.list(self.query))
            self.assertEqual(read.call_count, 2)
            self.currents[0] = self.publish("one", LoadedEntries([*self.entries,
                replace(self.base, session_id="new", message_id="new", timestamp=NOW)]))
            changed = self.view.list(self.query)
            self.assertEqual(read.call_count, 3)
            self.assertEqual(len(changed["sessions"]), len(second["sessions"]) + 1)
        self.assert_uncached_equal(self.query, changed)
        self.currents.pop()
        self.assertTrue(all(row["machine"] == "one" for row in self.view.list(self.query)["sessions"]))

    def test_query_dimensions_and_global_sort_match_uncached_results(self):
        queries = [self.query, {**self.query, "agent": ["codex"]},
                   {**self.query, "model": ["B"]}, {**self.query, "project": ["repo"]},
                   {**self.query, "cost_status": ["unknown"]},
                   {**self.query, "machine": ["one", "two"]},
                   {**self.query, "machine": ["two", "one"]},
                   {**self.query, "sort": ["cost"], "order": ["asc"]},
                   {"range": ["all"]},
                   {"range": ["custom"], "start": ["2026-10-18"], "end": ["2026-10-19"]}]
        for query in queries:
            with self.subTest(query=query):
                first = self.view.list(query)
                with mock.patch.object(statistics_snapshot, "admitted_usage_rows", side_effect=AssertionError("unexpected repeated decode")):
                    self.assertEqual(first, self.view.list(query))
                self.assert_uncached_equal(query, first)

    def test_all_history_filters_do_not_decode_unrelated_agent_events(self):
        acct = {"name": "Only here", "account_id": "known"}
        def identity(agent, sid, project):
            return dict(codex_metadata(sid, "cli"), agent_id=agent, project=project, account=acct)

        selected = replace(self.base, agent_id="kimi", model="selected", message_id="selected")
        other = replace(self.base, agent_id="grok", project="repo-two", model="other")
        self.currents = [self.publish("one", LoadedEntries(
            [*self.entries, selected, other, replace(other, message_id="again")],
            session_metadata=[identity("grok", "session", "metadata is stale"),
                              identity("agy", "missing", "metadata only")])),
            self.publish("two", LoadedEntries([*self.entries, replace(selected, project="remote")]))]
        query = {"range": ["all"], "machine": ["one"], "agent": ["kimi"], "with_filters": ["1"]}
        with mock.patch.object(statistics_snapshot, "_usage_entry", wraps=statistics_snapshot._usage_entry) as decode:
            actual = self.view.list(query)
            self.assertEqual(decode.call_count, 1)
        self.assert_uncached_equal(query, actual)
        self.assertEqual(len(actual["sessions"]), 1)
        self.assertEqual(actual["filters"]["machine"], ["one", "two"])
        self.assertIn("metadata only", actual["filters"]["project"])
        self.assertNotIn("metadata is stale", actual["filters"]["project"])
        self.assertIn("remote", actual["filters"]["project"])
        self.assertIn("other", actual["filters"]["model"])
        self.assertIn('["grok","Only here","known"]', actual["filters"]["account"])
        for extra in ({"agent": ["agy", "grok"]}, {"cost_status": ["unknown"]},
                      {"agent": ["none"]}, {"model": ["B"]}, {"machine": ["two"]}):
            changed = {**query, **extra}
            self.assert_uncached_equal(changed, self.view.list(changed))

    def test_dated_agent_filters_read_only_selected_payloads_and_keep_window_options(self):
        def event(agent, name, at, **kw):
            return replace(self.base, agent_id=agent, session_id=name, project=name, timestamp=at,
                           message_id=name, **kw)

        def meta(sid):
            return dict(codex_metadata(sid, "cli"), agent_id="grok", project="stale-" + sid,
                        created_at=(NOW - timedelta(hours=2)).isoformat())

        before_day = NOW - timedelta(hours=16)
        start = NOW - timedelta(hours=15)
        later = NOW + timedelta(minutes=1)
        rows = [event("grok", "yesterday", before_day), event("kimi", "target", NOW),
                event("grok", "at-start", start), event("agy", "at-end", NOW),
                event("grok", "future", later), event("grok", "too-old", NOW - timedelta(days=4))]
        self.currents = [self.publish("owner", LoadedEntries(rows,
            session_metadata=[meta(k) for k in ("yesterday", "future", "missing", "too-old")])),
            self.publish("peer", LoadedEntries([event("kimi", "remote", NOW)]))]
        query = dict(self.query, range=["1d"], machine=["owner"], agent=["kimi"])
        with mock.patch.object(statistics_snapshot, "_usage_entry", wraps=statistics_snapshot._usage_entry) as decode:
            actual = self.view.list(query)
            self.assertEqual(decode.call_count, 1)
        self.assert_uncached_equal(query, actual)
        self.assertEqual([row["project"] for row in actual["sessions"]], ["target"])
        self.assertEqual(set(actual["filters"]["project"]),
                         {"at-start", "at-end", "target", "remote", "stale-missing", "stale-too-old"})
        Clock.value = later
        updated = self.view.list(query)
        self.assertIn("future", updated["filters"]["project"])
        self.assert_uncached_equal(query, updated)
        for options in ({"range": ["30d"]}, {"agent": ["grok", "agy"]}, {"machine": ["peer"]},
                        {"agent": ["other"]}, {"agent": ["grok"], "project": ["at-start"]},
                        {"range": ["custom"], "start": ["2026-10-19"], "end": ["2026-10-19"]}):
            other = {**query, **options}
            self.assert_uncached_equal(other, self.view.list(other))

    def test_new_generation_decodes_only_changed_conversation(self):
        self.view.list(self.query)
        self.currents[0] = self.publish("one", LoadedEntries([*self.entries,
            replace(self.base, session_id="new", message_id="new", timestamp=NOW)]))
        with mock.patch.object(statistics_snapshot, "_usage_entry",
                               wraps=statistics_snapshot._usage_entry) as decode:
            actual = self.view.list(self.query)
            self.assertEqual(decode.call_count, 1)
        self.assert_uncached_equal(self.query, actual)

    def test_old_event_and_root_metadata_changes_rebuild_only_affected_groups(self):
        metadata = [codex_metadata("session", "cli", title="original"),
                    codex_metadata("child", {"subagent": {"thread_spawn": {"parent_thread_id": "session"}}}),
                    codex_metadata("second", "cli")]
        entries = LoadedEntries([*self.entries, replace(self.base, session_id="child", message_id="child")],
                                session_metadata=metadata)
        self.currents = [self.publish("one", entries)]
        self.view.list(self.query)
        entries[2] = replace(entries[2], cost_usd=3., input_tokens=20)
        self.currents = [self.publish("one", entries)]
        with mock.patch.object(statistics_snapshot, "_usage_entry", wraps=statistics_snapshot._usage_entry) as decode:
            changed = self.view.list(self.query)
            self.assertEqual(decode.call_count, 2)
        self.assert_uncached_equal(self.query, changed)
        metadata[0] = codex_metadata("session", "cli", title="renamed")
        metadata[1] = codex_metadata("child", {"subagent": {"thread_spawn": {"parent_thread_id": "second"}}})
        entries.session_metadata = metadata
        self.currents = [self.publish("one", entries)]
        changed = self.view.list(self.query)
        self.assertEqual(next(r for r in changed["sessions"] if r["session_id"] == "session")["title"], "renamed")
        self.assert_uncached_equal(self.query, changed)

    def test_cache_uses_current_first_visible_positions_for_stable_ties(self):
        ignored = replace(self.base, session_id="a", message_id="ignored", model="hidden", cost_usd=0)
        a = replace(ignored, message_id="a", model="visible")
        b = replace(a, session_id="b", message_id="b")
        query = {**self.query, "model": ["visible"], "sort": ["cost"]}
        self.currents = [self.publish("ties", LoadedEntries([ignored, b, a]))]
        first = self.view.list(query)
        self.assertEqual([r["session_id"] for r in first["sessions"]], ["b", "a"])
        self.currents = [self.publish("ties", LoadedEntries([ignored, a, b]))]
        with mock.patch.object(statistics_snapshot, "_usage_entry", wraps=statistics_snapshot._usage_entry) as decode:
            second = self.view.list(query)
            self.assertEqual(decode.call_count, 0)
        self.assertEqual([r["session_id"] for r in second["sessions"]], ["a", "b"])
        self.assert_uncached_equal(query, second)

    def change_payload(self, transform):
        # Simulate a newly admitted signature, including direct-publication data
        # which the normal importer would reject before it reaches this reader.
        current = self.currents[0]
        with closing(sqlite3.connect(current.db_path)) as conn:
            position, payload = conn.execute("SELECT position,payload FROM statistics_usage ORDER BY position LIMIT 1").fetchone()
            conn.execute("UPDATE statistics_usage SET payload=? WHERE position=?", (transform(payload), position))
            conn.commit()
        stat = current.db_path.stat()
        self.currents[0] = replace(current, _signature=(stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        self.addCleanup(self.currents[0].close)

    def test_changed_invalid_metadata_is_not_hidden_by_conversation_cache(self):
        self.currents = self.currents[:1]
        self.view.list(self.query)
        self.change_payload(lambda raw: json.dumps({**json.loads(raw), "service_context": "invalid"}))
        with self.assertRaises(statistics_snapshot.StatisticsSnapshotError):
            self.view.list(self.query)

    def test_duplicate_identity_never_inherits_a_same_root_suitability_proof(self):
        metadata = [codex_metadata(sid, "cli") for sid in ("r", "other")]
        metadata += [codex_metadata(sid, {"subagent": {"thread_spawn": {"parent_thread_id": "r"}}}) for sid in ("a", "b")]
        self.currents = [self.publish("duplicate", LoadedEntries([
            replace(self.base, session_id="b")], session_metadata=metadata))]
        self.change_payload(lambda raw: '{"session_id":"a",' + raw[1:])
        with mock.patch.object(statistics_snapshot, "read_admitted_usage", wraps=statistics_snapshot.read_admitted_usage) as fallback:
            first = self.view.list(self.query)
            self.assertEqual(fallback.call_count, 1)
        self.assertEqual(first["sessions"][0]["session_id"], "r")
        with closing(sqlite3.connect(self.currents[0].db_path)) as conn:
            for position, raw in conn.execute("SELECT position,payload FROM statistics_sessions").fetchall():
                row = json.loads(raw)
                if row["session_id"] == "b":
                    row["parent_session_id"] = "other"
                    conn.execute("UPDATE statistics_sessions SET payload=? WHERE position=?", (json.dumps(row), position))
            conn.commit()
        self.change_payload(lambda raw: raw)
        second = self.view.list(self.query)
        self.assertEqual(second["sessions"][0]["session_id"], "other")
        self.assert_uncached_equal(self.query, second)

    def test_large_integers_and_escaped_surrogate_identity_preserve_python_values(self):
        self.currents = self.currents[:1]
        self.change_payload(lambda raw: json.dumps({**json.loads(raw), "session_id": "surrogate-\ud800", "input_tokens": 2 ** 80}))
        first = self.view.list(self.query)
        row = next(r for r in first["sessions"] if r["session_id"] == "surrogate-\ud800")
        self.assertEqual(row["tokens"], 2 ** 80 + 2)
        self.change_payload(lambda raw: raw)
        self.assertEqual(first, self.view.list(self.query))
        self.assert_uncached_equal(self.query, first)

    def test_conversation_retention_limits_do_not_truncate_results(self):
        for cache in (ConversationCache(max_entries=1), ConversationCache(max_bytes=1)):
            with mock.patch.object(self.view, "conversation_cache", cache),\
                 mock.patch.object(self.view, "session_cache", SessionCache(max_entries=0)):
                first = self.view.list(self.query)
                self.assertEqual(first, self.view.list(self.query))
                self.assertLessEqual(len(cache._items), cache.max_entries)
                self.assertLessEqual(cache._bytes, cache.max_bytes)
                self.assert_uncached_equal(self.query, first)

    def test_legacy_statistics_versions_match_the_original_reader(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                self.currents = [self.publish("legacy-" + str(version), self.entries)]
                with closing(sqlite3.connect(self.currents[0].db_path)) as conn:
                    meta = json.loads(conn.execute("SELECT payload FROM statistics_meta").fetchone()[0])
                    meta["version"] = version
                    if version < 3:
                        meta.pop("usage_quality_counts")
                        for position, raw in conn.execute("SELECT position,payload FROM statistics_usage").fetchall():
                            row = json.loads(raw)
                            for key in ("usage_quality", "service_context", "cost_provenance"):
                                row.pop(key)
                            conn.execute("UPDATE statistics_usage SET payload=? WHERE position=?", (json.dumps(row), position))
                    if version == 1:
                        meta["gateway"] = {}
                        for name in ("statistics_requests", "statistics_attempts"):
                            conn.execute(f"CREATE TABLE {name} (position INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
                    conn.execute("DROP TABLE statistics_sessions")
                    conn.execute("UPDATE statistics_meta SET payload=?", (json.dumps(meta),))
                    conn.commit()
                first = self.view.list(self.query)
                self.change_payload(lambda raw: raw)
                self.assertEqual(first, self.view.list(self.query))
                self.assert_uncached_equal(self.query, first)

    def test_future_records_clock_rollback_and_midnight_never_return_stale_window(self):
        self.currents = [self.publish("future", LoadedEntries([self.base,
            replace(self.base, message_id="future", timestamp=NOW + timedelta(minutes=1))]))]
        first = self.view.list(self.query)
        Clock.value += timedelta(minutes=2)
        second = self.view.list(self.query)
        self.assertEqual(second["sessions"][0]["tokens"], first["sessions"][0]["tokens"] * 2)
        for instant in (NOW, NOW + timedelta(hours=10), NOW + timedelta(days=1), NOW + timedelta(days=30)):
            Clock.value = instant
            self.assert_uncached_equal(self.query, self.view.list(self.query))

    def test_admission_error_and_closed_lease_cannot_be_hidden_by_cache(self):
        self.view.list(self.query)
        with mock.patch.object(server.generation, "generation_admission_snapshot", side_effect=ValueError("invalid admission")):
            with self.assertRaises(ValueError):
                self.view.list(self.query)
        self.currents[0].close()
        with self.assertRaises(statistics_snapshot.StatisticsSnapshotError):
            self.view.list(self.query)

    def test_parallel_misses_and_hits_produce_independent_equal_results(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.view.list(self.query), range(6)))
        self.assertTrue(all(result == results[0] for result in results))
        results[0]["sessions"].clear()
        self.assertTrue(results[1]["sessions"])
        self.assert_uncached_equal(self.query, results[1])

    def test_entry_and_encoded_byte_limits_evict_without_truncating_response(self):
        current = self.currents[0]
        cache = SessionCache(max_entries=1, max_bytes=100)
        cache.put(current, {}, None, [], {"rows": ["small"]})
        cache.put(current, {"agent": ["codex"]}, None, [], {"rows": ["other"]})
        self.assertIsNone(cache.get(current, {}, None))
        self.assertEqual(cache.get(current, {"agent": ["codex"]}, None), {"rows": ["other"]})
        cache.put(current, {}, None, [], {"rows": ["x" * 101]})
        self.assertIsNone(cache.get(current, {}, None))
        self.assertLessEqual(cache._bytes, 100)
        with mock.patch.object(self.view, "session_cache", SessionCache(max_bytes=1)):
            self.assert_uncached_equal(self.query, self.view.list(self.query))


if __name__ == "__main__":
    unittest.main()
