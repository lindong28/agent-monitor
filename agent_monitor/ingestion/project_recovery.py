"""On-demand evidence for an explicitly reviewed project assignment.

Collection reuses cached metadata for source identity. Explicit blocker evidence
reads only bounded headers; conversation bodies and provider stores are never inputs.
"""
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from .project_identity import ProjectIdentityRecoveryError, normalize_remote


def source_project_evidence(store, source_path, headers, *, archive_path=None):
    """Return this path's observed origin and retained prior assignment.

    Headers are already cached by normal discovery. Only an unbound path that
    needs this indexed archive lookup; bound identities bypass it.
    """
    current = {name: remote for name, (cwd, remote) in headers.items() if cwd == source_path}
    origins = set(current.values())
    observed = next(iter(origins)) if len(origins) == 1 and None not in origins else None
    archive = Path(archive_path) if archive_path is not None else Path(store.path).with_name('usage_archive.sqlite3')
    previous = None
    if not archive.is_file():
        return observed, previous
    try:
        with closing(sqlite3.connect(archive.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'archive_meta' in tables:
                row = conn.execute("SELECT value FROM archive_meta WHERE key='usage_projection_context'").fetchone()
                if row:
                    previous = json.loads(row[0])[0].get(source_path)
            if 'usage_events' not in tables:
                return observed, previous
            key = json.dumps(source_path, ensure_ascii=False)
            retained = conn.execute("SELECT 1 FROM usage_events WHERE json_quote(json_extract(entry,'$.project'))=? LIMIT 1", (key,)).fetchone()
            if retained:
                if not {'source_files_v2', 'file_observations_v2'} <= tables:
                    return None, previous
                orphan = conn.execute(
                    "SELECT 1 FROM usage_events u WHERE json_quote(json_extract(u.entry,'$.project'))=? "
                    "AND NOT EXISTS (SELECT 1 FROM file_observations_v2 f WHERE f.dedup_key=u.dedup_key) LIMIT 1", (key,)).fetchone()
                if orphan:
                    return None, previous
                paths = {row[0] for row in conn.execute(
                    "SELECT DISTINCT s.path FROM source_files_v2 s JOIN file_observations_v2 f USING(file_id) "
                    "WHERE f.dedup_key IN (SELECT dedup_key FROM usage_events WHERE json_quote(json_extract(entry,'$.project'))=?)", (key,))}
                if not paths or not paths <= current.keys():
                    return None, previous
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError):
        return None, None
    return observed, previous


def reviewed_assignment(store, source_path, project):
    blocker = next((b for b in store.list_blockers() if b['source_path'] == source_path), None)
    if blocker is None:
        raise ProjectIdentityRecoveryError('No active blocker for %s; run rollup blockers.' % source_path)
    item = {'source_path': source_path, 'project': project,
            'expected_blocker': {key: blocker[key] for key in
                                 ('reason', 'resolved_candidate', 'pin_candidate', 'first_seen')}}
    manifest = {'version': 1, 'assignments': [item]}
    revision = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    return manifest, revision


def display_remote(value):
    """Show repository identity, excluding URL credentials/query/fragment."""
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        return None
    value = value.split('?', 1)[0].split('#', 1)[0]
    value = normalize_remote(value)
    if '@' in value:
        value = value.rsplit('@', 1)[1]
    return value or None


def _source_remote(path, source_path):
    try:
        # Codex's session_meta normally occurs first. Never parse an unbounded
        # transcript to compensate for a missing or malformed metadata header.
        with Path(path).open('rb') as handle:
            remaining = 65536
            for _ in range(64):
                line = handle.readline(remaining + 1)
                remaining -= len(line)
                if not line or remaining < 0:
                    return None
                try:
                    value = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(value, dict) or value.get('type') != 'session_meta':
                    continue
                meta = value.get('payload')
                if not isinstance(meta, dict) or meta.get('cwd') != source_path:
                    return None
                git = meta.get('git')
                return display_remote(git.get('repository_url')) if isinstance(git, dict) else None
    except OSError:
        return None
    return None


def blocker_evidence(store, source_path, *, source_limit=128, archive_path=None):
    """Read retained facts for one path; absent evidence stays explicitly unknown."""
    project, resolution = store.resolve_project(source_path)
    result = {'current_remote': display_remote(project) if resolution == 'remote' else None,
              'usage': None, 'origins': {}, 'source_unavailable': 0,
              'source_omitted': 0, 'source_evidence_available': False, 'authority': None}
    archive = Path(archive_path) if archive_path is not None else Path(store.path).with_name('usage_archive.sqlite3')
    if not archive.is_file():
        return result
    try:
        with closing(sqlite3.connect(archive.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'usage_events' not in tables:
                return result
            has_prepared = 'prepared_usage' in tables
            joins = ' LEFT JOIN prepared_usage p USING(dedup_key)' if has_prepared else ''
            cost = ("CASE WHEN p.dedup_key IS NOT NULL AND json_type(p.entry,'$.v')='array' THEN json_extract(p.entry,'$.v[5]') "
                    "WHEN p.dedup_key IS NOT NULL THEN json_extract(p.entry,'$.cost_usd') "
                    "ELSE json_extract(u.entry,'$.cost_usd') END" if has_prepared else
                    "json_extract(u.entry,'$.cost_usd')")
            row = conn.execute("SELECT count(*),min(json_extract(u.entry,'$.timestamp')),"
                               "max(json_extract(u.entry,'$.timestamp')),"
                               "sum(json_extract(u.entry,'$.input_tokens')+json_extract(u.entry,'$.output_tokens')+"
                               "json_extract(u.entry,'$.cache_creation_tokens')+json_extract(u.entry,'$.cache_read_tokens')),"
                               "sum(" + cost + "),count(" + cost + ") FROM usage_events u" + joins +
                               " WHERE json_quote(json_extract(u.entry,'$.project'))=?", (json.dumps(source_path, ensure_ascii=False),)).fetchone()
            result['usage'] = dict(zip(('entries', 'start', 'end', 'tokens', 'known_cost', 'priced'), row))
            if 'archive_meta' in tables:
                row = conn.execute("SELECT value FROM archive_meta WHERE key='history_authoritative_from'").fetchone()
                result['authority'] = row[0] if row else None
            if {'source_files_v2', 'file_observations_v2'} <= tables:
                paths = [row[0] for row in conn.execute(
                    "SELECT DISTINCT s.path FROM source_files_v2 s JOIN file_observations_v2 f USING(file_id) "
                    "WHERE f.dedup_key IN (SELECT dedup_key FROM usage_events WHERE json_quote(json_extract(entry,'$.project'))=?) "
                    "ORDER BY s.path LIMIT ?", (json.dumps(source_path, ensure_ascii=False), source_limit + 1))]
                result['source_evidence_available'] = True
                orphan = conn.execute(
                    "SELECT 1 FROM usage_events u WHERE json_quote(json_extract(u.entry,'$.project'))=? "
                    "AND NOT EXISTS (SELECT 1 FROM file_observations_v2 f WHERE f.dedup_key=u.dedup_key) LIMIT 1",
                    (json.dumps(source_path, ensure_ascii=False),)).fetchone()
                if orphan:
                    result['source_evidence_available'] = False
                result['source_omitted'] = int(len(paths) > source_limit)
            else:
                paths = []
        # Release the SQLite read transaction before touching source files.
        origins = Counter()
        for path in paths[:source_limit]:
            remote = _source_remote(path, source_path)
            if remote is None:
                result['source_unavailable'] += 1
            else:
                origins[remote] += 1
        result['origins'] = dict(sorted(origins.items()))
    except (OSError, sqlite3.Error, ValueError):
        # Do not report partial amounts as a complete retained-path subtotal.
        result['usage'] = None
        result['source_evidence_available'] = False
    return result
