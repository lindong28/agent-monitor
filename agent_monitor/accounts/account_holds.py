"""Read machine-local account holds and privately compare credential digests.

The account profile is the authority. Readers run under provider admission;
operator changes take the same lock, so a disable cannot race a new request.
"""

import json
import hashlib
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from parsers.accounts import quota_identity
from agent_monitor.accounts.upstream_controls import Busy, Controls
from agent_monitor.quota.codex_quota import credential_digest


def unreadable_credential_holds(state_root):
    for path in (Path(state_root) / "upstream_controls/accounts").glob("*/codex.json"):
        state = Controls(path.parent).read("codex")
        if (state.get("pause") or {}).get("id") == "unreadable":
            return True
        rejected = state.get("rejected_credentials", {})
        if not isinstance(rejected, dict) or any(not isinstance(key, str) or len(key) != 64
                or any(c not in "0123456789abcdef" for c in key) for key in rejected):
            return True
    return False


def controls(state_root, account_id, label):
    fingerprint = hashlib.sha256(quota_identity("codex", account_id, label).encode()).hexdigest()
    return Controls(Path(state_root) / "upstream_controls/accounts" / fingerprint)


def rejected_credential(state_root, auth_path, *, skip_identity=None):
    paths = list((Path(state_root) / "upstream_controls/accounts").glob("*/codex.json"))
    if not paths:
        return False
    digest = credential_digest(auth_path) if auth_path is not None else None
    if not digest:
        return False
    for path in paths:
        if path.parent.name == skip_identity:
            continue
        rejected = Controls(path.parent).read("codex").get("rejected_credentials", {})
        if isinstance(rejected, dict) and digest in rejected:
            return True
    return False


def remember_rejection(state_root, account_id, label, digest):
    """Persist the refused generation before an admitted refresh can replace it."""
    lease = controls(state_root, account_id, label).acquire("codex")
    try:
        lease.state.setdefault("rejected_credentials", {}).setdefault(digest, datetime.now(timezone.utc).isoformat())
    finally:
        lease.close()


def acquire(state_root, account_id, label, *, pause_id, replacement=False, before_probe=None, before_start=None,
            recovery_profile=None, shared_pause_id=None, before_shared_probe=None, **options):
    """Keep the shared lane authoritative while probing one account pause."""
    account = controls(state_root, account_id, label)
    shared = Controls(Path(state_root) / "upstream_controls").acquire("codex", recovery_profile=recovery_profile,
        account_preflight={"account": account.root.name, "pause_id": pause_id},
        probe_pause_id=shared_pause_id, before_probe=before_shared_probe, **options)
    try:
        local = account.acquire("codex", probe_pause_id=pause_id, upstream_lease=shared.state["active"]["id"],
            replacement=replacement, before_probe=before_probe, before_start=before_start, **options)
    except BaseException:
        if shared_pause_id:
            shared.state["pause"].pop("probe_attempt", None)
        shared.close()
        raise
    try:
        # Once this write succeeds, a crash may have followed handoff to the caller.
        del shared.state["active"]["account_preflight"]
        shared.controls._save("codex", shared.state)
    except BaseException:
        # Keep the durable preflight and its matching account marker for local repair.
        local.close(completed=False)
        shared.close(completed=False)
        raise
    return ScopedLease(local, shared)


def restore_preflight(shared, active):
    preflight = active["account_preflight"]
    fingerprint, pause_id = preflight.get("account"), preflight.get("pause_id")
    if (not re.fullmatch("[a-f0-9]{64}", str(fingerprint))
            or not re.fullmatch("[a-f0-9]{32}", str(pause_id))
            or not re.fullmatch("[a-f0-9]{32}", str(active.get("id")))):
        return False
    local = Controls(shared.root / "accounts" / fingerprint)
    try:
        handle = local._lock("codex", threading.Event(), 0)
    except Busy:
        return False
    with handle:
        state = local.read("codex")
        if (state.get("pause") or {}).get("id") != pause_id:
            return False
        marker = state.get("active")
        if not marker:
            return True
        if marker.get("upstream_lease") != active["id"] or not state["pause"].get("probe_attempt"):
            return False
        state.pop("active")
        state["pause"].pop("probe_attempt")
        local._save("codex", state)
        return True


def login_pause_review(record, local, shared):
    """Bind an existing double pause to the failed, unsent, pre-quota task."""
    from agent_monitor.quota.codex_quota import interrupted_login_context
    pause = shared.get("pause") or {}
    account_pause = local.get("pause") or {}
    source = pause.get("source") or {}
    if (not pause.get("id") or account_pause.get("shared_pause_id") != pause["id"]
            or pause.get("probe_attempt") or shared.get("active")
            or source.get("profile_id") != record.get("id") or pause.get("reason") != "operationFailed"):
        return None
    projected = {**shared, "acknowledgements": {record["id"]: pause}}
    projected.pop("pause")
    if not interrupted_login_context(record, local, projected, saved=True):
        return None
    return {"id": record["id"], "operation_id": source["operation_id"], "pause_id": account_pause["id"],
            "shared_pause_id": pause["id"]}


def previously_reviewed_login(shared, state):
    source = state["pause"]["source"]
    try:
        profile = source["profile_id"]
        if str(uuid.UUID(profile)) != profile:
            return False
        directory = shared.root.parent / "codex-accounts" / profile
        if directory.is_symlink():
            return False
        record = json.loads((directory / "profile.json").read_text())
        if record.get("id") != profile:
            return False
        local = controls(shared.root.parent, record["account_id"], record["email"])
        with local._lock("codex", threading.Event(), 0):
            return bool(login_pause_review(record, local.read("codex"), state))
    except (Busy, OSError, TypeError, ValueError, AttributeError, KeyError):
        return False


class ScopedLease:
    def __init__(self, local, shared):
        self.local, self.shared = local, shared
        self.state, self.controls = local.state, local.controls

    def pause(self, reason="unknown", *, failure=None, source=None):
        self.local.pause(reason, failure=failure, source=source)
        if reason != "localRecoveryCommitFailed":
            shared = self.shared.pause(reason, failure=failure, source=source)
            self.local.state["pause"]["shared_pause_id"] = shared["id"]
            self.local.controls._save("codex", self.local.state)

    def pause_local(self, reason, *, failure=None, source=None):
        self.local.pause(reason, failure=failure, source=source)

    def close(self, *, completed=True):
        try:
            self.local.close(completed=completed)
        finally:
            # A committed local recovery already removed its own active marker;
            # the shared lease still must close normally.
            self.shared.close(completed=completed or not self.local.state.get("active"))


def blocked(state_root, account_id, label, *, auth_path=None, probe_pause_id=None, allow_rejected_login=False):
    if unreadable_credential_holds(state_root):
        return "账号凭据保护记录无法核实，请先修复本机保护状态；未发出上游请求。"
    for path in (Path(state_root) / "codex-accounts").glob("*/profile.json"):
        record = json.loads(path.read_text())
        if (record.get("account_id") == account_id
                and str(record.get("email", "")).casefold() == str(label).casefold()):
            if record.get("disabled"):
                return "此账号已由用户停用，未发出上游请求。"
            if any(key in record.get("restrictions", {})
                   for key in ("authentication", "unknown", "rate_limit", "login_rate_limit")):
                return "此账号仍有本地限制，请在账号操作中核对；未发出上游请求。"
    local = controls(state_root, account_id, label)
    state = local.read("codex")
    pause = state.get("pause")
    selected = bool(probe_pause_id and pause and pause.get("id") == probe_pause_id)
    if (pause or state.get("active")) and not selected:
        return "此账号的配额认证已暂停，请先修复登录；未发出上游请求。"
    if not allow_rejected_login and rejected_credential(state_root, auth_path,
            skip_identity=local.root.name if selected else None):
        return "此凭据已被拒绝，请重新登录取得新凭据；未发出上游请求。"
    return None
