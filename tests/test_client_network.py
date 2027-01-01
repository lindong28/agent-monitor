"""Controlled sockets only: reverse transport, device isolation, and admission."""
import base64
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agent_monitor.network import account_egress
from agent_monitor.network import client_connector
from agent_monitor.network import client_network
from agent_monitor.network import network_policy
from agent_monitor import http_server as server
from agent_monitor.accounts import codex_accounts
from agent_monitor.runtime import service_runtime


class NetworkTests(unittest.TestCase):
    def test_connector_management_http_reports_boot_source_and_settings(self):
        connector, _, _ = self.connector(b'identity')
        client = http.client.HTTPConnection('127.0.0.1', connector.pair_server.server_port, timeout=3)
        self.addCleanup(client.close)
        client.request('GET', '/health')
        response = client.getresponse()
        self.assertEqual(response.status, 200)
        value = json.loads(response.read())
        self.assertEqual(value['source_root'], str(Path(__file__).resolve().parents[1]))
        expected = service_runtime.configured_signature(client_connector.BOOT_DEPLOYMENT_SIGNATURE,
                                                        [connector.server, str(connector.state_file)])
        self.assertEqual(value['deployment_signature'], expected)
        self.assertNotEqual(expected, service_runtime.configured_signature(client_connector.BOOT_DEPLOYMENT_SIGNATURE,
                                                                           ['http://different', str(connector.state_file)]))

    def start_http(self, handler):
        http = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        return http

    def setUp(self):
        hub = client_network.Hub()
        patch = mock.patch.object(client_network, 'hub', hub)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(hub.close)
        self.hub = hub
        self.http = self.start_http(server.Handler)
        self.url = f'http://127.0.0.1:{self.http.server_port}'

    def connector(self, marker, fallback_port=None, *, recovery_debug=False, electron=False):
        seen = []
        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass
            def do_CONNECT(self):
                seen.append(self.path)
                if fallback_port:
                    self.connection.settimeout(25)
                    try: self.connection.recv(1)
                    except OSError: pass
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.flush()
                self.connection.sendall(marker)
                self.connection.settimeout(4)
                try:
                    while data := self.connection.recv(16384):
                        self.connection.sendall(data)
                except OSError:
                    pass
        peer = self.start_http(Peer)
        if electron:
            original = subprocess.Popen
            def spawn(argv, **kwargs):
                self.assertEqual(Path(argv[-1]), network_policy.ROOT / "proxy_runtime/main.cjs")
                entry = Path(__file__).parent / "fixtures/recovery_electron.cjs"
                kwargs["env"]["FIXTURE_RECOVERY_PROXY_PORT"] = str(peer.server_port)
                return original([*argv[:-1], str(entry)], **kwargs)
            # Exercise real Python-to-Electron notifications with no changes to
            # the workstation's live dynamic store or other connected clients.
            with mock.patch.object(network_policy.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(network_policy, 'SystemChanges') as observer, \
                    mock.patch.object(network_policy, '_verified_debug_schema_host', return_value=True):
                runtime = network_policy._Runtime(recovery_debug=True)
                strict, _ = observer.call_args.args
                debug = observer.call_args.kwargs['debug_only']
            self.addCleanup(runtime.close)
            connector, remote, seen = self.attach(marker, runtime.endpoint, seen, True)
            connector.fixture_event = lambda unrelated: (debug if unrelated else strict)()
            return connector, remote, seen
        command = ['node', str(Path(__file__).parent / 'fixtures/client_network_bridge.cjs'), str(peer.server_port)]
        if fallback_port: command.append(str(fallback_port))
        proc = subprocess.Popen(command, env=dict(os.environ, FIXTURE_RECOVERY_DEBUG=str(int(recovery_debug))),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            proc.stdin.close()
            try: proc.wait(timeout=3)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait()
            proc.stdout.close(); proc.stderr.close()
        self.addCleanup(stop)
        # The child reports readiness, or the test deadline below stops it.
        import select
        self.assertTrue(select.select([proc.stdout], [], [], 4)[0], 'fixture bridge startup timed out')
        port = json.loads(proc.stdout.readline())['port']
        route = f'http://agent-monitor:fixture-local-capability@127.0.0.1:{port}'
        connector, remote, seen = self.attach(marker, route, seen, recovery_debug)
        connector.fixture_process = proc
        return connector, remote, seen

    def attach(self, marker, route, seen, recovery_debug):
        connector = client_connector.Connector(self.url, marker.decode(), route, pair_port=0, recovery_debug=recovery_debug)
        failures = []
        def run():
            try: connector.run()
            except client_network.NetworkError as exc: failures.append(type(exc).__name__)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        def close():
            connector.close()
            thread.join(25)
            self.assertFalse(thread.is_alive())
        self.addCleanup(close)
        remote = self.hub.browser_route(connector.registration['connection'])
        return connector, remote, seen

    def test_two_device_routes_carry_bytes_and_disconnect_never_falls_back(self):
        clients = [self.connector(label) for label in (b'device-A', b'device-B')]
        def exchange(index):
            _, route, seen = clients[index]
            sock = client_connector.connect_via(route.endpoint, 'controlled.test:8443', scope='a' * 32)
            with sock:
                marker = sock.recv(8)
                data = bytes(range(256)) * 1024
                # Full duplex, larger than relay buffers.
                sender = threading.Thread(target=sock.sendall, args=(data,))
                sender.start()
                received = bytearray()
                while len(received) < len(data):
                    received.extend(sock.recv(32768))
                sender.join(3)
                self.assertEqual(bytes(received), data)
                self.assertEqual(marker, (b'device-A', b'device-B')[index])
            self.assertEqual(seen, ['controlled.test:8443'])
            deadline = time.monotonic() + 2
            facts = network_policy.observations(route.endpoint)
            while not facts.get('events') and time.monotonic() < deadline:
                time.sleep(.01)
                facts = network_policy.observations(route.endpoint)
            self.assertTrue(any(e['target'] == 'https://controlled.test:8443' and e['result'] == 'connected' for e in facts['events']))
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(exchange, range(2)))
        _, first, _ = clients[0]
        endpoint = first.endpoint
        first.close()
        with self.assertRaises(client_network.NetworkError):
            first.require()
        with self.assertRaises(OSError):
            client_connector.connect_via(endpoint, 'controlled.test:8443')
        clients[1][1].require()

    def test_candidate_fallback_can_outlast_both_old_transport_limits(self):
        class Target(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b'local target')
        target = self.start_http(Target)
        _, route, seen = self.connector(b'fallback', target.server_port)
        with client_connector.connect_via(route.endpoint, f'127.0.0.1:{target.server_port}') as sock:
            sock.sendall(b'GET / HTTP/1.1\r\nHost: fixture\r\n\r\n')
            response = http.client.HTTPResponse(sock); response.begin()
            self.assertEqual(response.read(), b'local target')
        self.assertEqual(len(seen), 2)

    def test_diagnostic_report_does_not_delay_business_channel(self):
        connector, route, _ = self.connector(b'device-A')
        original = connector.request
        release, entered = threading.Event(), threading.Event()
        def delayed(action, data=None):
            if action == 'report':
                entered.set(); release.wait(5)
            return original(action, data)
        with mock.patch.object(connector, 'request', side_effect=delayed):
            try:
                started = time.monotonic()
                with client_connector.connect_via(route.endpoint, 'controlled.test:8443') as sock:
                    self.assertEqual(sock.recv(8), b'device-A')
                self.assertLess(time.monotonic() - started, 2)
                self.assertTrue(entered.wait(2))
            finally: release.set()

    def test_browser_capability_cannot_control_or_open_tunnels(self):
        route = self.hub.register('device')
        for path, method in [('next', 'POST'), ('channel', 'CONNECT'), ('close', 'POST')]:
            connection = http.client.HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
            connection.request(method, '/api/client-network/' + path,
                               headers={'X-Connection-ID': route.id, 'Authorization': 'Bearer ' + route.browser})
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read(); connection.close()
        connection = http.client.HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
        connection.request('POST', '/api/client-network/register', '{}',
                           {'Origin': self.url, 'X-Agent-Monitor': 'connector', 'Content-Type': 'application/json'})
        response = connection.getresponse()
        self.assertEqual(response.status, 403)
        response.read(); connection.close()

    def test_https_hub_and_end_to_end_provider_tls(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        certificate, key = (str(Path(temporary.name) / name) for name in ('cert.pem', 'key.pem'))
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                        '-keyout', key, '-out', certificate], check=True, capture_output=True, timeout=10)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        self.http.socket = context.wrap_socket(self.http.socket, server_side=True)
        self.url = self.url.replace('http:', 'https:', 1)
        env = mock.patch.dict(os.environ, {'SSL_CERT_FILE': certificate, 'REQUESTS_CA_BUNDLE': certificate})
        env.start(); self.addCleanup(env.stop)
        connector, route, _ = self.connector(b'device-C', fallback_port=self.http.server_port)
        expected = bytes(range(256)) * 1024
        seen = []
        class Target(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass
            def do_GET(self):
                seen.append(self.headers.get('Proxy-Authorization'))
                self.send_response(200)
                self.send_header('Content-Length', str(len(expected)))
                self.end_headers()
                self.wfile.write(expected)
        target = self.start_http(Target)
        target.socket = context.wrap_socket(target.socket, server_side=True)
        raw = client_connector.connect_via(route.endpoint, f'127.0.0.1:{target.server_port}')
        with ssl.create_default_context(cafile=certificate).wrap_socket(raw, server_hostname='127.0.0.1') as secure:
            secure.sendall(b'GET / HTTP/1.1\r\nHost: fixture\r\nConnection: close\r\n\r\n')
            response = http.client.HTTPResponse(secure)
            response.begin()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), expected)
        self.assertEqual(seen, [None])
        raw = client_connector.connect_via(route.endpoint, f'127.0.0.1:{target.server_port}')
        # Verification remains at the original client; wrong hostname fails.
        with self.assertRaises(ssl.SSLCertVerificationError):
            ssl.create_default_context(cafile=certificate).wrap_socket(raw, server_hostname='wrong.example')
        raw.close()

    def test_route_cache_and_context_do_not_cross_devices(self):
        a, b = self.hub.register('a'), self.hub.register('b')
        calls = []
        def probe(host, env):
            calls.append(env[network_policy.INTERNAL])
            return account_egress.unknown(host, 'controlled unknown')
        with mock.patch.object(account_egress, '_run_probe', side_effect=probe):
            for route in (a, b, a):
                routes = {origin: 'DIRECT' for origin in client_network.PREVIEW_ORIGINS}
                snapshot = {'generation': 0, 'routes': routes, 'events': [
                    {'target': origin, 'route': 'DIRECT', 'result': 'connected', 'generation': 0} for origin in routes]}
                with mock.patch.object(route, 'observe', return_value=snapshot):
                    self.assertEqual(account_egress.preview(route)['checked_host'], route.label)
        self.assertCountEqual([urlsplit(value).port for value in calls], [a.server.server_port] * 2 + [b.server.server_port] * 2)
        with mock.patch.dict(os.environ, {network_policy.INTERNAL: 'http://agent-monitor:server@127.0.0.1:1234'}):
            with network_policy.using_route(a.endpoint):
                self.assertEqual(network_policy.child_environment({})[network_policy.INTERNAL], a.endpoint)
            self.assertIn(':server@', network_policy.endpoint())

    def test_observe_uses_live_connector_and_does_not_send_provider_requests(self):
        _, route, seen = self.connector(b'device-A')
        route.facts['generation'] = 999  # The asynchronous Hub tail is not authority.
        observed = route.observe()
        self.assertEqual(observed['generation'], 0)
        self.assertEqual(set(observed['routes']), set(client_network.PREVIEW_ORIGINS))
        self.assertEqual(seen, [])
        legacy = self.hub.register('old connector')
        with self.assertRaisesRegex(client_network.NetworkError, '版本不支持'):
            legacy.observe()

    def test_service_origins_validate_before_resolution_and_require_new_connector(self):
        for origin in ('http://vendor.example', 'https://127.0.0.1', 'https://localhost',
                       'https://name.local', 'https://vendor.example:443',
                       'https://vendor.example/path', 'https://user@vendor.example', 'https://[broken'):
            with self.subTest(origin=origin), self.assertRaises(client_network.NetworkError):
                client_network.validated_origins((origin,))
        legacy = self.hub.register('old connector', (client_network.OBSERVATION_CAPABILITY,))
        with self.assertRaisesRegex(client_network.NetworkError, '尚不支持'):
            legacy.observe(origins=('https://controlled.test',))
        self.assertTrue(legacy.queue.empty())
        with self.assertRaises(client_network.NetworkError):
            client_network.confirmation({'generation': 0, 'routes': {'https://controlled.test': 'DIRECT'}})

    def test_kimi_dispatch_can_only_narrow_the_confirmed_origins(self):
        from agent_monitor.accounts import kimi_client
        connector, route, seen = self.connector(b'device-A')
        for region in kimi_client.REGIONS:
            origins = kimi_client.origins('quota', region=region)
            auth, api = (origin.removeprefix('https://') + ':443' for origin in origins)
            token = route.issue(['kimi/one'], None, 'service-send', preview=route.observe(origins=origins))
            confirmed = route.consume(token, ['kimi/one'], None, 'service-send')
            dispatch = confirmed.restricted(kimi_client.origins('send', region=region))
            for invalid in ((), ('https://foreign.test',), (*origins, 'https://foreign.test')):
                with self.assertRaises(client_network.NetworkError):
                    dispatch.restricted(invalid)
            with self.assertRaises(client_network.NetworkError):
                dispatch.restricted(origins)
            seen.clear()
            for phase, targets in ((confirmed, (auth,)), (dispatch, (api,)), (confirmed, (auth, api))):
                phase.check_before_start()
                with network_policy.using_route(phase.endpoint):
                    endpoint = network_policy.child_environment({}, scope='b' * 32)[network_policy.INTERNAL]
                for target in targets:
                    with client_connector.connect_via(endpoint, target, scope='b' * 32) as sock:
                        self.assertEqual(sock.recv(8), b'device-A')
                if phase is dispatch:
                    with self.assertRaises(client_network.NetworkError):
                        client_connector.connect_via(endpoint, auth, scope='b' * 32)
            self.assertEqual(seen, [auth, api, auth, api])
        self.change_fixture(connector, route='PROXY 127.0.0.1:1')
        with self.assertRaises(client_network.ConfirmationChanged):
            dispatch.check_before_start()

    def test_service_confirmation_pins_actual_connector_target_scope_and_route(self):
        connector, route, seen = self.connector(b'device-A')
        origins = ('https://controlled.test',)
        observed = route.observe(origins=origins)
        self.assertEqual(set(observed['routes']), set(origins))
        self.assertIs(observed['strict_origins'], True)
        self.assertEqual(seen, [], 'local resolution must not contact the origin')
        token = route.issue(['grok/one'], None, 'service-send', preview=observed)
        confirmed = route.consume(token, ['grok/one'], None, 'service-send')
        confirmed.check_before_start()
        with self.assertRaises(client_network.NetworkError):
            route.consume(token, ['grok/one'], None, 'service-send')
        with network_policy.using_route(confirmed.endpoint):
            env = network_policy.child_environment({'NO_PROXY': '*', 'HTTPS_PROXY': 'http://wrong'}, scope='b' * 32)
        self.assertEqual(env['NO_PROXY'], '')
        with client_connector.connect_via(env[network_policy.INTERNAL], 'controlled.test:443', scope='b' * 32) as sock:
            self.assertEqual(sock.recv(8), b'device-A')
        for target in ('chatgpt.com:443', 'controlled.test:8443', '127.0.0.1:443'):
            with self.subTest(target=target), self.assertRaises(client_network.NetworkError):
                client_connector.connect_via(env[network_policy.INTERNAL], target, scope='b' * 32)
        self.assertEqual(seen, ['controlled.test:443'])
        self.change_fixture(connector, route='PROXY 127.0.0.1:1')
        with self.assertRaises(client_network.ConfirmationChanged):
            confirmed.check_before_start()
        with self.assertRaises(client_network.NetworkError):
            client_connector.connect_via(env[network_policy.INTERNAL], 'controlled.test:443', scope='b' * 32)
        self.assertEqual(seen, ['controlled.test:443'])

    def test_service_preview_keeps_probe_geography_separate_from_service_routes(self):
        _, route, seen = self.connector(b'device-A')
        preview = self.device_preview(route, origins=('https://controlled.test',))
        self.assertEqual(set(preview['routes']), {'https://controlled.test'})
        self.assertEqual(set(preview['probe_routes']), set(client_network.PREVIEW_ORIGINS))
        self.assertEqual({target['host'] for target in preview['targets']}, set(account_egress.TARGETS))
        self.assertTrue(all(target['ip'] is None for target in preview['targets']))
        self.assertCountEqual(seen, ['chatgpt.com:443', 'auth.openai.com:443'])
        self.device_preview(route, origins=('https://controlled.test',))
        self.assertEqual(len(seen), 2, 'service previews must retain the existing probe cooldown')

    def test_service_automatic_admission_reaches_real_child_only_through_bound_bridge(self):
        from agent_monitor.network import automatic_egress
        connector, _, seen = self.connector(b'device-A')
        origins = ('https://controlled.test',)
        resolution = network_policy.resolve_origins(connector.local_route, origins)
        key = resolution['routes'][origins[0]]
        evidence = (resolution['generation'], dict.fromkeys(client_network.PREVIEW_ORIGINS, key),
                    [{'host': host, 'country_code': 'US', 'error': None} for host in account_egress.TARGETS], None)
        with network_policy.using_route(connector.local_route), \
                mock.patch.object(automatic_egress, '_evidence', return_value=evidence):
            batch = automatic_egress.Batch(origins=origins,
                representative_origins={origins[0]: 'https://chatgpt.com'})
            env = batch.environment()
        # The synthetic proxy accepts CONNECT then returns non-TLS fixture
        # bytes. Requests must fail TLS locally; the arrival count proves the
        # child consumed the automatic proxy capability and excluded auth.
        child_env = {name: value for name, value in env.items() if name in {
            'HOME', 'TMPDIR', 'PYTHONPYCACHEPREFIX', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
            'http_proxy', 'https_proxy', 'all_proxy', 'NO_PROXY', 'no_proxy', network_policy.INTERNAL}}
        code = ('import requests, sys\n'
                'for url in sys.argv[1:]:\n'
                ' try: requests.get(url, timeout=1)\n'
                ' except requests.RequestException: pass\n'
                'print("fixture-complete")\n')
        completed = subprocess.run([sys.executable, '-c', code, *origins, 'https://auth.openai.com'],
                                   env=child_env, capture_output=True, text=True, timeout=8)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout.strip(), 'fixture-complete')
        self.assertEqual(seen, ['controlled.test:443'])
        batch.check()

    def local_dashboard(self, connector):
        from agent_monitor.runtime import process_identity
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / 'state').mkdir()
        owner = [12345, {'start': 1, 'uid': os.getuid()}]
        class Dashboard(server.Handler):
            def do_GET(self):
                if self.path == '/api/health?asset_watch=1':
                    self._send_json({'pid': owner[0], 'source_root': str(root)})
                elif self.path == '/api/runtime-context':
                    self._send_json({'statistics_source': 'hub', 'hub_url': connector.server, 'local_network': True})
                else:
                    super().do_GET()
        dashboard = self.start_http(Dashboard)
        (root / 'state/port').write_text(str(dashboard.server_port))
        for patch in (mock.patch.object(client_connector, 'PROJECT_ROOT', root),
                      mock.patch.object(process_identity, 'read_owned', side_effect=lambda *_: (owner[0], dict(owner[1])))):
            patch.start(); self.addCleanup(patch.stop)
        return 'http://127.0.0.1:' + str(dashboard.server_port), owner

    def pair(self, connector, origin, suffix=''):
        connection = http.client.HTTPConnection('127.0.0.1', connector.pair_server.server_port, timeout=6)
        try:
            connection.request('GET', '/pair?origin=' + origin + '&nonce=' + 'e' * 32 + suffix)
            response = connection.getresponse()
            body = response.read().decode()
            if response.status != 200:
                return response.status, None
            value, _ = json.JSONDecoder().raw_decode(body.split('postMessage(', 1)[1])
            return response.status, value['connection']
        finally:
            connection.close()

    def test_local_account_pair_has_distinct_owner_capability_and_real_channel(self):
        connector, ordinary, seen = self.connector(b'device-A')
        origin, _ = self.local_dashboard(connector)
        self.assertTrue(connector.local_pair_origin(origin))
        code, original = self.pair(connector, origin)
        self.assertEqual(code, 200)
        self.assertEqual(original['id'], ordinary.id)
        code, connection = self.pair(connector, origin, '&account_owner=local')
        self.assertEqual(code, 200)
        self.assertNotEqual(connection['id'], ordinary.id)
        local = self.hub.local_browser_route(connection, origin)
        self.assertEqual(local.account_owner_origin, origin)
        self.assertNotIn(client_network.BROWSER_CALLBACK_CAPABILITY, local.capabilities)
        self.assertNotIn(client_network.RECOVERY_DEBUG_CAPABILITY, local.capabilities)
        self.assertIsNone(local.quota_machine)
        with self.assertRaises(client_network.NetworkError):
            self.hub.browser_route(connection)
        for value, target in ((original, origin), (connection, self.url)):
            with self.assertRaises(client_network.NetworkError):
                self.hub.local_browser_route(value, target)
        preview = local.observe(origins=('https://controlled.test',))
        confirmed = local.consume(local.issue(['grok/one'], None, 'service-send', preview),
                                  ['grok/one'], None, 'service-send')
        with client_connector.connect_via(confirmed.endpoint, 'controlled.test:443') as sock:
            self.assertEqual(sock.recv(8), b'device-A')
            previous_thread = connector.local_account_thread
            code, replacement = self.pair(connector, origin, '&account_owner=local')
            self.assertEqual(code, 200)
            self.assertEqual(replacement['id'], connection['id'])
            self.assertIs(previous_thread, connector.local_account_thread)
            self.assertTrue(previous_thread.is_alive())
            sock.sendall(b'live')
            self.assertEqual(sock.recv(4), b'live')
        self.assertEqual(seen, ['controlled.test:443'])
        ordinary.require()
        latest = self.hub.local_browser_route(replacement, origin)
        active_thread = connector.local_account_thread
        connector.close()
        self.assertFalse(active_thread.is_alive())
        with self.assertRaises(client_network.NetworkError):
            latest.require()

    def test_local_account_pair_rejects_wrong_origin_and_revokes_changed_generation(self):
        connector, ordinary, seen = self.connector(b'device-A')
        origin, owner = self.local_dashboard(connector)
        before = len(self.hub.routes)
        for target, suffix in ((self.url, '&account_owner=local'), ('http://evil.test', '&account_owner=local'),
                               (origin, '&account_owner=other'), (origin, '&account_owner=local&nonce=' + 'f' * 32)):
            self.assertEqual(self.pair(connector, target, suffix)[0], 403)
        self.assertEqual(len(self.hub.routes), before)
        _, connection = self.pair(connector, origin, '&account_owner=local')
        local = self.hub.local_browser_route(connection, origin)
        worker = connector.local_account_thread
        self.change_fixture(connector, invalidate=True)
        # Wake the long poll; the next owner/generation check revokes locally.
        local.enqueue(None, None, kind='configuration')
        worker.join(4)
        self.assertFalse(worker.is_alive())
        with self.assertRaises(client_network.NetworkError):
            local.require()
        ordinary.require()
        _, connection = self.pair(connector, origin, '&account_owner=local')
        local = self.hub.local_browser_route(connection, origin)
        worker = connector.local_account_thread
        owner[1]['start'] = 2
        connector.local_account_peer.forward({'channel': 'a' * 32, 'target': 'controlled.test:443'})
        local.enqueue(None, None, kind='configuration')
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertTrue(connector.local_account_peer.stopped.is_set())
        self.assertEqual(seen, [])

    def test_local_registration_refuses_recovery_privileges_and_wrong_host(self):
        capabilities = [client_network.OBSERVATION_CAPABILITY, client_network.CONFIGURATION_CAPABILITY,
                        client_network.ORIGIN_CAPABILITY, client_network.LOCAL_ACCOUNT_CAPABILITY]
        payload = {'label': 'local', 'account_owner': 'local', 'owner_origin': self.url, 'capabilities': capabilities}
        for change, host in (({'recovery_device_key': 'f' * 64}, None), ({'owner_origin': 'http://other.test'}, None),
                             ({'capabilities': capabilities + [client_network.BROWSER_CALLBACK_CAPABILITY]}, None),
                             ({}, 'external.test')):
            connection = http.client.HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
            try:
                headers = {'X-Agent-Monitor': 'connector', 'Content-Type': 'application/json'}
                if host: headers['Host'] = host
                connection.request('POST', '/api/client-network/register', json.dumps({**payload, **change}), headers)
                response = connection.getresponse(); response.read()
                self.assertEqual(response.status, 403)
            finally:
                connection.close()
        self.assertEqual(len(self.hub.routes), 0)

    def test_browser_reads_generation_age_without_account_or_public_requests(self):
        connector, route, seen = self.connector(b'device-A')
        def status(**extra):
            connection = http.client.HTTPConnection('127.0.0.1', self.http.server_port, timeout=8)
            try:
                payload = dict(connection=dict(id=route.id, capability=route.browser), **extra)
                connection.request('POST', '/api/codex-accounts/network-status', json.dumps(payload),
                                   {'Origin':self.url, 'X-Agent-Monitor':'codex-accounts', 'Content-Type':'application/json'})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                return json.load(response)
            finally:
                connection.close()

        self.assertEqual(status(), {'connected': True, 'label': route.label})
        with mock.patch.object(connector, 'observe', side_effect=AssertionError('configuration tried to resolve targets')):
            before = status(observe_configuration=True)
        self.assertIsInstance(before["generation_age_seconds"], int)
        self.change_fixture(connector, invalidate=True)
        after = status(observe_configuration=True)
        self.assertGreater(after['generation'], before['generation'])
        self.assertGreaterEqual(after['generation_age_seconds'], 0)
        self.assertEqual(set(after), {'connected','label','generation','observed_at','generation_age_seconds','browser_callback_supported'})
        self.assertIs(after['browser_callback_supported'], False)
        self.assertEqual(seen, [])
        with mock.patch.object(route, 'configuration', return_value={'generation': 8}):
            self.assertIsNone(status(observe_configuration=True)['generation_age_seconds'])

    def change_fixture(self, connector, **command):
        import select
        connector.fixture_process.stdin.write(json.dumps(command) + '\n')
        connector.fixture_process.stdin.flush()
        self.assertTrue(select.select([connector.fixture_process.stdout], [], [], 3)[0])
        self.assertTrue(json.loads(connector.fixture_process.stdout.readline())['changed'])

    def device_preview(self, route, *, origins=None):
        def probe(host, env):
            address = urlsplit(env[network_policy.INTERNAL])
            scope = address.username.partition('.')[2] or None
            with client_connector.connect_via(env[network_policy.INTERNAL], host + ':443', scope=scope) as sock:
                self.assertEqual(sock.recv(8), b'device-A')
            return account_egress.unknown(host, 'fixture unknown geography')
        with mock.patch.object(account_egress, '_run_probe', side_effect=probe):
            return account_egress.preview(route, origins=origins)

    def test_confirmed_capability_survives_child_scope_and_rejects_changed_route(self):
        connector, route, seen = self.connector(b'device-A')
        preview = self.device_preview(route)
        token = route.issue(['one'], None, action='recover', preview=preview)
        confirmed = route.consume(token, ['one'], None, action='recover')
        self.assertIsInstance(confirmed, client_network.ConfirmedRoute)
        self.assertEqual(confirmed.approval_context['routes'], preview['routes'])
        self.assertNotIn(route.secret, json.dumps(confirmed.approval_context))
        forged = confirmed.endpoint.replace('confirmed.', 'confirmed.A', 1)
        with self.assertRaises(client_network.NetworkError):
            client_connector.connect_via(forged, 'chatgpt.com:443')
        with network_policy.using_route(confirmed.endpoint):
            scoped = network_policy.child_environment({}, scope='c' * 32)[network_policy.INTERNAL]
        with client_connector.connect_via(scoped, 'chatgpt.com:443', scope='c' * 32) as sock:
            self.assertEqual(sock.recv(8), b'device-A')
        before = len(seen)
        self.change_fixture(connector, route='PROXY 127.0.0.1:1')
        with self.assertRaises(client_network.NetworkError):
            client_connector.connect_via(scoped, 'chatgpt.com:443', scope='d' * 32)
        self.assertEqual(len(seen), before)
        self.change_fixture(connector, invalidate=True)
        facts = confirmed.failure_observations(scoped, deadline=time.monotonic() + 2)
        self.assertEqual(facts['coverage'], 'recent_connections_only')
        self.assertTrue(facts['events'])
        self.assertTrue(all(row['scope'] == 'c'*32 for row in facts['events']))
        self.assertGreater(facts['generation'], preview['generation'])
        with self.assertRaises(client_network.NetworkError):
            confirmed.failure_observations(forged, deadline=time.monotonic() + 2)
        self.assertEqual(len(seen), before)
        with self.assertRaises(client_network.NetworkError):
            account_egress.preview(route)
        self.assertEqual(len(seen), before, 'cache change must not trigger another public probe')

    def test_confirmation_revalidates_at_consume_and_dynamic_targets_check_generation(self):
        connector, route, seen = self.connector(b'device-A')
        preview = self.device_preview(route)
        token = route.issue(['one'], None, preview=preview)
        confirmed = route.consume(token, ['one'], None)
        stale = route.issue(['one'], None, preview=preview)
        self.change_fixture(connector, invalidate=True)
        with self.assertRaises(client_network.NetworkError):
            route.consume(stale, ['one'], None)
        before = len(seen)
        with self.assertRaises(client_network.NetworkError):
            client_connector.connect_via(confirmed.endpoint, 'login.openai.com:443')
        self.assertEqual(len(seen), before)
        route.close()
        with self.assertRaises(client_network.NetworkError):
            confirmed.require()

    def test_only_verified_manual_recovery_survives_diagnostic_notification(self):
        connector, route, _ = self.connector(b'device-A', recovery_debug=True)
        preview = self.device_preview(route)
        actions = sorted(client_network.RECOVERY_ACTIONS)
        receipts = [route.issue(['one'], 'pause', action, preview=preview) for action in actions]
        ordinary = route.consume(route.issue(['one'], None, preview=preview), ['one'], None)
        first = route.consume(receipts[0], ['one'], 'pause', actions[0])
        sock = client_connector.connect_via(first.endpoint, 'chatgpt.com:443')
        self.addCleanup(sock.close)
        sock.settimeout(4)
        self.assertEqual(sock.recv(8), b'device-A')
        self.change_fixture(connector, invalidate=True, debugOnly=True)
        sock.sendall(b'1')
        self.assertEqual(sock.recv(1), b'1')
        with self.assertRaises(client_network.ConfirmationChanged):
            ordinary.check_before_start()
        active = [first] + [route.consume(token, ['one'], 'pause', action)
                            for token, action in zip(receipts[1:], actions[1:])]
        for confirmed in active:
            confirmed.check_before_start()
        self.change_fixture(connector, invalidate=True)
        self.assertEqual(sock.recv(1), b'')
        for confirmed in active:
            with self.assertRaises(client_network.ConfirmationChanged):
                confirmed.check_before_start()
        with self.assertRaises(client_network.NetworkError):
            route.consume(receipts[0], ['one'], 'pause', actions[0])

    @unittest.skipUnless(os.uname().sysname == 'Darwin' and network_policy.executable().is_file(),
                         'requires installed macOS Electron runtime')
    def test_recovery_with_real_electron_connector(self):
        connector, route, _ = self.connector(b'device-A', recovery_debug=True, electron=True)
        preview = self.device_preview(route)
        action = 'quota-login-recovery'
        manual = route.consume(route.issue(['one'], 'pause', action, preview=preview), ['one'], 'pause', action)
        ordinary = route.consume(route.issue(['one'], None, preview=preview), ['one'], None)
        with client_connector.connect_via(manual.endpoint, 'chatgpt.com:443') as sock:
            sock.settimeout(4)
            self.assertEqual(sock.recv(8), b'device-A')
            connector.fixture_event(True)
            deadline = time.monotonic() + 4
            while route.configuration()['generation'] == preview['generation']:
                self.assertLess(time.monotonic(), deadline)
            manual.check_before_start()
            sock.sendall(b'X')
            self.assertEqual(sock.recv(1), b'X')
            with self.assertRaises(client_network.ConfirmationChanged):
                ordinary.check_before_start()
            connector.fixture_event(False)
            self.assertEqual(sock.recv(1), b'')
            with self.assertRaises(client_network.ConfirmationChanged):
                manual.check_before_start()

    def test_preflight_uses_live_connector_before_any_provider_request(self):
        connector, route, seen = self.connector(b'device-A')
        preview = self.device_preview(route)
        old = route.consume(route.issue(['one'], None, preview=preview), ['one'], None)
        before = len(seen)
        old.check_before_start()
        self.assertEqual(len(seen), before)
        self.change_fixture(connector, invalidate=True)
        with self.assertRaises(client_network.ConfirmationChanged):
            old.check_before_start()
        self.assertEqual(len(seen), before)
        # Advance only the synthetic cache deadline; production cooldown remains.
        route.egress_cache = {host:(0, *entry[1:]) for host, entry in route.egress_cache.items()}
        fresh_preview = self.device_preview(route)
        fresh = route.consume(route.issue(['two'], None, preview=fresh_preview), ['two'], None)
        before = len(seen)
        fresh.check_before_start()
        with self.assertRaises(client_network.ConfirmationChanged):
            old.check_before_start()
        self.assertEqual(len(seen), before)
        with mock.patch.object(route, 'observe', side_effect=client_network.NetworkError('fixture unavailable')):
            with self.assertRaises(client_network.NetworkError) as caught:
                fresh.check_before_start()
            self.assertNotIsInstance(caught.exception, client_network.ConfirmationChanged)

    def test_observation_without_reply_is_bounded_and_cleans_queued_task(self):
        route = self.hub.register('fixture', [client_network.OBSERVATION_CAPABILITY])
        with mock.patch.object(client_network, 'CONNECT_SECONDS', .01):
            with self.assertRaises(client_network.NetworkError):
                route.observe()
        self.assertEqual(route.pending, {})
        queued = route.queue.get_nowait()
        self.assertTrue(queued.done.is_set())

    def test_receipt_targets_preserve_recovery_fields_and_batch_set_semantics(self):
        route = self.hub.register("fixture")
        store = client_network.ApprovalStore()
        for name, issue, consume in [
            ("local", lambda action, values: store.issue(action, values, "pause"),
             lambda token, action, values: store.consume(token, action, values, "pause")),
            ("paired", lambda action, values: route.issue(values, "pause", action),
             lambda token, action, values: route.consume(token, values, "pause", action)),
        ]:
            target = ["account", "workspace", "a@example.test", "profile:work", "account"]
            for action in ("quota-recovery", "quota-auth-recovery", "quota-login-recovery"):
                with self.subTest(path=name, action=action):
                    for changed in (target[:-1], [target[1], target[0], *target[2:]]):
                        token = issue(action, target)
                        with self.assertRaises(client_network.NetworkError):
                            consume(token, action, changed)
                    token = issue(action, target)
                    consume(token, action, target)
                    with self.assertRaises(client_network.NetworkError):
                        consume(token, action, target)
            for action in ("batch-start", "quota-settings"):
                with self.subTest(path=name, action=action):
                    token = issue(action, ["first", "second"])
                    consume(token, action, ["second", "first"])

    def test_receipts_bind_route_selection_cas_expiry_and_replay(self):
        a, b = self.hub.register('a'), self.hub.register('b')
        token = a.issue(['one', 'two'], 'old')
        with self.assertRaises(client_network.NetworkError): b.consume(token, ['one', 'two'], 'old')
        with self.assertRaises(client_network.NetworkError): a.consume(token, ['one'], 'old')
        token = a.issue(['one'], 'old')
        with self.assertRaises(client_network.NetworkError): a.consume(token, ['one'], 'new')
        token = a.issue(['one'], None)
        a.consume(token, ['one'], None)
        with self.assertRaises(client_network.NetworkError): a.consume(token, ['one'], None)
        token = a.issue(['one'], None)
        a.receipts[token] = (0, frozenset(['one']), None)
        with self.assertRaises(client_network.NetworkError): a.consume(token, ['one'], None)

    def test_account_rpc_uses_bound_device_for_initial_and_recovery_peers(self):
        route = self.hub.register('device')
        calls = []
        def factory(directory, cancelled):
            calls.append(network_policy.child_environment({})[network_policy.INTERNAL])
            return object()
        with tempfile.TemporaryDirectory() as directory:
            manager = codex_accounts.Manager(Path(directory) / 'profiles', rpc_factory=factory)
            manager.start_interval = 0
            job = {'network_route': route, 'cancelled': threading.Event()}
            for _ in range(2): manager.open_rpc(Path(directory), job)
            self.assertEqual(calls, [route.endpoint, route.endpoint])
            route.close()
            with self.assertRaises(codex_accounts.ActionError): manager.open_rpc(Path(directory), job)
            self.assertEqual(len(calls), 2)


if __name__ == '__main__': unittest.main()
