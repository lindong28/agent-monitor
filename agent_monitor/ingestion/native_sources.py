"""Passive source discovery and metadata for independently installed native clients."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import errno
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
    import hashlib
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

    def signature(self):
        ancestry, node, seen = [], self.session_id, set()
        while node in self.summaries and node not in seen:
            seen.add(node)
            row = self.summaries[node]
            ancestry.append((node, row.get("parent_session_id"), row.get("forked_at"),
                             row.get("available"), row.get("project")))
            node = row.get("parent_session_id")
        return (self.agent_id, self.session_id, self.project, ancestry)


@dataclass
class NativeScan:
    files: dict = field(default_factory=dict)
    sessions: list = field(default_factory=list)
    grok_summaries: dict = field(default_factory=dict)

    def parse(self, path, errors):
        context = self.files[path]
        options = dict(session_id=context.session_id, project=context.project, source_errors=errors)
        if context.agent_id == "grok":
            options["summaries"] = context.summaries
        return PARSERS[context.agent_id].parse_file(path, **options)


def _grok(source, scan, errors):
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
            with path.open(encoding="utf-8") as stream:
                row = json.loads(next(stream, "{}"))
            if isinstance(row, dict) and row.get("type") == "metadata":
                parsed = native.time(row.get("created_at"), milliseconds=True)
                created = parsed.isoformat() if parsed else None
        except (OSError, ValueError, UnicodeError) as exc:
            native.error(errors, path, "cannot read Kimi session header: " + type(exc).__name__, stage="session_metadata")
        scan.sessions.append(native.metadata("kimi", child_id, project=project, created_at=created,
                             parent=session_id if agent != "main" else None,
                             relation="root", account=_account(source)))
        scan.files[path] = NativeFile("kimi", child_id, project or "unknown")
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
            with path.open(encoding="utf-8") as stream:
                first = json.loads(next(stream, "{}"))
            if isinstance(first, dict) and first.get("step_index") == 0:
                row["created_at"] = native.timestamp(first.get("created_at"))
        except (OSError, ValueError, UnicodeError) as exc:
            native.error(errors, path, "cannot read agy session header: " + type(exc).__name__, stage="session_metadata")
        scan.sessions.append(row)
        covered.add(session_id)
        scan.files[path] = NativeFile("agy", session_id, row["project"] or "unknown")
    for session_id, row in indexed.items():
        if session_id not in covered:
            scan.sessions.append(row)
            native.error(errors, db, "agy conversation has no text usage source", stage="usage_coverage")


def discover(source_errors=None, *, metadata_cache=None):
    scan = NativeScan()
    errors = source_errors if source_errors is not None else []
    sources = {}
    for source in usage_sources(source_errors=errors):
        if source.agent_id not in PARSERS:
            continue
        identity = (source.agent_id, Path(source.home).resolve())
        old = sources.get(identity)
        if old is not None and _account(old) != _account(source):
            native.error(errors, source.home, "native source has conflicting account owners", stage="account_attribution")
            source = SimpleNamespace(agent_id=source.agent_id, home=source.home, account=None)
        sources[identity] = source
    for source in sources.values():
        try:
            if source.agent_id == "agy":
                _agy(source, scan, errors, metadata_cache=metadata_cache)
            else:
                {"grok": _grok, "kimi": _kimi}[source.agent_id](source, scan, errors)
        except (OSError, ValueError) as exc:
            native.error(errors, source.home, "cannot discover native source: " + type(exc).__name__, stage="scan")
    return scan
