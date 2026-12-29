"""Exercise the automatic collector with a real isolated reader and synthetic routes."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlsplit
import uuid

from agent_monitor import hub_config
from agent_monitor.accounts.upstream_controls import Controls
from agent_monitor.accounting import rollup
from agent_monitor.network import automatic_egress as gate, network_policy
from agent_monitor.quota import (codex_quota, egress_recheck, quota_coordination, quota_refresh, quota_service,
                                 quota_settings, quota_sync, quota_unavailable)
from agent_monitor.runtime import hub
from agent_monitor.snapshots import exporter
from parsers import accounts, claude_status, codex, codex_profiles


class CollectorTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.snapshot = self.root / "state/quota_snapshot.json"
        self.requests = self.root / "requests"
        self.requests.touch()
        self.settings = dict(accounts=[], follow_running=False, follow_used=False)
        self.profiles = []
        self.logins = {}
        self.generation = 1
        self.invalidate_at = None
        self.countries = ["SG", "SG"]
        self.now = 1780030000
        self.interval = 3600
        self.probes = []
        self.interrupted = False
        self.native = None
        self.claude = None
        self.retry = 0

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(self.now, tz)

        def patch(*args, **kwargs):
            return stack.enter_context(mock.patch.object(*args, **kwargs))

        stack.enter_context(mock.patch.dict(os.environ, {
            network_policy.INTERNAL: "http://agent-monitor:fixture@127.0.0.1:9", "HOME": str(self.root),
            "CODEX_HOME": str(self.root / "native"), "CLAUDE_CONFIG_DIR": str(self.root / "claude")}))
        patch(accounts, "CODEX_AUTH", self.root / "native/auth.json")
        patch(accounts, "claude_account", side_effect=lambda: self.claude)
        # Discovery and the last pre-launch identity check read the same
        # synthetic login, including changes made by the simulated probes.
        def login(path=None):
            return self.native if path is None or path == accounts.CODEX_AUTH else self.logins.get(path)
        patch(accounts, "codex_account", side_effect=login)
        patch(codex_quota, "codex_account", side_effect=login)
        patch(codex_profiles, "discover", return_value=self.profiles)
        patch(codex_profiles, "session_links", return_value=SimpleNamespace(errors=[], accepts_cached_quota=lambda _: True))
        patch(claude_status, "load_rate_limits", return_value=None)
        patch(codex, "load_rate_limits", return_value=None)
        def configuration(path=None):
            if path is not None:
                self.assertEqual(Path(path), hub_config.CONFIG_PATH.absolute())
            return {"quota_interval_seconds": self.interval}
        patch(hub_config, "configuration", side_effect=configuration)
        patch(quota_settings, "read", return_value=self.settings)
        patch(quota_settings, "_load", side_effect=lambda root: {
            "selected": [row["key"] for row in self.settings["accounts"] if row["enabled"]]})
        patch(quota_settings, "renewal_authorized", return_value=False)
        patch(quota_settings, "native_renewal_source", return_value=None)
        patch(quota_unavailable, "transport_enabled", return_value=False)
        patch(exporter, "ROOT", self.root)
        patch(hub, "ROOT", self.root)
        patch(gate, "_cache", None)
        patch(gate, "datetime", Clock)
        patch(quota_service, "datetime", Clock)
        patch(egress_recheck.time, "time", side_effect=lambda: self.now)
        patch(gate, "_observed_probe", side_effect=self.probe)
        patch(network_policy, "observations", side_effect=self.status)
        self.admit = patch(network_policy, "admit_automatic")
        self.command = patch(quota_refresh, "module_command", side_effect=self.reader)

    def manage(self, *profiles):
        for name in profiles:
            email = name + "@example.test"
            home = self.root / name / "codex"
            home.mkdir(parents=True)
            self.profiles.append(SimpleNamespace(home=home, registered_at=None,
                account=dict(name=name, email=email, account_id="shared")))
            self.logins[home / "auth.json"] = accounts.Account("shared", email)
            key = quota_settings._digest([name, "shared", email])
            self.settings["accounts"].append(dict(profile=name, enabled=True, disabled=False,
                                                  key=key, renewal_key=quota_settings._renewal_key(key, home / "auth.json"),
                                                  account_id="shared", account_label=email))

    def sent(self):
        return self.requests.read_text().splitlines()

    def status(self, route):
        if self.invalidate_at is not None and "auto-" in route and len(self.sent()) >= self.invalidate_at:
            return dict(generation=self.generation + 1, automatic_rejection="automatic_route_changed", network_change="dns")
        return dict(generation=self.generation)

    def probe(self, host, route):
        self.probes.append(host)
        country = self.countries[gate.account_egress.TARGETS.index(host)]
        return (dict(host=host, country_code=country, error=None if country else "unknown",
                     retry_after_seconds=self.retry), dict(route="DIRECT", generation=self.generation))

    def reader(self, *args):
        return [sys.executable, "-c", """
import json,sys
account = json.load(sys.stdin)
with open(sys.argv[1], 'a') as out:
    print((account['label'] or account['account_id']).split('@')[0], file=out)
if sys.argv[3] == 'True':
    print(json.dumps(dict(error="lost connection", failure=dict(kind="timeout", stage="quota_read"))))
    sys.exit(1)
print(json.dumps(dict(reading=dict(five_hour_pct=12, seven_day_pct=34,
    five_hour_resets_at=None, seven_day_resets_at=None, updated_at=sys.argv[2]))))
""", str(self.requests), datetime.fromtimestamp(self.now, timezone.utc).isoformat(), str(self.interrupted)]

    def tick(self):
        return exporter._rate_limits(refresh=True, scheduled=True, automatic=True)

    def later(self, seconds):
        self.now += seconds
        self.generation += 1
        self.invalidate_at = None

    def test_three_successes_four_stopped_then_one_new_pair_and_only_four_readers(self):
        self.manage(*"abcdefg")
        self.invalidate_at = 3
        old = datetime.fromtimestamp(self.now - 4500, timezone.utc).isoformat()
        quota_service.save_cache(self.snapshot, {"codex": {"managed_accounts": [
            dict(account_profile=name, account_id="shared", account_label=name + "@example.test",
                 five_hour_pct=71, updated_at=old, refresh_attempted_at=old,
                 quota_observation=dict(source="active_query", observed_at=old)) for name in "abcdefg"]}})
        initial = self.tick()["codex"]["managed_accounts"]
        self.assertEqual(self.sent(), list("abc"))
        self.assertEqual([row["query_state"] for row in initial], ["succeeded"] * 3 + ["skipped"] * 4)
        for row in initial[3:]:
            self.assertEqual(row["five_hour_pct"], 71)
            self.assertEqual(row["refresh_attempted_at"], old)
            self.assertEqual(row["refresh_skip"]["dispatch"], "not_started")
            self.assertEqual(row["egress_recheck"]["network_change"], "dns")
        self.assertEqual(len(self.probes), 2)
        original = hub.native_quota_last_check()
        self.assertFalse(hub.quota_due(now=self.now + 59))
        self.later(120)
        self.assertTrue(hub.quota_due())
        self.assertFalse(hub.regular_quota_due())
        passive = exporter._rate_limits(refresh=False)
        self.assertEqual(passive["codex"]["managed_accounts"][-1]["egress_recheck"]["outcome"], "pending")
        recovered = self.tick()["codex"]["managed_accounts"]
        self.assertEqual(hub.native_quota_last_check(), original)
        self.assertEqual(self.sent(), list("abcdefg"))
        self.assertEqual(len(self.probes), 4)
        self.assertEqual(self.admit.call_count, 2)
        self.assertNotEqual(self.admit.call_args_list[0].args[1], self.admit.call_args_list[1].args[1])
        for row in recovered:
            if row["account_profile"] in "defg":
                self.assertEqual(row["egress_recheck"]["outcome"], "admitted")
                self.assertEqual(row["five_hour_pct"], 12)
                self.assertNotEqual(row["refresh_attempted_at"], old)
        self.assertFalse(hub.quota_due())
        self.later(3480)
        self.tick()
        self.assertEqual(self.sent()[7:], list("abc"))
        self.later(120)
        self.assertTrue(hub.quota_due())
        self.tick()
        self.assertEqual(self.sent()[10:], list("defg"))

    def native_incident_clock(self):
        from agent_monitor.quota import quota_recovery
        return quota_recovery._saved_reading_evidence(self.root, self.native, None).get("schedule_checked_at")

    def test_native_early_read_has_its_own_next_tick(self):
        self.native = accounts.Account("native", "native@example.test")
        self.claude = accounts.Account("claude")
        self.invalidate_at = 0
        first = self.tick()
        self.assertEqual(self.sent(), [])
        for provider in ("codex", "claude"):
            self.assertEqual(first[provider]["refresh_skip"]["dispatch"], "not_started")
        self.assertEqual(self.native_incident_clock(), self.now)
        self.later(600)
        self.assertTrue(hub.quota_due())
        schedule = self.root / "state/quota-egress-recheck.json"
        pending = schedule.read_bytes()
        self.assertEqual(self.native_incident_clock(), hub.native_quota_last_check())
        self.assertEqual(schedule.read_bytes(), pending)
        self.tick()
        self.assertCountEqual(self.sent(), ["native", "claude"])
        rechecked = self.now
        self.assertEqual(self.native_incident_clock(), rechecked)
        with mock.patch.object(accounts, "CODEX_AUTH", self.root / "other/auth.json"):
            self.assertEqual(self.native_incident_clock(), hub.native_quota_last_check())
        self.later(3000)
        self.tick()
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.native_incident_clock(), rechecked)
        self.later(600)
        self.assertTrue(hub.quota_due())
        self.tick()
        self.assertCountEqual(self.sent(), ["native", "claude"] * 2)
        self.assertEqual(self.native_incident_clock(), self.now)

    def test_restarted_concurrent_collectors_cannot_reopen_a_spent_opportunity(self):
        self.manage("a")
        self.invalidate_at = 0
        self.tick()
        saved = self.snapshot.read_bytes()
        self.later(90)
        with ThreadPoolExecutor(max_workers=2) as pool:
            owners = list(pool.map(egress_recheck.Collection, [self.root, self.root]))
        self.assertEqual(sum(bool(s.claim) for s in owners), 1)
        # Simulate the claiming process dying before it can commit anything.
        self.snapshot.write_bytes(saved)
        self.assertFalse(hub.quota_due())
        closed = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(closed["egress_recheck"]["outcome"], "unconfirmed")
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.probes), 2)
        self.assertNotIn("example.test", (self.root / "state/quota-egress-recheck.json").read_text())

    def test_surviving_read_can_delay_but_never_authorize_a_new_native_query(self):
        self.native = accounts.Account("native", "native@example.test")
        self.invalidate_at = 0
        self.tick()
        self.later(600)
        self.tick()
        self.assertEqual(self.sent(), ["native"])
        (self.root / "state/quota-egress-recheck.json").unlink()
        self.assertEqual(self.native_incident_clock(), self.now)
        self.assertFalse((self.root / "state/quota-egress-recheck.json").exists())
        self.later(3000)
        self.assertTrue(hub.native_quota_due())
        self.tick()
        self.assertEqual(self.sent(), ["native"])
        self.later(600)
        self.assertTrue(hub.quota_due())
        self.tick()
        self.assertEqual(self.sent(), ["native", "native"])

    def test_late_export_does_not_resurrect_pending_or_move_the_real_check_back(self):
        self.native = accounts.Account("native", "native@example.test")
        self.claude = accounts.Account("claude")
        self.manage("a")
        self.invalidate_at = 0
        pending = self.tick()
        self.later(180)
        current = self.tick()
        self.assertCountEqual(self.sent(), ["native", "claude", "a"])
        quota_service.save_cache(self.snapshot, pending)
        saved = quota_service.read_cache(self.snapshot)
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                incoming = dict(pending[provider])
                local = saved[provider]
                central = dict(current[provider])
                self.assertTrue(central["egress_recheck"]["observed_at"])
                self.assertIsNone(quota_sync._merge_query_result(central, incoming, provider, 200, 100))
                for row in (local, central):
                    self.assertEqual(row["egress_recheck"]["outcome"], "admitted")
                    self.assertEqual(row["query_state"], "succeeded")
                    self.assertEqual(row["refresh_attempted_at"], current[provider]["refresh_attempted_at"])
        self.assertEqual(saved["codex"]["managed_accounts"][0]["egress_recheck"]["outcome"], "admitted")
        self.later(3420)
        self.tick()
        self.assertEqual(len(self.sent()), 3)

    def test_on_release_of_a_disabled_source_older_pending_cannot_replace_closed(self):
        self.manage("a")
        self.invalidate_at = 0
        pending = self.tick()
        self.later(90)
        self.settings["accounts"][0]["enabled"] = False
        done = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(done["egress_recheck"]["outcome"], "not_run")
        quota_service.save_cache(self.snapshot, pending)
        self.assertEqual(quota_service.read_cache(self.snapshot)["codex"]["managed_accounts"][0]
                         ["egress_recheck"]["outcome"], "not_run")

    def test_unpublished_or_expired_opportunity_is_not_promised_on_the_dashboard(self):
        self.manage("a")
        self.invalidate_at = 0
        with mock.patch.object(egress_recheck.quota_messages, "write_message", side_effect=OSError("read-only")):
            first = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(first["egress_recheck"]["outcome"], "unconfirmed")
        self.later(120)
        self.assertFalse(hub.quota_due())
        self.later(3600)
        self.invalidate_at = 0
        active = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(egress_recheck.diagnostic(active)["egress_recheck"]["outcome"], "pending")
        self.later(3600)
        self.assertEqual(egress_recheck.diagnostic(active)["egress_recheck"]["outcome"], "unconfirmed")
        self.assertEqual(self.sent(), [])

    def test_peer_catches_up_during_the_anonymous_check(self):
        self.manage("a")
        self.invalidate_at = 0
        self.tick()
        self.later(120)
        def coverage(*args, **kwargs):
            if self.admit.call_count > 1:
                return dict(observed_at=self.now, valid_until=self.now + 300)
        with mock.patch.object(quota_coordination, "coverage", side_effect=coverage):
            closed = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(len(self.probes), 4)
        self.assertEqual(self.sent(), [])
        self.assertIsNone(closed.get("refresh_attempted_at"))
        self.assertEqual(closed["egress_recheck"]["outcome"], "not_run")

    @contextlib.contextmanager
    def transport(self, *, token_check=None, narrow=None):
        # Enable the real optional reader binding. Only credential data and the
        # local bridge are fixtures, so a swallowed rejection can launch a child.
        scope = "auto-" + uuid.uuid4().hex
        with (mock.patch.object(quota_unavailable, "transport_enabled", return_value=True),
              mock.patch.object(codex_quota, "identity_credential_digest", return_value="a" * 64),
              mock.patch.object(quota_refresh, "_file_digest", return_value=b"x" * 32),
              mock.patch.object(codex_quota, "file_token_block_code", return_value=None, side_effect=token_check),
              mock.patch.object(network_policy, "narrow_automatic", return_value=scope, side_effect=narrow)):
            yield scope

    def test_revocation_during_transport_preparation_stops_before_launch(self):
        self.manage("east")

        def revoke(*args):
            self.invalidate_at = 0

        with (self.transport(token_check=revoke),
              mock.patch.object(quota_refresh.diagnostics.monitor, "record_failure") as diagnostic):
            row = self.tick()["codex"]["managed_accounts"][0]
        diagnostic.assert_not_called()
        self.assertEqual(self.sent(), [])
        self.assertEqual(row["refresh_skip"]["dispatch"], "not_started")
        self.assertEqual(row["refresh_skip"]["reader_stage"], "preparation")
        self.assertEqual(row["egress_recheck"]["outcome"], "pending")
        self.assertFalse(hub.quota_due(now=self.now + 59))
        self.later(120)
        with (self.transport() as scope,
              mock.patch.object(quota_refresh.subprocess, "Popen", wraps=quota_refresh.subprocess.Popen) as launch):
            row = self.tick()["codex"]["managed_accounts"][0]
        launch.assert_called_once()
        route = launch.call_args.kwargs["env"][network_policy.INTERNAL]
        self.assertEqual(urlsplit(route).username, "agent-monitor." + scope)
        self.assertEqual(self.sent(), ["east"])
        self.assertEqual(row["egress_recheck"]["outcome"], "admitted")
        self.assertEqual(len(self.probes), 4)
        self.assertFalse(hub.quota_due())

    def test_final_check_after_narrowing_and_optional_failure(self):
        self.native = accounts.Account("native", "west@example.test")

        def revoke(*args, **kwargs):
            self.invalidate_at = 0
            raise network_policy.NetworkPolicyError("unavailable")

        with (self.transport(narrow=revoke),
              mock.patch.object(quota_refresh.subprocess, "Popen", wraps=quota_refresh.subprocess.Popen) as launch):
            row = self.tick()["codex"]
        launch.assert_not_called()
        self.assertEqual(self.sent(), [])
        self.assertEqual(row["refresh_skip"]["dispatch"], "not_started")
        self.assertEqual(row["refresh_skip"]["reader_stage"], "preparation")
        self.assertEqual(row["egress_recheck"]["outcome"], "pending")
        self.later(120)
        with self.transport(narrow=network_policy.NetworkPolicyError("unavailable")):
            row = self.tick()["codex"]
        self.assertEqual(self.sent(), ["west"])
        self.assertEqual(row["query_state"], "succeeded")

    def test_optional_evidence_failure_keeps_an_admitted_reader(self):
        self.manage("another")
        with (self.transport(token_check=RuntimeError("fixture")),
              mock.patch.object(quota_refresh.diagnostics.monitor, "record_failure") as diagnostic):
            row = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(diagnostic.call_args.args[0], "quota_transport_evidence")
        self.assertEqual(self.sent(), ["another"])
        self.assertEqual(row["query_state"], "succeeded")

    def test_loss_after_dispatch_does_not_grant_the_sibling_budget_to_that_member(self):
        self.manage("a", "b")
        self.interrupted = True
        self.invalidate_at = 1
        a, b = self.tick()["codex"]["managed_accounts"]
        self.assertEqual(a["refresh_skip"]["dispatch"], "unknown")
        self.assertEqual(a["refresh_skip"]["reader_stage"], "after_start")
        self.assertNotIn("egress_recheck", a)
        self.assertEqual(b["refresh_skip"]["dispatch"], "not_started")
        self.assertEqual(b["refresh_skip"]["reader_stage"], "initial_check")
        self.assertEqual(self.sent(), ["a"])
        self.interrupted = False
        self.later(300)
        self.tick()
        self.assertEqual(self.sent(), ["a", "b"])
        self.assertEqual(len(self.probes), 4)

    def test_recheck_denial_and_second_notification_are_terminal(self):
        self.manage("a", "b")
        for countries, reason in ((["CN", "SG"], "china"), ([None, None], "unknown"),
                                  (["US", "SG"], "route_changed")):
            with self.subTest(reason=reason):
                self.later(3601)
                self.invalidate_at = 0
                self.countries = ["SG", "SG"]
                self.tick()
                self.later(240)
                self.assertTrue(hub.quota_due())
                self.countries = countries
                self.invalidate_at = 0 if reason == "route_changed" else None
                count = len(self.probes)
                rows = self.tick()["codex"]["managed_accounts"]
                self.assertEqual([r["egress_recheck"]["outcome"] for r in rows], [reason] * 2)
                self.assertEqual(len(self.probes), count + 2)
                self.later(300)
                self.assertFalse(hub.quota_due())
                self.tick()
                self.assertEqual(len(self.probes), count + 2)
                self.assertEqual(self.sent(), [])

    def test_partial_probe_backoff_and_short_interval(self):
        self.manage("a")
        self.countries = ["SG", None]
        self.retry = 900
        self.invalidate_at = 0
        self.tick()
        self.assertFalse(hub.quota_due(now=self.now + 899))
        self.assertTrue(hub.quota_due(now=self.now + 900))
        self.later(3601)
        self.interval = 300
        self.invalidate_at = 0
        self.tick()
        self.assertFalse(hub.quota_due(now=self.now + 299))
        self.assertTrue(hub.quota_due(now=self.now + 300))
        self.assertEqual(self.sent(), [])

    def test_hub_tick_keeps_statistics_and_does_not_probe_a_paused_service(self):
        self.manage("a")
        self.claude = accounts.Account("claude")
        self.invalidate_at = 0
        self.tick()
        self.later(180)
        controls = Controls(self.root / "state/upstream_controls")
        lease = controls.acquire("codex")
        lease.pause("quotaRefreshFailed")
        lease.close(completed=True)
        before = controls.read("codex")["pause"]
        with mock.patch.object(rollup, "run", return_value={"local": 1}), \
                mock.patch.object(quota_unavailable, "scheduled") as retry, \
                mock.patch.object(quota_service, "scheduled_replacement") as replacement:
            self.assertEqual(hub.collect(), {"local": 1})
        retry.assert_not_called()
        replacement.assert_not_called()
        self.assertEqual(self.sent(), ["claude"])
        self.assertEqual(controls.read("codex")["pause"], before)
        self.assertEqual(hub.native_quota_last_check(), self.now - 180)
        self.assertEqual(len(self.probes), 4)

    def test_recheck_keeps_current_membership_and_needs_a_matching_source(self):
        self.manage(*"abcdef")
        self.native = accounts.Account("native", "native@example.test")
        self.invalidate_at = 0
        self.tick()
        self.later(300)
        self.settings["accounts"][0]["enabled"] = False
        self.settings["accounts"][1]["disabled"] = True
        self.logins[self.profiles[2].home / "auth.json"] = accounts.Account("other", "c@example.test")
        self.profiles[3].home = self.root / "moved/codex"
        self.logins[self.profiles[3].home / "auth.json"] = accounts.Account("shared", "d@example.test")
        self.native = accounts.Account("different", "native@example.test")

        def coverage(root, account_id, label, **kwargs):
            return dict(observed_at=self.now, valid_until=self.now + 300) if label == "e@example.test" else None
        with mock.patch.object(quota_coordination, "coverage", side_effect=coverage):
            self.tick()
        self.assertEqual(self.sent(), ["f"])
        self.assertEqual(len(self.probes), 4)

    def test_no_eligible_reader_does_not_probe_or_force_manual_confirmation(self):
        self.manage("a")
        self.invalidate_at = 0
        self.tick()
        self.later(120)
        self.settings["accounts"][0]["enabled"] = False
        self.tick()
        self.assertEqual(len(self.probes), 2)
        self.assertEqual(self.sent(), [])
        self.assertFalse(hub.quota_due())
        self.settings["accounts"][0]["enabled"] = True
        self.assertFalse(hub.quota_due())
        exporter._rate_limits(refresh=True)
        self.assertEqual(self.sent(), ["a"])
        self.assertEqual(len(self.probes), 2)

    def test_late_selection_or_login_change_during_anonymous_probes(self):
        self.manage("a")
        self.native = accounts.Account("native", "native@example.test")
        self.invalidate_at = 0
        self.tick()
        self.later(240)
        def change(*_args, **_kwargs):
            self.settings["accounts"][0]["enabled"] = False
            self.native = accounts.Account("changed", "native@example.test")
        self.admit.side_effect = change
        result = self.tick()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.command.call_count, 0)
        for row in [result["codex"], *result["codex"]["managed_accounts"]]:
            self.assertIsNone(row.get("refresh_attempted_at"))
            self.assertEqual(row["egress_recheck"]["outcome"], "not_run")
        self.assertEqual(len(self.probes), 4)
        self.assertFalse(hub.quota_due())

    def test_manual_result_and_blocked_account_cannot_be_replayed_early(self):
        self.manage("a", "b")
        self.invalidate_at = 0
        self.tick()
        self.later(120)
        self.settings["accounts"][1]["enabled"] = False
        exporter._rate_limits(refresh=True)
        self.assertEqual(self.sent(), ["a"])
        self.settings["accounts"][1]["enabled"] = True
        self.later(120)
        blocked = quota_refresh.account_fingerprint("codex", self.logins[self.profiles[1].home / "auth.json"])
        exporter._rate_limits(refresh=True, scheduled=True, automatic=True, blocked_accounts={"codex": [blocked]})
        self.assertEqual(self.sent(), ["a"])
        self.assertEqual(len(self.probes), 2)

    def test_crash_before_snapshot_does_not_create_a_back_to_back_scheduled_read(self):
        self.manage("a")
        self.native = accounts.Account("native", "native@example.test")
        self.invalidate_at = 0
        self.tick()
        self.later(3500)
        with mock.patch.object(quota_service, "save_cache", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.tick()
        self.assertEqual(self.sent(), ["native"])
        self.assertIsNone(self.native_incident_clock())
        self.later(100)
        self.tick()
        self.assertEqual(self.sent(), ["native"])
        self.later(3600)
        self.tick()
        self.assertEqual(self.sent(), ["native", "native", "a"])

    def test_legacy_skip_or_missing_local_state_cannot_arm_the_scheduler(self):
        self.manage("a")
        self.invalidate_at = 0
        first = self.tick()
        self.later(120)
        self.assertTrue(hub.quota_due())
        for contents in ("{}", "invalid", '{"pending": {"eligible_at": 1}}'):
            (self.root / "state/quota-egress-recheck.json").write_text(contents)
            self.assertFalse(hub.quota_due())
            self.tick()
        row = first["codex"]["managed_accounts"][0]
        row["refresh_skip"].pop("dispatch")
        row.pop("egress_recheck")
        quota_service.save_cache(self.snapshot, first)
        self.tick()
        self.assertEqual(len(self.probes), 2)
        self.assertEqual(self.sent(), [])

    def test_real_quota_reader_error_cannot_be_inferred_from_notification(self):
        self.manage("a")
        self.interrupted = True
        self.invalidate_at = 1
        row = self.tick()["codex"]["managed_accounts"][0]
        self.assertEqual(row["query_state"], "skipped")
        self.assertEqual(row["refresh_skip"]["dispatch"], "unknown")
        self.later(600)
        self.assertFalse(hub.quota_due())
        self.tick()
        self.assertEqual(self.sent(), ["a"])
