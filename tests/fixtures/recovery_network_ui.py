"""Isolated recovery consumer fixture. Provider/anonymous probes and pairing are synthetic.

Real Handler, account Manager, recovery service, quota persistence and Web modules
are used. Source guard rejects operator stores; no external socket is permitted.
"""
import base64
import contextlib
import json
import os
from pathlib import Path
from dataclasses import asdict
import socket
import subprocess
import sys
import threading
import time
import requests
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "tests"))
# Reuse the provider-root guard (including its positive control).
from account_egress_ui import source_guard


def loopback_only(event, args):
    if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] not in ("127.0.0.1", "::1"):
        raise RuntimeError("fixture forbids non-loopback connections")


PAIRING = """<script>
window.fixtureErrors=[];
window.addEventListener("error",event=>window.fixtureErrors.push(event.message));
window.addEventListener("unhandledrejection",event=>window.fixtureErrors.push(event.reason?.message));
window.open=url=>{const frame=document.createElement("iframe");frame.hidden=true;document.body.append(frame);
const popup=frame.contentWindow;fetch("/fixture/connection").then(r=>r.json()).then(connection=>window.dispatchEvent(new MessageEvent("message",{
origin:"http://127.0.0.1:39002",source:popup,data:{type:"agent-monitor-network",nonce:new URL(url).searchParams.get("nonce"),connection}})));return popup;};
</script>"""


def main():
    root = Path(sys.argv[1]).resolve()
    root.mkdir(parents=True, exist_ok=False)
    os.environ["HOME"] = str(root / "home")
    os.environ["CODEX_HOME"] = str(root / "home/codex")
    from agent_monitor import http_server as server
    from agent_monitor.accounts import codex_accounts as ca, account_holds
    from agent_monitor.network import client_network, account_egress, network_policy
    from agent_monitor.quota import codex_quota, quota_refresh, quota_sync
    from agent_monitor.contracts.usage import RateLimits
    from parsers.accounts import Account
    from parsers.codex_profiles import SessionLinks
    import test_codex_accounts

    sys.addaudithook(loopback_only)
    manager = ca.Manager(root / "state/codex-accounts")
    quota = quota_sync.Manager(root / "state/machine_quota.json")
    machine = SimpleNamespace(name="credential-host", ssh_host="self", is_self=True)
    route = client_network.hub.register("original-device")
    replacement = client_network.hub.register("selected-device")
    counts = {"provider_reads": 0, "route_checks": 0, "probes": [], "forwarded": []}
    facts = {"generation": 0, "routes": {"https://chatgpt.com": "DIRECT", "https://auth.openai.com": "DIRECT"},
        "events": [{"target": "https://" + host, "route": "DIRECT", "result": "connected", "generation": 0}
                   for host in account_egress.TARGETS]}
    def observe(**options):
        if "deadline" in options and state.get("late_change"):
            state["late_change"] = False
            change("changed")
        if state.get("unavailable"):
            raise client_network.NetworkError("未能取得设备当前出口，请检查连接端后重新预览。")
        return dict(facts)
    route.observe = replacement.observe = observe
    row = manager.add("recover@example.test", "workspace-recover")
    test_codex_accounts.seed_auth(manager, row)
    record = manager.read(manager.directory(row["id"]))
    operation_id = "11111111-1111-4111-8111-111111111111"
    batch_id = "22222222-2222-4222-8222-222222222222"
    record["operation"] = {"id": operation_id, "quota_batch_id": batch_id, "stage": "failed", "started_at": ca.now(),
        "refresh_only": True, "login_only": False, "message_status": "not_sent", "quota_status": "not_read",
        "detail": "合成的 401/token_expired；不代表真实账号。"}
    manager.save(manager.directory(row["id"]), record)
    ca.write_record(manager.root / "quota-batch.json", {"id": batch_id, "revision": "fixture-revision",
        "created_at": ca.now(), "profile_ids": [row["id"]], "network_device": {"id": route.id, "label": route.label}})
    account = Account(row["account_id"], row["email"])
    profile = "monitor-" + row["id"]
    failure = {"kind": "rpc_error", "stage": "quota_read", "http_status": 401, "upstream_code": "token_expired",
        "account_profile": profile, "account_fingerprint": quota_refresh.account_fingerprint("codex", account)}
    controls = account_holds.controls(root / "state", account.account_id, account.label)
    lease = controls.acquire("codex")
    lease.pause("quotaAuthenticationFailed", failure=failure, source={"action": "quota", "operation_id": operation_id, "profile_id": row["id"]})
    lease.close()
    connection = {"id": route.id, "capability": route.browser, "label": route.label}
    replacement_connection = {"id": replacement.id, "capability": replacement.browser, "label": replacement.label}
    state = {"connection": connection}
    pause_id = controls.read("codex")["pause"]["id"]
    html = (ROOT / "web/accounts.html").read_text().replace("</head>", PAIRING + "</head>")
    def probe(host, env):
        counts["probes"].append(host)
        return {"host": host, "ip": "1.1.1.1", "country_code": "US", "observed_at": time.time(),
                "retry_after_seconds": 90 if host == "auth.openai.com" else 60}

    def change(condition):
        if condition == "fresh_pause":
            assert not controls.read("codex").get("pause")
            directory = manager.directory(row["id"])
            current = manager.read(directory)
            next_id = "00000000-0000-4111-8111-999999999999"
            current["operation"] = {**record["operation"], "id": next_id}
            manager.save(directory, current)
            lease = controls.acquire("codex")
            lease.state["rejected_credentials"] = {codex_quota.credential_digest(directory / "codex/auth.json"): ca.now()}
            lease.pause("quotaAuthenticationFailed", failure=failure,
                        source={"action": "quota", "operation_id": next_id, "profile_id": row["id"]})
            lease.close()
        elif condition == "replaced":
            path = manager.directory(row["id"]) / "codex/auth.json"
            changed = json.loads(path.read_text())
            changed["tokens"]["access_token"] = "second-synthetic-generation"
            ca.write_record(path, changed)
            state["new_login"] = True
        elif condition == "before_start":
            state["late_change"] = True
        elif condition == "unavailable":
            state["unavailable"] = True
        elif condition == "changed":
            key = "https://chatgpt.com"
            facts["routes"] = {**facts["routes"], key: "different route"}
            facts["events"] = [dict(event, route=facts["routes"][event["target"]]) for event in facts["events"]]
        elif condition in ("operation", "pause", "original"):
            state["unavailable"] = False
            directory = manager.directory(row["id"])
            current = manager.read(directory)
            current["operation"]["id"] = "33333333-3333-4333-8333-333333333333" if condition == "operation" else operation_id
            manager.save(directory, current)
            control = controls.read("codex")
            control["pause"]["id"] = "a" * 32 if condition == "pause" else pause_id
            controls._save("codex", control)
        else:
            raise ValueError("unexpected fixture condition")

    def reader_process(command, *, env, **kwargs):
        # Keep both real route checks, the profile lock, lease and final save.
        # Substitute only the subprocess that would contact the provider.
        counts["provider_reads"] += 1
        address = env[network_policy.INTERNAL]
        if not any(address.split("@")[-1] == item.endpoint.split("@")[-1] for item in (route, replacement)):
            raise AssertionError("recovery did not inherit the selected device bridge")
        counts["route_checks"] += 1
        def communicate(payload, timeout):
            target = json.loads(payload)
            assert target["recovery_probe"]
            if state.get("new_login"):
                assert not target.get("renew_auth") and not target.get("managed_auth")
            else:
                assert target["renew_auth"] and target["managed_auth"]
            assert target["account_id"] == account.account_id and target["label"] == account.label
            assert controls.read("codex")["pause"]["probe_attempt"]["id"]
            reading = RateLimits(17, int(time.time()) + 18000, 29, int(time.time()) + 604800, updated_at=ca.now())
            result = {"reading": asdict(reading)}
            if target.get("renew_auth"):
                result["authentication_recovery"] = {"outcome": "quota_confirmed", "initial_failure": failure}
            return json.dumps(result), ""
        return SimpleNamespace(returncode=0, communicate=communicate)

    class Handler(server.Handler):
        def log_message(self, *_args): pass
        def _send_json(self, payload, status=200, **kwargs):
            if self.command == "POST" and self.headers.get(server.hub_actions.HOP_HEADER) == "1":
                counts["forwarded"].append({"path": self.path, "status": status, "reason": payload.get("reason"),
                                             "started": payload.get("started")})
            return super()._send_json(payload, status=status, **kwargs)
        def _handle_request(self, send_body=True):
            # Synthetic pairing represents a connected device; local page reads
            # refresh its lease instead of running a real operator connector.
            route.last_seen = replacement.last_seen = time.monotonic()
            path = self.path.split("?")[0]
            if path in ("/", "/accounts"):
                body = html.encode(); self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body))); self.end_headers()
                if send_body: self.wfile.write(body)
                return
            if path == "/web/vendor/chart.umd.min.js":
                body = (Path(sys.argv[2]) / "chart.umd.min.js").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if send_body: self.wfile.write(body)
                return
            if path == "/api/timezone": return self._send_json({"timezone": "UTC"})
            if path == "/api/health": return self._send_json({"stale": False, "instance_id": "recovery-fixture"})
            if path in ("/api/collection", "/api/overview"):
                return self._send_json({"accounts": [], "rate_limits": {"codex": {"accounts": []}}})
            if path in ("/api/client-accounts", "/api/local-client-accounts"):
                return self._send_json({"management_machine": machine.name, "providers": []})
            if self.path == "/fixture/connection": return self._send_json(state["connection"])
            if self.path == "/fixture/stats": return self._send_json({**counts, "batch": manager.quota_batch_view(),
                "profile": row["id"], "operation": operation_id, "pause": pause_id,
                "paused": bool(controls.read("codex").get("pause")), "published": bool(quota.records),
                "last_recovery": controls.read("codex").get("last_recovery")})
            return super()._handle_request(send_body=send_body)
        def do_POST(self):
            if self.path == "/fixture/config":
                change(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["condition"])
                return self._send_json({"ok": True})
            if self.path == "/fixture/select-new-device":
                state["connection"] = replacement_connection
                return self._send_json({"ok": True})
            if self.path == "/fixture/stop":
                self._send_json({"ok": True}); threading.Thread(target=http.shutdown, daemon=True).start(); return
            return super().do_POST()

    with contextlib.ExitStack() as stack:
        def patch(*a, **kw): stack.enter_context(mock.patch(*a, **kw))
        patch("agent_monitor.accounts.codex_accounts.manager", manager)
        patch("agent_monitor.http_server.QUOTA_REFRESH", quota)
        patch("agent_monitor.snapshots.exporter.ROOT", root)
        patch("agent_monitor.quota.quota_service.ROOT", root)
        patch("agent_monitor.quota.quota_refresh.ROOT", root)
        patch("agent_monitor.snapshots.exporter.exporter_version", return_value="a" * 40)
        patch("agent_monitor.snapshots.generation.self_certified_host_identity", return_value="fixture-host")
        patch("agent_monitor.snapshots.generation.generation_admission_snapshot", side_effect=lambda: contextlib.nullcontext(
            SimpleNamespace(admitted=[SimpleNamespace(host=machine.name, meta={"source_host_identity": "fixture-host"})])))
        patch("agent_monitor.quota.quota_sync.Manager.merge", return_value={"claude": {}, "codex": {}})
        patch("agent_monitor.http_server.sync.load_machine_config", return_value=SimpleNamespace(by_name={machine.name: machine}, self_machine=machine))
        patch("agent_monitor.runtime.hub.enabled", return_value=False)
        patch("agent_monitor.runtime.hub.is_hub", return_value=True)
        patch("agent_monitor.hub_config.is_hub", return_value=True)
        patch("agent_monitor.http_server.QUOTA_VIEW.action_catalog", side_effect=lambda: [{"account_state": "known", "account_id": row["account_id"], "account_label": row["email"]}])
        patch("agent_monitor.network.account_egress._run_probe", side_effect=probe)
        patch("agent_monitor.network.network_policy.observations", return_value={"policy": "chromium-system", "coverage": "recent_connections_only", "generation": 0, "events": facts["events"]})
        patch("agent_monitor.quota.quota_refresh.subprocess",
              SimpleNamespace(**{**vars(subprocess), "Popen": reader_process}))
        patch("parsers.codex_profiles.discover", return_value=[])
        patch("parsers.codex_profiles.session_links", return_value=SessionLinks())
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        owner = f"http://127.0.0.1:{http.server_port}"
        role = threading.local()
        def session():
            local = requests.Session()
            local.trust_env = False
            return local
        patch("agent_monitor.network.network_policy.session", side_effect=session)
        patch("agent_monitor.views.hub_reads.origin", side_effect=lambda: owner if getattr(role, "client", False) else None)
        patch("agent_monitor.hub_config.local_machine", side_effect=lambda: "page-host" if getattr(role, "client", False) else machine.name)
        class Facade(Handler):
            def handle(self):
                role.client = True
                return super().handle()
        facade = server.ThreadingHTTPServer(("127.0.0.1", 0), Facade)
        for service in (http, facade):
            service.views = server.create_views()
            service.routes = server.create_routes(service.views)
        threading.Thread(target=facade.serve_forever, daemon=True).start()
        timer = threading.Timer(600, http.shutdown); timer.daemon = True; timer.start()
        print(json.dumps({"url": f"http://127.0.0.1:{facade.server_port}", "hub_origin": owner, "scope": "synthetic only"}), flush=True)
        try: http.serve_forever()
        finally:
            timer.cancel()
            facade.shutdown()
            facade.server_close()
            http.server_close()
            manager.close()
            route.close()
            replacement.close()


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "tests"))
    main()
