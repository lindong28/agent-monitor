"""Local retained usage statistics; never stores transcript content."""

import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_monitor.contracts.usage import UsageEntry, complete_usage_observation
from agent_monitor.contracts.session import EMPTY_GROK_PROBES, merge_metadata
from .usage_gap_cache import has_pending_parent


_COUNTER_GAP = "inherited subagent history has no measurable counter"
_PARTIAL_PREFIX = "observations-counter-gap-v1:"
_INPUT_GAPS = "observations-input-gaps-v1:"
_RESPONSE_GAPS = "observations-response-gaps-v1:"


def _file_identity(path, *, verify_access=False):
    try:
        if verify_access:
            with path.open("rb") as source:
                stat = os.fstat(source.fileno())
        else:
            stat = path.stat()
        return [stat.st_dev, stat.st_ino, stat.st_ctime_ns]
    except OSError:
        return None


def _cached_source_gaps(cached, signature, path):
    if not cached:
        return None
    # Both older gap encodings predate independent response evidence. Recheck
    # those counter gaps once; unaffected successes keep their reader identity.
    prefix = next((tag for tag in (_INPUT_GAPS, _RESPONSE_GAPS) if cached.startswith(tag)), None)
    if prefix:
        try:
            sig, identity, errors = json.loads(cached[len(prefix):])
            if prefix == _INPUT_GAPS and _has_counter_gap(errors):
                return None
            if sig == signature and identity and identity == _file_identity(path, verify_access=True):
                return errors
        except (ValueError, TypeError):
            pass
    return None


def _has_counter_gap(errors):
    return any(error.get("error", "").endswith("ValueError: " + _COUNTER_GAP) for error in errors)


def _source_gap_signature(errors, signature, path, before):
    if signature is None or before is None or _file_identity(path) != before:
        return None
    for error in errors:
        if error.get("path") == str(path) and error.get("stage") == "usage_coverage":
            # Native readers report deterministic missing counters. Reuse only
            # under the same source identity and metadata-aware parse signature.
            continue
        if (error.get("stage") == "usage_observation" and error.get("error") ==
                "incomparable usage observations; retained earlier observed snapshot"):
            continue  # This parse's own conflict; cross-file merges use archive_observation_errors.
        if error.get("path") != str(path) or error.get("stage") != "parse":
            return None
        match = re.fullmatch(r"line [1-9][0-9]*: ValueError: (.+)", error.get("error", ""))
        reason = match[1] if match else None
        if reason in (_COUNTER_GAP, "copied fork prefix has no explicit inherited boundary"):
            continue
        if reason in ("history_base parent missing or ambiguous", "copied fork parent missing or ambiguous") and has_pending_parent(signature):
            continue
        # I/O and unknown diagnostics have no proven stable dependency identity.
        return None
    prefix = _RESPONSE_GAPS if _has_counter_gap(errors) else _INPUT_GAPS
    return prefix + json.dumps([signature, before, errors])


def _encode(entry):
    # UsageEntry contains scalar statistics plus the timestamp. Avoid asdict's
    # recursive deepcopy of every field on every collection.
    value = vars(entry).copy()
    value["timestamp"] = entry.timestamp.isoformat()
    return value


def _decode(value):
    return UsageEntry(**dict(value, timestamp=datetime.fromisoformat(value["timestamp"])))


def _set_excluded_probes(conn, hidden):
    # Keep the original usage_sessions rows for recovery. The exclusion
    # belongs to this committed collection only, just like its clock.
    key = EMPTY_GROK_PROBES
    previous = conn.execute("SELECT value FROM archive_meta WHERE key=?", (key,)).fetchone()
    value = json.dumps(sorted(hidden)) if hidden else None
    if value == (previous[0] if previous else None):
        return
    conn.execute("DELETE FROM archive_meta WHERE key IN (?, 'collected_projection_id_v1')", (key,))
    if value:
        conn.execute("INSERT INTO archive_meta VALUES (?, ?)", (key, value))


def excluded_probes(conn):
    saved = conn.execute("SELECT value FROM archive_meta WHERE key=?", (EMPTY_GROK_PROBES,)).fetchone()
    return set(json.loads(saved[0])) if saved else set()


def _bind_collected_projection(conn, result, observed_at):
    """Invalidate the join identity on writes, including writes by older collectors."""
    key = "collected_projection_id_v1"
    saved = conn.execute("SELECT value FROM archive_meta WHERE key=?", (key,)).fetchone()
    if saved is None:
        for table in ("usage_events", "prepared_usage", "usage_sessions"):
            for operation in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(f"CREATE TRIGGER IF NOT EXISTS collected_{table}_{operation} "
                             f"AFTER {operation} ON {table} BEGIN "
                             f"DELETE FROM archive_meta WHERE key='{key}'; END")
        identity = uuid.uuid4().hex
        conn.execute("INSERT INTO archive_meta VALUES (?, ?)", (key, identity))
    else:
        identity = saved[0]
    result.collected_projection_id = identity
    result.collected_observed_at = observed_at.isoformat()


class UsageArchive:
    def __init__(self, path):
        self.path = Path(path)
        self.session_metadata = []
        self.retained_grok_probes = []
        self.session_profiles = {}

    def filter_probes(self, hidden):
        # Keep excluded rows available to full-detail exports and continuity checks.
        self.retained_grok_probes = []
        if hidden:
            visible = []
            for row in self.session_metadata:
                if row["agent_id"] == "grok" and row["session_id"] in hidden:
                    self.retained_grok_probes.append(row)
                else:
                    visible.append(row)
            self.session_metadata = visible

    def read(self):
        self.retained_grok_probes = []
        if not self.path.exists():
            return [], None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            self.session_metadata = self._read_sessions(conn)
            self.session_profiles = self._read_session_profiles(conn)
            return self._read(conn)

    @staticmethod
    def _read_session_profiles(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_session_profiles'").fetchone():
            return {}
        return {(agent, session): scope for agent, session, scope in
                conn.execute("SELECT agent_id, session_id, scope FROM native_session_profiles")}

    @staticmethod
    def _retain_session_profiles(conn, bindings):
        if not bindings:
            return
        conn.execute("""CREATE TABLE IF NOT EXISTS native_session_profiles (
            agent_id TEXT NOT NULL, session_id TEXT NOT NULL, scope TEXT NOT NULL,
            PRIMARY KEY(agent_id, session_id)) WITHOUT ROWID""")
        conn.executemany("INSERT OR IGNORE INTO native_session_profiles VALUES (?, ?, ?)", bindings)

    @staticmethod
    def _read_sessions(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_sessions'").fetchone():
            return []
        return merge_metadata(observed=[json.loads(row[0]) for row in conn.execute("SELECT metadata FROM usage_sessions")])

    @staticmethod
    def _read(conn):
        entries = [_decode(json.loads(row[0])) for row in conn.execute(
            "SELECT entry FROM usage_events ORDER BY dedup_key"
        )]
        row = conn.execute(
            "SELECT value FROM archive_meta WHERE key = 'history_authoritative_from'"
        ).fetchone()
        return entries, row[0] if row else None

    @staticmethod
    def _initialize_incremental(conn):
        from . import usage_models
        usage_models.initialize(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS archive_dirty (dedup_key TEXT PRIMARY KEY)")
        # Separate from projection dirtiness: ordinary full-read callers do not
        # consume archive_dirty, and downgrade writers must invalidate replay.
        conn.execute("CREATE TABLE IF NOT EXISTS archive_pending_merge (dedup_key TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS usage_project_counts (project TEXT PRIMARY KEY, event_count INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS file_observations (path TEXT NOT NULL, position INTEGER NOT NULL, dedup_key TEXT NOT NULL, entry TEXT NOT NULL, PRIMARY KEY(path, position))")
        conn.execute("CREATE INDEX IF NOT EXISTS file_observations_key ON file_observations(dedup_key, path, position)")
        conn.execute("CREATE TABLE IF NOT EXISTS archive_observation_errors (dedup_key TEXT NOT NULL, path TEXT NOT NULL, position INTEGER NOT NULL, error TEXT NOT NULL, PRIMARY KEY(dedup_key, path, position))")
        if not conn.execute("SELECT 1 FROM archive_meta WHERE key=?", ("incremental_observations_v1",)).fetchone():
            conn.execute("INSERT OR IGNORE INTO archive_dirty SELECT dedup_key FROM usage_events")
            conn.execute("INSERT OR IGNORE INTO archive_pending_merge SELECT dedup_key FROM usage_events")
            conn.execute("DELETE FROM usage_project_counts")
            conn.execute("INSERT INTO usage_project_counts SELECT json_quote(json_extract(entry, '$.project')), count(*) FROM usage_events GROUP BY json_quote(json_extract(entry, '$.project'))")
            conn.execute("INSERT INTO archive_meta VALUES ('incremental_observations_v1', '1')")
        for operation in ("INSERT", "UPDATE", "DELETE"):
            old = "" if operation == "INSERT" else """
                INSERT INTO archive_dirty VALUES (OLD.dedup_key) ON CONFLICT(dedup_key) DO NOTHING;
                INSERT INTO archive_pending_merge VALUES (OLD.dedup_key) ON CONFLICT(dedup_key) DO NOTHING;
                UPDATE usage_project_counts SET event_count=event_count-1
                    WHERE project=json_quote(json_extract(OLD.entry, '$.project'));
                DELETE FROM usage_project_counts WHERE project=json_quote(json_extract(OLD.entry, '$.project')) AND event_count=0;
            """
            new = "" if operation == "DELETE" else """
                INSERT INTO archive_dirty VALUES (NEW.dedup_key) ON CONFLICT(dedup_key) DO NOTHING;
                INSERT INTO archive_pending_merge VALUES (NEW.dedup_key) ON CONFLICT(dedup_key) DO NOTHING;
                INSERT INTO usage_project_counts VALUES (json_quote(json_extract(NEW.entry, '$.project')), 1)
                    ON CONFLICT(project) DO UPDATE SET event_count=event_count+1;
            """
            conn.execute("CREATE TRIGGER IF NOT EXISTS usage_events_incremental_%s AFTER %s ON usage_events BEGIN %s %s END" % (operation.lower(), operation, old, new))

    @staticmethod
    def _initialize_source_paths(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS source_files_v2 (file_id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
        conn.execute("CREATE TABLE IF NOT EXISTS file_observations_v2 (file_id INTEGER NOT NULL, position INTEGER NOT NULL, dedup_key TEXT NOT NULL, entry TEXT NOT NULL, PRIMARY KEY(file_id, position)) WITHOUT ROWID")
        conn.execute("CREATE INDEX IF NOT EXISTS file_observations_v2_key ON file_observations_v2(dedup_key, file_id, position)")
        conn.execute("CREATE TABLE IF NOT EXISTS legacy_observation_paths_v2 (path TEXT PRIMARY KEY)")
        if not conn.execute("SELECT 1 FROM archive_meta WHERE key=?", ("source_observations_v2",)).fetchone():
            # Copy exact observations before making their existing signatures
            # cacheable under v2. NULL/older opaque signatures still retry.
            conn.execute("INSERT INTO source_files_v2(path) SELECT DISTINCT path FROM file_observations")
            conn.execute("INSERT INTO file_observations_v2 SELECT s.file_id, o.position, o.dedup_key, o.entry FROM file_observations o JOIN source_files_v2 s ON s.path=o.path")
            prefix = "observations-v1:"
            conn.execute("UPDATE parsed_files SET signature=? || substr(signature, ?) WHERE substr(signature, 1, ?)=?",
                         ("observations-v2:", len(prefix) + 1, len(prefix), prefix))
            conn.execute("DELETE FROM file_observations")
            conn.execute("INSERT INTO archive_meta VALUES (?, '1')", ("source_observations_v2",))
        # Keep the old table/index shape so an actual older writer can run.
        # Its writes invalidate v2 even if no raw event happened to change.
        for operation in ("INSERT", "UPDATE", "DELETE"):
            references = ("NEW",) if operation == "INSERT" else ("OLD",) if operation == "DELETE" else ("OLD", "NEW")
            statements = " ".join("INSERT INTO legacy_observation_paths_v2 VALUES (%s.path) ON CONFLICT(path) DO NOTHING;" % ref for ref in references)
            conn.execute("CREATE TRIGGER IF NOT EXISTS file_observations_legacy_v2_%s AFTER %s ON file_observations BEGIN %s END" % (operation.lower(), operation, statements))

    @staticmethod
    def _forget_observations(conn, path, affected):
        source = conn.execute("SELECT file_id FROM source_files_v2 WHERE path=?", (path,)).fetchone()
        if source:
            affected.update(row[0] for row in conn.execute(
                "SELECT dedup_key FROM file_observations_v2 WHERE file_id=?", source))
            conn.execute("DELETE FROM file_observations_v2 WHERE file_id=?", source)
            conn.execute("DELETE FROM source_files_v2 WHERE file_id=?", source)
        affected.update(row[0] for row in conn.execute(
            "SELECT dedup_key FROM file_observations WHERE path=?", (path,)))
        conn.execute("DELETE FROM file_observations WHERE path=?", (path,))
        # The legacy DELETE above can enqueue this path again. Clear it only
        # after this path has been handled, in the same writer transaction.
        conn.execute("DELETE FROM legacy_observation_paths_v2 WHERE path=?", (path,))

    @staticmethod
    def _replace_observations(conn, path, entries, affected):
        source = conn.execute("SELECT file_id FROM source_files_v2 WHERE path=?", (path,)).fetchone()
        if source is None:
            if not entries:
                return
            file_id = conn.execute("INSERT INTO source_files_v2(path) VALUES (?)", (path,)).lastrowid
            previous = {}
        else:
            file_id = source[0]
            previous = {position: (key, payload) for position, key, payload in conn.execute(
                "SELECT position, dedup_key, entry FROM file_observations_v2 WHERE file_id=?", (file_id,))}
        changed = []
        for position, entry in enumerate(entries):
            key, payload = entry.dedup_key, json.dumps(_encode(entry))
            old = previous.pop(position, None)
            if old == (key, payload):
                continue
            if old is not None:
                affected.add(old[0])
            affected.add(key)
            changed.append((file_id, position, key, payload))
        conn.executemany("INSERT INTO file_observations_v2 VALUES (?, ?, ?, ?) ON CONFLICT(file_id, position) "
                         "DO UPDATE SET dedup_key=excluded.dedup_key, entry=excluded.entry", changed)
        if previous:
            affected.update(key for key, _ in previous.values())
            conn.executemany("DELETE FROM file_observations_v2 WHERE file_id=? AND position=?",
                             ((file_id, position) for position in previous))
        if not entries:
            conn.execute("DELETE FROM source_files_v2 WHERE file_id=?", (file_id,))

    @staticmethod
    def _replay(existing, observations):
        errors = []
        seen = False
        for path, position, entry in observations:
            if entry.agent_id == "claude-code":
                diagnostics = []
                entry = complete_usage_observation(existing, entry, diagnostics)
                errors.extend((path, position, error) for error in diagnostics)
            elif entry.agent_id in ("grok", "kimi", "agy"):
                from parsers.native_usage import merge_observation
                diagnostics = []
                entry = merge_observation(existing, entry, diagnostics)
                errors.extend((path, position, error) for error in diagnostics)
            elif seen:
                continue
            seen = True
            existing = entry
        return existing, errors

    @staticmethod
    def _check_work_coverage(conn, scan, previous, changed, errors):
        """A source may have vanished while its immutable usage survived."""
        # A fork can now dispute a parent event but keep the same first
        # observation. Its dedup key need not appear in the changed set.
        disputed = [e.get("path") for e in errors if e.get("stage") == "usage_observation"]
        if disputed:
            rows = conn.execute("SELECT json_extract(entry, '$.agent_id'), json_extract(entry, '$.session_id') "
                                "FROM usage_events WHERE dedup_key IN (SELECT value FROM json_each(?))",
                                (json.dumps(disputed),))
            for key in rows:
                scan.work_accounts.pop(key, None)
        prior = {(row["agent_id"], row["session_id"]): row.get("account") for row in previous
                 if (row["agent_id"], row["session_id"]) in scan.work_accounts}
        pending = {}
        for key, account in list(scan.work_accounts.items()):
            if key not in scan.work_events:
                if key not in changed and prior.get(key) == account:
                    continue  # Exact cache hit and no event for this session changed.
                path, _ = scan.new_work[key]
                rows = conn.execute("SELECT o.entry FROM file_observations_v2 o "
                                    "JOIN source_files_v2 s ON o.file_id=s.file_id WHERE s.path=?", (str(path),))
                scan.record_work_events(key, (_decode(json.loads(row[0])) for row in rows))
            if key in scan.work_accounts:
                pending.setdefault(key[0], []).append(key[1])
        # Batch first claims/rechecks by client, using the dedup_key prefix.
        # A normal unchanged round does not materialize retained usage here.
        for agent, sessions in pending.items():
            rows = conn.execute("SELECT entry FROM usage_events WHERE dedup_key GLOB ? "
                                "AND json_extract(entry, '$.session_id') IN (SELECT value FROM json_each(?))",
                                (agent + ":*", json.dumps(sessions)))
            scan.check_coverage(_decode(json.loads(row[0])) for row in rows)

    def collect(self, paths, parser, signature_for, source_errors, bucket_timezone,
                force_reload=False, now=None, session_metadata=(), session_metadata_transform=None,
                *, prepare=None, deferred_paths=(), copy_context=None, native_scan=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30)) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS archive_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS usage_events (dedup_key TEXT PRIMARY KEY, entry TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS usage_sessions (agent_id TEXT NOT NULL, session_id TEXT NOT NULL, metadata TEXT NOT NULL, PRIMARY KEY(agent_id, session_id))")
                conn.execute("CREATE TABLE IF NOT EXISTS parsed_files (path TEXT PRIMARY KEY, signature TEXT, entries TEXT NOT NULL)")
                self._initialize_incremental(conn)
                self._initialize_source_paths(conn)
                current = now or datetime.now(timezone.utc)
                authority = (current.astimezone(bucket_timezone).date() + timedelta(days=1)).isoformat()
                conn.execute("INSERT OR IGNORE INTO archive_meta VALUES ('history_authoritative_from', ?)", (authority,))
                authority = conn.execute("SELECT value FROM archive_meta WHERE key='history_authoritative_from'").fetchone()[0]
                affected = {row[0] for row in conn.execute("SELECT dedup_key FROM archive_pending_merge")}
                active_paths = sorted({Path(path) for path in paths})
                active = {str(path) for path in active_paths} | {str(path) for path in deferred_paths}
                cached_files = dict(conn.execute("SELECT path, signature FROM parsed_files"))
                dictionary_paths = {row[0] for row in conn.execute("SELECT path FROM source_files_v2")}
                legacy_paths = {row[0] for row in conn.execute("SELECT path FROM legacy_observation_paths_v2")}
                for path in (cached_files.keys() | dictionary_paths | legacy_paths) - active:
                    self._forget_observations(conn, path, affected)
                    conn.execute("DELETE FROM parsed_files WHERE path=?", (path,))
                # An older reader may already have cached the terminal step
                # but rejected its newly supplied model. Revisit only disputed
                # agy keys on a real reread (including a parser upgrade).
                agy_disputes = {row[0] for row in conn.execute(
                    "SELECT DISTINCT dedup_key FROM archive_observation_errors WHERE dedup_key GLOB 'agy:*'")}
                parse_errors = []
                for path in active_paths:
                    key = str(path)
                    error_count = len(source_errors)
                    try:
                        signature = signature_for(path)
                        # Old code must reparse rather than trust the empty
                        # compatibility payload; old-format writes invalidate us.
                        tagged = "observations-v2:" + signature if signature is not None else None
                        if not force_reload and key not in legacy_paths and tagged is not None:
                            cached = cached_files.get(key)
                            if cached == tagged:
                                if native_scan is not None and key in dictionary_paths:
                                    native_scan.observe_work(path, source_errors)
                                continue
                            errors = _cached_source_gaps(cached, signature, path)
                            if errors is not None:
                                parse_errors.extend((key, -1, error) for error in errors)
                                continue
                        before = _file_identity(path)
                        entries = list(parser(path))
                        after = signature_for(path)
                        if after != signature:
                            tagged = None
                        elif len(source_errors) != error_count:
                            tagged = _source_gap_signature(source_errors[error_count:], signature, path, before)
                    except Exception as exc:
                        source_errors.append({"path": key, "stage": "archive_parse", "error": "%s: %s" % (type(exc).__name__, exc)})
                        self._forget_observations(conn, key, affected)
                        conn.execute("UPDATE parsed_files SET signature=NULL WHERE path=?", (key,))
                    else:
                        if key in legacy_paths:
                            self._forget_observations(conn, key, affected)
                        if agy_disputes:
                            affected.update(e.dedup_key for e in entries
                                            if e.agent_id == "agy" and e.dedup_key in agy_disputes)
                        self._replace_observations(conn, key, entries, affected)
                        conn.execute("INSERT INTO parsed_files VALUES (?, ?, '[]') ON CONFLICT(path) DO UPDATE SET signature=excluded.signature, entries=excluded.entries", (key, tagged))
                    parse_errors.extend((key, -1, error) for error in source_errors[error_count:])
                    del source_errors[error_count:]
                round_errors = []
                changed_work = set()
                for key in sorted(affected):
                    row = conn.execute("SELECT entry FROM usage_events WHERE dedup_key=?", (key,)).fetchone()
                    existing = _decode(json.loads(row[0])) if row else None
                    observations = [(path, position, _decode(json.loads(payload))) for path, position, payload in
                                    conn.execute("SELECT s.path, o.position, o.entry FROM file_observations_v2 o JOIN source_files_v2 s ON s.file_id=o.file_id WHERE o.dedup_key=?", (key,))]
                    observations.sort(key=lambda item: (Path(item[0]), item[1]))
                    if native_scan is not None:
                        for _, _, entry in observations:
                            if entry.agent_id == "kimi":
                                native_scan.observe_step(existing, entry)
                    merged, errors = self._replay(existing, observations)
                    if native_scan is not None and native_scan.work_accounts:
                        for entry in (existing, merged):
                            if entry and (entry.agent_id, entry.session_id) in native_scan.work_accounts:
                                changed_work.add((entry.agent_id, entry.session_id))
                    round_errors.extend(errors)
                    if merged != existing:
                        conn.execute("INSERT INTO usage_events VALUES (?, ?) ON CONFLICT(dedup_key) DO UPDATE SET entry=excluded.entry", (key, json.dumps(_encode(merged))))
                    conn.execute("DELETE FROM archive_pending_merge WHERE dedup_key=?", (key,))
                    # Replay need not be idempotent (e.g. equal token vectors
                    # with differing context). Cache only the stable next pass.
                    next_merged, next_errors = self._replay(merged, observations)
                    if next_merged != merged:
                        conn.execute("INSERT OR IGNORE INTO archive_pending_merge VALUES (?)", (key,))
                    conn.execute("DELETE FROM archive_observation_errors WHERE dedup_key=?", (key,))
                    conn.executemany("INSERT INTO archive_observation_errors VALUES (?, ?, ?, ?)",
                                     [(key, path, position, json.dumps(error)) for path, position, error in next_errors])
                round_errors.extend((path, position, json.loads(error)) for key, path, position, error in
                                    conn.execute("SELECT dedup_key, path, position, error FROM archive_observation_errors") if key not in affected)
                source_errors.extend(error for _, _, error in sorted(parse_errors + round_errors, key=lambda item: (Path(item[0]), item[1])))
                previous = self._read_sessions(conn)
                if native_scan is None:
                    self.session_metadata = merge_metadata(previous, session_metadata)
                else:
                    if native_scan.work_accounts:
                        self._check_work_coverage(conn, native_scan, previous, changed_work, source_errors)
                    self.session_metadata = native_scan.merge_sessions(
                        previous, session_metadata, self._read_session_profiles(conn), source_errors)
                if session_metadata_transform is not None:
                    self.session_metadata = session_metadata_transform(self.session_metadata)
                from parsers.native_usage import mask_uncertain_accounts
                self.session_metadata = mask_uncertain_accounts(self.session_metadata, source_errors)
                conn.executemany("INSERT INTO usage_sessions VALUES (?, ?, ?) ON CONFLICT(agent_id, session_id) DO UPDATE SET metadata=excluded.metadata WHERE metadata != excluded.metadata",
                                 [(row["agent_id"], row["session_id"], json.dumps(row, sort_keys=True)) for row in self.session_metadata])
                if native_scan is not None:
                    bindings = list(native_scan.new_bindings(self.session_metadata, previous))
                    self._retain_session_profiles(conn, bindings)
                hidden = set()
                if native_scan is not None and native_scan.empty_grok:
                    def has_work(project):
                        return conn.execute("SELECT 1 FROM usage_project_counts WHERE project=json_quote(?) "
                                            "AND event_count>0", (project,)).fetchone()
                    hidden = native_scan.inactive_grok_probes(self.session_metadata, has_work)
                self.filter_probes(hidden)
                _set_excluded_probes(conn, hidden)
                result = (prepare(conn), authority) if prepare is not None else self._read(conn)
                if prepare is not None and hasattr(result[0], "scan_complete"):
                    if copy_context is not None:
                        from . import fork_usage
                        fork_usage.prepare(conn, result[0], self.session_metadata, copy_context)
                    _bind_collected_projection(conn, result[0], current)
                    if copy_context is not None:
                        fork_usage.bind(conn, result[0])
            if native_scan is not None and native_scan.work_receipts:
                from agent_monitor.accounts import kimi_work
                kimi_work.committed(native_scan.work_receipts[key] for agent, sid, _ in bindings
                                    if (key := (agent, sid)) in native_scan.work_receipts)
            return result
