"""Two isolated Monitor roles, real dashboard, HTTP forwarding and durable batch receipts.

Only the device handshake, exit probes, read-only dashboard data and client provider
are synthetic. Never start provider binaries or contact non-loopback addresses.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import mimetypes
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from recovery_network_ui import loopback_only
from account_egress_ui import _PROTECTED, _REAL_HOME

_PROTECTED.extend((_REAL_HOME / p).resolve() for p in (".kimi-code", ".gemini", ".grok"))
sys.addaudithook(loopback_only)


def main():
    import requests
    from agent_monitor import http_server as server, client_registry
    from agent_monitor.accounts import agy_native, agy_terminal, client_accounts, client_policy, codex_accounts
    from agent_monitor.accounts import grok_metrics, grok_observe, grok_terminal, native_login
    from agent_monitor.accounts.client_store import Store
    from agent_monitor.network import client_network, account_egress, network_policy
    from tests.test_client_accounts import Fake

    parser = argparse.ArgumentParser()
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--vendor", type=Path, required=True)
    args = parser.parse_args()
    if args.artifacts.resolve() != Path.home().resolve() or Path.home().resolve() == _REAL_HOME:
        raise RuntimeError("Use scripts/accept_device_connection.mjs with its isolated HOME")
    role = threading.local()
    caller = lambda: "local" if getattr(role, "facade", False) else "hub"
    server.hub.local_machine = caller
    server.hub_reads.origin = lambda: hub_origin if caller() == "local" else None
    # Do not open an operator snapshot while observing synthetic accounts.
    from agent_monitor.snapshots import client_quota
    from contextlib import nullcontext
    snapshots = []
    server.COLLECTION.admission = lambda: nullcontext(SimpleNamespace(admitted=snapshots, config=SimpleNamespace()))
    codex_accounts.manager = codex_accounts.Manager(args.artifacts / "codex")
    server.QUOTA_VIEW.action_catalog = lambda: []

    def direct():
        session = requests.Session()
        session.trust_env = False
        return session

    network_policy.session = direct
    calls = {key: {aid: [] for aid in client_registry.CLIENTS} for key in ("local", "hub")}
    managers, profile_ids = {}, {}
    forwarded = Counter()
    lost = {"status": "unknown", "scope": "shared", "reason": "合成断线，原请求结果待核实。"}

    approvals = {key: threading.Event() for key in calls}

    interrupt_next = {}
    reauth = {key: threading.Event() for key in calls}

    def personal_plan(machine):
        at = datetime.now(timezone.utc).isoformat()
        return dict(source=grok_observe.SOURCE, observed_at=at,
                    observed_identity=dict(account_id=machine + "-grok-subject", workspace="team-A",
                                           email=machine+"@grok.invalid", source=grok_metrics.LOGIN, observed_at=at),
                    windows=[dict(label="每周套餐额度", remaining=58, unit="percent", reset_at="2099-01-01T00:00:00Z")])

    class NativeFixture(Fake):
        binary = Path("/fixture/grok")

        def shared_quota(self, profile):
            return (self.store.client.id == "agy" and agy_native.slot(profile)
                    or self.store.client.id == "grok" and grok_observe.slot(profile))

        def reader(self):
            if self.store.client.id == "agy":
                return agy_native
            return grok_observe

        def reread(self, p):
            return not self.shared_quota(p)

        def shared_read_current(self, profile):
            return self.reader().epoch(self.store) == profile.get("native_epoch")

        def selection(self, action, profiles):
            if action in ("login", "send") and self.shared_quota(profiles[0]):
                self.shared_login = native_login.target(self.store.client.id, profiles[0])
                return client_policy.digest([self.store.owner, self.store.client.id, self.shared_login, action])
            if action in ("auto", "quota") and self.shared_quota(profiles[0]):
                self.shared_epoch = agy_native.epoch(self.store)
                self.shared_login = agy_native.expected(self.store, profiles[0])
                return client_policy.digest([self.store.owner, self.shared_login, self.shared_epoch, action])
            return super().selection(action, profiles)

        def run(self, action, p, op, route, cancel, challenge, dispatched):
            if action in ("login", "send") and self.shared_quota(p):
                dispatched()
                self.calls.append((action, p["id"]))
                if action == "send":
                    return dict(status="completed", scope="none", session_id="fixture-" + op)
                gate = reauth[self.store.owner]
                gate.clear()
                challenge(dict(url="https://provider.invalid/login", code="SYNTHETIC"))
                if not gate.wait(25) or cancel.is_set():
                    return dict(status="unknown", scope="account")
                quota = personal_plan(self.store.owner) if self.store.client.id == "grok" else p["quota"]
                return dict(status="completed", native_quota=quota, native_epoch=self.reader().epoch(self.store))
            if action == "quota" and self.shared_quota(p):
                dispatched()
                self.calls.append((action, p["id"]))
                quota = agy_terminal.parse(json.dumps({"email": self.shared_login,
                    "quota": {"weekly": {"remaining_fraction": 0.43}}}), datetime.now(timezone.utc))
                return dict(agy_native.result(self.shared_login, quota, {self.shared_login}, True),
                            native_epoch=self.shared_epoch)
            if action == "quota" and self.store.client.id == "kimi" and self.store.owner in interrupt_next:
                boundary = interrupt_next.pop(self.store.owner)
                if boundary in ("during", "cancel"):
                    dispatched()
                    self.calls.append((action, p["name"]))
                if boundary == "cancel":
                    if not cancel.wait(40):
                        raise TimeoutError("fixture timed out waiting for cancellation")
                    return {"status": "cancelled", "scope": "none", "reason": "cancelled"}
                raise SystemExit()  # Exit only the test worker, leaving the owner index on disk.
            return super().run(action, p, op, route, cancel, challenge, dispatched)

        def unavailable(self, action, profile):
            if (self.shared_quota(profile) and action in ("login", "send")
                    and native_login.target(self.store.client.id, profile) and profile.get("name") == "Verified fixture"):
                return None
            if self.store.client.id == "grok" and profile["id"] == "native" and action == "launch":
                return None
            if self.store.client.id == "agy" and self.shared_quota(profile) and action in ("launch", "quota"):
                return None
            return super().unavailable(action, profile)

    def fake(store):
        def login(cancelled, challenge):
            challenge({"url": "https://auth.kimi.com/activate?user_code=FIXTURE", "code": "FIXTURE"})
            if not approvals[store.owner].wait(50) or cancelled.is_set():
                return {"status": "cancelled", "reason": "fixture ended"}
            return {"status": "completed", "identity": {"account_id": "verified-" + store.owner,
                    "service": "kimi-code", "email": "checked@example.test", "region": "mainland-cn"}}

        outcomes = {("send", "B"): lost, ("login", "D"): login}
        return NativeFixture(store, calls[store.owner][store.client.id], outcomes)

    from agent_monitor.accounts.account_metadata import snapshot
    from agent_monitor.accounts.account_restore import Restore, selections

    grok_terminal.supported = lambda binary: binary == NativeFixture.binary
    agy_native.supported = lambda binary: binary == NativeFixture.binary
    # The owner and the display must see the same synthetic file generation.
    # Never look for real credentials in a browser fixture.
    grok_observe.files = lambda home: "fixture"
    for machine in calls:
        target = args.artifacts / machine
        manager = client_accounts.Manager(target / "state/client-accounts", runtime=fake, spacing=0)
        managers[machine] = manager
        profile_ids[machine] = {}
        for aid, client in client_registry.CLIENTS.items():
            ids = []
            for name in "ABC":
                data = {"agent_id": aid, "name": name}
                if aid == "kimi":
                    data["region"] = "global"
                ids.append(manager.action("add", data, machine)["profile_id"])
            profile_ids[machine][aid] = ids
            with Store(manager.root, client, machine).edit() as state:
                for pid in ids:
                    p = state["profiles"][pid]
                    client_policy.bind(p, {"account_id": machine + "-" + p["name"], "region": p["region"]},
                                       state["profiles"])

        sample = {"email": machine + "@fixture.invalid", "quota": {
            "weekly": {"remaining_fraction": 0.26 if machine == "local" else 0.75,
                       "reset_time": "2099-01-01T00:00:00Z"},
            "balance": {"remaining_amount": 12, "reset_time": "2020-01-01T00:00:00Z"}}}
        store = Store(manager.root, client_registry.CLIENTS["agy"], machine)
        if not agy_terminal.save(store, agy_terminal.parse(json.dumps(sample), datetime.now(timezone.utc))):
            raise RuntimeError("Missing terminal fixture")
        native = Store(manager.root, client_registry.CLIENTS["grok"], machine)
        if not grok_terminal.save(native, dict(account_id=machine+"-grok-subject", workspace="team-A",
                email=machine+"@grok.invalid", source=grok_metrics.SOURCE,
                observed_at=datetime.now(timezone.utc).isoformat()), native.read()["revision"]):
            raise RuntimeError("Missing Grok observation")
        role.facade = machine == "local"
        expected = {"account_id": machine + "-previous", "region": "mainland-cn"}
        previous = dict(name="Lost", id="d"*32, identity=expected, region="mainland-cn",
                        restricted=False, observed_email=None, disabled=False)
        data = snapshot([dict(owner=machine, version=1, codex=[],
                              clients=dict(kimi=[previous], grok=None, agy=None))], datetime.now(timezone.utc))
        key, = selections(data)
        action = Restore(data, key, root=target)
        assert action.owner == machine
        action.apply(action.preview()[1])
        limits = client_quota.attach({}, manager.root)
        snapshots.append(SimpleNamespace(host=machine, meta={"rate_limits": limits,
            "published_at": datetime.now(timezone.utc).isoformat()}))
        role.facade = False

    class Owner:
        def __getattr__(self, name):
            return getattr(managers[caller()], name)

    client_accounts.manager = Owner()

    def observe(*, origins, **kwargs):
        return {"generation": 1, "strict_origins": True, "routes": dict.fromkeys(origins, "DIRECT")}

    def preview(route, *, origins):
        return {**route.observe(origins=origins), "checked_host": route.label, "targets": [
            {"host": host, "ip": "192.0.2.11", "country_code": "SG"} for host in account_egress.TARGETS]}

    account_egress.preview = preview
    routes = {key: client_network.hub.register("Fixture " + key) for key in calls}
    for route in routes.values():
        route.observe = observe

    class Handler(server.Handler):
        def handle(self):
            role.facade = self.server is facade
            super().handle()

        def log_message(self, *args):
            pass

        def note(self):
            for route in routes.values():
                route.last_seen = time.monotonic()
            if self.headers.get(server.hub_actions.HOP_HEADER) == "1":
                forwarded[self.command + " " + urlsplit(self.path).path] += 1

        def do_GET(self):
            self.note()
            path = urlsplit(self.path).path
            if path == "/fixture/stats":
                result = {k: {aid: Store(manager.root, client, k).read()["batches"]["send"]
                              for aid, client in client_registry.CLIENTS.items()} for k, manager in managers.items()}
                kimi = {key: Store(m.root, client_registry.CLIENTS["kimi"], key).read()["profiles"]
                        for key, m in managers.items()}
                agy = {key: Store(m.root, client_registry.CLIENTS["agy"], key).read()["profiles"]["native"]
                       for key, m in managers.items()}
                grok = {key: Store(m.root, client_registry.CLIENTS["grok"], key).read()["profiles"]["native"]
                        for key, m in managers.items()}
                return self._send_json({"batches": result, "calls": calls, "ids": profile_ids, "kimi": kimi, "grok": grok,
                                        "agy": agy, "forwarded": dict(forwarded)})
            if path in ("/fixture/hub", "/fixture/local"):
                route = routes[path.split("/")[-1]]
                return self._send_json({"id": route.id, "capability": route.browser, "label": route.label})
            if path.startswith("/web/vendor/"):
                target = (args.vendor / path.removeprefix("/web/vendor/")).resolve()
                if target.is_relative_to(args.vendor.resolve()) and target.is_file():
                    body = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mimetypes.guess_type(str(target))[0] or "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            if path == "/api/overview":
                return self._send_json({"rate_limits": {"claude": {"accounts": []}, "codex": {"accounts": []}},
                                        "today": {}, "week": {}, "range": {}, "daily_cost_30d": [],
                                        "top_projects_week": [], "model_mix_month": [], "sync": {"terminal": True}})
            if path == "/api/local-network":
                return self._send_json({})
            if path.startswith("/api/") and not path.startswith(("/api/runtime-context", "/api/timezone",
                    "/api/client-accounts", "/api/local-client-accounts", "/api/codex-accounts")):
                return self._send_json({})
            super().do_GET()

        def do_POST(self):
            self.note()
            if self.path in ("/fixture/registered/local", "/fixture/registered/hub"):
                machine = self.path.split("/")[-1]
                for aid in ("grok", "agy"):
                    store = Store(managers[machine].root, client_registry.CLIENTS[aid], machine)
                    with store.edit() as state:
                        p = state["profiles"]["native"]
                        p.update(name="Verified fixture")
                        if aid == "grok":
                            p.update(native_plan=personal_plan(machine), native_epoch=grok_observe.epoch(store))
                return self._send_json({"accepted": True})
            if self.path in ("/fixture/reauth/local", "/fixture/reauth/hub"):
                reauth[self.path.split("/")[-1]].set()
                return self._send_json({"accepted": True})
            if self.path in ("/fixture/interrupt/local/before", "/fixture/interrupt/hub/during",
                             "/fixture/interrupt/local/cancel", "/fixture/interrupt/hub/cancel"):
                _, _, _, machine, boundary = self.path.split("/")
                interrupt_next[machine] = boundary
                return self._send_json({"accepted": True})
            if self.path in ("/fixture/reading/hub", "/fixture/reading/local"):
                machine = self.path.split("/")[-1]
                store = Store(managers[machine].root, client_registry.CLIENTS["agy"], machine)
                value = agy_terminal.read(store)
                value["windows"][0]["remaining"] = 52
                value["observed_at"] = datetime.now(timezone.utc).isoformat()
                return self._send_json({"accepted": agy_terminal.save(store, value)})
            if self.path in ("/fixture/complete/hub", "/fixture/complete/local"):
                approvals[self.path.split("/")[-1]].set()
                return self._send_json({"accepted": True})
            if self.path == "/fixture/stop":
                self._send_json({"stopping": True})
                threading.Thread(target=hub.shutdown, daemon=True).start()
                return
            if self.path.startswith(("/api/client-accounts/", "/api/local-client-accounts/",
                                     "/api/codex-accounts/network-status")):
                return super().do_POST()
            self.send_error(405)

    hub = server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    hub_origin = f"http://127.0.0.1:{hub.server_port}"
    facade = server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    origin = f"http://127.0.0.1:{facade.server_port}"
    routes["local"].account_owner_origin = origin
    threading.Thread(target=facade.serve_forever, daemon=True).start()
    timer = threading.Timer(300, hub.shutdown)
    timer.daemon = True
    timer.start()
    print(json.dumps({"url": origin, "hub_origin": hub_origin}), flush=True)
    try:
        hub.serve_forever()
    finally:
        timer.cancel()
        facade.shutdown()
        for http in (hub, facade):
            http.server_close()
        for owner in managers.values():
            owner.close()
        for route in routes.values():
            route.close()


if __name__ == "__main__":
    main()
