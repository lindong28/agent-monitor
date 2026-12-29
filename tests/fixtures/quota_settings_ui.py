"""Isolated full-page settings acceptance using the real settings HTTP handlers."""
import argparse
import base64
import contextlib
import json
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
import sys
import threading
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from local_network_ui import source_guard, REAL_HOME


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--vendor', type=Path, required=True)
    parser.add_argument('--automatic-egress', action='store_true')
    parser.add_argument('--paused-recovery', action='store_true')
    parser.add_argument('--periodic-use', action='store_true')
    parser.add_argument('--facade', action='store_true')
    parser.add_argument('--peer-coverage', action='store_true')
    parser.add_argument('--comparison', action='store_true')
    args = parser.parse_args()
    sys.addaudithook(source_guard)
    try:
        open(REAL_HOME / '.codex/guard-positive-control')
    except RuntimeError:
        pass
    else:
        raise AssertionError('source guard failed')
    from agent_monitor import http_server as server
    from agent_monitor.views import hub_reads
    from agent_monitor.quota import quota_settings, quota_refresh
    from agent_monitor.network import account_egress
    from agent_monitor import hub_config
    from agent_monitor.snapshots import machine_config
    registry = Path.home() / '.local/share/codex-accounts'
    def profile(name):
        folder = registry / name
        folder.mkdir(parents=True)
        (folder / 'profile.json').write_text(json.dumps({'schema_version': 1, 'name': name,
            'identity': {'account_id': 'workspace', 'email': name+'@example.test', 'subject': name}}))
        (folder / 'codex').mkdir()
        claim = base64.urlsafe_b64encode(json.dumps({'email': name+'@example.test'}).encode()).decode().rstrip('=')
        (folder / 'codex/auth.json').write_text(json.dumps({'tokens': {'account_id': 'workspace',
            'id_token': 'fixture.' + claim + '.fixture', 'access_token': 'fixture', 'refresh_token': 'fixture'}}))
    profile('alpha'); profile('beta')
    if args.periodic_use:
        login = Path.home() / '.codex/auth.json'
        login.parent.mkdir(exist_ok=True)
        login.write_bytes((registry / 'alpha/codex/auth.json').read_bytes())
    counts = {'previews': 0, 'writes': 0, 'provider_requests': 0, 'refreshes': 0}
    if args.paused_recovery:
        from agent_monitor.accounts.upstream_controls import Controls
        from parsers.accounts import Account
        controls = Controls(args.artifacts / 'state/upstream_controls')
        lease = controls.acquire('codex')
        try:
            lease.pause('quotaRefreshFailed', failure={'stage': 'quota_read', 'kind': 'rpc_error',
                'rpc_code': -32603, 'account_fingerprint': quota_refresh.account_fingerprint('codex', Account('workspace', 'alpha@example.test')),
                'client_diagnostics': 'fixture startup [middle omitted] TLS fixture final cause',
                'client_diagnostics_truncated': True, 'client_version': 'fixture/1.0'})
        finally:
            lease.close()
        def recovery_status(selected, **_options):
            counts['status_reads'] = counts.get('status_reads', 0) + 1
            state = controls.read('codex')
            return {'machine': selected.name, 'observed_at': '2026-11-18T00:00:00Z',
                'pause': state.get('pause'), 'active': state.get('active'),
                'account': {'account_id': 'workspace', 'account_label': 'alpha@example.test',
                    'quota_profile': 'alpha', 'source': 'managed'}}
    catalog = quota_settings.catalog
    observed = '2026-11-03T00:00:00+00:00'
    machine = SimpleNamespace(name='fixture-machine', is_self=True)
    sync = dict(instance_id='fixture', machines=[], coverage={'admitted': 1, 'declared': 1}, syncing=False, terminal=True)
    rows = [dict(account_state='known', account_id='workspace', account_label=name+'@example.test',
                 updated_at=observed, five_hour_used_pct=12, seven_day_used_pct=23,
                 machines=[machine.name], presence='in_use') for name in ('alpha', 'beta')]
    if args.periodic_use:
        recent = '2026-11-03T04:00:00+00:00'
        used = {'machine': machine.name, 'profile': 'alpha', 'follow_used': True, 'usage_pending': True,
                'eligible': True, 'disabled': False, 'last_used_at': recent, 'observed_at': observed,
                'running_tasks': 0, 'interval_seconds': 3600, 'update_reason': 'after_use'}
        rows[0].update(machines=[machine.name, 'other-machine', 'legacy-machine'], reading_from='other-machine', updated_at=recent,
                       quota_observation={'source': 'active_query', 'observed_at': recent},
                       quota_updates=[used, dict(used, machine='legacy-machine', update_reason='legacy_task_exit'),
                                      dict(used, machine='other-machine', usage_pending=False,
                                                eligible=False, observed_at=recent, update_reason=None)])
        rows[1].update(reading_from=machine.name, quota_observation={'source': 'active_query', 'observed_at': observed},
                       quota_updates=[dict(used, profile='beta', update_reason='window_reset', query_state='paused',
                                           reason='fixture 暂停', attempted_at=recent)])
    overview = dict(today={'cost_usd': 12}, week={'cost_usd': 34}, range={'cost_usd': 56, 'total_tokens': 100},
                    rate_limits={'claude': {'accounts': []}, 'codex': {'accounts': rows}},
                    daily_cost_30d=[], top_projects_week=[], model_mix_month=[], sync=sync)
    if args.automatic_egress:
        from agent_monitor.network.automatic_egress import Skipped
        from agent_monitor.quota.quota_view import QuotaView, codex_quota_update
        # Same workspace, distinct members. Keep a failed machine visible next to a current weekly reading.
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=2)).isoformat()
        fresh = (now - timedelta(minutes=10)).isoformat()
        future = (now + timedelta(days=2)).timestamp()
        skipped = dict(machine=machine.name, profile='alpha', eligible=True, native=False, observed_at=old,
                       query_state='skipped', disabled=False, interval_seconds=3600, usage_pending=False)
        rows[0].update(machines=[machine.name, 'reader'], reading_from='reader', updated_at=fresh,
                       quota_observation=dict(source='active_query', observed_at=fresh), five_hour_used_pct=None,
                       seven_day_used_pct=35, seven_day_resets_at=future,
                       quota_updates=[skipped, dict(skipped, machine='reader', observed_at=fresh, query_state='succeeded')])
        rows[1].update(reading_from=machine.name, updated_at=old, quota_observation=dict(source='active_query', observed_at=old),
                       five_hour_resets_at=now.timestamp()-1, seven_day_resets_at=now.timestamp()-1,
                       quota_updates=[dict(skipped, profile='beta')])
        def sample(name, stamp=fresh, **fields):
            return {**rows[0], 'account_label': name+'@example.test', 'machines': ['reader'], 'updated_at': stamp,
                    'quota_observation': dict(source='active_query', observed_at=stamp),
                    'quota_updates': [dict(skipped, machine='reader', profile=name, observed_at=stamp, query_state='succeeded')], **fields}
        rows.extend([sample('exhausted', seven_day_used_pct=100), sample('restricted', quota_usage_denied=True),
                     sample('idle', old, quota_updates=[dict(skipped, profile='idle', eligible=False,
                                                              follow_used=True, coding_tasks=0, query_state='passive')]),
                     sample('later', quota_updates=[dict(skipped, machine='reader', last_used_at=now.isoformat())])])
        stale = (now - timedelta(minutes=118)).isoformat()
        # One revoked batch. Use the real source projection for the four
        # undispatched members and a completed recheck from an earlier batch.
        change = Skipped("route_changed", guard_reason="automatic_route_changed", category="dns").for_reader("preparation")
        receipt = dict(triggered_at=fresh, eligible_at=(now - timedelta(minutes=9)).isoformat(),
                       expires_at=(now + timedelta(minutes=50)).isoformat(),
                       network_change="dns", outcome="pending")
        claude = dict(account_id="native", account_label="native@example.test", updated_at=stale,
                      query_state="skipped", signed_out=False, refresh_error=str(change),
                      refresh_skip=dict(change.details, checked_at=fresh), egress_recheck=receipt,
                      seven_day_pct=35, seven_day_resets_at=future,
                      quota_observation=dict(source="active_query", observed_at=stale))
        source = SimpleNamespace(host=machine.name, meta={"rate_limits": {"claude": claude}})
        with mock.patch.object(hub_config, "enabled", return_value=False):
            overview["rate_limits"]["claude"] = QuotaView(None, None).live_from_admission(
                SimpleNamespace(admitted=[source]))["claude"]
        affected = []
        for name in ("waiting", "stopped2", "stopped3", "stopped4"):
            block = dict(account_id="workspace", account_label=name + "@example.test", account_profile=name,
                         query_state="skipped", refresh_error=str(change), refresh_attempted_at=stale,
                         refresh_skip=dict(change.details, checked_at=fresh), egress_recheck=receipt,
                         quota_update=dict(skipped, profile=name, coding_tasks=1, follow_used=True),
                         seven_day_pct=35, quota_observation=dict(source="active_query", observed_at=stale))
            update = codex_quota_update(block, machine.name, block["quota_observation"])
            rows.append(sample(name, stale, machines=[machine.name], reading_from=machine.name, quota_updates=[update]))
            affected.append(dict(machine=machine.name, account_id="workspace", account_label=block["account_label"],
                                 account_profile=name, query_state="skipped", reason=str(change),
                                 refresh_skip=block["refresh_skip"], egress_recheck=receipt))
        recovered = dict(skipped, profile="recovered", query_state="succeeded", observed_at=fresh, attempted_at=fresh,
                         egress_recheck=dict(triggered_at=stale, checked_at=fresh, outcome="admitted",
                                             network_change="proxy", observed_at=fresh))
        rows.append(sample("recovered", machines=[machine.name], reading_from=machine.name, quota_updates=[recovered]))
        rows.append(sample("uncertain", stale, machines=[machine.name], reading_from=machine.name,
                           quota_updates=[dict(skipped, profile="uncertain", observed_at=stale, skip_checked_at=fresh,
                                               refresh_skip=dict(change.details, checked_at=fresh, dispatch="unknown",
                                                                 reader_stage="after_start"),
                                               egress_recheck=dict(triggered_at=old, checked_at=stale,
                                                                   network_change="proxy", outcome="admitted",
                                                                   observed_at=stale))]))
        used = dict(skipped, machine='reader', profile='used', observed_at=fresh, attempted_at=fresh,
                    query_state='succeeded', update_reason='after_use', usage_pending=True,
                    last_used_at=(now - timedelta(minutes=5)).isoformat(), follow_used=True)
        rows.extend([sample('used', quota_updates=[used]),
                     sample('shared', machines=['reader', machine.name],
                            quota_updates=[dict(used, profile='shared'),
                                           dict(used, profile=None, native=True, update_reason='native_schedule',
                                                follow_used=False, last_used_at=None, usage_pending=None),
                                           dict(skipped, eligible=False)]),
                     sample('mixed', machines=['reader', machine.name],
                            quota_updates=[dict(used, profile='mixed'), dict(skipped, skip_checked_at=fresh)])])
        # Follow one member from a due reading through a recorded deferral and a new observation.
        cycle = sample('cycle', stale, seven_day_used_pct=14,
                       quota_updates=[dict(used, profile='cycle', fixed=True, query_state='succeeded',
                                           observed_at=stale, attempted_at=stale)])
        rows.append(cycle)
        for row in rows:
            row['operator_disabled'] = False
        overview['rate_limits']['codex']['refresh_errors'] = [
            dict(machine=machine.name, account_id='workspace', account_label=name+'@example.test',
                 account_profile=name, query_state='skipped', reason=str(Skipped(reason)),
                 refresh_skip=Skipped(reason).details)
            for name, reason in (('alpha', 'china'), ('beta', 'unknown'))] + affected
    if args.comparison:
        now = datetime.now(timezone.utc)
        observed = (now - timedelta(minutes=5)).isoformat()
        def reset(days):
            return (now + timedelta(days=days)).timestamp()

        base = dict(rows[0], updated_at=observed, five_hour_used_pct=None, five_hour_resets_at=None,
                    quota_observation=dict(source='active_query', observed_at=observed), reading_from=machine.name)
        rows[:] = [dict(base, account_label=f'member-{n}@example.test', seven_day_used_pct=100, seven_day_resets_at=reset(7),
                        quota_usage_denied=True, rate_limit_reached_type='workspace_member_credits_depleted') for n in range(6)]
        rows.append(dict(base, account_label='restricted@example.test', seven_day_used_pct=0, seven_day_resets_at=reset(7),
                         quota_usage_denied=True, rate_limit_reached_type='workspace_member_credits_depleted'))
        rows.append(dict(base, account_label='candidate@example.test', seven_day_used_pct=0, seven_day_resets_at=reset(7),
                         five_hour_used_pct=10, five_hour_resets_at=reset(.05), quota_usage_denied=False))
        overview['rate_limits']['claude'] = dict(accounts=[dict(base, account_label='near@example.test',
            seven_day_used_pct=10.25, seven_day_resets_at=reset(6), five_hour_used_pct=20, five_hour_resets_at=reset(.1))])
    if args.peer_coverage:
        now = datetime.now(timezone.utc)
        used = (now - timedelta(minutes=8)).isoformat()
        fresh = (now - timedelta(minutes=3)).isoformat()
        peer = dict(observed_at=now.timestamp() - 180, valid_until=now.timestamp() + 2400)
        past = dict(peer, valid_until=now.timestamp() - 1)
        policy = dict(machine=machine.name, profile='alpha', eligible=False, disabled=False, native=False,
                      follow_used=True, update_reason='peer_covered', usage_pending=False, last_used_at=used,
                      query_state='skipped', skip_checked_at=used, reason='历史出口握手失败')
        for row, name, pair in zip(rows, ('alpha', 'beta'), (peer, past)):
            row.update(machines=[machine.name, 'reader'], reading_from='reader', updated_at=fresh,
                       quota_observation=dict(source='active_query', observed_at=fresh),
                       quota_updates=[dict(policy, profile=name, peer_coverage=pair)])
        rows[0]['quota_updates'].append(dict(policy, profile=None, native=True, update_reason='native_idle'))
        settings_on_machine = quota_settings.on_machine

        def covered_settings(target, request=None):
            current = settings_on_machine(target, request)
            current['native_codex_quota_after_use_since'] = used
            for row in current['accounts']:
                row.update(usage_pending=True, last_used_at=used, peer_coverage=peer if row['profile'] == 'alpha' else past)
            return current
    def interval_rows(interval):
        """Drive both schedules from one real Hub configuration and the same saved observations."""
        from agent_monitor.quota import quota_service, quota_view
        root = args.artifacts / 'cycle'
        state = root / 'state'
        state.mkdir(parents=True, exist_ok=True)
        config = root / 'hub.json'
        config.write_text(json.dumps(dict(schema_version=1, hub=machine.name, machines=[machine.name],
            port=http.server_port, url=f'http://127.0.0.1:{http.server_port}', sync_interval_seconds=120,
            quota_interval_seconds=interval)))
        cache = state / 'quota_snapshot.json'
        if not cache.exists():
            now = datetime.now(timezone.utc)
            stamp = (now - timedelta(minutes=30)).isoformat()
            block = dict(account_id='workspace', account_label='alpha@example.test', updated_at=stamp,
                         seven_day_pct=33, seven_day_resets_at=now.timestamp()+7200, query_state='succeeded',
                         refresh_attempted_at=stamp, quota_observation=dict(source='active_query', observed_at=stamp))
            named = dict(block, account_label='beta@example.test', account_profile='beta')
            cache.write_text(json.dumps({'codex':dict(block, managed_accounts=[named])}))
            key = next(r['key'] for r in catalog(root=root) if r['profile'] == 'beta')
            (state / 'quota-settings.json').write_text(json.dumps(dict(version=1, revision='fixed', selected=[key])))
        counts.pop('empty', None)
        with mock.patch.object(hub_config, 'CONFIG_PATH', config):
            native = quota_service.rate_limits(root=root, use_cache=True)['codex']
        managed = next(b for b in native['managed_accounts'] if b.get('account_profile') == 'beta')
        records = []
        for block in (native, managed):
            evidence = block['quota_observation']
            update = quota_view.codex_quota_update(block, machine.name, evidence)
            records.append(dict(account_state='known', account_id=block['account_id'], account_label=block['account_label'],
                machines=[machine.name], presence='in_use', operator_disabled=False, reading_from=machine.name,
                updated_at=evidence['observed_at'], seven_day_used_pct=block['seven_day_pct'],
                seven_day_resets_at=block['seven_day_resets_at'], quota_observation=evidence, quota_updates=[update]))
        return records

    def preview():
        counts['previews'] += 1
        return {'checked_host': machine.name, 'targets': [dict(target=key, ip='192.0.2.1', country_code='US',
            observed_at=1793664000, retry_after_seconds=0, cached=False) for key in ('chatgpt', 'auth')]}
    class Handler(server.Handler):
        def log_message(self, *_args): pass
        def _handle_request(self, send_body=True):
            path = urlsplit(self.path).path
            if path == '/api/runtime-context':
                target = hub_reads.origin()
                return self._send_json(dict(local_network=True, statistics_source='hub' if target else 'local',
                                            hub_url=target), send_body=send_body)
            if path == '/api/quota-settings' and self.server is http and self.headers.get(server.hub_actions.HOP_HEADER) == '1':
                counts['forwarded_reads'] = counts.get('forwarded_reads', 0) + 1
            values = {'/api/overview': overview, '/api/collection': overview, '/api/cost-diagnostics': {'groups': []}, '/api/timezone': {'timezone': 'UTC'},
                      '/api/sync-status': sync, '/api/codex-accounts': {'accounts': []}, '/fixture/stats': counts}
            if self.server is http:
                values['/api/overview/observed'] = overview
            if args.automatic_egress:
                stamp = '2026-10-19T01:00:00Z'
                values['/api/sessions'] = {'sessions': [dict(session_id='fixture', agent_id='codex', project='repo',
                    machine=machine.name, model='M', started_at=stamp, ended_at=stamp, tokens=10,
                    usage_events=1, cost_usd=None, estimated=True)], 'filters': {}}
                values['/api/pivot-filters'] = {}
                values['/api/pivot'] = {'dimensions': ['day'], 'rows': []}
            if path in values:
                return self._send_json(values[path], send_body=send_body)
            if path.startswith('/web/vendor/'):
                data = (args.vendor / Path(path).name).read_bytes()
                self.send_response(200); self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                if send_body: self.wfile.write(data)
                return
            return super()._handle_request(send_body=send_body)
        def do_POST(self):
            if urlsplit(self.path).path == '/api/refresh':
                counts['refreshes'] += 1
                self.send_error(403)
                return
            if self.path == '/fixture/stop':
                self._send_json({'ok': True})
                threading.Thread(target=http.shutdown, daemon=True).start()
                return
            if self.path == '/fixture/config':
                value = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
                if value.get('add'): profile(value['add'])
                if value.get('move_source'):
                    auth = registry / value['move_source'] / 'codex/auth.json'
                    auth.rename(auth.with_suffix('.moved'))
                    auth.symlink_to(auth.with_suffix('.moved'))
                if value.get('restore_source'):
                    auth = registry / value['restore_source'] / 'codex/auth.json'
                    auth.unlink()
                    auth.with_suffix('.moved').rename(auth)
                if value.get('empty'): counts['empty'] = True
                if value.get('interval'): rows[:] = interval_rows(value['interval'])
                if args.automatic_egress and 'cycle' in value:
                    update = cycle['quota_updates'][0]
                    if value['cycle'] == 'pending':
                        update['query_state'] = 'pending'
                    elif value['cycle'] == 'published':
                        cycle.update(updated_at=fresh, seven_day_used_pct=15,
                                     quota_observation=dict(source='active_query', observed_at=fresh))
                        update.update(query_state='succeeded', observed_at=fresh, attempted_at=fresh)
                if value.get('running'):
                    from agent_monitor.runtime.process_identity import identity
                    name = value['running']; folder = registry / name
                    directory = folder / 'running-tasks'; directory.mkdir(exist_ok=True)
                    (directory / 'fixture.json').write_text(json.dumps(dict(version=1, profile=name,
                        account=json.loads((folder / 'profile.json').read_text())['identity'],
                        pid=os.getpid(), process_identity=identity(os.getpid()), started_at=observed)))
                if value.get('stopped'):
                    (registry / value['stopped'] / 'running-tasks/fixture.json').unlink()
                self._send_json({'ok': True}); return
            if self.path == '/api/quota-settings' and self.server is http:
                counts['writes'] += 1
                if self.headers.get(server.hub_actions.HOP_HEADER) == '1':
                    counts['forwarded_writes'] = counts.get('forwarded_writes', 0) + 1
            return super().do_POST()
    http = server.ThreadingHTTPServer(('0.0.0.0', 0), Handler)
    http.views = server.create_views()
    http.routes = server.create_routes(http.views)
    origin = f'http://127.0.0.1:{http.server_port}'
    context = threading.local()
    page = http
    with contextlib.ExitStack() as stack:
        if args.facade:
            import requests
            from agent_monitor.network import network_policy

            def direct_fixture_session():
                result = requests.Session()
                result.trust_env = False
                return result

            class Facade(Handler):
                def handle(self):
                    context.target = origin
                    super().handle()

            page = server.ThreadingHTTPServer(('127.0.0.1', 0), Facade)
            page.views, page.routes = http.views, http.routes
            stack.enter_context(mock.patch.object(network_policy, 'session', side_effect=direct_fixture_session))
            threading.Thread(target=page.serve_forever, daemon=True).start()
            stack.callback(page.server_close)
            stack.callback(page.shutdown)
        if args.peer_coverage:
            stack.enter_context(mock.patch.object(quota_settings, 'on_machine', side_effect=covered_settings))
        if args.paused_recovery:
            stack.enter_context(mock.patch.object(server.QUOTA_REFRESH, 'recovery_status', side_effect=recovery_status))
        for patch in (mock.patch.object(hub_reads, 'origin', side_effect=lambda: getattr(context, 'target', None)),
                      mock.patch.object(machine_config, 'load_machine_config', return_value=SimpleNamespace(self_machine=machine, by_name={machine.name: machine})),
                      mock.patch.object(quota_settings, 'PROJECT_ROOT', args.artifacts),
                      mock.patch.object(quota_settings, 'catalog', side_effect=lambda **kw: [] if counts.get('empty') else catalog(**kw)),
                      mock.patch.object(server.sync, 'load_machine_config', return_value=SimpleNamespace(by_name={machine.name: machine})),
                      mock.patch.object(account_egress, 'preview', side_effect=preview),
                      mock.patch.object(hub_config, 'managed_quota_auto_refresh', return_value=False),
                      mock.patch.object(quota_refresh, 'load_rate_limits', side_effect=AssertionError('no provider in browser fixture'))):
            stack.enter_context(patch)
        timer = threading.Timer(180, http.shutdown); timer.daemon = True; timer.start()
        print(json.dumps({'url': f'http://127.0.0.1:{page.server_port}', 'guard': 'positive_control_passed'}), flush=True)
        try: http.serve_forever()
        finally: timer.cancel(); http.server_close()


if __name__ == '__main__':
    main()
