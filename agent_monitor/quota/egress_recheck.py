"""One owner-local opportunity after a revoked automatic quota batch.

Exported readings can arrive late or be copied between profiles. Only this
machine's original, pre-dispatch rejection can issue a new opportunity.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import time

from agent_monitor import diagnostics, file_io, hub_config
from agent_monitor.accounts import claude_oauth
from agent_monitor.network import automatic_egress
from agent_monitor.quota import quota_applicability, quota_messages, quota_refresh
from parsers import accounts


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def diagnostic(block):
    """Small, portable facts for the overview, collection and operator report."""
    facts = {}
    skip = block.get("refresh_skip")
    if isinstance(skip, dict) and skip.get("reason") in ("china", "unknown", "route_changed"):
        item = dict(reason=skip["reason"], dispatch="not_started" if skip.get("dispatch") == "not_started" else "unknown")
        stage = skip.get("reader_stage")
        if ((stage in ("initial_check", "preparation") and item["dispatch"] == "not_started")
                or (stage == "after_start" and item["dispatch"] == "unknown")):
            item["reader_stage"] = stage
        if skip.get("guard_reason") in ("automatic_route_changed", "automatic_admission_expired",
                                        "automatic_route_unobserved", "automatic_admission_missing"):
            item["guard_reason"] = skip["guard_reason"]
        if skip.get("network_change") in automatic_egress.CHANGE_CATEGORIES:
            item["network_change"] = skip["network_change"]
        facts["refresh_skip"] = item
    receipt = block.get("egress_recheck")
    if (isinstance(receipt, dict) and quota_applicability.timestamp(receipt.get("triggered_at"))
            and receipt.get("outcome") in ("pending", "unconfirmed", "not_run", "admitted", "china", "unknown", "route_changed")):
        item = {key: receipt[key] for key in ("triggered_at", "eligible_at", "expires_at", "checked_at", "observed_at")
                if quota_applicability.timestamp(receipt.get(key)) is not None}
        item["outcome"] = receipt["outcome"]
        if item["outcome"] == "pending" and time.time() >= (quota_applicability.timestamp(item.get("expires_at")) or 0):
            item["outcome"] = "unconfirmed"
        if receipt.get("network_change") in automatic_egress.CHANGE_CATEGORIES:
            item["network_change"] = receipt["network_change"]
        facts["egress_recheck"] = item
    return facts


def preserve_receipt(target, *sources):
    """Keep the latest conclusion on the same source, independently of reading time."""
    def rank(check):
        status = {"pending": 0, "unconfirmed": 1, "not_run": 2}.get(check.get("outcome"), 3)
        return quota_applicability.timestamp(check.get("triggered_at")) or 0, status

    checks = [row["egress_recheck"] for row in sources if isinstance(row.get("egress_recheck"), dict)]
    if checks:
        latest = max(checks, key=rank)
        if latest.get("outcome") != "pending" or latest.get("triggered_at") == (target.get("refresh_skip") or {}).get("checked_at"):
            target["egress_recheck"] = latest


def reconcile(root, result):
    """A copied skip, an interrupted claim or a failed save isn't a promise."""
    rows = [*result.values(), *((result.get("codex") or {}).get("managed_accounts") or [])]
    pending = [row for row in rows if ((row or {}).get("egress_recheck") or {}).get("outcome") == "pending"]
    if not pending:
        return
    try:
        opportunity = _read(Path(root) / "state/quota-egress-recheck.json").get("pending")
    except OSError:
        opportunity = None
    for row in pending:
        check = row["egress_recheck"]
        if (not isinstance(opportunity, dict) or opportunity.get("triggered_at") != check.get("triggered_at")
                or time.time() >= (quota_applicability.timestamp(check.get("expires_at")) or 0)):
            row["egress_recheck"] = dict(check, outcome="unconfirmed")


def _binding(provider, account, profile=None, home=None):
    path = (claude_oauth.metadata_path() if provider == "claude" else
            Path(home) / "auth.json" if home is not None else accounts.CODEX_AUTH)
    fields = [accounts.quota_identity(provider, account.account_id, account.label), profile, str(path.resolve())]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def shared_native_source(account, home):
    """Bind a managed read to the native member and file before dispatch."""
    source = _binding("codex", account, home=home)
    return source if source == _binding("codex", account) else None


def _read(path):
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _update(path, change):
    # Serialize only local bookkeeping, never child or network work. Use the
    # existing snapshot lock, but keep budgets out of replayable snapshots.
    with (path.parent / "quota_snapshot.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = _read(path)
        if change(state):
            quota_messages.write_message(path, state)
            file_io.fsync_directory(path.parent)
        return state


def _ready(state, now):
    pending = state.get("pending")
    if (not isinstance(pending, dict) or not isinstance(pending.get("sources"), list)
            or not isinstance(pending.get("members"), list)
            or pending.get("network_change") not in (*automatic_egress.CHANGE_CATEGORIES, "unknown")
            or type(pending.get("interval")) is not int):
        return False
    at = quota_applicability.timestamp(pending.get("triggered_at"))
    after = quota_applicability.timestamp(pending.get("eligible_at"))
    interval = min(hub_config.quota_interval(), pending["interval"])
    # An interrupted claim may have started readers without saving their
    # outcomes. Do not replace its protection with a sibling batch's claim.
    claimed = state.get("claimed")
    if isinstance(claimed, dict) and now < (quota_applicability.timestamp(claimed.get("at")) or 0) + interval:
        return False
    return bool(at and after and at + automatic_egress.PROBE_WINDOW <= after <= now < at + interval)


def _native_clocks(state):
    clocks = state.get("native") or {}
    return clocks if isinstance(clocks, dict) else {}


def _bound_time(clock, provider, account):
    at = quota_applicability.timestamp(clock.get("at"))
    if at and account and clock.get("source") == _binding(provider, account):
        return at


def _surviving_check(previous, account, now, interval):
    receipt = previous.get("egress_recheck") or {}
    if (account and receipt.get("outcome") in ("admitted", "china", "unknown", "route_changed")
            and (previous.get("account_id"), previous.get("account_label")) == (account.account_id, account.label)):
        stamp = (previous.get("refresh_skip") or {}).get("checked_at") or previous.get("refresh_attempted_at")
        at = quota_applicability.timestamp(stamp)
        if at and 0 <= now - at < interval:
            return stamp


def _held(claim, provider, account, now, interval):
    at = quota_applicability.timestamp(claim.get("at"))
    members = claim.get("members")
    return bool(at and now - at < interval and isinstance(members, list)
                and quota_refresh.account_fingerprint(provider, account) in members)


def native_check_time(root, provider, account, previous, shared, interval):
    """Read the owner's ordinary schedule without claiming a pending recheck."""
    state = _read(Path(root) / "state/quota-egress-recheck.json")
    now = time.time()
    claim = state.get("claimed")
    if isinstance(claim, dict) and _held(claim, provider, account, now, interval):
        return 0  # An interrupted check cannot establish the next ordinary deadline.
    clock = _native_clocks(state).get(provider)
    if isinstance(clock, dict):
        return _bound_time(clock, provider, account) or shared
    stamp = _surviving_check(previous, account, now, interval)
    return max(shared, quota_applicability.timestamp(stamp)) if stamp else shared


def due(root, now=None):
    """Read-only scheduler hint. The issuer's claim and dispatch checks decide."""
    current = time.time() if now is None else now
    try:
        state = _read(Path(root) / "state/quota-egress-recheck.json")
    except OSError:
        return False
    if _ready(state, current):
        return True
    return any(at and current - at >= hub_config.quota_interval()
               for row in _native_clocks(state).values() if isinstance(row, dict)
               for at in [quota_applicability.timestamp(row.get("at"))])


class Collection:
    """Shared by the two native readers and the subsequent managed pass."""

    def __init__(self, root):
        self.path = Path(root) / "state/quota-egress-recheck.json"
        self.claim = None
        self.pending = None
        self.interrupted = {}
        self.clocks = {}
        self.changed_clocks = {}
        self.only_early = False
        self.native_hold_checked = False
        self.started = time.time()
        self.interval = hub_config.quota_interval()

        def consume(state):
            if not _ready(state, self.started):
                return False
            self.claim = state.pop("pending")
            # The snapshot may still show the first skip after a crash. Do
            # not turn the old regular deadline into an immediate second send.
            state["claimed"] = dict(at=_iso(self.started), triggered_at=self.claim["triggered_at"],
                                    members=self.claim["members"])
            return True

        try:
            state = _read(self.path)
            if _ready(state, self.started):
                state = _update(self.path, consume)
            self.clocks = _native_clocks(state)
            if not self.claim and isinstance(state.get("claimed"), dict):
                self.interrupted = state["claimed"]
        except OSError as exc:
            diagnostics.monitor.record_failure("quota_egress_claim", exc)
            self.claim = None  # No durable reservation, no early dispatch.

    def held(self, provider, account):
        return _held(self.interrupted, provider, account, self.started, self.interval)

    def native_due(self, provider, account, regular, previous):
        # Rescheduling one native provider must neither shift its sibling nor
        # run this member again at the original shared tick.
        if self.held(provider, account):
            return False
        clock = self.clocks.get(provider)
        if not isinstance(clock, dict):
            # A lost local schedule must not turn a surviving early read
            # into a second send at the old machine deadline. A snapshot
            # can only postpone a regular read, never issue a recheck.
            stamp = _surviving_check(previous, account, self.started, self.interval) if regular else None
            if stamp:
                self.changed_clocks[provider] = dict(source=_binding(provider, account), at=stamp)
                return False
            return regular
        at = _bound_time(clock, provider, account)
        if not at:
            self.changed_clocks[provider] = None
            return regular
        if self.started - at < self.interval:
            return False
        self.changed_clocks[provider] = None
        return True

    def native_checked(self, provider, account, regular, block):
        if not regular and account:
            at = (block.get("refresh_skip") or {}).get("checked_at") or block.get("refresh_attempted_at")
            if at:
                self.changed_clocks[provider] = dict(source=_binding(provider, account), at=at)

    def fixed_checked(self, source, at):
        # Current enrollment can change in any subsequent collection. Never
        # reconstruct a past dispatch from the current profile or its settings.
        if source and at:
            self.changed_clocks["codex"] = dict(source=source, at=at)

    def matches(self, provider, account, previous, readings, *, profile=None, home=None):
        """Revalidate the issuer, the latest check and the continuing need."""
        if (not self.claim or not account or not previous or previous.get("query_state") != "skipped"
                or not _ready({"pending": self.claim}, time.time())):
            return False
        if _binding(provider, account, profile, home) not in self.claim["sources"]:
            return False
        skip = previous.get("refresh_skip") or {}
        if (skip.get("checked_at") != self.claim["triggered_at"] or skip.get("dispatch") != "not_started"
                or skip.get("guard_reason") != "automatic_route_changed" or skip.get("reason") != "route_changed"
                or previous.get("refresh_pause") or previous.get("refresh_failure") or previous.get("signed_out")):
            return False
        trigger = quota_applicability.timestamp(skip["checked_at"])
        identity = accounts.quota_identity(provider, account.account_id, account.label)
        if accounts.quota_identity(provider, previous.get("account_id"), previous.get("account_label")) != identity:
            return False
        for row in readings:
            if accounts.quota_identity(provider, row.get("account_id"), row.get("account_label")) != identity:
                continue
            attempt = quota_applicability.timestamp(row.get("refresh_attempted_at"))
            other = quota_applicability.timestamp((row.get("refresh_skip") or {}).get("checked_at"))
            obs = quota_applicability.observation(row.get("quota_observation"))
            observed = quota_applicability.timestamp(obs.get("observed_at")) if obs else None
            if ((attempt and (attempt >= trigger or self.started - attempt < self.interval))
                    or (other and other > trigger) or (observed and observed >= trigger)):
                return False
        return True

    def record(self, block, provider, account, batch, early, *, profile=None, home=None):
        """A recheck never issues its own successor, even after another change."""
        skip = block.get("refresh_skip")
        if skip:
            block["refresh_skip"] = {"dispatch": "unknown", **skip}
        if early:
            receipt = dict(triggered_at=self.claim["triggered_at"], network_change=self.claim["network_change"])
            if skip:
                receipt.update(outcome=skip["reason"], checked_at=skip["checked_at"])
            elif batch.checked_at:
                receipt.update(outcome="admitted", checked_at=batch.checked_at)
                obs = quota_applicability.observation(block.get("quota_observation"))
                if (block.get("query_state") == "succeeded" and not block.get("signed_out")
                        and obs and obs.get("source") == "active_query"
                        and (quota_applicability.timestamp(obs["observed_at"]) or 0) >= self.started):
                    receipt["observed_at"] = obs["observed_at"]
            else:
                receipt.update(outcome="not_run")
            block["egress_recheck"] = receipt
            return
        if (self.claim or not account or not skip or skip.get("reason") != "route_changed"
                or skip.get("dispatch") != "not_started" or skip.get("guard_reason") != "automatic_route_changed"
                or provider == "codex" and not account.label):
            return
        trigger = quota_applicability.timestamp(skip["checked_at"])
        delay = max([automatic_egress.PROBE_WINDOW] +
                    [target.get("retry_after_seconds", 0) for target in skip["targets"]])
        if delay >= self.interval:
            return
        # Both native readers can see the same rejection concurrently.
        with batch.lock:
            if self.pending is None:
                self.pending = dict(triggered_at=skip["checked_at"], network_change=skip["network_change"],
                                    eligible_at=_iso(trigger + delay), interval=self.interval, sources=[], members=[])
            if self.pending["triggered_at"] == skip["checked_at"]:
                self.pending["sources"].append(_binding(provider, account, profile, home))
                self.pending["members"].append(quota_refresh.account_fingerprint(provider, account))
                block["egress_recheck"] = dict(triggered_at=skip["checked_at"], network_change=skip["network_change"],
                                               eligible_at=self.pending["eligible_at"], expires_at=_iso(trigger + self.interval),
                                               outcome="pending")

    def complete_receipts(self, result):
        if not self.claim:
            return
        for row in [*result.values(), *((result.get("codex") or {}).get("managed_accounts") or [])]:
            receipt = (row or {}).get("egress_recheck") or {}
            if receipt.get("triggered_at") == self.claim["triggered_at"] and receipt.get("outcome") == "pending":
                row["egress_recheck"] = dict(receipt, outcome="not_run", checked_at=_iso(time.time()))

    def finish(self):
        if not self.pending and not self.changed_clocks and not self.claim:
            return

        def publish(state):
            if self.claim and (state.get("claimed") or {}).get("triggered_at") == self.claim["triggered_at"]:
                state.pop("claimed")
            if self.pending:
                # A later collector may have already published and spent its
                # opportunity while an older exporter was finishing.
                issued = quota_applicability.timestamp(state.get("issued_at")) or 0
                if quota_applicability.timestamp(self.pending["triggered_at"]) > issued:
                    state.update(issued_at=self.pending["triggered_at"], pending=self.pending)
            clocks = _native_clocks(state)
            for provider, clock in self.changed_clocks.items():
                if clocks.get(provider) == self.clocks.get(provider):
                    if clock:
                        clocks[provider] = clock
                    else:
                        clocks.pop(provider, None)
            state["native"] = clocks
            return True

        try:
            _update(self.path, publish)
        except OSError as exc:
            # The quota snapshot is already complete. Never lose usable
            # readings because optional early scheduling was unavailable.
            diagnostics.monitor.record_failure("quota_egress_save", exc)
