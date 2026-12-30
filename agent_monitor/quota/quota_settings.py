"""Machine-owned Codex query and renewal permissions. Never contacts a provider."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import shlex
import subprocess
import uuid
from pathlib import Path

from agent_monitor.paths import PROJECT_ROOT
from agent_monitor.quota.quota_messages import write_message


class RenewalSourceUnavailable(ValueError):
    def __init__(self):
        super().__init__('此账号的凭据来源未通过核验。请在所选配置中用官方文件 OAuth 登录同一账号，更新设置后再授权自动续期。')


def _digest(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _renewal_key(key, auth_path):
    from agent_monitor.quota.codex_quota import recovery_source_digest
    try:
        return _digest([key, recovery_source_digest(auth_path)])
    except (OSError, RuntimeError):
        return None


def native_profile_owners(path, errors):
    """Keep invalid overlapping registrations visible even without an identity."""
    from parsers import codex_profiles
    homes = []
    profiles = codex_profiles.discover(source_errors=errors, storage_homes=homes)
    by_home = {item.home: item.account for item in profiles}
    home, auth = path.parent.resolve(), path.resolve()
    return {directory: by_home.get(directory) for directory in set(homes) | by_home.keys()
            if directory.resolve() == home or (directory / 'auth.json').resolve() == auth}


def native_renewal_source(root):
    """Describe a distinct native login. Never inherit a profile's file permission."""
    from parsers import accounts
    from agent_monitor.snapshots import machine_config
    path = accounts.CODEX_AUTH
    try:
        account = accounts.codex_account()
        if not account or not account.label or path.is_symlink() or path.stat().st_nlink != 1:
            return None
        home = path.parent.resolve(strict=True)
        # A profile-backed home already has its own grant and operation lock.
        # Reject ambiguous links and unregistered Monitor account directories too.
        if home.is_relative_to((Path(root or PROJECT_ROOT) / 'state/codex-accounts').resolve()):
            return None
        errors = []
        if native_profile_owners(path, errors) or errors:
            return None
        owner = machine_config.load_machine_config().self_machine.name
        kind = 'default' if path.parent == Path.home() / '.codex' else 'configured'
        key = _digest(['native', owner, kind, account.account_id, account.label])
        renewal = _renewal_key(key, path)
        if renewal:
            return {'source': kind, 'account_id': account.account_id, 'account_label': account.label,
                    'renewal_key': renewal}
    except (OSError, RuntimeError, ValueError, RecursionError):
        return None


def renewal_sources(current):
    native = current.get('native_renewal')
    return [*current['accounts'], native] if native else current['accounts']


def reading_covers_use(block, last_use):
    """A known elapsed window needs a new reading even if another window remains valid."""
    import math
    from datetime import datetime, timezone
    from agent_monitor.quota import quota_applicability
    observed = quota_applicability.timestamp((block.get('quota_observation') or {}).get('observed_at'))
    now = datetime.now(timezone.utc).timestamp()
    if (last_use is None or observed is None or observed > now or quota_applicability.codex_observation_rank(block) != 1
            or not quota_applicability.current_window(block)
            or observed < last_use):
        return False
    now = datetime.now(timezone.utc).timestamp()
    for prefix in ('five_hour', 'seven_day'):
        used = block.get(prefix + '_pct', block.get(prefix + '_used_pct'))
        reset = block.get(prefix + '_resets_at')
        if (type(used) in (int, float) and math.isfinite(used) and 0 <= used <= 100
                and type(reset) in (int, float) and math.isfinite(reset) and reset <= now):
            return False
    return True


def pending_reason(observations, last_use):
    from agent_monitor.quota import quota_applicability
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).timestamp()
    if last_use is None:
        return None
    verified = [block for block in observations if quota_applicability.codex_observation_rank(block) == 1
                and quota_applicability.timestamp((block.get('quota_observation') or {}).get('observed_at')) is not None
                and quota_applicability.timestamp(block['quota_observation']['observed_at']) <= now]
    if not verified:
        return 'missing_reading'
    latest_time = max(quota_applicability.timestamp(block['quota_observation']['observed_at']) for block in verified)
    latest = [block for block in verified if quota_applicability.timestamp(block['quota_observation']['observed_at']) == latest_time]
    # A stale copy cannot override a newer observation's reset schedule. Equal
    # timestamps must all cover the use and known windows.
    if all(reading_covers_use(block, last_use) for block in latest):
        return None
    if latest_time < last_use:
        return 'after_use'
    import math
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).timestamp()
    for block in latest:
        for prefix in ('five_hour', 'seven_day'):
            used = block.get(prefix + '_pct', block.get(prefix + '_used_pct'))
            reset = block.get(prefix + '_resets_at')
            if (type(used) in (int, float) and math.isfinite(used) and 0 <= used <= 100
                    and type(reset) in (int, float) and math.isfinite(reset) and reset <= now):
                return 'window_reset'
    return 'missing_reading'


def disabled_status(root=None):
    try:
        return disabled_accounts(root), None
    except (OSError, ValueError, TypeError, AttributeError):
        return set(), '账号停用状态无法核实；未据此允许自动查询。'


def _query_exclusions(root):
    disabled, awaiting_login = set(), set()
    for record in _operator_profiles(root):
        if record is None:
            raise ValueError('账号停用记录无法读取。')
        identity = record.get('account_id'), str(record.get('email', '')).casefold()
        if record.get('disabled'):
            disabled.add(identity)
        if record.get('restore_login'):
            awaiting_login.add(identity)
    return disabled, awaiting_login


def disabled_accounts(root=None):
    # Existing admission checks need every exclusion. A restored account
    # awaiting login has no query grant, even when its profile is enabled.
    disabled, awaiting_login = _query_exclusions(root)
    return disabled | awaiting_login


def query_eligibility(root):
    """Use one directory read to distinguish operator state from fresh login."""
    try:
        disabled, awaiting_login = _query_exclusions(root)
    except (OSError, ValueError, TypeError, AttributeError):
        return lambda identity: (None, '账号停用状态无法核实；未据此允许自动查询。')

    def eligibility(identity):
        if identity in disabled:
            return True, None
        if identity in awaiting_login:
            return None, '已恢复登记，请先在账号管理中重新登录。'
        return False, None

    return eligibility


def _operator_profiles(root):
    """Read operator metadata without opening credentials or starting account actions."""
    directory = Path(root or PROJECT_ROOT) / 'state/codex-accounts'
    try:
        children = list(directory.iterdir())
    except FileNotFoundError:
        return
    for child in children:
        if not child.is_dir():
            continue
        try:
            record = json.loads((child / 'profile.json').read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            record = None
        yield record if isinstance(record, dict) else None


def operator_account_states(root=None):
    states, complete = {}, True
    for record in _operator_profiles(root):
        if record is None:
            complete = False
            continue
        account_id, email = record.get('account_id'), record.get('email')
        if isinstance(account_id, str) and account_id and isinstance(email, str) and email.strip():
            identity = (account_id, email.casefold())
            states[identity] = states.get(identity, False) or bool(record.get('disabled'))
    return states, complete


def catalog(*, activity_records=False, include_activity=True, root=None):
    from parsers import codex_profiles, codex_activity
    from agent_monitor.quota import quota_service, quota_applicability
    cached = quota_service.read_cache(Path(root or PROJECT_ROOT) / 'state/quota_snapshot.json').get('codex') or {}
    observations = [cached, *cached.get('managed_accounts', [])]
    eligibility = query_eligibility(root)
    result = []
    for profile in codex_profiles.discover():
        if not profile.account:
            continue
        account = profile.account
        identity = [account['name'], account['account_id'], account['email']]
        key = _digest(identity)
        activity = codex_activity.observe(profile) if include_activity else {}
        activity.update(codex_activity.usage(profile))
        matching = [block for block in observations if
                    (block.get('account_id'), str(block.get('account_label', '')).casefold()) ==
                    (account['account_id'], account['email'].casefold())]
        previous = next((block.get('quota_update', {}).get('legacy_coverage', {}) for block in matching
                         if block.get('account_profile') == account['name']), {})
        legacy = codex_activity.legacy_coverage(profile, previous)
        activity.update(legacy)
        activity['coding_tasks'] = activity.get('coding_tasks', 0) + legacy['legacy_running_tasks']
        activity.pop('_legacy_records')  # Legacy proofs never enter the old running/recovery grant.
        if (quota_applicability.timestamp(legacy['legacy_last_used_at']) or 0) > (quota_applicability.timestamp(activity.get('last_used_at')) or 0):
            activity['last_used_at'] = legacy['legacy_last_used_at']
        if legacy['legacy_usage_error']:
            activity['usage_error'] = legacy['legacy_usage_error']
        last_use = quota_applicability.timestamp(activity.get('last_used_at'))
        coverage = quota_applicability.timestamp(activity.get('coverage_required_after'))
        activity['usage_pending_reason'] = pending_reason(matching, max(last_use or 0, coverage or 0) or None)
        if coverage and coverage >= (last_use or 0) and activity['usage_pending_reason'] == 'after_use':
            activity['usage_pending_reason'] = 'legacy_task_exit'
        activity['usage_pending'] = activity['usage_pending_reason'] is not None
        activity['disabled'], activity['eligibility_error'] = eligibility((account['account_id'], account['email'].casefold()))
        if activity['disabled'] is False and not activity.get('usage_error'):
            from agent_monitor import hub_config
            from agent_monitor.quota import quota_coordination
            peer = quota_coordination.coverage(root or PROJECT_ROOT, account['account_id'], account['email'],
                last_used_at=activity.get('last_used_at'), coverage_required_after=activity.get('coverage_required_after'),
                interval_seconds=hub_config.quota_interval(), local_readings=matching)
            if peer:
                activity['peer_coverage'] = peer
        if not activity_records:
            activity.pop('_records', None)
        result.append({'key': key, 'profile': identity[0], 'account_id': identity[1], 'account_label': identity[2],
                       'renewal_key': _renewal_key(key, profile.home / 'auth.json'), **activity})
    return sorted(result, key=lambda item: item['key'])


def _load(root):
    path = Path(root) / 'state/quota-settings.json'
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {'version': 1, 'revision': 'initial', 'selected': None, 'renewals': []}
    if (not isinstance(state, dict) or state.get('version') != 1 or not isinstance(state.get('revision'), str)
            or not isinstance(state.get('selected'), list) or not isinstance(state.get('renewals', []), list)
            or any(not isinstance(key, str) for key in state['selected'])
            or any(not isinstance(key, str) for key in state.get('renewals', []))
            or not isinstance(state.get('replacements', []), list)
            or any(not isinstance(key, str) for key in state.get('replacements', []))
            or type(state.get('follow_running', False)) is not bool
            or type(state.get('follow_used', False)) is not bool):
        raise ValueError('自动查询设置文件无效。')
    return state


def read(root=None, *, activity_records=False, include_activity=True):
    from agent_monitor import hub_config
    state = _load(PROJECT_ROOT if root is None else root)
    rows = catalog(activity_records=activity_records, include_activity=include_activity, root=root)
    # An explicit empty selection overrides legacy operator configuration.
    selected = state['selected']
    if selected is None:
        selected = [row['key'] for row in rows] if hub_config.managed_quota_auto_refresh() else []
    follow = state.get('follow_running', False)
    follow_used = state.get('follow_used', False)
    for row in rows:
        row['enabled'] = row['key'] in selected
        row['renewal_enabled'] = bool(row.get('renewal_key') and row['renewal_key'] in state.get('renewals', []))
        row['replacement_enabled'] = bool(row.get('renewal_key') and row['renewal_key'] in state.get('replacements', []))
        row['effective_enabled'] = row['disabled'] is False and (row['enabled'] or (follow and row.get('running_tasks', 0) > 0) or (follow_used and row['last_used_at'] is not None and (row.get('coding_tasks', 0) > 0 or row['usage_pending'])))
    # Live activity changes must not invalidate a user's pending settings edit.
    grants = set(state.get('renewals', []))
    native = native_renewal_source(root) if include_activity and not activity_records else None
    if native:
        native['renewal_enabled'] = native['renewal_key'] in grants
    unavailable_renewals = len(grants - {row.get('renewal_key') for row in rows}
                               - ({native['renewal_key']} if native else set()))
    unavailable_replacements = len(set(state.get('replacements', [])) - {row.get('renewal_key') for row in rows})
    configuration = [(row['key'], row.get('renewal_key'), row['enabled'], row['renewal_enabled'], row['replacement_enabled']) for row in rows]
    if native:
        configuration.append((native['renewal_key'], native['renewal_enabled']))
    fingerprint = hashlib.sha256(json.dumps([state['revision'], configuration, unavailable_renewals, follow, follow_used, hub_config.quota_interval()], sort_keys=True).encode()).hexdigest()
    native_since = hub_config.configuration().get('native_codex_quota_after_use_since')
    return {'revision': fingerprint, 'accounts': rows, 'follow_running': follow, 'follow_used': follow_used,
            **({'native_renewal': native} if native else {}),
            **({'native_codex_quota_after_use_since': native_since} if native_since else {}),
            'unavailable_renewals': unavailable_renewals, 'unavailable_replacements': unavailable_replacements, 'interval_seconds': hub_config.quota_interval()}


def selected(profile, root=None):
    if not profile.account:
        return False
    return any(row['enabled'] and (row['profile'], row['account_id'], row['account_label']) ==
               (profile.account['name'], profile.account['account_id'], profile.account['email'])
               for row in read(root)['accounts'])


def fixed_schedule(root, settings, row):
    """Bind the original selection, including any independent activity, to this login."""
    from agent_monitor import hub_config
    schedule = {"root": str(root.absolute()), "fixed_key": row["key"], "location": row["renewal_key"],
                "hub_config_path": str(hub_config.CONFIG_PATH.absolute())}
    if settings.get("follow_running") and row.get("running_tasks"):
        schedule["follow_running"] = True
    if (settings.get("follow_used") and row.get("last_used_at") is not None
            and (row.get("coding_tasks") or row.get("usage_pending"))):
        schedule["follow_used"] = True
    if schedule.get("follow_running") or schedule.get("follow_used"):
        schedule["records"] = row.get("_records", [])
    return schedule


def profile_choices(schedule):
    """Read the three current choices without scanning account activity."""
    from agent_monitor import hub_config
    state = _load(Path(schedule["root"]))
    selected = state["selected"]
    fixed = (hub_config.configuration(schedule["hub_config_path"]).get("managed_quota_auto_refresh", False)
             if selected is None else schedule["fixed_key"] in selected)
    return fixed, state.get("follow_running", False), state.get("follow_used", False)


def fixed_query_selected(schedule):
    """Recheck a login and the choices that originally qualified it."""
    from parsers import codex_profiles

    root = Path(schedule["root"])
    key = schedule["fixed_key"]
    fixed, _, _ = profile_choices(schedule)
    if not fixed and "records" not in schedule:
        return False
    for profile in codex_profiles.discover():
        entry = profile.account
        if entry and _digest([entry["name"], entry["account_id"], entry["email"]]) == key:
            if not schedule["location"] or _renewal_key(key, profile.home / "auth.json") != schedule["location"]:
                return False
            if not fixed:
                return dispatch_selected(profile, schedule["records"], root, original=schedule)
            disabled, error = disabled_status(root)
            return not error and (entry["account_id"], entry["email"].casefold()) not in disabled
    return False


def dispatch_selected(profile, records, root=None, *, allow_used=True, original=None):
    """Settings can change while a prior account query is still running."""
    from parsers import codex_activity
    current = read(root, include_activity=False)
    follow = current['follow_running'] and (original is None or original.get("follow_running"))
    used = allow_used and current['follow_used'] and (original is None or original.get("follow_used"))
    row = next((row for row in current['accounts'] if
                (row['profile'], row['account_id'], row['account_label']) ==
                (profile.account['name'], profile.account['account_id'], profile.account['email'])), None)
    if not row or row['disabled'] is not False:
        return False
    fixed = row['enabled'] and (original is None or original.get("fixed_key") == row["key"])
    return bool(fixed or (follow and codex_activity.live(records))
                or (used and row['last_used_at'] is not None and (row['usage_pending']
                    or row.get('legacy_running_tasks', 0) > 0 or codex_activity.live(records, coding_only=True))))


def renewal_authorized(root, profile, account, auth_path, *, activity_records=(), replacement=False):
    """Recheck the owning machine's grant immediately before automatic credential renewal."""
    from parsers import codex_activity
    key = _digest([profile, account.account_id, account.label])
    renewal_key = _renewal_key(key, auth_path)
    try:
        state = _load(root if root is not None else PROJECT_ROOT)
    except (OSError, ValueError, RecursionError):
        return False
    if profile is None:
        from parsers import accounts
        from agent_monitor.accounts import account_holds
        if replacement or not state.get('renewals') or Path(auth_path).absolute() != accounts.CODEX_AUTH.absolute():
            return False
        native = native_renewal_source(root)
        if (not native or native['renewal_key'] not in state['renewals']
                or (native['account_id'], native['account_label']) != (account.account_id, account.label)):
            return False
        # This renewal itself records the rejected token before dispatch. Check
        # independent holds here, and check that exact generation in the reader.
        try:
            return not account_holds.blocked(Path(root or PROJECT_ROOT) / 'state', account.account_id,
                                             account.label, allow_rejected_login=True)
        except (OSError, ValueError, TypeError, AttributeError):
            return False
    return bool(renewal_key and renewal_key in state.get('replacements' if replacement else 'renewals', [])
                and (key in (state['selected'] or []) or (state.get('follow_running') and codex_activity.live(activity_records))))


@contextmanager
def renewal_dispatch(root, profile, account, auth_path, *, activity_records=(), replacement=False):
    """Serialize handing one RPC to Codex with saving or revoking its grant."""
    try:
        lock = (Path(root) / "state/quota-settings.lock").open("rb")
    except OSError:
        yield False
        return
    with lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
        yield renewal_authorized(root, profile, account, auth_path, activity_records=activity_records, replacement=replacement)


def settings_selection(request, current):
    keys = request.get('selected')
    rows = current['accounts']
    if (request.get('revision') != current['revision'] or not isinstance(keys, list)
            or any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys)
            or not set(keys).issubset({row['key'] for row in rows})):
        raise ValueError('账号或设置已变化，请更新状态后重新选择。')
    follow = request.get('follow_running', current.get('follow_running', False))
    if type(follow) is not bool:
        raise ValueError('运行账号跟随设置必须为布尔值。')
    follow_used = request.get('follow_used', current.get('follow_used', False))
    if type(follow_used) is not bool:
        raise ValueError('使用账号跟随设置必须为布尔值。')
    eligible = {row['renewal_key'] for row in rows if row.get('renewal_key') and (row['key'] in keys or follow)}
    renewable = set(eligible)
    if current.get('native_renewal'):
        renewable.add(current['native_renewal']['renewal_key'])
    previous = {row['renewal_key'] for row in renewal_sources(current) if row.get('renewal_enabled')}
    renewals = request.get('renewals', sorted(previous & renewable))
    if (not isinstance(renewals, list) or any(not isinstance(key, str) for key in renewals)
            or len(set(renewals)) != len(renewals) or not set(renewals).issubset(renewable)):
        raise ValueError('请为已启用自动查询的账号选择当前凭据来源，然后更新设置。')
    previous_checks = {row['renewal_key'] for row in rows if row.get('replacement_enabled')}
    replacements = request.get('replacements', sorted(previous_checks & eligible))
    if (not isinstance(replacements, list) or any(not isinstance(key, str) for key in replacements)
            or len(set(replacements)) != len(replacements) or not set(replacements).issubset(eligible)
            or replacements and 'unavailable_replacements' not in current):
        raise ValueError('请选择支持替换凭据复验的账号和机器，然后更新设置。')
    return sorted(keys), follow, sorted(renewals), sorted(replacements)


def change(request, root=None):
    root = Path(root) if root is not None else PROJECT_ROOT
    path = root / 'state/quota-settings.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        current = read(root)
        keys, follow, renewals, replacements = settings_selection(request, current)
        added = set(renewals) - {row['renewal_key'] for row in renewal_sources(current) if row.get('renewal_enabled')}
        added.update(set(replacements) - {row['renewal_key'] for row in current['accounts'] if row.get('replacement_enabled')})
        if added:
            from parsers import accounts, codex_profiles
            from agent_monitor.quota import codex_quota
            native = current.get('native_renewal')
            if native and native['renewal_key'] in added:
                if (native_renewal_source(root) or {}).get('renewal_key') != native['renewal_key']:
                    raise RenewalSourceUnavailable()
                try:
                    codex_quota.check_identity(accounts.CODEX_AUTH, native['account_id'], native['account_label'])
                    codex_quota.file_auth_recovery_preflight(accounts.CODEX_AUTH)
                except codex_quota.ReadingError:
                    raise RenewalSourceUnavailable() from None
                added.remove(native['renewal_key'])
            for profile in codex_profiles.discover():
                if not profile.account:
                    continue
                name, aid, email = (profile.account[k] for k in ('name', 'account_id', 'email'))
                path_to_auth = profile.home / 'auth.json'
                renewal = _renewal_key(_digest([name, aid, email]), path_to_auth)
                if renewal in added:
                    try:
                        codex_quota.check_identity(path_to_auth, aid, email)
                        codex_quota.file_auth_recovery_preflight(path_to_auth)
                    except codex_quota.ReadingError:
                        raise RenewalSourceUnavailable() from None
                    added.remove(renewal)
            if added:
                raise ValueError('凭据来源已变化，请更新设置后重新选择。')
        write_message(path, {'version': 1, 'revision': uuid.uuid4().hex, 'selected': keys,
                             'follow_running': follow, 'follow_used': request.get('follow_used', current.get('follow_used', False)), 'renewals': renewals, 'replacements': replacements})
        return read(root)


def on_machine(machine, request=None):
    if machine.is_self:
        return read() if request is None else change(request)
    from agent_monitor.snapshots import sync
    command = '~/.local/bin/agent-monitor quota-settings'
    if request is not None:
        command += ' --request ' + shlex.quote(json.dumps(request))
    result = subprocess.run([*sync._SSH_PREFIX, machine.ssh_host, command], capture_output=True,
                            text=True, timeout=15, check=True)
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get('code') == 'renewal_source_unavailable':
        raise RenewalSourceUnavailable()
    if not isinstance(value, dict) or 'revision' not in value or not isinstance(value.get('accounts'), list):
        raise ValueError('目标机器未返回有效设置；请先更新状态核对，不要重复提交。')
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request')
    args = parser.parse_args()
    try:
        value = read() if args.request is None else change(json.loads(args.request))
    except RenewalSourceUnavailable as exc:
        value = {'code': 'renewal_source_unavailable', 'error': str(exc)}
    except (OSError, ValueError, TypeError) as exc:
        value = {'error': str(exc) if isinstance(exc, ValueError) else '设置未能读取或保存，请核对本机状态。'}
    print(json.dumps(value, ensure_ascii=False))


if __name__ == '__main__':
    main()
