"""One owner writes a provider's admission state and receipts at a time.

The stable advisory lock spans the child lifetime, including cleanup. Readers
need no lock to inspect a committed revision. The service never resumes a job
from disk on its own.
"""

from contextlib import contextmanager
import copy
import json
import os
import uuid

from agent_monitor import client_registry as registry
from agent_monitor.accounts.codex_accounts import ActionError, lock_file, now, private_dir, write_record


def new_profile(pid, name, model="", region=None):
    return {"id": pid, "name": name, "managed": pid != "native", "disabled": False,
            "model": model, "region": region, "identity": None, "bound": False, "conflict": False,
            "automatic": False, "quota": None, "last": {}, "hold": None}


def operation(action, status="pending"):
    return {"id": uuid.uuid4().hex, "action": action, "status": status, "reason": "", "updated_at": now()}


def pause(op, profile=None):
    result = {"id": uuid.uuid4().hex, "reason": op["reason"], "operation_id": op["id"], "created_at": now()}
    if profile:
        result["account_id"] = profile["id"]
    return result


def record_item(state, pid, op):
    state["profiles"][pid]["last"][op["action"]] = op
    if op.get("batch_id"):
        batch = state["batches"][op["action"]]
        if batch["id"] != op["batch_id"]:
            raise ValueError("unexpected batch change")
        item = next(i for i in batch["items"] if i["profile_id"] == pid)
        item["operation"] = op
        batch["updated_at"] = op["updated_at"]
        if not batch.get("closed_at"):
            batch["remaining"] = [i["profile_id"] for i in batch["items"]
                                  if i["operation"]["status"] in {"pending", "not_sent"}]


def interrupt(state):
    """Only invoked while holding the exclusive lease. No process can still commit the job."""
    active = state.get("active")
    if not active:
        return
    for item in active["items"]:
        op = item["operation"]
        if op["status"] not in {"pending", "running"}:
            continue
        if op["status"] == "running":
            if op.get("phase") == "preflight" and op["action"] == "send":
                op.update(status="not_sent", reason="检查中断，测试消息尚未派发。")
            else:
                op.update(status="unknown", reason="执行中断，原机未保存终态。请核对原操作，勿重复提交。")
            if op["action"] == "login":
                state["profiles"][item["profile_id"]].update(bound=False, automatic=False)
            if not state["pause"]:
                state["pause"] = pause(op)
        else:
            op.update(status="not_sent", reason="任务在派发前停止，可重新核实后续办。")
        op["updated_at"] = now()
        record_item(state, item["profile_id"], op)
    state["active"] = None


def _commit(path, value):
    write_record(path, value)
    # Durability also covers the rename on a power loss.
    handle = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


class Store:
    def __init__(self, root, client, owner):
        self.root, self.client, self.owner = root, client, owner
        self.folder = root / client.id

    def read(self):
        value = registry.read_state(self.root, self.client)
        if value is None:
            return {"version": 1, "agent_id": self.client.id, "owner": self.owner, "revision": "initial",
                    "profiles": {"native": new_profile("native", "原生默认")},
                    "pause": None, "batches": {"send": None, "quota": None}, "active": None}
        if value.get("owner") != self.owner:
            raise ActionError("账号记录属于另一台机器。请在原机核对，恢复后再重新确认。", 409)
        return value

    def save(self, state):
        # Even a name-only registration has an owner. Keep that distinction
        # from a clean installation if the index is accidentally deleted.
        private_dir(self.folder / "profiles")
        state["revision"] = uuid.uuid4().hex
        _commit(self.folder / "accounts.json", state)

    def archive(self, value):
        # Save a replaced batch, unresolved operation or original hold before
        # a new action can displace it. Never archive a process or login code.
        if value and registry.valid_id(value.get("id")):
            path = private_dir(self.folder / "history") / (value["id"] + ".json")
            # A reconciled index entry is a summary, never a replacement for
            # the original terminal receipt used to settle older batches.
            if value.get("recovered") and path.is_file():
                return
            _commit(path, value)

    def past_batch(self, batch_id):
        """Follow a saved batch link on demand, never a filename from the browser."""
        error = ActionError("无法读取该批次，请在原机核对历史回执。", 404)
        if not registry.valid_id(batch_id):
            raise error
        self.read()  # Enforce owner and registry boundaries even on a historical read.
        path = self.folder / "history" / (batch_id + ".json")
        if path.parent.is_symlink() or path.is_symlink():
            raise error
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise error from None
        if (not isinstance(value, dict) or value.get("id") != batch_id
                or value.get("owner") != self.owner or value.get("agent_id") != self.client.id
                or value.get("action") not in ("send", "quota") or not isinstance(value.get("items"), list)):
            raise error
        for item in value["items"]:
            self._settle(item["operation"])
        return value

    def _settle(self, op):
        """Only an exact, terminal owner receipt can turn uncertainty into success."""
        if (not op or op.get("action") != "send" or op.get("status") != "unknown"
                or not registry.valid_id(op.get("id")) or op.get("owner") != self.owner):
            return False
        path = self.folder / "history" / (op["id"] + ".json")
        try:
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                return False
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return False
        if (not isinstance(receipt, dict) or receipt.get("status") != "completed"
                or receipt.get("agent_id") != self.client.id or not op.get("identity")
                or any(receipt.get(k) != op.get(k) for k in (
                    "id", "action", "batch_id", "owner", "profile_id", "identity", "model", "connection"))):
            return False
        from agent_monitor.accounts.client_policy import result_fields
        verified = result_fields(receipt)
        if not (verified.get("session_id") or verified.get("request_id")):
            return False
        op.update(verified, agent_id=self.client.id, recovered=True, status="completed",
                  updated_at=receipt.get("updated_at") or op["updated_at"],
                  reason="已从原机找回同一操作的完成回执。",
                  followup="请核对配额更新时间，需要时单独刷新。")
        return True

    def _settle_index(self, state):
        changed = False
        batch = state["batches"].get("send")
        for profile in state["profiles"].values():
            op = profile.get("last", {}).get("send")
            if self._settle(op):
                changed = True
                if batch and op.get("batch_id") == batch["id"]:
                    record_item(state, profile["id"], op)
                    batch["updated_at"] = now()
        return changed

    def acquire(self):
        private_dir(self.root)
        private_dir(self.folder)
        return lock_file(self.folder / "control.lock")

    def recover(self):
        state = self.read()
        active = state.get("active")
        if active:
            interrupt(state)
        if self._settle_index(state) or active:
            self.save(state)
        return state

    def snapshot(self, *, observed=False):
        state = self.read()
        if state.get("active") or any(p.get("last", {}).get("send", {}).get("status") == "unknown"
                                      for p in state["profiles"].values()):
            if observed:
                raise ActionError("客户端操作仍需核实，未更改已有回执。", 409)
            try:
                guard = self.acquire()
            except ActionError as exc:
                if exc.status != 409:
                    raise
            else:
                with guard:
                    return self.recover()
        return state

    @contextmanager
    def edit(self):
        with self.acquire():
            state = self.recover()
            yield state
            self.save(state)

    def profile_lock(self, pid):
        if not (pid == "native" or registry.valid_id(pid)):
            raise ActionError("账号不存在。", 404)
        return lock_file(self.folder / (pid + ".lock"))

    def create_home(self, profile):
        home = registry.profile_home(self.root, self.client, profile["id"])
        if profile["managed"]:
            for parent in (home.parent.parent, home.parent, home):
                private_dir(parent)
        return home

    def queue(self, state, action, profiles, *, batch, resume, connection, automatic=False):
        old = state["batches"].get(action)
        batch_id = (resume or uuid.uuid4().hex) if batch else None
        items = []
        for profile in profiles:
            op = operation(action)
            if batch_id:
                op["batch_id"] = batch_id
            op["owner"] = self.owner
            op["profile_id"] = profile["id"]
            op["identity"] = copy.deepcopy(profile.get("identity"))
            op["model"] = profile["model"]
            op["automatic"] = automatic
            op["connection"] = connection
            previous = profile["last"].get(action)
            if previous and (not previous.get("automatic") or previous["status"] != "completed"):
                self.archive(previous)
            if resume:
                previous = next(i["operation"] for i in old["items"] if i["profile_id"] == profile["id"])
                self.archive(previous)
                op["continues"] = previous["id"]
            items.append({"profile_id": profile["id"], "name": profile["name"], "operation": op})
        if batch and not resume:
            self.archive(old)
            state["batches"][action] = {"id": batch_id, "action": action, "items": items,
                                       "owner": self.owner, "agent_id": self.client.id,
                                       "previous_batch_id": old["id"] if old else None,
                                       "created_at": now(), "updated_at": now(), "remaining": []}
        state["active"] = {"id": batch_id or items[0]["operation"]["id"], "action": action, "items": list(items)}
        for item in items:
            record_item(state, item["profile_id"], item["operation"])
        self.save(state)
        return items
