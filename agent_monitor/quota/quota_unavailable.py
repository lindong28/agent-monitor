"""Independently revocable, machine-bound permissions for one scheduled quota check."""
import argparse
import fcntl
import hashlib
import json
import re
import shlex
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from agent_monitor import diagnostics, hub_config
from agent_monitor.accounts.upstream_controls import Controls
from agent_monitor.network import automatic_egress, network_policy
from agent_monitor.paths import PROJECT_ROOT, configuration_path
from agent_monitor.quota import codex_quota, quota_applicability, quota_refresh, quota_settings
from agent_monitor.quota.quota_messages import write_message
from agent_monitor.snapshots import generation
from agent_monitor.snapshots.generation import self_certified_host_identity
from parsers import accounts


def topology_identity():
    config = hub_config.configuration()
    return hashlib.sha256(json.dumps([config["hub"], config["url"]]).encode()).hexdigest()


def exporter_identity(root, observed=None):
    """Reproduce the roleless exporter's last verified deployment identity."""
    if observed is None:
        from agent_monitor.runtime.rollout_node import configuration_signature
        from agent_monitor.snapshots import machine_config
        config_path = partial(configuration_path, root=root)
        machines = machine_config.load_machine_config(config_path("machines"), retirement_root=root / "state/generations")
        observed = {"root": str(root.resolve()), "members": sorted(machines.by_name),
                    "config": configuration_signature(config_path, None, machine_config._config_json)}
    return hashlib.sha256(json.dumps([observed["root"], observed["members"], observed["config"]]).encode()).hexdigest()


def installation_digest(root, machine, topology, host):
    identity = [machine, topology, host, str((Path(root) / "state").resolve())]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def installation(root, *, exporter_owner=None, transport=False):
    machine = hub_config.local_machine()
    if machine:
        topology = topology_identity()
    else:
        if exporter_owner is None:
            try:
                receipt = json.loads(policy_path(root, transport=transport).read_text())
            except FileNotFoundError:
                return None
            if not isinstance(receipt, dict) or not receipt.get("enabled"):
                return None
            exporter_owner = receipt.get("exporter_owner")
        if not isinstance(exporter_owner, list) or len(exporter_owner) != 2 or not all(exporter_owner):
            return None
        topology = [exporter_owner, exporter_identity(root)]
    return installation_digest(root, machine, topology, self_certified_host_identity())


def policy_path(root, *, transport=False):
    return Path(root) / "state" / ("codex-quota-transport.json" if transport else "codex-quota-503.json")


def grant_installation(root, transport):
    return installation(root, transport=True) if transport else installation(root)


def enabled(root, *, transport=False):
    try:
        value = json.loads(policy_path(root, transport=transport).read_text())
    except FileNotFoundError:
        return False
    if not isinstance(value, dict) or value.get("version") != 1 or type(value.get("enabled")) is not bool:
        raise ValueError("配额复查授权文件无效")
    return value["enabled"] and bool(value.get("installation")) and value["installation"] == grant_installation(root, transport)


def transport_enabled(root):
    return enabled(root, transport=True)


def change_transport(root, action):
    return change(root, action, transport=True)


def change(root, action, *, exporter_owner=None, expected_installation=None, transport=False):
    path = policy_path(root, transport=transport)
    if action == "status":
        return enabled(root, transport=transport)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if exporter_owner:
            try:
                previous = json.loads(path.read_text())
            except FileNotFoundError:
                previous = {}
            if previous.get("enabled") and previous.get("exporter_owner") != exporter_owner:
                raise ValueError("该 exporter 当前许可属于不同的拓扑或机器槽位。")
        if action == "enable":
            binding = installation(root, exporter_owner=exporter_owner) if exporter_owner else grant_installation(root, transport)
            if not binding or (expected_installation is not None and binding != expected_installation):
                raise ValueError("本机未加入所配置的 Monitor 拓扑。")
            write_message(path, {"version": 1, "enabled": True, "installation": binding,
                                 **({"exporter_owner": exporter_owner} if exporter_owner else {})})
        elif action == "revoke":
            write_message(path, {"version": 1, "enabled": False})
        else:
            raise ValueError("未知授权操作")
        return enabled(root, transport=transport)


def original_route(batch, env, started_at):
    """Batch traces are shared. Accept only a complete interval with one quota route."""
    binding = batch.quota_egress
    if not binding or not batch.renewal_available:
        return None
    status = network_policy.observations(env[network_policy.INTERNAL])
    events = status.get("events")
    if (status.get("coverage") != "recent_connections_only" or status.get("automatic_rejection")
            or type(batch.quota_generation) is not int or status.get("generation") != batch.quota_generation
            or not isinstance(events, list) or len(events) >= 64
            or not all(isinstance(event, dict) and isinstance(event.get("at"), str) for event in events)):
        return None
    routes = {(event.get("route"), event.get("generation")) for event in events if event.get("at", "") >= started_at
              and event.get("target") == "https://chatgpt.com" and event.get("result") == "connected"}
    return binding[1] if routes == {(binding[0], batch.quota_generation)} else None


def transport_failure(failure):
    return (failure.get("official_quota_transport") is True and not failure.get("official_quota_503")
            and failure.get("http_status") is None and failure.get("rpc_data") is None
            and not failure.get("upstream_code") and bool(failure.get("transport_credential_sha256"))
            and failure.get("transport_client_version") in codex_quota.TRANSPORT_CLIENT_VERSIONS)


def binding_matches(pause, account, profile, auth, root, transport):
    failure = pause.get("failure") or {}
    if (not account or not auth or not failure.get("quota_egress_sha256") or
            failure.get("account_profile") != profile or
            failure.get("account_fingerprint") != quota_refresh.account_fingerprint("codex", account) or
            failure.get("source_digest") != codex_quota.recovery_source_digest(auth) or
            not failure.get("quota_installation_sha256") or
            failure["quota_installation_sha256"] != grant_installation(root, transport)):
        return False
    return not transport or (transport_failure(failure) and
                             failure["transport_credential_sha256"] == codex_quota.credential_digest(auth))


def member_block(root, account):
    """Apply the local operator decision to this workspace and member only."""
    identity = account.account_id, str(account.label).casefold()
    disabled, error = quota_settings.query_eligibility(root)(identity)
    if error:
        return error
    return "此账号已由用户停用。" if disabled else None


def _native_event(failure):
    return failure.get("native_source") is True and not failure.get("account_profile")


def _native_owner(root, account, auth):
    """Capture the current scheduler without changing the original recovery source."""
    from agent_monitor.quota import quota_service
    if member_block(root, account) or auth.resolve() != accounts.CODEX_AUTH.resolve():
        raise quota_refresh.LocalUnavailable("原生登录已变化或停用，保留暂停。")
    home, owner = quota_service._native_registration(auth, account)
    if owner is None:
        return {}
    directory, device, inode, modified, name = owner
    if (directory / "codex").resolve() != home:
        raise quota_refresh.LocalUnavailable("登记账号只共用凭据文件，无法确认原登录目录。")
    # Use the same directory metadata as the operation guard, including in the reader process.
    return {"profile": name, "revision": [device, inode, modified]}


def eligible(pause, account, profile, auth, root):
    failure = (pause or {}).get("failure") or {}
    at = (pause or {}).get("at")
    if (not pause or pause.get("reason") != "quotaRefreshFailed" or pause.get("probe_attempt")
            or pause.get("source") or type(at) not in (int, float) or time.time() < at + hub_config.quota_interval()
            or failure.get("stage") != "quota_read" or failure.get("kind") != "rpc_error"
            or failure.get("rpc_code") != -32603 or failure.get("authentication_recovery")):
        return False
    transport = transport_failure(failure)
    if not transport and not (failure.get("official_quota_503") is True and failure.get("http_status") == 503
                              and not failure.get("quota_retry") and not failure.get("official_quota_transport")):
        return False
    return enabled(root, transport=transport) and binding_matches(pause, account, profile, auth, root, transport)


def transport_status(root, pause, account, profile, auth):
    failure = (pause or {}).get("failure") or {}
    # Old receipts can explain the manual path; only bound raw evidence admits a check.
    if not failure.get("official_quota_transport") and not codex_quota.quota_transport_failure({
            "code": failure.get("rpc_code"), "message": failure.get("rpc_message"),
            "data": failure.get("rpc_data")}, "account/rateLimits/read"):
        return None
    original = (None if failure.get("official_quota_transport") else
                diagnostics.safe_transport_block(failure.get("transport_recheck_block")))
    result = {"original_block": original} if original else {}
    try:
        active_grant = transport_enabled(root)
        result["grant"] = "enabled" if active_grant else "disabled"
        agent = failure.get("client_version")
        version = codex_quota.client_version({"userAgent": agent})
        unsupported = (isinstance(agent, str) and agent.startswith("agent_monitor/")
                       and isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version)
                       and version not in codex_quota.TRANSPORT_CLIENT_VERSIONS)
        if pause.get("probe_attempt"):
            result["state"] = "spent"
        elif not active_grant:
            result["state"] = "disabled"
        elif unsupported:
            result.update(state="unsupported_client", client_version=version)
        elif not transport_failure(failure) or not failure.get("quota_egress_sha256"):
            result["state"] = "insufficient_evidence"
        elif not binding_matches(pause, account, profile, auth, root, True) or type(pause.get("at")) not in (float, int):
            result["state"] = "conditions_changed"
        else:
            if not profile:
                try:
                    profile = _native_owner(root, account, auth).get("profile")
                except quota_refresh.LocalUnavailable:
                    return {**result, "state": "conditions_changed"}
                if profile and not _native_event(failure):
                    return {**result, "state": "insufficient_evidence"}
            state = "awaiting_cycle"
            if profile:
                selection = quota_settings.read(root, include_activity=False)
                row = next((item for item in selection["accounts"] if
                            (item["profile"], item["account_id"], item["account_label"]) ==
                            (profile, account.account_id, account.label)), None)
                if row is None:
                    state = "conditions_changed"
                elif not row["enabled"]:
                    state = "follow_running" if selection["follow_running"] else ("used_recovery_not_authorized" if selection.get("follow_used") else "not_selected")
            elif hub_config.configuration().get("native_codex_quota_after_use_since"):
                # This is a condition on the next check, not evidence of pending use.
                state = "native_after_use"
            result["state"] = state
            if state in {"not_selected", "follow_running"}:
                result["selection_profile"] = profile
            if state in {"awaiting_cycle", "follow_running", "native_after_use"}:
                result["due_at"] = pause["at"] + hub_config.quota_interval()
        return result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {**result, "grant": "unknown", "state": "conditions_changed"}


@contextmanager
def dispatch(root, account, auth, context):
    """Exclude local grant/selection changes until the quota RPC is written."""
    transport = context.get("policy") == "transport"
    path = policy_path(root, transport=transport)
    with path.with_suffix(".lock").open("rb") as permit, (path.parent / "quota-settings.lock").open("a") as settings:
        fcntl.flock(permit, fcntl.LOCK_SH)
        fcntl.flock(settings, fcntl.LOCK_SH)
        if not enabled(root, transport=transport) or grant_installation(root, transport) != context["installation"]:
            raise quota_refresh.LocalUnavailable("配额复查授权已变化。")
        if context["native"] and auth.resolve() != accounts.CODEX_AUTH.resolve():
            raise quota_refresh.LocalUnavailable("本机默认账号来源已变化。")
        if "native_owner" in context and _native_owner(root, account, auth) != context["native_owner"]:
            raise quota_refresh.LocalUnavailable("原生登录的目录登记已变化，保留暂停。")
        if context["profile"]:
            from parsers import codex_profiles
            profile = next((p for p in codex_profiles.discover() if p.account
                            and p.account["name"] == context["profile"]
                            and (p.home / "auth.json").resolve() == auth.resolve()
                            and (p.account["account_id"], p.account["email"]) == (account.account_id, account.label)), None)
            if not profile or not quota_settings.dispatch_selected(
                    profile, context["records"], root, allow_used=False, original=context["selection"]):
                raise quota_refresh.LocalUnavailable("此账号的自动查询已关闭。")
        if context["source_digest"] != codex_quota.recovery_source_digest(auth):
            raise quota_refresh.LocalUnavailable("配额原事件的账号来源已变化。")
        codex_quota.check_identity(auth, account.account_id, account.label)
        digest = codex_quota.credential_digest(auth)
        if transport and (not digest or digest != context.get("transport_credential_sha256")):
            raise quota_refresh.LocalUnavailable("原事件的凭据已变化，保留暂停。")
        if not digest:
            raise quota_refresh.LocalUnavailable("此账号缺少原配额读取所需的访问凭据。")
        yield


def recent_success(state, account):
    previous = state.get("last_pause") or {}
    saved = previous.get("quota_rechecked_at")
    return (type(saved) in (int, float) and time.time() < saved + hub_config.quota_interval()
            and (previous.get("failure") or {}).get("account_fingerprint")
            == quota_refresh.account_fingerprint("codex", account))


def native_schedule(root, since):
    # Reader subprocesses must use the same selected override as the collector.
    return {"root": str(root.absolute()), "hub_config_path": str(hub_config.CONFIG_PATH.absolute()),
            "native_since": quota_applicability.timestamp(since)}


def schedule_block(schedule, account):
    """A changed selection affects only requests that have not been sent."""
    try:
        if "fixed_key" in schedule:
            if quota_settings.fixed_query_selected(schedule):
                return None
            return "固定查询设置已变化，等待下一轮按新设置判断。"
        config = hub_config.configuration(schedule["hub_config_path"])
    except (OSError, ValueError):
        return "无法核实本机自动查询设置，已停止后续请求。"
    if quota_applicability.timestamp(config.get("native_codex_quota_after_use_since")) != schedule["native_since"]:
        return "本机自动查询设置已变化，等待下一轮按新设置判断。"
    return member_block(Path(schedule["root"]), account)


def scheduled(root, account, profile, auth, records, batch, *, native=False, native_since=None,
              expected_pause_id=None, admitted_probe=None, before_claim=None):
    """Called only by a due, enrolled local collector after its exclusions check."""
    from agent_monitor.quota import quota_service
    controls = Controls(root / "state/upstream_controls")
    state = controls.read("codex")
    pause = state.get("pause")
    if expected_pause_id is not None and (pause or {}).get("id") != expected_pause_id:
        return None

    def source_profile(event):
        if (profile and _native_event(event.get("failure") or {})
                and auth.parent.resolve() == accounts.CODEX_AUTH.parent.resolve()):
            return None
        return profile

    def saved_block(current):
        # Reuse the actual source, even when the new selection has a name.
        name = source_profile(current["last_pause"])
        snapshot = quota_service.read_cache(root / "state/quota_snapshot.json").get("codex") or {}
        rows = snapshot.get("managed_accounts", []) if name else [snapshot]
        for row in rows:
            if ((row.get("account_profile"), row.get("account_id"), row.get("account_label"))
                    == (name, account.account_id, account.label) and quota_applicability.current_window(row)):
                return dict(row)
        raise quota_refresh.LocalUnavailable("本周期已复查此账号，尚未读取到已保存的结果。")

    if not pause:
        return saved_block(state) if recent_success(state, account) else None
    failure = pause.get("failure") or {}
    try:
        origin = source_profile(pause)
        if origin != profile:
            auth = accounts.CODEX_AUTH
        allowed = not state.get("active") and eligible(pause, account, origin, auth, root)
        if allowed and not origin:
            owner = _native_owner(root, account, auth)
            allowed = owner.get("profile") == profile
        if allowed and profile:
            from parsers import codex_activity
            selection = quota_settings.read(root, include_activity=False)
            row = next((item for item in selection['accounts'] if
                        (item['profile'], item['account_id'], item['account_label']) ==
                        (profile, account.account_id, account.label)), None)
            # Only choices that qualified at admission can carry this check.
            initial = {"fixed_key": row["key"] if row and row["enabled"] else None,
                       "follow_running": selection["follow_running"] and codex_activity.live(records)}
            allowed = bool(row and row.get("disabled", False) is False and any(initial.values()))
            # A late peer reading settles standby use, not a selected profile's probe.
            before_claim = None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        allowed = False
    if not allowed:
        # Never turn a check that observed a hold into an ordinary read. Another
        # collector may release that hold before this one reaches admission.
        current = controls.read("codex")
        if (not current.get("pause") and (current.get("last_pause") or {}).get("id") == pause["id"]
                and recent_success(current, account)):
            return saved_block(current)
        raise quota_refresh.ObservedHold("本轮查询受原暂停保护。")
    context = {"root": str(root.absolute()), "profile": profile, "native": native, "records": records,
               "source_digest": failure["source_digest"], "installation": failure["quota_installation_sha256"]}
    if profile:
        context["selection"] = initial
    if not origin:
        context["native_owner"] = owner
    if native:
        context.update(native_schedule(root, native_since))
    if transport_failure(failure):
        context.update(policy="transport", transport_credential_sha256=failure["transport_credential_sha256"],
                       transport_client_version=failure["transport_client_version"])

    def check_selection():
        try:
            with dispatch(root, account, auth, context):
                if native:
                    quota_refresh.check_query_schedule(context, account)
        except codex_quota.ReadingError as exc:
            raise quota_refresh.LocalUnavailable("配额复查无法核实原账号或凭据来源，保留暂停。",
                                                failure=exc.failure) from None
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise quota_refresh.LocalUnavailable("配额复查无法核实本机授权，保留暂停。",
                                                failure=diagnostics.failure_details(exc, stage="admission")) from None

    check_selection()
    batch.environment()
    if not batch.quota_egress or batch.quota_egress[1] != failure["quota_egress_sha256"]:
        raise quota_refresh.LocalUnavailable("当前出口与原配额事件不一致，保留暂停。")
    # The batch can block. A cancelled probe needs no quota-only route.
    if (controls.read("codex").get("pause") or {}).get("id") != pause["id"]:
        raise quota_refresh.ObservedHold("原暂停事件已变化，未继续准备复查。")
    check_selection()
    if context.get("policy") == "transport":
        context.update(quota_route=batch.quota_egress[0], quota_generation=batch.quota_generation)
    env = batch.replacement_environment()
    request = {"profile": origin, "pause_id": pause["id"], "account_id": account.account_id,
               "account_label": account.label, "mode": "temporary_quota_transport" if context.get("policy") == "transport" else "temporary_quota_503"}
    admitted = admitted_probe if admitted_probe is not None else {}
    error = {"kind": "interrupted"}
    try:
        with network_policy.using_route(env[network_policy.INTERNAL]):
            block = quota_service.recover_codex_quota(account.label, pause["id"], expected_id=account.account_id,
                root=root, admitted_probe=admitted, profile=origin, temporary_503=context, before_claim=before_claim)
        error = None
        return block
    except (quota_refresh.RefreshError, automatic_egress.Skipped) as exc:
        # The pause may have changed while waiting for the provider lock.
        # Keep the original outcome until a durable probe has been claimed.
        if not admitted.get("id") and isinstance(exc, quota_refresh.RefreshError):
            raise quota_refresh.ObservedHold(str(exc), failure=exc.failure) from exc
        error = diagnostics.failure_details(exc)
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # The source or grant may change at the final save, or another local
        # writer can hold the resume lock. Keep this failure with its account.
        error = diagnostics.failure_details(exc)
        raise quota_refresh.LocalUnavailable("配额复查未完成保存或解除暂停，请查看原事件。", failure=error) from None
    finally:
        if admitted.get("id"):
            current = controls.read("codex").get("pause") or {}
            receipt = {"ok": error is None, "request": request, "observed_at": datetime.now(timezone.utc).isoformat(),
                       "pause_id": current.get("id"), "failure": error, "automatic": True}
            try:
                controls.record_recovery(receipt, attempt_id=admitted["id"], block=block if error is None else None)
            except (OSError, RuntimeError) as exc:
                diagnostics.monitor.record_failure("recovery_receipt", exc)


def exporter_has_query_account(root):
    # Distinguish an empty installation from an unreadable credential or
    # registry. None of these checks sends a quota request or changes selection.
    try:
        native = accounts.codex_account_from_payload(json.loads(accounts.CODEX_AUTH.read_text()))
    except FileNotFoundError:
        native = None
    from parsers import codex_profiles
    errors = []
    profiles = codex_profiles.discover(source_errors=errors)
    if errors:
        raise ValueError("无法核实 exporter 的账号目录。")
    selected = quota_settings.read(root)
    enrolled = {row["profile"] for row in selected["accounts"] if row.get("effective_enabled")}
    if native:
        native_home = accounts.CODEX_AUTH.parent.resolve()
        registered = next((p for p in profiles if p.account and p.home.resolve() == native_home
                           and p.account["account_id"] == native.account_id and p.account["email"] == native.label), None)
        if not registered or registered.account["name"] in enrolled:
            return True
    return bool(enrolled)


def node_result(root, action, machine=None, topology=None, host=None, exporter=None, *, transport=False):
    local = hub_config.local_machine()
    if exporter is not None:
        if (local is not None or not machine or not topology or host != self_certified_host_identity()
                or exporter != exporter_identity(root)):
            raise ValueError("目标 exporter 的物理机器或已部署配置发生变化。")
        owner = [machine, topology]
        try:
            existing = json.loads(policy_path(root, transport=transport).read_text())
        except FileNotFoundError:
            existing = None
        if existing is not None:
            enabled(root, transport=transport)  # Validate the existing grant before reporting an outcome.
            if existing["enabled"] and existing.get("exporter_owner") != owner:
                raise ValueError("该 exporter 当前许可属于不同的拓扑或机器槽位。")
        revoking_grant = action == "revoke" and existing and existing["enabled"]
        if not revoking_grant and not exporter_has_query_account(root):
            return {"machine": machine, "enabled": False, "applicability": "no_enabled_accounts"}
        binding = installation_digest(root, None, [owner, exporter], host)
        return {"machine": machine, "enabled": change(root, action, exporter_owner=owner, expected_installation=binding, transport=transport)}
    if machine and (machine != local or topology != topology_identity() or host != self_certified_host_identity()):
        raise ValueError("目标机器或 Monitor 拓扑身份已变化。")
    if action == "enable" and not local:
        raise ValueError("请从已接纳此 exporter 的 Hub 启用。")
    return {"machine": local, "enabled": change(root, action, transport=transport)}


def released_exporter(root, machine):
    from agent_monitor.runtime import rollout_node
    release = rollout_node.read_record(root / "state/release.json") or {}
    if release.get("status") != "installed" or release.get("targets", {}).get(machine.name) != machine.ssh_host:
        return None
    node = release.get("nodes", {}).get(machine.name) or {}
    observed = node.get("observed") or {}
    if (node.get("status") == "installed" and "hub" in observed and observed["hub"] is None
            and observed.get("root") and observed.get("config") and isinstance(observed.get("members"), list)):
        return exporter_identity(root, observed)
    return None


def apply_topology(root, action, *, transport=False):
    from agent_monitor.runtime import rollout
    from agent_monitor.snapshots import sync
    if not hub_config.is_hub():
        raise ValueError("请在本套 Monitor 的 Hub 上操作整个拓扑。")
    machines = rollout.topology().machines
    topology = topology_identity()
    results = []
    for machine in machines:
        exporter = None
        try:
            if machine.is_self:
                row = node_result(root, action, machine.name, topology, self_certified_host_identity(), transport=transport)
            else:
                current = generation.read_current_generation(machine.name, root=root / "state/generations")
                if current is None:
                    raise ValueError("Hub 尚未接纳目标机器的身份")
                try:
                    host = current.meta["source_host_identity"]
                finally:
                    current.close()
                args = ["~/.local/bin/agent-monitor", "quota-transport-policy" if transport else "quota-503-policy", action, "--expect-machine",
                        machine.name, "--expect-topology", topology, "--expect-host", host]
                exporter = released_exporter(root, machine)
                if exporter:
                    args.extend(["--expect-exporter", exporter])
                command = args[0] + " " + shlex.join(args[1:])
                reply = subprocess.run([*sync._SSH_PREFIX, machine.ssh_host, command],
                    text=True, capture_output=True, timeout=20, check=True)
                row = json.loads(reply.stdout)
            if not isinstance(row, dict) or row.get("machine") != machine.name or type(row.get("enabled")) is not bool:
                raise ValueError("未取得绑定本机的授权回执")
            if "applicability" in row:
                if not exporter or row["applicability"] != "no_enabled_accounts" or row["enabled"]:
                    raise ValueError("无法核实 exporter 的查询适用性")
            elif action != "status" and row["enabled"] != (action == "enable"):
                raise ValueError("未取得对应的设置回执")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            row = {"machine": machine.name, "error": type(exc).__name__}
        results.append(row)
    return results


def main():
    parser = argparse.ArgumentParser(description="查看、启用或撤销本机指定类型的单次配额复查。")
    parser.add_argument("--transport", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("action", choices=("status", "enable", "revoke"))
    parser.add_argument("--topology", action="store_true", help="从本套 Hub 逐机办理并回读结果")
    parser.add_argument("--expect-machine", help=argparse.SUPPRESS)
    parser.add_argument("--expect-topology", help=argparse.SUPPRESS)
    parser.add_argument("--expect-host", help=argparse.SUPPRESS)
    parser.add_argument("--expect-exporter", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.topology:
            rows = apply_topology(PROJECT_ROOT, args.action, transport=args.transport)
            print(json.dumps(rows, ensure_ascii=False))
            if any("error" in row for row in rows):
                parser.exit(1)
            return
        row = node_result(PROJECT_ROOT, args.action, args.expect_machine, args.expect_topology, args.expect_host, args.expect_exporter, transport=args.transport)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"配额复查授权未确认：{exc}\n")
    print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
