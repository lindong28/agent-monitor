"""Local use of the native Codex login, without making a provider request."""
import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from agent_monitor.quota import quota_applicability
from parsers import accounts, codex, codex_activity, codex_profiles


UNKNOWN_USE = '本机 Codex 使用记录的账号或时间无法核实。'


def usage(account, since, previous, links, *, inspect_rollouts=True, retain_basis=False):
    """Only usage after adoption and the last valid local reading can wake this source."""
    now = datetime.now(timezone.utc).timestamp()
    start = quota_applicability.timestamp(since)
    same = (previous.get('account_id'), previous.get('account_label')) == (account.account_id, account.label)
    previous = previous if same else {}
    evidence = quota_applicability.observation(previous.get('quota_observation')) or {}
    observed = quota_applicability.timestamp(evidence.get('observed_at'))
    if (evidence.get('source') != 'active_query' or observed is None or observed > now
            or not quota_applicability.current_window(previous, now=observed)):
        observed = None
    old = previous.get('quota_update') or {}
    peer = old.get('peer_coverage') if old.get('follow_used') else None
    peer_at = peer.get('observed_at') if isinstance(peer, dict) else None
    peer_until = peer.get('valid_until') if isinstance(peer, dict) else None
    if not (type(peer_at) in (float, int) and type(peer_until) in (float, int)
            and math.isfinite(peer_until) and start < peer_at <= now and peer_at < peer_until):
        peer = None
        peer_at = None
    # A formerly current peer observation still settled the use which preceded it.
    # Its expiry or Hub disconnection must not wake a dormant backup source.
    floor = max(start, observed or start, peer_at or start)
    last = quota_applicability.timestamp(old.get('last_used_at')) if old.get('follow_used') else None
    if last is not None and not start < last <= now:
        last = None
    home = accounts.CODEX_AUTH.parent
    error = None
    inputs = [] if retain_basis else None
    try:
        for profile in codex_profiles.discover():
            record = profile.account or {}
            if (profile.home.resolve() == home.resolve() and record.get('account_id') == account.account_id
                    and record.get('email') == account.label):
                durable = codex_activity.usage(profile)
                last = max(last or 0, quota_applicability.timestamp(durable['last_used_at']) or 0) or None
                if last is not None and last <= start:
                    last = None
                error = durable['usage_error']
                break
        last, uncertain = _thread_usage(home, account, max(floor, last or 0), now, last, links, inspect_rollouts, inputs)
        if uncertain:
            error = UNKNOWN_USE
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        error = UNKNOWN_USE
    pending = last is not None and last > floor
    peer_covered = peer and last and last <= peer_at and (observed is None or observed < peer_at)
    basis = hashlib.sha256(json.dumps(sorted(inputs)).encode()).hexdigest() if inputs else None
    return {**({'usage_basis': basis} if retain_basis else {}), **({'peer_coverage': peer} if peer else {}),
            'last_used_at': datetime.fromtimestamp(last, timezone.utc).isoformat() if last else None,
            'usage_pending': pending, 'usage_error': error, 'follow_used': True, 'eligible': pending,
            'update_reason': ('after_use' if pending else 'native_unverified' if error
                              else 'peer_covered' if peer_covered else 'native_idle')}


def _thread_usage(home, account, floor, now, last, links, inspect_rollouts=True, inputs=None):
    # The indexed clock selects files only. Renaming or archiving a thread is not usage.
    state = home / 'state_5.sqlite'
    if not state.is_file():
        return last, True
    roots = [(home / child).resolve() for child in ('sessions', 'archived_sessions')]
    uncertain = False
    with closing(sqlite3.connect(state.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
        rows = list(conn.execute(
            'SELECT id, rollout_path, creator_account_id, creator_user_id FROM threads '
            'WHERE updated_at >= ? AND model_provider = ?', (int(floor), 'openai')))
    if not rows:
        return last, False
    member = accounts.codex_thread_member(account)
    for session, raw_path, workspace, creator in rows:
        if (workspace and workspace != account.account_id) or (creator and member and creator != member):
            continue
        if not isinstance(raw_path, str) or not raw_path:
            uncertain = True
            continue
        path = Path(raw_path).resolve()
        if not any(path.is_relative_to(root) for root in roots):
            continue
        if inputs is not None:
            stat = path.stat()
            inputs.append((str(session), str(path), str(workspace), str(creator), str(member),
                           links.shared_store, links.excludes(session), stat.st_dev, stat.st_ino,
                           stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        if not inspect_rollouts:
            continue
        errors = []
        entries = codex.parse_file(path, source_errors=errors)
        times = []
        uncertain |= bool(errors)
        for entry in entries:
            if not any((entry.input_tokens, entry.output_tokens, entry.cache_read_tokens, entry.cache_creation_tokens)):
                continue
            at = entry.timestamp.timestamp()
            if entry.session_id != session or at > now:
                uncertain = True
            elif at > floor:
                times.append(at)
        if not times:
            continue
        if not workspace or not member or not creator or links.shared_store or links.excludes(session):
            uncertain = True
            continue
        last = max(last or 0, max(times))
    return last, uncertain
