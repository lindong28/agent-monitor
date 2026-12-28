"""Kimi Code wire statistics: one step.end, never its turn rollup a second time."""
from agent_monitor.contracts.usage import UsageEntry
from . import native_usage as native


def parse_file(path, *, session_id, project="unknown", source_errors=None):
    entries = {}
    saw_rollup = False
    for row in native.json_lines(path, source_errors):
        if row.get("type") == "usage.record":
            saw_rollup = True
            continue
        if row.get("type") != "context.append_loop_event":
            continue
        event = row.get("event")
        if not isinstance(event, dict) or event.get("type") != "step.end":
            continue
        try:
            usage = event.get("usage")
            if not isinstance(usage, dict):
                raise ValueError("Kimi step usage is unavailable")
            identity = native.text(event.get("uuid")) or native.text(event.get("messageId"))
            # UUIDs survive import/resume and distinguish subagent steps. Without
            # native identity, line numbers or counters cannot establish uniqueness.
            if identity is None:
                raise ValueError("Kimi step identity is unavailable")
            at = native.time(row.get("time"), milliseconds=True)
            if at is None:
                raise ValueError("Kimi step time is unavailable")
            # 2.11.0 can omit inputCacheRead on a successful OpenAI-compatible
            # turn. Its inputOther already contains the reported prompt count.
            # Keep that count once and surface the missing breakdown.
            cache = usage.get("inputCacheRead")
            if cache is None:
                native.error(source_errors, path, "Kimi cache reads were not reported", stage="usage_coverage")
            entry = UsageEntry(at, session_id, identity, "step", native.text(event.get("model")) or "unknown",
                               native.count(usage.get("inputOther")), native.count(usage.get("output")),
                               native.count(usage.get("inputCacheCreation")), 0 if cache is None else native.count(cache),
                               None, project, "kimi", usage_quality="incomplete" if cache is None else "observed")
            entries[entry.dedup_key] = native.merge_observation(entries.get(entry.dedup_key), entry, source_errors)
        except ValueError as exc:
            native.error(source_errors, path, str(exc))
    if not entries:
        reason = "Kimi has turn rollups but no identifiable step usage" if saw_rollup else "Kimi session has no observed step usage"
        native.error(source_errors, path, reason, stage="usage_coverage")
    return list(entries.values())
