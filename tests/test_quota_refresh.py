from agent_monitor.quota import account_memory; from agent_monitor.quota import quota_view; from agent_monitor.quota import quota_service
import dataclasses
import builtins
import io
import os
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor.snapshots import exporter
from agent_monitor.quota import quota_refresh
from agent_monitor.cli import refresh
from agent_monitor import http_server as server
from parsers import RateLimits, accounts


class ProviderTests(unittest.TestCase):
    def test_disabled_identity_blocks_native_managed_and_recovery_without_probe(self):
        from agent_monitor.accounts import codex_accounts as ca
        manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(manager.close)
        profile = manager.add("blocked@example.test", "blocked-workspace")
        manager.set_disabled(profile["id"], True, None)
        account = accounts.Account("blocked-workspace", "blocked@example.test")
        lease = manager.controls.acquire("codex")
        lease.pause("quotaRefreshFailed")
        pause = lease.state["pause"]
        lease.close()
        home = manager.directory(profile["id"]) / "codex"
        home.mkdir()
        with mock.patch.object(quota_refresh.subprocess, "Popen") as spawn:
            for options in ({}, {"codex_home": home}, {"probe_pause_id": pause["id"]}):
                with self.assertRaisesRegex(quota_refresh.LocalUnavailable, "停用"):
                    quota_refresh.load_rate_limits("codex", account, root=self.root, **options)
        spawn.assert_not_called()
        self.assertEqual(manager.controls.read("codex")["pause"], pause)
        from agent_monitor.accounts import account_holds
        self.assertIsNone(account_holds.blocked(self.root / "state", "other-workspace", account.label))
        manager.set_disabled(profile["id"], False, None)
        self.assertIsNone(account_holds.blocked(self.root / "state", account.account_id, account.label))

    def test_monitor_recovery_selector_uses_owning_profile_without_native_fallback(self):
        from agent_monitor.accounts import codex_accounts as ca
        manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(manager.close)
        profile = manager.add("managed@example.test", "managed-workspace")
        home = manager.directory(profile["id"]) / "codex"
        self.assertEqual(quota_service.recovery_home("monitor-" + profile["id"], self.root), home)
        with self.assertRaises(quota_refresh.LocalUnavailable):
            quota_service.recovery_home("monitor-invalid", self.root)

    def test_monitor_recovery_completes_only_original_quota_operation(self):
        for action in ("quota", "send", "login"):
            with self.subTest(action=action):
                self.check_monitor_recovery(action)

    def test_monitor_recovery_applies_explicit_permission_and_preserves_other_holds(self):
        from agent_monitor.accounts import codex_accounts as ca
        for allowed, reached, spend, expect_quota in ((True, None, False, False), (False, "workspace_member_credits_depleted", False, True),
                (None, None, None, True), (True, "rate_limit_reached", False, True), (True, None, True, True)):
            with self.subTest(allowed=allowed, reached=reached, spend=spend):
                manager = ca.Manager(self.root / "state/codex-accounts")
                self.addCleanup(manager.close)
                profile = manager.add("recovery@example.test", "account-a")
                directory = manager.directory(profile["id"])
                record = manager.read(directory)
                record["restrictions"] = {"quota": {"category": "usageLimitExceeded"}, "rate_limit": {"category": "rateLimitExceeded"}}
                operation_id = "12345678-1111-4111-8111-123456789012"
                old_diagnostics = {"rpc_failure": {"rpc_code": -32603, "detail": "previous failure"}}
                record["operation"] = dict(id=operation_id, stage="failed", refresh_only=True, message_status="not_sent",
                                           diagnostics=old_diagnostics)
                manager.save(directory, record)
                account = accounts.Account("account-a", "recovery@example.test")
                lease = manager.controls.acquire("codex")
                lease.pause("operationFailed", failure=dict(account_profile="monitor-" + profile["id"],
                    account_fingerprint=quota_refresh.account_fingerprint("codex", account)),
                    source=dict(profile_id=profile["id"], operation_id=operation_id, action="quota"))
                pause_id = lease.state["pause"]["id"]
                lease.close()
                response = {"accountId": "account-a", "ordinaryUsageAllowed": allowed,
                    "rateLimits": {"limitId": "codex", "rateLimitReachedType": reached, "spendControlReached": spend,
                        "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": 4102444800}}}
                reading = self.codex_cli(response)
                with mock.patch.object(quota_service.accounts, "codex_account", return_value=account), \
                        mock.patch.object(quota_refresh, "load_rate_limits", return_value=reading):
                    quota_service.recover_codex_quota(account.label, pause_id, root=self.root, profile="monitor-" + profile["id"])
                result = manager.read(directory)
                self.assertEqual(result["operation"]["stage"], "succeeded")
                self.assertNotIn("diagnostics", result["operation"])
                self.assertEqual(result["last_failure"]["diagnostics"], old_diagnostics)
                self.assertEqual("quota" in result["restrictions"], expect_quota)
                self.assertIn("rate_limit", result["restrictions"])
                self.assertEqual(result["last_quota"].get("ordinary_usage_allowed"), allowed)
                self.assertEqual(result["last_quota"].get("rate_limit_reached_type"), reached)
                self.assertEqual(result["last_quota"].get("spend_control_reached"), spend)
                self.assertNotIn("pause", manager.controls.read("codex"))

    def test_confirmed_post_send_recovery_finishes_only_the_missing_read(self):
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.quota import quota_recovery
        for seven_day_reset in (4102444800, None):
            with self.subTest(seven_day_reset=seven_day_reset):
                manager = ca.Manager(self.root / "state/codex-accounts")
                self.addCleanup(manager.close)
                row = manager.add("sent@example.test", "sent-workspace")
                pid = row["id"]
                directory = manager.directory(pid)
                record = manager.read(directory)
                operation_id = "12345678-1111-4111-8111-123456789012"
                record["operation"] = dict(id=operation_id, batch_id="send-batch", stage="partial",
                    refresh_only=False, login_only=False, message_status="succeeded", quota_status="failed",
                    before={"observed_at": "2026-10-01T12:00:00Z"}, diagnostics={"turn_id": "completed-turn"})
                manager.save(directory, record)
                account = accounts.Account(record["account_id"], record["email"])
                device = {"id": "old-device", "label": "original"}
                ca.write_record(manager.root / "batch.json", dict(id="send-batch", profile_ids=[pid], network_device=device))
                lease = manager.controls.acquire("codex")
                lease.pause("quotaReadFailed", failure=dict(stage="quota_read", account_profile="monitor-" + pid,
                    account_fingerprint=quota_refresh.account_fingerprint("codex", account)),
                    source=dict(profile_id=pid, operation_id=operation_id, action="send"))
                pause = lease.state["pause"]
                lease.close()
                request = dict(profile="monitor-" + pid, machine="fixture", operation_id=operation_id,
                    account_id=account.account_id, account_label=account.label, pause_id=pause["id"])
                context = manager.recovery_network_context(pid)
                self.assertEqual(context["device"], device)
                with mock.patch.object(ca, "manager", manager):
                    self.assertEqual(quota_recovery.managed_network_context(request, context), context)
                    for override in ({"mode": "renew_auth"}, {"mode": "reauthorize"}, {"operation_id": "other"}):
                        with self.assertRaises(ca.ActionError):
                            quota_recovery.managed_network_context({**request, **override}, context)
                route = SimpleNamespace(id="confirmed-device", label="confirmed", approval_context={}, require=lambda: None)
                bound = manager.bind_recovery_network(pid, operation_id, pause["id"], context, route)
                self.assertEqual(bound["device"]["id"], route.id)
                self.assertEqual(manager.recovery_network_context(pid), context)
                # A failed confirmed check retains the original task. Re-reading
                # local status after restart does not dispatch a second child.
                (directory / "codex").mkdir(exist_ok=True)
                child = SimpleNamespace(pid=0, returncode=1, communicate=lambda *a, **k:
                    (json.dumps({"error":"fixture", "failure":{"stage":"quota_read", "rpc_code":-32603}}), ""))
                with mock.patch.object(quota_service.accounts, "codex_account", return_value=account), \
                     mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child) as spawn:
                    with self.assertRaises(quota_refresh.RefreshError):
                        quota_service.recover_codex_quota(account.label, pause["id"], root=self.root,
                            profile="monitor-" + pid, confirmed_operation_id=operation_id)
                    spawn.assert_called_once()
                replacement = manager.controls.read("codex")["pause"]
                self.assertNotEqual(replacement["id"], pause["id"])
                self.assertEqual(replacement["source"], pause["source"])
                with mock.patch.object(ca, "manager", manager):
                    with self.assertRaises(ca.ActionError):
                        quota_recovery.managed_network_context(request, context)
                    request["pause_id"] = replacement["id"]
                    self.assertEqual(quota_recovery.managed_network_context(request, context), context)
                pause = replacement
                reading = RateLimits(5, 4102444800, 20 if seven_day_reset else None, seven_day_reset,
                                     updated_at="2026-11-20T03:00:00Z")
                with mock.patch.object(quota_service.accounts, "codex_account", return_value=account), \
                     mock.patch.object(quota_refresh, "load_rate_limits", return_value=reading) as query:
                    for approved in (None, "other"):
                        with self.assertRaises(quota_refresh.LocalUnavailable):
                            quota_service.recover_codex_quota(account.label, pause["id"], root=self.root,
                                profile="monitor-" + pid, confirmed_operation_id=approved)
                    query.assert_not_called()
                    quota_service.recover_codex_quota(account.label, pause["id"], root=self.root,
                        profile="monitor-" + pid, confirmed_operation_id=operation_id)
                    query.assert_called_once()
                saved = manager.read(directory)
                op = manager.batch_operation(saved, "send-batch")
                self.assertEqual((op["id"], op["stage"], op["message_status"], op["quota_status"]),
                    (operation_id, "succeeded" if seven_day_reset else "partial", "succeeded", "observed"))
                self.assertEqual(op["diagnostics"]["turn_id"], "completed-turn")
                self.assertEqual(saved["last_failure"]["quota_status"], "failed")
                self.assertEqual(op["after"]["seven_day_resets_at"], seven_day_reset)
                self.assertNotIn("pause", manager.controls.read("codex"))

    def test_codex_permissions_survive_child_result(self):
        account = accounts.Account("account-a", "fixture@example.test")
        for allowed in (True, False, None):
            with self.subTest(allowed=allowed):
                windows = {}
                reading = self.codex_cli({"accountId": account.account_id, "ordinaryUsageAllowed": allowed,
                    "rateLimits": {"limitId": "codex", "spendControlReached": False,
                        "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": 4102444800}}},
                    on_windows=lambda _, shape: windows.update(shape))
                payload = json.dumps({"reading": dataclasses.asdict(reading), "windows": windows})
                child = SimpleNamespace(pid=0, returncode=0, communicate=lambda *a, **k: (payload, ""))
                with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child):
                    restored = quota_refresh.load_rate_limits("codex", account, root=self.root)
                from agent_monitor.accounts.upstream_controls import Controls
                state = Controls(self.root / "state/upstream_controls").read("codex")
                self.assertEqual(state["recent_quota_windows"][-1], {
                    "at": restored.updated_at, "primary": "absent", "secondary": "7d_reported"})
                self.assertNotIn("windows", dataclasses.asdict(restored))
                for field in ("codex_quota_available", "ordinary_usage_allowed", "spend_control_reached", "rate_limit_reached_type"):
                    self.assertEqual(getattr(restored, field), getattr(reading, field))

    def check_monitor_recovery(self, action):
        from agent_monitor.accounts import codex_accounts as ca
        manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(manager.close)
        profile = manager.add(action + "@example.test", "workspace")
        pid = profile["id"]
        directory = manager.directory(pid)
        record = manager.read(directory)
        op = dict(id="12345678-1111-4111-8111-123456789012", quota_batch_id="quota-batch", stage="failed", refresh_only=action == "quota",
                  message_status="not_sent", failure={"category": "rpcError"})
        record["operation"] = op
        manager.save(directory, record)
        ca.write_record(manager.root / "quota-batch.json", dict(id="quota-batch", revision="revision", profile_ids=[pid]))
        account = accounts.Account("workspace", action + "@example.test")
        lease = manager.controls.acquire("codex")
        lease.pause("operationFailed", failure=dict(account_profile="monitor-" + pid,
                    account_fingerprint=quota_refresh.account_fingerprint("codex", account)),
                    source=dict(profile_id=pid, operation_id=op["id"], action=action))
        pause_id = lease.state["pause"]["id"]
        lease.close()
        reading = RateLimits(5, 4102444800, 20, 4102444800, updated_at="2026-11-04T00:00:00Z")
        with mock.patch.object(quota_service.accounts, "codex_account", return_value=account), \
                mock.patch.object(quota_refresh, "load_rate_limits", return_value=reading) as query:
            quota_service.recover_codex_quota(account.label, pause_id, root=self.root, profile="monitor-" + pid)
        query.assert_called_once()
        result = manager.read(directory)
        if action == "quota":
            self.assertEqual(manager.quota_pending({pid}), [])
            self.assertEqual(result["last_failure"], op)
            self.assertEqual(result["quota_batch_result"]["stage"], "succeeded")
            self.assertEqual(result["quota_batch_result"]["after"]["five_hour_used_pct"], 5)
        else:
            self.assertEqual(result["operation"], op)
        self.assertNotIn("pause", manager.controls.read("codex"))
        with self.assertRaises(ca.ActionError):
            manager.record_quota_recovery(pid, "stale-operation", pause_id, {})

    def test_network_prerequisite_failure_is_local_and_never_starts_child(self):
        from agent_monitor.accounts.upstream_controls import Controls
        account = accounts.Account('workspace', 'fixture@example.invalid')
        with mock.patch.object(quota_refresh.network_policy, 'endpoint', side_effect=quota_refresh.network_policy.NetworkPolicyError('runtime_missing')),\
                mock.patch('agent_monitor.quota.quota_refresh.subprocess.Popen') as spawn:
            with self.assertRaises(quota_refresh.LocalUnavailable):
                quota_refresh.load_rate_limits('codex', account)
        spawn.assert_not_called()
        self.assertNotIn('pause', Controls(self.root / 'state/upstream_controls').read('codex'))

    def setUp(self):
        real_home = Path.home()
        route = mock.patch.object(quota_refresh.network_policy, "endpoint", return_value="http://agent-monitor:synthetic-test-capability@127.0.0.1:9")
        route.start()
        self.addCleanup(route.stop)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        from parsers import codex_profiles, codex, claude_status
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, value in (("HOME", str(self.root)), ("CODEX_HOME", str(self.root / ".codex")),
                              ("CLAUDE_CONFIG_DIR", str(self.root / ".claude"))):
            stack.enter_context(mock.patch.dict(os.environ, {target: value}))
        stack.enter_context(mock.patch.object(codex_profiles, "discover", return_value=[]))
        stack.enter_context(mock.patch.object(codex_profiles, "session_links", return_value=codex_profiles.SessionLinks()))
        stack.enter_context(mock.patch.object(accounts, "CODEX_AUTH", self.root / ".codex/auth.json"))
        stack.enter_context(mock.patch.object(codex, "SESSIONS_DIR", str(self.root / ".codex/sessions")))
        stack.enter_context(mock.patch.object(codex, "STATE_DB", str(self.root / ".codex/state_5.sqlite")))
        stack.enter_context(mock.patch("parsers.claude._get_claude_dirs", return_value=[]))
        protected = [(real_home / path).resolve() for path in (".codex", ".claude", ".local/share/codex-accounts")]
        def guarded(original):
            def call(path, *args, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)):
                    resolved = Path(os.fsdecode(path)).resolve()
                    if any(resolved == root or root in resolved.parents for root in protected):
                        raise AssertionError("test attempted real provider access")
                return original(path, *args, **kwargs)
            return call
        for module, name in ((builtins, "open"), (io, "open"), (os, "scandir"), (os, "listdir")):
            stack.enter_context(mock.patch.object(module, name, guarded(getattr(module, name))))
        with self.assertRaisesRegex(AssertionError, "real provider access"):
            open(real_home / ".codex" / "guard-positive-control")
        for module in (quota_refresh, exporter, quota_service):
            patcher = mock.patch.object(module, "ROOT", self.root)
            patcher.start()
            self.addCleanup(patcher.stop)
        sleeper = mock.patch("agent_monitor.snapshots.exporter.time.sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_automatic_region_skip_keeps_quota_clock_and_never_spawns_or_pauses(self):
        from agent_monitor.network import automatic_egress as gate
        from agent_monitor.accounts.upstream_controls import Controls
        old = RateLimits(12, 4102444800, 34, 4102444800, updated_at="2026-10-20T00:00:00Z")
        account = accounts.Account("workspace", "fixture@example.test")
        for reason in ("china", "unknown"):
            with self.subTest(reason=reason), \
                    mock.patch.object(accounts, "claude_account", return_value=account), \
                    mock.patch.object(accounts, "codex_account", return_value=account), \
                    mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=old), \
                    mock.patch.object(quota_service.codex, "load_rate_limits", return_value=old), \
                    mock.patch.object(gate.Batch, "environment", side_effect=gate.Skipped(reason)), \
                    mock.patch.object(quota_refresh.subprocess, "Popen") as spawn:
                result = quota_service.rate_limits(refresh=True, automatic=True, root=self.root)
                passive = quota_service.rate_limits(refresh=False, root=self.root)
            spawn.assert_not_called()
            for provider in ("claude", "codex"):
                self.assertEqual(result[provider]["query_state"], "skipped")
                self.assertEqual(result[provider]["updated_at"], old.updated_at)
                self.assertIsNone(result[provider].get("refresh_attempted_at"))
                self.assertEqual(passive[provider]["query_state"], "skipped")
                self.assertEqual(passive[provider]["refresh_skip"]["reason"], reason)
                self.assertNotIn("pause", Controls(self.root / "state/upstream_controls").read(provider))

    @staticmethod
    def failing_child_with_revocation(batch, payload):
        from agent_monitor.network import automatic_egress as gate

        def complete(*args, **kwargs):
            # Revoke at the response boundary, after every pre-launch check.
            batch.check.side_effect = gate.Skipped("route_changed")
            return json.dumps(payload), ""

        return SimpleNamespace(returncode=1, communicate=mock.Mock(side_effect=complete))

    def test_bridge_denial_after_child_is_skip_not_provider_pause(self):
        from agent_monitor.network import automatic_egress as gate
        from agent_monitor.accounts.upstream_controls import Controls
        batch = mock.Mock()
        batch.environment.return_value = {}
        child = self.failing_child_with_revocation(batch, {"error": "transport failed", "failure": {"error_type": "URLError"}})
        with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child):
            with self.assertRaises(gate.Skipped) as rejected:
                quota_refresh.load_rate_limits("claude", accounts.Account("fixture"), root=self.root, automatic_batch=batch)
        child.communicate.assert_called_once()
        self.assertEqual(rejected.exception.details["reader_stage"], "after_start")
        self.assertEqual(rejected.exception.details["dispatch"], "unknown")
        self.assertNotIn("pause", Controls(self.root / "state/upstream_controls").read("claude"))

    def test_batch_revocation_does_not_erase_completed_provider_result(self):
        from agent_monitor.network import automatic_egress as gate
        from agent_monitor.accounts.upstream_controls import Controls
        for failed in (False, True):
            with self.subTest(failed=failed):
                batch = mock.Mock()
                batch.environment.return_value = {}
                # The sibling revokes the batch while this completed response is
                # waiting to be consumed by its parent.
                revoked = threading.Event()
                def check():
                    if revoked.is_set(): raise gate.Skipped("route_changed")
                batch.check.side_effect = check
                reading = RateLimits(12, None, 34, None, updated_at="2026-11-09T00:00:00Z")
                payload = ({"error": "rate limited", "failure": {"stage": "quota_read", "kind": "http_error", "http_status": 429}}
                           if failed else {"reading": dataclasses.asdict(reading)})
                def complete(*_args, **_kwargs):
                    sibling = threading.Thread(target=revoked.set); sibling.start(); sibling.join(1)
                    return json.dumps(payload), ""
                child = SimpleNamespace(returncode=int(failed), communicate=complete)
                with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child):
                    if failed:
                        with self.assertRaises(quota_refresh.RefreshError):
                            quota_refresh.load_rate_limits("claude", accounts.Account("fixture"), root=self.root, automatic_batch=batch)
                    else:
                        actual = quota_refresh.load_rate_limits("claude", accounts.Account("fixture"), root=self.root, automatic_batch=batch)
                        self.assertEqual(actual.five_hour_pct, 12)
                pause = Controls(self.root / "state/upstream_controls").read("claude").get("pause")
                if failed:
                    self.assertEqual(pause["failure"]["http_status"], 429)
                else:
                    self.assertIsNone(pause)

    def test_batch_denial_keeps_identity_parse_and_unknown_failures(self):
        from agent_monitor.accounts.upstream_controls import Controls
        failures = [dict(stage="account_check", kind="account_mismatch"),
                    dict(stage="quota_parse", kind="missing_windows"),
                    dict(stage="profile_read", error_type="JSONDecodeError"), {}]
        from agent_monitor.quota.codex_quota import rpc_failure
        failures.extend(rpc_failure({"code": code, "message": "protocol failure"}, stage="initialize")
                        for code in (-32700, -32600, -32601, -32602, None))
        for index, detail in enumerate(failures):
            with self.subTest(detail=detail):
                root = self.root / str(index)
                batch = mock.Mock(); batch.environment.return_value = {}
                payload = {"error": "confirmed fixture failure", "failure": detail}
                child = self.failing_child_with_revocation(batch, payload)
                with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child):
                    with self.assertRaises(quota_refresh.RefreshError):
                        quota_refresh.load_rate_limits("claude", accounts.Account("fixture"), root=root, automatic_batch=batch)
                child.communicate.assert_called_once()
                self.assertIn("pause", Controls(root / "state/upstream_controls").read("claude"))

    def test_existing_pause_prevents_even_automatic_probe(self):
        from agent_monitor.accounts.upstream_controls import Controls
        controls = Controls(self.root / "state/upstream_controls")
        lease = controls.acquire("claude"); lease.pause("original"); lease.close()
        before = controls.read("claude")["pause"]
        batch = mock.Mock()
        with self.assertRaises(quota_refresh.RefreshError):
            quota_refresh.load_rate_limits("claude", accounts.Account("fixture"), root=self.root, automatic_batch=batch)
        batch.environment.assert_not_called()
        self.assertEqual(controls.read("claude")["pause"], before)

    def test_recovery_rechecks_disabled_after_save(self):
        self.check_recovery_revocation(False)

    def test_recovery_rechecks_disabled_before_save(self):
        self.check_recovery_revocation(True)

    def check_recovery_revocation(self, before_save):
        from agent_monitor.accounts.upstream_controls import Controls
        from agent_monitor.quota import quota_settings
        controls = Controls(self.root / "state/upstream_controls")
        lease = controls.acquire("codex")
        lease.pause("original")
        lease.close()
        pause_id = controls.read("codex")["pause"]["id"]
        account = accounts.Account("workspace", "expected@example.test")
        accounts.CODEX_AUTH.parent.mkdir()
        accounts.CODEX_AUTH.write_text("{}")
        from agent_monitor.quota.active_limits import ActiveRateLimits
        value = ActiveRateLimits(None, None, None, None, updated_at="2026-10-22T00:00:00Z",
                                 additional_windows=[dict(minutes=90, used_pct=20, resets_at=4102444800)])
        disabled = set()
        save = quota_service.save_cache

        def deliver(*args, **kwargs):
            if before_save:
                disabled.add((account.account_id, account.label))
            return value

        def revoke(path, payload):
            self.assertFalse(before_save)
            save(path, payload)
            disabled.add((account.account_id, account.label))

        with mock.patch.object(accounts, "codex_account", return_value=account), mock.patch.object(
                quota_settings, "disabled_status", return_value=(disabled, None)), mock.patch.object(
                quota_refresh, "load_rate_limits", side_effect=deliver) as reader, mock.patch.object(
                quota_service, "save_cache", side_effect=revoke):
            for _ in range(2):
                with self.assertRaisesRegex(quota_refresh.LocalUnavailable, "停用"):
                    exporter.recover_codex_quota(account.label, pause_id)
            self.assertEqual(reader.call_count, 1)
        self.assertEqual(controls.read("codex")["pause"]["id"], pause_id)

    def test_recovery_keeps_pause_until_cache_saved_and_reads_only_codex(self):
        from agent_monitor.accounts.upstream_controls import Controls; from agent_monitor.accounts.upstream_controls import Paused
        controls = Controls(self.root / "state/upstream_controls")
        lease = controls.acquire("codex")
        lease.pause("original")
        lease.close()
        pause_id = controls.read("codex")["pause"]["id"]
        account = accounts.Account("workspace", "expected@example.test")
        accounts.CODEX_AUTH.parent.mkdir()
        accounts.CODEX_AUTH.write_text("{}")  # Identity is mocked, file ownership checks are real.
        reading = RateLimits(5, 4102444800, 20, 4102444800, updated_at="2026-10-22T00:00:00Z")
        payload = json.dumps({"reading": dataclasses.asdict(reading)})
        child = SimpleNamespace(pid=0, returncode=0, communicate=lambda *a, **k: (payload, ""))
        cache = self.root / "state/quota_snapshot.json"
        cache.write_text(json.dumps({"claude": {"account_id": "other", "refresh_error": "retained"}}))
        save = quota_service.save_cache

        def save_while_paused(path, result):
            self.assertEqual(set(result), {"codex"})
            with self.assertRaises(Paused):
                controls.acquire("codex")
            save(path, result)

        with mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=account),\
                mock.patch("agent_monitor.quota.quota_refresh.subprocess.Popen", return_value=child) as spawn,\
                mock.patch("agent_monitor.quota.quota_service.save_cache", side_effect=save_while_paused):
            exporter.recover_codex_quota(account.label, pause_id)
        self.assertEqual(spawn.call_count, 1)
        state = controls.read("codex")
        self.assertNotIn("pause", state)
        self.assertEqual(state["last_pause"]["id"], pause_id)
        self.assertIn("probe_attempt", state["last_pause"])
        stored = json.loads(cache.read_text())
        self.assertEqual(stored["claude"]["refresh_error"], "retained")
        self.assertIsNone(stored["codex"]["refresh_error"])
        self.assertEqual(stored["codex"]["account_label"], account.label)

    def test_recovery_mismatch_failure_and_cache_failure_keep_pause(self):
        from agent_monitor.accounts.upstream_controls import Controls
        account = accounts.Account("workspace", "expected@example.test")
        accounts.CODEX_AUTH.parent.mkdir()
        accounts.CODEX_AUTH.write_text("{}")  # Identity is mocked, file ownership checks are real.
        other = accounts.Account("workspace", "other@example.test")
        reading = RateLimits(5, 4102444800, 20, 4102444800, updated_at="2026-10-22T00:00:00Z")
        for mode in ("before", "after", "upstream", "cache"):
            with self.subTest(mode=mode):
                controls = Controls(self.root / "state/upstream_controls")
                controls.root.mkdir(parents=True, exist_ok=True)
                controls._save("codex", {"version": 1, "pause": {"id": mode, "reason": "original"}})
                payload = {"error": "fixture failure"} if mode == "upstream" else {"reading": dataclasses.asdict(reading)}
                child = SimpleNamespace(pid=0, returncode=0, communicate=lambda *a, **k: (json.dumps(payload), ""))
                identities = [other] if mode == "before" else [account, other if mode == "after" else account]
                with mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", side_effect=identities),\
                        mock.patch("agent_monitor.quota.quota_refresh.subprocess.Popen", return_value=child) as spawn,\
                        mock.patch("agent_monitor.quota.quota_service.save_cache", side_effect=OSError("fixture cache failure")) as save:
                    with self.assertRaises((quota_refresh.RefreshError, OSError)):
                        exporter.recover_codex_quota(account.label, mode)
                self.assertEqual(spawn.call_count, 0 if mode == "before" else 1)
                self.assertEqual(save.call_count, 1 if mode == "cache" else 0)
                state = controls.read("codex")
                self.assertIn("pause", state)
                if mode == "upstream":
                    self.assertEqual(state["last_pause"]["id"], mode)
                elif mode != "before":
                    self.assertIn("probe_attempt", state["pause"])

    def test_one_attempt_per_provider_and_success_clears_persisted_error(self):
        old = RateLimits(3, None, 20, None, updated_at="2026-08-01T00:00:00Z")
        fresh = dataclasses.replace(old, seven_day_pct=0, updated_at="2026-09-29T00:00:00Z")
        for outcome in (fresh, quota_refresh.RefreshError("still offline"),
                        quota_refresh.NotSignedIn("signed out")):
            with self.subTest(outcome=type(outcome).__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cache = root / "state/quota_snapshot.json"
                cache.parent.mkdir()
                account = accounts.Account("a")
                previous = quota_service.rate_limit_block(old, account)
                previous["refresh_error"] = "previous failure"
                cache.write_text(json.dumps({"claude": previous}))
                calls = {"claude": 0, "codex": 0}

                def live(provider, account, **kwargs):
                    calls[provider] += 1
                    if provider == "codex":
                        return fresh
                    if isinstance(outcome, quota_refresh.NotSignedIn):
                        raise outcome
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                self.sleep.reset_mock()
                with mock.patch.object(exporter, "ROOT", root),\
                        mock.patch("agent_monitor.hub_config.enabled", return_value=True),\
                        mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=live),\
                        mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=old),\
                        mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=old),\
                        mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=account),\
                        mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=account):
                    result = exporter._rate_limits(refresh=True)["claude"]
                    passive = exporter._rate_limits(refresh=False)["claude"]
                signed_out = isinstance(outcome, quota_refresh.NotSignedIn)
                self.assertEqual(calls, {"claude": 1, "codex": 1})
                self.sleep.assert_not_called()
                written = json.loads(cache.read_text())["claude"]
                if isinstance(outcome, RateLimits):
                    for block in (result, written, passive):
                        self.assertIsNone(block["refresh_error"])
                        self.assertEqual(block["seven_day_pct"], 0)
                        self.assertEqual(block["updated_at"], fresh.updated_at)
                else:
                    self.assertEqual(result["updated_at"], old.updated_at)
                    self.assertEqual(result["seven_day_pct"], 20)
                    self.assertEqual(result["signed_out"], signed_out)
                    self.assertEqual(result["refresh_error"], None if signed_out else "still offline")

    def codex_cli(self, response, account_id="account-a", error=None, error_id=2, changed_account=None, explicit_home=False, client_log="", client_info=None, on_windows=None, recovery_mode=None):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            import base64
            auth = home / ".codex/auth.json"
            auth.parent.mkdir()
            token = "fixture." + base64.urlsafe_b64encode(json.dumps({"email": "fixture@example.com"}).encode()).decode().rstrip("=") + ".fixture"
            auth.write_text(json.dumps({"tokens": {"account_id": account_id, "id_token": token}}))
            shim = home / ".local/libexec/agent-shims/codex"
            shim.parent.mkdir(parents=True)
            shim.write_text("#!%s\nimport sys,json,os,pathlib\nresponse=%r\nerror=%r\nerror_id=%r\nchanged_account=%r\nclient_log=%r\nclient_info=%r\n" %
                            (sys.executable, response, error, error_id, changed_account, client_log, client_info or {}) +
                            "for line in sys.stdin:\n m=json.loads(line)\n if 'id' in m:\n"
                            f"  if m['id']==2: pathlib.Path({str((self.root if recovery_mode else home) / 'rpc-calls')!r}).write_text(m['method'])\n"
                            "  if m['id']==2: sys.stderr.write(client_log);sys.stderr.flush()\n"
                            "  if m['id']==2 and changed_account:\n"
                            "   p=pathlib.Path(os.environ['CODEX_HOME'])/'auth.json'\n"
                            "   a=json.loads(p.read_text());a['tokens']['account_id']=changed_account;p.write_text(json.dumps(a))\n"
                            "  reply={'error':error} if error is not None and m['id']==error_id else {'result':client_info if m['id']==1 else response}\n"
                            "  print(json.dumps({'id':m['id'],**reply}),flush=True)\n")
            shim.chmod(0o700)
            with mock.patch("agent_monitor.quota.quota_refresh.Path.home", return_value=home),\
                    mock.patch.dict(os.environ, {"CODEX_HOME": str(auth.parent)}),\
                    mock.patch.object(quota_refresh.network_policy, "endpoint", return_value="http://agent-monitor:synthetic-test-capability@127.0.0.1:9"):
                target = {"account_id": account_id, "label": "fixture@example.com"}
                if recovery_mode:
                    from agent_monitor.quota import codex_quota
                    data = json.loads(auth.read_text())
                    data["tokens"]["access_token"] = "fixture-one"
                    auth.write_text(json.dumps(data))
                    target["ordinary_recovery"] = {
                        "root": str(self.root), "source": codex_quota.recovery_source_digest(auth),
                        "credential": codex_quota.credential_digest(auth)}
                    self.assertTrue(all(target["ordinary_recovery"].values()))
                    target["recovery_probe"] = True
                    if recovery_mode == "changed":
                        data["tokens"]["access_token"] = "fixture-two"
                        auth.write_text(json.dumps(data))
                if explicit_home:
                    target["codex_home"] = str(auth.parent)
                return quota_refresh._codex(target, on_windows=on_windows)

    def test_normal_quota_failure_retains_bounded_child_context(self):
        for explicit in (False, True):
            with self.subTest(explicit_home=explicit), self.assertRaises(quota_refresh.RefreshError) as raised:
                self.codex_cli({}, explicit_home=explicit,
                    error={"code": -32603, "message": "unknown transport failure"},
                    client_info={"userAgent": "agent_monitor/0.167.0 (fixture)"},
                    client_log="TLS fixture cause https://fixture.test/?access_token=SECRET_FIXTURE\n" + "x" * 200000)
            facts = raised.exception.failure
            self.assertIn("TLS fixture cause", facts["client_diagnostics"])
            self.assertNotIn("SECRET_FIXTURE", str(facts))
            self.assertLessEqual(len(facts["client_diagnostics"]), 512)
            self.assertTrue(facts["client_diagnostics_truncated"])
            self.assertEqual(facts["client_version"], "agent_monitor/0.167.0 (fixture)")

    def test_native_and_explicit_home_reject_identity_changed_during_read(self):
        for explicit in (False, True):
            with self.subTest(explicit_home=explicit):
                with self.assertRaises(quota_refresh.RefreshError) as caught:
                    self.codex_cli({"accountId": "account-a", "rateLimits": {"primary": {
                        "usedPercent": 12, "windowDurationMins": 300}}},
                        changed_account="another-workspace", explicit_home=explicit)
                self.assertEqual(caught.exception.failure["kind"], "account_mismatch")

    def test_noisy_cli_failure_retains_start_and_final_cause_without_credentials(self):
        for padding in (2000, 90000):
            with self.subTest(stderr_padding=padding):
                log = ("startup fixture context\n" + "warning fixture\n" * (padding // 16)
                       + "Authorization: Bearer fixture-sensitive-value\nTLS fixture final cause\n")
                with self.assertRaises(quota_refresh.RefreshError) as caught:
                    self.codex_cli(None, error={"code": -32603, "message": "fixture RPC failure"},
                                   client_log=log, client_info={"userAgent": "fixture/1.0"})
                facts = caught.exception.failure
                self.assertIn("startup fixture context", facts["client_diagnostics"])
                self.assertIn("TLS fixture final cause", facts["client_diagnostics"])
                self.assertNotIn("fixture-sensitive-value", facts["client_diagnostics"])
                self.assertLessEqual(len(facts["client_diagnostics"]), 512)
                self.assertTrue(facts["client_diagnostics_truncated"])

    def test_redaction_expansion_keeps_final_cause_before_display_limit(self):
        for count in (1000, 10000):
            with self.subTest(credential_lines=count):
                log = "startup fixture context\n" + "token=x\n" * count + "TLS fixture final cause\n"
                with self.assertRaises(quota_refresh.RefreshError) as caught:
                    self.codex_cli(None, error={"code": -32603, "message": "fixture failure"}, client_log=log)
                excerpt = caught.exception.failure["client_diagnostics"]
                self.assertIn("startup fixture context", excerpt)
                self.assertIn("TLS fixture final cause", excerpt)
                self.assertNotIn("token=x", excerpt)
                self.assertLessEqual(len(excerpt), 512)
                self.assertTrue(caught.exception.failure["client_diagnostics_truncated"])

    def test_oversized_credential_line_is_dropped_at_both_capture_cuts(self):
        log = ("startup fixture context\nAuthorization: Bearer " + "unlisted-private-fragment-" * 5000
               + "\nTLS fixture final cause")
        with self.assertRaises(quota_refresh.RefreshError) as caught:
            self.codex_cli(None, error={"code": -32603, "message": "fixture failure"}, client_log=log)
        excerpt = caught.exception.failure["client_diagnostics"]
        self.assertIn("startup fixture context", excerpt)
        self.assertIn("TLS fixture final cause", excerpt)
        self.assertNotIn("unlisted-private", excerpt)
        self.assertTrue(caught.exception.failure["client_diagnostics_truncated"])

    def test_managed_home_is_passed_exactly_and_identity_checked_before_spawn(self):
        import base64
        home = self.root / "registry/alpha/codex"
        home.mkdir(parents=True)
        token = "fixture." + base64.urlsafe_b64encode(json.dumps({"email": "alpha@example.test"}).encode()).decode().rstrip("=") + ".fixture"
        (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": "account-a", "id_token": token}}))
        script = self.root / "codex-fixture"
        script.write_text("#!" + sys.executable + "\nimport json,sys\nfor line in sys.stdin:\n m=json.loads(line)\n if 'id' in m: print(json.dumps({'id':m['id'],'result':{} if m['id']==1 else {'accountId':'account-a','rateLimits':{'primary':{'windowDurationMins':10080,'usedPercent':23}}}}),flush=True)\n")
        script.chmod(0o700)
        real = quota_refresh.subprocess.Popen
        with mock.patch.object(quota_refresh.shutil, "which", return_value=str(script)), \
             mock.patch.object(quota_refresh.subprocess, "Popen", wraps=real) as spawn:
            value = quota_refresh._codex({"account_id": "account-a", "label": "alpha@example.test", "codex_home": str(home)})
            self.assertEqual(value.seven_day_pct, 23)
            env = spawn.call_args.kwargs["env"]
            self.assertEqual(env["CODEX_HOME"], str(home))
            self.assertIn("127.0.0.1:9", env["HTTPS_PROXY"])
            self.assertEqual(spawn.call_args.args[0][1:], ["app-server", "--listen", "stdio://", "-c", 'features.respect_system_proxy=false', "-c", 'cli_auth_credentials_store="file"'])
            spawn.reset_mock()
            with self.assertRaises(quota_refresh.LocalUnavailable):
                quota_refresh._codex({"account_id": "account-a", "label": "other@example.test", "codex_home": str(home)})
            spawn.assert_not_called()

    def test_managed_profile_lock_prevents_child_and_provider_admission(self):
        import fcntl
        home = self.root / "registry/alpha/codex"
        home.mkdir(parents=True)
        with (home.parent / ".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            with mock.patch.object(quota_refresh, "_load_rate_limits") as run:
                with self.assertRaises(quota_refresh.LocalUnavailable):
                    quota_refresh.load_rate_limits("codex", accounts.Account("a"), codex_home=home, root=self.root)
                run.assert_not_called()

    def test_recovery_rechecks_disabled_at_rpc(self):
        from agent_monitor.quota import quota_settings
        calls = self.root / "rpc-calls"
        with mock.patch.object(quota_settings, "disabled_status", return_value=({("account-a", "fixture@example.com")}, None)) as check:
            with self.assertRaisesRegex(quota_refresh.RefreshError, "复查授权"):
                self.codex_cli({}, recovery_mode="normal")
        check.assert_called()
        self.assertFalse(calls.exists())
        with self.assertRaisesRegex(quota_refresh.RefreshError, "复查授权"):
            self.codex_cli({}, recovery_mode="changed")
        self.assertFalse(calls.exists())
        self.codex_cli({"accountId": "account-a", "rateLimits": {"primary": {
            "windowDurationMins": 300, "usedPercent": 10}}}, recovery_mode="normal")
        self.assertEqual(calls.read_text().splitlines(), ["account/rateLimits/read"])

    def test_codex_uses_window_duration_and_matching_account(self):
        reading = self.codex_cli({"accountId": "account-a", "rateLimits": {
            "primary": {"usedPercent": 62, "windowDurationMins": 10080, "resetsAt": 1900000000},
            "secondary": {"usedPercent": 9, "windowDurationMins": 300, "resetsAt": 1800000000},
            "planType": "pro"}})
        self.assertEqual((reading.five_hour_pct, reading.seven_day_pct), (9, 62))
        self.assertEqual(reading.plan, "pro")
        self.assertTrue(reading.updated_at)

    def test_native_and_explicit_home_preserve_reset_credit_response(self):
        for explicit in (False, True):
            with self.subTest(explicit_home=explicit):
                reading = self.codex_cli({"accountId": "account-a", "rateLimits": {
                    "primary": {"usedPercent": 12, "windowDurationMins": 300}},
                    "rateLimitResetCredits": {"availableCount": 2, "credits": [
                        {"status": "available", "expiresAt": 1900000000}]}}, explicit_home=explicit)
                self.assertEqual(reading.reset_credits, {"available_count": 2, "credits": [{"expires_at": 1900000000}]})

    def test_codex_auth_response_retains_uncertainty_without_exposing_upstream_text(self):
        # Shape captured from the node-c CLI's failed quota RPC, with no secrets.
        error = {"code": -32603, "message":
                 'failed to fetch codex rate limits: GET https://example.test/private failed: '
                 '401 Unauthorized; content-type=text/plain; body=' + json.dumps({
                     "error": {"message": "private upstream detail", "code": "token_revoked"},
                     "status": 401})}
        with self.assertRaises(quota_refresh.RefreshError) as caught:
            self.codex_cli({}, error=error)
        message = str(caught.exception)
        self.assertIn("401/token_revoked", message)
        self.assertNotIn("重新登录", message)
        self.assertNotIn("更新", message)
        self.assertNotIn("private", message)
        self.assertNotIn("example.test", message)
        self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)
        self.assertEqual(caught.exception.failure["stage"], "quota_read")
        self.assertEqual(caught.exception.failure["http_status"], 401)
        self.assertEqual(caught.exception.failure["rpc_code"], -32603)

    def test_codex_only_unsupported_rpc_recommends_cli_update(self):
        for request_id in (1, 2):
            for error, upgrade in (({"code": -32601}, True),
                                   ({"code": -32603, "message": "private upstream detail"}, False),
                                   ({"code": -32603, "message": "body=not JSON token_revoked"}, False),
                                   ({"code": -32603, "message": 'body={"error": []}'}, False)):
                with self.subTest(request_id=request_id, error=error):
                    with self.assertRaises(quota_refresh.RefreshError) as caught:
                        self.codex_cli({}, error=error, error_id=request_id)
                    self.assertEqual("更新" in str(caught.exception), upgrade)
                    self.assertNotIn("private", str(caught.exception))
                    self.assertNotIn("重新登录", str(caught.exception))
                    self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)
                    self.assertEqual(caught.exception.failure["stage"], "initialize" if request_id == 1 else "quota_read")

    def test_codex_rejects_other_account_and_missing_identity(self):
        for identity in ("other", None):
            with self.subTest(identity=identity), self.assertRaises(quota_refresh.RefreshError):
                self.codex_cli({"accountId": identity, "rateLimits": {"primary": {
                    "usedPercent": 62, "windowDurationMins": 10080}}})

    def test_live_failure_preserves_cached_value_and_timestamp(self):
        old = RateLimits(3, None, 20, None, updated_at="2026-08-01T00:00:00Z")
        fresh = RateLimits(None, None, 55, None, updated_at="2026-09-08T00:00:00Z")

        def live(provider, account, **kwargs):
            if provider == "claude":
                raise quota_refresh.RefreshError("request failed")
            return fresh

        with mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=live),\
                mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=old),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=accounts.Account("a")),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=accounts.Account("b")):
            result = exporter._rate_limits(refresh=True)
        self.assertEqual(result["claude"]["updated_at"], old.updated_at)
        self.assertEqual(result["claude"]["seven_day_pct"], 20)
        self.assertEqual(result["claude"]["refresh_error"], "request failed")
        self.assertEqual(result["codex"]["updated_at"], fresh.updated_at)
        self.assertIsNone(result["codex"]["refresh_error"])

    def claude_with_tokens(self, responses, account_id="acct-1"):
        """Drive `_claude` against a stubbed read-only OAuth helper.

        `responses` maps token -> either an HTTPError to raise or the profile
        dict that token's credential resolves to.
        """
        import io, types, urllib.error

        class _Response(io.StringIO):
            def __enter__(self): return self
            def __exit__(self, *exc): return False

        helper = types.ModuleType("agent_monitor_usage")
        helper.OAUTH_BETA = "beta"
        helper.TIMEOUT_S = 5
        helper.read_tokens = lambda: iter(responses)
        helper.fetch = lambda token: {"five_hour": {"utilization": 11},
                                      "seven_day": {"utilization": 22}}
        helper.to_epoch = lambda value: None

        class _Opener:
            def open(self, request, timeout=None):
                token = request.headers["Authorization"].split(" ", 1)[1]
                outcome = responses[token]
                if isinstance(outcome, urllib.error.HTTPError):
                    raise outcome
                return _Response(json.dumps(outcome))

        helper._OPENER = _Opener()
        helper._OPENER.open = mock.Mock(wraps=helper._OPENER.open)
        self.claude_requests = helper._OPENER.open
        with mock.patch("agent_monitor.quota.quota_refresh.claude_oauth", helper):
            return quota_refresh._claude({"account_id": account_id})

    def test_missing_claude_credentials_and_mismatched_identity_remain_distinct(self):
        with self.assertRaises(quota_refresh.NotSignedIn):
            self.claude_with_tokens({})
        with self.assertRaises(quota_refresh.RefreshError) as caught:
            self.claude_with_tokens({"tok-a": {"account": {"uuid": "someone-else"}}})
        self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)
        reading = self.claude_with_tokens({"tok-a": {"account": {"uuid": "someone-else"}},
                                          "tok-b": {"account": {"uuid": "acct-1"}}})
        self.assertEqual((reading.five_hour_pct, reading.seven_day_pct), (11, 22))

    def test_claude_refusal_never_rotates_credentials(self):
        import urllib.error
        for status in (401, 403, 429):
            with self.subTest(status=status):
                refusal = urllib.error.HTTPError("u", status, "refused", {}, None)
                with self.assertRaises(quota_refresh.RefreshError) as caught:
                    self.claude_with_tokens({"tok-a": refusal,
                                             "tok-b": {"account": {"uuid": "acct-1"}}})
                self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)
                self.assertEqual(self.claude_requests.call_count, 1)
                self.assertEqual(caught.exception.failure["stage"], "profile_read")
                self.assertEqual(caught.exception.failure["http_status"], status)

    def test_a_claude_http_error_that_is_not_an_auth_refusal_stays_a_failure(self):
        """A 500 from a reachable endpoint is not a sign-out."""
        import urllib.error
        server_error = urllib.error.HTTPError("u", 500, "Server Error", {}, None)

        with self.assertRaises(quota_refresh.RefreshError) as caught:
            self.claude_with_tokens({"tok-a": server_error})
        self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)

    def test_a_codex_cli_too_old_to_answer_is_a_failure_not_a_sign_out(self):
        """The carve-out the requirement names, and the easiest one to lose.

        `receive()` also carries the `initialize` handshake, so classifying any
        JSON-RPC error as "not signed in" retires the alarm for an outdated CLI
        on a machine that is signed in — and retires it silently, because
        signed-out machines are reported as a state rather than a failure.
        """
        cases = {
            "error on the initialize handshake": {"error": {"code": -32601}},
            "error on the quota read": {"error": {"code": -32601}},
            "a result with no account field": {"rateLimits": {}},
            "a result naming another account": {"accountId": "someone-else"},
        }
        for label, response in cases.items():
            with self.subTest(label):
                with self.assertRaises(quota_refresh.RefreshError) as caught:
                    self.codex_cli(response)
                self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)

    def test_a_cached_signed_out_verdict_clears_as_soon_as_the_machine_is_used(self):
        """Bounds how long a stale "not signed in" label can survive.

        A passive export cannot tell a lapsed credential from a working one —
        that takes a query — so it republishes the last verdict an active
        refresh reached. After a re-sign-in that verdict is wrong, and the only
        two things that end it are the hourly active refresh and the first
        newer local reading. The second is what keeps the window short, and it
        is a property of which block wins rather than anything explicit, so it
        would regress without a sound.
        """
        account = accounts.Account("acct-1", "me@example.test", "pro")
        cached = quota_service.rate_limit_block(
            RateLimits(8, None, 41, None, updated_at="2026-09-14T00:00:00+00:00"), account
        )
        cached["refresh_error"] = None
        cached["signed_out"] = True

        def passive(local_reading):
            from agent_monitor.runtime import hub
            with mock.patch.object(hub.hub_config, "enabled", return_value=True),\
                    mock.patch("agent_monitor.quota.quota_service.read_cache",
                               return_value={"claude": cached, "codex": cached}),\
                    mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=local_reading),\
                    mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                    mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=account),\
                    mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=None):
                return exporter._rate_limits(refresh=False)["claude"]

        # Signed back in but not used yet: the old verdict is all there is.
        self.assertIs(passive(None)["signed_out"], True)
        # Used once, so there is a newer reading than the cache: verdict gone.
        used = passive(RateLimits(3, None, 12, None, updated_at="2026-09-15T12:00:00+00:00"))
        self.assertIs(used["signed_out"], False)

    def test_a_restored_cache_never_publishes_an_error_beside_a_signed_out_flag(self):
        """Both producer halves of that invariant, which mutation showed untested.

        The consumer resolves the contradiction toward reporting the error, so a
        regression here is not silent — it is the *opposite* bug: a genuinely
        signed-out machine whose cached block still carries a stale error string
        goes back to being reported as a failure, which is the complaint this
        change exists to remove.
        """
        from agent_monitor.runtime import hub
        account = accounts.Account("acct-1", "me@example.test", "pro")
        lapsed = quota_service.rate_limit_block(
            RateLimits(8, None, 41, None, updated_at="2026-09-14T00:00:00+00:00"), account
        )
        lapsed["refresh_error"] = None
        lapsed["signed_out"] = True

        # (a) the hub is unreachable, so the cached block is restored and stamped.
        with mock.patch("agent_monitor.quota.quota_service.read_cache",
                        return_value={"claude": lapsed, "codex": lapsed}),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=account),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=account),\
                mock.patch.object(hub, "request_quota_refresh",
                                  side_effect=hub.QuotaRequestError("Hub is unreachable")):
            restored = exporter._gui_rate_limits()
        for provider in ("claude", "codex"):
            self.assertTrue(restored[provider]["refresh_error"])
            self.assertIs(restored[provider]["signed_out"], False)

        # (b) an active refresh fails; the cache keeps the newer reading but must
        # take this query's `signed_out` along with its error, not the old one.
        newer = dict(lapsed, updated_at="2026-09-16T00:00:00+00:00")
        written = {}
        with mock.patch.object(hub.hub_config, "enabled", return_value=True),\
                mock.patch("agent_monitor.quota.quota_service.read_cache",
                           return_value={"claude": newer, "codex": newer}),\
                mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=account),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=account),\
                mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits",
                           side_effect=quota_refresh.RefreshError("Quota request timed out")),\
                mock.patch("agent_monitor.snapshots.exporter.json.dump", side_effect=lambda obj, *a, **k: written.update(obj)),\
                mock.patch("agent_monitor.snapshots.exporter.os.fsync"), mock.patch("agent_monitor.snapshots.exporter.os.chmod"):
            exporter._rate_limits(refresh=True)
        for provider in ("claude", "codex"):
            self.assertEqual(written[provider]["refresh_error"], "Quota request timed out")
            self.assertIs(written[provider]["signed_out"], False)

    def test_account_operation_keeps_the_newer_codex_check_on_both_rows(self):
        from agent_monitor.accounts.codex_accounts import Manager
        from parsers.codex_profiles import SessionLinks

        manager = Manager(self.root / "state/codex-accounts")
        self.addCleanup(manager.close)
        account = accounts.Account("fixture-workspace", "fixture@example.test")
        entry = manager.add(account.label, account.account_id)
        directory = manager.directory(entry["id"])
        record = manager.read(directory)
        record["operation"] = {"id": "fixture", "stage": "checking"}
        cache = self.root / "state/quota_snapshot.json"
        before, checked, after = ("2026-11-18T%02d:00:00+00:00" % hour for hour in (12, 13, 14))
        for state in ("succeeded", "failed", "paused", "skipped"):
            for observed in (before, after):
                with self.subTest(state=state, observed=observed):
                    cache.unlink(missing_ok=True)
                    prior = quota_service.rate_limit_block(RateLimits(8, None, 41, None,
                        updated_at=checked, quota_observation={"source": "active_query", "observed_at": checked}),
                        account)
                    prior.update(query_state=state, signed_out=state == "failed",
                        refresh_error=None if state == "succeeded" else "previous check",
                        refresh_failure={"stage": "login"} if state == "failed" else None,
                        refresh_pause={"id": "held"} if state == "paused" else None,
                        refresh_attempted_at=before if state == "skipped" else checked,
                        refresh_skip={"checked_at": checked} if state == "skipped" else None)
                    prior["managed_accounts"] = [dict(prior, account_profile="monitor-" + entry["id"])]
                    quota_service.save_cache(cache, {"codex": prior}, session_links=SessionLinks())
                    manager.update(directory, record, before={"observed_at": observed, "seven_day_used_pct": 19})
                    saved = quota_service.read_cache(cache)["codex"]
                    native, managed = saved, saved["managed_accounts"][0]
                    for row in (native, managed):
                        self.assertEqual(row["seven_day_pct"], 41 if observed == before else 19)
                        self.assertEqual(row["query_state"], state if observed == before else "succeeded")
                        self.assertEqual(row["refresh_attempted_at"],
                                         prior["refresh_attempted_at"] if observed == before else after)
                        for field in ("refresh_skip", "refresh_failure", "refresh_error", "refresh_pause"):
                            self.assertEqual(row.get(field), prior[field] if observed == before else None, field)
                    self.assertEqual(native["signed_out"], observed == before and state == "failed")

    def test_codex_direct_writes_separate_usage_from_check_and_keep_current_limits(self):
        from parsers.codex_profiles import SessionLinks

        cache = self.root / "state/quota_snapshot.json"
        account = accounts.Account("fixture-workspace", "fixture@example.test")
        before, checked, after = ("2026-11-18T%02d:00:00+00:00" % hour for hour in (12, 13, 14))
        prior = quota_service.rate_limit_block(RateLimits(8, None, 41, None, updated_at=checked), account)
        prior.update(refresh_attempted_at=checked, query_state="succeeded", signed_out=False, refresh_error=None)
        for reason, attempted, label, expected in (
                ("paused", before, account.label, "succeeded"),
                ("blocked", None, account.label, "blocked"),
                ("paused", checked, account.label, "paused"),
                ("paused", before, "other@example.test", "paused")):
            with self.subTest(reason=reason, attempted=attempted, label=label):
                cache.unlink(missing_ok=True)
                quota_service.save_cache(cache, {"codex": prior}, session_links=SessionLinks())
                incoming = dict(prior, updated_at=after, seven_day_pct=19, account_label=label,
                                refresh_attempted_at=attempted, query_state=reason, refresh_error=reason)
                if reason == "paused":
                    incoming.update(refresh_pause={"id": "hold"}, pre_pause_query={"query_state": "failed"})
                quota_service.save_cache(cache, {"codex": incoming}, session_links=SessionLinks())
                saved = quota_service.read_cache(cache)["codex"]
                self.assertEqual((saved["account_label"], saved["seven_day_pct"]), (label, 19))
                self.assertEqual(saved["query_state"], expected)
                self.assertEqual(saved.get("refresh_pause") is not None, expected == "paused")
                self.assertEqual("pre_pause_query" in saved, expected == "paused")

    def test_scheduled_passive_cache_save_keeps_newer_observation_and_active_outcome(self):
        from parsers.codex_profiles import SessionLinks
        account = accounts.Account("fixture-workspace", "fixture@example.test", "pro")
        cache = self.root / "state/quota_snapshot.json"
        links = SessionLinks()
        for provider in ("claude", "codex"):
            for error in (None, "previous active query failed"):
                with self.subTest(provider=provider, previous_error=error):
                    newer = quota_service.rate_limit_block(RateLimits(8, None, 41, None,
                        updated_at="2026-11-18T13:00:00+00:00"), account)
                    newer.update(refresh_error=error, query_state="succeeded" if error is None else "failed",
                        refresh_attempted_at="2026-11-18T13:00:00+00:00", signed_out=False)
                    passive = quota_service.rate_limit_block(RateLimits(20, None, 60, None,
                        updated_at="2026-11-18T12:00:00+00:00"), account)
                    self.assertNotIn("refresh_error", passive)
                    quota_service.save_cache(cache, {provider: newer}, session_links=links)
                    quota_service.save_cache(cache, {provider: passive}, session_links=links)
                    saved = quota_service.read_cache(cache)[provider]
                    for field in ("updated_at", "five_hour_pct", "seven_day_pct", "refresh_error",
                                  "query_state", "refresh_attempted_at"):
                        self.assertEqual(saved[field], newer[field], field)

    def test_scheduled_collection_continues_after_a_newer_recovery_cache_write(self):
        from agent_monitor.runtime import hub
        from parsers.codex_profiles import SessionLinks
        account = accounts.Account("fixture-workspace", "fixture@example.test", "pro")
        older = RateLimits(20, None, 60, None, updated_at="2026-11-18T12:00:00+00:00")
        newer = quota_service.rate_limit_block(RateLimits(8, None, 41, None,
            updated_at="2026-11-18T13:00:00+00:00"), account)
        newer.update(refresh_error=None, query_state="succeeded", signed_out=False)
        save = quota_service.save_cache
        injected = False
        def interleaved_save(path, result, **options):
            nonlocal injected
            if not injected:
                injected = True
                save(path, {provider: dict(newer) for provider in ("claude", "codex")}, **options)
            return save(path, result, **options)
        with mock.patch.object(hub, "native_quota_due", return_value=False), \
                mock.patch.object(quota_service.accounts, "claude_account", return_value=account), \
                mock.patch.object(quota_service.accounts, "codex_account", return_value=account), \
                mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=older), \
                mock.patch.object(quota_service.codex, "load_rate_limits", return_value=older), \
                mock.patch.object(quota_service, "managed_codex_rate_limits", return_value=[]), \
                mock.patch.object(quota_service, "save_cache", side_effect=interleaved_save), \
                mock.patch.object(quota_refresh, "load_rate_limits", side_effect=AssertionError("no active native query")):
            result = quota_service.rate_limits(refresh=True, scheduled=True, root=self.root)
        self.assertEqual(set(result), {"claude", "codex"})
        saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")
        for provider in ("claude", "codex"):
            self.assertEqual(saved[provider]["updated_at"], newer["updated_at"])
            self.assertEqual(saved[provider]["query_state"], "succeeded")

    def test_no_account_is_a_state_rather_than_an_error(self):
        """Not signing a machine into a provider is a choice, not a fault.

        It used to raise the same RefreshError as a timeout, so the one
        distinction that matters downstream — is there anything to fix — was
        gone by the time the exporter saw it.
        """
        with self.assertRaises(quota_refresh.NotSignedIn):
            quota_refresh.load_rate_limits("claude", None)
        # Still a RefreshError, so callers that only care that no reading was
        # taken keep working unchanged.
        self.assertTrue(issubclass(quota_refresh.NotSignedIn, quota_refresh.RefreshError))

    def test_the_reader_child_reports_which_of_the_two_it_hit(self):
        """The class has to survive a process boundary, so it travels as data.

        Recovering it by matching the message text instead would make every
        future rewording a silent reclassification.
        """
        payload = json.dumps({"error": "not signed in", "signed_out": True})
        child = SimpleNamespace(
            pid=0, returncode=1, communicate=lambda _input, timeout=None: (payload, "")
        )
        with mock.patch("agent_monitor.quota.quota_refresh.subprocess.Popen", return_value=child):
            with self.assertRaises(quota_refresh.NotSignedIn):
                quota_refresh.load_rate_limits("claude", accounts.Account("a"))

        payload = json.dumps({"error": "timed out", "signed_out": False})
        with mock.patch("agent_monitor.quota.quota_refresh.subprocess.Popen", return_value=child):
            with self.assertRaises(quota_refresh.RefreshError) as caught:
                quota_refresh.load_rate_limits("claude", accounts.Account("a"))
        self.assertNotIsInstance(caught.exception, quota_refresh.NotSignedIn)

    def test_exporter_publishes_a_signed_out_block_with_no_error(self):
        with mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits",
                        side_effect=quota_refresh.NotSignedIn("no account")),\
                mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=None):
            result = exporter._rate_limits(refresh=True)
        for provider in ("claude", "codex"):
            self.assertIsNone(result[provider]["refresh_error"])
            self.assertIs(result[provider]["signed_out"], True)

    def test_without_an_active_query_a_missing_credential_still_publishes_a_block(self):
        """The bug this closes: no block at all, read as "your exporter is old".

        A machine that has never signed in has no reading and no account, so
        this path used to publish nothing for the provider — and an absent block
        cannot say which of the two it is. The server's only reading of it was
        that the exporter was too old to confirm quota refresh, which named a
        remedy the reader did not need.
        """
        with mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=None):
            result = exporter._rate_limits(refresh=False)
        for provider in ("claude", "codex"):
            self.assertIsInstance(result[provider], dict)
            self.assertIs(result[provider]["signed_out"], True)
            # Absent, not null. This export ran no active query, and null is the
            # value that claims one ran and succeeded.
            self.assertNotIn("refresh_error", result[provider])

    def test_a_signed_in_machine_with_no_reading_yet_is_left_exactly_as_it_was(self):
        """The new block is for the signed-out case only.

        A machine that is signed in but has not read a quota yet publishes None,
        the same as before — it has no fact the server lacks, and other readers
        rely on that shape. Narrowing it this way is what keeps the change to
        the one case that was being misreported.
        """
        with mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=accounts.Account("a")),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=accounts.Account("b")):
            result = exporter._rate_limits(refresh=False)
        for provider in ("claude", "codex"):
            self.assertIsNone(result[provider])

    def test_no_cached_reading_still_reports_refresh_failure(self):
        with mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=quota_refresh.RefreshError("failed")),\
                mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None):
            result = exporter._rate_limits(refresh=True)
        self.assertEqual(result["claude"]["updated_at"], "")
        self.assertEqual(result["codex"]["refresh_error"], "failed")

    def test_failure_without_timestamp_survives_server_projection(self):
        admission = SimpleNamespace(admitted=[SimpleNamespace(host="node-d", meta={
            "rate_limits": {"claude": {"updated_at": "", "refresh_error": "failed"}}})])
        with mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-b"),\
                mock.patch("agent_monitor.quota.quota_view.quota_unavailable_reason", return_value="No reading"):
            result = server.QUOTA_VIEW.live_from_admission(admission)
        self.assertEqual(result["claude"]["accounts"], [])
        self.assertEqual(result["claude"]["refresh_errors"], [{"machine": "node-d", "reason": "failed"}])
        self.assertIn("无法确认", result["codex"]["refresh_errors"][0]["reason"])

    def test_failure_projection_keeps_identity_profile_and_query_state_without_diagnostics(self):
        block = {"account_id": "workspace", "account_label": "fixture@example.test",
                 "account_profile": "fixture-profile", "query_state": "blocked",
                 "refresh_error": "shared pause", "signed_out": False}
        admission = SimpleNamespace(admitted=[SimpleNamespace(host="node-a", meta={
            "rate_limits": {"codex": {"signed_out": True, "managed_accounts": [block]}}})])
        with mock.patch("agent_monitor.quota.quota_view.hub.enabled", return_value=False), \
                mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-a"):
            result = server.QUOTA_VIEW.live_from_admission(admission)
        error = result["codex"]["refresh_errors"][0]
        for key in ("account_id", "account_label", "account_profile", "query_state"):
            self.assertEqual(error[key], block[key])
        self.assertNotIn("failure", error)

    def test_a_just_switched_account_is_not_reported_as_an_old_exporter(self):
        """The bug this closes: switching accounts blamed the exporter.

        A passive export omits `refresh_error` and carries the key over from its
        quota cache only while the cache names the account now signed in. The
        first passive round after a switch therefore publishes a block without
        it — a current exporter behaving correctly, which the server read as one
        too old to confirm a refresh and told the reader to update. The other
        provider, whose account did not change, kept the key in the same export,
        which is what made the machine's own two rows disagree.
        """
        signed_in = accounts.Account("account-new", "new@example.test", "max")
        reading = RateLimits(24, None, 34, None, updated_at="2026-09-19T03:03:47Z")
        # Same machine, one provider switched and one not, as the hub saw it.
        stale_cache = {"claude": {**quota_service.rate_limit_block(
            RateLimits(22, None, 18, None, updated_at="2026-09-19T02:40:43Z"),
            accounts.Account("account-old", "old@example.test", "max")),
            "refresh_error": None, "signed_out": False}}
        with mock.patch("agent_monitor.hub_config.enabled", return_value=True),\
                mock.patch("agent_monitor.quota.quota_service.read_cache", return_value=stale_cache),\
                mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=reading),\
                mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=signed_in),\
                mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=None):
            blocks = exporter._rate_limits(refresh=False)
        self.assertNotIn("refresh_error", blocks["claude"])

        admission = SimpleNamespace(admitted=[
            SimpleNamespace(host="node-c", meta={"rate_limits": blocks})])
        with mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-b"),\
                mock.patch("agent_monitor.quota.quota_view.quota_unavailable_reason", return_value="No reading"):
            result = server.QUOTA_VIEW.live_from_admission(admission)
        self.assertEqual(result["claude"]["refresh_errors"], [])
        # The reading it did publish is still the one on the row, with its own
        # age left to say how current it is.
        entry = result["claude"]["accounts"][0]
        self.assertEqual(entry["seven_day_used_pct"], 34)
        self.assertEqual(entry["account_id"], "account-new")

    def test_an_exporter_older_than_both_keys_is_still_named(self):
        """The discriminator must not silence the case it was built to keep.

        An exporter predating `signed_out` predates `refresh_error` too, so a
        block carrying neither is the one that genuinely cannot confirm that an
        active refresh ran.
        """
        block = quota_service.rate_limit_block(
            RateLimits(8, None, 55, None, updated_at="2026-09-08T12:00:00Z"),
            accounts.Account("account-a"))
        block.pop("refresh_error", None)
        block.pop("signed_out", None)
        admission = SimpleNamespace(admitted=[
            SimpleNamespace(host="node-a", meta={"rate_limits": {"claude": block}})])
        with mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-b"),\
                mock.patch("agent_monitor.quota.quota_view.quota_unavailable_reason", return_value="No reading"):
            result = server.QUOTA_VIEW.live_from_admission(admission)
        self.assertEqual(result["claude"]["refresh_errors"][0]["machine"], "node-a")
        self.assertIn("无法确认", result["claude"]["refresh_errors"][0]["reason"])

    def test_success_then_failure_keeps_latest_reading_and_current_presence(self):
        account = accounts.Account("account-a", "a@example.test", "pro")
        newest = quota_service.rate_limit_block(
            RateLimits(8, None, 55, None, updated_at="2026-09-08T12:00:00Z"), account)
        newest["refresh_error"] = None
        latest_entry = quota_view.account_entry(newest, ["node-d"], "node-d")
        key, record = account_memory.account_memory_entry("claude", latest_entry)
        memory = {"version": 1, "accounts": {key: record}}
        old = RateLimits(2, None, 20, None, updated_at="2026-09-08T08:00:00Z")
        for cached in (old, None):
            with self.subTest(cache_present=cached is not None),\
                    mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=quota_refresh.RefreshError("offline")),\
                    mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=cached),\
                    mock.patch("agent_monitor.quota.quota_service.codex.load_rate_limits", return_value=None),\
                    mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=account),\
                    mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=None),\
                    mock.patch("agent_monitor.http_server.ACCOUNT_MEMORY.read", return_value=("valid", memory)),\
                    mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-d"),\
                    mock.patch("agent_monitor.quota.quota_view.quota_unavailable_reason", return_value="No reading"):
                blocks = exporter._rate_limits(refresh=True)
                admission = SimpleNamespace(admitted=[SimpleNamespace(host="node-d", meta={"rate_limits": blocks})])
                result = server.QUOTA_VIEW.live_from_admission(admission)
                server.QUOTA_VIEW.merge_remembered(result)
                entry = result["claude"]["accounts"][0]
                self.assertEqual(entry["seven_day_used_pct"], 55)
                self.assertEqual(entry["updated_at"], record["observed_at"])
                self.assertEqual(entry["presence"], "in_use")
                self.assertEqual(entry["machines"], ["node-d"])
                self.assertEqual(entry["account_plan"], "pro")
                self.assertEqual(result["claude"]["refresh_errors"][0]["reason"], "offline")

    def test_refresh_status_is_normalized_at_consumer_boundary(self):
        for value in (None, "offline", "", " ", False, {}, json.loads("1e400")):
            with self.subTest(value=value):
                block = quota_service.rate_limit_block(
                    RateLimits(8, None, 55, None, updated_at="2026-09-08T12:00:00Z"),
                    accounts.Account("account-a"))
                block["refresh_error"] = value
                admission = SimpleNamespace(admitted=[SimpleNamespace(host="node-d", meta={
                    "rate_limits": {"claude": block}})])
                with mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-d"),\
                        mock.patch("agent_monitor.quota.quota_view.quota_unavailable_reason", return_value="No reading"):
                    result = server.QUOTA_VIEW.live_from_admission(admission)
                json.dumps(result, allow_nan=False)
                self.assertEqual(result["claude"]["accounts"][0]["seven_day_used_pct"], 55)
                errors = result["claude"]["refresh_errors"]
                if value is None:
                    self.assertEqual(errors, [])
                else:
                    self.assertEqual(len(errors), 1)
                    self.assertEqual(errors[0]["reason"], "offline") if value == "offline" else self.assertIn("无效", errors[0]["reason"])

    def test_memory_replacement_does_not_borrow_a_healthy_machine_source(self):
        account = accounts.Account("a", "a@example.test")
        old = quota_service.rate_limit_block(RateLimits(2, None, 20, None, updated_at="2026-09-29T01:00:00Z"), account)
        old["refresh_error"] = None
        failed = {**old, "refresh_error": "offline"}
        latest = {**old, "updated_at": "2026-09-29T07:00:00Z", "seven_day_pct": 80}
        key, record = account_memory.account_memory_entry("claude", quota_view.account_entry(latest, ["node-b"], "node-b"))
        for remembered in (False, True):
            admission = SimpleNamespace(admitted=[
                SimpleNamespace(host="node-d", meta={"rate_limits": {"claude": old}}),
                SimpleNamespace(host="node-b", meta={"rate_limits": {"claude": failed}}),
            ])
            with self.subTest(remembered=remembered),\
                    mock.patch("agent_monitor.http_server.ACCOUNT_MEMORY.read", return_value=("valid", {"version": 1, "accounts": {key: record} if remembered else {}})),\
                    mock.patch("agent_monitor.quota.quota_view.self_machine_name", return_value="node-d"),\
                    mock.patch("agent_monitor.quota.quota_view.quota_unavailable_reason", return_value="No reading"):
                result = server.QUOTA_VIEW.live_from_admission(admission)
                server.QUOTA_VIEW.merge_remembered(result)
                entry = result["claude"]["accounts"][0]
                self.assertEqual(entry["reading_from"], None if remembered else "node-d")
                self.assertEqual(entry["seven_day_used_pct"], 80 if remembered else 20)
                self.assertEqual(entry["updated_at"], record["observed_at"] if remembered else old["updated_at"])


class RefreshRoundTests(unittest.TestCase):
    def status(self, started="new", completed="done", syncing=False, success=True):
        return {"instance_id": "server-a", "started_at": started, "completed_at": completed,
                "syncing": syncing, "terminal": not syncing,
                "machines": [{"name": "node-d", "admitted": success,
                              "last_attempt_outcome": "success" if success else "failure",
                              "last_attempt_ts": completed}]}

    def run_round(self, before=None, initial=None, polled=None, final=None, errors=None, timeout=2, clock=None):
        initial = initial or self.status()
        final = final or initial
        calls = []

        def get(path, method="GET"):
            calls.append(path)
            if path == "/api/sync-status":
                return (before or self.status(started="old")) if len(calls) == 1 else (polled or initial)
            if path == "/api/refresh":
                self.assertEqual(method, "POST")
                return initial
            return {"sync": final,
                    "rate_limits": {p: {"refresh_errors": errors or []} for p in ("claude", "codex")}}

        kwargs = {"clock": clock} if clock else {}
        return refresh.refresh(get, {"node-d"}, timeout=timeout, sleep=lambda _: None, **kwargs)

    def test_success_is_the_requested_round(self):
        self.assertEqual(self.run_round(), [])

    def test_join_running_round(self):
        busy = self.status(completed=None, syncing=True)
        self.assertEqual(self.run_round(before=busy, initial=busy, polled=self.status(), final=self.status()), [])

    def test_terminal_failed_machine_is_partial(self):
        self.assertIn("data refresh failed", self.run_round(initial=self.status(success=False))[0])

    def test_provider_failure_is_partial(self):
        errors = [{"machine": "node-d", "reason": "login expired"}]
        self.assertEqual(len(self.run_round(errors=errors)), 2)

    def test_old_completed_round_is_not_success(self):
        with self.assertRaises(refresh.RefreshError):
            self.run_round(initial=self.status(started="old"))

    def test_restarted_server_and_superseding_round_are_not_success(self):
        for field, value in (("instance_id", "server-b"), ("started_at", "next")):
            final = self.status()
            final[field] = value
            with self.subTest(field=field), self.assertRaises(refresh.RefreshError):
                self.run_round(final=final)

    def test_wait_is_bounded(self):
        busy = self.status(completed=None, syncing=True)
        ticks = iter([0, 3])
        with self.assertRaisesRegex(refresh.RefreshError, "wait limit"):
            self.run_round(initial=busy, clock=lambda: next(ticks))


if __name__ == "__main__":
    unittest.main()
