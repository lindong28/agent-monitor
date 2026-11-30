"""Synthetic callback gate. No account data or provider requests."""
import http.client
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import socket
import subprocess
import sys
import threading
import unittest
import uuid
from unittest import mock

from agent_monitor.network import browser_callback_transport as callback
from agent_monitor.network import client_network
from tests import test_client_network as network_fixture


class CallbackTests(unittest.TestCase):
    def setUp(self):
        self.operation = str(uuid.uuid4())
        self.proof = secrets.token_hex(32)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.p = dict(callback_port=self.port, gate_port=callback.GATE_PORT,
                      operation_id=self.operation, gate_proof=self.proof)

    def patch(self, obj, name, **kwargs):
        patch = mock.patch.object(obj, name, **kwargs)
        self.addCleanup(patch.stop)
        return patch.start()

    def synthetic_gate(self, route_id, *, response_id=None):
        # Replace only the final OpenSSH binary. Use the actual loopback
        # callback listener and an independent HTTP server for both directions.
        test = self
        self.admissions = []
        self.sdk_requests = []
        self.admit_statuses = []
        self.admit_as_request = False
        self.sdk_probe_reply = b"Not Found"

        def signed(phase, challenge):
            parts = (phase, test.operation, response_id or route_id, challenge)
            return hmac.digest(bytes.fromhex(test.proof), "\n".join(parts).encode("ascii"), "sha256").hex()

        class Gate(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.admissions.append((self.path, message))
                if message["proof"] != signed("request", message["challenge"]):
                    self.send_error(410)
                    return
                if self.path != "/agent-monitor/callback-admit":
                    self.send_error(404)
                    return
                if test.admit_statuses:
                    self.send_error(test.admit_statuses.pop(0))
                    return
                self.send_identity("request" if test.admit_as_request else "admitted", message["challenge"])

            def send_identity(self, phase, challenge):
                data = json.dumps({"operation_id": test.operation, "proof": signed(phase, challenge),
                                   "connection_id": response_id or route_id}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/agent-monitor/callback-ready":
                    self.send_identity("ready", self.headers["X-Agent-Monitor-Callback-Challenge"])
                else:
                    self.send_error(404)


        class SDK(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/agent-monitor/callback-reachability":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(test.sdk_probe_reply)
                    return
                test.sdk_requests.append(self.path)
                if self.path != "/fixture-return":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"fixture-callback-received")

        gate = ThreadingHTTPServer(("127.0.0.1", 0), Gate)
        sdk = ThreadingHTTPServer(("127.0.0.1", 0), SDK)
        for server in (gate, sdk):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        original = subprocess.Popen
        program = (
            "import socket,sys,threading; from agent_monitor.network.client_network import relay; "
            "peer=socket.create_connection(('127.0.0.1', int(sys.argv[1]))); "
            "relay(socket.socket(fileno=0), peer, threading.Event())"
        )

        def spawn(argv, **kwargs):
            self.assertEqual(argv[0], "/usr/bin/ssh")
            targets = {"127.0.0.1:39003": gate, f"127.0.0.1:{self.port}": sdk}
            self.assertEqual(argv[-4], "-W")
            self.assertEqual(argv[-2:], ["--", "fixture-hub"])
            target = targets[argv[-3]]
            for option in ("-oStrictHostKeyChecking=yes", "-oBatchMode=yes",
                           "-oClearAllForwardings=yes", "-oControlPath=none", "-a", "-x"):
                self.assertIn(option, argv)
            return original([sys.executable, "-c", program, str(target.server_port)], **kwargs)

        self.patch(callback.subprocess, "Popen", side_effect=spawn)

    def test_paired_connector_round_trip_and_close(self):
        fixture = network_fixture.NetworkTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.patch(callback, "configured_ssh_target", return_value="fixture-hub")
        self.patch(callback, "CALLBACK_PORTS", new=(self.port,))
        connector, route, _ = fixture.connector(b"paired-mac")
        self.synthetic_gate(route.id)
        handle = callback.open_forward(route, **self.p)
        self.addCleanup(handle.close)
        with self.assertRaisesRegex(client_network.NetworkError, "正在使用"):
            callback.open_forward(route, **self.p)
        # A speculative TCP connection consumes no consent. Change the
        # gate state while idle, then issue a real request on that socket.
        with socket.create_connection(("127.0.0.1", self.port), timeout=4) as idle:
            listener = connector.browser_callbacks.active
            for _ in range(100):
                with listener.guard:
                    if listener.waiting:
                        break
                threading.Event().wait(.01)
            with listener.guard:
                self.assertTrue(listener.waiting)
            self.assertEqual(self.admissions, [])
            self.admit_statuses = [409]
            idle.sendall(b"GET /fixture-return HTTP/1.0\r\n\r\n")
            with http.client.HTTPResponse(idle) as reply:
                reply.begin()
                self.assertEqual(reply.read(), b"fixture-callback-received")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", "/fixture-return")
            self.assertEqual(conn.getresponse().read(), b"fixture-callback-received")
        finally:
            conn.close()
        with self.assertRaisesRegex(client_network.NetworkError, "正在使用"):
            callback.open_forward(route, **dict(self.p, operation_id=str(uuid.uuid4())))
        self.assertEqual(self.sdk_requests, ["/fixture-return"] * 2)
        self.assertEqual(len(self.admissions), 3)
        self.assertEqual(len({msg["challenge"] for _, msg in self.admissions}), 3)
        for path, msg in self.admissions:
            self.assertEqual(path, "/agent-monitor/callback-admit")
            self.assertEqual(msg["operation_id"], self.operation)
            self.assertEqual(msg["connection_id"], route.id)
            self.assertNotIn(self.proof, msg.values())
        self.admit_statuses = [410]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", "/fixture-return")
            with self.assertRaises((ConnectionResetError, http.client.RemoteDisconnected)):
                conn.getresponse()
        finally:
            conn.close()
        self.assertEqual(len(self.sdk_requests), 2)
        self.assertTrue(handle.close())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1)

    def test_revoke_survives_full_queue_and_lost_ack(self):
        route = client_network.Route("fixture", [client_network.BROWSER_CALLBACK_CAPABILITY])
        self.addCleanup(route.close)
        for _ in range(16):
            route.enqueue(None, None, kind="observe")
        handle = callback._Forward(route, self.p)
        closing = threading.Thread(target=handle.close)
        closing.start()
        self.addCleanup(closing.join, 4)
        for _ in range(40):
            with route.guard:
                if route.callback_revocations:
                    break
            threading.Event().wait(.01)
        first = route.next()
        self.assertEqual(first["callback"]["action"], "close")
        self.assertFalse(handle.closed)
        # Simulate a lost receipt. The same revoke has priority again.
        with route.guard:
            route.callback_revocations[first["channel"]].retry_after = 0
        repeated = route.next()
        self.assertEqual(repeated, first)
        route.observed(repeated["channel"], "closed")
        closing.join(4)
        self.assertTrue(handle.closed)
        self.assertEqual(route.callback_revocations, {})

    def test_gate_mismatch_port_conflict_revoke_and_connector_close(self):
        self.patch(callback, "configured_ssh_target", return_value="fixture-hub")
        self.patch(callback, "CALLBACK_PORTS", new=(self.port,))
        device = callback.CallbackForwards("http://fixture.invalid")
        self.addCleanup(device.close)
        rid = secrets.token_hex(16)
        self.synthetic_gate(rid)
        def issue(action, sequence, **changes):
            return device.command(dict(dict(self.p, action=action, sequence=sequence), **changes), rid)
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", self.port))
            occupied.listen()
            self.assertEqual(issue("open", 1), "busy")
        with socket.socket() as recovered:
            recovered.bind(("127.0.0.1", self.port))
        self.assertEqual(issue("open", 2, gate_proof=secrets.token_hex(32)), "identity")
        self.assertEqual(issue("open", 3, operation_id=str(uuid.uuid4())), "identity")
        self.assertEqual(device.command(dict(self.p, action="open", sequence=4), secrets.token_hex(16)), "identity")
        self.assertEqual(issue("close", 6), "closed")
        self.assertEqual(issue("open", 5), "closed")
        self.sdk_probe_reply = b"wrong peer"
        self.assertEqual(issue("open", 7), "identity")
        self.sdk_probe_reply = b"Not Found"
        with socket.socket(socket.AF_INET6) as unrelated:
            unrelated.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            unrelated.bind(("::1", self.port))
            unrelated.listen()
            self.assertEqual(issue("open", 8), "ready")
        self.admit_as_request = True
        # A request signature cannot authenticate its response.
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(b"GET /fixture-return HTTP/1.0\r\n\r\n")
            try:
                self.assertEqual(sock.recv(1), b"")
            except ConnectionResetError:
                pass
        self.assertEqual(self.sdk_requests, [])
        device.close()
        self.assertEqual(issue("open", 9), "closed")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1)

    def test_revoke_releases_a_listener_still_referenced_by_select(self):
        # Linux may keep the listening socket alive until another thread's
        # pending select() returns. Hold that kernel reference deterministically.
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        def selecting(sockets, *_):
            with sockets[0].dup():
                entered.set()
                release.wait(3)
            return [], [], []
        self.patch(callback.select, "select", side_effect=selecting)
        self.patch(callback, "configured_ssh_target", return_value="fixture-hub")
        self.patch(callback, "CALLBACK_PORTS", new=(self.port,))
        self.patch(callback, "_control", return_value="ready")
        self.patch(callback, "_sdk_reachable", return_value=True)
        device = callback.CallbackForwards("http://fixture.invalid")
        self.addCleanup(device.close)
        rid = secrets.token_hex(16)
        self.assertEqual(device.command(dict(self.p, action="open", sequence=1), rid), "ready")
        self.assertTrue(entered.wait(2))
        listener = device.active
        def revoke():
            device.command(dict(self.p, action="close", sequence=2), rid)
            closed.set()
        thread = threading.Thread(target=revoke)
        thread.start()
        try:
            self.assertTrue(listener.stopped.wait(2))
            self.assertFalse(closed.wait(.05), "revocation acknowledged with a listening reference outstanding")
        finally:
            release.set()
            thread.join(3)
        self.assertTrue(closed.is_set())
        with self.assertRaises(ConnectionRefusedError):
            with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                pass

    def test_only_documented_ports_and_bound_origin(self):
        route = mock.Mock(capabilities=[])
        with self.assertRaises(client_network.NetworkError):
            callback.open_forward(route, **dict(self.p, callback_port=1455))
        self.assertEqual(callback.CALLBACK_PORTS, (1455, 1457))
        self.assertEqual(callback.GATE_PORT, 39003)
        self.assertFalse(callback._valid(dict(self.p, callback_port=1455, gate_port=22)))
        self.assertFalse(callback._valid(dict(self.p, callback_port=8080)))
        self.assertTrue(callback._valid(dict(self.p, callback_port=1457)))
        self.patch(callback.sys, "platform", new="darwin")
        self.patch(callback.os, "access", return_value=True)
        self.patch(callback.hub_config, "local_machine", return_value="client")
        config = self.patch(callback.hub_config, "configuration")
        config.return_value = {"hub": "hub", "url": "http://fixture.invalid"}
        machines = self.patch(callback, "load_machine_config")
        machines.return_value.self_machine.name = "client"
        machines.return_value.by_name = {"hub": mock.Mock(is_self=False, ssh_host="trusted")}
        self.assertEqual(callback.configured_ssh_target("http://fixture.invalid"), "trusted")
        self.assertIsNone(callback.configured_ssh_target("http://other.invalid"))
        config.return_value["hub"] = "client"
        self.assertIsNone(callback.configured_ssh_target("http://fixture.invalid"))
        route.callback_command.assert_not_called()
