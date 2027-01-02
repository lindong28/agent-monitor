from datetime import datetime, timedelta, timezone
import json
import select
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agent_monitor import client_registry, hub_config
from agent_monitor.accounts import account_metadata as meta, client_accounts, client_policy, codex_accounts
from agent_monitor.accounts.account_restore import Restore, selections
from agent_monitor.accounts.client_store import Store, new_profile
from agent_monitor.quota.account_memory import AccountMemory
from agent_monitor.quota.quota_view import QuotaView

NOW = datetime(2026, 12, 29, 10, tzinfo=timezone.utc)


def catalog(email="one@example.com", workspace="office"):
    return {"account_label": email, "account_id": workspace, "account_state": "known",
            "five_hour_used_pct": 99, "observed_at": "not an identity field"}


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.old = Path(temp.name) / "previous"
        self.new = Path(temp.name) / "different"
        for path in (self.old, self.new):
            (path / "state").mkdir(parents=True)
        for p in (mock.patch.object(hub_config, "local_machine", return_value=None),
                  mock.patch("agent_monitor.snapshots.generation.generation_admission_snapshot")):
            p.start()
            self.addCleanup(p.stop)
        self.old_manager = codex_accounts.Manager(self.old / "state/codex-accounts")
        self.manager = codex_accounts.Manager(self.new / "state/codex-accounts")
        self.addCleanup(self.old_manager.close)
        self.addCleanup(self.manager.close)
        self.memory = AccountMemory(self.new / "state/account_memory.json")
        self.view = QuotaView(self.memory, None)
        self.store = self.client(self.old)
        self.person = dict(account_id="A", workspace="work", service="cn", region="mainland-cn")
        with self.store.edit() as state:
            row = new_profile("a"*32, "原账号", region="mainland-cn")
            row.update(identity=dict(self.person, raw_value="private"), automatic=True, bound=True,
                       verification={"marker": "private"}, last={"send":{"text":"private"}},
                       quota={"remaining":"private"})
            state["profiles"] = {row["id"]: row}

    def client(self, root, name="kimi"):
        return Store(root / "state/client-accounts", client_registry.CLIENTS[name], "self")

    def capture(self, *entries):
        return meta.snapshot([meta.local_source("computer", root=self.old, catalog=entries)], NOW)

    def plan(self, snapshot, name="kimi", index=0):
        keys = [key for key, (_, agent, _) in selections(snapshot).items() if name == agent]
        return Restore(snapshot, keys[index], root=self.new)

    def apply(self, plan, **kwargs):
        return plan.apply(plan.preview()[1], **kwargs)

    def test_export_uses_the_visible_workspace_directory_and_an_allowlist(self):
        self.old_manager.add("retired@example.com", "retired")
        row = self.old_manager.add("one@example.com", "two")
        d = self.old_manager.directory(row["id"])
        self.old_manager.save(d, dict(self.old_manager.read(d), disabled={"message":"private"}))
        snapshot = self.capture(catalog(), catalog(workspace="two"), catalog())
        s = json.dumps(snapshot)
        for forbidden in ("private", "automatic", "quota", "used_pct", "retired", "verification", "last"):
            self.assertNotIn(forbidden, s)
        self.assertEqual([False, True], [r["disabled"] for r in snapshot["sources"][0]["codex"]])
        snapshot["sources"][0]["clients"]["kimi"][0]["raw"] = "no"
        with self.assertRaises(meta.BackupError):
            selections(snapshot)

    def test_empty_replacement_has_no_replayed_work_and_no_recreated_native(self):
        snapshot = self.capture()
        plan = self.plan(snapshot)
        pid = self.apply(plan)
        state = self.client(self.new).read()
        self.assertEqual([pid], list(state["profiles"]))
        self.assertNotEqual(pid, "a"*32)
        row = state["profiles"][pid]
        self.assertFalse(any(row[k] for k in ("bound","automatic","last","hold","quota")))
        self.assertFalse(any(state["batches"].values()))
        self.assertEqual(self.person, row["identity"])
        self.assertEqual(plan.preview()[0], "keep")
        view = client_accounts.Manager(self.new / "state/client-accounts").view("self", receipts=True)
        card = next(p for p in view["providers"] if p["id"] == "kimi")["accounts"][0]
        self.assertIsNone(card["identity"])
        self.assertEqual(card["expected_identity"], "A")
        with self.assertRaises(codex_accounts.ActionError):
            client_policy.bind(row, dict(self.person, account_id="other"), state["profiles"])
        self.assertFalse(row["bound"])
        client_policy.bind(row, self.person, state["profiles"])
        self.assertTrue(row["bound"])

    def test_only_the_chosen_row_returns_and_stale_confirmation_does_nothing(self):
        with self.store.edit() as state:
            state["profiles"]["b"*32] = new_profile("b"*32, "另一账号", region="global")
        snapshot = self.capture()
        target = self.client(self.new)
        with target.edit() as state:
            state["profiles"] = {"c"*32:new_profile("c"*32, "新写入", region="global")}
        plan = self.plan(snapshot)
        old = plan.preview()[1]
        with target.edit() as state:
            state["profiles"]["c"*32].update(name="改名",disabled=True)
        with self.assertRaises(meta.BackupError):
            plan.apply(old)
        self.apply(plan)
        profiles = target.read()["profiles"]
        self.assertEqual({p["name"] for p in profiles.values()}, {"改名","原账号"})
        self.assertTrue(profiles["c"*32]["disabled"])

    def test_orphaned_homes_require_explicit_disabled_rebuild(self):
        store = self.client(self.new)
        old = store.folder / "profiles" / ("a"*32)
        old.mkdir(parents=True)
        (old/"sentinel").touch()
        plan = self.plan(self.capture())
        self.assertEqual(plan.preview()[0], "rebuild")
        with self.assertRaises(meta.BackupError):
            self.apply(plan)
        pid = self.apply(plan, rebuild=True)
        self.assertTrue(store.read()["profiles"][pid]["disabled"])
        self.assertTrue((old/"sentinel").exists())

    def test_codex_reaches_the_filtered_page_without_any_quota_or_history(self):
        plan = self.plan(self.capture(catalog()), "codex")
        pid = self.apply(plan)
        entries = self.view.action_catalog()
        self.assertEqual(len(entries), 1)
        self.assertIsNone(entries[0]["updated_at"])
        self.assertIsNone(entries[0]["five_hour_used_pct"])
        ids, missing = self.manager.discover(entries)
        self.assertEqual((ids, missing), ({pid}, []))
        card, = self.manager.list(ids)["accounts"]
        self.assertTrue(card["login_required"])
        self.assertFalse(card["quota_query_allowed"])
        self.assertFalse(card["has_credentials"])
        from agent_monitor.quota import quota_settings
        identity = ("office", "one@example.com")
        self.assertIs(quota_settings.operator_account_states(self.new)[0][identity], False)
        self.assertIn(identity, quota_settings.disabled_status(self.new)[0])
        state, problem = quota_settings.query_eligibility(self.new)(identity)
        self.assertIsNone(state)
        self.assertIn("重新登录", problem)
        self.assertEqual(quota_settings.query_eligibility(self.new)(("other", identity[1])), (False, None))
        self.assertEqual(plan.preview()[0], "keep")
        self.assertEqual(len(list(meta.codex_records(self.new / "state"))), 1)

    def test_web_observation_during_cli_restore_serializes_before_merging(self):
        # Run the actual quota writer in another process. Report whether it
        # reaches the file lock while the restore has an unpublished change.
        child = """
import fcntl
from pathlib import Path
import sys
from agent_monitor.quota.account_memory import AccountMemory
memory = AccountMemory(Path(sys.argv[1]))
take = fcntl.flock
def observe(fd, mode):
    try:
        take(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        print("contended", flush=True)
        take(fd, mode)
    else:
        print("uncontended", flush=True)
fcntl.flock = observe
data = {"account_label":"active@example.org", "account_state":"known",
        "account_id":"new", "updated_at":"2026-01-02T12:00:00+00:00", "five_hour_used_pct":42}
if not memory.upsert({"codex":{"accounts":[data]}}, expected_delete_epoch=0):
    raise RuntimeError("No update")
"""
        plan = self.plan(self.capture(catalog()), "codex")
        token = plan.preview()[1]
        write = AccountMemory._write
        processes = []

        def during_write(memory, data):
            process = subprocess.Popen([sys.executable, "-B", "-c", child, str(memory.path)],
                                       stdout=subprocess.PIPE, text=True)
            processes.append(process)
            self.assertTrue(select.select([process.stdout], [], [], 12)[0])
            self.assertEqual(process.stdout.readline().strip(), "contended")
            write(memory, data)

        try:
            with mock.patch.object(AccountMemory, "_write", during_write):
                plan.apply(token)
            process, = processes
            self.assertEqual(process.wait(timeout=12), 0)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
        records = self.memory.read()[1]["accounts"].values()
        self.assertEqual({r["account_id"]: r["five_hour_used_pct"] for r in records}, {"office": None, "new": 42})

    def test_memory_removal_relist_same_id_no_old_credential_or_operation(self):
        snapshot = self.capture(catalog())
        plan = self.plan(snapshot, "codex")
        pid = self.apply(plan)
        directory = self.manager.directory(pid)
        auth = directory / "codex/auth.json"
        auth.parent.mkdir()
        auth.write_text("opaque existing file")
        saved = self.manager.read(directory)
        saved.pop("restore_login")
        saved.pop("login_required")
        self.manager.save(directory, saved)
        status, _ = self.memory.remove("codex", "office", snapshot["captured_at"], {},
                                       account_label="one@example.com")
        self.assertEqual(status, 200)
        self.assertEqual(self.view.action_catalog(), [])
        self.assertEqual(plan.preview()[0], "relist")
        with self.assertRaises(meta.BackupError):
            self.apply(plan)
        self.assertEqual(self.apply(plan, relist=True), pid)
        self.assertEqual(auth.read_text(), "opaque existing file")
        for refresh in (True, False):
            with self.assertRaises(codex_accounts.ActionError):
                self.manager.prepare(pid, refresh_only=refresh)
        self.assertTrue(self.manager.read(directory)["login_required"])

    def test_terminal_only_agy_account_survives_late_report_and_selected_restore(self):
        from agent_monitor.accounts import agy_terminal
        old, target = self.client(self.old, "agy"), self.client(self.new, "agy")
        with old.edit() as state:
            state["profiles"] = {}
        empty = self.plan(self.capture(), "agy")
        self.assertEqual(empty.preview()[0], "absent")
        token = empty.preview()[1]
        with old.edit() as state:
            state["profiles"] = {"d"*32: new_profile("d"*32, "Independent")}
        register = self.plan(self.capture(), "agy")
        stale = register.preview()[1]
        payload = json.dumps({"email": "visible@example.net", "quota": {"daily": {"remaining_fraction": 0.43}}})
        quota = agy_terminal.parse(payload.encode(), NOW)
        self.assertTrue(agy_terminal.save(target, quota))
        self.assertFalse((target.folder / "accounts.json").exists())
        for action, confirm in [(empty, token), (register, stale)]:
            with self.assertRaises(meta.BackupError):
                action.apply(confirm)
        self.assertEqual(empty.preview()[0], "keep")
        pid = self.apply(register)
        self.assertEqual(set(target.read()["profiles"]), {"native", pid})
        self.assertEqual(agy_terminal.read(target), quota)
        self.assertTrue(agy_terminal._eligible(target.read()))

    def test_accepted_native_subject_survives_switch_backup_and_restore(self):
        from agent_monitor.accounts import agy_terminal, agy_native
        source, target = self.client(self.old, "agy"), self.client(self.new, "agy")
        def report(mail):
            data = json.dumps({"email":mail, "quota":{"week":{"remaining_fraction":0.5}}})
            return agy_terminal.parse(data.encode(), NOW)
        a = report("original@example.org")
        with source.edit() as state:
            state["profiles"]["native"].update(name="Registered", quota=dict(a, source=agy_native.SOURCE),
                                                 automatic=True)
        self.assertTrue(agy_terminal.save(source, report("other@example.org")))
        snap = self.capture()
        self.assertNotIn("other@example.org", json.dumps(snap))
        restored = self.plan(snap, "agy")
        self.assertEqual(self.apply(restored), "native")
        profile = target.read()["profiles"]["native"]
        self.assertFalse(profile["automatic"])
        self.assertEqual(profile["restored_email"], "original@example.org")
        self.assertTrue(agy_terminal.save(target, a))
        self.assertEqual(agy_native.expected(target, profile), "original@example.org")

    def grok_registration(self):
        from agent_monitor.accounts import grok_observe, grok_metrics
        source = self.client(self.old, "grok")
        person = dict(email="A@example.org", account_id="user-A", workspace="team-A")
        seen = dict(person, source=grok_metrics.LOGIN, observed_at=NOW.isoformat(), extra="excluded")
        plan = dict(source=grok_observe.SOURCE, observed_identity=seen, observed_at=seen["observed_at"],
                    windows=[dict(label="每周套餐额度", unit="percent", remaining=68,
                                  reset_at=(NOW + timedelta(days=1)).isoformat())])
        with source.edit() as state:
            native = state["profiles"]["native"]
            native["name"] = "Registered"
            op = dict(action="quota", status="running")
            client_policy.finish(state, native, op, dict(status="completed", scope="none",
                                                       native_quota=plan, native_epoch="epoch-A"), "grok")
            self.assertEqual(op["status"], "completed")
            native["automatic"] = True
        return source, person

    def test_grok_backup_keeps_only_the_confirmed_account_team_and_email(self):
        from agent_monitor.accounts import grok_observe, grok_terminal, grok_metrics
        from agent_monitor.cli.account_backup import _label
        source, person = self.grok_registration()
        target = self.client(self.new, "grok")
        other = dict(person, workspace="team-B", observed_at=NOW.isoformat(), source=grok_metrics.SOURCE)
        before = grok_terminal.generation(source)
        self.assertFalse(grok_terminal.save(source, other, source.read()["revision"]))
        self.assertNotEqual(grok_terminal.generation(source), before)
        snapshot = self.capture()
        plan = self.plan(snapshot, "grok")
        self.assertEqual(plan.row["identity"], person)
        for part in person.values():
            self.assertIn(part, _label(plan.source, "grok", plan.row))
        for excluded in ("team-B", "windows", "observed_at", "automatic", "excluded"):
            self.assertNotIn(excluded, json.dumps(plan.row))
        self.assertEqual(self.apply(plan), "native")
        p = target.read()["profiles"]["native"]
        self.assertEqual(p["restored_grok"], person)
        self.assertFalse(p["automatic"] or p["bound"] or p["identity"] or p["quota"] or p["last"])
        self.assertNotIn("native_plan", p)
        self.assertIsNone(grok_observe.expected(target, p))
        self.assertEqual(grok_observe.facts(target, p)[0], {})
        copy = meta.local_source("computer", root=self.new, catalog=[])
        self.assertEqual(copy["clients"]["grok"], [plan.row])
        self.assertEqual(plan.preview()[0], "keep")

    def test_grok_unqueried_directory_and_lost_plan_are_distinct(self):
        source = self.client(self.old, "grok")
        with source.edit() as state:
            state["profiles"]["native"]["name"] = "Registered"
        self.assertIsNone(self.plan(self.capture(), "grok").row["identity"])
        self.grok_registration()
        for missing in (True, False):
            with self.subTest(missing=missing):
                with source.edit() as state:
                    native = state["profiles"]["native"]
                    self.assertIn("native_epoch", native)
                    if missing:
                        del native["native_plan"]
                    else:
                        native["native_plan"] = None
                with self.assertRaises(meta.BackupError):
                    self.capture()

    def test_grok_registration_damage_or_conflict_stops_new_backup(self):
        source, person = self.grok_registration()
        for bad in (dict(person, workspace="team-B"), dict(person, email="broken"), {}, None):
            with source.edit() as state:
                state["profiles"]["native"]["restored_grok"] = bad
            with self.assertRaises(meta.BackupError):
                self.capture()
        with source.edit() as state:
            native = state["profiles"]["native"]
            native.pop("restored_grok")
            native["native_plan"]["windows"] = []
        with self.assertRaises(meta.BackupError):
            self.capture()

    def test_grok_rebuild_requires_new_evidence_even_for_the_same_login(self):
        from agent_monitor.accounts import grok_observe, grok_terminal, grok_metrics
        _, person = self.grok_registration()
        target = self.client(self.new, "grok")
        seen = dict(person, observed_at=(datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
                    source=grok_metrics.SOURCE)
        self.assertTrue(grok_terminal.save(target, seen, "initial"))
        plan = self.plan(self.capture(), "grok")
        self.assertEqual(plan.preview()[0], "keep")
        (target.folder / "history").mkdir(exist_ok=True)
        self.assertEqual(plan.preview()[0], "rebuild")
        self.assertEqual(self.apply(plan, rebuild=True), "native")
        p = target.read()["profiles"]["native"]
        self.assertTrue(p["disabled"])
        self.assertEqual(grok_terminal.observation(target)[0], seen)
        grok_observe.require_new_observation(p)
        self.assertIsNone(grok_observe.expected(target, p))
        self.assertEqual(grok_observe.facts(target, p)[0], {})

    def test_grok_old_api_identity_cannot_become_a_native_registration(self):
        source, target = self.client(self.old, "grok"), self.client(self.new, "grok")
        legacy = dict(account_id="user-A", service="grok", workspace="team-A")
        with source.edit() as state:
            state["profiles"]["native"]["identity"] = legacy
        plan = self.plan(self.capture(), "grok")
        self.assertEqual(plan.row["identity"], legacy)
        self.assertEqual(self.apply(plan), "native")
        p = target.read()["profiles"]["native"]
        self.assertNotIn("restored_grok", p)
        self.assertFalse(p["identity"] or p["automatic"] or p["bound"])

    def test_existing_grok_report_survives_empty_restore_and_add(self):
        from agent_monitor.accounts import grok_terminal, grok_metrics
        source, target = self.client(self.old, "grok"), self.client(self.new, "grok")
        with source.edit() as state:
            state["profiles"] = {}
        empty = self.plan(self.capture(), "grok")
        token = empty.preview()[1]
        with source.edit() as state:
            state["profiles"] = {"d"*32: new_profile("d"*32, "Independent")}
        register = self.plan(self.capture(), "grok")
        stale = register.preview()[1]
        value = dict(account_id="user1", workspace="dept", observed_at=NOW.isoformat(), source=grok_metrics.SOURCE)
        self.assertTrue(grok_terminal.save(target, value, "initial"))
        for action, confirm in [(empty, token), (register, stale)]:
            with self.assertRaises(meta.BackupError):
                action.apply(confirm)
        self.assertEqual(empty.preview()[0], "keep")
        pid = self.apply(register)
        self.assertEqual(set(target.read()["profiles"]), {"native", pid})
        self.assertEqual(grok_terminal.observation(target)[0]["account_id"], "user1")

    def test_restored_grok_name_allows_only_a_new_observation(self):
        from agent_monitor.accounts import grok_terminal
        source, target = self.client(self.old, "grok"), self.client(self.new, "grok")
        with source.edit() as state:
            state["profiles"]["native"].update(name="My terminal")
        self.assertEqual(self.apply(self.plan(self.capture(), "grok")), "native")
        self.assertTrue(grok_terminal.eligible(target.read()))
        self.assertIsNone(grok_terminal.observation(target)[0])
        self.assertFalse(target.read()["profiles"]["native"]["bound"])

    def test_explicit_empty_registry_never_removes_live_registrations(self):
        with self.store.edit() as state:
            state["profiles"] = {}
        plan = self.plan(self.capture())
        self.assertEqual(plan.preview()[0], "absent")
        self.apply(plan)
        self.assertEqual(self.client(self.new).read()["profiles"], {})
        with self.client(self.new).edit() as state:
            state["profiles"]["native"] = new_profile("native", "以后新增")
        self.assertEqual(plan.preview()[0], "keep")
        with self.assertRaises(meta.BackupError):
            self.apply(plan)
        self.assertIn("native", self.client(self.new).read()["profiles"])

    def test_shared_hold_yields_only_disabled_metadata(self):
        controls = self.old_manager.controls
        controls.root.mkdir(parents=True, exist_ok=True)
        (controls.root / "codex.json").write_text(json.dumps({
            "version": 1, "pause": {"id": "x"*32, "reason": "sensitive-receipt"}}))
        data = self.capture(catalog())
        self.assertNotIn("sensitive-receipt", json.dumps(data))
        row, = data["sources"][0]["codex"]
        self.assertTrue(row["restricted"])
        pid = self.apply(self.plan(data, "codex"))
        self.assertTrue(self.manager.read(self.manager.directory(pid))["disabled"])

    def test_partial_restore_rechecks_current_ownership_before_relisting(self):
        plan = self.plan(self.capture(catalog()), "codex")
        with mock.patch.object(AccountMemory, "_write", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.apply(plan)
        self.assertEqual(plan.preview()[0], "relist")
        stale = plan.preview()[1]
        self.memory.restore_identity("new@example.com", "office", NOW.isoformat(), lambda:None)
        with self.assertRaises(meta.BackupError):
            plan.apply(stale, relist=True)
        self.apply(plan, relist=True)
        self.assertEqual(len(self.view.action_catalog()), 2)
        self.assertEqual(len(list(meta.codex_records(self.new / "state"))), 1)
