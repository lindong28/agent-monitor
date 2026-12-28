"""Bindings to installed official clients. A dashboard action cannot supply a command."""

from pathlib import Path
import tempfile
import time

from agent_monitor import client_registry as registry
from agent_monitor.accounts import client_policy as policy, client_process
from agent_monitor.accounts.codex_accounts import LOGIN_SECONDS, SEND_SECONDS
from agent_monitor.network import automatic_egress, network_policy


MESSAGE = "Reply with OK."
QUOTA_SECONDS = 90


def _blocked(reason, *, scope="account"):
    return {"status": "not_sent", "reason": reason, "scope": scope}


class AutomaticRoute:
    label = "账号所属机自动读取"

    def __init__(self, runtime, p):
        self.batch = automatic_egress.Batch(
            origins=runtime.origins("quota", p), representative_origins=runtime.representatives(p))

    def check_before_start(self):
        self.batch.environment()

    def environment(self, base):
        endpoint = self.batch.environment()[network_policy.INTERNAL]
        with network_policy.using_route(endpoint):
            return network_policy.child_environment(base)


class Runtime:
    def __init__(self, store):
        self.store = store
        self.client = store.client
        self.adapter = self.client.adapter
        self.binary = self.client.executable()
        self.installed = self.binary is not None
        self._approved_binary = None
        self._preflight = {}

    def home(self, p):
        return registry.profile_home(self.store.root, self.client, p["id"])

    def discover(self, p):
        return self.adapter.identity(self.home(p))

    def options(self, profile):
        return {"region": profile["region"]} if self.client.id == "kimi" else {}

    def origins(self, action, p):
        if action == "auto":
            action = "quota"
        if hasattr(self.adapter, "origins"):
            return self.adapter.origins(action, self.home(p), **self.options(p))
        return self.adapter.ORIGINS.get(action, ())

    def representatives(self, p):
        return policy.mapping(self.client.id, self.origins("quota", p))

    def _binary_identity(self):
        stat = self.binary.stat()
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def selection(self, action, profiles):
        self._approved_binary = self._binary_identity()
        return policy.digest([self._approved_binary, action,
                              [(p["id"], p["identity"], self.origins(action, p),
                                self.representatives(p) if action == "auto" else None) for p in profiles]])

    def unavailable(self, action, p):
        home = self.home(p)
        if self.client.id == "kimi" and p["managed"] and action in ("login", "quota", "send"):
            # One passive view can need the same answer for multiple controls.
            # Execution checks it again with the selected profile exclusively held.
            if home not in self._preflight:
                self._preflight[home] = self.adapter.service_preflight(home)
            problem = self._preflight[home]
            if not problem and action == "send":
                problem = self.adapter.unavailable(action, home, managed=True)
        else:
            problem = self.adapter.unavailable(action, home, managed=p["managed"])
        if problem or action == "launch":
            return problem
        if not client_process.guard_available():
            return "原机需要可验证的网络与工具隔离。当前只提供本地记录。"
        if not p["managed"]:
            return "默认目录无法独立验证本次操作的账号身份，请使用原生客户端。"
        if not self.origins(action, p):
            return "尚未核实官方服务目标。"
        return None

    def reread(self, p):
        return self.client.id == "kimi"

    def run(self, action, profile, operation_id, route, cancelled, challenge, dispatched):
        home = self.home(profile)
        if (not profile["managed"] or not self.binary or self.binary != self.client.executable()
                or self._approved_binary != self._binary_identity()):
            return _blocked("请重新核实原机官方客户端及账号。")
        deadline = time.monotonic() + {"login": LOGIN_SECONDS, "quota": QUOTA_SECONDS, "send": SEND_SECONDS}[action]
        with tempfile.TemporaryDirectory(prefix="agent-monitor-client-") as directory:
            work = Path(directory).resolve()
            if (not client_process.verified_version(self.binary, self.adapter, work, deadline, cancelled)
                    or self._binary_identity() != self._approved_binary):
                return _blocked("客户端版本与已核验版本不一致，未启动账号操作。请先核对版本。", scope="shared")
            if hasattr(self.adapter, "service_preflight"):
                issue = self.adapter.service_preflight(home)
                if issue:
                    return _blocked(issue)
            env = client_process.environment(home, work, self.adapter.environment(
                home, managed=True, **self.options(profile)), route)
            model = profile["model"]
            if hasattr(self.adapter, "service_command"):
                dispatched("preflight" if action == "send" else "dispatch")
                result = self._service(action, profile, home, work, env, deadline, cancelled, challenge)
                if action != "send" or result.get("status") != "completed":
                    return result
                model = result["model"]
                route.check_before_start()
            else:
                if action != "login":
                    current = policy.subject(self.discover(profile))
                    if not current or current != policy.subject(profile["identity"]):
                        return _blocked("不能确认所选账号仍在使用原身份，请先核对。")
            if hasattr(self.adapter, "prepare"):
                self.adapter.prepare(action, home, work)
            args = self.adapter.command(action, home, model=model, message=MESSAGE,
                                        operation_id=operation_id, **self.options(profile))
            dispatched()
            with client_process.child(self.binary, args, home, work, env, deadline, cancelled) as child:
                output = child.read(self.adapter, challenge if action == "login" else None)
                result = self.adapter.result(action, *output)
            if action == "send" and result.get("status") != "completed":
                result.update(status="unknown", scope="shared")
            if action == "login" and result.get("status") == "completed" and not result.get("identity"):
                result["identity"] = self.discover(profile)
            return result

    def _service(self, action, p, home, work, env, deadline, cancel, challenge):
        adapter = self.adapter
        with client_process.child(self.binary, adapter.service_command(), home, work, env, deadline,
                                  cancel, listen=True) as server:
            address = server.service(adapter)

            def call(kind):
                return server.local(adapter, address, kind, p["region"])

            if action == "login":
                result = call("login")
                while result["status"] == "pending":
                    if result.get("challenge"):
                        challenge(result["challenge"])
                    if cancel.wait(min(1, server.left())):
                        return {"status": "cancelled", "reason": "登录已停止，请先核对原账号状态。", "scope": "account"}
                    result = call("login_poll")
                if result["status"] != "completed":
                    return result
            current = call("identity")
            if action == "login":
                return current
            who = policy.subject(current.get("identity"))
            if not who or who != policy.subject(p["identity"]):
                if who:
                    p.update(conflict=True, bound=False, automatic=False)
                    p.pop("enrollment", None)
                return _blocked("当前身份与原账号不一致或无法确认，已停止操作。")
            if action == "quota":
                result = call("quota")
                result["identity"] = current["identity"]
                return result
            model = call("model")
            if (model["status"] != "completed" or not model.get("model")
                    or (p["model"] and model["model"] != p["model"])):
                return _blocked("所选模型与官方登录账号的模型不匹配，请先核实。")
            reading = call("quota")
            rows = policy.windows(reading.get("windows"))
            if (reading.get("status") != "completed" or not rows or reading.get("allowed") is False
                    or not all(row["remaining"] is not None and row["remaining"] > 0 for row in rows)):
                return _blocked("未能核实可用额度，测试消息未派发。请单独刷新配额。", scope="none")
            return model
