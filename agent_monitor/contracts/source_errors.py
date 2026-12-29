"""Public counts derived from fixed local parser and observation diagnostics."""

from collections import Counter
import re


_CODEX_PARSE_REASONS = {
    "inherited subagent history has no measurable counter": "child_counter_baseline",
    "history_base parent missing or ambiguous": "unresolved_ancestor",
    "copied fork parent missing or ambiguous": "unresolved_ancestor",
    "copied fork prefix has no explicit inherited boundary": "missing_fork_cutoff",
}
_COVERAGE = {
    "Grok session has no persisted usage": "grok_usage",
    "agy conversation has no text usage source": "agy_usage",
    "agy text transcript does not cover all response usage": "agy_usage",
    "Kimi indexed session has no readable wire history": "kimi_steps",
    "Kimi has turn rollups but no identifiable step usage": "kimi_steps",
    "Kimi session has no observed step usage": "kimi_steps",
    "Kimi cache reads were not reported": "kimi_cache",
}
_PROFILES = {"grok": "grok_profile", "agy": "agy_profile", "kimi": "kimi_profile"}
_LEGACY = set(_CODEX_PARSE_REASONS.values()) | {"conflicting_usage", "other"}
_REASONS = _LEGACY | set(_COVERAGE.values()) | set(_PROFILES.values()) | {"kimi_binding"}


def _reason(error):
    if not isinstance(error, dict) or not isinstance(error.get("error"), str):
        return "other"
    detail = error["error"]
    if error.get("stage") == "usage_coverage":
        return _COVERAGE.get(detail, "other")
    if error.get("stage") == "account_attribution":
        agent = error.get("agent_id")
        if error.get("category") == "inventory" and isinstance(agent, str):
            return _PROFILES.get(agent, "other")
        if agent == "kimi" and error.get("category") == "binding":
            return "kimi_binding"
    if error.get("stage") == "parse":
        match = re.fullmatch(r"line [1-9][0-9]*: ValueError: ([^\n]+)", detail)
        if match:
            return _CODEX_PARSE_REASONS.get(match[1], "other")
    if (error.get("stage") == "usage_observation" and
            detail == "incomparable usage observations; retained earlier observed snapshot"):
        return "conflicting_usage"
    return "other"


def source_error_counts(errors):
    return dict(Counter(_reason(error) for error in errors))


def legacy_counts(counts):
    """Old collectors only accept the original set of reasons."""
    result = Counter()
    for key, value in counts.items():
        result[key if key in _LEGACY else "other"] += value
    return dict(result)


def validated_counts(counts, total, *, legacy=False):
    if (isinstance(counts, dict) and counts.keys() <= (_LEGACY if legacy else _REASONS)
            and all(type(n) is int and n > 0 for n in counts.values()) and sum(counts.values()) == total):
        return counts
    return None
