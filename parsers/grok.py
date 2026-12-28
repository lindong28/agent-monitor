"""Grok 1.x persisted per-turn/per-model statistics, including copied ancestry."""
import hashlib
import json
from agent_monitor.contracts.usage import UsageEntry
from . import native_usage as native


def origin(session_id, ended_at, summaries):
    """Walk explicit fork times; an inherited prefix belongs to its original session."""
    seen = set()
    while session_id in summaries:
        if session_id in seen:
            raise ValueError("cyclic Grok usage ancestry")
        seen.add(session_id)
        summary = summaries[session_id]
        if not summary.get("available", True):
            raise ValueError("Grok ancestry metadata is unavailable or conflicting")
        parent = native.text(summary.get("parent_session_id"))
        if not parent:
            return session_id
        boundary = native.time(summary.get("forked_at"))
        if boundary is None:
            raise ValueError("Grok fork has no measurable inheritance boundary")
        if ended_at > boundary:
            return session_id
        session_id = parent
    if seen:
        # A missing parent may itself be a copy of another ancestor. Assigning
        # its ID would mint a second fact when the true origin appears later.
        raise ValueError("Grok inherited usage parent metadata is unavailable")
    return session_id


def parse_file(path, *, session_id, project="unknown", summaries=None, source_errors=None):
    document = native.json_object(path, source_errors)
    if document is None:
        return []
    if document.get("sessionId") != session_id:
        native.error(source_errors, path, "Grok session identity disagrees with metadata")
        return []
    turns = document.get("turns")
    if not isinstance(turns, list) or not turns:
        native.error(source_errors, path, "Grok turn statistics are unavailable")
        return []
    result = {}
    for turn in turns:
        try:
            if not isinstance(turn, dict):
                raise ValueError("invalid Grok turn")
            ended = native.time(turn.get("endedAt"))
            number = native.count(turn.get("turnNumber"))
            if ended is None:
                raise ValueError("Grok turn time is unavailable")
            owner = origin(session_id, ended, summaries or {})
            models = turn.get("modelUsage")
            if not isinstance(models, dict) or not models:
                raise ValueError("Grok per-model statistics are unavailable")
        except (ValueError, TypeError) as exc:
            native.error(source_errors, path, str(exc) if isinstance(exc, ValueError) else "invalid Grok statistics")
            continue
        for model, usage in models.items():
            try:
                if not native.text(model) or not isinstance(usage, dict):
                    raise ValueError("invalid Grok per-model statistics")
                total_input = native.count(usage.get("inputTokens"))
                cached = native.count(usage.get("cachedReadTokens"))
                created = native.count(usage.get("cacheCreationTokens"))
                output = native.count(usage.get("outputTokens"))
                if cached + created > total_input:
                    raise ValueError("Grok cache counters exceed input")
                try:
                    cost = native.recorded_cost(usage.get("costUsdTicks"), ticks=True)
                except ValueError:
                    native.error(source_errors, path, "invalid Grok recorded cost; token observation retained")
                    cost = None
                identity = json.dumps([owner, number, ended.isoformat(), model], separators=(",", ":"))
                origin_project = (summaries or {}).get(owner, {}).get("project") or project
                event = UsageEntry(ended, owner, hashlib.sha256(identity.encode()).hexdigest(), "turn",
                                   model, total_input - cached - created, output, created, cached,
                                   cost, origin_project, "grok", usage_quality="observed")
                result[event.dedup_key] = native.merge_observation(result.get(event.dedup_key), event, source_errors)
            except (ValueError, TypeError) as exc:
                native.error(source_errors, path, str(exc) if isinstance(exc, ValueError) else "invalid Grok statistics")
    return list(result.values())
