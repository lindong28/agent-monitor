"""Used-account enrollment through real settings and collector, synthetic roots only."""
from datetime import datetime, timedelta, timezone
import json
import dataclasses
import os
import unittest
from unittest import mock
from types import SimpleNamespace
import io

import test_managed_codex_profiles as managed_tests
from agent_monitor.quota import quota_settings, quota_service
from parsers import codex_activity, codex_profiles
from agent_monitor.contracts.usage import RateLimits


class UsedQuotaTests(unittest.TestCase):
    setUp = managed_tests.ManagedCodexTests.setUp
    profile = managed_tests.ManagedCodexTests.profile
    activity = managed_tests.ManagedCodexTests.activity

    def use(self, name='alpha', **changes):
        folder = self.registry / name
        record = dict(version=1, profile=name,
            account=json.loads((folder / 'profile.json').read_text())['identity'],
            last_used_at=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
        record.update(changes)
        (folder / 'usage-activity.json').write_text(json.dumps(record))
        return record

    def enable(self, **changes):
        current = quota_settings.read(self.root)
        return quota_settings.change(dict(revision=current['revision'], selected=[], follow_used=True, **changes), self.root)

    def reading(self, *, age=0, windows=True):
        at = (datetime.now(timezone.utc) - timedelta(minutes=age)).isoformat()
        return RateLimits(12 if windows else None, 4102444800, 23 if windows else None, 4102444800,
                          updated_at=at, quota_observation={'source': 'active_query', 'observed_at': at})

    def collect(self):
        return quota_service.managed_codex_rate_limits(refresh=True, scheduled=True, enrollment=True, root=self.root)

    def test_exited_short_task_is_read_once_until_next_use(self):
        self.profile('alpha'); self.profile('unused'); self.use()
        initial = quota_settings.read(self.root)
        self.assertFalse(initial['follow_used'])
        self.assertFalse(any(row['effective_enabled'] for row in initial['accounts']))
        self.enable()
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits', return_value=self.reading()) as query:
            rows = self.collect()
            self.assertEqual(query.call_count, 1)
            self.assertEqual(query.call_args.args[1].label, 'alpha@example.test')
            self.assertFalse(next(row for row in rows if row['account_profile']=='alpha')['quota_update']['usage_pending'])
            self.collect()
            self.assertEqual(query.call_count, 1)
        self.assertFalse(any(row['effective_enabled'] for row in quota_settings.read(self.root)['accounts']))

    def test_legacy_follow_and_recovery_are_not_expanded(self):
        self.profile('alpha'); self.use()
        current = quota_settings.read(self.root)
        old = quota_settings.change(dict(revision=current['revision'], selected=[], follow_running=True), self.root)
        self.assertFalse(old['follow_used']); self.assertFalse(old['accounts'][0]['effective_enabled'])
        enabled = self.enable()
        profile = codex_profiles.discover()[0]
        self.assertTrue(quota_settings.dispatch_selected(profile, [], self.root))
        self.assertFalse(quota_settings.dispatch_selected(profile, [], self.root, allow_used=False))
        current = quota_settings.change(dict(revision=enabled['revision'], selected=[]), self.root)
        self.assertTrue(current['follow_used'])  # An older client's save does not revoke or grant this field.

    def test_live_tasks_stay_enrolled_and_revocation_wins_before_dispatch(self):
        self.profile('alpha'); record = self.activity('alpha', coding_use=True); self.use(); self.enable()
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits', return_value=self.reading()) as query:
            self.collect(); self.collect()
            self.assertEqual(query.call_count, 1)
        self.assertTrue(quota_settings.read(self.root)['accounts'][0]['effective_enabled'])
        profile = codex_profiles.discover()[0]
        records = codex_activity.observe(profile)['_records']
        current = quota_settings.read(self.root)
        quota_settings.change(dict(revision=current['revision'], selected=[], follow_used=False), self.root)
        self.assertFalse(quota_settings.dispatch_selected(profile, records, self.root))
        record.unlink()

    def test_identity_unknown_future_and_changed_subject_do_not_enroll(self):
        home = self.profile('alpha'); self.enable()
        for change in [dict(account={}), dict(last_used_at='bad'),
                       dict(last_used_at=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()),
                       dict(profile='other')]:
            with self.subTest(change=change):
                self.use(**change)
                row = quota_settings.read(self.root)['accounts'][0]
                self.assertFalse(row['effective_enabled']); self.assertIsNotNone(row['usage_error'])
        self.use()
        path = home.parent / 'profile.json'
        data = json.loads(path.read_text()); data['identity']['subject']='changed'; path.write_text(json.dumps(data))
        self.assertFalse(quota_settings.read(self.root)['accounts'][0]['effective_enabled'])

    def test_disabled_account_keeps_use_but_never_dispatches(self):
        self.profile('alpha'); self.use(); self.enable()
        target = self.root / 'state/codex-accounts/disabled/profile.json'
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(dict(account_id='shared-workspace', email='alpha@example.test', disabled={'at':'fixture'})))
        row = quota_settings.read(self.root)['accounts'][0]
        self.assertTrue(row['disabled']); self.assertTrue(row['usage_pending']); self.assertFalse(row['effective_enabled'])
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits') as query:
            rows = self.collect()
        query.assert_not_called()
        self.assertTrue(rows[0]['quota_update']['disabled'])

    def test_invalid_or_old_reading_does_not_discharge_use(self):
        self.profile('alpha'); self.use(); self.enable()
        for reading in [self.reading(age=10), self.reading(windows=False)]:
            with self.subTest(reading=reading):
                block = quota_service.rate_limit_block(reading, SimpleNamespace(account_id='shared-workspace', label='alpha@example.test', plan=None))
                block['account_profile']='alpha'
                quota_service.save_cache(self.root / 'state/quota_snapshot.json', {'codex': {'managed_accounts':[block]}})
                self.assertTrue(quota_settings.read(self.root)['accounts'][0]['usage_pending'])

    def test_expired_short_window_requires_read_even_when_weekly_window_is_current(self):
        self.profile('alpha'); self.use(); self.enable()
        block = quota_service.rate_limit_block(self.reading(), SimpleNamespace(account_id='shared-workspace', label='alpha@example.test', plan=None))
        block.update(account_profile='alpha', five_hour_resets_at=datetime.now(timezone.utc).timestamp()-1)
        quota_service.save_cache(self.root / 'state/quota_snapshot.json', {'codex': {'managed_accounts':[block]}})
        self.assertEqual(quota_settings.read(self.root)['accounts'][0]['usage_pending_reason'], 'window_reset')
        stale = dataclasses.replace(self.reading(), five_hour_resets_at=block['five_hour_resets_at'])
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits', return_value=stale) as query:
            rows = self.collect(); self.collect()
            self.assertEqual(query.call_count, 1)
            self.assertEqual(rows[0]['quota_update']['update_reason'], 'window_reset')
        self.assertTrue(quota_settings.read(self.root)['accounts'][0]['usage_pending'])

    def test_idle_live_process_and_quota_observation_do_not_prove_use(self):
        self.profile('alpha'); self.activity('alpha'); self.enable()
        block = quota_service.rate_limit_block(self.reading(), SimpleNamespace(account_id='shared-workspace', label='alpha@example.test', plan=None))
        block['account_profile'] = 'alpha'
        quota_service.save_cache(self.root / 'state/quota_snapshot.json', {'codex': {'managed_accounts':[block]}})
        row = quota_settings.read(self.root)['accounts'][0]
        self.assertEqual(row['running_tasks'], 1)
        self.assertIsNone(row['last_used_at']); self.assertFalse(row['effective_enabled'])
        self.assertFalse(quota_settings.dispatch_selected(codex_profiles.discover()[0], codex_activity.observe(codex_profiles.discover()[0])['_records'], self.root))

    def test_historical_use_and_idle_app_server_do_not_keep_follow_used_live(self):
        self.profile('alpha'); self.use(); self.activity('alpha', coding_use=False); self.enable()
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits', return_value=self.reading()) as query:
            self.collect()
            self.assertEqual(query.call_count, 1)
        row = quota_settings.read(self.root, activity_records=True)['accounts'][0]
        self.assertEqual(row['running_tasks'], 1); self.assertEqual(row['coding_tasks'], 0)
        self.assertFalse(row['effective_enabled'])
        self.assertFalse(quota_settings.dispatch_selected(codex_profiles.discover()[0], row['_records'], self.root))
        # Original running-only permission still includes the same background process.
        current=quota_settings.read(self.root)
        quota_settings.change(dict(revision=current['revision'],selected=[],follow_running=True),self.root)
        self.assertTrue(quota_settings.dispatch_selected(codex_profiles.discover()[0],row['_records'],self.root))

    def test_used_only_paused_check_does_not_consume_recovery_attempt(self):
        from agent_monitor.accounts.upstream_controls import Controls
        from agent_monitor.quota import quota_unavailable, quota_refresh
        from parsers.accounts import Account
        from contextlib import closing
        home = self.profile('alpha'); self.use(); self.enable()
        controls = Controls(self.root / 'state/upstream_controls')
        with closing(controls.acquire('codex')) as lease:
            lease.pause('quotaRefreshFailed')
        with mock.patch.object(quota_unavailable, 'eligible', return_value=True), \
             mock.patch.object(quota_service, 'recover_codex_quota') as recovery:
            with self.assertRaises(quota_refresh.ObservedHold):
                quota_unavailable.scheduled(self.root, Account('shared-workspace','alpha@example.test'), 'alpha', home/'auth.json', [], object())
        recovery.assert_not_called()
        self.assertFalse(controls.read('codex')['pause'].get('probe_attempt'))

    def test_unreadable_disabled_metadata_does_not_discard_existing_quota(self):
        self.profile('alpha'); self.use(); self.enable()
        target = self.root / 'state/codex-accounts/unknown/profile.json'
        target.parent.mkdir(parents=True); target.write_text('{broken')
        row = quota_settings.read(self.root)['accounts'][0]
        self.assertIsNone(row['disabled']); self.assertFalse(row['effective_enabled'])
        self.assertIsNotNone(row['eligibility_error'])
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits') as query:
            rows = self.collect()
        query.assert_not_called()
        self.assertEqual(len(rows), 1); self.assertIsNone(rows[0]['quota_update']['disabled'])

    def test_newer_expired_window_wins_over_stale_copy_with_later_reset(self):
        self.profile('alpha'); use = self.use(); self.enable()
        account = SimpleNamespace(account_id='shared-workspace', label='alpha@example.test', plan=None)
        older = quota_service.rate_limit_block(self.reading(age=2), account)
        newer = quota_service.rate_limit_block(self.reading(age=1), account)
        newer.update(five_hour_resets_at=datetime.now(timezone.utc).timestamp()-1)
        at = datetime.fromisoformat(use['last_used_at']).timestamp()
        self.assertEqual(quota_settings.pending_reason([older,newer],at), 'window_reset')
        self.assertEqual(quota_settings.pending_reason([newer,older],at), 'window_reset')
        older['account_profile']='alpha'
        quota_service.save_cache(self.root/'state/quota_snapshot.json', {'codex':dict(newer,managed_accounts=[older])})
        self.assertEqual(quota_settings.read(self.root)['accounts'][0]['usage_pending_reason'], 'window_reset')
        # Metadata must not discharge the debt using the profile's stale copy.
        rows = quota_service.managed_codex_rate_limits(refresh=False,root=self.root,enrollment=True)
        self.assertTrue(rows[0]['quota_update']['usage_pending'])
        self.assertEqual(rows[0]['quota_update']['update_reason'], 'window_reset')
        current = quota_service.rate_limit_block(self.reading(), account)
        self.assertIsNone(quota_settings.pending_reason([older,newer,current],at))

    def test_future_quota_observation_cannot_discharge_use(self):
        self.profile('alpha'); use=self.use(); self.enable()
        account=SimpleNamespace(account_id='shared-workspace',label='alpha@example.test',plan=None)
        future=quota_service.rate_limit_block(self.reading(age=-30),account)
        future['account_profile']='alpha'
        quota_service.save_cache(self.root/'state/quota_snapshot.json',{'codex':{'managed_accounts':[future]}})
        row=quota_settings.read(self.root)['accounts'][0]
        self.assertTrue(row['usage_pending']); self.assertTrue(row['effective_enabled'])
        self.assertFalse(quota_settings.reading_covers_use(future,datetime.fromisoformat(use['last_used_at']).timestamp()))

    def test_new_use_does_not_change_configuration_revision(self):
        self.profile('alpha'); self.enable()
        before = quota_settings.read(self.root)
        self.use()
        after = quota_settings.read(self.root)
        self.assertEqual(before['revision'], after['revision'])
        self.assertNotEqual(before['accounts'][0]['effective_enabled'], after['accounts'][0]['effective_enabled'])

    def legacy(self):
        from agent_monitor.runtime.process_identity import identity
        folder = self.registry / 'alpha'
        task = dict(receipt_id='a'*32, pid=os.getpid(), process_identity=identity(os.getpid()),
                    started_at=(datetime.now(timezone.utc)-timedelta(hours=2)).isoformat(),
                    migration_checked_at=(datetime.now(timezone.utc)-timedelta(minutes=30)).isoformat())
        record = dict(version=1, profile='alpha', account=json.loads((folder/'profile.json').read_text())['identity'], tasks=[task])
        (folder/'legacy-usage-activity.json').write_text(json.dumps(record))
        (folder/'legacy-usage-activity.json').chmod(0o600)
        return task

    def test_legacy_exit_before_first_scan_is_covered_once(self):
        self.profile('alpha'); task=self.legacy(); self.enable()
        block=quota_service.rate_limit_block(self.reading(age=10), SimpleNamespace(account_id='shared-workspace',label='alpha@example.test',plan=None))
        block['account_profile']='alpha'
        quota_service.save_cache(self.root/'state/quota_snapshot.json', {'codex':{'managed_accounts':[block]}})
        with mock.patch.object(codex_activity,'identity',return_value=None):
            row=quota_settings.read(self.root)['accounts'][0]
            self.assertEqual(row['last_used_at'], task['started_at'])
            self.assertEqual(row['usage_pending_reason'],'legacy_task_exit')
            with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits',side_effect=lambda *a,**k:self.reading()) as query:
                first=self.collect()[0]['quota_update']
                self.assertEqual(query.call_count,1)
                self.assertFalse(first['usage_pending'])
                second=self.collect()[0]['quota_update']
                self.assertEqual(query.call_count,1)
                self.assertEqual(first['coverage_required_after'],second['coverage_required_after'])
                self.assertFalse(quota_settings.read(self.root)['accounts'][0]['effective_enabled'])

    def test_legacy_live_then_exit_waits_for_original_interval(self):
        self.profile('alpha'); self.legacy(); self.enable()
        with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits',side_effect=lambda *a,**k:self.reading()) as query:
            active=self.collect()[0]['quota_update']
            self.assertIsNone(active['coverage_required_after'])
            self.assertGreater(active['coding_tasks'],0)
            with mock.patch.object(codex_activity,'identity',return_value=None):
                exited=self.collect()[0]['quota_update']
                self.assertTrue(exited['usage_pending'])
                self.assertEqual(query.call_count,1)  # No extra request inside one hour.
                again=self.collect()[0]['quota_update']
                self.assertEqual(exited['coverage_required_after'],again['coverage_required_after'])
                self.assertEqual(query.call_count,1)

    def test_legacy_unknown_and_rebinding_do_not_invent_exit(self):
        self.profile('alpha'); self.legacy(); self.enable()
        with mock.patch.object(codex_activity,'identity',side_effect=codex_activity.IdentityUnknown('unknown')):
            row=quota_settings.read(self.root)['accounts'][0]
            self.assertIsNone(row['coverage_required_after'])
            self.assertIsNotNone(row['usage_error'])
            self.assertFalse(row['effective_enabled'])
        path=self.registry/'alpha/profile.json'
        record=json.loads(path.read_text()); record['identity']['subject']='rebound'; path.write_text(json.dumps(record))
        with mock.patch.object(codex_activity,'identity',return_value=None):
            row=quota_settings.read(self.root)['accounts'][0]
            self.assertIsNone(row['coverage_required_after'])
            self.assertFalse(quota_settings.dispatch_selected(codex_profiles.discover()[0],[],self.root))

    def test_legacy_kernel_identity_shapes(self):
        with mock.patch.object(codex_activity.sys,'platform','darwin'):
            self.assertTrue(codex_activity._legacy_identity_valid(dict(uid=os.getuid(),start=[100,123])))
            for start in (None, [100,-1], [100,1000000], [True,0], '100'):
                self.assertFalse(codex_activity._legacy_identity_valid(dict(uid=os.getuid(),start=start)))
        with mock.patch.object(codex_activity.sys,'platform','linux'):
            valid=dict(uid=os.getuid(),start='100',boot='5b5cd31a-5ca4-41a3-9b7d-5ed6d469d2cc')
            self.assertTrue(codex_activity._legacy_identity_valid(valid))
            for changes in (dict(start=None),dict(start=''),dict(start='-1'),dict(boot='bad'),dict(boot=None)):
                self.assertFalse(codex_activity._legacy_identity_valid(dict(valid,**changes)))

    def test_malformed_legacy_identity_and_file_do_not_authorize(self):
        self.profile('alpha'); self.profile('beta'); self.use('beta'); self.legacy(); self.enable()
        path=self.registry/'alpha/legacy-usage-activity.json'
        original=path.read_text()
        bad=json.loads(original); bad['tasks'][0]['process_identity']={'uid':os.getuid(),'start':None}
        with mock.patch.object(codex_activity,'identity',return_value=None):
            for body,mode in [(json.dumps(bad),0o600),(original,0o644),(' '* (256*1024+1),0o600)]:
                with self.subTest(mode=mode,size=len(body)):
                    path.write_text(body); path.chmod(mode)
                    rows={row['profile']:row for row in quota_settings.read(self.root)['accounts']}
                    self.assertFalse(rows['alpha']['effective_enabled'])
                    self.assertIsNone(rows['alpha']['coverage_required_after'])
                    self.assertIsNotNone(rows['alpha']['usage_error'])
                    self.assertTrue(rows['beta']['effective_enabled'])
            path.write_text(original); path.chmod(0o600)
            alias=path.with_name('hardlink.json'); os.link(path,alias)
            self.assertFalse(next(row for row in quota_settings.read(self.root)['accounts'] if row['profile']=='alpha')['effective_enabled'])
            alias.unlink()
            self.assertTrue(next(row for row in quota_settings.read(self.root)['accounts'] if row['profile']=='alpha')['effective_enabled'])

    def test_new_reading_and_stale_projection_preserve_legacy_boundary(self):
        self.profile('alpha'); self.legacy(); self.enable()
        with mock.patch.object(codex_activity,'identity',return_value=None):
            with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits',side_effect=lambda *a,**k:self.reading()):
                first=self.collect()[0]
            boundary=first['quota_update']['coverage_required_after']
            newer=quota_service.rate_limit_block(self.reading(),SimpleNamespace(account_id='shared-workspace',label='alpha@example.test',plan=None))
            newer['account_profile']='alpha'
            quota_service.save_cache(self.root/'state/quota_snapshot.json',{'codex':{'managed_accounts':[newer]}})
            row=quota_settings.read(self.root)['accounts'][0]
            self.assertEqual(row['coverage_required_after'],boundary)
            self.assertFalse(row['usage_pending'])
            stale=dict(first,quota_update=dict(first['quota_update'],legacy_coverage={},coverage_required_after=None))
            quota_service.save_cache(self.root/'state/quota_snapshot.json',{'codex':{'managed_accounts':[stale]}})
            row=quota_settings.read(self.root)['accounts'][0]
            self.assertEqual(row['coverage_required_after'],boundary)
            self.assertFalse(row['usage_pending'])
            later=dict(first,quota_update=dict(first['quota_update'],legacy_coverage={key:datetime.now(timezone.utc).isoformat() for key in first['quota_update']['legacy_coverage']}))
            quota_service.save_cache(self.root/'state/quota_snapshot.json',{'codex':{'managed_accounts':[later]}})
            self.assertEqual(quota_settings.read(self.root)['accounts'][0]['coverage_required_after'],boundary)

    def test_live_legacy_never_enters_old_running_or_renewal_grant(self):
        from parsers.accounts import Account
        home=self.profile('alpha'); self.legacy(); self.enable(follow_running=True)
        row=quota_settings.read(self.root,activity_records=True)['accounts'][0]
        profile=codex_profiles.discover()[0]
        self.assertEqual(row['running_tasks'],0)
        self.assertEqual(row['legacy_running_tasks'],1)
        self.assertEqual(row['_records'],[])
        self.assertTrue(quota_settings.dispatch_selected(profile,row['_records'],self.root))
        self.assertFalse(quota_settings.dispatch_selected(profile,row['_records'],self.root,allow_used=False))
        # Even an existing explicit recovery credential grant cannot borrow a
        # legacy sidecar as the old follow-running live-task permission.
        state=quota_settings._load(self.root)
        state['renewals']=[row['renewal_key']]; state['replacements']=[row['renewal_key']]
        (self.root/'state/quota-settings.json').write_text(json.dumps(state))
        for replacement in (False,True):
            self.assertFalse(quota_settings.renewal_authorized(self.root,'alpha',Account('shared-workspace','alpha@example.test'),home/'auth.json',activity_records=row['_records'],replacement=replacement))
        path=self.activity('alpha',coding_use=False)
        records=codex_activity.observe(profile)['_records']
        self.assertTrue(quota_settings.dispatch_selected(profile,records,self.root,allow_used=False))
        for replacement in (False,True):
            self.assertTrue(quota_settings.renewal_authorized(self.root,'alpha',Account('shared-workspace','alpha@example.test'),home/'auth.json',activity_records=records,replacement=replacement))

    def test_legacy_exit_never_expands_recovery_or_disabled_grants(self):
        self.profile('alpha'); self.legacy(); self.enable()
        with mock.patch.object(codex_activity,'identity',return_value=None):
            profile=codex_profiles.discover()[0]
            self.assertTrue(quota_settings.dispatch_selected(profile,[],self.root))
            self.assertFalse(quota_settings.dispatch_selected(profile,[],self.root,allow_used=False))
            target=self.root/'state/codex-accounts/disabled/profile.json'
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps(dict(account_id='shared-workspace',email='alpha@example.test',disabled=True)))
            self.assertFalse(quota_settings.dispatch_selected(profile,[],self.root))
            with mock.patch('agent_monitor.quota.quota_refresh.load_rate_limits') as query:
                rows=self.collect()
            query.assert_not_called()
            self.assertIsNotNone(rows[0]['quota_update']['coverage_required_after'])

    def test_new_follow_requires_its_own_http_confirmation(self):
        from email.message import Message
        from urllib.parse import urlsplit
        from agent_monitor import http_server as server
        from agent_monitor.network.client_network import ApprovalStore
        self.profile('alpha'); self.use()
        approvals = ApprovalStore()
        machine = SimpleNamespace(name='fixture', is_self=True)
        def call(payload):
            data = json.dumps(payload).encode()
            headers = Message(); headers['Content-Type']='application/json'; headers['Content-Length']=str(len(data))
            result=[]
            handler=SimpleNamespace(headers=headers,rfile=io.BytesIO(data),_send_json=lambda value,**kw:result.append((kw.get('status',200),value)))
            server.Handler._handle_quota_settings(handler,urlsplit('/api/quota-settings'),post=True)
            return result[0]
        with mock.patch.object(quota_settings,'PROJECT_ROOT',self.root), mock.patch.object(server,'UPSTREAM_APPROVALS',approvals), mock.patch.object(server.sync,'load_machine_config',return_value=SimpleNamespace(by_name={'fixture':machine})):
            current=quota_settings.read(self.root)
            payload=dict(machine='fixture',revision=current['revision'],selected=[],follow_used=True)
            token=approvals.issue('quota-settings',['fixture','follow-running'],current['revision'])
            self.assertNotEqual(call(dict(payload,confirmation=token))[0],200)
            self.assertFalse(quota_settings.read(self.root)['follow_used'])
            token=approvals.issue('quota-settings',['fixture','follow-used'],current['revision'])
            status,result=call(dict(payload,confirmation=token))
            self.assertEqual(status,200); self.assertTrue(result['follow_used'])
            self.assertNotEqual(call(dict(payload,confirmation=token))[0],200)
