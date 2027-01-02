"""Private ACP trial. Real pipes, synthetic login metadata, no vendor process."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent_monitor.accounts import grok_observe as grok
from agent_monitor.accounts.client_runtime import MESSAGE
from agent_monitor.network import client_network
from tests.test_grok_observe import AUTH, EXPECTED


# This peer accepts only the sequence documented in the bundled ACP guide
# (15-agent-mode), interleaved with the same auth extension as the reader.
PEER = r"""
import json, os, sys

case, journal, auth = sys.argv[1:]
auth = json.loads(auth)
session = "synthetic-session"
checks = 0

def emit(**data):
    print(json.dumps(dict(jsonrpc="2.0", **data)), flush=True)

def update(kind, text, sid=session):
    emit(method="session/update", params=dict(sessionId=sid, update=dict(
        sessionUpdate=kind, content=dict(type="text", text=text))))

for line in sys.stdin:
    msg = json.loads(line)
    with open(journal, "a") as stream:
        stream.write(line)
    key, method, params = msg["id"], msg["method"], msg["params"]
    assert msg["jsonrpc"] == "2.0"
    if method == "initialize":
        assert params == {"protocolVersion": 1, "clientCapabilities": {}}
        result = dict(protocolVersion=1)
    elif method == "_x.ai/auth/info":
        checks += 1
        assert not params
        result = dict(auth)
        if case == "new-user" and checks == 1:
            result["principalId"] = "user2"
        if case == "new-team" and checks == 2:
            result["teamId"] = "team2"
        if case == "changed-method" and checks == 2:
            result["methodId"] = "another-method"
        if case == "new-email" and checks == 3:
            result["email"] = "another@example.org"
        if case == "blocked" and checks == 3:
            result["teamBlockedReasons"] = ["blocked"]
        if case == "early" and checks == 2:
            update("agent_message_chunk", "OK")
        if case == "mixed-error" and checks == 2:
            result["error"] = "never expose"
        if case == "renewed" and checks == 3:
            os.utime(os.environ["GROK_AUTH_PATH"], (1, 1))
    elif method == "session/new":
        assert checks == 1
        assert params == dict(cwd=os.getcwd(), mcpServers=[])
        update("available_commands_update", "", "other-session" if case == "cross-new" else session)
        if case.startswith("model-"):
            notice = dict(sessionId=session, update=dict(sessionUpdate="model_changed",
                          model_id="example", reasoning_effort="high"))
            if case == "model-cross": notice["sessionId"] = "foreign"
            if case == "model-retry": notice["update"]["retry"] = {}
            if case == "model-bad": notice["update"]["model_id"] = {}
            if case != "model-late": emit(method="_x.ai/session_notification", params=notice)
        result = dict(sessionId="invalid/id" if case == "bad-session" else session)
    elif method == "session/prompt":
        assert checks == 2
        assert params == dict(sessionId=session, prompt=[dict(type="text", text="Reply with OK.")])
        if case == "lost":
            sys.exit(0)
        if case == "rpc-error":
            emit(id=key, error=dict(code=-32000, message="never expose errors"))
            continue
        if case == "request":
            emit(id=6789, method="session/request_permission", params={})
        if case == "tool":
            update("tool_call", "never run")
        if case == "retry":
            emit(method="_x.ai/session_notification", params=dict(sessionId=session, retry={}))
        if case == "model-late":
            emit(method="_x.ai/session_notification", params=notice)
        update("agent_thought_chunk", "never expose thoughts")
        update("user_message_chunk", "OK")
        if case != "no-text":
            update("agent_message_chunk", "O", "other-session" if case == "cross" else session)
            update("agent_message_chunk", "K" if case != "extra" else "K and more")
        if case == "wrong-id":
            key += 1
        result = dict(stopReason="cancelled" if case == "cancelled" else "end_turn")
    else:
        sys.exit(2)
    emit(id=key, result=result)
sys.exit(3 if case == "nonzero" else 0)
"""


class GrokTrialTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / ".grok"
        self.home.mkdir(mode=0o700)
        (self.home / "config.toml").touch(mode=0o600)
        (self.home / "auth.json").touch(mode=0o600)
        self.binary = root / "mock-grok"
        self.binary.touch()
        self.journal = root / "frames"
        self.cancel = threading.Event()
        self.guard = Mock(return_value=True)
        self.check = Mock()
        self.observed = Mock(return_value=dict(events=[dict(target=grok.CHAT, result="connected")]))
        self.route = SimpleNamespace(check_before_start=self.check, failure_observations=self.observed,
                                     endpoint="http://agent-monitor:fixture@127.0.0.1:4444")
        self.route.restricted = Mock(return_value=self.route)
        self.start_patch(grok.network_policy, "_Runtime", side_effect=AssertionError("unexpected route"))
        self.settings = self.start_patch(grok.grok_terminal, "_settings", return_value={})
        self.supported = self.start_patch(grok.grok_terminal, "supported", return_value=True)
        self.sandbox = self.start_patch(grok.client_process, "guard_available", return_value=True)
        self.start_patch(Path, "home", return_value=root)
        self.dispatch = Mock(side_effect=self.mark)
        self.start_peer = subprocess.Popen
        self.launch = self.start_patch(subprocess, "Popen", side_effect=self.peer)

    def start_patch(self, target, name, **kwargs):
        change = patch.object(target, name, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def peer(self, command, **kw):
        self.command = command
        self.environment = kw["env"]
        self.work = kw["cwd"]
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(kw["stderr"], subprocess.DEVNULL)
        self.assertTrue(kw["start_new_session"])
        self.child = self.start_peer([sys.executable, "-I", "-S", "-c", PEER,
                                      self.case, str(self.journal), json.dumps(AUTH)], **kw)
        return self.child

    def mark(self):
        with self.journal.open("a") as out:
            out.write('{"method":"dispatch"}\n')

    def invoke(self, case="ok", *, expected=EXPECTED, message=MESSAGE):
        self.case = case
        self.journal.write_text("")
        self.launch.reset_mock()
        self.dispatch.reset_mock()
        result = grok.send(self.binary, self.home, self.route, self.cancel, self.dispatch,
                           expected=expected, guard=self.guard, message=message)
        self.methods = [json.loads(line)["method"] for line in self.journal.read_text().splitlines()]
        self.assertLessEqual(self.launch.call_count, 1)
        self.assertLessEqual(self.dispatch.call_count, 1)
        self.assertLessEqual(self.methods.count("session/prompt"), 1)
        if self.launch.called:
            self.assertIsNotNone(self.child.poll())
            self.assertFalse(self.work.exists())
        self.assertNotIn("never expose", str(result))
        self.assertNotIn("example.org", str(result))
        self.assertNotIn("fixture", str(result))
        self.assertNotIn("attempts", result)
        return result

    def test_one_prompt_after_current_login_in_same_private_child(self):
        self.settings.return_value = dict(mcp_servers={"local": {"enabled": False}})
        result = self.invoke()
        self.assertEqual((result["status"], result["scope"], result["session_id"]),
                         ("completed", "none", "synthetic-session"))
        self.assertEqual(self.methods, ["initialize", "_x.ai/auth/info", "session/new", "_x.ai/auth/info",
                                        "dispatch", "session/prompt", "_x.ai/auth/info"])
        self.assertEqual(self.command[:2], [grok.client_process.MAC_SANDBOX, "-p"])
        self.assertEqual(self.command[3:], [str(self.binary), "--deny", "*", "--no-subagents",
                                            "agent", "--no-leader", "stdio"])
        self.assertIn("(deny network*)", self.command[2])
        self.assertIn('(allow network-outbound (remote ip "localhost:4444"))', self.command[2])
        self.assertNotIn('(allow file-read* (subpath "' + str(self.home) + '"))', self.command[2])
        env = self.environment
        self.assertNotIn("XAI_API_KEY", env)
        self.assertEqual(env["GROK_AUTH_PATH"], str(self.home / "auth.json"))
        self.assertNotEqual(env["GROK_HOME"], str(self.home))
        self.assertEqual(Path(env["GROK_HOME"]).parent, Path(env["HOME"]))
        self.assertFalse(Path(env["GROK_HOME"]).exists())
        self.assertEqual(env["GROK_MEMORY"], "0")
        self.assertEqual(env["GROK_SHARED_DAEMON"], "0")
        self.assertEqual(env["GROK_MAX_RETRIES"], "0")
        self.assertEqual(env["GROK_DISABLE_API_KEY_AUTH"], "1")
        settings = json.loads(env["GROK_CONFIG"])
        self.assertEqual(settings["models"]["max_retries"], 0)
        self.assertGreater(settings["models"]["inference_idle_timeout_secs"], grok.SEND_SECONDS)
        self.assertEqual(env["HTTPS_PROXY"], self.observed.call_args.args[0])
        self.assertRegex(env["HTTPS_PROXY"], r"^http://agent-monitor\.[0-9a-f]{32}:fixture@127\.0\.0\.1:4444$")
        self.assertEqual(self.check.call_count, 3)
        self.route.restricted.assert_called_once_with(grok.ORIGINS)

    def test_confirmed_route_contract_with_local_transport_stubs(self):
        pins = dict(generation=7, strict_origins=True, routes=dict.fromkeys(grok.ORIGINS, "DIRECT"))
        bridge = SimpleNamespace(id="fixture", label="local", secret="fixture", require=Mock(),
                                 server=SimpleNamespace(server_port=4444), observe=Mock(return_value={
                                     "events": [dict(target=grok.CHAT, result="connected")], "generation": 7}))
        preview = self.start_patch(client_network, "observe_preview", return_value=(pins, None))
        self.route = client_network.ConfirmedRoute(bridge, pins)
        self.assertEqual(self.invoke()["status"], "completed")
        self.assertEqual(preview.call_count, 3)
        self.assertEqual(bridge.observe.call_args.kwargs["origins"], grok.ORIGINS)
        self.assertIn("agent-monitor." + bridge.observe.call_args.args[0] + ":", self.environment["HTTPS_PROXY"])
        self.route = client_network.ConfirmedRoute(bridge, dict(pins, routes={grok.CHAT: "DIRECT"}))
        self.assertEqual(self.invoke()["status"], "not_sent")
        self.launch.assert_not_called()

    def test_sandbox_excludes_user_mcp_and_hooks_at_startup(self):
        self.settings.return_value = dict(
            mcp_servers=dict(private_local=dict(command="custom-launcher", enabled=True),
                             private_remote=dict(url="https://example.invalid", enabled=True)),
            ui=dict(notifications=dict(hooks=[dict(command="custom-hook")]),
                    status_line=dict(command="custom-status")))
        self.assertEqual(self.invoke()["status"], "completed")
        sandbox = self.command[2]
        config = str(self.home / "config.toml")
        self.assertIn(f'(deny file-read* file-write* (literal "{config}"))', sandbox)
        self.assertEqual(sandbox.count(config), 1)
        self.assertNotIn(f'(allow file-read* (subpath "{self.home}"))', sandbox)
        self.assertIn(f'(literal "{self.home / "auth.json"}")', sandbox)
        self.assertIn("(deny process-exec)", sandbox)
        self.assertNotIn("mcp_servers", json.loads(self.environment["GROK_CONFIG"]))
        for name in ("private_local", "private_remote", "custom-launcher", "example.invalid",
                     "custom-hook", "custom-status"):
            self.assertNotIn(name, str(self.command) + str(self.environment) + self.journal.read_text())
        for key in ("CLAUDE_MCPS_ENABLED", "CURSOR_MCPS_ENABLED", "MANAGED_MCPS_ENABLED",
                    "MANAGED_MCP_GATEWAY_TOOLS_ENABLED", "CLAUDE_HOOKS_ENABLED", "CURSOR_HOOKS_ENABLED"):
            self.assertEqual(self.environment["GROK_" + key], "0")

    def test_unsafe_or_unconfirmed_preflight_never_starts(self):
        for attr in (self.supported, self.guard, self.sandbox):
            attr.return_value = False
            self.assertEqual(self.invoke()["status"], "not_sent")
            self.launch.assert_not_called()
            attr.return_value = True
        self.assertEqual(self.invoke(expected=None)["status"], "not_sent")
        self.launch.assert_not_called()
        self.assertEqual(self.invoke(message="different")["status"], "not_sent")
        self.launch.assert_not_called()
        for settings in (dict(mcp_servers=["invalid"]), dict(model=dict(other=dict(base_url="invalid")))):
            self.settings.return_value = settings
            result = self.invoke()
            self.assertEqual(result["status"], "not_sent")
            self.launch.assert_not_called()
        self.settings.return_value = {}
        for name in ("restricted", "failure_observations", "endpoint"):
            with patch.object(self.route, name, None):
                self.assertEqual(self.invoke()["status"], "not_sent")
                self.launch.assert_not_called()
        self.cancel.set()
        self.assertEqual(self.invoke()["status"], "not_sent")
        self.launch.assert_not_called()

    def test_initial_model_notice_must_match_session_and_precede_the_turn(self):
        for case in ("model-cross", "model-retry", "model-bad"):
            with self.subTest(case=case):
                self.assertEqual(self.invoke(case)["status"], "not_sent")
                self.dispatch.assert_not_called()
        self.assertEqual(self.invoke("model-late")["status"], "unknown")
        self.assertEqual(self.invoke("model-start")["status"], "completed")

    def test_change_before_commit_never_dispatches(self):
        for case in ("new-user", "new-team", "changed-method", "bad-session", "early", "cross-new", "mixed-error"):
            with self.subTest(case=case):
                result = self.invoke(case)
                self.assertEqual((result["status"], result["scope"]), ("not_sent", "none"))
                self.dispatch.assert_not_called()
                self.assertNotIn("session/prompt", self.methods)
                if case in ("new-user", "new-team", "changed-method"):
                    self.assertTrue(result["revoke"] and result["reconnect"])
        self.check.side_effect = [None, grok.NetworkError("never expose")]
        self.assertEqual(self.invoke()["status"], "not_sent")
        self.dispatch.assert_not_called()

    def test_guard_and_cancel_rechecked_after_durable_marker(self):
        self.dispatch.side_effect = lambda: setattr(self.guard, "return_value", False)
        result = self.invoke()
        self.assertTrue(result["revoke"] and result["reconnect"])
        self.assertEqual(result["status"], "not_sent")
        self.assertNotIn("session/prompt", self.methods)
        self.guard.return_value = True
        self.dispatch.side_effect = lambda: setattr(self.guard, "side_effect", OSError("never expose"))
        self.assertEqual(self.invoke()["status"], "not_sent")
        self.assertNotIn("session/prompt", self.methods)
        self.guard.side_effect = None
        for action in (OSError("never expose"), self.cancel.set):
            self.dispatch.side_effect = action
            self.assertEqual(self.invoke()["status"], "not_sent")
            self.assertNotIn("session/prompt", self.methods)

    def test_uncertain_write_is_never_retried(self):
        self.dispatch.side_effect = lambda: self.child.stdin.close()
        result = self.invoke()
        self.assertEqual((result["status"], result["scope"]), ("unknown", "shared"))
        self.dispatch.assert_called_once_with()
        self.assertNotIn("session/prompt", self.methods)

    def test_unconfirmed_response_never_replays(self):
        for case in ("lost", "rpc-error", "request", "tool", "retry", "no-text", "cross", "extra",
                     "wrong-id", "cancelled", "nonzero", "new-email", "blocked", "renewed"):
            with self.subTest(case=case):
                result = self.invoke(case)
                self.assertEqual((result["status"], result["scope"]), ("unknown", "shared"))
                self.assertEqual(self.methods.count("session/prompt"), 1)
                if case in ("new-email", "blocked", "renewed"):
                    self.assertTrue(result["revoke"] and result["reconnect"])

    def test_exit_and_reply_do_not_prove_the_route_or_login(self):
        chat = dict(target=grok.CHAT, result="connected")
        for events in ([], [dict(chat, target="https://wrong.invalid")],
                       [chat, dict(chat, result="failed")], [chat, dict(chat, target="https://wrong.invalid")]):
            self.observed.return_value = dict(events=events)
            self.assertEqual(self.invoke()["status"], "unknown")
        self.observed.return_value = dict(events=[chat])
        self.check.side_effect = [None, None, grok.NetworkError("never expose")]
        self.assertEqual(self.invoke()["status"], "unknown")
        self.check.side_effect = None
        self.observed.side_effect = lambda *a, **kw: self.cancel.set() or dict(events=[chat])
        self.assertEqual(self.invoke()["status"], "unknown")
        self.cancel.clear()
        self.observed.side_effect = lambda *a, **kw: setattr(self.guard, "return_value", False) or dict(events=[chat])
        result = self.invoke()
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["revoke"] and result["reconnect"])
