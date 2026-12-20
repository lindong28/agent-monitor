from agent_monitor import collection
from component_fixtures import reset_collection
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agent_monitor import http_server as server
from agent_monitor import diagnostics
from agent_monitor.snapshots import sync_process


ROOT = Path(__file__).resolve().parents[1]


class SyncProcessTests(unittest.TestCase):
    def setUp(self):
        self.popen = subprocess.Popen
        reset_collection()
        self.addCleanup(reset_collection)

    def launch_fixture(self, body, *args, **kwargs):
        script = "import sys;sys.path.insert(0,%r)\n" % str(ROOT) + body
        return self.popen([sys.executable, "-c", script], **kwargs)

    def test_real_worker_progress_and_results_keep_generation_leases_in_child(self):
        body = '''
from types import SimpleNamespace
from agent_monitor.snapshots import sync; from agent_monitor.snapshots import sync_process
def collect(**kwargs):
    first = sync.SyncResult(generation=SimpleNamespace(close=lambda: None))
    last = sync.SyncResult(error="source unavailable")
    kwargs['on_statistics']('fast', first)
    kwargs['on_complete']('fast', first)
    kwargs['on_complete']('slow', last)
    return {'fast':first, 'slow':last}
sync.sync_all = collect
sync_process._worker()
'''
        events = []
        with mock.patch("agent_monitor.snapshots.sync_process.subprocess.Popen", side_effect=lambda *a, **k: self.launch_fixture(body, *a, **k)):
            results = sync_process.sync_all(
                on_statistics=lambda name, result: events.append(("statistics", name, result)),
                on_complete=lambda name, result: events.append(("complete", name, result)))
        self.assertEqual([(kind, name) for kind, name, _ in events],
                         [("statistics", "fast"), ("complete", "fast"), ("complete", "slow")])
        self.assertEqual(results, {"fast": sync_process.Outcome(True),
                                   "slow": sync_process.Outcome(False, "source unavailable")})
        self.assertEqual(collection.normalize_sync_outcomes(results, ("fast", "slow"))["fast"],
                         {"kind": "success", "generation": None, "reason": None})
        self.assertFalse(sync_process._active)

    def test_protocol_failures_never_become_success(self):
        for output, code in (([], 0), ([{"phase": "result", "results": {}}], 7),
                             ([{"phase": "result", "results": {"lost": {"success": True, "error": None}}}], 0),
                             ([{"phase": "complete", "machine": "bad", "outcome": {"success": True, "error": "failure"}}], 0)):
            with self.subTest(output=output, exit=code):
                body = "import json\nsys.stdin.readline()\n"
                body += "\n".join("print(%r,flush=True)" % json.dumps(item) for item in output)
                body += "\nsys.exit(%d)\n" % code
                with mock.patch("agent_monitor.snapshots.sync_process.subprocess.Popen", side_effect=lambda *a, **k: self.launch_fixture(body, *a, **k)):
                    with self.assertRaises((ValueError, RuntimeError)):
                        sync_process.sync_all()
                self.assertFalse(sync_process._active)

    def test_machine_failure_remains_in_diagnostic_journal_after_success(self):
        body = '''
from types import SimpleNamespace
from agent_monitor.snapshots import sync, sync_process
import subprocess, time
sync.load_machine_config = lambda *a, **k: SimpleNamespace(machines=[
    SimpleNamespace(name="first"), SimpleNamespace(name="second")])
def collect(machine, **kwargs):
    if kwargs["quota_refresh"]:
        def fail(command, **options):
            if machine.name == "first":
                raise subprocess.CalledProcessError(23, command, stderr="private stderr and account")
            raise subprocess.TimeoutExpired(command, 42, stderr="private stderr and account")
        sync._run(fail, ["private argv"], time.monotonic() + 60,
                  stage="transfer" if machine.name == "first" else "remote_prepare")
    return SimpleNamespace(close=lambda: None)
sync.sync_machine = collect
sync_process._worker()
'''
        with tempfile.TemporaryDirectory() as folder:
            monitor = diagnostics.Monitor()
            monitor.path = Path(folder)
            self.addCleanup(monitor.close)
            with mock.patch.object(diagnostics, "monitor", monitor), mock.patch.object(
                    sync_process.subprocess, "Popen", side_effect=lambda *a, **k: self.launch_fixture(body, *a, **k)):
                for fail in (True, False):
                    sync_process.sync_all(quota_refresh=fail, on_complete=server.COLLECTION.machine_completed)
                    observations = server.COLLECTION.snapshot()["observations"]
                    for name, stage in (("first", "transfer"), ("second", "remote_prepare")):
                        self.assertEqual(observations[name].get("failure_stage"), stage if fail else None)
                    monitor.tick()
            raw = (monitor.path / "events.jsonl").read_text()
            failures = [row for line in raw.splitlines() if (row := json.loads(line))["kind"] == "snapshot_sync_failure"]
            self.assertEqual(len(failures), 2)
            facts = {row["machine"]: row["failure"] for row in failures}
            self.assertEqual(facts["first"]["stage"], "transfer")
            self.assertEqual(facts["first"]["returncode"], 23)
            self.assertEqual(facts["second"]["stage"], "remote_prepare")
            self.assertEqual(facts["second"]["timeout_seconds"], 42)
            self.assertTrue(any(frame["file"] == "sync.py" for frame in facts["first"]["frames"]))
            self.assertNotIn("private stderr", raw)
            self.assertNotIn("private argv", raw)
            self.assertTrue(all(row["last_attempt_outcome"] == "success"
                                for row in server.COLLECTION.snapshot()["observations"].values()))

    def test_parent_eof_stops_worker_when_parent_instance_disappears(self):
        # A separate watchdog thread cannot run while a C extension holds GIL.
        # Use a normal sleeping worker here; the supervisor test below exercises
        # explicit shutdown for the GIL-holding case.
        body = '''
from agent_monitor.snapshots import sync; from agent_monitor.snapshots import sync_process; import time
def collect(**kwargs):
    print('ready', file=sys.stderr, flush=True)
    time.sleep(30)
sync.sync_all=collect
sync_process._worker()
'''
        p = self.launch_fixture(body, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            p.stdin.write('{}\n'); p.stdin.flush()
            self.assertEqual(p.stderr.readline().strip(), 'ready')
            p.stdin.close()
            self.assertEqual(p.wait(timeout=3), -signal.SIGTERM)
        finally:
            if p.poll() is None:
                sync_process._stop(p)
            p.stdout.close(); p.stderr.close()

    def test_shutdown_reaps_worker_and_prevents_a_followup_spawn(self):
        body = "import ctypes\nsys.stdin.readline()\nprint('ready',flush=True)\nctypes.PyDLL(None).sleep(30)\n"
        p = self.launch_fixture(body, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            p.stdin.write('{}\n'); p.stdin.flush()
            self.assertEqual(p.stdout.readline().strip(), 'ready')
            with sync_process._lock:
                sync_process._active.add(p)
            sync_process.shutdown()
            self.assertIsNotNone(p.poll())
            with self.assertRaisesRegex(RuntimeError, 'shutting down'):
                sync_process.sync_all()
        finally:
            if p.poll() is None:
                sync_process._stop(p)
            p.stdin.close(); p.stdout.close()
            with sync_process._lock:
                sync_process._active.discard(p)
                sync_process._stopping = False

    def test_hub_progress_and_account_memory_remain_in_parent(self):
        server.COLLECTION._state.update(running=True, round_quota_refresh=True, round_refresh=1,
                                 refresh_requested=1, pending_machines=("fast", "slow"),
                                 statistics_pending=("fast", "slow"), phase="statistics")
        def collect(**kwargs):
            self.assertFalse(kwargs['progressive'])
            self.assertFalse(kwargs['quota_refresh'])
            ok, fail = sync_process.Outcome(True), sync_process.Outcome(False, 'offline')
            kwargs['on_statistics']('fast', ok)
            self.assertIn('fast', server.COLLECTION._state['pending_machines'])
            self.assertNotIn('fast', server.COLLECTION._state['statistics_pending'])
            kwargs['on_complete']('fast', ok)
            kwargs['on_complete']('slow', fail)
            return {'fast':ok, 'slow':fail}
        with mock.patch('agent_monitor.http_server.hub.enabled', return_value=True),\
             mock.patch('agent_monitor.collection.sync_process.sync_all', side_effect=collect),\
             mock.patch('agent_monitor.http_server.COLLECTION.remember_accounts') as remember:
            server.COLLECTION.run_round(('fast', 'slow'))
        remember.assert_called_once_with()
        self.assertEqual(server.COLLECTION._state['refresh_completed'], 1)
        self.assertFalse(server.COLLECTION._state['running'])
        self.assertEqual(server.COLLECTION._state['observations']['fast']['last_attempt_outcome'], 'success')
        self.assertEqual(server.COLLECTION._state['observations']['slow']['last_attempt_outcome'], 'failure')
        self.assertEqual(server.COLLECTION._state['observations']['slow']['reason'], 'offline')

    def test_reexec_waits_for_sync_shutdown(self):
        events = []
        # The mocked exec returns, so never shut down the next test's shared managers.
        with tempfile.TemporaryDirectory() as folder,\
             mock.patch.object(server.COLLECTION, "quota_refresh", server.quota_sync.Manager(Path(folder) / "quota.json")),\
             mock.patch.object(server.client_network.hub, "close"),\
             mock.patch('agent_monitor.http_server.threading.Timer') as timer,\
             mock.patch('agent_monitor.http_server.codex_accounts.manager.close', side_effect=lambda: events.append('accounts')),\
             mock.patch('agent_monitor.collection.sync_process.shutdown', side_effect=lambda: events.append('shutdown')),\
             mock.patch('agent_monitor.http_server.os.execv', side_effect=lambda *args: events.append('exec')):
            server._schedule_reexec(mock.MagicMock())
            timer.call_args.args[1]()
        self.assertEqual(events, ['accounts', 'shutdown', 'exec'])

    def test_reexec_does_not_discard_unfinished_account_cleanup(self):
        with mock.patch('agent_monitor.http_server.threading.Timer') as timer,\
             mock.patch('agent_monitor.http_server.codex_accounts.manager.close', side_effect=RuntimeError('not reaped')),\
             mock.patch('agent_monitor.http_server.os.execv') as execute:
            server._schedule_reexec(mock.MagicMock())
            with self.assertRaises(RuntimeError):
                timer.call_args.args[1]()
        execute.assert_not_called()
