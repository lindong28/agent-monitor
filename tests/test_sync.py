import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from agent_monitor.snapshots import generation
from agent_monitor.accounting import rollup
from agent_monitor.snapshots.machine_config import load_machine_config


class SyncTests(unittest.TestCase):
    def test_installer_rejects_older_export_but_accepts_same_time(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config_path = base / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine
            root = base / "generations"
            for index, stamp in enumerate(("2026-08-04T12:01:00Z", "2026-08-04T12:01:00Z", "2026-08-04T12:00:00Z")):
                source = base / (str(index) + ".db")
                self.make_db(source, 10 + index)
                bundle = base / str(index)
                with mock.patch("agent_monitor.snapshots.exporter.exporter_version", return_value="a" * 40):
                    exporter.export_bundle(source, bundle, refresh=False, source_host_identity="host-v1:" + "4" * 64, generated_at=stamp, rate_limits={})
                manifest = self.read_manifest(bundle)
                if index < 2:
                    installed = sync.install_export_bundle(machine, bundle, expected_manifest=manifest, root=root, accept_first_use=True)
                    expected = installed.meta["generation_id"]
                else:
                    with self.assertRaisesRegex(generation.GenerationError, "older"):
                        sync.install_export_bundle(machine, bundle, expected_manifest=manifest, root=root)
            current = generation.read_current_generation(machine.name, root=root)
            try:
                self.assertEqual(current.meta["generation_id"], expected)
            finally:
                current.close()

    def test_remote_reaper_handles_tmp_symlink_without_following_children(self):
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            physical = root / "private-tmp"
            physical.mkdir()
            linked = root / "tmp"
            linked.symlink_to(physical, target_is_directory=True)
            outside = root / "outside"
            outside.mkdir()
            (outside / "keep").write_text("kept")
            for directory in (physical, linked):
                with self.subTest(root=directory.name):
                    old = directory / "agent-monitor-export.old"
                    old.mkdir()
                    (old / ".lease").touch()
                    old_time = time.time() - 7200
                    os.utime(old, (old_time, old_time))
                    fresh = directory / "agent-monitor-export.fresh"
                    fresh.mkdir(exist_ok=True)
                    unrelated = directory / "unrelated"
                    unrelated.mkdir(exist_ok=True)
                    child_link = directory / "agent-monitor-export.link"
                    if not child_link.is_symlink():
                        child_link.symlink_to(outside, target_is_directory=True)
                    command = sync._remote_python(sync._REMOTE_CLEANUP_SCRIPT, "reap", directory)
                    subprocess.run(["/bin/sh", "-c", command], check=True, timeout=5)
                    self.assertFalse(old.exists())
                    self.assertTrue(fresh.is_dir())
                    self.assertTrue(unrelated.is_dir())
                    self.assertTrue(child_link.is_symlink())
                    self.assertEqual((outside / "keep").read_text(), "kept")

    def test_sync_reloads_commentable_machine_list_each_round(self):
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "machines.json"
            active = '{"machines":[\n{"name":"local","ssh_host":"local","self":true},\n{"name":"remote","ssh_host":"remote","self":false},\n],"retired_names":[]}'
            for marker in ("#", "//", ""):
                path.write_text(active.replace('\n{"name":"remote"', '\n' + marker + '{"name":"remote"'))
                with mock.patch("agent_monitor.snapshots.sync.sync_machine", return_value=None) as pull:
                    result = sync.sync_all(config_path=path, root=Path(tmp) / "generations")
                expected = ["local"] if marker else ["local", "remote"]
                self.assertEqual([call.args[0].name for call in pull.call_args_list], expected)
                self.assertEqual(list(result), expected)

    def test_remote_sync_uses_bounded_noninteractive_ssh_and_cleans_remote_temp(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            fixture = self.make_bundle(exporter, tmp_path / "fixture", 33, "d" * 40)
            source_manifest = self.read_manifest(fixture)
            machine = self.remote_machine(tmp_path)
            calls = []

            def runner(args, **kwargs):
                calls.append((args, kwargs))
                if args[0] == "ssh" and args[-1] == sync._REMOTE_REAPER:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "ssh" and args[-1].startswith("mktemp"):
                    return subprocess.CompletedProcess(args, 0, "/tmp/agent-monitor-export.A1b2C3d4\n", "")
                if args[0] == "ssh" and " export --out " in args[-1]:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps(source_manifest) + "\n", ""
                    )
                if args[0] == "rsync":
                    shutil.copytree(fixture, Path(args[-1]), dirs_exist_ok=True)
                return subprocess.CompletedProcess(args, 0, "", "")

            installed = sync.sync_machine(
                machine,
                root=root,
                runner=runner,
                timeout=30,
                accept_first_use_ssh_target=True,
            )

            self.assertEqual(installed.meta["row_count"], 2)
            self.assertEqual(installed.meta["project_row_count"], 1)
            self.assertEqual(installed.meta["usage_row_count"], 1)
            self.assertEqual(
                installed.meta["metric_totals_basis"],
                "project_independent_usage",
            )
            self.assertTrue(all(call[1]["timeout"] <= 30 for call in calls))
            self.assertEqual(sync._REMOTE_REAPER, calls[0][0][-1])
            self.assertEqual(
                calls[1][0][:7],
                ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "builder"],
            )
            self.assertIn(" export --out ", calls[2][0][-1])
            self.assertIn("os.fork()", calls[2][0][-1])
            self.assertEqual(calls[3][0][0], "rsync")
            self.assertIn("-rzc", calls[3][0])
            self.assertNotIn("-n", calls[3][0][3].split())
            self.assertEqual(calls[-1][0][-1], sync._remote_python(sync._REMOTE_CLEANUP_SCRIPT, "clean", "/tmp/agent-monitor-export.A1b2C3d4"))

            previous_bytes = installed.db_path.read_bytes()
            # The login session changed. A valid socket and an admitted
            # generation do not imply that BatchMode can still sign.
            def cannot_sign(args, **kwargs):
                self.assertEqual(args[0], "ssh")
                self.assertIn("BatchMode=yes", args)
                raise subprocess.CalledProcessError(255, args, stderr="Permission denied (publickey).")

            with self.assertRaises(subprocess.CalledProcessError) as denied:
                sync.sync_machine(machine, root=root, runner=cannot_sign, quota_refresh=False)
            self.assertEqual(denied.exception.stage, "remote_prepare")
            with closing(generation.read_current_generation(machine.name, root=root)) as retained:
                self.assertEqual(retained.meta["generation_id"], installed.meta["generation_id"])
                self.assertEqual(retained.db_path.read_bytes(), previous_bytes)

            original_runner = runner
            def next_runner(args, **kwargs):
                if args[0] == "ssh" and " export --out " in args[-1]:
                    self.assertIn("--cached-quota", args[-1])
                if args[0] == "rsync":
                    basis = Path(args[-1]) / "snapshot.db"
                    self.assertEqual(basis.read_bytes(), previous_bytes)
                    self.assertNotEqual(basis.stat().st_ino, installed.db_path.stat().st_ino)
                return original_runner(args, **kwargs)
            again = sync.sync_machine(machine, root=root, runner=next_runner, timeout=30, quota_refresh=False)
            # Successful transport of unchanged data is not a new reading.
            self.assertEqual(again.meta["generated_at"], installed.meta["generated_at"])
            self.assertEqual(installed.db_path.read_bytes(), previous_bytes)
            again.close()
            fixture = self.make_bundle(exporter, tmp_path / "newer", 52, "d" * 40,
                                       generated_at="2026-08-04T12:20:00Z")
            source_manifest = self.read_manifest(fixture)
            with closing(sync.sync_machine(machine, root=root, runner=next_runner, quota_refresh=False)) as latest:
                self.assertEqual(latest.meta["generated_at"], source_manifest["generated_at"])
                self.assertNotEqual(latest.meta["generation_id"], installed.meta["generation_id"])
                self.assertNotEqual(latest.db_path.read_bytes(), previous_bytes)
            installed.close()

    def test_remote_cleanup_has_an_independent_budget_after_the_main_deadline_fails(self):
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            machine = self.remote_machine(Path(tmp))
            calls = []

            def runner(args, **kwargs):
                calls.append((args, kwargs))
                if args[0] == "ssh" and args[-1] == sync._REMOTE_REAPER:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "ssh" and args[-1].startswith("mktemp"):
                    return subprocess.CompletedProcess(
                        args, 0, "/tmp/agent-monitor-export.A1b2C3d4\n", ""
                    )
                if args[0] == "ssh" and " export --out " in args[-1]:
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                return subprocess.CompletedProcess(args, 0, "", "")

            with self.assertRaises(subprocess.TimeoutExpired):
                sync.sync_machine(
                    machine,
                    root=Path(tmp) / "generations",
                    runner=runner,
                    timeout=0.01,
                )

            cleanup = calls[-1]
            self.assertEqual(cleanup[0][-1], sync._remote_python(sync._REMOTE_CLEANUP_SCRIPT, "clean", "/tmp/agent-monitor-export.A1b2C3d4"))
            self.assertEqual(cleanup[1]["timeout"], 10)

    def test_remote_sync_rejects_a_bundle_that_does_not_match_export_stdout(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            source_bundle = self.make_bundle(
                exporter, tmp_path / "source", 10, "a" * 40
            )
            received_bundle = self.make_bundle(
                exporter, tmp_path / "received", 20, "b" * 40
            )
            source_manifest = self.read_manifest(source_bundle)
            machine = self.remote_machine(tmp_path)

            def runner(args, **kwargs):
                if args[0] == "ssh" and "find /tmp" in args[-1]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[0] == "ssh" and args[-1].startswith("mktemp"):
                    return subprocess.CompletedProcess(
                        args, 0, "/tmp/agent-monitor-export.A1b2C3d4\n", ""
                    )
                if args[0] == "ssh" and " export --out " in args[-1]:
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps(source_manifest) + "\n", ""
                    )
                if args[0] == "rsync":
                    shutil.copytree(received_bundle, Path(args[-1]), dirs_exist_ok=True)
                return subprocess.CompletedProcess(args, 0, "", "")

            with self.assertRaisesRegex(sync.TransferValidationError, "transfer_digest"):
                sync.sync_machine(
                    machine,
                    root=root,
                    runner=runner,
                    timeout=30,
                    accept_first_use_ssh_target=True,
                )

            self.assertIsNone(generation.read_current_generation("node-b", root=root))

    def test_sync_all_keeps_other_machine_results_when_one_machine_times_out(self):
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "machines.json"
            config_path.write_text(
                json.dumps(
                    {
                        "machines": [
                            {"name": "node-b", "ssh_host": "node-b", "self": True},
                            {"name": "dgx", "ssh_host": "dgx", "self": False},
                        ],
                        "retired_names": [],
                    }
                ),
                encoding="utf-8",
            )
            sentinel = object()

            def fake_sync(machine, **kwargs):
                if machine.name == "node-b":
                    return sentinel
                raise subprocess.TimeoutExpired("ssh", 30)

            with mock.patch.object(sync, "sync_machine", side_effect=fake_sync):
                results = sync.sync_all(config_path=config_path, root=tmp_path / "generations")

            self.assertIs(results["node-b"].generation, sentinel)
            self.assertIsNone(results["node-b"].error)
            self.assertIsNone(results["dgx"].generation)
        self.assertIn("TimeoutExpired", results["dgx"].error)
        self.assertIn("timeout_seconds=30", results["dgx"].error)

    def test_verified_export_lock_contention_is_distinct_from_unreachable(self):
        import contextlib
        import io
        import os
        import sys
        from agent_monitor.cli import export
        from agent_monitor.snapshots import exporter, sync
        from agent_monitor.storage import RollupLockTimeout

        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {export.SCHEDULED_ENV: "120"}), \
                mock.patch.object(sys, "argv", ["export", "--out", "unused"]), \
                mock.patch.object(exporter, "export_bundle", side_effect=RollupLockTimeout()), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exited:
            export.main()
        self.assertEqual(exited.exception.code, export.BUSY_EXIT)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            machines = ["local", "busy", "network", "other"]
            config = root / "config.json"
            config.write_text(json.dumps({"machines": [{"name": n, "ssh_host": n, "self": n == "local"}
                for n in machines], "retired_names": []}))
            def fail(machine, **kwargs):
                if machine.is_self:
                    exc = RollupLockTimeout()
                    exc.stage = "local_export"
                else:
                    exc = subprocess.CalledProcessError(255 if machine.name == "network" else exited.exception.code,
                        ["ssh"], stderr=stderr.getvalue() if machine.name != "other" else "another failure")
                    exc.stage = "remote_export"
                raise exc
            with mock.patch.object(sync, "sync_machine", side_effect=fail):
                outcomes = sync.sync_all(config_path=config, root=root / "generations", collection_max_age=120)
            self.assertEqual({name: result.failure["kind"] for name, result in outcomes.items()},
                {"local": "collector_busy", "busy": "collector_busy", "network": "process_exit", "other": "process_exit"})

    def test_sync_all_reports_the_remote_exporter_stderr_as_the_failure_reason(self):
        """`str(CalledProcessError)` is the command line plus an exit status; the
        reason the exporter refused is on stderr. The production reading was a
        card saying "returned non-zero exit status 2" while the remote had
        printed "Export refused: ... dependency pin"."""
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "machines.json"
            config_path.write_text(
                json.dumps(
                    {
                        "machines": [
                            {"name": "node-b", "ssh_host": "node-b", "self": True},
                            {"name": "dgx", "ssh_host": "dgx", "self": False},
                            {"name": "mute", "ssh_host": "mute", "self": False},
                        ],
                        "retired_names": [],
                    }
                ),
                encoding="utf-8",
            )

            def fake_sync(machine, **kwargs):
                if machine.name == "node-b":
                    return object()
                stderr = (
                    "Traceback (most recent call last):\n  File x\n"
                    "Export refused: independent Gateway runtime does not match the exporter dependency pin\n\n"
                    if machine.name == "dgx"
                    else ""
                )
                raise subprocess.CalledProcessError(
                    2, ["ssh", machine.ssh_host, "~/.local/bin/agent-monitor export"], output="", stderr=stderr
                )

            with mock.patch.object(sync, "sync_machine", side_effect=fake_sync):
                results = sync.sync_all(config_path=config_path, root=tmp_path / "generations")

            self.assertEqual(
                results["dgx"].error,
                "Export refused: independent Gateway runtime does not match the exporter dependency pin",
            )
            # Nothing on stderr: the exit status is the only fact there is.
            self.assertIn("status 2", results["mute"].error)
            self.assertNotIn("Command '[", results["mute"].error)

    def test_transfer_digest_oracle_rejects_tampering_without_switching_current(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            config_path = tmp_path / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine
            first_bundle = self.make_bundle(exporter, tmp_path / "first", 10, "a" * 40)
            first_manifest = self.read_manifest(first_bundle)
            first = sync.install_export_bundle(
                machine,
                first_bundle,
                expected_manifest=first_manifest,
                accept_first_use=True,
                root=root,
            )
            before = (root / "node-b" / "current").read_bytes()

            second_bundle = self.make_bundle(exporter, tmp_path / "second", 20, "b" * 40)
            second_manifest = self.read_manifest(second_bundle)
            with closing(sqlite3.connect(second_bundle / "snapshot.db")) as conn, conn:
                conn.execute("UPDATE daily_rollup SET input_tokens = 999")

            with self.assertRaisesRegex(sync.TransferValidationError, "transfer_digest"):
                sync.install_export_bundle(
                    machine,
                    second_bundle,
                    expected_manifest=second_manifest,
                    root=root,
                )

            self.assertEqual((root / "node-b" / "current").read_bytes(), before)
            self.assertEqual(
                generation.read_current_generation("node-b", root=root).meta["generation_id"],
                first.meta["generation_id"],
            )

    def test_install_export_bundle_preserves_export_identity_and_snapshot_digest(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            config_path = tmp_path / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine
            bundle = self.make_bundle(exporter, tmp_path / "bundle", 42, "c" * 40)
            manifest = self.read_manifest(bundle)

            installed = sync.install_export_bundle(
                machine,
                bundle,
                expected_manifest=manifest,
                accept_first_use=True,
                root=root,
            )

            self.assertEqual(installed.meta["source_host_identity"], manifest["source_host_identity"])
            self.assertEqual(installed.meta["exporter_commit"], manifest["exporter_commit"])
            self.assertEqual(installed.meta["transfer_digest"], manifest["transfer_digest"])
            self.assertEqual(installed.meta["row_count"], 2)
            self.assertEqual(installed.meta["project_row_count"], 1)
            self.assertEqual(installed.meta["usage_row_count"], 1)
            self.assertEqual(
                installed.meta["legacy_fallback_bucket_dimensions"],
                ["date", "agent", "model"],
            )
            self.assertEqual(installed.meta["aliases"], [])

    def test_hybrid_export_install_preserves_legacy_fallback_totals_authority(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = self.make_db(tmp_path / "source.db", 42)
            with sqlite3.connect(source) as conn:
                conn.execute(
                    """
                    INSERT INTO daily_rollup (date, agent_id, project, model, input_tokens)
                    VALUES ('2026-07-01', 'codex', 'legacy-repo', 'gpt-5', 7)
                    """
                )
            bundle = tmp_path / "bundle"
            with mock.patch("agent_monitor.snapshots.exporter.exporter_version", return_value="c" * 40):
                manifest = exporter.export_bundle(
                    source,
                    bundle,
                    refresh=False,
                    source_host_identity="host-v1:" + "4" * 64,
                    generated_at="2026-08-04T12:00:00Z",
                    rate_limits={},
                )
            config_path = tmp_path / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine

            installed = sync.install_export_bundle(
                machine,
                bundle,
                expected_manifest=manifest,
                accept_first_use=True,
                root=tmp_path / "generations",
            )

            self.assertEqual(
                manifest["metric_totals_basis"],
                "usage_with_legacy_project_fallback",
            )
            self.assertEqual(manifest["legacy_fallback_bucket_count"], 1)
            self.assertEqual(
                manifest["legacy_fallback_bucket_dimensions"],
                ["date", "agent", "model"],
            )
            self.assertEqual(
                installed.meta["metric_totals_basis"],
                "usage_with_legacy_project_fallback",
            )
            self.assertEqual(installed.meta["legacy_fallback_bucket_count"], 1)
            self.assertEqual(installed.meta["metric_totals"]["input"], 49)

    def test_sender_manifest_is_bound_to_the_received_bundle_not_replaced_by_self_consistency(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            config_path = tmp_path / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine
            bundle = self.make_bundle(exporter, tmp_path / "bundle", 42, "c" * 40)
            sender_manifest = self.read_manifest(bundle)
            replaced = dict(sender_manifest)
            replaced["rate_limits"] = {"codex": {"updated_at": "2026-08-04T12:01:00Z"}}
            replaced["manifest_digest"] = exporter.manifest_digest(replaced)
            (bundle / "export.json").write_text(
                json.dumps(replaced, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(sync.TransferValidationError, "sending exporter"):
                sync.install_export_bundle(
                    machine,
                    bundle,
                    expected_manifest=sender_manifest,
                    root=root,
                )

            self.assertIsNone(generation.read_current_generation("node-b", root=root))

    def test_machine_slot_requires_explicit_tofu_acceptance_and_rejects_later_drift(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            config_path = tmp_path / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine
            first_identity = "host-v1:" + "4" * 64
            first_bundle = self.make_bundle(
                exporter, tmp_path / "first", 10, "a" * 40, identity=first_identity
            )
            first_manifest = self.read_manifest(first_bundle)

            with self.assertRaises(sync.TransferValidationError) as rejected:
                sync.install_export_bundle(
                    machine,
                    first_bundle,
                    expected_manifest=first_manifest,
                    root=root,
                )
            first_use_reason = str(rejected.exception)
            self.assertIn("首次连接 node-b 尚未批准", first_use_reason)
            self.assertIn("先确认它的 SSH 目标就是你要用的那台机器", first_use_reason)
            self.assertIn("agent-monitor machines accept node-b", first_use_reason)
            self.assertNotIn("`", first_use_reason)
            for internal_term in ("TOFU", "machine slot", "pins"):
                self.assertNotIn(internal_term, first_use_reason)
            self.assertIsNone(generation.read_current_generation("node-b", root=root))

            first = sync.install_export_bundle(
                machine,
                first_bundle,
                expected_manifest=first_manifest,
                accept_first_use=True,
                root=root,
            )
            before = (root / "node-b" / "current").read_bytes()

            second_identity = "host-v1:" + "5" * 64
            second_bundle = self.make_bundle(
                exporter, tmp_path / "second", 20, "b" * 40, identity=second_identity
            )
            second_manifest = self.read_manifest(second_bundle)
            with self.assertRaisesRegex(sync.TransferValidationError, "pinned"):
                sync.install_export_bundle(
                    machine,
                    second_bundle,
                    expected_manifest=second_manifest,
                    root=root,
                )

            self.assertEqual((root / "node-b" / "current").read_bytes(), before)
            self.assertEqual(
                generation.read_current_generation("node-b", root=root).meta["generation_id"],
                first.meta["generation_id"],
            )

    def test_candidate_manifest_identity_cannot_authorize_first_use(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            machine = self.remote_machine(tmp_path)
            bundle = self.make_bundle(exporter, tmp_path / "bundle", 10, "a" * 40)
            manifest = self.read_manifest(bundle)

            with self.assertRaises(TypeError):
                sync.install_export_bundle(
                    machine,
                    bundle,
                    expected_manifest=manifest,
                    expected_source_identity=manifest["source_host_identity"],
                    root=root,
                )

            self.assertIsNone(generation.read_current_generation("remote", root=root))

    def test_sync_recovers_pending_publication_before_a_new_export_can_fail(self):
        from agent_monitor.snapshots import exporter
        from agent_monitor.snapshots import sync

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "generations"
            config_path = tmp_path / "machines.json"
            self.write_config(config_path)
            machine = load_machine_config(config_path).self_machine
            published = []
            for index, tokens in enumerate((10, 20, 30), start=1):
                snapshot = self.make_db(tmp_path / ("source-%d.db" % index), tokens)
                current = generation.publish_generation(
                    "node-b",
                    snapshot,
                    generation.build_generation_meta(
                        snapshot,
                        machine_config_fingerprint=generation.machine_config_fingerprint(machine),
                        source_host_identity="host-v1:" + "4" * 64,
                        aliases=[],
                        rate_limits={},
                        exporter_commit="a" * 40,
                        generated_at="2026-08-04T12:0%d:00Z" % index,
                    ),
                    root=root,
                )
                published.append(current.meta["generation_id"])

            machine_dir = root / "node-b"
            generation._atomic_write_text(machine_dir / "previous", published[0] + "\n")
            generation._atomic_write_json(
                machine_dir / ".publication-pending.json",
                {
                    "schema_version": 1,
                    "old_generation_id": published[1],
                    "new_generation_id": published[2],
                },
            )

            with mock.patch(
                "agent_monitor.snapshots.sync.exporter.export_bundle",
                side_effect=exporter.ExportError("new export failed"),
            ):
                with self.assertRaisesRegex(exporter.ExportError, "new export failed"):
                    sync.sync_machine(machine, root=root)

            self.assertEqual((machine_dir / "previous").read_text().strip(), published[1])
            self.assertFalse((machine_dir / ".publication-pending.json").exists())

    @staticmethod
    def make_bundle(exporter, bundle, input_tokens, commit, *, identity=None, generated_at="2026-08-04T12:00:00Z"):
        source = bundle.with_suffix(".db")
        SyncTests.make_db(source, input_tokens)
        with mock.patch("agent_monitor.snapshots.exporter.exporter_version", return_value=commit):
            exporter.export_bundle(
                source,
                bundle,
                refresh=False,
                source_host_identity=identity or "host-v1:" + "4" * 64,
                generated_at=generated_at,
                rate_limits={},
            )
        return bundle

    @staticmethod
    def make_db(source, input_tokens):
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executescript(rollup.SCHEMA)
            conn.execute(
                """
                INSERT INTO daily_rollup (
                  date, agent_id, project, model, input_tokens, output_tokens,
                  cache_creation_tokens, cache_read_tokens, cost_usd,
                  cost_known_count, entry_count, message_count
                ) VALUES ('2026-08-04', 'codex', 'repo', 'gpt-5', ?, 2, 3, 4, 1.5, 1, 1, 1)
                """,
                (input_tokens,),
            )
            conn.execute(
                """
                INSERT INTO daily_usage_rollup (
                  date, agent_id, model, input_tokens, output_tokens,
                  cache_creation_tokens, cache_read_tokens, cost_usd,
                  cost_known_count, entry_count, message_count
                ) VALUES ('2026-08-04', 'codex', 'gpt-5', ?, 2, 3, 4, 1.5, 1, 1, 1)
                """,
                (input_tokens,),
            )
            conn.execute(
                "INSERT INTO rollup_meta (key, value) VALUES ('bucket_timezone', 'Asia/Shanghai')"
            )
            conn.execute(
                "INSERT INTO rollup_meta (key, value) VALUES ('usage_rollup_schema', '2')"
            )
            conn.execute(
                "INSERT INTO rollup_meta (key, value) VALUES (?, '2026-08-04')",
                (rollup.USAGE_ROLLUP_AUTHORITY_FLOOR_KEY,),
            )
        return source

    @staticmethod
    def read_manifest(bundle):
        return json.loads((bundle / "export.json").read_text(encoding="utf-8"))

    @staticmethod
    def write_config(path):
        path.write_text(
            json.dumps(
                {
                    "machines": [
                        {"name": "node-b", "ssh_host": "node-b", "self": True}
                    ],
                    "retired_names": [],
                }
            ),
            encoding="utf-8",
        )

    @staticmethod
    def remote_machine(tmp_path):
        config_path = tmp_path / "remote-machines.json"
        config_path.write_text(
            json.dumps(
                {
                    "machines": [
                        {"name": "node-b", "ssh_host": "node-b", "self": True},
                        {"name": "remote", "ssh_host": "builder", "self": False},
                    ],
                    "retired_names": [],
                }
            ),
            encoding="utf-8",
        )
        return load_machine_config(config_path).by_name["remote"]


if __name__ == "__main__":
    unittest.main()
