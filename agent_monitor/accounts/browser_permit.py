"""One owner-initiated browser recovery while the original shared hold stays in force."""

from contextlib import contextmanager
import json
import re
import threading
import uuid
from urllib.parse import urlsplit

from agent_monitor.accounts import account_holds
from agent_monitor.accounts.upstream_controls import Controls, Paused
from agent_monitor.network import client_network
from agent_monitor.quota import codex_quota


def settings(controls):
    return Controls(controls.root / "browser-recovery")


def configure(controls, profile, fingerprint):
    if str(uuid.UUID(profile)) != profile or (fingerprint is not None and not re.fullmatch("[a-f0-9]{64}", fingerprint)):
        raise ValueError("账号或设备指纹无效。")
    authority = settings(controls)
    with authority._lock("codex", threading.Event(), 25):
        state = authority.read("codex")
        if (state.get("pause") or {}).get("id") == "unreadable":
            raise Paused("共享保护记录无法读取，请先恢复本机记录。")
        grants = state.setdefault("devices", {})
        if fingerprint is None:
            grants.pop(profile, None)
        else:
            directory = controls.root.parent / "codex-accounts" / profile
            record = json.loads((directory / "profile.json").read_text())
            if directory.is_symlink() or record.get("id") != profile or not record.get("account_id") or not record.get("email"):
                raise ValueError("无法核实原账号身份。")
            selection = {"account_id": record["account_id"], "email": record["email"].casefold(), "fingerprint": fingerprint}
            old = grants.get(profile) or {}
            if not old.get("id") or any(old.get(k) != v for k, v in selection.items()):
                grants[profile] = {**selection, "id": uuid.uuid4().hex}
        authority._save("codex", state)


@contextmanager
def dispatch(controls, permit):
    if not permit:
        yield
        return
    authority = settings(controls)
    with authority._lock("codex", threading.Event(), 0):
        current = (authority.read("codex").get("devices") or {}).get(permit["review"]["id"])
        if not current or current.get("id") != permit["grant_id"]:
            raise Paused("原设备的有限恢复许可已撤销或更换，后续阶段已停止。")
        yield


def egress(preview):
    """Only compare observed routes and both per-origin exit identities."""
    if not isinstance(preview, dict):
        return None
    origins = client_network.PREVIEW_ORIGINS
    routes = preview.get("routes")
    targets = preview.get("targets")
    if (not isinstance(routes, dict) or set(routes) != set(origins)
            or not all(isinstance(r, str) and r for r in routes.values())
            or not isinstance(targets, list) or len(targets) != len(origins)
            or not isinstance(preview.get("checked_host"), str) or not preview["checked_host"]):
        return None
    exits = {}
    for target in targets:
        if (not isinstance(target, dict) or target.get("error") or not target.get("ip")
                or not target.get("country_code") or not isinstance(target.get("host"), str)):
            return None
        exits[target["host"]] = (target["ip"], target["country_code"])
    if set(exits) == {urlsplit(origin).hostname for origin in origins}:
        return (preview["checked_host"], routes, exits)


def eligible(record, local, shared, auth_path, controls):
    if not shared.get("pause"):
        return None
    grant = (settings(controls).read("codex").get("devices") or {}).get(record.get("id"))
    if not isinstance(grant, dict) or not grant.get("id") or grant.get("account_id") != record.get("account_id") or grant.get("email") != record["email"].casefold():
        return None
    fingerprint = grant.get("fingerprint")
    if not isinstance(fingerprint, str) or not re.fullmatch("[a-f0-9]{64}", fingerprint):
        return None
    review = account_holds.login_pause_review(record, local, shared)
    if not review or record.get("disabled") or record.get("restrictions"):
        return None
    op = record["operation"]
    if (op.get("login_method") == "browser" or codex_quota.device_poll_transport_evidence(op) != "confirmed_generation_changed"
            or not codex_quota.matches_rejected_login(auth_path, record.get("account_id"), record["email"], local)):
        return None
    for pause in (shared["pause"], local["pause"]):
        failure = pause.get("failure") or {}
        if (failure.get("stage") not in (None, "device_login") or failure.get("kind") not in (None, "invalid_result")
                or failure.get("http_status") or failure.get("upstream_code")):
            return None
    facts = op.get("diagnostics") or {}
    if facts.get("rpc_failure") or facts.get("rpc_error_reason"):
        return None
    original = op["recovery"]["original_operation"].get("network_context") or {}
    failed = op.get("network_context") or {}
    label = (failed.get("device") or {}).get("label")
    history = egress(failed.get("preview"))
    if (not label or label != (original.get("device") or {}).get("label") or not history
            or history != egress(original.get("preview"))):
        return None
    if any((d.get("device") or {}).get("recovery_device_fingerprint", fingerprint) != fingerprint for d in (original, failed)):
        return None
    return {"review": review, "fingerprint": fingerprint, "label": label, "grant_id": grant["id"],
            "binding": {"pause_id": local["pause"]["id"], "operation_id": op["recovery"]["original_operation"]["id"],
                        "account_id": record["account_id"], "account_label": record["email"].casefold()}}


def require_route(permit, original, route):
    if (not isinstance(route, client_network.ConfirmedRoute)
            or client_network.BROWSER_CALLBACK_CAPABILITY not in route._route.capabilities
            or getattr(route._route, "recovery_device_fingerprint", None) != permit["fingerprint"]
            or route.label != permit["label"]
            or egress(route.approval_context) != egress(original["operation"]["network_context"]["preview"])):
        raise Paused("本次许可限原登记设备及原认证、配额出口；请在原设备核对当前出口。")
