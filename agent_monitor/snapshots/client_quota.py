"""Optional, passive observations in the statistics manifest, never a credential transfer."""

import logging

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_native, agy_terminal, client_policy as policy
from agent_monitor.accounts import grok_metrics, grok_observe
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.contracts.session import timestamp


BLOCK = "client_accounts"
logger = logging.getLogger(__name__)


def _row(p, client, *, owner=False):
    if not isinstance(p, dict) or not policy.printable(p.get("name"), 64):
        return None
    if p.get("id") != "native" and not registry.valid_id(p.get("id")):
        return None
    who = policy.identity(p.get("identity"))
    quota = p.get("quota")
    if "observed_identity" in p:
        value = grok_metrics.display(p["observed_identity"])
        if (not value or client.id != "grok" or p["id"] != "native"
                or p.get("identity") is not None):
            return None
        plan = grok_observe.reading(quota)
        if quota is not None and (not plan or plan["observed_identity"] != value):
            return None
        result = {"id": "native", "name": p["name"], "identity": None, "quota": plan,
                  "disabled": p.get("disabled") is True, "automatic": bool(plan and p.get("automatic") is True),
                  "observed_identity": value}
        if plan:
            result["native_query_at"] = plan["observed_at"]
            if at := timestamp(p.get("terminal_observed_at")):
                result["terminal_observed_at"] = at
            if p.get("quota_historical") is True:
                result["quota_historical"] = True
        return result
    if isinstance(quota, dict) and ("observed_email" in quota or quota.get("source") == agy_terminal.SOURCE):
        if client.id != "agy" or p["id"] != "native" or p.get("identity") is not None:
            return None
        active = agy_native.reading(quota)
        reading = active or agy_terminal.display(quota)
        if not reading:
            return None
        clocks = {key: timestamp(p[key]) for key in ("terminal_observed_at", "native_query_at")
                  if key in p and timestamp(p[key]) and timestamp(p[key]) <= reading["observed_at"]}
        return {"id": "native", "name": p["name"], "identity": None,
                "disabled": p.get("disabled") is True,
                **clocks, "quota": reading,
                "automatic": (active is not None or "native_query_at" in clocks) and p.get("automatic") is True,
                **({"quota_historical": True} if p.get("quota_historical") is True else {})}
    if not who:
        return None
    if quota is None:
        # A successful login proves identity, even before the first quota
        # response. A restored name or a cached identity alone does not.
        if owner:
            login = p.get("last", {}).get("login") or {}
            if (login.get("status") != "completed" or login.get("action") != "login"
                    or policy.subject(login.get("identity")) != policy.subject(who)):
                return None
            at = timestamp(login.get("updated_at"))
        else:
            at = timestamp(p.get("identity_observed_at"))
        if not at:
            return None
        return {"id": p["id"], "name": p["name"], "identity": who,
                "disabled": p.get("disabled") is True, "automatic": p.get("automatic") is True,
                "identity_observed_at": at, "quota": None}
    if not isinstance(quota, dict):
        return None
    at, values = timestamp(quota.get("observed_at")), policy.windows(quota.get("windows"))
    if not at or not values:
        return None
    # Transport only display facts. Never export commands, holds' release
    # identifiers, network settings, the operation ledger or login challenges.
    return {"id": p["id"], "name": p["name"], "identity": who,
            "disabled": p.get("disabled") is True, "automatic": p.get("automatic") is True,
            **({"quota_historical": True} if p.get("quota_historical") is True else {}),
            "quota": {"observed_at": at, "windows": values, "source": client.label}}


def attach(limits, root):
    """Extend only the flexible statistics rate_limits object. v1 quota-only stays exact."""
    block = {}
    for client in registry.CLIENTS.values():
        try:
            store = Store(root, client, hub_config.local_machine() or "self")
            state = store.read()
            rows = [row for p in state["profiles"].values() if p["bound"] and not p["conflict"]
                    and (row := _row(p, client, owner=True))]
            if client.id == "agy":
                native = state["profiles"].get("native")
                if native and not native["bound"] and not native["conflict"]:
                    facts, notice = agy_native.facts(store, native)
                    row = _row({**native, **facts, "quota_historical": bool(
                        notice or native.get("quota_historical") or native.get("hold") or state.get("pause"))}, client)
                    if row:
                        rows.append(row)
            if client.id == "grok":
                native = state["profiles"].get("native")
                if native and not native["bound"] and not native["conflict"]:
                    facts, notice = grok_observe.facts(store, native)
                    if facts.get("observed_identity"):
                        historical = bool(notice or native.get("quota_historical") or native.get("hold") or state.get("pause"))
                        if row := _row({**native, **facts, "quota_historical": historical}, client):
                            rows.append(row)
            if rows:
                block[client.id] = rows
        except (ActionError, OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Quota export unavailable: client=%s type=%s", client.id, type(exc).__name__)
    if not block:
        return limits
    return {**limits, BLOCK: {"version": 1, "providers": block}}


def observations(admission, owner):
    results = []
    for current in admission.admitted:
        if current.host == owner or current.host == getattr(getattr(admission.config, "self_machine", None), "name", None):
            continue
        block = (current.meta.get("rate_limits") or {}).get(BLOCK)
        if not (isinstance(block, dict) and block.get("version") == 1 and isinstance(block.get("providers"), dict)):
            continue
        for client in registry.CLIENTS.values():
            values = block["providers"].get(client.id)
            if not isinstance(values, list):
                continue
            rows = [row for source in values if (row := _row(source, client))]
            if rows:
                if published := timestamp(current.meta.get("published_at")):
                    for row in rows:
                        row["snapshot_published_at"] = published
                results.append({"machine": current.host, "agent_id": client.id, "label": client.label, "accounts": rows})
    return results
