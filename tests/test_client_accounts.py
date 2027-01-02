"""Owner receipts and terminal selection, with deterministic synthetic upstream boundaries."""

import contextlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from agent_monitor import client_registry
from agent_monitor.accounts import client_accounts as accounts, client_policy, kimi_binding
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.cli.client import launch
from agent_monitor.contracts.session import validate
from agent_monitor.network import client_network
from agent_monitor.snapshots import client_quota


def kimi_context(home):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").touch()
    for name in ("oauth", "credentials"):
        (home / name).mkdir(exist_ok=True)
    return kimi_binding.context(home)


def synthetic_quota(amount=23):
    return {"status": "completed", "windows": [{"label": "monthly", "remaining": amount, "unit": "count",
                                               "limit": 90, "reset_at": None}]}


class Connection:
    label = "synthetic-device"

    def __init__(self):
        self.tickets = client_network.ApprovalStore()
        self.valid = True

    def issue(self, selected, expected, action, preview):
        return self.tickets.issue(action, selected, expected, context=preview)

    def consume(self, token, selected, expected, action):
        self.tickets.consume(token, action, selected, expected)
        return self

    def check_before_start(self):
        if not self.valid:
            raise client_network.NetworkError("offline")


class Fake:
    """Deliberately active in tests only. No CLI, account or provider network."""

    installed = True

    def __init__(self, store, calls, outcomes):
        self.store = store
        self.calls, self.outcomes = calls, outcomes

    def home(self, p):
        return client_registry.profile_home(self.store.root, self.store.client, p["id"])

    def discover(self, p):
        return None

    def unavailable(self, action, profile):
        if not profile["managed"]:
            return "native disabled"

    def origins(self, action, p):
        return ("https://provider.invalid",)

    def representatives(self, p):
        return {self.origins(None, p)[0]: "https://chatgpt.com"}

    def selection(self, action, profiles):
        return client_policy.digest([action, [p["identity"] for p in profiles]])

    def reread(self, p):
        return True

    def run(self, action, p, op, route, cancel, challenge, dispatched):
        dispatched()
        self.calls.append((action, p["name"]))
        result = self.outcomes.get((action, p["name"]))
        if callable(result):
            return result(cancel, challenge)
        if result:
            return result
        if action == "login":
            result = {"status": "completed", "identity": {"account_id": p["id"], "region": p["region"]}}
            if self.store.client.id == "kimi":
                result["identity"]["service"] = "kimi-code"
                result["verified_context"] = kimi_context(self.home(p))
            return result
        return synthetic_quota() if action == "quota" else {"status": "completed", "attempts": 1,
            "request_id": "confirmed", "raw": "secret-must-not-persist"}


class ManagedAccounts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "clients"
        self.owner = "mac"
        self.calls, self.outcomes = [], {}
        self.factory = lambda store: Fake(store, self.calls, self.outcomes)
        self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
        self.addCleanup(self.manager.close)
        self.conn = Connection()
        for ctx in (patch.object(client_quota.hub_config, "local_machine", return_value=self.owner),
                    patch.object(client_network.hub, "browser_route", return_value=self.conn),
                    patch.object(accounts.account_egress, "preview", return_value={"targets": []})):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.agent = "kimi"

    def do(self, endpoint, **value):
        return self.manager.action(endpoint, {"agent_id": self.agent, **value}, self.owner)

    def add(self, name):
        opts = {"region": "global"} if self.agent == "kimi" else {}
        return self.do("add", name=name, **opts)["profile_id"]

    def view(self):
        result = self.manager.view(self.owner, receipts=True)
        return next(r for r in result["providers"] if r["id"] == self.agent)

    def wait(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not self.view()["busy"]:
                with self.manager._guard:
                    if self.agent not in self.manager._jobs:
                        return self.view()
            time.sleep(.01)
        self.fail("background job did not finish")

    def start(self, action, ids, **args):
        data = {"action": action, "profile_ids": ids, **args}
        preview = self.do("egress-preview", **data)
        return self.do("start", confirmation=preview["confirmation"], **data)

    def test_grok_login_team_allowance_enrollment_and_hub_are_one_scope(self):
        self._exercise_grok_scope(restored=False)

    def test_restored_grok_rechecks_the_registered_team_before_first_use_and_after_switch(self):
        self._exercise_grok_scope(restored=True)

    def _exercise_grok_scope(self, *, restored):
        from datetime import datetime, timedelta, timezone
        from agent_monitor.accounts import grok_observe as native, grok_terminal, grok_metrics

        binary = self.root.parent / "grok"
        binary.touch()
        home = self.root.parent / "home"
        home.mkdir()
        self.agent = "grok"
        self.manager = accounts.Manager(self.root, spacing=0)
        self.addCleanup(self.manager.close)
        for ctx in (patch.object(client_registry.Client, "executable", return_value=binary),
                    patch.object(client_registry.Client, "native_home", return_value=home),
                    patch.object(grok_terminal, "supported", return_value=True),
                    patch.object(native.client_process, "guard_available", return_value=True),
                    patch.object(client_policy, "mapping", return_value={"service": "test"}),
                    patch.object(native, "files", return_value="login-source")):
            ctx.start()
            self.addCleanup(ctx.stop)
        store = Store(self.root, client_registry.CLIENTS["grok"], self.owner)
        expected_login = ("user-A", "team-A", "first@example.org")
        if restored:
            with store.edit() as state:
                state["profiles"]["native"].update(
                    restore_source=["old", "native"],
                    restored_grok=dict(account_id="user-A", workspace="team-A", email="First@example.org"),
                    native_reconnect_after="2020-01-01T00:00:00+00:00")
        reads = []

        def observation(team="team-A"):
            return dict(account_id="user-A", workspace=team, email=expected_login[2], source=grok_metrics.LOGIN,
                        observed_at=datetime.now(timezone.utc).isoformat())

        def official(binary, home, route, cancel, dispatch, *, expected=None):
            dispatch()
            reads.append(expected)
            seen = observation()
            if not expected:
                return dict(status="completed", observation=seen)
            quota = dict(source=native.SOURCE, observed_identity=seen, observed_at=seen["observed_at"],
                         windows=[dict(label="每周套餐额度", unit="percent", remaining=68,
                                       reset_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())])
            return dict(status="completed", native_quota=quota)

        def scheduled():
            self.manager.scheduled(self.owner, 1, route_factory=lambda r, p: self.conn)

        def due():
            with store.edit() as state:
                state["profiles"]["native"]["last"]["quota"]["updated_at"] = "2020-01-01T00:00:00+00:00"

        with patch.object(native, "query", side_effect=official) as endpoint:
            if restored:
                for change in ({"workspace": "team-B"}, {"account_id": "user-B"}, {"email": "other@example.org"}):
                    with store.acquire():
                        self.assertTrue(grok_terminal.save_current(store, dict(observation(), **change)))
                    row = self.view()["accounts"][0]
                    self.assertNotIn("restored_grok", row)
                    self.assertEqual(row["expected_identity"], "First@example.org · user-A · team-A")
                    self.assertNotIn("observed_identity", row)
                    self.assertIn("quota", row["unavailable"])
                    self.assertEqual(client_quota.attach({}, self.root), {})
                    with self.assertRaises(ActionError):
                        self.do("egress-preview", action="quota", profile_ids=["native"], allow_shared_read=True)
                endpoint.side_effect = lambda *a, **kw: dict(status="completed", observation=observation("team-B"))
                self.start("observe", ["native"])
                self.assertIn("quota", self.wait()["accounts"][0]["unavailable"])
                self.assertNotEqual(grok_terminal.observation(store)[0]["workspace"], "team-B")
                endpoint.side_effect = official
            self.start("observe", ["native"])
            first = self.wait()["accounts"][0]
            self.assertIsNone(first["quota"])
            self.assertIn("auto", first["unavailable"])
            self.assertNotIn("quota", first["unavailable"])
            with self.assertRaises(ActionError):
                self.start("quota", ["native"])
            data = dict(action="quota", profile_ids=["native"], allow_shared_read=True)
            preview = self.do("egress-preview", **data)
            self.assertEqual(preview["shared_login"], expected_login)
            with patch.object(native, "files", return_value="other-login"), self.assertRaises(client_network.NetworkError):
                self.do("start", confirmation=preview["confirmation"], **data)
            self.start("quota", ["native"], allow_shared_read=True)
            current = self.wait()["accounts"][0]
            self.assertEqual(current["quota"]["windows"][0]["remaining"], 68)
            self.assertFalse(current["automatic"] or current["bound"] or current["identity"])
            self.assertNotIn("native_plan", current)
            with self.assertRaises(ActionError):
                self.start("send", ["native"], allow_shared_read=True)

            def trial(binary, home, route, cancel, dispatch, *, expected, guard, message):
                if not guard() or expected != expected_login or message != "Reply with OK.":
                    raise ValueError()
                dispatch()
                return dict(status="completed", session_id="test-grok-session")

            with patch.object(native, "send", side_effect=trial) as adapter:
                self.start("send", ["native"], allow_shared_send=True)
                checked = self.wait()["accounts"][0]
                adapter.assert_called_once()
            self.assertIsNone(checked["identity"])
            self.assertEqual(checked["last"]["send"]["status"], "completed")
            self.assertEqual(checked["last"]["send"]["identity"]["workspace"], "team-A")
            self.start("auto", ["native"], allow_shared_read=True)
            self.assertTrue(self.view()["accounts"][0]["automatic"])
            scheduled()
            self.assertEqual(reads, [None, expected_login])
            due()
            endpoint.side_effect = lambda *a, **kw: dict(status="failed", scope="none")
            scheduled()
            failed = self.view()["accounts"][0]
            self.assertTrue(failed["automatic"] and failed["quota_historical"])
            self.assertEqual(failed["quota"], current["quota"])
            endpoint.side_effect = official
            due()
            scheduled()
            good = self.view()["accounts"][0]
            self.assertEqual(reads, [None, expected_login, expected_login])
            self.assertTrue(good["automatic"])
            self.assertFalse(good["quota_historical"])
            self.assertNotEqual(current["quota"]["observed_at"], good["quota"]["observed_at"])
            self.assertTrue(good["last"]["quota"]["automatic"])
            outgoing = client_quota.attach({}, self.root)
            admission = NS(admitted=[NS(host=self.owner, meta={"rate_limits": outgoing})], config=NS())
            passive = client_quota.observations(admission, "hub")[0]["accounts"][0]
            self.assertEqual(passive["quota"], good["quota"])
            self.assertTrue(passive["automatic"])
            self.assertFalse(set(passive).intersection({"enrollment", "launch", "last", "native_epoch"}))
            fact = outgoing[client_quota.BLOCK]["providers"]["grok"][0]
            with patch.dict(fact, {"observed_identity": observation("wrong-team")}):
                self.assertFalse(client_quota.observations(admission, "hub"))
            # An old client sees no native allowance, even if an unrelated
            # terminal observation gets stored during downgrade.
            self.assertIsNone(store.read()["profiles"]["native"]["quota"])
            self.do("automatic-off", profile_id="native")
            due()
            scheduled()
            self.assertEqual(len(reads), 3)
            self.start("quota", ["native"], allow_shared_read=True)
            self.wait()
            self.start("auto", ["native"], allow_shared_read=True)
            due()
            for team in ("team-B", "team-A"):
                with store.acquire():
                    self.assertTrue(grok_terminal.save_current(store, observation(team)))
                old = self.view()["accounts"][0]
                self.assertFalse(old["automatic"])
                self.assertTrue(old["quota_historical"])
                self.assertTrue(old["can_observe"])
                self.assertEqual(old["observed_identity"]["workspace"], "team-A")
                self.assertEqual(old["quota"]["observed_identity"]["workspace"], "team-A")
            scheduled()
            self.assertEqual(len(reads), 4)
            self.assertFalse(store.read()["profiles"]["native"]["automatic"])
            self.start("quota", ["native"], allow_shared_read=True)
            self.wait()
            self.start("auto", ["native"], allow_shared_read=True)
            # Manual work can finish before the next scheduler pass. A
            # renewed login or A/B/A must not make the previous opt-in live.
            for change in ("unchanged", "returned", "renewed"):
                with self.subTest(change=change), patch.object(
                        native, "files", return_value="new-login" if change == "renewed" else "login-source"):
                    if change == "returned":
                        for team in ("team-B", "team-A"):
                            with store.acquire():
                                self.assertTrue(grok_terminal.save_current(store, observation(team)))
                    if change != "unchanged":
                        self.assertFalse(self.view()["accounts"][0]["automatic"])
                        self.start("observe", ["native"])
                        self.wait()
                    self.start("quota", ["native"], allow_shared_read=True)
                    fresh = self.wait()["accounts"][0]
                    self.assertEqual(fresh["automatic"], change == "unchanged")
                    self.assertEqual("enrollment" in store.read()["profiles"]["native"], fresh["automatic"])
                    outgoing = client_quota.attach({}, self.root)
                    self.assertEqual(outgoing[client_quota.BLOCK]["providers"]["grok"][0]["automatic"],
                                     fresh["automatic"])
                    before = len(reads)
                    scheduled()
                    self.assertEqual(len(reads), before)
                    self.assertFalse(self.view()["accounts"][0]["quota_historical"])
                    if not fresh["automatic"]:
                        self.start("auto", ["native"], allow_shared_read=True)
            self.start("quota", ["native"], allow_shared_read=True)
            self.wait()
            self.start("auto", ["native"], allow_shared_read=True)
            due()

            def wrong_team(*args, **kwargs):
                out = official(*args, **kwargs)
                out["native_quota"]["observed_identity"]["workspace"] = "team-B"
                return out

            endpoint.side_effect = wrong_team
            scheduled()
            stale = self.view()["accounts"][0]
            self.assertFalse(stale["automatic"] or stale["bound"])
            self.assertEqual(stale["observed_identity"]["workspace"], "team-A")
            self.assertTrue(stale["quota_historical"])
            self.assertIn("quota", stale["unavailable"])
            self.assertNotIn("team-B", json.dumps(stale))
            endpoint.side_effect = official
            self.start("observe", ["native"])
            self.assertNotIn("quota", self.wait()["accounts"][0]["unavailable"])
            with patch.object(native, "files", return_value="same-account-new-file"):
                row = self.view()["accounts"][0]
                self.assertTrue(row["can_observe"] and row["quota_historical"])
                self.start("observe", ["native"])
                self.wait()
                self.start("quota", ["native"], allow_shared_read=True)
                row = self.wait()["accounts"][0]
                self.assertFalse(row["automatic"] or row["quota_historical"])
                self.assertEqual(row["quota"]["observed_identity"]["workspace"], "team-A")

    def test_real_grok_runtime_observe_is_nonbinding_single_and_preview_scoped(self):
        from agent_monitor.accounts import grok_observe, grok_terminal
        binary = self.root.parent / "grok"
        binary.touch()
        self.agent = "grok"
        self.manager = accounts.Manager(self.root, spacing=0)
        self.addCleanup(self.manager.close)
        for ctx in (patch.object(client_registry.Client, "executable", return_value=binary),
                    patch.object(grok_terminal, "supported", return_value=True),
                    patch.object(grok_observe.client_process, "guard_available", return_value=True),
                    patch.object(grok_observe, "files", return_value="unchanged")):
            ctx.start()
            self.addCleanup(ctx.stop)
        reading = dict(account_id="account-A", workspace="team-A", source="Grok 终端",
                       observed_at="2027-01-01T09:05:22+00:00", email="first@example.org")
        self.assertTrue(self.view()["accounts"][0]["can_observe"])
        for other in ({"batch": True}, {"allow_shared_read": True}, {"recheck_identity": True}):
            with self.assertRaises(ActionError):
                self.start("observe", ["native"], **other)
        data = dict(action="observe", profile_ids=["native"])
        preview = self.do("egress-preview", **data)
        self.assertEqual(tuple(preview["origins"]), grok_observe.ORIGINS)
        with self.assertRaises(ActionError):
            self.do("start", action="send", profile_ids=["native"], confirmation=preview["confirmation"])

        def observe(binary, home, route, cancel, dispatch):
            dispatch()
            return dict(status="completed", observation=reading, identity={"account_id": "fake"},
                        windows=[{"label": "bogus"}], session_id="not-for-receipt")

        with patch.object(grok_observe, "query", side_effect=observe) as observe_call:
            self.do("start", confirmation=preview["confirmation"], **data)
            row = self.wait()["accounts"][0]
            self.assertEqual(observe_call.call_count, 1)
            self.assertEqual(row["observed_identity"], reading)
            self.assertFalse(row["bound"] or row["identity"] or row["quota"] or row["automatic"])
            self.assertEqual(row["last"]["observe"]["status"], "completed")
            self.assertNotIn("session_id", row["last"]["observe"])
            self.assertNotIn("account-A", json.dumps(row["last"]))
            for action in ("send", "quota", "auto"):
                with self.assertRaises(ActionError):
                    self.start(action, ["native"])
            self.start("observe", ["native"])
            failed = self.wait()["accounts"][0]
            self.assertEqual(failed["last"]["observe"]["status"], "failed")
            self.assertEqual(failed["observed_identity"], reading)
            self.assertEqual(observe_call.call_count, 2)
        for agent in ("agy", "kimi"):
            self.agent = agent
            with self.assertRaises(ActionError):
                self.start("observe", ["native"])

    def enroll(self, *names):
        result = []
        for name in names:
            pid = self.add(name)
            self.start("login", [pid])
            snapshot = self.wait()
            row = next(r for r in snapshot["accounts"] if r["id"] == pid)
            self.assertEqual(row["identity"]["account_id"], pid)
            self.assertNotIn("send", row["last"])
            result.append(pid)
        return result

    def test_kimi_service_failures_keep_scope_without_dispatching_a_send(self):
        from agent_monitor.accounts import client_process, client_runtime, kimi_client

        checks = []

        class Runtime(Fake):
            def run(self, action, p, op, route, cancel, challenge, dispatched):
                if p["name"] != "B" or action != failing_action:
                    return super().run(action, p, op, route, cancel, challenge, dispatched)
                dispatched("preflight" if action == "send" else "dispatch")

                def local(adapter, address, kind, region):
                    checks.append(kind)
                    if kind == stage:
                        return adapter.local_result(kind, code, {"message": "sensitive-value"})
                    if kind == "identity":
                        return {"status": "completed", "identity": p["identity"]}
                    return {"status": "completed", "model": "fixture"}

                with patch.object(client_process, "child") as child:
                    child.return_value.__enter__.return_value.local.side_effect = local
                    return client_runtime.Runtime._service(
                        NS(adapter=kimi_client, binary=None), action, p, self.home(p), None, {}, 0, cancel, challenge)

        def factory(store):
            return Runtime(store, self.calls, self.outcomes)

        for stage, failing_action, batch_action in (
                ("identity", "send", "send"), ("model", "send", "send"), ("quota", "send", "send"),
                ("identity", "quota", "quota"), ("identity", "quota", "send")):
            for code in (403, 429, 200, 401):
                with self.subTest(stage=stage, code=code, action=failing_action, batch=batch_action):
                    checks.clear()
                    self.root = self.root.parent / f"{stage}-{code}-{failing_action}-{batch_action}"
                    self.manager = accounts.Manager(self.root, runtime=factory, spacing=0)
                    self.addCleanup(self.manager.close)
                    a, b, c = self.enroll("A", "B", "C")
                    self.calls.clear()
                    self.start(batch_action, [a, b, c], batch=True)
                    self.wait()
                    fresh = accounts.Manager(self.root, runtime=self.factory, spacing=0)
                    snapshot = next(p for p in fresh.view(self.owner, receipts=True)["providers"]
                                    if p["id"] == self.agent)
                    batch = snapshot["batches"][batch_action]
                    profile = next(p for p in snapshot["accounts"] if p["id"] == b)
                    failed = profile["last"][failing_action]
                    expected = kimi_client.local_result(stage, code, {})
                    self.assertEqual(failed["status"], "not_sent")
                    self.assertEqual((batch_action, "C") in self.calls, code == 401)
                    self.assertEqual(failed["reason"], expected["reason"])
                    self.assertNotIn("sensitive-value", json.dumps(snapshot))
                    self.assertEqual(checks, ["identity", "model", "quota"][:checks.index(stage) + 1])
                    sent = failing_action != batch_action
                    self.assertEqual(profile["last"][batch_action]["status"], "completed" if sent else "not_sent")
                    if code == 401:
                        self.assertIsNone(snapshot["pause"])
                        self.assertEqual(profile["hold"]["operation_id"], failed["id"])
                        saved = Store(self.root, client_registry.CLIENTS["kimi"], self.owner).read()
                        self.assertNotIn("verification", saved["profiles"][b])
                        self.assertIn((batch_action, "C"), self.calls)
                        self.do("release", profile_id=b, pause_id=profile["hold"]["id"])
                    else:
                        self.assertEqual(snapshot["pause"]["operation_id"], failed["id"])
                        self.assertIsNone(profile["hold"])
                        self.assertFalse(any(name == "C" for _, name in self.calls))
                        self.assertEqual(batch["eligible"], [])
                        self.do("release", pause_id=snapshot["pause"]["id"])
                    remaining = ([] if sent else [b]) + ([] if code == 401 else [c])
                    self.assertEqual(self.view()["batches"][batch_action]["eligible"], remaining)
                    if remaining:
                        self.manager.runtime = self.factory
                        self.start(batch_action, remaining, batch=True, resume_id=batch["id"])
                        self.assertFalse(self.wait()["batches"][batch_action]["remaining"])
                    self.assertCountEqual([n for act, n in self.calls if act == batch_action], ["A", "B", "C"])

    def test_service_preflight_keeps_account_conflict_model_and_capacity_distinct(self):
        from agent_monitor.accounts import client_process, client_runtime, kimi_client

        profile = {"identity": {"account_id": "A"}, "model": "selected", "region": "global",
                   "bound": True, "automatic": True}
        identity = {"status": "completed", "identity": profile["identity"]}
        model = {"status": "completed", "model": "selected"}

        observed = kimi_context(self.root)

        def check(*data):
            with patch.object(client_process, "child") as child:
                local = child.return_value.__enter__.return_value.local
                local.side_effect = data
                result = client_runtime.Runtime._service(
                    NS(adapter=kimi_client, binary=None), "send", profile, self.root, None, {}, 0, None, None)
                self.assertEqual(local.call_count, len(data))
                return result

        self.assertEqual(check(identity, model, synthetic_quota(10)), dict(model, verified_context=observed))
        for remaining in (0, None):
            self.assertEqual(check(identity, model, synthetic_quota(remaining))["scope"], "none")
        self.assertEqual(check(identity, dict(model, model="mismatch"))["scope"], "account")
        self.assertTrue(profile["bound"])
        mismatch = check(dict(identity, identity={"account_id": "B"}))
        self.assertEqual((mismatch["scope"], mismatch["status"]), ("account", "not_sent"))
        self.assertTrue(profile["conflict"])
        self.assertFalse(profile["bound"] or profile["automatic"])

    def test_scheduled_preflight_stops_the_client_until_explicit_release(self):
        from agent_monitor.accounts import client_process, client_runtime, kimi_client

        a, b = self.enroll("A", "B")
        for pid in (a, b):
            self.start("auto", [pid])
        attempted = []

        class Runtime(Fake):
            def run(self, action, p, op, route, cancel, challenge, dispatched):
                attempted.append((action, p["id"]))
                dispatched()
                with patch.object(client_process, "child") as child:
                    child.return_value.__enter__.return_value.local.return_value = kimi_client.local_result(
                        "identity", 200, {"code": 0, "data": {"kind": "error", "status": 429}})
                    return client_runtime.Runtime._service(
                        NS(adapter=kimi_client, binary=None), action, p, self.home(p), None, {}, 0, cancel, challenge)

        self.manager.runtime = lambda store: Runtime(store, self.calls, self.outcomes)
        for _ in range(2):
            self.manager.scheduled(self.owner, 0, route_factory=lambda *_: self.conn)
        self.assertEqual(len(attempted), 1)
        self.assertEqual(attempted[0][0], "quota")
        snapshot = self.view()
        self.assertIsNotNone(snapshot["pause"])
        self.do("release", pause_id=snapshot["pause"]["id"])
        self.assertEqual(len(attempted), 1)
        self.assertNotIn("send", [action for action, _ in self.calls])

    def test_foreign_registry_does_not_supply_quota_or_account_assignments(self):
        from agent_monitor import hub_config

        for self.agent in client_registry.CLIENTS:
            pid, = self.enroll("A")
            self.start("quota", [pid])
            self.wait()
        with patch.object(hub_config, "local_machine", return_value=self.owner):
            normal = client_quota.attach({}, self.root)
            self.assertEqual(set(normal["client_accounts"]["providers"]), set(client_registry.CLIENTS))
            self.assertEqual(sum(s.account is not None for s in client_registry.usage_sources(root=self.root)), 3)
        with patch.object(hub_config, "local_machine", return_value="other"):
            errors = []
            sources = list(client_registry.usage_sources(errors, root=self.root))
            self.assertEqual([(s.agent_id, s.profile_id) for s in sources],
                             [(aid, "native") for aid in client_registry.CLIENTS])
            self.assertEqual(len(errors), len(client_registry.CLIENTS))
            from agent_monitor.contracts.source_errors import source_error_counts
            self.assertEqual(source_error_counts(errors), {"grok_profile": 1, "kimi_profile": 1, "agy_profile": 1})
            with self.assertLogs(client_quota.logger, "WARNING"):
                self.assertEqual(client_quota.attach({}, self.root), {})

    def test_complete_unknown_unsent_restores_on_all_adapters_without_resending(self):
        for self.agent in client_registry.CLIENTS:
            with self.subTest(agent=self.agent):
                self.calls.clear()
                a, b, c = self.enroll("A", "B", "C")
                self.outcomes["send", "B"] = {"status": "unknown", "reason": "connection lost", "scope": "shared"}
                self.start("send", [a, b, c], batch=True)
                snapshot = self.wait()
                batch = snapshot["batches"]["send"]
                self.assertEqual([i["operation"]["status"] for i in batch["items"]],
                                 ["completed", "unknown", "not_sent"])
                self.assertEqual(batch["remaining"], [c])
                self.assertEqual(batch["eligible"], [])
                self.assertNotIn("secret-must-not-persist", json.dumps(snapshot))
                self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
                with self.assertRaises(ActionError):
                    self.do("release", pause_id="stale")
                self.do("release", pause_id=snapshot["pause"]["id"])
                held = self.view()["accounts"][2]["hold"]
                self.assertIsNotNone(held)
                self.do("release", profile_id=b, pause_id=held["id"])
                # Clearing a local hold cannot manufacture a terminal receipt.
                with self.assertRaises(ActionError):
                    self.start("send", [b])
                self.assertEqual(self.view()["batches"]["send"]["eligible"], [c])
                with self.assertRaisesRegex(ActionError, "原批次"):
                    self.start("send", [c])
                self.assertNotIn(("send", "C"), self.calls)
                for wrong in ([a, b, c], [a, c], [b], [c, c]):
                    with self.assertRaises(ActionError):
                        self.start("send", wrong, batch=True, resume_id=batch["id"])
                self.start("send", [c], batch=True, resume_id=batch["id"])
                saved = self.wait()["batches"]["send"]
                self.assertEqual(saved["id"], batch["id"])
                self.assertEqual(saved["items"][1], batch["items"][1])
                self.assertEqual(saved["items"][2]["operation"]["status"], "completed")
                self.assertEqual([n for kind, n in self.calls if kind == "send"], ["A", "B", "C"])
                self.assertEqual([n for kind, n in self.calls if kind == "quota"], ["A", "C"])

    def test_close_keeps_old_receipts_and_allows_other_batches(self):
        a, b, c = self.enroll("A", "B", "C")
        self.outcomes["send", "B"] = {"status": "unknown", "scope": "shared"}
        self.start("send", [a, b, c], batch=True)
        view = self.wait()
        batch = view["batches"]["send"]
        self.do("release", pause_id=view["pause"]["id"])
        self.do("set-disabled", profile_id=c, disabled=True)
        with self.assertRaises(ActionError):
            self.do("close-batch", action="send", batch_id=batch["id"], expected="outdated")
        self.do("close-batch", action="send", batch_id=batch["id"], expected=batch["close_token"])
        # A matching receipt can settle B later. It cannot reopen C.
        recovery = self.root.parent / "closed-recovery"
        shutil.copytree(self.root, recovery)
        recovered = Store(recovery, client_registry.CLIENTS[self.agent], self.owner)
        confirmed = dict(batch["items"][1]["operation"], agent_id=self.agent, status="completed",
                         session_id="completed-original-B")
        recovered.archive(confirmed)
        restored = recovered.snapshot()["batches"]["send"]
        self.assertEqual(restored["items"][1]["operation"]["status"], "completed")
        self.assertEqual(restored["remaining"], [])
        with self.assertRaises(ActionError):
            self.do("close-batch", action="send", batch_id=batch["id"], expected=batch["close_token"])
        self.do("set-disabled", profile_id=c, disabled=False)
        with self.assertRaises(ActionError):
            self.start("send", [c], batch=True, resume_id=batch["id"])
        self.start("send", [a], batch=True)
        latest = self.wait()["batches"]["send"]
        self.assertEqual(latest["previous_batch_id"], batch["id"])
        self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
        self.addCleanup(self.manager.close)
        old = self.do("batch-history", batch_id=latest["previous_batch_id"])["batch"]
        self.assertEqual(old["items"], batch["items"])
        self.assertTrue(old["closed_at"])
        self.assertEqual(old["remaining"], [])
        self.assertEqual([id for action, id in self.calls if action == "send"], ["A", "B", "A"])
        for invalid in ("../accounts", batch["items"][0]["operation"]["id"], latest["id"]):
            with self.assertRaises(ActionError):
                self.do("batch-history", batch_id=invalid)

    def test_model_change_keeps_identity_and_receipts_but_invalidates_preview(self):
        pid = self.do("add", name="A", model="typo", region="global")["profile_id"]
        self.start("login", [pid])
        before = self.wait()["accounts"][1]
        payload = {"action": "send", "profile_ids": [pid]}
        preview = self.do("egress-preview", **payload)
        for model, expected in (("bad name", "typo"), ("valid", "stale")):
            with self.assertRaises(ActionError):
                self.do("set-model", profile_id=pid, expected=expected, model=model)
        self.do("set-model", profile_id=pid, expected="typo", model="")
        after = self.view()["accounts"][1]
        self.assertEqual(after, {**before, "model": ""})
        with self.assertRaises((ActionError, client_network.NetworkError)):
            self.do("start", confirmation=preview["confirmation"], **payload)
        self.assertEqual(self.calls, [("login", "A")])

    def test_login_token_is_ephemeral_and_exact_job_only(self):
        pid = self.add("work")
        armed, done = threading.Event(), threading.Event()
        def wait_for_login(cancel, challenge):
            challenge({"url": "https://auth.kimi.ai/", "code": "private-code"})
            armed.set()
            done.wait(3)
            return {"status": "completed", "identity": {"account_id": pid, "region": "global"}}
        self.outcomes["login", "work"] = wait_for_login
        receipt = self.start("login", [pid])
        try:
            self.assertTrue(armed.wait(3))
            self.assertNotIn("private-code", json.dumps(self.view()))
            self.assertEqual(self.do("challenge", **receipt)["challenge"]["code"], "private-code")
            self.assertEqual(self.do("challenge", **{**receipt, "challenge_token": "wrong"}), {"pending": False})
            with self.assertRaises(ActionError):
                self.do("cancel", operation_id="1"*32)
            with self.assertRaises(ActionError):
                self.do("set-disabled", profile_id=pid, disabled=True)
        finally:
            done.set()
        self.wait()
        self.assertEqual(self.do("challenge", **receipt), {"pending": False})
        for path in self.root.rglob("*.json"):
            text = path.read_text()
            self.assertNotIn(receipt["challenge_token"], text)
            self.assertNotIn("private-code", text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_order_binding_replay_revision_and_missing_proof(self):
        a, b = self.enroll("A", "B")
        payload = dict(action="send", profile_ids=[a, b], batch=True)
        for mutation in (dict(profile_ids=[b, a]), dict(action="quota"), dict(batch=False, profile_ids=[a])):
            token = self.do("egress-preview", **payload)["confirmation"]
            with self.assertRaises(client_network.NetworkError):
                self.do("start", **{**payload, **mutation}, confirmation=token)
            with self.assertRaises(client_network.NetworkError):
                self.do("start", **payload, confirmation=token)
        token = self.do("egress-preview", **payload)["confirmation"]
        self.do("set-disabled", profile_id=a, disabled=True)
        self.do("set-disabled", profile_id=a, disabled=False)
        with self.assertRaises(client_network.NetworkError):
            self.do("start", **payload, confirmation=token)
        with self.assertRaises(client_network.NetworkError):
            self.do("start", **payload)
        self.assertEqual(self.calls, [("login", "A"), ("login", "B")])

    def test_cancel_post_send_read_stops_the_batch_without_undoing_delivery(self):
        a, b = self.enroll("A", "B")
        self.calls.clear()
        reading = threading.Event()

        def quota(cancel, challenge):
            reading.set()
            if cancel.wait(3):
                return {"status": "cancelled", "scope": "none", "reason": "cancelled"}
            return synthetic_quota()

        self.outcomes["quota", "A"] = quota
        self.start("send", [a, b], batch=True)
        self.assertTrue(reading.wait(3))
        current = self.view()["accounts"][1]["last"]
        send, query = current["send"], current["quota"]
        self.assertEqual((send["status"], query["status"]), ("completed", "running"))
        self.assertEqual(query["follows"], send["id"])
        with self.assertRaises(ActionError):
            self.do("cancel", operation_id="1"*32)
        self.do("cancel", operation_id=query["id"])
        after = self.wait()
        saved = after["accounts"][1]["last"]
        self.assertEqual(saved["quota"]["status"], "cancelled")
        self.assertEqual((saved["send"]["id"], saved["send"]["status"]), (send["id"], "completed"))
        self.assertEqual(after["batches"]["send"]["items"][0]["operation"], saved["send"])
        self.assertEqual(after["batches"]["send"]["eligible"], [b])
        self.assertEqual(self.calls, [("send", "A"), ("quota", "A")])

    def test_finished_followup_cannot_cancel_the_next_members_read(self):
        a, b = self.enroll("A", "B")
        reading, release = threading.Event(), threading.Event()

        def other_read(cancel, challenge):
            reading.set()
            release.wait(3)
            return synthetic_quota()

        self.outcomes["quota", "B"] = other_read
        self.start("send", [a, b], batch=True)
        try:
            self.assertTrue(reading.wait(3))
            rows = self.view()["accounts"]
            self.assertEqual(rows[1]["last"]["quota"]["status"], "completed")
            self.assertEqual(rows[2]["last"]["quota"]["status"], "running")
            with self.assertRaises(ActionError):
                self.do("cancel", operation_id=rows[1]["last"]["quota"]["id"])
        finally:
            release.set()
        self.assertEqual(self.wait()["accounts"][2]["last"]["quota"]["status"], "completed")

    def test_send_saved_before_quota_interruption(self):
        self._check_interrupted_followup(dispatched=False)

    def test_quota_interrupted_after_dispatch(self):
        self._check_interrupted_followup(dispatched=True)

    def test_older_interrupted_send_without_followup_note(self):
        self._check_interrupted_followup(dispatched=False, legacy=True)

    def _check_interrupted_followup(self, *, dispatched, legacy=False):
        a, b, c = self.enroll("A", "B", "C")
        self.start("quota", [b])
        old = self.wait()["accounts"][2]["quota"]
        self.calls.clear()

        class Interrupted(Fake):
            def run(self, action, p, op, route, cancel, challenge, mark):
                if action == "quota" and p["id"] == b:
                    if dispatched:
                        mark()
                        self.calls.append((action, p["name"]))
                    # Exit the worker without returning an outcome to the owner.
                    raise SystemExit()
                return super().run(action, p, op, route, cancel, challenge, mark)

        self.manager.runtime = lambda store: Interrupted(store, self.calls, self.outcomes)
        self.start("send", [a, b, c], batch=True)
        end = time.monotonic() + 5
        while self.manager._jobs and time.monotonic() < end:
            time.sleep(.01)
        self.assertFalse(self.manager._jobs)
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        original = store.read()
        saved = original["profiles"][b]["last"]["send"]
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(any(i["operation"].get("follows") == saved["id"]
                             for i in original["active"]["items"]), dispatched)
        if legacy:
            for item in original["active"]["items"] + original["batches"]["send"]["items"]:
                if item["operation"]["id"] == saved["id"]:
                    item["operation"].pop("followup", None)
            saved.pop("followup", None)
            store.save(original)
        else:
            self.assertIn("额度", saved.get("followup", ""))

        self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
        self.addCleanup(self.manager.close)
        before = list(self.calls)
        view = self.view()
        self.assertEqual(self.calls, before)
        row = view["accounts"][2]
        batch = view["batches"]["send"]
        send = row["last"]["send"]
        self.assertEqual(send, batch["items"][1]["operation"])
        self.assertEqual((send["id"], send["status"]), (saved["id"], "completed"))
        self.assertIn("结果未知" if dispatched else "未补查", send.get("followup", ""))
        self.assertIn("单独刷新", send["followup"])
        self.assertEqual(row["quota"], old)
        self.assertEqual(batch["remaining"], [c])
        if dispatched:
            query = row["last"]["quota"]
            self.assertEqual((query["follows"], query["status"]), (send["id"], "unknown"))
            self.assertEqual(view["pause"]["operation_id"], query["id"])
            self.assertEqual(batch["eligible"], [])
            self.do("release", pause_id=view["pause"]["id"])
        else:
            self.assertIsNone(view["pause"])
        self.assertEqual(self.view()["batches"]["send"]["eligible"], [c])
        self.assertEqual(self.calls, before)
        self.start("quota", [b])
        after = self.wait()
        self.assertEqual(self.calls[len(before):], [("quota", "B")])
        self.assertEqual(after["batches"]["send"]["items"][1]["operation"], send)
        self.start("send", [c], batch=True, resume_id=batch["id"])
        final = self.wait()["batches"]["send"]
        self.assertEqual(final["remaining"], [])
        self.assertEqual([name for action, name in self.calls if action == "send"], ["A", "B", "C"])
        self.assertEqual(final["items"][1]["operation"], send)

    def test_post_send_quota_failure_does_not_turn_success_into_a_send_retry(self):
        a, b, c = self.enroll("A", "B", "C")
        self.start("quota", [b])
        old = self.wait()["accounts"][2]["quota"]
        self.outcomes["quota", "B"] = {"status": "failed", "scope": "shared", "reason": "read failed"}
        self.start("send", [a, b, c], batch=True)
        snapshot = self.wait()
        self.assertEqual(snapshot["accounts"][2]["quota"], old)
        sent = snapshot["batches"]["send"]
        self.assertEqual(sent["remaining"], [c])
        self.assertEqual(sent["items"][1]["operation"]["status"], "completed")
        self.assertIn("只需单独刷新", sent["items"][1]["operation"]["followup"])
        event = sent["items"][1]["operation"]["restriction_events"][0]
        self.assertEqual(event["action"], "quota")
        self.assertEqual(event["operation_id"], snapshot["accounts"][2]["last"]["quota"]["id"])
        self.do("release", pause_id=snapshot["pause"]["id"])
        self.outcomes.clear()
        self.start("quota", [b])
        self.assertEqual(self.wait()["accounts"][2]["last"]["quota"]["status"], "completed")
        self.assertEqual(self.calls.count(("send", "B")), 1)

    def test_passive_unknown_checks_other_members_and_actual_restriction_owner(self):
        a, b, c = self.enroll("A", "B", "C")
        self.outcomes["send", "B"] = {"status": "unknown", "scope": "shared", "reason": "fixture"}
        self.start("send", [a, b, c], batch=True)
        self.wait()
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        saved = store.read()
        shared = saved["pause"]["id"]
        self.manager.view(self.owner, observed=True)
        for field, other in (("profile_id", c), ("action", "quota")):
            with self.subTest(field=field):
                with store.edit() as state:
                    state["pause"][field] = other
                self.assertEqual(self.view()["batches"]["send"]["restriction_receipts"][shared],
                                 {"state": "unverified"})
            store.save(saved)
        for problem in ("running", "pending", "missing", "duplicate", "remaining", "action"):
            with self.subTest(problem=problem):
                with store.edit() as state:
                    batch = state["batches"]["send"]
                    item = batch["items"][2]
                    if problem in ("pending", "running"):
                        item["operation"]["status"] = problem
                        state["profiles"][c]["last"]["send"]["status"] = problem
                    elif problem == "remaining":
                        batch["remaining"] = [b]
                    elif problem == "missing":
                        state["profiles"][c]["last"].pop("send")
                    elif problem == "action":
                        item["operation"]["action"] = "quota"
                    else:
                        batch["items"].append(item)
                before = store.read()
                with self.assertRaises(ActionError) as error:
                    self.manager.view(self.owner, observed=True)
                self.assertEqual(error.exception.status, 409)
                self.assertEqual(store.read(), before)
            store.save(saved)
        self.manager.view(self.owner, observed=True)

    def test_passive_archived_batch_reconciles_only_already_settled_peers(self):
        a, b, c = self.enroll("A", "B", "C")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        for name in ("A", "B"):
            self.outcomes["send", name] = {"status": "unknown", "scope": "shared", "reason": "fixture"}
        self.start("send", [a, b], batch=True)
        first = self.wait()
        batch_id = first["batches"]["send"]["id"]
        self.do("release", pause_id=first["pause"]["id"])
        self.start("send", [b], batch=True, resume_id=batch_id)
        second = self.wait()
        self.do("release", pause_id=second["pause"]["id"])
        self.start("send", [c], batch=True)
        self.wait()
        self.manager.view(self.owner, observed=True)
        prior = store.read_batch(batch_id)
        op = prior["items"][1]["operation"]
        receipt = dict(op, status="completed", agent_id=self.agent, session_id="confirmed")
        store.archive(receipt)
        with self.assertRaises(ActionError):
            self.manager.view(self.owner, observed=True)
        self.view()
        saved = store.read()
        self.assertEqual(saved["profiles"][a]["last"]["send"]["status"], "unknown")
        self.assertEqual(saved["profiles"][b]["last"]["send"]["status"], "completed")
        with patch.object(Store, "_settle", side_effect=AssertionError):
            for wrong in (None, "model", "identity", "profile_id", "connection", "session_id", None):
                with self.subTest(wrong=wrong):
                    store.archive(dict(receipt, **{wrong: "other"}) if wrong else receipt)
                    if wrong:
                        with self.assertRaises(ActionError):
                            self.manager.view(self.owner, observed=True)
                    else:
                        self.manager.view(self.owner, observed=True)
                    self.assertEqual(store.read(), saved)
                    self.assertEqual(store.read_batch(batch_id), prior)
        result = self.do("batch-history", batch_id=batch_id)["batch"]
        self.assertEqual([i["operation"]["status"] for i in result["items"]], ["unknown", "completed"])
        for name in "ABC":
            self.assertEqual(self.calls.count(("send", name)), 1)
        # The already settled peer can start a fresh, explicitly approved send.
        self.do("release", profile_id=b, pause_id=saved["profiles"][b]["hold"]["id"])
        self.outcomes.pop(("send", "B"))
        self.start("send", [b])
        self.wait()
        self.manager.view(self.owner, observed=True)
        result = self.do("batch-history", batch_id=batch_id)["batch"]
        self.assertEqual(result["items"][1]["operation"]["session_id"], "confirmed")
        self.assertEqual(self.calls.count(("send", "A")), 1)
        self.assertEqual(self.calls.count(("send", "B")), 2)

    def test_reopened_batch_shows_both_scopes_and_passive_unknown_without_recovery(self):
        a, b, c = self.enroll("A", "B", "C")
        self.outcomes["send", "B"] = {"status": "unknown", "scope": "shared", "reason": "fixture"}
        self.start("send", [a, b, c], batch=True)
        initial = self.wait()
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        general = initial["pause"]["id"]
        specific = initial["accounts"][2]["hold"]["id"]
        batch = initial["batches"]["send"]
        self.assertEqual(set(batch["restriction_receipts"]), {general, specific})
        self.do("release", pause_id=general)
        self.start("send", [c], batch=True, resume_id=batch["id"])
        self.wait()
        saved = store.read()
        self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
        self.addCleanup(self.manager.close)
        with patch.object(Store, "acquire", side_effect=AssertionError), \
                patch.object(Store, "_settle", side_effect=AssertionError), \
                patch.object(Fake, "discover", side_effect=AssertionError):
            result = self.manager.view(self.owner, observed=True)
        self.assertEqual(store.read(), saved)
        provider = next(p for p in result["providers"] if p["id"] == self.agent)
        original = provider["batches"]["send"]
        events = original["restriction_receipts"]
        self.assertEqual(events, provider["accounts"][2]["restriction_receipts"])
        self.assertEqual(events[general]["state"], "released")
        self.assertTrue(events[general]["released_at"])
        self.assertEqual(events[specific]["state"], "active")
        self.assertEqual([i["operation"]["status"] for i in original["items"]], ["completed", "unknown", "completed"])
        self.assertFalse(original["eligible"])
        path = store.folder / "history" / (general + ".json")
        event = json.loads(path.read_text())
        for key in ("operation_id", "profile_id", "account_id", "owner", "agent_id", "created_at", "action"):
            store.archive(dict(event, **{key: "foreign"}))
            state = self.view()["batches"]["send"]
            self.assertEqual(state["restriction_receipts"][general], {"state": "unverified"})
        store.archive(event)
        with store.acquire(), self.assertRaises(ActionError):
            self.manager.view(self.owner, observed=True)
        with store.edit() as state:
            state["batches"]["send"]["items"][1]["operation"]["connection"] = "other"
        with self.assertRaises(ActionError):
            self.manager.view(self.owner, observed=True)
        store.save(saved)
        with store.edit() as state:
            state["profiles"][b]["last"].pop("send")
        with self.assertRaises(ActionError):
            self.manager.view(self.owner, observed=True)
        store.save(saved)
        self.do("release", profile_id=b, pause_id=specific)
        self.start("send", [a], batch=True)
        self.wait()
        old = self.do("batch-history", batch_id=batch["id"])["batch"]
        self.assertEqual([r["state"] for r in old["restriction_receipts"].values()], ["released", "released"])
        self.manager.view(self.owner, observed=True)
        receipt = dict(old["items"][1]["operation"], agent_id=self.agent,
                       status="completed", session_id="late-original")
        store.archive(receipt)
        with self.assertRaises(ActionError):
            self.manager.view(self.owner, observed=True)
        self.assertEqual(store.read()["profiles"][b]["last"]["send"]["status"], "unknown")
        self.assertEqual(self.view()["accounts"][2]["last"]["send"]["status"], "completed")
        self.manager.view(self.owner, observed=True)
        old = self.do("batch-history", batch_id=batch["id"])["batch"]
        self.assertEqual(old["items"][1]["operation"]["status"], "completed")
        self.assertEqual(old["restriction_receipts"][general], events[general])
        self.assertEqual(self.calls.count(("send", "B")), 1)

    def _archived_legacy_release(self, action):
        a, c = self.enroll("A", "C")
        self.outcomes[action, "A"] = {"status": "unknown", "scope": "account", "reason": "fixture"}
        self.start("send", [a], batch=True)
        initial = self.wait()
        batch_id = initial["batches"]["send"]["id"]
        event = initial["accounts"][1]["hold"]["id"]
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        with store.edit() as state:
            profile = state["profiles"][a]
            for key in ("profile_id", "action"):
                profile["hold"].pop(key)
            for op in profile["last"].values():
                op.pop("restriction_events", None)
            state["batches"]["send"]["items"][0]["operation"].pop("restriction_events")
        self.start("send", [c], batch=True)
        self.wait()
        before = store.read_batch(batch_id)
        self.manager.view(self.owner, observed=True)
        self.do("release", profile_id=a, pause_id=event)
        saved = store.read()
        self.manager.view(self.owner, observed=True)
        self.assertEqual(self.view()["accounts"][1]["restriction_receipts"][event]["state"], "released")
        old = self.do("batch-history", batch_id=batch_id)["batch"]
        self.assertEqual(old["restriction_receipts"][event]["state"], "released")
        self.assertEqual(old["items"][0]["operation"]["restriction_events"][0]["action"], action)
        path = store.folder / "history" / (event + ".json")
        release = json.loads(path.read_text())
        path.unlink()
        for missing in (True, False):
            if not missing:
                store.archive(dict(release, owner="other"))
            self.assertEqual(self.view()["accounts"][1]["restriction_receipts"][event], {"state": "unverified"})
            old = self.do("batch-history", batch_id=batch_id)["batch"]
            self.assertEqual(old.get("restriction_receipts", {}).get(event), {"state": "unverified"})
            if action == "send":
                with self.assertRaises(ActionError):
                    self.manager.view(self.owner, observed=True)
        store.archive(release)
        self.manager.view(self.owner, observed=True)
        self.assertEqual(store.read_batch(batch_id), before)
        self.assertEqual(store.read(), saved)
        self.assertEqual(self.calls.count(("send", "A")), 1)
        return store, a, before, event

    def test_legacy_hold_on_archived_unknown_needs_the_exact_release(self):
        store, a, batch, event = self._archived_legacy_release("send")
        path = store.folder / "history" / (event + ".json")
        release = json.loads(path.read_text())
        for key in ("owner", "action", "profile_id", "operation_id", "created_at", "batch_id", "batch_operation_id"):
            with self.subTest(key=key):
                store.archive(dict(release, **{key: "other"}))
                with self.assertRaises(ActionError):
                    self.manager.view(self.owner, observed=True)
        store.archive(release)
        self.manager.view(self.owner, observed=True)
        op = batch["items"][0]["operation"]
        store.archive(dict(op, status="completed", agent_id=self.agent, session_id="confirmed"))
        self.assertEqual(self.view()["accounts"][1]["last"]["send"]["status"], "completed")
        self.outcomes.pop(("send", "A"))
        self.start("send", [a])
        self.wait()
        old = self.do("batch-history", batch_id=batch["id"])["batch"]
        self.assertEqual(old["restriction_receipts"][event]["state"], "released")
        self.assertEqual(old["items"][0]["operation"]["session_id"], "confirmed")

    def test_legacy_quota_hold_on_archived_send_survives_a_fresh_test(self):
        _, a, batch, event = self._archived_legacy_release("quota")
        self.outcomes.pop(("quota", "A"))
        self.start("send", [a])
        self.wait()
        old = self.do("batch-history", batch_id=batch["id"])["batch"]
        self.assertEqual(old["restriction_receipts"][event]["state"], "released")
        self.assertEqual(old["items"][0]["operation"]["status"], "completed")

    def test_release_earlier_version_hold_matches_exact_operation(self):
        a, = self.enroll("A")
        self.outcomes["send", "A"] = {"status": "unknown", "scope": "shared", "reason": "fixture"}
        self.start("send", [a], batch=True)
        event = self.wait()["pause"]["id"]
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        with store.edit() as state:
            for key in ("profile_id", "action"):
                state["pause"].pop(key)
            state["profiles"][a]["last"]["send"].pop("restriction_events")
            state["batches"]["send"]["items"][0]["operation"].pop("restriction_events")
        self.do("release", pause_id=event)
        view = self.view()
        self.assertEqual(view["batches"]["send"]["restriction_receipts"][event]["state"], "released")
        self.assertEqual(view["accounts"][1]["restriction_receipts"][event]["state"], "released")

    def test_same_reason_different_pauses_and_previous_attempt_survive_continuation(self):
        b, = self.enroll("B")
        self.outcomes["send", "B"] = {"status": "not_sent", "scope": "shared", "reason": "same"}
        self.start("send", [b], batch=True)
        first = self.wait()
        event = first["pause"]["id"]
        batch = first["batches"]["send"]
        self.do("release", pause_id=event)
        self.start("send", [b], batch=True, resume_id=batch["id"])
        second = self.wait()
        other = second["pause"]["id"]
        self.assertNotEqual(event, other)
        saved = second["batches"]["send"]
        self.assertEqual(saved["restriction_receipts"][event]["state"], "released")
        self.assertEqual(saved["restriction_receipts"][other]["state"], "active")
        with self.assertRaises(ActionError):
            self.do("release", pause_id=event)
        self.assertEqual(self.view()["pause"]["id"], other)

    def test_observed_accounts_read_saved_profiles_without_reconciliation(self):
        with patch.object(Fake, "discover", side_effect=AssertionError), \
                patch.object(Store, "acquire", side_effect=AssertionError):
            empty = self.manager.view(self.owner, observed=True)
            self.assertFalse(self.root.exists())
            self.assertTrue(empty["providers"])
        profile = self.add("Reader")
        self.assertEqual(self.manager.view(self.owner, observed=True), self.manager.view(self.owner, receipts=True))
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        initial = store.read()
        self.assertIn(profile, initial["profiles"])
        with self.assertRaises(ActionError):
            self.manager.view("different-owner", observed=True)
        for change in ("interrupted", "unknown"):
            state = store.read()
            state["active"] = {"action": "send"} if change == "interrupted" else None
            if change == "unknown":
                state["profiles"][profile]["last"]["send"] = {"status": "unknown"}
            store.save(state)
            with patch.object(Store, "acquire", side_effect=AssertionError), self.assertRaises(ActionError):
                self.manager.view(self.owner, observed=True)
            self.assertEqual(store.read(), state)

    def test_interruption_before_after_dispatch_and_existing_locks(self):
        a, b, c = self.enroll("A", "B", "C")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        with store.acquire():
            state = store.read()
            items = store.queue(state, "send", [state["profiles"][k] for k in (a, b, c)],
                                batch=True, resume=None, connection="test")
            items[0]["operation"]["status"] = "completed"
            items[1]["operation"].update(status="running", phase="dispatch")
            store.save(state)
            self.assertTrue(self.view()["busy"])
        snap = self.view()
        self.assertFalse(snap["busy"])
        self.assertEqual(snap["batches"]["send"]["remaining"], [c])
        self.assertEqual(snap["accounts"][2]["last"]["send"]["status"], "unknown")
        self.assertEqual(self.view()["pause"], snap["pause"])

    def test_completed_receipt_survives_owner_interruption_and_late_recovery(self):
        a, b, c = self.enroll("A", "B", "C")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        original = Store.save
        lost = []

        def interrupt_publication(selected, state):
            send = state["profiles"][b]["last"].get("send") or {}
            if not lost and send.get("status") == "completed":
                lost.append(send["id"])
                raise OSError("interrupted between result and index")
            original(selected, state)

        with patch.object(Store, "save", interrupt_publication):
            with self.assertLogs(accounts.logger, level="ERROR"):
                self.start("send", [a, b, c], batch=True)
                end = time.monotonic() + 5
                while self.manager._jobs and time.monotonic() < end:
                    time.sleep(.01)
                self.assertFalse(self.manager._jobs)
        saved = store.folder / "history" / (lost[0] + ".json")
        self.assertTrue(saved.is_file())
        receipt = json.loads(saved.read_text())
        for field in ("id", "profile_id", "owner", "batch_id", "identity", "agent_id", "status"):
            saved.write_text(json.dumps({**receipt, field: "other"}))
            self.assertEqual(self.view()["accounts"][2]["last"]["send"]["status"], "unknown")
        saved.write_text(json.dumps(receipt))
        self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
        self.addCleanup(self.manager.close)
        view = self.view()
        batch = view["batches"]["send"]
        self.assertEqual([i["operation"]["status"] for i in batch["items"]],
                         ["completed", "completed", "not_sent"])
        self.assertEqual(view["accounts"][2]["last"]["send"]["request_id"], "confirmed")
        self.assertEqual(store.read()["profiles"][b]["last"]["send"]["id"], lost[0])
        self.assertIn("单独", view["accounts"][2]["last"]["send"]["followup"])
        self.assertIsNotNone(view["pause"])
        self.do("release", pause_id=view["pause"]["id"])
        self.start("send", [c], batch=True, resume_id=batch["id"])
        self.wait()
        self.assertEqual([n for kind, n in self.calls if kind == "send"], ["A", "B", "C"])
        self.assertEqual([n for kind, n in self.calls if kind == "quota"], ["A", "C"])

    def test_earlier_batch_stays_settled_when_new_test_archives_late_completion(self):
        a, b = self.enroll("A", "B")
        self.outcomes["send", "B"] = {"status": "unknown", "scope": "shared"}
        self.start("send", [a, b], batch=True)
        view = self.wait()
        batch = view["batches"]["send"]
        self.do("release", pause_id=view["pause"]["id"])
        self.do("release", profile_id=b, pause_id=view["accounts"][2]["hold"]["id"])
        self.start("send", [a], batch=True)
        self.wait()

        def old_b():
            return self.do("batch-history", batch_id=batch["id"])["batch"]["items"][1]["operation"]

        self.assertEqual(old_b()["status"], "unknown")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        confirmed = dict(old_b(), agent_id=self.agent, status="completed", session_id="original-B")
        store.archive(confirmed)
        self.assertEqual(self.view()["accounts"][2]["last"]["send"]["status"], "completed")
        self.assertEqual(old_b()["status"], "completed")
        self.outcomes.clear()
        self.start("send", [b])
        fresh = self.wait()["accounts"][2]["last"]["send"]
        self.assertNotEqual(fresh["id"], confirmed["id"])
        self.assertEqual(old_b()["status"], "completed")
        self.assertEqual(old_b()["session_id"], "original-B")
        self.assertEqual(old_b()["agent_id"], self.agent)
        saved = store.folder / "history" / (confirmed["id"] + ".json")
        self.assertEqual(json.loads(saved.read_text()), confirmed)

    def test_rename_is_owner_local_and_retains_receipts_and_binding(self):
        for self.agent in client_registry.CLIENTS:
            with self.subTest(agent=self.agent):
                a, b = self.enroll("A", "B")
                self.start("quota", [a])
                original = self.wait()["accounts"][1]
                calls = list(self.calls)
                self.do("set-name", profile_id=a, expected="A", name="New label")
                self.assertEqual(self.view()["accounts"][1], {**original, "name": "New label"})
                for invalid in (dict(expected="A", name="stale"),
                                dict(expected="New label", name="b"),
                                dict(expected="New label", name=" "), dict(expected="New label", name="a\nb")):
                    with self.assertRaises(ActionError):
                        self.do("set-name", profile_id=a, **invalid)
                store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
                with store.profile_lock(a), self.assertRaises(ActionError):
                    self.do("set-name", profile_id=a, expected="New label", name="Busy")
                self.do("set-name", profile_id="native", expected="原生默认", name="Local")
                self.assertFalse(self.view()["accounts"][0]["bound"])
                state = store.read()
                self.assertEqual(state["profiles"][b]["name"], "B")
                proofs = state["profiles"][a]["rename_fingerprints"]
                self.assertEqual(len(set(proofs)), 2)
                self.assertNotIn("rename_fingerprints", state["profiles"]["native"])
                for public in [self.manager.view(self.owner, **args)
                               for args in ({}, {"observed": True}, {"receipts": True})] + [
                                   client_quota.attach({}, self.root)]:
                    for proof in proofs:
                        self.assertNotIn(proof, json.dumps(public))
                    self.assertNotIn("rename_fingerprints", json.dumps(public))
                self.assertEqual(self.calls, calls)

    def test_deleted_name_only_registry_cannot_silently_reinitialize(self):
        pid = self.add("Registered only")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        path = store.folder / "accounts.json"
        saved = path.read_bytes()
        path.unlink()
        with self.assertRaises(ValueError):
            store.read()
        with self.assertRaises(ValueError):
            self.add("Replacement")
        self.assertFalse(path.exists())
        path.write_bytes(saved)
        self.assertEqual(store.snapshot()["profiles"][pid]["name"], "Registered only")
        with self.assertRaises(ActionError):
            Store(self.root, store.client, "other-machine").read()

    def test_recover_receipt_without_reenrolling_or_losing_later_writes(self):
        a, b = self.enroll("A", "B")
        self.start("auto", [a])
        self.wait()
        self.start("quota", [b])
        self.wait()
        self.start("quota", [b])
        self.wait()
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        baseline = self.root.parent / "baseline"
        shutil.copytree(self.root, baseline)
        archived = next((store.folder / "history").glob("*.json"))
        relative = archived.relative_to(self.root)
        known = archived.read_bytes()
        self.do("automatic-off", profile_id=a)
        self.do("set-disabled", profile_id=b, disabled=True)
        c = self.add("New")
        latest = store.snapshot()
        before = list(self.calls)
        archived.unlink()
        recovered = self.root.parent / "recovered"
        shutil.copytree(self.root, recovered)
        self.assertFalse((recovered / relative).exists())
        # Only the positively identified loss is recovered from the old
        # batch. Neither the old registry nor a revoked grant is restored.
        self.assertEqual((baseline / relative).read_bytes(), known)
        shutil.copy2(baseline / relative, recovered / relative)
        manager = accounts.Manager(recovered, runtime=self.factory, spacing=0)
        self.addCleanup(manager.close)
        manager.scheduled(self.owner, 0, route_factory=lambda *_: self.conn)
        view = next(p for p in manager.view(self.owner, receipts=True)["providers"] if p["id"] == self.agent)
        rows = {p["id"]: p for p in view["accounts"]}
        self.assertFalse(rows[a]["automatic"])
        self.assertNotIn("enrollment", rows[a])
        self.assertTrue(rows[b]["disabled"])
        self.assertEqual(rows[c]["name"], "New")
        self.assertEqual((recovered / relative).read_bytes(), known)
        self.assertEqual(Store(recovered, store.client, self.owner).snapshot(), latest)
        self.assertEqual(self.calls, before)

    def test_frozen_identity_account_disagreement_and_disabled_history(self):
        a, b = self.enroll("A", "B")
        self.do("set-disabled", profile_id=a, disabled=True)
        with self.assertRaises(ActionError):
            self.start("quota", [a])
        self.outcomes["login", "B"] = {"status": "completed", "identity": {"account_id": a, "region": "global"}}
        self.start("login", [b])
        self.assertTrue(self.wait()["accounts"][2]["conflict"])
        sources = {s.profile_id: s for s in client_registry.usage_sources(root=self.root) if s.agent_id == self.agent}
        self.assertIsNone(sources["native"].account)
        self.assertIsNone(sources[b].account)
        self.assertEqual(sources[a].account, {"name": "A", "account_id": a})
        row = {"agent_id": self.agent, "title": None, "parent_session_id": None, "session_id": "s",
               "project": None, "created_at": None, "relation": "root", "account": sources[a].account}
        self.assertEqual(validate(row), row)
        with self.assertRaises(ValueError):
            validate({**row, "agent_id": "codex"})

    def test_only_unsaved_native_slot_is_setup(self):
        for agent in ("grok", "agy", "kimi"):
            self.agent = agent
            self.assertTrue(self.view()["accounts"][0]["setup_only"])
            sibling = self.add("Sibling")
            rows = {p["id"]: p for p in self.view()["accounts"]}
            self.assertTrue(rows["native"]["setup_only"])
            self.assertNotIn("setup_only", rows[sibling])
            store = Store(self.root, client_registry.CLIENTS[agent], self.owner)
            with store.edit() as state:
                state["pause"] = {"id": "f" * 32, "profile_id": sibling, "action": "quota",
                                  "operation_id": "a" * 32, "reason": "interrupted", "created_at": "2026-12-01T12:00:00+00:00"}
            paused = self.view()
            self.assertEqual(paused["pause"]["profile_id"], sibling)
            self.assertTrue(next(p for p in paused["accounts"] if p["id"] == "native")["setup_only"])
            with store.edit() as state:
                state["pause"] = None
            self.do("set-name", profile_id="native", expected="原生默认", name="My account")
            self.assertNotIn("setup_only", self.view()["accounts"][0])
            self.do("set-name", profile_id="native", expected="My account", name="原生默认")
            self.assertNotIn("setup_only", self.view()["accounts"][0])

    def test_held_member_does_not_block_resuming_other_unsent_members(self):
        for action in ("send", "quota"):
            with self.subTest(action=action):
                self.root = self.root.parent / ("held-" + action)
                self.manager = accounts.Manager(self.root, runtime=self.factory, spacing=0)
                self.addCleanup(self.manager.close)
                a, b = self.enroll("A", "B")
                store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
                self.outcomes[action, "A"] = {"status": "not_sent", "reason": "not started", "scope": "shared"}
                self.start(action, [a, b], batch=True)
                first = self.wait()
                self.do("release", pause_id=first["pause"]["id"])
                del self.outcomes[action, "A"]
                self.calls.clear()
                batch_id = first["batches"][action]["id"]
                data = dict(action=action, profile_ids=[b], batch=True, resume_id=batch_id)
                with store.profile_lock(a):
                    self.assertEqual(self.view()["batches"][action]["eligible"], [b])
                    preview = self.do("egress-preview", **data)
                # Releasing A changes the eligible set even without a state-file edit.
                with self.assertRaises(ActionError):
                    self.do("start", confirmation=preview["confirmation"], **data)
                self.assertFalse(self.calls)
                with store.profile_lock(a):
                    self.start(action, [b], batch=True, resume_id=batch_id)
                    saved = self.wait()["batches"][action]
                    self.assertEqual((saved["remaining"], saved["eligible"]), ([a], []))
                self.assertEqual(self.view()["batches"][action]["eligible"], [a])
                self.start(action, [a], batch=True, resume_id=batch_id)
                final = self.wait()["batches"][action]
                self.assertEqual((final["id"], final["remaining"]), (batch_id, []))
                self.assertEqual([name for kind, name in self.calls if kind == action], ["B", "A"])

    def test_automatic_kimi_timeout_before_dispatch_waits_for_next_due_without_freezing_client(self):
        a, = self.enroll("A")
        self.start("quota", [a])
        self.wait()
        self.start("auto", [a], recheck_identity=True)
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        old = store.read()["profiles"][a]["quota"]
        self.calls.clear()

        def tick(interval=0):
            self.manager.scheduled(self.owner, interval, route_factory=lambda *_: self.conn)

        with patch.object(self.conn, "check_before_start", side_effect=TimeoutError("private-data")):
            tick()
        snapshot = self.view()
        self.assertIsNone(snapshot["pause"])
        row = next(row for row in snapshot["accounts"] if row["id"] == a)
        self.assertEqual(row["last"]["quota"]["status"], "not_sent")
        self.assertIn("超时", row["last"]["quota"]["reason"])
        self.assertNotIn("private-data", json.dumps(row))
        self.assertTrue(row["automatic"] and row["automatic_recheck"] and row["quota_historical"])
        self.assertEqual(row["quota"], old)
        with patch.object(client_quota.hub_config, "local_machine", return_value=self.owner):
            exported = client_quota.attach({}, self.root)["client_accounts"]["providers"]["kimi"]
        self.assertTrue(exported[0]["quota_historical"])
        tick(3600)
        self.assertFalse(self.calls)
        # Confirm persistence independently of the reader. Then simulate an
        # upgrade from the old writer which did not save the historical flag.
        raw = client_registry.read_state(self.root, store.client, owner=self.owner)
        self.assertTrue(raw["profiles"][a]["quota_historical"])
        with store.edit() as state:
            state["profiles"][a]["quota_historical"] = False
        self.assertTrue(store.read()["profiles"][a]["quota_historical"])

        def visible_while_retrying(phase):
            active = next(r for r in self.view()["accounts"] if r["id"] == a)
            with patch.object(client_quota.hub_config, "local_machine", return_value=self.owner):
                observed = client_quota.attach({}, self.root)["client_accounts"]["providers"]["kimi"][0]
            phases.append((active["last"]["quota"]["status"], phase, active.get("quota_historical"),
                           observed.get("quota_historical"), observed["quota"]["observed_at"] == old["observed_at"]))

        def reading(*args):
            visible_while_retrying("running")
            return synthetic_quota(32)

        phases = []
        self.outcomes["quota", "A"] = reading
        with patch.object(self.conn, "check_before_start", side_effect=lambda: visible_while_retrying("pending")):
            tick()
        self.assertEqual(phases, [(phase, phase, True, True, True) for phase in ("pending", "running")])
        after = store.read()["profiles"][a]
        self.assertEqual(after["last"]["quota"]["status"], "completed")
        self.assertFalse(after["quota_historical"])
        self.assertEqual(self.calls, [("quota", "A")])
        active = next(r for r in self.view()["accounts"] if r["id"] == a)
        with patch.object(client_quota.hub_config, "local_machine", return_value=self.owner):
            observed = client_quota.attach({}, self.root)["client_accounts"]["providers"]["kimi"][0]
        for row in (active, observed):
            self.assertFalse(row.get("quota_historical"))
            self.assertEqual(row["quota"]["windows"][0]["remaining"], 32)

        def interrupted(*args):
            raise TimeoutError()
        self.outcomes["quota", "A"] = interrupted
        tick()
        # Once the official service could have received the request, stay conservative.
        state = store.read()
        self.assertIsNotNone(state["pause"])
        self.assertEqual(state["profiles"][a]["last"]["quota"]["status"], "unknown")

    def test_held_terminal_is_visible_and_other_due_accounts_can_proceed(self):
        a, b = self.enroll("A", "B")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        self.start("auto", [a])
        self.start("auto", [b])

        def rows():
            return {row["id"]: row for row in self.view()["accounts"]}

        def tick():
            self.manager.scheduled(self.owner, 3600, route_factory=lambda *_: self.conn)

        path = store.folder / (a + ".lock")
        path.unlink(missing_ok=True)
        self.assertNotIn("quota_notice", rows()[a])
        self.assertFalse(path.exists())
        with store.profile_lock(a):
            self.assertIn("使用中", rows()[a]["quota_notice"])
            current = rows()
            self.assertNotIn("quota_notice", current[b])
            for action in ("quota", "login", "send"):
                self.assertEqual(current[a]["unavailable"][action], current[a]["quota_notice"])
                self.assertNotIn(action, current[b]["unavailable"])
            tick()
            tick()
            self.assertIn("使用中", rows()[a]["quota_notice"])
            self.assertEqual(self.calls[2:], [("quota", "B")])
        self.assertNotIn("quota_notice", rows()[a])
        self.assertNotIn("quota", rows()[a]["unavailable"])
        tick()
        self.assertEqual(self.calls[2:], [("quota", "B"), ("quota", "A")])

    def test_scheduled_quota_separate_consent_no_test_no_repeat(self):
        a, b = self.enroll("A", "B")
        run = lambda: self.manager.scheduled(self.owner, 3600, route_factory=lambda *_: self.conn)
        run()
        self.assertEqual(len(self.calls), 2)
        self.start("auto", [b])
        run()
        run()
        self.assertEqual(self.calls, [("login", "A"), ("login", "B"), ("quota", "B")])
        self.do("automatic-off", profile_id=b)
        self.manager.scheduled(self.owner, 0, route_factory=lambda *_: self.conn)
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.view()["accounts"][2]["automatic"])
        self.assertTrue(self.view()["accounts"][2]["quota_historical"])
        self.start("auto", [b])
        self.assertTrue(self.view()["accounts"][2]["quota_historical"])
        self.start("quota", [b])
        self.assertFalse(self.wait()["accounts"][2]["quota_historical"])

    def test_changed_enrollment_stops_until_reconfirmed(self):
        a, _ = self.enroll("A", "B")
        self.start("auto", [a], recheck_identity=True)
        self.start("quota", [a])
        self.wait()
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        with store.edit() as state:
            state["profiles"][a]["enrollment"] = "old"
        self.manager.scheduled(self.owner, 0, route_factory=lambda *_: self.conn)
        stopped = store.read()["profiles"][a]
        self.assertFalse(stopped["automatic"])
        self.assertIn("重新确认", stopped["automatic_notice"])
        self.assertTrue(stopped["quota_historical"])
        self.assertNotIn("automatic_recheck", stopped)
        self.assertNotIn("enrollment", stopped)
        self.start("auto", [a])
        self.assertNotIn("automatic_notice", store.read()["profiles"][a])
        self.assertTrue(store.read()["profiles"][a]["quota_historical"])
        self.manager.scheduled(self.owner, 0, route_factory=lambda *_: self.conn)
        self.assertFalse(store.read()["profiles"][a]["quota_historical"])
        self.do("automatic-off", profile_id=a)
        self.assertNotIn("automatic_notice", store.read()["profiles"][a])

    def test_scheduled_recheck_requires_distinct_grant_and_revokes(self):
        a, b = self.enroll("A", "B")
        data = {"action": "auto", "profile_ids": [a]}
        preview = self.do("egress-preview", **data)
        with self.assertRaises(client_network.NetworkError):
            self.do("start", **data, recheck_identity=True, confirmation=preview["confirmation"])
        seen = []
        def route(runtime, profile):
            seen.append((profile["id"], runtime.recheck_identity))
            return self.conn
        self.start("auto", [a], recheck_identity=True)
        self.manager.scheduled(self.owner, 0, route_factory=route)
        self.do("automatic-off", profile_id=a)
        self.start("auto", [b])
        self.manager.scheduled(self.owner, 0, route_factory=route)
        self.do("automatic-off", profile_id=b)
        self.start("auto", [a])
        self.manager.scheduled(self.owner, 0, route_factory=route)
        self.assertEqual(seen, [(a, True), (b, False), (a, False)])

    def test_kimi_launch_checks_verified_directory_without_inspecting_credentials(self):
        a, b = self.enroll("A", "B")
        store = Store(self.root, client_registry.CLIENTS["kimi"], self.owner)
        home = client_registry.profile_home(self.root, store.client, a)
        before = store.read()["profiles"][a]
        since = before["verification"]["since"]
        called = []
        def runner(*args, **kwargs):
            called.append(True)
            return NS(returncode=0)

        with patch.object(client_registry.Client, "executable", return_value=Path(__file__)), \
                patch("agent_monitor.accounts.client_process.verified_version", return_value=False) as version:
            real = accounts.Manager(self.root)
            self.addCleanup(real.close)
            def read():
                return next(p for p in real.view(self.owner, receipts=True)["providers"]
                            if p["id"] == "kimi")["accounts"][1]
            self.assertIn("launch", read())
            self.assertNotIn("verification", read())
            self.assertNotIn(before["verification"]["stamp"], json.dumps(self.manager.view(self.owner)))
            with self.assertRaisesRegex(ActionError, "版本"):
                launch(store, a, runner=runner)
            self.assertEqual(version.call_args.kwargs["action"], "launch")
            self.assertFalse(called)
            version.return_value = True
            self.assertEqual(launch(store, a, runner=runner), 0)
            self.do("set-name", profile_id=a, expected="A", name="renamed")
            self.assertEqual(launch(store, a, runner=runner), 0)
            for mode in ("legacy", "different profile", "settings", "oauth", "credentials"):
                with self.subTest(mode=mode):
                    with store.edit() as state:
                        row = state["profiles"][a]
                        if mode == "legacy":
                            row.pop("verification")
                        elif mode == "different profile":
                            row["verification"] = state["profiles"][b]["verification"]
                        elif mode == "settings":
                            (home / "config.toml").write_text("changed")
                        else:
                            (home / mode).touch()
                    self.assertNotIn("launch", read())
                    with self.assertRaisesRegex(ActionError, "原账号行刷新额度"):
                        launch(store, a, runner=runner)
                    self.assertEqual(len(called), 2)
                    self.outcomes["quota", "renamed"] = dict(synthetic_quota(), identity=before["identity"],
                                                             verified_context=kimi_binding.context(home))
                    self.start("quota", [a])
                    self.wait()
                    verified = store.read()["profiles"][a]["verification"]
                    self.assertNotEqual(verified["since"], since)
                    since = verified["since"]
                    self.assertIn("launch", read())
            self.start("quota", [a])
            self.wait()
            self.assertEqual(store.read()["profiles"][a]["verification"]["since"], since)
            self.assertEqual(launch(store, a, runner=runner), 0)
            (home / "credentials").rename(home / "moved")
            (home / "credentials").symlink_to(home / "moved", target_is_directory=True)
            with self.assertRaisesRegex(ActionError, "原账号行刷新额度"):
                launch(store, a, runner=runner)
            self.assertEqual(len(called), 3)

    def test_manual_identity_recheck_requires_the_exact_quota_preview(self):
        a, = self.enroll("A")
        payload = {"profile_ids": [a], "action": "quota"}
        for changes in ({"batch": True}, {"action": "login"}, {"action": "send"}):
            with self.subTest(changes=changes), self.assertRaises(ActionError):
                self.do("egress-preview", **{**payload, **changes}, recheck_identity=True)
        for enabled in ("true", 1, None):
            with self.assertRaises(ActionError):
                self.do("egress-preview", **payload, recheck_identity=enabled)
        for enabled in (False, True):
            preview = self.do("egress-preview", **payload, recheck_identity=enabled)
            self.assertIs(preview.get("recheck_identity", False), enabled)
            with self.assertRaises((ActionError, client_network.NetworkError)):
                self.do("start", **payload, recheck_identity=not enabled, confirmation=preview["confirmation"])
        self.assertEqual(self.calls, [("login", "A")])

    def test_kimi_one_optional_identity_recheck_with_fresh_client_and_original_deadline(self):
        from agent_monitor.accounts import client_process, client_runtime

        a, = self.enroll("A")
        store = Store(self.root, client_registry.CLIENTS["kimi"], self.owner)
        for mode, expected in (("stable", ["identity", "quota"]), ("renew", ["identity", "identity", "quota"]),
                               ("off", ["identity"]), ("replace", ["identity"]), ("config", ["identity"]),
                               ("reject", ["identity"]), ("first-other", ["identity"]),
                               ("second-other", ["identity", "identity"]), ("again", ["identity", "identity"]),
                               ("after", ["identity", "identity", "quota"])):
            with self.subTest(mode=mode), contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(type(store.client), "executable", return_value=Path(__file__)))
                profile = store.read()["profiles"][a]
                runtime = client_runtime.Runtime(store)
                runtime._approved_binary = runtime._binary_identity()
                runtime.recheck_identity = mode != "off"
                home = runtime.home(profile)
                calls, phases = [], []
                def check(adapter, address, kind, region):
                    calls.append(kind)
                    if kind == "quota":
                        if mode == "after":
                            (home / "credentials" / "next").touch()
                        return synthetic_quota()
                    if mode == "reject":
                        return dict(status="failed", reason="refused", scope="account", needs_login=True)
                    if mode == "replace":
                        (home / "oauth").rename(home / "previous")
                        (home / "oauth").mkdir()
                    elif mode == "config":
                        (home / "config.toml").write_text("new")
                    elif mode != "stable" and (len(calls) == 1 or mode == "again"):
                        (home / "oauth" / (mode + str(len(calls)))).touch()
                    identity = profile["identity"]
                    if (mode, len(calls)) in (("first-other", 1), ("second-other", 2)):
                        identity = dict(identity, account_id="other")
                    return {"status": "completed", "identity": identity}

                child = stack.enter_context(patch.object(client_process, "child"))
                child.return_value.__enter__.return_value.local.side_effect = check
                stack.enter_context(patch.object(client_process, "verified_version", return_value=True))
                stack.enter_context(patch.object(client_process, "environment", return_value={}))
                stack.enter_context(patch.object(runtime.adapter, "service_preflight", return_value=None))
                result = runtime.run("quota", profile, "one", self.conn, threading.Event(), None, phases.append)
                self.assertEqual(calls, expected)
                self.assertEqual(child.call_count, expected.count("identity"))
                self.assertEqual((result["status"] == "completed"), mode in ("stable", "renew"))
                self.assertEqual(("verified_context" in result), mode in ("stable", "renew"))
                if mode in ("first-other", "second-other"):
                    self.assertTrue(profile["conflict"])
                if child.call_count == 2:
                    first, second = child.call_args_list
                    self.assertNotEqual(first.args[3], second.args[3])
                    self.assertEqual(first.args[5], second.args[5])
                    self.assertEqual(phases, ["dispatch", "identity_recheck"])

    def test_kimi_identity_changed_during_read_prevents_quota_and_dispatch(self):
        from agent_monitor.accounts import client_process, client_runtime
        a, = self.enroll("A")
        store = Store(self.root, client_registry.CLIENTS["kimi"], self.owner)
        profile = store.read()["profiles"][a]
        runtime = client_runtime.Runtime(store)
        home = runtime.home(profile)
        def change(*args):
            (home / "config.toml").write_text("changed during identity")
            return {"status": "completed", "identity": profile["identity"]}
        for operation in ("send", "quota"):
            with patch.object(client_process, "child") as child:
                local = child.return_value.__enter__.return_value.local
                local.side_effect = change
                result = runtime._service(operation, profile, home, None, {}, 0, None, None)
                self.assertEqual(result["status"], "not_sent" if operation == "send" else "failed")
                self.assertEqual(local.call_count, 1)
                self.assertNotIn("verified_context", result)

        def change_model(adapter, address, kind, region):
            if kind == "identity":
                return {"status": "completed", "identity": profile["identity"]}
            self.assertEqual(kind, "model")
            (home / "config.toml").write_text("different model")
            return {"status": "completed", "model": "model"}
        with patch.object(client_process, "child") as child:
            local = child.return_value.__enter__.return_value.local
            local.side_effect = change_model
            result = runtime._service("send", profile, home, None, {}, 0, None, None)
            self.assertEqual(result["status"], "not_sent")
            self.assertEqual(local.call_count, 2)

    def test_native_selection_keeps_current_project_and_does_not_modify_other_account(self):
        a, b = self.enroll("A", "B")
        store = Store(self.root, client_registry.CLIENTS["kimi"], self.owner)
        work = Path.cwd()
        homes = []
        def runner(args, **options):
            self.assertEqual(Path.cwd(), work)
            self.assertNotIn("KIMI_API_KEY", options["env"])
            selected = Path(options["env"]["KIMI_CODE_HOME"])
            homes.append(selected)
            self.assertNotIn("KIMI_LOOP_MAX_ATTEMPTS_PER_STEP", options["env"])
            with self.assertRaises(ActionError):
                self.start("quota", [selected.parent.name])
            return NS(returncode=0)
        with patch.object(client_registry.Client, "executable", return_value=Path("/fake/kimi")), \
             patch("agent_monitor.accounts.client_runtime.Runtime.launch_verified", return_value=True), \
             patch.dict(os.environ, KIMI_API_KEY="private", KIMI_CODE_HOME="original"):
            for pid in (a, b, a):
                self.assertEqual(launch(store, pid, runner=runner), 0)
            self.assertEqual(os.environ["KIMI_CODE_HOME"], "original")
        self.assertEqual([p.parent.name for p in homes], [a, b, a])
        self.do("set-disabled", profile_id=b, disabled=True)
        with patch.object(client_registry.Client, "executable", return_value=Path("/fake/kimi")), self.assertRaises(ActionError):
            launch(store, b, runner=runner)

    def test_verified_login_can_be_observed_without_claiming_an_unread_quota(self):
        pid, = self.enroll("A")
        store = Store(self.root, client_registry.CLIENTS[self.agent], self.owner)
        profile = store.read()["profiles"][pid]
        received = client_quota.attach({}, self.root)
        incoming = NS(admitted=[NS(meta={"rate_limits": received}, host="mac")], config=NS())
        first = client_quota.observations(incoming, "hub")[0]["accounts"][0]
        self.assertEqual(first["identity"], profile["identity"])
        self.assertEqual(first["identity_observed_at"], profile["last"]["login"]["updated_at"])
        self.assertIsNone(first["quota"])
        self.assertTrue(client_quota._row(dict(profile, automatic=True), store.client, owner=True)["automatic"])
        self.assertNotIn("last", first)
        for change in ({"bound": False}, {"conflict": True}, {"last": {}},
                       {"identity": {"account_id": "someone-else"}}):
            with store.edit() as state:
                state["profiles"][pid] = dict(profile, **change)
            self.assertNotIn("client_accounts", client_quota.attach({}, self.root))
        first["identity_observed_at"] = "invalid"
        self.assertIsNone(client_quota._row(first, store.client))

    def test_no_leak_in_stats_snapshot_and_cross_machine_projection(self):
        a, = self.enroll("A")
        self.start("quota", [a])
        self.wait()
        store = Store(self.root, client_registry.CLIENTS["kimi"], self.owner)
        with store.edit() as state:
            p = state["profiles"][a]
            p["token"] = "secret"
            p["quota"]["windows"][0]["code"] = "secret"
            p["identity"]["credential"] = "secret"
        result = client_quota.attach({"claude": {}, "codex": {}}, self.root)
        self.assertNotIn("secret", json.dumps(result))
        gen = NS(meta={"rate_limits": result}, host="mac")
        incoming = NS(admitted=[gen], config=NS(self_machine=NS(name="hub")))
        self.assertEqual(client_quota.observations(incoming, "hub")[0]["accounts"][0]["quota"]["windows"][0]["remaining"], 23)
        self.assertEqual(client_quota.observations(incoming, "mac"), [])
        self.assertEqual(client_quota.observations(NS(admitted=[NS(meta={"rate_limits": {}}, host="mac")],
                                                    config=NS()), "hub"), [])
