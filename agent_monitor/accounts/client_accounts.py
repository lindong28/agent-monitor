"""Owner-side account actions for native clients. Web and scheduled reads share receipts."""

from contextlib import ExitStack
from datetime import datetime, timezone
import copy
import hmac
import logging
import re
import secrets
import threading

from agent_monitor import client_registry as registry
from agent_monitor.accounts import agy_native, agy_terminal, client_policy as policy, client_receipts
from agent_monitor.accounts import grok_observe, grok_terminal
from agent_monitor.accounts.client_runtime import AutomaticRoute, Runtime
from agent_monitor.accounts.client_store import Store, new_profile, operation, record_item
from agent_monitor.accounts.codex_accounts import ActionError, START_INTERVAL_SECONDS, now
from agent_monitor.network import account_egress, automatic_egress, client_network

logger = logging.getLogger(__name__)


def _find(state, pid):
    if not isinstance(pid, str) or pid not in state["profiles"]:
        raise ActionError("账号记录已变化，请先更新。", 409)
    return state["profiles"][pid]


def _name(state, value, exclude=None):
    if not policy.printable(value, 64) or value.strip() != value:
        raise ActionError("请为账号填写 1 到 64 个可见字符的名称。")
    if any(p["id"] != exclude and p["name"].casefold() == value.casefold()
           for p in state["profiles"].values()):
        raise ActionError("这个名称已登记，请更新原账号。", 409)
    return value


def _selection_restrictions(store, state, p, runtime):
    """Use one eligibility check for cards, partial continuation and approval.

    The observed lock can change. Never replace the exclusive launch lease
    with this check, or use it within an operation that owns that lease.
    """
    reasons = policy.restrictions(state, p, runtime)
    notice = None
    if (p["managed"] and p["bound"] and not state.get("active") and not p["disabled"]
            and not state.get("pause") and not p.get("hold") and store.in_use(p["id"])):
        notice = ("账号使用中，退出后按自动查询周期补查。" if p["automatic"]
                  and "auto" not in reasons else "账号使用中，退出后可更新额度。")
        for action in ("login", "send", "quota"):
            reasons.setdefault(action, notice)
    return reasons, notice


def _batch_view(store, state, action, reasons):
    batch = state["batches"].get(action)
    if not batch:
        return None
    result = copy.deepcopy(batch)
    details = client_receipts.restrictions(store, state, (i["operation"] for i in batch["items"]))
    if details:
        result["restriction_receipts"] = details
    if batch["remaining"] and not state.get("active"):
        result["close_token"] = policy.digest(batch)
    result["eligible"] = [pid for pid in batch["remaining"] if pid in reasons and action not in reasons[pid]]
    return result


def _model(value):
    if isinstance(value, str) and (not value or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:._/-]{0,95}", value)):
        return value
    raise ActionError("模型名称无效。")


def _enrollment(runtime, profile, recheck):
    selection = runtime.selection("auto", [profile])
    return policy.digest([selection, "kimi-auto-identity-recheck"]) if recheck else selection


def _quota_age(profile, shared, now):
    last = profile["last"]
    times = [last.get("quota", {}).get("updated_at")]
    login = last.get("login", {})
    # The native reauthentication flow includes a fresh allowance check.
    # It consumes the same minimum interval as a standalone read.
    if shared and login.get("status") == "completed" and login.get("identity"):
        times.append(login.get("updated_at"))
    return min(((now - datetime.fromisoformat(t)).total_seconds() for t in times if t), default=float("inf"))


class Manager:
    def __init__(self, root=None, *, runtime=Runtime, spacing=START_INTERVAL_SECONDS):
        self._root, self.runtime, self.spacing = root, runtime, spacing
        self._guard = threading.Lock()
        self._jobs = {}

    @property
    def root(self):
        return self._root or registry.root_path()

    def _view_provider(self, client, owner, receipts, *, observed=False):
        store = Store(self.root, client, owner)
        runtime = self.runtime(store)
        state = store.snapshot(observed=observed)
        rows, reasons = [], {}
        for p in state["profiles"].values():
            row = copy.deepcopy(p)
            row.pop("rename_fingerprints", None)
            details = client_receipts.restrictions(store, state, row["last"].values())
            if details:
                row["restriction_receipts"] = details
            if not (receipts or observed) and not p["managed"]:
                current = runtime.discover(p)
                if current:
                    try:
                        policy.bind(row, current, state["profiles"])
                    except ActionError:
                        row["conflict"] = True
            if p["managed"] and p.get("bound") and not p["conflict"] and not p["disabled"]:
                row["launch"] = "agent-monitor client " + client.id + " " + p["id"]
            elif not p["managed"]:
                row["launch"] = client.id
            unavailable, notice = _selection_restrictions(store, state, row, runtime)
            reasons[p["id"]] = row["unavailable"] = unavailable
            if notice:
                row["quota_notice"] = notice
            row.pop("native_epoch", None)
            row.pop("native_plan", None)
            row.pop("restored_grok", None)
            row.pop("native_reconnect_after", None)
            row.pop("verification", None)
            if "launch" in row["unavailable"]:
                row.pop("launch", None)
            if not row["bound"]:
                if p.get("restore_source"):
                    expected = policy.identity(p.get("identity")) or {}
                    row["expected_identity"] = expected.get("email") or expected.get("account_id") or p.get("restored_email")
                    if client.id == "grok" and p["id"] == "native" and "restored_grok" in p:
                        try:
                            who = grok_observe.registered_identity(p)
                        except ValueError:
                            row["quota_notice"] = grok_observe.MISMATCH
                        else:
                            row["expected_identity"] = " · ".join(who[k] for k in ("email", "account_id", "workspace"))
                row["identity"] = None
                if client.id == "agy" and p["id"] == "native" and not row["conflict"]:
                    facts, notice = agy_native.facts(store, p)
                    row.update(facts)
                    if notice:
                        row["quota_notice"] = notice
                        if row["quota"]:
                            row["quota_historical"] = True
                    if row.get("launch") and not state.get("active") and not p.get("identity"):
                        row["observe_launch"] = agy_terminal.COMMAND
                if client.id == "grok" and p["id"] == "native" and not row["conflict"] and not p["identity"]:
                    facts, notice = grok_observe.facts(store, p)
                    row.update(facts)
                    # A stale allowance needs a fresh login check. Only a
                    # failure of observation itself should close that route.
                    row["can_observe"] = bool(grok_terminal.eligible(state)
                                              and "observe" not in row["unavailable"])
                    if notice:
                        row["quota_notice"] = notice
                    if (row.get("launch") and grok_terminal.eligible(state)
                          and grok_terminal.supported(getattr(runtime, "binary", None))):
                        row["observe_launch"] = grok_terminal.COMMAND
            if client.id in ("grok", "agy") and p["id"] == "native" and not p["managed"]:
                from agent_monitor.accounts import native_login, native_work
                if row.get("observe_launch"):
                    row["work_ready"] = bool(
                        (client.id != "agy" or agy_native.supported(getattr(runtime, "binary", None)))
                        and not state.get("pause") and not p.get("hold") and not p.get("disabled")
                        and native_work.begin(store, state))
                expected = native_login.target(client.id, p)
                if expected:
                    row["login_target"] = (dict(account_id=expected[0], workspace=expected[1], email=expected[2])
                                           if client.id == "grok" else dict(account_id=expected, email=expected))
            # Track the slot itself. Saving a sibling also changes the directory revision.
            # Names and missing credentials never identify a placeholder.
            if (row.get("unregistered") is True and row["id"] == "native" and row["name"] == "原生默认"
                    and not any(row.get(key) for key in ("bound", "identity", "conflict", "last", "hold",
                                                       "quota", "quota_notice", "disabled", "expected_identity",
                                                       "observed_identity"))
                    and (state["pause"] or {}).get("profile_id") != row["id"]):
                row["setup_only"] = True
            rows.append(row)
        return {"id": client.id, "label": client.label, "installed": runtime.installed,
                "registration_notice": getattr(getattr(runtime, "adapter", None), "REGISTRATION_NOTICE", None),
                "accounts": rows, "batches": {a: _batch_view(store, state, a, reasons) for a in ("send", "quota")},
                "pause": state["pause"], "busy": bool(state.get("active"))}

    def view(self, owner, *, receipts=False, observed=False):
        providers = []
        for client in registry.CLIENTS.values():
            try:
                providers.append(self._view_provider(client, owner, receipts, observed=observed))
            except (ActionError, OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                if observed:
                    raise
                logger.warning("Profile inventory unavailable: agent=%s type=%s", client.id, type(exc).__name__)
                providers.append({"id": client.id, "label": client.label, "installed": False, "busy": False,
                                  "accounts": [], "batches": {}, "pause": None,
                                  "notice": "原机账号记录暂不可用，先核对来源和身份，不要重复登记。"})
        return {"management_machine": owner, "providers": providers, "observed": []}

    def action(self, endpoint, data, owner, *, local_origin=None):
        if endpoint == "challenge":
            return self._challenge(data)
        if endpoint == "network-status" and local_origin:
            route = client_network.hub.local_browser_route(data.get("connection"), local_origin)
            return {"connected": True, "label": route.label}
        aid = data.get("agent_id")
        if not isinstance(aid, str) or aid not in registry.CLIENTS:
            raise ActionError("请选择已支持的客户端。")
        store = Store(self.root, registry.CLIENTS[aid], owner)
        if endpoint == "batch-history":
            return {"batch": store.past_batch(data.get("batch_id"))}
        if endpoint == "cancel":
            with self._guard:
                job = self._jobs.get(aid)
                if (not job or not registry.valid_id(data.get("operation_id"))
                        or data["operation_id"] not in job["ids"]):
                    raise ActionError("操作已变化，请先更新原账号记录。", 409)
                job["cancel"].set()
            return {}
        if endpoint in ("egress-preview", "start"):
            return self._admit(store, endpoint, data, local_origin)
        with store.edit() as state:
            pid = data.get("profile_id")
            if endpoint == "add":
                name = _name(state, data.get("name"))
                model = _model(data.get("model", ""))
                region = data.get("region")
                if region not in (("mainland-cn", "global") if aid == "kimi" else (None,)):
                    raise ActionError("请选择对应的账号地区。")
                pid = secrets.token_hex(16)
                state["profiles"][pid] = new_profile(pid, name, model, region)
                return {"profile_id": pid}
            if endpoint == "set-name":
                p = _find(state, pid)
                if state.get("active") or p["name"] != data.get("expected"):
                    raise ActionError("账号状态或名称已变化，请更新后再修改。", 409)
                name = _name(state, data.get("name"), pid)
                with store.profile_lock(pid):
                    if (name != p["name"] and p["managed"] and p["bound"]
                            and not p["conflict"] and policy.identity(p.get("identity"))):
                        scope = registry.rename_scope(aid, p)
                        previous = registry.label_fingerprint(scope, p["name"])
                        target = registry.label_fingerprint(scope, name)
                        history = dict.fromkeys((*registry.previous_labels(p, scope), previous))
                        history.pop(target, None)
                        p["rename_fingerprints"] = [*history, target]
                    elif name != p["name"]:
                        p.pop("rename_fingerprints", None)
                    p.pop("unregistered", None)
                    p["name"] = name
            elif endpoint == "set-model":
                p = _find(state, pid)
                if not p["managed"] or data.get("expected") != p["model"]:
                    raise ActionError("原测试模型已变化，请先更新账号。", 409)
                p["model"] = _model(data.get("model"))
            elif endpoint == "close-batch":
                action = data.get("action")
                batch = state["batches"].get(action) if action in ("quota", "send") else None
                if (not batch or not batch["remaining"] or data.get("batch_id") != batch["id"]
                        or data.get("expected") != policy.digest(batch)):
                    raise ActionError("原批次已变化，请先核对最新回执。", 409)
                # End the pending work without replacing any per-account outcome.
                stamp = now()
                batch.update(closed_at=stamp, updated_at=stamp, remaining=[])
            elif endpoint == "release":
                obj = state if pid is None else _find(state, pid)
                key = "pause" if pid is None else "hold"
                if not obj[key] or obj[key]["id"] != data.get("pause_id"):
                    raise ActionError("暂停事件已变化，请重新核对限制。", 409)
                client_receipts.link_legacy_release(state, obj[key])
                store.archive(dict(obj[key], released_at=now(), agent_id=aid, owner=store.owner))
                obj[key] = None
            elif endpoint in ("set-disabled", "automatic-off"):
                p = _find(state, pid)
                if endpoint == "set-disabled":
                    if type(data.get("disabled")) is not bool:
                        raise ActionError("请明确选择启用或停用。")
                    p["disabled"] = data["disabled"]
                if endpoint == "automatic-off" or p["disabled"]:
                    if (p.get("quota") or p.get("native_plan")) and (p["automatic"] or p["disabled"]):
                        p["quota_historical"] = True
                    p.update(automatic=False)
                    p.pop("enrollment", None)
                    p.pop("automatic_recheck", None)
                    p.pop("automatic_notice", None)
            else:
                raise ActionError("不支持该操作。", 404)
        return {}

    def _selection(self, store, state, data, runtime):
        action, ids, batch = data.get("action"), data.get("profile_ids"), data.get("batch", False)
        resume = data.get("resume_id")
        if (action not in ("login", "send", "quota", "auto", "observe") or type(batch) is not bool
                or not isinstance(ids, list) or not 1 <= len(ids) <= 200
                or not all(isinstance(k, str) for k in ids) or len(ids) != len(set(ids))
                or (not batch and len(ids) != 1) or (batch and action not in ("send", "quota"))
                or (resume is not None and (not batch or not registry.valid_id(resume)))):
            raise ActionError("账号选择或操作类型无效。")
        if state.get("active"):
            raise ActionError("当前客户端还有操作在执行，先查看进度。", 409)
        if action == "observe" and (store.client.id != "grok" or ids != ["native"]
                                    or not grok_terminal.eligible(state)):
            raise ActionError("仅支持在原机读取当前 Grok 账号。", 409)
        old = state["batches"].get(action)
        if resume:
            if not old or old["id"] != resume:
                raise ActionError("原批次已变化，请更新后再继续。", 409)
            allowed = [k for k in old["remaining"] if action not in _selection_restrictions(
                store, state, _find(state, k), runtime)[0]]
            if ids != allowed:
                raise ActionError("只能按原顺序继续当前可操作且确定未发的账号，请先更新。", 409)
        elif old and old["remaining"] and (batch or (action == "send" and ids[0] in old["remaining"])):
            raise ActionError("原批次仍有未完成成员，请先从原批次继续或结束余下操作。", 409)
        profiles = [_find(state, pid) for pid in ids]
        reader = {"agy": agy_native, "grok": grok_observe}.get(store.client.id)
        shared = bool(reader and action in ("quota", "auto") and any(reader.slot(p) for p in profiles))
        if data.get("allow_shared_read", False) is not shared or (shared and len(ids) != 1):
            raise ActionError("请单独确认本次共享登录查询范围。")
        reauth = bool(reader and action == "login" and reader.slot(profiles[0]))
        if data.get("allow_shared_login", False) is not reauth:
            raise ActionError("请在原账号行确认重新登录及核实额度。")
        native_send = bool(reader and action == "send" and any(reader.slot(p) for p in profiles))
        if (data.get("allow_shared_send", False) is not native_send
                or (native_send and (batch or len(ids) != 1))):
            raise ActionError("请在原账号行单独确认试发。")
        recheck = data.get("recheck_identity", False)
        if type(recheck) is not bool or (recheck and (
                action not in ("quota", "auto") or batch or store.client.id != "kimi"
                or not profiles[0]["managed"] or not profiles[0].get("bound"))):
            raise ActionError("仅单独刷新或启用已核实的受管 Kimi 账号自动查询时可选择再次核实身份。")
        runtime.recheck_identity = recheck
        origins = []
        for p in profiles:
            if not p["managed"] and action != "observe":
                current = runtime.discover(p)
                if current:
                    policy.bind(p, current, state["profiles"])
            problem = _selection_restrictions(store, state, p, runtime)[0].get(action)
            if problem:
                raise ActionError(problem, 409)
            origins.extend(runtime.origins(action, p))
        origins = client_network.validated_origins(tuple(dict.fromkeys(origins)))
        binding = policy.digest([store.owner, store.client.id, state["revision"], action, batch, resume,
                                 origins, [(p["id"], p["identity"], p["model"], p["region"]) for p in profiles],
                                 runtime.selection(action, profiles)])
        if recheck:
            binding = policy.digest([binding, "allow-one-identity-recheck"])
        return profiles, origins, binding

    def _admit(self, store, endpoint, data, local_origin):
        runtime = self.runtime(store)
        route = (client_network.hub.local_browser_route(data.get("connection"), local_origin)
                 if local_origin else client_network.hub.browser_route(data.get("connection")))
        action = data.get("action")
        if endpoint == "egress-preview":
            state = store.snapshot()
            profiles, origins, binding = self._selection(store, state, data, runtime)
            preview = account_egress.preview(route, origins=origins)
            token = route.issue([binding], state["revision"], "client-" + action, preview=preview)
            return {**preview, "confirmation": token, "origins": list(origins), "management_machine": store.owner,
                    "profile_names": [p["name"] for p in profiles], "approval_action": action,
                    **({"shared_login": runtime.shared_login} if getattr(runtime, "shared_login", None) else {}),
                    **({"recheck_identity": True} if runtime.recheck_identity else {})}
        lease = ExitStack()
        try:
            lease.enter_context(store.acquire())
            state = store.recover()
            profiles, origins, binding = self._selection(store, state, data, runtime)
            confirmed = route.consume(data.get("confirmation"), [binding], state["revision"], "client-" + action)
            confirmed.check_before_start()
            if action == "auto":
                p = profiles[0]
                confirmed_epoch = getattr(runtime, "shared_epoch", None)
                enrollment = _enrollment(runtime, p, runtime.recheck_identity)
                reader = {"agy": agy_native, "grok": grok_observe}.get(store.client.id)
                if reader and reader.slot(p) and (
                        not confirmed_epoch or confirmed_epoch != runtime.shared_epoch
                        or not runtime.shared_login or not reader.current(store, p)):
                    raise ActionError(reader.MISMATCH, 409)
                if p.get("automatic_notice") and p.get("quota") and "quota_historical" not in p:
                    p["quota_historical"] = True
                p.pop("automatic_notice", None)
                p.update(automatic=True, enrollment=enrollment)
                if runtime.recheck_identity:
                    p["automatic_recheck"] = True
                else:
                    p.pop("automatic_recheck", None)
                store.save(state)
                return {}
            for p in profiles:
                lease.enter_context(store.profile_lock(p["id"]))
                store.create_home(p)
            items = store.queue(state, action, profiles, batch=data.get("batch"), resume=data.get("resume_id"),
                                connection=confirmed.label)
            return self._spawn(lease, store, state, runtime, items, confirmed)
        finally:
            lease.close()

    def _spawn(self, lease, store, state, runtime, items, route):
        aid = store.client.id
        job = {"cancel": threading.Event(), "ids": {i["operation"]["id"] for i in items},
               "token": None, "challenge": None}
        result = {"operation_id": items[0]["operation"]["id"]}
        if state["active"]["action"] == "login":
            job["token"] = result["challenge_token"] = secrets.token_urlsafe(32)
        held = lease.pop_all()
        try:
            thread = threading.Thread(target=self._execute, name="client-" + aid, daemon=True,
                                      args=(job, held, store, state, runtime, items, route))
            job["thread"] = thread
            with self._guard:
                self._jobs[aid] = job
                thread.start()
        except BaseException:
            held.close()
            with self._guard:
                if self._jobs.get(aid) is job:
                    del self._jobs[aid]
            raise
        return result

    def _challenge(self, data):
        token = data.get("challenge_token")
        with self._guard:
            for job in self._jobs.values():
                if (job.get("token") and isinstance(token, str) and token.isascii()
                        and hmac.compare_digest(job["token"], token)
                        and registry.valid_id(data.get("operation_id")) and data["operation_id"] in job["ids"]
                        and not job["cancel"].is_set()):
                    return ({"pending": True, "challenge": job["challenge"]} if job["challenge"]
                            else {"pending": True})
        return {"pending": False}

    def _execute(self, job, lease, store, state, runtime, items, route):
        aid = store.client.id
        try:
            self._run(job, store, state, runtime, items, route)
        except Exception as exc:
            # Leave the durable phase in place. Recovery under the next
            # exclusive lease distinguishes possible dispatch from pending work.
            logger.error("Client receipt interrupted: agent=%s type=%s", aid, type(exc).__name__)
        finally:
            with self._guard:
                if self._jobs.get(aid) is job:
                    del self._jobs[aid]
            lease.close()

    def _run(self, job, store, state, runtime, items, route):
        def challenge(value):
            with self._guard:
                job["challenge"] = value

        stop = None
        for index, item in enumerate(items):
            op, pid = item["operation"], item["profile_id"]
            p = state["profiles"][pid]
            if not stop and index and self.spacing:
                job["cancel"].wait(self.spacing)
            if job["cancel"].is_set():
                stop = "已停止剩余操作，未派发。"
            if stop:
                op.update(status="not_sent", reason=stop, updated_at=now())
            else:
                outcome = self._perform(store, state, runtime, p, op, route, job, challenge)
                if outcome == "shared" or op["status"] in {"unknown", "cancelled"}:
                    stop = "前一个账号的操作需要核实，本次未派发。"
            record_item(state, pid, op)
            store.save(state)
        state["active"] = None
        store.save(state)

    def _perform(self, store, state, runtime, p, op, route, job, challenge):
        cancelled = job["cancel"]

        def dispatched(phase="dispatch"):
            if cancelled.is_set():
                raise InterruptedError()
            if (op["action"] == "login" and p["id"] == "native"
                    and store.client.id in ("agy", "grok") and runtime.shared_quota(p)):
                runtime.reader().revoke(p, "已发起原机登录，需要时请核对账号并重新启用自动查询。")
                p["native_reconnect_after"] = now()
            if phase == "identity_recheck":
                op["identity_recheck"] = True
                phase = "dispatch"
            op.update(status="running", phase=phase, updated_at=now())
            record_item(state, p["id"], op)
            store.save(state)

        try:
            problem = policy.restrictions(state, p, runtime).get(op["action"])
            if problem:
                result = {"status": "not_sent", "reason": problem, "scope": "account"}
            else:
                route.check_before_start()
                result = runtime.run(op["action"], p, op["id"], route, cancelled, challenge, dispatched)
        except automatic_egress.Skipped as exc:
            logger.warning("Automatic quota check interrupted: agent=%s stage=%s reason=%s guard=%s change=%s",
                           store.client.id, op["status"], exc.details["reason"], exc.details.get("guard_reason"),
                           exc.details.get("network_change"))
            if (store.client.id in ("agy", "grok") and p["id"] == "native" and op["action"] == "quota"
                    and op.get("automatic") and op["status"] == "running"):
                result = {"status": "failed", "scope": "none",
                          "reason": exc.interrupted_reason() + "查询是否到达服务未知。保留历史值，下个周期核实后另查。"}
            elif op["status"] == "running":
                result = {"status": "unknown", "scope": "shared",
                          "reason": exc.interrupted_reason() + "未采用本次结果。请在原机核对。"}
            else:
                result = {"status": "not_sent", "scope": "none",
                          "reason": "自动读取未能核实原机出口，已跳过。下个周期按原授权重新检查。"}
        except Exception as exc:
            sent = op["status"] == "running" and op.get("phase") == "dispatch"
            op["failure_type"] = type(exc).__name__
            if (isinstance(exc, TimeoutError) and store.client.id == "kimi" and op.get("automatic")
                    and op["action"] == "quota" and op["status"] == "pending" and not op.get("phase")):
                # No official service started. Wait the usual interval, as for
                # an unavailable route. Never release an existing restriction.
                result = {"status": "not_sent", "scope": "none",
                          "reason": "启动前检查超时，未提交本次查询。下个周期重新核实。"}
            else:
                result = {"status": "unknown" if sent else "not_sent", "scope": "shared",
                          "reason": ("原机操作中断，结果待核实。请勿重复提交。" if sent else
                                     "派发前未能完成身份、权限或网络核验，未提交本次操作。")}
        if store.client.id == "grok" and p["id"] == "native" and op["action"] in ("observe", "quota"):
            result = grok_observe.commit_check(store, p, runtime, op["action"], result)
        if (op["action"] == "login" and p["id"] == "native" and store.client.id in ("grok", "agy")
                and result.get("status") == "completed" and runtime.shared_quota(p)):
            if (not result.get("native_epoch") or result["native_epoch"] != runtime.reader().epoch(store)
                    or cancelled.is_set()):
                result = dict(status="unknown", scope="account", revoke=True, reconnect=True,
                              reason="登录期间原机状态变化，请先核对原账号。")
        if op["action"] == "observe":
            # The operation lease excludes competing updates. A reading may
            # replace the last observation only, never bind a login or a quota.
            saved = False
            if (not cancelled.is_set() and result.get("status") == "completed"
                    and p["id"] == "native" and grok_terminal.eligible(dict(state, active=None))):
                try:
                    saved = grok_terminal.save_current(store, result.get("observation"))
                except (ActionError, OSError, ValueError):
                    pass
            if result.get("revoke"):
                grok_observe.revoke(p, grok_observe.MISMATCH)
                grok_observe.require_new_observation(p)
            elif saved:
                result = dict(status="completed", scope="none", reason="已读取本次 Grok 账号。")
            elif cancelled.is_set():
                result = dict(status="cancelled", scope="none", reason="已取消读取 Grok 账号。")
            else:
                result = dict(status="failed", scope="none", reason="未更新 Grok 账号，请在原机检查登录和连接。")
        scope = policy.finish(state, p, op, result, store.client.label)
        if op["action"] == "send" and op["status"] == "completed":
            # Settle the individual receipt independently of publishing the
            # batch index and any later quota request. This never replays a send.
            op["agent_id"] = store.client.id
            store.archive(op)
        if op["action"] == "send" and op["status"] == "completed" and runtime.reread(p):
            # Persist the send before even starting the separate quota operation.
            op["followup"] = client_receipts.QUOTA_NOT_STARTED
            record_item(state, p["id"], op)
            store.save(state)
            if cancelled.is_set():
                return scope
            query = operation("quota")
            query.update(profile_id=p["id"], follows=op["id"], owner=store.owner, identity=p["identity"])
            state["active"]["items"].append({"profile_id": p["id"], "operation": query})
            old = p["last"].get("quota")
            if old and old["status"] not in {"completed", "pending"}:
                store.archive(old)
            # The account row cancels the visible read by its own ID. Never
            # let a stale click on that read stop a later member of this job.
            with self._guard:
                job["ids"].add(query["id"])
            try:
                scope = self._perform(store, state, runtime, p, query, route, job, challenge)
            finally:
                with self._guard:
                    job["ids"].discard(query["id"])
            record_item(state, p["id"], query)
        return scope

    def scheduled(self, owner, interval, *, route_factory=AutomaticRoute):
        """One scheduled collection, never a Web read, login, continuation or send.

        Prefer the least recently attempted eligible account. One time-limited
        client operation per collection keeps a large enrollment from occupying
        the entire existing collector. Ineligible/busy members do not consume it.
        """
        for client in registry.CLIENTS.values():
            store = Store(self.root, client, owner)
            try:
                if not (store.folder / "accounts.json").is_file():
                    continue
                if not any(p.get("automatic") for p in store.read()["profiles"].values()):
                    continue
                with store.acquire():
                    state = store.recover()
                    runtime = self.runtime(store)
                    due = []
                    for p in state["profiles"].values():
                        reader = {"agy": agy_native, "grok": grok_observe}.get(client.id)
                        shared = reader is not None and p["id"] == "native"
                        if not p["automatic"] or not (shared or (p["managed"] and p["bound"])):
                            continue
                        if shared and (not runtime.installed or not reader.slot(p)
                                       or not reader.current(store, p)
                                       or not reader.expected(store, p)
                                       or not reader.complete_profile(p)):
                            reader.revoke(p, reader.VERIFY)
                            store.save(state)
                            continue
                        if not shared and policy.restrictions(state, p, runtime).get("auto"):
                            continue
                        recheck = client.id == "kimi" and p.get("automatic_recheck") is True
                        if _enrollment(runtime, p, recheck) != p.get("enrollment"):
                            if p.get("quota") or p.get("native_plan"):
                                p["quota_historical"] = True
                            p.update(automatic=False)
                            p.pop("enrollment", None)
                            p.pop("automatic_recheck", None)
                            p["automatic_notice"] = "原授权的客户端、身份或出口关系已变化，请重新确认。"
                            store.save(state)
                            continue
                        if shared and policy.restrictions(state, p, runtime).get("quota"):
                            continue
                        age = _quota_age(p, shared, datetime.now(timezone.utc))
                        if age >= (max(interval, reader.MIN_INTERVAL) if shared else interval):
                            due.append((-age, p["id"], p))
                    for _, pid, p in sorted(due):
                        try:
                            handle = store.profile_lock(pid)
                        except ActionError:
                            continue
                        with handle:
                            if not runtime.home(p).is_dir():
                                continue
                            runtime.recheck_identity = client.id == "kimi" and p.get("automatic_recheck") is True
                            route = route_factory(runtime, p)
                            items = store.queue(state, "quota", [p], batch=False, resume=None,
                                                automatic=True, connection=route.label)
                            self._run({"cancel": threading.Event()}, store, state, runtime, items, route)
                            break
            except (OSError, ActionError, TypeError, KeyError, ValueError, RuntimeError) as exc:
                logger.warning("Scheduled quota skipped: agent=%s type=%s", client.id, type(exc).__name__)

    def close(self):
        with self._guard:
            jobs = list(self._jobs.values())
            for job in jobs:
                job["cancel"].set()
        for job in jobs:
            job["thread"].join(timeout=5)


manager = Manager()


def refresh_scheduled(root):
    # Don't open client homes or even resolve executables on installations
    # without managed profiles. The owning machine's existing scheduler calls us.
    base = root / "state/client-accounts"
    if not base.is_dir():
        return
    from agent_monitor import hub_config
    Manager(base).scheduled(hub_config.local_machine() or "self", hub_config.quota_interval())
