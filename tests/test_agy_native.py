"""A read of an OS login must not grant authority over that identity."""
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_monitor import client_registry as registry
from agent_monitor.accounts import agy_native as native, agy_terminal, client_accounts, client_runtime
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.network import client_network
from agent_monitor.snapshots import client_quota
from tests.test_agy_terminal import payload
from tests.test_client_accounts import Connection


class NativeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.store = Store(self.folder / "state", registry.CLIENTS["agy"], "worker")
        self.binary = self.folder / "agy"
        self.binary.write_bytes(b"fixture")
        self.conn = Connection()
        self.manager = client_accounts.Manager(self.store.root)
        self.addCleanup(self.manager.close)
        self.at = datetime.now(timezone.utc) - timedelta(days=2)
        self.calls = []
        for ctx in (patch.dict(os.environ, HOME=str(self.folder)),
                    patch.object(registry.Client, "executable", return_value=self.binary),
                    patch.object(client_runtime.client_process, "guard_available", return_value=True),
                    patch.object(client_quota.hub_config, "local_machine", return_value=self.store.owner),
                    patch.object(client_network.hub, "browser_route", return_value=self.conn),
                    patch.object(client_accounts.account_egress, "preview", return_value={"targets": []}),
                    patch.object(client_runtime.Runtime, "representatives", return_value={"origin": "probe"}),
                    patch.object(native, "supported", return_value=True),
                    patch.object(native, "query", side_effect=self.reply)):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.store.client.native_home().mkdir(parents=True)
        self.terminal()
        self.expected = "developer@example.com"

    def terminal(self, email="developer@example.com", seconds=0):
        reading = agy_terminal.parse(payload(email), self.at + timedelta(seconds=seconds))
        self.assertTrue(agy_terminal.save(self.store, reading))

    def reply(self, binary, home, expected, route, cancel, dispatch):
        dispatch()
        self.calls.append(expected)
        reading = agy_terminal.parse(payload(self.expected), self.at + timedelta(days=1))
        return native.result(expected, reading, {self.expected}, True)

    def row(self):
        return self.store.read()["profiles"]["native"]

    def call(self, endpoint, action="quota", **kwargs):
        return self.manager.action(endpoint, {"agent_id": "agy", "action": action,
                                    "profile_ids": ["native"], **kwargs}, self.store.owner)

    def start(self, action="quota"):
        data = dict(allow_shared_read=True)
        preview = self.call("egress-preview", action, **data)
        self.assertEqual(preview["shared_login"], self.expected)
        self.call("start", action, confirmation=preview["confirmation"], **data)
        with self.manager._guard:
            jobs = list(self.manager._jobs.values())
        for job in jobs:
            job["thread"].join(timeout=2)
            self.assertFalse(job["thread"].is_alive())

    def tick(self, interval=3600, *, elapsed=None):
        # Advance the observation clock for due work, even if global
        # collection is configured much more frequently.
        delta = (3610 if interval == 0 else 0) if elapsed is None else elapsed

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(seconds=delta)
        with patch.object(client_accounts, "datetime", Clock):
            self.manager.scheduled(self.store.owner, interval, route_factory=lambda *args: self.conn)

    def test_shared_read_never_follows_a_shorter_global_interval(self):
        self.start()
        self.start("auto")
        self.tick(600, elapsed=1200)
        self.assertEqual(self.calls, [self.expected])
        self.tick(600, elapsed=3610)
        self.assertEqual(self.calls, [self.expected, self.expected])

    def test_manual_before_auto_distinct_consent_and_restore_does_not_confer_authority(self):
        for args in ({}, {"allow_shared_read": 1}, {"allow_shared_read": "true"}):
            with self.assertRaises(ActionError):
                self.call("egress-preview", **args)
        with self.assertRaises(ActionError):
            self.call("egress-preview", "auto", allow_shared_read=True)
        self.start()
        self.assertFalse(self.row()["bound"])
        self.assertIsNone(self.row().get("identity"))
        self.assertFalse(self.row()["automatic"])
        self.assertEqual(self.row()["quota"]["source"], native.SOURCE)
        self.tick()
        self.assertEqual(len(self.calls), 1)
        for action in ("send", "login"):
            with self.assertRaises(ActionError):
                self.call("egress-preview", action)
        self.start("auto")
        self.tick()
        self.assertEqual(len(self.calls), 1)
        self.tick(0)
        self.assertEqual(self.calls, [self.expected, self.expected])
        self.manager.action("automatic-off", {"agent_id": "agy", "profile_id": "native"}, "worker")
        self.tick(0)
        self.assertFalse(self.row()["automatic"])
        self.assertTrue(self.row()["quota_historical"])
        self.assertEqual(len(self.calls), 2)

    def send_trial(self, return_status):
        def official(binary, home, route, cancel, dispatch, *, expected, guard, message):
            if expected != self.expected or not guard() or message != "Reply with OK.":
                raise ValueError()
            dispatch()
            return dict(status=return_status, scope="none", session_id="session-one")

        request = dict(action="send", allow_shared_send=True)
        preview = self.call("egress-preview", **request)
        self.assertEqual(preview["shared_login"], self.expected)
        with patch.object(native, "send", side_effect=official) as trial:
            self.call("start", confirmation=preview["confirmation"], **request)
            with self.manager._guard:
                jobs = list(self.manager._jobs.values())
            for job in jobs:
                job["thread"].join(timeout=2)
            trial.assert_called_once()
        return self.row()["last"]["send"]

    def test_trial_needs_own_consent_query_and_exact_current_identity(self):
        with self.assertRaises(ActionError):
            self.call("egress-preview", "send", allow_shared_send=True)
        self.start()
        for extra in ({}, {"allow_shared_read": True}, {"allow_shared_send": True, "batch": True}):
            with self.assertRaises(ActionError):
                self.call("egress-preview", "send", **extra)
        saved = self.send_trial("completed")
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["identity"]["email"], self.expected)
        self.assertIsNone(self.row()["identity"])
        self.assertEqual(self.calls, [self.expected])
        # A loss of the last index update must not cause another send.
        with self.store.edit() as state:
            op = state["profiles"]["native"]["last"]["send"]
            op.update(status="unknown")
            op.pop("session_id")
        with self.store.acquire():
            result = self.store.recover()["profiles"]["native"]["last"]["send"]
        self.assertTrue(result["recovered"])
        self.assertEqual(result["session_id"], "session-one")
        self.terminal("other@example.org", 9)
        with self.assertRaises(ActionError):
            self.call("egress-preview", "send", allow_shared_send=True)

    def test_trial_unknown_visible_without_permitting_retry(self):
        self.start()
        op = self.send_trial("unknown")
        self.assertEqual(op["status"], "unknown")
        self.assertEqual(self.store.snapshot(observed=True)["profiles"]["native"]["last"]["send"], op)
        with self.assertRaises(ActionError):
            self.call("egress-preview", "send", allow_shared_send=True)

    def test_switch_before_commit_never_starts(self):
        receipt = self.call("egress-preview", allow_shared_read=True)["confirmation"]
        self.terminal("b@other.test", 9)
        with self.assertRaises(client_network.NetworkError):
            self.call("start", confirmation=receipt, allow_shared_read=True)
        self.assertFalse(self.calls)

    def test_switch_before_scheduled_read_disarms_even_if_original_user_returns(self):
        self.start()
        self.start("auto")
        self.terminal("b@other.test", 7)
        self.tick(0)
        self.assertFalse(self.row()["automatic"])
        self.assertTrue(self.row()["quota_historical"])
        self.terminal(seconds=9)
        self.tick(0)
        self.assertEqual(len(self.calls), 1)

    def test_change_during_read_keeps_old_result_local_and_on_hub(self):
        self.start()
        self.start("auto")
        prior = self.row()["quota"]
        self.expected = "wrong@example.test"
        self.tick(0)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.row()["automatic"])
        self.assertEqual(self.row()["quota"], prior)
        self.assertTrue(self.row()["quota_historical"])
        self.assertNotIn(self.expected, json.dumps(self.row()))
        limits = client_quota.attach({}, self.store.root)
        incoming = SimpleNamespace(admitted=[SimpleNamespace(host="worker", meta={"rate_limits": limits})],
                                   config=SimpleNamespace())
        row = client_quota.observations(incoming, "hub")[0]["accounts"][0]
        self.assertTrue(row["quota_historical"])
        self.assertEqual(row["quota"], prior)
        self.assertFalse(row["automatic"])
        self.assertIsNone(row["identity"])
        self.manager.action("release", {"agent_id": "agy", "profile_id": "native",
                                        "pause_id": self.row()["hold"]["id"]}, "worker")
        with self.assertRaises(ActionError):
            self.call("egress-preview", allow_shared_read=True)
        self.tick(0)
        self.assertEqual(len(self.calls), 2)
        self.expected = "developer@example.com"
        self.at = datetime.now(timezone.utc)
        self.terminal()
        with self.assertRaises(ActionError):
            self.call("egress-preview", "auto", allow_shared_read=True)
        self.start()
        self.start("auto")
        self.assertTrue(self.row()["automatic"])

    def test_unmodified_native_grant_survives_manual_refresh(self):
        self.start()
        self.start("auto")
        token = self.row()["enrollment"]
        self.start()
        self.assertEqual(self.row()["enrollment"], token)
        self.assertTrue(self.row()["automatic"])
        self.tick(0)
        self.assertEqual(self.calls, [self.expected] * 3)
        self.assertFalse(self.row()["quota_historical"])

    def test_terminal_change_and_return_between_ticks_revoke_immediately(self):
        self.start()
        self.start("auto")
        self.terminal("b@other.test", 90000)
        self.terminal(seconds=91000)
        self.assertFalse(self.row()["automatic"])
        self.tick(0)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("enrollment", self.row())
        self.assertTrue(self.row()["quota_historical"])
        with self.assertRaises(ActionError):
            self.call("egress-preview", "auto", allow_shared_read=True)
        self.start()
        self.start("auto")
        self.assertTrue(self.row()["automatic"])

    def test_change_invalidates_unconfirmed_grant_and_requires_new_manual_read(self):
        self.start()
        token = self.call("egress-preview", "auto", allow_shared_read=True)["confirmation"]
        self.terminal("b@other.test", 90000)
        self.terminal(seconds=90001)
        with self.assertRaises((ActionError, client_network.NetworkError)):
            self.call("start", "auto", allow_shared_read=True, confirmation=token)
        with self.assertRaises(ActionError):
            self.call("egress-preview", "auto", allow_shared_read=True)

    def test_inflight_change_can_revoke_even_with_control_lock_held(self):
        self.start()
        self.start("auto")
        prior = self.row()["quota"]
        def switched(*args):
            response = self.reply(*args)
            reading = agy_terminal.parse(payload("other@example.net"), self.at + timedelta(seconds=90000))
            agy_terminal.save(self.store, reading)
            return response
        with patch.object(native, "query", side_effect=switched):
            self.tick(0)
        self.terminal(seconds=91000)
        self.tick(0)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.row()["automatic"])
        self.assertEqual(self.row()["quota"], prior)
        self.assertTrue(self.row()["quota_historical"])
        self.assertIsNone(self.store.read()["pause"])
        with self.assertRaises(ActionError):
            self.call("egress-preview", "auto", allow_shared_read=True)

    def test_paused_owner_still_records_a_switch_before_release(self):
        self.start()
        self.start("auto")
        with patch.object(native, "query", side_effect=OSError):
            self.tick(0)
        pause = self.store.read()["pause"]["id"]
        for address, seconds in (("other@example.test", 90000), (self.expected, 91000)):
            self.assertFalse(agy_terminal.report(self.store, payload(address), self.at + timedelta(seconds=seconds)))
        self.manager.action("release", {"agent_id": "agy", "pause_id": pause}, "worker")
        self.tick(0)
        self.assertFalse(self.row()["automatic"])
        self.assertEqual(self.calls, [self.expected])

    def test_unsuccessful_renderer_cannot_mask_switch(self):
        self.start()
        self.start("auto")
        raw = payload("other@example.test").encode()
        with (patch.object(registry, "root_path", return_value=self.store.root),
              patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))):
            agy_terminal.receive((self.at + timedelta(seconds=90000)).timestamp(), (sys.executable, "-c",
                                  "import sys;sys.stdin.buffer.read();sys.exit(1)"))
        self.assertIsNone(native.expected(self.store, self.row()))
        self.tick(0)
        self.assertFalse(self.row()["automatic"])

    def test_failed_renderer_does_not_report_an_unsaved_success(self):
        out = io.StringIO()
        with (patch.object(registry, "root_path", return_value=self.store.root),
              patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload().encode()))),
              patch.object(sys, "stdout", out)):
            agy_terminal.receive((self.at + timedelta(seconds=90000)).timestamp(),
                                 (str(self.folder / "missing-renderer"),))
        self.assertEqual(agy_terminal.read(self.store)["observed_at"],
                         (self.at + timedelta(seconds=90000)).isoformat())
        self.assertNotIn("未更新", out.getvalue())
        self.assertIn("状态栏", out.getvalue())

    def test_locked_identity_only_notice_requires_new_terminal_and_manual_read(self):
        self.start()
        self.start("auto")
        with self.store.acquire():
            self.assertFalse(agy_terminal.report(self.store, payload("elsewhere@example.com", quota={}),
                                                 self.at + timedelta(seconds=90000)))
        self.assertIsNone(native.expected(self.store, self.row()))
        self.assertNotIn("elsewhere@", (self.store.folder / "terminal-change.json").read_text())
        self.assertTrue(native.facts(self.store, self.row())[0]["quota_historical"])
        self.terminal(seconds=91000)
        self.tick(0)
        self.assertFalse(self.row()["automatic"])
        self.assertEqual(self.calls, [self.expected])
        with self.assertRaises(ActionError):
            self.call("egress-preview", "auto", allow_shared_read=True)
        self.start()
        self.start("auto")
        self.assertTrue(self.row()["automatic"])

    def test_partial_new_terminal_does_not_overwrite_complete_reading(self):
        self.start()
        sample = agy_terminal.parse(payload(quota={"a": {"remaining_amount": 1},
                                                   "b": {"remaining_amount": None}}),
                                    self.at + timedelta(seconds=90000))
        self.assertTrue(agy_terminal.save(self.store, sample))
        shown, notice = native.presentation(self.store, self.row())
        self.assertEqual(shown, self.row()["quota"])
        self.assertTrue(notice)

    def test_final_incomplete_callback_with_all_connections_preserves_receipt_and_hub_clock(self):
        self.start()
        self.start("auto")
        prior = self.row()["quota"]
        for latest in (None, {"a": {"remaining_fraction": 0}, "b": {"remaining_amount": None}}):
            def stale(binary, home, expected, route, cancel, dispatch):
                dispatch()
                channel = unittest.mock.Mock()
                channel.recv.side_effect = [payload().encode(), payload(quota=latest).encode(), BlockingIOError()]
                emails = set()
                quota = native._receive(channel, emails, None)
                connected = native.proven({"events": [{"target": o, "result": "connected"} for o in native.REQUIRED]})
                return native.result(expected, quota, emails, connected)
            with patch.object(native, "query", side_effect=stale):
                self.tick(0)
            local = self.manager._view_provider(self.store.client, "worker", True)["accounts"][0]
            self.assertEqual(local["last"]["quota"]["status"], "failed")
            limits = client_quota.attach({}, self.store.root)
            incoming = SimpleNamespace(admitted=[SimpleNamespace(host="worker", meta={"rate_limits": limits})],
                                       config=SimpleNamespace())
            peer = client_quota.observations(incoming, "hub")[0]["accounts"][0]
            for row in (local, peer):
                self.assertEqual(row["quota"], prior)
                self.assertEqual(row["native_query_at"], prior["observed_at"])
                self.assertTrue(row["quota_historical"])
                self.assertNotIn("native_epoch", row)
            self.assertTrue(self.row()["automatic"])

    def test_read_only_proxy_change_keeps_previous_reading_and_later_recovers(self):
        self.start()
        self.start("auto")
        prior = self.row()["quota"]
        def interrupted(*args):
            self.reply(*args)
            raise client_accounts.automatic_egress.Skipped("route_changed")
        with patch.object(native, "query", side_effect=interrupted):
            self.tick(0)
        self.assertEqual(self.row()["quota"], prior)
        self.assertTrue(self.row()["quota_historical"])
        self.assertIsNone(self.store.read()["pause"])
        self.tick(0)
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.row()["quota_historical"])

    def test_auto_guard_is_not_always_a_network_change(self):
        self.start()
        self.start("auto")
        for reason, guard, wording in [
            ("unknown", None, "无法确认"),
            ("route_changed", "automatic_admission_expired", "有效期已结束"),
            ("route_changed", "automatic_route_changed", "网络配置变更通知"),
            ("route_changed", "automatic_route_unobserved", "未能核实连接"),
        ]:
            with self.subTest(guard=guard):
                def interrupted(*args):
                    self.reply(*args)
                    raise client_accounts.automatic_egress.Skipped(
                        reason, [{"ip": "private-test", "host": "example.invalid"}], guard_reason=guard)
                with patch.object(native, "query", side_effect=interrupted):
                    self.tick(0)
                op = self.row()["last"]["quota"]
                self.assertIn(wording, op["reason"])
                self.assertIn("未知", op["reason"])
                self.assertNotIn("private-test", str(op))
                self.assertNotIn("example.invalid", str(op))
                self.assertTrue(self.row()["automatic"])
                self.assertTrue(self.row()["quota_historical"])
        self.tick(0)
        self.assertEqual(self.row()["last"]["quota"]["status"], "completed")
        self.assertFalse(self.row()["quota_historical"])

    def test_later_empty_reading_and_mixed_missing_values_fail(self):
        channel = unittest.mock.Mock()
        channel.recv.side_effect = [payload().encode(), payload(quota=None).encode(), BlockingIOError()]
        self.assertIsNone(native._receive(channel, set(), None))
        for missing, expected in [({"remaining_fraction":None}, "failed"), ({"disabled":True}, "completed")]:
            mixed = {"a":{"remaining_fraction":.5}, "b":missing}
            reading = agy_terminal.parse(payload(quota=mixed), self.at)
            self.assertEqual(native.result(self.expected, reading, {self.expected}, True)["status"], expected)

    def test_newer_terminal_reading_is_visible_without_losing_previous_proof(self):
        self.start()
        self.start("auto")
        previous = self.row()["quota"]
        self.terminal(seconds=90001)
        shown, message = native.presentation(self.store, self.row())
        self.assertFalse(message)
        self.assertEqual(shown["source"], agy_terminal.SOURCE)
        self.assertEqual(shown, agy_terminal.read(self.store))
        self.assertEqual(self.row()["quota"], previous)
        self.assertTrue(self.row()["automatic"])
        limits = client_quota.attach({}, self.store.root)
        peer = limits["client_accounts"]["providers"]["agy"][0]
        self.assertEqual(peer["quota"], shown)
        self.assertEqual(peer["native_query_at"], previous["observed_at"])
        self.assertTrue(client_quota._row(peer, self.store.client)["automatic"])
        del peer["native_query_at"]
        self.assertFalse(client_quota._row(peer, self.store.client)["automatic"])


    def test_reject_incomplete_stale_and_mixed_results(self):
        reading = agy_terminal.parse(payload(), self.at)
        for value, emails, route in [(reading, {self.expected}, False), (None, {self.expected}, True),
                                    (reading, {"b@other.test", self.expected}, True), (reading, set(), True)]:
            self.assertNotEqual(native.result(self.expected, value, emails, route)["status"], "completed")
        self.assertFalse(native.proven({"events": [{"target": native.USERINFO, "result": "connected"}]}))
        self.assertTrue(native.proven({"events": [{"target": origin, "result": "connected"}
                                                for origin in native.REQUIRED]}))

    def test_binary_replacement_does_not_retain_enrollment(self):
        self.start()
        self.start("auto")
        self.binary.write_bytes(b"changed fixture")
        self.tick(0)
        self.assertFalse(self.row()["automatic"])
        self.assertEqual(len(self.calls), 1)

    @unittest.skipUnless(os.name == "posix", "uses a controlling terminal")
    def test_reader_drains_the_final_screen_before_reaping_child(self):
        program = ("import sys,os,tty;tty.setraw(0);os.write(1,b'R');"
                   "assert os.read(0,1)==b'\\x03';sys.stdout.buffer.write(b'x'*200000);sys.stdout.flush()")
        first, second = os.openpty()
        with os.fdopen(first, "r+b", buffering=0) as terminal, os.fdopen(second, "rb", buffering=0) as slave:
            child = subprocess.Popen([sys.executable, "-ISB", "-c", program], stdin=slave, stdout=slave, stderr=slave)
            try:
                slave.close()
                self.assertTrue(select.select([terminal], [], [], 4)[0])
                self.assertEqual(terminal.read(1), b"R")
            finally:
                native._stop(child, terminal)
            self.assertEqual(child.returncode, 0)
