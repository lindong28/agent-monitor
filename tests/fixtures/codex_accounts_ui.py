"""Bounded local UI fixture using the real account routes and a pinned stdio peer.

Run under an OS network sandbox allowing loopback only. HOME/state are temporary;
no production server, credential store, collector or actual Codex is started.
"""
import argparse
import base64
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-send", action="store_true")
    parser.add_argument("--send-recovery", action="store_true",
                        help="Start with an interrupted send batch, its original device disconnected, and a separate quota hold.")
    parser.add_argument("--failed-send", choices=("legacy", "stream", "preflight", "again", "plain", "plain-alt", "disconnect"),
                        help="Start with two successes, one failed turn, six unsent members and one disabled profile.")
    parser.add_argument("--facade", action="store_true", help="Open the browser on a client that forwards actions to the owner.")
    args = parser.parse_args()
    from recovery_network_ui import account_page, loopback_only  # also installs the provider-root guard
    sys.addaudithook(loopback_only)
    with tempfile.TemporaryDirectory(prefix="codex-controls-ui-") as temporary:
        os.environ["HOME"] = temporary
        os.environ["CODEX_HOME"] = temporary + "/codex"
        from agent_monitor.accounts import codex_accounts as ca
        from agent_monitor import http_server as server
        from agent_monitor.network import client_network, account_egress
        from agent_monitor.snapshots import exporter, generation
        from agent_monitor.quota import quota_refresh, quota_service, quota_sync
        real_popen = subprocess.Popen
        starts = []
        scenarios = {}

        def factory(directory, cancelled):
            record = manager.read(directory)
            if (args.post_send or args.send_recovery or args.failed_send) and not ca.network_policy._selected_route.get():
                raise AssertionError("fixture expected the confirmed device bridge")
            def spawn(_command, **kwargs):
                kwargs["env"].update(FAKE_EMAIL=record["email"], FAKE_ACCOUNT=record["account_id"],
                                     FAKE_SCENARIO=scenarios.get(record["email"], "quota_allowed"))
                if args.failed_send in ("preflight", "again") and record["operation"].get("retry_of"):
                    scenarios.pop(record["email"], None)
                return real_popen([sys.executable, str(ROOT / "tests/fixtures/codex_account_server.py")], **kwargs)
            with mock.patch.object(ca.subprocess, "Popen", side_effect=spawn),\
                    mock.patch.object(ca.shutil, "which", return_value=sys.executable):
                starts.append(time.monotonic())
                return ca.Rpc(directory, cancelled)

        root = Path(temporary)
        manager = ca.Manager(root / "state/codex-accounts", rpc_factory=factory)
        defaults = (("healthy", None, None), ("quota", "quota", "usageLimitExceeded"),
                    ("rate", "rate_limit", "rateLimitExceeded"), ("auth", "authentication", "unauthorized"))
        for name, reason, category in (() if args.failed_send else defaults):
            account = manager.add(name + "@example.test", "workspace-" + name)
            directory = manager.directory(account["id"])
            ca.private_dir(directory / "codex")
            claims = {"email": account["email"], "https://api.openai.com/auth": {"chatgpt_account_id": account["account_id"]}}
            token = "fixture." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".fixture"
            ca.write_record(directory / "codex/auth.json", {"tokens": {"account_id": account["account_id"],
                             "id_token": token, "access_token": "SECRET_FIXTURE_TOKEN"}})
            if reason:
                record = manager.read(directory)
                record["restrictions"] = {reason: {"category": category, "created_at": ca.now()}}
                record["operation"] = {"id": name, "stage": "failed", "started_at": ca.now(), "refresh_only": False,
                    "message_status": "failed", "quota_status": "not_read", "detail": "本地合成失败记录。",
                    "failure": {"category": category, "stage": "sending"}}
                manager.save(directory, record)

        # An uncredentialed synthetic profile exercises the separate login UI.
        if not args.failed_send:
            manager.add("unsigned@example.test", "workspace-unsigned")

        def methods(profile_id):
            path = manager.directory(profile_id) / "calls.jsonl"
            return [json.loads(line)["method"] for line in path.read_text().splitlines()] if path.exists() else []

        profiles = {}
        if args.post_send:
            from tests.test_quota_transport_retry import seed_fresh
            from tests.test_codex_accounts import seed_auth
            for name in ("stable", "changed"):
                row = manager.add(name + "@example.test", "workspace-" + name)
                profiles[name] = row["id"]
                seed_auth(manager, row)
                seed_fresh(manager.directory(row["id"]) / "codex/auth.json")
                scenarios[row["email"]] = "post_bounded_once"

        device_key = "a" * 64 if args.send_recovery or args.failed_send else None
        route = client_network.hub.register("fixture-device", recovery_device_key=device_key)
        fixture_network = {"stable": True, "generation": 1}
        recovery_reads = []
        if args.send_recovery or args.failed_send:
            from tests.test_codex_accounts import seed_auth
            manager.start_interval = 0
            for index in range(3 if args.failed_send == "disconnect" else 9 if args.failed_send else 8):
                member = manager.add(f"member{index}@example.test", f"member-{index}")
                profiles[f"member{index}"] = member["id"]
                seed_auth(manager, member)
            if args.failed_send and args.failed_send != "disconnect":
                disabled = manager.add("disabled@example.test", "disabled")
                seed_auth(manager, disabled)
                manager.set_disabled(disabled["id"], True, None)
        if args.send_recovery:
            directory = next(path.parent for path in manager.root.glob("*/profile.json")
                             if manager.read(path.parent)["email"] == "quota@example.test")
            held = manager.read(directory)
            held["last_quota"] = {"observed_at": ca.now(), "codex_quota_available": True,
                "ordinary_usage_allowed": False, "rate_limit_reached_type": "workspace_member_credits_depleted",
                "seven_day_used_pct": 100, "seven_day_resets_at": int(time.time()) + 172800}
            manager.save(directory, held)
        def observe(**kwargs):
            # The connector changes its business-domain route only after the
            # second account's pre-send and initial post-send quota RPCs.
            routes = dict.fromkeys(client_network.PREVIEW_ORIGINS, "DIRECT")
            if "changed" in profiles and methods(profiles["changed"]).count("account/rateLimits/read") >= 2:
                routes["https://chatgpt.com"] = "PROXY changed.example.test:8080"
            if not fixture_network["stable"]:
                fixture_network["generation"] += 1
            return {"generation": fixture_network["generation"], "routes": routes}

        route.observe = observe
        account_egress.preview = lambda selected: {**selected.observe(), "checked_host": selected.label,
            "targets": [{"host": host, "ip": "192.0.2.1", "country_code": "SG"} for host in account_egress.TARGETS]}
        machine = SimpleNamespace(name="fixture-machine", ssh_host="self", is_self=True)
        exporter.ROOT = quota_service.ROOT = quota_refresh.ROOT = root
        exporter.exporter_version = lambda: "a" * 40
        generation.self_certified_host_identity = lambda: "fixture-host"
        generation.generation_admission_snapshot = lambda: contextlib.nullcontext(SimpleNamespace(
            admitted=[SimpleNamespace(host=machine.name, meta={"source_host_identity": "fixture-host"})]))
        server.sync.load_machine_config = lambda: SimpleNamespace(by_name={machine.name: machine}, self_machine=machine)
        from agent_monitor import hub_config
        from agent_monitor.runtime import hub
        hub_config.local_machine = lambda: machine.name
        hub.enabled = lambda: False
        hub.is_hub = hub_config.is_hub = lambda: True

        if args.send_recovery or args.failed_send:
            server.QUOTA_REFRESH = quota_sync.Manager(root / "state/machine_quota.json")
            server.QUOTA_REFRESH.merge = lambda *a, **kw: {"claude": {}, "codex": {}}
            from parsers import codex_profiles
            codex_profiles.discover = lambda *a, **kw: []
            codex_profiles.session_links = lambda *a, **kw: codex_profiles.SessionLinks()
            # Substitute the external quota child only. Recovery still uses the
            # normal protected lease, identity checks, saving and original batch.
            import dataclasses
            from agent_monitor.contracts.usage import RateLimits
            original_command = quota_refresh.module_command
            def command(module, *argv):
                if module != "agent_monitor.quota.quota_refresh":
                    return original_command(module, *argv)
                recovery_reads.append(argv[0])
                reading = RateLimits(12, int(time.time()) + 1000, 15, int(time.time()) + 2000,
                    updated_at=ca.now(), codex_quota_available=True, ordinary_usage_allowed=True)
                reply = json.dumps({"reading": dataclasses.asdict(reading)})
                return [sys.executable, "-c", "import sys; sys.stdin.read(); print(" + repr(reply) + ")"]
            quota_refresh.module_command = command
            if args.failed_send == "disconnect":
                scenarios["member1@example.test"] = "disconnect"
            elif args.failed_send:
                scenarios["member2@example.test"] = {"legacy": "failed_turn", "plain": "terminal_plain",
                    "plain-alt": "terminal_plain_alt"}.get(args.failed_send, "terminal_stream")
            else:
                scenarios["member0@example.test"] = "prequota_transport"
            prior = client_network.ConfirmedRoute(route, account_egress.preview(route), action="batch-start")
            manager.start_batch(None, set(profiles.values()), network_route=prior)
            deadline = time.monotonic() + 20
            while any(row["busy"] for row in manager.list()["accounts"]):
                if time.monotonic() >= deadline:
                    raise TimeoutError("initial synthetic send did not stop")
                time.sleep(.05)
            assert manager.controls.read("codex")["pause"]["source"]["action"] == "send"
            if args.failed_send == "legacy":
                # Reproduce the pre-upgrade failure where no external cause survived.
                directory = manager.directory(profiles["member2"])
                record = manager.read(directory)
                operation = record["operation"]
                assert operation["message_status"] == "failed"
                operation["failure"] = {"category": "unknown", "stage": "sending"}
                operation["detail"] = "消息发送失败，可能已消耗额度。"
                record["last_failure"] = dict(operation)
                manager.save(directory, record)
                state = manager.controls.read("codex")
                failure = state["pause"]["failure"]
                state["pause"]["failure"] = {k: failure[k] for k in ("account_profile", "account_fingerprint", "stage")}
                state["pause"]["failure"]["kind"] = "rpc_error"
                manager.controls._save("codex", state)
            # Upgrade shape: pairing only in the manifest, stable device proof
            # retained on its members. Reconnect through the same device key.
            saved = manager.read_batch()
            saved["network_device"].pop("recovery_device_fingerprint", None)
            ca.write_record(manager.root / "batch.json", saved)
            route.close()
            route = client_network.hub.register("fixture-device", recovery_device_key=device_key)
            route.observe = observe
            fixture_network["stable"] = not args.send_recovery
            scenarios.clear()
            if args.failed_send == "preflight":
                scenarios["member2@example.test"] = "prequota_transport"
            elif args.failed_send == "again":
                scenarios["member2@example.test"] = "allowed_terminal_stream"
        ca.manager = manager
        server.QUOTA_VIEW.action_catalog = lambda: [{"account_state": "known", "account_label": a["email"],
            "account_id": a["account_id"]} for a in manager.list()["accounts"]]
        html = account_page()
        forwarded = {}
        context_saved = {}
        def note_hop(request):
            if request.headers.get(server.hub_actions.HOP_HEADER) == "1":
                action = f"{request.command} {urlsplit(request.path).path}"
                forwarded[action] = forwarded.get(action, 0) + 1

        class Handler(server.Handler):
            def do_GET(self):
                note_hop(self)
                route.last_seen = time.monotonic()
                if self.path.split("?")[0] in ("/", "/accounts"):
                    body, content_type = html.encode(), "text/html; charset=utf-8"
                elif urlsplit(self.path).path in ("/api/overview", "/api/overview/observed"):
                    cards = manager.observed([]) if urlsplit(self.path).path == "/api/overview/observed" else manager.list()
                    rows = [{"account_id": a["account_id"], "account_label": a["email"],
                             "presence": "remembered", "operator_disabled": bool(a.get("disabled"))} for a in cards["accounts"]]
                    return self._send_json({"rate_limits": {"codex": {"accounts": rows}}})
                elif self.path == "/fixture/connection":
                    return self._send_json({"id": route.id, "capability": route.browser, "label": route.label})
                elif self.path in ("/web/styles.css", "/web/quota.js", "/web/codex-accounts.js", "/web/device-connection.js", "/web/account-egress.js"):
                    body = (ROOT / self.path.lstrip("/")).read_bytes()
                    content_type = "text/css" if self.path.endswith("css") else "text/javascript"
                elif self.path == "/fixture/stats":
                    if args.post_send:
                        return self._send_json({"profiles": profiles, "methods": {
                            name: methods(pid) for name, pid in profiles.items()}})
                    counts = {}
                    for account in manager.list()["accounts"]:
                        path = manager.directory(account["id"]) / "calls.jsonl"
                        calls = [json.loads(line).get("method") for line in path.read_text().splitlines()] if path.exists() else []
                        counts[account["email"]] = {method: calls.count(method) for method in
                            ("turn/start", "account/read", "account/login/start", "account/rateLimits/read")}
                    self._send_json({"counts": counts, "starts": starts, "profiles": profiles,
                                     "stable": fixture_network["stable"], "recovery_reads": len(recovery_reads),
                                     "forwarded": dict(forwarded)})
                    return
                elif self.path.startswith(("/api/codex-accounts", "/api/quota-recovery?", "/api/runtime-context")):
                    return super().do_GET()
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                note_hop(self)
                if self.path in ("/fixture/change-send-context", "/fixture/restore-send-context") and args.failed_send in ("plain", "plain-alt"):
                    directory = manager.directory(profiles["member2"])
                    with manager.guard:
                        record = manager.read(directory)
                        failure = record["operation"]["failure"]
                        if self.path == "/fixture/change-send-context":
                            context_saved["value"] = failure["error_context"]
                            failure["error_context"] = [{"source": "turn/completed", "message": "Changed diagnostic reason"}]
                        else:
                            failure["error_context"] = context_saved.pop("value")
                        manager.save(directory, record)
                    return self._send_json({"changed": True})
                if self.path == "/fixture/release/" + str(original_pause) and args.failed_send == "disconnect":
                    # The operator's ordinary upstream-holds resume action on this
                    # isolated owner releases the shared hold, never a model turn.
                    manager.controls.resume("codex", original_pause)
                    return self._send_json({"released": True})
                if self.path == "/fixture/stabilize" and args.send_recovery:
                    fixture_network["stable"] = True
                    return self._send_json({"stable": True})
                if self.path == "/fixture/stop":
                    self._send_json({"stopping": True})
                    threading.Thread(target=http.shutdown, daemon=True).start()
                elif self.path.startswith("/api/codex-accounts/") or ((args.send_recovery or args.failed_send == "preflight") and self.path.startswith("/api/quota-recovery")):
                    super().do_POST()
                else:
                    self.send_error(404)

        original_pause = (manager.controls.read("codex")["pause"]["id"]
                          if args.failed_send == "disconnect" else None)
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        owner_origin = f"http://127.0.0.1:{http.server_port}"
        facade = None
        if args.facade:
            import requests
            # Each handler has its own thread and simulated installation role.
            # Hub-side code receives real forwarded HTTP requests on its own port.
            role = threading.local()
            server.hub_reads.origin = lambda: owner_origin if getattr(role, "client", False) else None
            def session():
                client = requests.Session()
                client.trust_env = False
                return client
            ca.network_policy.session = session
            class Facade(Handler):
                def handle(self):
                    role.client = True
                    return super().handle()
                def do_GET(self):
                    if self.path.startswith("/api/"):
                        return server.Handler.do_GET(self)
                    return super().do_GET()
                def do_POST(self):
                    if self.path.startswith("/api/"):
                        return server.Handler.do_POST(self)
                    return super().do_POST()
            facade = server.ThreadingHTTPServer(("127.0.0.1", 0), Facade)
            threading.Thread(target=facade.serve_forever, daemon=True).start()
        timer = threading.Timer(600, http.shutdown)
        timer.daemon = True
        timer.start()
        page_origin = f"http://127.0.0.1:{facade.server_port}" if facade else owner_origin
        print(json.dumps({"url": page_origin, "hub_origin": owner_origin, "lifetime_seconds": 600}), flush=True)
        try:
            http.serve_forever()
        finally:
            timer.cancel()
            if facade:
                facade.shutdown()
                facade.server_close()
            http.server_close()
            manager.close()
            route.close()


if __name__ == "__main__":
    main()
