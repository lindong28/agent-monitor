"""Validation shared by native statistics readers; transcript text is never retained."""
from dataclasses import replace
from datetime import datetime
import json
import math

from agent_monitor.contracts.session import timestamp


AGENTS = frozenset(("grok", "kimi", "agy"))


def error(errors, path, reason, *, stage="parse", **details):
    if errors is not None:
        item = {"path": str(path), "stage": stage, "error": reason, **details}
        if item not in errors:
            errors.append(item)


def text(value):
    return value if isinstance(value, str) and value.strip() else None


def time(value, *, milliseconds=False):
    if milliseconds and type(value) in (int, float):
        value /= 1000
    normalized = timestamp(value)
    return datetime.fromisoformat(normalized) if normalized else None


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("missing or invalid token counter")
    return value


def recorded_cost(value, *, ticks=False):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid recorded cost")
    return value / 1e10 if ticks else float(value)


def json_object(path, errors):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, ValueError, UnicodeError) as exc:
        # Parse messages can contain source text; diagnostics retain only the class.
        error(errors, path, "cannot read statistics metadata: " + type(exc).__name__)
        return None


def json_lines(path, errors):
    try:
        with path.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError()
                except ValueError:
                    error(errors, path, "invalid JSON record at line %d" % number)
                    continue
                yield row
    except (OSError, UnicodeError) as exc:
        error(errors, path, "cannot read statistics source: " + type(exc).__name__)


def metadata(agent_id, session_id, *, project=None, created_at=None, title=None,
             parent=None, relation="unknown", account=None):
    return {"agent_id": agent_id, "session_id": session_id, "parent_session_id": parent,
            "relation": "child" if parent else relation, "title": text(title),
            "created_at": timestamp(created_at), "project": text(project), "account": account}


def merge_observation(existing, incoming, errors=None):
    """A closed native event is immutable; conflicting copies are visible, never summed."""
    if existing is None:
        return incoming
    def finish(result, conflict=None):
        details = {}
        if existing.session_id != incoming.session_id:
            details = {"agent_id": incoming.agent_id,
                       "session_ids": sorted((existing.session_id, incoming.session_id))}
        # The archive stores one diagnostic per source observation. Keep all
        # affected sessions on that same diagnostic even when counters conflict.
        if conflict:
            error(errors, incoming.dedup_key, conflict, stage="usage_observation", **details)
        elif details:
            error(errors, incoming.dedup_key, "copied native usage has uncertain original session ownership",
                  stage="account_attribution", **details)
        return result
    if (existing.usage_quality == "incomplete" and incoming.usage_quality == "observed"
            and existing.timestamp == incoming.timestamp and existing.model == incoming.model
            and all(getattr(existing, key) <= getattr(incoming, key) for key in (
                "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"))):
        return finish(replace(incoming, session_id=existing.session_id,
                              project=incoming.project if existing.project == "unknown" else existing.project))
    if (existing.usage_quality == "observed" and incoming.usage_quality == "incomplete"
            and existing.timestamp == incoming.timestamp and existing.model == incoming.model
            and all(getattr(incoming, key) <= getattr(existing, key) for key in (
                "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"))):
        return finish(existing)
    fields = ("timestamp", "model", "input_tokens", "output_tokens", "cache_creation_tokens",
              "cache_read_tokens", "cache_creation_1h_tokens", "message_count")
    if any(getattr(existing, name) != getattr(incoming, name) for name in fields):
        return finish(existing, "conflicting native usage observations; retained earlier observation")
    if existing.cost_usd is not None and incoming.cost_usd is not None and existing.cost_usd != incoming.cost_usd:
        return finish(existing, "conflicting native recorded costs; retained earlier observation")
    changes = {}
    if existing.cost_usd is None and incoming.cost_usd is not None:
        changes.update(cost_usd=incoming.cost_usd, cost_provenance=incoming.cost_provenance)
    if existing.project == "unknown" and incoming.project != "unknown":
        changes["project"] = incoming.project
    return finish(replace(existing, **changes) if changes else existing)


def mask_uncertain_accounts(sessions, errors):
    """Session-level attribution cannot distinguish an imported event's account."""
    uncertain = {(e["agent_id"], session_id) for e in errors if e.get("agent_id") in AGENTS
                 for session_id in e.get("session_ids", ()) if isinstance(session_id, str)}
    return [dict(row, account=None) if (row["agent_id"], row["session_id"]) in uncertain else row
            for row in sessions]
