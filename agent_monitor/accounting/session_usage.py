"""Read-side account attribution from retained usage and observed session identity.

No account is inferred from today's login. The daily rollup remains independent
of account identity; this projection is only requested for account queries.
"""
import json
from collections import defaultdict
from datetime import datetime, time

from agent_monitor.contracts.calendar import BUCKET_TIMEZONE, calendar_date_bounds
from agent_monitor.contracts.project import canonical_project
from agent_monitor.contracts.session import SessionIndex
from .usage_buckets import _add_entry_to_bucket, _empty_bucket, _cost_units

UNKNOWN_ACCOUNT = "unknown"


def account_key(agent_id, account):
    if not isinstance(account, dict) or not account.get("account_id"):
        return UNKNOWN_ACCOUNT
    return json.dumps([agent_id, account.get("name") or "", account["account_id"]],
                      ensure_ascii=False, separators=(",", ":"))


def entry_account(entry, index):
    return account_key(entry.agent_id, index.metadata.get(
        (entry.agent_id, entry.session_id), {}).get("account"))


def datetime_window(time_range):
    if time_range is None:
        return None
    start, end = calendar_date_bounds(time_range)
    return (datetime.combine(start, time.min, BUCKET_TIMEZONE),
            datetime.combine(end, time.max, BUCKET_TIMEZONE))


def daily_rows(entries, machine, time_range=None, aliases=None):
    index = SessionIndex(getattr(entries, "session_metadata", ()))
    bounds = calendar_date_bounds(time_range) if time_range is not None else None
    buckets, costs = defaultdict(_empty_bucket), defaultdict(int)
    for entry in entries:
        day = entry.timestamp.astimezone(BUCKET_TIMEZONE).date()
        if bounds and not bounds[0] <= day <= bounds[1]:
            continue
        key = (day.isoformat(), entry.agent_id, canonical_project(entry.project, aliases),
               entry.model, entry_account(entry, index))
        _add_entry_to_bucket(buckets[key], entry)
        if entry.cost_usd is not None:
            costs[key] += _cost_units(entry.cost_usd)
    return [dict(zip(("date", "agent_id", "project", "model", "account"), key),
                 **{**bucket, "cost_usd": costs[key] / (1 << 1074)}, host=machine,
                 _totals_source="retained_session_usage") for key, bucket in buckets.items()]
