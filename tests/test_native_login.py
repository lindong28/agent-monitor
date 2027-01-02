"""Real local manager and original-account pins, synthetic provider replies."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_native, agy_terminal, client_accounts, client_policy, client_process
from agent_monitor.accounts import grok_client, grok_metrics, grok_observe, native_login
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.network import client_network
from tests.test_agy_terminal import payload
from tests.test_client_accounts import Connection


class ChallengeTests(unittest.TestCase):
    def test_exact_client_return_and_scope_in_a_complete_line(self):
        required = dict(native_login._GOOGLE_FIELDS, state="a" * 22, client_id="fixture",
                        code_challenge="B" * 43, redirect_uri="http://localhost:53123/auth/callback")
        url = "https://accounts.google.com/o/oauth2/auth?" + urlencode(required)
        with patch.object(native_login, "_GOOGLE_CLIENT", hashlib.sha256(b"fixture").hexdigest()):
            self.assertEqual(native_login.google_challenge("  " + url + "\n"), {"url": url})
            for other in (url, url.replace("fixture", "other") + "\n", url + "&scope=full\n",
                          url.replace("localhost", "other") + "\n", url.replace("google.com", "google.com.evil") + "\n",
                          url.replace("S256", "plain") + "\n", url.replace("flexible-api", "extra") + "\n",
                          url + "#token\n", url + "\n" + url + "\n", url.replace("53123", "123") + "\n"):
                with self.subTest(url=other):
                    self.assertIsNone(native_login.google_challenge(other))

    def test_no_challenge_from_incomplete_stdout_line(self):
        for channel in ("stdout", "stderr"):
            child = Mock(stdout=bytearray(), stderr=bytearray())
            child.streams.get_map.side_effect = [True, True, False]
            child.process.poll.return_value = 0
            chunks = iter((b"https://auth.x.ai/device\nABCD", b"-EFGH\n"))
            child.pump.side_effect = lambda: getattr(child, channel).extend(next(chunks))
            adapter = Mock(challenge=grok_client.device_challenge)
            received = []
            client_process.Child.read(child, adapter, received.append)
            self.assertEqual(received, [{"url": "https://auth.x.ai/device", "code": "ABCD-EFGH"}])

    def test_only_device_verification(self):
        base = "https://accounts.x.ai/oauth2/device?user_code=ABCD-EFGH"
        text = base + "\nABCD-EFGH\n"
        self.assertEqual(grok_client.device_challenge(text), dict(url=base, code="ABCD-EFGH"))
        for other in (text[:-1], text.replace("user_code=", "code="), text.replace("ABCD", "AAAA", 1),
                      text.replace("accounts.x.ai", "accounts.x.ai.example"), text + "WXYZ-1234\n"):
            self.assertIsNone(grok_client.device_challenge(other))


class LoginTests(unittest.TestCase):
    mail = "first@example.org"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.binary = self.home / "client"
        self.binary.touch()
        self.manager = client_accounts.Manager(self.home / "state", spacing=0)
        self.addCleanup(self.manager.close)
        self.owner = "mac"
        self.conn = Connection()
        for ctx in (patch.dict(os.environ, {"HOME": str(self.home)}, clear=True),
                    patch.object(registry.Client, "executable", return_value=self.binary),
                    patch.object(hub_config, "local_machine", return_value=self.owner),
                    patch.object(client_policy, "mapping", return_value={"service": "probe"}),
                    patch.object(client_network.hub, "browser_route", return_value=self.conn),
                    patch.object(client_accounts.account_egress, "preview", return_value={"targets": []}),
                    patch.object(native_login, "supported", return_value=True)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def prepare(self, agent):
        self.agent = agent
        self.store = Store(self.manager.root, registry.CLIENTS[agent], self.owner)
        home = self.store.client.native_home()
        home.mkdir(mode=0o700, parents=True)
        with self.store.edit() as state:
            row = state["profiles"]["native"]
            row.update(name="Display only", restore_source=["mac", "native"],
                       native_reconnect_after="2026-04-09T00:00:00+00:00")
            if agent == "grok":
                (home / "config.toml").touch(mode=0o600)
                row.update(restored_grok=dict(account_id="person", workspace="org", email=self.mail))
            else:
                row.update(restored_email=self.mail)

    def api(self, endpoint, **extra):
        return self.manager.action(endpoint, dict(agent_id=self.agent, action="login",
                                   profile_ids=["native"], **extra), self.owner)

    @staticmethod
    def authorize(runtime, home, route, cancel, challenge, dispatch, guard):
        assert guard()
        dispatch()
        challenge({"url": "https://accounts.google.com/fake?state=never-save"})
        if runtime.client.id == "grok":
            (home / "auth.json").touch(mode=0o600)
        return True

    def run_login(self, agent, *, wrong=False):
        self.prepare(agent)
        with self.assertRaises(ActionError):
            self.api("egress-preview", allow_shared_read=True)
        with self.assertRaises(ActionError):
            self.api("egress-preview")
        preview = self.api("egress-preview", allow_shared_login=True)
        actual = "different@example.org" if wrong else self.mail
        now = datetime.now(timezone.utc)
        if agent == "agy":
            reader = agy_native
            reply = dict(agy_terminal.parse(payload(actual), now), source=reader.SOURCE)
        else:
            reader = grok_observe
            who = dict(account_id="person", workspace="org", email=actual,
                       observed_at=now.isoformat(), source=grok_metrics.LOGIN)
            reply = dict(observed_identity=who, observed_at=who["observed_at"], source=reader.SOURCE,
                         windows=[dict(label="每周套餐额度", remaining=50, unit="percent",
                                       reset_at=(now + timedelta(days=1)).isoformat())])
        with patch.object(native_login, "_authorize", side_effect=self.authorize) as start, patch.object(
                reader, "query", return_value=dict(status="completed", native_quota=reply)) as query:
            self.api("start", confirmation=preview["confirmation"], allow_shared_login=True)
            with self.manager._guard:
                jobs = list(self.manager._jobs.values())
            for job in jobs:
                job["thread"].join(2)
                self.assertFalse(job["thread"].is_alive())
            start.assert_called_once()
            query.assert_called_once()
        row = self.store.read()["profiles"]["native"]
        self.assertFalse(row.get("bound"))
        self.assertFalse(row.get("automatic"))
        self.assertNotIn("never-save", json.dumps(row))
        op = row["last"]["login"]
        if wrong:
            self.assertEqual(op["status"], "unknown")
            self.assertTrue(row["hold"])
            self.assertNotIn(actual, json.dumps(row))
            self.assertFalse(row.get("quota") or row.get("native_plan"))
        else:
            self.assertEqual(op["status"], "completed", op)
            self.assertEqual(op["identity"]["email"], self.mail)
            self.assertEqual(reader.expected(self.store, row), preview["shared_login"])
            self.assertTrue(reader.current(self.store, row))
            self.assertTrue(client_policy.native_confirmed(row))
            self.assertFalse(row["quota_historical"])

    def test_recent_native_login_counts_for_quota_interval_only_if_confirmed(self):
        now = datetime.now(timezone.utc)
        login = dict(status="completed", identity={"email": self.mail},
                     updated_at=(now - timedelta(seconds=10)).isoformat())
        row = dict(last=dict(login=login))
        self.assertEqual(client_accounts._quota_age(row, True, now), 10)
        self.assertEqual(client_accounts._quota_age(row, False, now), float("inf"))
        row["last"]["quota"] = dict(updated_at=(now - timedelta(hours=2)).isoformat())
        self.assertEqual(client_accounts._quota_age(row, True, now), 10)
        login["status"] = "unknown"
        self.assertEqual(client_accounts._quota_age(row, True, now), 7200)
        login["status"] = "completed"
        row["last"]["quota"]["updated_at"] = now.isoformat()
        self.assertEqual(client_accounts._quota_age(row, True, now), 0)

    def test_grok_same_team_after_missing_auth(self):
        self.run_login("grok")

    def test_agy_login_and_followup_use_the_same_native_root(self):
        self.prepare("agy")
        rt = Mock(binary=self.binary)
        rt.client.id = "agy"
        home = self.store.client.native_home()
        route = Mock(endpoint="http://agent-monitor:fixture@127.0.0.1:12345")
        with patch.object(client_process, "guard_available", return_value=True), patch.object(
                client_process, "supervised") as start:
            start.return_value.__enter__.return_value.read.return_value = (1, None)
            self.assertFalse(native_login._authorize(rt, home, route, Mock(is_set=lambda: False),
                                                    Mock(), Mock(), lambda: True))
            cmd, cwd, env = start.call_args.args[:3]
            self.assertEqual(Path(env["HOME"]), self.home)
            self.assertNotEqual(cwd, self.home)
            self.assertEqual(cmd[-1], "login")
            self.assertNotIn(str(home / "brain"), cmd[2])
            self.assertNotIn(str(home / "conversations"), cmd[2])
            self.assertIn(str(home / "installation_id"), cmd[2])
            self.assertIn("com.apple.SecurityAgent", cmd[2])

    def test_agy_original_after_missing_terminal(self):
        self.run_login("agy")

    def test_grok_mismatch(self):
        self.run_login("grok", wrong=True)

    def test_agy_mismatch(self):
        self.run_login("agy", wrong=True)

    def test_changed_login_after_preview_never_starts(self):
        self.prepare("grok")
        with patch.object(native_login, "_authorize") as start:
            preview = self.api("egress-preview", allow_shared_login=True)
            (self.store.client.native_home() / "auth.json").touch(mode=0o600)
            with self.assertRaises(client_network.NetworkError):
                self.api("start", confirmation=preview["confirmation"], allow_shared_login=True)
            start.assert_not_called()
