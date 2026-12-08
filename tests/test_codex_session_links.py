"""Cross-account selections must not become per-account usage/quota claims."""
import contextlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from agent_monitor.contracts.usage import LoadedEntries
from agent_monitor.snapshots import exporter
from agent_monitor.quota import quota_service
from agent_monitor.quota import quota_applicability
from parsers import codex, codex_profiles
from agent_monitor import http_server as server
from agent_monitor.snapshots import statistics_snapshot
from tests import test_managed_codex_profiles as fixtures
from agent_monitor.ingestion.usage_archive import UsageArchive

SID = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


class SessionLinkTests(unittest.TestCase):
    setUp = fixtures.ManagedCodexTests.setUp
    profile = fixtures.ManagedCodexTests.profile
    session = fixtures.ManagedCodexTests.session
    collect = fixtures.ManagedCodexTests.collect

    def link(self, names=("alpha", "beta"), sid=SID):
        root = self.registry / "session-links"
        root.mkdir(parents=True, exist_ok=True)
        path = root / (sid + ".json")
        path.write_text(json.dumps({"schema_version": 1, "storage_account": names[0],
                                   "last_selected_account": names[-1], "account_names": list(names)}))
        return path

    def test_registry_change_invalidates_account_without_usage_reparse(self):
        self.session(self.profile("alpha"), SID, 10, 21)
        before, errors = self.collect()
        self.assertFalse(errors)
        self.assertEqual(before.session_metadata[0]["account"]["name"], "alpha")
        self.link()
        with mock.patch.object(self.loader, "parse_usage_file", side_effect=AssertionError("usage cache should remain valid")):
            after, errors = self.collect()
        self.assertFalse(errors)
        self.assertEqual(list(before), list(after))
        self.assertIsNone(after.session_metadata[0]["account"])
        snapshot = statistics_snapshot.write_snapshot(self.root / "snapshot.sqlite3", after)
        loaded = LoadedEntries(snapshot["usage_entries"], session_metadata=snapshot["session_metadata"])
        views = server.create_views(usage_source=self.loader)
        with mock.patch("agent_monitor.http_server.hub.enabled", return_value=False), mock.patch.object(self.loader, "load_all_entries", return_value=loaded):
            self.assertIsNone(server.sessions_endpoint({"range": ["all"]}, views=views)[0]["account"])
            self.assertIsNone(server.session_detail(SID, query={"range": ["all"]}, views=views)["meta"]["account"])

    def test_retained_and_readonly_metadata_are_invalidated_after_rollout_removal(self):
        home = self.profile("alpha")
        self.session(home, SID, 10, 21)
        before, _ = self.collect()
        (home / "sessions" / (SID + ".jsonl")).unlink()
        (home / "state_5.sqlite").unlink()
        self.link()
        for read_only in (True, False):
            archive = UsageArchive(self.root / "archive.sqlite3")
            entries, _ = self.loader.load_archived_entries(archive, [], False, read_only)
            self.assertEqual(list(before), list(entries))
            self.assertIsNone(archive.session_metadata[0]["account"])
        persisted = UsageArchive(self.root / "archive.sqlite3")
        persisted.read()
        self.assertIsNone(persisted.session_metadata[0]["account"])

    def test_default_managed_and_archived_quota_cache_excludes_mixed_uuid(self):
        for name, archived in (("default", False), ("alpha", False), ("beta", True)):
            with self.subTest(name=name):
                home = self.default if name == "default" else self.profile(name)
                self.session(home, SID, 10, 82, archived=archived)
                folder = home / ("archived_sessions" if archived else "sessions")
                path = self.registry / "session-links" / (SID + ".json")
                if path.exists():
                    path.unlink()
                self.assertEqual(codex.load_rate_limits(folder, home / "state_5.sqlite").five_hour_pct, 82)
                self.link((name, "selected"))
                self.assertIsNone(codex.load_rate_limits(folder, home / "state_5.sqlite"))
                self.session(home, OTHER, 4, 21, archived=archived)
                self.assertEqual(codex.load_rate_limits(folder, home / "state_5.sqlite").five_hour_pct, 21)

    def test_invalid_record_and_registry_are_unknown_with_source_errors(self):
        self.session(self.profile("alpha"), SID, 10, 21)
        path = self.link()
        path.write_text("{broken")
        entries, errors = self.collect()
        self.assertIsNone(entries.session_metadata[0]["account"])
        self.assertTrue(any(e["stage"] == "session_links" for e in errors))
        self.assertIsNone(quota_service.managed_codex_rate_limits()[0]["five_hour_pct"])
        self.assertEqual(quota_service.managed_codex_rate_limits()[0]["query_state"], "unknown")
        path.unlink()
        path.parent.rmdir()
        path.parent.write_text("not a directory")
        links = codex_profiles.session_links()
        self.assertTrue(links.unavailable)
        self.assertTrue(links.errors)
        self.assertIsNone(codex.load_rate_limits(self.registry / "alpha/codex/sessions"))

    def test_default_home_log_after_switch_cannot_replace_member_readings(self):
        # Alpha wrote the native rollout. Beta is now signed in. Only the
        # private managed home and the saved active query identify their reader.
        self.session(self.default, SID, 10, 5)
        self.session(self.profile("alpha"), OTHER, 20, 21)
        beta = quota_service.accounts.Account("shared-workspace", "beta@example.test")
        stamp = "2026-09-30T00:00:00Z"
        confirmed = {"account_id": beta.account_id, "account_label": beta.label, "five_hour_pct": 98,
                     "updated_at": stamp, "quota_observation": {"source": "active_query", "observed_at": stamp}}
        def pages(blocks):
            admission = SimpleNamespace(admitted=[SimpleNamespace(host=str(i), meta={"rate_limits": {"codex": block}})
                                                  for i, block in enumerate(blocks)])
            memory = server.QUOTA_VIEW.memory
            with mock.patch.object(memory, "path", self.root / "memory.json"), \
                 mock.patch.object(server.COLLECTION, "admission", return_value=contextlib.nullcontext(admission)):
                overview = server.QUOTA_VIEW.from_admission(admission)["codex"]["accounts"]
                cards = server.collection_endpoint({"scope": ["codex-accounts"]})["accounts"]
            return [dict((row["account_label"], row["five_hour_used_pct"]) for row in rows) for rows in (overview, cards)]
        read_credential = quota_service.accounts.codex_account
        with mock.patch.object(quota_service.accounts, "codex_account",
                               side_effect=lambda path=None: read_credential(path) if path else beta), \
             mock.patch.object(quota_service.accounts, "claude_account", return_value=None), \
             mock.patch.object(quota_service.quota_refresh, "load_rate_limits", side_effect=AssertionError("provider")), \
             mock.patch.object(server.hub, "enabled", return_value=False):
            passive = quota_service.rate_limits(root=self.root)["codex"]
            self.assertEqual(passive["five_hour_pct"], 5)  # Raw log remains inspectable.
            self.assertEqual(passive["managed_accounts"][0]["quota_observation"]["managed_account"],
                             {"account_id": "shared-workspace", "email": "alpha@example.test", "private_since": "2025-06-15T15:06:40+00:00"})
            only = {"alpha@example.test": 21, beta.label: None}
            self.assertEqual(pages([passive]), [only, only])
            no_source = {key: value for key, value in passive.items() if key != "quota_observation"}
            self.assertEqual(pages([no_source]), [only, only])
            both = {**only, beta.label: 98}
            self.assertEqual(pages([confirmed, passive]), [both, both])
            self.assertEqual(pages([passive]), [both, both])  # Saved, attributed 98% still wins.
            with mock.patch.object(quota_service, "read_cache", return_value={"codex": confirmed}):
                self.assertEqual(quota_service.rate_limits(root=self.root)["codex"]["five_hour_pct"], 98)

    def test_prior_session_cache_with_no_binding_cannot_block_an_older_verified_observation(self):
        from agent_monitor.quota import account_memory, quota_sync
        memory = account_memory.AccountMemory(self.root / "account-memory.json")
        latest, earlier = "2026-10-02T00:00:00Z", "2026-10-01T00:00:00Z"
        who = {"account_id": "workspace", "account_label": "beta@example.test"}
        unbound = dict(who, five_hour_pct=5, updated_at=latest, quota_observation={
            "source": "codex_session", "observed_at": latest, "session_id": SID})
        verified = dict(who, five_hour_pct=98, updated_at=earlier,
                        quota_observation={"source": "active_query", "observed_at": earlier})
        # A pre-fix remembered record retained only the session ID and source.
        record = {**dict.fromkeys(account_memory.ENTRY_FIELDS), **who, "provider": "codex",
                  "observed_at": latest, "five_hour_used_pct": 5, "quota_observation": unbound["quota_observation"]}
        key = account_memory.account_key("codex", record)
        memory.path.write_text(json.dumps({"version": 2, "accounts": {key: record}}))
        view = type(server.QUOTA_VIEW)(memory, None)
        empty = {"codex": {"accounts": []}}
        view.merge_remembered(empty)
        row = empty["codex"]["accounts"][0]
        self.assertIsNone(row["five_hour_used_pct"])
        self.assertTrue(row["unverified_session"])
        self.assertEqual(row["recorded_at"], latest)
        self.assertTrue(memory.upsert({"codex": {"accounts": [{**row, "unverified_session": False,
            "five_hour_used_pct": 98, "updated_at": earlier, "quota_observation": verified["quota_observation"]}]}},
            expected_delete_epoch=0))
        self.assertEqual(memory.read()[1]["accounts"][key]["five_hour_used_pct"], 98)
        # The Hub also combines the admitted export with a previous active query.
        manager = quota_sync.Manager(self.root / "machine-quota.json")
        machine = SimpleNamespace(is_self=False, ssh_host="fixture", name="fixture")
        current = SimpleNamespace(host="fixture", meta={"rate_limits": {"codex": unbound}, "source_host_identity": "fixture"})
        manager.records["fixture"] = {"ssh_host": "fixture", "attempted_at": earlier, "error": None,
            "payload": {"source_host_identity": "fixture", "rate_limits": {"codex": verified}}}
        self.assertEqual(manager.merge(current, machine)["codex"]["five_hour_pct"], 98)
        # A copy into another member or workspace is no longer attributable.
        bound = {**unbound["quota_observation"], "managed_account": {"account_id": "workspace", "email": "beta@example.test"}}
        self.assertEqual(quota_applicability.codex_observation_rank({**who, "quota_observation": bound}), -1)
        bound["managed_account"]["private_since"] = earlier
        for account_id, label in (("other", who["account_label"]), ("workspace", "alpha@example.test")):
            self.assertEqual(quota_applicability.codex_observation_rank({"account_id": account_id, "account_label": label,
                                                                       "quota_observation": bound}), -1)

    def test_managed_quota_needs_exclusive_roots_and_an_identity_existing_at_observation(self):
        alpha, beta, gamma = (self.profile(n) for n in ("alpha", "beta", "gamma"))
        self.session(alpha, SID, 10, 5)
        self.session(gamma, OTHER, 20, 69, archived=True)
        def rows():
            return {b["account_profile"]: b for b in quota_service.managed_codex_rate_limits(root=self.root)}
        def bound(block):
            return quota_applicability.codex_observation_rank(block) == 1
        for child in ("sessions", "archived_sessions"):
            with self.subTest(child=child):
                link = beta / child
                link.symlink_to(alpha / "sessions", target_is_directory=True)
                result = rows()
                self.assertFalse(bound(result["alpha"]))
                self.assertFalse(bound(result["beta"]))
                self.assertTrue(bound(result["gamma"]))
                self.assertEqual(result["gamma"]["five_hour_pct"], 69)
                link.unlink()
        self.assertTrue(bound(rows()["alpha"]))
        # An invalid linked home is excluded from account reads but can share Alpha's files.
        alias = self.registry / "linked"
        alias.symlink_to(alpha.parent, target_is_directory=True)
        self.assertFalse(bound(rows()["alpha"]))
        alias.unlink()
        registry = alpha.parent / "profile.json"
        value = json.loads(registry.read_text())
        value["identity"]["email"] = "reassigned@example.test"
        registry.write_text(json.dumps(value))
        # Drop stale credentials to isolate the registration-time check.
        (alpha / "auth.json").unlink()
        os.utime(registry, (1790900000, 1790900000))
        self.assertFalse(bound(rows()["alpha"]))

    def test_single_selection_allows_quota_and_registry_read_once_per_export(self):
        self.session(self.profile("alpha"), SID, 10, 21)
        self.session(self.profile("beta"), OTHER, 20, 82, archived=True)
        self.link(("alpha",))
        with mock.patch("parsers.codex_profiles.session_links", wraps=codex_profiles.session_links) as read,\
             mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=AssertionError("no provider")):
            blocks = quota_service.managed_codex_rate_limits()
        self.assertEqual(read.call_count, 1)
        self.assertEqual([b["five_hour_pct"] for b in blocks], [21, 82])

    def test_cached_passive_is_removed_but_active_identity_survives(self):
        self.link()
        links = codex_profiles.session_links()
        cases = [({}, False), ({"source": "codex_session", "session_id": SID}, False),
                 ({"source": "codex_session", "session_id": OTHER}, True),
                 ({"source": "active_query"}, True)]
        for observation, expected in cases:
            with self.subTest(observation=observation):
                block = {"account_id": "alpha", "quota_observation": observation, "five_hour_pct": 82}
                self.assertEqual(links.accepts_cached_quota(block), expected)
                cache = self.root / "quota.json"
                cache.write_text(json.dumps({"codex": block}))
                quota_service.save_cache(cache, {}, session_links=links)
                stored = json.loads(cache.read_text())
                self.assertEqual("codex" in stored, expected)
                if expected:
                    self.assertEqual(stored["codex"], block)

    def test_default_export_does_not_restore_old_passive_snapshot(self):
        self.session(self.default, SID, 10, 82)
        self.link(("default", "alpha"))
        account = quota_service.accounts.Account("workspace", "default@example.test", None)
        cache = {"codex": {"account_id": account.account_id, "account_label": account.label,
                          "five_hour_pct": 82, "updated_at": "2099-01-01T00:00:00Z"}}
        with mock.patch("agent_monitor.hub_config.enabled", return_value=True), mock.patch.object(exporter, "ROOT", self.root),\
             mock.patch("agent_monitor.quota.quota_service.read_cache", return_value=cache),\
             mock.patch("agent_monitor.quota.quota_service.accounts.codex_account", return_value=account),\
             mock.patch("agent_monitor.quota.quota_service.accounts.claude_account", return_value=None),\
             mock.patch("agent_monitor.quota.quota_service.claude_status.load_rate_limits", return_value=None),\
             mock.patch("agent_monitor.quota.quota_service.quota_refresh.load_rate_limits", side_effect=AssertionError("no provider")):
            block = exporter._rate_limits(refresh=False)["codex"]
        self.assertTrue(block is None or block.get("five_hour_pct") is None)

    def test_session_cli_reader_excludes_mixed_uuid(self):
        self.session(self.default, SID, 10, 82)
        self.link(("default", "alpha"))
        with self.assertRaisesRegex(ValueError, "mixed or unverified"):
            codex.load_session_rate_limits(SID)

    def test_observation_keeps_uuid_and_gui_preserves_active_reading(self):
        self.session(self.profile("alpha"), SID, 10, 21)
        block = quota_service.managed_codex_rate_limits()[0]
        self.assertEqual(quota_applicability.observation(block["quota_observation"])["session_id"], SID)
        self.link().write_text("invalid")
        active = {"account_id": "workspace", "account_label": "alpha@example.test", "five_hour_pct": 42,
                  "quota_observation": {"source": "active_query", "observed_at": "2026-10-01T00:00:00Z"}}
        with mock.patch("agent_monitor.runtime.hub.request_quota_refresh", return_value={"codex": active}):
            result = exporter._gui_rate_limits()["codex"]
        for key, value in active.items():
            self.assertEqual(result[key], value)
        self.assertNotIn("refresh_error", result)
        passive = dict(active, quota_observation={"source": "codex_session", "session_id": SID})
        with mock.patch("agent_monitor.runtime.hub.request_quota_refresh", return_value={"codex": passive}):
            result = exporter._gui_rate_limits()["codex"]
        self.assertIsNone(result["five_hour_pct"])
        self.assertEqual(result["account_id"], passive["account_id"])
        self.assertEqual(result["account_label"], passive["account_label"])
