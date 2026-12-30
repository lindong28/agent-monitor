"""Six synthetic accounts and controlled exit results; no external provider I/O."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
import sys
import socket
from urllib.parse import urlsplit, parse_qs
import argparse
import os
import pwd
import re

# Reject accidental discovery of the operator provider roots, including aliases.
_REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
_PROTECTED = [(_REAL_HOME / p).resolve() for p in (".codex", ".claude", ".local/share/codex-accounts")]
def source_guard(event, args):
    if event in ("open", "os.listdir", "os.scandir", "sqlite3.connect") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        target = Path(os.fsdecode(args[0])).resolve()
        if any(target == root or root in target.parents for root in _PROTECTED):
            raise RuntimeError("SOURCE_GUARD: real provider root rejected")
sys.addaudithook(source_guard)
try:
    open(_REAL_HOME / ".codex" / "guard-positive-control")
except RuntimeError as exc:
    assert str(exc).startswith("SOURCE_GUARD:")
else:
    raise AssertionError("source guard did not reject real root")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from agent_monitor.network import client_network
from agent_monitor.network.client_connector import Connector
from agent_monitor.quota import quota_recovery
from agent_monitor.quota.codex_quota import decode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--facade', action='store_true', help='Exercise real same-origin forwarding to the synthetic owner.')
    parser.add_argument('--loopback', action='store_true', help='Use a loopback page origin for automated acceptance.')
    parser.add_argument('--overview', action='store_true', help='Serve the real overview and account pages for quota action acceptance.')
    parser.add_argument('--profile-recovery', action='store_true')
    parser.add_argument('--vendor', type=Path)
    parser.add_argument('--web-root', type=Path, default=ROOT / 'web', help='Compare another local frontend with the same synthetic accounts.')
    parser.add_argument('--state-root', type=Path, help='Explicit facade installation root for isolated acceptance.')
    args = parser.parse_args()
    accounts = [dict(id=str(i), email=f'fixture{i}@example.test', account_id=f'workspace-{i}',
                     eligible=True, busy=False, has_credentials=True) for i in range(6)]
    if args.overview:
        now = datetime.now(timezone.utc)
        first_read = (now - timedelta(minutes=10)).isoformat()
        new_use = (now - timedelta(minutes=4)).isoformat()
        tied_quota = dict(additional_windows=[dict(minutes=43200, used_pct=7, resets_at=int((now + timedelta(days=30)).timestamp()))],
                         observed_at='2026-11-01T00:00:00.000001Z', five_hour_used_pct=12, seven_day_used_pct=23,
                         five_hour_resets_at=(now + timedelta(hours=3)).timestamp(),
                         seven_day_resets_at=(now + timedelta(days=6)).timestamp())
        accounts[2]['last_quota'] = dict(tied_quota, ordinary_usage_allowed=False)
        for account in accounts:
            account['quota_query_allowed'] = account['id'] != '5'
    state = dict(disclosure=False, quota_failure=False, mode='mixed', delay=0, starts=[], previews=0, paused=False,
                 pair_mode='ready', status_mode='ready', pair_requests=0, status_requests=0,
                 pause_record='matched', probe_used=False, recovery_mode='success', recoveries=[], resumes=[], restricted=False, recovery_reads=0, last_recovery=None, pause_id='fixture-pause', recovery_state='ready')
    state.update(process_reads=0, server_reads=0, process_probes=0, process_probe_kinds=[], process_mode="ready",
                 account_scopes=False, cleared_scopes=[], scoped_receipts={}, scoped_reads=[])
    state.update(refreshes=[], preview_payloads=[], forwarded={})
    recovery_approvals = client_network.ApprovalStore()
    from agent_monitor.network import process_network
    def process_report():
        state['process_reads'] += 1
        processes = []
        for i, name in enumerate(('codex', 'claude')):
            proxy = f'http://proxy-{name}.test:8080'
            target = f'https://{"chatgpt.com" if name == "codex" else "api.anthropic.com"}/cdn-cgi/trace'
            options = {
                'provider': dict(status='available', target=target, proxy_address=proxy),
                'third_party': dict(status='available', target='http://ip-api.com/json/?fields=status,query,countryCode,country,regionName,city', proxy_address=proxy),
            }
            if state['process_mode'] == 'blocked':
                options['provider'].update(status='blocked', reason='合成绕过规则尚未核实', next_step='核对原有策略后重新读取；不要移除绕过规则')
            processes.append(dict(agent=name, pid=100+i, instance=f'{100+i}:123', environment_status='startup_snapshot',
                 context=dict(cwd=f'/work/fixture-{name}', started_at='2026-10-30T00:00:00Z', parent_pid=90+i, terminal=f'ttys{i}'),
                 environment={'HTTPS_PROXY': dict(address=proxy)}, probe_options=options,
                 proxy_observation=dict(status='observed', connections=[dict(host='fixture-service.test', port=443,
                     local=f'127.0.0.1:{4000+i}', peer=f'127.0.0.1:{5000+i}', chains=['fixture-exit', 'GLOBAL'],
                     rule='MATCH', observed_at='2026-10-30T00:00:00Z')]),
                 connections_status='observed', connections=[dict(local=f'127.0.0.1:{4000+i}', peer=f'127.0.0.1:{5000+i}', state='ESTABLISHED')]))
        if state['process_mode'] == 'reordered':
            processes.reverse()
        if state['process_mode'] == 'removed':
            processes = processes[:1]
        return dict(schema_version=1, host='fixture-browser-device', observed_at=f'2026-10-30T00:00:{state["process_reads"]:02d}Z', errors=[], processes=processes)
    process_network.read_report = process_report
    network_html = re.sub(r'<script\b[^>]*>.*?</script>', '', (ROOT / 'web/network.html').read_text(), flags=re.S)
    network_html = network_html.replace('</body>', '''<script src="/web/network.js"></script><script>
      window.AgentMonitorModules.network({platform:{window,document,fetch:(...a)=>fetch(...a)}, qs:s=>document.querySelector(s),
        updateNavLinks:()=>{}, api:async (url,p)=>{const r=await fetch(url,{method:p?.force?'POST':'GET',headers:{'X-Agent-Monitor':'action'}});return r.json()},
        withRefresh:(_,fn)=>fn(),formatDate:String,
        escapeHtml:s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),
        onPageCleanup:()=>{}}).initNetwork();
      </script></body>''')
    def pause():
        failure = dict(detail='Synthetic RPC failure', stage='quota_read', rpc_code=-32603)
        if state['recovery_state'] == 'auth':
            failure.update(kind='rpc_error', http_status=401, upstream_code='token_revoked')
        return dict(id='f' * 32 if state['account_scopes'] and state['paused'] else state['pause_id'], at=1793004570, failure=failure, **({'probe_attempt':dict(id='used')} if state['probe_used'] else {}))
    def source_profile(account):
        if args.profile_recovery:
            if account['id'] == '3':
                return ''
            return 'monitor-team' if account['id'] == '1' else 'monitor-00000000-0000-4000-8000-000000000000'
        return 'monitor-' + account['id']

    def quota():
        target = dict(machine='fixture-hub', account_id='workspace-0', account_label='fixture0@example.test',
                      reason='本机已暂停该服务的自动请求', query_state='paused', pause=pause())
        if state['probe_used']:
            target['pause']['probe_attempt'] = dict(id='used')
        if state['pause_record'] == 'stale':
            target['pause']['id'] = 'old-pause'
        if state['pause_record'] == 'incomplete':
            target.pop('account_id')
        other = dict(machine='fixture-other', account_id='other', account_label='other@example.test',
                     reason='本机已暂停该服务的自动请求', query_state='paused', pause=dict(id='other-pause'))
        failures = [other, target] if state['paused'] else []
        if state['pause_record'] == 'duplicate' and state['paused']:
            failures.append(dict(target))
        if args.profile_recovery:
            failures = [dict(machine='fixture-hub', account_id=a['account_id'], account_label=a['email'],
                account_profile=source_profile(a) if a['id'] == '1' else '', query_state='paused', reason='fixture account pause',
                pause=dict(id=account_pause(a['id'])['id'], scope='account',
                           **({'native': True} if a['id'] == '3' else {'profile': source_profile(a)})))
                for a in (accounts[0], accounts[1], accounts[3]) if a['id'] not in state['cleared_scopes']]
        return dict(codex=dict(accounts=[], refresh_errors=failures), claude=dict(accounts=[]))
    def account_pause(profile_id):
        if args.profile_recovery:
            event = '9' if profile_id == '3' and state.get('changed_event') else str(int(profile_id) + 1)
            return dict(id=event * 32, at=1793004570,
                failure=dict(stage='quota_read', kind='rpc_error', http_status=401, upstream_code='token_expired',
                    authentication_recovery=dict(outcome='no_new_credentials')))
        return dict(id='account-pause-' + profile_id, at=1793004570,
                    failure=dict(stage='quota_read', kind='rpc_error', http_status=401, upstream_code='token_expired' if profile_id == '0' else 'token_revoked'))
    source = (ROOT / 'web/accounts.html').read_text()
    panel = re.search(r'<main\b[^>]*>(.*?)</main>', source, re.S).group(1)
    html = ('<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<link rel="stylesheet" href="/web/styles.css"><body><main>' + panel + '''
            <section><h2>配额记录</h2><table id="quota-accounts"></table></section></main><script>
            window.AgentMonitor={pageScope:()=>()=>true,ensureTimezone:async()=>{},
              formatDate:x=>new Date(x).toLocaleString(),onPageCleanup:()=>{},pageInterval:()=>{},
              latestCodexQuotaReading:()=>null};
            </script><script src="/web/quota.js"></script><script type="module">
            import {init} from '/web/codex-accounts.js';
            import {previewEgress} from '/web/account-egress.js';
            window.AgentMonitor.previewUpstream=(targets,payload,signal)=>previewEgress(async(action,body)=>{
              const r=await fetch('/api/codex-accounts/'+action,{method:'POST',headers:{'Content-Type':'application/json','X-Agent-Monitor':'codex-accounts'},body:JSON.stringify(body),signal});
              const value=await r.json(); if(!r.ok) throw new Error(value.error); return value;
            },targets,signal,payload);
            const quota=window.AgentMonitorModules.quota({platform:{window,document,fetch:(...args)=>fetch(...args)},
              qs:s=>document.querySelector(s),fmtAbs:String,formatDate:String,updateSyncOverviewLink:()=>{}});
            Object.assign(window.AgentMonitor,quota);
            init();
            fetch('/fixture/quota').then(r=>r.json()).then(q=>quota.renderQuotaAccounts(q));
            </script>''')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send(self, data, kind='application/json', status=200):
            if args.facade and self.headers.get(hub_actions.HOP_HEADER) == '1':
                action = self.command + ' ' + urlsplit(self.path).path
                state['forwarded'][action] = state['forwarded'].get(action, 0) + 1
            body = json.dumps(data).encode() if kind == 'application/json' else data
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if args.overview:
                path = urlsplit(self.path).path
                if path in ('/', '/accounts', '/collection'):
                    return self.send((args.web_root / ('index.html' if path == '/' else path[1:]+'.html')).read_bytes(), 'text/html; charset=utf-8')
                if path.startswith('/web/') and '..' not in path.split('/'):
                    file = args.vendor / Path(path).name if path.startswith('/web/vendor/') else args.web_root / path.removeprefix('/web/')
                    body = file.read_bytes()
                    if path.endswith('/device-connection.js'):
                        body = body.replace(b'127.0.0.1:39002', f'127.0.0.1:{pair.server_port}'.encode())
                    return self.send(body, 'text/css' if path.endswith('.css') else 'text/javascript')
                sync = dict(machines=[], coverage={'admitted': 0, 'declared': 0}, syncing=False, terminal=True)
                if path in ('/api/overview', '/api/collection'):
                    rows = [dict(account_state='known', account_id=a['account_id'], account_label=a['email'],
                        updated_at='2026-11-01T00:00:00Z', five_hour_used_pct=12, seven_day_used_pct=23,
                        machines=['fixture-hub'] if args.profile_recovery else [], presence='in_use') for a in accounts]
                    for index, days in ((0, 2), (1, 5), (3, 7), (4, 7)):
                        rows[index].update(updated_at=first_read, reading_from='fixture-hub',
                            seven_day_resets_at=(now + timedelta(days=days)).timestamp(),
                            quota_observation={'source': 'active_query', 'observed_at': first_read})
                    rows[0].update(quota_updates=[{'machine': 'fixture-hub', 'last_used_at': new_use}],
                                   reset_credits={'available_count': 2, 'credits': [{'expires_at': None}, {'expires_at': None}]})
                    if state['recovery_state'] in ('scheduled', 'after_use', 'not_selected'):
                        for row in rows[:2]:
                            row.update(machines=['fixture-hub'], quota_updates=[{'machine': 'fixture-hub', 'last_used_at': new_use}])
                    rows[1].update(seven_day_used_pct=5, reset_credits={'available_count': 0, 'credits': []})
                    rows[3].update(seven_day_resets_at=(now - timedelta(minutes=5)).timestamp(),
                                   account_plan='promax', reading_plan='promax', machines=['fixture-hub'] if args.profile_recovery else ['desk', 'secondary'])
                    rows[4].update(seven_day_used_pct=None, account_plan='pro', reading_plan='pro', machines=['desk'])
                    rows[4]['reset_credits'] = {'available_count': 1, 'credits': [
                        {'expires_at': (now - timedelta(minutes=2)).timestamp()}]}
                    rows[2].update({key: value for key, value in tied_quota.items() if key != 'observed_at'},
                        updated_at=tied_quota['observed_at'], reading_from='fixture-hub',
                        quota_observation={'source': 'active_query', 'observed_at': tied_quota['observed_at']})
                    if path == '/api/collection' and parse_qs(urlsplit(self.path).query).get('scope') == ['codex-accounts']:
                        return self.send({'accounts': rows})
                    return self.send(dict(today={'cost_usd': 12}, week={'cost_usd': 34}, range={'cost_usd': 56, 'total_tokens': 100},
                        rate_limits={'claude': {'accounts': []}, 'codex': {**quota()['codex'], 'accounts': rows}},
                        daily_cost_30d=[], top_projects_week=[], model_mix_month=[], sync=sync))
                if path == '/api/runtime-context': return self.send({'local_network': False})
                if path == '/api/timezone': return self.send({'timezone': 'UTC'})
                if path == '/api/sync-status': return self.send(sync)
                if path == '/api/health': return self.send({'stale': False, 'instance_id': 'quota-action-fixture'})
            if self.path == '/':
                self.send(html.encode(), 'text/html; charset=utf-8')
            elif self.path == '/network':
                self.send(network_html.encode(), 'text/html; charset=utf-8')
            elif self.path == '/api/network/cache':
                self.send(dict(available=False))
            elif self.path in ('/web/styles.css', '/web/codex-accounts.js', '/web/device-connection.js', '/web/account-egress.js', '/web/quota.js', '/web/network.js'):
                body = (ROOT / self.path.lstrip('/')).read_bytes()
                if self.path.endswith(('/device-connection.js', '/network.js')):
                    body = body.replace(b'127.0.0.1:39002', f'127.0.0.1:{pair.server_port}'.encode())
                self.send(body, 'text/css' if self.path.endswith('.css') else 'text/javascript')
            elif self.path == '/api/collection?scope=codex-accounts':
                self.send({'accounts': []})
            elif self.path == '/api/codex-accounts':
                visible = [dict(a, restrictions={'unknown': True} if state['restricted'] and a['id'] == '0' else {}) for a in accounts]
                items = []
                if state['disclosure']:
                    warning = '服务端明确限制了额度使用，已暂停发送。可仅刷新配额；只有服务端明确允许使用后才解除此暂停，0% 或重置时间经过不代表恢复。'
                    for i, account in enumerate(visible):
                        blocked = i in (1, 5)
                        op = dict(id=f'op-{i}', batch_id='fixture-old', stage='failed' if blocked else 'succeeded',
                                  message_status='not_sent' if blocked else 'succeeded', started_at='2026-10-23T01:00:00Z',
                                  detail=warning if blocked else '发送成功', message='请描述今天的天气。')
                        op.update(before=dict(observed_at='2026-10-23T00:59:00Z', seven_day_resets_at=1893456000, seven_day_used_pct=20),
                                  after=dict(observed_at='2026-10-23T01:01:00Z', seven_day_resets_at=1893456000, seven_day_used_pct=21),
                                  diagnostics=dict(last_request='turn/start', last_request_at='2026-10-23T01:00:00Z',
                                                   last_event='turn/completed', last_event_at='2026-10-23T01:01:00Z',
                                                   thread_id=f'fixture-thread-{i}', turn_id=f'fixture-turn-{i}', interrupt='acknowledged'))
                        if blocked:
                            op['failure'] = dict(stage='quota', category='quota_exhausted', http_status=429)
                        account.update(batch_result=dict(id=f'history-{i}', batch_id='older-batch', message_status='succeeded',
                                                         started_at='2026-10-20T00:00:00Z', message='历史批次消息。'),
                                       last_failure=dict(id=f'failure-{i}', detail='历史连接失败，保留供核对。'))
                        account.update(operation=op, restrictions={'quota': {'reason': 'quota'}} if blocked else {},
                                       restriction_details=[warning] if blocked else [])
                        items.append(dict(profile_id=account['id'], operation=op))
                if state['quota_failure']:
                    visible[0].update(restrictions={'quota': {'created_at': '2026-10-31T05:16:40Z'}},
                        restriction_messages={'quota': '旧额度限制'}, restriction_details=['旧额度限制'],
                        last_quota=dict(observed_at='2026-11-04T06:53:30Z', seven_day_used_pct=100, seven_day_resets_at=1,
                            ordinary_usage_allowed=False, rate_limit_reached_type='workspace_member_credits_depleted'),
                        operation=dict(id='failed-quota', stage='failed', refresh_only=True, message_status='not_sent',
                            started_at='2026-11-05T08:27:21Z', detail='本次未取得新读数，请查看技术详情中的错误摘要。',
                            failure=dict(stage='reading', category='unknown'),
                            diagnostics=dict(last_request='account/rateLimits/read', rpc_failure=dict(rpc_code=-32603,
                                http_status=401, upstream_code='token_revoked', detail='session expired'))))
                if state['account_scopes']:
                    for account in visible[:2]:
                        held = account['id'] not in state['cleared_scopes']
                        account.update(account_quota_pause=account_pause(account['id']) if held else None,
                                       quota_query_allowed=not held)
                self.send(dict(accounts=visible, batch=dict(id='fixture-old', items=items, created_at='2026-10-23T01:00:00Z'),
                               upstream_pause=pause() if state['paused'] else None))
            elif self.path.startswith('/api/quota-recovery?'):
                state['recovery_reads'] += 1
                query = parse_qs(urlsplit(self.path).query)
                native_source = args.profile_recovery and query.get('pause_scope') == ['native']
                if native_source or ((state['account_scopes'] or args.profile_recovery) and query.get('pause_scope') == ['profile' if args.profile_recovery else 'account']):
                    profile = query.get('profile', [''])[0]
                    account = accounts[3] if native_source and not profile else next((a for a in accounts[:2] if source_profile(a) == profile), None)
                    if not account:
                        self.send(dict(error='Unknown synthetic account'), status=400)
                        return
                    state['scoped_reads'].append(profile)
                    self.send(dict(machine='fixture-hub' if args.profile_recovery else 'self', observed_at='2026-11-07T00:00:00Z', pause_scope='account', native_source=native_source, active=None,
                        pause=account_pause(account['id']) if account['id'] not in state['cleared_scopes'] else None,
                        shared_pause=pause() if state['paused'] else None,
                        account=dict(account_id=account['account_id'], account_label='different@example.test' if state.get('wrong_identity') else account['email'], quota_profile=profile,
                            replacement_credential_available=state.get('replacement') == profile or bool(state.get('saved_login')),
                            credential_recovery=dict(operation_id='retained-quota-operation', source_digest='a'*64,
                                credential_digest='b'*64) if state.get('saved_login') else None,
                            source='default' if native_source else 'managed', auth_recovery_available=not state['paused'] and not account.get('disabled'),
                            **({'login_transport_evidence': 'confirmed_generation_changed'}
                               if state['paused'] and account['id'] == '1' else {}),
                            account_quota_pause=account_pause(account['id']),
                            blocked_reason='此账号已停用' if account.get('disabled') else '共享通道已暂停' if state['paused'] else None),
                        last_recovery=state['scoped_receipts'].get(profile)))
                    return
                if state['recovery_state'] == 'unavailable':
                    self.send(dict(error='Synthetic state read failure'), status=503)
                    return
                recheck = {}
                if state['paused']:
                    if state['recovery_state'] == 'not_selected':
                        recheck['transport_recheck'] = dict(grant='enabled', state='not_selected', selection_profile='portable')
                    elif state['recovery_state'] in ('scheduled', 'after_use'):
                        mode = 'native_after_use' if state['recovery_state'] == 'after_use' else 'awaiting_cycle'
                        recheck['transport_recheck'] = dict(grant='enabled', state=mode, due_at=now.timestamp()+3600)
                self.send(dict(machine='fixture-hub', source_host_identity='fixture-host', observed_at='2026-10-28T00:00:00Z',
                    pause=(dict(id='unreadable') if state['recovery_state']=='unreadable' else pause()) if state['paused'] else None,
                    active=dict(id='active') if state['recovery_state']=='active' else None,
                    account=dict(account_id='' if state['recovery_state']=='identity' else 'workspace-0', account_label='fixture0@example.test', source='managed' if state['recovery_state']=='auth' else 'default', auth_recovery_available=state['recovery_state']=='auth', quota_profile='monitor-fixture' if state['recovery_state']=='auth' else '', credential_path='/fixture/.codex/auth.json'),
                    **recheck,
                    last_recovery=state['last_recovery']))
            elif self.path == '/fixture/quota':
                self.send(quota())
            elif self.path == '/fixture/stats':
                self.send(state)
            else:
                self.send({}, status=404)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))) or '{}')
            if self.path == '/api/network':
                state['server_reads'] += 1
                self.send(dict(checked_host='fixture-server-device', error='Synthetic server unavailable', verdict='unknown'))
            elif self.path == '/api/codex-accounts/egress-preview':
                state['preview_payloads'].append(payload)
                try:
                    recovery = payload.get('approval_action') in ('quota-recovery', 'quota-auth-recovery')
                    if recovery:
                        confirmation = recovery_approvals.issue(payload['approval_action'], payload['approval_scope'], payload['approval_expected'])
                    else:
                        route = client_network.hub.browser_route(payload.get('connection'))
                        confirmation = route.issue(payload.get('profile_ids', []), payload.get('approval_expected') if args.overview else payload.get('expected_batch_id'))
                except client_network.NetworkError as exc:
                    self.send(dict(error=str(exc)), status=exc.status)
                    return
                state['previews'] += 1
                time.sleep(state['delay'])
                if state['mode'] == 'failure':
                    self.send(dict(error='合成连接失败'), status=503)
                    return
                targets = [dict(host=host, ip=ip, country_code=country, observed_at=time.time(),
                                cached=False, retry_after_seconds=60, error=None) for host, ip, country in
                           [('chatgpt.com', '8.8.8.8', 'CN'), ('auth.openai.com', '1.1.1.1', 'US')]]
                if state['mode'] == 'partial':
                    targets[1].update(ip=None, country_code=None, error='合成超时')
                self.send(dict(checked_host='fixture-browser-device', targets=targets,
                               confirmation=confirmation))
            elif self.path == '/api/codex-accounts/network-status':
                state['status_requests'] += 1
                if state['status_mode'] == 'failure':
                    self.send(dict(error='合成本机连接失效'), status=409)
                    return
                try:
                    route = client_network.hub.browser_route(payload.get('connection'))
                    reading = dict(label=route.label, connected=True)
                    if payload.get('observe_configuration') is True:
                        reading.update(generation=4 if state['status_mode'] == 'changed' else 3, observed_at=time.time())
                        if state['status_mode'] != 'legacy':
                            reading['generation_age_seconds'] = 0 if state['status_mode'] == 'changed' else 12
                    self.send(reading)
                except client_network.NetworkError as exc:
                    self.send(dict(error=str(exc)), status=exc.status)
            elif self.path == '/api/codex-accounts/batch-start':
                route = client_network.hub.browser_route(payload.get('connection'))
                route.consume(payload.get('confirmation'), payload.get('profile_ids'), payload.get('expected_batch_id'))
                state['starts'].append(payload)
                self.send({})
            elif args.overview and self.path == '/api/codex-accounts/refresh':
                route = client_network.hub.browser_route(payload.get('connection'))
                route.consume(payload.get('confirmation'), [payload['id']], payload.get('approval_expected'))
                assert state['preview_payloads'][-1]['approval_action'] == 'refresh'
                assert state['preview_payloads'][-1]['profile_ids'] == [payload['id']]
                state['refreshes'].append(payload['id'])
                account = next(a for a in accounts if a['id'] == payload['id'])
                response = {'accountId': account['account_id'], 'rateLimits': {
                    'primary': {'windowDurationMins': 300, 'usedPercent': 7},
                    'secondary': {'windowDurationMins': 10080, 'usedPercent': 17, 'resetsAt': int((now + timedelta(days=7)).timestamp())}}}
                # Profile 1 keeps an unknown reset, the other refreshes verify both windows.
                if account['id'] != '1':
                    response['rateLimits']['primary']['resetsAt'] = int((now + timedelta(hours=3)).timestamp())
                if account['id'] == '0':
                    response['rateLimitResetCredits'] = {'availableCount': 3, 'credits': None}
                account['operation'] = dict(id='refresh-' + str(len(state['refreshes'])), refresh_only=True, stage='succeeded',
                    detail='配额已更新', after=decode(response, account['account_id']))
                self.send(account)
            elif self.path == '/api/codex-accounts/set-disabled':
                account = next(a for a in accounts if a['id'] == payload['id'])
                account['disabled'] = payload['disabled']
                self.send(account)
            elif self.path == '/fixture/config':
                if 'disabled' in payload:
                    accounts[0]['disabled'] = payload['disabled']
                for key in ('disclosure', 'quota_failure', 'mode', 'delay', 'paused', 'pair_mode', 'status_mode', 'pause_record', 'probe_used', 'recovery_mode', 'restricted', 'recovery_state', 'process_mode', 'account_scopes', 'wrong_identity', 'replacement', 'saved_login', 'changed_event'):
                    if key in payload:
                        state[key] = payload[key]
                self.send(state)
            elif self.path == '/api/quota-recovery':
                try:
                    scope = quota_recovery.approval_scope(payload)
                    recovery_approvals.consume(payload.get('confirmation'), quota_recovery.approval_action(payload), scope, payload['pause_id'])
                except client_network.NetworkError as exc:
                    self.send(dict(error=str(exc)), status=exc.status)
                    return
                state['recoveries'].append(payload)
                native_source = args.profile_recovery and payload.get('pause_scope') == 'native'
                if native_source or payload.get('pause_scope') == ('profile' if args.profile_recovery else 'account'):
                    account = accounts[3] if native_source else next((a for a in accounts[:2] if source_profile(a) == payload.get('profile')), None)
                    assert account and payload['pause_id'] == account_pause(account['id'])['id']
                    if args.profile_recovery:
                        assert (payload['machine'], payload['account_id'], payload['account_label'], payload.get('mode')) == (
                            'fixture-hub', account['account_id'], account['email'], None)
                        assert state.get('replacement') == source_profile(account)
                    state['cleared_scopes'].append(account['id'])
                    receipt = dict(ok=True, request=payload, observed_at='2026-11-07T00:00:01Z', pause_id=payload['pause_id'])
                    state['scoped_receipts'][payload['profile']] = receipt
                    self.send(receipt)
                    return
                state['pause_id'] = 'pause-after-' + str(len(state['recoveries']))
                receipt = dict(ok=state['recovery_mode']=='success', request=payload,
                    observed_at='2026-10-28T00:00:01Z', pause_id=state['pause_id'],
                    failure=dict(stage='quota_read', rpc_code=-32603, detail='Synthetic recovery failure'),
                    network=dict(policy='chromium-system', coverage='recent_connections_only', events=[
                        dict(target='https://chatgpt.com', route='PROXY 127.0.0.1:59527', result='connected')]))
                if payload.get('mode') == 'renew_auth':
                    receipt['authentication_recovery'] = dict(outcome='quota_confirmed', initial_failure=dict(stage='quota_read', kind='rpc_error', http_status=401, upstream_code='token_revoked'))
                state['last_recovery'] = receipt
                if state['recovery_mode'] == 'unknown':
                    self.send(dict(ok=False, error='恢复回执未取得，执行结果未知；勿重复探测。'), status=409)
                elif state['recovery_mode'] == 'failure':
                    self.send(receipt, status=409)
                else:
                    state['paused'] = False
                    self.send(receipt)
            elif self.path == '/api/codex-accounts/resume':
                state['resumes'].append(payload)
                state['restricted'] = False
                self.send({})
            elif self.path == '/fixture/stop':
                self.send({})
                threading.Thread(target=http.shutdown, daemon=True).start()
            else:
                self.send({}, status=404)

    http = ThreadingHTTPServer(('0.0.0.0', 0), Handler)
    host = '127.0.0.1' if args.loopback else socket.gethostname().split('.')[0]
    origin = f'http://{host}:{http.server_port}'
    route = client_network.hub.register('fixture-browser-device')
    connector = Connector.__new__(Connector)
    connector.server, connector.stopped = origin, threading.Event()
    connector.process_report_lock = threading.Lock()
    connector.guard = threading.Lock()
    connector.process_probe_tickets = {}
    class SyntheticProbe:
        def read(self, pid, instance, kind='provider'):
            assert kind in ('provider', 'third_party'), 'unexpected synthetic probe kind'
            state['process_probes'] += 1
            state['process_probe_kinds'].append(kind)
            name = 'codex' if int(pid) == 100 else 'claude'
            host = ('chatgpt.com' if name == 'codex' else 'api.anthropic.com') if kind == 'provider' else 'ip-api.com'
            target = f'https://{host}/cdn-cgi/trace' if kind == 'provider' else 'http://ip-api.com/json/?fields=status,query,countryCode,country,regionName,city'
            return dict(instance=instance, probe_kind=kind, target=target, host=host, proxy_address=f'http://proxy-{name}.test:8080',
                        ip='192.0.2.10' if kind == 'provider' else '192.0.2.20', country_code='SG', observed_at=time.time(), cached=False,
                        process_still_matches=True)
    connector.process_probe_cache = SyntheticProbe()
    connector.registration = {'connection': {'id': route.id, 'capability': route.browser, 'label': route.label}}
    class Pair(connector.pair_handler()):
        def do_GET(self):
            state['pair_requests'] += 1
            if state['pair_mode'] == 'ready':
                return super().do_GET()
            if state['pair_mode'] == 'error':
                nonce = parse_qs(urlsplit(self.path).query).get('nonce', [''])[0]
                payload = json.dumps(dict(type='agent-monitor-network', nonce=nonce,
                                          error='合成连接端尚未连接服务器'))
                body = (f'<script>window.opener.postMessage({payload},{json.dumps(page_origin)});window.close()</script>').encode()
            else:
                body = '<p>合成本机配对无响应；用于超时和取消验收。</p>'.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    pair = ThreadingHTTPServer(('127.0.0.1', 0), Pair)
    threading.Thread(target=pair.serve_forever, daemon=True).start()
    def heartbeat():
        while not connector.stopped.wait(1): route.last_seen = time.monotonic()
    threading.Thread(target=heartbeat, daemon=True).start()
    page_origin = origin
    facade = None
    if args.facade:
        # Real facade transport/admission and real connector owner validation.
        # Only the account owner and health identity are synthetic fixtures.
        from agent_monitor import http_server as server
        from agent_monitor.views import hub_reads, hub_actions
        from agent_monitor.network import client_connector, network_policy
        from agent_monitor.runtime import process_identity
        import requests
        fixture_root = args.state_root or Path(os.environ['HOME']) / 'facade-installation'
        fixture_state = fixture_root / 'state'
        fixture_state.mkdir(parents=True)
        client_connector.PROJECT_ROOT = fixture_root
        def session():
            result = requests.Session()
            result.trust_env = False
            return result
        network_policy.session = session
        hub_reads.origin = lambda: origin
        class Facade(server.Handler):
            def log_message(self, *_args): pass
            def do_GET(self):
                path = urlsplit(self.path).path
                if hub_actions.supports('GET', path):
                    return super().do_GET()
                if path == '/api/runtime-context':
                    return Handler.send(self, dict(local_network=True, statistics_source='hub', hub_url=origin))
                if path == '/api/health':
                    return Handler.send(self, dict(pid=os.getpid(), source_root=str(fixture_root)))
                return Handler.do_GET(self)
            def do_POST(self):
                if hub_actions.supports('POST', urlsplit(self.path).path):
                    return super().do_POST()
                return Handler.do_POST(self)
            send = Handler.send
        facade = server.ThreadingHTTPServer(('127.0.0.1', 0), Facade)
        page_origin = f'http://127.0.0.1:{facade.server_port}'
        (fixture_state / 'port').write_text(str(facade.server_port))
        process_identity.record(fixture_state, fixture_root, os.getpid())
        html = html.replace("pageScope:()=>()=>true", "hubUrl:()=>" + json.dumps(origin) + ",pageScope:()=>()=>true")
        threading.Thread(target=facade.serve_forever, daemon=True).start()
    timer = threading.Timer(600, http.shutdown)
    timer.daemon = True
    timer.start()
    print(json.dumps(dict(url=page_origin, hub_origin=origin, pair_port=pair.server_port, lifetime_seconds=600)), flush=True)
    try:
        http.serve_forever()
    finally:
        timer.cancel()
        http.server_close()
        connector.stopped.set()
        pair.shutdown(); pair.server_close(); route.close()
        if facade:
            facade.shutdown(); facade.server_close()


if __name__ == '__main__':
    main()
