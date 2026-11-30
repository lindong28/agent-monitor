"""Persistent account/installation authorization, separate from per-task and exit confirmation."""
import copy
import os
import subprocess
import sys
import time
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from agent_monitor.accounts import browser_permit
from agent_monitor.accounts.upstream_controls import Controls, Paused
from agent_monitor.network import browser_callback_transport, client_connector, client_network
from agent_monitor.runtime import connector_service


class LimitedBrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.controls = Controls(self.state / "upstream_controls")
        self.pid = str(uuid.uuid4())
        directory = self.state / "codex-accounts" / self.pid
        directory.mkdir(parents=True)
        (directory / "profile.json").write_text(json.dumps({"id": self.pid, "account_id": "workspace", "email": "a@example.test"}))
        self.fingerprint = "a" * 64

    def test_revoke_invalidates_pending_phase_across_reenrollment(self):
        def grant():
            return browser_permit.settings(self.controls).read("codex").get("devices", {}).get(self.pid)
        self.assertIsNone(grant())
        browser_permit.configure(self.controls, self.pid, self.fingerprint)
        permit = {"review": {"id": self.pid}, "grant_id": grant()["id"]}
        browser_permit.configure(self.controls, self.pid, self.fingerprint)
        with browser_permit.dispatch(self.controls, permit):
            self.assertEqual(grant()["fingerprint"], self.fingerprint)
        browser_permit.configure(self.controls, self.pid, None)
        for enabled in (False, True):
            if enabled:
                browser_permit.configure(self.controls, self.pid, self.fingerprint)
            with self.subTest(enabled=enabled), self.assertRaises(Paused), browser_permit.dispatch(self.controls, permit):
                self.fail("revoked authorization reached the next provider phase")
        self.assertNotIn("pause", self.controls.read("codex"))

    def test_exit_matches_observed_fields_not_timestamps(self):
        routes = dict.fromkeys(client_network.PREVIEW_ORIGINS, "fixture-policy")
        targets = [{"host": url.split("//")[1], "ip": "192.0.2.1", "country_code": "SG"} for url in routes]
        old = {"checked_host": "Mac", "routes": routes, "targets": targets}
        fresh = {**old, "targets": [dict(item, observed_at="later") for item in reversed(targets)]}
        self.assertEqual(browser_permit.egress(fresh), browser_permit.egress(old))
        for field, value in (("ip", "192.0.2.2"), ("country_code", "US"), ("error", "unavailable")):
            changed = copy.deepcopy(fresh)
            changed["targets"][0][field] = value
            self.assertNotEqual(browser_permit.egress(changed), browser_permit.egress(old))

    def test_lan_registration_and_subsequent_control_use_only_verified_ssh(self):
        server = "http://registered.invalid:39001"
        path = self.state / "connector.json"
        self.assertIsNone(connector_service.recovery_device_key(server, path))
        key = connector_service.recovery_device_key(server, path, create=True)
        self.assertNotEqual(key, connector_service.recovery_device_key("https://different.invalid", path))
        self.assertEqual((self.state / "browser-recovery-device.key").stat().st_mode & 0o777, 0o600)
        registration = {"id": "registered-route", "control": "fixture-control", "connection": {}}
        for available in (True, False):
            with (self.subTest(available=available), mock.patch.object(browser_callback_transport, "configured_ssh_target", return_value="fixture-ssh"),
                  mock.patch.object(browser_callback_transport, "HubForward") as transport,
                  mock.patch("agent_monitor.network.network_policy.session") as ordinary):
                if available:
                    transport.return_value.request.side_effect = [registration, {}]
                else:
                    transport.side_effect = OSError("unavailable")
                    ordinary.return_value.__enter__.return_value.post.return_value.status_code = 200
                    ordinary.return_value.__enter__.return_value.post.return_value.json.return_value = registration
                connector = client_connector.Connector(server, "Mac", "http://agent-monitor:fixture@127.0.0.1:1", pair_port=0, state_file=path)
                try:
                    if available:
                        self.assertEqual(transport.return_value.request.call_args.args[1]["recovery_device_key"], key)
                        connector.request("next")
                        self.assertEqual(transport.return_value.request.call_args.args[2]["Authorization"], "Bearer fixture-control")
                        ordinary.assert_not_called()
                    else:
                        body = ordinary.return_value.__enter__.return_value.post.call_args.kwargs["json"]
                        self.assertNotIn("recovery_device_key", body)
                finally:
                    connector.pair_server.server_close()
                    if connector.hub_forward:
                        connector.hub_forward.close()

    def test_killed_connector_releases_its_private_ssh_forward(self):
        fixture = self.state / "ssh_peer.py"
        fixture.write_text("import os,socket,sys,time\n"
            "path=sys.argv[sys.argv.index('-L')+1].split(':')[0]\n"
            "s=socket.socket(socket.AF_UNIX); s.bind(path); s.listen()\n"
            "open(path+'.pid','w').write(str(os.getpid()))\n"
            "time.sleep(20)\n")
        # No files from the real connector or the real system SSH command.
        owner = subprocess.Popen([sys.executable, "-c",
            "import sys,time; from agent_monitor.network import browser_callback_transport as t; "
            "t._ssh_command=lambda: [sys.executable,sys.argv[1]]; f=t.HubForward('fixture',1234); "
            "print(f.path,flush=True); time.sleep(20)", str(fixture)], stdout=subprocess.PIPE, text=True)
        try:
            import select
            self.assertTrue(select.select([owner.stdout], [], [], 12)[0], "private forward never started")
            path = Path(owner.stdout.readline().strip())
            self.assertTrue(path.is_socket())
            pid = int(Path(str(path)+".pid").read_text())
            owner.kill()
            owner.wait(timeout=5)
            deadline = time.monotonic() + 6
            while path.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertFalse(path.parent.exists(), "orphaned private forward directory")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)
            owner.stdout.close()

    def test_dual_pause_preflight_returns_only_bound_unspent_attempt(self):
        shared_id, local_id = "a" * 32, "c" * 32
        account = "d" * 64
        local = Controls(self.controls.root / "accounts" / account)
        local.root.mkdir(parents=True)
        local._save("codex", {"version": 1, "pause": {"id": local_id}})
        preflight = {"account": account, "pause_id": local_id, "shared_pause_id": shared_id, "shared_probe_id": "b"*32}
        state = {"version": 1, "pause": {"id": shared_id, "probe_attempt": {"id": "b"*32}},
                 "active": {"id": "e"*32, "account_preflight": preflight}}
        for matching in (False, True):
            value = copy.deepcopy(state)
            if not matching:
                value["active"]["account_preflight"]["shared_probe_id"] = "f"*32
            self.controls._save("codex", value)
            settled = self.controls.current("codex")
            self.assertEqual(settled["pause"]["id"], shared_id)
            self.assertEqual("probe_attempt" in settled["pause"], not matching)
            self.assertEqual("active" in settled, not matching)
