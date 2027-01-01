"""Offline macOS acceptance of the installed CLI, using only disposable accounts."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check(binary):
    from agent_monitor import client_registry
    from agent_monitor.accounts import client_process, kimi_client as client
    from agent_monitor.accounts.client_runtime import MESSAGE
    from agent_monitor.ingestion import native_sources

    if not client_process.guard_available() or not os.environ.get("AGENT_MONITOR_TEST_PROTECTED"):
        raise RuntimeError("macOS sandbox and the isolated test driver are required.")
    if sys.flags.optimize:
        raise RuntimeError("Do not disable assertions for acceptance.")

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            # Only a genuine local proxy request can reach this route. No relay.
            connects.append((self.path == "model.invalid:443",
                             self.headers.get("Proxy-Authorization", "").startswith("Basic ")))
            self.send_error(403)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request.get("stream"), not request.get("tools"),
                          request.get("model") == "fixture"))
            if case not in ("ok", "malformed"):
                self.send_error(int(case))
                return

            def frame(delta, finish=None):
                part = {"id": "mock", "model": "fixture", "object": "chat.completion.chunk",
                        "created": int(time.time()), "choices": [{"index": 0, "delta": delta,
                                                               "finish_reason": finish}]}
                if finish:
                    part["usage"] = {"prompt_tokens": 48, "completion_tokens": 3, "total_tokens": 51}
                return "data: " + json.dumps(part) + "\n\n"

            response = (frame({"role": "assistant", "content": "OK"}) +
                        frame({}, "stop") + "data: [DONE]\n\n").encode()
            if case == "malformed":
                response = b"data: {not-json}\n\ndata: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    for case in ("ok", "403", "429", "503", "malformed", "proxy"):
        calls, connects = [], []
        with contextlib.ExitStack() as stack:
            base = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=Path.home()))).resolve()
            server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Peer))
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            stack.callback(worker.join, 3)
            stack.callback(server.shutdown)
            port = server.server_port
            work = base / "work"
            work.mkdir()
            home = base / "profile" / "data"
            home.mkdir(parents=True)
            target = "https://model.invalid" if case == "proxy" else f"http://127.0.0.1:{port}"
            (home / "config.toml").write_text(
                'default_model = "fixture"\n[providers.loopback]\ntype = "openai"\n'
                f'base_url = "{target}/v1"\napi_key = "fixture-not-a-credential"\n'
                '[models.fixture]\nprovider = "loopback"\nmodel = "fixture"\nmax_context_size = 262144\n')

            class Route:
                endpoint = f"http://agent-monitor:{'b'*64}@127.0.0.1:{port}"

            cancel = threading.Event()
            deadline = time.monotonic() + 25
            env = client_process.environment(home, work, client.environment(home, managed=True, region="global"), Route())
            if not client_process.verified_version(binary, client, work, deadline, cancel, action="send"):
                raise RuntimeError("Unexpected CLI version. Verify the adapter before enabling a new version.")
            client.prepare("send", home, work)
            args = client.command("send", home, model="fixture", message=MESSAGE, operation_id="fixture", region="global")
            with client_process.child(binary, args, home, work, env, deadline, cancel) as child:
                outcome = client.result("send", *child.read(client))
            if case == "proxy":
                assert not calls and connects == [(True, True)] and outcome["status"] != "completed", (calls, connects)
                print("Verified a single authenticated proxy attempt, rejected locally. No provider call.")
                continue
            if case == "malformed":
                assert not connects and calls == [("/v1/chat/completions", True, True, True)], len(calls)
                assert outcome["status"] != "completed"
                print("Malformed model stream produced no success and one tool-free request.")
                continue
            assert not connects and calls == [("/v1/chat/completions", True, True, True)], (case, calls, connects)
            source = client_registry.UsageSource("kimi", "native", home)
            errors = []
            with mock.patch.object(client_registry, "usage_sources", return_value=[source]):
                scan = native_sources.discover(errors)
                entries = [e for path in scan.files for e in scan.parse(path, errors)]
            assert len(scan.sessions) == 1
            if case == "ok":
                assert outcome["status"] == "completed" and len(entries) == 1
                entry = entries[0]
                assert entry.session_id == outcome["session_id"]
                assert (entry.input_tokens, entry.output_tokens, entry.usage_quality) == (48, 3, "incomplete")
            else:
                assert outcome["status"] != "completed" and not entries
                assert any(issue["stage"] == "usage_coverage" for issue in errors)
            print(f"Verified {case}: one synthetic request, zero tools, {len(entries)} usage records.")


def run_terminal(args, env, pass_fds, *, store, profile, on_ready=None, after_first=None):
    """Drive a real Kimi TUI only inside this new disposable project."""
    from concurrent.futures import Future, ThreadPoolExecutor
    from agent_monitor.accounts import kimi_work
    import fcntl
    import pty
    import re
    import select
    import signal
    import struct
    import termios

    master, slave = pty.openpty()
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(os.close, master)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 34, 128, 0, 0))
        env.update(TERM="xterm-256color", COLORTERM="truecolor", NO_COLOR="1")
        pool = cleanup.enter_context(ThreadPoolExecutor(max_workers=1))
        started = Future()

        def terminal(command, **options):
            try:
                child = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave,
                                         start_new_session=True, **options)
            except BaseException as error:
                started.set_exception(error)
                raise
            started.set_result(child)
            return child

        try:
            completion = pool.submit(kimi_work.run, store, profile, Path(env["KIMI_CODE_HOME"]),
                                     args, env=env, pass_fds=pass_fds, popen=terminal)
            process = started.result(timeout=5)
        finally:
            os.close(slave)
        stage = 0
        output = b""
        deadline = time.monotonic() + 30

        def submit_turn(callback):
            nonlocal deadline, output
            if callback is not None:
                callback()
                assert process.poll() is None
            deadline = time.monotonic() + 30
            output = b""
            time.sleep(.3)  # Keep the Enter key distinct from pasted text.
            os.write(master, b"Reply with OK.")
            time.sleep(.3)
            os.write(master, b"\r")

        try:
            while process.poll() is None and time.monotonic() < deadline:
                if not select.select([master], [], [], .25)[0]:
                    continue
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                if b"\x1b[6n" in data:
                    os.write(master, b"\x1b[1;1R")
                output = (output + data)[-131072:]
                text = re.sub(rb"\s+", b"", re.sub(rb"\x1b\[[?0-9;:> ]*[A-Za-z~]", b"", output))
                if stage == 0 and b"Trustandcontinue" in text and b"Trustthisproject?" in text:
                    time.sleep(.3)
                    os.write(master, b"\r")
                    stage = 1
                # The same disposable project can already be trusted on restart.
                elif stage in (0, 1) and b"WelcometoKimiCode" in text and b"context:" in text:
                    submit_turn(on_ready)
                    stage = 2
                elif stage == 2 and b"Workedfor" in text:
                    if after_first is not None:
                        submit_turn(after_first)
                        after_first = None
                        continue
                    time.sleep(.3)
                    os.write(master, b"/exit")
                    time.sleep(.3)
                    os.write(master, b"\r")
                    stage = 3
            if process.poll() is None and time.monotonic() >= deadline:
                raise TimeoutError(f"Offline Kimi terminal did not finish at stage {stage}")
            assert completion.result(timeout=4).returncode == 0
            assert stage == 3 and process.returncode == 0, (stage, process.returncode)
            return process
        finally:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)


def check_managed(binary, *, quota_only=False):
    """Use Kimi's managed OAuth provider and two disposable subjects across restarts."""
    if not os.environ.get("AGENT_MONITOR_TEST_PROTECTED") or sys.flags.optimize:
        raise RuntimeError("Use the isolated test driver with assertions enabled.")
    from agent_monitor import client_registry
    from agent_monitor.accounts import client_accounts as accounts, kimi_client as client
    from agent_monitor.accounts.client_store import Store
    from agent_monitor.ingestion import native_sources
    from agent_monitor.network import client_network

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, value, status=200):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_CONNECT(self):
            unexpected.append("external")
            self.reply({}, 403)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path == "/api/oauth/device_authorization":
                devices.append(subject)
                return self.reply({"user_code": "DEMO", "device_code": "fixture",
                                   "verification_uri": "https://auth.kimi.com/activate",
                                   "verification_uri_complete": "https://auth.kimi.com/activate?user_code=DEMO",
                                   "expires_in": 90, "interval": 1})
            if self.path == "/api/oauth/token":
                renewing = b"refresh_token" in raw
                # The two fixture hosts share a loopback port. Enforce the
                # grant from the actual preview at the synthetic auth route.
                if active_origins is not None and auth_origin not in active_origins:
                    denied.append("refresh" if renewing else "login")
                    return self.reply({}, 403)
                ttl = 86400
                if renewing:
                    renewals.append(subject)
                    time.sleep(1.5)
                elif renew_after is not None:
                    ttl = 300 + renew_after
                    renewal_times.append(time.monotonic() + renew_after + 1.5)
                return self.reply({"token_type": "Bearer", "access_token": "fixture-" + subject,
                                   "refresh_token": "discard", "expires_in": ttl})
            if self.path in ("/coding/v1/client_configs", "/coding/v1/client_configs/batch",
                             "/coding/v1/resource_configs", "/coding/v1/tools"):
                return self.reply({}, 404)
            if self.path == "/coding/v1/chat/completions":
                req = json.loads(raw)
                # The 2.12 TUI can request a next-prompt prediction after a
                # response. Only the same native turn may do this, once.
                fmt = req.get("response_format") or {}
                prediction = (fmt.get("type") == "json_schema"
                              and fmt.get("json_schema", {}).get("name") == "next_prompt_prediction")
                if prediction:
                    if (native_turn is None or len(calls) != native_turn + 1
                            or not self.who() or self.who() != calls[-1][0] or native_turn in predictions
                            or req.get("stream") is not True):
                        unexpected.append("unexpected prediction")
                    predictions.add(native_turn)
                else:
                    calls.append((self.who(), not req.get("tools"), req.get("stream") is True))
                if failure:
                    return self.reply({"error": {"message": "fixture"}}, failure)

                def frame(delta, finish=None):
                    chunk = {"id": "test", "model": "fixture", "object": "chat.completion.chunk",
                             "created": int(time.time()), "choices": [{"index": 0, "delta": delta,
                                                                      "finish_reason": finish}]}
                    if finish:
                        chunk["usage"] = {"prompt_tokens": 48, "completion_tokens": 3, "total_tokens": 51}
                    return "data: " + json.dumps(chunk) + "\n\n"

                content = json.dumps({"show": False, "message": ""}) if prediction else "OK"
                body = (frame({"role": "assistant", "content": content}) +
                        frame({}, "stop") + "data: [DONE]\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            unexpected.append("unknown POST")
            self.reply({}, 404)

        def who(self):
            for name in ("A", "B"):
                if self.headers.get("Authorization") == "Bearer fixture-" + name:
                    return name
            return None

        def do_GET(self):
            if self.path == "/coding/v1/models":
                return self.reply({"data": [{"id": "fixture", "limit": {"context": 262144}}]})
            if self.path == "/coding/v1/workspaces":
                return self.reply({}, 404)
            if self.path == "/coding/v1/me":
                subjects.append(self.who())
                if reject == "identity":
                    return self.reply({"error": {"message": "fixture"}}, 429)
                return self.reply({"user_id": self.who(), "region": "cn"})
            if self.path == "/coding/v1/usages":
                reads.append(self.who())
                if reject == "quota":
                    return self.reply({"error": {"message": "fixture"}}, 403)
                return self.reply({"usages": {"limit_5h": {"used_ratio": .1}, "limit_7d": {"used_ratio": .2}}})
            unexpected.append("unknown GET")
            self.reply({}, 404)

    with contextlib.ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=Path.home())))
        (root / "storage").mkdir()
        (root / "state").symlink_to(root / "storage", target_is_directory=True)
        profiles = root / "state" / "client-accounts"
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Peer))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join, 3)
        stack.callback(server.shutdown)
        address = f"http://127.0.0.1:{server.server_port}"

        class Route:
            label = "synthetic"
            endpoint = f"http://agent-monitor:{'a'*64}@127.0.0.1:{server.server_port}"
            store = client_network.ApprovalStore()

            def issue(self, selected, expected, action, preview):
                return self.store.issue(action, selected, expected, context=preview)

            def consume(self, token, selected, expected, action):
                self.store.consume(token, action, selected, expected)
                return self

            def restricted(self, origins):
                nonlocal active_origins
                assert active_origins == [auth_origin, api_origin]
                assert list(origins) == [api_origin]
                child = Route()
                child.targets = list(origins)
                return child

            def check_before_start(self):
                nonlocal active_origins
                active_origins = getattr(self, "targets", [auth_origin, api_origin])

        region = "mainland-cn"
        auth_origin, api_origin = client._REGION_ORIGINS[region]
        approved = {name: client.origins(name, region=region) for name in ("login", "quota", "send")}
        # The owner and installed client run unchanged apart from the two local
        # fixture origins, executable discovery and simulated browser consent.
        stack.enter_context(mock.patch.object(client_registry.Client, "executable", return_value=binary))
        stack.enter_context(mock.patch.object(client_network.hub, "browser_route", return_value=Route()))
        stack.enter_context(mock.patch.object(accounts.account_egress, "preview", return_value={"targets": []}))
        stack.enter_context(mock.patch.object(client, "origins", side_effect=lambda name, *a, **kw: approved[name]))
        stack.enter_context(mock.patch.dict(client._REGION_ORIGINS, {region: (address, address)}))
        stack.enter_context(mock.patch.object(client_registry, "root_path", return_value=profiles))
        stack.enter_context(mock.patch.object(client_registry.hub_config, "local_machine", return_value="local"))
        store = Store(profiles, client_registry.CLIENTS["kimi"], "local")
        pids, devices, subjects, reads, calls, unexpected = {}, [], [], [], [], []
        native_turn, predictions = None, set()
        active_origins, denied = None, []
        failure = reject = None
        renew_after = None
        renewal_times, renewals = [], []

        def enter_renewal_window():
            # Cross Kimi's five-minute refresh threshold for this fixture grant.
            time.sleep(max(0, renewal_times[-1] - time.monotonic()))

        def perform(action, *, recheck=False, mismatch=False):
            nonlocal active_origins
            manager = accounts.Manager(profiles, spacing=0)
            params = {"agent_id": "kimi", "action": action, "profile_ids": [pids[subject]]}
            if recheck:
                params["recheck_identity"] = True
            preview = manager.action("egress-preview", params, "local")
            assert bool(preview.get("recheck_identity")) == recheck
            active_origins = preview["origins"]
            assert active_origins == [auth_origin, api_origin]
            operation = manager.action("start", dict(params, confirmation=preview["confirmation"]), "local")
            saw_challenge = False
            try:
                end = time.monotonic() + 45
                while time.monotonic() < end:
                    if action == "login":
                        challenge = manager.action("challenge", operation, "local").get("challenge")
                        saw_challenge |= bool(challenge and challenge.get("code") == "DEMO")
                    with manager._guard:
                        if not manager._jobs:
                            break
                    time.sleep(.05)
                else:
                    raise TimeoutError("Kimi fixture did not settle")
            finally:
                manager.close()
                active_origins = None
            row = store.snapshot()["profiles"][pids[subject]]
            result = row["last"][action]
            assert result["id"] == operation["operation_id"]
            assert bool(result.get("identity_recheck")) == recheck
            expected_status = "not_sent" if reject or mismatch else ("unknown" if failure else "completed")
            assert result["status"] == expected_status, (
                action, result["status"], result.get("failure_type"), result.get("reason"))
            if action == "login":
                assert saw_challenge and row["identity"]["account_id"] == subject
            if action == "send" and expected_status == "completed":
                assert row["last"]["quota"]["follows"] == result["id"]
                assert [v["remaining"] for v in row["quota"]["windows"]] == [90, 80]
            return result.get("session_id")

        # Use the normal account launcher and the real isolated Kimi TUI.
        from agent_monitor.accounts import client_process
        from agent_monitor.cli.client import launch
        normal = root / "unchanged-native-home"
        normal.mkdir()

        def native(selected, project, on_ready=None, after_first=None):
            def guarded_native(command, *, env, pass_fds):
                nonlocal native_turn
                assert command == [str(binary)]
                home = Path(env["KIMI_CODE_HOME"])
                assert home == client_registry.profile_home(profiles, store.client, pids[selected])
                assert env["KIMI_CODE_BASE_URL"] == address + "/coding/v1"
                assert not Path.cwd().samefile(normal) and Path.cwd().samefile(project)
                safe = {k: env[k] for k in ("KIMI_CODE_HOME", "KIMI_CODE_OAUTH_HOST", "KIMI_CODE_BASE_URL")}
                safe.update(HOME=str(project), TMPDIR=str(project), SHELL="/usr/bin/false", LANG="en_US.UTF-8",
                            PATH="/usr/bin:/bin", KIMI_CODE_NO_AUTO_UPDATE="1", KIMI_DISABLE_TELEMETRY="1")
                args = client_process.guarded_command(binary, (), home.parent, project, Route.endpoint)

                def begin_turn():
                    nonlocal native_turn
                    if on_ready is not None:
                        on_ready()
                    native_turn = len(calls)

                def switch_turn():
                    nonlocal native_turn
                    assert len(calls) == native_turn + 1
                    after_first()
                    native_turn = len(calls)

                try:
                    process = run_terminal(args, safe, pass_fds, on_ready=begin_turn, store=store,
                                           profile=store.read()["profiles"][pids[selected]],
                                           after_first=switch_turn if after_first else None)
                    assert len(calls) == native_turn + 1 and not unexpected, (len(calls), unexpected)
                    return process
                finally:
                    native_turn = None

            project.mkdir(exist_ok=True)
            prior = Path.cwd()
            try:
                os.chdir(project)
                with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(normal)}):
                    assert launch(store, pids[selected], runner=guarded_native) == 0
                    assert os.environ["KIMI_CODE_HOME"] == str(normal)
            finally:
                os.chdir(prior)
            assert not list(normal.iterdir())

        if quota_only:
            renew_after = 3
            subject = "A"
            data = {"agent_id": "kimi", "name": subject, "region": region}
            pids[subject] = accounts.Manager(profiles).action("add", data, "local")["profile_id"]
            perform("login")
            enter_renewal_window()
            perform("quota", recheck=True)
            assert renewals == ["A"] and subjects == ["A"] * 3 and reads == ["A"]
            perform("quota")
            assert subjects == ["A"] * 4 and reads == ["A"] * 2
            assert not calls and not unexpected
            print("Quota verified with and without renewal. No model requests.")
            return

        for subject in ("A", "B"):
            data = {"agent_id": "kimi", "name": subject, "region": region}
            pids[subject] = accounts.Manager(profiles).action("add", data, "local")["profile_id"]
            if subject == "A":
                perform("login")
        expected = {}

        def login_and_test_b():
            # A's actual terminal remains open until B's entire action settles.
            assert subject == "B"
            perform("login")
            expected[perform("send")] = "B"
            assert calls == [("B", True, True)]

        overlap = (root / "overlap-project").resolve()
        native("A", overlap, on_ready=login_and_test_b)
        assert devices == ["A", "B"] and [name for name, *_ in calls] == ["B", "A"]
        print("B signed in and sent while A's terminal stayed open. A's next call still used A.")
        before_users, before_reads = len(subjects), len(reads)
        for subject in ("A", "B", "A"):
            expected[perform("send")] = subject
        assert subjects[before_users:] == ["A", "A", "B", "B", "A", "A"], subjects
        assert reads[before_reads:] == subjects[before_users:], reads
        assert calls[2:] == [(s, True, True) for s in ("A", "B", "A")], calls
        assert len(expected) == 4 and None not in expected
        for _ in range(2):
            errors = []
            scan = native_sources.discover(errors)
            sessions = {s["session_id"]: s["account"]["account_id"] for s in scan.sessions if s["agent_id"] == "kimi"}
            entries = [e for path in scan.files for e in scan.parse(path, errors)]
            assert len(entries) == len(sessions) == 5
            assert {sid: sessions[sid] for sid in expected} == expected
            other = [e for e in entries if e.session_id not in expected]
            assert len(other) == 1 and sessions[other[0].session_id] == "A" and other[0].project == str(overlap)
            assert sum(e.input_tokens + e.output_tokens for e in entries) == 255
        print("Two Kimi device flows, A/B/A with restarts, identity, tool-free model calls, quota and usage verified.")
        project = (root / "fixture-project").resolve()
        for subject in ("B", "A"):
            native(subject, project)
        assert [n for n, *_ in calls[5:]] == ["B", "A"], (len(calls), unexpected)
        for _ in range(2):
            scan = native_sources.discover([])
            current = {s["session_id"]: s["account"]["account_id"] for s in scan.sessions
                       if s["agent_id"] == "kimi" and s["session_id"] not in sessions}
            usage = [e for path in scan.files for e in scan.parse(path, []) if e.session_id in current]
            assert sorted(current.values()) == ["A", "B"] and len(usage) == 2
            assert all(e.project == str(project) and e.input_tokens + e.output_tokens == 51 for e in usage)
        from agent_monitor.accounts import kimi_work
        for path, item in scan.files.items():
            if item.session_id in current:
                source = scan.profiles[scan.direct["kimi", item.session_id]]
                assert kimi_work.receipt(source, item.session_id, path, str(project))
        print("Native B/A in the same project, matching session evidence and two usage reads verified. Default unchanged.")
        subject = "B"
        for reject in ("identity", "quota"):
            before_users, before_reads = len(subjects), len(reads)
            perform("send")
            saved = store.snapshot()
            op = saved["profiles"][pids[subject]]["last"]["send"]
            assert saved["pause"] and saved["pause"]["operation_id"] == op["id"], op["reason"]
            assert len(calls) == 7 and not unexpected
            assert subjects[before_users:] == ["B"], len(subjects) - before_users
            assert reads[before_reads:] == (["B"] if reject == "quota" else []), len(reads) - before_reads
            accounts.Manager(profiles).action("release", {"agent_id": "kimi", "pause_id": saved["pause"]["id"]}, "local")
        print("Kimi identity 429 and quota 403 stopped the test before dispatch. One read each, no extra model call.")
        reject = None

        # Switch in the disposable A home, outside of Monitor's binding update.
        # All client processes here are still restricted to the local peer.
        import http.client
        from agent_monitor.accounts.client_runtime import Runtime
        from agent_monitor.accounts.codex_accounts import ActionError

        runtime = Runtime(store)
        work = root / "switch"
        work.mkdir()

        def logout_a():
            profile = store.snapshot()["profiles"][pids["A"]]
            home = runtime.home(profile)
            env = client_process.environment(home, work, client.environment(home, managed=True, region=region), Route())
            with client_process.child(binary, client.service_command(), home, work, env,
                                      time.monotonic()+20, threading.Event(), listen=True) as server:
                port, headers = server.service(client)
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
                    conn.request("POST", "/api/v1/oauth/logout", body=json.dumps({"provider": client.PROVIDER}),
                                 headers={**headers, "Content-Type": "application/json"})
                    response = conn.getresponse()
                    assert response.status == 200
                    response.read()
            return profile

        def switch(selected):
            nonlocal subject
            subject = selected
            profile = logout_a()
            runtime.selection("login", [profile])
            result = runtime.run("login", profile, "d"*32, Route(), threading.Event(), lambda *_: None, lambda *_: None)
            assert result["status"] == "completed" and result["identity"]["account_id"] == selected

        switch("B")
        start = (len(subjects), len(reads), len(calls))
        with mock.patch.object(subprocess, "run", side_effect=AssertionError) as forbidden:
            try:
                launch(store, pids["A"], runner=forbidden)
            except ActionError as exc:
                assert "原账号行刷新额度" in str(exc)
            else:
                raise AssertionError("stale login was admitted")
            forbidden.assert_not_called()
        assert start == (len(subjects), len(reads), len(calls))
        assert not next(s for s in client_registry.usage_sources() if s.profile_id == pids["A"]).account
        renew_after = 10
        switch("A")
        perform("quota")
        assert reads[-1] == "A"

        # Force a different authenticated subject on the next token refresh
        # without logging out and removing the active model from the TUI.
        def change_subject():
            nonlocal subject
            assert len(calls) == 8 and calls[-1][0] == "A" and not renewals and not unexpected
            print("Managed launch blocked after the switch. Verified A and resumed the same command.")
            subject = "B"
            enter_renewal_window()

        known = {s["session_id"] for s in native_sources.discover([]).sessions}
        native("A", project, after_first=change_subject)
        assert len(calls) == 9 and calls[-1][0] == "B" and renewals == ["B"] and not unexpected
        scan = native_sources.discover([])
        affected, = [s for s in scan.sessions if s["session_id"] not in known]
        assert affected["account"] is None

        def switched_steps(entries):
            steps = [e for e in entries if e.session_id == affected["session_id"]]
            assert len(steps) == 2
            assert all((e.agent_id, e.project, e.input_tokens, e.output_tokens) == ("kimi", str(project), 48, 3)
                       for e in steps)
            return {e.dedup_key for e in steps}

        original_steps = switched_steps([e for path in scan.files for e in scan.parse(path, [])])
        assert len(original_steps) == 2

        # A fresh service must notice B, stop before quota or dispatch and
        # retain the conflict even after the exact account hold is released.
        subject = "A"
        before_users, before_reads = len(subjects), len(reads)
        perform("send", mismatch=True)
        row = store.snapshot()["profiles"][pids["A"]]
        assert row["conflict"] and not row["bound"] and not row.get("verification") and not row["automatic"]
        assert row["identity"]["account_id"] == "A" and row["hold"]["operation_id"] == row["last"]["send"]["id"]
        assert subjects[before_users:] == ["B"] and len(reads) == before_reads and len(calls) == 9
        manager = accounts.Manager(profiles)
        manager.action("release", {"agent_id": "kimi", "profile_id": pids["A"],
                                   "pause_id": row["hold"]["id"]}, "local")
        for action in ("send", "quota"):
            try:
                manager.action("egress-preview", {"agent_id": "kimi", "action": action,
                                                  "profile_ids": [pids["A"]]}, "local")
            except ActionError:
                continue
            raise AssertionError("Account conflict admitted another managed action")
        try:
            launch(store, pids["A"], runner=forbidden)
        except ActionError:
            forbidden.assert_not_called()
        else:
            raise AssertionError("Account conflict admitted another terminal")
        assert subjects[before_users:] == ["B"] and len(reads) == before_reads and len(calls) == 9
        print("B answered the identity check. The managed send, quota and next launch stayed blocked.")

        renew_after = 3
        logout_a()
        perform("login")
        # Cross the client's five-minute renewal window after login. A slow
        # local OAuth response lands during the first identity lookup.
        enter_renewal_window()
        before_users, before_reads = len(subjects), len(reads)
        perform("quota", recheck=True)
        assert subjects[before_users:] == ["A", "A"] and reads[before_reads:] == ["A"]
        assert renewals == ["B", "A"] and len(calls) == 9 and not unexpected
        renew_after = None
        for previous in ([], [affected]):
            scan = native_sources.discover([])
            entries = [e for path in scan.files for e in scan.parse(path, [])]
            assert switched_steps(entries) == original_steps
            scan.preview_changes([], entries)
            restored = scan.merge_sessions(previous, scan.sessions, {}, [])
            original, = [s for s in restored if s["session_id"] == affected["session_id"]]
            assert original["account"] is None
        print("A renewal switched the running terminal from A to B. Both steps stayed unattributed after A returned.")
        print("Same-user renewal used one extra identity check and one quota read. No model call was made.")

        # A fresh binding needs to survive a real TUI start and the next
        # ordinary usage scan, not only the quota response.
        known = {s["session_id"] for s in native_sources.discover([]).sessions}

        def still_verified():
            source, = [s for s in client_registry.usage_sources() if s.profile_id == pids["A"]]
            assert source.account and source.account["account_id"] == "A"
            assert len(calls) == 9

        native("A", project, on_ready=still_verified)
        assert len(calls) == 10 and calls[-1][0] == "A" and not unexpected
        for _ in range(2):
            scan = native_sources.discover([])
            row, = [s for s in scan.sessions if s["session_id"] not in known]
            assert row["account"]["account_id"] == "A"
            step, = [e for path in scan.files for e in scan.parse(path, []) if e.session_id == row["session_id"]]
            assert step.project == str(project) and step.input_tokens + step.output_tokens == 51
        print("Immediately after renewal, the same managed command completed one project turn for A.")

        subject = "B"
        failure = 429
        perform("send")
        assert len(calls) == 11 and calls[-1] == ("B", True, True) and not unexpected, (calls, unexpected)
        assert store.snapshot()["pause"]
        print("Managed Kimi rate limit caused one attempt and a durable pause without automatic replay.")
        accounts.Manager(profiles).action("release", {"agent_id": "kimi", "pause_id": store.snapshot()["pause"]["id"]},
                                          "local")
        subject = "A"
        failure = 401
        before_users, before_reads = len(subjects), len(reads)
        assert not denied
        perform("send")
        assert len(calls) == 12 and calls[-1] == ("A", True, True) and not unexpected
        assert subjects[before_users:] == ["A"] and reads[before_reads:] == ["A"]
        assert denied == ["refresh"] and renewals == ["B", "A"] and store.snapshot()["pause"]
        print("A 401 attempted renewal outside the confirmed send origins. One model request, no replay.")
        print(f"Verified {len(predictions)} additional predictions on the corresponding native turns only.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True, help="Absolute path to the installed Kimi Code executable")
    parser.add_argument("--quota-only", action="store_true", help="Test quota reads and renewal without any model turns")
    args = parser.parse_args()
    if not args.binary.is_absolute() or not args.binary.is_file():
        parser.error("An absolute path to the installed binary is required.")
    binary = args.binary.resolve()
    from scripts.run_checks import test_environment
    with tempfile.TemporaryDirectory(prefix="monitor-kimi-check-") as directory:
        env = test_environment(Path(directory))
        env["AGENT_MONITOR_TEST_PROBE"] = str(Path(directory) / "guard.json")
        code = ("from scripts.accept_kimi_client import check, check_managed; from pathlib import Path; "
                "import sys; binary=Path(sys.argv[1]); "
                + ("check_managed(binary, quota_only=True)" if args.quota_only else "check(binary); check_managed(binary)"))
        return subprocess.run([sys.executable, "-B", "-c", code, str(binary)], cwd=ROOT,
                              env=env, timeout=300).returncode


if __name__ == "__main__":
    sys.exit(main())
