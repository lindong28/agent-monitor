"""Build a full statistics snapshot from matching, committed local collection data."""

from contextlib import closing, ExitStack
from datetime import datetime, timezone
import json
import sqlite3

from agent_monitor import storage
from agent_monitor.accounting import rollup
from agent_monitor.ingestion.usage_archive import _decode
from agent_monitor.snapshots import statistics_snapshot as statistics


def _open_collection(readers, db_path, max_age, *, optimistic=False, requested_at=None):
    """Pin both SQLite transactions only if their collection receipts agree."""
    with ExitStack() as candidate:
        aggregates = candidate.enter_context(storage.read_connection(db_path))
        if aggregates is None:
            return None
        if optimistic:
            aggregates.execute("PRAGMA busy_timeout=0")
        aggregates.execute("BEGIN")
        if not storage.table_exists(aggregates, "rollup_meta"):
            return None
        values = dict(aggregates.execute(
            "SELECT key, value FROM rollup_meta WHERE key IN ('last_rollup_ts','collected_statistics_v1')"))
        if "collected_statistics_v1" not in values:
            return None
        receipt = json.loads(values["collected_statistics_v1"])
        if receipt["rollup_ts"] != values.get("last_rollup_ts"):
            return None
        observed = datetime.fromisoformat(receipt["observed_at"])
        now = datetime.now(timezone.utc)
        age = (now - observed).total_seconds()
        if max_age is not None and not 0 <= age <= max_age:
            # A long collection can already be overdue when committed. Deliver
            # it once available without moving the observation clock forward.
            completed = datetime.fromisoformat(receipt.get("completed_at", receipt["observed_at"]))
            elapsed = (completed - observed).total_seconds()
            since_completion = (now - completed).total_seconds()
            finished_while_waiting = requested_at is not None and completed >= requested_at
            if not (0 <= since_completion <= max_age and (elapsed >= max_age or finished_while_waiting)):
                return None
        archive = db_path.with_name("usage_archive.sqlite3")
        if not archive.is_file():
            return None
        detail = candidate.enter_context(closing(sqlite3.connect(
            archive.resolve().as_uri() + "?mode=ro", uri=True, timeout=0 if optimistic else 5)))
        detail.execute("BEGIN")
        if not detail.execute("SELECT 1 FROM sqlite_master WHERE name='archive_meta'").fetchone():
            return None
        matching = detail.execute("SELECT 1 FROM archive_meta WHERE key='collected_projection_id_v1' "
                                  "AND value=?", (receipt["projection"],)).fetchone()
        if not matching:
            return None
        readers.enter_context(candidate.pop_all())
        return aggregates, detail, receipt


def write_snapshot(db_path, snapshot_path, max_age):
    """Only missing/stale collections collect sources. Encoding never takes the rollup lock."""
    requested_at = datetime.now(timezone.utc)
    with ExitStack() as readers:
        try:
            saved = _open_collection(readers, db_path, max_age, optimistic=True)
        except sqlite3.OperationalError:
            # A collecting writer can briefly exclude readers. Recheck with it
            # serialized; persistent read errors still propagate from that path.
            saved = None
        if saved is None:
            with rollup.rollup_lock(db_path):
                # A scheduled collector may have finished while we waited for its lock.
                saved = _open_collection(readers, db_path, max_age, requested_at=requested_at)
                if saved is None:
                    rollup.run(db_path=db_path)
                    saved = _open_collection(readers, db_path, None)
                if saved is None:
                    raise ValueError("no matching committed collection after collecting local statistics")
        aggregates, detail, receipt = saved
        with closing(sqlite3.connect(snapshot_path)) as target:
            aggregates.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
        # Sequential scans avoid two index lookups per retained event. Close the
        # live read transactions before JSON decoding, sorting or writing the export.
        overlays = {key: (attributed, overlay) for key, attributed, overlay in detail.execute(
            "SELECT dedup_key, attributed, json_extract(entry, '$.o') FROM prepared_usage")}
        raw = detail.execute("SELECT dedup_key, entry FROM usage_events").fetchall()
        from agent_monitor.ingestion.usage_archive import excluded_probes
        hidden = excluded_probes(detail)
        sessions = [row[0] for row in detail.execute("SELECT metadata FROM usage_sessions")]
        from agent_monitor.ingestion.fork_usage import saved_pairs
        copies = saved_pairs(detail)

    counts = {"observed": 0, "incomplete": 0, "unknown": 0}
    ordered = []
    while raw:
        key, payload = raw.pop()
        attributed, overlay = overlays.pop(key)
        row = json.loads(payload)
        row.update(json.loads(overlay))
        entry = _decode(row)  # Fill default fields from retained older records.
        row = vars(entry).copy()
        row["timestamp"] = statistics._timestamp(entry.timestamp)
        if entry.agent_id == "claude-code":
            counts[entry.usage_quality] += 1
        ordered.append((not attributed, row["timestamp"], key,
                        json.dumps(row, allow_nan=False, sort_keys=True)))
    if overlays:
        raise ValueError("collected statistics contain unmatched prepared entries")
    ordered.sort()
    meta = {key: receipt[key] for key in ("scan_complete", "source_error_count",
                                          "blocked_source_count", "history_authoritative_from")}
    meta.update(version=statistics.VERSION, observed_at=statistics._timestamp(receipt["observed_at"]),
                usage_quality_counts=counts)
    statistics._write_encoded_content(snapshot_path, meta, (item[3] for item in ordered),
                                      map(json.loads, sessions), hidden_probes=hidden,
                                      source_counts=receipt.get("source_error_counts"),
                                      copy_positions=statistics._copy_positions(copies, (item[2] for item in ordered)))
