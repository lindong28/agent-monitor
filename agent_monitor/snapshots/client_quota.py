"""Optional, passive observations in the statistics manifest, never a credential transfer."""

import logging

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_terminal, client_policy as policy
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.contracts.session import timestamp


BLOCK = "client_accounts"
logger = logging.getLogger(__name__)


def _row(p, client):
    if not isinstance(p, dict) or not policy.printable(p.get("name"), 64):
        return None
    if p.get("id") != "native" and not registry.valid_id(p.get("id")):
        return None
    who = policy.identity(p.get("identity"))
    quota = p.get("quota")
    if isinstance(quota, dict) and ("observed_email" in quota or quota.get("source") == agy_terminal.SOURCE):
        if client.id != "agy" or p["id"] != "native" or p.get("identity") is not None:
            return None
        reading = agy_terminal.display(quota)
        if not reading:
            return None
        return {"id": "native", "name": p["name"], "identity": None,
                "disabled": p.get("disabled") is True, "automatic": False, "quota": reading}
    if not (who and isinstance(quota, dict)):
        return None
    at, values = timestamp(quota.get("observed_at")), policy.windows(quota.get("windows"))
    if not at or not values:
        return None
    # Transport only display facts. Never export commands, holds' release
    # identifiers, network settings, the operation ledger or login challenges.
    return {"id": p["id"], "name": p["name"], "identity": who,
            "disabled": p.get("disabled") is True, "automatic": p.get("automatic") is True,
            "quota": {"observed_at": at, "windows": values, "source": client.label}}


def attach(limits, root):
    """Extend only the flexible statistics rate_limits object. v1 quota-only stays exact."""
    block = {}
    for client in registry.CLIENTS.values():
        try:
            if client.id == "agy":
                store = Store(root, client, hub_config.local_machine() or "self")
                state = store.read()
            else:
                state = registry.read_state(root, client)
            if not state:
                continue
            rows = [row for p in state["profiles"].values() if p["bound"] and not p["conflict"]
                    and (row := _row(p, client))]
            if client.id == "agy":
                native = state["profiles"].get("native")
                if native and not native["bound"] and not native["conflict"]:
                    row = _row(dict(native, quota=agy_terminal.read(store)), client)
                    if row:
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
                results.append({"machine": current.host, "agent_id": client.id, "label": client.label, "accounts": rows})
    return results
