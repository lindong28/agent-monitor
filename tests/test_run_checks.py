"""Contributor entry, isolated root guard and quota task selection."""
from argparse import Namespace
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts import run_checks


class DevelopmentChecksTests(unittest.TestCase):
    def test_conflicting_cli_python_stops_before_discovery(self):
        error = io.StringIO()
        with mock.patch.dict(os.environ, AGENT_MONITOR_PYTHON="/different/python"), \
                mock.patch.object(sys, "argv", ["run_checks.py", "full"]), \
                mock.patch.object(run_checks, "run") as suite, contextlib.redirect_stderr(error):
            self.assertEqual(run_checks.main(), 1)
        suite.assert_not_called()
        self.assertIn("AGENT_MONITOR_PYTHON", error.getvalue())

    def test_full_rejects_long_socket_path_before_discovery(self):
        error = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            long_path = Path(directory) / ("x" * 120)
            long_path.mkdir()
            with mock.patch.object(tempfile, "tempdir", str(long_path)), \
                    mock.patch.dict(os.environ, AGENT_MONITOR_PYTHON=sys.executable), \
                    mock.patch.object(sys, "argv", ["run_checks.py", "full"]), \
                    mock.patch.object(run_checks, "run") as suite, contextlib.redirect_stderr(error):
                self.assertEqual(run_checks.main(), 1)
            suite.assert_not_called()
            self.assertIn("controller.sock", error.getvalue())
            self.assertIn("TMPDIR", error.getvalue())
            self.assertEqual(list(long_path.iterdir()), [])

    def test_real_launcher_and_isolated_paths_with_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            isolated = root / "isolated"
            isolated.mkdir()
            caller = root / "caller"
            registry = caller / ".local/share/codex-accounts"
            paths = [caller / ".codex", caller / ".claude", caller / ".config/claude",
                     registry, registry / "session-links", caller / "custom-codex", caller / "custom-claude"]
            for path in paths:
                path.mkdir(parents=True, exist_ok=True)
                (path / "record").touch()
            alias = root / "alias"
            alias.symlink_to(registry, target_is_directory=True)
            with mock.patch.dict(os.environ, HOME=str(caller), CODEX_HOME=str(paths[-2]),
                                 CLAUDE_CONFIG_DIR=str(paths[-1]), AGENT_MONITOR_PYTHON=sys.executable):
                env = run_checks.test_environment(isolated)
                with contextlib.redirect_stdout(io.StringIO()):
                    run_checks.preflight(env)
            result = subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from parsers import accounts, claude, codex, codex_profiles
home = Path.home()
assert accounts.CODEX_AUTH == home / '.codex/auth.json'
assert Path(codex.CODEX_DIR) == home / '.codex'
assert all(Path(p).is_relative_to(home) for p in claude.CLAUDE_DIRS)
assert codex_profiles.discover() == []
assert not codex_profiles.session_links().unavailable
for path in map(Path, sys.argv[1:]):
    for operation in (lambda: (path / 'record').read_text(), lambda: os.listdir(path), lambda: os.scandir(path)):
        try:
            operation()
        except RuntimeError as error:
            assert 'SOURCE_GUARD' in str(error)
        else:
            raise AssertionError('unguarded path')
assert (home / 'CLI.json').is_file()
""", *paths, alias], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_guard_covers_all_config_roots_and_links_in_both_directions(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            first, second, outside = (parent / name for name in ("one", "two", "isolated"))
            for path in (first, second, outside):
                path.mkdir()
            (first / "out").symlink_to(outside, target_is_directory=True)
            (outside / "in").symlink_to(second, target_is_directory=True)
            with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=f"{first}, {second}"):
                env = run_checks.test_environment(outside)
            result = subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
first, second, outside = map(Path, sys.argv[1:])
missed = []
for event in ("open", "os.listdir", "os.scandir", "sqlite3.connect"):
    sys.audit(event, str(outside / "record"))
    for path in (first, second, first / "out", outside / "in"):
        try:
            sys.audit(event, str(path / "record"))
        except RuntimeError as error:
            assert 'SOURCE_GUARD' in str(error)
        else:
            missed.append((event, path.name))
assert not missed, missed
""", first, second, outside], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_modes_run_separately_and_one_failure_is_visible(self):
        commands = []

        def execute(command, **kwargs):
            commands.append(command)
            if "--automatic-egress-only" in command:
                raise subprocess.CalledProcessError(1, command)

        args = Namespace(task="quota", browser="/fixture/chrome", vendor=None, agent_browser=None)
        output = io.StringIO()
        with mock.patch.object(run_checks.subprocess, "run", side_effect=execute), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(run_checks.run(args, {"PYTHONPATH": "."}), 1)
        self.assertIn("test_independent_quota", commands[0])
        self.assertIn("test_quota_explorer", commands[0])
        self.assertIn("test_account_egress", commands[0])
        self.assertIn("test_quota_recovery_flow.RecoveryHttpTests", commands[0])
        self.assertIn("test_verify_quota_updates", commands[0])
        self.assertIn("test_web_modules", commands[0])
        self.assertCountEqual([[a for a in command if a.endswith("-only")] for command in commands[1:]],
                              [["--quota-comparison-only"], ["--automatic-egress-only"],
                               ["--peer-coverage-only"], ["--quota-actions-only"], ["--recovery-network-only"]])
        self.assertIn("Failed checks", output.getvalue())
        self.assertNotIn("Passed quota checks", output.getvalue())
