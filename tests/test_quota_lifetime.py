import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from agent_monitor.runtime import process_identity

ROOT = Path(__file__).resolve().parents[1]
PARENT = r"""
import os, subprocess, sys
sys.path.insert(0, sys.argv[1])
os.environ['AGENT_MONITOR_PROXY_INTERNAL'] = 'http://agent-monitor:synthetic-test-capability@127.0.0.1:9'
from agent_monitor.quota import quota_refresh as qr
from parsers.accounts import Account
qr.ROOT = qr.Path(os.environ['LIFETIME_TEST_ROOT'])
qr.TIMEOUT = 1.5 if os.environ['LIFETIME_TEST_MODE'] in ('deadline', 'delayed_start') else 5
real = subprocess.Popen
def spawn(command, **kwargs):
    module_index = command.index('agent_monitor.quota.quota_refresh')
    command[1:module_index + 1] = [sys.argv[1] + '/tests/fixtures/quota_lifetime_reader.py']
    return real(command, **kwargs)
qr.subprocess.Popen = spawn
try:
    value = qr.load_rate_limits('codex', Account('synthetic'))
    print(value.five_hour_pct, flush=True)
except qr.RefreshError:
    print('failed', flush=True)
"""


class QuotaLifetimeTests(unittest.TestCase):
    def test_parent_alive_dead_and_deadline(self):
        self.assertIsNotNone(process_identity.identity(os.getpid()))
        for mode in ('normal', 'parent_dead', 'deadline', 'delayed_start', 'stuck_cleanup'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = dict(os.environ, HOME=directory, CODEX_HOME=str(root / '.codex'),
                           LIFETIME_TEST_ROOT=directory, LIFETIME_TEST_MODE=mode, PYTHONDONTWRITEBYTECODE='1')
                parent = subprocess.Popen([sys.executable, '-c', PARENT, str(ROOT)], env=env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    end = time.monotonic() + 4
                    while not (root / 'pids.json').exists() and parent.poll() is None and time.monotonic() < end:
                        time.sleep(.01)
                    self.assertTrue((root / 'pids.json').exists(), 'reader did not reach synthetic helper')
                    child_pid, helper_pid = json.loads((root / 'pids.json').read_text())
                    if mode in ('parent_dead', 'stuck_cleanup'):
                        parent.kill()
                    output, _ = parent.communicate(timeout=6)
                    if mode == "delayed_start":
                        # The wait is computed between guard entry and select, from the parent's deadline.
                        at_select, timeout, at_entry = json.loads((root / 'reader-wait.json').read_text())
                        self.assertGreaterEqual(timeout, at_select)
                        self.assertLessEqual(timeout, at_entry)
                    end = time.monotonic() + 4
                    while not (root / 'helper-reaped').exists() and time.monotonic() < end:
                        time.sleep(.01)
                    if mode != 'stuck_cleanup':
                        self.assertTrue((root / 'helper-reaped').exists(), 'helper was not reaped by reader')
                    # Native process identity works inside the network-denied
                    # sandbox and distinguishes orphan zombies from live work.
                    for pid in (child_pid, helper_pid):
                        end = time.monotonic() + 3
                        while time.monotonic() < end:
                            state = process_identity.identity(pid)
                            if state is None:
                                break
                            time.sleep(.01)
                        self.assertIsNone(state, 'owned descendant still running')
                    if mode == 'normal':
                        self.assertEqual(output.strip(), '12')
                    elif mode in ('deadline', 'delayed_start'):
                        self.assertEqual(output.strip(), 'failed')
                        state = json.loads((root / 'state/upstream_controls/codex.json').read_text())
                        self.assertEqual(state['pause']['failure']['kind'], 'timeout')
                        self.assertEqual(state['pause']['failure']['stage'], 'child_result')
                finally:
                    if parent.poll() is None:
                        parent.kill()
                    parent.communicate(timeout=3)
