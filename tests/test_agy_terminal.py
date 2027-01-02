"""Terminal status reports never confer authority or open the user's real client."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_monitor import client_registry as registry, hub_config
from agent_monitor.accounts import agy_terminal as terminal
from agent_monitor.accounts.client_accounts import Manager
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError
from agent_monitor.cli.client import launch
from agent_monitor.paths import PROJECT_ROOT
from agent_monitor.snapshots import client_quota


def payload(email="developer@example.com", **kwargs):
    data = {"email": email, "quota": {"weekly": {"remaining_fraction": 0.9378,
                         "reset_time": "2026-07-06T07:50:32Z", "reset_in_seconds": 560580}}}
    return json.dumps({**data, **kwargs})


class TerminalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / "state/client-accounts"
        self.store = Store(self.root, registry.CLIENTS["agy"], "worker")
        self.at = datetime(2026, 7, 1, tzinfo=timezone.utc)
        self.path = self.store.folder / "terminal-quota.json"
        for p in (patch.object(registry.Client, "executable", return_value=Path("/fake/agy")),
                  patch.object(hub_config, "local_machine", return_value="worker"),
                  patch.dict(os.environ, HOME=str(self.folder))):
            p.start()
            self.addCleanup(p.stop)

    def reading(self, seconds=0, **kwargs):
        return terminal.parse(payload(**kwargs), self.at + timedelta(seconds=seconds))

    def view(self, **kwargs):
        providers = Manager(self.root).view("worker", **kwargs)["providers"]
        return next(x for x in providers if x["id"] == "agy")["accounts"][0]

    def test_buckets_do_not_infer_units_or_refresh_permissions(self):
        reading = self.reading()
        self.assertEqual(reading["windows"][0]["remaining"], 93.78)
        self.assertEqual(reading["windows"][0]["reset_at"], "2026-07-06T07:50:32+00:00")
        windows = self.reading(quota={
            "one": {"remaining_amount": 15, "reset_in_seconds": 120},
            "two": {"remaining_fraction": 0},
            "three": {"remaining_fraction": 0, "disabled": True},
            "four": {"remaining_amount": None}})["windows"]
        self.assertEqual([w["remaining"] for w in windows], [15, 0, None, None])
        self.assertEqual([w["unit"] for w in windows], ["unknown", "percent", "percent", "unknown"])
        self.assertTrue(windows[2]["disabled"])
        self.assertEqual(windows[0]["reset_at"], "2026-07-01T00:02:00+00:00")
        self.assertIsNone(windows[1]["reset_at"])

    def test_missing_invalid_oversize_and_duplicate_input_does_not_replace_good_data(self):
        self.assertTrue(terminal.save(self.store, self.reading()))
        original = self.path.read_bytes()
        for raw in (b"\xff", "{}", "[]", payload(email=None), payload(email="other"),
                    payload(email="a@b\nc"), payload(quota={}), payload(quota={"": {}}),
                    payload(quota={"weekly": {"renamed_field": 1}}),
                    payload(quota={str(i): {} for i in range(513)}),
                    payload()[:-1] + ', "email": "other@example.com"}', " " * 1048576 + payload()):
            self.assertIsNone(terminal.parse(raw, self.at))
        for v in (True, "12", -1, 1.1, float("nan"), float("inf")):
            self.assertIsNone(self.reading(quota={"bucket": {"remaining_fraction": v}}))
        self.assertFalse(terminal.save(self.store, self.reading(3, email="other@example.com", quota=None)))
        self.assertEqual(self.path.read_bytes(), original)

    def test_status_redraws_with_a_seconds_only_countdown(self):
        for elapsed in (0, .3, .6, .9, 1.2):
            window = {"remaining_amount": 15, "reset_in_seconds": 120 - int(elapsed)}
            self.assertTrue(terminal.save(self.store, self.reading(elapsed, quota={"bucket": window})))
        original = terminal.read(self.store)
        self.assertEqual(original["observed_at"], (self.at + timedelta(seconds=1.2)).isoformat())
        self.assertEqual(original["windows"][0]["reset_at"], "2026-07-01T00:02:00+00:00")
        changed = {"remaining_amount": 14, "reset_in_seconds": 119}
        self.assertTrue(terminal.save(self.store, self.reading(1.5, quota={"bucket": changed})))
        self.assertEqual(terminal.read(self.store)["windows"][0]["remaining"], 14)

    def test_redraw_does_not_move_or_resurrect_a_relative_deadline(self):
        def report(seconds, *, delay=120, email="developer@example.com", **extra):
            bucket = {"remaining_fraction": .5, "reset_in_seconds": delay, **extra}
            reading = self.reading(seconds, quota={"one": bucket}, email=email)
            self.assertTrue(terminal.save(self.store, reading))
            saved = terminal.read(self.store)
            self.assertEqual(saved["observed_at"], reading["observed_at"])
            self.assertNotIn("reset_in_seconds", json.dumps(saved))
            return saved["windows"][0]["reset_at"]

        first = report(0)
        self.assertEqual(report(60), first)
        self.assertIsNone(report(120))
        self.assertIsNone(report(3600))
        self.assertIsNone(report(7200))
        self.assertEqual(report(7201, delay=119), "2026-07-01T02:02:00+00:00")
        self.assertEqual(report(7202, delay=119, email="new@example.net"), "2026-07-01T02:02:01+00:00")
        self.assertEqual(report(7300, reset_time="2026-07-02T12:00:00Z"), "2026-07-02T12:00:00+00:00")

    def test_redraw_of_legacy_record_does_not_advance_same_countdown(self):
        window = {"remaining_amount": 12, "reset_in_seconds": 3600}
        legacy = terminal.display(self.reading(quota={"bucket": window}))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"version": 1, "owner": "worker", "quota": legacy}))
        self.assertTrue(terminal.save(self.store, self.reading(1800, quota={"bucket": window})))
        self.assertEqual(terminal.read(self.store)["windows"], legacy["windows"])

    def test_identical_redraw_advances_the_order_guard_even_if_a_different_callback_is_late(self):
        for offset, email in enumerate(("developer@example.com", "other@example.test")):
            at = offset * 3
            a = {"weekly": {"remaining_fraction": .5}}
            b = {"weekly": {"remaining_fraction": .1}}
            self.assertTrue(terminal.save(self.store, self.reading(at, quota=a)))
            latest = self.reading(at + 1.4, quota=a)
            self.assertTrue(terminal.save(self.store, latest))
            for stale in (at + 1, at + 1.4):
                self.assertFalse(terminal.save(self.store, self.reading(stale, email=email, quota=b)))
            self.assertEqual(terminal.read(self.store), latest)
            self.assertEqual(self.view()["quota"], latest)
            limits = client_quota.attach({}, self.root)
            self.assertEqual(limits["client_accounts"]["providers"]["agy"][0]["quota"], latest)

    def test_invalid_record_is_protected_and_the_owner_can_recover(self):
        self.assertTrue(terminal.save(self.store, self.reading()))
        for raw, reason in (("", "无法识别"), ('{"version":2}', "版本"),
                            ('{"version":1,"owner":"other"}', "所属机器"),
                            ('{"version":1,"owner":"worker","quota":{}}', "损坏")):
            self.path.write_text(raw)
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    terminal.save(self.store, self.reading(2))
                self.assertEqual(self.path.read_text(), raw)
                self.assertIn(reason, self.view()["quota_notice"])
                self.assertIsNone(self.view()["quota"])
        self.path.rename(self.folder / "preserved")
        self.assertTrue(terminal.save(self.store, self.reading(3)))
        self.assertEqual(self.view()["quota"], self.reading(3))
        self.assertNotIn("quota_notice", self.view())
        self.assertEqual((self.folder / "preserved").read_text(), raw)

    def test_work_hint_requires_supported_build_and_a_current_read(self):
        from agent_monitor.accounts import agy_native

        with patch.object(agy_native, "supported", return_value=True):
            self.assertFalse(self.view()["work_ready"])
            with self.store.edit() as state:
                state["profiles"]["native"].update(
                    quota=dict(self.reading(), source=agy_native.SOURCE),
                    native_epoch=agy_native.epoch(self.store))
            self.assertTrue(self.view()["work_ready"])
        with patch.object(agy_native, "supported", return_value=False):
            native = self.view()
            self.assertEqual(native["observe_launch"], terminal.COMMAND)
            self.assertFalse(native["work_ready"])

    def test_order_switch_and_unchanged_profile(self):
        with self.store.edit() as state:
            state["profiles"]["native"]["name"] = "Local"
        earlier = (self.store.folder / "accounts.json").read_bytes()
        a = self.reading()
        self.assertTrue(terminal.save(self.store, a))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(terminal.save(self.store, self.reading(20)))
        self.assertEqual(terminal.read(self.store), self.reading(20))
        self.assertTrue(terminal.save(self.store, self.reading(61)))
        self.assertNotEqual(terminal.read(self.store), a)
        b = self.reading(62, email="other@example.net")
        self.assertTrue(terminal.save(self.store, b))
        self.assertFalse(terminal.save(self.store, a))
        self.assertEqual(terminal.read(self.store), b)
        self.assertEqual((self.store.folder / "accounts.json").read_bytes(), earlier)
        for options in ({}, {"receipts": True}, {"observed": True}):
            row = self.view(**options)
            self.assertEqual(row["name"], "Local")
            self.assertEqual(row["quota"], b)
            self.assertIsNone(row["identity"])
            self.assertFalse(row["bound"] or row["automatic"])
            self.assertTrue(set(row["unavailable"]) >= {"login", "quota", "auto", "send"})
            self.assertEqual((row["launch"], row["observe_launch"]), ("agy", terminal.COMMAND))
        self.assertIsNone(next(s for s in registry.usage_sources(root=self.root) if s.agent_id == "agy").account)

    def test_empty_native_directory_and_hub_revalidate_each_other(self):
        self.assertTrue(terminal.save(self.store, self.reading(project="private", code="private")))
        self.assertFalse((self.store.folder / "accounts.json").exists())
        self.assertNotIn("private", self.path.read_text())
        result = client_quota.attach({"codex": {"other": "ok"}}, self.root)
        self.assertEqual(result["codex"], {"other": "ok"})
        record = result["client_accounts"]["providers"]["agy"][0]
        self.assertIsNone(record["identity"])
        self.assertNotIn("launch", record)
        record["command"] = "private"
        record["automatic"] = True
        record["quota"]["windows"][0]["credential"] = "private"
        source = SimpleNamespace(meta={"rate_limits": result}, host="worker")
        incoming = SimpleNamespace(admitted=[source], config=SimpleNamespace())
        rows = client_quota.observations(incoming, "hub")
        self.assertEqual(rows[0]["accounts"][0]["quota"], self.reading())
        self.assertFalse(rows[0]["accounts"][0]["automatic"])
        self.assertNotIn("private", json.dumps(rows))
        self.assertEqual(client_quota.observations(incoming, "worker"), [])
        for key, value in (("id", "9" * 32), ("identity", {"account_id": "bad"})):
            with patch.dict(record, {key: value}):
                self.assertEqual(client_quota.observations(incoming, "hub"), [])
        with patch.dict(result["client_accounts"]["providers"], {"kimi": [record]}, clear=True):
            self.assertEqual(client_quota.observations(incoming, "hub"), [])
        record["quota"]["windows"][0]["unit"] = "count"
        self.assertEqual(client_quota.observations(incoming, "hub"), [])
        with patch.object(hub_config, "local_machine", return_value="other"):
            self.assertEqual(client_quota.attach({}, self.root), {})

    def test_normal_export_and_quota_only_refresh_preserve_the_source_pair(self):
        from agent_monitor.snapshots import exporter, generation, sync
        from agent_monitor.snapshots.machine_config import Machine

        machine = Machine("worker", "worker", True)
        generations = self.folder / "generations"
        bundle = self.folder / "bundle"
        identity = "host-v1:" + "4" * 64
        self.assertTrue(terminal.save(self.store, self.reading()))
        with patch.object(exporter, "ROOT", self.folder), patch.object(exporter, "exporter_version", return_value="c" * 40):
            manifest = exporter.export_bundle(self.folder / "state/rollup.db", bundle, entries_loader=lambda: [],
                source_host_identity=identity, rate_limits={"codex": {}, "claude": {}})
        self.assertNotIn("terminal-quota.json", json.dumps(manifest))
        initial = sync.install_export_bundle(machine, bundle, expected_manifest=manifest, root=generations,
                                             accept_first_use=True)
        self.addCleanup(initial.close)
        for host in (identity, "wrong-source"):
            with self.subTest(host=host):
                reply = {"schema_version": 1, "source_host_identity": host, "exporter_commit": "b" * 40,
                         "rate_limits": {"codex": {"signed_out": True}, "claude": {"signed_out": True}}}
                with patch.object(exporter, "export_quota", return_value=reply):
                    updated = sync.sync_quota(machine, initial, root=generations)
                updated.close()
                current = generation.read_current_generation(machine.name, root=generations)
                try:
                    incoming = SimpleNamespace(admitted=[current], config=SimpleNamespace())
                    row = client_quota.observations(incoming, "hub")[0]["accounts"][0]
                    self.assertIsNone(row["identity"])
                    self.assertEqual(row["quota"], self.reading())
                    self.assertEqual("refresh_error" in current.meta["rate_limits"]["codex"], host != identity)
                finally:
                    current.close()

    def test_pause_busy_wrong_owner_and_disabled_are_checked_at_write_time(self):
        for key, value in (("pause", {"reason": "paused"}), ("active", {"id": "busy"})):
            with self.store.acquire():
                state = self.store.read()
                state[key] = value
                self.store.save(state)
            self.assertFalse(terminal.save(self.store, self.reading()))
            with self.assertRaises(ActionError):
                launch(self.store, "native", runner=self.fail)
            state[key] = None
            with self.store.acquire():
                self.store.save(state)
        with self.store.edit() as state:
            state["profiles"]["native"]["disabled"] = True
        self.assertFalse(terminal.save(self.store, self.reading()))
        self.assertNotIn("observe_launch", self.view())
        with self.assertRaises(ActionError):
            launch(self.store, "native", runner=self.fail)
        self.assertFalse(self.path.exists())
        with self.assertRaises(ActionError):
            terminal.save(Store(self.root, self.store.client, "elsewhere"), self.reading())
        with self.store.acquire(), self.assertRaises(ActionError):
            terminal.save(self.store, self.reading())

    def test_builtin_line_is_preserved_and_customizations_are_not_replaced(self):
        config = self.store.client.native_home() / "settings.json"
        config.parent.mkdir(parents=True)
        for change, permitted in [({}, True), ({"enabled": False}, False), ({"enabled": 1}, False),
                                  ({"command": "other"}, False), ({"extra": 1}, False)]:
            raw = json.dumps({"statusLine": {"type": "", "command": "", "enabled": True, **change}})
            config.write_text(raw)
            self.assertEqual(terminal._renderer(config) is not None, permitted)
            self.assertEqual(config.read_text(), raw)

    def test_no_following_links_or_changing_an_existing_status_command(self):
        home = self.store.client.native_home()
        home.mkdir(parents=True)
        config = home / "settings.json"
        for raw in ('{"statusLine":{"command":"other"}}', "!", "[]", '{"theme":"dark","theme":"light"}'):
            config.write_text(raw)
            with self.assertRaisesRegex(ActionError, "状态栏"):
                launch(self.store, "native", runner=self.fail)
            self.assertEqual(config.read_text(), raw)
        self.path.symlink_to(config)
        with self.assertRaises(ValueError):
            terminal.save(self.store, self.reading())
        self.assertTrue(self.path.is_symlink())
        with self.assertRaises(ActionError):
            launch(Store(self.root, registry.CLIENTS["grok"], "worker"), "native", runner=self.fail)

    def test_existing_isolated_python_line_gets_original_input_without_a_shell(self):
        app = self.folder / "installation"
        for module in ("agent_monitor", "parsers", "proxy_runtime"):
            shutil.copytree(PROJECT_ROOT / module, app / module, ignore=shutil.ignore_patterns("__pycache__"))
        config = self.store.client.native_home() / "settings.json"
        config.parent.mkdir(parents=True)
        line = self.folder / "local" / "renderer.py"
        line.parent.mkdir()
        line.write_text("import sys\nprint('original', len(sys.stdin.buffer.read()))\n")
        command = 'python3 -ISB "$HOME/local/renderer.py"'

        def configure(value):
            body = {"type": "command", "enabled": True, "command": value}
            config.write_text(json.dumps({"statusLine": body}))

        for bad in (command + "; echo BAD", command.replace("local", ".."),
                    command.replace("local", "$(echo bad)"), command.replace("-ISB", "-c")):
            configure(bad)
            with self.assertRaisesRegex(ActionError, "状态栏"):
                launch(self.store, "native", runner=self.fail)
        configure(command)
        line.chmod(0o666)
        with self.assertRaisesRegex(ActionError, "状态栏"):
            launch(self.store, "native", runner=self.fail)
        line.chmod(0o600)
        settings = config.read_bytes()

        def run(argv, *, env):
            line = json.loads(argv[3])["statusLine"]
            self.assertFalse(line.get("stack_with_default", False))
            for data in (b'{"quota":null}', payload(repository="private").encode()):
                output = subprocess.run(["/bin/sh", "-c", line["command"]], input=data, cwd=self.folder,
                                        env=env, capture_output=True, timeout=5)
                self.assertEqual(output.returncode, 0, output.stderr)
                self.assertEqual(output.stdout, f"original {len(data)}\n".encode())
            return SimpleNamespace(returncode=0)
        with patch.object(terminal, "PROJECT_ROOT", app):
            self.assertEqual(launch(self.store, "native", runner=run), 0)
        self.assertEqual(settings, config.read_bytes())
        saved = (app / "state/client-accounts/agy/terminal-quota.json").read_text()
        self.assertNotIn("private", saved)
        self.assertEqual(json.loads(saved)["quota"]["observed_email"], "developer@example.com")

    def test_shell_callback_uses_the_installation_even_in_an_unrelated_project(self):
        app = self.folder / "installation ' with spaces"
        project = self.folder / "project"
        project.mkdir()
        (project / "agent_monitor.py").write_text("raise RuntimeError('wrong import')")
        for module in ("agent_monitor", "parsers", "proxy_runtime"):
            shutil.copytree(PROJECT_ROOT / module, app / module, ignore=shutil.ignore_patterns("__pycache__"))
        config = self.store.client.native_home() / "settings.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"theme":"dark"}')
        def run(argv, *, env):
            self.assertEqual(argv[:3], ["/fake/agy", "--no-server", "--settings"])
            line = json.loads(argv[3])["statusLine"]
            self.assertTrue(line["stack_with_default"])
            self.assertEqual(env["PYTHONPATH"], str(project))
            self.assertNotIn("AGENT_MONITOR_BIND", env)
            self.assertEqual(env["HOME"], str(self.folder))
            def report(raw):
                result = subprocess.run(["/bin/sh", "-c", line["command"]], input=raw, cwd=project,
                                        text=True, env=env, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result
            bad = report('{"secret":"private"}')
            self.assertNotIn("private", bad.stdout + bad.stderr)
            self.assertIn("未更新", bad.stdout)
            self.assertEqual(report(payload(repository="private")).stdout, "")
            saved = app / "state/client-accounts/agy/terminal-quota.json"
            copy = saved.read_bytes()
            saved.write_text('{"version":1,"owner":"wrong","email":"private"}')
            declined = report(payload())
            self.assertIn("所属机器", declined.stdout)
            self.assertNotIn("private", declined.stdout + declined.stderr)
            self.assertIn("wrong", saved.read_text())
            saved.write_bytes(copy)
            return SimpleNamespace(returncode=-15)
        with patch.object(terminal, "PROJECT_ROOT", app), patch.dict(os.environ,
                AGENT_MONITOR_BIND="0.0.0.0", PYTHONPATH=os.pathsep.join([str(app), str(project)])):
            self.assertEqual(launch(self.store, "native", runner=run), 143)
        self.assertEqual(config.read_text(), '{"theme":"dark"}')
        saved = (app / "state/client-accounts/agy/terminal-quota.json").read_text()
        self.assertNotIn("private", saved)
        self.assertEqual(json.loads(saved)["quota"]["observed_email"], "developer@example.com")
        self.assertFalse(self.path.exists())
