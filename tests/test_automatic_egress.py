import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_monitor.network import automatic_egress as gate, network_policy


class AutomaticEgressTests(unittest.TestCase):
    def setUp(self):
        self.route = 'http://agent-monitor:fixture@127.0.0.1:9'
        gate._cache = None
        self.addCleanup(setattr, gate, '_cache', None)
        self.status = {'generation': 4, 'events': []}
        for patch in (mock.patch.dict(os.environ, {network_policy.INTERNAL: self.route}),
                      mock.patch.object(network_policy, 'observations', side_effect=lambda _: self.status),
                      mock.patch.object(network_policy, 'admit_automatic')):
            value = patch.start(); self.addCleanup(patch.stop)
        self.admit = network_policy.admit_automatic

    def probe(self, countries):
        def run(host, route):
            country = countries[gate.account_egress.TARGETS.index(host)]
            return ({'host': host, 'country_code': country, 'error': None if country else 'unknown'},
                    {'route': 'PROXY fixture:80', 'generation': 4})
        return mock.patch.object(gate, '_observed_probe', side_effect=run)

    def test_cn_dominates_and_unknown_skips_without_admission(self):
        for countries, expected in [(('CN', 'US'), 'china'), (('US', 'CN'), 'china'), ((None, None), 'unknown')]:
            with self.subTest(countries=countries), self.probe(countries) as probe:
                gate._cache = None
                batch = gate.Batch()
                for _ in range(2):
                    with self.assertRaises(gate.Skipped) as raised: batch.environment()
                    self.assertEqual(raised.exception.details['reason'], expected)
                self.assertEqual(probe.call_count, 2)
                self.admit.assert_not_called()

    def test_service_automatic_without_explicit_representation_never_probes(self):
        origins = ('https://vendor.example',)
        for mapping in (None, {}, {origins[0]: 'https://unobserved.example'}):
            with self.subTest(mapping=mapping), self.probe(('US', 'US')) as probe:
                batch = gate.Batch(origins=origins, representative_origins=mapping)
                with self.assertRaises(gate.Skipped):
                    batch.environment()
                self.assertEqual(probe.call_count, 0)
                self.admit.assert_not_called()

    def test_service_automatic_binds_same_proxy_and_rejects_direct_mismatch_or_change(self):
        origins = ('https://vendor.example', 'https://auth.vendor.example')
        representatives = {origin: 'https://chatgpt.com' for origin in origins}
        for key, generation, allowed in [('PROXY fixture:80', 4, True), ('DIRECT', 4, False),
                                         ('PROXY other:80', 4, False), ('PROXY fixture:80', 5, False)]:
            gate._cache = None
            self.admit.reset_mock()
            resolved = {'generation': generation, 'strict_origins': True, 'routes': dict.fromkeys(origins, key)}
            with self.subTest(key=key, generation=generation), self.probe(('US', 'US')), \
                    mock.patch.object(network_policy, 'resolve_origins', return_value=resolved):
                batch = gate.Batch(origins=origins, representative_origins=representatives)
                if not allowed:
                    with self.assertRaises(gate.Skipped):
                        batch.environment()
                    self.admit.assert_not_called()
                else:
                    env = batch.environment()
                    self.assertIn('agent-monitor.auto-', env[network_policy.INTERNAL])
                    self.assertEqual(self.admit.call_args.kwargs,
                                     {'origins': resolved['routes'], 'strict_origins': True})
                    self.assertIsNone(batch.renewal_environment())
                    self.assertIsNone(batch.transport_environment(env))

    def test_service_automatic_direct_representation_is_not_geography_proof(self):
        origins = ('https://vendor.example',)
        with mock.patch.object(gate, '_observed_probe', side_effect=lambda host, route:
                ({'host': host, 'country_code': 'US'}, {'route': 'DIRECT', 'generation': 4})), \
                mock.patch.object(network_policy, 'resolve_origins', return_value={
                    'generation': 4, 'strict_origins': True, 'routes': {origins[0]: 'DIRECT'}}):
            with self.assertRaises(gate.Skipped):
                gate.Batch(origins=origins, representative_origins={origins[0]: 'https://chatgpt.com'}).environment()
            self.admit.assert_not_called()

    def test_quota_only_requires_complete_evidence_bridge_support_and_current_route(self):
        for countries, supported, ready, reason in [
                (('US', None), True, True, 'unknown'),
                (('US', 'US'), False, True, 'unknown'),
                (('US', 'US'), True, False, 'route_changed'),
                (('US', 'US'), True, True, None)]:
            gate._cache = None
            with self.subTest(reason=reason, supported=supported), self.probe(countries), \
                    mock.patch.object(network_policy, 'narrow_automatic', return_value='auto-' + 'b' * 32) as narrow, \
                    mock.patch.object(network_policy, 'renewal_ready', return_value=ready):
                if not supported:
                    narrow.side_effect = network_policy.NetworkPolicyError('automatic_admission_unavailable')
                batch = gate.Batch()
                if reason:
                    with self.assertRaises(gate.Skipped) as skipped:
                        batch.replacement_environment()
                    self.assertEqual(skipped.exception.details['reason'], reason)
                else:
                    self.assertIn('b' * 32, batch.replacement_environment()[network_policy.INTERNAL])
                    narrow.assert_called_once_with(batch.env[network_policy.INTERNAL], quota_only=True)

    def test_concurrent_batch_reuses_pair_and_binds_inherited_capability(self):
        with self.probe(('US', 'SG')) as probe:
            batch = gate.Batch()
            with ThreadPoolExecutor(max_workers=4) as pool:
                values = list(pool.map(lambda _: batch.environment(), range(4)))
            self.assertEqual(probe.call_count, 2)
            self.admit.assert_called_once()
            route = values[0][network_policy.INTERNAL]
            self.assertIn('agent-monitor.auto-', route)
            self.assertTrue(all(env[network_policy.INTERNAL] == route for env in values))
            with network_policy.using_route(route):
                self.assertEqual(network_policy.child_environment({})[network_policy.INTERNAL], route)
                with self.assertRaises(network_policy.NetworkPolicyError):
                    network_policy.child_environment({}, scope='a'*32)
            gate.Batch().environment()
            self.assertEqual(probe.call_count, 2)
            self.status = {'generation': 5}
            with self.assertRaises(gate.Skipped): gate.Batch().environment()
            self.assertEqual(probe.call_count, 4)

    def test_only_observed_non_cn_route_can_be_authorized(self):
        with self.probe(('US', None)):
            gate.Batch().environment()
        self.assertEqual(self.admit.call_args.args[3], ['PROXY fixture:80'])
        gate._cache = None
        with mock.patch.object(gate, '_observed_probe', return_value=({'country_code': 'US'}, {})):
            with self.assertRaises(gate.Skipped): gate.Batch().environment()

    def test_renewal_reuses_original_pair_without_probing_or_extending_admission(self):
        with self.probe(('US', 'SG')) as probes, mock.patch.object(network_policy, 'narrow_automatic',
                return_value='auto-' + 'a' * 32) as narrow:
            batch = gate.Batch()
            self.assertIsNone(batch.renewal_environment())
            original = batch.environment()[network_policy.INTERNAL]
            strict = batch.renewal_environment()
            self.assertEqual(batch.renewal_environment(), strict)
            self.assertNotEqual(strict[network_policy.INTERNAL], original)
            self.assertEqual(strict['HTTPS_PROXY'], strict[network_policy.INTERNAL])
            narrow.assert_called_once_with(original)
            self.admit.assert_called_once()
            self.assertEqual(set(self.admit.call_args.kwargs['origins']), {
                'https://chatgpt.com', 'https://auth.openai.com'})
            self.assertEqual(probes.call_count, 2)
            with network_policy.using_route(strict[network_policy.INTERNAL]):
                self.assertEqual(network_policy.child_environment({})[network_policy.INTERNAL], strict['HTTPS_PROXY'])
        gate._cache = None
        with self.probe(('US', None)) as probes, mock.patch.object(network_policy, 'narrow_automatic') as narrow:
            batch = gate.Batch()
            self.assertIsNotNone(batch.environment())
            self.assertIsNone(batch.renewal_environment())
            narrow.assert_not_called()
            self.assertEqual(probes.call_count, 2)
            self.assertIsNone(self.admit.call_args.kwargs['origins'])

    def test_midbatch_denial_is_sticky_and_preserves_only_known_guard_reasons(self):
        reasons = {
            'automatic_route_changed': '网络配置变更',
            'automatic_admission_expired': '有效期已结束',
            'automatic_route_unobserved': '未能核实',
            'automatic_admission_missing': '未找到',
            'unrecognized-sensitive-content': None,
        }
        for rejection, text in reasons.items():
            with self.subTest(rejection=rejection), self.probe(('US', 'US')):
                self.status = {'generation': 4}
                batch = gate.Batch()
                batch.environment()
                self.status = {'generation': 4, 'automatic_rejection': rejection}
                with self.assertRaises(gate.Skipped) as first:
                    batch.check()
                self.status = {'generation': 4}
                with self.assertRaises(gate.Skipped) as repeated:
                    batch.environment()
                self.assertIs(first.exception, repeated.exception)
                self.assertEqual(first.exception.details['reason'], 'route_changed')
                if text:
                    self.assertEqual(first.exception.details['guard_reason'], rejection)
                    self.assertIn(text, str(first.exception))
                else:
                    self.assertNotIn('guard_reason', first.exception.details)
                    self.assertNotIn(rejection, str(first.exception))

        self.status = {'coverage': 'unavailable'}
        with self.assertRaises(gate.Skipped) as raised:
            gate.Batch().environment()
        self.assertEqual(raised.exception.details['reason'], 'unknown')

    def test_dispatch_evidence_is_local_to_one_reader_and_notification_is_bounded(self):
        for key, category in (("dns", "dns"), ("private-value", "unknown"), (None, "unknown")):
            with self.subTest(key=key), self.probe(("US", "US")):
                self.status = {"generation": 4}
                batch = gate.Batch()
                batch.environment()
                self.status.update(automatic_rejection="automatic_route_changed", network_change=key)
                with self.assertRaises(gate.Skipped) as after:
                    batch.check()
                before = after.exception.for_reader("initial_check")
                self.assertEqual(before.details["network_change"], category)
                self.assertEqual(before.details["dispatch"], "not_started")
                self.assertNotIn("dispatch", batch.skipped.details)
                self.assertNotIn("private-value", repr(before.details))

    def test_retry_after_does_not_extend_successful_region_evidence(self):
        clock = [0]
        countries = ["US", None]
        def probe(host, route):
            country = countries[gate.account_egress.TARGETS.index(host)]
            return ({"host": host, "country_code": country, "error": None if country else "429",
                     "retry_after_seconds": 3600 if host == "auth.openai.com" else 0},
                    {"route": "DIRECT", "generation": 4})
        with mock.patch.object(gate.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(gate, "_observed_probe", side_effect=probe) as run:
            gate.Batch().environment(); self.assertEqual(run.call_count, 2)
            clock[0] = 30
            gate.Batch().environment(); self.assertEqual(run.call_count, 2)
            countries[0] = None; clock[0] = 61
            with self.assertRaises(gate.Skipped): gate.Batch().environment()
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args.args[0], "chatgpt.com")
            clock[0] = 3601
            with self.assertRaises(gate.Skipped): gate.Batch().environment()
            self.assertEqual(run.call_count, 5)

    def test_generation_change_and_missing_bridge_during_probe_are_not_admitted(self):
        for status, expected in [({'generation': 5}, 'route_changed'), ({}, 'unknown')]:
            with self.subTest(status=status):
                self.status = {'generation': 4}
                gate._cache = None

                def probe(host, route):
                    self.status = status
                    return {'host': host, 'country_code': 'US'}, {'route': 'DIRECT', 'generation': 4}

                with mock.patch.object(gate, '_observed_probe', side_effect=probe):
                    with self.assertRaises(gate.Skipped) as raised:
                        gate.Batch().environment()
                self.assertEqual(raised.exception.details['reason'], expected)
                if expected == 'route_changed':
                    self.assertEqual(raised.exception.details['guard_reason'], 'automatic_route_changed')
                else:
                    self.assertNotIn('guard_reason', raised.exception.details)
                self.admit.assert_not_called()


class AutomaticTransportTests(unittest.TestCase):
    def test_real_quota_child_uses_guarded_bridge_and_cn_unknown_send_nothing(self):
        import http.server
        import json
        from pathlib import Path
        import selectors
        import subprocess
        import sys
        import tempfile
        import threading
        from agent_monitor.quota import quota_refresh
        from agent_monitor.accounts.upstream_controls import Controls
        from parsers.accounts import Account
        repo = Path(__file__).resolve().parents[1]
        received = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                received.append(self.path)
                self.send_response(200); self.end_headers(); self.wfile.write(b'ok')
        source = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=source.serve_forever, daemon=True); thread.start()
        self.addCleanup(source.server_close)
        self.addCleanup(source.shutdown)
        script = """
        const {createBridge}=require('./proxy_runtime/bridge.cjs');
        const b=createBridge(async()=> 'DIRECT','fixture');
        b.server.listen(0,'127.0.0.1',()=>console.log(b.server.address().port));
        process.stdin.once('data',()=>{
          b.router.invalidate(false,Promise.resolve(),'dns');
          console.log(b.router.generation);
        });
        process.stdin.on('end',()=>{b.close();});
        setTimeout(()=>{b.close();process.exit(2)},20000).unref();
        """
        bridge = subprocess.Popen(['node', '-e', script], cwd=repo, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        def stop():
            bridge.stdin.close()
            try: bridge.wait(timeout=3)
            except subprocess.TimeoutExpired: bridge.kill(); bridge.wait(timeout=3)
            bridge.stdout.close()
        self.addCleanup(stop)
        with selectors.DefaultSelector() as poll:
            poll.register(bridge.stdout, selectors.EVENT_READ)
            self.assertTrue(poll.select(3), 'bridge startup timed out')
            port = int(bridge.stdout.readline())
        route = f'http://agent-monitor:fixture@127.0.0.1:{port}'
        child = repo / 'tests/fixtures/automatic_quota_reader.py'
        target = f'http://127.0.0.1:{source.server_port}/business'
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {network_policy.INTERNAL: route}), \
                mock.patch.object(quota_refresh, 'module_command', return_value=[sys.executable, str(child), target]):
            for country, expected in [('CN', 0), (None, 0), ('US', 2)]:
                gate._cache = None
                self.addCleanup(setattr, gate, '_cache', None)
                batch = gate.Batch()
                with self.subTest(country=country), mock.patch.object(gate, '_observed_probe',
                        side_effect=lambda host, route: ({'host': host, 'country_code': country}, {'route': 'DIRECT', 'generation': 0})):
                    for _ in range(2):
                        if country == 'US':
                            value = quota_refresh.load_rate_limits('claude', Account('fixture'), root=tmp, automatic_batch=batch)
                            self.assertEqual(value.five_hour_pct, 12)
                        else:
                            with self.assertRaises(gate.Skipped):
                                quota_refresh.load_rate_limits('claude', Account('fixture'), root=tmp, automatic_batch=batch)
                    self.assertEqual(len(received), expected)
                    self.assertNotIn('pause', Controls(Path(tmp) / 'state/upstream_controls').read('claude'))
            # Exercise the Python parent and inherited worker API against a real
            # loopback bridge. The ready check resolves locally and sends no traffic.
            original = batch.environment()
            strict = batch.renewal_environment()
            self.assertIsNotNone(strict)
            self.assertFalse(gate.check_renewal_route(original))
            self.assertTrue(gate.check_renewal_route(strict))
            self.assertEqual(len(received), 2)

            # Revoke the actual bridge scope between admission and the first
            # reader. A later scheduler pass must obtain its own admission.
            from datetime import datetime, timedelta
            from types import SimpleNamespace
            from agent_monitor import hub_config
            from agent_monitor.quota import quota_settings
            from agent_monitor.runtime import hub
            from agent_monitor.snapshots import exporter
            from parsers import accounts, claude_status, codex, codex_profiles

            class PreviousTick(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime.now(tz) - timedelta(seconds=120)

            admit = network_policy.admit_automatic
            def revoke(*args, **kwargs):
                admit(*args, **kwargs)
                bridge.stdin.write('invalidate\n')
                bridge.stdin.flush()
                with selectors.DefaultSelector() as poll:
                    poll.register(bridge.stdout, selectors.EVENT_READ)
                    self.assertTrue(poll.select(3), 'bridge invalidation timed out')
                    self.assertEqual(int(bridge.stdout.readline()), 1)

            def probe(host, route):
                generation = network_policy.observations(route)['generation']
                return {'host': host, 'country_code': 'SG'}, {'route': 'DIRECT', 'generation': generation}

            gate._cache = None
            with (mock.patch.object(gate, '_observed_probe', side_effect=probe) as probes,
                  mock.patch.object(exporter, 'ROOT', Path(tmp)), mock.patch.object(hub, 'ROOT', Path(tmp)),
                  mock.patch.object(hub_config, 'configuration', return_value={'quota_interval_seconds': 3600}),
                  mock.patch.object(accounts, 'claude_account', return_value=Account('fixture')),
                  mock.patch.object(accounts, 'codex_account', return_value=None),
                  mock.patch.object(claude_status, 'load_rate_limits', return_value=None),
                  mock.patch.object(codex, 'load_rate_limits', return_value=None),
                  mock.patch.object(codex_profiles, 'discover', return_value=[]),
                  mock.patch.object(codex_profiles, 'session_links',
                                    return_value=SimpleNamespace(errors=[], accepts_cached_quota=lambda _: True)),
                  mock.patch.object(quota_settings, 'read', return_value={'accounts': []})):
                def collect():
                    return exporter._rate_limits(refresh=True, scheduled=True, automatic=True)['claude']
                with mock.patch.object(gate, 'datetime', PreviousTick), \
                        mock.patch.object(network_policy, 'admit_automatic', side_effect=revoke):
                    stopped = collect()
                self.assertEqual(stopped['refresh_skip']['dispatch'], 'not_started')
                self.assertEqual(stopped['egress_recheck']['network_change'], 'dns')
                self.assertEqual((len(received), probes.call_count), (2, 2))
                with self.assertRaises(gate.Skipped):
                    batch.environment()
                self.assertTrue(hub.quota_due())
                self.assertFalse(hub.regular_quota_due())
                updated = collect()
                self.assertEqual(updated['egress_recheck']['outcome'], 'admitted')
                self.assertEqual(updated['five_hour_pct'], 12)
                self.assertEqual((len(received), probes.call_count), (3, 4))
                self.assertFalse(hub.quota_due())
                self.assertNotIn('pause', Controls(Path(tmp) / 'state/upstream_controls').read('claude'))
