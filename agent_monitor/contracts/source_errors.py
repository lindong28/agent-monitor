"""Public counts derived from fixed local parser and observation diagnostics."""

from collections import Counter
import re


_CODEX_PARSE_REASONS = {
    "inherited subagent history has no measurable counter": "child_counter_baseline",
    "history_base parent missing or ambiguous": "unresolved_ancestor",
    "copied fork parent missing or ambiguous": "unresolved_ancestor",
    "copied fork prefix has no explicit inherited boundary": "missing_fork_cutoff",
}
_REASONS = set(_CODEX_PARSE_REASONS.values()) | {"conflicting_usage", "other"}


def _reason(error):
    if not isinstance(error, dict) or not isinstance(error.get("error"), str):
        return "other"
    detail = error["error"]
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


def validated_counts(counts, total):
    if (isinstance(counts, dict) and counts.keys() <= _REASONS
            and all(type(n) is int and n > 0 for n in counts.values()) and sum(counts.values()) == total):
        return counts
    return None
