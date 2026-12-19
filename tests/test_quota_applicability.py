"""Account applicability uses isolated files and never accesses providers."""
import dataclasses
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

from agent_monitor.quota import quota_service
from agent_monitor.quota import quota_applicability as qa
from agent_monitor.quota import quota_refresh
from agent_monitor import http_server as server
from agent_monitor.quota.account_memory import account_memory_entry
from agent_monitor.accounts import upstream_controls
from parsers import RateLimits
from parsers.accounts import Account


class QuotaApplicabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = qa.Store(self.root / "state")
        for module in (quota_service, quota_refresh):
            patcher = mock.patch.object(module, "ROOT", self.root)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(server.ACCOUNT_MEMORY, "path", self.root / "state/account_memory.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = datetime.now(timezone.utc)
        self.confirmed = (self.now - timedelta(hours=1)).isoformat()
        self.account = Account("fixture-account", "fixture@example.test")

    def entry(self, source="active_query", **updates):
        value = dict(account_id="fixture-account", account_label="fixture@example.test",
                     account_state="known", account_plan="default_claude_max_20x", machines=["fixture"],
                     reading_from="fixture", five_hour_used_pct=7, seven_day_used_pct=8,
                     five_hour_resets_at=(self.now + timedelta(hours=2)).timestamp(),
                     seven_day_resets_at=(self.now + timedelta(days=2)).timestamp(),
                     updated_at=self.now.isoformat(), refresh_error=None,
                     quota_observation={"source": source, "observed_at": self.now.isoformat()})
        value.update(updates)
        return value

    def project(self, entry):
        data = {"claude": {"accounts": [entry], "refresh_errors": []}}
        server.QUOTA_VIEW.apply_applicability(data)
        return entry

    def test_observed_overview_and_collection_apply_newer_confirmation_without_persisting(self):
        import contextlib
        note = dict(state="no_subscription", source="user_confirmed", confirmed_at=self.confirmed)
        def limits(*args, **kwargs):
            return {"claude": {"accounts": [self.entry(subscription_confirmation=note)], "refresh_errors": []}}
        def files():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()}
        view = server.QUOTA_VIEW
        with mock.patch.object(view, "live_from_admission", side_effect=limits), \
                mock.patch.object(server.COLLECTION, "admission", side_effect=lambda: contextlib.nullcontext(None)), \
                mock.patch.object(server.COLLECTION, "status", return_value={}):
            for prior in (False, True):
                if prior:
                    self.store.confirm("claude", self.account.account_id, (self.now - timedelta(days=1)).isoformat())
                start = files()
                diagnostic = server.ROUTES["/api/collection/observed"]({})["rate_limits"]
                for data in (view.observed(None), diagnostic):
                    account = data["claude"]["accounts"][0]
                    self.assertEqual(account["quota_status"], "no_subscription")
                    self.assertEqual(account["subscription_confirmation"]["confirmed_at"], self.confirmed)
                    self.assertIsNone(account["five_hour_used_pct"])
                self.assertEqual(files(), start)
            server.ROUTES["/api/collection"]({})
            self.assertEqual(self.store.get("claude", self.account.account_id)["confirmed_at"], self.confirmed)
            self.assertNotEqual(files(), start)


    def test_confirmed_no_subscription_survives_reload_and_passive_new_reading(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        self.assertIsNotNone(qa.Store(self.root / "state").get("claude", self.account.account_id))
        entry = self.project(self.entry("claude_statusline"))
        self.assertEqual(entry["quota_status"], "no_subscription")
        self.assertIsNone(entry["seven_day_used_pct"])
        self.assertIsNone(entry["updated_at"])
        self.assertEqual(entry["last_observation"]["seven_day_used_pct"], 8)

    def test_legacy_time_never_looks_like_recent_quota(self):
        entry = self.project(self.entry(quota_observation=None))
        self.assertEqual(entry["quota_status"], "unverified")
        self.assertIsNone(entry["updated_at"])
        self.assertEqual(entry["last_observation"]["recorded_at"], self.now.isoformat())
        self.assertIsNone(entry["last_observation"]["observed_at"])

    def test_403_is_not_subscription_evidence(self):
        entry = self.project(self.entry(quota_access_refused=True, refresh_error="refused"))
        self.assertEqual(entry["quota_status"], "access_denied")
        self.assertIsNone(self.store.get("claude", self.account.account_id))

    def test_new_active_current_query_restores_but_old_or_expired_does_not(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        for kind in ("old", "expired", "empty", "passive", "failed"):
            entry = self.entry()
            if kind == "old":
                entry["quota_observation"]["observed_at"] = (self.now - timedelta(days=1)).isoformat()
            elif kind == "expired":
                entry.update(five_hour_resets_at=1, seven_day_resets_at=2)
            elif kind == "empty":
                entry.update(five_hour_used_pct=None, seven_day_used_pct=None)
            elif kind == "passive":
                entry["quota_observation"]["source"] = "claude_statusline"
            else:
                entry["refresh_error"] = "refused"
            with self.subTest(kind=kind):
                self.assertFalse(self.store.restore("claude", self.account.account_id, entry))
                self.assertEqual(self.project(entry)["quota_status"], "no_subscription")
        entry = self.entry()
        self.assertEqual(self.project(dict(entry))["quota_status"], "no_subscription")
        self.assertTrue(self.store.restore("claude", self.account.account_id, entry))
        self.assertEqual(self.project(dict(entry))["quota_status"], "current")

    def test_confirmed_account_skips_child_without_clearing_provider_pause(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        controls = upstream_controls.Controls(self.root / "state/upstream_controls")
        lease = controls.acquire("claude")
        lease.pause("quotaRefreshFailed")
        lease.close()
        pause = controls.read("claude")["pause"]
        with mock.patch.object(quota_refresh.subprocess, "Popen") as spawn:
            with self.assertRaises(quota_refresh.NoSubscription):
                quota_refresh.load_rate_limits("claude", self.account)
            with self.assertRaises(quota_refresh.RefreshError):
                quota_refresh.load_rate_limits("claude", Account("other"))
        spawn.assert_not_called()
        self.assertEqual(controls.read("claude")["pause"], pause)

    def test_export_does_not_query_confirmed_account(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        with mock.patch.object(quota_service.accounts, "claude_account", return_value=self.account),\
                mock.patch.object(quota_service.accounts, "codex_account", return_value=None),\
                mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=RateLimits(7, 1, 8, 2)),\
                mock.patch.object(quota_service.codex, "load_rate_limits", return_value=None),\
                mock.patch.object(quota_service.quota_refresh, "load_rate_limits", side_effect=quota_refresh.NotSignedIn("fixture")) as query:
            value = quota_service.rate_limits(refresh=True)["claude"]
        self.assertEqual(value["subscription_confirmation"]["state"], "no_subscription")
        self.assertIsNone(value["refresh_error"])
        self.assertEqual([call.args[0] for call in query.call_args_list], ["codex"])

    def test_expired_single_window_is_not_current_but_other_window_can_be(self):
        entry = self.project(self.entry(five_hour_resets_at=1))
        self.assertEqual(entry["quota_status"], "current")
        self.assertIsNone(entry["five_hour_used_pct"])
        self.assertEqual(entry["seven_day_used_pct"], 8)

    def test_bad_state_is_not_silently_replaced(self):
        self.store.path.parent.mkdir(parents=True)
        self.store.path.write_text("bad")
        with self.assertRaises(ValueError):
            self.store.confirm("claude", self.account.account_id)
        self.assertEqual(self.store.path.read_text(), "bad")
        self.assertEqual(self.project(self.entry())["quota_status"], "unverified")

    def test_trusted_observation_replaces_false_recent_memory_preserving_legacy(self):
        legacy = self.entry(updated_at=(self.now + timedelta(days=1)).isoformat(), quota_observation=None)
        server.ACCOUNT_MEMORY.upsert({"claude": {"accounts": [legacy]}}, expected_delete_epoch=0)
        new = self.entry()
        server.ACCOUNT_MEMORY.upsert({"claude": {"accounts": [new]}}, expected_delete_epoch=0)
        state, payload = server.ACCOUNT_MEMORY.read()
        self.assertEqual(state, "valid")
        record = payload["accounts"]["claude:fixture-account"]
        self.assertEqual(record["observed_at"], self.now.isoformat())
        self.assertEqual(record["legacy_observation"]["observed_at"], legacy["updated_at"])
        server.ACCOUNT_MEMORY.upsert({"claude": {"accounts": [legacy]}}, expected_delete_epoch=0)
        self.assertEqual(server.ACCOUNT_MEMORY.read()[1], payload)

    def test_recovery_receipt_survives_expiry_passive_replacement_and_reload(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        self.assertTrue(self.store.restore("claude", self.account.account_id, self.entry()))
        self.assertEqual(self.project(self.entry())["quota_status"], "current")
        receipt = self.store.get("claude", self.account.account_id)
        self.assertEqual(receipt["restored_at"], self.now.isoformat())
        self.assertEqual(self.project(self.entry("claude_statusline", five_hour_resets_at=1, seven_day_resets_at=2))["quota_status"], "historical")
        with self.assertRaises(ValueError):
            self.store.confirm("claude", self.account.account_id, self.confirmed)
        self.store.confirm("claude", self.account.account_id, (self.now + timedelta(seconds=1)).isoformat())
        self.assertEqual(self.project(self.entry())["quota_status"], "no_subscription")

    def test_signed_out_claude_pause_matches_only_confirmed_account(self):
        from types import SimpleNamespace
        from parsers import codex_profiles

        controls = upstream_controls.Controls(self.root / "state/upstream_controls")
        fingerprint = quota_refresh.account_fingerprint("claude", self.account)
        lease = controls.acquire("claude")
        lease.pause("quotaRefreshFailed", failure={"stage": "quota_read", "http_status": 403,
                                                  "account_fingerprint": fingerprint})
        lease.close()
        original_pause = controls.read("claude")["pause"]
        def export_and_project(account=None, older_query=None, sync_error=None):
            from agent_monitor.quota import quota_sync
            from agent_monitor import hub_config
            with mock.patch.object(codex_profiles, "session_links") as links, \
                    mock.patch.object(quota_service, "managed_codex_rate_limits", return_value=[]), \
                    mock.patch.object(quota_service.accounts, "claude_account", return_value=account), \
                    mock.patch.object(quota_service.accounts, "codex_account", return_value=None), \
                    mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=None), \
                    mock.patch.object(quota_service.codex, "load_rate_limits", return_value=None):
                links.return_value.errors = []
                result = quota_service.rate_limits(refresh=False, root=self.root)
            machine = SimpleNamespace(ssh_host="fixture", is_self=False)
            manager = quota_sync.Manager(self.root / "quota_sync.json")
            if older_query:
                manager.records["fixture"] = {"ssh_host": "fixture", "attempted_at": self.confirmed,
                    "error": sync_error, "payload": {"rate_limits": {"claude": older_query}, "source_host_identity": "fixture"}}
            snapshot = {"rate_limits": result, "source_host_identity": "fixture", "generated_at": self.now.isoformat()}
            admission = SimpleNamespace(admitted=[SimpleNamespace(host="fixture", meta=snapshot)],
                                        config=SimpleNamespace(by_name={"fixture": machine}))
            with mock.patch.object(hub_config, "enabled", return_value=True), mock.patch.object(server.QUOTA_VIEW, "quota_refresh", manager):
                projected = server.QUOTA_VIEW.live_from_admission(admission)
            server.QUOTA_VIEW.apply_applicability(projected)
            return result["claude"], projected["claude"]

        self.store.confirm("claude", "different-account", self.confirmed)
        self.assertEqual(len(export_and_project()[1]["refresh_errors"]), 1)
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        block, view = export_and_project()
        self.assertTrue(block["signed_out"])
        self.assertFalse(block.get("account_id"))
        self.assertEqual(view["accounts"], [])
        self.assertEqual(view["refresh_errors"], [])
        self.assertEqual(view["historical_query_failures"][0]["pause"]["id"], original_pause["id"])
        self.assertEqual(view["historical_query_failures"][0]["account_id"], self.account.account_id)
        self.assertEqual(view["signed_out_machines"], ["fixture"])
        self.assertEqual(view["unavailable_reason"], "没有机器登录 claude，没有配额可报。")
        self.assertEqual(controls.read("claude")["pause"], original_pause)
        self.assertEqual(len(export_and_project(Account("another-login"))[1]["refresh_errors"]), 1)
        legacy_query = {**block, "refresh_pause": {"id": original_pause["id"]}}
        self.assertEqual(export_and_project(older_query=legacy_query)[1]["refresh_errors"], [])
        transport_failure = export_and_project(older_query=block, sync_error="transport failed")[1]
        self.assertEqual([failure["reason"] for failure in transport_failure["refresh_errors"]], ["transport failed"])
        self.assertTrue(self.store.restore("claude", self.account.account_id, self.entry()))
        self.assertEqual(len(export_and_project()[1]["refresh_errors"]), 1)
        self.assertEqual(len(export_and_project(older_query=block)[1]["refresh_errors"]), 1)
        # A cached exporter confirmation cannot overrule a newer local restoration.
        old = {"claude": {"refresh_errors": [{"machine": "fixture", "query_state": "paused", "signed_out": True,
                                             "pause": block["refresh_pause"]}]}}
        server.QUOTA_VIEW.apply_applicability(old)
        self.assertEqual(len(old["claude"]["refresh_errors"]), 1)
        self.assertNotIn("historical_query_failures", old["claude"])

    def test_same_round_remote_restoration_keeps_signed_out_pause_active_on_first_read(self):
        confirmed = {"state": "no_subscription", "source": "user_confirmed", "confirmed_at": self.confirmed}
        failure = {"machine": "signed-out", "query_state": "paused", "signed_out": True, "pause": {
            "id": "original", "subscription_confirmation": {"account_id": self.account.account_id, **confirmed}}}
        restored = self.entry(subscription_confirmation={**confirmed, "restored_at": self.now.isoformat()})
        view = {"accounts": [restored], "refresh_errors": [failure], "signed_out_machines": []}
        self.assertIsNone(self.store.get("claude", self.account.account_id))
        server.QUOTA_VIEW.apply_applicability({"claude": view})
        self.assertEqual(view["refresh_errors"], [failure])
        self.assertNotIn("historical_query_failures", view)
        self.assertEqual(restored["quota_status"], "current")

    def test_confirmation_moves_expected_403_to_history_only(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        entry = self.entry("claude_statusline")
        expected = {"machine": "fixture", "account_id": self.account.account_id,
                    "reason": "paused", "failure": {"http_status": 403}}
        unrelated = {"machine": "other", "account_id": "other", "reason": "timeout"}
        data = {"claude": {"accounts": [entry], "refresh_errors": [expected, unrelated]}}
        server.QUOTA_VIEW.apply_applicability(data)
        self.assertEqual(entry["historical_query_failures"], [expected])
        self.assertEqual(data["claude"]["refresh_errors"], [unrelated])

    def test_active_metadata_clock_wins_over_conflicting_receipt_time(self):
        entry = self.entry(updated_at=(self.now + timedelta(days=1)).isoformat())
        record = account_memory_entry("claude", entry)[1]
        self.assertEqual(record["observed_at"], self.now.isoformat())
        self.assertEqual(quota_service.quota_time(entry)[1], self.now.timestamp())

    def test_recovery_probe_only_clears_pause_after_valid_matching_result(self):
        controls = upstream_controls.Controls(self.root / "state/upstream_controls")
        lease = controls.acquire("claude")
        lease.pause("quotaRefreshFailed")
        lease.close()
        pause_id = controls.read("claude")["pause"]["id"]
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        def result(kind):
            now = datetime.now(timezone.utc)
            return RateLimits(7, (now + timedelta(hours=2)).timestamp() if kind == "valid" else 1,
                              8, (now + timedelta(days=2)).timestamp() if kind == "valid" else 2,
                              updated_at=now.isoformat(), quota_observation={"source": "active_query", "observed_at": now.isoformat()})
        with mock.patch.object(quota_service.accounts, "claude_account", return_value=self.account),\
                mock.patch.object(quota_service.quota_refresh, "load_rate_limits", side_effect=lambda *a, **k: result("expired")):
            with self.assertRaises(quota_refresh.RefreshError):
                quota_service.recover_claude_quota(self.account.account_id, self.account.label, pause_id)
        self.assertEqual(controls.read("claude")["pause"]["id"], pause_id)
        self.assertTrue(qa.unavailable(self.store.get("claude", self.account.account_id)))
        with mock.patch.object(quota_service.accounts, "claude_account", side_effect=[self.account, Account("other")]),\
                mock.patch.object(quota_service.quota_refresh, "load_rate_limits", side_effect=lambda *a, **k: result("valid")):
            with self.assertRaises(quota_refresh.RefreshError):
                quota_service.recover_claude_quota(self.account.account_id, self.account.label, pause_id)
        self.assertEqual(controls.read("claude")["pause"]["id"], pause_id)
        with mock.patch.object(quota_service.accounts, "claude_account", return_value=self.account),\
                mock.patch.object(quota_service.quota_refresh, "load_rate_limits", side_effect=lambda *a, **k: result("valid")) as query:
            block = quota_service.recover_claude_quota(self.account.account_id, self.account.label, pause_id)
        self.assertEqual(query.call_count, 1)
        self.assertIsNone(controls.read("claude").get("pause"))
        self.assertFalse(qa.unavailable(self.store.get("claude", self.account.account_id)))
        self.assertIn("restored_at", block["subscription_confirmation"])
        self.assertEqual(quota_service.read_cache(self.root / "state/quota_snapshot.json")["claude"], block)

    def test_ordinary_active_result_cannot_retire_confirmation(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        entry = self.project(self.entry())
        self.assertEqual(entry["quota_status"], "no_subscription")
        self.assertTrue(qa.unavailable(self.store.get("claude", self.account.account_id)))

    def test_explicit_recovery_admission_without_pause_and_with_new_pause(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        # Stop at the pinned process boundary: reaching it proves admission,
        # while never launching a real provider subprocess.
        for paused in (False, True):
            if paused:
                controls = upstream_controls.Controls(self.root / "state/upstream_controls")
                lease = controls.acquire("claude")
                lease.pause("quotaRefreshFailed")
                lease.close()
            with self.subTest(paused=paused),\
                    mock.patch.object(quota_refresh.network_policy, "endpoint", return_value="http://agent-monitor:synthetic-test-capability@127.0.0.1:9"),\
                    mock.patch.object(quota_refresh.subprocess, "Popen", side_effect=OSError("fixture child")) as spawn:
                with self.assertRaises((OSError, quota_refresh.RefreshError)):
                    quota_refresh.load_rate_limits("claude", self.account, recovery_account_id=self.account.account_id)
                self.assertEqual(spawn.call_count, 0 if paused else 1)

    def test_new_passive_claude_reading_keeps_403_and_withholds_current_values(self):
        from agent_monitor.runtime import hub
        from types import SimpleNamespace
        older = (self.now - timedelta(minutes=30)).isoformat()
        cached = {"account_id": self.account.account_id, "account_label": self.account.label,
                  "updated_at": older, "five_hour_pct": 10, "five_hour_resets_at": self.entry()["five_hour_resets_at"],
                  "seven_day_pct": 10, "seven_day_resets_at": self.entry()["seven_day_resets_at"],
                  "quota_observation": {"source": "active_query", "observed_at": older},
                  "refresh_error": "access refused", "refresh_failure": {"http_status": 403}}
        quota_service.save_cache(self.root / "state/quota_snapshot.json", {"claude": cached})
        passive = RateLimits(80, cached["five_hour_resets_at"], 80, cached["seven_day_resets_at"],
                             updated_at=self.now.isoformat(), quota_observation={"source": "claude_statusline", "observed_at": self.now.isoformat()})
        with mock.patch.object(hub.hub_config, "enabled", return_value=True),\
                mock.patch.object(quota_service.accounts, "claude_account", return_value=self.account),\
                mock.patch.object(quota_service.accounts, "codex_account", return_value=None),\
                mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=passive),\
                mock.patch.object(quota_service.codex, "load_rate_limits", return_value=None):
            result = quota_service.rate_limits(False, use_cache=True)
        self.assertEqual(result["claude"]["refresh_failure"]["http_status"], 403)
        admission = SimpleNamespace(admitted=[SimpleNamespace(host="fixture", meta={"rate_limits": result})])
        with mock.patch.object(hub.hub_config, "enabled", return_value=False):
            projected = server.QUOTA_VIEW.live_from_admission(admission)
        server.QUOTA_VIEW.apply_applicability(projected)
        entry = projected["claude"]["accounts"][0]
        self.assertEqual(entry["quota_status"], "access_denied")
        self.assertIsNone(entry["seven_day_used_pct"])
        self.assertEqual(entry["last_observation"]["seven_day_used_pct"], 80)

    def test_codex_newer_event_outranks_older_active_cache_and_memory(self):
        from agent_monitor.runtime import hub
        from types import SimpleNamespace
        old = self.entry()
        new = self.entry(updated_at=(self.now + timedelta(minutes=1)).isoformat(), quota_observation=None, seven_day_used_pct=80)
        server.ACCOUNT_MEMORY.upsert({"codex": {"accounts": [old]}}, expected_delete_epoch=0)
        server.ACCOUNT_MEMORY.upsert({"codex": {"accounts": [new]}}, expected_delete_epoch=0)
        self.assertEqual(next(iter(server.ACCOUNT_MEMORY.read()[1]["accounts"].values()))["seven_day_used_pct"], 8)
        new["quota_observation"] = {"source": "codex_session", "observed_at": new["updated_at"],
                                    "managed_account": {"account_id": new["account_id"], "email": new["account_label"], "private_since": "2025-01-01T00:00:00Z"}}
        server.ACCOUNT_MEMORY.upsert({"codex": {"accounts": [new]}}, expected_delete_epoch=0)
        self.assertEqual(next(iter(server.ACCOUNT_MEMORY.read()[1]["accounts"].values()))["seven_day_used_pct"], 80)
        def raw(entry):
            return {**entry, "five_hour_pct": entry["five_hour_used_pct"], "seven_day_pct": entry["seven_day_used_pct"]}
        quota_service.save_cache(self.root / "state/quota_snapshot.json", {"codex": raw(old)})
        quota_service.save_cache(self.root / "state/quota_snapshot.json", {"codex": raw(new)})
        self.assertEqual(quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]["seven_day_pct"], 80)
        admission = SimpleNamespace(admitted=[SimpleNamespace(host=host, meta={"rate_limits": {"codex": raw(value)}}) for host, value in (("old", old), ("new", new))])
        with mock.patch.object(hub.hub_config, "enabled", return_value=False):
            result = server.QUOTA_VIEW.live_from_admission(admission)
        self.assertEqual(result["codex"]["accounts"][0]["seven_day_used_pct"], 80)

    def test_active_reading_carries_only_the_reported_usage_decision(self):
        from agent_monitor.runtime import hub
        from types import SimpleNamespace

        for allowed, bucket, reason, denied in (
                (True, True, None, False), (True, True, "workspace_member_credits_depleted", True),
                (True, False, None, None), (None, True, None, None), (False, True, "rate_limit_reached", True)):
            with self.subTest(allowed=allowed, bucket=bucket, reason=reason):
                block = self.entry(five_hour_pct=None, five_hour_resets_at=None, seven_day_pct=23,
                                   codex_quota_available=bucket, ordinary_usage_allowed=allowed,
                                   rate_limit_reached_type=reason)
                source = SimpleNamespace(host="fixture", meta={"rate_limits": {"codex": block}})
                with mock.patch.object(hub.hub_config, "enabled", return_value=False):
                    row, = server.QUOTA_VIEW.live_from_admission(SimpleNamespace(admitted=[source]))["codex"]["accounts"]
                self.assertIs(row.get("quota_usage_denied"), denied)
                self.assertEqual(row.get("rate_limit_reached_type"), reason)
                self.assertIsNone(row["five_hour_used_pct"])

    def test_snapshot_updates_stay_on_their_account_machine_and_profile(self):
        from agent_monitor.runtime import hub
        from types import SimpleNamespace
        previous = (self.now - timedelta(hours=3)).isoformat()
        policy = dict(profile="work", eligible=True, fixed=False, follow_running=False,
                      follow_used=True, disabled=False, usage_pending=True, last_used_at=self.now.isoformat(),
                      running_tasks=0, coding_tasks=1, interval_seconds=3600, update_reason="after_use",
                      coverage_required_after=self.now.isoformat())
        paused = self.entry(account_profile="work", five_hour_pct=7, seven_day_pct=8, quota_update=policy,
                            quota_observation={"source": "active_query", "observed_at": previous},
                            refresh_attempted_at=self.now.isoformat(), refresh_error="原机器暂停", query_state="paused")
        latest = self.entry(seven_day_pct=15, ordinary_usage_allowed=False, quota_update=dict(policy, native=True, profile=None, follow_used=False,
                            usage_pending=None, last_used_at=None, running_tasks=None, update_reason="native_schedule"))
        collision = dict(paused, account_label="other@example.test", quota_update=dict(policy, eligible=False,
                         disabled=None, eligibility_error="停用状态未核实"), refresh_error=None, query_state=None)
        def source(host, block):
            return SimpleNamespace(host=host, meta={"rate_limits": {"codex": block}})
        legacy = dict(latest, quota_update=None)
        admission = SimpleNamespace(admitted=[source("fresh", latest), source("blocked", {"managed_accounts": [paused, collision]}),
                                              source("legacy", legacy)])
        with mock.patch.object(hub.hub_config, "enabled", return_value=False):
            rows = server.QUOTA_VIEW.live_from_admission(admission)["codex"]["accounts"]
        row = next(account for account in rows if account["account_label"] == self.account.label)
        self.assertEqual((row["reading_from"], row["seven_day_used_pct"]), ("fresh", 15))
        self.assertIs(row["quota_usage_denied"], True)
        blocked, fresh = row["quota_updates"]
        self.assertEqual((blocked["machine"], blocked["profile"], blocked["observed_at"], blocked["reason"],
                          blocked["update_reason"]), ("blocked", "work", previous, "原机器暂停", "after_use"))
        self.assertEqual((blocked["coding_tasks"], blocked["coverage_required_after"]), (1, self.now.isoformat()))
        self.assertEqual((fresh["machine"], fresh["native"], fresh["profile"], fresh["usage_pending"], fresh["query_state"]),
                         ("fresh", True, None, None, None))
        other = next(account["quota_updates"] for account in rows if account["account_label"] == "other@example.test")
        self.assertEqual(len(other), 1)
        self.assertEqual((other[0]["machine"], other[0]["disabled"], other[0]["eligibility_error"], other[0]["reason"]),
                         ("blocked", None, "停用状态未核实", None))

    def test_operator_decision_on_quota_read_without_account_actions(self):
        folder = self.root / "state/codex-accounts/fixture"
        folder.mkdir(parents=True)
        record = folder / "profile.json"
        record.write_text(json.dumps({"account_id": "fixture-account", "email": "Fixture@Example.Test",
                                      "disabled": {"reason": "operatorConfirmedUnavailable"}}))
        old = (self.now - timedelta(days=32)).isoformat()
        archived = self.entry(account_profile="monitor-fixture", updated_at=old, quota_usage_denied=False)
        other = self.entry(account_label="another@example.test")
        reused_email = self.entry(account_id="another-workspace")
        limits = {"codex": {"accounts": [archived, other, reused_email]}}
        with mock.patch.object(server.codex_accounts.manager, "list", side_effect=AssertionError("expensive account action")):
            server.QUOTA_VIEW.apply_applicability(limits)
            self.assertEqual([row["operator_disabled"] for row in limits["codex"]["accounts"]], [True, False, False])
            self.assertEqual((archived["updated_at"], archived["quota_usage_denied"]), (old, False))
            self.assertGreater(archived["operator_checked_at"], self.now.timestamp() - 1)
            record.write_text(json.dumps({"account_id": "fixture-account", "email": "fixture@example.test",
                                          "last_disabled": {"reason": "operatorConfirmedUnavailable"}}))
            server.QUOTA_VIEW.apply_applicability(limits)
            self.assertIs(archived["operator_disabled"], False)
            record.unlink()
            server.QUOTA_VIEW.apply_applicability(limits)
            self.assertIsNone(archived["operator_disabled"])
            self.assertIs(other["operator_disabled"], False)
            second = folder.parent / "other"
            second.mkdir()
            (second / "profile.json").write_text(json.dumps({"account_id": "fixture-account",
                "email": "another@example.test", "disabled": {"reason": "operatorConfirmedUnavailable"}}))
            record.write_text("{")
            server.QUOTA_VIEW.apply_applicability(limits)
            self.assertIsNone(archived["operator_disabled"])
            self.assertIs(other["operator_disabled"], True)
            self.assertIsNone(reused_email["operator_disabled"])

    def test_current_alert_and_source_history_when_native_is_idle_or_peer_covers(self):
        from types import SimpleNamespace
        from agent_monitor.runtime import hub
        stamp = datetime.now(timezone.utc)
        pair = {"observed_at": stamp.timestamp() - 30, "valid_until": stamp.timestamp() + 3600}
        policy = dict(native=True, profile=None, disabled=False, follow_used=True, usage_pending=False, eligible=False)
        skipped = dict(query_state="skipped", refresh_error="上次出口检查失败",
                       refresh_skip={"checked_at": stamp.isoformat(), "reason": "unknown"})
        for change, outcome, alerts in (
            ({"update_reason": "native_idle"}, {}, 0),
            ({"update_reason": "native_unverified", "usage_error": "读取失败"}, {}, 1),
            ({"update_reason": "after_use", "eligible": True}, {}, 1),
            ({"update_reason": "native_idle"}, {"refresh_pause": {"id": "active"}}, 1),
            ({"update_reason": "native_idle"}, {"refresh_skip": None}, 1),
            ({"update_reason": "peer_covered", "peer_coverage": pair}, {}, 0),
            ({"update_reason": "peer_covered", "peer_coverage": pair, "last_used_at": stamp.isoformat()}, {}, 1),
            ({"update_reason": "peer_covered", "peer_coverage": dict(pair, valid_until=stamp.timestamp() - 1)}, {}, 1),
        ):
            with self.subTest(change=change, outcome=outcome):
                block = self.entry(quota_update={**policy, **change}, **{**skipped, **outcome})
                source = SimpleNamespace(host="mini", meta={"rate_limits": {"codex": block}})
                with mock.patch.object(hub.hub_config, "enabled", return_value=False):
                    result = server.QUOTA_VIEW.live_from_admission(SimpleNamespace(admitted=[source]))["codex"]
                self.assertEqual(len(result["refresh_errors"]), alerts)
                update, = result["accounts"][0]["quota_updates"]
                self.assertIs(update["usage_pending"], False)
                self.assertEqual(update["reason"], skipped["refresh_error"])
                if "peer_coverage" in change:
                    self.assertEqual(update["peer_coverage"], change["peer_coverage"])

    def test_idle_source_with_an_earlier_skip_keeps_a_newer_account_reading(self):
        remembered = self.entry(seven_day_used_pct=31)
        server.ACCOUNT_MEMORY.upsert({"codex": {"accounts": [remembered]}}, expected_delete_epoch=0)
        previous = (self.now - timedelta(hours=3)).isoformat()
        entry = self.entry(updated_at=previous, quota_observation={"source": "active_query", "observed_at": previous},
                           quota_updates=[{"query_state": "skipped", "update_reason": "native_idle"}])
        server.QUOTA_VIEW.merge_remembered({"codex": {"accounts": [entry], "refresh_errors": []}})
        self.assertEqual((entry["updated_at"], entry["seven_day_used_pct"]), (self.now.isoformat(), 31))

    def test_new_user_confirmation_wins_over_remote_recovery_for_older_confirmation(self):
        older = {"state": "no_subscription", "source": "user_confirmed", "confirmed_at": self.confirmed,
                 "restored_at": (self.now + timedelta(seconds=1)).isoformat()}
        self.store.confirm("claude", self.account.account_id, self.now.isoformat())
        entry = self.project(self.entry(subscription_confirmation=older))
        self.assertEqual(entry["quota_status"], "no_subscription")
        self.assertTrue(qa.unavailable(self.store.get("claude", self.account.account_id)))

    def test_recovery_without_pause_saves_success_and_receipt(self):
        self.store.confirm("claude", self.account.account_id, self.confirmed)
        def result(*args, **kwargs):
            self.assertEqual(kwargs["recovery_account_id"], self.account.account_id)
            now = datetime.now(timezone.utc).isoformat()
            return RateLimits(7, self.entry()["five_hour_resets_at"], 8, self.entry()["seven_day_resets_at"],
                              updated_at=now, quota_observation={"source": "active_query", "observed_at": now})
        with mock.patch.object(quota_service.accounts, "claude_account", return_value=self.account),\
                mock.patch.object(quota_service.quota_refresh, "load_rate_limits", side_effect=result),\
                mock.patch.object(upstream_controls.Controls, "resume") as resume:
            quota_service.recover_claude_quota(self.account.account_id, self.account.label, None)
        resume.assert_not_called()
        self.assertFalse(qa.unavailable(self.store.get("claude", self.account.account_id)))
