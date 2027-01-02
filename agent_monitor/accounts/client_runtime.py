"""Bindings to installed official clients. A dashboard action cannot supply a command."""

from pathlib import Path
import tempfile
import threading
import time

from agent_monitor import client_registry as registry
from agent_monitor.accounts import native_login
from agent_monitor.accounts import agy_native, client_policy as policy, client_process, grok_observe, grok_terminal, kimi_binding
from agent_monitor.accounts.codex_accounts import LOGIN_SECONDS, SEND_SECONDS, now
from agent_monitor.network import automatic_egress, network_policy


MESSAGE = "Reply with OK."
QUOTA_SECONDS = 90


def _blocked(reason, *, scope="account"):
    return {"status": "not_sent", "reason": reason, "scope": scope}


def _changed(action):
    if action == "login":
        return {"status": "unknown", "scope": "account", "reason": "登录状态在核实期间发生变化，请核对原账号。"}
    if action == "quota":
        return {"status": "failed", "scope": "account", "reason": kimi_binding.VERIFY}
    return _blocked(kimi_binding.VERIFY)


def _preflight_failure(result):
    # A refused check is not a dispatched action. Preserve the adapter's
    # restriction and safe reason so the next member cannot bypass a pause.
    return _blocked(result["reason"], scope=result["scope"])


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
        self.recheck_identity = False
        self.shared_login = None
        self.shared_epoch = None

    def shared_quota(self, p):
        return ((self.client.id == "agy" and agy_native.slot(p))
                or (self.client.id == "grok" and grok_observe.slot(p)))

    def shared_read_current(self, p):
        return self.reader().current(self.store, p)

    def reader(self):
        return {"grok": grok_observe, "agy": agy_native}[self.client.id]

    def home(self, p):
        return registry.profile_home(self.store.root, self.client, p["id"])

    def discover(self, p):
        return self.adapter.identity(self.home(p))

    def options(self, profile):
        return {"region": profile["region"]} if self.client.id == "kimi" else {}

    def origins(self, action, p):
        if action == "login" and self.shared_quota(p):
            return native_login.origins(self.client.id)
        if action == "observe" and self.client.id == "grok" and p["id"] == "native":
            return grok_observe.ORIGINS
        if action == "auto":
            action = "quota"
        if action in ("quota", "send") and self.shared_quota(p):
            return self.reader().ORIGINS
        if hasattr(self.adapter, "origins"):
            targets = self.adapter.origins(action, self.home(p), **self.options(p))
            if self.client.id == "kimi" and action == "send":
                # Preview covers identity, dispatch and the follow-up quota read.
                return tuple(dict.fromkeys((*self.origins("quota", p), *targets)))
            return targets
        return self.adapter.ORIGINS.get(action, ())

    def representatives(self, p):
        return policy.mapping(self.client.id, self.origins("quota", p))

    def _binary_identity(self):
        stat = self.binary.stat()
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def launch_verified(self):
        identity = self._binary_identity()
        with tempfile.TemporaryDirectory(prefix="agent-monitor-launch-") as work:
            return (client_process.verified_version(self.binary, self.adapter, Path(work).resolve(),
                                                     time.monotonic() + 10, threading.Event(), action="launch")
                    and self.binary == self.client.executable() and self._binary_identity() == identity)

    def selection(self, action, profiles):
        self._approved_binary = self._binary_identity()
        if action == "login" and self.shared_quota(profiles[0]):
            self.shared_epoch = native_login.stamp(self.store)
            self.shared_login = native_login.target(self.client.id, profiles[0])
            return policy.digest([self.reader().SCOPE, self.store.owner, "reauthenticate", self.shared_login,
                                  self.shared_epoch, self._approved_binary, self.origins(action, profiles[0])])
        if action == "observe" and self.client.id == "grok":
            self.shared_epoch = grok_observe.epoch(self.store)
            return policy.digest([grok_observe.SCOPE, self.store.owner, action, self.shared_epoch, self._approved_binary])
        if action in {"quota", "auto", "send"} and any(self.shared_quota(p) for p in profiles):
            reader = self.reader()
            self.shared_epoch = reader.epoch(self.store)
            self.shared_login = reader.expected(self.store, profiles[0])
            return policy.digest([reader.SCOPE, self.store.owner, action, self.shared_login, self.shared_epoch,
                                  self._approved_binary, reader.BUILD, reader.ORIGINS, reader.MIN_INTERVAL,
                                  self.representatives(profiles[0]) if action == "auto" else
                                  MESSAGE if action == "send" else None])
        return policy.digest([self._approved_binary, action,
                              [(p["id"], p["identity"], self.origins(action, p),
                                self.representatives(p) if action == "auto" else None) for p in profiles]])

    def unavailable(self, action, p):
        home = self.home(p)
        if action == "login" and self.shared_quota(p):
            if (not native_login.target(self.client.id, p) or not native_login.stamp(self.store)
                    or not native_login.supported(self.store, self.binary)):
                return native_login.VERIFY
            return None
        if action == "send" and self.shared_quota(p):
            if reason := self.unavailable("quota", p):
                return reason
            if (p.get("quota_historical") or not p.get("native_epoch")
                    or not policy.native_confirmed(p)
                    or not self.reader().complete_profile(p) or not self.shared_read_current(p)):
                return "请先在原账号刷新额度，核实当前登录。"
            return None
        if action == "observe" or (action == "quota" and self.client.id == "grok" and not p["managed"]):
            if (self.client.id != "grok" or p["id"] != "native" or p["managed"] or p.get("bound")
                    or p.get("identity") or p.get("restored_email") or p.get("conflict")
                    or not grok_terminal.supported(self.binary) or not client_process.guard_available()
                    or grok_terminal.observation(self.store)[1] or not grok_observe.epoch(self.store)):
                return grok_observe.UNAVAILABLE
            if action == "quota" and not grok_observe.expected(self.store, p):
                return grok_observe.VERIFY
            return None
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
        if (not problem and action == "launch" and self.client.id == "kimi" and p["managed"]
                and p.get("bound") and not kimi_binding.valid_since(p, self.store.owner, kimi_binding.context(home))):
            return kimi_binding.VERIFY
        if problem or action == "launch":
            return problem
        if not client_process.guard_available():
            return "原机需要可验证的网络与工具隔离。当前只提供本地记录。"
        if action == "quota" and self.shared_quota(p):
            if not agy_native.expected(self.store, p):
                return agy_native.VERIFY
            if not agy_native.supported(self.binary):
                return "本机 agy 版本未验证，仍可用终端接入。"
            return None
        if not p["managed"]:
            return "默认目录无法独立验证本次操作的账号身份，请使用原生客户端。"
        if not self.origins(action, p):
            return "尚未核实官方服务目标。"
        return None

    def reread(self, p):
        return self.client.id == "kimi"

    def _shared_send(self, profile, route, cancelled, dispatched):
        reader = self.reader()

        def unchanged():
            return bool(self.shared_login and self.shared_epoch
                        and self.shared_epoch == profile.get("native_epoch") == reader.epoch(self.store)
                        and self.shared_login == reader.expected(self.store, profile)
                        and self.binary == self.client.executable() and self._approved_binary == self._binary_identity())

        if not unchanged() or self.unavailable("send", profile):
            return dict(status="not_sent", scope="none", revoke=True,
                        reason="原机登录或客户端已变化，未试发。请先核实原账号和额度。")
        dispatched("preflight")
        return reader.send(self.binary, self.home(profile), route, cancelled, dispatched,
                           expected=self.shared_login, guard=unchanged, message=MESSAGE)

    def run(self, action, profile, operation_id, route, cancelled, challenge, dispatched):
        home = self.home(profile)
        if (not self.binary or self.binary != self.client.executable()
                or self._approved_binary != self._binary_identity()):
            return _blocked("请重新核实原机官方客户端及账号。")
        if action == "login" and self.shared_quota(profile):
            return native_login.run(self, profile, route, cancelled, challenge, dispatched)
        if action == "send" and self.shared_quota(profile):
            return self._shared_send(profile, route, cancelled, dispatched)
        if self.client.id == "grok" and action in ("observe", "quota") and not profile["managed"]:
            if (not self.shared_epoch or self.shared_epoch != grok_observe.epoch(self.store)
                    or self.unavailable(action, profile)):
                return grok_observe.mismatch()
            if action == "observe":
                result = grok_observe.query(self.binary, home, route, cancelled, dispatched)
            else:
                if not self.shared_login or self.shared_login != grok_observe.expected(self.store, profile):
                    return grok_observe.mismatch()
                result = grok_observe.query(self.binary, home, route, cancelled, dispatched, expected=self.shared_login)
            if self.shared_epoch != grok_observe.epoch(self.store):
                return grok_observe.mismatch()
            if action == "quota" and result.get("status") == "completed":
                result["native_epoch"] = self.shared_epoch
            return result
        if not profile["managed"]:
            if (action == "quota" and self.shared_quota(profile) and self.shared_login
                    and self.shared_epoch and self.shared_epoch == agy_native.epoch(self.store)
                    and self.shared_login == agy_native.expected(self.store, profile)):
                result = agy_native.query(self.binary, home, self.shared_login, route, cancelled, dispatched)
                if self.shared_epoch != agy_native.epoch(self.store):
                    return dict(status="failed", scope="none", revoke=True, reason=agy_native.MISMATCH)
                if result.get("status") == "completed":
                    result["native_epoch"] = self.shared_epoch
                return result
            return _blocked("原生账号已变化，请核实后再操作。")
        deadline = time.monotonic() + {"login": LOGIN_SECONDS, "quota": QUOTA_SECONDS, "send": SEND_SECONDS}[action]
        with tempfile.TemporaryDirectory(prefix="agent-monitor-client-") as directory:
            work = Path(directory).resolve()
            if (not client_process.verified_version(self.binary, self.adapter, work, deadline, cancelled, action=action)
                    or self._binary_identity() != self._approved_binary):
                return _blocked("客户端版本与已核验版本不一致，未启动账号操作。请先核对版本。", scope="shared")
            if hasattr(self.adapter, "service_preflight"):
                issue = self.adapter.service_preflight(home)
                if issue:
                    return _blocked(issue)
            env = client_process.environment(home, work, self.adapter.environment(
                home, managed=True, **self.options(profile)), route)
            model = profile["model"]
            verified = None
            if hasattr(self.adapter, "service_command"):
                dispatched("preflight" if action == "send" else "dispatch")
                result = self._service(action, profile, home, work, env, deadline, cancelled, challenge)
                if result.get("status") == "identity_recheck":
                    result = self._recheck_quota(profile, home, result["expected"], route, deadline,
                                                 cancelled, dispatched)
                if result.get("status") != "completed":
                    return result
                verified = result.get("verified_context")
                if not verified or verified != kimi_binding.context(home):
                    return _changed(action)
                if action != "send":
                    return result
                model = result["model"]
                route.check_before_start()
                if self.client.id == "kimi":
                    # A 401 must not let the model client renew into another
                    # account. Only the two separate read phases may renew.
                    dispatch_route = route.restricted(self.adapter.origins(
                        "send", home, **self.options(profile)))
                    dispatch_route.check_before_start()
                    env = client_process.environment(home, work, self.adapter.environment(
                        home, managed=True, **self.options(profile)), dispatch_route)
            else:
                if action != "login":
                    current = policy.subject(self.discover(profile))
                    if not current or current != policy.subject(profile["identity"]):
                        return _blocked("不能确认所选账号仍在使用原身份，请先核对。")
            if hasattr(self.adapter, "prepare"):
                self.adapter.prepare(action, home, work)
            args = self.adapter.command(action, home, model=model, message=MESSAGE,
                                        operation_id=operation_id, **self.options(profile))
            if verified:
                if verified != kimi_binding.context(home):
                    return _blocked(kimi_binding.VERIFY)
                # The first measured step may predate the follow-up quota read.
                # Save this check in the same revision as the dispatch.
                kimi_binding.confirm(profile, self.store.owner, verified, now())
            dispatched()
            if verified and verified != kimi_binding.context(home):
                return _blocked(kimi_binding.VERIFY)
            started = time.time()
            with client_process.child(self.binary, args, home, work, env, deadline, cancelled) as child:
                output = child.read(self.adapter, challenge if action == "login" else None)
                result = self.adapter.result(action, *output)
            if verified and verified != kimi_binding.context(home):
                result.update(status="unknown", scope="shared",
                              reason="发送过程中登录或配置发生变化。请核实原回执，勿重复提交。")
            if verified and action == "send" and result.get("status") == "completed" and result.get("session_id"):
                from agent_monitor.accounts import kimi_work
                kimi_work.sent(self.store, profile, home, work, started, result["session_id"])
            if action == "send" and result.get("status") != "completed":
                result.update(status="unknown", scope="shared")
            if action == "login" and result.get("status") == "completed" and not result.get("identity"):
                result["identity"] = self.discover(profile)
            return result

    def _recheck_quota(self, profile, home, expected, route, deadline, cancel, dispatched):
        # The first service has exited. Keep the original lease and deadline.
        if cancel.is_set() or time.monotonic() >= deadline or expected != kimi_binding.context(home):
            return _changed("quota")
        with tempfile.TemporaryDirectory(prefix="agent-monitor-client-") as directory:
            work = Path(directory).resolve()
            if (self.binary != self.client.executable() or self._binary_identity() != self._approved_binary
                    or not client_process.verified_version(self.binary, self.adapter, work, deadline, cancel, action="quota")
                    or self._binary_identity() != self._approved_binary or self.adapter.service_preflight(home)):
                return _changed("quota")
            env = client_process.environment(home, work, self.adapter.environment(
                home, managed=True, **self.options(profile)), route)
            route.check_before_start()
            if cancel.is_set() or time.monotonic() >= deadline:
                return _changed("quota")
            dispatched("identity_recheck")
            return self._service("quota", profile, home, work, env, deadline, cancel, None, expected=expected)

    def _service(self, action, p, home, work, env, deadline, cancel, challenge, *, expected=None):
        adapter = self.adapter
        # On the optional path cover service startup too. A later process
        # must see exactly the context that ended the first identity check.
        recheck = action == "quota" and getattr(self, "recheck_identity", False)
        initial = kimi_binding.observe(home) if recheck else None
        if expected and expected != kimi_binding.fingerprint(initial):
            return _changed(action)
        with client_process.child(self.binary, adapter.service_command(), home, work, env, deadline,
                                  cancel, listen=True) as server:
            address = server.service(adapter)

            def call(kind):
                result = server.local(adapter, address, kind, p["region"])
                if result.get("needs_login"):
                    # An explicit rejection invalidates earlier local evidence
                    # even if no file timestamp changed.
                    p.pop("verification", None)
                return result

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
            before = kimi_binding.fingerprint(initial) if recheck else kimi_binding.context(home)
            if expected and before != kimi_binding.context(home):
                return _changed(action)
            current = call("identity")
            if current["status"] != "completed":
                return current if action == "login" else _preflight_failure(current)
            if action == "login":
                if not before or before != kimi_binding.context(home):
                    return _changed(action)
                return dict(current, verified_context=before)
            who = policy.subject(current.get("identity"))
            if not who or who != policy.subject(p["identity"]):
                if who:
                    p.update(conflict=True, bound=False, automatic=False)
                    p.pop("enrollment", None)
                    p.pop("verification", None)
                return _blocked("当前身份与原账号不一致或无法确认，已停止操作。")
            after = kimi_binding.observe(home)
            if not before or before != kimi_binding.fingerprint(after):
                if (recheck and expected is None and p.get("bound") and not p.get("conflict")
                        and kimi_binding.auth_metadata_changed(initial, after)):
                    return {"status": "identity_recheck", "expected": kimi_binding.fingerprint(after)}
                return _changed(action)
            if action == "quota":
                result = call("quota")
                return dict(result, identity=current["identity"], verified_context=before)
            model = call("model")
            if model["status"] != "completed":
                return _preflight_failure(model)
            if not model.get("model") or (p["model"] and model["model"] != p["model"]):
                return _blocked("所选模型与官方登录账号的模型不匹配，请先核实。")
            if before != kimi_binding.context(home):
                return _blocked(kimi_binding.VERIFY)
            reading = call("quota")
            if reading["status"] != "completed":
                return _preflight_failure(reading)
            rows = policy.windows(reading.get("windows"))
            if (not rows or reading.get("allowed") is False
                    or not all(row["remaining"] is not None and row["remaining"] > 0 for row in rows)):
                return _blocked("未能核实可用额度，测试消息未派发。请单独刷新配额。", scope="none")
            return dict(model, verified_context=before)
