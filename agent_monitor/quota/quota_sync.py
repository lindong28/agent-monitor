"""Independent machine quota observations; statistics still own membership."""

import copy
import json
import os
import selectors
import shlex
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, redirect_stdout
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path

from agent_monitor.quota.active_limits import ActiveRateLimits
from agent_monitor.quota.quota_messages import write_message
from agent_monitor.snapshots import sync_process
from agent_monitor import diagnostics
from agent_monitor.quota import quota_applicability
from parsers.accounts import quota_identity


MACHINE_TIMEOUT = 140


def round_timeout(machines):
    # Each selected machine owns one existing bounded query, plus worker cleanup.
    return max(1, len(machines)) * MACHINE_TIMEOUT + 20


def _time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0


# rate_limit_block publishes RateLimits with plan renamed to reading_plan.
# Membership, credential metadata and the latest attempt have separate clocks.
_CODEX_READING = tuple("reading_plan" if f.name == "plan" else f.name for f in fields(ActiveRateLimits))


def _keep_native_reading(current, incoming, provider):
    from agent_monitor.quota.quota_service import quota_time
    before, after = quota_time(current, provider), quota_time(incoming, provider)
    if before != after or provider != "codex":
        return before > after
    # A blocked check on an older Hub could preserve the observation but
    # lose its permission fields. Prefer the intact copy only for that same
    # member's identical active reading. Never extend a hold to another one.
    if not current.get("account_id") or not current.get("account_label"):
        return False
    left = quota_applicability.observation(current.get("quota_observation"))
    right = quota_applicability.observation(incoming.get("quota_observation"))
    if not left or not right or left["source"] != "active_query" or right["source"] != "active_query":
        return False
    if not left["observed_at"] or left["observed_at"] != right["observed_at"]:
        return False
    windows = ("additional_windows", "five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at")
    access = ("codex_quota_available", "ordinary_usage_allowed", "spend_control_reached", "rate_limit_reached_type")
    return (all(current.get(k) == incoming.get(k) for k in windows)
            and any(current.get(k) is not None for k in access)
            and all(incoming.get(k) is None for k in access))


def _copy_native_reading(target, selected, provider):
    """Copy one admitted observation, clearing facts absent from legacy readings."""
    if provider != "codex":
        for key in ("five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at",
                    "updated_at", "quota_observation", "reset_credits"):
            target[key] = selected.get(key)
        return
    for key in _CODEX_READING:
        if key in selected:
            target[key] = selected[key]
        else:
            target.pop(key, None)
    if "reading_plan" in target or "credential_plan" in target:
        target["account_plan"] = target.get("reading_plan") or target.get("credential_plan")
    else:
        target["account_plan"] = selected.get("account_plan")


def _merge_query_result(base, incoming, provider, record_at, published_at):
    """Keep a Codex check together even when both paths carry the same old reading."""
    from agent_monitor.quota.quota_service import check_timestamp, copy_check_outcome
    checked, candidate = check_timestamp(base), check_timestamp(incoming)
    if (provider == "codex" or base.get("egress_recheck") or incoming.get("egress_recheck")) and checked and candidate:
        # Publication time can break a tie (e.g. a released hold), never replace
        # the actual attempt or a later decision to skip an automatic batch.
        if (checked, published_at) > (candidate, record_at):
            return base.get("refresh_error")
        from agent_monitor.quota import egress_recheck
        prior = dict(base)
        copy_check_outcome(base, incoming)
        egress_recheck.preserve_receipt(base, incoming, prior)
        base["signed_out"] = incoming.get("signed_out", False)
        return incoming.get("refresh_error")

    # Older exporters lack comparable check clocks. Preserve explicit failures.
    for field in ("refresh_failure", "refresh_pause", "refresh_skip", "egress_recheck", "query_state"):
        if field in incoming:
            base[field] = incoming[field]
    base["signed_out"] = incoming.get("signed_out", False)
    error = incoming.get("refresh_error")
    if published_at > record_at and base.get("refresh_error") and not error:
        return base["refresh_error"]
    return error


def _validate(payload):
    if (not isinstance(payload, dict)
            or set(payload) != {"schema_version", "source_host_identity", "exporter_commit", "rate_limits"}
            or payload["schema_version"] != 1
            or not isinstance(payload["source_host_identity"], str)
            or not payload["source_host_identity"]
            or not isinstance(payload["exporter_commit"], str)
            or len(payload["exporter_commit"]) != 40
            or any(c not in "0123456789abcdef" for c in payload["exporter_commit"])
            or not isinstance(payload["rate_limits"], dict)
            or set(payload["rate_limits"]) != {"claude", "codex"}
            or not all(isinstance(b, dict) for b in payload["rate_limits"].values())):
        raise ValueError("配额查询返回的来源或格式无效")


@diagnostics.measured("quota.query_worker")
def run_queries(machines, complete):
    """Stream small results; never acquire a generation lease or publish a DB."""
    expected = {m.name for m in machines}
    seen = set()
    done = False
    with sync_process.supervised_worker(module="agent_monitor.quota.quota_sync", text=False) as process:
        process.stdin.write((json.dumps([m.as_config_dict() for m in machines]) + "\n").encode())
        process.stdin.flush()
        deadline = time.monotonic() + round_timeout(machines)
        buffer = b""
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError("配额刷新超时，请重试")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    value = json.loads(line)
                    if done:
                        raise ValueError("配额查询结束后仍返回数据")
                    if value == {"done": True}:
                        done = True
                        continue
                    if (not isinstance(value, dict) or set(value) != {"machine", "payload", "error"}
                            or value["machine"] not in expected or value["machine"] in seen
                            or (value["payload"] is None) == (value["error"] is None)
                            or (value["error"] is not None and not isinstance(value["error"], str))):
                        raise ValueError("配额查询进度无效")
                    if value["payload"] is not None:
                        _validate(value["payload"])
                    if value["error"] or any(block.get("refresh_error") for block in
                                             (value["payload"] or {}).get("rate_limits", {}).values()):
                        diagnostics.monitor.outcome("source_failure")
                    seen.add(value["machine"])
                    complete(value["machine"], value["payload"], value["error"])
        if process.wait(timeout=max(.1, deadline - time.monotonic())) or not done or seen != expected or buffer:
            raise RuntimeError("配额查询未完整结束，请重试")


class Manager:
    def __init__(self, path, on_complete=None):
        self.path = Path(path)
        self.on_complete = on_complete
        self.condition = threading.Condition()
        self.requested = self.completed = self.revision = 0
        self.running = False
        self.stopping = False
        self.thread = None
        self.threads = []
        self.pending = ()
        self.errors = {}
        self.machines = ()
        self.records = {}
        self.load_error = None
        self.local_cache_error = None
        self.recovering = False
        try:
            data = json.loads(self.path.read_text())
            if set(data) != {"version", "machines"} or data["version"] != 1 or not isinstance(data["machines"], dict):
                raise ValueError()
            for record in data["machines"].values():
                if (set(record) != {"ssh_host", "payload", "error", "attempted_at"}
                        or not isinstance(record["ssh_host"], str)
                        or not _time(record["attempted_at"])
                        or (record["error"] is not None and not isinstance(record["error"], str))):
                    raise ValueError()
                if record["payload"] is not None:
                    _validate(record["payload"])
            self.records = data["machines"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError):
            self.load_error = "保存的配额查询结果不可读，请刷新重试"

    @contextmanager
    def recovery_scope(self):
        """Keep refresh exclusion through the caller's response delivery."""
        with self.condition:
            if self.running or self.recovering:
                # Preserve the busy response's original condition-lock scope.
                yield False
                return
            self.recovering = True
        try:
            yield True
        finally:
            with self.condition:
                self.recovering = False

    def recovery_status(self, machine, *, profile=None, pause_scope=None, incident=False):
        from agent_monitor.snapshots import generation
        from agent_monitor.quota import quota_recovery
        with generation.generation_admission_snapshot() as admission:
            current = next((item for item in admission.admitted if item.host == machine.name), None)
            if current is None:
                raise ValueError("目标机器尚未通过来源确认。")
            identity = current.meta["source_host_identity"]
        options = {"profile": profile, "pause_scope": pause_scope} if pause_scope is not None else {}
        if incident:
            options["incident"] = True
        status = quota_recovery.read_status(machine, **options)
        if pause_scope == "native" and (status.get("native_source") is not True
                or status.get("pause_scope") != "account" or (status.get("account") or {}).get("quota_profile") != ""):
            raise ValueError("目标机器未确认原生登录的账号范围，请核对版本和原始来源。")
        if status.get("source_host_identity") != identity:
            raise ValueError("目标机器身份变化，未采纳状态；请先重新采集确认来源。")
        return {**status, "machine": machine.name}

    def recover(self, machine, value, *, network_route=None, device_confirmation=None):
        """Admit and persist one recovery receipt while recovery_scope is held."""
        from agent_monitor.snapshots import generation
        from agent_monitor.quota import quota_recovery
        try:
            with generation.generation_admission_snapshot() as admission:
                current = next((item for item in admission.admitted if item.host == machine.name), None)
                if current is None:
                    return {"ok": False, "started": False, "reason": "source_unavailable", "error": "目标机器尚未通过来源确认。"}, 409
                meta = dict(current.meta)
                limits = self.merge(current, machine)
            status = self.recovery_status(machine, **({"profile": value.get("profile"), "pause_scope": value.get("pause_scope")}
                if value.get("pause_scope") else {}))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return {"ok": False, "started": False, "reason": "source_unavailable",
                    "error": "本次检查未启动，未能核实目标机器的账号和暂停状态。请先更新状态。"}, 503
        before = status.get("account") or {}
        if (value.get("profile", "") != before.get("quota_profile", "") or
                (before.get("account_id"), before.get("account_label")) != (value["account_id"], value["account_label"])):
            return {"ok": False, "started": False, "reason": "task_changed", "error": "页面账号已变化，请重新核对。"}, 409
        if status.get("active") or (status.get("pause") or {}).get("probe_attempt"):
            return {"ok": False, "started": False, "reason": "operation_busy", "error": "已有操作占用，请更新状态核对。"}, 409
        if before.get("blocked_reason") or (status.get("pause") or {}).get("id") != value["pause_id"]:
            return {"ok": False, "started": False, "reason": "task_changed",
                    "error": before.get("blocked_reason") or "暂停状态已变化，请重新读取状态。"}, 409
        receipt = quota_recovery.run(machine, value, **({"network_route": network_route} if network_route else {}),
                                     **({"device_confirmation": device_confirmation} if device_confirmation else {}))
        # Only this owner's admission checks above can certify non-dispatch.
        # A worker (including a remote executable) cannot reopen the action.
        receipt = {k: v for k, v in receipt.items() if k not in ("started", "reason", "retry_after_seconds")}
        if receipt.get("ok"):
            block = receipt.get("block") or {}
            if (receipt.get("source_host_identity") != meta["source_host_identity"]
                    or (block.get("account_id"), block.get("account_label")) != (value["account_id"], value["account_label"])):
                raise ValueError("recovery identity mismatch")
            # A signed-in independent provider may have no observation yet.
            recovered_limits = {p: dict(limits.get(p) or {}) for p in ("claude", "codex")}
            if value.get("profile"):
                from agent_monitor.quota.quota_service import _merge_managed_accounts
                if block.get("account_profile") != value["profile"]:
                    raise ValueError("recovery source mismatch")
                recovered_limits["codex"]["managed_accounts"] = _merge_managed_accounts(
                    recovered_limits["codex"].get("managed_accounts"), [block])
            else:
                recovered_limits["codex"] = {**block, "managed_accounts": recovered_limits["codex"].get("managed_accounts", [])}
            from agent_monitor.quota.quota_service import clear_pause_projection
            for row in [recovered_limits["codex"], *recovered_limits["codex"].get("managed_accounts", [])]:
                if not value.get("pause_scope"):
                    clear_pause_projection(row, shared_only=True)
                elif (row.get("refresh_pause") or {}).get("id") == value["pause_id"]:
                    clear_pause_projection(row)
            payload = {"schema_version": 1, "source_host_identity": receipt["source_host_identity"],
                       "exporter_commit": receipt["exporter_commit"], "rate_limits": recovered_limits}
            _validate(payload)
            with self.condition:
                self.records[machine.name] = {"ssh_host": machine.ssh_host, "payload": payload,
                    "attempted_at": datetime.now(timezone.utc).isoformat(), "error": None}
                write_message(self.path, {"version": 1, "machines": self.records})
                self.revision += 1
            from agent_monitor.quota.codex_quota import safe_auth_recovery
            auth_result = safe_auth_recovery(receipt.get("authentication_recovery"))
            receipt = {"ok": True, "message": ("有效读数已保存，此账号的配额查询已恢复。"
                       if value.get("pause_scope") else "有效读数已保存，目标机器的 Codex 自动查询已恢复。"),
                       **({"record_error": receipt["record_error"]} if receipt.get("record_error") else {}),
                       "network": receipt.get("network", {"coverage": "unavailable", "events": []}),
                       **({"network_context": receipt["network_context"]} if receipt.get("network_context") else {})}
            if auth_result:
                receipt["authentication_recovery"] = auth_result
        return receipt, 200 if receipt.get("ok") else 409

    def request(self, machines):
        with self.condition:
            if self.recovering:
                raise RuntimeError("一次性恢复正在进行，请等待回执。")
            if self.stopping:
                raise RuntimeError("配额刷新正在关闭，请稍后重试")
            machines = tuple(machines)
            if self.running:
                if machines != self.machines:
                    raise RuntimeError("已有配额刷新正在运行；本轮结束后再刷新新的机器范围。")
                return self.requested
            self.requested += 1
            self.machines = machines
            ticket = self.requested
            if not self.running:
                self.running = True
                self.pending = tuple(m.name for m in machines)
                try:
                    self.thread = threading.Thread(target=self._run, name="agent-monitor-quota", daemon=True)
                    self.threads = [t for t in self.threads if t.is_alive()] + [self.thread]
                    self.thread.start()
                except Exception:
                    self.running = False
                    self.completed = ticket
                    self.errors = {m.name: "配额刷新任务未能启动，请重试" for m in machines}
                    self.condition.notify_all()
            return ticket

    @contextmanager
    def managed_recovery_publication(self, machine, profile, block, *, expected_source):
        """Publish an already obtained observation; never query a provider.

        Keep view readers excluded through the caller's local commit. A failed
        commit restores this publication without issuing another upstream read.
        """
        from agent_monitor.snapshots import generation, exporter
        from agent_monitor.quota.quota_service import _merge_managed_accounts, clear_pause_projection
        if block.get("account_profile") != profile or not quota_applicability.current_window(block):
            raise ValueError("恢复读数的账号来源或当前有效窗口不匹配。")
        with generation.generation_admission_snapshot() as admission:
            current = next((item for item in admission.admitted if item.host == machine.name), None)
            if current is None or current.meta["source_host_identity"] != expected_source:
                raise ValueError("重新授权后的配额来源已变化，未发布读数。")
            check = self._check_self_source(current, machine)
            with self.condition:
                limits = self._merge_checked(current, machine, check)
                existing = (limits.get("codex") or {}).get("managed_accounts", [])
                registered = self._local_monitor_member(machine, profile, block, source_verified=check[0])
                published = any(row.get("account_profile") == profile
                           and quota_identity("codex", row.get("account_id"), row.get("account_label"))
                           == quota_identity("codex", block.get("account_id"), block.get("account_label"))
                           for row in existing)
                local_monitor = machine.is_self and profile.startswith("monitor-")
                if not (registered if local_monitor else published):
                    raise ValueError("恢复账号已不在正常配额页的来源中，未发布读数。")
                limits = {p: dict(limits.get(p) or {}) for p in ("claude", "codex")}
                limits["codex"]["managed_accounts"] = _merge_managed_accounts(existing, [block])
                for row in [limits["codex"], *limits["codex"]["managed_accounts"]]:
                    clear_pause_projection(row, shared_only=True)
                payload = {"schema_version": 1, "source_host_identity": expected_source,
                           "exporter_commit": exporter.exporter_version(), "rate_limits": limits}
                _validate(payload)
                before = copy.deepcopy(self.records)
                updated = copy.deepcopy(before)
                updated[machine.name] = {"ssh_host": machine.ssh_host, "payload": payload,
                    "attempted_at": datetime.now(timezone.utc).isoformat(), "error": None}
                write_message(self.path, {"version": 1, "machines": updated})
                self.records = updated
                self.revision += 1
                try:
                    yield
                except Exception:
                    write_message(self.path, {"version": 1, "machines": before})
                    self.records = before
                    self.revision += 1
                    raise

    def status(self):
        with self.condition:
            return {"running": self.running, "requested": self.requested, "completed": self.completed,
                    "pending_machines": list(self.pending), "errors": dict(self.errors),
                    "revision": self.revision, "cache_error": self.load_error or self.local_cache_error}

    def wait(self, ticket, timeout=None):
        with self.condition:
            if timeout is None:
                timeout = round_timeout(self.machines) + 5
            return self.condition.wait_for(lambda: self.completed >= ticket, timeout=timeout)

    def shutdown(self):
        with self.condition:
            self.stopping = True
            threads = list(self.threads)
        sync_process.shutdown()
        deadline = time.monotonic() + 5
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
            if thread.is_alive():
                raise RuntimeError("配额刷新尚未停止，拒绝重启")

    def _run(self):
        while True:
            with self.condition:
                ticket, machines = self.requested, self.machines
                self.pending = tuple(m.name for m in machines)
                self.errors = {}
            by_name = {m.name: m for m in machines}

            def complete(name, payload, error):
                with self.condition:
                    old = self.records.get(name, {})
                    if old.get("ssh_host") != by_name[name].ssh_host:
                        old = {}
                    previous = old.get("payload")
                    if payload is not None and previous is not None and payload["source_host_identity"] == previous["source_host_identity"]:
                        payload = copy.deepcopy(payload)
                        for provider, incoming in payload["rate_limits"].items():
                            before = previous["rate_limits"][provider]
                            if provider == "codex":
                                from agent_monitor.quota.quota_service import _merge_managed_accounts
                                incoming["managed_accounts"] = _merge_managed_accounts(before.get("managed_accounts"), incoming.get("managed_accounts", []))
                            identity = lambda b: quota_identity(provider, b.get("account_id"), b.get("account_label"))
                            if provider == "codex":
                                keep_before = _keep_native_reading(before, incoming, provider)
                            else:
                                keep_before = _time(before.get("updated_at")) > _time(incoming.get("updated_at"))
                            if identity(incoming) == identity(before) and keep_before:
                                _copy_native_reading(incoming, before, provider)
                    self.records[name] = {"ssh_host": by_name[name].ssh_host,
                                          "payload": payload if payload is not None else old.get("payload"),
                                          "attempted_at": datetime.now(timezone.utc).isoformat(),
                                          "error": error}
                    blocks = list((payload or {}).get("rate_limits", {}).values())
                    blocks += ((payload or {}).get("rate_limits", {}).get("codex") or {}).get("managed_accounts", [])
                    failures = [b.get("refresh_error") for b in blocks if b.get("refresh_error")]
                    if error or failures:
                        self.errors[name] = error or "；".join(str(v) for v in failures)
                    self.pending = tuple(n for n in self.pending if n != name)
                    self.revision += 1
                    try:
                        write_message(self.path, {"version": 1, "machines": self.records})
                        self.load_error = None
                    except OSError:
                        self.load_error = "配额已查询，但结果保存失败；重启后可能回到旧读数"
                        self.errors[name] = self.load_error
            try:
                run_queries(machines, complete)
            except Exception:
                # Never expose subprocess argv, provider output or credentials.
                with self.condition:
                    pending = self.pending
                for name in pending:
                    complete(name, None, "配额查询未能完成，请重试")
                if not pending:
                    with self.condition:
                        self.errors["worker"] = "配额查询进程未正常结束，请重试"
            with self.condition:
                self.completed = ticket
                self.condition.notify_all()
                if self.requested == ticket or self.stopping:
                    self.running = False
                    break
        if self.on_complete is not None and not self.stopping:
            self.on_complete()

    @staticmethod
    def _check_self_source(current, machine):
        if not machine or not machine.is_self:
            return False, None
        from agent_monitor.snapshots import generation
        try:
            with diagnostics.monitor.stage("quota_identity"):
                matches = generation.self_certified_host_identity() == current.meta.get("source_host_identity")
        except (OSError, ValueError, generation.GenerationError, subprocess.SubprocessError) as exc:
            diagnostics.monitor.record_failure("profile_read", exc)
            return False, "本机身份暂无法确认，未采纳本机配额补充结果。"
        if not matches:
            return False, "本机身份与当前配额来源不一致，未采纳本机配额补充结果。"
        return True, None

    def _local_monitor_member(self, machine, profile, block, *, source_verified=False):
        from agent_monitor.quota.quota_service import monitor_profile_matches
        return bool(source_verified and machine and machine.is_self and monitor_profile_matches(
            profile, block.get("account_id"), block.get("account_label"),
            profile_root=self.path.parent / "codex-accounts"))

    def merge(self, current, machine):
        with self.condition:
            if not machine or not machine.is_self:
                return self._merge(current, machine)
            if not self._cache_candidates(current, machine)[1]:
                return self._merge(current, machine)
        # The OS probe can stall for seconds. Do not block status, publication
        # or another reader. Re-read mutable inputs under the publication lock.
        check = self._check_self_source(current, machine)
        with self.condition:
            return self._merge_checked(current, machine, check)

    def _cache_candidates(self, current, machine):
        from agent_monitor.quota.quota_service import read_cache
        try:
            cache = read_cache(self.path.parent / "quota_snapshot.json").get("codex") or {}
        except OSError as exc:
            self.local_cache_error = "本机已保存配额暂不可读；保留已发布读数，请检查本地缓存。"
            diagnostics.monitor.record_failure("profile_read", exc)
            cache = {}
        else:
            self.local_cache_error = None
        cached_rows = cache.get("managed_accounts")
        cached_rows = [row for row in cached_rows if isinstance(row, dict)] if isinstance(cached_rows, list) else []
        published = self.records.get(current.host) or {}
        payload = published.get("payload") or {}
        incoming = (payload.get("rate_limits", {}).get("codex") or {}).get("managed_accounts")
        incoming = [row for row in incoming if isinstance(row, dict)] if isinstance(incoming, list) else []
        mismatch = bool(published and (published.get("ssh_host") != machine.ssh_host
            or payload and payload.get("source_host_identity") != current.meta.get("source_host_identity")))
        has_monitor = any(isinstance(row.get("account_profile"), str) and row["account_profile"].startswith("monitor-")
            for row in [*cached_rows, *incoming])
        return cached_rows, has_monitor and not mismatch

    def _merge_checked(self, current, machine, check):
        from agent_monitor.quota.quota_service import monitor_profile_record, _merge_managed_accounts
        result = self._merge(current, machine)
        if not machine or not machine.is_self:
            return result
        cached_rows, eligible = self._cache_candidates(current, machine)
        verified, error = check
        if not eligible:
            return result
        if not verified:
            self.local_cache_error = error
            return result
        rows = []
        for row in cached_rows:
            record = monitor_profile_record(row.get("account_profile"), row.get("account_id"), row.get("account_label"),
                profile_root=self.path.parent / "codex-accounts")
            observation = quota_applicability.observation(row.get("quota_observation")) or {}
            if (record and not (record.get("operation") or {}).get("recovery")
                    and observation.get("source") == "active_query"
                    and observation.get("observed_at")
                    and observation["observed_at"] == (record.get("last_quota") or {}).get("observed_at")):
                rows.append(row)
        if rows:
            codex = dict(result.get("codex") or {})
            codex["managed_accounts"] = _merge_managed_accounts(codex.get("managed_accounts"), rows)
            result["codex"] = codex
        return result

    def _merge(self, current, machine):
        result = copy.deepcopy(current.meta.get("rate_limits") or {})
        with self.condition:
            record = copy.deepcopy(self.records.get(current.host))
        if not record or machine is None or record["ssh_host"] != machine.ssh_host:
            return result
        payload = record["payload"]
        error = record["error"]
        if payload is not None and payload["source_host_identity"] != current.meta["source_host_identity"]:
            payload = None
            error = "配额来源身份与已确认机器不符，请检查机器配置"
        # A failed transport can retain an older payload. Its latest attempt
        # does not establish when those cached account outcomes were published.
        payload_at = 0 if error else _time(record["attempted_at"])
        skipped = bool(error and error.startswith("本轮前序机器查询异常；本机尚未尝试"))
        for provider in ("claude", "codex"):
            base = result.get(provider)
            if not isinstance(base, dict):
                base = {}
            incoming = (payload or {}).get("rate_limits", {}).get(provider)
            if provider == "codex" and incoming is not None:
                from agent_monitor.quota.quota_service import _merge_managed_accounts
                existing = base.get("managed_accounts", [])
                identities = {(row.get("account_profile"), quota_identity("codex", row.get("account_id"), row.get("account_label")))
                              for row in existing}
                admitted = []
                for row in incoming.get("managed_accounts", []):
                    profile = row.get("account_profile")
                    local_monitor = bool(machine and machine.is_self and isinstance(profile, str) and profile.startswith("monitor-"))
                    # This persisted payload already passed the host/endpoint
                    # checks above. A failed current identity lookup blocks new
                    # cache additions, not these dated published observations.
                    if (self._local_monitor_member(machine, profile, row, source_verified=True) if local_monitor else
                            (profile, quota_identity("codex", row.get("account_id"), row.get("account_label"))) in identities):
                        admitted.append(row)
                base["managed_accounts"] = _merge_managed_accounts(existing, admitted,
                    incoming_metadata=payload_at >= _time(current.meta.get("generated_at")))
                result[provider] = base
            stronger_source = (provider == "codex" and isinstance(incoming, dict)
                               and quota_applicability.codex_observation_rank(incoming) > quota_applicability.codex_observation_rank(base)
                               and quota_identity(provider, incoming.get("account_id"), incoming.get("account_label"))
                               == quota_identity(provider, base.get("account_id"), base.get("account_label")))
            if (provider == "claude" and base.get("signed_out") is True and not base.get("account_id")
                    and isinstance(incoming, dict) and incoming.get("signed_out") is True and not incoming.get("account_id")
                    and (base.get("refresh_pause") or incoming.get("refresh_pause"))):
                # No current account binds the two readings. Select a whole owner block
                # so a replaced or cleared hold cannot inherit an earlier pause or quota.
                # A failed sync retains its old payload but updates attempted_at.
                if not error and _time(record["attempted_at"]) > _time(current.meta.get("generated_at")):
                    base = incoming
                incoming = None
            elif not stronger_source and _time(base.get("updated_at")) > _time(record["attempted_at"]):
                continue
            # Publication is not a query timestamp: passive snapshots may carry
            # cached outcomes. Only an unattempted round can yield to this
            # explicit published state; actual query failures keep precedence.
            published_state = None
            if (skipped and _time(current.meta.get("generated_at")) > _time(record["attempted_at"])
                    and (base.get("signed_out") is True or base.get("refresh_error")
                         or quota_applicability.unavailable(quota_applicability.confirmation(base.get("subscription_confirmation"))))):
                published_state = (base.get("signed_out", False), base.get("refresh_error"))
            if incoming is not None:
                identity = lambda block: quota_identity(provider, block.get("account_id"), block.get("account_label"))
                if identity(incoming) != identity(base):
                    provider_error = "登录账号已变化，等待统计同步确认"
                    published_state = None
                else:
                    if not _keep_native_reading(base, incoming, provider):
                        _copy_native_reading(base, incoming, provider)
                    if provider == "codex":
                        from agent_monitor.quota.quota_service import _with_credential_plan
                        metadata = incoming if payload_at >= _time(current.meta.get("generated_at")) else base
                        base = _with_credential_plan(base, metadata)
                        result[provider] = base
                    incoming_note = quota_applicability.confirmation(incoming.get("subscription_confirmation"))
                    base_note = quota_applicability.confirmation(base.get("subscription_confirmation"))
                    if incoming_note and (not base_note or quota_applicability.confirmation_time(incoming_note) > quota_applicability.confirmation_time(base_note)):
                        base["subscription_confirmation"] = incoming_note
                    provider_error = _merge_query_result(
                        base, incoming, provider, payload_at if provider == "codex" else _time(record["attempted_at"]), _time(current.meta.get("generated_at")))
                    base["refresh_error"] = provider_error
                if provider_error:
                    base["refresh_error"] = provider_error
            if published_state is not None:
                base["signed_out"], base["refresh_error"] = published_state
            elif error:
                base["refresh_error"] = error
                base["signed_out"] = False
            result[provider] = base
        return result


def _worker():
    from agent_monitor.snapshots import exporter
    from agent_monitor.snapshots import sync
    from agent_monitor.snapshots.machine_config import Machine

    machines = [Machine(v["name"], v["ssh_host"], v["self"]) for v in json.loads(sys.stdin.readline())]
    output = sys.stdout
    sync_process.watch_parent()
    blocked = {}

    def query(machine):
        try:
            if machine.is_self:
                payload = exporter.export_quota(**({"blocked_accounts": blocked} if blocked else {}))
            else:
                result = subprocess.run([*sync._SSH_PREFIX, machine.ssh_host,
                    "~/.local/bin/agent-monitor export --quota-only --gui-quota" +
                    (" --quota-exclusions " + shlex.quote(json.dumps(blocked)) if blocked else "")],
                    capture_output=True, text=True, timeout=MACHINE_TIMEOUT, check=True)
                payload = json.loads(result.stdout)
            _validate(payload)
            return {"machine": machine.name, "payload": payload, "error": None}
        except Exception as exc:
            return {"machine": machine.name, "payload": None, "error": "配额查询失败：" +
                    diagnostics.failure_summary(diagnostics.failure_details(exc, stage="quota_worker"))}

    with redirect_stdout(sys.stderr):
        for machine in machines:
            if all("*" in blocked.get(p, []) for p in ("claude", "codex")):
                result = {"machine": machine.name, "payload": None, "error": "本轮前序机器查询异常；本机尚未尝试。前序执行结果未知。"}
            else:
                result = query(machine)
                accumulate_exclusions(blocked, result)
            output.write(json.dumps(result) + "\n")
            output.flush()
        output.write(json.dumps({"done": True}) + "\n")
        output.flush()


def accumulate_exclusions(blocked, result):
    """Only an explicit local prerequisite failure proves no upstream attempt."""
    if result["error"]:
        blocked.update(claude=["*"], codex=["*"])
        return
    blocks = list(result["payload"]["rate_limits"].items())
    blocks.extend(("codex", row) for row in (result["payload"]["rate_limits"].get("codex") or {}).get("managed_accounts", []))
    for provider, block in blocks:
        if not block.get("refresh_error") or block.get("query_state") in {"local_unavailable", "blocked", "pending", "skipped"}:
            continue
        failure = diagnostics.safe_failure(block.get("refresh_failure"))
        identity = failure.get("account_fingerprint") if block.get("query_state") != "unknown" else None
        values = blocked.setdefault(provider, [])
        if (identity or "*") not in values:
            values.append(identity or "*")


if __name__ == "__main__":
    if sys.argv[1:] != ["--worker"]:
        raise SystemExit("internal quota worker")
    _worker()
