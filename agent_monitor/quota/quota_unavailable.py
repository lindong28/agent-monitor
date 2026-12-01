"""Machine-local, revocable one-probe permission for a confirmed Codex quota 503."""
import argparse
import fcntl
import hashlib
import json
import shlex
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from agent_monitor import diagnostics, hub_config
from agent_monitor.accounts.upstream_controls import Controls
from agent_monitor.network import automatic_egress, network_policy
from agent_monitor.paths import PROJECT_ROOT
from agent_monitor.quota import codex_quota, quota_applicability, quota_refresh, quota_settings
from agent_monitor.quota.quota_messages import write_message
from agent_monitor.snapshots import generation
from agent_monitor.snapshots.generation import self_certified_host_identity
from parsers import accounts


def topology_identity():
    config = hub_config.configuration()
    return hashlib.sha256(json.dumps([config["hub"], config["url"]]).encode()).hexdigest()


def installation(root):
    machine = hub_config.local_machine()
    if not machine:
        return None
    identity = [machine, topology_identity(), self_certified_host_identity(),
                str((Path(root) / "state").resolve())]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def policy_path(root):
    return Path(root) / "state/codex-quota-503.json"


def enabled(root):
    try:
        value = json.loads(policy_path(root).read_text())
    except FileNotFoundError:
        return False
    if not isinstance(value, dict) or value.get("version") != 1 or type(value.get("enabled")) is not bool:
        raise ValueError("503 复查授权文件无效")
    return value["enabled"] and bool(value.get("installation")) and value["installation"] == installation(root)


def change(root, action):
    path = policy_path(root)
    if action == "status":
        return enabled(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "enable":
            binding = installation(root)
            if not binding:
                raise ValueError("本机未加入所配置的 Monitor 拓扑。")
            write_message(path, {"version": 1, "enabled": True, "installation": binding})
        elif action == "revoke":
            write_message(path, {"version": 1, "enabled": False})
        else:
            raise ValueError("未知授权操作")
        return enabled(root)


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


def eligible(pause, account, profile, auth, root):
    failure = (pause or {}).get("failure") or {}
    at = (pause or {}).get("at")
    return (bool(pause) and pause.get("reason") == "quotaRefreshFailed" and not pause.get("probe_attempt")
            and not pause.get("source") and type(at) in (int, float)
            and time.time() >= at + hub_config.quota_interval()
            and failure.get("official_quota_503") is True and failure.get("stage") == "quota_read"
            and failure.get("kind") == "rpc_error" and failure.get("rpc_code") == -32603
            and failure.get("http_status") == 503 and not failure.get("authentication_recovery")
            and not failure.get("quota_retry") and failure.get("quota_egress_sha256")
            and failure.get("account_profile") == profile
            and failure.get("account_fingerprint") == quota_refresh.account_fingerprint("codex", account)
            and failure.get("source_digest") == codex_quota.recovery_source_digest(auth)
            and enabled(root) and failure.get("quota_installation_sha256") == installation(root))


@contextmanager
def dispatch(root, account, auth, context):
    """Exclude local grant/selection changes until the quota RPC is written."""
    path = policy_path(root)
    with path.with_suffix(".lock").open("rb") as permit, (path.parent / "quota-settings.lock").open("a") as settings:
        fcntl.flock(permit, fcntl.LOCK_SH)
        fcntl.flock(settings, fcntl.LOCK_SH)
        if not enabled(root) or installation(root) != context["installation"]:
            raise quota_refresh.LocalUnavailable("503 复查授权已变化。")
        if context["native"] and auth.resolve() != accounts.CODEX_AUTH.resolve():
            raise quota_refresh.LocalUnavailable("本机默认账号来源已变化。")
        if context["profile"]:
            from parsers import codex_profiles
            profile = next((p for p in codex_profiles.discover() if p.account
                            and p.account["name"] == context["profile"]
                            and (p.home / "auth.json").resolve() == auth.resolve()
                            and (p.account["account_id"], p.account["email"]) == (account.account_id, account.label)), None)
            if not profile or not quota_settings.dispatch_selected(profile, context["records"], root):
                raise quota_refresh.LocalUnavailable("此账号的自动查询已关闭。")
        if context["source_digest"] != codex_quota.recovery_source_digest(auth):
            raise quota_refresh.LocalUnavailable("503 原事件的账号来源已变化。")
        codex_quota.check_identity(auth, account.account_id, account.label)
        if not codex_quota.credential_digest(auth):
            raise quota_refresh.LocalUnavailable("此账号缺少原配额读取所需的访问凭据。")
        yield


def recent_success(state, account):
    previous = state.get("last_pause") or {}
    saved = previous.get("quota_rechecked_at")
    return (type(saved) in (int, float) and time.time() < saved + hub_config.quota_interval()
            and (previous.get("failure") or {}).get("account_fingerprint")
            == quota_refresh.account_fingerprint("codex", account))


def scheduled(root, account, profile, auth, records, batch, *, native=False):
    """Called only by a due, enrolled local collector after its exclusions check."""
    from agent_monitor.quota import quota_service
    controls = Controls(root / "state/upstream_controls")
    state = controls.read("codex")
    pause = state.get("pause")
    def saved_block():
        snapshot = quota_service.read_cache(root / "state/quota_snapshot.json").get("codex") or {}
        rows = snapshot.get("managed_accounts", []) if profile else [snapshot]
        for row in rows:
            if ((row.get("account_profile"), row.get("account_id"), row.get("account_label"))
                    == (profile, account.account_id, account.label) and quota_applicability.current_window(row)):
                return dict(row)
        raise quota_refresh.LocalUnavailable("本周期已复查此账号，尚未读取到已保存的结果。")

    if not pause:
        return saved_block() if recent_success(state, account) else None
    try:
        allowed = not state.get("active") and eligible(pause, account, profile, auth, root)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        allowed = False
    if not allowed:
        # Never turn a check that observed a hold into an ordinary read. Another
        # collector may release that hold before this one reaches admission.
        current = controls.read("codex")
        if (not current.get("pause") and (current.get("last_pause") or {}).get("id") == pause["id"]
                and recent_success(current, account)):
            return saved_block()
        raise quota_refresh.ObservedHold("本轮查询受原暂停保护。")
    failure = pause["failure"]
    context = {"root": str(root.absolute()), "profile": profile, "native": native, "records": records,
               "source_digest": failure["source_digest"], "installation": failure["quota_installation_sha256"]}
    try:
        with dispatch(root, account, auth, context):
            pass
    except codex_quota.ReadingError as exc:
        raise quota_refresh.LocalUnavailable("503 复查无法核实原账号或凭据来源，保留暂停。",
                                            failure=exc.failure) from None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise quota_refresh.LocalUnavailable("503 复查无法核实本机授权，保留暂停。",
                                            failure=diagnostics.failure_details(exc, stage="admission")) from None
    batch.environment()
    if not batch.quota_egress or batch.quota_egress[1] != failure["quota_egress_sha256"]:
        raise quota_refresh.LocalUnavailable("当前出口与 503 原事件不一致，保留暂停。")
    env = batch.replacement_environment()
    request = {"profile": profile, "pause_id": pause["id"], "account_id": account.account_id,
               "account_label": account.label, "mode": "temporary_quota_503"}
    admitted = {}
    error = {"kind": "interrupted"}
    try:
        with network_policy.using_route(env[network_policy.INTERNAL]):
            block = quota_service.recover_codex_quota(account.label, pause["id"], expected_id=account.account_id,
                root=root, admitted_probe=admitted, profile=profile, temporary_503=context)
        error = None
        return block
    except (quota_refresh.RefreshError, automatic_egress.Skipped) as exc:
        error = diagnostics.failure_details(exc)
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # The source or grant may change at the final save, or another local
        # writer can hold the resume lock. Keep this failure with its account.
        error = diagnostics.failure_details(exc)
        raise quota_refresh.LocalUnavailable("503 复查未完成保存或解除暂停，请查看原事件。", failure=error) from None
    finally:
        if admitted.get("id"):
            current = controls.read("codex").get("pause") or {}
            receipt = {"ok": error is None, "request": request, "observed_at": datetime.now(timezone.utc).isoformat(),
                       "pause_id": current.get("id"), "failure": error, "automatic": True}
            try:
                controls.record_recovery(receipt, attempt_id=admitted["id"])
            except (OSError, RuntimeError) as exc:
                diagnostics.monitor.record_failure("recovery_receipt", exc)


def node_result(root, action, machine=None, topology=None, host=None):
    local = hub_config.local_machine()
    if machine and (machine != local or topology != topology_identity() or host != self_certified_host_identity()):
        raise ValueError("目标机器或 Monitor 拓扑身份已变化。")
    return {"machine": local, "enabled": change(root, action)}


def apply_topology(root, action):
    from agent_monitor.runtime import rollout
    from agent_monitor.snapshots import sync
    if not hub_config.is_hub():
        raise ValueError("请在本套 Monitor 的 Hub 上操作整个拓扑。")
    machines = rollout.topology().machines
    topology = topology_identity()
    results = []
    for machine in machines:
        try:
            if machine.is_self:
                row = node_result(root, action, machine.name, topology, self_certified_host_identity())
            else:
                current = generation.read_current_generation(machine.name, root=root / "state/generations")
                if current is None:
                    raise ValueError("Hub 尚未接纳目标机器的身份")
                try:
                    host = current.meta["source_host_identity"]
                finally:
                    current.close()
                args = ["~/.local/bin/agent-monitor", "quota-503-policy", action, "--expect-machine",
                        machine.name, "--expect-topology", topology, "--expect-host", host]
                command = args[0] + " " + shlex.join(args[1:])
                reply = subprocess.run([*sync._SSH_PREFIX, machine.ssh_host, command],
                    text=True, capture_output=True, timeout=20, check=True)
                row = json.loads(reply.stdout)
            if (not isinstance(row, dict) or row.get("machine") != machine.name
                    or type(row.get("enabled")) is not bool
                    or (action != "status" and row["enabled"] != (action == "enable"))):
                raise ValueError("未取得绑定本机的授权回执")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            row = {"machine": machine.name, "error": type(exc).__name__}
        results.append(row)
    return results


def main():
    parser = argparse.ArgumentParser(description="本机已启用查询的 Codex 账号可在原出口复查一次 HTTP 503。")
    parser.add_argument("action", choices=("status", "enable", "revoke"))
    parser.add_argument("--topology", action="store_true", help="从本套 Hub 逐机办理并回读结果")
    parser.add_argument("--expect-machine", help=argparse.SUPPRESS)
    parser.add_argument("--expect-topology", help=argparse.SUPPRESS)
    parser.add_argument("--expect-host", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.topology:
            rows = apply_topology(PROJECT_ROOT, args.action)
            print(json.dumps(rows, ensure_ascii=False))
            if any("error" in row for row in rows):
                parser.exit(1)
            return
        row = node_result(PROJECT_ROOT, args.action, args.expect_machine, args.expect_topology, args.expect_host)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"503 复查授权未确认：{exc}\n")
    print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
