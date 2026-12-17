"""Quota status and confirmed recovery on an explicitly enrolled, outbound connector."""
from datetime import datetime, timezone
import os
import re
import time
import uuid

from agent_monitor.network import client_network, network_policy
from agent_monitor.snapshots import generation, machine_config

CAPABILITY = "quota-recovery-device-v1"
REPORT_INTERVAL = 20
REPORT_TTL = 60


class DeviceUnavailable(client_network.NetworkError):
    def __init__(self, reason):
        super().__init__(reason, 503)


def enrolled_local(fingerprint):
    if not fingerprint:
        return None
    try:
        machine = machine_config.load_machine_config().self_machine
    except (OSError, ValueError):
        return None
    if machine.quota_device_fingerprint == fingerprint:
        return machine.name
    return None


def accept_registration(machine_name, route):
    machine = machine_config.load_machine_config().by_name.get(machine_name)
    if (machine is None or machine.is_self or not machine.quota_device_fingerprint
            or CAPABILITY not in route.capabilities
            or machine.quota_device_fingerprint != getattr(route, "recovery_device_fingerprint", None)):
        return False
    route.quota_machine = machine_name
    return True


def local_report():
    from agent_monitor.accounts.upstream_controls import Controls
    from agent_monitor.paths import state_path
    state = Controls(state_path("upstream_controls")).read("codex")
    return {"source_host_identity": generation.self_certified_host_identity(),
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "clear": state.get("pause") is None and state.get("active") is None}


def receive_report(route, report):
    if (not route.quota_machine or not isinstance(report, dict)
            or set(report) != {"source_host_identity", "observed_at", "clear"}
            or not isinstance(report["source_host_identity"], str)
            or not re.fullmatch(r"host-v1:[0-9a-f]{64}", report["source_host_identity"])
            or type(report["clear"]) is not bool):
        raise DeviceUnavailable("设备状态上报格式或身份未通过核验。")
    try:
        stamp = datetime.fromisoformat(report["observed_at"])
        if stamp.tzinfo is None:
            raise ValueError("missing timezone")
        age = time.time() - stamp.timestamp()
    except (TypeError, ValueError, OverflowError):
        age = float("inf")
    if not -10 <= age <= REPORT_TTL:
        raise DeviceUnavailable("设备观测时间已过期，请核对设备时钟和连接。")
    with route.guard:
        received = time.monotonic()
        # The connector compares deadlines on its own clock. Anchor them to
        # its last sample and elapsed Hub monotonic time, including queue time.
        route.quota_report = (received - max(0, age), dict(report), stamp.timestamp() - received)


def connected(machine):
    with client_network.hub.guard:
        routes = [r for r in client_network.hub.routes.values() if r.quota_machine == machine.name
                  and getattr(r, "recovery_device_fingerprint", None) == machine.quota_device_fingerprint
                  and not r.stopped.is_set() and time.monotonic() - r.last_seen <= client_network.LEASE_SECONDS]
    if len(routes) != 1:
        raise DeviceUnavailable(f"Hub 未取得 {machine.name} 的唯一已登记连接。请在该设备运行 agent-monitor connect status；连接已停止时运行 agent-monitor service restart connector，再点“更新状态”。")
    route = routes[0]
    with generation.generation_admission_snapshot() as admission:
        node = next((item for item in admission.admitted if item.host == machine.name), None)
        if node is None:
            raise DeviceUnavailable("Hub 尚未确认该机器的采集身份，请维护者核对设备登记和最近采集。")
        identity = node.meta["source_host_identity"]
    with route.guard:
        latest = route.quota_report
        if not latest or time.monotonic() - latest[0] > REPORT_TTL:
            raise DeviceUnavailable(f"Hub 尚未收到 {machine.name} 的新状态。请核对设备是否在线、连接端是否运行，再点“更新状态”。")
        if latest[1]["source_host_identity"] != identity:
            raise DeviceUnavailable("上报设备与已接纳的机器身份不符，请维护者核对配对设备和采集来源。")
        return route, identity, latest[1]


def exchange(route, identity, operation, payload, timeout):
    with route.guard:
        latest = route.quota_report
        now = time.monotonic()
        if not latest or now - latest[0] > REPORT_TTL or latest[1]["source_host_identity"] != identity:
            raise DeviceUnavailable("设备的状态或身份已变化，请更新状态。")
        deadline = latest[2] + now + min(12, timeout)
    message = {"operation": operation, "machine": route.quota_machine, "identity": identity,
               "connection": route.id, "expires": deadline, "payload": payload}
    item = route.enqueue(None, None, kind=CAPABILITY, confirmed=message)
    try:
        if not item.ready.wait(timeout) or not isinstance(item.observation, dict):
            raise DeviceUnavailable("未取得设备回执。请先更新状态核对结果，再决定下一步。")
        result = item.observation
        if result.get("refused") or not isinstance(result.get("value"), dict):
            raise DeviceUnavailable("设备未能完成这一步。请在原设备核对连接、当前暂停及出口确认，再更新状态。")
        return result["value"]
    finally:
        route.finish(item, None)


def execute(connector, message):
    from agent_monitor.network import account_egress
    from agent_monitor.quota import quota_recovery
    if (not connector.quota_machine or not isinstance(message, dict)
            or connector.quota_machine != message.get("machine") or message.get("connection") != connector.registration["id"]
            or enrolled_local(connector.quota_fingerprint) != connector.quota_machine
            or message.get("identity") != generation.self_certified_host_identity()
            or type(message.get("expires")) not in (int, float) or not 0 < message["expires"] - time.time() <= 15):
        raise ValueError("设备或任务已变化")
    op, payload = message["operation"], message["payload"]
    if op in ("status", "incident"):
        if payload:
            if set(payload) != {"profile", "pause_scope"}:
                raise ValueError("无效的状态范围")
            quota_recovery.validate_selection(payload["profile"], payload["pause_scope"])
            if quota_recovery.is_monitor_recovery(payload["profile"], payload["pause_scope"]):
                raise ValueError("账号属于 Hub")
        return quota_recovery.local_status(**payload, **({"incident": True} if op == "incident" else {}))
    if op == "preview":
        result = account_egress.preview(connector)
        confirmed = client_network.confirmation(result)
        result["device_confirmation"] = connector.quota_approvals.issue(
            payload["action"], payload["scope"], [payload["pause"], payload["scope"]], context=confirmed)
        return result
    if op == "recover":
        value = quota_recovery.validate_request(payload["request"])
        if value["machine"] != connector.quota_machine or quota_recovery.is_monitor_recovery(value.get("profile"), value.get("pause_scope")):
            raise ValueError("恢复对象与设备不符")
        scope = quota_recovery.approval_scope(value)
        expected = connector.quota_approvals.consume(payload["ticket"], quota_recovery.approval_action(value), scope,
                                                     [value["pause_id"], scope])
        if not client_network.confirmation_current(expected, connector.observe()):
            raise client_network.ConfirmationChanged("设备出口已变化，请重新预览并确认。")
        # Reuse the bridge's expiring, per-origin admission. It also rejects a
        # route change between this check and the actual provider connection.
        parent = "auto-" + uuid.uuid4().hex
        routes = expected["routes"]
        network_policy.admit_automatic(connector.endpoint, parent, expected["generation"],
                                       sorted(set(routes.values())), 90, origins=routes)
        with network_policy.using_route(connector.endpoint):
            parent_url = network_policy.child_environment(os.environ, scope=parent)[network_policy.INTERNAL]
            child = network_policy.narrow_automatic(parent_url, quota_only=value.get("mode") != "renew_auth")
            pinned = network_policy.child_environment(os.environ, scope=child)[network_policy.INTERNAL]
        return quota_recovery.local_recovery(value, pinned_endpoint=pinned)
    raise ValueError("不支持的配额操作")
