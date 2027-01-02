"""Whitelisted account directory, independent of histories, credentials and quotas."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_native, agy_terminal, client_policy as policy, codex_accounts as codex
from agent_monitor.accounts import grok_observe
from agent_monitor.accounts.client_store import Store
from agent_monitor.paths import PROJECT_ROOT
from agent_monitor.quota.account_memory import AccountMemory
from agent_monitor.quota.quota_view import QuotaView


class BackupError(ValueError):
    """Only operator-safe messages, never an account value or a provider exception."""


def require(condition, message="账号清单格式或所属机不符。请重新核对原机登记和备份版本。"):
    if not condition:
        raise BackupError(message)


def valid_owner(name):
    return isinstance(name, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,126}", name)


def _exact(row, fields):
    require(isinstance(row, dict) and set(row) == set(fields.split()))


def _validate_client(agent, rows):
    require(isinstance(rows, list))
    names, profiles = set(), set()
    for row in rows:
        _exact(row, "id name region identity disabled restricted observed_email")
        pid, name = row["id"], row["name"]
        require(pid == "native" or registry.valid_id(pid))
        require(policy.printable(name, 64) and name.strip() == name)
        require(pid not in profiles and name.casefold() not in names)
        profiles.add(pid)
        names.add(name.casefold())
        require(type(row["disabled"]) is bool and type(row["restricted"]) is bool)
        region, identity = row["region"], row["identity"]
        if agent == "kimi" and pid != "native":
            require(region in registry.CLIENTS["kimi"].adapter.REGIONS)
        else:
            require(region is None or (agent == "kimi" and region in registry.CLIENTS["kimi"].adapter.REGIONS))
        if identity is not None:
            require(policy.identity(identity) == identity)
            require(not region or region == identity.get("region"))
            if agent == "grok" and pid == "native" and "service" not in identity:
                _grok_registration({"restored_grok": identity})
        if row["observed_email"] is not None:
            require(agent == "agy" and pid == "native" and policy.printable(row["observed_email"], 254)
                    and "@" in row["observed_email"])


def validate_source(source):
    _exact(source, "version owner codex clients")
    require(type(source["version"]) is int and source["version"] == 1 and valid_owner(source["owner"]))
    clients = source["clients"]
    require(isinstance(clients, dict) and set(clients) == set(registry.CLIENTS))
    for agent, rows in clients.items():
        if rows is not None:  # None is an untouched native default. [] is an explicit removal.
            _validate_client(agent, rows)
    if source["codex"] is not None:
        require(isinstance(source["codex"], list))
        seen = set()
        for row in source["codex"]:
            _exact(row, "email account_id disabled restricted")
            require(type(row["disabled"]) is bool and type(row["restricted"]) is bool)
            email, workspace = row["email"], row["account_id"]
            require(policy.printable(workspace, 256) and policy.printable(email, 254))
            codex.Manager._validate_identity(email, workspace)
            key = email.casefold(), workspace
            require(key not in seen)
            seen.add(key)
    return source


def validate_snapshot(value):
    _exact(value, "version captured_at sources")
    require(type(value["version"]) is int and value["version"] == 1)
    require(isinstance(value["captured_at"], str))
    captured = datetime.fromisoformat(value["captured_at"])
    require(captured.tzinfo == timezone.utc)
    sources = value["sources"]
    require(isinstance(sources, list) and sources)
    names = [validate_source(item)["owner"] for item in sources]
    require(len(names) == len(set(names)))
    require(sum(item["codex"] is not None for item in sources) == 1)
    return value


def _grok_registration(profile):
    try:
        return grok_observe.registered_identity(profile)
    except ValueError:
        raise BackupError("无法核实 Grok 账号与团队。请核对原机登记和套餐记录。") from None


def _clients(state, owner):
    out = {}
    for agent, client in registry.CLIENTS.items():
        store = Store(state / "client-accounts", client, owner)
        record = registry.read_state(store.root, client, owner=owner)
        if record is None:
            if agent != "agy":
                out[agent] = None
                continue
            observation, notice = agy_terminal.observation(store)
            require(not notice, "原机的 agy 观察记录无法核实，未更新清单。")
            if not (observation or {}).get("observed_email"):
                out[agent] = None
                continue
            record = store.read()
        require(not record.get("active"), "账号正在操作或上次操作未结算。请从原账号行核实后再备份。")
        rows = []
        for pid, profile in sorted(record["profiles"].items()):
            identity = policy.identity(profile["identity"])
            require(profile["identity"] is None or identity is not None)
            require(profile["managed"] is (pid != "native"))
            observed = None
            if agent == "grok" and pid == "native":
                registered = _grok_registration(profile)
                # Older generic identities include a service and confer no native login.
                require(not identity or ("service" in identity and not registered))
                identity = registered or identity
            if agent == "agy" and pid == "native":
                observation, notice = agy_terminal.observation(store)
                require(not notice, "原机的 agy 观察记录无法核实，未更新清单。")
                saved = agy_native.reading(profile.get("quota"))
                require(not profile.get("quota") or saved, "原机的 agy 查询记录无法核实，未更新清单。")
                observed = agy_native.registered_email(profile) or (observation or {}).get("observed_email")
                require(not saved or saved["observed_email"].casefold() == observed.casefold(),
                        "原机的 agy 登记与查询主体不一致，未更新清单。")
            rows.append(dict(id=pid, name=profile["name"], disabled=profile["disabled"],
                             region=profile.get("region"), identity=identity, observed_email=observed,
                             restricted=bool(record.get("pause") or profile.get("hold") or profile.get("conflict"))))
        out[agent] = rows
    return out


def codex_records(state):
    """Read just the Monitor registrations, never the auth homes or the launcher."""
    root = state / "codex-accounts"
    require(not root.is_symlink())
    if not root.exists():
        return
    for directory in root.iterdir():
        if not directory.is_dir():
            continue
        record = directory / "profile.json"
        require(not directory.is_symlink() and not record.is_symlink())
        if not record.exists():
            continue
        data = json.loads(record.read_bytes())
        require(isinstance(data, dict) and data["id"] == directory.name)
        codex.Manager._validate_identity(data["email"], data.get("account_id"))
        yield directory, data


def _codex(state, entries):
    # A removed identity can have a perfectly readable older profile on disk.
    # Only the directory used by the normal Accounts page establishes membership.
    existing = list(codex_records(state))
    shared = codex.Controls(state / "upstream_controls").read("codex")
    require(not shared.get("active"), "Codex 有未结算的操作，请稍后再试。")
    result = {}

    def resolve(email, workspace):
        codex.Manager._validate_identity(email, workspace)
        key = email.casefold(), workspace
        matches = [profile for _, profile in existing if profile["email"].casefold() == email.casefold()
                   and profile.get("account_id") in (None, workspace)]
        require(len(matches) <= 1 and (not matches or matches[0].get("account_id") == workspace),
                "Codex 邮箱与工作区未能一一对应，未更新清单。")
        profile = matches[0] if matches else {}
        require((profile.get("operation") or {}).get("stage") not in codex.ACTIVE,
                "Codex 仍有操作未结算，未更新清单。")
        local = codex.account_holds.controls(state, workspace, email).read("codex")
        require(not local.get("active"), "Codex 账号有未结算的操作，请稍后再试。")
        restricted = any((profile.get("restrictions"), shared.get("pause"), local.get("pause")))
        result[key] = dict(email=email, account_id=workspace, disabled=bool(profile.get("disabled")),
                           restricted=restricted)
        return {"id": key}

    require(all(entry.get("account_state") != "known" or entry.get("account_id") for entry in entries))
    _, unavailable = codex.Manager._eligible(entries, resolve)
    require(not unavailable, "Codex 账号目录缺邮箱或工作区。请从所属机补齐后再备份。")
    return [result[k] for k in sorted(result)]


def local_source(name, *, root=PROJECT_ROOT, catalog=None, include_codex=True):
    state = Path(root) / "state"
    require(state.is_dir() and valid_owner(name))
    owner = hub_config.local_machine() or "self"
    require(owner == "self" or name == owner)
    clients = _clients(state, owner)
    rows = None
    if include_codex:
        require(not hub_config.enabled() or hub_config.is_hub())
        if catalog is None:
            memory = AccountMemory(state / "account_memory.json")
            catalog = QuotaView(memory, None).action_catalog()
        rows = _codex(state, catalog)
    return validate_source(dict(version=1, owner=name, clients=clients, codex=rows))


def snapshot(sources, now):
    return validate_snapshot(dict(version=1, captured_at=now.astimezone(timezone.utc).isoformat(),
                                  sources=sorted(sources, key=lambda row: row["owner"])))
