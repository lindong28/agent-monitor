import contextlib
import http.client
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor.contracts.usage import LoadedEntries, UsageEntry
from agent_monitor.snapshots import generation, statistics_snapshot
import agent_monitor.views.query_view as query_view
from agent_monitor.accounting import rollup
from agent_monitor import http_server as server
from agent_monitor.snapshots.machine_config import Machine; from agent_monitor.snapshots.machine_config import machine_config_fingerprint
from tests.fixtures.rollup_snapshot import make_generation_meta, make_rollup_snapshot


class QueryViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.root = self.path / "generations"
        self.config = self.path / "machines.json"
        self.machine = Machine("node-b", "node-b", True)
        self.config.write_text(json.dumps({"machines": [self.machine.as_config_dict()], "retired_names": []}))
        self.view = query_view.QueryView(config_path=self.config, root=self.root)
        self.addCleanup(self.view.close)

    def publish(self, index, *, with_usage=False):
        db = make_rollup_snapshot(self.path / ("source%d.db" % index), index * 10)
        if with_usage:
            now = datetime(2026, 8, 4, 10, tzinfo=timezone.utc)
            entry = UsageEntry(now, "session-a", "m", "r", "gpt-5", index * 10, 2, 3, 4, 1.5, "repo", "codex")
            statistics_snapshot.write_snapshot(db, LoadedEntries([entry]), observed_at=now.isoformat())
        meta = make_generation_meta(
            db, "2026-08-04T12:%02d:00Z" % index,
            machine_config_fingerprint=machine_config_fingerprint(self.machine),
        )
        return generation.publish_generation("node-b", db, meta, root=self.root)

    def test_http_queries_reuse_prepared_admission_and_existing_aggregates(self):
        for index in (1, 2):
            current = self.publish(index)
            self.view.refresh()
            with mock.patch.object(server.COLLECTION, "query_view", self.view), mock.patch.object(server.COLLECTION, "request"),\
                    mock.patch.object(server.hub, "enabled", return_value=False),\
                    mock.patch.object(server.QUOTA_VIEW, "rate_limits", return_value={}),\
                    mock.patch.object(generation, "_validate_generation", side_effect=AssertionError("HTTP did validation")),\
                    mock.patch.object(generation, "generation_admission_snapshot", side_effect=AssertionError("HTTP did admission")):
                for repeat in (1, 2):
                    with self.subTest(generation=index, repeat=repeat):
                        result = server.pivot_endpoint({"range": ["all"], "group_by": ["none"], "metric": ["input"]})
                        self.assertEqual(result["rows"], [{"key": [], "value": index * 10}])
                        self.assertEqual(server.pivot_filters_endpoint({"range": ["all"]})["machine"], ["node-b"])
                        status = server.sync_status_endpoint({})
                        self.assertEqual(status["machines"][0]["generation_id"], current.meta["generation_id"])
                        overview = server.create_views().overview.read({"range": ["all"]})
                        self.assertEqual(overview["sync"]["coverage"], {"admitted": 1, "declared": 1})
                        self.assertEqual(overview["range"]["tokens"], index * 10 + 9)

    def test_overview_statistics_do_not_wait_for_quota_publication(self):
        current = self.publish(1)
        self.view.refresh()
        routes = server.create_routes(server.create_views())
        with mock.patch.object(server.COLLECTION, "query_view", self.view), \
                mock.patch.object(server.hub, "enabled", return_value=True), \
                mock.patch.object(server.QUOTA_VIEW, "rate_limits", side_effect=AssertionError), \
                mock.patch.object(server.QUOTA_VIEW, "observed", side_effect=AssertionError), \
                ThreadPoolExecutor(2) as pool:
            for path in ("/api/overview", "/api/overview/observed"):
                with self.subTest(path=path), server.COLLECTION.quota_refresh.condition:
                    data = pool.submit(routes[path], {"range": ["all"], "sync": ["0"],
                                                     "scope": ["statistics"]}).result(timeout=2)
                    self.assertEqual(data["range"]["tokens"], 19)
                    self.assertNotIn("rate_limits", data)
                    self.assertEqual(data["sync"]["machines"][0]["generation_id"], current.meta["generation_id"])
            self.publish(2)
            self.view.refresh()
            data = routes["/api/overview/observed"]({"range": ["all"], "scope": ["statistics"]})
            self.assertEqual(data["range"]["tokens"], 29)
            self.assertEqual(data["sync"]["machines"][0]["generation_id"], self.publish_meta_id(2))

    def test_overview_during_session_read_refresh_and_client_timeout(self):
        initial = self.publish(1, with_usage=True)
        self.view.refresh()
        views = server.create_views()
        views.sessions.generations = SimpleNamespace(generation_admission_snapshot=self.view.snapshot)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler, views=views)
        self.addCleanup(httpd.server_close)
        serving = threading.Thread(target=httpd.serve_forever, daemon=True)
        serving.start()
        self.addCleanup(serving.join, 3)
        self.addCleanup(httpd.shutdown)
        path = "/api/overview/observed?scope=statistics&sync=0&range=all"
        validation, reading, abandoned, release = (threading.Event() for _ in range(4))
        validate = generation._validate_generation
        rows = statistics_snapshot.admitted_usage_rows
        aggregate = views.overview._statistics

        def hold(signal):
            signal.set()
            if not release.wait(10):
                raise AssertionError("fixture did not release readers")

        def preparing(*args, **kwargs):
            hold(validation)
            return validate(*args, **kwargs)

        @contextlib.contextmanager
        def session_rows(*args, **kwargs):
            with rows(*args, **kwargs) as result:
                hold(reading)
                yield result

        def slow_first(*args):
            if not abandoned.is_set():
                hold(abandoned)
            return aggregate(*args)

        def check_read(snapshot, tokens):
            with contextlib.closing(http.client.HTTPConnection(*httpd.server_address, timeout=3)) as client:
                client.request("GET", path)
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                data = json.loads(response.read())
            self.assertEqual(data["range"]["tokens"], tokens)
            self.assertEqual(data["sync"]["machines"][0]["generation_id"], snapshot.meta["generation_id"])

        with mock.patch.object(server.COLLECTION, "query_view", self.view), \
                mock.patch.object(server.hub, "enabled", return_value=True), \
                mock.patch.object(server.hub_reads, "origin", return_value=None), ThreadPoolExecutor(2) as pool:
            check_read(initial, 19)
            replacement = self.publish(2, with_usage=True)
            with generation._READ_VALIDATIONS_LOCK:
                generation._READ_VALIDATIONS.clear()
            with mock.patch.object(statistics_snapshot, "admitted_usage_rows", session_rows), \
                    mock.patch.object(generation, "_validate_generation", preparing), \
                    mock.patch.object(views.overview, "_statistics", slow_first):
                try:
                    sessions = pool.submit(views.sessions.list, {"range": ["all"], "sync": ["0"]})
                    self.assertTrue(reading.wait(3))
                    refresh = pool.submit(self.view.refresh)
                    self.assertTrue(validation.wait(3))
                    with contextlib.closing(http.client.HTTPConnection(*httpd.server_address, timeout=3)) as client:
                        client.request("GET", path)
                        self.assertTrue(abandoned.wait(3))
                        client.sock.settimeout(0.05)
                        with self.assertRaises(TimeoutError):
                            client.getresponse()
                    check_read(initial, 19)
                finally:
                    release.set()
                self.assertEqual(len(sessions.result(timeout=3)), 1)
                refresh.result(timeout=3)
            check_read(replacement, 29)

    def test_local_identity_probe_does_not_block_other_readers(self):
        current = self.publish(1)
        manager = server.quota_sync.Manager(self.path / "quota.json")
        entered, release = threading.Event(), threading.Event()

        def identity():
            entered.set()
            if not release.wait(5):
                raise AssertionError("identity not released")
            return "different-source"

        record = {"codex": {"managed_accounts": [{"account_profile": "monitor-test"}]}}
        with mock.patch("agent_monitor.quota.quota_service.read_cache", return_value=record), \
                mock.patch.object(generation, "self_certified_host_identity", side_effect=identity), \
                ThreadPoolExecutor(2) as pool:
            merging = pool.submit(manager.merge, current, self.machine)
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(pool.submit(manager.status).result(timeout=1)["running"])
            finally:
                release.set()
            result = merging.result(timeout=2)
        self.assertFalse(result.get("codex", {}).get("managed_accounts"))
        self.assertIn("不一致", manager.status()["cache_error"])

    def test_old_readers_keep_leases_across_refresh_and_gc(self):
        first = self.publish(1)
        self.view.refresh()
        with self.view.snapshot() as admission:
            self.publish(2)
            self.publish(3)
            self.view.refresh()
            generation.gc_generations("node-b", root=self.root)
            self.assertTrue(first.db_path.exists())
            with rollup.use_admitted_generations(admission.admitted):
                self.assertEqual(rollup.query_grouped([], "input")["rows"][0]["value"], 10)
        generation.gc_generations("node-b", root=self.root)
        self.assertFalse(first.db_path.exists())
        with self.view.snapshot() as admission:
            self.assertEqual(admission.admitted[0].meta["generation_id"], self.publish_meta_id(3))

    def publish_meta_id(self, index):
        return generation.build_generation_meta(self.path / ("source%d.db" % index),
            machine_config_fingerprint=machine_config_fingerprint(self.machine),
            source_host_identity="host-v1:" + "5" * 64, aliases=[], rate_limits={},
            exporter_commit="a" * 40, generated_at="2026-08-04T12:%02d:00Z" % index)["generation_id"]

    def test_preparation_does_not_block_current_readers(self):
        first = self.publish(1)
        self.view.refresh()
        self.publish(2)
        with generation._READ_VALIDATIONS_LOCK:
            generation._READ_VALIDATIONS.clear()
        entered, release = threading.Event(), threading.Event()
        validate = generation._validate_generation

        def paused(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("preparation not released")
            return validate(*args, **kwargs)

        with mock.patch.object(generation, "_validate_generation", side_effect=paused), ThreadPoolExecutor(2) as pool:
            preparing = pool.submit(self.view.refresh)
            try:
                self.assertTrue(entered.wait(2))
                def read():
                    with self.view.snapshot() as admission:
                        return admission.admitted[0].meta["generation_id"]
                self.assertEqual(pool.submit(read).result(timeout=1), first.meta["generation_id"])
            finally:
                release.set()
            preparing.result(timeout=3)

    def test_configuration_change_and_snapshot_mutation_fail_closed_then_recover(self):
        first = self.publish(1)
        self.view.refresh()
        original = self.config.read_text()
        self.config.write_text(original.replace('"ssh_host": "node-b"', '"ssh_host": "other"'))
        with self.assertRaises(query_view.ViewUnavailable):
            with self.view.snapshot():
                pass
        self.view.refresh()
        with self.view.snapshot() as admission:
            self.assertEqual(admission.records[0].exclusion_reason, "machine_config_fingerprint")
        self.config.write_text(original)
        self.view.refresh()
        with first.db_path.open("ab") as handle:
            handle.write(b"tampered")
        with self.assertRaises(query_view.ViewUnavailable):
            with self.view.snapshot():
                pass
        self.view.refresh()
        with self.view.snapshot() as admission:
            self.assertFalse(admission.records[0].admitted)
            self.assertEqual(admission.records[0].exclusion_reason, "digest")

    def test_build_failure_is_unavailable_and_close_releases_active_reader_later(self):
        self.publish(1)
        self.view.refresh()
        with mock.patch.object(generation, "generation_admission_snapshot", side_effect=ValueError("config unavailable")):
            with self.assertRaises(ValueError):
                self.view.refresh()
        with self.assertRaises(query_view.ViewUnavailable):
            with self.view.snapshot():
                pass
        self.view.refresh()
        with self.view.snapshot() as admission:
            lease = admission.admitted[0]._lease
            self.view.close()
            self.assertFalse(lease.closed)
        self.assertTrue(lease.closed)
