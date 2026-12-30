"""Conditional evidence shared over the installed Hub's existing snapshot channel."""
from functools import lru_cache
import hashlib
import json
import math
import re
import subprocess
import time
from pathlib import Path

from agent_monitor import hub_config
from agent_monitor.cli.export import QUOTA_COVERAGE_ENV as OFFER_ENV
from agent_monitor.paths import PROJECT_ROOT
from agent_monitor.quota import quota_applicability
from agent_monitor.quota.quota_messages import write_message
from parsers.accounts import quota_identity


FILE = "quota-peer-coverage.json"
MAX_BYTES = 32768


def identity(account_id, label):
    if not all(isinstance(value, str) and value.strip() for value in (account_id, label)):
        return None
    return hashlib.sha256(quota_identity("codex", account_id, label.casefold()).encode()).hexdigest()


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _entry(block, now, interval):
    evidence = quota_applicability.observation(block.get("quota_observation"))
    if quota_applicability.codex_observation_rank(block) != 1 or not evidence:
        return None
    observed = quota_applicability.timestamp(evidence["observed_at"])
    if observed is None or observed > now:
        return None
    # Carry the earliest known reset. A newer incomplete reading invalidates
    # an older one; it cannot provide coverage on its own.
    resets = [w["resets_at"] for w in quota_applicability.additional_windows(block)]
    for prefix in ("five_hour", "seven_day"):
        used = block.get(prefix + "_pct")
        if used is None:
            continue
        reset = block.get(prefix + "_resets_at")
        if not _number(used) or not 0 <= used <= 100 or not _number(reset):
            return observed, observed
        resets.append(reset)
    end = min(observed + interval, *resets) if resets else observed
    return observed, end


def offers(admitted, pins, interval, now=None):
    """Send only the recipient's own identities and only facts held by a peer."""
    now = time.time() if now is None else now
    known, readings = {}, {}
    for current in admitted:
        name = current.host
        if pins.get(name) != current.meta["source_host_identity"]:
            continue
        local = known[name] = set()
        native = current.meta["rate_limits"].get("codex")
        if not isinstance(native, dict):
            continue
        managed = native.get("managed_accounts")
        for block in [native, *(managed if isinstance(managed, list) else [])]:
            if not isinstance(block, dict):
                continue
            key = identity(block.get("account_id"), block.get("account_label"))
            policy = block.get("quota_update")
            if not key or block.get("signed_out") or isinstance(policy, dict) and policy.get("disabled"):
                continue
            local.add(key)
            entry = _entry(block, now, interval)
            if entry:
                readings.setdefault(key, []).append((*entry, name))
    result = {}
    for name, identities in known.items():
        entries = {}
        for key in sorted(identities):
            candidates = readings.get(key, ())
            newest = max((row[0] for row in candidates), default=None)
            latest = [row for row in candidates if row[0] == newest]
            if latest and any(row[2] != name for row in latest):
                until = min(row[1] for row in latest)
                if now < until:
                    entries[key] = [newest, until]
        offer = json.dumps({"target": pins[name], "readings": entries}, separators=(",", ":"))
        if len(offer) <= MAX_BYTES:
            result[name] = offer
    return result


def receive(offer, expected_identity=None, root=None):
    """An optional hint must never prevent collection or change provider state."""
    if not isinstance(offer, str) or len(offer) > MAX_BYTES or not hub_config.account_quota_coordination():
        return
    try:
        expected_identity = expected_identity or _host_identity()
        payload = json.loads(offer)
        if (not isinstance(payload, dict) or set(payload) != {"target", "readings"}
                or expected_identity != payload["target"] or not isinstance(payload["readings"], dict)):
            return
        if any(not re.fullmatch(r"[a-f0-9]{64}", key) or not isinstance(pair, list)
               or len(pair) != 2 or not all(_number(value) for value in pair)
               for key, pair in payload["readings"].items()):
            return
        path = Path(root or PROJECT_ROOT) / "state" / FILE
        try:
            if json.loads(path.read_text()) == payload:
                return
        except (OSError, ValueError):
            pass
        write_message(path, payload)
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        return


@lru_cache(maxsize=1)
def _host_identity():
    from agent_monitor.snapshots.generation import self_certified_host_identity
    return self_certified_host_identity()


def current_coverage(pair, *, last_used_at=None, coverage_required_after=None, now=None):
    """The shared decision for scheduling and for displaying a saved receipt."""
    if not isinstance(pair, dict):
        return None
    observed, until = pair.get("observed_at"), pair.get("valid_until")
    now = time.time() if now is None else now
    if not _number(observed) or not _number(until) or not 0 < observed <= now < until:
        return None
    for value in (last_used_at, coverage_required_after):
        if value is not None:
            required = quota_applicability.timestamp(value)
            if required is None or observed < required:
                return None
    return {"observed_at": observed, "valid_until": until}


def coverage(root, account_id, label, *, last_used_at, interval_seconds, now=None,
             coverage_required_after=None, local_readings=()):
    """A valid peer observation can only suppress an already authorized auto read."""
    if not hub_config.account_quota_coordination():
        return None
    try:
        payload = json.loads((Path(root) / "state" / FILE).read_text())
        key = identity(account_id, label)
        observed, until = payload["readings"][key]
        if payload.get("target") != _host_identity():
            return None
        return local_coverage({"observed_at": observed, "valid_until": until}, account_id, label,
                              interval_seconds=interval_seconds, last_used_at=last_used_at,
                              coverage_required_after=coverage_required_after, local_readings=local_readings, now=now)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        return None


def local_coverage(pair, account_id, label, *, interval_seconds, last_used_at=None,
                   coverage_required_after=None, local_readings=(), now=None):
    """Apply current local evidence to an offered or previously adopted peer reading."""
    now = time.time() if now is None else now
    if not current_coverage(pair, now=now):
        return None
    key = identity(account_id, label)
    observed, until = pair["observed_at"], pair["valid_until"]
    until = min(until, observed + interval_seconds)
    for block in local_readings:
        if not isinstance(block, dict) or identity(block.get("account_id"), block.get("account_label")) != key:
            continue
        local = _entry(block, now, interval_seconds)
        if local and local[0] > observed:
            return None
        if local and local[0] == observed:
            # The Hub also takes the earliest bound among equal observations.
            until = min(until, local[1])
        if local and any(_number(reset) and observed < reset <= now
                         for reset in (block.get("five_hour_resets_at"), block.get("seven_day_resets_at"),
                                       *(w["resets_at"] for w in quota_applicability.additional_windows(block)))):
            return None
    return current_coverage({"observed_at": observed, "valid_until": until}, now=now,
                            last_used_at=last_used_at, coverage_required_after=coverage_required_after)
