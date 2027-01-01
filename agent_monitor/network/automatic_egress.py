"""Lazy, machine-local admission for one automatic model-service quota batch."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
import math
import hashlib
import json
import threading
import time
import uuid

from agent_monitor.network import account_egress, network_policy
from agent_monitor.network.client_network import NetworkError, validated_origins

# Evidence is reusable only on the same helper and generation. No credentials or
# durable files: each target is observed at most once a minute in this process.
_lock = threading.Lock()
_cache = None
PROBE_WINDOW = 60
CHANGE_CATEGORIES = ("dns", "proxy", "address", "link", "mdns_debug", "other", "mixed", "routing", "settings")


# Codes from the local bridge only. Never persist arbitrary diagnostic text.
_GUARD_MESSAGES = {
    "automatic_route_changed": "本机收到网络配置变更通知，之前的出口检查已失效。",
    "automatic_admission_expired": "本批出口检查的有效期已结束。",
    "automatic_route_unobserved": "本机未能核实连接仍使用本批已确认的出口。",
    "automatic_admission_missing": "本机未找到本批已确认的出口检查记录。",
}


class Skipped(RuntimeError):
    def __init__(self, reason, targets=(), *, guard_reason=None, category=None):
        self.details = {"reason": reason, "checked_at": datetime.now(timezone.utc).isoformat(),
                        "targets": list(targets)}
        message = {
            "china": "模型服务出口地区为中国，本批自动查询已跳过。",
            "unknown": "无法确认模型服务出口地区，本批自动查询已跳过。",
            "route_changed": "模型服务出口线路或检查有效期已变化，本批剩余自动查询已停止。",
        }[reason]
        if reason == "route_changed" and isinstance(guard_reason, str) and guard_reason in _GUARD_MESSAGES:
            self.details["guard_reason"] = guard_reason
            if guard_reason == "automatic_route_changed":
                self.details["network_change"] = category if category in CHANGE_CATEGORIES else "unknown"
            message = _GUARD_MESSAGES[guard_reason] + "本批剩余自动查询已停止。"
        super().__init__(message)

    def interrupted_reason(self):
        # The client already started. "Skipped" or "route changed" alone
        # could wrongly suggest that nothing was sent, or a known cause.
        return _GUARD_MESSAGES.get(self.details.get("guard_reason"), "无法确认本次查询的出口保持有效。")

    def for_reader(self, stage):
        # Batch.skipped is shared even with a sibling whose reader already ran.
        skip = Skipped(self.details["reason"], guard_reason=self.details.get("guard_reason"))
        dispatch = "not_started" if stage in ("initial_check", "preparation") else "unknown"
        skip.details = dict(self.details, dispatch=dispatch, reader_stage=stage)
        return skip


def _observed_probe(host, route):
    with network_policy.using_route(route):
        env = network_policy.child_environment(os.environ, scope=uuid.uuid4().hex)
    result = account_egress._run_probe(host, env)
    status = network_policy.observations(env[network_policy.INTERNAL])
    events = [row for row in status.get("events", []) if row.get("target") == "https://" + host
              and row.get("result") == "connected"]
    event = events[-1] if events else {}
    return result, event


def _evidence(route):
    global _cache
    with _lock:
        before = network_policy.observations(route)
        generation = before.get("generation")
        if type(generation) is not int:
            raise Skipped("unknown")
        key = (route, generation)
        if not _cache or _cache[0] != key:
            _cache = (key, {})
        cached = _cache[1]
        due = [host for host in account_egress.TARGETS
               if host not in cached or cached[host][0] <= time.monotonic()]
        if due:
            with ThreadPoolExecutor(max_workers=len(due)) as pool:
                results = list(pool.map(lambda host: _observed_probe(host, route), due))
            for host, (result, event) in zip(due, results):
                delay = result.get("retry_after_seconds")
                if not isinstance(delay, (int, float)) or isinstance(delay, bool) or not math.isfinite(delay):
                    delay = 0
                # A failed target's backoff must never extend another target's
                # successful geography evidence. Successful evidence lasts 60s.
                ttl = PROBE_WINDOW if result.get("country_code") and not result.get("error") else max(PROBE_WINDOW, delay)
                cached[host] = (time.monotonic() + ttl, result, event)
        readings = [cached[host][1:] for host in account_egress.TARGETS]
        targets = [{key: result.get(key) for key in ("host", "ip", "country_code", "observed_at", "error")}
                   for result, _event in readings]
        for host, row in zip(account_egress.TARGETS, targets):
            remaining = math.ceil(cached[host][0] - time.monotonic())
            if remaining > PROBE_WINDOW:
                row["retry_after_seconds"] = remaining
        after = network_policy.observations(route)
        origins = {"https://" + host: event["route"]
                   for host, (result, event) in zip(account_egress.TARGETS, readings)
                   if result.get("country_code") and not result.get("error") and event.get("route")
                   and event.get("generation") == generation}
        reason = ("china" if any(row.get("country_code") == "CN" for row in targets) else
                  "unknown" if not origins or type(after.get("generation")) is not int else
                  "route_changed" if after["generation"] != generation else None)
        if reason == "route_changed":
            raise Skipped(reason, _safe_targets(targets), guard_reason="automatic_route_changed",
                          category=after.get("network_change"))
        return generation, origins, targets, reason


def _safe_targets(targets):
    return [{k: v for k, v in row.items() if k != "ip"} for row in targets]


class Batch:
    def __init__(self, *, origins=None, representative_origins=None):
        # The configuration owner must establish the representative mapping's
        # same-rule/same-egress premise. Proxy-key equality alone cannot do so.
        # Never derive this opt-in from existing Codex probe success.
        self.origins = origins
        self.representative_origins = dict(representative_origins) if isinstance(representative_origins, dict) else None
        self.lock = threading.Lock()
        self.env = None
        self.checked_at = None
        self.skipped = None
        self.targets = []
        self.renewal_env = None
        self.renewal_available = False
        self.route = None
        self.quota_egress = None
        self.quota_generation = None

    def environment(self):
        with self.lock:
            if self.skipped:
                raise self.skipped
            if self.env is None:
                try:
                    if self.origins is not None:
                        try:
                            self.origins = validated_origins(self.origins)
                        except NetworkError:
                            raise Skipped("unknown") from None
                        representatives = self.representative_origins
                        if (not representatives or set(representatives) != set(self.origins)
                                or any(not isinstance(value, str) or value not in {"https://" + host for host in account_egress.TARGETS}
                                       for value in representatives.values())):
                            raise Skipped("unknown")
                    route = network_policy.endpoint()
                    generation, origins, targets, reason = _evidence(route)
                    self.targets = _safe_targets(targets)
                    if reason:
                        guard_reason = "automatic_route_changed" if reason == "route_changed" else None
                        raise Skipped(reason, self.targets, guard_reason=guard_reason)
                    if self.origins is not None:
                        resolved = network_policy.resolve_origins(route, self.origins)
                        if resolved["generation"] != generation:
                            raise Skipped("route_changed", self.targets)
                        for origin, representative in self.representative_origins.items():
                            key = origins.get(representative)
                            if not key or key == "DIRECT" or resolved["routes"][origin] != key:
                                raise Skipped("unknown", self.targets)
                        origins = resolved["routes"]
                    scope = "auto-" + uuid.uuid4().hex
                    self.route = route
                    self.renewal_available = self.origins is None and len(origins) == len(account_egress.TARGETS)
                    target = next((row for row in targets if row.get("host") == "chatgpt.com"), {})
                    proxy = origins.get("https://chatgpt.com")
                    if proxy and target.get("ip") and target.get("country_code") and not target.get("error"):
                        digest = hashlib.sha256(json.dumps(
                            [proxy, target["ip"], target["country_code"]]).encode()).hexdigest()
                        self.quota_egress = (proxy, digest)
                        self.quota_generation = generation
                    options = {"strict_origins": True} if self.origins is not None else {}
                    network_policy.admit_automatic(route, scope, generation, sorted(set(origins.values())), 120,
                                                   origins=origins if self.renewal_available or self.origins is not None else None,
                                                   **options)
                    with network_policy.using_route(route):
                        self.env = network_policy.child_environment(os.environ, scope=scope)
                    self.checked_at = datetime.now(timezone.utc).isoformat()
                except network_policy.NetworkPolicyError:
                    self.skipped = Skipped("unknown", self.targets)
                    raise self.skipped from None
                except Skipped as exc:
                    self.skipped = exc
                    self.targets = exc.details["targets"]
                    raise
            self.check()
            return dict(self.env)

    def renewal_environment(self):
        """Narrow the original admission; a renewal cannot start a new quota batch."""
        with self.lock:
            if not self.env or self.skipped or not self.renewal_available:
                return None
            if self.renewal_env is None:
                try:
                    scope = network_policy.narrow_automatic(self.env[network_policy.INTERNAL])
                    with network_policy.using_route(self.route):
                        self.renewal_env = network_policy.child_environment(self.env, scope=scope)
                except network_policy.NetworkPolicyError:
                    return None
            return dict(self.renewal_env)

    def transport_environment(self, original_env):
        """Bind one ordinary reader's connection evidence to its own original admission."""
        self.environment()
        with self.lock:
            if not self.renewal_available or self.skipped:
                return None
            try:
                scope = network_policy.narrow_automatic(original_env[network_policy.INTERNAL], transport_reader=True)
                with network_policy.using_route(self.route):
                    return network_policy.child_environment(original_env, scope=scope)
            except network_policy.NetworkPolicyError:
                return None

    def replacement_environment(self):
        """Admit a quota-only child of this batch, without the OAuth origin."""
        self.environment()
        with self.lock:
            if not self.renewal_available or self.skipped:
                raise Skipped("unknown", self.targets)
            try:
                scope = network_policy.narrow_automatic(self.env[network_policy.INTERNAL], quota_only=True)
                with network_policy.using_route(self.route):
                    env = network_policy.child_environment(self.env, scope=scope)
            except network_policy.NetworkPolicyError:
                raise Skipped("unknown", self.targets) from None
            if not check_renewal_route(env):
                status = network_policy.observations(env[network_policy.INTERNAL])
                raise Skipped("route_changed", self.targets, guard_reason=status.get("automatic_rejection"))
            return env

    def check(self):
        """Bridge rejection is local admission, never a provider failure/pause."""
        if self.skipped:
            raise self.skipped
        if self.env:
            status = network_policy.observations(self.env[network_policy.INTERNAL])
            if type(status.get("generation")) is not int:
                self.skipped = Skipped("unknown", self.targets)
                raise self.skipped
            rejection = status.get("automatic_rejection")
            if rejection:
                self.skipped = Skipped("route_changed", self.targets, guard_reason=rejection,
                                       category=status.get("network_change"))
                raise self.skipped


def check_renewal_route(env):
    """Locally resolve both pinned origins on the original scoped bridge."""
    route = env.get(network_policy.INTERNAL)
    return bool(route and network_policy.renewal_ready(route))
