"""Bounded, local provider admission shared by processes using one state root.

This is a local precaution, not a statement about a provider's account policy.
The stable lock covers admission, the entire operation and child cleanup.
"""

import fcntl
import hashlib
import json
import math
import os
import threading
import time
import uuid
from pathlib import Path
from agent_monitor import diagnostics


# Status reconciliation holds this guard only for local metadata reads and writes.
LOCAL_RECONCILE_TIMEOUT = 5


class Paused(RuntimeError):
    pass


class Busy(RuntimeError):
    pass


def pause_summary(pause):
    return "暂停标识：%s；%s" % (pause["id"], diagnostics.failure_summary(pause.get("failure")))


class Controls:
    def __init__(self, root):
        self.root = Path(root)

    def _path(self, provider):
        if provider not in ("codex", "claude"):
            raise ValueError("Unsupported provider")
        return self.root / (provider + ".json")

    def read(self, provider):
        path = self._path(provider)
        try:
            value = json.loads(path.read_text())
            if not isinstance(value, dict) or value.get("version") != 1:
                raise ValueError()
            for key in ("acknowledgements", "profile_commits", "devices"):
                items = value.get(key, {})
                if (not isinstance(items, dict) or any(not isinstance(item, dict)
                        or not isinstance(item.get("id"), str) for item in items.values())):
                    raise ValueError()
            for key in ("active", "pause"):
                item = value.get(key)
                if item is not None and (not isinstance(item, dict) or not isinstance(item.get("id"), str)):
                    raise ValueError()
            released = value.get("released_at", 0)
            if type(released) not in (float, int) or not math.isfinite(released):
                raise ValueError()
            return value
        except FileNotFoundError:
            return {"version": 1}
        except (OSError, ValueError, TypeError):
            return {"version": 1, "pause": {"id": "unreadable", "reason": "stateUnreadable"}}

    def _save(self, provider, value):
        path = self._path(provider)
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(value, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _lock(self, provider, cancelled, timeout):
        path = self._path(provider).with_suffix(".lock")
        if timeout == 0 and provider == "codex" and self.root.name == "upstream_controls":
            # Status repair owns the guard exclusively. Admissions may reach the
            # provider lock together and still refuse a genuine operation immediately.
            with self._file_lock(path.with_suffix(".reconcile.lock"), cancelled, LOCAL_RECONCILE_TIMEOUT,
                                 mode=fcntl.LOCK_SH):
                return self._file_lock(path, cancelled, 0)
        return self._file_lock(path, cancelled, timeout)

    def _file_lock(self, path, cancelled, timeout, *, mode=fcntl.LOCK_EX):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+")
        deadline = time.monotonic() + timeout
        try:
            while True:
                if cancelled.is_set():
                    raise Busy("操作已取消，未开始新的上游请求。")
                try:
                    fcntl.flock(handle, mode | fcntl.LOCK_NB)
                    return handle
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        if mode == fcntl.LOCK_SH:
                            raise Busy("本机仍在整理上次请求的状态，本次未发出请求。")
                        raise Busy("同一服务已有操作，本次未发出请求。")
                    cancelled.wait(min(.1, max(0, deadline - time.monotonic())))
        except BaseException:
            handle.close()
            raise

    def current(self, provider):
        """Reconcile only previously decided or provably undispatched shared work."""
        state = self.read(provider)
        if not self._can_reassess(provider, state):
            return state
        path = self._path(provider).with_suffix(".lock")
        cancelled = threading.Event()
        try:
            with self._file_lock(path.with_suffix(".reconcile.lock"), cancelled, 0), self._file_lock(path, cancelled, 0):
                state = self.read(provider)
                self._reassess_locked(provider, state)
        except Busy:
            pass
        return state

    def _can_reassess(self, provider, state):
        if provider != "codex" or self.root.name != "upstream_controls":
            return False
        pause, active = state.get("pause"), state.get("active")
        if active:
            preflight = active.get("account_preflight")
            if not isinstance(preflight, dict):
                return False
            if not pause:
                return "shared_probe_id" not in preflight
            return (preflight.get("shared_pause_id") == pause.get("id") and preflight.get("shared_probe_id")
                    and preflight["shared_probe_id"] == (pause.get("probe_attempt") or {}).get("id"))
        if not pause or pause.get("reason") != "operationFailed" or pause.get("probe_attempt"):
            return False
        source = pause.get("source") or {}
        prior = (state.get("acknowledgements") or {}).get(source.get("profile_id")) or {}
        return (source.get("action") == "login" and prior == {
            "reason": pause["reason"], "id": pause["id"], "source": source})

    def _reassess_locked(self, provider, state):
        if not self._can_reassess(provider, state):
            return
        from agent_monitor.accounts import account_holds
        if state.get("active"):
            if not account_holds.restore_preflight(self, state["active"]):
                return
            state["last_undispatched"] = state.pop("active")
            if state.get("pause"):
                state["pause"].pop("probe_attempt")
        else:
            if not account_holds.previously_reviewed_login(self, state):
                return
            state["last_pause"] = state.pop("pause")
        self._save(provider, state)

    def acquire(self, provider, *, cancelled=None, timeout=0, interval=0, probe_pause_id=None, replacement=False,
                before_probe=None, before_start=None, before_ordinary=None, recovery_profile=None,
                account_preflight=None, upstream_lease=None):
        cancelled = cancelled or threading.Event()
        handle = self._lock(provider, cancelled, timeout)
        try:
            state = self.read(provider)
            self._reassess_locked(provider, state)
            if state.get("active") and not state.get("pause"):
                phase = None
                if provider == "codex" and state["active"].get("recovery_profile"):
                    from agent_monitor.accounts.codex_accounts import shared_request_phase
                    phase = shared_request_phase(self, state)
                if phase == "cleanup":
                    raise Busy("已有配额读数，尚未确认原请求进程已退出；请稍后更新状态。")
                if phase != "finished":
                    state["pause"] = {"id": uuid.uuid4().hex, "reason": "interrupted", "at": time.time()}
                state.pop("active", None)
                self._save(provider, state)
            if probe_pause_id is not None:
                pause = state.get("pause")
                if not pause or pause["id"] != probe_pause_id or pause["id"] == "unreadable":
                    raise Paused("暂停状态已变化或无法读取，未开始探测。")
                if "probe_attempt" in pause or state.get("active") or (replacement and pause.get("replacement_attempt")):
                    raise Paused("该暂停的探测机会已使用或有未闭合操作，未开始新的请求。")
            elif state.get("pause"):
                raise Paused("本机已暂停该服务的自动请求；%s。请先核对原始失败并明确解除本地暂停。" %
                             pause_summary(state["pause"]))
            elif before_ordinary is not None:
                before_ordinary(state)
            delay = max(0, state.get("released_at", 0) + interval - time.time())
            if cancelled.wait(min(delay, interval)):
                raise Busy("操作已取消，未开始新的上游请求。")
            if before_start is not None:
                before_start()
            if probe_pause_id is not None:
                if before_probe is not None:
                    before_probe(state)
                # Consumed in the same durable write as active, before any child.
                pause["probe_attempt"] = {"id": uuid.uuid4().hex, "at": time.time()}
            state["active"] = {"id": uuid.uuid4().hex, "at": time.time()}
            if account_preflight is not None:
                state["active"]["account_preflight"] = dict(account_preflight)
                if probe_pause_id:
                    state["active"]["account_preflight"].update(
                        shared_pause_id=probe_pause_id, shared_probe_id=pause["probe_attempt"]["id"])
            if upstream_lease is not None:
                state["active"]["upstream_lease"] = upstream_lease
            if recovery_profile:
                state["active"]["recovery_profile"] = recovery_profile
            self._save(provider, state)
            return Lease(self, provider, handle, state)
        except BaseException:
            handle.close()
            raise

    def resume(self, provider, expected_id, *, saved_quota_503=False, before_resume=None):
        handle = self._lock(provider, threading.Event(), 0)
        try:
            state = self.read(provider)
            pause = state.get("pause")
            if not pause or pause["id"] != expected_id:
                raise Paused("暂停状态已变化，请刷新页面后重新核对。")
            if pause["id"] == "unreadable":
                raise Paused("保护状态无法读取，请修复本机状态文件；不能直接解除。")
            if before_resume is not None:
                before_resume(pause)
            if saved_quota_503:
                pause["quota_rechecked_at"] = time.time()
            self.acknowledge_locked(provider, state)
        finally:
            handle.close()

    def acknowledge_locked(self, provider, state, *, reviewed_unconfirmed=False):
        pause = state["pause"]
        # Preserve a legacy explicitly released source before another
        # account replaces the compatibility last_pause slot.
        legacy = state.get("last_pause") or {}
        if ((legacy.get("source") or {}).get("profile_id") not in state.get("acknowledgements", {})):
            _remember_acknowledgement(state, legacy)
        _remember_acknowledgement(state, pause)
        if reviewed_unconfirmed:
            state["acknowledgements"][pause["source"]["profile_id"]]["reviewed_unconfirmed"] = True
        state["last_pause"] = pause
        state.pop("pause", None)
        state.pop("active", None)
        self._save(provider, state)

    def record_recovery(self, receipt, *, attempt_id, block=None):
        """Attach one historical result without overwriting a later operation."""
        handle = self._lock("codex", threading.Event(), 0)
        try:
            state = self.read("codex")
            requested = receipt["request"]["pause_id"]
            matching = next((p for p in (state.get("pause") or {}, state.get("last_pause") or {})
                           if p.get("id") == requested and attempt_id
                           and (p.get("probe_attempt") or p.get("replacement_attempt") or {}).get("id") == attempt_id
                           ), None)
            if (state.get("active") or not matching
                    or (state.get("pause") or {}).get("id") != receipt.get("pause_id")):
                raise Paused("恢复记录对应的暂停已变化或操作未结束；未覆盖现有记录。")
            if receipt.get("ok") is True and block is not None:
                receipt = dict(receipt, reading_observed_at=(block.get("quota_observation") or {}).get("observed_at"))
            state["last_recovery"] = {**receipt, "original_pause": _pause_snapshot(matching)}
            self._save("codex", state)
        finally:
            handle.close()


def _remember_acknowledgement(state, pause):
    source = (pause or {}).get("source") or {}
    if source.get("profile_id") and source.get("operation_id"):
        receipt = {"id": pause["id"], "reason": pause.get("reason"), "source": dict(source)}
        if source.get("action") == "send":
            facts = pause.get("failure") or {}
            receipt["failure"] = {key: facts.get(key) for key in ("stage", "account_profile", "account_fingerprint")}
        state.setdefault("acknowledgements", {})[source["profile_id"]] = receipt


def _pause_snapshot(pause):
    return {"id": pause.get("id"), "at": pause.get("at"),
            "failure": diagnostics.safe_failure(pause.get("failure"))}


def incident_location(pause):
    """Compare a recorded login location only within this event, across credential changes."""
    location = (pause.get("failure") or {}).get("source_digest")
    if location and pause.get("id"):
        return hashlib.sha256(json.dumps([pause["id"], location]).encode()).hexdigest()
    return None


def recovery_machine(receipt, owner, *, profile_hold=False):
    """Only local scheduled checks can omit the machine from their request."""
    request = receipt.get("request") or {}
    if "machine" in request or receipt.get("automatic") is not True or request.get("operation_id"):
        return request.get("machine")
    if "pause_scope" not in request and request.get("mode") in ("temporary_quota_transport", "temporary_quota_503"):
        return owner
    # A discovered profile can also verify a replacement credential during collection.
    failure = (receipt.get("original_pause") or {}).get("failure") or {}
    if (profile_hold and request.get("pause_scope") == "profile" and "mode" not in request
            and request.get("profile") and request["profile"] == failure.get("account_profile")
            and failure.get("upstream_code") == "token_revoked" and failure.get("source_digest")):
        return owner
    return None


def recovery_receipt(state):
    """Read old receipts without inventing a link to an unrelated later pause."""
    receipt = state.get("last_recovery")
    if not isinstance(receipt, dict):
        return None
    result = dict(receipt)
    # Only pre-snapshot receipts may use the compatibility slot. Never
    # replace a contradictory or incomplete snapshot with a matching one.
    original = receipt.get("original_pause", state.get("last_pause"))
    requested = (receipt.get("request") or {}).get("pause_id")
    if requested and isinstance(original, dict) and original.get("id") == requested:
        result["original_pause"] = _pause_snapshot(original)
    else:
        result.pop("original_pause", None)
    return result


class Lease:
    def __init__(self, controls, provider, handle, state):
        self.controls, self.provider, self.handle, self.state = controls, provider, handle, state

    def finish_request(self, *, local_commit=None):
        """End this confirmed upstream attempt while still owning the provider lock."""
        if self.handle.closed or not self.state.get("active") or self.controls.read(self.provider) != self.state:
            raise Busy("请求记录已变化，保留保护状态。")
        completed = dict(self.state)
        if local_commit:
            pause = completed["pause"]
            completed["pause"] = {**pause, "local_commit": {**local_commit, "probe_id": pause["probe_attempt"]["id"]}}
        completed.pop("active")
        completed["released_at"] = time.time()
        self.controls._save(self.provider, completed)
        self.state.clear()
        self.state.update(completed)

    def pause(self, reason="unknown", *, failure=None, source=None):
        # Only fixed internal categories belong here; never upstream bodies/tokens.
        if self.state.get("pause"):
            self.state["last_pause"] = self.state["pause"]
        pause = {"id": uuid.uuid4().hex, "reason": reason, "at": time.time()}
        if failure:
            pause["failure"] = diagnostics.safe_failure(failure)
        if source:
            pause["source"] = {
                "profile_id": str(uuid.UUID(source["profile_id"])),
                "operation_id": str(uuid.UUID(source["operation_id"])),
                "action": source["action"] if source["action"] in ("quota", "login", "send") else "unknown",
            }
        self.state["pause"] = pause
        self.controls._save(self.provider, self.state)
        return pause

    def close(self, *, completed=True):
        if self.handle.closed:
            return
        try:
            if completed:
                self.state.pop("active", None)
                self.state["released_at"] = time.time()
                self.controls._save(self.provider, self.state)
        finally:
            self.handle.close()


def main(argv=None):
    import argparse
    import subprocess
    import sys
    parser = argparse.ArgumentParser(description="查看或解除本机上游请求暂停；不会调用上游服务。")
    settled_actions = ("allow-settled-resume", "settled-resume-status", "revoke-settled-resume", "resume-settled")
    auto_actions = ("allow-auto-settled-resume", "auto-settled-resume-status", "revoke-auto-settled-resume")
    parser.add_argument("action", choices=("status", "resume", "allow-browser-recovery", "revoke-browser-recovery", *settled_actions, *auto_actions))
    parser.add_argument("provider", choices=("codex", "claude"))
    parser.add_argument("--pause-id", help="核对原因后，填入 status 显示的当前暂停标识")
    parser.add_argument("--profile-id", help="原账号卡片的 profile UUID")
    parser.add_argument("--managed-accounts", action="store_true", help="本管理端当前及今后的全部受管 Codex 账号")
    parser.add_argument("--device-fingerprint", help="原设备本机登记返回的指纹")
    from agent_monitor.paths import state_path
    parser.add_argument("--state-root", type=Path, default=state_path("upstream_controls"))
    args = parser.parse_args(argv)
    controls = Controls(args.state_root)
    if args.managed_accounts and args.action not in auto_actions:
        parser.error("--managed-accounts 仅用于自动解除许可。")
    if args.action in (*settled_actions, *auto_actions):
        from agent_monitor.accounts import codex_accounts, settled_resume
        if args.provider != "codex" or args.device_fingerprint:
            parser.error("复验后解除暂停的许可只适用于本机 Codex 账号。")
        try:
            if args.action in auto_actions:
                if args.pause_id:
                    parser.error("自动许可不接受 --pause-id。")
                print(settled_resume.auto_operator(controls, args.action, args.profile_id, args.managed_accounts))
            else:
                print(settled_resume.operator(controls, args.action, args.profile_id, args.pause_id))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError, codex_accounts.ActionError) as exc:
            print(f"未完成本机暂停处置：{exc}", file=sys.stderr)
            return 1
        return 0
    if args.action in {"allow-browser-recovery", "revoke-browser-recovery"}:
        from agent_monitor.accounts import browser_permit
        enable = args.action == "allow-browser-recovery"
        if args.provider != "codex" or not args.profile_id or enable != bool(args.device_fingerprint):
            parser.error("请指定 codex 与 --profile-id；启用还须提供原设备的 --device-fingerprint。")
        try:
            browser_permit.configure(controls, args.profile_id, args.device_fingerprint)
        except (OSError, ValueError, Paused, Busy) as exc:
            print(f"许可设置未完成：{exc}", file=sys.stderr)
            return 1
        print("已启用此账号在原设备上的有限浏览器恢复许可。" if enable else "已撤销此账号的有限浏览器恢复许可。")
        return 0
    if args.action == "resume":
        if not args.pause_id:
            parser.error("解除前请先运行 status 核对暂停原因，再提供 --pause-id。")
        try:
            controls.resume(args.provider, args.pause_id)
        except (Paused, Busy, OSError) as exc:
            print(f"{args.provider} 本地暂停未解除：{exc}", file=sys.stderr)
            return 1
        print(f"{args.provider} 本地暂停已解除。未发出任何上游请求；这不证明上游已恢复，原始暂停记录保留。")
        return 0
    state = controls.read(args.provider)
    pause = state.get("pause")
    if pause:
        print(f"{args.provider} 本机请求已暂停。原因：{pause.get('reason', 'unknown')}；{pause_summary(pause)}。")
        print("请先核对原始失败、账号状态与服务端要求；确认后用 resume 和 --pause-id 解除本地暂停。")
    elif state.get("active"):
        print(f"{args.provider} 有未闭合的操作记录；可能仍在运行。异常退出后，下次调用将暂停，不会自动重试。")
    else:
        print(f"{args.provider} 当前没有本地通道暂停；未查询上游状态，账号独立限制仍可能生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
