"""Read current-account quotas without generating a model turn.

Each provider runs in a bounded child process. Credentials stay on their owner
machine and only reach the provider through its existing authenticated client.
"""

import dataclasses
import hashlib
import json
import math
import os
import select
import selectors
import shutil
import signal
import subprocess
import sys
import time
import threading
from urllib.parse import urlsplit
from contextlib import ExitStack, contextmanager, nullcontext
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from agent_monitor.contracts.usage import RateLimits
from agent_monitor.quota.active_limits import ActiveRateLimits
from parsers.codex import select_codex_rate_limit
from parsers.accounts import Account, quota_identity
from agent_monitor.network import network_policy, automatic_egress
from agent_monitor.accounts import claude_oauth
from agent_monitor.accounts import upstream_controls
from agent_monitor import diagnostics
from agent_monitor.quota import quota_applicability
from agent_monitor.runtime.python_entrypoint import module_command

from agent_monitor.paths import PROJECT_ROOT

ROOT = PROJECT_ROOT
TIMEOUT = 35
CODEX_RPC_SECONDS = 28


class RefreshError(RuntimeError):
    def __init__(self, message, *, failure=None):
        super().__init__(message)
        self.failure = diagnostics.safe_failure(failure)


@contextmanager
def _failure_stage(stage):
    try:
        yield
    except Exception as exc:
        exc.failure = diagnostics.failure_details(exc, stage=stage)
        raise


class NotSignedIn(RefreshError):
    """This machine has no usable sign-in for the provider.

    Not a failure. A fleet does not have to sign every machine into every
    provider — a build host that only runs Codex, or a server that runs
    neither, is a configuration, not a fault. Callers publish it as a state
    and report nothing to fix; only the errors that a person could act on
    (timeouts, a missing CLI, an HTTP error from a reachable endpoint) stay
    RefreshError.

    Upstream credential rejection remains a failure; it must not silently
    become an ordinary local sign-out or permit trying another credential.
    """


class LocalUnavailable(RefreshError):
    """A local prerequisite is missing; no upstream attempt was made."""


class AdmissionRefused(LocalUnavailable):
    """Known local refusal before claiming a probe. Never decoded from a worker response."""

    def __init__(self, message, reason, *, retry_after_seconds=0, status=409):
        super().__init__(message)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        self.status = status


class RecheckSuperseded(LocalUnavailable):
    """A later decision removed the need or authority before dispatch."""


class PeerCovered(LocalUnavailable):
    """An ordinary read was settled while the anonymous checks ran."""

    def __init__(self, offer):
        super().__init__("其他机器已覆盖本次需求，未启动额度查询。")
        self.offer = offer


class ScheduleChanged(LocalUnavailable):
    """The scheduled query was superseded before its first account request."""


def check_query_schedule(schedule, account):
    if schedule:
        from agent_monitor.quota import quota_unavailable
        reason = quota_unavailable.schedule_block(schedule, account)
        if reason:
            raise ScheduleChanged(reason)


def _check_scheduled_identity(auth_path, identity):
    from agent_monitor.quota import codex_quota
    try:
        codex_quota.check_identity(auth_path, identity.account_id, identity.label)
    except codex_quota.ReadingError as exc:
        raise ScheduleChanged(str(exc)) from None


@contextmanager
def _query_selection(schedule):
    """Serialize the final selection check and RPC write with Web edits."""
    if not schedule or "fixed_key" not in schedule:
        yield
        return
    import fcntl
    with (Path(schedule["root"]) / "state/quota-settings.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
        yield


class ObservedHold(RefreshError):
    """This collection performed no query because it observed a shared hold."""


class NoSubscription(RefreshError):
    """The user confirmed this account has no quota-bearing subscription."""


def _bridge_explainable_failure(detail):
    """Only transport failures can be replaced by a proven local bridge denial.

    Keep completed upstream/identity/parse outcomes even if a sibling revokes
    the batch before the parent consumes them. Unknown payloads remain failures.
    """
    if detail.get("http_status") or detail.get("upstream_code") or detail.get("stage") in {"account_check", "quota_parse"}:
        return False
    # Codex wraps transport failures as JSON-RPC internal errors. Protocol
    # errors (including unsupported methods) and unknown codes are not transport.
    return (detail.get("kind") in {"timeout", "process_exit"}
            or (detail.get("kind") == "rpc_error" and detail.get("rpc_code") == -32603)
            or detail.get("error_type") in {"URLError", "ConnectionError", "ConnectionResetError",
                                           "ConnectionAbortedError", "BrokenPipeError", "TimeoutError"})


def load_rate_limits(provider, account, *, codex_home=None, **options):
    if codex_home is None or (options.get("renew_auth") and not options.get("account_profile")):
        return _load_rate_limits(provider, account, codex_home=codex_home, **options)
    import fcntl
    # Preserve the account-action reader's profile-parent operation lock. Keep it through child cleanup, in addition to provider admission.
    try:
        lock = (Path(codex_home).parent / ".lock").open("a")
    except OSError:
        raise LocalUnavailable("账号目录不可用，未开始查询。") from None
    with lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LocalUnavailable("该账号已有操作，未开始查询。") from None
        post_send = options.get("post_send_operation_id")
        if post_send:
            from agent_monitor.accounts.codex_accounts import Manager, send_quota_pending, pre_send_quota_pending
            manager = Manager(Path(options["root"]) / "state/codex-accounts")
            record = manager.read(Path(codex_home).parent)
            pause = manager.controls.read("codex").get("pause") or {}
            if ((record.get("operation") or {}).get("id") != post_send or not send_quota_pending(record, pause)
                    or pause.get("id") != options.get("probe_pause_id")):
                raise LocalUnavailable("原发送任务或暂停已变化，未发出配额请求。")
            options["pre_send_quota"] = pre_send_quota_pending(record, pause)
        return _load_rate_limits(provider, account, codex_home=codex_home, **options)


def _load_rate_limits(provider, account, *, probe_pause_id=None, recovery_account_id=None, admitted_probe=None,
                     codex_home=None, root=None, account_profile=None, renew_auth=False, pause_scope=None, automatic_batch=None, source_digest=None,
                     post_send_operation_id=None, pre_send_quota=False, scheduled_records=None, replacement=None, network_route=None, temporary_503=None,
                     check_native=None, recheck_current=None, query_schedule=None, before_claim=None, coverage=None,
                     ordinary_recovery=None, check_operation=None):
    root = Path(root) if root is not None else ROOT
    if account is None:
        raise NotSignedIn("这台机器没有登录任何账号。")
    if recovery_account_id is not None and (provider != "claude" or recovery_account_id != account.account_id):
        raise RefreshError("恢复检查账号不一致，未发出请求。")
    if (provider == "claude" and probe_pause_id is None and recovery_account_id is None
            and quota_applicability.unavailable(quota_applicability.Store(root / "state").get(provider, account.account_id))):
        raise NoSubscription("用户已确认此账号无有效 Claude Code 订阅；未请求配额。")
    if provider == "codex":
        from agent_monitor.accounts import account_holds
        from parsers import accounts
        auth_path = Path(codex_home) / "auth.json" if codex_home else accounts.CODEX_AUTH
        if pause_scope == "account" and not renew_auth and account_holds.rejected_credential(root / "state", auth_path):
            raise LocalUnavailable("当前凭据仍是已拒绝的版本，请使用认证修复；未重查配额。")
        reason = account_holds.blocked(root / "state", account.account_id, account.label, auth_path=auth_path,
            probe_pause_id=probe_pause_id if pause_scope == "account" else None)
        if reason:
            if query_schedule:
                raise ScheduleChanged(reason)
            raise LocalUnavailable(reason)
    try:
        options = {} if probe_pause_id is None else {"probe_pause_id": probe_pause_id}
        from agent_monitor.network.client_network import ConfirmedRoute, NetworkError
        before_start = network_route.check_before_start if isinstance(network_route, ConfirmedRoute) else None
        if pause_scope == "account":
            if provider != "codex" or not probe_pause_id or not (account_profile or source_digest):
                raise LocalUnavailable("账号恢复范围无效，未发出请求。")
            if source_digest or not (account_profile or "").startswith("monitor-"):
                from agent_monitor.quota import codex_quota
                held = account_holds.controls(root / "state", account.account_id, account.label).read("codex")
                first = (held.get("pause") or {}).get("failure") or {}
                if (not source_digest or first.get("account_profile") != account_profile
                        or (not account_profile and first.get("native_source") is not True)
                        or first.get("account_fingerprint") != account_fingerprint("codex", account)
                        or first.get("source_digest") != source_digest
                        or source_digest != codex_quota.recovery_source_digest(auth_path)):
                    raise LocalUnavailable("账号恢复来源已变化，未发出请求。")
            lease = account_holds.acquire(root / "state", account.account_id, account.label, pause_id=probe_pause_id,
                                          replacement=bool(replacement), before_start=before_start, before_probe=check_operation)
        else:
            if temporary_503:
                from agent_monitor.quota import quota_unavailable

                def check_event(state):
                    if not quota_unavailable.eligible(state.get("pause"), account, account_profile, auth_path, root):
                        raise ObservedHold("配额原事件或本机授权已变化。")
                    # The provider lock now pins the pause. Keep the same grant
                    # and enrollment locks used at dispatch through the claim.
                    claim.enter_context(quota_unavailable.dispatch(root, account, auth_path, temporary_503))
                    if temporary_503["native"]:
                        check_query_schedule(temporary_503, account)
                        if before_claim:
                            before_claim()

                options["before_probe"] = check_event
            elif check_operation:
                options["before_probe"] = check_operation
            elif provider == "codex" and automatic_batch and not probe_pause_id:
                from agent_monitor.quota import quota_unavailable
                def check_due(state):
                    if quota_unavailable.recent_success(state, account):
                        raise LocalUnavailable("本周期已取得并保存此账号的配额复查读数。")
                options["before_ordinary"] = check_due
            with ExitStack() if temporary_503 else nullcontext() as claim:
                lease = upstream_controls.Controls(root / "state/upstream_controls").acquire(provider,
                    before_start=before_start, **options)
        if admitted_probe is not None and probe_pause_id is not None:
            admitted_probe.update(lease.state['pause']['probe_attempt'])
            if temporary_503:
                admitted_probe["rpc_started"] = False
    except (upstream_controls.Paused, upstream_controls.Busy, NetworkError) as exc:
        if isinstance(exc, NetworkError) and before_start and probe_pause_id is not None:
            raise AdmissionRefused(str(exc), exc.reason or "observation_unavailable",
                status=exc.status, retry_after_seconds=exc.retry_after_seconds) from exc
        failure = None
        if isinstance(exc, upstream_controls.Paused):
            state = upstream_controls.Controls(root / "state/upstream_controls").read(provider)
            candidate = diagnostics.safe_failure((state.get("pause") or {}).get("failure"))
            expected = hashlib.sha256(quota_identity(provider, account.account_id, account.label).encode()).hexdigest()
            if candidate and candidate.get("account_fingerprint") == expected:
                failure = candidate
        raise RefreshError(str(exc), failure=failure) from None
    except OSError as exc:
        exc.failure = diagnostics.failure_details(exc, stage="admission")
        raise
    child = None
    parent_read = parent_write = None
    failure = None
    stage = "child_start"
    replacement_unspent = False
    replacement_dispatched = False
    bridge_explainable = False
    isolated_window = False
    account_rejection = None
    transport_binding = None
    transport_block = None
    transport_rpc_failure = False
    transport_proof = None
    transport_version = None
    transport_probe = temporary_503 and temporary_503.get("policy") == "transport"
    ordinary = automatic_batch is not None and not any((probe_pause_id, renew_auth, pause_scope, post_send_operation_id,
                                                        pre_send_quota, replacement, temporary_503, network_route))
    reader_stage = None
    try:
        auth_failure = None
        scheduled_file = bool(automatic_batch and provider == "codex" and account.label
                              and scheduled_records is not None and not any((probe_pause_id, renew_auth,
                                  pause_scope, post_send_operation_id, replacement, temporary_503, network_route))
                              and ((account_profile and codex_home) or (account_profile is None and codex_home is None)))
        native_source = None
        # Do not claim an independent native file for an alias or ambiguous registration.
        if scheduled_file and account_profile is None:
            from agent_monitor.quota import quota_settings
            native_source = quota_settings.native_renewal_source(root)
            scheduled_file = bool(native_source and (native_source["account_id"], native_source["account_label"])
                                  == (account.account_id, account.label))
        scoped_recheck = bool(pause_scope == "account" and probe_pause_id and source_digest
                              and not (renew_auth or post_send_operation_id or replacement or temporary_503))
        source_at_start = source_digest if scoped_recheck else None
        if provider == "codex" and automatic_batch and not probe_pause_id:
            from agent_monitor.quota import codex_quota
            source_at_start = codex_quota.recovery_source_digest(auth_path)
        auto_renewal = None
        if renew_auth:
            from agent_monitor.quota import codex_quota
            first = (lease.state.get("pause") or {}).get("failure") or {}
            managed_auth = not source_digest and (account_profile or "").startswith("monitor-")
            if (provider != "codex" or probe_pause_id is None or not admitted_probe
                    or managed_auth and first.get("account_profile") != account_profile
                    or first.get("account_fingerprint") != account_fingerprint(provider, account)
                    or not codex_quota.authentication_quota_failure(first)):
                raise LocalUnavailable("认证修复与当前暂停不匹配，未发出上游请求。")
            if not managed_auth:
                from agent_monitor.quota import quota_service
                resolved_profile, resolved_auth, resolved_account, reason = quota_service.resolve_recovery_source(first, root)
                if (reason or resolved_account is None or resolved_auth is None or not source_digest
                        or (resolved_profile or "") != (account_profile or "")
                        or codex_quota.recovery_source_digest(resolved_auth) != source_digest
                        or codex_quota.recovery_source_digest(auth_path) != source_digest):
                    raise LocalUnavailable("认证来源已变化，请更新状态；未发出请求。")
            auth_failure = diagnostics.safe_failure(first)
        if provider == "codex":
            from agent_monitor.accounts import account_holds
            reason = account_holds.blocked(root / "state", account.account_id, account.label, auth_path=auth_path,
                probe_pause_id=probe_pause_id if pause_scope == "account" else None)
            if reason:
                if query_schedule:
                    raise ScheduleChanged(reason)
                raise LocalUnavailable(reason)
        reader_stage = "initial_check"
        check_query_schedule(query_schedule, account)
        env = automatic_batch.environment() if automatic_batch else network_policy.child_environment(os.environ)
        reader_stage = "preparation"
        check_query_schedule(query_schedule, account)
        if scheduled_file:
            from agent_monitor.quota import codex_quota, quota_settings
            if quota_settings.renewal_authorized(root, account_profile, account, auth_path, activity_records=scheduled_records):
                strict_env = automatic_batch.renewal_environment()
                if strict_env:
                    env = strict_env
                    auto_renewal = {"root": str(root.absolute()), "profile": account_profile, "records": scheduled_records}
        if (provider == "codex" and automatic_batch and account.label and scheduled_records is not None and not any(
                (probe_pause_id, renew_auth, pause_scope, post_send_operation_id, replacement, temporary_503, network_route))):
            # A batch or its shared renewal scope cannot identify this reader.
            # Keep ordinary collection possible if this optional binding is missing.
            from agent_monitor.quota import codex_quota, quota_unavailable
            try:
                transport_block = "grant_unverified"
                if quota_unavailable.transport_enabled(root):
                    transport_block = "identity_unverified"
                    digest = codex_quota.identity_credential_digest(auth_path, account.account_id, account.label)
                    transport_block = "file_unverified"
                    file_hash = _file_digest(auth_path)
                    if file_hash:
                        transport_block = codex_quota.file_token_block_code(auth_path, digest, time.monotonic() + TIMEOUT)
                    if not transport_block:
                        transport_block = "reader_scope"
                        scoped = automatic_batch.transport_environment(env)
                        if scoped:
                            transport_binding = {"source_digest": source_at_start, "transport_credential_sha256": digest,
                                                 "file_sha256": file_hash.hex()}
                            env = scoped
                            transport_block = None
                else:
                    transport_block = "grant_inactive"
            except automatic_egress.Skipped:
                # The binding is optional. A revoked admission is not.
                raise
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                diagnostics.monitor.record_failure("quota_transport_evidence", exc)
        if transport_probe:
            probe_file = _file_digest(auth_path)
            if not probe_file:
                raise LocalUnavailable("原配额文件无法核实，保留暂停。")
        deadline = time.monotonic() + TIMEOUT
        if check_native:
            check_native()
        if recheck_current and not recheck_current():
            raise RecheckSuperseded("复查时账号、采集条件或读数已变化，未启动额度查询。")
        parent_read, parent_write = os.pipe()
        command = module_command("agent_monitor.quota.quota_refresh", provider, parent_read, deadline)
        # Last local check after all reader preparation. The bridge still
        # enforces admission for each connection once the process starts.
        if ordinary:
            automatic_batch.check()
        check_query_schedule(query_schedule, account)
        if ordinary and query_schedule:
            _check_scheduled_identity(auth_path, account)
        if ordinary and coverage:
            offer = coverage()
            if offer:
                raise PeerCovered(offer)
        # Bridge events use UTC timestamps with millisecond precision.
        started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        child = subprocess.Popen(
            command,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, start_new_session=True, pass_fds=(parent_read,),
            env=env,
        )
        os.close(parent_read)
        parent_read = None
        stage = "child_result"
        try:
            # The lease remains held through the bounded child's cleanup.
            target = dataclasses.asdict(account)
            if query_schedule:
                target["query_schedule"] = query_schedule
            if scheduled_file:
                target["scheduled_source_digest"] = source_at_start
                if auto_renewal:
                    target["automatic_renewal"] = auto_renewal
            if transport_binding:
                target["transport_binding"] = transport_binding
            if replacement:
                target["replacement"] = replacement
            if temporary_503:
                target["temporary_503"] = temporary_503
            if probe_pause_id is not None:
                target["recovery_probe"] = True
                if ordinary_recovery is not None:
                    target["ordinary_recovery"] = ordinary_recovery
            if source_digest:
                target["source_digest"] = source_digest
            if renew_auth:
                target["renew_auth"] = True
                target["auth_failure"] = auth_failure
                target["managed_auth"] = managed_auth
            if codex_home is not None:
                target["codex_home"] = str(Path(codex_home).absolute())
            elif check_native:
                target["codex_home"] = str(auth_path.absolute().parent)
            if temporary_503 and admitted_probe is not None:
                # No result from the child leaves dispatch unknown.
                admitted_probe.pop("rpc_started", None)
            output, _ = child.communicate(json.dumps(target),
                                          timeout=max(0, deadline - time.monotonic()) + 2)
        except BaseException:
            try:
                if child.returncode is None:
                    os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.communicate()
            raise
        try:
            payload = json.loads(output)
            if not isinstance(payload, dict):
                raise ValueError()
            if provider == "codex" and payload.get("windows"):
                from agent_monitor.quota.codex_quota import record_windows
                data = payload.get("reading")
                stamp = data.get("updated_at") if isinstance(data, dict) else None
                record_windows(lease.state, stamp or datetime.now(timezone.utc).isoformat(), payload["windows"])
            if renew_auth and admitted_probe is not None:
                from agent_monitor.quota.codex_quota import safe_auth_recovery
                admitted_probe["authentication_recovery"] = safe_auth_recovery(payload.get("authentication_recovery"))
            if child.returncode or payload.get("error"):
                if temporary_503 and admitted_probe is not None and payload.get("probe_rpc_started") is False:
                    admitted_probe["rpc_started"] = False
                detail = diagnostics.safe_failure(payload.get("failure"))
                if ((scheduled_file or scoped_recheck) and detail.get("stage") == "quota_parse" and detail.get("kind") == "missing_windows"
                        and (payload.get("windows") or {}).get("unsupported_only") is True and source_at_start
                        and source_at_start == codex_quota.recovery_source_digest(auth_path)
                        and (not native_source or native_source == quota_settings.native_renewal_source(root))):
                    codex_quota.check_identity(auth_path, account.account_id, account.label)
                    isolated_window = True
                    detail["kind"] = "unsupported_window"
                    detail["detail"] = "当前版本暂不支持此配额周期，已保留上次读数。"
                    payload["error"] = detail["detail"]
                transport_rpc_failure = payload.get("quota_transport_failure") is True
                reader_block = detail.pop("transport_recheck_block", None)
                if transport_binding and reader_block:
                    transport_block = reader_block
                transport_proof = payload.get("transport_credential_sha256")
                transport_version = payload.get("transport_client_version")
                if provider == "codex" and (pause_scope == "account" or (scheduled_file
                        and payload.get("official_quota_rejection") is True
                        and codex_quota.authentication_quota_failure(detail)
                        and source_at_start == codex_quota.recovery_source_digest(auth_path)
                        and (not native_source or native_source == quota_settings.native_renewal_source(root)))):
                    from agent_monitor.quota import codex_quota
                    proof = payload.get("account_quota_rejection")
                    if (isinstance(proof, str) and len(proof) == 64
                            and all(c in "0123456789abcdef" for c in proof)
                            and proof == codex_quota.credential_digest(auth_path)):
                        codex_quota.check_identity(auth_path, account.account_id, account.label)
                        account_rejection = proof
                if replacement and payload.get("replacement_rpc_started") is False:
                    replacement_unspent = True
                    raise LocalUnavailable("替换凭据复验未发出，原暂停保留。", failure=detail)
                if auto_renewal and payload.get("authentication_recovery"):
                    detail["authentication_recovery"] = codex_quota.safe_auth_recovery(payload["authentication_recovery"])
                # A sibling can revoke this batch after our provider has already
                # answered. Retain that result and its existing pause semantics.
                # RPC transport errors alone do not prove an upstream response.
                if ((auto_renewal or replacement) and payload.get("quota_transport_failure") is True
                        and not detail.get("authentication_recovery") and _bridge_explainable_failure(detail)):
                    # A pinned renewal scope can be revoked while its parent
                    # remains usable. Check the bridge the quota reader used.
                    status = network_policy.observations(env[network_policy.INTERNAL])
                    rejection = status.get("automatic_rejection")
                    if rejection and any(
                        event.get("target") == "https://chatgpt.com" and event.get("result") == rejection
                        and event.get("at", "") >= started_at for event in status.get("events", [])
                    ):
                        replacement_dispatched = bool(replacement)
                        replacement_unspent = bool(replacement and status.get("quota_connected") is False)
                        targets = automatic_batch.targets if automatic_batch else ()
                        raise automatic_egress.Skipped("route_changed", targets, guard_reason=rejection,
                                                       category=status.get("network_change"))
                bridge_explainable = _bridge_explainable_failure(detail) and not detail.get("authentication_recovery")
                kind = (ScheduleChanged if query_schedule and payload.get("schedule_changed") is True else
                        NotSignedIn if payload.get("signed_out") is True else
                        LocalUnavailable if payload.get("local_unavailable") is True else RefreshError)
                raise kind(payload.get("error") or "配额读取失败，请核对后解除本地暂停。",
                           failure=detail)
            if transport_probe:
                if not _transport_route_connected(env, started_at, temporary_503.get("quota_route"), temporary_503.get("quota_generation")):
                    raise LocalUnavailable("复查缺少原出口的本次连接记录，未采纳读数。")
                if (probe_file != _file_digest(auth_path)
                        or not _transport_auth_matches(auth_path, account, temporary_503, deadline)):
                    raise LocalUnavailable("复查期间原配额文件或凭据已变化，未采纳读数。")
            reader_type = ActiveRateLimits if "additional_windows" in payload["reading"] else RateLimits
            reading = reader_type(**payload["reading"])
            retry_receipt = diagnostics.safe_failure({"quota_retry": (reading.quota_observation or {}).get("quota_retry")}).get("quota_retry")
            if retry_receipt:
                lease.state["last_quota_retry"] = {"account_id": account.account_id, "account_label": account.label,
                    "at": reading.updated_at, **retry_receipt}
            auth_receipt = {}
            if auto_renewal and payload.get("authentication_recovery"):
                if source_at_start != codex_quota.recovery_source_digest(auth_path):
                    raise RefreshError("查询期间认证来源已变化，未采纳读数。", failure={"stage": "account_check", "kind": "account_mismatch"})
                codex_quota.check_identity(auth_path, account.account_id, account.label)
                auth_receipt = codex_quota.safe_auth_recovery(payload.get("authentication_recovery"))
            reading = dataclasses.replace(reading, quota_observation={
                **({"authentication_recovery": auth_receipt} if auth_receipt else {}),
                **({"quota_retry": retry_receipt} if retry_receipt else {}),
                "source": "active_query", "observed_at": reading.updated_at})
            if auth_receipt:
                from agent_monitor.quota import quota_service
                quota_service.save_renewed_reading(root, account, account_profile, auth_path, reading)
            return reading
        except (ValueError, KeyError, TypeError):
            raise RefreshError("配额读取返回了无效结果，请核对后解除本地暂停。",
                               failure={"stage": stage, "kind": "invalid_result"}) from None
    except network_policy.NetworkPolicyError as exc:
        raise LocalUnavailable(str(exc), failure={"stage": stage, "kind": exc.kind}) from None
    except automatic_egress.Skipped as exc:
        if ordinary and reader_stage:
            raise exc.for_reader("after_start" if child is not None else reader_stage) from None
        raise
    except (NotSignedIn, LocalUnavailable):
        raise
    except BaseException as exc:
        if automatic_batch and (bridge_explainable or isinstance(exc, (subprocess.TimeoutExpired, ConnectionError, TimeoutError))):
            try:
                automatic_batch.check()
            except automatic_egress.Skipped as rejected:
                if ordinary and child is not None:
                    raise rejected.for_reader("after_start") from None
                raise
        failure = exc
        facts = diagnostics.failure_details(exc, stage=stage,
                    kind="timeout" if isinstance(exc, subprocess.TimeoutExpired) else "exception",
                    returncode=child.returncode if child is not None else None)
        if provider == "codex" and child is not None:
            route = env.get(network_policy.INTERNAL, "")
            username = urlsplit(route).username or ""
            scoped = username.startswith("agent-monitor.") and network_policy.is_operation_scope(username.removeprefix("agent-monitor."))
            if route and (automatic_batch or scoped):
                facts["network"] = {**diagnostics.safe_network(network_policy.observations(route)),
                    "scope": "automatic_batch" if automatic_batch else "recovery_operation"}
            else:
                facts["network"] = diagnostics.safe_network(None)
        facts["account_fingerprint"] = hashlib.sha256(
            quota_identity(provider, account.account_id, account.label).encode()).hexdigest()
        if scheduled_file and source_at_start:
            facts["source_digest"] = source_at_start
        elif probe_pause_id and source_digest:
            facts["source_digest"] = source_digest
        if account_profile is not None:
            facts["account_profile"] = account_profile
        elif (scheduled_file or pause_scope == "account") and facts.get("source_digest"):
            facts["native_source"] = True
        if (provider == "codex" and facts.get("official_quota_503") and automatic_batch
                and not probe_pause_id and child is not None):
            from agent_monitor.quota import codex_quota, quota_unavailable
            try:
                egress = quota_unavailable.original_route(automatic_batch, env, started_at)
                binding = quota_unavailable.installation(root) if egress else None
                if binding and source_at_start == codex_quota.recovery_source_digest(auth_path):
                    codex_quota.check_identity(auth_path, account.account_id, account.label)
                    facts.update(quota_egress_sha256=egress, quota_installation_sha256=binding,
                                 source_digest=source_at_start)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                diagnostics.monitor.record_failure("quota_503_evidence", error)
        if (transport_binding and child is not None and transport_proof == transport_binding["transport_credential_sha256"]
                and transport_version in codex_quota.TRANSPORT_CLIENT_VERSIONS and not facts.get("authentication_recovery")):
            transport_block = _bind_original_transport(facts, root, automatic_batch, env, started_at, account,
                                                       auth_path, transport_binding, deadline, transport_version)
        if (transport_rpc_failure and (transport_binding or transport_block) and not facts.get("official_quota_transport")
                and facts.get("stage") == "quota_read" and facts.get("kind") == "rpc_error"):
            if transport_block:
                facts["transport_recheck_block"] = transport_block
            elif facts.get("authentication_recovery"):
                facts["transport_recheck_block"] = "authentication_recovery"
        try:
            facts["reader_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        except OSError:
            pass  # The original error remains usable without source identity.
        save_error = None
        if child is not None:
            try:
                no_new = (pause_scope == "account" and renew_auth and admitted_probe is not None
                    and (admitted_probe.get("authentication_recovery") or {}).get("outcome") == "no_new_credentials")
                if scheduled_file and (account_rejection or isolated_window):
                    # The shared lane remains locked while binding the account's
                    # hold. Failure to establish the narrower hold falls back to
                    # the already-held machine protection.
                    try:
                        local = account_holds.controls(root / "state", account.account_id, account.label).acquire("codex")
                    except (OSError, upstream_controls.Paused, upstream_controls.Busy):
                        account_rejection = None
                        isolated_window = False
                    else:
                        lease = account_holds.ScopedLease(local, lease)
                if account_rejection:
                    lease.state.setdefault("rejected_credentials", {}).setdefault(account_rejection, datetime.now(timezone.utc).isoformat())
                pause = lease.pause_local if no_new or account_rejection or isolated_window else lease.pause
                if temporary_503:
                    # Preserve the original pause and its spent opportunity across restarts.
                    lease.state["pause"]["probe_attempt"]["failure"] = facts
                elif post_send_operation_id:
                    # The replacement pause still protects the same missing
                    # read. A later check requires its own explicit approval.
                    pause("sendPreflightQuotaFailed" if pre_send_quota else "quotaRefreshFailed", failure=facts, source=lease.state["pause"]["source"])
                else:
                    try:
                        # An unsuccessful managed check replaces the pause, not the original quota task.
                        source = (lease.state.get("pause") or {}).get("source") if check_operation else None
                        pause("quotaRefreshFailed", failure=facts, source=source)
                    except OSError:
                        if not (scheduled_file and (account_rejection or isolated_window)):
                            raise
                        lease.shared.pause("quotaRefreshFailed", failure=facts)
                        raise
            except OSError as error:
                save_error = diagnostics.failure_summary(diagnostics.failure_details(error, stage="pause_save"))
        if not isinstance(exc, (RefreshError, subprocess.TimeoutExpired)):
            exc.failure = facts
            if save_error:
                exc.diagnostic_save_error = save_error
            raise
        message = str(exc) if isinstance(exc, RefreshError) else "配额请求失败。"
        if child is not None and lease.state.get("pause"):
            message += "；" + upstream_controls.pause_summary(lease.state["pause"])
        else:
            message += " 原始诊断：" + diagnostics.failure_summary(facts)
        if save_error:
            message += "；暂停诊断保存失败：" + save_error
        raise RefreshError(message, failure=facts) from None
    finally:
        for fd in (parent_read, parent_write):
            if fd is not None:
                os.close(fd)
        if replacement and (child is None or replacement_unspent) and admitted_probe:
            pause = lease.state.get("pause") or {}
            if pause.get("id") == probe_pause_id and (pause.get("probe_attempt") or {}).get("id") == admitted_probe.get("id"):
                attempt = pause.pop("probe_attempt")
                if replacement_dispatched:
                    pause["replacement_attempt"] = attempt
                else:
                    admitted_probe.clear()
        try:
            lease.close(completed=child is None or child.returncode is not None)
        except OSError as exc:
            if failure is None:
                raise RefreshError("配额读取结束，但本地状态保存失败：" +
                    diagnostics.failure_summary(diagnostics.failure_details(exc, stage="cleanup"))) from None
            # Preserve the first failure; an unclosed active record still stops
            # the next request. Immediate safe diagnostics expose this write loss.
            diagnostics.monitor.record_failure("cleanup", exc)


@contextmanager
def _reader_lifetime(parent_fd, deadline):
    """Child-entry guard; stdin EOF is unrelated to its parent's lifetime.

    The monitor needs Python scheduling. It does not cover SIGSTOP, arbitrary
    GIL starvation, or descendants that deliberately leave this owned group.
    """
    stopped = threading.Event()
    cancelled = threading.Event()
    reason = ["配额读取的父进程已退出。"]
    failure = {"stage": "child_result", "kind": "process_exit"}

    def cancel(_signum, _frame):
        if not stopped.is_set():
            cancelled.set()
            raise RefreshError(reason[0], failure=failure)

    signal.signal(signal.SIGTERM, cancel)

    def watch():
        try:
            while not stopped.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reason[0] = "配额请求超时，请重新刷新。"
                    failure.update(kind="timeout")
                    break
                ready, _, _ = select.select([parent_fd], [], [], remaining)
                if not ready:
                    reason[0] = "配额请求超时，请重新刷新。"
                    failure.update(kind="timeout")
                    break
                if not os.read(parent_fd, 1):
                    break
            if stopped.is_set():
                return
            os.kill(os.getpid(), signal.SIGTERM)
            if not stopped.wait(2) and os.getpgrp() == os.getpid():
                # This live process is the group leader: no reaped PID reuse.
                os.killpg(os.getpid(), signal.SIGKILL)
        except OSError:
            # The normal exit path closes this read end after marking stopped.
            if not stopped.is_set():
                os.kill(os.getpid(), signal.SIGTERM)

    watcher = threading.Thread(target=watch, name="quota-parent-lifetime", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopped.set()
        os.close(parent_fd)
        if cancelled.is_set() and os.getpgrp() == os.getpid():
            # The reader normally reaps its helper in finally. Also cover an
            # interruption during helper creation, before that finally exists.
            try:
                print(json.dumps({"error": reason[0], "failure": failure}), flush=True)
            except (BrokenPipeError, OSError):
                pass
            os.killpg(os.getpid(), signal.SIGKILL)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _reading(five, seven, *, plan=None, additional_windows=None):
    five_pct, five_reset = five
    seven_pct, seven_reset = seven
    if five_pct is None and seven_pct is None and not additional_windows:
        raise RefreshError("服务商没有返回任何配额窗口，请重新刷新。",
                           failure={"stage": "quota_parse", "kind": "missing_windows"})
    return ActiveRateLimits(five_pct, five_reset, seven_pct, seven_reset, additional_windows=additional_windows,
                      updated_at=datetime.now(timezone.utc).isoformat(), plan=plan)


def _claude(account):
    helper = claude_oauth
    attempted = False
    for token in helper.read_tokens():
        attempted = True
        try:
            request = urllib.request.Request(
                "https://api.anthropic.com/api/oauth/profile",
                headers={"Authorization": "Bearer " + token,
                         "anthropic-beta": helper.OAUTH_BETA, "Accept": "application/json"},
            )
            with _failure_stage("profile_read"):
                with helper._OPENER.open(request, timeout=helper.TIMEOUT_S) as response:
                    profile = json.load(response)
            if (profile.get("account") or {}).get("uuid") != account["account_id"]:
                continue
            with _failure_stage("quota_read"):
                payload = helper.fetch(token)
        except urllib.error.HTTPError as exc:
            raise RefreshError("Claude 配额请求失败（HTTP %s）；已停止，不会换凭据重试。" % exc.code,
                               failure=diagnostics.failure_details(exc, kind="http_error")) from None

        def window(name):
            value = payload.get(name) or {}
            return _number(value.get("utilization")), helper.to_epoch(value.get("resets_at")) or None

        return _reading(window("five_hour"), window("seven_day"))
    if not attempted:
        raise NotSignedIn("这台机器上没有可用的 Claude 凭据。")
    raise RefreshError("Claude 返回的账号与当前账号不匹配；未采用配额读数。",
                       failure={"stage": "account_check", "kind": "account_mismatch"})


def _codex_rpc_error(error, request_id):
    # User guidance is separate from the bounded, redacted diagnostic summary.
    if isinstance(error, dict):
        if error.get("code") == -32601:
            return "Codex CLI 不支持配额查询接口，请更新这台机器上的 CLI 后重试。"
        message = error.get("message")
        if request_id == 2 and isinstance(message, str):
            # The CLI embeds the provider's JSON body in its RPC error message.
            try:
                body = json.loads(message.partition("body=")[2])
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("status") == 401:
                detail = body.get("error")
                if isinstance(detail, dict) and detail.get("code") in {"token_revoked", "token_expired"}:
                    return f"上游返回 401/{detail['code']}，本次未取得配额；原因尚未核实，请保留诊断信息并排查目标机器。"
    return "Codex 配额请求失败，本次未取得新读数；请查看诊断信息后处理。"


def _rpc_failure(error, request_id, secrets=()):
    from agent_monitor.quota.codex_quota import rpc_failure
    return rpc_failure(error, stage="initialize" if request_id == 1 else "quota_read", secrets=secrets)


def account_fingerprint(provider, account):
    if account is None:
        return None
    return hashlib.sha256(quota_identity(provider, account.account_id, account.label).encode()).hexdigest()


def _file_digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).digest()
    except OSError:
        return None


def _transport_route_connected(env, started_at, route, generation):
    """Require a connection in this reader's own, non-reused automatic scope."""
    endpoint = env.get(network_policy.INTERNAL)
    if (not endpoint or not route or type(generation) is not int
            or not (urlsplit(endpoint).username or "").startswith("agent-monitor.auto-")):
        return False
    status = network_policy.observations(endpoint)
    events = status.get("events")
    if (status.get("coverage") != "recent_connections_only" or status.get("generation") != generation
            or status.get("transport_quota_only_observed") is not True or status.get("automatic_rejection")
            or not isinstance(events, list) or not 0 < len(events) < 64):
        return False
    return all(isinstance(event, dict) and isinstance(event.get("at"), str) and event["at"] >= started_at
               and event.get("target") == "https://chatgpt.com" and event.get("result") == "connected"
               and event.get("generation") == generation and event.get("route") == route for event in events)


def _transport_auth_block(auth_path, identity, binding, deadline):
    """Recheck the file the ordinary quota reader actually uses."""
    from agent_monitor.quota import codex_quota
    try:
        digest = codex_quota.identity_credential_digest(auth_path, identity.account_id, identity.label)
        if binding.get("source_digest") != codex_quota.recovery_source_digest(auth_path):
            return "source_mismatch"
        if digest != binding.get("transport_credential_sha256"):
            return "credential_mismatch"
        if binding.get("file_sha256") and bytes.fromhex(binding["file_sha256"]) != _file_digest(auth_path):
            return "file_unverified"
        return codex_quota.file_token_block_code(auth_path, digest, deadline)
    except (OSError, ValueError, TypeError):
        return "identity_unverified"


def _transport_auth_matches(auth_path, identity, binding, deadline):
    return _transport_auth_block(auth_path, identity, binding, deadline) is None


def _bind_original_transport(facts, root, batch, env, started_at, account, auth_path, binding, deadline, version):
    """Publish the complete binding or the first check that could not establish it."""
    from agent_monitor.quota import quota_unavailable
    check = "installation"
    try:
        installation = quota_unavailable.grant_installation(root, True)
        if not installation:
            return check
        check = "egress_binding"
        egress = batch.quota_egress
        if not egress:
            return check
        check = "grant_unverified"
        if not quota_unavailable.transport_enabled(root):
            return "grant_inactive"
        check = "identity_unverified"
        auth_block = _transport_auth_block(auth_path, account, binding, deadline)
        if auth_block:
            return auth_block
        check = "reader_connection"
        if not _transport_route_connected(env, started_at, egress[0], batch.quota_generation):
            return check
        facts.update(official_quota_transport=True, transport_client_version=version, quota_egress_sha256=egress[1],
                     quota_installation_sha256=installation, source_digest=binding["source_digest"],
                     transport_credential_sha256=binding["transport_credential_sha256"])
        return None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        diagnostics.monitor.record_failure("quota_transport_evidence", error)
        return check


def _read_scheduled_file(request, auth_path, account, retry, env, recovery, original_file, on_windows=None):
    from agent_monitor.quota import codex_quota, quota_settings
    from agent_monitor.accounts import account_holds

    identity = Account(account["account_id"], account.get("label"))
    source = account["scheduled_source_digest"]

    def read(**options):
        return codex_quota.read_bound(request, auth_path, identity.account_id, identity.label, on_windows=on_windows, **options)

    try:
        return read(retry=retry)
    except RefreshError as exc:
        proof = getattr(exc, "account_quota_rejection", None)
        if (not getattr(exc, "official_quota_transport", False) or retry.get("used")
                or not proof or retry["original_digest"] != proof
                or source != codex_quota.recovery_source_digest(auth_path)):
            raise
        exc.official_quota_rejection = True
        first = exc
    auto = account.get("automatic_renewal")
    if not auto or recovery is None or first.failure.get("upstream_code") != "token_expired":
        raise first

    expected_digest = None
    def guard(token):
        nonlocal expected_digest
        expected_digest = hashlib.sha256(token.encode()).hexdigest()
        before_refresh = recovery.get("outcome") == "refresh_failed"
        if before_refresh:
            recovery["outcome"] = "not_attempted"
        codex_quota.check_identity(auth_path, identity.account_id, identity.label)
        codex_quota.file_auth_recovery_preflight(auth_path)
        if before_refresh:
            if not original_file or original_file != _file_digest(auth_path):
                raise codex_quota.ReadingError("凭据已变化，未发出自动认证修复。")
            account_holds.remember_rejection(Path(auto["root"]) / "state", identity.account_id, identity.label, proof)
        elif account_holds.rejected_credential(Path(auto["root"]) / "state", auth_path):
            raise codex_quota.ReadingError("刷新返回已被拒绝的凭据，未再次查询额度。")
        if not automatic_egress.check_renewal_route(env):
            raise codex_quota.ReadingError("自动认证修复出口已变化，已停止。", "invalid_result", "admission")

    @contextmanager
    def dispatch(method):
        # Revocation and handing a single RPC to the official client share the
        # settings lock. Release it before waiting for the provider's response.
        with quota_settings.renewal_dispatch(Path(auto["root"]), auto["profile"], identity, auth_path,
                                            activity_records=auto["records"]) as allowed:
            if (not allowed or time.monotonic() >= retry["deadline"]
                    or source != codex_quota.recovery_source_digest(auth_path)):
                raise codex_quota.ReadingError("自动认证修复条件已变化，已停止。", "invalid_result", "admission")
            codex_quota.check_identity(auth_path, identity.account_id, identity.label)
            codex_quota.file_auth_recovery_preflight(auth_path)
            if method == "account/read":
                if original_file != _file_digest(auth_path):
                    raise codex_quota.ReadingError("凭据已变化，未发出自动认证修复。")
                recovery["outcome"] = "refresh_failed"
            elif codex_quota.credential_digest(auth_path) != expected_digest:
                raise codex_quota.ReadingError("凭据已变化，未发出额度复查。")
            yield

    def authorized_request(method, params):
        return request(method, params, admission=dispatch(method))

    recovery["initial_failure"] = first.failure
    try:
        return codex_quota.read_bound(authorized_request, auth_path, identity.account_id, identity.label,
                                      renew_auth=True, recovery=recovery, renewal_guard=guard, on_windows=on_windows)
    except RefreshError as second:
        if (getattr(second, "official_quota_transport", False) and getattr(second, "account_quota_rejection", None)
                and source == codex_quota.recovery_source_digest(auth_path)):
            second.official_quota_rejection = True
        raise
    except codex_quota.ReadingError:
        if (recovery.get("outcome") in {"not_attempted", "no_new_credentials"}
                and original_file and original_file == _file_digest(auth_path)
                and source == codex_quota.recovery_source_digest(auth_path)):
            raise first
        raise


def _codex(account, *, recovery=None, on_windows=None):
    from agent_monitor.quota import codex_quota
    if account.get("renew_auth"):
        if recovery is None:
            raise LocalUnavailable("认证修复缺少记录通道，未发出请求。")
        recovery["initial_failure"] = diagnostics.safe_failure(account.get("auth_failure"))
        recovery["outcome"] = "refresh_failed"
    try:
        env = network_policy.child_environment(os.environ)
    except network_policy.NetworkPolicyError as exc:
        raise LocalUnavailable(str(exc)) from None
    # Bind the exact home consumed by the child, including the native default.
    home = Path(account.get("codex_home") or env.get("CODEX_HOME") or Path.home() / ".codex")
    auth_path = home / "auth.json"
    probe = account.get("temporary_503") or {}
    transport_probe = probe.get("policy") == "transport"
    binding = probe if transport_probe else account.get("transport_binding")
    transport_block = None
    identity = Account(account["account_id"], account.get("label"))
    transport_deadline = time.monotonic() + TIMEOUT
    if binding:
        file_hash = _file_digest(auth_path)
        if transport_probe and file_hash:
            binding = {**binding, "file_sha256": file_hash.hex()}
        transport_block = (_transport_auth_block(auth_path, identity, binding, transport_deadline)
                           if file_hash else "file_unverified")
        if transport_block:
            if transport_probe:
                raise LocalUnavailable("原配额文件、凭据或有效期已变化，未启动复查客户端。")
            binding = None
    query_schedule = account.get("query_schedule")
    try:
        if query_schedule:
            _check_scheduled_identity(auth_path, identity)
        else:
            codex_quota.check_identity(auth_path, account["account_id"], account.get("label"))
        if account.get("source_digest") and account["source_digest"] != codex_quota.recovery_source_digest(auth_path):
            raise codex_quota.ReadingError("认证来源已变化，未启动认证进程。")
        if account.get("renew_auth"):
            codex_quota.managed_access_token(auth_path)
            if not account.get("managed_auth"):
                if not account.get("source_digest"):
                    raise codex_quota.ReadingError("认证来源已变化，未启动认证进程。")
                codex_quota.file_auth_recovery_preflight(auth_path)
    except codex_quota.ReadingError as exc:
        raise LocalUnavailable(str(exc), failure=exc.failure) from None
    if account.get("renew_auth"):
        from agent_monitor.accounts.codex_accounts import child_environment
        # Managed recovery has the same identity boundary as managed login.
        # The helper keeps the selected Monitor route but excludes alternate
        # tokens and parent Codex configuration before starting the supplier.
        env = child_environment(home.parent)
        if not account.get("managed_auth"):
            # Existing native/profile configuration remains owned by this user.
            # Reuse the transport allowlist, but not Monitor's isolated HOME.
            env["HOME"] = str(Path.home())
    env["CODEX_HOME"] = str(home)
    original_digest = codex_quota.credential_digest(auth_path)
    auto = account.get("automatic_renewal")
    replacement = account.get("replacement")
    initial_source = account.get("scheduled_source_digest")
    original_file = _file_digest(auth_path) if auto else None
    env = {key: value for key, value in env.items()
           if key in codex_quota.FILE_AUTH_ENV_KEYS or key in {"HOME", "CODEX_HOME", network_policy.INTERNAL}}
    redactions = codex_quota.credential_secrets(auth_path)
    # SSH/launchd do not load shell rc files. Supply installed user binary paths
    # to the existing shim as well as to its backend lookup.
    env["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"),
                                  "/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", "")])
    shim = Path.home() / ".local/libexec/agent-shims/codex"
    command = str(shim) if shim.is_file() else shutil.which("codex", path=env["PATH"])
    if not command:
        raise LocalUnavailable("Codex CLI 不可用，请在这台机器上安装后刷新。")
    if (auto or replacement or transport_probe) and not automatic_egress.check_renewal_route(env):
        raise LocalUnavailable("无法确认本次自动查询的原出口，未发出请求。")
    try:
        arguments = [command, "app-server", "--listen", "stdio://", "-c", "features.respect_system_proxy=false",
                     "-c", 'cli_auth_credentials_store="file"']
        if transport_probe:
            arguments += ["-c", "chatgpt_base_url=" + json.dumps(codex_quota.OFFICIAL_BACKEND)]
            if codex_quota.TRANSPORT_CLIENTS.get(probe.get("transport_client_version"), {}).get("provider_pin"):
                # 0.177.3 can route quota reads through a custom usage_url.
                # This process consumes only the verified built-in account path.
                arguments += ["-c", 'model_provider="openai"']
        if account.get("renew_auth"):
            if account.get("managed_auth"):
                arguments += ["-c", 'forced_login_method="chatgpt"']
        check_query_schedule(query_schedule, identity)
        process = subprocess.Popen(arguments,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        raise LocalUnavailable("Codex CLI 无法启动，请检查这台机器上的安装；" +
                               diagnostics.failure_summary(diagnostics.failure_details(exc, stage="child_start"))) from None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    if process.stderr is not None:
        selector.register(process.stderr, selectors.EVENT_READ)
    client_output = bytearray()
    client_tail = bytearray()
    client_output_truncated = False
    def retain_client_output(chunk):
        nonlocal client_output_truncated
        if client_output_truncated:
            client_tail.extend(chunk)
            del client_tail[:-32768]
        else:
            client_output.extend(chunk)
            if len(client_output) > 65536:
                client_tail.extend(client_output[-32768:])
                del client_output[32768:]
                client_output_truncated = True
    buffer = b""
    deadline = time.monotonic() + CODEX_RPC_SECONDS

    def send(message):
        process.stdin.write((json.dumps(message) + "\n").encode())
        process.stdin.flush()

    def receive(request_id, method=None):
        nonlocal buffer
        while True:
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                message = json.loads(line)
                if message.get("id") == request_id:
                    if "error" in message:
                        if method in ("config/read", "experimentalFeature/list"):
                            # Config responses can contain private values. They never
                            # become a quota failure or a diagnostic excerpt.
                            raise LocalUnavailable("未能核实 Codex 客户端配额配置。")
                        # Keep failures visible and preserve the prior reading.
                        facts = _rpc_failure(message["error"], request_id,
                            redactions + codex_quota.credential_secrets(auth_path))
                        if method == "account/read":
                            facts["stage"] = "account_check"
                        error = RefreshError(_codex_rpc_error(message["error"], request_id), failure=facts)
                        error.strict_transport = codex_quota.strict_quota_transport(message, method)
                        error.quota_transport_failure = codex_quota.quota_transport_failure(message["error"], method)
                        error.authentication_quota_transport = codex_quota.authentication_quota_transport(message["error"], method)
                        error.official_quota_transport = codex_quota.authentication_quota_transport(
                            message["error"], method, official_only=True)
                        if error.authentication_quota_transport:
                            error.failure["http_status"] = 401
                        if codex_quota.official_quota_unavailable(message["error"], method):
                            error.failure.update(http_status=503, official_quota_503=True)
                        raise error
                    return message["result"]
            remaining = deadline - time.monotonic()
            ready = selector.select(max(0, remaining)) if remaining > 0 else []
            if not ready:
                raise RefreshError("Codex 配额请求超时，请重新刷新。",
                                   failure={"kind": "timeout", "timeout_seconds": CODEX_RPC_SECONDS})
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if key.fileobj is process.stderr:
                    if chunk:
                        retain_client_output(chunk)
                    else:
                        selector.unregister(process.stderr)
                    continue
                if not chunk:
                    raise RefreshError("Codex 配额读取进程退出，请检查 CLI 安装与登录状态。",
                                       failure={"kind": "process_exit", "returncode": process.poll()})
                buffer += chunk

    failed = None
    client_info = {}
    try:
        with _failure_stage("initialize"):
            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "agent_monitor", "version": "1"}}})
            client_info = receive(1)
        with _failure_stage("quota_read"):
            send({"method": "initialized"})
            sequence = 1
            config_ok = False
            version = codex_quota.client_version(client_info)
            if binding:
                transport_block = "client_binding"
            if (binding and codex_quota.transport_client_ready(client_info, home)
                    and (not transport_probe or version == probe.get("transport_client_version"))):
                # Configuration introspection is local. Keep these IDs separate
                # from the finite quota-RPC budget and its existing receipts.
                try:
                    transport_block = "client_config"
                    send({"id": -1, "method": "config/read", "params": {"includeLayers": bool(transport_probe)}})
                    capability = codex_quota.TRANSPORT_CLIENTS[version]
                    if codex_quota.transport_config_ready(receive(-1, "config/read"), pinned=bool(transport_probe),
                                                         provider_bound=capability["provider_pin"]):
                        if capability["runtime_feature"]:
                            transport_block = "runtime_config"
                            send({"id": -2, "method": "experimentalFeature/list", "params": {"limit": 500}})
                            config_ok = codex_quota.transport_feature_ready(receive(-2, "experimentalFeature/list"))
                        else:
                            # The 0.166/0.167 quota handler uses its startup file
                            # auth directly, without runtime-agent registration.
                            config_ok = True
                except RefreshError:
                    pass
                if config_ok:
                    transport_block = None
            if transport_probe and not config_ok:
                raise LocalUnavailable("当前 Codex 版本、文件来源、配额地址或认证配置未核实，未发出复查请求。")
            exact_failures = 0
            def request(method, params, *, admission=None):
                nonlocal redactions, sequence, exact_failures, config_ok, transport_block
                if time.monotonic() >= deadline:
                    raise RefreshError("本次检查已达到总时限，未发出下一阶段请求。", failure={"kind": "timeout", "timeout_seconds": CODEX_RPC_SECONDS})
                redactions += codex_quota.credential_secrets(auth_path)
                sequence += 1
                if config_ok and not transport_probe:
                    transport_block = _transport_auth_block(auth_path, identity, binding, deadline)
                    config_ok = not transport_block
                if account.get("temporary_503"):
                    from agent_monitor.quota import quota_unavailable
                    context = account["temporary_503"]
                    if (method != "account/rateLimits/read" or sequence != 2
                            or not automatic_egress.check_renewal_route(env)):
                        raise LocalUnavailable("配额复查出口或请求阶段已变化，未查询额度。")
                    with quota_unavailable.dispatch(Path(context["root"]), Account(account["account_id"], account["label"]),
                                                    auth_path, context):
                        if transport_probe and not _transport_auth_matches(auth_path, identity, binding, deadline):
                            raise LocalUnavailable("原配额凭据已变化，未发出复查请求。")
                        if context["native"]:
                            check_query_schedule(context, identity)
                        context["rpc_started"] = True
                        send({"id": sequence, "method": method, "params": params})
                elif replacement:
                    from agent_monitor.quota import quota_settings
                    from agent_monitor.accounts import account_holds
                    root = Path(replacement["root"])
                    with quota_settings.renewal_dispatch(root, replacement["profile"], identity, auth_path,
                            activity_records=replacement["records"], replacement=True) as allowed:
                        if (not allowed or method != "account/rateLimits/read" or sequence != 2
                                or original_digest != replacement["digest"]
                                or codex_quota.credential_digest(auth_path) != replacement["digest"]
                                or codex_quota.recovery_source_digest(auth_path) != account["source_digest"]
                                or account_holds.rejected_credential(root / "state", auth_path)
                                or not automatic_egress.check_renewal_route(env)):
                            raise LocalUnavailable("替换凭据复验条件已变化，未查询额度。")
                        codex_quota.check_identity(auth_path, identity.account_id, identity.label)
                        codex_quota.file_auth_recovery_preflight(auth_path)
                        # A broken pipe can leave the result unknown. Mark before writing.
                        replacement["rpc_started"] = True
                        send({"id": sequence, "method": method, "params": params})
                else:
                    with admission or nullcontext(), _query_selection(query_schedule):
                        if proof := account.get("ordinary_recovery"):
                            from agent_monitor.quota import quota_settings
                            disabled, unavailable = quota_settings.disabled_status(Path(proof["root"]))
                            if (unavailable or (identity.account_id, str(identity.label).casefold()) in disabled
                                    or proof["source"] != codex_quota.recovery_source_digest(auth_path)
                                    or (not account.get("renew_auth") and
                                        proof["credential"] != codex_quota.credential_digest(auth_path))):
                                raise LocalUnavailable("复查授权或登录已变化，未发送请求。")
                            codex_quota.check_identity(auth_path, identity.account_id, identity.label)
                        if query_schedule:
                            try:
                                check_query_schedule(query_schedule, identity)
                                _check_scheduled_identity(auth_path, identity)
                            except ScheduleChanged as exc:
                                if sequence == 2:
                                    raise
                                # A previous request really ran. Keep its failure,
                                # attempt and any spent retry or renewal budget.
                                if method == "account/read":
                                    recovery["outcome"] = "not_attempted"
                                raise codex_quota.ReadingError(str(exc), "invalid_result", "admission") from None
                        send({"id": sequence, "method": method, "params": params})
                try:
                    return receive(sequence, method)
                except RefreshError as exc:
                    if getattr(exc, "strict_transport", False):
                        exact_failures += 1
                        if config_ok and not transport_probe and exact_failures == sequence - 1:
                            transport_block = _transport_auth_block(auth_path, identity, binding, deadline)
                            if not transport_block:
                                exc.transport_credential_sha256 = binding["transport_credential_sha256"]
                                exc.transport_client_version = version
                    if (account.get("transport_binding") and getattr(exc, "quota_transport_failure", False)
                            and not getattr(exc, "transport_credential_sha256", None)):
                        exc.failure["transport_recheck_block"] = transport_block or "rpc_evidence"
                    raise
            try:
                retry = {"original_digest": original_digest, "deadline": deadline, "client_info": client_info}
                if query_schedule:
                    from agent_monitor.quota import quota_unavailable
                    retry["check_context"] = lambda: quota_unavailable.schedule_block(query_schedule, identity)
                options = ({"renew_auth": True, "recovery": recovery} if account.get("renew_auth") else
                           {"retry": retry} if not account.get("recovery_probe") else {})
                if initial_source:
                    reading = _read_scheduled_file(request, auth_path, account, retry, env, recovery, original_file, on_windows)
                else:
                    reading = codex_quota.read_bound(request, auth_path, account["account_id"], account.get("label"),
                                                      on_windows=on_windows, **options)
            except codex_quota.ReadingError as exc:
                # read_bound checks the file again after initialize. Once a
                # request has run, keep its outcome and any consumed budget.
                if query_schedule and sequence == 1 and exc.failure.get("kind") == "account_mismatch":
                    raise ScheduleChanged(str(exc)) from None
                raise RefreshError(str(exc), failure=exc.failure) from None
        if transport_probe and not _transport_auth_matches(auth_path, identity, binding, deadline):
            raise LocalUnavailable("配额复查期间原文件发生变化，未采纳读数。")
        value = _reading((reading["five_hour_used_pct"], reading["five_hour_resets_at"]),
                         (reading["seven_day_used_pct"], reading["seven_day_resets_at"]), plan=reading["plan"],
                         additional_windows=reading.get("additional_windows"))
        if retry.get("receipt"):
            value = dataclasses.replace(value, quota_observation={"quota_retry": retry["receipt"]})
        return dataclasses.replace(value, **{key: reading[key] for key in (
            "codex_quota_available", "ordinary_usage_allowed", "spend_control_reached", "rate_limit_reached_type", "reset_credits")})

    except BaseException as exc:
        failed = exc
        raise
    finally:
        selector.close()
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stderr is not None:
            os.set_blocking(process.stderr.fileno(), False)
            while True:
                try:
                    chunk = os.read(process.stderr.fileno(), 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                retain_client_output(chunk)
            process.stderr.close()
            if (failed is not None or account.get("renew_auth")) and (client_output or client_tail):
                captured = bytes(client_output)
                if client_output_truncated:
                    # Discard cut lines: their header/URL context may have held
                    # the only clue needed by credential redaction.
                    marker = b"\n[stderr middle omitted]\n"
                    captured = captured[:-len(marker)]
                    head = captured.rpartition(b"\n")[0] if b"\n" in captured else b""
                    tail = bytes(client_tail).partition(b"\n")[2]
                    captured = head + marker + tail
                safe_output = _safe_client_excerpt(
                    captured.decode(errors="replace"),
                    redactions + codex_quota.credential_secrets(auth_path),
                    limit=None)
                excerpt = safe_output
                if len(excerpt) > 512:
                    marker = " [middle omitted] "
                    excerpt = excerpt[:128] + marker + excerpt[-(512 - 128 - len(marker)):]
                if account.get("renew_auth") and recovery is not None:
                    recovery["client_diagnostics"] = excerpt
                if failed is not None:
                    failed.failure = {**diagnostics.failure_details(failed),
                        "client_diagnostics": excerpt,
                        "client_diagnostics_truncated": client_output_truncated or len(safe_output) > 512}
        if failed is not None and isinstance(client_info, dict) and isinstance(client_info.get("userAgent"), str):
            failed.failure = {**diagnostics.failure_details(failed), "client_version": _safe_client_excerpt(
                client_info["userAgent"], redactions, limit=256)}
        process.stdin.close()
        process.stdout.close()


def _safe_client_excerpt(value, secrets, *, truncated=False, limit=512):
    # Redact before the display limit, including a credential cut by the bounded
    # input buffer. Never classify free-form client logs as an upstream result.
    for secret in sorted(set(secrets), key=len, reverse=True):
        if not secret:
            continue
        if truncated:
            for size in range(min(len(secret) - 1, len(value)), 0, -1):
                if value.endswith(secret[:size]):
                    value = value[:-size] + "[redacted truncated credential]"
                    break
        value = value.replace(secret, "[redacted]")
    return diagnostics.safe_upstream_detail(value, limit=limit)


if __name__ == "__main__":
    recovery = {}
    target = {}
    windows = {}
    try:
        reader = {"claude": _claude, "codex": _codex}[sys.argv[1]]
        with _reader_lifetime(int(sys.argv[2]), float(sys.argv[3])):
            target = json.load(sys.stdin)
            if sys.argv[1] == "codex":
                reading = reader(target, recovery=recovery, on_windows=lambda _, shape: windows.update(shape))
            else:
                reading = reader(target)
        print(json.dumps({"reading": dataclasses.asdict(reading), "windows": windows, "authentication_recovery": recovery}))
    except RefreshError as exc:
        # `signed_out` is the class, carried as data because the parent runs in a
        # different process and only sees this line.
        print(json.dumps({"replacement_rpc_started": (target.get("replacement") or {}).get("rpc_started", False),
                          "probe_rpc_started": (target.get("temporary_503") or {}).get("rpc_started", False),
                          "error": str(exc), "signed_out": isinstance(exc, NotSignedIn),
                          "local_unavailable": isinstance(exc, LocalUnavailable),
                          "schedule_changed": isinstance(exc, ScheduleChanged),
                          "quota_transport_failure": getattr(exc, "quota_transport_failure", False),
                          "transport_credential_sha256": getattr(exc, "transport_credential_sha256", None),
                          "transport_client_version": getattr(exc, "transport_client_version", None),
                          "failure": diagnostics.failure_details(exc), "windows": windows, "authentication_recovery": recovery,
                          "official_quota_rejection": getattr(exc, "official_quota_rejection", False),
                          "account_quota_rejection": getattr(exc, "account_quota_rejection", None)}))
        sys.exit(1)
    except Exception as exc:
        # External errors can contain request headers or provider payloads.
        print(json.dumps({"replacement_rpc_started": (target.get("replacement") or {}).get("rpc_started", False),
                          "probe_rpc_started": (target.get("temporary_503") or {}).get("rpc_started", False),
                          "error": "配额请求失败，请检查这台机器的网络与登录状态后刷新。",
                          "failure": diagnostics.failure_details(exc), "windows": windows, "authentication_recovery": recovery,
                          "official_quota_rejection": getattr(exc, "official_quota_rejection", False),
                          "account_quota_rejection": getattr(exc, "account_quota_rejection", None)}))
        sys.exit(1)
