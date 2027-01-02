"""Append explicitly selected identities. No RPC, discovery or credential import."""

from contextlib import ExitStack
from pathlib import Path
import uuid

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_terminal, client_policy as policy, codex_accounts as codex, grok_terminal
from agent_monitor.accounts import grok_observe
from agent_monitor.accounts.account_metadata import BackupError, codex_records, require, validate_snapshot
from agent_monitor.accounts.client_store import Store, new_profile
from agent_monitor.paths import PROJECT_ROOT
from agent_monitor.quota.account_memory import AccountMemory
from agent_monitor.quota.quota_view import QuotaView


CHANGED = "目标账号或备份已变化。请重新预览，没有覆盖后续修改。"


def selections(snapshot):
    validate_snapshot(snapshot)
    result = {}
    for source in snapshot["sources"]:
        for agent, rows in {"codex": source["codex"], **source["clients"]}.items():
            # A deliberately empty registry must not silently resurrect a native default.
            entries = [None] if agent != "codex" and rows == [] else rows or []
            for row in entries:
                key = policy.digest([source["owner"], agent, row])[:16]
                require(key not in result)
                result[key] = (source, agent, row)
    return result


def _stat(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    require(not path.is_symlink(), "账号位置是符号链接，未更改登记。")
    return [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size]


def _client_state(store):
    path = store.folder / "accounts.json"
    require(not any(p.is_symlink() for p in (store.root, store.folder, path)))
    if not path.exists() and any((store.folder / name).exists() for name in ("profiles", "history")):
        # Do not infer permission from surviving homes or previously saved jobs.
        return "missing", None  # Deliberately not a clean installation.
    kind = "existing" if path.exists() else "new"
    if kind == "new" and store.client.id in ("agy", "grok"):
        # A one-session status report is a live native registration, even if
        # no one has edited the account directory yet. save() uses this lock.
        adapter = agy_terminal if store.client.id == "agy" else grok_terminal
        observation, notice = adapter.observation(store)
        require(not notice, f"请先在原机核对 {store.client.id} 原生观察记录，未更改账号。")
        if observation:
            kind = "observed"
    return kind, store.read()


def _client_change(store, source, agent, row):
    kind, state = _client_state(store)
    if not row and kind != "new":
        return "keep", [kind], None
    if kind == "missing":
        return "rebuild", [kind, _stat(store.folder / "profiles"), _stat(store.folder / "history")], None
    require(not state.get("active"), "原机有尚未结算的操作，请先检查账号行。")
    profiles = state["profiles"]
    revision = [kind, state["revision"], policy.digest(profiles)]
    if kind == "new":
        # An implicit native default has never been registered on this installation.
        profiles.clear()  # Only the selected entries are restored.
        if not row:
            return "absent", revision, state
    for p in profiles.values():
        same_identity = row["identity"] and policy.subject(row["identity"]) == policy.subject(p.get("identity"))
        if (p["id"] == row["id"] or p.get("restore_source") == [source["owner"], row["id"]]
                or same_identity or p["name"].casefold() == row["name"].casefold()):
            return "keep", revision, state
    if row["id"] == "native":
        # Never bind an old subject to the target machine's native login.
        return "native", revision, state
    return "add", revision, state


def _codex_change(state, row, catalog):
    memory = state / "account_memory.json"
    before = _stat(memory)
    if catalog is None:
        catalog = QuotaView(AccountMemory(memory), None).action_catalog()
    account = row["email"].casefold(), row["account_id"]
    visible = {(str(entry.get("account_label", "")).casefold(), entry.get("account_id"))
               for entry in catalog if entry.get("account_state") == "known"}
    require(_stat(memory) == before, CHANGED)
    if account in visible:
        return "keep", before, None
    found = [(d, p) for d, p in codex_records(state)
             if p["email"].casefold() == account[0] and p.get("account_id") in (None, account[1])]
    require(len(found) <= 1 and (not found or found[0][1].get("account_id") == account[1]),
            "旧档案的工作区不唯一，未接管或新建账号。")
    if not found:
        return "add", [before, None], None
    directory, record = found[0]
    require(codex.Manager(directory.parent).directory(record["id"]) == directory)
    require((record.get("operation") or {}).get("stage") not in codex.ACTIVE,
            "旧档案有未结算的操作，请先核实原账号。")
    require(not (directory / "codex").is_symlink())
    revision = [before, _stat(directory / "profile.json"), _stat(directory / "codex/auth.json")]
    return "relist", revision, (directory, record)


class Restore:
    """A plan is tied to an authenticated batch, one source row and the live target."""

    def __init__(self, snapshot, key, *, root=PROJECT_ROOT, catalog=None):
        rows = selections(snapshot)
        require(key in rows, "请选择本批次预览列出的账号编号。")
        self.source, self.agent, self.row = rows[key]
        self.key, self.snapshot = key, snapshot
        self.owner = hub_config.local_machine() or "self"
        self.state = Path(root) / "state"
        self.catalog = catalog
        self.is_codex = self.agent == "codex"
        if self.is_codex:
            require(not hub_config.enabled() or hub_config.is_hub(), "请在 Hub 管理机上找回 Codex 账号。")
        else:
            self.store = Store(self.state / "client-accounts", registry.CLIENTS[self.agent], self.owner)

    def _read(self):
        if self.is_codex:
            return _codex_change(self.state, self.row, self.catalog)
        return _client_change(self.store, self.source, self.agent, self.row)

    def _confirmation(self, kind, revision):
        return policy.digest([self.snapshot, self.key, str(self.state.resolve()), self.owner,
                              kind, revision])[:24]

    def preview(self):
        kind, revision, _ = self._read()
        return kind, self._confirmation(kind, revision)

    def apply(self, confirmation, *, relist=False, rebuild=False):
        kind, token = self.preview()
        require(confirmation == token and kind != "keep", CHANGED)
        require(kind != "relist" or relist, "原档案仍在。请先核对，再明确选择重新登记。")
        require(kind != "rebuild" or rebuild, "原索引已丢失。请核对未结操作及限制后再明确选择停用重建。")
        if self.is_codex:
            return self._codex(confirmation)
        with self.store.acquire():
            kind, revision, state = self._read()
            require(self._confirmation(kind, revision) == confirmation and kind != "keep", CHANGED)
            if kind == "absent":
                self.store.save(state)
                return None
            if kind == "rebuild":
                state = dict(version=1, agent_id=self.agent, owner=self.owner, profiles={}, pause=None,
                             batches={"quota": None, "send": None}, active=None, restored_missing=True)
            row = self.row
            pid = "native" if row["id"] == "native" else uuid.uuid4().hex
            require(pid not in state["profiles"])
            if pid != "native":
                require(not (self.store.folder / "profiles").is_symlink())
                require(not registry.profile_home(self.store.root, self.store.client, pid).exists())
            with self.store.profile_lock(pid):
                p = new_profile(pid, row["name"], region=row["region"])
                p["disabled"] = row["disabled"] or row["restricted"] or bool(state.get("restored_missing"))
                if pid != "native":
                    p["identity"] = row["identity"]
                elif self.agent == "grok":
                    # Rebuilding a lost index can leave terminal observations on
                    # disk. Keep those files but require a newer observation.
                    previous, notice = grok_terminal.observation(self.store)
                    require(not notice, "请先在原机核对 Grok 终端记录，未更改账号。")
                    grok_observe.require_new_observation(p, previous)
                    if row["identity"] and "service" not in row["identity"]:
                        p["restored_grok"] = row["identity"]
                if row["observed_email"]:
                    p["restored_email"] = row["observed_email"]
                p["restore_source"] = [self.source["owner"], row["id"]]
                state["profiles"][pid] = p
                self.store.save(state)
            return pid

    def _codex(self, confirmation):
        root = self.state / "codex-accounts"
        codex.private_dir(root)
        with ExitStack() as locks:
            locks.enter_context(codex.lock_file(root / ".catalog.lock"))
            kind, revision, existing = self._read()
            require(kind in ("add", "relist") and self._confirmation(kind, revision) == confirmation, CHANGED)
            row = self.row
            if existing:
                directory, record = existing
                locks.enter_context(codex.lock_file(directory / ".lock"))
                require(self.preview()[1] == confirmation, CHANGED)
            else:
                pid = str(uuid.uuid4())
                directory = root / pid
                record = dict(id=pid, email=row["email"], account_id=row["account_id"], operation=None)

            def prepare():
                require(_stat(self.state / "account_memory.json") == revision[0], CHANGED)
                if not existing:
                    directory.mkdir(mode=0o700)
                record.update(login_required=True, restore_login=True)
                if not existing and (row["disabled"] or row["restricted"]):
                    record["disabled"] = {"at": codex.now(), "reason": "operatorConfirmedUnavailable"}
                codex.write_record(directory / "profile.json", record)

            memory = AccountMemory(self.state / "account_memory.json")
            memory.restore_identity(row["email"], row["account_id"], self.snapshot["captured_at"], prepare)
            return record["id"]
