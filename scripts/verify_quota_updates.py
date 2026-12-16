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
from agent_monitor.quota import quota_applicability as evidence, quota_settings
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
    deadlines = []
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
    for item in updates if live else []:
        if not item.get("eligible") or item.get("native") or not item.get("profile"):
            continue
        interval = item.get("interval_seconds")
        checked = clocks[item["machine"]]
        valid_interval = type(interval) is int and interval > 0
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
    if reason:
        cycle = ("unverified" if not next_checks else
                 "due" if min(next_checks) <= now else "interval not elapsed")
    if reason and not tracked:
        # A stale reading still matters for selection, but there is no
        # scheduled update to expect on an entirely unenrolled member.
        reason = None
        unknown = True
        cycle = "no selected source"
    return dict(active=live, managed_interval=cycle, unknown=unknown, required_at=required_use,
                coverage_after=after, pending=reason,
                observed_at=observed, source=row.get("reading_from") if observed else None,
                valid_at_observation=settled_use(row, observed, observed),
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
                preflight = (in_original_batch and old.get("message") == "not_sent" and old.get("quota") == "not_read"
                             and old.get("stage") == "failed" and previous["batch"] == current["batch"])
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
            if not matched:
                flag("original_recovery_unverified", old)
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=39001)
    parser.add_argument("--machine", action="append", default=[], help="Also check this device's discovered profiles")
    parser.add_argument("--baseline", type=Path, help="Earlier --json output with the same devices")
    parser.add_argument("--checkpoint", action="append", default=[], type=Path,
                        help="Intermediate --json observation with the same devices. Requires --baseline. Repeatable.")
    parser.add_argument("--incident", action="store_true",
                        help="Also verify the Hub's saved pause, triggering operation and last send batch (no sync or provider request)")
    parser.add_argument("--json", action="store_true", help="Emit pseudonymous evidence for a later comparison")
    args = parser.parse_args()
    try:
        previous = json.loads(args.baseline.read_text()) if args.baseline else None
        checkpoints = [json.loads(path.read_text()) for path in args.checkpoint]
        machines = {m: read(args.port, "quota-settings?" + urlencode({"machine": m})) for m in set(args.machine)}
        report = inspect(read(args.port, "overview?sync=0"), machines, previous, checkpoints)
        findings = []
        if args.incident or previous and "incident" in previous:
            incident = read(args.port, "codex-accounts/receipts")
            findings = incident_findings(incident, report, (previous or {}).get("incident"))
            report.update(incident=incident, incident_findings=findings)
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
            for finding in findings:
                print((finding["member"] or "Hub")[:12], finding["reason"])
            print("Check original receipts in Accounts and the next automatic run in Collection separately.")
        else:
            print("Member coverage only. Use --incident to check the originating action and last send batch.")
        if pending or uncertain or affected or report["outstanding"]:
            print("Check reading times and sources in Overview and Collection. Pending can include the normal wait.")
    return int(bool(pending or uncertain or affected or findings or report["outstanding"]))


if __name__ == "__main__":
    sys.exit(main())
