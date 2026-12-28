"""Antigravity CLI text transcript statistics; no private binary decoding."""
import hashlib
import json
from agent_monitor.contracts.usage import UsageEntry
from . import native_usage as native


def parse_file(path, *, session_id, project="unknown", source_errors=None):
    entries = {}
    missing = False
    for row in native.json_lines(path, source_errors):
        if row.get("type") != "PLANNER_RESPONSE":
            continue
        if row.get("status") != "DONE":
            missing = True
        if not all(key in row for key in ("input_tokens", "cache_read_tokens", "output_tokens")):
            missing = True
            continue
        try:
            at = native.time(row.get("created_at"))
            if at is None:
                raise ValueError("agy response time is unavailable")
            index = native.count(row.get("step_index"))
            model = native.text(row.get("model")) or "unknown"
            identity = json.dumps([session_id, index, at.isoformat()], separators=(",", ":"))
            entry = UsageEntry(at, session_id, hashlib.sha256(identity.encode()).hexdigest(), "step", model,
                               native.count(row.get("input_tokens")), native.count(row.get("output_tokens")),
                               0, native.count(row.get("cache_read_tokens")), None, project, "agy",
                               usage_quality="observed" if row.get("status") == "DONE" else "incomplete")
            entries[entry.dedup_key] = native.merge_observation(entries.get(entry.dedup_key), entry, source_errors)
        except ValueError as exc:
            native.error(source_errors, path, str(exc))
    if missing or not entries:
        native.error(source_errors, path, "agy text transcript does not cover all response usage", stage="usage_coverage")
    return list(entries.values())
