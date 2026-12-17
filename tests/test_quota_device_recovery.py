from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
import http.client
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from agent_monitor import http_server
from agent_monitor.network import account_egress, client_connector, client_network
from agent_monitor.quota import device_recovery as device, quota_recovery
from agent_monitor.snapshots.machine_config import Machine, machine_config_fingerprint


class QuotaDeviceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.identity = "host-v1:" + "1" * 64
        self.machine = Machine("laptop", "laptop", False, "a" * 64)
        self.route = client_network.Route("browser label", [device.CAPABILITY])
        self.addCleanup(self.route.close)
        self.route.recovery_device_fingerprint = self.machine.quota_device_fingerprint
        config = SimpleNamespace(by_name={"laptop": self.machine}, self_machine=self.machine)
        self.enter_patch(device.machine_config, "load_machine_config", return_value=config)
        self.enter_patch(device.generation, "self_certified_host_identity", return_value=self.identity)
        node = SimpleNamespace(host="laptop", meta={"source_host_identity": self.identity})
        self.enter_patch(device.generation, "generation_admission_snapshot", return_value=nullcontext(SimpleNamespace(admitted=[node])))
        self.enter_patch(client_network.hub, "routes", new={self.route.id: self.route})
        self.connector = SimpleNamespace(quota_machine="laptop", quota_fingerprint="a" * 64,
            quota_approvals=client_network.ApprovalStore(), registration={"id": self.route.id})
        self.assertTrue(device.accept_registration("laptop", self.route))
        device.receive_report(self.route, self.report())

    def enter_patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def report(self):
        return {"clear": True, "observed_at": datetime.now(timezone.utc).isoformat(), "source_host_identity": self.identity}

    def test_only_current_unique_physical_device_can_supply_state(self):
        original = Machine(self.machine.name, self.machine.ssh_host, self.machine.is_self)
        self.assertEqual(machine_config_fingerprint(original), machine_config_fingerprint(self.machine))
        self.assertTrue(device.connected(self.machine)[2]["clear"])
        self.route.quota_report = (time.monotonic() - 65, self.report())
        with self.assertRaises(device.DeviceUnavailable):
            device.connected(self.machine)
        device.receive_report(self.route, dict(self.report(), source_host_identity="host-v1:" + "2" * 64))
        with self.assertRaises(device.DeviceUnavailable):
            device.connected(self.machine)
        self.route.recovery_device_fingerprint = "c" * 64
        self.assertFalse(device.accept_registration("laptop", self.route))
        with self.assertRaises(device.DeviceUnavailable), patch("subprocess.run", side_effect=AssertionError("SSH fallback")):
            quota_recovery.read_status(self.machine)
        with self.assertRaises(device.DeviceUnavailable):
            device.receive_report(self.route, dict(self.report(), observed_at="2000-01-01T00:00:00+00:00"))

    def test_changed_or_removed_enrollment_requires_new_confirmation(self):
        request = {"machine": "laptop", "pause_id": "7" * 32, "account_id": "one", "account_label": "a@example.test"}
        with patch.object(device, "exchange") as exchange, self.assertRaises(device.DeviceUnavailable):
            quota_recovery.run(self.machine, request, device_confirmation=(object(), "fixture"))
        exchange.assert_not_called()
        removed = Machine("laptop", "laptop", False)
        with patch("subprocess.run") as ssh, self.assertRaisesRegex(ValueError, "登记已变化"):
            quota_recovery.run(removed, request, device_confirmation=(self.route, "fixture"))
        ssh.assert_not_called()
        for stopped, name in [(True, "laptop"), (False, None)]:
            connector = SimpleNamespace(stopped=threading.Event(), quota_machine=name)
            if stopped:
                connector.stopped.set()
            with self.assertRaises(client_network.NetworkError):
                client_connector.Connector.require(connector)

    def test_http_status_reporting_and_confirmation_required(self):
        server = http_server.ThreadingHTTPServer(("127.0.0.1", 0), http_server.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def request(method, path, value, headers):
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    connection.request(method, path, value, headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()
            connector = {"Authorization": "Bearer " + self.route.control, "X-Connection-ID": self.route.id,
                         "Content-Type": "application/json"}
            path = "/api/client-network/quota-status"
            self.assertEqual(request("POST", path, json.dumps(self.report()), connector)[0], 200)
            self.assertEqual(request("POST", path, json.dumps(self.report()) + " " * 1024, connector)[0], 403)
            action = {"X-Agent-Monitor": "action", "Content-Type": "application/json",
                      "Origin": f"http://127.0.0.1:{server.server_port}"}
            config = SimpleNamespace(by_name={"laptop": self.machine})
            with patch.object(http_server.sync, "load_machine_config", return_value=config):
                code, summary = request("GET", "/api/quota-recovery?machine=laptop&summary=1", None, action)
                self.assertEqual((code, summary["pause"]), (200, None))
                body = {"machine":"laptop", "account_id":"one", "account_label":"a@example.test", "pause_id":"7"*32}
                code, error = request("POST", "/api/quota-recovery", json.dumps(body), action)
                self.assertEqual(code, 409)
                self.assertIn("预览", error["error"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_accepted_clock_skew_preserves_short_device_deadline(self):
        from datetime import timedelta
        status = self.enter_patch(quota_recovery, "local_status", return_value={"ok": True})
        for skew in (0, -5, -30, 5):
            with self.subTest(skew=skew):
                local = datetime.now(timezone.utc) + timedelta(seconds=skew)
                device.receive_report(self.route, dict(self.report(), observed_at=local.isoformat()))
                def enqueue(*args, confirmed, **kwargs):
                    with patch.object(time, "time", return_value=local.timestamp()):
                        value = device.execute(self.connector, confirmed)
                    with patch.object(time, "time", return_value=local.timestamp() + 13), self.assertRaises(ValueError):
                        device.execute(self.connector, confirmed)
                    return SimpleNamespace(ready=Mock(wait=lambda _: True), observation={"value": value})
                with patch.object(self.route, "enqueue", side_effect=enqueue), patch.object(self.route, "finish"):
                    self.assertTrue(device.exchange(self.route, self.identity, "status", {}, 15)["ok"])
        self.assertEqual(status.call_count, 4)

    def test_poll_status_and_confirmed_action_are_bound_to_live_device(self):
        state = {"source_host_identity": self.identity, "pause": None, "active": None}
        observe = self.enter_patch(quota_recovery, "local_status", return_value=state)
        network = {"generation": 1, "routes": {origin: "DIRECT" for origin in client_network.PREVIEW_ORIGINS}}
        self.connector.observe = Mock(return_value=network)
        self.connector.endpoint = "http://agent-monitor:fixture@127.0.0.1:12345"
        self.enter_patch(account_egress, "preview", side_effect=lambda _: dict(network, checked_host="device", targets=[]))
        admit = self.enter_patch(device.network_policy, "admit_automatic")
        self.enter_patch(device.network_policy, "narrow_automatic", return_value="auto-" + "c" * 32)
        upstream = self.enter_patch(quota_recovery, "local_recovery", return_value={"ok": True})
        def claim():
            task = self.route.next()
            self.assertEqual(task["type"], device.CAPABILITY)
            try:
                reply = {"value": device.execute(self.connector, task["quota"])}
            except (ValueError, client_network.NetworkError):
                reply = {"refused": True}
            self.route.observed(task["channel"], reply)
        def call(op, payload):
            worker = threading.Thread(target=claim, daemon=True)
            worker.start()
            try:
                return device.exchange(self.route, self.identity, op, payload, 3)
            finally:
                worker.join(3)
                self.assertFalse(worker.is_alive())
        self.assertEqual(call("status", {}), state)
        observe.assert_called_once_with()
        self.assertEqual(call("incident", {}), state)
        observe.assert_called_with(incident=True)
        scoped = {"pause_scope": "profile", "profile": "monitor-test"}
        self.assertEqual(call("incident", scoped), state)
        observe.assert_called_with(incident=True, **scoped)
        upstream.assert_not_called()
        request = {"machine": "laptop", "pause_id": "7" * 32, "account_id": "account", "account_label": "a@example.test", "profile": ""}
        preview = {"action": "quota-recovery", "scope": quota_recovery.approval_scope(request), "pause": request["pause_id"]}
        ticket = call("preview", preview)["device_confirmation"]
        with self.assertRaises(device.DeviceUnavailable):
            call("recover", {"request": dict(request, pause_id="8" * 32), "ticket": ticket})
        upstream.assert_not_called()
        ticket = call("preview", preview)["device_confirmation"]
        with self.assertRaises(device.DeviceUnavailable):
            call("recover", {"request": dict(request, profile="native"), "ticket": ticket})
        upstream.assert_not_called()
        ticket = call("preview", preview)["device_confirmation"]
        self.connector.observe.return_value = dict(network, generation=2)
        with self.assertRaises(device.DeviceUnavailable):
            call("recover", {"request": request, "ticket": ticket})
        upstream.assert_not_called()
        self.connector.observe.return_value = network
        ticket = call("preview", preview)["device_confirmation"]
        self.assertTrue(call("recover", {"request": request, "ticket": ticket})["ok"])
        with self.assertRaises(device.DeviceUnavailable):
            call("recover", {"request": request, "ticket": ticket})
        self.connector.registration = {"id": "different-connection"}
        with self.assertRaises(device.DeviceUnavailable):
            call("recover", {"request": request, "ticket": ticket})
        self.assertEqual(upstream.call_count, 1)
        admit.assert_called_once()
        self.assertIn("agent-monitor.auto-", upstream.call_args.kwargs["pinned_endpoint"])
