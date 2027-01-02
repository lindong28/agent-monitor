"""Passive source discovery and metadata for independently installed native clients."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import shutil
import tempfile
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from parsers import agy, grok, kimi, native_usage as native


PARSERS = {"grok": grok, "kimi": kimi, "agy": agy}


def reader_signatures(base, scan):
    """Invalidate only affected clients when one native parser changes."""
    clients = {source.agent_id for source in scan.files.values()}
    if not clients:
        return {}
    common = hashlib.sha256(base.encode())
    for path in (__file__, native.__file__):
        common.update(Path(path).read_bytes())
    signatures = {}
    for agent in clients:
        reader = common.copy()
        reader.update(Path(PARSERS[agent].__file__).read_bytes())
        signatures[agent] = reader.hexdigest()
    return signatures


def usage_sources(source_errors=None):
    # Registry owns homes/account identity; parsers never inspect authentication.
    from agent_monitor.client_registry import usage_sources as registered
    return registered(source_errors=source_errors)


def _walk(root, names, errors):
    try:
        if not root.exists():
            return []
        if not root.is_dir():
            native.error(errors, root, "native session root is not a directory", stage="scan")
            return []
        result = []
        def failed(exc):
            if exc.errno != errno.ENOENT:
                native.error(errors, root, "cannot enumerate native sessions: " + type(exc).__name__, stage="scan")
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=failed):
            dirs[:] = sorted(dirs)
            for name in sorted(set(files) & names):
                path = Path(directory) / name
                if not path.is_symlink():
                    result.append(path)
        return result
    except OSError as exc:
        native.error(errors, root, "cannot enumerate native sessions: " + type(exc).__name__, stage="scan")
        return []


def _account(source):
    value = getattr(source, "account", None)
    if not isinstance(value, dict):
        return None
    result = {key: value[key] for key in ("name", "account_id", "email") if native.text(value.get(key))}
    return result if "name" in result and "account_id" in result else None


def _file_signature(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except FileNotFoundError:
        return None


@dataclass
class NativeFile:
    agent_id: str
    session_id: str
    project: str = "unknown"
    summaries: dict = field(default_factory=dict)
    work_version: tuple | None = None

    def signature(self):
        ancestry, node, seen = [], self.session_id, set()
        while node in self.summaries and node not in seen:
            seen.add(node)
            row = self.summaries[node]
            ancestry.append((node, row.get("parent_session_id"), row.get("forked_at"),
                             row.get("available"), row.get("project")))
            node = row.get("parent_session_id")
        return (self.agent_id, self.session_id, self.project, ancestry, self.work_version)


def _key(row):
    return row["agent_id"], row["session_id"]


def _work_scope(key, account):
    # A private veto only, never sufficient evidence to assign any account.
    identity = ["native-work", *key, account["account_id"], account.get("email")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


@dataclass
class NativeScan:
    files: dict = field(default_factory=dict)
    sessions: list = field(default_factory=list)
    grok_summaries: dict = field(default_factory=dict)
    profiles: dict = field(default_factory=dict)
    direct: dict = field(default_factory=dict)
    incomplete: set = field(default_factory=set)
    changed_steps: dict = field(default_factory=dict)
    new_work: dict = field(default_factory=dict)
    work_receipts: dict = field(default_factory=dict)
    work_accounts: dict = field(default_factory=dict)
    work_events: dict = field(default_factory=dict)
    empty_grok: set = field(default_factory=set)

    def inactive_grok_probes(self, sessions, has_work):
        """Only suppress a previously archived root with matching live evidence."""
        if not self.empty_grok or "grok" in self.incomplete:
            return set()
        protected = {sid for sid in (row.get("parent_session_id") for row in sessions
                                     if row["agent_id"] == "grok") if sid}
        protected.update(row["session_id"] for row in self.sessions if row["agent_id"] == "grok")
        return {row["session_id"] for row in sessions if row["agent_id"] == "grok"
                and (row["session_id"], row["project"]) in self.empty_grok
                and row["session_id"] not in protected and row["relation"] == "root"
                and not row.get("title") and not row.get("account") and not has_work(row["project"])}

    def observe_step(self, previous, entry):
        """A missing project index can change the label without changing usage."""
        if previous is not None and (previous == entry or replace(previous, project=entry.project) == entry):
            return
        key = ("kimi", entry.session_id)
        self.changed_steps[key] = min(entry.timestamp, self.changed_steps.get(key, entry.timestamp))

    def preview_changes(self, retained, entries):
        if self.work_accounts:
            self.check_coverage(retained)
            self.check_coverage(entries)
        if not any(source.historical_account for source in self.profiles.values()):
            return
        saved = {e.dedup_key: e for e in retained if e.agent_id == "kimi"}
        for entry in entries:
            if entry.agent_id == "kimi":
                self.observe_step(saved.get(entry.dedup_key), entry)

    def register_work(self, source, path, row):
        if (getattr(source, "profile_id", None) != "native" or getattr(source, "account", None) is not None
                or row["relation"] != "root" or not row["project"]):
            return
        # The ordinary mtime/size cache alone cannot vouch for an exact file
        # after a same-sized replacement. Bind successful parses to this inode.
        try:
            self.files[path].work_version = _file_signature(path)
        except OSError:
            return  # The ordinary reader will report access failures per file.
        self.new_work[_key(row)] = (path, row["project"])

    def observe_work(self, path, errors, entries=None):
        """A clean parse or its exact cache hit can support a later receipt."""
        context = self.files.get(path)
        if not context or not context.work_version or context.agent_id in self.incomplete:
            return
        key = context.agent_id, context.session_id
        if key not in self.new_work:
            return
        from agent_monitor.accounts import native_work

        try:
            account = native_work.receipt(*key, path, context.project)
            if not account:
                return
        except (OSError, ValueError) as exc:
            native.error(errors, path, "cannot check work receipt: " + type(exc).__name__,
                         stage="account_attribution", agent_id=context.agent_id)
            return
        self.work_accounts[key] = account
        if entries is not None:
            self.record_work_events(key, entries)

    def record_work_events(self, key, entries):
        events = {entry.dedup_key: entry for entry in entries}
        if not events or any((e.agent_id, e.session_id) != key or e.usage_quality != "observed"
                             or e.project != self.new_work[key][1] for e in events.values()):
            self.work_accounts.pop(key, None)
            return
        self.work_events[key] = events

    def check_coverage(self, entries):
        """Never lend a session's one account to an extra or disputed event."""
        for entry in entries:
            key = entry.agent_id, entry.session_id
            if key not in self.work_accounts:
                continue
            current = self.work_events[key].get(entry.dedup_key)
            errors = []
            # A terminal agy response can settle an earlier running observation.
            if not current or native.merge_observation(entry, current, errors) != current or errors:
                del self.work_accounts[key]

    def _work_owners(self, previous, observed, retained, errors):
        old = {_key(row): row for row in previous if _key(row) in self.work_accounts}
        disputed = {e.get("path") for e in errors or ()}
        approved = {}
        for row in observed:
            key = _key(row)
            account = self.work_accounts.get(key)
            if not account or not disputed.isdisjoint(self.work_events.get(key, {})):
                continue
            path, _ = self.new_work[key]
            scope = _work_scope(key, account)
            if str(path) in disputed or (key in retained and retained[key] != scope):
                continue
            prior = old.get(key)
            if prior:
                # An agy transcript can precede its database row. Never relax
                # an explicit project, parent, creation time or account.
                unindexed = key[0] == "agy" and prior["relation"] == "unknown" and prior["project"] is None
                if ((prior.get("account") and _work_scope(key, prior["account"]) != scope)
                        or not (prior["relation"] == "root" or unindexed)
                        or prior["project"] not in (None, row["project"])
                        or (prior["created_at"] and prior["created_at"] != row["created_at"])):
                    continue
            try:
                if _file_signature(path) != self.files[path].work_version:
                    continue
            except OSError as exc:
                native.error(errors, path, "cannot confirm work version: " + type(exc).__name__,
                             stage="account_attribution", agent_id=key[0])
                continue
            approved[key] = account
        # merge_metadata intentionally treats an existing unknown as sticky.
        # Only the exact, fully covered work can fill that earlier blank.
        def attach(rows):
            return [dict(row, account=approved[_key(row)]) if _key(row) in approved else row for row in rows]

        return attach(previous), attach(observed)

    def _kimi_continuity(self, previous, observed, retained, errors):
        """A later verification cannot backfill work from an unverified interval."""
        from agent_monitor.accounts import kimi_binding

        verified = {}
        for scope, source in self.profiles.items():
            if not source.historical_account:
                continue
            since = native.time(source.verified_since)
            if not since or not source.account or source.verified_context != kimi_binding.context(source.home):
                since = None
                native.error(errors, source.home, "Kimi profile verification required",
                             stage="account_attribution", agent_id="kimi", category="binding")
            verified[scope] = since
        if not verified:
            return observed
        from agent_monitor.accounts import kimi_work

        known = {_key(row) for row in previous if row["agent_id"] == "kimi"}
        prior = {_key(row): row["account"] for row in previous if row["agent_id"] == "kimi" and row.get("account")}

        def resolve(row):
            key = _key(row)
            scope = self.direct.get(key)
            if key[0] != "kimi":
                return row
            if key in self.direct and not scope:
                # Two copies with the same public name are still ambiguous.
                return dict(row, account=None)
            if scope not in verified:
                return row
            source = self.profiles[scope]
            old = prior.get(key)
            since = verified[scope]
            changed = self.changed_steps.get(key)
            if (since and key in self.new_work and row["relation"] == "root"
                    and "kimi" not in self.incomplete):
                wire, project = self.new_work[key]
                proof = kimi_work.receipt(source, key[1], wire, project)
                if proof:
                    self.work_receipts[key] = proof
                    # A collector may have seen the same verified session
                    # while the CLI still ran. A missing or disputed previous
                    # owner can never inherit this proof.
                    unseen = key not in known and key not in retained
                    ongoing = retained.get(key) == scope and source.same_history(old)
                    if changed and (unseen or ongoing):
                        return row
            if changed and (not since or changed < since):
                # One account is displayed per session. Mixed ownership cannot
                # safely give the previous user credit for newly observed work.
                return dict(row, account=None)
            if not since:
                if (retained.get(key) == scope and source.same_history(old)
                        and row["relation"] != "conflict"):
                    return dict(row, account=old)
                return dict(row, account=None)
            if not old or retained.get(key) != scope:
                created = native.time(row.get("created_at"))
                if (created and created < since) or (not created and not changed):
                    return dict(row, account=None)
            return row

        return [resolve(row) for row in observed]

    def record_source(self, source, start, errors):
        if any(error.get("stage") != "usage_coverage" for error in errors):
            self.incomplete.add(source.agent_id)
        scope = getattr(source, "rename_scope", None)
        if scope:
            self.profiles[scope] = source
        for row in self.sessions[start:]:
            key = _key(row)
            if key[0] in ("grok", "agy") and key in self.direct:
                self.new_work.pop(key, None)
            # An ambiguous live observation also vetoes reuse of an old binding.
            unique = key not in self.direct and scope and row.get("account") == source.account
            self.direct[key] = scope if unique else None

    def new_bindings(self, sessions, previous=()):
        """Retain an earlier owner across masking, never mint one from a conflict."""
        if not self.direct:
            return
        owners = {_key(row): row["account"] for row in previous if row.get("account")
                  and row["agent_id"] in ("grok", "agy") and _key(row) in self.direct}
        if owners:
            for row in sessions:
                key = _key(row)
                if key in owners and not row.get("account"):
                    yield (*key, _work_scope(key, owners[key]))
        if not self.profiles:
            return
        for row in sessions:
            key = _key(row)
            scope = self.direct.get(key)
            if not scope or key[0] in self.incomplete or row["relation"] == "conflict":
                continue
            source = self.profiles[scope]
            account = row.get("account")
            if account and (account == source.account or source.renamed_account(account)):
                yield (*key, scope)

    def merge_sessions(self, previous, observed, retained, errors=None):
        """Keep an attributed conversation together, including archived children."""
        from agent_monitor.contracts.session import SessionIndex, merge_metadata

        if self.work_accounts:
            previous, observed = self._work_owners(previous, observed, retained, errors)
        if not self.profiles:
            return merge_metadata(previous, observed)
        observed = self._kimi_continuity(previous, observed, retained, errors)
        # Profile and full identity must agree even when the public account
        # fields of two organizations happen to look identical.
        conflicts = {key for key, scope in self.direct.items()
                     if scope and key in retained and retained[key] != scope}
        if conflicts:
            observed = [dict(row, account=None) if _key(row) in conflicts else row for row in observed]
        changing = {source.agent_id for source in self.profiles.values() if source.rename_fingerprints}
        if not changing:
            return merge_metadata(previous, observed)

        candidates = {}
        native_rows = [row for row in previous if row["agent_id"] in changing]
        for row in native_rows:
            key = _key(row)
            scope = self.direct.get(key, retained.get(key))
            source = self.profiles.get(scope)
            if (source and key not in conflicts and row.get("account") != source.account
                    and source.renamed_account(row.get("account"))):
                candidates[key] = scope
        if not candidates:
            return merge_metadata(previous, observed)

        index = SessionIndex(native_rows)
        # Resolve the groups once. A parent never lends its evidence to a child.
        groups = {}
        for key in index.metadata:
            groups.setdefault(index.root(key), set()).add(candidates.get(key))
        approved = {key for key, scope in candidates.items()
                    if key[0] not in self.incomplete and groups[index.root(key)] == {scope}}
        previous = [dict(row, account=self.profiles[candidates[_key(row)]].account)
                    if _key(row) in approved else row for row in previous]

        held = {key: (scope, index.metadata[key]["account"]) for key, scope in candidates.items()
                if key not in approved}
        if not held:
            return merge_metadata(previous, observed)
        # A resumed conversation can acquire new descendants while an older
        # member is offline. Use the historical label only on a directly
        # observed continuation in the exact same profile and identity.
        children = {}
        for row in observed:
            key = _key(row)
            if (key not in index.metadata and self.direct.get(key) and key not in conflicts
                    and row["relation"] == "child"):
                children.setdefault((key[0], row["parent_session_id"]), []).append(key)
        parents = list(held)
        while parents:
            parent = parents.pop()
            scope, old = held[parent]
            for key in children.get(parent, ()):
                if self.direct[key] == scope:
                    held[key] = (scope, old)
                    parents.append(key)

        def defer(row):
            pending = held.get(_key(row))
            if pending and row.get("account") == self.profiles[pending[0]].account:
                return dict(row, account=pending[1])
            return row

        return merge_metadata(previous, map(defer, observed))

    def parse(self, path, errors):
        context = self.files[path]
        options = dict(session_id=context.session_id, project=context.project, source_errors=errors)
        if context.agent_id == "grok":
            options["summaries"] = context.summaries
        before = len(errors or ())
        entries = PARSERS[context.agent_id].parse_file(path, **options)
        if context.work_version and errors is not None and len(errors) == before:
            self.observe_work(path, errors, entries)
        return entries


def _grok(source, scan, errors):
    from agent_monitor.accounts.grok_client import account_probe

    paths = _walk(Path(source.home) / "sessions", {"summary.json", "usage.json"}, errors)
    folders = {}
    summaries = scan.grok_summaries
    for path in paths:
        folders.setdefault(path.parent, {})[path.name] = path
    for folder, files in folders.items():
        summary_path = files.get("summary.json")
        document = native.json_object(summary_path, errors) if summary_path else None
        document = document or {}
        info = document.get("info") if isinstance(document.get("info"), dict) else {}
        session_id = native.text(info.get("id")) or folder.name
        parent = native.text(document.get("parent_session_id"))
        project = native.text(info.get("cwd")) or native.text(document.get("git_root_dir"))
        # Early Grok account probes created empty sessions. Preserve work,
        # including a fork or a turn with no meter file yet.
        turns = document.get("turn_count", 0)
        if ("usage.json" not in files and account_probe(project)
                and document.get("parent_session_id") is None and document.get("forked_at") is None
                and document.get("session_kind") != "subagent" and type(turns) is int and turns == 0
                and not document.get("generated_title") and native.text(info.get("id")) == folder.name):
            scan.empty_grok.add((session_id, project))
            continue
        available = bool(native.text(info.get("id")))
        if document.get("parent_session_id") is not None and parent is None:
            native.error(errors, folder, "invalid Grok parent metadata", stage="session_metadata")
            available = False
        summary = {"parent_session_id": parent, "forked_at": document.get("forked_at"),
                   "available": available, "project": project}
        if session_id in summaries and summaries[session_id] != summary:
            native.error(errors, folder, "conflicting Grok ancestry metadata", stage="session_metadata")
            summary = {"parent_session_id": session_id, "forked_at": None, "available": False}
        summaries[session_id] = summary
        scan.sessions.append(native.metadata("grok", session_id, parent=parent, project=project,
                             created_at=document.get("created_at"), title=document.get("generated_title"),
                             relation="root" if available and not parent and document.get("session_kind") != "subagent" else "unknown",
                             account=_account(source)))
        if "usage.json" in files:
            scan.files[files["usage.json"]] = NativeFile("grok", session_id, project or "unknown", summaries)
            if document.get("forked_at") is None:
                scan.register_work(source, files["usage.json"], scan.sessions[-1])
        else:
            native.error(errors, folder, "Grok session has no persisted usage", stage="usage_coverage")


def _kimi(source, scan, errors):
    home = Path(source.home)
    sessions_root = home / "sessions"
    indexed = {}
    index = home / "session_index.jsonl"
    if index.exists():
        for row in native.json_lines(index, errors):
            session_id, raw_dir = native.text(row.get("sessionId")), native.text(row.get("sessionDir"))
            if not session_id or not raw_dir:
                native.error(errors, index, "invalid Kimi session index identity", stage="session_metadata")
                continue
            directory = Path(raw_dir)
            if not directory.is_absolute():
                directory = home / directory
            if not directory.resolve().is_relative_to(sessions_root.resolve()):
                native.error(errors, index, "Kimi session index points outside its registered session root", stage="session_metadata")
                continue
            indexed[directory] = (session_id, native.text(row.get("workDir")))
    covered = set()
    for path in _walk(sessions_root, {"wire.jsonl"}, errors):
        # Only the documented agents/<id>/wire.jsonl layout is an accounting source.
        if path.parent.parent.name != "agents":
            continue
        folder = path.parent.parent.parent
        session_id, project = indexed.get(folder, (folder.name, None))
        covered.add(folder)
        agent = path.parent.name
        child_id = session_id if agent == "main" else session_id + ":" + agent
        created = None
        try:
            with path.open("rb") as stream:
                row = json.loads(next(stream, b"{}").decode("utf-8"))
            if isinstance(row, dict) and row.get("type") == "metadata":
                parsed = native.time(row.get("created_at"), milliseconds=True)
                created = parsed.isoformat() if parsed else None
        except (OSError, ValueError, UnicodeError) as exc:
            native.error(errors, path, "cannot read Kimi session header: " + type(exc).__name__, stage="session_metadata")
        scan.sessions.append(native.metadata("kimi", child_id, project=project, created_at=created,
                             parent=session_id if agent != "main" else None,
                             relation="root", account=_account(source)))
        scan.files[path] = NativeFile("kimi", child_id, project or "unknown")
        if agent == "main" and project and getattr(source, "verified_owner", None):
            scan.new_work["kimi", child_id] = (path, project)
    for folder, (session_id, project) in indexed.items():
        if folder not in covered:
            scan.sessions.append(native.metadata("kimi", session_id, project=project, relation="root", account=_account(source)))
            native.error(errors, folder, "Kimi indexed session has no readable wire history", stage="usage_coverage")


def _workspace(value):
    if not isinstance(value, str):
        return None
    try:
        values = json.loads(value)
    except ValueError:
        return None
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        return None
    uri = urlsplit(values[0])
    if uri.scheme == "file" and uri.netloc in ("", "localhost"):
        return unquote(uri.path)
    if not uri.scheme and Path(values[0]).is_absolute():
        return values[0]
    return None


@contextmanager
def _metadata_connection(path):
    # Match the existing Codex reader: opening a live WAL database read-only can
    # still create/update its SHM sidecar. A checked private DB+WAL copy avoids it.
    wal = Path(str(path) + "-wal")
    with tempfile.TemporaryDirectory(prefix="agent-monitor-native-metadata-") as tmp:
        for attempt in range(3):
            target = Path(tmp) / str(attempt)
            target.mkdir()
            snapshot = target / path.name
            before = (_file_signature(path), _file_signature(wal))
            try:
                shutil.copyfile(path, snapshot)
                if before[1] is not None:
                    shutil.copyfile(wal, Path(str(snapshot) + "-wal"))
            except FileNotFoundError:
                continue
            if before != (_file_signature(path), _file_signature(wal)):
                continue
            with closing(sqlite3.connect(snapshot)) as conn:
                yield conn
            return
    raise sqlite3.OperationalError("native metadata changed while taking a read-only snapshot")


def _agy(source, scan, errors, metadata_cache=None):
    home = Path(source.home)
    db = home / "conversation_summaries.db"
    indexed = {}
    signature = (_file_signature(db), _file_signature(Path(str(db) + "-wal")))
    cached = (metadata_cache or {}).get(str(db))
    if cached and cached[0] == signature:
        indexed = {key: dict(row, account=_account(source)) for key, row in cached[1].items()}
    elif signature[0] is not None:
        before_errors = len(errors)
        try:
            # Only metadata columns: never preview, raw_summary, FTS or brain binaries.
            with _metadata_connection(db) as conn:
                columns = {r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)")}
                required = {"conversation_id", "workspace_uris"}
                if not required <= columns:
                    raise ValueError("unsupported conversation metadata schema")
                optional = ("title", "parent_conversation_id", "spawner_conversation_id")
                selected = [name if name in columns else "NULL" for name in optional]
                query = "SELECT conversation_id, workspace_uris, " + ", ".join(selected) + " FROM conversation_summaries"
                for session_id, workspace, title, parent, spawner in conn.execute(query):
                    if not native.text(session_id):
                        native.error(errors, db, "invalid agy conversation identity", stage="session_metadata")
                        continue
                    parents = {p for p in (native.text(parent), native.text(spawner)) if p}
                    relation = "conflict" if len(parents) > 1 else "root"
                    parent_id = next(iter(parents)) if len(parents) == 1 else None
                    row = native.metadata("agy", session_id, project=_workspace(workspace), title=title,
                                          parent=parent_id, relation=relation, account=_account(source))
                    if session_id in indexed:
                        native.error(errors, db, "duplicate agy conversation identity", stage="session_metadata")
                    indexed[session_id] = row
        except (sqlite3.Error, OSError, ValueError) as exc:
            native.error(errors, db, "cannot read agy conversation metadata: " + type(exc).__name__, stage="session_metadata")
        if (metadata_cache is not None and len(errors) == before_errors
                and signature == (_file_signature(db), _file_signature(Path(str(db) + "-wal")))):
            metadata_cache[str(db)] = (signature, {key: dict(row) for key, row in indexed.items()})
    elif metadata_cache is not None:
        metadata_cache.pop(str(db), None)
    covered = set()
    for path in _walk(home / "brain", {"transcript.jsonl"}, errors):
        if path.parent.name != "logs" or path.parent.parent.name != ".system_generated":
            continue
        session_id = path.parent.parent.parent.name
        row = indexed.get(session_id) or native.metadata("agy", session_id, account=_account(source))
        try:
            with path.open("rb") as stream:
                first = json.loads(next(stream, b"{}").decode("utf-8"))
            if isinstance(first, dict) and first.get("step_index") == 0:
                row["created_at"] = native.timestamp(first.get("created_at"))
        except (OSError, ValueError, UnicodeError) as exc:
            native.error(errors, path, "cannot read agy session header: " + type(exc).__name__, stage="session_metadata")
        scan.sessions.append(row)
        covered.add(session_id)
        scan.files[path] = NativeFile("agy", session_id, row["project"] or "unknown")
        scan.register_work(source, path, row)
    for session_id, row in indexed.items():
        if session_id not in covered:
            scan.sessions.append(row)
            native.error(errors, db, "agy conversation has no text usage source", stage="usage_coverage")


def discover(source_errors=None, *, metadata_cache=None):
    scan = NativeScan()
    errors = source_errors if source_errors is not None else []
    sources = {}
    inventory_start = len(errors)
    for source in usage_sources(source_errors=errors):
        if source.agent_id not in PARSERS:
            continue
        identity = (source.agent_id, Path(source.home).resolve())
        old = sources.get(identity)
        if old is not None and (_account(old) != _account(source)
                                or getattr(old, "rename_scope", None) != getattr(source, "rename_scope", None)):
            native.error(errors, source.home, "native source has conflicting account owners",
                         stage="account_attribution", agent_id=source.agent_id)
            source = SimpleNamespace(agent_id=source.agent_id, home=source.home, account=None)
        sources[identity] = source
    for error in errors[inventory_start:]:
        agent = error.get("agent_id")
        if agent in PARSERS:
            scan.incomplete.add(agent)
        else:
            scan.incomplete.update(PARSERS)
    for source in sources.values():
        start = len(scan.sessions)
        error_start = len(errors)
        try:
            if source.agent_id == "agy":
                _agy(source, scan, errors, metadata_cache=metadata_cache)
            else:
                {"grok": _grok, "kimi": _kimi}[source.agent_id](source, scan, errors)
        except (OSError, ValueError) as exc:
            native.error(errors, source.home, "cannot discover native source: " + type(exc).__name__, stage="scan")
        scan.record_source(source, start, errors[error_start:])
    return scan
