#!/usr/bin/env python3
"""Read Codex update evidence from the local dashboard. Never request a refresh."""
import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import math
from pathlib import Path
import sys
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_monitor.accounts import upstream_controls
from agent_monitor.quota import egress_recheck, quota_applicability as evidence, quota_settings
from parsers.accounts import quota_identity


def read(port, path):
    conn = HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("GET", "/api/" + path, headers={
            "Origin": f"http://127.0.0.1:{port}", "X-Agent-Monitor": "codex-accounts" if path == "codex-accounts/receipts" else "action"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError()
        return json.load(response)
    finally:
        conn.close()


def key(row):
    account, label = row.get("account_id"), row.get("account_label")
    if not all(isinstance(value, str) and value.strip() for value in (account, label)):
        raise ValueError()
    return hashlib.sha256(quota_identity("codex", account, label).encode()).hexdigest()


def required_at(rows):
    times = []
    for row in rows:
        for field in ("last_used_at", "coverage_required_after"):
            if row.get(field):
                value = evidence.timestamp(row[field])
                if value is None:
                    raise ValueError()
                times.append(value)
    return max(times, default=None)


def elapsed_reset(row, now):
    deadlines = [w["resets_at"] for w in evidence.additional_windows(row) if w["resets_at"] <= now]
    for prefix in ("five_hour", "seven_day"):
        used = row.get(prefix + "_used_pct", row.get(prefix + "_pct"))
        reset = row.get(prefix + "_resets_at")
        if (type(used) in (int, float) and 0 <= used <= 100 and type(reset) in (int, float)
                and math.isfinite(reset) and reset <= now):
            deadlines.append(reset)
    return max(deadlines, default=None)


def source_id(item):
    binding = [item["machine"], item.get("profile") or ""]
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def settled_use(row, observed, required):
    # A later reset may trigger another managed check, but it cannot
    # invalidate a reading that was current when it settled this use.
    return (observed is not None and required is not None and observed >= required
            and evidence.current_window(row, now=observed) and elapsed_reset(row, observed) is None)


def periodic(item):
    # Enrolments are additive. Tracking use cannot switch off a fixed selection
    # or a followed running task when there is no last-use timestamp yet.
    return (item.get("fixed") or item.get("enabled") or item.get("effective_enabled")
            or (item.get("follow_running") and (item.get("running_tasks") or 0) > 0)
            or (item.get("eligible") and not item.get("follow_used")))


def inspect_account(row, settings, now):
    updates = row.get("quota_updates", [])
    live = row.get("presence") == "in_use" and row.get("operator_disabled") is False
    unknown = row.get("operator_disabled") is None or row.get("presence") not in ("in_use", "remembered")
    issues = []
    observed = evidence.timestamp((row.get("quota_observation") or {}).get("observed_at"))
    if observed is not None and (observed > now or evidence.codex_observation_rank(row) != 1):
        observed = None
    tracked = [item for item in updates if item.get("disabled") is False and (
        item.get("follow_used") or periodic(item))]
    for machine, enrolled, item in settings:
        if item.get("disabled") is False and enrolled:
            tracked.append(item)
            if not live or not any(u["machine"] == machine and u.get("profile") == item["profile"]
                                   for u in updates):
                unknown = True
    if live:
        unknown |= not updates or any(u.get("eligibility_error") or u.get("usage_error")
                                      or u.get("disabled") is None for u in updates)
        unknown |= any(item.get("usage_error") or item.get("eligibility_error")
                       for _, _, item in settings)
    # Use belongs to the member. A profile need not be selected on the
    # spending device for its activity to invalidate a reading elsewhere.
    # Keep enrolment separate for reset policy and scheduling.
    sources = [*updates, *(item for _, _, item in settings)]
    activity = [item for item in sources if item.get("disabled") is False]
    after = required_at(activity) if live else None
    reason = quota_settings.pending_reason([row], after) if after else None
    reset = elapsed_reset(row, now) if live else None
    if live and after is None and any(periodic(item) for item in tracked):
        if reset is not None:
            reason = "window_reset"
        elif observed is None or not evidence.current_window(row, now=now):
            unknown = True
    if (reason and all(item.get("native") and item.get("follow_used") for item in tracked)
            and settled_use(row, observed, after)):
        # Native follow-use is woken only by new activity, not a reset.
        reason = None
    required_use = after
    if reason == "window_reset":
        after = max(after or 0, reset or 0)
    if live and after is None and any(u.get("usage_pending") for u in activity):
        unknown = True
    for update in updates if live else []:
        state = update.get("query_state")
        if state in ("failed", "paused", "blocked", "local_unavailable", "unknown", "skipped"):
            if state != "skipped" or update.get("eligible"):
                issues.append([update["machine"], state])
    clocks = {}
    for item in updates:
        last = max(evidence.timestamp(item.get(field)) or 0 for field in ("attempted_at", "skip_checked_at"))
        machine = item["machine"]
        clocks[machine] = max(clocks.get(machine, 0), last)
    cycle = None
    next_checks = []
    due = []
    native_due = False
    for item in updates if live else []:
        if not item.get("eligible") or item.get("disabled") is not False or item.get("eligibility_error"):
            continue
        interval = item.get("interval_seconds")
        valid_interval = type(interval) is int and interval > 0
        if item.get("native"):
            # A native reading has an interval but no managed per-member dispatch clock.
            if not reason and item.get("follow_used") is False:
                if not valid_interval or observed is None:
                    unknown = True
                elif observed + interval <= now:
                    native_due = True
                    due.append(now - interval)
            continue
        if not item.get("profile"):
            continue
        checked = clocks[item["machine"]]
        dated = valid_interval and 0 < checked <= now
        if dated:
            next_checks.append(checked + interval)
        # A still-running or fixed profile can have a bound session reading
        # without a recorded first check. Its age alone cannot date the cycle.
        recurring = periodic(item) or (item.get("follow_used") and (item.get("coding_tasks") or 0) > 0)
        if not reason and recurring and (not valid_interval or observed is None or observed + interval <= now):
            if not dated:
                unknown = True
                cycle = "unverified"
            # A skip or failed attempt can delay dispatch without providing a reading.
            if valid_interval and (dated or observed is not None):
                due.append(now - interval)
    if due:
        reason = "periodic"
        after = max(due)
    if reason and (not native_due or next_checks):
        cycle = ("unverified" if not next_checks else
                 "due" if min(next_checks) <= now else "interval not elapsed")
    if reason and not tracked:
        # A stale reading still matters for selection, but there is no
        # scheduled update to expect on an entirely unenrolled member.
        reason = None
        unknown = True
        cycle = "no selected source"
    # Independent from 'confirmed': successful admission alone is no evidence
    # of a newer reading. Keep the existing anonymized binding for each source.
    checks = []
    for item in updates:
        facts = egress_recheck.diagnostic(item)
        if facts:
            checks.append(dict(source=source_id(item), skip_checked_at=evidence.timestamp(item.get("skip_checked_at")),
                               **facts))
    return dict(active=live, managed_interval=cycle, unknown=unknown, required_at=required_use,
                coverage_after=after, pending=reason,
                observed_at=observed, source=row.get("reading_from") if observed else None,
                valid_at_observation=settled_use(row, observed, observed),
                **({"egress_checks": checks} if checks else {}),
                issues=issues, sources=sorted(source_id(item) for item in updates))


def confirmed(snapshot, previous):
    """A later incomplete response cannot undo a previously witnessed update."""
    seen = snapshot["observed_at"]
    required = previous.get("coverage_after", previous["required_at"])
    return (snapshot["active"] is True and snapshot["valid_at_observation"] is True
            and seen is not None and required is not None and seen >= required
            and seen > (previous["observed_at"] or 0))


def inspect(overview, machines, baseline=None, checkpoints=()):
    now = datetime.now(timezone.utc).timestamp()
    roster = {}
    for machine, data in machines.items():
        if data["machine"] != machine or type(data["follow_used"]) is not bool:
            raise ValueError()
        for item in data["accounts"]:
            profile = dict(item, follow_running=data.get("follow_running"))
            enrolled = data["follow_used"] or periodic(profile)
            roster.setdefault(key(item), []).append((machine, enrolled, profile))
    rows, results = {}, {}
    codex = overview["rate_limits"]["codex"]
    for row in codex["accounts"]:
        identity = key(row)
        if identity in rows:
            raise ValueError()
        rows[identity] = row
        results[identity] = inspect_account(row, roster.pop(identity, []), now)
    # Collection reports independent transport errors even when the last
    # provider query succeeded. The server already excludes inactive skips.
    unassigned = set()
    for failure in codex.get("refresh_errors", []):
        machine = failure["machine"]
        member = key(failure) if failure.get("account_id") and failure.get("account_label") else None
        if member not in results:
            unassigned.add(machine)
            continue
        item = results[member]
        if not any(source == machine and state == failure.get("query_state")
                   for source, state in item["issues"]):
            item["issues"].append([machine, "refresh_error"])
    # Snapshot data cannot reveal later activity on a disconnected source.
    for machine in (overview.get("sync") or {}).get("machines", []):
        if (machine.get("stale") or machine.get("admitted") is False
                or machine.get("availability") == "unreachable"
                or machine.get("last_attempt_outcome") in ("failure", "malformed_result")):
            name = machine["name"]
            linked = [identity for identity, row in rows.items() if results[identity]["active"]
                      and (name in row.get("machines", []) or name == row.get("reading_from")
                           or any(item["machine"] == name for item in row.get("quota_updates", [])))]
            for identity in linked:
                results[identity]["issues"].append([name, "sync_unverified"])
            if not linked and name in machines:
                unassigned.add(name)
    missing = set(roster)
    outstanding = []
    for checkpoint in checkpoints:
        if (not baseline or checkpoint["machines"] != sorted(machines)
                or not baseline["time"] <= checkpoint["time"] <= now or not checkpoint["accounts"]):
            raise ValueError()
        for member in checkpoint["accounts"].values():
            seen = member["observed_at"]
            if (type(member["valid_at_observation"]) is not bool
                    or (seen is not None and not 0 < seen <= checkpoint["time"])):
                raise ValueError()
    if baseline is not None:
        if sorted(machines) != baseline["machines"] or not baseline["accounts"] or baseline["time"] > now:
            raise ValueError()
        for identity, previous in baseline["accounts"].items():
            if not previous["active"]:
                continue
            current = results.get(identity)
            if not current or not current["active"]:
                missing.add(identity)
                continue
            if set(previous.get("sources", [])) - set(current["sources"]):
                current["unknown"] = True
            if previous["pending"] and not confirmed(current, previous):
                if not any(identity in point["accounts"] and confirmed(point["accounts"][identity], previous)
                           for point in checkpoints):
                    outstanding.append(identity)
        for identity in baseline["missing"]:
            if identity not in results or not results[identity]["active"]:
                missing.add(identity)
    if not results:
        raise ValueError()
    return dict(time=now, machines=sorted(machines), accounts=results, missing=sorted(missing),
                outstanding=sorted(outstanding), unassigned=sorted(unassigned))


def account_failure_baseline(previous):
    """Without a shared pause only an explicit, unique account refusal identifies a send."""
    if any(previous.get(key) for key in ("pause", "origin", "action", "operation")):
        return None
    candidates = []
    for item in previous["items"]:
        link = item.get("send_recovery") or {}
        latest = link.get("retry", item)
        if (not link.get("retry_conflict") and latest and latest.get("account_only_failure") is True
                and latest.get("member") == item.get("member") and latest.get("message") == "failed"
                and latest.get("stage") == "failed"):
            candidates.append(latest)
    return candidates[0] if len(candidates) == 1 else None


def retry_target_valid(proof, batch_operation, peer_operations):
    """When present the target must be a distinct, earlier failed send."""
    retry = proof.get("retry")
    if not retry:
        return True
    target = proof.get("target_operation")
    pause = proof.get("target_pause")
    if not target:
        # Original owners exposed only the batch link.
        return not any(k in proof for k in ("target_operation", "target_pause", "target_account_only"))
    if proof.get("target_account_only") and pause is not None:
        return False
    if target == batch_operation:
        return "target_pause" not in proof or pause == proof.get("pause")
    attempts = proof.get("attempts")
    return (target != retry.get("operation") and type(attempts) is int and attempts >= 2
            and target not in peer_operations and not (pause and pause == proof.get("pause")))


def single_send_progress(previous, current, by_member, *, refusal=None, recovered_preflight=False):
    """Check a batch failure or the latest failed or interrupted single test."""
    old = refusal or previous["origin"]
    account_only = refusal is not None
    member, operation = old.get("member"), old.get("operation")
    baseline = {item.get("member"): item for item in previous["items"]}
    start = baseline.get(member) or {}
    row = by_member.get(member) or {}
    proof = row.get("send_recovery") or {}
    expected = dict(member=member, operation=operation, pause=previous["pause"], batch=previous["batch"])
    result = {**expected, "state": "unverified"}
    earlier = start.get("send_recovery") or {}
    if (not (member and operation and previous["batch"]) or previous["management_machine"] != current["management_machine"]
            or previous["batch"] != current["batch"] or proof.get("retry_conflict") or earlier.get("retry_conflict")
            or old.get("stage") != "failed" or old.get("message") != ("not_sent" if recovered_preflight else "failed")
            or (not account_only and (not previous["pause"] or current["pause"] == previous["pause"]
                                      or previous["operation"] != operation))
            or len(current["items"]) != len(by_member) or not all(by_member)
            or len(previous["items"]) != len(baseline) or baseline.keys() != by_member.keys()
            or not start.get("operation") or row.get("operation") != start["operation"]
            or any(item.get("message") != "failed" or item.get("stage") != "failed" for item in (start, row))):
        return result

    # A pending peer may have been continued, then retried itself. Neither
    # snapshot's peer operations can be evidence for this member.
    peer_operations = []
    for item in previous["items"] + current["items"]:
        if item.get("member") != member:
            link = item.get("send_recovery") or {}
            peer_operations.extend((item.get("operation"), link.get("target_operation"),
                                    (link.get("retry") or {}).get("operation")))
    if start["operation"] in peer_operations or operation in peer_operations:
        return result

    retry, attempts = proof.get("retry"), proof.get("attempts")
    target, target_pause = proof.get("target_operation"), proof.get("target_pause")
    if not all(retry_target_valid(link, start["operation"], peer_operations) for link in (earlier, proof)):
        return result
    batch_failure = operation == start["operation"]
    if batch_failure:
        if account_only and (earlier or row.get("account_only_failure") is not True
                             or not target or (target == operation and proof.get("target_account_only") is not True)):
            return result
        if any(proof.get(key) != value for key, value in expected.items()):
            return result
        if not retry:
            if any(key in proof for key in ("attempts", "retry", "target_operation", "target_pause")):
                return result
            return {**result, "state": "released"}
    else:
        # The batch keeps A. Establish the handoff attempt B independently,
        # then check its acknowledgement, preflight recovery or next test.
        failed = earlier.get("retry") or {}
        prior_count = earlier.get("attempts")
        original = {**expected, "operation": start["operation"], "pause": earlier.get("pause")}
        if (any(source.get(key) != value for source in (earlier, proof) for key, value in original.items())
                or (previous["pause"] and previous["pause"] == original["pause"])
                or any(failed.get(key) != old.get(key) for key in ("member", "operation", "message", "stage"))
                or type(prior_count) is not int or prior_count < 1
                or not retry or type(attempts) is not int):
            return result
        if recovered_preflight:
            # This check sent nothing. A new test still targets the *earlier* send.
            if (failed.get("quota") != "not_read" or not target or target == operation
                    or "target_pause" not in earlier or "target_pause" not in proof
                    or any(proof.get(k) != earlier.get(k)
                           for k in ("target_operation", "target_pause", "target_account_only"))
                    or target_pause == previous["pause"]):
                return result
            if retry.get("operation") == operation:
                saved = current["recovery"]["result"]
                if attempts != prior_count or any(retry.get(k) != saved.get(k) for k in
                                                  ("stage", "recovered", "message", "quota", "observed_at")):
                    return result
            # The target stays fixed across checks stopped before dispatch.
            # Each confirmation counts as an attempt, including unsent ones.
            elif attempts <= prior_count:
                return result
        elif retry.get("operation") == operation:
            if (not account_only and attempts == prior_count and proof.get("released_pause") == previous["pause"]
                    and all(retry.get(key) == failed.get(key) for key in ("member", "message", "stage"))):
                return {**result, "state": "released"}
            return result
        elif (attempts <= prior_count or target != operation or target_pause != previous["pause"]
              or (account_only and (proof.get("target_account_only") is not True or "target_pause" not in proof))):
            return result

    if (retry.get("member") != member or not retry.get("operation")
            or retry["operation"] in (start["operation"], earlier.get("target_operation"))
            or retry["operation"] in peer_operations
            or type(attempts) is not int or attempts < 1):
        return result
    message = retry.get("message")
    state = message if message in ("failed", "not_sent", "unknown") else "unverified"
    if message == "succeeded" and retry.get("stage") in ("succeeded", "partial"):
        quota = retry.get("quota") == "observed" and retry.get("observed_at")
        state = "succeeded" if quota and retry["stage"] == "succeeded" else "sent_quota_unverified"
    return {**result, "state": state, "retry": retry["operation"], "attempts": attempts}


def incident_findings(current, report, previous=None):
    """Compare the action owner's saved receipts separately from quota freshness."""
    owner, items = current["management_machine"], current["items"]
    if not owner or not isinstance(items, list) or bool(items) != bool(current["batch"]):
        raise ValueError()
    findings = []

    def flag(reason, item=None):
        member = (item or {}).get("member")
        findings.append({"reason": reason, "member": member})

    if current["active"]:
        flag("request_in_progress")
    origin = current["origin"]
    if current["pause"]:
        flag("owner_paused", origin)
        if current["action"] and (not origin or not origin["member"] or
                                  origin["operation"] != current["operation"]):
            flag("trigger_unverified")
        elif origin:
            if origin["member"] not in report["accounts"]:
                flag("trigger_outside_overview", origin)
            if current["action"] == "send" and origin["message"] == "succeeded" and origin["quota"] == "failed":
                flag("post_send_read_pending", origin)
            if current["action"] == "send" and origin.get("pre_send_quota"):
                flag("pre_send_read_pending", origin)

    by_member = {row["member"]: row for row in items}
    if None in by_member or len(by_member) != len(items):
        flag("batch_members_unverified")
    for item in items:
        if not item["operation"]:
            flag("operation_unverified", item)
        elif item["message"] == "not_sent":
            flag("not_sent_quota_hold" if item["quota_limited"] else "not_sent", item)
        elif item["message"] != "succeeded":
            flag("send_not_confirmed", item)
        elif item["quota"] != "observed" or not item["observed_at"]:
            flag("send_receipt_incomplete", item)
        elif item["stage"] != "succeeded":
            flag("partial_result", item)

    if previous:
        if previous["management_machine"] != owner:
            flag("owner_changed")
        if previous["batch"]:
            if previous["batch"] != current["batch"]:
                flag("original_batch_missing")
            elif sorted(str(r["member"]) for r in previous["items"]) != sorted(str(k) for k in by_member):
                flag("batch_members_changed")
            else:
                for old in previous["items"]:
                    if old["message"] != "not_sent" and by_member[old["member"]]["operation"] != old["operation"]:
                        flag("original_operation_changed", old)
        refusal = account_failure_baseline(previous)
        if refusal:
            report["send_recovery"] = single_send_progress(previous, current, by_member, refusal=refusal)
            if report["send_recovery"]["state"] != "succeeded":
                flag("original_recovery_unverified", refusal)
        if previous["pause"]:
            old = previous["origin"] or {}
            recovery = current["recovery"] or {}
            matched = (recovery.get("pause") == previous["pause"] and recovery.get("machine") == owner
                       and recovery.get("observed_at") and recovery.get("operation") == previous["operation"])
            if previous["action"] or previous["operation"]:
                sent = previous["action"] == "send"
                item = recovery.get("result") or {}
                in_original_batch = sent and any(row["operation"] == previous["operation"]
                                                 and row["member"] == old.get("member") for row in previous["items"])
                current_member = by_member.get(old.get("member")) or {}
                retry_check = (sent and not in_original_batch and old.get("pre_send_quota") is True)
                preflight = ((in_original_batch or retry_check) and old.get("message") == "not_sent"
                             and old.get("quota") == "not_read" and old.get("stage") == "failed"
                             and previous["batch"] == current["batch"])
                if in_original_batch and (not preflight or current_member.get("operation") == previous["operation"]):
                    item = current_member
                if preflight:
                    outcome = (item.get("stage") == "interrupted" and item.get("message") == "not_sent"
                               and (old.get("pre_send_quota") or (recovery.get("result") or {}).get("pre_send_quota")))
                else:
                    outcome = (item.get("stage") == "succeeded" and item.get("message") == old.get("message")
                               and ((sent and old.get("message") == "succeeded" and old.get("quota") == "failed")
                                    or (previous["action"] == "quota" and old.get("message") == "not_sent")))
                matched = (matched and old.get("operation") and old["operation"] == previous["operation"]
                           and old.get("member") and old["member"] == item.get("member")
                           and item.get("operation") == old["operation"] and item.get("quota") == "observed"
                           and item.get("recovered") == previous["pause"] and item.get("observed_at") and outcome)
                if retry_check:
                    progress = single_send_progress(previous, current, by_member,
                                                    recovered_preflight=bool(matched and preflight))
                    report["send_recovery"] = progress
                    matched = matched and preflight and progress["state"] != "unverified"
            if previous["action"] == "send" and old.get("message") == "failed":
                report["send_recovery"] = single_send_progress(previous, current, by_member)
                matched = report["send_recovery"]["state"] == "succeeded"
            if not matched:
                flag("original_recovery_unverified", old)
    return findings


def source_incident(status, machine, scope=None, profile=""):
    """Keep only device and operation bindings needed to verify the original recovery."""
    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest() if value else None

    def member(row):
        return key(row) if row.get("account_id") and row.get("account_label") else None

    def fingerprint(failure, identity):
        return identity if identity and failure.get("account_fingerprint") == identity else None

    if (status.get("machine") != machine or not status.get("source_host_identity")
            or not {"active", "pause", "account"}.issubset(status)
            or status.get("pause_scope") != ("account" if scope else None)
            or (scope == "native") != (status.get("native_source") is True)):
        raise ValueError()
    account = status["account"]
    selected = account.get("quota_profile")
    if not isinstance(selected, str) or (scope and selected != profile):
        raise ValueError()
    pause = status.get("pause") or {}
    source = pause.get("source") or {}
    failure = pause.get("failure") or {}
    last = status.get("last_recovery") or {}
    request = last.get("request") or {}
    original = last.get("original_pause") or {}
    previous_failure = original.get("failure") or {}
    host = digest(status["source_host_identity"])
    source_kind = account.get("source_kind")
    if source_kind is None and not selected.startswith("monitor-"):
        source_kind = "profile" if selected else "native"
    if (source_kind not in ("account", "profile", "native")
            or (source_kind == "native") != (selected == "") or (scope and source_kind != scope)):
        raise ValueError()
    owner = upstream_controls.recovery_machine(last, machine, profile_hold=scope == "profile")
    return dict(machine=machine, host=host, scope=scope or "machine", profile=digest(selected), source_kind=source_kind,
                checked_at=evidence.timestamp(status.get("observed_at")),
                member=member(account), active=bool(status["active"]), pause=digest(pause.get("id")),
                blocked=bool(status.get("shared_pause") or account.get("blocked_reason")
                             or account.get("resolution_reason") or (not scope and account.get("account_quota_pause"))),
                trigger=fingerprint(failure, member(account)),
                operation=digest(pause.get("quota_operation_id", source.get("operation_id"))
                                 if scope == "account" else source.get("operation_id")),
                pending_login_operation=digest(pause.get("pending_login_operation_id")),
                pending_reading_at=evidence.timestamp(pause.get("pending_reading_at")),
                location_binding=digest(pause.get("location_binding")),
                saved_at=evidence.timestamp(status.get("saved_active_observed_at")),
                scheduled_at=evidence.timestamp(status.get("scheduled_observed_at")),
                interval_seconds=status.get("interval_seconds"),
                current_interval_seconds=status.get("current_interval_seconds"),
                schedule_checked_at=status.get("schedule_checked_at"),
                schedule_clock_scope=("native_login" if source_kind == "native" and
                                      status.get("schedule_clock_scope") == "native_login" else None),
                recovery=dict(ok=last.get("ok") is True, machine=machine if owner == machine else None,
                              member=member(request), pause=digest(request.get("pause_id")),
                              original=digest(original.get("id")), profile=digest(request.get("profile")),
                              trigger=fingerprint(previous_failure, member(request)),
                              source_conflict=bool(last.get("source_conflict")),
                              location_binding=digest(upstream_controls.incident_location(original)),
                              scope=request.get("pause_scope") if request.get("pause_scope") in ("native", "profile", "account") else (
                                  "machine" if not request.get("pause_scope") else None),
                              operation=digest(request.get("operation_id")),
                              login_operation=digest(last.get("reauthorization_operation_id")),
                              observed_at=evidence.timestamp(last.get("reading_observed_at")),
                              completed_at=evidence.timestamp(last.get("observed_at"))))


def source_findings(current, report, baseline):
    """A peer reading cannot stand in for recovery on the selected machine."""
    previous = (baseline or {}).get("source_incident") or {}
    member = previous.get("member") or current.get("member")
    findings = []

    def flag(reason):
        findings.append({"reason": reason, "member": member})

    if not current.get("checked_at") or not current.get("member") or current.get("unavailable"):
        flag("source_unverified")
    if current.get("active") or current.get("blocked"):
        flag("source_not_available")
    if (current.get("scope") == "account"
            and current.get("machine") != (report.get("incident") or {}).get("management_machine")):
        flag("original_source_unverified")
    if current.get("pause"):
        flag("source_paused")
        if (current.get("trigger") != current.get("member")
                or current.get("scope") == "account" and not current.get("operation")):
            flag("source_trigger_unverified")
    if not baseline:
        if not current.get("pause") and not current.get("unavailable"):
            flag("source_pause_not_found")
        return findings
    if (not previous.get("pause") or not previous.get("checked_at")
            or not previous.get("member") or previous.get("trigger") != member
            or previous.get("scope") == "account" and (not previous.get("operation")
                or previous.get("machine") != (baseline.get("incident") or {}).get("management_machine"))):
        flag("source_baseline_unverified")
        return findings
    if (not previous.get("host") or not previous.get("machine") or not previous.get("scope")
            or any(previous.get(k) != current.get(k) for k in ("host", "machine", "scope", "member", "profile"))
            or previous.get("source_kind", current["source_kind"]) != current["source_kind"]
            or not report["accounts"].get(member, {}).get("active")):
        flag("original_source_unverified")
        return findings
    receipt = current["recovery"]
    if (not receipt["ok"] or receipt["original"] != previous["pause"] or receipt["trigger"] != member
            or receipt["source_conflict"]
            or (previous.get("location_binding") and receipt["location_binding"] != previous["location_binding"])
            or any(receipt[k] != previous[k] for k in ("machine", "member", "scope", "profile", "operation", "pause"))):
        flag("original_source_recovery_unverified")
    reading, saved = receipt["observed_at"], current["saved_at"]
    completed, checked = receipt["completed_at"], current["checked_at"]
    pending = previous.get("pending_login_operation")
    if pending or previous.get("pending_reading_at"):
        fresh = (previous.get("scope") == "account" and pending and pending == receipt.get("login_operation")
                 and reading and reading == previous.get("pending_reading_at")
                 and (previous.get("saved_at") or 0) <= reading <= previous["checked_at"])
    else:
        fresh = reading and max(previous["checked_at"], previous.get("saved_at") or 0) < reading
    if (not all((fresh, saved, completed, checked)) or not previous["checked_at"] < completed <= checked
            or not reading <= completed or not reading <= saved <= checked):
        flag("source_reading_unverified")
    return findings


def read_source(args, baseline=None):
    account = getattr(args, "account_hold", None)
    scope = "account" if account else "native" if args.native_hold else "profile" if args.profile_hold else None
    selection_profile = account or args.profile_hold or ""
    params = {"machine": args.source_machine}
    if scope:
        params["pause_scope"] = scope
    if selection_profile:
        params["profile"] = selection_profile
    try:
        status = read(args.port, "quota-recovery/incident?" + urlencode(params))
        current = source_incident(status, args.source_machine, scope, selection_profile)
        original = (baseline or {}).get("source_incident") or {}
        receipt = current["recovery"]
        if (scope or current["pause"] or current["active"] or not original.get("profile")
                or not receipt["ok"] or receipt["scope"] != "machine"
                or receipt["pause"] != original.get("pause") or receipt["profile"] != original["profile"]
                or current["host"] != original.get("host")):
            return current
        # A released shared card describes the default login. Read the exact
        # profile from the successful receipt without changing that card.
        from agent_monitor.quota import quota_recovery
        last = status["last_recovery"]
        profile = last["request"]["profile"]
        selection = original.get("source_kind")
        if receipt["operation"]:
            # A bound operation is exclusive to Monitor, even for reports
            # captured before source_kind. A directory name alone is not.
            if receipt["operation"] != original.get("operation") or selection not in (None, "account"):
                raise ValueError()
            quota_recovery.validate_request(last["request"])
            selection = "account"
        elif "source_kind" not in original and not profile.startswith("monitor-"):
            selection = "profile"
        if selection not in ("account", "profile"):
            raise ValueError()
        if last.get("automatic") is True and selection != "profile":
            raise ValueError()
        quota_recovery.validate_selection(profile, selection)
        params.update(pause_scope=selection, profile=profile)
        selected = source_incident(read(args.port, "quota-recovery/incident?" + urlencode(params)),
                                   args.source_machine, selection, profile)
        if (selected["host"] != current["host"] or not current["checked_at"]
                or not selected["checked_at"] or selected["checked_at"] < current["checked_at"]):
            raise ValueError()
        return dict(current, member=selected["member"], profile=selected["profile"], source_kind=selected["source_kind"],
                    saved_at=selected["saved_at"], checked_at=selected["checked_at"],
                    scheduled_at=selected["scheduled_at"], interval_seconds=selected["interval_seconds"],
                    current_interval_seconds=selected["current_interval_seconds"], schedule_checked_at=selected["schedule_checked_at"],
                    schedule_clock_scope=selected["schedule_clock_scope"],
                    blocked=bool(selected["active"] or selected["pause"] or selected["blocked"]))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, HTTPException):
        return {"machine": args.source_machine, "scope": scope or "machine",
                "profile": evidence.scheduled_source_id(selection_profile) if selection_profile else None,
                "unavailable": True}


def hub_source_update(overview, source, management_machine):
    """Use the admitted row for the original device/login even when a peer wins the balance."""
    sync = overview.get("sync") or {}
    if not (isinstance(sync.get("quota_refresh"), dict)
            and any(row.get("this_machine") is True and row.get("name") == management_machine
                    for row in sync.get("machines", []))):
        return None
    members = overview["rate_limits"]["codex"]["accounts"]
    for member in members:
        if key(member) != source.get("member"):
            continue
        if source.get("scope") == "account":
            # A managed check is not a scheduled login. Only the original
            # owner's active observation for that registration can attest it.
            observation = member.get("quota_observation") or {}
            if (member.get("reading_from") == management_machine == source.get("machine")
                    and observation.get("source") == "active_query" and member.get("account_profile")
                    and evidence.scheduled_source_id(member["account_profile"]) == source.get("profile")):
                return observation
            return None
        matches = [row for row in member.get("quota_updates", [])
                 if row.get("machine") == source.get("machine")
                 and (evidence.scheduled_source_id(row["profile"]) if row.get("profile") else None) == source.get("profile")]
        if len(matches) == 1:
            return matches[0]
    return None


def source_selection(source):
    selection = {k: source.get(k) for k in ("machine", "host", "scope", "profile", "member", "pause")}
    if source.get("scope") == "account":
        selection["operation"] = source.get("operation")
    return selection


def _schedule_clock(source):
    # An older native source could report a sibling's machine tick. It
    # remains a valid witness for recovery and readings, but not timing.
    if not source.get("profile") and source.get("schedule_clock_scope") != "native_login":
        return None
    return source.get("schedule_checked_at")


def incident_progress(report, baseline, checkpoints=()):
    previous = (baseline or {}).get("source_incident") or {}
    source = report.get("source_incident") or {}
    original = (baseline or report)["accounts"]
    owed = sorted(k for k, row in original.items() if row["active"] and row["pending"])
    outstanding = (set(report["outstanding"]) | set(report["missing"])) if baseline else set(owed)
    origin = previous or source
    result = dict(member=origin.get("member"), scope=origin.get("scope"), pause=origin.get("pause"), recovery="unverified",
                  original_pending=owed, still_outstanding=sorted(outstanding.intersection(owed)),
                  missing_original=sorted(k for k in report["missing"] if original.get(k, {}).get("active")),
                  next_cycle="unverified", due_at=None, due_bound=None, scheduled_at=None,
                  hub_recovery="unverified", hub="unverified")
    if origin.get("scope") == "account":
        result.update(next_cycle="not_applicable", hub="not_applicable")
    if not previous.get("pause"):
        result["recovery"] = "pause_recorded" if not baseline and source.get("pause") else "no_source_baseline"
        return result
    # Re-evaluate each checkpoint against the original event. An unrelated successful
    # receipt or a new event on the same machine cannot supply a historical witness.
    points = []
    candidates = [*checkpoints, report]
    for point in candidates:
        observed = point.get("source_incident") or {}
        if (observed and (point.get("incident") or {}).get("management_machine")
                == (baseline.get("incident") or {}).get("management_machine")
                and not source_findings(observed, point, baseline)):
            points.append((point, observed))
    if source.get("unavailable"):
        mismatched = (source.get("machine") != previous.get("machine") or
                      (source.get("scope") and source["scope"] != previous.get("scope")) or
                      (source.get("scope") in ("profile", "account") and source.get("profile") != previous.get("profile")))
    else:
        mismatched = any(source.get(k) != previous.get(k) for k in ("machine", "host", "scope", "profile", "member"))
    if not points or mismatched:
        return result
    result["recovery"] = "confirmed" if points[-1][0] is report else "confirmed_at_checkpoint"
    original_selection = source_selection(previous)
    # A source can prove its own save even if that checkpoint observed a
    # different login at the Hub. Keep the two witnesses independent.
    hub_times = {point.get("hub_source_observed_at") for point in candidates
                 if point.get("hub_source_selection") == original_selection
                 and (point.get("incident") or {}).get("management_machine")
                 == (baseline.get("incident") or {}).get("management_machine")}
    if points[-1][1]["recovery"]["observed_at"] in hub_times:
        result["hub_recovery"] = "confirmed"
    if result["next_cycle"] == "not_applicable":
        return result
    # A checkpoint can attest a reading indefinitely. A deadline also needs the
    # scheduler configuration and enrollment on this owner at the current check.
    interval = source.get("current_interval_seconds") if points[-1][0] is report else None
    current_clock = _schedule_clock(source)
    can_date = (type(interval) is int and interval > 0 and type(current_clock) in (int, float)
                and 0 < current_clock <= source["checked_at"])
    policies = [previous, *(observed for _, observed in points)]
    stable = can_date and all(point.get("current_interval_seconds") == interval
                              and point.get("interval_seconds") == interval for point in policies)
    elapsed_bound = None
    earliest = None
    for point, observed in sorted(points, key=lambda pair: pair[0]["time"]):
        recovered = observed["recovery"]["observed_at"]
        if point is not report and recovered != points[-1][1]["recovery"]["observed_at"]:
            continue
        clock = _schedule_clock(observed)
        # A newer manual check can invalidate a forecast. Keep an older
        # deadline only if its expiry was witnessed before the newer tick.
        if (stable and point is not report and not source.get("profile") and clock != current_clock
                and type(clock) in (int, float) and clock + interval > min(observed["checked_at"], current_clock)):
            clock = None
        if stable and type(clock) in (int, float) and 0 < clock <= observed["checked_at"]:
            expires = clock + interval
            if clock <= observed["recovery"]["completed_at"] and result["due_at"] is None:
                result["due_at"] = expires
                result["due_bound"] = "exact"
            elif expires <= source["checked_at"]:
                elapsed_bound = expires if elapsed_bound is None else min(elapsed_bound, expires)
            before_clock = _schedule_clock(previous)
            if (previous.get("interval_seconds") == interval and type(before_clock) in (int, float)
                    and 0 < before_clock <= previous["checked_at"] and before_clock <= clock):
                earliest = before_clock + interval
        scheduled = observed.get("scheduled_at")
        if scheduled and recovered < scheduled == observed["saved_at"] <= observed["checked_at"]:
            if result["scheduled_at"] is None or scheduled < result["scheduled_at"]:
                result["scheduled_at"] = scheduled
    if result["scheduled_at"] is not None:
        result["next_cycle"] = "confirmed"
        # The owner and Hub may be sampled on different runs as propagation catches up.
        if result["scheduled_at"] in hub_times:
            result["hub"] = "confirmed"
    else:
        if can_date and not stable:
            # An edit has no effective timestamp in these reports. If already due,
            # the owner's check establishes an upper bound, not the historical deadline.
            current_due = current_clock + interval
            if current_due <= source["checked_at"]:
                result.update(due_at=source["checked_at"], due_bound="latest")
            elif (current_clock <= source["recovery"]["completed_at"]
                  and all(type(point.get("current_interval_seconds")) is int
                          and point["current_interval_seconds"] >= interval for point in policies)
                  and source["checked_at"] < current_due):
                result.update(due_at=current_due, due_bound="earliest")
        if result["due_at"] is None:
            if earliest and source["checked_at"] < earliest:
                result.update(due_at=earliest, due_bound="earliest")
            elif elapsed_bound:
                result.update(due_at=elapsed_bound, due_bound="latest")
        if result["due_at"] is not None:
            result["next_cycle"] = "not_due" if source["checked_at"] < result["due_at"] else "due_unverified"
    return result


def print_progress(progress, machine, overview):
    member = (progress["member"] or "unknown")[:12]
    recovery = {"pause_recorded": "pause recorded; retain this report before recovery",
                "no_source_baseline": "original source baseline missing",
                "confirmed_at_checkpoint": "recovery and saved reading confirmed in an earlier checkpoint",
                "confirmed": "original recovery and saved reading confirmed",
                "unverified": "original recovery and saved reading unverified"}[progress["recovery"]]
    pause = (progress["pause"] or "unknown")[:12]
    print(f"Original source {machine}, {progress['scope'] or 'unknown'} pause {pause}, member {member}: {recovery}.")
    outstanding = ", ".join(k[:12] for k in progress["still_outstanding"]) or "none"
    print(f"Original updates: {len(progress['original_pending'])} needed; still outstanding: {outstanding}.")
    if progress["missing_original"]:
        print("Original members now missing or inactive:", ", ".join(k[:12] for k in progress["missing_original"]))
    def utc(stamp):
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    cycle = progress["next_cycle"]
    if cycle == "not_applicable":
        print("This managed account check is manual. It has no separate collection interval.")
    elif cycle == "confirmed":
        print(f"Next automatic reading confirmed on {machine} at {utc(progress['scheduled_at'])}.")
    elif cycle == "not_due":
        print(f"The original source's next interval cannot expire before {utc(progress['due_at'])}. Wait for normal collection.")
    elif cycle == "due_unverified":
        print(f"The original source's interval expired by {utc(progress['due_at'])}. No later scheduled reading verified. Check Collection.")
    else:
        print("Next automatic reading unverified. Check the original source baseline, enrollment and interval in Collection.")
    scheduled = f"; scheduled reading: {progress['hub']}" if cycle != "not_applicable" else ""
    print(f"Hub receipt of the recovery reading: {progress['hub_recovery']}{scheduled}. "
          "In Overview open the original member's "
          f"reading time and compare the {machine} source and timestamp. Verify the visible row in the browser.")
    if sys.stdout.isatty():
        for row in overview["rate_limits"]["codex"]["accounts"]:
            if key(row) == progress["member"]:
                filters = urlencode({"quota_provider": "codex", "quota_search": row["account_label"] + " " + row["account_id"]})
                print(f"Open on the affected dashboard: /?{filters}#quota-explorer")
                break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=39001)
    parser.add_argument("--machine", action="append", default=[], help="Also check this device's discovered profiles")
    parser.add_argument("--baseline", type=Path, help="Earlier --json output with the same devices")
    parser.add_argument("--checkpoint", action="append", default=[], type=Path,
                        help="Intermediate --json observation with the same devices. Requires --baseline. Repeatable.")
    parser.add_argument("--incident", action="store_true",
                        help="Also verify the Hub's saved pause, triggering operation and last send batch (no sync or provider request)")
    parser.add_argument("--source-machine", metavar="NAME",
                        help="With --incident capture this machine's pause before recovery, then use --baseline to check the original receipt and saved reading")
    hold = parser.add_mutually_exclusive_group()
    hold.add_argument("--native-hold", action="store_true", help="Select the native account hold on --source-machine")
    hold.add_argument("--profile-hold", metavar="PROFILE", help="Select this discovered account hold on --source-machine")
    hold.add_argument("--account-hold", metavar="ID", help="Select a managed account by its Accounts page ID on the management machine")
    parser.add_argument("--json", action="store_true", help="Emit pseudonymous evidence for a later comparison")
    args = parser.parse_args()
    if (args.native_hold or args.profile_hold is not None or args.account_hold is not None) and not args.source_machine:
        parser.error("An account hold needs --source-machine NAME")
    if args.source_machine is not None and (not args.source_machine.strip() or not args.incident):
        parser.error("Use --incident --source-machine NAME to compare a source with the Hub")
    if args.profile_hold is not None and not args.profile_hold.strip():
        parser.error("--profile-hold needs a profile name")
    if args.account_hold is not None:
        from agent_monitor.quota import quota_recovery
        args.account_hold = "monitor-" + args.account_hold.removeprefix("monitor-")
        try:
            quota_recovery.validate_selection(args.account_hold, "account")
        except ValueError:
            parser.error("--account-hold needs a managed account ID from Accounts")
    try:
        previous = json.loads(args.baseline.read_text()) if args.baseline else None
        if previous and "source_incident" in previous and not args.source_machine:
            parser.error("Repeat --incident --source-machine NAME and the original hold selection")
        checkpoints = [json.loads(path.read_text()) for path in args.checkpoint]
        machines = {m: read(args.port, "quota-settings?" + urlencode({"machine": m})) for m in set(args.machine)}
        overview = read(args.port, "overview/observed?sync=0")
        report = inspect(overview, machines, previous, checkpoints)
        findings = []
        source_problems = []
        if args.incident or previous and "incident" in previous:
            incident = read(args.port, "codex-accounts/receipts")
            findings = incident_findings(incident, report, (previous or {}).get("incident"))
            report["incident"] = incident
            if args.source_machine:
                report["source_incident"] = read_source(args, previous)
                original_source = (previous or {}).get("source_incident") or report["source_incident"]
                report["hub_source_selection"] = source_selection(original_source)
                admitted = hub_source_update(overview, original_source, incident["management_machine"]) or {}
                report["hub_source_observed_at"] = evidence.timestamp(admitted.get("observed_at"))
                report["hub_source_interval_seconds"] = admitted.get("interval_seconds")
                source_problems = source_findings(report["source_incident"], report, previous)
                findings.extend(source_problems)
            report["incident_findings"] = findings
            if args.source_machine:
                progress = incident_progress(report, previous, checkpoints)
                report["incident_progress"] = progress
                if (progress["scope"] == "account" and progress["recovery"] in ("confirmed", "confirmed_at_checkpoint")
                        and progress["hub_recovery"] != "confirmed"):
                    findings.append({"member": progress["member"], "reason": "managed_reading_unverified_at_hub"})
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, OSError, HTTPException):
        print("Cannot verify quota. Check the local dashboard, device selection, baseline and any intermediate snapshots.", file=sys.stderr)
        return 2
    accounts = report["accounts"]
    pending = sum(bool(item["pending"]) for item in accounts.values())
    uncertain = len(report["missing"]) + len(report["unassigned"]) + sum(item["unknown"] for item in accounts.values())
    affected = sum(bool(item["issues"]) for item in accounts.values())
    if args.json:
        print(json.dumps(report, allow_nan=False, sort_keys=True))
    else:
        if args.source_machine:
            progress = report["incident_progress"]
            print_progress(progress, args.source_machine, overview)
            if progress["scope"] != "account" and progress["recovery"] in ("pause_recorded", "confirmed"):
                source = report["source_incident"]
                current = source.get("current_interval_seconds")
                saved = source.get("interval_seconds")
                admitted = report.get("hub_source_interval_seconds")
                if type(current) is int and current > 0 and any(
                        type(value) is int and value != current for value in (saved, admitted)):
                    print(f"Current interval on {args.source_machine}: {current}s. "
                          f"Last saved source interval: {saved or 'unverified'}. "
                          f"Hub snapshot interval for this login: {admitted or 'unverified'}.")
        print(f"Codex overview: {len(accounts)} accounts, {pending} pending after use, task exit, reset or scheduled interval, "
              f"{uncertain} unverified, {affected} with source issues.")
        if previous and any("sources" not in item for item in previous["accounts"].values()):
            print("Earlier snapshot lacks source lists. Only member coverage can be compared.")
        if previous:
            earlier = previous["accounts"].values()
            periodic_count = sum(item.get("pending") == "periodic" for item in earlier)
            source_count = sum(bool(item.get("issues")) for item in earlier)
            print(f"Baseline recorded {periodic_count} members awaiting a periodic reading; "
                  f"{source_count} had source issues.")
            print(f"Original updates not verified by these snapshots: {len(report['outstanding'])}. Missing or inactive: {len(report['missing'])}.")
        for source in report["unassigned"]:
            print(source, "unverified source")
        for account in report["missing"]:
            print(account[:12], "missing or inactive")
        for account, item in accounts.items():
            status = item["pending"] or ("no outstanding use" if item["active"] else "inactive")
            if status == "after_use":
                status = "reading needed after use or recorded task exit"
            if status == "periodic":
                seen = item["observed_at"]
                age = f"last valid reading {int((report['time'] - seen) // 60)} min ago" if seen else "no verified reading"
                status = f"periodic reading overdue ({age})"
            if item["managed_interval"] == "no selected source":
                status = "reading after use or recorded task exit not verified"
            if item["managed_interval"]:
                status += " (managed check: " + item["managed_interval"] + ")"
            if account in report["outstanding"]:
                status += " (original update not verified)"
            if item["unknown"]:
                status += " (unverified)"
            failures = ", ".join(f"{machine} {state}" for machine, state in item["issues"])
            print(account[:12], status, failures)
        if "incident" in report:
            items = incident["items"]
            sent = sum(r["message"] == "succeeded" for r in items)
            print(incident["management_machine"], f"latest batch: {sent}/{len(items)} sent." if items else "No saved send batch.")
            if report.get("send_recovery"):
                progress = report["send_recovery"]
                explanation = {
                    "released": "Pause released. No separate test recorded.",
                    "succeeded": "Separate test sent and quota observed. The original batch still records the failure.",
                    "sent_quota_unverified": "Separate test sent. Verify the quota reading without resending.",
                    "failed": "Separate test failed. Check the new failure in Accounts.",
                    "unknown": "Send outcome unknown. Check the original receipt before any further action.",
                    "not_sent": "No new send confirmed. Check the test status in Accounts.",
                    "unverified": "Recovery not verified. Check the original account, operation, pause and batch.",
                }
                message = explanation[progress["state"]]
                original = (previous["incident"].get("origin") or {})
                if original.get("pre_send_quota") and progress["state"] != "unverified":
                    message = "Quota check recovered without sending. " + message
                print((progress["member"] or "unknown")[:12], message)
            if not args.source_machine:
                print("Hub receipts only. Add --source-machine NAME before recovery to record a separate device pause.")
            else:
                source = report["source_incident"]
                if source.get("unavailable"):
                    print(args.source_machine, "source status unavailable. Check the device's recovery card and version.")
                elif not previous:
                    print(args.source_machine, "source pause recorded." if source["pause"] else
                          "no pause in this scope. Check the selected machine and account hold before recovery.")
                elif source_problems:
                    print(args.source_machine, "source recovery unverified. Check the original device, event, member and saved reading.")
                else:
                    print(args.source_machine, "original recovery and a saved source reading confirmed.")
            for finding in findings:
                print((finding["member"] or (args.source_machine if finding in source_problems else "Hub"))[:12], finding["reason"])
            if not args.source_machine:
                print("Check original receipts in Accounts and the next automatic run in Collection separately.")
        else:
            print("Member coverage only. Use --incident to check the originating action and last send batch.")
        if pending or uncertain or affected or report["outstanding"]:
            print("Check reading times and sources in Overview and Collection. Pending can include the normal wait.")
    progress = report.get("incident_progress") or {}
    cycle_missing = progress.get("next_cycle") == "due_unverified"
    hub_missing = (progress.get("next_cycle") == "confirmed" and progress["hub"] != "confirmed"
                   and isinstance((overview.get("sync") or {}).get("quota_refresh"), dict))
    return int(bool(pending or uncertain or affected or findings or report["outstanding"] or cycle_missing or hub_missing))


if __name__ == "__main__":
    sys.exit(main())
