"""Explicit auth recovery with synthetic credentials and an in-memory RPC peer."""
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
from unittest import mock

from agent_monitor.quota import codex_quota as quota, quota_recovery
from agent_monitor.quota.quota_refresh import RefreshError
from parsers.codex_profiles import discover as discover_profiles


def run_commit_until_exit(case, profile, operation, pause, route, at):
    command = [sys.executable, str(Path(__file__).parent / "fixtures/interrupt_quota_commit.py"),
               str(case.manager.root), profile, operation, pause, route, at]
    with mock.patch.object(subprocess, "Popen", case.real_popen):
        result = subprocess.run(command, timeout=10, env={**os.environ, "TMPDIR": str(case.root)})
    case.assertEqual(result.returncode, {"before-publication": 51, "after-settlement": 52,
                                         "before-shared-release": 53, "before-account-release": 54, "after-peer-close": 55,
                                         "before-local-probe": 56, "before-handoff": 57, "after-handoff": 58}[at])


class AuthRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.auth = Path(self.temp.name) / "auth.json"
        self.write_auth("before")
        self.calls = []
        self.recovery = {}
        self.changed = True
        self.wrong_identity = False
        self.refresh_error = False
        self.quota_error = False

    def write_auth(self, access, email="one@example.test", refresh=True):
        claim = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
        tokens = {"account_id": "workspace", "id_token": "fixture." + claim + ".fixture", "access_token": access}
        if refresh:
            tokens["refresh_token"] = "synthetic-refresh"
        self.auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": tokens}))

    def request(self, method, params):
        self.calls.append((method, params))
        if method == "account/read":
            if self.changed:
                self.write_auth("after", "other@example.test" if self.wrong_identity else "one@example.test")
            if self.refresh_error:
                raise RefreshError("routing failed", failure={"stage": "account_check", "kind": "rpc_error", "rpc_code": -32603})
            return {"account": {"type": "chatgpt", "email": "one@example.test"}}
        if self.quota_error:
            raise RefreshError("still refused", failure={"stage": "quota_read", "kind": "rpc_error", "http_status": 401, "upstream_code": "token_revoked"})
        return {"accountId": "workspace", "rateLimits": {"primary": {"windowDurationMins": 300, "usedPercent": 17}}}

    def read(self):
        return quota.read_bound(self.request, self.auth, "workspace", "one@example.test",
                                renew_auth=True, recovery=self.recovery)

    def test_two_separate_repairs_use_new_credentials_then_one_quota_each(self):
        for _ in range(2):
            self.write_auth("before")
            self.assertEqual(self.read()["five_hour_used_pct"], 17)
        self.assertEqual([method for method, _ in self.calls], ["account/read", "account/rateLimits/read"] * 2)
        self.assertTrue(all(params == {"refreshToken": True} for method, params in self.calls if method == "account/read"))
        self.assertEqual(self.recovery["outcome"], "quota_confirmed")
        self.assertNotIn("synthetic-refresh", json.dumps(self.recovery))

    def test_returned_account_without_new_credentials_never_queries_quota(self):
        self.changed = False
        with self.assertRaises(quota.ReadingError):
            self.read()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.recovery["outcome"], "no_new_credentials")

    def test_routing_rpc_failure_after_credential_change_preserves_progress(self):
        self.refresh_error = True
        self.assertEqual(self.read()["five_hour_used_pct"], 17)
        self.assertEqual(self.recovery["refresh_failure"]["rpc_code"], -32603)
        self.assertEqual(len(self.calls), 2)

    def test_changed_identity_and_missing_refresh_credentials_refuse_quota(self):
        self.wrong_identity = True
        with self.assertRaises(quota.ReadingError):
            self.read()
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()
        self.write_auth("before", refresh=False)
        with self.assertRaises(quota.ReadingError):
            self.read()
        self.assertEqual(self.calls, [])

    def test_refused_quota_does_not_refresh_again(self):
        self.quota_error = True
        with self.assertRaises(RefreshError):
            self.read()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.recovery["outcome"], "quota_failed")

    def test_normal_read_keeps_one_rpc(self):
        quota.read_bound(self.request, self.auth, "workspace", "one@example.test")
        self.assertEqual(self.calls, [("account/rateLimits/read", {})])

    def test_new_mode_is_distinct_from_old_approval_scope(self):
        old = {"machine": "fixture", "account_id": "workspace", "account_label": "one@example.test",
               "pause_id": "a" * 32, "profile": "monitor-fixture"}
        new = {**old, "mode": "renew_auth"}
        self.assertEqual(quota_recovery.validate_request(new), new)
        self.assertNotEqual(quota_recovery.approval_scope(old), quota_recovery.approval_scope(new))
        for mode in (True, "unknown", None):
            with self.assertRaises(ValueError):
                quota_recovery.validate_request({**old, "mode": mode})


class NativeAuthRecoveryTests(unittest.TestCase):
    setUp = AuthRecoveryTests.setUp
    write_auth = AuthRecoveryTests.write_auth

    def run_native(self, *, slow=False, noisy=False, fail_initialize=False, refusal=None, managed=True):
        from agent_monitor.quota import quota_refresh
        self.script = Path(self.temp.name) / "fixture-codex"
        self.script.write_text("#!" + sys.executable + "\n" + '''import json,os,sys,time
from pathlib import Path
home=Path(os.environ['CODEX_HOME'])
if os.environ.get('NOISY_AUTH_FIXTURE'):
 sys.stderr.write('fixture refresh detail: '+json.loads((home/'auth.json').read_text())['tokens']['access_token']+'\\n'+'x'*200000);sys.stderr.flush()
for line in sys.stdin:
 m=json.loads(line)
 with (home/'calls.jsonl').open('a') as f:f.write(json.dumps(m)+'\\n')
 if 'id' not in m:continue
 method=m.get('method')
 if method=='initialize' and os.environ.get('FAIL_AUTH_INITIALIZE'):
  print(json.dumps({'id':m['id'],'error':{'code':-32603,'message':'fixture initialize failed'}}),flush=True);continue
 if method=='account/read':
  auth=json.loads((home/'auth.json').read_text());auth['tokens']['access_token']='after';(home/'auth.json').write_text(json.dumps(auth))
  if os.environ.get('SLOW_AUTH_FIXTURE'):time.sleep(.3)
  result={'account':{'type':'chatgpt','email':'one@example.test'}}
 elif method=='account/rateLimits/read':
  if os.environ.get('AUTH_REFUSAL'):
   code=os.environ['AUTH_REFUSAL']
   body=json.dumps({'error':{'code':code}})
   prefix='body=' if code=='body_only' else 'failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed: 401 Unauthorized; content-type=application/json; body='
   print(json.dumps({'id':m['id'],'error':{'code':-32603,'message':prefix+body}}),flush=True);continue
  if os.environ.get('SLOW_AUTH_FIXTURE'):time.sleep(.3)
  result={'accountId':'workspace','rateLimits':{'primary':{'windowDurationMins':300,'usedPercent':17}}}
 else:result={}
 print(json.dumps({'id':m['id'],'result':result}),flush=True)
''')
        self.script.chmod(0o700)
        real_popen = subprocess.Popen
        self.processes = []
        def spawn(command, **kwargs):
            self.command = command
            self.child_env = kwargs['env'].copy()
            if slow:
                kwargs['env']['SLOW_AUTH_FIXTURE'] = '1'
            if noisy:
                kwargs['env']['NOISY_AUTH_FIXTURE'] = '1'
            if refusal:
                kwargs['env']['AUTH_REFUSAL'] = refusal
            if fail_initialize:
                kwargs['env']['FAIL_AUTH_INITIALIZE'] = '1'
            process = real_popen(command, **kwargs)
            self.processes.append(process)
            return process
        with mock.patch.object(quota_refresh.Path, "home", return_value=Path(self.temp.name)), \
                mock.patch.object(quota_refresh.shutil, "which", return_value=str(self.script)), \
                mock.patch.object(quota_refresh.subprocess, "Popen", side_effect=spawn), \
                mock.patch.object(quota_refresh.network_policy, "endpoint", return_value="http://agent-monitor:fixture@127.0.0.1:9"), \
                mock.patch.object(quota_refresh, "CODEX_RPC_SECONDS", .5 if slow else 28):
            return quota_refresh._codex({"account_id": "workspace", "label": "one@example.test",
                "codex_home": str(self.auth.parent), "renew_auth": True,
                "managed_auth": managed, "source_digest": quota.recovery_source_digest(self.auth),
                "auth_failure": {"kind": "rpc_error", "stage": "quota_read", "http_status": 401, "upstream_code": "token_revoked"}}, recovery=self.recovery)

    def test_native_refusal_proof_requires_exact_transport_and_bound_credential(self):
        for code in ("token_expired", "token_revoked", "body_only", "unknown"):
            with self.subTest(code=code):
                self.write_auth("before")
                with self.assertRaises(RefreshError) as raised:
                    self.run_native(refusal=code)
                proof = getattr(raised.exception, "account_quota_rejection", None)
                if code in ("token_expired", "token_revoked"):
                    self.assertEqual(proof, quota.credential_digest(self.auth))
                    self.assertEqual(raised.exception.failure["http_status"], 401)
                    self.assertEqual(raised.exception.failure["upstream_code"], code)
                else:
                    self.assertIsNone(proof)

    def test_native_transport_uses_unique_ids_and_file_credentials(self):
        self.assertEqual(self.run_native().five_hour_pct, 17)
        calls = [json.loads(line) for line in (self.auth.parent / "calls.jsonl").read_text().splitlines()]
        requests = [call for call in calls if "id" in call]
        self.assertEqual([call['method'] for call in requests], ['initialize', 'account/read', 'account/rateLimits/read'])
        self.assertEqual(len({call['id'] for call in requests}), 3)
        self.assertIn('cli_auth_credentials_store="file"', self.command)
        self.assertIn('forced_login_method="chatgpt"', self.command)
        self.assertNotIn('client_diagnostics', self.recovery)
        self.assertEqual(requests[-1]['params'], {'excludeResetCreditDetails': True})
        self.assertEqual(self.recovery['initial_failure']['http_status'], 401)
        self.assertTrue(all(process.poll() is not None for process in self.processes))

    def test_native_managed_recovery_excludes_ambient_auth_and_keeps_route(self):
        names = ('CODEX_ACCESS_TOKEN', 'CODEX_API_KEY', 'OPENAI_API_KEY',
                 'OPENAI_BASE_URL', 'CODEX_HOME')
        for present in (False, True):
            with self.subTest(ambient_auth=present), mock.patch.dict(os.environ):
                for name in names:
                    os.environ.pop(name, None)
                if present:
                    os.environ.update({name: 'synthetic-alternate' for name in names})
                self.write_auth('before')
                self.assertEqual(self.run_native().five_hour_pct, 17)
                for name in names[:-1]:
                    self.assertNotIn(name, self.child_env)
                self.assertEqual(self.child_env['CODEX_HOME'], str(self.auth.parent))
                self.assertEqual(self.child_env['HOME'], str(self.auth.parent.parent / 'home'))
                self.assertEqual(self.child_env['AGENT_MONITOR_PROXY_INTERNAL'],
                                 'http://agent-monitor:fixture@127.0.0.1:9')

    def test_existing_file_recovery_keeps_owning_home_and_excludes_oauth_overrides(self):
        names = ('CODEX_ACCESS_TOKEN', 'CODEX_API_KEY', 'OPENAI_API_KEY',
                 'CODEX_REFRESH_TOKEN_URL_OVERRIDE', 'CODEX_APP_SERVER_LOGIN_CLIENT_ID')
        for present in (False, True):
            with self.subTest(ambient_auth=present), mock.patch.dict(os.environ):
                for name in names:
                    os.environ.pop(name, None)
                if present:
                    os.environ.update({name: 'synthetic-alternate' for name in names})
                self.write_auth('before')
                self.assertEqual(self.run_native(managed=False).five_hour_pct, 17)
                self.assertEqual(self.child_env['HOME'], self.temp.name)
                self.assertEqual(self.child_env['CODEX_HOME'], str(self.auth.parent))
                self.assertNotIn('forced_login_method="chatgpt"', self.command)
                self.assertTrue(all(name not in self.child_env for name in names))
                self.assertEqual(self.child_env['AGENT_MONITOR_PROXY_INTERNAL'],
                                 'http://agent-monitor:fixture@127.0.0.1:9')

    def test_file_recovery_refuses_nonstandard_provenance_before_spawn(self):
        from agent_monitor.quota import quota_refresh
        cases = [None, {'issuer': 'https://auth.openai.com', 'client_id': 'app_EMoamEEZ73f0CkXaXp7hrann'},
                 {'issuer': 'https://other.test', 'client_id': 'app_EMoamEEZ73f0CkXaXp7hrann'},
                 {'issuer': 'https://auth.openai.com', 'client_id': 'other'}, {}, 'invalid']
        for index, provenance in enumerate(cases):
            with self.subTest(provenance=index):
                self.write_auth('before')
                auth = json.loads(self.auth.read_text())
                auth['tokens']['oauth_provenance'] = provenance
                self.auth.write_text(json.dumps(auth))
                if index < 2:
                    quota.file_auth_recovery_preflight(self.auth)
                else:
                    with mock.patch.object(quota_refresh.subprocess, 'Popen') as spawn, \
                            mock.patch.object(quota_refresh.network_policy, 'child_environment', return_value={}):
                        with self.assertRaises(quota_refresh.LocalUnavailable):
                            quota_refresh._codex({'account_id': 'workspace', 'label': 'one@example.test',
                                'codex_home': str(self.auth.parent), 'renew_auth': True,
                                'source_digest': quota.recovery_source_digest(self.auth)}, recovery={})
                    spawn.assert_not_called()


    def test_native_phases_share_deadline_and_child_is_reaped(self):
        with self.assertRaises(RefreshError) as caught:
            self.run_native(slow=True)
        self.assertEqual(caught.exception.failure['kind'], 'timeout')
        self.assertTrue(all(process.poll() is not None for process in self.processes))

    def test_bounded_client_diagnostics_do_not_block_or_expose_credentials(self):
        self.assertEqual(self.run_native(noisy=True).five_hour_pct, 17)
        excerpt = self.recovery['client_diagnostics']
        self.assertIn('fixture refresh detail:', excerpt)
        self.assertNotIn('before', excerpt)
        self.assertLessEqual(len(excerpt), 512)
        self.assertEqual(quota.safe_auth_recovery(self.recovery)['client_diagnostics'], excerpt)
        self.assertTrue(all(process.poll() is not None for process in self.processes))

    def test_client_excerpt_redacts_cross_chunk_and_truncation_boundaries(self):
        from agent_monitor.quota.quota_refresh import _safe_client_excerpt
        secret = 'synthetic-secret-' + 'z' * 100
        for size in (len(secret), 30):
            with self.subTest(retained_secret_bytes=size):
                self.assertNotIn('synthetic-secret', _safe_client_excerpt(
                    'refresh detail: ' + secret[:size], [secret], truncated=size < len(secret)))

    def test_initialize_failure_and_noisy_timeout_keep_first_cause_and_cleanup(self):
        for initialize in (True, False):
            with self.subTest(initialize_failure=initialize), self.assertRaises(RefreshError):
                self.run_native(noisy=True, fail_initialize=initialize, slow=not initialize)
            self.assertEqual(self.recovery['initial_failure']['http_status'], 401)
            self.assertIn('fixture refresh detail:', self.recovery['client_diagnostics'])
            self.assertNotIn('before', self.recovery['client_diagnostics'])
            self.assertTrue(all(process.poll() is not None for process in self.processes))


class RecoveryApprovalTests(unittest.TestCase):
    def test_existing_source_digest_survives_http_adapter_and_one_time_approval(self):
        import io
        from email.message import Message
        from types import SimpleNamespace
        from agent_monitor import http_server as server
        from agent_monitor.network.client_network import ApprovalStore
        machine = SimpleNamespace(name='fixture-owner')
        for profile in ('', 'existing'):
            with self.subTest(profile=profile):
                request = dict(machine=machine.name, account_id='workspace', account_label='one@example.test',
                    profile=profile, pause_id='a' * 32, mode='renew_auth', source_digest='b' * 64)
                approvals = ApprovalStore()
                manager = mock.MagicMock()
                manager.recovery_scope.return_value.__enter__.return_value = True
                manager.recover.return_value = ({'ok': True}, 200)
                def post(payload):
                    raw = json.dumps(payload).encode()
                    handler = object.__new__(server.Handler)
                    handler.headers = Message()
                    handler.headers['Content-Length'] = str(len(raw))
                    handler.headers['Content-Type'] = 'application/json'
                    handler.rfile = io.BytesIO(raw)
                    handler._send_json = mock.Mock()
                    handler._handle_quota_recovery()
                    return handler._send_json.call_args.kwargs['status']
                scope = quota_recovery.approval_scope(request)
                with mock.patch.object(server, 'UPSTREAM_APPROVALS', approvals), \
                        mock.patch.object(server, 'QUOTA_REFRESH', manager), \
                        mock.patch.object(server.sync, 'load_machine_config', return_value=SimpleNamespace(by_name={machine.name: machine})):
                    valid = approvals.issue('quota-auth-recovery', scope, request['pause_id'])
                    missing = dict(request)
                    del missing['source_digest']
                    self.assertEqual(post({**missing, 'confirmation': valid}), 400)
                    self.assertEqual(post({**request, 'source_digest': 'c' * 64, 'confirmation': valid}), 409)
                    old = approvals.issue('quota-recovery', scope[:-2], request['pause_id'])
                    self.assertEqual(post({**request, 'confirmation': old}), 409)
                    manager.recover.assert_not_called()
                    valid = approvals.issue('quota-auth-recovery', scope, request['pause_id'])
                    self.assertEqual(post({**request, 'confirmation': valid}), 200)
                    manager.recover.assert_called_once_with(machine, request)
                    self.assertEqual(post({**request, 'confirmation': valid}), 409)

    def test_reauthorization_has_distinct_confirmation_and_original_task_scope(self):
        self.assert_async_confirmation('reauthorize')

    def test_saved_credential_confirmation_binds_generation_and_cannot_replay(self):
        self.assert_async_confirmation('verify_login')

    def assert_async_confirmation(self, mode):
        import http.client
        import threading
        from types import SimpleNamespace
        from agent_monitor import http_server as server
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.network.client_network import ApprovalStore, Route
        machine=SimpleNamespace(name='fixture-owner',is_self=True)
        request={'machine':'fixture-owner','account_id':'workspace','account_label':'One@Example.test',
            'profile':'monitor-11111111-1111-4111-8111-111111111111','pause_id':'f'*32,
            'mode':mode,'operation_id':'22222222-2222-4222-8222-222222222222'}
        if mode == 'verify_login':
            request.update(pause_scope='account', source_digest='a'*64, credential_digest='b'*64)
        binding={k:request[k] for k in ('pause_id','operation_id','account_id','account_label')}
        if mode == 'verify_login':
            binding.update({k:request[k] for k in ('pause_scope','source_digest','credential_digest')})
        binding['account_label']=binding['account_label'].casefold()
        quota_manager=mock.MagicMock()
        quota_manager.recovery_scope.return_value.__enter__.return_value=True
        key = 'credential_recovery' if mode == 'verify_login' else 'login_recovery'
        quota_manager.recovery_status.return_value={'source_host_identity':'fixture-host','account':{key:binding,'quota_profile':request['profile']}}
        manager=mock.Mock();manager.start_reauthorization.return_value={'operation':{'stage':'queued'}}
        approvals=ApprovalStore();scope=quota_recovery.approval_scope(request)
        context={"operation_id":request["operation_id"],"device":None,"quota_batch_id":None,"preview":None}
        route=Route("fixture device")
        self.addCleanup(route.close)
        connection={"id":route.id,"capability":route.browser}
        expected={"pause_id":request["pause_id"],"network_context":context}
        with mock.patch.object(server,'UPSTREAM_APPROVALS',approvals), \
             mock.patch.object(server,'QUOTA_REFRESH',quota_manager), \
             mock.patch.object(ca,'manager',manager), \
             mock.patch.object(quota_recovery,'managed_network_context',return_value=context), \
             mock.patch.object(server.client_network.hub,'browser_route',return_value=route), \
             mock.patch.object(server.hub,'enabled',return_value=False), \
             mock.patch.object(server.hub,'is_hub',return_value=True), \
             mock.patch.object(server.sync,'load_machine_config',return_value=SimpleNamespace(by_name={'fixture-owner':machine})):
            httpd=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
            thread=threading.Thread(target=httpd.serve_forever);thread.start()
            def post(token):
                conn=http.client.HTTPConnection('127.0.0.1',httpd.server_port,timeout=3)
                try:
                    conn.request('POST','/api/quota-recovery',json.dumps({**request,'confirmation':token,'network_context':context,'connection':connection}),
                        {'Content-Type':'application/json','X-Agent-Monitor':'action','Origin':f'http://127.0.0.1:{httpd.server_port}'})
                    response=conn.getresponse();return response.status,json.loads(response.read())
                finally:conn.close()
            try:
                old=approvals.issue('quota-auth-recovery',scope,request['pause_id'])
                self.assertEqual(post(old)[0],409)
                action = quota_recovery.approval_action(request)
                wrong=route.issue([*scope[:-1],'wrong-operation-or-generation'],expected,action)
                refused_code, refused = post(wrong)
                self.assertEqual(refused_code, 409)
                self.assertIs(refused.get('ok'), False, 'admission refused before a job began')
                self.assertIs(refused.get('started'), False)
                self.assertEqual(refused['reason'], 'confirmation_invalid')
                self.assertTrue(refused['error'])
                manager.start_reauthorization.assert_not_called()
                if mode == 'verify_login':
                    previous = route.issue(scope, expected, 'quota-login-recovery')
                    self.assertEqual(post(previous)[0], 409)
                with mock.patch.object(manager, 'bind_recovery_network', side_effect=ca.ActionError('source changed', 409)), \
                        self.assertLogs(server.logger, level="WARNING") as logs:
                    code, refused = post(route.issue(scope, expected, action))
                    self.assertEqual(code, 409)
                    self.assertEqual(refused['error'], 'source changed')
                    self.assertIs(refused['ok'], False)
                    self.assertIs(refused['started'], False)
                self.assertIn("not_started", logs.output[0])
                for private in (request['account_label'], request['account_id'], request['pause_id'],
                                request['operation_id'], route.browser, "source changed"):
                    self.assertNotIn(private, str(logs.output))
                quota_manager.recovery_scope.return_value.__enter__.return_value=False
                code, busy = post(route.issue(scope, expected, action))
                self.assertEqual((code, busy['started'], busy['reason']), (409, False, 'operation_busy'))
                quota_manager.recovery_scope.return_value.__enter__.return_value=True
                with mock.patch.object(quota_manager, 'recovery_status', return_value={'account': {}}):
                    code, unavailable = post(route.issue(scope, expected, action))
                self.assertEqual(code, 409)
                self.assertIs(unavailable.get('ok'), False)
                manager.start_reauthorization.assert_not_called()
                for error, known in ((ca.RecoveryNotStarted('worker not started', 409), True),
                                     (ca.ActionError('outcome unavailable', 409), False)):
                    with mock.patch.object(manager, 'start_reauthorization', side_effect=error):
                        code, refused = post(route.issue(scope, expected, action))
                    self.assertEqual(code, 409)
                    self.assertEqual('ok' in refused, known)
                    self.assertEqual('started' in refused, known)
                valid=route.issue(scope,expected,action)
                status,receipt=post(valid)
                self.assertEqual(status,202);self.assertTrue(receipt['login_pending'])
                self.assertEqual(post(valid)[0],409)
                manager.start_reauthorization.assert_called_once_with('11111111-1111-4111-8111-111111111111',binding,publication=mock.ANY,network_route=mock.ANY,
                    **({'verify_saved':True} if mode == 'verify_login' else {}))
                quota_manager.recover.assert_not_called()
            finally:
                httpd.shutdown();httpd.server_close();thread.join(3)

    def test_old_action_wrong_scope_and_replay_cannot_approve_auth_repair(self):
        import http.client
        import threading
        from types import SimpleNamespace
        from agent_monitor import http_server as server
        from agent_monitor.network.client_network import ApprovalStore
        machine = SimpleNamespace(name="fixture-owner")
        manager = mock.MagicMock()
        manager.recovery_scope.return_value.__enter__.return_value = True
        manager.recover.return_value = ({"ok": True}, 200)
        approvals = ApprovalStore()
        request = {"machine": "fixture-owner", "account_id": "workspace", "account_label": "one@example.test",
                   "profile": "existing", "pause_id": "a" * 32, "mode": "renew_auth", "source_digest": "b" * 64}
        scope = quota_recovery.approval_scope(request)
        with mock.patch.object(server, "UPSTREAM_APPROVALS", approvals), \
                mock.patch.object(server, "QUOTA_REFRESH", manager), \
                mock.patch.object(server.hub, "enabled", return_value=False), \
                mock.patch.object(server.sync, "load_machine_config", return_value=SimpleNamespace(by_name={"fixture-owner": machine})):
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
            thread = threading.Thread(target=httpd.serve_forever)
            thread.start()
            def post(token):
                conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
                try:
                    conn.request("POST", "/api/quota-recovery", json.dumps({**request, "confirmation": token}),
                                 {"Content-Type": "application/json", "X-Agent-Monitor": "action", "Origin": f"http://127.0.0.1:{httpd.server_port}"})
                    response = conn.getresponse()
                    response.read()
                    return response.status
                finally:
                    conn.close()
            try:
                old = approvals.issue("quota-recovery", scope[:-1], request["pause_id"])
                wrong = approvals.issue("quota-auth-recovery", [*scope[:-1], "wrong-mode"], request["pause_id"])
                self.assertEqual(post(old), 409)
                self.assertEqual(post(wrong), 409)
                manager.recover.assert_not_called()
                valid = approvals.issue("quota-auth-recovery", scope, request["pause_id"])
                self.assertEqual(post(valid), 200)
                self.assertEqual(post(valid), 409)
                manager.recover.assert_called_once_with(machine, request)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(3)


class PersistedRecoveryTests(unittest.TestCase):
    def setUp(self):
        from parsers.codex_profiles import SessionLinks
        for patch in (mock.patch('parsers.codex_profiles.discover', return_value=[]),
                      mock.patch('parsers.codex_profiles.session_links', return_value=SessionLinks())):
            patch.start()
            self.addCleanup(patch.stop)

    def test_bound_child_receipt_updates_profile_cache_and_retains_original_failure(self):
        from datetime import datetime, timezone
        from agent_monitor.accounts.codex_accounts import Manager
        from agent_monitor.accounts.upstream_controls import Controls
        from agent_monitor.quota import quota_service, quota_refresh
        from parsers.accounts import Account
        from agent_monitor.contracts.usage import RateLimits
        from dataclasses import asdict
        from tests.test_codex_accounts import seed_auth
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = Manager(root / "state/codex-accounts")
            self.addCleanup(manager.close)
            account = manager.add("one@example.test", "workspace")
            seed_auth(manager, account)
            directory = manager.directory(account['id'])
            record = manager.read(directory)
            record['operation'] = {"id": "failed-quota", "stage": "failed", "refresh_only": True,
                "message_status": "not_sent", "failure": {"category": "unknown", "stage": "reading"}, "detail": "original failure"}
            manager.save(directory, record)
            profile = "monitor-" + account['id']
            failure = {"kind": "rpc_error", "stage": "quota_read", "http_status": 401, "upstream_code": "token_revoked",
                "account_profile": profile, "account_fingerprint": quota_refresh.account_fingerprint("codex", Account("workspace", "one@example.test"))}
            controls = Controls(root / "state/upstream_controls")
            lease = controls.acquire('codex')
            lease.pause('quotaRefreshFailed', failure=failure)
            lease.close()
            pause_id = controls.read('codex')['pause']['id']
            reading = RateLimits(17, 1900000000, None, None, updated_at=datetime.now(timezone.utc).isoformat())
            auth_result = {"outcome": "quota_confirmed", "initial_failure": failure}
            child = mock.Mock(returncode=0)
            child.communicate.return_value = (json.dumps({"reading": asdict(reading), "authentication_recovery": auth_result}), "")
            carrier = {}
            with mock.patch.object(quota_refresh.subprocess, 'Popen', return_value=child), \
                    mock.patch.object(quota_refresh.network_policy, 'child_environment', return_value={}):
                block = quota_service.recover_codex_quota("one@example.test", pause_id, expected_id="workspace",
                    root=root, admitted_probe=carrier, profile=profile, renew_auth=True)
            target = json.loads(child.communicate.call_args.args[0])
            self.assertTrue(target['renew_auth'])
            self.assertEqual(target['codex_home'], str(directory / 'codex'))
            self.assertEqual(carrier['authentication_recovery'], auth_result)
            self.assertEqual(block['five_hour_pct'], 17)
            self.assertIsNone(controls.read('codex').get('pause'))
            saved = Manager(root / 'state/codex-accounts').view(directory)
            self.assertEqual(saved['operation']['stage'], 'succeeded')
            self.assertEqual(saved['operation']['after']['five_hour_used_pct'], 17)
            self.assertEqual(saved['last_failure']['detail'], 'original failure')
            self.assertTrue((root / 'state/quota_snapshot.json').is_file())

    def test_unknown_failure_does_not_admit_auth_repair(self):
        from agent_monitor.quota.codex_quota import authentication_quota_failure
        known = {"kind": "rpc_error", "stage": "quota_read", "http_status": 401, "upstream_code": "token_revoked"}
        self.assertTrue(authentication_quota_failure(known))
        self.assertTrue(authentication_quota_failure({**known, "upstream_code": "token_expired"}))
        for changed in ({"stage": "account_check"}, {"http_status": 403}, {"http_status": None}, {"upstream_code": "unknown"}, {"kind": "timeout"}):
            self.assertFalse(authentication_quota_failure({**known, **changed}))


class ExistingSourceRecoveryTests(unittest.TestCase):
    # Includes a positive guard rejecting every real provider discovery root.
    from tests.test_quota_refresh import ProviderTests as _Isolation
    setUp = _Isolation.setUp
    write_auth = AuthRecoveryTests.write_auth

    def source(self, kind):
        from contextlib import ExitStack
        from types import SimpleNamespace
        from agent_monitor.accounts.upstream_controls import Controls
        from agent_monitor.quota import quota_refresh
        from parsers import accounts, codex_profiles
        root = self.root / kind
        home = root / ('.codex' if kind == 'native' else 'custom/codex')
        home.mkdir(parents=True)
        self.auth = home / 'auth.json'
        self.write_auth('before')
        profile = ('existing' if kind == 'profile' else kind) if kind not in ('native', 'configured') else ''
        account = accounts.Account('workspace', 'one@example.test')
        controls = Controls(root / 'state/upstream_controls')
        lease = controls.acquire('codex')
        failure = dict(stage='quota_read', kind='rpc_error', http_status=401, upstream_code='token_expired',
                       account_fingerprint=quota_refresh.account_fingerprint('codex', account))
        if profile:
            failure['account_profile'] = profile
        lease.pause('quotaRefreshFailed', failure=failure)
        lease.close()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(accounts, 'CODEX_AUTH', self.auth if not profile else root / 'absent/auth.json'))
        stack.enter_context(mock.patch.object(codex_profiles, 'discover', return_value=[SimpleNamespace(home=home,
            account=dict(name=profile, account_id=account.account_id, email=account.label))] if profile else []))
        stack.enter_context(mock.patch('agent_monitor.snapshots.exporter.ROOT', root))
        stack.enter_context(mock.patch('agent_monitor.snapshots.generation.self_certified_host_identity', return_value='fixture-host'))
        request = dict(machine='fixture', account_id=account.account_id, account_label=account.label,
            profile=profile, pause_id=controls.read('codex')['pause']['id'], mode='renew_auth',
            source_digest=quota.recovery_source_digest(self.auth))
        return root, controls, request

    def test_legacy_reread_status_protects_first_failure_and_pause_without_rewrite(self):
        root, controls, request = self.source("native")
        path = controls.root / "codex.json"
        state = json.loads(path.read_bytes())
        state["last_quota_retry"] = {
            "account_id": request["account_id"], "quota_rpc_budget_used": 2, "at": 123,
            "outcome": "quota_confirmed",
            "first_failure": {"rpc_message": 'first cause {"password": [redacted] "PRIVATE_FIRST" ] }',
                              "rpc_message_truncated": True, "rpc_code": -32603}}
        state["pause"]["failure"]["rpc_data"] = 'pause cause {"prompt":"PRIVATE_PROMPT"}'
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        status = quota_recovery.local_status()
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn("PRIVATE_", json.dumps(status))
        retry = status["last_quota_retry"]
        self.assertIn("first cause", retry["first_failure"]["rpc_message"])
        self.assertTrue(retry["first_failure"]["rpc_message_truncated"])
        self.assertEqual(retry["quota_rpc_budget_used"], 2)
        self.assertEqual((retry["at"], retry["outcome"]), (123, "quota_confirmed"))
        self.assertIn("pause cause", status["pause"]["failure"]["rpc_data"])

    def test_existing_sources_recover_into_normal_cache_without_monitor_enrollment(self):
        from datetime import datetime, timezone
        from dataclasses import asdict
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_service, quota_refresh
        for kind in ('native', 'configured', 'profile'):
            with self.subTest(source=kind):
                root, controls, request = self.source(kind)
                status = quota_recovery.local_status()
                self.assertTrue(status['account']['auth_recovery_available'])
                self.assertEqual(status['account']['source_digest'], request['source_digest'])
                quota_recovery.validate_request(request)
                reading = RateLimits(17, 4102444800, None, None, updated_at=datetime.now(timezone.utc).isoformat())
                child = mock.Mock(returncode=0)
                child.communicate.return_value = (json.dumps(dict(reading=asdict(reading),
                    authentication_recovery=dict(outcome='quota_confirmed'))), '')
                carrier = {}
                with mock.patch.object(quota_refresh.subprocess, 'Popen', return_value=child):
                    block = quota_service.recover_codex_quota(request['account_label'], request['pause_id'],
                        expected_id=request['account_id'], root=root, profile=request['profile'], renew_auth=True,
                        source_digest=request['source_digest'], admitted_probe=carrier)
                target = json.loads(child.communicate.call_args.args[0])
                self.assertFalse(target['managed_auth'])
                self.assertEqual(target['codex_home'], str(self.auth.parent))
                self.assertEqual(target['source_digest'], request['source_digest'])
                saved = json.loads((root / 'state/quota_snapshot.json').read_text())['codex']
                observed = saved['managed_accounts'][0] if kind == 'profile' else saved
                self.assertEqual(observed['five_hour_pct'], 17)
                self.assertEqual(observed['quota_observation']['source'], 'active_query')
                self.assertEqual(observed['account_id'], request['account_id'])
                self.assertIsNone(controls.read('codex').get('pause'))
                self.assertEqual((self.auth.parent.parent / '.lock').exists(), kind == 'profile')
                self.assertFalse((root / 'state/codex-accounts').exists())
                self.assertEqual(block['five_hour_pct'], 17)

    def test_shared_recovery_report_reads_the_triggering_profile_after_release(self):
        from dataclasses import asdict
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_refresh
        from agent_monitor.snapshots import exporter
        from scripts import verify_quota_updates as verifier

        _, controls, request = self.source("profile")
        args = SimpleNamespace(native_hold=False, profile_hold=None, source_machine="fixture", port=0)
        member = verifier.key(request)
        report = {"accounts":{member:{"active":True}}}
        before = verifier.source_incident(dict(quota_recovery.local_status(incident=True), machine="fixture"), "fixture")
        baseline = {"source_incident":before}
        reading = RateLimits(17, 4102444800, None, None, updated_at=datetime.now(timezone.utc).isoformat())
        peer = mock.Mock(returncode=0)
        peer.communicate.return_value = (json.dumps(dict(reading=asdict(reading),
            authentication_recovery=dict(outcome="quota_confirmed"))), "")
        with mock.patch.object(exporter, "exporter_version", return_value="fixture"), \
                mock.patch.object(quota_refresh.subprocess, "Popen", return_value=peer), \
                mock.patch.object(quota_recovery.network_policy, "observations", return_value={}):
            self.assertTrue(quota_recovery.local_recovery(request)["ok"])
        self.assertEqual(peer.communicate.call_count, 1)
        shared = dict(quota_recovery.local_status(incident=True), machine="fixture")
        self.assertFalse(shared["account"]["quota_profile"])
        selected = dict(quota_recovery.local_status(incident=True, profile="existing", pause_scope="profile"), machine="fixture")

        def findings(**changes):
            with mock.patch.object(verifier, "read", side_effect=[shared, dict(selected, **changes)]) as read:
                current = verifier.read_source(args, baseline)
            self.assertEqual(read.call_args_list, [
                mock.call(0, "quota-recovery/incident?machine=fixture"),
                mock.call(0, "quota-recovery/incident?machine=fixture&pause_scope=profile&profile=existing")])
            return verifier.source_findings(current, report, baseline)

        self.assertEqual(findings(), [])
        for wrong in (dict(source_host_identity="another"), dict(saved_active_observed_at=None),
                      dict(pause={"id":"c"*32}), dict(shared_pause={"id":"d"*32}), dict(active={"id":"busy"}),
                      dict(account=dict(selected["account"], account_id="peer")),
                      dict(account=dict(selected["account"], quota_profile="other"))):
            self.assertTrue(findings(**wrong), wrong)
        state = controls.read("codex")
        state["last_pause"] = {"id": "unrelated"}
        state["last_recovery"]["original_pause"]["failure"]["account_profile"] = "changed"
        controls._save("codex", state)
        shared = dict(quota_recovery.local_status(incident=True), machine="fixture")
        selected = dict(quota_recovery.local_status(incident=True, profile="existing", pause_scope="profile"), machine="fixture")
        self.assertIn("original_source_recovery_unverified", {f["reason"] for f in findings()})

    def test_storage_must_confirm_the_recovered_observation_before_release(self):
        from dataclasses import asdict
        from datetime import datetime, timezone
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_service, quota_refresh
        from parsers import accounts

        for kind in ("native", "profile"):
            with self.subTest(source=kind):
                root, controls, request = self.source(kind)
                stamp = datetime.now(timezone.utc).isoformat()
                reading = RateLimits(17, 4102444800, None, None, updated_at=stamp, quota_observation={
                    "source":"active_query", "observed_at":stamp, "authentication_recovery":{"outcome":"quota_confirmed"}})
                account = accounts.codex_account(self.auth)
                peer = mock.Mock(returncode=0)
                peer.communicate.return_value = (json.dumps(dict(reading=asdict(reading),
                    authentication_recovery=dict(outcome="quota_confirmed"))), "")
                with mock.patch.object(quota_service, "save_cache", return_value=None), \
                        mock.patch.object(quota_refresh.subprocess, "Popen", return_value=peer):
                    with self.assertRaises(quota_refresh.RefreshError):
                        quota_service.save_renewed_reading(root, account, request["profile"] or None, self.auth, reading)
                    with self.assertRaises(quota_refresh.RefreshError):
                        quota_service.recover_codex_quota(request["account_label"], request["pause_id"],
                            expected_id=request["account_id"], root=root, profile=request["profile"], renew_auth=True,
                            source_digest=request["source_digest"], admitted_probe={})
                self.assertEqual(controls.read("codex")["pause"]["id"], request["pause_id"])
                self.assertEqual(peer.communicate.call_count, 1)

    def test_changed_source_or_missing_binding_never_starts_provider(self):
        from agent_monitor.quota import quota_service, quota_refresh
        for kind in ('native', 'profile'):
            with self.subTest(source=kind):
                root, controls, request = self.source(kind)
                for digest in (None, '0' * 64):
                    before = controls.read('codex')
                    with mock.patch.object(quota_refresh.subprocess, 'Popen') as child:
                        with self.assertRaises(quota_refresh.LocalUnavailable):
                            quota_service.recover_codex_quota(request['account_label'], request['pause_id'],
                                expected_id=request['account_id'], root=root, profile=request['profile'], renew_auth=True,
                                source_digest=digest, admitted_probe={})
                    child.assert_not_called()
                    self.assertEqual(controls.read('codex'), before)
                missing = dict(request)
                del missing['source_digest']
                with self.assertRaises(ValueError):
                    quota_recovery.validate_request(missing)
                changed = {**request, 'source_digest': '0' * 64}
                self.assertNotEqual(quota_recovery.approval_scope(request), quota_recovery.approval_scope(changed))

    def test_discovered_account_hold_requires_original_source_and_new_credentials(self):
        from agent_monitor.accounts import account_holds
        from agent_monitor.quota import quota_service, quota_refresh
        root, shared, request = self.source("monitor-team")
        original = shared.read("codex")["pause"]
        shared.resume("codex", original["id"])
        controls = account_holds.controls(root / "state", request["account_id"], request["account_label"])
        lease = controls.acquire("codex")
        lease.state["rejected_credentials"] = {quota.credential_digest(self.auth): "fixture"}
        lease.pause("quotaRefreshFailed", failure={**original["failure"], "source_digest": request["source_digest"]})
        lease.close()
        pause = controls.read("codex")["pause"]
        args = dict(profile=request["profile"], pause_scope="profile")
        status = quota_recovery.local_status(**args)
        self.assertEqual(status["pause"]["id"], pause["id"])
        self.assertFalse(status["account"]["replacement_credential_available"])
        self.write_auth("rotated")
        status = quota_recovery.local_status(**args)
        self.assertTrue(status["account"]["replacement_credential_available"])
        self.assertFalse(status["account"]["auth_recovery_available"])
        self.write_auth("rotated", email="changed@example.test")
        status = quota_recovery.local_status(**args)
        self.assertEqual(status["pause"]["id"], pause["id"])
        self.assertEqual(status["account"]["resolution_reason"], "identity_changed")
        self.assertFalse(status["account"]["replacement_credential_available"])
        with mock.patch.object(quota_refresh, "load_rate_limits") as fetch:
            with self.assertRaises(quota_refresh.RefreshError):
                quota_service.recover_codex_quota(request["account_label"], pause["id"], root=root,
                    expected_id=request["account_id"], **args)
            fetch.assert_not_called()
        self.assertIsNone(shared.read("codex").get("pause"))

        # A same-source sign-in resumes the original task by reading quota once.
        self.write_auth("replacement")
        import dataclasses
        from datetime import datetime, timezone
        from agent_monitor.contracts.usage import RateLimits
        reading = RateLimits(17, 4102444800, None, None, updated_at=datetime.now(timezone.utc).isoformat())
        peer = mock.Mock(returncode=0)
        peer.communicate.return_value = (json.dumps({"reading": dataclasses.asdict(reading)}), "")
        with mock.patch.object(quota_refresh.subprocess, "Popen", return_value=peer):
            block = quota_service.recover_codex_quota(request["account_label"], pause["id"], root=root,
                expected_id=request["account_id"], **args)
        target = json.loads(peer.communicate.call_args.args[0])
        self.assertFalse(target.get("renew_auth"))
        self.assertEqual(block["five_hour_pct"], 17)
        self.assertIsNone(controls.read("codex").get("pause"))
        self.assertEqual(json.loads((root / "state/quota_snapshot.json").read_text())
                         ["codex"]["managed_accounts"][0]["account_profile"], request["profile"])

    def registered_recovery(self, *, member=False, alias=False, sibling=False, linked_file=False):
        import fcntl
        from dataclasses import asdict
        from datetime import datetime, timezone
        from agent_monitor.accounts import account_holds
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_refresh, quota_service
        from parsers import accounts, codex_profiles

        root, controls, request = self.source("native" if sibling else "configured")
        options = dict(renew_auth=True, source_digest=request["source_digest"])
        if member:
            original = controls.read("codex")["pause"]
            controls.resume("codex", original["id"])
            controls = account_holds.controls(root / "state", request["account_id"], request["account_label"])
            lease = controls.acquire("codex")
            lease.state["rejected_credentials"] = {quota.credential_digest(self.auth): "fixture"}
            lease.pause("quotaRefreshFailed", failure=dict(original["failure"], native_source=True,
                                                           source_digest=request["source_digest"]))
            lease.close()
            self.write_auth("replacement")
            options = dict(pause_scope="native")
        event = controls.read("codex")["pause"]["id"]

        # Registration can occur after the original refusal, with the native
        # path still selected via a directory link or next to a profile.
        parent = self.auth.parent.parent
        (parent / "codex").mkdir(exist_ok=True)
        marker = parent / "profile.json"
        marker.write_text(json.dumps(dict(schema_version=1, name=parent.name, identity=dict(
            account_id=request["account_id"], email=request["account_label"], subject="fixture"))))
        self.assertEqual([p.home for p in discover_profiles(parent.parent)], [parent / "codex"])
        if linked_file:
            (parent / "codex/auth.json").symlink_to(self.auth)
        if alias:
            link = root / "alias"
            link.symlink_to(self.auth.parent, target_is_directory=True)
            self.auth = link / "auth.json"
        child = mock.Mock(returncode=0)
        reading = RateLimits(17, 4102444800, None, None, updated_at=datetime.now(timezone.utc).isoformat())
        child.communicate.return_value = (json.dumps(dict(reading=asdict(reading))), "")
        lock = parent / ".lock"
        spawn = mock.Mock(return_value=child)
        save = quota_service.save_cache

        def locked_save(*args, **kwargs):
            with lock.open("r") as handle, self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return save(*args, **kwargs)

        def attempt(*, busy=False):
            with mock.patch.object(accounts, "CODEX_AUTH", self.auth), \
                    mock.patch.object(codex_profiles, "discover", side_effect=lambda *a, **kw: discover_profiles(parent.parent, **kw)), \
                    mock.patch.object(quota_service, "save_cache", side_effect=locked_save), \
                    mock.patch.object(quota_refresh.subprocess, "Popen", spawn), lock.open("a") as holder:
                if busy:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    quota_service.recover_codex_quota(request["account_label"], event, root=root,
                        expected_id=request["account_id"], profile="", admitted_probe={}, **options)
                except quota_refresh.LocalUnavailable:
                    self.assertEqual(controls.read("codex")["pause"]["id"], event)
                    self.assertFalse((root / "state/quota_snapshot.json").exists())
                    raise
            target = json.loads(child.communicate.call_args.args[0])
            self.assertEqual(target["codex_home"], str(self.auth.parent))
            self.assertFalse(target.get("account_profile"))
            self.assertIsNone(controls.read("codex").get("pause"))
            result = json.loads((root / "state/quota_snapshot.json").read_text())["codex"]
            self.assertEqual(result["five_hour_pct"], 17)
            with lock.open("r") as released:
                fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)

        return attempt, marker, spawn, child

    def test_registered_native_recovery_obeys_same_profile_lock(self):
        from agent_monitor.quota import quota_refresh

        attempt, _, spawn, _ = self.registered_recovery(member=True)
        with self.assertRaises(quota_refresh.LocalUnavailable):
            attempt(busy=True)
        spawn.assert_not_called()
        attempt()
        spawn.assert_called_once()

    def test_shared_renewal_via_directory_alias_obeys_same_profile_lock(self):
        from agent_monitor.quota import quota_refresh

        attempt, _, spawn, _ = self.registered_recovery(alias=True)
        with self.assertRaises(quota_refresh.LocalUnavailable):
            attempt(busy=True)
        spawn.assert_not_called()
        attempt()
        spawn.assert_called_once()

    def test_registered_file_link_uses_profile_lock_without_changing_native_home(self):
        from agent_monitor.quota import quota_refresh

        attempt, _, spawn, _ = self.registered_recovery(member=True, sibling=True, linked_file=True)
        with self.assertRaises(quota_refresh.LocalUnavailable):
            attempt(busy=True)
        spawn.assert_not_called()
        attempt()
        spawn.assert_called_once()

    def test_multiple_registered_links_cannot_claim_same_native_login(self):
        from agent_monitor.quota import quota_refresh

        attempt, marker, spawn, _ = self.registered_recovery(member=True, sibling=True, linked_file=True)
        other = marker.parent.with_name("second")
        (other / "codex").mkdir(parents=True)
        (other / "profile.json").write_text(json.dumps(dict(json.loads(marker.read_text()), name=other.name)))
        (other / "codex/auth.json").symlink_to(self.auth)
        with self.assertRaises(quota_refresh.LocalUnavailable):
            attempt()
        spawn.assert_not_called()

    def test_unrelated_sibling_registration_cannot_block_native_login(self):
        attempt, _, spawn, _ = self.registered_recovery(sibling=True)
        attempt(busy=True)
        spawn.assert_called_once()

    def test_invalid_or_changing_registration_cannot_clear_native_pause(self):
        from agent_monitor.quota import quota_refresh

        attempt, marker, spawn, child = self.registered_recovery(member=True)
        original = marker.read_text()
        marker.write_text(original.replace("workspace", "other"))
        with self.assertRaises(quota_refresh.LocalUnavailable):
            attempt()
        spawn.assert_not_called()
        marker.write_text(original)

        def change(*args, **kwargs):
            marker.unlink()
            return child.communicate.return_value

        child.communicate.side_effect = change
        with self.assertRaises(quota_refresh.LocalUnavailable):
            attempt()
        spawn.assert_called_once()

    def test_native_hold_round_trip_keeps_original_member_location_and_receipt(self):
        from dataclasses import asdict
        from datetime import datetime, timezone
        from agent_monitor.accounts import account_holds
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_service, quota_refresh
        from agent_monitor.snapshots import exporter
        from parsers import accounts

        for kind, replace in (("native", False), ("configured", True)):
            with self.subTest(kind=kind):
                root, shared, request = self.source(kind)
                original = shared.read("codex")["pause"]
                shared.resume("codex", original["id"])
                controls = account_holds.controls(root / "state", request["account_id"], request["account_label"])
                lease = controls.acquire("codex")
                lease.state["rejected_credentials"] = {quota.credential_digest(self.auth): "fixture"}
                lease.pause("quotaRefreshFailed", failure=dict(original["failure"], source_digest=request["source_digest"],
                                                               native_source=True))
                lease.close()
                pause_id = controls.read("codex")["pause"]["id"]
                request.update(pause_scope="native", pause_id=pause_id)
                get = dict(profile="", pause_scope="native")
                status = quota_recovery.local_status(**get)
                self.assertTrue(status["account"]["auth_recovery_available"])
                self.assertTrue(status["native_source"])
                self.assertEqual(status["pause"]["id"], pause_id)
                from scripts import verify_quota_updates as verifier
                incident = quota_recovery.local_status(incident=True, **get)
                before = verifier.source_incident(dict(incident, machine="fixture"), "fixture", "native")
                self.assertTrue(before["location_binding"])
                self.assertNotIn(request["source_digest"], json.dumps(before))
                member = verifier.key(request)
                self.assertEqual(before["trigger"], member)
                self.assertFalse(quota_recovery.local_status()["pause"])
                self.assertNotEqual(quota_recovery.approval_scope(request),
                                    quota_recovery.approval_scope({k:v for k,v in request.items() if k != "pause_scope"}))
                for invalid in (dict(profile="native"), dict(pause_scope="profile"), dict(pause_scope="account")):
                    with self.assertRaises(ValueError):
                        quota_recovery.validate_request({**request, **invalid})
                with mock.patch.object(quota_refresh, "load_rate_limits") as fetch:
                    for options in (dict(pause_scope="account"), dict(pause_scope=None), dict(source_digest="f" * 64)):
                        with self.assertRaises(quota_refresh.RefreshError):
                            quota_service.recover_codex_quota(request["account_label"], pause_id, root=root,
                                **{**get, "renew_auth":True, "source_digest":request["source_digest"], **options})
                    self.write_auth("changed", email="another@example.test")
                    wrong = quota_recovery.local_status(**get)
                    self.assertEqual(wrong["pause"]["id"], pause_id)
                    self.assertFalse(wrong["account"]["auth_recovery_available"])
                    self.assertEqual(wrong["account"]["resolution_reason"], "identity_changed")
                    self.write_auth("before")
                    other = self.auth.with_name("other.json")
                    other.write_bytes(self.auth.read_bytes())
                    with mock.patch.object(accounts, "CODEX_AUTH", other):
                        self.assertEqual(quota_recovery.local_status(**get)["account"]["resolution_reason"], "source_inconsistent")
                    if replace:
                        self.write_auth("replacement")
                        with self.assertRaises(quota_refresh.RefreshError):
                            quota_service.recover_codex_quota(request["account_label"], pause_id, root=root, **get,
                                renew_auth=True, source_digest=request["source_digest"])
                        self.assertTrue(quota_recovery.local_status(**get)["account"]["replacement_credential_available"])
                        request.pop("mode")
                        request.pop("source_digest")
                    fetch.assert_not_called()
                reading = RateLimits(17, 4102444800, None, None, updated_at=datetime.now(timezone.utc).isoformat())
                peer = mock.Mock(returncode=0)
                def issue_receipt(*_args, **_kwargs):
                    if not replace:
                        self.write_auth("new-generation")
                    return json.dumps(dict(reading=asdict(reading),
                        authentication_recovery={} if replace else dict(outcome="quota_confirmed"))), ""
                peer.communicate.side_effect = issue_receipt
                with mock.patch.object(exporter, "exporter_version", return_value="fixture"), \
                        mock.patch.object(quota_refresh.subprocess, "Popen", return_value=peer), \
                        mock.patch.object(quota_recovery.network_policy, "observations", return_value={}):
                    result = quota_recovery.local_recovery(request)
                self.assertTrue(result["ok"], result.get("failure"))
                self.assertEqual(peer.communicate.call_count, 1)
                target = json.loads(peer.communicate.call_args.args[0])
                self.assertEqual(bool(target.get("renew_auth")), not replace)
                self.assertEqual(target["source_digest"], quota.recovery_source_digest(self.auth))
                status = quota_recovery.local_status(**get)
                self.assertIsNone(status["pause"])
                self.assertTrue(status["last_recovery"]["ok"])
                self.assertEqual(status["last_recovery"]["request"]["pause_id"], pause_id)
                self.assertEqual(status["last_recovery"]["original_pause"]["id"], pause_id)
                self.assertEqual(status["last_recovery"]["reading_observed_at"], reading.updated_at)
                self.assertEqual(status["saved_active_observed_at"], reading.updated_at)
                def findings():
                    current = quota_recovery.local_status(incident=True, **get)
                    self.assertNotIn("source_digest", current["last_recovery"]["request"])
                    after = verifier.source_incident(dict(current, machine="fixture"), "fixture", "native")
                    return verifier.source_findings(after, {"accounts":{member:{"active":True}}},
                                                    {"source_incident":before})
                self.assertEqual(findings(), [])
                saved_state = controls.read("codex")
                changed = controls.read("codex")
                self.assertEqual(changed["last_pause"]["id"], pause_id)
                changed["last_recovery"]["original_pause"]["id"] = "different"
                controls._save("codex", changed)
                self.assertIn("original_source_recovery_unverified", {f["reason"] for f in findings()})
                self.assertNotIn("original_pause", quota_recovery.local_status(**get)["last_recovery"])
                controls._save("codex", saved_state)
                for mismatch in ({"profile": "native"}, {"source_digest": "f" * 64}):
                    changed = controls.read("codex")
                    changed["last_recovery"]["request"].update(mismatch)
                    controls._save("codex", changed)
                    self.assertIn("original_source_recovery_unverified", {f["reason"] for f in findings()})
                    controls._save("codex", saved_state)
                self.assertFalse(shared.read("codex").get("pause"))
                saved = quota_service.read_cache(root / "state/quota_snapshot.json")["codex"]
                self.assertEqual(saved["quota_observation"]["source"], "active_query")
                self.assertFalse(saved.get("managed_accounts"))

    def test_remote_status_selects_only_the_discovered_profile(self):
        from types import SimpleNamespace
        machine = SimpleNamespace(is_self=False, ssh_host="fixture")
        with mock.patch.object(quota_recovery.subprocess, "run",
                return_value=SimpleNamespace(stdout='{"source_host_identity": "fixture"}')) as ssh:
            quota_recovery.read_status(machine, profile="existing", pause_scope="account")
            self.assertEqual(ssh.call_args.args[0][-1], "~/.local/bin/agent-monitor quota-recover --status --pause-scope account --profile existing")
            for name in ("../existing", "monitor-123", "monitor-00000000-0000-0000-0000-000000000000"):
                with self.assertRaises(ValueError):
                    quota_recovery.read_status(machine, profile=name, pause_scope="account")
            self.assertEqual(ssh.call_count, 1)

    def test_save_failure_retains_pause_after_valid_reading(self):
        from datetime import datetime, timezone
        from agent_monitor.contracts.usage import RateLimits
        from agent_monitor.quota import quota_service, quota_refresh
        root, controls, request = self.source('native')
        reading = RateLimits(17, 4102444800, None, None, updated_at=datetime.now(timezone.utc).isoformat())
        with mock.patch.object(quota_refresh, 'load_rate_limits', return_value=reading), \
                mock.patch.object(quota_service, 'save_cache', side_effect=OSError('fixture disk failure')):
            with self.assertRaises(OSError):
                quota_service.recover_codex_quota(request['account_label'], request['pause_id'],
                    expected_id=request['account_id'], root=root, renew_auth=True,
                    source_digest=request['source_digest'], admitted_probe={})
        self.assertEqual(controls.read('codex')['pause']['id'], request['pause_id'])


class ReauthorizationTests(unittest.TestCase):
    from tests.test_codex_accounts import AccountActionsTests as _Cases
    def setUp(self):
        from contextlib import nullcontext
        self._Cases.setUp(self)
        from agent_monitor.accounts import codex_accounts as ca
        self.manager.close()
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        identity = mock.patch('agent_monitor.snapshots.generation.self_certified_host_identity', return_value='fixture-host')
        identity.start()
        self.addCleanup(identity.stop)
        self.publication = lambda block: nullcontext()
    account = _Cases.account
    wait = _Cases.wait
    calls = _Cases.calls

    def start(self, account, binding):
        return self.manager.start_reauthorization(account['id'],binding,publication=self.publication)

    def seed(self, *, cached=True):
        import uuid
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.quota.quota_refresh import account_fingerprint
        from parsers.accounts import Account
        account = self.account()
        directory = self.manager.directory(account['id'])
        path = directory / 'codex/auth.json'
        auth = json.loads(path.read_text()); auth['tokens']['access_token'] = 'synthetic-old-access'
        path.write_text(json.dumps(auth))
        record = self.manager.read(directory)
        self.original_id = str(uuid.uuid4())
        record['operation'] = {'id':self.original_id,'stage':'failed','refresh_only':True,
            'login_only':False,'message_status':'not_sent','quota_status':'failed',
            'quota_batch_id':'original-quota-batch','failure':{'category':'unknown'}}
        self.manager.save(directory, record)
        profile = 'monitor-' + account['id']
        if cached:
            ca.write_record(self.manager.root.parent/'quota_snapshot.json',{'codex':{'managed_accounts':[
                {'account_profile':profile,'account_id':account['account_id'],'account_label':account['email']} ]}})
        failure = {'stage':'credentials','kind':'invalid_result','account_profile':profile,
            'account_fingerprint':account_fingerprint('codex', Account(account['account_id'],account['email'],None))}
        state = {'version':1,'pause':{'id':'d'*32,'reason':'quotaRefreshFailed','failure':failure},
            'last_recovery':{'ok':False,'pause_id':'d'*32,'request':{
                'machine':'fixture-owner','account_id':account['account_id'],'account_label':account['email'],
                'pause_id':'e'*32,'profile':profile,'mode':'renew_auth'},
                'authentication_recovery':{'outcome':'no_new_credentials','initial_failure':{
                    'stage':'quota_read','kind':'rpc_error','http_status':401,'upstream_code':'token_revoked'}}}}
        self.manager.controls.root.mkdir(parents=True,exist_ok=True)
        self.manager.controls._save('codex',state)
        return account, quota.reauthorization_context(record,state)

    def test_managed_renewal_cannot_replace_an_already_updated_login(self):
        from agent_monitor.accounts import account_holds, codex_accounts as ca
        from agent_monitor.snapshots import exporter
        self.manager.close()
        self.manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        account, binding = self.seed()
        pid = account["id"]
        directory = self.manager.directory(pid)
        path = directory / "codex/auth.json"
        local = account_holds.controls(self.manager.root.parent, account["account_id"], account["email"])
        state = self.manager.controls.read("codex")
        self.manager.controls.resume("codex", state["pause"]["id"])
        last = state.pop("last_recovery")
        state["pause"]["failure"].update(last["authentication_recovery"]["initial_failure"])
        state["pause"]["source"] = {"profile_id": pid, "operation_id": binding["operation_id"], "action": "quota"}
        state["rejected_credentials"] = {quota.credential_digest(path): 1}
        local.root.mkdir(parents=True)
        local._save("codex", state)
        request = dict(last["request"], pause_scope="account", operation_id=binding["operation_id"],
                       pause_id=state["pause"]["id"])
        with (mock.patch.object(exporter, 'ROOT', self.root),
              mock.patch('agent_monitor.hub_config.is_hub', return_value=True),
              mock.patch.object(ca, 'manager', self.manager)):
            def status():
                return quota_recovery.local_status(profile='monitor-'+pid, pause_scope='account')
            current = status()
            self.assertTrue(current["account"]["auth_recovery_available"])
            context = current["network_context"]
            quota_recovery.managed_network_context(request, context)
            updated = json.loads(path.read_text())
            updated["tokens"]["access_token"] = "different-synthetic-generation"
            ca.write_record(path, updated)
            changed = status()["account"]
            self.assertTrue(changed["replacement_credential_available"])
            self.assertFalse(changed["auth_recovery_available"])
            with self.assertRaises(ca.ActionError):
                quota_recovery.managed_network_context(request, context)
            request.pop("mode")
            quota_recovery.managed_network_context(request, context)
            self.assertFalse(self.spawned)
            # The same login may change after a failed renewal replaces the
            # hold. The old format did not copy the original source forward.
            last["request"].update(request, mode="renew_auth")
            last["pause_id"] = "b"*32
            state.update(last_recovery=last, last_pause=state["pause"],
                         pause={"id": last["pause_id"], "failure": {
                             **state["pause"]["failure"], "kind":"invalid_result", "stage":"credentials"}})
            self.assertTrue(quota.managed_quota_replacement(self.manager.read(directory), state, path))
            state["last_pause"] = {}
            self.assertFalse(quota.managed_quota_replacement(self.manager.read(directory), state, path))

    def test_replacement_hold_checks_the_original_event_before_reauthorization(self):
        from agent_monitor.accounts import account_holds, codex_accounts as ca
        from agent_monitor.snapshots import exporter
        self.manager.close()
        self.manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        account, original = self.seed()
        pid = account["id"]
        directory = self.manager.directory(pid)
        record = self.manager.read(directory)
        local = account_holds.controls(self.manager.root.parent, account["account_id"], account["email"])
        local.root.mkdir(parents=True)
        state = self.manager.controls.read("codex")
        self.manager.controls.resume("codex", state["pause"]["id"])
        last = state["last_recovery"]
        parent = original["operation_id"]
        other = "cb556276-af86-4d44-9242-df7175678271"
        last["request"]["pause_scope"] = "account"
        request = dict(last["request"], mode="reauthorize", operation_id=parent, pause_id=state["pause"]["id"])
        source = {"action":"quota", "operation_id":parent, "profile_id":pid}
        with (mock.patch.object(exporter, "ROOT", self.root),
              mock.patch("agent_monitor.hub_config.is_hub", return_value=True),
              mock.patch.object(ca, "manager", self.manager)):
            for linked, first, requested, allowed in (
                    (True, source, parent, True), (True, source, other, False),
                    (True, {**source, "operation_id":other}, parent, False),
                    (True, {**source, "operation_id":other}, None, False),
                    (True, {**source, "profile_id":other}, parent, False),
                    (True, {**source, "action":"send"}, parent, False),
                    (False, {**source, "operation_id":other}, parent, True)):
                with self.subTest(linked=linked, first=first, requested=requested):
                    last["request"].pop("operation_id", None)
                    if requested:
                        last["request"]["operation_id"] = requested
                    state["last_pause"] = {"id": last["request"]["pause_id"] if linked else "other",
                                           "source":first, "probe_attempt":{"id":"spent"}}
                    local._save("codex", state)
                    options = {"profile":"monitor-" + pid, "pause_scope":"account"}
                    actual = quota_recovery.local_status(**options)
                    observed = quota_recovery.local_status(incident=True, **options)
                    self.assertEqual(observed["pause"]["quota_operation_id"], parent if allowed else None)
                    self.assertEqual(bool(actual["account"]["login_recovery"]), allowed)
                    self.assertEqual(bool(self.manager.reauthorization_binding(record, state,
                        pause_scope="account")), allowed)
                    for mode in (None, "renew_auth", "reauthorize"):
                        self.assertEqual(self.manager.matches_recovery_task(record, state, parent, mode=mode,
                            pause_scope="account"), allowed)
                    if allowed:
                        quota_recovery.managed_network_context(request, actual["network_context"])
                    else:
                        with self.assertRaises(ca.ActionError):
                            quota_recovery.managed_network_context(request, actual["network_context"])
        self.assertEqual(self.spawned, [])

    def test_failed_device_poll_retains_hub_and_confirmed_child_observations(self):
        from urllib.parse import urlsplit
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.network import client_network

        account, binding = self.seed()
        device = mock.Mock(id="fixture-device", label="laptop", secret="fixture-secret", capabilities=set())
        device.server.server_port = 9
        confirmed = client_network.ConfirmedRoute(device, {"generation":3,
            "routes":{origin:"DIRECT" for origin in client_network.PREVIEW_ORIGINS}})
        origin = "https://auth.openai.com"
        device.observe.side_effect = [{"generation":3, "routes":confirmed.approval_context['routes']},
            {"generation":4, "events":[
            {"target":origin, "result":"confirmed_generation_changed", "generation":4, "route":"DIRECT"}]}]
        def cached(child):
            scope = urlsplit(child).username.partition(".")[2]
            return {"coverage":"recent_connections_only", "generation":3, "events":[
                {"scope":scope, "target":origin, "result":"connected", "generation":3}]}
        self.scenario = "login_poll_transport"
        with mock.patch.object(ca.network_policy, "endpoint", return_value=confirmed.endpoint), \
                mock.patch.object(ca.network_policy, "observations", side_effect=cached):
            self.manager.start_reauthorization(account['id'], binding, publication=self.publication, network_route=confirmed)
            operation = self.wait(account['id'])['operation']
        self.assertEqual(operation['stage'], 'failed')
        diagnostics = operation['diagnostics']
        self.assertIs(diagnostics['login_completion']['success'], False)
        self.assertEqual(diagnostics['network']['events'][0]['result'], 'connected')
        fresh = diagnostics['network_at_failure']
        self.assertEqual(fresh['events'][0]['result'], 'confirmed_generation_changed')
        scope = diagnostics['network']['events'][0]['scope']
        self.assertRegex(scope, r'^[a-f0-9]{32}$')
        self.assertEqual(fresh['events'][0]['scope'], scope)
        self.assertEqual(device.observe.call_args.args, (scope,))
        self.assertEqual(quota.device_poll_transport_evidence(operation), 'confirmed_generation_changed')
        self.assertNotIn('account/rateLimits/read', [c.get('method') for c in self.calls(account)])

    def test_cached_device_poll_reports_can_overlap_without_replaying_a_connection(self):
        scope = 'a' * 32
        connected = {'scope':scope, 'target':'https://auth.openai.com', 'result':'connected', 'generation':3,
                     'at':'2026-11-29T12:47:00Z'}
        denied = {**connected, 'result':'confirmed_generation_changed', 'generation':4, 'at':'2026-11-29T12:48:00Z'}
        final = {**denied, 'at':'2026-11-29T12:48:01Z'}
        op = {'network_context':{'preview':{'generation':3}}, 'diagnostics':{'login_completion':{'success':False,
              'detail':'error sending request for url (https://auth.openai.com/api/accounts/deviceauth/token)'}}}
        for events, expected in (([connected,denied,final], 'confirmed_generation_changed'),
                ([connected,denied,connected,denied,final], 'confirmed_generation_changed'),
                ([connected,denied,{**connected, 'at':'2026-11-29T12:48:02Z'},final], None)):
            with self.subTest(events=len(events)):
                op['diagnostics']['network'] = {'coverage':'recent_connections_only','events':events,'generation':4}
                self.assertEqual(quota.device_poll_transport_evidence(op), expected)

    def test_started_poll_failure_with_socket_closure_keeps_shared_protection(self):
        import time
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.network import client_network
        account = self.account()
        directory = self.manager.directory(account['id'])
        (directory / 'codex/auth.json').unlink()
        device = mock.Mock(id='fixture-device', label='laptop', secret='fixture-secret', capabilities=set())
        device.server.server_port = 9
        routes = {origin:'DIRECT' for origin in client_network.PREVIEW_ORIGINS}
        route = client_network.ConfirmedRoute(device, {'generation':3,'routes':routes,'observed_at':time.time()})
        device.observe.side_effect = [{'generation':3,'routes':routes}, {'generation':4,'routes':routes,'events':[
            {'target':'https://auth.openai.com','result':'confirmed_generation_changed','generation':4}]}]
        self.scenario = 'login_poll_transport'
        with mock.patch.object(ca.network_policy, 'endpoint', return_value=route.endpoint):
            self.manager.start(account['id'], login_only=True, network_route=route)
            failed = self.wait(account['id'])
        state = self.manager.controls.read('codex')
        self.assertEqual(state['pause']['source']['operation_id'], failed['operation']['id'])
        self.assertEqual(quota.device_poll_transport_evidence(failed['operation']), 'confirmed_generation_changed')
        before = len(self.spawned)
        other = self.account('other@example.test', 'other-workspace')
        fresh = client_network.ConfirmedRoute(device, {'generation':4,'routes':routes,'observed_at':time.time()})
        device.observe.side_effect = None
        device.observe.return_value = {'generation':4,'routes':routes}
        self.manager.start(other['id'], refresh_only=True, network_route=fresh)
        self.assertEqual(self.wait(other['id'])['operation']['failure']['category'], 'locallyPaused')
        self.assertEqual(len(self.spawned), before)
        self.manager.controls.resume('codex', state['pause']['id'])
        self.assertEqual(len(self.spawned), before, 'release never starts a new device code or query')

    def test_first_reauthorization_rejected_before_start_retains_original_task(self):
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.network import client_network
        account, binding = self.seed()
        directory = self.manager.directory(account['id'])
        original = self.manager.read(directory)
        state = self.manager.controls.read('codex')
        device = mock.Mock(id='fixture-device', label='laptop', secret='fixture-secret', capabilities=set())
        device.server.server_port = 9
        routes = {origin:'DIRECT' for origin in client_network.PREVIEW_ORIGINS}
        old = client_network.ConfirmedRoute(device, {'generation':3, 'routes':routes})
        device.egress_cache = {"chatgpt.com": (client_network.time.monotonic()+47, {}, 3, "DIRECT")}
        for observation in ({'generation':4, 'routes':routes}, {}):
            with self.subTest(observation=observation):
                with mock.patch.object(self.manager, 'launch') as launch:
                    self.manager.start_reauthorization(account['id'], binding,
                        publication=self.publication, network_route=old, request_id='e'*32)
                device.observe.return_value = observation
                self.manager.launch(launch.call_args.args[0])
                self.wait(account['id'])
                restored = self.manager.read(directory)
                refusal = restored.pop("last_recovery_refusal")
                self.assertEqual(restored, original)
                self.assertEqual(refusal["request_id"], 'e'*32)
                self.assertEqual(refusal["operation_id"], original["operation"]["id"])
                self.assertEqual(refusal["pause_id"], binding["pause_id"])
                self.assertIn("确认已失效" if observation else "无法核实", refusal["detail"])
                self.assertEqual(refusal["reason"], "route_changed" if observation else "observation_unavailable")
                if observation:
                    self.assertGreater(refusal["retry_after_seconds"], 0)
                    self.assertLessEqual(refusal["retry_after_seconds"], 47)
                else:
                    self.assertEqual(refusal["retry_after_seconds"], 0)
                self.assertEqual(self.manager.controls.read('codex'), state)
                self.assertEqual(self.spawned, [])
                self.assertEqual(self.manager.reauthorization_binding(self.manager.read(directory),
                    self.manager.controls.read('codex')), binding)
        fresh = client_network.ConfirmedRoute(device, {'generation':4, 'routes':routes})
        device.observe.return_value = {'generation':4, 'routes':routes}
        with mock.patch.object(ca.network_policy, 'endpoint', side_effect=lambda: ca.network_policy._selected_route.get()):
            self.manager.start_reauthorization(account['id'], binding,
                publication=self.publication, network_route=fresh, request_id='f'*32)
            result = self.wait(account['id'])
        self.assertEqual(result['operation']['id'], self.original_id)
        self.assertEqual(result['operation']['stage'], 'succeeded')
        self.assertEqual(self.manager.controls.read('codex')['last_recovery']['request']['request_id'], 'f'*32)
        self.assertNotIn('last_recovery_refusal', self.manager.read(directory))
        self.assertEqual(len(self.spawned), 1)

    def test_reauthorization_worker_cannot_launch_retains_original_task(self):
        from agent_monitor.accounts import codex_accounts as ca
        account, binding = self.seed()
        directory = self.manager.directory(account["id"])
        original = self.manager.read(directory)
        with mock.patch.object(ca.threading.Thread, "start", side_effect=RuntimeError("worker unavailable")):
            with self.assertRaises(ca.RecoveryNotStarted):
                self.start(account, binding)
        self.assertEqual(self.manager.read(directory), original)
        self.assertNotIn(account["id"], self.manager.jobs)
        self.assertEqual(self.spawned, [])

    def test_queued_stale_confirmation_starts_no_rpc_and_new_confirmation_is_independent(self):
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.network import client_network
        a, b = self.account(), self.account('independent@example.test', 'independent-workspace')
        device = mock.Mock(id='fixture-device', label='laptop', secret='fixture-secret', capabilities=set())
        device.server.server_port = 9
        routes = {origin:'DIRECT' for origin in client_network.PREVIEW_ORIGINS}
        old = client_network.ConfirmedRoute(device, {'generation':3, 'routes':routes})
        with mock.patch.object(self.manager, 'launch') as launch:
            self.manager.start(a['id'], refresh_only=True, network_route=old)
        device.observe.return_value = {'generation':4,'routes':routes}
        self.manager.launch(launch.call_args.args[0])
        failed = self.wait(a['id'])
        self.assertEqual(failed['operation']['stage'], 'failed')
        self.assertEqual(failed['operation']['failure']['category'], 'locallyPaused')
        self.assertEqual(self.spawned, [])
        self.assertIsNone(self.manager.controls.read('codex').get('pause'))
        fresh = client_network.ConfirmedRoute(device, {'generation':4,'routes':routes})
        with mock.patch.object(ca.network_policy, 'endpoint', side_effect=lambda: ca.network_policy._selected_route.get()):
            self.manager.start(b['id'], refresh_only=True, network_route=fresh)
            self.assertEqual(self.wait(b['id'])['operation']['stage'], 'succeeded')
        self.manager.start(a['id'], refresh_only=True, network_route=old)
        self.assertEqual(self.wait(a['id'])['operation']['stage'], 'failed')
        self.assertEqual(len(self.spawned), 1)
        device.observe.side_effect = client_network.NetworkError('fixture observation unavailable')
        self.manager.start(a['id'], refresh_only=True, network_route=fresh)
        unavailable = self.wait(a['id'])
        self.assertEqual(unavailable['operation']['failure']['category'], 'locallyPaused')
        self.assertNotIn('确认已失效', unavailable['operation']['detail'])
        self.assertEqual(len(self.spawned), 1)

    def test_interrupted_device_poll_reauthorizes_only_after_matching_shared_ack(self):
        self.run_interrupted_device_poll("confirmed_generation_changed")

    def test_device_poll_transport_failure_with_only_prior_connections(self):
        self.run_interrupted_device_poll("prior_connections_only")

    def test_saved_same_identity_credential_restores_interrupted_task_without_device_code(self):
        self.run_interrupted_device_poll("confirmed_generation_changed", verify_saved=True)

    def test_saved_login_changed_after_read_does_not_publish_or_clear_pause(self):
        self.run_interrupted_device_poll("confirmed_generation_changed", verify_saved=True, verification_outcome='changed_after_read')

    def test_saved_login_quota_failure_retains_task_without_login_or_retry(self):
        self.run_interrupted_device_poll("confirmed_generation_changed", verify_saved=True, verification_outcome='prequota_failure')

    def test_saved_login_local_commit_resumes_without_repeating_provider_work(self):
        self.run_interrupted_device_poll("confirmed_generation_changed", verify_saved=True, verification_outcome='save_failure')

    def run_interrupted_device_poll(self, expected_evidence, *, verify_saved=False, verification_outcome=None):
        import copy
        from agent_monitor.accounts import account_holds, codex_accounts as ca
        from agent_monitor.snapshots import exporter

        self.manager.close()
        self.manager = ca.Manager(self.root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        account, initial = self.seed()
        pid = account['id']
        path = self.manager.directory(pid) / 'codex/auth.json'
        local = account_holds.controls(self.manager.root.parent, account['account_id'], account['email'])
        state = self.manager.controls.read('codex')
        self.manager.controls.resume('codex', state['pause']['id'])
        previous = state['last_recovery']
        request = previous['request']
        request.update(operation_id=self.original_id, pause_scope='account')
        previous['original_pause'] = {**state['pause'], 'id': request['pause_id']}
        local.root.mkdir(parents=True)
        state['rejected_credentials'] = {quota.credential_digest(path): 1}
        local._save('codex', state)

        def incident():
            from scripts import verify_quota_updates as verify
            with mock.patch.object(exporter, 'ROOT', self.root), mock.patch('agent_monitor.hub_config.is_hub', return_value=True):
                observed = quota_recovery.local_status(profile='monitor-'+pid, pause_scope='account', incident=True)
            return verify.source_incident(dict(observed, machine=request["machine"]), request["machine"], "account", "monitor-"+pid)

        # The old failed renewal emitted a replacement pause without a source.
        # Identify it by its retained receipt, never just the latest operation.
        renewal = incident()
        self.assertIsNotNone(renewal["operation"])
        with mock.patch.dict(request, operation_id="unrelated"):
            local._save('codex', state)
            self.assertIsNone(incident()["operation"])
        local._save('codex', state)

        initial['pause_scope'] = 'account'
        self.scenario = 'login_unknown_failure'
        self.start(account, initial)
        failed = self.wait(pid)['operation']
        shared = self.manager.controls.read('codex')['pause']
        self.assertEqual(shared['source']['operation_id'], failed['id'])
        self.assertFalse(local.read('codex')['pause'].get('probe_attempt'))
        # Recreate the retained official notification and the scoped device bridge facts.
        record = self.manager.read(path.parent.parent)
        op = record['operation']
        prior_context = {'operation_id':self.original_id, 'device':{'id':'fixture-device','label':'laptop'},
                         'preview':{'generation':3}}
        op['recovery']['original_operation']['network_context'] = prior_context
        op['network_context'] = {**prior_context, 'operation_id':op['id']}
        op['diagnostics']['login_completion'] = {'success':False, 'detail':
            'error sending request for url (https://auth.openai.com/api/accounts/deviceauth/token)'}
        scope = 'a' * 32
        auth_origin, business_origin = 'https://auth.openai.com', 'https://chatgpt.com'
        events = [{'result':'connected', 'target':origin, 'scope':scope, 'generation':3}
                  for origin in [auth_origin, business_origin] * 18]
        if expected_evidence == 'confirmed_generation_changed':
            events.extend({'result':expected_evidence, 'target':origin, 'scope':scope, 'generation':4}
                          for origin in (auth_origin, business_origin))
        op['diagnostics']['network'] = {'coverage':'recent_connections_only', 'events':events}
        self.manager.save(path.parent.parent, record)
        state = local.read('codex')
        def binding(record=record, state=state):
            return self.manager.reauthorization_binding(record, state, pause_scope='account')
        self.assertIsNone(binding(), 'the shared hold is independently authoritative')
        with (mock.patch.object(exporter, 'ROOT', self.root),
              mock.patch('agent_monitor.hub_config.is_hub', return_value=True),
              mock.patch.object(ca, 'manager', self.manager)):
            def held_account():
                return quota_recovery.local_status(profile='monitor-'+pid, pause_scope='account')['account']
            before = held_account()
            interrupted = incident()
            self.assertEqual(interrupted["operation"], renewal["operation"])
            self.assertNotEqual(interrupted["pause"], renewal["pause"])
            self.assertEqual(before.get('login_transport_evidence'), expected_evidence)
            self.assertIsNone(before['login_recovery'])
            self.manager.save(path.parent.parent, {**record, 'operation': {**op, 'id': 'unrelated'}})
            self.assertNotIn('login_transport_evidence', held_account())
            self.assertIsNone(incident()["operation"])
            self.manager.save(path.parent.parent, record)
        self.manager.controls.resume('codex', shared['id'])
        current = binding()
        expected = {k:v for k,v in initial.items() if k!='pause_scope'}
        self.assertEqual(current, {**expected, 'pause_id':state['pause']['id']})
        self.assertEqual(current['operation_id'], self.original_id)
        legacy_shared = self.manager.controls.read('codex')
        legacy_shared.pop('acknowledgements', None)
        self.manager.controls._save('codex', legacy_shared)
        legacy_local = copy.deepcopy(state)
        legacy_local['pause'].pop('shared_pause_id', None)
        self.assertEqual(self.manager.reauthorization_binding(record, legacy_local, pause_scope='account'), current)
        # Another account's ordinary pause/resume must not consume this
        # account's explicit acknowledgement or its original task binding.
        import uuid
        other = self.manager.controls.acquire('codex')
        other.pause('operationFailed', source={'profile_id': str(uuid.uuid4()),
            'operation_id': str(uuid.uuid4()), 'action': 'login'})
        other.close()
        self.assertIsNone(binding(), 'an active shared risk still blocks A')
        other_pause = self.manager.controls.read('codex')['pause']
        self.manager.controls.resume('codex', other_pause['id'])
        self.assertEqual(binding(), current, 'B must not erase the acknowledged A task')
        with self.assertRaises(ca.ActionError):
            self.start(account, {**current, 'pause_scope':'account'})
        old_auth = path.read_text()
        changed_auth = json.loads(old_auth)
        changed_auth["tokens"]["access_token"] = "replaced-fixture"
        path.write_text(json.dumps(changed_auth))
        self.assertIsNone(binding(), 'a changed credential needs its own verification')
        # A browser SDK can save the new matching identity and exit before the
        # identity RPC returns. Admission still requires this exact incident's
        # shared acknowledgement and proof quota dispatch had not started.
        browser_op = {**op, "login_method":"browser", "browser_quota_dispatched":False,
                      "failure":{"stage":"login","category":"processExited"}, "diagnostics":{}}
        browser_record = {**record, "operation":browser_op}
        shared_ack = self.manager.controls.read("codex")
        browser_saved = quota.saved_login_binding(browser_record, state, shared_ack, path)
        self.assertEqual(browser_saved["operation_id"], self.original_id)
        self.assertEqual(browser_saved["credential_digest"], quota.credential_digest(path))
        self.assertIsNone(quota.interrupted_login_binding(browser_record, state, shared_ack, path))
        self.assertIsNone(quota.saved_login_binding(browser_record, state, {**shared_ack, "pause":shared}, path))
        for unsupported in ({**browser_op, "browser_quota_dispatched":True},
                            {k:v for k,v in browser_op.items() if k != "browser_quota_dispatched"},
                            {**browser_op, "failure":{"stage":"reading","category":"processExited"}}):
            self.assertIsNone(quota.saved_login_binding({**record,"operation":unsupported},state,shared_ack,path))
        with mock.patch.object(exporter, 'ROOT', self.root), mock.patch('agent_monitor.hub_config.is_hub', return_value=True), mock.patch.object(ca, 'manager', self.manager):
            changed_status = quota_recovery.local_status(profile='monitor-'+pid, pause_scope='account')
            self.assertIsNone(changed_status['account']['login_recovery'])
            self.assertTrue(changed_status['account']['replacement_credential_available'])
            self.assertEqual(changed_status['account']['credential_recovery']['operation_id'], self.original_id)
            self.assertEqual(changed_status['account']['credential_recovery']['credential_digest'], quota.credential_digest(path))
        path.write_text(old_auth)
        for name in ('spent', 'foreign-scope', 'provider-error', 'no-auth-target', 'changed-identity',
                     'wrong-parent', 'later-connection', 'mixed-generation', 'message-sent', 'other-pause-generation'):
            with self.subTest(name=name):
                r, held = copy.deepcopy(record), copy.deepcopy(state)
                action = r['operation']
                if name == 'spent': held['pause']['probe_attempt'] = {'id':'used'}
                if name == 'other-pause-generation': held['pause']['shared_pause_id'] = 'f'*32
                if name == 'foreign-scope': action['diagnostics']['network']['events'][0]['scope']='b'*32
                if name == 'provider-error': action['diagnostics']['login_completion']['detail']='unspecified failure'
                observed = action['diagnostics']['network']['events']
                if name == 'no-auth-target':
                    for event in observed: event['target'] = business_origin
                if name == 'mixed-generation': observed[-1]['generation'] = 5
                if name == 'later-connection':
                    observed.append({'result':'connected','target':auth_origin,'scope':scope,'generation':4})
                if name == 'message-sent': action['message_status'] = 'succeeded'
                if name == 'changed-identity': r['email']='unrelated@example.test'
                if name == 'wrong-parent': action['recovery']['operation_id']='unrelated'
                self.assertIsNone(self.manager.reauthorization_binding(r, held, pause_scope='account'))
        if expected_evidence == 'prior_connections_only':
            diagnostics = op['diagnostics']
            latest = copy.deepcopy(diagnostics['network'])
            diagnostics['network_at_failure'] = {**latest, 'generation':5}
            self.assertEqual(quota.device_poll_transport_evidence(op), 'prior_connections_only')
            self.assertEqual(binding(), current)
            latest['generation'] = 4
            latest['events'].extend({'result':'confirmed_generation_changed', 'target':origin, 'scope':scope,
                                     'generation':4} for origin in (auth_origin, business_origin))
            diagnostics['network_at_failure'] = latest
            self.assertEqual(quota.device_poll_transport_evidence(op), 'confirmed_generation_changed')
            self.assertEqual(binding(), current)
            diagnostics['network_at_failure'] = {**latest, 'generation':5}
            self.assertEqual(binding(), current, 'a later global generation does not undo a recorded tunnel closure')
            repeated = {**latest, 'generation':6, 'events':[
                *latest['events'], {**latest['events'][-2], 'generation':6}]}
            diagnostics['network_at_failure'] = repeated
            self.assertEqual(quota.device_poll_transport_evidence(op), 'confirmed_generation_changed')
            self.assertEqual(binding(), current)
            for unusable in (None, {}, {'coverage':'recent_connections_only','events':[]},
                             {k:v for k,v in repeated.items() if k != 'generation'},
                             {**repeated, 'events':[*repeated['events'], latest['events'][-1]]},
                             {**repeated, 'events':[*repeated['events'], {**events[0], 'generation':6}]},
                             {**latest, 'generation':3}, {**latest, 'events':[events[0], {'scope':'b'*32}]}):
                diagnostics['network_at_failure'] = unusable
                self.assertIsNone(binding(), 'old connections cannot override a newer unusable observation')
            del diagnostics['network_at_failure']
        if verify_saved:
            path.write_text(json.dumps(changed_auth))
            old_auth = path.read_text()
            current = self.manager.reauthorization_binding(record, state, pause_scope='account', verify_saved=True)
        mode = 'verify_login' if verify_saved else 'reauthorize'
        key = 'credential_recovery' if verify_saved else 'login_recovery'
        from agent_monitor.network import client_network
        import time
        device = mock.Mock(id='fixture-device', label='laptop', secret='fixture-secret', capabilities=set())
        device.server.server_port = 9
        routes = {origin:'DIRECT' for origin in client_network.PREVIEW_ORIGINS}
        route = client_network.ConfirmedRoute(device, {'generation':4, 'routes':routes, 'observed_at':time.time()})
        device.observe.return_value = {'generation':4, 'routes':routes}
        with mock.patch.object(exporter, 'ROOT', self.root), mock.patch('agent_monitor.hub_config.is_hub', return_value=True), mock.patch.object(ca, 'manager', self.manager), mock.patch.object(ca.network_policy, 'endpoint', side_effect=lambda: ca.network_policy._selected_route.get()):
            profile = 'monitor-'+pid
            status = quota_recovery.local_status(profile=profile, pause_scope='account')
            self.assertEqual(status['account'][key], {**current, 'pause_scope':'account'})
            if not verify_saved:
                self.assertEqual(status['account']['login_transport_evidence'], expected_evidence)
            args = {**status['account'][key], 'mode':mode, 'profile':profile}
            context = status['network_context']
            self.assertEqual(context, quota_recovery.managed_network_context(args, context))
            with self.assertRaises(ca.ActionError):
                quota_recovery.managed_network_context({**args, 'mode':'renew_auth'}, context)
            self.manager.bind_recovery_network(pid, self.original_id, current['pause_id'], context, route,
                mode=mode, pause_scope='account')
            # Change the file after the worker owns both admission locks, before
            # the account probe may be consumed. The queued job must roll back.
            previous_view = self.manager.view(path.parent.parent)
            previous_state = local.read('codex')
            previous_shared = self.manager.controls.read('codex')
            previous_calls = self.calls(account)
            peers = len(self.spawned)
            if not verify_saved:
                with self.assertRaisesRegex(ca.RecoveryNotStarted, "原设备当前不支持浏览器授权回调"):
                    self.manager.start_reauthorization(pid, status['account'][key],
                        publication=self.publication, network_route=route)
                self.assertEqual(local.read('codex'), previous_state)
                self.assertEqual(self.manager.controls.read('codex'), previous_shared)
                self.assertEqual(self.manager.view(path.parent.parent)['operation'], previous_view['operation'])
                self.assertEqual(self.calls(account), previous_calls)
                device.capabilities.add(ca.browser_recovery.CAPABILITY)
                # Keep the established worker/lock/probe fixture for the new
                # protocol. Native OAuth and callback transport have separate tests.
                fake_browser = mock.Mock(received=True, want_egress=True, needs_confirmation=False)
                fake_browser.offer.return_value = "https://auth.openai.com/oauth/authorize"
                fake_browser.select_route.return_value = route
                self.scenario = "deferred_login"
                fake_browser.allow_outbound.side_effect = (path.parent.parent / "authorize").touch
                fake_browser.endpoint = route.endpoint
                transition = mock.patch.object(ca.browser_recovery, "BrowserLogin", return_value=fake_browser)
                transition.start()
                self.addCleanup(transition.stop)
            if verify_saved and verification_outcome is None:
                # Route.consume preceded this queue. A later mismatch or unknown
                # observation must leave A's original task and probe untouched.
                for observation in ({'generation':5, 'routes':routes}, {},
                                    client_network.NetworkError('fixture observation unavailable')):
                    with self.subTest(queued_route=type(observation).__name__):
                        with mock.patch.object(self.manager, 'launch') as launch:
                            self.manager.start_reauthorization(pid, status['account'][key],
                                publication=self.publication, network_route=route, verify_saved=True)
                        device.observe.side_effect = observation if isinstance(observation, Exception) else None
                        device.observe.return_value = observation
                        self.manager.launch(launch.call_args.args[0])
                        restored = self.wait(pid)
                        self.assertEqual(restored['operation'], previous_view['operation'])
                        self.assertEqual(local.read('codex'), previous_state)
                        self.assertEqual(len(self.spawned), peers)
                        self.assertIsNone(self.manager.controls.read('codex').get('pause'))
                device.observe.side_effect = None
                device.observe.return_value = {'generation':5, 'routes':routes}
                fresh = client_network.ConfirmedRoute(device, {'generation':5,'routes':routes,'observed_at':time.time()})
                other = self.account('independent@example.test', 'independent-workspace')
                self.scenario = 'success'
                self.manager.start(other['id'], refresh_only=True, network_route=fresh)
                self.assertEqual(self.wait(other['id'])['operation']['stage'], 'succeeded')
                self.assertEqual(len(self.spawned), peers+1)
                self.assertEqual(local.read('codex'), previous_state)
                with mock.patch.object(self.manager, 'launch') as launch:
                    self.manager.start_reauthorization(pid, status['account'][key],
                        publication=self.publication, network_route=route, verify_saved=True)
                self.manager.launch(launch.call_args.args[0])
                self.assertEqual(self.wait(pid)['operation'], previous_view['operation'])
                self.assertEqual(len(self.spawned), peers+1, 'B success cannot revalidate A old confirmation')
                self.assertEqual(local.read('codex'), previous_state)
                peers += 1
                # Subsequent cases use a new independently observed confirmation.
                route = client_network.ConfirmedRoute(device, {'generation':5,'routes':routes,'observed_at':time.time()})
            lock = ca.Controls._lock
            for change in ('same_account_new_access', 'different_workspace', 'removed_file'):
                with self.subTest(queued_credential=change):
                    entered = []
                    def acquire_lock(control, provider, cancelled, timeout):
                        handle = lock(control, provider, cancelled, timeout)
                        if control.root == local.root:
                            entered.append(True)
                            if change == 'removed_file':
                                path.unlink()
                            else:
                                auth = json.loads(old_auth)
                                if change == 'different_workspace':
                                    auth['tokens']['account_id'] = 'other-workspace'
                                else:
                                    auth['tokens']['access_token'] = 'new-fixture-access'
                                path.write_text(json.dumps(auth))
                        return handle
                    with mock.patch.object(self.manager, 'launch') as launch:
                        queued = self.manager.start_reauthorization(
                            pid, status['account'][key], publication=self.publication, network_route=route, verify_saved=verify_saved)
                    with mock.patch.object(ca.Controls, '_lock', acquire_lock):
                        self.manager.launch(launch.call_args.args[0])
                        restored = self.wait(pid)
                    self.assertEqual(entered, [True])
                    self.assertNotEqual(launch.call_args.args[0][1]['operation']['id'], previous_view['operation']['id'])
                    self.assertFalse(restored['busy'])
                    self.assertEqual(restored['operation'], previous_view['operation'])
                    self.assertEqual(restored['last_failure'], previous_view['last_failure'])
                    self.assertEqual(local.read('codex'), previous_state)
                    shared_now = self.manager.controls.read('codex')
                    self.assertIsNone(shared_now.get('active'))
                    self.assertIsNone(shared_now.get('pause'))
                    self.assertEqual(shared_now['last_pause'], previous_shared['last_pause'])
                    if verify_saved:
                        self.assertEqual(self.calls(account), previous_calls)
                        self.assertEqual(len(self.spawned), peers)
                    else:
                        local_calls = self.calls(account)[len(previous_calls):]
                        self.assertEqual([item["method"] for item in local_calls], ["initialize", "initialized", "account/login/start"])
                        self.assertEqual(local_calls[-1]["params"]["type"], "chatgpt")
                        fake_browser.allow_outbound.assert_not_called()
                        previous_calls = self.calls(account)
                    path.write_text(old_auth)
            self.scenario = ('prequota_failure' if verification_outcome == 'prequota_failure' else
                             'success' if verify_saved else 'deferred_login')
            from contextlib import ExitStack
            from agent_monitor.quota import quota_service
            with ExitStack() as faults:
                if verification_outcome == 'changed_after_read':
                    original_read = quota.read_bound
                    def change_after_read(*args, **kwargs):
                        result = original_read(*args, **kwargs)
                        changed = json.loads(path.read_text())
                        changed['tokens']['access_token'] = 'unapproved-later-generation'
                        path.write_text(json.dumps(changed))
                        return result
                    faults.enter_context(mock.patch.object(quota, 'read_bound', side_effect=change_after_read))
                if verification_outcome == 'save_failure':
                    faults.enter_context(mock.patch.object(quota_service, 'record_codex_reading', side_effect=OSError('fixture save failure')))
                self.manager.start_reauthorization(
                    pid, status['account'][key], publication=self.publication, network_route=route, verify_saved=verify_saved)
                success = self.wait(pid)
            if verification_outcome:
                self.assertEqual(success['operation']['stage'], 'failed')
                self.assertEqual(success['operation']['recovery']['original_operation']['id'], self.original_id)
                self.assertIsNotNone(local.read('codex').get('pause'))
                methods = [c.get('method') for c in self.calls(account)]
                self.assertEqual(methods.count('account/login/start'), 1)
                self.assertEqual(methods.count('account/rateLimits/read'), 1)
                self.assertNotIn('turn/start', methods)
                if verification_outcome != 'save_failure':
                    self.assertIsNone(success['operation'].get('candidate_quota'))
                    return
                before_commit = self.calls(account)
                retained = incident()
                self.assertNotEqual(retained["pause"], interrupted["pause"])
                self.assertEqual(retained["operation"], interrupted["operation"])
                self.assertIsNotNone(retained.get("pending_reading_at"))
                self.manager.commit_saved_recovery(pid, success['operation']['id'], local.read('codex')['pause']['id'],
                    publication=self.publication, pause_scope='account')
                success = self.manager.view(path.parent.parent)
                self.assertEqual(self.calls(account), before_commit)
        self.assertEqual(success['operation']['stage'], 'succeeded', success['operation'].get('detail'))
        self.assertEqual(success['operation']['id'], self.original_id)
        self.assertEqual(success['operation']['recovery']['interrupted_login']['id'], failed['id'])
        self.assertNotIn('recovery', success['operation']['recovery']['interrupted_login'])
        self.assertEqual(success['operation']['network_context']['preview']['generation'], 3)
        self.assertEqual(local.read('codex')['last_recovery']['network_context']['preview']['generation'], route.approval_context['generation'])
        self.assertIsNone(local.read('codex').get('pause'))
        self.assertEqual(local.read('codex')['last_recovery']['request']['mode'], mode)
        from scripts import verify_quota_updates as verify
        current = incident()
        report = {"accounts": {current["member"]: {"active": True}},
                  "incident": {"management_machine": request["machine"]}}
        def reasons(baseline):
            return {item["reason"] for item in verify.source_findings(current, report,
                    dict(report, source_incident=baseline))}
        if verification_outcome == 'save_failure':
            self.assertIn("original_source_recovery_unverified", reasons(interrupted))
            self.assertEqual(reasons(retained), set())
            self.assertIn("source_reading_unverified", reasons(dict(retained, pending_reading_at=None)))
            self.assertIn("source_reading_unverified", reasons(dict(retained, pending_login_operation="other")))
            self.assertIn("source_reading_unverified", reasons(dict(retained,
                pending_reading_at=retained["pending_reading_at"] - 1)))
            self.assertIn("original_source_recovery_unverified", reasons(dict(retained, operation="other")))
        else:
            self.assertEqual(reasons(interrupted), set())
        self.assertIn("original_source_recovery_unverified", reasons(renewal))
        self.assertIn("original_source_recovery_unverified", reasons(dict(interrupted, operation="other")))
        methods = [c.get('method') for c in self.calls(account)]
        self.assertEqual(methods.count('account/login/start'), 1 if verify_saved else 5)
        if not verify_saved:
            fake_browser.allow_outbound.assert_called_once_with()
        self.assertEqual(methods.count('account/rateLimits/read'), 1)
        self.assertNotIn('turn/start', methods)

    def test_same_identity_login_and_one_quota_restore_original_task_and_pause(self):
        account,binding = self.seed()
        self.start(account,binding)
        result = self.wait(account['id'])
        methods = [c['method'] for c in self.calls(account) if 'id' in c]
        self.assertEqual(methods,['initialize','account/login/start','account/read','account/rateLimits/read'])
        self.assertEqual(result['operation']['id'],self.original_id)
        self.assertEqual(result['operation']['stage'],'succeeded')
        self.assertEqual(result['last_failure']['id'],self.original_id)
        self.assertEqual(result['last_failure']['stage'],'failed')
        self.assertEqual(result['quota_batch_result']['stage'],'succeeded')
        state = self.manager.controls.read('codex')
        self.assertIsNone(state.get('pause'))
        self.assertIsNone(state.get('active'))
        self.assertTrue(state['last_recovery']['ok'])
        self.assertEqual(state['last_recovery']['authentication_recovery']['initial_failure']['http_status'],401)
        self.assertTrue((self.root/'quota_snapshot.json').exists())

    def test_ordinary_login_stays_paused_and_wrong_binding_never_starts(self):
        from agent_monitor.accounts.codex_accounts import ActionError
        account,binding = self.seed()
        with self.assertRaises(ActionError):
            self.manager.start_reauthorization(account['id'],{**binding,'account_label':'other@example.test'},publication=self.publication)
        self.assertEqual(self.spawned,[])
        self.manager.start(account['id'],login_only=True)
        result = self.wait(account['id'])
        self.assertEqual(result['operation']['failure']['category'],'locallyPaused')
        self.assertEqual(self.spawned,[])

    def test_changed_pause_before_admission_starts_no_peer(self):
        account,binding=self.seed()
        original=self.manager.read(self.manager.directory(account['id']))
        with mock.patch.object(self.manager,'launch') as launch:
            self.start(account,binding)
            prepared=launch.call_args.args[0]
        state=self.manager.controls.read('codex');state['pause']['id']='a'*32
        self.manager.controls._save('codex',state)
        self.manager.launch(prepared)
        result=self.wait(account['id'])
        self.assertEqual(result['operation'],original['operation'])
        self.assertEqual(self.manager.controls.read('codex'),state)
        self.assertEqual(self.spawned,[])

    def test_cancel_and_manager_restart_retain_original_quota_binding(self):
        from agent_monitor.accounts import codex_accounts as ca
        account,binding=self.seed();self.scenario='wait_login'
        self.start(account,binding)
        pending=self.wait(account['id'],'login')
        self.assertEqual(pending['operation']['recovery']['original_operation']['id'],self.original_id)
        self.manager.cancel(account['id']);self.wait(account['id'])
        root=self.manager.root;self.manager.close()
        self.manager=ca.Manager(root);self.addCleanup(self.manager.close)
        result=self.manager.view(self.manager.directory(account['id']))
        self.assertEqual(result['operation']['stage'],'cancelled')
        self.assertEqual(result['operation']['recovery']['original_operation']['id'],self.original_id)
        self.assertIsNone(quota.reauthorization_context(result,self.manager.controls.read('codex')))
        self.assertNotIn('account/rateLimits/read',[c['method'] for c in self.calls(account)])

    def test_wrong_identity_does_not_query_quota_or_clear_pause(self):
        account,binding = self.seed();self.scenario='wrong_workspace'
        self.start(account,binding)
        result=self.wait(account['id'])
        self.assertEqual(result['operation']['stage'],'failed')
        self.assertNotIn('account/rateLimits/read',[c['method'] for c in self.calls(account)])
        self.assertIsNotNone(self.manager.controls.read('codex').get('pause'))
        self.assertEqual(result['operation']['recovery']['original_operation']['id'],self.original_id)

    def test_false_completion_and_save_failure_preserve_recovery_chain(self):
        from agent_monitor.quota import quota_service
        for scenario in ('login_unknown_failure','login_false_saved','login_poll_rate_limit','no_reset','prequota_failure','save_failure'):
            with self.subTest(scenario=scenario):
                account,binding=self.seed();self.scenario='success' if scenario=='save_failure' else scenario
                context = mock.patch.object(quota_service,'record_codex_reading',side_effect=OSError('fixture save failed')) if scenario=='save_failure' else mock.patch.object(quota_service,'record_codex_reading',wraps=quota_service.record_codex_reading)
                with context:
                    self.start(account,binding)
                    result=self.wait(account['id'])
                self.assertEqual(result['operation']['stage'],'failed')
                self.assertEqual(result['operation']['recovery']['original_operation']['id'],self.original_id)
                self.assertIsNotNone(self.manager.controls.read('codex').get('pause'))
                if scenario in ('login_unknown_failure','login_false_saved','login_poll_rate_limit'):
                    self.assertNotIn('account/rateLimits/read',[c['method'] for c in self.calls(account)])
                    self.assertIn('login_completion',result['operation']['diagnostics'])
                    self.assertEqual(self.manager.controls.read('codex')['pause']['failure']['stage'], 'device_login')
                    self.assertNotIn('SECRET_FIXTURE_TOKEN',json.dumps(result['operation']['diagnostics']))
                    self.assertNotIn('synthetic-old-access',json.dumps(result['operation']['diagnostics']))
                if scenario=='login_false_saved':
                    saved=json.loads((self.manager.directory(account['id'])/'codex/auth.json').read_text())
                    self.assertEqual(saved['tokens']['access_token'],'SECRET_FIXTURE_TOKEN')
                if scenario=='login_poll_rate_limit':
                    self.assertEqual(result['operation']['failure']['category'],'loginRateLimited')
                    self.assertEqual(self.manager.login_generation,1)
                # Separate synthetic identity/profile per failure case.
                self.manager.close()
                from agent_monitor.accounts import codex_accounts as ca
                self.manager=ca.Manager(self.root/(scenario+'-next')/'codex-accounts')
                self.addCleanup(self.manager.close)

    def test_normal_quota_view_updates_and_commit_failures_restore_publication(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from agent_monitor.quota import quota_sync
        from agent_monitor.quota.quota_view import QuotaView
        from agent_monitor.snapshots import generation, exporter
        for fault in ('none','publication','final_save','close_save'):
            with self.subTest(fault=fault):
                account,binding=self.seed();self.scenario='success'
                profile='monitor-'+account['id']
                block={'account_id':account['account_id'],'account_label':account['email'],
                    'account_profile':profile,'seven_day_pct':91,'seven_day_resets_at':1900000000,
                    'updated_at':'2026-11-01T00:00:00Z','quota_observation':{'source':'active_query','observed_at':'2026-11-01T00:00:00Z'}}
                machine=SimpleNamespace(name='fixture-owner',ssh_host='fixture-owner',is_self=True)
                current=SimpleNamespace(host=machine.name,meta={'rate_limits':{'codex':{'managed_accounts':[block]},'claude':{}},
                    'source_host_identity':'fixture-host','generated_at':'2026-11-01T00:00:00Z'})
                admission=SimpleNamespace(admitted=[current],config=SimpleNamespace(by_name={machine.name:machine},self_machine=machine))
                publisher=quota_sync.Manager(self.manager.root.parent/('machine-quota-'+fault+'.json'))
                view=QuotaView(mock.Mock(),publisher)
                @contextmanager
                def snapshot():
                    yield admission
                self.publication=lambda fresh:publisher.managed_recovery_publication(machine,profile,fresh,
                    expected_source='wrong-source' if fault=='publication' else 'fixture-host')
                save=self.manager.controls._save;injected=[];terminal_saves=[]
                def save_state(provider,state):
                    if not state.get('pause') and (state.get('last_recovery') or {}).get('ok') is True:
                        terminal_saves.append(True)
                        if fault=='close_save' and len(terminal_saves)>1:
                            raise OSError('fixture redundant terminal save failed')
                    if fault=='final_save' and not injected and not state.get('pause') and (state.get('last_recovery') or {}).get('ok') is True:
                        injected.append(True);raise OSError('fixture final state save failed')
                    return save(provider,state)
                with mock.patch.object(generation,'generation_admission_snapshot',snapshot), \
                     mock.patch.object(exporter,'exporter_version',return_value='0'*40), \
                     mock.patch('agent_monitor.quota.quota_view.hub.enabled',return_value=True), \
                     mock.patch.object(self.manager.controls,'_save',side_effect=save_state):
                    before=view.live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct']
                    self.start(account,binding);result=self.wait(account['id'])
                    after=view.live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct']
                    reopened=QuotaView(mock.Mock(),quota_sync.Manager(publisher.path))
                    self.assertEqual(reopened.live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'],after)
                self.assertEqual(before,91)
                state=self.manager.controls.read('codex')
                if fault in ('none','close_save'):
                    self.assertEqual(after,0)
                    self.assertEqual(result['operation']['id'],self.original_id)
                    self.assertEqual(result['operation']['stage'],'succeeded')
                    self.assertIsNone(state.get('pause'))
                    self.assertIsNone(state.get('active'))
                    self.assertEqual(len(terminal_saves),1)
                    self.assertNotIn(account['id'],self.manager.jobs)
                    if fault=='close_save':
                        local=self.manager.controls.acquire('codex')
                        local.close()
                    self.assertEqual(state['last_recovery']['previous_recovery']['authentication_recovery']['outcome'],'no_new_credentials')
                else:
                    self.assertEqual(after,91)
                    self.assertIsNotNone(state.get('pause'))
                    self.assertFalse(state['last_recovery']['ok'])
                    self.assertEqual(result['operation']['stage'],'failed')
                    self.assertEqual(result['operation']['failure']['stage'],'saving')
                    self.assertEqual(result['operation']['recovery']['original_operation']['id'],self.original_id)
                    self.assertEqual(result['operation']['diagnostics']['local_commit']['stage'],'recovery_commit')
                    self.assertEqual(state['pause']['failure']['stage'],'recovery_commit')


    def test_first_monitor_observation_reaches_cache_publication_and_view(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from agent_monitor.quota import quota_sync, quota_service
        from agent_monitor.quota.quota_view import QuotaView
        from agent_monitor.snapshots import generation, exporter
        account, binding = self.seed(cached=False)
        profile = 'monitor-' + account['id']
        machine = SimpleNamespace(name='fixture-owner', ssh_host='fixture-owner', is_self=True)
        current = SimpleNamespace(host=machine.name, meta={'rate_limits': {'codex': {}, 'claude': {}},
            'source_host_identity': 'fixture-host', 'generated_at': '2026-11-01T00:00:00Z'})
        admission = SimpleNamespace(admitted=[current], config=SimpleNamespace(by_name={machine.name: machine}, self_machine=machine))
        publisher = quota_sync.Manager(self.root / 'machine_quota.json')
        @contextmanager
        def snapshot():
            yield admission
        self.publication = lambda fresh: publisher.managed_recovery_publication(machine, profile, fresh, expected_source='fixture-host')
        with mock.patch.object(generation, 'generation_admission_snapshot', snapshot), mock.patch.object(exporter, 'exporter_version', return_value='0'*40), mock.patch('agent_monitor.quota.quota_view.hub.enabled', return_value=True):
            self.start(account, binding)
            result = self.wait(account['id'])
            self.assertEqual(result['operation']['stage'], 'succeeded')
            view = QuotaView(mock.Mock(), publisher)
            rows = view.live_from_admission(admission)['codex']['accounts']
            self.assertEqual(rows[0]['seven_day_used_pct'], 0)
            reopened = quota_sync.Manager(publisher.path)
            self.assertEqual(QuotaView(mock.Mock(), reopened).live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'], 0)
            from datetime import datetime, timezone, timedelta
            after = {**result['operation']['after'], 'seven_day_used_pct':42,
                'observed_at':(datetime.now(timezone.utc)+timedelta(seconds=1)).isoformat()}
            with mock.patch.object(quota, 'read_bound', return_value=after):
                self.manager.start(account['id'], refresh_only=True)
                refreshed = self.wait(account['id'])
            self.assertEqual(refreshed['operation']['after']['seven_day_used_pct'],42)
            normal = view.live_from_admission(admission)['codex']['accounts'][0]
            self.assertEqual(normal['seven_day_used_pct'],42)
            self.assertEqual(normal['updated_at'],after['observed_at'])
            self.assertEqual(QuotaView(mock.Mock(),quota_sync.Manager(publisher.path)).live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'],42)
            with mock.patch.object(quota_service, 'read_cache', side_effect=PermissionError('synthetic unreadable local quota cache')), mock.patch('agent_monitor.quota.quota_sync.diagnostics.monitor.record_failure') as diagnostic:
                self.assertEqual(view.live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'],0)
                self.assertTrue(publisher.status()['cache_error'])
                diagnostic.assert_called()
            self.assertEqual(view.live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'],42)
            self.assertIsNone(publisher.status()['cache_error'])
            current.meta['source_host_identity'] = 'different-host'
            self.assertFalse(publisher.merge(current, machine)['codex'].get('managed_accounts'))
            current.meta['source_host_identity'] = 'fixture-host'
            cold = quota_sync.Manager(self.root/'cold_machine_quota.json')
            with mock.patch.object(generation,'self_certified_host_identity',return_value='different-host'):
                self.assertFalse(cold.merge(current,machine)['codex'].get('managed_accounts'))
            self.assertEqual(cold.merge(current,machine)['codex']['managed_accounts'][0]['seven_day_pct'],42)
            unavailable = generation.GenerationError('synthetic missing host identity')
            with mock.patch.object(generation,'self_certified_host_identity',side_effect=unavailable), mock.patch('agent_monitor.quota.quota_sync.diagnostics.monitor.record_failure') as diagnostic:
                self.assertEqual(view.live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'],0)
                self.assertTrue(publisher.status()['cache_error'])
                diagnostic.assert_called()
                self.assertEqual(quota_sync.diagnostics.failure_details(unavailable)['error_type'],'GenerationError')
            record = self.manager.read(self.manager.directory(account['id']))
            record['email'] = 'changed@example.test'
            self.manager.save(self.manager.directory(account['id']), record)
            self.assertFalse(publisher.merge(current, machine)['codex']['managed_accounts'])
            record['email'] = account['email']
            self.manager.save(self.manager.directory(account['id']), record)
            remote = SimpleNamespace(name=machine.name, ssh_host=machine.ssh_host, is_self=False)
            self.assertFalse(publisher.merge(current, remote)['codex']['managed_accounts'])
            (self.manager.directory(account['id']) / 'profile.json').unlink()
            self.assertFalse(publisher.merge(current, machine)['codex']['managed_accounts'])
        cache = quota_service.read_cache(self.root / 'quota_snapshot.json')['codex']['managed_accounts']
        self.assertEqual(cache[0]['account_profile'], profile)
        self.assertIn('network', self.manager.controls.read('codex')['last_recovery'])

    def failed_commit(self):
        from contextlib import contextmanager
        account, binding = self.seed(cached=False)
        @contextmanager
        def broken(block):
            raise OSError('synthetic local publication failure')
            yield
        self.publication = broken
        self.start(account, binding)
        result = self.wait(account['id'])
        self.assertEqual(result['operation']['stage'], 'failed')
        pause = self.manager.controls.read('codex')['pause']
        self.assertIsNotNone(quota.local_commit_context(result, self.manager.controls.read('codex')))
        return account, result, pause

    def test_reauthorization_is_pending_until_publication_and_settlement(self):
        from contextlib import contextmanager
        from agent_monitor.accounts.codex_accounts import ActionError, Manager
        from agent_monitor.snapshots import exporter

        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)

        account, binding = self.seed()
        pid = account["id"]
        directory = self.manager.directory(pid)
        prior = {"observed_at": "2023-01-01T00:00:00Z", "seven_day_used_pct": 29}
        previous = self.manager.read(directory)
        previous["last_quota"] = prior
        self.manager.save(directory, previous)
        seen = []
        def observe():
            row = next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
            return (row["operation"]["stage"], row["operation"]["id"], row.get("last_quota"),
                    (row.get("quota_batch_result") or {}).get("stage"))
        def observe_card():
            with mock.patch.object(exporter, "ROOT", service_root), mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
                card = quota_recovery.local_status()["account"]
                self.assertTrue(card["saving_quota"])
                self.assertIsNone(card["local_commit"])
        @contextmanager
        def refused(block):
            seen.append(observe())
            observe_card()
            raise OSError("publication unavailable")
            yield

        self.publication = refused
        self.start(account, binding)
        failed = self.wait(pid)
        self.assertEqual(failed["operation"]["stage"], "failed")
        self.assertEqual(seen[0], ("saving", failed["operation"]["id"], prior, "failed"))
        pause_id = self.manager.controls.read("codex")["pause"]["id"]
        calls = len(self.spawned)
        with self.assertRaises(ActionError):
            self.manager.commit_saved_recovery(pid, failed["operation"]["id"], pause_id, publication=refused)
        self.assertEqual(seen[-1], ("saving", failed["operation"]["id"], prior, "failed"))
        self.assertEqual(observe(), ("failed", failed["operation"]["id"], prior, "failed"))

        @contextmanager
        def publish(block):
            seen.append(observe())
            observe_card()
            yield
        saved = self.manager.commit_saved_recovery(pid, failed["operation"]["id"], pause_id, publication=publish)
        self.assertEqual(seen[-1], ("saving", failed["operation"]["id"], prior, "failed"))
        self.assertEqual(len(self.spawned), calls)
        self.assertEqual(saved["operation"]["id"], self.original_id)
        self.assertEqual(observe(), ("succeeded", self.original_id, saved["operation"]["after"], "succeeded"))
        self.assertNotIn("pause", self.manager.controls.read("codex"))

    def test_local_commit_uses_retained_result_and_rejects_replay(self):
        from contextlib import nullcontext
        from agent_monitor.accounts.codex_accounts import ActionError
        account, result, pause = self.failed_commit()
        count = len(self.spawned)
        with mock.patch.object(self.manager, 'open_rpc') as rpc:
            saved = self.manager.commit_saved_recovery(account['id'], result['operation']['id'], pause['id'], publication=lambda block: nullcontext())
            rpc.assert_not_called()
        self.assertEqual(len(self.spawned), count)
        self.assertEqual(saved['operation']['id'], self.original_id)
        self.assertEqual(saved['operation']['stage'], 'succeeded')
        state = self.manager.controls.read('codex')
        self.assertNotIn('pause', state)
        self.assertNotIn('active', state)
        self.assertEqual(state['last_pause']['id'], pause['id'])
        with self.assertRaises(ActionError):
            self.manager.commit_saved_recovery(account['id'], result['operation']['id'], pause['id'], publication=lambda block: nullcontext())

    def interrupt_local_commit(self, at):
        account, failed, pause = self.failed_commit()
        pid = account["id"]
        run_commit_until_exit(self, pid, failed["operation"]["id"], pause["id"], "saved", at)
        return pid, failed, pause

    def test_restart_before_local_publication_can_finish_saved_result(self):
        from contextlib import nullcontext
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.snapshots import exporter
        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        pid, failed, pause = self.interrupt_local_commit("before-publication")
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
            binding = quota_recovery.local_status()["account"]["local_commit"]
            self.assertEqual(binding["operation_id"], failed["operation"]["id"])
            self.assertEqual(binding["quota_operation_id"], self.original_id)
            self.assertEqual(binding["reading_observed_at"], failed["operation"]["candidate_quota"]["observed_at"])
            self.assertEqual(binding["mode"], "reauthorize")
        row = next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
        self.assertEqual(row["operation"]["stage"], "interrupted")
        self.assertEqual(row["operation"]["candidate_quota"], failed["operation"]["candidate_quota"])
        state = self.manager.controls.read("codex")
        self.assertEqual(state["pause"]["id"], pause["id"])
        self.assertIsNotNone(quota.local_commit_context(row, state))
        with mock.patch.object(self.manager, "open_rpc") as rpc:
            saved = self.manager.commit_saved_recovery(pid, failed["operation"]["id"], pause["id"],
                                                       publication=lambda _: nullcontext())
            rpc.assert_not_called()
        self.assertEqual(saved["operation"]["id"], self.original_id)
        self.assertEqual(saved["operation"]["stage"], "succeeded")

    def test_restart_after_settlement_preserves_exact_result_across_later_receipts(self):
        pid, failed, _ = self.interrupt_local_commit("after-settlement")
        directory = self.manager.directory(pid)
        pending = json.loads((directory / "profile.json").read_text())
        self.assertEqual(pending["operation"]["stage"], "saving")
        state = self.manager.controls.read("codex")
        self.assertNotIn("pause", state)
        state["last_recovery"] = {"ok": False, "request": {"profile": "unrelated"}}
        marker = state["profile_commits"][pid]
        state["profile_commits"][pid] = {**marker, "id": "unrelated"}
        self.manager.controls._save("codex", state)
        self.assertEqual(self.manager.read(directory)["operation"]["stage"], "saving")
        state["profile_commits"][pid] = marker
        self.manager.controls._save("codex", state)
        with mock.patch.object(self.manager, "open_rpc") as rpc:
            saved = next(a for a in self.manager.list()["accounts"] if a["id"] == pid)
            rpc.assert_not_called()
        self.assertEqual(saved["operation"]["id"], self.original_id)
        self.assertEqual(saved["operation"]["stage"], "succeeded")
        self.assertEqual(saved["quota_batch_result"]["stage"], "succeeded")
        self.assertEqual(saved["last_quota"], failed["operation"]["candidate_quota"])
        self.assertEqual(json.loads((directory / "profile.json").read_text())["operation"], saved["operation"])

    def test_failed_send_projects_its_bound_stage_without_rewriting_an_old_pause(self):
        from agent_monitor import diagnostics
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.snapshots import exporter
        self.manager.close()
        service_root = self.root
        self.manager = ca.Manager(service_root / "state/codex-accounts")
        self.addCleanup(self.manager.close)
        account, _ = self.seed()
        directory = self.manager.directory(account["id"])
        record = self.manager.read(directory)
        operation = record["operation"]
        operation.update(refresh_only=False, login_only=False, stage="sending", message_status="failed",
                         quota_status="not_read", failure={"stage": "sending", "category": "unknown"})
        lease = mock.Mock()
        self.manager.pause_operation(lease, record, None, "operationFailed")
        written = lease.pause.call_args.kwargs
        self.assertEqual(diagnostics.safe_failure(written["failure"])["stage"], "sending")
        operation["stage"] = "failed"
        self.manager.save(directory, record)
        state = self.manager.controls.read("codex")
        pause = state["pause"]
        pause.update(reason="operationFailed", source=written["source"],
                     failure={**written["failure"], "stage": "quota_read"})
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch.object(ca, "manager", self.manager):
            for operation_id, expected in [(operation["id"], "sending"), ("different", "quota_read")]:
                with self.subTest(operation_id=operation_id):
                    pause["source"]["operation_id"] = operation_id
                    self.manager.controls._save("codex", state)
                    self.assertEqual(quota_recovery.local_status()["pause"]["failure"]["stage"], expected)
                    self.assertEqual(self.manager.controls.read("codex")["pause"]["failure"]["stage"], "quota_read")

    def test_shared_recovery_after_child_exit_requires_its_own_closed_peer_and_probe(self):
        from contextlib import nullcontext
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.snapshots import exporter
        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        account, binding = self.seed()
        pid = account["id"]
        run_commit_until_exit(self, pid, binding["operation_id"], binding["pause_id"], "shared-reauthorize", "after-peer-close")
        directory = self.manager.directory(pid)
        record = self.manager.read(directory)
        original_pid = record["operation"]["recovery_admission"]["peer_pid"]
        record["operation"]["recovery_admission"]["peer_pid"] = os.getpid()
        self.manager.save(directory, record)
        state = self.manager.controls.read("codex")
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
            unresolved = quota_recovery.local_status()
            self.assertEqual(unresolved["active"], state["active"])
            self.assertIsNone(unresolved["account"]["local_commit"])
            record["operation"]["recovery_admission"]["peer_pid"] = original_pid
            self.manager.save(directory, record)
            card = quota_recovery.local_status()
        resume = card["account"]["local_commit"]
        self.assertIsNone(card["active"])
        self.assertEqual(resume["operation_id"], record["operation"]["id"])
        self.assertEqual(self.manager.controls.read("codex"), state)
        with mock.patch.object(self.manager, "open_rpc") as rpc:
            saved = self.manager.commit_saved_recovery(pid, resume["operation_id"], resume["pause_id"],
                                                       publication=lambda _: nullcontext())
            rpc.assert_not_called()
        self.assertEqual(saved["operation"]["id"], self.original_id)
        self.assertEqual(saved["quota_batch_result"]["stage"], "succeeded")

    def test_failed_managed_recovery_read_does_not_offer_file_credential_recovery(self):
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.snapshots import exporter
        self.manager.close()
        service_root = self.root
        self.root = service_root / "state"
        self.manager = ca.Manager(self.root / "codex-accounts")
        self.addCleanup(self.manager.close)
        account, _ = self.seed()
        directory = self.manager.directory(account["id"])
        auth_path = directory / "codex/auth.json"
        auth = json.loads(auth_path.read_text())
        auth["auth_mode"] = "chatgpt"
        auth["tokens"]["refresh_token"] = "synthetic-refresh"
        auth_path.write_text(json.dumps(auth))
        quota.file_auth_recovery_preflight(auth_path)
        state = self.manager.controls.read("codex")
        state["pause"]["failure"].update(stage="quota_read", kind="rpc_error", http_status=401, upstream_code="token_revoked")
        self.manager.controls._save("codex", state)
        record = self.manager.read(directory)
        record["operation"].update(stage="checking", refresh_only=False, login_only=True)
        self.manager.save(directory, record)
        with mock.patch.object(exporter, "ROOT", service_root), mock.patch.object(ca, "manager", self.manager), \
                mock.patch("agent_monitor.hub_config.is_hub", return_value=True):
            with mock.patch.object(self.manager, "save", side_effect=PermissionError()):
                failed = quota_recovery.local_status()["account"]
            restored = quota_recovery.local_status()["account"]
        self.assertIn("核验原账号", failed["blocked_reason"])
        for row in (failed, restored):
            self.assertFalse(row["auth_recovery_available"])
            self.assertIsNone(row["source_digest"])

    def test_local_commit_failure_keeps_candidate_and_releases_only_own_probe(self):
        from contextlib import contextmanager
        from agent_monitor.accounts.codex_accounts import ActionError
        account, result, pause = self.failed_commit()
        @contextmanager
        def broken(block):
            raise OSError('synthetic local write still broken')
            yield
        with self.assertRaises(ActionError), mock.patch.object(self.manager, 'open_rpc') as rpc:
            self.manager.commit_saved_recovery(account['id'], result['operation']['id'], pause['id'], publication=broken)
        rpc.assert_not_called()
        current = self.manager.controls.read('codex')
        self.assertEqual(current['pause']['id'], pause['id'])
        self.assertNotIn('active', current)
        self.assertNotIn('probe_attempt', current['pause'])
        record = self.manager.read(self.manager.directory(account['id']))
        self.assertEqual(record['operation']['candidate_quota'], result['operation']['candidate_quota'])
        self.assertEqual(record['operation']['recovery'], result['operation']['recovery'])
        for changed in ({'active': {'id':'other'}}, {'pause': {**current['pause'], 'id':'different', 'probe_attempt':{'id':'other'}}}):
            self.assertIsNone(quota.local_commit_context(record, {**current, **changed}))
        record['operation']['candidate_quota'].update(five_hour_resets_at=1, seven_day_resets_at=1)
        self.assertIsNone(quota.local_commit_context(record, current))

    def test_local_final_save_failure_can_continue_without_reauthorizing(self):
        from contextlib import nullcontext
        from agent_monitor.accounts.codex_accounts import ActionError
        account, result, pause = self.failed_commit()
        save = self.manager.controls._save
        failures = []
        def fail_terminal(provider, state):
            if not state.get('pause') and not failures:
                failures.append(True)
                raise OSError('synthetic final local state failure')
            return save(provider, state)
        with mock.patch.object(self.manager.controls, '_save', side_effect=fail_terminal), mock.patch.object(self.manager, 'open_rpc') as rpc:
            with self.assertRaises(ActionError):
                self.manager.commit_saved_recovery(account['id'], result['operation']['id'], pause['id'], publication=lambda block:nullcontext())
            rpc.assert_not_called()
        state = self.manager.controls.read('codex')
        self.assertEqual(state['pause']['id'], pause['id'])
        self.assertNotIn('probe_attempt', state['pause'])
        self.assertNotIn('active', state)
        failed = self.manager.read(self.manager.directory(account['id']))
        self.assertEqual(failed['operation']['stage'], 'failed')
        self.assertEqual(failed['operation']['candidate_quota'], result['operation']['candidate_quota'])
        with mock.patch.object(self.manager, 'open_rpc') as rpc:
            saved = self.manager.commit_saved_recovery(account['id'], result['operation']['id'], pause['id'], publication=lambda block:nullcontext())
            rpc.assert_not_called()
        self.assertEqual(saved['operation']['id'], self.original_id)
        self.assertEqual(saved['operation']['stage'], 'succeeded')

    def test_monitor_cache_projection_preserves_explicit_permission_and_unknown_values(self):
        from agent_monitor.quota import quota_service
        from parsers.accounts import Account
        account = self.account()
        for allowed in (True, False, None):
            reading = {'observed_at':'2026-11-07T00:00:00Z', 'seven_day_used_pct':80,
                'seven_day_resets_at':1900000000, 'codex_quota_available':allowed,
                'ordinary_usage_allowed':allowed, 'spend_control_reached':allowed,
                'rate_limit_reached_type':'credits' if allowed is not None else None}
            quota_service.record_codex_reading(self.root/'quota_snapshot.json',
                Account(account['account_id'],account['email'],None),reading,
                account_profile='monitor-'+account['id'],profile_root=self.manager.root)
            row=quota_service.read_cache(self.root/'quota_snapshot.json')['codex']['managed_accounts'][0]
            for key in ('codex_quota_available','ordinary_usage_allowed','spend_control_reached','rate_limit_reached_type'):
                self.assertEqual(row[key],reading[key])
            self.assertIsNone(row['five_hour_pct'])

    def test_local_commit_http_scope_origin_and_real_first_member_publication(self):
        import http.client
        import threading
        from contextlib import contextmanager
        from types import SimpleNamespace
        from agent_monitor import http_server as server
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor.quota import quota_sync
        from agent_monitor.quota.quota_view import QuotaView
        from agent_monitor.snapshots import generation, exporter
        account, result, pause = self.failed_commit()
        profile = 'monitor-' + account['id']
        machine = SimpleNamespace(name='fixture-owner', ssh_host='fixture-owner', is_self=True)
        current = SimpleNamespace(host=machine.name, meta={'rate_limits': {'codex': {}, 'claude': {}},
            'source_host_identity':'fixture-host', 'generated_at':'2026-11-01T00:00:00Z'})
        admission = SimpleNamespace(admitted=[current],config=SimpleNamespace(by_name={machine.name:machine},self_machine=machine))
        publisher = quota_sync.Manager(self.root/'machine_quota.json')
        binding = quota.local_commit_context(result, self.manager.controls.read('codex'))
        @contextmanager
        def snapshot():
            yield admission
        status = {'source_host_identity':'fixture-host','account':{'local_commit':binding,'quota_profile':profile}}
        with mock.patch.object(server,'QUOTA_REFRESH',publisher), mock.patch.object(ca,'manager',self.manager), \
                mock.patch.object(server.hub,'enabled',return_value=False), mock.patch.object(server.hub,'is_hub',return_value=True), \
                mock.patch.object(server.sync,'load_machine_config',return_value=admission.config), \
                mock.patch.object(publisher,'recovery_status',return_value=status), \
                mock.patch.object(generation,'generation_admission_snapshot',snapshot), \
                mock.patch.object(exporter,'exporter_version',return_value='0'*40), \
                mock.patch.object(self.manager,'open_rpc') as rpc:
            httpd=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
            thread=threading.Thread(target=httpd.serve_forever);thread.start()
            body={'id':account['id'],'machine':machine.name,'operation_id':result['operation']['id'],'pause_id':pause['id']}
            def post(value, *, trusted=True):
                conn=http.client.HTTPConnection('127.0.0.1',httpd.server_port,timeout=3)
                try:
                    headers={'Content-Type':'application/json','X-Agent-Monitor':'codex-accounts',
                        'Origin':f'http://127.0.0.1:{httpd.server_port}' if trusted else 'http://untrusted.example'}
                    conn.request('POST','/api/codex-accounts/commit-recovery',json.dumps(value),headers)
                    response=conn.getresponse();return response.status,json.loads(response.read())
                finally:conn.close()
            try:
                self.assertEqual(post(body,trusted=False)[0],403)
                self.assertEqual(post({**body,'pause_id':'wrong'})[0],409)
                self.assertEqual(post({**body,'operation_id':'wrong'})[0],409)
                code,saved=post(body)
                self.assertEqual(code,200)
                self.assertEqual(saved['operation']['id'],self.original_id)
                self.assertEqual(saved['operation']['stage'],'succeeded')
                self.assertEqual(post(body)[0],409)
                rpc.assert_not_called()
                with mock.patch('agent_monitor.quota.quota_view.hub.enabled',return_value=True):
                    self.assertEqual(QuotaView(mock.Mock(),publisher).live_from_admission(admission)['codex']['accounts'][0]['seven_day_used_pct'],0)
            finally:
                httpd.shutdown();httpd.server_close();thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
