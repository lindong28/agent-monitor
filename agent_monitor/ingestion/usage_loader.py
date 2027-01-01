"""Usage source scanning, retained archive loading and cost enrichment."""
import errno
import hashlib
import json
import logging
import os
import stat
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from agent_monitor.contracts.calendar import BUCKET_TIMEZONE as USAGE_TIMEZONE

from agent_monitor.contracts.usage import LoadedEntries, complete_usage_observation
from parsers import claude, codex, codex_profiles
from agent_monitor.paths import PROJECT_ROOT
from .project_identity import ProjectIdentityBlocked

logger = logging.getLogger(__name__)


class UsageLoader:
    """One loader's cache, backed by its explicitly supplied identity store."""

    def __init__(self, identity_store, *, cache=None):
        self.identity_store = identity_store
        self.cache = cache
        self.source_headers = {}
        self.source_archive_path = None
        self.native_metadata_cache = {}
        self._lock = threading.RLock()

    def load_rollup_entries(self):
        """Collect fresh sources without materializing retained event history."""
        return self.load_all_entries(for_rollup=True)

    def load_all_entries(self, force_reload=False, read_only=False, diagnostic=False, archive_path=None,
                         *, for_rollup=False):
        with self.identity_store.locked():
            with self._lock:
                from agent_monitor.ingestion.usage_archive import UsageArchive

                source_errors = []
                authority = None
                session_metadata = []
                retained_grok_probes = ()
                self.source_headers = {}
                self.source_archive_path = archive_path
                prepared = False
                if not (read_only or diagnostic) and self.cache is not None and not isinstance(self.cache, UsageArchive):
                    # Retain the existing injectable cache interface for callers.
                    if force_reload:
                        self.cache.clear()
                    entries = self.cache.load()
                else:
                    archive = UsageArchive(archive_path or Path(self.identity_store.path).with_name("usage_archive.sqlite3"))
                    self.source_archive_path = archive.path
                    if not (read_only or diagnostic):
                        self.cache = archive
                    prepare = None
                    if not (read_only or diagnostic):
                        from agent_monitor.accounting.pricing_fetcher import get_pricing, PreparedPricing
                        from agent_monitor.accounting.usage_projection import prepare_usage

                        def prepare(conn):
                            models = [json.loads(row[0]) for row in conn.execute(
                                "SELECT model FROM usage_model_counts WHERE event_count > 0")]
                            pricing = PreparedPricing(get_pricing(required_models=models))
                            paths = [json.loads(row[0]) for row in conn.execute(
                                "SELECT project FROM usage_project_counts WHERE event_count > 0")]
                            context = self.enrichment_context(sorted(
                                path for path in paths if self.looks_like_path(path)))
                            return prepare_usage(conn, pricing, context, source_errors,
                                                 materialize=not for_rollup)
                        prepared = True
                    entries, authority = self.load_archived_entries(
                        archive, source_errors, force_reload, read_only or diagnostic, prepare=prepare,
                    )
                    session_metadata = archive.session_metadata
                    retained_grok_probes = archive.retained_grok_probes
                    if prepared:
                        # Archive.collect has committed all current observations.
                        # A recovered identity is consumed by the next normal
                        # projection; this round's immutable result stays intact.
                        for blocker in entries.blocked_sources:
                            if blocker['reason'] == 'unreconciled_remote':
                                self.identity_store.reconsider_legacy_blocker(blocker['source_path'], archive_path=archive.path)
                loaded = entries if prepared else self.enrich_entries(
                    self.deduped(entries, source_errors),
                    read_only=read_only or diagnostic,
                    diagnostic=diagnostic,
                    source_errors=source_errors,
                )
                loaded.history_authoritative_from = authority
                loaded.session_metadata = session_metadata
                loaded.retained_grok_probes = retained_grok_probes
                return loaded

    def parser_fingerprint(self):
        digest = hashlib.sha256()
        # Archive parse signatures track their actual behavior/model owners. This is
        # deliberately distinct from deployment and export source inventories.
        from . import project_identity
        from agent_monitor.contracts import usage
        for path in (Path(__file__), Path(project_identity.__file__), Path(usage.__file__),
                     PROJECT_ROOT / "parsers" / "__init__.py", Path(claude.__file__),
                     Path(codex.__file__), Path(codex_profiles.__file__)):
            digest.update(path.read_bytes())
        return digest.hexdigest()

    def load_archived_entries(self, archive, source_errors, force_reload, read_only, prepare=None):
        from .usage_gap_cache import compatible_fingerprint, pending_parent_signature

        # Session links govern attribution, while root discovery determines which
        # files can supply a parent. Unknown discovery failures remain conservative.
        roots_known = not source_errors
        links = codex_profiles.session_links(source_errors=source_errors)
        before_roots = len(source_errors)
        roots = codex_profiles.sources(source_errors)
        roots_known = roots_known and len(source_errors) == before_roots
        scanned_roots = set()
        from .native_sources import discover, reader_signatures
        native_scan = discover(source_errors, metadata_cache=None if force_reload else self.native_metadata_cache)
        paths = self.usage_paths(source_errors=source_errors, codex_roots=roots,
                                scanned_roots=scanned_roots, native_scan=native_scan)

        reader = self.parser_fingerprint()
        fingerprint = compatible_fingerprint(reader)
        native_readers = reader_signatures(reader, native_scan)
        checked_indexes = {}
        contexts = {}
        sessions = list(native_scan.sessions)
        for path, context in native_scan.files.items():
            self.source_headers[str(path)] = (context.project, None)
        deferred_paths = set()
        # Sessions and archived_sessions in one home share their ancestry/model DB.
        homes = {}
        for root, state_db, account in roots:
            home_paths, _, home_roots = homes.setdefault(state_db, ([], account, set()))
            home_roots.add(root)
            home_paths.extend(path for path in paths if path.is_relative_to(root))
        copy_homes = []
        for state_db, (source_paths, account, home_roots) in homes.items():
            error_count = len(source_errors)
            accepted, models, history = self.codex_source_context(source_paths, state_db, source_errors)
            rejected = set(source_paths) - set(accepted)
            deferred_paths.update(rejected)
            paths = [path for path in paths if path not in rejected]
            complete = (roots_known and not rejected and len(source_errors) == error_count
                        and home_roots.issubset(scanned_roots))
            for path in accepted:
                contexts[path] = (models, history, complete)
            metadata = codex.session_metadata(history, models)
            for path in accepted:
                cached = history.headers.get(path)
                if cached:
                    from .project_recovery import display_remote
                    header = cached[1]
                    git = header.get('git')
                    remote = display_remote(git.get('repository_url')) if isinstance(git, dict) else None
                    self.source_headers[str(path)] = (header.get('cwd'), remote)
            copy_homes.append((history, complete))
            for row in metadata:
                row["account"] = None if links.excludes(row["session_id"]) else account
            sessions.extend(metadata)

        def signature_for(path):
            file_stat = path.stat()
            native_file = native_scan.files.get(path)
            metadata = native_file.signature() if native_file else None
            if path in contexts:
                _, history, discovery_complete = contexts[path]
                # Historical usage models come from source records, not the
                # mutable threads.model mapping. Metadata is refreshed above.
                dependencies = history.signature(path)
                if dependencies is None and discovery_complete:
                    dependencies = pending_parent_signature(history, path, checked_indexes)
                if dependencies is None:
                    return None
                metadata = dependencies
            parser = native_readers[native_file.agent_id] if native_file else fingerprint
            return json.dumps((file_stat.st_mtime_ns, file_stat.st_size, parser, metadata))

        def parse(path):
            if path in native_scan.files:
                return native_scan.parse(path, source_errors)
            context = contexts.get(path)
            return self.parse_usage_file(path, source_errors=source_errors,
                                     codex_models=context[0] if context else None,
                                     codex_history=context[1] if context else None)

        if read_only:
            from agent_monitor.ingestion.cache import MtimeCache

            retained, authority = archive.read()
            entries = MtimeCache(lambda: paths, parse).load(source_errors=source_errors)
            native_scan.preview_changes(retained, entries)
            archive.session_metadata = links.apply(native_scan.merge_sessions(
                archive.session_metadata, sessions, archive.session_profiles, source_errors))
            # Closed native observations keep the same first durable fact in
            # diagnostic reads as in normal archive replay, including conflicts.
            from parsers.native_usage import AGENTS, mask_uncertain_accounts
            native_retained = [entry for entry in retained if entry.agent_id in AGENTS]
            other_retained = [entry for entry in retained if entry.agent_id not in AGENTS]
            merged = self.deduped(native_retained + list(entries) + other_retained, source_errors)
            archive.session_metadata = mask_uncertain_accounts(archive.session_metadata, source_errors)
            if native_scan.empty_grok:
                projects = {entry.project for entry in merged}
                hidden = native_scan.inactive_grok_probes(archive.session_metadata, projects.__contains__)
                archive.filter_probes(hidden)
            return merged, authority
        from .fork_usage import source_context
        return archive.collect(paths, parse, signature_for, source_errors, USAGE_TIMEZONE,
                               copy_context=source_context(copy_homes, links),
                               force_reload=force_reload, session_metadata=sessions,
                               native_scan=native_scan,
                               session_metadata_transform=links.apply, prepare=prepare, deferred_paths=deferred_paths)

    def codex_source_context(self, paths, state_db, source_errors):
        models = {}
        if paths:
            before_errors = len(source_errors)
            models = codex._load_thread_models(
                state_db, immutable=True, source_errors=source_errors,
            )
            if len(source_errors) != before_errors:
                # Retry metadata next round. A discovered rollout in a temporarily
                # unreadable profile has not been removed from the filesystem.
                paths = []

        return paths, models, codex.HistoryResolver(paths)

    def deduped(self, entries, source_errors=None):
        unique = {}
        for entry in entries:
            key = entry.dedup_key
            if key not in unique:
                unique[key] = entry
            elif entry.agent_id == "claude-code":
                unique[key] = complete_usage_observation(unique[key], entry, source_errors)
            elif entry.agent_id in ("grok", "kimi", "agy"):
                from parsers.native_usage import merge_observation
                unique[key] = merge_observation(unique[key], entry, source_errors)
        return list(unique.values())

    def enrich_entries(self, entries, read_only=False, diagnostic=False, source_errors=()):
        try:
            from agent_monitor.accounting.pricing_fetcher import with_calculated_cost; from agent_monitor.accounting.pricing_fetcher import get_pricing; from agent_monitor.accounting.pricing_fetcher import PreparedPricing
        except ImportError:
            return LoadedEntries(
                sorted(entries, key=lambda entry: entry.timestamp),
                source_errors=source_errors,
                scan_complete=not source_errors,
            )

        if read_only:
            table = get_pricing(persist=False)
        else:
            table = get_pricing(required_models={entry.model for entry in entries})
        pricing = PreparedPricing(table)
        project_paths = sorted({entry.project for entry in entries if self.looks_like_path(entry.project)})
        context = self.enrichment_context(project_paths, read_only=read_only, diagnostic=diagnostic)
        enriched = []
        unattributed = []
        for entry in entries:
            priced_entry = with_calculated_cost(entry, pricing=pricing)
            if entry.project in context["blocked_paths"]:
                unattributed.append(priced_entry)
                continue
            project = context["projects"].get(entry.project, entry.project)
            enriched.append(replace(priced_entry, project=project))
        enriched.sort(key=lambda entry: entry.timestamp)
        unattributed.sort(key=lambda entry: entry.timestamp)
        return LoadedEntries(enriched, unattributed_entries=unattributed,
                             source_errors=source_errors, scan_complete=not source_errors,
                             **context["metadata"])

    def enrichment_context(self, project_paths, read_only=False, diagnostic=False):
        """Resolve dependencies once, independently of retained event count."""
        from .project_recovery import source_project_evidence
        evidence = {}

        def source_evidence(path):
            if path not in evidence:
                evidence[path] = source_project_evidence(self.identity_store, path, self.source_headers,
                                                         archive_path=self.source_archive_path)
            return evidence[path]

        projects = {}
        pending = []
        blocked = {}
        persisted_blockers = self.identity_store.list_blockers(
            status="active",
            immutable=diagnostic,
        )
        persisted_by_path = {
            item["source_path"]: item
            for item in persisted_blockers
        }
        identity_cache = {} if read_only else self.identity_store.project_cache
        for path in project_paths:
            try:
                projects[path] = self.identity_store.resolve(
                    path,
                    identity_cache,
                    persist=not read_only,
                    ignore_persisted_blocker=diagnostic,
                    source_evidence=source_evidence,
                )
            except ProjectIdentityBlocked:
                pending.append(path)

        for path in pending:
            try:
                projects[path] = self.identity_store.resolve(
                    path,
                    identity_cache,
                    persist=not read_only,
                    ignore_persisted_blocker=diagnostic,
                    source_evidence=source_evidence,
                )
            except ProjectIdentityBlocked as exc:
                if read_only:
                    blocked[path] = self.unpersisted_blocker_dict(exc)
                else:
                    blocked[path] = self.identity_store.record_blocker(exc)
                logger.warning("Blocking source path %s from this rollup: %s", path, exc)

        blocked_paths = set(blocked) | set(persisted_by_path)
        blockers_by_path = dict(persisted_by_path)
        for path, blocker in blocked.items():
            if diagnostic:
                blockers_by_path[path] = blocker
            else:
                blockers_by_path.setdefault(path, blocker)
        active_blockers = [blockers_by_path[path] for path in sorted(blockers_by_path)]
        current_blockers = [blocked[path] for path in sorted(blocked)]
        authoritative_projects = None
        if persisted_blockers or current_blockers:
            excluded_projects = set()
            # Keep every candidate from both observations, including conflicting
            # candidates for the same path that the display projection coalesces.
            for blocker in persisted_blockers + current_blockers:
                source_path = blocker["source_path"]
                excluded_projects.update(filter(None, (
                    source_path,
                    blocker.get("resolved_candidate"),
                    blocker.get("resolved_project"),
                    blocker.get("pin_candidate"),
                    self.identity_store.stored_identity(source_path, immutable=diagnostic),
                )))
            authoritative_projects = self.identity_store.stored_projects(immutable=diagnostic) - excluded_projects
        return {"projects": projects, "blocked_paths": blocked_paths, "metadata": dict(
            blocked_sources=active_blockers,
            persisted_blockers=persisted_blockers if diagnostic else (),
            current_blockers=current_blockers if diagnostic else (),
            history_authoritative_projects=authoritative_projects,
        )}

    def unpersisted_blocker_dict(self, blocker):
        return {
            "source_path": blocker.source_path,
            "reason": blocker.reason,
            "resolved_candidate": blocker.resolved_project,
            "resolved_project": blocker.resolved_project,
            "pin_candidate": blocker.pin_candidate,
            "first_seen": None,
            "last_seen": None,
            "status": "active",
        }

    def usage_paths(self, source_errors=None, *, codex_roots=None, scanned_roots=None, native_scan=None):
        paths = []
        for base_dir in claude._get_claude_dirs():
            base = Path(base_dir)
            if source_errors is not None:
                paths.extend(self.walk_jsonl_paths(base, source_errors))
            elif base.is_dir():
                paths.extend(base.rglob("*.jsonl"))
        if codex_roots is None:
            codex_roots = codex_profiles.sources(source_errors)
        for codex_sessions, _state_db, _account in codex_roots:
            if source_errors is not None:
                before = len(source_errors)
                paths.extend(self.walk_jsonl_paths(codex_sessions, source_errors))
                if scanned_roots is not None and len(source_errors) == before:
                    scanned_roots.add(codex_sessions)
            elif codex_sessions.is_dir():
                paths.extend(codex_sessions.rglob("*.jsonl"))
        extra = os.environ.get("AGENT_MONITOR_EXTRA_JSONL", "")
        for raw_path in extra.split(","):
            if raw_path.strip():
                paths.append(Path(raw_path.strip()))
        if native_scan is None:
            from .native_sources import discover
            native_scan = discover(source_errors)
        paths.extend(native_scan.files)
        return paths

    def walk_jsonl_paths(self, base, source_errors):
        try:
            mode = os.stat(base).st_mode
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                self.append_source_error(source_errors, base, "scan", exc)
            return []
        if not stat.S_ISDIR(mode):
            self.append_source_error(
                source_errors,
                base,
                "scan",
                NotADirectoryError(errno.ENOTDIR, "session root is not a directory", str(base)),
            )
            return []

        paths = []

        def record_walk_error(exc):
            if exc.errno == errno.ENOENT:
                return
            self.append_source_error(
                source_errors,
                getattr(exc, "filename", None) or base,
                "scan",
                exc,
            )

        try:
            for root, _dirs, filenames in os.walk(
                base,
                onerror=record_walk_error,
                followlinks=False,
            ):
                paths.extend(
                    Path(root) / filename
                    for filename in filenames
                    if filename.endswith(".jsonl")
                )
        except OSError as exc:
            record_walk_error(exc)
        return paths

    def parse_usage_file(self, path, source_errors=None, codex_models=None, codex_history=None):
        path = Path(path)
        if path.name in ("usage.json", "wire.jsonl", "transcript.jsonl"):
            from .native_sources import discover
            native_scan = discover(source_errors)
            if path in native_scan.files:
                return native_scan.parse(path, source_errors)
        if codex_models is not None or self.is_codex_usage_path(path):
            if codex_models is None:
                codex_models = codex._load_thread_models(
                    next(db for root, db, _account in codex_profiles.sources() if path.is_relative_to(root)),
                    immutable=source_errors is not None,
                    source_errors=source_errors,
                )
            return codex.parse_file(
                path,
                models=codex_models,
                source_errors=source_errors,
                history=codex_history,
            )

        fallback_project = "unknown"
        for base_dir in claude._get_claude_dirs():
            base = Path(base_dir)
            try:
                path.relative_to(base)
            except ValueError:
                continue
            fallback_project = claude._extract_project_from_dir(path, base)
            break
        return claude.parse_file(
            path,
            fallback_project=fallback_project,
            source_errors=source_errors,
        )

    def is_codex_usage_path(self, path):
        return any(Path(path).is_relative_to(root) for root, _db, _account in codex_profiles.sources())

    def append_source_error(self, source_errors, path, stage, exc):
        if source_errors is None:
            return
        error = {
            "path": str(path),
            "stage": stage,
            "error": "%s: %s" % (type(exc).__name__, exc),
        }
        if error not in source_errors:
            source_errors.append(error)

    def looks_like_path(self, value):
        return isinstance(value, str) and (value.startswith("/") or value.startswith("~"))
