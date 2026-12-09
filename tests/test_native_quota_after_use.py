import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest
from unittest import mock

from agent_monitor import hub_config
from agent_monitor.contracts.usage import RateLimits
from agent_monitor.network import automatic_egress
from agent_monitor.quota import quota_service
from parsers import accounts, codex_profiles, native_codex_usage


class NativeQuotaAfterUseTests(unittest.TestCase):
    def setUp(self):
        from tests.test_quota_refresh import ProviderTests
        ProviderTests.setUp(self)
        self.now = datetime.now(timezone.utc)
        self.start = self.now - timedelta(hours=1)
        self.home = accounts.CODEX_AUTH.parent
        (self.home / 'sessions').mkdir(parents=True)
        claim = {'email': 'user@example.test', 'https://api.openai.com/auth': {'chatgpt_user_id': 'member'}}
        token = base64.urlsafe_b64encode(json.dumps(claim).encode()).decode().rstrip('=')
        accounts.CODEX_AUTH.write_text(json.dumps({'tokens': {'account_id': 'workspace', 'id_token': f'x.{token}.x'}}))
        self.account = accounts.codex_account()
        self.db = self.home / 'state_5.sqlite'
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE TABLE threads(id, rollout_path, creator_account_id, creator_user_id, updated_at INTEGER, model_provider TEXT)')
            conn.execute('CREATE INDEX by_update ON threads(updated_at)')
        self.config = {'native_codex_quota_after_use_since': self.start.isoformat(), 'quota_interval_seconds': 3600}
        for p in [mock.patch.object(hub_config, 'configuration', return_value=self.config),
                  mock.patch.object(accounts, 'claude_account', return_value=None),
                  mock.patch.object(quota_service.claude_status, 'load_rate_limits', return_value=None),
                  mock.patch.object(quota_service.codex, 'load_rate_limits', return_value=None)]:
            p.start()
            self.addCleanup(p.stop)
        self.calls = []
        self.failure = False
        self.query = mock.patch.object(quota_service.quota_refresh, 'load_rate_limits', side_effect=self.read)
        self.query.start()
        self.addCleanup(self.query.stop)

    def read(self, provider, account, **options):
        if provider == 'claude':
            raise quota_service.quota_refresh.NotSignedIn('fixture')
        self.calls.append((account, options))
        if self.failure:
            raise automatic_egress.Skipped('unknown')
        at = self.now.isoformat()
        return RateLimits(None, None, 23, self.now.timestamp() + 3600, updated_at=at,
                          quota_observation={'source': 'active_query', 'observed_at': at})

    def log(self, sid, at, creator='member', workspace='workspace', directory=None, updated=None, header_id=None):
        path = (directory or (self.home / 'sessions')) / (sid + '.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = [{'type': 'session_meta', 'payload': {'id': header_id or sid}},
                   {'type': 'event_msg', 'timestamp': at.isoformat(), 'payload': {'type': 'token_count', 'info': {
                       'total_token_usage': {'input_tokens': 3, 'output_tokens': 2}}}}]
        path.write_text('\n'.join(map(json.dumps, entries)) + '\n')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('INSERT INTO threads VALUES(?,?,?,?,?,?)',
                         (sid, str(path), workspace, creator, int((updated or at).timestamp()), 'openai'))

    def tick(self, *, scheduled=True):
        return quota_service.rate_limits(refresh=True, scheduled=scheduled, automatic=scheduled, root=self.root)['codex']

    def test_idle_fixed_manual_and_old_skip_are_distinct(self):
        del self.config['native_codex_quota_after_use_since']
        self.failure = True
        first = self.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(first['query_state'], 'skipped')
        self.config['native_codex_quota_after_use_since'] = self.start.isoformat()
        self.log('old', self.start - timedelta(days=3))
        with mock.patch.object(native_codex_usage.codex, 'parse_file', side_effect=AssertionError('scanned old history')):
            idle = self.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(idle['refresh_skip'], first['refresh_skip'])
        self.assertFalse(idle['quota_update']['eligible'])
        self.assertEqual(idle['quota_update']['update_reason'], 'native_idle')
        self.failure = False
        self.tick(scheduled=False)
        self.assertEqual(len(self.calls), 2)

    def test_local_positive_use_survives_skip_and_finishes_once(self):
        self.log('finished', self.now - timedelta(minutes=2))
        self.failure = True
        first = self.tick()
        self.assertEqual(first['quota_update']['update_reason'], 'after_use')
        self.assertTrue(first['quota_update']['usage_pending'])
        self.failure = False
        second = self.tick()
        self.assertEqual(second['query_state'], 'succeeded')
        self.assertFalse(second['quota_update']['usage_pending'])
        self.tick()
        self.assertEqual(len(self.calls), 2)

    def test_foreign_shared_unattributed_and_metadata_edits(self):
        at = self.now - timedelta(minutes=2)
        self.log('same-workspace-other-member', at, creator='other')
        self.log('other-home', at, directory=self.root / 'another/sessions')
        self.log('title-edit', self.start - timedelta(days=3), updated=at)
        self.assertEqual(self.tick()['quota_update']['update_reason'], 'native_idle')
        self.log('older-cli', at, creator=None)
        self.assertEqual(self.tick()['quota_update']['update_reason'], 'native_unverified')
        self.log('shared', at)
        with mock.patch.object(codex_profiles, 'session_links', return_value=codex_profiles.SessionLinks(shared_store=True)):
            self.assertFalse(self.tick()['quota_update']['eligible'])
        self.assertEqual(self.calls, [])

    def test_fixed_native_suppresses_only_covered_identifiable_use(self):
        from agent_monitor.quota import quota_coordination
        del self.config['native_codex_quota_after_use_since']
        at = (self.now - timedelta(minutes=30)).timestamp()
        with mock.patch.object(quota_coordination, 'coverage', return_value={'observed_at': at, 'valid_until': at + 3600}):
            self.log('already-covered', self.now - timedelta(minutes=45))
            self.assertEqual(self.tick()['quota_update']['update_reason'], 'peer_covered')
            self.assertEqual(self.calls, [])
            self.log('unknown-member', self.now - timedelta(minutes=2), creator=None)
            self.tick()
            self.log('late-local-use', self.now - timedelta(minutes=1))
            self.tick()
            self.tick(scheduled=False)
        self.tick()
        self.assertEqual(len(self.calls), 4)

    def test_native_compares_peer_with_all_cached_account_readings(self):
        from agent_monitor.quota import quota_coordination as coordination
        del self.config['native_codex_quota_after_use_since']
        now = self.now.timestamp()
        identity = coordination.identity(self.account.account_id, self.account.label)
        pin = 'host-v1:' + 'a' * 64
        peer = now - 300
        cases = [
            # The same member can have a separate native and managed reading.
            ('native', self.account.label, peer + 1, 20, now + 600, peer, 1),
            ('managed', self.account.label.upper(), peer + 1, 20, now + 600, peer, 1),
            ('managed', self.account.label, peer, None, None, peer, 1),
            ('managed', self.account.label, peer - 40, 20, peer + 40, peer, 1),
            ('managed', 'other@example.test', peer + 1, 20, now + 600, peer, 0),
            ('managed', self.account.label, peer - 40, 20, peer + 40, peer + 60, 0),
        ]
        with (mock.patch.object(hub_config, 'account_quota_coordination', return_value=True),
              mock.patch.object(coordination, '_host_identity', return_value=pin)):
            for slot, label, at, pct, reset, shared, expected in cases:
                with self.subTest(slot=slot, label=label, local_at=at, peer_at=shared):
                    coordination.receive(json.dumps({'target': pin, 'readings': {identity: [shared, now + 300]}}),
                                         pin, self.root)
                    entry = {'account_id': self.account.account_id, 'account_label': label,
                             'seven_day_pct': pct, 'seven_day_resets_at': reset,
                             'quota_observation': {'source': 'active_query',
                                                   'observed_at': datetime.fromtimestamp(at, timezone.utc).isoformat()}}
                    block = entry if slot == 'native' else {'managed_accounts': [dict(entry, account_profile='profile')]}
                    (self.root / 'state/quota_snapshot.json').write_text(json.dumps({'codex': block}))
                    before = len(self.calls)
                    self.tick()
                    self.assertEqual(len(self.calls) - before, expected)

    def test_fixed_native_scheduled_receipt_survives_passive_snapshot_and_account_view(self):
        from types import SimpleNamespace
        from agent_monitor.quota import quota_coordination as coordination, quota_view
        del self.config['native_codex_quota_after_use_since']
        self.failure = True
        old = self.tick()
        pin = 'host-v1:' + 'a' * 64
        now = self.now.timestamp()
        pair = [now - 300, now + 300]
        key = coordination.identity(self.account.account_id, self.account.label)
        def project():
            result = quota_service.rate_limits(root=self.root)
            node = SimpleNamespace(host='studio', meta={'rate_limits': result})
            view = quota_view.QuotaView(None, None).live_from_admission(SimpleNamespace(admitted=[node]))['codex']
            update, = (update for row in view['accounts'] for update in row.get('quota_updates', [])
                       if update['native'] and row.get('account_label') == self.account.label)
            return update, view['refresh_errors']
        with (mock.patch.object(hub_config, 'account_quota_coordination', return_value=True),
              mock.patch.object(coordination, '_host_identity', return_value=pin)):
            coordination.receive(json.dumps({'target': pin, 'readings': {key: pair}}), pin, self.root)
            self.assertEqual(self.tick()['quota_update']['update_reason'], 'peer_covered')
            with mock.patch.object(native_codex_usage.codex, 'parse_file', side_effect=AssertionError('passive transcript scan')):
                for _ in range(2):
                    update, failures = project()
                    self.assertEqual(update['update_reason'], 'peer_covered')
                    self.assertFalse(update['eligible'])
                    self.assertEqual(update['peer_coverage']['valid_until'], pair[1])
                    self.assertEqual(update['skip_checked_at'], old['refresh_skip']['checked_at'])
                    self.assertEqual(failures, [])
                from agent_monitor.quota import quota_settings
                self.assertNotIn('native_codex_quota_after_use_since', quota_settings.read(self.root))
                stored_path = self.root / 'state/quota_snapshot.json'
                stored = json.loads(stored_path.read_text())
                legacy = json.loads(stored_path.read_text())
                legacy['codex']['quota_update'].pop('usage_basis', None)
                stored_path.write_text(json.dumps(legacy))
                self.assertEqual(project()[0]['update_reason'], 'peer_covered')
                newer = dict(account_id=self.account.account_id, account_label=self.account.label.upper(),
                             account_profile='alias', quota_observation={'source': 'active_query',
                                 'observed_at': datetime.fromtimestamp(now - 100, timezone.utc).isoformat()})
                legacy['codex']['managed_accounts'] = [newer]
                stored_path.write_text(json.dumps(legacy))
                self.assertTrue(project()[0]['eligible'])
                stored_path.write_text(json.dumps(stored))
                with mock.patch.object(quota_service, '_discovered_pause',
                        return_value=({'failure': {}}, {'id': 'fixture', 'scope': 'account'})):
                    paused, problems = project()
                    self.assertEqual(paused['query_state'], 'paused')
                    self.assertTrue(problems)
                with mock.patch.object(coordination.time, 'time', return_value=pair[1] + 1):
                    expired, problems = project()
                    self.assertNotEqual((expired['update_reason'], expired['eligible']), ('peer_covered', False))
                    self.assertTrue(problems)
                self.log('later', datetime.now(timezone.utc))
                pending, problems = project()
                self.assertTrue(pending['eligible'])
                self.assertNotIn('peer_coverage', pending)
            self.assertEqual(len(self.calls), 1)
            self.tick()
            self.assertEqual(len(self.calls), 2)

    def test_fixed_peer_checks_current_rows_and_same_second_rollout_changes(self):
        from agent_monitor.quota import quota_coordination as coordination
        del self.config['native_codex_quota_after_use_since']
        now = self.now.timestamp()
        pin = 'host-v1:' + 'a' * 64
        key = coordination.identity(self.account.account_id, self.account.label)
        self.failure = True
        self.tick()
        self.log('title-edit', self.start - timedelta(days=2), updated=self.now)
        with (mock.patch.object(hub_config, 'account_quota_coordination', return_value=True),
              mock.patch.object(coordination, '_host_identity', return_value=pin)):
            coordination.receive(json.dumps({'target': pin, 'readings': {key: [now - 300, now + 300]}}), pin, self.root)
            self.assertEqual(self.tick()['quota_update']['update_reason'], 'peer_covered')
            def project():
                return quota_service.rate_limits(root=self.root)['codex']['quota_update']
            changed = {'account_profile': 'alias', 'account_id': self.account.account_id,
                       'account_label': self.account.label.upper(), 'seven_day_pct': 10,
                       'seven_day_resets_at': now + 500, 'quota_observation': {'source': 'codex_session',
                           'managed_account': {'account_id': self.account.account_id, 'email': self.account.label.upper(),
                                               'private_since': self.start.isoformat()},
                           'observed_at': self.now.isoformat()}}
            with mock.patch.object(native_codex_usage.codex, 'parse_file', side_effect=AssertionError('passive transcript scan')):
                self.assertEqual(project()['update_reason'], 'peer_covered')
                self.assertEqual(project()['update_reason'], 'peer_covered')
                with mock.patch.object(quota_service, 'managed_codex_rate_limits', return_value=[changed]):
                    self.assertTrue(project()['eligible'])
                # Modify the file without advancing the whole-second thread index.
                path = self.home / 'sessions/title-edit.jsonl'
                with path.open('a') as handle:
                    event = {'type': 'event_msg', 'timestamp': self.now.isoformat(), 'payload': {'type': 'token_count',
                             'info': {'total_token_usage': {'input_tokens': 7, 'output_tokens': 9}}}}
                    handle.write(json.dumps(event) + '\n')
                self.assertTrue(project()['eligible'])
            before = len(self.calls)
            self.tick()
            self.assertEqual(len(self.calls), before + 1)

    def test_fixed_native_keeps_query_for_unverified_session_or_time(self):
        from agent_monitor.quota import quota_coordination
        del self.config['native_codex_quota_after_use_since']
        at = (self.now - timedelta(minutes=30)).timestamp()
        with mock.patch.object(quota_coordination, 'coverage', return_value={'observed_at': at, 'valid_until': at + 3600}):
            for sid, when, header in [('thread', self.now - timedelta(minutes=1), 'different'),
                                      ('future', self.now + timedelta(hours=1), 'future')]:
                with self.subTest(sid=sid):
                    self.log(sid, when, header_id=header)
                    before = len(self.calls)
                    self.tick()
                    self.assertEqual(len(self.calls), before + 1)
                    with closing(sqlite3.connect(self.db)) as conn, conn:
                        conn.execute('DELETE FROM threads WHERE id=?', (sid,))

    def test_peer_settles_short_use_then_hub_disconnection_does_not_wake_idle_source(self):
        from agent_monitor.quota import quota_coordination
        self.log('finished', self.now - timedelta(minutes=40))
        mixed_history = mock.patch.object(codex_profiles, 'session_links',
                                          return_value=codex_profiles.SessionLinks(excluded=frozenset({'unrelated'})))
        mixed_history.start()
        self.addCleanup(mixed_history.stop)
        observation = (self.now - timedelta(minutes=30)).timestamp()
        with mock.patch.object(quota_coordination, 'coverage',
                               return_value={'observed_at': observation, 'valid_until': observation + 3600}) as peer:
            first = self.tick()
        self.assertEqual(first['quota_update']['update_reason'], 'peer_covered')
        self.assertIsNone(first.get('quota_observation'))
        peer.assert_called_once()
        with mock.patch.object(quota_coordination, 'coverage', return_value=None) as disconnected:
            self.tick()
            disconnected.assert_not_called()
            self.log('new-use', self.now - timedelta(minutes=2))
            self.tick()
            disconnected.assert_called_once()
        self.assertEqual(len(self.calls), 1)
