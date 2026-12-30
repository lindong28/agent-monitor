"""Account-scope admission exercised through the real isolated stdio peer."""
import json
import os
from pathlib import Path
import copy
import fcntl
import threading
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from contextlib import nullcontext, contextmanager
import test_codex_accounts
import test_quota_auth_recovery
from agent_monitor.accounts import codex_accounts as ca, account_holds


class AccountScopeTests(unittest.TestCase):
    setUp = test_codex_accounts.AccountActionsTests.setUp
    account = test_codex_accounts.AccountActionsTests.account
    wait = test_codex_accounts.AccountActionsTests.wait
    calls = test_codex_accounts.AccountActionsTests.calls

    def test_scope_parser_requires_actual_transport_and_rpc_context(self):
        from agent_monitor.quota.codex_quota import authentication_quota_transport
        message = 'failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed: 401 Unauthorized; content-type=application/json; body='
        body = {"error": {"code": "token_revoked"}}
        error = {"code": -32603, "message": message + json.dumps(body)}
        self.assertTrue(authentication_quota_transport(error, "account/rateLimits/read"))
        self.assertTrue(authentication_quota_transport({**error, "message": error["message"].replace("application/json;", "application/json; charset=utf-8;")}, "account/rateLimits/read"))
        for candidate, method in ((error, "account/read"), (error, "other"),
                ({**error, "code": -32601}, "account/rateLimits/read"),
                ({**error, "message": message + json.dumps({**body, "status": 500})}, "account/rateLimits/read"),
                ({**error, "message": message + "not-json"}, "account/rateLimits/read")):
            with self.subTest(candidate=candidate, method=method):
                self.assertFalse(authentication_quota_transport(candidate, method))

    def test_expired_account_does_not_block_following_account(self):
        rows = self.accounts()[:2]
        def peer(directory, cancelled):
            self.scenario = "scoped_expired" if self.manager.read(directory)["email"].startswith("a@") else "success"
            return ca.Rpc(directory, cancelled)
        self.manager.rpc_factory = peer
        self.manager.start_refresh_batch([r["id"] for r in rows])
        failed, succeeded = [self.wait(r["id"]) for r in rows]
        self.assertEqual(failed["operation"]["failure"]["category"], "needsReauth")
        self.assertEqual(failed["operation"]["diagnostics"]["rpc_failure"]["upstream_code"], "token_expired")
        self.assertIsNotNone(failed["account_quota_pause"])
        self.assertIsNone(self.manager.controls.read("codex").get("pause"))
        self.assertEqual(succeeded["operation"]["stage"], "succeeded")
        self.assertEqual(len(self.spawned), 2)
        self.assertNotIn("account/read", [c["method"] for c in self.calls(rows[0])])

    def test_historical_auth_refusal_can_be_explicitly_isolated_without_disabling(self):
        rows = self.accounts()[:2]
        # Simulates a pre-upgrade refusal: diagnostics exist, strict admission
        # evidence was not retained. Only operator attribution may narrow it.
        self.scenario = "quota_rpc_diagnostic"
        self.manager.start_refresh_batch([r["id"] for r in rows])
        failed, skipped = [self.wait(r["id"]) for r in rows]
        pause = self.manager.controls.read("codex")["pause"]
        self.assertEqual(skipped["operation"]["failure"]["category"], "locallyPaused")
        before_calls = len(self.spawned)
        self.manager.attribute_account_pause(failed["id"], failed["operation"]["id"], pause["id"])
        result = self.manager.view(self.manager.directory(failed["id"]))
        self.assertFalse(result.get("disabled"))
        self.assertIsNotNone(result["account_quota_pause"])
        self.assertIsNone(self.manager.controls.read("codex").get("pause"))
        self.assertEqual(len(self.spawned), before_calls, "attribution is local only")
        local = account_holds.controls(self.root, failed["account_id"], failed["email"]).read("codex")
        self.assertFalse(local.get("rejected_credentials"), "historical credential proof must not be invented")
        self.scenario = "success"
        self.manager.start_refresh_batch([r["id"] for r in rows])
        succeeded = self.wait(rows[1]["id"])
        self.assertEqual(succeeded["operation"]["stage"], "succeeded")
        self.assertEqual(len(self.spawned), before_calls + 1)
        self.assertEqual(self.manager.view(self.manager.directory(failed["id"]))["operation"], failed["operation"])

    def test_attribution_rejects_stale_source_and_existing_account_hold(self):
        row = self.accounts()[0]
        self.scenario = "quota_rpc_diagnostic"
        self.manager.start(row["id"], refresh_only=True)
        failed = self.wait(row["id"])
        state = self.manager.controls.read("codex")
        pause = state["pause"]
        for bad in ("source", "identity", "code"):
            with self.subTest(bad=bad):
                modified = copy.deepcopy(state)
                if bad == "source": modified["pause"]["source"]["operation_id"] = "other"
                if bad == "identity": modified["pause"]["failure"]["account_fingerprint"] = "other"
                if bad == "code": modified["pause"]["failure"]["upstream_code"] = "unknown"
                self.manager.controls._save("codex", modified)
                with self.assertRaises(ca.ActionError):
                    self.manager.attribute_account_pause(row["id"], failed["operation"]["id"], pause["id"])
                self.assertEqual(self.manager.controls.read("codex")["pause"], modified["pause"])
        self.manager.controls._save("codex", state)
        local = account_holds.controls(self.root, row["account_id"], row["email"])
        lease = local.acquire("codex")
        lease.pause("anotherHold")
        lease.close()
        previous = local.read("codex")
        with self.assertRaises(ca.ActionError):
            self.manager.attribute_account_pause(row["id"], failed["operation"]["id"], pause["id"])
        self.assertEqual(local.read("codex"), previous)
        self.assertEqual(self.manager.controls.read("codex")["pause"], pause)

    def test_scoped_recovery_uses_private_rejection_proof_not_diagnostics(self):
        from agent_monitor.quota import quota_refresh, codex_quota
        from parsers.accounts import Account
        for proof_mode in ("valid", "missing", "changed"):
            with self.subTest(proof_mode=proof_mode):
                root = self.root / proof_mode
                manager = ca.Manager(root / "state/codex-accounts")
                self.addCleanup(manager.close)
                row = manager.add("one@example.test", "workspace")
                test_codex_accounts.seed_auth(manager, row)
                home = manager.directory(row["id"]) / "codex"
                account = Account(row["account_id"], row["email"])
                profile = "monitor-" + row["id"]
                facts = dict(stage="quota_read", kind="rpc_error", http_status=401, upstream_code="token_expired",
                    account_profile=profile, account_fingerprint=quota_refresh.account_fingerprint("codex", account))
                local = account_holds.controls(root / "state", account.account_id, account.label)
                lease = local.acquire("codex")
                lease.pause("quotaAuthenticationFailed", failure=facts)
                lease.close()
                original = local.read("codex")["pause"]
                child = mock.Mock(returncode=1)
                digest = codex_quota.credential_digest(home / "auth.json")
                payload = dict(error="refused", failure=facts, authentication_recovery={"outcome":"quota_failed"})
                if proof_mode != "missing": payload["account_quota_rejection"] = digest if proof_mode == "valid" else "0" * 64
                child.communicate.return_value = json.dumps(payload), ""
                with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child), \
                     mock.patch.object(quota_refresh.network_policy, "child_environment", return_value={}):
                    with self.assertRaises(quota_refresh.RefreshError):
                        quota_refresh.load_rate_limits("codex", account, root=root, codex_home=home,
                            probe_pause_id=original["id"], account_profile=profile, pause_scope="account", renew_auth=True, admitted_probe={})
                shared = manager.controls.read("codex")
                if proof_mode == "valid":
                    self.assertIsNone(shared.get("pause"))
                    self.assertIn(digest, local.read("codex")["rejected_credentials"])
                    # A different identity can still acquire the shared lane.
                    independent = manager.controls.acquire("codex")
                    independent.close()
                else:
                    self.assertIsNotNone(shared.get("pause"))
                    self.assertFalse(local.read("codex").get("rejected_credentials"))

    def test_unreadable_rejected_credential_history_blocks_alias_and_login(self):
        rows = self.accounts()
        local = account_holds.controls(self.root, rows[0]["account_id"], rows[0]["email"])
        local.root.mkdir(parents=True)
        for content in ("{broken", json.dumps({"version": 1, "rejected_credentials": []})):
            with self.subTest(content=content):
                (local.root / "codex.json").write_text(content)
                self.assertTrue(account_holds.blocked(self.root, rows[1]["account_id"], rows[1]["email"], allow_rejected_login=True))
                self.assertFalse(self.manager.view(self.manager.directory(rows[1]["id"]))["login_required"])
                self.assertIn("无法核实", self.manager.view(self.manager.directory(rows[1]["id"]))["restriction_messages"]["credential_protection"])
                self.manager.start(rows[1]["id"], login_only=True)
                result = self.wait(rows[1]["id"])
                self.assertEqual(result["operation"]["failure"]["category"], "locallyPaused")
                self.assertEqual(self.spawned, [])

    def accounts(self):
        rows = [self.account(f"{name}@example.test", f"workspace-{name}") for name in "abc"]
        for row in rows:
            path = self.manager.directory(row["id"]) / "codex/auth.json"
            auth = json.loads(path.read_text())
            auth["tokens"]["access_token"] = row["email"] + "-fixture"
            path.write_text(json.dumps(auth))
        return rows

    def test_paused_operation_survives_ordinary_prepare_and_partial_batch(self):
        rows = self.accounts()
        self.scenario = "scoped_revoked"
        self.manager.start(rows[1]["id"], refresh_only=True)
        failed = self.wait(rows[1]["id"])
        self.assertEqual(failed["operation"]["failure"]["category"], "needsReauth")
        originals = {row["id"]: self.manager.read(self.manager.directory(row["id"])) for row in rows}
        for options in ({}, {"refresh_only": True}, {"login_only": True}):
            with self.subTest(options=options), self.assertRaises(ca.ActionError):
                self.manager.start(rows[1]["id"], **options)
            self.assertEqual(self.manager.read(self.manager.directory(rows[1]["id"])), originals[rows[1]["id"]])
        with self.assertRaises(ca.ActionError):
            self.manager.start_batch(None, {row["id"] for row in rows[:2]})
        self.assertIsNone(self.manager.read_batch())
        # Model a hold appearing after the batch's initial list snapshot.
        stale = copy.deepcopy(self.manager.list())
        for row in stale["accounts"]:
            row["account_quota_pause"] = None
        with mock.patch.object(self.manager, "list", return_value=stale), self.assertRaises(ca.ActionError):
            self.manager.start_batch(None, {row["id"] for row in rows[:2]})
        for row in rows:
            self.assertEqual(self.manager.read(self.manager.directory(row["id"])), originals[row["id"]])
        self.assertIsNone(self.manager.read_batch())
        self.assertFalse(self.manager.jobs)

        batch = {"id": "fixture-send-batch", "profile_ids": [row["id"] for row in rows[:2]]}
        ca.write_record(self.manager.root / "batch.json", batch)
        with self.assertRaises(ca.ActionError):
            self.manager.retry_batch(batch["id"])
        for row in rows:
            self.assertEqual(self.manager.read(self.manager.directory(row["id"])), originals[row["id"]])
        self.assertEqual(self.manager.read_batch(), batch)
        self.assertFalse(self.manager.jobs)

    def test_batch_rollback_preserves_update_before_profile_lock(self):
        rows = self.accounts()[:2]
        ids = [row["id"] for row in rows]
        first = self.manager.directory(ids[0])
        baseline = self.manager.read(first)
        prepare = self.manager.prepare
        for action in ("start", "retry", "refresh"):
            with self.subTest(action=action):
                ca.write_record(first / "profile.json", baseline)
                batch = {"id": "fixture-send-batch", "profile_ids": ids}
                ca.write_record(self.manager.root / "batch.json", batch)
                expected = copy.deepcopy(baseline)
                expected["disabled"] = True
                expected["reviewed_operation_id"] = "concurrent-review"

                def prepare_after_update(profile_id, **kwargs):
                    if profile_id == ids[1]:
                        raise ca.ActionError("fixture second member became unavailable", 409)
                    # A writer completes after listing but before prepare takes its lock.
                    with ca.lock_file(first / ".lock"):
                        ca.write_record(first / "profile.json", expected)
                    return prepare(profile_id, **kwargs)

                with mock.patch.object(self.manager, "prepare", side_effect=prepare_after_update), \
                     mock.patch.object(self.manager, "launch_sequence") as launch, \
                     self.assertRaises(ca.ActionError):
                    if action == "start":
                        self.manager.start_batch(batch["id"], set(ids))
                    elif action == "retry":
                        self.manager.retry_batch(batch["id"], set(ids))
                    else:
                        self.manager.start_refresh_batch(ids)
                launch.assert_not_called()
                self.assertEqual(self.manager.read(first), expected)
                self.assertEqual(self.manager.read_batch(), batch)
                with ca.lock_file(first / ".lock"):
                    pass  # The failed transaction releases every prepared profile lock.

    def test_layered_failure_exposes_manual_shared_acknowledgement_then_account_probe(self):
        from agent_monitor.quota import quota_service, quota_refresh, quota_recovery
        from agent_monitor.snapshots import exporter
        from agent_monitor.accounts import upstream_controls
        from parsers.codex_profiles import SessionLinks
        self.manager.close()
        self.manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        row = self.accounts()[0]
        self.scenario = "scoped_revoked"
        self.manager.start(row["id"], refresh_only=True)
        original = self.wait(row["id"])
        profile = "monitor-" + row["id"]
        auth_path = self.manager.directory(row["id"]) / "codex/auth.json"
        with mock.patch.object(exporter, "ROOT", self.root), mock.patch('agent_monitor.hub_config.is_hub', return_value=True), \
             mock.patch('agent_monitor.snapshots.generation.self_certified_host_identity', return_value='fixture'), \
             mock.patch('parsers.codex_profiles.session_links', return_value=SessionLinks()), \
             mock.patch('parsers.codex_profiles.discover', return_value=[]), \
             mock.patch.object(quota_refresh.network_policy, 'child_environment', return_value={}):
            child = mock.Mock(returncode=1)
            def fail_after_new_credentials(*args, **kwargs):
                auth = json.loads(auth_path.read_text())
                auth["tokens"]["access_token"] = "new-fixture-credential"
                auth_path.write_text(json.dumps(auth))
                return json.dumps({"error": "fixture quota unavailable", "failure": {
                    "stage": "quota_read", "kind": "rpc_error", "http_status": 500},
                    "authentication_recovery": {"outcome": "quota_failed", "initial_failure": original["account_quota_pause"]["failure"]}}), ""
            child.communicate.side_effect = fail_after_new_credentials
            with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child) as spawn:
                with self.assertRaises(quota_refresh.RefreshError):
                    quota_service.recover_codex_quota(row["email"], original["account_quota_pause"]["id"],
                        expected_id=row["account_id"], root=self.root, profile=profile, renew_auth=True, pause_scope="account", admitted_probe={})
                local = quota_recovery.local_status(profile=profile, pause_scope="account")
                shared = quota_recovery.local_status()
                self.assertIsNotNone(local["shared_pause"])
                self.assertTrue(local["account"]["blocked_reason"])
                self.assertEqual(shared["account"]["account_quota_pause"], local["pause"])
                # Existing explicit operator action, after investigating the shared cause.
                with mock.patch('builtins.print'):
                    self.assertEqual(upstream_controls.main(["resume", "codex", "--pause-id", shared["pause"]["id"],
                        "--state-root", str(self.manager.controls.root)]), 0)
                self.assertEqual(spawn.call_count, 1, "manual acknowledgement never calls provider")
            after = quota_recovery.local_status(profile=profile, pause_scope="account")
            self.assertIsNone(after["shared_pause"])
            self.assertIsNone(after["account"]["blocked_reason"])
            self.assertEqual(after["pause"], local["pause"], "manual shared acknowledgement must retain account protection")

    def test_revoked_accounts_do_not_stop_independent_account_or_replay_next_batch(self):
        rows = self.accounts()
        def peer(directory, cancelled):
            email = self.manager.read(directory)["email"]
            self.scenario = "success" if email.startswith("c@") else "scoped_no_status" if email.startswith("b@") else "scoped_revoked"
            return ca.Rpc(directory, cancelled)
        self.manager.rpc_factory = peer
        self.manager.start_refresh_batch([r["id"] for r in rows])
        done = [self.wait(r["id"]) for r in rows]
        self.assertEqual([r["operation"]["stage"] for r in done], ["failed", "failed", "succeeded"])
        self.assertIsNone(self.manager.controls.read("codex").get("pause"))
        self.assertTrue(all(r["account_quota_pause"] for r in done[:2]))
        self.assertNotEqual(done[0]["account_quota_pause"]["id"], done[1]["account_quota_pause"]["id"])
        auth = self.manager.directory(rows[0]["id"]) / "codex/auth.json"
        before = auth.read_bytes()
        with self.assertRaises(ca.ActionError):
            self.manager.forget_login(rows[0]["id"])
        self.assertEqual(auth.read_bytes(), before)
        self.assertEqual(self.manager.view(auth.parent.parent)["account_quota_pause"], done[0]["account_quota_pause"])
        self.assertEqual(len(self.spawned), 3)
        self.manager.close()
        self.manager = ca.Manager(self.root / "profiles", rpc_factory=peer)
        self.addCleanup(self.manager.close)
        self.manager.start_refresh_batch([r["id"] for r in rows])
        again = [self.wait(r["id"]) for r in rows]
        self.assertEqual(len(self.spawned), 4)
        self.assertEqual(again[2]["operation"]["stage"], "succeeded")
        for index in range(2):
            self.assertEqual(again[index]["operation"], done[index]["operation"])

    def test_body_only_or_other_status_or_changed_credential_remains_shared(self):
        for scenario in ("scoped_body", "scoped_500", "scoped_403", "scoped_generic", "scoped_changed"):
            with self.subTest(scenario=scenario):
                self.manager.close()
                self.manager = ca.Manager(self.root / scenario / "profiles")
                self.addCleanup(self.manager.close)
                rows = self.accounts()
                self.scenario = scenario
                self.manager.start_refresh_batch([r["id"] for r in rows])
                done = [self.wait(r["id"]) for r in rows]
                self.assertIsNotNone(self.manager.controls.read("codex").get("pause"))
                self.assertEqual(done[1]["operation"]["failure"]["category"], "locallyPaused")

    def test_rejected_digest_alias_survives_pause_clear_and_forces_explicit_login(self):
        rows = self.accounts()
        original = self.manager.directory(rows[0]["id"]) / "codex/auth.json"
        alias = self.manager.directory(rows[1]["id"]) / "codex/auth.json"
        auth = json.loads(alias.read_text())
        auth["tokens"]["access_token"] = json.loads(original.read_text())["tokens"]["access_token"]
        alias.write_text(json.dumps(auth))
        self.scenario = "scoped_revoked"
        self.manager.start_refresh_batch([r["id"] for r in rows[:2]])
        done = [self.wait(r["id"]) for r in rows[:2]]
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(done[1]["operation"]["failure"]["category"], "locallyPaused")
        controls = account_holds.controls(self.root, rows[0]["account_id"], rows[0]["email"])
        controls.resume("codex", controls.read("codex")["pause"]["id"])
        self.assertTrue(account_holds.blocked(self.root, rows[1]["account_id"], rows[1]["email"], auth_path=alias))
        self.assertTrue(self.manager.view(alias.parent.parent)["login_required"])
        self.scenario = "success"
        self.manager.start(rows[1]["id"], login_only=True)
        result = self.wait(rows[1]["id"])
        self.assertEqual(result["operation"]["stage"], "succeeded")
        self.assertIn("account/login/start", [x["method"] for x in self.calls(rows[1])])
        self.assertTrue(account_holds.blocked(self.root, rows[0]["account_id"], rows[0]["email"], auth_path=original))

    def test_scoped_renew_status_and_failed_no_new_credentials_keep_independent_receipts(self):
        from datetime import datetime, timezone
        from dataclasses import asdict
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_service, quota_refresh, quota_recovery
        from agent_monitor.snapshots import exporter
        from parsers.codex_profiles import SessionLinks
        self.manager.close()
        self.manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        rows = self.accounts()
        self.scenario = "scoped_revoked"
        self.manager.start_refresh_batch([r["id"] for r in rows[:2]])
        done = [self.wait(r["id"]) for r in rows[:2]]
        local_a = account_holds.controls(self.root / "state", rows[0]["account_id"], rows[0]["email"])
        local_b = account_holds.controls(self.root / "state", rows[1]["account_id"], rows[1]["email"])
        before_b = local_b.read("codex")
        from parsers.accounts import Account
        with mock.patch.object(quota_refresh.subprocess, "Popen") as spawn:
            for row in rows[:2]:
                with self.assertRaises(quota_refresh.LocalUnavailable):
                    quota_refresh.load_rate_limits("codex", Account(row["account_id"], row["email"]), root=self.root,
                        codex_home=self.manager.directory(row["id"]) / "codex")
            spawn.assert_not_called()
        selected = "monitor-" + rows[0]["id"]
        with mock.patch.object(exporter, "ROOT", self.root), mock.patch('agent_monitor.hub_config.is_hub', return_value=True), \
             mock.patch('agent_monitor.snapshots.generation.self_certified_host_identity', return_value='fixture'), \
             mock.patch('parsers.codex_profiles.session_links', return_value=SessionLinks()), \
             mock.patch('parsers.codex_profiles.discover', return_value=[]), \
             mock.patch.object(quota_refresh.network_policy, 'child_environment', return_value={}):
            status = quota_recovery.local_status(profile=selected, pause_scope="account")
            self.assertTrue(status["account"]["auth_recovery_available"])
            self.assertIsNone(status["account"]["blocked_reason"])
            self.assertEqual(status["account"]["quota_profile"], selected)
            self.assertNotIn("rejected_credentials", json.dumps(status))
            child = mock.Mock(returncode=1)
            child.communicate.return_value = (json.dumps({"error": "fixture no new credentials",
                "failure": {"stage": "credentials", "kind": "invalid_result"},
                "authentication_recovery": {"outcome": "no_new_credentials", "initial_failure": status["pause"]["failure"]}}), "")
            carrier = {}
            with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child):
                with self.assertRaises(quota_refresh.RefreshError):
                    quota_service.recover_codex_quota(rows[0]["email"], status["pause"]["id"], expected_id=rows[0]["account_id"],
                        root=self.root, admitted_probe=carrier, profile=selected, renew_auth=True, pause_scope="account")
            self.assertEqual(child.communicate.call_count, 1)
            self.assertEqual(carrier["authentication_recovery"]["outcome"], "no_new_credentials")
            self.assertNotIn("pause", self.manager.controls.read("codex"))
            self.assertEqual(local_b.read("codex"), before_b)
            # B has its own untouched recovery opportunity and receipt.
            reading = RateLimits(17, 1900000000, None, None, updated_at=datetime.now(timezone.utc).isoformat())
            child = mock.Mock(returncode=0)
            child.communicate.return_value = (json.dumps({"reading": asdict(reading),
                "authentication_recovery": {"outcome": "quota_confirmed", "initial_failure": before_b["pause"]["failure"]}}), "")
            with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=child):
                quota_service.recover_codex_quota(rows[1]["email"], before_b["pause"]["id"], expected_id=rows[1]["account_id"],
                    root=self.root, admitted_probe={}, profile="monitor-" + rows[1]["id"], renew_auth=True, pause_scope="account")
            self.assertIsNone(local_b.read("codex").get("pause"))
            self.assertIsNotNone(local_a.read("codex").get("pause"))
            self.assertIn("rejected_credentials", local_b.read("codex"))
            self.assertNotIn("active", self.manager.controls.read("codex"))


class ScopedReauthorizationTests(unittest.TestCase):
    _Cases = test_codex_accounts.AccountActionsTests
    setUp = test_quota_auth_recovery.ReauthorizationTests.setUp
    account = _Cases.account
    wait = _Cases.wait
    calls = _Cases.calls

    def seed(self):
        account, binding = test_quota_auth_recovery.ReauthorizationTests.seed(self)
        self.local = account_holds.controls(self.root, account["account_id"], account["email"])
        self.local.root.mkdir(parents=True)
        state = self.manager.controls.read("codex")
        state["last_recovery"]["request"].update(pause_scope="account", operation_id=self.original_id)
        state["last_recovery"]["original_pause"] = dict(state["pause"])
        state["rejected_credentials"] = {"a" * 64: "fixture"}
        self.local._save("codex", state)
        self.manager.controls._save("codex", {"version": 1})
        binding["pause_scope"] = "account"
        return account, binding

    def test_scoped_reauthorization_closes_both_leases_and_preserves_other_account(self):
        account, binding = self.seed()
        other = account_holds.controls(self.root, "other", "other@example.test")
        lease = other.acquire("codex")
        lease.pause("fixture")
        lease.close()
        other_before = other.read("codex")
        self.manager.start_reauthorization(account["id"], binding, publication=lambda block: nullcontext())
        result = self.wait(account["id"])
        self.assertEqual(result["operation"]["stage"], "succeeded")
        self.assertNotIn("pause", self.local.read("codex"))
        self.assertNotIn("active", self.manager.controls.read("codex"))
        self.assertNotIn("pause", self.manager.controls.read("codex"))
        self.assertEqual(other.read("codex"), other_before)
        self.assertIn("a" * 64, self.local.read("codex")["rejected_credentials"])
        receipt = self.local.read("codex")["last_recovery"]
        self.assertTrue(receipt["reading_observed_at"])
        self.assertEqual(receipt["reading_observed_at"], result["operation"]["after"]["observed_at"])

    def use_settled_installation(self):
        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        return service_root

    def seed_settled_incident(self):
        from datetime import datetime
        account, binding = self.seed()
        pid, event = account["id"], "7" * 32
        self.manager.start_reauthorization(pid, binding, publication=lambda block: nullcontext())
        self.assertEqual(self.wait(pid)["operation"]["stage"], "succeeded")
        directory = self.manager.directory(pid)
        record = self.manager.read(directory)
        local = self.local.read("codex")
        probe_at = datetime.fromisoformat(record["operation"]["after"]["observed_at"].replace("Z", "+00:00")).timestamp() - 2
        old_login = "fixture-interrupted-login"
        source = {"action": "login", "profile_id": pid, "operation_id": old_login}
        network_event = {"scope": "f" * 32, "target": "https://auth.openai.com", "generation": 4,
                         "result": "confirmed_generation_changed"}
        record["operation"]["recovery"]["interrupted_login"] = {
            "id": old_login, "stage": "failed", "login_only": True, "refresh_only": False,
            "message_status": "not_sent", "quota_status": "not_read", "failure": {"stage": "login", "category": "unknown"},
            "network_context": {"preview": {"generation": 3}}, "diagnostics": {
                "login_completion": {"success": False,
                    "detail": "error sending request for url (https://auth.openai.com/api/accounts/deviceauth/token)"},
                "network": {"coverage": "recent_connections_only", "events": [network_event]}}}
        from agent_monitor.network.client_network import PREVIEW_ORIGINS
        preview = {"checked_host": "fixture-egress", "generation": 3,
                   "routes": {origin: "fixture-route" for origin in PREVIEW_ORIGINS},
                   "targets": [{"host": origin.removeprefix("https://"), "ip": "192.0.2.1", "country_code": "SG"}
                               for origin in PREVIEW_ORIGINS]}
        def network_context(operation_id, device_id):
            return {"operation_id": operation_id, "device": {"id": device_id, "label": "fixture-laptop"},
                    "preview": copy.deepcopy(preview)}
        recovery = record["operation"]["recovery"]
        recovery["original_operation"]["network_context"] = network_context(record["operation"]["id"], "old-pairing")
        recovery["interrupted_login"]["network_context"] = network_context(old_login, "old-pairing")
        receipt_route = network_context(record["operation"]["reauthorization_operation_id"], "current-pairing")
        receipt_route["device"]["recovery_device_fingerprint"] = "f" * 64
        local["last_recovery"]["network_context"] = receipt_route
        local["last_recovery"]["request"]["machine"] = "fixture-hub"
        record["operation"]["after"].update(five_hour_used_pct=None, seven_day_used_pct=68)
        record["last_quota"] = dict(record["operation"]["after"])
        failure = {**local["last_pause"]["failure"], "stage": "device_login", "kind": "invalid_result"}
        local["last_pause"].update(source=source, shared_pause_id=event, reason="operationFailed", failure=failure)
        shared = {"version": 1, "pause": {"id": event, "reason": "operationFailed", "source": source, "failure": failure,
                                          "probe_attempt": {"id": "shared-probe", "at": probe_at}}}
        controls = self.manager.controls

        def install(r=record, l=local, s=shared):
            ca.write_record(directory / "profile.json", r)
            self.local._save("codex", l)
            controls._save("codex", s)

        install()
        return directory, record, local, shared, install

    def test_settled_shared_incident_status_and_operator_permission(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from agent_monitor.accounts import upstream_controls
        from agent_monitor.quota import quota_recovery
        from agent_monitor.snapshots import exporter, generation

        service_root = self.use_settled_installation()
        directory, record, local, shared, install = self.seed_settled_incident()
        pid, event = record["id"], shared["pause"]["id"]
        probe_at = shared["pause"]["probe_attempt"]["at"]
        controls = self.manager.controls

        def invoke(action, *args):
            out = StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                code = upstream_controls.main([action, "codex", "--profile-id", pid, "--state-root", str(controls.root), *args])
            return code, out.getvalue()

        def release(expected, event_id=event):
            code, detail = invoke("resume-settled", "--pause-id", event_id)
            self.assertEqual(code, expected, detail)
            self.assertEqual(bool(controls.read("codex").get("pause")), bool(expected))

        install()
        with (mock.patch.object(exporter, "ROOT", service_root), mock.patch("agent_monitor.hub_config.is_hub", return_value=True),
              mock.patch.object(generation, "self_certified_host_identity", return_value="fixture-host") as host):
            card = quota_recovery.local_status()
            self.assertEqual(card["settled_account_quota"], {"shared_pause_id": event,
                "observed_at": record["operation"]["after"]["observed_at"], "five_hour_used_pct": None, "seven_day_used_pct": 68})
            self.assertNotIn("settled_resume_permitted", card)
            extra = [{"minutes": 43200, "used_pct": 0, "resets_at": 4102444800}]
            updated = copy.deepcopy(record)
            updated["operation"]["after"].update(seven_day_used_pct=None, seven_day_resets_at=None,
                                                  additional_windows=extra)
            updated["last_quota"] = updated["operation"]["after"]
            install(updated)
            self.assertEqual(quota_recovery.local_status()["settled_account_quota"]["additional_windows"], extra)
            install()
            self.assertIn("未启用", invoke("settled-resume-status")[1])
            release(1)
            self.assertEqual(invoke("allow-settled-resume")[0], 0)
            self.assertIs(quota_recovery.local_status()["settled_resume_permitted"], True)
            release(1, "9" * 32)
            host.return_value = "other-host"
            release(1)
            host.return_value = "fixture-host"
            for target, path, replacement in [
                ("shared", ("active",), {"id": "in-flight"}),
                ("local", ("pause",), local["last_pause"]),
                ("local", ("last_pause", "shared_pause_id"), "older-event"),
                ("local", ("last_recovery", "request", "account_id"), "other-workspace"),
                ("local", ("last_recovery", "request", "account_label"), "other@example.test"),
                ("local", ("profile_commits", pid, "id"), "old-login"),
                ("record", ("operation", "stage"), "reading"),
                ("record", ("operation", "recovery", "interrupted_login", "id"), "unrelated-login"),
                ("shared", ("pause", "probe_attempt", "at"), probe_at + 10),
                ("shared", ("pause", "failure", "http_status"), 429),
                ("shared", ("pause", "failure", "account_fingerprint"), "1" * 64),
                ("record", ("last_quota", "seven_day_used_pct"), 12),
                ("record", ("operation", "recovery", "interrupted_login", "message_status"), "unknown"),
                ("record", ("operation", "recovery", "interrupted_login", "diagnostics", "network"), {}),
            ]:
                with self.subTest(target=target, path=path):
                    copies = {k: copy.deepcopy(v) for k, v in (("record", record), ("local", local), ("shared", shared))}
                    node = copies[target]
                    for key in path[:-1]:
                        node = node[key]
                    node[path[-1]] = replacement
                    install(copies["record"], copies["local"], copies["shared"])
                    current = quota_recovery.local_status()
                    self.assertNotIn("settled_resume_permitted", current)
                    if path[-1] not in ("at", "http_status", "message_status", "network", "seven_day_used_pct"):
                        self.assertNotIn("settled_account_quota", current)
                    release(1)
            install()
            self.assertEqual(invoke("revoke-settled-resume")[0], 0)
            release(1)
            self.assertEqual(invoke("allow-settled-resume")[0], 0)
            release(0)
            after = controls.read("codex")
            self.assertEqual(after["last_pause"], shared["pause"])
            self.assertEqual(self.local.read("codex"), local)
            self.assertEqual(self.manager.read(directory)["operation"], record["operation"])
            self.assertEqual(len(self.spawned), 1)

        # A separate CLI process reads the persisted grant and original event.
        install()
        cli = Path(__file__).resolve().parents[1] / "agent-monitor"
        for action, flags, expected in [
            ("resume-settled", ["--pause-id", event], 1),  # The fixture-host grant is foreign.
            ("allow-settled-resume", [], 0), ("settled-resume-status", [], 0),
            ("resume-settled", ["--pause-id", event], 0), ("revoke-settled-resume", [], 0),
        ]:
            with mock.patch.object(subprocess, "Popen", self.real_popen):
                launched = subprocess.run([str(cli), "upstream-holds", action, "codex", "--profile-id", pid,
                    "--state-root", str(controls.root), *flags], cwd=service_root, text=True, capture_output=True,
                    env={**os.environ, "HOME": str(service_root), "AGENT_MONITOR_PYTHON": sys.executable}, timeout=10)
            self.assertEqual(launched.returncode, expected, launched.stderr)
        self.assertEqual(controls.read("codex")["last_pause"]["id"], event)
        self.assertNotIn("pause", controls.read("codex"))

    def test_collector_settles_only_with_current_hub_scope_and_same_incident(self):
        from contextlib import ExitStack, redirect_stdout
        from io import StringIO
        from agent_monitor import hub_config
        from agent_monitor.accounts import settled_resume, upstream_controls
        from agent_monitor.runtime import hub
        from agent_monitor.snapshots import generation

        service_root = self.use_settled_installation()
        self.root.mkdir()
        controls = self.manager.controls
        marker = self.root / "hub-machine"
        marker.write_text("fixture-hub")
        config = service_root / "hub.json"
        config.write_text(json.dumps({"schema_version": 1, "hub": "fixture-hub", "url": "http://example.test:39001",
            "port": 39001, "sync_interval_seconds": 60, "quota_interval_seconds": 3600, "machines": ["fixture-hub", "peer"]}))
        (self.root / "quota-collection-at").write_text("9999999999")
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(hub_config, "MACHINE_PATH", marker))
            stack.enter_context(mock.patch.object(hub_config, "CONFIG_PATH", config))
            stack.enter_context(mock.patch.object(hub, "ROOT", service_root))
            host = stack.enter_context(mock.patch.object(generation, "self_certified_host_identity", return_value="host-A"))
            stack.enter_context(mock.patch("agent_monitor.accounting.rollup.run", return_value={}))
            stack.enter_context(mock.patch("agent_monitor.quota.quota_settings.catalog", return_value=[]))
            stack.enter_context(mock.patch("agent_monitor.quota.quota_service.rate_limits", side_effect=AssertionError("unexpected provider query")))
            stack.enter_context(redirect_stdout(StringIO()))
            def change(action, *, profile=None, managed=False):
                args = [action, "codex", "--state-root", str(controls.root)]
                if profile:
                    args.extend(["--profile-id", profile])
                if managed:
                    args.append("--managed-accounts")
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(upstream_controls.main(args), 0)
                return output.getvalue()
            def tick():
                hub.collect()
                return bool(controls.read("codex").get("pause"))

            self.assertIn("没有生效", change("auto-settled-resume-status"))
            named = self.account(email="first@example.test", account_id="first-workspace")
            # The blanket permission is installed before the actual incident account exists.
            self.assertIn("今后", change("allow-auto-settled-resume", managed=True))
            directory, record, local, shared, install = self.seed_settled_incident()
            pid, event = record["id"], shared["pause"]["id"]
            self.assertEqual(settled_resume.auto_scope(controls, record, "host-A", shared, local), "managed_accounts")
            self.assertEqual(controls.read("codex"), shared, "read-only status must preserve an existing pause")
            self.assertFalse(tick())
            released = controls.read("codex")
            self.assertEqual(released["last_auto_settlement"]["scope"], "managed_accounts")
            self.assertEqual(released["last_auto_settlement"]["pause_id"], event)
            self.assertEqual(released["last_auto_settlement"]["profile_id"], pid)
            self.assertFalse(tick())
            self.assertEqual(controls.read("codex"), released, "a duplicate tick must not produce another decision")
            install()
            change("allow-auto-settled-resume", profile=named["id"])
            self.assertTrue(tick(), "narrowing replaces the prior management-wide grant")
            self.assertIn(pid, change("allow-auto-settled-resume", profile=pid))
            marker.write_text("peer")
            self.assertTrue(tick())
            marker.write_text("fixture-hub")
            host.return_value = "replacement-hardware"
            self.assertTrue(tick())
            host.return_value = "host-A"
            with mock.patch.object(hub_config, "MACHINE_PATH", service_root / "other" / "hub-machine"):
                self.assertTrue(tick())
            with ca.lock_file(directory / ".lock"):
                self.assertTrue(tick())
            with controls._lock("codex", threading.Event(), 0):
                self.assertTrue(tick())
            with self.local._lock("codex", threading.Event(), 0):
                self.assertTrue(tick())
            for candidate in ({**shared, "active": {"id": "another-request"}},
                    {**shared, "last_recovery": {"request": {"pause_id": event}, "ok": False}},
                    {**shared, "pause": {**shared["pause"], "id": "9" * 32}},
                    {**shared, "pause": {**shared["pause"], "failure": {**shared["pause"]["failure"], "http_status": 429}}}):
                install(s=candidate)
                self.assertTrue(tick())
                self.assertEqual(controls.read("codex"), candidate)
            install()
            for mutation in ("missing_origin", "changed_quota_exit", "different_operation", "unregistered_device",
                             "different_device", "foreign_fingerprint", "foreign_hub", "sent_task"):
                with self.subTest(route=mutation):
                    r, local_copy = copy.deepcopy(record), copy.deepcopy(local)
                    start = r["operation"]["recovery"]["original_operation"]["network_context"]
                    failed = r["operation"]["recovery"]["interrupted_login"]["network_context"]
                    end = local_copy["last_recovery"]["network_context"]
                    if mutation == "missing_origin":
                        del start["preview"]["routes"]["https://auth.openai.com"]
                    elif mutation == "changed_quota_exit":
                        end["preview"]["targets"][0]["ip"] = "192.0.2.2"
                    elif mutation == "different_operation":
                        end["operation_id"] = "different"
                    elif mutation == "unregistered_device":
                        del end["device"]["recovery_device_fingerprint"]
                    elif mutation == "different_device":
                        failed["device"]["label"] = "other-device"
                    elif mutation == "foreign_fingerprint":
                        start["device"]["recovery_device_fingerprint"] = "e" * 64
                    elif mutation == "foreign_hub":
                        local_copy["last_recovery"]["request"]["machine"] = "another-hub"
                    else:
                        r["operation"]["recovery"]["original_operation"]["message_status"] = "unknown"
                    install(r=r, l=local_copy)
                    self.assertTrue(tick())
            install()
            auth_path = directory / "codex/auth.json"
            auth = json.loads(auth_path.read_text())
            incomplete = copy.deepcopy(auth)
            del incomplete["tokens"]["access_token"]
            ca.write_record(auth_path, incomplete)
            self.assertTrue(tick(), "identity metadata without a credential cannot authorize automatic settlement")
            ca.write_record(auth_path, auth)
            original = directory.rename(self.root / "external-profile")
            directory.symlink_to(original, target_is_directory=True)
            self.assertTrue(tick())
            directory.unlink()
            original.rename(directory)
            change("revoke-auto-settled-resume")
            settled_resume.operator(controls, "allow-settled-resume", pid, None)
            self.assertTrue(tick(), "a previous permission for a maintainer cannot be spent by the scheduler")
            self.assertIn("没有生效", change("auto-settled-resume-status"))
            change("allow-auto-settled-resume", profile=pid)
            self.assertFalse(tick())
            self.assertEqual(controls.read("codex")["last_auto_settlement"]["scope"], "single_account")
            # Reproduce termination between durable settlement and the final profile rename.
            partial = copy.deepcopy(record)
            op = record["operation"]
            partial["operation"] = {"id": op["reauthorization_operation_id"], "stage": "saving",
                "login_only": True, "candidate_quota": op["after"], "recovery": op["recovery"]}
            partial.pop("last_quota")
            no_commit = {**local, "profile_commits": {}}
            install(r=partial, l=no_commit)
            self.assertTrue(tick())
            self.assertEqual(json.loads((directory / "profile.json").read_text())["operation"]["stage"], "saving")
            install(r=partial)
            self.assertFalse(tick())
            saved = json.loads((directory / "profile.json").read_text())
            self.assertEqual(saved["operation"]["stage"], "succeeded")
            self.assertEqual(saved["last_quota"], op["after"])
            self.assertEqual(len(self.spawned), 1, "the only stdio call prepared the initial recovered fixture")

    def test_scoped_retained_candidate_commit_is_local_and_releases_shared_lane(self):
        account, binding = self.seed()
        @contextmanager
        def broken(block):
            raise OSError("fixture commit failure")
            yield
        self.manager.start_reauthorization(account["id"], binding, publication=broken)
        failed = self.wait(account["id"])
        self.assertEqual(failed["operation"]["stage"], "failed")
        state = self.local.read("codex")
        self.assertEqual(state["pause"]["reason"], "localRecoveryCommitFailed")
        self.assertNotIn("pause", self.manager.controls.read("codex"))
        count = len(self.spawned)
        done = self.manager.commit_saved_recovery(account["id"], failed["operation"]["id"], state["pause"]["id"],
            pause_scope="account", publication=lambda block: nullcontext())
        self.assertEqual(done["operation"]["stage"], "succeeded")
        self.assertEqual(len(self.spawned), count)
        self.assertNotIn("active", self.manager.controls.read("codex"))
        self.assertNotIn("active", self.local.read("codex"))

    def check_initial_recovery_crash(self, at):
        from agent_monitor.quota import quota_recovery
        from agent_monitor.snapshots import exporter
        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        account, binding = self.seed()
        other = self.account("independent@example.test", "other-workspace")
        pid = account["id"]
        test_quota_auth_recovery.run_commit_until_exit(self, pid, binding["operation_id"], binding["pause_id"],
                                                       "reauthorize", at)
        # A different account can use normal admission before A is even read.
        self.manager.start(other["id"], refresh_only=True)
        self.assertEqual(self.wait(other["id"])["operation"]["stage"], "succeeded")
        self.assertNotIn("pause", self.manager.controls.read("codex"))
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
            card = quota_recovery.local_status(profile="monitor-" + pid, pause_scope="account")
        directory = self.manager.directory(pid)
        if at != "after-settlement":
            operation = self.manager.read(directory)["operation"]
            self.assertEqual(operation["stage"], "interrupted")
            self.assertEqual(operation["candidate_quota"]["observed_at"], card["pause"]["local_commit"]["observed_at"])
            resume = card["account"]["local_commit"]
            self.assertEqual(resume["operation_id"], operation["id"])
            changed = copy.deepcopy(self.local.read("codex"))
            changed["pause"]["probe_attempt"]["id"] = "unrelated"
            self.assertIsNone(test_quota_auth_recovery.quota.local_commit_context(self.manager.read(directory), changed))
            with mock.patch.object(self.manager, "open_rpc") as rpc:
                self.manager.commit_saved_recovery(pid, resume["operation_id"], resume["pause_id"],
                    pause_scope="account", publication=lambda block: nullcontext())
                rpc.assert_not_called()
        else:
            self.assertIsNone(card["pause"])
        row = next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
        self.assertEqual((row["operation"]["id"], row["operation"]["stage"]), (self.original_id, "succeeded"))
        self.assertEqual(row["last_quota"], row["operation"]["after"])
        self.assertEqual(row["quota_batch_result"]["id"], self.original_id)
        self.assertEqual(row["quota_batch_result"]["stage"], "succeeded")
        calls = [item.get("method") for item in self.calls(account)]
        self.assertEqual(calls.count("account/rateLimits/read"), 1)
        self.assertEqual(calls.count("account/login/start"), 1)
        self.assertNotIn("turn/start", calls)

    def check_scoped_login_failure(self, scenario, reason):
        # No prior acknowledgement. The account recovery starts using a real stdio client
        # speaking to an isolated peer, then another account enters its normal query route.
        a, binding = self.seed()
        b = self.account("independent@example.test", "other-workspace")
        b_path = self.manager.directory(b["id"]) / "codex/auth.json"
        b_auth = json.loads(b_path.read_text())
        b_auth["tokens"]["access_token"] = "independent-fixture-access"
        b_path.write_text(json.dumps(b_auth))
        self.scenario = scenario
        self.manager.start_reauthorization(a["id"], binding, publication=lambda block: nullcontext())
        failed = self.wait(a["id"])
        shared = self.manager.controls.read("codex")
        self.assertNotIn("acknowledgements", shared)
        self.assertEqual([r["method"] for r in self.calls(a)].count("account/login/start"), 1)
        self.scenario = "success"
        self.manager.start(b["id"], refresh_only=True)
        finished_b = self.wait(b["id"])
        if reason is None:
            self.assertEqual(shared["pause"]["reason"], "operationFailed")
            self.assertEqual(finished_b["operation"]["failure"]["category"], "locallyPaused")
            self.assertEqual(len(self.spawned), 1)
            return
        self.assertNotIn("pause", shared)
        self.assertEqual(finished_b["operation"]["stage"], "succeeded")
        self.assertEqual([r["method"] for r in self.calls(b)].count("account/rateLimits/read"), 1)
        self.assertEqual(self.local.read("codex")["pause"]["reason"], reason)
        self.assertEqual(self.manager.view(self.manager.directory(a["id"]))["operation"], failed["operation"])
        record = self.manager.read(self.manager.directory(a["id"]))
        self.assertEqual(record["operation"]["recovery"]["operation_id"], self.original_id)
        # A same-identity replacement can verify this original task without redoing login.
        directory = self.manager.directory(a["id"])
        target = json.loads((directory / "codex/auth.json").read_text())
        if scenario == "wrong_workspace":
            import base64
            claims = {"email": a["email"], "https://api.openai.com/auth": {"chatgpt_account_id": a["account_id"]}}
            target["tokens"]["account_id"] = a["account_id"]
            target["tokens"]["id_token"] = "fixture." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".fixture"
        target["tokens"]["access_token"] = "new-synthetic-verified-generation"
        (directory / "codex/auth.json").write_text(json.dumps(target))
        resumed = self.manager.reauthorization_binding(record, self.local.read("codex"), pause_scope="account", verify_saved=True)
        self.assertEqual(resumed["operation_id"], self.original_id)

    def test_confirmed_login_with_local_identity_mismatch_is_account_only(self):
        self.check_scoped_login_failure("wrong_workspace", "loginIdentityUnverified")

    def test_refusal_of_new_credential_is_account_only(self):
        self.check_scoped_login_failure("scoped_revoked", "recoveryCredentialRejected")

    def test_unknown_quota_or_changed_credential_after_login_keeps_shared_scope(self):
        self.check_scoped_login_failure("scoped_changed", None)

    def check_preflight_exit(self, boundary, *, dispatched):
        self.manager.close()
        self.manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        service_root = self.root
        self.root = self.manager.root.parent
        a, binding = self.seed()
        b = self.account("b-independent@example.test", "workspace-independent")
        original = self.manager.read(self.manager.directory(a["id"]))["operation"]
        test_quota_auth_recovery.run_commit_until_exit(self, a["id"], self.original_id,
            binding["pause_id"], "reauthorize", boundary)
        pending = self.manager.controls.read("codex")
        self.assertIn("active", pending)
        self.assertEqual(self.manager.read(self.manager.directory(a["id"]))["operation"], original)
        if dispatched:
            self.manager.start(b["id"], refresh_only=True)
        else:
            # An accounts page can poll while the independent task is being admitted.
            self.start_while_status_repairs(b["id"])
        completed_b = self.wait(b["id"])
        if dispatched:
            self.assertEqual(completed_b["operation"]["failure"]["category"], "locallyPaused")
            self.assertEqual(self.manager.controls.read("codex")["pause"]["reason"], "interrupted")
            self.assertFalse(self.spawned)
            return
        self.assertEqual(completed_b["operation"]["stage"], "succeeded",
                         (completed_b["operation"].get("failure") or {}).get("category"))
        self.assertEqual([r["method"] for r in self.calls(b)].count("account/rateLimits/read"), 1)
        self.assertEqual(self.manager.controls.read("codex")["last_undispatched"]["id"], pending["active"]["id"])
        self.assertNotIn("probe_attempt", self.local.read("codex")["pause"])
        self.assertFalse(self.local.read("codex").get("active"))
        from agent_monitor.quota import quota_recovery
        from agent_monitor.snapshots import exporter
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
            card = quota_recovery.local_status(profile="monitor-" + a["id"], pause_scope="account")
            self.assertEqual(card["account"]["login_recovery"]["operation_id"], self.original_id)
        self.manager.start_reauthorization(a["id"], binding, publication=lambda block: nullcontext())
        settled = self.wait(a["id"])
        self.assertEqual((settled["operation"]["id"], settled["operation"]["stage"]), (self.original_id, "succeeded"))
        self.assertEqual([r["method"] for r in self.calls(a)].count("account/rateLimits/read"), 1)
        self.assertEqual(self.manager.view(self.manager.directory(a["id"]))["last_quota"], settled["operation"]["after"])

    def start_while_status_repairs(self, profile_id):
        observer = ca.Controls(self.manager.controls.root)
        saving, contended = threading.Event(), threading.Event()
        save, flock = observer._save, fcntl.flock

        def save_after_admission_starts(provider, state):
            saving.set()
            if not contended.wait(3):
                raise AssertionError("The account task never reached admission during status repair")
            save(provider, state)

        def observe_contention(handle, flags):
            try:
                return flock(handle, flags)
            except BlockingIOError:
                contended.set()
                raise

        with mock.patch.object(observer, "_save", save_after_admission_starts), \
                mock.patch.object(fcntl, "flock", observe_contention), ThreadPoolExecutor(1) as pool:
            result = pool.submit(observer.current, "codex")
            self.assertTrue(saving.wait(3))
            self.manager.start(profile_id, refresh_only=True)
            result.result(timeout=3)

    def test_crash_before_account_probe_preserves_both_tasks(self):
        self.check_preflight_exit("before-local-probe", dispatched=False)

    def test_crash_after_account_probe_before_handoff_preserves_both_tasks(self):
        self.check_preflight_exit("before-handoff", dispatched=False)

    def test_crash_after_handoff_remains_shared_and_does_not_replay(self):
        self.check_preflight_exit("after-handoff", dispatched=True)

    def test_initial_recovery_crash_before_publish_keeps_local_card_action(self):
        self.check_initial_recovery_crash("before-publication")

    def test_crash_after_upstream_peer_closed_before_shared_release(self):
        self.check_initial_recovery_crash("before-shared-release")

    def test_crash_after_shared_release_before_account_release(self):
        self.check_initial_recovery_crash("before-account-release")

    def test_pending_peer_does_not_lose_its_shared_lease_when_another_account_attempts_refresh(self):
        account, binding = self.seed()
        other = self.account("other@example.test", "other-workspace")
        test_quota_auth_recovery.run_commit_until_exit(self, account["id"], binding["operation_id"],
            binding["pause_id"], "reauthorize", "after-peer-close")
        directory = self.manager.directory(account["id"])
        record = self.manager.read(directory)
        with self.real_popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"], stdin=subprocess.PIPE) as peer:
            try:
                record["operation"]["recovery_admission"]["peer_pid"] = peer.pid
                self.manager.save(directory, record)
                before = self.manager.controls.read("codex")
                self.manager.start(other["id"], refresh_only=True)
                self.assertEqual(self.wait(other["id"])["operation"]["failure"]["category"], "locallyPaused")
                self.assertEqual(self.manager.controls.read("codex"), before)
            finally:
                peer.stdin.close()
                peer.wait(timeout=5)
        self.manager.start(other["id"], refresh_only=True)
        self.assertEqual(self.wait(other["id"])["operation"]["stage"], "succeeded")
        self.assertNotIn("pause", self.manager.controls.read("codex"))
        from agent_monitor.quota import codex_quota
        interrupted = self.manager.current_record(directory)
        resume = codex_quota.local_commit_context(interrupted, ca.local_commit_state(interrupted, self.local.read("codex")))
        self.assertEqual(resume["operation_id"], record["operation"]["id"])

    def test_initial_recovery_crash_after_settlement_leaves_other_accounts_usable(self):
        self.check_initial_recovery_crash("after-settlement")

    def test_shared_pause_blocks_scoped_reauthorization_before_rpc(self):
        from agent_monitor.quota import quota_recovery
        from agent_monitor.snapshots import exporter
        # Use the normal service layout so the recovery card reads this same
        # account and both admission scopes, without any real source discovery.
        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        account, binding = self.seed()
        original_record = self.manager.read(self.manager.directory(account["id"]))
        local_before = self.local.read("codex")
        lease = self.manager.controls.acquire("codex")
        lease.pause("fixture-shared")
        lease.close()
        before = self.manager.controls.read("codex")
        account_hold = self.local.read("codex")
        original = self.manager.view(self.manager.directory(account["id"]))["operation"]
        self.manager.start_reauthorization(account["id"], binding, publication=lambda block: nullcontext())
        result = self.wait(account["id"])
        self.assertEqual(result["operation"], original)
        self.assertFalse(result["quota_query_allowed"])
        restored = self.manager.read(self.manager.directory(account["id"]))
        refusal = restored.pop("last_recovery_refusal")
        self.assertEqual(restored, original_record)
        self.assertEqual(refusal["operation_id"], original["id"])
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.local.read("codex"), account_hold)
        self.assertEqual(self.manager.controls.read("codex"), before)
        self.assertEqual(self.local.read("codex"), local_before)
        self.assertEqual(self.manager.list()["upstream_pause"], before["pause"])
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch.object(ca, "manager", self.manager), \
                mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
            def read_card():
                return quota_recovery.local_status(profile="monitor-" + account["id"], pause_scope="account")
            status = read_card()
            for key in ("operation_id", "pause_id"):
                with self.subTest(changed=key):
                    stale = {**refusal, key: "different-event"}
                    ca.write_record(self.manager.directory(account["id"]) / "profile.json",
                        {**restored, "last_recovery_refusal": stale})
                    self.assertNotIn("last_recovery_refusal", read_card())
        self.assertEqual(status["last_recovery_refusal"], refusal)
        self.assertEqual(status["shared_pause"], before["pause"])
        self.assertEqual(status["pause"], local_before["pause"])
        self.assertIn("共享通道仍有暂停", status["account"]["blocked_reason"])
        self.assertIsNone(status["account"]["login_recovery"])


class ScopedHttpTests(unittest.TestCase):
    def test_http_selection_and_approval_cannot_reuse_global_scope(self):
        import http.client
        import threading
        from types import SimpleNamespace
        from agent_monitor import http_server as server
        from agent_monitor.quota import quota_recovery
        from agent_monitor.network.client_network import ApprovalStore, Route
        profile = "monitor-11111111-1111-4111-8111-111111111111"
        machine = SimpleNamespace(name="fixture", is_self=True)
        request = {"machine": "fixture", "account_id": "workspace", "account_label": "one@example.test",
            "profile": profile, "pause_id": "a" * 32, "mode": "renew_auth", "pause_scope": "account",
            "operation_id": "22222222-2222-4222-8222-222222222222"}
        manager = mock.MagicMock()
        manager.recovery_scope.return_value.__enter__.return_value = True
        manager.recovery_status.return_value = {"pause_scope": "account", "account": {"quota_profile": profile}}
        manager.recover.return_value = ({"ok": True}, 200)
        approvals = ApprovalStore()
        route = Route("fixture device")
        self.addCleanup(route.close)
        context = {"operation_id": request["operation_id"], "device": None, "preview": None, "quota_batch_id": None}
        connection = {"id": route.id, "capability": route.browser}
        expected = {"pause_id": request["pause_id"], "network_context": context}
        with mock.patch.object(server, "UPSTREAM_APPROVALS", approvals), mock.patch.object(server, "QUOTA_REFRESH", manager), \
             mock.patch.object(server.hub, "enabled", return_value=False), \
             mock.patch.object(server.hub, "is_hub", return_value=True), \
             mock.patch.object(quota_recovery, "managed_network_context", return_value=context), \
             mock.patch.object(server.codex_accounts.manager, "bind_recovery_network"), \
             mock.patch.object(server.client_network.hub, "browser_route", return_value=route), \
             mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(by_name={"fixture": machine})):
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
            thread = threading.Thread(target=httpd.serve_forever)
            thread.start()
            def call(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
                try:
                    conn.request(method, path, json.dumps(body) if body else None, {"Content-Type": "application/json",
                        "X-Agent-Monitor": "action", "Origin": f"http://127.0.0.1:{httpd.server_port}"})
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()
            try:
                self.assertEqual(call("GET", f"/api/quota-recovery?machine=self&profile={profile}&pause_scope=account")[0], 200)
                manager.recovery_status.assert_called_once_with(machine, profile=profile, pause_scope="account")
                scope = quota_recovery.approval_scope(request)
                old = approvals.issue("quota-auth-recovery", scope[:-1], request["pause_id"])
                self.assertEqual(call("POST", "/api/quota-recovery", {**request, "confirmation": old, "connection": connection, "network_context": context})[0], 409)
                manager.recover.assert_not_called()
                token = route.issue(scope, expected, "quota-auth-recovery")
                self.assertEqual(call("POST", "/api/quota-recovery", {**request, "confirmation": token, "connection": connection, "network_context": context})[0], 200)
                manager.recover.assert_called_once_with(machine, request, network_route=mock.ANY)
                self.assertEqual(call("POST", "/api/quota-recovery", {**request, "confirmation": token, "connection": connection, "network_context": context})[0], 409)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(3)


if __name__ == "__main__":
    unittest.main()
