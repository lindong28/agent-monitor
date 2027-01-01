"""Installed clients and their owner-local profiles. Discovery never launches a CLI."""

from collections import Counter
from dataclasses import dataclass
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import re

from agent_monitor import hub_config
from agent_monitor.paths import state_path


@dataclass(frozen=True)
class Client:
    id: str
    label: str
    relative_home: str
    override: str = ""

    def native_home(self):
        override = os.environ.get(self.override) if self.override else None
        if override:
            path = Path(override).expanduser()
            if not path.is_absolute():
                raise ValueError("客户端数据目录需要绝对路径。")
            return path
        return Path.home() / self.relative_home

    def executable(self):
        # Prefer the vendor install, never a shell alias, cwd or a user's proxy wrapper.
        roots = [Path.home() / ".local/bin", Path("/opt/homebrew/bin"),
                 Path("/usr/local/bin"), Path("/usr/bin")]
        if self.id == "grok":
            roots.insert(0, Path.home() / ".grok/bin")
        for folder in roots:
            binary = folder / self.id
            if binary.is_file() and os.access(binary, os.X_OK):
                with binary.open("rb") as stream:
                    if stream.read(2) == b"#!":
                        continue
                return binary.resolve()
        return None

    @property
    def adapter(self):
        return import_module(f"agent_monitor.accounts.{self.id}_client")


CLIENTS = {c.id: c for c in (
    Client("grok", "Grok", ".grok", "GROK_HOME"),
    Client("kimi", "Kimi Code", ".kimi-code", "KIMI_CODE_HOME"),
    Client("agy", "Antigravity CLI", ".gemini/antigravity-cli"),
)}


@dataclass(frozen=True)
class UsageSource:
    agent_id: str
    profile_id: str
    home: Path
    account: dict | None = None
    rename_scope: str | None = None
    rename_fingerprints: tuple[str, ...] = ()
    # Only managed Kimi profiles need separate evidence for the unchanged past.
    historical_account: dict | None = None
    verified_since: str | None = None
    verified_context: str | None = None
    verified_owner: str | None = None

    def same_history(self, previous):
        target = self.historical_account
        return bool(previous and target and
                    (previous == target or
                     (dict(previous, name=target["name"]) == target and
                      label_fingerprint(self.rename_scope, previous["name"]) in self.rename_fingerprints)))

    def renamed_account(self, previous):
        if (not self.account or not self.rename_scope or not previous
                or dict(previous, name=self.account["name"]) != self.account):
            return None
        if label_fingerprint(self.rename_scope, previous["name"]) in self.rename_fingerprints:
            return self.account
        return None


def rename_scope(agent_id, profile):
    # A different login, region, workspace or home cannot inherit this edit.
    value = [agent_id, profile["id"], profile["region"], profile["identity"]]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def label_fingerprint(scope, label):
    return hashlib.sha256(json.dumps([scope, label]).encode()).hexdigest()


def previous_labels(profile, scope):
    # Bind both ends. A later name change outside the verified editor must
    # not be able to replay an earlier rename before its next collection.
    proofs = profile.get("rename_fingerprints")
    if (isinstance(proofs, list) and len(proofs) >= 2 and all(isinstance(p, str) for p in proofs)
            and proofs[-1] == label_fingerprint(scope, profile["name"])):
        return tuple(proofs[:-1])
    return ()


def root_path():
    return state_path("client-accounts")


def valid_id(profile):
    return isinstance(profile, str) and bool(re.fullmatch("[0-9a-f]{32}", profile))


def profile_home(root, client, profile_id):
    if profile_id == "native":
        return client.native_home()
    if not valid_id(profile_id):
        raise ValueError("账号编号无效。")
    current = root
    for part in (client.id, "profiles", profile_id, "data"):
        if current.is_symlink():
            raise ValueError("账号目录不能指向其他位置。")
        current /= part
    if current.is_symlink():
        raise ValueError("账号数据目录不能指向其他位置。")
    # state/ itself can be an installation-owned link. Give the vendor, the
    # sandbox and the session index the same physical profile path, without
    # moving the link or changing the registry and lock locations.
    return current.resolve()


class WrongOwner(ValueError):
    """A valid registry copied to a different installation."""


def read_state(root, client, *, owner):
    """The private record is replaced atomically. Missing and unreadable are distinct."""
    folder = root / client.id
    path = folder / "accounts.json"
    if any(p.is_symlink() for p in (root, folder, path)):
        raise ValueError("账号记录不可使用符号链接。")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if (folder / "profiles").exists() or (folder / "history").exists():
            raise ValueError("账号记录缺失。请先恢复原登记和操作回执。") from None
        return None
    state = json.loads(raw)
    if (not isinstance(state, dict) or state.get("version") != 1
            or state.get("agent_id") != client.id or not isinstance(state.get("profiles"), dict)
            or any(not isinstance(p, dict) or p.get("id") != key or
                   (key != "native" and not valid_id(key)) for key, p in state["profiles"].items())):
        raise ValueError("需要恢复与本机客户端匹配的账号记录。")
    if state.get("owner") != owner:
        raise WrongOwner("账号记录属于另一台机器。请在原机核对，恢复后再重新确认。")
    return state


def usage_sources(source_errors=None, *, root=None):
    """Always retain disabled profiles. Never attribute a native history to today's login."""
    root = root or root_path()
    for client in CLIENTS.values():
        try:
            yield UsageSource(client.id, "native", client.native_home())
            owner = hub_config.local_machine() or "self"
            state = read_state(root, client, owner=owner)
            if state is None:
                continue
            subjects = Counter(p["identity"]["account_id"] for p in state["profiles"].values()
                               if p.get("identity"))
            for pid, profile in state["profiles"].items():
                if pid == "native":
                    continue
                home = profile_home(root, client, pid)
                identity = profile.get("identity")
                account = None
                # A failed switch leaves the original identity in place. It can
                # corroborate unchanged history, never newly collected work.
                if identity and (client.id == "kimi" or (profile.get("bound") and not profile.get("conflict"))):
                    account = {"name": profile["name"], "account_id": identity["account_id"]}
                    if identity.get("email"):
                        account["email"] = identity["email"]
                if (account and subjects[account["account_id"]] == 1
                        and profile.get("id") == pid and "region" in profile):
                    scope = rename_scope(client.id, profile)
                    labels = previous_labels(profile, scope)
                    if client.id == "kimi":
                        from agent_monitor.accounts import kimi_binding
                        active = state.get("active") or {}
                        signing_in = active.get("action") == "login" and any(
                            item["profile_id"] == pid for item in active["items"])
                        observed = kimi_binding.context(home)
                        since = None if signing_in else kimi_binding.valid_since(profile, owner, observed)
                        yield UsageSource(client.id, pid, home, account if since else None, scope, labels,
                                          account, since, observed if since else None, owner)
                    else:
                        yield UsageSource(client.id, pid, home, account, scope, labels)
                else:
                    yield UsageSource(client.id, pid, home, None if client.id == "kimi" else account)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if source_errors is not None:
                from parsers.native_usage import error
                error(source_errors, root / client.id, "profile inventory unavailable: "
                      + type(exc).__name__, stage="account_attribution", agent_id=client.id, category="inventory")
