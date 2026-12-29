"""Antigravity CLI text transcript statistics; no private binary decoding."""
import hashlib
import json
from agent_monitor.contracts.usage import UsageEntry
from . import native_usage as native


COUNTERS = ("input_tokens", "cache_read_tokens", "output_tokens")


def _covered(entry, model, counts):
    return (entry is not None and entry.usage_quality == "observed"
            and (model == "unknown" or model == entry.model)
            and all(value <= getattr(entry, field) for field, value in counts.items()))


def _settle(samples, errors):
    # Compare against every running observation before discarding any of
    # them. Two distinct running snapshots can both agree with the final.
    terminal = next((e for e in samples if e.usage_quality == "observed"), None)
    if terminal is not None:
        for sample in samples:
            if sample.usage_quality == "incomplete" and not _covered(
                    terminal, sample.model, {key: getattr(sample, key) for key in COUNTERS}):
                native.error(errors, sample.dedup_key, "conflicting native usage observations; retained earlier observation",
                             stage="usage_observation")
                return samples[0], True
    result = terminal or samples[0]
    for sample in samples:
        if sample is result or (terminal is not None and sample.usage_quality == "incomplete"):
            continue
        result = native.merge_observation(result, sample, errors)
    return result, terminal is None


def parse_file(path, *, session_id, project="unknown", source_errors=None):
    steps = {}
    missing = False
    partial = []
    for row in native.json_lines(path, source_errors):
        if row.get("type") != "PLANNER_RESPONSE":
            continue
        try:
            at = native.time(row.get("created_at"))
            if at is None:
                raise ValueError("agy response time is unavailable")
            index = native.count(row.get("step_index"))
            model = native.text(row.get("model")) or "unknown"
            identity = json.dumps([session_id, index, at.isoformat()], separators=(",", ":"))
            key = hashlib.sha256(identity.encode()).hexdigest()
            counts = {field: native.count(row[field]) for field in COUNTERS if field in row}
            if len(counts) != len(COUNTERS):
                if row.get("status") == "DONE":
                    missing = True
                else:
                    partial.append((key, model, counts))
                continue
            entry = UsageEntry(at, session_id, key, "step", model,
                               counts["input_tokens"], counts["output_tokens"], 0, counts["cache_read_tokens"], None, project, "agy",
                               usage_quality="observed" if row.get("status") == "DONE" else "incomplete")
            steps.setdefault(key, []).append(entry)
        except ValueError as exc:
            missing = True
            native.error(source_errors, path, str(exc))
    entries = {}
    for key, samples in steps.items():
        entries[key], unresolved = _settle(samples, source_errors)
        missing |= unresolved
    if missing or not entries or any(not _covered(entries.get(key), model, counts) for key, model, counts in partial):
        native.error(source_errors, path, "agy text transcript does not cover all response usage", stage="usage_coverage")
    return list(entries.values())
