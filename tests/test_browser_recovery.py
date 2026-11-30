import base64
import concurrent.futures
import http.client
import json
import secrets
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

from agent_monitor.accounts import browser_recovery as br
from agent_monitor.network import browser_callback_transport as transport, client_network


class BrowserRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.device = mock.Mock(id="a" * 32, label="test-mac", secret="test-device", capabilities={br.CAPABILITY})
        self.device.server.server_port = 9
        self.routes = {origin: "DIRECT" for origin in client_network.PREVIEW_ORIGINS}
        self.route = self.confirmation(1)
        self.device.observe.return_value = {"generation": 1, "routes": self.routes}
        self.browser = br.BrowserLogin(self.route, "b" * 32, threading.Event())
        self.addCleanup(self.browser.close)
        self.proc = mock.Mock()
        self.proc.poll.return_value = None
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        self.addCleanup(self.pool.shutdown)
        self.login = {"loginId": "native-login", "authUrl": "https://auth.openai.com/oauth/authorize?" + urlencode({
            "state": "x" * 24, "redirect_uri": "http://127.0.0.1:1455/auth/callback"})}

    def confirmation(self, generation, ip="192.0.2.1"):
        return client_network.ConfirmedRoute(self.device, {"generation": generation, "routes": self.routes,
            "targets": [{"host": host.split("//")[1], "ip": ip, "country_code": "SG"} for host in self.routes]})

    def offer(self):
        with mock.patch.object(br, "GATE_PORT", 0), mock.patch.object(transport, "open_forward") as forward:
            self.assertEqual(self.browser.offer(self.login, self.proc), self.login["authUrl"])
            self.assertIs(forward.call_args.args[0], self.device)

    def control(self, method, path, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.browser.callback.server_port, timeout=3)
        try:
            conn.request(method, path, json.dumps(payload) if payload else None, headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def signed(self):
        challenge = secrets.token_hex(32)
        value = {"operation_id": self.browser.operation_id, "connection_id": self.device.id, "challenge": challenge}
        value["proof"] = transport.control_mac(self.browser.proof, "request", value["operation_id"],
                                               self.device.id, challenge)
        return value

    def test_anonymous_control_and_egress_remain_separate(self):
        with mock.patch.object(br, "owns_listener", return_value=True):
            self.offer()
            signed = self.signed()
            status, ready = self.control("GET", "/agent-monitor/callback-ready",
                headers={"X-Agent-Monitor-Callback-Challenge": signed["challenge"]})
            self.assertEqual(status, 200)
            self.assertNotIn(self.browser.proof.encode(), ready)
            self.assertEqual(self.control("POST", "/agent-monitor/callback-admit",
                                         {**signed, "proof": json.loads(ready)["proof"]})[0], 403)
            self.assertFalse(self.browser.received)
            self.assertEqual(self.control("GET", "/auth/callback?code=fixture")[0], 404)
            self.assertFalse(self.browser.received)
            submit = self.pool.submit(self.control, "POST", "/agent-monitor/callback-admit", signed)
            self.assertIs(self.browser.select_route(time.monotonic() + 2), self.route)
            self.browser.admit_callback()
            status, admitted = submit.result(timeout=3)
            self.assertEqual(status, 200)
            self.assertNotEqual(json.loads(admitted)["proof"], signed["proof"])
            self.assertFalse(self.browser.want_egress)
            self.assertIsNone(self.browser.allowed)
            self.browser.cancelled.set()
            self.assertEqual(self.control("POST", "/agent-monitor/callback-admit", self.signed())[0], 410)

    def test_changed_network_requires_new_same_device_and_both_public_exits(self):
        with mock.patch.object(br, "owns_listener", return_value=True):
            self.offer()
            self.device.observe.return_value = {"generation": 2, "routes": self.routes}
            self.assertEqual(self.control("POST", "/agent-monitor/callback-admit", self.signed())[0], 409)
            waiting = self.pool.submit(self.browser.select_route, time.monotonic() + 3)
            with self.browser.guard:
                self.browser.guard.wait_for(lambda: self.browser.needs_confirmation, timeout=1)
            self.assertTrue(self.browser.needs_confirmation)
            for candidate in (self.route, self.confirmation(2, "192.0.2.2"), self.confirmation(2, None)):
                with self.assertRaises(client_network.NetworkError):
                    self.browser.confirm(candidate)
            fresh = self.confirmation(2)
            self.browser.confirm(fresh)
            self.assertIs(waiting.result(timeout=2), fresh)
            self.assertIsNone(self.browser.allowed)
            with self.assertRaises(client_network.NetworkError):
                self.browser.confirm(fresh)

    def test_reconfirmation_preserves_only_the_enabled_manual_recovery_policy(self):
        preview = {"generation":4, "recovery_generation":2, "routes":self.routes}
        next_observation = {**preview,"generation":5}
        for enabled in (False, True):
            self.device.capabilities = {client_network.RECOVERY_DEBUG_CAPABILITY} if enabled else set()
            continued = client_network.ConfirmedRoute(self.device, preview, action=br.ACTION)
            self.device.observe.return_value = next_observation
            if enabled:
                continued.check_before_start()
            else:
                with self.assertRaises(client_network.ConfirmationChanged):
                    continued.check_before_start()
            self.device.observe.return_value = {**next_observation, "recovery_generation":3}
            with self.assertRaises(client_network.ConfirmationChanged):
                continued.check_before_start()

    def test_unbound_child_and_arbitrary_destinations_cannot_open_transport(self):
        with mock.patch.object(br.client_connector, "connect_via") as connect:
            secret = base64.b64encode(("agent-monitor." + "a" * 32 + ":" + self.browser.secret).encode()).decode()
            for host in ("auth.openai.com:443", "chatgpt.com:443", "unrelated.example:443"):
                conn = http.client.HTTPConnection("127.0.0.1", self.browser.proxy.server_port, timeout=1)
                try:
                    conn.request("CONNECT", host, headers={"Proxy-Authorization": "Basic " + secret})
                    self.assertEqual(conn.getresponse().status, 403)
                finally:
                    conn.close()
            connect.assert_not_called()
            self.assertFalse(self.browser.want_egress)

    def test_sdk_listener_ownership_required_before_issuing_link(self):
        with mock.patch.object(br, "owns_listener", return_value=False), mock.patch.object(transport, "open_forward") as forward:
            with self.assertRaisesRegex(ValueError, "登录进程"):
                self.browser.offer(self.login, self.proc)
            forward.assert_not_called()
            self.assertIsNone(self.browser.callback)
