import io
import os
import json
import subprocess
import sys
from contextlib import redirect_stdout, redirect_stderr
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_monitor.accounting import pricing_fetcher as prices, public_pricing
from agent_monitor import hub_config
from agent_monitor.cli import export
from agent_monitor.snapshots import generation, sync


class PublicPricingTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.hub = Path(self.root.name) / "hub.json"
        self.device = Path(self.root.name) / "device.json"
        self.now = prices.TTL_SECONDS + 100
        self.stamp = self.now - 30
        self.data = {
            "new-bare": {"input_cost_per_token": 0.002, "output_cost_per_token": 0.003,
                         "cache_read_input_token_cost": 0.001, "input_cost_per_token_above_272k_tokens": 0.004,
                         "source": "https://example.org/prices", "description": "not transferable"},
            "vendor/only": {"input_cost_per_token": 0.005},
            "no-price": {"description": "not transferable"},
        }
        self.seed(self.hub, self.stamp)

    def seed(self, path, stamp, *, source=prices.LITELLM_URL):
        path.write_text(json.dumps({"data": self.data, "fetched_at": stamp,
                                    "sources": dict.fromkeys(self.data, source)}))

    def offer(self):
        return public_pricing.read_offer(self.hub, now=lambda: self.now)

    def test_request_install_and_reprice_only_from_eligible_catalog(self):
        for stamp, source in ((self.now + 1, prices.LITELLM_URL),
                              (self.now - prices.TTL_SECONDS - 1, prices.LITELLM_URL),
                              (self.stamp, "configured")):
            with self.subTest(stamp=stamp, source=source):
                self.seed(self.hub, stamp, source=source)
                self.assertIsNone(self.offer())
        self.seed(self.hub, self.stamp)
        offer = self.offer().payload
        self.assertNotIn("not transferable", offer)
        self.assertNotIn("no-price", offer)
        self.assertTrue(public_pricing.needs_offer(self.stamp, self.device, now=lambda: self.now))
        self.assertTrue(public_pricing.receive(io.StringIO(offer), self.stamp, self.device, now=lambda: self.now))
        self.assertFalse(public_pricing.needs_offer(self.stamp, self.device, now=lambda: self.now))
        cache = json.loads(self.device.read_bytes())
        self.assertEqual(cache["fetched_at"], self.stamp)
        self.assertEqual(cache["sources"], dict.fromkeys(("new-bare", "vendor/only"), prices.LITELLM_URL))
        rates = prices.get_pricing(self.device, fetcher=mock.Mock(side_effect=AssertionError),
                                   required_models=["new-bare"], now=lambda: self.now)
        self.assertEqual(rates["new-bare"]["input_cost_per_token_above_272k_tokens"], 0.004)
        self.assertEqual(rates["new-bare"]["source"], self.data["new-bare"]["source"])
        self.assertIsNone(prices.resolve_model_key("only", rates))
        self.seed(self.device, self.now)
        before = self.device.read_bytes()
        self.assertFalse(public_pricing.receive(io.StringIO(offer), self.stamp, self.device, now=lambda: self.now))
        self.assertEqual(self.device.read_bytes(), before)

    def test_rejects_invalid_or_outdated_receipt_and_rechecks_date_under_writer_lock(self):
        offer = json.loads(self.offer().payload)
        for bad in ({**offer, "source": "configured"}, {**offer, "fetched_at": 0},
                    {**offer, "data": self.data}, {**offer, "data": {}}):
            with self.subTest(keys=bad.keys()), self.assertRaises(ValueError):
                public_pricing.receive(io.StringIO(json.dumps(bad)), self.stamp, self.device, now=lambda: self.now)
        # Own lookup can win the race after the device requests a Hub offer.
        with mock.patch.object(public_pricing, "needs_offer", return_value=True):
            self.seed(self.device, self.now)
            before = self.device.read_bytes()
            self.assertFalse(public_pricing.receive(io.StringIO(json.dumps(offer)), self.stamp,
                                                     self.device, now=lambda: self.now))
            self.assertEqual(self.device.read_bytes(), before)

    def test_receiver_cli_requires_the_matching_managed_collector(self):
        identity = "host-v1:" + "a" * 64
        cases = ((False, False, identity, False), (True, True, identity, False),
                 (True, False, "host-v1:" + "b" * 64, False), (True, False, identity, True))
        for enabled, is_hub, supplied, accepted in cases:
            with self.subTest(enabled=enabled, is_hub=is_hub, supplied=supplied):
                with mock.patch.object(hub_config, "enabled", return_value=enabled), \
                        mock.patch.object(hub_config, "is_hub", return_value=is_hub), \
                        mock.patch.object(generation, "self_certified_host_identity", return_value=identity), \
                        mock.patch.object(public_pricing, "receive") as receive, \
                        mock.patch.object(sys, "argv", ["export", "--receive-pricing", str(self.stamp), supplied]):
                    export.main()
                    self.assertEqual(receive.called, accepted)
    def test_completed_export_requests_only_a_newer_price_offer(self):
        for enabled, is_hub, needed in ((True, False, True), (True, False, False), (True, False, ValueError()),
                                        (False, False, True), (True, True, True)):
            with self.subTest(enabled=enabled, is_hub=is_hub, needed=needed), \
                    mock.patch.dict(os.environ, {export.OFFER_ENV: str(self.stamp)}), \
                    mock.patch.object(hub_config, "enabled", return_value=enabled), \
                    mock.patch.object(hub_config, "is_hub", return_value=is_hub), \
                    mock.patch.object(sys, "argv", ["export", "--out", "fixture", "--cached-quota"]), \
                    mock.patch("agent_monitor.snapshots.exporter.export_bundle", return_value={"exported": True}), \
                    mock.patch.object(public_pricing, "needs_offer", return_value=needed,
                                      side_effect=needed if isinstance(needed, ValueError) else None), \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                export.main()
                self.assertEqual(json.loads(out.getvalue()), {"exported": True})
                self.assertEqual(err.getvalue().strip() == public_pricing.NEEDED, enabled and not is_hub and needed is True)

    def test_catalog_without_any_token_tariff_is_never_offered(self):
        self.data = {"metadata-only": {"description": "public but has no tariff"}}
        self.seed(self.hub, self.stamp)
        self.assertIsNone(self.offer())

    def test_bad_pin_cannot_block_statistics_for_other_configured_peers(self):
        root = Path(self.root.name)
        machines = [SimpleNamespace(name=name, is_self=False) for name in ("broken", "peer")]
        for machine, pin in zip(machines, (b"\xfe", b"host-v1:" + b"a" * 64)):
            (root / machine.name).mkdir()
            (root / machine.name / ".source-identity").write_bytes(pin)
        completed = {}
        def collect(machine, **kwargs):
            completed[machine.name] = kwargs.get("pricing_offer")
            return mock.Mock()
        with mock.patch.object(sync, "load_machine_config", return_value=SimpleNamespace(machines=machines)), \
                mock.patch.object(hub_config, "is_hub", return_value=True), \
                mock.patch.object(public_pricing, "read_offer", return_value=self.offer()), \
                mock.patch.object(sync, "sync_machine", side_effect=collect):
            outcomes = sync.sync_all(root=root)
        self.assertEqual(set(outcomes), {"broken", "peer"})
        self.assertIsNone(completed["broken"])
        self.assertEqual(completed["peer"][0], "host-v1:" + "a" * 64)

    def test_sync_sends_a_requested_packet_only_and_continues_after_transfer_failure(self):
        identity = "host-v1:" + "a" * 64
        for needed, failure in ((True, False), (False, False), (True, True)):
            calls = []
            def runner(command, **kwargs):
                calls.append((command, kwargs))
                response = json.dumps({"source_host_identity": identity})
                stderr = ""
                if "mktemp" in command[-1]:
                    response = "/tmp/agent-monitor-export.fixture\n"
                if sync._REMOTE_EXPORT_SCRIPT[:20] in command[-1] and needed:
                    stderr = public_pricing.NEEDED
                if "--receive-pricing" in command[-1]:
                    if failure:
                        raise subprocess.CalledProcessError(1, command)
                    public_pricing.receive(io.StringIO(kwargs["input"]), self.stamp,
                                           self.device, now=lambda: self.now)
                return subprocess.CompletedProcess(command, 0, response, stderr)
            with self.subTest(needed=needed, failure=failure):
                self.assertEqual(sync._pull_remote_export("fixture", Path(self.root.name) / "bundle",
                                  timeout=10, runner=runner, pricing_offer=(identity, self.offer()),
                                  quota_refresh=False), {"source_host_identity": identity})
                sends = [cmd for cmd, _ in calls if "--receive-pricing" in cmd[-1]]
                self.assertEqual(len(sends), int(needed))
                self.assertTrue(any("--cached-quota" in cmd[-1] for cmd, _ in calls))
                if needed:
                    self.assertIn(identity, sends[0][-1])
                    send_index = next(i for i, (cmd, _) in enumerate(calls) if cmd == sends[0])
                    self.assertTrue(any(cmd[0] == "rsync" for cmd, _ in calls[:send_index]))
