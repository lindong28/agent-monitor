import ssl
import subprocess
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import requests
from urllib3.exceptions import MaxRetryError, ProtocolError, ReadTimeoutError, SSLError as BodySSLError
from agent_monitor.network import account_egress as egress
from agent_monitor.network import client_network


class EgressTests(unittest.TestCase):
    def setUp(self):
        egress._cache.clear()
        self.addCleanup(egress._cache.clear)

    def test_trace_keeps_target_ip_and_country_separate(self):
        for ip, country in [('1.1.1.1', 'US'), ('8.8.8.8', 'CN'), ('2606:4700:4700::1111', 'SG')]:
            with self.subTest(ip=ip):
                result = egress.parse_trace(f'h=chatgpt.com\nip={ip}\nloc={country}\n'.encode(), 'chatgpt.com')
                self.assertEqual((result['ip'], result['country_code']), (ip, country))
        for body in [b'<html>challenge</html>', b'h=other.example\nip=1.1.1.1\nloc=CN',
                     b'h=chatgpt.com\nip=127.0.0.1\nloc=CN', b'h=chatgpt.com\nip=broken\nloc=CN',
                     b'h=chatgpt.com\nip=1.1.1.1\nip=8.8.8.8\nloc=CN']:
            with self.assertRaises((ValueError, KeyError)):
                egress.parse_trace(body, 'chatgpt.com')
        self.assertIsNone(egress.parse_trace(b'h=chatgpt.com\nip=1.1.1.1\nloc=XX', 'chatgpt.com')['country_code'])

    def test_probe_uses_shared_policy_without_credentials_or_redirects(self):
        response = mock.MagicMock(status_code=200, headers={})
        response.raw.read.return_value = b'h=chatgpt.com\nip=1.1.1.1\nloc=CN\n'
        response.__enter__.return_value = response
        client = mock.MagicMock()
        client.get.return_value = response
        client.__enter__.return_value = client
        with mock.patch.object(egress.network_policy, 'session', return_value=client):
            result = egress.probe('chatgpt.com')
        self.assertEqual(result['country_code'], 'CN')
        args, kw = client.get.call_args
        self.assertEqual(args, ('https://chatgpt.com/cdn-cgi/trace',))
        self.assertFalse(kw['allow_redirects'])
        self.assertEqual(kw['headers'], {'Accept-Encoding': 'identity'})
        self.assertNotIn('auth', kw)
        self.assertEqual(client.get.call_count, 1)

    def test_http_refusal_retry_after_and_timeout_remain_unknown(self):
        for code, delay in [(302, '75'), (429, '120'), (403, 'invalid')]:
            response = mock.MagicMock(status_code=code, headers={'Retry-After': delay})
            response.__enter__.return_value = response
            client = mock.MagicMock(); client.__enter__.return_value = client; client.get.return_value = response
            with mock.patch.object(egress.network_policy, 'session', return_value=client):
                result = egress.probe('chatgpt.com')
            self.assertIsNone(result['ip']); self.assertIn(str(code), result['error'])
            self.assertEqual(result.get('retry_after_seconds'), int(delay) if delay.isdecimal() else None)
            response.raw.read.assert_not_called()
        client.get.side_effect = requests.Timeout('SECRET')
        with mock.patch.object(egress.network_policy, 'session', return_value=client):
            self.assertNotIn('SECRET', str(egress.probe('chatgpt.com')))

    def test_child_budget_and_internal_failure_do_not_leak(self):
        with mock.patch.object(egress.subprocess, 'run', side_effect=subprocess.TimeoutExpired('SECRET', 15)) as run:
            result = egress._run_probe('chatgpt.com', {'SAFE': 'env'})
        self.assertIn('15秒', result['error']); self.assertNotIn('SECRET', str(result))
        self.assertEqual(run.call_args.kwargs['timeout'], 15)

    def test_probe_reports_the_observed_timeout_stage(self):
        for exc, received_headers, evidence in [
            (requests.ConnectTimeout("SECRET"), False, "建立连接超时"),
            (requests.ReadTimeout("SECRET"), False, "未取得 HTTP 响应头"),
            (ReadTimeoutError(None, "SECRET", "timeout"), True, "HTTP 200"),
        ]:
            with self.subTest(evidence=evidence):
                client = mock.MagicMock()
                client.__enter__.return_value = client
                response = mock.MagicMock(status_code=200)
                response.__enter__.return_value = response
                if received_headers:
                    client.get.return_value = response
                    response.raw.read.side_effect = exc
                else:
                    client.get.side_effect = exc
                with mock.patch.object(egress.network_policy, "session", return_value=client):
                    result = egress.probe("chatgpt.com")
                self.assertIn(evidence, result["error"])
                self.assertNotIn("SECRET", str(result))
                self.assertIsNone(result["ip"])
                self.assertIsNone(result["country_code"])
                client.get.assert_called_once()

    def test_probe_preserves_safe_transport_stages_without_retrying(self):
        secret = "https://user:SECRET@192.0.2.7/trace?token=SECRET"
        cases = [
            (requests.exceptions.SSLError(MaxRetryError(None, secret, BodySSLError(ssl.SSLEOFError(8, secret)))),
             False, "TLS 连接意外关闭"),
            (requests.exceptions.SSLError(BodySSLError(ssl.SSLCertVerificationError(1, secret))),
             False, "TLS 证书验证失败"),
            (requests.exceptions.SSLError(secret), False, "TLS 连接失败"),
            (requests.exceptions.ProxyError(secret), False, "代理连接或隧道失败"),
            (requests.ConnectionError(secret), False, "连接中断或无法建立"),
            (BodySSLError(secret), True, "正文时 TLS 失败"),
            (ProtocolError(secret), True, "正文传输中断或不完整"),
        ]
        for host in egress.TARGETS:
            for exc, received_headers, evidence in cases:
                with self.subTest(host=host, kind=type(exc).__name__, headers=received_headers):
                    client = mock.MagicMock(); client.__enter__.return_value = client
                    response = mock.MagicMock(status_code=200, headers={})
                    response.__enter__.return_value = response
                    if received_headers:
                        client.get.return_value = response
                        response.raw.read.side_effect = exc
                    else:
                        client.get.side_effect = exc
                    with mock.patch.object(egress.network_policy, "session", return_value=client):
                        result = egress.probe(host)
                    self.assertIn(evidence, result["error"])
                    self.assertIn("已收到 HTTP 200" if received_headers else "未取得 HTTP 响应头", result["error"])
                    for sensitive in ("SECRET", "192.0.2.7", "token=", "user:"):
                        self.assertNotIn(sensitive, str(result))
                    self.assertEqual((result["ip"], result["country_code"]), (None, None))
                    self.assertEqual(result["host"], host)
                    client.get.assert_called_once()
                    if received_headers:
                        response.raw.read.assert_called_once_with(8193, decode_content=False)

    def test_concurrent_previews_share_success_and_failure_cache(self):
        calls = []
        def probe(host, env):
            calls.append(host); time.sleep(.02)
            result = egress.unknown(host, 'fixture failure')
            if host == 'chatgpt.com':
                result.update(ip='1.1.1.1', country_code='US', error=None)
            else:
                result['retry_after_seconds'] = 120
            return result
        with mock.patch.object(egress.network_policy, 'child_environment', return_value={}),\
                mock.patch.object(egress, '_run_probe', side_effect=probe):
            with ThreadPoolExecutor(max_workers=2) as pool:
                reports = list(pool.map(lambda _: egress.preview(), range(2)))
            self.assertCountEqual(calls, list(egress.TARGETS))
            self.assertEqual(reports[0]['targets'][0]['observed_at'], reports[1]['targets'][0]['observed_at'])
            self.assertCountEqual([all(x['cached'] for x in r['targets']) for r in reports], [False, True])
            self.assertIsNone(reports[1]['targets'][1]['ip'])
            deadline, data = egress._cache['chatgpt.com']
            egress._cache['chatgpt.com'] = (time.monotonic() - 1, data)
            report = egress.preview()
            self.assertEqual(calls.count('chatgpt.com'), 2)
            self.assertEqual(calls.count('auth.openai.com'), 1)
            self.assertTrue(report['targets'][1]['cached'])
            self.assertGreater(report['targets'][1]['retry_after_seconds'], 60)

    def test_device_preview_rejects_cache_after_generation_or_visible_route_change(self):
        route = client_network.Route('fixture')
        self.addCleanup(route.close)
        routes = {'https://' + host: 'DIRECT' for host in egress.TARGETS}
        observation = {'generation': 1, 'routes': routes, 'events': [
            {'target': origin, 'route': 'DIRECT', 'result': 'connected', 'generation': 1}
            for origin in routes]}
        route.observe = mock.Mock(side_effect=lambda **_: observation)
        with mock.patch.object(egress, '_run_probe', side_effect=lambda host, env: egress.unknown(host, 'unknown region')) as probe:
            report = egress.preview(route)
            self.assertEqual(report['routes'], routes)
            self.assertEqual(report['generation'], 1)
            self.assertTrue(all(item['ip'] is None for item in report['targets']))
            for update in ({'generation': 2}, {'routes': {key: 'PROXY 127.0.0.1:1234' for key in routes}}):
                with self.subTest(update=update):
                    route.observe.return_value = dict(observation, **update)
                    route.observe.side_effect = None
                    with self.assertRaises(client_network.NetworkError):
                        egress.preview(route)
            self.assertEqual(probe.call_count, 2, 'route changes must not bypass the 60-second probe cooldown')

    def test_device_preview_rejects_missing_actual_connection_or_mid_probe_generation_change(self):
        for after in ({'generation': 2}, {'events': []}):
            route = client_network.Route('fixture')
            self.addCleanup(route.close)
            routes = {'https://' + host: 'DIRECT' for host in egress.TARGETS}
            observation = {'generation': 1, 'routes': routes, 'events': [
                {'target': origin, 'route': 'DIRECT', 'result': 'connected', 'generation': 1}
                for origin in routes]}
            route.observe = mock.Mock(side_effect=[observation, dict(observation, **after)])
            with mock.patch.object(egress, '_run_probe', side_effect=lambda host, env: egress.unknown(host, 'unknown')):
                with self.assertRaises(client_network.NetworkError) as error:
                    egress.preview(route)
                self.assertEqual(error.exception.reason, "route_changed" if "generation" in after else "observation_unavailable")
                self.assertEqual(error.exception.retry_after_seconds, 60)

    @mock.patch.object(time, "monotonic")
    def test_one_use_confirmation_waits_only_for_invalid_targets_and_never_replays(self, clock):
        # Give the route and its probes one clock with exact whole-second offsets.
        now = 1024.0
        for change_both in (False, True):
            clock.return_value = now
            route = client_network.Route("isolated")
            self.addCleanup(route.close)
            routes = {origin: "DIRECT" for origin in client_network.PREVIEW_ORIGINS}
            def observe(**options):
                return dict(generation=1, routes=routes.copy(), events=[
                    dict(target=k, route=v, generation=1, result="connected") for k, v in routes.items()])
            def probe(host, env):
                return dict(egress.unknown(host, "example"), retry_after_seconds=90 if host == egress.TARGETS[1] else 0)
            route.observe = mock.Mock(side_effect=observe)
            with mock.patch.object(egress, "_run_probe", side_effect=probe) as run:
                scope = ["workstation", "workspace", "member@example.test"]
                action = "quota-auth-recovery"
                def issue():
                    return route.issue(scope, "pause", action, preview=egress.preview(route))
                def consume(ticket):
                    return route.consume(ticket, scope, "pause", action)
                consume(issue())
                token = issue()
                origins = client_network.PREVIEW_ORIGINS
                routes[origins[0]] = "new proxy"
                delay = 90 if change_both else 60
                if change_both:
                    routes[origins[1]] = "other proxy"
                clock.return_value = now + 6.1
                with self.assertRaises(client_network.NetworkError) as failure:
                    consume(token)
                self.assertEqual(failure.exception.reason, "route_changed")
                self.assertEqual(failure.exception.retry_after_seconds, delay - 6)
                with self.assertRaises(client_network.NetworkError) as replay:
                    consume(token)
                self.assertEqual(replay.exception.reason, "confirmation_invalid")
                for offset in (16, 27):
                    clock.return_value = now + offset
                    with self.assertRaises(client_network.NetworkError) as blocked:
                        issue()
                    self.assertEqual((blocked.exception.reason, blocked.exception.retry_after_seconds),
                                     ("probe_cooldown", delay - offset))
                self.assertEqual(run.call_count, 2)
                clock.return_value = now + delay
                token = issue()
                self.assertEqual(run.call_count, 4 if change_both else 3)
                consume(token)
                token = issue()
                route.observe.side_effect = client_network.NetworkError("could not observe")
                with self.assertRaises(client_network.NetworkError) as observation:
                    consume(token)
                self.assertEqual(observation.exception.reason, "observation_unavailable")
                self.assertEqual(observation.exception.retry_after_seconds, 0)
                route.observe.side_effect = observe
                consume(issue())
                self.assertEqual(run.call_count, 4 if change_both else 3)
