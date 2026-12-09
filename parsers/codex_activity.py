"""Read local launcher activity, never shared logs or provider credentials."""
from datetime import datetime, timezone
import json
import os
import stat
import sys
import uuid

from agent_monitor.runtime.process_identity import IdentityUnknown, identity


def live(records, *, coding_only=False):
    """Recheck captured task identities immediately before a follow-only dispatch."""
    for record in records:
        if coding_only and record.get('coding_use') is not True:
            continue
        try:
            if identity(record['pid']) == record['process_identity']:
                return True
        except (OSError, ValueError, IdentityUnknown):
            continue
    return False


def observe(profile):
    result = {'running_tasks': 0, 'coding_tasks': 0, 'activity_checked_at': datetime.now(timezone.utc).isoformat(),
              'activity_error': None, '_records': []}
    root = profile.home.parent
    directory = root / 'running-tasks'
    try:
        if directory.is_symlink():
            raise ValueError('symlink activity directory')
        paths = list(directory.glob('*.json')) if directory.exists() else []
        if not paths:
            return result
        bound = json.loads((root / 'profile.json').read_text())['identity']
        for path in paths:
            try:
                if path.is_symlink():
                    raise ValueError('symlink activity record')
                record = json.loads(path.read_text())
                if (record.get('version') != 1 or record.get('profile') != profile.account['name']
                        or not isinstance(record.get('account'), dict)
                        or record['account'] != bound
                        or any(not isinstance(bound.get(k), str) or not bound[k]
                               for k in ('account_id', 'email', 'subject'))
                        or bound['account_id'] != profile.account['account_id']
                        or bound['email'] != profile.account['email']
                        or not isinstance(record.get('process_identity'), dict)
                        or record['process_identity'].get('uid') != os.getuid()):
                    raise ValueError('invalid activity identity')
                if identity(record.get('pid')) == record['process_identity']:
                    result['_records'].append(record)
            except FileNotFoundError:
                continue  # Normal concurrent launcher exit.
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IdentityUnknown):
                result['activity_error'] = '部分运行记录无效或无法核实；仅跟随已核实的任务。'
    except (OSError, ValueError, KeyError, TypeError):
        result['activity_error'] = '运行状态无法读取；未据此自动选择账号。'
    result['running_tasks'] = len({(r['pid'], json.dumps(r['process_identity'], sort_keys=True)) for r in result['_records']})
    result['coding_tasks'] = len({(r['pid'], json.dumps(r['process_identity'], sort_keys=True)) for r in result['_records'] if r.get('coding_use') is True})
    return result


def usage(profile):
    """Read the launcher's durable use fact; neither credentials nor shared history."""
    from agent_monitor.quota.quota_applicability import timestamp
    result = {'last_used_at': None, 'usage_error': None}
    root = profile.home.parent
    path = root / 'usage-activity.json'
    try:
        if path.is_symlink():
            raise ValueError('symlink usage record')
        record = json.loads(path.read_text())
        bound = json.loads((root / 'profile.json').read_text())['identity']
        at = timestamp(record.get('last_used_at'))
        if (record.get('version') != 1 or record.get('profile') != profile.account['name']
                or not isinstance(bound, dict) or record.get('account') != bound
                or any(not isinstance(bound.get(k), str) or not bound[k] for k in ('account_id', 'email', 'subject'))
                or bound['account_id'] != profile.account['account_id'] or bound['email'] != profile.account['email']
                or at is None or at > datetime.now(timezone.utc).timestamp()):
            raise ValueError('invalid usage identity or time')
        result['last_used_at'] = record['last_used_at']
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        result['usage_error'] = '使用记录无法核实；未据此自动选择账号。'
    return result


def _legacy_identity_valid(value):
    if (not isinstance(value, dict) or type(value.get('uid')) is not int
            or value['uid'] != os.getuid()):
        return False
    start = value.get('start')
    if sys.platform == 'darwin':
        return (set(value) == {'uid', 'start'} and isinstance(start, list) and len(start) == 2
                and all(type(part) is int for part in start)
                and start[0] > 0 and 0 <= start[1] < 1000000)
    if sys.platform == 'linux':
        try:
            return (set(value) == {'uid', 'start', 'boot'} and isinstance(start, str)
                    and start.isascii() and start.isdecimal() and int(start) > 0
                    and str(uuid.UUID(value['boot'])) == value['boot'])
        except (ValueError, TypeError, AttributeError, KeyError):
            return False
    return False


def _read_legacy_receipt(path):
    # Validate the opened inode, not a pre-open path check. O_NONBLOCK prevents
    # malformed FIFO files from blocking the machine's collection.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        metadata = os.fstat(handle.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_nlink != 1 or metadata.st_mode & 0o077
                or metadata.st_size > 256 * 1024):
            raise ValueError('invalid legacy receipt file')
        data = handle.read(256 * 1024 + 1)
        if len(data) > 256 * 1024:
            raise ValueError('legacy receipt too large')
        return json.loads(data)


def legacy_coverage(profile, previous=None):
    """Track only installation-verified legacy tasks, including exit before first scan.

    The saved boundary is when absence was observed, never an asserted use time.
    Keeping discharged receipt boundaries prevents repeated compensation.
    """
    import hashlib
    import re
    from agent_monitor.quota.quota_applicability import timestamp
    result = {'legacy_coverage': {}, 'legacy_identity': None, 'coverage_required_after': None,
              'legacy_running_tasks': 0, '_legacy_records': [], 'legacy_last_used_at': None,
              'legacy_usage_error': None}
    root = profile.home.parent
    path = root / 'legacy-usage-activity.json'
    try:
        if path.is_symlink():
            raise ValueError('symlink legacy usage')
        record = _read_legacy_receipt(path)
        bound = json.loads((root / 'profile.json').read_text())['identity']
        if (record.get('version') != 1 or record.get('profile') != profile.account['name']
                or record.get('account') != bound
                or any(not isinstance(bound.get(k), str) or not bound[k] for k in ('account_id', 'email', 'subject'))
                or bound['account_id'] != profile.account['account_id'] or bound['email'] != profile.account['email']
                or not isinstance(record.get('tasks'), list)):
            raise ValueError('invalid legacy identity')
        result['legacy_identity'] = hashlib.sha256(json.dumps(bound, sort_keys=True).encode()).hexdigest()
        for task in record['tasks']:
            try:
                now = datetime.now(timezone.utc)
                started = timestamp(task.get('started_at'))
                checked = timestamp(task.get('migration_checked_at'))
                expected = task.get('process_identity')
                if (not isinstance(task.get('receipt_id'), str) or not re.fullmatch('[0-9a-f]{32}', task['receipt_id'])
                        or type(task.get('pid')) is not int or not 1 < task['pid'] < 2**31
                        or not _legacy_identity_valid(expected)
                        or started is None or checked is None or not started <= checked <= now.timestamp()):
                    raise ValueError('invalid legacy task')
                key = hashlib.sha256(json.dumps([bound, task], sort_keys=True).encode()).hexdigest()
                prior = (previous or {}).get(key)
                prior_time = timestamp(prior)
                if prior_time is not None and checked <= prior_time <= now.timestamp():
                    result['legacy_coverage'][key] = prior
                elif identity(task['pid']) == expected:
                    result['_legacy_records'].append(dict(task, coding_use=True))
                else:
                    result['legacy_coverage'][key] = datetime.now(timezone.utc).isoformat()
                if timestamp(result['legacy_last_used_at']) is None or started > timestamp(result['legacy_last_used_at']):
                    result['legacy_last_used_at'] = task['started_at']
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IdentityUnknown):
                result['legacy_usage_error'] = '旧任务状态无法核实；未据此确认结束。'
        result['legacy_running_tasks'] = len(result['_legacy_records'])
        if result['legacy_coverage']:
            result['coverage_required_after'] = max(result['legacy_coverage'].values(), key=timestamp)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        result['legacy_usage_error'] = '旧任务使用记录无法核实；未据此自动选择账号。'
    return result
