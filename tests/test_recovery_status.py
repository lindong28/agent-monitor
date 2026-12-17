"""Readback never repeats provider work or mistakes old receipts for current state."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace
from agent_monitor import diagnostics
from agent_monitor.accounts.upstream_controls import Controls
from agent_monitor.quota import quota_recovery, quota_refresh, quota_sync
from agent_monitor.snapshots import exporter
from parsers import accounts


class RecoveryStatusTests(unittest.TestCase):
    def test_status_http_records_read_failure_without_exposing_exception_text(self):
        from agent_monitor import http_server as server
        handler = object.__new__(server.Handler)
        handler.path = "/api/quota-recovery?machine=self"
        handler._send_json = mock.Mock()
        machine = SimpleNamespace(name="fixture", is_self=True)
        error = FileNotFoundError("fixture-secret must not reach the response")
        with mock.patch.object(server.hub_reads, "origin", return_value=None), mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(by_name={"fixture": machine})), mock.patch.object(server.QUOTA_REFRESH, "recovery_status", side_effect=error), mock.patch.object(server.diagnostics.monitor, "record_failure") as record:
            handler._handle_request()
        record.assert_called_once_with("admission", error)
        self.assertEqual(handler._send_json.call_args.kwargs["status"], 503)
        self.assertNotIn("fixture-secret", str(handler._send_json.call_args))

    def test_failed_and_successful_attempts_survive_readback(self):
        for success, keep_pause in ((False, False), (False, True), (True, False)):
            with self.subTest(success=success, keep_pause=keep_pause), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                controls = Controls(root / 'state/upstream_controls')
                lease = controls.acquire('codex')
                lease.pause('original')
                lease.close()
                original = controls.read('codex')['pause']['id']
                request = dict(machine='fixture', account_id='a', account_label='a@example.test', pause_id=original)
                def query(*args, **kwargs):
                    lease = controls.acquire('codex', probe_pause_id=original)
                    kwargs['admitted_probe'].update(lease.state['pause']['probe_attempt'])
                    if not success and not keep_pause:
                        lease.pause('failed', failure={'stage':'quota_read', 'rpc_code':-32603})
                    lease.close()
                    if not success:
                        raise quota_refresh.RefreshError('fixture failure')
                    controls.resume('codex', original)
                    return {'account_id':'a'}
                with mock.patch.object(exporter, 'ROOT', root), \
                        mock.patch.object(exporter, 'exporter_version', return_value='fixture'), \
                        mock.patch.object(accounts, 'CODEX_AUTH', root / 'fixture/auth.json'), \
                        mock.patch.object(accounts, 'codex_account', return_value=accounts.Account('a', 'a@example.test')), \
                        mock.patch('agent_monitor.snapshots.generation.self_certified_host_identity', return_value='host'), \
                        mock.patch.object(quota_recovery.network_policy, 'child_environment', return_value={quota_recovery.network_policy.INTERNAL:'fixture'}), \
                        mock.patch.object(quota_recovery.network_policy, 'using_route'), \
                        mock.patch.object(quota_recovery.network_policy, 'observations', return_value={'coverage':'recent_connections_only', 'events':[]}), \
                        mock.patch('agent_monitor.quota.quota_service.recover_codex_quota', side_effect=query) as provider:
                    receipt = quota_recovery.local_recovery(request)
                    status = quota_recovery.local_status()
                    if not success:
                        before = (controls.root / 'codex.json').read_bytes()
                        replay = quota_recovery.local_recovery(request)
                        self.assertFalse(replay['ok'])
                        self.assertEqual(before, (controls.root / 'codex.json').read_bytes())
                self.assertEqual(provider.call_count, 1 if success else 2)
                self.assertEqual(receipt['ok'], success)
                self.assertNotIn('record_error', receipt)
                self.assertEqual(status['last_recovery']['request'], request)
                self.assertEqual(status['last_recovery']['ok'], success)
                self.assertEqual(status['pause'] is None, success)

    def test_reader_reports_only_the_probe_it_admitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            controls = Controls(root / 'state/upstream_controls')
            lease = controls.acquire('codex')
            lease.pause('original')
            lease.close()
            pause_id = controls.read('codex')['pause']['id']
            accepted, refused = {}, {}
            with mock.patch.object(quota_refresh, 'ROOT', root), \
                    mock.patch.object(quota_refresh.network_policy, 'child_environment', return_value={}), \
                    mock.patch.object(quota_refresh.subprocess, 'Popen', side_effect=OSError('fixture spawn failure')) as child:
                with self.assertRaises(OSError):
                    quota_refresh.load_rate_limits('codex', accounts.Account('a', 'a@example.test'),
                                                  probe_pause_id=pause_id, admitted_probe=accepted)
                with self.assertRaises(quota_refresh.RefreshError):
                    quota_refresh.load_rate_limits('codex', accounts.Account('a', 'a@example.test'),
                                                  probe_pause_id=pause_id, admitted_probe=refused)
            self.assertEqual(child.call_count, 1)
            self.assertEqual(accepted['id'], controls.read('codex')['pause']['probe_attempt']['id'])
            self.assertEqual(refused, {})

    def test_network_projection_is_bounded_and_retains_connection_failures(self):
        event = dict(target='https://user:password@host.test/path?token=secret',
                     route='PROXY 127.0.0.1:1234', result='proxy_connect_timeout',
                     at='2026-10-28T00:00:00Z', generation=2)
        value = diagnostics.safe_network({'coverage':'recent_connections_only', 'events':[event]*70})
        self.assertEqual(len(value['events']), 64)
        self.assertEqual(value['events'][0]['target'], 'https://host.test')
        self.assertEqual(value['events'][0]['result'], 'proxy_connect_timeout')
        self.assertEqual(value['events'][0]['generation'], 2)
        self.assertNotIn('secret', str(value))
        self.assertNotIn('password', str(value))
        for target, origin in [('https://auth.openai.com:8443/private','https://auth.openai.com:8443'),
                               ('https://auth.openai.com:443/path','https://auth.openai.com'),
                               ('http://[::1]:8080/path','http://[::1]:8080')]:
            with self.subTest(target=target):
                facts = diagnostics.safe_network({'coverage':'recent_connections_only','events':[{**event, 'target':target}]})
                self.assertEqual(facts['events'][0]['target'], origin)
        self.assertEqual(diagnostics.safe_network(None)['coverage'], 'unavailable')

    def test_receipt_requires_consumed_matching_probe_and_cannot_change_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            controls = Controls(Path(tmp))
            lease = controls.acquire('codex')
            lease.pause('original')
            lease.close()
            original = controls.read('codex')['pause']['id']
            value = {'request': {'pause_id': original}, 'ok': False}
            with self.assertRaises(RuntimeError):
                controls.record_recovery(value, attempt_id='not-admitted')
            lease = controls.acquire('codex', probe_pause_id=original)
            attempt_id = lease.state['pause']['probe_attempt']['id']
            lease.pause('failed')
            lease.close()
            before = controls.read('codex')['pause']
            value['pause_id'] = before['id']
            controls.record_recovery(value, attempt_id=attempt_id)
            saved = Controls(Path(tmp)).read('codex')['last_recovery']
            self.assertEqual({k: saved[k] for k in value}, value)
            self.assertEqual(saved['original_pause']['id'], original)
            self.assertEqual(controls.read('codex')['pause'], before)
            with self.assertRaises(RuntimeError):
                controls.record_recovery({'request': {'pause_id': 'stale'}, 'ok': True}, attempt_id=attempt_id)
            self.assertEqual(controls.read('codex')['last_recovery'], saved)
            with self.assertRaises(RuntimeError):
                controls.record_recovery({'request': {'pause_id': original}, 'ok': True}, attempt_id=attempt_id)
            with self.assertRaises(RuntimeError):
                controls.record_recovery(value, attempt_id='not-admitted')

    def test_incident_read_does_not_settle_an_interrupted_admission_on_owner_or_client(self):
        from contextlib import nullcontext
        import threading
        import requests
        from agent_monitor import http_server
        from agent_monitor.accounts import account_holds
        from agent_monitor.snapshots import generation
        from agent_monitor.views import hub_actions
        from scripts import verify_quota_updates as verifier

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            account = accounts.Account("workspace", "reader@example.test")
            local = account_holds.controls(root / "state", account.account_id, account.label)
            lease = local.acquire("codex")
            pause = lease.pause("fixture", failure={"account_fingerprint": quota_refresh.account_fingerprint("codex", account)})
            lease.close()
            shared = Controls(root / "state/upstream_controls")
            pending = shared.acquire("codex", account_preflight={"account": local.root.name, "pause_id": pause["id"]})
            trial = local.acquire("codex", probe_pause_id=pause["id"], upstream_lease=pending.state["active"]["id"])
            trial.close(completed=False)
            pending.close(completed=False)

            def snapshot():
                return [(store.root / "codex.json").read_bytes() for store in (shared, local)]

            original = snapshot()
            machine = SimpleNamespace(name="reader", is_self=True)
            owner = SimpleNamespace(admitted=[SimpleNamespace(host=machine.name, meta={"source_host_identity": "host"})])
            current = threading.local()

            class Client(http_server.Handler):
                def do_GET(self):
                    current.hub = url
                    super().do_GET()

            def isolated_session():
                session = requests.Session()
                session.trust_env = False
                return session

            with (mock.patch.object(http_server.hub_reads, "origin", side_effect=lambda: getattr(current, "hub", None)),
                  mock.patch.object(hub_actions.network_policy, "session", side_effect=isolated_session),
                  mock.patch.object(http_server.sync, "load_machine_config", return_value=SimpleNamespace(by_name={"reader":machine})),
                  mock.patch.object(generation, "generation_admission_snapshot", return_value=nullcontext(owner)),
                  mock.patch.object(generation, "self_certified_host_identity", return_value="host"),
                  mock.patch.object(exporter, "ROOT", root),
                  mock.patch.object(accounts, "CODEX_AUTH", root / "native/auth.json"),
                  mock.patch.object(accounts, "codex_account", return_value=account),
                  mock.patch("agent_monitor.quota.quota_service.recover_codex_quota") as provider,
                  http_server.ThreadingHTTPServer(("127.0.0.1", 0), http_server.Handler) as hub,
                  http_server.ThreadingHTTPServer(("127.0.0.1", 0), Client) as client):
                url = f"http://127.0.0.1:{hub.server_port}"
                threads = [threading.Thread(target=s.serve_forever, args=(.05,), daemon=True) for s in (hub, client)]
                for thread in threads:
                    thread.start()
                try:
                    for server in (hub, client):
                        status = verifier.read(server.server_port, "quota-recovery/incident?machine=reader")
                        self.assertTrue(status["active"])
                        self.assertNotIn("credential_path", status["account"])
                        self.assertEqual(status["machine"], "reader")
                        self.assertEqual(snapshot(), original)
                    # The ordinary recovery card can still repair a proven local interruption.
                    self.assertFalse(verifier.read(hub.server_port, "quota-recovery?machine=reader")["active"])
                    self.assertNotIn("active", local.read("codex"))
                    self.assertEqual(local.read("codex")["pause"]["id"], pause["id"])
                    self.assertTrue(all(a != b for a, b in zip(original, snapshot())))

                    # Check the owner before redaction, including the forwarded path.
                    failure = {"source_digest": "a" * 64, "native_source": True}
                    original_pause = {"id": "b" * 32, "failure": failure}
                    request = dict(machine="reader", profile="", account_id=account.account_id,
                                   account_label=account.label, pause_id=original_pause["id"], mode="renew_auth")
                    for location, conflict in (("a" * 64, False), ("c" * 64, True)):
                        receipt = dict(ok=True, request=dict(request, source_digest=location),
                                       original_pause=original_pause)
                        shared._save("codex", dict(version=1, last_recovery=receipt))
                        saved = snapshot()
                        for server in (hub, client):
                            status = verifier.read(server.server_port, "quota-recovery/incident?machine=reader")
                            actual = status["last_recovery"]
                            self.assertNotIn("source_digest", actual["request"])
                            self.assertEqual(actual.get("source_conflict", False), conflict)
                            self.assertEqual(snapshot(), saved)
                    provider.assert_not_called()
                finally:
                    for server in (client, hub):
                        server.shutdown()
                    for thread in threads:
                        thread.join(3)
                        self.assertFalse(thread.is_alive())

    def test_ssh_incident_read_cannot_fall_back_to_ordinary_status(self):
        machine = SimpleNamespace(name="reader", is_self=False, ssh_host="fixture")
        with mock.patch.object(quota_recovery.subprocess, "run", side_effect=quota_recovery.subprocess.CalledProcessError(2, "fixture")) as run:
            with self.assertRaises(quota_recovery.subprocess.CalledProcessError):
                quota_recovery.read_status(machine, incident=True)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-1], "~/.local/bin/agent-monitor quota-recover --status --incident")

    def test_incident_keeps_discovered_and_monitor_sources_separate(self):
        import json
        from agent_monitor import hub_config
        from agent_monitor.quota import codex_quota
        from agent_monitor.snapshots import generation
        from parsers import codex_profiles

        account = accounts.Account("workspace", "reader@example.test")
        pid = "08a22731-cf62-4843-bec0-64406d2ccc7a"
        for profile in ("monitor-test", "monitor-" + pid, "native"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                folder = root / "registry" / profile
                auth = folder / "codex/auth.json"
                auth.parent.mkdir(parents=True)
                auth.write_text("{}")
                (folder / "profile.json").write_text(json.dumps({"schema_version": 1, "name": profile,
                    "identity":{"subject":"fixture", "account_id":account.account_id, "email":account.label}}))
                other = root / "state/codex-accounts" / pid
                (other / "codex").mkdir(parents=True)
                (other / "codex/auth.json").write_text("{}")
                (other / "profile.json").write_text(json.dumps({"id":pid,"account_id":account.account_id,"email":account.label}))
                shared = Controls(root / "state/upstream_controls")
                failure = dict(account_profile=profile, source_digest=codex_quota.recovery_source_digest(auth),
                               account_fingerprint=quota_refresh.account_fingerprint("codex", account))
                lease = shared.acquire("codex")
                lease.pause("quotaRefreshFailed", failure=failure)
                lease.close()
                discover = codex_profiles.discover
                with (mock.patch.object(codex_profiles, "discover", side_effect=lambda: discover(root / "registry")),
                      mock.patch.object(exporter, "ROOT", root), mock.patch.object(hub_config, "is_hub", return_value=True),
                      mock.patch.object(generation, "self_certified_host_identity", return_value="host"),
                      mock.patch.object(accounts, "CODEX_AUTH", root / "native/auth.json"),
                      mock.patch.object(accounts, "codex_account", return_value=account),
                      mock.patch("agent_monitor.accounts.codex_accounts.Manager.current_record",
                                 side_effect=AssertionError("unexpected account reconciliation"))):
                    self.assertEqual(quota_recovery.local_status()["account"]["credential_path"], str(auth))
                    original = quota_recovery.local_status(incident=True)
                    self.assertEqual(original["account"]["source_kind"], "profile")
                    self.assertEqual(original["account"]["quota_profile"], profile)
                    if profile == "monitor-" + pid:
                        monitor = quota_recovery.local_status(incident=True, pause_scope="account", profile=profile)
                        self.assertEqual(monitor["account"]["source_kind"], "account")
                        self.assertEqual(monitor["account"]["quota_profile"], profile)

    def test_status_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = root / 'managed/codex/auth.json'
            auth.parent.mkdir(parents=True)
            auth.write_text('{}')
            controls = Controls(root / 'state/upstream_controls')
            lease = controls.acquire('codex')
            lease.pause('fixture')
            lease.close()
            before = (controls.root / 'codex.json').read_bytes()
            with mock.patch.object(exporter, 'ROOT', root), \
                    mock.patch.object(accounts, 'CODEX_AUTH', auth), \
                    mock.patch.object(accounts, 'codex_account', return_value=accounts.Account('workspace', 'a@example.test')), \
                    mock.patch('agent_monitor.snapshots.generation.self_certified_host_identity', return_value='host'), \
                    mock.patch('agent_monitor.network.network_policy.child_environment') as network, \
                    mock.patch('agent_monitor.quota.quota_service.recover_codex_quota') as provider:
                status = quota_recovery.local_status()
            self.assertEqual(status['account']['account_label'], 'a@example.test')
            self.assertEqual(status['account']['credential_path'], str(auth))
            self.assertEqual(status['pause']['id'], controls.read('codex')['pause']['id'])
            self.assertEqual(status['source_host_identity'], 'host')
            self.assertIsNone(status['last_recovery'])
            self.assertEqual(before, (controls.root / 'codex.json').read_bytes())
            network.assert_not_called()
            provider.assert_not_called()

    def test_status_rejects_unadmitted_or_mismatched_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = quota_sync.Manager(Path(tmp)/'quota.json')
            machine = SimpleNamespace(name='fixture', ssh_host='fixture', is_self=False)
            current = SimpleNamespace(host='fixture', meta={'source_host_identity':'expected'})
            admission = mock.MagicMock()
            admission.__enter__.return_value = SimpleNamespace(admitted=[current])
            with mock.patch('agent_monitor.snapshots.generation.generation_admission_snapshot', return_value=admission), \
                    mock.patch.object(quota_recovery, 'read_status', return_value={'source_host_identity':'wrong'}) as read:
                with self.assertRaises(ValueError):
                    manager.recovery_status(machine)
                admission.__enter__.return_value = SimpleNamespace(admitted=[])
                read.reset_mock()
                with self.assertRaises(ValueError):
                    manager.recovery_status(machine)
                read.assert_not_called()
