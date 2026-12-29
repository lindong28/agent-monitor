"""Owner receipts and terminal selection, with deterministic synthetic upstream boundaries."""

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
from agent_monitor.accounts import client_accounts as accounts, client_policy
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.cli.client import launch
from agent_monitor.contracts.session import validate
from agent_monitor.network import client_network
from agent_monitor.snapshots import client_quota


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
            return {"status": "completed", "identity": {"account_id": p["id"], "region": p["region"]}}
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
        for ctx in (patch.object(client_network.hub, "browser_route", return_value=self.conn),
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
        self.do("release", pause_id=snapshot["pause"]["id"])
        self.outcomes.clear()
        self.start("quota", [b])
        self.assertEqual(self.wait()["accounts"][2]["last"]["quota"]["status"], "completed")
        self.assertEqual(self.calls.count(("send", "B")), 1)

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
             patch.dict(os.environ, KIMI_API_KEY="private", KIMI_CODE_HOME="original"):
            for pid in (a, b, a):
                self.assertEqual(launch(store, pid, runner=runner), 0)
            self.assertEqual(os.environ["KIMI_CODE_HOME"], "original")
        self.assertEqual([p.parent.name for p in homes], [a, b, a])
        self.do("set-disabled", profile_id=b, disabled=True)
        with patch.object(client_registry.Client, "executable", return_value=Path("/fake/kimi")), self.assertRaises(ActionError):
            launch(store, b, runner=runner)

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
