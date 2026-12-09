"""Two admitted source generations, one installed collector, no provider traffic."""
import io
import json
import os
import shlex
import subprocess
import sys
import time
import unittest
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from agent_monitor import hub_config
from agent_monitor.collection import CollectionCoordinator
from agent_monitor.accounts import account_holds
from agent_monitor.runtime import hub
from agent_monitor.views.query_view import ViewUnavailable
from agent_monitor.cli import export
from agent_monitor.quota import codex_quota, quota_coordination as coordination, quota_refresh, quota_service
from parsers import accounts
from agent_monitor.snapshots import exporter, sync
import test_used_codex_quota as used_tests


class CoordinationTests(unittest.TestCase):
    setUp = used_tests.UsedQuotaTests.setUp
    profile = used_tests.UsedQuotaTests.profile
    use = used_tests.UsedQuotaTests.use
    enable = used_tests.UsedQuotaTests.enable
    reading = used_tests.UsedQuotaTests.reading

    @staticmethod
    def iso(stamp):
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()

    def node(self, name, stamp, reset, member="alpha", **fields):
        pin = "host-v1:" + name[0] * 64
        block = {"account_id": "shared-workspace", "account_label": member + "@example.test",
                 "seven_day_pct": 20, "seven_day_resets_at": reset,
                 "quota_observation": {"source": "active_query", "observed_at": self.iso(stamp)}, **fields}
        return SimpleNamespace(host=name, meta={"source_host_identity": pin, "rate_limits": {"codex": block}})

    def offer(self, local, remote, now):
        pins = {node.host: node.meta["source_host_identity"] for node in (local, remote)}
        return coordination.offers([local, remote], pins, 3600, now)[local.host]

    def test_target_evidence_expiry_and_workspace_identity(self):
        now = 1700000000
        local = self.node("alpha", now-4000, now+100)
        remote = self.node("beta", now-500, now+70)
        extra = self.node("gamma", now-4, now+60, member="other").meta["rate_limits"]["codex"]
        remote.meta["rate_limits"]["codex"]["managed_accounts"] = [extra]
        packet = self.offer(local, remote, now)
        key = coordination.identity("shared-workspace", "alpha@example.test")
        self.assertEqual(json.loads(packet)["readings"], {key: [now-500, now+70]})
        self.assertNotIn("example.test", packet)
        self.assertNotIn("shared-workspace", packet)
        for other in (self.node("beta", now+1, now+80), self.node("beta", now-500, now-5),
                      self.node("beta", now-500, now+80, member="other"),
                      self.node("beta", now-500, now+80, quota_observation={"source": "codex_session", "observed_at": self.iso(now-500)})):
            self.assertFalse(json.loads(self.offer(local, other, now))["readings"])
        self.assertNotIn("alpha", coordination.offers([local, remote], {"alpha": "moved"}, 3600, now))
        pin = local.meta["source_host_identity"]
        with mock.patch.object(hub_config, "account_quota_coordination", return_value=True), mock.patch.object(coordination, "_host_identity", return_value=pin):
            coordination.receive(packet, "wrong-host", self.root)
            self.assertFalse((self.root / "state" / coordination.FILE).exists())
            coordination.receive(packet, pin, self.root)
            def via(at, used, **opts):
                return coordination.coverage(self.root, "shared-workspace", "alpha@example.test",
                    now=at, last_used_at=self.iso(used), interval_seconds=3600, **opts)
            self.assertTrue(via(now, now-500))
            self.assertFalse(via(now+70, now-500))
            self.assertFalse(via(now, now-499))
            self.assertFalse(via(now, now-500, coverage_required_after=self.iso(now-499)))
            newer = self.node("alpha", now-400, now+70).meta["rate_limits"]["codex"]
            self.assertFalse(via(now, now-500, local_readings=[newer]))

    def test_equal_time_local_evidence_can_shorten_or_invalidate_peer_coverage(self):
        now = 1700000000
        observed = now - 500
        remote = self.node("beta", observed, now + 70)
        original = self.node("alpha", now - 4000, now + 100)
        packet = self.offer(original, remote, now)
        pin = original.meta["source_host_identity"]
        with mock.patch.object(hub_config, "account_quota_coordination", return_value=True), mock.patch.object(coordination, "_host_identity", return_value=pin):
            coordination.receive(packet, pin, self.root)
            for fields, expected_until in [({"seven_day_pct": None}, None),
                                          ({"seven_day_resets_at": now}, None),
                                          ({"seven_day_resets_at": now + 10}, now + 10),
                                          ({"seven_day_resets_at": now + 100}, now + 70)]:
                with self.subTest(fields=fields):
                    local = self.node("alpha", observed, now + 100, **fields)
                    block = local.meta["rate_limits"]["codex"]
                    actual = coordination.coverage(self.root, "shared-workspace", "alpha@example.test",
                        now=now, last_used_at=self.iso(observed), interval_seconds=3600, local_readings=[block])
                    self.assertEqual(actual and actual["valid_until"], expected_until)
                    key = coordination.identity("shared-workspace", "alpha@example.test")
                    shared = json.loads(self.offer(local, remote, now))["readings"].get(key)
                    self.assertEqual(shared and shared[1], expected_until)

    def test_scheduler_and_dispatch_use_the_same_workspace_member_evidence(self):
        self.profile("alpha")
        now = time.time()
        self.use(last_used_at=self.iso(now - 500))
        self.enable()
        local = self.node("alpha", now - 4000, now + 100)
        remote = self.node("beta", now - 300, now + 3000)
        pin = local.meta["source_host_identity"]
        state = self.root / "state"
        incomplete = self.node("alpha", now - 250, now + 100, seven_day_pct=None).meta["rate_limits"]["codex"]
        incomplete["account_profile"] = "alpha"
        with (mock.patch.object(hub_config, "account_quota_coordination", return_value=True),
              mock.patch.object(coordination, "_host_identity", return_value=pin),
              mock.patch.object(quota_refresh, "load_rate_limits", return_value=self.reading()) as query):
            coordination.receive(self.offer(local, remote, now), pin, self.root)
            hub.mark_quota_collected(root=self.root, now=now)
            for label in ("ALPHA@example.test", "alpha@example.test"):
                with self.subTest(label=label):
                    incomplete["account_label"] = label
                    (state / "quota_snapshot.json").write_text(json.dumps({"codex": {"managed_accounts": [incomplete]}}))
                    self.assertTrue(hub.quota_due(root=self.root, now=now))
                    query.reset_mock()
                    quota_service.managed_codex_rate_limits(refresh=True, scheduled=True, enrollment=True,
                        root=self.root, automatic_batch=mock.Mock())
                    self.assertEqual(query.call_count, 1)

    def test_hub_round_uses_prepared_view_and_only_matching_live_pins(self):
        now = time.time()
        peers = [self.node("alpha", now-4000, now+8000), self.node("beta", now-40, now+8000)]
        machines = [SimpleNamespace(name=node.host, is_self=False) for node in peers]
        config = SimpleNamespace(machines=machines)
        for n in peers:
            path = self.root / n.host / ".source-identity"
            path.parent.mkdir()
            path.write_text(n.meta["source_host_identity"])
        admission = SimpleNamespace(config=config, admitted=peers)
        view = mock.Mock(root=self.root)
        view.snapshot.return_value = nullcontext(admission)
        coordinator = CollectionCoordinator(mock.Mock(), mock.Mock(), "fixture")
        coordinator.query_view = view
        with (mock.patch.object(hub_config, "account_quota_coordination", return_value=True),
              mock.patch.object(hub_config, "is_hub", return_value=True),
              mock.patch.object(sync.public_pricing, "read_offer", return_value=None),
              mock.patch.object(sync, "load_machine_config", return_value=config),
              mock.patch.object(sync, "sync_machine", return_value=mock.Mock()) as pull,
              mock.patch.object(sync.generation, "generation_admission_snapshot", side_effect=AssertionError("cold DB validation"))):
            offered = coordinator._quota_coverage()
            self.assertTrue(json.loads(offered["alpha"][1])["readings"])
            (self.root / "beta" / ".source-identity").write_text("new-pin")
            sync.sync_all(root=self.root, quota_refresh=False, quota_coverage_offers=offered)
            dispatched = {call.args[0].name: call.kwargs for call in pull.call_args_list}
            self.assertEqual(dispatched["alpha"]["quota_coverage"], offered["alpha"])
            self.assertNotIn("quota_coverage", dispatched["beta"])
            view.snapshot.side_effect = ViewUnavailable("stale view")
            self.assertEqual(coordinator._quota_coverage(), {})

    def test_ssh_export_attaches_evidence_without_extra_connection(self):
        packet = self.offer(self.node("alpha", 0, 4000), self.node("beta", 30, 4000), 35)
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            out = "/tmp/agent-monitor-export.aaa" if args[-1].startswith("mktemp") else "{}"
            return subprocess.CompletedProcess(args, 0, out, "")
        sync._pull_remote_export("fixture", self.root / "bundle", timeout=10, runner=run,
                                 quota_refresh=False, quota_coverage=packet)
        with_hint = [args for args in commands if coordination.OFFER_ENV + "=" in args[-1]]
        self.assertEqual(len(with_hint), 1)
        sent = shlex.split(with_hint[0][-1])
        self.assertEqual(sent[0], coordination.OFFER_ENV + "=" + packet)
        self.assertIn("--cached-quota", sent)
        self.assertEqual(len(commands), 5)

    def test_export_to_automatic_dispatch_disconnect_and_reconnect(self):
        auth = self.profile("alpha") / "auth.json"
        now = time.time()
        self.use(last_used_at=self.iso(now-300))
        self.enable()
        local = self.node("alpha", now-4000, now+8000)
        remote = self.node("beta", now-60, now+8000)
        pin = local.meta["source_host_identity"]
        state = self.root / "state" / coordination.FILE
        def collect(automatic=True):
            return quota_service.managed_codex_rate_limits(refresh=True, scheduled=automatic,
                enrollment=True, root=self.root, automatic_batch=mock.Mock() if automatic else None)[0]
        def send(peer):
            packet = self.offer(local, peer, time.time())
            with mock.patch.dict(os.environ, {coordination.OFFER_ENV: packet}), redirect_stdout(io.StringIO()):
                export.main()

        with (mock.patch.object(coordination, "PROJECT_ROOT", self.root),
              mock.patch.object(coordination, "_host_identity", return_value=pin),
              mock.patch.object(exporter, "export_bundle", return_value={}),
              mock.patch.object(sys, "argv", ["export", "--out", str(self.root / "bundle"), "--cached-quota"]),
              mock.patch.object(hub_config, "account_quota_coordination", return_value=True) as enabled,
              mock.patch("agent_monitor.quota.quota_refresh.load_rate_limits", return_value=self.reading()) as query):
            send(remote)
            self.assertTrue(state.exists())
            row = collect()
            self.assertFalse(query.called)
            self.assertEqual(row["quota_update"]["peer_coverage"]["observed_at"], round(now-60,6))
            self.assertEqual(row["quota_update"]["update_reason"], "peer_covered")
            self.assertFalse(row["quota_update"]["usage_pending"])
            self.assertFalse(row.get("refresh_attempted_at"))
            self.assertFalse(row.get("quota_observation"))
            # No export while disconnected. Control the clock without altering the saved receipt.
            with mock.patch.object(coordination.time, "time", return_value=now+3601):
                collect()
                self.assertEqual(query.call_count, 1)
            (self.root / "state/quota_snapshot.json").unlink()
            send(self.node("beta", now-40, now+8000))
            collect()
            self.assertEqual(query.call_count, 1)
            self.use(last_used_at=self.iso(now-20))
            collect()
            self.assertEqual(query.call_count, 2)
            (self.root / "state/quota_snapshot.json").unlink()
            self.use(last_used_at=self.iso(now-300))
            collect(automatic=False)
            self.assertEqual(query.call_count, 3)
            (self.root / "state/quota_snapshot.json").unlink()
            enabled.return_value = False
            collect()
            self.assertEqual(query.call_count, 4)
            enabled.return_value = True
            (self.root / "state/quota_snapshot.json").unlink()
            controls = account_holds.controls(self.root / "state", "shared-workspace", "alpha@example.test")
            lease = controls.acquire("codex")
            lease.pause("quotaRefreshFailed", failure={"stage": "quota_read", "account_profile": "alpha",
                "source_digest": codex_quota.recovery_source_digest(auth),
                "account_fingerprint": quota_refresh.account_fingerprint("codex", accounts.codex_account(auth))})
            lease.close()
            pause = controls.current("codex")["pause"]["id"]
            blocked = collect()
            self.assertEqual(blocked["query_state"], "paused")
            self.assertEqual(blocked["refresh_pause"]["id"], pause)
            self.assertNotIn("peer_coverage", blocked["quota_update"])
            self.assertEqual(query.call_count, 4)
