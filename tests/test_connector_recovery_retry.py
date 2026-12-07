"""Only the two loopback fixture transports can reach the synthetic Hub."""
import contextlib
from datetime import datetime, timezone
import hashlib
import http.client
import io
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agent_monitor import http_server
from agent_monitor.network import browser_callback_transport, client_connector, client_network, network_policy, process_observer
from agent_monitor.quota import device_recovery
from agent_monitor.runtime import connector_service


class ConnectorRecoveryRetryTests(unittest.TestCase):
    def test_secure_route_returns_without_interrupting_an_already_paired_request(self):
        server = 'http://enrolled.invalid:39001'
        with contextlib.ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            state = root / 'connector.json'
            key = connector_service.recovery_device_key(server, state, create=True)
            machine = SimpleNamespace(name='fixture', quota_device_fingerprint=hashlib.sha256(key.encode()).hexdigest(),
                                      is_self=False)
            hub = client_network.Hub()
            stack.enter_context(mock.patch.object(client_network, 'hub', hub))
            stack.callback(hub.close)
            hub_server = ThreadingHTTPServer(('127.0.0.1', 0), http_server.Handler)
            threading.Thread(target=hub_server.serve_forever, daemon=True).start()
            stack.callback(hub_server.server_close)
            stack.callback(hub_server.shutdown)
            ordinary_bodies = []
            attempts = []
            ssh_available = threading.Event()
            register_available = threading.Event()
            observation_started = threading.Event()
            complete_observation = threading.Event()
            reported = threading.Event()

            def api(action, body, headers):
                conn = http.client.HTTPConnection('127.0.0.1', hub_server.server_port, timeout=3)
                try:
                    conn.request('POST', '/api/client-network/' + action, json.dumps(body or {}),
                                 {**headers, 'Content-Type': 'application/json'})
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            def post(url, *, json, headers, **kwargs):
                ordinary_bodies.append(json)
                status, result = api(url.rsplit('/', 1)[-1], json, headers)
                return SimpleNamespace(status_code=status, json=lambda: result)

            class Secure(browser_callback_transport.HubForward):
                def __init__(self, target, port):
                    attempts.append((target, port))
                    if not ssh_available.is_set():
                        raise OSError('private diagnostic must stay local')
                    self.path = "fixture-ssh-socket"

                def request(self, action, data, headers):
                    if action == "next" and not ssh_available.is_set():
                        raise OSError("fixture link interrupted")
                    result = super().request(action, data, headers)
                    if action == 'quota-status':
                        reported.set()
                    return result

                def close(self):
                    pass

            def observe(route):
                observation_started.set()
                complete_observation.wait(5)
                return {'generation': 3, 'generation_age_seconds': 23}

            patch = lambda obj, name, **kwargs: stack.enter_context(mock.patch.object(obj, name, **kwargs))
            patch(network_policy, 'session').return_value.__enter__.return_value.post.side_effect = post
            patch(browser_callback_transport, 'configured_ssh_target', return_value='fixture-peer')
            patch(browser_callback_transport, 'HubForward', new=Secure)
            patch(process_observer, 'UnixConnection', side_effect=lambda path, timeout:
                  http.client.HTTPConnection('127.0.0.1', hub_server.server_port, timeout=3))
            register = hub.register
            def admit(label, capabilities, device_key):
                if device_key and not register_available.is_set():
                    raise client_network.NetworkError("fixture capacity", 503)
                return register(label, capabilities, device_key)
            patch(hub, 'register', side_effect=admit)
            patch(device_recovery.machine_config, 'load_machine_config', return_value=SimpleNamespace(
                self_machine=machine, by_name={machine.name: machine}))
            patch(device_recovery, 'local_report', side_effect=lambda: {
                'source_host_identity': 'host-v1:' + 'b' * 64, 'clear': True,
                'observed_at': datetime.now(timezone.utc).isoformat()})
            patch(network_policy, 'observations', side_effect=observe)
            patch(client_network, 'POLL_SECONDS', new=.05)
            patch(client_connector, 'RECOVERY_RETRY_SECONDS', new=.05, create=True)
            connector = client_connector.Connector(server, 'fixture', 'http://agent-monitor:fixture@127.0.0.1:1', pair_port=0, state_file=state)
            worker = threading.Thread(target=connector.run, daemon=True)
            worker.start()

            def read(path):
                conn = http.client.HTTPConnection('127.0.0.1', connector.pair_server.server_port, timeout=3)
                try:
                    conn.request('GET', path)
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    return resp.read().decode()
                finally:
                    conn.close()

            def pair():
                html = read('/pair?origin=' + server + '&nonce=' + 'd' * 32)
                message, _ = json.JSONDecoder().raw_decode(html.split('postMessage(', 1)[1])
                return hub.browser_route(message['connection'])

            def wait_for_state(*states):
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    health = json.loads(read('/health'))
                    if health['quota_recovery']['state'] in states:
                        self.assertTrue(health['connected'])
                        return health
                    time.sleep(.01)
                self.fail("no recovery status among " + str(states))

            try:
                original = pair()
                self.assertIsNone(original.quota_machine)
                job = original.enqueue(None, None, kind='configuration')
                self.assertTrue(observation_started.wait(2))
                wait_for_state('ssh_unavailable')
                ssh_available.set()
                rejected = wait_for_state('registration_failed')
                self.assertEqual(rejected['quota_recovery']['last_failure']['detail']['http_status'], 503)
                saved = connector_service.read_state(state)
                display = io.StringIO()
                with contextlib.redirect_stdout(display):
                    connector_service.show_status({
                        'connected': True, 'device': 'fixture', 'server': server,
                        'observation': rejected, 'installed': True, 'loaded': True, 'last_status': saved})
                self.assertIn('自动重试', display.getvalue())
                self.assertNotIn(key, display.getvalue())
                self.assertNotIn('private diagnostic', display.getvalue())
                register_available.set()
                self.assertTrue(reported.wait(2), 'secure quota report did not recover while the ordinary route was in use')
                self.assertTrue(wait_for_state('reported')['browser_recovery_device_registered'])
                self.assertEqual(pair().quota_machine, machine.name)
                complete_observation.set()
                self.assertTrue(job.ready.wait(2), 'existing confirmation was interrupted')
                self.assertEqual(job.observation['generation_age_seconds'], 23)
                self.assertFalse(original.stopped.is_set())
                reported.clear()
                ssh_available.clear()
                wait_for_state('control_lost', 'ssh_unavailable')
                self.assertIs(pair(), original)
                ssh_available.set()
                self.assertTrue(reported.wait(2), 'protected route did not reconnect after a dropped session')
                self.assertEqual(pair().quota_machine, machine.name)
                self.assertEqual(len(hub.routes), 2)
                self.assertTrue(all('recovery_device_key' not in item for item in ordinary_bodies))
                self.assertEqual(set(attempts), {('fixture-peer', 39001)})
            finally:
                complete_observation.set()
                connector.stopped.set()
                worker.join(4)
                self.assertFalse(worker.is_alive())

    def test_stop_revokes_protected_peer_during_registration_or_long_poll(self):
        for blocked_action in ('register', 'next'):
            with self.subTest(blocked_action=blocked_action), contextlib.ExitStack() as stack:
                entered = threading.Event()
                released = threading.Event()
                close_requested = threading.Event()
                finish_close = threading.Event()
                transport = mock.Mock()
                transport.close.side_effect = released.set
                route = {"id": "fixture-route", "control": "fixture", "connection": {}}

                def protected_request(action, data, headers):
                    if action == 'close' and blocked_action == 'next':
                        close_requested.set()
                        finish_close.wait(3)
                    if action == blocked_action:
                        entered.set()
                        released.wait(5)
                        raise OSError("private transport closed")
                    return route if action == 'register' else {}

                transport.request.side_effect = protected_request
                stack.enter_context(mock.patch.object(browser_callback_transport, 'configured_ssh_target', return_value='fixture'))
                stack.enter_context(mock.patch.object(browser_callback_transport, 'HubForward',
                                                      side_effect=[OSError("offline"), transport]))
                stack.enter_context(mock.patch.object(client_connector, 'recovery_device_key', return_value='a' * 64))
                stack.enter_context(mock.patch.object(device_recovery, 'enrolled_local', return_value=None))
                stack.enter_context(mock.patch.object(client_connector, 'RECOVERY_RETRY_SECONDS', .01))
                ordinary = stack.enter_context(mock.patch.object(network_policy, 'session'))
                def post(url, **kwargs):
                    if url.endswith('/next'):
                        time.sleep(.02)
                    return SimpleNamespace(status_code=200, json=lambda: route if url.endswith('/register') else {})
                ordinary.return_value.__enter__.return_value.post.side_effect = post
                connector = client_connector.Connector('http://fixture.invalid', 'fixture',
                    'http://agent-monitor:fixture@127.0.0.1:1', pair_port=0)
                worker = threading.Thread(target=connector.run, daemon=True)
                worker.start()
                try:
                    self.assertTrue(entered.wait(2))
                    callbacks = connector.retry_peer.browser_callbacks
                    connector.stopped.set()
                    if blocked_action == 'next':
                        self.assertTrue(close_requested.wait(1))
                        self.assertTrue(callbacks.closed)
                        self.assertTrue(connector.browser_callbacks.closed)
                        finish_close.set()
                    self.assertTrue(released.wait(1), 'shutdown waited for the pending network response')
                    self.assertTrue(callbacks.closed)
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                    transport.close.assert_called_once()
                finally:
                    connector.stopped.set()
                    finish_close.set()
                    released.set()
                    worker.join(3)


if __name__ == '__main__':
    unittest.main()
