"""Private PTY and actual status callback; no agy, keychain, network or desktop."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_monitor.accounts import agy_native as native, client_runtime


SESSION = "bc4e0662-9ae2-480f-8de0-714da02db820"
EMAIL = "developer@example.test"

# A disposable CLI peer. Exercise the real PTY helper, callback subprocess,
# status datagrams, new transcript and shutdown. Never run the sandbox argv.
PEER = r"""
import json, os, pathlib, shlex, signal, subprocess, sys, tty
signal.alarm(6)
tty.setraw(0)
mode, log, sid, email, *args = sys.argv[1:]
def record(text):
    with open(log, 'a') as file: print(text, file=file)
def read_input():
    data = bytearray()
    while True:
        ch = os.read(0, 1)
        if not ch or ch == b'\x03':
            if data: record('partial')
            return False
        data.extend(ch)
        if ch == b'\r':
            record('message ' + data[:-1].decode('ascii'))
            return True
record('started')
assert args[:2] == ['--no-server', '--settings'] and len(args) == 3
settings = json.loads(args[2])
assert settings['trustedWorkspaces'] == [os.getcwd()] and not os.listdir()
assert settings['toolPermission'] == 'request-review' and not settings['allowNonWorkspaceAccess']
perms = settings['permissions']
assert not perms['allow'] and not perms['ask']
assert set(perms['deny']) == {x+'(*)' for x in ('read_file','write_file','command','read_url','execute_url','mcp')}
assert os.environ['BROWSER'] == '/usr/bin/false' and 'SYNTHETIC_PRIVATE' not in os.environ
assert os.environ['HTTPS_PROXY'] == os.environ['AGENT_MONITOR_PROXY_INTERNAL']
home = pathlib.Path.home() / '.gemini/antigravity-cli'
assert not list(home.iterdir())
transcript = home / 'brain' / sid / '.system_generated/logs/transcript.jsonl'
def report(who, **values):
    data = json.dumps(dict(email=who, **values)).encode()
    subprocess.run(shlex.split(settings['statusLine']['command']), input=data, check=True,
                   start_new_session=(mode == 'foreign'), timeout=2)
os.write(1,b'\x1b[6n')
assert os.read(0,99) == b'\x1b[1;1R'
record('status')
if mode == 'prior':
    transcript.parent.mkdir(parents=True)
    transcript.write_text('prior')
if mode == 'hidden_session':
    report(None, session_id=sid)
if mode == 'missing':
    report(None)
    sys.exit(0)
report('other@example.test' if mode == 'mismatch' else email.upper(),
       session_id=sid if mode == 'resumed' else '')
if not read_input():
    sys.exit(0)
os.write(1, b'Reply with OK.\r\nOK\r\nprivate diagnostic')
if mode == 'lost':
    sys.exit(0)
record('after')
if mode == 'switch':
    report('other@example.test', session_id=sid)
    read_input()
    sys.exit(0)
prompt = dict(step_index=0, type='USER_INPUT', content='Reply with OK.')
reply = dict(step_index=1, type='PLANNER_RESPONSE', status='DONE', content='OK',
             thinking='private reasoning', input_tokens=10, output_tokens=2)
rows = [prompt, reply]
if mode == 'wrong': reply['content'] = 'Not OK'
if mode == 'prompt': prompt['content'] = 'other'
if mode == 'tools': reply['tool_calls'] = [{'x': 'untrusted'}]
if mode == 'extra': rows.append(reply)
if mode == 'incomplete': reply['status'] = 'RUNNING'
if mode == 'bad_index': reply['step_index'] = True
if mode == 'unrelated': reply['conversation_id'] = 'other'
transcript.parent.mkdir(parents=True)
body = ''.join(json.dumps(row)+'\n' for row in rows)
if mode == 'link':
    source = home / 'unrelated'
    source.write_text(body)
    transcript.symlink_to(source)
else:
    transcript.write_text(body)
report(email, session_id=sid, conversation_id='other' if mode == 'mixed' else sid,
       transcript_path='/wrong' if mode == 'other_path' else str(transcript))
if mode == 'incomplete':
    sys.exit(0)
while read_input():
    pass
if mode == 'late_switch':
    report('other@example.test', session_id=sid)
if mode == 'late_malformed':
    subprocess.run(shlex.split(settings['statusLine']['command']), input=b'{"email":"","email":""}',
                   check=True, timeout=2)
if mode == 'late_extra':
    transcript.write_text(body + json.dumps(reply) + '\n')
record('stopped')
sys.exit(1 if mode == 'error_exit' else 0)
"""


class Route:
    endpoint = "http://agent-monitor:fixture@127.0.0.1:12345"

    def __init__(self, mode):
        self.mode = mode
        self.checks = 0
        self.observed = []

    def check_before_start(self):
        self.checks += 1
        if (self.mode, self.checks) in {("early_route", 2), ("late_route", 3)}:
            raise RuntimeError("private diagnostic")

    def failure_observations(self, endpoint, *, deadline):
        self.observed.append(endpoint)
        connected = native.REQUIRED
        if (self.mode, len(self.observed)) in {("early_loss", 1), ("late_loss", 2)}:
            connected = {native.USERINFO}
        return {"events": [{"target": origin, "result": "connected"} for origin in connected]}


@unittest.skipUnless(os.name == "posix", "needs a private terminal")
class SendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.home = self.folder / ".gemini/antigravity-cli"
        self.home.mkdir(parents=True)
        (self.home / "settings.json").write_text('{"hooks":"do not run"}')
        self.binary = self.folder / "agy"
        self.binary.write_bytes(b"fake")
        for ctx in (patch.dict(os.environ, HOME=str(self.folder), SYNTHETIC_PRIVATE="test"),
                    patch.object(native.client_process, "guard_available", return_value=True)):
            ctx.start()
            self.addCleanup(ctx.stop)

    def run_turn(self, mode, **kwargs):
        self.log = self.folder / mode
        self.log.write_text("")
        self.route = Route(mode)
        cancel = threading.Event()
        if mode == "cancelled":
            cancel.set()
        real_start = native._start

        def start(cmd, env, wd, slave):
            self.policy = cmd[2]
            self.private_home = Path(env["HOME"])
            peer = [sys.executable, "-ISB", "-c", PEER, mode, str(self.log), SESSION, EMAIL, *cmd[4:]]
            return real_start(peer, env, wd, slave)

        def dispatch():
            with self.log.open("a") as file:
                print("dispatch", file=file)
            if mode == "dispatch_failure":
                raise OSError("private diagnostic")
            if mode == "cancel_at_dispatch":
                cancel.set()
            if mode == "replaced":
                self.binary.write_bytes(b"other")

        def guard():
            lines = self.log.read_text().splitlines()
            if mode == "late_cancel" and "after" in lines:
                cancel.set()
            return not (mode == "initial_guard" or (mode == "early_guard" and "status" in lines)
                        or (mode == "late_guard" and "after" in lines))

        build = (patch.object(native, "BUILD", hashlib.sha256(b"fake").hexdigest()) if mode == "replaced"
                 else patch.object(native, "supported", return_value=mode != "unsupported"))
        with build, patch.object(native, "_start", side_effect=start), patch.object(native, "_terminal", self.terminal):
            result = native.send(self.binary, self.home, self.route, cancel, dispatch,
                                 expected=kwargs.get("expected", EMAIL), guard=guard,
                                 message=kwargs.get("message", client_runtime.MESSAGE))
        self.lines = self.log.read_text().splitlines()
        self.messages = [line for line in self.lines if line.startswith("message ")]
        self.assertNotIn("private", str(result))
        self.assertNotIn("@", str(result))
        self.assertNotIn("fixture", str(result))
        self.assertNotIn("attempts", result)
        return result

    original = staticmethod(native._terminal)

    @contextmanager
    def terminal(self, *args, **kwargs):
        with self.original(*args, **kwargs) as staged:
            if self.route.mode == "short":
                stream = staged[3]
                write = stream.write
                stream.write = lambda value: write(value[:1])
            yield staged

    def test_reply_belongs_to_one_new_session(self):
        result = self.run_turn("ok")
        self.assertEqual(self.lines, ["started", "status", "dispatch", "message Reply with OK.", "after", "stopped"])
        self.assertEqual(result, {"status": "completed", "scope": "none", "session_id": SESSION,
                                  "usage": {"input_tokens": 10, "output_tokens": 2}})
        self.assertEqual(self.route.checks, 3)
        self.assertEqual(len(self.route.observed), 2)
        self.assertEqual(*self.route.observed)
        self.assertNotEqual(self.route.endpoint, self.route.observed[0])
        self.assertNotIn(str(self.home), self.policy)
        self.assertIn('(deny network*)', self.policy)
        self.assertIn('(deny process-exec)', self.policy)
        self.assertIn('com.apple.SecurityAgent', self.policy)
        self.assertFalse(self.private_home.exists())
        self.assertEqual([f.name for f in self.home.iterdir()], ["settings.json"])

    def test_no_child_without_local_admission(self):
        for mode, kwargs in [("unsupported", {}), ("cancelled", {}), ("initial_guard", {}),
                             ("missing_login", {"expected": ""}), ("extra_line", {"message": "a\rb"})]:
            with self.subTest(mode=mode):
                self.assertEqual(self.run_turn(mode, **kwargs)["status"], "not_sent")
                self.assertEqual(self.lines, [])

    @unittest.skipUnless(sys.version_info >= (3, 11), "verified build checks require Python 3.11+")
    def test_replaced_binary_after_journaling_never_receives_input(self):
        self.assertEqual(self.run_turn("replaced")["status"], "not_sent")
        self.assertEqual(self.lines, ["started", "status", "dispatch"])

    def test_original_quota_callback_keeps_its_separate_home_and_payload(self):
        (self.home / "settings.json").write_text("{}")
        with native._terminal(self.binary, self.home, Route("quota"), threading.Event()) as staged:
            cmd, env, _, _, _, channel = staged
            self.assertEqual(Path(env["HOME"]), self.folder)
            settings = json.loads(cmd[-1])
            self.assertNotIn("permissions", settings)
            payload = {"email": EMAIL, "session_id": SESSION, "quota": {"g": {"remaining_fraction": .3}}}
            subprocess.run(shlex.split(settings["statusLine"]["command"]), env=env, check=True,
                           input=json.dumps(payload).encode(), timeout=3)
            self.assertEqual(json.loads(channel.recv(65535)), {"email": EMAIL, "quota": payload["quota"]})

    def test_identity_check_is_not_dispatch(self):
        for mode in ("missing", "mismatch", "foreign", "resumed", "prior", "hidden_session",
                     "early_guard", "early_route", "early_loss"):
            with self.subTest(mode=mode):
                result = self.run_turn(mode)
                self.assertEqual(result["status"], "not_sent")
                self.assertEqual(self.lines, ["started", "status"])
                if mode in ("mismatch", "early_guard"):
                    self.assertTrue(result["revoke"] and result["reconnect"])
                    self.assertEqual(result["scope"], "account")

    def test_failed_journal_prevents_the_write(self):
        for mode in ("dispatch_failure", "cancel_at_dispatch"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_turn(mode)["status"], "not_sent")
                self.assertEqual(self.lines, ["started", "status", "dispatch"])

    def test_short_write_is_unknown_and_never_retried(self):
        self.assertEqual(self.run_turn("short")["status"], "unknown")
        self.assertEqual(self.lines, ["started", "status", "dispatch", "partial"])

    def test_screen_text_exit_and_partial_receipts_do_not_settle_a_send(self):
        for mode in ("wrong", "prompt", "tools", "extra", "late_extra", "incomplete", "bad_index",
                     "link", "lost", "mixed", "unrelated", "other_path", "error_exit", "late_malformed"):
            with self.subTest(mode=mode):
                result = self.run_turn(mode)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(self.lines.count("dispatch"), 1)
                self.assertEqual(self.messages, ["message Reply with OK."])
                self.assertNotIn("session_id", result)

    def test_after_submission_recheck_identity_and_route_without_replay(self):
        for mode in ("late_cancel", "late_route", "late_loss", "late_guard", "switch", "late_switch"):
            with self.subTest(mode=mode):
                result = self.run_turn(mode)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(self.lines.count("dispatch"), 1)
                self.assertEqual(self.messages, ["message Reply with OK."])
                self.assertIn("after", self.lines)
                if mode in ("late_guard", "switch", "late_switch"):
                    self.assertTrue(result["revoke"] and result["reconnect"])
                    self.assertEqual(result["scope"], "account")
                else:
                    self.assertEqual(result["scope"], "shared")
