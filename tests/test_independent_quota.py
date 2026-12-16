from component_fixtures import reset_collection
import copy
import tempfile
import threading
import unittest
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor.quota import quota_sync
from agent_monitor import http_server as server
from agent_monitor.snapshots.machine_config import Machine


class IndependentQuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "quota.json"
        self.machine = Machine("mini", "mini-alias", False)
        self.block = {"account_id": "workspace", "account_label": "one@example.test",
                      "updated_at": "2026-10-11T00:00:00Z", "seven_day_pct": 20,
                      "refresh_error": None, "signed_out": False}
        self.current = SimpleNamespace(host="mini", meta={"source_host_identity": "source-a",
            "rate_limits": {p: copy.deepcopy(self.block) for p in ("claude", "codex")}})

    def payload(self, **updates):
        block = {**self.block, "updated_at": "2026-10-11T01:00:00Z", "seven_day_pct": 80, **updates}
        return {"schema_version": 1, "source_host_identity": "source-a",
                "exporter_commit": "a" * 40, "rate_limits": {"claude": block, "codex": block}}

    def run_query(self, manager, payload=None, error=None):
        def run(machines, complete):
            complete(self.machine.name, payload, error)
        with mock.patch.object(quota_sync, "run_queries", side_effect=run):
            ticket = manager.request([self.machine])
            self.assertTrue(manager.wait(ticket, timeout=2))

    def test_new_reading_survives_old_statistics_and_restart(self):
        manager = quota_sync.Manager(self.path)
        self.run_query(manager, self.payload())
        for source in (manager, quota_sync.Manager(self.path)):
            result = source.merge(self.current, self.machine)
            self.assertEqual(result["codex"]["seven_day_pct"], 80)
            self.assertEqual(result["codex"]["updated_at"], "2026-10-11T01:00:00Z")
        self.assertEqual(self.current.meta["rate_limits"]["codex"]["seven_day_pct"], 20)

    def test_native_access_follows_the_observation_through_hub_merge_and_restart(self):
        from agent_monitor.quota.quota_view import QuotaView

        admission = SimpleNamespace(admitted=[self.current], config=SimpleNamespace(by_name={"mini": self.machine}))
        snapshot = self.current.meta["rate_limits"]["codex"]
        snapshot.update(quota_observation={"source": "active_query", "observed_at": self.block["updated_at"]},
                        reading_plan="pro", credential_plan="team", codex_quota_available=True)
        for prior, latest in ((True, False), (False, True), (True, True), (False, False), (False, None)):
            with self.subTest(prior=prior, latest=latest):
                path = self.path.with_name(f"{prior}-{latest}.json")
                manager = quota_sync.Manager(path)
                snapshot.update(ordinary_usage_allowed=prior, spend_control_reached=not prior,
                                rate_limit_reached_type=None if prior else "usage_limit_reached")
                response = self.payload()
                reading = dict(response["rate_limits"]["codex"])
                response["rate_limits"]["codex"] = reading
                reading["quota_observation"] = {"source": "active_query", "observed_at": reading["updated_at"]}
                if latest is not None:
                    reading.update(codex_quota_available=True, ordinary_usage_allowed=latest,
                                   spend_control_reached=False, reading_plan="plus")
                self.run_query(manager, response)
                for late_return in (False, True):
                    if late_return:
                        older = self.payload(refresh_error="timeout")
                        older["rate_limits"]["codex"] = dict(snapshot, refresh_error="timeout")
                        self.run_query(manager, older)
                    loaded = quota_sync.Manager(path)
                    with mock.patch("agent_monitor.quota.quota_view.hub.enabled", return_value=True):
                        entry = QuotaView(mock.Mock(), loaded).live_from_admission(admission)["codex"]["accounts"][0]
                    self.assertEqual(entry["updated_at"], reading["updated_at"])
                    self.assertEqual(entry["seven_day_used_pct"], 80)
                    self.assertIs(entry.get("quota_usage_denied"), None if latest is None else not latest)
                    self.assertNotIn("spend_control_reached", entry)
                    self.assertNotIn("rate_limit_reached_type", entry)
                    self.assertEqual(entry.get("reading_plan"), reading.get("reading_plan"))
                    self.assertIs(snapshot["ordinary_usage_allowed"], prior)

    def test_same_active_observation_survives_legacy_blocked_cache_without_permissions(self):
        # Older Hubs retained the windows on a blocked attempt but lost the access flags.
        snapshot = self.current.meta["rate_limits"]["codex"]
        snapshot.update(quota_observation={"source": "active_query", "observed_at": self.block["updated_at"]},
                        codex_quota_available=True, spend_control_reached=True, ordinary_usage_allowed=False)
        missing = dict(snapshot, query_state="blocked", refresh_error="blocked", codex_quota_available=None,
                       spend_control_reached=None, ordinary_usage_allowed=None)
        for first, second in ((missing, None), (snapshot, missing), (missing, snapshot)):
            with self.subTest(first=first.get("query_state"), repeated=bool(second)):
                self.path.unlink(missing_ok=True)
                manager = quota_sync.Manager(self.path)
                for block in (first, second):
                    if block is not None:
                        response = self.payload()
                        response["rate_limits"]["codex"] = block.copy()
                        self.run_query(manager, response)
                loaded = quota_sync.Manager(self.path)
                merged = loaded.merge(self.current, self.machine)["codex"]
                self.assertIs(merged["spend_control_reached"], True)
                self.assertIs(merged["ordinary_usage_allowed"], False)
                if second is missing or second is None:
                    self.assertEqual(merged["refresh_error"], "blocked")
                if second is not None:
                    self.assertIs(loaded.records["mini"]["payload"]["rate_limits"]["codex"]["spend_control_reached"], True)
        for change in ({"seven_day_pct": 42}, {"seven_day_resets_at": 1800000000}):
            self.path.unlink(missing_ok=True)
            manager = quota_sync.Manager(self.path)
            response = self.payload()
            response["rate_limits"]["codex"] = dict(missing, **change)
            self.run_query(manager, response)
            self.assertIsNone(manager.merge(self.current, self.machine)["codex"].get("spend_control_reached"))

    def test_codex_newer_event_is_not_out_ranked_by_active_query_metadata(self):
        manager = quota_sync.Manager(self.path)
        self.current.meta["rate_limits"]["codex"]["quota_observation"] = {
            "source": "active_query", "observed_at": self.block["updated_at"]}
        incoming = self.payload()
        self.run_query(manager, incoming)
        self.assertEqual(manager.merge(self.current, self.machine)["codex"]["seven_day_pct"], 20)
        incoming["rate_limits"]["codex"]["quota_observation"] = {
            "source": "codex_session", "observed_at": incoming["rate_limits"]["codex"]["updated_at"],
            "managed_account": {"account_id": "workspace", "email": "one@example.test", "private_since": "2025-01-01T00:00:00Z"}}
        self.run_query(manager, incoming)
        self.assertEqual(manager.merge(self.current, self.machine)["codex"]["seven_day_pct"], 80)

    def test_codex_latest_check_owns_entire_outcome_independent_of_reading(self):
        # A previous manual query and the next scheduled failure can legitimately
        # share a reading. A newer log reading may also arrive between attempts.
        early, late = "2026-10-11T01:00:01Z", "2026-10-11T02:00:00Z"
        success = dict(query_state="succeeded", refresh_error=None, refresh_attempted_at=early)
        pause = dict(query_state="paused", refresh_error="held", refresh_pause={"id": "hold"},
                     pre_pause_query={"query_state": "failed"}, refresh_attempted_at=late)
        skipped = dict(query_state="skipped", refresh_error="route changed",
                       refresh_attempted_at=early, refresh_skip={"checked_at": late})
        recovery = dict(success, refresh_attempted_at="2026-10-11T03:00:00Z")
        for before, after in ((success, pause), (success, skipped), (pause, recovery)):
            for scheduled_wins in (True, False):
                with self.subTest(state=after["query_state"], scheduled=scheduled_wins):
                    manager = quota_sync.Manager(self.path)
                    current = copy.deepcopy(self.current)
                    base = current.meta["rate_limits"]["codex"]
                    base.update(after if scheduled_wins else before)
                    current.meta["generated_at"] = "2026-10-11T05:00:00Z"
                    payload = self.payload(**(before if scheduled_wins else after))
                    self.run_query(manager, payload)
                    manager.records["mini"]["attempted_at"] = "2026-10-11T04:00:00Z"
                    result = manager.merge(current, self.machine)["codex"]
                    for field in ("refresh_error", "refresh_pause", "pre_pause_query", "refresh_skip",
                                  "query_state", "refresh_attempted_at"):
                        self.assertEqual(result.get(field), after.get(field), field)
                    self.assertEqual(result["seven_day_pct"], 80)

    def test_equal_checks_follow_latest_publication_across_profiles_even_after_sync_failure(self):
        stamp = "2026-10-11T02:00:00Z"
        pause = dict(refresh_attempted_at=stamp, refresh_error="hold", refresh_pause={"scope": "provider"},
                     pre_pause_query={"query_state": "succeeded"}, query_state="paused")
        released = dict(refresh_attempted_at=stamp, refresh_error=None, query_state="succeeded")
        for earlier, later in ((pause, released), (released, pause)):
            for newer in ("statistics", "query", "failed_sync"):
                with self.subTest(newer=newer, state=later["query_state"]):
                    manager = quota_sync.Manager(self.path)
                    current = copy.deepcopy(self.current)
                    base = current.meta["rate_limits"]["codex"]
                    base.update(earlier if newer == "query" else later)
                    base["managed_accounts"] = [dict(base, account_profile="work")]
                    current.meta["generated_at"] = "2026-10-11T04:00:00Z"
                    remote = later if newer == "query" else earlier
                    payload = self.payload(**remote, managed_accounts=[dict(self.block, **remote, account_profile="work")])
                    self.run_query(manager, payload)
                    record = manager.records["mini"]
                    record["attempted_at"] = "2026-10-11T03:00:00Z" if newer == "statistics" else "2026-10-11T05:00:00Z"
                    if newer == "failed_sync":
                        record["error"] = "transport"
                    result = manager.merge(current, self.machine)["codex"]
                    for owner in (result, result["managed_accounts"][0]):
                        for field in ("query_state", "refresh_pause", "pre_pause_query"):
                            self.assertEqual(owner.get(field), later.get(field), field)
                    self.assertEqual(result["refresh_error"], record["error"] or later["refresh_error"])

    def test_signed_out_outcome_does_not_depend_on_fallback_reading_age(self):
        for observed_at in ("2026-10-11T00:00:00Z", "2026-10-10T23:00:00Z"):
            with self.subTest(observed_at=observed_at):
                self.path.unlink(missing_ok=True)
                manager = quota_sync.Manager(self.path)
                self.run_query(manager, self.payload(updated_at=observed_at, signed_out=True, seven_day_pct=10))
                result = manager.merge(self.current, self.machine)["codex"]
                self.assertTrue(result["signed_out"])
                self.assertEqual(result["updated_at"], self.block["updated_at"])
                self.assertEqual(result["seven_day_pct"], 20 if observed_at < self.block["updated_at"] else 10)

    def test_failure_retains_observation_and_success_clears_failure(self):
        manager = quota_sync.Manager(self.path)
        self.run_query(manager, self.payload())
        self.run_query(manager, error="query timed out")
        result = manager.merge(self.current, self.machine)["codex"]
        self.assertEqual(result["seven_day_pct"], 80)
        self.assertEqual(result["updated_at"], "2026-10-11T01:00:00Z")
        self.assertIn("query timed out", result["refresh_error"])
        self.run_query(manager, self.payload())
        self.assertIsNone(manager.merge(self.current, self.machine)["codex"]["refresh_error"])

    def test_provider_failure_with_older_fallback_retains_latest_whole_reading(self):
        manager = quota_sync.Manager(self.path)
        self.run_query(manager, self.payload(five_hour_pct=None))
        self.run_query(manager, self.payload(updated_at="2026-10-10T00:00:00Z",
            seven_day_pct=10, five_hour_pct=50, refresh_error="provider timeout"))
        result = manager.merge(self.current, self.machine)["codex"]
        self.assertEqual(result["seven_day_pct"], 80)
        self.assertIsNone(result["five_hour_pct"])
        self.assertEqual(result["updated_at"], "2026-10-11T01:00:00Z")
        self.assertEqual(result["refresh_error"], "provider timeout")

    def test_later_snapshot_success_supersedes_old_failure(self):
        manager = quota_sync.Manager(self.path)
        self.run_query(manager, self.payload())
        self.run_query(manager, error="old timeout")
        manager.records["mini"]["attempted_at"] = "2026-10-11T01:30:00Z"
        self.current.meta["rate_limits"]["codex"].update(updated_at="2026-10-11T02:00:00Z", seven_day_pct=90)
        result = manager.merge(self.current, self.machine)["codex"]
        self.assertEqual(result["seven_day_pct"], 90)
        self.assertIsNone(result["refresh_error"])

    def test_new_published_state_replaces_old_skipped_query_without_new_quota(self):
        skipped = (
            "本轮前序机器查询异常；本机尚未尝试，请先核对原始失败。",
            "本轮前序机器查询异常；本机尚未尝试。触发原因：first / paused",
        )
        for message in skipped:
            for signed_out, error in ((True, None), (False, "本机已暂停该服务的自动请求；暂停标识：fixture")):
                with self.subTest(message=message, signed_out=signed_out):
                    manager = quota_sync.Manager(self.path)
                    self.run_query(manager, self.payload())
                    self.run_query(manager, error=message)
                    manager.records["mini"]["attempted_at"] = "2026-10-11T01:30:00Z"
                    quota_sync.write_message(self.path, {"version": 1, "machines": manager.records})
                    current = copy.deepcopy(self.current)
                    current.meta["generated_at"] = "2026-10-11T02:00:00Z"
                    for provider in ("claude", "codex"):
                        current.meta["rate_limits"][provider].update(signed_out=signed_out, refresh_error=error)
                    for source in (manager, quota_sync.Manager(self.path)):
                        for block in source.merge(current, self.machine).values():
                            self.assertEqual(block["signed_out"], signed_out)
                            self.assertEqual(block["refresh_error"], error)
                            self.assertEqual(block["updated_at"], "2026-10-11T01:00:00Z")
                            self.assertEqual(block["seven_day_pct"], 80)
                        self.assertEqual(source.records["mini"]["error"], message)

    def test_published_state_does_not_erase_actual_failures_or_identity_checks(self):
        skipped = "本轮前序机器查询异常；本机尚未尝试，请先核对原始失败。"
        for case in ("older", "equal", "unknown", "transport", "provider", "success", "source", "account"):
            with self.subTest(case=case):
                manager = quota_sync.Manager(self.path)
                payload = self.payload(refresh_error="real provider failure" if case == "provider" else None)
                self.run_query(manager, payload)
                if case not in ("provider", "success"):
                    self.run_query(manager, error="real transport failure" if case == "transport" else skipped)
                manager.records["mini"]["attempted_at"] = "2026-10-11T01:30:00Z"
                current = copy.deepcopy(self.current)
                current.meta["generated_at"] = {"older": "2026-10-11T01:00:00Z", "equal": "2026-10-11T01:30:00Z"}.get(case, "2026-10-11T02:00:00Z")
                for block in current.meta["rate_limits"].values():
                    block.update(signed_out=case != "unknown", refresh_error=None)
                    if case == "unknown":
                        block.pop("refresh_error")
                    if case == "account":
                        block["account_label"] = "changed@example.test"
                if case == "source":
                    current.meta["source_host_identity"] = "other-source"
                result = manager.merge(current, self.machine)["codex"]
                if case == "source":
                    self.assertIn("来源身份", result["refresh_error"])
                elif case == "provider":
                    self.assertEqual(result["refresh_error"], "real provider failure")
                elif case == "success":
                    self.assertFalse(result["signed_out"])
                    self.assertIsNone(result["refresh_error"])
                else:
                    self.assertEqual(result["refresh_error"], "real transport failure" if case == "transport" else skipped)
                    self.assertFalse(result["signed_out"])

    def test_signed_out_claude_pause_follows_latest_owner_snapshot_without_reusing_old_reading(self):
        manager = quota_sync.Manager(self.path)
        old = self.payload(account_id=None, account_label=None, signed_out=True, query_state="paused",
                           refresh_error="pause A", refresh_pause={"id": "A", "subscription_confirmation":
                               {"state": "no_subscription", "source": "user_confirmed",
                                "account_id": "former", "confirmed_at": "2026-10-10T00:00:00Z"}})
        self.run_query(manager, old)
        record = manager.records["mini"]
        current = copy.deepcopy(self.current)
        current.meta["generated_at"] = "2026-10-11T02:00:00Z"
        for pause_id in ("A", "B", None):
            owner = {"signed_out": True, "refresh_error": None}
            if pause_id:
                owner.update(query_state="paused", refresh_pause={"id": pause_id}, refresh_error="owner pause " + pause_id)
            current.meta["rate_limits"]["claude"] = owner
            for attempt, sync_error in (("2026-10-11T01:30:00Z", None),
                                        ("2026-10-11T02:30:00Z", "transport failed")):
                with self.subTest(pause_id=pause_id, sync_error=sync_error):
                    record.update(attempted_at=attempt, error=sync_error)
                    result = manager.merge(current, self.machine)["claude"]
                    expected = {**owner, "refresh_error": sync_error, "signed_out": False} if sync_error else owner
                    self.assertEqual(result, expected)
            # A genuinely newer owner result in the quota channel also wins as a whole.
            record.update(attempted_at="2026-10-11T02:30:00Z", error=None)
            self.assertEqual(manager.merge(current, self.machine)["claude"], old["rate_limits"]["claude"])

    def test_repeated_requests_share_active_round_without_tail_retry(self):
        manager = quota_sync.Manager(self.path)
        entered, release = threading.Event(), threading.Event()
        calls = []
        def run(machines, complete):
            calls.append(machines)
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(2))
            complete("mini", self.payload(), None)
        with mock.patch.object(quota_sync, "run_queries", side_effect=run):
            first = manager.request([self.machine])
            self.assertTrue(entered.wait(1))
            manager.request([self.machine])
            last = manager.request([self.machine])
            self.assertFalse(manager.wait(last, timeout=.01))
            release.set()
            self.assertTrue(manager.wait(last, timeout=2))
        self.assertEqual(len(calls), 1)
        self.assertEqual(first, last)
        self.assertEqual(manager.status()["completed"], last)

    def test_shutdown_closes_admission_and_drains_owned_worker(self):
        manager = quota_sync.Manager(self.path)
        entered, release = threading.Event(), threading.Event()
        def run(machines, complete):
            entered.set()
            release.wait(2)
            raise RuntimeError("terminated")
        with mock.patch.object(quota_sync, "run_queries", side_effect=run),\
                mock.patch.object(quota_sync.sync_process, "shutdown", side_effect=release.set):
            manager.request([self.machine])
            self.assertTrue(entered.wait(1))
            manager.shutdown()
        self.assertFalse(manager.thread.is_alive())
        with self.assertRaises(RuntimeError):
            manager.request([self.machine])

    def test_source_alias_and_account_mismatch_do_not_reassign_readings(self):
        for changed in ("source", "alias", "account"):
            with self.subTest(changed=changed):
                manager = quota_sync.Manager(self.path)
                payload = self.payload()
                machine = self.machine
                if changed == "source": payload["source_host_identity"] = "source-b"
                if changed == "account":
                    payload = self.payload(account_label="two@example.test")
                self.run_query(manager, payload)
                if changed == "alias": machine = Machine("mini", "new-host", False)
                result = manager.merge(self.current, machine)["codex"]
                self.assertEqual(result["account_label"], "one@example.test")
                self.assertEqual(result["seven_day_pct"], 20)

    def test_query_starts_while_existing_statistics_round_is_busy(self):
        reset_collection()
        manager = quota_sync.Manager(self.path)
        entered, release = threading.Event(), threading.Event()
        def run(machines, complete):
            entered.set()
            release.wait(2)
            complete("mini", self.payload(), None)
        try:
            with mock.patch.object(server.COLLECTION, "quota_refresh", manager),\
                    mock.patch.object(server.hub, "enabled", return_value=True),\
                    mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(machines=[self.machine])),\
                    mock.patch.object(quota_sync, "run_queries", side_effect=run):
                server.COLLECTION._state["running"] = True
                receipt = server.refresh_endpoint({"ack": ["1"]})
                self.assertTrue(entered.wait(1), "quota waited for the active statistics round")
                self.assertTrue(receipt["queued_refresh"])
                self.assertTrue(manager.status()["running"])
                release.set()
                self.assertTrue(manager.wait(1, timeout=2))
        finally:
            release.set()
            reset_collection()

    def test_supervised_protocol_streams_results_and_rejects_incomplete_exit(self):
        real_popen = subprocess.Popen
        valid = {"machine": "mini", "payload": self.payload(), "error": None}
        for messages, succeeds in (([valid, {"done": True}], True),
                                   ([valid], False), ([valid, valid, {"done": True}], False)):
            with self.subTest(messages=len(messages), succeeds=succeeds):
                code = "import sys;sys.stdin.readline();" + ";".join(
                    "print(%r,flush=True)" % json.dumps(m) for m in messages)
                def launch(*args, **kwargs):
                    return real_popen([sys.executable, "-c", code], **kwargs)
                events = []
                with mock.patch.object(quota_sync.sync_process.subprocess, "Popen", side_effect=launch):
                    if succeeds:
                        quota_sync.run_queries([self.machine], lambda *args: events.append(args))
                        self.assertEqual(events, [("mini", self.payload(), None)])
                    else:
                        with self.assertRaises((RuntimeError, ValueError)):
                            quota_sync.run_queries([self.machine], lambda *args: events.append(args))
                self.assertFalse(quota_sync.sync_process._active)
