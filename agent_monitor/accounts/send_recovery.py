"""Bind a manual test to a failed member without changing batch membership."""

import hashlib
import json

from parsers.accounts import quota_identity


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest() if value else None


def member(record):
    if record.get("account_id") and record.get("email"):
        return digest(quota_identity("codex", record["account_id"], record["email"]))


def _recorded_failure(operation):
    failure = (operation or {}).get("failure") or {}
    return bool(operation and operation.get("id") and operation.get("stage") == "failed"
                and operation.get("message_status") == "failed" and failure.get("stage") == "sending"
                and not operation.get("refresh_only") and not operation.get("login_only"))


def failed(operation):
    return _recorded_failure(operation) and operation["failure"].get("turn_status") == "failed"


def account_only_failure(operation):
    return failed(operation) and operation["failure"].get("category") in ("usageLimitExceeded", "unauthorized")


def unconfirmed_turn(operation):
    """Old writers collapsed failed, interrupted and invalid terminal states."""
    diag = (operation or {}).get("diagnostics") or {}
    return bool(_recorded_failure(operation) and "turn_status" not in operation["failure"]
                and diag.get("last_request") == "turn/start" and diag.get("last_event") == "turn/completed"
                and diag.get("thread_id") and diag.get("turn_id"))


def reviewable(operation):
    return failed(operation) or unconfirmed_turn(operation)


def latest(record, original):
    if not reviewable(original) or not original.get("batch_id") or not member(record):
        return None
    for key in ("operation", "last_send_retry"):
        op = record.get(key) or {}
        link = op.get("retry_of") or {}
        if (link.get("operation_id") == original["id"] and link.get("batch_id") == original.get("batch_id")
                and link.get("member") == member(record) and op.get("id") and op["id"] != original["id"]
                and not op.get("batch_id") and not op.get("refresh_only") and not op.get("login_only")):
            return op


def conflicting_retry(record, original, selected):
    """An unusable link to this send is different from no attempt at all."""
    for key in ("operation", "last_send_retry"):
        op = record.get(key) or {}
        link = op.get("retry_of") or {}
        if op != selected and (link.get("operation_id") == original["id"]
                               or link.get("batch_id") == original["batch_id"]):
            return True
    return False


def matching_pause(record, operation, pause):
    expected = {"action": "send", "profile_id": record["id"], "operation_id": operation.get("id")}
    facts = pause.get("failure") or {}
    return (pause.get("reason") in ("operationFailed", "upstreamRejected")
            and pause.get("id") and pause["id"] != "unreadable" and pause.get("source") == expected
            and "probe_attempt" not in pause and "replacement_attempt" not in pause
            and facts.get("stage") == "sending" and facts.get("account_profile") == "monitor-" + record["id"]
            and member(record) and facts.get("account_fingerprint") == member(record))


def acknowledged(record, operation, state):
    receipt = (state.get("acknowledgements") or {}).get(record["id"]) or {}
    if unconfirmed_turn(operation) and receipt.get("reviewed_unconfirmed") is not True:
        return None
    if matching_pause(record, operation, receipt):
        return receipt["id"]
    # A previous version saved only the source and ID in acknowledgements.
    last = state.get("last_pause") or {}
    if receipt.get("id") == last.get("id") and matching_pause(record, operation, last):
        return last["id"]


def action(card, batch, original, state, *, quota_blocked):
    """Return the single action the owner can currently offer, or no authority."""
    if (not reviewable(original) or not member(card) or card.get("disabled") or card.get("busy")
            or card.get("eligible") is False or state.get("active")):
        return None
    current = card.get("operation") or {}
    attempt = latest(card, original)
    # A test stopped before dispatch can be attempted after fixing its
    # prerequisite. A successful, running or uncertain send cannot be replayed.
    target = attempt or original
    account_only = account_only_failure(target)
    prior_release = None
    if attempt and attempt.get("message_status") == "not_sent" and attempt.get("stage") in ("failed", "interrupted", "cancelled"):
        prior = attempt["retry_of"]
        if not prior.get("failed_id"):
            return None
        target = {"id": prior["failed_id"]}
        # The owner's prior retry already required this exact release. A later
        # quota recovery may replace the per-profile acknowledgement.
        prior_release = prior.get("pause_id")
        account_only = prior.get("account_only") is True and not prior.get("pause_id")
    elif not reviewable(target):
        return None
    if current.get("message_status") == "unknown" or not current.get("id"):
        return None
    pause = state.get("pause") or {}
    if pause:
        if not reviewable(target) or not matching_pause(card, target, pause):
            return None
        name, pause_id = "release-send-pause", pause["id"]
    else:
        pause_id = prior_release or acknowledged(card, target, state)
        # Explicit account-only refusals have no shared hold to acknowledge.
        if not pause_id and not account_only:
            return None
        if quota_blocked or not card.get("quota_query_allowed"):
            return None
        name = "retry-send"
    result = dict(action=name, id=card["id"], batch_id=batch["id"], operation_id=target["id"], pause_id=pause_id)
    if unconfirmed_turn(target) or (target["id"] == original["id"] and unconfirmed_turn(original)):
        result["unconfirmed_turn"] = True
    evidence = original if target["id"] == original["id"] else target
    diag = evidence.get("diagnostics") or {}
    facts = [result, member(card), original["id"], current["id"], (attempt or {}).get("id"),
             diag.get("thread_id"), diag.get("turn_id"), evidence.get("failure"),
             batch.get("network_device"), card.get("restrictions"), card.get("account_quota_pause"),
             card.get("has_credentials"), card.get("login_required"), (state.get("last_pause") or {}).get("id")]
    return {**result, "revision": digest(json.dumps(facts, sort_keys=True))}


def link(record, original, binding):
    previous = (latest(record, original) or {}).get("retry_of") or {}
    return {"member": member(record), "batch_id": binding["batch_id"], "operation_id": original["id"],
            "original_pause_id": previous.get("original_pause_id", binding["pause_id"]),
            "failed_id": binding["operation_id"], "pause_id": binding["pause_id"],
            "account_only": binding["pause_id"] is None,
            "attempt": previous.get("attempt", 0) + 1}
