"""Real manager/stdio with synthetic accounts; no provider credentials or network."""
import concurrent.futures
import copy
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_monitor.accounts import codex_accounts as ca
from scripts import verify_quota_updates as verify
from tests.test_codex_accounts import seed_auth

ROOT = Path(__file__).resolve().parents[1]


class BatchTests(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(ca, "START_INTERVAL_SECONDS", 0),
                      mock.patch.object(ca.network_policy, "endpoint", return_value="http://agent-monitor:synthetic-test-capability@127.0.0.1:9"),
                      mock.patch.object(ca.shutil, "which", return_value=sys.executable)):
            patch.start()
            self.addCleanup(patch.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home_patch = mock.patch.object(ca.Path, "home", return_value=Path(temp.name) / "home")
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.manager = ca.Manager(Path(temp.name) / "profiles")
        self.scenarios = {}
        real_popen = subprocess.Popen

        def spawn(command, **kwargs):
            self.assertEqual(command[:4], [sys.executable, "app-server", "--listen", "stdio://"])
            directory = Path(kwargs["env"]["CODEX_HOME"]).parent
            record = self.manager.read(directory)
            kwargs["env"].update(FAKE_EMAIL=record["email"], FAKE_ACCOUNT=record["account_id"],
                                 FAKE_SCENARIO=self.scenarios.get(record["id"], "success"))
            return real_popen([sys.executable, str(ROOT / "tests/fixtures/codex_account_server.py")], **kwargs)

        patch = mock.patch.object(ca.subprocess, "Popen", side_effect=spawn)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.manager.close)

    def add(self, index, scenario="success", signed_in=True):
        account = self.manager.add(f"account{index}@example.com", f"workspace-{index}")
        if signed_in:
            seed_auth(self.manager, account)
        self.scenarios[account["id"]] = scenario
        return account["id"]

    def wait(self, predicate=None):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            data = self.manager.list()
            if predicate(data) if predicate else not any(a["busy"] for a in data["accounts"]):
                return data
            time.sleep(.015)
        self.fail("batch did not reach expected state")

    def calls(self, pid, method="turn/start"):
        path = self.manager.directory(pid) / "calls.jsonl"
        return sum(json.loads(line).get("method") == method for line in path.read_text().splitlines()) if path.exists() else 0

    def confirmed_route(self, pairing="original", fingerprint="a"):
        preview = {"generation": 1, "routes": {name: "DIRECT" for name in ca.client_network.PREVIEW_ORIGINS}}
        bridge = mock.Mock(id=pairing, label="device", secret="fixture-secret",
                           recovery_device_fingerprint=fingerprint * 64)
        bridge.server.server_port = 9
        bridge.observe.return_value = preview
        return ca.client_network.ConfirmedRoute(bridge, preview)

    def failed_batch(self, scenario="failed_turn", size=9):
        ids = [self.add(i, scenario if i == 2 else "success") for i in range(size)]
        self.manager.start_batch(None, ids, network_route=self.confirmed_route())
        view = self.wait()
        catalog = [dict(account_state="known", account_id=a["account_id"], account_label=a["email"])
                   for a in view["accounts"]]
        return ids, catalog, view

    def test_older_sensitive_context_still_binds_the_actual_send_confirmation(self):
        ids, catalog, _ = self.failed_batch("terminal_plain", size=4)
        pid = ids[2]
        directory = self.manager.directory(pid)

        def change(secret):
            record = self.manager.read(directory)
            context = {"source": "turn/completed", "message": json.dumps({"prompt": secret})}
            record["operation"]["failure"]["error_context"] = [context]
            self.manager.save(directory, record)
            view = self.manager.observed(catalog)
            self.assertNotIn(secret, json.dumps(view))
            return next(row for row in view["accounts"] if row["id"] == pid)

        first, second = change("PRIVATE_ONE"), change("PRIVATE_TWO")
        self.assertEqual(first["operation"], second["operation"])
        self.assertNotEqual(first["send_recovery"]["revision"], second["send_recovery"]["revision"])
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, first["send_recovery"], catalog)
        self.manager.release_send_pause(pid, second["send_recovery"], catalog)
        self.assertEqual([self.calls(member) for member in ids], [1, 1, 1, 0])

    def test_failed_send_has_separate_retry_while_original_batch_can_continue(self):
        ids, catalog, original = self.failed_batch()
        pid = ids[2]
        def target(view):
            return next(row for row in view["accounts"] if row["id"] == pid)
        batch = original["batch"]
        self.assertEqual([item["operation"]["message_status"] for item in batch["items"]],
                         ["succeeded"] * 2 + ["failed"] + ["not_sent"] * 6)
        release = target(original)["send_recovery"]
        self.assertEqual(release["action"], "release-send-pause")
        self.assertEqual(release["pause_id"], original["upstream_pause"]["id"])
        self.assertEqual(release["operation_id"], target(original)["operation"]["id"])
        for changed in ({"operation_id": "old"}, {"id": ids[0]}, {"pause_id": "new"}, {"batch_id": "old"}):
            with self.assertRaises(ca.ActionError):
                self.manager.release_send_pause(pid, {**release, **changed}, catalog)
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, release, [])
        with self.assertRaises(ca.ActionError):
            self.manager.resume(ids[1], next(a for a in original["accounts"] if a["id"] == ids[1])["operation"]["id"], release["pause_id"])
        with self.assertRaises(ca.ActionError):
            self.manager.resume(pid, release["operation_id"], release["pause_id"])
        self.assertEqual(self.manager.list()["upstream_pause"], original["upstream_pause"])
        with mock.patch.object(self.manager, "open_rpc", side_effect=AssertionError("no provider")) as rpc:
            self.manager.release_send_pause(pid, release, catalog)
            with self.assertRaises(ca.ActionError):
                self.manager.release_send_pause(pid, release, catalog)
            rpc.assert_not_called()
        self.assertEqual(self.manager.list()["batch"], batch)
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 1] + [0] * 6)
        self.assertFalse(self.manager.controls.read("codex").get("pause"))
        retry = target(self.manager.observed(catalog))["send_recovery"]
        self.assertEqual(retry["action"], "retry-send")
        self.assertEqual(retry["pause_id"], release["pause_id"])
        proof = self.manager.stored_receipts()["items"][2]["send_recovery"]
        self.assertEqual(proof["pause"], ca.receipt_digest(release["pause_id"]))
        self.assertNotIn("retry", proof)
        self.scenarios[pid] = "quota_allowed"
        with self.assertRaises(ca.ActionError):
            self.manager.retry_send(pid, retry, catalog, network_route=self.confirmed_route("other", "b"))
        route = self.confirmed_route("new-pairing")
        self.manager.retry_send(pid, retry, catalog, network_route=route)
        result = self.wait()
        self.assertEqual(result["batch"], batch)
        self.assertEqual(self.manager.retry_targets(result), set(ids[3:]))
        new = target(result)["operation"]
        self.assertEqual(new["message_status"], "succeeded")
        self.assertNotIn("batch_id", new)
        self.assertNotEqual(new["id"], release["operation_id"])
        with self.assertRaises(ca.ActionError):
            self.manager.retry_send(pid, retry, catalog, network_route=route)
        self.manager.start(pid, refresh_only=True)
        self.wait()
        restarted = ca.Manager(self.manager.root)
        self.addCleanup(restarted.close)
        after = restarted.observed(catalog)
        receipt = restarted.stored_receipts()["items"][2]["send_recovery"]
        self.assertEqual(receipt["retry"]["operation"], ca.receipt_digest(new["id"]))
        self.assertEqual(receipt["attempts"], 1)
        self.assertEqual(receipt["retry"]["message"], "succeeded")
        self.assertNotIn(pid, json.dumps(receipt))
        self.assertEqual(target(after)["send_retry_result"]["id"], new["id"])
        self.assertNotIn("send_recovery", target(after))
        self.assertEqual(after["batch"], batch)
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 2] + [0] * 6)
        for i in ids[3:]:
            self.scenarios[i] = "quota_allowed"
        self.manager.retry_batch(batch["id"], ids, network_route=route, confirmed_ids=set(ids[3:]))
        finished = self.wait()
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 2] + [1] * 6)
        self.assertEqual(finished["batch"]["items"][2], batch["items"][2])

    def test_retry_preflight_recovery_stays_on_one_member(self):
        ids, catalog, first = self.failed_batch()
        pid = ids[2]
        def target(data):
            return next(a for a in data["accounts"] if a["id"] == pid)
        release = target(first)["send_recovery"]
        self.manager.release_send_pause(pid, release, catalog)
        binding = target(self.manager.list())["send_recovery"]
        self.scenarios[pid] = "prequota_transport"
        route = self.confirmed_route()
        self.manager.retry_send(pid, binding, catalog, network_route=route)
        view = self.wait()
        pause = view["upstream_pause"]
        operation = target(view)["operation"]
        self.assertEqual(operation["message_status"], "not_sent")
        self.assertEqual(self.calls(pid), 1)
        self.assertTrue(ca.recoverable_quota_operation(target(view), {"pause": pause}, allow_post_send=True))
        for field in ("member", "operation_id", "batch_id"):
            altered = copy.deepcopy(target(view))
            altered["operation"]["retry_of"][field] = "changed"
            self.assertFalse(ca.pre_send_quota_pending(altered, pause))
        context = self.manager.recovery_network_context(pid)
        with self.assertRaises(ca.ActionError):
            self.manager.bind_recovery_network(pid, operation["id"], pause["id"], context,
                                               self.confirmed_route("wrong", "b"))
        self.manager.bind_recovery_network(pid, operation["id"], pause["id"], context, route)
        self.manager.record_quota_recovery(pid, operation["id"], pause["id"],
                                            {**first["batch"]["items"][2]["operation"]["before"],
                                             "ordinary_usage_allowed": True})
        recovered = target(self.manager.list())["operation"]
        self.assertEqual(recovered["message_status"], "not_sent")
        self.assertIn("仅重试此账号", recovered["detail"])
        self.manager.controls.resume("codex", pause["id"])
        second = target(self.manager.observed(catalog))["send_recovery"]
        self.assertEqual(second["pause_id"], release["pause_id"])
        self.assertNotEqual(second["revision"], binding["revision"])
        self.scenarios[pid] = "quota_allowed"
        self.manager.retry_send(pid, second, catalog, network_route=route)
        result = self.wait()
        self.assertEqual(target(result)["send_retry_result"]["message_status"], "succeeded")
        self.assertEqual(first["batch"], result["batch"])
        self.assertEqual(self.manager.retry_targets(result), set(ids[3:]))
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 2] + [0] * 6)

    def test_retry_waits_for_automatic_work_without_becoming_a_new_batch(self):
        ids, catalog, first = self.failed_batch(size=4)
        pid = ids[2]
        def card():
            return next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
        self.manager.release_send_pause(pid, card()["send_recovery"], catalog)
        binding = card()["send_recovery"]
        lease = self.manager.controls.acquire("codex")
        try:
            blocked = card()
            self.assertTrue(blocked.get("send_retry_waiting"))
            self.assertNotIn("send_recovery", blocked)
            with self.assertRaises(ca.ActionError):
                self.manager.preview_send_retry(pid, binding, catalog, self.confirmed_route())
        finally:
            lease.close()
        self.assertEqual(card()["send_recovery"], binding)
        self.assertFalse(card().get("send_retry_waiting"))
        self.assertEqual(self.manager.list()["batch"], first["batch"])

    def test_old_noncompleted_turn_requires_review_of_uncertainty(self):
        ids, catalog, view = self.failed_batch(size=4)
        pid = ids[2]
        directory = self.manager.directory(pid)
        record = self.manager.read(directory)
        op = record["operation"]
        def card():
            return next(a for a in self.manager.observed(catalog)["accounts"] if a["id"] == pid)
        op["failure"] = {"stage": "sending", "category": "unknown"}
        # The old writer produced exactly this shape for failed, interrupted,
        # and malformed turn status. None is proof of a confirmed failure.
        self.assertFalse(ca.send_recovery.failed(op))
        for key in ("last_event", "turn_id", "thread_id", "last_request"):
            bad = copy.deepcopy(record)
            del bad["operation"]["diagnostics"][key]
            self.manager.save(directory, bad)
            self.assertNotIn("send_recovery", card())
        for status in ("interrupted", "unknown", "completed", None):
            bad = copy.deepcopy(record)
            bad["operation"]["failure"]["turn_status"] = status
            self.manager.save(directory, bad)
            self.assertNotIn("send_recovery", card())
        self.manager.save(directory, record)
        release = card()["send_recovery"]
        self.assertTrue(release["unconfirmed_turn"])
        # JSON booleans must not be interchangeable with numeric 1.
        for flag, reviewed in ((1, False), (1, True), (1.0, True), (True, 1)):
            with self.subTest(flag=flag, reviewed=reviewed), self.assertRaises(ca.ActionError):
                self.manager.release_send_pause(pid, {**release, "unconfirmed_turn": flag}, catalog,
                                                reviewed_unconfirmed=reviewed)
            self.assertEqual(self.manager.list()["upstream_pause"], view["upstream_pause"])
        changed = copy.deepcopy(record)
        changed["operation"]["diagnostics"]["turn_id"] = "another"
        self.manager.save(directory, changed)
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, release, catalog, reviewed_unconfirmed=True)
        self.manager.save(directory, record)
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, release, catalog)
        with self.assertRaises(ca.ActionError):
            self.manager.resume(pid, op["id"], release["pause_id"])
        self.assertEqual(self.manager.list()["upstream_pause"], view["upstream_pause"])
        self.manager.release_send_pause(pid, release, catalog, reviewed_unconfirmed=True)
        self.assertEqual(self.calls(pid), 1)
        binding = card()["send_recovery"]
        self.assertTrue(binding["unconfirmed_turn"])
        state = self.manager.controls.read("codex")
        del state["acknowledgements"][pid]["reviewed_unconfirmed"]
        self.assertIsNone(ca.send_recovery.acknowledged(record, op, state))
        self.assertEqual(binding["action"], "retry-send")
        self.assertNotIn("turn_status", self.manager.read(directory)["operation"]["failure"])
        self.assertNotIn("turn_status", self.manager.list()["batch"]["items"][2]["operation"]["failure"])

    def test_late_incident_after_account_refusal_without_a_shared_pause(self):
        ids, catalog, first = self.failed_batch(size=4)
        pid = ids[2]

        def card():
            return next(a for a in self.manager.list()["accounts"] if a["id"] == pid)

        def incident():
            return dict(self.manager.stored_receipts(), management_machine="hub")

        self.manager.release_send_pause(pid, card()["send_recovery"], catalog)
        self.scenarios[pid] = "allowed_usage_limit"
        self.manager.retry_send(pid, card()["send_recovery"], catalog, network_route=self.confirmed_route())
        self.wait()
        before = incident()
        self.assertIsNone(before["pause"])
        self.assertIn("quota", card()["restrictions"])

        def check(current, expected, baseline=before):
            report = {"accounts": {item["member"]: {} for item in before["items"]}}
            findings = verify.incident_findings(current, report, baseline)
            self.assertEqual((report.get("send_recovery") or {}).get("state"), expected)
            self.assertTrue({"not_sent", "send_not_confirmed"} <= {f["reason"] for f in findings})

        self.manager.clear_quota_hold(pid, card()["quota_hold_revision"])
        check(incident(), "unverified")
        self.scenarios[pid] = "quota_allowed"
        self.manager.retry_send(pid, card()["send_recovery"], catalog, network_route=self.confirmed_route())
        self.wait()
        after = incident()
        check(dict(after, items=list(reversed(after["items"]))), "succeeded")
        self.assertEqual(first["batch"], self.manager.list()["batch"])
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 3, 0])
        for key, value in (("target_operation", "wrong"), ("target_pause", "wrong"),
                           ("target_account_only", False), ("attempts", True), ("attempts", 1)):
            wrong = copy.deepcopy(after)
            wrong["items"][2]["send_recovery"][key] = value
            check(wrong, "unverified")
        check(dict(after, management_machine="peer"), "unverified")
        missing = copy.deepcopy(before)
        del missing["items"][2]["send_recovery"]["retry"]["account_only_failure"]
        check(after, None, missing)
        # Two different affected accounts cannot select a unique send baseline.
        ambiguous = copy.deepcopy(before)
        ambiguous["items"][0].update(message="failed", stage="failed", account_only_failure=True)
        check(after, None, ambiguous)
        # The message outcome is independent of the quota read after it.
        partial = copy.deepcopy(after)
        partial["items"][2]["send_recovery"]["retry"].update(stage="partial", quota="failed", observed_at=None)
        check(partial, "sent_quota_unverified")

    def test_new_test_cannot_reuse_a_known_failed_operation(self):
        ids, catalog, _ = self.failed_batch(size=4)
        pid = ids[2]

        def card():
            return next(a for a in self.manager.list()["accounts"] if a["id"] == pid)

        def incident():
            return dict(self.manager.stored_receipts(), management_machine="hub")

        def retry(scenario):
            self.scenarios[pid] = scenario
            self.manager.retry_send(pid, card()["send_recovery"], catalog, network_route=self.confirmed_route())
            self.wait()

        self.manager.release_send_pause(pid, card()["send_recovery"], catalog)
        retry("allowed_failed_turn")
        prior_id = card()["operation"]["id"]
        self.manager.release_send_pause(pid, card()["send_recovery"], catalog)
        retry("allowed_usage_limit")
        baseline = incident()
        self.assertEqual(baseline["items"][2]["send_recovery"]["target_operation"], ca.receipt_digest(prior_id))
        self.manager.clear_quota_hold(pid, card()["quota_hold_revision"])
        retry("quota_allowed")

        def check(expected):
            report = {"accounts": {item["member"]: {} for item in baseline["items"]}}
            findings = verify.incident_findings(incident(), report, baseline)
            self.assertEqual(report["send_recovery"]["state"], expected)
            self.assertEqual(any(f["reason"] == "original_recovery_unverified" for f in findings),
                             expected != "succeeded")

        check("succeeded")
        directory = self.manager.directory(pid)
        wrong = self.manager.read(directory)
        wrong["operation"]["id"] = prior_id
        self.manager.save(directory, wrong)
        check("unverified")
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 4, 0])

    def test_later_conflicting_link_cannot_be_downgraded_to_release_only(self):
        ids, catalog, _ = self.failed_batch(size=4)
        pid = ids[2]
        directory = self.manager.directory(pid)

        def card():
            return next(a for a in self.manager.list()["accounts"] if a["id"] == pid)

        def snapshot():
            return dict(self.manager.stored_receipts(), management_machine="hub")

        before = snapshot()

        def state():
            report = {"accounts": {item["member"]: {} for item in before["items"]}}
            verify.incident_findings(snapshot(), report, before)
            return report["send_recovery"]["state"]

        self.manager.release_send_pause(pid, card()["send_recovery"], catalog)
        self.assertEqual(state(), "released")
        self.scenarios[pid] = "quota_allowed"
        self.manager.retry_send(pid, card()["send_recovery"], catalog, network_route=self.confirmed_route())
        self.wait()
        saved = self.manager.read(directory)
        self.assertEqual(state(), "succeeded")
        for field in ("operation_id", "batch_id", "member", "failed_id", "pause_id"):
            wrong = copy.deepcopy(saved)
            wrong["operation"]["retry_of"][field] = "wrong"
            self.manager.save(directory, wrong)
            with self.subTest(field=field):
                self.assertEqual(state(), "unverified")
        unrelated = copy.deepcopy(saved)
        unrelated["operation"]["retry_of"].update(operation_id="old", batch_id="elsewhere")
        self.manager.save(directory, unrelated)
        self.assertEqual(state(), "released")
        self.manager.save(directory, saved)
        self.assertEqual(state(), "succeeded")

    def test_single_retry_can_fail_again_without_reusing_the_old_release(self):
        ids, catalog, view = self.failed_batch(size=4)
        pid = ids[2]
        def card():
            return next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
        first = card()["send_recovery"]
        # Recovery permission follows the complete original evidence, not a
        # maintainer-maintained copy of whichever fields the UI happens to show.
        directory = self.manager.directory(pid)
        recorded = self.manager.read(directory)
        changed = copy.deepcopy(recorded)
        changed["operation"]["failure"]["error_context"] = [{
            "source": "turn/completed", "message": "A different diagnostic reason."}]
        self.manager.save(directory, changed)
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, first, catalog)
        self.manager.save(directory, recorded)
        self.manager.release_send_pause(pid, first, catalog)
        retry = card()["send_recovery"]
        route = self.confirmed_route()
        self.scenarios[pid] = "allowed_terminal_stream"
        self.manager.retry_send(pid, retry, catalog, network_route=route)
        failed = self.wait()
        self.assertEqual(failed["batch"], view["batch"])
        second = card()["send_recovery"]
        self.assertEqual(second["action"], "release-send-pause")
        self.assertNotEqual(second["pause_id"], first["pause_id"])
        self.assertEqual(second["operation_id"], card()["send_retry_result"]["id"])

        def incident():
            return dict(self.manager.stored_receipts(), management_machine="hub")

        # Start investigating here, without a report from before the first retry.
        baseline = incident()
        self.assertNotEqual(baseline["operation"], baseline["items"][2]["operation"])

        def check(expected, current=None, previous=baseline):
            report = {"accounts": {item["member"]: {} for item in baseline["items"]}}
            findings = verify.incident_findings(current or incident(), report, previous)
            self.assertEqual(report["send_recovery"]["state"], expected)
            reasons = {f["reason"] for f in findings}
            self.assertTrue({"not_sent", "send_not_confirmed"} <= reasons)
            self.assertEqual("original_recovery_unverified" in reasons, expected != "succeeded")

        check("unverified")
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, first, catalog)
        self.manager.release_send_pause(pid, second, catalog)
        check("released")
        wrong_release = incident()
        wrong_release["items"][2]["send_recovery"]["released_pause"] = ca.receipt_digest(first["pause_id"])
        check("unverified", wrong_release)
        with self.assertRaises(ca.ActionError):
            self.manager.retry_send(pid, retry, catalog, network_route=route)
        # A query without explicit permission cannot send, even with fresh consent.
        self.scenarios[pid] = "success"
        self.manager.retry_send(pid, card()["send_recovery"], catalog, network_route=route)
        self.wait()
        self.assertEqual(card()["send_retry_result"]["message_status"], "not_sent")
        check("not_sent")
        self.assertEqual(self.calls(pid), 2)
        self.scenarios[pid] = "quota_allowed"
        self.manager.retry_send(pid, card()["send_recovery"], catalog, network_route=route)
        self.wait()
        saved = self.manager.stored_receipts()["items"][2]["send_recovery"]
        self.assertEqual(saved["pause"], ca.receipt_digest(first["pause_id"]))
        self.assertEqual(saved["retry"]["message"], "succeeded")
        self.assertEqual(saved["attempts"], 3)
        self.assertEqual(saved["target_operation"], ca.receipt_digest(second["operation_id"]))
        self.assertEqual(saved["target_pause"], ca.receipt_digest(second["pause_id"]))
        self.assertEqual([self.calls(i) for i in ids], [1, 1, 3, 0])
        after = incident()
        check("succeeded", dict(after, items=list(reversed(after["items"]))))
        for key in ("management_machine", "batch"):
            check("unverified", dict(after, **{key: "other"}))
        for key in ("operation", "pause"):
            check("unverified", after, dict(baseline, **{key: "other"}))
        for key, value in (("member", after["items"][0]["member"]), ("operation", "different"),
                           ("target_operation", saved["operation"]), ("target_pause", saved["pause"]),
                           ("pause", "other"), ("batch", "other"), ("attempts", 1), ("attempts", True)):
            wrong = copy.deepcopy(after)
            wrong["items"][2]["send_recovery"][key] = value
            check("unverified", wrong)
        for snapshot in (baseline, after):
            wrong = copy.deepcopy(snapshot)
            wrong["items"][2]["send_recovery"]["retry"]["member"] = after["items"][0]["member"]
            check("unverified", wrong if snapshot is after else after, wrong if snapshot is baseline else baseline)
        # An older reader omitted the immediate target. It still proves the
        # original batch link, but cannot substantiate this specific recovery.
        legacy = copy.deepcopy(after)
        del legacy["items"][2]["send_recovery"]["target_operation"]
        check("unverified", legacy)
        check("unverified", dict(after, items=after["items"] + after["items"][:1]))

    def test_single_retry_partial_or_missing_completion_never_offers_resend(self):
        root = self.manager.root.parent
        for i, (scenario, message, quota) in enumerate((
                ("allowed_disconnect", "unknown", "not_read"),
                ("allowed_quota_failure", "succeeded", "failed"))):
            with self.subTest(scenario=scenario):
                self.manager = ca.Manager(root / f"group{i}" / "profiles")
                self.addCleanup(self.manager.close)
                ids, catalog, view = self.failed_batch(size=4)
                pid = ids[2]
                def target(view):
                    return next(a for a in view["accounts"] if a["id"] == pid)
                self.manager.release_send_pause(pid, target(view)["send_recovery"], catalog)
                self.scenarios[pid] = scenario
                self.manager.retry_send(pid, target(self.manager.list())["send_recovery"], catalog,
                                        network_route=self.confirmed_route())
                result = self.wait()
                self.assertEqual(result["batch"], view["batch"])
                self.assertNotIn("send_recovery", target(result))
                op = target(result)["send_retry_result"]
                self.assertEqual((op["message_status"], op["quota_status"]), (message, quota))
                self.assertEqual(self.calls(pid), 2)
                self.assertEqual(self.manager.retry_targets(result), {ids[3]})

    def test_account_only_failure_does_not_stop_peers_or_replace_batch_on_retry(self):
        ids, catalog, view = self.failed_batch("usage_limit", size=4)
        pid = ids[2]
        def card():
            return next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
        self.assertFalse(view["upstream_pause"])
        self.assertIn("quota", card()["restrictions"])
        self.assertNotIn("send_recovery", card())
        self.assertEqual(self.calls(ids[3]), 1)
        before = dict(self.manager.stored_receipts(), management_machine="hub")
        self.manager.clear_quota_hold(pid, card()["quota_hold_revision"])
        for scenario, count in (("success", 1), ("quota_allowed", 2)):
            self.scenarios[pid] = scenario
            retry = card()["send_recovery"]
            self.assertIsNone(retry["pause_id"])
            self.manager.retry_send(pid, retry, catalog, network_route=self.confirmed_route())
            self.assertEqual(self.wait()["batch"], view["batch"])
            self.assertEqual(self.calls(pid), count)
            current = dict(self.manager.stored_receipts(), management_machine="hub")
            report = {"accounts": {i["member"]: {} for i in before["items"]}}
            verify.incident_findings(current, report, before)
            self.assertEqual(report["send_recovery"]["state"], "succeeded" if count == 2 else "not_sent")
        self.assertEqual(card()["send_retry_result"]["message_status"], "succeeded")
        self.assertNotIn("send_recovery", card())

    def test_release_preserves_account_holds_and_rejects_a_replacement_pause(self):
        ids, catalog, view = self.failed_batch(size=3)
        pid = ids[2]
        directory = self.manager.directory(pid)
        record = self.manager.read(directory)
        record["restrictions"] = {k: {"created_at": ca.now()} for k in ("authentication", "quota", "rate_limit", "unknown")}
        self.manager.save(directory, record)
        old = next(a for a in self.manager.list()["accounts"] if a["id"] == pid)["send_recovery"]
        state = self.manager.controls.read("codex")
        state["pause"]["id"] = "replacement"
        self.manager.controls._save("codex", state)
        with self.assertRaises(ca.ActionError):
            self.manager.release_send_pause(pid, old, catalog)
        release = next(a for a in self.manager.list()["accounts"] if a["id"] == pid)["send_recovery"]
        self.manager.release_send_pause(pid, release, catalog)
        self.assertEqual(self.manager.read(directory), record)
        self.assertNotIn("send_recovery", next(a for a in self.manager.list()["accounts"] if a["id"] == pid))
        self.assertEqual(self.calls(pid), 1)

    def test_unconfirmed_message_never_gets_failed_turn_recovery(self):
        ids, _, data = self.failed_batch("disconnect", size=3)
        self.assertEqual(data["batch"]["items"][2]["operation"]["message_status"], "unknown")
        self.assertFalse(any(a.get("send_recovery") for a in data["accounts"]))
        self.assertEqual(self.calls(ids[2]), 1)

    def test_all_accounts_once_duplicate_requests_and_explicit_next_round(self):
        ids = [self.add(i) for i in range(3)]
        batch_id = self.manager.start_batch(None)["batch"]["id"]
        data = self.wait()
        self.assertEqual({i["operation"]["message_status"] for i in data["batch"]["items"]}, {"succeeded"})
        self.assertEqual(self.manager.start_batch(None)["batch"]["id"], batch_id)
        self.manager.retry_batch(batch_id)
        for pid in ids:
            self.assertEqual(self.calls(pid), 1)
            with self.assertRaises(ca.ActionError):
                self.manager.start(pid)
        self.manager.start_batch(batch_id)
        self.wait()
        for pid in ids:
            self.assertEqual(self.calls(pid), 2)

    def test_each_account_draws_again_only_on_explicit_new_round(self):
        ids = [self.add(i) for i in range(2)]
        selected = [ca.MESSAGES[0], ca.MESSAGES[-1], ca.MESSAGES[10], ca.MESSAGES[20]]
        with mock.patch.object(ca.secrets, "choice", side_effect=selected) as choose:
            batch_id = self.manager.start_batch(None)["batch"]["id"]
            data = self.wait()
            first = {a["id"]: a["operation"]["message"] for a in data["accounts"]}
            self.assertEqual(set(first.values()), set(selected[:2]))
            self.manager.start_batch(None)
            self.manager.retry_batch(batch_id)
            self.assertEqual(choose.call_count, 2)
            self.manager.start(ids[0], refresh_only=True)
            refreshed = self.wait()
            account = next(a for a in refreshed["accounts"] if a["id"] == ids[0])
            self.assertNotIn("message", account["operation"])
            self.assertEqual(account["batch_result"]["message"], first[ids[0]])
            self.assertEqual(choose.call_count, 2)
            self.manager.start_batch(batch_id)
            data = self.wait()
            self.assertEqual({a["operation"]["message"] for a in data["accounts"]}, set(selected[2:]))
            self.assertEqual(choose.call_args_list, [mock.call(ca.MESSAGES)] * 4)
        for pid in ids:
            calls = [json.loads(line) for line in (self.manager.directory(pid) / "calls.jsonl").read_text().splitlines()]
            sent = [c["params"]["input"][0]["text"] for c in calls if c.get("method") == "turn/start"]
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0], first[pid])
            self.assertEqual(sent[1], next(a["operation"]["message"] for a in data["accounts"] if a["id"] == pid))

    def test_entire_account_and_peer_cleanup_finish_before_next_account_starts(self):
        first, second = self.add(1), self.add(2)
        cleanup_started = threading.Event()
        permit_cleanup = threading.Event()
        second_started = threading.Event()
        original = self.manager.rpc_factory
        order = []

        def factory(directory, cancelled):
            pid = self.manager.read(directory)["id"]
            order.append(pid)
            if pid == second:
                second_started.set()
            rpc = original(directory, cancelled)
            close = rpc.close
            if pid == first:
                def hold_cleanup():
                    cleanup_started.set()
                    if not permit_cleanup.wait(3):
                        raise AssertionError("test did not release peer cleanup")
                    close()
                    self.assertIsNotNone(rpc.process.poll())
                rpc.close = hold_cleanup
            return rpc

        self.manager.rpc_factory = factory
        try:
            self.manager.start_batch(None)
            self.assertTrue(cleanup_started.wait(3))
            self.assertFalse(second_started.wait(.1))
            self.assertEqual(self.calls(second, "initialize"), 0)
        finally:
            permit_cleanup.set()
        self.wait()
        self.assertEqual(order, [first, second])
        self.assertEqual([self.calls(first), self.calls(second)], [1, 1])

    def test_subset_round_retains_excluded_account_result_through_quota_refresh(self):
        first, second = self.add(1), self.add(2)
        old = self.manager.start_batch(None)["batch"]["id"]
        self.wait()
        self.manager.start_batch(old, {second})
        self.wait()
        self.manager.start(first, refresh_only=True)
        self.wait()
        record = self.manager.view(self.manager.directory(first))
        self.assertEqual(record["batch_result"]["batch_id"], old)
        self.assertEqual(record["batch_result"]["message_status"], "succeeded")
        self.assertEqual(self.calls(first), 1)
        self.assertEqual(self.calls(second), 2)

    def test_subset_preservation_failure_does_not_publish_or_send(self):
        first, second = self.add(1), self.add(2)
        old = self.manager.start_batch(None)["batch"]["id"]
        self.wait()
        original_save = self.manager.save
        def fail_preservation(directory, record):
            if record["id"] == first and record.get("batch_result", {}).get("batch_id") == old:
                raise OSError("fixture retention failure")
            return original_save(directory, record)
        with mock.patch.object(self.manager, "save", side_effect=fail_preservation):
            with self.assertRaises(OSError):
                self.manager.start_batch(old, {second})
        self.assertEqual(self.manager.read_batch()["id"], old)
        self.assertEqual(self.calls(first), 1)
        self.assertEqual(self.calls(second), 1)

    def test_first_failure_stops_remaining_accounts_and_preserves_send_result(self):
        good = self.add(1)
        partial = self.add(2, "quota_failure")
        unknown = self.add(3, "disconnect")
        failed = self.add(4, "failed_turn")
        batch_id = self.manager.start_batch(None)["batch"]["id"]
        data = self.wait()
        statuses = {item["profile_id"]: item["operation"]["message_status"] for item in data["batch"]["items"]}
        self.assertEqual(statuses, {good: "succeeded", partial: "succeeded", unknown: "not_sent", failed: "not_sent"})
        self.assertEqual([self.calls(pid) for pid in (good, partial, unknown, failed)], [1, 1, 0, 0])
        self.scenarios[partial] = "success"
        original = next(a for a in data["accounts"] if a["id"] == partial)
        self.manager.resume(partial, original["operation"]["id"], data["upstream_pause"]["id"])
        self.manager.start(partial, refresh_only=True)
        data = self.wait()
        statuses = {item["profile_id"]: item["operation"]["message_status"] for item in data["batch"]["items"]}
        self.assertEqual(statuses[partial], "succeeded")
        self.assertEqual(self.calls(partial), 1)
        self.assertNotIn("SECRET_FIXTURE_TOKEN", json.dumps(data))

    def test_missing_authorizations_are_skipped_without_device_codes(self):
        missing = [self.add(i, "deferred_login", signed_in=False) for i in range(3)]
        good = self.add(4)
        self.manager.start_batch(None)
        data = self.wait()
        for pid in missing:
            account = next(a for a in data["accounts"] if a["id"] == pid)
            self.assertEqual(account["operation"]["failure"]["category"], "needsLogin")
            self.assertEqual(self.calls(pid, "account/login/start"), 0)
            self.assertEqual(self.calls(pid, "initialize"), 0)
        self.assertEqual(self.calls(good), 1)
        self.assertIsNone(data["upstream_pause"])

    def test_account_authentication_hold_does_not_pause_other_quota_queries(self):
        held, good = self.add(1), self.add(2)
        directory = self.manager.directory(held)
        record = self.manager.read(directory)
        record["restrictions"] = {"authentication": {"category": "unauthorized", "created_at": ca.now()}}
        self.manager.save(directory, record)
        self.manager.start_refresh_batch([held, good])
        data = self.wait()
        self.assertEqual(self.calls(held, "account/read"), 0)
        self.assertEqual(self.calls(good, "account/rateLimits/read"), 1)
        self.assertIsNone(data["upstream_pause"])
        self.assertEqual(self.calls(good), 0)

    def test_quota_partial_failure_disabled_attribution_and_remaining_resume(self):
        ids = [self.add(i, "quota_rpc_diagnostic" if i == 3 else "success") for i in range(9)]
        self.manager.start_refresh_batch(ids)
        data = self.wait()
        batch = data["quota_batch"]
        self.assertEqual([item["operation"]["stage"] for item in batch["items"]], ["succeeded"] * 3 + ["failed"] * 6)
        self.assertEqual([self.calls(pid, "account/read") for pid in ids], [0] * 9)
        self.assertEqual([self.calls(pid, "account/rateLimits/read") for pid in ids], [1] * 4 + [0] * 5)
        failed = next(a for a in data["accounts"] if a["id"] == ids[3])
        pause = data["upstream_pause"]
        self.assertEqual(failed["operation"]["failure"]["category"], "needsReauth")
        self.assertEqual(pause["source"], {"profile_id": ids[3], "operation_id": failed["operation"]["id"], "action": "quota"})
        self.assertEqual(pause["failure"]["upstream_code"], "token_revoked")
        first_readings = [item["operation"]["after"] for item in batch["items"][:3]]
        self.manager.set_disabled(ids[3], True, failed["operation"]["id"])
        with self.assertRaises(ca.ActionError):
            self.manager.attribute_account_pause(ids[3], failed["operation"]["id"], "stale")
        directory = self.manager.directory(ids[3])
        original = self.manager.read(directory)
        for fields in ({"message_status": "unknown"}, {"stage": "succeeded"}, {"login_only": True},
                       {"failure": {"category": "clientNetworkDisconnected"}},
                       {"diagnostics": {"last_request": "turn/start"}}):
            with self.subTest(fields=fields):
                changed = copy.deepcopy(original)
                changed["operation"].update(fields)
                self.manager.save(directory, changed)
                with self.assertRaises(ca.ActionError):
                    self.manager.attribute_account_pause(ids[3], failed["operation"]["id"], pause["id"])
                self.assertEqual(self.manager.controls.read("codex")["pause"], pause)
        self.manager.save(directory, original)
        self.manager.attribute_account_pause(ids[3], failed["operation"]["id"], pause["id"])
        restarted = ca.Manager(self.manager.root)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.quota_pending(set(ids)), ids[4:])
        self.assertEqual(restarted.list()["quota_batch"]["id"], batch["id"])
        self.manager.start_refresh_batch(ids[4:], retry_revision=batch["revision"])
        result = self.wait()
        self.assertEqual([self.calls(pid, "account/rateLimits/read") for pid in ids], [1] * 9)
        self.assertEqual([self.calls(pid) for pid in ids], [0] * 9)
        self.assertEqual([item["operation"]["after"] for item in result["quota_batch"]["items"][:3]], first_readings)
        self.assertIsNone(result["upstream_pause"])
        self.assertEqual(self.manager.controls.read("codex")["last_pause"], pause)

    def test_quota_batch_preserves_send_results_and_retry_never_resends(self):
        ids = [self.add(i) for i in range(2)]
        send_id = self.manager.start_batch(None)["batch"]["id"]
        sent = self.wait()["batch"]
        self.manager.start_refresh_batch(ids)
        data = self.wait()
        self.assertEqual(data["batch"], sent)
        self.manager.retry_batch(send_id)
        self.wait()
        self.assertEqual([self.calls(pid) for pid in ids], [1, 1])
        self.assertEqual([self.calls(pid, "account/rateLimits/read") for pid in ids], [3, 3])

    def test_confirmed_continuation_requires_fresh_permission_for_each_pending_member(self):
        ids = [self.add(i, scenario) for i, scenario in enumerate(("success", "quota_denied", "quota_allowed"))]
        ca.write_record(self.manager.root / "batch.json", {"id": "original", "created_at": ca.now(), "profile_ids": ids})
        self.manager.retry_batch("original", confirmed_ids=set(ids))
        result = self.wait()
        self.assertEqual([self.calls(pid) for pid in ids], [0, 0, 1])
        self.assertEqual([row["operation"]["message_status"] for row in result["batch"]["items"]],
                         ["not_sent", "not_sent", "succeeded"])
        self.assertFalse(result["upstream_pause"])
        self.assertEqual(result["batch"]["id"], "original")

    def test_change_after_quota_before_turn_stops_batch_without_sending(self):
        ids = [self.add(i, "quota_allowed") for i in range(2)]
        route = self.confirmed_route()
        original = route._route.observe.return_value
        route._route.observe.side_effect = lambda **kw: {
            **original, "generation": 2 if self.calls(ids[0], "thread/start") else 1}
        self.manager.start_batch(None, ids, network_route=route)
        result = self.wait()
        self.assertEqual([self.calls(pid) for pid in ids], [0, 0])
        self.assertEqual([self.calls(pid, "account/rateLimits/read") for pid in ids], [1, 0])
        self.assertFalse(result["upstream_pause"])
        self.assertEqual(self.manager.retry_targets(result), set(ids))
        self.assertIn("出口", result["batch"]["items"][0]["operation"]["detail"])

    def test_preflight_route_change_keeps_batch_for_same_device_after_two_reconnections(self):
        ids = [self.add(i, "quota_allowed") for i in range(2)]
        routes = {host: "DIRECT" for host in ca.client_network.PREVIEW_ORIGINS}
        preview = {"generation": 1, "routes": routes}
        def device(pairing, fingerprint, changes):
            bridge = mock.Mock(id=pairing, label="same label", secret="fixture-secret",
                               recovery_device_fingerprint=fingerprint)
            bridge.server.server_port = 9
            bridge.observe.side_effect = lambda *args, **kwargs: {
                "routes": routes, "generation": 2 if changes and bridge.observe.call_count > 1 else 1}
            return ca.client_network.ConfirmedRoute(bridge, preview)
        original = device("first", "a" * 64, True)
        batch_id = self.manager.start_batch(None, ids, network_route=original)["batch"]["id"]
        result = self.wait()
        self.assertFalse(result["upstream_pause"])
        self.assertEqual([self.calls(pid, "account/rateLimits/read") for pid in ids], [0, 0])
        self.assertEqual([self.calls(pid) for pid in ids], [0, 0])
        self.assertTrue(all(item["operation"]["message_status"] == "not_sent" for item in result["batch"]["items"]))
        # A legacy manifest retains the old ephemeral ID but the original operations attest its stable identity.
        batch = self.manager.read_batch()
        del batch["network_device"]["recovery_device_fingerprint"]
        ca.write_record(self.manager.root / "batch.json", batch)
        with self.assertRaises(ca.ActionError):
            self.manager.retry_batch(batch_id, network_route=device("other", "b" * 64, False), confirmed_ids=set(ids))
        self.manager.retry_batch(batch_id, network_route=device("second", "a" * 64, True), confirmed_ids=set(ids))
        result = self.wait()
        self.assertFalse(result["upstream_pause"])
        self.assertEqual(self.manager.read_batch()["network_device"]["recovery_device_fingerprint"], "a" * 64)
        self.assertEqual([self.calls(pid, "account/rateLimits/read") for pid in ids], [0, 0])
        self.manager.retry_batch(batch_id, network_route=device("third", "a" * 64, False), confirmed_ids=set(ids))
        result = self.wait()
        self.assertEqual([self.calls(pid) for pid in ids], [1, 1])
        self.assertEqual(result["batch"]["id"], batch_id)
        self.assertEqual([item["profile_id"] for item in result["batch"]["items"]], ids)

    def test_continue_one_unsent_member_after_explicit_quota_permission(self):
        ids = [self.add(i, "quota_denied" if i == 4 else "quota_allowed") for i in range(9)]
        limited = ids[4]
        batch = self.manager.start_batch(None, ids)["batch"]["id"]
        self.wait()
        first = self.manager.stored_receipts()
        self.assertEqual(first["items"][4]["message"], "not_sent")
        self.assertTrue(first["items"][4]["quota_limited"])
        for condition in ("quota_denied", "success", "quota_allowed"):
            self.scenarios[limited] = condition
            self.manager.start(limited, refresh_only=True)
            view = self.wait()
            self.assertEqual(view["batch"]["id"], batch)
            self.assertEqual([self.calls(pid) for pid in ids], [1, 1, 1, 1, 0, 1, 1, 1, 1])
            self.assertEqual(self.manager.retry_targets(view), {limited})
            self.assertEqual(self.manager.stored_receipts()["items"][4]["quota_limited"],
                             condition != "quota_allowed")
        self.manager.retry_batch(batch, confirmed_ids={limited})
        self.wait()
        final = self.manager.stored_receipts()
        self.assertEqual(final["batch"], first["batch"])
        self.assertEqual([i for i, (x, y) in enumerate(zip(first["items"], final["items"])) if x != y], [4])
        self.assertEqual([self.calls(pid) for pid in ids], [1] * 9)
        self.assertEqual([r["stage"] for r in final["items"]], ["succeeded"] * 9)

    def test_disabled_account_blocks_all_manager_modes_but_not_peer(self):
        disabled, good = self.add(1), self.add(2)
        self.manager.set_disabled(disabled, True, None)
        for options in ({}, {"refresh_only": True}, {"login_only": True}):
            self.manager.start(disabled, **options)
            self.wait()
        self.manager.start_refresh_batch([disabled, good])
        result = self.wait()
        self.assertEqual(self.calls(disabled, "initialize"), 0)
        self.assertEqual(self.calls(good, "account/rateLimits/read"), 1)
        self.assertIsNone(result["upstream_pause"])
        self.assertTrue(next(a for a in result["accounts"] if a["id"] == disabled)["disabled"])

    def test_quota_only_hold_remains_queryable_and_batch_survives_single_refresh(self):
        first, second = self.add(1, "quota_denied"), self.add(2)
        self.manager.start_refresh_batch([first, second])
        result = self.wait()
        account = next(a for a in result["accounts"] if a["id"] == first)
        self.assertIn("quota", account["restrictions"])
        self.assertTrue(account["quota_query_allowed"])
        batch = result["quota_batch"]
        self.manager.start(first, refresh_only=True)
        self.wait()
        self.assertEqual(self.manager.list()["quota_batch"], batch)

    def test_explicit_account_refusal_does_not_stop_independent_accounts(self):
        denied, good = self.add(1, "unauthorized"), self.add(2)
        self.manager.start_batch(None, [denied, good])
        data = self.wait()
        self.assertEqual(self.calls(good), 1)
        self.assertIsNone(data["upstream_pause"])
        self.assertIn("authentication", next(a for a in data["accounts"] if a["id"] == denied)["restrictions"])

    def test_explicit_login_rate_limit_pauses_other_saved_accounts(self):
        for scenario in ("login_start_rate_limit", "login_poll_rate_limit"):
            with self.subTest(scenario=scenario):
                pending = self.add(scenario, scenario, signed_in=False)
                good = self.add(scenario + "-saved")
                self.manager.start(pending, login_only=True)
                data = self.wait()
                result = next(a for a in data["accounts"] if a["id"] == pending)
                self.assertEqual(self.calls(pending, "account/login/start"), 1)
                self.assertEqual(self.calls(pending), 0)
                self.assertIsNotNone(data["upstream_pause"])
                self.manager.start(good)
                self.wait()
                self.assertEqual(self.calls(good, "initialize"), 0)
                self.manager.resume(pending, result["operation"]["id"], data["upstream_pause"]["id"])
                self.scenarios[pending] = "success"
                self.manager.start(pending, login_only=True)
                self.wait()
                self.assertEqual(self.calls(pending), 0)
                self.manager.start(good)
                self.wait()
                self.assertEqual(self.calls(good), 1)

    def test_cancel_queued_account_never_starts_peer_and_unknown_stops_successor(self):
        active = self.add(1, "wait_completion")
        queued = self.add(2)
        successor = self.add(3)
        self.manager.start_batch(None)
        self.wait(lambda data: next(a for a in data["accounts"] if a["id"] == active)["operation"]["stage"] == "sending")
        self.manager.cancel(queued)
        self.wait(lambda data: next(a for a in data["accounts"] if a["id"] == queued)["operation"]["stage"] == "cancelled")
        self.assertEqual(self.calls(queued, "initialize"), 0)
        self.manager.cancel(active)
        data = self.wait()
        self.assertEqual(self.calls(active), 1)
        self.assertEqual(self.calls(successor, "initialize"), 0)
        self.assertIsNotNone(data["upstream_pause"])

    def test_retry_only_definitely_unsent_accounts_after_separate_login(self):
        good = self.add(1)
        pending = self.add(2, signed_in=False)
        batch_id = self.manager.start_batch(None)["batch"]["id"]
        self.wait()
        self.assertEqual(self.calls(good), 1)
        self.assertEqual(self.calls(pending), 0)
        self.manager.start(pending, login_only=True)
        self.wait()
        self.assertEqual(self.calls(pending), 0)
        self.manager.retry_batch(batch_id)
        self.wait()
        self.assertEqual(self.calls(good), 1)
        self.assertEqual(self.calls(pending), 1)

    def test_restart_reads_results_without_dispatch(self):
        pid = self.add(1, "disconnect")
        batch_id = self.manager.start_batch(None)["batch"]["id"]
        self.wait()
        other = ca.Manager(self.manager.root)
        self.addCleanup(other.close)
        self.assertEqual(other.list()["batch"]["items"][0]["operation"]["message_status"], "unknown")
        other.start_batch(None)
        other.retry_batch(batch_id)
        self.assertEqual(self.calls(pid), 1)
        self.assertFalse(other.jobs)

    def test_restart_marks_waiting_authorizations_interrupted_without_replay(self):
        for index, stage in enumerate(("login_queued", "login")):
            pid = self.add(index)
            directory = self.manager.directory(pid)
            record = self.manager.read(directory)
            record["operation"] = {"stage": stage, "message_status": "not_sent"}
            self.manager.save(directory, record)
        other = ca.Manager(self.manager.root)
        self.addCleanup(other.close)
        for account in other.list()["accounts"]:
            self.assertEqual(account["operation"]["stage"], "interrupted")
            self.assertFalse(account["busy"])
            self.assertNotIn("user_code", account["operation"])
            self.assertEqual(self.calls(account["id"], "account/login/start"), 0)

    def test_concurrent_managers_create_one_batch(self):
        ids = [self.add(i) for i in range(2)]
        other = ca.Manager(self.manager.root)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)
        def start(manager):
            barrier.wait(timeout=3)
            try:
                return manager.start_batch(None)["batch"]["id"]
            except ca.ActionError as error:
                self.assertEqual(error.status, 409)
                return None
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(start, [self.manager, other]))
        self.wait()
        batch_id = self.manager.list()["batch"]["id"]
        self.assertEqual({r for r in results if r}, {batch_id})
        for pid in ids:
            self.assertEqual(self.calls(pid), 1)

    def test_repeated_preparation_failure_preserves_published_results(self):
        ids = [self.add(i) for i in range(3)]
        batch_id = self.manager.start_batch(None)["batch"]["id"]
        self.wait()
        original = self.manager.save
        for attempt in range(2):
            writes = []
            def fail(directory, record):
                writes.append(record["id"])
                if len(writes) == 2:
                    raise OSError("fixture interrupted preparation")
                original(directory, record)
            with mock.patch.object(self.manager, "save", side_effect=fail):
                with self.assertRaises(OSError):
                    self.manager.start_batch(batch_id)
            data = self.manager.list()
            self.assertEqual(data["batch"]["id"], batch_id)
            self.assertEqual([i["operation"]["message_status"] for i in data["batch"]["items"]], ["succeeded"] * 3)
            self.assertFalse(self.manager.jobs)
            for pid in ids:
                self.assertEqual(self.calls(pid), 1)

    def test_published_queue_after_restart_requires_explicit_retry(self):
        ids = [self.add(i) for i in range(2)]
        # Model a process ending after manifest publication but before dispatch.
        with mock.patch.object(self.manager, "launch", side_effect=lambda prepared: prepared[-1].close()):
            batch_id = self.manager.start_batch(None)["batch"]["id"]
        data = self.manager.list()
        self.assertEqual([i["operation"]["stage"] for i in data["batch"]["items"]], ["interrupted"] * 2)
        for pid in ids:
            self.assertEqual(self.calls(pid), 0)
        self.manager.retry_batch(batch_id)
        self.wait()
        for pid in ids:
            self.assertEqual(self.calls(pid), 1)

    def test_new_accounts_join_next_round_not_existing_manifest(self):
        first = self.add(1)
        batch_id = self.manager.start_batch(None)["batch"]["id"]
        self.wait()
        second = self.add(2)
        self.manager.retry_batch(batch_id)
        self.assertEqual(len(self.manager.list()["batch"]["items"]), 1)
        self.assertEqual(self.calls(second), 0)
        self.manager.start_batch(batch_id)
        self.wait()
        self.assertEqual(self.calls(first), 2)
        self.assertEqual(self.calls(second), 1)

    def test_observer_rereads_after_worker_releases_lock(self):
        pid = self.add(1)
        directory = self.manager.directory(pid)
        record = self.manager.read(directory)
        record["operation"] = {"stage": "sending", "message_status": "unknown"}
        self.manager.save(directory, record)
        original = ca.lock_file
        @contextmanager
        def worker_finishes(path):
            record["operation"].update(stage="succeeded", message_status="succeeded")
            self.manager.save(directory, record)
            with original(path) as handle:
                yield handle
        with mock.patch.object(ca, "lock_file", side_effect=worker_finishes):
            observed = self.manager.view(directory)
        self.assertEqual(observed["operation"]["message_status"], "succeeded")
        self.assertEqual(self.manager.read(directory)["operation"]["stage"], "succeeded")


if __name__ == "__main__":
    unittest.main()
