"""Run the scheduled reader and official wire format against a local fixture peer."""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

from agent_monitor import hub_config
from agent_monitor.accounts.upstream_controls import Controls
from agent_monitor.network import automatic_egress, network_policy
from agent_monitor.quota import codex_quota, quota_refresh, quota_service, quota_unavailable as policy

from parsers import accounts, codex_profiles


real_installation = policy.installation
real_discover = codex_profiles.discover


WIRE_503 = ("failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage"
            " failed: 503 Service Unavailable; content-type=text/html; body=<html>unavailable</html>")
WIRE_TRANSPORT = ("failed to fetch codex rate limits: error sending request for url "
                  "(https://chatgpt.com/backend-api/wham/usage)")


def fixture_bridge_status(client_file, route):
    # The bridge's /status returns only connections visible to this scope.
    # The shared batch can have a sibling's connection when the reader has none.
    scope = urlsplit(route).username.partition(".")[2]
    connected = scope in json.loads(client_file.read_text())["fixtureConnectedScopes"]
    at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    event = {"scope": scope, "target": "https://chatgpt.com", "route": "DIRECT",
             "result": "connected", "at": at, "generation": 2}
    return {"generation": 2, "coverage": "recent_connections_only", "events": [event] if connected else [],
            "transport_quota_only_observed": connected and scope in {"auto-" + "b"*32, "auto-" + "c"*32}}


class ScheduledReaderFixture(unittest.TestCase):
    def setUp(self):
        from tests.test_quota_refresh import ProviderTests
        ProviderTests.setUp(self)  # Isolates discovery and rejects reads from real provider roots.
        self.auth = accounts.CODEX_AUTH
        self.auth.parent.mkdir()
        claim = base64.urlsafe_b64encode(b'{"email":"one@example.test"}').decode().rstrip("=")
        self.auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "account_id": "workspace", "id_token": "fixture." + claim + ".fixture",
            "access_token": "synthetic", "refresh_token": "synthetic-refresh"}}))
        self.account = accounts.codex_account(self.auth)
        self.controls = Controls(self.root / "state/upstream_controls")
        self.route = "http://agent-monitor.auto-" + "a"*32 + ":fixture@127.0.0.1:9"
        self.narrow = self.route.replace("a"*32, "b"*32)
        self.batch = mock.Mock(quota_egress=("DIRECT", "e"*64), quota_generation=2, renewal_available=True)
        self.batch.environment.side_effect = lambda: {**os.environ, network_policy.INTERNAL: self.route}
        self.batch.replacement_environment.side_effect = lambda: {**os.environ, network_policy.INTERNAL: self.narrow}
        self.batch.transport_environment.return_value = None
        self.response = self.auth.parent / "response.json"
        self.response.write_text(json.dumps({"error": {"code": -32603, "message": WIRE_503}}))
        shim = self.root / ".local/libexec/agent-shims/codex"
        shim.parent.mkdir(parents=True)
        shim.write_text("#!" + sys.executable + "\n" + """
import json, os, sys
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    with (home / "calls").open("a") as f:
        print(m["method"], file=f)
    switch = home / ("change-on-" + m["method"].replace("/", "-"))
    if switch.is_file():
        target, content = json.loads(switch.read_text())
        Path(target).write_text(content)
        switch.unlink()
    with (home / "routes").open("a") as f:
        from urllib.parse import urlsplit
        print(urlsplit(os.environ.get("AGENT_MONITOR_PROXY_INTERNAL", "")).username, file=f)
    if m["method"] == "account/rateLimits/read":
        value = json.loads((home / "response.json").read_text())
    elif (home / "client.json").exists():
        client = json.loads((home / "client.json").read_text())
        if m["method"] == "config/read":
            user = client["fixtureUserConfig"]
            session = {}
            for flag, argument in zip(sys.argv, sys.argv[1:]):
                if flag == "-c" and argument.startswith("chatgpt_base_url="):
                    session["chatgpt_base_url"] = json.loads(argument.split("=", 1)[1])
            result = {"config": {"chatgpt_base_url": "https://chatgpt.com/backend-api/", **user, **session},
                      "origins": {}}
            if m["params"]["includeLayers"]:
                result["layers"] = [{"name": {"type": "sessionFlags"}, "config": session},
                                    {"name": {"type": "user", "profile": None}, "config": user},
                                    {"name": {"type": "system"}, "config": {}}]
        else:
            result = client[m["method"]]
        value = {"result": result}
    else:
        value = {"result": {}}
    print(json.dumps({"id": m["id"], **value}), flush=True)
""")
        shim.chmod(0o700)
        # Cross the real bounded child-process boundary. Replace only host/bridge
        # observations and machine configuration, never its RPC or control state.
        bootstrap = """
import os, runpy, sys, time
from pathlib import Path
from agent_monitor.network import automatic_egress
from agent_monitor.quota import quota_unavailable
# In the expiry test, advance only the synthetic reader's wall clock. Keep
# the original credential bytes and the process's real monotonic deadline.
clock = Path(os.environ["CODEX_HOME"]) / "clock-offset"
if clock.exists():
    real_time = time.time
    offset = int(clock.read_text())
    time.time = lambda: real_time() + offset
automatic_egress.check_renewal_route = lambda env: True
if "--fixture-exporter" in sys.argv:
    sys.argv.remove("--fixture-exporter")
    quota_unavailable.hub_config.local_machine = lambda: None
    quota_unavailable.self_certified_host_identity = lambda: "host"
    quota_unavailable.exporter_identity = lambda root: "d"*64
else:
    quota_unavailable.installation = lambda root, **kwargs: "1"*64
sys.argv[0] = "agent_monitor.quota.quota_refresh"
runpy.run_module(sys.argv[0], run_name="__main__")
"""
        def observe(_route):
            at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            return {"generation": 2, "coverage": "recent_connections_only", "events": [
                {"target": "https://chatgpt.com", "route": "DIRECT", "result": "connected", "at": at, "generation": 2}]}
        for patch in (mock.patch.object(policy, "installation", return_value="1"*64),
                      mock.patch.object(hub_config, "quota_interval", return_value=600),
                      mock.patch.object(automatic_egress, "Batch", return_value=self.batch),
                      mock.patch.object(network_policy, "observations", side_effect=observe),
                      mock.patch.object(network_policy, "endpoint", side_effect=lambda: network_policy._selected_route.get() or self.route),
                      mock.patch.object(quota_service.claude_status, "load_rate_limits", return_value=None),
                      mock.patch.object(quota_refresh, "module_command",
                          side_effect=lambda mod, *args: [sys.executable, "-c", bootstrap, *map(str, args)]),
                      mock.patch.object(accounts, "claude_account", return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)

    def tick(self):
        return quota_service.rate_limits(refresh=True, root=self.root, scheduled=True, automatic=True)["codex"]

    def count(self):
        return (self.auth.parent / "calls").read_text().splitlines().count("account/rateLimits/read")

    def initial(self):
        result = self.tick()
        self.assertEqual(result["query_state"], "paused")
        state = self.controls.read("codex")
        failure = state["pause"]["failure"]
        self.assertEqual((failure.get("http_status"), failure.get("official_quota_503")), (503, True))
        self.assertEqual(failure.get("quota_egress_sha256"), "e"*64)
        self.assertEqual(self.count(), 1)
        return state

    def due(self, state):
        state["pause"]["at"] -= 601
        self.controls._save("codex", state)

    def offer_peer_balance(self):
        from agent_monitor.quota import quota_coordination
        # A missing local index would make usage unknown and reject the offer.
        with closing(sqlite3.connect(self.auth.parent / "state_5.sqlite")) as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads(id, rollout_path, creator_account_id, creator_user_id,"
                       " updated_at INTEGER, model_provider TEXT)")
        host = "host-v1:" + "a"*64
        for patch in (mock.patch.object(hub_config, "account_quota_coordination", return_value=True),
                      mock.patch.object(quota_coordination, "_host_identity", return_value=host)):
            patch.start()
            self.addCleanup(patch.stop)
        key = quota_coordination.identity(self.account.account_id, self.account.label)
        now = time.time()
        offer = {"target": host, "readings": {key: [now - 60, now + 300]}}
        quota_coordination.receive(json.dumps(offer), host, self.root)

    def check_peer_arrival(self, state, *, after_claim=False, fixed=False, too_old=False, registered=False):
        from agent_monitor.quota import quota_coordination
        self.due(state)
        self.successful_response()
        self.offer_peer_balance()
        self.batch.reset_mock()
        at = time.time()
        host = "host-v1:" + "a"*64
        observed = at - (150 if too_old else 60)
        key = quota_coordination.identity(self.account.account_id, self.account.label)
        offer = json.dumps({"target": host, "readings": {key: [observed, at + 300]}})
        path = self.root / "state" / quota_coordination.FILE
        path.unlink()

        def stamp(seconds):
            return datetime.fromtimestamp(at - seconds, timezone.utc).isoformat()

        settings = hub_config.configuration()
        settings.pop("native_codex_quota_after_use_since", None)
        snapshot = self.root / "state/quota_snapshot.json"
        first = json.loads(snapshot.read_text())
        if not fixed:
            first["codex"]["quota_update"].update(follow_used=True, last_used_at=stamp(120))
            snapshot.write_text(json.dumps(first))
            settings["native_codex_quota_after_use_since"] = stamp(300)
        config = self.root / "active.json"
        config.write_text(json.dumps(settings))
        original = Controls.acquire

        def arrive(controls, provider, **kwargs):
            if not kwargs.get("probe_pause_id"):
                return original(controls, provider, **kwargs)
            if after_claim:
                lease = original(controls, provider, **kwargs)
            quota_coordination.receive(offer, host, self.root)
            return lease if after_claim else original(controls, provider, **kwargs)

        with mock.patch.object(hub_config, "CONFIG_PATH", config):
            with mock.patch.object(Controls, "acquire", arrive):
                row = self.tick()
            self.batch.environment.assert_called_once()
            self.assertTrue(path.is_file())
            if fixed or registered or after_claim or too_old:
                self.assertEqual(self.count(), 2)
                self.assertEqual(row["query_state"], "succeeded", row.get("refresh_error"))
                self.assertNotIn("pause", self.controls.read("codex"))
                return
            self.assertEqual(self.count(), 1)
            self.assertEqual(row["refresh_pause"]["id"], state["pause"]["id"])
            self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])
            self.assertEqual(row["refresh_attempted_at"], first["codex"]["refresh_attempted_at"])
            saved = json.loads(snapshot.read_text())["codex"]["quota_update"]
            self.assertEqual(saved["update_reason"], "peer_covered")
            self.assertEqual(saved["peer_coverage"]["observed_at"], observed)
            self.assertFalse(saved["usage_pending"])
            # Even after losing the offer, only later use can wake this login.
            path.unlink()
            self.batch.reset_mock()
            self.tick()
            self.batch.environment.assert_not_called()
            fresh = json.loads(snapshot.read_text())
            fresh["codex"]["quota_update"]["last_used_at"] = stamp(10)
            snapshot.write_text(json.dumps(fresh))
            self.assertEqual(self.tick()["query_state"], "succeeded")
            self.assertEqual(self.count(), 2)

    def source_evidence(self):
        from agent_monitor.quota import quota_recovery
        from agent_monitor.snapshots import exporter, generation
        from scripts import verify_quota_updates as verifier
        with mock.patch.object(exporter, "ROOT", self.root), \
                mock.patch.object(generation, "self_certified_host_identity", return_value="host"):
            card = quota_recovery.local_status(incident=True)
        return verifier.source_incident(dict(card, machine="reader"), "reader")

    def check_source_result(self, before):
        from scripts import verify_quota_updates as verifier
        after = self.source_evidence()
        report = {"accounts": {before["member"]: {"active": True}}}
        baseline = {"source_incident": before}
        self.assertIsNotNone(before["pause"])
        self.assertEqual(verifier.source_findings(after, report, baseline), [])
        self.assertTrue(before["location_binding"])
        self.assertEqual(after["recovery"]["location_binding"], before["location_binding"])
        # A later release can legitimately replace last_pause. The original
        # baseline must still distinguish a missing or substituted location.
        saved = self.controls.read("codex")
        try:
            state = self.controls.read("codex")
            original = state["last_recovery"].pop("original_pause")
            self.assertEqual(state["last_pause"]["id"], original["id"])
            self.controls._save("codex", state)
            self.assertEqual(verifier.source_findings(self.source_evidence(), report, baseline), [])
            for conflict in (dict(original, id="different"), {}, None):
                state["last_recovery"]["original_pause"] = conflict
                self.controls._save("codex", state)
                self.assertIn("original_source_recovery_unverified", {
                    item["reason"] for item in verifier.source_findings(self.source_evidence(), report, baseline)})
            state["last_recovery"]["original_pause"] = original
            state["last_pause"] = {"id": "newer"}
            self.controls._save("codex", state)
            self.assertEqual(verifier.source_findings(self.source_evidence(), report, baseline), [])
            failure = state["last_recovery"]["original_pause"]["failure"]
            for location in ("d" * 64, None):
                failure["source_digest"] = location
                self.controls._save("codex", state)
                self.assertIn("original_source_recovery_unverified", {
                    item["reason"] for item in verifier.source_findings(self.source_evidence(), report, baseline)})
        finally:
            self.controls._save("codex", saved)
        for key in ("pause", "machine", "operation", "member"):
            wrong = dict(after, recovery=dict(after["recovery"], **{key: "other"}))
            self.assertIn("original_source_recovery_unverified",
                          {item["reason"] for item in verifier.source_findings(wrong, report, baseline)})

    def restore_registration(self, workspace):
        from agent_monitor.accounts import account_metadata
        from agent_monitor.accounts.account_restore import Restore, selections
        previous = self.root / "previous"
        (previous / "state").mkdir(parents=True)
        entry = dict(account_label=self.account.label, account_id=workspace, account_state="known")
        with mock.patch.object(hub_config, "local_machine", return_value=None), \
                mock.patch.object(hub_config, "enabled", return_value=False):
            source = account_metadata.local_source("old", root=previous, catalog=[entry])
            snapshot = account_metadata.snapshot([source], datetime.now(timezone.utc))
            key, = [k for k, (_, agent, _) in selections(snapshot).items() if agent == "codex"]
            plan = Restore(snapshot, key, root=self.root)
            kind, confirmation = plan.preview()
            self.assertEqual(kind, "add")
            return plan.apply(confirmation)

    def check_release_after_exclusion(self, state, *, unrelated=False, restore=False):
        from agent_monitor.accounts.codex_accounts import Manager
        manager = Manager(self.root / "state/codex-accounts")
        self.addCleanup(manager.close)
        target = (self.account.label, "other") if unrelated else (self.account.label, self.account.account_id)
        profile = None if restore else manager.add(*target)
        self.due(state)
        self.offer_peer_balance()
        self.successful_response()
        cache = self.root / "state/quota_snapshot.json"
        saved = []
        resume = Controls.resume

        def exclude_before_lock(controls, *args, **kwargs):
            # The read has been saved and checked. The operator wins the
            # same lock just before the separate decision to release.
            saved.append(quota_service.read_cache(cache)["codex"])
            if restore:
                self.restore_registration(target[1])
            else:
                manager.set_disabled(profile["id"], True, None)
            return resume(controls, *args, **kwargs)

        with mock.patch.object(Controls, "resume", exclude_before_lock):
            result = self.tick()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["five_hour_pct"], 17)
        self.assertEqual(self.count(), 2)
        self.controls = Controls(self.controls.root)
        current = self.controls.read("codex")
        self.assertEqual(current["last_recovery"]["ok"], unrelated)
        self.assertEqual(current["last_recovery"]["request"]["pause_id"], state["pause"]["id"])
        if unrelated:
            self.assertNotIn("pause", current)
            self.assertEqual(result["query_state"], "succeeded")
        else:
            self.assertEqual(current["pause"]["id"], state["pause"]["id"])
            self.assertNotIn("quota_rechecked_at", current["pause"])
            self.assertEqual(result["query_state"], "paused")
            spent = current["pause"]["probe_attempt"]["id"]
            if not restore:
                manager.set_disabled(profile["id"], False, None)
            self.tick()
            self.assertEqual(self.controls.read("codex")["pause"]["probe_attempt"]["id"], spent)
            self.assertEqual(self.count(), 2)
        persisted = quota_service.read_cache(cache)["codex"]
        self.assertEqual(persisted["five_hour_pct"], 17)
        self.assertEqual(persisted["quota_observation"], saved[0]["quota_observation"])

    def check_changed_evidence_after_readback(self, state, change):
        self.due(state)
        self.offer_peer_balance()
        self.successful_response()
        resume = Controls.resume

        def before_lock(controls, *args, **kwargs):
            current = controls.read("codex")
            if change in ("identity", "generation"):
                auth = json.loads(self.auth.read_text())
                if change == "identity":
                    auth["tokens"]["account_id"] = "different-workspace"
                else:
                    auth["tokens"]["access_token"] += "-rotated"
                self.auth.write_text(json.dumps(auth))
            elif change == "attempt":
                current["pause"]["probe_attempt"]["id"] = "f" * 32
                controls._save("codex", current)
            else:
                current["pause"]["failure"].pop("source_digest")
                controls._save("codex", current)
            return resume(controls, *args, **kwargs)

        with mock.patch.object(Controls, "resume", before_lock):
            result = self.tick()
        current = self.controls.read("codex")
        self.assertEqual(self.count(), 2)
        self.assertEqual(current["pause"]["id"], state["pause"]["id"])
        self.assertNotIn("quota_rechecked_at", current["pause"])
        self.assertIsNot((current.get("last_recovery") or {}).get("ok"), True)
        self.assertNotEqual(result["query_state"], "succeeded")

    def successful_response(self):
        self.response.write_text(json.dumps({"result": {"accountId": "workspace", "rateLimits": {
            "primary": {"usedPercent": 17, "resetsAt": int(time.time())+7200, "windowDurationMins": 300}}}}))

    def shared_profile(self, *, link_file=False, start_pause=None):
        folder = self.root / ".local/share/codex-accounts/portable"
        folder.mkdir(parents=True)
        home = folder / "codex"
        if link_file:
            home.mkdir()
            (home / "auth.json").symlink_to(self.auth)
            (home / "response.json").symlink_to(self.response)
            (home / "calls").symlink_to(self.auth.parent / "calls")
        else:
            self.auth.parent.rename(home)
            self.auth.parent.symlink_to(home, target_is_directory=True)
        if start_pause:
            start_pause()
        identity = {"account_id": "workspace", "email": "one@example.test", "subject": "fixture"}
        (folder / "profile.json").write_text(json.dumps({"schema_version": 1, "name": "portable", "identity": identity}))
        with closing(sqlite3.connect(self.auth.parent / "state_5.sqlite")) as db:
            db.execute("CREATE TABLE threads(id, rollout_path, creator_account_id, creator_user_id, updated_at INTEGER, model_provider TEXT)")
        self.successful_response()
        self.config = self.root / "selected-hub.json"
        self.fixed_config = hub_config.configuration()
        self.fixed_config.pop("native_codex_quota_after_use_since", None)
        self.config.write_text(json.dumps(self.fixed_config))
        for patch in (mock.patch.object(codex_profiles, "discover", real_discover),
                      mock.patch.object(hub_config, "CONFIG_PATH", self.config)):
            patch.start()
            self.addCleanup(patch.stop)
        settings = policy.quota_settings.read(self.root)
        policy.quota_settings.change(dict(revision=settings["revision"], selected=[settings["accounts"][0]["key"]]), self.root)
        return home

    def standby(self):
        self.config.write_text(json.dumps(dict(self.fixed_config, native_codex_quota_after_use_since="2020-01-01T00:00:00Z")))

    def check_later_registration(self, start_pause, *, standby):
        self.shared_profile(start_pause=start_pause)
        if standby:
            self.standby()
            self.offer_peer_balance()
        before = self.source_evidence()
        state = self.controls.read("codex")
        self.assertNotIn("account_profile", state["pause"]["failure"])
        self.due(state)
        result = self.tick()
        self.assertEqual(self.count(), 2)
        self.assertEqual(result["query_state"], "succeeded")
        profile, = result["managed_accounts"]
        self.assertEqual((profile["account_profile"], profile["five_hour_pct"]), ("portable", 17))
        self.assertEqual(profile["query_state"], "succeeded")
        saved = self.controls.read("codex")
        self.assertNotIn("pause", saved)
        self.assertIsNone(saved["last_recovery"]["request"]["profile"])
        self.assertTrue(saved["last_recovery"]["automatic"])
        self.check_source_result(before)
        self.tick()
        self.assertEqual(self.count(), 2)
        self.check_source_result(before)


class RecheckTests(ScheduledReaderFixture):
    def window_response(self, minutes, used=17):
        self.response.write_text(json.dumps({"result": {"accountId": "workspace", "rateLimits": {
            "primary": {"usedPercent": used, "resetsAt": int(time.time())+7200, "windowDurationMins": minutes}}}}))

    def test_additional_window(self):
        self.window_response(1440)
        result = self.tick()
        self.assertEqual(result["additional_windows"][0]["minutes"], 1440)
        self.assertEqual(self.count(), 1)
        self.assertFalse(self.controls.read("codex").get("pause"))

    def test_fractional_window_only_holds_account(self):
        self.window_response(1.5)
        self.tick()
        self.assertEqual(self.count(), 1)
        self.assertFalse(self.controls.read("codex").get("pause"))
        from agent_monitor.accounts import account_holds
        held = account_holds.controls(self.root / "state", self.account.account_id, self.account.label)
        self.assertEqual(held.read("codex")["pause"]["failure"]["kind"], "unsupported_window")
        other = self.auth.parent
        credentials = json.loads(self.auth.read_text())
        claim = base64.urlsafe_b64encode(b'{"email":"two@example.test"}').decode().rstrip("=")
        credentials["tokens"].update(account_id="other", id_token="fixture." + claim + ".fixture",
                                     access_token="other-token", refresh_token="other-refresh")
        (other / "auth.json").write_text(json.dumps(credentials))
        self.window_response(1440)
        (other / "response.json").write_text(self.response.read_text().replace("workspace", "other"))
        result = self.tick()
        self.assertEqual(result.get("query_state"), "succeeded", result)
        self.assertEqual(result["account_id"], "other")
        self.assertEqual(result["additional_windows"][0]["minutes"], 1440)
        self.assertEqual(self.count(), 2)
        self.assertTrue(held.read("codex").get("pause"))
        self.assertFalse(self.controls.read("codex").get("pause"))

    def test_native_window_recheck(self):
        self.check_window_recheck("native")

    def test_profile_window_recheck(self):
        self.shared_profile()
        self.standby()
        self.check_window_recheck("profile")

    def check_window_recheck(self, scope):
        from agent_monitor.accounts import account_holds
        from agent_monitor.quota import quota_recovery
        self.window_response(1.5)
        self.tick()
        held = account_holds.controls(self.root / "state", self.account.account_id, self.account.label)
        profile = "portable" if scope == "profile" else ""
        def probe():
            pause = held.read("codex")["pause"]
            with mock.patch("agent_monitor.snapshots.exporter.ROOT", self.root):
                status = quota_recovery.local_status(profile=profile, pause_scope=scope)
            self.assertEqual(status["account"]["account_id"], self.account.account_id)
            self.assertEqual(status["pause"]["id"], pause["id"])
            return quota_service.recover_codex_quota(self.account.label, pause["id"], root=self.root,
                profile=profile, pause_scope=scope, expected_id=self.account.account_id)
        with self.assertRaises(quota_refresh.RefreshError):
            probe()
        self.assertEqual(self.count(), 2)
        self.assertFalse(self.controls.read("codex").get("pause"))
        self.assertEqual(held.read("codex")["pause"]["failure"]["kind"], "unsupported_window")
        self.window_response(1440)
        probe()
        self.assertEqual(self.count(), 3)
        self.assertFalse(held.read("codex").get("pause"))
        self.assertIn("1440", (self.root / "state/quota_snapshot.json").read_text())

    def test_bad_usage_is_not_isolated(self):
        self.window_response(1.5, 101)
        self.tick()
        self.assertTrue(self.controls.read("codex").get("pause"))

    def test_native_503_after_registration(self):
        policy.change(self.root, "enable")
        self.check_later_registration(self.initial, standby=False)

    def check_last_peer(self, *, fixed=False, age=60):
        from agent_monitor.quota import quota_coordination
        if fixed:
            self.shared_profile()
            self.standby()
        self.successful_response()
        self.offer_peer_balance()
        (self.root / "state" / quota_coordination.FILE).unlink()
        def deliver():
            self.batch.check.side_effect = None
            now = time.time()
            host = "host-v1:" + "a"*64
            key = quota_coordination.identity(self.account.account_id, self.account.label)
            offer = {"target": host, "readings": {key: [now - age, now + 300]}}
            quota_coordination.receive(json.dumps(offer), host, self.root)
        self.batch.check.side_effect = deliver
        result = self.tick()
        block = result["managed_accounts"][0] if fixed else result
        self.batch.check.assert_called()
        if age < hub_config.quota_interval():
            self.assertFalse((self.auth.parent / "calls").exists())
            self.assertFalse(block.get("refresh_attempted_at"))
            self.assertEqual(block["quota_update"]["update_reason"], "peer_covered")
            self.assertFalse(block.get("quota_observation"))
        else:
            self.assertEqual(self.count(), 1)
            self.assertEqual(block["query_state"], "succeeded")
            self.assertTrue(block["refresh_attempted_at"])

    def test_restored_native_registration_waits_for_login(self):
        from agent_monitor.runtime import hub
        self.restore_registration(self.account.account_id)
        self.successful_response()
        result, collected = hub.scheduled_quota(self.root, use_cache=False)
        self.assertTrue(collected)
        self.assertFalse(result["codex"]["quota_update"]["eligible"])
        self.assertIn("登录", result["codex"]["quota_update"]["eligibility_error"])
        self.assertFalse(result["codex"].get("refresh_attempted_at"))
        self.batch.environment.assert_not_called()
        self.assertFalse((self.auth.parent / "calls").exists())

    def test_other_workspace_does_not_block_native_read(self):
        self.restore_registration("other")
        self.successful_response()
        self.assertEqual(self.tick()["query_state"], "succeeded")
        self.assertEqual(self.count(), 1)

    def test_registration_restored_during_native_preparation(self):
        self.batch.check.side_effect = lambda: self.restore_registration(self.account.account_id)
        self.successful_response()
        result = self.tick()
        self.batch.check.assert_called()
        self.assertFalse((self.auth.parent / "calls").exists())
        self.assertFalse(result.get("refresh_attempted_at"))

    def check_native_exclusion(self, change, **flags):
        folder = self.root / "state/codex-accounts/member"
        folder.mkdir(parents=True)
        record = dict(account_id=self.account.account_id, email=self.account.label.upper(), **flags)
        switch = self.auth.parent / ("change-on-" + change.replace("/", "-"))
        switch.write_text(json.dumps((str(folder / "profile.json"), json.dumps(record))))
        self.successful_response()
        result = self.tick()
        self.assertFalse(switch.exists())
        sent = change == "account/rateLimits/read"
        self.assertEqual(self.count(), int(sent))
        self.assertEqual(bool(result.get("refresh_attempted_at")), sent)
        self.assertFalse(result["quota_update"]["eligible"])

    def test_native_restored_at_initialize(self):
        self.check_native_exclusion("initialize", restore_login=True, login_required=True)

    def test_native_disabled_at_initialize(self):
        self.check_native_exclusion("initialize", disabled=True)

    def test_native_restored_after_send(self):
        self.check_native_exclusion("account/rateLimits/read", restore_login=True, login_required=True)

    def test_last_peer_covers_native(self):
        self.check_last_peer()

    def test_last_peer_covers_selected_profile(self):
        self.check_last_peer(fixed=True)

    def test_last_peer_expired_does_not_cancel(self):
        self.check_last_peer(age=hub_config.quota_interval()+60)

    def check_last_identity(self, when, *, fixed=False):
        if fixed:
            self.shared_profile()
            self.standby()
        changed = json.loads(self.auth.read_text())
        changed["tokens"]["account_id"] = "another"
        if when == "prepare":
            self.batch.check.side_effect = lambda: self.auth.write_text(json.dumps(changed))
        else:
            switch = self.auth.parent / ("change-on-" + when.replace("/", "-"))
            switch.write_text(json.dumps((str(self.auth), json.dumps(changed))))
        result = self.tick()
        self.assertEqual(accounts.codex_account(self.auth).account_id, "another")
        block = result["managed_accounts"][0] if fixed else result
        sent = when == "account/rateLimits/read"
        self.assertEqual(self.count() if (self.auth.parent / "calls").exists() else 0, int(sent))
        self.assertEqual(bool(block.get("refresh_attempted_at")), sent)
        if not sent:
            self.assertNotIn("pause", self.controls.read("codex"))
            self.assertTrue(block.get("refresh_error"))

    def test_last_identity_during_preparation(self):
        self.check_last_identity("prepare")

    def test_last_identity_selected_profile(self):
        self.check_last_identity("prepare", fixed=True)

    def test_last_identity_before_first_read(self):
        self.check_last_identity("initialize")

    def test_last_identity_before_profile_read(self):
        self.check_last_identity("initialize", fixed=True)

    def test_last_identity_after_first_failed_read(self):
        self.check_last_identity("account/rateLimits/read")

    def test_fixed_profile_and_idle_native_share_one_interval(self):
        self.check_shared_interval(link_file=False)

    def test_fixed_profile_linking_native_file_shares_one_interval(self):
        self.check_shared_interval(link_file=True)

    def check_shared_interval(self, *, link_file):
        from agent_monitor.runtime import hub
        self.shared_profile(link_file=link_file)
        self.assertTrue(hub.quota_due(root=self.root))
        self.tick()
        self.assertEqual(self.count(), 1)
        hub.mark_quota_collected(root=self.root)
        self.standby()
        self.assertFalse(hub.quota_due(root=self.root))

        # The profile becomes due before the next native machine tick.
        path = self.root / "state/quota_snapshot.json"
        data = json.loads(path.read_text())
        row = data["codex"]
        old = datetime.fromtimestamp(time.time() - 660, timezone.utc).isoformat()
        for item in [row, *row["managed_accounts"]]:
            item["refresh_attempted_at"] = old
        path.write_text(json.dumps(data))
        self.assertFalse(hub.native_quota_due(root=self.root))
        self.assertTrue(hub.quota_due(root=self.root))
        result = self.tick()
        self.assertEqual(self.count(), 2)
        self.assertEqual(result["quota_update"]["update_reason"], "native_idle")
        selected = result["managed_accounts"][0]
        self.assertGreater(selected["refresh_attempted_at"], old)
        self.assertEqual(selected["query_state"], "succeeded")
        self.assertFalse(hub.quota_due(root=self.root))

        # The independently due native clock must not replay the same login.
        self.config.write_text(json.dumps(self.fixed_config))
        hub.mark_quota_collected(root=self.root, now=time.time() - 601)
        self.assertTrue(hub.quota_due(root=self.root))
        self.tick()
        self.assertEqual(self.count(), 2)

    def test_fixed_profile_clock_survives_other_account_collection(self):
        self.check_sibling_collection(link_file=False)

    def test_fixed_file_clock_survives_other_account_collection(self):
        self.check_sibling_collection(link_file=True)

    def check_sibling_collection(self, *, link_file):
        from agent_monitor.runtime import hub

        home = self.shared_profile(link_file=link_file)
        self.standby()
        hub.mark_quota_collected(root=self.root)
        self.assertTrue(hub.quota_due(root=self.root))
        self.tick()
        self.assertEqual(self.count(), 1)

        # Uncheck this login. A second account now triggers its own collection.
        sibling = home.parent.parent / "sibling" / "codex"
        sibling.mkdir(parents=True)
        identity = {"account_id": "workspace2", "email": "two@example.test", "subject": "two"}
        (sibling.parent / "profile.json").write_text(json.dumps({
            "schema_version": 1, "name": "sibling", "identity": identity}))
        auth = json.loads(self.auth.read_text())
        claim = base64.urlsafe_b64encode(b'{"email":"two@example.test"}').decode().rstrip("=")
        auth["tokens"].update(account_id="workspace2", id_token="fixture." + claim + ".fixture")
        (sibling / "auth.json").write_text(json.dumps(auth))
        (sibling / "response.json").write_text(self.response.read_text().replace("workspace", "workspace2"))
        settings = policy.quota_settings.read(self.root)
        key = next(item["key"] for item in settings["accounts"] if item["profile"] == "sibling")
        policy.quota_settings.change(dict(revision=settings["revision"], selected=[key]), self.root)
        self.assertTrue(hub.quota_due(root=self.root))
        self.assertFalse(hub.native_quota_due(root=self.root))
        rows = self.tick()["managed_accounts"]
        portable = next(row for row in rows if row["account_profile"] == "portable")
        self.assertFalse(portable["quota_update"]["fixed"])
        self.assertEqual((sibling / "calls").read_text().splitlines().count("account/rateLimits/read"), 1)
        self.assertEqual(self.count(), 1)

        self.config.write_text(json.dumps(self.fixed_config))
        hub.mark_quota_collected(root=self.root, now=time.time() - 601)
        self.assertTrue(hub.native_quota_due(root=self.root))
        self.tick()
        self.assertEqual(self.count(), 1)

        # Once the original interval passes the login is due again.
        clock = self.root / "state/quota-egress-recheck.json"
        saved = json.loads(clock.read_text())
        saved["native"]["codex"]["at"] = datetime.fromtimestamp(time.time() - 601, timezone.utc).isoformat()
        clock.write_text(json.dumps(saved))
        hub.mark_quota_collected(root=self.root)
        self.assertFalse(hub.native_quota_due(root=self.root))
        self.assertTrue(hub.quota_due(root=self.root))
        self.tick()
        self.assertEqual(self.count(), 2)

    def test_saved_fixed_clock_does_not_follow_new_native_path(self):
        from agent_monitor.runtime import hub

        self.shared_profile(link_file=True)
        self.standby()
        self.tick()
        self.assertEqual(self.count(), 1)
        replacement = self.root / "other" / "auth.json"
        replacement.parent.mkdir()
        replacement.write_bytes(self.auth.read_bytes())
        self.auth.rename(self.auth.with_name("old-auth.json"))
        self.auth.symlink_to(replacement)
        self.config.write_text(json.dumps(self.fixed_config))
        hub.mark_quota_collected(root=self.root, now=time.time() - 601)
        self.tick()
        self.assertEqual(self.count(), 2)

    def test_exporters_share_one_scheduled_round(self):
        self.check_concurrent_collection(gui=False, link_file=False)

    def test_gui_and_export_share_one_scheduled_round(self):
        self.check_concurrent_collection(gui=True, link_file=True)

    def check_concurrent_collection(self, *, gui, link_file):
        from concurrent.futures import ThreadPoolExecutor
        from agent_monitor.accounting import rollup
        from agent_monitor.runtime import hub
        from agent_monitor.snapshots import exporter

        self.shared_profile(link_file=link_file)
        if gui:
            self.standby()
        entered, allow = threading.Event(), threading.Event()
        load = quota_refresh.load_rate_limits

        def hold_first(provider, *args, **kwargs):
            if provider == "codex" and not entered.is_set():
                entered.set()
                self.assertTrue(allow.wait(12))
            return load(provider, *args, **kwargs)

        def export():
            return exporter._rate_limits(refresh=True, scheduled=True, automatic=True)

        with (mock.patch.object(exporter, "ROOT", self.root), mock.patch.object(hub, "ROOT", self.root),
              mock.patch.object(rollup, "run", return_value={}),
              mock.patch.object(quota_refresh, "load_rate_limits", side_effect=hold_first),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(hub.collect if gui else export)
            try:
                self.assertTrue(entered.wait(8))
                other = pool.submit(export).result(8)
                self.assertFalse((other.get("codex") or {}).get("refresh_attempted_at"))
                self.assertEqual(self.batch.environment.call_count, 0)
                self.assertTrue(hub.native_quota_due(root=self.root))
            finally:
                allow.set()
            first.result(12)
            self.assertEqual(self.count(), 1)
            self.assertFalse(hub.native_quota_due(root=self.root))
            row = export()["codex"]
            self.assertEqual(self.count(), 1)
            self.assertEqual(row["managed_accounts"][0]["five_hour_pct"], 17)

    def test_fixed_login_is_not_read_twice_when_collection_crosses_the_native_deadline(self):
        from agent_monitor.runtime import hub
        from agent_monitor.snapshots import exporter

        self.shared_profile()
        now = time.time()
        hub.mark_quota_collected(root=self.root, now=now - 599.9)
        links = codex_profiles.session_links
        clock = mock.Mock(return_value=now)

        def prepare():
            clock.return_value = now + 0.2
            return links()

        with mock.patch.object(exporter, "ROOT", self.root), mock.patch.object(time, "time", clock):
            self.assertTrue(hub.quota_due(root=self.root))
            with mock.patch.object(codex_profiles, "session_links", side_effect=prepare):
                exporter._rate_limits(refresh=True, scheduled=True, automatic=True)
            self.assertEqual(self.count(), 1)
            # The fixed check must not postpone the other native provider.
            clock.return_value += 10
            self.assertTrue(hub.native_quota_due(root=self.root))
            exporter._rate_limits(refresh=True, scheduled=True, automatic=True)
            self.assertEqual(self.count(), 1)
            self.assertFalse(hub.native_quota_due(root=self.root))

    def test_scheduled_round_releases_after_collection_error(self):
        from agent_monitor.runtime import hub
        from agent_monitor.snapshots import exporter

        self.successful_response()
        with mock.patch.object(exporter, "ROOT", self.root):
            with mock.patch.object(quota_service, "rate_limits", side_effect=OSError("fixture")):
                with self.assertRaises(OSError):
                    exporter._rate_limits(refresh=True, scheduled=True, automatic=True)
            self.assertTrue(hub.native_quota_due(root=self.root))
            exporter._rate_limits(refresh=True, scheduled=True, automatic=True)
            self.assertEqual(self.count(), 1)
            self.assertFalse(hub.native_quota_due(root=self.root))

    def test_fixed_withdrawal_preserves_another_selected_source(self):
        self.check_second_source(keep=True)

    def test_withdrawing_both_fixed_sources_keeps_both_idle(self):
        self.check_second_source(keep=False)

    def test_fixed_withdrawal_before_shared_source(self):
        self.check_second_source(keep=True, independent_first=True)

    def test_withdrawing_both_independent_first(self):
        self.check_second_source(keep=False, independent_first=True)

    def test_fixed_selection_added_during_withdrawal_waits_for_next_round(self):
        self.check_second_source(keep=False, add_later=True)

    def check_second_source(self, *, keep, independent_first=False, add_later=False):
        home = self.shared_profile(link_file=keep)
        self.standby()
        name = "abackup" if independent_first else "zbackup"
        second = home.parent.parent / name / "codex"
        second.mkdir(parents=True)
        profile = json.loads((home.parent / "profile.json").read_text())
        (second.parent / "profile.json").write_text(json.dumps(dict(profile, name=name)))
        for filename in ("auth.json", "response.json"):
            (second / filename).write_bytes((home / filename).read_bytes())

        def select(*names):
            settings = policy.quota_settings.read(self.root)
            keys = {row["profile"]: row["key"] for row in settings["accounts"]}
            policy.quota_settings.change(dict(revision=settings["revision"], selected=[keys[n] for n in names]), self.root)

        if independent_first:
            home, second = second, home
        first_name = home.parent.name
        second_name = second.parent.name
        if not add_later:
            select(first_name, second_name)
        prepare = self.batch.environment.side_effect

        def revoke():
            self.batch.environment.side_effect = prepare
            select(second_name) if keep or add_later else select()
            return prepare()

        self.batch.environment.side_effect = revoke
        rows = {row["account_profile"]: row for row in self.tick()["managed_accounts"]}
        self.assertFalse(rows[first_name].get("refresh_attempted_at"))
        self.assertFalse(rows[first_name]["quota_update"]["fixed"])
        self.assertEqual(rows[second_name]["quota_update"]["fixed"], keep or add_later)
        self.assertEqual(bool(rows[second_name].get("refresh_attempted_at")), keep)
        self.assertFalse((home / "calls").exists())
        if keep:
            self.assertEqual((second / "calls").read_text().splitlines().count("account/rateLimits/read"), 1)
        else:
            self.assertFalse((second / "calls").exists())

    def test_fixed_profile_with_empty_history_still_queries(self):
        self.shared_profile()
        self.standby()
        self.assertEqual(self.tick()["managed_accounts"][0]["query_state"], "succeeded")
        self.assertEqual(self.count(), 1)

    def test_fixed_profile_unchecked_during_preparation(self):
        self.check_profile_switch("prepare")

    def test_fixed_profile_unchecked_before_dispatch(self):
        self.check_profile_switch("initialize")

    def test_fixed_profile_unchecked_after_dispatch(self):
        self.check_profile_switch("account/rateLimits/read")

    def test_fixed_withdrawal_retains_independent_usage(self):
        self.check_follow_on_withdrawal("follow_used")

    def test_fixed_withdrawal_retains_independent_running_task(self):
        self.check_follow_on_withdrawal("follow_running")

    def test_fixed_withdrawal_with_running_disabled(self):
        self.check_follow_on_withdrawal("follow_running", keep=False)

    def test_fixed_withdrawal_cannot_borrow_new_usage_selection(self):
        self.check_follow_on_withdrawal("follow_used", initial=False)

    def check_follow_on_withdrawal(self, mode, *, initial=True, keep=True):
        from agent_monitor.runtime.process_identity import identity
        folder = self.shared_profile(link_file=True).parent
        self.standby()
        account = json.loads((folder / "profile.json").read_text())["identity"]
        record = dict(version=1, profile="portable", account=account)
        if mode == "follow_running":
            pid = os.getpid()
            (folder / "running-tasks").mkdir()
            (folder / "running-tasks/1.json").write_text(json.dumps(
                dict(record, pid=pid, process_identity=identity(pid))))
        else:
            now = datetime.now(timezone.utc).isoformat()
            (folder / "usage-activity.json").write_text(json.dumps(dict(record, last_used_at=now)))
        original = policy.quota_settings.read(self.root)
        settings = policy.quota_settings.change({"revision": original["revision"],
            "selected": [original["accounts"][0]["key"]], mode: initial}, self.root)
        prepare = self.batch.environment.side_effect

        def revoke():
            self.batch.environment.side_effect = prepare
            policy.quota_settings.change({"revision": settings["revision"], "selected": [], mode: keep}, self.root)
            return prepare()

        self.batch.environment.side_effect = revoke
        result = self.tick()["managed_accounts"][0]
        sent = initial and keep
        self.assertEqual(self.count() if (self.auth.parent / "calls").exists() else 0, int(sent))
        self.assertEqual(bool(result.get("refresh_attempted_at")), sent)
        update = result["quota_update"]
        self.assertFalse(update["fixed"])
        self.assertEqual(update[mode], keep)
        self.assertNotEqual(update["update_reason"], "fixed")
        if not keep:
            self.assertFalse(update["eligible"])

    def test_unchecked_profile_does_not_replace_native_schedule(self):
        self.shared_profile()
        current = policy.quota_settings.read(self.root)
        policy.quota_settings.change(dict(revision=current["revision"], selected=[]), self.root)
        self.standby()
        self.tick()
        self.assertEqual(self.batch.environment.call_count, 0)
        self.config.write_text(json.dumps(self.fixed_config))
        self.assertEqual(self.tick()["query_state"], "succeeded")
        self.assertEqual(self.count(), 1)

    def test_disabled_shared_login_has_no_attempt(self):
        from agent_monitor.accounts.codex_accounts import Manager
        self.shared_profile()
        manager = Manager(self.root / "state/codex-accounts")
        self.addCleanup(manager.close)
        record = manager.add(self.account.label, self.account.account_id)
        manager.set_disabled(record["id"], True, None)
        row = self.tick()
        self.assertEqual(self.batch.environment.call_count, 0)
        for item in [row, *row["managed_accounts"]]:
            self.assertFalse(item.get("refresh_attempted_at"))
            self.assertFalse(item["quota_update"]["eligible"])

    def test_fixed_profile_unreadable_selection_before_dispatch(self):
        home = self.shared_profile()
        self.standby()
        target = self.root / "state/quota-settings.json"
        (home / "change-on-initialize").write_text(json.dumps((str(target), "{")))
        row = self.tick()["managed_accounts"][0]
        self.assertEqual(self.count(), 0)
        self.assertFalse(row.get("refresh_attempted_at"))
        self.assertFalse(row["quota_update"]["eligible"])
        self.assertIn("设置", row["refresh_error"])

    def check_profile_switch(self, when):
        home = self.shared_profile()
        self.standby()
        settings = policy.quota_settings.read(self.root)
        if when == "prepare":
            prepare = self.batch.environment.side_effect
            def revoke():
                self.batch.environment.side_effect = prepare
                policy.quota_settings.change(dict(revision=settings["revision"], selected=[]), self.root)
                return prepare()
            self.batch.environment.side_effect = revoke
        else:
            target = self.root / "state/quota-settings.json"
            changed = dict(json.loads(target.read_text()), selected=[])
            switch = home / ("change-on-" + when.replace("/", "-"))
            switch.write_text(json.dumps((str(target), json.dumps(changed))))
        result = self.tick()["managed_accounts"][0]
        self.assertFalse(policy.quota_settings.read(self.root)["accounts"][0]["enabled"])
        self.assertNotIn("pause", self.controls.read("codex"))
        path = self.root / "state/quota-egress-recheck.json"
        clock = (json.loads(path.read_text()).get("native") or {}).get("codex") if path.exists() else None
        if when == "account/rateLimits/read":
            self.assertFalse(result["quota_update"]["fixed"])
            self.assertEqual(clock["at"], result["refresh_attempted_at"])
            self.assertEqual(self.count(), 1)
            self.assertEqual(result["query_state"], "succeeded")
            self.assertTrue(result.get("refresh_attempted_at"))
        else:
            self.assertIsNone(clock)
            self.assertEqual(self.count() if (home / "calls").exists() else 0, 0)
            self.assertFalse(result.get("refresh_attempted_at"))
            self.assertFalse(result["quota_update"]["eligible"])
            self.assertIn("设置", result["refresh_error"])

    def test_changed_attempt_after_readback_blocks_release(self):
        policy.change(self.root, "enable")
        self.check_changed_evidence_after_readback(self.initial(), "attempt")

    def test_disable_after_readback_blocks_release(self):
        policy.change(self.root, "enable")
        self.check_release_after_exclusion(self.initial())

    def test_unrelated_disable_after_readback_allows_release(self):
        policy.change(self.root, "enable")
        self.check_release_after_exclusion(self.initial(), unrelated=True)

    def test_restored_after_readback_blocks_release(self):
        policy.change(self.root, "enable")
        self.check_release_after_exclusion(self.initial(), restore=True)

    def test_peer_covers_ordinary_read_but_not_authorized_503_recovery(self):
        state = self.initial()
        self.due(state)
        self.offer_peer_balance()
        self.successful_response()
        self.batch.reset_mock()
        self.assertEqual(self.tick()["quota_update"]["update_reason"], "peer_covered")
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])
        self.assertEqual(self.count(), 1)
        self.batch.environment.assert_not_called()
        policy.change(self.root, "enable")
        result = self.tick()
        self.assertEqual(result["query_state"], "succeeded")
        self.assertEqual(self.count(), 2)
        request = self.controls.read("codex")["last_recovery"]["request"]
        self.assertEqual((request["mode"], request["pause_id"]), ("temporary_quota_503", state["pause"]["id"]))

    def test_peer_settles_standby_use_before_503_claim(self):
        state = self.initial()
        policy.change(self.root, "enable")
        self.check_peer_arrival(state)

    def test_due_once_then_save_and_resume(self):
        state = self.initial()
        self.assertFalse(policy.change(self.root, "status"))
        policy.change(self.root, "enable")
        self.tick()
        self.assertEqual(self.count(), 1)
        self.due(state)
        before = self.source_evidence()
        self.successful_response()
        result = self.tick()
        self.assertEqual(self.count(), 2)
        self.assertEqual(result["query_state"], "succeeded", result.get("refresh_error"))
        self.check_source_result(before)
        saved = self.controls.read("codex")
        self.assertNotIn("pause", saved)
        self.assertEqual(saved["last_recovery"]["request"]["pause_id"], state["pause"]["id"])
        cache = quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]
        self.assertEqual(cache["five_hour_pct"], 17)
        self.assertEqual((self.auth.parent/"routes").read_text().splitlines(), [
            "agent-monitor.auto-" + "a"*32]*2 + ["agent-monitor.auto-" + "b"*32]*2)
        self.assertEqual(self.tick()["five_hour_pct"], 17)
        self.assertEqual(self.count(), 2)
        # A second collector that had already passed its due check before the
        # successful save is stopped under the ordinary provider admission lock.
        with self.assertRaises(quota_refresh.LocalUnavailable):
            quota_refresh.load_rate_limits("codex", self.account, root=self.root, automatic_batch=self.batch)
        self.assertEqual(self.count(), 2)

    def test_failed_probe_stays_spent_after_restart(self):
        state = self.initial()
        self.due(state)
        self.tick()
        self.assertEqual(self.count(), 1)
        policy.change(self.root, "enable")
        self.batch.quota_egress = ("DIRECT", "b"*64)
        self.tick()
        self.assertEqual(self.count(), 1)
        self.batch.quota_egress = ("DIRECT", "e"*64)
        self.tick()
        self.assertEqual(self.count(), 2)
        current = Controls(self.controls.root).read("codex")
        self.assertEqual(current["pause"]["id"], state["pause"]["id"])
        self.assertTrue(current["pause"]["probe_attempt"]["id"])
        policy.change(self.root, "revoke")
        policy.change(self.root, "enable")
        self.tick()
        self.assertEqual(self.count(), 2)

    def test_missing_origin_and_revocation(self):
        state = self.initial()
        self.due(state)
        policy.change(self.root, "enable")
        policy.change(self.root, "revoke")
        self.tick()
        policy.change(self.root, "enable")
        del state["pause"]["failure"]["official_quota_503"]
        self.controls._save("codex", state)
        self.tick()
        self.assertEqual(self.count(), 1)

    def test_wire_classifier_rejects_unrelated_evidence(self):
        self.assertTrue(codex_quota.official_quota_unavailable(
            {"code": -32603, "message": WIRE_503.replace("text/html", "text/html; charset=UTF-8")}, "account/rateLimits/read"))
        for status in ["401 Unauthorized", "403 Forbidden", "429 Too Many Requests", "502 Bad Gateway"]:
            self.assertFalse(codex_quota.official_quota_unavailable(
                {"code": -32603, "message": WIRE_503.replace("503 Service Unavailable", status)}, "account/rateLimits/read"))
        for message in [WIRE_503.replace("chatgpt.com", "example.test"), "body={\"status\":503}",
                        WIRE_503.replace("<html>unavailable</html>", '{"status":401}')]:
            self.assertFalse(codex_quota.official_quota_unavailable(
                {"code": -32603, "message": message}, "account/rateLimits/read"))
        contradictory = WIRE_503.replace("<html>unavailable</html>", '{"error":{"code":"token_revoked"}}')
        self.assertFalse(codex_quota.official_quota_unavailable({"code": -32603, "message": contradictory}, "account/rateLimits/read"))
        self.assertFalse(codex_quota.official_quota_unavailable({"code": -32603, "message": WIRE_503}, "account/read"))

    def test_source_change_does_not_break_other_collection(self):
        self.due(self.initial())
        policy.change(self.root, "enable")
        auth = json.loads(self.auth.read_text())
        del auth["tokens"]["access_token"]
        self.auth.write_text(json.dumps(auth))
        self.assertEqual(self.tick()["query_state"], "paused")
        self.assertEqual(self.count(), 1)
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])

    def test_ordinary_file_token_account_can_probe_without_a_refresh_token(self):
        auth = json.loads(self.auth.read_text())
        auth["auth_mode"] = "chatgptAuthTokens"
        del auth["tokens"]["refresh_token"]
        self.auth.write_text(json.dumps(auth))
        self.due(self.initial())
        policy.change(self.root, "enable")
        self.successful_response()
        self.assertEqual(self.tick()["query_state"], "succeeded")
        self.assertEqual(self.count(), 2)

    def test_selected_profile_uses_its_original_home_and_clears_shared_projection(self):
        self.check_selected_profile()

    def test_selected_profile_does_not_follow_a_replacement_pause(self):
        self.check_selected_profile(replace=True)

    def test_selected_profile_publishes_an_intervening_recovery(self):
        self.check_selected_profile(completed=True)

    def test_selected_profile_rechecks_selection_before_claim(self):
        self.check_selected_profile(deselect="preparing")

    def test_selected_profile_rechecks_selection_after_claim(self):
        self.check_selected_profile(deselect="claimed")

    def check_selected_profile(self, replace=False, deselect=None, completed=False):
        folder = self.root / ".local/share/codex-accounts/portable"
        home = folder / "codex"
        home.mkdir(parents=True)
        identity = {"account_id": "workspace", "email": "one@example.test", "subject": "fixture"}
        (folder / "profile.json").write_text(json.dumps({"schema_version": 1, "name": "portable", "identity": identity}))
        self.auth.rename(home / "auth.json")
        self.response.rename(home / "response.json")
        self.auth = home / "auth.json"
        self.response = home / "response.json"
        profile = codex_profiles.Profile(home, {**identity, "name": "portable"})
        with mock.patch.object(codex_profiles, "discover", return_value=[profile]):
            (self.root / "state").mkdir(exist_ok=True)
            key = policy.quota_settings.read(self.root, include_activity=False)["accounts"][0]["key"]

            def select(enabled):
                revision = policy.quota_settings.read(self.root)["revision"]
                policy.quota_settings.change(dict(revision=revision, selected=[key] if enabled else []), self.root)

            select(True)
            self.tick()
            state = self.controls.read("codex")
            self.assertEqual(state["pause"]["failure"].get("account_profile"), "portable")
            self.assertEqual(self.count(), 1)
            self.due(state)
            # A separate signed-in native account waits behind portable's hold.
            native_auth = json.loads(self.auth.read_text())
            native_auth["tokens"]["account_id"] = "other-workspace"
            accounts.CODEX_AUTH.write_text(json.dumps(native_auth))
            policy.change(self.root, "enable")
            self.successful_response()
            if deselect:
                step = self.batch.environment if deselect == "preparing" else quota_refresh.module_command
                original = step.side_effect

                def withdraw(*args, **kwargs):
                    step.side_effect = original
                    select(False)
                    return original(*args, **kwargs)

                step.side_effect = withdraw
                self.tick()
                self.assertIs(step.side_effect, original)
                self.assertEqual(self.count(), 1)
                held = self.controls.read("codex")["pause"]
                self.assertEqual(held["id"], state["pause"]["id"])
                self.assertEqual("probe_attempt" in held, deselect == "claimed")
                select(True)
                self.tick()
                self.assertEqual(self.count(), 2 if deselect == "preparing" else 1)
                self.assertEqual(bool(self.controls.read("codex").get("pause")), deselect == "claimed")
                return
            if completed:
                scheduled = policy.scheduled
                readings = []

                def finish_first(*args, **kwargs):
                    if args[2] == "portable":
                        readings.append(scheduled(*args, **kwargs))
                    return scheduled(*args, **kwargs)

                from agent_monitor.runtime import hub
                with mock.patch.object(policy, "scheduled", side_effect=finish_first):
                    result = hub.scheduled_quota(self.root, use_cache=False)[0]["codex"]
                self.assertEqual(len(readings), 1)
                saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]
                subsequent = hub.scheduled_quota(self.root, use_cache=False)[0]["codex"]
                for reply in (result, saved, subsequent):
                    row = reply["managed_accounts"][0]
                    self.assertEqual(row["query_state"], "succeeded")
                    self.assertEqual(row.get("quota_observation"), readings[0]["quota_observation"])
                    self.assertFalse(row.get("refresh_pause"))
                self.assertEqual(self.count(), 2)
                return
            if replace:
                scheduled = policy.scheduled

                def substitute(*args, **kwargs):
                    if args[2] == "portable":
                        self.controls.resume("codex", state["pause"]["id"])
                        self.controls._save("codex", dict(state, pause=dict(state["pause"], id="replacement")))
                    return scheduled(*args, **kwargs)

                with mock.patch.object(policy, "scheduled", side_effect=substitute):
                    result = self.tick()
                self.assertEqual(self.count(), 1)
                for row in (result, result["managed_accounts"][0]):
                    self.assertEqual(row["refresh_pause"]["id"], "replacement")
                self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])
                return
            from agent_monitor.contracts.usage import RateLimits
            old = RateLimits(10, 4102444800, None, None, updated_at="2026-11-25T12:00:00Z")
            latest = RateLimits(65, 4102444800, None, None, updated_at="2026-11-26T12:00:00Z")
            previous = quota_service.rate_limit_block(old, accounts.codex_account())
            previous.update(query_state="succeeded", refresh_error=None)
            quota_service.save_cache(self.root / "state/quota_snapshot.json", {"codex":previous})
            with mock.patch.object(quota_service.codex, "load_rate_limits",
                                   side_effect=lambda *args, **kwargs: None if args else latest):
                result = self.tick()
            self.assertEqual(self.count(), 2, result)
            self.assertEqual(result["managed_accounts"][0]["query_state"], "succeeded", result)
            self.assertEqual(result["managed_accounts"][0]["five_hour_pct"], 17)
            self.assertFalse(result.get("refresh_pause"), result)
            self.assertEqual(result["account_id"], "other-workspace")
            self.assertEqual(result["query_state"], "succeeded", result)
            self.assertEqual((result["five_hour_pct"], result["updated_at"]), (65, latest.updated_at))
            self.assertFalse(result.get("refresh_error"), result)
            self.assertFalse((accounts.CODEX_AUTH.parent / "calls").exists())
            self.assertFalse(self.controls.read("codex").get("pause"))

    def test_simultaneous_rechecks_cannot_replay_a_failed_probe(self):
        self.due(self.initial())
        policy.change(self.root, "enable")
        def attempt(_):
            try:
                policy.scheduled(self.root, self.account, None, self.auth, [], self.batch, native=True)
            except quota_refresh.RefreshError:
                pass
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(attempt, range(2)))
        self.assertEqual(self.count(), 2)
        self.assertTrue(self.controls.read("codex")["pause"]["probe_attempt"]["id"])

    def test_concurrent_collectors_do_not_fall_back_after_another_resumes(self):
        self.due(self.initial())
        policy.change(self.root, "enable")
        self.successful_response()
        claimed, observed, saved = (threading.Event() for _ in range(3))
        make_command = quota_refresh.module_command
        load_control = Controls.read
        def before_launch(*args):
            claimed.set()
            self.assertTrue(observed.wait(5))
            return make_command(*args)
        def delayed_read(controls, provider):
            state = load_control(controls, provider)
            if (claimed.is_set() and state.get("active") and state.get("pause")
                    and sys._getframe(1).f_code is policy.scheduled.__code__):
                observed.set()
                self.assertTrue(saved.wait(5))
            return state
        with mock.patch.object(quota_refresh, "module_command", side_effect=before_launch), \
                mock.patch.object(Controls, "read", delayed_read), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.tick)
            self.assertTrue(claimed.wait(5))
            second = pool.submit(self.tick)
            try:
                self.assertEqual(first.result(8)["query_state"], "succeeded")
            finally:
                saved.set()
            self.assertEqual(second.result(8)["query_state"], "succeeded")
        self.assertEqual(self.count(), 2)
        self.assertNotIn("pause", self.controls.read("codex"))

    def test_granted_roleless_exporter_consumes_only_its_automatic_schedule(self):
        from agent_monitor.snapshots import exporter
        ordinary_command = quota_refresh.module_command
        def exporter_command(*args):
            command = ordinary_command(*args)
            return [*command[:3], "--fixture-exporter", *command[3:]]
        command_patch = mock.patch.object(quota_refresh, "module_command", side_effect=exporter_command)
        command_patch.start()
        self.addCleanup(command_patch.stop)
        patch = mock.patch.object(exporter, "exporter_version", return_value="e"*40)
        self.addCleanup(patch.stop)
        patch.start()
        deployment = "d"*64
        owner = ("export-slot", "a"*64, "host", deployment)
        with mock.patch.object(hub_config, "local_machine", return_value=None), \
                mock.patch.object(policy, "self_certified_host_identity", return_value="host"), \
                mock.patch.object(policy, "exporter_identity", return_value=deployment), \
                mock.patch.object(policy, "installation", side_effect=real_installation):
            self.assertTrue(policy.node_result(self.root, "enable", *owner)["enabled"])
            state = self.initial()
            self.due(state)
            with self.assertRaises(ValueError):
                policy.node_result(self.root, "revoke", "wrong-slot", *owner[1:])
            self.successful_response()
            # gui-quota on a roleless node follows the ordinary manual export.
            manual = exporter.export_quota(gui_quota=True)
            self.assertEqual(self.count(), 1)
            self.assertEqual(manual["rate_limits"]["codex"]["query_state"], "paused")
            (self.root/"state/quota-collection-at").unlink(missing_ok=True)
            result = exporter.export_quota(automatic_quota=True)
            self.assertEqual(self.count(), 2)
            self.assertEqual(result["rate_limits"]["codex"]["five_hour_pct"], 17)
            self.assertFalse(policy.node_result(self.root, "revoke", *owner)["enabled"])

    def test_unsaved_reading_keeps_the_pause(self):
        state = self.initial()
        self.due(state)
        policy.change(self.root, "enable")
        self.successful_response()
        with mock.patch.object(quota_service, "save_cache"):
            self.assertEqual(self.tick()["query_state"], "paused")
        self.assertEqual(self.count(), 2)
        current = self.controls.read("codex")
        self.assertEqual(current["pause"]["id"], state["pause"]["id"])
        self.assertFalse(current["last_recovery"]["ok"])

    def test_resume_contention_after_success_stays_with_this_provider(self):
        from agent_monitor.accounts.upstream_controls import Busy
        self.due(self.initial())
        policy.change(self.root, "enable")
        self.successful_response()
        with mock.patch.object(Controls, "resume", side_effect=Busy("fixture")):
            result = quota_service.rate_limits(refresh=True, root=self.root, scheduled=True, automatic=True)
        self.assertIn("claude", result)
        self.assertEqual(result["codex"]["query_state"], "paused")
        self.assertEqual(self.count(), 2)
        self.assertFalse(self.controls.read("codex")["last_recovery"]["ok"])

    def test_selection_changes_are_checked_against_the_real_settings_file(self):
        # Matching profile identity alone does not enroll it.
        profile = codex_profiles.Profile(self.auth.parent, {"name": "reader", "account_id": "workspace",
                                                           "email": "one@example.test"})
        context = {"installation": "1"*64, "native": False, "profile": "reader", "records": [],
                   "source_digest": codex_quota.recovery_source_digest(self.auth)}
        policy.change(self.root, "enable")
        with mock.patch.object(codex_profiles, "discover", return_value=[profile]), \
                mock.patch.object(hub_config, "managed_quota_auto_refresh", return_value=False):
            selected = policy.quota_settings.read(self.root, include_activity=False)["accounts"][0]["key"]
            context["selection"] = {"fixed_key": selected, "follow_running": False}
            with self.assertRaises(quota_refresh.LocalUnavailable), policy.dispatch(self.root, self.account, self.auth, context):
                self.fail("unselected")
            (self.root / "state/quota-settings.json").write_text(json.dumps(
                {"version":1, "revision":"fixture", "selected":[selected]}))
            with policy.dispatch(self.root, self.account, self.auth, context):
                self.assertEqual(selected, policy.quota_settings.read(self.root, include_activity=False)["accounts"][0]["key"])
            with mock.patch.object(policy, "installation", return_value="2"*64):
                with self.assertRaises(quota_refresh.LocalUnavailable), policy.dispatch(self.root,self.account,self.auth,context):
                    self.fail("copied grant")

    def test_topology_settings_are_machine_local(self):
        from agent_monitor.runtime import rollout
        members = [SimpleNamespace(name="hub", is_self=True),
                   SimpleNamespace(name="node", is_self=False, ssh_host="fixture-node")]
        remote = self.root / "node"
        def call(args, **_options):
            command = args[-1].split()
            self.assertEqual(command[-5:], ["node", "--expect-topology", policy.topology_identity(), "--expect-host", "verified-host"])
            return SimpleNamespace(stdout=json.dumps({"machine": "node", "enabled": policy.change(remote, command[2])}))
        with mock.patch.object(hub_config, "local_machine", return_value="hub"), \
                mock.patch.object(hub_config, "configuration", return_value={"machines": ["hub","node"], "hub":"hub","url":"http://fixture"}), \
                mock.patch.object(rollout, "topology", return_value=SimpleNamespace(machines=members)), \
                mock.patch.object(policy.generation, "read_current_generation", return_value=mock.Mock(meta={"source_host_identity":"verified-host"})), \
                mock.patch.object(policy, "self_certified_host_identity", return_value="verified-host"), \
                mock.patch.object(policy.subprocess, "run", side_effect=call):
            for action, expected in [("status", False), ("enable", True), ("status", True), ("revoke", False)]:
                self.assertEqual(policy.apply_topology(self.root, action),
                                 [{"machine": m.name, "enabled": expected} for m in members])
        self.assertFalse((self.root / "state/quota-settings.json").exists())
        self.assertFalse((remote / "state/quota-settings.json").exists())

    def test_hub_identifies_a_released_passive_export_slot(self):
        from agent_monitor.runtime import rollout
        remote = SimpleNamespace(name="slot", is_self=False, ssh_host="selected-ssh")
        target = {"root":"/fixture/exporter", "members":["default"], "config":"a"*64,
                  "hub":None, "machine":"default"}
        release = {"status":"installed", "targets":{"slot":"selected-ssh"},
                   "nodes":{"slot":{"status":"installed", "observed":target}}}
        state = self.root/"state"
        state.mkdir(exist_ok=True)
        path = state/"release.json"
        path.write_text(json.dumps(release))
        expected = {"machine":"slot", "enabled":False, "applicability":"no_enabled_accounts"}
        def invoke(command, **_):
            self.assertIn("--expect-machine slot", command[-1])
            proof = policy.exporter_identity(self.root, target)
            if "--expect-exporter " + proof not in command[-1]:
                raise policy.subprocess.CalledProcessError(1, "fixture")
            return SimpleNamespace(stdout=json.dumps(expected))
        with mock.patch.object(hub_config, "is_hub", return_value=True), \
                mock.patch.object(policy, "topology_identity", return_value="b"*64), \
                mock.patch.object(rollout, "topology", return_value=SimpleNamespace(machines=[remote])), \
                mock.patch.object(policy.generation, "read_current_generation", return_value=mock.Mock(meta={"source_host_identity":"host"})), \
                mock.patch.object(policy.subprocess, "run", side_effect=invoke):
            for action in ("enable", "status", "revoke"):
                self.assertEqual(policy.apply_topology(self.root, action), [expected])
            release["targets"]["slot"] = "other-ssh"
            path.write_text(json.dumps(release))
            self.assertIn("error", policy.apply_topology(self.root, "enable")[0])

    def test_replacement_ssh_host_cannot_receive_the_grant(self):
        with mock.patch.object(hub_config, "local_machine", return_value="node"), \
                mock.patch.object(policy, "topology_identity", return_value="hub"), \
                mock.patch.object(policy, "self_certified_host_identity", return_value="replacement"):
            with self.assertRaises(ValueError):
                policy.node_result(self.root, "enable", "node", "hub", "admitted-old-host")
        self.assertFalse(policy.policy_path(self.root).exists())


class TransportRecheckTests(ScheduledReaderFixture):
    def setUp(self):
        super().setUp()
        self.child_route = self.route.replace("a"*32, "c"*32)
        self.batch.transport_environment.side_effect = lambda original_env: {**original_env, network_policy.INTERNAL: self.child_route}
        self.client = self.auth.parent / "client.json"
        observations = mock.patch.object(network_policy, "observations", side_effect=lambda route: fixture_bridge_status(self.client, route))
        observations.start()
        self.addCleanup(observations.stop)
        auth = json.loads(self.auth.read_text())
        claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 7200}).encode()).decode().rstrip("=")
        self.token = "fixture." + claims + ".fixture"
        auth["tokens"]["access_token"] = self.token
        self.auth.write_text(json.dumps(auth))
        self.client.write_text(json.dumps({
            "initialize": {"userAgent": "agent_monitor/0.174.0 (fixture)", "codexHome": str(self.auth.parent)},
            "experimentalFeature/list": {"data": [{"name": "runtime_agent_instances", "enabled": False}], "nextCursor": None},
            "fixtureUserConfig": {},
            "fixtureConnectedScopes": ["auto-" + letter*32 for letter in "abc"],
        }))
        self.response.write_text(json.dumps({"error": {"code": -32603, "message": WIRE_TRANSPORT}}))

    def set_connected_scopes(self, letters):
        client = json.loads(self.client.read_text())
        client["fixtureConnectedScopes"] = ["auto-" + letter*32 for letter in letters]
        self.client.write_text(json.dumps(client))

    def test_native_transport_after_registration(self):
        self.check_later_registration(self.eligible_transport_pause, standby=True)

    def test_shared_pause_restores_only_observed_fields(self):
        empty = dict(query_state=None, refresh_error=None, refresh_failure=None)
        for original in ({}, {"query_state": "passive"}, dict(query_state="succeeded", refresh_error=None),
                         dict(query_state="failed", refresh_error="old", refresh_failure={"stage": "quota_read"})):
            block = dict(original)
            quota_service.remember_pre_pause_query(block)
            block.update(query_state="paused", refresh_error="hold", refresh_failure={"stage": "shared"})
            quota_service.clear_pause_projection(block)
            self.assertEqual(block, dict(original, refresh_pause=None))
        legacy = dict(query_state="paused", refresh_error="hold", pre_pause_query=empty)
        quota_service.clear_pause_projection(legacy)
        self.assertEqual(legacy, {"refresh_pause": None})

    def test_original_profile_keeps_native_row_during_recheck(self):
        self.check_registered_source(standby=False)

    def test_idle_native_returns_to_passive_after_profile_recheck(self):
        self.check_registered_source(standby=True)

    def check_registered_source(self, *, standby):
        from agent_monitor import http_server
        from scripts import verify_quota_updates as verifier
        failure = self.response.read_bytes()
        self.shared_profile()
        if standby:
            self.standby()
        policy.change_transport(self.root, "enable")
        self.response.write_bytes(failure)
        self.tick()
        state = self.controls.read("codex")
        self.assertEqual(state["pause"]["failure"]["account_profile"], "portable")
        self.due(state)
        self.successful_response()
        self.offer_peer_balance()
        for _ in range(2):
            self.tick()
            self.assertEqual(self.count(), 2)
            request = self.controls.read("codex")["last_recovery"]["request"]
            self.assertEqual((request["profile"], request["pause_id"]), ("portable", state["pause"]["id"]))
            saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]
            self.assertIsNone(saved.get("account_profile"))
            device = SimpleNamespace(host="reader", meta={"rate_limits": {"codex": saved}})
            with mock.patch.object(hub_config, "enabled", return_value=False):
                limits = http_server.QUOTA_VIEW.live_from_admission(SimpleNamespace(admitted=[device]))
            row, = limits["codex"]["accounts"]
            by_profile = {item.get("profile"): item for item in row["quota_updates"]}
            self.assertEqual(set(by_profile), {None, "portable"})
            self.assertEqual(by_profile["portable"]["query_state"], "succeeded")
            if standby:
                self.assertIsNone(by_profile[None].get("observed_at"))
                self.assertNotIn("refresh_error", saved)
            row.update(presence="in_use", operator_disabled=False)
            result = verifier.inspect_account(row, [], time.time())
            self.assertFalse(result["issues"])
            self.assertFalse(result["unknown"])

    def test_registered_recheck_needs_selection_and_the_operation_lock(self):
        from agent_monitor.accounts.codex_accounts import lock_file
        home = self.shared_profile(start_pause=self.eligible_transport_pause)
        state = self.controls.read("codex")
        self.due(state)
        settings = policy.quota_settings

        def select(enabled):
            choices = settings.read(self.root)
            keys = [choices["accounts"][0]["key"]] if enabled else []
            settings.change(dict(revision=choices["revision"], selected=keys), self.root)
            status = policy.transport_status(self.root, state["pause"], self.account, None, self.auth)
            self.assertEqual(status["state"], "awaiting_cycle" if enabled else "not_selected")

        select(False)
        self.assert_still_paused(state)
        select(True)
        with lock_file(home.parent / ".lock"):
            self.assert_still_paused(state)
            self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])
        self.tick()
        self.assertEqual(self.count(), 2)
        self.assertNotIn("pause", self.controls.read("codex"))

    def test_linked_file_does_not_authorize_another_directory(self):
        self.shared_profile(link_file=True, start_pause=self.eligible_transport_pause)
        state = self.controls.read("codex")
        status = policy.transport_status(self.root, state["pause"], self.account, None, self.auth)
        self.assertEqual((status["grant"], status["state"]), ("enabled", "conditions_changed"))
        self.due(state)
        self.assert_still_paused(state)
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])

    def test_event_change_during_preparation_stops_before_the_quota_scope(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.batch.reset_mock()
        prepare = self.batch.environment.side_effect

        def replace():
            self.controls._save("codex", dict(state, pause=dict(state["pause"], id="different")))
            return prepare()

        self.batch.environment.side_effect = replace
        self.tick()
        self.batch.environment.assert_called_once()
        self.batch.replacement_environment.assert_not_called()
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.controls.read("codex")["pause"]["id"], "different")

    def test_withdraw_registration_before_claim(self):
        self.shared_profile(start_pause=self.eligible_transport_pause)
        state = self.controls.read("codex")
        self.due(state)
        prepare = self.batch.environment.side_effect

        def deselect():
            self.batch.environment.side_effect = prepare
            settings = policy.quota_settings
            settings.change(dict(revision=settings.read(self.root)["revision"], selected=[]), self.root)
            return prepare()

        self.batch.environment.side_effect = deselect
        self.assert_still_paused(state)
        self.assertIs(self.batch.environment.side_effect, prepare)
        self.batch.replacement_environment.assert_not_called()
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])

    def pause_after_first_read(self):
        result = self.tick()
        self.assertEqual(result["query_state"], "paused", result.get("refresh_error"))
        self.assertEqual(self.count(), 1)
        return self.controls.read("codex")

    def eligible_transport_pause(self):
        policy.change_transport(self.root, "enable")
        state = self.pause_after_first_read()
        facts = state["pause"]["failure"]
        self.assertIs(facts.get("official_quota_transport"), True)
        self.assertEqual(facts.get("transport_client_version"), "0.174.0")
        self.assertEqual(facts.get("transport_credential_sha256"), hashlib.sha256(self.token.encode()).hexdigest())
        self.assertEqual(facts.get("quota_egress_sha256"), self.batch.quota_egress[1])
        return state

    def assert_still_paused(self, state, reads=1):
        self.tick()
        self.assertEqual(self.count(), reads)
        pause = self.controls.read("codex")["pause"]
        self.assertEqual(pause["id"], state["pause"]["id"])

    def test_recovery_card_uses_current_profile_selection(self):
        pause = self.eligible_transport_pause()["pause"]
        name = "portable"
        pause["failure"]["account_profile"] = name
        row = {"profile": name, "account_id": self.account.account_id, "account_label": self.account.label}
        for selected, follow, expected in [(False, False, "not_selected"), (False, True, "follow_running"),
                                          (True, False, "awaiting_cycle")]:
            with self.subTest(selected=selected, follow=follow):
                settings = {"accounts": [{**row, "enabled": selected}], "follow_running": follow}
                with mock.patch.object(policy.quota_settings, "read", return_value=settings):
                    result = policy.transport_status(self.root, pause, self.account, name, self.auth)
                self.assertEqual(result["state"], expected)

    def test_native_recovery_card_shows_current_usage_condition(self):
        pause = self.eligible_transport_pause()["pause"]
        config = self.root / "active.json"
        settings = hub_config.configuration()
        settings.pop("native_codex_quota_after_use_since", None)
        since = datetime.fromtimestamp(time.time() - 300, timezone.utc).isoformat()

        def status():
            config.write_text(json.dumps(settings))
            return policy.transport_status(self.root, pause, self.account, None, self.auth)

        with mock.patch.object(hub_config, "CONFIG_PATH", config):
            fixed = status()
            self.assertEqual(fixed["state"], "awaiting_cycle")
            settings["native_codex_quota_after_use_since"] = since
            self.assertEqual(status(), {**fixed, "state": "native_after_use"})
            policy.change_transport(self.root, "revoke")
            self.assertEqual(status(), {"grant": "disabled", "state": "disabled"})
        self.assertEqual(self.count(), 1)

    def test_disable_after_readback_blocks_release(self):
        self.check_release_after_exclusion(self.eligible_transport_pause())

    def test_unrelated_disable_after_readback_allows_release(self):
        self.check_release_after_exclusion(self.eligible_transport_pause(), unrelated=True)

    def test_restored_after_readback_blocks_release(self):
        self.check_release_after_exclusion(self.eligible_transport_pause(), restore=True)

    def test_other_workspace_restored_after_readback_allows_release(self):
        self.check_release_after_exclusion(self.eligible_transport_pause(), unrelated=True, restore=True)

    def test_changed_source_after_readback_blocks_release(self):
        self.check_changed_evidence_after_readback(self.eligible_transport_pause(), "source")

    def test_changed_identity_after_readback_blocks_release(self):
        self.check_changed_evidence_after_readback(self.eligible_transport_pause(), "identity")

    def test_changed_generation_after_readback_keeps_the_reading_and_pause(self):
        self.check_changed_evidence_after_readback(self.eligible_transport_pause(), "generation")
        state = self.controls.read("codex")
        self.assertTrue(state["pause"]["probe_attempt"]["id"])
        self.assertIs(state["last_recovery"]["ok"], False)
        saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]
        self.assertEqual(saved["five_hour_pct"], 17)

    def test_changed_generation_after_release_preserves_the_original_receipt(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        before = self.source_evidence()
        resume = Controls.resume

        def rotate_after_release(controls, *args, **kwargs):
            result = resume(controls, *args, **kwargs)
            auth = json.loads(self.auth.read_text())
            auth["tokens"]["access_token"] += "-rotated"
            self.auth.write_text(json.dumps(auth))
            return result

        with mock.patch.object(Controls, "resume", rotate_after_release):
            result = self.tick()
        self.assertNotEqual(codex_quota.credential_digest(self.auth),
                            state["pause"]["failure"]["transport_credential_sha256"])
        self.assertEqual(result["query_state"], "succeeded")
        self.assertNotIn("pause", self.controls.read("codex"))
        self.check_source_result(before)
        self.assertEqual(self.count(), 2)

    def test_transport_succeeds_once_at_normal_interval_and_saves(self):
        self.assertFalse(policy.change(self.root, "status"))
        state = self.eligible_transport_pause()
        self.successful_response()
        self.assert_still_paused(state)
        self.due(state)
        before = self.source_evidence()
        result = self.tick()
        self.assertEqual(result["query_state"], "succeeded", result.get("refresh_error"))
        self.check_source_result(before)
        self.assertEqual(self.count(), 2)
        local = self.controls.read("codex")
        self.assertNotIn("pause", local)
        request = local["last_recovery"]["request"]
        self.assertEqual((request["mode"], request["pause_id"]), ("temporary_quota_transport", state["pause"]["id"]))
        saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]
        self.assertEqual(saved["five_hour_pct"], 17)
        calls = (self.auth.parent / "calls").read_text().splitlines()
        routes = (self.auth.parent / "routes").read_text().splitlines()
        quota_routes = [route for method, route in zip(calls, routes, strict=True) if method == "account/rateLimits/read"]
        self.assertEqual(quota_routes, ["agent-monitor.auto-" + "c"*32, "agent-monitor.auto-" + "b"*32])
        self.assertEqual(self.tick()["five_hour_pct"], 17)
        self.assertEqual(self.count(), 2)

    def test_incident_deadline_follows_the_recovered_login_not_its_sibling(self):
        from agent_monitor.quota import egress_recheck
        from agent_monitor.runtime import hub
        from scripts import verify_quota_updates as verifier

        def report():
            source = self.source_evidence()
            return dict(source_incident=source, accounts={source["member"]: dict(active=True, pending=None)},
                        incident=dict(management_machine="reader"), outstanding=[], missing=[], time=source["checked_at"])

        self.due(self.eligible_transport_pause())
        self.successful_response()
        now = time.time()
        hub.mark_quota_collected(root=self.root, now=now - 780)
        before = report()
        saved = self.tick()
        self.assertEqual(saved["query_state"], "succeeded")
        clock = egress_recheck.Collection(self.root)
        stamp = datetime.fromtimestamp(now - 220, timezone.utc).isoformat()
        clock.native_checked("codex", self.account, False, dict(refresh_attempted_at=stamp))
        clock.finish()
        for age in (605, 5):
            with self.subTest(shared_age=age):
                hub.mark_quota_collected(root=self.root, now=now - age)
                current = report()
                self.assertEqual(current["source_incident"].get("schedule_clock_scope"), "native_login")
                progress = verifier.incident_progress(current, before)
                self.assertEqual((progress["recovery"], progress["next_cycle"], progress["due_bound"]),
                                 ("confirmed", "not_due", "exact"))
                self.assertAlmostEqual(progress["due_at"], now + 380, places=4)
                for offset, due in ((379, False), (381, True)):
                    run = egress_recheck.Collection(self.root)
                    run.started = now + offset
                    shared = hub.native_quota_due(root=self.root, now=run.started)
                    self.assertIs(run.native_due("codex", self.account, shared, saved), due)
        self.assertEqual(self.count(), 2)

    def test_peer_settles_standby_use_before_transport_claim(self):
        self.check_peer_arrival(self.eligible_transport_pause())

    def test_peer_cannot_cancel_claimed_transport_attempt(self):
        self.check_peer_arrival(self.eligible_transport_pause(), after_claim=True)

    def test_peer_before_last_use_leaves_transport_recheck_due(self):
        self.check_peer_arrival(self.eligible_transport_pause(), too_old=True)

    def test_late_coverage_settles_use_but_not_registered_probe(self):
        self.shared_profile(start_pause=self.eligible_transport_pause)
        self.check_peer_arrival(self.controls.read("codex"), registered=True)

    def test_fixed_native_still_recovers_on_late_coverage(self):
        self.check_peer_arrival(self.eligible_transport_pause(), fixed=True)

    def test_peer_does_not_starve_fixed_native_transport_recovery(self):
        client = json.loads(self.client.read_text())
        client["initialize"]["userAgent"] = "agent_monitor/0.166.0 (fixture)"
        self.client.write_text(json.dumps(client))
        policy.change_transport(self.root, "enable")
        self.assertEqual(self.tick()["query_state"], "paused")
        state = self.controls.read("codex")
        self.assertEqual(self.count(), 2)
        self.successful_response()
        self.offer_peer_balance()
        self.batch.reset_mock()
        waiting = self.tick()
        self.assertEqual(waiting["quota_update"]["update_reason"], "peer_covered")
        self.assertEqual(waiting["refresh_pause"]["id"], state["pause"]["id"])
        self.batch.environment.assert_not_called()
        self.assertEqual(self.count(), 2)
        self.due(state)
        before = self.source_evidence()
        result = self.tick()
        self.assertEqual(result["query_state"], "succeeded", result.get("refresh_error"))
        self.assertEqual(result["quota_update"]["update_reason"], "native_schedule")
        self.assertNotIn("peer_coverage", result["quota_update"])
        self.check_source_result(before)
        self.assertEqual(self.count(), 3)
        saved = self.controls.read("codex")
        self.assertNotIn("pause", saved)
        self.assertIs(saved["last_recovery"]["automatic"], True)
        self.assertEqual(saved["last_recovery"]["request"]["mode"], "temporary_quota_transport")
        self.assertEqual(self.tick()["five_hour_pct"], 17)
        self.assertEqual(self.count(), 3)

    def test_manual_recovery_between_selection_and_admission(self):
        self.check_interleaved_recovery("selected", peer=False)

    def test_manual_recovery_while_waiting_for_the_claim(self):
        self.check_interleaved_recovery("claim")

    def test_manual_recovery_before_the_last_snapshot_write(self):
        self.check_interleaved_recovery("publish")

    def test_an_intervening_scheduled_success_survives_peer_coverage(self):
        self.check_interleaved_recovery("selected", automatic=True)

    def check_interleaved_recovery(self, phase, *, automatic=False, peer=True):
        from agent_monitor.snapshots import exporter
        state = self.eligible_transport_pause()
        self.due(state)
        if peer:
            self.offer_peer_balance()
        if phase == "publish":
            # This collector cannot perform the recovery itself.
            policy.change_transport(self.root, "revoke")
        self.successful_response()
        event = state["pause"]["id"]
        owner, name = {"selected": (policy, "scheduled"), "claim": (Controls, "acquire"),
                       "publish": (quota_service, "save_cache")}[phase]
        original = getattr(owner, name)
        completed, visits = [], []

        def finish_first(*args, **kwargs):
            if not completed and (phase != "claim" or kwargs.get("probe_pause_id") == event):
                visits.append(phase)
                if phase != "publish" or len(visits) == 2:
                    completed.append(None)  # The manual reader uses the same entry points.
                    completed[0] = original(*args, **kwargs) if automatic else quota_service.recover_codex_quota(
                        self.account.label, event, expected_id=self.account.account_id, root=self.root, admitted_probe={})
            return original(*args, **kwargs)

        def collect():
            return exporter._rate_limits(refresh=True, scheduled=True, automatic=True)["codex"]

        with mock.patch.object(exporter, "ROOT", self.root):
            with mock.patch.object(owner, name, finish_first):
                result = collect()
            self.assertEqual(len(completed), 1)
            snapshot = quota_service.read_cache(self.root / "state/quota_snapshot.json")["codex"]
            for row in (result, snapshot, collect()):
                self.assertEqual(row["query_state"], "succeeded")
                self.assertEqual(row["five_hour_pct"], 17)
                self.assertEqual(row["quota_observation"], completed[0]["quota_observation"])
                self.assertEqual(row["refresh_attempted_at"], completed[0]["refresh_attempted_at"])
                self.assertFalse(row.get("refresh_pause"))
                self.assertNotEqual((row.get("quota_update") or {}).get("update_reason"), "peer_covered")
            self.assertEqual(self.count(), 2)

    def test_earlier_success_does_not_supersede_a_block_in_this_collection(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        self.assertEqual(self.tick()["query_state"], "succeeded")
        result = quota_service.rate_limits(refresh=True, scheduled=True, automatic=True, regular_native=True,
                                           blocked_accounts={"codex": ["*"]}, root=self.root)
        saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")
        for snapshot in (result, saved):
            self.assertEqual(snapshot["codex"]["query_state"], "blocked")
            self.assertFalse(snapshot["codex"].get("refresh_attempted_at"))
        self.assertEqual(saved["codex"]["five_hour_pct"], 17)
        self.assertEqual(self.count(), 2)

    def test_intervening_manual_success_keeps_the_current_block(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        original = quota_service.save_cache
        completed = []

        def finish_before_publish(*args, **kwargs):
            if not completed:
                completed.append(None)
                completed[0] = quota_service.recover_codex_quota(
                    self.account.label, state["pause"]["id"], expected_id=self.account.account_id,
                    root=self.root, admitted_probe={})
            return original(*args, **kwargs)

        with mock.patch.object(quota_service, "save_cache", finish_before_publish):
            result = quota_service.rate_limits(refresh=True, scheduled=True, automatic=True, regular_native=True,
                                               blocked_accounts={"codex": ["*"]}, root=self.root)
        saved = quota_service.read_cache(self.root / "state/quota_snapshot.json")
        for snapshot in (result, saved):
            row = snapshot["codex"]
            self.assertEqual(row["query_state"], "blocked")
            self.assertIn("本机未再次查询", row["refresh_error"])
            self.assertFalse(row.get("refresh_pause"))
            self.assertEqual(row["five_hour_pct"], 17)
            self.assertEqual(row["quota_observation"], completed[0]["quota_observation"])
            self.assertEqual(row["refresh_attempted_at"], completed[0]["refresh_attempted_at"])
        self.assertEqual(self.count(), 2)

    def test_late_success_cannot_overwrite_a_new_failure_or_lift_a_different_pause(self):
        original = self.eligible_transport_pause()
        self.due(original)
        self.successful_response()
        first = self.tick()
        self.assertEqual(first["query_state"], "succeeded")
        cache = self.root / "state/quota_snapshot.json"
        saved = quota_service.read_cache(cache)["codex"]
        now = datetime.now(timezone.utc).isoformat()
        failed = dict(saved, query_state="failed", refresh_error="new failure", refresh_attempted_at=now)
        quota_service.save_cache(cache, {"codex": failed})
        stale = {"codex": dict(first)}
        quota_service.save_cache(cache, stale, initial_checks=quota_service._collection_checks(first))
        for row in (stale["codex"], quota_service.read_cache(cache)["codex"]):
            self.assertEqual((row["query_state"], row["refresh_error"]), ("failed", "new failure"))
            self.assertEqual(row["five_hour_pct"], 17)
        self.controls._save("codex", dict(original, pause=dict(original["pause"], id="another")))
        stale = {"codex": dict(first)}
        quota_service.save_cache(cache, stale, initial_checks=quota_service._collection_checks(first))
        for row in (stale["codex"], quota_service.read_cache(cache)["codex"]):
            self.assertEqual(row["refresh_pause"]["id"], "another")
            self.assertEqual(row["pre_pause_query"]["query_state"], "failed")
            self.assertEqual(row["refresh_attempted_at"], now)

    def test_covered_read_never_follows_a_changed_pause_or_falls_back(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.offer_peer_balance()
        self.successful_response()
        scheduled = policy.scheduled
        for replacement in (None, dict(state["pause"], id="different")):
            with self.subTest(replaced=bool(replacement)):
                self.controls._save("codex", state)
                def change(*args, **kwargs):
                    self.controls._save("codex", dict(state, pause=replacement))
                    return scheduled(*args, **kwargs)
                self.batch.reset_mock()
                with mock.patch.object(policy, "scheduled", side_effect=change) as check:
                    result = self.tick()
                check.assert_called_once()
                self.assertEqual(self.count(), 1)
                self.batch.environment.assert_not_called()
                self.assertEqual(result["quota_update"]["update_reason"], "peer_covered")
                self.assertEqual(self.controls.read("codex").get("pause"), replacement)

    def test_covered_pause_keeps_grant_selection_and_spent_probe_limits(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.offer_peer_balance()
        self.batch.reset_mock()
        policy.change_transport(self.root, "revoke")
        self.assert_still_paused(state)
        policy.change_transport(self.root, "enable")
        operator = self.root / "state/codex-accounts/member/profile.json"
        operator.parent.mkdir(parents=True)
        operator.write_text(json.dumps({"account_id": self.account.account_id,
                                        "email": self.account.label.upper(), "disabled": True}))
        self.assert_still_paused(state)
        operator.unlink()
        cache = self.root / "state/quota_snapshot.json"
        attempted = quota_service.read_cache(cache)["codex"]["refresh_attempted_at"]
        blocked = quota_service.rate_limits(refresh=True, scheduled=True, automatic=True, root=self.root,
                                            blocked_accounts={"codex": ["*"]})
        for item in (blocked, quota_service.read_cache(cache)):
            self.assertEqual(item["codex"]["refresh_attempted_at"], attempted)
        self.assertEqual(self.count(), 1)
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])
        self.batch.environment.assert_not_called()
        self.assert_still_paused(state, reads=2)
        spent = self.controls.read("codex")["pause"]["probe_attempt"]["id"]
        self.successful_response()
        self.assert_still_paused(state, reads=2)
        self.assertEqual(self.controls.read("codex")["pause"]["probe_attempt"]["id"], spent)

    def test_covered_native_rechecks_registration_before_claim(self):
        self.check_reader_change("register")

    def test_covered_release_while_acquiring_keeps_the_last_query(self):
        self.check_preparation_change("release")

    def test_covered_replacement_while_acquiring_keeps_the_last_query(self):
        self.check_preparation_change("replace")

    def test_covered_revocation_at_first_dispatch_keeps_the_last_query(self):
        self.check_preparation_change("revoke")

    def test_covered_changed_egress_keeps_diagnostic_and_last_query(self):
        self.check_preparation_change("egress")

    def check_preparation_change(self, change):
        state = self.eligible_transport_pause()
        self.due(state)
        self.offer_peer_balance()
        self.successful_response()
        cache = self.root / "state/quota_snapshot.json"
        prior = quota_service.read_cache(cache)["codex"]["refresh_attempted_at"]
        preparing = change in ("revoke", "egress")
        owner, step = (policy, "dispatch") if preparing else (Controls, "acquire")
        original = getattr(owner, step)
        calls = []

        def interrupt(*args, **kwargs):
            if preparing or kwargs.get("probe_pause_id") == state["pause"]["id"]:
                calls.append(change)
                if change == "revoke":
                    policy.change_transport(self.root, "revoke")
                elif change == "egress":
                    self.batch.quota_egress = ("DIRECT", "b"*64)
                else:
                    self.controls.resume("codex", state["pause"]["id"])
                    if change == "replace":
                        self.controls._save("codex", dict(state, pause=dict(state["pause"], id="replacement")))
            return original(*args, **kwargs)

        with mock.patch.object(owner, step, interrupt):
            result = self.tick()
        self.assertEqual(calls, [change])
        self.assertEqual(self.count(), 1)
        pause = self.controls.read("codex").get("pause")
        self.assertNotIn("probe_attempt", pause or {})
        for row in (result, quota_service.read_cache(cache)["codex"]):
            self.assertEqual(row["refresh_attempted_at"], prior)
            self.assertEqual((row.get("refresh_pause") or {}).get("id"), (pause or {}).get("id"))
            self.assertEqual(row["quota_update"]["update_reason"], "peer_covered")
            if change == "egress":
                self.assertIn("出口", row["refresh_error"])
            if change == "release":
                self.assertEqual(row["query_state"], "failed")  # The initial transport error is still the last query.

    def test_covered_native_rechecks_registration_before_dispatch(self):
        self.check_reader_change("register", claimed=True)

    def test_other_home_for_same_member_keeps_native_recheck(self):
        self.check_reader_change("other_home")

    def test_unclaimed_revocation_preserves_the_query_time(self):
        self.check_reader_change("revoke")

    def test_claimed_revocation_does_not_refund_the_attempt(self):
        self.check_reader_change("revoke", claimed=True)

    def test_native_disabled_while_preparing_a_probe(self):
        self.check_reader_change("disable")

    def test_native_disabled_immediately_before_dispatch(self):
        self.check_reader_change("disable", claimed=True)

    def test_new_selection_waits_for_the_next_collection(self):
        self.check_reader_change("register_selected")

    def register_running_task(self, folder):
        from agent_monitor.runtime.process_identity import identity
        pid = os.getpid()
        (folder / "running-tasks").mkdir()
        account = json.loads((folder / "profile.json").read_text())["identity"]
        (folder / "running-tasks/1.json").write_text(json.dumps(
            dict(version=1, profile="portable", account=account, pid=pid, process_identity=identity(pid))))

    def test_follow_running_on_a_later_registration_uses_current_activity(self):
        folder = self.shared_profile(start_pause=self.eligible_transport_pause).parent
        self.standby()
        self.due(self.controls.read("codex"))
        settings = policy.quota_settings
        settings.change(dict(revision=settings.read(self.root)["revision"], selected=[], follow_running=True), self.root)
        self.tick()
        self.assertEqual(self.count(), 1)
        self.register_running_task(folder)
        self.tick()
        self.assertEqual(self.count(), 2)
        self.assertNotIn("pause", self.controls.read("codex"))

    def test_registered_login_needs_the_original_source_marker(self):
        self.shared_profile(start_pause=self.eligible_transport_pause)
        state = self.controls.read("codex")
        self.assertTrue(state["pause"]["failure"].pop("native_source"))
        self.due(state)
        status = policy.transport_status(self.root, state["pause"], self.account, None, self.auth)
        self.assertEqual(status["state"], "insufficient_evidence")
        self.assert_still_paused(state)
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])

    def test_card_identifies_the_registered_directory_with_two_logins(self):
        from agent_monitor.quota import quota_recovery
        from agent_monitor.snapshots import exporter, generation
        home = self.shared_profile(start_pause=self.eligible_transport_pause)
        other = home.parent.parent / "other"
        (other / "codex").mkdir(parents=True)
        (other / "codex/auth.json").write_bytes(self.auth.read_bytes())
        profile = json.loads((home.parent / "profile.json").read_text())
        (other / "profile.json").write_text(json.dumps(dict(profile, name="other")))
        settings = policy.quota_settings

        def card():
            with mock.patch.object(exporter, "ROOT", self.root), \
                    mock.patch.object(generation, "self_certified_host_identity", return_value="host"):
                value = quota_recovery.local_status()
            self.assertEqual(value["account"]["quota_profile"], "")
            return value["transport_recheck"]

        choices = settings.read(self.root)
        rows = {item["profile"]: item["key"] for item in choices["accounts"]}
        self.assertEqual(set(rows), {"portable", "other"})
        choices = settings.change(dict(revision=choices["revision"], selected=[rows["other"]]), self.root)
        current = card()
        self.assertEqual(current["state"], "not_selected")
        self.assertEqual(current["selection_profile"], "portable")
        settings.change(dict(revision=choices["revision"], selected=[rows[current["selection_profile"]]]), self.root)
        self.assertEqual(card()["state"], "awaiting_cycle")
        self.assertEqual(self.count(), 1)
        self.due(self.controls.read("codex"))
        self.tick()
        self.assertEqual(self.count(), 2)
        self.assertIsNone(self.controls.read("codex")["last_recovery"]["request"]["profile"])

    def check_selection_change(self, start, end, *, claimed=False):
        home = self.shared_profile(start_pause=self.eligible_transport_pause)
        self.register_running_task(home.parent)
        state = self.controls.read("codex")
        self.due(state)
        settings = policy.quota_settings
        cache = self.root / "state/quota_snapshot.json"
        last = json.loads(cache.read_text())["codex"]["refresh_attempted_at"]

        def select(mode):
            current = settings.read(self.root)
            keys = [current["accounts"][0]["key"]] if mode in {"fixed", "both"} else []
            settings.change(dict(revision=current["revision"], selected=keys, follow_running=mode != "fixed"), self.root)

        if claimed:
            select(end)
            path = self.root / "state/quota-settings.json"
            (home / "change-on-initialize").write_text(json.dumps([str(path), path.read_text()]))
        else:
            prepare = self.batch.environment.side_effect

            def switch():
                self.batch.environment.side_effect = prepare
                select(end)
                return prepare()

            self.batch.environment.side_effect = switch
        select(start)
        self.tick()
        if start == "both":
            self.assertNotIn("pause", self.controls.read("codex"))
            self.assertEqual(self.count(), 2)
            return
        self.assertEqual(self.count(), 1)
        pause = self.controls.read("codex")["pause"]
        self.assertEqual(pause["id"], state["pause"]["id"])
        self.assertEqual("probe_attempt" in pause, claimed)
        self.assertEqual(json.loads(cache.read_text())["codex"]["refresh_attempted_at"], last)
        self.tick()
        self.assertEqual(self.count(), 1 if claimed else 2)

    def test_fixed_cannot_switch_to_follow_during_preparation(self):
        self.check_selection_change("fixed", "running")

    def test_follow_cannot_switch_to_fixed_during_preparation(self):
        self.check_selection_change("running", "fixed")

    def test_selection_switched_after_claim_is_not_refunded(self):
        self.check_selection_change("running", "fixed", claimed=True)

    def test_existing_follow_still_qualifies_when_fixed_is_removed(self):
        self.check_selection_change("both", "running")

    def test_reregistering_same_name_at_initialize_keeps_spent_pause(self):
        home = self.shared_profile(start_pause=self.eligible_transport_pause)
        state = self.controls.read("codex")
        self.due(state)
        card = home.parent / "profile.json"
        change = home / "change-on-initialize"
        change.write_text(json.dumps((str(card), card.read_text() + "\n")))
        self.assert_still_paused(state)
        self.assertFalse(change.exists())
        self.assertTrue(self.controls.read("codex")["pause"]["probe_attempt"])
        self.assert_still_paused(state)

    def check_reader_change(self, change, *, claimed=False):
        folder = self.root / ".local/share/codex-accounts/portable"
        home = folder / "codex"
        folder.mkdir(parents=True)
        if change in ("register", "register_selected"):
            self.auth.parent.rename(home)
            self.auth.parent.symlink_to(home, target_is_directory=True)
        elif change == "other_home":
            home.mkdir()
            (home / "auth.json").write_bytes(self.auth.read_bytes())

        with mock.patch.object(codex_profiles, "discover", real_discover):
            state = self.eligible_transport_pause()
            self.due(state)
            self.offer_peer_balance()
            self.successful_response()
            cache = self.root / "state/quota_snapshot.json"
            prior = quota_service.read_cache(cache)["codex"]["refresh_attempted_at"]
            step = quota_refresh.module_command if claimed else self.batch.environment
            original = step.side_effect

            def update(*args, **kwargs):
                step.side_effect = original
                identity = dict(account_id=self.account.account_id, email=self.account.label, subject="fixture")
                if change == "revoke":
                    policy.change_transport(self.root, "revoke")
                elif change == "disable":
                    card = self.root / "state/codex-accounts/member/profile.json"
                    card.parent.mkdir(parents=True)
                    card.write_text(json.dumps(dict(identity, disabled=True)))
                else:
                    (folder / "profile.json").write_text(json.dumps(
                        dict(schema_version=1, name="portable", identity=identity)))
                    if change == "register_selected":
                        settings = policy.quota_settings
                        current = settings.read(self.root)
                        settings.change(dict(revision=current["revision"], selected=[current["accounts"][0]["key"]]), self.root)
                return original(*args, **kwargs)

            step.side_effect = update
            result = self.tick()
            self.assertIs(step.side_effect, original)
            current = self.controls.read("codex")
            if change in ("register", "other_home"):
                rows = policy.quota_settings.read(self.root, include_activity=False)["accounts"]
                self.assertEqual([(r["profile"], r["enabled"]) for r in rows], [("portable", False)])
            if change == "other_home":
                self.assertEqual(self.count(), 2)
                self.assertEqual(result["query_state"], "succeeded")
                self.assertNotIn("pause", current)
                return
            self.assertEqual(self.count(), 1)
            self.assertEqual(current["pause"]["id"], state["pause"]["id"])
            self.assertEqual(bool(current["pause"].get("probe_attempt")), claimed)
            self.assertEqual(result["query_state"], "paused")
            self.assertEqual(result["refresh_attempted_at"], prior)
            if not claimed:
                self.assertEqual(result["quota_update"]["update_reason"], "peer_covered")
            if change == "register_selected":
                self.tick()
                self.assertEqual(self.count(), 2)
                self.assertNotIn("pause", self.controls.read("codex"))
            else:
                self.assert_still_paused(state)

    def test_ordinary_switch_during_preparation(self):
        self.check_ordinary_schedule("prepare")

    def test_ordinary_switch_in_started_reader(self):
        self.check_ordinary_schedule("initialize", cached=True)

    def test_ordinary_switch_after_dispatch(self):
        self.check_ordinary_schedule("account/rateLimits/read")

    def test_ordinary_switch_after_first_transport_failure(self):
        self.check_ordinary_schedule("account/rateLimits/read", retry=True)

    def check_ordinary_schedule(self, phase, *, cached=False, retry=False):
        path = self.root / "selected-hub.json"
        config = hub_config.configuration()
        config.pop("native_codex_quota_after_use_since", None)
        path.write_text(json.dumps(config))
        config["native_codex_quota_after_use_since"] = "2020-01-01T00:00:00Z"
        with closing(sqlite3.connect(self.auth.parent / "state_5.sqlite")) as db:
            db.execute("CREATE TABLE threads(id, rollout_path, creator_account_id, creator_user_id, updated_at INTEGER, model_provider TEXT)")
        if retry:
            client = json.loads(self.client.read_text())
            client["initialize"]["userAgent"] = "agent_monitor/0.167.0 (fixture)"
            self.client.write_text(json.dumps(client))
            policy.change_transport(self.root, "enable")
        else:
            self.successful_response()
        calls = self.auth.parent / "calls"
        with mock.patch.object(hub_config, "CONFIG_PATH", path):
            previous = self.tick() if cached else {}
            if cached:
                self.assertEqual(self.count(), 1)
                (self.auth.parent / "calls").write_text("")
            if phase == "prepare":
                prepare = self.batch.environment.side_effect
                def change():
                    self.batch.environment.side_effect = prepare
                    path.write_text(json.dumps(config))
                    return prepare()
                self.batch.environment.side_effect = change
            else:
                switch = self.auth.parent / ("change-on-" + phase.replace("/", "-"))
                switch.write_text(json.dumps((str(path), json.dumps(config))))
            result = self.tick()
            self.assertEqual(hub_config.configuration(), config)
            current = self.controls.read("codex")
            if retry:
                self.assertEqual(self.count(), 1)
                self.assertEqual(result["query_state"], "paused")
                self.assertTrue(result.get("refresh_attempted_at"))
                failure = current["pause"]["failure"]
                self.assertTrue(failure["official_quota_transport"])
                self.assertIn("设置", failure["quota_retry_blocked"])
                return
            self.assertNotIn("pause", current)
            if phase == "account/rateLimits/read":
                self.assertEqual(self.count(), 1)
                self.assertEqual(result["query_state"], "succeeded")
                self.assertTrue(result["refresh_attempted_at"])
                self.assertEqual(result["five_hour_pct"], 17)
                return
            self.assertEqual(calls.exists(), phase != "prepare")
            self.assertEqual(self.count() if calls.exists() else 0, 0)
            self.assertEqual(result.get("refresh_attempted_at"), previous.get("refresh_attempted_at"))
            self.assertEqual(result["updated_at"], previous.get("updated_at", ""))
            self.assertIn("设置", result["refresh_error"])
            self.assertFalse(result["quota_update"]["eligible"])
            self.batch.environment.reset_mock()
            self.assertEqual(self.tick()["quota_update"]["update_reason"], "native_idle")
            self.batch.environment.assert_not_called()
            config.pop("native_codex_quota_after_use_since")
            path.write_text(json.dumps(config))
            self.assertEqual(self.tick()["query_state"], "succeeded")
            self.assertEqual(self.count(), 1)

    def test_schedule_changes_before_claim(self):
        self.check_schedule_change("prepare", peer=True)

    def test_schedule_changes_before_wire_request(self):
        self.check_schedule_change("claimed")

    def test_unknown_schedule_before_wire_request(self):
        self.check_schedule_change("claimed", peer=True, change="invalid")

    def test_schedule_changes_after_successful_read(self):
        self.check_schedule_change("read", peer=True)

    def test_same_usage_threshold_allows_current_use(self):
        self.check_schedule_change("claimed", change="equivalent")

    def test_new_usage_threshold_requires_a_new_decision(self):
        self.check_schedule_change("claimed", change="later")

    def test_usage_mode_returns_to_fixed_during_preparation(self):
        self.check_schedule_change("prepare", change="fixed")

    def check_schedule_change(self, phase, *, peer=False, change="standby"):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        cache = self.root / "state/quota_snapshot.json"
        previous = json.loads(cache.read_text())
        prior = previous["codex"]["refresh_attempted_at"]
        config = hub_config.configuration()
        setting = "native_codex_quota_after_use_since"
        config.pop(setting, None)
        if peer:
            self.offer_peer_balance()
        if change in ("equivalent", "later", "fixed"):
            config[setting] = "2020-01-01T00:00:00Z"
            used = datetime.fromtimestamp(time.time() - 5, timezone.utc).isoformat()
            previous["codex"]["quota_update"].update(follow_used=True, last_used_at=used)
            cache.write_text(json.dumps(previous))
        path = self.root / "schedule.json"
        selected = json.dumps(config)
        path.write_text(selected)

        def update():
            if change == "invalid":
                path.write_text("{")
                return
            if change == "fixed":
                del config[setting]
            elif change == "equivalent":
                config[setting] = "2020-01-01T08:00:00+08:00"
            else:
                config[setting] = datetime.now(timezone.utc).isoformat()
            path.write_text(json.dumps(config))

        original = quota_refresh.load_rate_limits

        def read(*args, **kwargs):
            if not kwargs.get("temporary_503"):
                return original(*args, **kwargs)
            try:
                value = original(*args, **kwargs)
            finally:
                if change == "invalid":
                    # Isolate a transient failure at dispatch. The later
                    # managed-account scan reads this file independently.
                    self.assertEqual(path.read_text(), "{")
                    path.write_text(selected)
            if phase == "read":
                update()
            return value

        with mock.patch.object(hub_config, "CONFIG_PATH", path), mock.patch.object(quota_refresh, "load_rate_limits", read):
            if phase != "read":
                step = self.batch.environment if phase == "prepare" else quota_refresh.module_command
                previous_step = step.side_effect

                def switch(*args, **kwargs):
                    step.side_effect = previous_step
                    update()
                    return previous_step(*args, **kwargs)
                step.side_effect = switch
            result = self.tick()
        if change != "invalid":
            self.assertNotEqual(path.read_text(), selected)
        current = self.controls.read("codex")
        if phase == "read" or change == "equivalent":
            self.assertEqual(self.count(), 2)
            self.assertEqual(result["query_state"], "succeeded")
            self.assertNotIn("pause", current)
            self.assertTrue(current["last_pause"]["probe_attempt"])
            self.assertTrue(current["last_recovery"]["ok"])
            return
        self.assertEqual(self.count(), 1)
        self.assertEqual(current["pause"]["id"], state["pause"]["id"])
        self.assertEqual(bool(current["pause"].get("probe_attempt")), phase == "claimed")
        self.assertEqual(result["query_state"], "paused")
        if phase == "prepare":
            self.assertEqual(result["refresh_attempted_at"], prior)
        else:
            self.assertFalse(current["last_recovery"]["ok"])

    def test_covered_standby_use_does_not_wake_a_paused_reader(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.offer_peer_balance()
        self.successful_response()
        self.batch.reset_mock()
        now = time.time()
        since = datetime.fromtimestamp(now - 300, timezone.utc).isoformat()
        used = datetime.fromtimestamp(now - 120, timezone.utc).isoformat()
        snapshot = self.root / "state/quota_snapshot.json"
        saved = json.loads(snapshot.read_text())
        saved["codex"]["quota_update"].update(follow_used=True, last_used_at=used)
        snapshot.write_text(json.dumps(saved))
        with mock.patch.object(hub_config, "configuration", return_value={"native_codex_quota_after_use_since": since}):
            self.assertEqual(self.tick()["quota_update"]["update_reason"], "peer_covered")
            self.assert_still_paused(state)
        self.batch.environment.assert_not_called()
        self.assertNotIn("probe_attempt", self.controls.read("codex")["pause"])

    def test_transport_without_original_permission_cannot_be_retroactively_admitted(self):
        self.assertFalse(policy.change_transport(self.root, "status"))
        state = self.pause_after_first_read()
        self.assertEqual(state["pause"]["failure"].get("transport_recheck_block"), "grant_inactive")
        self.due(state)
        self.successful_response()
        self.assert_still_paused(state)
        policy.change(self.root, "enable")
        self.assert_still_paused(state)
        policy.change_transport(self.root, "enable")
        self.assert_still_paused(state)

    def test_failed_transport_probe_stays_spent_after_restart_and_regrant(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.assert_still_paused(state, reads=2)
        self.controls = Controls(self.controls.root)
        spent = self.controls.read("codex")["pause"]["probe_attempt"]["id"]
        self.assertTrue(spent)
        self.successful_response()
        self.assert_still_paused(state, reads=2)
        policy.change_transport(self.root, "revoke")
        policy.change_transport(self.root, "enable")
        self.assert_still_paused(state, reads=2)
        self.assertEqual(self.controls.read("codex")["pause"]["probe_attempt"]["id"], spent)

    def test_existing_503_permission_cannot_arm_a_future_transport_probe(self):
        policy.change(self.root, "enable")
        state = self.pause_after_first_read()
        self.due(state)
        self.successful_response()
        self.assert_still_paused(state)
        policy.change_transport(self.root, "enable")
        self.assert_still_paused(state)

    def test_older_client_keeps_immediate_read_budget_separate_from_scheduled_probe(self):
        client = json.loads(self.client.read_text())
        client["initialize"]["userAgent"] = "agent_monitor/0.167.0 (fixture)"
        self.client.write_text(json.dumps(client))
        policy.change_transport(self.root, "enable")
        self.assertEqual(self.tick()["query_state"], "paused")
        state = self.controls.read("codex")
        self.assertEqual(state["pause"]["failure"].get("transport_client_version"), "0.167.0")
        self.assertEqual(self.count(), 2)
        self.successful_response()
        self.assert_still_paused(state, reads=2)
        self.due(state)
        self.assertEqual(self.tick()["five_hour_pct"], 17)
        self.assertEqual(self.count(), 3)

    def test_revoked_transport_permission_cannot_be_replaced_by_503_permission(self):
        state = self.eligible_transport_pause()
        self.due(state)
        policy.change(self.root, "enable")
        policy.change_transport(self.root, "revoke")
        self.successful_response()
        self.assert_still_paused(state)

    def test_sibling_connection_cannot_admit_transport_probe(self):
        policy.change_transport(self.root, "enable")
        self.set_connected_scopes("ab")
        state = self.pause_after_first_read()
        self.assertEqual(state["pause"]["failure"].get("transport_recheck_block"), "reader_connection")
        self.due(state)
        self.set_connected_scopes("abc")
        self.successful_response()
        self.assert_still_paused(state)

    def test_http_503_is_not_admitted_by_transport_permission(self):
        self.response.write_text(json.dumps({"error": {"code": -32603, "message": WIRE_503}}))
        policy.change_transport(self.root, "enable")
        state = self.pause_after_first_read()
        self.assertEqual(state["pause"]["failure"]["http_status"], 503)
        self.due(state)
        self.successful_response()
        self.assert_still_paused(state)

    def test_user_endpoint_change_is_not_hidden_by_probe_override(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        client = json.loads(self.client.read_text())
        client["fixtureUserConfig"]["chatgpt_base_url"] = "https://other.invalid/backend-api/"
        self.client.write_text(json.dumps(client))
        self.assert_still_paused(state)

    def test_same_credential_entering_refresh_window_cannot_probe(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        (self.auth.parent / "clock-offset").write_text("7100")
        self.assert_still_paused(state)

    def test_client_version_change_cannot_probe(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        client = json.loads(self.client.read_text())
        client["initialize"]["userAgent"] = "agent_monitor/0.175.0 (fixture)"
        self.client.write_text(json.dumps(client))
        self.assert_still_paused(state)

    def test_probe_reading_requires_its_own_connection_to_save(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.set_connected_scopes("ac")
        self.successful_response()
        self.assert_still_paused(state, reads=2)
        saved = quota_service.read_cache(self.root / "state/quota_snapshot.json").get("codex") or {}
        self.assertNotEqual(saved.get("five_hour_pct"), 17)
        self.set_connected_scopes("abc")
        self.assert_still_paused(state, reads=2)

    def test_original_identity_source_credential_and_egress_are_required(self):
        state = self.eligible_transport_pause()
        self.due(state)
        self.successful_response()
        original = self.auth.read_bytes()
        for field, changed in [("account_id", "different-workspace"), ("access_token", self.token + "-rotated")]:
            with self.subTest(field=field):
                value = json.loads(original)
                value["tokens"][field] = changed
                self.auth.write_text(json.dumps(value))
                self.assert_still_paused(state)
                self.auth.write_bytes(original)
        moved = self.auth.with_name("different-source.json")
        self.auth.rename(moved)
        self.auth.symlink_to(moved)
        self.assert_still_paused(state)
        self.auth.unlink()
        moved.rename(self.auth)
        with mock.patch.object(self.batch, "quota_egress", ("DIRECT", "f"*64)):
            self.assert_still_paused(state)
        self.assertEqual(self.tick()["five_hour_pct"], 17)
        self.assertEqual(self.count(), 2)


class OriginalEgressTests(unittest.TestCase):
    def test_original_connection_and_full_exit_are_both_required(self):
        route = "http://agent-monitor:fixture@127.0.0.1:9"
        at = "2026-11-01T00:00:00.123Z"
        event = {"target": "https://chatgpt.com", "route": "DIRECT", "result": "connected", "at": at, "generation": 7}
        status = {"generation": 7, "events": [event], "coverage": "recent_connections_only"}
        ip = ["203.0.113.17"]
        def probe(host, _route):
            return ({"host":host, "ip":ip[0], "country_code":"SG", "error":None},
                    {"route":"DIRECT", "generation":7})
        with mock.patch.object(automatic_egress, "_cache", None), \
                mock.patch.dict(os.environ, {network_policy.INTERNAL:route}), \
                mock.patch.object(automatic_egress, "_observed_probe", side_effect=probe), \
                mock.patch.object(network_policy, "observations", return_value=status), \
                mock.patch.object(network_policy, "admit_automatic"):
            batch = automatic_egress.Batch()
            env = batch.environment()
            original = policy.original_route(batch, env, at)
            self.assertEqual(len(original), 64)
            self.assertNotIn("ip", batch.targets[0])
            for events in [[], [dict(event, at="2000-01-01")], [dict(event, route="OTHER")],
                           [dict(event, generation=6)], [event]*64]:
                status["events"] = events
                self.assertIsNone(policy.original_route(batch, env, at))
            status["events"] = [event]
            automatic_egress._cache = None
            ip[0] = "203.0.113.18"
            changed = automatic_egress.Batch()
            self.assertNotEqual(policy.original_route(changed, changed.environment(), at), original)

class PassiveExporterTests(unittest.TestCase):
    def test_admitted_empty_exporter_needs_no_grant(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config/machines.json").write_text(json.dumps({"machines": [
                {"name":"other-label", "ssh_host":"localhost", "self":True}], "retired_names":[]}))
            with mock.patch.object(hub_config, "local_machine", return_value=None), \
                    mock.patch.object(policy, "self_certified_host_identity", return_value="host"), \
                    mock.patch.object(accounts, "CODEX_AUTH", root / "missing"), \
                    mock.patch.object(codex_profiles, "discover", return_value=[]):
                target = policy.exporter_identity(root)
                result = policy.node_result(root, "enable", "admitted", "a"*64, "host", target)
                self.assertEqual(result, {"machine":"admitted", "enabled":False, "applicability":"no_enabled_accounts"})
                self.assertFalse(policy.policy_path(root).exists())
                for host, deployment in [("other", target), ("host", "changed")]:
                    with self.assertRaises(ValueError):
                        policy.node_result(root, "enable", "admitted", "a"*64, host, deployment)
                self.assertFalse(policy.policy_path(root).exists())
                with self.assertRaises(ValueError):
                    policy.node_result(root, "enable")
                with mock.patch.object(policy, "exporter_has_query_account", side_effect=PermissionError):
                    with self.assertRaises(PermissionError):
                        policy.node_result(root, "enable", "admitted", "a"*64, "host", target)
                self.assertFalse(policy.policy_path(root).exists())
                with mock.patch.object(policy, "exporter_has_query_account", return_value=True):
                    self.assertTrue(policy.node_result(root, "enable", "admitted", "a"*64, "host", target)["enabled"])
                with mock.patch.object(policy, "write_message") as writer:
                    for action in ("status", "enable"):
                        self.assertEqual(policy.node_result(root, action, "admitted", "a"*64, "host", target), result)
                    writer.assert_not_called()
                self.assertFalse(policy.node_result(root, "revoke", "admitted", "a"*64, "host", target)["enabled"])
                self.assertFalse(json.loads(policy.policy_path(root).read_text())["enabled"])
