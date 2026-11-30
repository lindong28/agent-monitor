"""Local admission and recovery tests; no provider or credentials involved."""
import contextlib
import io
import json
import multiprocessing
from pathlib import Path
import tempfile
import threading
import unittest

from agent_monitor.accounts.upstream_controls import Busy; from agent_monitor.accounts.upstream_controls import Controls; from agent_monitor.accounts.upstream_controls import Paused; from agent_monitor.accounts.upstream_controls import main


def hold(root, ready, finish):
    lease = Controls(root).acquire("codex")
    ready.set()
    finish.wait(5)
    lease.close()


class UpstreamControlsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.controls = Controls(self.root)

    def test_same_provider_serial_different_provider_independent(self):
        lease = self.controls.acquire("codex")
        try:
            with self.assertRaises(Busy):
                Controls(self.root).acquire("codex")
            other = self.controls.acquire("claude")
            other.close()
        finally:
            lease.close()
        self.controls.acquire("codex").close()

    def test_cross_process_lock_owns_whole_operation(self):
        context = multiprocessing.get_context("fork")
        ready, finish = context.Event(), context.Event()
        shared = Controls(self.root / "upstream_controls")
        child = context.Process(target=hold, args=(shared.root, ready, finish))
        child.start()
        try:
            self.assertTrue(ready.wait(3))
            with self.assertRaises(Busy):
                shared.acquire("codex")
        finally:
            finish.set()
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join()
        self.assertEqual(child.exitcode, 0)
        shared.acquire("codex").close()

    def test_pause_survives_new_instance_and_compare_and_swap_resume(self):
        lease = self.controls.acquire("codex")
        lease.pause("operationFailed")
        lease.close()
        restarted = Controls(self.root)
        pause = restarted.read("codex")["pause"]
        with self.assertRaises(Paused):
            restarted.acquire("codex")
        with self.assertRaises(Paused):
            restarted.resume("codex", "stale")
        restarted.resume("codex", pause["id"])
        self.assertEqual(restarted.read("codex")["last_pause"], pause)
        restarted.acquire("codex").close()

    def test_unclosed_and_corrupt_state_fail_closed(self):
        lease = self.controls.acquire("codex")
        lease.close(completed=False)
        with self.assertRaises(Paused):
            self.controls.acquire("codex")
        self.assertEqual(self.controls.read("codex")["pause"]["reason"], "interrupted")
        for payload in ("broken", '{"version": 1, "released_at": "bad"}'):
            with self.subTest(payload=payload):
                (self.root / "codex.json").write_text(payload)
                with self.assertRaises(Paused):
                    self.controls.acquire("codex")
                with self.assertRaises(Paused):
                    self.controls.resume("codex", "unreadable")

    def test_acknowledgements_survive_another_account_and_bind_pause_generation(self):
        import uuid
        sources = [dict(profile_id=str(uuid.uuid4()), operation_id=str(uuid.uuid4()), action="login")
                   for _ in range(2)]
        pauses = []
        for source in sources:
            lease = self.controls.acquire("codex")
            lease.pause("operationFailed", source=source)
            lease.close()
            pause = self.controls.read("codex")["pause"]
            pauses.append(pause)
            self.controls.resume("codex", pause["id"])
        state = Controls(self.root).read("codex")
        for source, pause in zip(sources, pauses):
            receipt = state.get("acknowledgements", {}).get(source["profile_id"])
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt["id"], pause["id"])
            self.assertEqual(receipt["source"], source)
        with self.assertRaises(Paused):
            self.controls.resume("codex", pauses[0]["id"])

    def test_preflight_runs_under_lock_before_probe_and_never_clears_existing_protection(self):
        lease = self.controls.acquire("codex")
        lease.pause("operationFailed")
        lease.close()
        original = self.controls.read("codex")
        calls = []
        def refuse():
            calls.append(True)
            with self.assertRaises(Busy):
                self.controls.acquire("codex")
            self.assertEqual(self.controls.read("codex"), original)
            raise ValueError("fixture local preflight rejection")
        with self.assertRaises(Paused):
            self.controls.acquire("codex", before_start=refuse)
        self.assertEqual(calls, [])
        with self.assertRaises(ValueError):
            self.controls.acquire("codex", probe_pause_id=original["pause"]["id"], before_start=refuse)
        self.assertEqual(calls, [True])
        self.assertEqual(self.controls.read("codex"), original)

    def test_recovery_retains_original_failure_after_a_later_pause(self):
        lease = self.controls.acquire("codex")
        lease.pause("quotaRefreshFailed", failure={"stage": "quota_read", "rpc_code": -32603,
                    "detail": "original transport failure"})
        lease.close()
        original = self.controls.read("codex")["pause"]
        probe = self.controls.acquire("codex", probe_pause_id=original["id"])
        attempt = probe.state["pause"]["probe_attempt"]["id"]
        probe.close()
        self.controls.resume("codex", original["id"])
        self.controls.record_recovery({"ok": True, "request": {"pause_id": original["id"]},
                                       "pause_id": None, "failure": {}}, attempt_id=attempt)
        for detail in ("later failure", "another failure"):
            lease = self.controls.acquire("codex")
            lease.pause("quotaRefreshFailed", failure={"detail": detail})
            lease.close()
            self.controls.resume("codex", self.controls.read("codex")["pause"]["id"])
        saved = Controls(self.root).read("codex")["last_recovery"]
        self.assertEqual(saved["original_pause"]["id"], original["id"])
        self.assertEqual(saved["original_pause"]["failure"]["detail"], "original transport failure")
        self.assertEqual(saved["failure"], {})

    def test_cancelled_admission_and_bounded_wait_do_not_mark_active(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(Busy):
            self.controls.acquire("codex", cancelled=cancelled)
        self.assertNotIn("active", self.controls.read("codex"))
        lease = self.controls.acquire("codex")
        try:
            with self.assertRaises(Busy):
                self.controls.acquire("codex", timeout=.01)
        finally:
            lease.close()

    def test_cli_status_and_resume_are_local_only(self):
        lease = self.controls.acquire("claude")
        lease.pause("quotaRefreshFailed")
        lease.close()
        args = ["--state-root", str(self.root)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["status", "claude", *args]), 0)
        self.assertIn("本机请求已暂停", output.getvalue())
        pause = self.controls.read("claude")["pause"]["id"]
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["resume", "claude", "--pause-id", pause, *args]), 0)
        self.assertIn("未发出任何上游请求", output.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["resume", "claude", "--pause-id", pause, *args]), 1)
        self.assertNotIn("active", self.controls.read("claude"))

    def test_paused_probe_is_durable_once_only_and_excludes_other_callers(self):
        for completed in (True, False):
            with self.subTest(completed=completed):
                root = self.root / str(completed)
                controls = Controls(root)
                lease = controls.acquire("codex")
                lease.pause("quotaRefreshFailed")
                lease.close()
                pause_id = controls.read("codex")["pause"]["id"]
                with self.assertRaises(Paused):
                    controls.acquire("codex", probe_pause_id="stale")
                probe = controls.acquire("codex", probe_pause_id=pause_id)
                self.assertIn("probe_attempt", Controls(root).read("codex")["pause"])
                with self.assertRaises(Busy):
                    Controls(root).acquire("codex")
                probe.close(completed=completed)
                for options in ({}, {"probe_pause_id": pause_id}):
                    with self.assertRaises(Paused):
                        Controls(root).acquire("codex", **options)

    def test_failed_probe_retains_original_pause_and_consumed_attempt(self):
        lease = self.controls.acquire("codex")
        lease.pause("original")
        lease.close()
        original = self.controls.read("codex")["pause"]["id"]
        probe = self.controls.acquire("codex", probe_pause_id=original)
        probe.pause("quotaRefreshFailed", failure={"stage": "quota_read", "kind": "timeout"})
        probe.close()
        state = self.controls.read("codex")
        self.assertEqual(state["last_pause"]["id"], original)
        self.assertIn("probe_attempt", state["last_pause"])
        self.assertNotEqual(state["pause"]["id"], original)
        with self.assertRaises(Paused):
            self.controls.resume("codex", original)

    def test_probe_requires_readable_existing_pause(self):
        with self.assertRaises(Paused):
            self.controls.acquire("codex", probe_pause_id="missing")
        (self.root / "codex.json").write_text("broken")
        with self.assertRaises(Paused):
            self.controls.acquire("codex", probe_pause_id="unreadable")

    def test_pre_control_failed_operation_survives_new_round(self):
        from agent_monitor.accounts import codex_accounts as ca
        manager = ca.Manager(self.root / "profiles")
        self.addCleanup(manager.close)
        account = manager.add("legacy@example.test", "legacy-workspace")
        directory = manager.directory(account["id"])
        record = manager.read(directory)
        original = {"id": "original", "stage": "failed", "message_status": "failed",
                    "failure": {"category": "unauthorized", "http_status": 401},
                    "detail": "original refusal", "refresh_only": False}
        record["operation"] = original
        record["restrictions"] = {"authentication": {"category": "unauthorized"}}
        manager.save(directory, record)
        prepared = manager.prepare(account["id"])
        try:
            self.assertEqual(prepared[1]["last_failure"], original)
            self.assertEqual(prepared[1]["operation"]["message_status"], "not_sent")
        finally:
            prepared[3].close()

    def test_cancel_before_turn_preserves_original_paused_operation(self):
        from agent_monitor.accounts import codex_accounts as ca
        class CancelPeer:
            def initialize(self):
                raise ca.Cancelled("fixture cancelled during initialization")

            def close(self):
                pass

        manager = ca.Manager(self.root / "profiles", rpc_factory=lambda *args: CancelPeer())
        self.addCleanup(manager.close)
        account = manager.add("cancel@example.test", "cancel-workspace")
        directory = manager.directory(account["id"])
        from tests.test_codex_accounts import seed_auth
        seed_auth(manager, account)
        prepared = manager.prepare(account["id"], refresh_only=True)
        operation_id = prepared[1]["operation"]["id"]
        manager.run(*prepared)
        record = manager.read(directory)
        self.assertEqual(record["last_failure"]["id"], operation_id)
        self.assertEqual(record["last_failure"]["stage"], "cancelled")
        self.assertEqual(record["last_failure"]["message_status"], "not_sent")
        replacement = manager.prepare(account["id"], refresh_only=True)
        try:
            self.assertEqual(replacement[1]["last_failure"]["id"], operation_id)
        finally:
            replacement[3].close()


if __name__ == "__main__":
    unittest.main()
