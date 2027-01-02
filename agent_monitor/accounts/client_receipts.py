"""Read owner-local restrictions without settling, retrying or discovering accounts."""

import fcntl
import json
import os
import stat

from agent_monitor import client_registry as registry
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.contracts.session import timestamp


def link_pause(op, event):
    """Keep separate facts for client and account holds arising from one action."""
    ref = {key: event[key] for key in ("id", "created_at", "operation_id")}
    ref.update(action=op["action"], profile_id=op["profile_id"],
               scope="account" if event.get("account_id") else "shared")
    events = op.setdefault("restriction_events", [])
    if ref not in events:
        events.append(ref)
    return ref


QUOTA_NOT_STARTED = "已发送，尚未补查额度。需要时请单独刷新额度。"


def annotate_send(state, pid, send_id, *, followup=None, events=()):
    """Keep the two saved views in sync even after JSON reload separates them."""
    send = state["profiles"][pid]["last"].get("send")
    if (not send or send["id"] != send_id or send["status"] != "completed"
            or send.get("owner") != state["owner"] or send.get("profile_id") != pid):
        return
    changes = {}
    if followup:
        changes["followup"] = followup
    if events:
        linked = list(send.get("restriction_events", []))
        for event in events:
            if event not in linked:
                linked.append(event)
        changes["restriction_events"] = linked
    send.update(changes)
    batch = state["batches"]["send"]
    if batch and batch["id"] == send.get("batch_id"):
        for item in batch["items"]:
            if item["profile_id"] == pid and item["operation"]["id"] == send_id:
                item["operation"].update(changes)


def link_followup(state, pid, query):
    """Only the linked quota request can describe the original follow-up."""
    note = {
        "running": "已发送，正在补查额度。",
        "unknown": "已发送，补查额度的结果未知。请核对原回执，需要时单独刷新额度。",
        "completed": "已补查配额。",
        "cancelled": "已发送，补查额度已取消。需要时请单独刷新额度。",
    }.get(query["status"], "已发送，配额未更新。只需单独刷新。")
    annotate_send(state, pid, query["follows"], followup=note, events=query.get("restriction_events"))


def link_legacy_release(state, event):
    """On explicit release, attach a pre-upgrade hold to its exact saved operation."""
    if "profile_id" in event or "action" in event or not registry.valid_id(event.get("operation_id")):
        return
    matches = [(pid, action, op) for pid, profile in state["profiles"].items()
               for action, op in profile["last"].items() if op.get("id") == event["operation_id"]]
    if len(matches) != 1:
        return
    pid, action, op = matches[0]
    if (event.get("account_id", pid) != pid or op.get("owner") != state["owner"]
            or op.get("profile_id") != pid or op.get("action") != action):
        return
    event.update(profile_id=pid, action=action)
    ref = link_pause(op, event)
    if op.get("follows"):
        annotate_send(state, pid, op["follows"], events=op["restriction_events"])
        send = state["profiles"][pid]["last"].get("send")
        if not send or send["id"] != op["follows"]:
            return
        op = send
    if not op.get("batch_id"):
        return
    batch = state["batches"].get(op["action"])
    if batch and batch["id"] == op["batch_id"]:
        for item in batch["items"]:
            if item["profile_id"] == pid and item["operation"]["id"] == op["id"]:
                events = item["operation"].setdefault("restriction_events", [])
                if ref not in events:
                    events.append(ref)
        return
    # Only holds still open at upgrade need this link. Save it atomically
    # with the release in the owner index, never rewrite the frozen batch.
    ref.update(batch_id=op["batch_id"], batch_operation_id=op["id"])
    event.update(batch_id=op["batch_id"], batch_operation_id=op["id"])
    links = state.setdefault("legacy_releases", {}).setdefault(op["batch_id"], {})
    links.setdefault(op["id"], []).append(ref)


def _history(store, key):
    if not registry.valid_id(key):
        raise ValueError("invalid receipt ID")
    path = store.folder / "history" / (key + ".json")
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("invalid receipt location")
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        raise ValueError("invalid receipt")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("id") != key:
        raise ValueError("invalid receipt")
    return value


def completed_send(store, op):
    """Only an exact, terminal owner receipt can turn uncertainty into success."""
    if (not op or op.get("action") != "send" or op.get("status") != "unknown"
            or not registry.valid_id(op.get("id")) or op.get("owner") != store.owner):
        return None
    try:
        receipt = _history(store, op["id"])
    except (OSError, ValueError, RecursionError):
        return None
    if (not isinstance(receipt, dict) or receipt.get("status") != "completed"
            or receipt.get("agent_id") != store.client.id or not op.get("identity")
            or any(receipt.get(k) != op.get(k) for k in (
                  "id", "action", "batch_id", "owner", "profile_id", "identity", "model", "connection"))):
        return None
    from agent_monitor.accounts.client_policy import result_fields
    verified = result_fields(receipt)
    if not (verified.get("session_id") or verified.get("request_id")):
        return None
    return dict(op, **verified, agent_id=store.client.id, recovered=True, status="completed",
                updated_at=receipt.get("updated_at") or op["updated_at"],
                reason="已从原机找回同一操作的完成回执。",
                followup="请核对配额更新时间，需要时单独刷新。")


def restrictions(store, state, operations):
    """Project display facts only. Never enumerate unrelated history."""
    results = {}
    for op in operations:
        for ref in op.get("restriction_events", ()):
            key = ref["id"]
            results[key] = {"state": "unverified"}
            pid = ref["profile_id"]
            if (pid != op["profile_id"] or pid not in state["profiles"]
                    or not registry.valid_id(key) or not registry.valid_id(ref["operation_id"])
                    or ref.get("scope") not in ("shared", "account") or not timestamp(ref.get("created_at"))):
                continue
            account = pid if ref["scope"] == "account" else None
            active = state["profiles"][pid]["hold"] if account else state["pause"]
            if active and active["id"] == key:
                # A release receipt can exist before its registry write commits.
                if (active.get("account_id") == account
                        and all(active.get(k) == ref[k] for k in ("action", "profile_id", "created_at", "operation_id"))):
                    results[key] = {"state": "active"}
                continue
            try:
                saved = _history(store, key)
            except (ValueError, OSError, RecursionError):
                continue
            if (saved and saved.get("agent_id") == store.client.id and saved.get("owner") == store.owner
                    and saved.get("account_id") == account and saved.get("profile_id") == pid
                    and all(saved.get(k) == ref[k] for k in ("action", "created_at", "operation_id"))
                    and all(saved.get(k) == ref.get(k) for k in ("batch_id", "batch_operation_id"))
                    and isinstance(saved.get("released_at"), str) and timestamp(saved["released_at"])
                    and timestamp(saved["released_at"]) >= timestamp(ref["created_at"])):
                results[key] = {"state": "released", "released_at": saved["released_at"]}
    return results


def archived_batch(store, state, batch_id, *, observed=False):
    """Resolve pre-upgrade releases on a fresh copy for both historical readers."""
    batch = store.read_batch(batch_id)
    links = state.get("legacy_releases", {}).get(batch_id, {})
    if links:
        for item in batch["items"]:
            op = item["operation"]
            refs = links.get(op["id"])
            if not refs or op.get("batch_id") != batch_id or op["profile_id"] != item["profile_id"]:
                continue
            # A batch reader must show the event even if its release cannot
            # be verified. An observation needs proof to reconcile a mismatch.
            if observed:
                verified = restrictions(store, state, [dict(op, restriction_events=refs)])
            for ref in refs:
                if (ref.get("batch_id") == batch_id and ref.get("batch_operation_id") == op["id"]
                        and (not observed or verified[ref["id"]]["state"] == "released")
                        and ref not in op.get("restriction_events", ())):
                    op.setdefault("restriction_events", []).append(ref)
    return batch


_SETTLED = {"unknown", "completed", "failed", "cancelled", "not_sent"}


def _check_batch(store, state, batch, error, *, archived=False):
    """An idle send batch must agree with the owner index and its continuation list."""
    if (not registry.valid_id(batch["id"]) or batch["owner"] != store.owner
            or batch["agent_id"] != store.client.id or batch["action"] != "send" or not batch["items"]):
        raise error
    members, operations, remaining = set(), set(), []
    for item in batch["items"]:
        pid, op = item["profile_id"], item["operation"]
        last = state["profiles"][pid]["last"]["send"]
        if (pid in members or op["id"] in operations or not registry.valid_id(op["id"])
                or op["owner"] != store.owner or op["profile_id"] != pid
                or op["action"] != "send" or op["batch_id"] != batch["id"]
                or op["status"] not in _SETTLED):
            raise error
        # A historical batch stays frozen when the owner later locates a
        # receipt. Verify the same result without changing either record.
        if archived and op["status"] == "unknown" and op != last:
            op = completed_send(store, op) or op
        # A later single action can supersede a terminal index entry. A send
        # whose outcome remains unknown cannot be replaced this way.
        if (last["id"] == op["id"] or op["status"] == "unknown") and op != last:
            raise error
        if op["status"] == "not_sent" and not batch.get("closed_at"):
            remaining.append(pid)
        members.add(pid)
        operations.add(op["id"])
    if remaining != batch["remaining"]:
        raise error


def observe_unknowns(store, state):
    """An unambiguous saved unknown is a result. An unsettled write is not."""
    from agent_monitor.accounts.client_policy import native_receipt_identity, printable, subject

    error = ActionError("客户端操作仍需核实，未更改已有回执。", 409)
    try:
        # Read an existing lease only. Creating it here would change the installation.
        fd = os.open(store.folder / "control.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if not registry.valid_id(state.get("revision")) or store.read()["revision"] != state["revision"]:
                raise error
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise error
            batch = state["batches"]["send"]
            if batch is not None:
                _check_batch(store, state, batch, error)
            seen = set()
            for pid, profile in state["profiles"].items():
                op = profile.get("last", {}).get("send", {})
                if op and op.get("status") not in _SETTLED:
                    raise error
                if op.get("status") != "unknown":
                    continue
                key = op.get("id")
                native = pid == "native" and store.client.id in ("agy", "grok") and "batch_id" not in op
                expected = native_receipt_identity(store.client.id, profile) if native else profile.get("identity")
                if (not registry.valid_id(key) or key in seen or not (native or registry.valid_id(pid))
                        or op.get("profile_id") != pid or op.get("action") != "send"
                        or op.get("owner") != store.owner or op.get("agent_id", store.client.id) != store.client.id
                        or not subject(op.get("identity")) or subject(expected) != subject(op["identity"])
                        or (native and expected != op["identity"])
                        or op.get("phase") != "dispatch" or op.get("automatic") is not False
                        or not isinstance(op.get("model"), str) or not printable(op.get("connection"), 512)
                        or not timestamp(op.get("updated_at")) or not printable(op.get("reason"), 512)
                        or _history(store, key) is not None):
                    raise error
                seen.add(key)
                if "batch_id" in op:
                    batch = state["batches"]["send"]
                    if not batch or batch["id"] != op["batch_id"]:
                        batch = archived_batch(store, state, op["batch_id"], observed=True)
                        _check_batch(store, state, batch, error, archived=True)
                    if (not registry.valid_id(op["batch_id"]) or batch["action"] != "send"
                            or batch["owner"] != store.owner or batch["agent_id"] != store.client.id
                            or [item["operation"] for item in batch["items"] if item["profile_id"] == pid] != [op]
                            or pid in batch["remaining"]):
                        raise error
    except (OSError, ValueError, KeyError, TypeError, RecursionError, ActionError):
        raise error from None
    return state
